from __future__ import annotations

import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor

from agent.config import AgentConfig
from agent.state import AgentState
from agent.llm.judging import build_judge_prompts
from agent.llm.judge_validators import build_rule_event_analysis, parse_judge_output_v2
from agent.llm.providers import get_provider
from agent.nodes.classifier import classify_input
from agent.logger import log_error
from agent.task_status import is_fake_praise_for_unproduced_task

_LLM_JUDGE_FAILURE_REPORTED = False
_VA_EXECUTOR: ThreadPoolExecutor | None = None
_VA_SLOT = threading.BoundedSemaphore(1)


def _score_va(text: str) -> dict:
    """VA 分數只記錄進 state，不影響任何判斷；模型缺檔或推論失敗時 V／A 為 None。"""
    try:
        from agent.perception.va_emotion import score_text

        valence, arousal, model_sha = score_text(text)
    except Exception as e:
        return {"va_valence": None, "va_arousal": None, "va_model_sha": "", "va_error": f"{type(e).__name__}: {e}"}
    return {"va_valence": valence, "va_arousal": arousal, "va_model_sha": model_sha, "va_error": ""}


def _start_va(text: str) -> Future | None:
    """同時最多一個評分在跑；前一輪的還沒跑完就略過這一輪，不排隊。"""
    global _VA_EXECUTOR
    slot = _VA_SLOT
    if not slot.acquire(blocking=False):
        return None
    if _VA_EXECUTOR is None:
        _VA_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="judge-va")
    future = _VA_EXECUTOR.submit(_score_va, text)
    future.add_done_callback(lambda _: slot.release())
    return future


def _collect_va(future: Future | None) -> AgentState:
    """VA 只供記錄，不得讓回覆等待：judge 結束時還沒算完就放棄，遲到的結果不會被讀取。"""
    if future is not None and future.done():
        return future.result()
    reason = "本輪評分尚未完成" if future is not None else "前一輪評分尚未完成"
    return {"va_valence": None, "va_arousal": None, "va_model_sha": "", "va_error": f"{reason}，略過"}


def _fmt_judge_raw(raw1: str | None, raw2: str | None) -> str:
    parts = []
    if raw1:
        parts.append(f"call1: {raw1[:200]}")
    else:
        parts.append("call1: (None)")
    if raw2 and raw2 != raw1:
        parts.append(f"call2: {raw2[:200]}")
    return " | ".join(parts)


def _check_fake_praise(state: AgentState) -> bool:
    return is_fake_praise_for_unproduced_task(state)


def _run_smart_fallback(
    state: AgentState,
    config: AgentConfig,
    *,
    fallback_reason: str = "judge_llm_invalid",
) -> AgentState:
    classification = classify_input(state, config)
    category = classification.get("category", "normal")

    fake_praise = _check_fake_praise(state)
    if fake_praise:
        category = "questioning"

    requires_action = category in ("task_request", "creative_task")
    event_analysis = build_rule_event_analysis(category)
    event_analysis["intensity"] = 0.1
    event_analysis["relationship_signal"] = "neutral"
    event_analysis["state_delta_suggestion"] = {}
    event_analysis["judge_source"] = "rule"
    event_analysis["appraisal_confidence"] = "low"
    event_analysis["fallback_reason"] = fallback_reason
    event_analysis["ambiguous_flag"] = bool(classification.get("ambiguous_flag")) or fake_praise
    event_analysis["requires_action"] = requires_action

    return {
        **classification,
        "category": category,
        "judge_source": "rule",
        "classifier_category": classification.get("category", "normal"),
        "judge_raw_response": "",
        "judge_error": "",
        "fake_praise": fake_praise,
        "ambiguous_flag": bool(classification.get("ambiguous_flag")) or fake_praise,
        "sarcasm_possible": False,
        "requires_action": requires_action,
        "intent_target": "assistant" if category != "normal" else "unknown",
        "event_analysis": event_analysis,
    }


def _safe_llm_call(provider, system_prompt, user_prompt, temperature, max_output_tokens=None, json_mode=False) -> str | None:
    global _LLM_JUDGE_FAILURE_REPORTED
    try:
        if json_mode:
            return provider.generate_json(system_prompt, user_prompt, temperature, max_output_tokens)
        return provider.generate(system_prompt, user_prompt, temperature, max_output_tokens)
    except Exception as e:
        if not _LLM_JUDGE_FAILURE_REPORTED:
            _LLM_JUDGE_FAILURE_REPORTED = True
            log_error("judge", "_safe_llm_call", e, {"backend": type(provider).__name__})
        return None


def judge_input(state: AgentState, config: AgentConfig) -> AgentState:
    now = time.monotonic()
    turn_deadline = now + config.turn_timeout_seconds
    va_future = _start_va(state.get("user_input", ""))
    base_classification = classify_input(state, config)
    judge_state = {**state, **base_classification}

    system_prompt, user_prompt = build_judge_prompts(judge_state)
    # judge 只用總時限的一段，卡住時仍留時間給回覆。
    provider = get_provider(config, min(turn_deadline, now + config.judge_timeout_seconds))

    calls = 1
    raw2 = None
    raw1 = _safe_llm_call(provider, system_prompt, user_prompt, config.judge_temperature, config.judge_max_output_tokens, json_mode=True)
    decision_data, judge_error = parse_judge_output_v2(raw1 or "")
    # 只有「有回應但格式不對」才再問一次；沒取得回應時 provider 內部已重試過。
    if decision_data is None and raw1:
        calls = 2
        raw2 = _safe_llm_call(provider, system_prompt, user_prompt, config.judge_temperature, config.judge_max_output_tokens, json_mode=True)
        decision_data, judge_error = parse_judge_output_v2(raw2 or "")

    turn_info = {
        "turn_deadline": turn_deadline,
        "llm_calls": {"judge": {"calls": calls, "attempts": getattr(provider, "attempts", 0)}},
    }
    if decision_data is None:
        result = _run_smart_fallback(state, config, fallback_reason=judge_error or "judge_llm_failed_twice")
        result["judge_error"] = judge_error or "Judge LLM 連續兩次呼叫失敗"
        result["judge_raw_response"] = _fmt_judge_raw(raw1, raw2)
        result.update(turn_info)
        result.update(_collect_va(va_future))
        return result

    category = decision_data.get("category", "normal")
    fake_praise = _check_fake_praise(state)
    decision_data = {
        **decision_data,
        "judge_source": "llm",
        "appraisal_confidence": "high",
        "premise_conflict_candidate": fake_praise,
    }

    result = {
        "category": category,
        "classifier_category": base_classification.get("category", "normal"),
        "trigger": base_classification.get("trigger", ""),
        "keyword_signals": base_classification.get("keyword_signals", []),
        "keyword_confidence": base_classification.get("keyword_confidence", "none"),
        "uncertain_flag": base_classification.get("uncertain_flag", False),
        "judge_source": "llm",
        "judge_raw_response": raw1 or "",
        "judge_error": "",
        "fake_praise": fake_praise,
        "ambiguous_flag": bool(decision_data.get("ambiguous_flag")) or bool(base_classification.get("ambiguous_flag")) or fake_praise,
        "sarcasm_possible": bool(decision_data.get("sarcasm_possible")),
        "requires_action": bool(decision_data.get("requires_action")),
        "intent_target": decision_data.get("intent_target", "unknown"),
        "event_analysis": decision_data,  # Store the full rich JSON from LLM
        **turn_info,
    }
    result.update(_collect_va(va_future))
    return result
