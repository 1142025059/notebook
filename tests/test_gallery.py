import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

import app.db as db
import app.gallery as gallery
from app.db import ROOT


def png_bytes(width=32, height=20):
    buf = io.BytesIO()
    Image.new("RGB", (width, height), (220, 30, 30)).save(buf, "PNG")
    return buf.getvalue()


def jpeg_bytes(width=24, height=16):
    buf = io.BytesIO()
    Image.new("RGB", (width, height), (30, 120, 220)).save(buf, "JPEG")
    return buf.getvalue()


class GalleryTestBase(unittest.TestCase):
    def setUp(self):
        (ROOT / "data").mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=str(ROOT / "data"))
        base = Path(self.tmp.name)
        self.db_patch = patch.object(db, "DB_PATH", base / "test.db")
        self.files_patch = patch.object(gallery, "FILES_DIR", base / "gallery")
        self.db_patch.start()
        self.files_patch.start()
        db.init_db()

    def tearDown(self):
        self.files_patch.stop()
        self.db_patch.stop()
        self.tmp.cleanup()


class GalleryServiceTest(GalleryTestBase):
    def setUp(self):
        super().setUp()
        with db.db() as conn:
            self.category_id = gallery.create_category(conn, "scene", "咖啡馆")

    def test_groups_and_categories(self):
        with db.db() as conn:
            groups = {g["key"]: g for g in gallery.load_groups(conn)}
            self.assertEqual(groups["scene"]["categories"], 1)
            self.assertEqual(groups["scene"]["images"], 0)
            self.assertEqual(groups["character"]["images"], 0)

            categories = gallery.list_categories(conn, "scene")
            self.assertEqual(len(categories), 1)
            self.assertEqual(categories[0]["name"], "咖啡馆")
            self.assertEqual(categories[0]["total"], 0)

            with self.assertRaises(gallery.GalleryError):
                gallery.create_category(conn, "scene", "咖啡馆")
            with self.assertRaises(gallery.GalleryError):
                gallery.create_category(conn, "scene", "  ")

    def test_save_image_creates_original_and_thumb(self):
        with db.db() as conn:
            image_id = gallery.save_image(conn, self.category_id, png_bytes(),
                                          "a.png", ".png")
            row = gallery.get_image(conn, image_id)
            self.assertEqual(row["original_name"], "a.png")
            self.assertEqual(row["mime"], "image/png")
            self.assertEqual((row["width"], row["height"]), (32, 20))
            self.assertTrue(row["file_path"].endswith("original.png"))
            self.assertTrue(row["thumb_path"].endswith("thumb.webp"))

            original = ROOT / row["file_path"]
            thumb = ROOT / row["thumb_path"]
            self.assertTrue(original.is_file())
            self.assertTrue(thumb.is_file())
            self.assertEqual(thumb.read_bytes()[:4], b"RIFF")
            self.assertEqual(thumb.read_bytes()[8:12], b"WEBP")

            categories = gallery.list_categories(conn, "scene")
            self.assertEqual(categories[0]["total"], 1)
            self.assertEqual(categories[0]["cover_id"], image_id)

    def test_jpeg_uses_detected_format(self):
        with db.db() as conn:
            image_id = gallery.save_image(conn, self.category_id, jpeg_bytes(),
                                          "photo.jpg", ".jpg")
            row = gallery.get_image(conn, image_id)
            self.assertEqual(row["mime"], "image/jpeg")
            self.assertTrue(row["file_path"].endswith("original.jpg"))

    def test_reject_invalid_and_oversize(self):
        with db.db() as conn:
            with self.assertRaises(gallery.GalleryError):
                gallery.save_image(conn, self.category_id, b"", "empty.png", ".png")
            with self.assertRaises(gallery.GalleryError):
                gallery.save_image(conn, self.category_id, b"not an image",
                                   "fake.png", ".png")
            with self.assertRaises(gallery.GalleryError):
                gallery.save_image(conn, self.category_id, b"x" * 100,
                                   "a.txt", ".txt")
            with patch.object(gallery, "MAX_IMAGE_BYTES", 10):
                with self.assertRaises(gallery.GalleryError):
                    gallery.save_image(conn, self.category_id, b"x" * 20,
                                       "big.png", ".png")
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS c FROM gallery_images"
            ).fetchone()["c"], 0)

    def test_delete_image_and_category(self):
        with db.db() as conn:
            image_id = gallery.save_image(conn, self.category_id, png_bytes(),
                                          "a.png", ".png")
            image_path = ROOT / gallery.get_image(conn, image_id)["file_path"]
            self.assertTrue(image_path.is_file())

            with self.assertRaises(gallery.GalleryError):
                gallery.delete_category(conn, self.category_id)

            gallery.delete_image(conn, image_id)
            self.assertIsNone(gallery.get_image(conn, image_id))
            self.assertFalse(image_path.parent.exists())

            gallery.delete_category(conn, self.category_id)
            self.assertIsNone(gallery.get_category(conn, self.category_id))


class GalleryRouteTest(GalleryTestBase):
    def setUp(self):
        super().setUp()
        from fastapi.testclient import TestClient
        from app.main import app
        self.client = TestClient(app)
        self.client.__enter__()
        with db.db() as conn:
            self.category_id = gallery.create_category(conn, "scene", "咖啡馆")

    def tearDown(self):
        self.client.__exit__(None, None, None)
        super().tearDown()

    def test_pages_and_create_category(self):
        for url in ("/gallery", "/gallery/groups/scene",
                    f"/gallery/categories/{self.category_id}"):
            r = self.client.get(url)
            self.assertEqual(r.status_code, 200)
        r = self.client.get("/gallery")
        self.assertIn("场景", r.text)
        self.assertIn("角色", r.text)
        self.assertIn("物品", r.text)

        r = self.client.post("/gallery/groups/character/categories",
                             data={"name": "剑士"}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        r = self.client.get("/gallery/groups/character")
        self.assertIn("剑士", r.text)

        r = self.client.post("/gallery/groups/character/categories",
                             data={"name": "剑士"}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertIn("error=", r.headers["location"])

    def test_upload_view_serve_and_delete(self):
        data = png_bytes()
        r = self.client.post(
            f"/gallery/categories/{self.category_id}/upload",
            files=[("files", ("a.png", data, "image/png"))],
            follow_redirects=False,
        )
        self.assertEqual(r.status_code, 303)
        with db.db() as conn:
            image = conn.execute("SELECT * FROM gallery_images").fetchone()
        self.assertIsNotNone(image)
        image_id = image["id"]

        r = self.client.get(f"/gallery/images/{image_id}")
        self.assertEqual(r.status_code, 200)
        self.assertIn("data-lightbox", r.text)
        self.assertIn("image-lightbox", r.text)
        r = self.client.get(f"/gallery/images/{image_id}/thumb")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["content-type"], "image/webp")
        r = self.client.get(f"/gallery/images/{image_id}/file")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["content-type"], "image/png")
        r = self.client.get(f"/gallery/categories/{self.category_id}")
        self.assertIn(f"/gallery/images/{image_id}/thumb", r.text)
        self.assertIn("data-lightbox", r.text)

        r = self.client.post(f"/gallery/images/{image_id}/delete",
                             follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        with db.db() as conn:
            self.assertIsNone(gallery.get_image(conn, image_id))
        self.assertFalse((gallery.FILES_DIR / str(image_id)).exists())

    def test_invalid_uploads_do_not_create_rows(self):
        cases = [
            ("files", ("a.txt", b"hello", "text/plain")),
            ("files", ("fake.png", b"not image", "image/png")),
            ("files", ("empty.png", b"", "image/png")),
        ]
        for field, payload in cases:
            r = self.client.post(
                f"/gallery/categories/{self.category_id}/upload",
                files=[(field, payload)], follow_redirects=False,
            )
            self.assertEqual(r.status_code, 303)
            self.assertIn("error=", r.headers["location"])
        with db.db() as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS c FROM gallery_images"
            ).fetchone()["c"], 0)

    def test_category_delete_guard(self):
        with db.db() as conn:
            image_id = gallery.save_image(conn, self.category_id, png_bytes(),
                                          "a.png", ".png")
        r = self.client.post(f"/gallery/categories/{self.category_id}/delete",
                             follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        with db.db() as conn:
            self.assertIsNotNone(gallery.get_category(conn, self.category_id))
            gallery.delete_image(conn, image_id)
        r = self.client.post(f"/gallery/categories/{self.category_id}/delete",
                             follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        with db.db() as conn:
            self.assertIsNone(gallery.get_category(conn, self.category_id))


if __name__ == "__main__":
    unittest.main()