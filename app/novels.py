"""小说模块：书架、目录与阅读器。

一本书（novels）挂着若干章节（novel_chapters），章节按 idx 从 1 连续递增；
正文存清洗后的纯文本，段落之间用换行分隔。封面是 `data/files/novels/<id>/`
下的图片文件，库里存相对路径。

抓取与清洗是脚本（tools/import_novel.py）的职责，本模块只放纯函数与数据服务：
- 目录页 / 章节页的解析与正文清洗（不依赖第三方解析库）
- 书、章节、阅读进度的读写
- 封面路径解析
"""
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


def list_novels(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT n.*, "
        "(SELECT COUNT(*) FROM novel_chapters c WHERE c.novel_id = n.id) AS chapter_count, "
        "(SELECT COALESCE(SUM(c.word_count), 0) FROM novel_chapters c WHERE c.novel_id = n.id) "
        "AS total_words "
        "FROM novels n ORDER BY n.updated_at DESC, n.id DESC"
    ).fetchall()
    return [dict(r) for r in rows]


def get_novel(conn, novel_id: int):
    return conn.execute("SELECT * FROM novels WHERE id = ?", (novel_id,)).fetchone()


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
        "last_chapter_idx, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 0, ?, ?)",
        (title, author.strip(), description.strip(), cover_path, source_url.strip(), ts, ts),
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
        generate_cover(target, title, author, tagline)
    rel = target.relative_to(ROOT).as_posix()
    update_cover(conn, novel_id, rel)
    return target


# ---------- 封面生成（原站没有封面图时用 Pillow 画一张） ----------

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


def generate_cover(target: Path, title: str, author: str = "", tagline: str = "",
                   width: int = 600, height: int = 800) -> Path:
    """画一张 3:4 的书封面（深墨绿底 + 金色纹饰 + 竖排书名），保存为 JPEG。"""
    import random

    from PIL import Image, ImageDraw, ImageFilter

    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    title = (title or "").strip() or "无题"
    author = (author or "").strip() or "佚名"

    # 1) 墨绿渐变底
    img = Image.new("RGB", (width, height))
    draw = ImageDraw.Draw(img)
    top = (18, 45, 37)
    bottom = (6, 15, 13)
    for y in range(height):
        t = y / (height - 1)
        draw.line([(0, y), (width, y)],
                  fill=tuple(int(round(top[i] + (bottom[i] - top[i]) * t)) for i in range(3)))

    # 2) 右上角暖金光晕
    glow = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gx, gy, gr = int(width * 0.72), int(height * 0.18), int(width * 0.46)
    for r in range(gr, 0, -4):
        a = int(30 * (1 - r / gr) ** 1.7)
        gd.ellipse((gx - r, gy - r, gx + r, gy + r), fill=(208, 168, 92, a))
    glow = glow.filter(ImageFilter.GaussianBlur(6))
    img = Image.alpha_composite(img.convert("RGBA"), glow)

    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)

    # 3) 画面中部的蛊阵圆环
    cx, cy = int(width * 0.45), int(height * 0.47)
    for r, alpha in ((126, 58), (168, 40), (212, 26)):
        od.ellipse((cx - r, cy - r, cx + r, cy + r), outline=(206, 170, 96, alpha), width=2)
    glyph_font = _cover_font(int(width * 0.52), serif=True)
    od.text((cx, cy), "蛊", font=glyph_font, fill=(224, 200, 140, 22), anchor="mm")

    # 4) 细碎金粉
    rng = random.Random(20260102)
    for _ in range(90):
        px = rng.randint(40, width - 40)
        py = rng.randint(40, height - 40)
        radius = rng.choice((1, 1, 1, 2))
        alpha = rng.randint(26, 110)
        od.ellipse((px - radius, py - radius, px + radius, py + radius),
                   fill=(224, 194, 128, alpha))

    # 5) 金色双线边框
    od.rectangle((24, 24, width - 25, height - 25), outline=(198, 163, 95, 165), width=2)
    od.rectangle((34, 34, width - 35, height - 35), outline=(198, 163, 95, 80), width=1)

    # 6) 左侧竖排作者名
    author_font = _cover_font(27, serif=True)
    author_text = f"{author} 著"
    ax, ay = 86, 128
    for i, ch in enumerate(author_text[:8]):
        od.text((ax, ay + i * 35), ch, font=author_font, fill=(210, 188, 142, 235), anchor="ma")

    # 7) 右侧竖排书名（字数多时自动缩小）
    chars = list(title[:10])
    if len(chars) <= 3:
        size = int(width * 0.19)
    elif len(chars) <= 5:
        size = int(width * 0.16)
    elif len(chars) <= 7:
        size = int(width * 0.125)
    else:
        size = int(width * 0.1)
    title_font = _cover_font(size, serif=True)
    step = int(size * 1.12)
    total = step * len(chars)
    start_y = max(70, int((height - total) / 2) - 12)
    tx = int(width * 0.745)
    for i, ch in enumerate(chars):
        od.text((tx, start_y + i * step), ch, font=title_font,
                fill=(243, 233, 211, 255), anchor="ma",
                stroke_width=2, stroke_fill=(9, 22, 18, 255))

    # 8) 左上角朱红印章（取书名第一个字）
    seal_size = 46
    sx, sy = 82, 74
    od.rounded_rectangle((sx, sy, sx + seal_size, sy + seal_size), radius=6,
                         fill=(150, 42, 33, 255))
    od.rounded_rectangle((sx + 4, sy + 4, sx + seal_size - 4, sy + seal_size - 4), radius=3,
                         outline=(244, 222, 200, 150), width=1)
    seal_font = _cover_font(28, serif=True)
    od.text((sx + seal_size / 2, sy + seal_size / 2 + 1), title[0], font=seal_font,
            fill=(248, 233, 213, 255), anchor="mm")

    # 9) 底部题记
    tagline = " ".join((tagline or "").split())
    if tagline:
        od.line((84, height - 132, width - 84, height - 132), fill=(198, 163, 95, 90), width=1)
        line_font = _cover_font(22, serif=True)
        od.text((84, height - 108), tagline[:22], font=line_font,
                fill=(196, 177, 143, 230), anchor="la")

    img = Image.alpha_composite(img, overlay).convert("RGB")
    img.save(target, format="JPEG", quality=90, optimize=True)
    return target
