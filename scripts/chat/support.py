"""聊天測試共用：停用 .env、日誌與存檔導向暫存、假 SSE、假時鐘、假六欄推論。不發出任何外部請求。"""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "src"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

with patch("dotenv.load_dotenv", lambda *args, **kwargs: False):
    import agent.config  # noqa: F401  模組載入時會讀 .env，測試不得受本機設定影響

from agent import affect_store, history_store, logger
from agent.perception import rushia_appraisal
from agent.perception.rushia_appraisal import Appraisal

VLLM_ENV = {"LLM_BACKEND": "vllm", "AI_API_URL": "http://fake.invalid", "AI_API_KEY": "", "AI_MODEL": "fake-model"}
SETTING_NAMES = {*VLLM_ENV, "GOOGLE_API_KEY", "GOOGLE_MODEL"}
REPLY = "哼，我有在聽啦，你繼續說，我才不是特別想知道後來怎樣。"
ATTACK = {"pleased": -2.0, "genuinely_angry": 3.0, "sad_or_hurt": 3.0, "wants_continue_interaction": -2.0}


def sse(*parts: str, done: bool = True) -> bytes:
    """vLLM 串流的位元組：先一個只有角色的事件，再逐段文字。"""
    deltas = [{"role": "assistant", "content": ""}, *({"content": part} for part in parts)]
    events = [json.dumps({"choices": [{"index": 0, "delta": delta}]}, ensure_ascii=False) for delta in deltas]
    return "".join(f"data: {event}\n\n" for event in [*events, *(["[DONE]"] if done else [])]).encode()


class FakeResponse(io.BytesIO):
    status = 200


class FakeHttp:
    """取代 open_sse，記下送出的 payload。

    reply：字串＝逐字串流的內容；bytes＝原始回應；Exception＝拋出；callable(payload, timeout)＝自訂；串列＝依次使用。
    """

    def __init__(self, reply=REPLY) -> None:
        self.reply = reply
        self.payloads: list[dict] = []

    def __call__(self, request, timeout=None):
        payload = json.loads(request.data)
        self.payloads.append(payload)
        result = self.reply.pop(0) if isinstance(self.reply, list) else self.reply
        if callable(result):
            result = result(payload, timeout)
        if isinstance(result, BaseException):
            raise result
        if isinstance(result, io.IOBase):
            return result
        return FakeResponse(result if isinstance(result, bytes) else sse(*result))


class FakeAppraiser:
    """依台詞回傳指定的六欄變化；沒指定就是沒有變化。error 有值時模擬模型不可用。"""

    def __init__(self, deltas: dict[str, dict] | None = None, error: str = "") -> None:
        self.deltas, self.error = deltas or {}, error

    def warm_up(self) -> str:
        return self.error

    def appraise(self, text: str) -> Appraisal:
        return Appraisal(error=self.error) if self.error else Appraisal(self.deltas.get(text, {"shy": 0.0}))


class FakeClock:
    """假的單調時鐘；sleep 只推進時間。"""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@contextmanager
def isolated(http=None, env=None, clock: FakeClock | None = None, appraiser: FakeAppraiser | None = None):
    """隔離日誌、存檔、環境變數、網路與本機模型；回傳暫存資料夾。"""
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
        folder = Path(tmp)
        stack.enter_context(patch.object(logger, "LOG_DIR", folder))
        for name in ("ERROR_LOG", "PROMPT_MD"):
            stack.enter_context(patch.object(logger, name, folder / getattr(logger, name).name))
        stack.enter_context(patch.object(history_store, "HISTORY_PATH", folder / "data" / "chat_history.json"))
        stack.enter_context(patch.object(affect_store, "AFFECT_PATH", folder / "data" / "affect_state.json"))
        clean = {name: value for name, value in os.environ.items() if name not in SETTING_NAMES}
        stack.enter_context(patch.dict("os.environ", {**clean, **(VLLM_ENV if env is None else env)}, clear=True))
        appraiser = appraiser or FakeAppraiser()
        stack.enter_context(patch.object(rushia_appraisal, "shared_appraiser", lambda: appraiser))
        stack.enter_context(patch("agent.llm.transport.open_sse", http or FakeHttp()))
        clock = clock or FakeClock()
        stack.enter_context(patch("time.sleep", clock.sleep))
        stack.enter_context(patch("time.monotonic", clock.monotonic))
        stack.enter_context(patch("time.perf_counter", clock.monotonic))
        yield folder


def history(turns: int) -> list[dict]:
    out = []
    for i in range(1, turns + 1):
        out += [{"role": "user", "content": f"第{i}句問話"}, {"role": "assistant", "content": f"第{i}句回覆內容"}]
    return out
