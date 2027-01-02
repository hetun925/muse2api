"""Regression tests for v1.25.0 Round 5: complete tab-docs EN i18n coverage & pure-LF admin.html."""
from __future__ import annotations

import json
import re
import subprocess
import sys
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_all_partials_zero_uncovered_static_chinese():
    src = (ROOT / "web" / "js" / "i18n.js").read_text(encoding="utf-8")

    en_block = src.split("const I18N_EN = {", 1)[1].split("const I18N_EN_HTML = {", 1)[0]
    seen_en: dict[str, int] = {}
    dups_en = []
    for idx, ln in enumerate(en_block.splitlines(), 1):
        m = re.match(r'^\s*"((?:[^"\\]|\\.)+)"\s*:', ln)
        if m:
            k = m.group(1)
            if k in seen_en:
                dups_en.append(f"{k} ({seen_en[k]}, {idx})")
            seen_en[k] = idx
    assert not dups_en, f"duplicate I18N_EN keys: {dups_en}"

    html_block = src.split("const I18N_EN_HTML = {", 1)[1].split("const I18N_EN_PATTERNS = ([", 1)[0]
    seen_html: dict[str, int] = {}
    dups_html = []
    for idx, ln in enumerate(html_block.splitlines(), 1):
        m = re.match(r'^\s*"((?:[^"\\]|\\.)+)"\s*:', ln)
        if m:
            k = m.group(1)
            if k in seen_html:
                dups_html.append(f"{k} ({seen_html[k]}, {idx})")
            seen_html[k] = idx
    assert not dups_html, f"duplicate I18N_EN_HTML keys: {dups_html}"

    pat_block = src.split("const I18N_EN_PATTERNS = ([", 1)[1].split("]).map(", 1)[0]
    pats = re.findall(r'\["((?:[^"\\]|\\.)+)",\s*"((?:[^"\\]|\\.)+)"\]', pat_block)
    assert pats and pats[-1][0] == r"([✓✗] )(.*)", f"catch-all must be last: {pats[-1] if pats else None}"

    js = """
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const noop = () => {};
const el = () => ({ value: 'zh', textContent: '', innerHTML: '', setAttribute: noop, getAttribute: () => null, addEventListener: noop, querySelectorAll: () => [], children: [] });
const ctx = {
  document: { getElementById: el, querySelectorAll: () => [], documentElement: { lang: 'zh' }, title: '', body: {}, createTreeWalker: () => ({ nextNode: () => null }) },
  navigator: { language: 'zh-CN' },
  NodeFilter: { SHOW_TEXT: 4 },
  localStorage: { getItem: () => null, setItem: noop },
  location: { search: '' },
  MutationObserver: class { observe(){} disconnect(){} },
  console
};
vm.createContext(ctx);
vm.runInContext(src + '\\nthis.__OUT__ = { en: Object.keys(I18N_EN), html: Object.keys(I18N_EN_HTML), patterns: I18N_EN_PATTERNS.map(p => [p[0].toString(), p[1]]) };', ctx);
console.log(JSON.stringify(ctx.__OUT__));
"""
    data = json.loads(subprocess.check_output(["node", "-e", js, str(ROOT / "web" / "js" / "i18n.js")], text=True, encoding="utf-8"))
    en_keys = set(data["en"])
    html_keys = set(data["html"])
    patterns = []
    for p_src, _ in data["patterns"]:
        m = re.match(r"^/(.*)/([a-z]*)$", p_src)
        if m and m.group(1) != r"([✓✗] )(.*)":
            patterns.append(re.compile(m.group(1), re.I if "i" in m.group(2) else 0))

    def covered(txt: str) -> bool:
        t = txt.strip()
        if not t or not re.search(r"[\u4e00-\u9fff]", t):
            return True
        if t in en_keys:
            return True
        return any(rx.fullmatch(t) for rx in patterns)

    class Sc(HTMLParser):
        def __init__(self):
            super().__init__()
            self.stack = []
            self.st = 0
            self.si = 0
            self.miss = []
        def handle_starttag(self, tag, attrs):
            ad = dict(attrs)
            i18n_id = ad.get("data-i18n")
            if tag in ("script", "style", "code", "pre"):
                self.st += 1
            if i18n_id:
                self.si += 1
                if i18n_id not in html_keys:
                    self.miss.append((f"MISSING data-i18n={i18n_id}", tag))
            self.stack.append((tag, bool(i18n_id)))
        def handle_endtag(self, tag):
            for i in range(len(self.stack) - 1, -1, -1):
                t, hi = self.stack[i]
                if t == tag:
                    self.stack.pop(i)
                    if t in ("script", "style", "code", "pre"):
                        self.st = max(0, self.st - 1)
                    if hi:
                        self.si = max(0, self.si - 1)
                    break
        def handle_data(self, data):
            if self.st or self.si:
                return
            t = data.strip()
            if t and not covered(t):
                self.miss.append((self.stack[-1][0] if self.stack else "root", t))

    for p in sorted((ROOT / "web" / "partials").glob("*.html")):
        sc = Sc()
        sc.feed(p.read_text(encoding="utf-8"))
        assert not sc.miss, f"uncovered static Chinese text in {p.name}: {sc.miss}"

    chk = subprocess.run([sys.executable, str(ROOT / "tools" / "build_admin.py"), "--check"], capture_output=True, text=True)
    assert chk.returncode == 0, chk.stdout + chk.stderr
    admin_b = (ROOT / "admin.html").read_bytes()
    assert b"\r\n" not in admin_b, "admin.html must use pure LF"
    print(f"PASS: all 8 partials zero uncovered static Chinese text ({len(en_keys)} exact, {len(html_keys)} HTML, {len(data['patterns'])} patterns)")


if __name__ == "__main__":
    test_all_partials_zero_uncovered_static_chinese()
    print("ALL v1.25.0 ROUND 5 TESTS PASSED")
