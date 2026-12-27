from __future__ import annotations

import time
import json
import re

from agent.config import AgentConfig
from agent.state import AgentState
from agent.llm.prompting import build_prompts, format_provider_history_preview
from agent.llm.providers import get_provider
from agent.llm.validators import finalize_response
from agent.llm.output_parser import smart_truncate
from agent.logger import log_error


_LLM_FAILURE_REPORTED: set = set()


def coerce_plain_response(text: str) -> str:
    """Keep response LLM as plain text while tolerating legacy JSON-shaped output."""
    if not text:
        return ""

    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json|text)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)

    try:
        data = json.loads(cleaned)
    except Exception:
        data = None

    if isinstance(data, dict):
        line = data.get("line")
        if isinstance(line, str):
            return line.strip()

    match = re.search(r'"line"\s*:\s*"((?:\\.|[^"\\])*)"', text)
    if match:
        try:
            return match.group(1).encode().decode('unicode_escape')
        except Exception:
            return match.group(1)

    cleaned = re.sub(r'^.*?("line"\s*:\s*|line\s*:)', '', cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r'^[{"\s]*', '', cleaned)
    cleaned = re.sub(r'["}, \s]*$', '', cleaned)
    return cleaned


def generation_params(state: AgentState, config: AgentConfig) -> tuple[float, int]:
    """本輪實際送出的 (temperature, max_output_tokens)，依 response_length 決定。"""
    response_length = state.get("response_length", "medium")
    if response_length == "long":
        return config.verbose_temperature, config.long_max_tokens
    if response_length == "long_long":
        return config.verbose_temperature, config.long_long_max_tokens
    if response_length == "short":
        return 0.75, config.short_max_tokens
    return config.temperature, config.medium_max_tokens


def generate_response(state: AgentState, config: AgentConfig) -> AgentState:
    """產生一次回覆。沒有取得內容時 response 為空字串、response_outcome 為 failed，原因只寫在 response_error。"""
    system_prompt, user_prompt = build_prompts(state)
    deadline = state.get("turn_deadline") or time.monotonic() + config.turn_timeout_seconds
    provider = get_provider(config, deadline)
    provider_history = state.get("conversation_history", []) if state.get("memory_enabled", False) else []
    temperature, max_output_tokens = generation_params(state, config)
    calls = 0
    error = ""
    raw_response = ""

    def _call(prompt: str) -> str:
        nonlocal calls, error, raw_response
        calls += 1
        try:
            if provider_history:
                raw = provider.generate_with_history(
                    system_prompt, prompt, temperature, provider_history, max_output_tokens
                )
            else:
                raw = provider.generate(system_prompt, prompt, temperature, max_output_tokens)
        except Exception as e:
            error = str(e) or type(e).__name__
            key = type(e).__name__
            if key not in _LLM_FAILURE_REPORTED:
                _LLM_FAILURE_REPORTED.add(key)
                log_error("response", "generate_response", e, {"backend": type(provider).__name__})
            return ""
        error = ""
        raw_response = raw
        return smart_truncate(coerce_plain_response(raw), max_output_tokens)

    def _retry(correction: str) -> str:
        return _call(f"{user_prompt}\n\nCorrective instruction: {correction}")

    response = _call(user_prompt)
    # 呼叫失敗時 provider 已在總時限內重試過，不再追加修正重試。
    finalized = finalize_response(state, response, config, retry=None if error else _retry)
    response = finalized.response
    if not response and not error:
        error = finalized.validation.reason

    return {
        "response": response,
        "system_prompt": system_prompt,
        "fallback_used": bool(finalized.fallback_reason),
        "response_validation": {
            "valid": finalized.validation.valid,
            "reason": finalized.validation.reason,
            "rejection_reason": finalized.rejection_reason,
            "retry_count": finalized.retry_count,
            "fallback_reason": finalized.fallback_reason,
            "fallback_template_id": finalized.fallback_template_id,
            "style_score": finalized.style.score,
            "style_signals": list(finalized.style.signals),
        },
        "response_outcome": "ok" if response else "failed",
        "response_error": error if not response else "",
        "llm_calls": {
            **state.get("llm_calls", {}),
            "response": {"calls": calls, "attempts": getattr(provider, "attempts", 0)},
        },
        "max_tokens": max_output_tokens,
        "provider_history_count": len(provider_history),
        "provider_history_preview": format_provider_history_preview(provider_history),
        "raw_llm_response": raw_response,
    }
