"""連續對話模式的對話原文存檔（契約 C17）。只存最近幾輪原文，不做摘要。"""

from __future__ import annotations

import json
import math
import os
from datetime import datetime
from pathlib import Path

HISTORY_PATH = Path(__file__).parent.parent.parent / "data" / "chat_history.json"
_VERSION = 2
# 主動發話的事件。送進提示詞時只帶最近幾則，完整原文仍留在存檔。
PROACTIVE = ("life.silence_due", "life.promise_due", "life.contact_due")
PROMPT_LINES = 6


def write_replacing(path: Path, data: dict) -> None:
    """先寫暫存檔再替換，寫到一半中斷也不會弄壞原本的存檔。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    os.replace(temporary, path)


def set_aside(path: Path) -> str:
    """把損壞的存檔改名保留，回傳新檔名。"""
    backup = path.with_name(f"{path.name}.bad-{datetime.now():%Y%m%d-%H%M%S-%f}")
    os.replace(path, backup)
    return backup.name


def _parse(text: str) -> list[dict[str, str]]:
    data = json.loads(text)
    if (
        not isinstance(data, dict)
        or data.get("version") not in (1, _VERSION)
        or not isinstance(data.get("messages"), list)
    ):
        raise ValueError("對話存檔格式不符")
    messages = []
    for entry in data["messages"]:
        if (
            not isinstance(entry, dict)
            or entry.get("role") not in ("user", "assistant")
            or not isinstance(entry.get("content"), str)
        ):
            raise ValueError("對話存檔格式不符")
        message = {"role": entry["role"], "content": entry["content"]}
        if data["version"] == 2 and "event" in entry:
            if (
                entry["role"] != "assistant"
                or entry["event"] not in PROACTIVE
                or not isinstance(entry.get("at"), (int, float))
            ):
                raise ValueError("主動發話格式不符")
            message.update(event=entry["event"], at=entry["at"])
        if data["version"] == 2 and "pending_at" in entry:
            at = entry["pending_at"]
            if (
                entry["role"] != "user"
                or type(at) not in (int, float)
                or not math.isfinite(at)
            ):
                raise ValueError("整理時間不符")
            message["pending_at"] = at
        messages.append(message)
    return messages


def recent(messages, max_turns):
    remaining = max(1, max_turns)
    for index in range(len(messages) - 1, -1, -1):
        if messages[index]["role"] == "user":
            remaining -= 1
            if not remaining:
                return messages[index:]
    return messages


def for_prompt(messages):
    """主動台詞不計入輪數，持續活動時會一直增加，提示詞只帶最近 PROMPT_LINES 則。"""
    lines = [i for i, m in enumerate(messages) if "event" in m]
    old = set(lines[:-PROMPT_LINES])
    return [m for i, m in enumerate(messages) if i not in old]


def load(max_turns: int, *, include_pending: bool = False) -> list[dict[str, str]]:
    """讀回最近 max_turns 輪。檔案不存在回傳空清單；內容損壞時改名保留並拋 ValueError，讀不到則拋 OSError。"""
    try:
        text = HISTORY_PATH.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except UnicodeDecodeError:
        text = ""
    try:
        messages = recent(_parse(text), max_turns)
        if not include_pending:
            for message in messages:
                message.pop("pending_at", None)
        return messages
    except ValueError as exc:
        raise ValueError(f"對話存檔損壞，已改名為 {set_aside(HISTORY_PATH)}") from exc


def save(messages: list[dict[str, str]]) -> None:
    write_replacing(HISTORY_PATH, {"version": _VERSION, "messages": messages})


def clear() -> None:
    HISTORY_PATH.unlink(missing_ok=True)
