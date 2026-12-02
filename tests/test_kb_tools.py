import re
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

    def test_context_arguments_are_validated(self):
        for bad in (4, -1, "abc", True):
            with self.assertRaises(tools.ToolError):
                tools.grep(self.sources, "rehash", mode="content", context=bad)
        # 模型偶尔把整数发成字符串：能收敛就收敛，别白白浪费一轮
        result = tools.grep(self.sources, "rehash", mode="content", context="2")
        self.assertTrue(result["text"].splitlines()[0].startswith("命中 "))

    def test_stream_scan_guard_for_deep_start(self):
        """起始行在几十 MB 之后时，流式扫读要有上限，不能一路读到底。"""
        big = self.root / "big.log"
        big.write_text("\n".join("line %d" % i for i in range(2000)), encoding="utf-8")
        with patch.object(tools, "MAX_FILE_BYTES", 1024), \
                patch.object(tools, "MAX_STREAM_CHARS", 200):
            with self.assertRaises(tools.ToolError) as ctx:
                tools.read(self.sources, "redis", "big.log", start=1500, end=1500)
        self.assertIn("grep", str(ctx.exception))

    def test_read_around_on_long_anchor_line_stays_visible(self):
        """锚点行本身超长时（必被截断），锚点仍要出现，并给出字符级续读位置。"""
        (self.root / "long.c").write_text("pre\n" + "x" * 20000 + "\npost\n", encoding="utf-8")
        page = tools.read(self.sources, "redis", "long.c", around=2)
        body = page["text"].splitlines()[1:]
        self.assertTrue(body and "2→ " in body[0] or any("2→ " in ln for ln in body))
        self.assertEqual(page["next_start"], 2)
        self.assertGreater(page["next_column"], 1)
        self.assertIn("column=", page["text"].splitlines()[0])

    def test_context_keeps_whole_blocks_when_output_is_capped(self):
        """字符上限截断时按整组丢弃，不能把命中行切掉只留上下文。"""
        lines = []
        for i in range(12):
            lines.append("MATCH %d %s" % (i, "y" * 280))
            lines.extend("filler %d-%d %s" % (i, j, "z" * 300) for j in range(8))
        (self.root / "many.c").write_text("\n".join(lines), encoding="utf-8")
        result = tools.grep(self.sources, "^MATCH", mode="content", context=3)
        rows = result["text"].splitlines()[1:]
        self.assertLessEqual(len(result["text"]), tools.MAX_RESULT_CHARS)
        self.assertIn("仅显示前", result["text"])
        self.assertIn("命中 12 条", result["text"])   # 真实命中数照实报，不因截断而变小

        numbers = [int(re.search(r":(\d+): ", row).group(1)) for row in rows]
        self.assertEqual(numbers, sorted(set(numbers)), "行号必须递增且不重复")
        # 展示出来的每一行都是原文某一行的前缀（每行预览最多 300 字），
        # 关键是不能出现「组被切一半」的残缺块：行号必须连续出现在展示集里
        for row, no in zip(rows, numbers):
            shown_text = row.split(": ", 1)[1]
            self.assertLessEqual(len(shown_text), 300)
            self.assertTrue(lines[no - 1].startswith(shown_text), (no, shown_text[:40]))
        marks = [int(re.search(r":(\d+): ", row).group(1))
                 for row in rows if row.startswith("> ")]
        self.assertEqual(len(marks), result["hit_count"])
        self.assertEqual(marks, [1 + 9 * i for i in range(len(marks))][:len(marks)])
        # 保留下来的命中，其前后 3 行也必须在（首尾按文件边界裁）
        shown = set(numbers)
        for hit in marks:
            for j in range(max(1, hit - 3), min(len(lines), hit + 3) + 1):
                self.assertIn(j, shown)

    def test_context_merges_windows_counts_only_hits_and_marks_matches(self):
        for source in [self.repo, self.doc]:
            content = "first\nhit A\nmiddle\nhit B\nlast"
            if source is self.repo:
                (self.root / "a.c").write_text(content, encoding="utf-8")
            else:
                source["content"] = content
            result = tools.run_tool([source], "grep", {
                "pattern": "^hit", "mode": "content", "context": 2})
            self.assertEqual(result["hit_count"], 2)
            lines = result["text"].splitlines()[1:]
            self.assertEqual([line.split(": ")[-1] for line in lines], content.splitlines())
            self.assertEqual([line.startswith("> ") for line in lines], [False, True, False, True, False])

    def test_context_respects_hit_and_output_limits(self):
        self.doc["content"] = "\n".join(["hit" + "x" * 290] * 45)
        with patch.object(tools, "MAX_RESULT_CHARS", 1500):
            result = tools.grep([self.doc], "hit", mode="content", context=3)
        self.assertTrue(result["truncated"])
        self.assertLessEqual(len(result["text"]), 1500)
        self.assertEqual(result["hit_count"], result["text"].count("\n> "))

    def test_around_keeps_anchor_and_rejects_conflicting_range(self):
        self.doc["content"] = "x" * 10000 + "\nanchor\nafter"
        args = {"source": "缓存笔记", "around": 2}
        result = tools.run_tool(self.sources, "read", args)
        self.assertIn("2→ anchor", result["text"])
        self.assertNotIn("xxxx", result["text"])
        with self.assertRaises(tools.ToolError):
            tools.run_tool(self.sources, "read", dict(args, start=1))

    def test_read_page_resumes_at_first_unseen_line(self):
        lines = ["value " + str(i) + "x" * 80 for i in range(210)]
        self.doc["content"] = "\n".join(lines)
        page = tools.read(self.sources, "缓存笔记", start=1, end=200)
        visible = page["text"].splitlines()[1:]
        resume = len(visible) + 1
        self.assertLess(resume, 200)
        self.assertEqual(page["next_start"], resume)
        self.assertIn(f"续读 start={resume}", page["text"])
        self.assertEqual([v.split("→ ", 1)[1] for v in visible], lines[:resume - 1])
        next_page = tools.read(self.sources, "缓存笔记", start=resume, end=resume)
        self.assertTrue(next_page["text"].endswith(lines[resume - 1]))

    def test_long_line_pagination_and_large_file_boundary(self):
        value = "源码0123456789" * 8500
        path = self.root / "long.c"
        path.write_bytes(("header\r\n" + value + "\r\nend\n").encode("utf-8"))
        for file_limit in [64, tools.MAX_FILE_BYTES]:
            with patch.object(tools, "MAX_FILE_BYTES", file_limit):
                start, column = 2, 1
                pieces = []
                while start == 2:
                    page = tools.read(self.sources, "redis", "long.c", start=start, end=2, column=column)
                    self.assertLessEqual(len(page["text"]), tools.MAX_RESULT_CHARS)
                    pieces.append(page["text"].split("→ ", 1)[1])
                    start, column = page["next_start"], page["next_column"]
                self.assertEqual("".join(pieces), value)
                self.assertEqual(start, 3)
                last = tools.read(self.sources, "redis", "long.c", start=start)
                self.assertTrue(last["text"].endswith("3→ end"))
                self.assertIsNone(last["next_start"])


if __name__ == "__main__":
    unittest.main()
