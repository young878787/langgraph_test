import unittest
from unittest.mock import patch

from fixtures import appraiser, beats_due, scenario

from agent.events import line
from agent.perception import rushia_appraisal


class Baseline(unittest.IsolatedAsyncioTestCase):
    async def test_cli_output_and_state(self):
        """29bd4a3 的固定時鐘、Random(20) 與 S5 假模型；主動台詞上方多一行經過時間；AI 沒給旁白就只有時間。"""
        with patch.object(rushia_appraisal, "shared_appraiser", appraiser), scenario() as run:
            start = run.now
            await run.session.handle("嗨")
            [at] = await beats_due(run)
            await run.until(at)
            passed = line.elapsed(at - start)
            first = "第1句我有仔細聽到啦。你說的細節還真有意思。"
            second = "第2句我有仔細聽到啦。你說的細節還真有意思。"
            self.assertEqual(run.printed, [
                f"Wed 21:00:00 你：嗨\n露西亞：{first}", f"\n{passed}\n💬 露西亞: {second}",
            ])
            state = run.session.state
            self.assertEqual(state["conversation_history"], [
                dict(role="user", content="嗨"),
                dict(role="assistant", content=first),
                dict(role="assistant", content=second, event="life.silence_due", at=at),
            ])
            self.assertEqual(list(state["affect"].now.values()),
                             [0.0725, 0.121847578125, 0.55, 0.5725, 0.7, 0.39])
            self.assertEqual(run.session.life.last_interaction, start)
            self.assertEqual(run.session.life.unanswered, 0)


if __name__ == "__main__":
    unittest.main()
