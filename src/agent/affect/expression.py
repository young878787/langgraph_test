"""由六欄決定這一輪的表達：哪幾張情緒卡、語氣與意願高低、temperature、句數。純計算，不含卡片文字。

設計見 docs/plans/completed/2026-12-24-rushia-six-field-emotion.md 第 1.3 節。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from agent.affect import params as P
from agent.affect.engine import AffectState, excess, loads, overflow
from agent.affect.params import FIELDS, FieldSpec

MASKING = "masking_positive_feeling"
WANTS = "wants_continue_interaction"

CLEAR, STRONG = 1, 2  # 情緒卡的級別；0 表示沒有
CARD_THRESHOLDS = (0.25, 0.60)  # 高出平常值的比例
LOW, MIDDLE, HIGH = -1, 0, 1
LOW_AT, HIGH_AT = 0.35, 0.65
BUFFER = 0.05  # 已在某一級時，要多退這麼多才離開

TEMPERATURES = {"shy": 0.80, "pleased": 0.95, "genuinely_angry": 0.65, "sad_or_hurt": 0.65}
CALM_TEMPERATURE = 0.80
LABELS = {"shy": "害羞", "pleased": "開心", "genuinely_angry": "生氣", "sad_or_hurt": "難過", MASKING: "表達軸", WANTS: "意願"}
LEVEL_LABELS = {CLEAR: "明顯", STRONG: "強烈"}
SIDE_LABELS = {LOW: "低", MIDDLE: "中", HIGH: "高"}
SENTENCES = {LOW: (1, 2), MIDDLE: (2, 3), HIGH: (1, 4)}  # 句數的下限與上限


@dataclass(frozen=True)
class Expression:
    cards: tuple[tuple[str, int], ...]  # （情緒, 級別），主情緒在前，最多兩張；空的就是平靜
    side_by_side: bool  # 破防時兩種情緒一樣重，並列而不分主副
    breaking: bool
    masking: int  # 破防折扣後實際表現出來的嘴硬程度
    wants: int
    temperature: float
    sentences: tuple[int, int]
    levels: dict[str, int]  # 各欄這一輪的級別，下一輪原樣傳回；重啟後據此接續緩衝


def _card_level(value: float, previous: int) -> int:
    return sum(value >= threshold - (BUFFER if previous >= level else 0.0)
               for level, threshold in enumerate(CARD_THRESHOLDS, start=1))


def _side(value: float, previous: int) -> int:
    if value >= HIGH_AT - (BUFFER if previous == HIGH else 0.0):
        return HIGH
    if value <= LOW_AT + (BUFFER if previous == LOW else 0.0):
        return LOW
    return MIDDLE


def express(state: AffectState, previous: Mapping[str, int] | None = None,
            fields: Sequence[FieldSpec] = FIELDS) -> Expression:
    """previous 是上一輪的 levels；沒有就只看門檻。"""
    previous = previous or {}
    spill = overflow(state, fields)
    ratios = {f.name: excess(state, f) for f in fields if f.load_weight > 0}
    levels = {name: _card_level(ratio, previous.get(name, 0)) for name, ratio in ratios.items()}
    shown = sorted((name for name, level in levels.items() if level), key=lambda name: -ratios[name])[:2]
    load = loads(state, fields)
    masking = _side(state.now[MASKING] * (1.0 - P.MASK_RELEASE * spill), previous.get(MASKING, MIDDLE))
    wants = _side(state.now[WANTS], previous.get(WANTS, MIDDLE))
    return Expression(
        cards=tuple((name, levels[name]) for name in shown),
        side_by_side=spill > 0 and len(shown) == 2 and load[shown[1]] >= P.SHARED_LOAD * load[shown[0]],
        breaking=spill > 0,
        masking=masking,
        wants=wants,
        temperature=TEMPERATURES[shown[0]] if shown else CALM_TEMPERATURE,
        sentences=SENTENCES[wants],
        levels={**levels, MASKING: masking, WANTS: wants},
    )


def describe(expression: Expression) -> str:
    """給終端機與紀錄看的一行摘要，不進提示詞。"""
    cards = ("＋" if expression.side_by_side else "、").join(
        f"{LABELS[name]}（{LEVEL_LABELS[level]}）" for name, level in expression.cards)
    return (f"{cards or '平靜'}{'，破防' if expression.breaking else ''}"
            f"｜嘴硬 {SIDE_LABELS[expression.masking]}｜意願 {SIDE_LABELS[expression.wants]}")
