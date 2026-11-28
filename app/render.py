import re
import threading

import markdown
from markupsafe import Markup

_engine = markdown.Markdown(
    # nl2br：单个换行就换行，和 notebox（markdown-it breaks:true）一致，
    # 记事本式书写不必写两个空格
    extensions=["fenced_code", "tables", "codehilite", "sane_lists", "nl2br"],
    extension_configs={"codehilite": {"css_class": "codehilite", "guess_lang": False}},
)
# Markdown 引擎有内部状态（reset/convert），预览接口会并发调用，加锁串行化
_engine_lock = threading.Lock()

# 「只有井号的空标题行」：编辑器里删光标题文字后的残留
_EMPTY_HEADING_RE = re.compile(r"^[ \t]*#{1,6}[ \t]*$")
_FENCE_RE = re.compile(r"^\s*(```+|~~~+)")


def clean_empty_headings(text: str | None) -> str:
    """去掉内容里的空标题行（代码块内的除外），并合并多余空行。"""
    if not text:
        return ""
    kept: list[str] = []
    in_fence = False
    for line in text.splitlines():
        if _FENCE_RE.match(line):
            in_fence = not in_fence
        elif not in_fence and _EMPTY_HEADING_RE.match(line):
            continue
        kept.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(kept))


def render_md(text: str | None) -> Markup:
    """把 Markdown 渲染成 HTML。内容都是本人本地录入的，不做 HTML 转义过滤。"""
    with _engine_lock:
        _engine.reset()
        return Markup(_engine.convert(text or ""))


def first_line(text: str | None) -> str:
    """取第一行非空文本作为列表标题（去掉 Markdown 的 # 前缀）。"""
    for line in (text or "").splitlines():
        stripped = line.strip().lstrip("#").strip()
        if stripped:
            return stripped
    return "(无标题)"
