"""Regression tests for v1.25.0 Round 2: store analytics, cooldown, health, priority & subkey quota resilience."""
from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config import Config
from store import Store


class TestStoreRound2Resilience(unittest.TestCase):
    def test_get_daily_for_key_handles_corrupted_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            st = Store(Config(base_dir=tmp))
            today = time.strftime("%Y-%m-%d", time.localtime())
            st.analytics = {
                "daily": {
                    today: {
                        "by_key": {
                            "master": {
                                "calls": "bad",
                                "ok": True,
                                "fail": float("inf"),
                                "by_kind": {"chat": True, "video": "bad", "image": 3},
                            }
                        }
                    }
                },
                "hourly": {},
            }
            out = st.get_daily_for_key("master", 7)
            row = out[today]
            self.assertEqual(row["calls"], 0)
            self.assertEqual(row["ok"], 0)
            self.assertEqual(row["fail"], 0)
            self.assertEqual(row["by_kind"], {"chat": 0, "video": 0, "image": 3})

    def test_account_cooldown_health_and_priority_survive_corrupt_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            st = Store(Config(base_dir=tmp))
            a1 = st.add_account({"hatch_sess": "s1"}, label="A1")
            a2 = st.add_account({"hatch_sess": "s2"}, label="A2")
            for a in st.accounts:
                if a["id"] == a1["id"]:
                    a["video_cooldown_until"] = "bad"
                    a["video_quota_streak"] = True
                    a["video_timeout_streak"] = "x"
                    a["avg_latency_ms"] = "slow"
                    a["consecutive_failures"] = "bad"
                    a["circuit_open_until"] = "bad"
                    a["priority"] = "high"
                    a["use_count"] = True
            self.assertEqual(st.earliest_video_cooldown(), 0)
            self.assertTrue(st.has_non_cooling_video_account())
            st.mark_video_cooldown(a1["id"], "quota", mode="quota")
            st.clear_all_video_cooldowns()
            st.record_account_outcome(a1["id"], False, latency_ms=1200, reason="err")
            st.clear_all_circuit_breakers()
            picked = st.pick_account(record_use=False)
            self.assertIsNotNone(picked)
            self.assertIn(picked["id"], {a1["id"], a2["id"]})

    def test_subkey_quota_and_proxy_streak_survive_corrupt_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            st = Store(Config(base_dir=tmp))
            k = st.add_api_key("k1", "sk-test-r2-001")
            for rec in st.api_keys:
                if rec["id"] == k["id"]:
                    rec["daily_date"] = time.strftime("%Y-%m-%d", time.localtime())
                    rec["monthly_ym"] = time.strftime("%Y-%m", time.localtime())
                    rec["daily_limit"] = "bad"
                    rec["daily_count"] = True
                    rec["monthly_limit"] = "bad"
                    rec["monthly_count"] = "x"
                    rec["total_limit"] = True
                    rec["use_count"] = "bad"
            ok, msg = st.consume_api_key_quota(k["id"])
            self.assertTrue(ok, msg)
            allowed, _ = st.touch_api_key(k["id"])
            self.assertTrue(allowed)

            px = st.add_proxy("p1", {"server": "http://127.0.0.1:8080"})
            for p in st.proxies:
                if p["id"] == px["id"]:
                    p["status"] = {"fail_streak": "bad"}
            updated = st.update_proxy_test(px["id"], {"ok": False})
            self.assertEqual(updated["status"]["fail_streak"], 1)


if __name__ == "__main__":
    unittest.main()
