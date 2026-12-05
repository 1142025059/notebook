import json
import unittest

from app.ai.capabilities import get_default_scheme, get_prompt_roles, get_schemes
from app.ai.llm import AIError
from app.ai.reviewer import (Evaluation, Judgment, KeyPoint, Reference,
                             _quote_in_answer, compute_score, parse_evaluation,
                             parse_legacy_review, parse_reference)


def make_reference(core: int = 3, minor: int = 2) -> Reference:
    points = [KeyPoint(f"c{i}", f"核心要点 {i}", "core", "判定标准")
              for i in range(core)]
    points += [KeyPoint(f"m{i}", f"次要要点 {i}", "minor", "判定标准")
               for i in range(minor)]
    return Reference("标准回答", points)


def make_evaluation(reference: Reference, core_statuses, minor_statuses,
                    expression: str = "good") -> Evaluation:
    core = [point for point in reference.key_points if point.weight == "core"]
    minor = [point for point in reference.key_points if point.weight == "minor"]
    judgments = [Judgment(point.id, status) for point, status in zip(core, core_statuses)]
    judgments += [Judgment(point.id, status) for point, status in zip(minor, minor_statuses)]
    return Evaluation(judgments, expression, "评语")


class ComputeScoreTest(unittest.TestCase):
    def test_all_covered_good_is_five(self):
        reference = make_reference(3, 2)
        evaluation = make_evaluation(reference, ["covered"] * 3, ["covered"] * 2)
        score, reason = compute_score(reference, evaluation)
        self.assertEqual(score, 5)
        self.assertIn("最终 5 分", reason)

    def test_all_covered_poor_expression_is_four(self):
        reference = make_reference(3, 2)
        evaluation = make_evaluation(reference, ["covered"] * 3, ["covered"] * 2, "poor")
        self.assertEqual(compute_score(reference, evaluation)[0], 4)

    def test_minor_gap_is_four(self):
        reference = make_reference(3, 2)
        evaluation = make_evaluation(reference, ["covered"] * 3, ["covered", "missing"])
        self.assertEqual(compute_score(reference, evaluation)[0], 4)

    def test_one_core_missing_is_three(self):
        reference = make_reference(3, 2)
        evaluation = make_evaluation(reference, ["covered", "covered", "missing"],
                                     ["covered", "covered"])
        self.assertEqual(compute_score(reference, evaluation)[0], 3)

    def test_two_core_missing_is_two(self):
        reference = make_reference(3, 2)
        evaluation = make_evaluation(reference, ["covered", "missing", "missing"],
                                     ["covered", "covered"])
        self.assertEqual(compute_score(reference, evaluation)[0], 2)

    def test_core_wrong_is_one(self):
        reference = make_reference(3, 2)
        evaluation = make_evaluation(reference, ["covered", "wrong", "covered"],
                                     ["covered", "covered"])
        self.assertEqual(compute_score(reference, evaluation)[0], 1)

    def test_all_missing_is_zero(self):
        reference = make_reference(3, 2)
        evaluation = make_evaluation(reference, ["missing"] * 3, ["missing"] * 2)
        self.assertEqual(compute_score(reference, evaluation)[0], 0)

    def test_one_core_partial_is_three(self):
        reference = make_reference(3, 2)
        evaluation = make_evaluation(reference, ["covered", "partial", "covered"],
                                     ["covered", "covered"])
        self.assertEqual(compute_score(reference, evaluation)[0], 3)

    def test_two_core_partial_is_three(self):
        reference = make_reference(3, 2)
        evaluation = make_evaluation(reference, ["covered", "partial", "partial"],
                                     ["covered", "covered"])
        self.assertEqual(compute_score(reference, evaluation)[0], 3)

    def test_all_core_partial_is_two(self):
        reference = make_reference(3, 2)
        evaluation = make_evaluation(reference, ["partial"] * 3,
                                     ["covered"] * 2)
        self.assertEqual(compute_score(reference, evaluation)[0], 2)

    def test_all_core_missing_but_minor_covered_is_two(self):
        reference = make_reference(3, 2)
        evaluation = make_evaluation(reference, ["missing"] * 3, ["covered"] * 2)
        self.assertEqual(compute_score(reference, evaluation)[0], 2)


class ParseReferenceTest(unittest.TestCase):
    def _raw(self, core_idea=None, answer="标准回答"):
        data = {
            "standard_answer": answer,
            "key_points": [
                {"id": "kp1", "point": "要点一", "weight": "core",
                 "criteria": "讲清一", "common_mistakes": ""},
                {"id": "kp2", "point": "要点二", "weight": "core",
                 "criteria": "讲清二", "common_mistakes": ""},
                {"id": "kp3", "point": "要点三", "weight": "minor",
                 "criteria": "", "common_mistakes": ""},
            ],
        }
        if core_idea is not None:
            data["core_idea"] = core_idea
        return json.dumps(data, ensure_ascii=False)

    def test_valid_reference(self):
        raw = self._raw("1. 先说结论\n2. 再说为什么\n3. 最后说边界")
        reference = parse_reference(raw)
        self.assertEqual(len(reference.key_points), 3)
        self.assertEqual(reference.key_points[2].weight, "minor")
        self.assertTrue(reference.key_points[2].criteria)
        self.assertEqual(reference.core_idea, "1. 先说结论\n2. 再说为什么\n3. 最后说边界")

    def test_missing_core_idea_is_allowed(self):
        # 自定义提示词没要这个字段时只退化成一个没有速记的评审，不该让整次调用失败
        self.assertEqual(parse_reference(self._raw()).core_idea, "")

    def test_core_idea_lines_are_cleaned(self):
        raw = self._raw("  1. 先说结论  \n\n  2.   再说为什么\n")
        self.assertEqual(parse_reference(raw).core_idea, "1. 先说结论\n2. 再说为什么")

    def test_too_long_core_idea_is_cut_by_line(self):
        # 速记不该变成第二份标准回答：超长按行截断，不报错也不截半句
        long_line = "1. " + "很长的骨架句" * 40
        raw = self._raw(long_line + "\n2. 第二句")
        self.assertEqual(parse_reference(raw).core_idea, long_line)

    def test_core_idea_is_not_sent_to_evaluation(self):
        # 判定只看要点：核心思路不进 assistant 参考消息，省 token 也不干扰判定
        payload = parse_reference(self._raw("1. 骨架")).payload()
        self.assertNotIn("core_idea", payload)


    def test_requires_two_core_points(self):
        raw = json.dumps({
            "standard_answer": "标准回答",
            "key_points": [
                {"id": "kp1", "point": "要点一", "weight": "core",
                 "criteria": "讲清一"},
                {"id": "kp2", "point": "要点二", "weight": "minor",
                 "criteria": ""},
            ],
        }, ensure_ascii=False)
        with self.assertRaises(AIError):
            parse_reference(raw)

    def test_core_point_requires_criteria(self):
        raw = json.dumps({
            "standard_answer": "标准回答",
            "key_points": [
                {"id": "kp1", "point": "要点一", "weight": "core", "criteria": ""},
                {"id": "kp2", "point": "要点二", "weight": "core", "criteria": "讲清二"},
            ],
        }, ensure_ascii=False)
        with self.assertRaises(AIError):
            parse_reference(raw)


class ParseEvaluationTest(unittest.TestCase):
    def setUp(self):
        self.reference = make_reference(2, 1)
        self.answer = "回答里提到了核心要点 0 和核心要点 1。"

    def _raw(self, judgments, expression="good", comment="评语"):
        return json.dumps({"judgments": judgments, "expression": expression,
                           "comment": comment}, ensure_ascii=False)

    def test_valid_evaluation(self):
        raw = self._raw([
            {"point_id": "c0", "status": "covered",
             "quote": "核心要点 0", "reason": "答到了"},
            {"point_id": "c1", "status": "covered",
             "quote": "核心要点 1", "reason": "答到了"},
            {"point_id": "m0", "status": "missing", "quote": "", "reason": "没提"},
        ])
        evaluation = parse_evaluation(raw, self.reference, self.answer)
        self.assertEqual(len(evaluation.judgments), 3)
        self.assertEqual(evaluation.judgments[2].status, "missing")

    def test_missing_judgment_is_rejected(self):
        raw = self._raw([
            {"point_id": "c0", "status": "covered", "quote": "核心要点 0"},
        ])
        with self.assertRaises(AIError):
            parse_evaluation(raw, self.reference, self.answer)

    def test_quote_not_in_answer_is_rejected(self):
        raw = self._raw([
            {"point_id": "c0", "status": "covered", "quote": "回答里没有这句"},
            {"point_id": "c1", "status": "covered", "quote": "核心要点 1"},
            {"point_id": "m0", "status": "missing", "quote": ""},
        ])
        with self.assertRaises(AIError):
            parse_evaluation(raw, self.reference, self.answer)

    def test_status_alias_is_accepted(self):
        raw = self._raw([
            {"point_id": "c0", "status": "已覆盖", "quote": "核心要点 0"},
            {"point_id": "c1", "status": "partial", "quote": "核心要点 1"},
            {"point_id": "m0", "status": "缺失", "quote": ""},
        ])
        evaluation = parse_evaluation(raw, self.reference, self.answer)
        self.assertEqual(evaluation.judgments[0].status, "covered")
        self.assertEqual(evaluation.judgments[2].status, "missing")


class LegacyReviewTest(unittest.TestCase):
    def test_valid_legacy_review(self):
        raw = json.dumps({
            "standard_answer": "标准回答",
            "score": 2,
            "comment": "缺少要点",
        }, ensure_ascii=False)
        result = parse_legacy_review(raw)
        self.assertEqual(result.score, 2)
        self.assertEqual(result.scheme, "legacy")
        self.assertEqual(result.key_points, [])
        self.assertEqual(result.judgments, [])
        # 旧方案没有逐点判定，不该再塞一句方案说明当“评分依据”展示
        self.assertEqual(result.score_reason, "")

    def test_score_out_of_range_is_rejected(self):
        raw = json.dumps({"standard_answer": "答案", "score": 6, "comment": "评语"},
                         ensure_ascii=False)
        with self.assertRaises(AIError):
            parse_legacy_review(raw)

    def test_missing_answer_is_rejected(self):
        raw = json.dumps({"standard_answer": "", "score": 3, "comment": "评语"},
                         ensure_ascii=False)
        with self.assertRaises(AIError):
            parse_legacy_review(raw)


class QuoteMatchTest(unittest.TestCase):
    def test_ellipsis_joined_quotes_are_allowed(self):
        answer = "第一段内容。中间无关。第二段内容。"
        self.assertTrue(_quote_in_answer("第一段内容。…第二段内容。", answer))

    def test_unknown_quote_segment_is_rejected(self):
        answer = "第一段内容。中间无关。第二段内容。"
        self.assertFalse(_quote_in_answer("第一段内容。…不存在的第二段。", answer))


class SchemeTest(unittest.TestCase):
    def test_reviewer_schemes(self):
        self.assertEqual(get_default_scheme("reviewer"), "point")
        self.assertEqual([s["key"] for s in get_schemes("reviewer")],
                         ["point", "legacy"])

    def test_reviewer_prompt_roles_by_scheme(self):
        self.assertEqual([r["key"] for r in get_prompt_roles("reviewer", "point")],
                         ["reference", "evaluate"])
        self.assertEqual([r["key"] for r in get_prompt_roles("reviewer", "legacy")],
                         ["default"])

    def test_single_scheme_capability(self):
        self.assertEqual(get_default_scheme("importer"), "default")
        self.assertEqual([r["key"] for r in get_prompt_roles("importer")], ["default"])


if __name__ == "__main__":
    unittest.main()