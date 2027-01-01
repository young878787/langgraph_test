import asyncio
import logging

from agent.llm.transport import run_background


class AfterReply:
    """保留還沒整理的原話，並在背景執行一次編排。何時執行、失敗幾次由 Session 決定。"""

    def __init__(self, organize):
        self.organize = organize
        self.pending = []
        self.calls = 0
        # 最近一次失敗的類型與模型原始輸出，只供紀錄。
        self.error = self.raw = ""

    def register(self, at, text):
        self.pending.append((at, text))
        self.pending = self.pending[-20:]

    async def run(self, ask):
        self.calls += 1
        try:
            async with asyncio.timeout(10):
                result = await run_background(self.organize, ask)
        except Exception as exc:
            self.error, self.raw = type(exc).__name__, getattr(exc, "raw", "")
            logging.getLogger(__name__).warning("編排失敗 %s", self.error)
            return None
        self.pending.clear()
        return result
