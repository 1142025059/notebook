"""知识问答 Agent：先判断要不要查知识库，再决定怎么查。

和「知识问答」的关系：那是单次调用（材料全量塞进上下文，靠预算截断兜底），
这条链路是循环——模型自己决定有没有必要查、查什么、查到哪一步够用：

    system(提示词 + 知识库清单) + 历史 + 本轮问题
      ↓ 模型先判断：这题需要查资料吗？
      不需要 ──────────────────────────────► 直接回答
      需要 ↓
    list_files（看结构）/ grep（找符号与调用点）/ read（精读片段）
      ↓ 结果截断后回灌，不够就再查一轮（最多 MAX_STEPS 轮）
    带出处（来源 + 路径:行号）的回答

几个刻意的取舍：
- 最多 MAX_STEPS 轮：模型偶尔在两个文件间反复横跳，没有硬上限会一直烧钱；
  到顶后去掉工具、追加一条收尾要求，逼它用现有证据作答。
- 工具结果必截断：一次 `grep rehash` 能出几百行，原样回灌直接吃满窗口。
- 同参数重复调用不再执行，直接还回上次结果，省一次扫盘。
- 历史只回放问答正文，不回放工具轨迹：轨迹落库供人查看，重放会让上下文越滚越大。
"""

import json

from . import llm
from .context import fit_history, usable_budget
from .kb_tools import (TOOL_NAMES, TOOLS, ToolError, clip, run_tool, source_brief)

MAX_STEPS = 6                 # 工具循环轮数上限
MAX_HISTORY_SHARE = 0.45      # 历史最多占上下文预算的比例，其余留给工具结果
STORE_RESULT_CHARS = 600      # 落库的轨迹摘要长度（模型看到的可以更长）


class AgentError(Exception):
    """Agent 无法完成本轮（未配置、模型不支持工具、没给回答）。"""


def build_system_prompt(sources: list) -> str:
    """系统提示词 = 能力提示词（AI 配置页可改）+ 本次可检索的知识库清单。"""
    prompt = llm.load_active_prompt("knowledge_agent")
    lines = [prompt, "", "## 当前知识库", ""]
    if sources:
        lines.extend("- " + source_brief(src) for src in sources)
        if any(src["source_type"] == "folder" for src in sources):
            lines.extend([
                "", "## 源码检索方法", "",
                "用户指定仓库、源码目录，或追问该仓库的实现分支时，先读取该来源的代码再回答。"
                "用 source 限定来源，名称重复时用 id。",
                "已知命令名、函数或宏时，直接用 grep 的 content 模式定位。"
                "布局不熟时先用 list_files，关键词太宽时再用 files 模式。",
                "用 read 读入口和决定答案的分支。跨文件时继续追踪调用或状态变化。"
                "涉及边界行为时查相关测试、配置或注释，并按『来源/相对路径:行号』引用已读证据。",
                "搜索受限时缩小范围再查。证据不足时说明搜过的范围和缺少的部分。",
            ])
    else:
        lines.append("（知识库现在是空的：任何问题都不必检索，直接按通用知识回答并说明依据）")
    lines.append("")
    lines.append("检索时 source 可以填来源名称或 id；留空表示全部来源。")
    return "\n".join(lines)


def prepare_history(rows, budget_tokens: int) -> list[dict]:
    """把库里的历史消息收进预算：只保留问答正文，从最新往回取。"""
    history = [{"role": r["role"], "content": r["content"]} for r in rows]
    if budget_tokens <= 0:
        return history
    room = int(usable_budget(budget_tokens) * MAX_HISTORY_SHARE)
    return fit_history(history, room)


def build_messages(sources: list, history: list[dict], question: str = "") -> list[dict]:
    """拼装下一次请求的 messages：system(提示词 + 知识库清单) + 历史 + 本轮问题。

    与发送路径共用同一份实现，「查看上下文」页展示的就是真正会发出去的内容。
    注意历史里只有问答正文——工具轨迹不重放，所以这里看不到上一轮查了什么。
    """
    messages: list[dict] = [{"role": "system", "content": build_system_prompt(sources)}]
    messages.extend(history)
    if question:
        messages.append({"role": "user", "content": question})
    return messages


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
        if args.get("source"):
            bits.append(f"@{args['source']}")
        if args.get("glob"):
            bits.append(f"in {args['glob']}")
        if args.get("mode") == "content":
            bits.append("(content)")
        return " ".join(b for b in bits if b)
    if name in ("read", "list_files"):
        span = ""
        if args.get("start") or args.get("end"):
            span = f" 行 {args.get('start') or 1}-{args.get('end') or '…'}"
        where = args.get("path") or ""
        if args.get("source"):
            where = f"{args['source']}/{where}" if where else str(args["source"])
        return f"{where}{span}"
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


def run(sources: list, history: list[dict], question: str, cfgs,
        budget_tokens: int = 0):
    """跑一轮 Agent。

    生成器 yield 事件（供 SSE 转发）：
      ("text", 文本增量)                      回答正文，流式
      ("step", {"seq","tool","args"})          开始一次工具调用
      ("tool", {"seq","ok","summary"})         该次调用结束
    生成器结束时 return：
      {"answer","steps","usage","model","truncated"}
    """
    sources = list(sources or [])
    messages: list[dict] = build_messages(sources, history, question)

    steps: list[dict] = []
    answer_parts: list[str] = []
    seen_calls: dict[str, str] = {}
    usage_total = {"prompt_tokens": 0, "completion_tokens": 0}
    used = {}
    seq = 0
    round_index = 0

    for round_index in range(MAX_STEPS + 1):
        final_only = round_index >= MAX_STEPS
        if final_only and round_index > 0:
            messages.append({
                "role": "user",
                "content": "（工具调用次数已到上限。请直接基于上面查到的内容回答，"
                           "标出出处；确实还缺信息就说明缺什么。）",
            })
        turn_tools = [] if final_only else TOOLS

        gen = llm.chat_tools_stream(messages, cfgs, turn_tools,
                                    timeout=180, used_out=used)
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
                text, ok = f"未知工具：{name}（可用：{'、'.join(sorted(TOOL_NAMES))}）", False
            else:
                key = f"{name}:{json.dumps(args, ensure_ascii=False, sort_keys=True)}"
                if key in seen_calls:
                    text, ok = f"（与前面某次调用完全相同，结果见那条：{seen_calls[key]}）", True
                else:
                    try:
                        outcome = run_tool(sources, name, args)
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
