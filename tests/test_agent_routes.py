import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app.db as db
from app.ai import knowledge_agent
from app.main import app


def fake_stream(turns, captured):
    def fake(messages, cfgs, tools, timeout=180, usage_out=None, used_out=None,
                thinking=False):
        captured.append([dict(m) for m in messages])
        turn = turns.pop(0)

        def gen():
            for piece in turn.get("text", []):
                yield piece
            return {"content": "".join(turn.get("text", [])),
                    "tool_calls": turn.get("calls", []),
                    "usage": {"prompt_tokens": 7, "completion_tokens": 3}}

        if used_out is not None:
            used_out.update({"model": "fake"})
        return gen()

    return fake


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


class AgentRouteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = patch.object(db, "DB_PATH", Path(self.tmp.name) / "test.db")
        self.patch.start()
        self.root = Path(self.tmp.name) / "repo"
        (self.root / "src").mkdir(parents=True)
        (self.root / "src" / "dict.c").write_text("int dictRehash(void) { return 0; }\n",
                                                 encoding="utf-8")
        self.client = TestClient(app)
        self.client.__enter__()
        # 知识库里的一个文件夹来源（只登记路径）
        with db.db() as conn:
            conn.execute(
                "INSERT INTO knowledge_sources (name, source_type, uri, status, "
                "content, meta, created_at, updated_at) "
                "VALUES ('redis', 'folder', ?, 'ready', '', '{\"entries\": 1}', ?, ?)",
                (str(self.root), db.now(), db.now()),
            )

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.patch.stop()
        self.tmp.cleanup()

    def create_session(self, name="Redis"):
        res = self.client.post("/agent/create", data={"name": name},
                               follow_redirects=False)
        return int(res.headers["location"].rsplit("/", 1)[-1])

    def test_list_and_detail_pages(self):
        session_id = self.create_session()
        page = self.client.get("/agent")
        self.assertEqual(page.status_code, 200)
        self.assertIn("知识问答 Agent", page.text)
        self.assertIn("1</b>", page.text)          # 可用来源数

        detail = self.client.get(f"/agent/{session_id}")
        self.assertEqual(detail.status_code, 200)
        self.assertIn("dict 的渐进式 rehash", detail.text)   # 输入框占位文案
        self.assertIn("整个知识库（1 个可用来源）", detail.text)
        self.assertIn(str(self.root), detail.text)          # 来源清单里能看到路径

    def test_send_streams_tool_trace_and_persists(self):
        session_id = self.create_session()
        turns = [
            {"calls": [{"id": "c1", "name": "grep",
                        "arguments": json.dumps({"pattern": "dictRehash"})}]},
            {"calls": [{"id": "c2", "name": "read",
                        "arguments": json.dumps({"source": "redis", "path": "src/dict.c",
                                                 "start": 1, "end": 1})}]},
            {"text": ["在 `redis/src/dict.c:1` 实现。"]},
        ]
        captured = []
        with patch.object(knowledge_agent.llm, "chat_tools_stream",
                          fake_stream(turns, captured)), \
                patch("app.main.resolve_configs", return_value=[("http://fake", "k", "m")]):
            res = self.client.post(f"/agent/{session_id}/send",
                                   json={"content": "rehash 在哪实现？", "turn_id": "t1"})

        self.assertEqual(res.status_code, 200)
        events = parse_sse(res.text)
        self.assertEqual([k for k, _ in events],
                         ["step", "tool", "step", "tool", "delta", "done"])
        self.assertEqual(events[0][1]["tool"], "grep")
        self.assertTrue(events[1][1]["ok"])
        self.assertEqual(events[-1][1]["reply"], "在 `redis/src/dict.c:1` 实现。")
        self.assertEqual(len(events[-1][1]["steps"]), 2)

        with db.db() as conn:
            rows = conn.execute(
                "SELECT role, content, tool_call_id FROM agent_messages "
                "WHERE session_id = ? ORDER BY id", (session_id,)).fetchall()
            steps = conn.execute("SELECT tool, ok FROM agent_steps ORDER BY seq").fetchall()
        # 完整 transcript：user → (assistant tool_calls + tool) × 2 → assistant 回答
        self.assertEqual([r["role"] for r in rows],
                         ["user", "assistant", "tool", "assistant", "tool", "assistant"])
        self.assertEqual(rows[-1]["content"], "在 `redis/src/dict.c:1` 实现。")
        self.assertTrue(rows[2]["tool_call_id"])
        self.assertEqual([s["tool"] for s in steps], ["grep", "read"])

        detail = self.client.get(f"/agent/{session_id}")
        self.assertIn("2 次工具调用", detail.text)
        self.assertIn("redis/src/dict.c:1", detail.text)

    def test_answer_without_any_tool_call(self):
        """通用问题不必检索：一轮结束、没有轨迹，页面也不该出现工具块。"""
        session_id = self.create_session()
        with patch.object(knowledge_agent.llm, "chat_tools_stream",
                          fake_stream([{"text": ["直接回答"]}], [])), \
                patch("app.main.resolve_configs", return_value=[("http://fake", "k", "m")]):
            res = self.client.post(f"/agent/{session_id}/send",
                                   json={"content": "什么是 Redis？", "turn_id": "t3"})
        events = parse_sse(res.text)
        self.assertEqual([k for k, _ in events], ["delta", "done"])
        self.assertEqual(events[-1][1]["steps"], [])

    def test_error_rolls_back_user_message(self):
        session_id = self.create_session()

        def boom(*args, **kwargs):
            raise knowledge_agent.AgentError("模型不支持工具调用")

        with patch.object(knowledge_agent.llm, "chat_tools_stream", boom), \
                patch("app.main.resolve_configs", return_value=[("http://fake", "k", "m")]):
            res = self.client.post(f"/agent/{session_id}/send",
                                   json={"content": "问题", "turn_id": "t2"})
        self.assertEqual(parse_sse(res.text)[0][0], "error")
        with db.db() as conn:
            count = conn.execute(
                "SELECT COUNT(*) AS c FROM agent_messages WHERE session_id = ?",
                (session_id,)).fetchone()["c"]
        self.assertEqual(count, 0)

    def test_context_page_shows_system_and_history(self):
        """「查看上下文」要能看到 system 里的知识库清单，以及带草稿的待发送消息。"""
        session_id = self.create_session()
        with db.db() as conn:
            conn.execute(
                "INSERT INTO agent_messages (session_id, role, content, created_at) "
                "VALUES (?, 'user', '旧问题', ?)", (session_id, db.now()))
            conn.execute(
                "INSERT INTO agent_messages (session_id, role, content, created_at) "
                "VALUES (?, 'assistant', '旧回答', ?)", (session_id, db.now()))

        res = self.client.post(f"/agent/{session_id}/context", data={"draft": "新草稿"})
        self.assertEqual(res.status_code, 200)
        self.assertIn("完整上下文", res.text)
        self.assertIn("[文件夹] redis", res.text)      # system 里带上了知识库清单
        self.assertIn("旧问题", res.text)
        self.assertIn("新草稿", res.text)
        self.assertIn("待发送草稿", res.text)
        # 说明文案要点明「历史里含上一轮工具调用与结果」
        self.assertIn("包含上一轮的工具调用与结果", res.text)

    def test_context_page_without_messages(self):
        session_id = self.create_session()
        res = self.client.get(f"/agent/{session_id}/context")
        self.assertEqual(res.status_code, 200)
        self.assertIn("完整上下文", res.text)

    def test_delete(self):
        session_id = self.create_session()
        self.client.post(f"/agent/{session_id}/delete", follow_redirects=False)
        with db.db() as conn:
            self.assertIsNone(conn.execute("SELECT id FROM agent_sessions WHERE id = ?",
                                           (session_id,)).fetchone())

    def test_home_total_matches_category_cards(self):
        """标题份数只算挂在分类下的来源，必须等于各分类方块之和。

        setUp 里那条来源没有 module_id（添加时没选分类），旧的实现在标题里把它
        算进去，结果「1 份知识」配四个「0 份」，看着像删除没生效。
        """
        page = self.client.get("/knowledge")
        self.assertIn("0 份知识", page.text)
        self.assertNotIn("未关联分类", page.text)

        with db.db() as conn:
            cat_id = conn.execute(
                "INSERT INTO modules (name, sort_order, created_at) VALUES ('Redis', 0, ?)",
                (db.now(),)).lastrowid
            conn.execute("UPDATE knowledge_sources SET module_id = ? WHERE id = 1", (cat_id,))

        page = self.client.get("/knowledge")
        self.assertIn("1 份知识", page.text)
        self.assertIn("1 份</div>", page.text)
        # 未关联的来源仍然能在总览里维护（不占首页方块）
        self.assertIn("href=\"/knowledge/1\"", self.client.get("/knowledge/overview").text)

    def test_folder_source_records_path_only(self):
        """文件夹来源只登记地址：不读内容、不限字数，Agent 检索时才现场扫。"""
        res = self.client.post("/knowledge/folder", data={"path": str(self.root)},
                               follow_redirects=False)
        self.assertEqual(res.status_code, 303)
        with db.db() as conn:
            row = conn.execute(
                "SELECT source_type, uri, content, status, meta FROM knowledge_sources "
                "ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(row["source_type"], "folder")
        self.assertEqual(Path(row["uri"]), self.root.resolve())
        self.assertEqual(row["content"], "")
        self.assertEqual(row["status"], "ready")
        self.assertIn("entries", row["meta"])

        detail = self.client.get(f"/knowledge/{1}")
        self.assertIn("按需检索", detail.text)
        self.assertNotIn("已解析", detail.text)

    def test_missing_folder_is_not_registered(self):
        gone = Path(self.tmp.name) / "gone"
        with db.db() as conn:
            before = conn.execute("SELECT COUNT(*) AS c FROM knowledge_sources").fetchone()["c"]
        self.client.post("/knowledge/folder", data={"path": str(gone)},
                         follow_redirects=False)
        with db.db() as conn:
            after = conn.execute("SELECT COUNT(*) AS c FROM knowledge_sources").fetchone()["c"]
        # 目录不存在时路由层直接拦掉，不留下半条记录
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
