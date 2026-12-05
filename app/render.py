"""Markdown 渲染引擎：markdown-it-py（notebox 同款 markdown-it 的 Python 移植）。

行为与 notebox 对齐：CommonMark 规则（列表可以打断段落，不需要空行）、
单个换行即换行（breaks）、关闭原始 HTML、裸链接自动转链接、链接新窗口打开。
代码块继续用 Pygments 高亮，输出结构与旧 codehilite 一致，样式不用改。
"""

import re
import threading
from xml.sax.saxutils import escape

from markdown_it import MarkdownIt
from markupsafe import Markup
from pygments import highlight as _pygments_highlight
from pygments.formatters import HtmlFormatter
from pygments.lexers import get_lexer_by_name

# 「只有井号的空标题行」：编辑器里删光标题文字后的残留
_EMPTY_HEADING_RE = re.compile(r"^[ \t]*#{1,6}[ \t]*$")
_FENCE_RE = re.compile(r"^\s*(```+|~~~+)")
# 列表项行：最多 3 个空格缩进 + 无序/有序标记 + 至少一个空白（`*加粗*` 这种不会被当成列表）
_LIST_ITEM_RE = re.compile(r"^ {0,3}(?:[-*+]|\d{1,9}[.)])(?:[ \t]+|$)")
# 这些开头本身是块级结构，CommonMark 里就能打断列表项段落，不需要额外补空行
_BLOCK_START_RE = re.compile(r"^ {0,3}(?:#{1,6}[ \t]|>|\||[-*_]{3,}[ \t]*$)")

# nowrap 模式：Pygments 只出高亮 span，由我们自己包 <pre>。
# markdown-it-py 约定 highlight 返回值以 <pre 开头才被原样使用，否则会被转义进 <code>。
_formatter = HtmlFormatter(nowrap=True)


def _highlight(code: str, lang: str, attrs: str) -> str:
    """代码块高亮；没有语言标记或未知语言时原样转义输出。"""
    if lang:
        try:
            lexer = get_lexer_by_name(lang, stripall=False)
        except Exception:
            lexer = None
        if lexer is not None:
            body = _pygments_highlight(code, lexer, _formatter)
            return f'<pre class="codehilite"><code>{body}</code></pre>'
    return f'<pre class="codehilite"><code>{escape(code)}</code></pre>'


_md = MarkdownIt(
    "js-default",
    {
        "html": False,     # 只渲染 Markdown 语法本身（与 notebox 一致），粘贴内容夹带的标签不生效
        "linkify": True,   # 裸链接自动转链接
        "breaks": True,    # 单个换行就换行，记事本式书写不必写两个空格
        "highlight": _highlight,
    },
)

# 链接一律新窗口打开（与 notebox 一致）：先补属性，再走默认的 token 输出
def _link_open(self, tokens, idx, options, env):
    tokens[idx].attrSet("target", "_blank")
    tokens[idx].attrSet("rel", "noopener noreferrer")
    return self.renderToken(tokens, idx, options, env)


_md.add_render_rule("link_open", _link_open)

# markdown-it-py 的 render 是纯函数调用，但官方未承诺实例线程安全，预览会并发，加锁兜底
_render_lock = threading.Lock()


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


def detach_list_blocks(text: str | None) -> str:
    """把列表块后紧跟的顶格正文断开成新段落。

    CommonMark 把「- 列表项」下面紧贴的顶格一行当成同一段的惰性续行，
    于是中文书写里「列表写完、换行继续写正文」的内容会被吞进最后一条列表项，
    渲染出来带着缩进和项目符号的位置。这里在那行前面补一个空行，让它另起一段：

        - qoder            - qoder
        等，我我我      →   （空行）
                          等，我我我

    只处理顶格行：缩进的行仍然算列表项内容（多行列表项、嵌套列表不受影响），
    代码块内原样保留，标题 / 引用 / 表格 / 分隔线这些块级行本来就能打断列表。
    """
    if not text or "\n" not in text:
        return text or ""
    out: list[str] = []
    in_fence = False
    in_list = False
    for line in text.split("\n"):
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            in_list = False
            out.append(line)
            continue
        if in_fence:
            out.append(line)
            continue
        if not line.strip():
            in_list = False
            out.append(line)
            continue
        if _LIST_ITEM_RE.match(line):
            in_list = True
            out.append(line)
            continue
        if line[0] in " \t" or _BLOCK_START_RE.match(line):
            out.append(line)
            continue
        if in_list:
            out.append("")
            in_list = False
        out.append(line)
    return "\n".join(out)


def render_md(text: str | None) -> Markup:
    """把 Markdown 渲染成 HTML（编辑器预览与最终展示共用这一个函数）。"""
    with _render_lock:
        return Markup(_md.render(detach_list_blocks(text)))


def first_line(text: str | None) -> str:
    """取第一行非空文本作为列表标题（去掉 Markdown 的 # 前缀和列表符号）。"""
    for line in (text or "").splitlines():
        stripped = line.strip().lstrip("#").strip()
        # 摘要行里带着「- 」「1. 」这类列表符号看着脏，去掉再显示
        stripped = re.sub(r"^(?:[-*+]\s+|\d+[.)]\s+)", "", stripped).strip()
        if stripped:
            return stripped
    return "(无标题)"
