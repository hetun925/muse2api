"""Regression tests for v1.25.0 Round 3: Pydantic temperature & cookie expires bool/non-finite rejection."""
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
os.environ.setdefault("MUSE2API_API_KEY", "test-key-v1250-r3")

from fastapi.testclient import TestClient
from pydantic import ValidationError

import app as muse_app


class TestRound3PydanticHardening(unittest.TestCase):
    def test_chat_and_anthropic_temperature_reject_bool_and_non_finite(self):
        for model_cls, base in (
            (muse_app.ChatRequest, {"prompt": "hi"}),
            (muse_app.AnthropicMessagesRequest, {"messages": []}),
        ):
            for bad in (True, False, float("nan"), float("inf"), float("-inf")):
                with self.assertRaises(ValidationError, msg=f"{model_cls.__name__} temp={bad!r}"):
                    model_cls(**base, temperature=bad)
            self.assertIsNone(model_cls(**base, temperature=None).temperature)
            self.assertEqual(model_cls(**base, temperature=0.7).temperature, 0.7)
            self.assertEqual(model_cls(**base, temperature=1).temperature, 1.0)

    def test_account_request_expires_rejects_bool_and_non_finite(self):
        for bad in (True, False, float("inf"), float("nan")):
            with self.assertRaises(ValidationError, msg=f"expires bad={bad!r}"):
                muse_app.AccountRequest(cookies={"hatch_sess": "x"}, expires={"hatch_sess": bad})
        ok = muse_app.AccountRequest(cookies={"hatch_sess": "x"}, expires={"hatch_sess": 1_900_000_000})
        self.assertEqual(ok.expires["hatch_sess"], 1_900_000_000)

    def test_http_422_on_bool_temperature_and_expires(self):
        client = TestClient(muse_app.app)
        hdrs = {"Authorization": f"Bearer {os.environ['MUSE2API_API_KEY']}"}
        r1 = client.post("/v1/chat/completions", json={"prompt": "hi", "temperature": True}, headers=hdrs)
        self.assertEqual(r1.status_code, 422)
        r2 = client.post(
            "/admin/accounts",
            json={"cookies": {"hatch_sess": "x"}, "expires": {"hatch_sess": True}},
            headers=hdrs,
        )
        self.assertEqual(r2.status_code, 422)


if __name__ == "__main__":
    unittest.main()
