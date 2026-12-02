import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app.db as db
from app.ai import code_agent
from app.main import app


def fake_stream(turns, captured):
    def fake(messages, cfgs, tools, timeout=180, usage_out=None, used_out=None):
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

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.patch.stop()
        self.tmp.cleanup()

    def create_session(self, workspace=None, name="Redis"):
        with patch("app.main.resolve_configs", return_value=[("http://fake", "k", "m")]):
            return self.client.post(
                "/agent/create",
                data={"name": name, "workspace": str(workspace or self.root)},
                follow_redirects=False,
            )

    def test_create_rejects_bad_workspace(self):
        res = self.client.post("/agent/create", data={"workspace": str(self.root / "nope")},
                               follow_redirects=False)
        self.assertEqual(res.status_code, 303)
        self.assertTrue(res.headers["location"].startswith("/agent?bad=1"))

    def test_list_and_detail_pages(self):
        res = self.create_session()
        self.assertEqual(res.status_code, 303)
        session_id = int(res.headers["location"].rsplit("/", 1)[-1])

        page = self.client.get("/agent")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Redis", page.text)
        self.assertIn("源码问答 Agent", page.text)

        detail = self.client.get(f"/agent/{session_id}")
        self.assertEqual(detail.status_code, 200)
        self.assertIn("dict 的渐进式 rehash", detail.text)   # 输入框占位文案

    def test_send_streams_tool_trace_and_persists(self):
        session_id = int(self.create_session().headers["location"].rsplit("/", 1)[-1])
        turns = [
            {"calls": [{"id": "c1", "name": "grep",
                        "arguments": json.dumps({"pattern": "dictRehash"})}]},
            {"calls": [{"id": "c2", "name": "read",
                        "arguments": json.dumps({"path": "src/dict.c", "start": 1, "end": 1})}]},
            {"text": ["在 `src/dict.c:1` 实现。"]},
        ]
        captured = []
        with patch.object(code_agent.llm, "chat_tools_stream", fake_stream(turns, captured)), \
                patch("app.main.resolve_configs", return_value=[("http://fake", "k", "m")]):
            res = self.client.post(f"/agent/{session_id}/send",
                                   json={"content": "rehash 在哪实现？", "turn_id": "t1"})

        self.assertEqual(res.status_code, 200)
        events = parse_sse(res.text)
        kinds = [k for k, _ in events]
        self.assertEqual(kinds, ["step", "tool", "step", "tool", "delta", "done"])
        self.assertEqual(events[0][1]["tool"], "grep")
        self.assertTrue(events[1][1]["ok"])
        self.assertEqual(events[-1][1]["reply"], "在 `src/dict.c:1` 实现。")
        self.assertEqual(len(events[-1][1]["steps"]), 2)

        with db.db() as conn:
            rows = conn.execute(
                "SELECT role, content, step_count FROM agent_messages "
                "WHERE session_id = ? ORDER BY id", (session_id,)).fetchall()
            steps = conn.execute(
                "SELECT tool, ok FROM agent_steps ORDER BY seq").fetchall()
        self.assertEqual([r["role"] for r in rows], ["user", "assistant"])
        self.assertEqual(rows[1]["step_count"], 2)
        self.assertEqual([s["tool"] for s in steps], ["grep", "read"])
        self.assertTrue(all(s["ok"] for s in steps))

        # 轨迹要能在页面上回看
        detail = self.client.get(f"/agent/{session_id}")
        self.assertIn("2 次工具调用", detail.text)
        self.assertIn("src/dict.c:1", detail.text)

    def test_error_rolls_back_user_message(self):
        session_id = int(self.create_session().headers["location"].rsplit("/", 1)[-1])

        def boom(*args, **kwargs):
            raise code_agent.AgentError("模型不支持工具调用")

        with patch.object(code_agent.llm, "chat_tools_stream", boom), \
                patch("app.main.resolve_configs", return_value=[("http://fake", "k", "m")]):
            res = self.client.post(f"/agent/{session_id}/send",
                                   json={"content": "问题", "turn_id": "t2"})
        events = parse_sse(res.text)
        self.assertEqual(events[0][0], "error")
        with db.db() as conn:
            count = conn.execute(
                "SELECT COUNT(*) AS c FROM agent_messages WHERE session_id = ?",
                (session_id,)).fetchone()["c"]
        self.assertEqual(count, 0)

    def test_change_workspace_and_delete(self):
        session_id = int(self.create_session().headers["location"].rsplit("/", 1)[-1])
        other = Path(self.tmp.name) / "other"
        other.mkdir()
        res = self.client.post(f"/agent/{session_id}/workspace",
                               data={"workspace": str(other)}, follow_redirects=False)
        self.assertEqual(res.status_code, 303)
        with db.db() as conn:
            row = conn.execute("SELECT workspace FROM agent_sessions WHERE id = ?",
                               (session_id,)).fetchone()
        self.assertEqual(Path(row["workspace"]), other.resolve())

        self.client.post(f"/agent/{session_id}/delete", follow_redirects=False)
        with db.db() as conn:
            self.assertIsNone(conn.execute("SELECT id FROM agent_sessions WHERE id = ?",
                                           (session_id,)).fetchone())


if __name__ == "__main__":
    unittest.main()
