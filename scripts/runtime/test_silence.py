import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import support  # noqa: F401

from agent import history_store
from agent.events import life, scene
from agent.runtime.replay import Replay, START, replay


class Silence(unittest.TestCase):
    def test_examples(self):
        self.assertTrue(replay(["S5", "S6", "L1"], output=lambda s: None))

    def test_delays(self):
        self.assertEqual(life.delays(False), (45, 120, 300))
        self.assertEqual(life.delays(True), (60, 150, 330))
        self.assertEqual(life.delays(False, True), (6, 14, 59))
        self.assertEqual(life.delays(True, True), (9, 20, 65))
        settings = dict(
            asleep=False,
            busy=False,
            quiet=False,
            step=0,
            material="細節",
            organized=True,
        )
        self.assertFalse(life.silence_reason(**settings))
        for key, value in dict(
            asleep=True, busy=True, quiet=True, step=3, material="", organized=False
        ).items():
            self.assertTrue(life.silence_reason(**{**settings, key: value}))

    def test_rotation(self):
        import random

        recent = []
        for i in range(50):
            choice = scene.choose(
                START + i * 1800, recent[-3:], 23, 7, random.Random(i)
            )
            self.assertNotIn(choice, recent[-3:])
            recent.append(choice)


class Failure(unittest.IsolatedAsyncioTestCase):
    async def test_failed_hook_waits_for_next_turn(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(history_store, "HISTORY_PATH", Path(tmp) / "chat.json"),
        ):
            run = Replay("S5", False, lambda s: None)

            def fail(*args):
                raise TimeoutError

            run.session.hook.organize = fail
            await run.session.handle("測試")
            self.assertEqual(run.session.hook.calls, 0)
            with self.assertLogs():
                await run.until(START + 600)
            self.assertFalse(run.auto)
            self.assertEqual(run.session.hook.calls, 1)
            self.assertEqual(run.session.decisions[-1][1], "整理失敗")
            self.assertEqual(run.session.hook.pending, [(START, "測試")])


if __name__ == "__main__":
    unittest.main()
