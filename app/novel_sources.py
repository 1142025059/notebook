"""多源小说解析：动态识别目录与正文来源，不绑定单一站点。

识别流程（只用页面结构与通用规则，不含任何站点专属正文规则）：
1. 先试传统 HTML 目录（`#toc-list` 等，兼容原有站点与已有测试）；
2. 否则从目录页 HTML 里按「同一书目路径下的同构链接」聚类出章节目录；
3. 章节页先按通用候选选择器 + 段落字数打分提取 HTML 正文容器；
4. HTML 正文过短（SPA / 前端渲染站点）时，从页面脚本里发现同源章节 JSON 接口，
   按通用字段名（content / body / text / paragraphs 等）读取正文。

站点隔离只依赖域名 `site_key(url)`，不同站点的任务与限速互不干扰。
"""
import html as html_lib
import json
import re
import threading
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, urlunsplit

from . import novels as novel_service

MIN_TEXT = novel_service.MIN_CHAPTER_CHARS
SKIP_TAGS = frozenset(("script", "style", "ins", "iframe", "noscript",
                       "svg", "button", "form", "nav", "header", "footer"))
CONTENT_ID_RE = re.compile(
    r"(?:^|[-_])(neirong|content|chaptertext|chaptercontent|chapterbody|article|txt|text)$",
    re.IGNORECASE)
CONTENT_CLASS_RE = re.compile(
    r"(?:reader-columns|reader-content|chapter-content|chapter-body|chapter-text|"
    r"article-content|book-content|content-text|content-body|entry-content|novel-content)",
    re.IGNORECASE)
NAV_TITLES = frozenset(("目录", "首页", "上一章", "下一章", "加入书架", "开始阅读",
                        "展开全部", "查看更多", "返回", "更多", "书评", "详情"))
STATIC_EXT = (".css", ".js", ".png", ".jpg", ".jpeg", ".gif", ".webp",
              ".ico", ".xml", ".json", ".svg", ".woff", ".woff2", ".txt")
JSON_TEXT_KEYS = ("content", "body", "text", "html", "chapterContent", "paragraphs")
MAX_SCRIPT_CHUNKS = 12


class SourceError(RuntimeError):
    """源站结构无法识别时的可读错误。"""


def site_key(url: str) -> str:
    """取站点主域名作为隔离键：www.a.com 与 a.com 视为同一站点。"""
    try:
        host = (urlsplit(url or "").hostname or "").lower().strip(".")
    except ValueError:
        return ""
    if host.startswith("www."):
        host = host[4:]
    parts = host.split(".")
    if len(parts) <= 2:
        return host
    # com.cn / net.cn / org.cn / edu.cn / gov.cn 等二级公共后缀保留三段
    if parts[-2] in ("com", "net", "org", "edu", "gov", "co") and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _clean_meta(text: str) -> str:
    return novel_service._collapse(html_lib.unescape(text or ""))


def _norm_title(text: str) -> str:
    return "".join((text or "").split())


def _is_blocked(exc: Exception) -> bool:
    """源站 403 / 429：探测与发现阶段也不能悄悄当「接口不存在」吞掉。"""
    return getattr(exc, "status", None) in (403, 429)


class _IndexParser(HTMLParser):
    """提取目录页标题/作者/简介元信息与所有章节候选链接。"""

    def __init__(self, base_url: str):
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.h1: list[str] = []
        self._h1_on = False
        self._h1_buf: list[str] = []
        self.metas: dict[str, str] = {}
        self.links: list[tuple[str, str]] = []
        self.scripts: list[str] = []
        self.ld_json: list[str] = []
        self._ld_on = False
        self._ld_buf: list[str] = []
        self._link_href: str | None = None
        self._link_text: list[str] = []

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        if tag == "h1":
            self._h1_on, self._h1_buf = True, []
        elif tag == "meta":
            key = (attr.get("property") or attr.get("name") or "").lower()
            if key and attr.get("content"):
                self.metas[key] = attr["content"]
        elif tag == "a":
            href = (attr.get("href") or "").strip()
            if href and not href.startswith(("javascript:", "mailto:", "#")):
                self._link_href = urljoin(self.base_url, href)
                self._link_text = []
        elif tag == "script":
            src = (attr.get("src") or "").strip()
            if src:
                self.scripts.append(urljoin(self.base_url, src))
            if "ld+json" in (attr.get("type") or "").lower():
                self._ld_on, self._ld_buf = True, []

    def handle_endtag(self, tag):
        if tag == "h1" and self._h1_on:
            self._h1_on = False
            text = _clean_meta("".join(self._h1_buf))
            if text:
                self.h1.append(text)
        elif tag == "a" and self._link_href is not None:
            self.links.append((self._link_href, _clean_meta("".join(self._link_text))))
            self._link_href, self._link_text = None, []
        elif tag == "script" and self._ld_on:
            self._ld_on = False
            self.ld_json.append("".join(self._ld_buf))

    def handle_data(self, data):
        if self._h1_on:
            self._h1_buf.append(data)
        if self._link_href is not None:
            self._link_text.append(data)
        if self._ld_on:
            self._ld_buf.append(data)


def _meta_info(p: _IndexParser) -> dict:
    """从 h1 / og / JSON-LD 里取通用元信息。"""
    og_title = _clean_meta(p.metas.get("og:title"))
    # og:title 常拼上站点名后缀（"书名 - 作者 - 在线阅读 - XX网"），h1 更干净
    title = _clean_meta(p.h1[0] if p.h1 else re.split(r"\s+[-_|—]\s+", og_title)[0])
    author = _clean_meta(p.metas.get("author") or p.metas.get("article:author") or "")
    description = _clean_meta(p.metas.get("og:description") or p.metas.get("description") or "")
    for raw in p.ld_json:
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        items = data if isinstance(data, list) else [data]
        for item in items:
            if not isinstance(item, dict):
                continue
            kind = str(item.get("@type") or "")
            if kind in ("Book", "Article", "WebPage"):
                title = title or _clean_meta(str(item.get("name") or item.get("headline") or ""))
                description = description or _clean_meta(str(item.get("description") or ""))
                a = item.get("author")
                if isinstance(a, dict):
                    author = author or _clean_meta(str(a.get("name") or ""))
                elif isinstance(a, list) and a and isinstance(a[0], dict):
                    author = author or _clean_meta(str(a[0].get("name") or ""))
                elif isinstance(a, str):
                    author = author or _clean_meta(a)
    return {"title": title[:200], "author": author[:100], "description": description[:4000]}


def _path_pattern(tail: str) -> str:
    """把路径里的长十六进制 / 数字段归一成 #，用来给同构章节链接聚类。"""
    pat = re.sub(r"[0-9a-f]{8,}", "#", tail, flags=re.IGNORECASE)
    return re.sub(r"\d+", "#", pat)


def parse_generic_index(html: str, url: str) -> dict:
    """按同构链接聚类从任意 HTML 目录页抽取 {title, author, description, chapters}。"""
    p = _IndexParser(url)
    p.feed(html or "")
    p.close()
    split = urlsplit(url)
    prefix = split.path.rstrip("/") + "/"
    groups: dict[str, list[tuple[str, str]]] = {}
    seen: set[str] = set()
    for href, text in p.links:
        parts = urlsplit(href)
        if parts.netloc != split.netloc or not parts.path.startswith(prefix):
            continue
        tail = parts.path[len(prefix):].strip("/")
        if not tail or tail.lower().endswith(STATIC_EXT):
            continue
        if href in seen:
            continue
        seen.add(href)
        groups.setdefault(_path_pattern(tail), []).append((href, text))
    if not groups:
        return {**_meta_info(p), "chapters": []}
    pattern, candidates = max(groups.items(), key=lambda kv: len(kv[1]))
    # 链接太少则不是目录页
    if len(candidates) < 3:
        return {**_meta_info(p), "chapters": []}
    chapters: list[dict] = []
    for href, text in candidates:
        if not text or text in NAV_TITLES or len(text) > 200:
            continue
        text = re.sub(r"\d+\s*字\s*$", "", text).strip()
        chapters.append({"idx": len(chapters) + 1, "url": href, "title": text})
    return {**_meta_info(p), "chapters": chapters, "pattern": pattern}


class _ContentParser(HTMLParser):
    """按候选 id/class 收集正文块，取文字最多的一块作为正文。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocks: list[tuple[int, str]] = []
        self.h1 = ""
        self._h1_on = False
        self._h1_buf: list[str] = []
        self._skip = 0
        self._active: list[dict] = []

    def _match(self, tag, attr) -> bool:
        ident = str(attr.get("id") or "")
        cls = str(attr.get("class") or "")
        if tag == "article":
            return True
        return bool(CONTENT_ID_RE.search(ident) or CONTENT_CLASS_RE.search(cls))

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        if tag == "h1" and not self.h1:
            self._h1_on, self._h1_buf = True, []
        if tag in SKIP_TAGS:
            self._skip += 1
            return
        if self._skip:
            return
        for block in self._active:
            block["depth"] += 1
        if self._match(tag, attr):
            self._active.append({"tag": tag, "depth": 1, "parts": []})
        if tag == "br":
            for block in self._active:
                block["parts"].append("\n")

    def handle_endtag(self, tag):
        if tag == "h1" and self._h1_on:
            self._h1_on = False
            self.h1 = _clean_meta("".join(self._h1_buf))
        if tag in SKIP_TAGS:
            self._skip = max(0, self._skip - 1)
            return
        for block in list(self._active):
            block["depth"] -= 1
            if block["depth"] <= 0:
                self._active.remove(block)
                raw = "".join(block["parts"])
                cleaned = novel_service.clean_chapter_text(raw)
                score = novel_service.count_words(cleaned)
                if score:
                    self.blocks.append((score, cleaned))

    def handle_data(self, data):
        if self._h1_on:
            self._h1_buf.append(data)
        if not self._skip:
            for block in self._active:
                block["parts"].append(data)


def parse_generic_chapter(html: str) -> dict:
    """返回 {found, title, text}：从通用正文容器中挑文字最多的一块。"""
    p = _ContentParser()
    p.feed(html or "")
    p.close()
    if not p.blocks:
        return {"found": False, "title": p.h1, "text": ""}
    score, text = max(p.blocks, key=lambda x: x[0])
    return {"found": score >= MIN_TEXT, "title": p.h1, "text": text}


def _extract_json_text(payload, entry_title: str, min_chars: int = MIN_TEXT):
    """从 JSON 章节响应里按通用字段名取正文与标题；min_chars 供探测阶段放宽。"""
    if not isinstance(payload, dict):
        return None
    text = ""
    for key in JSON_TEXT_KEYS:
        val = payload.get(key)
        if isinstance(val, list):
            val = "\n".join(str(x) for x in val)
        if isinstance(val, str) and novel_service.count_words(val) >= max(1, min_chars):
            text = val
            break
    if not text:
        return None
    if re.search(r"<[a-zA-Z][^>]*>", text):
        text = re.sub(r"<(?:br|/p|/div|/li)[^>]*>", "\n", text, flags=re.IGNORECASE)
        text = html_lib.unescape(re.sub(r"<[^>]+>", "", text))
    title = _clean_meta(str(payload.get("title") or payload.get("chapterTitle") or entry_title))
    return {"title": title, "text": text}


def _build_api_urls(template: str, chapter_url: str, origin: str) -> list[str]:
    """把接口模板里的占位符换成章节 id，生成候选接口地址。"""
    tail = urlsplit(chapter_url).path.rstrip("/").split("/")[-1]
    candidates: list[str] = []
    # 模板里常见 ${encodeURIComponent(x)} / ${x} / {{id}} / :id
    pat = r"\$\{encodeURIComponent\([^)]*\)\}|\$\{[^}]+\}|\{\{[^}]+\}\}|:[A-Za-z_]\w*"
    rendered = re.sub(pat, tail, template)
    if rendered != template and "api/" in rendered:
        url = urljoin(origin + "/", rendered.lstrip("/"))
        if "?" not in url:
            url += "?navigation=1"
        candidates.append(url)
    return candidates


def discover_chapter_api(client, scripts: list[str], chapter_url: str,
                         retries: int = 3, scan_scripts: bool = True) -> str | None:
    """从同源 JS 脚本中发现章节 JSON 接口模板；返回可直接请求的 URL 模板。"""
    from .novel_import import fetch_html

    split = urlsplit(chapter_url)
    origin = f"{split.scheme}://{split.netloc}"
    same_origin = [s for s in scripts if urlsplit(s).netloc == split.netloc and ".js" in s]
    tail = split.path.rstrip("/").split("/")[-1]
    # 先试常见 REST 约定（每次一两个请求），命中就不用扫脚本
    for path in (f"/api/chapters/{tail}?navigation=1", f"/api/chapter/{tail}"):
        try:
            data = json.loads(fetch_html(client, origin + path, retries=1))
            if _extract_json_text(data, "", min_chars=1) is not None:
                return path.replace(tail, "${id}")
        except Exception as exc:  # noqa: BLE001
            if _is_blocked(exc):
                raise
            continue
    if not scan_scripts:
        return None
    for src in same_origin[:MAX_SCRIPT_CHUNKS]:
        try:
            code = fetch_html(client, src, retries=1)
        except Exception as exc:  # noqa: BLE001 - 脚本非关键路径，失败继续
            if _is_blocked(exc):
                raise
            continue
        for m in re.finditer(r'["\'`](/[^"\'`\s]{0,80}(?:chapters?|chapter)[^"\'`\s]{0,80})["\'`]',
                             code, re.IGNORECASE):
            raw = m.group(1)
            if "api/" not in raw and not raw.startswith("/api"):
                continue
            # 只保留带 id 占位符的模板
            if not re.search(r"\$\{|:\w+|\{\{", raw):
                continue
            for candidate in _build_api_urls(raw, chapter_url, origin):
                try:
                    probe = fetch_html(client, candidate, retries=1)
                    data = json.loads(probe)
                    if _extract_json_text(data, "", min_chars=1) is not None:
                        return raw
                except Exception as exc:  # noqa: BLE001
                    if _is_blocked(exc):
                        raise
                    continue
    return None


def _catalog_from_api(client, url: str, html_chapters: list[dict],
                      retries: int = 3) -> list[dict] | None:
    """探测同源目录 JSON 接口，拿到比静态 HTML 更完整的章节列表。

    只认通用字段：`rows` / `chapters` / `list` 列表，元素含 `id` 与 `title`；
    章节页地址沿用目录页里已发现的 HTML 链接形状。
    """
    from .novel_import import fetch_html

    split = urlsplit(url)
    origin = f"{split.scheme}://{split.netloc}"
    segments = [s for s in split.path.split("/") if s]
    ids = [s for s in segments if re.fullmatch(r"[0-9a-fA-F]{16,}|[0-9]{3,}", s)]
    book_id = ids[0] if ids else (segments[-1] if segments else "")
    if not book_id:
        return None
    api_candidates = [f"{origin}/api/books/{book_id}/catalog",
                      f"{origin}/api/book/{book_id}/catalog"]
    data = None
    for api in api_candidates:
        try:
            data = json.loads(fetch_html(client, api + "?offset=0&limit=500", retries=1))
            break
        except Exception as exc:  # noqa: BLE001
            if _is_blocked(exc):
                raise
            continue
    if not isinstance(data, dict):
        return None
    rows = next((data[k] for k in ("rows", "chapters", "list", "items")
                 if isinstance(data.get(k), list)), None)
    if not rows or not isinstance(rows[0], dict) or not rows[0].get("id"):
        return None
    # 目录页里的链接形状：/book/<bookId>/<chapterId>
    link_template = None
    for entry in html_chapters[:5]:
        epath = urlsplit(entry["url"]).path
        if book_id in epath:
            tail = epath.split(book_id, 1)[1].strip("/")
            head = epath.split(book_id, 1)[0] + book_id
            if re.fullmatch(r"[0-9a-fA-F]{16,}|\d+", tail.split("/")[-1]):
                link_template = head + "/{id}"
                break
    if link_template is None:
        link_template = (split.path.rstrip("/") + "/{id}") if segments else "/{id}"

    def _order_key(row):
        num = row.get("chapter_number") or row.get("chapterIndex") or row.get("index")
        return (0, int(num)) if isinstance(num, (int, float)) else (1, 0)

    chapters: list[dict] = []
    for row in sorted(rows, key=_order_key):
        title = _clean_meta(str(row.get("title") or ""))
        if not title:
            continue
        title = re.sub(r"\d+\s*字\s*$", "", title).strip()
        chapters.append({
            "idx": len(chapters) + 1,
            "url": urljoin(origin, link_template.format(id=row["id"])),
            "title": title,
        })
    return chapters or None


class Source:
    """一个站点的导入来源：目录 + 章节正文提取策略（按任务缓存）。"""

    def __init__(self, *, site: str, url: str, info: dict, chapters: list[dict],
                 strict_title: bool = False, scripts: list[str] | None = None):
        self.site = site
        self.url = url
        self.info = info
        self.chapters = chapters
        self.strict_title = strict_title
        self.scripts = scripts or []
        self._api_template: str | None = None
        self._use_json = False
        self._prepared = False
        self._lock = threading.Lock()

    def prepare(self, client, retries: int = 3) -> None:
        """并发抓取前串行确定章节正文来源（JSON 接口或 HTML 容器），避免线程竞态。

        优先试常见 REST 章节接口（最多看前 3 章，每次只 1~2 个请求）；
        都没命中再扫一次页面脚本找接口模板；仍没有就走通用 HTML 容器。
        """
        if self._prepared or self.strict_title:
            return
        with self._lock:
            if self._prepared:
                return
            candidates = self.chapters[:3]
            for pos, entry in enumerate(candidates):
                template = discover_chapter_api(
                    client, self.scripts, entry["url"], retries=retries,
                    scan_scripts=(pos == len(candidates) - 1),
                )
                if template:
                    self._api_template = template
                    self._use_json = True
                    break
            self._prepared = True

    def _json_url(self, entry: dict) -> str | None:
        if not self._api_template:
            return None
        origin = f"{urlsplit(self.url).scheme}://{urlsplit(self.url).netloc}"
        urls = _build_api_urls(self._api_template, entry["url"], origin)
        return urls[0] if urls else None

    def _parse_legacy(self, client, entry: dict, retries: int):
        from .novel_import import fetch_html

        html = fetch_html(client, entry["url"], retries=retries)
        parsed = novel_service.parse_chapter_page(html)
        if not parsed["found"]:
            raise SourceError("页面里找不到正文容器 #neirong")
        cleaned = novel_service.clean_chapter_text(parsed["raw_text"])
        page_title = parsed["title"] or entry["title"]
        if _norm_title(page_title) != _norm_title(entry["title"]):
            raise NovelTitleMismatch(entry["title"], page_title)
        return cleaned, page_title

    def extract_chapter(self, client, entry: dict, retries: int = 3):
        """返回 (cleaned_text, page_title)：优先走已发现的 JSON 接口，否则解析 HTML 容器。"""
        from .novel_import import fetch_html

        if self.strict_title:
            return self._parse_legacy(client, entry, retries)
        if not self._prepared:
            self.prepare(client, retries=retries)

        if self._use_json:
            api_url = self._json_url(entry)
            if api_url:
                data = json.loads(fetch_html(client, api_url, retries=retries))
                result = _extract_json_text(data, entry["title"], min_chars=1)
                if result is not None:
                    cleaned = novel_service.clean_chapter_text(result["text"])
                    return cleaned, result["title"]

        html = fetch_html(client, entry["url"], retries=retries)
        parsed = parse_generic_chapter(html)
        if parsed["found"]:
            cleaned = novel_service.clean_chapter_text(parsed["text"])
            return cleaned, (parsed["title"] or entry["title"])
        raise SourceError("页面里找不到可用的正文容器或章节数据接口")


class NovelTitleMismatch(SourceError):
    """章节页标题与目录不一致（仅严格模式使用，保持旧站校验行为）。"""

    def __init__(self, toc_title: str, page_title: str):
        super().__init__(f"章节页标题与目录不一致：目录「{toc_title}」 / 页面「{page_title}」")


def detect_source(client, index_html: str, url: str, retries: int = 3) -> Source:
    """根据目录页内容动态判断来源类型，返回带目录的 Source 对象。"""
    site = site_key(url)
    legacy = novel_service.parse_book_index(index_html, url)
    if legacy["title"] and legacy["chapters"]:
        return Source(site=site, url=url, info=legacy, chapters=legacy["chapters"],
                      strict_title=True)
    generic = parse_generic_index(index_html, url)
    if not generic["title"] or not generic["chapters"]:
        raise SourceError("目录页里找不到书名或章节列表")
    p = _IndexParser(url)
    p.feed(index_html or "")
    p.close()
    chapters = _catalog_from_api(client, url, generic["chapters"], retries=retries) or generic["chapters"]
    return Source(site=site, url=url, info=generic, chapters=chapters,
                  scripts=p.scripts)
