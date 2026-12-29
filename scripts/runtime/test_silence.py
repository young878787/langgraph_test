import unittest
from unittest.mock import patch

from support import MARK, running, spoken

from agent.affect.engine import advance
from agent.events import life, scene
from agent.runtime import loop
from agent.scenarios import CASES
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


def instruction(messages):
    return messages[-1]["content"].split("\n<")[0].removeprefix(MARK)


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

    async def talk(self, run, lines):
        for text in lines:
            await run.session.handle(text)
        await run.until(run.now + 600)
        return [(instruction(m), m) for _, m in run.lines]

    def check_history(self, messages, texts):
        self.assertEqual(
            [m["content"] for m in messages[1:-1] if m["role"] == "user"], texts
        )

    async def test_material(self):
        asked = "對方還沒回答露西亞剛才的問題。先說一點自己的看法，再換個好回答的問法，不要重複原句。"
        detail = "從最後一輪對話挑一個還沒聊到的細節，接著說。"
        earlier = (
            "從前面的對話挑一件和剛才不同、還沒聊完的事接回去。對方說過不想聊的不要提。"
        )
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

            with running(say) as run:
                first, second, solo = await self.talk(run, texts)
                turns = len(texts)
                with self.subTest("追問", turns=turns):
                    self.assertEqual(first[0], asked if question else detail)
                    self.check_history(first[1], texts)
                with self.subTest("換話題", turns=turns):
                    if turns < 3:
                        self.assertRegex(
                            second[0], "^換話題，聊自己的活動。露西亞自己正在"
                        )
                    else:
                        self.assertEqual(second[0], earlier)
                    self.check_history(second[1], texts)
                with self.subTest("自言自語", turns=turns):
                    self.check_history(solo[1], [])
                    self.assertRegex(
                        solo[0],
                        "^只自言自語，加一個新細節，不談對方，不問問題，不期待回應。",
                    )
                    self.assertTrue(
                        solo[0].endswith(f"剛才說過：「{run.auto[1][2]}」，不要重複。")
                    )
                with self.subTest("不含原句", turns=turns):
                    for guidance, _ in (first, second, solo):
                        self.assertFalse([t for t in texts if t in guidance])

    async def test_material_after_block(self):
        with running() as run:
            lines = await self.talk(run, CASES["S4"])
            self.assertEqual(run.session.tracks[0]["status"], "blocked")
            self.assertEqual(len(lines), 2)
            self.assertEqual(lines[0][0], "換話題，聊自己的興趣，不重提之前的事。")
            self.assertTrue(lines[1][0].startswith("只自言自語"))
            for _, messages in lines:
                self.assertEqual(len(messages), 2)
                self.assertNotIn("電影", messages[-1]["content"])

    async def test_solo_after_block_forgets_old_reply(self):
        """換話題沒說出口時，自言自語不能把封鎖前的回覆帶回來。"""

        def say(messages):
            text = messages[-1]["content"]
            if text.startswith(MARK):
                return "露西亞在看書。" if "聊自己的興趣" in text else None
            return "那部電影我也想看。"

        with running(say) as run:
            lines = await self.talk(run, CASES["S4"])
            self.assertNotIn("電影", lines[-1][1][-1]["content"])
            self.assertNotIn("剛才說過", lines[-1][0])

    async def test_material_due_track(self):
        with running() as run:
            run.session.tracks = [
                dict(
                    what="牙醫",
                    quote="要去看牙醫",
                    said_at=START - 86400,
                    ask_after=START + 115,
                    status="open",
                    asked_at=None,
                )
            ]
            await run.session.handle("嗨")
            await run.until(START + 200)
            guidance = instruction(run.lines[1][1])
            self.assertEqual(guidance, "換話題，問記憶裡到期的事。")
            self.assertIn("這次自然問一次進展", run.lines[1][1][-1]["content"])
            self.check_history(run.lines[1][1], ["嗨"])
            self.assertEqual(run.session.tracks[0]["asked_at"], START + 120)

    async def test_facts_checked_again_when_due(self):
        """備好之後事實變了，到期不送。"""
        for change, reason in (
            (lambda s: s.tracks[0].update(asked_at=START), "追蹤事項已不能問"),
            (lambda s: s.tracks.clear(), "追蹤事項已不能問"),
            (lambda s: setattr(s, "quiet", True), "要求安靜"),
        ):
            with self.subTest(reason), running() as run:
                await run.session.handle(CASES["L1"][0])
                await run.until(START + 60)
                run.session.tracks[0]["ask_after"] = START
                await run.until(START + 119)
                self.assertEqual(len(run.lines), 2)
                change(run.session)
                await run.until(START + 120)
                self.assertEqual(len(spoken(run)), 1)
                self.assertEqual(run.session.decisions[-1], (START + 120, reason))

    async def test_line_checks(self):
        old = "我剛剛看到第三章了。"
        cases = (
            (0, "露西亞還在看小說。", "我還在看小說。", "旁白"),
            (0, old, "我剛剛看到第四章了。", "重複"),
            (2, "你一定會喜歡這章。", "這章真的很精彩。", "談到對方"),
            (2, "妳一定會喜歡這章。", "這章真的很精彩。", "談到對方"),
            (2, "這章到底在寫什麼？", "這章到底在寫什麼。", "問問題"),
            (2, "這章到底在寫什麼?", "這章到底在寫什麼。", "問問題"),
        )
        for step, bad, good, reason in cases:
            for text in (bad, good):

                def say(messages, text=text, step=step):
                    if not messages[-1]["content"].startswith(MARK):
                        return old
                    index = len(run.lines) - 1
                    return text if index == step else f"換第{index}件事說說看。"

                with self.subTest(text=text, step=step), running(say) as run:
                    await run.session.handle("嗨")
                    await run.until(run.now + 900)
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

    async def test_question_and_you_allowed_outside_solo(self):
        def say(messages):
            index = len(run.lines)
            return (
                f"第{index}次問你，在幹嘛？"
                if messages[-1]["content"].startswith(MARK)
                else None
            )

        with running(say) as run:
            await run.session.handle("嗨")
            await run.until(run.now + 200)
            self.assertEqual(len(spoken(run)), 2)


if __name__ == "__main__":
    unittest.main()
