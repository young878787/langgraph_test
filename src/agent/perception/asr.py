"""Local streaming ASR with Silero VAD and Smart Turn endpointing. No recordings or transcripts on disk.

Ported from cmu_chat backend/app/voice.py (sherpa-onnx streaming transducer + Silero VAD v6, same constants).
Not ported: punctuation, echo guard (no TTS playback yet), narrative idle (lifecycle, separate plan).
Added: after a short pause, Smart Turn judges whether the utterance is complete and can finalise it early;
the fixed silence threshold stays as the fallback.
"""

from __future__ import annotations

import logging
import math
import threading
from collections import deque
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parents[3]
ASR_MODEL_DIR = PROJECT_ROOT / "AI_models" / "x-asr-zh-tw-en-streaming-ft75m"
VAD_MODEL_PATH = PROJECT_ROOT / "AI_models" / "silero-vad" / "silero_vad_v6.onnx"
MODEL_FILES = ("encoder.int8.onnx", "decoder.onnx", "joiner.int8.onnx", "tokens.txt")
SAMPLE_RATE = 16000
SILENCE_SECONDS = 1.2
MIN_SPEECH_SECONDS = 0.2
PRE_ROLL_SECONDS = 0.5
FLUSH_PAD_SECONDS = 1.0
MAX_UTTERANCE_SECONDS = 60
# Smart Turn: checked once per pause when the silence first reaches TURN_CHECK_SECONDS, on the utterance's last 8 s.
TURN_CHECK_SECONDS = 0.3
TURN_THRESHOLD = 0.5
TURN_AUDIO_SAMPLES = 8 * SAMPLE_RATE
MODEL_LOCK = threading.Lock()

_log = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def load_recognizer():
    missing = [str(ASR_MODEL_DIR / name) for name in MODEL_FILES if not (ASR_MODEL_DIR / name).is_file()]
    if missing:
        raise RuntimeError(f"缺少本機 ASR 模型檔：{', '.join(missing)}")
    import sherpa_onnx

    return sherpa_onnx.OnlineRecognizer.from_transducer(
        tokens=str(ASR_MODEL_DIR / "tokens.txt"),
        encoder=str(ASR_MODEL_DIR / "encoder.int8.onnx"),
        decoder=str(ASR_MODEL_DIR / "decoder.onnx"),
        joiner=str(ASR_MODEL_DIR / "joiner.int8.onnx"),
        num_threads=2, provider="cpu", decoding_method="greedy_search",
        enable_endpoint_detection=False,
    )


def load_vad():
    if not VAD_MODEL_PATH.is_file():
        raise RuntimeError(f"缺少本機 Silero VAD 模型檔：{VAD_MODEL_PATH}")
    import sherpa_onnx

    config = sherpa_onnx.VadModelConfig(
        silero_vad=sherpa_onnx.SileroVadModelConfig(
            model=str(VAD_MODEL_PATH), threshold=0.5,
            min_silence_duration=0.01, min_speech_duration=0.01,
            max_speech_duration=MAX_UTTERANCE_SECONDS + 5,
        ), sample_rate=SAMPLE_RATE, num_threads=1,
    )
    return sherpa_onnx.VadModel.create(config)


def load_turn_model():
    from .smart_turn import load_model

    return load_model()


class StreamingSpeech:
    """One VAD/ASR stream per connection, fed sequentially by its caller.

    turn_model: callable(float32 audio) -> END_OF_TURN probability; None loads Smart Turn. If loading or inference
    fails, Smart Turn is disabled for this stream (error kept in `turn_error`) and endpointing is silence only.
    """

    def __init__(self, recognizer=None, vad=None, turn_model=None):
        with MODEL_LOCK:
            self.recognizer = recognizer if recognizer is not None else load_recognizer()
            self.vad = vad if vad is not None else load_vad()
        self.turn_error = ""
        if turn_model is None:
            try:
                turn_model = load_turn_model()
            except Exception as exc:
                self._disable_turn(exc)
        self.turn_model = turn_model
        self.window = int(self.vad.window_size())
        self.pre = deque(maxlen=math.ceil(PRE_ROLL_SECONDS * SAMPLE_RATE / self.window))
        # The utterance's audio for Smart Turn, bounded to its last 8 s.
        self.turn_audio = deque(maxlen=math.ceil(TURN_AUDIO_SAMPLES / self.window))
        # The same last-8-s audio of each "final", by utterance_id, for the caller to take (speech emotion).
        self.final_audio: dict[str, np.ndarray] = {}
        self.carry = np.zeros(0, dtype=np.float32)
        self.stream = None
        self.speech_samples = self.silence_samples = self.total_samples = 0
        self.last_text = ""
        self.utterance_id = None
        self.waiting = False
        self.stopped = False
        self.turn_checked = False
        self.turn_prob = None

    def _disable_turn(self, exc):
        self.turn_model = None
        self.turn_error = f"{type(exc).__name__}: {exc}"
        _log.error("Smart Turn 停用，改用靜音判停：%s", self.turn_error)

    def _decode(self, samples):
        with MODEL_LOCK:
            self.stream.accept_waveform(SAMPLE_RATE, samples)
            while self.recognizer.is_ready(self.stream):
                self.recognizer.decode_stream(self.stream)
            return self.recognizer.get_result(self.stream).strip()

    def _turn_complete(self):
        """Run Smart Turn once for this pause; True when the utterance is judged complete."""
        self.turn_checked = True
        audio = np.concatenate(list(self.turn_audio))[-TURN_AUDIO_SAMPLES:]
        try:
            self.turn_prob = float(self.turn_model(audio))
        except Exception as exc:
            self._disable_turn(exc)
            return False
        return self.turn_prob >= TURN_THRESHOLD

    def _finish(self, reason):
        events = []
        if self.stream is not None:
            # Synthetic padding flushes model lookahead; no wall-clock sleep.
            self._decode(np.zeros(int(FLUSH_PAD_SECONDS * SAMPLE_RATE), dtype=np.float32))
            with MODEL_LOCK:
                self.stream.input_finished()
                while self.recognizer.is_ready(self.stream):
                    self.recognizer.decode_stream(self.stream)
                text = self.recognizer.get_result(self.stream).strip()
            if self.speech_samples >= MIN_SPEECH_SECONDS * SAMPLE_RATE:
                if text:
                    kind = "unsubmitted" if reason in {"limit", "disconnect"} else "final"
                    if kind == "final":
                        self.final_audio[self.utterance_id] = np.concatenate(list(self.turn_audio))
                    events.append({"type": kind, "utterance_id": self.utterance_id, "text": text, "reason": reason,
                                   "turn_prob": self.turn_prob})
                else:
                    events.append({"type": "error", "stage": "asr", "message": "這段語音沒有辨識到文字，請再說一次或使用文字輸入。"})
            self.vad.reset()
        self.stream = None
        self.pre.clear()
        self.turn_audio.clear()
        self.last_text = ""
        self.speech_samples = self.silence_samples = self.total_samples = 0
        self.waiting = False
        self.turn_checked = False
        self.turn_prob = None
        return events

    def feed(self, samples):
        if self.stopped:
            return []
        samples = np.asarray(samples, dtype=np.float32).reshape(-1)
        self.carry = np.concatenate((self.carry, samples))
        full = len(self.carry) // self.window * self.window
        windows = self.carry[:full]
        self.carry = self.carry[full:].copy()
        events = []
        for offset in range(0, full, self.window):
            win = windows[offset:offset + self.window]
            speech = bool(self.vad.is_speech(win))
            if self.stream is None:
                self.pre.append(win.copy())
                if not speech:
                    continue
                self.utterance_id = uuid4().hex
                with MODEL_LOCK:
                    self.stream = self.recognizer.create_stream()
                self.turn_audio.extend(self.pre)
                text = self._decode(np.concatenate(list(self.pre)))
                self.pre.clear()
                events.append({"type": "speech_state", "state": "speaking", "utterance_id": self.utterance_id})
            else:
                self.turn_audio.append(win.copy())
                text = self._decode(win)
            self.total_samples += len(win)
            if speech:
                self.speech_samples += len(win)
                self.silence_samples = 0
                self.turn_checked = False
                if self.waiting:
                    events.append({"type": "speech_state", "state": "speaking", "utterance_id": self.utterance_id})
                    self.waiting = False
            else:
                self.silence_samples += len(win)
                if not self.waiting:
                    events.append({"type": "speech_state", "state": "waiting"})
                    self.waiting = True
            if text != self.last_text:
                self.last_text = text
                events.append({"type": "partial", "utterance_id": self.utterance_id, "text": text})
            if self.silence_samples >= SILENCE_SECONDS * SAMPLE_RATE:
                events.extend(self._finish("pause"))
                events.append({"type": "speech_state", "state": "listening"})
            elif self.total_samples >= MAX_UTTERANCE_SECONDS * SAMPLE_RATE:
                # Include the received packet's tail before returning review-only text.
                tail = np.concatenate((windows[offset + self.window:], self.carry))
                if len(tail):
                    self._decode(tail)
                self.carry = np.zeros(0, dtype=np.float32)
                events.extend(self._finish("limit"))
                self.stopped = True
                events.append({"type": "capture_stopped", "message": "連續口述已達 60 秒，收音已暫停。請核對待送文字後送出。"})
                break
            elif (self.turn_model is not None and not self.turn_checked
                  and self.silence_samples >= TURN_CHECK_SECONDS * SAMPLE_RATE
                  and self.speech_samples >= MIN_SPEECH_SECONDS * SAMPLE_RATE
                  and self._turn_complete()):
                events.extend(self._finish("smart_turn"))
                events.append({"type": "speech_state", "state": "listening"})
        return events

    def finish(self, reason="off"):
        events = []
        if len(self.carry) and not self.stopped:
            rest = self.carry.copy()
            self.carry = np.zeros(0, dtype=np.float32)
            events.extend(self.feed(np.pad(rest, (0, self.window - len(rest)))))
        events.extend(self._finish(reason))
        if reason in {"disconnect", "limit"}:
            for event in events:
                if event["type"] == "final":
                    event.update(type="unsubmitted", reason=reason)
        return events
