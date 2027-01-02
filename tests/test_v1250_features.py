"""Integration tests for v1.25.0 new features:
1. Live Running & Queued Jobs Monitor (GET /admin/queue/live)
2. Custom Model Alias Routing (GET/PUT /admin/model-aliases, resolve_model & backup round-trip)
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_TMP = tempfile.TemporaryDirectory()
os.environ.setdefault("MUSE2API_DATA_DIR", _TMP.name)
os.environ.setdefault("MUSE2API_API_KEY", "test-key-v1250-feat")

from fastapi.testclient import TestClient

import app as muse_app
from config import Config
from store import Store


class TestLiveQueueMonitor(unittest.TestCase):
    def test_live_queue_endpoint_reports_running_fifo_queued_and_busy_accounts(self):
        now = int(time.time())
        accs = [
            {"id": "a1", "label": "Alpha"},
            {"id": "a2", "label": "Beta"},
        ]
        tasks = [
            {"id": "t_run", "kind": "video", "model": "muse-video-2.0", "status": "processing",
             "account": "a1", "prompt": "cat running", "started_at": now - 15, "created_at": now - 20, "attempt": 1, "progress": 50},
            {"id": "t_q2", "kind": "video", "model": "muse-video-2.0", "status": "queued",
             "prompt": "second", "created_at": now - 5},
            {"id": "t_q1", "kind": "image", "model": "muse-image", "status": "queued",
             "prompt": "first", "created_at": now - 10},
            {"id": "t_done", "kind": "image", "status": "completed", "created_at": now - 100},
        ]
        client = TestClient(muse_app.app)
        hdrs = {"Authorization": f"Bearer {os.environ['MUSE2API_API_KEY']}"}
        with mock.patch.object(muse_app.store, "list_accounts", return_value=accs), \
             mock.patch.object(muse_app.store, "snapshot_tasks", return_value=tasks), \
             mock.patch.object(muse_app.ACCOUNT_POOL, "busy_accounts", {"a1"}):
            r = client.get("/admin/queue/live", headers=hdrs)
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        self.assertEqual(d["busy_accounts"], [{"id": "a1", "label": "Alpha"}])
        self.assertEqual(len(d["running"]), 1)
        self.assertEqual(d["running"][0]["account_label"], "Alpha")
        self.assertEqual([x["id"] for x in d["queued"]], ["t_q1", "t_q2"])
        self.assertEqual([x["position"] for x in d["queued"]], [1, 2])
        self.assertEqual(d["video_queue"]["active"], 2)


class TestCustomModelAliases(unittest.TestCase):
    def test_put_resolve_validation_and_backup_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp1, tempfile.TemporaryDirectory() as tmp2:
            st1 = Store(Config(base_dir=tmp1))
            st2 = Store(Config(base_dir=tmp2))
            client = TestClient(muse_app.app)
            hdrs = {"Authorization": f"Bearer {os.environ['MUSE2API_API_KEY']}"}
            with mock.patch.object(muse_app, "store", st1):
                r_put = client.put(
                    "/admin/model-aliases",
                    json={"aliases": {"seedance-2.0": "muse-video-2.0", "nano-banana": "muse-image-2.0"}},
                    headers=hdrs,
                )
                self.assertEqual(r_put.status_code, 200, r_put.text)
                self.assertEqual(muse_app.resolve_model("seedance-2.0"), "muse-video")
                self.assertEqual(muse_app.resolve_model("nano-banana"), "muse-image")

                # Reject overriding canonical model, invalid target, invalid alias chars
                for bad in (
                    {"muse-spark": "muse-image"},
                    {"my-alias": "unknown-model"},
                    {"bad name!": "muse-spark"},
                ):
                    rb = client.put("/admin/model-aliases", json={"aliases": bad}, headers=hdrs)
                    self.assertEqual(rb.status_code, 400, f"expected 400 for {bad}")

                bundle = st1.export_backup(include_secrets=True)
                self.assertEqual(bundle["model_aliases"], {"seedance-2.0": "muse-video-2.0", "nano-banana": "muse-image-2.0"})

            counts = st2.import_backup(bundle, mode="replace")
            self.assertEqual(counts["model_aliases"], 2)
            self.assertEqual(st2.get_model_aliases(), {"seedance-2.0": "muse-video-2.0", "nano-banana": "muse-image-2.0"})


class TestV1250FeatureMarkers(unittest.TestCase):
    def test_admin_html_markers_and_js_syntax(self):
        admin_b = (ROOT / "admin.html").read_bytes()
        self.assertNotIn(b"\r\n", admin_b)
        for marker in (b"liveQueueCard", b"modelAliasesCard", b"loadLiveQueue", b"saveModelAliases"):
            self.assertIn(marker, admin_b)
        chk = subprocess.run([sys.executable, str(ROOT / "tools" / "build_admin.py"), "--check"], capture_output=True, text=True)
        self.assertEqual(chk.returncode, 0, chk.stdout + chk.stderr)
        for js in ("tasks.js", "updater.js"):
            r = subprocess.run(["node", "--check", str(ROOT / "web" / "js" / js)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, f"{js}: {r.stderr}")


if __name__ == "__main__":
    unittest.main()
