import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app.db as db
from app import similarity
from app.ai import llm
from app.main import app

from fastapi.testclient import TestClient


class QuestionSearchBase(unittest.TestCase):
    """公共夹具：两个分类 + 4 道题；向量由各用例自己写，模型与 /embeddings 打桩。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = patch.object(db, "DB_PATH", Path(self.tmp.name) / "test.db")
        self.patch.start()
        db.init_db()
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
            self.tcp = self._add(conn, self.net_id, "TCP 三次握手是什么？")
            self.udp = self._add(conn, self.net_id, "UDP 和 TCP 的区别？")
            self.mysql = self._add(conn, self.db_id, "MySQL 索引下推是什么？")
            self.redis = self._add(conn, self.db_id, "Redis 缓存穿透怎么解决？")

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def _add(self, conn, module_id, title, status="normal"):
        ts = db.now()
        return conn.execute(
            "INSERT INTO questions (module_id, title, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?)", (module_id, title, status, ts, ts),
        ).lastrowid

    def _index(self, qid, module_id, title, vec, model="fake-embed"):
        with db.db() as conn:
            self._index_in(conn, qid, module_id, title, vec, model=model)

    def _index_in(self, conn, qid, module_id, title, vec, model="fake-embed"):
        conn.execute(
            "INSERT INTO question_vector_index "
            "(question_id, module_id, title_hash, model, dim, vec, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(question_id) DO UPDATE SET "
            "module_id = excluded.module_id, title_hash = excluded.title_hash, "
            "model = excluded.model, dim = excluded.dim, vec = excluded.vec, "
            "updated_at = excluded.updated_at",
            (qid, module_id, similarity.title_hash(title),
             similarity.vector_key(model), len(vec), similarity._pack(vec), db.now()),
        )

    def _index_all(self):
        self._index(self.tcp, self.net_id, "TCP 三次握手是什么？", [1.0, 0.0, 0.0, 0.0])
        self._index(self.udp, self.net_id, "UDP 和 TCP 的区别？", [0.8, 0.6, 0.0, 0.0])
        self._index(self.mysql, self.db_id, "MySQL 索引下推是什么？", [0.0, 0.0, 1.0, 0.0])
        self._index(self.redis, self.db_id, "Redis 缓存穿透怎么解决？", [0.0, 0.0, 0.0, 1.0])

    def _patches(self, query_vec, embed_calls=None):
        """模型固定为 fake-embed，/embeddings 返回固定 query_vec。"""

        def fake_embed(texts, cfgs=None, timeout=120):
            if embed_calls is not None:
                embed_calls.append(list(texts))
            return [list(query_vec) for _ in texts]

        return (
            patch.object(similarity, "embedding_model", return_value=("fake-embed", "测试")),
            patch.object(llm, "resolve_configs", return_value=[("https://x", "k", "fake-embed")]),
            patch.object(llm, "embed_texts", side_effect=fake_embed),
        )


class SearchQuestionsServiceTest(QuestionSearchBase):
    """search_questions：搜索词向量 × 题干向量，余弦相似度排序。"""

    def test_ranks_by_cosine_similarity(self):
        self._index_all()
        calls = []
        p1, p2, p3 = self._patches([1.0, 0.0, 0.0, 0.0], calls)
        with p1, p2, p3:
            with db.db() as conn:
                out = similarity.search_questions(conn, "三次握手", limit=2)
        self.assertTrue(out["ok"])
        self.assertEqual(out["error"], "")
        self.assertEqual([it["id"] for it in out["items"]], [self.tcp, self.udp])
        self.assertAlmostEqual(out["items"][0]["score"], 1.0, places=4)
        self.assertAlmostEqual(out["items"][1]["score"], 0.8, places=4)
        self.assertEqual(out["items"][0]["title"], "TCP 三次握手是什么？")
        self.assertEqual(out["items"][0]["category_name"], "网络")
        self.assertEqual(out["items"][0]["module_id"], self.net_id)
        self.assertEqual(out["items"][0]["status"], "normal")
        self.assertEqual(out["total"], 4)
        self.assertEqual(out["indexed"], 4)
        self.assertEqual(out["missing"], 0)
        self.assertEqual(out["model"], "fake-embed")
        self.assertEqual(out["provider"], "测试")
        # 搜索词按与题干相同的「题干｜主题｜问法」格式送编码
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(calls[0]), 1)
        self.assertTrue(calls[0][0].startswith("三次握手｜主题："))
        self.assertIn("｜问法：", calls[0][0])

    def test_category_filter_and_top_k(self):
        self._index_all()
        p1, p2, p3 = self._patches([0.0, 0.0, 1.0, 0.0])
        with p1, p2, p3:
            with db.db() as conn:
                out = similarity.search_questions(
                    conn, "索引下推", limit=1, module_id=self.db_id)
                cov = similarity.search_coverage(conn, module_id=self.db_id)
        self.assertTrue(out["ok"])
        self.assertEqual(out["total"], 2)
        self.assertEqual(out["indexed"], 2)
        self.assertEqual(out["missing"], 0)
        self.assertEqual(len(out["items"]), 1)
        self.assertEqual(out["items"][0]["id"], self.mysql)
        self.assertEqual(out["items"][0]["category_name"], "数据库")
        self.assertEqual(cov, {"total": 2, "indexed": 2, "missing": 0, "model": "fake-embed"})

    def test_stale_title_vector_is_ignored(self):
        self._index_all()
        with db.db() as conn:
            conn.execute("UPDATE questions SET title = ? WHERE id = ?",
                         ("UDP 与 TCP 的差别？", self.udp))
        p1, p2, p3 = self._patches([0.8, 0.6, 0.0, 0.0])
        with p1, p2, p3:
            with db.db() as conn:
                cov = similarity.search_coverage(conn)
                out = similarity.search_questions(conn, "UDP", limit=10)
        # 题干改过、向量还没重算：不算有效索引，也不参与排序
        self.assertEqual(cov["indexed"], 3)
        self.assertEqual(cov["missing"], 1)
        self.assertEqual(out["indexed"], 3)
        self.assertEqual(out["missing"], 1)
        ids = [it["id"] for it in out["items"]]
        self.assertNotIn(self.udp, ids)
        self.assertEqual(ids[0], self.tcp)

    def test_wrong_model_and_broken_vector_are_ignored(self):
        self._index_all()
        with db.db() as conn:
            # Redis：换成别的模型生成的向量
            self._index_in(conn, self.redis, self.db_id, "Redis 缓存穿透怎么解决？",
                           [0.0, 0.0, 0.0, 1.0], model="other-model")
            # MySQL：dim 和 vec 长度对不上（坏数据）
            conn.execute(
                "UPDATE question_vector_index SET dim = 2 WHERE question_id = ?",
                (self.mysql,),
            )
        p1, p2, p3 = self._patches([0.0, 0.0, 1.0, 0.0])
        with p1, p2, p3:
            with db.db() as conn:
                cov = similarity.search_coverage(conn)
                out = similarity.search_questions(conn, "索引下推", limit=10)
        self.assertEqual(cov["indexed"], 2)
        self.assertEqual(cov["missing"], 2)
        self.assertEqual(out["indexed"], 2)
        self.assertEqual(out["missing"], 2)
        self.assertEqual([it["id"] for it in out["items"]], [self.tcp, self.udp])

    def test_missing_model_returns_error_without_calling_embed(self):
        self._index_all()
        embed_calls = []
        with patch.object(similarity, "embedding_model", return_value=("", "")), \
                patch.object(llm, "embed_texts",
                             side_effect=AssertionError("没配置模型不应调 /embeddings")) as called:
            with db.db() as conn:
                out = similarity.search_questions(conn, "TCP")
        self.assertFalse(out["ok"])
        self.assertIn("向量模型", out["error"])
        self.assertIn("相似题检索", out["error"])
        self.assertEqual(out["items"], [])
        self.assertEqual(out["total"], 4)
        self.assertEqual(out["indexed"], 0)
        self.assertEqual(out["missing"], 4)
        self.assertEqual(out["model"], "")
        self.assertEqual(called.call_count, 0)

    def test_no_valid_vectors_returns_error(self):
        p1, p2, p3 = self._patches([1.0, 0.0, 0.0, 0.0])
        with p1, p2, p3 as called:
            with db.db() as conn:
                out = similarity.search_questions(conn, "TCP")
        self.assertFalse(out["ok"])
        self.assertIn("题干向量索引", out["error"])
        self.assertIn("相似题检索", out["error"])
        self.assertEqual(out["indexed"], 0)
        self.assertEqual(out["missing"], 4)
        self.assertEqual(out["items"], [])
        self.assertEqual(called.call_count, 0)

    def test_embed_failure_returns_error_with_coverage(self):
        self._index_all()
        with patch.object(similarity, "embedding_model", return_value=("fake-embed", "测试")), \
                patch.object(llm, "resolve_configs", return_value=[("https://x", "k", "fake-embed")]), \
                patch.object(llm, "embed_texts", side_effect=llm.AIError("余额不足")):
            with db.db() as conn:
                out = similarity.search_questions(conn, "TCP")
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"], "余额不足")
        self.assertEqual(out["indexed"], 4)
        self.assertEqual(out["missing"], 0)
        self.assertEqual(out["items"], [])

    def test_empty_query_returns_error(self):
        self._index_all()
        with patch.object(similarity, "embedding_model", return_value=("fake-embed", "测试")), \
                patch.object(llm, "embed_texts",
                             side_effect=AssertionError("空搜索词不应调 /embeddings")) as called:
            with db.db() as conn:
                out = similarity.search_questions(conn, "   ")
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"], "请输入要检索的内容")
        self.assertEqual(called.call_count, 0)


class QuestionSearchPageTest(QuestionSearchBase):
    """GET /questions/search 页面：搜索框、覆盖提示、结果列表与错误提示。"""

    def setUp(self):
        super().setUp()
        self.client = TestClient(app)
        self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        super().tearDown()

    def _get(self, url, query_vec=(1.0, 0.0, 0.0, 0.0), embed_calls=None,
             model=("fake-embed", "测试")):
        def fake_embed(texts, cfgs=None, timeout=120):
            if embed_calls is not None:
                embed_calls.append(list(texts))
            return [list(query_vec) for _ in texts]

        with patch.object(similarity, "embedding_model", return_value=model), \
                patch.object(llm, "resolve_configs", return_value=[("https://x", "k", "fake-embed")]), \
                patch.object(llm, "embed_texts", side_effect=fake_embed) as called:
            res = self.client.get(url)
            res.embed_call_count = called.call_count
        return res

    def test_home_has_question_search_entry(self):
        page = self.client.get("/").text
        self.assertIn('href="/questions/search"', page)
        self.assertIn("题目检索", page)
        # 原有的相似题检索入口仍在
        self.assertIn('href="/similarity"', page)

    def test_initial_page_shows_search_form_and_coverage(self):
        self._index_all()
        res = self._get("/questions/search", embed_calls=[])
        self.assertEqual(res.status_code, 200)
        page = res.text
        self.assertIn("题目检索", page)
        self.assertIn('action="/questions/search"', page)
        self.assertIn("全部分类", page)
        self.assertIn("TOP10", page)
        self.assertIn("fake-embed", page)
        self.assertIn("当前范围 4 道题，已建题干向量 <b>4</b> 道", page)
        self.assertNotIn("去维护", page)
        # 初始页不再有「怎么用」说明块；检索耗时胶囊由前端计时，初始页隐藏
        self.assertNotIn("怎么用", page)
        self.assertNotIn("ks-intro", page)
        self.assertIn("检索耗时", page)
        self.assertIn("nb:search-start:", page)
        self.assertIn("sessionStorage", page)
        timer_attr = page.split('id="ks-timer"', 1)[1].split(">", 1)[0]
        self.assertIn("hidden", timer_attr)
        self.assertIn('data-measure="0"', timer_attr)
        self.assertNotIn('class="qs-item"', page)
        self.assertEqual(res.embed_call_count, 0)

    def test_search_lists_results_with_links_scores_and_badges(self):
        self._index_all()
        with db.db() as conn:
            conn.execute("UPDATE questions SET status = 'wrong' WHERE id = ?", (self.mysql,))
        calls = []
        res = self._get("/questions/search?q=索引下推&top_k=5",
                        query_vec=(0.0, 0.0, 1.0, 0.0), embed_calls=calls)
        page = res.text
        self.assertEqual(res.status_code, 200)
        self.assertIn("范围：<b>全部分类</b>", page)
        self.assertIn("模型：<b>fake-embed</b>", page)
        self.assertIn("命中 <b>4</b> 道题", page)
        # 耗时改由前端计时：摘要栏不再渲染服务端耗时，结果页放开计时胶囊
        self.assertNotIn("<span>耗时", page)
        timer_attr = page.split('id="ks-timer"', 1)[1].split(">", 1)[0]
        self.assertIn('data-measure="1"', timer_attr)
        self.assertIn(f'href="/questions/{self.mysql}"', page)
        self.assertIn("MySQL 索引下推是什么？", page)
        self.assertIn("相似度 1.000", page)
        self.assertIn('class="badge badge-wrong">错题</span>', page)
        self.assertIn('class="badge badge-normal">待解决</span>', page)
        self.assertIn(f'href="/categories/{self.db_id}"', page)
        self.assertEqual(page.count('class="qs-item"'), 4)
        # 按相似度从高到低：MySQL 第一，其余 0 分题干不为负
        self.assertLess(page.index("MySQL 索引下推是什么？"), page.index("TCP 三次握手是什么？"))
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0][0].startswith("索引下推｜主题："))
        # 搜索词 / 数量回填
        self.assertIn('value="索引下推"', page)
        self.assertIn('value="5" selected', page)

    def test_category_and_invalid_top_k_fallbacks(self):
        self._index_all()
        res = self._get(
            f"/questions/search?q=TCP&category={self.db_id}&top_k=999",
            query_vec=(0.0, 0.0, 1.0, 0.0))
        page = res.text
        self.assertIn("范围：<b>分类「数据库」</b>", page)
        self.assertIn("命中 <b>2</b> 道题", page)
        self.assertIn("MySQL 索引下推是什么？", page)
        self.assertIn("Redis 缓存穿透怎么解决？", page)
        self.assertNotIn("TCP 三次握手是什么？", page)
        self.assertIn(f'value="{self.db_id}" selected', page)
        self.assertIn('value="10" selected', page)   # 非法数量回到默认 TOP10

    def test_missing_model_shows_error_and_coverage(self):
        _ = self._get("/questions/search?q=TCP", model=("", ""))
        page = _.text
        self.assertIn("还没有配置向量模型", page)
        self.assertIn("尚未配置向量模型", page)
        self.assertNotIn('class="qs-item"', page)

    def test_no_vectors_shows_error_with_maintenance_link(self):
        res = self._get("/questions/search?q=TCP")
        page = res.text
        self.assertIn("还没有可用的题干向量索引", page)
        self.assertIn("还有 4 道未建", page)
        self.assertIn('href="/similarity"', page)
        self.assertNotIn('class="qs-item"', page)

    def test_empty_query_stays_initial_without_intro(self):
        self._index_all()
        res = self._get("/questions/search?q=%20", embed_calls=[])
        page = res.text
        self.assertNotIn("怎么用", page)
        self.assertNotIn('class="qs-item"', page)
        self.assertNotIn("没有检索到相关题目", page)
        timer_attr = page.split('id="ks-timer"', 1)[1].split(">", 1)[0]
        self.assertIn("hidden", timer_attr)
        self.assertIn('data-measure="0"', timer_attr)
        self.assertEqual(res.embed_call_count, 0)


if __name__ == "__main__":
    unittest.main()