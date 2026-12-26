import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app.db as db
from app.summaries import (SummaryError, clear_summary_views, create_summary,
                           delete_summary, get_summary, list_recent_summary_views,
                           list_summaries, load_summary_categories, next_summary,
                           record_summary_view, search_summaries, update_summary)
from app.main import app
from fastapi.testclient import TestClient


class SummaryServiceTest(unittest.TestCase):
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

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_create_read_update_delete(self):
        with db.db() as conn:
            sid = create_summary(conn, self.category_id, " 标题 ", "# 正文\n\n内容")
            row = get_summary(conn, sid)
            self.assertEqual(row["title"], "标题")
            self.assertEqual(row["content"], "# 正文\n\n内容")
            self.assertEqual(row["category_name"], "Redis")

            self.assertTrue(update_summary(conn, sid, self.category_id, "新标题", "新正文"))
            row = get_summary(conn, sid)
            self.assertEqual(row["title"], "新标题")
            self.assertEqual(row["content"], "新正文")

            self.assertTrue(delete_summary(conn, sid))
            self.assertIsNone(get_summary(conn, sid))

    def test_validation(self):
        with db.db() as conn:
            with self.assertRaises(SummaryError):
                create_summary(conn, self.category_id, "标题", "   ")
            with self.assertRaises(SummaryError):
                create_summary(conn, 9999, "标题", "正文")

    def test_counts_list_and_search(self):
        with db.db() as conn:
            create_summary(conn, self.category_id, "Redis AOF", "AOF 是日志追加")
            create_summary(conn, self.category_id, "Redis RDB", "RDB 是快照")
            categories = load_summary_categories(conn)
            self.assertEqual(categories[0]["total"], 2)
            self.assertEqual(len(list_summaries(conn, self.category_id)), 2)
            self.assertEqual(len(search_summaries(conn, q="AOF")), 1)
            self.assertEqual(len(search_summaries(conn, q="不存在")), 0)
    def test_next_summary_follows_list_order(self):
        with db.db() as conn:
            a = create_summary(conn, self.category_id, "第一篇", "正文 A")
            b = create_summary(conn, self.category_id, "第二篇", "正文 B")
            c = create_summary(conn, self.category_id, "第三篇", "正文 C")
            # 列表页顺序是 updated_at DESC, id DESC：c、b、a
            order = [r["id"] for r in list_summaries(conn, self.category_id)]
            self.assertEqual(order, [c, b, a])
            # 「下一个」= 列表里排在当前后面的那一篇
            self.assertEqual(next_summary(conn, c, self.category_id)["id"], b)
            self.assertEqual(next_summary(conn, b, self.category_id)["id"], a)
            # 最后一篇没有下一个
            self.assertIsNone(next_summary(conn, a, self.category_id))
            # 另一分类的条目不参与
            other = conn.execute(
                "INSERT INTO modules (name, sort_order, created_at) VALUES ('MySQL', 1, ?)",
                (db.now(),),
            ).lastrowid
            d = create_summary(conn, other, "别的分类", "正文 D")
            self.assertIsNone(next_summary(conn, d, other))
            self.assertEqual(next_summary(conn, b, self.category_id)["id"], a)
            # 不存在的条目
            self.assertIsNone(next_summary(conn, 9999, self.category_id))

    def test_view_history_upserts_orders_and_cascades(self):
        with db.db() as conn:
            a = create_summary(conn, self.category_id, "Redis AOF", "AOF 是日志追加")
            b = create_summary(conn, self.category_id, "Redis RDB", "RDB 是快照")
            conn.execute(
                "INSERT INTO summary_views (summary_id, viewed_at) VALUES (?, ?)",
                (a, "2020-01-01 10:00:00.000001"),
            )
            conn.execute(
                "INSERT INTO summary_views (summary_id, viewed_at) VALUES (?, ?)",
                (b, "2020-01-01 10:00:00.000002"),
            )
            views = list_recent_summary_views(conn)
            self.assertEqual([v["id"] for v in views], [b, a])
            self.assertEqual(views[0]["category_name"], "Redis")
            # 再打开一次 a：不新增记录，只把浏览时间刷新到最前
            record_summary_view(conn, a)
            views = list_recent_summary_views(conn)
            self.assertEqual([v["id"] for v in views], [a, b])
            self.assertEqual(len(views), 2)
            # 总结删掉，浏览记录跟着级联删除
            delete_summary(conn, b)
            self.assertEqual([v["id"] for v in list_recent_summary_views(conn)], [a])
            clear_summary_views(conn)
            self.assertEqual(list_recent_summary_views(conn), [])


class SummaryHistoryRouteTest(unittest.TestCase):
    """知识总结浏览历史：详情页自动记录、列表倒序、清空、删除后不留记录。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = patch.object(db, "DB_PATH", Path(self.tmp.name) / "test.db")
        self.patch.start()
        self.client = TestClient(app)
        self.client.__enter__()
        with db.db() as conn:
            self.category_id = conn.execute(
                "INSERT INTO modules (name, sort_order, created_at) "
                "VALUES ('计算机网络', 0, ?)",
                (db.now(),),
            ).lastrowid
            self.first = create_summary(conn, self.category_id, "HTTPS 笔记",
                                        "# HTTPS\n\n正文")
            self.second = create_summary(conn, self.category_id, "TCP 笔记",
                                         "# TCP\n\n正文")

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.patch.stop()
        self.tmp.cleanup()

    def test_detail_records_view_and_history_lists_recent_first(self):
        self.client.get(f"/summaries/{self.first}")
        self.client.get(f"/summaries/{self.second}")
        # 重复打开第一篇：只刷新时间，不新增记录
        self.client.get(f"/summaries/{self.first}")
        with db.db() as conn:
            rows = conn.execute(
                "SELECT summary_id FROM summary_views ORDER BY summary_id"
            ).fetchall()
        self.assertEqual([r["summary_id"] for r in rows],
                         [self.first, self.second])

        page = self.client.get("/summaries/history").text
        self.assertIn("浏览历史", page)
        self.assertIn("共 2 条", page)
        self.assertIn("阅读进度仅保存在当前浏览器", page)
        self.assertIn(f'href="/summaries/{self.first}?back=/summaries/history"', page)
        self.assertIn(f'href="/summaries/{self.second}?back=/summaries/history"', page)
        self.assertIn(f'data-progress-for="{self.first}"', page)
        self.assertIn('id="summary-history-clear"', page)
        self.assertIn("nb:summary-progress:v1:", page)
        self.assertIn("计算机网络", page)
        # 最近看的第一篇排在第二篇前面
        self.assertLess(page.index("HTTPS 笔记"), page.index("TCP 笔记"))

    def test_detail_has_browser_local_reading_progress(self):
        page = self.client.get(f"/summaries/{self.first}").text
        self.assertIn(f'data-summary-id="{self.first}"', page)
        self.assertIn("nb:summary-progress:v1:", page)
        self.assertIn("window.localStorage.setItem(KEY", page)
        self.assertIn("window.localStorage.getItem(KEY", page)
        # 显式锚点优先，且位置只存本地、不上报服务器
        self.assertIn("location.hash", page)
        self.assertNotIn("/progress", page)
        progress_scripts = [
            s for s in re.findall(r"<script>(.*?)</script>", page, re.S)
            if "nb:summary-progress:v1:" in s
        ]
        self.assertEqual(len(progress_scripts), 1)
        progress_script = progress_scripts[0]
        self.assertNotIn("fetch(", progress_script)
        self.assertNotIn("sendBeacon", progress_script)

    def test_history_progress_display_and_clear_stay_local(self):
        self.client.get(f"/summaries/{self.first}")
        page = self.client.get("/summaries/history").text
        script = re.findall(r"<script>(.*?)</script>", page, re.S)[-1]
        self.assertIn("localStorage.getItem(PREFIX + id)", script)
        self.assertIn("localStorage.removeItem(key)", script)
        self.assertIn("清空全部浏览历史？", script)
        self.assertNotIn("fetch(", script)
        self.assertNotIn("sendBeacon", script)

    def test_home_entry_and_detail_back_to_history(self):
        home = self.client.get("/summaries").text
        self.assertIn('href="/summaries/history"', home)
        detail = self.client.get(
            f"/summaries/{self.first}?back=/summaries/history").text
        self.assertIn('<a class="btn" href="/summaries/history">返回</a>', detail)
        # 上/下一篇保留 back，翻页后「返回」仍回到历史列表
        self.assertIn(f'href="/summaries/{self.second}?back=%2Fsummaries%2Fhistory"',
                      detail)
        # 不带 back 时仍回所属分类
        plain = self.client.get(f"/summaries/{self.second}").text
        self.assertIn(
            f'<a class="btn" href="/summaries/categories/{self.category_id}">返回</a>',
            plain)

    def test_clear_history_keeps_summaries(self):
        self.client.get(f"/summaries/{self.first}")
        res = self.client.post("/summaries/history/clear", follow_redirects=False)
        self.assertEqual(res.status_code, 303)
        self.assertEqual(res.headers["location"], "/summaries/history")
        page = self.client.get("/summaries/history").text
        self.assertIn("还没有浏览记录", page)
        self.assertNotIn("HTTPS 笔记", page)
        self.assertEqual(self.client.get(f"/summaries/{self.first}").status_code, 200)

    def test_chunks_api_returns_units_rule_and_detail_entry(self):
        content = ("# HTTPS\n\n## 加密\n\n### 题目一\n\n正文一\n\n"
                   "### 题目二\n\n正文二\n\n### 题目三\n\n正文三\n")
        with db.db() as conn:
            self.assertTrue(update_summary(
                conn, self.first, self.category_id, "HTTPS 笔记", content))
        res = self.client.get(f"/summaries/{self.first}/chunks")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["summary_id"], self.first)
        self.assertEqual(data["rule"]["mode"], "heading")
        self.assertEqual(data["rule"]["level"], 3)
        self.assertEqual(data["total"], 3)
        self.assertEqual([u["title"] for u in data["units"]],
                         ["题目一", "题目二", "题目三"])
        self.assertEqual(data["units"][0]["section"], "加密")
        self.assertEqual(data["units"][0]["content"], "正文一")
        self.assertEqual(data["units"][0]["chars"], 3)

        page = self.client.get(f"/summaries/{self.first}").text
        self.assertIn('id="chunks-jump"', page)
        self.assertIn("查看分块", page)
        self.assertIn('id="chunk-modal"', page)
        self.assertIn(f'data-chunk-summary-id="{self.first}"', page)
        self.assertIn("'/summaries/' + encodeURIComponent(id) + '/chunks'", page)

        missing = self.client.get("/summaries/999999/chunks")
        self.assertEqual(missing.status_code, 404)
        self.assertFalse(missing.json()["ok"])

    def test_chunks_management_page_lists_all_docs_strategy_and_recall(self):
        content = ("# HTTPS\n\n## 加密\n\n### 题目一\n\n正文一\n\n"
                   "### 题目二\n\n正文二\n")
        with db.db() as conn:
            self.assertTrue(update_summary(
                conn, self.first, self.category_id, "HTTPS 笔记", content))

        home = self.client.get("/summaries").text
        self.assertIn('href="/summaries/chunks"', home)
        self.assertIn("分块管理", home)

        res = self.client.get("/summaries/chunks")
        self.assertEqual(res.status_code, 200)
        page = res.text
        self.assertIn("分块管理", page)
        self.assertIn("不调用 LLM", page)
        self.assertIn("HTTPS 笔记", page)
        self.assertIn("TCP 笔记", page)
        self.assertIn("计算机网络", page)
        self.assertIn("按 ### 标题切分", page)
        self.assertIn("按空行段落合并（约 700 字/块）", page)
        self.assertIn(f'data-chunk-summary-id="{self.first}"', page)
        self.assertIn(f'data-chunk-summary-id="{self.second}"', page)
        self.assertIn('id="chunk-modal"', page)
        for label in ("向量召回", "BM25 关键词", "混合召回", "默认检索策略"):
            self.assertIn(label, page)
        self.assertIn("未入块", page)

        filtered = self.client.get("/summaries/chunks?q=TCP").text
        self.assertIn("TCP 笔记", filtered)
        self.assertNotIn("HTTPS 笔记", filtered)

        empty = self.client.get("/summaries/chunks?q=不存在的分类").text
        self.assertIn("没有找到与", empty)

    def test_chunks_management_pagination_filters_and_chunk_stats(self):
        with db.db() as conn:
            other_category = conn.execute(
                "INSERT INTO modules (name, sort_order, created_at) "
                "VALUES ('MySQL 未分块分类', 1, ?)",
                (db.now(),),
            ).lastrowid
            for i in range(9):
                create_summary(conn, self.category_id, f"分页文档 {i:02d}",
                               f"### 题目 {i}\n\n正文 {i}")
            # 直接建一篇只有空白正文的文档：parse_units 返回空，属于未分块
            now = db.now()
            conn.execute(
                "INSERT INTO knowledge_summaries "
                "(module_id, title, content, source, created_at, updated_at) "
                "VALUES (?, ?, ?, 'web', ?, ?)",
                (other_category, "未分块文档", "   ", now, now),
            )

        page1 = self.client.get("/summaries/chunks").text
        rows1 = re.findall(r'<tr data-summary-id="(\d+)"', page1)
        self.assertEqual(len(rows1), 10)
        self.assertIn("每页 10 条", page1)
        self.assertIn("第 1–10 条", page1)
        self.assertIn("第 1 / 2 页", page1)
        self.assertIn('href="/summaries/chunks?page=2"', page1)
        self.assertRegex(page1, r'(?s)data-stat="total-docs">.*?<b>12</b>')
        self.assertRegex(page1, r'(?s)data-stat="chunked-docs">.*?<b>11</b>')
        self.assertRegex(page1, r'(?s)data-stat="unchunked-docs">.*?<b>1</b>')

        page2 = self.client.get("/summaries/chunks?page=2").text
        rows2 = re.findall(r'<tr data-summary-id="(\d+)"', page2)
        self.assertEqual(len(rows2), 2)
        self.assertIn("第 11–12 条", page2)
        self.assertIn("第 2 / 2 页", page2)
        self.assertTrue(set(rows1).isdisjoint(rows2))
        # 超出页码时回落到最后一页
        clamped = self.client.get("/summaries/chunks?page=999").text
        self.assertEqual(len(re.findall(r'<tr data-summary-id="(\d+)"', clamped)), 2)
        self.assertIn("第 2 / 2 页", clamped)

        # 分类筛选：只出现该分类的未分块文档，且顶部仍统计全库文档与分块状态
        category_page = self.client.get(
            f"/summaries/chunks?category={other_category}").text
        self.assertEqual(len(re.findall(r'<tr data-summary-id="(\d+)"', category_page)), 1)
        self.assertIn("未分块文档", category_page)
        self.assertIn('data-chunk-state="unchunked"', category_page)
        self.assertIn("不参与召回", category_page)
        self.assertNotIn("HTTPS 笔记", category_page)
        self.assertRegex(category_page, r'(?s)data-stat="total-docs">.*?<b>12</b>')
        self.assertRegex(category_page, r'(?s)data-stat="chunked-docs">.*?<b>11</b>')
        self.assertRegex(category_page, r'(?s)data-stat="unchunked-docs">.*?<b>1</b>')

        # 分块状态筛选
        unchunked_page = self.client.get("/summaries/chunks?status=unchunked").text
        self.assertEqual(len(re.findall(r'<tr data-summary-id="(\d+)"', unchunked_page)), 1)
        self.assertIn("未分块文档", unchunked_page)

        chunked_page = self.client.get(
            f"/summaries/chunks?category={self.category_id}&status=chunked").text
        self.assertEqual(len(re.findall(r'<tr data-summary-id="(\d+)"', chunked_page)), 10)
        self.assertNotIn('data-chunk-state="unchunked"', chunked_page)
        self.assertIn(
            f'href="/summaries/chunks?category={self.category_id}&amp;status=chunked&amp;page=2"',
            chunked_page)
        chunked_page2 = self.client.get(
            f"/summaries/chunks?category={self.category_id}&status=chunked&page=2").text
        self.assertEqual(len(re.findall(r'<tr data-summary-id="(\d+)"', chunked_page2)), 1)

    def test_deleted_summary_drops_out_of_history(self):
        self.client.get(f"/summaries/{self.first}")
        with db.db() as conn:
            delete_summary(conn, self.first)
        page = self.client.get("/summaries/history").text
        self.assertNotIn("HTTPS 笔记", page)
        self.assertIn("共 0 条", page)


if __name__ == "__main__":
    unittest.main()