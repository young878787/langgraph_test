from __future__ import annotations

import json
import logging
import math
import os
import time
import urllib.error
import urllib.request
from typing import Iterator

from google import genai
from google.genai import errors, types

from agent.config import AgentConfig
from agent.llm import transport

RETRYABLE_HTTP_CODES = (429, 500, 502, 503, 504)
GOOGLE_BACKENDS = ("google", "google_ai_studio", "gemini")
KNOWN_BACKENDS = ("mock", "vllm", *GOOGLE_BACKENDS)
# Gemini API 不接受小於 10 秒的伺服器端期限；用戶端逾時仍照剩餘時間。
GOOGLE_MIN_SERVER_TIMEOUT_SECONDS = 10
MOCK_REPLY = "哼，我聽到了啦！不用再說了！"


class ProviderError(RuntimeError):
    """這次呼叫沒有取得完整內容。訊息只供紀錄與系統提示，不得當成台詞（契約 C15）。"""

    def __init__(self, message: str, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


class LLMProvider:
    # True 表示第一段文字另有較短的時限（AgentConfig.first_text_timeout_seconds）。
    limits_first_text = False

    def stream(self, messages: list[dict], temperature: float, max_tokens: int,
               first_text_by: float, finish_by: float) -> Iterator[str]:
        """送出一次請求，逐段回傳模型原文；兩個時限都是 time.monotonic() 時刻。

        中途失敗、逾時或沒有正常結束都拋 ProviderError，已回傳的部分由呼叫端處理；重試也由呼叫端決定。
        """
        raise NotImplementedError


class MockProvider(LLMProvider):
    def stream(self, messages, temperature, max_tokens, first_text_by, finish_by) -> Iterator[str]:
        yield from MOCK_REPLY


class VllmProvider(LLMProvider):
    """遠端 vLLM（OpenAI 相容 /v1/chat/completions，SSE 串流）。"""

    limits_first_text = True

    def __init__(self, api_url: str, api_key: str, model: str) -> None:
        self.endpoint = api_url.rstrip("/") + "/v1/chat/completions"
        self.api_key = api_key
        self.model = model

    def _request(self, messages: list[dict], temperature: float, max_tokens: int) -> urllib.request.Request:
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "reasoning_effort": "none",
            "stream": True,
        }
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "User-Agent": "LangGraph-Agent/1.0",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return urllib.request.Request(self.endpoint, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")

    @staticmethod
    def _limit_next_read(response, seconds: float) -> None:
        """socket 的 timeout 固定限制每次讀取；改成剩餘時間，等第一段文字時才不會超過時限。"""
        sock = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
        if sock is not None:
            sock.settimeout(seconds)

    def stream(self, messages, temperature, max_tokens, first_text_by, finish_by) -> Iterator[str]:
        started = time.monotonic()
        first = None
        wait_ms = None
        got_text = finished = False
        try:
            request = self._request(messages, temperature, max_tokens)
            with transport.single_request(first_text_by) as wait_ms, transport.open_sse(
                request, timeout=transport.remaining(first_text_by)
            ) as response:
                if not 200 <= response.status < 300:
                    detail = response.read(300).decode("utf8", errors="replace")
                    raise ProviderError(f"HTTP {response.status}: {detail}", retryable=response.status in RETRYABLE_HTTP_CODES)
                buffer = b""
                while not finished:
                    self._limit_next_read(response, transport.remaining(finish_by if got_text else first_text_by))
                    data = response.read1(65536)
                    if not data:
                        break
                    *lines, buffer = (buffer + data).split(b"\n")
                    for line in lines:
                        if not line.startswith(b"data:"):
                            continue
                        event = line[len(b"data:"):].strip()
                        if event == b"[DONE]":
                            finished = True
                            break
                        chunk = json.loads(event)
                        if "error" in chunk:
                            raise ProviderError(f"伺服器回報錯誤：{str(chunk['error'])[:300]}")
                        for choice in chunk.get("choices") or []:
                            text = (choice.get("delta") or {}).get("content")
                            if text:
                                if not got_text:
                                    first = time.monotonic()
                                got_text = True
                                yield text
        except ProviderError:
            raise
        except InterruptedError as e:
            raise ProviderError("請求中止") from e
        except urllib.error.HTTPError as e:
            raise ProviderError(f"HTTP {e.code}: {_error_body(e)}", retryable=e.code in RETRYABLE_HTTP_CODES) from e
        except TimeoutError as e:
            if wait_ms is None:
                raise ProviderError("模型排隊逾時") from e
            raise ProviderError(f"{'回覆' if got_text else '第一段文字'}逾時") from e
        except Exception as e:
            raise ProviderError(f"{type(e).__name__}: {e}", retryable=True) from e
        finally:
            elapsed = (time.monotonic() - started) * 1000
            logging.getLogger(__name__).info(
                "wait_ms=%.1f first_ms=%.1f total_ms=%.1f done=%d",
                elapsed if wait_ms is None else wait_ms,
                -1 if first is None else (first - started) * 1000,
                elapsed, finished,
            )
        if not finished:
            raise ProviderError("連線在回覆結束前中斷", retryable=True)


def _error_body(error: urllib.error.HTTPError) -> str:
    try:
        return error.read(300).decode("utf-8", errors="replace")
    except Exception:
        return ""


class GoogleAIStudioProvider(LLMProvider):
    def __init__(self, api_key: str, model: str) -> None:
        if not api_key:
            raise RuntimeError("GOOGLE_API_KEY is required for Google AI Studio.")
        self.client = genai.Client(api_key=api_key)
        self.model = model

    def stream(self, messages, temperature, max_tokens, first_text_by, finish_by) -> Iterator[str]:
        system, *turns = messages
        contents = [
            types.Content(role="user" if m["role"] == "user" else "model", parts=[types.Part(text=m["content"])])
            for m in turns
        ]
        try:
            timeout = transport.remaining(finish_by)
            server_timeout = max(GOOGLE_MIN_SERVER_TIMEOUT_SECONDS, math.ceil(timeout))
            config = types.GenerateContentConfig(
                temperature=temperature,
                system_instruction=system["content"],
                max_output_tokens=max_tokens,
                http_options=types.HttpOptions(
                    timeout=max(1, int(timeout * 1000)),
                    headers={"X-Server-Timeout": str(server_timeout)},
                ),
            )
            for chunk in self.client.models.generate_content_stream(model=self.model, contents=contents, config=config):
                if chunk.text:
                    yield chunk.text
                transport.remaining(finish_by)
        except errors.APIError as e:
            raise ProviderError(f"{type(e).__name__}: {e}", retryable=e.code in RETRYABLE_HTTP_CODES) from e
        except Exception as e:
            raise ProviderError(f"{type(e).__name__}: {e}", retryable=not isinstance(e, TimeoutError)) from e


def _backend(config: AgentConfig) -> str:
    return (config.backend or "").strip().lower() or "mock"


def model_name(config: AgentConfig) -> str:
    """實際會送出的模型名；mock 沒有模型。"""
    backend = _backend(config)
    if backend in GOOGLE_BACKENDS:
        return config.google_model
    return config.ai_model if backend == "vllm" else "mock"


def validate_backend(config: AgentConfig) -> None:
    """設定不足以送出請求時拋 RuntimeError；只有明確的 mock 或未設定才會使用 mock。"""
    backend = _backend(config)
    if backend not in KNOWN_BACKENDS:
        raise RuntimeError(f"不支援的 LLM_BACKEND：{config.backend!r}，可用：{'、'.join(KNOWN_BACKENDS)}")
    required = {}
    if backend == "vllm":
        required = {"AI_API_URL": os.getenv("AI_API_URL", ""), "AI_MODEL": config.ai_model}
    elif backend in GOOGLE_BACKENDS:
        required = {"GOOGLE_API_KEY": os.getenv("GOOGLE_API_KEY", ""), "GOOGLE_MODEL": config.google_model}
    missing = [name for name, value in required.items() if not (value or "").strip()]
    if missing:
        raise RuntimeError(f"LLM_BACKEND={backend} 缺少設定：{'、'.join(missing)}")


def get_provider(config: AgentConfig) -> LLMProvider:
    validate_backend(config)
    backend = _backend(config)
    if backend == "vllm":
        return VllmProvider(
            os.getenv("AI_API_URL", "").strip(), os.getenv("AI_API_KEY", ""), config.ai_model.strip()
        )
    if backend in GOOGLE_BACKENDS:
        return GoogleAIStudioProvider(os.getenv("GOOGLE_API_KEY", "").strip(), config.google_model.strip())
    return MockProvider()
