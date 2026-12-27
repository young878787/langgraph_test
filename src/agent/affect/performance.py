"""由同一份六欄狀態決定 Live2D 與 TTS 的表現（契約 C1）。純計算；目前只寫入 state，沒有外部輸出。"""

from __future__ import annotations

from agent.affect.engine import AffectState, excess
from agent.affect.expression import Expression
from agent.affect.params import FIELDS

EXPRESSIONS = {"shy": "shy", "pleased": "happy", "genuinely_angry": "angry", "sad_or_hurt": "sad"}
SPEEDS = {"genuinely_angry": 1.2, "sad_or_hurt": 0.8}
PITCHES = {"pleased": 1.1}
VOLUMES = {"sad_or_hurt": 0.8}
LOOKING_AWAY = ("shy", "sad_or_hurt")


def performance(state: AffectState, expression: Expression) -> dict:
    main = expression.cards[0][0] if expression.cards else ""
    ratios = {f.name: excess(state, f) for f in FIELDS}
    return {
        "live2d": {
            "expression": EXPRESSIONS.get(main, "neutral"),
            "intensity": ratios.get(main, 0.0),
            "eye_contact": 0.4 if main in LOOKING_AWAY else 0.8,
            "blush_level": ratios["shy"],
        },
        "tts": {
            "speed": SPEEDS.get(main, 1.0),
            "pitch": PITCHES.get(main, 1.0),
            "volume": VOLUMES.get(main, 1.0),
        },
    }
