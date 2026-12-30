"""Windows 單程序入口。登入只做一次，Gateway 重連沿用同一個對話。"""
import asyncio
import logging
import os
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
import discord

from agent import logger
from agent.config import AgentConfig
from agent.llm.providers import validate_backend
from agent.perception.rushia_appraisal import Appraiser

from .audit import Audit
from .database import Database, erase
from .inbox import Inbox
from .sender import Sender
from .session import BotSession

ROOT = Path(__file__).resolve().parents[3]
DATA = ROOT / "data" / "discord" / "chat.sqlite3"
LOG = ROOT / "logs" / "runtime" / "discord.log"


def settings():
    token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    owner = os.getenv("DISCORD_OWNER_ID", "").strip()
    if not token or not (owner.isascii() and owner.isdecimal() and 0 < int(owner) < 2**64):
        raise ValueError("Discord")
    config = AgentConfig()
    validate_backend(config)
    backend = config.backend.lower().strip()
    if not backend or backend == "mock":
        raise ValueError("LLM_BACKEND")
    if backend == "vllm":
        url = urlsplit(os.environ["AI_API_URL"].strip())
        if not url.hostname or url.username or not os.getenv("AI_MODEL", "").strip():
            raise ValueError("vLLM")
        if url.scheme != "https" and not (
            url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1", "::1")
        ):
            raise ValueError("HTTPS")
    return token, int(owner), config


@contextmanager
def exclusive(folder):
    import msvcrt

    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "service.lock").open("a+b") as handle:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


class Gateway(discord.Client):
    def __init__(self):
        intents = discord.Intents.none()
        intents.dm_messages = True
        super().__init__(intents=intents, max_messages=None)
        self.inbox = None

    def dispatch(self, event, /, *args, **kwargs):
        # SDK 依序派發，先同步保留重播的 ID 和撤回，再處理 RESUMED。
        if self.inbox:
            if event == "message":
                self.inbox.accept(args[0])
            elif event in ("ready", "resumed", "disconnect"):
                self.inbox.connection(event != "disconnect")
        super().dispatch(event, *args, **kwargs)


async def bind(client, sender, token, owner):
    # 連上 Gateway 後不再發 SDK REST 請求，限流期間不得另開送件路徑。
    async with sender.setup():
        await client.login(token)
        channel = await client.create_dm(discord.Object(id=owner))
        bot = client.user.id
        if (bot == owner or not isinstance(channel, discord.DMChannel)
                or [r.id for r in channel.recipients] != [owner] or channel.me.id != bot):
            raise ValueError("DM")
        sender.bind(bot, channel.id)
        return owner, bot, channel.id


async def supervise(client, inbox):
    client.inbox = inbox
    worker = asyncio.create_task(inbox.run())
    gateway = asyncio.create_task(client.connect())
    try:
        done, _ = await asyncio.wait((worker, gateway), return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        inbox.shutdown()
        try:
            async with asyncio.timeout(50):
                await asyncio.shield(worker)
        finally:
            worker.cancel()
            gateway.cancel()
            await asyncio.gather(worker, gateway, return_exceptions=True)
            await client.close()


async def serve(token, owner, config, audit):
    db, appraiser = Database(DATA), Appraiser()
    clean = False
    inbox = None
    try:
        async with Gateway() as client, aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=15)
        ) as http:
            sender = Sender(http, token)
            binding = await bind(client, sender, token, owner)
            restored = await db.call(db.open, binding, config, time.time())
            warm = not await asyncio.to_thread(appraiser.warm_up)
            audit("warmup", degraded=not warm)
            session = BotSession(config, restored, db, sender, audit, appraiser=appraiser, warm=warm)
            inbox = Inbox(session, binding, (token, os.getenv("AI_API_KEY"), os.getenv("GOOGLE_API_KEY")))
            try:
                await supervise(client, inbox)
            except asyncio.CancelledError:
                clean = True
                raise
            clean = True
    finally:
        appraiser.close()
        await db.close(clean)
    return inbox.erase


def run():
    # 專用程序不轉發 SDK、模型或網路例外文字。
    logging.disable(logging.CRITICAL)
    audit = None
    try:
        token, owner, config = settings()
        with exclusive(DATA.parent):
            audit = Audit(LOG)
            sink = logger.error_sink.set(lambda kind: audit("error", error=kind))
            try:
                purge = asyncio.run(serve(token, owner, config, audit))
            except Exception as exc:
                audit("fatal", error=type(exc).__name__)
                raise
            finally:
                logger.error_sink.reset(sink)
                audit.close()
            if purge:
                erase(DATA, LOG)
    except KeyboardInterrupt:
        return
    except Exception as exc:
        print(f"Discord 服務未能繼續，請檢查設定、連線、程序鎖和儲存。({type(exc).__name__})",
              file=sys.stderr)
        raise SystemExit(1) from None
