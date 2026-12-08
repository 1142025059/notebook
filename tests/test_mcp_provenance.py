"""MCP 提交来源：agent/model 的补齐规则。

模型名不在 MCP 协议里，只能靠客户端在工具参数里主动上报；agent 可以从
握手 clientInfo 兜底，model 再从环境变量兜底。这里只测规则，不连服务。
"""
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from mcp import Client

from mcp_server import server as mcp_server
from mcp_server.server import MAX_PROVENANCE, _provenance


def _ctx(name="codex", version="0.5.0"):
    info = SimpleNamespace(name=name, version=version)
    params = SimpleNamespace(client_info=info)
    return SimpleNamespace(session=SimpleNamespace(client_params=params))


class ProvenanceTest(unittest.TestCase):
    def test_explicit_values_win(self):
        self.assertEqual(
            _provenance(_ctx(), "claude-code", "opus-5"),
            ("claude-code", "opus-5"),
        )

    def test_agent_falls_back_to_client_info(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NOTEBOOK_MCP_MODEL", None)
            self.assertEqual(_provenance(_ctx(), "", ""), ("codex 0.5.0", ""))

    def test_model_falls_back_to_env(self):
        with patch.dict(os.environ, {"NOTEBOOK_MCP_MODEL": "gpt-6.2-sol"}):
            self.assertEqual(_provenance(_ctx(), "", ""),
                             ("codex 0.5.0", "gpt-6.2-sol"))

    def test_version_not_duplicated(self):
        agent, _ = _provenance(_ctx(name="codex/0.5.0", version="0.5.0"), "", "")
        self.assertEqual(agent, "codex/0.5.0")

    def test_missing_context_is_safe(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NOTEBOOK_MCP_MODEL", None)
            self.assertEqual(_provenance(None, "", ""), ("", ""))

    def test_values_are_normalized_and_truncated(self):
        agent, model = _provenance(None, "  codex\n  cli  ", "m" * 200)
        self.assertEqual(agent, "codex cli")
        self.assertEqual(model, "m" * MAX_PROVENANCE)


class ToolInjectionTest(unittest.IsolatedAsyncioTestCase):
    """走一遍真实的 MCP 协议：Context 要能注入，握手 clientInfo 要能读到。"""

    async def _call(self, arguments):
        captured = {}

        def fake_stage(category, items, label, agent, model):
            captured.update(category=category, items=items, label=label,
                            agent=agent, model=model)
            return {"ok": True, "import": {"id": 1}, "approval_url": "http://x/approvals/1"}

        with patch.object(mcp_server.client, "stage_summaries", fake_stage):
            async with Client(mcp_server.mcp) as client:
                await client.call_tool("stage_summaries", arguments)
        return captured

    async def test_context_and_client_info(self):
        captured = await self._call({
            "category": "Redis",
            "items": [{"title": "总结", "content": "正文"}],
            "model": "gpt-6.2-sol",
        })
        # agent 没传，由握手 clientInfo 自动补齐（SDK 客户端默认会报名字）
        self.assertTrue(captured["agent"])
        self.assertEqual(captured["model"], "gpt-6.2-sol")

    async def test_explicit_agent_wins(self):
        captured = await self._call({
            "category": "Redis",
            "items": [{"title": "总结", "content": "正文"}],
            "agent": "codex",
            "model": "gpt-6.2-sol",
        })
        self.assertEqual(captured["agent"], "codex")
        self.assertEqual(captured["model"], "gpt-6.2-sol")


if __name__ == "__main__":
    unittest.main()


class QuestionReferenceToolTest(unittest.IsolatedAsyncioTestCase):
    """stage_questions 也要能把参考答案一起提交上去（题目规格含三项：题干/回答/参考答案）。"""

    async def test_reference_is_forwarded(self):
        captured = {}

        def fake_stage(category, items, label, agent, model):
            captured["items"] = items
            return {"ok": True, "import": {"id": 1}, "approval_url": "http://x/approvals/1"}

        with patch.object(mcp_server.client, "stage_questions", fake_stage):
            async with Client(mcp_server.mcp) as client:
                await client.call_tool("stage_questions", {
                    "category": "Redis",
                    "items": [{"title": "题目", "answer": "我的回答",
                               "reference": "参考答案正文"}],
                })
        self.assertEqual(captured["items"][0]["reference"], "参考答案正文")
        self.assertEqual(captured["items"][0]["answer"], "我的回答")

    async def test_reference_defaults_to_empty(self):
        captured = {}

        def fake_stage(category, items, label, agent, model):
            captured["items"] = items
            return {"ok": True, "import": {"id": 1}, "approval_url": "http://x/approvals/1"}

        with patch.object(mcp_server.client, "stage_questions", fake_stage):
            async with Client(mcp_server.mcp) as client:
                await client.call_tool("stage_questions", {
                    "category": "Redis", "items": [{"title": "题目"}],
                })
        self.assertEqual(captured["items"][0]["reference"], "")
