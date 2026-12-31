from __future__ import annotations

from dataclasses import replace

from agent.affect.engine import merge_deltas, return_deltas, stimulate, talk_deltas
from agent.affect.expression import express
from agent.perception.rushia_appraisal import Appraiser
from agent.state import AgentState


def appraise(state: AgentState, appraiser: Appraiser, now: float) -> AgentState:
    """對方的一句話 → 六欄變化 → 更新她的狀態 → 本輪的表達。推論沒有結果時只做時間消退（契約 C18）。"""
    affect = state["affect"]
    affect = replace(affect, at=min(affect.at, now))  # 系統時鐘被調回去時，不讓消退停住
    result = appraiser.appraise(state["user_input"])
    deltas = merge_deltas(result.deltas, return_deltas(now - affect.at), talk_deltas(state.get("turns", 0)))
    affect = stimulate(affect, deltas, now)
    expression = express(affect, state["affect_levels"])
    return {
        "affect": affect,
        "affect_levels": expression.levels,
        "affect_deltas": deltas,
        "expression": expression,
        "appraisal_error": result.error,
        "appraisal_ms": result.seconds * 1000,
    }
