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
            return {"type": "http.disconnect"}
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

    raw_path, _, qs = path.partition("?")
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "path": raw_path,
        "raw_path": raw_path.encode("ascii"),
        "query_string": qs.encode("ascii"),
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

    def test_version_json_is_1_6_35(self):
        ver = json.loads((ROOT / "version.json").read_text(encoding="utf-8"))["version"]
        self.assertEqual(ver, "1.6.35")
        self.assertEqual(app._runtime_app_version(), "1.6.35")

    def test_clear_all_video_cooldowns_endpoint(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = type("Cfg", (), {
                "accounts_file": os.path.join(td, "accounts.json"),
                "tasks_file": os.path.join(td, "tasks.json"),
            })()
            st = Store(cfg)
            a1 = st.add_account({"hatch_sess": "s1"}, "a1")
            a2 = st.add_account({"hatch_sess": "s2"}, "a2")
            a1["video_cooldown_until"] = int(time.time()) + 3600
            a2["video_cooldown_until"] = int(time.time()) - 10
            with patch.object(app, "store", st):
                status, _, body = asyncio.run(_asgi_request(
                    "POST", "/admin/accounts/clear-cooldowns",
                    headers={"Authorization": "Bearer hc-test-key"},
                ))
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), {"ok": True, "cleared": 1})
            self.assertEqual(a1["video_cooldown_until"], 0)

    def test_admin_status_includes_runtime_metrics(self):
        status, _, body = asyncio.run(_asgi_request(
            "GET", "/admin/status",
            headers={"Authorization": "Bearer hc-test-key"},
        ))
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["version"], "1.6.35")
        self.assertIn("uptime_sec", data)
        self.assertIn("concurrency", data)
        self.assertIn("active_tasks", data)
        self.assertIn("media_bytes", data)

    def test_harvest_cookies_handles_malformed_max_age_and_tracks_deletions(self):
        class FakeRawHeaders:
            def getlist(self, name):
                return [
                    "foo=bar; Max-Age=--1",
                    "old_tok=; Max-Age=0",
                ]
        fake_resp = type("Resp", (), {"raw": type("Raw", (), {"headers": FakeRawHeaders()})()})()
        cur = {"old_tok": "stale"}
        exp = {"old_tok": 9999999999}
        deleted: set[str] = set()
        E.MuseEngine._harvest_response_cookies(fake_resp, cur, exp, deleted_keys=deleted)
        self.assertEqual(cur.get("foo"), "bar")
        self.assertNotIn("old_tok", cur)
        self.assertIn("old_tok", deleted)

    def test_mailtm_extract_otp_prefers_non_year_code(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("mailtm_otp", ROOT / "tools" / "mailtm_otp.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertEqual(mod.extract_otp_code("Copyright 2026 - Your code is 482913"), "482913")
        self.assertEqual(mod.extract_otp_code("Your code is 2026"), "2026")

    def test_cdp_http_json_raises_on_http_error(self):
        import cdp as cdp_mod
        class BadResp:
            def raise_for_status(self):
                raise RuntimeError("500 error")
            def json(self):
                return {}
        with patch("requests.get", return_value=BadResp()):
            with self.assertRaises(RuntimeError):
                cdp_mod.http_json("http://127.0.0.1:9/json/version")

    def test_thumbnails_allows_double_dot_inside_filename(self):
        import thumbnails as th
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(FileNotFoundError):
                th.video_thumbnail(td, td, "clip..final.mp4")
            with self.assertRaises(ValueError):
                th.video_thumbnail(td, td, "..")
            with self.assertRaises(ValueError):
                th.video_thumbnail(td, td, ".hidden.mp4")

    def test_round2_ui_features_present(self):
        play_html = (ROOT / "web" / "partials" / "tab-play.html").read_text(encoding="utf-8")
        pool_html = (ROOT / "web" / "partials" / "tab-pool.html").read_text(encoding="utf-8")
        settings_html = (ROOT / "web" / "partials" / "tab-settings.html").read_text(encoding="utf-8")
        self.assertIn('id="chatPrompt"', play_html)
        self.assertIn('id="poolSearch"', pool_html)
        self.assertIn('id="poolFilter"', pool_html)
        self.assertIn('id="btnClearAllCooldowns"', pool_html)
        self.assertIn('id="rtUptime"', settings_html)

    def test_clear_only_failed_tasks_preserves_other_states(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = type("Cfg", (), {
                "accounts_file": os.path.join(td, "accounts.json"),
                "tasks_file": os.path.join(td, "tasks.json"),
            })()
            st = Store(cfg)
            t_ok = st.create_task("image", "ok")
            st.update_task(t_ok["id"], status="completed")
            t_run = st.create_task("video", "run")
            st.update_task(t_run["id"], status="processing")
            t_fail = st.create_task("image", "fail")
            st.update_task(t_fail["id"], status="failed")
            with patch.object(app, "store", st):
                status, _, body = asyncio.run(_asgi_request(
                    "POST", "/admin/tasks/clear",
                    headers={"Authorization": "Bearer hc-test-key", "Content-Type": "application/json"},
                    body=json.dumps({"only_failed": True}).encode(),
                ))
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), {"removed": 1})
            self.assertNotIn(t_fail["id"], st.tasks)
            self.assertIn(t_ok["id"], st.tasks)
            self.assertIn(t_run["id"], st.tasks)

    def test_storage_cleanup_endpoint(self):
        with patch.object(app, "_cleanup_storage_sync", return_value={"removed_temp": 2, "removed_media": 1}):
            status, _, body = asyncio.run(_asgi_request(
                "POST", "/admin/storage/cleanup",
                headers={"Authorization": "Bearer hc-test-key"},
            ))
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"ok": True, "removed_temp": 2, "removed_media": 1})

    def test_delete_busy_account_returns_409(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = type("Cfg", (), {
                "accounts_file": os.path.join(td, "accounts.json"),
                "tasks_file": os.path.join(td, "tasks.json"),
            })()
            st = Store(cfg)
            acc = st.add_account({"hatch_sess": "s1"}, "busy")
            with patch.object(app, "store", st):
                with app.ACCOUNT_POOL.cond:
                    app.ACCOUNT_POOL.busy_accounts.add(acc["id"])
                try:
                    status, _, _ = asyncio.run(_asgi_request(
                        "DELETE", f"/admin/accounts/{acc['id']}",
                        headers={"Authorization": "Bearer hc-test-key"},
                    ))
                finally:
                    with app.ACCOUNT_POOL.cond:
                        app.ACCOUNT_POOL.busy_accounts.discard(acc["id"])
            self.assertEqual(status, 409)

    def test_clear_tasks_preserves_active_tasks(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = type("Cfg", (), {
                "accounts_file": os.path.join(td, "accounts.json"),
                "tasks_file": os.path.join(td, "tasks.json"),
            })()
            st = Store(cfg)
            t_done = st.create_task("image", "done")
            st.update_task(t_done["id"], status="completed")
            t_fail = st.create_task("image", "fail")
            st.update_task(t_fail["id"], status="failed")
            t_queue = st.create_task("video", "queued")
            t_run = st.create_task("video", "running")
            st.update_task(t_run["id"], status="processing")
            removed = st.clear_tasks(keep=0)
            self.assertEqual(removed, 2)
            self.assertNotIn(t_done["id"], st.tasks)
            self.assertNotIn(t_fail["id"], st.tasks)
            self.assertIn(t_queue["id"], st.tasks)
            self.assertIn(t_run["id"], st.tasks)

    def test_round5_ui_features_present(self):
        admin_html = (ROOT / "admin.html").read_text(encoding="utf-8")
        for needle in (
            "mediaSearch",
            "data-preview-image",
            "playApiKey",
            "imgModel",
            "vidModel",
            "fmtDateLocal",
        ):
            self.assertIn(needle, admin_html)

    def test_safe_media_path_allows_double_dot_and_blocks_traversal(self):
        with tempfile.TemporaryDirectory() as td:
            fake_cfg = type("Cfg", (), {"media_dir": td})()
            with patch.object(app, "CFG", fake_cfg):
                ok_path = app._safe_media_path("clip..final.mp4")
                self.assertTrue(ok_path.endswith("clip..final.mp4"))
                for bad in ("..", "../a.mp4", ".hidden.mp4", "a/b.mp4", "a\\b.mp4"):
                    with self.assertRaises(app.HTTPException) as ctx:
                        app._safe_media_path(bad)
                    self.assertEqual(ctx.exception.status_code, 400, bad)

    def test_delete_account_clears_proxy_receipt(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = type("Cfg", (), {
                "accounts_file": os.path.join(td, "accounts.json"),
                "tasks_file": os.path.join(td, "tasks.json"),
            })()
            st = Store(cfg)
            acc = st.add_account({"hatch_sess": "s1"}, "del-me")
            app._PROXY_TEST_RECEIPTS[acc["id"]] = {"ts": time.time()}
            with patch.object(app, "store", st):
                status, _, _ = asyncio.run(_asgi_request(
                    "DELETE", f"/admin/accounts/{acc['id']}",
                    headers={"Authorization": "Bearer hc-test-key"},
                ))
            self.assertEqual(status, 200)
            self.assertNotIn(acc["id"], app._PROXY_TEST_RECEIPTS)

    def test_round6_ui_features_present(self):
        admin_html = (ROOT / "admin.html").read_text(encoding="utf-8")
        for needle in (
            "btnQuotaAll",
            "queryAllQuotas",
            "resetApiKeyUsage",
            "_poolRenderDeferred",
        ):
            self.assertIn(needle, admin_html)

    def test_video_queue_admission_cap_returns_429(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = type("Cfg", (), {
                "accounts_file": os.path.join(td, "accounts.json"),
                "tasks_file": os.path.join(td, "tasks.json"),
            })()
            st = Store(cfg)
            st.add_account({"hatch_sess": "s1"}, "v-acc")
            for i in range(app.MAX_VIDEO_QUEUE):
                st.create_task("video", f"queued-{i}")
            with patch.object(app, "store", st):
                status, _, _ = asyncio.run(_asgi_request(
                    "POST", "/v1/videos",
                    headers={"Authorization": "Bearer hc-test-key", "Content-Type": "application/json"},
                    body=json.dumps({"prompt": "overflow", "model": "muse-video"}).encode(),
                ))
            self.assertEqual(status, 429)

    def test_round7_ui_features_present(self):
        admin_html = (ROOT / "admin.html").read_text(encoding="utf-8")
        for needle in (
            "data-copy-media",
            "data-reuse-task",
            "Copy link",
            "Batch check quotas",
            "Reset quota",
        ):
            self.assertIn(needle, admin_html)

    def test_env_int_handles_blank_and_invalid_values(self):
        import config
        with patch.dict(os.environ, {"TEST_INT_VAR": ""}, clear=False):
            self.assertEqual(config._env_int("TEST_INT_VAR", 42), 42)
        with patch.dict(os.environ, {"TEST_INT_VAR": "abc"}, clear=False):
            self.assertEqual(config._env_int("TEST_INT_VAR", 42), 42)
        with patch.dict(os.environ, {"TEST_INT_VAR": "100"}, clear=False):
            self.assertEqual(config._env_int("TEST_INT_VAR", 42), 100)
        with patch.dict(os.environ, {"TEST_INT_VAR": "0"}, clear=False):
            self.assertEqual(config._env_int("TEST_INT_VAR", 42, min_val=5), 5)

    def test_admin_diagnostics_endpoint_redacts_secrets(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = type("Cfg", (), {
                "accounts_file": os.path.join(td, "accounts.json"),
                "tasks_file": os.path.join(td, "tasks.json"),
                "api_keys_file": os.path.join(td, "api_keys.json"),
            })()
            st = Store(cfg)
            st.add_account({"hatch_sess": "super-secret-cookie"}, "diag-acc")
            st.add_api_key("diag-sub", "super-secret-subkey-1234")
            with patch.object(app, "store", st):
                status, _, body = asyncio.run(_asgi_request(
                    "GET", "/admin/diagnostics",
                    headers={"Authorization": "Bearer hc-test-key"},
                ))
            self.assertEqual(status, 200)
            text = body.decode("utf-8")
            self.assertNotIn("super-secret-cookie", text)
            self.assertNotIn("super-secret-subkey-1234", text)
            data = json.loads(text)
            for key in ("version", "accounts", "api_keys", "tasks", "storage"):
                self.assertIn(key, data)
            self.assertEqual(data["api_keys"]["total"], 1)

    def test_chat_model_access_checked_before_image_download(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = type("Cfg", (), {
                "accounts_file": os.path.join(td, "accounts.json"),
                "tasks_file": os.path.join(td, "tasks.json"),
                "api_keys_file": os.path.join(td, "api_keys.json"),
            })()
            st = Store(cfg)
            st.add_api_key("img-only", "img-only-secret-9999", allowed_models=["muse-image"])
            payload = {
                "model": "muse-spark",
                "messages": [{
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "describe"},
                        {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}},
                    ],
                }],
            }
            with patch.object(app, "store", st), patch.object(app, "_prepare_reference_images") as mock_prep:
                status, _, _ = asyncio.run(_asgi_request(
                    "POST", "/v1/chat/completions",
                    headers={"Authorization": "Bearer img-only-secret-9999", "Content-Type": "application/json"},
                    body=json.dumps(payload).encode(),
                ))
                mock_prep.assert_not_called()
            self.assertEqual(status, 403)

    def test_round8_ui_features_present(self):
        admin_html = (ROOT / "admin.html").read_text(encoding="utf-8")
        for needle in (
            "taskDetailDialog",
            "btnExportTasks",
            "btnTestAll",
            "btnCopyDiag",
            "copyDiagnostics",
        ):
            self.assertIn(needle, admin_html)

    def test_cdp_send_wraps_closed_socket_error(self):
        import cdp
        import threading
        fake = object.__new__(cdp.CDP)
        fake._id = 0
        fake._lock = threading.Lock()
        fake.timeout = 5.0
        class BrokenWS:
            def send(self, _):
                raise OSError("broken pipe")
        fake.ws = BrokenWS()
        with self.assertRaises(cdp.CDPConnectionClosed):
            fake.send("Runtime.evaluate", {"expression": "1"})

    def test_proxy_relay_accepts_utf8_credentials(self):
        from proxy import HTTPProxyRelay
        relay = HTTPProxyRelay({"server": "http://127.0.0.1:8080", "username": "用户", "password": "密码"})
        try:
            self.assertEqual(relay.username, "用户".encode("utf-8"))
            self.assertEqual(relay.password, "密码".encode("utf-8"))
            self.assertTrue(relay.url.startswith("http://127.0.0.1:"))
        finally:
            relay.close()

    def test_responses_and_messages_check_model_before_image_download(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = type("Cfg", (), {
                "accounts_file": os.path.join(td, "accounts.json"),
                "tasks_file": os.path.join(td, "tasks.json"),
                "api_keys_file": os.path.join(td, "api_keys.json"),
            })()
            st = Store(cfg)
            st.add_api_key("img-only", "img-only-r10-9999", allowed_models=["muse-image"])
            resp_payload = {
                "model": "muse-spark",
                "input": [{
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "hi"},
                        {"type": "input_image", "image_url": "https://example.com/a.png"},
                    ],
                }],
            }
            msg_payload = {
                "model": "muse-spark",
                "messages": [{
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "hi"},
                        {"type": "image", "source": {"type": "url", "url": "https://example.com/a.png"}},
                    ],
                }],
            }
            with patch.object(app, "store", st), patch.object(app, "_prepare_reference_images") as mock_prep:
                st_r, _, _ = asyncio.run(_asgi_request(
                    "POST", "/v1/responses",
                    headers={"Authorization": "Bearer img-only-r10-9999", "Content-Type": "application/json"},
                    body=json.dumps(resp_payload).encode(),
                ))
                st_m, _, _ = asyncio.run(_asgi_request(
                    "POST", "/v1/messages",
                    headers={"Authorization": "Bearer img-only-r10-9999", "Content-Type": "application/json"},
                    body=json.dumps(msg_payload).encode(),
                ))
                mock_prep.assert_not_called()
            self.assertEqual(st_r, 403)
            self.assertEqual(st_m, 403)

    def test_disable_error_accounts_endpoint(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = type("Cfg", (), {
                "accounts_file": os.path.join(td, "accounts.json"),
                "tasks_file": os.path.join(td, "tasks.json"),
            })()
            st = Store(cfg)
            a_ok = st.add_account({"hatch_sess": "s1"}, "ok-acc")
            st.mark(a_ok["id"], True, "ok")
            a_bad = st.add_account({"hatch_sess": "s2"}, "bad-acc")
            st.mark(a_bad["id"], False, "expired")
            with patch.object(app, "store", st):
                status, _, body = asyncio.run(_asgi_request(
                    "POST", "/admin/accounts/disable-error",
                    headers={"Authorization": "Bearer hc-test-key"},
                ))
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), {"ok": True, "disabled": 1})
            self.assertTrue(st.get_account(a_ok["id"])["enabled"])
            self.assertFalse(st.get_account(a_bad["id"])["enabled"])

    def test_round10_ui_features_present(self):
        admin_html = (ROOT / "admin.html").read_text(encoding="utf-8")
        for needle in ("rotateApiKey", "btnDisableErrorAccs", "disableErrorAccounts"):
            self.assertIn(needle, admin_html)

    def test_security_headers_and_media_svg_sandbox(self):
        status, headers, _ = asyncio.run(_asgi_request(
            "GET", "/admin/status",
            headers={"Authorization": "Bearer hc-test-key"},
        ))
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(headers.get("x-frame-options"), "DENY")
        self.assertEqual(headers.get("referrer-policy"), "no-referrer")
        self.assertEqual(headers.get("cache-control"), "no-store")

        with tempfile.TemporaryDirectory() as td:
            Path(td, "evil.svg").write_text("<svg><script>alert(1)</script></svg>", encoding="utf-8")
            fake_cfg = type("Cfg", (), {"media_dir": td})()
            with patch.object(app, "CFG", fake_cfg):
                st_m, hdr_m, _ = asyncio.run(_asgi_request("GET", "/v1/media/evil.svg"))
            self.assertEqual(st_m, 200)
            self.assertEqual(hdr_m.get("content-security-policy"), "default-src 'none'; sandbox")
            self.assertIn("application/octet-stream", hdr_m.get("content-type", ""))

    def test_auth_bruteforce_rate_limit_returns_429(self):
        orig_limit = app.CFG.auth_fail_limit
        app._AUTH_FAIL_BUCKETS.clear()
        try:
            with patch.object(app.CFG, "auth_fail_limit", 2):
                st1, _, _ = asyncio.run(_asgi_request("GET", "/admin/status", headers={"Authorization": "Bearer bad-1"}))
                st2, _, _ = asyncio.run(_asgi_request("GET", "/admin/status", headers={"Authorization": "Bearer bad-2"}))
                st3, hdr3, _ = asyncio.run(_asgi_request("GET", "/admin/status", headers={"Authorization": "Bearer bad-3"}))
                self.assertEqual(st1, 401)
                self.assertEqual(st2, 401)
                self.assertEqual(st3, 429)
                self.assertTrue(hdr3.get("retry-after"))
        finally:
            app._AUTH_FAIL_BUCKETS.clear()
            app.CFG.auth_fail_limit = orig_limit

    def test_admin_audit_log_records_events_without_secrets(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = type("Cfg", (), {
                "accounts_file": os.path.join(td, "accounts.json"),
                "tasks_file": os.path.join(td, "tasks.json"),
                "api_keys_file": os.path.join(td, "api_keys.json"),
            })()
            st = Store(cfg)
            app._AUDIT_LOG.clear()
            with patch.object(app, "store", st):
                st_c, _, body_c = asyncio.run(_asgi_request(
                    "POST", "/admin/apikeys",
                    headers={"Authorization": "Bearer hc-test-key", "Content-Type": "application/json"},
                    body=json.dumps({"name": "AuditKey", "key": "audit-secret-xyz-123"}).encode(),
                ))
                self.assertEqual(st_c, 200)
                kid = json.loads(body_c)["api_key"]["id"]
                st_r, _, _ = asyncio.run(_asgi_request(
                    "POST", f"/admin/apikeys/{kid}/rotate",
                    headers={"Authorization": "Bearer hc-test-key"},
                ))
                self.assertEqual(st_r, 200)
                st_a, _, body_a = asyncio.run(_asgi_request(
                    "GET", "/admin/audit?limit=10",
                    headers={"Authorization": "Bearer hc-test-key"},
                ))
            self.assertEqual(st_a, 200)
            text = body_a.decode("utf-8")
            self.assertNotIn("audit-secret-xyz-123", text)
            events = [e["event"] for e in json.loads(text)["events"]]
            self.assertIn("subkey_created", events)
            self.assertIn("subkey_rotated", events)

    def test_round11_ui_features_present(self):
        admin_html = (ROOT / "admin.html").read_text(encoding="utf-8")
        for needle in ("auditLogPanel", "loadAuditLog", "auditBody"):
            self.assertIn(needle, admin_html)


if __name__ == "__main__":
    unittest.main(verbosity=2)
