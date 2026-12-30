import asyncio
import json
import random
import sys
import unittest
from dataclasses import asdict, replace
from datetime import datetime
from unittest.mock import patch

from support import MARK, ROOT, interrupt, running, spoken

from agent import history_store
from agent.events import life, line
from agent.events.line import Line, Said
from agent.perception import rushia_appraisal
from agent.runtime import store
from agent.runtime.replay import START, spacing
from agent.scenarios import CASES
from agent.tracking import organize
from agent.tracking.tracks import update

sys.path.insert(0, str(ROOT))
from scripts.chat.support import FakeAppraiser

PROMISE = "累就靠著，我不動。\n\n等等閉眼休息十分鐘，我守著。"
QUOTE = "等等閉眼休息十分鐘，我守著。"
HOURS = (23, 7)


def replies(text):
    """只指定回覆，主動台詞用替身原本的。"""
    return lambda messages: None if messages[-1]["content"].startswith(MARK) else text


class Reported(unittest.IsolatedAsyncioTestCase):
    """2026-12-30 真實對話的問題，編號見計畫 §0。只看外部行為。"""

    async def test_g1_promise_is_kept(self):
        with running(replies(PROMISE)) as run:
            await run.session.handle("今天有點累 想休息抱抱")
            await run.until(START + 660)
            self.assertEqual([m["at"] for m in spoken(run)][:1], [START + 600])
            # 台詞模型要看得到她自己答應過什麼。
            self.assertIn(QUOTE, run.lines[0][1][-1]["content"])

    async def test_g3_goes_on_after_three_lines(self):
        with running() as run:
            await run.session.handle("嗨")
            await run.until(START + 3600)
            self.assertGreater(len(spoken(run)), 3)

    async def test_g4_every_line_sees_the_conversation(self):
        with running() as run:
            await run.session.handle("我中午吃滷肉飯")
            await run.until(START + 310)
            self.assertEqual(len(run.lines), 3)
            for _, messages in run.lines:
                self.assertIn("我中午吃滷肉飯", str(messages[1:-1]))
                self.assertNotIn("換話題", messages[-1]["content"])

    async def test_g6_restart_keeps_the_line(self):
        with running(replies(PROMISE)) as run:
            await run.session.handle("想休息")
            await run.until(START + 60)
            run.restart()
            await run.until(START + 660)
            self.assertIn(START + 600, [m["at"] for m in spoken(run)])

    async def test_g7_line_says_why_she_speaks(self):
        with running() as run:
            await run.session.handle("嗨")
            await run.until(START + 50)
            shown = [text for text in run.printed if "💬" in text]
            self.assertEqual(len(shown), 1)
            self.assertIn("過了一會兒 · 露西亞", shown[0])


def plan(*beats, quiet=False, promises=(), thread="露西亞在看書"):
    return dict(quiet=quiet, thread=thread, promises=list(promises), beats=list(beats))


class Rules(unittest.TestCase):
    """§1.4：每條規則各有採用與不採用。"""

    def setUp(self):
        self.state = line.replied(line.heard(Line(), START - 5), START, PROMISE)

    def promise(self, state=None, now=START + 4, **changes):
        item = dict(id=0, what="叫醒對方", quote=QUOTE, minutes=10, status="open")
        state, reasons = line.adopt(
            state or self.state, plan(promises=[{**item, **changes}]), now, HOURS
        )
        return state, reasons

    def test_beat_range(self):
        for step, gap in enumerate((45, 75, 180, 300, 600, 1200, 1800, 1800)):
            state = replace(self.state, step=step)
            low, high = line.span(step)
            for after, kept in (
                (low, True),
                (high, True),
                (low - 1, False),
                (high + 1, False),
                (None, False),
                (True, False),
                (float("nan"), False),
            ):
                with self.subTest(step=step, after=after):
                    result, reasons = line.adopt(
                        state, plan(dict(after=after, do="看書")), START, HOURS
                    )
                    self.assertEqual(result.beats[0].after, after if kept else gap)
                    self.assertEqual("拍的時間不符" in reasons, not kept)

    def test_promise_at_clock_time(self):
        """說鐘點時由程式換算，不用 AI 算的分鐘數。"""
        for quote, at, minutes, due in (
            ("九點半我再回來找你。", "21:30", 27, 1800),
            ("九點半我再回來找你。", "21:30", None, 1800),
            ("九點半我再回來找你。", "九點半", None, None),
            ("八點我再回來找你。", "20:00", None, None),
            ("十分鐘後叫你。", "21:30", 10, 600),
        ):
            with self.subTest(quote=quote, at=at, minutes=minutes):
                item = dict(id=0, what="找你", quote=quote, minutes=minutes, at=at)
                state, reasons = line.adopt(
                    line.replied(line.Line(), START, quote), plan(promises=[item]), START, HOURS
                )
                self.assertEqual([p.due - START for p in state.promises], [due] if due else [])
                self.assertEqual("承諾時間不符" in reasons, due is None)

    def test_promise(self):
        state, reasons = self.promise()
        self.assertEqual(state.promises[0].due, START + 600)
        self.assertEqual(reasons, ["沒有可用的拍"])
        for changes, reason in (
            (dict(quote="我十分鐘後叫你。"), "承諾原話不符"),
            (dict(quote=""), "承諾原話不符"),
            (dict(quote="累就靠著，我不動。"), "承諾時間不符"),
            (dict(minutes=0), "承諾時間不符"),
            (dict(minutes=181), "承諾時間不符"),
            (dict(minutes="10"), "承諾時間不符"),
            (dict(id=1), "承諾編號不符"),
            (dict(now=START + 600 + line.LATE + 1), "承諾已過期"),
            (dict(minutes=125), "承諾落在睡眠時間"),
        ):
            with self.subTest(changes):
                state, reasons = self.promise(**changes)
                self.assertEqual((state.promises, reasons[:1]), ((), [reason]))
        self.assertTrue(self.promise(minutes=1)[0].promises)
        early = line.replied(Line(), START - 36000, PROMISE)
        late = self.promise(early, START - 35990, minutes=180)
        self.assertTrue(late[0].promises)

    def test_promise_needs_a_time_in_her_words(self):
        for text, minutes, kept in (
            ("三分鐘後我叫你。", 3, True),
            ("半小時後我再來看你。", 30, True),
            ("九點半我再來找你。", 30, True),
            ("一個半小時後叫你。", 90, True),
            ("等等再說。", 10, False),
            ("好，我會叫你。", 10, False),
            ("你十分鐘前才說要睡。", 10, False),
            ("半個小時以前你就說過了。", 30, False),
        ):
            with self.subTest(text):
                state = line.replied(Line(), START, text)
                state, _ = self.promise(state, quote=text, minutes=minutes)
                self.assertEqual(bool(state.promises), kept)

    def test_old_words_are_not_promises_again(self):
        state, _ = self.promise()
        state = line.take(state, "life.promise_due", START + 600)
        state, reasons = self.promise(state, START + 601)
        self.assertEqual((state.promises, reasons[:1]), ((), ["承諾原話不符"]))
        said = Said(START, "我十分鐘後叫你。")
        self.assertFalse(
            self.promise(Line(since=START, said=(said,)), quote=said.text)[0].promises
        )

    def test_limit_repeat_and_order(self):
        texts = [f"第{i}件事{m}分鐘後叫你。" for i, m in enumerate((40, 30, 20, 10))]
        state = line.replied(Line(), START, "".join(texts))
        items = [
            dict(id=0, what="叫", quote=t, minutes=m)
            for t, m in zip(texts, (40, 30, 20, 10), strict=True)
        ]
        state, reasons = line.adopt(state, plan(promises=items), START, HOURS)
        self.assertEqual([p.due - START for p in state.promises], [1200, 1800, 2400])
        self.assertEqual(reasons[:-1], ["承諾已滿"])
        state, _ = self.promise()
        state = line.replied(state, START + 30, PROMISE)
        state, reasons = self.promise(state)
        self.assertEqual((len(state.promises), reasons), (1, ["承諾重複", "沒有可用的拍"]))

    def test_cancel_only_when_told(self):
        state, _ = self.promise()
        for status, kept in (("open", 1), (None, 1), ("cancelled", 0), ("done", 0)):
            with self.subTest(status):
                changed, _ = self.promise(state, id=1, status=status)
                self.assertEqual(len(changed.promises), kept)
        twice = plan(promises=[dict(id=1, status="done")] * 2)
        self.assertEqual(line.adopt(state, twice, START, HOURS)[0].promises, ())
        self.assertEqual(line.adopt(state, plan(), START, HOURS)[0].promises, state.promises)
        quiet, _ = line.adopt(state, plan(quiet=True), START, HOURS)
        self.assertEqual((quiet.since, quiet.promises), (None, state.promises))
        for _ in range(2):
            state, _ = line.fail(replace(state, planned=False), "看書")
        self.assertEqual(len(state.promises), 1)

    def test_beat_right_after_promise_is_dropped(self):
        promise = line.Promise("叫醒", QUOTE, START, START + 600)
        for after, left in ((60, 1), (61, 2)):
            with self.subTest(after=after):
                beats = (line.Beat(after, "一"), line.Beat(75, "二"))
                state = Line(since=START, planned=True, beats=beats, promises=(promise,))
                state = line.take(state, "life.promise_due", START + 600)
                self.assertEqual((len(state.beats), state.step), (left, 2 - left))

    def test_beat_past_bedtime_ends_the_line(self):
        night = datetime(2026, 12, 23, 22, 50).timestamp()
        for after, kept in ((599, True), (601, False)):
            with self.subTest(after=after):
                state = Line(since=night, planned=True, beats=(line.Beat(after, "看書"),))
                state, reasons = line.tidy(state, night + 1, HOURS, skip=True)
                self.assertEqual((bool(state.beats), reasons), (kept, [] if kept else ["睡眠"]))

    def test_bad_items_are_skipped(self):
        bad = [None, 3, "x", [], {}, dict(id="1"), dict(id=0, quote=5)]
        state, reasons = line.adopt(
            self.state, plan(None, 3, dict(after=45), promises=bad), START, HOURS
        )
        self.assertEqual((state.promises, [b.after for b in state.beats]), ((), [45]))
        self.assertEqual(len(reasons), 11)

    def test_asks_and_appointments(self):
        for text, asked in (
            ("好玩嗎？", True),
            ("好玩嗎。", True),
            ("好一點了沒", True),
            ("人呢。", True),
            ("你到底挑了沒有，別到最後又說隨便。", True),
            ("外面在下雨，你帶傘沒，別淋濕。", True),
            ("那你三個月都準備了些什麼，說來聽聽。", True),
            ("累在哪，說來聽聽。", True),
            ("你還要不要賴一下。", True),
            ("我還沒，你先去。", False),
            ("這是什麼怪關卡。", False),
            ("他問我好不好。", False),
            ("嗎啡是藥。", False),
        ):
            self.assertEqual(line.asks(text), asked, text)
        for text, new in (
            ("五分鐘後再來。", True),
            ("再等我一個小時。", True),
            ("這關打了十分鐘。", False),
            ("等了半小時才輪到。", False),
        ):
            self.assertEqual(line.makes_appointment(text), new, text)

    def test_note(self):
        self.assertEqual(line.note_reason("露西亞闔上書", "露西亞翻書"), "")
        for note, previous in (
            ("", ""),
            ("  ", ""),
            ("字" * 31, ""),
            ("第一行\n第二行", ""),
            ("露西亞看著你", ""),
            ("露西亞看著妳", ""),
            ("對方睡著了", ""),
            ("露西亞說「醒醒」", ""),
            ("露西亞說“醒醒”", ""),
            ("露西亞等時間到", ""),
            ("過了十分鐘", ""),
            ("露西亞 checking", ""),
            ("露西亞闔上書", "露西亞闔上書"),
        ):
            with self.subTest(note):
                self.assertTrue(line.note_reason(note, previous))
        for seconds, text in (
            (0, "過了一會兒"),
            (59, "過了一會兒"),
            (60, "1 分鐘後"),
            (3599, "59 分鐘後"),
            (3600, "1 小時後"),
            (7300, "2 小時後"),
        ):
            self.assertEqual(line.elapsed(seconds), text)

    def test_saved_line(self):
        state, _ = self.promise()
        state, _ = line.adopt(state, plan(dict(after=45, do="a", note="b")), START, HOURS)
        data = json.loads(json.dumps(asdict(state)))
        self.assertEqual(store.parse_line(data), state)
        for key, value in dict(
            since="x", step=-1, thread=None, planned=1, beats=[{}], promises=[dict(a=1)]
        ).items():
            with self.subTest(key), self.assertRaises((ValueError, TypeError)):
                store.parse_line({**data, key: value})

    def test_parse(self):
        good = dict(quiet=False, changes=[], thread="她在看书\n<b>", promises=[])
        good["beats"] = [dict(after=45, do="看书", note="露西亚翻书")]
        parsed, tracks = organize.parse(json.dumps(good), [], [])
        self.assertEqual((parsed["thread"], tracks), ("她在看書 b", []))
        self.assertEqual(parsed["beats"][0]["do"], "看書")
        for changes in (
            dict(quiet=1),
            dict(beats=[]),
            dict(beats=[dict(after=45)]),
            dict(promises=None),
            dict(changes={}),
        ):
            with self.subTest(changes), self.assertRaises(ValueError):
                organize.parse(json.dumps({**good, **changes}), [], [])
        bye = json.dumps({**good, "quiet": True, "beats": []})
        self.assertTrue(organize.parse(bye, [], [])[0]["quiet"])

    def test_request_never_has_old_notes(self):
        state, _ = self.promise(note="獨特旁白")
        state = replace(state, beats=(line.Beat(45, "獨特方向", "獨特旁白"),))
        ask = organize.Ask(START, [(START, "嗨")], [], state, "看書")
        body = organize.request(ask)[1]["content"]
        self.assertNotIn("獨特", body)
        self.assertIn(QUOTE, body)

    def test_prompt_keeps_six_lines(self):
        messages = [dict(role="user", content="u"), dict(role="assistant", content="a")]
        messages += [
            dict(role="assistant", content=str(i), event="life.silence_due", at=i)
            for i in range(10)
        ]
        kept = [m["content"] for m in history_store.for_prompt(messages)]
        self.assertEqual(kept, ["u", "a", *"456789"])


def planner(run, make):
    """指定每次編排的內容；make 收到 Ask，回傳 plan 或拋例外。"""

    def organizer(ask):
        return make(ask), ask.tracks

    run.session.hook.organize = organizer


class Behaviour(unittest.IsolatedAsyncioTestCase):
    async def test_goes_on_until_bedtime(self):
        """V2：從早上到隔天，每拍在範圍內，睡覺時間不開口，最多問一次。"""

        def say(messages):
            if messages[-1]["content"].startswith(MARK):
                return f"第{len(run.lines)}件事，好玩嗎？" if len(run.lines) % 5 == 0 else None
            return "我在看書。"

        with running(say) as run:
            run.now = start = datetime(2026, 12, 24, 8).timestamp()
            await run.session.handle("早")
            await run.until(start + 15 * 3600)
            times = [m["at"] for m in spoken(run)]
            self.assertGreater(len(times), 25)
            self.assertLess(len(times), 45)
            steps = [e.at for e in run.session.events if e.name == "life.silence_due"]
            self.assertEqual(len(steps), len({*steps}))
            self.assertTrue(spacing(steps, start))
            self.assertEqual(sum(line.asks(m["content"]) for m in spoken(run)), 1)
            self.assertLess(datetime.fromtimestamp(times[-1]).hour, 23)
            self.assertGreater(times[-1], start + 14 * 3600)
            self.assertIn("睡眠", [r for _, r in run.session.decisions])
            await run.until(start + 23 * 3600 - 1)
            self.assertEqual(len(spoken(run)), len(times))
            # 睡醒後由長聯絡接手，情境線不會自己重開。
            await run.until(start + 24 * 3600)
            self.assertEqual(run.auto[-1][1], "life.contact_due")

    async def test_waits_quietly_for_promise(self):
        with running(replies(PROMISE)) as run:
            await run.session.handle("想休息")
            await run.until(START + 1000)
            self.assertEqual(
                [(at - START, name) for at, name, _ in run.auto],
                [
                    (600, "life.promise_due"),
                    # 離承諾 60 秒內的那一拍取消。
                    (675, "life.silence_due"),
                    (855, "life.silence_due"),
                ],
            )
            shown = [t for t in run.printed if "💬" in t]
            self.assertTrue(shown[0].startswith("\n10 分鐘後 · 露西亞闔上書\n"))

    async def test_saved_before_shown(self):
        """顯示當下中斷也不會重說：存檔裡已經扣掉這筆承諾。"""
        saved = []
        with running(replies(PROMISE)) as run:
            show = run.session.output

            def output(text):
                if "💬" in text:
                    saved.append(store.load_line().promises)
                show(text)

            run.session.output = output
            await run.session.handle("想休息")
            await run.until(START + 5)
            self.assertEqual(len(store.load_line().promises), 1)
            await run.until(START + 610)
        self.assertEqual(saved, [()])

    async def test_promise_survives_talk_and_goodbye(self):
        with running(lambda m: PROMISE if m[-1]["content"].startswith("累") else None) as run:
            await run.session.handle("累")
            await run.until(START + 100)
            await run.session.handle("好")
            await run.until(START + 200)
            self.assertFalse(spoken(run))
            await run.session.handle(CASES["S5"][-1])
            await run.until(START + 3600)
            self.assertEqual([m["at"] for m in spoken(run)], [START + 600])

    async def test_promise_too_late_or_asleep(self):
        for away, sent in ((600, True), (600 + line.LATE - 1, True), (1600, False)):
            with self.subTest(away=away), running(replies(PROMISE)) as run:
                await run.session.handle("想休息")
                await run.until(START + 5)
                run.now = START + away
                run.restart()
                await run.until(run.now)
                self.assertEqual(len(spoken(run)), int(sent))
                self.assertEqual(
                    "承諾錯過太久" in [r for _, r in run.session.decisions], not sent
                )
        with running(replies(PROMISE)) as run:
            run.now = datetime(2026, 12, 23, 22, 55).timestamp()
            await run.session.handle("想休息")
            await run.until(run.now + 3600)
            self.assertNotIn("life.promise_due", [name for _, name, _ in run.auto])
            self.assertIn("承諾落在睡眠時間", [r for _, r in run.session.decisions])

    async def test_continuation_failure_stops_after_three(self):
        with running() as run:
            await run.session.handle("嗨")
            await run.until(START + 1)

            def broken(ask):
                raise TimeoutError

            run.session.hook.organize = broken
            with self.assertLogs("agent.runtime.hooks", "WARNING"):
                await run.until(START + 3 * 3600 - 1)
            # 三拍之後用預設時間再說兩拍，第三次失敗就停。
            self.assertEqual([at - START for at, _, _ in run.auto], [45, 120, 300, 600, 1200])
            self.assertEqual(run.session.hook.calls, 4)
            self.assertIsNone(run.session.line.since)

    async def test_first_failure_is_retried(self):
        with running() as run:
            organizer = run.session.hook.organize

            def once(ask):
                run.session.hook.organize = organizer
                raise TimeoutError

            run.session.hook.organize = once
            await run.session.handle("嗨")
            with self.assertLogs():
                await run.until(START + 60)
            self.assertEqual([at - START for at, _, _ in run.auto], [45])
            self.assertFalse(run.session.hook.pending)

    async def test_replies_know_the_situation(self):
        with running() as run:
            planner(
                run,
                lambda ask: plan(
                    dict(after=45, do="說茶涼了", note="茶杯不冒煙了"),
                    thread="露西亞在喝茶",
                ),
            )
            await run.session.handle("嗨")
            await run.until(START + 50)
            await run.session.handle("原來你也喝茶")
            thought = run.answers[-1][1]["thought"]
            self.assertIn("露西亞在喝茶；露西亞剛才：說茶涼了", thought)
            self.assertNotIn("茶杯不冒煙了", thought)

    async def test_note_never_reaches_memory(self):
        """V10：旁白只在畫面出現一次。"""
        unique = "露西亞轉著獨一無二的筆"
        with running() as run:
            asks, prompts = [], []
            planner(
                run,
                lambda ask: asks.append(str(organize.request(ask)))
                or plan(dict(after=45, do="說筆", note=unique)),
            )
            stream = run.provider.stream

            def capture(messages, *args):
                prompts.append(str(messages))
                yield from stream(messages, *args)

            run.provider.stream = capture
            with self.assertLogs("agent.runtime.loop", "INFO") as logs:
                await run.session.handle("嗨")
                await run.until(START + 50)
                await run.session.handle("你在幹嘛")
                run.session.show_history = lambda s: run.printed.append(
                    str(s["conversation_history"])
                )
                planner(run, lambda ask: asks.append(str(organize.request(ask))) or plan(dict(after=45, do="說筆")))
                await run.until(run.now + 400)
                await run.session.handle("hist")
            self.assertEqual(sum(t.count(unique) for t in run.printed), 1)
            saved = history_store.HISTORY_PATH.read_text(encoding="utf8")
            for text in (saved, *asks, *prompts, *logs.output):
                self.assertNotIn(unique, text)
            self.assertGreater(len(asks), 3)

    async def test_note_time_and_fallback(self):
        """V11：顯示實際經過時間；不合格用預設；沒有台詞就沒有旁白。"""

        def say(messages):
            if messages[-1]["content"].startswith(MARK):
                if len(run.lines) == 1:
                    run.now += 40
                return "露西亞壞掉了" if len(run.lines) == 2 else None
            return None

        with running(say) as run:
            planner(
                run,
                lambda ask: plan(
                    dict(after=45, do="一", note="露西亞翻過一頁"),
                    dict(after=75, do="二", note="露西亞喝茶"),
                    dict(after=180, do="三", note="對方睡著了"),
                ),
            )
            await run.session.handle("嗨")
            self.assertNotIn("·", run.printed[-1])
            await run.until(START + 400)
            notes = [t.split("\n")[1] for t in run.printed if "💬" in t]
            # 第一拍備稿用了 40 秒，晚了 30 秒說出口；第二拍被擋，時間接著上一則看得到的訊息算。
            activity = run.session.life.scenes[-1]
            self.assertEqual(
                notes, ["1 分鐘後 · 露西亞翻過一頁", f"4 分鐘後 · 露西亞正在{activity}"]
            )
            self.assertEqual(sum("·" in t for t in run.printed), 2)

    async def test_message_while_planning_keeps_her_words(self):
        """編排被新訊息取消後，上一句的承諾仍由下一次編排抓到。"""
        with running(lambda m: PROMISE if m[-1]["content"].startswith("累") else None) as run:
            await run.session.handle("累")
            await interrupt(run, "organizing", "好", 700)
            self.assertIn(START + 600, [m["at"] for m in spoken(run)])


class Week(unittest.TestCase):
    def test_random_week(self):
        """V5：七天隨機事件，20 組種子。不開 asyncio 除錯模式、內容沒變不重寫存檔，控制在一分鐘內。"""
        saved, self.kept, self.missed = {}, 0, 0

        def write(path, data):
            text = json.dumps(data)
            if saved.get(path) != text or not path.exists():
                saved[path] = text
                path.write_text(text, encoding="utf8")

        for seed in range(20):
            with (
                self.subTest(seed=seed),
                patch.object(history_store, "write_replacing", write),
                patch.object(rushia_appraisal, "shared_appraiser", FakeAppraiser),
            ):
                asyncio.run(self.week(random.Random(seed)))
        # 確認隨機事件真的走到兩種結果，不是整段空轉。
        self.assertGreater(self.kept, 50)
        self.assertGreater(self.missed, 5)

    async def week(self, rng):
        count = [0]
        made = {}

        def say(messages):
            if messages[-1]["content"].startswith(MARK):
                return f"主動第{len(run.lines)}句。"
            count[0] += 1
            if rng.random() < 0.3:
                minutes = rng.choice((3, 10, 45, 170))
                quote = f"第{count[0]}次{minutes}分鐘後叫你。"
                made[quote] = minutes
                return quote
            return f"回覆第{count[0]}句。"

        def organizer(ask):
            if rng.random() < 0.15:
                raise TimeoutError
            quiet = bool(ask.lines) and ask.lines[-1][1] == "晚安"
            promises = [
                dict(what=s.text, quote=s.text, minutes=made[s.text])
                for s in ask.line.said
                if s.text in made
            ]
            return (
                organize.simple_plan(ask, quiet=quiet, promises=promises),
                update(ask.tracks, [], ask.lines),
            )

        trace, kept, open_promises, excused, on = [], [], {}, set(), True
        with running(say) as run, self.assertLogs("agent", "INFO"):
            try:

                def attach():
                    session = run.session
                    session.hook.organize = organizer
                    session.speakable = lambda: on
                    upcoming = session.upcoming
                    session.upcoming = lambda now: upcoming(now) if on else None
                    planning = session.planning_at
                    session.planning_at = lambda: planning() if on else None

                def watch():
                    now, session = run.now, run.session
                    for p in session.line.promises:
                        open_promises[p.quote] = p.due
                    self.assertFalse(
                        on
                        and not session.life.asleep
                        and session.upcoming(now) is None
                        and session.planning_at() is None
                        and not session.muted
                    )

                async def advance(seconds):
                    target = run.now + seconds
                    while run.now + (wait := run.session.delay()) <= target:
                        run.now += wait
                        speaking = run.session.line.promises[:1]
                        await run.session.prepare()
                        watch()
                        if sent := await run.session.deliver():
                            self.assertTrue(on)
                            self.assertFalse(life.sleeping(run.now, *HOURS))
                            trace.append((run.now, *sent))
                            if sent[0] == "life.promise_due":
                                kept.append(speaking[0].quote)
                                self.assertLess(run.now - speaking[0].due, line.LATE + 1)
                    run.now = target

                attach()
                end = run.now + 7 * 86400
                while run.now < end:
                    action = rng.choices(
                        ("say", "bye", "restart", "away", "toggle", "wait"),
                        (6, 1, 1, 1, 1, 4),
                    )[0]
                    trace.append((run.now, action))
                    if action == "say":
                        await run.session.handle(f"訊息{len(trace)}")
                    elif action == "bye":
                        await run.session.handle("晚安")
                    elif action in ("restart", "away"):
                        run.now += rng.choice((1, 60, 1000, 20000)) * (action == "away")
                        run.restart()
                        attach()
                    elif action == "toggle":
                        on = not on
                        if on:
                            # 暫停後只有對方傳訊息才會恢復。
                            await run.session.handle(f"訊息{len(trace)}")
                    before = run.now
                    was_on = on
                    await advance(rng.choice((1, 30, 200, 900, 5000, 30000)))
                    watch()
                    for quote, due in open_promises.items():
                        if before <= due <= run.now and not was_on:
                            excused.add(quote)
                on = True
                await advance(4 * 3600)
                self.assertEqual(len(kept), len({*kept}), "承諾重複")
                reasons = [r for _, r in run.session.decisions]
                for quote, due in open_promises.items():
                    if quote in kept or quote in excused:
                        continue
                    late = any(
                        t <= due + line.LATE and a in ("away", "restart")
                        for t, a, *_ in trace
                    )
                    self.assertTrue(late, f"該說未說 {quote} {due} {reasons[-3:]}")
                self.assertGreater(len(trace), 50)
                self.kept += len(kept)
                self.missed += len(open_promises) - len(kept)
            except BaseException:
                for row in trace[-60:]:
                    print(datetime.fromtimestamp(row[0]), *row[1:])
                raise


if __name__ == "__main__":
    unittest.main()
