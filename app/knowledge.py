"""知识库来源录入：PDF 抽文本、网页抓正文、文件夹登记路径。

三类来源的存储策略不同：
- PDF / 网页：解析成纯文本写回 `knowledge_sources.content`，供预览和检索；
- 文件夹：**只记录目录地址**，不预先读取、不聚合全文。目录可能很大（Redis
  源码十几万文件 / 十几 MB），把它读成一段文本既装不下也没意义——真正
  要用的时候由「知识问答 Agent」现场 grep / read（见 app/ai/kb_tools.py）。

解析失败抛 KnowledgeError（原始录入仍保留，可通过「重新解析」重试），
不抛异常的输入错误在路由层提前拦截。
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
MAX_CONTENT_CHARS = 300_000         # 写入库的解析文本长度上限（PDF / 网页）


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
    """抓网页：一律直连，不走系统代理。返回按编码解码后的 HTML 文本。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0 (NotebookKnowledge)"}
    )
    try:
        with opener.open(req, timeout=8) as resp:
            raw = resp.read(MAX_FETCH_BYTES)
            return _decode(raw, resp.headers.get_content_charset())
    except Exception as exc:
        raise KnowledgeError(f"网页抓取失败：{_brief(exc)}")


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

def check_folder(folder: Path) -> dict:
    """文件夹来源只登记地址：确认目录还在就算成功，不读取内容。"""
    if not folder.is_dir():
        raise KnowledgeError("文件夹不存在或已被移动，请重新选择路径")
    try:
        entries = sum(1 for _ in os.scandir(folder))
    except OSError:
        entries = 0
    return {"entries": entries}
