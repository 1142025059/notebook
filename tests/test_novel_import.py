import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

import app.db as db
import app.novels as novels
import app.novel_import as ni
from app.db import ROOT

BOOK_URL = "https://example.com/book"


def make_index(chapter_titles):
    links = "".join(
        f'<li><a href="{BOOK_URL}/{i}.html">{title}</a></li>'
        for i, title in enumerate(chapter_titles, 1)
    )
    return (
        '<h1 class="book-title">导入之书</h1>'
        '<div class="book-meta">作者：<a href="/author/a" title="作品集">作者甲</a></div>'
        '<div class="book-intro"><p>这是一段用来测试的简介。</p></div>'
        f'<ul id="toc-list">{links}</ul>'
    )


def make_chapter(title, seed="正文"):
    paras = [
        f"{title} 的第 {i} 段，{seed}内容需要足够长才能通过字数校验。" * 3
        for i in range(1, 6)
    ]
    body = "<br />".join(paras)
    return (
        f'<div class="neirong" id="neirong"><p>{body}</p></div>'
        f'<h1 class="chapter-title">{title}</h1>'
    )


class FakeResponse:
    def __init__(self, text, status=200):
        self.text = text
        self.status_code = status
        self.encoding = "utf-8"

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeClient:
    def __init__(self, pages, fail_urls=(), on_get=None):
        self.pages = pages
        self.fail_urls = set(fail_urls)
        self.on_get = on_get
        self.requested = []
        self.closed = False

    def get(self, url):
        self.requested.append(url)
        if self.on_get:
            self.on_get(url)
        if url in self.fail_urls:
            raise RuntimeError("模拟网络错误")
        return FakeResponse(self.pages[url])

    def close(self):
        self.closed = True


class SlowConcurrentClient(FakeClient):
    """模拟慢响应并统计同时在途的请求数，用来验证小并发抓取。"""

    def __init__(self, pages, delay=0.06):
        super().__init__(pages)
        self.delay = delay
        self.active = 0
        self.max_active = 0
        self._lock = threading.Lock()

    def get(self, url):
        with self._lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            time.sleep(self.delay)
            return super().get(url)
        finally:
            with self._lock:
                self.active -= 1


class ImportBase(unittest.TestCase):
    def setUp(self):
        (ROOT / "data").mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=str(ROOT / "data"))
        base = Path(self.tmp.name)
        self.db_patch = patch.object(db, "DB_PATH", base / "test.db")
        self.files_patch = patch.object(novels, "FILES_DIR", base / "novels")
        self.db_patch.start()
        self.files_patch.start()
        db.init_db()

    def tearDown(self):
        self.files_patch.stop()
        self.db_patch.stop()
        self.tmp.cleanup()

    def make_pages(self, titles, seed="正文", override=None):
        pages = {BOOK_URL: make_index(titles)}
        for i, title in enumerate(titles, 1):
            pages[f"{BOOK_URL}/{i}.html"] = make_chapter(title, seed)
        if override:
            pages.update(override)
        return pages

    def new_job(self, mode="skip", url=BOOK_URL):
        with db.db() as conn:
            return ni.create_job(conn, url, mode)


class ImportWorkerTest(ImportBase):
    def test_whole_book_added_and_cover_generated(self):
        job_id = self.new_job()
        titles = ["第一章 开始", "第二章 继续", "第三章 结束"]
        client = FakeClient(self.make_pages(titles))
        ni.run_job(job_id, delay=0, workers=1, client_factory=lambda: client)

        with db.db() as conn:
            job = ni.get_job(conn, job_id)
            novel = novels.get_novel(conn, job["novel_id"])
            chapters = novels.list_chapters(conn, novel["id"])
        self.assertEqual(job["status"], "done")
        self.assertEqual((job["total"], job["done"], job["added"], job["updated"],
                          job["skipped"], job["failed"]), (3, 3, 3, 0, 0, 0))
        self.assertIn("导入完成：新增 3 章", job["message"])
        self.assertEqual(job["title"], "导入之书")
        self.assertEqual(novel["source_url"], BOOK_URL)
        self.assertEqual([c["title"] for c in chapters], titles)
        self.assertTrue((ROOT / novel["cover_path"]).is_file())
        self.assertTrue(client.closed)

    def test_skip_mode_does_not_refetch_existing_chapters(self):
        titles = ["第一章 开始", "第二章 继续", "第三章 结束"]
        first = FakeClient(self.make_pages(titles, seed="旧"))
        ni.run_job(self.new_job("skip"), delay=0, workers=1, client_factory=lambda: first)

        job_id = self.new_job("skip")
        changed = self.make_pages(titles, seed="新")
        second = FakeClient(changed)
        ni.run_job(job_id, delay=0, workers=1, client_factory=lambda: second)

        with db.db() as conn:
            job = ni.get_job(conn, job_id)
            novel = novels.get_novel(conn, job["novel_id"])
            content = novels.get_chapter(conn, novel["id"], 1)["content"]
        self.assertEqual(second.requested, [BOOK_URL])
        self.assertEqual((job["status"], job["done"], job["added"], job["updated"],
                          job["skipped"], job["failed"]), ("done", 3, 0, 0, 3, 0))
        self.assertIn("旧", content)
        self.assertNotIn("新", content)

    def test_overwrite_mode_refetches_and_updates_content(self):
        titles = ["第一章 开始", "第二章 继续"]
        ni.run_job(self.new_job("skip"), delay=0,
                   client_factory=lambda: FakeClient(self.make_pages(titles, seed="旧")))
        job_id = self.new_job("overwrite")
        client = FakeClient(self.make_pages(titles, seed="新"))
        ni.run_job(job_id, delay=0, workers=1, client_factory=lambda: client)

        with db.db() as conn:
            job = ni.get_job(conn, job_id)
            novel = novels.get_novel(conn, job["novel_id"])
            content = novels.get_chapter(conn, novel["id"], 1)["content"]
        self.assertEqual(client.requested, [BOOK_URL, f"{BOOK_URL}/1.html", f"{BOOK_URL}/2.html"])
        self.assertEqual((job["status"], job["updated"], job["added"], job["skipped"]),
                         ("done", 2, 0, 0))
        self.assertIn("新", content)
        self.assertNotIn("旧", content)

    def test_failed_chapter_recorded_and_resume_only_fetches_missing(self):
        titles = ["第一章 开始", "第二章 继续", "第三章 结束"]
        job_id = self.new_job("skip")
        failing = FakeClient(self.make_pages(titles), fail_urls=[f"{BOOK_URL}/2.html"])
        ni.run_job(job_id, delay=0, workers=1, client_factory=lambda: failing)
        with db.db() as conn:
            job = ni.get_job(conn, job_id)
            novel = novels.get_novel(conn, job["novel_id"])
            idxs = [c["idx"] for c in novels.list_chapters(conn, novel["id"])]
        self.assertEqual(job["status"], "done")
        self.assertEqual((job["done"], job["added"], job["failed"]), (3, 2, 1))
        self.assertEqual(idxs, [1, 3])
        detail = ni.parse_failed_detail(job["failed_detail"])
        self.assertEqual(detail[0]["idx"], 2)

        # 重新提交并选 skip：只补抓缺失的第 2 章
        job2 = self.new_job("skip")
        retry = FakeClient(self.make_pages(titles))
        ni.run_job(job2, delay=0, workers=1, client_factory=lambda: retry)
        with db.db() as conn:
            job2_row = ni.get_job(conn, job2)
            idxs = [c["idx"] for c in novels.list_chapters(conn, novel["id"])]
        self.assertEqual(retry.requested, [BOOK_URL, f"{BOOK_URL}/2.html"])
        self.assertEqual((job2_row["status"], job2_row["added"], job2_row["skipped"],
                          job2_row["failed"]), ("done", 1, 2, 0))
        self.assertEqual(idxs, [1, 2, 3])

    def test_consecutive_failures_abort_job(self):
        titles = ["第一章", "第二章", "第三章"]
        pages = self.make_pages(titles)
        fails = [f"{BOOK_URL}/1.html", f"{BOOK_URL}/2.html", f"{BOOK_URL}/3.html"]
        job_id = self.new_job()
        with patch.object(ni, "MAX_CONSECUTIVE_FAILURES", 2):
            ni.run_job(job_id, delay=0,
                       client_factory=lambda: FakeClient(pages, fail_urls=fails))
        with db.db() as conn:
            job = ni.get_job(conn, job_id)
        self.assertEqual(job["status"], "failed")
        self.assertIn("连续 2 章抓取失败", job["message"])
        self.assertEqual(job["failed"], 2)
        self.assertEqual(job["done"], 2)

    def test_cancel_keeps_already_written_chapters(self):
        titles = ["第一章 开始", "第二章 继续", "第三章 结束"]
        pages = self.make_pages(titles)
        job_id = self.new_job()
        event = threading.Event()

        def on_get(url):
            if url == f"{BOOK_URL}/2.html":
                event.set()  # 第 1 章已落库、开始抓第 2 章时请求取消

        client = FakeClient(pages, on_get=on_get)
        ni.run_job(job_id, delay=0, workers=1, client_factory=lambda: client, cancel_event=event)
        with db.db() as conn:
            job = ni.get_job(conn, job_id)
            idxs = [c["idx"] for c in novels.list_chapters(conn, job["novel_id"])]
        self.assertEqual(job["status"], "cancelled")
        # 第 2 章已在途并成功返回，会照常入库；之后不再发起新请求
        self.assertEqual((job["done"], job["added"]), (2, 2))
        self.assertIn("已取消", job["message"])
        self.assertEqual(idxs, [1, 2])
        self.assertNotIn(f"{BOOK_URL}/3.html", client.requested)

    def test_index_failure_marks_job_failed(self):
        job_id = self.new_job()
        client = FakeClient({}, fail_urls=[BOOK_URL])
        ni.run_job(job_id, delay=0, workers=1, client_factory=lambda: client)
        with db.db() as conn:
            job = ni.get_job(conn, job_id)
        self.assertEqual(job["status"], "failed")
        self.assertIn("导入失败", job["message"])
        self.assertIn("抓取失败", job["message"])

    def test_resume_interrupted_requeues_active_jobs(self):
        running = self.new_job()
        pending = self.new_job()
        done = self.new_job()
        with db.db() as conn:
            ni.update_job(conn, running, status="running", done=5)
            ni.update_job(conn, done, status="done")
            ids = ni.resume_interrupted(conn)
            self.assertEqual(ids, [running, pending])
            row = ni.get_job(conn, running)
            self.assertEqual(row["status"], "pending")
            self.assertIn("自动继续", row["message"])
            self.assertEqual(ni.get_job(conn, done)["status"], "done")

    def test_job_percent_and_reset_for_resume(self):
        self.assertEqual(ni.job_percent({"total": 0, "done": 0}), "0")
        self.assertEqual(ni.job_percent({"total": 1000, "done": 9}), "0.9")
        self.assertEqual(ni.job_percent({"total": 1000, "done": 500}), "50")
        self.assertEqual(ni.job_percent({"total": 1000, "done": 1000}), "100")
        job_id = self.new_job()
        with db.db() as conn:
            ni.update_job(conn, job_id, status="failed", done=10, added=8, failed=2,
                          current_idx=10, current_title="第十章", finished_at="2027-01-02 10:00:00",
                          failed_detail='[{"idx": 2}]', message="失败")
            ni.reset_job_for_resume(conn, job_id)
            row = ni.get_job(conn, job_id)
        self.assertEqual(row["status"], "pending")
        self.assertEqual((row["done"], row["added"], row["failed"]), (0, 0, 0))
        self.assertEqual(row["failed_detail"], "[]")
        self.assertEqual(row["finished_at"], "")
        self.assertEqual(row["current_idx"], 0)


class ImportConcurrencyTest(ImportBase):
    def test_small_concurrency_speeds_up_and_keeps_order(self):
        titles = [f"第{i}章" for i in range(1, 7)]
        job_id = self.new_job("skip")
        client = SlowConcurrentClient(self.make_pages(titles), delay=0.06)
        ni.run_job(job_id, delay=0, workers=3, client_factory=lambda: client)
        with db.db() as conn:
            job = ni.get_job(conn, job_id)
            novel = novels.get_novel(conn, job["novel_id"])
            chapters = novels.list_chapters(conn, novel["id"])
        self.assertEqual((job["status"], job["done"], job["added"], job["failed"]),
                         ("done", 6, 6, 0))
        self.assertEqual([c["idx"] for c in chapters], [1, 2, 3, 4, 5, 6])
        self.assertGreaterEqual(client.max_active, 2)  # 确实并发在途
        self.assertLessEqual(client.max_active, 3)     # 并发上限受 workers 约束

    def test_forbidden_status_stops_job_without_retrying(self):
        job_id = self.new_job("overwrite")
        pages = self.make_pages(["第一章", "第二章", "第三章"])

        class ForbiddenClient(FakeClient):
            def __init__(self, mapping):
                super().__init__(mapping)
                self.calls = []

            def get(self, url):
                self.calls.append(url)
                if url == BOOK_URL:
                    return FakeResponse(pages[url])
                return FakeResponse("forbidden", status=403)

        client = ForbiddenClient(pages)
        ni.run_job(job_id, delay=0, workers=1, client_factory=lambda: client)
        with db.db() as conn:
            job = ni.get_job(conn, job_id)
            novel = novels.get_novel(conn, job["novel_id"]) if job["novel_id"] else None
            chapter_count = len(novels.list_chapters(conn, novel["id"])) if novel else 0
        self.assertEqual(job["status"], "failed")
        self.assertIn("403", job["message"])
        self.assertIn("访问限制", job["message"])
        # 403 明确拒绝：不重试，也不继续请求后面的章节
        self.assertEqual(client.calls, [BOOK_URL, f"{BOOK_URL}/1.html"])
        self.assertEqual(chapter_count, 0)

    def test_429_cools_down_then_continues(self):
        job_id = self.new_job("overwrite")
        pages = self.make_pages(["第一章", "第二章"])
        calls = []

        class ThrottleOnceClient(FakeClient):
            def __init__(self, mapping):
                super().__init__(mapping)
                self.hit = 0

            def get(self, url):
                calls.append(url)
                if url != BOOK_URL and self.hit == 0:
                    self.hit += 1
                    return FakeResponse("too many requests", status=429)
                return super().get(url)

        with patch.object(ni, "RATE_LIMIT_WAIT", 0.0):
            client = ThrottleOnceClient(pages)
            ni.run_job(job_id, delay=0, workers=1, client_factory=lambda: client)
        with db.db() as conn:
            job = ni.get_job(conn, job_id)
            chapters = novels.list_chapters(conn, job["novel_id"])
        self.assertEqual(job["status"], "done")
        self.assertEqual(len(chapters), 2)
        # 第一次遇 429 后冷却重试同一章，不丢章节
        self.assertEqual(calls.count(f"{BOOK_URL}/1.html"), 2)

    def test_persistent_429_retries_then_stops(self):
        job_id = self.new_job("overwrite")
        pages = self.make_pages(["第一章", "第二章"])
        calls = []

        class Always429Client(FakeClient):
            def get(self, url):
                calls.append(url)
                if url == BOOK_URL:
                    return FakeResponse(pages[url])
                return FakeResponse("too many requests", status=429)

        with patch.object(ni, "RATE_LIMIT_WAIT", 0.0):
            ni.run_job(job_id, delay=0, workers=1,
                       client_factory=lambda: Always429Client(pages))
        with db.db() as conn:
            job = ni.get_job(conn, job_id)
        self.assertEqual(job["status"], "failed")
        self.assertIn("429", job["message"])
        # 目录 1 次 + 同一章重试 RATE_LIMIT_MAX_RETRIES + 1 次，随后判失败
        expected_attempts = ni.RATE_LIMIT_MAX_RETRIES + 1
        self.assertEqual(calls, [BOOK_URL] + [f"{BOOK_URL}/1.html"] * expected_attempts)

    def test_limiter_cooldown_and_tighten(self):
        limiter = ni._RateLimiter(0)
        self.assertTrue(limiter.wait())
        limiter.cooldown(0.08)
        start = time.monotonic()
        dist = threading.Event()
        self.assertTrue(limiter.wait(dist))
        self.assertGreaterEqual(time.monotonic() - start, 0.05)
        slow = ni._RateLimiter(0.4)
        slow.tighten()
        self.assertAlmostEqual(slow.interval, 0.64, places=2)
        for _ in range(10):
            slow.tighten()
        self.assertLessEqual(slow.interval, ni.MAX_SITE_DELAY)

    def test_rate_limit_on_index_aborts_without_retry(self):
        job_id = self.new_job()

        class BlockedClient:
            def __init__(self):
                self.calls = 0

            def get(self, url):
                self.calls += 1
                return FakeResponse("forbidden", status=403)

            def close(self):
                pass

        client = BlockedClient()
        ni.run_job(job_id, delay=0, workers=1, client_factory=lambda: client)
        with db.db() as conn:
            job = ni.get_job(conn, job_id)
        self.assertEqual(job["status"], "failed")
        self.assertIn("403", job["message"])
        self.assertEqual(client.calls, 1)


class ImportRouteTest(ImportBase):
    def setUp(self):
        super().setUp()
        from fastapi.testclient import TestClient
        from app.main import app
        self.client = TestClient(app)
        self.client.__enter__()
        self.spawn_patch = patch.object(ni, "spawn_job", lambda *a, **k: None)
        self.spawn_patch.start()

    def tearDown(self):
        self.spawn_patch.stop()
        self.client.__exit__(None, None, None)
        super().tearDown()

    def test_shelf_has_import_button_and_form_page(self):
        r = self.client.get("/novels")
        self.assertEqual(r.status_code, 200)
        # 书架放两个按钮：导入任务（小说模块内的按钮，不是独立侧栏模块）和导入书籍
        self.assertIn('href="/novels/import"', r.text)
        self.assertIn("导入书籍", r.text)
        self.assertIn('class="btn task-entry" href="/novels/imports"', r.text)
        self.assertNotIn('data-import-form', r.text)
        self.assertNotIn('class="nav-link active" href="/novels/imports"', r.text)
        self.assertNotIn('class="nav-link " href="/novels/imports"', r.text)

        r = self.client.get("/novels/import")
        self.assertEqual(r.status_code, 200)
        self.assertIn('data-import-form', r.text)
        self.assertIn('action="/novels/imports"', r.text)
        self.assertIn('name="url"', r.text)
        self.assertIn('name="mode"', r.text)
        self.assertIn('value="skip"', r.text)
        self.assertIn('value="overwrite"', r.text)
        self.assertIn("开始导入", r.text)
        self.assertIn('href="/novels">‹ 返回书架</a>', r.text)
        # 和导入任务页一致：直接用页头标题 + 返回按钮，不再放多余的面包屑
        self.assertNotIn('class="breadcrumb"', r.text)
        self.assertIn('class="page-head"', r.text)

    def test_create_job_redirects_to_progress_and_status_json(self):
        r = self.client.post("/novels/imports", data={
            "url": BOOK_URL + "/#top", "mode": "skip",
        }, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertEqual(r.headers["location"], "/novels/imports/1")
        with db.db() as conn:
            job = ni.get_job(conn, 1)
        self.assertEqual(job["url"], BOOK_URL)
        self.assertEqual(job["mode"], "skip")
        self.assertEqual(job["status"], "pending")

        page = self.client.get("/novels/imports/1")
        self.assertEqual(page.status_code, 200)
        self.assertIn("排队中", page.text)
        self.assertIn("data-import-job=\"1\"", page.text)
        self.assertIn("停止任务", page.text)

        status = self.client.get("/novels/imports/1/status")
        self.assertEqual(status.status_code, 200)
        data = status.json()
        self.assertEqual(data["status"], "pending")
        self.assertEqual(data["percent"], 0.0)
        self.assertEqual(data["percent_text"], "0")
        self.assertEqual(data["failed_detail"], [])
        with db.db() as conn:
            ni.update_job(conn, 1, total=1000, done=9)
        data = self.client.get("/novels/imports/1/status").json()
        self.assertEqual(data["percent_text"], "0.9")
        self.assertEqual(data["percent"], 0.9)

    def test_json_submit_returns_job_immediately(self):
        r = self.client.post("/novels/imports", json={"url": BOOK_URL, "mode": "overwrite"},
                             headers={"Accept": "application/json"})
        self.assertEqual(r.status_code, 201)
        data = r.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["job_id"], 1)
        self.assertEqual(data["page_url"], "/novels/imports/1")
        self.assertEqual(data["status_url"], "/novels/imports/1/status")
        with db.db() as conn:
            job = ni.get_job(conn, 1)
        self.assertEqual(job["mode"], "overwrite")
        self.assertEqual(job["status"], "pending")

    def test_only_one_active_job_and_invalid_url(self):
        first = self.client.post("/novels/imports", data={"url": BOOK_URL, "mode": "skip"},
                                 follow_redirects=False)
        self.assertEqual(first.status_code, 303)
        second = self.client.post("/novels/imports", data={"url": "https://example.com/other",
                                                           "mode": "skip"},
                                  follow_redirects=False)
        self.assertEqual(second.status_code, 303)
        self.assertIn("/novels/imports/1", second.headers["location"])
        self.assertIn("error=", second.headers["location"])
        with db.db() as conn:
            self.assertEqual(len(ni.recent_jobs(conn, limit=10)), 1)

        # JSON 路径：已有任务在跑返回 409，并给出进行中任务的地址
        r = self.client.post("/novels/imports", json={"url": "https://example.com/other"},
                             headers={"Accept": "application/json"})
        self.assertEqual(r.status_code, 409)
        body = r.json()
        self.assertFalse(body["ok"])
        self.assertEqual(body["active_job_id"], 1)
        self.assertEqual(body["active_job_url"], "/novels/imports/1")

        # 把进行中的任务结束掉，再验证非法链接
        with db.db() as conn:
            ni.update_job(conn, 1, status="done")
        r = self.client.post("/novels/imports", data={"url": "ftp://x", "mode": "skip"},
                             follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertTrue(r.headers["location"].startswith("/novels/import?error="))
        r = self.client.post("/novels/imports", json={"url": "ftp://x", "mode": "skip"},
                             headers={"Accept": "application/json"})
        self.assertEqual(r.status_code, 400)
        self.assertFalse(r.json()["ok"])
        self.assertIn("http", r.json()["error"])
        with db.db() as conn:
            self.assertEqual(len(ni.recent_jobs(conn, limit=10)), 1)

    def test_shelf_banner_and_badge_when_job_active(self):
        r = self.client.get("/novels")
        self.assertNotIn("btn-badge", r.text)
        self.client.post("/novels/imports", data={"url": BOOK_URL, "mode": "skip"},
                         follow_redirects=False)
        r = self.client.get("/novels")
        self.assertIn("正在导入", r.text)
        self.assertIn('href="/novels/imports/1"', r.text)
        # 导入任务按钮左上角出现红色数字角标
        self.assertIn('class="btn-badge"', r.text)
        self.assertIn('data-job-banner="1"', r.text)
        with db.db() as conn:
            ni.update_job(conn, 1, status="done")
        r = self.client.get("/novels")
        self.assertNotIn("btn-badge", r.text)

    def test_task_list_page_and_active_job_row(self):
        with db.db() as conn:
            done_id = ni.create_job(conn, BOOK_URL, "overwrite")
            ni.update_job(conn, done_id, status="done", title="旧任务", total=10, done=10,
                          added=10, message="导入完成")
            active_id = ni.create_job(conn, "https://example.com/other", "skip")
            ni.update_job(conn, active_id, status="running", title="正在抓的书",
                          total=200, done=25, added=20, skipped=5)
        r = self.client.get("/novels/imports")
        self.assertEqual(r.status_code, 200)
        self.assertIn("导入任务", r.text)
        self.assertIn("《正在抓的书》", r.text)
        self.assertIn("data-task-row=\"%d\"" % active_id, r.text)
        self.assertNotIn("data-task-row=\"%d\"" % done_id, r.text)
        self.assertIn("12.5%", r.text)
        self.assertIn("《旧任务》", r.text)
        # 导入任务页面仍属于小说模块：侧栏高亮「小说」，页头带返回书架按钮
        self.assertIn('class="nav-link active" href="/novels"', r.text)
        self.assertIn('href="/novels">‹ 返回书架</a>', r.text)
        # 页头只留标题和返回按钮，不放多余的长说明 / 重复的导入入口
        self.assertNotIn("每一次整本书导入的记录都在这里", r.text)
        self.assertNotIn('href="/novels/import"', r.text)

    def test_resume_route_restarts_failed_job(self):
        with db.db() as conn:
            job_id = ni.create_job(conn, BOOK_URL, "skip")
            ni.update_job(conn, job_id, status="failed", done=10, added=8, failed=2,
                          message="导入失败")
        with patch.object(ni, "spawn_job") as spawn:
            r = self.client.post(f"/novels/imports/{job_id}/resume", follow_redirects=False)
            spawn.assert_called_once_with(job_id)
        self.assertEqual(r.status_code, 303)
        self.assertIn("/novels/imports/1", r.headers["location"])
        self.assertIn("note=", r.headers["location"])
        with db.db() as conn:
            job = ni.get_job(conn, job_id)
        self.assertEqual(job["status"], "pending")
        self.assertEqual(job["done"], 0)
        # 任务页在失败状态时提供「继续抓取」按钮
        with db.db() as conn:
            ni.update_job(conn, job_id, status="failed", message="中断")
        page = self.client.get(f"/novels/imports/{job_id}")
        self.assertIn("继续抓取（跳过已存在）", page.text)

    def test_resume_full_clears_chapter_limit(self):
        with db.db() as conn:
            job_id = ni.create_job(conn, BOOK_URL, "skip", limit=2)
            ni.update_job(conn, job_id, status="done", total=2, done=2, added=2,
                          title="导入之书", message="导入完成")
        # 继续抓取整本：清掉 chapter_limit，skip 仍保留
        with patch.object(ni, "spawn_job") as spawn:
            r = self.client.post(f"/novels/imports/{job_id}/resume", data={"full": "1"},
                                 follow_redirects=False)
            spawn.assert_called_once_with(job_id)
        self.assertEqual(r.status_code, 303)
        with db.db() as conn:
            job = ni.get_job(conn, job_id)
        self.assertEqual(job["chapter_limit"], 0)
        self.assertEqual(job["mode"], "skip")
        self.assertEqual(job["status"], "pending")
        # 任务页在有限制时给出「继续导入整本」按钮
        with db.db() as conn:
            limited = ni.create_job(conn, BOOK_URL, "skip", limit=11)
            ni.update_job(conn, limited, status="failed", done=11, failed=1,
                          title="导入之书", message="中断")
        page = self.client.get(f"/novels/imports/{limited}")
        self.assertIn("本次仅导入前 11 章", page.text)
        self.assertIn("继续导入整本", page.text)
        self.assertEqual(page.text.count('name="full"'), 1)

    def test_resume_route_blocked_by_another_active_job(self):
        with db.db() as conn:
            running_id = ni.create_job(conn, BOOK_URL, "skip")
            ni.update_job(conn, running_id, status="running")
            failed_id = ni.create_job(conn, "https://example.com/other", "skip")
            ni.update_job(conn, failed_id, status="failed")
        with patch.object(ni, "spawn_job") as spawn:
            r = self.client.post(f"/novels/imports/{failed_id}/resume", follow_redirects=False)
            spawn.assert_not_called()
        self.assertEqual(r.status_code, 303)
        self.assertIn("error=", r.headers["location"])
        with db.db() as conn:
            self.assertEqual(ni.get_job(conn, failed_id)["status"], "failed")
        # 对已经在跑的任务再点恢复：不重复起线程
        with patch.object(ni, "spawn_job") as spawn:
            r = self.client.post(f"/novels/imports/{running_id}/resume", follow_redirects=False)
            spawn.assert_not_called()
        self.assertEqual(r.status_code, 303)

    def test_import_page_shows_active_job_banner_and_prefill(self):
        self.client.post("/novels/imports", data={"url": BOOK_URL, "mode": "skip"},
                         follow_redirects=False)
        r = self.client.get("/novels/import")
        self.assertEqual(r.status_code, 200)
        self.assertIn("已有导入任务在进行", r.text)
        self.assertIn("/novels/imports/1", r.text)
        self.assertIn("disabled", r.text)

        # 错误回显时保留刚才填的链接和所选方式
        with db.db() as conn:
            ni.update_job(conn, 1, status="done")
        r = self.client.get("/novels/import?" + urlencode({
            "error": "链接格式不对", "url": "https://x/book", "mode": "overwrite",
        }))
        self.assertIn("https://x/book", r.text)
        self.assertIn("链接格式不对", r.text)
        self.assertIn('value="overwrite" checked', r.text)

    def test_cancel_route(self):
        self.client.post("/novels/imports", data={"url": BOOK_URL, "mode": "skip"},
                         follow_redirects=False)
        with patch.object(ni, "request_cancel", return_value=True) as cancel:
            r = self.client.post("/novels/imports/1/cancel", follow_redirects=False)
            cancel.assert_called_once_with(1)
        self.assertEqual(r.status_code, 303)
        self.assertIn("/novels/imports/1", r.headers["location"])
        with db.db() as conn:
            self.assertEqual(ni.get_job(conn, 1)["message"], "正在停止…")

    def test_cancel_route_without_worker_marks_cancelled(self):
        self.client.post("/novels/imports", data={"url": BOOK_URL, "mode": "skip"},
                         follow_redirects=False)
        with patch.object(ni, "request_cancel", return_value=False):
            r = self.client.post("/novels/imports/1/cancel", follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        with db.db() as conn:
            job = ni.get_job(conn, 1)
        self.assertEqual(job["status"], "cancelled")
        self.assertEqual(job["message"], "已取消")

    def test_terminal_job_page_shows_novel_link_and_failed_list(self):
        with db.db() as conn:
            novel_id = novels.upsert_novel(conn, title="导入之书", source_url=BOOK_URL)
            job_id = ni.create_job(conn, BOOK_URL, "overwrite")
            ni.update_job(conn, job_id, status="done", title="导入之书", novel_id=novel_id,
                          total=3, done=3, added=2, failed=1,
                          failed_detail='[{"idx": 2, "title": "第二章", "error": "超时"}]',
                          message="导入完成：新增 2 章，失败 1 章")
        r = self.client.get(f"/novels/imports/{job_id}")
        self.assertEqual(r.status_code, 200)
        self.assertIn("已完成", r.text)
        self.assertIn("查看《导入之书》", r.text)
        self.assertIn("失败章节（1）", r.text)
        self.assertIn("第二章", r.text)
        self.assertNotIn("停止任务", r.text)

    def test_missing_job_redirects_and_status_404(self):
        r = self.client.get("/novels/imports/999", follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertEqual(r.headers["location"], "/novels/imports")
        self.assertEqual(self.client.get("/novels/imports/999/status").status_code, 404)


class MultiSourceTest(ImportBase):
    """多源识别、按站点隔离与章节上限。"""

    OTHER_URL = "https://other.org/book/6acc18dabc7a5394353ce4a0"
    OTHER_CHAPTER = OTHER_URL + "/6acc18ddbc7a5394353ce4b2"

    def _spa_pages(self):
        ids = ["6acc18ddbc7a5394353ce4b2", "6acc18ddbc7a5394353ce4b3", "6acc18ddbc7a5394353ce4b4"]
        links = "".join(f'<a href="{self.OTHER_URL}/{cid}">第{i}章 试读</a>'
                        for i, cid in enumerate(ids, 1))
        index = (
            '<html><head><meta property="og:title" content="测试之书 - 作者乙 - 在线阅读 - 某站">'
            '<meta name="author" content="作者乙">'
            '<meta name="description" content="测试简介。"></head>'
            f'<body><h1>测试之书</h1><div class="catalog">{links}</div></body></html>'
        )
        # 章节 HTML 只有很短的骨架正文，其余在 JSON 接口里
        short_html = (
            '<html><body><div class="reader-columns"><p class="reader-paragraph">试读片段</p>'
            '</div><h1>第1章 试读</h1></body></html>'
        )
        body = "这是一段来自章节接口的测试正文。" * 12
        pages = {self.OTHER_URL: index}
        for i, cid in enumerate(ids, 1):
            pages[f"{self.OTHER_URL}/{cid}"] = short_html
            pages[f"https://other.org/api/chapters/{cid}?navigation=1"] = (
                f'{{"title": "第{i}章 试读", "content": "{body}"}}'
            )
        return pages

    def test_site_key_normalization(self):
        from app import novel_sources as ns
        self.assertEqual(ns.site_key("https://www.51shucheng.net/a/b"), "51shucheng.net")
        self.assertEqual(ns.site_key("https://JIUTIANZW.COM/book/1"), "jiutianzw.com")
        self.assertEqual(ns.site_key("https://m.qidian.com/book/1"), "qidian.com")
        self.assertNotEqual(ns.site_key(self.OTHER_URL), ns.site_key(BOOK_URL))

    def test_generic_html_index_and_chapter_extraction(self):
        from app import novel_sources as ns
        pages = self._spa_pages()
        source = ns.detect_source(FakeClient(pages), pages[self.OTHER_URL], self.OTHER_URL)
        self.assertEqual(source.info["title"], "测试之书")
        self.assertEqual(source.info["author"], "作者乙")
        self.assertEqual(len(source.chapters), 3)
        text, title = source.extract_chapter(FakeClient(pages), source.chapters[0])
        self.assertIn("来自章节接口的测试正文", text)
        self.assertEqual(title, "第1章 试读")
        self.assertEqual(novels.validate_chapter_text(text), [])

    def test_generic_html_content_container(self):
        from app import novel_sources as ns
        body = "普通段落里的正文内容。" * 20
        html = (
            '<html><body><nav><a href="/">首页</a></nav>'
            '<article class="chapter-content"><p>' + body + '</p></article>'
            '<h1>第一章 正文</h1></body></html>'
        )
        parsed = ns.parse_generic_chapter(html)
        self.assertTrue(parsed["found"])
        self.assertEqual(parsed["title"], "第一章 正文")
        self.assertIn("普通段落里的正文内容", parsed["text"])

    def test_multi_source_job_with_chapter_limit(self):
        pages = self._spa_pages()
        with db.db() as conn:
            job_id = ni.create_job(conn, self.OTHER_URL, "skip", limit=1)
        client = FakeClient(pages)
        ni.run_job(job_id, delay=0, workers=1, client_factory=lambda: client)
        with db.db() as conn:
            job = ni.get_job(conn, job_id)
            novel = novels.get_novel(conn, job["novel_id"])
            chapters = novels.list_chapters(conn, novel["id"])
            content = novels.get_chapter(conn, novel["id"], 1)["content"]
        self.assertEqual(job["status"], "done")
        self.assertEqual((job["total"], job["added"], job["failed"]), (1, 1, 0))
        self.assertEqual(job["site_key"], "other.org")
        self.assertEqual(job["chapter_limit"], 1)
        self.assertEqual(len(chapters), 1)
        self.assertIn("来自章节接口的测试正文", content)



    def test_different_sites_can_run_concurrently(self):
        from fastapi.testclient import TestClient
        from app.main import app
        with patch.object(ni, "spawn_job"), TestClient(app) as client:
            first = client.post("/novels/imports", json={"url": BOOK_URL},
                                headers={"Accept": "application/json"})
            self.assertEqual(first.status_code, 201)
            second = client.post("/novels/imports", json={"url": self.OTHER_URL},
                                 headers={"Accept": "application/json"})
            self.assertEqual(second.status_code, 201)
            self.assertNotEqual(first.json()["job_id"], second.json()["job_id"])
            # 同站点再来一个仍被拦截
            third = client.post("/novels/imports", json={"url": self.OTHER_URL + "/x"},
                                headers={"Accept": "application/json"})
            self.assertEqual(third.status_code, 409)
            self.assertEqual(third.json()["active_job_id"], second.json()["job_id"])
            with db.db() as conn:
                self.assertEqual(len(ni.active_jobs(conn)), 2)
                r = client.get("/novels")
                self.assertEqual(r.text.count('data-job-banner='), 2)
                ni.update_job(conn, 1, status="done")
                ni.update_job(conn, 2, status="done")
            # 不同站点的限速器互不共享
            a = ni.get_limiter("site-a.org", 0.4)
            b = ni.get_limiter("site-b.org", 0.4)
            self.assertIsNot(a, b)

    def test_limit_form_and_validation(self):
        from fastapi.testclient import TestClient
        from app.main import app
        with TestClient(app) as client:
            r = client.get("/novels/import?" + urlencode({"url": self.OTHER_URL, "limit": 10}))
            self.assertIn('name="limit"', r.text)
            bad = client.post("/novels/imports", json={"url": self.OTHER_URL, "limit": -3},
                              headers={"Accept": "application/json"})
            self.assertEqual(bad.status_code, 400)
            with db.db() as conn:
                self.assertEqual(ni.recent_jobs(conn, 10), [])


if __name__ == "__main__":
    unittest.main()
