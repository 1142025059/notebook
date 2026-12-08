import json
import unittest

import httpx

from mcp_server.client import NotebookAPIError, NotebookClient


class MCPClientTest(unittest.TestCase):
    def test_stage_questions_payload(self):
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["path"] = request.url.path
            seen["body"] = json.loads(request.content)
            return httpx.Response(200, json={
                "ok": True,
                "import": {"id": 7, "counts": {"pending": 1}},
                "approval_url": "http://127.0.0.1:8000/approvals/7",
            })

        client = NotebookClient(base_url="http://test", transport=httpx.MockTransport(handler))
        result = client.stage_questions(
            "Redis", [{"title": "题目", "answer": ""}], "批次",
            agent="codex", model="gpt-6.2-sol",
        )
        self.assertTrue(result["ok"])
        self.assertEqual(seen["path"], "/api/v1/imports/questions")
        self.assertEqual(seen["body"]["category"], "Redis")
        self.assertEqual(seen["body"]["label"], "批次")
        self.assertEqual(seen["body"]["source"], "mcp")
        # 提交方信息随请求一起上报，前端据此显示来源
        self.assertEqual(seen["body"]["agent"], "codex")
        self.assertEqual(seen["body"]["model"], "gpt-6.2-sol")

    def test_error_mapping(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, json={"detail": "分类不存在：Redis"})

        client = NotebookClient(base_url="http://test", transport=httpx.MockTransport(handler))
        with self.assertRaises(NotebookAPIError) as ctx:
            client.stage_summaries("Redis", [{"title": "总结", "content": "正文"}])
        self.assertIn("分类不存在", str(ctx.exception))

    def test_connection_error(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("boom", request=request)

        client = NotebookClient(base_url="http://test", transport=httpx.MockTransport(handler))
        with self.assertRaises(NotebookAPIError) as ctx:
            client.categories()
        self.assertIn("后端 API 不可用", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()