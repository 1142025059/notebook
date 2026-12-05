import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app.db as db
from app.ai import llm, reviewer
from app.ai.reviewer import ReviewResult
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


class ThinkingOffFieldsTest(unittest.TestCase):
    """关思考必须三家的写法一起带：DeepSeek 官方不认 enable_thinking。"""

    def test_nonstream_payload_carries_three_fields(self):
        captured = []

        def fake_request(base, key, path, payload, timeout):
            captured.append(json.loads(payload.decode("utf-8")))
            return {"choices": [{"message": {"content": "好"}}]}

        with patch.object(llm, "_request", fake_request):
            llm.chat_messages([{"role": "user", "content": "hi"}],
                              [("http://fake", "key", "model-x")])

        body = captured[0]
        self.assertIs(body.get("enable_thinking"), False)
        self.assertEqual(body.get("thinking"), {"type": "disabled"})
        self.assertEqual(body.get("reasoning_effort"), "none")

    def test_stream_payload_carries_three_fields(self):
        captured = []

        def fake_connect(base, key, headers, payload, timeout):
            captured.append(json.loads(payload.decode("utf-8")))
            return FakeResponse(sse({"choices": [{"delta": {"content": "好"}}]}))

        with patch.object(llm, "_connect_stream", fake_connect):
            list(llm.chat_messages_stream([{"role": "user", "content": "hi"}],
                                          [("http://fake", "key", "model-x")]))

        body = captured[0]
        self.assertIs(body.get("enable_thinking"), False)
        self.assertEqual(body.get("thinking"), {"type": "disabled"})
        self.assertEqual(body.get("reasoning_effort"), "none")

    def test_rejected_enable_thinking_keeps_other_fields(self):
        """严格网关点名拒绝 enable_thinking 时，thinking 字段不能跟着被丢掉。"""
        sent = []

        def fake_request(base, key, path, payload, timeout):
            body = json.loads(payload.decode("utf-8"))
            sent.append(body)
            if "enable_thinking" in body:
                raise llm.AIError("HTTP Error 400: Unsupported parameter: 'enable_thinking'")
            return {"choices": [{"message": {"content": "好"}}]}

        with patch.object(llm, "_request", fake_request):
            llm.chat_messages([{"role": "user", "content": "hi"}],
                              [("http://fake", "key", "model-x")])

        self.assertNotIn("enable_thinking", sent[-1])
        self.assertEqual(sent[-1].get("thinking"), {"type": "disabled"})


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


class ReviewThinkingTest(unittest.TestCase):
    """AI 评审的「思考模式」：按次开关，思考段单独外发、默认折叠、随评审落库。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = patch.object(db, "DB_PATH", Path(self.tmp.name) / "test.db")
        self.patch.start()
        self.client = TestClient(app)
        self.client.__enter__()
        with db.db() as conn:
            module_id = conn.execute(
                "INSERT INTO modules (name, sort_order, created_at) VALUES ('Redis', 0, ?)",
                (db.now(),),
            ).lastrowid
            ts = db.now()
            self.question_id = conn.execute(
                "INSERT INTO questions (module_id, title, created_at, updated_at) "
                "VALUES (?, 'Redis 持久化有哪些？', ?, ?)",
                (module_id, ts, ts),
            ).lastrowid
            self.answer_id = conn.execute(
                "INSERT INTO answers (question_id, content, created_at, updated_at) "
                "VALUES (?, 'RDB 和 AOF，回答句一', ?, ?)",
                (self.question_id, ts, ts),
            ).lastrowid

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.patch.stop()
        self.tmp.cleanup()

    def fake_stream(self, thinking_seen: list):
        def fake(question_id, question_title, answer_content, module_name="", cfgs=None,
                 thinking=False):
            thinking_seen.append(thinking)
            if thinking:
                yield {"type": "reasoning", "text": "先想要点，"}
                yield {"type": "reasoning", "text": "再逐点判定"}
            yield {"type": "delta", "text": '{"comment": "评语"}'}
            yield {"type": "result", "result": ReviewResult(
                score=3, comment="评语", standard_answer="标准回答", key_points=[],
                judgments=[], score_reason="规则：核心要点缺失 1 个", expression="good",
                provider="fake", model="m", scheme="point",
                reasoning="先想要点，再逐点判定" if thinking else "",
            )}
        return fake

    def post(self, thinking: int):
        seen: list = []
        with patch("app.main.stream_review", self.fake_stream(seen)):
            res = self.client.post(f"/answers/{self.answer_id}/review/stream",
                                   data={"thinking": "1" if thinking else "0"})
        return res, seen

    def test_reasoning_streams_and_is_stored(self):
        res, seen = self.post(1)
        self.assertEqual(seen, [True])
        events = parse_sse(res.text)
        self.assertEqual([k for k, _ in events],
                         ["reasoning", "reasoning", "delta", "done"])
        self.assertEqual(events[0][1]["t"], "先想要点，")

        with db.db() as conn:
            row = conn.execute("SELECT reasoning, score FROM reviews WHERE question_id = ?",
                               (self.question_id,)).fetchone()
        self.assertEqual(row["reasoning"], "先想要点，再逐点判定")
        self.assertEqual(row["score"], 3)

        # 详情页：思考块在评审结论上方、默认折叠（没有 open 属性）
        page = self.client.get(f"/questions/{self.question_id}").text
        self.assertIn('<details class="fold">', page)
        self.assertNotIn('<details class="fold" open>', page)
        self.assertIn('<span class="fold-label">思考过程</span>', page)
        self.assertIn("先想要点，再逐点判定", page)

    def test_thinking_off_has_no_reasoning_event_or_block(self):
        res, seen = self.post(0)
        self.assertEqual(seen, [False])
        self.assertEqual([k for k, _ in parse_sse(res.text)], ["delta", "done"])
        page = self.client.get(f"/questions/{self.question_id}").text
        self.assertNotIn('<span class="fold-label">思考过程</span>', page)

    def test_detail_page_has_thinking_button_before_ai_fill(self):
        page = self.client.get(f"/questions/{self.question_id}").text
        self.assertIn("data-review-think", page)
        self.assertIn("思考模式", page)
        # 按钮排在「AI 填入」左边
        self.assertLess(page.index("data-review-think"), page.index("data-ai-review"))
        # 四个按钮同一套尺寸：开关是 .btn.toggle，填入选实心 .btn.ai.solid
        self.assertIn('class="btn toggle"', page)
        self.assertIn('class="btn ai solid"', page)
        # 手工编辑评审时就地也能开
        page = self.client.get(f"/questions/{self.question_id}?edit=review").text
        self.assertIn("data-review-think", page)
        self.assertIn('class="btn toggle"', page)

    def test_long_blocks_fold_by_default(self):
        self.post(1)
        page = self.client.get(f"/questions/{self.question_id}").text
        # 评审里的思考过程 / 评价 / 标准回答都是折叠块，且默认收起
        for label in ("思考过程", "评价", "标准回答"):
            self.assertIn(f'<span class="fold-label">{label}</span>', page)
        self.assertNotIn('class="fold" open', page)
        # 「我的回答」不折叠：正文直接摊开，方便和评审对照
        self.assertNotIn("answer-fold", page)
        self.assertIn('<div class="md answer-view">', page)

    def test_stream_panel_folds_long_sections(self):
        """流式弹层里的评价 / 标准回答 / 核心思路和思考过程一样默认折叠，摘要带字数。"""
        page = self.client.get(f"/questions/{self.question_id}").text
        for name in ("comment", "answer", "core"):
            self.assertIn(
                f'<details class="fold stream-sec" data-sec="{name}" hidden>', page)
            # 折叠段不能默认展开
            self.assertNotIn(f'data-sec="{name}" open', page)
        self.assertIn('<span class="fold-meta"></span>', page)

    def test_legacy_stream_keeps_reasoning(self):
        """单次调用方案（先生成答案再打分）同样不能把思考段丢掉。"""
        seen = []

        def fake_stream(messages, cfgs=None, **kwargs):
            seen.append(kwargs.get("thinking"))
            yield llm.ReasoningDelta("先想想")
            yield json.dumps({"standard_answer": "标准回答", "score": 4, "comment": "评语"},
                             ensure_ascii=False)

        with patch.object(reviewer, "chat_messages_stream", fake_stream):
            events = list(reviewer.stream_legacy_review(
                "题目", "回答", cfgs=[("http://fake", "k", "m")], thinking=True))

        self.assertEqual(seen, [True])
        self.assertEqual([e["type"] for e in events], ["status", "reasoning", "delta", "result"])
        self.assertEqual(events[1]["text"], "先想想")
        self.assertEqual(events[-1]["result"].reasoning, "先想想")
        self.assertEqual(events[-1]["result"].score, 4)

    def test_stream_review_forwards_thinking_and_keeps_reasoning(self):
        reference = reviewer.Reference(
            standard_answer="标准回答",
            key_points=[
                reviewer.KeyPoint(id="kp1", point="要点一", weight="core", criteria="c1"),
                reviewer.KeyPoint(id="kp2", point="要点二", weight="core", criteria="c2"),
            ],
            core_idea="1. 速记骨架",
        )
        raw = json.dumps({
            "judgments": [
                {"point_id": "kp1", "status": "covered", "quote": "回答句一"},
                {"point_id": "kp2", "status": "missing"},
            ],
            "expression": "good",
            "comment": "评语",
        }, ensure_ascii=False)
        seen: list = []

        def fake_evaluate(ref, title, answer, module_name="", cfgs=None,
                          used_out=None, thinking=False):
            seen.append(thinking)
            yield {"type": "reasoning", "text": "先看要点"}
            yield {"type": "delta", "text": raw}

        with patch.object(reviewer, "get_active_scheme", return_value="point"), \
                patch.object(reviewer, "resolve_configs", return_value=[]), \
                patch.object(reviewer, "ensure_reference", return_value=(reference, True)), \
                patch.object(reviewer, "stream_evaluation", fake_evaluate):
            events = list(reviewer.stream_review(
                1, "题目", "回答句一", "Redis", thinking=True))

        self.assertEqual(seen, [True])
        self.assertEqual([e["type"] for e in events],
                         ["status", "meta", "status", "reasoning", "delta", "result"])
        self.assertEqual(events[3]["text"], "先看要点")
        self.assertEqual(events[-1]["result"].reasoning, "先看要点")
        # 核心思路随 meta 事件先给前端展示，并跟着评审结果一起落库
        self.assertEqual(events[1]["core_idea"], "1. 速记骨架")
        self.assertEqual(events[-1]["result"].core_idea, "1. 速记骨架")
        self.assertGreaterEqual(events[-1]["result"].score, 0)


if __name__ == "__main__":
    unittest.main()
