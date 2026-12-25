"""Real Chromium regression for admin-panel & extension DOM XSS hardening.

Uses synthetic labels/filenames and a local fixture server; never calls Muse.
"""
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _browser_env import find_chromium, stop_process_tree
from cdp import CDP


def main():
    chromium = find_chromium()
    if not chromium:
        raise SystemExit("Chromium required; set MUSE2API_CHROMIUM to its executable")

    payload_label = "x');window.__pwned=(window.__pwned||0)+1;//"
    payload_name = "evil');window.__pwned=(window.__pwned||0)+1;//.png"
    html_bytes = (ROOT / "admin.html").read_bytes()
    popup_js = (ROOT / "extension" / "popup.js").read_text(encoding="utf-8")
    events = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            path = urlsplit(self.path).path
            if path in ("/", "/admin"):
                body, ctype = html_bytes, "text/html; charset=utf-8"
            elif path == "/popup.js":
                body, ctype = popup_js.encode("utf-8"), "application/javascript"
            elif path == "/popup.html":
                body = (ROOT / "extension" / "popup.html").read_bytes()
                ctype = "text/html; charset=utf-8"
            elif path == "/admin/accounts":
                body = json.dumps({
                    "accounts": [{"id": "acc123", "label": payload_label, "enabled": True,
                                  "ok": True, "cookie_count": 5, "expires_at": int(time.time()) + 3600}],
                    "stats": {"total": 1, "healthy": 1, "error": 0, "disabled": 0},
                }).encode()
                ctype = "application/json"
            elif path == "/admin/media":
                body = json.dumps({
                    "media": [{"name": payload_name, "kind": "image", "url": "/v1/media/x.png",
                               "bytes": 123, "mtime": int(time.time())}],
                    "count": 1,
                }).encode()
                ctype = "application/json"
            else:
                body = json.dumps({"browser_running": False, "base_url": "", "media_count": 1}).encode()
                ctype = "application/json"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            try:
                data = json.loads(raw)
            except ValueError:
                data = {"raw": raw.decode("utf-8", "replace")}
            events.append({"path": urlsplit(self.path).path, "body": data})
            body = json.dumps({"ok": True, "message": "ok", "removed": 0}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_PATCH(self):
            length = int(self.headers.get("Content-Length") or 0)
            events.append({"path": urlsplit(self.path).path,
                           "body": json.loads(self.rfile.read(length) or b"{}")})
            body = b'{"id":"acc123","label":"renamed"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_DELETE(self):
            events.append({"path": urlsplit(self.path).path})
            body = b'{"deleted":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    with tempfile.TemporaryDirectory(prefix="m2a-xss-", dir=Path.home(), ignore_cleanup_errors=True) as home:
        log_file = open(Path(home) / "chrome.log", "wb")
        proc = subprocess.Popen([
            chromium, "--headless=new", "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage",
            "--no-first-run", "--no-default-browser-check", "--remote-allow-origins=*",
            f"--remote-debugging-port={port}", f"--user-data-dir={Path(home) / 'browser'}", "about:blank",
        ], stdout=log_file, stderr=log_file, start_new_session=True)
        page = None
        try:
            import requests
            session = requests.Session()
            session.trust_env = False
            for _ in range(100):
                try:
                    tab = next(x for x in session.get(f"http://127.0.0.1:{port}/json/list", timeout=1).json()
                               if x.get("type") == "page")
                    page = CDP(tab["webSocketDebuggerUrl"], timeout=15)
                    break
                except Exception:
                    time.sleep(0.1)
            assert page, "Chromium DevTools not reachable"
            page.send("Page.enable")
            page.send("Runtime.enable")
            page.send("Page.addScriptToEvaluateOnNewDocument", {
                "source": "window.__pwned=0;window.prompt=()=>null;window.confirm=()=>true;"
            })
            page.send("Page.navigate", {"url": f"http://127.0.0.1:{server.server_port}/admin"})
            end = time.monotonic() + 20
            while time.monotonic() < end:
                if page.js("!!(window.loadPool && document.querySelector('#poolBody tr'))"):
                    break
                time.sleep(0.2)
            page.js("loadPool()", await_promise=True)
            time.sleep(0.5)
            count_before = page.js("document.querySelectorAll('#poolBody button').length")
            assert count_before == 8, f"expected 8 row buttons for layout compatibility, got {count_before}"
            page.js("document.querySelector('[data-pool-act=\"rename\"]').click()")
            time.sleep(0.2)
            assert page.js("window.__pwned") == 0, "XSS fired on rename click!"
            page.js("window.prompt = () => 'safe-new-label'")
            page.js("document.querySelector('[data-pool-act=\"rename\"]').click()")
            time.sleep(0.4)
            assert page.js("window.__pwned") == 0
            patch_ev = next((e for e in events if e["path"] == "/admin/accounts/acc123"), None)
            assert patch_ev and patch_ev["body"] == {"label": "safe-new-label"}, events
            page.js("const c = document.querySelector('[data-toggle-acc]'); c.checked = false; c.dispatchEvent(new Event('change'));")
            time.sleep(0.4)
            patch_ev2 = [e for e in events if e["path"] == "/admin/accounts/acc123"][-1]
            assert patch_ev2["body"] == {"enabled": False}, patch_ev2
            page.js("loadMedia()", await_promise=True)
            time.sleep(0.4)
            page.js("document.querySelector('[data-del-media]').click()")
            time.sleep(0.4)
            assert page.js("window.__pwned") == 0, "XSS fired on media delete!"
            del_ev = next((e for e in events if e["path"] == "/admin/media/delete"), None)
            assert del_ev and del_ev["body"] == {"names": [payload_name]}, del_ev
            page.send("Page.navigate", {"url": f"http://127.0.0.1:{server.server_port}/popup.html"})
            time.sleep(1.0)
            page.js("log('<img id=evilImg src=x onerror=\"window.__pwned++\">', 'bad')")
            assert page.js("!!document.getElementById('evilImg')") is False
            assert page.js("document.getElementById('log').textContent").startswith("<img id=evilImg")
            assert page.js("window.__pwned") == 0
            print("PASS: Chromium proves admin pool/media XSS payloads inert and extension log() escapes HTML")
        finally:
            if page:
                try:
                    page.send("Browser.close")
                except Exception:
                    pass
                page.close()
            stop_process_tree(proc)
            log_file.close()
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    main()
