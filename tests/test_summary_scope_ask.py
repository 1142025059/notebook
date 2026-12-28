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
from tests.test_summary_ask import fake_turn, parse_sse

NET_A = """# 网络笔记 A

## 传输层

### TCP 三次握手是什么？

TCP 三次握手用于建立连接：客户端发送 SYN，服务端回复 SYN-ACK，客户端再发 ACK。

### UDP 和 TCP 的区别？

UDP 无连接、不可靠；TCP 面向连接、可靠传输。
"""

NET_B = """# 网络笔记 B

## 应用层

### HTTP 和 HTTPS 的区别？

HTTP 明文传输，HTTPS 在 HTTP 与 TCP 之间加入 TLS 加密。
"""

DB_A = """# 数据库笔记

## 数据库

### MySQL 索引下推是什么？

索引下推把 WHERE 条件下推到存储引擎层过滤，减少回表次数。

### Redis 缓存穿透怎么解决？

用布隆过滤器或缓存空值，防止不存在的 key 反复打到数据库。

### MySQL 回表是什么？

二级索引查到的行需要再回主键索引取整行数据，这就是回表。
"""


class SummaryScopeAskTest(unittest.TestCase):
    """知识总结的类别级 / 全局问 AI：行为与单篇一致，仅检索范围不同。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = patch.object(db, "DB_PATH", Path(self.tmp.name) / "test.db")
        self.patch.start()
        db.init_db()
        self.client = TestClient(app)
        self.client.__enter__()
        with db.db() as conn:
            ts = db.now()
            self.net_id = conn.execute(
                "INSERT INTO modules (name, sort_order, created_at) VALUES ('网络', 0, ?)",
                (ts,),
            ).lastrowid
            self.db_id = conn.execute(
                "INSERT INTO modules (name, sort_order, created_at) VALUES ('数据库', 1, ?)",
                (ts,),
            ).lastrowid
            self.net_a = create_summary(conn, self.net_id, "网络笔记 A", NET_A)
            self.net_b = create_summary(conn, self.net_id, "网络笔记 B", NET_B)
            self.db_a = create_summary(conn, self.db_id, "数据库笔记", DB_A)

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.patch.stop()
        self.tmp.cleanup()

    def post(self, url: str, payload: dict):
        return self.client.post(url, json=payload)

    def session(self, scope_type=None, category_id=None):
        with db.db() as conn:
            if scope_type == "category":
                return conn.execute(
                    "SELECT * FROM qa_sessions WHERE scope_type = 'category' "
                    "AND scope_category_id = ?", (category_id,),
                ).fetchone()
            if scope_type == "global":
                return conn.execute(
                    "SELECT * FROM qa_sessions WHERE scope_type = 'global'"
                ).fetchone()
            return conn.execute(
                "SELECT * FROM qa_sessions WHERE summary_id = ?", (category_id,)
            ).fetchone()

    # ---------- 页面入口 ----------

    def test_category_page_has_ask_module_and_category_scope(self):
        page = self.client.get(f"/summaries/categories/{self.net_id}").text
        self.assertIn('id="summary-qa"', page)
        self.assertIn('id="qa-jump"', page)
        self.assertIn("AI 问答", page)
        self.assertIn(f'sendUrl: "/summaries/categories/{self.net_id}/ask/send"', page)
        self.assertIn(f'var SESSIONS_URL = "/summaries/categories/{self.net_id}/ask/sessions"', page)
        self.assertIn(
            f'var DELETE_URL = "/summaries/categories/{self.net_id}/ask/sessions/current/delete"',
            page)
        self.assertIn("新建会话", page)
        self.assertIn("历史会话", page)
        self.assertIn("删除会话", page)
        self.assertNotIn("清空记录", page)
        self.assertIn("这个分类下有哪些高频考点？", page)
        # 弹窗里不再放大段说明文字
        self.assertNotIn("分类下的全部 2 篇总结为上下文", page)
        self.assertNotIn("qa-foot", page)

    def test_home_page_has_ask_module_and_global_scope(self):
        page = self.client.get("/summaries").text
        self.assertIn('id="summary-qa"', page)
        self.assertIn('id="qa-jump"', page)
        self.assertIn("AI 问答", page)
        self.assertIn('sendUrl: "/summaries/ask/send"', page)
        self.assertIn('var SESSIONS_URL = "/summaries/ask/sessions"', page)
        self.assertIn('var DELETE_URL = "/summaries/ask/sessions/current/delete"', page)
        self.assertIn("新建会话", page)
        self.assertIn("历史会话", page)
        self.assertIn("删除会话", page)
        self.assertNotIn("清空记录", page)
        self.assertIn("全部知识总结提问", page)
        self.assertNotIn("全部 3 篇知识总结为上下文", page)

    def test_empty_scope_disables_ask_button(self):
        with db.db() as conn:
            empty_id = conn.execute(
                "INSERT INTO modules (name, sort_order, created_at) VALUES ('空分类', 2, ?)",
                (db.now(),),
            ).lastrowid
        page = self.client.get(f"/summaries/categories/{empty_id}").text
        button = page.split('id="qa-jump"', 1)[1].split(">", 1)[0]
        self.assertIn("disabled", button)
        # 直接调接口也不会建非法会话，返回明确提示
        res = self.post(f"/summaries/categories/{empty_id}/ask/send",
                        {"content": "有什么内容", "turn_id": "t-empty",
                         "mode": "keyword", "answer": False})
        self.assertEqual(res.json(), {"ok": False, "error": "这个分类下还没有知识总结"})
        self.assertIsNone(self.session("category", empty_id))

    # ---------- 类别级：检索模式 / 问答模式 ----------

    def test_category_keyword_no_answer_recalls_only_category_and_marks_source(self):
        with patch("app.main.stream_turn", side_effect=AssertionError("不应调用模型")), \
                patch("app.main.resolve_configs",
                      side_effect=AssertionError("关闭回答不应解析模型配置")):
            res = self.post(
                f"/summaries/categories/{self.net_id}/ask/send",
                {"content": "Redis 缓存穿透", "turn_id": "t-cat-1",
                 "chat_mode": "retrieval", "mode": "keyword", "top_k": 3},
            )
        events = parse_sse(res.text)
        self.assertEqual([k for k, _ in events], ["status", "recall", "done"])
        recall = events[1][1]
        self.assertEqual(recall["mode"], "keyword")
        self.assertEqual(recall["top_k"], 3)
        self.assertEqual(len(recall["items"]), 3)
        # 全部结果都属于「网络」分类的两篇总结，不会跨到「数据库」
        ids = {item["summary_id"] for item in recall["items"]}
        self.assertEqual(ids, {self.net_a, self.net_b})
        self.assertEqual({item["summary_title"] for item in recall["items"]},
                         {"网络笔记 A", "网络笔记 B"})
        self.assertEqual({item["category_name"] for item in recall["items"]}, {"网络"})
        self.assertEqual(recall["units_total"], 3)
        # 单元测试内容：数据库笔记里的 Redis 题不应出现
        self.assertNotIn("布隆过滤器", res.text)

        sess = self.session("category", self.net_id)
        self.assertIsNotNone(sess)
        self.assertEqual(sess["name"], "网络 · AI 问答")
        self.assertEqual(sess["retrieval_mode"], "keyword")
        self.assertEqual(sess["answer_enabled"], 0)
        with db.db() as conn:
            rows = conn.execute(
                "SELECT role, content, recall FROM qa_chat_messages "
                "WHERE session_id = ? ORDER BY id", (sess["id"],),
            ).fetchall()
        self.assertEqual([r["role"] for r in rows], ["user", "assistant"])
        stored = json.loads(rows[1]["recall"])
        self.assertTrue(all(it.get("summary_id") for it in stored["items"]))

        page = self.client.get(f"/summaries/categories/{self.net_id}").text
        self.assertIn('class="chat-recall-box"', page)
        self.assertIn("知识库：网络", page)
        self.assertIn("文章：《网络笔记 A》", page)
        self.assertIn("文章：《网络笔记 B》", page)
        self.assertIn(f'href="/summaries/{self.net_a}"', page)
        self.assertIn('var ragMode = "keyword";', page)
        # 检索题目已拆成独立的「知识检索」模块：弹窗里不再有检索模式切换
        self.assertNotIn('id="qa-chat-retrieval"', page)
        self.assertNotIn('id="qa-chat-qa"', page)
        # 类别会话不会混进知识问答列表
        self.assertNotIn(f"/qa/{sess['id']}", self.client.get("/qa").text)

    def test_category_qa_rag_uses_category_scope_prompt(self):
        turn = fake_turn("类别综合回答")
        with patch("app.main.stream_turn", turn), \
                patch("app.main.resolve_configs", return_value=[("http://fake", "k", "m")]):
            res = self.post(
                f"/summaries/categories/{self.net_id}/ask/send",
                {"content": "TCP 三次握手", "turn_id": "t-cat-qa",
                 "chat_mode": "qa", "mode": "keyword", "top_k": 2},
            )
        events = parse_sse(res.text)
        self.assertEqual([k for k, _ in events], ["status", "recall", "delta", "done"])
        system = turn.messages[0]["content"]
        self.assertIn("检索范围：分类「网络」", system)
        self.assertIn("《网络笔记 A》", system)
        self.assertIn("TCP 三次握手是什么？", system)
        self.assertNotIn("MySQL 索引下推", system)
        self.assertEqual(events[-1][1]["reply"], "类别综合回答")

    def test_category_full_mode_contains_all_category_summaries(self):
        turn = fake_turn("全文回答")
        with patch("app.main.stream_turn", turn), \
                patch("app.main.resolve_configs", return_value=[("http://fake", "k", "m")]):
            res = self.post(
                f"/summaries/categories/{self.net_id}/ask/send",
                {"content": "总结一下网络", "turn_id": "t-cat-full",
                 "chat_mode": "qa", "mode": "full"},
            )
        self.assertEqual([k for k, _ in parse_sse(res.text)], ["delta", "done"])
        system = turn.messages[0]["content"]
        self.assertIn("范围说明", system)
        self.assertIn("《网络笔记 A》", system)
        self.assertIn("《网络笔记 B》", system)
        self.assertNotIn("《数据库笔记》", system)

    # ---------- 全局：检索模式 / 问答模式 / 清空 ----------

    def test_global_keyword_recalls_across_categories(self):
        with patch("app.main.stream_turn", side_effect=AssertionError("不应调用模型")):
            res = self.post(
                "/summaries/ask/send",
                {"content": "Redis 缓存穿透怎么解决", "turn_id": "t-global",
                 "chat_mode": "retrieval", "mode": "keyword", "top_k": 1},
            )
        events = parse_sse(res.text)
        self.assertEqual([k for k, _ in events], ["status", "recall", "done"])
        recall = events[1][1]
        self.assertEqual(recall["title"], "Redis 缓存穿透怎么解决？")
        self.assertEqual(recall["items"][0]["summary_id"], self.db_a)
        self.assertEqual(recall["items"][0]["summary_title"], "数据库笔记")
        self.assertEqual(recall["items"][0]["category_name"], "数据库")
        self.assertEqual(recall["units_total"], 6)

        sess = self.session("global")
        self.assertIsNotNone(sess)
        self.assertEqual(sess["name"], "全部知识总结 · AI 问答")
        page = self.client.get("/summaries").text
        self.assertIn("知识库：数据库", page)
        self.assertIn("文章：《数据库笔记》", page)
        self.assertIn(f'href="/summaries/{self.db_a}"', page)
        # 全局会话不会混进知识问答列表
        self.assertNotIn(f"/qa/{sess['id']}", self.client.get("/qa").text)

    def test_summary_scope_recall_also_marks_source(self):
        with patch("app.main.stream_turn", side_effect=AssertionError("不应调用模型")):
            res = self.post(
                f"/summaries/{self.net_a}/ask/send",
                {"content": "TCP 三次握手", "turn_id": "t-single-src",
                 "chat_mode": "retrieval", "mode": "keyword", "top_k": 1},
            )
        recall = parse_sse(res.text)[1][1]
        item = recall["items"][0]
        self.assertEqual(item["summary_id"], self.net_a)
        self.assertEqual(item["summary_title"], "网络笔记 A")
        self.assertEqual(item["category_name"], "网络")
        page = self.client.get(f"/summaries/{self.net_a}").text
        self.assertIn("知识库：网络", page)
        self.assertIn("文章：《网络笔记 A》", page)
        self.assertIn(f'href="/summaries/{self.net_a}"', page)

    def test_category_and_global_sessions_are_independent(self):
        with patch("app.main.stream_turn", side_effect=AssertionError("不应调用模型")):
            self.post(f"/summaries/categories/{self.net_id}/ask/send",
                      {"content": "TCP", "turn_id": "t-a", "mode": "keyword", "answer": False})
            self.post("/summaries/ask/send",
                      {"content": "Redis", "turn_id": "t-b", "mode": "keyword", "answer": False})
        net_sess = self.session("category", self.net_id)
        global_sess = self.session("global")
        self.assertNotEqual(net_sess["id"], global_sess["id"])
        self.assertIsNone(self.session("category", self.db_id))
        self.assertIsNone(self.session("summary", self.net_a))
        # 各自消息条数互不影响
        with db.db() as conn:
            for sess in (net_sess, global_sess):
                count = conn.execute(
                    "SELECT COUNT(*) AS c FROM qa_chat_messages WHERE session_id = ?",
                    (sess["id"],),
                ).fetchone()["c"]
                self.assertEqual(count, 2)

    def test_category_clear_deletes_only_category_current_session(self):
        with patch("app.main.stream_turn", side_effect=AssertionError("不应调用模型")):
            self.post(f"/summaries/categories/{self.net_id}/ask/send",
                      {"content": "TCP", "turn_id": "t-c", "mode": "keyword",
                       "answer": False, "top_k": 3})
            self.post("/summaries/ask/send",
                      {"content": "Redis", "turn_id": "t-g", "mode": "keyword",
                       "answer": False})
        cat = self.session("category", self.net_id)
        cat_id = cat["id"]
        res = self.client.post(
            f"/summaries/categories/{self.net_id}/ask/clear",
            headers={"Accept": "application/json"}, follow_redirects=False)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"ok": True})
        # 当前会话整行物理删除，消息级联删除
        self.assertIsNone(self.session("category", self.net_id))
        with db.db() as conn:
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM qa_sessions WHERE id = ?", (cat_id,)
            ).fetchone())
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS c FROM qa_chat_messages WHERE session_id = ?",
                (cat_id,),
            ).fetchone()["c"], 0)
        # 全局会话不受影响
        g = self.session("global")
        with db.db() as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS c FROM qa_chat_messages WHERE session_id = ?",
                (g["id"],),
            ).fetchone()["c"], 2)

    def test_global_clear_handles_no_session_and_missing_category_404(self):
        res = self.client.post("/summaries/ask/clear", follow_redirects=False)
        self.assertEqual(res.status_code, 303)
        self.assertEqual(res.headers["location"], "/summaries#summary-qa")
        res = self.client.post(
            "/summaries/categories/999999/ask/clear",
            headers={"Accept": "application/json"}, follow_redirects=False)
        self.assertEqual(res.status_code, 404)
        self.assertFalse(res.json()["ok"])

    def test_deleted_category_removes_its_ask_session(self):
        with patch("app.main.stream_turn", side_effect=AssertionError("不应调用模型")):
            self.post(f"/summaries/categories/{self.net_id}/ask/send",
                      {"content": "TCP", "turn_id": "t-del", "mode": "keyword", "answer": False})
        with db.db() as conn:
            conn.execute("DELETE FROM knowledge_summaries WHERE module_id = ?", (self.net_id,))
            conn.execute("DELETE FROM modules WHERE id = ?", (self.net_id,))
        self.assertIsNone(self.session("category", self.net_id))
        with db.db() as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS c FROM qa_chat_messages WHERE session_id NOT IN "
                "(SELECT id FROM qa_sessions)"
            ).fetchone()["c"], 0)

    # ---------- 多会话：删除当前会话 / 新建会话 / 历史会话 ----------

    def _send_retrieval(self, url, question, turn_id):
        with patch("app.main.stream_turn", side_effect=AssertionError("不应调用模型")):
            res = self.post(url, {"content": question, "turn_id": turn_id,
                                  "chat_mode": "retrieval", "mode": "keyword", "top_k": 1})
        self.assertEqual([k for k, _ in parse_sse(res.text)], ["status", "recall", "done"])

    def test_new_session_keeps_old_session_and_creates_blank_view(self):
        self._send_retrieval("/summaries/ask/send", "Redis 缓存穿透", "t-new-1")
        with db.db() as conn:
            old = conn.execute(
                "SELECT * FROM qa_sessions WHERE scope_type = 'global'"
            ).fetchone()
        res = self.client.post(
            "/summaries/ask/sessions/new",
            headers={"Accept": "application/json"}, follow_redirects=False)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"ok": True})
        # 新建不删除旧会话与旧消息，当前指针置空
        with db.db() as conn:
            still = conn.execute(
                "SELECT * FROM qa_sessions WHERE id = ?", (old["id"],)
            ).fetchone()
            self.assertIsNotNone(still)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS c FROM qa_chat_messages WHERE session_id = ?",
                (old["id"],),
            ).fetchone()["c"], 2)
            state = conn.execute(
                "SELECT * FROM qa_summary_ask_state WHERE scope_type = 'global' AND scope_id = 0"
            ).fetchone()
            self.assertIsNone(state["current_session_id"])
        # 用户看到的是全新空白会话
        page = self.client.get("/summaries").text
        self.assertNotIn('class="chat-recall-box"', page)
        self.assertEqual(page.count('id="qa-empty"'), 1)
        # 首次提问才落一条新会话，旧会话仍然保留
        self._send_retrieval("/summaries/ask/send", "MySQL 索引下推", "t-new-2")
        with db.db() as conn:
            rows = conn.execute(
                "SELECT id FROM qa_sessions WHERE scope_type = 'global' ORDER BY id"
            ).fetchall()
            ids = [r["id"] for r in rows]
            self.assertEqual(len(ids), 2)
            self.assertEqual(ids[0], old["id"])
            state = conn.execute(
                "SELECT * FROM qa_summary_ask_state WHERE scope_type = 'global' AND scope_id = 0"
            ).fetchone()
            self.assertEqual(state["current_session_id"], ids[1])
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS c FROM qa_chat_messages WHERE session_id = ?",
                (old["id"],),
            ).fetchone()["c"], 2)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS c FROM qa_chat_messages WHERE session_id = ?",
                (ids[1],),
            ).fetchone()["c"], 2)

    def test_history_list_order_select_and_delete(self):
        cat_url = f"/summaries/categories/{self.net_id}/ask/send"
        self._send_retrieval(cat_url, "TCP 三次握手", "t-hist-1")
        self.client.post(
            f"/summaries/categories/{self.net_id}/ask/sessions/new",
            headers={"Accept": "application/json"})
        self._send_retrieval(cat_url, "HTTP 和 HTTPS", "t-hist-2")
        with db.db() as conn:
            rows = conn.execute(
                "SELECT id FROM qa_sessions WHERE scope_type = 'category' "
                "AND scope_category_id = ? ORDER BY id", (self.net_id,)
            ).fetchall()
            first_id, second_id = rows[0]["id"], rows[1]["id"]
            # 固定两条会话的最后会话时间，便于验证排序与继续对话后的提前
            conn.execute(
                "UPDATE qa_sessions SET updated_at = '2020-01-01 00:00:00' WHERE id = ?",
                (first_id,))
            conn.execute(
                "UPDATE qa_sessions SET updated_at = '2020-01-02 00:00:00' WHERE id = ?",
                (second_id,))
        data = self.client.get(f"/summaries/categories/{self.net_id}/ask/sessions").json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["page_size"], 10)
        self.assertEqual(data["total"], 2)
        # 最新会话排在最上面（从新到旧）
        self.assertEqual([s["id"] for s in data["sessions"]], [second_id, first_id])
        self.assertEqual([s["title"] for s in data["sessions"]],
                         ["HTTP 和 HTTPS", "TCP 三次握手"])
        self.assertEqual([s["is_current"] for s in data["sessions"]], [True, False])
        self.assertTrue(all(s["message_count"] == 2 for s in data["sessions"]))
        # 查看历史会话：切换当前会话到第一场，页面渲染第一场的记录；切换本身不改最后会话时间
        res = self.client.post(
            f"/summaries/categories/{self.net_id}/ask/sessions/{first_id}/select",
            headers={"Accept": "application/json"})
        self.assertEqual(res.json(), {"ok": True})
        page = self.client.get(f"/summaries/categories/{self.net_id}").text
        self.assertIn("TCP 三次握手是什么？", page)
        self.assertNotIn("HTTP 和 HTTPS 的区别？", page)
        data = self.client.get(
            f"/summaries/categories/{self.net_id}/ask/sessions").json()
        self.assertEqual([s["is_current"] for s in data["sessions"]], [False, True])
        self.assertEqual([s["id"] for s in data["sessions"]], [second_id, first_id])
        # 继续对话会刷新最后会话时间，让这场会话排到最上面
        self._send_retrieval(cat_url, "TCP 三次挥手", "t-hist-3")
        data = self.client.get(
            f"/summaries/categories/{self.net_id}/ask/sessions").json()
        self.assertEqual([s["id"] for s in data["sessions"]], [first_id, second_id])
        self.assertEqual([s["is_current"] for s in data["sessions"]], [True, False])
        self.assertGreater(data["sessions"][0]["updated_at"], "2020-01-02 00:00:00")
        # 删除非当前的历史会话：只删第二场，不影响当前会话
        res = self.client.post(
            f"/summaries/categories/{self.net_id}/ask/sessions/{second_id}/delete",
            headers={"Accept": "application/json"})
        self.assertEqual(res.json(), {"ok": True, "deleted_current": False})
        with db.db() as conn:
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM qa_sessions WHERE id = ?", (second_id,)
            ).fetchone())
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS c FROM qa_chat_messages WHERE session_id = ?",
                (second_id,),
            ).fetchone()["c"], 0)
            self.assertIsNotNone(conn.execute(
                "SELECT 1 FROM qa_sessions WHERE id = ?", (first_id,)
            ).fetchone())
        # 删除当前会话：物理删除并回到空白会话
        res = self.client.post(
            f"/summaries/categories/{self.net_id}/ask/sessions/current/delete",
            headers={"Accept": "application/json"})
        self.assertEqual(res.json(), {"ok": True})
        with db.db() as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS c FROM qa_sessions WHERE scope_type = 'category' "
                "AND scope_category_id = ?", (self.net_id,)
            ).fetchone()["c"], 0)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS c FROM qa_chat_messages WHERE session_id = ?",
                (first_id,),
            ).fetchone()["c"], 0)
        self.assertEqual(
            self.client.get(f"/summaries/categories/{self.net_id}/ask/sessions").json()["total"], 0)


    def test_history_pagination_ten_and_newest_first(self):
        with db.db() as conn:
            ts = db.now()
            ids = []
            for i in range(1, 13):
                sid = conn.execute(
                    "INSERT INTO qa_sessions (scope_type, name, created_at, updated_at) "
                    "VALUES ('global', ?, ?, ?)",
                    ("全部知识总结 · AI 问答", "2026-12-01 10:00:00",
                     f"2026-12-01 10:00:{i:02d}"),
                ).lastrowid
                conn.execute(
                    "INSERT INTO qa_chat_messages (session_id, role, content, created_at) "
                    "VALUES (?, 'user', ?, ?)",
                    (sid, f"第 {i} 个问题", ts),
                )
                ids.append(sid)
            conn.execute(
                "INSERT INTO qa_summary_ask_state "
                "(scope_type, scope_id, current_session_id, updated_at) "
                "VALUES ('global', 0, ?, ?)", (ids[-1], ts))
        data = self.client.get("/summaries/ask/sessions?page=1").json()
        self.assertEqual(data["total"], 12)
        self.assertEqual(data["pages"], 2)
        self.assertEqual(data["page"], 1)
        self.assertEqual(len(data["sessions"]), 10)
        self.assertEqual([s["title"] for s in data["sessions"]],
                         [f"第 {i} 个问题" for i in range(12, 2, -1)])
        self.assertEqual([s["is_current"] for s in data["sessions"]],
                         [True] + [False] * 9)
        data2 = self.client.get("/summaries/ask/sessions?page=2").json()
        self.assertEqual(data2["page"], 2)
        self.assertEqual([s["title"] for s in data2["sessions"]],
                         ["第 2 个问题", "第 1 个问题"])
        self.assertEqual([s["is_current"] for s in data2["sessions"]], [False, False])
        # 越界页码夹到有效范围
        self.assertEqual(self.client.get("/summaries/ask/sessions?page=99").json()["page"], 2)
        self.assertEqual(self.client.get("/summaries/ask/sessions?page=0").json()["page"], 1)

    def test_history_session_ops_reject_other_scopes(self):
        self._send_retrieval(
            f"/summaries/categories/{self.net_id}/ask/send", "TCP 三次握手", "t-scope-1")
        with db.db() as conn:
            sid = conn.execute(
                "SELECT id FROM qa_sessions WHERE scope_type = 'category' "
                "AND scope_category_id = ?", (self.net_id,)
            ).fetchone()["id"]
        # 另一个分类 / 全局范围不能选中或删除它
        for base in (f"/summaries/categories/{self.db_id}/ask/sessions",
                     "/summaries/ask/sessions"):
            res = self.client.post(
                f"{base}/{sid}/select", headers={"Accept": "application/json"})
            self.assertEqual(res.status_code, 404)
            res = self.client.post(
                f"{base}/{sid}/delete", headers={"Accept": "application/json"})
            self.assertEqual(res.status_code, 404)
        with db.db() as conn:
            self.assertIsNotNone(conn.execute(
                "SELECT 1 FROM qa_sessions WHERE id = ?", (sid,)
            ).fetchone())

    def test_delete_confirmations_and_new_session_has_no_confirm(self):
        page = self.client.get("/summaries").text
        self.assertIn("window.confirm(DELETE_CONFIRM)", page)
        self.assertIn("window.confirm(HISTORY_DELETE_CONFIRM)", page)
        # Jinja tojson 会把中文转成 \uXXXX，按同样的 JSON 转义比对确认文案
        self.assertIn(json.dumps("删除当前会话？该会话的全部聊天记录将永久删除，不可恢复。")[1:-1], page)
        self.assertIn(json.dumps("删除这条历史会话？该会话的全部聊天记录将永久删除，不可恢复。")[1:-1], page)
        new_part = page.split("newSessionBtn.addEventListener", 1)[1].split("});", 1)[0]
        self.assertNotIn("window.confirm", new_part)
        self.assertIn("SESSIONS_URL + '/new'", new_part)

    def test_history_switch_reloads_page_after_select(self):
        """点击历史会话切换后必须真正刷新页面：只改 hash 是同文档跳转，不会重新渲染。"""
        page = self.client.get("/summaries").text
        self.assertIn("if (location.hash !== '#summary-qa') location.hash = '#summary-qa';", page)
        self.assertIn("window.location.reload();", page)
        self.assertNotIn(
            "window.location.href = location.pathname + location.search + '#summary-qa'", page)
        self.assertIn("点击切换", page)

    def test_migration_drops_unique_scope_indexes(self):
        with db.db() as conn:
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_qa_sessions_scope_global "
                "ON qa_sessions(scope_type) WHERE scope_type = 'global'"
            )
        # 再跑一次初始化迁移：旧唯一索引必须被移除，允许同范围多场会话
        db.init_db()
        with db.db() as conn:
            ts = db.now()
            conn.execute(
                "INSERT INTO qa_sessions (scope_type, name, created_at, updated_at) "
                "VALUES ('global', 'g1', ?, ?)", (ts, ts))
            conn.execute(
                "INSERT INTO qa_sessions (scope_type, name, created_at, updated_at) "
                "VALUES ('global', 'g2', ?, ?)", (ts, ts))
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS c FROM qa_sessions WHERE scope_type = 'global'"
            ).fetchone()["c"], 2)


class SummaryScopeRagTest(unittest.TestCase):
    """summary_rag.retrieve_scope：跨篇 BM25 / 向量与来源字段。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = patch.object(db, "DB_PATH", Path(self.tmp.name) / "test.db")
        self.patch.start()
        db.init_db()
        with db.db() as conn:
            conn.execute("INSERT INTO modules (id, name, sort_order, created_at) VALUES (1, '网络', 0, ?)",
                         (db.now(),))
            conn.execute("INSERT INTO knowledge_summaries (id, module_id, title, content, created_at, updated_at) "
                         "VALUES (1, 1, '网络笔记 A', ?, ?, ?)", (NET_A, db.now(), db.now()))
            conn.execute("INSERT INTO knowledge_summaries (id, module_id, title, content, created_at, updated_at) "
                         "VALUES (2, 1, '网络笔记 B', ?, ?, ?)", (NET_B, db.now(), db.now()))

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def corpus(self):
        return [
            {"id": 1, "title": "网络笔记 A", "content": NET_A},
            {"id": 2, "title": "网络笔记 B", "content": NET_B},
        ]

    def test_keyword_scope_returns_source_and_respects_corpus(self):
        results = summary_rag.retrieve_scope(
            self.corpus(), "HTTP HTTPS 加密", "keyword", top_k=1)
        self.assertEqual(results[0]["title"], "HTTP 和 HTTPS 的区别？")
        self.assertEqual(results[0]["summary_id"], 2)
        self.assertEqual(results[0]["summary_title"], "网络笔记 B")
        self.assertEqual(results[0]["units_total"], 3)
        cite = summary_rag.citation(results[0])
        self.assertEqual(cite["summary_id"], 2)
        self.assertEqual(cite["summary_title"], "网络笔记 B")
        self.assertNotIn("content", cite)
        # 只传 A 篇作为范围时不会召回 B 篇的题
        only_a = summary_rag.retrieve_scope(
            [self.corpus()[0]], "HTTP HTTPS", "keyword", top_k=3)
        self.assertEqual({r["summary_id"] for r in only_a}, {1})
        self.assertEqual(only_a[0]["units_total"], 2)

    def test_vector_scope_aggregates_per_summary_cache(self):
        def fake(texts):
            rows = []
            for text in texts:
                if "HTTP" in text:
                    rows.append([1.0, 0.0])
                elif "TCP 三次握手" in text:
                    rows.append([0.0, 1.0])
                else:
                    rows.append([0.5, 0.5])
            arr = np.asarray(rows, dtype=np.float32)
            norms = np.linalg.norm(arr, axis=1, keepdims=True)
            norms[norms == 0] = 1.0
            return arr / norms
        fake.calls = []
        def wrapped(texts):
            fake.calls.append(list(texts))
            return fake(texts)

        with patch.object(summary_rag, "embed_texts", wrapped):
            results = summary_rag.retrieve_scope(
                self.corpus(), "HTTP", "vector", top_k=1)
            self.assertEqual(results[0]["title"], "HTTP 和 HTTPS 的区别？")
            self.assertEqual(results[0]["summary_id"], 2)
            # 第一次：A 篇 2 题 + B 篇 1 题合并编码，再编码查询
            self.assertEqual(len(fake.calls), 2)
            self.assertEqual(len(fake.calls[0]), 3)
            self.assertEqual(len(fake.calls[1]), 1)
            # 第二次：两篇都命中按篇缓存，只编码查询
            summary_rag.retrieve_scope(self.corpus(), "TCP 三次握手", "vector", top_k=1)
            self.assertEqual(len(fake.calls), 3)
            self.assertEqual(len(fake.calls[-1]), 1)
        with db.db() as conn:
            rows = conn.execute(
                "SELECT summary_id, count FROM summary_rag_index ORDER BY summary_id"
            ).fetchall()
        self.assertEqual([(r["summary_id"], r["count"]) for r in rows], [(1, 2), (2, 1)])

    def test_scope_status_mentions_missing_cache_and_keyword(self):
        self.assertIn("BM25", summary_rag.scope_retrieval_status(
            self.corpus(), "keyword", "分类「网络」"))
        status = summary_rag.scope_retrieval_status(self.corpus(), "hybrid", "分类「网络」")
        self.assertIn("首次向量召回", status)
        self.assertIn("2 篇总结", status)
        self.assertIn("3 道题", status)


if __name__ == "__main__":
    unittest.main()