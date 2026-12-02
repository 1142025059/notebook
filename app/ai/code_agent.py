"""源码问答 Agent：让模型自己 grep / read，循环到能回答为止。

与「知识问答」的根本差别在取数方式。知识问答是把材料全量塞进一条消息，
上下文长度决定它能看多少；这里上下文里只有模型本次主动读到的几段代码，
仓库多大都一样——靠的是「工具 + 循环」：

    system(提示词 + 工作空间) + 历史 + 本轮问题
      ↓ 模型决定调哪个工具
    grep / read ──► 结果截断后回灌 ──┐
      ↑                              │
      └────────── 没答完就再来一轮 ───┘
      ↓ 不再调工具
    带「文件:行号」的回答

几个刻意的取舍：
- 最多 MAX_STEPS 轮：模型偶尔会在两个文件之间反复横跳，没有硬上限会一直烧钱；
  到顶后强制一次不带工具的收尾请求，让它务必给出回答。
- 工具结果必截断：一次 `grep rehash` 能出几百行，原样回灌直接吃满窗口。
- 同参数的重复调用不再执行，直接把上次结果还回去，省一次扫盘。
- 历史只回放问答正文，不回放工具轨迹：轨迹存库供人查看，但重放会让每轮
  上下文越滚越大。
"""

import json
import os

from . import llm
from .code_tools import TOOL_NAMES, TOOLS, ToolError, clip, run_tool, workspace_root
from .context import fit_history, usable_budget

MAX_STEPS = 6                 # 工具循环轮数上限
MAX_HISTORY_SHARE = 0.45      # 历史最多占上下文预算的比例，其余留给工具结果
MAX_TREE_ENTRIES = 24         # 系统提示里列出的顶层条目数
STORE_RESULT_CHARS = 600      # 落库的轨迹摘要长度（模型看到的可以更长）


class AgentError(Exception):
    """Agent 无法完成本轮（未配置、模型不支持工具、没给回答）。"""


def _tree_hint(root) -> str:
    """顶层目录/文件概览：让模型一开始就知道仓库长什么样，省掉一次盲搜。"""
    try:
        entries = sorted(os.scandir(root), key=lambda e: (not e.is_dir(), e.name))
    except OSError:
        return ""
    items = []
    for entry in entries[:MAX_TREE_ENTRIES]:
        if entry.name.startswith(".") and entry.name not in (".github",):
            continue
        items.append(entry.name + ("/" if entry.is_dir() else ""))
    if not items:
        return ""
    more = "（仅列前 %d 项）" % MAX_TREE_ENTRIES if len(entries) > MAX_TREE_ENTRIES else ""
    return "顶层内容：" + "、".join(items) + more


def build_system_prompt(root) -> str:
    """系统提示词 = 能力提示词（AI 配置页可改）+ 本次会话的工作空间信息。"""
    prompt = llm.load_active_prompt("code_agent")
    parts = [prompt, "## 本会话的工作空间\n", f"根目录：{root}"]
    tree = _tree_hint(root)
    if tree:
        parts.append(tree)
    parts.append("所有路径都相对根目录；仓库可能多套了一层目录，read 之前先用 grep 确认真实路径。")
    return "\n".join(parts)


def prepare_history(rows, budget_tokens: int) -> list[dict]:
    """把库里的历史消息收进预算：只保留问答正文，从最新往回取。"""
    history = [{"role": r["role"], "content": r["content"]} for r in rows]
    if budget_tokens <= 0:
        return history
    room = int(usable_budget(budget_tokens) * MAX_HISTORY_SHARE)
    return fit_history(history, room)


def _parse_args(raw: str) -> dict:
    raw = (raw or "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        raise ToolError(f"工具参数不是合法 JSON：{raw[:200]}")
    if not isinstance(data, dict):
        raise ToolError("工具参数必须是 JSON 对象")
    return data


def _brief_args(name: str, args: dict) -> str:
    """给界面看的一行参数摘要。"""
    if name == "grep":
        bits = [str(args.get("pattern") or "")]
        if args.get("glob"):
            bits.append(f"in {args['glob']}")
        if args.get("mode") == "content":
            bits.append("(content)")
        return " ".join(b for b in bits if b)
    if name == "read":
        span = ""
        if args.get("start") or args.get("end"):
            span = f" 行 {args.get('start') or 1}-{args.get('end') or '…'}"
        return f"{args.get('path') or ''}{span}"
    return json.dumps(args, ensure_ascii=False)[:120]


def brief_args_json(tool: str, raw: str) -> str:
    """把落库的工具参数（JSON 串）转成页面上一行可读摘要。"""
    try:
        args = json.loads(raw or "{}")
    except ValueError:
        return (raw or "")[:120]
    if not isinstance(args, dict):
        return (raw or "")[:120]
    return _brief_args(tool, args)


def run(root_path, history: list[dict], question: str, cfgs,
        budget_tokens: int = 0):
    """跑一轮 Agent。

    生成器 yield 事件（供 SSE 转发）：
      ("text", 文本增量)                      回答正文，流式
      ("step", {"seq","tool","args"})          开始一次工具调用
      ("tool", {"seq","ok","summary"})         该次调用结束
    生成器结束时 return：
      {"answer","steps","usage","model","truncated"}
    """
    try:
        root = workspace_root(root_path)
    except ToolError as exc:
        raise AgentError(str(exc))

    system = build_system_prompt(root)
    messages: list[dict] = [{"role": "system", "content": system}]
    messages.extend(history)
    messages.append({"role": "user", "content": question})

    steps: list[dict] = []
    answer_parts: list[str] = []
    seen_calls: dict[str, str] = {}
    usage_total = {"prompt_tokens": 0, "completion_tokens": 0}
    used = {}
    seq = 0

    for round_index in range(MAX_STEPS + 1):
        final_only = round_index >= MAX_STEPS
        if final_only and round_index > 0:
            # 轮数到顶：去掉工具，逼它用现有证据收尾
            messages.append({
                "role": "user",
                "content": "（工具调用次数已到上限。请直接基于上面读到的内容回答，"
                           "明确标出出处；确实还缺信息就说明缺什么。）",
            })
        turn_tools = [] if final_only else TOOLS

        gen = llm.chat_tools_stream(
            messages, cfgs, turn_tools,
            timeout=180, usage_out=None, used_out=used,
        )
        while True:
            try:
                delta = next(gen)
            except StopIteration as stop:
                result = stop.value
                break
            answer_parts.append(delta)
            yield ("text", delta)

        usage = result.get("usage") or {}
        for key in ("prompt_tokens", "completion_tokens"):
            value = usage.get(key)
            if isinstance(value, int):
                usage_total[key] += value

        calls = result.get("tool_calls") or []
        if not calls or final_only:
            break

        # 有些服务端不回 id，自己补一个并全程复用，保证 assistant.tool_calls
        # 与 tool.tool_call_id 一定对得上（对不上会被严格实现直接 400）
        call_ids = [c.get("id") or f"call_{round_index}_{i}"
                    for i, c in enumerate(calls)]
        messages.append({
            "role": "assistant",
            "content": result.get("content") or "",
            "tool_calls": [
                {
                    "id": call_ids[i],
                    "type": "function",
                    "function": {"name": c.get("name") or "",
                                 "arguments": c.get("arguments") or "{}"},
                }
                for i, c in enumerate(calls)
            ],
        })

        for index, call in enumerate(calls):
            seq += 1
            name = (call.get("name") or "").strip()
            raw_args = call.get("arguments") or "{}"
            error_text = ""
            try:
                args = _parse_args(raw_args)
            except ToolError as exc:
                args = {}
                error_text = str(exc)

            yield ("step", {"seq": seq, "tool": name or "?", "args": _brief_args(name, args)})

            if error_text:
                text, ok = error_text, False
            elif name not in TOOL_NAMES:
                text, ok = f"未知工具：{name}（可用：grep、read）", False
            else:
                key = f"{name}:{json.dumps(args, ensure_ascii=False, sort_keys=True)}"
                if key in seen_calls:
                    text, ok = f"（与前面某次调用完全相同，结果见那条：{seen_calls[key]}）", True
                else:
                    try:
                        outcome = run_tool(root, name, args)
                    except ToolError as exc:
                        text, ok = f"工具执行失败：{exc}", False
                    except Exception as exc:      # 未预期异常也收敛成工具错误，别炸整轮
                        text, ok = f"工具执行异常：{type(exc).__name__}: {exc}", False
                    else:
                        text, ok = outcome["text"], True
                    seen_calls[key] = clip(text, 120)[0].replace("\n", " ")

            payload, was_cut = clip(text)
            steps.append({
                "seq": seq,
                "tool": name or "?",
                "args": raw_args[:2000],
                "ok": ok,
                "result": payload[:STORE_RESULT_CHARS],
                "truncated": was_cut,
            })
            yield ("tool", {"seq": seq, "ok": ok,
                            "summary": payload.splitlines()[0][:160] if payload else ""})

            messages.append({
                "role": "tool",
                "tool_call_id": call_ids[index],
                "content": payload,
            })

    answer = "".join(answer_parts).strip()
    if not answer:
        raise AgentError("模型没有给出回答（可能是模型不支持工具调用，或本轮全部失败）")
    return {
        "answer": answer,
        "steps": steps,
        "usage": usage_total,
        "model": used.get("model", ""),
        "truncated": round_index >= MAX_STEPS,
    }
