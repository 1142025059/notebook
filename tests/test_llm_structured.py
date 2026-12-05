import json
import unittest
from unittest.mock import patch

from app.ai import llm, reviewer
from app.ai.llm import (AIError, _NONSTREAM_EXTRAS, _STREAM_EXTRAS, _with_schema,
                        chat_messages, chat_messages_stream, response_format)
from app.ai.resume_quiz import TURN_SCHEMA
from app.ai.review_debate import debate_schema
from app.ai.reviewer import (LEGACY_SCHEMA, REFERENCE_SCHEMA, evaluation_schema)


class FakeResponse:
    """够用的 SSE 响应替身：只支持 with 和逐行迭代。"""

    def __init__(self, lines: list[bytes]):
        self.lines = lines

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __iter__(self):
        return iter(self.lines)


SSE_OK = [b'data: {"choices":[{"delta":{"content":"ok"}}]}\n',
          b'data: [DONE]\n']


class SchemaParamTest(unittest.TestCase):
    """结构化输出参数：支持就带，明确被拒就摘掉并记住，下次不再试。"""

    def setUp(self):
        with llm._STRUCTURED_LOCK:
            llm._STRUCTURED_UNSUPPORTED.clear()

    def tearDown(self):
        with llm._STRUCTURED_LOCK:
            llm._STRUCTURED_UNSUPPORTED.clear()

    def test_response_format_wraps_strict_schema(self):
        rf = response_format(TURN_SCHEMA)
        self.assertEqual(rf["type"], "json_schema")
        self.assertTrue(rf["json_schema"]["strict"])
        self.assertEqual(rf["json_schema"]["name"], "qa_turn")
        self.assertEqual(rf["json_schema"]["schema"], TURN_SCHEMA)

    def test_schema_is_tried_before_plain_request(self):
        extras = _with_schema(_NONSTREAM_EXTRAS, TURN_SCHEMA)
        self.assertEqual(len(extras), len(_NONSTREAM_EXTRAS) * 2)
        # 前一半带 response_format，后一半是不带的原始候选（兜底顺序）
        for extra in extras[:len(_NONSTREAM_EXTRAS)]:
            self.assertIn("response_format", extra)
        for extra in extras[len(_NONSTREAM_EXTRAS):]:
            self.assertNotIn("response_format", extra)

    def test_no_schema_keeps_original_candidates(self):
        self.assertEqual(_with_schema(_NONSTREAM_EXTRAS, None), _NONSTREAM_EXTRAS)

    def test_chat_messages_sends_schema(self):
        sent = []

        def fake_request(base, key, path, payload, timeout):
            sent.append(json.loads(payload))
            return {"choices": [{"message": {"content": "ok"}}]}

        with patch.object(llm, "_request", side_effect=fake_request):
            text = chat_messages([{"role": "user", "content": "hi"}],
                                 [("https://api.example/v1", "k", "m")],
                                 schema=TURN_SCHEMA)
        self.assertEqual(text, "ok")
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["response_format"]["json_schema"]["name"], "qa_turn")

    def test_falls_back_and_remembers_rejection(self):
        sent = []

        def fake_request(base, key, path, payload, timeout):
            body = json.loads(payload)
            sent.append(body)
            if "response_format" in body:
                raise AIError('HTTP Error 400: Bad Request {"error":'
                              '"response_format is not supported by this model"}')
            return {"choices": [{"message": {"content": "ok"}}]}

        cfg = [("https://api.example/v1", "k", "m")]
        with patch.object(llm, "_request", side_effect=fake_request):
            self.assertEqual(
                chat_messages([{"role": "user", "content": "hi"}], cfg, schema=TURN_SCHEMA),
                "ok")
            # 被拒后摘掉参数重试，第二次请求不带 response_format
            self.assertEqual(len(sent), 2)
            self.assertIn("response_format", sent[0])
            self.assertNotIn("response_format", sent[1])
            self.assertFalse(llm._structured_supported("https://api.example/v1", "m"))

            # 记住之后，下一次调用不再浪费一次 400
            sent.clear()
            chat_messages([{"role": "user", "content": "hi"}], cfg, schema=TURN_SCHEMA)
            self.assertEqual(len(sent), 1)
            self.assertNotIn("response_format", sent[0])

    def test_stream_sends_schema_and_falls_back(self):
        sent = []

        def fake_connect(base, key, headers, payload, timeout):
            body = json.loads(payload)
            sent.append(body)
            if "response_format" in body:
                raise AIError('HTTP Error 400: Bad Request {"message":'
                              '"json_schema is not supported"}')
            return FakeResponse(SSE_OK)

        cfg = [("https://api.example/v1", "k", "m")]
        with patch.object(llm, "_connect_stream", side_effect=fake_connect):
            chunks = list(chat_messages_stream([{"role": "user", "content": "hi"}],
                                               cfg, schema=TURN_SCHEMA))
        self.assertEqual("".join(chunks), "ok")
        self.assertIn("response_format", sent[0])
        self.assertNotIn("response_format", sent[-1])
        self.assertFalse(llm._structured_supported("https://api.example/v1", "m"))

    def test_stream_keeps_schema_when_supported(self):
        sent = []

        def fake_connect(base, key, headers, payload, timeout):
            sent.append(json.loads(payload))
            return FakeResponse(SSE_OK)

        with patch.object(llm, "_connect_stream", side_effect=fake_connect):
            chunks = list(chat_messages_stream([{"role": "user", "content": "hi"}],
                                               [("https://api.example/v1", "k", "m")],
                                               schema=TURN_SCHEMA))
        self.assertEqual("".join(chunks), "ok")
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["response_format"]["type"], "json_schema")
        self.assertIn("enable_thinking", sent[0])


class TurnSchemaTest(unittest.TestCase):
    """schema 要满足 strict 模式的硬性要求，否则服务端会直接拒。"""

    def test_strict_requirements(self):
        self.assertEqual(TURN_SCHEMA["type"], "object")
        self.assertFalse(TURN_SCHEMA["additionalProperties"])
        self.assertEqual(set(TURN_SCHEMA["required"]), set(TURN_SCHEMA["properties"]))
        self.assertEqual(set(TURN_SCHEMA["properties"]), {"say", "question", "done"})


# 有的网关不认可选关键字（minItems / maxItems / pattern……），写上只会换来一次
# 400。评审的 schema 统一只用这套最保守的关键字。
_ALLOWED_KEYS = {"title", "description", "type", "properties", "required",
                 "additionalProperties", "items", "enum", "anyOf"}


def assert_strict(testcase, schema, path="schema"):
    """递归检查 strict 模式硬性要求：object 必须收口且属性全必填。"""
    for key in schema:
        testcase.assertIn(key, _ALLOWED_KEYS, f"{path} 用了不保守的关键字 {key}")
    if "properties" in schema:
        testcase.assertFalse(schema.get("additionalProperties"), f"{path} 没关 additionalProperties")
        testcase.assertEqual(set(schema["required"]), set(schema["properties"]),
                             f"{path} 的 required 和 properties 不一致")
        for name, sub in schema["properties"].items():
            assert_strict(testcase, sub, f"{path}.{name}")
    if schema.get("type") == "array":
        assert_strict(testcase, schema["items"], f"{path}[]")
    for index, sub in enumerate(schema.get("anyOf", [])):
        if sub.get("type") != "null":
            assert_strict(testcase, sub, f"{path}.anyOf[{index}]")


class ReviewSchemaTest(unittest.TestCase):
    """AI 评审 / 辩论的 schema：形状、枚举、以及「按当前要点枚举 point_id」。"""

    def test_schemas_are_strict(self):
        for name, schema in (
            ("REFERENCE_SCHEMA", REFERENCE_SCHEMA),
            ("LEGACY_SCHEMA", LEGACY_SCHEMA),
            ("evaluation_schema", evaluation_schema(["kp1", "kp2"])),
            ("debate_schema", debate_schema(["kp1", "kp2"])),
            ("debate_schema(no points)", debate_schema([])),
        ):
            with self.subTest(schema=name):
                assert_strict(self, schema)

    def test_reference_schema_fields(self):
        self.assertEqual(set(REFERENCE_SCHEMA["properties"]),
                         {"standard_answer", "core_idea", "key_points"})
        item = REFERENCE_SCHEMA["properties"]["key_points"]["items"]
        self.assertEqual(set(item["properties"]),
                         {"id", "point", "weight", "criteria", "common_mistakes"})
        self.assertEqual(item["properties"]["weight"]["enum"], ["core", "minor"])

    def test_legacy_schema_score_is_integer(self):
        self.assertEqual(LEGACY_SCHEMA["properties"]["score"]["type"], "integer")

    def test_evaluation_schema_enumerates_point_ids(self):
        schema = evaluation_schema(["kp1", "kp2", "kp3"])
        item = schema["properties"]["judgments"]["items"]
        self.assertEqual(item["properties"]["point_id"]["enum"], ["kp1", "kp2", "kp3"])
        self.assertEqual(item["properties"]["status"]["enum"],
                         ["covered", "partial", "wrong", "missing"])
        self.assertEqual(schema["properties"]["expression"]["enum"], ["good", "poor"])

    def test_debate_schema_allows_null_review(self):
        schema = debate_schema(["kp1"])
        self.assertEqual(schema["properties"]["verdict"]["enum"],
                         ["explain", "accept", "reject"])
        kinds = [item.get("type") for item in schema["properties"]["review"]["anyOf"]]
        self.assertIn("null", kinds)
        review_obj = schema["properties"]["review"]["anyOf"][1]
        self.assertEqual(set(review_obj["required"]),
                         {"score", "comment", "standard_answer", "judgments", "expression"})
        item = review_obj["properties"]["judgments"]["items"]
        self.assertEqual(item["properties"]["point_id"]["enum"], ["kp1"])

    def test_debate_schema_without_points_uses_plain_id(self):
        # 旧方案 / 人工评审没有要点清单：point_id 不能枚举成空数组（非法 schema）
        item = (debate_schema([])["properties"]["review"]["anyOf"][1]
                ["properties"]["judgments"]["items"])
        self.assertEqual(item["properties"]["point_id"]["type"], "string")
        self.assertNotIn("enum", item["properties"]["point_id"])


class ReviewSchemaWiringTest(unittest.TestCase):
    """评审的三个调用点都要真的把 schema 下发下去，而不是只定义了常量。"""

    def test_reference_generation_sends_schema(self):
        seen = {}

        def fake_chat(system, user, cfgs=None, used_out=None, schema=None):
            seen["schema"] = schema
            return json.dumps({
                "standard_answer": "标准回答",
                "core_idea": "1. 骨架",
                "key_points": [
                    {"id": "kp1", "point": "要点一", "weight": "core",
                     "criteria": "讲清一", "common_mistakes": ""},
                    {"id": "kp2", "point": "要点二", "weight": "core",
                     "criteria": "讲清二", "common_mistakes": ""},
                    {"id": "kp3", "point": "要点三", "weight": "minor",
                     "criteria": "", "common_mistakes": ""},
                ],
            }, ensure_ascii=False)

        with patch.object(reviewer, "chat", fake_chat):
            reference = reviewer.generate_reference("题目", "Redis",
                                                    cfgs=[("http://x", "k", "m")])
        self.assertEqual(seen["schema"], REFERENCE_SCHEMA)
        self.assertEqual(len(reference.key_points), 3)

    def _reference(self):
        return reviewer.Reference(
            standard_answer="标准回答",
            key_points=[
                reviewer.KeyPoint(id="kp1", point="要点一", weight="core", criteria="c1"),
                reviewer.KeyPoint(id="kp2", point="要点二", weight="core", criteria="c2"),
            ],
        )

    def test_evaluation_sends_schema_with_current_ids(self):
        seen = {}

        def fake_chat_messages(messages, cfgs=None, used_out=None, schema=None):
            seen["schema"] = schema
            return json.dumps({
                "judgments": [
                    {"point_id": "kp1", "status": "covered", "quote": "回答句一", "reason": "讲了"},
                    {"point_id": "kp2", "status": "missing", "quote": "", "reason": "没提"},
                ],
                "expression": "good",
                "comment": "评语",
            }, ensure_ascii=False)

        with patch.object(reviewer, "chat_messages", fake_chat_messages):
            evaluation = reviewer.evaluate_answer(self._reference(), "题目", "回答句一",
                                                  cfgs=[("http://x", "k", "m")])
        enum = seen["schema"]["properties"]["judgments"]["items"]["properties"]["point_id"]["enum"]
        self.assertEqual(enum, ["kp1", "kp2"])
        self.assertEqual(len(evaluation.judgments), 2)

    def test_legacy_review_sends_schema(self):
        seen = {}

        def fake_chat_messages(messages, cfgs=None, used_out=None, schema=None):
            seen["schema"] = schema
            return json.dumps({"standard_answer": "标准回答", "core_idea": "",
                               "score": 4, "comment": "评语"}, ensure_ascii=False)

        with patch.object(reviewer, "chat_messages", fake_chat_messages):
            result = reviewer.legacy_answer("题目", "回答", cfgs=[("http://x", "k", "m")])
        self.assertEqual(seen["schema"], LEGACY_SCHEMA)
        self.assertEqual(result.score, 4)

    def test_streaming_paths_send_schema(self):
        seen = []

        def fake_stream(messages, cfgs=None, **kwargs):
            seen.append(kwargs.get("schema"))
            yield json.dumps({
                "judgments": [
                    {"point_id": "kp1", "status": "covered", "quote": "回答句一", "reason": ""},
                    {"point_id": "kp2", "status": "missing", "quote": "", "reason": ""},
                ],
                "expression": "good",
                "comment": "评语",
            }, ensure_ascii=False)

        with patch.object(reviewer, "chat_messages_stream", fake_stream):
            list(reviewer.stream_evaluation(self._reference(), "题目", "回答句一",
                                            cfgs=[("http://x", "k", "m")]))
        self.assertEqual(
            seen[0]["properties"]["judgments"]["items"]["properties"]["point_id"]["enum"],
            ["kp1", "kp2"],
        )

        seen.clear()

        def fake_legacy(messages, cfgs=None, **kwargs):
            seen.append(kwargs.get("schema"))
            yield json.dumps({"standard_answer": "标准回答", "core_idea": "",
                              "score": 3, "comment": "评语"}, ensure_ascii=False)

        with patch.object(reviewer, "chat_messages_stream", fake_legacy):
            list(reviewer.stream_legacy_review("题目", "回答", cfgs=[("http://x", "k", "m")]))
        self.assertEqual(seen[0], LEGACY_SCHEMA)


if __name__ == "__main__":
    unittest.main()
