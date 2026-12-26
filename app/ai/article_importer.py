"""知识总结「忠实原文导入」：把网页文章按原文转成 Markdown，并把正文图片存到本地。

和 AI 整理（summary_importer）的分工：
- AI 整理：模型提炼、改写成分节总结，输出通常比原文短；
- 忠实原文（本模块）：不调模型改写，标题层级、段落、列表、表格、代码块、
  引用、链接和原页面里的目录都按文档顺序原样转成 Markdown；正文图片按顺序
  下载、统一转成 webp 存到 app/static/article-assets/<slug>/NN.webp，正文里
  替换为本地地址（下载失败的保留原图链接并提示）；开头补一段来源信息
  （来源 / 作者 / 发布时间 / 原文链接），与 MCP 导入的知识总结格式一致。

只有 HTML 解析和图片下载，不需要配置模型；自动选分类时才会用到
summary_importer 能力（未配置或失败时回退到第一个分类，不阻塞导入）。
"""

from __future__ import annotations

import base64
import hashlib
import io
import re
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from PIL import Image

from . import importer_url as iu
from .llm import AIError

ASSETS_URL_PREFIX = "/static/article-assets"
ASSETS_DIR = Path(__file__).resolve().parent.parent / "static" / "article-assets"

MAX_CONTENT_CHARS = 1_000_000      # 与 summaries.MAX_SUMMARY_CONTENT 对齐
MAX_IMAGES_PER_ARTICLE = 400       # 单篇文章最多下载的图片数（超过的保留原图链接）
MAX_IMAGE_BYTES = 15 * 1024 * 1024
MAX_IMAGE_TOTAL_BYTES = 300 * 1024 * 1024
MAX_ANIM_FRAMES = 120              # 动图最多保留的帧数
MAX_ANIM_PIXELS = 80_000_000       # 动图全帧像素预算（约 320MB 内存），超过退回静帧
IMAGE_WORKERS = 6
IMAGE_TIMEOUT = 20
WEBP_QUALITY = 82

# 整棵子树都不要的标签：脚本、样式、导航、表单控件、音视频等
SKIP_TAGS = {
    "script", "style", "noscript", "svg", "canvas", "iframe", "template",
    "form", "button", "select", "textarea", "input", "nav", "footer", "aside",
    "object", "embed", "video", "audio", "map", "area", "link", "meta",
    "head", "title", "source", "track",
}

INLINE_TAGS = {
    "a", "abbr", "b", "bdi", "bdo", "big", "cite", "code", "data", "del",
    "dfn", "em", "font", "i", "ins", "kbd", "label", "mark", "q", "s", "samp",
    "small", "span", "strike", "strong", "sub", "sup", "time", "tt", "u",
    "var", "wbr", "img", "br", "picture",
}

# 这些标签里的 class/id 带评论、分享、推荐等词时整块丢掉（正文容器自身除外）
_NOISE_RE = re.compile(
    r"(?<![a-z])(?:comment|comments|share|social|related|recommend|pagination|"
    r"pager|breadcrumb|advert|ads|toolbar|sidebar|copyright|subscribe|qrcode|"
    r"reward|donate)(?![a-z])",
    re.I,
)

_IMAGE_EXT_RE = re.compile(r"\.(?:png|jpe?g|gif|webp|svg|bmp|avif)$", re.I)
_IMAGE_BASENAME_NOISE = ("avatar", "logo", "icon", "emoji", "badge", "qrcode",
                         "favicon", "sprite")
_FENCE_LINE_RE = re.compile(r"^\s*(```+|~~~+)")
# 行内样式里的加粗 / 斜体 / 删除线（公众号等富文本编辑器常把加粗写成 font-weight: bold 的 span）
_STYLE_BOLD_RE = re.compile(r"font-weight\s*:\s*(?:bold|bolder|[6-9]00)\b", re.I)
_STYLE_ITALIC_RE = re.compile(r"font-style\s*:\s*(?:italic|oblique)\b", re.I)
_STYLE_STRIKE_RE = re.compile(r"text-decoration(?:-line)?\s*:[^;]*line-through", re.I)
_STYLE_BG_RE = re.compile(
    r"background-color\s*:\s*(#[0-9a-fA-F]{3,6}|rgba?\(\s*\d+\s*,\s*\d+\s*,\s*\d+(?:\s*,\s*[0-9.]+)?\s*\))", re.I)
_STYLE_ROTATE_RE = re.compile(
    r"(?:^|;)\s*(?:-webkit-|-moz-|-o-)?transform\s*:[^;]*\brotate(?:Z|z)?\(\s*(-?[0-9]+(?:\.[0-9]+)?)deg", re.I)
_EMPHASIS_MARKERS = {"bold": "**", "italic": "*", "strike": "~~"}
# 版面里被刻意缩小的图的展示宽度（px / 百分比）；max-width / min-width 不算
_WIDTH_PX_RE = re.compile(r"(?<![a-z-])width\s*:\s*([0-9]+(?:\.[0-9]+)?)\s*px\b", re.I)
_WIDTH_PCT_RE = re.compile(r"(?<![a-z-])width\s*:\s*([0-9]+(?:\.[0-9]+)?)\s*%", re.I)
# flex 行里出现这些块级标签就不合并成一行（单层 <p> 允许，公众号常把行内文字包在带 margin:0 的 p 里）
_FLEX_FORBIDDEN = {"h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "table",
                   "pre", "blockquote", "hr", "figure", "dl", "form", "iframe", "video"}


# ---------- 容错更好的 HTML 树：自动闭合常见省略结束标签 ----------

# 遇到这些标签时，先把它隐式结束在作用域内的同名开标签（<p>a<p>b、<li>a<li>b、<td>a<td>b）
_IMPLICIT_CLOSE = {
    "p": {"div", "section", "article", "li", "td", "th", "blockquote", "body",
          "html", "table", "ul", "ol", "main", "header", "footer", "aside",
          "nav", "figure", "details", "dl"},
    "li": {"ul", "ol", "menu", "body", "html"},
    "dt": {"dl", "body", "html"},
    "dd": {"dl", "body", "html"},
    "tr": {"table", "thead", "tbody", "tfoot", "body", "html"},
    "td": {"tr", "table", "body", "html"},
    "th": {"tr", "table", "body", "html"},
    "option": {"select", "datalist", "body", "html"},
}
_P_CLOSERS = {
    "address", "article", "aside", "blockquote", "details", "div", "dl",
    "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2", "h3",
    "h4", "h5", "h6", "header", "hgroup", "hr", "main", "menu", "nav", "ol",
    "p", "pre", "section", "table", "ul",
}


class _ArticleTreeBuilder(iu._TreeBuilder):
    """在 importer_url 的极简树基础上补上隐式闭合，避免未闭合标签把结构套错。"""

    def handle_starttag(self, tag, attrs):
        tag = (tag or "").lower()
        if tag in _P_CLOSERS:
            self._close_open("p")
        if tag in ("li", "dt", "dd", "tr", "td", "th", "option"):
            self._close_open(tag)
        if tag in ("thead", "tbody", "tfoot"):
            self._close_open("tr")
            self._close_open("td")
            self._close_open("th")
        super().handle_starttag(tag, attrs)

    def _close_open(self, tag: str) -> None:
        scope = _IMPLICIT_CLOSE.get(tag) or {"body", "html"}
        for i in range(len(self.stack) - 1, 0, -1):
            open_tag = self.stack[i].tag
            if open_tag == tag:
                del self.stack[i:]
                return
            if open_tag in scope:
                return


# ---------- 元信息 & 正文定位 ----------

def _attr(node, *names) -> str:
    for name in names:
        value = (node.attrs.get(name) or "").strip()
        if value:
            return value
    return ""


def _is_noise(node) -> bool:
    if node.tag in ("html", "body", "article", "main"):
        return False
    hay = f"{node.attrs.get('class') or ''} {node.attrs.get('id') or ''}"
    if not hay.strip():
        return False
    return bool(_NOISE_RE.search(hay))


def _meta_info(root) -> tuple[dict, str, str]:
    metas: dict[str, str] = {}
    title_tag = ""
    time_text = ""
    for node in iu._walk(root):
        if node.tag == "meta":
            key = (node.attrs.get("property") or node.attrs.get("name")
                   or node.attrs.get("itemprop") or "").strip().lower()
            content = (node.attrs.get("content") or "").strip()
            if key and content and key not in metas:
                metas[key] = content
        elif node.tag == "title" and not title_tag:
            title_tag = iu._normalize(iu._raw_text(node))
        elif node.tag == "time" and not time_text:
            time_text = ((node.attrs.get("datetime") or "").strip()
                         or iu._normalize(iu._raw_text(node)))
    return metas, title_tag, time_text


def _clean_page_title(raw: str, site: str = "") -> str:
    """<title> 常带「_站点名」「 - 站点名」后缀，去掉尾部站点名。"""
    raw = " ".join((raw or "").split())
    if not raw:
        return ""
    for sep in (" | ", "｜", " _ ", "_", " - ", " — ", " – "):
        if sep not in raw:
            continue
        head, _, tail = raw.partition(sep)
        head, tail = head.strip(), tail.strip()
        if not head or len(head) < 2:
            continue
        if len(tail) <= 24 or (site and (tail in site or site in tail)):
            return head
    return raw


def _norm_title_key(text: str) -> str:
    return re.sub(r"[\s\W_]+", "", text or "", flags=re.UNICODE).lower()


def _clean_single_line(text: str, limit: int = 2000) -> str:
    return " ".join((text or "").split())[:limit]


def _format_published(raw: str) -> str:
    raw = (raw or "").strip()
    if not raw:
        return ""
    match = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})", raw)
    if match:
        y, m, d = match.groups()
        return f"{y}-{int(m):02d}-{int(d):02d}"
    return raw[:40]


def _pick_container(root):
    candidates = iu._known_containers(root)
    if candidates:
        return candidates[0]
    picked = iu._pick_generic(root)
    if picked is not None:
        return picked
    for node in iu._walk(root):
        if node.tag in ("article", "main"):
            return node
    return None


def _page_meta(root, container, url: str) -> dict:
    metas, title_tag, time_text = _meta_info(root)
    host = urllib.parse.urlsplit(url).hostname or ""
    site = (metas.get("og:site_name") or metas.get("application-name")
            or metas.get("twitter:site") or host.removeprefix("www."))
    title = metas.get("og:title") or metas.get("twitter:title") or ""
    if not title:
        for node in iu._walk(container):
            if node.tag == "h1":
                title = _clean_inline_text(_raw_plain_text(node))
                if title:
                    break
    if not title:
        for node in iu._walk(root):
            if node.tag == "h1":
                title = _clean_inline_text(_raw_plain_text(node))
                if title:
                    break
    if not title:
        title = _clean_page_title(title_tag, site)
    title = _clean_single_line(title) or "未命名知识总结"

    author = (metas.get("author") or metas.get("article:author")
              or metas.get("og:article:author") or "")
    if author.startswith(("http://", "https://")):
        author = ""
    published = _format_published(
        metas.get("article:published_time") or metas.get("og:article:published_time")
        or metas.get("publishdate") or metas.get("pubdate")
        or metas.get("datepublished") or metas.get("date") or time_text)
    return {"title": title, "site": _clean_single_line(site, 120),
            "author": _clean_single_line(author, 120), "published": published}


def _raw_plain_text(node) -> str:
    out: list[str] = []
    for ch in node.children:
        if isinstance(ch, str):
            out.append(ch)
        elif ch.tag in SKIP_TAGS:
            continue
        elif ch.tag == "br":
            out.append(" ")
        else:
            out.append(_raw_plain_text(ch))
    return "".join(out)


def _clean_inline_text(text: str) -> str:
    text = (text or "").replace("\xa0", " ").replace("\u200b", "").replace("\ufeff", "")
    return re.sub(r"\s+", " ", text).strip()


# ---------- 图片：定位、下载、转 webp 落盘 ----------

def _image_src(node, base_url: str) -> str:
    """取图片的真实地址（兼容懒加载属性、srcset、data URI）；不是正文图片返回空串。"""
    cls = (node.attrs.get("class") or "").lower()
    if "emoji" in cls or "avatar" in cls:
        return ""
    alt = (node.attrs.get("alt") or "").strip()
    if alt in ("[表情]", "[emoji]"):
        return ""
    src = ""
    for name in ("data-src", "data-original", "data-actualsrc", "data-lazy-src",
                 "data-url", "data-echo", "data-original-src"):
        value = (node.attrs.get(name) or "").strip()
        if value and not value.startswith("data:image/svg"):
            src = value
            break
    if not src:
        src = (node.attrs.get("src") or "").strip()
    if not src:
        srcset = node.attrs.get("srcset") or node.attrs.get("data-srcset") or ""
        if srcset:
            src = srcset.split(",")[0].strip().split(" ")[0]
    if not src:
        return ""
    if src.startswith("data:image/"):
        return src if len(src) <= 8 * 1024 * 1024 else ""
    url = iu._abs_url(src, base_url)
    if not url:
        return ""
    try:
        width = int(float(node.attrs.get("width") or 0))
        height = int(float(node.attrs.get("height") or 0))
    except (TypeError, ValueError):
        width = height = 0
    if 0 < width < 80 and 0 < height < 80:
        return ""
    if width == 1 or height == 1:
        return ""
    basename = urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1].lower()
    if (any(key in basename for key in _IMAGE_BASENAME_NOISE)
            and not re.search(r"\d{4,}", basename)):
        return ""
    return url


def _collect_image_keys(container, base_url: str) -> list[str]:
    keys: list[str] = []

    def walk(node):
        for ch in node.children:
            if isinstance(ch, str):
                continue
            if ch.tag in SKIP_TAGS or _is_noise(ch):
                continue
            if ch.tag == "img":
                key = _image_src(ch, base_url)
                if key and key not in keys:
                    keys.append(key)
                continue
            walk(ch)

    walk(container)
    return keys


def _fetch_image_bytes(key: str, referer: str = "") -> tuple[bytes, str] | None:
    if key.startswith("data:image/"):
        header, _, payload = key.partition(",")
        ctype = header[5:].split(";")[0].strip().lower()
        try:
            if ";base64" in header:
                return base64.b64decode(payload), ctype
            return urllib.parse.unquote_to_bytes(payload), ctype
        except Exception:  # noqa: BLE001
            return None
    try:
        url = iu._check_url(key)
    except AIError:
        return None
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    headers = {
        "User-Agent": iu.UA,
        "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
    }
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    try:
        with opener.open(req, timeout=IMAGE_TIMEOUT) as resp:
            ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype and not ctype.startswith("image/"):
                if not _IMAGE_EXT_RE.search(urllib.parse.urlsplit(url).path):
                    return None
            data = resp.read(MAX_IMAGE_BYTES + 1)
            if not data or len(data) > MAX_IMAGE_BYTES:
                return None
            return data, ctype
    except Exception:  # noqa: BLE001 - 单张图失败不该毁掉整次导入
        return None


_CTYPE_EXT = {
    "image/png": ".png", "image/jpeg": ".jpg", "image/jpg": ".jpg",
    "image/gif": ".gif", "image/webp": ".webp", "image/bmp": ".bmp",
    "image/svg+xml": ".svg", "image/avif": ".avif",
}


def _visible_pixels(frame) -> int:
    """alpha >= 16 的像素数，用来判断这一帧是不是空白占位图。"""
    if frame.size[0] * frame.size[1] <= 1:
        return 0
    hist = frame.convert("RGBA").getchannel("A").histogram()
    return sum(hist[16:])


def _pick_frame(im):
    """取一张有代表性的帧，纯空白占位图返回 None。

    公众号的动图常以一个全透明帧开头（后面才是「点亮星标」旋转动画 / 完整画面），
    直接取首帧会得到空白图片；动图改为选取可见像素最多的一帧，普通图仍取自身。
    """
    frames = getattr(im, "n_frames", 1) or 1
    if frames <= 1:
        frame = im.copy()
        return None if _visible_pixels(frame) == 0 else frame
    best = None
    best_score = 0
    for idx in range(min(frames, 160)):
        try:
            im.seek(idx)
        except EOFError:
            break
        frame = im.copy()
        score = _visible_pixels(frame)
        if score > best_score:
            best, best_score = frame, score
    total = best.size[0] * best.size[1] if best is not None else 0
    if best is None or best_score < max(1, int(total * 0.005)):
        return None
    return best


def _save_animated_webp(im, folder: Path, stem: str) -> str | None:
    """把动图原样存成循环动画 webp（保留全部帧、每帧时长和循环次数）。

    返回文件名；整张动图全是空白帧返回 None（占位图，调用方跳过）；
    保存失败返回空串（调用方退回静帧）。
    """
    total = getattr(im, "n_frames", 1) or 1
    count = min(total, MAX_ANIM_FRAMES)
    frames = []
    durations = []
    best_visible = 0
    total_px = im.size[0] * im.size[1]
    for idx in range(count):
        try:
            im.seek(idx)
        except EOFError:
            break
        frame = im.convert("RGBA")
        frames.append(frame)
        durations.append(max(20, int(im.info.get("duration") or 100)))
        best_visible = max(best_visible, _visible_pixels(frame))
    if not frames or best_visible < max(1, int(total_px * 0.005)):
        return None
    try:
        path = folder / f"{stem}.webp"
        loop = int(im.info.get("loop") or 0)
        frames[0].save(path, "WEBP", save_all=True, append_images=frames[1:],
                       duration=durations, loop=loop, quality=WEBP_QUALITY,
                       method=4, minimize_size=True)
        return path.name
    except Exception:  # noqa: BLE001
        return ""


def _save_image(data: bytes, ctype: str, folder: Path, stem: str,
                fallback_ext: str = "") -> str | None:
    """把图片转成 webp 存到 folder/<stem>.webp。

    - 动图：保留为循环动画 webp（帧、时长、循环次数与原图一致）；
      全透明的首帧占位图不会变成空白图片，整张全空白的占位图直接跳过；
    - 静图：取自身，空白占位图跳过；
    - svg：原样存。
    返回文件名；纯空白占位图返回 None（调用方跳过该图）；
    无法落盘返回空串（调用方保留原图链接）。
    """
    head = data[:512].lstrip()[:200].lower()
    if b"<svg" in head and ("svg" in ctype or not ctype):
        path = folder / f"{stem}.svg"
        path.write_bytes(data)
        return path.name
    try:
        with Image.open(io.BytesIO(data)) as im:
            frames = getattr(im, "n_frames", 1) or 1
            if (frames > 1 and frames <= MAX_ANIM_FRAMES
                    and frames * im.size[0] * im.size[1] <= MAX_ANIM_PIXELS):
                animated = _save_animated_webp(im, folder, stem)
                if animated is None:
                    return None
                if animated:
                    return animated
            frame = _pick_frame(im)
        if frame is None:
            return None
        if frame.mode in ("RGBA", "LA") or (frame.mode == "P" and "transparency" in frame.info):
            frame = frame.convert("RGBA")
        elif frame.mode not in ("RGB", "L"):
            frame = frame.convert("RGB")
        path = folder / f"{stem}.webp"
        frame.save(path, "WEBP", quality=WEBP_QUALITY, method=4)
        return path.name
    except Exception:  # noqa: BLE001 - Pillow 解码不了的格式退回原图落盘
        ext = _CTYPE_EXT.get(ctype) or fallback_ext or ""
        if not ext or ext == ".svg":
            return ""
        try:
            path = folder / f"{stem}{ext}"
            path.write_bytes(data)
            return path.name
        except OSError:
            return ""


def _store_images(keys: list[str], slug: str, page_url: str,
                  assets_dir: Path) -> tuple[dict[str, str | None], int, int, int]:
    """并行下载正文图片并落盘；返回 (key→本地URL 映射, 入队数, 失败数, 超出上限数)。"""
    picked = keys[:MAX_IMAGES_PER_ARTICLE]
    truncated = len(keys) - len(picked)
    if not picked:
        return {}, 0, 0, truncated
    folder = assets_dir / slug
    folder.mkdir(parents=True, exist_ok=True)
    results: dict[str, tuple[bytes, str] | None] = {}
    with ThreadPoolExecutor(max_workers=IMAGE_WORKERS) as pool:
        futures = {pool.submit(_fetch_image_bytes, key, page_url): key for key in picked}
        for fut in as_completed(futures):
            key = futures[fut]
            try:
                results[key] = fut.result()
            except Exception:  # noqa: BLE001
                results[key] = None
    image_map: dict[str, str | None] = {}
    failed = 0
    saved_count = 0
    total = 0
    for key in picked:
        got = results.get(key)
        if not got:
            failed += 1
            image_map[key] = None
            continue
        data, ctype = got
        if total + len(data) > MAX_IMAGE_TOTAL_BYTES:
            failed += 1
            image_map[key] = None
            continue
        fallback_ext = ""
        if not key.startswith("data:"):
            match = _IMAGE_EXT_RE.search(urllib.parse.urlsplit(key).path)
            if match:
                fallback_ext = match.group(0).lower().replace(".jpeg", ".jpg")
        # 只给成功落盘的图片顺序编号，避免中间失败留下空号
        saved_count += 1
        saved = _save_image(data, ctype, folder, f"{saved_count:02d}", fallback_ext)
        if saved is None:      # 全透明占位图：不保存，正文里也直接跳过
            saved_count -= 1
            image_map[key] = ""
            continue
        if not saved:
            saved_count -= 1
            failed += 1
            image_map[key] = None
            continue
        total += len(data)
        image_map[key] = f"{ASSETS_URL_PREFIX}/{slug}/{saved}"
    return image_map, saved_count, failed, truncated


# ---------- HTML → Markdown ----------

def _style_flags(node) -> set[str]:
    style = node.attrs.get("style") or ""
    flags: set[str] = set()
    if _STYLE_BOLD_RE.search(style):
        flags.add("bold")
    if _STYLE_ITALIC_RE.search(style):
        flags.add("italic")
    if _STYLE_STRIKE_RE.search(style):
        flags.add("strike")
    return flags


def _style_background(node) -> str:
    """行内高亮背景色（如公众号重点文字的黄色底）：返回 #rrggbb，灰/白/透明底忽略。"""
    style = node.attrs.get("style") or ""
    match = _STYLE_BG_RE.search(style)
    if not match:
        return ""
    raw = match.group(1).strip()
    alpha = 1.0
    if raw.lower().startswith("#"):
        hx = raw[1:]
        if len(hx) == 3:
            hx = "".join(c * 2 for c in hx)
        try:
            r, g, b = int(hx[0:2], 16), int(hx[2:4], 16), int(hx[4:6], 16)
        except ValueError:
            return ""
    else:
        nums = re.findall(r"[0-9.]+", raw)
        if len(nums) < 3:
            return ""
        try:
            r, g, b = (int(float(x)) for x in nums[:3])
            if len(nums) >= 4:
                alpha = float(nums[3])
        except ValueError:
            return ""
    if alpha <= 0.05:
        return ""
    # 无明显色相（灰/白/黑）的不算高亮
    if max(r, g, b) - min(r, g, b) < 24:
        return ""
    return f"#{r:02x}{g:02x}{b:02x}"


def _wrap_flags(inner: str, flags) -> str:
    """给一段行内 Markdown 套上强调标记（加粗/斜体/删除线/高亮底色）。"""
    if not flags or not inner or not inner.strip():
        return inner
    core = inner.strip()
    # 纯图片不加粗（**![](..)** 不是合法强调）
    if re.fullmatch(r"(?:!\[[^\]]*\]\([^)]*\)\s*)+", core):
        return inner
    lead = " " if inner[:1].isspace() else ""
    trail = " " if inner[-1:].isspace() else ""
    core = re.sub(r"\s*\n\s*", " ", core)
    for name in ("strike", "italic", "bold"):
        if name in flags:
            marker = _EMPHASIS_MARKERS[name]
            core = f"{marker}{core}{marker}"
    for flag in flags:
        if isinstance(flag, str) and flag.startswith("bg:"):
            core = f"=={flag[3:]}|{core}=="
    return lead + core + trail


def _is_flex_row(node) -> bool:
    style = (node.attrs.get("style") or "").lower().replace(" ", "")
    if "display:flex" not in style and "display:inline-flex" not in style:
        return False
    if "flex-direction:column" in style or "flex-flow:column" in style:
        return False
    return True


def _fmt_num(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:.1f}".rstrip("0").rstrip(".")


def _fence_for(code: str) -> str:
    fence = "```"
    while fence in code:
        fence += "`"
    return fence


class _MarkdownConverter:
    def __init__(self, base_url: str, image_map: dict[str, str | None], title: str):
        self.base_url = base_url
        self.image_map = image_map
        self.title = title
        self.image_seq = 0
        self._fmt: set[str] = set()          # 当前继承中的强调样式（bold/italic/strike）
        self._parent: dict[int, iu._Node] = {}

    # --- 入口
    def render(self, container) -> str:
        self._parent = {}

        def remember(nd):
            for ch in nd.children:
                if isinstance(ch, iu._Node):
                    self._parent[id(ch)] = nd
                    remember(ch)

        remember(container)
        body = self._blocks(container)
        body = self._fix_body_headings(body)
        return _normalize_markdown(body)

    # --- 行内
    def _text(self, s: str) -> str:
        return re.sub(r"\s+", " ", (s or "").replace("\xa0", " "))

    def _clean_inline(self, text: str) -> str:
        text = (text or "").replace("\xa0", " ").replace("\u200b", "").replace("\ufeff", "")
        lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.split("\n")]
        text = "\n".join(lines)
        text = re.sub(r"\n{2,}", "\n", text)
        return text.strip()

    def _inline_children(self, node) -> str:
        out: list[str] = []
        for ch in node.children:
            if isinstance(ch, str):
                out.append(self._text(ch))
            else:
                out.append(self._inline_node(ch))
        return "".join(out)

    def _inline_node(self, node) -> str:
        tag = node.tag
        if tag in SKIP_TAGS or _is_noise(node):
            return ""
        if tag == "br":
            return "\n"
        if tag == "img":
            return self._image_md(node)
        if tag == "picture":
            for ch in node.children:
                if isinstance(ch, iu._Node) and ch.tag == "img":
                    return self._image_md(ch)
            return ""
        if tag == "code":
            return self._inline_code(node)
        tag_flags: set[str] = set()
        if tag in ("strong", "b"):
            tag_flags.add("bold")
        elif tag in ("em", "i"):
            tag_flags.add("italic")
        elif tag in ("del", "s", "strike"):
            tag_flags.add("strike")
        flags = tag_flags | _style_flags(node)
        bg = _style_background(node)
        if bg:
            flags.add("bg:" + bg)
        added = flags - self._fmt
        prev = self._fmt
        self._fmt = prev | flags
        try:
            if tag == "a":
                inner = self._inline_link(node)
            elif tag == "q":
                core = self._inline_children(node).strip()
                inner = f"“{core}”" if core else ""
            else:
                # span / font / sub / sup / mark / kbd / section 等：只保留里面的文字
                inner = self._inline_children(node)
        finally:
            self._fmt = prev
        if added and inner.strip():
            return _wrap_flags(inner, added)
        return inner

    def _inline_link(self, node) -> str:
        href_raw = (node.attrs.get("href") or "").strip()
        inner = self._inline_children(node)
        cls = (node.attrs.get("class") or "").lower()
        # 标题锚点（VitePress / 掘金等）：整段标题包在 <a class="header-anchor" href="#..."> 里，
        # 或旁边有个只含「#」的锚点链接——只保留文字，不把标题变成链接
        core = inner.strip()
        if not core:
            return ""
        # 标题旁的锚点符号链接（# / ¶ / 🔗）没有正文价值
        if href_raw.startswith("#") and core in ("#", "¶", "§", "🔗", "link"):
            return ""
        if "anchor" in cls and (href_raw.startswith("#") or not href_raw):
            # VitePress / 掘金等把整段标题包在 <a class="header-anchor" href="#..."> 里：只保留文字
            return inner
        if not href_raw or href_raw.lower().startswith(("javascript:", "void(")):
            return inner
        if href_raw.startswith("#"):
            # 页内锚点（目录里常见）：指回原页面对应位置
            href = self.base_url.split("#")[0] + href_raw
        else:
            href = iu._abs_url(href_raw, self.base_url)
        if not href:
            return inner
        if "![" in core:
            core = core.replace("\n", "")
        else:
            core = re.sub(r"\s*\n\s*", " ", core)
        core = core.replace("[", r"\[").replace("]", r"\]") if "](" not in core else core
        lead = " " if inner[:1].isspace() else ""
        trail = " " if inner[-1:].isspace() else ""
        if re.search(r"[\s()<>]", href):
            return f"{lead}[{core}](<{href}>){trail}"
        return f"{lead}[{core}]({href}){trail}"

    def _inline_code(self, node) -> str:
        raw = self._code_text(node).replace("\n", " ")
        raw = re.sub(r"[ \t]+", " ", raw).strip()
        if not raw:
            return ""
        ticks = "`"
        while ticks in raw:
            ticks += "`"
        pad = " " if raw.startswith("`") or raw.endswith("`") else ""
        return ticks + pad + raw + pad + ticks

    def _image_md(self, node) -> str:
        key = _image_src(node, self.base_url)
        if not key:
            return ""
        if key in self.image_map:
            local = self.image_map[key]
            if local == "":      # 空白占位图，直接跳过
                return ""
        else:
            local = None
        if local:
            src = local
        elif key.startswith(("http://", "https://")):
            src = key
        else:
            return ""
        self.image_seq += 1
        alt = _clean_inline_text(node.attrs.get("alt") or "")
        if alt.lower() in ("", "img", "image", "picture"):
            alt = f"图{self.image_seq}"
        alt = alt.replace("[", "(").replace("]", ")")
        # 原页面把图刻意缩小显示（如 50px 的小图标）：用 #w= 片段带上展示宽度，
        # 旋转过的（transform: rotateZ）带 &r=；渲染时由 render.py 还原成行内样式
        width, rotation = self._display_style(node)
        if width and "#" not in src:
            frag = f"#w={width}"
            if rotation:
                frag += f"~r={rotation}deg"
            src = src + frag
        return f"\n![{alt}]({src})\n"

    def _display_style(self, node) -> tuple[str, str]:
        """沿祖先找原页面给这张图设定的展示宽度和旋转角度。

        宽度只保留明显缩小的（<480px 或 <90%），返回 ("50px"/"30pct"/"", "15"/"")。
        """
        cur = node
        width = ""
        rotation = ""
        for _ in range(10):
            if cur is None:
                break
            style = cur.attrs.get("style") or ""
            if not width:
                match = _WIDTH_PX_RE.search(style)
                if match:
                    px = float(match.group(1))
                    if 0 < px < 480:
                        width = _fmt_num(px) + "px"
                    elif px >= 480:
                        return "", ""
                if not width:
                    match = _WIDTH_PCT_RE.search(style)
                    if match:
                        pct = float(match.group(1))
                        if 0 < pct < 90:
                            width = _fmt_num(pct) + "pct"
            if not rotation:
                match = _STYLE_ROTATE_RE.search(style)
                if match:
                    deg = float(match.group(1))
                    if abs(deg) >= 1:
                        rotation = _fmt_num(deg)
            if cur.tag == "img" and not width:
                try:
                    attr_w = float(cur.attrs.get("width") or 0)
                except (TypeError, ValueError):
                    attr_w = 0
                if 0 < attr_w < 150:
                    width = _fmt_num(attr_w) + "px"
            cur = self._parent.get(id(cur))
        return width, rotation

    def _block_wrappable(self, segment: str) -> bool:
        for line in segment.split("\n"):
            stripped = line.lstrip()
            if not stripped:
                continue
            if stripped.startswith(("#", "- ", "* ", "+ ", ">", "|", "```", "~~~", "![")):
                return False
            if re.match(r"^\d+\.\s", stripped):
                return False
        return True

    def _wrap_flags_block(self, text: str, flags) -> str:
        """块级容器带强调样式时按段落（逐行）套标记，标题/列表/表格/图片等结构块不动。"""
        if not flags or not text.strip():
            return text
        out = []
        for segment in text.split("\n\n"):
            core = segment.strip("\n")
            if not core.strip() or not self._block_wrappable(core):
                out.append(segment)
                continue
            lines = [_wrap_flags(line, flags) if line.strip() else line
                     for line in core.split("\n")]
            out.append("\n".join(lines))
        return "\n\n".join(out)

    def _flex_row_should_flatten(self, node) -> bool:
        """判断是不是「横向 flex 排列的小图标 + 短文字」（如公众号的点亮星标引导行）。"""
        if not _is_flex_row(node):
            return False
        state = {"has_img": False, "text_len": 0, "paragraphs": 0}

        def scan(nd, depth: int = 0) -> bool:
            if depth > 6:
                return False
            for ch in nd.children:
                if isinstance(ch, str):
                    state["text_len"] += len(ch.strip())
                    continue
                if ch.tag in SKIP_TAGS or _is_noise(ch):
                    continue
                if ch.tag == "img":
                    state["has_img"] = True
                    continue
                if ch.tag in _FLEX_FORBIDDEN:
                    return False
                if ch.tag == "p":
                    state["paragraphs"] += 1
                    if state["paragraphs"] > 1:
                        return False
                if not scan(ch, depth + 1):
                    return False
            return True

        if not scan(node):
            return False
        return state["has_img"] and state["text_len"] <= 160

    def _render_flex_row(self, node) -> str:
        parts: list[str] = []
        for ch in node.children:
            if isinstance(ch, str):
                text = self._clean_inline(self._text(ch))
            else:
                text = self._clean_inline(self._inline_node(ch))
            if text:
                parts.append(text)
        return " ".join(parts)

    # --- 块级
    def _blocks(self, node, tight_lists: bool = False) -> str:
        flags = _style_flags(node)
        added = flags - self._fmt
        prev = self._fmt
        self._fmt = prev | flags
        blocks: list[str] = []
        buf: list[str] = []

        def flush():
            text = self._clean_inline("".join(buf))
            buf.clear()
            if text:
                blocks.append(text)

        try:
            for child in node.children:
                if isinstance(child, str):
                    if child.strip() or buf:
                        buf.append(self._text(child))
                    continue
                if child.tag in SKIP_TAGS or _is_noise(child):
                    continue
                if child.tag in INLINE_TAGS:
                    buf.append(self._inline_node(child))
                    continue
                flush()
                block = self._block(child)
                if block and block.strip():
                    block = block.strip("\n")
                    # 列表项里的嵌套列表紧贴上一块（不空行），保持紧凑列表结构
                    if tight_lists and child.tag in ("ul", "ol") and blocks:
                        blocks[-1] = blocks[-1].rstrip() + "\n" + block
                    else:
                        blocks.append(block)
            flush()
        finally:
            self._fmt = prev
        result = "\n\n".join(b for b in blocks if b.strip())
        if added:
            result = self._wrap_flags_block(result, added)
        return result

    def _block(self, node) -> str:
        tag = node.tag
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            # 标题本身已加粗：屏蔽掉内部 span 的 bold 样式，避免标题里出现 **
            prev = self._fmt
            self._fmt = prev | {"bold"} | _style_flags(node)
            try:
                text = self._clean_inline(self._inline_children(node))
            finally:
                self._fmt = prev
            text = text.replace("\n", " ")
            if not text:
                return ""
            return "#" * int(tag[1]) + " " + text
        if tag == "p":
            flags = _style_flags(node)
            added = flags - self._fmt
            prev = self._fmt
            self._fmt = prev | flags
            try:
                text = self._clean_inline(self._inline_children(node))
            finally:
                self._fmt = prev
            if added and text:
                text = self._wrap_flags_block(text, added)
            return text
        if tag == "hr":
            return "---"
        if tag == "pre":
            return self._code_block(node)
        if tag == "blockquote":
            inner = self._blocks(node)
            if not inner.strip():
                return ""
            return "\n".join(("> " + line).rstrip() if line.strip() else ">"
                             for line in inner.split("\n"))
        if tag in ("ul", "ol"):
            return self._list(node, 0)
        if tag == "table":
            return self._table(node)
        if tag == "figure":
            return self._figure(node)
        if tag == "dl":
            return self._dl(node)
        if tag == "summary":
            prev = self._fmt
            self._fmt = prev | {"bold"}
            try:
                text = self._clean_inline(self._inline_children(node))
            finally:
                self._fmt = prev
            return f"**{text}**" if text else ""
        if tag in ("img", "picture") or tag in INLINE_TAGS:
            return self._clean_inline(self._inline_node(node))
        # 横向 flex 行里的「小图 + 短文字」保持同一行，不拆成两段
        if self._flex_row_should_flatten(node):
            return self._render_flex_row(node)
        # div / section / article / details / main / header 等容器
        return self._blocks(node)

    def _figure(self, node) -> str:
        parts: list[str] = []
        img_alts: set[str] = set()
        for ch in iu._walk(node):
            if ch.tag == "img":
                img_alts.add(_clean_inline_text(ch.attrs.get("alt") or "").lower())
        for ch in node.children:
            if isinstance(ch, str):
                text = self._text(ch).strip()
                if text:
                    parts.append(text)
                continue
            if ch.tag in SKIP_TAGS or _is_noise(ch):
                continue
            if ch.tag == "figcaption":
                cap = self._clean_inline(self._inline_children(ch))
                low = cap.lower()
                if (not cap or low in ("img", "image", "图片", "图", "图注")
                        or low in img_alts):
                    continue
                parts.append(cap)
                continue
            if ch.tag in ("img", "picture", "a", "p"):
                text = self._clean_inline(self._inline_node(ch))
                if text:
                    parts.append(text)
                continue
            block = self._block(ch)
            if block.strip():
                parts.append(block.strip())
        return "\n\n".join(p for p in parts if p.strip())

    def _dl(self, node) -> str:
        parts: list[str] = []
        for ch in node.children:
            if not isinstance(ch, iu._Node):
                continue
            if ch.tag == "dt":
                text = self._clean_inline(self._inline_children(ch))
                if text:
                    parts.append(f"**{text}**")
            elif ch.tag == "dd":
                text = self._blocks(ch).strip()
                if text:
                    parts.append(text)
        return "\n\n".join(parts)

    def _list(self, node, indent: int) -> str:
        ordered = node.tag == "ol"
        try:
            num = int(node.attrs.get("start") or 1)
        except (TypeError, ValueError):
            num = 1
        lines: list[str] = []
        for ch in node.children:
            if not isinstance(ch, iu._Node) or ch.tag != "li" or _is_noise(ch):
                continue
            marker = f"{num}. " if ordered else "- "
            num += 1
            prefix = " " * indent + marker
            hang = " " * len(prefix)
            inner = self._blocks(ch, tight_lists=True)
            inner_lines = inner.split("\n") if inner.strip() else []
            if not inner_lines:
                lines.append(prefix.rstrip())
                continue
            first = inner_lines[0]
            lines.append((prefix + first).rstrip() if first.strip() else prefix.rstrip())
            for line in inner_lines[1:]:
                lines.append((hang + line).rstrip() if line.strip() else "")
        return "\n".join(lines)

    def _table(self, node) -> str:
        rows: list[list[str]] = []

        def cells_of(tr) -> list[str]:
            cells: list[str] = []
            for ch in tr.children:
                if not isinstance(ch, iu._Node):
                    continue
                if ch.tag in ("td", "th"):
                    prev = self._fmt
                    # 表头本来就加粗：屏蔽内部 bold 样式，不额外加 **；单元格自身 style 加粗才加
                    extra = set() if ch.tag == "th" else _style_flags(ch)
                    self._fmt = prev | ({"bold"} if ch.tag == "th" else set()) | _style_flags(ch)
                    try:
                        text = self._clean_inline(self._inline_children(ch)).replace("\n", " ")
                    finally:
                        self._fmt = prev
                    added = extra - prev
                    if added and text:
                        text = _wrap_flags(text, added).strip()
                    cells.append(text.replace("|", r"\|"))
                elif ch.tag not in ("table",):
                    cells.extend(cells_of(ch))
            return cells

        def collect(nd):
            for ch in nd.children:
                if not isinstance(ch, iu._Node):
                    continue
                if ch.tag == "tr":
                    cells = cells_of(ch)
                    if cells:
                        rows.append(cells)
                elif ch.tag != "table":
                    collect(ch)

        collect(node)
        if not rows:
            return ""
        cols = max(len(r) for r in rows)
        rows = [r + [""] * (cols - len(r)) for r in rows]

        def line_of(cells: list[str]) -> str:
            return "| " + " | ".join(cells) + " |"

        out = [line_of(rows[0]), "| " + " | ".join(["---"] * cols) + " |"]
        out.extend(line_of(r) for r in rows[1:])
        return "\n".join(out)

    def _code_text(self, node) -> str:
        out: list[str] = []

        def walk(nd):
            for ch in nd.children:
                if isinstance(ch, str):
                    out.append(ch)
                elif ch.tag == "br":
                    out.append("\n")
                elif ch.tag in ("script", "style"):
                    continue
                else:
                    walk(ch)

        walk(node)
        return "".join(out)

    def _code_block(self, node) -> str:
        code_node = node
        for ch in node.children:
            if isinstance(ch, iu._Node) and ch.tag == "code":
                code_node = ch
                break
        lang = ""
        for nd in (node, code_node):
            cls = nd.attrs.get("class") or ""
            match = re.search(r"(?:language|lang|highlight|brush)[-:]([A-Za-z0-9_+#.-]+)", cls)
            if match:
                lang = match.group(1)
                break
        code = self._code_text(node).replace("\r\n", "\n").replace("\r", "\n").strip("\n")
        if not code.strip():
            return ""
        fence = _fence_for(code)
        return f"{fence}{lang}\n{code}\n{fence}"

    def _fix_body_headings(self, body: str) -> str:
        """正文里的 h1：和标题相同的第一条去掉（避免重复），其余降为 h2，全篇只留一个 H1。"""
        title_key = _norm_title_key(self.title)
        out: list[str] = []
        in_fence = False
        title_removed = False
        for line in body.split("\n"):
            if _FENCE_LINE_RE.match(line):
                in_fence = not in_fence
                out.append(line)
                continue
            if not in_fence and line.startswith("# "):
                text = line[2:].strip()
                has_before = any(item.strip() for item in out)
                if not title_removed and not has_before and title_key and _norm_title_key(text) == title_key:
                    title_removed = True
                    continue
                line = "#" + line
            out.append(line)
        return "\n".join(out)


def _normalize_markdown(text: str) -> str:
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    out: list[str] = []
    in_fence = False
    for line in text.split("\n"):
        if _FENCE_LINE_RE.match(line):
            in_fence = not in_fence
            out.append(line.rstrip())
            continue
        if in_fence:
            out.append(line)
            continue
        line = line.rstrip()
        if not line.strip():
            if out and out[-1] != "":
                out.append("")
            continue
        out.append(line)
    while out and out[-1] == "":
        out.pop()
    return "\n".join(out)


# ---------- 对外：抓取文章、组装草稿 ----------

def slug_for_url(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    host_part = re.sub(r"[^a-z0-9]+", "-", host).strip("-")
    path = re.sub(r"\.(?:html?|php|aspx?|jsp)$", "", parsed.path or "", flags=re.I)
    path_part = re.sub(r"[^a-z0-9]+", "-", path.lower()).strip("-")
    if len(path_part) > 80:
        path_part = path_part[-80:].strip("-")
    slug = re.sub(r"-{2,}", "-", "-".join(p for p in (host_part, path_part) if p))
    slug = slug[:120].strip("-")
    if not slug:
        slug = "article-" + hashlib.sha1(url.encode("utf-8")).hexdigest()[:10]
    return slug


def slug_for_text(title: str, text: str = "") -> str:
    ascii_words = re.findall(r"[a-z0-9]+", (title or "").lower())
    if ascii_words:
        slug = re.sub(r"-{2,}", "-", "-".join(ascii_words))[:60].strip("-")
        if slug:
            return "notes-" + slug
    digest = hashlib.sha1(((title or "") + "\n" + (text or "")).encode("utf-8")).hexdigest()[:10]
    return "notes-" + digest


def _compose_article(title: str, meta: dict, url: str, body: str) -> str:
    lines: list[str] = []
    if meta.get("site"):
        lines.append(f"> 来源：{meta['site']}")
    if meta.get("author"):
        lines.append(f"> 作者：{meta['author']}")
    if meta.get("published"):
        lines.append(f"> 发布时间：{meta['published']}")
    lines.append(f"> 原文链接：{url}")
    header = f"# {title}\n\n" + "  \n".join(lines) + "\n\n---"
    return header + ("\n\n" + body.strip() if body.strip() else "")


def extract_article(html: str, url: str) -> dict:
    """从网页 HTML 提取文章 {title, site, author, published, container, body_text_len}。"""
    builder = _ArticleTreeBuilder()
    builder.feed(html)
    builder.close()
    root = builder.root
    container = _pick_container(root)
    if container is None:
        raise AIError("没能从这个链接里提取到正文（页面可能需要登录、靠 JS 渲染，"
                      "或有反爬限制）；请打开页面复制正文后粘贴到文本框")
    meta = _page_meta(root, container, url)
    return {"url": url, **meta, "container": container, "root": root}


def fetch_article(url: str, assets_dir: Path | None = None) -> dict:
    """抓取链接 → 忠实原文 Markdown（图片下载到本地）、标题与提示信息。"""
    normalized = iu._check_url(url)
    iu._throttle(urllib.parse.urlsplit(normalized).hostname or "")
    html = iu._fetch(normalized)
    article = extract_article(html, normalized)
    container = article["container"]
    title = article["title"]
    slug = slug_for_url(normalized)

    keys = _collect_image_keys(container, normalized)
    image_map, queued, failed, truncated = _store_images(
        keys, slug, normalized, Path(assets_dir) if assets_dir else ASSETS_DIR)

    converter = _MarkdownConverter(normalized, image_map, title)
    body = converter.render(container)
    text_len = len(re.sub(r"\s+", "", body))
    if text_len < iu.MIN_TEXT and queued == 0:
        raise AIError("没能从这个链接里提取到正文（页面可能需要登录、靠 JS 渲染，"
                      "或有反爬限制）；请打开页面复制正文后粘贴到文本框")

    warnings: list[str] = []
    if failed:
        warnings.append(f"有 {failed} 张图片下载失败，正文中保留了原图链接")
    if truncated:
        warnings.append(f"图片超过 {MAX_IMAGES_PER_ARTICLE} 张，后 {truncated} 张保留了原图链接")
    markdown = _compose_article(title, article, normalized, body)
    return {
        "url": normalized,
        "title": title,
        "slug": slug,
        "markdown": markdown,
        "image_map": image_map,
        "image_count": queued,
        "warnings": warnings,
    }


def _title_from_text(text: str) -> str:
    match = re.match(r"^\s{0,3}#\s+(.+?)\s*$", text, re.M)
    if match:
        title = _clean_single_line(match.group(1).lstrip("# ").strip())
        if title:
            return title
    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped:
            continue
        stripped = re.sub(r"^(?:>\s*)+", "", stripped)
        stripped = re.sub(r"^(?:[-*+]\s+|\d+[.)]\s+)", "", stripped)
        stripped = stripped.replace("**", "").replace("__", "").replace("`", "").strip()
        if stripped:
            return stripped[:80]
    return "未命名知识总结"


def build_faithful_summary(url: str = "", text: str = "",
                           uploads: list[tuple[bytes, str, str]] | None = None,
                           *, assets_dir: Path | None = None) -> dict:
    """忠实原文导入：链接按原文转 Markdown（图片落盘），文本原样保留，上传图片顺序嵌入。

    uploads 每项是 (bytes, 扩展名, 原文件名)。返回 {"title", "content", "warning"}。
    """
    url = (url or "").strip()
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    uploads = list(uploads or [])
    if not url and not text and not uploads:
        raise AIError("请粘贴文本、填写链接或上传图片")

    warnings: list[str] = []
    parts: list[str] = []
    title = ""
    slug = ""
    existing_images = 0

    if url:
        article = fetch_article(url, assets_dir=assets_dir)
        title = article["title"]
        slug = article["slug"]
        existing_images = article["image_count"]
        parts.append(article["markdown"])
        warnings.extend(article["warnings"])

    if text:
        if not title:
            title = _title_from_text(text)
            slug = slug_for_text(title, text)
            if re.match(r"^\s{0,3}#\s+\S", text):
                parts.append(text)
            else:
                parts.append(f"# {title}\n\n{text}")
        else:
            # 链接 + 粘贴文本：链接原文在前，粘贴内容按原样接在后面
            parts.append(text)

    if not title:
        title = "未命名知识总结"
        digest = hashlib.sha1(b"".join(item[0][:4096] for item in uploads)).hexdigest()[:10]
        slug = "notes-" + digest

    if uploads:
        folder = (Path(assets_dir) if assets_dir else ASSETS_DIR) / slug
        folder.mkdir(parents=True, exist_ok=True)
        blocks: list[str] = []
        idx = existing_images
        for raw, ext, filename in uploads:
            idx += 1
            ext = (ext or "").lower()
            if ext == ".jpeg":
                ext = ".jpg"
            saved = _save_image(raw, "", folder, f"{idx:02d}", fallback_ext=ext)
            if saved is None:
                idx -= 1
                warnings.append(f"图片「{filename}」是空白占位图，已跳过")
                continue
            if not saved:
                idx -= 1
                warnings.append(f"图片「{filename}」无法识别，已跳过")
                continue
            blocks.append(f"![图{idx}]({ASSETS_URL_PREFIX}/{slug}/{saved})")
        if blocks:
            parts.append("\n\n".join(blocks))

    # 各段内容已各自规范化：链接原文保持原有元信息换行，粘贴文本原样保留，不再整体改写
    content = "\n\n".join(part.strip("\n") for part in parts if part.strip())
    if not content.strip():
        raise AIError("没有可导入的内容")
    if len(content) > MAX_CONTENT_CHARS:
        raise AIError(f"原文约 {len(content)} 字，超过单篇知识总结上限 {MAX_CONTENT_CHARS} 字；"
                      f"请拆成几篇分别导入")
    return {"title": title, "content": content, "warning": "；".join(warnings)}