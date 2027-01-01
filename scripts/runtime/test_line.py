import asyncio
import itertools
import json
import random
import sys
import unittest
from dataclasses import asdict, replace
from datetime import datetime
from unittest.mock import patch

from support import MARK, ROOT, beats_due, interrupt, running, spoken

from agent import history_store
from agent.events import life, line
from agent.events.line import Beat, Line, Said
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
# 一段真實對話每一輪的收訊與送達時刻，以第一則為 0 的秒數。
TALK = ((0, 2.5), (18.8, 23.7), (42.1, 44.4), (119.4, 122.7), (285.2, 287.7),
        (308.4, 311.2), (321.8, 324.2), (466.5, 469.5), (481.7, 484.2))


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

    async def test_g4_every_line_sees_the_conversation(self):
        with running(beats=3) as run:
            await run.session.handle("我中午吃滷肉飯")
            await run.until((await beats_due(run))[-1])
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
            planner(run, lambda ask: plan(beat("說書", note="這頁看了三遍都沒進去")))
            await run.until((await beats_due(run))[0])
            shown = [text for text in run.printed if "💬" in text]
            self.assertEqual(len(shown), 1)
            self.assertRegex(shown[0], "^\n(過了一會兒|[12] 分鐘後) · 這頁看了三遍都沒進去\n")


def beat(do="看書", slot="short", note=""):
    return dict(slot=slot, do=do, note=note)


def adopt(state, plan, now=START, seed=1):
    return line.adopt(state, plan, now, HOURS, random.Random(seed))


def plan(*beats, quiet=False, busy=False, promises=(), thread="露西亞在看書"):
    return dict(quiet=quiet, busy=busy, thread=thread, promises=list(promises), beats=list(beats))


class Rules(unittest.TestCase):
    """每條規則各有採用與不採用。"""

    def setUp(self):
        self.state = line.replied(line.heard(Line(), START - 5), START, PROMISE)

    def promise(self, state=None, now=START + 4, **changes):
        item = dict(id=0, what="叫醒對方", quote=QUOTE, minutes=10, status="open")
        return adopt(state or self.state, plan(promises=[{**item, **changes}]), now)

    def test_slot_becomes_due_time(self):
        """V1：排定時就有到期時刻，和上一句的間隔落在所選時段；時段不必由短到長，同一種子結果相同。"""
        for slots in (*itertools.product(line.SLOTS, repeat=3), ("long",), ("mid",)):
            seen = set()
            for seed in range(40):
                state, reasons = adopt(self.state, plan(*(beat(slot=s) for s in slots)), seed=seed)
                self.assertEqual(reasons, [])
                self.assertEqual(tuple(b.slot for b in state.beats), slots)
                for last, item in itertools.pairwise((START, *state.beats)):
                    low, high = line.SLOTS[item.slot]
                    self.assertTrue(low <= item.due - getattr(last, "due", last) <= high)
                self.assertEqual(adopt(self.state, plan(*(beat(slot=s) for s in slots)), seed=seed)[0], state)
                seen.add(state.beats[0].due)
            self.assertGreater(len(seen), 15)
        for slot in (None, 45, ["short"], "SHORT", "normal"):
            state, reasons = adopt(self.state, plan(beat(slot=slot)))
            self.assertEqual((state.beats[0].slot, reasons), ("mid", ["拍的時段不符"]))

    def test_count_is_up_to_the_planner(self):
        """V2：第一輪就能排三拍，超過只取三拍；很忙或要求安靜時不排。"""
        for turns in (1, 2, 20):
            for count in (1, 2, 3, 5):
                state, reasons = adopt(replace(self.state, turns=turns), plan(*[beat()] * count))
                self.assertEqual((len(state.beats), reasons), (min(count, 3), ["超過上限"] * (count > 3)))
        for changes, reason in ((dict(busy=True), "對方很忙"), (dict(quiet=True), "要求安靜")):
            state, reasons = adopt(self.state, plan(beat(), **changes))
            self.assertEqual((state.since, state.beats, reasons), (None, (), [reason]))

    def test_ends_after_the_last_beat(self):
        state, _ = adopt(self.state, plan(beat(), beat()))
        state = line.take(state, "life.silence_due", START + 100)
        self.assertEqual((state.since, len(state.beats)), (START + 100, 1))
        state = line.take(state, "life.silence_due", START + 500)
        self.assertEqual((state.since, state.beats), (None, ()))
        self.assertIsNone(line.pending(line.spoke(state, START + 501, "嗯。", "")))

    def test_old_snapshot_ends(self):
        """V10：舊版說滿三拍、等著續編，或承諾後還排了拍的存檔，載入後短線直接結束。"""
        old = Line(since=START, turns=9, planned=True, thread="看書")
        promise = line.Promise("叫醒", QUOTE, START, START + 600)
        beats = tuple(Beat(START + after, "看書") for after in (900, 1800, 2700))
        for state in (replace(old, step=18, beats=beats), replace(old, step=18), replace(old, step=2),
                      replace(old, step=1, beats=beats[:1], promises=(promise,))):
            result, reason = line.tidy(state, START + 1, HOURS, skip=True)
            self.assertEqual((result.since, result.beats, reason), (None, (), "舊的安排結束"))
            self.assertEqual((result.promises, result.turns), (state.promises, 9))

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
                state, reasons = adopt(line.replied(line.Line(), START, quote), plan(promises=[item]))
                self.assertEqual([p.due - START for p in state.promises], [due] if due else [])
                self.assertEqual("承諾時間不符" in reasons, due is None)

    def test_promise(self):
        state, reasons = self.promise()
        self.assertEqual(state.promises[0].due, START + 600)
        self.assertEqual(reasons, [])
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
        state, reasons = adopt(state, plan(promises=items))
        self.assertEqual([p.due - START for p in state.promises], [1200, 1800, 2400])
        self.assertEqual(reasons, ["承諾已滿"])
        state, _ = self.promise()
        state = line.replied(state, START + 30, PROMISE)
        state, reasons = self.promise(state)
        self.assertEqual((len(state.promises), reasons), (1, ["承諾重複"]))

    def test_cancel_only_when_told(self):
        state, _ = self.promise()
        for status, kept in (("open", 1), (None, 1), ("cancelled", 0), ("done", 0)):
            with self.subTest(status):
                changed, _ = self.promise(state, id=1, status=status)
                self.assertEqual(len(changed.promises), kept)
        twice = plan(promises=[dict(id=1, status="done")] * 2)
        self.assertEqual(adopt(state, twice)[0].promises, ())
        self.assertEqual(adopt(state, plan())[0].promises, state.promises)
        quiet, _ = adopt(state, plan(quiet=True))
        self.assertEqual((quiet.since, quiet.promises), (None, state.promises))
        for _ in range(2):
            state, _ = line.fail(replace(state, planned=False))
        self.assertEqual(len(state.promises), 1)

    def test_no_beats_with_a_promise(self):
        item = dict(id=0, what="叫醒對方", quote=QUOTE, minutes=10)
        state, reasons = adopt(self.state, plan(beat(), promises=[item]))
        self.assertEqual((state.beats, state.since, reasons), ((), None, ["有承諾，不排拍"]))
        state = line.take(state, "life.promise_due", START + 600)
        state = line.spoke(state, START + 600, "起來。", "")
        self.assertEqual((line.pending(state), line.upcoming(state)), (None, None))

    def test_beat_past_bedtime_ends_the_line(self):
        night = datetime(2026, 12, 23, 22, 50).timestamp()
        for after, kept in ((599, True), (601, False)):
            with self.subTest(after=after):
                state = Line(since=night, planned=True, beats=(Beat(night + after, "看書"),))
                state, reason = line.tidy(state, night + 1, HOURS, skip=True)
                self.assertEqual((bool(state.beats), reason), (kept, "" if kept else "睡眠"))

    def test_bad_items_are_skipped(self):
        bad = [None, 3, "x", [], {}, dict(id="1"), dict(id=0, quote=5)]
        state, reasons = adopt(self.state, plan(None, 3, dict(slot="short"), promises=bad))
        self.assertEqual((state.promises, state.beats, state.since), ((), (), None))
        self.assertEqual((len(reasons), reasons[-1]), (11, "沒有可用的拍"))
        state, _ = adopt(self.state, plan(None, beat()))
        self.assertLessEqual(state.beats[0].due, START + 180)

    def test_asks_and_appointments(self):
        for text, asked in (
            ("好玩嗎？", True),
            ("好玩嗎。", True),
            ("好一點了沒", True),
            ("人呢。", True),
            ("你到底挑了沒有，別到最後又說隨便。", True),
            ("外面在下雨，你帶傘沒，別淋濕。", True),
            ("那你三個月都準備了些什麼，說來聽聽。", True),
            ("累在哪，說來聽聽。", True), ("明天幾點，要不要我陪你到出門。", True),
            ("你還要不要賴一下。", True), ("你倒是說啊，到底有沒有回。", True), ("水喝了就說，到底多痛。", True),
            ("我還沒，你先去。", False),
            ("這是什麼怪關卡。", False), ("他明天幾點來都行。", False), ("到底是小孩子。", False),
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
        for note in ("耳朵熱了一下，遊戲都按錯", "身子往你那側靠，布丁都忘了吃。", "其他的都不想管", "我裝沒注意到",
                     "吉他擱著沒彈", "字" * 40):
            self.assertEqual(line.note_reason(note, "書翻不下去"), "", note)
        for note, previous in (
            ("", ""),
            ("  ", ""),
            ("字" * 41, ""),
            ("第一行\n第二行", ""),
            ("露西亞看著你", ""),
            ("想讓對方靠過來", ""),
            ("他怎麼還不回", ""),
            ("她才沒有在等", ""),
            ("好想說「醒醒」", ""),
            ("好想說“醒醒”", ""),
            ("等時間到", ""),
            ("過了十分鐘", ""),
            ("一直 checking", ""),
            ("書翻不下去", "書翻不下去"),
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
        state, _ = adopt(self.state, plan(beat("a", note="b")))
        state = replace(state, promises=self.promise()[0].promises, dropped=("c",))
        data = json.loads(json.dumps(asdict(state)))
        self.assertEqual(store.parse_line(data), state)
        # 舊存檔的拍記的是離上一句幾秒，被中斷的存整拍，更舊的沒有那一欄。
        old = {**data, "dropped": [dict(after=45, do="c", note="d")],
               "beats": [dict(after=60, do="a", note="b"), dict(after=300.5, do="a", note="")]}
        parsed = store.parse_line(old)
        self.assertEqual([b.due for b in parsed.beats], [START + 60, START + 360.5])
        self.assertEqual((parsed.promises, parsed.dropped), (state.promises, ("c",)))
        del old["dropped"]
        self.assertEqual(store.parse_line(old).dropped, ())
        for key, value in dict(
            since="x", step=-1, thread=None, planned=1, beats=[{}], promises=[dict(a=1)],
            dropped=[3],
        ).items():
            with self.subTest(key), self.assertRaises((ValueError, TypeError)):
                store.parse_line({**data, key: value})

    def test_parse(self):
        good = dict(quiet=False, changes=[], thread="她在看书\n<b>", promises=[])
        good["beats"] = [beat("看书", note="书翻不下去")]
        parsed, tracks = organize.parse(json.dumps(good), [], [])
        self.assertEqual((parsed["thread"], tracks), ("她在看書 b", []))
        self.assertEqual((parsed["beats"][0]["do"], parsed["beats"][0]["note"]), ("看書", "書翻不下去"))
        for busy, kept in ((True, True), (False, False), (None, False), ("true", False)):
            self.assertIs(organize.parse(json.dumps({**good, "busy": busy}), [], [])[0]["busy"], kept)
        for changes in (
            dict(quiet=1),
            dict(beats=None),
            dict(beats=[dict(slot="short")]),
            dict(promises=None),
            dict(changes={}),
        ):
            with self.subTest(changes), self.assertRaises(ValueError):
                organize.parse(json.dumps({**good, **changes}), [], [])
        for quiet in (True, False):
            empty = json.dumps({**good, "quiet": quiet, "beats": []})
            parsed, _ = organize.parse(empty, [], [])
            self.assertEqual((parsed["quiet"], parsed["beats"]), (quiet, []))

    def test_request_never_has_old_notes(self):
        state, _ = self.promise(note="獨特旁白")
        state = replace(state, dropped=("原本的方向",))
        ask = organize.Ask(START, [(START, "嗨")], [], state, "看書", 0.82, (("對方", "嗨"), ("露西亞", "嗯。")))
        body = organize.request(ask)[1]["content"]
        self.assertNotIn("獨特", body)
        for text in (QUOTE, "原本的方向", '"互動意願": 0.82', "對方：嗨", "露西亞：嗯。"):
            self.assertIn(text, body)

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
    async def test_ends_then_contact(self):
        """V1：排幾拍就說幾拍，間隔都在所選時段，不再編排，說完由長聯絡接手。"""
        counts = set()
        for seed in range(12):
            with self.subTest(seed=seed), running() as run:
                rng = run.session.rng = random.Random(seed)
                slots = [rng.choice([*line.SLOTS]) for _ in range(seed % 4)]
                planner(run, lambda ask, slots=slots: plan(*(beat(slot=s) for s in slots)))
                run.now = start = datetime(2026, 12, 24, 8).timestamp()
                await run.session.handle("早")
                await run.until(start + 24 * 3600)
                names = [name for _, name, _ in run.auto]
                times = [at for at, name, _ in run.auto if name == "life.silence_due"]
                counts.add(len(times))
                self.assertEqual(names[: len(times) + 1], ["life.silence_due"] * len(times) + ["life.contact_due"])
                self.assertEqual((names.count("life.silence_due"), run.session.hook.calls), (seed % 4, 1))
                self.assertTrue(not times or spacing(times, start, slots))
                contact = run.auto[len(times)][0]
                self.assertTrue(3 * 3600 <= contact - start <= 12 * 3600)
                reasons = [r for _, r in run.session.decisions]
                self.assertEqual("編排選擇安靜" in reasons, not times)
        self.assertEqual(counts, {0, 1, 2, 3})

    async def test_single_long_beat(self):
        """12/31 晚上她說完一句就沒有下文：只排一拍時，也能隔 10～20 分鐘才說。"""
        with running() as run:
            planner(run, lambda ask: plan(beat(slot="long")))
            await run.session.handle("嗨")
            await run.until(START + 1300)
            self.assertEqual(len(run.auto), 1)
            self.assertTrue(600 <= run.auto[0][0] - START <= 1200)

    async def test_replay_of_a_real_day(self):
        """每則訊息都取消前一次的安排，最後一句之後仍最多三次。"""
        with running() as run:
            planner(run, lambda ask: plan(*[beat(slot="mid")] * 3))
            begin = run.now = datetime(2026, 12, 24, 10, 12).timestamp()
            for _, sent in TALK:
                await run.until(begin + sent)
                await run.session.handle("嗯嗯")
            start, count = run.now, len(run.auto)
            self.assertFalse(count)
            await run.until(start + 12 * 3600)
            times = [at for at, name, _ in run.auto if name == "life.silence_due"]
            self.assertTrue(spacing(times, start, ["mid"] * 3))
            self.assertEqual(run.auto[len(times)][1], "life.contact_due")

    async def test_restart_keeps_times(self):
        """V4：排好後重啟，到期時刻不變，也不重新編排。"""
        with running(beats=3) as run:
            await run.session.handle("嗨")
            times = await beats_due(run)
            for at in times:
                run.restart()
                self.assertEqual((await beats_due(run))[0], at)
                await run.until(at)
            self.assertEqual([at for at, _, _ in run.auto], times)
            self.assertEqual(run.session.hook.calls, 0)

    async def test_interrupted_beats_are_reviewed_once(self):
        """V6：被中斷的拍只給下一次編排看一次，沒被沿用就不會說。"""
        with running(beats=3) as run:
            asks = []

            def make(ask):
                asks.append(json.loads(organize.request(ask)[1]["content"])["原安排"])
                return plan(beat("說貓"), beat("說狗")) if len(asks) == 1 else plan()

            planner(run, make)
            await run.session.handle("嗨")
            await run.until((await beats_due(run))[0])
            for text in ("真的嗎", "然後呢"):
                await run.session.handle(text)
                await run.until(run.now + 1)
            await run.until(run.now + 3600)
            self.assertEqual(asks, [[], ["說狗"], []])
            self.assertEqual(len(spoken(run)), 1)

    async def test_waits_quietly_for_promise(self):
        with running(replies(PROMISE)) as run:
            await run.session.handle("想休息")
            await run.until(START + 7000)
            self.assertEqual([(at - START, name) for at, name, _ in run.auto], [(600, "life.promise_due")])
            shown = [t for t in run.printed if "💬" in t]
            self.assertTrue(shown[0].startswith("\n10 分鐘後 · 書早就闔上了，一直在看你\n"))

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

    async def test_first_failure_is_retried(self):
        with running() as run:
            organizer = run.session.hook.organize

            def once(ask):
                run.session.hook.organize = organizer
                raise TimeoutError

            run.session.hook.organize = once
            await run.session.handle("嗨")
            with self.assertLogs():
                await run.until(START + 25)
                times = await beats_due(run)
                await run.until(START + 3600)
            self.assertEqual([at for at, _, _ in run.auto], times)
            self.assertEqual((len(times), run.session.hook.calls), (1, 2))
            self.assertFalse(run.session.hook.pending)

    async def test_replies_know_the_situation(self):
        with running() as run:
            planner(run, lambda ask: plan(beat("說茶涼了", note="茶都忘了喝"), thread="露西亞在喝茶"))
            await run.session.handle("嗨")
            await run.until((await beats_due(run))[0])
            await run.session.handle("原來你也喝茶")
            thought = run.answers[-1][1]["thought"]
            self.assertIn("露西亞在喝茶；露西亞剛才：說茶涼了", thought)
            self.assertNotIn("茶都忘了喝", thought)

    async def test_note_never_reaches_memory(self):
        """V10：旁白只在畫面出現一次。"""
        unique = "獨一無二的筆轉了又轉"
        with running() as run:
            asks, prompts = [], []
            planner(
                run,
                lambda ask: asks.append(str(organize.request(ask)))
                or plan(beat("說筆", note=unique)),
            )
            stream = run.provider.stream

            def capture(messages, *args):
                prompts.append(str(messages))
                yield from stream(messages, *args)

            run.provider.stream = capture
            with self.assertLogs("agent.runtime.loop", "INFO") as logs:
                await run.session.handle("嗨")
                await run.until((await beats_due(run))[0])
                await run.session.handle("你在幹嘛")
                run.session.show_history = lambda s: run.printed.append(
                    str(s["conversation_history"])
                )
                planner(run, lambda ask: asks.append(str(organize.request(ask))) or plan(beat("說筆")))
                await run.until(run.now + 400)
                await run.session.handle("hist")
            self.assertEqual(sum(t.count(unique) for t in run.printed), 1)
            saved = history_store.HISTORY_PATH.read_text(encoding="utf8")
            for text in (saved, *asks, *prompts, *logs.output):
                self.assertNotIn(unique, text)
            self.assertEqual(len(asks), 2)

    async def test_note_time_and_fallback(self):
        """V7：顯示實際經過時間；不合格只剩時間，不補隨機活動；沒有台詞就沒有旁白。"""

        def say(messages):
            if messages[-1]["content"].startswith(MARK):
                if len(run.lines) == 1:
                    run.now += 40
                return "露西亞壞掉了" if len(run.lines) == 2 else None
            return None

        with running(say, beats=3) as run:
            notes = ("這頁看了三遍", "茶都忘了喝", "對方睡著了")
            planner(run, lambda ask: plan(*(beat(note=note) for note in notes)))
            await run.session.handle("嗨")
            self.assertNotIn("·", run.printed[-1])
            first, _, third = await beats_due(run)
            await run.until(START + 3600)
            notes = [t.split("\n")[1] for t in run.printed if "💬" in t]
            # 第一拍備稿用了 40 秒，晚了 30 秒說出口；第二拍被擋，時間接著上一則看得到的訊息算。
            self.assertEqual(notes, [line.elapsed(first + 30 - START) + " · 這頁看了三遍", line.elapsed(third - first - 30)])
            self.assertNotIn("露西亞正在", "".join(run.printed))
            self.assertIn("旁白退回：用詞不符", [r for _, r in run.session.decisions])

    async def test_message_while_planning_keeps_her_words(self):
        """編排被新訊息取消後，上一句的承諾仍由下一次編排抓到。"""
        with running(lambda m: PROMISE if m[-1]["content"].startswith("累") else None) as run:
            await run.session.handle("累")
            await interrupt(run, "organizing", "好", 700)
            self.assertIn(START + 600, [m["at"] for m in spoken(run)])


class Week(unittest.TestCase):
    def test_random_week(self):
        """V2：七天隨機事件，20 組種子。不開 asyncio 除錯模式、內容沒變不重寫存檔，控制在一分鐘內。"""
        saved, self.kept, self.missed, self.most = {}, 0, 0, 0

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
        self.assertEqual(self.most, 3)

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
            beats = [beat(slot=rng.choice([*line.SLOTS])) for _ in range(rng.randint(0, 4))]
            return (
                plan(*beats, quiet=quiet, promises=promises),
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
                    for last, item in itertools.pairwise(session.line.beats):
                        low, high = line.SLOTS[item.slot]
                        self.assertTrue(low <= item.due - last.due <= high)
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
                        coming = line.upcoming(run.session.line)
                        await run.session.prepare()
                        watch()
                        if sent := await run.session.deliver():
                            self.assertTrue(on)
                            self.assertFalse(life.sleeping(run.now, *HOURS))
                            trace.append((run.now, *sent))
                            if sent[0] == "life.promise_due":
                                kept.append(speaking[0].quote)
                                self.assertLess(run.now - speaking[0].due, line.LATE + 1)
                            if sent[0] == "life.silence_due":
                                self.assertTrue(0 <= run.now - coming[1] <= line.OVERDUE)
                                self.most = max(self.most, run.session.line.step)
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
