from __future__ import annotations

import re

from agent.affect.engine import vent
from agent.affect.performance import performance
from agent.config import AgentConfig
from agent.history_store import recent
from agent.state import AgentState

_SENTENCE_END = re.compile(r"[。！？!?…~～]+")


def _delivered(state: AgentState) -> float:
    """說出口的比例：完整送出是 1；中斷時看講完了幾句，占這一輪最少句數的多少。"""
    if state["response_outcome"] == "ok":
        return 1.0
    return partial_ratio(state["response"], state["expression"].sentences[0])


def partial_ratio(text: str, minimum: int) -> float:
    return min(1.0, len(_SENTENCE_END.findall(text)) / minimum)


def writeback(state: AgentState, config: AgentConfig) -> AgentState:
    result: AgentState = {"performance_output": performance(state["affect"], state["expression"])}
    if not state.get("response"):
        # 沒有送出任何內容：不記歷史，也不算說出口後的緩和（契約 C10、C18）。
        return result
    result["affect"] = vent(state["affect"], _delivered(state))
    if state.get("memory_enabled"):
        # 只保留最近 N 輪原文，更舊的直接丟掉（契約 C17）。
        result["conversation_history"] = recent([
            *state["conversation_history"],
            {"role": "user", "content": state["user_input"]},
            {"role": "assistant", "content": state["response"]},
        ], config.max_history_turns)
    return result
