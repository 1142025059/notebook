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
                    "VALUES (?, ?, ?, 'fake-embed', ?, ?, ?)",
                    (qid, title["module_id"], similarity.title_hash(title["title"]),
                     len(vec), similarity._pack(vec), ts),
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
                    "VALUES (?, ?, ?, 'fake-embed', ?, ?, ?)",
                    (qid, title["module_id"], similarity.title_hash(title["title"]),
                     len(vec), similarity._pack(vec), ts),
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


if __name__ == "__main__":
    unittest.main()
