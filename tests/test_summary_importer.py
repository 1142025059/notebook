"""知识总结 AI 导入：LLM 整理与截断兜底测试。"""

import json
import unittest
from unittest.mock import patch

from app.ai import summary_importer as si
from app.ai.llm import AIError

CATS = [(1, "MySQL"), (2, "Redis")]
CFGS = [("base", "key", "model")]


def fake_stream(raw=None, calls=None):
    def _gen(messages, cfgs, timeout=0, max_tokens=0, capability=""):
        if calls is not None:
            calls.append({"messages": messages, "max_tokens": max_tokens,
                          "capability": capability, "cfgs": cfgs})
        yield raw or ""
    return _gen


def parse(text, raw=None, fixed=0, calls=None):
    with patch.object(si, "load_prompt", lambda: "PROMPT"), \
         patch.object(si, "chat_messages_stream", fake_stream(raw=raw, calls=calls)):
        return si.parse_summary(text, CATS, CFGS, fixed)


class ParseSummaryTest(unittest.TestCase):
    def test_returns_draft_with_matched_category(self):
        calls = []
        raw = json.dumps({
            "title": "Redis 持久化",
            "category": "Redis",
            "content": "# Redis 持久化\n\n## RDB\n\n快照",
        }, ensure_ascii=False)
        draft, warning = parse("Redis 笔记素材", raw=raw, calls=calls)
        self.assertEqual(warning, "")
        self.assertEqual(draft["category_id"], 2)
        self.assertEqual(draft["title"], "Redis 持久化")
        self.assertTrue(draft["content"].startswith("# Redis 持久化"))
        self.assertEqual(calls[0]["capability"], "summary_importer")
        user = calls[0]["messages"][1]["content"]
        self.assertIn("MySQL", user)
        self.assertIn("Redis", user)
        self.assertIn("Redis 笔记素材", user)

    def test_fixed_category_is_honored_and_prompted(self):
        calls = []
        raw = json.dumps({"title": "MySQL 索引", "category": "Redis",
                          "content": "# MySQL 索引\n\n正文"}, ensure_ascii=False)
        draft, _ = parse("索引笔记", raw=raw, fixed=1, calls=calls)
        self.assertEqual(draft["category_id"], 1)
        self.assertIn("本次必须归入分类：MySQL", calls[0]["messages"][1]["content"])

    def test_unknown_category_falls_back_to_first(self):
        raw = json.dumps({"title": "Kafka", "category": "消息队列",
                          "content": "# Kafka\n\n正文"}, ensure_ascii=False)
        draft, _ = parse("Kafka 笔记", raw=raw)
        self.assertEqual(draft["category_id"], 1)

    def test_title_falls_back_to_h1_and_missing_h1_is_added(self):
        raw = json.dumps({"title": "", "category": "MySQL",
                          "content": "# 从一级标题取题\n\n正文"}, ensure_ascii=False)
        draft, _ = parse("素材", raw=raw)
        self.assertEqual(draft["title"], "从一级标题取题")

        raw = json.dumps({"title": "无一级标题", "category": "MySQL",
                          "content": "正文内容"}, ensure_ascii=False)
        draft, _ = parse("素材", raw=raw)
        self.assertTrue(draft["content"].startswith("# 无一级标题\n\n正文内容"))

    def test_output_budget_follows_input_size(self):
        self.assertEqual(si._output_budget("短"), si.BASE_MAX_TOKENS)
        self.assertGreater(si._output_budget("字" * 20000), si.BASE_MAX_TOKENS)
        self.assertEqual(si._output_budget("字" * 60000), si.MAX_OUTPUT_TOKENS)


class TruncatedOutputTest(unittest.TestCase):
    def test_truncated_json_salvages_partial_content_with_warning(self):
        full = json.dumps({
            "title": "长文章",
            "category": "Redis",
            "content": "# 长文章\n\n## 第一部分\n\n" + "内容" * 50,
        }, ensure_ascii=False)
        cut = full[:len(full) - 40]
        draft, warning = parse("长素材", raw=cut)
        self.assertEqual(draft["title"], "长文章")
        self.assertEqual(draft["category_id"], 2)
        self.assertIn("## 第一部分", draft["content"])
        self.assertIn("长度上限", warning)
        self.assertIn("不完整", warning)

    def test_unparseable_output_raises(self):
        with self.assertRaises(AIError) as ctx:
            parse("素材", raw="模型开始胡说八道，没有任何 JSON")
        self.assertIn("没有生成可用的知识总结", str(ctx.exception))

    def test_empty_content_raises(self):
        raw = json.dumps({"title": "只有标题", "category": "Redis",
                          "content": ""}, ensure_ascii=False)
        with self.assertRaises(AIError) as ctx:
            parse("素材", raw=raw)
        self.assertIn("正文为空", str(ctx.exception))


class GuardTest(unittest.TestCase):
    def test_oversized_input_is_rejected(self):
        with self.assertRaises(AIError) as ctx:
            parse("字" * (si.MAX_INPUT_CHARS + 1), raw="{}")
        self.assertIn("分成几篇", str(ctx.exception))

    def test_no_category_raises(self):
        with patch.object(si, "load_prompt", lambda: "PROMPT"):
            with self.assertRaises(AIError):
                si.parse_summary("素材", [], CFGS)


if __name__ == "__main__":
    unittest.main()