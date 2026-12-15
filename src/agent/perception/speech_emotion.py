"""Categorical emotion of one utterance's audio (emotion2vec_plus_base, fp32 ONNX on CPU).

The ONNX graph is a local export of emotion2vec/emotion2vec_plus_base (FunASR) that includes the waveform
normalisation, mean pooling and the 9-class head; it takes 16 kHz mono float32 audio and returns logits.
INT8 quantisation is not used: it changed top labels on short clips and ran slower on CPU (ConvInteger).
The scores are recorded and drive no behaviour.
"""

from __future__ import annotations

import hashlib
from functools import lru_cache
from pathlib import Path

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parents[3]
MODEL_DIR = PROJECT_ROOT / "AI_models" / "emotion2vec_plus_base" / "onnx"
ONNX_FILE = "emotion2vec_plus_base.fp32.onnx"
INTRA_OP_THREADS = 4
# Order of the model's tokens.txt.
LABELS = ("angry", "disgusted", "fearful", "happy", "neutral", "other", "sad", "surprised", "unknown")


class SpeechEmotionUnavailable(RuntimeError):
    """The local speech emotion model is missing or failed; the utterance has no reading."""


class OnnxScorer:
    """Softmax over LABELS for one utterance; no torch or funasr."""

    def __init__(self, model_dir: Path = MODEL_DIR):
        import onnxruntime as ort

        onnx_path = model_dir / ONNX_FILE
        if not onnx_path.is_file():
            raise SpeechEmotionUnavailable(f"缺少本機語音情緒模型檔：{onnx_path}")
        with onnx_path.open("rb") as f:
            self.model_sha = hashlib.file_digest(f, "sha256").hexdigest()[:12]
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = INTRA_OP_THREADS
        self.session = ort.InferenceSession(str(onnx_path), sess_options=opts, providers=["CPUExecutionProvider"])

    def __call__(self, audio: np.ndarray) -> list[float]:
        wav = np.asarray(audio, dtype=np.float32).reshape(1, -1)
        (logits,) = self.session.run(["logits"], {"wav": wav})
        logits = logits[0].astype(np.float64)
        probs = np.exp(logits - logits.max())
        return (probs / probs.sum()).tolist()


@lru_cache(maxsize=1)
def load_scorer() -> OnnxScorer:
    return OnnxScorer()


def score_audio(audio: np.ndarray) -> dict:
    """{top, scores {label: prob}, model_sha} of one utterance; blocking. Any failure is SpeechEmotionUnavailable."""
    try:
        scorer = load_scorer()
        probs = scorer(audio)
    except SpeechEmotionUnavailable:
        raise
    except Exception as exc:
        raise SpeechEmotionUnavailable(f"語音情緒模型推論失敗：{type(exc).__name__}: {exc}") from exc
    scores = dict(zip(LABELS, probs, strict=True))
    return {"top": max(scores, key=scores.get), "scores": scores, "model_sha": scorer.model_sha}
