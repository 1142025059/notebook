import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.ai import knowledge_agent
from app.ai.knowledge_agent import AgentError


def fake_turns(turns, captured):
    """按预设轮次伪造 chat_tools_stream：每轮返回 (文本增量, tool_calls)。"""
    def fake(messages, cfgs, tools, timeout=180, usage_out=None, used_out=None,
                thinking=False):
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


def drive(sources, turns, question="rehash 是怎么实现的？", history=None, captured=None,
          tool_names=None, max_steps=None):
    """跑完一轮 Agent，返回 (事件列表, 结果)。tool_names=None 表示用全部工具。"""
    captured = captured if captured is not None else []
    turns = list(turns)
    with patch.object(knowledge_agent.llm, "chat_tools_stream", fake_turns(turns, captured)), \
            patch.object(knowledge_agent.llm, "load_active_prompt", return_value="你是知识问答助手"):
        gen = knowledge_agent.run(sources, history or [], question,
                                  [("http://fake", "k", "m")], tool_names=tool_names,
                                  max_steps=max_steps)
        events = []
        while True:
            try:
                events.append(next(gen))
            except StopIteration as stop:
                return events, stop.value


class KnowledgeAgentTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "repo"
        (self.root / "src").mkdir(parents=True)
        (self.root / "src" / "dict.c").write_text(
            "int dictRehash(dict *d, int n) {\n    return 0;\n}\n", encoding="utf-8")
        (self.root / "README.md").write_text("说明\n", encoding="utf-8")
        self.sources = [
            {"id": 1, "name": "redis", "source_type": "folder",
             "uri": str(self.root), "content": ""},
            {"id": 2, "name": "缓存笔记", "source_type": "url",
             "uri": "https://example.com", "content": "第一行\nrehash 是渐进式的\n"},
        ]

    def tearDown(self):
        self.tmp.cleanup()

    def test_direct_answer_without_tools(self):
        """不需要查资料时模型不调工具，直接作答——这正是「先判断要不要查」。"""
        events, result = drive(self.sources, [{"text": ["渐进式 rehash 就是……"]}])
        self.assertEqual(result["answer"], "渐进式 rehash 就是……")
        self.assertEqual(result["steps"], [])
        self.assertEqual([k for k, _ in events], ["text"])

    def test_grep_then_read_then_answer(self):
        turns = [
            {"text": ["我查一下。\n"], "calls": [
                {"id": "c1", "name": "grep", "arguments": json.dumps({"pattern": "dictRehash"})}
            ]},
            {"calls": [
                {"id": "c2", "name": "read",
                 "arguments": json.dumps({"source": "redis", "path": "src/dict.c",
                                          "start": 1, "end": 2})}
            ]},
            {"text": ["在 ", "`redis/src/dict.c:1` ", "实现。"]},
        ]
        events, result = drive(self.sources, turns)

        texts = "".join(payload for kind, payload in events if kind == "text")
        self.assertEqual(result["answer"], texts)
        self.assertIn("redis/src/dict.c:1", texts)
        self.assertEqual([s["tool"] for s in result["steps"]], ["grep", "read"])
        self.assertTrue(all(s["ok"] for s in result["steps"]))
        self.assertEqual(result["usage"], {"prompt_tokens": 30, "completion_tokens": 15})
        self.assertEqual([k for k, _ in events][:4], ["text", "step", "tool", "step"])

    def test_parallel_reads_in_one_turn(self):
        """同一轮回复里多个 read：都要执行，结果按调用顺序、用对应 id 回灌。"""
        turns = [
            {"calls": [
                {"id": "c1", "name": "read",
                 "arguments": json.dumps({"source": "redis", "path": "src/dict.c", "around": 1})},
                {"id": "c2", "name": "read",
                 "arguments": json.dumps({"source": "redis", "path": "README.md",
                                          "start": 1, "end": 2})},
            ]},
            {"text": ["好了"]},
        ]
        captured = []
        events, result = drive(self.sources, turns, captured=captured)
        self.assertEqual([s["tool"] for s in result["steps"]], ["read", "read"])
        self.assertTrue(all(s["ok"] for s in result["steps"]))
        tool_msgs = [m for m in captured[1]["messages"] if m["role"] == "tool"]
        self.assertEqual([m["tool_call_id"] for m in tool_msgs], ["c1", "c2"])
        self.assertIn("dictRehash", tool_msgs[0]["content"])
        self.assertIn("说明", tool_msgs[1]["content"])

    def test_brief_args_show_around_and_column(self):
        brief = knowledge_agent._brief_args("read", {"source": "redis", "path": "a.c", "around": 12})
        self.assertIn("第 12 行附近", brief)
        brief = knowledge_agent._brief_args("read", {"source": "redis", "path": "a.c",
                                                     "start": 2, "column": 5})
        self.assertIn("从第 5 字符", brief)
        brief = knowledge_agent._brief_args("grep", {"pattern": "x", "mode": "content", "context": 2})
        self.assertIn("±2 行", brief)

    def test_system_prompt_lists_sources(self):
        captured = []
        drive(self.sources, [{"text": ["好"]}], captured=captured)
        system = captured[0]["messages"][0]["content"]
        self.assertIn("## 当前知识库", system)
        self.assertIn("[文件夹] redis", system)
        self.assertIn("[URL] 缓存笔记", system)
        self.assertIn("你是知识问答助手", system)

    def test_system_prompt_asks_for_a_line_before_each_search(self):
        """界面的时间线靠「说一句 → 调工具」才看得出来：提示词要明确要求。"""
        captured = []
        drive(self.sources, [{"text": ["好"]}], captured=captured)
        system = captured[0]["messages"][0]["content"]
        self.assertIn("## 输出节奏", system)
        self.assertIn("每次发起检索之前", system)

    def test_empty_kb_tells_model_not_to_search(self):
        captured = []
        drive([], [{"text": ["直接答"]}], captured=captured)
        system = captured[0]["messages"][0]["content"]
        self.assertIn("知识库现在是空的", system)

    def test_tool_result_fed_back_with_matching_id(self):
        turns = [
            {"calls": [{"id": "c1", "name": "grep",
                        "arguments": json.dumps({"pattern": "dictRehash"})}]},
            {"text": ["好了"]},
        ]
        captured = []
        drive(self.sources, turns, captured=captured)
        second = captured[1]["messages"]
        assistant = [m for m in second if m.get("tool_calls")][0]
        tool_msg = [m for m in second if m.get("role") == "tool"][0]
        self.assertEqual(assistant["tool_calls"][0]["id"], "c1")
        self.assertEqual(tool_msg["tool_call_id"], "c1")
        self.assertIn("redis/src/dict.c", tool_msg["content"])

    def test_missing_id_is_synthesized(self):
        turns = [
            {"calls": [{"name": "grep", "arguments": json.dumps({"pattern": "dictRehash"})}]},
            {"text": ["好"]},
        ]
        captured = []
        drive(self.sources, turns, captured=captured)
        assistant = [m for m in captured[1]["messages"] if m.get("tool_calls")][0]
        tool_msg = [m for m in captured[1]["messages"] if m.get("role") == "tool"][0]
        self.assertTrue(assistant["tool_calls"][0]["id"])
        self.assertEqual(assistant["tool_calls"][0]["id"], tool_msg["tool_call_id"])

    def test_duplicate_call_is_not_re_executed(self):
        call = {"name": "grep", "arguments": json.dumps({"pattern": "dictRehash"})}
        turns = [{"calls": [dict(call, id="a")]},
                 {"calls": [dict(call, id="b")]},
                 {"text": ["结论"]}]
        _, result = drive(self.sources, turns)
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
        _, result = drive(self.sources, turns)
        self.assertFalse(result["steps"][0]["ok"])
        self.assertIn("不是合法 JSON", result["steps"][0]["result"])
        self.assertFalse(result["steps"][1]["ok"])
        self.assertIn("未知工具", result["steps"][1]["result"])

    def test_path_escape_is_refused_but_run_continues(self):
        turns = [
            {"calls": [{"id": "x", "name": "read",
                        "arguments": json.dumps({"source": "redis", "path": "../x.txt"})}]},
            {"text": ["越界了"]},
        ]
        _, result = drive(self.sources, turns)
        self.assertFalse(result["steps"][0]["ok"])
        self.assertIn("超出该来源目录", result["steps"][0]["result"])

    def test_unknown_source_is_fed_back(self):
        turns = [
            {"calls": [{"id": "x", "name": "grep",
                        "arguments": json.dumps({"pattern": "x", "source": "不存在的库"})}]},
            {"text": ["没这个来源"]},
        ]
        _, result = drive(self.sources, turns)
        self.assertFalse(result["steps"][0]["ok"])
        self.assertIn("找不到来源", result["steps"][0]["result"])

    def test_force_final_answer_after_max_steps(self):
        def endless(messages, cfgs, tools, timeout=180, usage_out=None, used_out=None,
                thinking=False):
            captured.append({"messages": [dict(m) for m in messages], "tools": list(tools)})
            n = len(captured)
            call_now = {"id": f"c{n}", "name": "grep",
                        "arguments": json.dumps({"pattern": f"pattern_{n}"})}

            def gen():
                if not tools:
                    yield "收尾回答"
                    return {"content": "收尾回答", "tool_calls": [],
                            "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
                return {"content": "", "tool_calls": [call_now],
                        "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
            return gen()

        captured = []
        with patch.object(knowledge_agent.llm, "chat_tools_stream", endless), \
                patch.object(knowledge_agent.llm, "load_active_prompt", return_value="p"):
            gen = knowledge_agent.run(self.sources, [], "问题", [("http://fake", "k", "m")])
            while True:
                try:
                    next(gen)
                except StopIteration as stop:
                    result = stop.value
                    break

        self.assertEqual(result["answer"], "收尾回答")
        self.assertTrue(result["truncated"])
        self.assertEqual(len(result["steps"]), knowledge_agent.MAX_STEPS)
        self.assertEqual(captured[-1]["tools"], [])
        self.assertIn("工具调用次数已到上限", captured[-1]["messages"][-1]["content"])

    def test_configurable_max_steps(self):
        """轮数上限来自配置：给 2 就只跑 2 轮，然后强制收尾作答。"""
        captured = []

        def endless(messages, cfgs, tools, timeout=180, usage_out=None, used_out=None,
                thinking=False):
            captured.append({"tools": list(tools),
                             "last": messages[-1].get("content", "")})
            n = len(captured)

            def gen():
                if not tools:
                    yield "收尾回答"
                    return {"content": "收尾回答", "tool_calls": [],
                            "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
                return {"content": "", "tool_calls": [
                    {"id": f"c{n}", "name": "grep",
                     "arguments": json.dumps({"pattern": f"p{n}"})}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
            return gen()

        with patch.object(knowledge_agent.llm, "chat_tools_stream", endless), \
                patch.object(knowledge_agent.llm, "load_active_prompt", return_value="p"):
            gen = knowledge_agent.run(self.sources, [], "问题", [("http://fake", "k", "m")],
                                      max_steps=2)
            while True:
                try:
                    next(gen)
                except StopIteration as stop:
                    result = stop.value
                    break

        self.assertEqual(len(result["steps"]), 2)
        self.assertTrue(result["truncated"])
        self.assertEqual(captured[-1]["tools"], [])          # 第 3 轮不再给工具
        self.assertIn("工具调用次数已到上限", captured[-1]["last"])

    def test_max_steps_clamped_to_limit(self):
        """配置超出上限时按上限跑，不能被一条配置喂进无限循环。"""
        calls = {"n": 0}

        def endless(messages, cfgs, tools, timeout=180, usage_out=None, used_out=None,
                thinking=False):
            calls["n"] += 1
            n = calls["n"]

            def gen():
                if not tools:
                    yield "收尾"
                    return {"content": "收尾", "tool_calls": [],
                            "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
                return {"content": "", "tool_calls": [
                    {"id": f"c{n}", "name": "grep",
                     "arguments": json.dumps({"pattern": f"p{n}"})}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
            return gen()

        from app.ai.tool_settings import MAX_STEPS_LIMIT
        with patch.object(knowledge_agent.llm, "chat_tools_stream", endless), \
                patch.object(knowledge_agent.llm, "load_active_prompt", return_value="p"):
            gen = knowledge_agent.run(self.sources, [], "问题", [("http://fake", "k", "m")],
                                      max_steps=999)
            while True:
                try:
                    next(gen)
                except StopIteration as stop:
                    result = stop.value
                    break

        self.assertEqual(len(result["steps"]), MAX_STEPS_LIMIT)

    def test_empty_answer_raises(self):
        with self.assertRaises(AgentError):
            drive(self.sources, [{"text": []}])

    def test_history_replays_previous_tool_calls(self):
        """上一轮的工具调用与结果要一起重放：追问不必重新检索。"""
        rows = [
            {"role": "user", "content": "rehash 在哪实现？", "tool_calls": "", "tool_call_id": ""},
            {"role": "assistant", "content": "", "tool_call_id": "",
             "tool_calls": json.dumps([{"id": "c1", "type": "function",
                                        "function": {"name": "grep",
                                                     "arguments": '{"pattern":"dictRehash"}'}}])},
            {"role": "tool", "content": "redis/src/dict.c:1: int dictRehash(...)",
             "tool_calls": "", "tool_call_id": "c1"},
            {"role": "assistant", "content": "在 dict.c:1 实现。",
             "tool_calls": "", "tool_call_id": ""},
        ]
        history = knowledge_agent.prepare_history(rows, 0)
        self.assertEqual([m["role"] for m in history],
                         ["user", "assistant", "tool", "assistant"])
        self.assertEqual(history[1]["tool_calls"][0]["function"]["name"], "grep")
        self.assertEqual(history[2]["tool_call_id"], "c1")

        captured = []
        drive(self.sources, [{"text": ["继续追问的回答"]}], history=history, captured=captured)
        sent = captured[0]["messages"]
        self.assertEqual([m["role"] for m in sent],
                         ["system", "user", "assistant", "tool", "assistant", "user"])
        self.assertIn("dictRehash", sent[3]["content"])

    def test_old_tool_outputs_are_compacted_before_dropping(self):
        """超预算先压缩旧工具输出（保留开头），整轮丢弃放到第二步。"""
        rows = [
            {"role": "user", "content": "问题一", "tool_calls": "", "tool_call_id": ""},
            {"role": "assistant", "content": "", "tool_call_id": "",
             "tool_calls": json.dumps([{"id": "c1", "type": "function",
                                        "function": {"name": "read", "arguments": "{}"}}])},
            {"role": "tool", "content": "x" * 5000, "tool_calls": "", "tool_call_id": "c1"},
            {"role": "assistant", "content": "答一", "tool_calls": "", "tool_call_id": ""},
        ]
        history = knowledge_agent.prepare_history(rows, 3000)
        self.assertEqual(len(history), 4)              # 没有丢轮次
        tool_msg = history[2]
        self.assertIn("较早的工具输出已压缩", tool_msg["content"])
        self.assertLess(len(tool_msg["content"]), 500)

    def test_drops_oldest_turns_when_still_over_budget(self):
        rows = []
        for n in (1, 2):
            rows.append({"role": "user", "content": f"问题{n}" + "y" * 2000,
                         "tool_calls": "", "tool_call_id": ""})
            rows.append({"role": "assistant", "content": f"答{n}" + "z" * 2000,
                         "tool_calls": "", "tool_call_id": ""})
        history = knowledge_agent.prepare_history(rows, 1500)
        self.assertEqual(len(history), 2)              # 只剩最近一轮
        self.assertTrue(history[0]["content"].startswith(knowledge_agent.OMIT_NOTE))
        self.assertIn("问题2", history[0]["content"])

    def test_history_from_plain_rows(self):
        rows = [{"role": "user", "content": "旧问题"},
                {"role": "assistant", "content": "旧回答"}]
        captured = []
        drive(self.sources, [{"text": ["新回答"]}],
              history=knowledge_agent.prepare_history(rows, 0), captured=captured)
        msgs = captured[0]["messages"]
        self.assertEqual([m["role"] for m in msgs], ["system", "user", "assistant", "user"])
        self.assertEqual(msgs[1]["content"], "旧问题")


if __name__ == "__main__":
    unittest.main()
