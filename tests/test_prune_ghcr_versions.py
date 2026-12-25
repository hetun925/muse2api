#!/usr/bin/env python3
"""Offline tests for GHCR two-version retention logic."""
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import prune_ghcr_versions as pruner


def v(idx: int, digest: str, tags: list[str], created: str) -> dict:
    return {"id": idx, "name": digest, "created_at": created,
            "metadata": {"container": {"tags": tags}}}


def main():
    versions = [
        v(1, "sha256:new", ["1.6.22", "v1.6.22"], "2026-12-25T10:00:00Z"),
        v(2, "sha256:new-child", [], "2026-12-25T10:00:00Z"),
        v(3, "sha256:latest-only", ["latest"], "2026-12-25T11:00:00Z"),
        v(4, "sha256:mid", ["1.6.21", "sha-abc1234"], "2026-12-25T09:00:00Z"),
        v(5, "sha256:mid-child", [], "2026-12-25T09:00:00Z"),
        v(6, "sha256:old", ["1.6.20"], "2026-12-25T08:00:00Z"),
        v(7, "sha256:old-child", [], "2026-12-25T08:00:00Z"),
        v(8, "sha256:orphan", ["sha-orphan"], "2026-12-20T08:00:00Z"),
        v(9, "sha256:main-latest", ["sha-def5678"], "2099-12-25T12:00:00Z"),
    ]
    roots, labels = pruner.choose_protected_roots(versions, keep_releases=2)
    assert labels == ["1.6.21", "1.6.22"], labels
    assert roots == {"sha256:new", "sha256:mid", "sha256:latest-only"}, roots

    graph = {
        "sha256:new": ["sha256:new-child"],
        "sha256:mid": ["sha256:mid-child"],
        "sha256:latest-only": [],
    }

    def fake_children(repo, ref, bearer):
        return graph.get(ref, [])

    with patch.object(pruner, "manifest_children", side_effect=fake_children):
        protected = pruner.collect_referenced_digests("owner/pkg", roots, "token")
    assert "sha256:new-child" in protected and "sha256:mid-child" in protected
    assert "sha256:old" not in protected and "sha256:old-child" not in protected
    print("PASS: GHCR retention keeps newest 2 releases + latest and their child manifests")


if __name__ == "__main__":
    main()
