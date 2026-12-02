import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.ai import code_agent
from app.ai.code_agent import AgentError


def fake_turns(turns, captured):
    """按预设轮次伪造 chat_tools_stream：每轮返回 (文本增量, tool_calls)。"""
    def fake(messages, cfgs, tools, timeout=180, usage_out=None, used_out=None):
        captured.append({
            "messages": [dict(m) for m in messages],
            "tools": list(tools),
        })
        turn = turns.pop(0)

        def gen():
            for piece in turn.get("text", []):
                yield piece
            return {
                "content": "".join(turn.get("text", [])),
                "tool_calls": turn.get("calls", []),
                "usage": turn.get("usage", {"prompt_tokens": 10, "completion_tokens": 5}),
            }

        if used_out is not None:
            used_out.update({"base_url": "http://fake", "model": "fake-model"})
        return gen()

    return fake


def drive(root, turns, question="rehash 是怎么实现的？", history=None, captured=None):
    """跑完一轮 Agent，返回 (事件列表, 结果)。"""
    captured = captured if captured is not None else []
    turns = list(turns)
    with patch.object(code_agent.llm, "chat_tools_stream", fake_turns(turns, captured)), \
            patch.object(code_agent.llm, "load_active_prompt", return_value="你是源码助手"):
        gen = code_agent.run(root, history or [], question, [("http://fake", "k", "m")])
        events = []
        while True:
            try:
                events.append(next(gen))
            except StopIteration as stop:
                return events, stop.value


class AgentLoopTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "src").mkdir()
        (self.root / "src" / "dict.c").write_text(
            "int dictRehash(dict *d, int n) {\n    return 0;\n}\n", encoding="utf-8")
        (self.root / "README.md").write_text("说明\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_grep_then_read_then_answer(self):
        turns = [
            {"text": ["我先查一下。\n"], "calls": [
                {"id": "c1", "name": "grep", "arguments": json.dumps({"pattern": "dictRehash"})}
            ]},
            {"calls": [
                {"id": "c2", "name": "read",
                 "arguments": json.dumps({"path": "src/dict.c", "start": 1, "end": 3})}
            ]},
            {"text": ["在 ", "`src/dict.c:1` ", "实现。"]},
        ]
        events, result = drive(self.root, turns)

        texts = "".join(payload for kind, payload in events if kind == "text")
        self.assertIn("src/dict.c:1", texts)
        self.assertEqual(result["answer"], texts)
        self.assertEqual([s["tool"] for s in result["steps"]], ["grep", "read"])
        self.assertTrue(all(s["ok"] for s in result["steps"]))
        self.assertEqual(result["usage"], {"prompt_tokens": 30, "completion_tokens": 15})

        kinds = [kind for kind, _ in events]
        self.assertEqual(kinds[:4], ["text", "step", "tool", "step"])

    def test_tool_result_is_fed_back_with_matching_id(self):
        turns = [
            {"calls": [{"id": "c1", "name": "grep",
                        "arguments": json.dumps({"pattern": "dictRehash"})}]},
            {"text": ["好了"]},
        ]
        captured = []
        drive(self.root, turns, captured=captured)

        second = captured[1]["messages"]
        assistant = [m for m in second if m.get("tool_calls")]
        self.assertEqual(len(assistant), 1)
        self.assertEqual(assistant[0]["tool_calls"][0]["id"], "c1")
        tool_msg = [m for m in second if m.get("role") == "tool"]
        self.assertEqual(len(tool_msg), 1)
        self.assertEqual(tool_msg[0]["tool_call_id"], "c1")
        self.assertIn("src/dict.c", tool_msg[0]["content"])
        # 最终轮不再带工具定义之外的变化：答案轮仍是带工具请求（由模型自行收尾）
        self.assertTrue(captured[1]["tools"])

    def test_missing_id_is_synthesized(self):
        turns = [
            {"calls": [{"name": "grep", "arguments": json.dumps({"pattern": "dictRehash"})}]},
            {"text": ["好"]},
        ]
        captured = []
        drive(self.root, turns, captured=captured)
        assistant = [m for m in captured[1]["messages"] if m.get("tool_calls")][0]
        tool_msg = [m for m in captured[1]["messages"] if m.get("role") == "tool"][0]
        self.assertTrue(assistant["tool_calls"][0]["id"])
        self.assertEqual(assistant["tool_calls"][0]["id"], tool_msg["tool_call_id"])

    def test_duplicate_call_is_not_re_executed(self):
        call = {"name": "grep", "arguments": json.dumps({"pattern": "dictRehash"})}
        turns = [
            {"calls": [dict(call, id="a")]},
            {"calls": [dict(call, id="b")]},
            {"text": ["结论"]},
        ]
        _, result = drive(self.root, turns)
        self.assertEqual(len(result["steps"]), 2)
        self.assertIn("完全相同", result["steps"][1]["result"])

    def test_bad_arguments_and_unknown_tool_are_fed_back(self):
        turns = [
            {"calls": [
                {"id": "x", "name": "grep", "arguments": "not-json"},
                {"id": "y", "name": "shell", "arguments": "{}"},
            ]},
            {"text": ["换个方式说"]},
        ]
        _, result = drive(self.root, turns)
        self.assertFalse(result["steps"][0]["ok"])
        self.assertIn("不是合法 JSON", result["steps"][0]["result"])
        self.assertFalse(result["steps"][1]["ok"])
        self.assertIn("未知工具", result["steps"][1]["result"])

    def test_path_escape_is_refused_but_run_continues(self):
        turns = [
            {"calls": [{"id": "x", "name": "read", "arguments": json.dumps({"path": "../x.txt"})}]},
            {"text": ["越界了"]},
        ]
        _, result = drive(self.root, turns)
        self.assertFalse(result["steps"][0]["ok"])
        self.assertIn("超出工作空间", result["steps"][0]["result"])

    def test_force_final_answer_after_max_steps(self):
        call = {"name": "grep", "arguments": json.dumps({"pattern": "dictRehash"})}

        def endless(messages, cfgs, tools, timeout=180, usage_out=None, used_out=None):
            captured.append({"messages": [dict(m) for m in messages], "tools": list(tools)})
            only_one = {"pattern": "ds_" + str(len(captured))}
            call_now = dict(call, id="c%d" % len(captured),
                            arguments=json.dumps(only_one))

            def gen():
                if not tools:
                    yield "收尾回答"
                    return {"content": "收尾回答", "tool_calls": [],
                            "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
                return {"content": "", "tool_calls": [call_now],
                        "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
            return gen()

        captured = []
        with patch.object(code_agent.llm, "chat_tools_stream", endless), \
                patch.object(code_agent.llm, "load_active_prompt", return_value="p"):
            gen = code_agent.run(self.root, [], "问题", [("http://fake", "k", "m")])
            while True:
                try:
                    next(gen)
                except StopIteration as stop:
                    result = stop.value
                    break

        self.assertEqual(result["answer"], "收尾回答")
        self.assertTrue(result["truncated"])
        self.assertEqual(len(result["steps"]), code_agent.MAX_STEPS)
        # 最后一轮请求不带工具，且追加了明确的收尾要求
        self.assertEqual(captured[-1]["tools"], [])
        self.assertIn("工具调用次数已到上限", captured[-1]["messages"][-1]["content"])

    def test_empty_answer_raises(self):
        with self.assertRaises(AgentError):
            drive(self.root, [{"text": []}])

    def test_missing_workspace_raises(self):
        with self.assertRaises(AgentError):
            drive(self.root / "不存在", [{"text": ["x"]}])

    def test_history_is_trimmed_and_text_only(self):
        rows = [{"role": "user", "content": "旧问题"},
                {"role": "assistant", "content": "旧回答"}]
        captured = []
        drive(self.root, [{"text": ["新回答"]}], history=code_agent.prepare_history(rows, 0),
              captured=captured)
        msgs = captured[0]["messages"]
        self.assertEqual([m["role"] for m in msgs], ["system", "user", "assistant", "user"])
        self.assertEqual(msgs[1]["content"], "旧问题")
        self.assertIn("本会话的工作空间", msgs[0]["content"])


if __name__ == "__main__":
    unittest.main()
