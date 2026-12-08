"""参考答案：一题一份、默认折叠、可生成 / 编辑 / 持久化 / 辩论。

参考答案和评审是两件事：评审拿用户回答去对照打分，参考答案只看题目。这里验证
两件事互不依赖——只有参考答案也能用，改参考答案不动评审；反之亦然。
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app.db as db
from app.ai.reference_answer import ReferenceResult
from app.ai.reference_debate import DebateResult
from app import main as main_module
from app.main import app


def parse_sse(body: str):
    events = []
    for frame in body.split("\n\n"):
        ev, data = "message", ""
        for line in frame.split("\n"):
            if line.startswith("event:"):
                ev = line[6:].strip()
            elif line.startswith("data:"):
                data += line[5:].strip()
        if data:
            events.append((ev, json.loads(data)))
    return events


class ReferenceBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = patch.object(db, "DB_PATH", Path(self.tmp.name) / "test.db")
        self.patch.start()
        self.client = TestClient(app)
        self.client.__enter__()
        with db.db() as conn:
            self.category_id = conn.execute(
                "INSERT INTO modules (name, sort_order, created_at) VALUES ('Redis', 0, ?)",
                (db.now(),),
            ).lastrowid
            ts = db.now()
            self.question_id = conn.execute(
                "INSERT INTO questions (module_id, title, created_at, updated_at) "
                "VALUES (?, 'Redis 的持久化机制有哪些？', ?, ?)",
                (self.category_id, ts, ts),
            ).lastrowid

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.patch.stop()
        self.tmp.cleanup()

    def reference_row(self):
        with db.db() as conn:
            return conn.execute(
                "SELECT * FROM reference_answers WHERE question_id = ?",
                (self.question_id,),
            ).fetchone()


class ReferenceSaveTest(ReferenceBase):
    def test_save_edit_and_clear(self):
        url = f"/questions/{self.question_id}/reference/save"
        r = self.client.post(url, data={"content": "RDB 是快照，AOF 是日志。",
                                        "detail": f"/questions/{self.question_id}"},
                             follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertEqual(self.reference_row()["content"], "RDB 是快照，AOF 是日志。")

        # 详情页：正文放在默认折叠的 details 里（摘要带字数，正文不 open）
        html = self.client.get(f"/questions/{self.question_id}").text
        self.assertIn('<span class="fold-label">参考答案</span>', html)
        fold = html[:html.index("参考答案</span>")].rsplit("<details", 1)[1]
        self.assertNotIn("open", fold)

        # 编辑态：编辑器里带当前内容
        html = self.client.get(
            f"/questions/{self.question_id}?edit=reference").text
        self.assertIn("RDB 是快照", html)
        self.assertIn("保存参考答案", html)

        # 清空后保存 = 删掉这份参考答案
        self.client.post(url, data={"content": "  ",
                                    "detail": f"/questions/{self.question_id}"},
                         follow_redirects=False)
        self.assertIsNone(self.reference_row())

    def test_reference_and_review_are_independent(self):
        with db.db() as conn:
            conn.execute(
                "INSERT INTO reviews (question_id, score, comment, standard_answer, created_at) "
                "VALUES (?, 3, '评语', '标准回答', ?)",
                (self.question_id, db.now()),
            )
        self.client.post(f"/questions/{self.question_id}/reference/save",
                         data={"content": "参考答案正文",
                               "detail": f"/questions/{self.question_id}"},
                         follow_redirects=False)
        with db.db() as conn:
            review = conn.execute("SELECT * FROM reviews WHERE question_id = ?",
                                  (self.question_id,)).fetchone()
            reference = self.reference_row()
        self.assertEqual(review["comment"], "评语")
        self.assertEqual(reference["content"], "参考答案正文")

    def test_empty_state_offers_generate_and_manual_fill(self):
        html = self.client.get(f"/questions/{self.question_id}").text
        self.assertIn("还没有参考答案", html)
        self.assertIn(f'action="/questions/{self.question_id}/reference/ai/stream"', html)
        self.assertIn("edit=reference", html)


class ReferenceVersionTest(ReferenceBase):
    def test_persist_apply_and_delete(self):
        detail = f"/questions/{self.question_id}"
        self.client.post(f"{detail}/reference/save",
                         data={"content": "第一版", "detail": detail},
                         follow_redirects=False)
        r = self.client.post(f"{detail}/reference/versions", data={"detail": detail},
                             follow_redirects=False)
        self.assertIn("note=", r.headers["location"])

        self.client.post(f"{detail}/reference/save",
                         data={"content": "第二版", "detail": detail},
                         follow_redirects=False)
        with db.db() as conn:
            version = conn.execute(
                "SELECT * FROM reference_answer_versions WHERE question_id = ?",
                (self.question_id,)).fetchone()
        self.assertEqual(version["content"], "第一版")

        # 覆盖回来：内容换回版本，版本本身保留
        self.client.post(f"{detail}/reference/versions/{version['id']}/apply",
                         data={"detail": detail}, follow_redirects=False)
        self.assertEqual(self.reference_row()["content"], "第一版")

        self.client.post(f"{detail}/reference/versions/{version['id']}/delete",
                         data={"detail": detail}, follow_redirects=False)
        with db.db() as conn:
            left = conn.execute(
                "SELECT COUNT(*) AS c FROM reference_answer_versions WHERE question_id = ?",
                (self.question_id,)).fetchone()["c"]
        self.assertEqual(left, 0)
        self.assertEqual(self.reference_row()["content"], "第一版")

    def test_persist_from_editor_stores_typed_content(self):
        detail = f"/questions/{self.question_id}?edit=reference"
        r = self.client.post(
            f"/questions/{self.question_id}/reference/versions?stay=1",
            data={"content": "编辑器里正在写的内容", "detail": detail, "stay": "1"},
            follow_redirects=False)
        self.assertIn("edit=reference", r.headers["location"])
        self.assertEqual(self.reference_row()["content"], "编辑器里正在写的内容")
        with db.db() as conn:
            version = conn.execute(
                "SELECT content FROM reference_answer_versions WHERE question_id = ?",
                (self.question_id,)).fetchone()
        self.assertEqual(version["content"], "编辑器里正在写的内容")

    def test_persist_without_content_is_refused(self):
        detail = f"/questions/{self.question_id}"
        r = self.client.post(f"{detail}/reference/versions", data={"detail": detail},
                             follow_redirects=False)
        self.assertIn("error=", r.headers["location"])
        with db.db() as conn:
            total = conn.execute(
                "SELECT COUNT(*) AS c FROM reference_answer_versions WHERE question_id = ?",
                (self.question_id,)).fetchone()["c"]
        self.assertEqual(total, 0)


class ReferenceStreamTest(ReferenceBase):
    def _fake(self, content, reasoning=""):
        def gen(question_title, module_name="", cfgs=None, thinking=False):
            self.assertEqual(question_title, "Redis 的持久化机制有哪些？")
            yield {"type": "status", "text": "正在写参考答案…"}
            for chunk in ("先想", "再写"):
                if reasoning:
                    yield {"type": "reasoning", "text": chunk}
            yield {"type": "delta", "text": '{"reference_answer": "'}
            yield {"type": "delta", "text": content + '"}'}
            result = ReferenceResult(content=content, provider="fake.local", model="m-1")
            result.reasoning = reasoning
            yield {"type": "result", "result": result}
        return gen

    def test_stream_writes_reference_and_reasoning(self):
        with patch.object(main_module, "stream_reference",
                          self._fake("RDB + AOF 混用", "先想再写")):
            res = self.client.post(
                f"/questions/{self.question_id}/reference/ai/stream",
                data={"back": f"/questions/{self.question_id}", "thinking": "1"})
        self.assertEqual(res.status_code, 200)
        events = parse_sse(res.text)
        self.assertEqual([k for k, _ in events],
                         ["status", "reasoning", "reasoning", "delta", "delta", "done"])
        self.assertIn("reference_done=1", events[-1][1]["redirect"])

        row = self.reference_row()
        self.assertEqual(row["content"], "RDB + AOF 混用")
        self.assertEqual(row["reasoning"], "先想再写")
        self.assertEqual(row["model"], "m-1")

        html = self.client.get(f"/questions/{self.question_id}").text
        self.assertIn("RDB + AOF 混用", html)
        # 思考过程跟着正文一起折叠，摘要前最近的 details 没有 open
        think = html[:html.index("思考过程</span>")].rsplit("<details", 1)[1]
        self.assertNotIn("open", think)

    def test_error_does_not_write(self):
        def boom(*args, **kwargs):
            from app.ai.llm import AIError
            raise AIError("模型不可用")
            yield  # pragma: no cover

        with patch.object(main_module, "stream_reference", boom):
            res = self.client.post(
                f"/questions/{self.question_id}/reference/ai/stream", data={})
        events = parse_sse(res.text)
        self.assertEqual(events[-1][0], "error")
        self.assertIsNone(self.reference_row())

    def test_sync_fallback_route(self):
        with patch.object(main_module, "generate_reference",
                          lambda title, name="": ReferenceResult(
                              content="同步版答案", provider="p", model="m")):
            r = self.client.post(
                f"/questions/{self.question_id}/reference/ai",
                data={"back": f"/questions/{self.question_id}"},
                follow_redirects=False)
        self.assertIn("reference_done=1", r.headers["location"])
        self.assertEqual(self.reference_row()["content"], "同步版答案")


class ReferenceDebateTest(ReferenceBase):
    def setUp(self):
        super().setUp()
        self.client.post(f"/questions/{self.question_id}/reference/save",
                         data={"content": "原来的答案",
                               "detail": f"/questions/{self.question_id}"},
                         follow_redirects=False)

    def _debate(self, result):
        def gen(messages, cfgs, thinking=False):
            yield {"type": "delta", "text": "回应增量"}
            return result
        return gen

    def test_accept_rewrites_reference(self):
        result = DebateResult(verdict="accept", reply="你说得对，我漏了 AOF 重写。",
                              content="补上 AOF 重写后的完整答案", model="m-2")
        with patch.object(main_module, "resolve_configs",
                          return_value=[("http://x", "k", "m")]), \
             patch.object(main_module, "stream_reference_debate_turn",
                          self._debate(result)):
            res = self.client.post(
                f"/questions/{self.question_id}/reference/debate/stream",
                json={"content": "你漏了 AOF 重写", "thinking": False})
        events = parse_sse(res.text)
        self.assertEqual(events[-1][0], "done")
        self.assertTrue(events[-1][1]["changed"])
        self.assertEqual(self.reference_row()["content"], "补上 AOF 重写后的完整答案")

        with db.db() as conn:
            rows = conn.execute(
                "SELECT role, verdict, changed FROM reference_answer_debates "
                "WHERE question_id = ? ORDER BY id", (self.question_id,)).fetchall()
        self.assertEqual([r["role"] for r in rows], ["user", "assistant"])
        self.assertEqual(rows[1]["verdict"], "accept")
        self.assertEqual(rows[1]["changed"], 1)

        html = self.client.get(f"/questions/{self.question_id}").text
        self.assertIn("已修改参考答案", html)
        self.assertIn('id="refdebate-records"', html)
        self.assertIn('id="refdebate-mask"', html)

    def test_reject_keeps_reference(self):
        result = DebateResult(verdict="reject", reply="复核过了，原答案是对的。")
        with patch.object(main_module, "resolve_configs",
                          return_value=[("http://x", "k", "m")]), \
             patch.object(main_module, "stream_reference_debate_turn",
                          self._debate(result)):
            res = self.client.post(
                f"/questions/{self.question_id}/reference/debate/stream",
                json={"content": "我觉得不对"})
        self.assertFalse(parse_sse(res.text)[-1][1]["changed"])
        self.assertEqual(self.reference_row()["content"], "原来的答案")

    def test_requires_reference_first(self):
        with db.db() as conn:
            conn.execute("DELETE FROM reference_answers WHERE question_id = ?",
                         (self.question_id,))
        res = self.client.post(
            f"/questions/{self.question_id}/reference/debate/stream",
            json={"content": "有疑问"})
        self.assertFalse(res.json()["ok"])
        self.assertIn("还没有参考答案", res.json()["error"])

    def test_clear_debate_keeps_reference(self):
        result = DebateResult(verdict="reject", reply="不变")
        with patch.object(main_module, "resolve_configs",
                          return_value=[("http://x", "k", "m")]), \
             patch.object(main_module, "stream_reference_debate_turn",
                          self._debate(result)):
            self.client.post(f"/questions/{self.question_id}/reference/debate/stream",
                             json={"content": "随便问问"})
        self.client.post(f"/questions/{self.question_id}/reference/debate/clear",
                         data={"back": f"/questions/{self.question_id}"},
                         follow_redirects=False)
        with db.db() as conn:
            total = conn.execute(
                "SELECT COUNT(*) AS c FROM reference_answer_debates WHERE question_id = ?",
                (self.question_id,)).fetchone()["c"]
        self.assertEqual(total, 0)
        self.assertEqual(self.reference_row()["content"], "原来的答案")


class ReferenceTrashTest(ReferenceBase):
    def test_reference_survives_trash_restore(self):
        self.client.post(f"/questions/{self.question_id}/reference/save",
                         data={"content": "进垃圾箱前写的",
                               "detail": f"/questions/{self.question_id}"},
                         follow_redirects=False)
        self.client.post(f"/questions/{self.question_id}/delete",
                         data={"back": "/"}, follow_redirects=False)
        with db.db() as conn:
            trash_id = conn.execute(
                "SELECT id FROM trash_items ORDER BY id DESC LIMIT 1").fetchone()["id"]
        self.client.post(f"/trash/{trash_id}/restore", data={"back": "/trash"},
                         follow_redirects=False)
        row = self.reference_row()
        self.assertIsNotNone(row)
        self.assertEqual(row["content"], "进垃圾箱前写的")


if __name__ == "__main__":
    unittest.main()


class ReferenceImportTest(ReferenceBase):
    """MCP / API 提交的参考答案要一路带到审批页，并在入库时写成该题的参考答案。"""

    def _stage(self, items):
        r = self.client.post("/api/v1/imports/questions", json={
            "category": "Redis", "items": items, "label": "面经",
            "model": "gpt-6.2-sol",
        })
        self.assertEqual(r.status_code, 200)
        return r.json()["import"]["id"]

    def test_approval_page_shows_reference(self):
        batch_id = self._stage([
            {"title": "题目一", "answer": "我的回答", "reference": "参考答案正文"},
        ])
        html = self.client.get(f"/approvals/{batch_id}").text
        self.assertIn('name="reference"', html)
        self.assertIn("参考答案正文", html)

    def test_approve_writes_reference_answer(self):
        batch_id = self._stage([
            {"title": "题目一", "answer": "我的回答", "reference": "参考答案正文"},
        ])
        with db.db() as conn:
            item_id = conn.execute(
                "SELECT id FROM import_items WHERE batch_id = ?", (batch_id,)
            ).fetchone()["id"]
        self.client.post(f"/approvals/items/{item_id}/action", data={
            "action": "approve", "category_id": self.category_id,
            "title": "题目一", "content": "我的回答", "reference": "参考答案正文",
            "back": "/",
        }, follow_redirects=False)

        with db.db() as conn:
            row = conn.execute(
                "SELECT r.* FROM reference_answers r JOIN questions q ON q.id = r.question_id "
                "WHERE q.title = '题目一'").fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["content"], "参考答案正文")
        # 提交方上报的模型名记在这份答案上，方便日后追溯是谁写的
        self.assertEqual(row["model"], "gpt-6.2-sol")

    def test_approve_without_reference_creates_no_row(self):
        batch_id = self._stage([{"title": "题目二", "answer": "我的回答"}])
        with db.db() as conn:
            item_id = conn.execute(
                "SELECT id FROM import_items WHERE batch_id = ?", (batch_id,)
            ).fetchone()["id"]
        self.client.post(f"/approvals/items/{item_id}/action", data={
            "action": "approve", "category_id": self.category_id,
            "title": "题目二", "content": "我的回答", "back": "/",
        }, follow_redirects=False)
        with db.db() as conn:
            total = conn.execute(
                "SELECT COUNT(*) AS c FROM reference_answers r "
                "JOIN questions q ON q.id = r.question_id WHERE q.title = '题目二'"
            ).fetchone()["c"]
        self.assertEqual(total, 0)

    def test_approval_page_can_add_reference_before_approving(self):
        batch_id = self._stage([{"title": "题目三"}])
        with db.db() as conn:
            item_id = conn.execute(
                "SELECT id FROM import_items WHERE batch_id = ?", (batch_id,)
            ).fetchone()["id"]
        self.client.post(f"/approvals/items/{item_id}/action", data={
            "action": "save", "category_id": self.category_id,
            "title": "题目三", "content": "", "reference": "审批时补的答案",
            "back": f"/approvals/{batch_id}",
        }, follow_redirects=False)
        self.client.post(f"/approvals/items/{item_id}/action", data={
            "action": "approve", "category_id": self.category_id,
            "title": "题目三", "content": "", "reference": "审批时补的答案",
            "back": f"/approvals/{batch_id}",
        }, follow_redirects=False)
        with db.db() as conn:
            row = conn.execute(
                "SELECT r.* FROM reference_answers r JOIN questions q ON q.id = r.question_id "
                "WHERE q.title = '题目三'").fetchone()
        self.assertEqual(row["content"], "审批时补的答案")

    def test_api_detail_exposes_reference(self):
        self.client.post(f"/questions/{self.question_id}/reference/save",
                         data={"content": "详情页参考答案",
                               "detail": f"/questions/{self.question_id}"},
                         follow_redirects=False)
        data = self.client.get(f"/api/v1/questions/{self.question_id}").json()
        self.assertEqual(data["question"]["reference_answer"], "详情页参考答案")
