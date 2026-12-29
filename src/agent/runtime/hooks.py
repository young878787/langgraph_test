import asyncio
import logging

from agent.llm.transport import run_background


class AfterReply:
    def __init__(self, organize):
        self.organize = organize
        self.pending = []
        self.last = -1
        self.calls = 0

    def register(self, at, text):
        self.pending.append((at, text))
        self.pending = self.pending[-20:]

    async def run(self, turn_id, tracks):
        if not self.pending or turn_id <= self.last:
            return None
        self.last = turn_id
        self.calls += 1
        try:
            async with asyncio.timeout(10):
                result = await run_background(
                    self.organize, list(self.pending), list(tracks)
                )
        except Exception as exc:
            logging.getLogger(__name__).warning("整理失敗 %s", type(exc).__name__)
            return None
        self.pending.clear()
        return result
