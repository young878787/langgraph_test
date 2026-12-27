from __future__ import annotations

from typing import Callable

from langgraph.graph import END, StateGraph

from agent.config import AgentConfig
from agent.state import AgentState, initial_state
from agent.nodes import (
    judge_input,
    decide_defect_strategy,
    should_apply_emotion_event,
    tick_emotion,
    update_emotion,
    build_tone_strategy,
    generate_response,
    writeback,
)


def _should_skip_emotion(state: AgentState) -> str:
    return "emotion" if should_apply_emotion_event(state) else "tone"


def build_graph(config: AgentConfig | None = None, emit: Callable[[str], None] | None = None):
    """emit：每段要給使用者看的文字產生時呼叫，在寫入歷史之前；None 表示不需要即時顯示。"""
    config = config or AgentConfig()
    graph = StateGraph(AgentState)

    graph.add_node("judge", lambda state: judge_input(state, config))
    graph.add_node("emotion", lambda state: update_emotion(state, config))
    graph.add_node("emotion_tick", lambda state: tick_emotion(state, config))
    graph.add_node("stance", lambda state: decide_defect_strategy(state, config))
    graph.add_node("tone", lambda state: build_tone_strategy(state, config))
    graph.add_node("respond", lambda state: generate_response(state, config, emit))
    graph.add_node("writeback", lambda state: writeback(state, config))

    graph.set_entry_point("judge")

    graph.add_conditional_edges(
        "judge",
        _should_skip_emotion,
        {
            "emotion": "emotion",
            "tone": "emotion_tick",
        },
    )
    graph.add_edge("emotion", "stance")
    graph.add_edge("emotion_tick", "stance")
    graph.add_edge("stance", "tone")
    graph.add_edge("tone", "respond")
    graph.add_edge("respond", "writeback")
    graph.add_edge("writeback", END)

    return graph.compile()


def new_state(config: AgentConfig | None = None) -> AgentState:
    config = config or AgentConfig()
    return initial_state(config)
