import unittest

from app.render import detach_list_blocks, render_md


class DetachListBlocksTest(unittest.TestCase):
    """列表块后面顶格写的正文要单独成段，不被吞进最后一条列表项。"""

    def test_plain_line_after_list_starts_new_paragraph(self):
        src = "用过的工具有：\n- Claude Code\n- qoder\n等，我我我\n我"
        html = str(render_md(src))
        self.assertEqual(html.count("<ul>"), 1)
        self.assertEqual(html.count("<li>"), 2)
        # 列表在 qoder 那条结束，后面的文字落在列表外的段落里
        self.assertNotIn("等，我我我", html.split("</ul>")[0])
        tail = html.split("</ul>")[1]
        self.assertIn("等，我我我", tail)
        self.assertIn("<p>", tail)

    def test_indented_line_stays_inside_list_item(self):
        src = "- 第一条\n  续行说明\n- 第二条"
        html = str(render_md(src))
        self.assertEqual(html.count("<li>"), 2)
        self.assertIn("续行说明</li>", html)

    def test_blank_line_separated_text_unchanged(self):
        src = "- 第一条\n\n另起一段"
        self.assertEqual(detach_list_blocks(src), src)

    def test_fenced_code_is_untouched(self):
        src = "```\n- 这不是列表\n紧跟一行\n```"
        self.assertEqual(detach_list_blocks(src), src)

    def test_block_level_line_does_not_get_blank_line(self):
        src = "- 第一条\n> 引用"
        self.assertEqual(detach_list_blocks(src), src)

    def test_ordered_list_also_detached(self):
        src = "1. 第一步\n2. 第二步\n以上是全部步骤"
        out = detach_list_blocks(src)
        self.assertIn("2. 第二步\n\n以上是全部步骤", out)

    def test_nested_list_then_text(self):
        src = "- 外层\n  - 内层\n外层之后的正文"
        out = detach_list_blocks(src)
        self.assertIn("  - 内层\n\n外层之后的正文", out)


if __name__ == "__main__":
    unittest.main()
