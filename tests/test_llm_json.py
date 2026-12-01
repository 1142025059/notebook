import unittest

from app.ai.llm import AIError, extract_json_array, extract_json_object


class LenientJsonTest(unittest.TestCase):
    """模型常把 LaTeX 直接写进 JSON 字符串（\\log、\\times、\\%），导致解析失败或内容被吃掉。"""

    def test_invalid_escape_latex(self):
        raw = r'{"standard_answer": "跳表查找是 $O(\log N)$，不是 $O(n)$。"}'
        self.assertEqual(extract_json_object(raw)["standard_answer"],
                         r"跳表查找是 $O(\log N)$，不是 $O(n)$。")

    def test_percent_escape(self):
        raw = r'{"comment": "命中率 80\% 左右。"}'
        self.assertEqual(extract_json_object(raw)["comment"], r"命中率 80\% 左右。")

    def test_latex_command_colliding_with_valid_escape(self):
        # \times 会被 json 当成 \t + "imes"，必须按 LaTeX 保留
        raw = r'{"comment": "耗时 \times 2，误差 \neq 0，见 \textbf{下文}"}'
        self.assertEqual(extract_json_object(raw)["comment"],
                         r"耗时 \times 2，误差 \neq 0，见 \textbf{下文}")

    def test_unicode_without_four_hex_digits(self):
        raw = r'{"point": "使用 \underline 强调"}'
        self.assertEqual(extract_json_object(raw)["point"], r"使用 \underline 强调")

    def test_valid_escapes_keep_meaning(self):
        raw = '{"text": "换行\\n制表\\t引号\\"反斜杠\\\\中文\\u4e2d"}'
        self.assertEqual(extract_json_object(raw)["text"],
                         "换行\n制表\t引号\"反斜杠\\中文中")

    def test_plain_newline_still_newline(self):
        # 单独 \n 不能因为宽容处理就被当成 LaTeX 命令
        raw = r'{"comment": "第一行\n第二行"}'
        self.assertEqual(extract_json_object(raw)["comment"], "第一行\n第二行")

    def test_raw_newline_inside_string(self):
        raw = '{"comment": "第一行\n第二行"}'
        self.assertEqual(extract_json_object(raw)["comment"], "第一行\n第二行")

    def test_wrapped_in_fence_and_chatter(self):
        raw = '好的，结果如下：\n```json\n{"a": 1}\n```\n'
        self.assertEqual(extract_json_object(raw), {"a": 1})

    def test_array_with_latex(self):
        raw = r'[{"title": "如何理解 O(\log n) 的复杂度？"}]'
        self.assertEqual(extract_json_array(raw)[0]["title"],
                         r"如何理解 O(\log n) 的复杂度？")

    def test_still_raises_on_broken_json(self):
        with self.assertRaises(AIError):
            extract_json_object('{"a": "没有闭合')
        with self.assertRaises(AIError):
            extract_json_object("没有 JSON")


if __name__ == "__main__":
    unittest.main()
