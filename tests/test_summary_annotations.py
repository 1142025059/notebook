import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app.db as db
from app import trash
from app.summaries import create_summary
from app.main import app

from fastapi.testclient import TestClient


class SummaryAnnotationTest(unittest.TestCase):
    """知识总结批注：选中正文片段写批注，支持新增 / 修改 / 删除，随总结进垃圾箱一起恢复。"""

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
            "end_offset": 25,
            "quote": "控制层与执行层分离",
            "note": "这里要结合双缓冲一起看",
        }
        payload.update(overrides)
        sid = self.summary_id if summary_id is None else summary_id
        return self.client.post(f"/summaries/{sid}/annotations", json=payload)

    def test_detail_page_has_annotation_ui_and_menu_item(self):
        page = self.client.get(f"/summaries/{self.summary_id}").text
        self.assertIn('id="annot-modal"', page)
        self.assertIn('id="annot-note"', page)
        self.assertIn('id="qa-ctx-annot"', page)
        self.assertIn("添加批注", page)
        self.assertIn("window.nbSummaryAnnot", page)
        self.assertIn("captureSelection", page)
        self.assertIn("annot-mark", page)

    def test_create_list_update_delete_annotation(self):
        res = self.create()
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertTrue(data["ok"])
        annotation = data["annotation"]
        self.assertEqual(annotation["summary_id"], self.summary_id)
        self.assertEqual(annotation["start_offset"], 17)
        self.assertEqual(annotation["end_offset"], 25)
        self.assertEqual(annotation["quote"], "控制层与执行层分离")
        self.assertEqual(annotation["note"], "这里要结合双缓冲一起看")
        self.assertTrue(annotation["created_at"])

        listed = self.client.get(f"/summaries/{self.summary_id}/annotations").json()
        self.assertTrue(listed["ok"])
        self.assertEqual([a["id"] for a in listed["annotations"]], [annotation["id"]])

        # 详情页初始化时把批注数据带给前端，供高亮渲染
        page = self.client.get(f"/summaries/{self.summary_id}").text
        import json as _json
        marker = "var annotations = "
        raw = page.split(marker, 1)[1].split(";\n", 1)[0]
        initial = _json.loads(raw)
        self.assertEqual(len(initial), 1)
        self.assertEqual(initial[0]["quote"], "控制层与执行层分离")
        self.assertEqual(initial[0]["note"], "这里要结合双缓冲一起看")

        upd = self.client.post(
            f"/summaries/{self.summary_id}/annotations/{annotation['id']}/update",
            json={"note": "补充：事件驱动也要讲"},
        )
        self.assertEqual(upd.status_code, 200)
        self.assertEqual(upd.json()["annotation"]["note"], "补充：事件驱动也要讲")

        deleted = self.client.post(
            f"/summaries/{self.summary_id}/annotations/{annotation['id']}/delete",
            json={},
        )
        self.assertEqual(deleted.status_code, 200)
        self.assertTrue(deleted.json()["ok"])
        self.assertEqual(
            self.client.get(f"/summaries/{self.summary_id}/annotations").json()["annotations"], []
        )

    def test_annotation_validation_and_not_found(self):
        self.assertEqual(self.create(note="  ").status_code, 400)
        self.assertEqual(self.create(quote="").status_code, 400)
        self.assertEqual(self.create(start_offset=10, end_offset=10).status_code, 400)
        self.assertEqual(self.create(start_offset=-1, end_offset=2).status_code, 400)
        self.assertEqual(self.create(summary_id=999999).status_code, 404)

        created = self.create().json()["annotation"]
        # 不能跨总结改 / 删另一篇的批注
        other = f"/summaries/{self.other_summary_id}/annotations/{created['id']}"
        self.assertEqual(self.client.post(other + "/update", json={"note": "x"}).status_code, 404)
        self.assertEqual(self.client.post(other + "/delete", json={}).status_code, 404)
        # 修改也校验批注内容不能为空
        upd = self.client.post(
            f"/summaries/{self.summary_id}/annotations/{created['id']}/update",
            json={"note": "   "},
        )
        self.assertEqual(upd.status_code, 400)

    def test_annotation_survives_summary_trash_and_restore(self):
        created = self.create().json()["annotation"]
        with db.db() as conn:
            moved = trash.move_summary(conn, self.summary_id)
            self.assertTrue(moved["trashed"])
            self.assertIsNone(conn.execute(
                "SELECT id FROM summary_annotations WHERE id = ?", (created["id"],)
            ).fetchone())
            item_id = conn.execute(
                "SELECT id FROM trash_items WHERE kind = 'summary' ORDER BY id DESC LIMIT 1"
            ).fetchone()["id"]
            restored = trash.restore(conn, item_id)
            self.assertEqual(restored["kind"], "summary")
            rows = conn.execute(
                "SELECT * FROM summary_annotations WHERE summary_id = ?",
                (restored["target_id"],),
            ).fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["quote"], "控制层与执行层分离")
            self.assertEqual(rows[0]["note"], "这里要结合双缓冲一起看")


if __name__ == "__main__":
    unittest.main()