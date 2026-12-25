"""Offline regression for cookie expiry accuracy, media/task guards and updater safety."""
import asyncio
import io
import os
from pathlib import Path
import sys
import tarfile
import tempfile
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
HOME = tempfile.TemporaryDirectory(prefix="m2a-api-sec-")
os.environ.update(MUSE2API_HOME=HOME.name, MUSE2API_PROFILE_ROOT=HOME.name, MUSE2API_KEY="test-only")

import app
from test_media_delete import Client


def run():
    now = int(time.time())
    acc = app.store.add_account(
        {"hatch_sess": "old_sess", "hatch_vml": "old_vml"}, "exp-test",
        cookies_exp={"hatch_sess": now + 3600, "hatch_vml": now + 1800})
    aid = acc["id"]
    app.update_cookies(aid, {"cookie_header": "hatch_sess=new_sess; hatch_vml=new_vml"})
    upd = app.store.get_account(aid)
    assert upd["cookies"]["hatch_sess"] == "new_sess"
    assert not upd.get("cookies_exp"), f"stale cookies_exp leaked into new session: {upd.get('cookies_exp')}"
    assert upd["expires_at"] >= now
    assert upd["expiry_anchor"] >= now

    app.store.update_account(aid, cookies_exp={"hatch_sess": now + 50000})
    app.update_cookies(aid, {"cookies": {"hatch_sess": "new_sess", "extra": "fresh"}})
    upd2 = app.store.get_account(aid)
    assert upd2["cookies_exp"].get("hatch_sess") == now + 50000
    assert "extra" not in upd2["cookies_exp"]

    app.update_cookies(aid, {"cookies": {"hatch_sess": "newer_sess"}, "expires": {"hatch_sess": now + 9999}})
    assert app.store.get_account(aid)["cookies_exp"]["hatch_sess"] == now + 9999

    async def api_checks():
        async with Client(app.app, {"Authorization": "Bearer test-only"}) as client:
            for bad in ({"cookies": "not-a-dict"}, {"expires": [1]}, {"cookies": {}}, {"cookie_header": 12345}):
                r = await client.post(f"/admin/accounts/{aid}/cookies", json_data=bad)
                assert r.status_code == 400, (bad, r.status_code, r.body)
            missing = await client.post("/admin/accounts/does-not-exist/cookies", json_data={"cookie_header": "hatch_sess=a"})
            assert missing.status_code == 404
            t = app.store.create_task("image", "pic")
            rv = await client.get(f"/v1/videos/{t['id']}")
            assert rv.status_code == 404, rv.status_code
            rc = await client.get(f"/v1/videos/{t['id']}/content")
            assert rc.status_code == 404
            rneg = await client.post("/admin/tasks/clear", json_data={"keep": "oops"})
            assert rneg.status_code == 400
            rlist = await client.post("/admin/tasks/clear", json_data=[])
            assert rlist.status_code == 200
            Path(app.CFG.media_dir).mkdir(parents=True, exist_ok=True)
            hidden = Path(app.CFG.media_dir) / ".secret"
            hidden.write_text("secret", encoding="utf-8")
            assert (await client.get("/v1/media/.secret")).status_code == 400
            assert (await client.post("/admin/media/delete", json_data={"names": [".secret"]})).json()["removed"] == 0
            hidden.unlink()

            # /v1/images/edits must return OpenAI-style 400 (never 500) for malformed input.
            for body, ctype in (
                (b'{"prompt":"x","timeout":9999}', "application/json"),
                (b'{"prompt":"x","timeout":"abc"}', "application/json"),
                (b'not-json', "application/json"),
                (b'[]', "application/json"),
            ):
                r_edit = await client.request("POST", "/v1/images/edits", body=body, headers={"content-type": ctype})
                assert r_edit.status_code == 400, (body, r_edit.status_code, r_edit.body)
                assert "error" in r_edit.json(), r_edit.body
            outside = Path(HOME.name) / "outside.txt"
            outside.write_text("outside-secret", encoding="utf-8")
            link = Path(app.CFG.media_dir) / "linked.txt"
            try:
                os.symlink(str(outside), str(link))
                try:
                    rlink = await client.get("/v1/media/linked.txt")
                    assert rlink.status_code in (400, 404), rlink.status_code
                finally:
                    link.unlink()
            except OSError:
                pass

    asyncio.run(api_checks())

    lock = app.ConcurrencyLock(1)
    assert lock.acquire(blocking=False, timeout=0.5) is True
    assert lock.acquire(blocking=False, timeout=0.5) is False
    lock.release()

    fake_home = Path(HOME.name) / "fake_git_repo"
    fake_home.mkdir(exist_ok=True)
    with patch.object(app, "BASE_DIR", str(fake_home)):
        app._ensure_git_repo(token="ghp_should_not_persist")
    cfg_text = (fake_home / ".git" / "config").read_text(encoding="utf-8")
    assert "ghp_should_not_persist" not in cfg_text and "x-access-token" not in cfg_text, cfg_text

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, content in (("pkg/version.json", b'{"version":"1.0.0"}'),
                              ("pkg/.env", b"EVIL=1"),
                              ("pkg/data/accounts.json", b"{}")):
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tf.addfile(info, io.BytesIO(content))
        link_info = tarfile.TarInfo("pkg/tools/evil_link")
        link_info.type = tarfile.SYMTYPE
        link_info.linkname = "/etc/passwd"
        tf.addfile(link_info)
        drive_info = tarfile.TarInfo("pkg/C:/evil.txt")
        payload = b"drive"
        drive_info.size = len(payload)
        tf.addfile(drive_info, io.BytesIO(payload))
    tar_bytes = buf.getvalue()

    class FakeResp:
        status_code = 200
        content = tar_bytes

    upgrade_home = Path(HOME.name) / f"upgrade_target_{time.time_ns()}"
    upgrade_home.mkdir(exist_ok=True)
    with patch.object(app, "MANAGED_DEPLOYMENT", False), \
         patch.object(app, "BASE_DIR", str(upgrade_home)), \
         patch.object(app.store, "tasks", {}), \
         patch.object(app.GEN_LOCK, "locked", return_value=False), \
         patch.object(app, "_check_update_sync", return_value={
             "remote_commit": "c" * 40, "remote_version": "1.0.0", "local_version": "1.6.20", "remote_sha": "c" * 7}), \
         patch("requests.get") as mocked_get:
        try:
            app._upgrade_from_github_sync()
            raise AssertionError("downgrade must be rejected")
        except app.HTTPException as exc:
            assert exc.status_code == 409, exc.status_code
        mocked_get.assert_not_called()

    with patch.object(app, "MANAGED_DEPLOYMENT", False), \
         patch.object(app, "BASE_DIR", str(upgrade_home)), \
         patch.object(app.store, "tasks", {}), \
         patch.object(app.GEN_LOCK, "locked", return_value=False), \
         patch.object(app, "_ensure_git_repo", side_effect=RuntimeError("force tarball")), \
         patch.object(app, "_git", side_effect=RuntimeError("force tarball")), \
         patch.object(app, "_check_update_sync", return_value={
             "remote_commit": "d" * 40, "remote_version": "1.6.21", "local_version": "1.6.20", "remote_sha": "d" * 7}), \
         patch.object(app, "_github_update_get", return_value=FakeResp()):
        res = app._upgrade_from_github_sync()
        assert res["via"] == "tarball", res
        assert (upgrade_home / "version.json").is_file()
        assert not (upgrade_home / ".env").exists()
        assert not (upgrade_home / "data" / "accounts.json").exists()
        assert not (upgrade_home / "tools" / "evil_link").exists()
        assert not (upgrade_home / "C").exists()
        assert all(p.resolve().is_relative_to(upgrade_home.resolve()) for p in upgrade_home.rglob("*"))

    print("PASS: cookie expiry isolation, API input guards, non-blocking lock, git token hygiene and updater hardening")


if __name__ == "__main__":
    run()
