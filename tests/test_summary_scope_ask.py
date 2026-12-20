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
        self.assertIn(f'fetch("/summaries/categories/{self.net_id}/ask/clear"', page)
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
        self.assertIn('fetch("/summaries/ask/clear"', page)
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
        self.assertIn('var chatMode = "retrieval";', page)
        mode_attr = page.split('id="qa-chat-retrieval"', 1)[1].split(">", 1)[0]
        self.assertNotIn("disabled", mode_attr)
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

    def test_category_clear_resets_only_category_session(self):
        with patch("app.main.stream_turn", side_effect=AssertionError("不应调用模型")):
            self.post(f"/summaries/categories/{self.net_id}/ask/send",
                      {"content": "TCP", "turn_id": "t-c", "mode": "keyword",
                       "answer": False, "top_k": 3})
            self.post("/summaries/ask/send",
                      {"content": "Redis", "turn_id": "t-g", "mode": "keyword",
                       "answer": False})
        res = self.client.post(
            f"/summaries/categories/{self.net_id}/ask/clear",
            headers={"Accept": "application/json"}, follow_redirects=False)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"ok": True})
        cat = self.session("category", self.net_id)
        self.assertEqual(cat["retrieval_mode"], "")
        self.assertEqual(cat["answer_enabled"], 1)
        self.assertEqual(cat["top_k"], 1)
        with db.db() as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS c FROM qa_chat_messages WHERE session_id = ?",
                (cat["id"],),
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