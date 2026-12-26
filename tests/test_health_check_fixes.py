"""Offline regression tests for bugs fixed during the full-site health check."""
from __future__ import annotations

import asyncio
import io
import json
import os
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

HOME = tempfile.TemporaryDirectory()
os.environ.update(
    MUSE2API_HOME=HOME.name,
    MUSE2API_PROFILE_ROOT=HOME.name,
    MUSE2API_KEY="hc-test-key",
    MUSE2API_AUTO_UPDATE="0",
)

import app  # noqa: E402
import engine as E  # noqa: E402
import proxy as proxy_mod  # noqa: E402
from store import Store  # noqa: E402


async def _asgi_request(method: str, path: str, headers: dict[str, str] | None = None,
                        body: bytes = b"") -> tuple[int, dict[str, str], bytes]:
    hdrs = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()]
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.request", "body": b"", "more_body": False}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    status = 0
    resp_headers: dict[str, str] = {}
    chunks: list[bytes] = []

    async def send(msg):
        nonlocal status
        if msg["type"] == "http.response.start":
            status = msg["status"]
            for k, v in msg.get("headers", []):
                resp_headers[k.decode("latin-1").lower()] = v.decode("latin-1")
        elif msg["type"] == "http.response.body":
            chunks.append(msg.get("body", b""))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": hdrs,
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 18610),
        "scheme": "http",
    }
    await app.app(scope, receive, send)
    return status, resp_headers, b"".join(chunks)


class HealthCheckRegressionTests(unittest.TestCase):
    def test_persist_env_rejects_newline_and_invalid_key(self):
        with self.assertRaises(ValueError):
            app._persist_env("GITHUB_TOKEN", "ghp_ok\nMUSE2API_KEY=evil")
        with self.assertRaises(ValueError):
            app._persist_env("GITHUB_TOKEN", "ghp_ok\r\nMUSE2API_KEY=evil")
        with self.assertRaises(ValueError):
            app._persist_env("GITHUB_TOKEN", "ghp_ok\x00evil")
        with self.assertRaises(ValueError):
            app._persist_env("BAD-KEY", "value")

    def test_update_check_and_repo_status_require_auth(self):
        for ep in ("/admin/update/check", "/admin/repo/status"):
            status, _, _ = asyncio.run(_asgi_request("GET", ep))
            self.assertEqual(status, 401, ep)

    def test_repo_push_rejects_newline_token(self):
        body = json.dumps({"github_token": "ghp_abc\nMUSE2API_KEY=hacked"}).encode()
        status, _, _ = asyncio.run(_asgi_request(
            "POST", "/admin/repo/push",
            headers={"Authorization": "Bearer hc-test-key", "Content-Type": "application/json"},
            body=body,
        ))
        self.assertEqual(status, 400)

    def test_tarball_upgrade_blocks_case_variant_protected_paths(self):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for member_name in (
                "repo-main/.ENV",
                "repo-main/.env.production",
                "repo-main/Data/accounts.json",
                "repo-main/.GIT/config",
                "repo-main/.env.example",
                "repo-main/version.json",
            ):
                data = b"payload"
                ti = tarfile.TarInfo(member_name)
                ti.size = len(data)
                tf.addfile(ti, io.BytesIO(data))
        tar_bytes = buf.getvalue()

        class FakeResp:
            status_code = 200
            content = tar_bytes

        with tempfile.TemporaryDirectory() as td:
            upgrade_dir = Path(td)
            with patch.object(app, "MANAGED_DEPLOYMENT", False), \
                 patch.object(app, "BASE_DIR", str(upgrade_dir)), \
                 patch.object(app.store, "has_active_tasks", return_value=False), \
                 patch.object(app.GEN_LOCK, "locked", return_value=False), \
                 patch.object(app, "_ensure_git_repo", side_effect=RuntimeError("force tarball")), \
                 patch.object(app, "_git", side_effect=RuntimeError("force tarball")), \
                 patch.object(app, "_check_update_sync", return_value={
                     "remote_commit": "a" * 40, "remote_version": "1.6.23",
                     "local_version": "1.6.22", "remote_sha": "a" * 7,
                 }), \
                 patch.object(app, "_github_update_get", return_value=FakeResp()):
                res = app._upgrade_from_github_sync()
            self.assertEqual(res["via"], "tarball")
            self.assertTrue((upgrade_dir / "version.json").is_file())
            self.assertTrue((upgrade_dir / ".env.example").is_file())
            self.assertFalse((upgrade_dir / ".ENV").exists())
            self.assertFalse((upgrade_dir / ".env.production").exists())
            self.assertFalse((upgrade_dir / "Data" / "accounts.json").exists())
            self.assertFalse((upgrade_dir / ".GIT" / "config").exists())

    def test_anthropic_messages_error_uses_anthropic_schema(self):
        status, _, body = asyncio.run(_asgi_request(
            "POST", "/v1/messages",
            headers={"Content-Type": "application/json"},
            body=b'{"model":"muse-spark","messages":[]}',
        ))
        self.assertEqual(status, 401)
        data = json.loads(body)
        self.assertEqual(data.get("type"), "error")
        self.assertEqual(data["error"].get("type"), "authentication_error")

    def test_timeout_bounds_on_video_chat_responses(self):
        for cls in (app.VideoRequest, app.ChatRequest, app.ResponsesRequest):
            kw = {"prompt": "hi"} if cls is app.VideoRequest else {}
            with self.assertRaises(Exception):
                cls(**kw, timeout=0)
            with self.assertRaises(Exception):
                cls(**kw, timeout=999999)

    def test_b64_json_missing_file_returns_404(self):
        req = app.ImageRequest(prompt="test", response_format="b64_json")
        with self.assertRaises(app.HTTPException) as ctx:
            app._image_response(req, {
                "filename": "does-not-exist-xyz.png",
                "path": os.path.join(HOME.name, "does-not-exist-xyz.png"),
                "kind": "image",
                "size": 123,
            })
        self.assertEqual(ctx.exception.status_code, 404)

    def test_multipart_file_timeout_returns_400(self):
        boundary = "----m2aboundary"
        raw_body = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="prompt"\r\n\r\nhello\r\n'
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="timeout"; filename="t.txt"\r\n'
            "Content-Type: text/plain\r\n\r\n10\r\n"
            f"--{boundary}--\r\n"
        ).encode()
        status, _, _ = asyncio.run(_asgi_request(
            "POST", "/v1/images/edits",
            headers={
                "Authorization": "Bearer hc-test-key",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
            },
            body=raw_body,
        ))
        self.assertEqual(status, 400)

    def test_store_stats_does_not_double_count_expired(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = type("Cfg", (), {
                "accounts_file": os.path.join(td, "accounts.json"),
                "tasks_file": os.path.join(td, "tasks.json"),
            })()
            st = Store(cfg)
            now = int(time.time())
            a1 = st.add_account({"hatch_sess": "s1", "hatch_vml": "v1"}, "expired",
                                cookies_exp={"hatch_vml": now - 3600})
            a2 = st.add_account({"hatch_sess": "s2", "hatch_vml": "v2"}, "soon",
                                cookies_exp={"hatch_vml": now + 3600})
            self.assertIsNotNone(a1)
            self.assertIsNotNone(a2)
            stats = st.stats()
            self.assertEqual(stats["expired"], 1)
            self.assertEqual(stats["expiring"], 1)

    def test_store_weekly_reset_handles_leap_day(self):
        ts = Store._weekly_reset_ts({"quota": {"weekly_reset": "Feb 29"}})
        self.assertGreater(ts, 0)

    def test_proxy_request_proxies_handles_none_credentials(self):
        p = proxy_mod.request_proxies({"server": "http://127.0.0.1:8080", "username": None, "password": None})
        self.assertEqual(p["proxies"]["http"], "http://127.0.0.1:8080")

    def test_engine_quota_exhausted_with_trailing_question(self):
        msg = "本周视频额度已耗尽，明天恢复。需要我先写脚本吗？"
        self.assertTrue(E.MuseEngine._media_quota_exhausted(msg))
        self.assertFalse(E.MuseEngine._media_quota_exhausted("我的视频额度已耗尽了吗？"))

    def test_engine_refusal_text_long_line_matches_region(self):
        long_line = "视频生成失败：" + ("当前任务因" * 40) + "您所在地区不支持该视频功能"
        out = E.MuseEngine._media_refusal_text(long_line, "video")
        self.assertTrue(out.startswith("视频生成失败："), out)

    def test_tasks_js_has_no_inline_deltask_onclick(self):
        tasks_js = (ROOT / "web" / "js" / "tasks.js").read_text(encoding="utf-8")
        self.assertNotIn("onclick=\"delTask(", tasks_js)
        self.assertIn("data-del-task=", tasks_js)
        self.assertIn("encodeURIComponent(id)", tasks_js)

    def test_build_admin_path_escape_prefix_blocked(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("build_admin", ROOT / "tools" / "build_admin.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with self.assertRaises(ValueError):
            mod._read_part("../web-secret/secret.html")

    def test_anthropic_image_extraction_and_timeout_bounds(self):
        refs = app._extract_anthropic_images([
            {"role": "user", "content": [
                {"type": "text", "text": "describe"},
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}},
                {"type": "image", "source": {"type": "url", "url": "https://example.com/a.png"}},
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": ""}},
            ]},
        ])
        self.assertEqual(refs, ["data:image/png;base64,AAAA", "https://example.com/a.png"])
        with self.assertRaises(Exception):
            app.AnthropicMessagesRequest(timeout=0)
        with self.assertRaises(Exception):
            app.AnthropicMessagesRequest(timeout=9999)
        req = app.AnthropicMessagesRequest(timeout=120)
        self.assertEqual(req.timeout, 120)

    def test_admin_tasks_returns_total_and_truncated(self):
        with patch.object(app.store, "list_tasks", return_value=[{"id": "t1"}]), \
             patch.object(app.store, "task_count", return_value=5):
            status, _, body = asyncio.run(_asgi_request(
                "GET", "/admin/tasks",
                headers={"Authorization": "Bearer hc-test-key"},
            ))
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["total"], 5)
        self.assertTrue(data["truncated"])
        self.assertEqual(len(data["tasks"]), 1)

    def test_version_json_is_1_6_23(self):
        ver = json.loads((ROOT / "version.json").read_text(encoding="utf-8"))["version"]
        self.assertEqual(ver, "1.6.23")
        self.assertEqual(app._runtime_app_version(), "1.6.23")


if __name__ == "__main__":
    unittest.main(verbosity=2)
