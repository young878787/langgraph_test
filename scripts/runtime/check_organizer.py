"""R2 單獨使用實際 vLLM；按沉默或十五輪分批。"""

from datetime import datetime, timedelta

import support  # noqa: F401

from agent.config import AgentConfig
from agent.events.line import Line
from agent.scenarios import CASES
from agent.tracking.organize import Ask, organize


def check(config, key):
    start = datetime(2026, 12, 23, 21)
    lines = CASES[key]
    tracks = []
    for a, b in [(0, 9), (9, 24), (24, 25)] if key == "L1" else [(0, len(lines))]:
        batch = [
            (start.timestamp() + i * 25 + (575 if i >= 9 else 0), lines[i])
            for i in range(a, b)
        ]
        plan, tracks = organize(
            config, Ask(batch[-1][0], batch, tracks, Line(), "看窗外下雨")
        )
        quiet = plan["quiet"]
        if quiet != (key == "S5" or b == 25):
            return f"第 {b} 輪 quiet={quiet}"
        if key == "S5" and tracks:
            return "多出事項"
        if key == "S4" and not (
            len(tracks) == 1
            and tracks[0]["status"] == "blocked"
            and "電影" in tracks[0]["what"]
        ):
            return f"電影異常 {tracks}"
        if key == "L1":
            jobs = [t for t in tracks if "面試" in t["what"]]
            if not (
                len(jobs) == 1
                and jobs[0]["quote"] == lines[0]
                and jobs[0]["status"] == "open"
                and (jobs[0]["ask_after"] or 0)
                >= (start + timedelta(hours=17)).timestamp()
            ):
                return f"第 {b} 輪面試異常 {jobs}"
    return ""


if __name__ == "__main__":
    config = AgentConfig(backend="vllm")
    failed = False
    for key in ("S4", "S5", "L1"):
        passed = 0
        for i in range(10):
            try:
                reason = check(config, key)
            except Exception as exc:
                reason = type(exc).__name__
            if reason:
                print(key, i + 1, reason)
            else:
                passed += 1
        print(key, passed, "/ 10")
        failed |= passed < 9
    raise SystemExit(int(failed))
