import re
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app.db as db
from app import promptgen as pg
from app.main import app


class PromptGenTest(unittest.TestCase):
    """提示词生成器：槽位归属、拼装顺序、动态图一次性补入。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = patch.object(db, "DB_PATH", Path(self.tmp.name) / "test.db")
        self.patch.start()
        db.init_db()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_seed_defaults_covers_three_modes(self):
        with db.db() as conn:
            result = pg.seed_defaults(conn)
            self.assertGreater(result["slots"], 0)
            self.assertGreater(result["fragments"], 0)

            i2i = {s["key"] for s in pg.list_slots(conn, "i2i")}
            t2i = {s["key"] for s in pg.list_slots(conn, "t2i")}
            i2v = {s["key"] for s in pg.list_slots(conn, "i2v")}

        # 图生图没有角色信息，文生图有；动态图整套槽位和静态图不重叠。
        self.assertIn("reference", i2i)
        self.assertNotIn("character", i2i)
        self.assertIn("character", t2i)
        self.assertNotIn("reference", t2i)
        self.assertEqual(
            i2v,
            {"v_ref", "v_mode", "v_motion", "v_micro", "v_amplitude",
             "v_camera", "v_grade", "v_env", "v_physics", "v_negative", "v_output"},
        )
        self.assertFalse(i2v & i2i)
        self.assertFalse(i2v & t2i)

    def test_build_prompt_keeps_slot_order_and_mode_filter(self):
        with db.db() as conn:
            pg.seed_defaults(conn)
            slots = pg.list_slots(conn, "i2v")
            by_key = {s["key"]: s for s in slots}
            picks = [
                by_key["v_camera"]["fragments"][0]["id"],
                by_key["v_ref"]["fragments"][0]["id"],
                by_key["v_motion"]["fragments"][0]["id"],
                by_key["v_mode"]["fragments"][0]["id"],
                by_key["v_amplitude"]["fragments"][0]["id"],
                by_key["v_grade"]["fragments"][0]["id"],
                by_key["v_physics"]["fragments"][0]["id"],
                by_key["v_negative"]["fragments"][0]["id"],
                by_key["v_output"]["fragments"][0]["id"],
                # 故意混入一个静态图片段，拼装时必须被忽略
                pg.list_slots(conn, "i2i")[0]["fragments"][0]["id"],
            ]
            text, missing = pg.build_prompt(conn, picks, "i2v")

        self.assertEqual(missing, [])
        self.assertTrue(text.startswith("基于参考图制作一段循环 GIF 动图"))
        self.assertIn("固定机位", text)
        self.assertIn("最终交付物必须是 .gif 文件", text)
        self.assertNotIn("以参考图为底图，保持角色的脸", text)
        # 槽位顺序优先于勾选顺序：首帧锁定在镜头之前，镜头在输出规格之前。
        self.assertLess(text.index("第一帧"), text.index("固定机位"))
        self.assertLess(text.index("固定机位"), text.index("最终交付物必须是 .gif 文件"))

    def test_video_presets_match_labels(self):
        with db.db() as conn:
            pg.seed_defaults(conn)
            slots = {s["key"]: s for s in pg.list_slots(conn, "i2v")}

        def marked(key):
            return {f["label"]: f["preset"] for f in slots[key]["fragments"]
                    if f["preset"]}

        self.assertEqual(marked("v_motion")["【微动】呼吸 · 胸腔起伏"], "micro")
        self.assertEqual(marked("v_motion")["【动作】抬手 · 手抬到脸侧"], "action")
        self.assertEqual(marked("v_grade")["严格锁色（推荐）"], "both")
        self.assertEqual(marked("v_output")["无缝循环 GIF · 12fps · 3 秒（推荐）"], "both")
        self.assertEqual(
            sorted(l for l, p in marked("v_negative").items() if p == "both"),
            sorted(["形变禁止（核心）", "色彩漂移禁止（核心）",
                    "静止禁止（核心）", "格式禁止（核心）"]),
        )

    def test_build_prompt_reports_missing_required(self):
        with db.db() as conn:
            pg.seed_defaults(conn)
            text, missing = pg.build_prompt(conn, [], "i2v")
        self.assertEqual(text, "")
        self.assertIn("首帧锁定", missing)
        self.assertIn("主动作", missing)

    def test_scope_roundtrip(self):
        self.assertEqual(pg.parse_scope("video"), ("video", "both"))
        self.assertEqual(pg.parse_scope("image:i2i"), ("image", "i2i"))
        self.assertEqual(pg.parse_scope(""), ("image", "both"))
        self.assertEqual(pg.parse_scope("image:t2i"), ("image", "t2i"))
        with self.assertRaises(pg.PromptGenError):
            pg.parse_scope("video:i2i")
        with self.assertRaises(pg.PromptGenError):
            pg.parse_scope("image:xxx")

        self.assertEqual(pg.slot_scope({"medium": "video", "mode": "both"}), "video")
        self.assertEqual(pg.slot_scope({"medium": "image", "mode": "i2i"}), "image:i2i")
        self.assertEqual(pg.slot_scope({"medium": "image", "mode": "both"}), "image:both")

    def test_create_and_update_slot_with_medium(self):
        with db.db() as conn:
            sid = pg.create_slot(conn, "v_test", "测试动态槽位", medium="video")
            row = pg.get_slot(conn, sid)
            self.assertEqual(row["medium"], "video")
            self.assertEqual(row["mode"], "both")

            pg.update_slot(conn, sid, "改名", medium="image", mode="t2i")
            row = pg.get_slot(conn, sid)
            self.assertEqual(row["medium"], "image")
            self.assertEqual(row["mode"], "t2i")

    def test_sync_video_defaults_upgrades_once(self):
        with db.db() as conn:
            # 先造一个只有静态图槽位的老库状态
            pg.seed_defaults(conn)
            conn.execute("DELETE FROM prompt_fragments")
            conn.execute("DELETE FROM prompt_slots WHERE medium = 'video'")
            conn.execute("DELETE FROM app_settings WHERE key = ?",
                         (pg.VIDEO_VERSION_KEY,))

            added = pg.sync_video_defaults(conn)
            self.assertEqual(added, 11)
            self.assertEqual(len(pg.list_slots(conn, "i2v")), 11)

            # 第二次调用不应该重复替换
            self.assertEqual(pg.sync_video_defaults(conn), 0)
            self.assertEqual(len(pg.list_slots(conn, "i2v")), 11)

    def test_sync_video_defaults_replaces_old_content(self):
        with db.db() as conn:
            pg.seed_defaults(conn)
            # 模拟旧版本库：内容被改过，版本号落后
            conn.execute(
                "UPDATE prompt_fragments SET text = '旧版内容' "
                "WHERE slot_id = (SELECT id FROM prompt_slots WHERE key = 'v_amplitude')"
            )
            conn.execute(
                "INSERT OR REPLACE INTO app_settings (key, value) VALUES (?, '1')",
                (pg.VIDEO_VERSION_KEY,),
            )

            self.assertEqual(pg.sync_video_defaults(conn), 11)
            slots = {s["key"]: s for s in pg.list_slots(conn, "i2v")}
            texts = [f["text"] for f in slots["v_amplitude"]["fragments"]]
            self.assertNotIn("旧版内容", texts)
            self.assertIn("动作清晰可见", texts[0])


class PromptGenRoutesTest(unittest.TestCase):
    """页面链路：三个页签、动态图槽位渲染、按场景创建/修改槽位。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = patch.object(db, "DB_PATH", Path(self.tmp.name) / "test.db")
        self.patch.start()
        db.init_db()
        with db.db() as conn:
            pg.seed_defaults(conn)
        self.client = TestClient(app)

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_page_has_three_modes_and_video_slots(self):
        resp = self.client.get("/promptgen")
        self.assertEqual(resp.status_code, 200)
        html = resp.text
        self.assertIn("动态图", html)
        self.assertIn('data-pg-mode="i2v"', html)
        self.assertIn("首帧锁定", html)
        self.assertIn("运动类型", html)
        self.assertIn("稳定性约束", html)
        self.assertIn("色彩与画风锁定", html)
        self.assertIn("输出规格（GIF）", html)
        self.assertIn('data-pg-preset="micro"', html)
        self.assertIn('data-pg-preset="action"', html)
        # 动态图槽位不能出现在静态图的方式里
        self.assertIn('data-pg-mode="i2i"', html)

        # 页签和槽位都带 medium：静态图里的 both 槽位（构图、场景…）不能被
        # 动态图页签算进去，这是之前的漏槽 bug。
        self.assertRegex(html, r'data-pg-mode="i2v"\s+data-pg-medium="video"')
        pairs = re.findall(
            r'data-pg-medium="(image|video)"\s+data-pg-mode="[^"]*"\s+data-pg-label="([^"]*)"',
            html,
        )
        medium_of = {label: medium for medium, label in pairs}
        self.assertEqual(medium_of["构图与机位"], "image")
        self.assertEqual(medium_of["场景"], "image")
        self.assertEqual(medium_of["首帧锁定"], "video")
        self.assertEqual(medium_of["主动作"], "video")

    def test_build_endpoint_uses_video_slots(self):
        with db.db() as conn:
            by_key = {s["key"]: s for s in pg.list_slots(conn, "i2v")}
            picks = [by_key["v_ref"]["fragments"][0]["id"],
                     by_key["v_motion"]["fragments"][0]["id"]]
        resp = self.client.post("/promptgen/build",
                                data={"picks": str(picks), "mode": "i2v"})
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertTrue(payload["text"].startswith("基于参考图制作一段循环 GIF 动图"))
        self.assertIn("肩膀和锁骨保持不动", payload["text"])
        self.assertNotIn("角色：", payload["text"])

    def test_create_and_update_slot_scope(self):
        resp = self.client.post(
            "/promptgen/slots",
            data={"key": "v_extra", "label": "补充运镜", "hint": "",
                  "scope": "video"},
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 303)
        with db.db() as conn:
            row = conn.execute(
                "SELECT * FROM prompt_slots WHERE key = 'v_extra'"
            ).fetchone()
        self.assertEqual(row["medium"], "video")
        self.assertEqual(row["mode"], "both")

        resp = self.client.post(
            f"/promptgen/slots/{row['id']}/update",
            data={"label": "补充运镜", "hint": "", "scope": "image:i2i"},
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 303)
        with db.db() as conn:
            row = conn.execute(
                "SELECT * FROM prompt_slots WHERE key = 'v_extra'"
            ).fetchone()
        self.assertEqual(row["medium"], "image")
        self.assertEqual(row["mode"], "i2i")

    def test_manage_page_shows_scope_select(self):
        resp = self.client.get("/promptgen/manage")
        self.assertEqual(resp.status_code, 200)
        self.assertIn('name="scope"', resp.text)
        self.assertIn("动态图 · 参考图生成 GIF", resp.text)


class PromptGenMigrationTest(unittest.TestCase):
    """老库升级：没有 medium 列时补列，老数据一律算静态图。"""

    def test_adds_medium_column(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.db"
            conn = sqlite3.connect(path)
            conn.executescript(
                "CREATE TABLE prompt_slots ("
                " id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " key TEXT NOT NULL UNIQUE, label TEXT NOT NULL,"
                " hint TEXT NOT NULL DEFAULT '', multi INTEGER NOT NULL DEFAULT 1,"
                " required INTEGER NOT NULL DEFAULT 0,"
                " mode TEXT NOT NULL DEFAULT 'both',"
                " sort_order INTEGER NOT NULL DEFAULT 0,"
                " created_at TEXT NOT NULL);"
                "INSERT INTO prompt_slots (key, label, mode, sort_order, created_at)"
                " VALUES ('framing', '构图与机位', 'both', 0, '2026-01-01');"
            )
            conn.commit()
            conn.close()

            with patch.object(db, "DB_PATH", path):
                db.init_db()
                with db.db() as c:
                    row = c.execute(
                        "SELECT medium FROM prompt_slots WHERE key = 'framing'"
                    ).fetchone()
            self.assertEqual(row["medium"], "image")


if __name__ == "__main__":
    unittest.main()
