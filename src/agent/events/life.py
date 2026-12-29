"""純時間規則。以本機時區計算作息，以 UTC 秒保存期限。"""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from . import scene
from .base import Event

NAMES = {
    "life.silence_due",
    "life.contact_due",
    "life.track_due",
    "life.scene_changed",
    "life.sleep_started",
    "life.woke_up",
}


# 到期前幾秒開始備台詞（初值），約為實測最慢整理加生成的兩倍。
LEAD = 10


@dataclass(frozen=True)
class Life:
    last_interaction: float | None = None
    contact: float | None = None
    unanswered: int = 0
    scenes: tuple[str, ...] = ()
    change: float = 0
    asleep: bool = False


def sleeping(now, sleep, wake):
    return (datetime.fromtimestamp(now).hour - sleep) % 24 < (wake - sleep) % 24


def next_hour(now, hour):
    local = datetime.fromtimestamp(now)
    target = local.replace(hour=hour, minute=0, second=0, microsecond=0)
    if target <= local:
        target += timedelta(days=1)
    return target.timestamp()


def schedule(state, now, sleep, wake, rng, *, interaction=False, sent=False):
    count = 0 if interaction else state.unanswered + int(sent)
    due = now + rng.randint(3 * 3600, 12 * 3600)
    if sleeping(due, sleep, wake):
        due = next_hour(due, wake)
    return replace(
        state,
        unanswered=count,
        contact=due if count < 3 else None,
        last_interaction=now if interaction else state.last_interaction,
    )


def delays(question, voice=False):
    if voice:
        return (9, 20, 65) if question else (6, 14, 59)
    return (60, 150, 330) if question else (45, 120, 300)


def apply(state: Life, event: Event, sleep, wake, rng):
    if event.name not in NAMES:
        raise ValueError(event.name)
    if event.name in ("life.sleep_started", "life.woke_up"):
        return replace(
            state, asleep=event.name == "life.sleep_started", change=event.at
        )
    if event.name == "life.scene_changed":
        activity = scene.choose(event.at, state.scenes, sleep, wake, rng)
        return replace(
            state,
            scenes=(*state.scenes[-2:], activity),
            change=event.at + rng.randint(1200, 3600),
        )
    return state


def silence_reason(*, asleep, busy, quiet, step, material, organized):
    for condition, reason in (
        (asleep, "睡眠"),
        (busy, "對話中"),
        (not organized, "整理未完成"),
        (quiet, "要求安靜"),
        (step >= 3, "次數已滿"),
        (not material, "沒有新素材"),
    ):
        if condition:
            return reason
    return ""


def line_reason(text, said, *, solo):
    """只檢查她自己備好的台詞，不看對方的話。said 是歷史裡她說過的每一則。"""
    for condition, reason in (
        ("露西亞" in text, "台詞像旁白"),
        (text in said, "台詞重複"),
        (solo and any(word in text for word in "你妳"), "自言自語談到對方"),
        (solo and any(mark in text for mark in "?？"), "自言自語問問題"),
    ):
        if condition:
            return reason
    return ""
