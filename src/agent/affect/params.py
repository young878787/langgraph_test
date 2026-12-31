"""情緒引擎的參數表。欄位、順序與壓低關係依專案契約 4.1；數值都是初值（契約 O1），調整後要重跑 scripts/affect/。"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class FieldSpec:
    name: str
    rest: float  # 平常值
    half_life: float  # 即時層往底色層消退的半衰期（秒）
    base_min: float  # 底色層範圍
    base_max: float
    load_weight: float = 0.0  # 破防的承載權重；0 表示不是情緒（表達軸、互動意願）
    valence: int = 0  # 1 正面、-1 負面、0 不分
    suppresses: tuple[str, ...] = ()  # 上升時壓低誰


# 生氣、難過的半衰期由舊預演的 180、300 秒縮短，讓破防在 180 秒內必定離開（契約 C13）。
FIELDS = (
    FieldSpec("shy", 0.10, 90, 0.05, 0.20, 1.0, 1, ("genuinely_angry",)),
    FieldSpec("pleased", 0.35, 240, 0.20, 0.55, 0.5, 1, ("genuinely_angry", "sad_or_hurt")),
    FieldSpec("genuinely_angry", 0.00, 120, 0.00, 0.12, 1.0, -1, ("shy", "pleased")),
    FieldSpec("sad_or_hurt", 0.05, 150, 0.00, 0.18, 1.0, -1, ("pleased",)),
    FieldSpec("masking_positive_feeling", 0.70, 240, 0.50, 0.80),
    FieldSpec("wants_continue_interaction", 0.60, 600, 0.40, 0.75),
)

BASE_HALF_LIFE = 3 * 3600.0
BASE_PUSH = 0.12  # 刺激推動底色層的量，占即時層變化的比例

DELTA_MIN, DELTA_MAX = -2.0, 3.0
DELTA_POINTS = (-2.0, -1.0, 0.0, 1.0, 2.0, 3.0)
DELTA_STEPS = (-0.35, -0.18, 0.0, 0.15, 0.32, 0.55)
NOISE = 0.3  # 變化絕對值低於此視為 0
SUPPRESS = 0.5

BREAK_LOAD = 0.70
BREAK_SPAN = 0.15
MASK_RELEASE = 0.7
VENT_RATIO = 0.30
SHARED_LOAD = 0.75  # 負荷達最高者的這個比例，就算一起造成破防

RETURN_GAP = 3 * 3600.0
RETURN_DELTAS = {"pleased": 1.0, "wants_continue_interaction": 1.0}

TALK_TURNS = 9  # 本段聊到這麼多輪時，變化量加滿
TALK_DELTAS = {"wants_continue_interaction": 0.5}
