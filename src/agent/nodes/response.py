from __future__ import annotations

import time
from typing import Callable

from agent.affect.cards import build_messages, turn_thought
from agent.config import AgentConfig
from agent.history_store import for_prompt
from agent.llm.output_parser import (
    clean_response,
    complete_clauses,
    may_be_wrapped,
    streamable_text,
    to_taiwan,
)
from agent.llm.providers import LLMProvider, ProviderError, get_provider, model_name
from agent.logger import log_error
from agent.state import AgentState

MAX_ATTEMPTS = 2


class _Reply:
    """收完一個子句就轉成臺灣繁體送出。text 是實際送出的文字，raw 是模型原文。"""

    def __init__(self, emit: Callable[[str], None] | None) -> None:
        self._emit = emit
        self.raw = self.text = ""
        self.pieces = self._used = 0
        self.first = None

    def _show(self, text: str, end: int) -> None:
        """送出 text 裡還沒送過、到 end 為止的部分。"""
        if end > self._used:
            if self.first is None:
                self.first = time.monotonic()
            piece = to_taiwan(text[self._used : end])
            self._used = end
            if self._emit:
                self._emit(piece)
            self.text += piece
            self.pieces += 1

    def listen(self, provider: LLMProvider, *request) -> None:
        self.raw = ""
        for chunk in provider.stream(*request):
            self.raw += chunk
            text = streamable_text(self.raw)
            if self.text or not may_be_wrapped(text):
                self._show(text, complete_clauses(text))
        text = (
            streamable_text(self.raw, finished=True)
            if self.text
            else clean_response(self.raw)
        )
        self._show(text, len(text))
        if not self.text:
            raise ProviderError("模型回傳空內容", retryable=True)


def generate_response(
    state: AgentState,
    config: AgentConfig,
    emit: Callable[[str], None] | None = None,
    provider: LLMProvider | None = None,
) -> AgentState:
    """產生一次回覆。

    emit 收到的文字串起來就是 response，也就是寫進歷史的內容（契約 C10）。
    還沒送出任何文字時，空回應與暫時性錯誤在時限內重試一次；仍然沒有就是 response 空字串、response_outcome 為 failed。
    送出一部分後中斷則保留已送出的部分（沒收完的子句不送）、標為 partial，不再重試。原因只寫在 response_error，不得當成台詞（契約 C15）。
    """
    expression = state["expression"]
    history = (
        for_prompt(state["conversation_history"]) if state.get("memory_enabled") else []
    )
    messages = build_messages(
        state["user_input"],
        history,
        expression,
        state.get("memory", ""),
        state.get("scene", ""),
        state.get("proactive", False),
        state.get("restriction", ""),
    )
    provider = provider or get_provider(config)
    started = time.monotonic()
    finish_by = started + config.turn_timeout_seconds
    first_text_by = (
        min(finish_by, started + config.first_text_timeout_seconds)
        if provider.limits_first_text
        else finish_by
    )

    reply, error, attempts = _Reply(emit), "", 0
    while attempts < (1 if state.get("proactive") else MAX_ATTEMPTS):
        attempts += 1
        try:
            reply.listen(
                provider,
                messages,
                expression.temperature,
                config.max_output_tokens,
                first_text_by,
                finish_by,
            )
            error = ""
            break
        except ProviderError as e:
            error = str(e)
            log_error(
                "response",
                "generate_response",
                e,
                {"attempt": attempts, "sent_chars": len(reply.text)},
            )
            if reply.text or not e.retryable or time.monotonic() >= first_text_by:
                break

    return {
        "response": reply.text,
        "response_outcome": "failed"
        if not reply.text
        else "partial"
        if error
        else "ok",
        "response_error": error,
        "raw_llm_response": reply.raw,
        "thought": turn_thought(expression, state.get("restriction", ""))
        + state.get("scene", ""),
        "llm_backend": type(provider).__name__,
        "llm_model": model_name(config),
        "llm_attempts": attempts,
        "temperature": expression.temperature,
        "streamed": reply.pieces > 1,
        "ttfb_ms": None if reply.first is None else (reply.first - started) * 1000,
        "provider_history_count": len(messages) - 2,
    }
