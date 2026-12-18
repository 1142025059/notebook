import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app.db as db
from app.ai import usage


class CacheTokenParseTest(unittest.TestCase):
    def test_parse_cache_tokens(self):
        # 两边都没给：全部算未命中（与旧口径一致）
        self.assertEqual(usage.parse_cache_tokens(1000, 0, 0), (0, 1000))
        # DeepSeek 两档都给
        self.assertEqual(usage.parse_cache_tokens(1000, 300, 700), (300, 700))
        # 只给命中：未命中用 prompt 补齐
        self.assertEqual(usage.parse_cache_tokens(1000, 300, 0), (300, 700))
        # 只给未命中：命中用 prompt 补齐
        self.assertEqual(usage.parse_cache_tokens(1000, 0, 700), (300, 700))
        # 两档之和与 prompt 对不上：以命中为准补齐未命中，不重复计费
        self.assertEqual(usage.parse_cache_tokens(1000, 300, 900), (300, 700))
        # 命中数超过 prompt：夹到 prompt 以内
        self.assertEqual(usage.parse_cache_tokens(1000, 1200, 0), (1000, 0))

    def test_normalize_usage_reads_deepseek_and_openai_fields(self):
        norm = usage.normalize_usage({
            "prompt_tokens": 17373, "completion_tokens": 1835,
            "prompt_cache_hit_tokens": 5760, "prompt_cache_miss_tokens": 11613,
        })
        self.assertEqual(norm["cache_hit_tokens"], 5760)
        self.assertEqual(norm["cache_miss_tokens"], 11613)
        self.assertTrue(norm["cache_reported"])

        norm = usage.normalize_usage({
            "prompt_tokens": 1000, "completion_tokens": 50,
            "prompt_tokens_details": {"cached_tokens": 400},
        })
        self.assertEqual(norm["cache_hit_tokens"], 400)
        self.assertEqual(norm["cache_miss_tokens"], 600)
        self.assertTrue(norm["cache_reported"])

        norm = usage.normalize_usage({"prompt_tokens": 1000, "completion_tokens": 50})
        self.assertEqual(norm["cache_hit_tokens"], 0)
        self.assertEqual(norm["cache_miss_tokens"], 1000)
        self.assertFalse(norm["cache_reported"])


class BillingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = patch.object(db, "DB_PATH", Path(self.tmp.name) / "test.db")
        self.patch.start()
        db.init_db()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_build_billing_matches_deepseek_example(self):
        """DeepSeek 网页端样例：命中 5760 / 未命中 11613 / 输出 1835 → 0.0190682 元。"""
        with db.db() as conn:
            bill = usage.build_billing(
                conn, capability="summary_ask",
                model="deepseek-v4.1-flash-1017",
                base_url="https://maas.qianwenaiapi.com/compatible-mode/v1",
                prompt_tokens=17373, completion_tokens=1835,
                cache_hit_tokens=5760, cache_miss_tokens=11613,
                context_window=200000,
            )
        self.assertEqual(bill["provider"], "maas.qianwenaiapi.com")
        self.assertEqual(bill["prices"],
                         {"cache_hit": 0.02, "cache_miss": 1.0, "output": 4.0})
        self.assertEqual(bill["amounts"],
                         {"cache_hit": 0.0001152, "cache_miss": 0.011613,
                          "output": 0.00734})
        self.assertEqual(bill["total"], 0.0190682)
        self.assertEqual(bill["context_used"], 19208)
        self.assertEqual(bill["context_used_pct"], 9.6)
        self.assertFalse(bill["estimated"])

    def test_estimate_and_record_use_cache_breakdown(self):
        with db.db() as conn:
            cost = usage.estimate(
                conn, usage.KIND_CHAT, "deepseek-v4.1-flash-1017",
                prompt_tokens=17373, completion_tokens=1835,
                cache_hit_tokens=5760, cache_miss_tokens=11613,
            )
            self.assertEqual(cost, 0.0190682)
            usage.record(
                conn, capability="summary_ask", model="deepseek-v4.1-flash-1017",
                provider="maas.qianwenaiapi.com", prompt_tokens=17373,
                completion_tokens=1835, cache_hit_tokens=5760,
                cache_miss_tokens=11613,
            )
            row = conn.execute("SELECT * FROM ai_usage ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(row["cache_hit_tokens"], 5760)
        self.assertEqual(row["cache_miss_tokens"], 11613)
        self.assertEqual(row["cost"], 0.0190682)

    def test_zero_cache_hit_price_falls_back_to_input_price(self):
        """缓存命中单价留 0 表示不享受折扣，按未命中价计。"""
        with db.db() as conn:
            usage.save_price(conn, "custom-model", input_per_1m=2,
                             output_per_1m=8, cache_hit_per_1m=0)
            cost = usage.estimate(conn, usage.KIND_CHAT, "custom-model",
                                  prompt_tokens=1000000, completion_tokens=0,
                                  cache_hit_tokens=400000, cache_miss_tokens=600000)
        self.assertEqual(cost, 2.0)

    def test_save_price_with_cache_hit_column(self):
        with db.db() as conn:
            usage.save_price(conn, "deepseek-v4.1-flash", input_per_1m=1,
                             output_per_1m=4, cache_hit_per_1m=0.02)
            prices = usage.price_map(conn)["deepseek-v4.1-flash"]
            self.assertTrue(prices["custom"])
            self.assertEqual(prices["cache_hit_per_1m"], 0.02)
            cost = usage.estimate(conn, usage.KIND_CHAT, "deepseek-v4.1-flash",
                                  prompt_tokens=1000, completion_tokens=1000,
                                  cache_hit_tokens=500, cache_miss_tokens=500)
        self.assertEqual(cost, round(500 / 1e6 * 0.02 + 500 / 1e6 * 1 + 1000 / 1e6 * 4, 8))


if __name__ == "__main__":
    unittest.main()
