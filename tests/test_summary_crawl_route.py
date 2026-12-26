"""知识总结「内容爬取」路由：入口、只接受链接的表单、爬取预览与保存来源标记。"""

import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image

import app.ai.article_importer as article_importer
import app.db as db
import app.main as main
from app.main import app


class SummaryCrawlRouteTest(unittest.TestCase):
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

    def _article_html(self):
        return (
            "<html><head><title>示例文章 | 示例站</title>"
            "<meta property='og:title' content='原文标题'></head><body>"
            "<article class='markdown-body'><h1>原文标题</h1>"
            "<p>第一段原文</p><h2>小节一</h2><p>第二段原文</p>"
            "<p><img src='https://cdn.example.com/pic.png' alt='示意图'></p>"
            "</article></body></html>"
        )

    def _png(self):
        buf = io.BytesIO()
        Image.new("RGB", (120, 80), "red").save(buf, "PNG")
        return buf.getvalue()

    def _patch_crawl(self, assets):
        return [
            patch.object(article_importer, "ASSETS_DIR", assets),
            patch.object(article_importer.iu, "_fetch", lambda url: self._article_html()),
            patch.object(article_importer.iu, "_throttle", lambda host: None),
            patch.object(article_importer, "_fetch_image_bytes",
                         lambda key, referer="": (self._png(), "image/png")),
        ]

    def test_entries_and_form_only_accept_link(self):
        home = self.client.get("/summaries").text
        self.assertIn('href="/summaries/crawl"', home)
        self.assertIn("内容爬取", home)
        self.assertNotIn("/summaries/ai-import", home)
        category = self.client.get(f"/summaries/categories/{self.category_id}").text
        self.assertIn(f'href="/summaries/crawl?category={self.category_id}"', category)
        form = self.client.get(f"/summaries/crawl?category={self.category_id}").text
        self.assertIn('action="/summaries/crawl"', form)
        self.assertIn('name="url"', form)
        self.assertIn('name="category_id"', form)
        self.assertNotIn('name="text"', form)
        self.assertNotIn('type="file"', form)
        self.assertNotIn('name="mode"', form)
        self.assertNotIn("AI 生成总结", form)
        self.assertNotIn("自动选择分类", form)
        self.assertIn("开始爬取", form)
        # 旧 AI 导入地址不再提供页面/保存入口（会落到详情路由的参数校验报错）
        self.assertNotEqual(self.client.get("/summaries/ai-import").status_code, 200)
        self.assertNotEqual(self.client.get("/summaries/ai-import/save").status_code, 200)

    def test_missing_url_or_category_shows_error_and_keeps_input(self):
        resp = self.client.post("/summaries/crawl", data={
            "url": "", "category_id": str(self.category_id), "back": "/summaries",
        })
        self.assertEqual(resp.status_code, 200)
        self.assertIn("请填写要爬取的文章链接", resp.text)

        url = "https://example.com/posts/keep.html"
        resp = self.client.post("/summaries/crawl", data={
            "url": url, "category_id": "", "back": "/summaries",
        })
        self.assertEqual(resp.status_code, 200)
        self.assertIn("请选择归档分类", resp.text)
        self.assertIn(f'value="{url}"', resp.text)

    def test_crawl_link_builds_editable_draft_then_saves_with_crawl_source(self):
        assets = Path(self.tmp.name) / "article-assets"
        patches = self._patch_crawl(assets)
        for item in patches:
            item.start()
        try:
            with patch.object(main, "resolve_configs",
                              side_effect=AssertionError("内容爬取不应调用模型配置")), \
                 patch("app.ai.llm.chat_messages",
                       side_effect=AssertionError("内容爬取不应调用模型")):
                resp = self.client.post("/summaries/crawl", data={
                    "url": "https://example.com/posts/demo.html",
                    "category_id": str(self.other_id),
                    "back": "/summaries",
                })
        finally:
            for item in patches:
                item.stop()
        self.assertEqual(resp.status_code, 200)
        self.assertIn("确认并保存知识总结", resp.text)
        self.assertIn("已按原文爬取", resp.text)
        self.assertIn("原文标题", resp.text)
        self.assertIn("第一段原文", resp.text)
        self.assertIn("第二段原文", resp.text)
        self.assertIn("/static/article-assets/example-com-posts-demo/01.webp", resp.text)
        self.assertIn('value="原文标题"', resp.text)
        self.assertIn(f'value="{self.other_id}" selected', resp.text)
        self.assertIn('action="/summaries/crawl/save"', resp.text)
        self.assertIn("内容爬取", resp.text)
        self.assertNotIn("AI 导入", resp.text)
        saved = list((assets / "example-com-posts-demo").glob("*.webp"))
        self.assertEqual(len(saved), 1)

        save = self.client.post("/summaries/crawl/save", data={
            "category_id": str(self.other_id), "title": "原文标题",
            "content": "# 原文标题\n\n第一段原文",
            "back": "/summaries",
        }, follow_redirects=False)
        self.assertEqual(save.status_code, 303)
        self.assertRegex(save.headers["location"], r"^/summaries/\d+\?created=1$")
        with db.db() as conn:
            row = conn.execute("SELECT * FROM knowledge_summaries").fetchone()
        self.assertEqual(row["source"], "crawl")
        self.assertEqual(row["module_id"], self.other_id)
        self.assertEqual(row["title"], "原文标题")
        detail = self.client.get(f"/summaries/{row['id']}").text
        self.assertIn("内容爬取", detail)
        self.assertNotIn("AI 导入", detail)
        self.assertIn("第一段原文", detail)

    def test_crawl_error_keeps_url_and_category_selected(self):
        with patch.object(article_importer.iu, "_fetch", side_effect=article_importer.AIError("抓取失败")):
            resp = self.client.post("/summaries/crawl", data={
                "url": "https://example.com/posts/fail.html",
                "category_id": str(self.other_id),
                "back": "/summaries",
            })
        self.assertEqual(resp.status_code, 200)
        self.assertIn("抓取失败", resp.text)
        self.assertIn('value="https://example.com/posts/fail.html"', resp.text)
        self.assertIn(f'value="{self.other_id}" selected', resp.text)
        self.assertNotIn("确认并保存知识总结", resp.text)

    def test_save_validation_error_rerenders_draft(self):
        resp = self.client.post("/summaries/crawl/save", data={
            "category_id": str(self.category_id), "title": "保留标题",
            "content": "   ", "back": "/summaries",
        })
        self.assertEqual(resp.status_code, 200)
        self.assertIn("正文不能为空", resp.text)
        self.assertIn("保留标题", resp.text)
        self.assertIn('action="/summaries/crawl/save"', resp.text)
        with db.db() as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) AS c FROM knowledge_summaries").fetchone()["c"], 0)


if __name__ == "__main__":
    unittest.main()