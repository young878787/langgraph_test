import asyncio
import threading
import unittest
import tempfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from unittest.mock import AsyncMock, Mock

from support import beats_due, interrupt, running, spoken

from agent.runtime.loop import Loop
from agent import history_store
from agent.affect.cards import build_messages
from agent.affect.engine import initial_state
from agent.affect.expression import express


class LoopTests(unittest.IsolatedAsyncioTestCase):
    def test_history_versions(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(history_store, "HISTORY_PATH", Path(tmp) / "chat.json"),
        ):
            messages = [
                dict(role="user", content="你好"),
                dict(role="assistant", content="第一句"),
            ]
            history_store.write_replacing(
                history_store.HISTORY_PATH, dict(version=1, messages=messages)
            )
            self.assertEqual(history_store.load(20), messages)
            messages.append(
                dict(role="assistant", content="第二句", event="life.silence_due", at=2)
            )
            history_store.save(messages)
            self.assertEqual(history_store.load(1), messages)
            request = build_messages("嗨", messages, express(initial_state(0)))
            self.assertEqual(
                request[2], dict(role="assistant", content="第一句\n第二句")
            )
            self.assertEqual(len(request), 4)
            self.assertEqual(messages[-1]["content"], "第二句")

    async def test_priority(self):
        for phase in ("scheduled", "generating", "ready"):
            session = Mock()
            loop = Loop(session)
            session.delay.return_value = 0
            session.deliver = AsyncMock()
            sent = []

            async def prepare(phase=phase, loop=loop):
                if phase == "ready":
                    pending = asyncio.create_task(loop.submit("a"))
                    self.assertFalse(pending.done())
                    return
                await loop.submit("a")
                await asyncio.Event().wait()

            async def handle(text, loop=loop, sent=sent):
                if text == "a":
                    await loop.submit("b")
                    await loop.submit("quit")
                sent.append(text)

            session.handle = handle
            session.prepare = prepare
            if phase == "scheduled":
                await loop.submit("a")
            await asyncio.wait_for(loop.run(), 2)
            self.assertEqual(sent, ["a", "b"])
            session.deliver.assert_not_awaited()
            session.leave.assert_called_once()
            self.assertIsNone(loop.background)
            self.assertEqual(asyncio.all_tasks(), {asyncio.current_task()})

    async def test_message_drops_line(self):
        for stage in ("organizing", "generating", "ready", "due"):
            with self.subTest(stage), running() as run:
                await run.session.handle("嗨")
                # 編排在回覆後立刻開始，其餘三種停在第一拍前後；都在新回覆的第一拍之前結束。
                seconds = 30
                if stage != "organizing":
                    seconds += (await beats_due(run))[0] - run.now
                loop = await interrupt(run, stage, "我回來了", seconds)
                self.assertEqual([t for t, _ in run.answers], ["嗨", "我回來了"])
                self.assertEqual(spoken(run), [])
                self.assertFalse([s for s in run.printed if "💬" in s])
                self.assertIn(
                    "對方有新訊息", [reason for _, reason in run.session.decisions]
                )
                self.assertIsNone(loop.background)
                self.assertEqual(loop.unread, 0)
                self.assertEqual(asyncio.all_tasks(), {asyncio.current_task()})

    async def test_stuck_planning_never_delays_a_reply(self):
        """V4：編排一直不回時照樣立刻回覆，每則訊息只呼叫一次聊天，也不會顯示編排內容。"""
        events, stuck, release = asyncio.get_running_loop(), asyncio.Event(), threading.Event()
        with running() as run:
            organize = run.session.hook.organize

            def hang(ask):
                events.call_soon_threadsafe(stuck.set)
                release.wait(10)
                return organize(ask)

            run.session.hook.organize = hang
            loop = Loop(run.session)
            task = asyncio.create_task(loop.run())
            try:
                for count, text in enumerate(("嗨", "在嗎", "我回來了"), 1):
                    stuck.clear()
                    await loop.submit(text)
                    await asyncio.wait_for(loop.queue.join(), 2)
                    self.assertEqual(len(run.answers), count)
                    await asyncio.wait_for(stuck.wait(), 2)
                self.assertFalse(release.is_set())
                self.assertEqual(run.provider.index, 3)
                self.assertNotIn("beats", "".join(run.printed))
            finally:
                await loop.submit("quit")
                await asyncio.wait_for(task, 2)
                release.set()

    async def test_read_only_commands_keep_line(self):
        for stage in ("generating", "ready", "due"):
            for command in ("hist", "tracks", "HIST"):
                with self.subTest(stage=stage, command=command), running() as run:
                    await run.session.handle("嗨")
                    [at] = await beats_due(run)
                    await interrupt(run, stage, command, at - run.now + 15)
                    self.assertEqual([m["at"] for m in spoken(run)], [at])
                    self.assertEqual(len(run.lines), 1)

    async def test_changing_commands_drop_line(self):
        for stage in ("generating", "ready", "due"):
            for command in ("forget 1", "forget", "reset"):
                with self.subTest(stage=stage, command=command), running() as run:
                    await run.session.handle("嗨")
                    await interrupt(run, stage, command, 600)
                    self.assertEqual(spoken(run), [])
                    self.assertFalse([s for s in run.printed if "💬" in s])
                    self.assertEqual(len(run.lines), 1)

    async def test_dropped_contact_is_not_remade(self):
        for stage in ("generating", "ready", "due"):
            for command, turns in (("forget 1", 0), ("嗨", 1)):
                with self.subTest(stage=stage, command=command), running() as run:
                    at = run.now + 60
                    run.session.life = replace(run.session.life, contact=at)
                    await interrupt(run, stage, command, 80)
                    self.assertEqual(spoken(run), [])
                    self.assertEqual(len(run.lines), 1)
                    self.assertEqual(len(run.answers), turns)
                    self.assertEqual(run.session.life.unanswered, 0)
                    self.assertGreaterEqual(run.session.life.contact, at + 10790)


if __name__ == "__main__":
    unittest.main()
