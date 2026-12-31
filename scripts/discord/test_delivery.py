import asyncio
import unittest
from dataclasses import replace
from unittest.mock import patch

from fixtures import Platform, appraiser, scenario

from agent.graph import build_graph
from agent.perception import rushia_appraisal
from agent.runtime.loop import Loop


class Delivery(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_blocked_cli_submit(self):
        loop = Loop(None)
        for _ in range(32):
            await loop.submit("嗨")
        blocked = asyncio.create_task(loop.submit("嗨"))
        asyncio.get_running_loop().call_soon(blocked.cancel)
        with self.assertRaises(asyncio.CancelledError):
            await blocked
        self.assertEqual(loop.unread, loop.queue.qsize())

    async def test_literal_text(self):
        with patch.object(rushia_appraisal, "shared_appraiser", appraiser), scenario() as run:
            for text in ("reset", "quit", "exit", "hist", "tracks", "forget 1"):
                await run.session.say(text)
            self.assertEqual([t for t, _ in run.answers],
                             ["reset", "quit", "exit", "hist", "tracks", "forget 1"])

    async def test_receipt_before_writeback(self):
        with scenario() as run:
            for text, complete, outcome in [("", False, "failed"), ("首句。", False, "partial"),
                                            ("平台文字。", True, "ok")]:
                heard = []

                async def receipt(state, text=text, complete=complete, heard=heard):
                    self.assertEqual(state["conversation_history"], [])
                    heard.append(state["affect"])
                    return text, complete

                graph = build_graph(run.config, appraiser=appraiser(), clock=run.session.clock,
                                    provider=run.provider, deliver=receipt)
                result = await graph.ainvoke({**run.session.state, "user_input": "嗨"})
                self.assertEqual(result["response_outcome"], outcome)
                self.assertEqual(result["response"], text)
                self.assertTrue(result["performance_output"])
                if text:
                    self.assertEqual(result["conversation_history"][-1]["content"], text)
                    self.assertFalse(result["affect"].can_vent)
                else:
                    self.assertEqual(result["conversation_history"], [])
                    self.assertEqual(result["affect"], heard[0])

    async def test_contact_counts_only_after_receipt(self):
        with scenario() as run:
            s = run.session
            s.life = replace(s.life, contact=run.now)
            await s.prepare()
            platform = Platform()

            async def send(name, result, items, note, plain):
                # 長聯絡沒有旁白，只顯示過了多久，不補她手上的活動。
                self.assertEqual((note, plain), ("過了一會兒", True))
                await platform.send(result["response"])
                return "真的送到了。", ""

            s.send_line = send
            task = asyncio.create_task(s.deliver())
            try:
                await asyncio.wait_for(platform.started.wait(), 1)
                self.assertEqual(s.life.unanswered, 0)
                self.assertFalse(s.state["conversation_history"])
            finally:
                platform.release.set()
                await task
            self.assertEqual(s.life.unanswered, 1)
            self.assertEqual(s.line.said[-1].text, "真的送到了。")


if __name__ == "__main__":
    unittest.main()
