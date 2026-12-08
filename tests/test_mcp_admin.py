import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

import app.db as db
from app import mcp_admin
from app.main import app


def _tool(name, description, schema, read_only=None):
    annotations = None if read_only is None else SimpleNamespace(read_only_hint=read_only)
    return SimpleNamespace(name=name, description=description,
                           input_schema=schema, annotations=annotations)


class ToolViewTest(unittest.TestCase):
    def test_params_and_read_only_flag(self):
        tool = _tool("stage_questions", "提交题目", {
            "type": "object",
            "properties": {
                "category": {"type": "string"},
                "items": {"type": "array", "items": {"$ref": "#/$defs/QuestionItem"}},
                "label": {"type": "string", "description": "批次标题"},
            },
            "required": ["category", "items"],
            "$defs": {"QuestionItem": {"title": "QuestionItem", "type": "object"}},
        })
        view = mcp_admin.tool_view(tool)
        self.assertEqual(view["name"], "stage_questions")
        self.assertFalse(view["read_only"])  # 没标注就按写工具算
        by_name = {p["name"]: p for p in view["params"]}
        self.assertTrue(by_name["category"]["required"])
        self.assertFalse(by_name["label"]["required"])
        self.assertEqual(by_name["items"]["type"], "array<QuestionItem>")
        self.assertEqual(by_name["label"]["desc"], "批次标题")
        self.assertIn('"required"', view["schema"])

    def test_read_only_hint(self):
        view = mcp_admin.tool_view(_tool("list_categories", "", {}, read_only=True))
        self.assertTrue(view["read_only"])
        self.assertEqual(view["params"], [])


class SnippetTest(unittest.TestCase):
    def test_endpoint_and_snippets(self):
        url = mcp_admin.endpoint_url()
        self.assertTrue(url.startswith("http://"))
        self.assertTrue(url.endswith("/mcp"))
        snippets = mcp_admin.client_snippets(url)
        self.assertEqual(len(snippets), 3)
        for item in snippets:
            self.assertIn(url, item["text"])
        self.assertIn("mcpServers", snippets[0]["text"])
        self.assertIn("claude mcp add", snippets[2]["text"])


class ProbeTest(unittest.IsolatedAsyncioTestCase):
    async def test_offline_falls_back_to_in_process(self):
        """端点不可达时仍要列出工具，页面只把状态标成离线。"""
        with patch.object(mcp_admin, "endpoint_url", lambda: "http://127.0.0.1:1/mcp"):
            info = await mcp_admin.probe(timeout=2.0)
        self.assertFalse(info["ok"])
        self.assertEqual(info["mode"], "in-process")
        self.assertTrue(info["error"])
        self.assertIsNone(info["latency_ms"])
        self.assertIn("list_categories", [t["name"] for t in info["tools"]])

    async def test_online_probe(self):
        """MCP 进程在跑时走真实握手；没起服务时跳过，不算失败。"""
        info = await mcp_admin.probe(timeout=5.0)
        if not info["ok"]:
            self.skipTest("本机 MCP 服务未启动")
        self.assertEqual(info["mode"], "http")
        self.assertEqual(info["server_name"], "notebook")
        self.assertTrue(info["protocol_version"])
        self.assertIsNotNone(info["latency_ms"])
        self.assertIn("list_categories", [t["name"] for t in info["tools"]])


class MCPAdminPageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = patch.object(db, "DB_PATH", Path(self.tmp.name) / "test.db")
        self.patch.start()
        self.client = TestClient(app)
        self.client.__enter__()
        with db.db() as conn:
            self.category_id = conn.execute(
                "INSERT INTO modules (name, sort_order, created_at) VALUES ('Redis', 0, ?)",
                (db.now(),),
            ).lastrowid

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.patch.stop()
        self.tmp.cleanup()

    def _stage(self, kind="questions"):
        r = self.client.post(f"/api/v1/imports/{kind}", json={
            "category": "Redis",
            "items": [{"title": "题目一", "answer": "回答一"}] if kind == "questions"
            else [{"title": "总结一", "content": "正文"}],
            "label": "MCP 批次",
            "agent": "codex",
            "model": "gpt-6.2-sol",
        })
        self.assertEqual(r.status_code, 200)
        return r.json()["import"]["id"]

    def test_batches_and_stats(self):
        batch_id = self._stage()
        with db.db() as conn:
            batches = mcp_admin.recent_batches(conn)
            stats = mcp_admin.batch_stats(conn)
        self.assertEqual(len(batches), 1)
        self.assertEqual(batches[0]["id"], batch_id)
        self.assertEqual(batches[0]["category_name"], "Redis")
        self.assertEqual(batches[0]["total"], 1)
        self.assertEqual(batches[0]["pending"], 1)
        self.assertEqual(batches[0]["source"], "mcp")
        self.assertEqual(batches[0]["agent"], "codex")
        self.assertEqual(batches[0]["model"], "gpt-6.2-sol")
        self.assertEqual(stats["batches"], 1)
        self.assertEqual(stats["pending"], 1)
        self.assertEqual(stats["items"], 1)
        self.assertEqual(stats["items_pending"], 1)

    def test_page_renders(self):
        self._stage()
        r = self.client.get("/mcp")
        self.assertEqual(r.status_code, 200)
        body = r.text
        self.assertIn("服务端状态", body)
        self.assertIn("MCP 提交记录", body)
        self.assertIn("MCP 批次", body)
        # 最近记录带提交方 agent / model
        self.assertIn("codex", body)
        self.assertIn("gpt-6.2-sol", body)
        # 服务在线走 HTTP 握手，离线退回进程内读取，两条路都要能列出工具
        self.assertIn("list_categories", body)
        self.assertIn("stage_questions", body)


if __name__ == "__main__":
    unittest.main()
