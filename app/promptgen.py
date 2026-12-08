"""提示词生成器：把一条提示词拆成「槽位 + 片段」，用户在页面上勾选后拼成完整提示词。

槽位（slot）是提示词的一个组成部分，比如「构图机位」「动作姿态」「场景」。
片段（fragment）是某个槽位下的一个具体可选项，比如「极近面部特写」「趴卧回望」。
拼装顺序固定按 slot.sort_order 走，所以槽位的顺序就是提示词的语序。

生成方式分三种：
  * i2i 图生图：手里已经有参考图，提示词只写「要改什么」，身份靠参考图锁定，
    所以不需要写角色信息。
  * t2i 文生图：没有参考图，提示词必须自己把角色长什么样说清楚，
    所以比图生图多一个「角色信息」槽位。
  * i2v 动态图（参考图 → 循环 GIF）：只给一段基础提示词，把参考图钉成第一帧、
    锁住画风颜色、约束人体稳定、指定 GIF 格式；具体怎么动留一行占位，用户自己补。
    这一组不再拆动作选项——动作是用户自己的创作，工具只负责把 GIF 的边界条件写死。

槽位用三个字段描述归属：
  * medium：'image' 静态图 / 'video' 动态图。动态图槽位只在「动态图」页签出现。
  * mode：静态图内部再分 'both' 两种都显示 / 'i2i' 仅图生图 / 't2i' 仅文生图。
    动态图槽位统一存 'both'，因为 medium 已经把它们隔开了。
  * module：主题模块。'' 是通用槽位，'wh40k' 是战锤 40K 专用模块。
    模块槽位自成一套，只在自己的页签里出现，不跟通用槽位混拼——
    因为战锤的构图、光、禁止项跟通用那套完全是两种语言。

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
# 主题模块：'' 是通用槽位，'wh40k' 是战锤 40K 专用模块。
MODULES = ("", "wh40k")
MODULE_LABELS = {"": "通用", "wh40k": "战锤 40K"}
WH40K_MODULE = "wh40k"
# 「联动归属」的过滤源槽位：这个槽位里的片段带 tag，其他槽位里同 tag 的片段
# 只在它选中对应项时才显示。过滤源本身永远不过滤自己，否则选完就没法改选了。
TAG_SOURCE_KEYS = ("wh_faction",)
# 页面上的四种生成方式。静态图两种沿用原来的 mode，动态图整体归到 i2v，
# 战锤 40K 是一个自带整套槽位的独立模块。
GEN_MODES = ("i2i", "t2i", "i2v", "wh40k")
GEN_MODE_LABELS = {"i2i": "图生图", "t2i": "文生图", "i2v": "动态图 GIF",
                   "wh40k": "战锤 40K"}
# 每个页签对应的媒介与模块。模板拿它给页签打 data 属性，前端据此过滤槽位。
GEN_MODE_MEDIA = {"i2i": "image", "t2i": "image", "i2v": "video",
                  "wh40k": "image"}
GEN_MODE_MODULE = {"i2i": "", "t2i": "", "i2v": "", "wh40k": WH40K_MODULE}

# 管理页的「适用场景」下拉：一个字段同时表达 medium、mode 和 module，省得用户对着
# 三个互斥的下拉框猜。值格式见 parse_scope。
SCOPE_OPTIONS = (
    ("image:both", "静态图 · 两种通用"),
    ("image:i2i", "静态图 · 仅图生图"),
    ("image:t2i", "静态图 · 仅文生图"),
    ("video", "动态图 · 参考图生成 GIF"),
    ("wh40k", "战锤 40K · 专用模块"),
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


def normalize_module(module: str) -> str:
    """模块只允许空串（通用）或已登记的模块标识。"""
    module = (module or "").strip().lower()
    if module not in MODULES:
        raise PromptGenError("模块只能是空（通用）或 wh40k")
    return module


def parse_scope(scope: str) -> tuple:
    """把管理页的「适用场景」解析成 (medium, mode, module)。

    值只有五种：'image:both' / 'image:i2i' / 'image:t2i' / 'video' / 'wh40k'。
    动态图不需要再分图生图还是文生图——目前只做「拿一张图去动」这一种。
    战锤 40K 是独立模块，内部不再分生成方式，一律 medium='image'、mode='both'。
    """
    scope = (scope or "").strip().lower()
    if scope in ("", "image", "image:both", "both"):
        return "image", "both", ""
    if scope == "video":
        return "video", "both", ""
    if scope == WH40K_MODULE:
        return "image", "both", WH40K_MODULE
    if scope.startswith("image:"):
        mode = scope.split(":", 1)[1]
        if mode in MODES:
            return "image", mode, ""
    raise PromptGenError("适用场景只能是静态图、动态图或战锤 40K 模块")


def slot_scope(slot) -> str:
    """槽位在管理页下拉里对应的值，和 parse_scope 互逆。"""
    def field(name, default):
        try:
            value = slot[name]
        except (IndexError, KeyError):
            return default
        return value if value is not None else default

    medium = field("medium", "image")
    module = field("module", "")
    if module:
        return module
    if medium == "video":
        return "video"
    return f"image:{field('mode', 'both') or 'both'}"


def normalize_slot(key: str, label: str, hint: str = "",
                   multi: bool = True, required: bool = False,
                   sort_order: int | None = None, mode: str = "both",
                   medium: str = "image", module: str = "") -> tuple:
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
            normalize_mode(mode), normalize_medium(medium),
            normalize_module(module), sort_order)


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
    传 'i2v' 时只返回动态图槽位；传 'wh40k' 时只返回战锤 40K 模块的槽位；
    留空则全返回（管理页用）。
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

    wanted = (mode or "").strip().lower()
    result = []
    for s in slots:
        medium = s["medium"] if "medium" in s.keys() else "image"
        module = s["module"] if "module" in s.keys() else ""
        if wanted:
            if wanted not in GEN_MODES:
                continue
            # 先比模块和媒介：模块槽位只在自己的页签出现，通用槽位不进模块页签。
            if module != GEN_MODE_MODULE[wanted] or medium != GEN_MODE_MEDIA[wanted]:
                continue
            # 只有静态图的两个页签才继续按 mode 分；动态图和模块页签整体显示。
            if wanted in ("i2i", "t2i") and s["mode"] not in ("both", wanted):
                continue
        item = dict(s)
        item["fragments"] = grouped.get(s["id"], [])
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
                mode: str = "both", medium: str = "image",
                module: str = "") -> int:
    key, label, hint, multi_v, required_v, mode_v, medium_v, module_v, _ = normalize_slot(
        key, label, hint, multi, required, mode=mode, medium=medium, module=module)
    if conn.execute("SELECT id FROM prompt_slots WHERE key = ?", (key,)).fetchone():
        raise PromptGenError(f"槽位标识「{key}」已存在")
    order = conn.execute(
        "SELECT COALESCE(MAX(sort_order), -1) + 1 AS n FROM prompt_slots"
    ).fetchone()["n"]
    cur = conn.execute(
        "INSERT INTO prompt_slots (key, label, hint, multi, required, mode, medium, "
        "module, sort_order, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (key, label, hint, multi_v, required_v, mode_v, medium_v, module_v,
         order, now()),
    )
    return cur.lastrowid


def update_slot(conn, slot_id: int, label: str, hint: str = "",
                multi: bool = True, required: bool = False,
                mode: str = "both", medium: str = "image",
                module: str = "") -> bool:
    if get_slot(conn, slot_id) is None:
        return False
    _, label, hint, multi_v, required_v, mode_v, medium_v, module_v, _ = normalize_slot(
        "placeholder", label, hint, multi, required, mode=mode, medium=medium,
        module=module)
    conn.execute(
        "UPDATE prompt_slots SET label = ?, hint = ?, multi = ?, required = ?, "
        "mode = ?, medium = ?, module = ? WHERE id = ?",
        (label, hint, multi_v, required_v, mode_v, medium_v, module_v, slot_id),
    )
    return True


def delete_slot(conn, slot_id: int) -> bool:
    cur = conn.execute("DELETE FROM prompt_slots WHERE id = ?", (slot_id,))
    return cur.rowcount > 0


def create_fragment(conn, slot_id: int, label: str, text: str, tag: str = "") -> int:
    if get_slot(conn, slot_id) is None:
        raise PromptGenError("槽位不存在")
    label, text = normalize_fragment(label, text)
    tag = (tag or "").strip()
    order = conn.execute(
        "SELECT COALESCE(MAX(sort_order), -1) + 1 AS n FROM prompt_fragments WHERE slot_id = ?",
        (slot_id,),
    ).fetchone()["n"]
    ts = now()
    cur = conn.execute(
        "INSERT INTO prompt_fragments (slot_id, label, text, tag, sort_order, "
        "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (slot_id, label, text, tag, order, ts, ts),
    )
    return cur.lastrowid


def update_fragment(conn, fragment_id: int, label: str, text: str,
                    tag: str | None = None) -> bool:
    """tag 传 None 表示不动原来的归属（管理页表单没提供这个字段时用）。"""
    row = get_fragment(conn, fragment_id)
    if row is None:
        return False
    label, text = normalize_fragment(label, text)
    if tag is None:
        tag = row["tag"] if "tag" in row.keys() else ""
    conn.execute(
        "UPDATE prompt_fragments SET label = ?, text = ?, tag = ?, updated_at = ? "
        "WHERE id = ?",
        (label, text, (tag or "").strip(), now(), fragment_id),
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

    mode 传 'i2i' / 't2i' / 'i2v' / 'wh40k' 时只拼该方式用得上的槽位，避免把文生图专用的
    「角色信息」混进图生图的提示词里，也避免把静态图的构图描述混进动态图，
    以及把通用槽位混进战锤 40K 模块。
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
    # 这里只给一段「基础提示词」：把参考图钉成第一帧、锁住画风颜色、约束人体稳定、
    # 指定 GIF 格式；具体怎么动留一行占位，用户复制后自己补。
    # 不再拆动作选项——用户明确说自己补动作，选项越少越好。
    {
        "key": "v_base", "label": "GIF 基础提示词", "multi": 0, "required": 1,
        "medium": "video",
        "hint": "只有这一段。复制后把【动作描述】那一行换成你想让画面怎么动，例如「眨眼 + 发丝被微风吹动」或「缓慢转身」。",
        "fragments": [
            ("基础提示词（复制后补动作）",
             "基于参考图制作一段循环 GIF 动图。以参考图作为第一帧，第一帧与参考图完全一致。全程保持人物身份、五官、发型、服装、画风、色调和光线不变，只让画面产生下面描述的动作。\n\n【动作描述 · 把这一行替换成你想让画面怎么动】例如：眨眼 + 发丝被微风吹动；或缓慢转身，背景随之变化。\n\n要求：动作清晰可见，不能是静止图，每一帧都要有连续变化。人体结构稳定，骨骼、关节、肌肉的体积和轮廓不变，不出现波浪形变、褶皱流动、局部液化、橡皮般拉伸或边缘蠕动；头发和衣物随动作自然摆动，不整体翻涌。整段画面的色调、白平衡、饱和度、对比度与参考图完全一致，不调色、不加滤镜、不改变光源颜色。\n\n输出为循环 GIF 动图：12 帧每秒，时长 3 秒，尺寸与参考图一致，无音频，循环播放时首尾自然衔接。最终交付物必须是 .gif 文件；完成后检查扩展名是 .gif、文件头是 GIF89a 或 GIF87a，不能是 mp4 容器。不要先导出 mp4 再改名，不要加字幕、水印和背景音乐。"),
        ],
    },
]


# ---------- 战锤 40K 专用模块 ----------
#
# 为什么单独做一套，而不是往通用槽位里加几条战锤片段：
#   * 语序不一样。通用那套是「角色 → 构图 → 动作 → 场景 → 光 → 风格」，
#     战锤要先定「哪个版本的美术」和「哪个阵营」——这两项决定了后面所有描述
#     用词、配色和材质，位置必须最前，不能跟通用槽位混在一起排序。
#   * 词汇不可复用。通用的「风格」是日系赛璐璐、水彩、皮克斯，
#     战锤要的是「1987 初版」「1993 grimdark」「现代官方数字厚涂」这种
#     按年代版本切分的画风，两者放在同一个下拉里只会互相干扰。
#   * 禁止项也不一样。通用禁止项在防「写实毛孔 / 塑料蜡像感」，
#     战锤要防的是「日系萌化 / 糖果色 / 卡通描边」，正好相反。
#
# 版本（edition）是这个模块的轴心：40K 的美术风格按年代分得非常清楚，
# 说「战锤风」模型只会给你一坨通用的暗黑科幻，必须指名是哪一版。
#
# 片段可以写成 (label, text) 或 (label, text, tag)。tag 是「联动归属」：
# 阵营片段标着自己的阵营 key，兵种片段也标着所属阵营，前端只在对应阵营被选中时
# 才显示那些兵种。这样「兽人 + 灵能者」这种根本不存在的组合在界面上就不会出现——
# 兽人有的是怪异小子，灵能者/政委/无畏机甲都是帝国专属叫法。
WH40K_SLOTS = [
    {
        "key": "wh_ref", "label": "参考图用法", "multi": 0, "required": 0,
        "module": WH40K_MODULE,
        "hint": "可选。有参考图就勾一条，告诉模型「图负责什么、你负责改什么」；纯文生图可以跳过。",
        "fragments": [
            ("纯文生图（无参考图）",
             "不使用任何参考图，按下面的文字描述从零绘制，不要照搬任何已有作品的构图或角色。"),
            ("参考图只定角色，装备全部重做",
             "以参考图的人物为基础：保留脸型、五官、发型和体型，把服装、盔甲和装备整体替换成下面描述的设定。"
             "姿势可以微调，构图按新的画面重新设计，不要直接裁切或放大原图。"),
            ("参考图只定画风，构图不动",
             "以参考图为底图，保持它的构图、姿势、机位和光线方向完全不变，只把画风、材质和配色换成下面描述的战锤 40K 风格。"
             "角色的五官和身体比例保持原样，不要重新设计人物。"),
        ],
    },
    {
        "key": "wh_edition", "label": "版本与画风", "multi": 0, "required": 1,
        "module": WH40K_MODULE,
        "hint": "必选，单选。40K 的美术按年代分得很清楚，只写「战锤风」模型会给一坨通用暗黑科幻，必须指名是哪一版。",
        "fragments": [
            ("初版 · Rogue Trader（1987）",
             "1987 年初版《Rogue Trader》时期的插画风格。80 年代科幻杂志插图质感：手绘线稿加喷枪上色，颜色明亮饱和，钴蓝、橙红、品红、柠檬黄直接并置，不做暗调压制。"
             "黑色描边粗细均匀，转折处有钢笔的顿笔。阴影用排线和点状网点表现，放大能看到印刷网点。金属画成高对比的反光块面，干净、不锈。"
             "整体像当年的游戏手册内页插图：纸面泛黄，边缘有轻微套印偏差，画面里常有手写的说明标注。"),
            ("二版 · 经典 grimdark（1993）",
             "1993 年第二版时期的经典 grimdark 插画风格。油画厚涂，笔触粗重，颜色脏而浓：暗红、氧化铁、铜绿、骨白、烟黑。"
             "光源单一且强烈，大面积纯黑压住暗部，只让面部、肩甲和武器边缘亮起来。画面有颗粒、划痕和油污，像被反复翻旧的印刷品。"
             "构图拥挤，前景堆满骷髅、蜡烛、铁链和破损的哥特雕饰。整体是重金属唱片封面的味道：夸张、暴烈、不留余地。"),
            ("三/四版 · Blanchitsu 墨线厚涂（1998–2004）",
             "第三到第四版时期的「Blanchitsu」风格。先用黑墨线把形体勾死，线条毛糙、重复描画、有断笔，再在上面用脏污的厚涂填色。"
             "调色板极度收敛：土黄、暗褐、锈红、灰绿、象牙白，几乎不出现纯饱和色。光影被压成明暗两大块，中间调很少，暗部直接沉进黑色。"
             "人物比例被故意拉长、佝偻，盔甲厚重变形。画面覆盖一层尘土、霉斑和做旧噪点，像一张在战壕里泡过的纸。"),
            ("现代 · 官方数字厚涂（8–10 版）",
             "第八到第十版的官方数字绘画风格。高精度数字厚涂，材质写实：陶瓷装甲有细微的磨砂颗粒和崩边，金属有真实的磨损与划痕，布料有厚度和重量。"
             "强轮廓光把角色从暗背景里剥出来，主光偏暖、补光偏冷。色彩饱和但克制，靠明度对比制造戏剧性。"
             "画面有电影级的景深和空气透视，远景被烟尘压淡。整体干净、锐利，像官方战役书的封面。"),
            ("现代 · 游戏 CG（Space Marine 2 质感）",
             "现代 3A 游戏过场动画的实时渲染质感。PBR 材质全开：动力装甲是哑光陶瓷加金属边条，边缘有大量崩漆和积灰，关节缝隙里塞满油泥。"
             "皮肤有次表面散射，汗水、血污和灰尘真实附着。布料和纯度封印被风扯动，边缘起毛。"
             "体积光穿过烟尘形成清晰光柱，地面有积水和碎石的反射。浅景深，焦点锐利，背景压成柔和光斑。整体像一张 4K 游戏截图。"),
            ("复古 · 白矮星封面（90 年代）",
             "90 年代《白矮星》杂志封面的印刷质感。手绘插画，颜色偏暖偏黄，像被日光晒过。"
             "油墨有颗粒和轻微错版，边缘能看到套印不准的红蓝边。画面中心是一个被强光打亮的英雄形象，四周压暗。"
             "标题区被裁掉，只留画面本身。整体有旧杂志的纸张纤维、折痕和订书钉压痕。"),
        ],
    },
    {
        "key": "wh_faction", "label": "阵营", "multi": 0, "required": 1,
        "module": WH40K_MODULE,
        "hint": "必选，单选。只写配色、纹章、材质和轮廓——武器归「武器与装备」，姿态归「动作与姿态」，人物状态归「战损与细节」，这里不重复。",
        "fragments": [
            ("星际战士 · 极限战士",
             "阵营：极限战士战团。配色是深钴蓝，肩甲、胸鹰和膝甲镶金色包边，肩甲上是白色的欧米伽符号。"
             "材质是哑光陶瓷甲片配抛光金属包边。造型走罗马军团的美学：皮革战裙、月桂冠、鹰徽，头盔是横向红色目镜带加口鼻格栅。",
             "ultramarines"),
            ("星际战士 · 圣血天使",
             "阵营：圣血天使战团。配色是深血红配金色镶边，披风是暗红。纹章是带翅膀的血滴。"
             "材质是精工抛光的甲片，边缘有暗色旧漆。造型华丽而悲怆：头盔是獠牙外露的死亡面具，胸甲上浮雕着天使像。",
             "blood-angels"),
            ("星际战士 · 黑暗天使",
             "阵营：黑暗天使战团。配色是深墨绿，外罩骨白色的袍服和兜帽。纹章是带剑的翼形纹章。"
             "材质是哑光甲片配磨损的粗布。造型是修道院骑士的轮廓：胸口有天使浮雕，腰间挂经卷和香炉，兜帽压得很低。",
             "dark-angels"),
            ("星际战士 · 黑色圣堂",
             "阵营：黑色圣堂战团。配色是纯黑，肩甲是白底黑十字。"
             "材质粗糙哑光，甲片积着灰和干涸的血。造型是狂热的十字军：格栅面罩、破旧的白布披风，甲片边缘挂着锁链和蜡烛。",
             "black-templars"),
            ("星际战士 · 太空野狼",
             "阵营：太空野狼战团。配色是灰蓝，肩甲是黄底黑狼头。"
             "材质是甲片外包着狼皮和兽骨，表面刻满符文。造型是维京蛮族：兽牙、毛皮和铁饰混在一起，头盔带狼吻造型。",
             "space-wolves"),
            ("混沌 · 吞世者",
             "阵营：吞世者战团（恐虐）。配色是血红配黄铜镶边。纹章是恐虐的颅骨符号。"
             "材质是氧化发黑的黄铜配溅满干血的甲片。造型凶悍：头盔上有标志性的兔耳状金属角，甲片边缘挂满颅骨和铁链。",
             "world-eaters"),
            ("混沌 · 死亡守卫",
             "阵营：死亡守卫战团（纳垢）。配色是病态的灰绿和象牙白。纹章是三联的纳垢符号。"
             "材质是布满锈斑、脓疱和溃烂孔洞的甲片，缝隙里长出触须和肠状管状物，表面湿润反光。造型臃肿厚重，头盔的呼吸格栅里渗出绿色雾气。",
             "death-guard"),
            ("混沌 · 千子",
             "阵营：千子军团（奸奇）。配色是深蓝与金色，甲片上布满繁复的埃及风格浮雕和符文。"
             "材质是抛光如新的金属，甲片内部是空的。造型诡异：头盔是尖顶的鸟喙面具，眼睛的位置是两个发光的空洞，身边飘着经卷和蓝色火焰。",
             "thousand-sons"),
            ("混沌 · 帝皇之子",
             "阵营：帝皇之子军团（色孽）。配色是紫、粉与金色。"
             "材质是抛光如镜的甲片，雕满繁复的花纹和兽纹，表面嵌着皮革和尖叫的面孔。造型浮夸：线条夸张外扩，身上挂着乐器状的挂饰。",
             "emperors-children"),
            ("星界军 · 克里格死亡兵团",
             "阵营：克里格死亡兵团。配色是灰蓝的长款风衣配铜扣。"
             "材质是磨破起球的粗布和发暗的铜件。造型是一战堑壕兵：德式钢盔加带圆镜片的防毒面具，看不到任何表情，风衣下摆到小腿。",
             "krieg"),
            ("机械神教",
             "阵营：机械神教。配色是暗红长袍，袍角绣着齿轮和二进制经文。"
             "材质是裸露的金属义肢、油污的关节和反光的镜头。造型高度机械化：兜帽下是发红光的机械眼，背后伸出多节机械触须，身上挂满香炉和齿轮。",
             "mechanicus"),
            ("战斗修女会",
             "阵营：战斗修女会（Adepta Sororitas）。配色是黑底白边的修女服外套暗红色束腰甲片，纹章是金色百合花。"
             "材质是抛光甲片配厚实的布料。造型是哥特圣女：带面罩的修女头巾只露出下巴，白底红边的圣袍，整体是束腰的沙漏形轮廓。",
             "sororitas"),
            ("审判庭",
             "阵营：异端审判庭。配色是黑色长风衣配暗红内衬。纹章是领口的玫瑰形审判官徽记。"
             "材质是磨旧的皮革和发暗的金属扣。造型阴郁修长：高领、长摆，身上挂着锁链、经卷和骷髅装饰。",
             "inquisition"),
            ("兽人",
             "阵营：兽人。配色是粗壮的绿色皮肤配红色或黄色的眼睛。"
             "材质是废铁焊成的甲片，铆钉外露，涂装粗糙掉漆。造型粗野：宽大的下颚和外露的獠牙，肩膀宽厚，身上挂满战利品和牙齿项链。",
             "orks"),
            ("灵族",
             "阵营：灵族。配色是骨白色的灵骨甲配黑、红、金镶边。"
             "材质是线条流畅的甲片，表面有精细的浮雕，胸前嵌着泪滴形的灵魂石。造型瘦长优雅：四肢修长，头盔是光滑的锥形面具，眼睛是狭长的黑色。",
             "aeldari"),
            ("太空死灵",
             "阵营：太空死灵。配色是暗银色的活体金属配绿色能量光带。"
             "材质是冷硬无反光的金属，表面有细密的纹路。造型是机械亡灵：骷髅状的头颅，眼窝里是两个绿色光点，胸口有发光的死灵符文，关节处有悬浮的缝隙。",
             "necrons"),
            ("泰伦虫族",
             "阵营：泰伦虫族。配色是紫红色的甲壳带黑色斑点。"
             "材质是湿润反光的几丁质外骨骼，边缘是骨质的白。造型是生物恐怖：多条肢体末端是骨刃和利爪，头部没有眼睛只有巨大的口器，背部伸出孢子囊和触须。",
             "tyranids"),
        ],
    },
    {
        "key": "wh_unit", "label": "单位与角色", "multi": 0, "required": 0,
        "module": WH40K_MODULE,
        "hint": "单选。这里只列当前阵营的兵种——先在上面选阵营，兽人不会出现「灵能者」，泰伦也不会出现「政委」。",
        "fragments": [
            # 星际战士 · 极限战士
            ("战团连长", "兵种：战团连长。甲片比周围人更华丽，肩甲上有个人纹章，披风和铁光环，头戴带翼的仪式头盔或干脆露头。", "ultramarines"),
            ("终结者", "兵种：终结者。穿着比普通动力甲厚一倍的战术无畏装甲，肩甲巨大外扩，头盔是方正的重型面罩。", "ultramarines"),
            ("智库", "兵种：智库。没有头盔，太阳穴插着金属接口，额头有书页形的纹章，一只手周围有电弧，身边的碎石轻微悬浮。", "ultramarines"),
            ("随军牧师", "兵种：随军牧师。黑色长袍外罩甲片，戴骷髅面具，一手握着权杖，肩上挂着经卷和香炉。", "ultramarines"),
            # 星际战士 · 圣血天使
            ("死亡连战士", "兵种：死亡连战士。没有头盔，头发凌乱，脸上涂着血，眼睛发红，甲片上有抓挠的痕迹。", "blood-angels"),
            ("圣血卫队", "兵种：圣血卫队。镶金的精工甲片，头盔带血滴造型，手持带翼的长戟，披风是深红。", "blood-angels"),
            ("战团连长", "兵种：战团连长。镶金的精工甲片，肩甲上有带翼的血滴纹章，披风和铁光环，头戴金色的死亡面具。", "blood-angels"),
            ("智库", "兵种：智库。没有头盔，皮肤苍白，太阳穴插着金属接口，双手周围有血红色的灵能电弧。", "blood-angels"),
            # 星际战士 · 黑暗天使
            ("死翼骑士", "兵种：死翼骑士。骨白色的终结者装甲，肩甲上是带剑的翼形纹章，甲片外罩白色袍服。", "dark-angels"),
            ("鸦翼骑手", "兵种：鸦翼骑手。黑色轻型甲片，骑着重型摩托，甲片上有羽翼浮雕，风镜推在头盔上。", "dark-angels"),
            ("战团连长", "兵种：战团连长。深墨绿甲片配金色镶边，外罩骨白袍服，肩甲上有带剑的翼形纹章，披着斗篷。", "dark-angels"),
            ("智库", "兵种：智库。深绿甲片，兜帽压得很低，额头有书页形纹章，双手周围有暗绿色的灵能火焰。", "dark-angels"),
            # 星际战士 · 黑色圣堂
            ("十字军兄弟", "兵种：十字军兄弟。标准的黑色甲片，白底黑十字的肩甲，甲片上挂着经卷和蜡烛。", "black-templars"),
            ("剑之兄弟", "兵种：剑之兄弟。双手握着巨大的双刃剑，甲片外罩白色战袍，头盔上是十字形的面罩格栅。", "black-templars"),
            ("元帅", "兵种：元帅。甲片上有金色镶边和大量个人纹章，披着白袍，腰间挂着锁链和圣物。", "black-templars"),
            ("帝皇冠军", "兵种：帝皇冠军。全身黑色甲片配金色浮雕，没有头盔，脸涂成黑色，手持巨大的双手剑。", "black-templars"),
            # 星际战士 · 太空野狼
            ("血爪", "兵种：血爪。年轻的狼战士，甲片轻薄，露出毛茸茸的手臂，头发蓬乱，体格还没长开。", "space-wolves"),
            ("灰猎手", "兵种：灰猎手。标准的灰蓝甲片，肩甲上有狼头纹章，腰间挂着兽牙和毛皮。", "space-wolves"),
            ("狼卫", "兵种：狼卫。甲片外披着巨大的狼皮，头盔带狼吻造型，体格比周围人更壮。", "space-wolves"),
            ("符文祭司", "兵种：符文祭司。甲片上刻满符文，背后挂着兽骨和符文石，双手周围有蓝色的能量。", "space-wolves"),
            # 混沌 · 吞世者
            ("狂战士", "兵种：狂战士。甲片上挂满颅骨，头盔有兔耳状金属角，双手握着链锯斧。", "world-eaters"),
            ("八缚魔", "兵种：八缚魔。比普通战士高出一大截，黄铜甲片上雕着恐虐符文，肩甲上伸出链锯触须。", "world-eaters"),
            ("混沌领主", "兵种：混沌领主。甲片比周围人更厚重，镶着黄铜和骨饰，披着破损的毛皮，头盔上有长角。", "world-eaters"),
            ("恐虐魔", "兵种：恐虐魔。巨大的血肉之躯，皮肤暗红，头上长角，脚是蹄，体型是人的两倍。", "world-eaters"),
            # 混沌 · 死亡守卫
            ("瘟疫战士", "兵种：瘟疫战士。臃肿的甲片，头盔的呼吸格栅里渗着绿雾，一手持枪一手持刀。", "death-guard"),
            ("枯萎领主", "兵种：枯萎领主。甲片极度臃肿，背后伸出烟囱状的排气管，喷着黄绿色的毒雾。", "death-guard"),
            ("腐化者", "兵种：腐化者。半张脸是溃烂的肉，一条手臂变成巨大的镰刀，肚皮下面有蛆虫在动。", "death-guard"),
            ("混沌领主", "兵种：混沌领主。甲片厚重，镶着锈蚀的黄铜，背后拖着一条溃烂的斗篷，头盔上有纳垢的三联符号。", "death-guard"),
            # 混沌 · 千子
            ("红字战士", "兵种：红字战士。甲片内部是空的，头盔的眼窝里是蓝色的光，动作僵硬，像被线牵着的木偶。", "thousand-sons"),
            ("巫师", "兵种：巫师。尖顶的鸟喙面具，甲片上镶满符文，双手周围有蓝色的魔法火焰，身边飘着经卷。", "thousand-sons"),
            ("圣甲虫终结者", "兵种：圣甲虫终结者。厚重的蓝金终结者甲片，肩甲上是圣甲虫纹章，手持双联爆弹枪。", "thousand-sons"),
            ("恶魔王子", "兵种：恶魔王子。比战士高两倍，甲片和肉体长在一起，背后长出翅膀，头上是长角。", "thousand-sons"),
            # 混沌 · 帝皇之子
            ("噪音战士", "兵种：噪音战士。甲片上嵌着扩音器和管风琴状的武器，头盔是一张尖叫的金属脸。", "emperors-children"),
            ("完美战士", "兵种：完美战士。甲片抛光如镜，线条浮夸，手持细长的剑，姿态带着舞蹈的节奏。", "emperors-children"),
            ("混沌领主", "兵种：混沌领主。甲片上是紫色和金色的浮雕，披着兽皮，头顶长出一对弯曲的角。", "emperors-children"),
            ("恶魔姬", "兵种：恶魔姬。巨大的蟹钳状手臂，一对翅膀，蛇一样的尾巴，皮肤是紫粉色。", "emperors-children"),
            # 星界军 · 克里格
            ("步兵", "兵种：克里格步兵。灰蓝风衣，防毒面具，背着工兵铲，站姿笔直。", "krieg"),
            ("工兵", "兵种：克里格工兵。风衣外挂着炸药包和工具，背着掘壕工具，面具上结着泥。", "krieg"),
            ("死亡骑士", "兵种：死亡骑士。骑着半机械的战马，风衣下摆被风扯起，防毒面具上结着霜。", "krieg"),
            ("政委", "兵种：政委。黑色长风衣，高领，军帽，胸前一排勋章，站姿笔直。", "krieg"),
            # 机械神教
            ("护教军游骑兵", "兵种：护教军游骑兵。细长的机械腿，红袍，头盔是一个长条形的单眼镜头。", "mechanicus"),
            ("铁甲兵", "兵种：铁甲兵。上半身是厚重的机械躯干，下半身是履带或粗腿，手臂就是重武器。", "mechanicus"),
            ("技术神甫", "兵种：技术神甫。红袍，兜帽下是发红光的机械眼，背后伸出多条机械触须，挂着香炉和伺服骷髅。", "mechanicus"),
            ("卡斯特兰机器人", "兵种：卡斯特兰机器人。人形机械，方正的躯干，双手是旋转机枪，头部是低矮的传感器条。", "mechanicus"),
            # 战斗修女
            ("战斗修女", "兵种：战斗修女。束腰甲片，修女头巾，腰间挂着链锯剑和爆弹手枪，肩上披着圣袍。", "sororitas"),
            ("塞拉芬", "兵种：塞拉芬。背着机械翅膀，甲片轻薄，双手各持一把手枪，悬停在空中。", "sororitas"),
            ("赎罪修女", "兵种：赎罪修女。穿着破烂的白袍，身上缠着锁链，没有头盔，手里握着巨大的链锯剑。", "sororitas"),
            ("修女长", "兵种：修女长。甲片上有金色镶边和百合花纹章，披着长袍，手持权杖。", "sororitas"),
            # 审判庭
            ("审判官", "兵种：审判官。黑色长风衣，领口别着玫瑰形徽记，身边跟着随从。", "inquisition"),
            ("暴风兵", "兵种：暴风兵。全身覆盖甲片，头盔是封闭的，站姿整齐。", "inquisition"),
            ("刺客", "兵种：刺客。贴身的紧身衣，脸上是半截面具，动作无声。", "inquisition"),
            ("苦修者", "兵种：苦修者。赤膊，身上缠着锁链和悔罪的铁钩，表情狂热。", "inquisition"),
            # 兽人
            ("小子", "兵种：兽人小子。粗壮的绿色身躯，废铁甲片，姿态松垮。", "orks"),
            ("老大", "兵种：兽人老大。比小子高一头，甲片更厚，背后插着旗杆。", "orks"),
            ("怪异小子", "兵种：怪异小子。眼睛发绿光，脑袋上插着金属线圈，头顶有绿色的能量在噼啪作响。", "orks"),
            ("技师小子", "兵种：技师小子。背着巨大的工具包，戴着护目镜，一条手臂是机械义肢，身边跟着小型的机械仆从。", "orks"),
            # 灵族
            ("守护者", "兵种：灵族守护者。瘦长的身形，锥形头盔，甲片线条流畅。", "aeldari"),
            ("战神", "兵种：灵族战神。甲片上是战神的嚎叫面具，手持剑和手枪。", "aeldari"),
            ("女巫", "兵种：灵族女巫。长袍，锥形头盔，额头有灵魂石，双手周围有蓝色的灵能火焰。", "aeldari"),
            ("幽冥守卫", "兵种：幽冥守卫。高大的骨白色构装体，头部是光滑的面具，动作缓慢。", "aeldari"),
            # 太空死灵
            ("战士", "兵种：死灵战士。瘦削的金属骨架，眼窝里是绿光，动作僵硬。", "necrons"),
            ("不朽者", "兵种：不朽者。比战士更厚重，甲片上有绿色能量带。", "necrons"),
            ("霸主", "兵种：死灵霸主。高大的金属身躯，披着破损的斗篷，头戴高冠。", "necrons"),
            ("破坏者", "兵种：死灵破坏者。下半身是悬浮平台，上半身是人形，手臂就是重型武器。", "necrons"),
            # 泰伦虫族
            ("兵虫", "兵种：泰伦兵虫。四足或六足的虫形，骨刃状的肢体，没有眼睛，只有口器。", "tyranids"),
            ("基因窃取者", "兵种：基因窃取者。佝偻的人形，紫色的甲壳，额头有凸起，手臂末端是利爪。", "tyranids"),
            ("刽子手", "兵种：泰伦刽子手。巨大的四足巨兽，背甲厚重，头部是骨质的撞角，前肢是巨镰。", "tyranids"),
            ("虫群暴君", "兵种：虫群暴君。带翅膀的巨型虫族，六条肢体，尾巴末端是骨刺，身上有孢子囊。", "tyranids"),
        ],
    },
    {
        "key": "wh_gear", "label": "武器与装备", "multi": 1, "required": 0,
        "module": WH40K_MODULE,
        "hint": "可多选，但一次挑 1–2 件主武器就够，再多模型会把它们糊成一坨。",
        "fragments": [
            ("爆弹枪", "武器：爆弹枪。方形厚重的枪身，枪管粗短，侧面有弹匣和鹰徽浮雕，枪口有使用过的积碳。"),
            ("链锯剑", "武器：链锯剑。剑身是一排转动的锯齿，齿缝里卡着血和碎骨，剑柄缠着皮革，护手上有战团纹章。"),
            ("动力拳套", "武器：动力拳套。比头还大的金属拳头，指节有能量场发出的蓝色电弧，表面有撞击留下的凹痕。"),
            ("雷神锤", "武器：雷神锤。方形的锤头布满符文，锤面有能量放电的裂纹，握柄末端挂着锁链。"),
            ("等离子枪", "武器：等离子枪。枪身有发光的线圈和散热片，枪口聚着一团蓝白色的等离子体，周围的空气在扭曲。"),
            ("火焰喷射器", "武器：火焰喷射器。粗大的喷嘴，背上背着燃料罐，罐体上有压力表和警告标记，喷嘴边缘被烧黑。"),
            ("狙击步枪", "武器：长管狙击步枪。枪身细长，配高倍瞄准镜和两脚架，枪管有消焰器，镜片反着冷光。"),
            ("纯度封印", "装备：纯度封印。红色蜡封上压着骷髅或鹰徽，下面垂着写满祷文的羊皮纸条，纸条边缘卷曲发黄。"),
            ("铁光环", "装备：铁光环。头盔后方悬着一圈金属光环，光环上有细密的浮雕，边缘发着微弱的金光。"),
            ("伺服骷髅", "装备：伺服骷髅。一颗装在反重力装置上的骷髅头，眼窝里是红色的光点，下颌骨微微开合。"),
            ("机械触须", "装备：机械触须。从背后伸出的多节金属触手，末端是钳子、钻头和镜头，关节处有油污。"),
            ("战团旗帜", "装备：战团旗帜。破损的布面，边缘烧焦，旗面上是手绘的战团纹章和战斗荣誉，旗杆顶端是鹰徽。"),
            ("锁链与蜡烛", "装备：铁链和蜡烛。粗铁链缠在手腕和武器上，链子上挂着点燃的蜡烛，蜡油滴在盔甲上凝成白痕。"),
            ("头盔与面罩", "装备：头盔。格栅状的面罩，横向的目镜带，侧面有通讯器和呼吸管，表面有划痕和凹痕。"),
        ],
    },
    {
        "key": "wh_scene", "label": "战场场景", "multi": 0, "required": 0,
        "module": WH40K_MODULE,
        "hint": "单选。40K 的场景几乎都是「人祸现场」，别选干净漂亮的风景。",
        "fragments": [
            ("巢都底层", "场景：巢都底层。两侧是生锈的管道和堆积的垃圾，头顶是看不到顶的楼层，唯一的照明是闪烁的黄色灯管和远处的火光。地面有污水和油渍。"),
            ("铸造世界", "场景：铸造世界。巨大的厂房里排列着望不到头的机械臂和熔炉，橙色的钢水在沟槽里流动，空气里全是火星和黑烟。"),
            ("哥特教堂废墟", "场景：哥特教堂废墟。坍塌的尖拱和彩色玻璃碎片散落一地，断裂的圣像倒在瓦砾里，彩色玻璃窗的光斜射进来。"),
            ("堑壕", "场景：泥泞的堑壕。齐腰深的泥水，木板的栈道，铁丝网和沙袋，远处是烧毁的坦克和冒烟的弹坑。天空是灰绿色的。"),
            ("战舰内部", "场景：太空战舰内部。狭长的金属走廊，两侧是管道和舱门，红色的警报灯在闪烁，地板是防滑的金属格栅。"),
            ("亚空间裂隙", "场景：亚空间的裂隙。现实空间被撕开一道口子，里面是翻涌的紫色和粉色能量，周围的空间扭曲，漂浮着碎石和残骸。"),
            ("死亡世界荒野", "场景：死亡世界的荒野。龟裂的黑色岩地，远处是喷发的火山和闪电，天空是暗红色，空气里飘着灰烬。"),
            ("巢都尖塔", "场景：巢都尖塔的顶端。脚下是望不到底的深渊和层层叠叠的建筑，头顶是污染的天空和穿梭的飞行器，风很大。"),
            ("轨道空降", "场景：轨道空降。从高空俯瞰战场，登陆舱拖着火焰尾迹穿过云层，地面上是密集的爆炸闪光和防空炮火。"),
            ("冰原", "场景：冰原战场。齐膝的积雪，冰裂缝，被冻住的尸体和装备，风雪遮蔽了视线，能见度很低。"),
            ("废墟城市", "场景：被摧毁的城市。倒塌的楼房，扭曲的钢筋，烧毁的车辆，街上散落着瓦砾和尸体，远处有火光和浓烟。"),
            ("献祭祭坛", "场景：献祭祭坛。八边形的石台，四周刻着血槽和符文，地面用血画着巨大的符号，周围点着成排的蜡烛和火盆。"),
            ("阅兵广场", "场景：阅兵广场。巨大的广场上整齐排列着成千上万的士兵，高台上是悬挂的巨幅旗帜和鹰徽雕像，探照灯扫过人群。"),
            ("地下墓穴", "场景：地下墓穴。两侧墙壁嵌满人类的头骨，狭长的通道，地面是湿滑的石头，尽头有一点微弱的烛光。"),
        ],
    },
    {
        "key": "wh_frame", "label": "构图与镜头", "multi": 0, "required": 0,
        "module": WH40K_MODULE,
        "hint": "单选。40K 的官方图几乎都是低机位仰拍的英雄构图，想还原那种压迫感就选第一项。",
        "fragments": [
            ("英雄式低角度", "构图：极低机位仰拍，人物占据画面中央三分之二，盔甲的下缘压住画面底部，背景的天空或穹顶向上收拢，制造压迫感。24mm，f/2.8。"),
            ("半身特写", "构图：腰部以上的半身像，人物占画面 85%，脸和胸甲是视觉中心，背景压暗虚化。85mm，f/1.4。"),
            ("头盔特写", "构图：极近的面部特写，头盔占满画面，只露到肩甲，能看到面罩上的每一道划痕和反光。100mm 微距，f/2.0。"),
            ("全身像", "构图：全身像，从头顶到靴底完整入画，人物占画面高度 90%，站姿稳定，背景留出环境信息。50mm，f/4。"),
            ("群像", "构图：多人群像，前后错落站成一片，主角在最前方略偏一侧，其余人物依次退入背景的烟尘里。35mm，f/4。"),
            ("背影眺望", "构图：从背后拍摄，人物站在高处背对镜头，披风被风吹起，远处是燃烧的战场全景。人物占画面下方三分之一。"),
            ("过肩", "构图：过肩镜头，前景是虚化的肩甲和武器，焦点落在远处的敌人或目标上。85mm，f/1.8。"),
            ("俯拍", "构图：高机位俯拍，从上方斜向下看，人物在画面里显得渺小，地面上的血污和弹坑清晰可见。24mm，f/5.6。"),
            ("横向史诗", "构图：横向 21:9 的电影宽幅，人物偏在画面一侧，另一侧留给广阔的战场和天空，形成强烈的留白。"),
            ("仰视压迫", "构图：从敌人视角仰视，人物的轮廓占据画面上方，武器指向镜头，背景是爆炸的光。20mm，f/2.8。"),
        ],
    },
    {
        "key": "wh_action", "label": "动作与姿态", "multi": 1, "required": 0,
        "module": WH40K_MODULE,
        "hint": "可多选，但一条提示词只放一个主动作，两个动作叠在一起模型会画成半蹲不蹲的怪姿势。",
        "fragments": [
            ("举枪瞄准", "动作：双手举枪抵肩瞄准，头部微微侧倾贴住枪托，一只眼闭着，手指搭在扳机上，身体重心前压。"),
            ("冲锋", "动作：向前冲锋，一只脚离地，身体前倾，武器横在身前，披风和纯度封印被速度扯向身后。"),
            ("单膝跪地装弹", "动作：单膝跪地，一手撑地，另一手把新弹匣推进枪身，低头看着武器，肩甲上落满灰尘。"),
            ("挥链锯剑", "动作：双手高举链锯剑向下劈砍，锯齿高速转动甩出火花和血，身体因为发力而扭转，另一只手保持平衡。"),
            ("站在尸堆上", "动作：站在堆积的尸体和残骸上，武器垂在身侧，低头俯视，姿态疲惫但胜利。"),
            ("仰望天空", "动作：仰头看向天空，头盔摘下夹在臂弯里，风吹动头发和披风，脸上是复杂的表情。"),
            ("举旗", "动作：单手把战旗高高举起，旗面在风里展开，另一只手握拳贴在胸前，站姿笔直。"),
            ("格挡", "动作：横举武器格挡，身体后仰，脚下在泥地里滑出痕迹，火花在武器接触点上炸开。"),
            ("静立警戒", "动作：静止站立，武器斜持在身前，头微微转向一侧，像在听什么，姿态放松但随时能出手。"),
            ("倒地挣扎", "动作：倒在地上，一只手撑着向前爬，另一只手还握着断掉的武器，身后拖出一道血痕。"),
            ("祈祷", "动作：单膝跪地，双手握住武器拄在身前，低头闭眼，额头抵在手背上，像在祈祷。"),
            ("摘下头盔", "动作：双手把头盔从头上摘下，露出汗湿的头发和疲惫的脸，眼睛直视镜头。"),
        ],
    },
    {
        "key": "wh_light", "label": "光与氛围", "multi": 1, "required": 0,
        "module": WH40K_MODULE,
        "hint": "可多选，通常「主光 + 一个氛围项」就够。40K 的光比很大，别把画面照亮。",
        "fragments": [
            ("硝烟与火星", "氛围：空气里全是硝烟和飘浮的火星，光束穿过烟尘形成清晰的光柱，画面有颗粒感。"),
            ("冷月 + 火光", "氛围：冷蓝色的月光从上方压下来，暖橙色的火光从画面下方舔上来，冷暖在人物身上对撞。"),
            ("爆炸逆光", "氛围：背后有爆炸，强光把人物的轮廓烧成剪影，边缘有橙红色的轮廓光，正面只靠反射补光。"),
            ("彩色玻璃光", "氛围：彩色玻璃窗的光斜射进来，在人物和地面上投下红蓝金三色的光斑，空气中有浮尘。"),
            ("亚空间紫光", "氛围：紫色的亚空间能量从裂缝里溢出来，照亮人物的一侧，颜色不自然地饱和，暗部偏品红。"),
            ("探照灯", "氛围：一道强烈的白色探照灯从高处扫下来，人物被光柱切过，其余部分沉在黑里。"),
            ("熔炉橙光", "氛围：铸造世界的熔炉把整个环境染成橙红色，钢水的高光在盔甲上流动，阴影里全是黑烟。"),
            ("阴天散射光", "氛围：阴天的散射光，光线均匀平淡，没有明显方向，颜色偏灰绿，像永远见不到太阳。"),
            ("顶光压迫", "氛围：光从正上方垂直落下，眼窝和面罩下形成深黑的阴影，肩甲的高光很硬，气氛压抑。"),
            ("烛光", "氛围：唯一的照明是成排的蜡烛，暖黄色的光在盔甲上跳动，暗部深不见底。"),
            ("绿色荧光", "氛围：死灵的绿色能量光从下方照亮，冷绿的光把画面压成单色，人物像被从墓里挖出来。"),
            ("过曝白光", "氛围：过曝的白色强光，画面被压成高调，细节被光吃掉一部分，像核爆的瞬间。"),
        ],
    },
    {
        "key": "wh_detail", "label": "战损与细节", "multi": 1, "required": 0,
        "module": WH40K_MODULE,
        "hint": "可多选，一次加 2–3 条。战锤的可信度全在这些脏东西上——干净的盔甲一看就是假的。",
        "fragments": [
            ("战损划痕", "细节：盔甲表面布满划痕、崩漆和凹坑，边缘的金属露出底层的银色。"),
            ("血迹", "细节：盔甲和武器上有干涸的暗红色血迹，顺着甲片的缝隙往下淌，已经氧化发黑。"),
            ("泥浆", "细节：靴子、小腿和武器下缘糊着厚厚的泥浆，泥点溅到膝盖以上。"),
            ("雨", "细节：正在下雨，雨水顺着盔甲的弧面流下，肩甲和头盔上有水珠，地面有积水倒影。"),
            ("灰尘", "细节：空气里飘着细灰，盔甲上落了一层薄灰，光线下能看到灰尘的颗粒。"),
            ("呼吸雾气", "细节：呼吸从面罩的格栅里喷出白雾，在冷空气里散开。"),
            ("纯度封印飘动", "细节：红蜡封印和羊皮纸条被风吹得翻动，纸条边缘卷曲、发黄、有烧焦的痕迹。"),
            ("皮肤质感", "细节：露出的皮肤有真实的毛孔、汗水和污垢，伤口边缘翻卷，结着暗色的血痂。"),
            ("金属反光", "细节：金属件有真实的粗糙度和环境反射，抛光的部分能照出周围环境，哑光的部分只吃光不反射。"),
            ("眼睛", "细节：眼睛里有清晰的高光点，虹膜有层次，眼白有细微的血丝。"),
        ],
    },
    {
        "key": "wh_negative", "label": "禁止项", "multi": 1, "required": 0,
        "module": WH40K_MODULE,
        "hint": "可多选。「通用禁止」建议每次都勾——模型默认会往日系萌化和糖果色上跑，跟 40K 正好相反。",
        "fragments": [
            ("通用禁止",
             "不要出现：日系动漫脸、萌化、Q 版、大眼萌、圆润的塑料感、糖果色、明亮的粉彩、卡通描边、平滑的 3D 卡通渲染。"),
            ("结构禁止",
             "不要出现：多余的手指、扭曲的肢体、错误的关节、比例失调、武器结构错乱、盔甲穿模、两个头。"),
            ("文字禁止",
             "不要出现：可读的文字、乱码字母、水印、logo、签名、边框、拼贴、分屏。"),
            ("风格禁止",
             "不要出现：写实照片、真实人脸特写、现代时装、当代城市、日系校园、赛博朋克霓虹。"),
            ("构图禁止",
             "不要出现：呆板的正面证件照构图、人物居中对称、空白背景、影棚白底。"),
            ("内容边界",
             "不要出现：露骨的性描写、裸露的生殖器，以及对未成年角色的任何暴力或性化描绘。"),
        ],
    },
]

# 战锤 40K 模块是独立的一套槽位，追加在通用槽位之后：seed 时它们的 sort_order
# 排在最后，页面上又只在「战锤 40K」页签里出现，不影响通用槽位的语序。
DEFAULT_SLOTS += WH40K_SLOTS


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
            "SELECT id, mode, medium, module FROM prompt_slots WHERE key = ?",
            (spec["key"],),
        ).fetchone()
        if exists:
            # 槽位已存在时只同步归属（mode / medium / module）：示例库里改过归属的，
            # 升级后要跟着变，但 label/hint/片段一律不动，避免冲掉用户的改动。
            want_mode = spec.get("mode", "both")
            want_medium = spec.get("medium", "image")
            want_module = spec.get("module", "")
            keys = exists.keys()
            cur_medium = exists["medium"] if "medium" in keys else "image"
            cur_module = exists["module"] if "module" in keys else ""
            if (exists["mode"] != want_mode or cur_medium != want_medium
                    or cur_module != want_module):
                conn.execute(
                    "UPDATE prompt_slots SET mode = ?, medium = ?, module = ? WHERE id = ?",
                    (want_mode, want_medium, want_module, exists["id"]),
                )
                updated_slots += 1
            continue
        slot_id = create_slot(
            conn, spec["key"], spec["label"], spec.get("hint", ""),
            multi=bool(spec.get("multi", 1)), required=bool(spec.get("required", 0)),
            mode=spec.get("mode", "both"), medium=spec.get("medium", "image"),
            module=spec.get("module", ""),
        )
        added_slots += 1
        for item in spec.get("fragments", []):
            create_fragment(conn, slot_id, *_fragment_parts(item))
            added_fragments += 1
    # 整套示例库已经包含当前版本的动态图 / 战锤槽位，记下版本号，启动时不用再替换。
    for key, version in ((VIDEO_VERSION_KEY, VIDEO_VERSION),
                         (WH40K_VERSION_KEY, WH40K_VERSION)):
        conn.execute(
            "INSERT OR REPLACE INTO app_settings (key, value) VALUES (?, ?)",
            (key, str(version)),
        )
    return {"slots": added_slots, "fragments": added_fragments,
            "updated": updated_slots, "reset": bool(reset)}


VIDEO_VERSION_KEY = "promptgen_video_version"
# 动态图示例库的版本号。改了动态图槽位的内容就 +1：启动时发现库里版本落后，
# 会把示例动态图槽位整体换成新内容。
VIDEO_VERSION = 6
# 早期版本的示例动态图槽位，升级到「单段基础提示词」时一并删掉。
# 只删这些已知 key，用户自己新建的其它 video 槽位不受影响。
VIDEO_LEGACY_KEYS = ("v_ref", "v_mode", "v_micro", "v_amplitude",
                     "v_camera", "v_grade", "v_env", "v_physics",
                     "v_motion_type", "v_motion", "v_pace",
                     "v_stability", "v_negative", "v_output")

WH40K_VERSION_KEY = "promptgen_wh40k_version"
# 战锤 40K 示例库的版本号。改了模块里的槽位内容就 +1：启动时发现库里版本落后，
# 会把示例模块槽位整体换成新内容。
#   v1：11 个槽位，阵营 17 个，兵种混在一张通用清单里（帝国视角，跨阵营会冲突）。
#   v2：兵种改成按阵营联动，每个阵营 4 个兵种；阵营片段只留配色 / 纹章 / 材质 / 造型。
#   v3：阵营「战斗修女」改名「战斗修女会」——组织名和基层兵种名撞了，看着像重复。
WH40K_VERSION = 3
# 早期版本里没有的战锤槽位 key。目前是第一版，留空占位，以后改版往这里加。
WH40K_LEGACY_KEYS = ()


def _fragment_parts(item) -> tuple:
    """示例库里的片段可以写成 (label, text) 或 (label, text, tag)。"""
    if len(item) >= 3:
        return item[0], item[1], item[2]
    return item[0], item[1], ""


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
        module=spec.get("module", ""),
    )
    for item in spec.get("fragments", []):
        create_fragment(conn, slot_id, *_fragment_parts(item))


def _sync_defaults(conn, *, version_key: str, version: int, legacy_keys,
                   match) -> int:
    """把某一组示例槽位同步到当前版本。

    match(spec) 挑出属于这一组的示例槽位；只在库里的版本落后时执行，每次升级
    会把这一组的示例槽位整体换成新内容（用户自己新建的同组槽位不受影响）。
    版本号记在 app_settings，换完就不再重复执行，用户之后删改也不会被覆盖。
    """
    row = conn.execute(
        "SELECT value FROM app_settings WHERE key = ?", (version_key,)
    ).fetchone()
    try:
        current = int(row["value"]) if row else 0
    except (TypeError, ValueError):
        current = 0
    if current >= version:
        return 0
    # 全新的库不在这里补：用户还没点过「载入示例模块库」，只塞一组会让其它页签
    # 全空，而且页面因为「已有槽位」不再显示载入按钮。等 seed_defaults
    # 一次性灌全套即可（它会把版本号一起写上）。
    if conn.execute("SELECT COUNT(*) AS c FROM prompt_slots").fetchone()["c"] == 0:
        return 0

    # 先清掉上一版遗留的槽位，否则它们会和新版并排显示。
    for key in legacy_keys:
        old = conn.execute(
            "SELECT id FROM prompt_slots WHERE key = ?", (key,)
        ).fetchone()
        if old:
            conn.execute("DELETE FROM prompt_fragments WHERE slot_id = ?", (old["id"],))
            conn.execute("DELETE FROM prompt_slots WHERE id = ?", (old["id"],))

    count = 0
    for spec in DEFAULT_SLOTS:
        if not match(spec):
            continue
        _replace_slot(conn, spec)
        count += 1

    conn.execute(
        "INSERT OR REPLACE INTO app_settings (key, value) VALUES (?, ?)",
        (version_key, str(version)),
    )
    return count


def sync_video_defaults(conn) -> int:
    """把示例动态图槽位同步到当前版本（VIDEO_VERSION）。"""
    return _sync_defaults(
        conn, version_key=VIDEO_VERSION_KEY, version=VIDEO_VERSION,
        legacy_keys=VIDEO_LEGACY_KEYS,
        match=lambda spec: spec.get("medium") == "video",
    )


def sync_wh40k_defaults(conn) -> int:
    """把战锤 40K 示例槽位同步到当前版本（WH40K_VERSION）。

    第一次启动时老库里还没有这个模块，版本号缺失按 0 算，于是整组灌进去；
    之后只有内容改版（版本号 +1）才会再动它。
    """
    return _sync_defaults(
        conn, version_key=WH40K_VERSION_KEY, version=WH40K_VERSION,
        legacy_keys=WH40K_LEGACY_KEYS,
        match=lambda spec: spec.get("module") == WH40K_MODULE,
    )
