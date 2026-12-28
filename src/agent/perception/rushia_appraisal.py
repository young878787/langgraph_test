"""Six feeling changes (-2 to +3) one user sentence causes in Rushia (rushia emotion model, ONNX on CPU).

The model is trained and exported in cmu_emo_bert (fp32: INT8 lost too much accuracy); the manifest.json format is in
docs/plans/completed/2026-12-25-rushia-emotion-model.md section 3. The scores are changes, not her state: agent.affect
turns them into state. Any failure means "no changes this turn", so the caller only applies the passage of time.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import numpy as np

from agent.affect.params import DELTA_MAX, DELTA_MIN, FIELDS

PROJECT_ROOT = Path(__file__).resolve().parents[3]
MODEL_DIR = PROJECT_ROOT / "AI_models" / "rushia_emotion"
MANIFEST_FILE = "manifest.json"
SOURCE = "lineM1-s0"
INTRA_OP_THREADS = 4
MAX_LENGTH = 256
TIMEOUT_SECONDS = 0.3  # a sentence cut at MAX_LENGTH takes about 0.25 s; typical ones 0.03 s
FIELD_NAMES = tuple(f.name for f in FIELDS)


class AppraisalUnavailable(RuntimeError):
    """The model is missing, does not match its manifest, or failed; the turn has no feeling changes."""


@dataclass(frozen=True)
class Appraisal:
    deltas: dict[str, float] = field(default_factory=dict)  # empty when there is no result
    error: str = ""
    seconds: float = 0.0  # how long the reply waited


class OnnxScorer:
    """Six changes of the current sentence, in FIELD_NAMES order; no transformers or torch."""

    def __init__(self, model_dir: Path = MODEL_DIR):
        import onnxruntime as ort
        from tokenizers import Tokenizer

        manifest_path = model_dir / MANIFEST_FILE
        if not manifest_path.is_file():
            raise AppraisalUnavailable(f"缺少本機六欄模型：{manifest_path}")
        self.manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if self.manifest["source"] != SOURCE:
            raise AppraisalUnavailable(f"模型來源是 {self.manifest['source']}，應為 {SOURCE}")
        if tuple(self.manifest["fields"]) != FIELD_NAMES:
            raise AppraisalUnavailable(f"模型的六欄順序與契約 4.1 不同：{self.manifest['fields']}")
        model, tokenizer = (self._verified(model_dir, self.manifest[key]) for key in ("model_file", "tokenizer_file"))
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = INTRA_OP_THREADS
        self.session = ort.InferenceSession(model, sess_options=opts, providers=["CPUExecutionProvider"])
        self.tokenizer = Tokenizer.from_buffer(tokenizer)
        self.tokenizer.no_padding()
        self.tokenizer.enable_truncation(max_length=MAX_LENGTH, strategy="longest_first")

    def _verified(self, model_dir: Path, name: str) -> bytes:
        path = model_dir / name
        if not path.is_file():
            raise AppraisalUnavailable(f"缺少本機六欄模型：{path}")
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != self.manifest["sha256"][name]:
            raise AppraisalUnavailable(f"{name} 的雜湊與 {MANIFEST_FILE} 不符")
        return data

    def __call__(self, curr: str) -> list[float]:
        # The first segment is always empty, bit-identical to the training format.
        enc = self.tokenizer.encode("", curr)
        ids = {"input_ids": enc.ids, "token_type_ids": enc.type_ids, "attention_mask": enc.attention_mask}
        (output,) = self.session.run(None, {key: np.array([value], dtype=np.int64) for key, value in ids.items()})
        return output[0].astype(float).tolist()


@lru_cache(maxsize=1)
def load_scorer() -> OnnxScorer:
    return OnnxScorer()


def score_text(text: str) -> dict[str, float]:
    """Changes of one sentence, clipped to the engine's range; blocking. Any failure is AppraisalUnavailable."""
    try:
        values = load_scorer()(text)
        if len(values) != len(FIELD_NAMES) or not np.isfinite(values).all():
            raise ValueError(f"輸出不是 {len(FIELD_NAMES)} 個有限數值：{values}")
    except AppraisalUnavailable:
        raise
    except Exception as exc:
        raise AppraisalUnavailable(f"六欄模型推論失敗：{type(exc).__name__}: {exc}") from exc
    return dict(zip(FIELD_NAMES, np.clip(values, DELTA_MIN, DELTA_MAX).tolist(), strict=True))


class Appraiser:
    """Runs score_text with a deadline. One inference at a time: while a late one is running, new ones are refused."""

    def __init__(self, score: Callable[[str], dict[str, float]] = score_text, timeout: float = TIMEOUT_SECONDS):
        self._score = score
        self._timeout = timeout
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="rushia-appraisal")
        self._slot = threading.BoundedSemaphore(1)

    def warm_up(self) -> str:
        """Load the model before the first turn, which would otherwise time out; returns the error, if any."""
        return self._run("暖機", None).error

    def appraise(self, text: str) -> Appraisal:
        """Never raises. A result that arrives after the deadline is dropped, never applied to a later turn."""
        return self._run(text, self._timeout)

    def close(self) -> None:
        self._executor.shutdown(wait=False)

    def _work(self, text: str) -> dict[str, float]:
        try:
            return self._score(text)
        finally:
            self._slot.release()  # before the result is visible, so the next turn is never refused by mistake

    def _run(self, text: str, timeout: float | None) -> Appraisal:
        started = time.perf_counter()
        if not self._slot.acquire(blocking=False):
            return Appraisal(error="前一句的六欄推論尚未完成")
        future = self._executor.submit(self._work, text)
        try:
            deltas, error = future.result(timeout), ""
        except TimeoutError:
            deltas, error = {}, f"六欄推論超過 {self._timeout * 1000:.0f} ms"
        except Exception as exc:
            deltas, error = {}, f"{type(exc).__name__}: {exc}"
        return Appraisal(deltas, error, time.perf_counter() - started)


@lru_cache(maxsize=1)
def shared_appraiser() -> Appraiser:
    """整個行程共用一個，模型只載入一次。"""
    return Appraiser()
