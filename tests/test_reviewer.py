import json
import unittest

from app.ai.capabilities import get_default_scheme, get_prompt_roles, get_schemes
from app.ai.llm import AIError
from app.ai.reviewer import build_messages, parse_review


def review_raw(score=3, answer="标准回答", comment="评语", core_idea=None) -> str:
    data = {
        "standard_answer": answer,
        "score": score,
        "comment": comment,
    }
    if core_idea is not None:
        data["core_idea"] = core_idea
    return json.dumps(data, ensure_ascii=False)


class ParseReviewTest(unittest.TestCase):
    def test_valid_review(self):
        result = parse_review(review_raw(2, "标准回答", "缺少要点",
                                         "1. 先说结论\n2. 再说原因"))
        self.assertEqual(result.score, 2)
        self.assertEqual(result.comment, "缺少要点")
        self.assertEqual(result.standard_answer, "标准回答")
        self.assertEqual(result.core_idea, "1. 先说结论\n2. 再说原因")

    def test_score_out_of_range_is_rejected(self):
        with self.assertRaises(AIError):
            parse_review(review_raw(6))
        with self.assertRaises(AIError):
            parse_review(review_raw(-1))

    def test_missing_answer_is_rejected(self):
        with self.assertRaises(AIError):
            parse_review(review_raw(3, answer=""))

    def test_missing_comment_is_rejected(self):
        with self.assertRaises(AIError):
            parse_review(review_raw(3, comment=""))

    def test_missing_core_idea_is_allowed(self):
        # 自定义提示词没要这个字段时只退化成一个没有速记的评审，不该让整次调用失败
        self.assertEqual(parse_review(review_raw()).core_idea, "")

    def test_core_idea_lines_are_cleaned(self):
        raw = review_raw(core_idea="  1. 先说结论  \n\n  2.   再说为什么\n")
        self.assertEqual(parse_review(raw).core_idea, "1. 先说结论\n2. 再说为什么")

    def test_too_long_core_idea_is_cut_by_line(self):
        # 速记不该变成第二份标准回答：超长按行截断，不报错也不截半句
        long_line = "1. " + "很长的骨架句" * 40
        raw = review_raw(core_idea=long_line + "\n2. 第二句")
        self.assertEqual(parse_review(raw).core_idea, long_line)

    def test_non_json_is_rejected(self):
        with self.assertRaises(AIError):
            parse_review("这是一段纯文本，没有 JSON")


class ReviewMessagesTest(unittest.TestCase):
    def test_messages_carry_question_answer_and_prompt(self):
        messages = build_messages("TCP 拥塞控制怎么走？", "我答了慢启动", "网络")
        self.assertEqual(messages[0]["role"], "system")
        self.assertTrue(messages[0]["content"].strip())
        self.assertEqual(messages[1]["role"], "user")
        self.assertIn("网络", messages[1]["content"])
        self.assertIn("TCP 拥塞控制怎么走？", messages[1]["content"])
        self.assertIn("我答了慢启动", messages[1]["content"])


class SchemeTest(unittest.TestCase):
    def test_reviewer_is_single_scheme(self):
        # 逐点判定下线后只剩一套评审：单方案、单提示词
        self.assertEqual(get_default_scheme("reviewer"), "default")
        self.assertEqual([s["key"] for s in get_schemes("reviewer")], ["default"])
        self.assertEqual([r["key"] for r in get_prompt_roles("reviewer")], ["default"])

    def test_single_scheme_capability(self):
        self.assertEqual(get_default_scheme("importer"), "default")
        self.assertEqual([r["key"] for r in get_prompt_roles("importer")], ["default"])


if __name__ == "__main__":
    unittest.main()
