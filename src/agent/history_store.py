"""連續對話模式的對話原文存檔（契約 C17）。只存最近幾輪原文，不做摘要。"""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

HISTORY_PATH = Path(__file__).parent.parent.parent / "data" / "chat_history.json"
_VERSION = 1


def _parse(text: str) -> list[dict[str, str]]:
    data = json.loads(text)
    if not isinstance(data, dict) or data.get("version") != _VERSION or not isinstance(data.get("messages"), list):
        raise ValueError("對話存檔格式不符")
    messages = []
    for entry in data["messages"]:
        if not isinstance(entry, dict) or entry.get("role") not in ("user", "assistant") \
                or not isinstance(entry.get("content"), str):
            raise ValueError("對話存檔格式不符")
        messages.append({"role": entry["role"], "content": entry["content"]})
    return messages


def load(max_turns: int) -> list[dict[str, str]]:
    """讀回最近 max_turns 輪。檔案不存在回傳空清單；內容損壞時改名保留並拋 ValueError，讀不到則拋 OSError。"""
    try:
        text = HISTORY_PATH.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except UnicodeDecodeError:
        text = ""
    try:
        return _parse(text)[-max(1, max_turns) * 2:]
    except ValueError as exc:
        backup = HISTORY_PATH.with_name(f"{HISTORY_PATH.name}.bad-{datetime.now():%Y%m%d-%H%M%S-%f}")
        os.replace(HISTORY_PATH, backup)
        raise ValueError(f"對話存檔損壞，已改名為 {backup.name}") from exc


def save(messages: list[dict[str, str]]) -> None:
    """先寫暫存檔再替換，寫到一半中斷也不會弄壞原本的存檔。"""
    HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    temporary = HISTORY_PATH.with_name(HISTORY_PATH.name + ".tmp")
    temporary.write_text(
        json.dumps({"version": _VERSION, "messages": messages}, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    os.replace(temporary, HISTORY_PATH)


def clear() -> None:
    HISTORY_PATH.unlink(missing_ok=True)
