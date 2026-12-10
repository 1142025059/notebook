"""知识问答 Agent：先判断要不要查知识库，再决定怎么查。

和「知识问答」的关系：那是单次调用（材料全量塞进上下文，靠预算截断兜底），
这条链路是循环——模型自己决定有没有必要查、查什么、查到哪一步够用：

    system(提示词 + 知识库清单) + 历史 + 本轮问题
      ↓ 模型先判断：这题需要查资料吗？
      不需要 ──────────────────────────────► 直接回答
      需要 ↓
    list_files（看结构）/ grep（找符号与调用点）/ read（精读片段）
      ↓ 结果截断后回灌，不够就再查一轮（最多 max_steps 轮，默认 6）
    带出处（来源 + 路径:行号）的回答

几个刻意的取舍：
- 最多 max_steps 轮（默认 6，AI 配置页可改）：模型偶尔在两个文件间反复横跳，没有硬上限会一直烧钱；
  到顶后去掉工具、追加一条收尾要求，逼它用现有证据作答。
- 工具结果必截断：一次 `grep rehash` 能出几百行，原样回灌直接吃满窗口。
- 同参数重复调用不再执行，直接还回上次结果，省一次扫盘。
- 历史只回放问答正文，不回放工具轨迹：轨迹落库供人查看，重放会让上下文越滚越大。
"""

import json
import time

from . import llm
from .context import estimate_tokens, usable_budget
from .kb_tools import (TOOL_NAMES, ToolError, clip, run_tool, select_tools,
                       source_brief)
from .tool_settings import clamp_steps

MAX_STEPS = 6                 # 工具循环轮数默认上限（AI 配置页可按能力改，1-20）
MAX_HISTORY_SHARE = 0.6       # 历史最多占上下文预算的比例，其余留给本轮工具输出
STORE_RESULT_CHARS = 600      # 落库的轨迹摘要长度（模型看到的可以更长）
TOOL_RESULT_COMPACT_CHARS = 300   # 压缩旧工具输出时保留的开头长度
OMIT_NOTE = "（更早的对话已省略，需要的话可以重新检索）"


class AgentError(Exception):
    """Agent 无法完成本轮（未配置、模型不支持工具、没给回答）。"""


def build_system_prompt(sources: list, tool_names: list[str] | None = None) -> str:
    """系统提示词 = 能力提示词（AI 配置页可改）+ 本次可检索的知识库清单。

    tool_names 是这次启用的工具（None = 全部）：禁用某个工具后，提示词里
    与之相关的检索方法要去掉，否则模型会照着叫一个不存在的工具。
    """
    prompt = llm.load_active_prompt("knowledge_agent")
    enabled = set(TOOL_NAMES) if tool_names is None else set(tool_names)
    can_list = "list_files" in enabled
    can_grep = "grep" in enabled
    can_read = "read" in enabled

    lines = [prompt, "", "## 当前知识库", ""]
    if not enabled:
        lines.append("（本次没有启用任何检索工具：不要尝试调工具，直接按通用知识回答并说明依据）")
    elif sources:
        lines.extend("- " + source_brief(src) for src in sources)
        if any(src["source_type"] == "folder" for src in sources):
            method = ["", "## 源码检索方法", ""]
            method.append(
                "用户指定仓库、源码目录，或追问该仓库的实现分支时，先读取该来源的代码再回答。"
                "用 source 限定来源，名称重复时用 id。"
            )
            if can_grep:
                tip = ("已知命令名、函数或宏时，直接用 grep 的 content 模式定位。"
                       "关键词太宽时用 files 模式找候选文件。")
                if can_list:
                    tip = "布局不熟时先用 list_files。" + tip
                method.append(tip)
            elif can_list:
                method.append("用 list_files 逐层看目录，再按路径取内容。")
            if can_read:
                method.append(
                    "用 read 读入口和决定答案的分支。跨文件时继续追踪调用或状态变化。"
                    "涉及边界行为时查相关测试、配置或注释，并按『来源/相对路径:行号』引用已读证据。"
                )
            # 以下几条是工具本身的用法（随工具能力变化），放在代码里而不是提示词文件里：
            # 老用户的提示词早就在数据库里激活了，改 .md 不会同步过去，用户自己改过的更不该覆盖。
            if can_grep and can_read:
                method.append(
                    "命中行本身看不清上下文时，用 grep 的 context=2 或 3 直接带回命中前后几行，"
                    "不要为了看一眼再单独 read 一次。"
                )
            if can_read:
                method.append(
                    "只拿到行号、不确定该读多少行时，用 around 读锚点前后各 8 行的小窗口，"
                    "比猜 start/end 更省。"
                )
                method.append(
                    "read 结果被字符上限截断时，会给出准确的续读位置：「续读 start=N」照它接着读；"
                    "末行只返回了一部分时还会给 column=C，带上它从该字符继续，不要重复读已看过的内容。"
                )
                if can_grep or can_list:
                    method.append(
                        "已经定位到多个位置、且这些读取互不依赖时，在同一次回复里并行发起多个 read，"
                        "一轮读多处，不要一次只读一处再等一轮。"
                    )
            method.append("搜索受限时缩小范围再查。证据不足时说明搜过的范围和缺少的部分。")
            lines.extend(method)
    else:
        lines.append("（知识库现在是空的：任何问题都不必检索，直接按通用知识回答并说明依据）")

    if enabled:
        # 输出节奏跟着界面的时间线走：正文和工具调用是按发生顺序交错画出来的，
        # 模型不说话，界面上就只剩一串工具调用，看不出它在想什么、为什么查。
        # 写在代码里而不是提示词文件里：老用户的提示词早就激活在数据库里了，
        # 改 .md 不会同步过去（见上面「源码检索方法」的注释）。
        lines.extend([
            "",
            "## 输出节奏",
            "",
            "- 每次发起检索之前，先用一句话说明这一轮要查什么、为什么查。一句话就够，"
            "不要写成计划书，也不要预告后面几轮。",
            "- 某一轮的结果改变了你的判断（比如原以为在 A，实际在 B），先用一句话交代，"
            "再决定下一步查什么。",
            "- 查够了就正常作答：结论先行、标出处，不要在最终回答里复述每一步查了什么。",
        ])

    lines.append("")
    lines.append("检索时 source 可以填来源名称或 id；留空表示全部来源。")
    if tool_names is not None and enabled != set(TOOL_NAMES):
        if enabled:
            lines.append("本次只启用了这些工具：" + "、".join(sorted(enabled)) + "，其它工具不可用。")
    return "\n".join(lines)


def _row_to_message(row) -> dict:
    """库里的一行 → 发回模型的消息（assistant 的 tool_calls 从 JSON 还原）。"""
    item = dict(row)
    role = item.get("role") or "user"
    message = {"role": role, "content": item.get("content") or ""}
    raw_calls = item.get("tool_calls") or ""
    if role == "assistant" and raw_calls:
        try:
            message["tool_calls"] = json.loads(raw_calls)
        except ValueError:
            pass
    if role == "tool":
        message["tool_call_id"] = item.get("tool_call_id") or ""
    return message


def prepare_history(rows, budget_tokens: int) -> list[dict]:
    """把库里的 transcript 收进预算后重放。

    与 Codex / Claude Code 一致：上一轮的工具调用和结果也一起带回去，追问不用
    重新检索。历史超预算时按两级压缩，先无损地砍旧工具输出（保留开头，仍能看出
    查过什么），还不够才从最早整轮丢弃——按轮丢弃才能保证 assistant(tool_calls)
    与 tool 消息成对，配对断了严格实现会直接 400。
    """
    messages = [_row_to_message(row) for row in rows]
    if not messages:
        return []
    if budget_tokens <= 0:
        return messages
    room = int(usable_budget(budget_tokens) * MAX_HISTORY_SHARE)
    if room <= 0:
        return messages

    def cost(message: dict) -> int:
        return estimate_tokens(message.get("content") or "") + 12

    total = sum(cost(m) for m in messages)
    if total <= room:
        return messages

    for message in messages:
        if total <= room:
            break
        if message["role"] != "tool":
            continue
        text = message.get("content") or ""
        if len(text) <= TOOL_RESULT_COMPACT_CHARS:
            continue
        total -= cost(message)
        message["content"] = text[:TOOL_RESULT_COMPACT_CHARS] + "\n…（较早的工具输出已压缩）"
        total += cost(message)

    if total <= room:
        return messages

    turns: list[list[dict]] = []
    for message in messages:
        if message["role"] == "user" or not turns:
            turns.append([])
        turns[-1].append(message)
    dropped = 0
    while len(turns) > 1 and total > room:
        gone = turns.pop(0)
        total -= sum(cost(m) for m in gone)
        dropped += 1
    kept = [m for turn in turns for m in turn]
    if dropped and kept and kept[0]["role"] == "user":
        kept[0] = dict(kept[0], content=f"{OMIT_NOTE}\n\n{kept[0].get('content') or ''}")
    return kept


def build_messages(sources: list, history: list[dict], question: str = "",
                   tool_names: list[str] | None = None) -> list[dict]:
    """拼装下一次请求的 messages：system(提示词 + 知识库清单) + 历史 + 本轮问题。

    与发送路径共用同一份实现，「查看上下文」页展示的就是真正会发出去的内容。
    历史里包含上一轮的工具调用与结果（见 prepare_history）。
    """
    messages: list[dict] = [{"role": "system",
                              "content": build_system_prompt(sources, tool_names)}]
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
            if args.get("context"):
                bits.append(f"±{args['context']} 行")
        return " ".join(b for b in bits if b)
    if name in ("read", "list_files"):
        span = ""
        if args.get("start") or args.get("end"):
            span = f" 行 {args.get('start') or 1}-{args.get('end') or '…'}"
        if args.get("around"):
            span = f" 第 {args['around']} 行附近"
        if args.get("column"):
            span += f" 从第 {args['column']} 字符"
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
        budget_tokens: int = 0, tool_names: list[str] | None = None,
        max_steps: int | None = None, thinking: bool = False):
    """跑一轮 Agent。

    tool_names 是本次启用的工具（None = 全部）；只把启用的工具发给模型，
    没勾选的工具既不出现在请求里，也不会出现在系统提示词的检索方法里。
    max_steps 是工具轮数上限（None / 0 = 用默认 MAX_STEPS，硬上限 20）。
    thinking=True 时请求带 enable_thinking，思考段实时外发并随结果返回。

    生成器 yield 事件（供 SSE 转发）：
      ("text", 文本增量)                      回答正文，流式
      ("reasoning", 文本增量)                 思考过程，流式（只有开了思考模式才有）
      ("step", {"seq","tool","args","round"})  开始一次工具调用
      ("tool", {"seq","ok","summary","result","ms","round"})  该次调用结束
    生成器结束时 return：
      {"answer","steps","usage","model","truncated","reasoning","rounds","messages"}
    """
    sources = list(sources or [])
    tools = select_tools(tool_names)
    steps_limit = clamp_steps(max_steps, MAX_STEPS)
    messages: list[dict] = build_messages(sources, history, question, tool_names)

    steps: list[dict] = []
    answer_parts: list[str] = []
    reasoning_parts: list[str] = []
    persisted: list[dict] = []      # 本轮的 transcript：assistant / tool 消息
    seen_calls: dict[str, str] = {}
    usage_total = {"prompt_tokens": 0, "completion_tokens": 0}
    used = {}
    seq = 0
    round_index = 0

    for round_index in range(steps_limit + 1):
        final_only = round_index >= steps_limit
        if final_only and round_index > 0:
            messages.append({
                "role": "user",
                "content": "（工具调用次数已到上限。请直接基于上面查到的内容回答，"
                           "标出出处；确实还缺信息就说明缺什么。）",
            })
        turn_tools = [] if final_only else tools

        # 本轮的思考单独收一份：落库时挂回这一轮的 assistant，页面才能按
        # 「思考 → 正文 → 工具」的真实顺序画出来（不是全轮拼成一坨挂最上面）
        round_reasoning: list[str] = []
        gen = llm.chat_tools_stream(messages, cfgs, turn_tools,
                                    timeout=180, used_out=used, thinking=thinking,
                                    capability="knowledge_agent")
        while True:
            try:
                delta = next(gen)
            except StopIteration as stop:
                result = stop.value
                break
            if isinstance(delta, llm.ReasoningDelta):
                # 思考段：单独外发，不混进回答正文
                reasoning_parts.append(delta)
                round_reasoning.append(delta)
                yield ("reasoning", str(delta))
                continue
            answer_parts.append(delta)
            yield ("text", delta)

        usage = result.get("usage") or {}
        for key in ("prompt_tokens", "completion_tokens"):
            value = usage.get(key)
            if isinstance(value, int):
                usage_total[key] += value

        calls = result.get("tool_calls") or []
        # 每轮的 assistant 消息都进 transcript（哪怕它只带 tool_calls、没有正文），
        # 这样落库的就是真实发生过的一串消息，下一轮重放时结构完全对得上
        if calls:
            # 有些服务端不回 id，自己补一个并全程复用，保证 assistant.tool_calls
            # 与 tool.tool_call_id 一定对得上（对不上会被严格实现直接 400）
            call_ids = [c.get("id") or f"call_{round_index}_{i}"
                        for i, c in enumerate(calls)]
            assistant_message = {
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
            }
        else:
            call_ids = []
            assistant_message = {"role": "assistant",
                                 "content": result.get("content") or ""}
        messages.append(assistant_message)
        # 落库用的那条多带一份本轮思考（发给模型的 messages 里不能带这个字段）
        persisted.append(dict(
            assistant_message,
            reasoning=(result.get("reasoning") or "".join(round_reasoning)).strip(),
        ))
        # 本轮 assistant 在 transcript 里的下标：工具轨迹要挂回这一条，
        # 页面才能按「正文 → 工具 → 正文」的真实顺序画出来
        assistant_round = len(persisted) - 1
        round_no = round_index + 1        # 给界面看的轮次（从 1 数）

        if not calls or final_only:
            break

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

            yield ("step", {"seq": seq, "tool": name or "?",
                            "args": _brief_args(name, args), "round": round_no})
            started = time.perf_counter()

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
            elapsed = int((time.perf_counter() - started) * 1000)
            summary = payload.splitlines()[0][:160] if payload else ""
            steps.append({
                "seq": seq,
                "tool": name or "?",
                "args": raw_args[:2000],
                "ok": ok,
                "result": payload[:STORE_RESULT_CHARS],
                "truncated": was_cut,
                "round": assistant_round,
                "ms": elapsed,
            })
            # result 一并外发：界面上每条工具调用都能展开看它到底读到了什么，
            # 而不只是第一行摘要
            yield ("tool", {"seq": seq, "ok": ok, "summary": summary,
                            "result": payload[:STORE_RESULT_CHARS],
                            "ms": elapsed, "round": round_no})

            tool_message = {
                "role": "tool",
                "tool_call_id": call_ids[index],
                "content": payload,
            }
            messages.append(tool_message)
            persisted.append(tool_message)

    answer = "".join(answer_parts).strip()
    if not answer:
        raise AgentError("模型没有给出回答（可能是模型不支持工具调用，或本轮全部失败）")
    if (len(persisted) > 1 and persisted[-1]["role"] == "assistant"
            and not (persisted[-1].get("content") or "").strip()
            and not persisted[-1].get("tool_calls")):
        # 最后一轮一个字都没吐（正文都在前面几轮）：不落一条空 assistant，
        # 严格实现会把它当成非法消息；用户看到的内容前面几条已经覆盖
        persisted.pop()
    return {
        "answer": answer,
        "steps": steps,
        "usage": usage_total,
        "model": used.get("model", ""),
        "truncated": round_index >= steps_limit,
        "messages": persisted,
        "reasoning": "".join(reasoning_parts),
        "rounds": round_index + 1,
    }
