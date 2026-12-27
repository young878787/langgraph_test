"""P1：LLM 失敗時不輸出錯誤台詞、不寫假歷史、重試計入同一總時限；非法設定在送出前擋下。"""
from __future__ import annotations

import http.client
import io
import unittest
import urllib.error
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

from support import JUDGE_JSON, REPLY, VLLM_ENV, FakeClock, FakeHttp, FakeResponse, history, isolated

import main
from agent.config import AgentConfig
from agent.graph import build_graph, new_state
from agent.llm import providers
from agent.llm.providers import GoogleAIStudioProvider, MockProvider, VllmProvider, get_provider
from agent.nodes.writeback import writeback

FAILURES = {
    "空內容": "",
    "只有思考內容": "<think>先想一下</think>",
    "逾時": TimeoutError("timed out"),
    "斷線": urllib.error.URLError("connection refused"),
    "讀到一半斷線": http.client.IncompleteRead(b""),
}


def run_turn(state: dict, text: str = "你好") -> dict:
    state["user_input"] = text
    return build_graph(AgentConfig()).invoke(state)


class FailedReplyTests(unittest.TestCase):
    def test_failed_reply_is_not_spoken_and_history_is_untouched(self) -> None:
        for name, failure in FAILURES.items():
            for turns in (0, 9):
                with self.subTest(failure=name, turns=turns):
                    http_ = FakeHttp(reply=failure, judge=failure)
                    with isolated(http_):
                        state = new_state(AgentConfig())
                        state["conversation_history"] = history(turns)
                        if "memory_summary_buffer" in state:
                            state["memory_summary_buffer"] = history(turns)
                        state = run_turn(state)
                    self.assertEqual(state["response"], "")
                    self.assertEqual(state["conversation_history"], history(turns))
                    self.assertFalse(state["fallback_used"])
                    # 每個用途最多 3 次嘗試，judge 失敗不再整組重來；有文字但不是 JSON 才會再問一次。摘要完全不呼叫。
                    judge = 2 if name == "只有思考內容" else 3
                    self.assertEqual((http_.count("judge"), http_.count("reply"), http_.count("summary")), (judge, 3, 0))

    def test_next_turn_after_a_failure_is_normal(self) -> None:
        http_ = FakeHttp(reply="")
        with isolated(http_):
            state = run_turn(new_state(AgentConfig()), "第一句")
            http_.reply = REPLY
            state = run_turn(state, "第二句")
        self.assertEqual(state["conversation_history"],
                         [{"role": "user", "content": "第二句"}, {"role": "assistant", "content": REPLY}])
        self.assertEqual(len(http_.replies()[-1]["messages"]), 2)

    def test_failure_outcome_and_attempts_are_recorded(self) -> None:
        http_ = FakeHttp(reply=TimeoutError("timed out"))
        with isolated(http_):
            state = run_turn(new_state(AgentConfig()))
            self.assertEqual(state["response_outcome"], "failed")
            self.assertIn("timed out", state["response_error"])
            self.assertEqual(state["llm_calls"], {"judge": {"calls": 1, "attempts": 1},
                                                  "response": {"calls": 1, "attempts": 3}})
            http_.reply = REPLY
            state = run_turn(state)
        self.assertEqual((state["response_outcome"], state["response_error"]), ("ok", ""))
        self.assertEqual(state["llm_calls"]["response"], {"calls": 1, "attempts": 1})

    def test_unsent_turn_does_not_count_as_an_outburst(self) -> None:
        state = {"action_stance": "emotion_burst", "trigger_counters": {"笨蛋": 3}, "stance_history": ["deadpan"],
                 "user_input": "你好", "response": "", "memory_enabled": True, "conversation_history": history(1),
                 "last_task_status": {"outcome": "rejected"}, "category": "task_request"}
        with isolated():
            after = {**state, **writeback(state, AgentConfig())}
        for key in ("trigger_counters", "stance_history", "conversation_history", "last_task_status"):
            self.assertEqual(after[key], state[key], key)


class DeadlineTests(unittest.TestCase):
    def test_retries_share_one_turn_deadline(self) -> None:
        clock = FakeClock()

        def hang(payload, timeout):
            clock.now += timeout
            return TimeoutError("timed out")

        with isolated(FakeHttp(reply=hang, judge=hang), clock=clock):
            config, start = AgentConfig(), clock.now
            state = run_turn(new_state(config))
        self.assertEqual(state["response"], "")
        self.assertLessEqual(clock.now - start, 30.0)

    def test_slow_judge_leaves_time_for_the_reply(self) -> None:
        clock = FakeClock()

        def hang(payload, timeout):
            clock.now += timeout
            return TimeoutError("timed out")

        http_ = FakeHttp(judge=hang)
        with isolated(http_, clock=clock):
            start = clock.now
            state = run_turn(new_state(AgentConfig()))
        self.assertEqual((state["judge_source"], state["response"]), ("rule", REPLY))
        self.assertLessEqual(clock.now - start, 10.0)

    def test_dripping_body_is_cut_at_the_deadline(self) -> None:
        clock = FakeClock()

        class Dripping(FakeResponse):
            def _drip(self, *args):
                clock.now += 5
                return b" "

            read = read1 = _drip

        with isolated(FakeHttp(reply=lambda payload, timeout: Dripping()), clock=clock):
            start = clock.now
            provider = get_provider(AgentConfig(), deadline=start + 30)
            with self.assertRaises(providers.ProviderError):
                provider.generate("系統", "你好", 0.8, 50)
        self.assertLessEqual(clock.now - start, 35.0)


class SettingsTests(unittest.TestCase):
    def provider(self, env: dict):
        with isolated(env=env):
            return get_provider(AgentConfig())

    def test_backend_and_model_settings(self) -> None:
        self.assertIsInstance(self.provider({"LLM_BACKEND": "mock"}), MockProvider)
        self.assertIsInstance(self.provider({}), MockProvider)
        for backend in ("openrouter", "vlm", "mock2"):
            with self.subTest(backend=backend), self.assertRaisesRegex(RuntimeError, backend):
                self.provider({**VLLM_ENV, "LLM_BACKEND": backend})
        for name in ("AI_MODEL", "AI_API_URL"):
            for blank in ("", "   "):
                with self.subTest(name=name, blank=blank), self.assertRaisesRegex(RuntimeError, name):
                    self.provider({**VLLM_ENV, name: blank})
        for name in ("GOOGLE_API_KEY", "GOOGLE_MODEL"):
            env = {"LLM_BACKEND": "google", "GOOGLE_API_KEY": "k", "GOOGLE_MODEL": "m", name: ""}
            with self.subTest(name=name), self.assertRaisesRegex(RuntimeError, name):
                self.provider(env)
        missing = {key: value for key, value in VLLM_ENV.items() if key != "AI_MODEL"}
        self.assertEqual(self.provider(missing).model, "BIRC-LLM")

    def test_valid_model_reaches_the_request(self) -> None:
        http_ = FakeHttp()
        with isolated(http_):
            run_turn(new_state(AgentConfig()))
        self.assertEqual({payload["model"] for payload in http_.payloads}, {"fake-model"})

    def test_bad_settings_stop_the_cli_before_the_menu(self) -> None:
        for env in ({"LLM_BACKEND": "openrouter"}, {**VLLM_ENV, "AI_MODEL": ""}):
            for argv in (["main.py"], ["main.py", "--continuous"]):
                with self.subTest(env=env, argv=argv):
                    http_, out = FakeHttp(), io.StringIO()
                    with isolated(http_, env=env), patch("builtins.input", side_effect=AssertionError("不該進選單")), \
                            patch("sys.argv", argv), redirect_stdout(out):
                        main.main()
                    self.assertIn("❌", out.getvalue())
                    self.assertEqual(http_.payloads, [])


class GoogleProviderTests(unittest.TestCase):
    """google-genai 用替身 client；不驗證真實服務。"""

    def provider(self, generate, stream=None) -> GoogleAIStudioProvider:
        provider = GoogleAIStudioProvider.__new__(GoogleAIStudioProvider)
        provider.model = "fake-gemini"
        provider.client = SimpleNamespace(models=SimpleNamespace(
            generate_content=generate, generate_content_stream=stream))
        return provider

    def test_failures_raise_instead_of_returning_text(self) -> None:
        def boom(**kwargs):
            raise ConnectionError("network down")

        empty = lambda **kwargs: SimpleNamespace(text=None, candidates=None)  # noqa: E731
        for generate in (boom, empty):
            for method, args in (("generate", ()), ("generate_json", ()), ("generate_with_history", (history(1),))):
                with self.subTest(method=method, kind=generate.__name__), isolated():
                    provider = self.provider(generate)
                    with self.assertRaises(providers.ProviderError):
                        getattr(provider, method)("系統", "你好", 0.8, *args)
                    self.assertEqual(provider.attempts, 3)

    def test_stream_errors_raise_and_never_become_text(self) -> None:
        def broken(parts):
            def stream(**kwargs):
                for part in parts:
                    yield SimpleNamespace(text=part)
                raise ConnectionError("network down")
            return stream

        for parts in ([], ["前半句"]):
            with self.subTest(parts=parts), isolated():
                got = []
                with self.assertRaises(providers.ProviderError):
                    for chunk in self.provider(None, broken(parts)).generate_stream("系統", "你好", 0.8):
                        got.append(chunk)
                self.assertEqual(got, parts)

    def test_empty_stream_raises(self) -> None:
        with isolated(), self.assertRaises(providers.ProviderError):
            list(self.provider(None, lambda **kwargs: iter([SimpleNamespace(text=None)])).generate_stream("系統", "你好", 0.8))

    def test_request_timeout_is_the_time_left(self) -> None:
        clock, seen = FakeClock(), []

        def slow(**kwargs):
            seen.append(kwargs["config"].http_options.timeout)
            clock.now += 20
            raise TimeoutError("timed out")

        with isolated(clock=clock):
            provider = self.provider(slow)
            provider.deadline = clock.now + 30
            with self.assertRaises(providers.ProviderError):
                provider.generate("系統", "你好", 0.8)
        self.assertEqual(seen, [30000, 9000])


class ParsedReplyTests(unittest.TestCase):
    def test_fake_http_defaults_are_a_normal_turn(self) -> None:
        with isolated(FakeHttp(judge=JUDGE_JSON)):
            state = run_turn(new_state(AgentConfig()))
        self.assertEqual((state["judge_source"], state["response"]), ("llm", REPLY))
        self.assertIsInstance(state["va_valence"], float)

    def test_vllm_error_text_is_never_returned(self) -> None:
        with isolated(FakeHttp(reply="")):
            provider = VllmProvider("http://fake.invalid", "", "fake-model")
            with self.assertRaises(providers.ProviderError):
                provider.generate("系統", "你好", 0.8, 50)


if __name__ == "__main__":
    unittest.main()
