from __future__ import annotations

import time
from typing import Callable

from langgraph.graph import END, StateGraph

from agent.affect.engine import initial_state
from agent.config import AgentConfig
from agent.nodes import appraise, generate_response, writeback
from agent.perception import rushia_appraisal
from agent.perception.rushia_appraisal import Appraiser
from agent.state import AgentState


def build_graph(config: AgentConfig | None = None, emit: Callable[[str], None] | None = None,
                appraiser: Appraiser | None = None, clock: Callable[[], float] = time.time, provider=None,
                *, deliver=None):
    """emit：每段要給使用者看的文字產生時呼叫，在寫入歷史之前；None 表示不需要即時顯示。

    clock 是情緒消退用的真實時間（秒），要能跨重啟比較，所以不用 monotonic。
    """
    config = config or AgentConfig()
    appraiser = appraiser or rushia_appraisal.shared_appraiser()
    graph = StateGraph(AgentState)

    graph.add_node("appraise", lambda state: appraise(state, appraiser, clock()))
    graph.add_node("respond", lambda state: generate_response(state, config, emit, provider))
    graph.add_node("writeback", lambda state: writeback(state, config))

    graph.set_entry_point("appraise")
    graph.add_edge("appraise", "respond")
    if deliver is None:
        graph.add_edge("respond", "writeback")
    else:
        async def delivery(state):
            text, complete = await deliver(state)
            outcome = state["response_outcome"] if complete else "partial"
            return {"response": text, "response_outcome": outcome if text else "failed"}

        graph.add_node("delivery", delivery)
        graph.add_edge("respond", "delivery")
        graph.add_edge("delivery", "writeback")
    graph.add_edge("writeback", END)

    return graph.compile()


def new_state(config: AgentConfig | None = None, now: float | None = None) -> AgentState:
    config = config or AgentConfig()
    return {
        "memory_enabled": config.memory_enabled,
        "conversation_history": [],
        "affect": initial_state(time.time() if now is None else now),
        "affect_levels": {},
    }
