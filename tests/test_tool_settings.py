import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app.db as db
from app.ai import knowledge_agent
from app.ai.kb_tools import DEFAULT_TOOL_NAMES, select_tools, tool_catalog
from app.ai.tool_settings import (MAX_STEPS_LIMIT, clamp_steps, get_enabled_tool_names,
                                  get_max_steps, save_agent_settings)


class ToolCatalogTest(unittest.TestCase):
    def test_grouped_by_read_and_write(self):
        groups = tool_catalog()
        self.assertEqual([g["key"] for g in groups], ["read", "write"])
        read_names = [t["name"] for t in groups[0]["tools"]]
        self.assertEqual(read_names, list(DEFAULT_TOOL_NAMES))
        self.assertEqual(groups[1]["tools"], [])   # 目前还没接入写工具

    def test_every_tool_has_meta(self):
        for group in tool_catalog():
            for tool in group["tools"]:
                self.assertTrue(tool["title"])
                self.assertTrue(tool["desc"])
                self.assertTrue(tool["params"])
                self.assertEqual(tool["category"], group["key"])

    def test_select_tools_none_means_all(self):
        self.assertEqual([t["function"]["name"] for t in select_tools(None)],
                         list(DEFAULT_TOOL_NAMES))

    def test_select_tools_filters_and_keeps_registry_order(self):
        picked = [t["function"]["name"] for t in select_tools(["read", "grep"])]
        self.assertEqual(picked, ["grep", "read"])

    def test_select_tools_ignores_unknown(self):
        self.assertEqual(select_tools(["nope"]), [])


class ToolSettingsStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = patch.object(db, "DB_PATH", Path(self.tmp.name) / "test.db")
        self.patch.start()
        db.init_db()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def save(self, tools, steps):
        with db.db() as conn:
            return save_agent_settings(conn, "knowledge_agent", tools, steps,
                                       knowledge_agent.MAX_STEPS)

    def test_unconfigured_returns_none(self):
        with db.db() as conn:
            self.assertIsNone(get_enabled_tool_names(conn, "knowledge_agent"))
            self.assertIsNone(get_max_steps(conn, "knowledge_agent"))

    def test_save_then_read(self):
        saved = self.save(["grep", "read", "grep"], 8)
        self.assertEqual(saved, {"tools": ["grep", "read"], "max_steps": 8})
        with db.db() as conn:
            self.assertEqual(get_enabled_tool_names(conn, "knowledge_agent"), ["grep", "read"])
            self.assertEqual(get_max_steps(conn, "knowledge_agent"), 8)

    def test_save_empty_means_all_off(self):
        self.save([], 6)
        with db.db() as conn:
            # 空列表是「显式全关」，要和「没配过」区分开
            self.assertEqual(get_enabled_tool_names(conn, "knowledge_agent"), [])

    def test_save_keeps_active_scheme(self):
        with db.db() as conn:
            # 保存工具/轮数只写这两列，不能把当前方案冲掉
            conn.execute(
                "INSERT INTO ai_capability_settings (capability, active_scheme, updated_at) "
                "VALUES ('reviewer', 'default', ?) "
                "ON CONFLICT(capability) DO UPDATE SET active_scheme = 'default'", (db.now(),))
            save_agent_settings(conn, "reviewer", ["grep"], 3, knowledge_agent.MAX_STEPS)
            row = conn.execute(
                "SELECT active_scheme FROM ai_capability_settings WHERE capability = 'reviewer'"
            ).fetchone()
            self.assertEqual(row["active_scheme"], "default")


class StepClampTest(unittest.TestCase):
    def test_blank_uses_default(self):
        self.assertEqual(clamp_steps(None, 6), 6)
        self.assertEqual(clamp_steps("", 6), 6)
        self.assertEqual(clamp_steps("abc", 6), 6)
        self.assertEqual(clamp_steps(0, 6), 6)

    def test_clamped_to_range(self):
        self.assertEqual(clamp_steps(1, 6), 1)
        self.assertEqual(clamp_steps(-3, 6), 6)      # 负数当没填
        self.assertEqual(clamp_steps(99, 6), MAX_STEPS_LIMIT)
        self.assertEqual(clamp_steps("12", 6), 12)

    def test_saving_out_of_range_stores_clamped(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = patch.object(db, "DB_PATH", Path(self.tmp.name) / "test.db")
        self.patch.start()
        db.init_db()
        try:
            with db.db() as conn:
                save_agent_settings(conn, "knowledge_agent", ["grep"], 500, 6)
                self.assertEqual(get_max_steps(conn, "knowledge_agent"), MAX_STEPS_LIMIT)
        finally:
            self.patch.stop()
            self.tmp.cleanup()


def _fake_stream(captured, turns):
    def fake(messages, cfgs, tools, timeout=180, usage_out=None, used_out=None,
                thinking=False):
        captured.append({"tools": [t["function"]["name"] for t in tools],
                         "system": messages[0]["content"]})

        def gen():
            turn = turns.pop(0)
            for piece in turn.get("text", []):
                yield piece
            return {"content": "".join(turn.get("text", [])), "tool_calls": [],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
        return gen()
    return fake


class AgentToolSelectionTest(unittest.TestCase):
    """勾选的工具决定：请求里带哪些工具、提示词里教它用哪些工具。"""

    sources = [{"id": 1, "name": "redis", "source_type": "folder",
                "uri": ".", "content": ""}]

    def run_agent(self, tool_names):
        captured = []
        with patch.object(knowledge_agent.llm, "chat_tools_stream",
                          _fake_stream(captured, [{"text": ["好"]}])), \
                patch.object(knowledge_agent.llm, "load_active_prompt", return_value="你是助手"):
            gen = knowledge_agent.run(self.sources, [], "问题",
                                      [("http://fake", "k", "m")], tool_names=tool_names)
            while True:
                try:
                    next(gen)
                except StopIteration:
                    break
        return captured[0]

    def test_only_checked_tools_are_sent(self):
        first = self.run_agent(["grep"])
        self.assertEqual(first["tools"], ["grep"])
        self.assertIn("本次只启用了这些工具：grep", first["system"])
        self.assertNotIn("list_files 逐层看目录", first["system"])

    def test_all_tools_when_unconfigured(self):
        first = self.run_agent(None)
        self.assertEqual(first["tools"], list(DEFAULT_TOOL_NAMES))
        self.assertNotIn("本次只启用了", first["system"])

    def test_no_tool_means_no_search(self):
        first = self.run_agent([])
        self.assertEqual(first["tools"], [])
        self.assertIn("没有启用任何检索工具", first["system"])

    def test_prompt_drops_disabled_tool_methods(self):
        system = self.run_agent(["read"])["system"]
        self.assertIn("用 read 读入口", system)
        self.assertNotIn("grep 的 content 模式", system)
        self.assertNotIn("先用 list_files", system)


if __name__ == "__main__":
    unittest.main()
