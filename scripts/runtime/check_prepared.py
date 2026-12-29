"""主動台詞的真實模型驗收，單獨使用實際 vLLM。通過標準見計畫 2026-12-29-prepared-proactive-lines §3.2。

.venv/Scripts/python.exe -B scripts/runtime/check_prepared.py ready     R1 準時，約 2 分鐘
.venv/Scripts/python.exe -B scripts/runtime/check_prepared.py content   R2 內容，約 8 分鐘，全文印在標準輸出
.venv/Scripts/python.exe -B scripts/runtime/check_prepared.py reply     R3 首字，約 2 分鐘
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

    async def say(self, text):
        """回傳從送出到第一段文字的秒數；沒有回覆算無限大。"""
        first = []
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
        return upcoming[1] if upcoming and self.session.step == 0 else None


async def ready():
    """R1：整理加生成的秒數，以及到期至顯示的秒數。"""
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
            elif fresh and session.step == 3:
                notes.append(session.decisions[-1][1])
                settled.set()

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
            if at := live.due():
                settled.clear()
                await live.skip_to(at - life.LEAD)
                await asyncio.wait_for(settled.wait(), 60)
        await live.loop.submit("quit")
        await task
    print(f"整理＋生成 {len(took)} 次：{summary(took)}")
    print(f"到期至顯示或丟棄 {len(lags)} 次：{summary(lags)}")
    print("結果", {note: notes.count(note) for note in dict.fromkeys(notes)})
    return (
        len(took) == SAMPLES
        and max(took) <= life.LEAD
        and max(lags) <= 0.1
        and "生成失敗" not in notes
    )


async def group(stage):
    """R3：在 stage 開始 0.2 秒後送出訊息，量那一則回覆的首字。stage 為空就是沒有背景工作。"""
    firsts = []
    with opened("L1") as run:
        live = Live(run)
        session, reached = live.session, asyncio.Event()
        events = asyncio.get_running_loop()
        hit = []

        def signal(name, fn):
            def call(*args):
                if name == stage:
                    hit.append(name)
                    events.call_soon_threadsafe(reached.set)
                return fn(*args)

            return call

        # 量取消生成時不必真的整理，省下等待；被取消的生成與之後的回覆都是真的。
        session.hook.organize = (
            (lambda lines, tracks: (False, tracks))
            if stage == "生成"
            else signal("整理", session.hook.organize)
        )
        session.generate = signal("生成", session.generate)
        prepare = session.prepare

        async def ended():
            await prepare()
            reached.set()

        session.prepare = ended
        task = asyncio.create_task(live.loop.run())
        await live.say("嗨")
        for text in LINES * 2:
            if len(firsts) == SAMPLES:
                break
            hit.clear()
            reached.clear()
            if stage and (at := live.due()):
                await live.skip_to(at - life.LEAD)
                await asyncio.wait_for(reached.wait(), 60)
                await asyncio.sleep(0.2)
            running = live.loop.background is not None
            seconds = await live.say(text)
            if not stage or (hit and running):
                firsts.append(seconds)
        await live.loop.submit("quit")
        await task
    p95 = np.percentile(firsts, 95, method="higher")
    print(f"{stage or '無背景'} {len(firsts)} 次：{summary(firsts)}")
    return len(firsts) == SAMPLES and p95 < 3


def summary(values):
    if not values:
        return "沒有樣本"
    middle, high = (np.percentile(values, p, method="higher") for p in (50, 95))
    return f"中位 {middle:.3f}、P95 {high:.3f}、最大 {max(values):.3f} 秒"


async def reply():
    # 同時跑會互相搶 vLLM，三組依序量。
    return all([await group(stage) for stage in ("", "整理", "生成")])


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
                    step, result = session.step, session.ready[1]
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
    part = {"ready": ready, "content": content, "reply": reply}[sys.argv[1]]
    raise SystemExit(int(not asyncio.run(part())))
