"""Offline regression for CDP transport failure handling, timeouts and JS errors."""
import json
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import websocket
from cdp import CDP, CDPConnectionClosed, CDPError


class FakeWS:
    def __init__(self, frames=()):
        self.frames = list(frames)
        self.timeouts = []
        self.sent = []
        self.closed = False

    def settimeout(self, value):
        self.timeouts.append(value)

    def send(self, text):
        self.sent.append(json.loads(text))

    def recv(self):
        if not self.frames:
            raise websocket.WebSocketTimeoutException("timeout")
        item = self.frames.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def close(self):
        self.closed = True


def make_client(frames=(), timeout=1.0):
    fake = FakeWS(frames)
    with patch.object(websocket, "create_connection", return_value=fake):
        return CDP("ws://127.0.0.1:1/devtools/page/x", timeout=timeout), fake


class CDPHardeningTests(unittest.TestCase):
    def test_connection_closed_fails_fast(self):
        client, _ = make_client([websocket.WebSocketConnectionClosedException("gone")])
        t0 = time.monotonic()
        with self.assertRaises(CDPConnectionClosed):
            client.send("Runtime.evaluate", timeout=5.0)
        self.assertLess(time.monotonic() - t0, 0.5)

    def test_eof_none_fails_fast(self):
        client, _ = make_client([None])
        with self.assertRaises(CDPConnectionClosed):
            client.send("Page.enable", timeout=5.0)

    def test_oserror_during_recv_fails_fast(self):
        client, _ = make_client([OSError("broken pipe")])
        with self.assertRaises(CDPConnectionClosed):
            client.send("Page.enable", timeout=5.0)

    def test_timeout_and_timeout_zero_fallback(self):
        client, _ = make_client([])
        with self.assertRaises(TimeoutError):
            client.send("Slow.command", timeout=0.05)
        # timeout=0 must not be treated as "unlimited"; falls back to self.timeout.
        with self.assertRaises(TimeoutError):
            client.send("Slow.command", timeout=0)

    def test_pump_restores_socket_timeout_on_normal_and_error(self):
        client, fake = make_client(['{"method":"Page.loadEventFired"}', '{"method":"Page.frameNavigated"}'], timeout=77.0)
        seen = []
        client.pump(0.2, on_event=lambda ev: seen.append(ev["method"]), sock_timeout=0.01)
        self.assertEqual(seen, ["Page.loadEventFired", "Page.frameNavigated"])
        self.assertEqual(fake.timeouts[-1], 77.0)

        client2, fake2 = make_client([websocket.WebSocketConnectionClosedException("gone")], timeout=55.0)
        with self.assertRaises(CDPConnectionClosed):
            client2.pump(1.0, sock_timeout=0.01)
        self.assertEqual(fake2.timeouts[-1], 55.0)

    def test_js_exception_details_raise_cdp_error(self):
        response = {
            "id": 1,
            "result": {
                "result": {"type": "object", "subtype": "error"},
                "exceptionDetails": {"text": "Uncaught", "exception": {"description": "ReferenceError: boom is not defined"}},
            },
        }
        client, fake = make_client([json.dumps(response)])
        with self.assertRaises(CDPError) as cm:
            client.js("boom()")
        self.assertIn("ReferenceError", str(cm.exception))

    def test_normal_js_value(self):
        client, _ = make_client([json.dumps({"id": 1, "result": {"result": {"type": "number", "value": 42}}})])
        self.assertEqual(client.js("40 + 2"), 42)


if __name__ == "__main__":
    unittest.main(verbosity=2)
