import threading
import unittest

from app.ai import chat_turn


class ChatTurnTest(unittest.TestCase):
    def test_cancel_rolls_back_and_blocks_store(self):
        calls = []
        turn = chat_turn.register("t-cancel", lambda: calls.append("rollback"))

        self.assertTrue(chat_turn.cancel("t-cancel"))
        self.assertEqual(calls, ["rollback"])
        # 重复停止只回滚一次
        self.assertFalse(chat_turn.cancel("t-cancel"))
        self.assertEqual(calls, ["rollback"])

        stored = []
        self.assertIsNone(turn.finish(lambda: stored.append("assistant")))
        self.assertEqual(stored, [])
        chat_turn.unregister(turn)

    def test_late_cancel_after_finish_is_ignored(self):
        calls = []
        turn = chat_turn.register("t-finish", lambda: calls.append("rollback"))

        self.assertEqual(turn.finish(lambda: "saved"), "saved")
        self.assertFalse(chat_turn.cancel("t-finish"))
        self.assertEqual(calls, [])
        chat_turn.unregister(turn)

    def test_unknown_turn_cannot_be_cancelled(self):
        self.assertFalse(chat_turn.cancel("no-such-turn"))

    def test_finish_and_cancel_race_never_does_both(self):
        """停止与落库同时发生：要么回滚、要么保存，不能两边都执行。"""
        for i in range(50):
            rollbacks, stores = [], []
            turn = chat_turn.register(
                f"race-{i}", lambda: rollbacks.append(1))
            barrier = threading.Barrier(2)

            def do_finish():
                barrier.wait()
                turn.finish(lambda: stores.append(1))

            def do_cancel():
                barrier.wait()
                chat_turn.cancel(turn.turn_id)

            threads = [threading.Thread(target=do_finish),
                       threading.Thread(target=do_cancel)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

            self.assertEqual(len(rollbacks) + len(stores), 1)
            chat_turn.unregister(turn)


if __name__ == "__main__":
    unittest.main()