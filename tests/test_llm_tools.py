import json
import unittest
from unittest.mock import patch

from app.ai import llm


class FakeResponse:
    def __init__(self, lines):
        self.lines = [ln.encode("utf-8") for ln in lines]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __iter__(self):
        return iter(self.lines)


def sse(*chunks):
    return [f"data: {json.dumps(c, ensure_ascii=False)}" for c in chunks] + ["data: [DONE]"]


class ToolStreamTest(unittest.TestCase):
    def run_stream(self, lines, capture=None):
        """用假的流式响应驱动 chat_tools_stream，返回 (增量列表, 结果)。"""
        def fake_connect(base, key, headers, payload, timeout):
            if capture is not None:
                capture.append(json.loads(payload.decode("utf-8")))
            return FakeResponse(lines)

        with patch.object(llm, "_connect_stream", fake_connect):
            gen = llm.chat_tools_stream(
                [{"role": "user", "content": "问题"}],
                [("http://fake", "key", "model-x")],
                tools=[{"type": "function", "function": {"name": "grep"}}],
            )
            pieces = []
            while True:
                try:
                    pieces.append(next(gen))
                except StopIteration as stop:
                    return pieces, stop.value

    def test_request_carries_tools_and_disables_thinking(self):
        capture = []
        self.run_stream(sse({"choices": [{"delta": {"content": "好"}}]}), capture)
        body = capture[0]
        self.assertEqual(body["tool_choice"], "auto")
        self.assertEqual(body["tools"][0]["function"]["name"], "grep")
        self.assertTrue(body["stream"])
        self.assertIs(body.get("enable_thinking"), False)

    def test_arguments_are_accumulated_across_chunks(self):
        lines = sse(
            {"choices": [{"delta": {"content": "我先查一下。"}}]},
            {"choices": [{"delta": {"tool_calls": [
                {"index": 0, "id": "call_a", "type": "function",
                 "function": {"name": "grep", "arguments": '{"pat'}}]}}]},
            {"choices": [{"delta": {"tool_calls": [
                {"index": 0, "function": {"arguments": 'tern":"dict"}'}}]}}]},
            {"choices": [{"delta": {}, "finish_reason": "tool_calls"}],
             "usage": {"prompt_tokens": 11, "completion_tokens": 4}},
        )
        pieces, result = self.run_stream(lines)
        self.assertEqual(pieces, ["我先查一下。"])
        self.assertEqual(result["content"], "我先查一下。")
        self.assertEqual(len(result["tool_calls"]), 1)
        call = result["tool_calls"][0]
        self.assertEqual(call["id"], "call_a")
        self.assertEqual(call["name"], "grep")
        self.assertEqual(json.loads(call["arguments"]), {"pattern": "dict"})
        self.assertEqual(result["usage"]["prompt_tokens"], 11)

    def test_multiple_parallel_calls_keep_index_order(self):
        lines = sse(
            {"choices": [{"delta": {"tool_calls": [
                {"index": 1, "id": "b", "function": {"name": "read", "arguments": "{}"}},
            ]}}]},
            {"choices": [{"delta": {"tool_calls": [
                {"index": 0, "id": "a", "function": {"name": "grep", "arguments": '{"pattern":"x"}'}},
            ]}}]},
        )
        _, result = self.run_stream(lines)
        self.assertEqual([c["name"] for c in result["tool_calls"]], ["grep", "read"])

    def test_server_rejecting_tools_gives_actionable_error(self):
        def reject(base, key, headers, payload, timeout):
            raise llm.AIError("400 Bad Request: tools is not supported by this model")

        with patch.object(llm, "_connect_stream", reject):
            gen = llm.chat_tools_stream(
                [{"role": "user", "content": "x"}],
                [("http://fake", "key", "model-x")],
                tools=[{"type": "function", "function": {"name": "grep"}}],
            )
            with self.assertRaises(llm.AIError) as ctx:
                while True:
                    next(gen)
        self.assertIn("不支持工具调用", str(ctx.exception))

    def test_empty_tools_is_a_plain_stream_call(self):
        """工具轮数用尽后 Agent 会带空工具列表再要一次回答：不能报错，也不能发 tools 字段。"""
        capture = []
        lines = sse({"choices": [{"delta": {"content": "收尾回答"}}]})
        with patch.object(llm, "_connect_stream",
                          lambda base, key, headers, payload, timeout: (
                              capture.append(json.loads(payload.decode("utf-8"))),
                              FakeResponse(lines))[1]):
            gen = llm.chat_tools_stream(
                [{"role": "user", "content": "问题"}],
                [("http://fake", "key", "model-x")],
                tools=[],
            )
            pieces = []
            while True:
                try:
                    pieces.append(next(gen))
                except StopIteration as stop:
                    result = stop.value
                    break
        self.assertEqual(pieces, ["收尾回答"])
        self.assertEqual(result["tool_calls"], [])
        self.assertNotIn("tools", capture[0])
        self.assertNotIn("tool_choice", capture[0])

    def test_no_config_raises(self):
        with self.assertRaises(llm.AIError):
            list(llm.chat_tools_stream([], [], tools=[{"type": "function",
                                                       "function": {"name": "grep"}}]))


if __name__ == "__main__":
    unittest.main()
