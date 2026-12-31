import asyncio
import sys
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent import affect_store, history_store
from agent.events import line
from agent.runtime.loop import Loop
from agent.runtime.replay import Replay

MARK = "（主動開口，對方沒有新發言）"


@contextmanager
def running(say=None, limit=None):
    """離線的 Session，存檔隔離。run.lines 記下每次主動生成的時刻與訊息；say 指定台詞，回傳 None 用替身原本的。

    limit 固定每次的拍數上限，給只測其他機制的測試用；不給就依互動意願與輪數。
    """
    with (
        tempfile.TemporaryDirectory() as tmp,
        patch.object(history_store, "HISTORY_PATH", Path(tmp) / "chat.json"),
        patch.object(affect_store, "AFFECT_PATH", Path(tmp) / "affect.json"),
        patch.object(line, "limit", (lambda *_: limit) if limit else line.limit),
    ):
        output = []
        run = Replay("S5", False, output.append)
        run.printed = output
        run.lines = []
        stream = run.provider.stream

        def capture(messages, *args):
            if messages[-1]["content"].startswith(MARK):
                run.lines.append((run.now, messages))
            text = say(messages) if say else None
            yield from [text] if text else stream(messages, *args)

        run.provider.stream = capture
        yield run


def spoken(run):
    """實際寫進歷史的主動台詞。"""
    return [m for m in run.session.state["conversation_history"] if "event" in m]


async def beats_due(run):
    """先讓編排跑完，回傳每一拍的到期時刻（假設前一句準時說出口）。"""
    await run.until(run.now)
    at, times = run.session.line.since, []
    for beat in run.session.line.beats:
        at += beat.after
        times.append(at)
    return times


async def interrupt(run, stage, text, seconds):
    """常駐迴圈配自動前進的假時鐘，在 stage 送出 text，再跑到 seconds 秒後離開。

    stage：organizing、generating 停在背景執行緒內；ready 是已備好未到期；due 與到期同時送出。
    """
    session, loop, events = run.session, Loop(run.session), asyncio.get_running_loop()
    reached, release = asyncio.Event(), threading.Event()
    delay, end, made, sending = session.delay, run.now + seconds, [], []

    def hold(name, fn):
        def call(*args):
            if name == stage and not reached.is_set():
                events.call_soon_threadsafe(reached.set)
                release.wait(5)
            result = fn(*args)
            made.append(name)
            return result

        return call

    def wait():
        left = delay()
        if "generating" in made and stage in ("ready", "due") and not reached.is_set():
            reached.set()
            if stage == "ready":
                return 60
            sending.append(asyncio.create_task(loop.submit(text)))
        elif run.now + left > end:
            sending.append(asyncio.create_task(loop.submit("quit")))
            return 60
        run.now += left
        return 0

    session.delay = wait
    session.hook.organize = hold("organizing", session.hook.organize)
    session.generate = hold("generating", session.generate)
    task = asyncio.create_task(loop.run())
    try:
        await asyncio.wait_for(reached.wait(), 5)
        if stage != "due":
            await loop.submit(text)
        release.set()
        await asyncio.wait_for(task, 5)
        await asyncio.gather(*sending)
    finally:
        release.set()
        task.cancel()
        session.delay = delay
    return loop
