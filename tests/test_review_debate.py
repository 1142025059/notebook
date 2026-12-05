import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app.db as db
from app.ai.llm import AIError
from app.ai.review_debate import (DebateResult, ReplyExtractor, build_messages,
                                  parse_reply, stream_turn)
from app.main import app

KEY_POINTS = [
    {"id": "kp1", "point": "要点一", "weight": "core", "criteria": "讲清一"},
    {"id": "kp2", "point": "要点二", "weight": "core", "criteria": "讲清二"},
    {"id": "kp3", "point": "要点三", "weight": "minor", "criteria": ""},
]
ANSWER = "我讲了要点一，也讲了要点二。"


def make_review(with_points: bool = True) -> dict:
    review = {
        "score": 2,
        "comment": "缺了要点三",
        "standard_answer": "标准回答",
        "key_points": json.dumps(KEY_POINTS, ensure_ascii=False) if with_points else "",
        "judgments": json.dumps([
            {"point_id": "kp1", "status": "covered", "quote": "我讲了要点一", "reason": "讲清了"},
            {"point_id": "kp2", "status": "covered", "quote": "也讲了要点二", "reason": "讲清了"},
            {"point_id": "kp3", "status": "missing", "quote": "", "reason": "没提"},
        ], ensure_ascii=False) if with_points else "",
        "score_reason": "旧依据",
        "expression": "good",
    }
    return review


def accept_payload(judgments, score: int = 4) -> dict:
    return {
        "verdict": "accept",
        "reply": "你说得对，要点三其实讲到了。",
        "review": {
            "score": score,
            "comment": "三个要点都讲到了",
            "standard_answer": "标准回答",
            "judgments": judgments,
            "expression": "good",
        },
    }


class ParseReplyTest(unittest.TestCase):
    def test_explain_keeps_review_untouched(self):
        raw = json.dumps({"verdict": "explain", "reply": "这里的判定标准是……", "review": None},
                         ensure_ascii=False)
        result = parse_reply(raw, make_review(), ANSWER)
        self.assertEqual(result.verdict, "explain")
        self.assertFalse(result.changed)
        self.assertIsNone(result.score)

    def test_reject_keeps_review_untouched(self):
        raw = json.dumps({"verdict": "reject", "reply": "原判定成立，因为……", "review": None},
                         ensure_ascii=False)
        result = parse_reply(raw, make_review(), ANSWER)
        self.assertEqual(result.verdict, "reject")
        self.assertFalse(result.changed)

    def test_unknown_verdict_is_rejected(self):
        raw = json.dumps({"verdict": "随便改", "reply": "……"}, ensure_ascii=False)
        with self.assertRaises(AIError):
            parse_reply(raw, make_review(), ANSWER)

    def test_accept_recomputes_score_from_judgments(self):
        judgments = [
            {"point_id": "kp1", "status": "covered", "quote": "我讲了要点一", "reason": "讲清了"},
            {"point_id": "kp2", "status": "covered", "quote": "也讲了要点二", "reason": "讲清了"},
            {"point_id": "kp3", "status": "covered", "quote": "我讲了要点一", "reason": "算讲到了"},
        ]
        result = parse_reply(json.dumps(accept_payload(judgments, score=1), ensure_ascii=False),
                             make_review(), ANSWER)
        self.assertEqual(result.verdict, "accept")
        self.assertTrue(result.changed)
        # 分数由规则重算，不听模型给的 1 分
        self.assertEqual(result.score, 5)
        self.assertEqual(len(result.judgments), 3)
        self.assertIn("最终 5 分", result.score_reason)

    def test_accept_requires_quote_from_answer(self):
        judgments = [
            {"point_id": "kp1", "status": "covered", "quote": "我讲了要点一", "reason": ""},
            {"point_id": "kp2", "status": "covered", "quote": "也讲了要点二", "reason": ""},
            {"point_id": "kp3", "status": "covered", "quote": "回答里根本没有这句", "reason": ""},
        ]
        with self.assertRaises(AIError):
            parse_reply(json.dumps(accept_payload(judgments), ensure_ascii=False),
                        make_review(), ANSWER)

    def test_accept_requires_every_point(self):
        judgments = [
            {"point_id": "kp1", "status": "covered", "quote": "我讲了要点一", "reason": ""},
            {"point_id": "kp2", "status": "covered", "quote": "也讲了要点二", "reason": ""},
        ]
        with self.assertRaises(AIError):
            parse_reply(json.dumps(accept_payload(judgments), ensure_ascii=False),
                        make_review(), ANSWER)

    def test_accept_without_review_payload_is_rejected(self):
        raw = json.dumps({"verdict": "accept", "reply": "你说得对", "review": None},
                         ensure_ascii=False)
        with self.assertRaises(AIError):
            parse_reply(raw, make_review(), ANSWER)

    def test_accept_on_legacy_review_uses_model_score(self):
        raw = json.dumps({
            "verdict": "accept",
            "reply": "确实漏判了",
            "review": {"score": 4, "comment": "改后的评价", "standard_answer": "改后的标准回答"},
        }, ensure_ascii=False)
        result = parse_reply(raw, make_review(with_points=False), ANSWER)
        self.assertEqual(result.score, 4)
        self.assertEqual(result.comment, "改后的评价")
        self.assertEqual(result.judgments, [])

    def test_accept_score_out_of_range_is_rejected(self):
        raw = json.dumps({
            "verdict": "accept",
            "reply": "确实漏判了",
            "review": {"score": 9, "comment": "改后的评价", "standard_answer": ""},
        }, ensure_ascii=False)
        with self.assertRaises(AIError):
            parse_reply(raw, make_review(with_points=False), ANSWER)


class BuildMessagesTest(unittest.TestCase):
    def test_context_and_history(self):
        history = [
            {"role": "user", "content": "为什么判缺失？", "verdict": ""},
            {"role": "assistant", "content": "因为……", "verdict": "explain"},
        ]
        # 提示词存在数据库里，这里只验证上下文组装，不依赖本机有没有初始化过库
        with patch("app.ai.review_debate.load_prompt", return_value="辩论提示词"):
            messages = build_messages("题目", "Redis", ANSWER, make_review(), history,
                                      "那这一点呢？")
        self.assertEqual(messages[0]["content"], "辩论提示词")
        self.assertIn("题目", messages[1]["content"])
        self.assertIn("Redis", messages[1]["content"])
        self.assertIn(ANSWER, messages[1]["content"])
        self.assertIn("当前评审", messages[1]["content"])
        self.assertEqual([m["role"] for m in messages[2:]],
                         ["user", "assistant", "user"])
        self.assertEqual(messages[-1]["content"], "那这一点呢？")
        self.assertIn("解释", messages[3]["content"])   # 上一轮结论带进上下文


class ReplyExtractorTest(unittest.TestCase):
    def test_incremental_reply(self):
        extractor = ReplyExtractor()
        self.assertEqual(extractor.feed('{"verdict": "explain", "reply": "第一段'), "第一段")
        self.assertEqual(extractor.feed('，第二段"}'), "，第二段")
        self.assertEqual(extractor.snapshot(), "第一段，第二段")


class StreamTurnTest(unittest.TestCase):
    """思考段只外发、不参与 reply 解析；关思考时即使网关回了思考段也丢掉。"""

    def _run(self, deltas, thinking: bool):
        with patch("app.ai.review_debate.chat_messages_stream",
                   return_value=iter(deltas)) as stream:
            gen = stream_turn([], [("http://x", "k", "m")], make_review(), ANSWER,
                              thinking=thinking)
            events = []
            while True:
                try:
                    events.append(next(gen))
                except StopIteration as stop:
                    return events, stop.value, stream

    def test_reasoning_forwarded_when_thinking_on(self):
        from app.ai.llm import ReasoningDelta
        events, result, stream = self._run(
            [ReasoningDelta("先看要点三"), '{"verdict": "explain", "reply": "要点三没提',
             '到"}'],
            thinking=True,
        )
        self.assertTrue(stream.call_args.kwargs["thinking"])
        self.assertEqual(events[0], {"type": "reasoning", "text": "先看要点三"})
        self.assertEqual({e["type"] for e in events[1:]}, {"delta"})
        self.assertEqual("".join(e["text"] for e in events[1:]), "要点三没提到")
        self.assertEqual(result.verdict, "explain")
        self.assertEqual(result.reply, "要点三没提到")
        self.assertEqual(result.reasoning, "先看要点三")

    def test_reasoning_dropped_when_thinking_off(self):
        from app.ai.llm import ReasoningDelta
        events, result, stream = self._run(
            [ReasoningDelta("网关硬塞的思考"), '{"verdict": "explain", "reply": "解释"}'],
            thinking=False,
        )
        self.assertFalse(stream.call_args.kwargs["thinking"])
        self.assertEqual([e["type"] for e in events], ["delta"])
        self.assertEqual(result.reasoning, "")

    def test_schema_enumerates_current_point_ids(self):
        # 结构化输出把 point_id 枚举成当前评审的要点，模型编不出清单外的 id
        _events, _result, stream = self._run(
            ['{"verdict": "explain", "reply": "解释"}'], thinking=False)
        schema = stream.call_args.kwargs["schema"]
        item = (schema["properties"]["review"]["anyOf"][1]
                ["properties"]["judgments"]["items"])
        self.assertEqual(item["properties"]["point_id"]["enum"], ["kp1", "kp2", "kp3"])


class DebateRouteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = patch.object(db, "DB_PATH", Path(self.tmp.name) / "test.db")
        self.patch.start()
        self.client = TestClient(app)
        self.client.__enter__()
        with db.db() as conn:
            ts = db.now()
            category_id = conn.execute(
                "INSERT INTO modules (name, sort_order, created_at) VALUES ('Redis', 0, ?)",
                (ts,),
            ).lastrowid
            self.question_id = conn.execute(
                "INSERT INTO questions (module_id, title, created_at, updated_at) "
                "VALUES (?, 'Lua 脚本有什么作用？', ?, ?)",
                (category_id, ts, ts),
            ).lastrowid
            conn.execute(
                "INSERT INTO answers (question_id, content, created_at, updated_at) "
                "VALUES (?, ?, ?, ?)",
                (self.question_id, ANSWER, ts, ts),
            )
            conn.execute(
                "INSERT INTO reviews (question_id, score, comment, standard_answer, "
                "key_points, judgments, score_reason, expression, scheme, created_at) "
                "VALUES (?, 2, '缺了要点三', '标准回答', ?, ?, '旧依据', 'good', 'point', ?)",
                (self.question_id, json.dumps(KEY_POINTS, ensure_ascii=False),
                 json.dumps([
                     {"point_id": "kp1", "status": "covered", "quote": "我讲了要点一", "reason": ""},
                     {"point_id": "kp2", "status": "covered", "quote": "也讲了要点二", "reason": ""},
                     {"point_id": "kp3", "status": "missing", "quote": "", "reason": ""},
                 ], ensure_ascii=False), ts),
            )

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.patch.stop()
        self.tmp.cleanup()

    def _post(self, content: str, thinking: bool = False) -> str:
        with patch("app.main.resolve_configs", return_value=[("http://x", "k", "m")]):
            res = self.client.post(
                f"/questions/{self.question_id}/review/debate/stream",
                json={"content": content, "thinking": thinking},
            )
        return res.text

    def _events(self, raw: str) -> list[tuple[str, dict]]:
        events = []
        for frame in raw.split("\n\n"):
            if not frame.strip():
                continue
            name, data = "message", ""
            for line in frame.split("\n"):
                if line.startswith("event:"):
                    name = line[6:].strip()
                elif line.startswith("data:"):
                    data += line[5:].strip()
            if data:
                events.append((name, json.loads(data)))
        return events

    def _review(self):
        with db.db() as conn:
            return conn.execute("SELECT * FROM reviews WHERE question_id = ?",
                                (self.question_id,)).fetchone()

    def test_explain_does_not_touch_review(self):
        def fake_stream(messages, cfgs, review, answer_content, thinking=False):
            yield {"type": "delta", "text": "因为要点三"}
            return DebateResult(verdict="explain", reply="因为要点三没提到", model="m")

        with patch("app.main.stream_debate_turn", fake_stream):
            events = self._events(self._post("为什么说要点三缺失？"))
        self.assertEqual([name for name, _ in events], ["delta", "done"])
        self.assertEqual(events[-1][1]["verdict"], "explain")
        self.assertFalse(events[-1][1]["changed"])
        review = self._review()
        self.assertEqual(review["score"], 2)
        self.assertEqual(review["comment"], "缺了要点三")
        with db.db() as conn:
            rows = conn.execute("SELECT role, verdict FROM review_debates "
                                "WHERE question_id = ? ORDER BY id", (self.question_id,)).fetchall()
        self.assertEqual([(r["role"], r["verdict"]) for r in rows],
                         [("user", ""), ("assistant", "explain")])

    def test_accept_updates_review(self):
        judgments = [
            {"point_id": "kp1", "status": "covered", "quote": "我讲了要点一", "reason": ""},
            {"point_id": "kp2", "status": "covered", "quote": "也讲了要点二", "reason": ""},
            {"point_id": "kp3", "status": "covered", "quote": "我讲了要点一", "reason": ""},
        ]
        result = parse_reply(json.dumps(accept_payload(judgments, score=1), ensure_ascii=False),
                             make_review(), ANSWER)

        def fake_stream(messages, cfgs, review, answer_content, thinking=False):
            yield {"type": "delta", "text": "你说得对"}
            return result

        with patch("app.main.stream_debate_turn", fake_stream):
            events = self._events(self._post("要点三我明明讲了"))
        self.assertTrue(events[-1][1]["changed"])
        self.assertEqual(events[-1][1]["verdict"], "accept")
        review = self._review()
        self.assertEqual(review["score"], 5)
        self.assertEqual(review["comment"], "三个要点都讲到了")
        self.assertIn("最终 5 分", review["score_reason"])
        self.assertEqual(review["scheme"], "point")

    def test_failed_turn_rolls_back_user_message(self):
        def fake_stream(messages, cfgs, review, answer_content, thinking=False):
            raise AIError("模型没有返回有效回复")
            yield  # pragma: no cover - 生成器占位

        with patch("app.main.stream_debate_turn", fake_stream):
            events = self._events(self._post("这个判定不对吧"))
        self.assertEqual(events[-1][0], "error")
        with db.db() as conn:
            count = conn.execute("SELECT COUNT(*) AS c FROM review_debates WHERE question_id = ?",
                                 (self.question_id,)).fetchone()["c"]
        self.assertEqual(count, 0)
        self.assertEqual(self._review()["score"], 2)

    def test_empty_message_is_rejected(self):
        res = self.client.post(f"/questions/{self.question_id}/review/debate/stream",
                               json={"content": "  "})
        self.assertEqual(res.json()["ok"], False)

    def test_detail_page_shows_debate_button_and_history(self):
        with db.db() as conn:
            conn.execute(
                "INSERT INTO review_debates (question_id, role, content, verdict, changed, created_at) "
                "VALUES (?, 'user', '为什么？', '', 0, ?)",
                (self.question_id, db.now()),
            )
            conn.execute(
                "INSERT INTO review_debates (question_id, role, content, verdict, changed, "
                "reasoning, created_at) VALUES (?, 'assistant', '因为……', 'explain', 0, "
                "'先想了一遍', ?)",
                (self.question_id, db.now()),
            )
        html = self.client.get(f"/questions/{self.question_id}").text
        self.assertIn('id="debate-open"', html)
        self.assertIn('id="debate-count">2</span> 条）', html)
        self.assertIn('id="debate-list"', html)
        self.assertIn('id="debate-mask"', html)
        # 落库的思考过程在记录里折叠展示
        self.assertIn('先想了一遍', html)

    def test_debate_panel_puts_close_and_send_in_one_row(self):
        html = self.client.get(f"/questions/{self.question_id}").text
        # 「关闭」和「发送」必须在同一个 .chat-tools 行里，否则会换行到输入框下面
        row = re.search(r'<div class="chat-tools">(.*?)</div>', html, re.S)
        self.assertIsNotNone(row)
        self.assertIn('id="debate-think"', row.group(1))
        self.assertIn('id="debate-close"', row.group(1))
        self.assertIn('id="debate-send"', row.group(1))

    def test_records_block_is_hidden_when_empty(self):
        html = self.client.get(f"/questions/{self.question_id}").text
        # 没有记录时整块存在但隐藏，前端辩论完可以直接往里追加
        self.assertIn('id="debate-records" hidden', html)
        self.assertIn('id="debate-count">0</span> 条）', html)

    def test_done_event_carries_record_fields_for_live_append(self):
        def fake_stream(messages, cfgs, review, answer_content, thinking=False):
            yield {"type": "delta", "text": "因为要点三"}
            return DebateResult(verdict="explain", reply="因为要点三没提到", model="m-x")

        with patch("app.main.stream_debate_turn", fake_stream):
            events = self._events(self._post("为什么说要点三缺失？"))
        done = events[-1][1]
        self.assertEqual(done["model"], "m-x")
        self.assertTrue(done["created_at"])
        self.assertTrue(done["user_created_at"])

    def test_thinking_streams_reasoning_and_stores_it(self):
        seen = {}

        def fake_stream(messages, cfgs, review, answer_content, thinking=False):
            seen["thinking"] = thinking
            yield {"type": "reasoning", "text": "先看要点三的判定依据"}
            yield {"type": "delta", "text": "因为要点三"}
            return DebateResult(verdict="explain", reply="因为要点三没提到", model="m",
                                reasoning="先看要点三的判定依据")

        with patch("app.main.stream_debate_turn", fake_stream):
            events = self._events(self._post("为什么说要点三缺失？", thinking=True))
        self.assertTrue(seen["thinking"])          # 前端开关透传到生成器
        self.assertEqual([name for name, _ in events], ["reasoning", "delta", "done"])
        self.assertEqual(events[0][1]["t"], "先看要点三的判定依据")
        self.assertEqual(events[-1][1]["reasoning"], "先看要点三的判定依据")
        with db.db() as conn:
            row = conn.execute(
                "SELECT reasoning FROM review_debates "
                "WHERE question_id = ? AND role = 'assistant'",
                (self.question_id,),
            ).fetchone()
        self.assertEqual(row["reasoning"], "先看要点三的判定依据")

    def test_clear_removes_history_only(self):
        with db.db() as conn:
            conn.execute(
                "INSERT INTO review_debates (question_id, role, content, created_at) "
                "VALUES (?, 'user', '为什么？', ?)",
                (self.question_id, db.now()),
            )
        res = self.client.post(f"/questions/{self.question_id}/review/debate/clear",
                               data={"back": f"/questions/{self.question_id}"},
                               follow_redirects=False)
        self.assertEqual(res.status_code, 303)
        with db.db() as conn:
            count = conn.execute("SELECT COUNT(*) AS c FROM review_debates WHERE question_id = ?",
                                 (self.question_id,)).fetchone()["c"]
        self.assertEqual(count, 0)
        self.assertEqual(self._review()["score"], 2)


if __name__ == "__main__":
    unittest.main()
