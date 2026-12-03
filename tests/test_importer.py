"""AI 导入拆题：一次性解析（不分块）的回归测试。

重点守住两条：
1. 解析出多少道就交回多少道，不再被 30 这个硬上限静默截断；
2. 输出被模型长度上限截断时，捞出已完整的条目并明确告知，而不是整批报错。
"""

import json
import unittest
from unittest.mock import patch

from app.ai import importer
from app.ai.llm import AIError

CATS = [(1, "MySQL"), (2, "Redis")]
CFGS = [("base", "key", "model")]


def fake_stream(items=None, raw=None, calls=None):
    """chat_messages_stream 的替身：把整段文本一次性吐出来。"""
    text = raw if raw is not None else json.dumps(items, ensure_ascii=False)

    def _gen(messages, cfgs, timeout=0, max_tokens=0):
        if calls is not None:
            calls.append({"messages": messages, "max_tokens": max_tokens})
        yield text

    return _gen


def parse(text, **kwargs):
    with patch.object(importer, "load_prompt", lambda: "PROMPT"), \
         patch.object(importer, "chat_messages_stream", fake_stream(**kwargs)):
        return importer.parse_questions(text, CATS, CFGS)


class SingleCallTest(unittest.TestCase):
    def test_183_items_are_all_returned(self):
        """183 道就返回 183 道，不能被截成 30；而且只调一次模型。"""
        items = [{"category": "MySQL", "title": f"第 {i} 题：索引失效的场景"}
                 for i in range(1, 184)]
        calls = []
        rows, warning = parse("原文", items=items, calls=calls)

        self.assertEqual(len(rows), 183)
        self.assertEqual(warning, "")
        self.assertEqual(len(calls), 1, "应当只有一次模型调用，不分块不并发")

    def test_whole_text_goes_in_one_request(self):
        """原文整段一次送进去，不能有切块痕迹（段落编号之类的附加说明）。"""
        text = "\n".join(f"第 {i} 个知识点：……" for i in range(1, 400))
        calls = []
        parse(text, items=[{"category": "MySQL", "title": "题"}], calls=calls)

        user = calls[0]["messages"][1]["content"]
        self.assertIn("第 399 个知识点", user)
        self.assertNotIn("段，只整理这一段", user)

    def test_output_budget_follows_input_size(self):
        self.assertEqual(importer._output_budget("短"), importer.BASE_MAX_TOKENS)
        self.assertGreater(importer._output_budget("字" * 20000), importer.BASE_MAX_TOKENS)
        self.assertEqual(importer._output_budget("字" * 60000), importer.MAX_OUTPUT_TOKENS)

    def test_budget_is_passed_to_model(self):
        calls = []
        parse("字" * 20000, items=[{"category": "MySQL", "title": "题"}], calls=calls)
        self.assertGreater(calls[0]["max_tokens"], importer.BASE_MAX_TOKENS)


class TruncationTest(unittest.TestCase):
    def test_truncated_json_salvages_complete_items(self):
        """输出被截断：已完整的条目要救回来，并明确告知只拿到前几条。"""
        items = [{"category": "MySQL", "title": f"第 {i} 道题"} for i in range(1, 6)]
        full = json.dumps(items, ensure_ascii=False)
        cut = full[:len(full) - 30]

        rows, warning = parse("原文", raw=cut)

        self.assertEqual(len(rows), 4)
        self.assertIn("长度上限", warning)
        self.assertIn("4 道", warning)

    def test_unparseable_output_raises(self):
        with self.assertRaises(AIError) as ctx:
            parse("原文", raw="模型开始胡说八道，没有任何数组")
        self.assertIn("解析出题目", str(ctx.exception))

    def test_salvage_handles_escaped_quotes(self):
        raw = '[{"category":"A","title":"含\\"引号\\"的题"},{"category":"B","title":"半截'
        items = importer._salvage_items(raw)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["title"], '含"引号"的题')


class GuardTest(unittest.TestCase):
    def test_oversized_input_is_rejected(self):
        with self.assertRaises(AIError) as ctx:
            importer.parse_questions("字" * (importer.MAX_INPUT_CHARS + 1), CATS, CFGS)
        self.assertIn("分成几段", str(ctx.exception))

    def test_no_category_raises(self):
        with self.assertRaises(AIError):
            importer.parse_questions("原文", [], CFGS)


class MapItemsTest(unittest.TestCase):
    def test_duplicate_titles_are_deduped(self):
        rows, _ = parse("原文", items=[
            {"category": "MySQL", "title": "索引失效的场景"},
            {"category": "MySQL", "title": "索引失效的场景！"},
        ])
        self.assertEqual(len(rows), 1)

    def test_unknown_category_falls_back_to_first(self):
        rows, _ = parse("原文", items=[{"category": "Kafka", "title": "零拷贝是什么"}])
        self.assertEqual(rows[0]["category_id"], 1)

    def test_category_prefix_is_matched(self):
        rows, _ = parse("原文", items=[{"category": "Redis 基础", "title": "持久化"}])
        self.assertEqual(rows[0]["category_id"], 2)


if __name__ == "__main__":
    unittest.main()
