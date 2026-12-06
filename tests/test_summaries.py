import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app.db as db
from app.summaries import (SummaryError, create_summary, delete_summary,
                           get_summary, list_summaries, load_summary_categories,
                           next_summary, search_summaries, update_summary)


class SummaryServiceTest(unittest.TestCase):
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

    def test_create_read_update_delete(self):
        with db.db() as conn:
            sid = create_summary(conn, self.category_id, " 标题 ", "# 正文\n\n内容")
            row = get_summary(conn, sid)
            self.assertEqual(row["title"], "标题")
            self.assertEqual(row["content"], "# 正文\n\n内容")
            self.assertEqual(row["category_name"], "Redis")

            self.assertTrue(update_summary(conn, sid, self.category_id, "新标题", "新正文"))
            row = get_summary(conn, sid)
            self.assertEqual(row["title"], "新标题")
            self.assertEqual(row["content"], "新正文")

            self.assertTrue(delete_summary(conn, sid))
            self.assertIsNone(get_summary(conn, sid))

    def test_validation(self):
        with db.db() as conn:
            with self.assertRaises(SummaryError):
                create_summary(conn, self.category_id, "标题", "   ")
            with self.assertRaises(SummaryError):
                create_summary(conn, 9999, "标题", "正文")

    def test_counts_list_and_search(self):
        with db.db() as conn:
            create_summary(conn, self.category_id, "Redis AOF", "AOF 是日志追加")
            create_summary(conn, self.category_id, "Redis RDB", "RDB 是快照")
            categories = load_summary_categories(conn)
            self.assertEqual(categories[0]["total"], 2)
            self.assertEqual(len(list_summaries(conn, self.category_id)), 2)
            self.assertEqual(len(search_summaries(conn, q="AOF")), 1)
            self.assertEqual(len(search_summaries(conn, q="不存在")), 0)
    def test_next_summary_follows_list_order(self):
        with db.db() as conn:
            a = create_summary(conn, self.category_id, "第一篇", "正文 A")
            b = create_summary(conn, self.category_id, "第二篇", "正文 B")
            c = create_summary(conn, self.category_id, "第三篇", "正文 C")
            # 列表页顺序是 updated_at DESC, id DESC：c、b、a
            order = [r["id"] for r in list_summaries(conn, self.category_id)]
            self.assertEqual(order, [c, b, a])
            # 「下一个」= 列表里排在当前后面的那一篇
            self.assertEqual(next_summary(conn, c, self.category_id)["id"], b)
            self.assertEqual(next_summary(conn, b, self.category_id)["id"], a)
            # 最后一篇没有下一个
            self.assertIsNone(next_summary(conn, a, self.category_id))
            # 另一分类的条目不参与
            other = conn.execute(
                "INSERT INTO modules (name, sort_order, created_at) VALUES ('MySQL', 1, ?)",
                (db.now(),),
            ).lastrowid
            d = create_summary(conn, other, "别的分类", "正文 D")
            self.assertIsNone(next_summary(conn, d, other))
            self.assertEqual(next_summary(conn, b, self.category_id)["id"], a)
            # 不存在的条目
            self.assertIsNone(next_summary(conn, 9999, self.category_id))


if __name__ == "__main__":
    unittest.main()