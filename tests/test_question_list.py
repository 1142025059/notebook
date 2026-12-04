import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app.db as db
from app.main import app
from app.questions import ensure_question_set


class QuestionListSourceTest(unittest.TestCase):
    """题目列表：有来源清单的题目要把来源显示出来，没有的不显示。"""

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
            set_id = ensure_question_set(conn, "某公司一面")
            ts = db.now()
            self.with_source = conn.execute(
                "INSERT INTO questions (module_id, set_id, title, created_at, updated_at) "
                "VALUES (?, ?, '带来源的题目', ?, ?)",
                (self.category_id, set_id, ts, ts),
            ).lastrowid
            self.no_source = conn.execute(
                "INSERT INTO questions (module_id, title, created_at, updated_at) "
                "VALUES (?, '手动新建的题目', ?, ?)",
                (self.category_id, ts, ts),
            ).lastrowid

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.patch.stop()
        self.tmp.cleanup()

    def test_category_list_shows_source(self):
        html = self.client.get(f"/categories/{self.category_id}").text
        self.assertIn('href="/lists/', html)
        self.assertIn("来源：某公司一面", html)
        # 一题有来源、一题没有 → 只出现一次来源链接
        self.assertEqual(html.count("来源："), 1)

    def test_overview_list_shows_source(self):
        html = self.client.get("/overview").text
        self.assertIn("来源：某公司一面", html)
        self.assertEqual(html.count("来源："), 1)


if __name__ == "__main__":
    unittest.main()
