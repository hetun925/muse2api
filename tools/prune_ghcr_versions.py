#!/usr/bin/env python3
"""Keep only the newest N semantic release versions (+ the tag they point to) in GHCR.

Never deletes a child platform manifest or attestation manifest that is still
referenced by a retained tag, and skips recent untagged pushes (grace period) so
overlapping CI builds are never broken mid-push.

Usage:
  python tools/prune_ghcr_versions.py --owner <user> --package <name> --token <pat> \
      --keep-releases 2 [--dry-run]
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

SEMVER_TAG_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")


def _http_json(url: str, headers: dict, method: str = "GET"):
    req = urllib.request.Request(url, method=method, headers={"User-Agent": "muse2api-ghcr-pruner", **headers})
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = resp.read()
        return resp.status, json.loads(body) if body else None


def list_versions(api_base: str, scope: str, owner: str, package: str, token: str) -> list[dict]:
    owner_q = urllib.parse.quote(owner, safe="")
    prefix = f"{api_base}/users/{owner_q}" if scope == "user" else f"{api_base}/orgs/{owner_q}"
    base = f"{prefix}/packages/container/{urllib.parse.quote(package, safe='')}/versions"
    out: list[dict] = []
    page = 1
    while True:
        _, batch = _http_json(f"{base}?per_page=100&page={page}", {
            "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
        })
        if not batch:
            break
        out.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return out


def get_bearer(owner: str, token: str, image_repo: str) -> str:
    basic = base64.b64encode(f"{owner}:{token}".encode()).decode()
    _, data = _http_json(
        f"https://ghcr.io/token?scope=repository:{image_repo}:pull",
        {"Authorization": f"Basic {basic}"},
    )
    return data["token"]


def manifest_children(image_repo: str, ref: str, bearer: str) -> list[str]:
    _, data = _http_json(f"https://ghcr.io/v2/{image_repo}/manifests/{ref}", {
        "Authorization": f"Bearer {bearer}",
        "Accept": (
            "application/vnd.oci.image.index.v1+json, "
            "application/vnd.docker.distribution.manifest.list.v2+json, "
            "application/vnd.oci.image.manifest.v1+json, "
            "application/vnd.docker.distribution.manifest.v2+json"
        ),
    })
    return [m["digest"] for m in (data or {}).get("manifests", []) if m.get("digest")]


def collect_referenced_digests(image_repo: str, root_digests: set[str], bearer: str) -> set[str]:
    protected = set(root_digests)
    queue = list(root_digests)
    while queue:
        digest = queue.pop()
        try:
            for child in manifest_children(image_repo, digest, bearer):
                if child not in protected:
                    protected.add(child)
                    queue.append(child)
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                print(f"  WARN: could not read manifest {digest[:19]}: HTTP {exc.code}", file=sys.stderr)
    return protected


def parse_time(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def choose_protected_roots(versions: list[dict], keep_releases: int = 2) -> tuple[set[str], list[str]]:
    best_per_release: dict[tuple[int, int, int], dict] = {}
    for v in versions:
        tags = v.get("metadata", {}).get("container", {}).get("tags", [])
        for tag in tags:
            m = SEMVER_TAG_RE.match(tag)
            if m:
                key = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
                prev = best_per_release.get(key)
                if prev is None or parse_time(v["created_at"]) >= parse_time(prev["created_at"]):
                    best_per_release[key] = v
    kept_keys = sorted(best_per_release.keys(), reverse=True)[:max(0, keep_releases)]
    roots = {best_per_release[k]["name"] for k in kept_keys}
    for v in versions:
        tags = v.get("metadata", {}).get("container", {}).get("tags", [])
        if "latest" in tags:
            roots.add(v["name"])
    labels = sorted(".".join(map(str, k)) for k in kept_keys)
    return roots, labels


def main() -> int:
    p = argparse.ArgumentParser(description="Prune old GHCR package versions safely.")
    p.add_argument("--owner", required=True)
    p.add_argument("--package", required=True)
    p.add_argument("--token", default=os.environ.get("GHCR_TOKEN") or os.environ.get("GITHUB_TOKEN") or "")
    p.add_argument("--scope", choices=["user", "orgs"], default="user")
    p.add_argument("--keep-releases", type=int, default=2)
    p.add_argument("--grace-minutes", type=int, default=60)
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    if not args.token:
        p.error("--token is required (or set GHCR_TOKEN / GITHUB_TOKEN)")

    image_repo = f"{args.owner}/{args.package}".lower()
    versions = list_versions("https://api.github.com", args.scope, args.owner, args.package, args.token)
    root_digests, kept_labels = choose_protected_roots(versions, args.keep_releases)
    bearer = get_bearer(args.owner, args.token, image_repo)
    protected_digests = collect_referenced_digests(image_repo, root_digests, bearer)

    now = time.time()
    to_delete = []
    for v in versions:
        if v["name"] in protected_digests:
            continue
        tags = v.get("metadata", {}).get("container", {}).get("tags", [])
        age = now - parse_time(v["created_at"])
        # Non-release tags (like sha-*) on unprotected manifests are removed
        # immediately; untagged child/orphan entries respect the grace window.
        if not tags and age < args.grace_minutes * 60:
            continue
        to_delete.append(v)

    kept_tags = []
    for v in versions:
        if v["name"] in protected_digests:
            kept_tags.extend(v.get("metadata", {}).get("container", {}).get("tags", []))
    print(f"GHCR {image_repo}: total_entries={len(versions)}, kept_semver={kept_labels}, protected_tags={sorted(set(kept_tags))}")
    print(f"{'DRY-RUN would delete' if args.dry_run else 'Deleting'} {len(to_delete)} stale version entries:")
    for v in to_delete:
        tags = v.get("metadata", {}).get("container", {}).get("tags", [])
        print(f"  - id={v['id']} tags={tags} digest={v['name'][:19]} created={v['created_at']}")
        if args.dry_run:
            continue
        owner_q = urllib.parse.quote(args.owner, safe="")
        url = (
            (f"https://api.github.com/users/{owner_q}" if args.scope == "user" else f"https://api.github.com/orgs/{owner_q}")
            + "/packages/container/"
            f"{urllib.parse.quote(args.package, safe='')}/versions/{v['id']}"
        )
        for attempt in range(3):
            try:
                _http_json(url, {"Authorization": f"Bearer {args.token}", "Accept": "application/vnd.github+json"}, method="DELETE")
                break
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    break
                if exc.code in (401, 403):
                    print(
                        f"  WARN: token lacks delete:packages permission (HTTP {exc.code}); "
                        "grant delete:packages on the GHCR_TOKEN secret to enable auto-pruning. Skipping remaining deletions.",
                        file=sys.stderr,
                    )
                    return 0
                if attempt == 2:
                    print(f"  WARN: failed to delete {v['id']}: HTTP {exc.code}", file=sys.stderr)
                else:
                    time.sleep(2 * (attempt + 1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
