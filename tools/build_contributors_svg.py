#!/usr/bin/env python3
"""Generate web/contributors.svg with the MUSE2API maintainer avatar badge."""
from __future__ import annotations

import base64
import html
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "web" / "contributors.svg"

# (login, github_uid)
CONTRIBUTORS = [
    ("hetun925", 314494230),
]


def fetch_avatar_data_uri(uid: int) -> str:
    url = f"https://avatars.githubusercontent.com/u/{uid}?s=112&v=4"
    req = urllib.request.Request(url, headers={"User-Agent": "muse2api-contributors-builder/1.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        ctype = (resp.headers.get("Content-Type") or "image/png").split(";", 1)[0].strip()
        raw = resp.read()
    return f"data:{ctype};base64," + base64.b64encode(raw).decode("ascii")


def build_svg() -> str:
    cols = min(7, max(1, len(CONTRIBUTORS)))
    cell_w = 118
    cell_h = 104
    pad_x = 16
    pad_y = 14
    r = 32
    rows = (len(CONTRIBUTORS) + cols - 1) // cols
    width = pad_x * 2 + cols * cell_w
    height = pad_y * 2 + rows * cell_h

    defs = []
    items = []
    for idx, (login, uid) in enumerate(CONTRIBUTORS):
        col = idx % cols
        row = idx // cols
        cx = pad_x + col * cell_w + cell_w // 2
        cy = pad_y + row * cell_h + r + 4
        img_x = cx - r
        img_y = cy - r
        clip_id = f"c{idx}"
        defs.append(f'    <clipPath id="{clip_id}"><circle cx="{cx}" cy="{cy}" r="{r}" /></clipPath>')
        data_uri = fetch_avatar_data_uri(uid)
        disp = login if len(login) <= 15 else (login[:14] + "…")
        esc_login = html.escape(login)
        esc_disp = html.escape(disp)
        items.extend([
            f'  <a href="https://github.com/{esc_login}" target="_blank">',
            f'    <title>@{esc_login}</title>',
            f'    <image x="{img_x}" y="{img_y}" width="{r*2}" height="{r*2}" '
            f'href="{data_uri}" clip-path="url(#{clip_id})" preserveAspectRatio="xMidYMid slice" />',
            f'    <circle cx="{cx}" cy="{cy}" r="{r}" fill="none" stroke="#8b949e" stroke-opacity="0.38" stroke-width="1.5" />',
            f'    <text x="{cx}" y="{cy + r + 17}" text-anchor="middle" '
            f'font-family="-apple-system,BlinkMacSystemFont,\'Segoe UI\',Helvetica,Arial,sans-serif" '
            f'font-size="11.5" fill="#8b949e">@{esc_disp}</text>',
            '  </a>',
        ])

    return "\n".join([
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" aria-label="MUSE2API Maintainer">',
        "  <defs>",
        *defs,
        "  </defs>",
        *items,
        "</svg>",
        "",
    ])


def main() -> None:
    svg = build_svg()
    OUTPUT.write_text(svg, encoding="utf-8")
    print(f"Generated {OUTPUT.relative_to(ROOT)} ({len(CONTRIBUTORS)} avatars, {len(svg.encode('utf-8'))} bytes)")


if __name__ == "__main__":
    main()
