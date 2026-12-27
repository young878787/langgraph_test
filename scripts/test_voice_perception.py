from __future__ import annotations

import sys
import threading
import unittest
from concurrent.futures import wait
from pathlib import Path
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agent.config import AgentConfig
from agent.nodes import judge
from agent.nodes.judge import judge_input
from agent.perception import speech_emotion, va_emotion
from agent.perception.asr import StreamingSpeech
from agent.perception.va_emotion import EmotionUnavailable
from agent.perception.voice_session import VoiceSession

SR = 16000


class FakeStream:
    def __init__(self) -> None:
        self.audio: list[np.ndarray] = []
        self.finished = False

    def accept_waveform(self, sample_rate, samples) -> None:
        assert sample_rate == SR
        self.audio.append(np.asarray(samples, dtype=np.float32).copy())

    def input_finished(self) -> None:
        self.finished = True


class FakeRecognizer:
    def __init__(self, text: str | None = "我今天好累") -> None:
        self.streams: list[FakeStream] = []
        self.text = text

    def create_stream(self) -> FakeStream:
        stream = FakeStream()
        self.streams.append(stream)
        return stream

    def is_ready(self, stream) -> bool:
        return False

    def get_result(self, stream) -> str:
        if self.text is not None:
            return self.text
        # 依已收語音量變化的文字，讓 partial 序列對切塊方式敏感。
        return f"字{sum(int(np.count_nonzero(a)) for a in stream.audio) // 800}"


class FakeVad:
    def window_size(self) -> int:
        return 160

    def is_speech(self, samples) -> bool:
        return bool(np.max(samples) > 0.05)

    def reset(self) -> None:
        pass


class FakeTurn:
    def __init__(self, prob: float = 0.0, error: Exception | None = None) -> None:
        self.prob = prob
        self.error = error
        self.calls: list[np.ndarray] = []

    def __call__(self, audio) -> float:
        self.calls.append(np.asarray(audio).copy())
        if self.error is not None:
            raise self.error
        return self.prob


def make_engine(prob: float = 0.0, turn: FakeTurn | None = None, text: str | None = "我今天好累"):
    recognizer = FakeRecognizer(text)
    turn = turn or FakeTurn(prob)
    return StreamingSpeech(recognizer, FakeVad(), turn), recognizer, turn


def ones(n: int) -> np.ndarray:
    return np.ones(n, dtype=np.float32)


def zeros(n: int) -> np.ndarray:
    return np.zeros(n, dtype=np.float32)


def finals(events: list[dict]) -> list[dict]:
    return [e for e in events if e["type"] == "final"]


class PortedFromCmuChatTests(unittest.TestCase):
    """cmu_chat tests/voice/test_voice.py 中不涉及標點、echo、idle 的案例；Smart Turn 替身恆回 0，只走靜音判停。"""

    def test_live_partials_precede_endpoint_and_audio_is_not_duplicated(self) -> None:
        engine, recognizer, _ = make_engine()
        events = engine.feed(ones(1600))
        self.assertTrue(any(e["type"] == "partial" for e in events))
        self.assertFalse(finals(events))
        engine.feed(ones(1600))
        done = finals(engine.feed(zeros(19200)))
        self.assertEqual(len(done), 1)
        self.assertEqual(done[0]["reason"], "pause")
        self.assertEqual(done[0]["text"], "我今天好累")
        self.assertTrue(recognizer.streams[0].finished)
        self.assertEqual(np.count_nonzero(np.concatenate(recognizer.streams[0].audio)), 3200)
        self.assertEqual(engine.finish(), [])

    def test_short_noise_does_not_become_final_and_off_flushes_residual_audio(self) -> None:
        engine, _, _ = make_engine()
        engine.feed(ones(1600))
        self.assertFalse(finals(engine.finish()))
        engine, recognizer, _ = make_engine()
        engine.feed(ones(3217))
        self.assertEqual(len(finals(engine.finish())), 1)
        self.assertEqual(np.count_nonzero(np.concatenate(recognizer.streams[0].audio)), 3217)

    def test_long_speech_is_unsubmitted_not_final(self) -> None:
        engine, recognizer, _ = make_engine()
        samples = ones(60 * SR + 217)
        events = engine.feed(samples)
        self.assertTrue(any(e["type"] == "unsubmitted" and e["reason"] == "limit" for e in events))
        self.assertTrue(any(e["type"] == "capture_stopped" for e in events))
        self.assertFalse(finals(events))
        self.assertTrue(engine.stopped)
        self.assertEqual(np.count_nonzero(np.concatenate(recognizer.streams[0].audio)), len(samples))
        self.assertEqual(engine.feed(ones(1600)), [])

    def test_interrupt_near_silence_boundary_does_not_finalize_padded_audio(self) -> None:
        engine, _, _ = make_engine()
        engine.feed(ones(3200))
        engine.feed(zeros(19199))
        events = engine.finish("disconnect")
        self.assertTrue(any(e["type"] == "unsubmitted" for e in events))
        self.assertFalse(finals(events))


class SmartTurnEndpointTests(unittest.TestCase):
    def test_complete_turn_finalizes_after_short_pause(self) -> None:
        engine, _, turn = make_engine(prob=0.9)
        engine.feed(ones(3200))
        self.assertFalse(finals(engine.feed(zeros(4640))))
        self.assertEqual(turn.calls, [])
        events = engine.feed(zeros(160))
        done = finals(events)
        self.assertEqual(len(done), 1)
        self.assertEqual(done[0]["reason"], "smart_turn")
        self.assertEqual(done[0]["turn_prob"], 0.9)
        self.assertEqual(events[-1], {"type": "speech_state", "state": "listening"})
        self.assertEqual(len(turn.calls), 1)

    def test_incomplete_turn_waits_and_is_checked_once_per_pause(self) -> None:
        engine, _, turn = make_engine(prob=0.1)
        engine.feed(ones(3200))
        self.assertFalse(finals(engine.feed(zeros(16000))))
        self.assertEqual(len(turn.calls), 1)
        # 使用者又開口：下一次停頓對整句重跑，不是只跑新片段。
        engine.feed(ones(1600))
        engine.feed(zeros(4800))
        self.assertEqual(len(turn.calls), 2)
        self.assertEqual(len(turn.calls[1]), 3200 + 16000 + 1600 + 4800)

    def test_incomplete_turn_falls_back_to_silence_endpoint(self) -> None:
        engine, _, turn = make_engine(prob=0.1)
        engine.feed(ones(3200))
        self.assertFalse(finals(engine.feed(zeros(19040))))
        done = finals(engine.feed(zeros(160)))
        self.assertEqual([(e["reason"], e["turn_prob"]) for e in done], [("pause", 0.1)])
        self.assertEqual(len(turn.calls), 1)

    def test_turn_model_error_disables_it_and_keeps_silence_endpoint(self) -> None:
        turn = FakeTurn(error=RuntimeError("boom"))
        engine, _, _ = make_engine(turn=turn)
        engine.feed(ones(3200))
        self.assertFalse(finals(engine.feed(zeros(4800))))
        self.assertIsNone(engine.turn_model)
        self.assertIn("boom", engine.turn_error)
        done = finals(engine.feed(zeros(14400)))
        self.assertEqual([(e["reason"], e["turn_prob"]) for e in done], [("pause", None)])
        engine.feed(ones(3200))
        self.assertEqual([e["reason"] for e in finals(engine.feed(zeros(19200)))], ["pause"])
        self.assertEqual(len(turn.calls), 1)

    def test_turn_model_receives_exactly_the_last_8_seconds(self) -> None:
        engine, _, turn = make_engine(prob=0.9)
        speech = np.linspace(0.06, 0.9, 10 * SR, dtype=np.float32)
        engine.feed(speech)
        engine.feed(zeros(4800))
        self.assertEqual(len(turn.calls), 1)
        expected = np.concatenate((speech, zeros(4800)))[-8 * SR:]
        self.assertEqual(len(turn.calls[0]), 128000)
        np.testing.assert_array_equal(turn.calls[0], expected)

    def test_short_speech_does_not_trigger_turn_check(self) -> None:
        engine, _, turn = make_engine(prob=0.9)
        engine.feed(ones(1600))
        engine.feed(zeros(19200))
        self.assertEqual(turn.calls, [])


def pcm16(samples: np.ndarray) -> bytes:
    return (np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes()


def normalized(events: list[dict]) -> list[dict]:
    ids: dict[str, str] = {}
    out = []
    for e in events:
        e = dict(e)
        if e.get("utterance_id"):
            e["utterance_id"] = ids.setdefault(e["utterance_id"], f"u{len(ids)}")
        out.append(e)
    return out


def fake_emotion(audio) -> dict:
    return {"top": "neutral", "scores": {"neutral": 1.0}, "model_sha": "fakesha22222", "samples": len(audio)}


def without_emotion(events: list[dict]) -> list[dict]:
    return [e for e in events if e["type"] != "speech_emotion"]


class VoiceSessionTests(unittest.TestCase):
    def make_session(self, prob: float = 0.0, scorer=fake_emotion) -> VoiceSession:
        return VoiceSession(lambda: StreamingSpeech(FakeRecognizer(None), FakeVad(), FakeTurn(prob)), scorer)

    def run_chunks(self, data: bytes, size: int, prob: float) -> list[dict]:
        session = self.make_session(prob)
        self.assertTrue(session.start_capture())
        events = []
        for start in range(0, len(data), size):
            events += session.feed_pcm16(data[start:start + size])
        events += session.stop_capture()
        return normalized(events + drain_emotions(session))

    def test_any_chunking_gives_the_same_event_sequence(self) -> None:
        rng = np.random.default_rng(7)
        audio = np.concatenate((
            0.5 * ones(5000), zeros(6000), 0.5 * ones(2333), zeros(21000),
            rng.uniform(0.1, 0.6, 4001).astype(np.float32), zeros(777),
        ))
        data = pcm16(audio)
        for prob in (0.1, 0.9):
            reference = self.run_chunks(data, len(data), prob)
            self.assertTrue(any(e["type"] == "final" for e in reference))
            self.assertEqual(without_emotion(reference)[-1]["type"], "capture_stopped")
            for size in (1, 511, 1600, 4000):
                with self.subTest(prob=prob, size=size):
                    events = self.run_chunks(data, size, prob)
                    # speech_emotion timing depends on the background thread; its content and order do not.
                    self.assertEqual(without_emotion(events), without_emotion(reference))
                    self.assertEqual([e for e in events if e["type"] == "speech_emotion"],
                                     [e for e in reference if e["type"] == "speech_emotion"])

    def test_feed_before_start_is_a_protocol_error(self) -> None:
        events = self.make_session().feed_pcm16(pcm16(ones(160)))
        self.assertEqual([(e["type"], e["stage"]) for e in events], [("error", "protocol")])

    def test_start_failure_reports_unavailable_with_message(self) -> None:
        def broken():
            raise RuntimeError("缺少本機 Silero VAD 模型檔：X:/models/vad.onnx")

        session = VoiceSession(broken)
        self.assertFalse(session.start_capture())
        self.assertIn("X:/models/vad.onnx", session.error)

    def test_stop_reasons(self) -> None:
        session = self.make_session()
        self.assertTrue(session.start_capture())
        session.feed_pcm16(pcm16(0.5 * ones(3200)))
        events = session.stop_capture("disconnect")
        self.assertEqual([e["type"] for e in events][-2:], ["unsubmitted", "capture_stopped"])
        self.assertEqual(session.stop_capture(), [])
        with self.assertRaises(ValueError):
            session.stop_capture("limit")


def drain_emotions(session: VoiceSession) -> list[dict]:
    """等背景評分做完再取回；正式呼叫端不等，定期呼叫 poll_events。"""
    wait([item.future for item in session._pending], timeout=5)
    return session.poll_events()


def emotions(events: list[dict]) -> list[dict]:
    return [e for e in events if e["type"] == "speech_emotion"]


ONE_TURN = np.concatenate((0.5 * ones(3200), zeros(4800)))  # Smart Turn 替身回 0.9：0.3 s 靜音即定稿


class SpeechEmotionSessionTests(unittest.TestCase):
    def start(self, scorer) -> VoiceSession:
        session = VoiceSession(lambda: StreamingSpeech(FakeRecognizer(), FakeVad(), FakeTurn(0.9)), scorer)
        self.assertTrue(session.start_capture())
        return session

    def test_engine_hands_over_the_last_8_seconds_of_finals_only(self) -> None:
        engine, _, _ = make_engine(prob=0.9)
        audio = np.concatenate((np.linspace(0.06, 0.9, 10 * SR, dtype=np.float32), zeros(4800)))
        done = finals(engine.feed(audio))
        self.assertEqual(len(done), 1)
        np.testing.assert_array_equal(engine.final_audio[done[0]["utterance_id"]], audio[-8 * SR:])
        engine, _, _ = make_engine()
        engine.feed(ones(3200))
        self.assertTrue(any(e["type"] == "unsubmitted" for e in engine.finish("disconnect")))
        self.assertEqual(engine.final_audio, {})

    def test_final_is_not_delayed_and_its_emotion_follows(self) -> None:
        release, calls = threading.Event(), []

        def slow(audio) -> dict:
            calls.append(len(audio))
            release.wait(5)
            return fake_emotion(audio)

        session = self.start(slow)
        events = session.feed_pcm16(pcm16(ONE_TURN))
        done = finals(events)
        self.assertEqual(len(done), 1)
        self.assertEqual(emotions(events), [])
        events = session.stop_capture()
        self.assertEqual([e["type"] for e in events], ["capture_stopped"])
        release.set()
        self.assertEqual(drain_emotions(session), [{
            "type": "speech_emotion", "utterance_id": done[0]["utterance_id"], "top": "neutral",
            "scores": {"neutral": 1.0}, "model_sha": "fakesha22222", "samples": len(ONE_TURN), "error": "",
        }])
        self.assertEqual(calls, [len(ONE_TURN)])

    def test_scorer_error_is_reported_and_capture_continues(self) -> None:
        def broken(audio) -> dict:
            raise speech_emotion.SpeechEmotionUnavailable("缺少本機語音情緒模型檔：X:/e2v.onnx")

        session = self.start(broken)
        events = session.feed_pcm16(pcm16(ONE_TURN)) + session.feed_pcm16(pcm16(ONE_TURN))
        events += session.stop_capture() + drain_emotions(session)
        self.assertEqual(len(finals(events)), 2)
        got = emotions(events)
        self.assertEqual([e["utterance_id"] for e in got], [e["utterance_id"] for e in finals(events)])
        for e in got:
            self.assertEqual((e["top"], e["scores"], e["model_sha"]), ("", {}, ""))
            self.assertIn("X:/e2v.onnx", e["error"])

    def test_disconnect_drops_pending_results(self) -> None:
        release = threading.Event()

        def slow(audio) -> dict:
            release.wait(5)
            return fake_emotion(audio)

        session = self.start(slow)
        events = session.feed_pcm16(pcm16(ONE_TURN)) + session.stop_capture("disconnect")
        release.set()
        self.assertEqual(len(finals(events)), 1)
        self.assertEqual(emotions(events), [])
        self.assertEqual(events[-1]["type"], "capture_stopped")


VALID_NORMAL_JUDGE = """{
  "category": "normal",
  "event_type": "question",
  "intensity": 0.3,
  "risk": 0.0,
  "relationship_signal": "neutral",
  "ambiguous": false,
  "sarcasm_possible": false,
  "requires_action": false,
  "target": "assistant",
  "state_delta_suggestion": {}
}"""
# turn_deadline 是每次呼叫的時刻，兩次本來就不同，不屬於判斷結果。
VA_KEYS = {"va_valence", "va_arousal", "va_model_sha", "va_error", "turn_deadline"}


class _SequenceProvider:
    def __init__(self, outputs: list[str]) -> None:
        self.outputs = outputs
        self.calls = 0

    def generate_json(self, *args, **kwargs) -> str:
        result = self.outputs[self.calls]
        self.calls += 1
        return result


def _run_judge(outputs: list[str], scorer) -> dict:
    start_va = judge._start_va

    def scored_before_judge_returns(text: str):
        future = start_va(text)
        wait([future], timeout=5)
        with judge._VA_SLOT:  # 名額在結果出來之後才歸還；等到歸還，下一次呼叫才不會被略過
            pass
        return future

    # VA 不等人，沒算完就略過；這裡固定讓它先算完，才能比對分數。
    with patch.object(judge, "_start_va", scored_before_judge_returns), \
            patch("agent.nodes.judge.get_provider", return_value=_SequenceProvider(outputs)), \
            patch.object(va_emotion, "score_text", scorer):
        return judge_input({"user_input": "我今天被老闆罵了，好難過"}, AgentConfig())


def _fake_score(text: str) -> tuple[float, float, str]:
    return 2.25, 6.5, "fakesha00000"


def _broken_score(text: str) -> tuple[float, float, str]:
    raise EmotionUnavailable("缺少本機情緒模型檔：X:/fake.onnx")


class JudgeVaEntryTests(unittest.TestCase):
    PATHS = {"llm": [VALID_NORMAL_JUDGE], "rule_fallback": ["not json", "still not json"]}

    def test_both_judge_paths_carry_va_fields(self) -> None:
        for name, outputs in self.PATHS.items():
            with self.subTest(path=name):
                result = _run_judge(outputs, _fake_score)
                self.assertEqual(result["judge_source"], "llm" if name == "llm" else "rule")
                self.assertEqual(result["va_valence"], 2.25)
                self.assertEqual(result["va_arousal"], 6.5)
                self.assertEqual(result["va_model_sha"], "fakesha00000")
                self.assertEqual(result["va_error"], "")

    def test_scorer_failure_keeps_the_turn_and_changes_nothing_else(self) -> None:
        for name, outputs in self.PATHS.items():
            with self.subTest(path=name):
                ok = _run_judge(outputs, _fake_score)
                failed = _run_judge(outputs, _broken_score)
                self.assertIsNone(failed["va_valence"])
                self.assertIsNone(failed["va_arousal"])
                self.assertEqual(failed["va_model_sha"], "")
                self.assertIn("X:/fake.onnx", failed["va_error"])
                strip = lambda d: {k: v for k, v in d.items() if k not in VA_KEYS}  # noqa: E731
                self.assertEqual(strip(failed), strip(ok))

    def test_va_scores_do_not_change_judge_output(self) -> None:
        def other_score(text: str) -> tuple[float, float, str]:
            return 8.75, 1.5, "fakesha11111"

        for name, outputs in self.PATHS.items():
            with self.subTest(path=name):
                a, b = _run_judge(outputs, _fake_score), _run_judge(outputs, other_score)
                self.assertEqual({k: v for k, v in a.items() if k not in VA_KEYS},
                                 {k: v for k, v in b.items() if k not in VA_KEYS})


@unittest.skipUnless((va_emotion.MODEL_DIR / va_emotion.ONNX_FILE).is_file(), "本機沒有 VA 模型檔")
class RealScorerTests(unittest.TestCase):
    def test_real_model_scores_within_range(self) -> None:
        valence, arousal, sha = va_emotion.score_text("我今天被老闆罵了，好難過")
        self.assertEqual(sha, "5858bf5a1a33")
        self.assertTrue(1.0 <= valence <= 9.0 and 1.0 <= arousal <= 9.0)


@unittest.skipUnless((speech_emotion.MODEL_DIR / speech_emotion.ONNX_FILE).is_file(), "本機沒有語音情緒模型檔")
class RealSpeechEmotionTests(unittest.TestCase):
    def test_real_model_scores_are_a_distribution(self) -> None:
        audio = (0.1 * np.sin(2 * np.pi * 220 * np.arange(2 * SR) / SR)).astype(np.float32)
        result = speech_emotion.score_audio(audio)
        self.assertEqual(result["model_sha"], "9f9c87338e40")
        self.assertEqual(tuple(result["scores"]), speech_emotion.LABELS)
        self.assertAlmostEqual(sum(result["scores"].values()), 1.0, places=5)
        self.assertEqual(result["top"], max(result["scores"], key=result["scores"].get))


if __name__ == "__main__":
    unittest.main()
