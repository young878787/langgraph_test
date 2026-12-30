import asyncio
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import fixtures  # noqa: F401  隔離 dotenv
import aiohttp
import discord
from aiohttp import web

from agent.discord_bot import sender
from agent.discord_bot.gateway import bind
from agent.discord_bot.sender import Sender, split


class Transport(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        # Windows Python 3.11 Proactor 關閉 loopback server 可能出現 WinError 10022。
        if hasattr(asyncio, "WindowsSelectorEventLoopPolicy"):
            cls.addClassCleanup(asyncio.set_event_loop_policy, asyncio.get_event_loop_policy())
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    async def asyncSetUp(self):
        self.posts = []
        self.actions = []
        app = web.Application()
        app.router.add_post("/channels/33/messages", self.post)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        self.enterContext(patch.object(sender, "API", f"http://127.0.0.1:{runner.addresses[0][1]}"))
        http = await self.enterAsyncContext(aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=2)))
        self.client = Sender(http, "fake-token")
        self.client.bind(22, 33)
        self.cancel = asyncio.Event()

    async def post(self, request):
        self.posts.append(await request.json())
        action = self.actions.pop(0)
        if callable(action):
            action = await action()
        if isinstance(action, int):
            action = web.json_response(dict(channel_id="33", author=dict(id="22"),
                                            id="77", content="平台內容"), status=action)
        return action

    async def send(self):
        return await self.client.send("測試", "key", lambda: True, self.cancel)

    def test_split(self):
        for text in ("你。" + "我"*2000, "a\n"*2000, "🌙"*2000, "a"*2000+"b"):
            parts = list(split(text))
            self.assertEqual("".join(parts), text)
            self.assertTrue(all(0 < len(p.encode("utf-16-le")) <= 4000 for p in parts))
        self.assertEqual(next(split("你好。" + "我"*2000)), "你好。")

    async def test_single_post_on_errors(self):
        for status, reason in [(500, "unknown"), (401, "unauthorized"), (403, "forbidden"),
                               (400, "rejected"), (302, "unknown")]:
            self.actions.append(status)
            self.assertEqual(await self.send(), (None, reason))
        for key, value in [("author", {"id": "1"}), ("channel_id", "2"), ("content", ""),
                           ("id", None), ("id", "0")]:
            data = dict(channel_id="33", author=dict(id="22"), id="77", content="送達")
            data[key] = value
            self.actions.append(web.json_response(data))
            self.assertEqual(await self.send(), (None, "unknown"))
        self.assertEqual(len(self.posts), 10)

    async def test_retry_once_and_payload(self):
        def limited():
            return web.json_response({"retry_after": 0.01}, status=429)
        self.actions = [limited(), 200, limited(), limited()]
        receipt, code = await self.send()
        self.assertEqual((receipt.content, code), ("平台內容", "ok"))
        self.assertEqual(self.posts[0], self.posts[1])
        self.assertEqual(self.posts[0]["allowed_mentions"], {"parse":[]})
        self.assertEqual(self.posts[0]["flags"], 4)
        self.assertTrue(self.posts[0]["enforce_nonce"])
        self.assertEqual(await self.send(), (None, "rate_limited"))
        self.assertEqual(len(self.posts), 4)

    async def test_revoke_during_global_limit_then_bind_and_send(self):
        reached = asyncio.Event()
        wait = self.client.wait

        async def capture(cancel):
            if self.client.until:
                reached.set()
            await wait(cancel)

        self.client.wait = capture
        self.actions = [web.json_response({"retry_after": 0.08, "global": True}, status=429,
                                         headers={"Retry-After":"0.08"}), 200]
        task = asyncio.create_task(self.send())
        await asyncio.wait_for(reached.wait(), 2)
        self.cancel.set()
        self.assertEqual(await task, (None, "cancelled"))
        self.assertEqual(len(self.posts), 1)
        channel = Mock(spec=discord.DMChannel, id=33, recipients=[SimpleNamespace(id=11)],
                       me=SimpleNamespace(id=22))
        client = SimpleNamespace(user=channel.me, create_dm=AsyncMock(return_value=channel))

        async def login(token):
            self.assertGreaterEqual(time.monotonic(), self.client.until)
            self.assertTrue(self.client.lock.locked())

        client.login = login
        self.assertEqual(await bind(client, self.client, "fake-token", 11), (11,22,33))
        self.cancel.clear()
        self.assertEqual((await self.send())[1], "ok")
        channel.recipients = []
        with self.assertRaises(ValueError):
            await bind(client, self.client, "fake-token", 11)

    async def test_early_timer_wakeup_rechecks_deadline(self):
        clock = SimpleNamespace(monotonic=Mock(side_effect=[1.0, 1.999, 2.0]),
                                get_clock_info=time.get_clock_info)
        cancel = Mock(is_set=Mock(return_value=False), wait=AsyncMock(side_effect=TimeoutError))
        with patch.object(sender, "time", clock):
            self.client.until = 2
            await self.client.wait(cancel)
        self.assertEqual(cancel.wait.await_count, 2)

    async def test_cooldown_from_remaining(self):
        self.actions = [web.json_response({}, status=400, headers={
            "X-RateLimit-Remaining":"0", "X-RateLimit-Reset-After":"30"})]
        await self.send()
        self.assertGreater(self.client.until, time.monotonic()+25)
        self.cancel.set()
        self.assertEqual(await self.send(), (None, "cancelled"))
        self.assertEqual(len(self.posts), 1)


if __name__ == "__main__":
    unittest.main()
