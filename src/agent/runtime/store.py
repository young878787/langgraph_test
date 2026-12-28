import json
import math
from dataclasses import asdict

from agent import history_store
from agent.events.life import Life


def path(name):
    return history_store.HISTORY_PATH.with_name(name + ".json")


def read(name, default, parse):
    file = path(name)
    try:
        return parse(json.loads(file.read_text(encoding="utf8")))
    except FileNotFoundError:
        return default
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ValueError(
            f"{name} 損壞，已保留為 {history_store.set_aside(file)}"
        ) from exc


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def load_life():
    def parse(data):
        state = Life(**data)
        if not (
            number(state.change)
            and all(
                v is None or number(v) for v in (state.last_interaction, state.contact)
            )
            and type(state.unanswered) is int
            and 0 <= state.unanswered <= 3
            and type(state.asleep) is bool
            and isinstance(state.scenes, list)
            and all(isinstance(s, str) for s in state.scenes)
        ):
            raise ValueError
        return Life(**{**data, "scenes": tuple(state.scenes)})

    return read("life_state", Life(), parse)


def load_tracks():
    def parse(data):
        rows = data["tracks"]
        if not isinstance(rows, list) or len(rows) > 100:
            raise ValueError
        for t in rows:
            if not (
                isinstance(t["what"], str)
                and isinstance(t["quote"], str)
                and number(t["said_at"])
                and t["status"] in ("open", "closed", "blocked")
                and all(v is None or number(v) for v in (t["ask_after"], t["asked_at"]))
            ):
                raise ValueError
        return rows

    return read("tracks", [], parse)


def save_life(state):
    history_store.write_replacing(path("life_state"), asdict(state))


def save_tracks(tracks):
    history_store.write_replacing(path("tracks"), {"tracks": tracks})


def clear():
    for name in ("life_state", "tracks"):
        path(name).unlink(missing_ok=True)
