"""面经链接 → 正文纯文本（AI 一键导入的链接抓取能力）。

「AI 导入拆题」（importer）只接收文本：用户贴一个牛客 / 博客 / 公众号等
面经链接时，先由本模块把网页抓下来，剥掉导航、评论、广告，只留正文，再
和粘贴的文本、图片转录结果合并交给 importer 拆题。

只做规则抓取（不发 LLM、不花 token、不需要额外配置）：已知站点按内容
容器的 class 取正文，其余站点按「文本多、链接少」给每个块打分取最优块。
抓不到内容（需要登录、纯前端渲染、反爬）时抛 AIError，提示用户复制正文
粘贴，绝不静默返回半截垃圾。
"""

import gzip
import ipaddress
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
MIN_TEXT = 80                     # 少于这个长度认为没抓到正文

# 礼貌抓取的自我约束：写库是本地个人工具，但目标站点是用户日常在用的，
# 别因为反复点「解析」把人家当成爬虫。
MIN_HOST_INTERVAL = 2.0           # 同一域名两次抓取的间隔下限（秒）
CACHE_TTL = 600                   # 同一链接的抓取结果缓存时长（秒）
CACHE_MAX = 16                    # 缓存条目上限

_HOST_LOCK = threading.Lock()
_HOST_LAST: dict[str, float] = {}
_CACHE: dict[str, tuple[float, str]] = {}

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


def _pick_known(root) -> _Node | None:
    """命中已知站点的正文容器时返回它（取文字最多的那个）。"""
    best, best_len = None, 0
    for node in _walk(root):
        if node.tag == "#root":
            continue
        haystack = node.classes()
        if not haystack.strip():
            continue
        for name in KNOWN_CONTAINERS:
            if name.lower() in haystack.lower():
                size = len(_raw_text(node))
                if size > best_len:
                    best, best_len = node, size
                break
    return best if best_len >= MIN_TEXT else None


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


def extract_content(html: str) -> tuple[str, str]:
    """从 HTML 提取 (标题, 正文)。正文为空时返回空字符串。"""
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

    container = _pick_known(root) or _pick_generic(root) or root
    text = _normalize(_raw_text(container))
    if len(text) > MAX_TEXT:
        text = text[:MAX_TEXT].rstrip() + "\n…（正文过长，已截断）"
    return title, text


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


def _cache_get(url: str) -> str | None:
    hit = _CACHE.get(url)
    if hit is None:
        return None
    stamp, text = hit
    if time.monotonic() - stamp > CACHE_TTL:
        _CACHE.pop(url, None)
        return None
    return text


def _cache_put(url: str, text: str) -> None:
    if len(_CACHE) >= CACHE_MAX:
        oldest = min(_CACHE, key=lambda k: _CACHE[k][0])
        _CACHE.pop(oldest, None)
    _CACHE[url] = (time.monotonic(), text)


def fetch_url_text(url: str) -> str:
    """抓取链接并返回「标题 + 正文」纯文本；抓不到正文抛 AIError。

    同一链接在 CACHE_TTL 内重复解析直接用上次结果（重新点「解析」不会
    再去打扰对方站点一次）。
    """
    normalized = _check_url(url)
    cached = _cache_get(normalized)
    if cached is not None:
        return cached
    _throttle(urllib.parse.urlsplit(normalized).hostname or "")
    html = _fetch(normalized)
    title, text = extract_content(html)
    if len(text) < MIN_TEXT:
        raise AIError("没能从这个链接里提取到正文（页面可能需要登录、靠 JS 渲染，"
                      "或有反爬限制）；请打开页面复制正文后粘贴到文本框")
    header = f"来源链接：{normalized}"
    if title:
        header += f"\n标题：{title}"
    result = f"{header}\n\n{text}"
    _cache_put(normalized, result)
    return result
