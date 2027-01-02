"""Regression tests for v1.25.0 Round 4: MCP tool argument validation & ValidationError hygiene."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_TMP = tempfile.TemporaryDirectory()
os.environ.setdefault("MUSE2API_DATA_DIR", _TMP.name)
os.environ.setdefault("MUSE2API_API_KEY", "test-key-v1250-r4")

from fastapi.testclient import TestClient

import app as muse_app


class TestMcpValidation(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(muse_app.app)
        self.hdrs = {"Authorization": f"Bearer {os.environ['MUSE2API_API_KEY']}"}

    def _call_tool(self, name: str, arguments: dict):
        r = self.client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
            headers=self.hdrs,
        )
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["result"]

    def test_rejects_non_string_prompt(self):
        for bad in ({"bad": 1}, True, 123, ["a"]):
            res = self._call_tool("muse_chat", {"prompt": bad})
            self.assertTrue(res.get("isError"))
            self.assertIn("prompt 必须是字符串", res["content"][0]["text"])

    def test_rejects_bool_and_invalid_duration_in_estimate(self):
        for bad in (True, False, "abc"):
            res = self._call_tool("muse_estimate", {"model": "muse-video", "duration": bad})
            self.assertTrue(res.get("isError"))
            self.assertIn("duration 必须是整数", res["content"][0]["text"])

    def test_rejects_bool_n_in_generate_image(self):
        res = self._call_tool("muse_generate_image", {"prompt": "cat", "n": True})
        self.assertTrue(res.get("isError"))
        self.assertIn("n 必须是整数", res["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
