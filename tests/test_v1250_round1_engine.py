"""Regression tests for v1.25.0 Round 1: engine cookie expires, chat timeout & wait_ws_ready."""
from __future__ import annotations

import math
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import engine


class _FakePage:
    def __init__(self, cookies=None, js_result="ready"):
        self._cookies = cookies or []
        self._js_result = js_result

    def send(self, method, params=None, timeout=None):
        return {"result": {"cookies": self._cookies}}

    def js(self, expr):
        return self._js_result


class TestEngineRound1Hardening(unittest.TestCase):
    def test_parse_cookie_exp(self):
        fn = engine._parse_cookie_exp
        self.assertEqual(fn(None), -1)
        self.assertEqual(fn(True), -1)
        self.assertEqual(fn(False), -1)
        self.assertEqual(fn("bad"), -1)
        self.assertEqual(fn(float("inf")), -1)
        self.assertEqual(fn(float("-inf")), -1)
        self.assertEqual(fn(float("nan")), -1)
        self.assertEqual(fn(1_800_000_000.8), 1_800_000_000)

    def test_read_cookies_handles_bool_and_non_finite_expires(self):
        eng = engine.MuseEngine.__new__(engine.MuseEngine)
        eng.cfg = SimpleNamespace(site_url="https://muse.ai/")
        eng.page = _FakePage([
            {"name": "c_true", "value": "1", "expires": True, "domain": ".muse.ai"},
            {"name": "c_false", "value": "2", "expires": False, "domain": ".muse.ai"},
            {"name": "c_inf", "value": "3", "expires": float("inf"), "domain": ".muse.ai"},
            {"name": "c_nan", "value": "4", "expires": float("nan"), "domain": ".muse.ai"},
            {"name": "c_bad", "value": "5", "expires": "nope", "domain": ".muse.ai"},
            {"name": "c_ok", "value": "6", "expires": 1_900_000_000.5, "domain": ".muse.ai"},
        ])
        got = eng.read_cookies()
        for k in ("c_true", "c_false", "c_inf", "c_nan", "c_bad"):
            self.assertEqual(got[k]["expires"], -1)
        self.assertEqual(got["c_ok"]["expires"], 1_900_000_000)

    def test_parse_timeout_sec(self):
        fn = engine._parse_timeout_sec
        self.assertEqual(fn(None, 300), 300)
        self.assertEqual(fn(True, 300), 300)
        self.assertEqual(fn(False, 300), 300)
        self.assertEqual(fn(0, 300), 300)
        self.assertEqual(fn(-10, 300), 300)
        self.assertEqual(fn(float("inf"), 300), 300)
        self.assertEqual(fn(float("nan"), 300), 300)
        self.assertEqual(fn("bad", 300), 300)
        self.assertEqual(fn("45", 300), 45)
        self.assertEqual(fn(120, 300), 120)
        self.assertTrue(math.isfinite(fn(1e500, 300)))

    def test_wait_ws_ready_handles_bad_timeouts(self):
        eng = engine.MuseEngine.__new__(engine.MuseEngine)
        page = _FakePage(js_result="ready")
        for bad in (float("nan"), float("inf"), True, False, -5):
            self.assertTrue(eng._wait_ws_ready(page, timeout=bad))


if __name__ == "__main__":
    unittest.main()
