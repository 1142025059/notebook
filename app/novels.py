"""小说模块：书架、目录与阅读器。

一本书（novels）挂着若干章节（novel_chapters），章节按 idx 从 1 连续递增；
正文存清洗后的纯文本，段落之间用换行分隔。封面是 `data/files/novels/<id>/`
下的图片文件，库里存相对路径。

抓取与清洗是脚本（tools/import_novel.py）的职责，本模块只放纯函数与数据服务：
- 目录页 / 章节页的解析与正文清洗（不依赖第三方解析库）
- 书、章节、阅读进度的读写
- 封面路径解析
"""
import hashlib
import re
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from .db import ROOT, now

FILES_DIR = ROOT / "data" / "files" / "novels"

# 章节正文里混进来的站点噪声 / 广告行。只在「短行」上生效，避免误伤长段落里
# 偶尔出现的普通词（如正文里恰好写到「免费阅读」）；另外单独的 URL 行无条件丢弃。
NOISE_RE = re.compile(
    r"(?:无忧书城|51shucheng\.net|www\.|https?://|请记住本站|记住本站|本站域名|"
    r"本站地址|最新章节|无弹窗|加入书架|推荐阅读|手机阅读|扫码|微信公众号|"
    r"天才一秒|本章未完|点击下一页|继续阅读下一页|请收藏|首发|更新最快|"
    r"免费阅读|笔趣阁|biquge)",
    re.IGNORECASE,
)
# 不管多长都要删的整句广告（整行命中的情况很少，但出现就是噪声）
HARD_NOISE_RE = re.compile(
    r"(?:本章未完[，,。\s]*请点击下一页|请记住本站域名|天才一秒记住本站|"
    r"记住网址.*?(?:最快|更新)|(?:最快|更新最快).*?本站)",
    re.IGNORECASE,
)
URL_ONLY_RE = re.compile(r"^[\s（()【】\[\]<>]*[a-z]{0,6}\.?[a-z0-9-]+\.(?:com|net|org|cn|cc|la|tv|info)\b\S*[\s）)】\]]*$",
                         re.IGNORECASE)
ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff\u2060]")
SPACE_RE = re.compile(r"[ \t\u3000\xa0]+")

MAX_TITLE_CHARS = 200
MAX_CHAPTER_CHARS = 200_000
COVER_EXTS = (".jpg", ".jpeg", ".png", ".webp")
MIN_CHAPTER_CHARS = 120


class NovelError(ValueError):
    """小说模块的校验 / 状态错误，消息可直接展示给用户。"""


# ---------- 原子化工具 ----------

def count_words(text: str) -> int:
    """字数：去掉所有空白后的字符数（中文按字计）。"""
    return len(re.sub(r"\s+", "", text or ""))


def format_size(num_bytes: int) -> str:
    """把字节数格式化成人类可读的体积（1024 进制）。"""
    value = float(max(0, num_bytes or 0))
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def split_paragraphs(text: str) -> list[str]:
    """把正文按行拆成段落，丢掉空行。"""
    return [line.strip() for line in (text or "").splitlines() if line.strip()]


def _strip_tags_fragment(fragment: str) -> str:
    """兜底：解析失败时把残留标签剥掉。"""
    return re.sub(r"<[^>]+>", "", fragment or "")


# ---------- 正文清洗 ----------

def is_noise_line(line: str) -> bool:
    """判断一行是不是广告 / 站点噪声。"""
    s = line.strip()
    if not s:
        return True
    if HARD_NOISE_RE.search(s) or URL_ONLY_RE.match(s):
        return True
    if len(s) <= 100 and NOISE_RE.search(s):
        return True
    return False


def clean_chapter_text(raw: str) -> str:
    """把抓到的章节原始文本清洗成段落文本（段落之间单换行）。

    规则：
    - 去零宽字符、统一空白，逐行去首尾空白
    - 丢掉空行、广告 / 站点噪声行、纯符号的分隔行
    - 去掉行尾残留的「请收藏本站」之类后缀
    - 连续重复的行只保留一次（分页拼接常会重复一句）
    """
    text = ZERO_WIDTH_RE.sub("", (raw or "").replace("\r\n", "\n").replace("\r", "\n"))
    paragraphs: list[str] = []
    prev = ""
    for raw_line in text.split("\n"):
        line = SPACE_RE.sub(" ", raw_line).strip()
        if not line:
            continue
        # 行内夹带的广告尾巴：「正文…… 无忧书城 www.xxx」
        line = re.sub(r"\s*(?:无忧书城|www\.51shucheng\.net)\S*\s*$", "", line).strip()
        if not line or is_noise_line(line):
            continue
        # 只剩标点 / 分隔符的行（如「※」「----」「……※……※」）且很短，丢掉；
        # 但单独的「……」是常见的段落停顿，保留。
        if len(line) <= 12 and not re.search(r"[\w\u4e00-\u9fff]", line):
            if set(line) - set("…"):
                continue
        if line == prev:
            continue
        paragraphs.append(line)
        prev = line
    return "\n".join(paragraphs)


def validate_chapter_text(text: str, min_chars: int = MIN_CHAPTER_CHARS) -> list[str]:
    """检查清洗后的正文是否完整可用，返回问题列表（空列表表示通过）。"""
    issues: list[str] = []
    n = count_words(text)
    if n < min_chars:
        issues.append(f"正文过短（{n} 字）")
    if n > MAX_CHAPTER_CHARS:
        issues.append(f"正文异常长（{n} 字）")
    if re.search(r"<(?:script|style|ins|iframe|div|p)\b", text, re.IGNORECASE):
        issues.append("正文残留 HTML 标签")
    for line in split_paragraphs(text):
        if HARD_NOISE_RE.search(line):
            issues.append(f"残留广告行：{line[:30]}")
            break
        if len(line) <= 100 and NOISE_RE.search(line):
            issues.append(f"残留站点噪声：{line[:30]}")
            break
    return issues


# ---------- HTML 解析 ----------

class _BookIndexParser(HTMLParser):
    """解析书页（目录页）：书名、作者、简介、章节列表、可选封面。"""

    def __init__(self, base_url: str):
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.title = ""
        self.author = ""
        self.intro_parts: list[str] = []
        self.chapter_links: list[tuple[str, str]] = []

        self._in_title = False
        self._title_buf: list[str] = []
        self._in_meta = False
        self._meta_buf: list[str] = []
        self._author_pending = False
        self._author_buf: list[str] = []
        self._in_intro = False
        self._intro_depth = 0
        self._in_toc = False
        self._toc_depth = 0
        self._toc_link: str | None = None
        self._toc_text: list[str] = []

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        cls = (attr.get("class") or "").split()
        if tag == "h1" and "book-title" in cls:
            self._in_title = True
            self._title_buf = []
        elif tag == "div" and "book-intro" in cls:
            self._in_intro = True
            self._intro_depth = 1
        elif tag == "div" and self._in_intro:
            self._intro_depth += 1
        elif tag == "div" and "book-meta" in cls:
            self._in_meta = True
            self._meta_buf = []
        elif tag == "a" and self._in_meta and str(attr.get("href") or "").find("/author/") >= 0:
            self._author_pending = True
            self._author_buf = []
        elif tag == "ul" and attr.get("id") == "toc-list":
            self._in_toc = True
            self._toc_depth = 1
        elif tag == "ul" and self._in_toc:
            self._toc_depth += 1
        elif tag == "a" and self._in_toc:
            href = str(attr.get("href") or "").strip()
            if href and not href.startswith("javascript:"):
                self._toc_link = urljoin(self.base_url, href)
                self._toc_text = []

    def handle_endtag(self, tag):
        if tag == "h1" and self._in_title:
            self._in_title = False
            self.title = "".join(self._title_buf).strip()
        elif tag == "div" and self._in_intro:
            self._intro_depth -= 1
            if self._intro_depth <= 0:
                self._in_intro = False
        elif tag == "p" and self._in_intro:
            self.intro_parts.append("\n")
        elif tag == "div" and self._in_meta:
            self._in_meta = False
        elif tag == "a" and self._author_pending:
            self._author_pending = False
            self.author = "".join(self._author_buf).strip()
        elif tag == "ul" and self._in_toc:
            self._toc_depth -= 1
            if self._toc_depth <= 0:
                self._in_toc = False
        elif tag == "a" and self._toc_link is not None:
            title = _collapse("".join(self._toc_text))
            if title and title not in ("展开全部", "查看更多"):
                self.chapter_links.append((self._toc_link, title))
            self._toc_link = None
            self._toc_text = []

    def handle_data(self, data):
        if self._in_title:
            self._title_buf.append(data)
        if self._in_meta:
            self._meta_buf.append(data)
        if self._author_pending:
            self._author_buf.append(data)
        if self._in_intro:
            self.intro_parts.append(data)
        if self._toc_link is not None:
            self._toc_text.append(data)


def _collapse(text: str) -> str:
    return SPACE_RE.sub(" ", ZERO_WIDTH_RE.sub("", text or "")).strip()


def parse_book_index(html: str, base_url: str) -> dict:
    """解析目录页，返回 {title, author, description, chapters:[{idx,url,title}]}。

    章节链接只保留指向「本书路径下数字 .html」的链接，按出现顺序去重；
    站点导航、推荐位里的其它链接不会被误当成章节。
    """
    parser = _BookIndexParser(base_url)
    parser.feed(html or "")
    parser.close()

    split = urlsplit(base_url)
    book_path = split.path.rstrip("/") + "/"
    seen: set[str] = set()
    chapters: list[dict] = []
    for url, title in parser.chapter_links:
        parts = urlsplit(url)
        if parts.netloc and parts.netloc != split.netloc:
            continue
        if not parts.path.startswith(book_path):
            continue
        tail = parts.path[len(book_path):]
        if not re.fullmatch(r"\d+\.html", tail):
            continue
        if url in seen:
            continue
        seen.add(url)
        chapters.append({
            "idx": len(chapters) + 1,
            "url": url,
            "title": title[:MAX_TITLE_CHARS],
        })

    author = parser.author
    if not author:
        meta_text = _collapse("".join(parser._meta_buf))
        m = re.search(r"作者[：:]\s*([^\s&nbsp;]+)", meta_text)
        if m:
            author = m.group(1).strip()
    intro = "\n".join(
        line for line in (_collapse(x) for x in "".join(parser.intro_parts).splitlines()) if line
    ).strip()[:4000]

    return {
        "title": _collapse(parser.title),
        "author": _collapse(author),
        "description": intro,
        "chapters": chapters,
    }


class _ChapterContentParser(HTMLParser):
    """实际使用的章节解析器：捕获 #neirong 内文本，<br> 当换行，块级元素当段落边界。"""

    SKIP_TAGS = ("script", "style", "ins", "iframe", "noscript", "svg", "button", "form")
    BLOCK_TAGS = ("p", "div", "section", "li")

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.found = False
        self.title = ""
        self._title_on = False
        self._title_buf: list[str] = []
        self._capturing = False
        self._div_depth = 0
        self._skip_stack: list[str] = []
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        cls = (attr.get("class") or "").split()
        if tag == "h1" and "chapter-title" in cls:
            self._title_on = True
            self._title_buf = []
        if tag == "div" and attr.get("id") == "neirong" and not self._capturing:
            self._capturing = True
            self.found = True
            self._div_depth = 1
            return
        if not self._capturing:
            return
        if tag == "div":
            self._div_depth += 1
        if tag in self.SKIP_TAGS:
            self._skip_stack.append(tag)
            return
        if tag == "br":
            self.parts.append("\n")
        elif tag in self.BLOCK_TAGS:
            self.parts.append("\n")

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag == "br":
            return
        if tag == "div" and self._capturing:
            self._div_depth -= 1
        elif self._capturing and self._skip_stack and self._skip_stack[-1] == tag:
            self._skip_stack.pop()

    def handle_endtag(self, tag):
        if tag == "h1" and self._title_on:
            self._title_on = False
            self.title = _collapse("".join(self._title_buf))
        if not self._capturing:
            return
        if tag in self.SKIP_TAGS and self._skip_stack:
            if self._skip_stack[-1] == tag:
                self._skip_stack.pop()
            return
        if tag in self.BLOCK_TAGS and tag != "div":
            self.parts.append("\n")
        if tag == "div":
            self._div_depth -= 1
            if self._div_depth <= 0:
                self._capturing = False
                self.parts.append("\n")

    def handle_data(self, data):
        if self._title_on:
            self._title_buf.append(data)
        if not self._capturing or self._skip_stack:
            return
        self.parts.append(data)


def parse_chapter_page(html: str) -> dict:
    """解析章节页，返回 {raw_text, title, found}。清洗请再调用 clean_chapter_text。"""
    parser = _ChapterContentParser()
    parser.feed(html or "")
    parser.close()
    return {"raw_text": "".join(parser.parts), "title": parser.title, "found": parser.found}


# ---------- 数据服务 ----------

def resolve_cover_path(rel_path: str) -> Path | None:
    """把库里存的相对路径解析成封面文件路径，确保仍在 novels 目录内。"""
    if not rel_path:
        return None
    path = (ROOT / rel_path).resolve()
    try:
        path.relative_to(FILES_DIR.resolve())
    except ValueError:
        return None
    return path if path.is_file() else None


def novel_cover_url(novel) -> str:
    """封面地址；没有封面时返回空串，由模板渲染文字封面兜底。"""
    return f"/novels/{novel['id']}/cover" if novel["cover_path"] else ""


def novel_cover_version(novel) -> str:
    """按封面文件修改时间生成缓存版本号，换封面后浏览器立即刷新。"""
    path = resolve_cover_path(novel["cover_path"]) if novel else None
    return str(int(path.stat().st_mtime)) if path else ""


def list_novels(conn, shelf_id="all") -> list[dict]:
    """列出小说；shelf_id 为 "all" 全部、None 只列散书（根目录）、整数只列该书架。"""
    where, params = "", ()
    if shelf_id is None:
        where, params = "WHERE n.shelf_id IS NULL", ()
    elif shelf_id != "all":
        where, params = "WHERE n.shelf_id = ?", (int(shelf_id),)
    rows = conn.execute(
        "SELECT n.*, "
        "(SELECT COUNT(*) FROM novel_chapters c WHERE c.novel_id = n.id) AS chapter_count, "
        "(SELECT COALESCE(SUM(c.word_count), 0) FROM novel_chapters c WHERE c.novel_id = n.id) "
        "AS total_words "
        f"FROM novels n {where} ORDER BY n.sort_order ASC, n.updated_at DESC, n.id DESC",
        params,
    ).fetchall()
    return [dict(r) for r in rows]


def get_novel(conn, novel_id: int):
    return conn.execute("SELECT * FROM novels WHERE id = ?", (novel_id,)).fetchone()


# ---------- 书架（两层结构：书架 → 小说；不建书架的小说散放在根级） ----------
# 根级的书架和散书共用同一套 sort_order 序号，所以它们可以任意混排、互相换位。

MAX_SHELF_NAME = 40


def _scalar(conn, sql: str, params=()) -> int:
    row = conn.execute(sql, params).fetchone()
    return int(row[0] or 0) if row else 0


def _next_root_order(conn) -> int:
    """根级混合列表末尾的下一个排序值（书架与散书共用）。"""
    shelf_max = _scalar(conn, "SELECT COALESCE(MAX(sort_order), 0) FROM novel_shelves")
    book_max = _scalar(conn, "SELECT COALESCE(MAX(sort_order), 0) FROM novels WHERE shelf_id IS NULL")
    return max(shelf_max, book_max) + 10


def _next_shelf_order(conn, shelf_id: int) -> int:
    return _scalar(conn, "SELECT COALESCE(MAX(sort_order), 0) FROM novels WHERE shelf_id = ?",
                   (shelf_id,)) + 10


def _validate_shelf_name(conn, name: str, exclude_id: int | None = None) -> str:
    name = (name or "").strip()
    if not name:
        raise NovelError("书架名称不能为空")
    if len(name) > MAX_SHELF_NAME:
        raise NovelError(f"书架名称最多 {MAX_SHELF_NAME} 个字")
    row = conn.execute(
        "SELECT id FROM novel_shelves WHERE name = ?" + (" AND id != ?" if exclude_id else ""),
        (name, exclude_id) if exclude_id else (name,),
    ).fetchone()
    if row is not None:
        raise NovelError(f"已经有叫「{name}」的书架了")
    return name


def list_shelves(conn) -> list[dict]:
    """书架列表，带上书数与最多 3 本带封面的书（首页书架卡片叠放用）。"""
    rows = conn.execute(
        "SELECT s.*, "
        "(SELECT COUNT(*) FROM novels n WHERE n.shelf_id = s.id) AS book_count "
        "FROM novel_shelves s ORDER BY s.sort_order ASC, s.id ASC"
    ).fetchall()
    shelves = [dict(r) for r in rows]
    covers: dict[int, list[dict]] = {}
    for row in conn.execute(
        "SELECT id, shelf_id, cover_path FROM novels "
        "WHERE shelf_id IS NOT NULL AND cover_path != '' "
        "ORDER BY sort_order ASC, updated_at DESC, id DESC"
    ):
        bucket = covers.setdefault(row["shelf_id"], [])
        if len(bucket) < 3:
            bucket.append({"id": row["id"], "cover_path": row["cover_path"]})
    for shelf in shelves:
        shelf["cover_novels"] = covers.get(shelf["id"], [])
    return shelves


def list_root_items(conn) -> list[dict]:
    """根级混合列表：书架与散书同级，按统一 sort_order 排序。

    每项形如 {"kind": "shelf"|"novel", "sort_order": int, "shelf"|"novel": dict}。
    """
    items: list[dict] = []
    for shelf in list_shelves(conn):
        items.append({"kind": "shelf", "sort_order": shelf.get("sort_order", 0), "shelf": shelf})
    for book in list_novels(conn, None):
        items.append({"kind": "novel", "sort_order": book.get("sort_order", 0), "novel": book})
    items.sort(key=lambda it: (int(it["sort_order"] or 0), 0 if it["kind"] == "shelf" else 1))
    return items


def reorder_root(conn, items: list[dict]) -> int:
    """按给定顺序重写根级（书架 + 散书）的 sort_order；返回实际更新的条数。"""
    updated = 0
    for i, item in enumerate(items, 1):
        kind = str(item.get("kind") or "")
        try:
            ref_id = int(item.get("id"))
        except (TypeError, ValueError):
            continue
        order = i * 10
        if kind == "shelf":
            cur = conn.execute("UPDATE novel_shelves SET sort_order = ? WHERE id = ?",
                               (order, ref_id))
        elif kind == "novel":
            cur = conn.execute(
                "UPDATE novels SET sort_order = ? WHERE id = ? AND shelf_id IS NULL",
                (order, ref_id),
            )
        else:
            continue
        updated += cur.rowcount
    return updated


def reorder_shelf_novels(conn, shelf_id: int, novel_ids: list[int]) -> int:
    """按给定顺序重写某个书架内小说的 sort_order。"""
    updated = 0
    for i, raw_id in enumerate(novel_ids, 1):
        try:
            nid = int(raw_id)
        except (TypeError, ValueError):
            continue
        cur = conn.execute(
            "UPDATE novels SET sort_order = ? WHERE id = ? AND shelf_id = ?",
            (i * 10, nid, int(shelf_id)),
        )
        updated += cur.rowcount
    return updated


def get_shelf(conn, shelf_id: int):
    return conn.execute("SELECT * FROM novel_shelves WHERE id = ?", (shelf_id,)).fetchone()


def create_shelf(conn, name: str) -> int:
    name = _validate_shelf_name(conn, name)
    ts = now()
    cur = conn.execute(
        "INSERT INTO novel_shelves (name, sort_order, created_at, updated_at) VALUES (?, ?, ?, ?)",
        (name, _next_root_order(conn), ts, ts),
    )
    return cur.lastrowid


def rename_shelf(conn, shelf_id: int, name: str) -> None:
    if get_shelf(conn, shelf_id) is None:
        raise NovelError("书架不存在")
    name = _validate_shelf_name(conn, name, exclude_id=shelf_id)
    conn.execute("UPDATE novel_shelves SET name = ?, updated_at = ? WHERE id = ?",
                 (name, now(), shelf_id))


def delete_shelf(conn, shelf_id: int) -> None:
    """删书架不删书：里面的小说按原顺序追加到根级，变成散书。"""
    if get_shelf(conn, shelf_id) is None:
        raise NovelError("书架不存在")
    books = conn.execute(
        "SELECT id FROM novels WHERE shelf_id = ? ORDER BY sort_order ASC, id ASC",
        (shelf_id,),
    ).fetchall()
    order = _next_root_order(conn)
    for row in books:
        conn.execute("UPDATE novels SET shelf_id = NULL, sort_order = ? WHERE id = ?",
                     (order, row["id"]))
        order += 10
    conn.execute("DELETE FROM novel_shelves WHERE id = ?", (shelf_id,))


def set_novel_shelf(conn, novel_id: int, shelf_id: int | None) -> None:
    """把小说放进书架；shelf_id 为 None 表示移出书架、回到根级。

    换到新位置时排到目标列表末尾，之后仍可拖动调整。
    """
    novel = get_novel(conn, novel_id)
    if novel is None:
        raise NovelError("书不存在")
    if shelf_id is not None:
        shelf_id = int(shelf_id)
        if get_shelf(conn, shelf_id) is None:
            raise NovelError("目标书架不存在")
        if novel["shelf_id"] == shelf_id:
            return
        order = _next_shelf_order(conn, shelf_id)
    else:
        if novel["shelf_id"] is None:
            return
        order = _next_root_order(conn)
    conn.execute("UPDATE novels SET shelf_id = ?, sort_order = ? WHERE id = ?",
                 (shelf_id, order, novel_id))


def list_chapters(conn, novel_id: int) -> list[dict]:
    rows = conn.execute(
        "SELECT id, novel_id, idx, title, word_count FROM novel_chapters "
        "WHERE novel_id = ? ORDER BY idx",
        (novel_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def novel_size_bytes(conn, novel_id: int) -> int:
    """本书本地占用：章节标题与正文的 UTF-8 字节数 + 封面文件大小。"""
    row = conn.execute(
        "SELECT COALESCE(SUM(LENGTH(CAST(title AS BLOB)) + LENGTH(CAST(content AS BLOB))), 0) "
        "AS size_bytes FROM novel_chapters WHERE novel_id = ?",
        (novel_id,),
    ).fetchone()
    total = int(row["size_bytes"]) if row else 0
    novel = get_novel(conn, novel_id)
    cover = resolve_cover_path(novel["cover_path"]) if novel else None
    if cover is not None:
        total += cover.stat().st_size
    return total


def get_chapter(conn, novel_id: int, idx: int):
    return conn.execute(
        "SELECT * FROM novel_chapters WHERE novel_id = ? AND idx = ?",
        (novel_id, idx),
    ).fetchone()


def chapter_neighbors(conn, novel_id: int, idx: int):
    """返回 (上一章, 下一章) 的 {idx, title}，没有则为 None。"""
    prev = conn.execute(
        "SELECT idx, title FROM novel_chapters WHERE novel_id = ? AND idx < ? "
        "ORDER BY idx DESC LIMIT 1",
        (novel_id, idx),
    ).fetchone()
    nxt = conn.execute(
        "SELECT idx, title FROM novel_chapters WHERE novel_id = ? AND idx > ? "
        "ORDER BY idx ASC LIMIT 1",
        (novel_id, idx),
    ).fetchone()
    return (dict(prev) if prev else None, dict(nxt) if nxt else None)


def set_progress(conn, novel_id: int, idx: int) -> None:
    """记录读到第几章；只在变化时写库。"""
    row = conn.execute(
        "SELECT last_chapter_idx FROM novels WHERE id = ?", (novel_id,)
    ).fetchone()
    if row is None:
        return
    if row["last_chapter_idx"] != idx:
        conn.execute(
            "UPDATE novels SET last_chapter_idx = ? WHERE id = ?", (idx, novel_id)
        )


def find_novel_by_source(conn, source_url: str):
    if not source_url:
        return None
    return conn.execute(
        "SELECT * FROM novels WHERE source_url = ? ORDER BY id LIMIT 1", (source_url,)
    ).fetchone()


def upsert_novel(conn, *, title: str, author: str = "", description: str = "",
                 source_url: str = "", cover_path: str = "",
                 novel_id: int | None = None) -> int:
    """新建或更新一本书，返回 id。传入 novel_id 时更新该书；否则按 source_url 找，找不到再新建。"""
    title = (title or "").strip()
    if not title:
        raise NovelError("书名不能为空")
    ts = now()
    existing = None
    if novel_id:
        existing = get_novel(conn, novel_id)
        if existing is None:
            raise NovelError("书不存在")
    elif source_url:
        existing = find_novel_by_source(conn, source_url)
    if existing is not None:
        conn.execute(
            "UPDATE novels SET title = ?, author = ?, description = ?, source_url = ?, "
            "updated_at = ? WHERE id = ?",
            (title, author.strip(), description.strip(), source_url.strip(), ts, existing["id"]),
        )
        if cover_path:
            conn.execute(
                "UPDATE novels SET cover_path = ? WHERE id = ?", (cover_path, existing["id"])
            )
        return existing["id"]
    cur = conn.execute(
        "INSERT INTO novels (title, author, description, cover_path, source_url, "
        "sort_order, last_chapter_idx, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)",
        (title, author.strip(), description.strip(), cover_path, source_url.strip(),
         _next_root_order(conn), ts, ts),
    )
    return cur.lastrowid


def upsert_chapter(conn, novel_id: int, idx: int, title: str, content: str,
                   source_url: str = "") -> int:
    """新增或更新一章，返回章节 id；按 (novel_id, idx) 幂等。"""
    title = (title or "").strip()[:MAX_TITLE_CHARS]
    if not title:
        raise NovelError("章节标题不能为空")
    if idx < 1:
        raise NovelError("章节序号必须从 1 开始")
    content = clean_chapter_text(content)
    if not content:
        raise NovelError("章节正文为空")
    count = count_words(content)
    ts = now()
    conn.execute(
        "INSERT INTO novel_chapters (novel_id, idx, title, content, word_count, "
        "source_url, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(novel_id, idx) DO UPDATE SET title = excluded.title, "
        "content = excluded.content, word_count = excluded.word_count, "
        "source_url = excluded.source_url, updated_at = excluded.updated_at",
        (novel_id, idx, title, content, count, source_url.strip(), ts, ts),
    )
    conn.execute("UPDATE novels SET updated_at = ? WHERE id = ?", (ts, novel_id))
    row = conn.execute(
        "SELECT id FROM novel_chapters WHERE novel_id = ? AND idx = ?", (novel_id, idx)
    ).fetchone()
    return row["id"]


def update_cover(conn, novel_id: int, rel_path: str) -> None:
    conn.execute(
        "UPDATE novels SET cover_path = ?, updated_at = ? WHERE id = ?",
        (rel_path, now(), novel_id),
    )


def ensure_cover(conn, novel_id: int, title: str, author: str, tagline: str,
                 cover_src: str = "", refresh: bool = False) -> Path:
    """封面落盘并写回 cover_path；已有封面且不刷新时直接复用。"""
    row = get_novel(conn, novel_id)
    existing = resolve_cover_path(row["cover_path"]) if row else None
    if existing is not None and not refresh and not cover_src:
        return existing
    folder = FILES_DIR / str(novel_id)
    folder.mkdir(parents=True, exist_ok=True)
    if cover_src:
        src = Path(cover_src)
        if not src.is_file():
            raise NovelError(f"封面文件不存在：{cover_src}")
        ext = src.suffix.lower()
        if ext not in COVER_EXTS:
            raise NovelError("封面只支持 jpg / png / webp")
        target = folder / f"cover{ext}"
        import shutil
        shutil.copyfile(src, target)
    else:
        target = folder / "cover.jpg"
        variant = max(0, int(row["cover_style"])) if row and row["cover_style"] >= 0 else 0
        generate_cover(target, title, author, tagline, variant=variant)
    rel = target.relative_to(ROOT).as_posix()
    update_cover(conn, novel_id, rel)
    return target


# ---------- 封面生成（按书名稳定派生配色与纹样，不调用 LLM） ----------

_COVER_SERIF_FONTS = (
    "C:/Windows/Fonts/simkai.ttf",
    "C:/Windows/Fonts/STKAITI.TTF",
    "C:/Windows/Fonts/simsun.ttc",
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",
    "/usr/share/fonts/truetype/arphic/ukai.ttc",
)
_COVER_SANS_FONTS = (
    "C:/Windows/Fonts/msyhbd.ttc",
    "C:/Windows/Fonts/msyh.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
)
_COVER_FALLBACK_FONT = ROOT / "app" / "static" / "fonts" / "NotoSansSC-VF.ttf"

# 每套配色：(名称, 渐变顶部, 渐变底部, 强调色, 光晕色, 印章色)
COVER_PALETTES = (
    ("星夜靛蓝", (22, 38, 74), (7, 12, 28), (170, 204, 255), (92, 140, 236), (176, 62, 56)),
    ("绛红鎏金", (78, 22, 32), (24, 7, 13), (238, 196, 130), (205, 86, 68), (150, 40, 36)),
    ("苍青雾山", (19, 58, 60), (7, 22, 25), (146, 222, 202), (58, 168, 158), (182, 84, 62)),
    ("紫夜星辉", (48, 25, 78), (16, 9, 30), (216, 186, 255), (140, 96, 220), (184, 70, 96)),
    ("琥珀旧卷", (74, 52, 27), (24, 16, 9), (241, 206, 146), (206, 146, 72), (158, 56, 40)),
    ("霞影玫瑰", (66, 28, 48), (20, 9, 18), (245, 182, 168), (208, 96, 128), (176, 66, 70)),
    ("松烟墨韵", (34, 44, 38), (11, 16, 14), (186, 214, 178), (104, 148, 112), (166, 62, 48)),
    ("青金云海", (18, 48, 74), (7, 18, 32), (132, 214, 224), (62, 152, 198), (186, 88, 62)),
    ("素宣墨韵", (240, 232, 214), (216, 203, 177), (72, 74, 86), (196, 152, 92), (166, 54, 44)),
    ("烟雨青瓷", (216, 233, 228), (180, 207, 200), (38, 82, 86), (116, 168, 158), (174, 76, 62)),
)

COVER_MOTIFS = ("orbit", "peaks", "waves", "rays", "lattice", "arch")


def cover_design(title: str, author: str = "", variant: int = 0) -> tuple[int, int]:
    """按书名与作者稳定派生 (配色序号, 纹样序号)；variant 用于手动换封面。"""
    digest = hashlib.sha256(f"{title}|{author}".encode("utf-8")).digest()
    palette = (digest[0] + variant) % len(COVER_PALETTES)
    motif = (digest[1] + variant * 5) % len(COVER_MOTIFS)
    return palette, motif


def _cover_font(size: int, serif: bool = True):
    """挑一个本机可用的中文字体；都没有时退回 Pillow 默认字体。"""
    from PIL import ImageFont

    candidates = [Path(p) for p in (_COVER_SERIF_FONTS if serif else _COVER_SANS_FONTS)]
    candidates.append(_COVER_FALLBACK_FONT)
    for path in candidates:
        if path.is_file():
            try:
                return ImageFont.truetype(str(path), size)
            except Exception:
                continue
    return ImageFont.load_default()


def _cover_layer(width: int, height: int, painter):
    """在一张透明 RGBA 层上绘制，再叠回底图，避免半透明色直接覆盖。"""
    from PIL import Image, ImageDraw

    layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    painter(ImageDraw.Draw(layer))
    return layer


def _draw_cover_motif(draw, motif: str, w: int, h: int, accent: tuple,
                      rng, s: float) -> None:
    """背景纹样：低对比度几何装饰，不抢书名，也不复用任何固定汉字。"""
    import math

    a = accent
    cx, cy = int(w * 0.43), int(h * 0.46)
    lw = max(1, int(round(1.6 * s)))

    if motif == "orbit":
        for frac, alpha in ((0.19, 72), (0.27, 50), (0.35, 32), (0.44, 20)):
            r = int(min(w, h) * frac)
            draw.arc((cx - r, cy - r, cx + r, cy + r),
                     start=rng.randint(0, 90), end=rng.randint(250, 355),
                     fill=a + (alpha,), width=lw)
        for _ in range(5):
            ang = rng.uniform(0, 2 * math.pi)
            rr = min(w, h) * rng.uniform(0.18, 0.41)
            px, py = cx + rr * math.cos(ang), cy + rr * math.sin(ang)
            rad = max(1, int(rng.choice((2, 2, 3)) * s))
            draw.ellipse((px - rad, py - rad, px + rad, py + rad),
                         fill=a + (rng.randint(80, 160),))
    elif motif == "peaks":
        for i in range(3):
            base_y = int(h * (0.56 + i * 0.085))
            pts = [(0, h), (0, base_y)]
            for k in range(1, 7):
                x = int(w * k / 7)
                y = base_y - int(h * rng.uniform(0.02, 0.11))
                if k in (2, 5):
                    y -= int(h * 0.055)
                pts.append((x, y))
            pts.extend([(w, base_y), (w, h)])
            draw.polygon(pts, fill=a + (18 + i * 9,))
        mr = int(w * 0.075)
        mx, my = int(w * 0.68), int(h * 0.26)
        draw.ellipse((mx - mr, my - mr, mx + mr, my + mr),
                     fill=a + (52,), outline=a + (110,), width=lw)
    elif motif == "waves":
        for i in range(7):
            y0 = int(h * (0.27 + i * 0.082))
            pts = []
            for x in range(0, w + 8, max(6, int(8 * s))):
                y = y0 + int(math.sin(x / w * math.pi * 2.3 + i * 0.75) * h * 0.022)
                pts.append((x, y))
            draw.line(pts, fill=a + (max(22, 72 - i * 7),), width=lw)
    elif motif == "rays":
        for i in range(36):
            ang = 2 * math.pi * i / 36 + rng.uniform(-0.02, 0.02)
            r0, r1 = w * 0.11, w * rng.uniform(0.36, 0.62)
            draw.line((cx + r0 * math.cos(ang), cy + r0 * math.sin(ang),
                       cx + r1 * math.cos(ang), cy + r1 * math.sin(ang)),
                      fill=a + (rng.randint(16, 44),), width=max(1, int(s)))
        r = int(w * 0.11)
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), outline=a + (72,), width=lw)
    elif motif == "lattice":
        step = int(w * 0.13)
        d = int(step * 0.55)
        for y in range(int(h * 0.14), int(h * 0.84), step):
            for x in range(int(w * 0.08), int(w * 0.92), step):
                draw.polygon([(x, y - d), (x + d, y), (x, y + d), (x - d, y)],
                             outline=a + (30,), width=max(1, int(s)))
                dot = max(1, int(2 * s))
                draw.ellipse((x - dot, y - dot, x + dot, y + dot), fill=a + (70,))
    else:  # arch
        left, right = int(w * 0.17), int(w * 0.83)
        top_y, bot_y = int(h * 0.16), int(h * 0.82)
        r = (right - left) // 2
        draw.arc((left, top_y, right, top_y + 2 * r), 180, 360, fill=a + (68,), width=lw)
        draw.line((left, top_y + r, left, bot_y), fill=a + (52,), width=lw)
        draw.line((right, top_y + r, right, bot_y), fill=a + (52,), width=lw)
        ox, oy = int(w * 0.5), int(h * 0.45)
        rr = w * 0.16
        pts = [(ox + rr * math.cos(math.pi / 4 * i),
                oy + rr * math.sin(math.pi / 4 * i)) for i in range(8)]
        draw.line(pts + [pts[0]], fill=a + (48,), width=max(1, int(s)))
        draw.line((pts[0], pts[4]), fill=a + (34,), width=max(1, int(s)))
        draw.line((pts[2], pts[6]), fill=a + (34,), width=max(1, int(s)))


def generate_cover(target: Path, title: str, author: str = "", tagline: str = "",
                   width: int = 600, height: int = 800, variant: int = 0) -> Path:
    """画一张 3:4 的个性书封面：按书名派生配色/纹样，竖排书名 + 印章 + 题记，保存为 JPEG。"""
    import math
    import random

    from PIL import Image, ImageDraw, ImageFilter

    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    title = (title or "").strip() or "无题"
    author = (author or "").strip() or "佚名"
    tagline = " ".join((tagline or "").split())

    palette_idx, motif_idx = cover_design(title, author, variant)
    motif = COVER_MOTIFS[motif_idx]
    _, top, bottom, accent, glow_color, seal_color = COVER_PALETTES[palette_idx]
    digest = hashlib.sha256(f"{title}|{author}|{variant}".encode("utf-8")).digest()
    rng = random.Random(int.from_bytes(digest[4:12], "big"))
    s = width / 600.0

    # 1) 渐变底
    img = Image.new("RGB", (width, height))
    bg = ImageDraw.Draw(img)
    for y in range(height):
        t = y / max(1, height - 1)
        bg.line([(0, y), (width, y)],
                fill=tuple(int(round(top[i] + (bottom[i] - top[i]) * t)) for i in range(3)))
    img = img.convert("RGBA")

    # 2) 随机方位的柔光
    gx = int(width * (0.24 if digest[2] % 2 else 0.74))
    gy = int(height * (0.18 + (digest[3] % 3) * 0.08))
    gr = int(width * 0.5)
    glow = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    for r in range(gr, 0, -5):
        alpha = int(28 * (1 - r / gr) ** 1.6)
        gd.ellipse((gx - r, gy - r, gx + r, gy + r), fill=glow_color + (alpha,))
    img = Image.alpha_composite(img, glow.filter(ImageFilter.GaussianBlur(10)))

    # 3) 纹样 + 星尘
    def _paint_decor(draw):
        _draw_cover_motif(draw, motif, width, height, accent, rng, s)
        for _ in range(80):
            px = rng.randint(int(width * 0.06), int(width * 0.94))
            py = rng.randint(int(height * 0.05), int(height * 0.92))
            rad = max(1, int(rng.choice((1, 1, 1, 2)) * s))
            draw.ellipse((px - rad, py - rad, px + rad, py + rad),
                         fill=accent + (rng.randint(24, 105),))

    img = Image.alpha_composite(img, _cover_layer(width, height, _paint_decor))

    # 4) 边框（双线框或四角线）
    def _paint_frame(draw):
        m1, m2 = int(24 * s), int(34 * s)
        lw = max(1, int(2 * s))
        if motif in ("arch", "lattice"):
            arm = int(44 * s)
            for x1, y1, dx, dy in ((m1, m1, 1, 1), (width - m1, m1, -1, 1),
                                   (m1, height - m1, 1, -1), (width - m1, height - m1, -1, -1)):
                draw.line((x1, y1, x1 + dx * arm, y1), fill=accent + (150,), width=lw)
                draw.line((x1, y1, x1, y1 + dy * arm), fill=accent + (150,), width=lw)
        else:
            draw.rectangle((m1, m1, width - m1 - 1, height - m1 - 1),
                           outline=accent + (145,), width=lw)
            draw.rectangle((m2, m2, width - m2 - 1, height - m2 - 1),
                           outline=accent + (70,), width=max(1, int(s)))

    img = Image.alpha_composite(img, _cover_layer(width, height, _paint_frame))

    # 5) 文字层：印章、作者、竖排书名、底部题记（浅色底自动切换深色字）
    light_bg = (top[0] * 0.299 + top[1] * 0.587 + top[2] * 0.114) > 140
    ink = (38, 34, 30) if light_bg else (248, 243, 232)
    shadow = ((244, 238, 224, 215) if light_bg else
              (max(0, bottom[0] // 2), max(0, bottom[1] // 2), max(0, bottom[2] // 2), 235))

    def _paint_text(draw):
        seal = int(44 * s)
        sx, sy = int(width * 0.12), int(height * 0.09)
        draw.rounded_rectangle((sx, sy, sx + seal, sy + seal), radius=int(6 * s),
                               fill=seal_color + (240,))
        draw.rounded_rectangle((sx + int(4 * s), sy + int(4 * s),
                                sx + seal - int(4 * s), sy + seal - int(4 * s)),
                               radius=int(3 * s), outline=(248, 236, 218, 150),
                               width=max(1, int(s)))
        seal_font = _cover_font(max(16, int(27 * s)), serif=True)
        draw.text((sx + seal / 2, sy + seal / 2 + s), title[0], font=seal_font,
                  fill=(250, 238, 220, 255), anchor="mm")

        author_font = _cover_font(max(14, int(24 * s)), serif=True)
        author_step = int(31 * s)
        ax, ay = int(width * 0.14), int(height * 0.19)
        for i, ch in enumerate(f"{author} 著"[:8]):
            draw.text((ax, ay + i * author_step), ch, font=author_font,
                      fill=accent + (225,), anchor="ma")

        chars = list(title[:12])
        if len(chars) <= 3:
            tsize = int(width * 0.165)
        elif len(chars) <= 5:
            tsize = int(width * 0.145)
        elif len(chars) <= 8:
            tsize = int(width * 0.115)
        else:
            tsize = int(width * 0.095)
        title_font = _cover_font(max(20, int(tsize)), serif=True)
        step = int(tsize * 1.14)
        half = math.ceil(len(chars) / 2)
        columns = [chars[:half], chars[half:]] if len(chars) > 8 else [chars]
        x_positions = ([int(width * 0.76), int(width * 0.60)]
                       if len(columns) == 2 else [int(width * 0.76)])
        for col, tx in zip(columns, x_positions):
            start_y = max(int(72 * s), int((height - step * len(col)) / 2) - int(20 * s))
            for i, ch in enumerate(col):
                draw.text((tx, start_y + i * step), ch, font=title_font,
                          fill=ink + (255,), anchor="ma",
                          stroke_width=max(1, int(2 * s)), stroke_fill=shadow)

        if tagline:
            rule_y = int(height * 0.865)
            draw.line((int(width * 0.13), rule_y, int(width * 0.87), rule_y),
                      fill=accent + (85,), width=max(1, int(s)))
            line_font = _cover_font(max(13, int(19 * s)), serif=True)
            max_w = int(width * 0.74)
            line_text = tagline
            if draw.textlength(line_text, font=line_font) > max_w:
                while line_text and draw.textlength(line_text + "…", font=line_font) > max_w:
                    line_text = line_text[:-1]
                line_text += "…"
            draw.text((int(width * 0.13), int(height * 0.885)), line_text,
                      font=line_font, fill=accent + (215,), anchor="lt")

    img = Image.alpha_composite(img, _cover_layer(width, height, _paint_text)).convert("RGB")
    img.save(target, format="JPEG", quality=90, optimize=True)
    return target
