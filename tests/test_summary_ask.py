import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

import app.db as db
from app import summary_rag
from app.summaries import create_summary
from app.main import app

from fastapi.testclient import TestClient


def parse_sse(text: str) -> list[tuple[str, dict]]:
    events = []
    for frame in text.split("\n\n"):
        name, data = "message", ""
        for line in frame.splitlines():
            if line.startswith("event:"):
                name = line[6:].strip()
            elif line.startswith("data:"):
                data += line[5:].strip()
        if data:
            events.append((name, json.loads(data)))
    return events


def fake_turn(say: str, reasoning: str = "", question: str = ""):
    """stream_turn 的替身：记录本轮 messages，先吐思考再吐正文。"""
    def fake(messages, cfgs, attempts=2, temperature=0.2, thinking=False,
             capability="resume_quiz"):
        fake.messages = messages
        fake.thinking = thinking
        fake.capability = capability
        if reasoning:
            yield ("reasoning", reasoning)
        yield ("say", say)
        return {"say": say, "question": question, "done": False, "drifted": False,
                "usage": {"prompt_tokens": 11, "completion_tokens": 13},
                "reasoning": reasoning}

    return fake


class SummaryAskTest(unittest.TestCase):
    """知识总结详情页的「AI 问答」：以单篇总结为上下文，会话独立于知识问答。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = patch.object(db, "DB_PATH", Path(self.tmp.name) / "test.db")
        self.patch.start()
        self.client = TestClient(app)
        self.client.__enter__()
        with db.db() as conn:
            module_id = conn.execute(
                "INSERT INTO modules (name, sort_order, created_at) VALUES ('Agent', 0, ?)",
                (db.now(),),
            ).lastrowid
            self.summary_id = create_summary(
                conn, module_id, "Super-agent 架构设计",
                "# 双层架构\n\n控制层与执行层分离，事件驱动，存算分离。",
            )

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.patch.stop()
        self.tmp.cleanup()

    def send(self, content: str, say: str = "这是回答", reasoning: str = "",
             thinking: bool = False):
        turn = fake_turn(say, reasoning)
        with patch("app.main.stream_turn", turn), \
                patch("app.main.resolve_configs", return_value=[("http://fake", "k", "m")]):
            res = self.client.post(
                f"/summaries/{self.summary_id}/ask/send",
                json={"content": content, "turn_id": "t1", "thinking": thinking},
            )
        return res, turn

    def test_detail_page_has_ask_module(self):
        page = self.client.get(f"/summaries/{self.summary_id}").text
        self.assertIn('id="summary-qa"', page)
        self.assertIn("AI 问答", page)
        self.assertIn('id="qa-send"', page)
        # 固定入口 + 弹窗形态：入口常驻右下角，问答内容收在 dialog 里
        self.assertIn('id="qa-fab"', page)
        self.assertIn('class="qa-modal"', page)
        self.assertIn('role="dialog"', page)
        self.assertIn('aria-modal="true"', page)
        self.assertIn('id="qa-context"', page)
        # 选中正文后右键引用作为上下文
        self.assertIn("contextmenu", page)
        # 没问过之前不建会话；「新开上下文」「清空记录」先渲染成隐藏的，本轮结束后由前端放出
        with db.db() as conn:
            self.assertIsNone(conn.execute(
                "SELECT id FROM qa_sessions WHERE summary_id = ?", (self.summary_id,)
            ).fetchone())
        self.assertIn('id="qa-reset"', page)
        self.assertIn('id="qa-clear"', page)
        self.assertIn("新开上下文", page)
        self.assertIn("清空记录", page)
        reset_attr = page.split('id="qa-reset"', 1)[1].split(">", 1)[0]
        self.assertIn("hidden", reset_attr)
        clear_attr = page.split('id="qa-clear"', 1)[1].split(">", 1)[0]
        self.assertIn("hidden", clear_attr)

    def test_quoted_selection_context_is_sent_with_question(self):
        """前端把选中内容拼在提问前（【引用内容】/【问题】）一起下发，服务端原样入历史。"""
        content = "【引用内容】\n参考模型\n\n【问题】\n这里的参考模型是什么意思？"
        res, turn = self.send(content, say="指 OSI 七层模型。")
        self.assertEqual([k for k, _ in parse_sse(res.text)], ["delta", "done"])
        self.assertEqual(turn.messages[1], {"role": "user", "content": content})
        with db.db() as conn:
            row = conn.execute(
                "SELECT content FROM qa_chat_messages WHERE role = 'user' "
                "ORDER BY id DESC LIMIT 1"
            ).fetchone()
        self.assertEqual(row["content"], content)

    def test_send_uses_summary_as_context_and_stores_reply(self):
        res, turn = self.send("双层架构为什么要分离控制层和执行层？",
                              say="因为两者的扩缩容节奏不同。")
        events = parse_sse(res.text)
        self.assertEqual([k for k, _ in events], ["delta", "done"])
        self.assertEqual(events[-1][1]["reply"], "因为两者的扩缩容节奏不同。")

        system = turn.messages[0]
        self.assertEqual(system["role"], "system")
        self.assertIn("知识总结全文", system["content"])
        self.assertIn("《Super-agent 架构设计》", system["content"])
        self.assertIn("控制层与执行层分离", system["content"])
        self.assertEqual(turn.messages[1],
                         {"role": "user", "content": "双层架构为什么要分离控制层和执行层？"})

        with db.db() as conn:
            session = conn.execute(
                "SELECT id, name FROM qa_sessions WHERE summary_id = ?", (self.summary_id,)
            ).fetchone()
            self.assertEqual(session["name"], "Super-agent 架构设计")
            rows = conn.execute(
                "SELECT role, content, prompt_tokens, completion_tokens "
                "FROM qa_chat_messages WHERE session_id = ? ORDER BY id", (session["id"],)
            ).fetchall()
            self.assertEqual([r["role"] for r in rows], ["user", "assistant"])
            self.assertEqual(rows[1]["content"], "因为两者的扩缩容节奏不同。")
            self.assertEqual(rows[1]["prompt_tokens"], 11)

        # 重新打开详情页：历史消息与「新开上下文」都在
        page = self.client.get(f"/summaries/{self.summary_id}").text
        self.assertIn("因为两者的扩缩容节奏不同。", page)
        self.assertIn("新开上下文", page)

    def test_long_answer_is_not_truncated(self):
        """回答超过 2000 字时，流式增量、done 事件与落库都保留完整正文。

        回归：resume_quiz.parse_reply 曾把 say 截到 2000 字，导致流式时
        显示完整、done 收尾时尾部被截短的正文覆盖（用户看到输出到一半消失）。
        """
        long_say = ("结论：" + "加密只解决机密性等问题。" * 250
                    + "一句话总结：**HTTPS 是安全下限，不是万能药。**")
        self.assertGreater(len(long_say), 2000)
        raw = json.dumps(
            {"say": long_say, "question": "", "done": False}, ensure_ascii=False
        )

        def fake_stream(*args, **kwargs):
            yield raw

        with patch("app.ai.resume_quiz.chat_messages_stream", fake_stream), \
                patch("app.main.resolve_configs", return_value=[("http://fake", "k", "m")]):
            res = self.client.post(
                f"/summaries/{self.summary_id}/ask/send",
                json={"content": "HTTPS 解决了什么？", "turn_id": "t-long"},
            )
        events = parse_sse(res.text)
        self.assertEqual([k for k, _ in events], ["delta", "done"])
        streamed = "".join(d["t"] for k, d in events if k == "delta")
        self.assertEqual(streamed, long_say)
        self.assertEqual(events[-1][1]["reply"], long_say)
        with db.db() as conn:
            stored = conn.execute(
                "SELECT content FROM qa_chat_messages WHERE role = 'assistant' "
                "ORDER BY id DESC LIMIT 1"
            ).fetchone()["content"]
        self.assertEqual(stored, long_say)

    def test_billing_snapshot_and_history_slot(self):
        """本轮计费快照：done 事件带回、落库保存、刷新后历史气泡下方仍可看明细。"""
        long_usage = {
            "prompt_tokens": 17373, "completion_tokens": 1835,
            "prompt_cache_hit_tokens": 5760, "prompt_cache_miss_tokens": 11613,
        }

        def fake(messages, cfgs, attempts=2, temperature=0.2, thinking=False,
                 capability="resume_quiz"):
            fake.capability = capability
            yield ("say", "计费测试回答")
            return {"say": "计费测试回答", "question": "", "done": False,
                    "drifted": False, "usage": long_usage, "reasoning": "",
                    "model": "deepseek-v4.1-flash-1017",
                    "base_url": "https://maas.qianwenaiapi.com/compatible-mode/v1"}

        with patch("app.main.stream_turn", fake), \
                patch("app.main.resolve_configs", return_value=[("http://fake", "k", "m")]):
            res = self.client.post(
                f"/summaries/{self.summary_id}/ask/send",
                json={"content": "HTTPS 解决了什么？", "turn_id": "t-bill"},
            )
        events = parse_sse(res.text)
        self.assertEqual([k for k, _ in events], ["delta", "done"])
        self.assertEqual(fake.capability, "summary_ask")
        bill = events[-1][1]["billing"]
        self.assertEqual(bill["total"], 0.0190682)
        self.assertEqual(bill["amounts"],
                         {"cache_hit": 0.0001152, "cache_miss": 0.011613,
                          "output": 0.00734})
        self.assertEqual(bill["cache_hit_tokens"], 5760)
        self.assertEqual(bill["cache_miss_tokens"], 11613)
        self.assertEqual(bill["context_used_pct"], 9.6)
        self.assertEqual(bill["capability"], "summary_ask")

        with db.db() as conn:
            row = conn.execute(
                "SELECT billing, prompt_tokens, completion_tokens FROM qa_chat_messages "
                "WHERE role = 'assistant' ORDER BY id DESC LIMIT 1"
            ).fetchone()
        stored = json.loads(row["billing"])
        self.assertEqual(stored["total"], 0.0190682)
        self.assertEqual(row["prompt_tokens"], 17373)

        # 刷新页面：历史消息渲染出计费槽位（数据由前端脚本接管成按钮/弹层）
        page = self.client.get(f"/summaries/{self.summary_id}").text
        self.assertIn('class="bill-slot"', page)
        self.assertIn("deepseek-v4.1-flash-1017", page)
        self.assertIn("0.0190682", page)

    def test_legacy_message_without_billing_gets_estimated_slot(self):
        """升级前的历史消息没有 billing 快照，但有 token 用量 → 按当前单价估算展示。"""
        self.send("旧问题", say="旧回答")
        with db.db() as conn:
            conn.execute(
                "UPDATE qa_chat_messages SET billing = '' WHERE role = 'assistant'"
            )
        page = self.client.get(f"/summaries/{self.summary_id}").text
        self.assertIn('class="bill-slot"', page)
        self.assertIn("&#34;estimated&#34;: true", page)

    def test_thinking_streams_reasoning_and_keeps_it(self):
        res, turn = self.send("为什么事件驱动？", say="为了解耦。",
                              reasoning="先想清楚事件流的边界", thinking=True)
        events = parse_sse(res.text)
        self.assertEqual([k for k, _ in events], ["reasoning", "delta", "done"])
        self.assertTrue(turn.thinking)
        page = self.client.get(f"/summaries/{self.summary_id}").text
        self.assertIn('<details class="think">', page)
        self.assertIn("先想清楚事件流的边界", page)

    def test_ask_session_not_listed_in_qa_home(self):
        self.send("什么是存算分离？")
        page = self.client.get("/qa").text
        self.assertNotIn("Super-agent 架构设计", page)
        with db.db() as conn:
            session_id = conn.execute(
                "SELECT id FROM qa_sessions WHERE summary_id = ?", (self.summary_id,)
            ).fetchone()["id"]
        # 直接打开知识问答的会话页会被送回总结详情页
        res = self.client.get(f"/qa/{session_id}", follow_redirects=False)
        self.assertEqual(res.status_code, 303)
        self.assertEqual(res.headers["location"], f"/summaries/{self.summary_id}")

    def test_reset_keeps_chat_and_starts_new_epoch(self):
        """「新开上下文」保留历史记录：只推进分段，模型上下文与模式锁定只看新分段。"""
        self.send("第一个问题", say="第一个回答")
        res = self.client.post(f"/summaries/{self.summary_id}/ask/reset",
                               follow_redirects=False)
        self.assertEqual(res.status_code, 303)
        self.assertEqual(res.headers["location"],
                         f"/summaries/{self.summary_id}#summary-qa")
        with db.db() as conn:
            session = conn.execute(
                "SELECT id, epoch, retrieval_mode, answer_enabled "
                "FROM qa_sessions WHERE summary_id = ?", (self.summary_id,)
            ).fetchone()
            rows = conn.execute(
                "SELECT role, content, epoch FROM qa_chat_messages "
                "WHERE session_id = ? ORDER BY id", (session["id"],),
            ).fetchall()
        # 消息一条没少，会话推进到第 2 段
        self.assertEqual(session["epoch"], 2)
        self.assertEqual(session["retrieval_mode"], "")
        self.assertEqual(session["answer_enabled"], 1)
        self.assertEqual([(r["role"], r["epoch"]) for r in rows],
                         [("user", 1), ("assistant", 1)])
        # 再点一次（当前分段为空）不会继续推进
        self.client.post(f"/summaries/{self.summary_id}/ask/reset")
        with db.db() as conn:
            self.assertEqual(conn.execute(
                "SELECT epoch FROM qa_sessions WHERE summary_id = ?", (self.summary_id,)
            ).fetchone()["epoch"], 2)
        # 页面仍能看到旧对话，且有分段分隔线，模式解锁
        page = self.client.get(f"/summaries/{self.summary_id}").text
        self.assertIn("第一个问题", page)
        self.assertIn("第一个回答", page)
        self.assertIn("新上下文开始", page)
        self.assertIn('var ragLocked = false;', page)
        # 新分段的第一轮：模型上下文里只有 system + 新提问，不带旧对话
        res, turn = self.send("第二个问题", say="第二个回答")
        self.assertEqual([k for k, _ in parse_sse(res.text)], ["delta", "done"])
        self.assertEqual(turn.messages[1], {"role": "user", "content": "第二个问题"})
        self.assertNotIn("第一个问题", json.dumps(turn.messages, ensure_ascii=False))
        self.assertNotIn("第一个回答", json.dumps(turn.messages, ensure_ascii=False))
        with db.db() as conn:
            rows = conn.execute(
                "SELECT role, epoch FROM qa_chat_messages WHERE session_id = ? ORDER BY id",
                (session["id"],),
            ).fetchall()
        self.assertEqual([(r["role"], r["epoch"]) for r in rows],
                         [("user", 1), ("assistant", 1), ("user", 2), ("assistant", 2)])
        page = self.client.get(f"/summaries/{self.summary_id}").text
        self.assertIn("新上下文开始", page)
        self.assertIn("第二个回答", page)

    def test_clear_deletes_all_messages(self):
        self.send("第一个问题", say="第一个回答")
        res = self.client.post(f"/summaries/{self.summary_id}/ask/clear",
                               follow_redirects=False)
        self.assertEqual(res.status_code, 303)
        self.assertEqual(res.headers["location"],
                         f"/summaries/{self.summary_id}#summary-qa")
        with db.db() as conn:
            session = conn.execute(
                "SELECT id, epoch, retrieval_mode, answer_enabled "
                "FROM qa_sessions WHERE summary_id = ?", (self.summary_id,)
            ).fetchone()
            count = conn.execute(
                "SELECT COUNT(*) AS c FROM qa_chat_messages WHERE session_id = ?",
                (session["id"],),
            ).fetchone()["c"]
        self.assertEqual(count, 0)
        self.assertEqual(session["epoch"], 1)
        self.assertEqual(session["retrieval_mode"], "")
        page = self.client.get(f"/summaries/{self.summary_id}").text
        self.assertNotIn("第一个回答", page)
        self.assertIn('var ragLocked = false;', page)

    def test_stop_keeps_question_and_partial_answer(self):
        """点停止不该把这一轮从对话里抹掉：提问留着，已经生成的部分落库。"""
        from app.ai import chat_turn

        def stopping_turn(messages, cfgs, attempts=2, temperature=0.2, thinking=False,
                          capability="resume_quiz"):
            yield ("say", "控制层负责编排")
            chat_turn.cancel("t-stop")      # 模拟用户在这一刻点了停止
            yield ("say", "，执行层负责跑任务")
            return {"say": "控制层负责编排，执行层负责跑任务", "question": "",
                    "done": False, "drifted": False, "usage": None, "reasoning": ""}

        with patch("app.main.stream_turn", stopping_turn), \
                patch("app.main.resolve_configs", return_value=[("http://fake", "k", "m")]):
            res = self.client.post(
                f"/summaries/{self.summary_id}/ask/send",
                json={"content": "两层为什么分开？", "turn_id": "t-stop"},
            )
        events = parse_sse(res.text)
        self.assertEqual([k for k, _ in events], ["delta", "stopped"])

        with db.db() as conn:
            rows = conn.execute(
                "SELECT role, content FROM qa_chat_messages ORDER BY id"
            ).fetchall()
        self.assertEqual([r["role"] for r in rows], ["user", "assistant"])
        self.assertEqual(rows[0]["content"], "两层为什么分开？")
        self.assertEqual(rows[1]["content"], "控制层负责编排")

    def test_stop_before_any_output_keeps_question_with_placeholder(self):
        """还没吐出正文就停止：提问保留并补占位回答，不能把这一轮删掉。"""
        from app.ai import chat_turn

        def stopping_turn(messages, cfgs, attempts=2, temperature=0.2, thinking=False,
                          capability="resume_quiz"):
            chat_turn.cancel("t-stop-empty")
            yield ("reasoning", "还没想完")
            return {"say": "", "question": "", "done": False, "drifted": False,
                    "usage": None, "reasoning": "还没想完"}

        with patch("app.main.stream_turn", stopping_turn), \
                patch("app.main.resolve_configs", return_value=[("http://fake", "k", "m")]):
            res = self.client.post(
                f"/summaries/{self.summary_id}/ask/send",
                json={"content": "还没输出就停了", "turn_id": "t-stop-empty"},
            )
        events = parse_sse(res.text)
        self.assertEqual([k for k, _ in events], ["stopped"])
        with db.db() as conn:
            rows = conn.execute(
                "SELECT role, content FROM qa_chat_messages ORDER BY id"
            ).fetchall()
        self.assertEqual([r["role"] for r in rows], ["user", "assistant"])
        self.assertEqual(rows[0]["content"], "还没输出就停了")
        self.assertIn("已停止生成", rows[1]["content"])
        # 刷新后这一轮还在，且「新开上下文」按钮可见（模式已锁定）
        page = self.client.get(f"/summaries/{self.summary_id}").text
        self.assertIn("还没输出就停了", page)
        self.assertIn("已停止生成", page)
        reset_attr = page.split('id="qa-reset"', 1)[1].split(">", 1)[0]
        self.assertNotIn("hidden", reset_attr)
        self.assertIn('var ragLocked = true;', page)

    def test_stop_right_at_completion_still_stores_full_reply(self):
        """停止信号和生成完成撞在一起：完整回答已经生成，照样落库不丢。"""
        from app.ai import chat_turn

        def finishing_turn(messages, cfgs, attempts=2, temperature=0.2, thinking=False,
                           capability="resume_quiz"):
            chat_turn.cancel("t-stop-race")
            if False:
                yield ("say", "")
            return {"say": "完整回答不能丢", "question": "", "done": False,
                    "drifted": False, "usage": {"prompt_tokens": 5, "completion_tokens": 6},
                    "reasoning": ""}

        with patch("app.main.stream_turn", finishing_turn), \
                patch("app.main.resolve_configs", return_value=[("http://fake", "k", "m")]):
            res = self.client.post(
                f"/summaries/{self.summary_id}/ask/send",
                json={"content": "刚好点停止", "turn_id": "t-stop-race"},
            )
        events = parse_sse(res.text)
        self.assertEqual([k for k, _ in events], ["stopped"])
        with db.db() as conn:
            rows = conn.execute(
                "SELECT role, content FROM qa_chat_messages ORDER BY id"
            ).fetchall()
        self.assertEqual([r["role"] for r in rows], ["user", "assistant"])
        self.assertEqual(rows[1]["content"], "完整回答不能丢")

    def test_failure_rolls_back_user_message(self):
        from app.ai.llm import AIError
        with patch("app.main.resolve_configs", side_effect=AIError("能力还没配置")):
            res = self.client.post(
                f"/summaries/{self.summary_id}/ask/send",
                json={"content": "会失败的问题", "turn_id": "t1"},
            )
        events = parse_sse(res.text)
        self.assertEqual([k for k, _ in events], ["error"])
        self.assertIn("能力还没配置", events[0][1]["error"])
        # 失败的那一轮不留在库里：会话是空的，没有半截 user 消息
        with db.db() as conn:
            count = conn.execute(
                "SELECT COUNT(*) AS c FROM qa_chat_messages"
            ).fetchone()["c"]
        self.assertEqual(count, 0)


RAG_CONTENT = """# 网络笔记

## 传输层

### TCP 三次握手是什么？

TCP 三次握手用于建立连接：客户端发送 SYN，服务端回复 SYN-ACK，客户端再发 ACK。

### UDP 和 TCP 的区别？

UDP 无连接、不可靠；TCP 面向连接、可靠传输。

## 应用层

### HTTP 和 HTTPS 的区别？

HTTP 明文传输，HTTPS 在 HTTP 与 TCP 之间加入 TLS 加密。
"""


class SummaryAskRagTest(unittest.TestCase):
    """知识总结 AI 问答的 RAG 模式：4 种召回策略、TOP1 引用、首轮后锁定、关闭回答不调模型。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = patch.object(db, "DB_PATH", Path(self.tmp.name) / "test.db")
        self.patch.start()
        self.client = TestClient(app)
        self.client.__enter__()
        with db.db() as conn:
            module_id = conn.execute(
                "INSERT INTO modules (name, sort_order, created_at) VALUES ('网络', 0, ?)",
                (db.now(),),
            ).lastrowid
            self.summary_id = create_summary(
                conn, module_id, "网络笔记", RAG_CONTENT)

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.patch.stop()
        self.tmp.cleanup()

    def post(self, payload: dict):
        return self.client.post(
            f"/summaries/{self.summary_id}/ask/send", json=payload)

    def session(self):
        with db.db() as conn:
            return conn.execute(
                "SELECT * FROM qa_sessions WHERE summary_id = ?", (self.summary_id,)
            ).fetchone()

    def test_keyword_no_answer_returns_recall_without_llm(self):
        with patch("app.main.stream_turn", side_effect=AssertionError("不应调用模型")), \
                patch("app.main.resolve_configs",
                      side_effect=AssertionError("关闭回答不应解析模型配置")):
            res = self.post({
                "content": "TCP 三次握手过程", "turn_id": "t-rag",
                "mode": "keyword", "answer": False, "thinking": True,
            })
        events = parse_sse(res.text)
        self.assertEqual([k for k, _ in events], ["status", "recall", "done"])
        self.assertIn("BM25", events[0][1]["t"])
        recall = events[1][1]
        self.assertEqual(recall["title"], "TCP 三次握手是什么？")
        self.assertEqual(recall["section"], "传输层")
        self.assertEqual(recall["mode"], "keyword")
        self.assertEqual(recall["mode_label"], "BM25 关键词")
        done = events[-1][1]
        self.assertIn("SYN-ACK", done["reply"])
        self.assertEqual(done["recall"]["title"], "TCP 三次握手是什么？")
        self.assertIsNone(done["usage"])

        session = self.session()
        self.assertEqual(session["retrieval_mode"], "keyword")
        self.assertEqual(session["answer_enabled"], 0)
        with db.db() as conn:
            rows = conn.execute(
                "SELECT role, content, recall, prompt_tokens, completion_tokens "
                "FROM qa_chat_messages WHERE session_id = ? ORDER BY id",
                (session["id"],),
            ).fetchall()
        self.assertEqual([r["role"] for r in rows], ["user", "assistant"])
        self.assertEqual(json.loads(rows[1]["recall"])["title"], "TCP 三次握手是什么？")
        self.assertEqual(rows[1]["prompt_tokens"], 0)

        # 刷新页面：引用卡片、锁定状态与禁用按钮都在
        page = self.client.get(f"/summaries/{self.summary_id}").text
        self.assertIn('class="chat-recall"', page)
        self.assertIn("TCP 三次握手是什么？", page)
        self.assertIn("BM25 关键词", page)
        self.assertIn('var ragLocked = true;', page)
        self.assertIn('var ragMode = "keyword";', page)
        self.assertIn('var ragAnswer = false;', page)
        mode_attr = page.split('id="qa-mode-btn"', 1)[1].split(">", 1)[0]
        self.assertIn("disabled", mode_attr)
        answer_attr = page.split('id="qa-answer-btn"', 1)[1].split(">", 1)[0]
        self.assertIn("disabled", answer_attr)

    def test_mode_locked_after_first_turn(self):
        with patch("app.main.stream_turn", side_effect=AssertionError("不应调用模型")):
            self.post({
                "content": "TCP 三次握手过程", "turn_id": "t1",
                "mode": "keyword", "answer": False,
            })
            # 第二轮即使客户端请求切回全文 + 回答，服务端也按首轮锁定的 keyword/不回答执行
            res = self.post({
                "content": "UDP 和 TCP 的区别", "turn_id": "t2",
                "mode": "full", "answer": True,
            })
        events = parse_sse(res.text)
        self.assertEqual([k for k, _ in events], ["status", "recall", "done"])
        self.assertEqual(events[1][1]["mode"], "keyword")
        self.assertEqual(events[1][1]["title"], "UDP 和 TCP 的区别？")
        self.assertIn("UDP 无连接", events[-1][1]["reply"])
        session = self.session()
        self.assertEqual(session["retrieval_mode"], "keyword")
        self.assertEqual(session["answer_enabled"], 0)
        with db.db() as conn:
            count = conn.execute(
                "SELECT COUNT(*) AS c FROM qa_chat_messages WHERE session_id = ?",
                (session["id"],),
            ).fetchone()["c"]
        self.assertEqual(count, 4)

    def test_rag_answer_mode_only_puts_recalled_question_in_context(self):
        captured = {}

        def fake(messages, cfgs, attempts=2, temperature=0.2, thinking=False,
                 capability="resume_quiz"):
            captured["messages"] = messages
            captured["thinking"] = thinking
            captured["capability"] = capability
            yield ("say", "三次握手用于同步初始序列号。")
            return {
                "say": "三次握手用于同步初始序列号。", "question": "", "done": False,
                "drifted": False,
                "usage": {"prompt_tokens": 120, "completion_tokens": 20,
                          "prompt_cache_hit_tokens": 40, "prompt_cache_miss_tokens": 80},
                "reasoning": "",
                "model": "deepseek-v4.1-flash-1017",
                "base_url": "https://maas.qianwenaiapi.com/compatible-mode/v1",
            }

        with patch("app.main.stream_turn", fake), \
                patch("app.main.resolve_configs", return_value=[("http://fake", "k", "m")]):
            res = self.post({
                "content": "TCP 三次握手过程", "turn_id": "t-ans",
                "mode": "keyword", "answer": True, "thinking": True,
            })
        events = parse_sse(res.text)
        self.assertEqual([k for k, _ in events], ["status", "recall", "delta", "done"])
        system = captured["messages"][0]["content"]
        self.assertIn("检索模式说明", system)
        self.assertIn("TCP 三次握手是什么？", system)
        self.assertIn("SYN-ACK", system)
        # 只带召回的 TOP1 题目，其他题目正文不能出现在上下文里
        self.assertNotIn("UDP 无连接", system)
        self.assertNotIn("HTTP 明文传输", system)
        self.assertEqual(captured["capability"], "summary_ask")
        self.assertTrue(captured["thinking"])
        done = events[-1][1]
        self.assertEqual(done["recall"]["title"], "TCP 三次握手是什么？")
        self.assertEqual(done["billing"]["cache_hit_tokens"], 40)
        self.assertEqual(done["billing"]["total"], 0.0001608)

        page = self.client.get(f"/summaries/{self.summary_id}").text
        self.assertIn('class="chat-recall"', page)
        self.assertIn('class="bill-slot"', page)

    def test_vector_mode_uses_local_embedding(self):
        def fake_embed(texts):
            rows = []
            for text in texts:
                if "UDP" in text:
                    rows.append([0.0, 1.0, 0.0])
                elif "HTTP" in text:
                    rows.append([1.0, 0.0, 0.0])
                else:
                    rows.append([0.0, 0.0, 1.0])
            return np.asarray(rows, dtype=np.float32)

        with patch("app.summary_rag.embed_texts", fake_embed), \
                patch("app.main.stream_turn", side_effect=AssertionError("不应调用模型")):
            res = self.post({
                "content": "UDP 和 TCP 的区别", "turn_id": "t-vec",
                "mode": "vector", "answer": False,
            })
            events = parse_sse(res.text)
            self.assertEqual([k for k, _ in events], ["status", "recall", "done"])
            self.assertIn("首次向量召回", events[0][1]["t"])
            recall = events[1][1]
            self.assertEqual(recall["title"], "UDP 和 TCP 的区别？")
            self.assertEqual(recall["mode_label"], "向量召回")
            self.assertAlmostEqual(recall["vector"], 1.0, places=3)
            self.assertIsNone(recall["bm25"])
            # 第二次同一篇总结走缓存，状态提示不再说「首次」
            self.client.post(f"/summaries/{self.summary_id}/ask/reset")
            res = self.post({
                "content": "TCP 三次握手过程", "turn_id": "t-vec-2",
                "mode": "vector", "answer": False,
            })
            events = parse_sse(res.text)
            self.assertEqual([k for k, _ in events], ["status", "recall", "done"])
            self.assertNotIn("首次", events[0][1]["t"])
            self.assertIn("bge-m3", events[0][1]["t"])

    def test_reset_unlocks_mode(self):
        with patch("app.main.stream_turn", side_effect=AssertionError("不应调用模型")):
            self.post({
                "content": "TCP 三次握手过程", "turn_id": "t1",
                "mode": "keyword", "answer": False,
            })
        res = self.client.post(
            f"/summaries/{self.summary_id}/ask/reset", follow_redirects=False)
        self.assertEqual(res.status_code, 303)
        self.assertEqual(res.headers["location"],
                         f"/summaries/{self.summary_id}#summary-qa")
        session = self.session()
        self.assertEqual(session["retrieval_mode"], "")
        self.assertEqual(session["answer_enabled"], 1)
        self.assertEqual(session["epoch"], 2)
        with db.db() as conn:
            # 历史消息保留（1 问 1 答，属于旧分段 1）
            rows = conn.execute(
                "SELECT role, epoch FROM qa_chat_messages WHERE session_id = ? ORDER BY id",
                (session["id"],),
            ).fetchall()
        self.assertEqual([(r["role"], r["epoch"]) for r in rows],
                         [("user", 1), ("assistant", 1)])
        page = self.client.get(f"/summaries/{self.summary_id}").text
        self.assertIn('var ragLocked = false;', page)
        mode_attr = page.split('id="qa-mode-btn"', 1)[1].split(">", 1)[0]
        self.assertNotIn("disabled", mode_attr)

    def test_stop_during_retrieval_still_stores_recall(self):
        """检索期间点了停止：结果出来照样落库，刷新后不会只剩一条没有回答的提问。"""
        from app.ai import chat_turn

        result = {
            "mode": "keyword", "mode_label": "BM25 关键词", "index": 0,
            "title": "TCP 三次握手是什么？", "section": "传输层",
            "content": "TCP 三次握手用于建立连接。", "score": 3.3,
            "bm25": 3.3, "vector": None, "units_total": 3,
        }

        def fake_retrieve(*args, **kwargs):
            chat_turn.cancel("t-stop-rag")
            return result

        with patch("app.main.summary_rag.retrieve", fake_retrieve), \
                patch("app.main.stream_turn", side_effect=AssertionError("不应调用模型")):
            res = self.post({
                "content": "TCP 三次握手过程", "turn_id": "t-stop-rag",
                "mode": "keyword", "answer": False,
            })
        events = parse_sse(res.text)
        self.assertEqual([k for k, _ in events], ["status", "recall", "done"])
        self.assertEqual(events[-1][1]["recall"]["title"], "TCP 三次握手是什么？")
        with db.db() as conn:
            rows = conn.execute(
                "SELECT role, content, recall FROM qa_chat_messages ORDER BY id"
            ).fetchall()
        self.assertEqual([r["role"] for r in rows], ["user", "assistant"])
        self.assertIn("TCP 三次握手", rows[1]["content"])
        self.assertEqual(json.loads(rows[1]["recall"])["title"], "TCP 三次握手是什么？")

    def test_first_turn_failure_resets_mode(self):
        with patch("app.summary_rag.retrieve",
                   side_effect=summary_rag.RagError("本地 bge-m3 模型未就绪")):
            res = self.post({
                "content": "TCP 三次握手过程", "turn_id": "t-err",
                "mode": "hybrid", "answer": False,
            })
        events = parse_sse(res.text)
        self.assertEqual([k for k, _ in events], ["status", "error"])
        self.assertIn("bge-m3", events[1][1]["error"])
        session = self.session()
        self.assertEqual(session["retrieval_mode"], "")
        with db.db() as conn:
            count = conn.execute(
                "SELECT COUNT(*) AS c FROM qa_chat_messages WHERE session_id = ?",
                (session["id"],),
            ).fetchone()["c"]
        self.assertEqual(count, 0)


if __name__ == "__main__":
    unittest.main()
