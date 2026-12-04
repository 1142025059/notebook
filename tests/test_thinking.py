import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app.db as db
from app.ai import llm
from app.main import app


class FakeResponse:
    """假的流式响应：按行吐 SSE，供 _connect_stream 打桩用。"""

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


def parse_sse(body: str):
    events = []
    for frame in body.split("\n\n"):
        ev, data = "message", ""
        for line in frame.split("\n"):
            if line.startswith("event:"):
                ev = line[6:].strip()
            elif line.startswith("data:"):
                data += line[5:].strip()
        if data:
            events.append((ev, json.loads(data)))
    return events


class ThinkingStreamTest(unittest.TestCase):
    def test_thinking_stream_requests_and_separates_reasoning(self):
        captured = []

        def fake_connect(base, key, headers, payload, timeout):
            captured.append(json.loads(payload.decode("utf-8")))
            return FakeResponse(sse(
                {"choices": [{"delta": {"reasoning_content": "先想一下"}}]},
                {"choices": [{"delta": {"reasoning_content": "，再作答"}}]},
                {"choices": [{"delta": {"content": "答案"}}]},
            ))

        with patch.object(llm, "_connect_stream", fake_connect):
            gen = llm.chat_messages_stream(
                [{"role": "user", "content": "问题"}],
                [("http://fake", "key", "model-x")],
                thinking=True,
            )
            pieces = list(gen)

        self.assertIs(captured[0].get("enable_thinking"), True)
        reasoning = "".join(p for p in pieces if isinstance(p, llm.ReasoningDelta))
        text = "".join(p for p in pieces if not isinstance(p, llm.ReasoningDelta))
        self.assertEqual(reasoning, "先想一下，再作答")
        self.assertEqual(text, "答案")

    def test_thinking_off_keeps_old_request(self):
        captured = []

        def fake_connect(base, key, headers, payload, timeout):
            captured.append(json.loads(payload.decode("utf-8")))
            return FakeResponse(sse({"choices": [{"delta": {"content": "答案"}}]}))

        with patch.object(llm, "_connect_stream", fake_connect):
            list(llm.chat_messages_stream(
                [{"role": "user", "content": "问题"}],
                [("http://fake", "key", "model-x")],
            ))

        self.assertIs(captured[0].get("enable_thinking"), False)

    def test_tools_stream_returns_reasoning(self):
        def fake_connect(base, key, headers, payload, timeout):
            return FakeResponse(sse(
                {"choices": [{"delta": {"reasoning_content": "思考"}}]},
                {"choices": [{"delta": {"content": "回答"}}]},
            ))

        with patch.object(llm, "_connect_stream", fake_connect):
            gen = llm.chat_tools_stream(
                [{"role": "user", "content": "问题"}],
                [("http://fake", "key", "model-x")], tools=[], thinking=True,
            )
            while True:
                try:
                    next(gen)
                except StopIteration as stop:
                    result = stop.value
                    break

        self.assertEqual(result["reasoning"], "思考")
        self.assertEqual(result["content"], "回答")


def fake_turn(reasoning: str, say: str):
    """stream_turn 的替身：先吐思考，再吐正文，返回完整结果。"""
    def fake(messages, cfgs, attempts=2, temperature=0.2, thinking=False):
        fake.thinking = thinking
        if reasoning:
            yield ("reasoning", reasoning)
        yield ("say", say)
        return {"say": say, "question": "", "done": True, "drifted": False,
                "usage": {"prompt_tokens": 5, "completion_tokens": 7},
                "reasoning": reasoning}

    return fake


class QaThinkingRouteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = patch.object(db, "DB_PATH", Path(self.tmp.name) / "test.db")
        self.patch.start()
        self.client = TestClient(app)
        self.client.__enter__()
        with db.db() as conn:
            self.session_id = conn.execute(
                "INSERT INTO qa_sessions (name, created_at, updated_at) VALUES ('会话', ?, ?)",
                (db.now(), db.now()),
            ).lastrowid

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.patch.stop()
        self.tmp.cleanup()

    def send(self, reasoning: str, say: str, thinking: bool = False):
        turn = fake_turn(reasoning, say)
        with patch("app.main.stream_turn", turn), \
                patch("app.main.resolve_configs", return_value=[("http://fake", "k", "m")]):
            res = self.client.post(f"/qa/{self.session_id}/send",
                                   json={"content": "什么是 rehash？", "turn_id": "t1",
                                         "thinking": thinking})
        return res, turn

    def test_thinking_button_state_reaches_stream_turn(self):
        _, turn = self.send("先看题目", "这是回答", thinking=True)
        self.assertTrue(turn.thinking)
        _, turn = self.send("", "这是回答", thinking=False)
        self.assertFalse(turn.thinking)

    def test_reasoning_streams_and_is_stored(self):
        res, _ = self.send("先看题目，再想要点", "这是回答", thinking=True)
        events = parse_sse(res.text)
        self.assertEqual([k for k, _ in events], ["reasoning", "delta", "done"])
        self.assertEqual(events[0][1]["t"], "先看题目，再想要点")
        self.assertEqual(events[-1][1]["reasoning"], "先看题目，再想要点")

        with db.db() as conn:
            row = conn.execute(
                "SELECT content, reasoning FROM qa_chat_messages "
                "WHERE session_id = ? AND role = 'assistant'",
                (self.session_id,),
            ).fetchone()
        self.assertEqual(row["content"], "这是回答")
        self.assertEqual(row["reasoning"], "先看题目，再想要点")

        # 重新打开页面：思考块折叠在回答上方
        page = self.client.get(f"/qa/{self.session_id}").text
        self.assertIn('<details class="think">', page)
        self.assertIn("先看题目，再想要点", page)

    def test_no_reasoning_block_when_thinking_off(self):
        self.send("", "只有回答")
        page = self.client.get(f"/qa/{self.session_id}").text
        self.assertNotIn('<details class="think">', page)

    def test_chat_page_has_thinking_button(self):
        page = self.client.get(f"/qa/{self.session_id}").text
        self.assertIn('id="think-toggle"', page)
        self.assertIn("深度思考", page)
        # 配置页不再有思考开关
        self.assertNotIn("开启深度思考", self.client.get("/ai-config/qa_chat").text)


if __name__ == "__main__":
    unittest.main()
