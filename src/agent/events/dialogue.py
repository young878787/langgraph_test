from dataclasses import dataclass, replace

from .base import Event

NAMES = {
    "dialogue.user_started",
    "dialogue.user_paused",
    "dialogue.user_said",
    "dialogue.reply_delivered",
    "dialogue.reply_interrupted",
    "dialogue.reply_failed",
    "dialogue.user_left",
    "dialogue.user_returned",
}


@dataclass(frozen=True)
class Dialogue:
    connected: bool = False
    busy: bool = False
    answered: float | None = None
    question: bool = False


def apply(state: Dialogue, event: Event) -> Dialogue:
    if event.name not in NAMES:
        raise ValueError(event.name)
    if event.name in ("dialogue.user_left", "dialogue.user_returned"):
        return Dialogue(connected=event.name == "dialogue.user_returned")
    if event.name in ("dialogue.user_started", "dialogue.user_said"):
        return replace(state, busy=True, answered=None)
    if event.name == "dialogue.user_paused" or event.data.get("proactive"):
        return state
    if event.name == "dialogue.reply_delivered":
        return Dialogue(
            state.connected,
            False,
            event.at,
            event.data["text"].rstrip().endswith(("?", "？")),
        )
    return Dialogue(state.connected)
