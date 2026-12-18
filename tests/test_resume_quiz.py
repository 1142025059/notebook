import json
import unittest
from unittest.mock import patch

from app.ai import resume_quiz


class ParseReplyTest(unittest.TestCase):
    def test_long_say_is_not_truncated(self):
        """say 是回答正文，再长也不能截断（知识问答 / 总结问答复用本模块）。"""
        long_say = "开头" + "字" * 3000 + "结尾"
        raw = json.dumps(
            {"say": long_say, "question": "题干" * 1500, "done": False},
            ensure_ascii=False,
        )
        reply = resume_quiz.parse_reply(raw)
        self.assertEqual(reply["say"], long_say)
        # 题干是要沉淀进题库的短问句，仍保留长度上限
        self.assertEqual(len(reply["question"]), resume_quiz.MAX_QUESTION_CHARS)


def fake_stream(raw_chunks):
    def fake(messages, cfgs, **kwargs):
        for chunk in raw_chunks:
            yield chunk

    return fake


def run_turn(raw_chunks):
    """跑完一轮 stream_turn，返回 (流式增量列表, 最终回复)。"""
    with patch.object(resume_quiz, "chat_messages_stream", fake_stream(raw_chunks)):
        gen = resume_quiz.stream_turn([], [("http://x", "k", "m")])
        streamed = []
        while True:
            try:
                kind, text = next(gen)
            except StopIteration as st:
                return streamed, st.value
            if kind == "say":
                streamed.append(text)


class StreamTurnTest(unittest.TestCase):
    def test_long_say_streams_and_returns_full_text(self):
        long_say = ("HTTPS 回答" + "内容" * 1500
                    + "一句话总结：**HTTPS 是安全下限，不是万能药。**")
        raw = json.dumps(
            {"say": long_say, "question": "", "done": False}, ensure_ascii=False
        )
        chunks = [raw[i:i + 100] for i in range(0, len(raw), 100)]
        streamed, reply = run_turn(chunks)
        self.assertFalse(reply["drifted"])
        self.assertEqual(reply["say"], long_say)
        self.assertEqual("".join(streamed), long_say)

    def test_drift_fallback_keeps_long_plain_text(self):
        plain = "模型漂移成纯文本" + "长" * 2500 + "结尾完整"
        streamed, reply = run_turn([plain[:500], plain[500:]])
        self.assertTrue(reply["drifted"])
        self.assertEqual(reply["say"], plain)
        self.assertEqual("".join(streamed), "")


if __name__ == "__main__":
    unittest.main()
