"""聊天流式回复的「停止」开关。

客户端每次发送都带一个 turn_id；点停止时按 id 找到本轮，立刻回滚已落库
的用户消息，并让还在跑的 SSE 生成器在下一个增量处退出、不再写入模型回复。

为什么不只依赖「客户端断开」：Starlette 把同步生成器放在线程池里迭代，
断连取消的是外层任务，同步生成器可能悬在 yield 上再也不会恢复，它的
GeneratorExit 回滚逻辑就不会执行。停止接口主动删消息，生成器落库前在
同一把锁里复查取消标记，保证不会出现「用户消息已删、回复却写进去」。
"""

import logging
import threading
import time

log = logging.getLogger(__name__)

_TTL = 30 * 60                      # 超过半小时的登记视为遗留（页面早已离开）
_turns: dict[str, "ChatTurn"] = {}
_registry_lock = threading.Lock()


class ChatTurn:
    """一轮流式回复的取消状态。

    cancel() 与 finish() 用同一把锁串行：先置取消标记再回滚用户消息；
    生成器落库前在锁内复查，已取消就不写回复。正常完成后取消不再生效，
    避免 done 已发出、用户又点停止时删掉用户消息留下孤儿回复。
    """

    def __init__(self, turn_id: str, rollback):
        self.turn_id = turn_id
        self.created = time.monotonic()
        self._rollback = rollback
        self._cancelled = False
        self._finished = False
        self._lock = threading.Lock()

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    def cancel(self) -> bool:
        with self._lock:
            if self._cancelled or self._finished:
                return False
            self._cancelled = True
            try:
                self._rollback()
            except Exception:           # 回滚失败也不该拖垮停止请求
                log.exception("回滚聊天用户消息失败（turn=%s）", self.turn_id)
        return True

    def finish(self, store):
        """未停止时执行 store() 并返回其结果；已停止返回 None，不写回复。"""
        with self._lock:
            if self._cancelled:
                return None
            result = store()
            self._finished = True
            return result


def register(turn_id: str, rollback) -> ChatTurn:
    """登记一轮回复；rollback 是删除本轮用户消息的回调。"""
    now = time.monotonic()
    with _registry_lock:
        stale = [key for key, turn in _turns.items()
                 if now - turn.created > _TTL]
        for key in stale:
            del _turns[key]
        turn = ChatTurn(turn_id, rollback)
        _turns[turn_id] = turn
    return turn


def cancel(turn_id: str) -> bool:
    """停止指定轮次；返回是否真的取消了（已结束 / 不存在返回 False）。"""
    if not turn_id:
        return False
    with _registry_lock:
        turn = _turns.get(turn_id)
    return bool(turn and turn.cancel())


def unregister(turn: ChatTurn | None) -> None:
    if turn is None:
        return
    with _registry_lock:
        if _turns.get(turn.turn_id) is turn:
            del _turns[turn.turn_id]