import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app.db as db
from app.main import app
from app.questions import (apply_answer_version, create_answer_version,
                           delete_answer_version, list_answer_versions)


class AnswerVersionTest(unittest.TestCase):
    """回答版本：用户主动持久化的只读快照。

    回答是「随时可改的一份」，版本是「主动留下的若干份」：点一次记一个，
    之后编辑回答不影响它，它本身也不能被改，只能删除或拿来覆盖当前回答。
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = patch.object(db, "DB_PATH", Path(self.tmp.name) / "test.db")
        self.patch.start()
        self.client = TestClient(app)
        self.client.__enter__()
        with db.db() as conn:
            self.category_id = conn.execute(
                "INSERT INTO modules (name, sort_order, created_at) VALUES ('Agent', 0, ?)",
                (db.now(),),
            ).lastrowid
            ts = db.now()
            self.question_id = conn.execute(
                "INSERT INTO questions (module_id, title, created_at, updated_at) "
                "VALUES (?, 'MCP 协议是什么？', ?, ?)",
                (self.category_id, ts, ts),
            ).lastrowid
            conn.execute(
                "INSERT INTO answers (question_id, content, created_at, updated_at) "
                "VALUES (?, '第一版回答', ?, ?)",
                (self.question_id, ts, ts),
            )
            # 另一道题的回答：用来验证版本不能跨题操作
            self.other_id = conn.execute(
                "INSERT INTO questions (module_id, title, created_at, updated_at) "
                "VALUES (?, '另一道题', ?, ?)",
                (self.category_id, ts, ts),
            ).lastrowid

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.patch.stop()
        self.tmp.cleanup()

    # ---------- 服务层 ----------

    def test_create_snapshots_current_answer(self):
        with db.db() as conn:
            self.assertEqual(create_answer_version(conn, self.question_id), "saved")
            versions = list_answer_versions(conn, self.question_id)
        self.assertEqual(len(versions), 1)
        self.assertEqual(versions[0]["content"], "第一版回答")
        self.assertEqual(versions[0]["no"], 1)

    def test_version_is_immune_to_later_edits(self):
        with db.db() as conn:
            create_answer_version(conn, self.question_id)
            # 用户继续改当前回答：版本不受影响
            conn.execute(
                "UPDATE answers SET content = '改过的回答', updated_at = ? WHERE question_id = ?",
                (db.now(), self.question_id),
            )
            versions = list_answer_versions(conn, self.question_id)
            answer = conn.execute(
                "SELECT content FROM answers WHERE question_id = ?", (self.question_id,)
            ).fetchone()
        self.assertEqual(versions[0]["content"], "第一版回答")
        self.assertEqual(answer["content"], "改过的回答")

    def test_duplicate_snapshot_not_recorded(self):
        with db.db() as conn:
            self.assertEqual(create_answer_version(conn, self.question_id), "saved")
            self.assertEqual(create_answer_version(conn, self.question_id), "same")
            self.assertEqual(len(list_answer_versions(conn, self.question_id)), 1)

    def test_new_content_gets_new_version(self):
        with db.db() as conn:
            create_answer_version(conn, self.question_id)
            self.assertEqual(
                create_answer_version(conn, self.question_id, "第二版回答"), "saved")
            versions = list_answer_versions(conn, self.question_id)
            answer = conn.execute(
                "SELECT content FROM answers WHERE question_id = ?", (self.question_id,)
            ).fetchone()
        # 最新的在前，版本号按时间从 1 开始
        self.assertEqual([v["no"] for v in versions], [2, 1])
        self.assertEqual([v["content"] for v in versions], ["第二版回答", "第一版回答"])
        self.assertEqual(answer["content"], "第二版回答")

    def test_empty_editor_content_does_not_snapshot_stale_answer(self):
        with db.db() as conn:
            self.assertEqual(create_answer_version(conn, self.question_id, "   "), "empty")
            self.assertEqual(list_answer_versions(conn, self.question_id), [])
            # 空内容只拒绝快照，不会把已有回答删掉
            answer = conn.execute(
                "SELECT content FROM answers WHERE question_id = ?", (self.question_id,)
            ).fetchone()
        self.assertEqual(answer["content"], "第一版回答")

    def test_apply_overwrites_answer_but_keeps_version(self):
        with db.db() as conn:
            create_answer_version(conn, self.question_id)
            conn.execute(
                "UPDATE answers SET content = '改过的回答', updated_at = ? WHERE question_id = ?",
                (db.now(), self.question_id),
            )
            version_id = list_answer_versions(conn, self.question_id)[0]["id"]
            self.assertEqual(apply_answer_version(conn, self.question_id, version_id), "applied")
            answer = conn.execute(
                "SELECT content FROM answers WHERE question_id = ?", (self.question_id,)
            ).fetchone()
            versions = list_answer_versions(conn, self.question_id)
        self.assertEqual(answer["content"], "第一版回答")
        self.assertEqual(len(versions), 1)
        self.assertEqual(versions[0]["content"], "第一版回答")

    def test_apply_same_content_is_noop(self):
        with db.db() as conn:
            create_answer_version(conn, self.question_id)
            version_id = list_answer_versions(conn, self.question_id)[0]["id"]
            self.assertEqual(apply_answer_version(conn, self.question_id, version_id), "same")

    def test_delete_version_keeps_answer(self):
        with db.db() as conn:
            create_answer_version(conn, self.question_id)
            version_id = list_answer_versions(conn, self.question_id)[0]["id"]
            self.assertTrue(delete_answer_version(conn, self.question_id, version_id))
            self.assertEqual(list_answer_versions(conn, self.question_id), [])
            answer = conn.execute(
                "SELECT content FROM answers WHERE question_id = ?", (self.question_id,)
            ).fetchone()
        self.assertEqual(answer["content"], "第一版回答")

    def test_version_belongs_to_its_question(self):
        with db.db() as conn:
            create_answer_version(conn, self.question_id)
            version_id = list_answer_versions(conn, self.question_id)[0]["id"]
            # 拿别的题去删/覆盖都不该生效
            self.assertFalse(delete_answer_version(conn, self.other_id, version_id))
            self.assertEqual(apply_answer_version(conn, self.other_id, version_id), "missing")
            self.assertEqual(len(list_answer_versions(conn, self.question_id)), 1)

    # ---------- 路由 ----------

    def test_route_create_redirects_with_note(self):
        detail = f"/questions/{self.question_id}"
        res = self.client.post(f"{detail}/answer/versions",
                               data={"detail": detail}, follow_redirects=False)
        self.assertEqual(res.status_code, 303)
        self.assertIn("note=", res.headers["location"])
        self.assertIn("%E5%B7%B2%E6%8C%81%E4%B9%85%E5%8C%96", res.headers["location"])  # 已持久化
        with db.db() as conn:
            self.assertEqual(len(list_answer_versions(conn, self.question_id)), 1)

    def test_route_create_from_editor_stays_in_editor(self):
        detail = f"/questions/{self.question_id}"
        res = self.client.post(f"{detail}/answer/versions?stay=1",
                               data={"detail": detail, "content": "编辑中的回答"},
                               follow_redirects=False)
        self.assertEqual(res.status_code, 303)
        self.assertIn("edit=answer", res.headers["location"])
        with db.db() as conn:
            versions = list_answer_versions(conn, self.question_id)
            answer = conn.execute(
                "SELECT content FROM answers WHERE question_id = ?", (self.question_id,)
            ).fetchone()
        self.assertEqual(versions[0]["content"], "编辑中的回答")
        self.assertEqual(answer["content"], "编辑中的回答")

    def test_route_create_without_answer_shows_error(self):
        detail = f"/questions/{self.other_id}"
        res = self.client.post(f"{detail}/answer/versions",
                               data={"detail": detail}, follow_redirects=False)
        self.assertEqual(res.status_code, 303)
        self.assertIn("error=", res.headers["location"])
        with db.db() as conn:
            self.assertEqual(list_answer_versions(conn, self.other_id), [])

    def test_route_apply_and_delete(self):
        detail = f"/questions/{self.question_id}"
        self.client.post(f"{detail}/answer/versions", data={"detail": detail})
        with db.db() as conn:
            version_id = list_answer_versions(conn, self.question_id)[0]["id"]
        self.client.post(f"{detail}/answer/autosave", json={"content": "改过的回答"})

        res = self.client.post(f"{detail}/answer/versions/{version_id}/apply",
                               data={"detail": detail}, follow_redirects=False)
        self.assertEqual(res.status_code, 303)
        self.assertIn("note=", res.headers["location"])
        with db.db() as conn:
            answer = conn.execute(
                "SELECT content FROM answers WHERE question_id = ?", (self.question_id,)
            ).fetchone()
            self.assertEqual(answer["content"], "第一版回答")
            self.assertEqual(len(list_answer_versions(conn, self.question_id)), 1)

        res = self.client.post(f"{detail}/answer/versions/{version_id}/delete",
                               data={"detail": detail}, follow_redirects=False)
        self.assertEqual(res.status_code, 303)
        self.assertIn("note=", res.headers["location"])
        with db.db() as conn:
            self.assertEqual(list_answer_versions(conn, self.question_id), [])
            self.assertIsNotNone(conn.execute(
                "SELECT 1 FROM answers WHERE question_id = ?", (self.question_id,)).fetchone())

    # ---------- 页面 ----------

    def test_detail_page_has_persist_button_left_of_edit(self):
        html = self.client.get(f"/questions/{self.question_id}").text
        persist = html.find("持久化回答")
        edit = html.find("编辑回答")
        self.assertNotEqual(persist, -1)
        self.assertNotEqual(edit, -1)
        self.assertLess(persist, edit)          # 在「编辑回答」左侧
        self.assertIn(f'action="/questions/{self.question_id}/answer/versions"', html)

    def test_edit_page_persist_button_uses_formaction(self):
        html = self.client.get(
            f"/questions/{self.question_id}?edit=answer").text
        self.assertIn(
            f'formaction="/questions/{self.question_id}/answer/versions?stay=1"', html)

    def test_detail_lists_versions_with_actions(self):
        self.client.post(f"/questions/{self.question_id}/answer/versions",
                         data={"detail": f"/questions/{self.question_id}"})
        html = self.client.get(f"/questions/{self.question_id}").text
        self.assertIn("持久化版本", html)
        self.assertIn("v1", html)
        self.assertIn("覆盖当前回答", html)
        self.assertIn("删除版本 v1", html)       # 删除前的确认文案

    def test_question_delete_cascades_versions(self):
        self.client.post(f"/questions/{self.question_id}/answer/versions",
                         data={"detail": f"/questions/{self.question_id}"})
        self.client.post(f"/questions/{self.question_id}/delete", data={})
        with db.db() as conn:
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM answer_versions WHERE question_id = ?",
                (self.question_id,)).fetchone())


if __name__ == "__main__":
    unittest.main()
