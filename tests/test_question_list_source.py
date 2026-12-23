"""题目清单来源信息：链接 / 图片 / 文本 / 手动导入，一个清单存一份并可回看。"""

import html as html_lib
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app.db as db
import app.main as main
from app.main import app


def hidden_value(page: str, name: str):
    match = re.search(
        rf'<input type="hidden" name="{re.escape(name)}" value="([^"]*)"', page)
    return html_lib.unescape(match.group(1)) if match else None


def hidden_text(page: str, name: str = "source_text"):
    match = re.search(
        rf'<textarea name="{re.escape(name)}" hidden>(.*?)</textarea>', page, re.S)
    return html_lib.unescape(match.group(1)) if match else None


class ListSourceMetaTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.patch = patch.object(db, "DB_PATH", self.tmp_path / "test.db")
        self.patch.start()
        self.files_patch = patch.object(
            main, "LIST_SOURCE_FILES_DIR", self.tmp_path / "list_sources")
        self.files_patch.start()
        db.init_db()
        with db.db() as conn:
            self.category_id = conn.execute(
                "INSERT INTO modules (name, sort_order, created_at) VALUES ('Redis', 0, ?)",
                (db.now(),),
            ).lastrowid
        self.client = TestClient(app)

    def tearDown(self):
        self.files_patch.stop()
        self.patch.stop()
        self.tmp.cleanup()

    def set_row(self, name: str):
        with db.db() as conn:
            return conn.execute(
                "SELECT * FROM question_sets WHERE name = ?", (name,)).fetchone()

    def ai_import(self, data: dict = None, files=None, rows=None, fetch_page=None):
        rows = rows if rows is not None else [{"category_id": self.category_id, "title": "题目一"}]
        stack = [
            patch.object(main, "resolve_configs", lambda capability: []),
            patch.object(main, "transcribe_image", lambda raw, ext, cfgs=None: "OCR"),
            patch.object(main, "parse_questions", lambda text, cats, cfgs=None: (rows, "")),
        ]
        if fetch_page is not None:
            stack.append(patch.object(main, "fetch_page", fetch_page))
        for item in stack:
            item.start()
        try:
            payload = {"url": "", "text": "", "set_title": "测试清单"}
            payload.update(data or {})
            return self.client.post("/questions/ai-import", data=payload, files=files)
        finally:
            for item in stack:
                item.stop()

    def submit_batch(self, import_page: str, title: str = "题目一", set_title: str = "测试清单"):
        data = {
            "category_id": str(self.category_id),
            "title": title,
            "set_title": set_title,
            "source_type": hidden_value(import_page, "source_type") or "",
            "source_url": hidden_value(import_page, "source_url") or "",
            "source_images": hidden_value(import_page, "source_images") or "[]",
            "source_text": hidden_text(import_page) or "",
        }
        return self.client.post("/questions", data=data, follow_redirects=False)

    # ---------- 手动导入 ----------

    def test_manual_import_creates_list_with_manual_source(self):
        resp = self.client.post("/questions", data={
            "category_id": str(self.category_id), "title": "手动导入的题",
            "set_title": "手动清单",
        }, follow_redirects=False)
        self.assertEqual(resp.status_code, 303)
        row = self.set_row("手动清单")
        self.assertEqual(row["source_type"], "manual")
        self.assertEqual(row["source_url"], "")
        self.assertEqual(row["source_text"], "")
        self.assertEqual(row["source_images"], "[]")
        detail = self.client.get(f"/lists/{row['id']}").text
        self.assertIn("手动导入", detail)
        self.assertIn("没有外部链接、图片或文本来源", detail)
        listing = self.client.get("/lists").text
        self.assertIn("来源：", listing)
        self.assertIn("手动导入", listing)

    # ---------- 文本导入 ----------

    def test_text_import_stores_original_text_and_shows_it(self):
        raw_text = "原始面经：Redis 的 RDB 和 AOF 有什么区别？追问了重写流程。"
        page = self.ai_import({"text": raw_text, "set_title": "文本面经"}).text
        self.assertEqual(hidden_value(page, "source_type"), "text")
        self.assertEqual(hidden_text(page), raw_text)
        self.assertEqual(hidden_value(page, "source_url"), "")
        self.assertIn("将同时保存清单来源", page)

        resp = self.submit_batch(page, title="RDB 和 AOF 的区别？", set_title="文本面经")
        self.assertEqual(resp.status_code, 303)
        row = self.set_row("文本面经")
        self.assertEqual(row["source_type"], "text")
        self.assertEqual(row["source_text"], raw_text)
        detail = self.client.get(f"/lists/{row['id']}").text
        self.assertIn("文本原文", detail)
        self.assertIn(raw_text, detail)
        self.assertIn(f"{len(raw_text)} 字", detail)
        listing = self.client.get("/lists").text
        self.assertIn("文本（", listing)

    # ---------- 链接导入 ----------

    def test_link_import_stores_url_and_renders_clickable_link(self):
        url = "https://www.nowcoder.com/feed/main/detail/abc123"
        page_resp = self.ai_import(
            {"url": url, "set_title": "链接面经"},
            fetch_page=lambda u: {"url": u, "title": "面经帖", "text": "正文内容", "images": []},
        )
        page = page_resp.text
        self.assertEqual(hidden_value(page, "source_type"), "link")
        self.assertEqual(hidden_value(page, "source_url"), url)
        self.assertEqual(hidden_text(page), "")

        self.submit_batch(page, set_title="链接面经")
        row = self.set_row("链接面经")
        self.assertEqual(row["source_type"], "link")
        self.assertEqual(row["source_url"], url)
        self.assertEqual(row["source_text"], "")
        detail = self.client.get(f"/lists/{row['id']}").text
        self.assertIn(f'href="{url}"', detail)
        self.assertIn('rel="noopener noreferrer"', detail)
        listing = self.client.get("/lists").text
        self.assertIn(url, listing)

    # ---------- 图片导入 ----------

    def test_image_import_saves_image_file_and_serves_it(self):
        raw = b"\x89PNG\r\n\x1a\nfake-image-content"
        resp = self.ai_import(
            {"set_title": "截图面经"},
            files={"images": ("我的截图.png", raw, "image/png")},
        )
        page = resp.text
        self.assertEqual(hidden_value(page, "source_type"), "image")
        self.assertEqual(hidden_value(page, "source_url"), "")
        self.assertEqual(hidden_text(page), "")
        images = json.loads(hidden_value(page, "source_images"))
        self.assertEqual(len(images), 1)
        filename = images[0]["filename"]
        self.assertRegex(filename, r"^[0-9a-f]{40}\.png$")
        self.assertEqual(images[0]["name"], "我的截图.png")
        saved = self.tmp_path / "list_sources" / filename
        self.assertTrue(saved.is_file())
        self.assertEqual(saved.read_bytes(), raw)

        self.submit_batch(page, set_title="截图面经")
        row = self.set_row("截图面经")
        self.assertEqual(row["source_type"], "image")
        self.assertEqual(json.loads(row["source_images"])[0]["filename"], filename)
        detail = self.client.get(f"/lists/{row['id']}").text
        self.assertIn(f'href="/list-sources/{filename}"', detail)
        self.assertIn(f'src="/list-sources/{filename}"', detail)
        self.assertIn("我的截图.png", detail)
        listing = self.client.get("/lists").text
        self.assertIn("图片（1 张）", listing)

        img = self.client.get(f"/list-sources/{filename}")
        self.assertEqual(img.status_code, 200)
        self.assertEqual(img.headers["content-type"], "image/png")
        self.assertEqual(img.content, raw)
        self.assertEqual(self.client.get("/list-sources/not-a-hash.png").status_code, 404)
        self.assertEqual(
            self.client.get("/list-sources/..%2Fnotebook.db").status_code, 404)

    # ---------- 混合导入 ----------

    def test_mixed_import_keeps_all_parts(self):
        url = "https://example.com/note"
        text = "补充粘贴的文本内容"
        page_resp = self.ai_import(
            {"url": url, "text": text, "set_title": "混合清单"},
            fetch_page=lambda u: {"url": u, "title": "帖子", "text": "页面正文", "images": []},
        )
        page = page_resp.text
        self.assertEqual(hidden_value(page, "source_type"), "mixed")
        self.assertEqual(hidden_value(page, "source_url"), url)
        self.assertEqual(hidden_text(page), text)

        self.submit_batch(page, set_title="混合清单")
        row = self.set_row("混合清单")
        self.assertEqual(row["source_type"], "mixed")
        self.assertEqual(row["source_url"], url)
        self.assertEqual(row["source_text"], text)
        detail = self.client.get(f"/lists/{row['id']}").text
        self.assertIn("混合导入", detail)
        self.assertIn(f'href="{url}"', detail)
        self.assertIn(text, detail)
        listing = self.client.get("/lists").text
        self.assertIn("混合导入（链接 + 文本）", listing)

    # ---------- 同名合并与旧清单 ----------

    def test_same_name_merges_and_upgrades_manual_to_external_then_keeps_it(self):
        # 先手动建同名清单：来源记为手动导入
        self.client.post("/questions", data={
            "category_id": str(self.category_id), "title": "第一题",
            "set_title": "同名清单",
        }, follow_redirects=False)
        self.assertEqual(self.set_row("同名清单")["source_type"], "manual")

        # 再导入文本到同名清单：合并，来源由手动升级为文本
        raw_text = "后来导入的原文"
        page = self.ai_import({"text": raw_text, "set_title": "同名清单"}).text
        self.submit_batch(page, title="第二题", set_title="同名清单")
        row = self.set_row("同名清单")
        self.assertEqual(row["source_type"], "text")
        self.assertEqual(row["source_text"], raw_text)

        # 再来一次手动导入：不覆盖已有的文本来源，仅追加题目
        self.client.post("/questions", data={
            "category_id": str(self.category_id), "title": "第三题",
            "set_title": "同名清单",
        }, follow_redirects=False)
        row = self.set_row("同名清单")
        self.assertEqual(row["source_type"], "text")
        self.assertEqual(row["source_text"], raw_text)
        with db.db() as conn:
            count = conn.execute(
                "SELECT COUNT(*) AS c FROM questions WHERE set_id = ?", (row["id"],)
            ).fetchone()["c"]
        self.assertEqual(count, 3)

    def test_legacy_list_without_source_shows_unrecorded(self):
        with db.db() as conn:
            ts = db.now()
            set_id = conn.execute(
                "INSERT INTO question_sets (name, created_at, updated_at) VALUES (?, ?, ?)",
                ("旧清单", ts, ts),
            ).lastrowid
        detail = self.client.get(f"/lists/{set_id}").text
        self.assertIn("未记录", detail)
        self.assertIn("创建于来源记录功能之前", detail)
        listing = self.client.get("/lists").text
        self.assertIn("旧清单", listing)
        self.assertIn("未记录", listing)


if __name__ == "__main__":
    unittest.main()
