"""提示词生成器：把一条提示词拆成「槽位 + 片段」，用户在页面上勾选后拼成完整提示词。

槽位（slot）是提示词的一个组成部分，比如「构图机位」「动作姿态」「场景」。
片段（fragment）是某个槽位下的一个具体可选项，比如「极近面部特写」「趴卧回望」。
拼装顺序固定按 slot.sort_order 走，所以槽位的顺序就是提示词的语序。

生成方式分三种：
  * i2i 图生图：手里已经有参考图，提示词只写「要改什么」，身份靠参考图锁定，
    所以不需要写角色信息。
  * t2i 文生图：没有参考图，提示词必须自己把角色长什么样说清楚，
    所以比图生图多一个「角色信息」槽位。
  * i2v 动态图（参考图 → 循环 GIF）：拿一张静态图当第一帧，做成会动的 GIF。
    提示词的重点不是「画什么」，而是「哪里动、哪里必须不动、动多大、颜色别漂、
    导出成 GIF 而不是 mp4」——不写清楚，模型要么给一张静止图，要么整段调色跑偏。

槽位用两个字段描述归属：
  * medium：'image' 静态图 / 'video' 动态图。动态图槽位只在「动态图」页签出现。
  * mode：静态图内部再分 'both' 两种都显示 / 'i2i' 仅图生图 / 't2i' 仅文生图。
    动态图槽位统一存 'both'，因为 medium 已经把它们隔开了。

本模块不依赖 FastAPI，只管数据和拼装逻辑。
"""
import json
import re

from .db import now

MAX_SLOT_LABEL = 40
MAX_SLOT_HINT = 200
MAX_SLOT_KEY = 40
MAX_FRAGMENT_LABEL = 60
MAX_FRAGMENT_TEXT = 4000
MAX_RECIPE_NAME = 60
MAX_RECIPE_NOTE = 500
MAX_RECIPE_PICKS = 200

MODES = ("both", "i2i", "t2i")
MODE_LABELS = {"both": "两种通用", "i2i": "仅图生图", "t2i": "仅文生图"}
# 媒介：静态图 / 动态图。动态图槽位统一存 mode='both'，靠 medium 与静态图分开。
MEDIA = ("image", "video")
# 页面上的三种生成方式。静态图两种沿用原来的 mode，动态图整体归到 i2v。
GEN_MODES = ("i2i", "t2i", "i2v")
GEN_MODE_LABELS = {"i2i": "图生图", "t2i": "文生图", "i2v": "动态图 GIF"}

# 管理页的「适用场景」下拉：一个字段同时表达 medium 和 mode，省得用户对着
# 两个互斥的下拉框猜。值格式见 parse_scope。
SCOPE_OPTIONS = (
    ("image:both", "静态图 · 两种通用"),
    ("image:i2i", "静态图 · 仅图生图"),
    ("image:t2i", "静态图 · 仅文生图"),
    ("video", "动态图 · 参考图生成 GIF"),
)

# 槽位 key 只允许小写字母、数字和下划线：它会出现在 URL 和前端 data 属性里，
# 限制字符集能省掉一堆转义问题。
_SLOT_KEY_RE = re.compile(r"^[a-z0-9_]{1,40}$")


class PromptGenError(ValueError):
    """提示词生成器的校验错误，消息可直接展示给用户。"""


def normalize_mode(mode: str) -> str:
    mode = (mode or "both").strip().lower()
    if mode not in MODES:
        raise PromptGenError("生成方式只能是 both / i2i / t2i")
    return mode


def normalize_medium(medium: str) -> str:
    medium = (medium or "image").strip().lower()
    if medium not in MEDIA:
        raise PromptGenError("媒介只能是 image / video")
    return medium


def parse_scope(scope: str) -> tuple:
    """把管理页的「适用场景」解析成 (medium, mode)。

    值只有四种：'image:both' / 'image:i2i' / 'image:t2i' / 'video'。
    动态图不需要再分图生图还是文生图——目前只做「拿一张图去动」这一种。
    """
    scope = (scope or "").strip().lower()
    if scope in ("", "image", "image:both", "both"):
        return "image", "both"
    if scope == "video":
        return "video", "both"
    if scope.startswith("image:"):
        mode = scope.split(":", 1)[1]
        if mode in MODES:
            return "image", mode
    raise PromptGenError("适用场景只能是静态图或动态图")


def slot_scope(slot) -> str:
    """槽位在管理页下拉里对应的值，和 parse_scope 互逆。"""
    try:
        medium = slot["medium"]
    except (IndexError, KeyError):
        medium = "image"
    if medium == "video":
        return "video"
    try:
        mode = slot["mode"] or "both"
    except (IndexError, KeyError):
        mode = "both"
    return f"image:{mode}"


def normalize_slot(key: str, label: str, hint: str = "",
                   multi: bool = True, required: bool = False,
                   sort_order: int | None = None, mode: str = "both",
                   medium: str = "image") -> tuple:
    key = (key or "").strip().lower()
    label = (label or "").strip()
    hint = (hint or "").strip()
    if not key:
        raise PromptGenError("槽位标识不能为空")
    if not _SLOT_KEY_RE.match(key):
        raise PromptGenError("槽位标识只能包含小写字母、数字和下划线")
    if not label:
        raise PromptGenError("槽位名称不能为空")
    if len(label) > MAX_SLOT_LABEL:
        raise PromptGenError(f"槽位名称不能超过 {MAX_SLOT_LABEL} 个字符")
    if len(hint) > MAX_SLOT_HINT:
        raise PromptGenError(f"槽位说明不能超过 {MAX_SLOT_HINT} 个字符")
    return (key, label, hint, 1 if multi else 0, 1 if required else 0,
            normalize_mode(mode), normalize_medium(medium), sort_order)


def normalize_fragment(label: str, text: str) -> tuple:
    label = (label or "").strip()
    text = (text or "").strip()
    if not label:
        raise PromptGenError("片段名称不能为空")
    if not text:
        raise PromptGenError("片段内容不能为空")
    if len(label) > MAX_FRAGMENT_LABEL:
        raise PromptGenError(f"片段名称不能超过 {MAX_FRAGMENT_LABEL} 个字符")
    if len(text) > MAX_FRAGMENT_TEXT:
        raise PromptGenError(f"片段内容不能超过 {MAX_FRAGMENT_TEXT} 个字符")
    return label, text


def normalize_recipe(name: str, picks, note: str = "") -> tuple:
    name = (name or "").strip()
    note = (note or "").strip()
    if not name:
        raise PromptGenError("配方名称不能为空")
    if len(name) > MAX_RECIPE_NAME:
        raise PromptGenError(f"配方名称不能超过 {MAX_RECIPE_NAME} 个字符")
    if len(note) > MAX_RECIPE_NOTE:
        raise PromptGenError(f"配方备注不能超过 {MAX_RECIPE_NOTE} 个字符")

    if isinstance(picks, str):
        raw = picks.strip()
        try:
            picks = json.loads(raw) if raw else []
        except json.JSONDecodeError:
            raise PromptGenError("配方内容格式不对")
    if not isinstance(picks, list):
        raise PromptGenError("配方内容格式不对")

    ids = []
    seen = set()
    for item in picks:
        try:
            fid = int(item)
        except (TypeError, ValueError):
            continue
        if fid <= 0 or fid in seen:
            continue
        seen.add(fid)
        ids.append(fid)
        if len(ids) >= MAX_RECIPE_PICKS:
            break
    return name, json.dumps(ids, ensure_ascii=False), note


# ---------- 读取 ----------

def list_slots(conn, mode: str = "") -> list:
    """全部槽位，按拼装顺序排。每个槽位带 fragments 列表。

    mode 传 'i2i' / 't2i' 时，只返回静态图里该方式用得上的槽位（both 的两边都返回）；
    传 'i2v' 时只返回动态图槽位；留空则全返回（管理页用）。
    """
    slots = conn.execute(
        "SELECT * FROM prompt_slots ORDER BY sort_order, id"
    ).fetchall()
    fragments = conn.execute(
        "SELECT * FROM prompt_fragments ORDER BY slot_id, sort_order, id"
    ).fetchall()

    grouped: dict[int, list] = {}
    for f in fragments:
        grouped.setdefault(f["slot_id"], []).append(dict(f))

    # 片段 -> 它属于哪套「一键组合」（micro / action / both）。模板据此打
    # data-pg-default，前端两个组合按钮各取自己那一套。
    preset_map: dict[tuple, list] = {}
    for kind, mapping in VIDEO_PRESETS.items():
        for slot_key, labels in mapping.items():
            if isinstance(labels, str):
                labels = [labels]
            for label in labels:
                preset_map.setdefault((slot_key, label), []).append(kind)

    wanted = (mode or "").strip().lower()
    result = []
    for s in slots:
        medium = s["medium"] if "medium" in s.keys() else "image"
        if wanted == "i2v":
            if medium != "video":
                continue
        elif wanted in GEN_MODES:
            # 静态图：动态图槽位不参与；再看 mode 是否匹配当前方式。
            if medium == "video" or s["mode"] not in ("both", wanted):
                continue
        item = dict(s)
        item["fragments"] = grouped.get(s["id"], [])
        for f in item["fragments"]:
            kinds = preset_map.get((s["key"], f["label"]), [])
            f["preset"] = "both" if len(kinds) > 1 else (kinds[0] if kinds else "")
        result.append(item)
    return result


def get_slot(conn, slot_id: int):
    return conn.execute(
        "SELECT * FROM prompt_slots WHERE id = ?", (slot_id,)
    ).fetchone()


def get_fragment(conn, fragment_id: int):
    return conn.execute(
        "SELECT * FROM prompt_fragments WHERE id = ?", (fragment_id,)
    ).fetchone()


def list_recipes(conn) -> list:
    rows = conn.execute(
        "SELECT * FROM prompt_recipes ORDER BY updated_at DESC, id DESC"
    ).fetchall()
    out = []
    for r in rows:
        item = dict(r)
        try:
            item["picks"] = json.loads(item["picks"] or "[]")
        except json.JSONDecodeError:
            item["picks"] = []
        out.append(item)
    return out


def get_recipe(conn, recipe_id: int):
    row = conn.execute(
        "SELECT * FROM prompt_recipes WHERE id = ?", (recipe_id,)
    ).fetchone()
    if row is None:
        return None
    item = dict(row)
    try:
        item["picks"] = json.loads(item["picks"] or "[]")
    except json.JSONDecodeError:
        item["picks"] = []
    return item


# ---------- 写入 ----------

def create_slot(conn, key: str, label: str, hint: str = "",
                multi: bool = True, required: bool = False,
                mode: str = "both", medium: str = "image") -> int:
    key, label, hint, multi_v, required_v, mode_v, medium_v, _ = normalize_slot(
        key, label, hint, multi, required, mode=mode, medium=medium)
    if conn.execute("SELECT id FROM prompt_slots WHERE key = ?", (key,)).fetchone():
        raise PromptGenError(f"槽位标识「{key}」已存在")
    order = conn.execute(
        "SELECT COALESCE(MAX(sort_order), -1) + 1 AS n FROM prompt_slots"
    ).fetchone()["n"]
    cur = conn.execute(
        "INSERT INTO prompt_slots (key, label, hint, multi, required, mode, medium, "
        "sort_order, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (key, label, hint, multi_v, required_v, mode_v, medium_v, order, now()),
    )
    return cur.lastrowid


def update_slot(conn, slot_id: int, label: str, hint: str = "",
                multi: bool = True, required: bool = False,
                mode: str = "both", medium: str = "image") -> bool:
    if get_slot(conn, slot_id) is None:
        return False
    _, label, hint, multi_v, required_v, mode_v, medium_v, _ = normalize_slot(
        "placeholder", label, hint, multi, required, mode=mode, medium=medium)
    conn.execute(
        "UPDATE prompt_slots SET label = ?, hint = ?, multi = ?, required = ?, "
        "mode = ?, medium = ? WHERE id = ?",
        (label, hint, multi_v, required_v, mode_v, medium_v, slot_id),
    )
    return True


def delete_slot(conn, slot_id: int) -> bool:
    cur = conn.execute("DELETE FROM prompt_slots WHERE id = ?", (slot_id,))
    return cur.rowcount > 0


def create_fragment(conn, slot_id: int, label: str, text: str) -> int:
    if get_slot(conn, slot_id) is None:
        raise PromptGenError("槽位不存在")
    label, text = normalize_fragment(label, text)
    order = conn.execute(
        "SELECT COALESCE(MAX(sort_order), -1) + 1 AS n FROM prompt_fragments WHERE slot_id = ?",
        (slot_id,),
    ).fetchone()["n"]
    ts = now()
    cur = conn.execute(
        "INSERT INTO prompt_fragments (slot_id, label, text, sort_order, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (slot_id, label, text, order, ts, ts),
    )
    return cur.lastrowid


def update_fragment(conn, fragment_id: int, label: str, text: str) -> bool:
    if get_fragment(conn, fragment_id) is None:
        return False
    label, text = normalize_fragment(label, text)
    conn.execute(
        "UPDATE prompt_fragments SET label = ?, text = ?, updated_at = ? WHERE id = ?",
        (label, text, now(), fragment_id),
    )
    return True


def delete_fragment(conn, fragment_id: int) -> bool:
    cur = conn.execute("DELETE FROM prompt_fragments WHERE id = ?", (fragment_id,))
    return cur.rowcount > 0


def move_fragment(conn, fragment_id: int, direction: str) -> bool:
    """在同一个槽位里上移 / 下移一位。"""
    row = get_fragment(conn, fragment_id)
    if row is None:
        return False
    slot_id = row["slot_id"]
    if direction == "up":
        neighbor = conn.execute(
            "SELECT id, sort_order FROM prompt_fragments "
            "WHERE slot_id = ? AND (sort_order < ? OR (sort_order = ? AND id < ?)) "
            "ORDER BY sort_order DESC, id DESC LIMIT 1",
            (slot_id, row["sort_order"], row["sort_order"], row["id"]),
        ).fetchone()
    else:
        neighbor = conn.execute(
            "SELECT id, sort_order FROM prompt_fragments "
            "WHERE slot_id = ? AND (sort_order > ? OR (sort_order = ? AND id > ?)) "
            "ORDER BY sort_order, id LIMIT 1",
            (slot_id, row["sort_order"], row["sort_order"], row["id"]),
        ).fetchone()
    if neighbor is None:
        return False
    conn.execute("UPDATE prompt_fragments SET sort_order = ? WHERE id = ?",
                 (neighbor["sort_order"], row["id"]))
    conn.execute("UPDATE prompt_fragments SET sort_order = ? WHERE id = ?",
                 (row["sort_order"], neighbor["id"]))
    return True


def move_slot(conn, slot_id: int, direction: str) -> bool:
    """调整槽位顺序 —— 槽位顺序就是提示词的语序，所以这个操作要能调。"""
    row = get_slot(conn, slot_id)
    if row is None:
        return False
    if direction == "up":
        neighbor = conn.execute(
            "SELECT id, sort_order FROM prompt_slots "
            "WHERE sort_order < ? OR (sort_order = ? AND id < ?) "
            "ORDER BY sort_order DESC, id DESC LIMIT 1",
            (row["sort_order"], row["sort_order"], row["id"]),
        ).fetchone()
    else:
        neighbor = conn.execute(
            "SELECT id, sort_order FROM prompt_slots "
            "WHERE sort_order > ? OR (sort_order = ? AND id > ?) "
            "ORDER BY sort_order, id LIMIT 1",
            (row["sort_order"], row["sort_order"], row["id"]),
        ).fetchone()
    if neighbor is None:
        return False
    conn.execute("UPDATE prompt_slots SET sort_order = ? WHERE id = ?",
                 (neighbor["sort_order"], row["id"]))
    conn.execute("UPDATE prompt_slots SET sort_order = ? WHERE id = ?",
                 (row["sort_order"], neighbor["id"]))
    return True


def create_recipe(conn, name: str, picks, note: str = "") -> int:
    name, picks_json, note = normalize_recipe(name, picks, note)
    ts = now()
    cur = conn.execute(
        "INSERT INTO prompt_recipes (name, picks, note, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (name, picks_json, note, ts, ts),
    )
    return cur.lastrowid


def delete_recipe(conn, recipe_id: int) -> bool:
    cur = conn.execute("DELETE FROM prompt_recipes WHERE id = ?", (recipe_id,))
    return cur.rowcount > 0


# ---------- 拼装 ----------

def build_prompt(conn, picks, mode: str = "") -> tuple:
    """按槽位顺序把选中的片段拼成完整提示词。

    返回 (text, missing)。missing 是「必选但没勾」的槽位名称列表，
    前端可以据此提示用户。单选槽位如果勾了多个，只取第一个（前端理论上不会
    让这种情况发生，但接口不该因此出错）。

    mode 传 'i2i' / 't2i' / 'i2v' 时只拼该方式用得上的槽位，避免把文生图专用的
    「角色信息」混进图生图的提示词里，也避免把静态图的构图描述混进动态图。
    """
    if isinstance(picks, str):
        raw = picks.strip()
        try:
            picks = json.loads(raw) if raw else []
        except json.JSONDecodeError:
            picks = []
    if not isinstance(picks, list):
        picks = []

    wanted = []
    seen = set()
    for item in picks:
        try:
            fid = int(item)
        except (TypeError, ValueError):
            continue
        if fid > 0 and fid not in seen:
            seen.add(fid)
            wanted.append(fid)

    slots = list_slots(conn, mode)
    by_id = {f["id"]: f for s in slots for f in s["fragments"]}

    lines = []
    missing = []
    for s in slots:
        chosen = [by_id[fid] for fid in wanted if fid in by_id and by_id[fid]["slot_id"] == s["id"]]
        if not chosen:
            if s["required"]:
                missing.append(s["label"])
            continue
        if not s["multi"]:
            chosen = chosen[:1]
        for f in chosen:
            lines.append(f["text"].strip())
    return "\n".join(lines), missing


# ---------- 示例模块库 ----------

# 首次使用时一键灌入的示例数据。顺序即语序：角色信息在最前，禁止项在最后。
#
# mode 决定槽位出现在哪种生成方式里：
#   * t2i（文生图）没有参考图，必须自己把角色说清楚，所以多一个「角色信息」槽位；
#   * i2i（图生图）有参考图，身份靠图锁定，提示词只写「要改什么」，
#     所以多一个「参考图用法」槽位，不需要角色信息。
#   * both 两种方式都用得上（构图、动作、场景、光、细节、风格、禁止项）。
#
# 片段内容刻意保持通用：不写具体角色名、不写具体 IP，换任何角色都能直接套。
DEFAULT_SLOTS = [
    {
        "key": "character", "label": "角色信息", "multi": 0, "required": 0, "mode": "t2i",
        "hint": "文生图专用。没有参考图，模型不知道角色长什么样，这段必须写清楚。",
        "fragments": [
            ("奇幻女王 · 完整设定",
             "角色：一位奇幻世界的女王。浅色长发垂到腰际，长尖精灵耳，头戴尖刺王冠，正中镶一颗宝石，眼睛是发光的洋紫色，红色眼影，深红唇。"
             "服装：黑色蕾丝紧身胸衣，外罩半透明的黑纱长裙，肩侧披一条薄纱披肩垂到地面，单肩金属雕花护肩，长手套，蕾丝过膝袜配吊袜带，细高跟。"
             "气质：慵懒、危险、带着玩味的支配感。"),
            ("奇幻女王 · 仅头部",
             "角色：一位奇幻世界的女王。浅色长发，长尖精灵耳，头戴尖刺王冠，正中镶一颗宝石，眼睛是发光的洋紫色，红色眼影，深红唇。"
             "气质：慵懒、危险、带着玩味的支配感。"),
            ("都市女性 · 完整设定",
             "角色：一位都市年轻女性。黑色长直发，眼睛深棕色，淡妆，裸色唇。"
             "服装：白色衬衫外搭黑色西装外套，高腰西装裤，细跟短靴，耳朵戴一对小耳钉。"
             "气质：冷静、干练、有点疏离。"),
            ("机甲驾驶员 · 完整设定",
             "角色：一位机甲驾驶员。银白色短发，琥珀色眼睛，脸颊有一道浅疤。"
             "服装：贴身黑色驾驶服，胸口和肩部有白色装甲板，腰间挂着工具带，手臂有机械义肢。"
             "气质：坚毅、疲惫但没有退缩。"),
            ("古典剑士 · 完整设定",
             "角色：一位古典风格的剑士。黑色长发束成高马尾，眼神锐利。"
             "服装：深色长袍外罩轻甲，腰间系皮带，手握长剑，袖口有金属护腕。"
             "气质：沉默、克制、随时准备出手。"),
            ("只写骨架（自己补细节）",
             "角色：一位【年龄】的【性别】，【发型发色】，【瞳色】。"
             "服装：【上装】+【下装】+【鞋】+【配饰】。"
             "气质：【用三个形容词】。"),
        ],
    },
    {
        "key": "reference", "label": "参考图用法", "multi": 0, "required": 0, "mode": "i2i",
        "hint": "图生图专用。告诉模型「参考图负责什么、你负责改什么」，不然模型会照抄参考图。",
        "fragments": [
            ("只改构图，身份全锁",
             "以参考图为底图，保持角色的脸、五官比例、发型、服装和配饰完全不变，只改变构图与机位。"
             "不要裁切或放大原图，要按新的构图重新绘制，细节保持完整。"),
            ("只改表情，其余像素级不动",
             "以参考图为底图，只修改面部表情，其余部分保持完全不变：构图、机位、头部角度、光线方向、发丝位置、饰品形态、皮肤质感都不动。"
             "不要改变脸型、下颌线、鼻梁高度和眼睛大小。"),
            ("只改姿势，身份全锁",
             "以参考图为底图，保持角色的脸、发型、服装和配饰完全不变，只改变身体姿势。"
             "按新姿势重新绘制全身，服装结构跟随身体自然变化，不要凭空添加原图没有的配件。"),
            ("只换场景，角色不动",
             "以参考图为底图，保持角色本身完全不变，只替换背景环境。"
             "把背景换成新场景，角色的光影方向和色调要跟着新环境调整，但脸和服装不改。"),
            ("换风格，画什么不变",
             "以参考图为底图，保持角色的身份、构图和姿势完全不变，只改变画面的风格与质感。"
             "按新的风格重新绘制，不要保留原图的笔触和质感。"),
            ("参考图只作气质参考",
             "参考图只用来确定气质和氛围，不要照搬它的角色、服装和构图。"
             "按下面的描述重新创作，参考图里的元素可以自由替换。"),
            ("补全被裁切的部位",
             "以参考图为底图，把画面向下延伸到脚，按原有趋势自然延伸服装和身体，不要凭空添加原图没有的新内容。"),
        ],
    },
    {
        "key": "framing", "label": "构图与机位", "multi": 0, "required": 0, "mode": "both",
        "hint": "单选。必须写构图档位，只写 closer / zoom in 模型会直接裁图放大，细节会糊。",
        "fragments": [
            ("突脸 · 极近面部特写",
             "极近面部特写，脸部占满画面 80%，只露到锁骨，100mm 微距，f/1.4。"),
            ("突唇 · 唇部特写",
             "唇部特写，画面中心是微张的唇，能看清唇纹和湿润反光，85mm，f/1.8。"),
            ("突眼 · 眼部特写",
             "眼部特写，焦点在虹膜上，睫毛根根分明，眼影的晕染清晰，100mm 微距。"),
            ("突胸 · 胸像特写",
             "胸像特写，胸部和锁骨占据画面下半部，脸在上三分之一，85mm，f/1.8。"),
            ("突腰臀 · 腰线中景",
             "从腰到臀的中景，镜头在腰线高度横向构图，强调收腰和裙摆的垂坠，50mm，f/2.0。"),
            ("突腿 · 低机位仰拍",
             "低机位从大腿高度仰拍，画面主体是一双交叠的腿，鞋跟入画，35mm，f/2.0。"),
            ("突手 · 手部特写",
             "手部特写，纤细的手指捏着一缕发丝或一杯酒，背景虚化，85mm 微距。"),
            ("突背 · 背部特写",
             "背部特写，露背的衣料和脊柱线条，肩胛骨清晰，头部回转只露侧脸，50mm，f/1.8。"),
            ("突足 · 足部特写",
             "足部特写，高跟鞋和脚踝的银链，脚背绷直，地面有倒影，35mm。"),
            ("全身 · 完整入画",
             "全身像，头顶到鞋跟完整入画，人物占画面高度约 90%，镜头略低，50mm，f/2.8。"),
            ("半身 · 膝盖以上",
             "膝盖以上的中景，人物占画面约 85%，背景被画框切掉大半，50mm，f/2.0。"),
            ("胸像 · 腰部以上",
             "腰部以上的胸像，人物占画面约 90%，脸是视觉中心，85mm，f/1.4，景深极浅。"),
            ("过肩 · 背后越肩",
             "过肩镜头，从人物肩后拍过去，前景是虚化的肩和发丝，焦点在远处的侧脸上，85mm，f/1.8。"),
            ("俯拍 · 高机位下视",
             "高机位俯拍，镜头从上方俯视，人物微微抬头看向镜头，地面纹理清晰，35mm，f/2.8。"),
            ("仰拍 · 极低机位",
             "极低机位仰拍，镜头贴近地面向上看，人物显得高大有压迫感，天空或穹顶入画，24mm，f/2.8。"),
            ("大远景 · 人物很小",
             "大远景，人物只占画面高度的三分之一，环境成为主体，人物是画面里的一个点，24mm，f/4。"),
            ("竖构图 · 9:16 全身",
             "竖构图 9:16，全身从头顶到鞋跟完整入画，上下留白很少，50mm，f/2.8。"),
            ("横构图 · 16:9 侧卧",
             "横构图 16:9，人物横向舒展铺满画面宽度，头在一侧、脚在另一侧，35mm，f/2.0。"),
        ],
    },
    {
        "key": "action", "label": "动作与姿态", "multi": 1, "required": 0, "mode": "both",
        "hint": "可多选，但一条提示词里只放一个姿态，动作叠多了模型会顾此失彼。",
        "fragments": [
            ("展示 · 重心压胯",
             "重心压在一侧胯上，一手轻搭大腿，另一手把玩胸前的吊坠，下巴微抬，半垂眼俯视镜头，唇角单边上扬。"),
            ("展示 · 回头拨发",
             "背对镜头回头，肩背裸露，一手拨开垂在肩前的长发，眼神从发丝间斜睨过来。"),
            ("展示 · 斜倚交叠腿",
             "侧身坐在高背椅上，双腿交叠，一腿搭在扶手上，手肘撑着扶手托腮，漫不经心地打量镜头。"),
            ("展示 · 倚墙站立",
             "背靠墙面站立，一肩抵着墙，双手插在口袋里，头微微侧向一边，眼神懒散。"),
            ("支配 · 居高临下",
             "俯视镜头，居高临下的姿态，一手捏住镜头的方向像在挑选猎物，表情是懒洋洋的兴味。"),
            ("支配 · 斜倚软榻",
             "斜倚在软榻上，一手支着头，另一手握着一条丝带垂在身前，眼神慵懒而危险。"),
            ("支配 · 凭栏俯身",
             "站在高处俯身向下看，一手撑在栏杆上，长发和披肩从肩头滑落，眼神带着审视。"),
            ("支配 · 单手托下巴",
             "端坐着，单手托住下巴，另一只手的手肘撑在桌上，身体微微前倾，目光直直锁住镜头。"),
            ("沉浸 · 仰头闭眼",
             "仰头闭眼，颈线拉长，一滴汗顺着下颌滑进锁骨，胸口随呼吸起伏，手指陷入身下的布料里。"),
            ("沉浸 · 侧躺舒展",
             "侧躺在柔软的织物堆里，身体舒展成一条弧线，一手抚过自己的腰侧，睫毛轻颤，神情迷醉。"),
            ("沉浸 · 跪坐缚手",
             "跪坐在薄纱中央，双手被丝带松松缠在身后，仰脸看向镜头，唇微张，眼神湿亮。"),
            ("沉浸 · 趴卧回望",
             "趴卧在地面上，双肘撑起上半身，腰背下塌臀部抬高，头部转向镜头，下巴微收，一条腿屈膝向前。"),
            ("沉浸 · 蜷坐抱膝",
             "蜷坐在地上，双臂环抱膝盖，下巴抵在膝头，眼神从膝盖上方看过来，神情放松。"),
            ("动态 · 旋转甩发",
             "旋转中，长发和裙摆向四周甩开，披肩在空中扬起，回头看向镜头的一瞬。"),
            ("动态 · 缓步下阶",
             "从高处缓步走下台阶，一手提着裙摆，鞋跟点在台阶上，目光锁定镜头。"),
            ("动态 · 俯身靠近",
             "俯身靠近镜头，一只手伸向画面前景，像要触碰观众，脸部占满画面。"),
            ("动态 · 逆风前行",
             "迎风向前走，长发和衣摆被风吹向身后，一手按住被吹起的发丝，眼神坚定。"),
            ("动态 · 回身拔剑",
             "回身的同时手按在剑柄上，衣摆因为惯性甩开，眼神骤然变冷。"),
            ("日常 · 端杯浅饮",
             "一手端着酒杯举到唇边，另一只手自然垂下，眼睛越过杯沿看向镜头，嘴角带笑。"),
            ("日常 · 低头看书",
             "低头看书，一手托着书脊，另一手的手指停在书页上，睫毛低垂，神情专注。"),
            ("日常 · 侧身回眸",
             "身体侧对镜头，只有头部转过来看向镜头，一手扶着门框，姿态松弛。"),
            ("日常 · 伸手接物",
             "一只手向前伸出，掌心向上，像在接住飘落的东西，眼神跟着手的方向。"),
        ],
    },
    {
        "key": "scene", "label": "场景", "multi": 0, "required": 0, "mode": "both",
        "hint": "单选。场景换一张图气质就完全不同，是最省力的「换感觉」手段。",
        "fragments": [
            ("丝绸寝宫",
             "场景：奢华的丝绸帷幔寝宫，深紫与暗红色丝绒帷幔层层垂落，地面铺满软垫和丝绸，烛光摇曳。"),
            ("无尽镜廊",
             "场景：无尽的镜廊，两侧是暗金边框的落地镜，镜中反复映出她的身影，地面是抛光的黑曜石。"),
            ("感官祭坛",
             "场景：圆形的感官祭坛，中央是升起的黑曜石台，四周环绕着低垂的薄纱和悬浮的烛火，空气中飘着金色粉尘。"),
            ("香氛浴池",
             "场景：蒸汽氤氲的浴池，深色大理石池壁，水面漂着花瓣和香料，薄雾弥漫，暖光从水下透出。"),
            ("长桌宴饮",
             "场景：长桌上散落着水晶酒杯、倒翻的酒液和水果，桌布是深红丝绒，背景是暗金雕花墙面。"),
            ("羽毛与锁链",
             "场景：空中悬着细长的金属锁链和飘落的白色羽毛，地面是散开的黑色丝绒，背景隐没在暗处。"),
            ("堕落花园",
             "场景：夜色中的花园，巨大的深色花朵开到腐败的程度，花瓣散落一地，藤蔓缠绕着残破的雕像。"),
            ("空荡歌剧厅",
             "场景：空无一人的歌剧厅，红色丝绒座椅层层环绕，水晶吊灯昏暗，舞台上有飘落的彩带和面具。"),
            ("镜面水膜",
             "场景：空旷的暗场，地面是一整片浅浅的水膜，倒映出她完整的身影，冷雾贴地流动。"),
            ("中式古城",
             "场景：黄昏薄雾中的中式古城街道，木楼、暖光红灯笼、远处楼阁，青蓝色暮霭，石板路有积水倒影。"),
            ("骨金宫殿",
             "场景：黑曜石与暗金构成的宫殿立柱，柱身缠着丝带和藤蔓，穹顶极高，光从高处斜切下来。"),
            ("星空露台",
             "场景：高处的露台，栏杆外是深紫色的星云和浓雾，长发和披肩被风吹起。"),
            ("哥特教堂",
             "场景：哥特式教堂内部，高耸的尖拱和彩色玻璃窗，光束从彩窗斜射进来，空气中有浮尘。"),
            ("赛博小巷",
             "场景：雨夜的赛博朋克小巷，两侧是霓虹招牌和全息广告，地面有积水和霓虹倒影，蒸汽弥漫。"),
            ("雪中松林",
             "场景：飘雪的松林，雪花在空中缓缓落下，树枝上压着厚雪，远处是灰白色的雾气。"),
            ("废土残垣",
             "场景：废土上的残破建筑，锈蚀的金属梁柱和断裂的混凝土墙，沙尘被风吹起，天空是昏黄色。"),
            ("极简影棚",
             "场景：纯色无缝背景的影棚，背景只有柔和的渐变，没有其他物体，地面有轻微反光。"),
            ("图书馆",
             "场景：高大的图书馆，深色木质书架一直顶到天花板，梯子靠在书架上，暖色台灯光斑驳。"),
            ("沙漠遗迹",
             "场景：沙漠中的古代遗迹，被风沙侵蚀的石柱和台阶，远处是连绵的沙丘，夕阳低垂。"),
            ("水下",
             "场景：水下，光线从水面透下来形成光柱，气泡向上漂浮，衣料和发丝在水中缓慢舒展。"),
        ],
    },
    {
        "key": "light", "label": "光与氛围", "multi": 1, "required": 0, "mode": "both",
        "hint": "可多选。这一块决定画面的「呼吸感」，也是去生硬感的关键。",
        "fragments": [
            ("暖主光 + 冷环境光",
             "光：暖色主光从侧低位打来，琥珀金色，贴着皮肤走；冷紫色环境光填补暗部。"),
            ("湿润高光",
             "锁骨、肩头、大腿有细微的湿润高光。"),
            ("逆光轮廓",
             "发丝和耳尖被逆光烧出暖色轮廓光。"),
            ("薄雾与粉尘",
             "空气中有薄雾和漂浮的金色粉尘，光束清晰可见。"),
            ("低饱和点色",
             "整体低饱和、暗调，只有眼睛、宝石和唇是高饱和的点色。"),
            ("冷暖对撞",
             "暖光从四周包裹，冷色天光从上方压下来，冷暖对撞；地面倒影清晰。"),
            ("高调逆光",
             "高调逆光，强光从背后掠过，头发边缘被烧出柔和的光晕，面部靠环境反射补光，阴影很浅很透。"),
            ("单侧硬光",
             "单侧硬光，明暗交界线清晰，阴影边缘锐利，明暗对比强烈。"),
            ("柔光箱正面光",
             "正面柔光箱照明，光线均匀柔和，几乎没有阴影，适合展示细节。"),
            ("顶光压迫",
             "光从正上方垂直打下来，眼窝和下颌形成深阴影，气氛压抑。"),
            ("彩窗光束",
             "彩色光束从窗户斜射进来，在人物身上投下彩色光斑。"),
            ("霓虹环境光",
             "环境被霓虹灯染成两种颜色，一侧洋红一侧青色，人物边缘有彩色反光。"),
            ("烛光摇曳",
             "烛光作为唯一光源，暖橙色，光线轻微摇曳，暗部很深。"),
            ("月光冷调",
             "月光从窗外照进来，冷蓝色调，暗部偏青，气氛静谧。"),
            ("水面反光",
             "光从水面反射上来，在人物身上形成流动的波纹光斑。"),
        ],
    },
    {
        "key": "detail", "label": "细节补充", "multi": 1, "required": 0, "mode": "both",
        "hint": "可多选，但一次只加 1–2 条。全加上会互相抢权重，出来整张脸油光。",
        "fragments": [
            ("薄汗水光", "皮肤泛着薄汗的湿润感，锁骨和胸口有细密的水光。"),
            ("潮红", "潮红从颧骨漫到鼻梁和耳廓。"),
            ("泪光", "眼尾泛着泪光，睫毛上挂着水珠。"),
            ("唇齿", "唇微张，能看见一点舌尖和牙齿，唇面湿润反光。"),
            ("急促呼吸", "呼吸急促，胸口明显起伏。"),
            ("痕迹", "颈侧有一道浅浅的咬痕或指痕。"),
            ("眼神光", "眼睛里有一个清晰的亮点高光，虹膜有层次。"),
            ("发丝细节", "几缕散发贴在脸颊和颈侧，被光打透呈半透明。"),
            ("衣料褶皱", "衣料有重量感，褶皱顺着身体曲线自然垂坠，能看到布料的纹理。"),
            ("饰品反光", "饰品有精致的高光点和反光，材质区分哑光与抛光。"),
            ("皮肤质感", "皮肤有真实的软组织感，光线进入表层后柔和散出，不是停在表面形成油亮高光。"),
            ("雨滴水珠", "发梢和肩头挂着水珠，衣料被雨打湿贴身。"),
            ("风吹发丝", "发丝被风吹起，方向一致，有虚有实。"),
            ("微表情", "表情放松不对称，一侧眉毛略高，一侧嘴角极轻微上扬。"),
        ],
    },
    {
        "key": "style", "label": "风格", "multi": 0, "required": 0, "mode": "both",
        "hint": "单选，一次只用一个风格。混两个出来是四不像。风格块放主体之后。",
        "fragments": [
            ("日系赛璐璐",
             "日式电视动画赛璐璐风格。画面用干净的黑色描边，线条有粗细变化，转折处收笔变细。"
             "上色是平涂色块，只用两层阴影加一层高光，阴影边缘是硬的形状，不做渐变。"
             "头发画成一簇一簇的发束，每束有独立明暗，不画单根发丝。"
             "眼睛放大，虹膜上深下浅渐变，配几何形高光点和成簇睫毛。五官简化，鼻梁省略为一个点加一道短线。"
             "单一主光源，明暗交界线清晰，阴影偏冷。背景简化为渐变色或抽象色块，不画具体场景。"),
            ("Arcane 风格化厚涂",
             "风格化手绘厚涂，动画电影质感。画面由明显的块面笔触构成，能看到笔刷的方向和厚度，边缘保留手绘的毛糙感。"
             "不用平滑渐变，用几块颜色堆叠出体积。造型夸张，骨骼结构被强化，轮廓线有粗细顿挫，转折干脆。"
             "眼睛偏小偏锐利，高光是手绘的一笔亮色，不是发光点。头发画成大块形体，明暗分成明确的三四块。"
             "强烈的轮廓光，边缘带彩色反光，阴影里混入环境色。背景是大笔刷涂抹的抽象色块和光晕。"),
            ("皮克斯式 3D 卡通",
             "三维卡通电影风格。比例卡通化，头部偏大，五官圆润，鼻子短而圆，脸颊饱满，下颌线条柔和去掉骨感。"
             "皮肤柔软通透，有次表面散射，但完全没有毛孔和真实纹理，像高级搪胶。"
             "头发做成整块体积，有清晰的发束分组和柔和边缘，不画单根发丝。材质圆润哑光，金属边缘有柔和倒角。"
             "柔和的三点布光，暖色主光加冷色补光，环境光充足，阴影边缘柔和。背景柔和虚化，带轻微光斑。"),
            ("韩系游戏立绘",
             "韩系游戏角色立绘，半写实厚涂。比例接近真人，但眼睛略大、鼻梁更秀气、下巴更小巧。"
             "皮肤用柔和的渐变厚涂，有血色过渡和高光，没有毛孔与绒毛。"
             "头发画成一束一束，高光呈带状分布，发梢带通透渐变。纹样与装饰简化成有节奏的花纹，不逐针刻画。"
             "材质区分哑光与抛光，金属、宝石、皮革各有明确的高光和反射特征。"
             "柔和的边缘光加环境光遮蔽，主光偏暖，阴影偏冷紫，暗部保留细节。背景是柔和虚化的氛围色，带光斑和薄雾。"),
            ("3D 半写实 / 引擎感",
             "实时渲染引擎的角色展示图，游戏过场动画截帧质感。"
             "所有材质按 PBR 流程处理：皮肤有次表面散射、无毛孔、粗糙度偏高；金属、宝石、布料、皮革各有明确的粗糙度与反射表现。"
             "头发是成组的发片，边缘干净，发梢有轻微透光。布料与刺绣的纹理用法线和置换贴图表现，不是几何镂空。"
             "环境照明用 HDRI 柔光加一盏侧主光，阴影很软，没有硬边和焦散。发光部位用低强度的自发光材质。"
             "景深均匀柔和，没有真实镜头的色差和光斑形状。整体低饱和，暗部有轻微辉光。"),
            ("电影感半写实",
             "电影感半写实，35mm 胶片拍摄。低微对比，柔和的方向主光加环境光溢出，阴影很浅很透。"
             "皮肤有次表面散射，光影过渡柔和，不磨皮，保留轻微的肤色不匀。"
             "画面有一层薄雾和高光溢出，背景虚化出柔和光斑。色调低饱和偏冷，暖色只出现在光源附近。"
             "轻微胶片颗粒与暗角，边缘不锐利，没有硬描边。"),
            ("日系手绘涂鸦",
             "日系二次元手绘涂鸦风格，刻意保持低完成度的草稿感。"
             "线条是黑色手绘线稿，粗细不均，有抖动和断笔，部分不闭合，允许留杂线。"
             "上色为平涂，只加一到两层硬边阴影，不做渐变，不画高光。色块边缘允许略微出界或留白，不追求工整对齐。"
             "头发画成大块团块，发梢参差，留几根翘起的杂毛，不画单根发丝。五官用最少的笔画概括，眼睛可以简化成粗线加色块。"
             "表情夸张直接，情绪靠眉毛、嘴型和汗滴、撇嘴这类小符号来强化。"
             "衣服和道具用最少的线条交代结构，褶皱只画必要的几道。背景留白或纯色，不画具体场景。"),
            ("暗黑速写墨线",
             "暗黑硬派的手绘速写风格，墨水与干笔刷质感，刻意保持粗粝和未完成感。"
             "线条是粗糙的墨线，有重复描线、抖动和断笔，不追求干净的单线。"
             "大面积纯黑直接作为阴影和结构，明暗对比强烈，中间调很少。"
             "色彩极度收敛，只保留两三种低饱和的脏色作为点缀，其余接近黑白。所有表面保留划痕、颗粒和干笔刷的毛边。"
             "造型写实偏夸张，骨骼和肌肉结构粗粝，不做美型处理。阴影是硬边的，直接压成黑块，没有柔和过渡。"
             "背景留白或极简，不画具体场景。"),
            ("像素画",
             "像素画风格，细腻的现代像素插画，不是复古 8-bit。"
             "像素颗粒小而均匀，能看清每一颗像素，但整体不显粗糙，也不做大块马赛克。"
             "调色板丰富，几十种颜色，允许色相和明度都有变化。"
             "明暗过渡用抖动点阵配合邻近色渐变，过渡自然，不出现生硬的色阶断层。"
             "边缘干净、像素对齐，不糊边，也不刻意画成锯齿状。细节用少量像素点出来：结构转折、材质高光、纹理走向。"
             "光影柔和，保留环境色反光，暗部不死黑。"),
            ("日系二次元半厚涂",
             "日系二次元半厚涂，保留草稿线稿的粗粝感。"
             "笔触明显，能看到块面和笔刷方向，边缘毛糙不收边，线稿有重线、抖动和未闭合的地方。"
             "整体被单一色相统治，主体、背景和阴影是同一个色相，只靠明度拉开层次，色相可以自由指定。"
             "画面里只留一处高饱和点色，其余全部压在同一色相里。"
             "大面积晕染腮红和血色，从颧骨漫到眼下和鼻梁。皮肤带湿润反光，可以点缀汗珠、泪光这类水光细节。"
             "表情夸张外放，情绪靠眼睛、嘴型和生理细节传达，不做含蓄处理。"
             "造型和道具保留手绘感，结构交代清楚但不追求精细收边。"
             "质感带轻微色差、颗粒和柔焦，像复古屏幕的观感。"),
            ("黑白素描水墨",
             "黑白素描与水墨结合的插画风格，整幅画面只用黑白灰三种层次。"
             "造型用干净利落的黑色线条勾勒，线条有粗细变化，转折处收笔变细。"
             "明暗靠素描排线和淡墨晕染表现，阴影是灰黑色块，边缘有晕散和水渍感。"
             "头发用浓墨大块铺出，保留笔刷的飞白和晕染痕迹，不画单根发丝。"
             "皮肤大面积留白，几乎不上色，只靠极淡的灰影交代体积。"
             "整幅画面只允许一处到两处点色，其余全部保持黑白，点色用高饱和的纯色，面积很小。"
             "点色集中在视线最容易落到的部位，比如眼睛、嘴唇。"
             "暗色背景，接近纯黑，主体从暗处靠明度对比浮出来。整体有纸张或画布的细微颗粒，墨色有浓淡变化。"),
            ("水彩",
             "水彩手绘风格。颜色透明叠加，能看到纸张的纹理和颜料的自然晕开。"
             "边缘有水渍和沉淀，色块之间自然渗透，不追求整齐的边界。"
             "留白很多，暗部用叠加的深色而不是黑色，阴影边缘柔软。"
             "线条用铅笔或淡墨勾勒，线条轻，有的地方被颜色盖住。整体明亮通透。"),
            ("版画 / 丝网印",
             "丝网印刷版画风格。颜色分层，每层一个纯色，层与层之间有轻微的错位和套印偏差。"
             "用半色调网点和粗颗粒表现明暗，边缘有油墨溢出和不均匀的压痕。"
             "色彩饱和但种类很少，整体有印刷品的粗粝质感。"),
            ("3D 黏土 / 定格动画",
             "定格动画黏土风格。造型圆润笨拙，表面有指纹和手工捏制的痕迹，材质像橡皮泥。"
             "动作略带僵硬感，光影是实体布光，阴影柔和，景深真实。"
             "颜色饱和度中等，质感哑光，没有金属高光。"),
            ("极简线条",
             "极简线条风格。用最少的连续线条勾勒形体，线条流畅，一笔画完的感觉。"
             "大面积留白，几乎不上色，只有极少处点色。背景纯色或留白，不画细节。"),
        ],
    },
    {
        "key": "negative", "label": "禁止项", "multi": 1, "required": 0, "mode": "both",
        "hint": "可多选。模型没有独立负向框时，这是唯一的约束手段，必须跟在末尾。",
        "fragments": [
            ("通用禁止",
             "不要出现远景、全身远距离构图、呆板正面站姿、肢体扭曲、关节反折、额外手指、手脚错位、脸型漂移、文字、水印、logo。"),
            ("风格禁止",
             "不要出现写实毛孔、真实皮肤纹理、照片级景深、过度锐化、HDR 高对比、塑料蜡像感、CG 渲染感。"),
            ("内容边界",
             "不要出现暴露生殖器、露骨性行为。"),
            ("参考图禁止（图生图）",
             "不要裁切或放大原图，不要照抄参考图的构图，不要凭空添加原图没有的配件。"),
            ("文生图禁止",
             "不要出现多个人物、复制人、同一张脸重复出现、背景里出现其他角色的脸。"),
        ],
    },
    # ---------- 动态图（参考图 → 循环 GIF） ----------
    #
    # 这一组槽位是「拿一张参考图，做成会动的 GIF」，不是生成一段 mp4 视频。
    # 构图、场景、画风、颜色都由第一帧参考图决定，再描述一遍反而会逼模型重绘。
    #
    # 运动分两种，先由 v_mode 定下来，再挑 v_motion：
    #   * 微动：场景、构图、机位、光线全不变，只让眨眼 / 呼吸 / 发丝这类局部动；
    #   * 动作：2–3 秒内完成一个明确动作，允许身体位移，甚至允许背景随动作变化。
    # 两种模式的约束是反的，所以 v_mode、v_ref、v_camera、v_physics 都各有一对选项。
    #
    # 三条最容易翻车的线，各有一个槽位压住：
    #   1. 动不起来——幅度写得太小，模型直接输出一张静止图。v_amplitude 默认「清晰可见」，
    #      v_negative 里有「静止禁止」。
    #   2. 调色漂移——环境光、烛火、霓虹这类描述会让模型整段改色。v_grade 严格锁色，
    #      环境动态只保留不改变整体色调的几项。
    #   3. 导出成 mp4——v_output 明确写「只导出 GIF、文件头必须是 GIF89a/GIF87a」。
    #
    # 每个动作片段都刻意写死了静止部位：肩膀的肉被吹成波浪，本质是模型把全身
    # 当成了可流动的整体，没有收到「这块必须保持原样」的约束。
    {
        "key": "v_ref", "label": "首帧锁定", "multi": 0, "required": 1,
        "medium": "video",
        "hint": "必选。第一句就把参考图钉成第一帧，并说明要做的是循环 GIF，不是 mp4 视频。微动选「严格首帧」，动作选「允许构图变化」。",
        "fragments": [
            ("GIF · 严格首帧（微动推荐）",
             "基于参考图制作一段循环 GIF 动图，以参考图作为第一帧，第一帧与参考图完全一致。全程保持人物的脸型、五官、发型、服装、配饰、构图、色调和光线不变，只让画面产生下面描述的可见动作。不要重新设计人物，不要改变画风，不要重新构图，不要裁切或缩放画面。"),
            ("GIF · 允许构图变化（动作推荐）",
             "基于参考图制作循环 GIF，以参考图作为第一帧，人物身份、服装、画风、色调保持一致；允许动作过程中构图、机位和背景发生连贯变化，但不换人、不换画风、不重新设计人物。"),
            ("GIF · 首帧一致 · 环境向外延展",
             "基于参考图制作循环 GIF，人物和构图保持不变，只让环境向画面外自然延展：背景的空间和氛围延续参考图，不出现新的物体、新的人物和新的光源。"),
        ],
    },
    {
        "key": "v_mode", "label": "运动类型", "multi": 0, "required": 1,
        "medium": "video",
        "hint": "必选。先定这一条，再挑主动作：微动就选「场景不变」，动作就选后两条。两条的约束是反的，别混着用。",
        "fragments": [
            ("微动 · 场景几乎不变（推荐）",
             "运动类型：微动。场景、构图、机位、光线和颜色全程不变，只有人物的局部产生小幅动作；除指定部位外，画面其余部分保持原样。动作要清晰可见，但不超过自然的小幅活动范围。"),
            ("短动作 · 身体有变化",
             "运动类型：短动作。人物在 2–3 秒内完成一个明确动作，身体可以有位移和姿态变化；镜头可以轻微跟随，背景基本不变。人物身份、画风和色调保持不变。"),
            ("动作 + 场景变化",
             "运动类型：动作加场景变化。人物完成一个明确动作，同时允许构图、机位和背景随动作发生连贯变化，例如转身后看到新的背景。变化要连续、不跳切；人物身份、画风和色调保持一致。"),
        ],
    },
    {
        "key": "v_motion", "label": "主动作", "multi": 0, "required": 1,
        "medium": "video",
        "hint": "必选，整段只选一个。前 7 条是微动，配「场景几乎不变」；后 8 条是动作，配「短动作 / 场景变化」。每条都写清了哪里动、哪里不动。",
        "fragments": [
            ("【微动】呼吸 · 胸腔起伏",
             "主动作：一次完整而清晰的深呼吸。胸腔和上腹明显起伏，肩膀和锁骨保持不动，肩颈的皮肤与肌肉作为一个整体跟随呼吸移动，形状和体积不变，不出现局部鼓包、波纹或褶皱流动。头部、手臂和身体其他部位保持稳定。起伏要在 3 秒内看得清楚。"),
            ("【微动】眨眼 · 只有眼睛动",
             "主动作：缓慢而清晰地眨一次眼。上眼睑落下再抬起，睫毛跟随移动，眼球保持看向原来的方向。额头、眉毛、脸颊、嘴角和头部保持稳定，眼周的皮肤只做最小的必要形变，不出现波纹和抖动。"),
            ("【微动】目光 · 眼神移动",
             "主动作：视线从一处缓慢移到另一处，眼睑轻微开合。头部保持不动，面部肌肉保持放松，只有眼球和极小幅度眼睑变化，眼周不出现挤压和波纹。"),
            ("【微动】唇部 · 轻启与抿合",
             "主动作：嘴唇轻轻张开再抿合，像要说话又停住。下颌只做小幅移动，脸颊和颈部保持稳定，唇周的皮肤不出现褶皱堆积、塌陷或波浪。"),
            ("【微动】发丝 · 只有发梢摆动",
             "主动作：几缕发梢被微风带动，摆幅清晰可见，缓慢摆动后回落。发根和头顶的头发保持不动，头部、肩膀和身体保持稳定，只有发梢末端产生位移，发丝方向一致，不出现整片头发翻涌。"),
            ("【微动】手指 · 只有手指开合",
             "主动作：手指清晰地收拢再松开，或轻轻摩挲手中的物件。手腕、手臂、肩膀和躯干保持稳定，手背和手指的皮肤保持体积，不出现橡皮般的拉伸和关节错位。"),
            ("【微动】饰品 · 轻微晃动",
             "主动作：耳饰和吊坠轻微晃动，幅度清晰可见，很快停住。头部和身体保持稳定，只有饰品末端摆动，整体颜色不变。"),
            ("【动作】转头 · 头部转向一侧",
             "主动作：头部清晰地转向一侧约三十度，然后停住。脖子和肩线跟随自然转动，身体可以有轻微的重心调整；面部结构、五官和发型保持一致，不拉伸、不塌陷、不出现波浪。"),
            ("【动作】抬手 · 手抬到脸侧",
             "主动作：一只手抬起，停在胸前或脸侧。手臂和肩膀自然联动，身体可以有轻微前倾；手部结构清晰，手指不增生、不错位，衣物随动作自然形变，不整体翻涌。"),
            ("【动作】前倾 · 身体靠近镜头",
             "主动作：身体向前倾，像凑近看某样东西。重心前移，肩膀和头部跟随；动作幅度明显但速度均匀，面部不因透视变化而扭曲变形，五官比例保持不变。"),
            ("【动作】后退 · 身体后仰半步",
             "主动作：身体向后仰或后退半步，像被什么吸引又退开。重心后移，头发和衣摆轻微滞后；动作连贯，人体比例和关节结构保持不变。"),
            ("【动作】甩发 · 头发甩向一侧",
             "主动作：头部快速甩向一侧，头发跟着甩出一个弧度再落下。动作短促有力，发丝方向一致，面部不被头发遮挡变形，身体保持稳定，发根不脱离头皮。"),
            ("【动作】裙摆扬起 · 转身带动",
             "主动作：身体轻微转身，带动裙摆和披肩向外扬起，再自然落下。布料按重力垂坠，只有末端明显摆动，布面不整体翻涌，身体结构稳定。"),
            ("【动作】转身 · 缓慢回身",
             "主动作：身体缓慢转过来约四十五度，头发和衣摆因为惯性轻微滞后。动作速度均匀，转身过程中人体结构保持稳定，关节不反折，衣物不整体翻涌，脸和身体的比例不变。"),
            ("【动作】起身 · 从坐姿站起",
             "主动作：从坐姿或低姿态起身，身体逐渐站直。动作连贯，重心平稳过渡，衣物和头发自然跟随；关节不反折，人体比例不变，面部保持清晰。"),
            ("【场景】走近 · 背景随视角变化",
             "主动作：人物向镜头走近几步，身体逐渐变大，背景随视角自然变化。动作连贯，面部结构保持清晰，人体比例不变；背景变化连续，不跳切、不突然替换。"),
            ("【场景】转身 · 背景切换",
             "主动作：人物转身，随着视角变化，身后的背景自然切换到新的场景。转场连续，人物身份、服装、画风和色调保持一致，不硬切、不闪白。"),
        ],
    },
    {
        "key": "v_micro", "label": "辅助微动", "multi": 1, "required": 0,
        "medium": "video",
        "hint": "可多选，最多加 1–2 条。每条都限定在局部，不会和主动作抢身体，也不会改变整体颜色。",
        "fragments": [
            ("呼吸底噪",
             "同时保留清晰的呼吸起伏：胸腔随呼吸缓慢起伏，肩膀保持不动，幅度能看出来但不夸张。"),
            ("自然眨眼",
             "每隔两三秒自然眨一次眼，眨眼清晰可见，眼皮落下时脸颊不跟着动。"),
            ("唇角微动",
             "嘴角有轻微的上扬或放松，幅度能看出来，面部其他部分保持不动。"),
            ("发梢浮动",
             "发梢有轻微但看得出的浮动，发根和头部保持静止。"),
            ("饰品轻晃",
             "耳饰和吊坠有轻微晃动，幅度能看出来，很快停住。"),
            ("指尖动作",
             "手指有轻微的收放，幅度能看出来，手腕和手臂保持静止。"),
            ("尘埃漂浮",
             "画面里有少量尘埃或光点缓慢漂浮，人物保持静止，整体色调不变。"),
        ],
    },
    {
        "key": "v_amplitude", "label": "动作幅度", "multi": 0, "required": 1,
        "medium": "video",
        "hint": "必选。微动选「清晰可见」；动作选「明显」或「大幅」。GIF 最怕动得太小，模型会直接给一张静止图。",
        "fragments": [
            ("清晰可见 · 3 秒（微动推荐）",
             "动作清晰可见：在 3 秒内能明显看出姿态、表情或衣物的变化，幅度大约是一个关节自然活动范围的三分之一。不能只是画面轻微抖动或几乎静止；每一帧都要有连续的变化。"),
            ("明显 · 3 秒（动作推荐）",
             "动作明显，幅度大约是一个关节自然活动范围的一半，起势和收势都有过渡，不夸张、不突兀。时长约 3 秒。"),
            ("大幅 · 2 秒",
             "动作幅度较大，大约是一个关节自然活动范围的七成，节奏清楚，2 秒内完成一个完整动作，不拖沓。"),
            ("克制但看得见 · 4 秒",
             "动作克制但看得见，幅度比自然呼吸略大，4 秒内完成一个完整动作，速度均匀，不出现突然的加速。"),
            ("先静后动 · 4 秒",
             "前 0.8 秒几乎静止，随后动作清晰开始，最后 1 秒收住。整段仍然能看出明显变化，时长约 4 秒。"),
        ],
    },
    {
        "key": "v_camera", "label": "镜头运动", "multi": 0, "required": 1,
        "medium": "video",
        "hint": "必选。微动一律选固定机位；动作可以选「轻微跟随」，但不要快速推拉。任何大幅运镜都会逼模型重绘整幅画面。",
        "fragments": [
            ("固定机位 · 完全不动（微动推荐）",
             "固定机位，三脚架锁定，镜头全程不推、不拉、不摇、不移、不滚转，构图与参考图完全一致。"),
            ("轻微跟随 · 动作推荐",
             "镜头轻微跟随人物的动作移动，幅度克制，构图可以随之连贯变化；不快速甩镜、不变焦、不抖动，人物始终在画面里。"),
            ("极缓慢推近 · 幅度 3%",
             "镜头极缓慢地推近，全程位移不超过画面尺寸的 3%，速度均匀，没有呼吸式缩放和焦距跳动。"),
            ("极缓慢拉远 · 幅度 3%",
             "镜头极缓慢地拉远，全程位移不超过画面尺寸的 3%，速度均匀，构图保持稳定。"),
            ("极缓慢横移 · 幅度 2%",
             "镜头极缓慢地横向平移，幅度不超过画面宽度的 2%，像滑轨上的匀速移动，不改变人物在画面里的比例。"),
            ("轻微手持 · 呼吸感",
             "轻微的手持感，只有极小幅度的自然晃动，幅度小于 1%，不改变构图、视角和焦距。"),
            ("固定机位 · 焦点微调",
             "机位完全固定，只有焦点在前后景之间极缓慢地移动，画面构图和人物位置不变。"),
        ],
    },
    {
        "key": "v_grade", "label": "色彩与画风锁定", "multi": 0, "required": 1,
        "medium": "video",
        "hint": "必选。GIF 最常见的问题是整段颜色慢慢跑偏。这一条把色调、白平衡、饱和度全部钉在参考图上。",
        "fragments": [
            ("严格锁色（推荐）",
             "色彩与画风锁定：整段画面的色调、白平衡、饱和度、对比度、亮度和颗粒与参考图完全一致；首帧到末帧不调色、不加滤镜、不改变光源颜色，肤色、发色和背景色都不漂移。"),
            ("锁色 · 允许轻微明暗",
             "色调、白平衡和画风锁定；只允许光线随动作有极轻微的明暗变化，不改变色相、饱和度和整体亮度。"),
            ("锁色 · 高光移动",
             "颜色和画风锁定；高光随动作在皮肤和衣料表面平滑移动，整体色调、饱和度和背景颜色不变。"),
            ("风格化 · 锁笔触",
             "保持参考图的画风、笔触和配色；线条不抖动、不融化，色块不流动，整段颜色不漂移。"),
        ],
    },
    {
        "key": "v_env", "label": "环境动态", "multi": 1, "required": 0,
        "medium": "video",
        "hint": "可选。只保留不改变整体色调的环境运动；烛火、霓虹、水面反光这类会改光的选项已经去掉，避免整段调色漂移。",
        "fragments": [
            ("薄雾漂移",
             "薄雾贴着地面缓慢漂移，速度和方向一致，不穿过人物身体，不改变整体色调。"),
            ("尘埃漂浮",
             "空气中的尘埃在光束里缓慢漂浮，轨迹自然，不聚成团，不改变整体亮度。"),
            ("树叶轻晃",
             "背景的树叶被风轻轻带动，幅度很小，人物保持静止，整体颜色不变。"),
            ("无环境动态",
             "画面里除人物外没有其他运动：背景、光线和颜色保持完全静止。"),
        ],
    },
    {
        "key": "v_physics", "label": "稳定性约束", "multi": 0, "required": 1,
        "medium": "video",
        "hint": "必选。微动选「强约束」；动作选「结构约束」——后者允许身体位移和头发衣摆甩动，但同样禁止波浪形变。",
        "fragments": [
            ("微动 · 强约束（推荐）",
             "稳定性约束：人物解剖结构全程稳定，骨骼、关节、肌肉的体积和轮廓保持不变；皮肤是柔软但有体积的整体，只随动作整体轻微移动，不出现波浪式起伏、褶皱流动、局部液化、橡皮般拉伸或边缘蠕动。衣物按重力方向自然垂坠，只有末端轻摆，布面不整体波动。背景和画面边缘保持稳定，不抖动、不闪烁、不做呼吸式缩放。"),
            ("动作 · 结构约束",
             "稳定性约束：人物解剖结构全程稳定，骨骼、关节、肌肉的体积和轮廓保持不变；动作过程中允许身体位移和姿态变化，但不出现波浪式形变、局部液化、橡皮般拉伸或边缘蠕动。头发和衣物随动作自然甩动，受重力和惯性影响，不整体波浪式翻涌。背景随镜头连续变化，不抖动、不闪烁、不突然替换。"),
            ("风格化画面 · 强约束",
             "稳定性约束：保持参考图的画风和笔触，画面结构稳定；角色轮廓清晰，线条不抖动、不融化，色块不流动，不出现逐帧闪烁。"),
            ("布料专项",
             "布料约束：衣料有重量，褶皱顺着身体曲线自然垂坠；只有裙摆和披肩的末端摆动，布面不整体起伏，不出现波浪式翻涌和布料被吹起的连续褶皱。"),
            ("皮肤专项",
             "皮肤约束：皮肤和软组织保持连续的体积，肩、颈、胸口的轮廓线稳定；不做波浪式起伏、局部鼓包、褶皱流动和橡皮般拉伸，高光位置随动作平滑移动，不跳变。"),
        ],
    },
    {
        "key": "v_negative", "label": "动态禁止项", "multi": 1, "required": 1,
        "medium": "video",
        "hint": "必选。前四条是默认项（形变 / 色彩 / 静止 / 格式），一键组合会自动勾上；后面按需再加。",
        "fragments": [
            ("形变禁止（核心）",
             "不要出现：全身或局部的波浪形形变、皮肤像水面一样起伏、肌肉和软组织流动、布料整体波浪式飘动、人物被风吹得变形、轮廓抖动、边缘蠕动、画面呼吸式缩放。"),
            ("色彩漂移禁止（核心）",
             "不要出现：色偏、调色、滤镜、白平衡漂移、饱和度变化、整体亮度忽明忽暗、肤色变化、背景颜色变化、画面泛黄或泛蓝。"),
            ("静止禁止（核心）",
             "不要出现：画面几乎静止、只有一两帧在动、动作幅度小到看不出来、整段像一张静态图、循环点跳变。"),
            ("格式禁止（核心）",
             "不要输出 mp4、不要带音轨、不要加字幕、水印、logo 和背景音乐；只输出 GIF。"),
            ("镜头禁止",
             "不要出现：快速推拉、摇镜、旋转、变焦、镜头抖动、跳切、硬切、突然换背景或换场景、构图突变。"),
            ("重绘禁止",
             "不要出现：人物重绘、换脸、五官变化、发型变化、服装变化、配饰增减、画风改变、背景替换。"),
            ("肢体禁止",
             "不要出现：肢体增生或消失、多手多脚、手指错位、关节反折、身体比例变化。"),
            ("画质禁止",
             "不要出现：帧间闪烁、拖影、慢动作残影、过度锐化、噪点、压缩块、画面撕裂。"),
        ],
    },
    {
        "key": "v_output", "label": "输出规格（GIF）", "multi": 0, "required": 1,
        "medium": "video",
        "hint": "必选。明确写死帧率、时长、循环方式和「只导出 GIF」。默认 3 秒 / 12fps，文件不会太大；生成后要检查文件头确实是 GIF。",
        "fragments": [
            ("无缝循环 GIF · 12fps · 3 秒（推荐）",
             "输出为无缝循环的 GIF 动图：12 帧每秒，时长 3 秒，尺寸与参考图一致，无音频，循环播放时首尾自然衔接。最终交付物必须是 .gif 文件；完成后检查扩展名是 .gif、文件头是 GIF89a 或 GIF87a，不能是 mp4 容器。不要先导出 mp4 再改名，不要加字幕、水印和背景音乐。"),
            ("无缝循环 GIF · 8fps · 2 秒（体积小）",
             "输出为无缝循环的 GIF 动图：8 帧每秒，时长 2 秒，尺寸与参考图一致，无音频，首尾自然衔接。最终文件必须是 .gif，文件头是 GIF89a 或 GIF87a，不是 mp4。"),
            ("无缝循环 GIF · 15fps · 4 秒（更顺滑）",
             "输出为无缝循环的 GIF 动图：15 帧每秒，时长 4 秒，尺寸与参考图一致，无音频，首尾自然衔接。最终文件必须是 .gif，文件头是 GIF89a 或 GIF87a，不是 mp4。"),
            ("乒乓循环 GIF · 10fps · 2.5 秒",
             "输出为来回摆动的循环 GIF：动作从 A 到 B 再原路返回，10 帧每秒，时长 2.5 秒，尺寸与参考图一致，无音频。最终文件必须是 .gif，文件头是 GIF89a 或 GIF87a，不是 mp4。"),
            ("单次播放 GIF · 10fps · 2 秒",
             "输出为单次播放的 GIF：10 帧每秒，时长 2 秒，结尾停在自然姿态，尺寸与参考图一致，无音频。最终文件必须是 .gif，文件头是 GIF89a 或 GIF87a，不是 mp4。"),
        ],
    },
]


# 「一键组合」用：按片段名称（label）指定微动 / 动作两套推荐项。
# 用 label 而不是下标，管理页调整顺序后仍然对得上；片段改名后只是失去推荐标记，
# 在这里补一行即可。v_grade / v_output 两套共用，所以两套都列。
VIDEO_PRESETS = {
    "micro": {
        "v_ref": "GIF · 严格首帧（微动推荐）",
        "v_mode": "微动 · 场景几乎不变（推荐）",
        "v_motion": "【微动】呼吸 · 胸腔起伏",
        "v_amplitude": "清晰可见 · 3 秒（微动推荐）",
        "v_camera": "固定机位 · 完全不动（微动推荐）",
        "v_grade": "严格锁色（推荐）",
        "v_physics": "微动 · 强约束（推荐）",
        "v_negative": ["形变禁止（核心）", "色彩漂移禁止（核心）",
                       "静止禁止（核心）", "格式禁止（核心）"],
        "v_output": "无缝循环 GIF · 12fps · 3 秒（推荐）",
    },
    "action": {
        "v_ref": "GIF · 允许构图变化（动作推荐）",
        "v_mode": "短动作 · 身体有变化",
        "v_motion": "【动作】抬手 · 手抬到脸侧",
        "v_amplitude": "明显 · 3 秒（动作推荐）",
        "v_camera": "轻微跟随 · 动作推荐",
        "v_grade": "严格锁色（推荐）",
        "v_physics": "动作 · 结构约束",
        "v_negative": ["形变禁止（核心）", "色彩漂移禁止（核心）",
                       "静止禁止（核心）", "格式禁止（核心）"],
        "v_output": "无缝循环 GIF · 12fps · 3 秒（推荐）",
    },
}


def seed_defaults(conn, reset: bool = False) -> dict:
    """灌入示例模块库。

    默认只补不存在的槽位（按 key 判断），已存在的跳过，不会覆盖用户改过的内容。
    reset=True 时先清空全部槽位和片段再灌入——用于升级示例库内容。
    """
    if reset:
        conn.execute("DELETE FROM prompt_fragments")
        conn.execute("DELETE FROM prompt_slots")

    added_slots = 0
    added_fragments = 0
    updated_slots = 0
    for spec in DEFAULT_SLOTS:
        exists = conn.execute(
            "SELECT id, mode, medium FROM prompt_slots WHERE key = ?", (spec["key"],)
        ).fetchone()
        if exists:
            # 槽位已存在时只同步归属（mode / medium）：示例库里改过归属方式的，
            # 升级后要跟着变，但 label/hint/片段一律不动，避免冲掉用户的改动。
            want_mode = spec.get("mode", "both")
            want_medium = spec.get("medium", "image")
            has_medium = "medium" in exists.keys()
            cur_medium = exists["medium"] if has_medium else "image"
            if exists["mode"] != want_mode or cur_medium != want_medium:
                if has_medium:
                    conn.execute(
                        "UPDATE prompt_slots SET mode = ?, medium = ? WHERE id = ?",
                        (want_mode, want_medium, exists["id"]),
                    )
                else:
                    conn.execute(
                        "UPDATE prompt_slots SET mode = ? WHERE id = ?",
                        (want_mode, exists["id"]),
                    )
                updated_slots += 1
            continue
        slot_id = create_slot(
            conn, spec["key"], spec["label"], spec.get("hint", ""),
            multi=bool(spec.get("multi", 1)), required=bool(spec.get("required", 0)),
            mode=spec.get("mode", "both"), medium=spec.get("medium", "image"),
        )
        added_slots += 1
        for label, text in spec.get("fragments", []):
            create_fragment(conn, slot_id, label, text)
            added_fragments += 1
    # 整套示例库已经包含当前版本的动态图槽位，记下版本号，启动时不用再替换。
    conn.execute(
        "INSERT OR REPLACE INTO app_settings (key, value) VALUES (?, ?)",
        (VIDEO_VERSION_KEY, str(VIDEO_VERSION)),
    )
    return {"slots": added_slots, "fragments": added_fragments,
            "updated": updated_slots, "reset": bool(reset)}


VIDEO_VERSION_KEY = "promptgen_video_version"
# 动态图示例库的版本号。改了动态图槽位的内容就 +1：启动时发现库里版本落后，
# 会把示例动态图槽位整体换成新内容。
VIDEO_VERSION = 4


def _replace_slot(conn, spec) -> None:
    """按 key 删掉旧槽位（连同片段）再按 spec 重建。"""
    old = conn.execute(
        "SELECT id FROM prompt_slots WHERE key = ?", (spec["key"],)
    ).fetchone()
    if old:
        conn.execute("DELETE FROM prompt_fragments WHERE slot_id = ?", (old["id"],))
        conn.execute("DELETE FROM prompt_slots WHERE id = ?", (old["id"],))
    slot_id = create_slot(
        conn, spec["key"], spec["label"], spec.get("hint", ""),
        multi=bool(spec.get("multi", 1)), required=bool(spec.get("required", 0)),
        mode=spec.get("mode", "both"), medium=spec.get("medium", "image"),
    )
    for label, text in spec.get("fragments", []):
        create_fragment(conn, slot_id, label, text)


def sync_video_defaults(conn) -> int:
    """把示例动态图槽位同步到当前版本（VIDEO_VERSION）。

    只在库里的版本落后时执行；每次升级会把 v_ref / v_motion 等示例槽位整体换成
    新内容（用户自己新建的其它动态图槽位不受影响）。版本号记在 app_settings，
    换完就不再重复执行，用户之后删改也不会被覆盖。
    """
    row = conn.execute(
        "SELECT value FROM app_settings WHERE key = ?", (VIDEO_VERSION_KEY,)
    ).fetchone()
    try:
        current = int(row["value"]) if row else 0
    except (TypeError, ValueError):
        current = 0
    if current >= VIDEO_VERSION:
        return 0
    # 全新的库不在这里补：用户还没点过「载入示例模块库」，只塞动态图会让静态图
    # 两个页签全空，而且页面因为「已有槽位」不再显示载入按钮。等 seed_defaults
    # 一次性灌全套即可（它会把版本号一起写上）。
    if conn.execute("SELECT COUNT(*) AS c FROM prompt_slots").fetchone()["c"] == 0:
        return 0

    count = 0
    for spec in DEFAULT_SLOTS:
        if spec.get("medium") != "video":
            continue
        _replace_slot(conn, spec)
        count += 1

    conn.execute(
        "INSERT OR REPLACE INTO app_settings (key, value) VALUES (?, ?)",
        (VIDEO_VERSION_KEY, str(VIDEO_VERSION)),
    )
    return count
