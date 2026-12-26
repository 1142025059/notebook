"""知识总结 AI 导入路由：页面入口、链接/图片合并、草稿确认与来源标记。"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app.db as db
import app.main as main
from app.main import app

PAGE_IMAGE_POST = {
    "url": "https://example.com/post/redis",
    "title": "Redis 持久化笔记",
    "text": "Redis 的 RDB 和 AOF 怎么选",
    "images": ["https://example.com/1.png", "https://example.com/2.jpg"],
}


class SummaryAiImportRouteTest(unittest.TestCase):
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
            self.other_id = conn.execute(
                "INSERT INTO modules (name, sort_order, created_at) VALUES ('MySQL', 1, ?)",
                (db.now(),),
            ).lastrowid
        self.client = TestClient(app)
        self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.patch.stop()
        self.tmp.cleanup()

    def post_import(self, data=None, files=None, parse=None, resolve=None):
        draft = parse or {
            "category_id": self.category_id,
            "title": "Redis 持久化总结",
            "content": "# Redis 持久化总结\n\n## 核心结论\n\nRDB 是快照，AOF 是日志。",
        }
        stack = [
            patch.object(main, "resolve_configs",
                         resolve or (lambda capability: [])),
            patch.object(main, "parse_summary", lambda *a, **kw: (dict(draft), "")),
        ]
        for item in stack:
            item.start()
        try:
            payload = {"text": "", "url": "", "category_id": "", "back": "/summaries"}
            payload.update(data or {})
            return self.client.post("/summaries/ai-import", data=payload, files=files)
        finally:
            for item in stack:
                item.stop()

    def test_entries_present_on_summary_pages(self):
        home = self.client.get("/summaries").text
        self.assertIn('href="/summaries/ai-import"', home)
        category = self.client.get(f"/summaries/categories/{self.category_id}").text
        self.assertIn(f'href="/summaries/ai-import?category={self.category_id}"', category)
        form = self.client.get("/summaries/ai-import").text
        self.assertIn('action="/summaries/ai-import"', form)
        self.assertIn("AI 根据内容自动选择分类", form)
        self.assertIn("AI 生成总结", form)

    def test_text_import_shows_editable_draft_then_saves_with_ai_source(self):
        seen = {}

        def fake_resolve(capability):
            seen.setdefault("capabilities", []).append(capability)
            return []

        def fake_parse(text, categories, cfgs=None, fixed_category_id=0):
            seen.update(text=text, categories=categories,
                        fixed=fixed_category_id, cfgs=cfgs)
            return {
                "category_id": self.category_id,
                "title": "Redis 持久化总结",
                "content": "# Redis 持久化总结\n\n## 核心结论\n\nRDB 是快照，AOF 是日志。",
            }, ""

        with patch.object(main, "resolve_configs", fake_resolve), \
             patch.object(main, "parse_summary", fake_parse):
            resp = self.client.post("/summaries/ai-import", data={
                "text": "Redis RDB 是快照，AOF 是日志", "url": "",
                "category_id": "", "back": "/summaries",
            })
        self.assertEqual(resp.status_code, 200)
        self.assertIn("确认并保存知识总结", resp.text)
        self.assertIn("Redis 持久化总结", resp.text)
        self.assertIn("RDB 是快照，AOF 是日志", resp.text)
        self.assertIn('action="/summaries/ai-import/save"', resp.text)
        self.assertIn('name="content"', resp.text)
        self.assertEqual(seen["text"], "Redis RDB 是快照，AOF 是日志")
        self.assertEqual(seen["fixed"], 0)
        self.assertIn("summary_importer", seen["capabilities"])

        save = self.client.post("/summaries/ai-import/save", data={
            "category_id": str(self.category_id),
            "title": "Redis 持久化总结",
            "content": "# Redis 持久化总结\n\n## 核心结论\n\nRDB 是快照，AOF 是日志。",
            "back": "/summaries",
        }, follow_redirects=False)
        self.assertEqual(save.status_code, 303)
        self.assertRegex(save.headers["location"], r"^/summaries/\d+\?created=1$")
        with db.db() as conn:
            row = conn.execute("SELECT * FROM knowledge_summaries").fetchone()
        self.assertEqual(row["source"], "ai")
        self.assertEqual(row["module_id"], self.category_id)
        detail = self.client.get(f"/summaries/{row['id']}").text
        self.assertIn("AI 导入", detail)
        self.assertIn("RDB 是快照，AOF 是日志", detail)

    def test_fixed_category_passed_to_parser_and_prechecked(self):
        seen = {}

        def fake_parse(text, categories, cfgs=None, fixed_category_id=0):
            seen["fixed"] = fixed_category_id
            return {"category_id": fixed_category_id, "title": "MySQL 索引",
                    "content": "# MySQL 索引\n\n正文"}, ""

        with patch.object(main, "resolve_configs", lambda capability: []), \
             patch.object(main, "parse_summary", fake_parse):
            resp = self.client.post("/summaries/ai-import", data={
                "text": "索引笔记", "url": "",
                "category_id": str(self.other_id), "back": "/summaries",
            })
        self.assertEqual(seen["fixed"], self.other_id)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("MySQL 索引", resp.text)

    def test_link_images_are_transcribed_and_merged(self):
        seen = {"transcribe": []}

        def fake_transcribe(raw, ext, cfgs=None):
            seen["transcribe"].append(ext)
            return "OCR" + ext

        def fake_parse(text, categories, cfgs=None, fixed_category_id=0):
            seen["text"] = text
            return {"category_id": self.category_id, "title": "帖子总结",
                    "content": "# 帖子总结\n\n正文"}, ""

        stack = [
            patch.object(main, "resolve_configs", lambda capability: []),
            patch.object(main, "fetch_page", lambda url: dict(PAGE_IMAGE_POST)),
            patch.object(main, "fetch_images",
                         lambda urls, referer="": [(b"a", ".png"), (b"b", ".jpg")]),
            patch.object(main, "transcribe_image", fake_transcribe),
            patch.object(main, "parse_summary", fake_parse),
        ]
        for item in stack:
            item.start()
        try:
            resp = self.client.post("/summaries/ai-import", data={
                "url": PAGE_IMAGE_POST["url"], "text": "", "category_id": "",
                "back": "/summaries",
            })
        finally:
            for item in stack:
                item.stop()
        self.assertEqual(resp.status_code, 200)
        self.assertIn("来源链接：https://example.com/post/redis", seen["text"])
        self.assertIn("Redis 的 RDB 和 AOF 怎么选", seen["text"])
        self.assertIn("OCR.png", seen["text"])
        self.assertIn("OCR.jpg", seen["text"])

    def test_total_images_are_capped(self):
        calls = []

        def fake_transcribe(raw, ext, cfgs=None):
            calls.append(ext)
            return "OCR"

        with patch.object(main, "resolve_configs", lambda capability: []), \
             patch.object(main, "fetch_page", lambda url: dict(PAGE_IMAGE_POST)), \
             patch.object(main, "fetch_images",
                          lambda urls, referer="": [(b"x", ".png")] * 8), \
             patch.object(main, "transcribe_image", fake_transcribe), \
             patch.object(main, "parse_summary",
                          lambda *a, **kw: ({"category_id": self.category_id,
                                             "title": "T", "content": "# T\n\n正文"}, "")):
            resp = self.client.post("/summaries/ai-import", data={
                "url": PAGE_IMAGE_POST["url"], "text": "", "category_id": "",
                "back": "/summaries",
            })
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(calls), main.MAX_IMAGES)

    def test_validation_and_model_errors_keep_form_input(self):
        resp = self.post_import(data={"text": ""})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("请粘贴文本、填写链接或上传图片", resp.text)

        files = [("images", ("a.png", b"x", "image/png")) for _ in range(main.MAX_IMAGES + 1)]
        resp = self.post_import(data={"text": "保留的文本"}, files=files)
        self.assertEqual(resp.status_code, 200)
        self.assertIn(f"一次最多上传 {main.MAX_IMAGES} 张图片", resp.text)
        self.assertIn("保留的文本", resp.text)

        with patch.object(main, "resolve_configs", lambda capability: []), \
             patch.object(main, "parse_summary",
                          side_effect=main.AIError("模型连接失败")):
            resp = self.client.post("/summaries/ai-import", data={
                "text": "保留的素材", "url": "", "category_id": str(self.other_id),
                "back": "/summaries",
            })
        self.assertEqual(resp.status_code, 200)
        self.assertIn("模型连接失败", resp.text)
        self.assertIn("保留的素材", resp.text)
        self.assertIn(f'value="{self.other_id}" selected', resp.text)

    def test_link_image_failure_explains_what_to_do(self):
        with patch.object(main, "resolve_configs", lambda capability: []), \
             patch.object(main, "fetch_page", lambda url: dict(PAGE_IMAGE_POST)), \
             patch.object(main, "fetch_images", lambda urls, referer="": []), \
             patch.object(main, "parse_summary",
                          side_effect=AssertionError("不应调用整理模型")):
            resp = self.client.post("/summaries/ai-import", data={
                "url": PAGE_IMAGE_POST["url"], "text": "", "category_id": "",
                "back": "/summaries",
            })
        self.assertEqual(resp.status_code, 200)
        self.assertIn("图片没能下载下来", resp.text)
        self.assertIn("Ctrl+V", resp.text)

    def test_faithful_mode_is_default_on_form_and_rewrite_is_optional(self):
        form = self.client.get("/summaries/ai-import").text
        self.assertIn('name="mode" value="faithful" checked', form)
        self.assertIn('name="mode" value="rewrite"', form)
        self.assertIn("忠实原文导入", form)
        self.assertIn("AI 生成总结", form)
        form_rewrite = self.client.get("/summaries/ai-import?mode=rewrite").text
        self.assertIn('name="mode" value="rewrite" checked', form_rewrite)

    def test_faithful_text_import_keeps_original_verbatim_without_calling_model(self):
        text = "# 原文标题\n\n## 小节\n\n原文**加粗**内容，不改写。"
        with patch.object(main, "resolve_configs", lambda capability: []), \
             patch.object(main, "parse_summary",
                          side_effect=AssertionError("忠实原文不应调用整理模型")):
            resp = self.client.post("/summaries/ai-import", data={
                "mode": "faithful", "text": text, "url": "",
                "category_id": "", "back": "/summaries",
            })
        self.assertEqual(resp.status_code, 200)
        self.assertIn("已按原文忠实导入", resp.text)
        self.assertIn("原文**加粗**内容，不改写。", resp.text)
        self.assertIn('name="mode" value="faithful"', resp.text)
        self.assertIn("未配置", resp.text)   # 没配置模型时提示默认分类，但仍导入成功
        self.assertIn('value="原文标题"', resp.text)

        save = self.client.post("/summaries/ai-import/save", data={
            "category_id": str(self.category_id), "title": "原文标题",
            "content": text, "back": "/summaries", "mode": "faithful",
        }, follow_redirects=False)
        self.assertEqual(save.status_code, 303)
        with db.db() as conn:
            row = conn.execute("SELECT * FROM knowledge_summaries").fetchone()
        self.assertEqual(row["source"], "ai")
        self.assertEqual(row["content"], text)

    def test_faithful_link_import_localizes_images_and_honors_fixed_category(self):
        import io as _io
        from PIL import Image
        import app.ai.article_importer as article_importer

        buf = _io.BytesIO()
        Image.new("RGB", (120, 80), "red").save(buf, "PNG")
        html = (
            "<html><head><title>示例文章 | 示例站</title>"
            "<meta property='og:title' content='原文标题'></head><body>"
            "<article class='markdown-body'><h1>原文标题</h1>"
            "<p>第一段原文</p><h2>小节一</h2><p>第二段原文</p>"
            "<p><img src='https://cdn.example.com/pic.png' alt='示意图'></p>"
            "</article></body></html>"
        )
        assets = Path(self.tmp.name) / "article-assets"
        with patch.object(article_importer, "ASSETS_DIR", assets), \
             patch.object(article_importer.iu, "_fetch", lambda url: html), \
             patch.object(article_importer.iu, "_throttle", lambda host: None), \
             patch.object(article_importer, "_fetch_image_bytes",
                          lambda key, referer="": (buf.getvalue(), "image/png")), \
             patch.object(main, "resolve_configs",
                          side_effect=AssertionError("指定分类后不应调用模型")), \
             patch.object(main, "parse_summary",
                          side_effect=AssertionError("忠实原文不应调用整理模型")):
            resp = self.client.post("/summaries/ai-import", data={
                "mode": "faithful", "url": "https://example.com/posts/demo.html",
                "text": "", "category_id": str(self.other_id), "back": "/summaries",
            })
        self.assertEqual(resp.status_code, 200)
        self.assertIn("已按原文忠实导入", resp.text)
        self.assertIn("原文标题", resp.text)
        self.assertIn("第一段原文", resp.text)
        self.assertIn("第二段原文", resp.text)
        self.assertIn("/static/article-assets/example-com-posts-demo/01.webp", resp.text)
        self.assertIn('value="原文标题"', resp.text)
        self.assertIn(f'value="{self.other_id}" selected', resp.text)
        saved = list((assets / "example-com-posts-demo").glob("*.webp"))
        self.assertEqual(len(saved), 1)

    def test_save_validation_error_rerenders_draft(self):
        resp = self.client.post("/summaries/ai-import/save", data={
            "category_id": str(self.category_id), "title": "保留标题",
            "content": "   ", "back": "/summaries",
        })
        self.assertEqual(resp.status_code, 200)
        self.assertIn("正文不能为空", resp.text)
        self.assertIn("保留标题", resp.text)
        with db.db() as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) AS c FROM knowledge_summaries").fetchone()["c"], 0)


if __name__ == "__main__":
    unittest.main()