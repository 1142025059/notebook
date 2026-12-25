import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

import app.db as db
from app import summary_rag as rag

SAMPLE = """# 网络笔记

## 传输层

### TCP 三次握手是什么？

TCP 三次握手用于建立连接：客户端发送 SYN，服务端回复 SYN-ACK，客户端再发 ACK。

### UDP 和 TCP 的区别？

UDP 无连接、不可靠；TCP 面向连接、可靠传输。

## 应用层

### HTTP 和 HTTPS 的区别？

HTTP 明文传输，HTTPS 在 HTTP 与 TCP 之间加入 TLS 加密。
"""


def fake_vectors(mapping):
    """按文本关键字返回固定向量，模拟本地 bge-m3 编码结果。"""
    calls = []

    def fake(texts):
        calls.append(list(texts))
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

    fake.calls = calls
    return fake


class ParseUnitsTest(unittest.TestCase):
    def test_parse_h3_units_with_sections(self):
        units = rag.parse_units(SAMPLE)
        self.assertEqual([u["title"] for u in units],
                         ["TCP 三次握手是什么？", "UDP 和 TCP 的区别？",
                          "HTTP 和 HTTPS 的区别？"])
        self.assertEqual([u["section"] for u in units],
                         ["传输层", "传输层", "应用层"])
        self.assertIn("SYN-ACK", units[0]["content"])
        self.assertNotIn("HTTP 明文传输", units[0]["content"])

    def test_parse_h2_when_no_h3(self):
        content = "# 文章\n\n## 第一题\n\n正文一\n\n## 第二题\n\n正文二\n"
        units = rag.parse_units(content)
        self.assertEqual([u["title"] for u in units], ["第一题", "第二题"])
        self.assertEqual(units[0]["content"], "正文一")

    def test_heading_inside_code_fence_ignored(self):
        content = ("### 真题一\n\n```python\n### 这是代码注释不是标题\n```\n\n"
                   "### 真题二\n\n正文\n\n### 真题三\n\n正文\n")
        units = rag.parse_units(content)
        self.assertEqual([u["title"] for u in units], ["真题一", "真题二", "真题三"])
        self.assertIn("这是代码注释", units[0]["content"])

    def test_paragraph_fallback_without_headings(self):
        content = "第一段内容。\n\n第二段内容。\n\n第三段内容。"
        units = rag.parse_units(content)
        self.assertEqual(len(units), 1)
        self.assertIn("第一段内容", units[0]["content"])
        self.assertTrue(units[0]["title"])

    def test_split_rule_matches_parse_units(self):
        self.assertEqual(rag.split_rule(SAMPLE),
                         {"mode": "heading", "level": 3, "label": "按 ### 标题切分"})
        h2 = "# 文章\n\n## 第一题\n\n正文一\n\n## 第二题\n\n正文二\n"
        self.assertEqual(rag.split_rule(h2)["level"], 2)
        self.assertEqual(rag.split_rule("第一段。\n\n第二段。")["mode"], "paragraph")


class Bm25Test(unittest.TestCase):
    def test_bm25_ranks_matching_question_first(self):
        units = rag.parse_units(SAMPLE)
        index = rag.BM25Index([
            [(rag.tokenize(u["title"]), 2.0), (rag.tokenize(u["content"]), 1.0)]
            for u in units
        ])
        scores = index.scores(rag.tokenize("TCP 三次握手过程"))
        top = max(range(len(scores)), key=lambda i: scores[i])
        self.assertEqual(units[top]["title"], "TCP 三次握手是什么？")
        scores = index.scores(rag.tokenize("HTTPS 加密"))
        top = max(range(len(scores)), key=lambda i: scores[i])
        self.assertEqual(units[top]["title"], "HTTP 和 HTTPS 的区别？")

    def test_tokenize_keeps_technical_terms(self):
        tokens = rag.tokenize("HTTP Keep-Alive 和 TCP Keepalive 有什么区别？")
        self.assertIn("http", tokens)
        self.assertIn("keep", tokens)
        self.assertIn("alive", tokens)
        self.assertIn("tcp", tokens)
        self.assertNotIn("什么", tokens)


class RetrieveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = patch.object(db, "DB_PATH", Path(self.tmp.name) / "test.db")
        self.patch.start()
        db.init_db()
        with db.db() as conn:
            conn.execute(
                "INSERT INTO modules (id, name, sort_order, created_at) VALUES (1, '网络', 0, ?)",
                (db.now(),),
            )
            conn.execute(
                "INSERT INTO knowledge_summaries (id, module_id, title, content, "
                "created_at, updated_at) VALUES (1, 1, '网络笔记', ?, ?, ?)",
                (SAMPLE, db.now(), db.now()),
            )

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_keyword_retrieve_top1(self):
        result = rag.retrieve(1, SAMPLE, "TCP 三次握手过程", "keyword")
        self.assertEqual(result["title"], "TCP 三次握手是什么？")
        self.assertEqual(result["section"], "传输层")
        self.assertEqual(result["mode_label"], "BM25 关键词")
        self.assertIsNotNone(result["bm25"])
        self.assertIsNone(result["vector"])
        cite = rag.citation(result)
        self.assertNotIn("content", cite)
        self.assertEqual(cite["units_total"], 3)

    def test_vector_retrieve_uses_local_embeddings_and_cache(self):
        mapping = {
            "TCP 三次握手": [1.0, 0.0, 0.0, 0.0],
            "UDP 和 TCP": [0.0, 1.0, 0.0, 0.0],
            "HTTP 和 HTTPS": [0.0, 0.0, 1.0, 0.0],
        }
        fake = fake_vectors(mapping)
        with patch.object(rag, "embed_texts", fake):
            result = rag.retrieve(1, SAMPLE, "UDP 和 TCP 的区别", "vector")
            self.assertEqual(result["title"], "UDP 和 TCP 的区别？")
            self.assertIsNotNone(result["vector"])
            self.assertIsNone(result["bm25"])
            # 第一次：1 次题目批量编码 + 1 次查询编码
            self.assertEqual(len(fake.calls), 2)
            self.assertEqual(len(fake.calls[0]), 3)
            # 第二次命中缓存：不再重算题目向量，只编码查询
            result2 = rag.retrieve(1, SAMPLE, "UDP 和 TCP 的区别", "vector")
            self.assertEqual(result2["title"], "UDP 和 TCP 的区别？")
            self.assertEqual(len(fake.calls), 3)
            self.assertEqual(len(fake.calls[-1]), 1)
        with db.db() as conn:
            row = conn.execute("SELECT * FROM summary_rag_index WHERE summary_id = 1").fetchone()
            self.assertEqual(row["count"], 3)
            self.assertEqual(row["model"], rag.MODEL_KEY)

    def test_hybrid_uses_both_signals(self):
        mapping = {
            # 题目向量：TCP 题在向量上最不相关，HTTP 题最相关
            "TCP 三次握手是什么": [0.0, 0.0, 0.0, 1.0],
            "UDP 和 TCP 的区别": [0.0, 0.0, 1.0, 0.0],
            "HTTP 和 HTTPS 的区别": [1.0, 0.0, 0.0, 0.0],
            # 查询向量指向 HTTP 题（长 key 优先匹配题目正文，查询只命中这条）
            "TCP 三次握手": [1.0, 0.0, 0.0, 0.0],
        }
        fake = fake_vectors(mapping)
        with patch.object(rag, "embed_texts", fake):
            # 关键词一路首选 TCP 三次握手；向量一路首选 HTTP 和 HTTPS
            kw = rag.retrieve(1, SAMPLE, "TCP 三次握手", "keyword")
            vec = rag.retrieve(1, SAMPLE, "TCP 三次握手", "vector")
            hybrid = rag.retrieve(1, SAMPLE, "TCP 三次握手", "hybrid")
        self.assertEqual(kw["title"], "TCP 三次握手是什么？")
        self.assertEqual(vec["title"], "HTTP 和 HTTPS 的区别？")
        self.assertEqual(hybrid["mode_label"], "混合召回")
        self.assertIsNotNone(hybrid["bm25"])
        self.assertIsNotNone(hybrid["vector"])
        # 向量第一是 HTTP 题，但 TCP 题在 BM25 第一、向量第二，RRF 综合更稳，混合召回取 TCP
        self.assertEqual(hybrid["title"], "TCP 三次握手是什么？")

    def test_vector_error_is_raised_as_rag_error(self):
        def broken(texts):
            raise rag.RagError("本地 bge-m3 模型未就绪")

        with patch.object(rag, "embed_texts", broken):
            with self.assertRaises(rag.RagError):
                rag.retrieve(1, SAMPLE, "TCP 三次握手", "vector")

    def test_content_change_invalidates_vector_cache(self):
        fake = fake_vectors({"TCP 三次握手": [1.0, 0.0, 0.0, 0.0]})
        with patch.object(rag, "embed_texts", fake):
            rag.retrieve(1, SAMPLE, "TCP 三次握手", "vector")
            changed = SAMPLE + "\n### 新增题目？\n\n新增内容。\n"
            rag.retrieve(1, changed, "TCP 三次握手", "vector")
        self.assertEqual(len(fake.calls), 4)   # 两次都是：题目编码 + 查询编码
        self.assertEqual(len(fake.calls[2]), 4)  # 新内容多了一个题目，重算整篇


class TokenCacheTest(unittest.TestCase):
    """分词结果落盘缓存：进程重启后直接读盘，不再重新切整篇正文。"""

    CONTENT = ("# 缓存笔记\n\n## 缓存章节\n\n### 题目甲是什么？\n\n甲题目的正文内容。\n\n"
               "### 题目乙有什么区别？\n\n乙题目的正文内容。\n")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = patch.object(db, "DB_PATH", Path(self.tmp.name) / "test.db")
        self.patch.start()
        rag._TOKEN_CACHE = None
        rag._TOKEN_DIRTY = False
        rag._CACHE.clear()
        rag._CACHE_ORDER.clear()

    def tearDown(self):
        rag._TOKEN_CACHE = None
        rag._TOKEN_DIRTY = False
        rag._CACHE.clear()
        rag._CACHE_ORDER.clear()
        self.patch.stop()
        self.tmp.cleanup()

    def test_tokens_persist_to_disk_and_reused_without_retokenize(self):
        units, index = rag.analyze(self.CONTENT)
        self.assertEqual([u["title"] for u in units], ["题目甲是什么？", "题目乙有什么区别？"])
        cache_path = rag._token_cache_path()
        self.assertTrue(cache_path.exists())
        self.assertEqual(cache_path.parent.parent, Path(self.tmp.name))
        expected = index.scores(rag.tokenize("题目甲是什么"))

        # 模拟进程重启：清掉内存缓存，切词函数一旦被调用就失败；应命中磁盘缓存重建
        rag._TOKEN_CACHE = None
        rag._TOKEN_DIRTY = False
        rag._CACHE.clear()
        rag._CACHE_ORDER.clear()
        with patch.object(rag, "tokenize", side_effect=AssertionError("不应重新切词")):
            units2, index2 = rag.analyze(self.CONTENT)
        self.assertEqual([u["title"] for u in units2], ["题目甲是什么？", "题目乙有什么区别？"])
        self.assertEqual(index2.scores(rag.tokenize("题目甲是什么")), expected)

    def test_changed_content_gets_new_cache_entry(self):
        rag.analyze(self.CONTENT)
        changed = self.CONTENT.replace("乙题目的正文内容", "乙题目改过的正文内容")
        rag.analyze(changed)
        entries = rag._load_token_cache()
        self.assertEqual(len(entries), 2)
        self.assertIn(rag._content_hash(self.CONTENT), entries)
        self.assertIn(rag._content_hash(changed), entries)
        # 再次读盘也能拿到两条
        rag._TOKEN_CACHE = None
        self.assertEqual(len(rag._load_token_cache()), 2)


if __name__ == "__main__":
    unittest.main()
