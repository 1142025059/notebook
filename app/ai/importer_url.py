"""面经链接 → 正文文本 + 正文图片（AI 一键导入的链接抓取能力）。

「AI 导入拆题」（importer）只接收文本：用户贴一个牛客 / 博客 / 公众号等
面经链接时，先由本模块把网页抓下来，剥掉导航、评论、广告，只留正文；正文
里的图片（很多面经就是几张截图）再交给「AI 导入图片识别」转录成文本，最后
和粘贴的文本一起送进拆题。

只做规则抓取（抓页面本身不发 LLM、不需要额外配置）：已知站点按内容容器的
class 取正文，其余站点按「文本多、链接少」给每个块打分取最优块。图片识别
是单独一步，只有页面确实带正文图片时才会调用视觉模型。
抓不到内容（需要登录、纯前端渲染、反爬）时抛 AIError，提示用户复制正文粘贴，
绝不静默返回半截垃圾。
"""

import gzip
import ipaddress
import json
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

from .llm import AIError

TIMEOUT = 20                      # 秒；抓网页比调模型要求低，超时直接报错
MAX_BYTES = 3 * 1024 * 1024       # 抓取上限，超出只读前 3MB
MAX_TEXT = 60000                  # 提取正文上限（字符），避免把整站塞给模型
MIN_TEXT = 80                     # 少于这个长度、且没有正文图片时，认为没抓到正文

# 正文图片：下载后用「AI 导入图片识别」转录，单次导入最多这么多张
MAX_IMAGES = 5
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_IMAGE_TOTAL = 25 * 1024 * 1024
IMAGE_TYPES = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
}

# 礼貌抓取的自我约束：写库是本地个人工具，但目标站点是用户日常在用的，
# 别因为反复点「解析」把人家当成爬虫。
MIN_HOST_INTERVAL = 2.0           # 同一域名两次抓取的间隔下限（秒）
CACHE_TTL = 600                   # 同一链接的抓取结果缓存时长（秒）
CACHE_MAX = 16                    # 缓存条目上限

_HOST_LOCK = threading.Lock()
_HOST_LAST: dict[str, float] = {}
_CACHE: dict[str, tuple[float, dict]] = {}

# 下载过的正文图片也缓一手：拆题失败重试时不必再拉一遍（图床请求最慢）
IMAGE_CACHE_MAX_BYTES = 40 * 1024 * 1024
_IMG_LOCK = threading.Lock()
_IMG_CACHE: dict[str, tuple[float, bytes, str]] = {}

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

# 已知站点的正文容器（class / id 里含这些片段就优先取它），命中后不再走通用打分
KNOWN_CONTAINERS = (
    "feed-content-text",      # 牛客
    "rich_media_content",     # 微信公众号
    "js_content",             # 微信公众号
    "Post-RichText",          # 知乎回答
    "RichText",               # 知乎
    "article-content",        # 通用博客
    "entry-content",          # WordPress
    "post-content",           # 通用
    "article_content",        # CSDN
    "content_views",          # CSDN
    "markdown-body",          # GitHub / 掘金 / 各类渲染
    "blog-content-box",       # CSDN 旧版
    "ne-viewer-body",         # 掘金
)

# 整棵子树丢弃的标签：这些里的文字都不是正文
DROP_TAGS = {
    "script", "style", "noscript", "svg", "canvas", "iframe", "template",
    "nav", "header", "footer", "aside", "form", "button", "select", "textarea",
    "figcaption", "time",
}

# 段落级标签：前后补换行，保证段落不被粘成一坨
BLOCK_TAGS = {
    "p", "div", "section", "article", "main", "br", "li", "ul", "ol", "tr",
    "table", "blockquote", "pre", "h1", "h2", "h3", "h4", "h5", "h6", "dd", "dt",
}

VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
    "param", "source", "track", "wbr",
}

# 允许作为正文容器的标签（打分只在块级元素里挑，不挑 span/a）
CANDIDATE_TAGS = {"div", "article", "main", "section", "td", "body"}


class _Node:
    __slots__ = ("tag", "attrs", "children", "parent")

    def __init__(self, tag: str, attrs: dict | None = None, parent=None):
        self.tag = tag
        self.attrs = attrs or {}
        self.children: list = []
        self.parent = parent

    def classes(self) -> str:
        return (self.attrs.get("class") or "") + " " + (self.attrs.get("id") or "")


class _TreeBuilder(HTMLParser):
    """把 HTML 拍成一棵极简树；容错优先，标签不配对也不抛错。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node("#root")
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = _Node(tag, {k: (v or "") for k, v in attrs}, self.stack[-1])
        self.stack[-1].children.append(node)
        if tag not in VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.stack[-1].children.append(_Node(tag, {k: (v or "") for k, v in attrs},
                                             self.stack[-1]))

    def handle_endtag(self, tag):
        # 从栈顶往回找同名标签，找不到就忽略这个结束标签
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                return

    def handle_data(self, data):
        self.stack[-1].children.append(data)


def _walk(node):
    yield node
    for child in node.children:
        if isinstance(child, _Node):
            yield from _walk(child)


def _raw_text(node, skip_links: bool = False) -> str:
    """取节点下的可见文字；skip_links=True 时跳过 <a> 里的文字（导航/标签）。"""
    out: list[str] = []

    def walk(n):
        for child in n.children:
            if isinstance(child, str):
                out.append(child)
            elif child.tag in DROP_TAGS:
                continue
            elif skip_links and child.tag == "a":
                continue
            elif child.tag == "br":
                out.append("\n")
            else:
                block = child.tag in BLOCK_TAGS
                if block:
                    out.append("\n")
                walk(child)
                if block:
                    out.append("\n")

    walk(node)
    return "".join(out)


def _normalize(text: str) -> str:
    """统一换行、压掉行内多余空白与连续空行。"""
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ")
    lines = []
    for line in text.split("\n"):
        line = re.sub(r"[ \t\f\v]+", " ", line).strip()
        if line:
            lines.append(line)
        elif lines and lines[-1] != "":
            lines.append("")
    while lines and lines[-1] == "":
        lines.pop()
    return "\n".join(lines)


def _known_containers(root) -> list[_Node]:
    """按文档顺序返回所有命中的已知容器（嵌套的只留外层，避免同一段重复出现）。

    详情页里第一个才是正文，同一页面后面还会有「相关推荐」卡片带上同名
    class；按「文字最多」选会选到别人的帖子（正文是纯图时尤其明显：自己的
    正文只有几个话题标签，推荐帖反而是整段文字）。
    """
    found: list[_Node] = []
    for node in _walk(root):
        if node.tag == "#root":
            continue
        haystack = node.classes()
        if not haystack.strip():
            continue
        if not any(name.lower() in haystack.lower() for name in KNOWN_CONTAINERS):
            continue
        if any(id(hit) in _ancestors(node) for hit in found):
            continue        # 已经收过它的外层容器
        found.append(node)
    return found


def _ancestors(node) -> set[int]:
    """节点自身及所有祖先的 id 集合，用来判断嵌套。"""
    ids, cur = set(), node
    while cur is not None:
        ids.add(id(cur))
        cur = cur.parent
    return ids


def _pick_generic(root) -> _Node | None:
    """通用兜底：按「纯文字多、链接文字少」打分，取分数最高块。"""
    scored: list[tuple[int, _Node]] = []
    for node in _walk(root):
        if node.tag not in CANDIDATE_TAGS:
            continue
        text = _raw_text(node)
        if len(text) < MIN_TEXT:
            continue
        link_len = len(_raw_text(node, skip_links=False)) - len(_raw_text(node, skip_links=True))
        score = len(text) - 2 * link_len
        scored.append((score, node))
    if not scored:
        return None

    best_score = max(s for s, _ in scored)
    # 分数接近时取文字更少的那个：通常就是内容块本身，而不是包着导航的外层
    close = [(len(_raw_text(n)), n) for s, n in scored if s >= best_score * 0.8]
    return min(close, key=lambda pair: pair[0])[1]


# ---------- 正文图片 ----------

# 头像、图标、logo 这类小图不算正文；有宽高属性时按尺寸过滤，没有时按文件名兜一层
_TINY_IMAGE_KEYS = ("avatar", "logo", "icon", "emoji", "badge", "qrcode")


def _abs_url(src: str, base: str) -> str:
    src = (src or "").strip()
    if not src or src.startswith(("data:", "javascript:", "blob:", "#")):
        return ""
    if src.startswith("//"):
        return "https:" + src
    if src.startswith(("http://", "https://")):
        return src
    if base:
        return urllib.parse.urljoin(base, src)
    return ""


def _images_in(node, base: str = "") -> list[str]:
    """取容器内的正文图片（按文档顺序、去重，过滤明显的小图标）。"""
    urls: list[str] = []
    for child in _walk(node):
        if child.tag != "img":
            continue
        url = _abs_url(child.attrs.get("src") or child.attrs.get("data-src") or "", base)
        if not url:
            continue
        try:
            width = int(child.attrs.get("width") or 0)
            height = int(child.attrs.get("height") or 0)
        except ValueError:
            width = height = 0
        if 0 < width < 100 and 0 < height < 100:
            continue
        if any(key in url.lower() for key in _TINY_IMAGE_KEYS):
            continue
        if url not in urls:
            urls.append(url)
        if len(urls) >= MAX_IMAGES:
            break
    return urls


def _state_json(html: str, marker: str = "window.__INITIAL_STATE__") -> dict | None:
    """把 SSR 塞在 <script> 里的状态 JSON 抠出来（按括号配对，跳过字符串内容）。"""
    start = html.find(marker)
    if start < 0:
        return None
    start = html.find("{", start + len(marker))
    if start < 0:
        return None
    depth, in_str, esc = 0, False, False
    for i in range(start, min(len(html), start + MAX_BYTES)):
        ch = html[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(html[start:i + 1])
                except ValueError:
                    return None
    return None


def _norm_key(text: str) -> str:
    """归一化标题/ID：去空白与标点、转小写，方便跨来源比较。"""
    return re.sub(r"[\s\W_]+", "", text or "", flags=re.UNICODE).lower()


def _title_keys(title: str) -> set[str]:
    """标题的候选比较键。页面 <title> 常带「_牛客网」后缀，两种写法都收。"""
    title = (title or "").strip()
    keys = {_norm_key(title)}
    if "_" in title:
        keys.add(_norm_key(title.split("_")[0]))
    return {key for key in keys if key}


def _detail_id(url: str) -> str:
    """从详情页链接里取帖子 ID（牛客是 /feed/main/detail/<uuid>）。"""
    if not url:
        return ""
    segments = [seg for seg in urllib.parse.urlsplit(url).path.split("/") if seg]
    return segments[-1].lower() if segments else ""


# SSR 状态里「别人的帖子」所在的子树：正文图片绝不能从这里取。
# 牛客详情页的 window.__INITIAL_STATE__ 里除了当前帖子（contentData），
# 还塞了 similarRecommend / hotList / adList 等一整片推荐内容，
# 其中任何一篇带图都会带着 imgMoment —— 认错一篇，视觉模型就会把别人的
# 面经截图转录进来，拆出一堆毫不相干的题目。
_RECOMMEND_KEYS = (
    "similarrecommend", "recommend", "hotlist", "hotsubject", "adlist",
    "commentlist", "related", "guess", "sidebar", "rank",
)


def _state_images(html: str, title: str = "", url: str = "") -> list[str]:
    """牛客这类站点：正文图片不渲染成 <img>，而是放在 SSR 状态的 imgMoment 里。

    同一份状态里还有「相关推荐」帖，必须确认图片属于当前帖子才用：
    优先按链接里的帖子 ID 精确匹配，其次按标题匹配（都只在非推荐子树里找）；
    都没有时，只有「非推荐子树里唯一一个带图帖子」才采用。宁可不识别图，
    也不能把别人的面经截图转录进来。
    """
    state = _state_json(html)
    if not state:
        return []
    want_id = _detail_id(url)
    want_titles = _title_keys(title)
    hits: list[tuple[int, int, list[str]]] = []       # (优先级, 出现顺序, 图片)

    def urls_of(node: dict) -> list[str]:
        urls: list[str] = []
        for item in node.get("imgMoment") or []:
            if not isinstance(item, dict):
                continue
            src = _abs_url(item.get("src") or "", "")
            if src and src not in urls:
                urls.append(src)
        return urls

    def walk(node, in_recommend: bool):
        if isinstance(node, dict):
            moment = node.get("imgMoment")
            if isinstance(moment, list) and moment:
                urls = urls_of(node)
                if urls:
                    ident = str(node.get("uuid") or node.get("id") or "").lower()
                    post_titles = _title_keys(str(node.get("title") or ""))
                    if want_id and ident == want_id:
                        rank = 2
                    elif not in_recommend and want_titles & post_titles:
                        rank = 1
                    elif not in_recommend:
                        rank = 0
                    else:
                        rank = -1
                    if rank >= 0:
                        hits.append((rank, len(hits), urls))
            for key, value in node.items():
                child_recommend = in_recommend or any(
                    name in key.lower() for name in _RECOMMEND_KEYS)
                walk(value, child_recommend)
        elif isinstance(node, list):
            for value in node:
                walk(value, in_recommend)

    walk(state, False)
    if not hits:
        return []
    # 优先级最高的那批：ID 命中 > 标题命中 > 兜底；同级且都是兜底时要求唯一
    best = max(rank for rank, _order, _urls in hits)
    picked = [urls for rank, _order, urls in hits if rank == best]
    if best == 0 and len(picked) > 1:
        return []
    return picked[0][:MAX_IMAGES]


def _container_kind(node) -> str:
    """容器签名（class/id 去掉数字与分隔符），用来判断两个容器是不是同一类渲染块。"""
    return re.sub(r"[\d_\-\s]+", "", node.classes().lower())


def extract_page(html: str, base_url: str = "") -> dict:
    """从 HTML 提取 {title, text, images}；正文与图片都为空时返回空 text。"""
    builder = _TreeBuilder()
    builder.feed(html)
    builder.close()
    root = builder.root

    title = ""
    for node in _walk(root):
        if node.tag == "title":
            title = _normalize(_raw_text(node))
            break
    if not title:
        for node in _walk(root):
            if node.tag == "h1":
                title = _normalize(_raw_text(node))
                break

    candidates = _known_containers(root)
    if candidates:
        container = candidates[0]
    else:
        container = _pick_generic(root) or root
    text = _normalize(_raw_text(container))
    images = _state_images(html, title, base_url) or _images_in(container, base_url)

    # 第一个容器既没字也没图（只是占位/标题区）时，退回同类容器里文字最多的那个。
    # 只在「同类」里退：牛客详情页的推荐帖是另一类容器（feed-post-content-<id>），
    # 正文短又没图时退到它上面，等于把别人的面经当成自己的正文。
    if candidates and len(text) < MIN_TEXT and not images:
        kind = _container_kind(candidates[0])
        same_kind = [n for n in candidates[1:] if _container_kind(n) == kind]
        if same_kind:
            alt = max(same_kind, key=lambda node: len(_raw_text(node)))
            alt_text = _normalize(_raw_text(alt))
            if len(alt_text) > len(text):
                container, text = alt, alt_text
                images = _images_in(container, base_url)

    if len(text) > MAX_TEXT:
        text = text[:MAX_TEXT].rstrip() + "\n…（正文过长，已截断）"
    return {"title": title, "text": text, "images": images}


def extract_content(html: str) -> tuple[str, str]:
    """从 HTML 提取 (标题, 正文)。正文为空时返回空字符串。"""
    page = extract_page(html)
    return page["title"], page["text"]


def _check_url(url: str) -> str:
    """校验并规范化 URL；只允许 http/https 且指向公网地址。"""
    raw = (url or "").strip()
    if not raw:
        raise AIError("链接为空")
    if "://" not in raw:
        raw = "https://" + raw
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme not in ("http", "https"):
        raise AIError("只支持 http / https 链接")
    host = parsed.hostname or ""
    if not host:
        raise AIError("链接里没有有效的域名")
    lowered = host.lower()
    if lowered in ("localhost", "127.0.0.1", "0.0.0.0", "::1") or lowered.endswith(".local"):
        raise AIError("不支持抓取本机 / 内网地址")
    try:
        ip = ipaddress.ip_address(lowered)
    except ValueError:
        ip = None
    if ip is not None and (ip.is_private or ip.is_loopback or ip.is_link_local
                          or ip.is_reserved or ip.is_multicast):
        raise AIError("不支持抓取本机 / 内网地址")
    return urllib.parse.urlunsplit(parsed._replace(fragment=""))


def _decode(body: bytes, charset: str | None) -> str:
    if not charset:
        head = body[:2048].decode("ascii", errors="ignore")
        m = re.search(r'charset=["\']?([\w-]+)', head, re.I)
        charset = m.group(1) if m else "utf-8"
    try:
        return body.decode(charset, errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


def _fetch(url: str) -> str:
    """抓取网页 HTML（直连，不走系统代理）。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    })
    try:
        with opener.open(req, timeout=TIMEOUT) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if ctype and not any(t in ctype for t in ("html", "text/plain", "xml")):
                raise AIError(f"这个链接返回的不是网页（{ctype.split(';')[0]}），"
                              f"请复制正文后粘贴")
            body = resp.read(MAX_BYTES + 1)
            if (resp.headers.get("Content-Encoding") or "").lower() == "gzip":
                try:
                    body = gzip.decompress(body)
                except OSError:
                    pass
            charset = resp.headers.get_content_charset()
    except AIError:
        raise
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403, 404, 412):
            raise AIError(f"链接抓取失败（HTTP {exc.code}），可能需要登录或已被删除；"
                          f"请打开页面复制正文后粘贴")
        raise AIError(f"链接抓取失败（HTTP {exc.code}）：请稍后重试或直接粘贴正文")
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, socket.gaierror):
            raise AIError("链接域名解析失败，检查网址是否正确")
        if isinstance(reason, socket.timeout) or "timed out" in str(reason):
            raise AIError(f"链接抓取超时（{TIMEOUT} 秒），请稍后重试或直接粘贴正文")
        raise AIError(f"链接抓取失败：{str(reason)[:120] or type(reason).__name__}")
    except (socket.timeout, TimeoutError):
        raise AIError(f"链接抓取超时（{TIMEOUT} 秒），请稍后重试或直接粘贴正文")
    except Exception as exc:  # noqa: BLE001 - 兜底成可读错误，别把栈甩给用户
        raise AIError(f"链接抓取失败：{str(exc)[:120] or type(exc).__name__}")
    return _decode(body, charset)


def _throttle(host: str) -> None:
    """同一域名两次抓取至少间隔 MIN_HOST_INTERVAL，避免连点造成的请求突发。"""
    with _HOST_LOCK:
        now_mono = time.monotonic()
        last = _HOST_LAST.get(host)
        wait = 0.0
        if last is not None:
            wait = MIN_HOST_INTERVAL - (now_mono - last)
        if wait > 0:
            time.sleep(min(wait, MIN_HOST_INTERVAL))
        _HOST_LAST[host] = time.monotonic()


def _cache_get(url: str) -> dict | None:
    hit = _CACHE.get(url)
    if hit is None:
        return None
    stamp, page = hit
    if time.monotonic() - stamp > CACHE_TTL:
        _CACHE.pop(url, None)
        return None
    return page


def _cache_put(url: str, page: dict) -> None:
    if len(_CACHE) >= CACHE_MAX:
        oldest = min(_CACHE, key=lambda k: _CACHE[k][0])
        _CACHE.pop(oldest, None)
    _CACHE[url] = (time.monotonic(), page)


def fetch_page(url: str) -> dict:
    """抓取链接并提取 {url, title, text, images}；正文和图片都拿不到时抛 AIError。

    同一链接在 CACHE_TTL 内重复解析直接用上次结果（重新点「解析」不会
    再去打扰对方站点一次）。
    """
    normalized = _check_url(url)
    cached = _cache_get(normalized)
    if cached is not None:
        return cached
    _throttle(urllib.parse.urlsplit(normalized).hostname or "")
    html = _fetch(normalized)
    page = extract_page(html, normalized)
    page["url"] = normalized
    if len(page["text"]) < MIN_TEXT and not page["images"]:
        raise AIError("没能从这个链接里提取到正文（页面可能需要登录、靠 JS 渲染，"
                      "或有反爬限制）；请打开页面复制正文后粘贴到文本框")
    _cache_put(normalized, page)
    return page


def page_as_text(page: dict) -> str:
    """把抓取结果拼成给拆题模型看的文本（图片另外走视觉模型转录）。"""
    header = f"来源链接：{page['url']}"
    if page["title"]:
        header += f"\n标题：{page['title']}"
    body = page["text"]
    if not body and page["images"]:
        header += f"\n（正文是 {len(page['images'])} 张图片，已交给图片识别转录）"
    return f"{header}\n\n{body}".rstrip()


def fetch_url_text(url: str) -> str:
    """抓取链接并返回「标题 + 正文」纯文本（不含图片内容）。"""
    return page_as_text(fetch_page(url))


def _image_cache_get(url: str) -> tuple[bytes, str] | None:
    with _IMG_LOCK:
        hit = _IMG_CACHE.get(url)
        if hit is None:
            return None
        stamp, data, ext = hit
        if time.monotonic() - stamp > CACHE_TTL:
            _IMG_CACHE.pop(url, None)
            return None
        return data, ext


def _image_cache_put(url: str, data: bytes, ext: str) -> None:
    with _IMG_LOCK:
        _IMG_CACHE[url] = (time.monotonic(), data, ext)
        total = sum(len(item[1]) for item in _IMG_CACHE.values())
        while total > IMAGE_CACHE_MAX_BYTES and len(_IMG_CACHE) > 1:
            oldest = min(_IMG_CACHE, key=lambda key: _IMG_CACHE[key][0])
            total -= len(_IMG_CACHE.pop(oldest)[1])


def _fetch_image(url: str, referer: str = "") -> tuple[bytes, str] | None:
    """下载一张正文图片，返回 (bytes, 扩展名)；不是图片或太大的跳过。"""
    cached = _image_cache_get(url)
    if cached is not None:
        return cached
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    headers = {"User-Agent": UA, "Accept": "image/*,*/*;q=0.8"}
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    try:
        with opener.open(req, timeout=TIMEOUT) as resp:
            ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            ext = IMAGE_TYPES.get(ctype)
            if ext is None:
                return None
            data = resp.read(MAX_IMAGE_BYTES + 1)
            if len(data) > MAX_IMAGE_BYTES or not data:
                return None
            _image_cache_put(url, data, ext)
            return data, ext
    except Exception:      # noqa: BLE001 - 单张图失败不该毁掉整次导入
        return None


def fetch_images(urls: list[str], referer: str = "") -> list[tuple[bytes, str]]:
    """下载正文图片（顺序保留、失败跳过、总量封顶）。

    调用方随后把这些图片交给「AI 导入图片识别」转录——那一步才产生模型
    调用，这里只做 HTTP。
    """
    shots: list[tuple[bytes, str]] = []
    total = 0
    for url in urls[:MAX_IMAGES]:
        normalized = _abs_url(url, referer)
        if not normalized:
            continue
        try:
            normalized = _check_url(normalized)
        except AIError:
            continue
        _throttle(urllib.parse.urlsplit(normalized).hostname or "")
        got = _fetch_image(normalized, referer)
        if got is None:
            continue
        total += len(got[0])
        if total > MAX_IMAGE_TOTAL:
            break
        shots.append(got)
    return shots
