"""LLM 失敗時不輸出錯誤台詞、不寫假歷史、重試計入同一時限；非法設定在送出前擋下。"""
from __future__ import annotations

import http.client
import io
import unittest
import urllib.error
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

from support import ATTACK, REPLY, VLLM_ENV, FakeAppraiser, FakeClock, FakeHttp, FakeResponse, history, isolated, sse

import main
from agent.affect.engine import overflow
from agent.config import AgentConfig
from agent.graph import build_graph, new_state
from agent.llm.providers import GoogleAIStudioProvider, MockProvider, ProviderError, get_provider

FAILURES = {
    "空內容": "",
    "只有思考內容": "<think>先想一下</think>",
    "逾時": TimeoutError("timed out"),
    "斷線": urllib.error.URLError("connection refused"),
    "讀到一半斷線": http.client.IncompleteRead(b""),
    "沒有結尾就斷線": sse(done=False),
    "不是 JSON": b"data: <html>\n\n",
    "伺服器錯誤事件": b'data: {"error": {"message": "engine dead"}}\n\n',
}
MESSAGES = [{"role": "system", "content": "系統"}, {"role": "user", "content": "你好"}]


def run_turn(state: dict, text: str = "你好", emit=None) -> dict:
    return build_graph(AgentConfig(), emit).invoke({**state, "user_input": text})


class FailedReplyTests(unittest.TestCase):
    def test_failed_reply_is_not_spoken_and_history_is_untouched(self) -> None:
        for name, failure in FAILURES.items():
            for turns in (0, 9):
                with self.subTest(failure=name, turns=turns):
                    http_, shown = FakeHttp(reply=failure), []
                    with isolated(http_):
                        state = new_state(AgentConfig())
                        state["conversation_history"] = history(turns)
                        state = run_turn(state, emit=shown.append)
                    self.assertEqual((state["response"], shown, state["response_outcome"]), ("", [], "failed"))
                    self.assertTrue(state["response_error"])
                    self.assertEqual(state["conversation_history"], history(turns))
                    # 逾時與伺服器明講的錯誤不重試，其餘只重試一次。
                    self.assertEqual(len(http_.payloads), 1 if name in ("逾時", "伺服器錯誤事件") else 2)

    def test_next_turn_after_a_failure_is_normal(self) -> None:
        http_ = FakeHttp(reply="")
        with isolated(http_):
            state = run_turn(new_state(AgentConfig()), "第一句")
            http_.reply = REPLY
            state = run_turn(state, "第二句")
        self.assertEqual(state["conversation_history"],
                         [{"role": "user", "content": "第二句"}, {"role": "assistant", "content": REPLY}])
        self.assertEqual(len(http_.payloads[-1]["messages"]), 2)

    def test_empty_reply_is_retried_once(self) -> None:
        http_ = FakeHttp(reply=["", REPLY])
        with isolated(http_):
            state = run_turn(new_state(AgentConfig()))
        self.assertEqual((state["response"], state["response_outcome"], state["response_error"], state["llm_attempts"]),
                         (REPLY, "ok", "", 2))

    def test_only_temporary_http_errors_are_retried(self) -> None:
        for code, requests in ((400, 1), (401, 1), (404, 1), (429, 2), (500, 2), (503, 2)):
            with self.subTest(code=code):
                def fail(payload, timeout, code=code):
                    return urllib.error.HTTPError("http://fake.invalid", code, "x", {}, io.BytesIO(b"details"))
                http_ = FakeHttp(reply=fail)
                with isolated(http_):
                    state = run_turn(new_state(AgentConfig()))
                self.assertEqual((len(http_.payloads), state["response"]), (requests, ""))
                self.assertIn(f"HTTP {code}: details", state["response_error"])


class VentTests(unittest.TestCase):
    """說出口才會緩和（契約 C10、C18）。"""

    def after_attacks(self, reply) -> tuple[dict, dict]:
        """連兩句最重的攻擊；回傳 (第二句聽完、回覆之前, 第二句整輪之後) 的狀態。"""
        seen = {}
        with isolated(FakeHttp(reply=["", "", *([reply] * 2)]), appraiser=FakeAppraiser({"滾": ATTACK})):
            graph = build_graph(AgentConfig(), clock=lambda: 0.0)
            state = graph.invoke({**new_state(AgentConfig(), now=0.0), "user_input": "滾"})
            for step in graph.stream({**state, "user_input": "滾"}, stream_mode="updates"):
                seen.update(step)
        return seen["appraise"]["affect"], seen["writeback"].get("affect", seen["appraise"]["affect"])

    def test_nothing_sent_means_no_relief(self) -> None:
        before, after = self.after_attacks("")
        self.assertGreater(overflow(before), 0)
        self.assertEqual(after, before)

    def test_relief_follows_how_much_was_said(self) -> None:
        def anger(reply) -> float:
            before, after = self.after_attacks(reply)
            return before.now["genuinely_angry"] - after.now["genuinely_angry"]

        full = anger("你夠了沒。我很生氣。")
        # 這時她最少說 1 句：講完一句才斷線算說完，連一句都沒講完不算。
        one, none = (anger(sse(text, done=False)) for text in ("你夠了沒。我", "你夠了，我"))
        self.assertGreater(full, 0.05)
        self.assertEqual((one, none), (full, 0.0))


class DeadlineTests(unittest.TestCase):
    def run_with_short_deadline(self):
        config = AgentConfig(first_text_timeout_seconds=2.5)
        return build_graph(config).invoke({**new_state(config), "user_input": "你好"})

    def test_slow_first_text_uses_extended_default(self):
        clock = FakeClock()

        def slow(payload, timeout):
            self.assertGreater(timeout, 3)
            clock.now += 3
            return REPLY

        with isolated(FakeHttp(reply=slow), clock=clock):
            result = run_turn(new_state(AgentConfig()))
        self.assertEqual((result["response"], result["llm_attempts"]), (REPLY, 1))

    def test_silence_is_given_up_at_the_first_text_limit(self) -> None:
        clock = FakeClock()

        def hang(payload, timeout):
            clock.now += timeout
            return TimeoutError("timed out")

        http_ = FakeHttp(reply=hang)
        with isolated(http_, clock=clock):
            start = clock.now
            state = self.run_with_short_deadline()
        self.assertEqual((state["response"], len(http_.payloads)), ("", 1))
        self.assertAlmostEqual(clock.now - start, 2.5)

    def test_retry_shares_the_same_limit(self) -> None:
        clock, timeouts = FakeClock(), []

        def slow_failure(payload, timeout):
            timeouts.append(timeout)
            clock.now += min(2, timeout)
            return ConnectionError("reset")

        with isolated(FakeHttp(reply=slow_failure), clock=clock):
            start = clock.now
            self.run_with_short_deadline()
        self.assertEqual(timeouts, [2.5, 0.5])
        self.assertAlmostEqual(clock.now - start, 2.5)

    def dripping(self, clock: FakeClock, first: bytes, seconds: float) -> dict:
        class Dripping(FakeResponse):
            def read1(self, size=-1):
                clock.now += seconds
                return super().read1(size) or b": keep-alive\n"

        with isolated(FakeHttp(reply=lambda payload, timeout: Dripping(first)), clock=clock):
            return self.run_with_short_deadline()

    def test_keep_alives_do_not_count_as_text(self) -> None:
        clock = FakeClock()
        start = clock.now
        state = self.dripping(clock, sse(done=False), 0.5)
        self.assertEqual(state["response"], "")
        self.assertLessEqual(clock.now - start, 3.0)

    def test_reply_that_never_ends_is_cut_at_the_turn_limit(self) -> None:
        clock = FakeClock()
        start = clock.now
        state = self.dripping(clock, sse("哼，前半句", done=False), 2)
        self.assertEqual((state["response"], state["response_outcome"]), ("哼，", "partial"))
        self.assertLessEqual(clock.now - start, 32.0)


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

    def test_request_carries_the_configured_model_and_the_mood(self) -> None:
        http_ = FakeHttp()
        with isolated(http_, appraiser=FakeAppraiser({"滾": ATTACK})):
            state = run_turn(new_state(AgentConfig()), "滾")
        (payload,) = http_.payloads
        self.assertEqual((payload["model"], payload["stream"], payload["temperature"]), ("fake-model", True, 0.65))
        self.assertIn(state["thought"], payload["messages"][-1]["content"])

    def test_bad_settings_stop_the_cli_before_the_menu(self) -> None:
        for env in ({"LLM_BACKEND": "openrouter"}, {**VLLM_ENV, "AI_MODEL": ""}):
            for argv in (["main.py"], ["main.py", "--continuous"]):
                with self.subTest(env=env, argv=argv):
                    http_, out = FakeHttp(), io.StringIO()
                    with isolated(http_, env=env) as folder, patch("builtins.input", side_effect=AssertionError("不該進選單")), \
                            patch("sys.argv", argv), redirect_stdout(out):
                        main.main()
                        for name in ("error.log", "prompts.md", "life.log"):
                            self.assertTrue((folder / name).is_file(), name)
                    self.assertIn("❌", out.getvalue())
                    self.assertEqual(http_.payloads, [])


class GoogleProviderTests(unittest.TestCase):
    """google-genai 用替身 client；不驗證真實服務。"""

    def listen(self, stream, finish_by: float = 1030.0) -> list[str]:
        provider = GoogleAIStudioProvider.__new__(GoogleAIStudioProvider)
        provider.model = "fake-gemini"
        provider.client = SimpleNamespace(models=SimpleNamespace(generate_content_stream=stream))
        self.got = []
        for chunk in provider.stream(MESSAGES, 0.8, 200, finish_by, finish_by):
            self.got.append(chunk)
        return self.got

    def test_stream_errors_raise_and_never_become_text(self) -> None:
        for parts in ([], ["前半句"]):
            def broken(parts=parts, **kwargs):
                for part in parts:
                    yield SimpleNamespace(text=part)
                raise ConnectionError("network down")
            with self.subTest(parts=parts), isolated():
                with self.assertRaises(ProviderError) as caught:
                    self.listen(broken)
                self.assertTrue(caught.exception.retryable)
                self.assertEqual(self.got, parts)

    def test_request_uses_the_time_left_and_the_system_prompt(self) -> None:
        seen = []

        def stream(**kwargs):
            seen.append(kwargs)
            return iter([SimpleNamespace(text=None), SimpleNamespace(text="好")])

        with isolated():
            self.assertEqual(self.listen(stream), ["好"])
        (request,) = seen
        self.assertEqual((request["config"].http_options.timeout, request["config"].system_instruction), (30000, "系統"))
        self.assertEqual([(c.role, c.parts[0].text) for c in request["contents"]], [("user", "你好")])


if __name__ == "__main__":
    unittest.main()
