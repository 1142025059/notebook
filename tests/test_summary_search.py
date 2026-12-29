import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

import app.db as db
from app.summaries import create_summary
from app.main import app

from fastapi.testclient import TestClient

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
"""


def fake_vectors(mapping):
    """按文本关键字返回固定向量，模拟本地 bge-m3 编码结果。"""

    def fake(texts):
        rows = []
        for text in texts:
            vec = None
            for key, value in mapping.items():
                if key in text:
                    vec = value
                    break
            rows.append(vec or [0.0, 0.0, 0.0, 1.0])
        arr = np.asarray(rows, dtype=np.float32)
        norms = np.linalg.norm(arr, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        return arr / norms

    return fake


class SummarySearchPageTest(unittest.TestCase):
    """知识检索：从「AI 问答」拆出来的独立题目检索模块（不调模型、不写会话）。"""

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
            self.empty_id = conn.execute(
                "INSERT INTO modules (name, sort_order, created_at) VALUES ('空分类', 2, ?)",
                (ts,),
            ).lastrowid
            self.net_a = create_summary(conn, self.net_id, "网络笔记 A", NET_A)
            self.net_b = create_summary(conn, self.net_id, "网络笔记 B", NET_B)
            self.db_a = create_summary(conn, self.db_id, "数据库笔记", DB_A)

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.patch.stop()
        self.tmp.cleanup()

    def get(self, url: str):
        return self.client.get(url)

    def _count(self, table: str) -> int:
        with db.db() as conn:
            return conn.execute(f"SELECT COUNT(*) AS c FROM {table}").fetchone()["c"]

    # ---------- 入口与解耦 ----------

    def test_home_page_has_knowledge_search_entry(self):
        page = self.get("/summaries").text
        self.assertIn('href="/summaries/search"', page)
        self.assertIn("知识检索", page)
        # 仍然保留「问 AI」入口，两者并存
        self.assertIn('id="qa-jump"', page)
        # 弹窗里不再有检索模式 / 问答模式切换，默认纯问答（全文召回 + TOP5）
        self.assertNotIn('id="qa-chat-retrieval"', page)
        self.assertNotIn('id="qa-chat-qa"', page)
        self.assertIn('var ragMode = "full";', page)
        self.assertIn('var topK = 5;', page)

    def test_summary_detail_has_scoped_knowledge_search_entry(self):
        """单篇知识总结页要有本篇文章范围的知识检索入口。"""
        page = self.get(f"/summaries/{self.net_a}").text
        self.assertIn(f'href="/summaries/search?summary={self.net_a}"', page)
        self.assertIn("知识检索", page)
        # 仍然保留「问 AI」入口
        self.assertIn('id="qa-jump"', page)

    def test_category_page_has_scoped_knowledge_search_entry(self):
        """分类页的知识检索入口自带分类范围，不用进检索页再选。"""
        page = self.get(f"/summaries/categories/{self.db_id}").text
        self.assertIn(f'href="/summaries/search?category={self.db_id}"', page)
        self.assertIn("知识检索", page)

    def test_search_page_initial_state(self):
        res = self.get("/summaries/search")
        self.assertEqual(res.status_code, 200)
        page = res.text
        self.assertIn("知识检索", page)
        self.assertIn('action="/summaries/search"', page)
        self.assertIn("全部知识总结", page)
        self.assertIn("网络（2 篇）", page)
        self.assertIn("数据库（1 篇）", page)
        self.assertIn("混合召回", page)
        self.assertIn("TOP5", page)
        # 初始页不再有「怎么用」说明块；检索耗时胶囊由前端计时，初始页隐藏
        self.assertNotIn("怎么用", page)
        self.assertNotIn("ks-intro", page)
        self.assertNotIn("ks-tips", page)
        self.assertIn("检索耗时", page)
        self.assertIn("nb:search-start:", page)
        self.assertIn("sessionStorage", page)
        timer_attr = page.split('id="ks-timer"', 1)[1].split(">", 1)[0]
        self.assertIn("hidden", timer_attr)
        self.assertIn('data-measure="0"', timer_attr)
        self.assertNotIn('class="ks-result"', page)
        self.assertNotIn("没有检索到相关题目", page)

    # ---------- 检索结果 ----------

    def test_keyword_search_returns_question_source_and_answer(self):
        page = self.get(
            "/summaries/search?q=TCP 三次握手&mode=keyword&top_k=1"
        ).text
        self.assertIn("TCP 三次握手是什么？", page)
        self.assertIn("知识库：网络", page)
        self.assertIn(f'文章：<a href="/summaries/{self.net_a}">《网络笔记 A》</a>', page)
        self.assertIn("范围：<b>全部知识总结</b>", page)
        self.assertIn("策略：<b>BM25 关键词</b>", page)
        self.assertIn("命中 <b>1</b> 道", page)
        self.assertIn("BM25 ", page)
        # 耗时改由前端计时：摘要栏不再渲染服务端耗时，结果页放开计时胶囊
        self.assertNotIn("<span>耗时", page)
        timer_attr = page.split('id="ks-timer"', 1)[1].split(">", 1)[0]
        self.assertIn('data-measure="1"', timer_attr)
        # 只召回 TOP1：另一道网络题不出现
        self.assertEqual(page.count('class="ks-result"'), 1)
        self.assertNotIn("UDP 和 TCP 的区别？", page)
        self.assertNotIn("Redis 缓存穿透怎么解决？", page)
        # 回答收起在 <details> 里，点开可看正文
        self.assertIn('class="ks-answer-wrap"', page)
        self.assertIn("SYN-ACK", page)
        self.assertNotIn("__MISS__", page)
        # 检索词回填到搜索框
        self.assertIn('value="TCP 三次握手"', page)
        # 与 AI 问答解耦：不建会话、不写聊天记录
        self.assertEqual(self._count("qa_sessions"), 0)
        self.assertEqual(self._count("qa_chat_messages"), 0)

    def test_single_summary_scope_limits_results_to_that_article(self):
        page = self.get(
            f"/summaries/search?q=TCP&mode=keyword&summary={self.net_a}"
        ).text
        self.assertIn("范围：<b>这篇总结《网络笔记 A》</b>", page)
        self.assertIn("TCP 三次握手是什么？", page)
        self.assertIn("UDP 和 TCP 的区别？", page)
        self.assertNotIn("HTTP 和 HTTPS 的区别？", page)
        self.assertNotIn("Redis 缓存穿透怎么解决？", page)
        # 检索范围固定为这一篇：表单用隐藏字段带 summary，不再显示分类下拉
        self.assertIn(
            f'<input type="hidden" name="summary" value="{self.net_a}">', page)
        self.assertNotIn('name="category"', page)
        self.assertIn("这篇总结《网络笔记 A》", page)
        # 结果仍带知识库与来源文章链接，返回按钮回到这篇总结
        self.assertIn("知识库：网络", page)
        self.assertIn(f'文章：<a href="/summaries/{self.net_a}">《网络笔记 A》</a>', page)
        self.assertIn(f'href="/summaries/{self.net_a}">返回</a>', page)
        self.assertEqual(self._count("qa_sessions"), 0)
        self.assertEqual(self._count("qa_chat_messages"), 0)

    def test_single_summary_scope_initial_page_keeps_scope(self):
        page = self.get(f"/summaries/search?summary={self.net_a}").text
        self.assertIn("这篇总结《网络笔记 A》", page)
        self.assertIn(
            f'<input type="hidden" name="summary" value="{self.net_a}">', page)
        self.assertNotIn('name="category"', page)
        self.assertNotIn('class="ks-result"', page)
        self.assertNotIn("没有检索到相关题目", page)

    def test_single_summary_scope_vector_search(self):
        fake = fake_vectors({
            "TCP 三次握手是什么": [1.0, 0.0, 0.0, 0.0],
            "UDP 和 TCP": [0.9, 0.4, 0.0, 0.0],
            "HTTP 和 HTTPS": [0.0, 1.0, 0.0, 0.0],
            "MySQL 索引下推": [0.0, 0.0, 1.0, 0.0],
            "Redis 缓存穿透": [0.0, 0.0, 0.0, 1.0],
            "三次握手怎么建立连接": [1.0, 0.0, 0.0, 0.0],
        })
        with patch("app.summary_rag.embed_texts", fake):
            page = self.get(
                f"/summaries/search?q=三次握手怎么建立连接&mode=vector"
                f"&top_k=1&summary={self.net_a}"
            ).text
        self.assertIn("范围：<b>这篇总结《网络笔记 A》</b>", page)
        self.assertIn("策略：<b>向量召回</b>", page)
        self.assertIn("TCP 三次握手是什么？", page)
        self.assertEqual(page.count('class="ks-result"'), 1)

    def test_invalid_summary_falls_back_to_global(self):
        page = self.get(
            "/summaries/search?q=Redis 缓存穿透&mode=keyword&summary=9999"
        ).text
        self.assertIn("范围：<b>全部知识总结</b>", page)
        self.assertIn("Redis 缓存穿透怎么解决？", page)
        self.assertIn('name="category"', page)
        self.assertNotIn('name="summary"', page)

    def test_category_scope_limits_results(self):
        page = self.get(
            f"/summaries/search?q=Redis 缓存穿透&mode=keyword&category={self.db_id}"
        ).text
        self.assertIn("范围：<b>分类「数据库」</b>", page)
        self.assertIn("Redis 缓存穿透怎么解决？", page)
        self.assertIn("知识库：数据库", page)
        self.assertIn(f'文章：<a href="/summaries/{self.db_a}">《数据库笔记》</a>', page)
        self.assertNotIn("TCP 三次握手是什么？", page)
        # 分类下拉保持选中
        self.assertIn(f'value="{self.db_id}" selected', page)

    def test_top_k_controls_number_of_results(self):
        page = self.get(
            "/summaries/search?q=TCP&mode=keyword&top_k=3"
        ).text
        self.assertIn("TCP 三次握手是什么？", page)
        self.assertIn("UDP 和 TCP 的区别？", page)
        self.assertIn("HTTP 和 HTTPS 的区别？", page)
        self.assertEqual(page.count('class="ks-result"'), 3)
        self.assertIn('value="3" selected', page)

    def test_vector_search_uses_embeddings_and_marks_scores(self):
        fake = fake_vectors({
            "TCP 三次握手是什么": [1.0, 0.0, 0.0, 0.0],
            "UDP 和 TCP": [0.9, 0.4, 0.0, 0.0],
            "HTTP 和 HTTPS": [0.0, 1.0, 0.0, 0.0],
            "MySQL 索引下推": [0.0, 0.0, 1.0, 0.0],
            "Redis 缓存穿透": [0.0, 0.0, 0.0, 1.0],
            "三次握手怎么建立连接": [1.0, 0.0, 0.0, 0.0],
        })
        with patch("app.summary_rag.embed_texts", fake):
            page = self.get(
                "/summaries/search?q=三次握手怎么建立连接&mode=vector&top_k=1"
            ).text
        self.assertIn("策略：<b>向量召回</b>", page)
        self.assertIn("TCP 三次握手是什么？", page)
        self.assertIn("向量 1.000", page)
        self.assertEqual(page.count('class="ks-result"'), 1)

    def test_hybrid_search_is_default_and_fuses_rankings(self):
        fake = fake_vectors({
            "TCP 三次握手是什么": [0.2, 1.0, 0.0, 0.0],
            "UDP 和 TCP": [0.2, 0.9, 0.0, 0.0],
            "HTTP 和 HTTPS": [0.2, 0.0, 1.0, 0.0],
            "MySQL 索引下推": [1.0, 0.1, 0.0, 0.0],
            "Redis 缓存穿透": [0.1, 0.0, 0.0, 1.0],
            "三次握手怎么建立连接": [1.0, 0.0, 0.0, 0.0],
        })
        with patch("app.summary_rag.embed_texts", fake):
            page = self.get(
                "/summaries/search?q=三次握手怎么建立连接&mode=hybrid&top_k=3"
            ).text
        self.assertIn("策略：<b>混合召回</b>", page)
        self.assertIn("TCP 三次握手是什么？", page)
        self.assertEqual(page.count('class="ks-result"'), 3)
        # 混排同时展示 BM25 与向量分数
        self.assertIn("BM25 ", page)
        self.assertIn("向量 ", page)

    # ---------- 参数兜底与边界 ----------

    def test_invalid_params_fall_back_to_defaults(self):
        fake = fake_vectors({"TCP": [1.0, 0.0, 0.0, 0.0]})
        with patch("app.summary_rag.embed_texts", fake):
            page = self.get(
                "/summaries/search?q=TCP&mode=full&top_k=99&category=9999"
            ).text
        # 非法模式 / 数量 / 分类都回到默认：混合召回 + TOP5 + 全部知识总结
        self.assertIn('value="hybrid" selected', page)
        self.assertIn('value="5" selected', page)
        self.assertIn('<option value="0">全部知识总结</option>', page)
        self.assertIn("范围：<b>全部知识总结</b>", page)
        self.assertIn("策略：<b>混合召回</b>", page)

    def test_empty_category_reports_error(self):
        page = self.get(
            f"/summaries/search?q=TCP&mode=keyword&category={self.empty_id}"
        ).text
        self.assertIn("这个分类下还没有知识总结", page)
        self.assertNotIn('class="ks-result"', page)

    def test_summary_without_headings_falls_back_to_title_unit(self):
        """没有题目小标题的总结按整篇作为一个可检索单元（标题用文章标题）。"""
        with db.db() as conn:
            create_summary(conn, self.empty_id, "零散笔记", "# 零散笔记\n\n只有一段没有题目的正文。")
        page = self.get(
            f"/summaries/search?q=零散笔记&mode=keyword&category={self.empty_id}"
        ).text
        self.assertIn('class="ks-result"', page)
        self.assertIn('<h2 class="ks-title">零散笔记</h2>', page)
        self.assertIn("只有一段没有题目的正文。", page)

    def test_empty_query_stays_initial_without_intro(self):
        page = self.get("/summaries/search?q=%20%20&mode=keyword").text
        self.assertNotIn("怎么用", page)
        self.assertNotIn('class="ks-result"', page)
        self.assertNotIn("没有检索到相关题目", page)
        timer_attr = page.split('id="ks-timer"', 1)[1].split(">", 1)[0]
        self.assertIn("hidden", timer_attr)
        self.assertIn('data-measure="0"', timer_attr)


if __name__ == "__main__":
    unittest.main()