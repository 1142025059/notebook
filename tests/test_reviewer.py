import json
import unittest

from app.ai.llm import AIError
from app.ai.reviewer import (Evaluation, Judgment, KeyPoint, Reference,
                             compute_score, parse_evaluation, parse_reference)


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
    def test_valid_reference(self):
        raw = json.dumps({
            "standard_answer": "标准回答",
            "key_points": [
                {"id": "kp1", "point": "要点一", "weight": "core",
                 "criteria": "讲清一", "common_mistakes": ""},
                {"id": "kp2", "point": "要点二", "weight": "core",
                 "criteria": "讲清二", "common_mistakes": ""},
                {"id": "kp3", "point": "要点三", "weight": "minor",
                 "criteria": "", "common_mistakes": ""},
            ],
        }, ensure_ascii=False)
        reference = parse_reference(raw)
        self.assertEqual(len(reference.key_points), 3)
        self.assertEqual(reference.key_points[2].weight, "minor")
        self.assertTrue(reference.key_points[2].criteria)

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


if __name__ == "__main__":
    unittest.main()