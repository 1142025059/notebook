import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

import app.db as db
import app.novel_import as ni
import app.novels as novels
from app.db import ROOT


INDEX_HTML = """
<html><body>
<h1 class="book-title">测试之书</h1>
<div class="book-meta">所属类目：<a href="/wangluo">网络小说</a> 作者：<a href="/author/x" title="作品集">张三</a></div>
<div class="book-summary"><div class="book-intro"><p>第一行简介。</p><p>第二行简介。</p></div></div>
<ul id="toc-list" class="category-toc-list">
  <li><a href="https://example.com/book/1.html" title="书 第一章">第一章 开端</a></li>
  <li><a href="https://example.com/book/2.html" title="书 第二章">第二章 发展</a></li>
  <li><a href="https://example.com/other/9.html">别的书</a></li>
  <li><a href="/book/3.html">第三章 转折</a></li>
  <li><a href="https://example.com/book/1.html">重复链接</a></li>
</ul>
</body></html>
"""

CHAPTER_HTML = """
<html><body>
<div class="neirong" id="neirong">
  <p>“第一段正文。”<br />第二段正文，<b>有强调</b>。</p>
  <script>adsbygoogle.push({});</script>
  <ins class="adsbygoogle">广告内容不该出现</ins>
  <p>无忧书城 www.51shucheng.net</p>
  <p>本章未完，请点击下一页继续阅读</p>
  <p>第三段正文。</p>
  <div>嵌套容器里的段落。</div>
</div>
<h1 class="chapter-title">第一章 开端</h1>
<div class="reading-ad-bottom"><ins>底部广告</ins></div>
</body></html>
"""


class NovelParseTest(unittest.TestCase):
    def test_parse_index_extracts_meta_and_chapter_links(self):
        info = novels.parse_book_index(INDEX_HTML, "https://example.com/book")
        self.assertEqual(info["title"], "测试之书")
        self.assertEqual(info["author"], "张三")
        self.assertIn("第一行简介", info["description"])
        self.assertIn("第二行简介", info["description"])
        self.assertEqual([c["title"] for c in info["chapters"]],
                         ["第一章 开端", "第二章 发展", "第三章 转折"])
        self.assertEqual([c["idx"] for c in info["chapters"]], [1, 2, 3])
        self.assertEqual(info["chapters"][2]["url"], "https://example.com/book/3.html")

    def test_parse_chapter_and_clean_noise(self):
        parsed = novels.parse_chapter_page(CHAPTER_HTML)
        self.assertTrue(parsed["found"])
        self.assertEqual(parsed["title"], "第一章 开端")
        cleaned = novels.clean_chapter_text(parsed["raw_text"])
        lines = cleaned.splitlines()
        self.assertIn("“第一段正文。”", lines)
        self.assertIn("第二段正文，有强调。", lines)
        self.assertIn("第三段正文。", lines)
        self.assertIn("嵌套容器里的段落。", lines)
        joined = "\n".join(lines)
        for bad in ("广告内容不该出现", "adsbygoogle", "无忧书城", "51shucheng",
                    "本章未完", "底部广告"):
            self.assertNotIn(bad, joined)
        self.assertEqual(novels.validate_chapter_text(cleaned, min_chars=10), [])

    def test_cover_design_varies_by_book_and_variant(self):
        designs = {(novels.cover_design(t, a)) for t, a in (
            ("诡秘之主", "爱潜水的乌贼"), ("蛊真人", "蛊真人"),
            ("斗破苍穹", "天蚕土豆"), ("庆余年", "猫腻"),
            ("凡人修仙传", "忘语"), ("遮天", "辰东"),
        )}
        self.assertGreaterEqual(len(designs), 5)
        self.assertEqual(novels.cover_design("诡秘之主", "爱潜水的乌贼"),
                         novels.cover_design("诡秘之主", "爱潜水的乌贼"))
        variants = {novels.cover_design("诡秘之主", "爱潜水的乌贼", v) for v in range(6)}
        self.assertEqual(len(variants), 6)

    def test_validate_reports_short_and_markup(self):
        issues = novels.validate_chapter_text("太短", min_chars=100)
        self.assertTrue(any("过短" in x for x in issues))
        issues = novels.validate_chapter_text("正常" * 100 + "<script>x</script>", min_chars=10)
        self.assertTrue(any("HTML" in x for x in issues))

    def test_generate_cover_creates_jpeg(self):
        with tempfile.TemporaryDirectory(dir=str(ROOT / "data")) as tmp:
            target = Path(tmp) / "cover.jpg"
            novels.generate_cover(target, "测试之书", "张三", "一句题记")
            self.assertTrue(target.is_file())
            self.assertGreater(target.stat().st_size, 2000)
            with Image.open(target) as im:
                self.assertEqual(im.format, "JPEG")
                self.assertEqual(im.size, (600, 800))


class NovelTestBase(unittest.TestCase):
    def setUp(self):
        (ROOT / "data").mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=str(ROOT / "data"))
        base = Path(self.tmp.name)
        self.files = base / "novels"
        self.db_patch = patch.object(db, "DB_PATH", base / "test.db")
        self.files_patch = patch.object(novels, "FILES_DIR", self.files)
        self.db_patch.start()
        self.files_patch.start()
        db.init_db()

    def tearDown(self):
        self.files_patch.stop()
        self.db_patch.stop()
        self.tmp.cleanup()


class NovelServiceTest(NovelTestBase):
    def test_upsert_novel_is_idempotent_by_source_url(self):
        with db.db() as conn:
            first = novels.upsert_novel(conn, title="书", author="甲", source_url="https://x/book",
                                        cover_path="data/files/novels/1/cover.jpg")
            second = novels.upsert_novel(conn, title="书（修订）", author="乙",
                                         source_url="https://x/book", description="简介")
            self.assertEqual(first, second)
            row = novels.get_novel(conn, first)
            self.assertEqual(row["title"], "书（修订）")
            self.assertEqual(row["author"], "乙")
            self.assertEqual(row["description"], "简介")
            # 不传 cover_path 时保留原封面
            self.assertEqual(row["cover_path"], "data/files/novels/1/cover.jpg")

    def test_upsert_chapters_idempotent_and_progress(self):
        with db.db() as conn:
            nid = novels.upsert_novel(conn, title="书")
            novels.upsert_chapter(conn, nid, 1, "第一章", "第一段\n第二段", "https://x/1")
            novels.upsert_chapter(conn, nid, 2, "第二章", "内容二", "https://x/2")
            novels.upsert_chapter(conn, nid, 1, "第一章（修）", "新内容", "https://x/1")
            chapters = novels.list_chapters(conn, nid)
            self.assertEqual([c["idx"] for c in chapters], [1, 2])
            self.assertEqual(chapters[0]["title"], "第一章（修）")
            self.assertEqual(chapters[0]["word_count"], 3)
            self.assertEqual(novels.get_chapter(conn, nid, 2)["content"], "内容二")

            prev_ch, next_ch = novels.chapter_neighbors(conn, nid, 1)
            self.assertIsNone(prev_ch)
            self.assertEqual(next_ch["idx"], 2)
            prev_ch, next_ch = novels.chapter_neighbors(conn, nid, 2)
            self.assertEqual(prev_ch["idx"], 1)
            self.assertIsNone(next_ch)

            novels.set_progress(conn, nid, 2)
            self.assertEqual(novels.get_novel(conn, nid)["last_chapter_idx"], 2)
            novels.set_progress(conn, nid, 1)
            self.assertEqual(novels.get_novel(conn, nid)["last_chapter_idx"], 1)

    def test_format_size_and_novel_size_bytes(self):
        self.assertEqual(novels.format_size(0), "0 B")
        self.assertEqual(novels.format_size(512), "512 B")
        self.assertEqual(novels.format_size(2048), "2.0 KB")
        self.assertEqual(novels.format_size(3 * 1024 * 1024), "3.0 MB")

        with db.db() as conn:
            nid = novels.upsert_novel(conn, title="书")
            novels.upsert_chapter(conn, nid, 1, "第一章", "正文内容")
            expected = len("第一章".encode()) + len("正文内容".encode())
            self.assertEqual(novels.novel_size_bytes(conn, nid), expected)
            cover = self.files / str(nid) / "cover.jpg"
            cover.parent.mkdir(parents=True, exist_ok=True)
            cover.write_bytes(b"12345")
            novels.update_cover(conn, nid, cover.relative_to(ROOT).as_posix())
            self.assertEqual(novels.novel_size_bytes(conn, nid), expected + 5)

    def test_cover_path_must_stay_inside_novels_dir(self):
        self.files.mkdir(parents=True, exist_ok=True)
        inside = self.files / "1" / "cover.jpg"
        inside.parent.mkdir(parents=True, exist_ok=True)
        inside.write_bytes(b"x")
        rel = inside.relative_to(ROOT).as_posix()
        self.assertEqual(novels.resolve_cover_path(rel), inside.resolve())
        self.assertIsNone(novels.resolve_cover_path("data/notebook.db"))
        self.assertIsNone(novels.resolve_cover_path(str(ROOT / "data" / "test.db")))


class NovelRouteTest(NovelTestBase):
    def setUp(self):
        super().setUp()
        from fastapi.testclient import TestClient
        from app.main import app
        self.client = TestClient(app)
        self.client.__enter__()
        with db.db() as conn:
            self.nid = novels.upsert_novel(
                conn, title="蛊真人", author="蛊真人", description="简介第一行\n简介第二行",
                source_url="https://www.51shucheng.net/wangluo/guzhenren",
            )
            novels.upsert_chapter(conn, self.nid, 1, "第一节：开端", "第一段\n第二段 <b>粗体</b>")
            novels.upsert_chapter(conn, self.nid, 2, "第二节：继续", "第二章内容")
        cover = self.files / str(self.nid) / "cover.jpg"
        novels.generate_cover(cover, "蛊真人", "蛊真人", "题记")
        with db.db() as conn:
            novels.update_cover(conn, self.nid, cover.relative_to(ROOT).as_posix())

    def tearDown(self):
        self.client.__exit__(None, None, None)
        super().tearDown()

    def test_shelf_shows_cover_and_nav(self):
        r = self.client.get("/novels")
        self.assertEqual(r.status_code, 200)
        self.assertIn("蛊真人", r.text)
        self.assertIn(f'src="/novels/{self.nid}/cover?v=', r.text)
        self.assertIn("2 章", r.text)
        self.assertIn('class="nav-link active" href="/novels"', r.text)
        self.assertNotIn('class="nav-link active" href="/"', r.text)

    def test_detail_shows_toc_and_resume(self):
        r = self.client.get(f"/novels/{self.nid}")
        self.assertEqual(r.status_code, 200)
        self.assertIn("第一节：开端", r.text)
        self.assertIn("第二节：继续", r.text)
        self.assertIn("开始阅读", r.text)
        self.assertIn("简介第一行", r.text)
        with db.db() as conn:
            expected = novels.format_size(novels.novel_size_bytes(conn, self.nid))
        self.assertIn("本地正文与封面占用", r.text)
        self.assertIn(f"<b>{expected}</b>", r.text)
        # 未读时没有进度
        self.assertEqual(self.client.get(f"/novels/{self.nid}/read/1").status_code, 200)
        r = self.client.get(f"/novels/{self.nid}")
        self.assertIn("继续阅读 · 第 1 章", r.text)
        self.assertIn("上次读到", r.text)

    def test_reader_escapes_content_updates_progress_and_navigates(self):
        r = self.client.get(f"/novels/{self.nid}/read/1")
        self.assertEqual(r.status_code, 200)
        self.assertIn("<p>第一段</p>", r.text)
        self.assertIn("&lt;b&gt;粗体&lt;/b&gt;", r.text)
        self.assertNotIn("<b>粗体</b>", r.text)
        self.assertIn("已经是第一章", r.text)
        self.assertIn("第二节：继续", r.text)
        self.assertIn(f'href="/novels/{self.nid}/read/2"', r.text)
        with db.db() as conn:
            self.assertEqual(novels.get_novel(conn, self.nid)["last_chapter_idx"], 1)

        r = self.client.get(f"/novels/{self.nid}/read/2")
        self.assertEqual(r.status_code, 200)
        self.assertIn("已是最后一章", r.text)
        with db.db() as conn:
            self.assertEqual(novels.get_novel(conn, self.nid)["last_chapter_idx"], 2)

    def test_refresh_cover_cycles_style_and_updates_file(self):
        with db.db() as conn:
            before = self.files / str(self.nid) / "cover.jpg"
            old_bytes = before.read_bytes()
            self.assertEqual(novels.get_novel(conn, self.nid)["cover_style"], -1)
        r = self.client.post(f"/novels/{self.nid}/cover/refresh", follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertIn("note=", r.headers["location"])
        with db.db() as conn:
            self.assertEqual(novels.get_novel(conn, self.nid)["cover_style"], 1)
        new_bytes = (self.files / str(self.nid) / "cover.jpg").read_bytes()
        self.assertNotEqual(old_bytes, new_bytes)
        with Image.open(self.files / str(self.nid) / "cover.jpg") as im:
            self.assertEqual(im.size, (600, 800))

    def test_missing_redirects_and_cover(self):
        r = self.client.get("/novels/999", follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertEqual(r.headers["location"], "/novels")
        r = self.client.get(f"/novels/{self.nid}/read/99", follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertEqual(r.headers["location"], f"/novels/{self.nid}")
        r = self.client.get(f"/novels/{self.nid}/cover")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["content-type"], "image/jpeg")
        self.assertEqual(self.client.get("/novels/999/cover").status_code, 404)


class NovelShelfServiceTest(NovelTestBase):
    def test_shelf_crud_and_membership(self):
        with db.db() as conn:
            nid = novels.upsert_novel(conn, title="书甲")
            sid = novels.create_shelf(conn, "玄幻")
            self.assertEqual(novels.get_shelf(conn, sid)["name"], "玄幻")
            with self.assertRaises(novels.NovelError):
                novels.create_shelf(conn, "玄幻")
            with self.assertRaises(novels.NovelError):
                novels.create_shelf(conn, "   ")
            novels.rename_shelf(conn, sid, "玄幻精选")
            self.assertEqual(novels.get_shelf(conn, sid)["name"], "玄幻精选")

            novels.set_novel_shelf(conn, nid, sid)
            self.assertEqual(novels.list_novels(conn, sid)[0]["id"], nid)
            self.assertEqual(novels.list_novels(conn, None), [])
            shelves = novels.list_shelves(conn)
            self.assertEqual(shelves[0]["book_count"], 1)
            self.assertEqual(novels.list_novels(conn, "all")[0]["shelf_id"], sid)

            novels.set_novel_shelf(conn, nid, None)
            self.assertEqual(novels.list_novels(conn, sid), [])
            self.assertEqual(novels.list_novels(conn, None)[0]["id"], nid)

            with self.assertRaises(novels.NovelError):
                novels.set_novel_shelf(conn, nid, 999)

    def test_delete_shelf_keeps_books_at_root(self):
        with db.db() as conn:
            nid = novels.upsert_novel(conn, title="书乙")
            sid = novels.create_shelf(conn, "待读")
            novels.set_novel_shelf(conn, nid, sid)
            novels.delete_shelf(conn, sid)
            self.assertIsNone(novels.get_shelf(conn, sid))
            row = novels.get_novel(conn, nid)
            self.assertIsNotNone(row)
            self.assertIsNone(row["shelf_id"])


class NovelShelfRouteTest(NovelTestBase):
    def setUp(self):
        super().setUp()
        from fastapi.testclient import TestClient
        from app.main import app
        self.client = TestClient(app)
        self.client.__enter__()
        with db.db() as conn:
            self.shelf_id = novels.create_shelf(conn, "玄幻")
            self.in_id = novels.upsert_novel(conn, title="架内书")
            self.root_id = novels.upsert_novel(conn, title="散书")
            novels.set_novel_shelf(conn, self.in_id, self.shelf_id)

    def tearDown(self):
        self.client.__exit__(None, None, None)
        super().tearDown()

    def test_home_shows_shelves_and_root_books_as_siblings(self):
        r = self.client.get("/novels")
        self.assertEqual(r.status_code, 200)
        self.assertIn('href="/novels/shelves/%d"' % self.shelf_id, r.text)
        self.assertIn('data-shelf-drop="%d"' % self.shelf_id, r.text)
        self.assertIn('data-open-shelf-dialog', r.text)
        # 根级只放散书，架内书不重复出现在根级
        self.assertIn("散书", r.text)
        self.assertNotIn("架内书", r.text)
        self.assertIn('draggable="true"', r.text)
        self.assertIn('data-novel-id="%d"' % self.root_id, r.text)

    def test_shelf_page_lists_only_its_books(self):
        r = self.client.get(f"/novels/shelves/{self.shelf_id}")
        self.assertEqual(r.status_code, 200)
        self.assertIn("架内书", r.text)
        self.assertNotIn("散书", r.text)
        self.assertIn(f'action="/novels/shelves/{self.shelf_id}/rename"', r.text)
        self.assertIn(f'action="/novels/shelves/{self.shelf_id}/delete"', r.text)
        self.assertIn(f'data-shelf-grid="{self.shelf_id}"', r.text)
        # 旧版的管理大卡片、移架区块、分区标题都已移除
        self.assertNotIn("移到其他书架", r.text)
        self.assertNotIn("这个书架有", r.text)
        self.assertEqual(self.client.get("/novels/shelves/999", follow_redirects=False).status_code, 303)

    def test_home_mixed_grid_and_reorder(self):
        # 新建书架与散书在同级混合列表中，按统一 sort_order 排序
        with db.db() as conn:
            shelf2 = novels.create_shelf(conn, "待读")
            book2 = novels.upsert_novel(conn, title="后来的书")
        r = self.client.get("/novels")
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("<h2>书架</h2>", r.text)
        self.assertNotIn("未分类", r.text)
        self.assertIn('data-root-grid', r.text)
        html = r.text
        # 默认按创建/导入顺序追加：旧书架 → 旧散书 → 新书架 → 新书
        positions = [html.index(f'href="/novels/shelves/{self.shelf_id}"'),
                     html.index(f'href="/novels/{self.root_id}"'),
                     html.index(f'href="/novels/shelves/{shelf2}"'),
                     html.index(f'href="/novels/{book2}"')]
        self.assertEqual(positions, sorted(positions))

        # 把书架拖到最前、书拖到书架前：根级混合重排
        r = self.client.post("/novels/reorder", json={
            "scope": "root",
            "items": [
                {"kind": "shelf", "id": shelf2},
                {"kind": "novel", "id": book2},
                {"kind": "shelf", "id": self.shelf_id},
                {"kind": "novel", "id": self.root_id},
            ],
        })
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["ok"])
        html = self.client.get("/novels").text
        positions = [html.index(f'href="/novels/shelves/{shelf2}"'),
                     html.index(f'href="/novels/{book2}"'),
                     html.index(f'href="/novels/shelves/{self.shelf_id}"'),
                     html.index(f'href="/novels/{self.root_id}"')]
        self.assertEqual(positions, sorted(positions))
        with db.db() as conn:
            orders = [(s["name"], s["sort_order"]) for s in novels.list_shelves(conn)]
            self.assertEqual([n for n, _ in orders], ["待读", "玄幻"])

    def test_shelf_books_reorder(self):
        with db.db() as conn:
            second = novels.upsert_novel(conn, title="架内第二本")
            novels.set_novel_shelf(conn, second, self.shelf_id)
        r = self.client.post("/novels/reorder", json={
            "scope": "shelf", "shelf_id": self.shelf_id,
            "ids": [second, self.in_id],
        })
        self.assertEqual(r.status_code, 200)
        with db.db() as conn:
            order = [b["id"] for b in novels.list_novels(conn, self.shelf_id)]
        self.assertEqual(order, [second, self.in_id])
        bad = self.client.post("/novels/reorder", json={"scope": "shelf", "shelf_id": 999, "ids": []})
        self.assertEqual(bad.status_code, 404)

    def test_create_rename_and_delete_shelf(self):
        r = self.client.post("/novels/shelves", data={"name": "待读"},
                             follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertIn("/novels/shelves/", r.headers["location"])
        new_id = int(r.headers["location"].split("/shelves/")[1].split("?")[0])
        # 重名被拦下并带错误
        r = self.client.post("/novels/shelves", data={"name": "待读"},
                             follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertIn("error=", r.headers["location"])

        r = self.client.post(f"/novels/shelves/{new_id}/rename", data={"name": "已读"},
                             follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        with db.db() as conn:
            self.assertEqual(novels.get_shelf(conn, new_id)["name"], "已读")

        r = self.client.post(f"/novels/shelves/{self.shelf_id}/delete",
                             follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        with db.db() as conn:
            self.assertIsNone(novels.get_shelf(conn, self.shelf_id))
            self.assertIsNone(novels.get_novel(conn, self.in_id)["shelf_id"])

    def test_move_novel_between_root_and_shelf(self):
        # JSON：散书移入书架
        r = self.client.post(f"/novels/{self.root_id}/shelf",
                             json={"shelf_id": self.shelf_id},
                             headers={"Accept": "application/json"})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["shelf_id"], self.shelf_id)
        self.assertEqual(body["shelf_name"], "玄幻")
        # JSON：架内书移出书架
        r = self.client.post(f"/novels/{self.root_id}/shelf", json={"shelf_id": None},
                             headers={"Accept": "application/json"})
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(r.json()["shelf_id"])
        # 表单兜底：带 back 回原页
        r = self.client.post(f"/novels/{self.root_id}/shelf",
                             data={"shelf_id": str(self.shelf_id),
                                   "back": f"/novels/{self.root_id}"},
                             follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertTrue(r.headers["location"].startswith(f"/novels/{self.root_id}?"))
        with db.db() as conn:
            self.assertEqual(novels.get_novel(conn, self.root_id)["shelf_id"], self.shelf_id)
        # 不存在的书架返回 400
        r = self.client.post(f"/novels/{self.root_id}/shelf", json={"shelf_id": 999},
                             headers={"Accept": "application/json"})
        self.assertEqual(r.status_code, 400)
        self.assertFalse(r.json()["ok"])

    def test_detail_shows_shelf_breadcrumb_without_move_form(self):
        r = self.client.get(f"/novels/{self.in_id}")
        self.assertEqual(r.status_code, 200)
        self.assertIn(f'href="/novels/shelves/{self.shelf_id}"', r.text)
        # 书架移动下拉已删除
        self.assertNotIn("移动书架", r.text)
        self.assertNotIn(f'action="/novels/{self.in_id}/shelf"', r.text)
        # 没有来源链接的书不显示同步更新按钮
        self.assertNotIn("同步更新", r.text)

    def test_detail_sync_button_creates_skip_job(self):
        # 给书补一个来源链接
        with db.db() as conn:
            conn.execute("UPDATE novels SET source_url = ? WHERE id = ?",
                         ("https://example.com/book", self.in_id))
        r = self.client.get(f"/novels/{self.in_id}")
        self.assertIn("同步更新", r.text)
        self.assertIn(f'action="/novels/{self.in_id}/sync"', r.text)

        with patch("app.novel_import.spawn_job") as spawn:
            r = self.client.post(f"/novels/{self.in_id}/sync", follow_redirects=False)
            self.assertEqual(r.status_code, 303)
            self.assertIn("/novels/imports/", r.headers["location"])
            with db.db() as conn:
                job = ni.recent_jobs(conn, 1)[0]
            self.assertEqual(job["url"], "https://example.com/book")
            self.assertEqual(job["mode"], "skip")
            self.assertEqual(job["chapter_limit"], 0)
            spawn.assert_called_once_with(job["id"])

        # 同站点已有任务在跑时同步也照常建任务（由站点级限速器统一节流）
        with db.db() as conn:
            running_id = ni.create_job(conn, "https://example.com/other", "skip")
            ni.update_job(conn, running_id, status="running")
        with patch("app.novel_import.spawn_job") as spawn:
            r = self.client.post(f"/novels/{self.in_id}/sync", follow_redirects=False)
            self.assertEqual(r.status_code, 303)
            self.assertIn("/novels/imports/", r.headers["location"])
            self.assertNotIn(f"/novels/imports/{running_id}", r.headers["location"])
            spawn.assert_called_once()

    def test_sync_without_source_url_redirects_with_error(self):
        with patch("app.novel_import.spawn_job") as spawn:
            r = self.client.post(f"/novels/{self.in_id}/sync", follow_redirects=False)
            spawn.assert_not_called()
        self.assertEqual(r.status_code, 303)
        self.assertIn("error=", r.headers["location"])


class ImportScriptTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = ROOT / "tools" / "import_novel.py"
        spec = importlib.util.spec_from_file_location("import_novel", path)
        cls.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.mod)

    def test_canonical_url_strips_slash_and_fragment(self):
        self.assertEqual(
            self.mod.canonical_url("https://www.51shucheng.net/wangluo/guzhenren/#top"),
            "https://www.51shucheng.net/wangluo/guzhenren",
        )

    def test_validate_batch_detects_missing_duplicate_and_short(self):
        ok = [{"idx": 1, "url": "u1", "title": "一", "content": "正文", "paragraphs": 1,
               "word_count": 100, "raw_chars": 100},
              {"idx": 2, "url": "u2", "title": "二", "content": "正文", "paragraphs": 1,
               "word_count": 100, "raw_chars": 100}]
        self.assertEqual(self.mod.validate_batch(ok, 2), [])
        self.assertTrue(self.mod.validate_batch(ok[:1], 2))
        dup = [dict(ok[0]), dict(ok[1], url="u1")]
        self.assertTrue(any("重复" in x for x in self.mod.validate_batch(dup, 2)))
        short = [dict(ok[0]), dict(ok[1], word_count=10)]
        self.assertTrue(any("异常" in x for x in self.mod.validate_batch(short, 2)))


if __name__ == "__main__":
    unittest.main()
