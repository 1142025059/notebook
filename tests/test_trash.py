import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app.db as db
from app import trash
from app.main import app
from app.questions import get_question


class TrashServiceTest(unittest.TestCase):
    """垃圾箱服务：删除进箱、恢复还原、满了直接彻底删除。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = patch.object(db, "DB_PATH", Path(self.tmp.name) / "test.db")
        self.patch.start()
        db.init_db()
        with db.db() as conn:
            self.category_id = conn.execute(
                "INSERT INTO modules (name, sort_order, created_at) VALUES ('Agent', 0, ?)",
                (db.now(),),
            ).lastrowid
            ts = db.now()
            self.question_id = conn.execute(
                "INSERT INTO questions (module_id, title, status, created_at, updated_at) "
                "VALUES (?, '什么是 ReAct？', 'wrong', ?, ?)",
                (self.category_id, ts, ts),
            ).lastrowid
            conn.execute(
                "INSERT INTO answers (question_id, content, created_at, updated_at) "
                "VALUES (?, '边想边做', ?, ?)",
                (self.question_id, ts, ts),
            )
            conn.execute(
                "INSERT INTO answer_versions (question_id, content, created_at) "
                "VALUES (?, '旧回答', ?)",
                (self.question_id, ts),
            )
            conn.execute(
                "INSERT INTO reviews (question_id, score, comment, standard_answer, "
                "core_idea, created_at) VALUES (?, 4, '不错', '标准回答', '先想再做', ?)",
                (self.question_id, ts),
            )
            conn.execute(
                "INSERT INTO review_versions (question_id, score, comment, "
                "standard_answer, created_at) VALUES (?, 3, '旧评语', '旧标准', ?)",
                (self.question_id, ts),
            )
            conn.execute(
                "INSERT INTO review_debates (question_id, role, content, created_at) "
                "VALUES (?, 'user', '为什么只有 4 分？', ?)",
                (self.question_id, ts),
            )
            conn.execute(
                "INSERT INTO question_views (question_id, viewed_at) VALUES (?, ?)",
                (self.question_id, ts),
            )
            self.summary_id = conn.execute(
                "INSERT INTO knowledge_summaries (module_id, title, content, created_at, "
                "updated_at) VALUES (?, 'ReAct 笔记', '# 正文\n\n先想再做', ?, ?)",
                (self.category_id, ts, ts),
            ).lastrowid
            session_id = conn.execute(
                "INSERT INTO qa_sessions (summary_id, name, created_at, updated_at) "
                "VALUES (?, 'ReAct 笔记', ?, ?)",
                (self.summary_id, ts, ts),
            ).lastrowid
            conn.execute(
                "INSERT INTO qa_chat_messages (session_id, role, content, created_at) "
                "VALUES (?, 'user', '它和 Plan-and-Execute 的区别？', ?)",
                (session_id, ts),
            )

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_move_question_snapshots_and_restores_everything(self):
        with db.db() as conn:
            result = trash.move_question(conn, self.question_id)
            self.assertTrue(result["trashed"])
            self.assertEqual(result["count"], 1)
            self.assertIsNone(get_question(conn, self.question_id))
            self.assertEqual(trash.count_items(conn), 1)
            item = trash.list_items(conn)[0]
            self.assertEqual(item["kind"], "question")
            self.assertEqual(item["category"], "Agent")

        with db.db() as conn:
            restored = trash.restore(conn, item["id"])
        self.assertEqual(restored["kind"], "question")
        self.assertEqual(restored["target_id"], self.question_id)
        self.assertFalse(restored["category_fallback"])

        with db.db() as conn:
            question = get_question(conn, self.question_id)
            self.assertIsNotNone(question)
            self.assertEqual(question["status"], "wrong")
            self.assertEqual(conn.execute(
                "SELECT content FROM answers WHERE question_id = ?",
                (self.question_id,)).fetchone()["content"], "边想边做")
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS c FROM answer_versions WHERE question_id = ?",
                (self.question_id,)).fetchone()["c"], 1)
            self.assertEqual(conn.execute(
                "SELECT score FROM reviews WHERE question_id = ?",
                (self.question_id,)).fetchone()["score"], 4)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS c FROM review_versions WHERE question_id = ?",
                (self.question_id,)).fetchone()["c"], 1)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS c FROM review_debates WHERE question_id = ?",
                (self.question_id,)).fetchone()["c"], 1)
            self.assertIsNotNone(conn.execute(
                "SELECT 1 FROM question_views WHERE question_id = ?",
                (self.question_id,)).fetchone())
            self.assertEqual(trash.count_items(conn), 0)

    def test_move_summary_restores_article_and_qa_session(self):
        with db.db() as conn:
            result = trash.move_summary(conn, self.summary_id)
            self.assertTrue(result["trashed"])
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM knowledge_summaries WHERE id = ?",
                (self.summary_id,)).fetchone())
            # 总结的 AI 问答会话跟着级联删掉，快照里要留着
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM qa_sessions WHERE summary_id = ?",
                (self.summary_id,)).fetchone())
            item = trash.list_items(conn)[0]

        with db.db() as conn:
            restored = trash.restore(conn, item["id"])
            self.assertEqual(restored["kind"], "summary")
            summary = conn.execute(
                "SELECT * FROM knowledge_summaries WHERE id = ?",
                (restored["target_id"],)).fetchone()
            self.assertEqual(summary["title"], "ReAct 笔记")
            self.assertIn("先想再做", summary["content"])
            session = conn.execute(
                "SELECT * FROM qa_sessions WHERE summary_id = ?",
                (restored["target_id"],)).fetchone()
            self.assertIsNotNone(session)
            messages = conn.execute(
                "SELECT * FROM qa_chat_messages WHERE session_id = ?",
                (session["id"],)).fetchall()
            self.assertEqual(len(messages), 1)
            self.assertIn("Plan-and-Execute", messages[0]["content"])

    def test_move_summary_keeps_view_history(self):
        with db.db() as conn:
            conn.execute(
                "INSERT INTO summary_views (summary_id, viewed_at) VALUES (?, ?)",
                (self.summary_id, "2026-01-01 08:00:00.000000"),
            )
            result = trash.move_summary(conn, self.summary_id)
            self.assertTrue(result["trashed"])
            # 总结删掉后浏览记录级联删除，快照里留着
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM summary_views WHERE summary_id = ?",
                (self.summary_id,)).fetchone())
        with db.db() as conn:
            item = trash.list_items(conn)[0]
            restored = trash.restore(conn, item["id"])
            view = conn.execute(
                "SELECT viewed_at FROM summary_views WHERE summary_id = ?",
                (restored["target_id"],)).fetchone()
            self.assertIsNotNone(view)
            self.assertEqual(view["viewed_at"], "2026-01-01 08:00:00.000000")

    def test_full_trash_deletes_directly(self):
        with db.db() as conn:
            ts = db.now()
            second = conn.execute(
                "INSERT INTO questions (module_id, title, created_at, updated_at) "
                "VALUES (?, '第二题', ?, ?)",
                (self.category_id, ts, ts),
            ).lastrowid
            trash.set_capacity(conn, "1")
            first = trash.move_question(conn, self.question_id)
            self.assertTrue(first["trashed"])
            full = trash.move_question(conn, second)
            self.assertTrue(full["ok"])
            self.assertFalse(full["trashed"])
            self.assertTrue(full["full"])
            self.assertEqual(trash.count_items(conn), 1)
            self.assertIsNone(get_question(conn, second))
            # 满箱时删除的回执要明确说「直接彻底删除」
            note = trash.move_note(full)
            self.assertIn("垃圾箱已满", note)
            self.assertIn("彻底删除", note)

    def test_purge_and_clear_are_permanent(self):
        with db.db() as conn:
            trash.move_question(conn, self.question_id)
            trash.move_summary(conn, self.summary_id)
            items = trash.list_items(conn)
            self.assertEqual(len(items), 2)
            self.assertTrue(trash.purge(conn, items[0]["id"]))
            self.assertFalse(trash.purge(conn, items[0]["id"]))
            self.assertEqual(trash.clear(conn), 1)
            self.assertEqual(trash.count_items(conn), 0)
        with db.db() as conn:
            self.assertIsNone(get_question(conn, self.question_id))
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM knowledge_summaries WHERE id = ?",
                (self.summary_id,)).fetchone())

    def test_capacity_setting_and_validation(self):
        with db.db() as conn:
            self.assertEqual(trash.get_capacity(conn), trash.DEFAULT_CAPACITY)
            self.assertEqual(trash.set_capacity(conn, "12"), 12)
            self.assertEqual(trash.get_capacity(conn), 12)
            self.assertEqual(trash.set_capacity(conn, 9999), trash.MAX_CAPACITY)
            self.assertEqual(trash.set_capacity(conn, "0"), trash.MIN_CAPACITY)
            with self.assertRaises(trash.TrashError):
                trash.set_capacity(conn, "五十")

    def test_state_counts_full_and_over(self):
        with db.db() as conn:
            trash.set_capacity(conn, "2")
            state = trash.state(conn)
            self.assertFalse(state["full"])
            self.assertEqual(state["remaining"], 2)
            trash.move_question(conn, self.question_id)
            trash.move_summary(conn, self.summary_id)
            state = trash.state(conn)
            self.assertTrue(state["full"])
            self.assertEqual(state["percent"], 100)
            trash.set_capacity(conn, "1")
            state = trash.state(conn)
            self.assertTrue(state["over"])
            self.assertTrue(state["full"])

    def test_restore_after_category_deleted_falls_back(self):
        with db.db() as conn:
            trash.move_question(conn, self.question_id)
            trash.move_summary(conn, self.summary_id)
            # 内容都挪走后分类就空了，可以被删掉
            conn.execute("DELETE FROM modules WHERE id = ?", (self.category_id,))
            item = [i for i in trash.list_items(conn) if i["kind"] == "question"][0]
        with db.db() as conn:
            restored = trash.restore(conn, item["id"])
            self.assertTrue(restored["category_fallback"])
            row = conn.execute(
                "SELECT m.name FROM questions q JOIN modules m ON m.id = q.module_id "
                "WHERE q.id = ?", (restored["target_id"],)).fetchone()
            self.assertEqual(row["name"], trash.FALLBACK_CATEGORY)

    def test_move_missing_question_is_noop(self):
        with db.db() as conn:
            result = trash.move_question(conn, 9999)
            self.assertFalse(result["ok"])
            self.assertEqual(trash.count_items(conn), 0)
            self.assertEqual(trash.move_note(result), "")


class TrashRoutesTest(unittest.TestCase):
    """页面链路：侧栏入口、删除确认措辞、恢复 / 彻底删除。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = patch.object(db, "DB_PATH", Path(self.tmp.name) / "test.db")
        self.patch.start()
        self.client = TestClient(app)
        self.client.__enter__()
        with db.db() as conn:
            self.category_id = conn.execute(
                "INSERT INTO modules (name, sort_order, created_at) VALUES ('MySQL', 0, ?)",
                (db.now(),),
            ).lastrowid
            ts = db.now()
            self.question_id = conn.execute(
                "INSERT INTO questions (module_id, title, created_at, updated_at) "
                "VALUES (?, 'MySQL 索引下推是什么？', ?, ?)",
                (self.category_id, ts, ts),
            ).lastrowid
            self.summary_id = conn.execute(
                "INSERT INTO knowledge_summaries (module_id, title, content, created_at, "
                "updated_at) VALUES (?, '索引笔记', '# 正文', ?, ?)",
                (self.category_id, ts, ts),
            ).lastrowid

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.patch.stop()
        self.tmp.cleanup()

    def test_sidebar_has_trash_and_page_renders(self):
        html = self.client.get("/trash").text
        self.assertIn('href="/trash"', self.client.get("/").text)
        self.assertIn("垃圾箱", html)
        self.assertIn("垃圾箱是空的", html)
        # 垃圾箱页不能再把「题库」点亮
        self.assertNotIn('class="nav-link active" href="/"', html)
        self.assertIn('class="nav-link active" href="/trash"', html)

    def test_delete_question_confirm_says_recoverable(self):
        html = self.client.get(f"/categories/{self.category_id}").text
        self.assertIn("会放进垃圾箱，可以恢复", html)
        self.assertNotIn("直接彻底删除这道题", html)

    def test_full_trash_confirm_warns_direct_delete(self):
        with db.db() as conn:
            conn.execute(
                "INSERT INTO app_settings (key, value) VALUES ('trash_capacity', '1')")
            trash.move_summary(conn, self.summary_id)
        html = self.client.get(f"/categories/{self.category_id}").text
        self.assertIn("垃圾箱已满（1/1）", html)
        self.assertIn("直接彻底删除这道题", html)
        self.assertNotIn("会放进垃圾箱，可以恢复", html)

    def test_delete_then_restore_from_trash_page(self):
        res = self.client.post(f"/questions/{self.question_id}/delete",
                               data={"back": f"/categories/{self.category_id}"},
                               follow_redirects=False)
        self.assertEqual(res.status_code, 303)
        self.assertIn("note=", res.headers["location"])
        html = self.client.get("/trash").text
        self.assertIn("MySQL 索引下推是什么？", html)
        self.assertIn("题目", html)

        item_id = trash_item_id(self.client)
        res = self.client.post(f"/trash/{item_id}/restore", follow_redirects=False)
        self.assertEqual(res.status_code, 303)
        self.assertIn("note=", res.headers["location"])
        with db.db() as conn:
            self.assertIsNotNone(get_question(conn, self.question_id))
        self.assertIn("垃圾箱是空的", self.client.get("/trash").text)

    def test_permanent_delete_from_trash(self):
        self.client.post(f"/questions/{self.question_id}/delete", data={})
        item_id = trash_item_id(self.client)
        res = self.client.post(f"/trash/{item_id}/delete", follow_redirects=False)
        self.assertEqual(res.status_code, 303)
        self.assertIn("note=", res.headers["location"])
        with db.db() as conn:
            self.assertIsNone(get_question(conn, self.question_id))
            self.assertEqual(trash.count_items(conn), 0)

    def test_summary_delete_goes_to_trash(self):
        res = self.client.post(f"/summaries/{self.summary_id}/delete",
                               data={"back": f"/summaries/categories/{self.category_id}"},
                               follow_redirects=False)
        self.assertEqual(res.status_code, 303)
        with db.db() as conn:
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM knowledge_summaries WHERE id = ?",
                (self.summary_id,)).fetchone())
            self.assertEqual(trash.count_items(conn), 1)
        self.assertIn("知识总结", self.client.get("/trash").text)

    def test_capacity_form_saves(self):
        res = self.client.post("/trash/capacity", data={"value": "8"},
                               follow_redirects=False)
        self.assertEqual(res.status_code, 303)
        with db.db() as conn:
            self.assertEqual(trash.get_capacity(conn), 8)
        res = self.client.post("/trash/capacity", data={"value": "abc"},
                               follow_redirects=False)
        self.assertIn("error=", res.headers["location"])

    def test_clear_trash(self):
        self.client.post(f"/questions/{self.question_id}/delete", data={})
        res = self.client.post("/trash/clear", follow_redirects=False)
        self.assertEqual(res.status_code, 303)
        self.assertIn("note=", res.headers["location"])
        self.assertIn("垃圾箱是空的", self.client.get("/trash").text)

    def test_set_cascade_moves_questions_to_trash(self):
        with db.db() as conn:
            set_id = conn.execute(
                "INSERT INTO question_sets (name, created_at, updated_at) "
                "VALUES ('一面', ?, ?)", (db.now(), db.now()),
            ).lastrowid
            conn.execute("UPDATE questions SET set_id = ? WHERE id = ?",
                         (set_id, self.question_id))
        res = self.client.post(f"/lists/{set_id}/delete", data={"cascade": "1"},
                               follow_redirects=False)
        self.assertEqual(res.status_code, 303)
        self.assertIn("note=", res.headers["location"])
        with db.db() as conn:
            self.assertEqual(trash.count_items(conn), 1)
            self.assertIsNone(get_question(conn, self.question_id))


def trash_item_id(client) -> int:
    with db.db() as conn:
        return conn.execute("SELECT id FROM trash_items ORDER BY id DESC LIMIT 1").fetchone()["id"]


if __name__ == "__main__":
    unittest.main()
