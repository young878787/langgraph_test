"""Transport-independent voice capture interface for a future frontend.

One connection owns one VoiceSession and feeds it sequentially (as cmu_chat runs one worker per connection).
Event dicts follow the cmu_chat frontend contract, so a WebSocket layer only has to forward them.
"""

from __future__ import annotations

import numpy as np

from .asr import StreamingSpeech

STOP_REASONS = ("off", "disconnect")


class VoiceSession:
    def __init__(self, engine_factory=StreamingSpeech):
        self.engine_factory = engine_factory
        self.engine = None
        self.error = ""
        self._odd_byte = b""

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

    def feed_pcm16(self, data: bytes) -> list[dict]:
        """PCM16 little-endian, 16 kHz, mono, any length; a split sample is joined with the next call."""
        if self.engine is None:
            return [{"type": "error", "stage": "protocol", "message": "尚未開始收音。"}]
        data = self._odd_byte + bytes(data)
        usable = len(data) // 2 * 2
        self._odd_byte = data[usable:]
        if not usable:
            return []
        samples = np.frombuffer(data[:usable], dtype="<i2").astype(np.float32) / 32768
        return self.engine.feed(samples)

    def stop_capture(self, reason: str = "off") -> list[dict]:
        """Flush the remaining audio and close the stream; reason is "off" or "disconnect"."""
        if reason not in STOP_REASONS:
            raise ValueError(f"stop_capture reason 只能是 {STOP_REASONS}，收到 {reason!r}")
        if self.engine is None:
            return []
        events = self.engine.finish(reason)
        self.engine = None
        self._odd_byte = b""
        return events + [{"type": "capture_stopped", "message": "收音已停止。"}]
