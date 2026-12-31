"""假時間、模型與平台。測試載入 config 前先隔離 .env。"""
import asyncio
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]

with patch("dotenv.load_dotenv", return_value=False):
    from scripts.chat.support import ATTACK, FakeAppraiser
    from scripts.runtime.support import beats_due as beats_due
    from scripts.runtime.support import running


class Platform:
    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.sent = []

    async def send(self, text):
        self.started.set()
        await self.release.wait()
        self.sent.append(text)
        return text


def scenario():
    return running()


def appraiser():
    return FakeAppraiser({"嗨": ATTACK})
