import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app.db as db
from app.ai import knowledge_agent
from app.ai.kb_tools import DEFAULT_TOOL_NAMES, select_tools, tool_catalog
from app.ai.tool_settings import get_enabled_tool_names, save_enabled_tool_names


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

    def test_unconfigured_returns_none(self):
        with db.db() as conn:
            self.assertIsNone(get_enabled_tool_names(conn, "knowledge_agent"))

    def test_save_then_read(self):
        with db.db() as conn:
            saved = save_enabled_tool_names(conn, "knowledge_agent", ["grep", "read", "grep"])
            self.assertEqual(saved, ["grep", "read"])
            self.assertEqual(get_enabled_tool_names(conn, "knowledge_agent"), ["grep", "read"])

    def test_save_empty_means_all_off(self):
        with db.db() as conn:
            save_enabled_tool_names(conn, "knowledge_agent", [])
            # 空列表是「显式全关」，要和「没配过」区分开
            self.assertEqual(get_enabled_tool_names(conn, "knowledge_agent"), [])

    def test_save_keeps_active_scheme(self):
        with db.db() as conn:
            # 保存工具只写 tools / updated_at，不能把当前方案冲掉
            conn.execute(
                "INSERT INTO ai_capability_settings (capability, active_scheme, updated_at) "
                "VALUES ('reviewer', 'point', ?) "
                "ON CONFLICT(capability) DO UPDATE SET active_scheme = 'point'", (db.now(),))
            save_enabled_tool_names(conn, "reviewer", ["grep"])
            row = conn.execute(
                "SELECT active_scheme FROM ai_capability_settings WHERE capability = 'reviewer'"
            ).fetchone()
            self.assertEqual(row["active_scheme"], "point")


def _fake_stream(captured, turns):
    def fake(messages, cfgs, tools, timeout=180, usage_out=None, used_out=None):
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
