import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app.db as db
from app.questions import (QuestionError, create_questions, ensure_question_set,
                           save_answer)


class QuestionServiceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = patch.object(db, "DB_PATH", Path(self.tmp.name) / "test.db")
        self.patch.start()
        db.init_db()
        with db.db() as conn:
            self.category_id = conn.execute(
                "INSERT INTO modules (name, sort_order, created_at) VALUES ('Redis', 0, ?)",
                (db.now(),),
            ).lastrowid

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_create_cleans_title_and_reuses_set(self):
        with db.db() as conn:
            result = create_questions(conn, [
                {"category_id": self.category_id, "title": "\n#\n题目 A\n"},
            ], "批次")
            qid = result["created"][0][0]
            row = conn.execute("SELECT * FROM questions WHERE id = ?", (qid,)).fetchone()
            self.assertEqual(row["title"], "题目 A")
            self.assertEqual(row["status"], "normal")
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS c FROM question_sets WHERE name = '批次'"
            ).fetchone()["c"], 1)

            create_questions(conn, [
                {"category_id": self.category_id, "title": "题目 B"},
            ], "批次")
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS c FROM question_sets WHERE name = '批次'"
            ).fetchone()["c"], 1)

    def test_invalid_rows_do_not_write(self):
        with db.db() as conn:
            with self.assertRaises(QuestionError):
                create_questions(conn, [{"category_id": self.category_id, "title": "  "}], "")
            with self.assertRaises(QuestionError):
                create_questions(conn, [{"category_id": 9999, "title": "题目"}], "")
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS c FROM questions"
            ).fetchone()["c"], 0)

    def test_save_answer_is_idempotent(self):
        with db.db() as conn:
            qid = create_questions(conn, [
                {"category_id": self.category_id, "title": "题目"},
            ])["created"][0][0]
            self.assertEqual(save_answer(conn, qid, "回答"), "saved")
            conn.execute(
                "UPDATE answers SET updated_at = '2000-01-01 00:00:00' WHERE question_id = ?",
                (qid,),
            )
            conn.execute(
                "UPDATE questions SET updated_at = '2000-01-01 00:00:00' WHERE id = ?",
                (qid,),
            )
            self.assertEqual(save_answer(conn, qid, "回答"), "same")
            self.assertEqual(conn.execute(
                "SELECT updated_at FROM answers WHERE question_id = ?", (qid,)
            ).fetchone()["updated_at"], "2000-01-01 00:00:00")
            self.assertEqual(conn.execute(
                "SELECT updated_at FROM questions WHERE id = ?", (qid,)
            ).fetchone()["updated_at"], "2000-01-01 00:00:00")

    def test_ensure_question_set(self):
        with db.db() as conn:
            self.assertIsNone(ensure_question_set(conn, "  "))
            first = ensure_question_set(conn, "清单")
            second = ensure_question_set(conn, "清单")
            self.assertEqual(first, second)


if __name__ == "__main__":
    unittest.main()