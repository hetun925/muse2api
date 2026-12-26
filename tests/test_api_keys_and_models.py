"""Offline regression tests for rich /v1/models capabilities and multi-API-key scoping."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

HOME = tempfile.TemporaryDirectory()
os.environ.update(
    MUSE2API_HOME=HOME.name,
    MUSE2API_PROFILE_ROOT=HOME.name,
    MUSE2API_KEY="master-key-1234",
    MUSE2API_AUTO_UPDATE="0",
    MUSE2API_DOCKER="0",
)

import app  # noqa: E402
from store import Store  # noqa: E402


async def _req(method: str, path: str, headers: dict[str, str] | None = None,
               body: bytes = b"") -> tuple[int, bytes]:
    hdrs = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()]
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.request", "body": b"", "more_body": False}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    status = 0
    chunks: list[bytes] = []

    async def send(msg):
        nonlocal status
        if msg["type"] == "http.response.start":
            status = msg["status"]
        elif msg["type"] == "http.response.body":
            chunks.append(msg.get("body", b""))

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": method, "path": path, "raw_path": path.encode("ascii"),
        "query_string": b"", "headers": hdrs,
        "client": ("127.0.0.1", 1234), "server": ("127.0.0.1", 18610), "scheme": "http",
    }
    await app.app(scope, receive, send)
    return status, b"".join(chunks)


def _auth(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}


class ApiKeysAndModelsTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        cfg = type("Cfg", (), {
            "accounts_file": os.path.join(self.td.name, "accounts.json"),
            "tasks_file": os.path.join(self.td.name, "tasks.json"),
            "api_keys_file": os.path.join(self.td.name, "api_keys.json"),
            "base_dir": self.td.name,
            "data_dir": self.td.name,
        })()
        self.store = Store(cfg)
        self.a1 = self.store.add_account({"hatch_sess": "s1", "hatch_vml": "v1"}, "acc-one")
        self.a2 = self.store.add_account({"hatch_sess": "s2", "hatch_vml": "v2"}, "acc-two")
        self.orig_store = app.store
        self.orig_key = app.CFG.api_key
        self.orig_base = app.CFG.base_dir
        app.store = self.store
        app.ACCOUNT_POOL.store = self.store
        app.CFG.api_key = "master-key-1234"
        app.CFG.base_dir = self.td.name

    def tearDown(self):
        app.store = self.orig_store
        app.ACCOUNT_POOL.store = self.orig_store
        app.CFG.api_key = self.orig_key
        app.CFG.base_dir = self.orig_base
        self.td.cleanup()

    def test_models_return_rich_capabilities_and_single_lookup(self):
        expected_ids = [
            "muse-spark",
            "muse-image",
            "muse-image-2.0",
            "muse-video",
            "muse-video-2.0",
        ]
        status, body = asyncio.run(_req("GET", "/v1/models", _auth("master-key-1234")))
        self.assertEqual(status, 200)
        data = json.loads(body)["data"]
        self.assertEqual([m["id"] for m in data], expected_ids)
        for m in data:
            for field in (
                "name",
                "type",
                "description",
                "capabilities",
                "input_modalities",
                "output_modalities",
                "endpoints",
                "default_endpoint",
            ):
                self.assertTrue(m.get(field), f"{m['id']} missing {field}")
            st_one, body_one = asyncio.run(_req("GET", f"/v1/models/{m['id']}", _auth("master-key-1234")))
            self.assertEqual(st_one, 200, m["id"])
            self.assertEqual(json.loads(body_one)["id"], m["id"])

        vid = next(m for m in data if m["id"] == "muse-video-2.0")
        self.assertEqual(vid["type"], "video")
        self.assertIn("text_to_video", vid["capabilities"])
        self.assertIn("/v1/videos", vid["endpoints"])
        self.assertEqual(vid["min_duration"], 4)
        self.assertEqual(vid["max_duration"], 30)
        self.assertEqual(vid["supported_durations"], [4, 5, 8, 10, 15, 20, 30])

        st3, _ = asyncio.run(_req("GET", "/v1/models/nonexistent-xyz", _auth("master-key-1234")))
        self.assertEqual(st3, 404)

    def test_subkey_crud_scoping_and_admin_block(self):
        # Create custom scoped sub-key restricted to muse-image-2.0 and acc-two
        payload = json.dumps({
            "name": "Infinite Canvas",
            "key": "canvas-custom-key-999",
            "allowed_models": ["muse-image-2.0"],
            "allowed_accounts": [self.a2["id"]],
        }).encode()
        st, body = asyncio.run(_req("POST", "/admin/apikeys", _auth("master-key-1234"), payload))
        self.assertEqual(st, 200, body)
        kid = json.loads(body)["api_key"]["id"]

        # Duplicate secret rejected
        st_dup, _ = asyncio.run(_req("POST", "/admin/apikeys", _auth("master-key-1234"), payload))
        self.assertEqual(st_dup, 409)

        # Sub-key blocked from /admin/*
        st_adm, _ = asyncio.run(_req("GET", "/admin/status", _auth("canvas-custom-key-999")))
        self.assertEqual(st_adm, 403)

        # /v1/models filtered to allowed_models only
        st_mod, body_mod = asyncio.run(_req("GET", "/v1/models", _auth("canvas-custom-key-999")))
        self.assertEqual(st_mod, 200)
        mod_ids = [m["id"] for m in json.loads(body_mod)["data"]]
        self.assertEqual(mod_ids, ["muse-image-2.0"])

        # Disallowed model rejected with 403 on chat/videos/messages
        for ep, req_body in (
            ("/v1/chat/completions", {"model": "muse-spark", "messages": [{"role": "user", "content": "hi"}]}),
            ("/v1/videos", {"model": "muse-video", "prompt": "cat"}),
            ("/v1/messages", {"model": "muse-spark", "messages": [{"role": "user", "content": "hi"}]}),
        ):
            st_x, _ = asyncio.run(_req("POST", ep, _auth("canvas-custom-key-999"), json.dumps(req_body).encode()))
            self.assertEqual(st_x, 403, ep)

        # Account restriction strictly picks a2 only
        picked = self.store.pick_account(rotate=True, allowed_ids={self.a2["id"]})
        self.assertIsNotNone(picked)
        self.assertEqual(picked["id"], self.a2["id"])

        # Disable sub-key -> 403
        st_dis, _ = asyncio.run(_req(
            "PATCH", f"/admin/apikeys/{kid}", _auth("master-key-1234"),
            json.dumps({"enabled": False}).encode(),
        ))
        self.assertEqual(st_dis, 200)
        st_blk, _ = asyncio.run(_req("GET", "/v1/models", _auth("canvas-custom-key-999")))
        self.assertEqual(st_blk, 403)

        # Delete sub-key -> 401
        st_del, _ = asyncio.run(_req("DELETE", f"/admin/apikeys/{kid}", _auth("master-key-1234")))
        self.assertEqual(st_del, 200)
        st_gone, _ = asyncio.run(_req("GET", "/v1/models", _auth("canvas-custom-key-999")))
        self.assertEqual(st_gone, 401)

    def test_custom_master_key_endpoint(self):
        with patch.object(app, "API_KEY_FROM_ENV", False):
            st, body = asyncio.run(_req(
                "PUT", "/admin/apikey", _auth("master-key-1234"),
                json.dumps({"api_key": "my-custom-master-2026"}).encode(),
            ))
            self.assertEqual(st, 200, body)
            self.assertEqual(app.CFG.api_key, "my-custom-master-2026")
            st_old, _ = asyncio.run(_req("GET", "/v1/models", _auth("master-key-1234")))
            self.assertEqual(st_old, 401)
            st_new, _ = asyncio.run(_req("GET", "/v1/models", _auth("my-custom-master-2026")))
            self.assertEqual(st_new, 200)

    def test_subkey_rpm_daily_and_expiry_limits(self):
        # 1. Expired key -> 403
        st, body = asyncio.run(_req("POST", "/admin/apikeys", _auth("master-key-1234"), json.dumps({
            "name": "Expired", "key": "expired-key-12345", "expires_at": 1000,
        }).encode()))
        self.assertEqual(st, 200, body)
        st_exp, _ = asyncio.run(_req("GET", "/v1/models", _auth("expired-key-12345")))
        self.assertEqual(st_exp, 403)

        # 2. Read-only endpoints (/v1/models, task polling) do NOT consume RPM/daily quotas
        vid_task = self.store.create_task("video", "sample")
        st, body = asyncio.run(_req("POST", "/admin/apikeys", _auth("master-key-1234"), json.dumps({
            "name": "RPM", "key": "rpm-limited-key-123", "rpm_limit": 2, "daily_limit": 1,
        }).encode()))
        self.assertEqual(st, 200, body)
        rpm_kid = json.loads(body)["api_key"]["id"]
        for _ in range(4):
            self.assertEqual(asyncio.run(_req("GET", "/v1/models", _auth("rpm-limited-key-123")))[0], 200)
            self.assertEqual(asyncio.run(_req("GET", f"/v1/videos/{vid_task['id']}", _auth("rpm-limited-key-123")))[0], 200)
        self.assertEqual(self.store.get_api_key(rpm_kid)["daily_count"], 0)

        # 3. Billable POST /v1/images/tasks enforces RPM limit = 2 -> 3rd call returns 429
        st, body = asyncio.run(_req("POST", "/admin/apikeys", _auth("master-key-1234"), json.dumps({
            "name": "RPM2", "key": "rpm-billable-1234", "rpm_limit": 2,
        }).encode()))
        self.assertEqual(st, 200, body)
        with patch.object(app.threading, "Thread"):
            img_payload = json.dumps({"prompt": "cat", "model": "muse-image"}).encode()
            self.assertEqual(asyncio.run(_req("POST", "/v1/images/tasks", _auth("rpm-billable-1234"), img_payload))[0], 202)
            self.assertEqual(asyncio.run(_req("POST", "/v1/images/tasks", _auth("rpm-billable-1234"), img_payload))[0], 202)
            self.assertEqual(asyncio.run(_req("POST", "/v1/images/tasks", _auth("rpm-billable-1234"), img_payload))[0], 429)

        # 4. Billable POST /v1/images/tasks enforces daily limit = 1 -> 2nd call returns 429
        st, body = asyncio.run(_req("POST", "/admin/apikeys", _auth("master-key-1234"), json.dumps({
            "name": "Daily", "key": "daily-limited-1234", "daily_limit": 1,
        }).encode()))
        self.assertEqual(st, 200, body)
        daily_kid = json.loads(body)["api_key"]["id"]
        with patch.object(app.threading, "Thread"):
            img_payload = json.dumps({"prompt": "dog", "model": "muse-image"}).encode()
            self.assertEqual(asyncio.run(_req("POST", "/v1/images/tasks", _auth("daily-limited-1234"), img_payload))[0], 202)
            self.assertEqual(asyncio.run(_req("POST", "/v1/images/tasks", _auth("daily-limited-1234"), img_payload))[0], 429)
            # Reset usage clears daily count and RPM buckets
            st_rst, body_rst = asyncio.run(_req("POST", f"/admin/apikeys/{daily_kid}/reset-usage", _auth("master-key-1234")))
            self.assertEqual(st_rst, 200, body_rst)
            self.assertEqual(json.loads(body_rst)["api_key"]["daily_count"], 0)
            self.assertEqual(asyncio.run(_req("POST", "/v1/images/tasks", _auth("daily-limited-1234"), img_payload))[0], 202)

    def test_idempotency_key_isolated_per_api_key(self):
        with patch.object(app.threading, "Thread") as mock_thread:
            req_obj = app.ImageRequest(prompt="hello")
            r1 = app._queue_image(req_obj, "hello", [], idempotency_key="shared-idem", api_key_id="key_a")
            r2 = app._queue_image(req_obj, "hello", [], idempotency_key="shared-idem", api_key_id="key_b")
            self.assertEqual(mock_thread.call_count, 2)
        id1 = json.loads(r1.body)["id"]
        id2 = json.loads(r2.body)["id"]
        self.assertNotEqual(id1, id2)

    def test_task_auto_pruning_preserves_active_tasks(self):
        self.store.cfg.max_tasks = 2
        t1 = self.store.create_task("image", "old-done")
        self.store.update_task(t1["id"], status="completed")
        self.store.tasks[t1["id"]]["created_at"] = 100
        t2 = self.store.create_task("image", "active-job")
        self.store.update_task(t2["id"], status="processing")
        self.store.tasks[t2["id"]]["created_at"] = 200
        t3 = self.store.create_task("image", "new-job")
        self.assertNotIn(t1["id"], self.store.tasks)
        self.assertIn(t2["id"], self.store.tasks)
        self.assertIn(t3["id"], self.store.tasks)
        self.assertEqual(self.store.active_task_count(), 2)

    def test_subkey_rotate_replaces_secret_and_keeps_scope(self):
        st, body = asyncio.run(_req("POST", "/admin/apikeys", _auth("master-key-1234"), json.dumps({
            "name": "RotateMe",
            "key": "old-rotate-key-12345",
            "allowed_models": ["muse-image-2.0"],
            "allowed_accounts": [self.a1["id"]],
        }).encode()))
        self.assertEqual(st, 200, body)
        kid = json.loads(body)["api_key"]["id"]

        st_rot, body_rot = asyncio.run(_req("POST", f"/admin/apikeys/{kid}/rotate", _auth("master-key-1234")))
        self.assertEqual(st_rot, 200, body_rot)
        new_info = json.loads(body_rot)["api_key"]
        new_secret = new_info["key"]
        self.assertTrue(new_secret.startswith("m2a_"))
        self.assertNotEqual(new_secret, "old-rotate-key-12345")
        self.assertEqual(new_info["allowed_models"], ["muse-image-2.0"])
        self.assertEqual(new_info["allowed_accounts"], [self.a1["id"]])

        # Old key invalidated, new key works with preserved model filter
        self.assertEqual(asyncio.run(_req("GET", "/v1/models", _auth("old-rotate-key-12345")))[0], 401)
        st_new, body_new = asyncio.run(_req("GET", "/v1/models", _auth(new_secret)))
        self.assertEqual(st_new, 200)
        self.assertEqual([m["id"] for m in json.loads(body_new)["data"]], ["muse-image-2.0"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
