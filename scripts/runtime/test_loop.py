import asyncio
import json
import os
import threading
import unittest
import tempfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from unittest.mock import AsyncMock, Mock

import check_line
from support import beats_due, interrupt, running, spoken

from agent.runtime.loop import Loop
from agent import history_store
from agent.affect.cards import build_messages
from agent.affect.engine import initial_state
from agent.affect.expression import express
from agent.llm.providers import MockProvider
from agent.tracking import organize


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
                    "你開口了", [reason for _, reason in run.session.decisions]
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


class Plans(MockProvider):
    """替身模型：編排固定排一拍，台詞每次不同。"""

    def __init__(self):
        self.calls = 0

    def stream(self, messages, *args):
        self.calls += 1
        plan = dict(quiet=False, changes=[], thread="", promises=[], beats=[dict(slot="mid", do="說筆", note="手停了")])
        yield json.dumps(plan) if messages[0]["content"] == organize.SYSTEM else f"第{self.calls}支筆。"


class Limits(unittest.TestCase):
    """V11：真實模型驗收的次數上限，用替身模型走正式的送出路徑。"""

    def setUp(self):
        self.log = Path(self.enterContext(tempfile.TemporaryDirectory())) / "requests.jsonl"
        self.model = Plans()
        self.enterContext(patch.object(check_line, "get_provider", lambda config: self.model))
        self.enterContext(patch.dict(os.environ, LLM_BACKEND="vllm"))

    def act(self, item=check_line.SCENES[0]):
        gate = check_line.Gate(self.log)
        return asyncio.run(check_line.act(item, gate)), gate

    def test_third_time_is_refused_even_after_reopening(self):
        for times in (1, 2):
            row, gate = self.act()
            self.assertEqual((len(row["said"]), self.model.calls, gate.stopped), (1, times * 2, ""))
        row, gate = self.act()
        self.assertEqual((row["said"], self.model.calls), ([], 4))
        self.assertIn("已送過 2 次", gate.stopped)
        # 換一題可以，換一份提示詞也可以。
        self.assertEqual(self.act(check_line.SCENES[1])[1].stopped, "")
        with patch.object(organize, "SYSTEM", organize.SYSTEM + "。"):
            self.assertEqual(self.act()[1].stopped, "")
        self.assertEqual(self.model.calls, 8)

    def test_two_hundred_is_the_end(self):
        rows = [dict(at=0, question=f"題 {i}", version="舊") for i in range(199)]
        self.log.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf8")
        row, gate = self.act()
        self.assertEqual((self.model.calls, row["said"]), (1, []))
        self.assertIn("累計已送 200 次", gate.stopped)
        with patch.object(check_line, "shared_appraiser"), patch("builtins.print"):
            self.assertFalse(check_line.main(["mix", str(self.log.with_name("out.json"))], self.log))
        self.assertEqual(self.model.calls, 1)

    def test_dry_run_sends_nothing(self):
        for part in ("mix", "flow"):
            with patch("builtins.print") as printed:
                self.assertTrue(check_line.main([part, "--dry"], self.log))
            self.assertIn("預估", printed.call_args.args[0])
        self.assertEqual((self.model.calls, self.log.exists()), (0, False))


if __name__ == "__main__":
    unittest.main()
