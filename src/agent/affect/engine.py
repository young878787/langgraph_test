"""情緒引擎：六欄變化的累積、消退、互相壓低與破防。純計算，時間由參數傳入，不認得任何情緒名稱。

設計見 docs/plans/completed/2026-12-24-rushia-six-field-emotion.md 第 1.2 節。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace

import numpy as np

from agent.affect import params as P
from agent.affect.params import FIELDS, FieldSpec
from agent.utils import clamp


@dataclass(frozen=True)
class AffectState:
    now: dict[str, float]  # 即時層，也就是她現在的六欄
    base: dict[str, float]  # 底色層
    at: float  # 上次更新的時間（秒）
    can_vent: bool = False  # 收到新的一句後，還沒有因為說出口而緩和過


def initial_state(at: float, fields: Sequence[FieldSpec] = FIELDS) -> AffectState:
    rest = {f.name: f.rest for f in fields}
    return AffectState(dict(rest), dict(rest), at)


def advance(state: AffectState, at: float, fields: Sequence[FieldSpec] = FIELDS) -> AffectState:
    """只做時間消退。用封閉解，分幾次更新都一樣；時間倒退時不變。"""
    seconds = at - state.at
    if seconds <= 0:
        return state
    base_left = 2.0 ** (-seconds / P.BASE_HALF_LIFE)
    now, base = {}, {}
    for f in fields:
        base_gap = state.base[f.name] - f.rest
        # 底色層自己也在消退；lead 是即時層追著它走的那一項，其餘依即時層半衰期消失。
        lead = base_gap * P.BASE_HALF_LIFE / (P.BASE_HALF_LIFE - f.half_life)
        left = 2.0 ** (-seconds / f.half_life)
        now[f.name] = clamp(f.rest + lead * base_left + (state.now[f.name] - f.rest - lead) * left, 0.0, 1.0)
        base[f.name] = f.rest + base_gap * base_left
    return replace(state, now=now, base=base, at=at)


def _step(value: float, delta: float) -> float:
    """一個變化量讓數值移動多少；越接近邊界動得越少。"""
    if abs(delta) < P.NOISE:
        return 0.0
    u = float(np.interp(delta, P.DELTA_POINTS, P.DELTA_STEPS))
    return u * (1.0 - value) if u > 0 else u * value


def stimulate(state: AffectState, deltas: Mapping[str, float], at: float,
              fields: Sequence[FieldSpec] = FIELDS) -> AffectState:
    """收到對方的一句話：先消退，再套用變化（-2～+3）、互相壓低，並推動底色層。"""
    state = advance(state, at, fields)
    before = state.now
    worst = max((before[f.name] for f in fields if f.valence < 0), default=0.0)
    now, rises = {}, {}
    for f in fields:
        step = _step(before[f.name], deltas.get(f.name, 0.0))
        if step > 0 and f.valence > 0:
            step *= (1.0 - worst) ** 2  # 負面還高時開心不起來，不會瞬間和好
        now[f.name] = before[f.name] + step
        rises[f.name] = max(0.0, step)
    for f in fields:
        for target in f.suppresses:
            now[target] *= 1.0 - P.SUPPRESS * rises[f.name]
    base = {f.name: clamp(state.base[f.name] + P.BASE_PUSH * (now[f.name] - before[f.name]), f.base_min, f.base_max)
            for f in fields}
    return AffectState(now, base, state.at, can_vent=True)


def merge_deltas(*sources: Mapping[str, float]) -> dict[str, float]:
    """把模型的變化與可觀測事實合成一次刺激，並限制在 -2～+3。"""
    names = dict.fromkeys(name for source in sources for name in source)
    return {name: clamp(sum(source.get(name, 0.0) for source in sources), P.DELTA_MIN, P.DELTA_MAX) for name in names}


def return_deltas(gap_seconds: float) -> dict[str, float]:
    """可觀測事實（契約 C5）：隔很久才回來。"""
    return dict(P.RETURN_DELTAS) if gap_seconds >= P.RETURN_GAP else {}


def talk_deltas(turns: int) -> dict[str, float]:
    """可觀測事實（契約 C5）：這句之前，本段已經聊了幾輪。"""
    share = min(1.0, turns / P.TALK_TURNS)
    return {name: value * share for name, value in P.TALK_DELTAS.items()}


def excess(state: AffectState, f: FieldSpec) -> float:
    """高出平常值的比例，0～1；低於平常值取 0。"""
    return max(0.0, (state.now[f.name] - f.rest) / (1.0 - f.rest))


def loads(state: AffectState, fields: Sequence[FieldSpec] = FIELDS) -> dict[str, float]:
    return {f.name: f.load_weight * excess(state, f) for f in fields if f.load_weight > 0}


def total_load(state: AffectState, fields: Sequence[FieldSpec] = FIELDS) -> float:
    return sum(load ** 3 for load in loads(state, fields).values()) ** (1 / 3)


def overflow(state: AffectState, fields: Sequence[FieldSpec] = FIELDS) -> float:
    """溢出程度 0～1；大於 0 就是破防。每次由六欄重算，不另存狀態。"""
    return clamp((total_load(state, fields) - P.BREAK_LOAD) / P.BREAK_SPAN, 0.0, 1.0)


def breaking_emotions(state: AffectState, fields: Sequence[FieldSpec] = FIELDS) -> list[str]:
    """造成這次破防的情緒，負荷高的在前；沒有破防時是空的。"""
    if overflow(state, fields) <= 0:
        return []
    ranked = sorted(loads(state, fields).items(), key=lambda item: -item[1])
    return [name for name, load in ranked if load >= P.SHARED_LOAD * ranked[0][1]]


def vent(state: AffectState, delivered: float, fields: Sequence[FieldSpec] = FIELDS) -> AffectState:
    """她把話說出口後緩和一些，每收到一句最多一次。delivered 是確認送出的比例，0 表示沒說出口，不緩和。"""
    if not state.can_vent or delivered <= 0:
        return state
    keep = 1.0 - P.VENT_RATIO * overflow(state, fields) * min(delivered, 1.0)
    breaking = breaking_emotions(state, fields)
    now = {f.name: f.rest + (state.now[f.name] - f.rest) * keep if f.name in breaking else state.now[f.name]
           for f in fields}
    return replace(state, now=now, can_vent=False)
