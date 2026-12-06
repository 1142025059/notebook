"""聊天流式回复的「停止」开关。

客户端每次发送都带一个 turn_id；点停止时按 id 找到本轮，置上取消标记。
生成器在下一个增量处看到标记就收尾：把「已经生成出来的部分」当作本轮结果
落库，再下发 stopped。停下来的那一轮不从对话里消失——用户已经看到的提问
和半截回答，刷新之后还在。

为什么不只依赖「客户端断开」：Starlette 把同步生成器放在线程池里迭代，
断连取消的是外层任务，同步生成器可能悬在 yield 上再也不会恢复，它的
GeneratorExit 收尾逻辑就不会执行。所以停止接口只置标记、不碰数据库；
落库由生成器自己在收尾时做。两边共用一把锁，保证「正常完成」与「停止
收尾」只有一边会写，不会出现重复回答。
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

    cancel() 只置标记；生成器看到标记后调用 store_now() 落库已生成的部分。
    finish() 与 store_now() 用同一把锁串行，先到先得：正常完成后再点停止
    不会再写一次，停止落库后再走完成路径也不会重复写。
    """

    def __init__(self, turn_id: str):
        self.turn_id = turn_id
        self.created = time.monotonic()
        self._cancelled = False
        self._finished = False
        self._lock = threading.Lock()

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    def cancel(self) -> bool:
        """置取消标记；返回是否真的取消了（已结束 / 重复停止返回 False）。"""
        with self._lock:
            if self._cancelled or self._finished:
                return False
            self._cancelled = True
        return True

    def finish(self, store):
        """未停止时执行 store() 并返回其结果；已停止返回 None，交给收尾路径。"""
        with self._lock:
            if self._cancelled or self._finished:
                return None
            result = store()
            self._finished = True
            return result

    def store_now(self, store):
        """停止 / 断连收尾：把已经生成的部分落库，同一轮只执行一次。"""
        with self._lock:
            if self._finished:
                return None
            result = store()
            self._finished = True
            return result


def register(turn_id: str) -> ChatTurn:
    """登记一轮回复，供停止接口按 turn_id 找到它。"""
    now = time.monotonic()
    with _registry_lock:
        stale = [key for key, turn in _turns.items()
                 if now - turn.created > _TTL]
        for key in stale:
            del _turns[key]
        turn = ChatTurn(turn_id)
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
