import asyncio
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from support import beats_due, interrupt, running, spoken

from agent import history_store
from agent.events.line import Line
from agent.runtime import store
from agent.runtime.replay import Replay, START
from agent.scenarios import CASES
from agent.runtime.hooks import AfterReply
from agent.tracking.organize import Ask, calendar, request, simple_plan
from agent.tracking.tracks import due, memory, select, update


class Tracks(unittest.IsolatedAsyncioTestCase):
    async def test_once(self):
        fn = Mock(side_effect=ValueError)
        hook = AfterReply(fn)
        hook.register(1, "明天面試")
        with self.assertLogs():
            self.assertIsNone(await hook.run("ask"))
        fn.assert_called_once_with("ask")
        self.assertTrue(hook.pending)
        started = asyncio.Event()

        async def wait(*args):
            started.set()
            await asyncio.Event().wait()

        with patch("asyncio.to_thread", wait):
            task = asyncio.create_task(hook.run("ask"))
            await started.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertTrue(hook.pending)
        fn.side_effect = None
        fn.return_value = ({}, [])
        self.assertEqual(await hook.run("ask"), ({}, []))
        self.assertEqual(hook.calls, 3)
        self.assertFalse(hook.pending)

    async def test_restart_and_forget(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(history_store, "HISTORY_PATH", Path(tmp) / "chat.json"),
        ):
            output = []
            run = Replay("L1", False, output.append)
            await run.session.handle(CASES["L1"][0])
            run.restart()
            self.assertEqual(run.session.hook.pending, [(START, CASES["L1"][0])])
            await run.session.handle("今天好忙")
            await run.until(START + 60)
            run.restart()
            self.assertFalse(run.session.hook.pending)
            await run.session.handle("tracks")
            self.assertIn("面試", output[-1])
            await run.session.handle("forget 1")
            run.restart()
            self.assertEqual(run.session.tracks, [])
            self.assertFalse(store.load_tracks())

    async def test_lines_kept_until_organized(self):
        for broken in ("cancelled", "failed"):
            with self.subTest(broken), running() as run:
                hook, first = run.session.hook, CASES["L1"][0]
                await run.session.handle(first)
                if broken == "cancelled":
                    await interrupt(run, "organizing", "今天好忙", 40)
                else:
                    organize = hook.organize
                    hook.organize = Mock(side_effect=ValueError)
                    with self.assertLogs():
                        await run.until(START + 20)
                    self.assertEqual(hook.pending, [(START, first)])
                    hook.organize = organize
                    await run.session.handle("今天好忙")
                    await run.until(run.now + 40)
                self.assertEqual(hook.calls, 2)
                self.assertFalse(hook.pending)
                self.assertEqual([t["quote"] for t in run.session.tracks], [first])
                self.assertEqual(run.session.tracks[0]["what"], "面試")

    async def test_forget_saves_history_too(self):
        """整理完、還沒存檔就 forget：重啟後不能把刪掉的事項整理回來。"""
        with running() as run:
            await run.session.handle(CASES["L1"][0])
            run.now += 35
            await run.session.prepare()
            self.assertEqual(len(run.session.tracks), 1)
            await run.session.handle("forget 1")
            run.restart()
            self.assertEqual(run.session.hook.pending, [])
            self.assertEqual(run.session.tracks, [])

    def test_limit_and_repeat(self):
        lines = [(i, f"原話{i}。") for i in range(101)]
        tracks = update(
            [],
            [
                dict(what=text, quote=text, status="closed" if i == 4 else "open")
                for i, text in lines
            ],
            lines,
        )
        self.assertEqual(len(tracks), 100)
        self.assertNotIn("原話4。", [t["quote"] for t in tracks])
        self.assertEqual(len(select(tracks, 200)), 3)
        tracks[0].update(asked_at=123)
        same = update(
            tracks,
            [dict(id=1, what=tracks[0]["what"], quote="原話1。", status="open")],
            lines,
        )
        self.assertEqual(same[0], tracks[0])

    def test_dates_are_given_not_guessed(self):
        """模型常把「明天」算成今天，所以日期由程式給；跨月也要對。"""
        dates = calendar(datetime(2026, 12, 30, 21).timestamp())
        self.assertEqual(dates[1:3], ["明天2026-12-31星期四", "後天2027-01-01星期五"])
        self.assertEqual((len(dates), dates[-1]), (8, "2027-01-06星期三"))

    def test_never_asks_before_it_was_said(self):
        at = datetime(2026, 12, 23, 21).timestamp()
        for ask_after, kept in (("2026-12-23T14:00", False), ("2026-12-24T14:00", True)):
            with self.subTest(ask_after=ask_after):
                item = dict(what="面試", quote="明天面試", status="open", ask_after=ask_after)
                (track,) = update([], [item], [(at, "明天面試")])
                self.assertEqual(track["ask_after"] is not None, kept)
                self.assertEqual(due(track, at + 86400), kept)

    def test_detail_keeps_the_sentence_with_the_time(self):
        at = datetime(2026, 12, 23, 21).timestamp()
        first, detail, moved = "我明天下午兩點要去面試", "是遊戲企劃的缺", "改到後天了"
        lines = [(at, first), (at + 25, detail), (at + 50, moved)]
        item = dict(what="面試", quote=first, status="open", ask_after="2026-12-24T14:00")
        tracks = update([], [item], lines)
        tracks = update(tracks, [dict(item, id=1, what="遊戲企劃面試", quote=detail)], lines)
        self.assertEqual(
            [(t["what"], t["quote"], t["said_at"]) for t in tracks],
            [("遊戲企劃面試", first, at)],
        )
        later = dict(item, id=1, quote=moved, ask_after="2026-12-25T14:00")
        (track,) = update(tracks, [later], lines)
        self.assertEqual((track["quote"], track["said_at"]), (moved, at + 50))

    def test_no_new_words_no_tracks_in_request(self):
        track = dict(what="看電影", quote="別問", said_at=1, ask_after=None, status="blocked", asked_at=None)
        for lines, shown in (([(1, "嗨")], True), ([], False)):
            with self.subTest(lines=lines):
                body = request(Ask(START, lines, [track], Line(), "看書"))[1]["content"]
                self.assertEqual("看電影" in body, shown)

    async def test_blocked_topic_never_reaches_the_line(self):
        """模型沿用帶著那件事的舊情境時，情境與方向都不採用。"""
        with running(beats=3) as run:

            def organizer(ask):
                changes = [dict(what="看電影", quote=t, status="blocked") for _, t in ask.lines if "別再問" in t]
                plan = simple_plan(ask)
                plan["thread"] = "對方要看電影"
                plan["beats"] = [dict(slot="short", do="問看哪部電影")] * 3
                return plan, update(ask.tracks, changes, ask.lines)

            run.session.hook.organize = organizer
            await run.session.handle("週六要看電影")
            await run.session.prepare()
            self.assertIn("電影", run.session.line.thread)
            await run.session.handle("這件事別再問了")
            await run.session.prepare()
            state = run.session.line
            self.assertEqual(run.session.tracks[0]["status"], "blocked")
            self.assertTrue(state.thread and state.beats)
            self.assertNotIn("電影", state.thread + "".join(b.do + b.note for b in state.beats))
            # 之後的主動台詞看得到自己剛說過的，看不到封鎖前的對話。
            await run.until((await beats_due(run))[-1])
            self.assertGreater(len(run.lines), 1)
            sent = [m["content"] for m in spoken(run)]
            seen = "".join(m["content"] for m in run.lines[-1][1][1:-1])
            self.assertIn(sent[len(run.lines) - 2], seen)
            self.assertNotIn("電影", seen)
            self.assertNotIn("別再問", seen)

    def test_changes(self):
        lines = [(1, "明天面試"), (2, "改後天"), (3, "別問"), (4, "結束了")]
        item = dict(what="面試", quote="面試啊", status="open")
        self.assertEqual(update([], [item], lines), [])
        opened = update([], [dict(item, quote="明天面試")], lines)
        moved = update(
            opened,
            [dict(item, id=1, quote="改後天", ask_after="2026-12-25T14:00")],
            lines,
        )
        self.assertEqual(len(moved), 1)
        self.assertEqual(moved[0]["said_at"], 2)
        self.assertIn("面試", memory(select(moved, 3), 3))
        for status, quote in (("closed", "結束了"), ("blocked", "別問")):
            done = update(moved, [dict(item, id=1, status=status, quote=quote)], lines)
            self.assertEqual(select(done, 3), [])
            with (
                tempfile.TemporaryDirectory() as folder,
                patch.object(history_store, "HISTORY_PATH", Path(folder) / "chat.json"),
            ):
                store.save_tracks(done)
                self.assertEqual(store.load_tracks(), done)
                store.clear()
                self.assertEqual(store.load_tracks(), [])


if __name__ == "__main__":
    unittest.main()
