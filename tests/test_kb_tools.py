import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.ai import kb_tools as tools


def folder_source(sid, name, path):
    return {"id": sid, "name": name, "source_type": "folder", "uri": str(path),
            "content": ""}


def text_source(sid, name, content, kind="pdf"):
    return {"id": sid, "name": name, "source_type": kind, "uri": "https://example.com",
            "content": content}


class KbToolsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "repo"
        (self.root / "src").mkdir(parents=True)
        (self.root / "src" / "dict.c").write_text(
            "int dictRehash(dict *d, int n) {\n"
            "    /* rehash one bucket */\n"
            "    return 0;\n"
            "}\n", encoding="utf-8")
        (self.root / "src" / "util.h").write_text("#define REHASH_OK 1\n", encoding="utf-8")
        (self.root / "README.md").write_text("rehash 说明\n", encoding="utf-8")
        (self.root / "bin.dat").write_bytes(b"\x00\x01rehash")
        (self.root / "node_modules").mkdir()
        (self.root / "node_modules" / "dep.js").write_text("rehash()\n", encoding="utf-8")
        self.repo = folder_source(1, "redis", self.root)
        self.doc = text_source(2, "缓存笔记", "第一行\nrehash 是渐进式的\n第三行\n", "url")
        self.sources = [self.repo, self.doc]

    def tearDown(self):
        self.tmp.cleanup()

    def test_resolve_source(self):
        self.assertEqual(tools.resolve_source(self.sources, "1")["name"], "redis")
        self.assertEqual(tools.resolve_source(self.sources, "redis")["name"], "redis")
        self.assertEqual(tools.resolve_source(self.sources, "缓存")["name"], "缓存笔记")
        self.assertIsNone(tools.resolve_source(self.sources, ""))
        with self.assertRaises(tools.ToolError):
            tools.resolve_source(self.sources, "不存在")

    def test_grep_lists_files_with_counts(self):
        result = tools.grep(self.sources, "(?i)rehash")
        lines = result["text"].splitlines()
        self.assertIn("redis/src/dict.c (2 处)", lines)
        self.assertIn("redis/src/util.h (1 处)", lines)
        # 文件夹来源里跳过二进制与依赖目录
        self.assertNotIn("bin.dat", result["text"])
        self.assertNotIn("node_modules", result["text"])
        # 文本来源按「名称 · L行号」标注
        self.assertIn("缓存笔记 · L2: rehash 是渐进式的", lines)

    def test_grep_content_mode_and_source_filter(self):
        result = tools.grep(self.sources, "dictRehash", mode="content")
        self.assertIn("redis/src/dict.c:1: int dictRehash(dict *d, int n) {", result["text"])

        only_doc = tools.grep(self.sources, "(?i)rehash", source="缓存笔记")
        self.assertIn("缓存笔记 · L2", only_doc["text"])
        self.assertNotIn("dict.c", only_doc["text"])

    def test_grep_glob_only_affects_folder(self):
        result = tools.grep(self.sources, "(?i)rehash", glob="*.h")
        self.assertIn("redis/src/util.h", result["text"])
        self.assertNotIn("dict.c", result["text"])

    def test_grep_invalid_regex(self):
        with self.assertRaises(tools.ToolError):
            tools.grep(self.sources, "([")

    def test_grep_anchors_match_lines_in_source_and_tests(self):
        source = tools.grep(self.sources, r"^    return 0;$", source="1", mode="content")
        self.assertIn("redis/src/dict.c:3: return 0;", source["text"])
        (self.root / "tests").mkdir()
        (self.root / "tests" / "expire.tcl").write_text(
            "# test setup\nset foo bar KEEPTTL\n", encoding="utf-8")
        pattern = r"^set .* KEEPTTL$"
        content = tools.grep(self.sources, pattern, source="1", glob=r"tests\*.tcl", mode="content")
        self.assertIn("redis/tests/expire.tcl:2: set foo bar KEEPTTL", content["text"])
        self.assertFalse(content["truncated"])
        files = tools.grep(self.sources, pattern, source="1", glob="tests/*.tcl")
        self.assertIn("redis/tests/expire.tcl (1 处)", files["text"])

    def test_grep_reports_incomplete_search_even_without_matches(self):
        with patch.object(tools, "MAX_SCAN_FILES", 1):
            result = tools.grep(self.sources, "dictRehash", source="redis", mode="content")
        self.assertEqual(result["hit_count"], 0)
        self.assertTrue(result["truncated"])
        self.assertIn("扫描或结果受限", result["text"])

    def test_list_files_respects_source_and_lists_one_level(self):
        root = tools.run_tool(self.sources, "list_files", {"source": "1"})
        self.assertIn("src/", root["text"].splitlines())
        self.assertNotIn("dict.c", root["text"])
        self.assertNotIn("node_modules", root["text"])
        listing = tools.list_files(self.sources, "redis", "src")
        self.assertIn("dict.c", listing["text"].splitlines())
        with self.assertRaises(tools.ToolError):
            tools.list_files(self.sources, "redis", "..")
        with self.assertRaises(tools.ToolError):
            tools.list_files(self.sources, "缓存笔记")

    def test_read_folder_file_numbers_lines(self):
        result = tools.read(self.sources, "redis", "src/dict.c", 1, 2)
        self.assertIn("redis/src/dict.c 第 1-2 行 / 共 4 行", result["text"])
        self.assertIn("    1→ int dictRehash", result["text"])
        self.assertTrue(result["truncated"])

    def test_read_text_source_without_path(self):
        result = tools.read(self.sources, "缓存笔记", start=2, end=2)
        self.assertIn("缓存笔记（url，已解析全文）", result["text"])
        self.assertIn("    2→ rehash 是渐进式的", result["text"])

    def test_read_requires_path_for_folder(self):
        with self.assertRaises(tools.ToolError):
            tools.read(self.sources, "redis")

    def test_read_blocks_path_escape(self):
        with self.assertRaises(tools.ToolError) as ctx:
            tools.read(self.sources, "redis", "../../secret.txt")
        self.assertIn("超出该来源目录", str(ctx.exception))

    def test_dead_folder_reports_clearly(self):
        gone = folder_source(9, "旧仓库", Path(self.tmp.name) / "gone")
        result = tools.grep([gone], "anything")
        self.assertIn("目录不存在", result["text"])

    def test_empty_kb_and_unknown_tool(self):
        with self.assertRaises(tools.ToolError):
            tools.run_tool([], "grep", {"pattern": "x"})
        with self.assertRaises(tools.ToolError):
            tools.run_tool(self.sources, "write", {"path": "x"})

    def test_clip_marks_truncation(self):
        text, cut = tools.clip("x" * 100, limit=10)
        self.assertTrue(cut)
        self.assertLess(len(text), 130)


if __name__ == "__main__":
    unittest.main()
