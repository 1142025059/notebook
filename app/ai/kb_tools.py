"""知识问答 Agent 的只读工具层：浏览目录、搜索内容、按行阅读。

知识库有三类来源，取数方式不同：
- 网页 / PDF：解析好的纯文本存在 `knowledge_sources.content` 里，直接搜文本；
- 文件夹：只登记了本地路径，内容没有预先读取，搜的时候现场扫盘。

工具按「来源 + 路径」寻址：
- `list_files(source, path)`：列出文件夹来源下的一层目录和文件。
- `grep(pattern, source, glob, mode)`：files 模式只回「文件 + 命中次数」
  （先判断该读哪几个），content 模式回具体行；`source` 留空表示全库搜。
- `read(source, path, start, end)`：文本来源按内容行读，文件夹来源按文件读。

几条硬约束：
- 文件夹路径先 resolve 再校验落在该来源目录内，越界一律拒绝；
- 输出必有上限，超了明确告知「已截断」，让模型自己缩小范围；
- 只用标准库。
"""

import fnmatch
import os
import re
from itertools import islice
from pathlib import Path

# 只扫描代码/文档类后缀；二进制与依赖目录跳过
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
    ".xml", ".gradle", ".properties", ".proto", ".tf", ".env", ".tcl", ".in",
}
TEXT_NAMES = {"makefile", "gnumakefile", "dockerfile", "cmakelists.txt"}

TEXT_TYPES = ("pdf", "url")      # 内容已落库的来源
FOLDER_TYPE = "folder"           # 内容按路径现场读的来源

MAX_CONTENT_HITS = 80            # content 模式最多返回的命中行
MAX_FILE_HITS = 60               # files 模式最多返回的文件数
MAX_LIST_ENTRIES = 80
PER_SOURCE_HITS = 24             # 单个来源最多贡献的命中，避免一个来源淹没其它
MAX_SCAN_FILES = 6000            # 单次搜索最多扫描的文件数
MAX_SCAN_BYTES = 64 * 1024 * 1024
MAX_FILE_BYTES = 1536 * 1024
MAX_READ_LINES = 400
DEFAULT_READ_LINES = 120
AROUND_LINES = 8
MAX_GREP_CONTEXT = 3
MAX_STREAM_CHARS = 64 * 1024 * 1024   # 大文件按行号顺序扫读时最多消费多少字符
MAX_RESULT_CHARS = 8000


class ToolError(Exception):
    """工具执行失败：参数不合法、来源不存在、路径越界等，可回灌给模型自纠。"""


# ---------- 来源解析 ----------

def resolve_source(sources: list, needle: str):
    """按 id / 名称 / 路径片段定位一个来源；needle 为空返回 None（表示全部）。"""
    needle = (needle or "").strip()
    if not needle:
        return None
    for src in sources:
        if str(src["id"]) == needle:
            return src
    low = needle.lower()
    for src in sources:
        if (src["name"] or "").lower() == low:
            return src
    partial = [s for s in sources
               if low in (s["name"] or "").lower() or low in (s["uri"] or "").lower()]
    if len(partial) == 1:
        return partial[0]
    if len(partial) > 1:
        names = "、".join(s["name"] for s in partial[:6])
        raise ToolError(f"「{needle}」匹配到多个来源：{names}，请写得更具体或用来源 id")
    names = "、".join(s["name"] for s in sources[:8]) or "（空）"
    raise ToolError(f"找不到来源「{needle}」，现有来源：{names}")


def source_brief(src) -> str:
    kind = "文件夹" if src["source_type"] == FOLDER_TYPE else src["source_type"].upper()
    target = src["uri"] if src["source_type"] == FOLDER_TYPE else f"{len(src['content'] or '')} 字"
    return f"[{kind}] {src['name']}（id={src['id']}）→ {target}"


# ---------- 路径安全 ----------

def safe_path(root: Path, rel: str) -> Path:
    """把模型给的路径解析成真实路径，越出该来源目录即拒绝。"""
    rel = (rel or "").strip().strip('"').strip("'")
    if not rel:
        raise ToolError("path 不能为空")
    try:
        target = (root / rel).resolve() if not os.path.isabs(rel) else Path(rel).resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise ToolError(f"路径无法解析：{rel}（{exc}）")
    if target != root and not target.is_relative_to(root):
        raise ToolError(f"路径超出该来源目录，已拒绝：{rel}")
    return target


# ---------- 文本来源（pdf / url）----------

def _content_hits(lines, rx, prefix: str, limit: int, context: int) -> list[str]:
    """每个条目对应一个命中，邻行只展示一次，不占用命中配额。"""
    matches = list(islice((i for i, line in enumerate(lines) if rx.search(line)), limit))
    results = []
    last_shown = -1
    for pos, hit in enumerate(matches):
        start = max(0, last_shown + 1, hit - context)
        following = matches[pos + 1] if pos + 1 < len(matches) else len(lines)
        stop = min(following, hit + context + 1)
        block = []
        for i in range(start, stop):
            marker = ""
            if context:
                marker = "> " if i == hit else "  "
            value = lines[i][:300] if context else lines[i].strip()[:300]
            block.append(f"{marker}{prefix}{i + 1}: {value}")
        results.append("\n".join(block))
        last_shown = stop - 1
    return results


# ---------- 文件夹来源 ----------

def _read_bytes(path: Path) -> bytes | None:
    try:
        with path.open("rb") as fh:
            data = fh.read(MAX_FILE_BYTES)
    except OSError:
        return None
    if b"\x00" in data[:4096]:
        return None
    return data


def _decode(data: bytes) -> str:
    for enc in ("utf-8", "gbk"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _match_glob(rel: str, name: str, pattern: str) -> bool:
    if not pattern:
        return True
    if "/" in pattern:
        return fnmatch.fnmatch(rel.lower(), pattern.lower())
    return fnmatch.fnmatch(name.lower(), pattern.lower())


def _is_searchable(path: Path) -> bool:
    return (path.suffix.lower() in TEXT_EXTS or path.name.lower() in TEXT_NAMES)


def _is_link(path: Path) -> bool:
    return path.is_symlink() or getattr(path, "is_junction", lambda: False)()


def _iter_files(root: Path, glob: str):
    """按「根目录优先、同层按名字排序」遍历文本文件。"""
    for dirpath, dirnames, filenames in os.walk(root):
        directory = Path(dirpath)
        dirnames[:] = sorted(d for d in dirnames if d.lower() not in FOLDER_SKIP_DIRS
                             and not _is_link(directory / d))
        for fn in sorted(filenames):
            path = directory / fn
            rel = path.relative_to(root).as_posix()
            if _is_searchable(path) and _match_glob(rel, fn, glob) and not path.is_symlink():
                yield path, rel


def list_files(sources: list, source: str, path: str = "") -> dict:
    src = resolve_source(sources, source)
    if src is None or src["source_type"] != FOLDER_TYPE:
        raise ToolError("list_files 必须指定文件夹来源")
    root = Path(src["uri"]).resolve()
    target = safe_path(root, path or ".")
    if not target.is_dir():
        raise ToolError(f"目录不存在：{src['name']}/{path}")
    try:
        entries = []
        for entry in target.iterdir():
            if _is_link(entry):
                continue
            if entry.is_dir():
                if entry.name.lower() not in FOLDER_SKIP_DIRS:
                    entries.append((True, entry.name))
            elif entry.is_file():
                entries.append((False, entry.name))
    except OSError as exc:
        raise ToolError(f"无法列出目录：{path or '.'}") from exc
    entries.sort(key=lambda entry: (not entry[0], entry[1].casefold(), entry[1]))
    folder = target.relative_to(root).as_posix()
    truncated = len(entries) > MAX_LIST_ENTRIES
    head = f"{src['name']}/{folder}（{len(entries)} 项）"
    if truncated:
        head += "（只显示部分条目，可指定子目录或用 grep 限定路径）"
    lines = [name + ("/" if is_dir else "") for is_dir, name in entries[:MAX_LIST_ENTRIES]]
    return {"ok": True, "truncated": truncated, "text": "\n".join([head, *lines])}


def _grep_folder(src, rx, glob: str, mode: str, budget: dict, limit: int, context: int) -> list[str]:
    root = Path(src["uri"])
    if not root.is_dir():
        return [f"{src['name']} · 目录不存在或已被移动：{root}"]
    hits: list[str] = []
    literal = rx.pattern.encode("ascii") if rx.pattern.isascii() and rx.pattern.isalnum() else None
    for path, rel in _iter_files(root, glob):
        if budget["files"] <= 0 or budget["bytes"] <= 0:
            budget["truncated"] = True
            break
        budget["files"] -= 1
        data = _read_bytes(path)
        if data is None:
            continue
        budget["bytes"] -= len(data)
        if len(data) == MAX_FILE_BYTES:
            budget["truncated"] = True
        if literal is not None and literal not in data:
            continue
        prefix = f"{src['name']}/{rel}"
        lines = _decode(data).splitlines()
        if mode == "files":
            count = sum(1 for line in lines for _ in rx.finditer(line))
            if count:
                hits.append(f"{prefix} ({count} 处)")
        else:
            hits.extend(_content_hits(lines, rx, prefix + ":", limit + 1 - len(hits), context))
        if len(hits) > limit:
            break
    return hits


# ---------- grep ----------

def grep(sources: list, pattern: str, source: str = "", glob: str = "",
         mode: str = "files", context: int = 0) -> dict:
    pattern = (pattern or "").strip()
    if not pattern:
        raise ToolError("pattern 不能为空")
    try:
        rx = re.compile(pattern)
    except re.error as exc:
        raise ToolError(f"正则表达式无效：{pattern}（{exc}）")
    glob = (glob or "").replace("\\", "/")
    mode = (mode or "files").strip().lower()
    if mode not in ("files", "content"):
        mode = "files"
    if mode != "content":
        context = 0
    try:
        if isinstance(context, bool):
            raise TypeError
        context = int(context or 0)
    except (TypeError, ValueError):
        raise ToolError(f"context 必须是 0 到 {MAX_GREP_CONTEXT} 的整数")
    if not 0 <= context <= MAX_GREP_CONTEXT:
        raise ToolError(f"context 必须是 0 到 {MAX_GREP_CONTEXT} 的整数")

    one = resolve_source(sources, source)
    chosen = [one] if one else list(sources)
    if not chosen:
        raise ToolError("知识库里还没有来源，无法检索")

    overall = MAX_CONTENT_HITS if mode == "content" else MAX_FILE_HITS
    budget = {"files": MAX_SCAN_FILES, "bytes": MAX_SCAN_BYTES, "truncated": False}
    hits: list[str] = []
    used_sources = 0
    for src in chosen:
        if len(hits) >= overall:
            budget["truncated"] = True
            break
        room = min(PER_SOURCE_HITS, overall - len(hits))
        if src["source_type"] in TEXT_TYPES:
            got = _content_hits((src["content"] or "").splitlines(), rx,
                                f"{src['name']} · L", room + 1, context)
        else:
            got = _grep_folder(src, rx, glob, mode, budget, room, context)
        if len(got) > room:
            budget["truncated"] = True
        if got:
            used_sources += 1
            hits.extend(got[:room])

    found = len(hits)
    if context:
        # 保留完整命中组，避免回灌时从中间截掉命中行。预留统计和截断提示的位置。
        remaining = MAX_RESULT_CHARS - 128
        for index, block in enumerate(hits):
            remaining -= len(block) + 1
            if remaining < 0:
                hits = hits[:index]
                budget["truncated"] = True
                break
    if not hits and found:
        head = f"命中 {found} 条，包含上下文的片段超出显示上限，可用 context=0 查看命中行"
    elif not hits:
        scope = f"（限定来源：{one['name']}）" if one else ""
        head = f"本次扫描没有命中：/{pattern}/{scope}" + (f" glob={glob}" if glob else "")
    else:
        head = f"命中 {found} 条"
        if len(hits) < found:
            head += f"，仅显示前 {len(hits)} 条"
        if context:
            head += "（> 标记命中行）"
        else:
            head += f"，涉及 {used_sources} 个来源"
    if budget["truncated"]:
        head += "（扫描或结果受限，请缩小范围：加 glob、指定 source 或换更精确的模式）"
    return {"ok": True, "hit_count": len(hits), "truncated": budget["truncated"],
            "text": "\n".join([head, *hits])}


# ---------- read ----------

def _stream_window(stream, start: int, end: int, column: int):
    """按行流式读取，只保留 [start, end] 窗口；读到 end 之后再读一行就停。

    返回值第二项是总行数：读到 EOF 才知道，中途提前停就是 None（表示「还有更多」）。
    行号从 1 开始；column 是窗口首行的起始字符位置（1 起算，用于续读超长行）。
    """
    window = []
    value = ""
    lineno, length, scanned = 1, 0, 0
    for block in iter(lambda: stream.read(65536), ""):
        # TextIOWrapper 已归一化 CRLF；其余分隔符与小文件的 splitlines 一致。
        for part in block.splitlines(keepends=True):
            if lineno > end:
                return window, None
            scanned += len(part)
            if lineno < start and scanned > MAX_STREAM_CHARS:
                raise ToolError(
                    f"文件很大（已读 {MAX_STREAM_CHARS // (1024 * 1024)}MB 还没到第 {start} 行），"
                    f"请先用 grep 定位行号再读")
            newline = part.endswith(("\n", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"))
            part = part[:-1] if newline else part
            if lineno >= start:
                skip = max(0, column - 1 - length) if lineno == start else 0
                space = MAX_RESULT_CHARS + 1 - len(value)
                value += part[skip:skip + space]
            length += len(part)
            if newline:
                if lineno >= start:
                    window.append(value)
                value, length = "", 0
                lineno += 1
    if length and lineno >= start:
        window.append(value)
    return window, lineno if length else lineno - 1


def _large_file_window(target: Path, start: int, end: int, column: int):
    """大文件只保留请求的行，读到下一行即可确认能继续，避免把搜索字节上限当 EOF。"""
    for encoding, errors in (("utf-8", "strict"), ("gbk", "strict"), ("utf-8", "replace")):
        try:
            with target.open(encoding=encoding, errors=errors) as stream:
                return _stream_window(stream, start, end, column)
        except UnicodeDecodeError:
            continue
        except OSError as exc:
            raise ToolError(f"读取文件失败：{target.name}") from exc


def read(sources: list, source: str, path: str = "", start=None,
         end: int = 0, around=None, column=1) -> dict:
    src = resolve_source(sources, source)
    if src is None:
        raise ToolError("read 必须指定 source（来源名称或 id，可先用 grep 不带 source 找）")
    start_given = start is not None
    try:
        start = max(1, int(start or 1))
        end = int(end or 0)
        column = int(column or 1)
    except (TypeError, ValueError):
        raise ToolError("start / end / column 必须是整数")
    if column < 1:
        raise ToolError("column 必须是从 1 开始的字符位置")
    if around is not None:
        # 锚点与显式区间是两种用法：混用容易读出一段自己都没预期的范围
        try:
            around = int(around)
        except (TypeError, ValueError):
            raise ToolError("around 必须是正整数行号")
        if around < 1 or start_given or end or column != 1:
            raise ToolError("around 应单独指定正整数行号，与 start/end/column 分开使用")
        start, end = max(1, around - AROUND_LINES), around + AROUND_LINES
    if end <= 0:
        end = start + DEFAULT_READ_LINES - 1
    end = min(max(end, start), start + MAX_READ_LINES - 1)
    large = False
    if src["source_type"] in TEXT_TYPES:
        text = src["content"] or ""
        head_name = f"{src['name']}（{src['source_type']}，已解析全文）"
    else:
        root = Path(src["uri"]).resolve()
        if not root.is_dir():
            raise ToolError(f"来源目录不存在或已被移动：{root}")
        if not (path or "").strip():
            raise ToolError("文件夹来源的 read 必须指定 path（可先用 grep 拿到文件路径）")
        target = safe_path(root, path)
        if not target.exists():
            raise ToolError(f"文件不存在：{path}")
        if target.is_dir():
            raise ToolError(f"{path} 是目录，不是文件")
        data = _read_bytes(target)
        if data is None:
            raise ToolError(f"{path} 不是文本文件或无法解码")
        large = len(data) == MAX_FILE_BYTES
        if large:
            chunk, total = _large_file_window(target, start, end, column)
        else:
            text = _decode(data)
        head_name = f"{src['name']}/{path}"

    if not large:
        lines = text.splitlines()
        total = len(lines)
        if total:
            start = min(start, total)
        chunk = lines[start - 1:end]
    if not chunk:
        if total:
            raise ToolError(f"文件已结束，起始行 {start} 超出范围")
        return {"ok": True, "truncated": False, "text": f"{head_name} 是空的"}
    if not large:
        chunk[0] = chunk[0][column - 1:]
    if column > 1 and not chunk[0]:
        raise ToolError(f"column 超出第 {start} 行的长度")
    return _read_page(head_name, chunk, start, total, around, column)


def _read_page(head_name: str, chunk: list[str], start: int, total: int | None,
               around: int | None, column: int) -> dict:
    """优先保留锚点，按实际装入正文的行和字符生成续读参数。"""
    head_name = head_name[:500]
    room = MAX_RESULT_CHARS - len(head_name) - 160
    if around is not None:
        anchor = min(max(0, around - start), len(chunk) - 1)
        first = anchor
        before_room = max(0, room - min(room, len(chunk[anchor]) + 32))
        while first > 0 and len(chunk[first - 1]) + 32 <= before_room:
            before_room -= len(chunk[first - 1]) + 32
            first -= 1
        start += first
        chunk = chunk[first:]
    body = []
    next_column = 1
    for lineno, value in enumerate(chunk, start):
        prefix = f"{lineno:>5}→ "
        available = max(0, room - len(prefix) - 1)
        if len(value) > available:
            if not body and available:
                body.append(prefix + value[:available])
                next_column = column + available
            break
        body.append(prefix + value)
        room -= len(body[-1]) + 1
    if not body:
        return {"ok": True, "truncated": True, "next_start": start, "next_column": column,
                "text": f"{head_name} 这一段内容过长，单次结果放不下，请用更小的行为单位读取"}
    last = start + len(body) - 1
    next_start = last if next_column > 1 else last + 1
    more = total is None or next_start <= total
    head = f"{head_name} 第 {start}-{last} 行"
    if total is not None:
        head += f" / 共 {total} 行"
    if column > 1:
        head += f"（首行从第 {column} 字符开始）"
    if more:
        head += f"（续读 start={next_start}"
        if next_column > 1:
            head += f", column={next_column}，末行仅部分返回"
        head += "）"
    return {"ok": True, "text": "\n".join([head, *body]), "truncated": more,
            "next_start": next_start if more else None, "next_column": next_column if more else None}


# ---------- 对外调度 ----------

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "列出文件夹来源的一层目录和文件名。还不知道源码布局或想找测试、配置时使用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "source": {"type": "string", "description": "文件夹来源名称或 id"},
                    "path": {"type": "string", "description": "相对目录路径，留空列出根目录"},
                },
                "required": ["source"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "grep",
            "description": (
                "在知识库里逐行搜索正则。已知函数名、宏名或报错时，用 content 直接拿命中行和行号；"
                "关键词较宽时，用 files 找候选文件。source 留空表示搜全部来源。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string",
                                "description": "单行正则表达式，例如 ^int dictRehash\\("},
                    "source": {"type": "string",
                               "description": "可选，限定某个来源（名称或 id）；留空搜全部"},
                    "glob": {"type": "string",
                             "description": "可选，只在这些文件里搜（仅文件夹来源），如 *.c 或 src/*"},
                    "mode": {"type": "string", "enum": ["files", "content"],
                             "description": "files=列出文件（默认），content=列出命中行"},
                    "context": {"type": "integer", "minimum": 0, "maximum": MAX_GREP_CONTEXT,
                                "description": "content 模式每个命中前后各显示几行，默认 0。精确搜索可用 2 或 3。"},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read",
            "description": (
                "读取来源里的指定行范围，返回带行号的内容。网页/PDF 来源直接读解析文本；"
                "文件夹来源必须给 path。用 around 查看命中附近，用 start/end 精读指定范围。"
                "多个已知且相互独立的位置可在同一轮分别调用 read，继续阅读时使用返回的续读参数。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "source": {"type": "string", "description": "来源名称或 id"},
                    "path": {"type": "string",
                             "description": "文件夹来源内的相对路径，例如 src/dict.c"},
                    "start": {"type": "integer", "description": "起始行号，默认 1"},
                    "end": {"type": "integer", "description": "结束行号（含），默认 start+119"},
                    "around": {"type": "integer", "minimum": 1,
                               "description": "锚点行号，前后最多各 8 行。与 start/end/column 分开使用。"},
                    "column": {"type": "integer", "minimum": 1,
                               "description": "续读超长行时，按返回的位置从该字符开始（从 1 计数）。"},
                },
                "required": ["source"],
            },
        },
    },
]

TOOL_NAMES = {t["function"]["name"] for t in TOOLS}

# ---------- 工具元信息：AI 配置页按「读 / 写」分组展示，并供能力勾选启用 ----------
#
# TOOLS 里是发给模型的 schema，这里补上给人看的分类与说明。新增工具时两边都要加：
# category 决定它落在「只读」还是「写」分组里——写操作要单独一组，因为授权风险
# 完全不同（只读最多查错，写会改数据），界面上也不该和读工具混在一起。
TOOL_CATEGORIES = (("read", "只读工具"), ("write", "写工具"))

TOOL_META = {
    "list_files": {
        "category": "read",
        "title": "列目录",
        "desc": "列出文件夹来源的一层目录和文件名，用来摸清源码布局或找测试、配置。",
        "params": "source（必填）、path（相对目录，留空列根目录）",
    },
    "grep": {
        "category": "read",
        "title": "全文检索",
        "desc": "在知识库里逐行跑正则：直接拿命中行和行号，或用文件模式找候选文件。",
        "params": "pattern（必填）、source、glob、mode（files / content）、context（0–3 行）",
    },
    "read": {
        "category": "read",
        "title": "读取片段",
        "desc": "读取来源里指定行范围的内容，返回带行号的文本，用于确认实现分支与边界。",
        "params": "source（必填）、path（文件夹来源必填）、around 或 start/end、column（长行续读）",
    },
}

DEFAULT_TOOL_NAMES = tuple(t["function"]["name"] for t in TOOLS)


def tool_catalog() -> list[dict]:
    """按读 / 写分组的工具清单，顺序沿用 TOOLS 的定义顺序。"""
    catalog = []
    for key, name in TOOL_CATEGORIES:
        items = []
        for spec in TOOLS:
            tool_name = spec["function"]["name"]
            meta = TOOL_META.get(tool_name, {})
            if meta.get("category", "read") != key:
                continue
            items.append({
                "name": tool_name,
                "title": meta.get("title", tool_name),
                "desc": meta.get("desc", ""),
                "params": meta.get("params", ""),
                "category": key,
            })
        catalog.append({"key": key, "name": name, "tools": items})
    return catalog


def select_tools(names) -> list[dict]:
    """按启用名单过滤工具 schema。names 为 None 表示不限制（用全部工具）。"""
    if names is None:
        return list(TOOLS)
    wanted = {str(n) for n in names}
    return [t for t in TOOLS if t["function"]["name"] in wanted]


def run_tool(sources: list, name: str, args: dict) -> dict:
    """执行一次工具调用。返回 {ok, text, truncated}；参数错误抛 ToolError。"""
    args = args or {}
    if not sources:
        raise ToolError("知识库里还没有任何来源，无法检索")
    if name == "list_files":
        return list_files(sources, str(args.get("source") or ""), path=str(args.get("path") or ""))
    if name == "grep":
        return grep(sources, str(args.get("pattern") or ""),
                    source=str(args.get("source") or ""),
                    glob=str(args.get("glob") or ""),
                    mode=str(args.get("mode") or "files"), context=args.get("context", 0))
    if name == "read":
        return read(sources, str(args.get("source") or ""),
                    path=str(args.get("path") or ""),
                    start=args.get("start"), end=args.get("end") or 0,
                    around=args.get("around"), column=args.get("column", 1))
    raise ToolError(f"未知工具：{name}（可用：{', '.join(sorted(TOOL_NAMES))}）")


def clip(text: str, limit: int = MAX_RESULT_CHARS) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit] + "\n…（输出过长已截断，请缩小范围或分段读取）", True
