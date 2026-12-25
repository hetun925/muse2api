"""Offline regressions for successful renewal cookie persistence and real status."""
import asyncio
import copy
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

with tempfile.TemporaryDirectory(prefix="muse-session-persist-") as home:
    os.environ.update(
        MUSE2API_HOME=home,
        MUSE2API_PROFILE_ROOT=home,
        MUSE2API_KEY="fixture-only",
    )
    import app

    now = int(time.time())
    exp = now + 48 * 3600
    acc = app.store.add_account(
        {
            "hatch_sess": "sess-old",
            "hatch_vml": "vml-keep",
            "__Host-hatch_one_tap": "dead-token",
            "datr": "browser-cookie",
        },
        label="persist",
        cookies_exp={"hatch_sess": now + 100, "hatch_vml": exp},
    )
    aid = acc["id"]
    app.store.mark_video_cooldown(aid, "fixture", mode="quota")
    before_persist = copy.deepcopy(app.store.get_account(aid))
    app._persist_session_cookies(
        aid,
        {"hatch_sess": "sess-new", "hatch_vml": "vml-keep", "datr": "browser-cookie"},
        {"hatch_sess": exp},
    )
    stored = app.store.get_account(aid)
    assert stored["cookies"]["hatch_sess"] == "sess-new"
    assert stored["cookies"]["hatch_vml"] == "vml-keep"
    assert stored["cookies_exp"]["hatch_vml"] == exp
    assert stored["cookies_exp"]["hatch_sess"] == exp
    assert "dead-token" not in stored["cookies"].values()
    assert "__Host-hatch_one_tap" not in stored["cookies"]
    assert stored.get("ok") == before_persist.get("ok")
    assert stored.get("last_keepalive") == before_persist.get("last_keepalive")
    assert stored.get("video_cooldown_until", 0) > now
    print("PASS successful renewal replaces the snapshot, prunes dead tokens and preserves account state")

    proxy = {"server": "http://127.0.0.1:9", "username": "", "password": ""}
    app.store.update_account(aid, proxy=copy.deepcopy(proxy), ok=None, note="")

    def fake_ip(self, url, **kwargs):
        assert url == "https://api.ipify.org?format=json"
        return SimpleNamespace(status_code=200, json=lambda: {"ip": "198.51.100.9"})

    rotated = {
        "ok": True,
        "status": "assigned",
        "cookies": {"hatch_sess": "sess-proxy-new", "hatch_vml": "vml-keep"},
        "cookies_exp": {"hatch_sess": exp, "hatch_vml": exp},
    }
    with patch("requests.Session.get", autospec=True, side_effect=fake_ip), \
            patch.object(app.engine, "renew_session_http", return_value=rotated):
        result = app.test_account_proxy(aid)
    stored = app.store.get_account(aid)
    assert result["ok"] is True and result["tested_saved_proxy"] is True, result
    assert stored["cookies"]["hatch_sess"] == "sess-proxy-new"
    assert stored["proxy_status"]["session_ok"] is True
    print("PASS proxy test persists renewed cookies and saves verified status for the same route")

    aid2 = app.store.add_account({"hatch_sess": "quota-sess"}, label="quota")["id"]
    app.store.mark(aid2, False, "stale-failure")
    with patch.object(app.engine, "start"), \
            patch.object(app.engine, "quota", return_value={"found": True, "plan": "Free plan"}):
        quota = asyncio.run(app.query_quota(aid2))
    stored = app.store.get_account(aid2)
    assert quota["found"] is True
    assert stored["ok"] is True and "额度读取成功" in stored["note"]
    assert stored["quota"]["plan"] == "Free plan"
    print("PASS quota success clears stale auth failure without fabricating quota data")

    aid3 = app.store.add_account({"hatch_sess": "sess-wire"}, label="wired")["id"]
    engine = app.MuseEngine(SimpleNamespace(profile_dir=os.environ["MUSE2API_HOME"], login_wait=1))
    engine.cookie_sink = app._persist_session_cookies
    page = SimpleNamespace(
        js=lambda script: "ready" if "readyState" in script else False,
        send=lambda *args, **kwargs: {},
        close=lambda: None,
    )
    wired = {
        "ok": True,
        "status": "assigned",
        "cookies": {"hatch_sess": "sess-wired-new"},
        "cookies_exp": {"hatch_sess": exp},
    }
    with patch.object(engine, "renew_session_http", return_value=wired), \
            patch.object(engine, "_open_page", return_value=page), \
            patch.object(engine, "_apply_cookies"), \
            patch.object(engine, "_wait_ws_ready", return_value=True):
        engine.ensure_page({"hatch_sess": "sess-wire"}, {}, account_id=aid3)
    assert app.store.get_account(aid3)["cookies"]["hatch_sess"] == "sess-wired-new"
    print("PASS engine success sink persists through the real application store")

    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "./data/profiles:/root/muse2api-profiles" in compose
    print("PASS Chromium profile directory is declared on the persistent data volume")
