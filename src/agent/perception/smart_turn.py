"""Smart Turn v3 end-of-turn probability (onnx-community/smart-turn-v3-ONNX, int8, CPU).

Audio preparation follows pipecat smart-turn `inference.py` / `audio_utils.py` (BSD-2-Clause): keep the last 8 s,
left-pad shorter audio with zeros, then Whisper log-mel with waveform normalisation. The log-mel is a numpy port of
transformers `WhisperFeatureExtractor` (numpy path) so neither transformers nor torch is needed.
The exported graph ends at the classifier logit; the probability is its sigmoid.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parents[3]
MODEL_DIR = PROJECT_ROOT / "AI_models" / "smart-turn-v3"
ONNX_FILE = "model_int8.onnx"
PREPROCESSOR_FILE = "preprocessor_config.json"
SAMPLE_RATE = 16000
N_SAMPLES = 8 * SAMPLE_RATE
N_FFT = 400
HOP_LENGTH = 160
N_MELS = 80
N_FRAMES = 800
INTRA_OP_THREADS = 4


def _hertz_to_mel(freq: np.ndarray) -> np.ndarray:
    """Slaney mel scale: linear below 1 kHz, logarithmic above."""
    freq = np.asarray(freq, dtype=np.float64)
    mels = 3.0 * freq / 200.0
    log_region = freq >= 1000.0
    mels[log_region] = 15.0 + np.log(freq[log_region] / 1000.0) * (27.0 / np.log(6.4))
    return mels


def _mel_to_hertz(mels: np.ndarray) -> np.ndarray:
    mels = np.asarray(mels, dtype=np.float64)
    freq = 200.0 * mels / 3.0
    log_region = mels >= 15.0
    freq[log_region] = 1000.0 * np.exp(np.log(6.4) / 27.0 * (mels[log_region] - 15.0))
    return freq


@lru_cache(maxsize=1)
def mel_filters() -> np.ndarray:
    """(N_FFT // 2 + 1, N_MELS) triangular filters, 0–8 kHz, slaney scale and slaney area normalisation."""
    fft_freqs = np.linspace(0, SAMPLE_RATE // 2, N_FFT // 2 + 1)
    mel_edges = np.linspace(_hertz_to_mel(np.array([0.0]))[0], _hertz_to_mel(np.array([8000.0]))[0], N_MELS + 2)
    filter_freqs = _mel_to_hertz(mel_edges)
    filter_diff = np.diff(filter_freqs)
    slopes = filter_freqs[np.newaxis, :] - fft_freqs[:, np.newaxis]
    down = -slopes[:, :-2] / filter_diff[:-1]
    up = slopes[:, 2:] / filter_diff[1:]
    filters = np.maximum(0.0, np.minimum(down, up))
    return filters * (2.0 / (filter_freqs[2:N_MELS + 2] - filter_freqs[:N_MELS]))[np.newaxis, :]


def prepare_audio(audio: np.ndarray) -> np.ndarray:
    """Last 8 s of 16 kHz float audio; shorter audio is left-padded with zeros (pipecat audio_utils)."""
    audio = np.asarray(audio, dtype=np.float32).reshape(-1)
    if len(audio) >= N_SAMPLES:
        return audio[-N_SAMPLES:]
    return np.pad(audio, (N_SAMPLES - len(audio), 0))


def log_mel(audio: np.ndarray) -> np.ndarray:
    """(N_MELS, N_FRAMES) float32 features of exactly N_SAMPLES samples, as WhisperFeatureExtractor(do_normalize=True)."""
    audio = np.asarray(audio, dtype=np.float32).reshape(-1)
    if len(audio) != N_SAMPLES:
        raise ValueError(f"Smart Turn 需要 {N_SAMPLES} samples，收到 {len(audio)}")
    audio = (audio - audio.mean()) / np.sqrt(audio.var() + 1e-7)
    padded = np.pad(audio.astype(np.float64), N_FFT // 2, mode="reflect")
    frames = np.lib.stride_tricks.sliding_window_view(padded, N_FFT)[::HOP_LENGTH]
    window = np.hanning(N_FFT + 1)[:-1]
    power = np.abs(np.fft.rfft(frames * window, n=N_FFT, axis=1)) ** 2
    mel = np.maximum(1e-10, power @ mel_filters()).T
    spec = np.log10(mel)[:, :-1]
    spec = np.maximum(spec, spec.max() - 8.0)
    return ((spec + 4.0) / 4.0).astype(np.float32)


class SmartTurnModel:
    """Callable: float audio (any length, 16 kHz) → END_OF_TURN probability in [0, 1]."""

    def __init__(self, model_dir: Path = MODEL_DIR):
        import onnxruntime as ort

        onnx_path, preprocessor_path = model_dir / ONNX_FILE, model_dir / PREPROCESSOR_FILE
        for path in (onnx_path, preprocessor_path):
            if not path.is_file():
                raise RuntimeError(f"缺少 Smart Turn 模型檔：{path}")
        config = json.loads(preprocessor_path.read_text(encoding="utf-8"))
        expected = {"sampling_rate": SAMPLE_RATE, "n_fft": N_FFT, "hop_length": HOP_LENGTH,
                    "feature_size": N_MELS, "n_samples": N_SAMPLES, "nb_max_frames": N_FRAMES, "dither": 0.0}
        mismatched = {key: config.get(key) for key, value in expected.items() if config.get(key) != value}
        if mismatched:
            raise RuntimeError(f"Smart Turn 前處理設定與實作不符：{mismatched}")
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = INTRA_OP_THREADS
        self.session = ort.InferenceSession(str(onnx_path), sess_options=opts, providers=["CPUExecutionProvider"])
        self.input_name = self.session.get_inputs()[0].name

    def __call__(self, audio: np.ndarray) -> float:
        features = log_mel(prepare_audio(audio))[np.newaxis]
        (logits,) = self.session.run(None, {self.input_name: features})
        return float(1.0 / (1.0 + np.exp(-float(logits.reshape(-1)[0]))))


@lru_cache(maxsize=1)
def load_model() -> SmartTurnModel:
    return SmartTurnModel()
