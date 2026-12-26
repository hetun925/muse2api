"""Static consistency checks for version, Compose, Dockerfile, systemd and CI image builds."""
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]


def main():
    version = json.loads((ROOT / "version.json").read_text(encoding="utf-8"))["version"]
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    service = (ROOT / "deploy" / "muse2api.service").read_text(encoding="utf-8")
    nginx = (ROOT / "deploy" / "nginx.example.conf").read_text(encoding="utf-8")

    assert f"muse2api:{version}" in compose, f"Compose default image must match version.json {version}"
    assert not re.search(r"^version:", compose, re.M), "Compose top-level version field is obsolete"
    assert "MUSE2API_REPOSITORY=${MUSE2API_REPOSITORY:-hetun925/muse2api}" in compose
    assert "MUSE2API_MANAGED_DEPLOYMENT=${MUSE2API_MANAGED_DEPLOYMENT:-1}" in compose
    assert "./data/profiles:/root/muse2api-profiles" in compose
    assert f"ghcr.io/hetun925/muse2api:{version}" in readme, "README image tag must match version.json"
    for env_key in (
        "MUSE2API_PUBLIC_BASE", "MUSE2API_IMAGE_TIMEOUT",
        "MUSE2API_VIDEO_TIMEOUT", "MUSE2API_CHAT_TIMEOUT", "MUSE2API_CONCURRENCY",
        "MUSE2API_KEEPALIVE_DISABLED_ACCOUNTS", "MUSE2API_REF_IMAGE_LOCAL_FILES",
        "MUSE2API_REF_IMAGE_PRIVATE_FETCH", "MUSE2API_ESTIMATE_USAGE",
        "MUSE2API_TOOL_PROTOCOL", "MUSE2API_DOWNLOAD_TEMP_TTL",
        "MUSE2API_MEDIA_RETENTION_DAYS", "MUSE2API_MAX_TASKS",
    ):
        assert f"{env_key}=${{{env_key}:-" in compose, f"Compose must forward {env_key} from .env"
    assert "${MUSE2API_PORT:-18610}:18610" in compose, "Compose host port must be configurable via MUSE2API_PORT"
    assert "healthcheck:" in compose and "/healthz" in compose
    assert "MUSE2API_TOOL_PROTOCOL=" in (ROOT / ".env.example").read_text(encoding="utf-8")

    assert "ENV MUSE2API_DOCKER=1" in dockerfile
    assert "ARG APT_MIRROR=" in dockerfile and "ARG PIP_INDEX_URL=" in dockerfile
    assert "mirrors.aliyun.com" in dockerfile and "pypi.tuna.tsinghua.edu.cn" in dockerfile

    exec_line = next(ln for ln in service.splitlines() if ln.startswith("ExecStart="))
    assert "--host 0.0.0.0" not in exec_line and "MUSE2API_HOST" in exec_line, exec_line
    assert "MUSE2API_PORT" in exec_line, exec_line
    assert "EnvironmentFile=-/opt/muse2api/.env" in service

    assert 'proxy_set_header Connection "upgrade";' not in nginx
    assert "proxy_buffering off;" in nginx

    wf = ROOT / ".github" / "workflows" / "docker-ghcr.yml"
    assert wf.is_file(), "GitHub Actions GHCR build workflow is missing"
    text = wf.read_text(encoding="utf-8")
    assert "packages: write" in text and "ghcr.io/" in text and "docker/build-push-action@v6" in text
    assert "${{ github.ref }}" in text and "refs/tags/v*" in text, "Version tags must only be pushed for tag/dispatch builds"
    assert "prune_ghcr_versions.py" in text and "--keep-releases 2" in text, "GHCR build must prune to latest 2 versions"
    release_wf = ROOT / ".github" / "workflows" / "release.yml"
    assert release_wf.is_file(), "GitHub Release workflow is missing"
    release_text = release_wf.read_text(encoding="utf-8")
    assert 'tags:\n      - "v*"' in release_text and "contents: write" in release_text
    assert "gh release create" in release_text and "muse2api-extension.zip" in release_text

    app_src = (ROOT / "app.py").read_text(encoding="utf-8")
    assert "x-access-token:{token}@" not in app_src

    print("PASS: version/Compose/README, China mirror defaults, systemd host, Nginx SSE, CI and git-token consistency")


if __name__ == "__main__":
    main()

import asyncio, sys, os, tempfile
import shutil
from unittest.mock import patch
sys.path.insert(0, str(ROOT))
_tmp_root = ROOT / ".test-tmp"
_tmp_root.mkdir(parents=True, exist_ok=True)
_d = tempfile.mkdtemp(dir=str(_tmp_root))
os.environ.update(MUSE2API_HOME=_d, MUSE2API_PROFILE_ROOT=_d, MUSE2API_KEY="test-only")
import app

async def _check_bg():
    app.store.tasks = {}
    with patch.object(app, "_init_api_key"), patch.object(app, "_seed_overload_from_tasks", return_value=False), \
         patch.object(app, "_keepalive_loop", side_effect=lambda: asyncio.sleep(60)):
        await app._startup()
        assert len(app._BACKGROUND_TASKS) == 1, "background keepalive task must be strongly referenced"
        task = next(iter(app._BACKGROUND_TASKS))
        assert not task.done()
        await app._shutdown()
        assert task.done() and len(app._BACKGROUND_TASKS) == 0, "shutdown must cancel and reap background tasks"

asyncio.run(_check_bg())
shutil.rmtree(_d, ignore_errors=True)
try:
    _tmp_root.rmdir()
except OSError:
    pass
print("PASS: background keepalive task strong reference and graceful shutdown cancellation")
