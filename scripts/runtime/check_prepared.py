"""主動台詞的真實模型驗收，單獨使用實際 vLLM。通過標準見計畫 2026-12-29-prepared-proactive-lines §3.2。

.venv/Scripts/python.exe -B scripts/runtime/check_prepared.py ready     R1 準時，約 2 分鐘
.venv/Scripts/python.exe -B scripts/runtime/check_prepared.py content   R2 內容，約 8 分鐘，全文印在標準輸出
R3 首字改由 check_line.py reply 量測。
"""

import asyncio
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import numpy as np
import support  # noqa: F401

from agent import affect_store, history_store
from agent.events import life
from agent.perception.rushia_appraisal import shared_appraiser
from agent.runtime.loop import Loop
from agent.runtime.replay import Replay
from agent.scenarios import CASES

SAMPLES = 20
LINES = CASES["L1"][:24]


@contextmanager
def opened(key, output=lambda text: None):
    with (
        tempfile.TemporaryDirectory() as tmp,
        patch.object(history_store, "HISTORY_PATH", Path(tmp) / "chat.json"),
        patch.object(affect_store, "AFFECT_PATH", Path(tmp) / "affect.json"),
    ):
        yield Replay(key, True, output)


class Live:
    """真的常駐迴圈與真的等待，只把空等的時間快轉掉。"""

    def __init__(self, run):
        self.run = run
        self.session = run.session
        self.loop = Loop(run.session)
        self.shift = run.now - time.time()
        self.session.clock = lambda: time.time() + self.shift
        self.session.show_history = lambda state: None
        self.arranged = asyncio.Event()
        plan = self.session.plan

        async def arrange():
            await plan()
            if self.session.planning_at() is None:
                self.arranged.set()

        self.session.plan = arrange

    async def say(self, text):
        """回傳從送出到第一段文字的秒數；沒有回覆算無限大。"""
        first = []
        self.arranged.clear()
        self.run.inject = lambda: first.append(time.perf_counter())
        started = time.perf_counter()
        await self.loop.submit(text)
        await self.loop.queue.join()
        return first[0] - started if first else float("inf")

    async def skip_to(self, at):
        """快轉到 at。hist 只用來叫醒迴圈重算期限，不影響台詞。"""
        self.shift += at - self.session.clock()
        await self.loop.submit("hist")

    def due(self):
        upcoming = self.session.upcoming(self.session.clock())
        return upcoming[1] if upcoming and self.session.line.step == 0 else None

    async def planned(self):
        """等回覆後的編排做完。"""
        await asyncio.wait_for(self.arranged.wait(), 60)


async def ready():
    """R1：生成的秒數，以及到期至顯示的秒數。"""
    took, lags, notes = [], [], []
    with opened("L1") as run:
        live = Live(run)
        session, settled = live.session, asyncio.Event()
        prepare, confirm = session.prepare, session.confirm

        async def timed():
            fresh = not session.ready
            started = time.perf_counter()
            await prepare()
            if fresh and session.ready:
                took.append(time.perf_counter() - started)
                if took[-1] < life.LEAD:
                    live.shift += session.target[1] - session.clock() - 0.2

        def finished():
            due = session.target[1]
            sent = confirm()
            lags.append(session.clock() - due)
            notes.append(session.decisions[-1][1])
            settled.set()
            return sent

        session.prepare, session.confirm = timed, finished
        task = asyncio.create_task(live.loop.run())
        for text in LINES:
            if len(took) == SAMPLES:
                break
            await live.say(text)
            await live.planned()
            if at := live.due():
                settled.clear()
                await live.skip_to(at - life.LEAD)
                await asyncio.wait_for(settled.wait(), 60)
        await live.loop.submit("quit")
        await task
    print(f"生成 {len(took)} 次：{summary(took)}")
    print(f"到期至顯示或丟棄 {len(lags)} 次：{summary(lags)}")
    print("結果", {note: notes.count(note) for note in dict.fromkeys(notes)})
    return (
        len(took) == SAMPLES
        and max(took) <= life.LEAD
        and max(lags) <= 0.1
        and "生成失敗" not in notes
    )


def summary(values):
    if not values:
        return "沒有樣本"
    middle, high = (np.percentile(values, p, method="higher") for p in (50, 95))
    return f"中位 {middle:.3f}、P95 {high:.3f}、最大 {max(values):.3f} 秒"


async def content():
    """R2：全文、被擋的台詞與自動判定。"""
    passed, made, blocked, failures = True, 0, [], []
    for index in range(1, 6):
        for key in ("S4", "S6", "L1"):
            print(f"\n## 第 {index} 次 {key}")
            with opened(key, print) as run:
                session, confirm = run.session, run.session.confirm
                rows = []

                def watched(session=session, confirm=confirm, rows=rows):
                    step, result = session.line.step, session.ready[1]
                    sent = confirm()
                    if result:
                        rows.append((step, result["response"], sent))
                        if not sent:
                            print(
                                f"（擋下：{session.decisions[-1][1]}）{result['response']}"
                            )
                    return sent

                session.confirm = watched
                ok = await run.run()
                if not ok:
                    failures.append((index, key, "自動判定"))
                made += len(rows)
                for step, text, sent in rows:
                    if not sent:
                        blocked.append(text)
                    elif step == 2 and (
                        any(word in text for word in ("你", "妳", "？", "?", "露西亞"))
                        or key == "L1"
                        and any(word in text for word in ("面試", "便當", "黃光"))
                    ):
                        failures.append((index, key, text))
                passed &= ok
    print(f"\n生成 {made} 句，擋下 {len(blocked)} 句：{blocked}")
    print("未通過", failures)
    return passed and not failures


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf8", line_buffering=True)
    print("六欄模型", shared_appraiser().warm_up() or "正常")
    part = {"ready": ready, "content": content}[sys.argv[1]]
    raise SystemExit(int(not asyncio.run(part())))
