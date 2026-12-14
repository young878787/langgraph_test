"""Valence/arousal of one user sentence (cmu_emo_bert regression, ONNX INT8 on CPU).

Ported from cmu_chat backend/app/emotion.py: only the scorer (OnnxScorer, score_text). EMA, dynamics and routing
are not ported; the scores are recorded and drive no behaviour.
"""

from __future__ import annotations

import hashlib
from functools import lru_cache
from pathlib import Path

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parents[3]
MODEL_DIR = PROJECT_ROOT / "AI_models" / "cmu_emo_bert" / "onnx"
ONNX_FILE = "emotion_va_int8.onnx"
TOKENIZER_FILE = "tokenizer.json"
INTRA_OP_THREADS = 4
VA_MIN, VA_MAX = 1.0, 9.0
MAX_LENGTH = 256


class EmotionUnavailable(RuntimeError):
    """The local emotion model is missing or failed; the turn has no reading."""


class OnnxScorer:
    """(V, A) of the current sentence from the exported ONNX model and its tokenizer.json; no transformers or torch."""

    def __init__(self, model_dir: Path = MODEL_DIR):
        import onnxruntime as ort
        from tokenizers import Tokenizer

        onnx_path, tokenizer_path = model_dir / ONNX_FILE, model_dir / TOKENIZER_FILE
        missing = [str(path) for path in (onnx_path, tokenizer_path) if not path.is_file()]
        if missing:
            raise EmotionUnavailable(f"缺少本機情緒模型檔：{', '.join(missing)}")
        self.model_sha = hashlib.sha256(onnx_path.read_bytes()).hexdigest()[:12]
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = INTRA_OP_THREADS
        self.session = ort.InferenceSession(str(onnx_path), sess_options=opts, providers=["CPUExecutionProvider"])
        self.tokenizer = Tokenizer.from_file(str(tokenizer_path))
        self.tokenizer.no_padding()
        self.tokenizer.enable_truncation(max_length=MAX_LENGTH, strategy="longest_first")

    def encode(self, curr: str) -> dict[str, list[int]]:
        # The first segment is always empty, bit-identical to the training format.
        enc = self.tokenizer.encode("", curr)
        return {"input_ids": enc.ids, "token_type_ids": enc.type_ids, "attention_mask": enc.attention_mask}

    def __call__(self, curr: str) -> tuple[float, float]:
        feeds = {key: np.array([value], dtype=np.int64) for key, value in self.encode(curr).items()}
        (va,) = self.session.run(["va_logits"], feeds)
        return (float(np.clip(float(va[0][0]), VA_MIN, VA_MAX)),
                float(np.clip(float(va[0][1]), VA_MIN, VA_MAX)))


@lru_cache(maxsize=1)
def load_scorer() -> OnnxScorer:
    return OnnxScorer()


def score_text(text: str) -> tuple[float, float, str]:
    """(V, A, model sha) of one sentence; blocking, so callers run it in a thread. Any failure is EmotionUnavailable."""
    try:
        scorer = load_scorer()
        valence, arousal = scorer(text)
    except EmotionUnavailable:
        raise
    except Exception as exc:
        raise EmotionUnavailable(f"情緒模型推論失敗：{type(exc).__name__}: {exc}") from exc
    return valence, arousal, scorer.model_sha
