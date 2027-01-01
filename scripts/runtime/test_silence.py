import sys
import unittest
from unittest.mock import patch

from support import MARK, ROOT, beats_due, running, spoken

from agent.affect.engine import advance
from agent.affect.expression import WANTS
from agent.events import life, scene
from agent.perception import rushia_appraisal
from agent.runtime import loop
from agent.scenarios import CASES
from agent.runtime.replay import START, fixture, replay
from agent.tracking.organize import request

sys.path.insert(0, str(ROOT))
from scripts.chat.support import FakeAppraiser


class Silence(unittest.TestCase):
    def test_examples(self):
        self.assertTrue(replay(["S5", "S6", "L1"], output=lambda s: None))

    def test_delays(self):
        self.assertEqual(life.voice_delays(False), (6, 14, 59))
        self.assertEqual(life.voice_delays(True), (9, 20, 65))
        settings = dict(asleep=False, busy=False, unanswered=0, material="細節")
        self.assertFalse(life.silence_reason(**settings))
        for key, value in dict(
            asleep=True, busy=True, unanswered=3, material=""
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


class Score(unittest.IsolatedAsyncioTestCase):
    async def test_planner_sees_the_score(self):
        """V2：編排拿到消退後的互動意願，聊得越久越高；分數不進聊天與台詞的提示詞。"""
        with patch.object(rushia_appraisal, "shared_appraiser", FakeAppraiser), running() as run:
            asks, wants = [], []

            def organizer(ask):
                asks.append(ask)
                return fixture(ask)

            run.session.hook.organize = organizer
            for i in range(12):
                await run.session.handle(f"第{i}句")
                await run.until(run.now + 1)
                wants.append(run.session.state["affect"].now[WANTS])
            scores = [ask.wants for ask in asks]
            self.assertEqual(scores, [round(w, 2) for w in wants])
            self.assertEqual(scores, sorted(scores))
            self.assertLess(scores[0], scores[-1])
            self.assertEqual(asks[1].talk[:2], (("對方", "第0句"), ("露西亞", run.answers[0][1]["response"])))
            self.assertEqual(len(asks[-1].talk), loop.TALK)
            self.assertIn(f'"互動意願": {scores[-1]}', request(asks[-1])[1]["content"])
            await run.until(run.now + 200)
            self.assertTrue(run.lines)
            for text in (*(str(r["thought"]) + str(r["memory"]) for _, r in run.answers), str(run.lines)):
                self.assertNotRegex(text, r"互動意願|0\.\d")


class Failure(unittest.IsolatedAsyncioTestCase):
    async def test_failed_hook_waits_for_next_turn(self):
        with running() as run:

            def fail(*args):
                raise TimeoutError

            run.session.hook.organize = fail
            await run.session.handle("測試")
            self.assertEqual(run.session.hook.calls, 0)
            with self.assertLogs():
                await run.until(START + 24)
                self.assertEqual(run.session.hook.calls, 1)
                await run.until(START + 600)
            self.assertFalse(run.auto)
            self.assertEqual(run.session.hook.calls, 2)
            self.assertEqual(
                run.session.decisions[-1], (START + 25, "編排連續失敗，情境線結束")
            )
            # 短線結束後仍由長聯絡接手，聊過的輪數照算。
            self.assertIsNotNone(run.session.life.contact)
            self.assertEqual(run.session.line.turns, 1)
            self.assertEqual(run.session.hook.pending, [(START, "測試")])


def instruction(messages):
    return messages[-1]["content"].split("\n<")[0].removeprefix(MARK)


class Prepared(unittest.IsolatedAsyncioTestCase):
    async def test_times(self):
        for reply in ("我在看小說。", "你在幹嘛？"):

            def say(messages, reply=reply):
                return None if messages[-1]["content"].startswith(MARK) else reply

            with self.subTest(reply), running(say, beats=3) as run:
                await run.session.handle("嗨")
                times = await beats_due(run)
                self.assertEqual(len(times), 3)
                for at in times:
                    await run.until(at - 0.1)
                    shown = len(run.auto)
                    self.assertEqual(len(run.lines), shown + 1)
                    self.assertEqual(len(spoken(run)), shown)
                    await run.until(at)
                    self.assertEqual(len(run.auto), shown + 1)
                await run.until(times[-1] + 3600)
                self.assertEqual([at for at, _ in run.lines], [at - 10 for at in times])
                self.assertEqual([at for at, _, _ in run.auto], times)
                # 只在回覆後編排一次，三拍說完不續編。
                self.assertEqual(run.session.hook.calls, 1)

    async def test_slow_line_sent_when_done(self):
        def say(messages):
            if messages[-1]["content"].startswith(MARK):
                run.now += 25

        with running(say) as run:
            await run.session.handle("嗨")
            [at] = await beats_due(run)
            await run.until(at + 15)
            self.assertEqual([at for at, _, _ in run.auto], [at + 15])
            self.assertEqual(len(run.lines), 1)

    async def test_failed_line_not_retried(self):
        def say(messages):
            if messages[-1]["content"].startswith(MARK):
                raise RuntimeError

        with running(say) as run, self.assertLogs("agent.runtime.loop", "WARNING"):
            await run.session.handle("嗨")
            [at] = await beats_due(run)
            await run.until(at + 100)
            self.assertEqual(len(run.lines), 1)
            self.assertEqual(spoken(run), [])
            self.assertEqual(run.session.decisions[-1], (at, "生成失敗"))

    async def test_feelings_at_due_time(self):
        with running(beats=3) as run, patch.object(loop, "advance", wraps=advance) as feel:
            await run.session.handle("嗨")
            times = await beats_due(run)
            await run.until(times[-1])
            self.assertEqual([c.args[1] for c in feel.call_args_list], [START, *times])

    async def talk(self, run, lines):
        for text in lines:
            await run.session.handle(text)
        await run.until((await beats_due(run))[-1])
        return [(instruction(m), m) for _, m in run.lines]

    def check_history(self, messages, texts):
        self.assertEqual(
            [m["content"] for m in messages[1:-1] if m["role"] == "user"], texts
        )

    async def test_material(self):
        """每一拍都看得到本段對話和同一個情境，不再固定換話題或自言自語。"""
        for texts, question in (
            (CASES["S6"][:1], False),
            (CASES["S6"][:2], True),
            (CASES["S6"], False),
            (CASES["L1"][3:9], True),
        ):

            def say(messages, question=question):
                if messages[-1]["content"].startswith(MARK):
                    return None
                return "這樣喔，然後呢？" if question else "我在看小說。"

            with self.subTest(turns=len(texts)), running(say, beats=3) as run:
                lines = await self.talk(run, texts)
                self.assertEqual(len(lines), 3)
                for guidance, messages in lines:
                    self.assertTrue(guidance.startswith("接下來要說的："))
                    self.assertEqual("不問對方問題" in guidance, question)
                    self.assertIn("目前情境：露西亞自己正在", messages[-1]["content"])
                    self.check_history(messages, texts)
                    self.assertFalse([t for t in texts if t in guidance])

    async def test_material_after_block(self):
        """對方說過別再問之後，每一拍都不帶之前的對話，也帶不回舊回覆。"""

        def say(messages):
            if messages[-1]["content"].startswith(MARK):
                return "露西亞在看書。" if len(run.lines) == 1 else None
            return "那部電影我也想看。"

        for fn in (None, say):
            with self.subTest(blocked_first=bool(fn)), running(fn, beats=3) as run:
                lines = await self.talk(run, CASES["S4"])
                self.assertEqual(run.session.tracks[0]["status"], "blocked")
                self.assertEqual(len(lines), 3)
                self.assertEqual(len(run.auto), 2 if fn else 3)
                for _, messages in lines:
                    self.assertNotIn("電影", str(messages[1:]))
                    self.assertFalse([m for m in messages[1:-1] if m["role"] == "user"])

    async def test_material_due_track(self):
        with running(beats=3) as run:
            run.session.tracks = [
                dict(
                    what="牙醫",
                    quote="要去看牙醫",
                    said_at=START - 86400,
                    ask_after=START + 140,
                    status="open",
                    asked_at=None,
                )
            ]
            await run.session.handle("嗨")
            second = (await beats_due(run))[1]
            await run.until(second)
            guidance = instruction(run.lines[1][1])
            self.assertEqual(guidance, "換話題，問記憶裡到期的事。")
            self.assertIn("這次自然問一次進展", run.lines[1][1][-1]["content"])
            self.check_history(run.lines[1][1], ["嗨"])
            self.assertEqual(run.session.tracks[0]["asked_at"], second)

    async def test_facts_checked_again_when_due(self):
        """備好之後事實變了，到期不送。"""
        for change, reason in (
            (lambda s: s.tracks[0].update(asked_at=START), "追蹤事項已不能問"),
            (lambda s: s.tracks.clear(), "追蹤事項已不能問"),
        ):
            with self.subTest(reason), running(beats=3) as run:
                await run.session.handle(CASES["L1"][0])
                first, second, third = await beats_due(run)
                await run.until(first)
                run.session.tracks[0]["ask_after"] = START
                await run.until(second - 1)
                self.assertEqual(len(run.lines), 2)
                change(run.session)
                await run.until(second)
                self.assertEqual(len(spoken(run)), 1)
                self.assertEqual(run.session.decisions[-1], (second, reason))
                await run.until(third)
                self.assertEqual(len(spoken(run)), 2)

    async def test_line_checks(self):
        old = "我剛剛看到第三章了。"
        cases = (
            (0, "露西亞還在看小說。", "我還在看小說。", "旁白"),
            (0, old, "我剛剛看到第四章了。", "重複"),
            (2, "你一定會喜歡這章，你說是嗎。", "你一定會喜歡這章。", "已經問過"),
            (2, "這章到底在寫什麼？", "這章到底在寫什麼。", "已經問過"),
            (2, "這章到底在寫什麼?", "這章到底在寫什麼。", "已經問過"),
            (1, "我十分鐘後再來叫你。", "這關我打了十分鐘。", "約定新的時間"),
            (1, "再等我半小時就好。", "已經等了半小時。", "約定新的時間"),
        )
        for step, bad, good, reason in cases:
            for text in (bad, good):

                def say(messages, text=text, step=step):
                    if not messages[-1]["content"].startswith(MARK):
                        return old
                    index = len(run.lines) - 1
                    if index == step:
                        return text
                    # 只有第一拍問過對方，後面的拍才會被擋。
                    return "這關好玩嗎？" if not index else f"換第{index}件事說說看。"

                with self.subTest(text=text, step=step), running(say, beats=3) as run:
                    await run.session.handle("嗨")
                    await run.until((await beats_due(run))[-1])
                    blocked = text == bad
                    said = [m["content"] for m in spoken(run)]
                    self.assertEqual(len(run.lines), 3)
                    self.assertEqual(len(said), 2 if blocked else 3)
                    self.assertEqual(text in said, not blocked)
                    self.assertEqual(
                        any(text in s for s in run.printed if "💬" in s), not blocked
                    )
                    self.assertEqual(
                        any(reason in r for _, r in run.session.decisions), blocked
                    )

    async def test_asks_only_once_until_answered(self):
        def say(messages):
            return f"第{len(run.lines)}次問你，在幹嘛？"

        with running(beats=3) as run:
            stream = run.provider.stream

            def asking(messages, *args):
                proactive = messages[-1]["content"].startswith(MARK)
                pieces = list(stream(messages, *args))
                yield say(messages) if proactive else "".join(pieces)

            run.provider.stream = asking
            await run.session.handle("嗨")
            await run.until(run.now + 3600)
            self.assertEqual(len(spoken(run)), 1)
            await run.session.handle("在看書")
            await run.until(run.now + 3600)
            self.assertEqual(len(spoken(run)), 2)


if __name__ == "__main__":
    unittest.main()
