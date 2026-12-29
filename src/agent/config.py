from __future__ import annotations

from dataclasses import dataclass, field
import os
from dotenv import load_dotenv

load_dotenv()


@dataclass
class AgentConfig:
    backend: str = field(default_factory=lambda: os.getenv("LLM_BACKEND", "mock"))
    ai_model: str = field(
        default_factory=lambda: os.getenv("AI_MODEL", "BIRC-LLM")
    )
    google_model: str = field(
        default_factory=lambda: os.getenv("GOOGLE_MODEL", "gemma-4-31b-it")
    )
    # 一輪回覆的總時限，含重試。
    turn_timeout_seconds: float = 30.0
    # vLLM 的第一段文字超過這個時間沒到就放棄；同樣含重試。
    first_text_timeout_seconds: float = 15.0
    # 只防模型停不下來；長度由提示詞的句數規則決定（最多 4 句，每句 30 字）。
    max_output_tokens: int = 200
    memory_enabled: bool = True
    max_history_turns: int = 20
    sleep_hour: int = 23
    wake_hour: int = 7
