"""上下文预算：按 token 估算截断简历 / 历史消息，供聊天能力使用。

模型窗口大小以 AI 配置里选定的「上下文预算」为准（默认 200k tokens）。
接口拿不到精确 tokenizer，这里用保守的字符估算：中文约 0.68 token/字、
英文/代码约 0.32 token/字符，再额外留 8% 余量给 chat 模板和估算误差，
宁可少发一点也不要超出模型窗口。
"""

DEFAULT_CONTEXT_BUDGET = 200_000  # 未设置时默认预算（tokens）

# 预留给 chat 模板 / 消息包装 / 估算误差
_RESERVE_TOKENS = 256
_SAFETY = 0.92


def estimate_tokens(text: str) -> int:
    """按字符类型估算 token 数（中文按字，其余按字符）。"""
    if not text:
        return 0
    cjk = 0
    for ch in text:
        if "\u4e00" <= ch <= "\u9fff":
            cjk += 1
    other = len(text) - cjk
    return int(cjk * 0.68 + other * 0.32) + 1


def usable_budget(budget_tokens: int) -> int:
    """把配置的预算换算成可安全发送的 token 数（扣掉模板余量）。"""
    if budget_tokens <= 0:
        return 0
    return max(0, int(budget_tokens * _SAFETY) - _RESERVE_TOKENS)


def truncate_to_tokens(text: str, max_tokens: int) -> str:
    """把文本截到估算 token 上限以内，截断处加提示。"""
    if not text or max_tokens <= 0:
        return ""
    if estimate_tokens(text) <= max_tokens:
        return text
    suffix = "\n\n…（内容过长，已按上下文预算截断）"
    room = max(0, max_tokens - estimate_tokens(suffix))
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if estimate_tokens(text[:mid]) <= room:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo].rstrip() + suffix


def fit_history(history: list[dict], max_tokens: int) -> list[dict]:
    """从最新消息往前收，放不下的整条丢弃；保证截断后仍以 user 消息开头。"""
    if max_tokens <= 0:
        return []
    kept: list[dict] = []
    remaining = max_tokens
    for msg in reversed(history):
        cost = estimate_tokens(msg.get("content", "")) + 4  # 4 为单条消息的结构开销
        if cost > remaining:
            break
        remaining -= cost
        kept.append(msg)
    kept.reverse()
    # 上下文协议要求 user 开头：如果最早保留的是 assistant，丢弃它
    while kept and kept[0].get("role") != "user":
        kept.pop(0)
    return kept