import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

import app.db as db
import app.daily as daily
from app.db import ROOT


class DailyTestBase(unittest.TestCase):
    def setUp(self):
        (ROOT / "data").mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=str(ROOT / "data"))
        base = Path(self.tmp.name)
        self.db_patch = patch.object(db, "DB_PATH", base / "test.db")
        self.db_patch.start()
        db.init_db()

    def tearDown(self):
        self.db_patch.stop()
        self.tmp.cleanup()


class DailyServiceTest(DailyTestBase):
    def test_create_and_list_slots_sorted_with_duration(self):
        with db.db() as conn:
            daily.create_slot(conn, "2026-12-28", "14:00", "15:30", "下午写实验报告")
            daily.create_slot(conn, "2026-12-28", "09:00", "10:15", "上午看论文")
            daily.create_slot(conn, "2026-12-29", "08:00", "09:00", "别的日期")

            slots = daily.list_slots(conn, "2026-12-28")
            self.assertEqual([s["start_time"] for s in slots], ["09:00", "14:00"])
            self.assertEqual(slots[0]["content"], "上午看论文")
            self.assertEqual(slots[0]["duration_minutes"], 75)
            self.assertEqual(slots[0]["duration_text"], "1 小时 15 分钟")
            self.assertEqual(slots[1]["duration_minutes"], 90)
            self.assertEqual(slots[1]["duration_text"], "1 小时 30 分钟")

            stats = daily.day_stats(slots)
            self.assertEqual(stats["count"], 2)
            self.assertEqual(stats["total_minutes"], 165)
            self.assertEqual(stats["total_duration"], "2 小时 45 分钟")

            week = daily.week_view(conn, "2026-12-28")
            counts = {d["day"]: d["count"] for d in week}
            self.assertEqual(counts["2026-12-28"], 2)
            self.assertEqual(counts["2026-12-29"], 1)
            self.assertEqual(counts["2026-12-30"], 0)

    def test_content_allows_empty_and_normalizes_newlines(self):
        with db.db() as conn:
            first = daily.create_slot(conn, "2026-12-28", "09:00", "10:00", "   ")
            self.assertEqual(daily.get_slot(conn, first)["content"], "")
            second = daily.create_slot(conn, "2026-12-28", "10:00", "11:00",
                                       "第一行\r\n第二行\r第三行")
            self.assertEqual(daily.get_slot(conn, second)["content"],
                             "第一行\n第二行\n第三行")

    def test_validation_errors(self):
        with db.db() as conn:
            cases = [
                ("2026-13-01", "09:00", "10:00", "", "YYYY-MM-DD"),
                ("2026-02-30", "09:00", "10:00", "", "YYYY-MM-DD"),
                ("20261228", "09:00", "10:00", "", "YYYY-MM-DD"),
                ("2026-12-28", "9:00", "10:00", "", "开始时间"),
                ("2026-12-28", "09:00", "25:00", "", "结束时间"),
                ("2026-12-28", "10:00", "10:00", "", "结束时间必须晚于开始时间"),
                ("2026-12-28", "11:00", "10:00", "", "结束时间必须晚于开始时间"),
                ("2026-12-28", "09:00", "10:00", "x" * (daily.MAX_CONTENT + 1), "不能超过"),
            ]
            for day, start, end, content, needle in cases:
                with self.assertRaises(daily.DailyError) as ctx:
                    daily.create_slot(conn, day, start, end, content)
                self.assertIn(needle, str(ctx.exception))
            self.assertEqual(conn.execute("SELECT COUNT(*) AS c FROM daily_slots")
                             .fetchone()["c"], 0)

    def test_update_and_delete(self):
        with db.db() as conn:
            slot_id = daily.create_slot(conn, "2026-12-28", "09:00", "10:00", "旧内容")
            day = daily.update_slot(conn, slot_id, "09:30", "11:00", "新内容\n第二行")
            self.assertEqual(day, "2026-12-28")
            row = daily.get_slot(conn, slot_id)
            self.assertEqual((row["start_time"], row["end_time"]), ("09:30", "11:00"))
            self.assertEqual(row["content"], "新内容\n第二行")

            with self.assertRaises(daily.DailyError):
                daily.update_slot(conn, slot_id, "12:00", "11:00", "x")
            self.assertEqual(daily.get_slot(conn, slot_id)["content"], "新内容\n第二行")

            self.assertEqual(daily.delete_slot(conn, slot_id), "2026-12-28")
            self.assertIsNone(daily.get_slot(conn, slot_id))
            with self.assertRaises(daily.DailyError):
                daily.delete_slot(conn, slot_id)
            with self.assertRaises(daily.DailyError):
                daily.update_slot(conn, 999, "09:00", "10:00", "x")

    def test_week_view_crosses_month_and_marks_selected(self):
        with db.db() as conn:
            week = daily.week_view(conn, "2026-01-01")
            self.assertEqual([d["day"] for d in week], [
                "2025-12-29", "2025-12-30", "2025-12-31", "2026-01-01",
                "2026-01-02", "2026-01-03", "2026-01-04",
            ])
            self.assertEqual([d["weekday"] for d in week][0], "周一")
            self.assertEqual([d["weekday"] for d in week][-1], "周日")
            selected = [d for d in week if d["is_selected"]]
            self.assertEqual(len(selected), 1)
            self.assertEqual(selected[0]["day"], "2026-01-01")
            self.assertEqual(selected[0]["month_day"], "1/1")

    def test_day_title_relative_labels(self):
        today = date.today()
        info = daily.day_title(today.isoformat())
        self.assertTrue(info["is_today"])
        self.assertEqual(info["relative"], "今天")
        self.assertEqual(info["weekday"], daily.WEEKDAY_LABELS[today.weekday()])
        self.assertEqual(daily.day_title((today - timedelta(days=1)).isoformat())["relative"], "昨天")
        self.assertEqual(daily.day_title((today + timedelta(days=1)).isoformat())["relative"], "明天")
        far = date(2025, 3, 5)
        self.assertEqual(daily.day_title("2025-03-05")["relative"], "")
        self.assertEqual(daily.day_title("2025-03-05")["date_text"], "2025年3月5日")
        self.assertEqual(daily.day_title(far.isoformat())["weekday"],
                         daily.WEEKDAY_LABELS[far.weekday()])

    def test_suggest_add_form_follows_last_slot(self):
        self.assertEqual(daily.suggest_add_form([]),
                         {"start_time": "09:00", "end_time": "10:00", "content": ""})
        slots = [{"start_time": "09:00", "end_time": "10:00"},
                 {"start_time": "14:00", "end_time": "15:30"}]
        self.assertEqual(daily.suggest_add_form(slots)["start_time"], "15:30")
        self.assertEqual(daily.suggest_add_form(slots)["end_time"], "16:30")
        late = [{"start_time": "21:30", "end_time": "22:30"}]
        self.assertEqual(daily.suggest_add_form(late)["start_time"], "22:30")
        self.assertEqual(daily.suggest_add_form(late)["end_time"], "23:30")
        too_late = [{"start_time": "22:00", "end_time": "23:00"}]
        self.assertEqual(daily.suggest_add_form(too_late)["start_time"], "09:00")


class DailyRouteTest(DailyTestBase):
    def setUp(self):
        super().setUp()
        from fastapi.testclient import TestClient
        from app.main import app
        self.client = TestClient(app)
        self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        super().tearDown()

    def test_page_defaults_to_today_and_nav_has_daily(self):
        r = self.client.get("/daily")
        self.assertEqual(r.status_code, 200)
        self.assertIn("每日任务", r.text)
        info = daily.day_title(daily.today_str())
        self.assertIn(info["date_text"], r.text)
        self.assertIn('href="/daily"', r.text)
        self.assertIn("还没有时间段", r.text)
        # 题库入口在 /daily 下不应被标成当前项
        self.assertNotIn('class="nav-link active" href="/"', r.text)

    def test_invalid_date_falls_back_to_today(self):
        r = self.client.get("/daily?date=not-a-date")
        self.assertEqual(r.status_code, 200)
        self.assertIn(daily.day_title(daily.today_str())["date_text"], r.text)

    def test_create_update_delete_flow(self):
        r = self.client.get("/daily?date=2026-12-28")
        self.assertEqual(r.status_code, 200)
        self.assertIn("2026年12月28日", r.text)
        self.assertIn("周一", r.text)

        r = self.client.post("/daily/slots", data={
            "day": "2026-12-28", "start_time": "14:00", "end_time": "15:30",
            "content": "下午写实验报告",
        }, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertIn("date=2026-12-28", r.headers["location"])
        self.assertIn("note=", r.headers["location"])

        r = self.client.post("/daily/slots", data={
            "day": "2026-12-28", "start_time": "09:00", "end_time": "10:15",
            "content": "上午看论文 <b>重点</b>",
        }, follow_redirects=False)
        self.assertEqual(r.status_code, 303)

        r = self.client.get("/daily?" + urlencode({"date": "2026-12-28", "note": "时间段已添加"}))
        self.assertEqual(r.status_code, 200)
        self.assertIn("时间段已添加", r.text)
        self.assertIn("共 <b>2</b> 个时间段", r.text)
        self.assertIn("2 小时 45 分钟", r.text)
        self.assertIn("1 小时 15 分钟", r.text)
        # 按开始时间排序：09:00 排在 14:00 前面
        self.assertLess(r.text.index("上午看论文"), r.text.index("下午写实验报告"))
        # 内容按纯文本转义，不当 HTML 渲染
        self.assertIn("上午看论文 &lt;b&gt;重点&lt;/b&gt;", r.text)
        self.assertNotIn("上午看论文 <b>重点</b>", r.text)
        # 周日期条里带当天数量
        self.assertIn('class="daily-week-day active', r.text)

        with db.db() as conn:
            rows = daily.list_slots(conn, "2026-12-28")
        first_id = rows[0]["id"]
        second_id = rows[1]["id"]

        r = self.client.post(f"/daily/slots/{first_id}/update", data={
            "start_time": "08:30", "end_time": "10:00", "content": "改后的上午安排",
        }, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertIn("date=2026-12-28", r.headers["location"])
        r = self.client.get("/daily?date=2026-12-28")
        self.assertIn("改后的上午安排", r.text)
        self.assertIn("08:30", r.text)
        self.assertNotIn("上午看论文", r.text)

        r = self.client.post(f"/daily/slots/{second_id}/delete", follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertIn("date=2026-12-28", r.headers["location"])
        r = self.client.get("/daily?date=2026-12-28")
        self.assertNotIn("下午写实验报告", r.text)
        self.assertIn("1 个时间段", r.text)

    def test_create_validation_keeps_input_and_shows_error(self):
        r = self.client.post("/daily/slots", data={
            "day": "2026-12-28", "start_time": "11:00", "end_time": "10:00",
            "content": "别丢这段内容",
        }, follow_redirects=False)
        self.assertEqual(r.status_code, 200)
        self.assertIn("结束时间必须晚于开始时间", r.text)
        self.assertIn("别丢这段内容</textarea>", r.text)
        self.assertIn('value="11:00"', r.text)
        self.assertIn('value="10:00"', r.text)
        with db.db() as conn:
            self.assertEqual(len(daily.list_slots(conn, "2026-12-28")), 0)

    def test_empty_content_slot_is_allowed(self):
        r = self.client.post("/daily/slots", data={
            "day": "2026-12-28", "start_time": "09:00", "end_time": "10:00",
            "content": "",
        }, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        r = self.client.get("/daily?date=2026-12-28")
        self.assertIn("（还没有填写内容）", r.text)

    def test_update_validation_reopens_editor_and_keeps_input(self):
        with db.db() as conn:
            slot_id = daily.create_slot(conn, "2026-12-28", "09:00", "10:00", "原内容")
        r = self.client.post(f"/daily/slots/{slot_id}/update", data={
            "start_time": "10:00", "end_time": "09:00", "content": "改到一半的内容",
        }, follow_redirects=False)
        self.assertEqual(r.status_code, 200)
        self.assertIn("结束时间必须晚于开始时间", r.text)
        self.assertIn("改到一半的内容</textarea>", r.text)
        self.assertIn('aria-expanded="true"', r.text)
        with db.db() as conn:
            row = daily.get_slot(conn, slot_id)
            self.assertEqual(row["content"], "原内容")

    def test_missing_slot_reports_error(self):
        r = self.client.post("/daily/slots/999/update", data={
            "start_time": "09:00", "end_time": "10:00", "content": "x",
        }, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertIn("error=", r.headers["location"])
        r = self.client.post("/daily/slots/999/delete", follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertIn("error=", r.headers["location"])

    def test_invalid_day_in_create_falls_back_to_today(self):
        r = self.client.post("/daily/slots", data={
            "day": "bad-day", "start_time": "09:00", "end_time": "10:00", "content": "今天的事",
        }, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        with db.db() as conn:
            slots = daily.list_slots(conn, daily.today_str())
        self.assertEqual(len(slots), 1)
        self.assertEqual(slots[0]["content"], "今天的事")


if __name__ == "__main__":
    unittest.main()