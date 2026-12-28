import ast
import re
import unittest
from unittest.mock import patch

from support import ROOT

from agent.events import dialogue, life
from agent.events.base import Event
from agent.runtime.loop import dispatch


class Events(unittest.TestCase):
    def test_contract(self):
        handbook = (ROOT / "docs/guides/event-handbook.md").read_text(encoding="utf8")
        self.assertEqual(
            set(re.findall(r"^\| ([\w.]+) \|", handbook, re.M)) - {"名稱"},
            dialogue.NAMES | life.NAMES,
        )
        for module, other in ((dialogue, "life"), (life, "dialogue")):
            self.assertTrue(
                all(
                    n.startswith(module.__name__.split(".")[-1] + ".")
                    for n in module.NAMES
                )
            )
            tree = ast.parse(
                (
                    ROOT / "src/agent/events" / (module.__name__.split(".")[-1] + ".py")
                ).read_text(encoding="utf8")
            )
            for node in ast.walk(tree):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    self.assertNotIn(
                        other,
                        ast.unparse(node).split(" as ")[0].replace(".", " ").split(),
                    )

    def test_isolation(self):
        state = dialogue.Dialogue()
        with patch.object(life, "apply", side_effect=ValueError), self.assertLogs():
            self.assertEqual(
                dispatch(life.Life(), Event("life.woke_up", 0, 1)), life.Life()
            )
            state = dispatch(state, Event("dialogue.user_returned", 0, 1))
        self.assertTrue(state.connected)
        for name in (
            "user_started",
            "user_paused",
            "reply_interrupted",
            "user_said",
            "reply_failed",
            "user_left",
        ):
            state = dispatch(state, Event("dialogue." + name, 1, 1))
            self.assertEqual(
                state.busy, name in ("user_started", "user_paused", "user_said")
            )
        with patch.object(dialogue, "apply", side_effect=ValueError), self.assertLogs():
            self.assertEqual(dispatch(state, Event("dialogue.user_said", 1, 1)), state)
            self.assertTrue(
                dispatch(
                    life.Life(), Event("life.sleep_started", 1, 1), 23, 7, None
                ).asleep
            )


if __name__ == "__main__":
    unittest.main()
