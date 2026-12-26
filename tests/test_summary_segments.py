import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app.db as db
from app import trash
from app.summaries import create_summary
from app.main import app

from fastapi.testclient import TestClient


class SummarySegmentTest(unittest.TestCase):
    """知识总结段落分割：选中正文片段只做颜色标记，无批注内容，独立于批注。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = patch.object(db, "DB_PATH", Path(self.tmp.name) / "test.db")
        self.patch.start()
        self.client = TestClient(app)
        self.client.__enter__()
        with db.db() as conn:
            module_id = conn.execute(
                "INSERT INTO modules (name, sort_order, created_at) VALUES ('Agent', 0, ?)",
                (db.now(),),
            ).lastrowid
            self.summary_id = create_summary(
                conn, module_id, "Super-agent 架构设计",
                "# 双层架构\n\n控制层与执行层分离，事件驱动，存算分离。",
            )
            self.other_summary_id = create_summary(
                conn, module_id, "另一篇总结", "另一篇的正文内容。",
            )

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.patch.stop()
        self.tmp.cleanup()

    def create(self, summary_id=None, **overrides):
        payload = {
            "start_offset": 17,
            "end_offset": 26,
            "quote": "控制层与执行层分离",
        }
        payload.update(overrides)
        sid = self.summary_id if summary_id is None else summary_id
        return self.client.post(f"/summaries/{sid}/segments", json=payload)

    def test_detail_page_has_segment_ui_and_menu_item(self):
        page = self.client.get(f"/summaries/{self.summary_id}").text
        self.assertIn('id="qa-ctx-segment"', page)
        self.assertIn("段落分割", page)
        self.assertIn("window.nbSummarySegment", page)
        self.assertIn("segment-mark", page)
        self.assertIn("var segments = ", page)

    def test_create_list_dedupe_delete_segment(self):
        res = self.create()
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertTrue(data["ok"])
        self.assertFalse(data["existed"])
        segment = data["segment"]
        self.assertEqual(segment["summary_id"], self.summary_id)
        self.assertEqual(segment["start_offset"], 17)
        self.assertEqual(segment["end_offset"], 26)
        self.assertEqual(segment["quote"], "控制层与执行层分离")
        self.assertNotIn("note", segment)

        # 完全相同的范围再次提交 → 视为重复，不新增记录
        again = self.create()
        self.assertEqual(again.status_code, 200)
        self.assertTrue(again.json()["existed"])
        self.assertEqual(again.json()["segment"]["id"], segment["id"])
        listed = self.client.get(f"/summaries/{self.summary_id}/segments").json()
        self.assertTrue(listed["ok"])
        self.assertEqual(len(listed["segments"]), 1)

        # 详情页初始化时把段落分割数据带给前端，供浅绿色高亮渲染
        page = self.client.get(f"/summaries/{self.summary_id}").text
        raw = page.split("var segments = ", 1)[1].split(";\n", 1)[0]
        initial = json.loads(raw)
        self.assertEqual(len(initial), 1)
        self.assertEqual(initial[0]["quote"], "控制层与执行层分离")

        # 段落分割与批注相互独立：删除批注表里的数据不影响段落分割
        with db.db() as conn:
            conn.execute("DELETE FROM summary_annotations")
        self.assertEqual(
            len(self.client.get(f"/summaries/{self.summary_id}/segments").json()["segments"]), 1)

        deleted = self.client.post(
            f"/summaries/{self.summary_id}/segments/{segment['id']}/delete", json={})
        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(
            self.client.get(f"/summaries/{self.summary_id}/segments").json()["segments"], [])

    def test_segment_validation_and_not_found(self):
        self.assertEqual(self.create(quote="  ").status_code, 400)
        self.assertEqual(self.create(start_offset=10, end_offset=10).status_code, 400)
        self.assertEqual(self.create(start_offset=-1, end_offset=2).status_code, 400)
        self.assertEqual(self.create(summary_id=999999).status_code, 404)

        created = self.create().json()["segment"]
        other = f"/summaries/{self.other_summary_id}/segments/{created['id']}/delete"
        self.assertEqual(self.client.post(other, json={}).status_code, 404)
        self.assertEqual(
            self.client.post(f"/summaries/{self.summary_id}/segments/999999/delete",
                             json={}).status_code, 404)

    def test_segment_survives_summary_trash_and_restore(self):
        created = self.create().json()["segment"]
        with db.db() as conn:
            moved = trash.move_summary(conn, self.summary_id)
            self.assertTrue(moved["trashed"])
            self.assertIsNone(conn.execute(
                "SELECT id FROM summary_segments WHERE id = ?", (created["id"],)
            ).fetchone())
            item_id = conn.execute(
                "SELECT id FROM trash_items WHERE kind = 'summary' ORDER BY id DESC LIMIT 1"
            ).fetchone()["id"]
            restored = trash.restore(conn, item_id)
            self.assertEqual(restored["kind"], "summary")
            rows = conn.execute(
                "SELECT * FROM summary_segments WHERE summary_id = ?",
                (restored["target_id"],),
            ).fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["quote"], "控制层与执行层分离")


if __name__ == "__main__":
    unittest.main()