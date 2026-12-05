import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app.db as db
from app.main import app


class QuestionDeleteTest(unittest.TestCase):
    """题目详情页也能直接删题：删完回原来的分类 / 清单，回答和评审级联删掉。"""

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
            set_id = conn.execute(
                "INSERT INTO question_sets (name, created_at, updated_at) VALUES ('一面', ?, ?)",
                (db.now(), db.now()),
            ).lastrowid
            self.set_id = set_id
            ts = db.now()
            self.question_id = conn.execute(
                "INSERT INTO questions (module_id, set_id, title, created_at, updated_at) "
                "VALUES (?, ?, '什么是 Agent？', ?, ?)",
                (self.category_id, set_id, ts, ts),
            ).lastrowid
            conn.execute(
                "INSERT INTO answers (question_id, content, created_at, updated_at) "
                "VALUES (?, '我的回答', ?, ?)",
                (self.question_id, ts, ts),
            )
            conn.execute(
                "INSERT INTO reviews (question_id, score, comment, standard_answer, created_at) "
                "VALUES (?, 3, '评语', '标准回答', ?)",
                (self.question_id, ts),
            )

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.patch.stop()
        self.tmp.cleanup()

    def test_detail_page_has_delete_form(self):
        html = self.client.get(f"/questions/{self.question_id}").text
        self.assertIn(f'action="/questions/{self.question_id}/delete"', html)
        self.assertIn("确定删除这道题", html)

    def test_delete_from_detail_returns_to_origin(self):
        back = f"/lists/{self.set_id}"
        res = self.client.post(f"/questions/{self.question_id}/delete",
                               data={"back": back}, follow_redirects=False)
        self.assertEqual(res.status_code, 303)
        # 回到原列表，并带回「已放进垃圾箱」的回执
        self.assertTrue(res.headers["location"].startswith(back))
        self.assertIn("note=", res.headers["location"])
        with db.db() as conn:
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM questions WHERE id = ?", (self.question_id,)).fetchone())
            for table in ("answers", "reviews"):
                self.assertIsNone(conn.execute(
                    f"SELECT 1 FROM {table} WHERE question_id = ?",
                    (self.question_id,)).fetchone())

    def test_delete_falls_back_to_category(self):
        res = self.client.post(f"/questions/{self.question_id}/delete",
                               data={}, follow_redirects=False)
        self.assertEqual(res.status_code, 303)
        self.assertTrue(
            res.headers["location"].startswith(f"/categories/{self.category_id}"))
        self.assertIn("note=", res.headers["location"])


class ReviewCoreIdeaTest(unittest.TestCase):
    """核心思路：和评价 / 标准回答同一套折叠块，挂在标准回答之后，也能人工改。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = patch.object(db, "DB_PATH", Path(self.tmp.name) / "test.db")
        self.patch.start()
        self.client = TestClient(app)
        self.client.__enter__()
        with db.db() as conn:
            module_id = conn.execute(
                "INSERT INTO modules (name, sort_order, created_at) VALUES ('网络', 0, ?)",
                (db.now(),),
            ).lastrowid
            ts = db.now()
            self.question_id = conn.execute(
                "INSERT INTO questions (module_id, title, created_at, updated_at) "
                "VALUES (?, 'TCP 拥塞控制怎么走？', ?, ?)",
                (module_id, ts, ts),
            ).lastrowid
            conn.execute(
                "INSERT INTO reviews (question_id, score, comment, standard_answer, "
                "core_idea, created_at) VALUES (?, 3, '评语', '标准回答', "
                "'1. cwnd 指数增长\n2. 丢包减半', ?)",
                (self.question_id, ts),
            )

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.patch.stop()
        self.tmp.cleanup()

    def test_core_idea_is_shown_on_detail_page(self):
        html = self.client.get(f"/questions/{self.question_id}").text
        self.assertIn("核心思路", html)
        self.assertIn("cwnd 指数增长", html)
        # 和评价 / 标准回答同一套折叠块，且排在标准回答之后
        self.assertLess(html.index("标准回答</span>"), html.index("核心思路</span>"))
        label = html.index('核心思路</span>')
        self.assertIn('class="fold"', html[label - 200:label])

    def test_core_idea_can_be_edited_manually(self):
        res = self.client.post(
            f"/questions/{self.question_id}/review/save",
            data={"score": 3, "comment": "评语", "standard_answer": "标准回答",
                  "core_idea": "1. 只有一句"},
            follow_redirects=False,
        )
        self.assertEqual(res.status_code, 303)
        with db.db() as conn:
            row = conn.execute("SELECT core_idea FROM reviews WHERE question_id = ?",
                               (self.question_id,)).fetchone()
        self.assertEqual(row["core_idea"], "1. 只有一句")


if __name__ == "__main__":
    unittest.main()
