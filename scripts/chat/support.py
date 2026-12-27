"""聊天測試共用：停用 .env、日誌導向暫存、假 HTTP、假時鐘、假 VA。不發出任何外部請求。"""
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

from agent import history_store, logger
from agent.perception import va_emotion

VLLM_ENV = {"LLM_BACKEND": "vllm", "AI_API_URL": "http://fake.invalid", "AI_API_KEY": "", "AI_MODEL": "fake-model"}
SETTING_NAMES = {*VLLM_ENV, "GOOGLE_API_KEY", "GOOGLE_MODEL", "RANDOM_SEED",
                 "VERBOSE_TEMPERATURE", "SHORT_MAX_TOKENS", "MEDIUM_MAX_TOKENS", "LONG_MAX_TOKENS", "REASONING_MODEL"}
JUDGE_JSON = json.dumps({
    "category": "normal", "event_type": "question", "intensity": 0.3, "risk": 0.0, "relationship_signal": "neutral",
    "ambiguous": False, "sarcasm_possible": False, "requires_action": False, "target": "assistant",
    "state_delta_suggestion": {},
})
REPLY = "哼，我有在聽啦，你繼續說，我才不是特別想知道後來怎樣。"  # 夠長，任何 response_length 都通過最短長度檢查


class FakeResponse(io.BytesIO):
    status = 200


class FakeHttp:
    """取代 urlopen：依 judge／回覆／摘要分開計數，並記下送出的 payload。

    reply、judge：字串＝回傳的 content；Exception＝拋出；callable(payload, timeout)＝自訂。
    """

    def __init__(self, reply=REPLY, judge=JUDGE_JSON) -> None:
        self.reply, self.judge = reply, judge
        self.payloads: list[dict] = []
        self.kinds: list[str] = []

    def __call__(self, request, timeout=None):
        payload = json.loads(request.data)
        if "response_format" in payload:
            kind = "judge"
        elif payload["messages"][0]["role"] == "system":
            kind = "reply"
        else:
            kind = "summary"
        self.payloads.append(payload)
        self.kinds.append(kind)
        result = self.judge if kind == "judge" else self.reply
        if callable(result):
            result = result(payload, timeout)
        if isinstance(result, BaseException):
            raise result
        if isinstance(result, io.IOBase):
            return result
        return FakeResponse(json.dumps({"choices": [{"message": {"content": result}}]}).encode())

    def count(self, kind: str) -> int:
        return self.kinds.count(kind)

    def replies(self) -> list[dict]:
        return [p for p, kind in zip(self.payloads, self.kinds) if kind == "reply"]


class FakeClock:
    """假的單調時鐘；sleep 只推進時間。"""

    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


@contextmanager
def isolated(http=None, env=None, clock: FakeClock | None = None):
    """隔離日誌、環境變數、網路與本機模型；回傳暫存資料夾。"""
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
        folder = Path(tmp)
        stack.enter_context(patch.object(logger, "LOG_DIR", folder))
        for name in ("ERROR_LOG", "PROMPT_MD"):
            stack.enter_context(patch.object(logger, name, folder / getattr(logger, name).name))
        stack.enter_context(patch.object(history_store, "HISTORY_PATH", folder / "data" / "chat_history.json"))
        clean = {name: value for name, value in os.environ.items() if name not in SETTING_NAMES}
        stack.enter_context(patch.dict("os.environ", {**clean, **(VLLM_ENV if env is None else env)}, clear=True))
        stack.enter_context(patch.object(va_emotion, "score_text", lambda text: (5.0, 5.0, "fakesha")))
        stack.enter_context(patch("urllib.request.urlopen", http or FakeHttp()))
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

