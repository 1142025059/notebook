import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app.db as db
from app.main import app


class APIV1Test(unittest.TestCase):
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

    def test_categories_and_stage_import(self):
        r = self.client.get("/api/v1/categories")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["categories"][0]["name"], "Redis")

        r = self.client.post("/api/v1/imports/questions", json={
            "category": "Redis",
            "items": [{"title": "题目一", "answer": "回答一"}],
            "label": "API 批次",
        })
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertTrue(data["import"]["existing"] == False)
        self.assertTrue(data["approval_url"].endswith(f"/approvals/{data['import']['id']}"))

        r = self.client.get(f"/api/v1/imports/{data['import']['id']}")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["import"]["counts"]["pending"], 1)

        r = self.client.post("/api/v1/imports/questions", json={
            "category": "不存在", "items": [{"title": "题目"}],
        })
        self.assertEqual(r.status_code, 400)

    def test_approval_pages_and_actions(self):
        r = self.client.post("/api/v1/imports/questions", json={
            "category": "Redis", "items": [{"title": "题目一", "answer": "回答一"}],
        })
        batch_id = r.json()["import"]["id"]
        with db.db() as conn:
            item_id = conn.execute(
                "SELECT id FROM import_items WHERE batch_id = ?", (batch_id,)
            ).fetchone()["id"]

        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertEqual(self.client.get("/approvals").status_code, 200)
        self.assertEqual(self.client.get(f"/approvals/{batch_id}").status_code, 200)

        # 从知识总结进入时，审批列表和详情都要保留来源，返回能回到 /summaries
        r = self.client.get("/summaries")
        self.assertIn(f"/approvals/{batch_id}?back=", r.text)
        r = self.client.get("/approvals?back=/summaries")
        self.assertIn('href="/summaries"', r.text)
        r = self.client.get(f"/approvals/{batch_id}?back=/summaries")
        self.assertIn('name="back" value="/summaries"', r.text)
        self.assertIn("data-md", r.text)

        r = self.client.post(f"/approvals/items/{item_id}/action", data={
            "action": "approve", "category_id": self.category_id,
            "title": "题目一", "content": "回答一", "back": "/summaries",
        }, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertIn("back=%2Fsummaries", r.headers["location"])

        # 已处理批次可以删除审批记录，但题目保留
        r = self.client.post(f"/approvals/{batch_id}/delete",
                             data={"back": "/summaries"}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        with db.db() as conn:
            self.assertIsNone(conn.execute(
                "SELECT id FROM import_batches WHERE id = ?", (batch_id,)
            ).fetchone())
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS c FROM questions"
            ).fetchone()["c"], 1)

        r = self.client.get("/api/v1/questions")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.json()["questions"]), 1)
        question_id = r.json()["questions"][0]["id"]
        r = self.client.get(f"/api/v1/questions/{question_id}")
        self.assertEqual(r.json()["question"]["answer"], "回答一")

    def test_clear_processed_history(self):
        r = self.client.post("/api/v1/imports/questions", json={
            "category": "Redis", "items": [{"title": "已入库题目", "answer": "回答"}],
        })
        batch_id = r.json()["import"]["id"]
        with db.db() as conn:
            item_id = conn.execute(
                "SELECT id FROM import_items WHERE batch_id = ?", (batch_id,)
            ).fetchone()["id"]

        self.client.post(f"/approvals/items/{item_id}/action", data={
            "action": "approve", "category_id": self.category_id,
            "title": "已入库题目", "content": "回答",
        }, follow_redirects=False)

        r = self.client.get("/approvals?back=/summaries")
        self.assertIn("清空已处理", r.text)

        r = self.client.post("/approvals/history/clear",
                             data={"back": "/summaries"}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        with db.db() as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS c FROM import_batches"
            ).fetchone()["c"], 0)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS c FROM questions"
            ).fetchone()["c"], 1)

    def test_approve_all_pending_from_list(self):
        """审批列表页的「全部入库」把多个待审批批次一次通过。"""
        for title, label in (("题目甲", "清单A"), ("题目乙", "清单B")):
            r = self.client.post("/api/v1/imports/questions", json={
                "category": "Redis", "items": [{"title": title, "answer": "回答"}],
                "label": label,
            })
            self.assertEqual(r.status_code, 200)

        r = self.client.get("/approvals?back=/summaries")
        self.assertIn("/approvals/approve-all", r.text)
        self.assertIn("全部入库", r.text)
        self.assertIn("2 个待审批批次的 2 条内容", r.text)

        r = self.client.post("/approvals/approve-all",
                             data={"back": "/summaries"}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertIn("back=%2Fsummaries", r.headers["location"])
        with db.db() as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS c FROM import_batches WHERE status = 'pending'"
            ).fetchone()["c"], 0)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS c FROM questions"
            ).fetchone()["c"], 2)
        # 全部处理完后列表页不再显示「全部入库」
        r = self.client.get("/approvals?back=/summaries")
        self.assertNotIn("/approvals/approve-all", r.text)

    def test_summaries_api_and_category_delete_guard(self):
        r = self.client.post("/summaries", data={
            "category_id": self.category_id, "title": "总结一", "content": "正文",
        }, follow_redirects=False)
        self.assertEqual(r.status_code, 303)

        r = self.client.get("/api/v1/summaries")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.json()["summaries"]), 1)
        summary_id = r.json()["summaries"][0]["id"]
        r = self.client.get(f"/api/v1/summaries/{summary_id}")
        self.assertEqual(r.json()["summary"]["content"], "正文")

        r = self.client.post(f"/modules/{self.category_id}/delete",
                             data={"back": "/"}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        with db.db() as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS c FROM knowledge_summaries"
            ).fetchone()["c"], 1)

    def test_summary_stage(self):
        r = self.client.post("/api/v1/imports/summaries", json={
            "category": "Redis",
            "items": [{"title": "总结一", "content": "正文"}],
            "agent": "codex", "model": "gpt-6.2-sol",
        })
        self.assertEqual(r.status_code, 200)
        data = r.json()["import"]
        self.assertEqual(data["counts"]["pending"], 1)
        self.assertEqual(data["agent"], "codex")
        self.assertEqual(data["model"], "gpt-6.2-sol")

        # 审批页要显示提交方；入库后知识总结详情页继续保留来源
        r = self.client.get(f"/approvals/{data['id']}")
        self.assertIn("codex", r.text)
        self.assertIn("gpt-6.2-sol", r.text)

        with db.db() as conn:
            item_id = conn.execute(
                "SELECT id FROM import_items WHERE batch_id = ?", (data["id"],)
            ).fetchone()["id"]
        self.client.post(f"/approvals/items/{item_id}/action", data={
            "action": "approve", "category_id": self.category_id,
            "title": "总结一", "content": "正文",
        }, follow_redirects=False)
        with db.db() as conn:
            summary_id = conn.execute(
                "SELECT id FROM knowledge_summaries WHERE title = '总结一'"
            ).fetchone()["id"]
        r = self.client.get(f"/summaries/{summary_id}")
        self.assertEqual(r.status_code, 200)
        self.assertIn("codex", r.text)
        self.assertIn("gpt-6.2-sol", r.text)

    def test_approval_inbox_on_both_homes(self):
        for path in ("/", "/summaries"):
            r = self.client.get(path)
            self.assertEqual(r.status_code, 200)
            self.assertIn("审批列表", r.text)
        # 审批入口不放进侧栏，只放在两个首页的头部
        self.assertNotIn('href="/approvals">审批', self.client.get("/").text)
        self.assertNotIn("返回题库", self.client.get("/summaries").text)


if __name__ == "__main__":
    unittest.main()
