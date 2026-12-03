"""AI 一键导入：链接里带图片时的合并逻辑（不真的调模型）。"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app.db as db
import app.main as main

PAGE_IMAGE_POST = {
    "url": "https://www.nowcoder.com/feed/main/detail/abc",
    "title": "9.12得物JAVA一面面经_牛客网",
    "text": "#得物# #秋招面试记录#",
    "images": ["https://uploadfiles.nowcoder.com/images/1", "https://uploadfiles.nowcoder.com/images/2"],
}


class AiImportLinkImageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = patch.object(db, "DB_PATH", Path(self.tmp.name) / "test.db")
        self.patch.start()
        db.init_db()
        with db.db() as conn:
            conn.execute(
                "INSERT INTO modules (name, sort_order, created_at) VALUES ('Redis', 0, ?)",
                (db.now(),),
            )
        self.client = TestClient(main.app)

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def post(self, **patches):
        stack = [patch.object(main, "resolve_configs", lambda capability: [])]
        stack.append(patch.object(main, "fetch_page", lambda url: dict(PAGE_IMAGE_POST)))
        stack.append(patch.object(main, "fetch_images",
                                  lambda urls, referer="": [(b"a", ".png"), (b"b", ".jpg")]))
        stack.append(patch.object(main, "transcribe_image",
                                  lambda raw, ext, cfgs=None: "OCR" + ext))
        for name, value in patches.items():
            stack.append(patch.object(main, name, value))
        for item in stack:
            item.start()
        try:
            return self.client.post("/questions/ai-import",
                                    data={"url": PAGE_IMAGE_POST["url"], "text": "",
                                          "set_title": ""})
        finally:
            for item in stack:
                item.stop()

    def test_link_images_are_transcribed_and_merged(self):
        seen = {}

        def fake_parse(text, categories, cfgs=None):
            seen["text"] = text
            return [{"category_id": 1, "title": "题目一"}], ""

        resp = self.post(parse_questions=fake_parse)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("来源链接：https://www.nowcoder.com/feed/main/detail/abc", seen["text"])
        self.assertIn("#得物#", seen["text"])
        # 链接里的两张图都要有转录结果进来
        self.assertIn("OCR.png", seen["text"])
        self.assertIn("OCR.jpg", seen["text"])

    def test_total_images_are_capped(self):
        calls = []

        def fake_transcribe(raw, ext, cfgs=None):
            calls.append(ext)
            return "OCR"

        resp = self.post(transcribe_image=fake_transcribe,
                         fetch_images=lambda urls, referer="": [(b"x", ".png")] * 8,
                         parse_questions=lambda text, cats, cfgs=None: ([], ""))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(calls), main.MAX_IMAGES)

    def test_failed_image_download_explains_what_to_do(self):
        resp = self.post(fetch_images=lambda urls, referer="": [],
                         parse_questions=lambda text, cats, cfgs=None: ([], ""))
        self.assertEqual(resp.status_code, 200)
        self.assertIn("图片没能下载下来", resp.text)
        self.assertIn("Ctrl+V", resp.text)


if __name__ == "__main__":
    unittest.main()
