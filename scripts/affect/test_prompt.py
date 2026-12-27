"""V6 觸發對的內容：直接指定六欄，比對寫死的預期（情緒卡、級別、語氣、意願、temperature、句數）。"""
from __future__ import annotations

import unittest
from dataclasses import replace

from long_script import FIELD_ORDER

from agent.affect.engine import AffectState, initial_state
from agent.affect.expression import CLEAR, HIGH, LOW, MIDDLE, STRONG, express
from agent.affect.params import FIELDS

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


if __name__ == "__main__":
    unittest.main()
