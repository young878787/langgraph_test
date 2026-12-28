import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import support  # noqa: F401

from agent import history_store
from agent.runtime import store
from agent.runtime.hooks import AfterReply
from agent.tracking.tracks import memory, select, update


class Tracks(unittest.IsolatedAsyncioTestCase):
    async def test_once(self):
        fn = Mock(side_effect=ValueError)
        hook = AfterReply(fn)
        await hook.run(1, [])
        fn.assert_not_called()
        hook.register(1, "明天面試")
        with self.assertLogs():
            self.assertIsNone(await hook.run(1, []))
        self.assertIsNone(await hook.run(1, []))
        self.assertEqual(fn.call_count, 1)
        self.assertTrue(hook.pending)
        started = asyncio.Event()

        async def wait(*args):
            started.set()
            await asyncio.Event().wait()

        with patch("asyncio.to_thread", wait):
            task = asyncio.create_task(hook.run(2, []))
            await started.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertIsNone(await hook.run(2, []))
        self.assertEqual(hook.calls, 2)
        fn.side_effect = None
        fn.return_value = (True, [])
        self.assertEqual(await hook.run(3, []), (True, []))
        self.assertFalse(hook.pending)

    def test_changes(self):
        lines = [(1, "明天面試"), (2, "改後天"), (3, "別問"), (4, "結束了")]
        item = dict(what="面試", quote="面試啊", status="open")
        self.assertEqual(update([], [item], lines), [])
        opened = update([], [dict(item, quote="明天面試")], lines)
        moved = update(
            opened,
            [dict(item, id=1, quote="改後天", ask_after="2026-12-25T14:00")],
            lines,
        )
        self.assertEqual(len(moved), 1)
        self.assertEqual(moved[0]["said_at"], 2)
        self.assertIn("面試", memory(select(moved, 3), 3))
        for status, quote in (("closed", "結束了"), ("blocked", "別問")):
            done = update(moved, [dict(item, id=1, status=status, quote=quote)], lines)
            self.assertEqual(select(done, 3), [])
            with (
                tempfile.TemporaryDirectory() as folder,
                patch.object(history_store, "HISTORY_PATH", Path(folder) / "chat.json"),
            ):
                store.save_tracks(done)
                self.assertEqual(store.load_tracks(), done)
                store.clear()
                self.assertEqual(store.load_tracks(), [])


if __name__ == "__main__":
    unittest.main()
