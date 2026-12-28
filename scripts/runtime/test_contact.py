import random
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import support  # noqa: F401

from agent import history_store
from agent.events import life
from agent.runtime import store
from agent.runtime.replay import Replay, START, replay


class Contact(unittest.TestCase):
    def test_days(self):
        self.assertTrue(replay(["L2"], output=lambda s: None))

    def test_schedule(self):
        rng = random.Random(12)
        for sleep, wake in ((23, 7), (9, 17)):
            for hour in range(24):
                now = datetime(2026, 12, 23, hour).timestamp()
                self.assertEqual(
                    life.sleeping(now, sleep, wake),
                    hour in [(sleep + i) % 24 for i in range(8)],
                )
                for _ in range(30):
                    state = life.schedule(
                        life.Life(), now, sleep, wake, rng, interaction=True
                    )
                    target = datetime.fromtimestamp(state.contact)
                    self.assertFalse(life.sleeping(state.contact, sleep, wake))
                    self.assertGreaterEqual(state.contact - now, 10800)
                    if state.contact - now > 43200:
                        self.assertEqual(
                            (target.hour, target.minute, target.second), (wake, 0, 0)
                        )
                    self.assertLessEqual(state.contact - now, 72000)

    def test_restart(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(history_store, "HISTORY_PATH", Path(tmp) / "chat.json"),
        ):
            state = life.schedule(
                life.Life(), START, 23, 7, random.Random(1), interaction=True
            )
            store.save_life(state)
            self.assertEqual(store.load_life(), state)


class Offline(unittest.IsolatedAsyncioTestCase):
    async def test_overdue_once_then_reset(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(history_store, "HISTORY_PATH", Path(tmp) / "chat.json"),
        ):
            run = Replay("L2", False, lambda s: None)
            await run.session.handle("嗨")
            run.now += 86400 * 5
            run.restart()
            await run.until(run.now)
            self.assertEqual(len(run.auto), 1)
            self.assertEqual(run.session.life.unanswered, 1)
            await run.session.handle("回來了")
            self.assertEqual(run.session.life.unanswered, 0)


if __name__ == "__main__":
    unittest.main()
