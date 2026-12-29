import unittest
from unittest.mock import patch

from support import MARK, running, spoken

from agent.affect.engine import advance
from agent.events import life, scene
from agent.runtime import loop
from agent.runtime.replay import START, replay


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
        with running() as run:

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


class Prepared(unittest.IsolatedAsyncioTestCase):
    async def test_times(self):
        for reply, due in (
            ("我在看小說。", [45, 120, 300]),
            ("你在幹嘛？", [60, 150, 330]),
        ):

            def say(messages, reply=reply):
                return None if messages[-1]["content"].startswith(MARK) else reply

            with self.subTest(reply), running(say) as run:
                await run.session.handle("嗨")
                start = run.now
                for at in due:
                    await run.until(start + at - 0.1)
                    shown = len(run.auto)
                    self.assertEqual(len(run.lines), shown + 1)
                    self.assertEqual(len(spoken(run)), shown)
                    await run.until(start + at)
                    self.assertEqual(len(run.auto), shown + 1)
                await run.until(start + 900)
                self.assertEqual(
                    [at - start for at, _ in run.lines], [d - 10 for d in due]
                )
                self.assertEqual([at - start for at, _, _ in run.auto], due)
                self.assertEqual(run.session.hook.calls, 1)

    async def test_slow_line_sent_when_done(self):
        def say(messages):
            if messages[-1]["content"].startswith(MARK):
                run.now += 25

        with running(say) as run:
            await run.session.handle("嗨")
            await run.until(START + 60)
            self.assertEqual([at for at, _, _ in run.auto], [START + 60])
            self.assertEqual(len(run.lines), 1)

    async def test_failed_line_not_retried(self):
        def say(messages):
            if messages[-1]["content"].startswith(MARK):
                raise RuntimeError

        with running(say) as run, self.assertLogs("agent.runtime.loop", "WARNING"):
            await run.session.handle("嗨")
            await run.until(START + 100)
            self.assertEqual(len(run.lines), 1)
            self.assertEqual(spoken(run), [])
            self.assertEqual(run.session.decisions[-1], (START + 45, "生成失敗"))

    async def test_feelings_at_due_time(self):
        with running() as run, patch.object(loop, "advance", wraps=advance) as feel:
            await run.session.handle("嗨")
            await run.until(START + 400)
            self.assertEqual(
                [c.args[1] for c in feel.call_args_list],
                [START + 45, START + 120, START + 300],
            )


if __name__ == "__main__":
    unittest.main()
