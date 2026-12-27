"""V4 模型接收、V5 推論與降級。降級用替身與 Event 控制；真模型的檢查在 AI_models/rushia_emotion/ 還沒交付時會標示 skipped。"""
from __future__ import annotations

import hashlib
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from long_script import FIELD_ORDER, HEAVIEST, LINES, deltas

from agent.affect.engine import advance, initial_state, stimulate
from agent.perception import rushia_appraisal as ra
from agent.perception.rushia_appraisal import Appraiser, AppraisalUnavailable, OnnxScorer

SAFETY = 8  # 只防測試卡死；正常不會等到
VA_DIR = ra.PROJECT_ROOT / "AI_models" / "cmu_emo_bert" / "onnx"
RESULT = deltas(HEAVIEST)


class DegradeTests(unittest.TestCase):
    def appraiser(self, score, timeout: float = SAFETY) -> Appraiser:
        appraiser = Appraiser(score, timeout)
        self.addCleanup(appraiser.close)
        return appraiser

    def assert_only_time_passes(self, appraisal) -> None:
        self.assertEqual(appraisal.deltas, {})
        self.assertTrue(appraisal.error)
        state = stimulate(initial_state(0.0), RESULT, 0.0)
        after, faded = stimulate(state, appraisal.deltas, 60.0), advance(state, 60.0)
        self.assertEqual((after.now, after.base, after.at), (faded.now, faded.base, faded.at))

    def test_normal_result_is_used(self) -> None:
        appraisal = self.appraiser(lambda text: RESULT).appraise("滾")
        self.assertEqual((appraisal.deltas, appraisal.error), (RESULT, ""))

    def test_missing_model(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            def score(text):
                return OnnxScorer(Path(folder))(text)
            appraisal = self.appraiser(score).appraise("嗨")
        self.assertIn("缺少本機六欄模型", appraisal.error)
        self.assert_only_time_passes(appraisal)

    def test_exception(self) -> None:
        def score(text):
            raise OSError("壞掉了")
        self.assert_only_time_passes(self.appraiser(score).appraise("嗨"))

    def test_timeout_drops_the_late_result_and_does_not_queue(self) -> None:
        release, calls = threading.Event(), []
        self.addCleanup(release.set)

        def score(text):
            calls.append(text)
            if text == "慢":
                release.wait(SAFETY)
            return {**RESULT, "shy": float(len(calls))}
        appraiser = self.appraiser(score, timeout=0.05)
        self.assert_only_time_passes(appraiser.appraise("慢"))
        refused = appraiser.appraise("卡住時的下一句")
        self.assertIn("尚未完成", refused.error)
        self.assert_only_time_passes(refused)
        self.assertEqual(calls, ["慢"])
        release.set()
        appraiser._executor.submit(int).result(SAFETY)  # 等遲到的那一筆真的跑完
        self.assertEqual(appraiser.appraise("之後").deltas["shy"], 2.0)

    def test_back_to_back_turns_are_never_refused(self) -> None:
        appraiser = self.appraiser(lambda text: RESULT)
        self.assertEqual({appraiser.appraise("嗨").error for _ in range(2000)}, {""})

    def test_warm_up_waits_past_the_deadline_and_reports_errors(self) -> None:
        def slow(text):
            time.sleep(0.05)
            return RESULT
        self.assertEqual(self.appraiser(slow, timeout=0.001).warm_up(), "")

        def broken(text):
            raise OSError("壞掉了")
        self.assertIn("壞掉了", self.appraiser(broken).warm_up())


class ScoreTests(unittest.TestCase):
    def score(self, values):
        with patch.object(ra, "load_scorer", lambda: lambda text: values):
            return ra.score_text("嗨")

    def test_values_are_clipped_to_the_engine_range(self) -> None:
        self.assertEqual(tuple(self.score([-9.0, 9.0, 0.5, 0.0, -2.0, 3.0]).values()), (-2.0, 3.0, 0.5, 0.0, -2.0, 3.0))

    def test_wrong_shape_or_not_finite_is_a_failure(self) -> None:
        for values in ([1.0, 2.0], [float("nan")] * 6, [float("inf")] * 6):
            with self.assertRaises(AppraisalUnavailable):
                self.score(values)


class ManifestTests(unittest.TestCase):
    """不需要真模型：載入前就要擋下來源、欄位、雜湊不符的交付。"""

    def load(self, **changes):
        with tempfile.TemporaryDirectory() as folder:
            for name in ("model.onnx", "tokenizer.json"):
                (Path(folder) / name).write_bytes(name.encode())
            manifest = {
                "source": "lineM1-s0", "fields": list(FIELD_ORDER),
                "model_file": "model.onnx", "tokenizer_file": "tokenizer.json",
                "sha256": {name: hashlib.sha256(name.encode()).hexdigest() for name in ("model.onnx", "tokenizer.json")},
                **changes,
            }
            (Path(folder) / ra.MANIFEST_FILE).write_text(json.dumps(manifest), encoding="utf-8")
            return OnnxScorer(Path(folder))

    def test_mismatches_are_rejected(self) -> None:
        cases = {
            "模型來源": {"source": "line-s0"},
            "六欄順序": {"fields": list(reversed(FIELD_ORDER))},
            "雜湊": {"sha256": {"model.onnx": "0", "tokenizer.json": "0"}},
            "缺少": {"model_file": "missing.onnx"},
        }
        for reason, changes in cases.items():
            with self.subTest(reason), self.assertRaisesRegex(AppraisalUnavailable, reason):
                self.load(**changes)

    @unittest.skipUnless((VA_DIR / "emotion_va_int8.onnx").is_file(), "沒有同架構的 VA 模型可借用")
    def test_a_real_graph_with_other_outputs_is_rejected(self) -> None:
        # 借同架構的 VA 模型走一次真的載入、分詞與推論；它只有 2 個輸出，必須被擋下。
        files = {name: str(VA_DIR / name) for name in ("emotion_va_int8.onnx", "tokenizer.json")}
        scorer = self.load(model_file=files["emotion_va_int8.onnx"], tokenizer_file=files["tokenizer.json"],
                           sha256={path: hashlib.sha256(Path(path).read_bytes()).hexdigest() for path in files.values()})
        with patch.object(ra, "load_scorer", lambda: scorer), self.assertRaisesRegex(AppraisalUnavailable, "6 個"):
            ra.score_text("你好")


@unittest.skipUnless((ra.MODEL_DIR / ra.MANIFEST_FILE).is_file(), "AI_models/rushia_emotion/ 尚未交付")
class DeliveredModelTests(unittest.TestCase):
    def test_samples_match_the_delivery(self) -> None:
        scorer = ra.load_scorer()  # 載入時已核對來源、欄位順序與雜湊
        samples = scorer.manifest["samples"]
        self.assertEqual(len(samples), 20)
        for sample in samples:
            for got, expected in zip(scorer(sample["text"]), sample["output"], strict=True):
                self.assertAlmostEqual(got, expected, delta=1e-3, msg=sample["text"])

    def test_the_longest_sentence_meets_the_deadline(self) -> None:
        appraiser = Appraiser()
        self.addCleanup(appraiser.close)
        self.assertEqual(appraiser.warm_up(), "")
        results = [appraiser.appraise("我今天真的很難過，想跟你說說話。" * 30) for _ in range(20)]
        print(f"\n截到上限的長句 20 次：最大 {max(r.seconds for r in results) * 1000:.0f} ms")
        self.assertEqual({r.error for r in results}, {""})

    def test_latency_after_warm_up(self) -> None:
        appraiser = Appraiser(timeout=SAFETY)
        self.addCleanup(appraiser.close)
        self.assertEqual(appraiser.warm_up(), "")
        seconds = sorted(appraiser.appraise(LINES[i % len(LINES)][2]).seconds for i in range(100))
        print(f"\n六欄推論 100 次：中位 {seconds[49] * 1000:.1f} ms、P95 {seconds[94] * 1000:.1f} ms、最大 {seconds[-1] * 1000:.1f} ms")
        self.assertLessEqual(seconds[94], 0.050)


if __name__ == "__main__":
    unittest.main()
