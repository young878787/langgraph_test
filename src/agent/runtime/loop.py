"""單一消費者。輸入滿載等待，只有未送出的背景工作可以被取消。"""

import asyncio
import logging

from agent.events import dialogue, life


def dispatch(state, event, *settings):
    try:
        if event.name in dialogue.NAMES:
            return dialogue.apply(state, event)
        return life.apply(state, event, *settings)
    except Exception:
        logging.exception("略過事件 %s", event.name)
        return state


class Loop:
    def __init__(self, session):
        self.session = session
        self.queue = asyncio.Queue(maxsize=32)
        self.background = None
        self.revision = 0

    async def submit(self, text):
        self.revision += 1
        if self.background and not self.background.done():
            self.background.cancel()
        await self.queue.put(text)

    async def run(self):
        try:
            while True:
                try:
                    async with asyncio.timeout(self.session.delay()):
                        text = await self.queue.get()
                except TimeoutError:
                    revision = self.revision
                    self.background = asyncio.create_task(self.session.due())
                    try:
                        result = await self.background
                    except asyncio.CancelledError:
                        if asyncio.current_task().cancelling():
                            raise
                        self.session.discard()
                        continue
                    except Exception:
                        logging.exception("生命事件失敗")
                        self.session.discard()
                        continue
                    finally:
                        self.background = None
                    if revision == self.revision and self.queue.empty():
                        await self.session.deliver(result)
                    else:
                        self.session.discard()
                    continue
                try:
                    if text.lower() in ("quit", "exit"):
                        return
                    await self.session.handle(text)
                except Exception:
                    logging.exception("處理對話失敗")
                finally:
                    self.queue.task_done()
        finally:
            self.session.leave()
