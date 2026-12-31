import json
import math
from dataclasses import asdict

from agent import history_store
from agent.events.life import Life
from agent.events.line import Beat, Line, Promise, Said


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


def parse_life(data):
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


def load_life():
    return read("life_state", Life(), parse_life)


def parse_line(data):
    state = Line(
        **{
            **data,
            "beats": tuple(Beat(**b) for b in data["beats"]),
            "promises": tuple(Promise(**p) for p in data["promises"]),
            "said": tuple(Said(**s) for s in data["said"]),
            # 舊存檔沒有這一欄。
            "dropped": tuple(Beat(**b) for b in data.get("dropped", ())),
        }
    )
    beats = (*state.beats, *state.dropped)
    numbers = [b.after for b in beats]
    numbers += [n for p in state.promises for n in (p.said_at, p.due)]
    numbers += [s.at for s in state.said]
    numbers += [n for n in (state.since, state.shown) if n is not None]
    texts = [state.thread, state.doing, *(s.text for s in state.said)]
    texts += [t for b in beats for t in (b.do, b.note)]
    texts += [t for p in state.promises for t in (p.what, p.quote, p.note)]
    if not (
        all(number(n) for n in numbers)
        and all(isinstance(t, str) for t in texts)
        and all(
            type(n) is int and n >= 0 for n in (state.step, state.turns, state.failed)
        )
        and all(type(b) is bool for b in (state.planned, state.asked))
    ):
        raise ValueError
    return state


def load_line():
    return read("line", Line(), parse_line)


def parse_tracks(data):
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


def load_tracks():
    return read("tracks", [], parse_tracks)


def save_life(state):
    history_store.write_replacing(path("life_state"), asdict(state))


def save_tracks(tracks):
    history_store.write_replacing(path("tracks"), {"tracks": tracks})


def save_line(state):
    history_store.write_replacing(path("line"), asdict(state))


def clear():
    for name in ("life_state", "tracks", "line"):
        path(name).unlink(missing_ok=True)
