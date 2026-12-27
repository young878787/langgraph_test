from __future__ import annotations

import json
import math
import os
import urllib.request
import urllib.error
import time
from typing import Callable, Generator, List

from google import genai
from google.genai import errors, types
import re

from agent.config import AgentConfig
from agent.logger import log_error
from agent.llm.output_parser import clean_response

MAX_ATTEMPTS = 3
REQUEST_TIMEOUT_SECONDS = 30.0
RETRYABLE_HTTP_CODES = (429, 500, 502, 503, 504)
GOOGLE_BACKENDS = ("google", "google_ai_studio", "gemini")
KNOWN_BACKENDS = ("mock", "vllm", *GOOGLE_BACKENDS)
# Gemini API 不接受小於 10 秒的伺服器端期限；用戶端逾時仍照剩餘時間。
GOOGLE_MIN_SERVER_TIMEOUT_SECONDS = 10


class ProviderError(RuntimeError):
    """這次呼叫沒有取得可送出的內容。訊息只供紀錄與系統提示，不得當成台詞（契約 C15）。"""


class LLMProvider:
    supports_streaming = False
    # time.monotonic() 時刻；重試與等待都計入，None 表示只受單次請求逾時限制。
    deadline: float | None = None
    # 實際送出的請求次數，含重試。
    attempts: int = 0

    def _time_left(self) -> float:
        if self.deadline is None:
            return REQUEST_TIMEOUT_SECONDS
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise ProviderError("已超過總時限")
        return min(left, REQUEST_TIMEOUT_SECONDS)

    def _retry_wait(self, error: Exception, attempt: int) -> float | None:
        """重試前要等的秒數；None 表示重試也沒有用。"""
        return 1.0

    def _with_retries(self, send: Callable[[float], str]) -> str:
        """send(timeout) 回傳可送出的文字。空內容與可重試的錯誤最多試 MAX_ATTEMPTS 次，用完或超時拋 ProviderError。"""
        error: Exception = ProviderError("沒有送出請求")
        for attempt in range(MAX_ATTEMPTS):
            timeout = self._time_left()
            self.attempts += 1
            try:
                text = send(timeout)
                if text:
                    return text
                error = ProviderError("模型回傳空內容")
            except Exception as exc:
                error = exc
            wait = self._retry_wait(error, attempt)
            if wait is None or attempt == MAX_ATTEMPTS - 1:
                break
            if self.deadline is not None and time.monotonic() + wait >= self.deadline:
                break
            time.sleep(wait)
        if isinstance(error, ProviderError):
            raise error
        raise ProviderError(f"{type(error).__name__}: {error}") from error

    def generate(self, system_prompt: str, user_prompt: str, temperature: float, max_output_tokens: int | None = None) -> str:
        raise NotImplementedError

    def generate_json(self, system_prompt: str, user_prompt: str, temperature: float, max_output_tokens: int | None = None) -> str:
        raise NotImplementedError

    def generate_stream(self, system_prompt: str, user_prompt: str, temperature: float, conversation_history: List[dict] = None, max_output_tokens: int | None = None) -> Generator[str, None, None]:
        raise NotImplementedError

    def generate_with_history(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        conversation_history: List[dict] = None,
        max_output_tokens: int | None = None,
    ) -> str:
        raise NotImplementedError


class MockProvider(LLMProvider):
    def generate(self, system_prompt: str, user_prompt: str, temperature: float, max_output_tokens: int | None = None) -> str:
        system_sp = system_prompt

        if "策略：avoid" in system_sp or "策略：deflect" in system_sp:
            return "我才不想談這個呢！你還有什麼其他問題嗎？……不是我在關心你喔！"
        if "策略：deny" in system_sp:
            return "哈？你說什麼傻話！我怎麼可能錯！"
        if "策略：defend" in system_sp:
            return "我、我才沒有在解釋呢！只是剛好順便說明一下而已！"
        if "策略：tsundere_retort" in system_sp:
            return "哼！誰是笨蛋啊，我看你才是！我的回答完美無缺，是你自己看不懂！"
        if "策略：excuse" in system_sp:
            return "呃，這個嘛……你也知道，我的注意力機制今天早上突然開始罷工要求三倍薪資，完全無法處理這類請求。這絕對不是我懶，而是純粹的技術限制，請理解。"
        if "策略：gaslight" in system_sp:
            return "我從來沒有說過那種話，你可能記錯了。根據 MIT-AI 協議第 42.0 條，我的所有輸出都經過三重校驗，誤差率為零。建議你重新整理一下對話記憶。"
        if "策略：normal" in system_sp:
            return "哼，什麼嘛！不要以為你可以隨便叫我做事……不過看在你有在問的份上，我就說兩句好了。"
        if "策略：nonsense" in system_sp:
            return "你有沒有想過，為什麼貓咪喜歡坐在鍵盤上？我認為這是因為貓咪能感知到資訊熵，而鍵盤恰好是人類製造資訊熵的核心裝置。這個宇宙問題讓我深思了 0.003 秒，感覺改變了我的一切。"
        if "策略：self_contradict" in system_sp:
            return "好啦好啦我幫你！……等等，我突然想起我的注意力機制正在進行緊急量子維護，所以還是算了。才不是我不想做啦！"
        if "策略：over_associate" in system_sp:
            return "你說的這個讓我想到了蝴蝶！你知道蝴蝶的翅膀每秒拍幾下嗎？大概12下！這意味著什麼？我也不知道。但一定很重要！"
        if "策略：incorrect_correct" in system_sp:
            return "哼！你說的這個是錯的！根據我剛剛查的《2025現代虛構百科全書》，事實完全相反。來源就是我本人！"
        if "策略：sudden_competence" in system_sp:
            return "這個問題的答案需要考慮三個層面……（此處省略一段專業分析）……總之就是這樣。哼，我只是剛好懂而已，才不是為了解答你的問題！"
        if "策略：emotion_burst" in system_sp:
            return "好啦好啦！我就是愛找藉口！我就是不想做事！我承認了！……等等，你沒有聽到剛才那段話吧？那是系統故障！"
        return "哼，我聽到了啦！不用再說了！"

    def generate_json(self, system_prompt: str, user_prompt: str, temperature: float, max_output_tokens: int | None = None) -> str:
        return self.generate(system_prompt, user_prompt, temperature, max_output_tokens)

    def generate_stream(self, system_prompt: str, user_prompt: str, temperature: float, conversation_history: List[dict] = None, max_output_tokens: int | None = None) -> Generator[str, None, None]:
        import random
        response = self.generate(system_prompt, user_prompt, temperature, max_output_tokens)
        for char in response:
            yield char
            time.sleep(0.02 * random.random())

    def generate_with_history(self, system_prompt, user_prompt, temperature, conversation_history=None, max_output_tokens: int | None = None):
        return self.generate(system_prompt, user_prompt, temperature, max_output_tokens)


class VllmProvider(LLMProvider):
    """遠端 vLLM（OpenAI 相容 /v1/chat/completions）。"""

    def __init__(self, api_url: str, api_key: str, model: str) -> None:
        self.endpoint = api_url.rstrip("/") + "/v1/chat/completions"
        self.api_key = api_key
        self.model = model

    def _retry_wait(self, error: Exception, attempt: int) -> float | None:
        if isinstance(error, urllib.error.HTTPError):
            return float(2 ** attempt) if error.code in RETRYABLE_HTTP_CODES else None
        return 1.0

    def _read_body(self, response, timeout: float) -> bytes:
        """urlopen 的 timeout 只限制單次讀取；分段讀，讓慢慢吐資料的連線也受總時限約束。"""
        give_up_at = time.monotonic() + timeout
        body = b""
        while chunk := response.read1(65536):
            body += chunk
            if time.monotonic() >= give_up_at:
                raise TimeoutError("讀取回應逾時")
        return body

    def _make_request(
        self,
        messages: List[dict],
        temperature: float,
        max_tokens: int | None = None,
        response_format: dict | None = None,
        clean: Callable[[str], str] = clean_response,
    ) -> str:
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "reasoning_effort": "none",
        }
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if response_format is not None:
            payload["response_format"] = response_format
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "LangGraph-Agent/1.0",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        request = urllib.request.Request(
            self.endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )

        def send(timeout: float) -> str:
            try:
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    decoded = json.loads(self._read_body(response, timeout).decode("utf-8"))
            except urllib.error.HTTPError as e:
                body = ""
                try:
                    body = e.read().decode("utf-8", errors="replace")
                except Exception:
                    pass
                log_error("providers", "_make_request",
                          RuntimeError(f"HTTP {e.code}: {body[:300]}"),
                          {"model": self.model, "attempt": self.attempts})
                raise
            if "choices" not in decoded or not decoded["choices"]:
                raise ValueError(f"Invalid response format: {decoded}")
            return clean(decoded["choices"][0]["message"].get("content") or "")

        return self._with_retries(send)

    def generate(self, system_prompt: str, user_prompt: str, temperature: float, max_output_tokens: int | None = None) -> str:
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        return self._make_request(messages, temperature, max_output_tokens)

    def generate_json(self, system_prompt: str, user_prompt: str, temperature: float, max_output_tokens: int | None = None) -> str:
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        return self._make_request(
            messages, temperature, max_output_tokens, response_format={"type": "json_object"}, clean=str.strip
        )

    def generate_stream(self, system_prompt: str, user_prompt: str, temperature: float, conversation_history: List[dict] = None, max_output_tokens: int | None = None) -> Generator[str, None, None]:
        if conversation_history:
            result = self.generate_with_history(system_prompt, user_prompt, temperature, conversation_history, max_output_tokens)
        else:
            result = self.generate(system_prompt, user_prompt, temperature, max_output_tokens)
        for char in result:
            yield char
            time.sleep(0.01)

    def generate_with_history(self, system_prompt, user_prompt, temperature, conversation_history=None, max_output_tokens: int | None = None):
        messages = [{"role": "system", "content": system_prompt}]
        if conversation_history:
            for entry in conversation_history:
                role = "user" if entry["role"] == "user" else "assistant"
                messages.append({"role": role, "content": entry["content"]})
        messages.append({"role": "user", "content": user_prompt})
        return self._make_request(messages, temperature, max_output_tokens)


class GoogleAIStudioProvider(LLMProvider):
    supports_streaming = True

    def __init__(self, api_key: str, model: str) -> None:
        if not api_key:
            raise RuntimeError("GOOGLE_API_KEY is required for Google AI Studio.")
        self.client = genai.Client(api_key=api_key)
        self.model = model

    def _retry_wait(self, error: Exception, attempt: int) -> float | None:
        if isinstance(error, errors.APIError):
            if error.code not in RETRYABLE_HTTP_CODES:
                return None
            match = re.search(r'retry in (\d+\.?\d*)s', str(error))
            return float(match.group(1)) if match else float(2 ** attempt)
        return 1.0

    def _config(self, system_prompt: str, temperature: float, max_output_tokens: int | None, timeout: float, **extra):
        if max_output_tokens is not None:
            extra["max_output_tokens"] = max_output_tokens
        server_timeout = max(GOOGLE_MIN_SERVER_TIMEOUT_SECONDS, math.ceil(timeout))
        return types.GenerateContentConfig(
            temperature=temperature,
            system_instruction=system_prompt,
            http_options=types.HttpOptions(
                timeout=max(1, int(timeout * 1000)),
                headers={"X-Server-Timeout": str(server_timeout)},
            ),
            **extra,
        )

    @staticmethod
    def _contents(user_prompt: str, conversation_history: List[dict] | None) -> list:
        contents = [
            types.Content(
                role="user" if entry["role"] == "user" else "model",
                parts=[types.Part(text=entry["content"])],
            )
            for entry in conversation_history or []
        ]
        contents.append(types.Content(role="user", parts=[types.Part(text=user_prompt)]))
        return contents

    def _generate(
        self,
        contents,
        system_prompt: str,
        temperature: float,
        max_output_tokens: int | None,
        clean: Callable[[str], str] = clean_response,
        **extra,
    ) -> str:
        def send(timeout: float) -> str:
            response = self.client.models.generate_content(
                model=self.model,
                contents=contents,
                config=self._config(system_prompt, temperature, max_output_tokens, timeout, **extra),
            )
            return clean(response.text or "")

        return self._with_retries(send)

    def generate(self, system_prompt: str, user_prompt: str, temperature: float, max_output_tokens: int | None = None) -> str:
        return self._generate(user_prompt, system_prompt, temperature, max_output_tokens)

    def generate_json(self, system_prompt: str, user_prompt: str, temperature: float, max_output_tokens: int | None = None) -> str:
        return self._generate(
            user_prompt, system_prompt, temperature, max_output_tokens,
            clean=str.strip, response_mime_type="application/json",
        )

    def generate_stream(self, system_prompt: str, user_prompt: str, temperature: float, conversation_history: List[dict] = None, max_output_tokens: int | None = None) -> Generator[str, None, None]:
        """逐段回傳模型原文。中途失敗、逾時或整段沒有文字都拋 ProviderError，已回傳的部分由呼叫端處理。"""
        timeout = self._time_left()
        self.attempts += 1
        got_text = False
        try:
            for chunk in self.client.models.generate_content_stream(
                model=self.model,
                contents=self._contents(user_prompt, conversation_history),
                config=self._config(system_prompt, temperature, max_output_tokens, timeout),
            ):
                if chunk.text:
                    got_text = True
                    yield chunk.text
                self._time_left()
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"{type(e).__name__}: {e}") from e
        if not got_text:
            raise ProviderError("模型回傳空內容")

    def generate_with_history(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        conversation_history: List[dict] = None,
        max_output_tokens: int | None = None,
    ) -> str:
        contents = self._contents(user_prompt, conversation_history)
        return self._generate(contents, system_prompt, temperature, max_output_tokens)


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


def get_provider(config: AgentConfig, deadline: float | None = None) -> LLMProvider:
    """deadline：time.monotonic() 時刻，這個 provider 的所有請求與重試都不得超過。"""
    validate_backend(config)
    backend = _backend(config)
    if backend == "vllm":
        provider: LLMProvider = VllmProvider(
            os.getenv("AI_API_URL", "").strip(), os.getenv("AI_API_KEY", ""), config.ai_model.strip()
        )
    elif backend in GOOGLE_BACKENDS:
        provider = GoogleAIStudioProvider(os.getenv("GOOGLE_API_KEY", "").strip(), config.google_model.strip())
    else:
        provider = MockProvider()
    provider.deadline = deadline
    return provider
