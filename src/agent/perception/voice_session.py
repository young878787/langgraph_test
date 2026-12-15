"""Transport-independent voice capture interface for a future frontend.

One connection owns one VoiceSession and feeds it sequentially (as cmu_chat runs one worker per connection).
Event dicts follow the cmu_chat frontend contract, so a WebSocket layer only has to forward them.
Added: each "final" is scored for speech emotion on a background thread without delaying it; the result arrives
as a later "speech_emotion" event with the same utterance_id (on a later feed, or at stop_capture("off")).
"""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor

import numpy as np

from .asr import StreamingSpeech

STOP_REASONS = ("off", "disconnect")
_EMOTION_EXECUTOR: ThreadPoolExecutor | None = None


def _emotion_executor() -> ThreadPoolExecutor:
    global _EMOTION_EXECUTOR
    if _EMOTION_EXECUTOR is None:
        _EMOTION_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="speech-emotion")
    return _EMOTION_EXECUTOR


def _default_emotion_scorer(audio: np.ndarray) -> dict:
    from .speech_emotion import score_audio

    return score_audio(audio)


def _score_emotion(scorer, utterance_id: str, audio: np.ndarray) -> dict:
    try:
        result = scorer(audio)
    except Exception as exc:
        return {"type": "speech_emotion", "utterance_id": utterance_id, "top": "", "scores": {}, "model_sha": "",
                "error": f"{type(exc).__name__}: {exc}"}
    return {"type": "speech_emotion", "utterance_id": utterance_id, **result, "error": ""}


class VoiceSession:
    def __init__(self, engine_factory=StreamingSpeech, emotion_scorer=None):
        """emotion_scorer: callable(float32 audio) -> {top, scores, model_sha}; None uses the local emotion2vec."""
        self.engine_factory = engine_factory
        self.emotion_scorer = emotion_scorer or _default_emotion_scorer
        self.engine = None
        self.error = ""
        self._odd_byte = b""
        self._pending: list[Future] = []

    def start_capture(self) -> bool:
        """Create the stream, loading the local models; False with `error` set when they are unavailable."""
        if self.engine is not None:
            return True
        try:
            self.engine = self.engine_factory()
        except (ImportError, OSError, RuntimeError) as exc:
            self.error = str(exc) or type(exc).__name__
            return False
        self.error = ""
        self._odd_byte = b""
        return True

    def _submit_finals(self, events: list[dict]) -> list[dict]:
        """Queue speech emotion for every "final" in events; finals are returned at once, never waiting on it."""
        for event in events:
            audio = self.engine.final_audio.pop(event["utterance_id"], None) if event["type"] == "final" else None
            if audio is not None:
                self._pending.append(_emotion_executor().submit(
                    _score_emotion, self.emotion_scorer, event["utterance_id"], audio))
        # A final turned "unsubmitted" by a limit or disconnect is not scored.
        self.engine.final_audio.clear()
        return events

    def _ready_emotions(self) -> list[dict]:
        """Finished speech_emotion events, in utterance order."""
        ready = []
        while self._pending and self._pending[0].done():
            ready.append(self._pending.pop(0).result())
        return ready

    def feed_pcm16(self, data: bytes) -> list[dict]:
        """PCM16 little-endian, 16 kHz, mono, any length; a split sample is joined with the next call."""
        if self.engine is None:
            return [{"type": "error", "stage": "protocol", "message": "尚未開始收音。"}]
        data = self._odd_byte + bytes(data)
        usable = len(data) // 2 * 2
        self._odd_byte = data[usable:]
        if not usable:
            return self._ready_emotions()
        samples = np.frombuffer(data[:usable], dtype="<i2").astype(np.float32) / 32768
        return self._submit_finals(self.engine.feed(samples)) + self._ready_emotions()

    def stop_capture(self, reason: str = "off") -> list[dict]:
        """Flush the remaining audio and close the stream; reason is "off" or "disconnect".

        "off" waits for the pending speech emotion results (at most 8 s of audio each); "disconnect" drops them.
        """
        if reason not in STOP_REASONS:
            raise ValueError(f"stop_capture reason 只能是 {STOP_REASONS}，收到 {reason!r}")
        if self.engine is None:
            return []
        events = self._submit_finals(self.engine.finish(reason))
        self.engine = None
        self._odd_byte = b""
        if reason == "off":
            events += [future.result() for future in self._pending]
        else:
            for future in self._pending:
                future.cancel()
        self._pending = []
        return events + [{"type": "capture_stopped", "message": "收音已停止。"}]
