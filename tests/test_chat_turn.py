import threading
import unittest

from app.ai import chat_turn


class ChatTurnTest(unittest.TestCase):
    def test_cancel_blocks_normal_store_and_allows_partial(self):
        turn = chat_turn.register("t-cancel")

        self.assertTrue(chat_turn.cancel("t-cancel"))
        # 重复停止不再生效
        self.assertFalse(chat_turn.cancel("t-cancel"))

        # 正常完成路径被拦住：停止之后不再写一遍完整回答
        stored = []
        self.assertIsNone(turn.finish(lambda: stored.append("assistant")))
        self.assertEqual(stored, [])

        # 收尾路径写一次已生成的部分，且只写一次
        partial = []
        turn.store_now(lambda: partial.append("partial"))
        turn.store_now(lambda: partial.append("partial"))
        self.assertEqual(partial, ["partial"])
        chat_turn.unregister(turn)

    def test_late_cancel_after_finish_is_ignored(self):
        turn = chat_turn.register("t-finish")

        self.assertEqual(turn.finish(lambda: "saved"), "saved")
        self.assertFalse(chat_turn.cancel("t-finish"))
        self.assertIsNone(turn.store_now(lambda: "again"))
        chat_turn.unregister(turn)

    def test_unknown_turn_cannot_be_cancelled(self):
        self.assertFalse(chat_turn.cancel("no-such-turn"))

    def test_finish_and_partial_store_race_never_does_both(self):
        """停止收尾与正常落库同时发生：只能有一边写进库里。"""
        for i in range(50):
            finishes, partials = [], []
            turn = chat_turn.register(f"race-{i}")
            barrier = threading.Barrier(2)

            def do_finish():
                barrier.wait()
                turn.finish(lambda: finishes.append(1))

            def do_partial():
                barrier.wait()
                chat_turn.cancel(turn.turn_id)
                turn.store_now(lambda: partials.append(1))

            threads = [threading.Thread(target=do_finish),
                       threading.Thread(target=do_partial)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

            self.assertEqual(len(finishes) + len(partials), 1)
            chat_turn.unregister(turn)


if __name__ == "__main__":
    unittest.main()
