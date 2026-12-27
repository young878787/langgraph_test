"""Transport-independent voice capture interface for a future frontend.

One connection owns one VoiceSession and feeds it sequentially (as cmu_chat runs one worker per connection).
Event dicts follow the cmu_chat frontend contract, so a WebSocket layer only has to forward them.
Added: each "final" is scored for speech emotion on a background thread without delaying it; the result arrives
as a later "speech_emotion" event with the same utterance_id (on a later feed or poll_events()). Every final gets
at most one such event: when the queue is full or the result expires, it carries an `error` instead of scores.
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field

import numpy as np

from .asr import StreamingSpeech

STOP_REASONS = ("off", "disconnect")
# Speech emotion is optional: when full, the newest request is refused; nothing ever waits for a slot.
# One audio takes at most about 0.65 s, so a full queue still finishes well inside the expiry.
MAX_SESSION_EMOTIONS = 4
MAX_EMOTIONS = 8
EMOTION_EXPIRY_SECONDS = 10.0
_EMOTION_SLOTS = threading.BoundedSemaphore(MAX_EMOTIONS)
_EMOTION_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="speech-emotion")


@dataclass
class _PendingEmotion:
    utterance_id: str
    expires_at: float
    abandoned: threading.Event = field(default_factory=threading.Event)
    future: Future | None = None


def _default_emotion_scorer(audio: np.ndarray) -> dict:
    from .speech_emotion import score_audio

    return score_audio(audio)


def _emotion_error(utterance_id: str, error: str) -> dict:
    return {"type": "speech_emotion", "utterance_id": utterance_id, "top": "", "scores": {}, "model_sha": "",
            "error": error}


def _score_emotion(scorer, utterance_id: str, audio: np.ndarray, abandoned: threading.Event) -> dict:
    if abandoned.is_set():
        return _emotion_error(utterance_id, "已放棄")
    try:
        result = scorer(audio)
    except Exception as exc:
        return _emotion_error(utterance_id, f"{type(exc).__name__}: {exc}")
    return {"type": "speech_emotion", "utterance_id": utterance_id, **result, "error": ""}


class VoiceSession:
    def __init__(self, engine_factory=StreamingSpeech, emotion_scorer=None):
        """emotion_scorer: callable(float32 audio) -> {top, scores, model_sha}; None uses the local emotion2vec."""
        self.engine_factory = engine_factory
        self.emotion_scorer = emotion_scorer or _default_emotion_scorer
        self.engine = None
        self.error = ""
        self._odd_byte = b""
        self._pending: list[_PendingEmotion] = []

    def start_capture(self) -> bool:
        """Create the stream, loading the local models; False with `error` set when they are unavailable.

        A stream that stopped by itself at the utterance limit is replaced. A new capture never receives the
        speech emotion results of the previous one.
        """
        if self.engine is not None and not self.engine.stopped:
            return True
        self.engine = None
        self._drop_emotions()
        try:
            self.engine = self.engine_factory()
        except (ImportError, OSError, RuntimeError) as exc:
            self.error = str(exc) or type(exc).__name__
            return False
        self.error = ""
        self._odd_byte = b""
        return True

    def _drop_emotions(self) -> None:
        # Not Future.cancel(): that would free the slot while the audio still sits in the executor's queue.
        # A scorer already running cannot be stopped; its result is simply never read.
        for item in self._pending:
            item.abandoned.set()
        self._pending = []

    def _queue_emotion(self, utterance_id: str, audio: np.ndarray) -> list[dict]:
        if len(self._pending) >= MAX_SESSION_EMOTIONS or not _EMOTION_SLOTS.acquire(blocking=False):
            return [_emotion_error(utterance_id, "語音情緒評分滿載，略過這一句")]
        slots = _EMOTION_SLOTS
        item = _PendingEmotion(utterance_id, time.monotonic() + EMOTION_EXPIRY_SECONDS)
        item.future = _EMOTION_EXECUTOR.submit(
            _score_emotion, self.emotion_scorer, utterance_id, audio, item.abandoned)
        item.future.add_done_callback(lambda _: slots.release())
        self._pending.append(item)
        return []

    def _submit_finals(self, events: list[dict]) -> list[dict]:
        """Queue speech emotion for every "final" in events; finals are returned at once, never waiting on it."""
        refused = []
        for event in events:
            audio = self.engine.final_audio.pop(event["utterance_id"], None) if event["type"] == "final" else None
            if audio is not None:
                refused += self._queue_emotion(event["utterance_id"], audio)
        # A final turned "unsubmitted" by a limit or disconnect is not scored.
        self.engine.final_audio.clear()
        return events + refused

    def poll_events(self) -> list[dict]:
        """Finished or expired speech_emotion events, in utterance order; never waits. Use it after "off"."""
        ready = []
        while self._pending:
            item = self._pending[0]
            if time.monotonic() >= item.expires_at:
                item.abandoned.set()
                ready.append(_emotion_error(item.utterance_id, "語音情緒評分逾時，結果已捨棄"))
            elif item.future.done():
                ready.append(item.future.result())
            else:
                break
            self._pending.pop(0)
        return ready

    def feed_pcm16(self, data: bytes) -> list[dict]:
        """PCM16 little-endian, 16 kHz, mono, any length; a split sample is joined with the next call."""
        if self.engine is None:
            return [{"type": "error", "stage": "protocol", "message": "尚未開始收音。"}]
        data = self._odd_byte + bytes(data)
        usable = len(data) // 2 * 2
        self._odd_byte = data[usable:]
        if not usable:
            return self.poll_events()
        samples = np.frombuffer(data[:usable], dtype="<i2").astype(np.float32) / 32768
        # Collect first: finished results must not make a new final look like a full queue.
        ready = self.poll_events()
        return self._submit_finals(self.engine.feed(samples)) + ready + self.poll_events()

    def stop_capture(self, reason: str = "off") -> list[dict]:
        """Flush the remaining audio and close the stream; reason is "off" or "disconnect".

        The last "final" is returned at once. After "off", call poll_events() for the speech emotion results that
        are still running; "disconnect" drops them, also when capture was already off.
        """
        if reason not in STOP_REASONS:
            raise ValueError(f"stop_capture reason 只能是 {STOP_REASONS}，收到 {reason!r}")
        if self.engine is None:
            if reason == "disconnect":
                self._drop_emotions()
            return []
        if reason == "disconnect":
            self._drop_emotions()
        ready = self.poll_events()
        events = self._submit_finals(self.engine.finish(reason))
        self.engine = None
        self._odd_byte = b""
        return events + ready + self.poll_events() + [{"type": "capture_stopped", "message": "收音已停止。"}]
