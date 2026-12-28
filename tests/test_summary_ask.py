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
        # 没问过之前不建会话；「删除会话」先渲染成隐藏的，本轮结束后由前端放出
        with db.db() as conn:
            self.assertIsNone(conn.execute(
                "SELECT id FROM qa_sessions WHERE summary_id = ?", (self.summary_id,)
            ).fetchone())
        self.assertIn('id="qa-delete"', page)
        self.assertIn("删除会话", page)
        self.assertIn('id="qa-new-session"', page)
        self.assertIn("新建会话", page)
        self.assertIn('id="qa-history-btn"', page)
        self.assertIn("历史会话", page)
        self.assertNotIn("清空记录", page)
        self.assertNotIn("新开上下文", page)
        delete_attr = page.split('id="qa-delete"', 1)[1].split(">", 1)[0]
        self.assertIn("hidden", delete_attr)

    def test_right_click_menu_offers_new_and_current_session(self):
        """选中文字右键先弹出选择菜单：问 AI（新会话）/ 问 AI，并带上问答+不召回+深度思考预设。"""
        page = self.client.get(f"/summaries/{self.summary_id}").text
        self.assertIn('id="qa-ctx-menu"', page)
        menu_attr = page.split('id="qa-ctx-menu"', 1)[1].split(">", 1)[0]
        self.assertIn("hidden", menu_attr)
        self.assertIn('id="qa-ctx-new"', page)
        self.assertIn('id="qa-ctx-current"', page)
        self.assertIn("问 AI（新会话）", page)
        # 右键处理只弹菜单，点击菜单后才按选择打开弹窗并套用预设
        self.assertIn("openCtxMenu", page)
        self.assertIn("applyAskPreset", page)
        self.assertIn("setStrategy('none')", page)
        self.assertIn("setThink(true)", page)
        self.assertIn("SESSIONS_URL + '/new'", page)
        # 通用的聊天面板支持外部指定深度思考开关
        app_js = Path(__file__).resolve().parent.parent / "app" / "static" / "app.js"
        self.assertIn("setThink: function", app_js.read_text(encoding="utf-8"))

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

        # 重新打开详情页：历史消息与「删除会话」都在
        page = self.client.get(f"/summaries/{self.summary_id}").text
        self.assertIn("因为两者的扩缩容节奏不同。", page)
        self.assertIn("删除会话", page)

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

    def test_clear_deletes_current_session_physically(self):
        """删除会话：物理删除当前会话及其消息，下一轮用全新会话，不再带旧对话。"""
        self.send("第一个问题", say="第一个回答")
        with db.db() as conn:
            old_id = conn.execute(
                "SELECT id FROM qa_sessions WHERE summary_id = ?", (self.summary_id,)
            ).fetchone()["id"]
        res = self.client.post(f"/summaries/{self.summary_id}/ask/clear",
                               follow_redirects=False)
        self.assertEqual(res.status_code, 303)
        self.assertEqual(res.headers["location"],
                         f"/summaries/{self.summary_id}#summary-qa")
        with db.db() as conn:
            self.assertIsNone(conn.execute(
                "SELECT id FROM qa_sessions WHERE id = ?", (old_id,)
            ).fetchone())
            count = conn.execute(
                "SELECT COUNT(*) AS c FROM qa_chat_messages WHERE session_id = ?",
                (old_id,),
            ).fetchone()["c"]
        self.assertEqual(count, 0)
        page = self.client.get(f"/summaries/{self.summary_id}").text
        self.assertNotIn("第一个回答", page)
        # 清空后页面回到「AI 问答」默认状态，不再有检索模式切换按钮
        self.assertNotIn("ragLocked", page)
        self.assertNotIn('id="qa-chat-retrieval"', page)
        self.assertIn('var ragMode = "full";', page)
        # 删除后的第一轮：创建新会话，模型上下文只有 system + 新提问
        res, turn = self.send("第二个问题", say="第二个回答")
        self.assertEqual([k for k, _ in parse_sse(res.text)], ["delta", "done"])
        self.assertEqual(turn.messages[1], {"role": "user", "content": "第二个问题"})
        self.assertNotIn("第一个问题", json.dumps(turn.messages, ensure_ascii=False))
        self.assertNotIn("第一个回答", json.dumps(turn.messages, ensure_ascii=False))
        with db.db() as conn:
            new_id = conn.execute(
                "SELECT id FROM qa_sessions WHERE summary_id = ?", (self.summary_id,)
            ).fetchone()["id"]
        self.assertNotEqual(new_id, old_id)

    def test_single_summary_new_history_select_and_delete(self):
        """单篇总结也支持多会话：新建保留旧会话、历史列表/查看/删除、删除当前物理删除。"""
        self.send("第一个问题", say="第一个回答")
        with db.db() as conn:
            first_id = conn.execute(
                "SELECT id FROM qa_sessions WHERE summary_id = ?", (self.summary_id,)
            ).fetchone()["id"]
        res = self.client.post(
            f"/summaries/{self.summary_id}/ask/sessions/new",
            headers={"Accept": "application/json"})
        self.assertEqual(res.json(), {"ok": True})
        # 当前页面是空白新会话，旧会话语料仍在库里
        page = self.client.get(f"/summaries/{self.summary_id}").text
        self.assertNotIn("第一个回答", page)
        self.assertIn('id="qa-empty"', page)
        with db.db() as conn:
            self.assertIsNotNone(conn.execute(
                "SELECT 1 FROM qa_sessions WHERE id = ?", (first_id,)
            ).fetchone())
        self.send("第二个问题", say="第二个回答")
        history = self.client.get(
            f"/summaries/{self.summary_id}/ask/sessions").json()
        self.assertEqual(history["total"], 2)
        self.assertEqual([s["title"] for s in history["sessions"]],
                         ["第一个问题", "第二个问题"])
        self.assertEqual(history["sessions"][0]["id"], first_id)
        self.assertEqual([s["is_current"] for s in history["sessions"]], [False, True])
        second_id = history["sessions"][1]["id"]
        self.assertNotEqual(first_id, second_id)
        # 查看旧会话：切换当前会话后详情页显示第一轮记录，可继续上下文
        res = self.client.post(
            f"/summaries/{self.summary_id}/ask/sessions/{first_id}/select",
            headers={"Accept": "application/json"})
        self.assertEqual(res.json(), {"ok": True})
        self.assertIn("第一个回答", self.client.get(
            f"/summaries/{self.summary_id}").text)
        # 删除历史会话（非当前）只删它
        res = self.client.post(
            f"/summaries/{self.summary_id}/ask/sessions/{second_id}/delete",
            headers={"Accept": "application/json"})
        self.assertEqual(res.json(), {"ok": True, "deleted_current": False})
        with db.db() as conn:
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM qa_sessions WHERE id = ?", (second_id,)
            ).fetchone())
            self.assertIsNotNone(conn.execute(
                "SELECT 1 FROM qa_sessions WHERE id = ?", (first_id,)
            ).fetchone())
        # 删除当前会话：物理删除并回到空白
        res = self.client.post(
            f"/summaries/{self.summary_id}/ask/sessions/current/delete",
            headers={"Accept": "application/json"})
        self.assertEqual(res.json(), {"ok": True})
        with db.db() as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS c FROM qa_sessions WHERE summary_id = ?",
                (self.summary_id,),
            ).fetchone()["c"], 0)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS c FROM qa_chat_messages WHERE session_id = ?",
                (first_id,),
            ).fetchone()["c"], 0)
        page = self.client.get(f"/summaries/{self.summary_id}").text
        self.assertNotIn("第一个回答", page)
        self.assertIn('id="qa-empty"', page)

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
        # 刷新后这一轮还在，且「删除会话」按钮可见
        page = self.client.get(f"/summaries/{self.summary_id}").text
        self.assertIn("还没输出就停了", page)
        self.assertIn("已停止生成", page)
        delete_attr = page.split('id="qa-delete"', 1)[1].split(">", 1)[0]
        self.assertNotIn("hidden", delete_attr)
        self.assertIn('var ragMode = "full";', page)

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
    """知识总结 AI 问答的 RAG 模式：4 种召回策略、TOP-K 引用、首轮后锁定、关闭回答不调模型。"""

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
                "mode": "keyword", "answer": False, "thinking": True, "top_k": 1,
            })
        events = parse_sse(res.text)
        self.assertEqual([k for k, _ in events], ["status", "recall", "done"])
        self.assertIn("BM25", events[0][1]["t"])
        recall = events[1][1]
        self.assertEqual(recall["title"], "TCP 三次握手是什么？")
        self.assertEqual(recall["section"], "传输层")
        self.assertEqual(recall["mode"], "keyword")
        self.assertEqual(recall["mode_label"], "BM25 关键词")
        self.assertEqual(recall["top_k"], 1)
        self.assertEqual(len(recall["items"]), 1)
        done = events[-1][1]
        # 检索模式不展开正文：回复为空，题目和对应的回答都在 items 里（点开入口才看）
        self.assertEqual(done["reply"], "")
        self.assertEqual(done["recall"]["title"], "TCP 三次握手是什么？")
        self.assertIn("SYN-ACK", done["recall"]["items"][0]["content"])
        self.assertIsNone(done["usage"])

        session = self.session()
        self.assertEqual(session["retrieval_mode"], "keyword")
        self.assertEqual(session["answer_enabled"], 0)
        self.assertEqual(session["top_k"], 1)
        with db.db() as conn:
            rows = conn.execute(
                "SELECT role, content, recall, prompt_tokens, completion_tokens "
                "FROM qa_chat_messages WHERE session_id = ? ORDER BY id",
                (session["id"],),
            ).fetchall()
        self.assertEqual([r["role"] for r in rows], ["user", "assistant"])
        self.assertEqual(rows[1]["content"], "")
        stored = json.loads(rows[1]["recall"])
        self.assertEqual(stored["title"], "TCP 三次握手是什么？")
        self.assertIn("SYN-ACK", stored["items"][0]["content"])
        self.assertEqual(rows[1]["prompt_tokens"], 0)

        # 刷新页面：本次召回结果大框 + 题目入口按钮 + 弹窗用模板 + 锁定状态与禁用按钮都在
        page = self.client.get(f"/summaries/{self.summary_id}").text
        self.assertIn('class="chat-recall-box"', page)
        self.assertIn("本次召回结果", page)
        self.assertIn("共 1 道题目", page)
        self.assertEqual(page.count('class="recall-item"'), 1)
        self.assertIn('class="recall-tpl"', page)
        self.assertIn('<div class="recall-q">TCP 三次握手是什么？</div>', page)
        self.assertNotIn('<details class="chat-recall"', page)   # 不再原地展开
        self.assertIn('id="recall-modal"', page)
        self.assertIn("TCP 三次握手是什么？", page)
        self.assertIn("SYN-ACK", page)
        self.assertIn("BM25 关键词", page)
        self.assertIn('var ragMode = "keyword";', page)
        self.assertIn('var topK = 1;', page)
        self.assertNotIn("ragLocked", page)
        # 检索题目已拆成独立的「知识检索」模块：弹窗里不再有检索/问答模式切换
        self.assertNotIn('id="qa-chat-retrieval"', page)
        self.assertNotIn('id="qa-chat-qa"', page)
        # 检索策略与题目数量不固定：按钮保持可用
        strategy_attr = page.split('id="qa-mode-btn"', 1)[1].split(">", 1)[0]
        self.assertNotIn("disabled", strategy_attr)
        topk_attr = page.split('id="qa-topk-btn"', 1)[1].split(">", 1)[0]
        self.assertNotIn("disabled", topk_attr)
        # 检索模式不展开正文：没有回答气泡
        self.assertNotIn('class="chat-msg assistant md-bubble"', page)

    def test_switch_retrieval_to_qa_and_back_multi_turn(self):
        """对话模式可以来回切：切到问答（不召回）时保留上一轮召回的题目与正文。"""
        calls = []

        def fake(messages, cfgs, attempts=2, temperature=0.2, thinking=False,
                 capability="resume_quiz"):
            calls.append(messages)
            yield ("say", "问答模式回答")
            return {"say": "问答模式回答", "question": "", "done": False,
                    "drifted": False,
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                    "reasoning": ""}

        # 第 1 轮：检索模式（不调模型），只召回题目入口
        with patch("app.main.stream_turn", side_effect=AssertionError("检索模式不应调用模型")):
            r1 = self.post({
                "content": "TCP 三次握手过程", "turn_id": "t-sw-1",
                "chat_mode": "retrieval", "mode": "keyword", "top_k": 1,
            })
        self.assertEqual([k for k, _ in parse_sse(r1.text)], ["status", "recall", "done"])
        self.assertEqual(self.session()["answer_enabled"], 0)

        # 第 2 轮：切到问答模式（不召回），历史里把检索模式的 recall 还原成正文
        with patch("app.main.stream_turn", fake), \
                patch("app.main.resolve_configs", return_value=[("http://fake", "k", "m")]):
            r2 = self.post({
                "content": "回答我上一个问题", "turn_id": "t-sw-2",
                "chat_mode": "qa", "mode": "none", "thinking": True,
            })
        self.assertEqual([k for k, _ in parse_sse(r2.text)], ["delta", "done"])
        msgs = calls[0]
        self.assertEqual(msgs[0]["role"], "system")
        self.assertIn("不召回模式说明", msgs[0]["content"])
        self.assertIn("之前检索模式召回过的题目与参考正文", msgs[0]["content"])
        roles = [m["role"] for m in msgs[1:]]
        self.assertEqual(roles, ["user", "assistant", "user"])
        self.assertIn("TCP 三次握手过程", msgs[1]["content"])
        # 检索模式不生成回答正文，但召回结果里的题目与参考正文要保留进历史
        self.assertIn("上一轮是检索模式", msgs[2]["content"])
        self.assertIn("TCP 三次握手是什么？", msgs[2]["content"])
        self.assertIn("TCP 三次握手用于建立连接", msgs[2]["content"])
        self.assertEqual(msgs[3]["content"], "回答我上一个问题")
        session = self.session()
        self.assertEqual(session["answer_enabled"], 1)
        self.assertEqual(session["retrieval_mode"], "none")

        # 第 3 轮：切回检索模式，重新走本地检索、不调模型
        with patch("app.main.stream_turn", side_effect=AssertionError("检索模式不应调用模型")):
            r3 = self.post({
                "content": "UDP 和 TCP 的区别", "turn_id": "t-sw-3",
                "chat_mode": "retrieval", "mode": "keyword", "top_k": 1,
            })
        events3 = parse_sse(r3.text)
        self.assertEqual([k for k, _ in events3], ["status", "recall", "done"])
        self.assertEqual(events3[1][1]["mode"], "keyword")
        session = self.session()
        self.assertEqual(session["answer_enabled"], 0)
        self.assertEqual(session["retrieval_mode"], "keyword")
        page = self.client.get(f"/summaries/{self.summary_id}").text
        self.assertIn('var ragMode = "keyword";', page)
        self.assertNotIn('id="qa-chat-retrieval"', page)
        self.assertNotIn('id="qa-chat-qa"', page)

    def test_strategy_and_topk_can_change_each_turn(self):
        """同一模式下检索策略 / 题目数量每轮可换；全部写入会话作为刷新默认值。"""
        with patch("app.main.stream_turn", side_effect=AssertionError("不应调用模型")):
            res = self.post({
                "content": "TCP 三次握手过程", "turn_id": "t-a",
                "chat_mode": "retrieval", "mode": "keyword", "top_k": 1,
            })
        self.assertEqual([k for k, _ in parse_sse(res.text)], ["status", "recall", "done"])

        def fake_embed(texts):
            return np.asarray([[0.0, 1.0, 0.0] for _ in texts], dtype=np.float32)

        with patch("app.summary_rag.embed_texts", fake_embed), \
                patch("app.main.stream_turn",
                      side_effect=AssertionError("检索模式不应调用模型")):
            res = self.post({
                "content": "TCP 三次握手过程", "turn_id": "t-b",
                "chat_mode": "retrieval", "mode": "hybrid", "top_k": 3,
            })
        events = parse_sse(res.text)
        self.assertEqual([k for k, _ in events], ["status", "recall", "done"])
        recall = events[1][1]
        self.assertEqual(recall["mode"], "hybrid")
        self.assertEqual(recall["top_k"], 3)
        self.assertEqual(len(recall["items"]), 3)
        self.assertEqual(events[-1][1]["reply"], "")
        session = self.session()
        self.assertEqual(session["answer_enabled"], 0)
        self.assertEqual(session["retrieval_mode"], "hybrid")
        self.assertEqual(session["top_k"], 3)

        page = self.client.get(f"/summaries/{self.summary_id}").text
        self.assertIn('var ragMode = "hybrid";', page)
        self.assertIn('var topK = 3;', page)
        for bid in ('id="qa-mode-btn"', 'id="qa-topk-btn"'):
            attr = page.split(bid, 1)[1].split(">", 1)[0]
            self.assertNotIn("disabled", attr)
        # 混合召回才需要检索数量：数量选择器显示
        topk_attr = page.split('id="qa-topk-picker"', 1)[1].split(">", 1)[0]
        self.assertNotIn("hidden", topk_attr)
        self.assertNotIn('id="qa-chat-retrieval"', page)

    def test_qa_mode_can_switch_strategy_topk_and_thinking_each_turn(self):
        """问答模式下每轮可在全文召回 / RAG 策略 / 不召回间切换，并改 TOP 数量与深度思考。"""
        calls = []

        def fake(messages, cfgs, attempts=2, temperature=0.2, thinking=False,
                 capability="resume_quiz"):
            calls.append({"messages": messages, "thinking": thinking})
            yield ("say", "回答")
            return {"say": "回答", "question": "", "done": False, "drifted": False,
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5}, "reasoning": ""}

        with patch("app.main.stream_turn", fake), \
                patch("app.main.resolve_configs", return_value=[("http://fake", "k", "m")]):
            r1 = self.post({
                "content": "TCP 三次握手过程", "turn_id": "q1",
                "chat_mode": "qa", "mode": "keyword", "top_k": 1, "thinking": False,
            })
            r2 = self.post({
                "content": "总结整篇文章", "turn_id": "q2",
                "chat_mode": "qa", "mode": "full", "top_k": 2, "thinking": True,
            })
        self.assertEqual([k for k, _ in parse_sse(r1.text)],
                         ["status", "recall", "delta", "done"])
        self.assertEqual([k for k, _ in parse_sse(r2.text)], ["delta", "done"])
        # 第二轮换到全文召回：无 recall 事件，上下文带整篇总结，深度思考生效
        sys2 = calls[1]["messages"][0]["content"]
        self.assertNotIn("检索模式说明", sys2)
        self.assertIn("HTTP 明文传输", sys2)
        self.assertTrue(calls[1]["thinking"])
        self.assertFalse(calls[0]["thinking"])
        session = self.session()
        self.assertEqual(session["answer_enabled"], 1)        # 仍是问答模式
        self.assertEqual(session["retrieval_mode"], "full")
        self.assertEqual(session["top_k"], 2)

    def test_qa_no_recall_mode_answers_from_history_only(self):
        """不召回策略：不发 recall 事件、不塞文章正文，只带对话历史让模型回答。"""
        calls = []

        def fake(messages, cfgs, attempts=2, temperature=0.2, thinking=False,
                 capability="resume_quiz"):
            calls.append({"messages": messages, "thinking": thinking})
            yield ("say", "根据上一轮的回答继续解释")
            return {"say": "根据上一轮的回答继续解释", "question": "", "done": False,
                    "drifted": False,
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                    "reasoning": ""}

        with patch("app.main.stream_turn", fake), \
                patch("app.main.resolve_configs", return_value=[("http://fake", "k", "m")]):
            r1 = self.post({
                "content": "刚才那个概念再举个例子", "turn_id": "q-none-1",
                "chat_mode": "qa", "mode": "none", "thinking": False,
            })
            # 第二轮带上第一轮回答作为上下文
            r2 = self.post({
                "content": "那它和另一种有什么区别？", "turn_id": "q-none-2",
                "chat_mode": "qa", "mode": "none", "thinking": False,
            })
        self.assertEqual([k for k, _ in parse_sse(r1.text)], ["delta", "done"])
        self.assertEqual([k for k, _ in parse_sse(r2.text)], ["delta", "done"])
        system = calls[0]["messages"][0]["content"]
        self.assertIn("不召回模式说明", system)
        self.assertNotIn("## 知识总结全文", system)
        self.assertNotIn("HTTP 明文传输", system)
        self.assertNotIn("TCP 三次握手用于建立连接", system)   # 没有任何文章正文注入
        self.assertEqual(calls[1]["messages"][1:], [
            {"role": "user", "content": "刚才那个概念再举个例子"},
            {"role": "assistant", "content": "根据上一轮的回答继续解释"},
            {"role": "user", "content": "那它和另一种有什么区别？"},
        ])
        session = self.session()
        self.assertEqual(session["answer_enabled"], 1)
        self.assertEqual(session["retrieval_mode"], "none")

        page = self.client.get(f"/summaries/{self.summary_id}").text
        self.assertIn('var ragMode = "none";', page)
        self.assertNotIn('class="chat-recall-box"', page)
        self.assertIn("不召回", page)
        self.assertNotIn('id="qa-chat-retrieval"', page)
        self.assertIn("data-mode=\"none\"", page)
        # 不召回同样不需要检索数量：数量选择器隐藏
        topk_attr = page.split('id="qa-topk-picker"', 1)[1].split(">", 1)[0]
        self.assertIn("hidden", topk_attr)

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
                "mode": "keyword", "answer": True, "thinking": True, "top_k": 1,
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
        self.assertIn('class="chat-recall-box"', page)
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
            self.client.post(f"/summaries/{self.summary_id}/ask/clear")
            res = self.post({
                "content": "TCP 三次握手过程", "turn_id": "t-vec-2",
                "mode": "vector", "answer": False,
            })
            events = parse_sse(res.text)
            self.assertEqual([k for k, _ in events], ["status", "recall", "done"])
            self.assertNotIn("首次", events[0][1]["t"])
            self.assertIn("bge-m3", events[0][1]["t"])

    def test_clear_unlocks_mode(self):
        with patch("app.main.stream_turn", side_effect=AssertionError("不应调用模型")):
            self.post({
                "content": "TCP 三次握手过程", "turn_id": "t1",
                "mode": "keyword", "answer": False,
            })
        with db.db() as conn:
            old_id = conn.execute(
                "SELECT id FROM qa_sessions WHERE summary_id = ?", (self.summary_id,)
            ).fetchone()["id"]
        res = self.client.post(
            f"/summaries/{self.summary_id}/ask/clear", follow_redirects=False)
        self.assertEqual(res.status_code, 303)
        self.assertEqual(res.headers["location"],
                         f"/summaries/{self.summary_id}#summary-qa")
        self.assertIsNone(self.session())
        with db.db() as conn:
            count = conn.execute(
                "SELECT COUNT(*) AS c FROM qa_chat_messages WHERE session_id = ?",
                (old_id,),
            ).fetchone()["c"]
        self.assertEqual(count, 0)
        page = self.client.get(f"/summaries/{self.summary_id}").text
        self.assertNotIn("ragLocked", page)
        mode_attr = page.split('id="qa-mode-btn"', 1)[1].split(">", 1)[0]
        self.assertNotIn("disabled", mode_attr)
        self.assertNotIn('id="qa-chat-retrieval"', page)
        self.assertNotIn('id="qa-chat-qa"', page)
        self.assertIn('var ragMode = "full";', page)
        self.assertNotIn('class="chat-recall"', page)

    def test_clear_ajax_returns_json_without_redirect(self):
        """无感删除：Accept: application/json 时返回 JSON 不跳转，会话及消息物理删除。"""
        with patch("app.main.stream_turn", side_effect=AssertionError("不应调用模型")):
            self.post({
                "content": "TCP 三次握手过程", "turn_id": "t-ajax",
                "mode": "keyword", "answer": False, "top_k": 3,
            })
        with db.db() as conn:
            old_id = conn.execute(
                "SELECT id FROM qa_sessions WHERE summary_id = ?", (self.summary_id,)
            ).fetchone()["id"]
        res = self.client.post(
            f"/summaries/{self.summary_id}/ask/clear",
            headers={"Accept": "application/json"}, follow_redirects=False)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"ok": True})
        self.assertIsNone(self.session())
        with db.db() as conn:
            count = conn.execute(
                "SELECT COUNT(*) AS c FROM qa_chat_messages WHERE session_id = ?",
                (old_id,),
            ).fetchone()["c"]
        self.assertEqual(count, 0)
        # 页面结构：删除会话是普通按钮（无表单跳转），走 fetch 并在前端复位
        page = self.client.get(f"/summaries/{self.summary_id}").text
        self.assertNotIn(f'action="/summaries/{self.summary_id}/ask/clear"', page)
        delete_tag = page.split('id="qa-delete"', 1)[0].rsplit("<", 1)[-1]
        self.assertIn("button", delete_tag)
        self.assertIn("Accept", page)
        self.assertIn("resetChatView", page)
        self.assertIn("chatPanel = nbChatPanel(", page)
        self.assertIn("/ask/sessions/current/delete", page)
        self.assertIn(f'var SESSIONS_URL = "/summaries/{self.summary_id}/ask/sessions"', page)
        self.assertIn("SESSIONS_URL + '/new'", page)
        # 不存在的总结：JSON 模式返回 404，不重定向
        res404 = self.client.post(
            "/summaries/999999/ask/clear",
            headers={"Accept": "application/json"}, follow_redirects=False)
        self.assertEqual(res404.status_code, 404)
        self.assertFalse(res404.json()["ok"])

    def test_stop_during_retrieval_still_stores_recall(self):
        """检索期间点了停止：结果出来照样落库，刷新后不会只剩一条没有回答的提问。"""
        from app.ai import chat_turn

        result = {
            "mode": "keyword", "mode_label": "BM25 关键词", "index": 0,
            "title": "TCP 三次握手是什么？", "section": "传输层",
            "content": "TCP 三次握手用于建立连接。", "score": 3.3,
            "bm25": 3.3, "vector": None, "units_total": 3,
        }

        def fake_retrieve_top(*args, **kwargs):
            chat_turn.cancel("t-stop-rag")
            return [result]

        with patch("app.main.summary_rag.retrieve_top", fake_retrieve_top), \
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
        self.assertEqual(rows[1]["content"], "")
        stored = json.loads(rows[1]["recall"])
        self.assertEqual(stored["title"], "TCP 三次握手是什么？")
        self.assertIn("TCP 三次握手", stored["items"][0]["content"])

    def test_first_turn_failure_resets_mode(self):
        with patch("app.summary_rag.retrieve_top",
                   side_effect=summary_rag.RagError("本地 bge-m3 模型未就绪")):
            res = self.post({
                "content": "TCP 三次握手过程", "turn_id": "t-err",
                "mode": "hybrid", "top_k": 3,
            })
        events = parse_sse(res.text)
        self.assertEqual([k for k, _ in events], ["status", "error"])
        self.assertIn("bge-m3", events[1][1]["error"])
        session = self.session()
        self.assertEqual(session["retrieval_mode"], "")
        self.assertEqual(session["top_k"], summary_rag.DEFAULT_TOP_K)
        with db.db() as conn:
            count = conn.execute(
                "SELECT COUNT(*) AS c FROM qa_chat_messages WHERE session_id = ?",
                (session["id"],),
            ).fetchone()["c"]
        self.assertEqual(count, 0)

    def test_retrieval_mode_defaults_to_hybrid_top5(self):
        """检索模式不选策略时默认混合召回、TOP5；只列题目入口，不调模型。"""
        def fake_embed(texts):
            return np.asarray([[0.0, 1.0, 0.0] for _ in texts], dtype=np.float32)

        with patch("app.summary_rag.embed_texts", fake_embed), \
                patch("app.main.stream_turn", side_effect=AssertionError("不应调用模型")), \
                patch("app.main.resolve_configs",
                      side_effect=AssertionError("检索模式不应解析模型配置")):
            res = self.post({
                "content": "TCP 三次握手过程", "turn_id": "t-default",
                "chat_mode": "retrieval",
            })
        events = parse_sse(res.text)
        self.assertEqual([k for k, _ in events], ["status", "recall", "done"])
        recall = events[1][1]
        self.assertEqual(recall["mode"], "hybrid")
        self.assertEqual(recall["mode_label"], "混合召回")
        self.assertEqual(recall["top_k"], 5)
        # 知识总结只有 3 道题，TOP5 返回实际存在的 3 道
        self.assertEqual(len(recall["items"]), 3)
        self.assertEqual(events[-1][1]["reply"], "")
        session = self.session()
        self.assertEqual(session["retrieval_mode"], "hybrid")
        self.assertEqual(session["answer_enabled"], 0)
        self.assertEqual(session["top_k"], 5)

    def test_top_k_returns_multiple_entries_and_opens_question_answer(self):
        """TOP-K 按相关度返回多道题；每道题是默认折叠的入口，点开有题目 + 对应回答。"""
        with patch("app.main.stream_turn", side_effect=AssertionError("不应调用模型")):
            res = self.post({
                "content": "TCP 三次握手过程", "turn_id": "t-top3",
                "chat_mode": "retrieval", "mode": "keyword", "top_k": 3,
            })
        events = parse_sse(res.text)
        self.assertEqual([k for k, _ in events], ["status", "recall", "done"])
        recall = events[1][1]
        self.assertEqual(recall["top_k"], 3)
        self.assertEqual([it["rank"] for it in recall["items"]], [1, 2, 3])
        self.assertEqual(len(recall["items"]), 3)
        self.assertEqual(recall["items"][0]["title"], "TCP 三次握手是什么？")
        self.assertIn("SYN-ACK", recall["items"][0]["content"])
        self.assertIn("UDP 无连接", recall["items"][1]["content"])
        self.assertIn("HTTP 明文传输", recall["items"][2]["content"])
        # BM25 分数从高到低
        scores = [it["bm25"] for it in recall["items"]]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertEqual(events[-1][1]["reply"], "")
        self.assertEqual(self.session()["top_k"], 3)

        page = self.client.get(f"/summaries/{self.summary_id}").text
        # 一个大框统一包住本次召回的全部题目
        self.assertEqual(page.count('class="chat-recall-box"'), 1)
        self.assertEqual(page.count('class="recall-item"'), 3)
        self.assertEqual(page.count('class="recall-tpl"'), 3)
        self.assertIn("本次召回结果", page)
        self.assertIn("BM25 关键词 · 共 3 道题目", page)
        # 题目不再原地展开，点击入口由页面弹窗展示题目 + 对应回答
        self.assertNotIn('<details class="chat-recall"', page)
        self.assertNotIn('class="chat-msg assistant md-bubble"', page)
        # 弹窗骨架存在；每道题的题目 + 回答在 template 里
        self.assertIn('id="recall-modal"', page)
        self.assertIn('<template class="recall-tpl">', page)
        self.assertIn('<div class="recall-q">TCP 三次握手是什么？</div>', page)
        self.assertIn("SYN-ACK", page)
        self.assertIn('<div class="recall-q">UDP 和 TCP 的区别？</div>', page)

        # 耗时落库（毫秒），刷新后在大框顶部展示
        with db.db() as conn:
            row = conn.execute(
                "SELECT id, elapsed_ms FROM qa_chat_messages WHERE role = 'assistant' "
                "ORDER BY id DESC LIMIT 1"
            ).fetchone()
        self.assertGreaterEqual(row["elapsed_ms"], 0)
        with db.db() as conn:
            conn.execute("UPDATE qa_chat_messages SET elapsed_ms = 1234 WHERE id = ?",
                         (row["id"],))
        page = self.client.get(f"/summaries/{self.summary_id}").text
        self.assertIn("召回耗时", page)
        self.assertIn("1.23s", page)

    def test_qa_mode_top_k_puts_all_recalled_questions_in_context(self):
        captured = {}

        def fake(messages, cfgs, attempts=2, temperature=0.2, thinking=False,
                 capability="resume_quiz"):
            captured["messages"] = messages
            captured["thinking"] = thinking
            yield ("say", "综合回答")
            return {"say": "综合回答", "question": "", "done": False, "drifted": False,
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                    "reasoning": ""}

        with patch("app.main.stream_turn", fake), \
                patch("app.main.resolve_configs", return_value=[("http://fake", "k", "m")]):
            res = self.post({
                "content": "TCP 三次握手过程", "turn_id": "t-qa-top3",
                "chat_mode": "qa", "mode": "keyword", "top_k": 3, "thinking": True,
            })
        events = parse_sse(res.text)
        self.assertEqual([k for k, _ in events], ["status", "recall", "delta", "done"])
        recall = events[1][1]
        self.assertEqual(len(recall["items"]), 3)
        system = captured["messages"][0]["content"]
        self.assertIn("检索模式说明", system)
        self.assertIn("TCP 三次握手是什么？", system)
        self.assertIn("UDP 和 TCP 的区别？", system)
        self.assertIn("HTTP 和 HTTPS 的区别？", system)
        self.assertTrue(captured["thinking"])
        # 问答模式：模型回答正常展开，题目入口仍然保留
        self.assertEqual(events[-1][1]["reply"], "综合回答")
        session = self.session()
        self.assertEqual(session["answer_enabled"], 1)
        self.assertEqual(session["top_k"], 3)

    def test_page_defaults_and_controls_markup(self):
        """AI 问答弹窗只做问答：默认全文召回 + TOP5，不再有检索模式切换，深度思考常显。"""
        page = self.client.get(f"/summaries/{self.summary_id}").text
        self.assertIn('var ragMode = "full";', page)
        self.assertIn('var DEFAULT_MODE = "full";', page)
        self.assertIn('var DEFAULT_TOP_K = 5;', page)
        self.assertIn('var topK = 5;', page)
        self.assertNotIn("ragLocked", page)
        # 检索题目已拆成独立的「知识检索」模块：弹窗里不再有检索/问答模式切换
        self.assertNotIn('id="qa-chat-retrieval"', page)
        self.assertNotIn('id="qa-chat-qa"', page)
        self.assertNotIn("qa-mode-switch", page)
        self.assertNotIn("chatMode", page)
        self.assertIn('id="qa-topk-btn"', page)
        self.assertIn("TOP5", page)
        # 默认全文召回不需要检索数量：数量选择器隐藏（只有向量 / 关键词 / 混合召回才显示）
        topk_attr = page.split('id="qa-topk-picker"', 1)[1].split(">", 1)[0]
        self.assertIn("hidden", topk_attr)
        self.assertIn("topkPicker.hidden = ragMode === 'none' || ragMode === 'full';", page)
        self.assertIn("var needsTopK = ragMode !== 'full' && ragMode !== 'none';", page)
        # 深度思考按钮常显（不再按模式隐藏）
        think_attr = page.split('id="qa-think"', 1)[1].split(">", 1)[0]
        self.assertNotIn("hidden", think_attr)
        # 策略菜单包含全部五种（问答策略：全文召回 / 向量 / 关键词 / 混合 / 不召回）
        self.assertIn('data-mode="full"', page)
        self.assertIn('data-mode="vector"', page)
        self.assertIn('data-mode="keyword"', page)
        self.assertIn('data-mode="hybrid"', page)
        self.assertIn('data-mode="none"', page)
        # 弹窗里的大段说明文字已移除：不渲染副标题与脚注，只保留标题和对话区
        self.assertNotIn("qa-sub", page)
        self.assertNotIn("qa-foot", page)
        self.assertNotIn("对话模式（检索 / 问答）首轮选定后固定", page)
        # 旧的「回答 开/关」开关已移除
        self.assertNotIn('id="qa-answer-btn"', page)

    def test_normalize_top_k_defaults_to_five(self):
        self.assertEqual(summary_rag.DEFAULT_TOP_K, 5)
        self.assertEqual(summary_rag.normalize_top_k(None), 5)
        self.assertEqual(summary_rag.normalize_top_k("bad"), 5)
        self.assertEqual(summary_rag.normalize_top_k(3), 3)
        self.assertEqual(summary_rag.normalize_top_k(99), summary_rag.MAX_TOP_K)


if __name__ == "__main__":
    unittest.main()
