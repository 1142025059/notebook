"""语音播报：把一段段文本合成 mp3，供「参考答案」朗读用。

为什么要放服务端（而不是全靠浏览器）：
浏览器自带的 speechSynthesis 音色由用户系统决定——Windows 上的 Chrome 只有
慧慧那种机械音，微软的自然音（晓晓那批）只有 Edge 能拿到。一旦要把笔记发给
别人看，音质就变成了不可控变量。服务端合成 mp3 则与浏览器无关，谁听都一样。

两条路子：
- edge（默认）：调 edge-tts，微软 Edge「大声朗读」的非官方客户端。免费、14 个
  中文音色、与 Edge 浏览器里听到的完全一致。缺点是微软没对它做过任何承诺，
  可能限流或改协议，所以前端在服务端失败时会自动回落到浏览器语音。
- browser：前端直接用 speechSynthesis，零成本零依赖，音色跟着系统走。

这里只负责「文本 → mp3 文件」。切句和 Markdown 清洗都在前端做——两条引擎必须
共用同一份句子队列，进度、跳句、高亮才对得上。
"""

import asyncio
import hashlib
import json
import struct
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import usage as usage_log

BASE_DIR = Path(__file__).resolve().parent.parent.parent
CACHE_DIR = BASE_DIR / "data" / "tts"

# 单段上限：edge-tts 单次能吃很长，但分段才有「第一段合成完就能开播」的效果，
# 也让缓存粒度更细（改一句话只重合成一段）。超过这个长度在 enter 处再切。
SEGMENT_LIMIT = 300
SEGMENT_HARD_LIMIT = 600

# 设置存 app_settings（一行 JSON）。engine=auto 表示优先服务端、失败回落浏览器。
SETTINGS_KEY = "tts_settings"
DEFAULT_SETTINGS = {
    "engine": "auto",          # auto | edge | qwen | browser
    "edge_voice": "zh-CN-XiaoxiaoNeural",
    "edge_rate": "+0%",        # edge-tts 的语速格式，如 -20% / +15%
    "read_question": 0,        # 是否把题干一起念（0/1）
    # qwen3-tts-flash 走 DashScope 原生接口，按字符计费；连接信息引用「全局配置」
    "qwen_provider_id": "",    # ai_providers.id
    "qwen_model": "qwen3-tts-flash",
    "qwen_voice": "Cherry",
}

ENGINE_LABELS = {
    "auto": "自动（服务端优先）",
    "edge": "服务端 · edge-tts（免费）",
    "qwen": "服务端 · qwen3-tts（按字符计费）",
    "browser": "浏览器自带",
}

# 哪些引擎由服务端合成：只有它们才有真实音频文件、可拖动
SERVER_ENGINES = ("edge", "qwen")

# edge-tts 的中文音色。名称与 Edge 浏览器「朗读」菜单里看到的一致，
# 官方音色表会更新，这里只收普通话 + 方言 + 粤语/台湾的常用项，
# 手填其他 ShortName 也能用（后端不校验白名单，只做展示）。
#
# 注意：**只有 Edge 朗读白名单里的音色能合成**。实测 zh-CN-XiaohanNeural /
# Xiaorui / Xiaoyan / Xiaomeng / Xiaoqiu / Xiaozhen / Xiaochen 这些 Azure 音色
# 会直接 ConnectionClosedBeforeAudio（服务端不给音频），不要以为写个名字就能用。
# 晓萱（Xiaoxuan）是少数额外可用的，也是这批里唯一偏成熟的普通话女声。
EDGE_VOICES = [
    {"id": "zh-CN-XiaoxiaoNeural", "name": "晓晓", "gender": "女", "tag": "普通话 · 默认"},
    {"id": "zh-CN-XiaoxuanNeural", "name": "晓萱", "gender": "女", "tag": "普通话 · 成熟"},
    {"id": "zh-CN-XiaoyiNeural", "name": "晓伊", "gender": "女", "tag": "普通话 · 年轻"},
    {"id": "zh-CN-YunxiNeural", "name": "云希", "gender": "男", "tag": "普通话 · 口播"},
    {"id": "zh-CN-YunyangNeural", "name": "云扬", "gender": "男", "tag": "普通话 · 播报"},
    {"id": "zh-CN-YunjianNeural", "name": "云健", "gender": "男", "tag": "普通话 · 低沉"},
    {"id": "zh-CN-YunxiaNeural", "name": "云夏", "gender": "男", "tag": "普通话 · 少年"},
    {"id": "zh-CN-liaoning-XiaobeiNeural", "name": "晓北", "gender": "女", "tag": "东北话"},
    {"id": "zh-CN-shaanxi-XiaoniNeural", "name": "晓妮", "gender": "女", "tag": "陕西话"},
    {"id": "zh-HK-HiuGaaiNeural", "name": "曉佳", "gender": "女", "tag": "粤语"},
    {"id": "zh-HK-HiuMaanNeural", "name": "曉曼", "gender": "女", "tag": "粤语"},
    {"id": "zh-HK-WanLungNeural", "name": "雲龍", "gender": "男", "tag": "粤语"},
    {"id": "zh-TW-HsiaoChenNeural", "name": "曉臻", "gender": "女", "tag": "台湾国语"},
    {"id": "zh-TW-HsiaoYuNeural", "name": "曉雨", "gender": "女", "tag": "台湾国语"},
    {"id": "zh-TW-YunJheNeural", "name": "雲哲", "gender": "男", "tag": "台湾国语"},
]

VOICE_IDS = {v["id"] for v in EDGE_VOICES}

# qwen3-tts-flash 的音色：官方音色列表（2026-11 版）全量导入，名字与描述照官方写。
# 每组第一项是它自己的分组标签，配置页按这个分 optgroup。
QWEN_VOICES = [
    # —— 普通话 · 女 ——
    {"id": "Cherry", "name": "芊悦", "gender": "女", "lang": "普通话", "desc": "阳光积极、亲切自然小姐姐"},
    {"id": "Serena", "name": "苏瑶", "gender": "女", "lang": "普通话", "desc": "温柔小姐姐"},
    {"id": "Katerina", "name": "卡捷琳娜", "gender": "女", "lang": "普通话", "desc": "御姐音色，韵律回味十足"},
    {"id": "Maia", "name": "四月", "gender": "女", "lang": "普通话", "desc": "知性与温柔的碰撞"},
    {"id": "Chelsie", "name": "千雪", "gender": "女", "lang": "普通话", "desc": "二次元虚拟女友"},
    {"id": "Momo", "name": "茉兔", "gender": "女", "lang": "普通话", "desc": "撒娇搞怪，逗你开心"},
    {"id": "Vivian", "name": "十三", "gender": "女", "lang": "普通话", "desc": "拽拽的、可爱的小暴躁"},
    {"id": "Bella", "name": "萌宝", "gender": "女", "lang": "普通话", "desc": "喝酒不打醉拳的小萝莉"},
    {"id": "Jennifer", "name": "詹妮弗", "gender": "女", "lang": "普通话", "desc": "品牌级、电影质感般美语女声"},
    {"id": "Mia", "name": "乖小妹", "gender": "女", "lang": "普通话", "desc": "温顺如春水，乖巧如初雪"},
    {"id": "Bellona", "name": "燕铮莺", "gender": "女", "lang": "普通话", "desc": "声音洪亮、吐字清晰，字正腔圆"},
    {"id": "Bunny", "name": "萌小姬", "gender": "女", "lang": "普通话", "desc": "萌属性爆棚的小萝莉"},
    {"id": "Elias", "name": "墨讲师", "gender": "女", "lang": "普通话", "desc": "学科严谨又善讲，适合讲课"},
    {"id": "Nini", "name": "邻家妹妹", "gender": "女", "lang": "普通话", "desc": "又软又黏的甜妹音"},
    {"id": "Seren", "name": "小婉", "gender": "女", "lang": "普通话", "desc": "温和舒缓，适合助眠"},
    {"id": "Stella", "name": "少女阿月", "gender": "女", "lang": "普通话", "desc": "甜到发腻的迷糊少女音"},
    {"id": "Sonrisa", "name": "索尼莎", "gender": "女", "lang": "普通话", "desc": "热情开朗的拉美大姐"},
    {"id": "Sohee", "name": "素熙", "gender": "女", "lang": "普通话", "desc": "温柔开朗的韩国欧尼"},
    {"id": "Ono Anna", "name": "小野杏", "gender": "女", "lang": "普通话", "desc": "鬼灵精怪的青梅竹马"},
    # —— 普通话 · 男 ——
    {"id": "Ethan", "name": "晨煦", "gender": "男", "lang": "普通话", "desc": "标准普通话，带部分北方口音"},
    {"id": "Moon", "name": "月白", "gender": "男", "lang": "普通话", "desc": "率性帅气"},
    {"id": "Kai", "name": "凯", "gender": "男", "lang": "普通话", "desc": "耳朵的一场 SPA"},
    {"id": "Nofish", "name": "不吃鱼", "gender": "男", "lang": "普通话", "desc": "不会翘舌音的设计师"},
    {"id": "Ryan", "name": "甜茶", "gender": "男", "lang": "普通话", "desc": "节奏拉满，戏感炸裂"},
    {"id": "Aiden", "name": "艾登", "gender": "男", "lang": "普通话", "desc": "精通厨艺的美语大男孩"},
    {"id": "Eldric Sage", "name": "沧明子", "gender": "男", "lang": "普通话", "desc": "沉稳睿智的老者"},
    {"id": "Mochi", "name": "沙小弥", "gender": "男", "lang": "普通话", "desc": "聪明伶俐的小大人"},
    {"id": "Vincent", "name": "田叔", "gender": "男", "lang": "普通话", "desc": "沙哑烟嗓，江湖气"},
    {"id": "Neil", "name": "阿闻", "gender": "男", "lang": "普通话", "desc": "字正腔圆的新闻主持人"},
    {"id": "Arthur", "name": "徐大爷", "gender": "男", "lang": "普通话", "desc": "质朴嗓音，讲奇闻异事"},
    {"id": "Pip", "name": "顽屁小孩", "gender": "男", "lang": "普通话", "desc": "调皮捣蛋的童声"},
    {"id": "Bodega", "name": "博德加", "gender": "男", "lang": "普通话", "desc": "热情的西班牙大叔"},
    {"id": "Alek", "name": "阿列克", "gender": "男", "lang": "普通话", "desc": "战斗民族的冷与暖"},
    {"id": "Dolce", "name": "多尔切", "gender": "男", "lang": "普通话", "desc": "慵懒的意大利大叔"},
    {"id": "Lenn", "name": "莱恩", "gender": "男", "lang": "普通话", "desc": "理性底色，叛逆细节"},
    {"id": "Emilien", "name": "埃米尔安", "gender": "男", "lang": "普通话", "desc": "浪漫的法国大哥哥"},
    {"id": "Andre", "name": "安德雷", "gender": "男", "lang": "普通话", "desc": "声音磁性、沉稳"},
    {"id": "Radio Gol", "name": "拉迪奥·戈尔", "gender": "男", "lang": "普通话", "desc": "足球解说腔"},
    # —— 方言 ——
    {"id": "Jada", "name": "上海-阿珍", "gender": "女", "lang": "上海话", "desc": "风风火火的沪上阿姐"},
    {"id": "Dylan", "name": "北京-晓东", "gender": "男", "lang": "北京话", "desc": "胡同里长大的少年"},
    {"id": "Li", "name": "南京-老李", "gender": "男", "lang": "南京话", "desc": "耐心的瑜伽老师"},
    {"id": "Marcus", "name": "陕西-秦川", "gender": "男", "lang": "陕西话", "desc": "心实声沉的老陕"},
    {"id": "Roy", "name": "闽南-阿杰", "gender": "男", "lang": "闽南语", "desc": "诙谐直爽的台湾哥仔"},
    {"id": "Peter", "name": "天津-李彼得", "gender": "男", "lang": "天津话", "desc": "天津相声捧哏"},
    {"id": "Sunny", "name": "四川-晴儿", "gender": "女", "lang": "四川话", "desc": "甜到心里的川妹子"},
    {"id": "Eric", "name": "四川-程川", "gender": "男", "lang": "四川话", "desc": "跳脱市井的成都男子"},
    {"id": "Rocky", "name": "粤语-阿强", "gender": "男", "lang": "粤语", "desc": "幽默风趣，在线陪聊"},
    {"id": "Kiki", "name": "粤语-阿清", "gender": "女", "lang": "粤语", "desc": "甜美的港妹闺蜜"},
]

QWEN_VOICE_IDS = {v["id"] for v in QWEN_VOICES}

RATE_CHOICES = [
    {"value": "-30%", "label": "0.7×", "browser": 0.7},
    {"value": "-15%", "label": "0.85×", "browser": 0.85},
    {"value": "+0%", "label": "1.0×", "browser": 1.0},
    {"value": "+20%", "label": "1.2×", "browser": 1.2},
    {"value": "+50%", "label": "1.5×", "browser": 1.5},
]

class TTSError(Exception):
    """合成失败。前端收到后回落到浏览器语音，不把错误抛给用户。"""


def load_settings(conn) -> dict:
    """读设置，缺项用默认值补齐（旧库里没有某个键时不会 KeyError）。"""
    row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (SETTINGS_KEY,)).fetchone()
    data = {}
    if row and row["value"]:
        try:
            data = json.loads(row["value"])
        except (ValueError, TypeError):
            data = {}
    merged = dict(DEFAULT_SETTINGS)
    if isinstance(data, dict):
        merged.update({k: v for k, v in data.items() if k in DEFAULT_SETTINGS})
    if merged["edge_voice"] not in VOICE_IDS:
        # 不在内置表里也允许（用户手填的 ShortName），只在为空时兜底
        merged["edge_voice"] = merged["edge_voice"] or DEFAULT_SETTINGS["edge_voice"]
    if merged["qwen_voice"] not in QWEN_VOICE_IDS:
        merged["qwen_voice"] = merged["qwen_voice"] or DEFAULT_SETTINGS["qwen_voice"]
    return merged


def save_settings(conn, data: dict) -> dict:
    """保存设置。只认白名单里的键，避免前端误塞字段把整份设置写脏。"""
    current = load_settings(conn)
    for key in DEFAULT_SETTINGS:
        if key not in data:
            continue
        value = data[key]
        if key == "engine":
            value = value if value in ENGINE_LABELS else "auto"
        elif key == "edge_voice":
            value = str(value or "").strip()[:80] or DEFAULT_SETTINGS["edge_voice"]
        elif key == "edge_rate":
            value = str(value or "").strip()[:8] or "+0%"
            if not value.startswith(("+", "-")):
                value = "+" + value
        elif key == "read_question":
            value = 1 if str(value).strip() in ("1", "on", "true") else 0
        elif key == "qwen_provider_id":
            value = str(value or "").strip()
            value = value if value.isdigit() else ""
        elif key == "qwen_model":
            value = str(value or "").strip()[:60] or DEFAULT_SETTINGS["qwen_model"]
        elif key == "qwen_voice":
            value = str(value or "").strip()[:40] or DEFAULT_SETTINGS["qwen_voice"]
        current[key] = value
    conn.execute(
        "INSERT INTO app_settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (SETTINGS_KEY, json.dumps(current, ensure_ascii=False)),
    )
    return current


def voice_label(voice_id: str) -> str:
    for item in EDGE_VOICES:
        if item["id"] == voice_id:
            return item["name"]
    return voice_id.split("-")[-1].replace("Neural", "") or voice_id


def qwen_voice_label(voice_id: str) -> str:
    for item in QWEN_VOICES:
        if item["id"] == voice_id:
            return item["name"]
    return voice_id or "Cherry"


# ---------- 音色目录（配置页用） ----------

_LOCALE_LABELS = {
    "zh": "中文", "en": "英语", "ja": "日语", "ko": "韩语", "fr": "法语",
    "de": "德语", "es": "西班牙语", "pt": "葡萄牙语", "it": "意大利语",
    "ru": "俄语", "ar": "阿拉伯语", "hi": "印地语", "nl": "荷兰语",
    "pl": "波兰语", "tr": "土耳其语", "sv": "瑞典语", "da": "丹麦语",
}

_EDGE_LABELS = {v["id"]: v["name"] for v in EDGE_VOICES}
_EDGE_CACHE: dict = {"at": 0.0, "list": []}


def _locale_of(short_id: str) -> str:
    """zh-CN-XiaoxiaoNeural → zh-CN；zh-CN-liaoning-XiaobeiNeural → zh-CN-liaoning。"""
    parts = short_id.split("-")
    if len(parts) >= 4 and parts[2] in (
            "liaoning", "shaanxi", "sichuan", "henan", "hunan", "gansu", "guangdong"):
        return "-".join(parts[:3])
    return "-".join(parts[:2])


def _display_name(short_id: str) -> str:
    if short_id in _EDGE_LABELS:
        return _EDGE_LABELS[short_id]
    return (short_id.split("-")[-1].replace("Neural", "") or short_id)


def all_edge_voices() -> list[dict]:
    """edge 朗读白名单里的全部音色（约 315 个，多语种）。

    这个目录由微软的接口给，不同 Edge 版本会变，所以运行时拉一次并按小时缓存；
    拉不到（断网）时退回内置的中文表。内置表里有、目录里没有的（晓萱就是这样）
    也补进来——接口认它，只是浏览器列表没暴露。
    """
    now = time.time()
    if _EDGE_CACHE["list"] and now - _EDGE_CACHE["at"] < 3600:
        return _EDGE_CACHE["list"]
    fallback = [{"id": v["id"], "name": v["name"], "locale": _locale_of(v["id"]),
                 "gender": v["gender"], "tag": v["tag"]} for v in EDGE_VOICES]
    try:
        import edge_tts
        raw = asyncio.run(edge_tts.list_voices())
    except Exception:  # noqa: BLE001 —— 断网/接口变了都退回内置表
        return fallback
    items = []
    for row in raw:
        short = (row.get("ShortName") or "").strip()
        if not short.endswith("Neural"):
            continue
        locale = (row.get("Locale") or _locale_of(short)).strip()
        items.append({
            "id": short,
            "name": _display_name(short),
            "locale": locale,
            "gender": row.get("Gender") or "",
            "tag": _LOCALE_LABELS.get(locale.split("-")[0], locale),
        })
    known = {i["id"] for i in items}
    for v in EDGE_VOICES:
        if v["id"] not in known:
            items.append({"id": v["id"], "name": v["name"], "locale": _locale_of(v["id"]),
                          "gender": v["gender"], "tag": v["tag"]})
    items.sort(key=lambda x: (not x["locale"].startswith("zh"), x["locale"], x["name"]))
    _EDGE_CACHE.update(at=now, list=items)
    return items


def edge_voice_groups() -> list[dict]:
    """按语言分组：中文、英语、常见语种各自一组，其余并到「其他语种」。

    316 个音色如果按 locale 全拆会有七十多组，下拉没法用；合并后只剩十来组。
    """
    common = {"zh", "en", "ja", "ko", "fr", "de", "es", "pt", "it", "ru", "ar", "hi"}
    groups: dict = {}
    for item in all_edge_voices():
        lang = item["locale"].split("-")[0]
        groups.setdefault(lang if lang in common else "other", []).append(item)
    out = []
    for lang in sorted(groups, key=lambda x: (x != "zh", x != "en", x == "other", x)):
        label = "其他语种" if lang == "other" else _LOCALE_LABELS.get(lang, lang)
        out.append({"label": label, "voices": groups[lang]})
    return out


def qwen_voice_groups() -> list[dict]:
    """普通话按性别分组，方言各自一组。"""
    order = ["普通话 · 女", "普通话 · 男", "上海话", "北京话", "南京话", "陕西话",
             "闽南语", "天津话", "四川话", "粤语"]
    groups: dict = {}
    for item in QWEN_VOICES:
        key = item["lang"]
        if key == "普通话":
            key = "普通话 · " + ("女" if item["gender"] == "女" else "男")
        groups.setdefault(key, []).append(item)
    return [{"label": k, "voices": groups[k]} for k in order if k in groups]


def split_long(text: str, limit: int = SEGMENT_LIMIT) -> list[str]:
    """兜底分段：前端已按句切好，这里只防单段过长（600 字符是很多 TTS 的硬上限）。

    优先在逗号/顿号处断开，实在没有标点就硬切。
    """
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]
    out = []
    rest = text
    while len(rest) > limit:
        window = rest[:limit]
        cut = max(window.rfind(ch) for ch in "，、；,; ")
        cut = cut if cut > limit // 2 else limit
        out.append(rest[:cut + 1].strip())
        rest = rest[cut + 1:].strip()
    if rest:
        out.append(rest)
    return [s for s in out if s]


def _cache_path(text: str, voice: str, rate: str) -> Path:
    """缓存键：文本 + 音色 + 语速。同内容同音色再听一遍不再联网。"""
    digest = hashlib.sha1(f"{voice}|{rate}|{text}".encode("utf-8")).hexdigest()
    return CACHE_DIR / f"{digest}.mp3"


async def _edge_stream(text: str, voice: str, rate: str) -> bytes:
    import edge_tts

    communicate = edge_tts.Communicate(text, voice, rate=rate)
    buf = bytearray()
    async for chunk in communicate.stream():
        if chunk.get("type") == "audio" and chunk.get("data"):
            buf.extend(chunk["data"])
    return bytes(buf)


def synthesize_edge(text: str, voice: str, rate: str = "+0%") -> tuple[bytes, bool]:
    """合成一段，返回 (mp3 字节, 是否命中缓存)。

    edge-tts 是 async 的，而路由是同步的（走 FastAPI 线程池），所以这里在
    当前线程里起一个独立 loop 跑完就关——不会和主事件循环打架。
    """
    path = _cache_path(text, voice, rate)
    if path.exists() and path.stat().st_size > 0:
        return path.read_bytes(), True
    try:
        data = asyncio.run(_edge_stream(text, voice, rate))
    except Exception as exc:  # noqa: BLE001 —— 网络/接口异常都要变成可回落的 TTS 错误
        raise TTSError(f"语音合成失败：{type(exc).__name__}") from exc
    if not data:
        raise TTSError("语音合成返回空音频")
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)
    usage_log.record_call(kind=usage_log.KIND_TTS, capability="tts",
                          model="edge-tts", chars=len(text))
    return data, False


def ensure_audio(text: str, voice: str, rate: str = "+0%") -> tuple[Path, bool]:
    """确保这段文本在磁盘上有 mp3，返回 (路径, 是否命中缓存)。"""
    _, cached = synthesize_edge(text, voice, rate)
    return _cache_path(text, voice, rate), cached


# ---------- qwen3-tts-flash（DashScope 原生接口，按字符计费） ----------

def dashscope_tts_url(base_url: str) -> str:
    """把「兼容模式」地址换成 DashScope 原生的语音合成端点。

    各 provider 填的都是 .../compatible-mode/v1（对话接口），TTS 不在那条路上，
    要落到 .../api/v1/services/aigc/multimodal-generation/generation。
    """
    base = (base_url or "").strip().rstrip("/")
    for suffix in ("/compatible-mode/v1", "/compatible-mode", "/v1"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
            break
    return base + "/api/v1/services/aigc/multimodal-generation/generation"


def _wav_split(blob: bytes) -> tuple[bytes, bytes]:
    """拆出 WAV 的 fmt 块和 PCM 数据；不是合法 WAV 就报错。"""
    if len(blob) < 44 or blob[0:4] != b"RIFF" or blob[8:12] != b"WAVE":
        raise TTSError("返回的不是 WAV 音频")
    pos = 12
    fmt = b""
    pcm = b""
    while pos + 8 <= len(blob):
        chunk_id = blob[pos:pos + 4]
        size = struct.unpack("<I", blob[pos + 4:pos + 8])[0]
        body = blob[pos + 8:pos + 8 + size]
        if chunk_id == b"fmt ":
            fmt = body
        elif chunk_id == b"data":
            pcm = body
        pos += 8 + size + (size & 1)
    if not fmt or not pcm:
        raise TTSError("WAV 缺少 fmt 或 data 块")
    return fmt, pcm


def wav_concat(blobs: list[bytes]) -> bytes:
    """把多段同格式 WAV 拼成一段：保留第一段的 fmt，data 顺序相接，重写头。

    不能像 mp3 那样直接字节拼接——WAV 每段都带自己的 RIFF 头，拼起来第二个头
    会被当成音频数据，播放器只播第一段。
    """
    if not blobs:
        raise TTSError("没有可拼接的音频")
    fmt, pcm = _wav_split(blobs[0])
    parts = [pcm]
    for blob in blobs[1:]:
        fmt2, pcm2 = _wav_split(blob)
        if fmt2 != fmt:
            raise TTSError("各段音频格式不一致，无法拼接")
        parts.append(pcm2)
    pcm_all = b"".join(parts)
    fmt_chunk = b"fmt " + struct.pack("<I", len(fmt)) + fmt
    data_chunk = b"data" + struct.pack("<I", len(pcm_all))
    body = b"WAVE" + fmt_chunk + data_chunk + pcm_all
    return b"RIFF" + struct.pack("<I", len(body)) + body


def synthesize_qwen(text: str, voice: str, base_url: str, api_key: str,
                    model: str = "qwen3-tts-flash") -> bytes:
    """调 qwen3-tts-flash 合成一段，返回 WAV 字节。

    接口先给一个 24 小时有效的 oss 地址，必须立刻下载落地；不下载就当没合成。
    """
    url = dashscope_tts_url(base_url)
    payload = {
        "model": model or "qwen3-tts-flash",
        "input": {"text": text, "voice": voice, "language_type": "Chinese"},
    }
    request = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": "Bearer " + (api_key or ""),
                 "Content-Type": "application/json"},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=120) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:200]
        raise TTSError(f"qwen 合成失败（HTTP {exc.code}）：{detail}") from exc
    except Exception as exc:  # noqa: BLE001
        raise TTSError(f"qwen 合成失败：{type(exc).__name__}") from exc

    audio_url = ((data.get("output") or {}).get("audio") or {}).get("url") or ""
    if not audio_url:
        reason = data.get("message") or data.get("code") or "没有返回音频地址"
        raise TTSError(f"qwen 合成失败：{reason}")
    try:
        with opener.open(audio_url, timeout=120) as resp:
            blob = resp.read()
    except Exception as exc:  # noqa: BLE001
        raise TTSError(f"下载 qwen 音频失败：{type(exc).__name__}") from exc
    if not blob:
        raise TTSError("qwen 返回的音频是空的")
    usage_log.record_call(kind=usage_log.KIND_TTS, capability="tts",
                          model=model or "qwen3-tts-flash", base_url=base_url,
                          chars=len(text))
    return blob


def audio_name(text: str, voice: str, rate: str) -> str:
    return _cache_path(text, voice, rate).name


def _full_cache_path(texts: list[str], voice: str, rate: str, engine: str = "edge") -> Path:
    """整篇文件的缓存键：引擎 + 所有段落文本 + 音色 + 语速。

    引擎也要进哈希：同一句话用 edge 和 qwen 合成出来是两个完全不同的文件。
    """
    joined = "\x1e".join(texts)
    ext = "wav" if engine == "qwen" else "mp3"
    digest = hashlib.sha1(f"full|{engine}|{voice}|{rate}|{joined}".encode("utf-8")).hexdigest()
    return CACHE_DIR / f"{digest}.{ext}"


def full_audio_name(texts: list[str], voice: str, rate: str = "+0%",
                    engine: str = "edge") -> str:
    """整篇文件的文件名（内容哈希）。"""
    return _full_cache_path(texts, voice, rate, engine).name


def save_full(name: str, blob: bytes) -> Path:
    """把拼接好的整篇 mp3 落盘，返回路径。"""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    path = CACHE_DIR / name
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(blob)
    tmp.replace(path)
    return path


def resolve_audio(name: str) -> Path | None:
    """把 URL 里的文件名还原成磁盘路径；只认 40 位 sha1 + .mp3/.wav，挡掉路径穿越。"""
    name = (name or "").strip()
    if len(name) != 44 or not (name.endswith(".mp3") or name.endswith(".wav")):
        return None
    if any(ch not in "0123456789abcdef" for ch in name[:-4]):
        return None
    path = CACHE_DIR / name
    return path if path.exists() else None


def cache_stats() -> dict:
    """缓存目录概况，配置页上显示一句「已缓存 N 段 / X MB」。"""
    if not CACHE_DIR.exists():
        return {"count": 0, "bytes": 0}
    count = 0
    total = 0
    for item in CACHE_DIR.glob("*.mp3"):
        count += 1
        total += item.stat().st_size
    return {"count": count, "bytes": total}


def clear_cache() -> int:
    """清空缓存，返回删掉的文件数。"""
    if not CACHE_DIR.exists():
        return 0
    count = 0
    for item in CACHE_DIR.glob("*.mp3"):
        try:
            item.unlink()
            count += 1
        except OSError:
            pass
    return count
