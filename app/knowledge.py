"""知识库内容解析：PDF 文本抽取、网页正文抓取、源码文件夹扫描。

三种来源统一产出纯文本，写回 knowledge_sources.content，供列表预览
和后续 AI 问答检索引用。解析失败抛 KnowledgeError（原始录入仍保留，
可通过「重新解析」重试），不抛异常的输入错误在路由层提前拦截。
"""

import os
import re
import html as html_mod
import urllib.request
from pathlib import Path

from .db import ROOT

FILES_DIR = ROOT / "data" / "files" / "knowledge"

# 同步解析在请求内完成，对超大输入设上限防止拖垮接口
MAX_FILE_BYTES = 50 * 1024 * 1024   # PDF 原文件大小上限
MAX_FETCH_BYTES = 2 * 1024 * 1024   # 网页 HTML 读取上限
MAX_CONTENT_CHARS = 300_000         # 写入库的解析文本长度上限
MAX_FOLDER_FILES = 400              # 文件夹最多读取的文本文件数
MAX_TEXT_FILE_BYTES = 200 * 1024    # 文件夹内单个文件的读取上限

FOLDER_SKIP_DIRS = {
    ".git", ".svn", ".idea", ".vscode", "__pycache__",
    "node_modules", ".venv", "venv", "dist", "build",
    ".pytest_cache", ".mypy_cache",
}
TEXT_EXTS = {
    ".py", ".js", ".ts", ".jsx", ".tsx", ".mjs", ".cjs", ".go", ".java",
    ".kt", ".rs", ".c", ".h", ".cpp", ".hpp", ".cs", ".php", ".rb", ".sh",
    ".ps1", ".bat", ".sql", ".html", ".css", ".scss", ".vue", ".md",
    ".txt", ".yaml", ".yml", ".json", ".toml", ".ini", ".cfg", ".conf",
    ".xml", ".gradle", ".properties", ".proto", ".tf", ".env",
}


class KnowledgeError(Exception):
    """内容解析失败。原始来源仍保留，可重新解析。"""


def source_dir(source_id: int) -> Path:
    return FILES_DIR / str(source_id)


def cap_text(text: str) -> str:
    if len(text) > MAX_CONTENT_CHARS:
        return text[:MAX_CONTENT_CHARS] + "\n\n…（内容过长已截断）"
    return text


def _brief(exc: BaseException, limit: int = 160) -> str:
    return str(exc).strip()[:limit] or type(exc).__name__


# ---------- PDF ----------

def extract_pdf(pdf_path: Path) -> tuple[str, dict]:
    """抽取 PDF 全文，返回 (文本, meta)。meta 里有页数。"""
    try:
        from pypdf import PdfReader
    except ImportError:
        raise KnowledgeError("未安装 pypdf，无法解析 PDF 文本（pip install pypdf）")
    if not pdf_path.is_file():
        raise KnowledgeError("PDF 文件不存在或已被删除")
    try:
        reader = PdfReader(str(pdf_path))
    except Exception as exc:
        raise KnowledgeError(f"PDF 文件损坏或加密，无法解析：{_brief(exc)}")
    pages = []
    for page in reader.pages:
        try:
            pages.append(page.extract_text() or "")
        except Exception:
            pages.append("")
    text = "\n\n".join(p.strip() for p in pages if p and p.strip())
    if not text.strip():
        raise KnowledgeError("PDF 中没有可提取的文本（可能是扫描件或纯图片）")
    return cap_text(text), {"pages": len(reader.pages)}


# ---------- HTML 简历 ----------

def extract_html_file(html_path: Path) -> tuple[str, dict]:
    """读取 HTML 文件并提取可见文本（自动嗅探编码），返回 (文本, meta)。meta 里有页面标题。"""
    if not html_path.is_file():
        raise KnowledgeError("HTML 文件不存在或已被删除")
    try:
        raw = html_path.read_bytes()
    except OSError as exc:
        raise KnowledgeError(f"HTML 文件读取失败：{_brief(exc)}")
    html = _decode(raw, None)
    title = _extract_title(html)
    text = _html_to_text(html)
    if not text.strip():
        raise KnowledgeError("HTML 里没有可提取的文本")
    return cap_text(text), {"title": title}


# ---------- 网页 ----------

def fetch_url(url: str) -> tuple[str, dict]:
    """抓取网页并提取正文，返回 (文本, meta)。meta 里有页面标题。"""
    page = _download(url)
    title = _extract_title(page)
    text = _html_to_text(page)
    if not text.strip():
        raise KnowledgeError("网页没有可提取的正文")
    return cap_text(text), {"title": title}


def _download(url: str) -> str:
    """抓网页：先按系统代理设置请求，失败后直连重试（本机代理经常不在）。
    返回按编码解码后的 HTML 文本。"""
    last_err: BaseException | None = None
    for use_proxy in (True, False):
        try:
            handlers = [] if use_proxy else [urllib.request.ProxyHandler({})]
            opener = urllib.request.build_opener(*handlers)
            req = urllib.request.Request(
                url, headers={"User-Agent": "Mozilla/5.0 (NotebookKnowledge)"}
            )
            with opener.open(req, timeout=8) as resp:
                raw = resp.read(MAX_FETCH_BYTES)
                return _decode(raw, resp.headers.get_content_charset())
        except Exception as exc:
            last_err = exc
    raise KnowledgeError(f"网页抓取失败：{_brief(last_err)}")


def _decode(raw: bytes, declared: str | None) -> str:
    """优先用响应声明的编码，其次从 meta 标签嗅探，再退回 utf-8 / gbk。"""
    candidates = []
    if declared:
        candidates.append(declared.lower())
    else:
        m = re.search(rb'charset=["\']?([A-Za-z0-9_-]+)', raw[:2048])
        if m:
            candidates.append(m.group(1).decode("ascii", "ignore").lower())
    candidates += ["utf-8", "gbk"]
    for enc in candidates:
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def _extract_title(page: str) -> str:
    m = re.search(r"<title[^>]*>(.*?)</title>", page, re.I | re.S)
    if not m:
        return ""
    title = html_mod.unescape(re.sub(r"\s+", " ", m.group(1))).strip()
    return title[:80]


def _html_to_text(page: str) -> str:
    """粗粒度正文提取：去掉脚本样式与标签，保留换行分隔的可见文本。"""
    page = re.sub(r"<(script|style|noscript)\b[^>]*>.*?</\1>", " ", page,
                  flags=re.I | re.S)
    page = re.sub(r"<!--.*?-->", " ", page, flags=re.S)
    text = re.sub(r"<[^>]+>", "\n", page)
    text = html_mod.unescape(text)
    lines = (ln.strip() for ln in text.splitlines())
    return "\n".join(ln for ln in lines if ln)


# ---------- 文件夹 ----------

def scan_folder(folder: Path) -> tuple[str, dict]:
    """扫描源码/文档文件夹，聚合文本文件内容，返回 (文本, meta)。"""
    if not folder.is_dir():
        raise KnowledgeError("文件夹不存在或已被移动")
    chunks: list[str] = []
    file_count = 0
    budget = MAX_CONTENT_CHARS
    for path in _iter_text_files(folder):
        if file_count >= MAX_FOLDER_FILES or budget <= 0:
            break
        try:
            with path.open("rb") as fh:
                data = fh.read(MAX_TEXT_FILE_BYTES)
        except OSError:
            continue
        text = None
        for enc in ("utf-8", "gbk"):
            try:
                text = data.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if text is None:
            continue  # 二进制或未知编码文件，跳过
        rel = path.relative_to(folder).as_posix()
        chunk = f"=== {rel} ===\n{text.strip()}\n"
        chunks.append(chunk)
        budget -= len(chunk)
        file_count += 1
    if not chunks:
        raise KnowledgeError("文件夹里没有可读取的文本文件（只扫描代码/文档类后缀）")
    meta = {"file_count": file_count}
    if file_count >= MAX_FOLDER_FILES or budget <= 0:
        meta["truncated"] = True
    return cap_text("".join(chunks)), meta


def _iter_text_files(folder: Path):
    for dirpath, dirnames, filenames in os.walk(folder):
        # 原地改 dirnames 才能剪枝，不进依赖目录
        dirnames[:] = [d for d in dirnames if d.lower() not in FOLDER_SKIP_DIRS]
        for fn in sorted(filenames):
            path = Path(dirpath) / fn
            if path.suffix.lower() in TEXT_EXTS:
                yield path
