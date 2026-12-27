"""連續對話模式的六欄情緒存檔。與對話原文分開存，其中一份壞掉不影響另一份。"""
from __future__ import annotations

import json
import math
from pathlib import Path

from agent.affect.engine import AffectState
from agent.affect.params import FIELDS
from agent.history_store import set_aside, write_replacing

AFFECT_PATH = Path(__file__).parent.parent.parent / "data" / "affect_state.json"
_VERSION = 1


def _number(value: object, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not low <= value <= high:
        raise ValueError(f"數值不合理：{value!r}")
    return value


def _parse(text: str) -> tuple[AffectState, dict[str, int]]:
    data = json.loads(text)
    if not isinstance(data, dict) or data.get("version") != _VERSION:
        raise ValueError("版本不符")
    layers = []
    for key in ("now", "base"):
        layer = data.get(key)
        if not isinstance(layer, dict) or set(layer) != {f.name for f in FIELDS}:
            raise ValueError(f"{key} 的欄位不是目前的六欄")
        layers.append({f.name: _number(layer[f.name], 0.0, 1.0) for f in FIELDS})
    levels = data.get("levels")
    if not isinstance(levels, dict) or any(name not in layers[0] or level not in (-1, 0, 1, 2) for name, level in levels.items()):
        raise ValueError("級別不合理")
    # can_vent 不必存：每收到一句都會重新設定。
    return AffectState(*layers, _number(data.get("at"), 0.0, math.inf)), levels


def load() -> tuple[AffectState, dict[str, int]] | None:
    """讀回 (狀態, 各欄級別)；沒有存檔回傳 None。經過的時間由下一輪補算。

    內容損壞時改名保留並拋 ValueError，讀不到則拋 OSError。
    """
    try:
        text = AFFECT_PATH.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except UnicodeDecodeError:
        text = ""
    try:
        return _parse(text)
    except ValueError as exc:
        raise ValueError(f"情緒存檔損壞，已改名為 {set_aside(AFFECT_PATH)}") from exc


def save(state: AffectState, levels: dict[str, int]) -> None:
    write_replacing(AFFECT_PATH, {"version": _VERSION, "at": state.at, "now": state.now, "base": state.base, "levels": levels})


def clear() -> None:
    AFFECT_PATH.unlink(missing_ok=True)
