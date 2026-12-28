import asyncio
import unittest
from unittest.mock import AsyncMock, Mock

import support  # noqa: F401

from agent.runtime.loop import Loop


class LoopTests(unittest.IsolatedAsyncioTestCase):
    async def test_priority(self):
        for phase in ("scheduled", "generating", "ready"):
            session = Mock()
            loop = Loop(session)
            session.delay.return_value = 0
            session.deliver = AsyncMock()
            sent = []

            async def due(phase=phase, loop=loop):
                if phase == "ready":
                    pending = asyncio.create_task(loop.submit("a"))
                    self.assertFalse(pending.done())
                    return "late"
                await loop.submit("a")
                await asyncio.Event().wait()

            async def handle(text, loop=loop, sent=sent):
                if text == "a":
                    await loop.submit("b")
                    await loop.submit("quit")
                sent.append(text)

            session.handle = handle
            session.due = due
            if phase == "scheduled":
                await loop.submit("a")
            await asyncio.wait_for(loop.run(), 2)
            self.assertEqual(sent, ["a", "b"])
            session.deliver.assert_not_awaited()
            session.leave.assert_called_once()
            self.assertIsNone(loop.background)
            self.assertEqual(asyncio.all_tasks(), {asyncio.current_task()})


if __name__ == "__main__":
    unittest.main()
