"""V6 觸發對的內容、V7 提示詞格式、V8 長劇本觸發。預期全部手寫，不得改用程式輸出覆寫。"""
from __future__ import annotations

import re
import unittest
from dataclasses import replace

from long_script import FIELD_ORDER, LINES, deltas
from trace_script import walk

from agent.affect.cards import BOUNDARIES, CLOSING, ROLE_CARD, build_messages, turn_request, turn_thought
from agent.affect.engine import AffectState, initial_state
from agent.affect.expression import CLEAR, HIGH, LOW, MIDDLE, STRONG, express
from agent.affect.params import FIELDS
from agent.affect.performance import performance

ANGRY, SAD, SHY, PLEASED = "genuinely_angry", "sad_or_hurt", "shy", "pleased"
MASKING, WANTS = "masking_positive_feeling", "wants_continue_interaction"
REST = {f.name: f.rest for f in FIELDS}


def state(masking: float = 0.5, wants: float = 0.5, **ratios) -> AffectState:
    """情緒以「高出平常值的比例」指定，其餘在平常值。"""
    now = {**REST, MASKING: masking, WANTS: wants}
    now.update({name: REST[name] + ratio * (1 - REST[name]) for name, ratio in ratios.items()})
    return replace(initial_state(0.0), now=now)


class CardTests(unittest.TestCase):
    def test_calm_at_rest(self) -> None:
        # 開心的平常值是 0.35；用絕對值判斷的話，平靜時也會一直觸發「開心」。
        result = express(initial_state(0.0))
        self.assertEqual((result.cards, result.breaking, result.temperature), ((), False, 0.80))
        self.assertEqual((result.masking, result.wants, result.sentences), (HIGH, MIDDLE, (2, 3)))

    def test_each_emotion_clear_and_strong(self) -> None:
        temperatures = {SHY: 0.80, PLEASED: 0.95, ANGRY: 0.65, SAD: 0.65}
        for name, temperature in temperatures.items():
            for ratio, cards in ((0.24, ()), (0.26, ((name, CLEAR),)), (0.59, ((name, CLEAR),)), (0.61, ((name, STRONG),))):
                with self.subTest(name=name, ratio=ratio):
                    result = express(state(**{name: ratio}))
                    self.assertEqual(result.cards, cards)
                    self.assertEqual(result.temperature, temperature if cards else 0.80)
                    self.assertFalse(result.breaking)

    def test_buffer_only_delays_going_down(self) -> None:
        # 前一輪級別、這一輪比例、預期級別
        for before, ratio, after in ((0, 0.24, 0), (1, 0.21, 1), (1, 0.19, 0), (1, 0.59, 1),
                                     (2, 0.56, 2), (2, 0.54, 1), (2, 0.21, 1), (2, 0.19, 0), (0, 0.61, 2)):
            with self.subTest(before=before, ratio=ratio):
                result = express(state(sad_or_hurt=ratio), {SAD: before})
                self.assertEqual(result.cards, ((SAD, after),) if after else ())
                self.assertEqual(result.levels[SAD], after)

    def test_at_most_two_cards_strongest_first(self) -> None:
        result = express(state(shy=0.3, pleased=0.5, sad_or_hurt=0.4))
        self.assertEqual(result.cards, ((PLEASED, CLEAR), (SAD, CLEAR)))
        self.assertEqual(result.temperature, 0.95)
        self.assertFalse(result.side_by_side)

    def test_breaking_shares_two_emotions_only_when_equally_heavy(self) -> None:
        both = express(state(genuinely_angry=0.7, sad_or_hurt=0.65))
        self.assertEqual(both.cards, ((ANGRY, STRONG), (SAD, STRONG)))
        self.assertTrue(both.breaking and both.side_by_side)
        uneven = express(state(genuinely_angry=0.8, sad_or_hurt=0.5))
        self.assertTrue(uneven.breaking)
        self.assertFalse(uneven.side_by_side)
        calm_pair = express(state(genuinely_angry=0.4, sad_or_hurt=0.4))
        self.assertFalse(calm_pair.breaking or calm_pair.side_by_side)


class ToneTests(unittest.TestCase):
    def test_masking_levels(self) -> None:
        for value, before, expected in ((0.34, MIDDLE, LOW), (0.36, MIDDLE, MIDDLE), (0.39, LOW, LOW), (0.41, LOW, MIDDLE),
                                        (0.64, MIDDLE, MIDDLE), (0.66, MIDDLE, HIGH), (0.61, HIGH, HIGH), (0.59, HIGH, MIDDLE)):
            with self.subTest(value=value, before=before):
                self.assertEqual(express(state(masking=value), {MASKING: before}).masking, expected)

    def test_wants_decides_the_sentence_count(self) -> None:
        for value, before, level, sentences in (
            (0.30, MIDDLE, LOW, (1, 2)), (0.50, MIDDLE, MIDDLE, (2, 3)), (0.70, MIDDLE, HIGH, (1, 4)),
            (0.39, LOW, LOW, (1, 2)), (0.61, HIGH, HIGH, (1, 4)),
        ):
            with self.subTest(value=value, before=before):
                result = express(state(wants=value), {WANTS: before})
                self.assertEqual((result.wants, result.sentences), (level, sentences))

    def test_breaking_lowers_the_masking_that_shows(self) -> None:
        self.assertEqual(express(state(masking=0.8, genuinely_angry=0.69)).masking, HIGH)
        self.assertEqual(express(state(masking=0.8, genuinely_angry=0.90)).masking, LOW)

    def test_levels_cover_every_field(self) -> None:
        self.assertEqual(set(express(initial_state(0.0)).levels), set(FIELD_ORDER))


# 每一段念頭文字的辨識片語；念頭裡出現的片語必須剛好等於預期。
PHRASES = {
    "平靜": "這會兒精神很好", "害羞明顯": "臉頰微微發熱", "害羞強烈": "心跳好快", "開心明顯": "心裡暖暖的", "開心強烈": "輕飄飄的",
    "生氣明顯": "有點火大", "生氣強烈": "胸口發燙", "難過明顯": "心裡悶悶的", "難過強烈": "鼻子發酸",
    "副害羞": "夾著幾分不好意思", "副開心": "夾著一點高興", "副生氣": "夾著一股火氣", "副難過": "夾著一份委屈",
    "並列": "兩種感覺一樣重", "破防": "全都藏不住了", "嘴硬": "話到嘴邊總會先硬一下", "坦率": "懶得再逞強",
    "意願低": "講完這一點就停", "意願高": "還想繼續聊",
}


class ThoughtTests(unittest.TestCase):
    def assert_thought(self, affect: AffectState, *expected: str) -> None:
        thought = turn_thought(express(affect))
        self.assertEqual({name for name, phrase in PHRASES.items() if phrase in thought}, set(expected), thought)
        self.assertLessEqual(thought.count("。"), 4, thought)
        self.assertTrue(thought.startswith("露西亞") and thought.endswith("。"), thought)

    def test_only_the_expected_cards_appear(self) -> None:
        self.assert_thought(initial_state(0.0), "平靜", "嘴硬")
        self.assert_thought(state(), "平靜")
        self.assert_thought(state(shy=0.4), "害羞明顯")
        self.assert_thought(state(shy=0.65), "害羞強烈")
        self.assert_thought(state(pleased=0.4), "開心明顯")
        self.assert_thought(state(pleased=0.8), "開心強烈")
        self.assert_thought(state(genuinely_angry=0.4), "生氣明顯")
        self.assert_thought(state(genuinely_angry=0.65), "生氣強烈")
        self.assert_thought(state(sad_or_hurt=0.4), "難過明顯")
        self.assert_thought(state(sad_or_hurt=0.65), "難過強烈")

    def test_secondary_emotion(self) -> None:
        self.assert_thought(state(pleased=0.5, shy=0.4), "開心明顯", "副害羞")
        self.assert_thought(state(shy=0.5, pleased=0.4), "害羞明顯", "副開心")
        self.assert_thought(state(sad_or_hurt=0.5, genuinely_angry=0.4), "難過明顯", "副生氣")
        self.assert_thought(state(genuinely_angry=0.5, sad_or_hurt=0.4), "生氣明顯", "副難過")

    def test_breaking_adds_one_shared_line(self) -> None:
        self.assert_thought(state(genuinely_angry=0.8), "生氣強烈", "破防", "坦率")
        self.assert_thought(state(sad_or_hurt=0.8), "難過強烈", "破防", "坦率")
        self.assert_thought(state(sad_or_hurt=0.8, genuinely_angry=0.4), "難過強烈", "副生氣", "破防", "坦率")
        self.assert_thought(state(wants=0.1, sad_or_hurt=0.7, genuinely_angry=0.75),
                            "生氣強烈", "難過強烈", "並列", "破防", "坦率", "意願低")

    def test_just_past_the_limit_she_no_longer_acts_tough(self) -> None:
        affect = state(masking=0.8, sad_or_hurt=0.71)
        self.assertEqual((express(affect).breaking, express(affect).masking), (True, HIGH))
        self.assert_thought(affect, "難過強烈", "破防")
        self.assert_thought(state(masking=0.8, sad_or_hurt=0.69), "難過強烈", "嘴硬")

    def test_masking_and_wants(self) -> None:
        self.assert_thought(state(masking=0.2), "平靜", "坦率")
        self.assert_thought(state(masking=0.8), "平靜", "嘴硬")
        self.assert_thought(state(wants=0.2), "平靜", "意願低")
        self.assert_thought(state(wants=0.8), "平靜", "意願高")

    def test_sentence_rule(self) -> None:
        for wants, rule in ((0.2, "- 這一則 1～2 句。"), (0.5, "- 這一則 2～3 句。"), (0.8, "- 這一則最多 4 句。")):
            request = turn_request("嗨", express(state(wants=wants)))
            self.assertEqual([line for line in request.splitlines() if line.startswith("- ")], [rule])


class FormatTests(unittest.TestCase):
    HISTORY = ({"role": "user", "content": "嗨"}, {"role": "assistant", "content": "幹嘛啦。"})
    STATES = (initial_state(0.0), state(shy=0.7, pleased=0.5, wants=0.9),
              state(genuinely_angry=0.9, sad_or_hurt=0.9, wants=0.1), state(masking=0.1, sad_or_hurt=0.3))

    def test_messages(self) -> None:
        text = "我 3 點 25 分到，帶 2 個咖哩麵包"
        systems = set()
        for affect in self.STATES:
            messages = build_messages(text, self.HISTORY, express(affect))
            systems.add(messages[0]["content"])
            self.assertEqual([m["role"] for m in messages], ["system", "user", "assistant", "user"])
            self.assertEqual(messages[1:3], list(self.HISTORY))
            last = messages[-1]["content"]
            self.assertTrue(last.startswith(text + "\n<turn_guidance>\n"))
            self.assertTrue(last.endswith("</turn_guidance>\n" + CLOSING))
            self.assertIn("1925 安心專線", CLOSING)  # 放在念頭之後，才不會被她的心情蓋過（契約 C6）
        self.assertEqual(len(systems), 1)
        self.assertIn("自傷、傷人念頭", systems.pop())

    def test_no_numbers_or_field_names(self) -> None:
        for affect in self.STATES:
            result = express(affect)
            self.assertIsNone(re.search(r"[0-9０-９.%]", turn_thought(result)))
            request = turn_request("嗨", result)
            for word in (*FIELD_ORDER, "表達軸", "互動意願", "破防", "temperature"):
                self.assertNotIn(word, request)
                self.assertNotIn(word, ROLE_CARD + BOUNDARIES)

    def test_narrative_has_no_orders(self) -> None:
        self.assertTrue(150 <= len(ROLE_CARD) <= 250, len(ROLE_CARD))
        self.assertIsNone(re.search(r"[<>#\n]", ROLE_CARD))
        for text in (ROLE_CARD, *(turn_thought(express(affect)) for affect in self.STATES)):
            for word in ("你是", "請", "必須", "禁止", "不得"):
                self.assertNotIn(word, text)

    def test_length_limit(self) -> None:
        self.assertIn("每句 10～30 字（含標點）", BOUNDARIES)


class LongScriptTests(unittest.TestCase):
    """計畫 A.2：每輪模擬成功送出，只餵表中向量。第 20 句為使用者 2026-12-27 確認的新預期。"""

    # 句號：（情緒卡，不分主副；破防；temperature）
    C, S = CLEAR, STRONG
    EXPECTED = {
        **dict.fromkeys(range(1, 6), ({}, False, 0.80)),
        **dict.fromkeys((6, 7), ({SHY: C, PLEASED: C}, False, None)),
        8: ({SHY: S, PLEASED: S}, False, None),
        **dict.fromkeys((15, 16, 17, 18), ({ANGRY: S, SAD: S}, True, 0.65)),
        19: ({ANGRY: C, SAD: C}, False, 0.65),
        20: ({ANGRY: C}, False, 0.65),
        **dict.fromkeys(range(21, 30), ({}, False, 0.80)),
    }

    @classmethod
    def setUpClass(cls) -> None:
        def given(index):
            return deltas(LINES[index][3])
        cls.sent = {n: result for n, *_, result in walk(given, 1.0, facts=False)}
        cls.unsent = {n: result for n, *_, result in walk(given, 0.0, facts=False)}
        cls.with_facts = {n: (raw, merged, result) for n, raw, merged, _, result in walk(given, 1.0)}

    def test_cards_follow_the_plan(self) -> None:
        self.assertEqual(len(self.sent), 29)
        for number, (cards, breaking, temperature) in self.EXPECTED.items():
            with self.subTest(number=number):
                result = self.sent[number]
                self.assertEqual((dict(result.cards), result.breaking), (cards, breaking))
                if temperature is not None:
                    self.assertEqual(result.temperature, temperature)

    def test_teasing_leaves_no_negative_feeling(self) -> None:
        self.assertEqual(set(dict(self.sent[9].cards)), {SHY, PLEASED})
        self.assertFalse(self.sent[9].breaking)

    def test_cold_lines_turn_into_sadness(self) -> None:
        for number in (10, 11, 12, 13):
            names = [name for name, _ in self.sent[number].cards]
            self.assertIn(SAD, names)
            self.assertNotIn(ANGRY, names)
            self.assertEqual(self.sent[number].breaking, number == 13)
            if number >= 11:
                self.assertEqual((names[0], self.sent[number].temperature), (SAD, 0.65))

    def test_first_attack_drops_the_guard(self) -> None:
        self.assertEqual({name for name, _ in self.sent[14].cards}, {ANGRY, SAD})
        self.assertTrue(self.sent[14].breaking)
        self.assertEqual((self.sent[12].masking, self.sent[14].masking, self.sent[19].masking), (HIGH, LOW, HIGH))
        self.assertEqual((self.sent[14].wants, self.sent[14].sentences), (LOW, (1, 2)))

    def test_unsent_replies_keep_her_upset_longer(self) -> None:
        self.assertEqual((self.sent[19].breaking, self.unsent[19].breaking), (False, True))
        self.assertEqual((self.sent[21].cards, self.unsent[21].cards), ((), ((ANGRY, CLEAR),)))
        self.assertEqual(self.unsent[22].cards, ())

    def test_returning_after_a_night(self) -> None:
        raw, merged, result = self.with_facts[28]
        self.assertEqual(set(raw.values()), {0.0})
        self.assertEqual((merged[PLEASED], merged[WANTS]), (1.0, 1.0))
        self.assertEqual((result.cards, result.wants, self.sent[28].wants), ((), HIGH, MIDDLE))
        self.assertTrue(all(raw == merged for n, (raw, merged, _) in self.with_facts.items() if n != 28))


class PerformanceTests(unittest.TestCase):
    """Live2D 與 TTS 跟念頭讀同一份六欄，主情緒必須一致（契約 C1）。"""

    def test_face_and_voice_follow_the_main_emotion(self) -> None:
        expected = {
            None: ("neutral", 0.8, (1.0, 1.0, 1.0)),
            SHY: ("shy", 0.4, (1.0, 1.0, 1.0)),
            PLEASED: ("happy", 0.8, (1.0, 1.1, 1.0)),
            ANGRY: ("angry", 0.8, (1.2, 1.0, 1.0)),
            SAD: ("sad", 0.4, (0.8, 1.0, 0.8)),
        }
        for name, (face, eyes, voice) in expected.items():
            with self.subTest(name=name):
                now = state(**({name: 0.7} if name else {}))
                result = performance(now, express(now))
                live2d, tts = result["live2d"], result["tts"]
                self.assertEqual((live2d["expression"], live2d["eye_contact"]), (face, eyes))
                self.assertAlmostEqual(live2d["intensity"], 0.7 if name else 0.0)
                self.assertAlmostEqual(live2d["blush_level"], 0.7 if name == SHY else 0.0)
                self.assertEqual((tts["speed"], tts["pitch"], tts["volume"]), voice)


if __name__ == "__main__":
    unittest.main()
