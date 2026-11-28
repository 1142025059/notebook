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


def render_md(text: str | None) -> Markup:
    """把 Markdown 渲染成 HTML（编辑器预览与最终展示共用这一个函数）。"""
    with _render_lock:
        return Markup(_md.render(text or ""))


def first_line(text: str | None) -> str:
    """取第一行非空文本作为列表标题（去掉 Markdown 的 # 前缀）。"""
    for line in (text or "").splitlines():
        stripped = line.strip().lstrip("#").strip()
        if stripped:
            return stripped
    return "(无标题)"
