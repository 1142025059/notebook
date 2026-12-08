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


def _frag(slot, label):
    """按名称取片段——比按索引取稳，示例库加内容时不会连带改测试。"""
    for f in slot["fragments"]:
        if f["label"] == label:
            return f
    raise AssertionError(f"槽位「{slot['label']}」里没有片段「{label}」")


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

    def test_seed_defaults_covers_four_modes(self):
        with db.db() as conn:
            result = pg.seed_defaults(conn)
            self.assertGreater(result["slots"], 0)
            self.assertGreater(result["fragments"], 0)

            i2i = {s["key"] for s in pg.list_slots(conn, "i2i")}
            t2i = {s["key"] for s in pg.list_slots(conn, "t2i")}
            i2v = {s["key"] for s in pg.list_slots(conn, "i2v")}
            wh = {s["key"] for s in pg.list_slots(conn, "wh40k")}

        # 图生图没有角色信息，文生图有；动态图只保留一段基础提示词。
        self.assertIn("reference", i2i)
        self.assertNotIn("character", i2i)
        self.assertIn("character", t2i)
        self.assertNotIn("reference", t2i)
        self.assertEqual(i2v, {"v_base"})
        # 战锤 40K 是独立模块：一套完整的槽位，且跟通用三组互不相交。
        self.assertIn("wh_edition", wh)
        self.assertIn("wh_faction", wh)
        self.assertIn("wh_negative", wh)
        self.assertFalse(wh & i2i)
        self.assertFalse(wh & i2v)

    def test_build_prompt_keeps_slot_order_and_mode_filter(self):
        with db.db() as conn:
            pg.seed_defaults(conn)
            by_key = {s["key"]: s for s in pg.list_slots(conn, "i2v")}
            picks = [
                by_key["v_base"]["fragments"][0]["id"],
                # 故意混入一个静态图片段，拼装时必须被忽略
                pg.list_slots(conn, "i2i")[0]["fragments"][0]["id"],
            ]
            text, missing = pg.build_prompt(conn, picks, "i2v")

        self.assertEqual(missing, [])
        self.assertTrue(text.startswith("基于参考图制作一段循环 GIF 动图"))
        self.assertIn("【动作描述 · 把这一行替换成你想让画面怎么动】", text)
        self.assertIn("最终交付物必须是 .gif 文件", text)
        self.assertNotIn("以参考图为底图，保持角色的脸", text)

    def test_build_prompt_reports_missing_required(self):
        with db.db() as conn:
            pg.seed_defaults(conn)
            text, missing = pg.build_prompt(conn, [], "i2v")
        self.assertEqual(text, "")
        self.assertIn("GIF 基础提示词", missing)

    def test_scope_roundtrip(self):
        self.assertEqual(pg.parse_scope("video"), ("video", "both", ""))
        self.assertEqual(pg.parse_scope("image:i2i"), ("image", "i2i", ""))
        self.assertEqual(pg.parse_scope(""), ("image", "both", ""))
        self.assertEqual(pg.parse_scope("image:t2i"), ("image", "t2i", ""))
        self.assertEqual(pg.parse_scope("wh40k"), ("image", "both", "wh40k"))
        with self.assertRaises(pg.PromptGenError):
            pg.parse_scope("video:i2i")
        with self.assertRaises(pg.PromptGenError):
            pg.parse_scope("image:xxx")
        with self.assertRaises(pg.PromptGenError):
            pg.parse_scope("wh30k")

        self.assertEqual(pg.slot_scope({"medium": "video", "mode": "both"}), "video")
        self.assertEqual(pg.slot_scope({"medium": "image", "mode": "i2i"}), "image:i2i")
        self.assertEqual(pg.slot_scope({"medium": "image", "mode": "both"}), "image:both")
        # 模块优先：战锤槽位不管 mode 是什么，下拉里都回到「战锤 40K」。
        self.assertEqual(
            pg.slot_scope({"medium": "image", "mode": "both", "module": "wh40k"}),
            "wh40k")

    def test_create_and_update_slot_with_medium(self):
        with db.db() as conn:
            sid = pg.create_slot(conn, "v_test", "测试动态槽位", medium="video")
            row = pg.get_slot(conn, sid)
            self.assertEqual(row["medium"], "video")
            self.assertEqual(row["mode"], "both")
            self.assertEqual(row["module"], "")

            pg.update_slot(conn, sid, "改名", medium="image", mode="t2i")
            row = pg.get_slot(conn, sid)
            self.assertEqual(row["medium"], "image")
            self.assertEqual(row["mode"], "t2i")

            pg.update_slot(conn, sid, "改名", medium="image", module="wh40k")
            row = pg.get_slot(conn, sid)
            self.assertEqual(row["module"], "wh40k")
            # 挂到模块上之后就不再出现在静态图两个页签里
            self.assertNotIn("v_test", {s["key"] for s in pg.list_slots(conn, "i2i")})
            self.assertIn("v_test", {s["key"] for s in pg.list_slots(conn, "wh40k")})

    def test_build_prompt_keeps_module_separate(self):
        """战锤模块只拼自己的槽位，混进来的通用片段必须被丢掉。"""
        with db.db() as conn:
            pg.seed_defaults(conn)
            wh = {s["key"]: s for s in pg.list_slots(conn, "wh40k")}
            edition = _frag(wh["wh_edition"], "电影级实拍质感（推荐）")["id"]
            faction = wh["wh_faction"]["fragments"][0]["id"]   # 极限战士
            generic = pg.list_slots(conn, "t2i")[0]["fragments"][0]["id"]
            text, missing = pg.build_prompt(conn, [generic, faction, edition], "wh40k")

        self.assertEqual(missing, [])
        # 顺序按槽位走：画风在阵营之前
        self.assertTrue(text.index("电影剧照") < text.index("极限战士"))
        self.assertNotIn("角色：", text)

    def test_wh40k_style_prefers_modern_quality(self):
        """画风槽位现代高清优先：电影级/CG 排前，复古做旧标「复古」垫底；
        禁止项不能禁写实（那会把电影感一起禁掉），但要有专门防老图的条款。"""
        with db.db() as conn:
            pg.seed_defaults(conn)
            wh = {s["key"]: s for s in pg.list_slots(conn, "wh40k")}

        editions = wh["wh_edition"]["fragments"]
        self.assertTrue(editions[0]["label"].startswith("电影级"))
        retro = [f for f in editions if f["label"].startswith("复古")]
        self.assertGreaterEqual(len(retro), 4)
        # 复古选项必须全部排在现代选项后面
        modern = [f for f in editions if not f["label"].startswith("复古")]
        self.assertEqual(editions[:len(modern)], modern)
        for f in modern:
            self.assertNotIn("泛黄", f["text"], f["label"])

        style_ban = _frag(wh["wh_negative"], "风格禁止")
        self.assertNotIn("写实照片", style_ban["text"])
        old_ban = _frag(wh["wh_negative"], "旧画质禁止")
        self.assertIn("泛黄", old_ban["text"])
        self.assertIn("印刷网点", old_ban["text"])

    def test_fragment_tag_roundtrip(self):
        with db.db() as conn:
            sid = pg.create_slot(conn, "t_tag", "测试联动槽位", module="wh40k")
            fid = pg.create_fragment(conn, sid, "小子", "兵种：兽人小子。", tag="orks")
            row = pg.get_fragment(conn, fid)
            self.assertEqual(row["tag"], "orks")
            self.assertEqual(pg.list_slots(conn, "wh40k")[0]["fragments"][0]["tag"], "orks")

            # 不传 tag 时保留原值（管理页表单没有这个字段）
            pg.update_fragment(conn, fid, "小子", "兵种：兽人小子。")
            self.assertEqual(pg.get_fragment(conn, fid)["tag"], "orks")

            # 显式传空串才清掉
            pg.update_fragment(conn, fid, "小子", "兵种：兽人小子。", tag="")
            self.assertEqual(pg.get_fragment(conn, fid)["tag"], "")

    def test_warhammer_units_are_linked_to_factions(self):
        """兵种必须挂在真实存在的阵营下（tag 形如 '阵营/兵种'），否则界面上永远不会出现。"""
        with db.db() as conn:
            pg.seed_defaults(conn)
            wh = {s["key"]: s for s in pg.list_slots(conn, "wh40k")}

        faction_tags = {f["tag"] for f in wh["wh_faction"]["fragments"]}
        self.assertEqual(len(faction_tags), len(wh["wh_faction"]["fragments"]))
        self.assertNotIn("", faction_tags)

        unit_parents = set()
        for f in wh["wh_unit"]["fragments"]:
            self.assertIn("/", f["tag"], f"兵种「{f['label']}」没有挂在阵营下")
            parent = f["tag"].split("/", 1)[0]
            unit_parents.add(parent)
        # 每个阵营至少要有一个兵种，多出来的兵种也不能挂到不存在的阵营上
        self.assertEqual(unit_parents, faction_tags)
        for tag in faction_tags:
            self.assertGreaterEqual(
                sum(1 for f in wh["wh_unit"]["fragments"] if f["tag"].startswith(tag + "/")),
                1, tag)

    def test_gear_is_bound_to_the_units_that_carry_it(self):
        """武器要按兵种适配：每条路径的上级只能是这个阵营本身，或者它下面真实存在的兵种。"""
        with db.db() as conn:
            pg.seed_defaults(conn)
            wh = {s["key"]: s for s in pg.list_slots(conn, "wh40k")}

        unit_tags = {f["tag"] for f in wh["wh_unit"]["fragments"]}
        faction_tags = {f["tag"] for f in wh["wh_faction"]["fragments"]}
        for f in wh["wh_gear"]["fragments"]:
            paths = [p for p in f["tag"].split("|") if p]
            self.assertTrue(paths, f"武器「{f['label']}」没有联动归属")
            for path in paths:
                parts = path.split("/")
                # 一层是阵营级装备（人人有份），三层是某个兵种的专属装备
                self.assertIn(len(parts), (1, 3), f"武器「{f['label']}」的 tag 层级不对：{path}")
                if len(parts) == 1:
                    self.assertIn(path, faction_tags)
                else:
                    self.assertIn("/".join(parts[:2]), unit_tags)

        # 反过来：每个兵种至少有一件专属武器，否则「武器按兵种适配」就是空话
        covered = set()
        for f in wh["wh_gear"]["fragments"]:
            for path in f["tag"].split("|"):
                if path.count("/") == 2:
                    covered.add(path.rsplit("/", 1)[0])
        self.assertEqual(covered, unit_tags)

    def test_build_prompt_drops_gear_of_another_unit(self):
        """选了兽人小子，就不该出现只有老大才拿的动力爪。"""
        with db.db() as conn:
            pg.seed_defaults(conn)
            wh = {s["key"]: s for s in pg.list_slots(conn, "wh40k")}
            faction = _frag(wh["wh_faction"], "异形 · 兽人")
            boyz = _frag(wh["wh_unit"], "小子")
            claw = _frag(wh["wh_gear"], "动力爪")          # 挂在 orks/nob 下
            choppa = _frag(wh["wh_gear"], "砍刀")          # 小子和老大都能拿
            picks = [faction["id"], boyz["id"], claw["id"], choppa["id"]]
            text, _ = pg.build_prompt(conn, picks, "wh40k")

        self.assertIn("兽人砍刀", text)
        self.assertNotIn("动力爪", text)

    def test_build_prompt_drops_gear_of_another_faction(self):
        """阵营也要隔开：极限战士的提示词里不能混进兽人的武器。"""
        with db.db() as conn:
            pg.seed_defaults(conn)
            wh = {s["key"]: s for s in pg.list_slots(conn, "wh40k")}
            faction = _frag(wh["wh_faction"], "星际战士 · 极限战士")
            unit = _frag(wh["wh_unit"], "星际战士小队")
            ork_gear = _frag(wh["wh_gear"], "砍刀")
            marine_gear = _frag(wh["wh_gear"], "爆弹枪")
            text, _ = pg.build_prompt(
                conn, [faction["id"], unit["id"], ork_gear["id"], marine_gear["id"]], "wh40k")

        self.assertIn("爆弹枪", text)
        self.assertNotIn("兽人砍刀", text)

    def test_every_faction_has_enough_units_and_gear(self):
        """阵营要全、兵种要全：每个阵营至少 4 个兵种、4 件装备，否则这个阵营等于没做完。"""
        with db.db() as conn:
            pg.seed_defaults(conn)
            wh = {s["key"]: s for s in pg.list_slots(conn, "wh40k")}

        factions = wh["wh_faction"]["fragments"]
        self.assertGreaterEqual(len(factions), 35)
        for f in factions:
            units = [u for u in wh["wh_unit"]["fragments"] if u["tag"].startswith(f["tag"] + "/")]
            gear = [g for g in wh["wh_gear"]["fragments"]
                    if any(p.split("/")[0] == f["tag"] for p in g["tag"].split("|"))]
            self.assertGreaterEqual(len(units), 4, f["label"])
            self.assertGreaterEqual(len(gear), 4, f["label"])
        # 三大势力都要有，不能只做帝国
        labels = [f["label"] for f in factions]
        for prefix in ("星际战士", "混沌", "异形"):
            self.assertTrue(any(l.startswith(prefix) for l in labels), prefix)

    def test_faction_text_does_not_carry_weapons(self):
        """阵营片段只写视觉语言，武器归「武器与装备」槽位，不能重复。"""
        with db.db() as conn:
            pg.seed_defaults(conn)
            wh = {s["key"]: s for s in pg.list_slots(conn, "wh40k")}
        for f in wh["wh_faction"]["fragments"]:
            for word in ("武器是", "手里是", "手里握着", "手里握着"):
                self.assertNotIn(word, f["text"], f["label"])

    def test_unit_label_differs_from_its_faction(self):
        """兵种不能和所属阵营同名，否则页面上看起来像重复了一项。

        战斗修女会是组织，战斗修女是它的基层兵种——层级是对的，但名字必须拉开，
        所以阵营写全称「战斗修女会」。
        """
        with db.db() as conn:
            pg.seed_defaults(conn)
            wh = {s["key"]: s for s in pg.list_slots(conn, "wh40k")}
        faction_of = {f["tag"]: f["label"] for f in wh["wh_faction"]["fragments"]}
        self.assertEqual(faction_of["sororitas"], "战斗修女会")
        for f in wh["wh_unit"]["fragments"]:
            parent = f["tag"].split("/", 1)[0]
            self.assertNotEqual(f["label"], faction_of[parent],
                                f"兵种「{f['label']}」和它的阵营同名")

    def test_sync_wh40k_defaults_fills_old_library(self):
        """老库升级：只有通用槽位时，启动同步要把整套战锤模块灌进来。"""
        with db.db() as conn:
            pg.seed_defaults(conn)
            conn.execute("DELETE FROM prompt_fragments WHERE slot_id IN "
                         "(SELECT id FROM prompt_slots WHERE module = 'wh40k')")
            conn.execute("DELETE FROM prompt_slots WHERE module = 'wh40k'")
            conn.execute("DELETE FROM app_settings WHERE key = ?",
                         (pg.WH40K_VERSION_KEY,))
            self.assertEqual(pg.list_slots(conn, "wh40k"), [])

            added = pg.sync_wh40k_defaults(conn)
            self.assertEqual(added, len(pg.WH40K_SLOTS))
            keys = [s["key"] for s in pg.list_slots(conn, "wh40k")]
            self.assertEqual(keys[0], "wh_ref")
            self.assertIn("wh_edition", keys)

            # 第二次调用不应该重复替换
            self.assertEqual(pg.sync_wh40k_defaults(conn), 0)
            self.assertEqual(len(pg.list_slots(conn, "wh40k")), len(pg.WH40K_SLOTS))

    def test_sync_video_defaults_upgrades_once(self):
        with db.db() as conn:
            # 先造一个只有静态图槽位的老库状态
            pg.seed_defaults(conn)
            conn.execute("DELETE FROM prompt_fragments")
            conn.execute("DELETE FROM prompt_slots WHERE medium = 'video'")
            conn.execute("DELETE FROM app_settings WHERE key = ?",
                         (pg.VIDEO_VERSION_KEY,))

            added = pg.sync_video_defaults(conn)
            self.assertEqual(added, 1)
            self.assertEqual(len(pg.list_slots(conn, "i2v")), 1)

            # 第二次调用不应该重复替换
            self.assertEqual(pg.sync_video_defaults(conn), 0)
            self.assertEqual(len(pg.list_slots(conn, "i2v")), 1)

    def test_sync_extra_fragments_adds_new_style(self):
        """老库升级：风格槽位已经存在时，新增的示例风格要补进去。"""
        with db.db() as conn:
            pg.seed_defaults(conn)
            style = {s["key"]: s for s in pg.list_slots(conn)}["style"]
            conn.execute("DELETE FROM prompt_fragments WHERE id = ?",
                         (_frag(style, "暗调街拍大片")["id"],))
            conn.execute("DELETE FROM app_settings WHERE key = ?",
                         (pg.EXTRA_VERSION_KEY,))

            self.assertEqual(pg.sync_extra_fragments(conn), 1)
            style = {s["key"]: s for s in pg.list_slots(conn)}["style"]
            self.assertIn("暗调街拍大片", [f["label"] for f in style["fragments"]])

            # 补过一次就不再重复追加
            self.assertEqual(pg.sync_extra_fragments(conn), 0)
            style = {s["key"]: s for s in pg.list_slots(conn)}["style"]
            labels = [f["label"] for f in style["fragments"]]
            self.assertEqual(labels.count("暗调街拍大片"), 1)

    def test_sync_extra_fragments_keeps_user_edits(self):
        """只补缺失的片段，用户在同槽位改过的内容不能被冲掉。"""
        with db.db() as conn:
            pg.seed_defaults(conn)
            conn.execute(
                "UPDATE prompt_fragments SET text = '我改过的水彩' "
                "WHERE slot_id = (SELECT id FROM prompt_slots WHERE key = 'style') "
                "AND label = '水彩'"
            )
            conn.execute("DELETE FROM app_settings WHERE key = ?",
                         (pg.EXTRA_VERSION_KEY,))

            pg.sync_extra_fragments(conn)
            style = {s["key"]: s for s in pg.list_slots(conn)}["style"]
            self.assertEqual(_frag(style, "水彩")["text"], "我改过的水彩")

    def test_sync_video_defaults_replaces_old_content(self):
        with db.db() as conn:
            pg.seed_defaults(conn)
            # 模拟旧版本库：内容被改过，版本号落后
            conn.execute(
                "UPDATE prompt_fragments SET text = '旧版内容' "
                "WHERE slot_id = (SELECT id FROM prompt_slots WHERE key = 'v_base')"
            )
            conn.execute(
                "INSERT OR REPLACE INTO app_settings (key, value) VALUES (?, '1')",
                (pg.VIDEO_VERSION_KEY,),
            )

            self.assertEqual(pg.sync_video_defaults(conn), 1)
            slots = {s["key"]: s for s in pg.list_slots(conn, "i2v")}
            texts = [f["text"] for f in slots["v_base"]["fragments"]]
            self.assertNotIn("旧版内容", texts)
            self.assertIn("基于参考图制作一段循环 GIF 动图", texts[0])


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

    def test_page_has_four_modes_and_video_slots(self):
        resp = self.client.get("/promptgen")
        self.assertEqual(resp.status_code, 200)
        html = resp.text
        self.assertIn("动态图", html)
        self.assertIn('data-pg-mode="i2v"', html)
        self.assertIn("GIF 基础提示词", html)
        self.assertIn("动作描述", html)
        # 动态图槽位不能出现在静态图的方式里
        self.assertIn('data-pg-mode="i2i"', html)

        # 页签和槽位都带 medium：静态图里的 both 槽位（构图、场景…）不能被
        # 动态图页签算进去，这是之前的漏槽 bug。
        self.assertRegex(html, r'data-pg-mode="i2v"\s+data-pg-medium="video"')
        pairs = re.findall(
            r'data-pg-medium="(image|video)"\s+data-pg-module="([^"]*)"[^>]*?'
            r'data-pg-label="([^"]*)"',
            html,
        )
        scope_of = {label: (medium, module) for medium, module, label in pairs}
        self.assertEqual(scope_of["构图与机位"], ("image", ""))
        self.assertEqual(scope_of["场景"], ("image", ""))
        self.assertEqual(scope_of["GIF 基础提示词"], ("video", ""))
        self.assertEqual(scope_of["画风与质感"], ("image", "wh40k"))
        self.assertEqual(scope_of["阵营"], ("image", "wh40k"))

    def test_page_has_warhammer_tab(self):
        resp = self.client.get("/promptgen")
        html = resp.text
        self.assertIn('data-pg-mode="wh40k"', html)
        self.assertIn('data-pg-module="wh40k"', html)
        self.assertIn("战锤 40K", html)
        # 模块页签要带上自己的模块标识，否则前端过滤不到槽位
        self.assertRegex(
            html, r'data-pg-mode="wh40k"\s+data-pg-medium="image"\s+'
                  r'data-pg-module="wh40k"')
        # 战锤的版本槽位内容要真的渲染出来
        self.assertIn("Rogue Trader", html)
        self.assertIn("Blanchitsu", html)

    def test_build_endpoint_uses_video_slots(self):
        with db.db() as conn:
            by_key = {s["key"]: s for s in pg.list_slots(conn, "i2v")}
            picks = [by_key["v_base"]["fragments"][0]["id"]]
        resp = self.client.post("/promptgen/build",
                                data={"picks": str(picks), "mode": "i2v"})
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertTrue(payload["text"].startswith("基于参考图制作一段循环 GIF 动图"))
        self.assertIn("【动作描述 · 把这一行替换成你想让画面怎么动】", payload["text"])
        self.assertIn("GIF89a", payload["text"])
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

    def test_create_slot_in_warhammer_scope(self):
        resp = self.client.post(
            "/promptgen/slots",
            data={"key": "wh_extra", "label": "补充装甲纹章", "hint": "",
                  "scope": "wh40k"},
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 303)
        with db.db() as conn:
            row = conn.execute(
                "SELECT * FROM prompt_slots WHERE key = 'wh_extra'"
            ).fetchone()
            keys = {s["key"] for s in pg.list_slots(conn, "wh40k")}
            static_keys = {s["key"] for s in pg.list_slots(conn, "i2i")}
        self.assertEqual(row["module"], "wh40k")
        self.assertEqual(row["medium"], "image")
        self.assertIn("wh_extra", keys)
        self.assertNotIn("wh_extra", static_keys)

    def test_build_endpoint_with_warhammer_mode(self):
        with db.db() as conn:
            wh = {s["key"]: s for s in pg.list_slots(conn, "wh40k")}
            picks = [_frag(wh["wh_edition"], "现代 · 官方数字厚涂（8–10 版）")["id"],
                     _frag(wh["wh_faction"], "异形 · 泰伦虫族")["id"]]
        resp = self.client.post("/promptgen/build",
                                data={"picks": str(picks), "mode": "wh40k"})
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertIn("官方数字绘画风格", payload["text"])
        self.assertIn("泰伦虫族", payload["text"])
        # 通用槽位的内容不能混进来
        self.assertNotIn("角色：一位奇幻世界的女王", payload["text"])

    def test_page_renders_linked_tags(self):
        """兵种片段要带 data-pg-tag，前端才知道按阵营过滤；阵营片段自己也要带。"""
        resp = self.client.get("/promptgen")
        html = resp.text
        self.assertIn('data-pg-tag="orks"', html)
        self.assertIn('data-pg-tag="ultramarines"', html)
        # 通用槽位的片段没有归属，tag 是空串
        self.assertIn('data-pg-tag=""', html)
        tags = set(re.findall(r'data-pg-tag="([^"]*)"', html))
        self.assertNotIn("orks", {""})
        self.assertIn("tyranids", tags)
        self.assertIn("", tags)
        # 阵营槽位要标成过滤源：它自己的选项不能被自己过滤掉，否则选完改不回来
        self.assertRegex(html, r'data-pg-tag-source="1"[^>]*data-pg-label="阵营"')
        # 武器的 tag 是三段「阵营/兵种/gear」，前端靠它把武器锁到兵种上
        self.assertRegex(html, r'data-pg-tag="[a-z-]+/[a-z-]+/gear"')

    def test_manage_page_shows_link_badge(self):
        resp = self.client.get("/promptgen/manage")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("联动 · orks", resp.text)

    def test_manage_page_shows_scope_select(self):
        resp = self.client.get("/promptgen/manage")
        self.assertEqual(resp.status_code, 200)
        self.assertIn('name="scope"', resp.text)
        self.assertIn("动态图 · 参考图生成 GIF", resp.text)


class PromptGenMigrationTest(unittest.TestCase):
    """老库升级：没有 medium / module 列时补列，老数据一律算静态图、通用模块。"""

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

    def test_adds_fragment_tag_column(self):
        """老库的 prompt_fragments 没有 tag 列：补列后老片段算无归属，行为不变。"""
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
                " medium TEXT NOT NULL DEFAULT 'image',"
                " module TEXT NOT NULL DEFAULT '',"
                " sort_order INTEGER NOT NULL DEFAULT 0,"
                " created_at TEXT NOT NULL);"
                "CREATE TABLE prompt_fragments ("
                " id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " slot_id INTEGER NOT NULL REFERENCES prompt_slots(id),"
                " label TEXT NOT NULL, text TEXT NOT NULL,"
                " sort_order INTEGER NOT NULL DEFAULT 0,"
                " created_at TEXT NOT NULL, updated_at TEXT NOT NULL);"
                "INSERT INTO prompt_slots (key, label, sort_order, created_at)"
                " VALUES ('framing', '构图与机位', 0, '2026-01-01');"
                "INSERT INTO prompt_fragments (slot_id, label, text, sort_order,"
                " created_at, updated_at) VALUES"
                " (1, '特写', '极近面部特写。', 0, '2026-01-01', '2026-01-01');"
            )
            conn.commit()
            conn.close()

            with patch.object(db, "DB_PATH", path):
                db.init_db()
                with db.db() as c:
                    frag = pg.list_slots(c)[0]["fragments"][0]
            self.assertEqual(frag["tag"], "")
            self.assertEqual(frag["text"], "极近面部特写。")


if __name__ == "__main__":
    unittest.main()
