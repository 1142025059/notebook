import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import db
from app.ai import llm


class ExposedModelFlowTest(unittest.TestCase):
    """全局配置暴露模型白名单：能力只能引用白名单，改一条暴露模型全局生效。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = patch.object(db, "DB_PATH", Path(self.tmp.name) / "test.db")
        self.patch.start()
        from fastapi.testclient import TestClient

        from app.main import app

        self.app = app
        self.client = TestClient(app)
        self.client.__enter__()
        with db.db() as conn:
            self.provider_id = conn.execute(
                "INSERT INTO ai_providers (name, base_url, api_key, created_at, updated_at) "
                "VALUES ('DeepSeek', 'https://api.deepseek.com', 'k', ?, ?)",
                (db.now(), db.now()),
            ).lastrowid

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.patch.stop()
        self.tmp.cleanup()

    def add_model(self, model: str, kind: str = "chat", window: str = "200000"):
        return self.client.post(
            f"/ai-config/providers/{self.provider_id}/models",
            data={"model": model, "kind": kind, "context_window": window, "note": ""},
        )

    def model_id(self, model: str) -> int | None:
        with db.db() as conn:
            row = conn.execute(
                "SELECT id FROM ai_provider_models WHERE model = ?", (model,)
            ).fetchone()
        return row["id"] if row else None

    def save_configs(self, capability: str, model_ids: list[int]):
        return self.client.post(
            f"/ai-config/{capability}/configs",
            data={"scheme": "default", "model_id": [str(mid) for mid in model_ids]},
        )

    def test_capability_only_references_exposed_models(self):
        resp = self.add_model("deepseek-1017")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("已暴露对话模型「deepseek-1017」", resp.text)
        mid = self.model_id("deepseek-1017")
        self.assertIsNotNone(mid)

        detail = self.client.get("/ai-config/qa_chat").text
        self.assertIn('name="model_id"', detail)
        self.assertIn("deepseek-1017", detail)
        self.assertNotIn('class="cfg-model"', detail)

        resp = self.save_configs("qa_chat", [mid])
        self.assertIn("已保存", resp.text)
        self.assertEqual(llm.resolve_configs("qa_chat"),
                         [("https://api.deepseek.com", "k", "deepseek-1017")])

        # 随便传一个不存在的 model_id 不能写进去
        resp = self.save_configs("qa_chat", [9999])
        self.assertIn("暴露模型不存在", resp.text)
        self.assertEqual(llm.resolve_configs("qa_chat"),
                         [("https://api.deepseek.com", "k", "deepseek-1017")])

        # 对话能力不能引用向量模型
        self.add_model("text-embedding-3", kind="embedding")
        embed_id = self.model_id("text-embedding-3")
        resp = self.save_configs("qa_chat", [embed_id])
        self.assertIn("该能力需要对话模型", resp.text)

        # 同一模型不能在同一能力里重复引用
        resp = self.save_configs("qa_chat", [mid, mid])
        self.assertIn("重复引用", resp.text)

    def test_one_click_replace_syncs_all_references(self):
        self.add_model("deepseek-1017", window="200000")
        mid = self.model_id("deepseek-1017")
        self.save_configs("qa_chat", [mid])
        self.save_configs("summary_ask", [mid])
        self.assertEqual(llm.get_context_window("qa_chat"), 200000)
        self.assertEqual(llm.get_context_window("summary_ask"), 200000)

        resp = self.client.post(
            f"/ai-config/providers/{self.provider_id}/models/{mid}/update",
            data={"model": "deepseek-1214", "kind": "chat",
                  "context_window": "500000", "note": ""},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("已将「deepseek-1017」替换为「deepseek-1214」", resp.text)
        self.assertIn("2 处能力引用立即生效", resp.text)

        self.assertEqual(llm.resolve_configs("qa_chat")[0][2], "deepseek-1214")
        self.assertEqual(llm.resolve_configs("summary_ask")[0][2], "deepseek-1214")
        self.assertEqual(llm.get_context_window("qa_chat"), 500000)
        self.assertEqual(llm.get_context_window("summary_ask"), 500000)

        # 还被引用时不能删除暴露模型
        resp = self.client.post(
            f"/ai-config/providers/{self.provider_id}/models/{mid}/delete")
        self.assertIn("还被 2 个能力引用", resp.text)
        self.assertIsNotNone(self.model_id("deepseek-1214"))

        # 还被引用时不能删除全局配置
        resp = self.client.post(f"/ai-config/providers/{self.provider_id}/delete")
        self.assertIn("还被 2 处能力配置引用", resp.text)
        self.assertIsNotNone(llm.get_provider(self.provider_id))

    def test_duplicate_exposed_model_rejected(self):
        self.add_model("deepseek-1017")
        resp = self.add_model("deepseek-1017")
        self.assertIn("已暴露模型「deepseek-1017」", resp.text)
        with db.db() as conn:
            count = conn.execute(
                "SELECT COUNT(*) AS c FROM ai_provider_models WHERE model = 'deepseek-1017'"
            ).fetchone()["c"]
        self.assertEqual(count, 1)

    def test_model_test_by_model_id_uses_model_kind(self):
        self.add_model("deepseek-1017", kind="chat")
        self.add_model("qwen-embed", kind="embedding")
        chat_id = self.model_id("deepseek-1017")
        embed_id = self.model_id("qwen-embed")
        with patch("app.main.test_chat_model", return_value=(True, "对话可用")) as chat, \
                patch("app.main.test_embedding_model", return_value=(True, "向量可用")) as emb:
            r1 = self.client.post("/ai-config/model-test",
                                  data={"model_id": str(chat_id)}).json()
            r2 = self.client.post("/ai-config/model-test",
                                  data={"model_id": str(embed_id)}).json()
        self.assertTrue(r1["ok"])
        self.assertTrue(r2["ok"])
        self.assertEqual(chat.call_args[0][2], "deepseek-1017")
        self.assertEqual(emb.call_args[0][2], "qwen-embed")
        self.assertEqual(emb.call_args[0][0], "https://api.deepseek.com")


class ExposedModelMigrationTest(unittest.TestCase):
    """老库：能力行里的 provider_id / model / context_window 收敛成全局暴露模型 + model_id 引用。"""

    def test_migrate_old_capability_configs(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.db"
            conn = sqlite3.connect(path)
            conn.executescript("""
                CREATE TABLE ai_providers (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    name       TEXT NOT NULL DEFAULT '',
                    base_url   TEXT NOT NULL DEFAULT '',
                    api_key    TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE ai_capability_configs (
                    id             INTEGER PRIMARY KEY AUTOINCREMENT,
                    capability     TEXT NOT NULL,
                    scheme         TEXT NOT NULL DEFAULT 'default',
                    provider_id    INTEGER NOT NULL REFERENCES ai_providers(id) ON DELETE CASCADE,
                    model          TEXT NOT NULL DEFAULT '',
                    context_window INTEGER NOT NULL DEFAULT 0,
                    sort_order     INTEGER NOT NULL DEFAULT 0,
                    created_at     TEXT NOT NULL,
                    updated_at     TEXT NOT NULL
                );
                INSERT INTO ai_providers (id, name, base_url, api_key, created_at, updated_at)
                VALUES (1, 'DeepSeek', 'https://api.deepseek.com', 'k', '2026-01-01', '2026-01-01');
                INSERT INTO ai_capability_configs
                    (capability, scheme, provider_id, model, context_window, sort_order, created_at, updated_at)
                VALUES
                    ('qa_chat', 'default', 1, 'deepseek-1017', 200000, 0, '2026-01-01', '2026-01-01'),
                    ('summary_ask', 'default', 1, 'deepseek-1017', 0, 0, '2026-01-02', '2026-01-02'),
                    ('similarity_vector', 'default', 1, 'qwen-embed', 0, 0, '2026-01-03', '2026-01-03');
                PRAGMA user_version = 1;
            """)
            conn.commit()
            conn.close()

            with patch.object(db, "DB_PATH", path):
                db.init_db()
                db.init_db()   # 幂等：再跑一遍不会重复生成暴露模型

                with db.db() as conn:
                    cols = {r["name"] for r in conn.execute(
                        "PRAGMA table_info(ai_capability_configs)")}
                    self.assertIn("model_id", cols)
                    self.assertNotIn("provider_id", cols)
                    self.assertNotIn("model", cols)
                    self.assertNotIn("context_window", cols)
                    models = {
                        r["model"]: dict(r)
                        for r in conn.execute("SELECT * FROM ai_provider_models")
                    }
                self.assertEqual(set(models), {"deepseek-1017", "qwen-embed"})
                self.assertEqual(models["deepseek-1017"]["kind"], "chat")
                self.assertEqual(models["deepseek-1017"]["context_window"], 200000)
                self.assertEqual(models["qwen-embed"]["kind"], "embedding")

                self.assertEqual(llm.resolve_configs("qa_chat")[0][2], "deepseek-1017")
                self.assertEqual(llm.resolve_configs("summary_ask")[0][2], "deepseek-1017")
                self.assertEqual(llm.resolve_configs("similarity_vector")[0][2], "qwen-embed")

                # 改一条暴露模型，两个对话能力同步生效
                mid = models["deepseek-1017"]["id"]
                with db.db() as conn:
                    conn.execute(
                        "UPDATE ai_provider_models SET model = 'deepseek-1214' WHERE id = ?",
                        (mid,),
                    )
                self.assertEqual(llm.resolve_configs("qa_chat")[0][2], "deepseek-1214")
                self.assertEqual(llm.resolve_configs("summary_ask")[0][2], "deepseek-1214")


if __name__ == "__main__":
    unittest.main()