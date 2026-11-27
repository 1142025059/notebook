import markdown
from markupsafe import Markup

_engine = markdown.Markdown(
    extensions=["fenced_code", "tables", "codehilite", "sane_lists"],
    extension_configs={"codehilite": {"css_class": "codehilite", "guess_lang": False}},
)


def render_md(text: str | None) -> Markup:
    """把 Markdown 渲染成 HTML。内容都是本人本地录入的，不做 HTML 转义过滤。"""
    _engine.reset()
    return Markup(_engine.convert(text or ""))


def first_line(text: str | None) -> str:
    """取第一行非空文本作为列表标题（去掉 Markdown 的 # 前缀）。"""
    for line in (text or "").splitlines():
        stripped = line.strip().lstrip("#").strip()
        if stripped:
            return stripped
    return "(无标题)"


def split_tags(text: str | None) -> list[str]:
    """标签以中英文逗号分隔。"""
    normalized = (text or "").replace("，", ",")
    return [t.strip() for t in normalized.split(",") if t.strip()]
