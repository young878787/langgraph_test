from __future__ import annotations

from agent.config import AgentConfig
from agent.llm.output_parser import smart_truncate
from agent.state import AgentState
from agent.task_status import build_task_status, format_task_status_for_summary


def writeback(state: AgentState, config: AgentConfig | None = None) -> AgentState:
    cfg = config or AgentConfig()
    if not state.get("response"):
        # 沒有送出任何內容：不記歷史、姿態、任務結果，也不算宣洩（契約 C10、C18）。
        return {"turn_count": state.get("turn_count", 0) + 1, "burst_pending": False}

    stance = state.get("action_stance", "tsundere_service")
    stance_history = list(state.get("stance_history", []))
    stance_history.append(stance)
    response_flow = state.get("response_flow", "direct_answer")
    response_flow_history = list(state.get("response_flow_history", []))
    response_flow_history.append(response_flow)

    trigger_counters = dict(state.get("trigger_counters", {}))
    trigger = state.get("trigger")
    if trigger:
        trigger_counters[trigger] = trigger_counters.get(trigger, 0) + 1

    if stance == "emotion_burst":
        trigger_counters = {}

    emotion = state.get("emotion", 0.0)
    total_triggers = sum(trigger_counters.values())

    user_input = state.get("user_input", "")
    response = state.get("response", "")

    conversation_history = list(state.get("conversation_history", []))
    memory_enabled = state.get("memory_enabled", False)

    # ── Step 1: 追加本輪對話 ──
    if memory_enabled and user_input and response:
        conversation_history.extend([
            {"role": "user", "content": user_input},
            {"role": "assistant", "content": response},
        ])

    # ── Step 2: 只保留最近 N 輪原文，更舊的直接丟掉（契約 C17） ──
    max_short_messages = max(1, cfg.max_history_turns) * 2
    if len(conversation_history) > max_short_messages:
        conversation_history = conversation_history[-max_short_messages:]

    # ── Step 3: 生成輕量狀態摘要（純狀態追蹤，不含對話內容） ──
    turn_count = state.get("turn_count", 0) + 1
    # 任務狀態含上一句請求原文，記憶關閉時不帶到下一輪。
    last_task_status = build_task_status(state, turn_count) if memory_enabled else {}

    last_topic = ""
    if conversation_history and memory_enabled:
        for entry in reversed(conversation_history):
            if entry["role"] == "user":
                last_topic = smart_truncate(entry["content"], 60).replace("\n", " ")
                break

    status_flags = []
    if stance == "authoritative_bluffing":
        status_flags.append("bluffing")
    if stance == "emotion_burst":
        status_flags.append("burst")
    task_status_summary = format_task_status_for_summary(last_task_status)
    if task_status_summary:
        status_flags.append(task_status_summary)
    if last_topic:
        status_flags.append(f"topic:{last_topic}")

    history_summary = (
        f"turn={turn_count}; stance={stance}; "
        f"flow={response_flow}; "
        f"emotion={emotion:.2f}; trigger={trigger or 'none'}; "
        f"total_triggers={total_triggers}"
    )
    if status_flags:
        history_summary += "; " + "; ".join(status_flags)

    # ── Step 4: Performance Mapper (Live2D / TTS) ──
    resolved_emotion = state.get("resolved_emotion", {})
    character_state = state.get("character_state", {})
    perf_output = dict(state.get("performance_output", {}))

    perf_output["live2d"] = {
        "expression": resolved_emotion.get("base", "neutral"),
        "intensity": resolved_emotion.get("intensity", 0.5),
        "eye_contact": 0.8 if character_state.get("confidence", 0.5) > 0.6 else 0.4,
        "blush_level": character_state.get("embarrassment", 0.0)
    }

    perf_output["tts"] = {
        "speed": 1.2 if character_state.get("tension", 0.1) > 0.6 else (0.8 if resolved_emotion.get("base") == "sad" else 1.0),
        "pitch": 1.1 if character_state.get("energy", 0.5) > 0.7 else 1.0,
        "volume": 0.8 if character_state.get("confidence", 0.5) < 0.4 else 1.0
    }

    # ── Step 5: 回寫狀態 ──
    result: AgentState = {
        "stance_history": stance_history,
        "response_flow_history": response_flow_history,
        "trigger_counters": trigger_counters,
        "history_summary": history_summary,
        "burst_pending": False,
        "conversation_history": conversation_history,
        "turn_count": turn_count,
        "last_task_status": last_task_status,
        "performance_output": perf_output,
    }

    if "system_prompt" in state:
        result["system_prompt"] = state["system_prompt"]
    if "provider_history_count" in state:
        result["provider_history_count"] = state["provider_history_count"]
    if "provider_history_preview" in state:
        result["provider_history_preview"] = state["provider_history_preview"]

    return result
