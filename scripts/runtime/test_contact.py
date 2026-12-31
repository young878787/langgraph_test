import random
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from support import MARK, beats_due, running, spoken

from agent import history_store
from agent.affect.cards import CLOSING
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
    async def test_return_after_closure(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(history_store, "HISTORY_PATH", Path(tmp) / "chat.json"),
        ):
            run = Replay("L2", False, lambda s: None)
            requests = []
            stream = run.provider.stream

            def capture(messages, *args):
                requests.append(messages)
                yield from stream(messages, *args)

            run.provider.stream = capture
            self.assertTrue(await run.run())
            self.assertEqual(run.session.tracks[0]["status"], "closed")
            self.assertEqual(run.answers[-1][1]["memory"], "")
            last = requests[-1][-1]["content"]
            self.assertIn("拔完了", str(requests[-1][1:-1]))
            self.assertNotIn("想多問一點", last)
            self.assertTrue(last.startswith("（先前對話已結束，以下為新對話。）\n早\n"))
            self.assertIn("問候語＋我自己的現況", last.split("</turn_guidance>")[0])
            self.assertTrue(last.endswith(CLOSING))
            self.assertNotIn("想多問一點", run.answers[-1][1]["thought"])

            # 回來後繼續沉默，情境線不能從前一段對話撿回結案原文。
            requests.clear()
            times = await beats_due(run)
            await run.until(run.now + 3600)
            self.assertEqual(len(requests), len(times))
            self.assertTrue(times)
            self.assertNotIn("拔完了", str(requests))
            self.assertNotIn("牙醫", str(requests))
            run.now += 4 * 3600
            await run.session.handle("我昨天跟你說拔完後怎麼了？")
            self.assertIn("拔完了，臉腫得像包子", str(requests[-1][1:-1]))
            self.assertNotIn("這次自然問一次進展", requests[-1][-1]["content"])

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

    def at(self, day, *clock):
        return datetime(2026, 12, day, *clock).timestamp()

    async def test_contact_near_bedtime(self):
        """到期前後跨過 23:00 的聯絡：備好也不送，另選時間；23:00 後到期的等醒來。"""

        def say(messages):
            if messages[-1]["content"].startswith(MARK) and slow:
                run.now += 15

        wake = self.at(24, 7)
        for clock, slow, made, sent in (
            ((22, 59, 58), False, self.at(23, 22, 59, 48), [self.at(23, 22, 59, 58)]),
            ((22, 59, 58), True, self.at(23, 22, 59, 48), []),
            ((23, 0, 2), False, wake, [wake]),
        ):
            with self.subTest(clock=clock, slow=slow), running(say) as run:
                contact = self.at(23, *clock)
                run.session.life = replace(run.session.life, contact=contact)
                await run.until(max(made, wake - 1))
                self.assertEqual([t for t, _ in run.lines], [made])
                self.assertEqual([m["at"] for m in spoken(run)], sent)
                self.assertEqual(run.session.life.unanswered, len(sent))
                self.assertFalse(life.sleeping(run.session.life.contact, 23, 7))

    async def test_contact_at_wake(self):
        with running() as run:
            wake = self.at(24, 7)
            run.session.life = replace(run.session.life, contact=wake)
            await run.until(wake - 0.1)
            self.assertEqual(run.lines, [])
            await run.until(wake)
            self.assertEqual([t for t, _ in run.lines], [wake])
            self.assertEqual([m["at"] for m in spoken(run)], [wake])

    async def test_silence_near_bedtime(self):
        # 睡著時收到的訊息，醒來後才到期的拍照說；拖過就寢時間的不說。
        for start, count in (
            (self.at(23, 22, 59, 20), 0),
            (self.at(23, 22, 57), 1),
            (self.at(24, 6, 59, 20), 3),
            (self.at(24, 3), 0),
        ):
            with (
                self.subTest(start=datetime.fromtimestamp(start)),
                running(lambda messages: None, limit=3) as run,
            ):
                run.now = start
                await run.session.handle("嗨")
                times = await beats_due(run)
                await run.until(start + 2400)
                times = times[:count]
                self.assertEqual([m["at"] for m in spoken(run)], times)
                self.assertEqual([t for t, _ in run.lines], [t - 10 for t in times])


if __name__ == "__main__":
    unittest.main()
