"""Markdown 渲染引擎：markdown-it-py（notebox 同款 markdown-it 的 Python 移植）。

行为与 notebox 对齐：CommonMark 规则（列表可以打断段落，不需要空行）、
单个换行即换行（breaks）、关闭原始 HTML、裸链接自动转链接、链接新窗口打开。
代码块继续用 Pygments 高亮，输出结构与旧 codehilite 一致，样式不用改。
"""

import html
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


# 行内高亮：==文字== 默认黄色底，==#ffc300|文字== 指定底色（忠实原文导入用来还原
# 公众号重点文字的背景色；原始 HTML 仍关闭，只解析这一种受控语法）
def _mark_inline(state, silent: bool) -> bool:
    src = state.src
    pos = state.pos
    if not src.startswith("==", pos):
        return False
    end = src.find("==", pos + 2)
    if end < 0 or end == pos + 2:
        return False
    content = src[pos + 2:end]
    if "\n" in content or not content.strip():
        return False
    color = ""
    if content.startswith("#"):
        bar = content.find("|")
        if bar > 0 and re.fullmatch(r"[0-9a-fA-F]{3,6}", content[1:bar]):
            color = "#" + content[1:bar]
            content = content[bar + 1:]
    if not content.strip() or content[:1].isspace() or content[-1:].isspace():
        return False
    if not silent:
        open_tok = state.push("mark_open", "mark", 1)
        open_tok.attrSet("style", f"background-color: {color or '#ffd100'}")
        open_tok.markup = "=="
        state.md.inline.parse(content, state.md, state.env, state.tokens)
        close_tok = state.push("mark_close", "mark", -1)
        close_tok.markup = "=="
    state.pos = end + 2
    return True


_md.inline.ruler.before("emphasis", "mark", _mark_inline)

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


# 图片展示尺寸约定：正文里写 ![alt](url#w=50px) / ![alt](url#w=30pct) / ![alt](url#w=50px~r=15deg) 时，
# 渲染成 <img> 去掉片段并补 style="width:...;transform:rotate(...)"（忠实原文导入用来还原原页面里被缩小的图标）
_IMG_WIDTH_RE = re.compile(
    r'(<img\b[^>]*?\bsrc=")([^"]*?)#w=(\d+(?:\.\d+)?)(px|pct)(?:~r=(-?\d+(?:\.\d+)?)deg)?(")')
_FIGURE_P_RE = re.compile(r"<p>\s*(<img\b[^>]*>)\s*</p>")


def _apply_img_widths(html_text: str) -> str:
    def repl(match: re.Match) -> str:
        unit = "%" if match.group(4) == "pct" else "px"
        styles = [f"width:{match.group(3)}{unit}", "max-width:100%"]
        if match.group(5):
            styles.append(f"transform:rotate({match.group(5)}deg)")
        return (f'{match.group(1)}{match.group(2)}{match.group(6)}'
                f' class="md-inline-img" style="{";".join(styles)}"')

    return _IMG_WIDTH_RE.sub(repl, html_text)


def render_md(text: str | None) -> Markup:
    """把 Markdown 渲染成 HTML（编辑器预览与最终展示共用这一个函数）。"""
    with _render_lock:
        html_text = _apply_img_widths(_md.render(detach_list_blocks(text)))
    # 独占一段的图片标记出来，样式上居中留白；和文字同一段的图片保持行内
    html_text = _FIGURE_P_RE.sub(r'<p class="md-figure">\1</p>', html_text)
    return Markup(html_text)


# 目录只抓正文里的标题；Markdown 渲染关闭了原始 HTML，标题内只有 <code>/<em>/<a> 这类行内标签
_TOC_HEADING_RE = re.compile(r"<(h[1-4])([^>]*)>(.*?)</\1>", re.S | re.I)
_TOC_TAG_RE = re.compile(r"<[^>]+>")


def _heading_slug(text: str) -> str:
    """标题纯文本转锚点：保留中英文数字，空白和标点折成连字符。"""
    text = (text or "").strip().lower()
    text = re.sub(r"[^\w]+", "-", text, flags=re.UNICODE)
    text = re.sub(r"-{2,}", "-", text).strip("-_")
    return text[:64].strip("-_") or "section"


def render_md_with_toc(text: str | None) -> tuple[Markup, list[dict]]:
    """渲染 Markdown，并给 h1~h4 补上稳定 id，同时返回目录项。

    目录项是 {"level", "id", "text"}，顺序与正文一致；重复标题自动补 -2/-3。
    只在知识总结详情页使用，普通 render_md 的 HTML 不变。
    """
    rendered = str(render_md(text))
    toc: list[dict] = []
    used: dict[str, int] = {}

    def add_id(match: re.Match) -> str:
        tag = match.group(1).lower()
        attrs = match.group(2) or ""
        inner = match.group(3)
        plain = html.unescape(_TOC_TAG_RE.sub("", inner)).strip()
        base = _heading_slug(plain)
        used[base] = used.get(base, 0) + 1
        hid = f"sec-{base}" if used[base] == 1 else f"sec-{base}-{used[base]}"
        toc.append({"level": int(tag[1]), "id": hid, "text": plain})
        return f'<{tag}{attrs} id="{hid}">{inner}</{tag}>'

    out = _TOC_HEADING_RE.sub(add_id, rendered)
    return Markup(out), toc


def first_line(text: str | None) -> str:
    """取第一行非空文本作为列表标题（去掉 Markdown 的 # 前缀和列表符号）。"""
    for line in (text or "").splitlines():
        stripped = line.strip().lstrip("#").strip()
        # 摘要行里带着「- 」「1. 」这类列表符号看着脏，去掉再显示
        stripped = re.sub(r"^(?:[-*+]\s+|\d+[.)]\s+)", "", stripped).strip()
        if stripped:
            return stripped
    return "(无标题)"
