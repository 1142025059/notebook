import json
import unittest
from unittest.mock import patch

from app.ai import llm
from app.ai.llm import (AIError, _NONSTREAM_EXTRAS, _STREAM_EXTRAS, _with_schema,
                        chat_messages, chat_messages_stream, response_format)
from app.ai.resume_quiz import TURN_SCHEMA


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


if __name__ == "__main__":
    unittest.main()
