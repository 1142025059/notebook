import tempfile
import unittest
from pathlib import Path

from app.ai import code_tools as tools


class WorkspaceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "src").mkdir()
        (self.root / "src" / "dict.c").write_text(
            "int dictRehash(dict *d, int n) {\n"
            "    /* rehash one bucket */\n"
            "    return 0;\n"
            "}\n",
            encoding="utf-8",
        )
        (self.root / "src" / "util.h").write_text("#define REHASH_OK 1\n", encoding="utf-8")
        (self.root / "README.md").write_text("rehash 说明\n", encoding="utf-8")
        (self.root / "bin.dat").write_bytes(b"\x00\x01\x02rehash")
        (self.root / "node_modules").mkdir()
        (self.root / "node_modules" / "dep.js").write_text("rehash()\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_workspace_root_requires_directory(self):
        self.assertEqual(tools.workspace_root(self.root), self.root.resolve())
        with self.assertRaises(tools.ToolError):
            tools.workspace_root("")
        with self.assertRaises(tools.ToolError):
            tools.workspace_root(self.root / "不存在")

    def test_safe_path_blocks_escape(self):
        self.assertEqual(tools.safe_path(self.root, "src/dict.c").name, "dict.c")
        for bad in ("../outside.txt", "src/../../etc/passwd"):
            with self.assertRaises(tools.ToolError):
                tools.safe_path(self.root, bad)

    def test_grep_files_mode_counts_per_file(self):
        result = tools.grep(self.root, "(?i)rehash")
        self.assertTrue(result["ok"])
        lines = result["text"].splitlines()
        self.assertIn("src/dict.c (2 处)", lines)
        self.assertIn("src/util.h (1 处)", lines)
        # 二进制与 node_modules 里的内容不出现
        self.assertNotIn("bin.dat", result["text"])
        self.assertNotIn("node_modules", result["text"])

    def test_grep_content_mode_reports_line_numbers(self):
        result = tools.grep(self.root, "dictRehash", mode="content")
        self.assertIn("src/dict.c:1: int dictRehash(dict *d, int n) {", result["text"])

    def test_grep_glob_filter(self):
        result = tools.grep(self.root, "(?i)rehash", glob="*.h")
        self.assertIn("src/util.h", result["text"])
        self.assertNotIn("dict.c", result["text"])
        # 带斜杠的 glob 按相对路径匹配
        result = tools.grep(self.root, "(?i)rehash", glob="src/*")
        self.assertIn("src/dict.c", result["text"])
        self.assertNotIn("README.md", result["text"])

    def test_grep_invalid_regex_is_tool_error(self):
        with self.assertRaises(tools.ToolError):
            tools.grep(self.root, "([")

    def test_grep_no_hit_message(self):
        result = tools.grep(self.root, "never_exists_zzz")
        self.assertEqual(result["hit_count"], 0)
        self.assertIn("没有命中", result["text"])

    def test_read_numbers_lines_and_pages(self):
        result = tools.read_lines(self.root, "src/dict.c", 1, 2)
        self.assertIn("第 1-2 行 / 共 4 行", result["text"])
        self.assertIn("    1→ int dictRehash", result["text"])
        self.assertTrue(result["truncated"])

    def test_read_rejects_binary_and_dirs(self):
        with self.assertRaises(tools.ToolError):
            tools.read_lines(self.root, "bin.dat")
        with self.assertRaises(tools.ToolError):
            tools.read_lines(self.root, "src")

    def test_run_tool_dispatch(self):
        result = tools.run_tool(self.root, "read", {"path": "README.md"})
        self.assertIn("rehash 说明", result["text"])
        with self.assertRaises(tools.ToolError):
            tools.run_tool(self.root, "write", {"path": "README.md"})

    def test_clip_marks_truncation(self):
        text, cut = tools.clip("x" * 100, limit=10)
        self.assertTrue(cut)
        self.assertLess(len(text), 120)


if __name__ == "__main__":
    unittest.main()
