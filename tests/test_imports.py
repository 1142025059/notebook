import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app.db as db
from app.imports import (BatchError, approve_all_pending, approve_batch, approve_item,
                         clear_processed_batches, delete_batch, delete_item, get_batch,
                         get_batch_detail, reject_batch, save_item, stage_questions,
                         stage_summaries)


class ImportApprovalTest(unittest.TestCase):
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

    def test_stage_questions_fingerprint(self):
        with db.db() as conn:
            payload = [
                {"title": "新题一", "answer": "答案一"},
                {"title": "新题二"},
            ]
            first = stage_questions(conn, "Redis", payload, label="批次")
            self.assertFalse(first["existing"])
            self.assertEqual(first["counts"]["total"], 2)

            again = stage_questions(conn, "Redis", payload, label="批次")
            self.assertTrue(again["existing"])
            self.assertEqual(first["id"], again["id"])
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS c FROM import_batches"
            ).fetchone()["c"], 1)

    def test_save_approve_delete_and_idempotency(self):
        with db.db() as conn:
            batch = stage_questions(conn, self.category_id, [
                {"title": "题目一", "answer": "回答一"},
                {"title": "题目二"},
            ], label="清单")
            items = get_batch_detail(conn, batch["id"])["items"]
            first_id, second_id = items[0]["id"], items[1]["id"]

            save_item(conn, first_id, self.category_id, "题目一（改）", "回答一（改）")
            result = approve_item(conn, first_id)
            self.assertFalse(result["already"])
            again = approve_item(conn, first_id)
            self.assertTrue(again["already"])
            self.assertEqual(result["target_id"], again["target_id"])

            q = conn.execute(
                "SELECT * FROM questions WHERE id = ?", (result["target_id"],)
            ).fetchone()
            self.assertEqual(q["title"], "题目一（改）")
            self.assertEqual(conn.execute(
                "SELECT content FROM answers WHERE question_id = ?", (q["id"],)
            ).fetchone()["content"], "回答一（改）")

            deleted = delete_item(conn, second_id)
            self.assertFalse(deleted["batch_deleted"])
            batch_row = get_batch(conn, batch["id"])
            self.assertEqual(batch_row["status"], "completed")
            self.assertEqual(batch_row["counts"]["approved"], 1)
            self.assertEqual(batch_row["counts"]["total"], 1)

    def test_delete_last_item_removes_batch(self):
        with db.db() as conn:
            batch = stage_questions(conn, self.category_id, [{"title": "唯一一条"}])
            item_id = get_batch_detail(conn, batch["id"])["items"][0]["id"]
            result = delete_item(conn, item_id)
            self.assertTrue(result["batch_deleted"])
            self.assertIsNone(get_batch(conn, batch["id"]))

    def test_reject_batch(self):
        with db.db() as conn:
            batch = stage_questions(conn, self.category_id, [
                {"title": "题目一"}, {"title": "题目二"},
            ])
            count = reject_batch(conn, batch["id"])
            self.assertEqual(count, 2)
            row = get_batch(conn, batch["id"])
            self.assertEqual(row["status"], "rejected")
            self.assertEqual(row["counts"]["skipped"], 2)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS c FROM questions"
            ).fetchone()["c"], 0)

    def test_approve_batch(self):
        with db.db() as conn:
            batch = stage_questions(conn, self.category_id, [
                {"title": "题目一"}, {"title": "题目二"},
            ], label="整批")
            result = approve_batch(conn, batch["id"])
            self.assertEqual(result["approved"], 2)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS c FROM questions"
            ).fetchone()["c"], 2)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS c FROM question_sets WHERE name = '整批'"
            ).fetchone()["c"], 1)

    def test_approve_all_pending(self):
        """列表页「全部入库」把所有待审批批次一起通过，已处理批次不受影响。"""
        with db.db() as conn:
            first = stage_questions(conn, self.category_id, [
                {"title": "题目一"}, {"title": "题目二"},
            ], label="清单A")
            second = stage_summaries(conn, self.category_id, [
                {"title": "总结一", "content": "正文"},
            ], label="清单B")
            done = stage_questions(conn, self.category_id, [{"title": "已处理"}])
            approve_batch(conn, done["id"])

            result = approve_all_pending(conn)
            self.assertEqual(result["batches"], 2)
            self.assertEqual(result["approved"], 3)
            self.assertEqual(get_batch(conn, first["id"])["status"], "completed")
            self.assertEqual(get_batch(conn, second["id"])["status"], "completed")
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS c FROM questions"
            ).fetchone()["c"], 3)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS c FROM knowledge_summaries"
            ).fetchone()["c"], 1)
            # 没有待审批时再点一次是空操作
            again = approve_all_pending(conn)
            self.assertEqual(again["batches"], 0)
            self.assertEqual(again["approved"], 0)

    def test_delete_processed_batch_keeps_content(self):
        with db.db() as conn:
            batch = stage_questions(conn, self.category_id, [
                {"title": "保留题目"},
            ], label="清单")
            approve_batch(conn, batch["id"])
            delete_batch(conn, batch["id"])
            self.assertIsNone(get_batch(conn, batch["id"]))
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS c FROM questions"
            ).fetchone()["c"], 1)

            pending = stage_questions(conn, self.category_id, [{"title": "待审批"}])
            with self.assertRaises(BatchError):
                delete_batch(conn, pending["id"])

    def test_clear_processed_batches(self):
        with db.db() as conn:
            done = stage_questions(conn, self.category_id, [{"title": "已入库"}], label="完成")
            approve_batch(conn, done["id"])
            rejected = stage_questions(conn, self.category_id, [{"title": "已驳回"}])
            reject_batch(conn, rejected["id"])
            pending = stage_questions(conn, self.category_id, [{"title": "待审批"}])

            self.assertEqual(clear_processed_batches(conn), 2)
            self.assertIsNone(get_batch(conn, done["id"]))
            self.assertIsNone(get_batch(conn, rejected["id"]))
            self.assertIsNotNone(get_batch(conn, pending["id"]))
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS c FROM questions"
            ).fetchone()["c"], 1)

    def test_summary_stage_and_approve(self):
        with db.db() as conn:
            batch = stage_summaries(conn, "Redis", [
                {"title": "知识总结一", "content": "正文内容"},
            ])
            item_id = get_batch_detail(conn, batch["id"])["items"][0]["id"]
            result = approve_item(conn, item_id)
            self.assertFalse(result["already"])
            row = conn.execute(
                "SELECT * FROM knowledge_summaries WHERE id = ?", (result["target_id"],)
            ).fetchone()
            self.assertEqual(row["title"], "知识总结一")
            self.assertEqual(row["content"], "正文内容")
            self.assertEqual(row["source"], "mcp")

    def test_provenance_recorded_and_copied_to_summary(self):
        """提交方 agent/model 落在批次上，审批入库时抄进知识总结，之后可追溯。"""
        with db.db() as conn:
            batch = stage_summaries(
                conn, "Redis", [{"title": "来源总结", "content": "正文"}],
                agent="  codex\n 0.5.0 ", model="gpt-6.2-sol",
            )
            self.assertEqual(batch["agent"], "codex 0.5.0")
            self.assertEqual(batch["model"], "gpt-6.2-sol")

            item_id = get_batch_detail(conn, batch["id"])["items"][0]["id"]
            result = approve_item(conn, item_id)
            row = conn.execute(
                "SELECT * FROM knowledge_summaries WHERE id = ?", (result["target_id"],)
            ).fetchone()
            self.assertEqual(row["agent"], "codex 0.5.0")
            self.assertEqual(row["model"], "gpt-6.2-sol")

    def test_provenance_is_truncated(self):
        with db.db() as conn:
            batch = stage_questions(conn, "Redis", [{"title": "长来源"}],
                                    agent="a" * 200, model="m" * 200)
            self.assertEqual(len(batch["agent"]), 80)
            self.assertEqual(len(batch["model"]), 80)

    def test_validation_and_state_errors(self):
        with db.db() as conn:
            with self.assertRaises(BatchError):
                stage_questions(conn, "不存在", [{"title": "题目"}])
            with self.assertRaises(BatchError):
                stage_summaries(conn, "Redis", [{"title": "总结", "content": "  "}])
            batch = stage_questions(conn, "Redis", [{"title": "题目"}])
            item_id = get_batch_detail(conn, batch["id"])["items"][0]["id"]
            approve_item(conn, item_id)
            with self.assertRaises(BatchError):
                save_item(conn, item_id, self.category_id, "改", "")
            with self.assertRaises(BatchError):
                delete_item(conn, item_id)

    def test_item_count_limit(self):
        """上限 1000 条：正好 1000 能进，1001 整批拒绝且不落任何数据。"""
        with db.db() as conn:
            full = stage_questions(conn, "Redis",
                                   [{"title": f"题{i}"} for i in range(1000)])
            self.assertEqual(full["counts"]["total"], 1000)

            with self.assertRaises(BatchError):
                stage_questions(conn, "Redis",
                                [{"title": f"超限{i}"} for i in range(1001)])
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS c FROM import_batches"
            ).fetchone()["c"], 1)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS c FROM import_items"
            ).fetchone()["c"], 1000)


if __name__ == "__main__":
    unittest.main()
