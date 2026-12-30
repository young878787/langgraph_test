"""所有 Create Message 共用此出口。SDK 登入和核對 DM 也在同一把鎖內。"""
import asyncio
import math
import secrets
import time
from contextlib import asynccontextmanager

import aiohttp

from .database import Receipt

API = "https://discord.com/api/v10"
LIMIT = 2000


def split(text):
    """保留標點、換行與空白。避免把代理對拆成兩段。"""
    while text:
        size = end = boundary = 0
        for ch in text:
            size += 2 if ord(ch) > 65535 else 1
            if size > LIMIT:
                end = boundary or end
                break
            end += 1
            if ch in "。！？!?…；，、\n":
                boundary = end
        yield text[:end]
        text = text[end:]


def nonce():
    return secrets.token_hex(12)


def seconds(value, fallback=0):
    try:
        n = float(value)
        if math.isfinite(n) and n >= 0:
            return n
    except (ValueError, TypeError):
        pass
    return fallback


class Sender:
    def __init__(self, http, token):
        self.http = http
        self.headers = {"Authorization": "Bot " + token}
        self.lock = asyncio.Lock()
        self.until = 0
        self.bot = self.channel = None

    def bind(self, bot, channel):
        self.bot, self.channel = str(bot), str(channel)

    async def wait(self, cancel):
        # Windows 計時器可能提早喚醒。每次喚醒都核對真正的冷卻截止時間。
        while not cancel.is_set() and (delay := self.until - time.monotonic()) > 0:
            try:
                async with asyncio.timeout(delay + time.get_clock_info("monotonic").resolution):
                    await cancel.wait()
            except TimeoutError:
                continue

    @asynccontextmanager
    async def setup(self):
        async with asyncio.timeout(60), self.lock:
            await self.wait(asyncio.Event())
            yield

    def cool(self, delay):
        self.until = max(self.until, time.monotonic() + delay)

    async def send(self, text, key, valid, cancel):
        payload = dict(content=text, nonce=key, enforce_nonce=True,
                       allowed_mentions={"parse": []}, flags=4)
        url = f"{API}/channels/{self.channel}/messages"
        in_flight = False
        try:
            async with asyncio.timeout(15), self.lock:
                # 僅明確 429 可重試，前一次的冷卻亦適用下一件。
                for _ in range(2):
                    await self.wait(cancel)
                    if cancel.is_set() or not valid():
                        return None, "cancelled"
                    in_flight = True
                    async with self.http.post(url, headers=self.headers, json=payload,
                                              allow_redirects=False) as response:
                        status, headers = response.status, response.headers
                        if headers.get("X-RateLimit-Remaining") == "0":
                            self.cool(seconds(headers.get("X-RateLimit-Reset-After"), 1))
                        if status == 429:
                            in_flight = False
                            delay = seconds(headers.get("Retry-After"))
                            try:
                                body = await response.json()
                                delay = max(delay, seconds(body.get("retry_after")))
                            finally:
                                self.cool(delay or 1)
                            continue
                        if status == 401:
                            return None, "unauthorized"
                        if status == 403:
                            return None, "forbidden"
                        if 400 <= status < 500:
                            return None, "rejected"
                        if not 200 <= status < 300:
                            return None, "unknown"
                        body = await response.json()
                        message, content = body["id"], body["content"]
                        if (body["channel_id"] != self.channel or body["author"]["id"] != self.bot
                                or not isinstance(message, str) or not message.isascii()
                                or not message.isdecimal() or not 0 < int(message) < 2**64
                                or not isinstance(content, str) or not content.strip()):
                            return None, "unknown"
                        return Receipt(message, content, time.time()), "ok"
                return None, "rate_limited"
        except (TimeoutError, aiohttp.ClientError, OSError, ValueError, KeyError, TypeError, AttributeError):
            return None, "unknown" if in_flight else "failed"
