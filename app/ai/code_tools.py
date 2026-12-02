"""Agent 的只读工具层：grep 定位、read 精读。

设计要点（对应「知识库把 30 万字塞进一个字段」的反面）：
- 不预先把源码读进任何地方，每个工具调用都是现场扫盘 / 现场读文件；
- 所有路径先 resolve 再校验落在工作空间内，越界一律拒绝（本地应用，
  模型能读任意绝对路径等于把整台机器交出去）；
- 输出必然有上限，超了明确告知「已截断，请缩小范围」，让模型自己收敛，
  而不是回灌几万行把上下文撑爆；
- 只用标准库，不依赖 ripgrep——没装 rg 的机器上照样工作。

对外只有两个函数：`run_tool(root, name, args)` 供循环调用，
`TOOLS` 是发给模型的 function schema。
"""

import fnmatch
import os
import re
from pathlib import Path

from ..knowledge import FOLDER_SKIP_DIRS, TEXT_EXTS

MAX_CONTENT_HITS = 80          # content 模式最多返回的命中行数
MAX_FILE_HITS = 60             # files 模式最多返回的文件数
MAX_SCAN_FILES = 20000         # 单次搜索最多扫描的文件数
MAX_SCAN_BYTES = 64 * 1024 * 1024   # 单次搜索最多读取的字节数
MAX_FILE_BYTES = 1536 * 1024   # 单个文件参与搜索 / 读取的上限
MAX_READ_LINES = 400           # read 一次最多返回的行数
DEFAULT_READ_LINES = 120


class ToolError(Exception):
    """工具执行失败：参数不合法、路径越界、文件不存在等，可回灌给模型自纠。"""


# ---------- 路径安全 ----------

def workspace_root(path: str | Path) -> Path:
    """校验并返回工作空间根目录；不存在或不是目录抛 ToolError。"""
    raw = str(path or "").strip()
    if not raw:
        raise ToolError("工作空间未设置")
    try:
        root = Path(raw).expanduser().resolve()
    except (OSError, RuntimeError) as exc:
        raise ToolError(f"工作空间路径无效：{exc}")
    if not root.is_dir():
        raise ToolError(f"工作空间不是已存在的目录：{root}")
    return root


def safe_path(root: Path, rel: str) -> Path:
    """把模型给的相对路径解析成真实路径，越出工作空间即拒绝。"""
    rel = (rel or "").strip().strip('"').strip("'")
    if not rel:
        raise ToolError("path 不能为空")
    try:
        target = (root / rel).resolve() if not os.path.isabs(rel) else Path(rel).resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise ToolError(f"路径无法解析：{rel}（{exc}）")
    if target != root and not target.is_relative_to(root):
        raise ToolError(f"路径超出工作空间，已拒绝：{rel}")
    return target


def rel_posix(root: Path, path: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


# ---------- 文件遍历 ----------

def _is_text_file(path: Path) -> bool:
    if path.suffix.lower() not in TEXT_EXTS:
        return False
    try:
        with path.open("rb") as fh:
            return b"\x00" not in fh.read(4096)
    except OSError:
        return False


def _match_glob(rel: str, name: str, pattern: str) -> bool:
    """glob 支持两种写法：含 / 的按相对路径匹配，否则只匹配文件名。"""
    if not pattern:
        return True
    if "/" in pattern:
        return fnmatch.fnmatch(rel.lower(), pattern.lower())
    return fnmatch.fnmatch(name.lower(), pattern.lower())


def _iter_files(root: Path, glob: str):
    """按「根目录优先、同层按名字排序」遍历文本文件，产出 (path, rel)。"""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d.lower() not in FOLDER_SKIP_DIRS)
        for fn in sorted(filenames):
            path = Path(dirpath) / fn
            if path.suffix.lower() not in TEXT_EXTS:
                continue
            rel = rel_posix(root, path)
            if not _match_glob(rel, fn, glob):
                continue
            yield path, rel


def _read_bytes(path: Path) -> bytes | None:
    """读文件原始字节（截到上限）；二进制返回 None。"""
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


def _read_text(path: Path) -> str | None:
    """读文本文件（截到上限），二进制或不可解码返回 None。"""
    data = _read_bytes(path)
    return None if data is None else _decode(data)


# ---------- grep ----------

def grep(root: Path, pattern: str, glob: str = "", mode: str = "files",
         max_hits: int = 0) -> dict:
    """按正则搜索源码。

    mode="files"   只回「文件 + 命中次数」，用于判断该读哪几个文件；
    mode="content" 回「文件:行号: 该行内容」，用于定位到具体位置。
    """
    pattern = (pattern or "").strip()
    if not pattern:
        raise ToolError("pattern 不能为空；想列出文件请用 mode=files 配一个宽泛的模式")
    try:
        rx = re.compile(pattern)
    except re.error as exc:
        raise ToolError(f"正则表达式无效：{pattern}（{exc}）")
    # 纯 ASCII 的模式先在原始字节上预筛，命中的文件才解码：整仓 16MB 源码
    # 不必逐字解码，一次搜索从秒级降到百毫秒级。非 ASCII 模式退回解码后匹配。
    rx_bytes = None
    if pattern.isascii():
        try:
            rx_bytes = re.compile(pattern.encode("ascii"))
        except re.error:
            rx_bytes = None
    mode = (mode or "files").strip().lower()
    if mode not in ("files", "content"):
        mode = "files"
    limit = max_hits if 0 < max_hits <= MAX_CONTENT_HITS else (
        MAX_CONTENT_HITS if mode == "content" else MAX_FILE_HITS
    )

    hits: list[str] = []
    scanned = files_seen = 0
    scan_bytes = 0
    truncated = False

    for path, rel in _iter_files(root, glob):
        if files_seen >= MAX_SCAN_FILES or scan_bytes >= MAX_SCAN_BYTES:
            truncated = True
            break
        data = _read_bytes(path)
        if data is None:
            continue
        scan_bytes += len(data)
        if rx_bytes is not None:
            if not rx_bytes.search(data):
                continue
            files_seen += 1
            if mode == "files":
                # 只报命中次数，不必解码整份文件：直接数字节级匹配
                hits.append(f"{rel} ({sum(1 for _ in rx_bytes.finditer(data))} 处)")
                scanned += 1
                if len(hits) >= limit:
                    truncated = True
                    break
                continue
            text = _decode(data)
        else:
            text = _decode(data)
            if not rx.search(text):
                continue
            files_seen += 1
        scanned += 1
        lines = text.splitlines()
        matched = [(i, ln) for i, ln in enumerate(lines, 1) if rx.search(ln)]
        if not matched:
            # 命中的是跨行结构，只能给出文件级别的结论
            hits.append(f"{rel} (1)")
            if len(hits) >= limit:
                truncated = True
                break
            continue
        if mode == "files":
            hits.append(f"{rel} ({len(matched)} 处)")
            if len(hits) >= limit:
                truncated = True
                break
        else:
            for lineno, line in matched:
                hits.append(f"{rel}:{lineno}: {line.strip()[:400]}")
                if len(hits) >= limit:
                    truncated = True
                    break
            if truncated:
                break

    if not hits:
        return {
            "ok": True,
            "hit_count": 0,
            "text": f"没有命中：/{pattern}/" + (f"（限定 {glob}）" if glob else ""),
            "truncated": False,
        }
    body = "\n".join(hits)
    if mode == "files":
        head = f"命中 {scanned} 个文件"
    else:
        head = f"命中 {len(hits)} 行"
    if truncated:
        head += f"（结果已截断到 {limit} 条，请缩小 glob 或改用更精确的模式）"
    return {"ok": True, "hit_count": len(hits), "text": f"{head}\n{body}",
            "truncated": truncated}


# ---------- read ----------

def read_lines(root: Path, rel: str, start: int = 1, end: int = 0) -> dict:
    """读文件指定行范围，返回带行号的文本。"""
    path = safe_path(root, rel)
    if not path.exists():
        raise ToolError(f"文件不存在：{rel}")
    if path.is_dir():
        raise ToolError(f"{rel} 是目录，不是文件")
    if path.suffix.lower() not in TEXT_EXTS:
        raise ToolError(f"{rel} 不是可读的文本文件（后缀不在白名单内）")
    text = _read_text(path)
    if text is None:
        raise ToolError(f"{rel} 不是文本文件或无法解码")
    lines = text.splitlines()
    total = len(lines)
    if total == 0:
        return {"ok": True, "text": f"{rel} 是空文件", "truncated": False}
    try:
        start = max(1, int(start or 1))
        end = int(end or 0)
    except (TypeError, ValueError):
        raise ToolError("start / end 必须是整数行号")
    if end <= 0:
        end = start + DEFAULT_READ_LINES - 1
    if end < start:
        end = start
    end = min(end, start + MAX_READ_LINES - 1, total)
    start = min(start, total)
    chunk = lines[start - 1:end]
    numbered = "\n".join(f"{start + i:>5}→ {ln}" for i, ln in enumerate(chunk))
    head = f"{rel} 第 {start}-{end} 行 / 共 {total} 行"
    if end < total:
        head += "（未到文件末尾，需要更多就用 start/end 继续）"
    return {"ok": True, "text": f"{head}\n{numbered}", "truncated": end < total}


# ---------- 对外调度 ----------

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "grep",
            "description": (
                "在源码工作空间里按正则搜索。mode=files 只返回命中的文件名和命中次数，"
                "用来判断该读哪几个文件；mode=content 返回命中的具体行和行号，用来定位位置。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string",
                                "description": "正则表达式，例如 dictRehash|rehash_step"},
                    "glob": {"type": "string",
                             "description": "可选，只在这些文件中搜，例如 *.c 或 src/*"},
                    "mode": {"type": "string", "enum": ["files", "content"],
                             "description": "files=只列文件（默认，先用它），content=列出命中行"},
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
                "读取某个文件的指定行范围，返回内容带行号。先用 grep 定位到行号再读，"
                "不要整文件盲读；一次默认返回 120 行。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string",
                             "description": "相对工作空间根的文件路径，例如 src/dict.c"},
                    "start": {"type": "integer",
                              "description": "起始行号（从 1 开始），默认 1"},
                    "end": {"type": "integer",
                            "description": "结束行号（含），默认 start+119"},
                },
                "required": ["path"],
            },
        },
    },
]

TOOL_NAMES = {t["function"]["name"] for t in TOOLS}

# 结果回灌给模型时的上限：超过就截断并留提示，避免单次工具输出占满窗口
MAX_RESULT_CHARS = 8000


def run_tool(root: Path, name: str, args: dict) -> dict:
    """执行一次工具调用。返回 {ok, text, truncated}；参数错误抛 ToolError。"""
    args = args or {}
    if name == "grep":
        return grep(
            root,
            str(args.get("pattern") or ""),
            glob=str(args.get("glob") or ""),
            mode=str(args.get("mode") or "files"),
        )
    if name == "read":
        return read_lines(
            root,
            str(args.get("path") or ""),
            start=args.get("start") or 1,
            end=args.get("end") or 0,
        )
    raise ToolError(f"未知工具：{name}（可用：{', '.join(sorted(TOOL_NAMES))}）")


def clip(text: str, limit: int = MAX_RESULT_CHARS) -> tuple[str, bool]:
    """把工具结果裁到上限，返回 (文本, 是否被截断)。"""
    if len(text) <= limit:
        return text, False
    return text[:limit] + "\n…（输出过长已截断，请缩小范围或分段读取）", True
