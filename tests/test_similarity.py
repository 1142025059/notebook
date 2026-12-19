import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app.db as db
from app import similarity


class TokenizeTest(unittest.TestCase):
    def test_latin_words_stay_whole(self):
        tokens = similarity.tokenize("Redis 的 AOF 和 RDB 有什么区别？")
        self.assertIn("redis", tokens)
        self.assertIn("aof", tokens)
        self.assertIn("rdb", tokens)
        # 不能把 redis 拆成 re / ed / di / is 这种碎片
        self.assertNotIn("re", tokens)
        self.assertNotIn("ed", tokens)

    def test_question_shell_removed(self):
        # 疑问壳对区分度没贡献，摘掉后同一道题的两种问法应该更像
        tokens = similarity.tokenize("缓存雪崩是什么？")
        self.assertNotIn("什么", tokens)
        self.assertIn("雪崩", tokens)

    def test_punctuation_does_not_create_grams(self):
        tokens = similarity.tokenize("主从同步")
        self.assertEqual(tokens, ["主从", "从同", "同步"])


class AnalyzeTest(unittest.TestCase):
    def test_question_type_is_extracted_not_counted_as_topic(self):
        """问法单独抽出来，不参与主题比较。"""
        a = similarity.analyze("MCP 协议是什么？底层原理是什么？")
        self.assertEqual(a["entities"], ["mcp"])
        self.assertIn("concept", a["aspects"])
        self.assertIn("principle", a["aspects"])
        self.assertNotIn("原理", a["modifiers"])

    def test_broad_question_type(self):
        """「有哪些了解」是宽问法：没有限定词，只有实体和问法。"""
        b = similarity.analyze("对 MCP 有哪些了解？")
        self.assertEqual(b["entities"], ["mcp"])
        self.assertEqual(b["modifiers"], [])
        self.assertTrue(set(b["aspects"]) <= similarity.WIDE_ASPECTS)

    def test_cross_word_fragments_are_dropped(self):
        """「协议内存布局」里的 议内 / 存布 是跨词碎片，不该当成主题词。"""
        corp = {
            "n": 10, "df": {}, "cohesion": {},
            "gram": {"协议": 3, "议内": 1, "内存": 4, "存布": 1, "布局": 6},
        }
        corp["cohesion"] = {
            "协议": 0.6, "议内": 0.05, "内存": 0.7, "存布": 0.03, "布局": 0.5,
        }
        a = similarity.analyze("MCP 协议内存布局", corp)
        self.assertIn("协议", a["modifiers"])
        self.assertIn("内存", a["modifiers"])
        self.assertIn("布局", a["modifiers"])
        self.assertNotIn("议内", a["modifiers"])
        self.assertNotIn("存布", a["modifiers"])

    def test_aspect_compatibility(self):
        compat = similarity.aspect_compat
        self.assertEqual(compat(["how"], ["how"]), 1.0)
        # 宽问法覆盖具体问法
        self.assertGreater(compat(["concept"], ["principle"]), 0.8)
        # 两个互不相干的具体角度要打折
        self.assertLess(compat(["principle"], ["diff"]), 0.7)


class McpCaseTest(unittest.TestCase):
    """「MCP 是什么 + 原理」和「对 MCP 有哪些了解」本质是同一道题。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = patch.object(db, "DB_PATH", Path(self.tmp.name) / "test.db")
        self.patch.start()
        db.init_db()
        with db.db() as conn:
            ts = db.now()
            self.agent = conn.execute(
                "INSERT INTO modules (name, sort_order, created_at) VALUES ('Agent', 0, ?)",
                (ts,),
            ).lastrowid
            self.what = self._add(conn, "MCP 协议是什么？底层原理是什么？")
            self.broad = self._add(conn, "对 MCP 有哪些了解？")
            self.diff = self._add(conn, "MCP 与普通 Function Calling 有什么区别？")
            self.many = self._add(conn, "是否实际操作过 Skill、MCP、RAG 等 AI 能力？")
            self.unrelated = self._add(conn, "如何避免提示词注入？")

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def _add(self, conn, title):
        ts = db.now()
        return conn.execute(
            "INSERT INTO questions (module_id, title, created_at, updated_at) "
            "VALUES (?, ?, ?, ?)", (self.agent, title, ts, ts),
        ).lastrowid

    def _search(self, qid):
        with db.db() as conn:
            return similarity.search(conn, qid, limit=5)

    def test_broad_question_covers_specific_one(self):
        """两个方向都要判成疑似重复，且互为第一名。"""
        for qid, other in ((self.what, self.broad), (self.broad, self.what)):
            items = self._search(qid)["items"]
            self.assertEqual(items[0]["id"], other)
            self.assertEqual(items[0]["label"], similarity.LABEL_DUPLICATE)
            self.assertGreaterEqual(items[0]["keyword"], similarity.DUP_KEYWORD)
            self.assertIn("同一主题", items[0]["reason"])

    def test_parallel_technologies_are_not_duplicates(self):
        """并列实体的对比题不是同一道题：「了解 MCP」覆盖不了「MCP vs Function Calling」。"""
        items = self._search(self.broad)["items"]
        by_id = {item["id"]: item for item in items}
        self.assertLess(by_id[self.diff]["keyword"], similarity.RELATED_KEYWORD)
        self.assertLess(by_id[self.many]["keyword"], similarity.RELATED_KEYWORD)

    def test_unrelated_question_stays_weak(self):
        """没有实体锚定的题不能因为「问法宽」就被抬高。"""
        items = self._search(self.broad)["items"]
        by_id = {item["id"]: item for item in items}
        self.assertLess(by_id[self.unrelated]["keyword"], similarity.RELATED_KEYWORD)


class _Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = patch.object(db, "DB_PATH", Path(self.tmp.name) / "test.db")
        self.patch.start()
        db.init_db()
        with db.db() as conn:
            self.redis = conn.execute(
                "INSERT INTO modules (name, sort_order, created_at) VALUES ('Redis', 0, ?)",
                (db.now(),),
            ).lastrowid
            self.mysql = conn.execute(
                "INSERT INTO modules (name, sort_order, created_at) VALUES ('MySQL', 1, ?)",
                (db.now(),),
            ).lastrowid
            self.same = self._add(conn, self.redis, "Redis 的主从同步是如何做的？")
            self.dup = self._add(conn, self.redis, "Redis 主从同步是怎么做的？")
            self.other = self._add(conn, self.redis, "Redis 的过期键删除策略有哪些？")
            self.foreign = self._add(conn, self.mysql, "MySQL 的主从同步是如何做的？")

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def _add(self, conn, module_id, title):
        ts = db.now()
        return conn.execute(
            "INSERT INTO questions (module_id, title, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (module_id, title, ts, ts),
        ).lastrowid

class SimilarityTest(_Fixture):
    def test_search_stays_inside_category(self):
        """Redis 的题不会把 MySQL 里那道几乎一样的题召回来。"""
        with db.db() as conn:
            result = similarity.search(conn, self.same, limit=5)
        ids = [item["id"] for item in result["items"]]
        self.assertIn(self.dup, ids)
        self.assertNotIn(self.foreign, ids)
        self.assertEqual(result["candidates"], 2)

    def test_duplicate_ranks_above_unrelated(self):
        """两种问法（如何做 / 怎么做）归一后应当判为重复，且排在无关题前面。"""
        with db.db() as conn:
            result = similarity.search(conn, self.same, limit=5)
        self.assertEqual(result["items"][0]["id"], self.dup)
        top = result["items"][0]
        self.assertGreater(top["score"], result["items"][-1]["score"])
        self.assertEqual(top["label"], similarity.LABEL_DUPLICATE)
        self.assertIsNone(top["vector"])

    def test_judge_thresholds(self):
        """两路信号各有各的量纲，分别判档，取更确定的那个结论。"""
        judge = similarity._judge
        self.assertEqual(judge(0.90, None), similarity.LABEL_DUPLICATE)
        self.assertEqual(judge(0.50, 0.95), similarity.LABEL_DUPLICATE)
        self.assertEqual(judge(0.50, 0.80), similarity.LABEL_RELATED)
        self.assertEqual(judge(0.10, None), similarity.LABEL_WEAK)

    def test_items_carry_status(self):
        """相似题结果要带状态：详情页边栏据此显示待解决 / 已掌握 / 错题。"""
        with db.db() as conn:
            conn.execute("UPDATE questions SET status = 'wrong' WHERE id = ?", (self.dup,))
            conn.execute("UPDATE questions SET status = 'mastered' WHERE id = ?", (self.other,))
            result = similarity.search(conn, self.same, limit=5)
        by_id = {item["id"]: item["status"] for item in result["items"]}
        self.assertEqual(by_id[self.dup], "wrong")
        self.assertEqual(by_id[self.other], "mastered")

    def test_keyword_index_and_coverage(self):
        with db.db() as conn:
            self.assertEqual(similarity.stats(conn)["keyword_done"], 0)
            built = similarity.rebuild_keywords(conn)
            self.assertEqual(built["updated"], 4)
            result = similarity.stats(conn)
            self.assertEqual(result["total"], 4)
            self.assertEqual(result["keyword_done"], 4)
            self.assertEqual(result["keyword_missing"], 0)
            # 再跑一次不该重复处理
            self.assertEqual(similarity.rebuild_keywords(conn)["updated"], 0)

    def test_stale_title_is_recomputed_on_the_fly(self):
        """题干改了但没重建索引：检索结果仍要按新题干算，状态要算作未维护。"""
        with db.db() as conn:
            similarity.rebuild_keywords(conn)
            conn.execute("UPDATE questions SET title = ? WHERE id = ?",
                         ("Redis 主从同步是怎么做的？？", self.dup))
            result = similarity.stats(conn)
            self.assertEqual(result["keyword_done"], 3)
            self.assertEqual(result["keyword_missing"], 1)
            search = similarity.search(conn, self.same, limit=5)
        self.assertEqual(search["items"][0]["id"], self.dup)

    def _seed_vectors(self, vectors):
        with db.db() as conn:
            ts = db.now()
            for qid, vec in vectors.items():
                title = conn.execute(
                    "SELECT title, module_id FROM questions WHERE id = ?", (qid,)
                ).fetchone()
                conn.execute(
                    "INSERT INTO question_vector_index "
                    "(question_id, module_id, title_hash, model, dim, vec, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (qid, title["module_id"], similarity.title_hash(title["title"]),
                     similarity.vector_key("fake-embed"), len(vec),
                     similarity._pack(vec), ts),
                )

    def test_vector_recall_finds_paraphrase(self):
        """字面完全不重合的题，靠向量也要能召回。"""
        with db.db() as conn:
            analogy = self._add(conn, self.redis, "主节点故障时怎么选出新的主库？")
            conn.execute("UPDATE questions SET title = ? WHERE id = ?",
                         ("Redis 主从中断后如何切换", self.dup))
            ts = db.now()

            def put(qid, vec):
                title = conn.execute(
                    "SELECT title, module_id FROM questions WHERE id = ?", (qid,)
                ).fetchone()
                conn.execute(
                    "INSERT INTO question_vector_index "
                    "(question_id, module_id, title_hash, model, dim, vec, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (qid, title["module_id"], similarity.title_hash(title["title"]),
                     similarity.vector_key("fake-embed"), len(vec),
                     similarity._pack(vec), ts),
                )

            # 两个方向几乎一致；无关题正交
            put(self.dup, [1.0, 0.0, 0.0])
            put(analogy, [0.98, 0.02, 0.0])
            put(self.other, [0.0, 1.0, 0.0])
            conn.commit()

        with patch.object(similarity, "embedding_model", return_value=("fake-embed", "测试")):
            with db.db() as conn:
                result = similarity.search(conn, self.dup, limit=5)
        self.assertEqual(result["vector_model"], "fake-embed")
        top = result["items"][0]
        self.assertEqual(top["id"], analogy)
        self.assertGreater(top["vector"], 0.9)
        self.assertLess(top["keyword"], 0.5)

    def test_auto_index_follows_switch(self):
        with db.db() as conn:
            similarity.set_setting(conn, similarity.SETTING_AUTO_KEYWORD, "1")
        similarity.on_questions_saved([self.same])
        with db.db() as conn:
            row = conn.execute(
                "SELECT 1 FROM question_keyword_index WHERE question_id = ?", (self.same,)
            ).fetchone()
        self.assertIsNotNone(row)

        with db.db() as conn:
            similarity.set_setting(conn, similarity.SETTING_AUTO_KEYWORD, "0")
        extra = None
        with db.db() as conn:
            extra = self._add(conn, self.redis, "Redis 的持久化方式有哪些？")
        similarity.on_questions_saved([extra])
        with db.db() as conn:
            row = conn.execute(
                "SELECT 1 FROM question_keyword_index WHERE question_id = ?", (extra,)
            ).fetchone()
        self.assertIsNone(row)


class SimilarRouteTest(_Fixture):
    """详情页「相似题」接口：每条结果都带状态，前端据此渲染三种状态标。"""

    def setUp(self):
        super().setUp()
        from fastapi.testclient import TestClient

        from app.main import app

        self.client = TestClient(app)
        self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        super().tearDown()

    def test_api_items_carry_status(self):
        with db.db() as conn:
            conn.execute("UPDATE questions SET status = 'wrong' WHERE id = ?", (self.dup,))
        data = self.client.get(f"/questions/{self.same}/similar?limit=5").json()
        self.assertTrue(data["ok"])
        by_id = {item["id"]: item for item in data["items"]}
        self.assertEqual(by_id[self.dup]["status"], "wrong")
        self.assertEqual(by_id[self.other]["status"], "normal")


class VectorIndexTest(_Fixture):
    def test_build_index_and_report_coverage(self):
        """增量生成语义索引：调一次模型、写库、覆盖率跟着涨。"""
        from app.ai import llm

        fake = [[1.0, 0.0, 0.5]] * 4
        with patch.object(similarity, "embedding_model", return_value=("fake-embed", "测试")), \
                patch.object(llm, "resolve_configs", return_value=[("https://x", "k", "emb")]), \
                patch.object(llm, "embed_texts", return_value=fake) as called:
            with db.db() as conn:
                result = similarity.index_vectors(conn)
                self.assertEqual(result["updated"], 4)
                stats = similarity.stats(conn)
        self.assertEqual(called.call_count, 1)
        self.assertEqual(stats["vector_done"], 4)
        self.assertEqual(stats["vector_missing"], 0)
        self.assertEqual(stats["model"], "fake-embed")

    def test_changed_model_invalidates_vectors(self):
        with patch.object(similarity, "embedding_model", return_value=("fake-embed", "测试")):
            with db.db() as conn:
                conn.execute(
                    "INSERT INTO question_vector_index "
                    "(question_id, module_id, title_hash, model, dim, vec, updated_at) "
                    "VALUES (?, 1, 'stale', 'old-model', 2, ?, ?)",
                    (self.same, similarity._pack([1.0, 0.0]), db.now()),
                )
                stats = similarity.stats(conn)
        self.assertEqual(stats["vector_done"], 0)
        self.assertEqual(stats["vector_missing"], 4)

    def test_second_run_does_not_call_model_again(self):
        """连着点两下不会重复花钱：第二下 pending 已经是 0，一次模型都不调。"""
        from app.ai import llm

        fake = [[1.0, 0.0, 0.5]] * 4
        with patch.object(similarity, "embedding_model", return_value=("fake-embed", "测试")), \
                patch.object(llm, "resolve_configs", return_value=[("https://x", "k", "emb")]), \
                patch.object(llm, "embed_texts", return_value=fake) as called:
            with db.db() as conn:
                first = similarity.index_vectors(conn)
                second = similarity.index_vectors(conn)
        self.assertEqual(first["updated"], 4)
        self.assertEqual(second["updated"], 0)
        self.assertEqual(called.call_count, 1)

    def test_run_in_flight_makes_next_call_busy(self):
        """上一轮还没跑完就再点：直接返回 busy，不并发重复调模型。"""
        from app.ai import llm

        with patch.object(similarity, "embedding_model", return_value=("fake-embed", "测试")), \
                patch.object(llm, "embed_texts", return_value=[]) as called:
            self.assertTrue(similarity._VECTOR_LOCK.acquire(blocking=False))
            try:
                with db.db() as conn:
                    result = similarity.index_vectors(conn)
            finally:
                similarity._VECTOR_LOCK.release()
        self.assertTrue(result["busy"])
        self.assertEqual(called.call_count, 0)

    def test_concurrent_calls_hit_model_once(self):
        """两个请求同时进来：只有一个真的调模型，另一个拿到 busy。

        串行点击本来就幂等（上一题），这里守的是并发这一半：两边都会先读到
        同一批 pending，没有锁就会各调一遍模型，钱白花。
        """
        import threading

        from app.ai import llm

        started = threading.Event()
        release = threading.Event()

        def slow_embed(texts, cfgs, timeout=120):
            started.set()
            release.wait(5)
            return [[1.0, 0.0]] * len(texts)

        results = []

        def run():
            with db.db() as conn:
                results.append(similarity.index_vectors(conn))

        with patch.object(similarity, "embedding_model", return_value=("fake-embed", "测试")), \
                patch.object(llm, "resolve_configs", return_value=[("https://x", "k", "emb")]), \
                patch.object(llm, "embed_texts", side_effect=slow_embed) as called:
            first = threading.Thread(target=run)
            first.start()
            self.assertTrue(started.wait(5))
            second = threading.Thread(target=run)
            second.start()
            second.join(5)
            release.set()
            first.join(5)

        self.assertEqual(called.call_count, 1)
        self.assertEqual(sorted(bool(r.get("busy")) for r in results), [False, True])

    def test_auto_vector_on_save_indexes_only_that_question(self):
        """新建题目时开关打开：只给这一题生成向量，不顺手把历史积压一起算。

        这里守的是两个曾经的坑：漏传连接会让整段被 except 静默吞掉；
        按 limit 取「前 N 道待办」则会被积压的旧题挤掉，新题永远轮不上。
        """
        from app.ai import llm

        with db.db() as conn:
            similarity.set_setting(conn, similarity.SETTING_AUTO_VECTOR, "1")
            fresh = self._add(conn, self.redis, "Redis 的集群方案怎么选？")

        fake = [[0.1, 0.2, 0.3]]
        with patch.object(similarity, "embedding_model", return_value=("fake-embed", "测试")), \
                patch.object(llm, "resolve_configs", return_value=[("https://x", "k", "emb")]), \
                patch.object(llm, "embed_texts", return_value=fake) as called:
            similarity.on_questions_saved([fresh])

        self.assertEqual(called.call_count, 1)
        with db.db() as conn:
            row = conn.execute(
                "SELECT title_hash, model FROM question_vector_index WHERE question_id = ?",
                (fresh,)).fetchone()
            title = conn.execute(
                "SELECT title FROM questions WHERE id = ?", (fresh,)).fetchone()["title"]
            others = conn.execute(
                "SELECT COUNT(*) AS n FROM question_vector_index WHERE question_id != ?",
                (fresh,)).fetchone()["n"]
        self.assertIsNotNone(row)
        self.assertEqual(row["model"], similarity.vector_key("fake-embed"))
        self.assertEqual(row["title_hash"], similarity.title_hash(title))
        self.assertEqual(others, 0)

    def test_auto_vector_switch_off_skips_model(self):
        """开关关掉时一次模型都不调，题目本身照常建好。"""
        from app.ai import llm

        with db.db() as conn:
            similarity.set_setting(conn, similarity.SETTING_AUTO_VECTOR, "0")
            fresh = self._add(conn, self.redis, "Redis 的内存淘汰策略有哪些？")

        with patch.object(similarity, "embedding_model", return_value=("fake-embed", "测试")), \
                patch.object(llm, "embed_texts", return_value=[]) as called:
            similarity.on_questions_saved([fresh])

        self.assertEqual(called.call_count, 0)
        with db.db() as conn:
            row = conn.execute(
                "SELECT 1 FROM question_vector_index WHERE question_id = ?", (fresh,)
            ).fetchone()
        self.assertIsNone(row)


class SettingsFormTest(unittest.TestCase):
    def test_checkbox_values(self):
        """显式传 "0" 必须当成关闭：字符串 "0" 是真值，不能只判断有没有值。"""
        from app.main import _checked

        self.assertEqual(_checked("1"), "1")
        self.assertEqual(_checked("on"), "1")
        self.assertEqual(_checked("0"), "0")
        self.assertEqual(_checked("false"), "0")
        self.assertEqual(_checked(""), "0")


class EmbedTextsTest(unittest.TestCase):
    def test_orders_by_index(self):
        from app.ai import llm

        reply = {"data": [{"index": 1, "embedding": [0.0, 1.0]},
                          {"index": 0, "embedding": [1.0, 0.0]}]}
        with patch.object(llm, "_request_with_extras", return_value=reply):
            vectors = llm.embed_texts(["a", "b"], [("https://x", "k", "emb")])
        self.assertEqual(vectors, [[1.0, 0.0], [0.0, 1.0]])

    def test_rejects_wrong_count(self):
        from app.ai import llm

        with patch.object(llm, "_request_with_extras",
                          return_value={"data": [{"embedding": [1.0]}]}):
            with self.assertRaises(llm.AIError):
                llm.embed_texts(["a", "b"], [("https://x", "k", "emb")])


class EmbeddingTestTest(unittest.TestCase):
    """向量能力的「测试」必须打 /embeddings。

    拿 /chat/completions 测向量模型，服务端会按向量 schema 校验对话请求体，
    回「Field required: input.contents」——看着像配置坏了，其实只是测错端点。
    """

    def test_reports_dimension(self):
        from app.ai import llm

        reply = {"data": [{"embedding": [0.1, 0.2, 0.3]}], "usage": {"total_tokens": 3}}
        with patch.object(llm, "_request", return_value=reply) as request:
            ok, note = llm.test_embedding_model("https://x/v1", "k", "qwen3.7-text-embedding")
        self.assertTrue(ok)
        self.assertIn("3 维", note)
        self.assertEqual(request.call_args[0][2], "/embeddings")

    def test_chat_model_rejected_as_embedding(self):
        from app.ai import llm

        with patch.object(llm, "_request", return_value={"choices": []}):
            ok, note = llm.test_embedding_model("https://x/v1", "k", "qwen3.8-flash")
        self.assertFalse(ok)
        self.assertIn("不是向量模型", note)


class ModelTestRouteTest(unittest.TestCase):
    """配置页的「测试」按能力分流：向量能力走向量接口，对话能力走对话接口。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = patch.object(db, "DB_PATH", Path(self.tmp.name) / "test.db")
        self.patch.start()
        from fastapi.testclient import TestClient

        from app.main import app

        self.client = TestClient(app)
        self.client.__enter__()
        with db.db() as conn:
            self.provider_id = conn.execute(
                "INSERT INTO ai_providers (name, base_url, api_key, created_at, updated_at) "
                "VALUES ('本地', 'https://x/v1', 'k', ?, ?)",
                (db.now(), db.now()),
            ).lastrowid

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.patch.stop()
        self.tmp.cleanup()

    def test_vector_capability_uses_embeddings(self):
        with patch("app.main.test_embedding_model", return_value=(True, "模型可用")) as emb, \
                patch("app.main.test_chat_model", return_value=(True, "对话可用")) as chat:
            resp = self.client.post("/ai-config/model-test", data={
                "provider_id": str(self.provider_id),
                "model": "qwen3.7-text-embedding",
                "capability": "similarity_vector",
            })
        self.assertTrue(resp.json()["ok"])
        self.assertEqual(emb.call_count, 1)
        self.assertEqual(chat.call_count, 0)

    def test_chat_capability_uses_chat(self):
        with patch("app.main.test_embedding_model", return_value=(True, "模型可用")) as emb, \
                patch("app.main.test_chat_model", return_value=(True, "对话可用")) as chat:
            resp = self.client.post("/ai-config/model-test", data={
                "provider_id": str(self.provider_id),
                "model": "qwen3.8-flash",
                "capability": "reviewer",
            })
        self.assertTrue(resp.json()["ok"])
        self.assertEqual(chat.call_count, 1)
        self.assertEqual(emb.call_count, 0)


class VectorModelHomeTest(unittest.TestCase):
    """向量模型的配置入口归相似题模块：不再挂在「AI 配置」首页，也不挨着全局配置。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = patch.object(db, "DB_PATH", Path(self.tmp.name) / "test.db")
        self.patch.start()
        from fastapi.testclient import TestClient

        from app.main import app

        self.client = TestClient(app)
        self.client.__enter__()
        with db.db() as conn:
            self.provider_id = conn.execute(
                "INSERT INTO ai_providers (name, base_url, api_key, created_at, updated_at) "
                "VALUES ('本地', 'https://x/v1', 'k', ?, ?)",
                (db.now(), db.now()),
            ).lastrowid

    def add_exposed(self, model: str, kind: str = "embedding", window: int = 200000) -> int:
        with db.db() as conn:
            return conn.execute(
                "INSERT INTO ai_provider_models "
                "(provider_id, model, kind, context_window, note, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, '', ?, ?)",
                (self.provider_id, model, kind, window, db.now(), db.now()),
            ).lastrowid

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.patch.stop()
        self.tmp.cleanup()

    def test_ai_config_hides_vector_model(self):
        html = self.client.get("/ai-config").text
        self.assertNotIn("相似题向量模型", html)
        self.assertNotIn('href="/similarity"', html)

    def test_old_detail_url_redirects_to_similarity(self):
        resp = self.client.get("/ai-config/similarity_vector", follow_redirects=False)
        self.assertEqual(resp.status_code, 303)
        self.assertEqual(resp.headers["location"], "/similarity")

    def test_save_and_show_on_similarity_page(self):
        model_id = self.add_exposed("qwen3.7-text-embedding")
        resp = self.client.post("/similarity/model", data={
            "model_id": str(model_id),
        }, follow_redirects=False)
        self.assertEqual(resp.status_code, 303)
        self.assertIn("/similarity", resp.headers["location"])
        self.assertIn("qwen3.7-text-embedding", self.client.get("/similarity").text)
        with db.db() as conn:
            rows = conn.execute(
                "SELECT c.model_id, m.provider_id, m.model "
                "FROM ai_capability_configs c JOIN ai_provider_models m ON m.id = c.model_id "
                "WHERE c.capability = 'similarity_vector'").fetchall()
        self.assertEqual(
            [(r["model_id"], r["provider_id"], r["model"]) for r in rows],
            [(model_id, self.provider_id, "qwen3.7-text-embedding")])

    def test_save_replaces_previous_rows(self):
        ids = [self.add_exposed(model) for model in ("old-embed", "new-embed")]
        for model_id in ids:
            self.client.post("/similarity/model", data={
                "model_id": str(model_id),
            }, follow_redirects=False)
        with db.db() as conn:
            rows = conn.execute(
                "SELECT m.model FROM ai_capability_configs c "
                "JOIN ai_provider_models m ON m.id = c.model_id "
                "WHERE c.capability = 'similarity_vector'").fetchall()
        self.assertEqual([r["model"] for r in rows], ["new-embed"])

    def test_rejects_incomplete_form(self):
        resp = self.client.post("/similarity/model", data={"model_id": ""},
                                follow_redirects=False)
        self.assertIn("error=", resp.headers["location"])
        resp = self.client.post("/similarity/model",
                                data={"model_id": "9999"},
                                follow_redirects=False)
        self.assertIn("error=", resp.headers["location"])

    def test_rejects_non_embedding_model(self):
        chat_id = self.add_exposed("qwen3.8-flash", kind="chat")
        resp = self.client.post("/similarity/model", data={"model_id": str(chat_id)},
                                follow_redirects=False)
        self.assertIn("error=", resp.headers["location"])
        with db.db() as conn:
            count = conn.execute(
                "SELECT COUNT(*) AS c FROM ai_capability_configs "
                "WHERE capability = 'similarity_vector'").fetchone()["c"]
        self.assertEqual(count, 0)

    def test_busy_run_is_reported_as_note(self):
        """上一轮没跑完时再点按钮：不报错、不重复调模型，只提示等一下。"""
        from app import similarity

        self.assertTrue(similarity._VECTOR_LOCK.acquire(blocking=False))
        try:
            resp = self.client.post("/similarity/vectors", data={"limit": "10"},
                                    follow_redirects=False)
        finally:
            similarity._VECTOR_LOCK.release()
        self.assertEqual(resp.status_code, 303)
        self.assertIn("note=", resp.headers["location"])


if __name__ == "__main__":
    unittest.main()
