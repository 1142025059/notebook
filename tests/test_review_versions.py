import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app.db as db
from app.main import app
from app.questions import (apply_review_version, create_review_version,
                           delete_review_version, list_review_versions)


class ReviewVersionTest(unittest.TestCase):
    """评审版本：用户主动持久化的只读快照。

    评审是「随时可改的一份」（人工编辑 / AI 重新填入 / 辩论修订都会改它），
    版本是「主动留下的若干份」：点一次记一个，之后改评审不影响它，
    它本身也不能被改，只能删除或拿来覆盖当前评审。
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
            # 另一道题：用来验证版本不能跨题操作
            self.other_id = conn.execute(
                "INSERT INTO questions (module_id, title, created_at, updated_at) "
                "VALUES (?, '另一道题', ?, ?)",
                (self.category_id, ts, ts),
            ).lastrowid
        self.detail = f"/questions/{self.question_id}"
        self.save_review(score=3, comment="第一版评价", standard_answer="标准答案 A",
                         core_idea="思路 A")

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.patch.stop()
        self.tmp.cleanup()

    def save_review(self, score, comment, standard_answer="", core_idea=""):
        res = self.client.post(
            f"{self.detail}/review/save",
            data={"score": score, "comment": comment,
                  "standard_answer": standard_answer, "core_idea": core_idea,
                  "detail": self.detail},
            follow_redirects=False,
        )
        self.assertEqual(res.status_code, 303)

    def current_review(self):
        with db.db() as conn:
            return dict(conn.execute(
                "SELECT * FROM reviews WHERE question_id = ?", (self.question_id,)
            ).fetchone())

    # ---------- 服务层 ----------

    def test_create_snapshots_whole_review(self):
        with db.db() as conn:
            self.assertEqual(create_review_version(conn, self.question_id), "saved")
            versions = list_review_versions(conn, self.question_id)
        self.assertEqual(len(versions), 1)
        self.assertEqual(versions[0]["no"], 1)
        self.assertEqual(versions[0]["score"], 3)
        self.assertEqual(versions[0]["comment"], "第一版评价")
        self.assertEqual(versions[0]["standard_answer"], "标准答案 A")
        self.assertEqual(versions[0]["core_idea"], "思路 A")

    def test_version_is_immune_to_later_edits(self):
        with db.db() as conn:
            create_review_version(conn, self.question_id)
        # 用户继续改当前评审：版本不受影响
        self.save_review(score=5, comment="改过的评价", standard_answer="标准答案 B")
        with db.db() as conn:
            versions = list_review_versions(conn, self.question_id)
        current = self.current_review()
        self.assertEqual(versions[0]["score"], 3)
        self.assertEqual(versions[0]["comment"], "第一版评价")
        self.assertEqual(current["score"], 5)
        self.assertEqual(current["comment"], "改过的评价")

    def test_duplicate_snapshot_not_recorded(self):
        with db.db() as conn:
            self.assertEqual(create_review_version(conn, self.question_id), "saved")
            self.assertEqual(create_review_version(conn, self.question_id), "same")
            self.assertEqual(len(list_review_versions(conn, self.question_id)), 1)

    def test_new_content_gets_new_version(self):
        with db.db() as conn:
            create_review_version(conn, self.question_id)
        self.save_review(score=5, comment="第二版评价")
        with db.db() as conn:
            self.assertEqual(create_review_version(conn, self.question_id), "saved")
            versions = list_review_versions(conn, self.question_id)
        # 最新的在前，版本号按时间从 1 开始
        self.assertEqual([v["no"] for v in versions], [2, 1])
        self.assertEqual([v["score"] for v in versions], [5, 3])

    def test_no_review_means_nothing_to_snapshot(self):
        with db.db() as conn:
            self.assertEqual(create_review_version(conn, self.other_id), "empty")
            self.assertEqual(list_review_versions(conn, self.other_id), [])

    def test_apply_overwrites_review_but_keeps_version(self):
        with db.db() as conn:
            create_review_version(conn, self.question_id)
            version_id = list_review_versions(conn, self.question_id)[0]["id"]
        self.save_review(score=5, comment="改过的评价", standard_answer="标准答案 B")

        with db.db() as conn:
            self.assertEqual(
                apply_review_version(conn, self.question_id, version_id), "applied")
            versions = list_review_versions(conn, self.question_id)
        current = self.current_review()
        self.assertEqual(current["score"], 3)
        self.assertEqual(current["comment"], "第一版评价")
        self.assertEqual(current["standard_answer"], "标准答案 A")
        # 版本原样保留，之后还能再覆盖回来
        self.assertEqual(len(versions), 1)
        self.assertEqual(versions[0]["comment"], "第一版评价")

    def test_apply_same_content_is_noop(self):
        with db.db() as conn:
            create_review_version(conn, self.question_id)
            version_id = list_review_versions(conn, self.question_id)[0]["id"]
            self.assertEqual(
                apply_review_version(conn, self.question_id, version_id), "same")

    def test_apply_keeps_evidence_consistent_with_score(self):
        """版本连 AI 逐点判定一起存，覆盖回来时分数和依据不会互相矛盾。"""
        with db.db() as conn:
            conn.execute(
                "UPDATE reviews SET key_points = ?, judgments = ?, score_reason = ? "
                "WHERE question_id = ?",
                ('[{"id": "p1", "point": "要点一"}]',
                 '[{"point_id": "p1", "status": "covered"}]',
                 "按规则算分", self.question_id),
            )
            create_review_version(conn, self.question_id)
            version_id = list_review_versions(conn, self.question_id)[0]["id"]
        # 人工把分数改掉：按现有口径会清掉证据
        self.save_review(score=5, comment="人工改成 5 分")
        self.assertEqual(self.current_review()["key_points"], "")

        with db.db() as conn:
            apply_review_version(conn, self.question_id, version_id)
        current = self.current_review()
        self.assertEqual(current["score"], 3)
        self.assertIn("要点一", current["key_points"])
        self.assertEqual(current["score_reason"], "按规则算分")

    def test_delete_version_keeps_review(self):
        with db.db() as conn:
            create_review_version(conn, self.question_id)
            version_id = list_review_versions(conn, self.question_id)[0]["id"]
            self.assertTrue(delete_review_version(conn, self.question_id, version_id))
            self.assertEqual(list_review_versions(conn, self.question_id), [])
        self.assertEqual(self.current_review()["comment"], "第一版评价")

    def test_version_belongs_to_its_question(self):
        with db.db() as conn:
            create_review_version(conn, self.question_id)
            version_id = list_review_versions(conn, self.question_id)[0]["id"]
            # 拿别的题去删/覆盖都不该生效
            self.assertFalse(delete_review_version(conn, self.other_id, version_id))
            self.assertEqual(
                apply_review_version(conn, self.other_id, version_id), "missing")
            self.assertEqual(len(list_review_versions(conn, self.question_id)), 1)

    def test_apply_creates_review_when_missing(self):
        """当前评审被清空后仍能用版本覆盖回来（版本是唯一来源）。"""
        with db.db() as conn:
            create_review_version(conn, self.question_id)
            version_id = list_review_versions(conn, self.question_id)[0]["id"]
            conn.execute("DELETE FROM reviews WHERE question_id = ?", (self.question_id,))
            self.assertEqual(
                apply_review_version(conn, self.question_id, version_id), "applied")
        self.assertEqual(self.current_review()["comment"], "第一版评价")

    # ---------- 路由 ----------

    def test_route_create_redirects_with_note(self):
        res = self.client.post(f"{self.detail}/review/versions",
                               data={"detail": self.detail}, follow_redirects=False)
        self.assertEqual(res.status_code, 303)
        self.assertIn("note=", res.headers["location"])
        self.assertIn("%E5%B7%B2%E6%8C%81%E4%B9%85%E5%8C%96", res.headers["location"])  # 已持久化
        with db.db() as conn:
            self.assertEqual(len(list_review_versions(conn, self.question_id)), 1)

    def test_route_create_from_editor_saves_then_snapshots(self):
        res = self.client.post(
            f"{self.detail}/review/versions?stay=1",
            data={"detail": self.detail, "score": "4", "comment": "编辑中的评价",
                  "standard_answer": "编辑中的标准答案", "core_idea": ""},
            follow_redirects=False)
        self.assertEqual(res.status_code, 303)
        self.assertIn("edit=review", res.headers["location"])
        with db.db() as conn:
            versions = list_review_versions(conn, self.question_id)
        self.assertEqual(versions[0]["score"], 4)
        self.assertEqual(versions[0]["comment"], "编辑中的评价")
        # 先落库再快照：当前评审也是这份内容
        current = self.current_review()
        self.assertEqual(current["score"], 4)
        self.assertEqual(current["comment"], "编辑中的评价")

    def test_route_create_from_editor_without_score_shows_error(self):
        res = self.client.post(
            f"{self.detail}/review/versions?stay=1",
            data={"detail": self.detail, "score": "", "comment": "没选分数"},
            follow_redirects=False)
        self.assertEqual(res.status_code, 303)
        self.assertIn("error=", res.headers["location"])
        with db.db() as conn:
            self.assertEqual(list_review_versions(conn, self.question_id), [])
        # 当前评审不受影响
        self.assertEqual(self.current_review()["comment"], "第一版评价")

    def test_route_create_without_review_shows_error(self):
        detail = f"/questions/{self.other_id}"
        res = self.client.post(f"{detail}/review/versions",
                               data={"detail": detail}, follow_redirects=False)
        self.assertEqual(res.status_code, 303)
        self.assertIn("error=", res.headers["location"])
        with db.db() as conn:
            self.assertEqual(list_review_versions(conn, self.other_id), [])

    def test_route_apply_and_delete(self):
        self.client.post(f"{self.detail}/review/versions", data={"detail": self.detail})
        with db.db() as conn:
            version_id = list_review_versions(conn, self.question_id)[0]["id"]
        self.save_review(score=5, comment="改过的评价")

        res = self.client.post(f"{self.detail}/review/versions/{version_id}/apply",
                               data={"detail": self.detail}, follow_redirects=False)
        self.assertEqual(res.status_code, 303)
        self.assertIn("note=", res.headers["location"])
        self.assertEqual(self.current_review()["comment"], "第一版评价")
        with db.db() as conn:
            self.assertEqual(len(list_review_versions(conn, self.question_id)), 1)

        res = self.client.post(f"{self.detail}/review/versions/{version_id}/delete",
                               data={"detail": self.detail}, follow_redirects=False)
        self.assertEqual(res.status_code, 303)
        self.assertIn("note=", res.headers["location"])
        with db.db() as conn:
            self.assertEqual(list_review_versions(conn, self.question_id), [])
        # 当前评审仍在
        self.assertEqual(self.current_review()["comment"], "第一版评价")

    def test_route_apply_missing_version_shows_error(self):
        res = self.client.post(f"{self.detail}/review/versions/999/apply",
                               data={"detail": self.detail}, follow_redirects=False)
        self.assertEqual(res.status_code, 303)
        self.assertIn("error=", res.headers["location"])

    # ---------- 页面 ----------

    def test_detail_page_has_persist_button_left_of_edit(self):
        html = self.client.get(self.detail).text
        persist = html.find("持久化评审")
        edit = html.find("编辑评审")
        self.assertNotEqual(persist, -1)
        self.assertNotEqual(edit, -1)
        self.assertLess(persist, edit)          # 在「编辑评审」左侧
        self.assertIn(f'action="{self.detail}/review/versions"', html)

    def test_detail_page_hides_persist_without_review(self):
        html = self.client.get(f"/questions/{self.other_id}").text
        self.assertNotIn("持久化评审", html)
        self.assertIn("填写评审", html)

    def test_edit_page_persist_button_uses_formaction(self):
        html = self.client.get(f"{self.detail}?edit=review").text
        self.assertIn(f'formaction="{self.detail}/review/versions?stay=1"', html)

    def test_detail_lists_versions_with_actions(self):
        self.client.post(f"{self.detail}/review/versions", data={"detail": self.detail})
        html = self.client.get(self.detail).text
        self.assertIn("持久化版本", html)
        self.assertIn("v1", html)
        self.assertIn("覆盖当前评审", html)
        self.assertIn("删除版本 v1", html)       # 删除前的确认文案
        self.assertIn("第一版评价", html)        # 版本正文可展开查看

    def test_question_delete_cascades_versions(self):
        self.client.post(f"{self.detail}/review/versions", data={"detail": self.detail})
        self.client.post(f"{self.detail}/delete", data={})
        with db.db() as conn:
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM review_versions WHERE question_id = ?",
                (self.question_id,)).fetchone())


if __name__ == "__main__":
    unittest.main()
