"""P3：收音重啟，以及背景評分的等待、佇列、過期與斷線。全部用替身與 Event 控制，不靠真實時間。"""
from __future__ import annotations

import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_voice_perception import (  # noqa: E402
    ONE_TURN, SR, VALID_NORMAL_JUDGE, FakeRecognizer, FakeTurn, FakeVad, emotions, fake_emotion, finals, ones, pcm16,
)

from agent.config import AgentConfig  # noqa: E402
from agent.nodes import judge  # noqa: E402
from agent.perception import va_emotion, voice_session  # noqa: E402
from agent.perception.asr import StreamingSpeech  # noqa: E402
from agent.perception.voice_session import VoiceSession  # noqa: E402

TURN = pcm16(ONE_TURN)
SAFETY = 8  # 只防測試卡死；正常不會等到


class GatedScorer:
    """放行前不返回，並記下開始過幾次。"""

    def __init__(self) -> None:
        self.release, self.started, self.calls = threading.Event(), threading.Event(), 0

    def __call__(self, audio) -> dict:
        self.calls += 1
        self.started.set()
        self.release.wait(SAFETY)
        return fake_emotion(audio)


class VoiceCase(unittest.TestCase):
    def setUp(self) -> None:
        # 每個測試用自己的執行緒與名額，不受前一個測試影響。
        executor = ThreadPoolExecutor(max_workers=1)
        self.scorer = GatedScorer()
        for name, value in (("_EMOTION_EXECUTOR", executor),
                            ("_EMOTION_SLOTS", threading.BoundedSemaphore(getattr(voice_session, "MAX_EMOTIONS", 8)))):
            patcher = patch.object(voice_session, name, value, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(executor.shutdown)
        self.addCleanup(self.scorer.release.set)

    def start(self, scorer=None) -> VoiceSession:
        session = VoiceSession(lambda: StreamingSpeech(FakeRecognizer(), FakeVad(), FakeTurn(0.9)),
                               scorer or self.scorer)
        self.assertTrue(session.start_capture())
        return session

    def without_waiting(self, call):
        """在另一條執行緒呼叫；評分還卡著時就必須返回。"""
        result = []
        thread = threading.Thread(target=lambda: result.append(call()), daemon=True)
        thread.start()
        thread.join(2)
        blocked = thread.is_alive()
        self.scorer.release.set() if blocked else None
        thread.join(SAFETY)
        self.assertFalse(blocked, "被背景評分卡住")
        return result[0]

    def finish_scoring(self) -> None:
        """放行並等背景工作全部做完（送一個空工作排在最後面）。"""
        self.scorer.release.set()
        voice_session._EMOTION_EXECUTOR.submit(int).result(SAFETY)


class RestartAfterLimitTests(VoiceCase):
    def test_capture_works_again_after_the_60_second_limit(self) -> None:
        session = self.start(fake_emotion)
        first = session.feed_pcm16(pcm16(0.5 * ones(60 * SR)))
        limited = [e for e in first if e["type"] == "unsubmitted"]
        self.assertEqual([e["reason"] for e in limited], ["limit"])
        self.assertEqual(finals(first), [])
        self.assertEqual(session.feed_pcm16(TURN), [])

        self.assertTrue(session.start_capture())
        second = session.feed_pcm16(TURN)
        self.assertEqual(len(finals(second)), 1)
        self.assertNotEqual(finals(second)[0]["utterance_id"], limited[0]["utterance_id"])
        self.assertFalse(any(e.get("utterance_id") == limited[0]["utterance_id"] for e in second))

    def test_restart_failure_after_the_limit_is_reported(self) -> None:
        session = self.start(fake_emotion)
        session.feed_pcm16(pcm16(0.5 * ones(60 * SR)))
        session.engine_factory = lambda: (_ for _ in ()).throw(RuntimeError("缺少本機模型檔"))
        self.assertFalse(session.start_capture())
        self.assertIn("缺少本機模型檔", session.error)

    def test_start_while_capturing_keeps_the_current_utterance(self) -> None:
        session = self.start(fake_emotion)
        half = len(TURN) // 4 * 2
        session.feed_pcm16(TURN[:half])
        self.assertTrue(session.start_capture())
        self.assertEqual(len(finals(session.feed_pcm16(TURN[half:]))), 1)


class EmotionQueueTests(VoiceCase):
    def test_off_returns_the_last_sentence_without_waiting(self) -> None:
        session = self.start()
        session.feed_pcm16(pcm16(0.5 * ones(3200)))
        events = self.without_waiting(session.stop_capture)
        self.assertEqual([e["type"] for e in events][-2:], ["final", "capture_stopped"])
        self.assertEqual(session.poll_events(), [])
        self.finish_scoring()
        self.assertEqual([e["utterance_id"] for e in emotions(session.poll_events())],
                         [finals(events)[0]["utterance_id"]])
        self.assertEqual(session.poll_events(), [])

    def test_40_sentences_never_exceed_the_queue_and_every_final_arrives(self) -> None:
        session = self.start()
        events, deepest = [], 0
        for _ in range(40):
            events += session.feed_pcm16(TURN)
            deepest = max(deepest, voice_session._EMOTION_EXECUTOR._work_queue.qsize())
        self.assertEqual(len(finals(events)), 40)
        rejected = emotions(events)
        self.assertEqual(len(rejected), 40 - voice_session.MAX_SESSION_EMOTIONS)
        self.assertTrue(all("滿載" in e["error"] and e["scores"] == {} for e in rejected))
        self.assertLessEqual(deepest, voice_session.MAX_SESSION_EMOTIONS)
        self.finish_scoring()
        scored = emotions(session.poll_events())
        # 先到的四句有結果，之後被拒收的不會再補；每句恰好一個事件。
        self.assertEqual([e["utterance_id"] for e in scored],
                         [e["utterance_id"] for e in finals(events)[:voice_session.MAX_SESSION_EMOTIONS]])
        self.assertEqual(self.scorer.calls, voice_session.MAX_SESSION_EMOTIONS)
        # 名額有還回來。
        again = session.feed_pcm16(TURN)
        self.finish_scoring()
        again += session.poll_events()
        self.assertEqual([e["error"] for e in emotions(again)], [""])

    def test_finished_but_uncollected_results_do_not_count_as_full(self) -> None:
        for last_step in ("feed", "off"):
            with self.subTest(last_step=last_step):
                self.scorer.release.clear()
                session = self.start()
                for _ in range(voice_session.MAX_SESSION_EMOTIONS):
                    session.feed_pcm16(TURN)
                if last_step == "off":
                    session.engine.feed(ones(3200))
                self.finish_scoring()
                events = session.feed_pcm16(TURN) if last_step == "feed" else session.stop_capture("off")
                self.assertEqual(len(finals(events)), 1)
                self.finish_scoring()
                got = emotions(events + session.poll_events())
                self.assertEqual([e["error"] for e in got], [""] * (voice_session.MAX_SESSION_EMOTIONS + 1))

    def test_a_busy_session_leaves_room_for_another(self) -> None:
        busy, other = self.start(), self.start()
        for _ in range(10):
            busy.feed_pcm16(TURN)
        events = other.feed_pcm16(TURN)
        self.assertEqual(emotions(events), [])
        self.finish_scoring()
        got = emotions(other.poll_events())
        self.assertEqual([(e["utterance_id"], e["error"]) for e in got], [(finals(events)[0]["utterance_id"], "")])

    def test_total_limit_holds_across_sessions(self) -> None:
        sessions = [self.start() for _ in range(5)]
        events = [e for session in sessions for _ in range(5) for e in session.feed_pcm16(TURN)]
        self.assertEqual(len(finals(events)), 25)
        self.assertEqual(len(emotions(events)), 25 - voice_session.MAX_EMOTIONS)
        self.finish_scoring()
        self.assertEqual(self.scorer.calls, voice_session.MAX_EMOTIONS)

    def test_reconnecting_while_scoring_is_stuck_does_not_grow_the_queue(self) -> None:
        for _ in range(30):
            session = self.start()
            session.feed_pcm16(TURN)
            session.stop_capture("disconnect")
            self.assertLess(voice_session._EMOTION_EXECUTOR._work_queue.qsize(), voice_session.MAX_EMOTIONS)
        self.finish_scoring()
        # 只有已經在跑的那一筆真的評分，斷線的都跳過。
        self.assertLessEqual(self.scorer.calls, 1)

    def test_expired_result_is_reported_once_and_never_delivered_late(self) -> None:
        session = self.start()
        events = session.feed_pcm16(TURN)
        self.assertTrue(self.scorer.started.wait(SAFETY))
        with patch.object(voice_session.time, "monotonic",
                          return_value=time.monotonic() + voice_session.EMOTION_EXPIRY_SECONDS + 1):
            late = emotions(session.poll_events())
        self.assertEqual([e["utterance_id"] for e in late], [finals(events)[0]["utterance_id"]])
        self.assertIn("逾時", late[0]["error"])
        self.finish_scoring()
        self.assertEqual(session.poll_events(), [])

    def test_disconnect_drops_results_at_every_stage(self) -> None:
        for stage in ("排隊中與執行中", "已完成", "停止收音之後"):
            with self.subTest(stage=stage):
                self.scorer.release.clear()
                session = self.start()
                session.feed_pcm16(TURN)
                session.feed_pcm16(TURN)
                if stage == "已完成":
                    self.finish_scoring()
                if stage == "停止收音之後":
                    session.stop_capture("off")
                events = self.without_waiting(lambda s=session: s.stop_capture("disconnect"))
                self.assertEqual(emotions(events), [])
                self.finish_scoring()
                self.assertEqual(session.poll_events(), [])
                self.assertTrue(session.start_capture())
                self.assertEqual(emotions(session.feed_pcm16(pcm16(0 * ones(160)))), [])

    def test_restart_does_not_receive_results_of_the_previous_capture(self) -> None:
        session = self.start()
        session.feed_pcm16(TURN)
        session.stop_capture("off")
        self.assertTrue(session.start_capture())
        self.finish_scoring()
        self.assertEqual(emotions(session.feed_pcm16(pcm16(0 * ones(160))) + session.poll_events()), [])


class JudgeVaWaitTests(VoiceCase):
    def setUp(self) -> None:
        super().setUp()
        executor = ThreadPoolExecutor(max_workers=1)
        for name, value in (("_VA_EXECUTOR", executor), ("_VA_SLOT", threading.BoundedSemaphore(1))):
            patcher = patch.object(judge, name, value, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(executor.shutdown)
        self.addCleanup(self.scorer.release.set)

    def run_turn(self, text: str, output: str = VALID_NORMAL_JUDGE) -> dict:
        class Provider:
            def generate_json(self, *args, **kwargs) -> str:
                return output

        with patch.object(judge, "get_provider", return_value=Provider()):
            return self.without_waiting(lambda: judge.judge_input({"user_input": text}, AgentConfig()))

    def test_slow_scoring_never_delays_the_turn_or_crosses_turns(self) -> None:
        scored = []

        def slow(text: str):
            scored.append(text)
            self.scorer.release.wait(SAFETY)
            return 1.0, 1.0, f"sha-{text}"

        with patch.object(va_emotion, "score_text", slow):
            for output in (VALID_NORMAL_JUDGE, "not json"):
                first = self.run_turn("第一句", output)
                self.assertIsNone(first["va_valence"])
                self.assertIn("尚未完成", first["va_error"])
            for i in range(20):
                self.assertIsNone(self.run_turn(f"積壓{i}")["va_valence"])
            self.assertEqual(judge._VA_EXECUTOR._work_queue.qsize(), 0)
            self.scorer.release.set()
            judge._VA_EXECUTOR.submit(int).result(SAFETY)
            # 只有第一句真的評過分，其餘都略過；遲到的結果沒有跑到後面的輪次。
            self.assertEqual(scored, ["第一句"])
            later = self.run_turn("之後一句")
            self.assertNotEqual(later["va_model_sha"], "sha-第一句")


if __name__ == "__main__":
    unittest.main()
