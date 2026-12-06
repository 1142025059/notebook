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


class QuestionListSortTest(unittest.TestCase):
    """总览排序：按模型打分从低到高，未打分按 -1 分算、排在所有已打分题目之后。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = patch.object(db, "DB_PATH", Path(self.tmp.name) / "test.db")
        self.patch.start()
        self.client = TestClient(app)
        self.client.__enter__()
        with db.db() as conn:
            category_id = conn.execute(
                "INSERT INTO modules (name, sort_order, created_at) VALUES ('Redis', 0, ?)",
                (db.now(),),
            ).lastrowid
            ts = db.now()
            # 三题都已打分，一题没打分；更新时间特意排成与分数相反的顺序，
            # 确保看到的是「按分数」而不是碰巧按更新时间
            self.ids = {}
            for title, score, minute in (
                ("五分题", 5, "10"), ("零分题", 0, "09"), ("三分题", 3, "08"),
            ):
                qid = conn.execute(
                    "INSERT INTO questions (module_id, title, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?)",
                    (category_id, title, f"2026-01-01 00:{minute}:00",
                     f"2026-01-01 00:{minute}:00"),
                ).lastrowid
                conn.execute(
                    "INSERT INTO reviews (question_id, score, comment, standard_answer, created_at) "
                    "VALUES (?, ?, '', '', ?)",
                    (qid, score, ts),
                )
                self.ids[title] = qid
            self.ids["未打分题"] = conn.execute(
                "INSERT INTO questions (module_id, title, created_at, updated_at) "
                "VALUES (?, '未打分题', ?, ?)",
                (category_id, "2026-01-01 00:11:00", "2026-01-01 00:11:00"),
            ).lastrowid

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.patch.stop()
        self.tmp.cleanup()

    def test_sort_by_score_low_to_high(self):
        html = self.client.get("/overview?status=normal&sort=score").text
        order = [html.index(t) for t in ("零分题", "三分题", "五分题", "未打分题")]
        self.assertEqual(order, sorted(order))
        # 未打分的题明确标出来，不再只是一个空位
        self.assertIn("未评分", html)

    def test_sort_kept_in_tabs_and_back_link(self):
        html = self.client.get("/overview?status=normal&sort=score").text
        self.assertIn("sort=score", html)

    def test_default_sort_is_updated_at(self):
        html = self.client.get("/overview?status=normal").text
        # 默认按更新时间倒序：最后更新的「未打分题」排最前
        self.assertLess(html.index("未打分题"), html.index("五分题"))

    def test_unknown_sort_falls_back_to_default(self):
        html = self.client.get("/overview?status=normal&sort=bogus").text
        self.assertLess(html.index("未打分题"), html.index("五分题"))


if __name__ == "__main__":
    unittest.main()
