"""V1 情緒引擎：累積、消退、壓低、破防與 180 秒恢復上限。純計算，時間全部由測試傳入。"""
from __future__ import annotations

import json
import random
import unittest
from dataclasses import asdict, replace

from long_script import ATTACK, COMFORT, FIELD_ORDER, HEAVIEST, NOTHING, deltas

from agent.affect import engine
from agent.affect.engine import (
    AffectState, advance, breaking_emotions, excess, initial_state, loads, merge_deltas, overflow, return_deltas,
    stimulate, talk_deltas, total_load, vent,
)
from agent.affect.params import BREAK_LOAD, FIELDS, FieldSpec

ANGRY, SAD, SHY, PLEASED = "genuinely_angry", "sad_or_hurt", "shy", "pleased"
GAP = 20.0
OLD_FIELDS = tuple(replace(f, half_life={ANGRY: 180, SAD: 300}.get(f.name, f.half_life)) for f in FIELDS)


def talk(vectors, state=None, gap=GAP, delivered=1.0, fields=FIELDS) -> AffectState:
    """每 gap 秒收到一句，收到後立刻回覆並送出 delivered 比例。"""
    state = state or initial_state(-gap, fields)
    for vector in vectors:
        state = vent(stimulate(state, deltas(vector), state.at + gap, fields), delivered, fields)
    return state


def feel(vectors, state=None, gap=GAP, fields=FIELDS) -> AffectState:
    """同 talk，但停在最後一句收到之後、回覆之前。"""
    state = talk(vectors[:-1], state, gap, fields=fields)
    return stimulate(state, deltas(vectors[-1]), max(state.at, -gap) + gap, fields)


def restart(state: AffectState) -> AffectState:
    return AffectState(**json.loads(json.dumps(asdict(state))))


def at_level(**values) -> AffectState:
    state = initial_state(0.0)
    return replace(state, now={**state.now, **values})


class DecayTests(unittest.TestCase):
    def assertClose(self, a: AffectState, b: AffectState) -> None:
        for name in FIELD_ORDER:
            self.assertAlmostEqual(a.now[name], b.now[name], delta=1e-6)
            self.assertAlmostEqual(a.base[name], b.base[name], delta=1e-6)

    def test_field_order_matches_the_contract(self) -> None:
        self.assertEqual(tuple(f.name for f in FIELDS), FIELD_ORDER)

    def test_many_small_updates_equal_one(self) -> None:
        start = talk([HEAVIEST] * 3)
        for seconds in (1.0, 180.0, 3600.0, 12 * 3600.0):
            state = start
            for i in range(1, 501):
                state = advance(state, start.at + seconds * i / 500)
            self.assertClose(state, advance(start, start.at + seconds))

    def test_restart_equals_continuing(self) -> None:
        start = talk([ATTACK] * 3)
        self.assertClose(advance(restart(start), start.at + 12 * 3600), advance(start, start.at + 12 * 3600))

    def test_clock_going_backwards_changes_nothing(self) -> None:
        state = talk([ATTACK])
        self.assertEqual(advance(state, state.at - 100), state)

    def test_half_life(self) -> None:
        state = advance(at_level(genuinely_angry=0.8), 120.0)
        self.assertAlmostEqual(state.now[ANGRY], 0.4)

    def test_negative_feelings_fade_after_the_last_push(self) -> None:
        for vector in (ATTACK, HEAVIEST):
            for count in (3, 200):
                for delivered in (0.0, 1.0):
                    state = talk([vector] * count, delivered=delivered)
                    self.assertLess(advance(state, state.at + 600).now[ANGRY], 0.25)
                    self.assertLess(advance(state, state.at + 1200).now[SAD], 0.25)

    def test_flat_talk_does_not_drift(self) -> None:
        rng = random.Random(1)
        state = talk([[rng.uniform(-0.29, 0.29) for _ in FIELD_ORDER] for _ in range(300)])
        for f in FIELDS:
            self.assertAlmostEqual(state.now[f.name], f.rest, delta=0.02)


class StimulusTests(unittest.TestCase):
    def test_values_stay_in_range(self) -> None:
        rng = random.Random(0)
        for _ in range(500):
            state = initial_state(0.0)
            for _ in range(20):
                vector = [rng.uniform(-2, 3) for _ in FIELD_ORDER]
                state = vent(stimulate(state, deltas(vector), state.at + rng.choice((0, 1, 30, 4000))), rng.random())
                for f in FIELDS:
                    self.assertTrue(0.0 <= state.now[f.name] <= 1.0, (f.name, state))
                    self.assertTrue(f.base_min <= state.base[f.name] <= f.base_max, (f.name, state))

    def test_plan_example_of_lowering_anger(self) -> None:
        for delta, expected in ((-1.0, 0.656), (-2.0, 0.52)):
            state = stimulate(at_level(genuinely_angry=0.8), {ANGRY: delta}, 0.0)
            self.assertAlmostEqual(state.now[ANGRY], expected)

    def test_noise_is_ignored_and_does_not_restart_recovery(self) -> None:
        state = talk([ATTACK] * 3)
        quiet = advance(state, state.at + 60)
        chatty = talk([[0.29] * 6, [-0.29] * 6, [0.29] * 6], replace(state, can_vent=False), delivered=0)
        for name in FIELD_ORDER:
            self.assertAlmostEqual(chatty.now[name], quiet.now[name], delta=1e-9)

    def test_every_suppression_in_the_contract(self) -> None:
        # 契約 4.1「上升時壓低」逐條；沒列的組合不得被影響。
        contract = {SHY: {ANGRY}, PLEASED: {ANGRY, SAD}, ANGRY: {SHY, PLEASED}, SAD: {PLEASED},
                    "masking_positive_feeling": set(), "wants_continue_interaction": set()}
        for source, targets in contract.items():
            before = at_level(shy=0.5, pleased=0.5, genuinely_angry=0.5, sad_or_hurt=0.5)
            after = stimulate(before, {source: 3.0}, 0.0)
            rise = after.now[source] - before.now[source]
            self.assertGreater(rise, 0)
            for name in set(FIELD_ORDER) - {source}:
                expected = before.now[name] * (1 - 0.5 * rise if name in targets else 1)
                self.assertAlmostEqual(after.now[name], expected, msg=f"{source} → {name}")

    def test_no_instant_making_up(self) -> None:
        praised = talk([(2, 2, 0, 0, 1, 1)] * 3)
        self.assertGreater(praised.now[PLEASED], 0.7)
        state = talk([COMFORT] * 2, talk([ATTACK] * 3, praised))
        self.assertLessEqual(state.now[PLEASED], 0.35)

    def test_warmth_after_attacks_barely_lifts_pleased(self) -> None:
        # 只看正面折扣：負面還高時，同一句示好帶來的上升要小很多。平靜時的最高負面是難過的平常值 0.05。
        calm = stimulate(initial_state(0.0), {PLEASED: 2.0}, 0.0).now[PLEASED] - 0.35
        hurt = at_level(genuinely_angry=0.7)
        lifted = stimulate(hurt, {PLEASED: 2.0}, 0.0).now[PLEASED] - 0.35
        self.assertAlmostEqual(lifted / calm, 0.3 ** 2 / 0.95 ** 2)

    def test_merge_limits_and_return_fact(self) -> None:
        self.assertEqual(return_deltas(3 * 3600 - 1), {})
        merged = merge_deltas({PLEASED: 2.5, SAD: -1.0}, return_deltas(3 * 3600))
        self.assertEqual(merged, {PLEASED: 3.0, SAD: -1.0, "wants_continue_interaction": 1.0})


class TalkTests(unittest.TestCase):
    """可觀測事實：本段聊得越久，互動意願越高；其他五欄不受影響。"""

    WANTS = "wants_continue_interaction"

    def test_grows_then_stops(self) -> None:
        self.assertEqual([talk_deltas(n)[self.WANTS] for n in (0, 9, 18)], [0.0, 0.5, 0.5])
        self.assertAlmostEqual(talk_deltas(3)[self.WANTS], 0.5 / 3)
        self.assertEqual(set(talk_deltas(5)), {self.WANTS})

    def test_longer_talk_is_never_less_willing(self) -> None:
        rng = random.Random(3)
        for _ in range(200):
            state = at_level(wants_continue_interaction=rng.random(), genuinely_angry=rng.random())
            raw = {name: rng.uniform(-2, 3) for name in FIELD_ORDER}
            plain = stimulate(state, merge_deltas(raw), 1.0)
            last = 0.0
            for turns in range(12):
                after = stimulate(state, merge_deltas(raw, talk_deltas(turns)), 1.0)
                self.assertGreaterEqual(after.now[self.WANTS], last)
                last = after.now[self.WANTS]
                for name in set(FIELD_ORDER) - {self.WANTS}:
                    self.assertEqual((after.now[name], after.base[name]), (plain.now[name], plain.base[name]))
            self.assertEqual(stimulate(state, merge_deltas(raw, talk_deltas(0)), 1.0), plain)


class BreakdownTests(unittest.TestCase):
    def test_heaviest_attack_breaks_on_the_second_sentence(self) -> None:
        self.assertEqual(overflow(feel([HEAVIEST])), 0.0)
        self.assertGreater(overflow(feel([HEAVIEST] * 2)), 0.0)

    def test_composition_follows_the_input(self) -> None:
        cases = (((0, -1, 2, 0, 0, -1), {ANGRY}), ((0, -1, 0, 2, 0, -1), {SAD}),
                 ((0, -1, 2, 2, 0, -1), {ANGRY, SAD}), ((2, 1, 0, 0, 1, 1), {SHY}))
        for vector, expected in cases:
            state, count = initial_state(-GAP), 0
            while not overflow(state):
                count += 1
                self.assertLessEqual(count, 8, vector)
                state = stimulate(vent(state, 1.0), deltas(vector), state.at + GAP)
            self.assertGreaterEqual(count, 2, vector)
            self.assertEqual(set(breaking_emotions(state)), expected, vector)

    def test_pleased_alone_never_breaks(self) -> None:
        self.assertEqual(overflow(talk([(0, 3, 0, 0, 0, 0)] * 50, delivered=0)), 0.0)

    def test_comfort_or_flat_talk_leaves_within_two_sentences(self) -> None:
        for after in (COMFORT, NOTHING):
            state = talk([HEAVIEST] * 3)
            self.assertEqual(overflow(feel([after] * 2, state)), 0.0, after)

    def test_continued_attacks_keep_her_broken(self) -> None:
        state = talk([HEAVIEST] * 2)
        for _ in range(100):
            state = stimulate(state, deltas(HEAVIEST), state.at + GAP)
            self.assertGreater(overflow(state), 0.0)
            state = vent(state, 1.0)

    def test_flat_noise_never_breaks(self) -> None:
        rng = random.Random(2)
        state = initial_state(0.0)
        for _ in range(3000):
            state = stimulate(state, {name: rng.gauss(0, 0.4) for name in FIELD_ORDER}, state.at + GAP)
            self.assertEqual(overflow(state), 0.0)


class VentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.broken = feel([HEAVIEST] * 3)
        self.assertEqual(overflow(self.broken), 1.0)

    def test_unsent_reply_does_not_vent(self) -> None:
        self.assertEqual(vent(self.broken, 0.0), self.broken)

    def test_sent_reply_moves_the_breaking_emotions_toward_rest(self) -> None:
        after = vent(self.broken, 1.0)
        for f in FIELDS:
            gap, left = self.broken.now[f.name] - f.rest, after.now[f.name] - f.rest
            self.assertAlmostEqual(left, gap * (0.7 if f.name in (ANGRY, SAD) else 1.0), msg=f.name)

    def test_partial_reply_vents_in_proportion(self) -> None:
        full, half = (self.broken.now[ANGRY] - vent(self.broken, d).now[ANGRY] for d in (1.0, 0.5))
        self.assertAlmostEqual(half, full / 2)

    def test_only_once_per_sentence(self) -> None:
        once = vent(self.broken, 0.2)
        self.assertEqual(vent(once, 1.0), once)
        self.assertTrue(stimulate(once, {}, once.at).can_vent)

    def test_no_venting_without_a_breakdown(self) -> None:
        state = feel([ATTACK])
        self.assertEqual(vent(state, 1.0).now, state.now)


class RecoveryLimitTests(unittest.TestCase):
    """契約 A5：最後一次推高負荷後第 180 秒必須離開破防，之後不反彈。"""

    LIMIT = 180.0

    def starts(self, delivered: float, fields=FIELDS) -> dict[str, AffectState]:
        extreme = AffectState({f.name: 1.0 for f in fields}, {f.name: f.base_max for f in fields}, 0.0, True)
        return {
            "極值": extreme,
            "三次最重攻擊": talk([HEAVIEST] * 3, delivered=delivered, fields=fields),
            "長時間累積": talk([HEAVIEST] * 120, delivered=delivered, fields=fields),
        }

    def test_leaves_within_the_limit(self) -> None:
        # 各種後續：沉默、每 10 秒一句低刺激、每 30 秒一句安慰。
        after = {"沉默": None, "低刺激": (10.0, [0.29] * 6), "安慰": (30.0, COMFORT)}
        for delivered in (1.0, 0.5, 0.0):
            for start_name, start in self.starts(delivered).items():
                for after_name, plan in after.items():
                    for reload in (False, True):
                        with self.subTest(delivered=delivered, start=start_name, after=after_name, reload=reload):
                            self.assert_recovers(start, plan, delivered, reload)

    def assert_recovers(self, start, plan, delivered, reload) -> None:
        state, left = start, False
        for second in range(1, 601):
            if plan and second % plan[0] == 0:
                state = vent(stimulate(state, deltas(plan[1]), start.at + second), delivered)
            else:
                state = advance(state, start.at + second)
            if reload and second == 90:
                state = restart(state)
            broken = total_load(state) > BREAK_LOAD
            self.assertFalse(left and broken, f"第 {second} 秒反彈")
            left = left or not broken
            if second >= self.LIMIT:
                self.assertFalse(broken, f"第 {second} 秒還在破防")

    def test_restart_after_the_limit_counts_the_elapsed_time(self) -> None:
        for start in self.starts(0.0).values():
            self.assertEqual(overflow(advance(restart(start), start.at + self.LIMIT)), 0.0)

    def test_old_half_lives_would_miss_the_limit(self) -> None:
        start = self.starts(0.0, OLD_FIELDS)["三次最重攻擊"]
        self.assertGreater(overflow(advance(start, start.at + self.LIMIT, OLD_FIELDS), OLD_FIELDS), 0.0)


class GeneralisationTests(unittest.TestCase):
    def test_a_new_emotion_only_needs_a_table_row(self) -> None:
        fields = (*FIELDS, FieldSpec("embarrassed", 0.1, 100, 0.0, 0.2, 1.0, -1, ("pleased",)))
        state = initial_state(0.0, fields)
        for _ in range(8):
            state = stimulate(state, {"embarrassed": 2.0}, state.at + GAP, fields)
        self.assertEqual(breaking_emotions(state, fields), ["embarrassed"])
        self.assertLess(state.now[PLEASED], 0.35)
        vented = vent(state, 1.0, fields)
        self.assertLess(vented.now["embarrassed"], state.now["embarrassed"])
        later = advance(state, state.at + 180, fields)
        self.assertEqual(overflow(later, fields), 0.0)
        self.assertLess(excess(later, fields[-1]), loads(state, fields)["embarrassed"])

    def test_engine_names_no_emotion(self) -> None:
        with open(engine.__file__, encoding="utf-8") as f:
            source = f.read()
        for name in FIELD_ORDER:
            self.assertNotIn(name, source)


if __name__ == "__main__":
    unittest.main()
