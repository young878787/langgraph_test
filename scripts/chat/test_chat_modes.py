"""P2：兩個聊天模式的歷史、重啟、實際送出內容與紀錄。只走 main.py 的入口，請求全部是替身。"""
from __future__ import annotations

import io
import json
import re
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

from support import JUDGE_JSON, REPLY, FakeClock, FakeHttp, isolated

import main
from agent import history_store
from agent.llm.output_parser import streamable_text

GOOGLE_ENV = {"LLM_BACKEND": "google", "GOOGLE_API_KEY": "k", "GOOGLE_MODEL": "fake-gemini"}
MODES = {"選單 2": main.interactive_chat, "選單 3": main.continuous_chat_mode}


def chat(mode: str, *inputs: str) -> str:
    out = io.StringIO()
    with patch("builtins.input", side_effect=[*inputs, "quit"]), redirect_stdout(out):
        MODES[mode]()
    return out.getvalue()


def sent_history(payload: dict) -> list[dict]:
    """請求裡 system 與本句之間的歷史。"""
    return payload["messages"][1:-1]


def turns(count: int) -> list[str]:
    return [f"第{i}句問話" for i in range(1, count + 1)]


def numbered_replies(payload, timeout=None) -> str:
    return f"{payload['messages'][-1]['content'].replace('問話', '回覆')}，內容夠長可以通過各種最短長度的檢查。"


def expected(first: int, last: int) -> list[dict]:
    out = []
    for i in range(first, last + 1):
        out += [{"role": "user", "content": f"第{i}句問話"},
                {"role": "assistant", "content": f"第{i}句回覆，內容夠長可以通過各種最短長度的檢查。"}]
    return out


class HistoryWindowTests(unittest.TestCase):
    def test_memory_mode_sends_only_the_last_ten_turns_and_never_summarises(self) -> None:
        for count in (9, 10, 11, 21):
            with self.subTest(turns=count):
                http_ = FakeHttp(reply=numbered_replies)
                with isolated(http_):
                    chat("選單 3", *turns(count), "最後一句問話")
                self.assertEqual(sent_history(http_.replies()[-1]), expected(max(1, count - 9), count))
                self.assertEqual(http_.count("summary"), 0)

    def test_menu_2_really_has_no_memory(self) -> None:
        http_ = FakeHttp(reply=numbered_replies)
        with isolated(http_) as folder:
            chat("選單 2", *turns(11))
            self.assertFalse((folder / "data").exists())
        self.assertEqual([sent_history(p) for p in http_.replies()], [[]] * 11)
        self.assertEqual(http_.count("summary"), 0)
        for payload in http_.payloads[2:]:
            self.assertNotIn("第1句", str(payload["messages"]))

    def test_menu_2_does_not_carry_the_previous_request_as_task_status(self) -> None:
        judge = json.dumps({**json.loads(JUDGE_JSON), "category": "creative_task"})
        for mode, carried in (("選單 2", False), ("選單 3", True)):
            with self.subTest(mode=mode):
                http_ = FakeHttp(judge=judge)
                with isolated(http_):
                    chat(mode, "幫我寫一首海豚的詩", "你好")
                second_turn = str([p["messages"] for p in http_.payloads[2:]])
                self.assertEqual("海豚" in second_turn, carried)


class RestartTests(unittest.TestCase):
    def test_restart_continues_and_menu_2_does_not_see_it(self) -> None:
        http_ = FakeHttp(reply=numbered_replies)
        with isolated(http_):
            chat("選單 3", *turns(11))
            chat("選單 2", "選單二的問話")
            self.assertEqual(sent_history(http_.replies()[-1]), [])
            chat("選單 3", "重啟後的問話")
        self.assertEqual(sent_history(http_.replies()[-1]), expected(2, 11))

    def test_reset_forgets_now_and_after_restart(self) -> None:
        http_ = FakeHttp(reply=numbered_replies)
        with isolated(http_):
            chat("選單 3", *turns(3), "reset", "重置後的問話")
            self.assertEqual(sent_history(http_.replies()[-1]), [])
            chat("選單 3", "reset")
            chat("選單 3", "重啟後的問話")
        self.assertEqual(sent_history(http_.replies()[-1]), [])

    def test_failed_turn_is_not_saved(self) -> None:
        http_ = FakeHttp(reply=numbered_replies)
        with isolated(http_):
            chat("選單 3", *turns(2))
            http_.reply = TimeoutError("timed out")
            out = chat("選單 3", "失敗的問話")
            http_.reply = numbered_replies
            chat("選單 3", "重啟後的問話")
        self.assertEqual(sent_history(http_.replies()[-1]), expected(1, 2))
        self.assertNotIn("🤖 AI:", out)
        self.assertIn("沒有取得回覆", out)


class SavedFileTests(unittest.TestCase):
    def test_damaged_file_is_kept_aside_and_chat_still_works(self) -> None:
        for name, content in (("半截", b'{"version": 1, "mess'), ("不是 UTF-8", b"\xff\xfe\x00"), ("空檔", b""),
                              ("別的版本", b'{"version": 2, "messages": []}'),
                              ("角色不明", b'{"version": 1, "messages": [{"role": "system", "content": "x"}]}')):
            with self.subTest(content=name):
                http_ = FakeHttp(reply=numbered_replies)
                with isolated(http_):
                    path = history_store.HISTORY_PATH
                    path.parent.mkdir()
                    path.write_bytes(content)
                    out = chat("選單 3", "第1句問話")
                    kept = [p.read_bytes() for p in path.parent.glob("*.bad-*")]
                    saved = history_store.load(10)
                self.assertIn("對話存檔損壞", out)
                self.assertEqual(kept, [content])
                self.assertEqual(sent_history(http_.replies()[0]), [])
                self.assertEqual(saved, expected(1, 1))

    def test_unreadable_file_is_never_overwritten(self) -> None:
        http_ = FakeHttp(reply=numbered_replies)
        with isolated(http_):
            chat("選單 3", *turns(2))
            before = history_store.HISTORY_PATH.read_bytes()
            with patch.object(history_store, "load", side_effect=PermissionError("denied")):
                out = chat("選單 3", "讀不到時的問話")
            self.assertEqual(history_store.HISTORY_PATH.read_bytes(), before)
        self.assertIn("這次的對話不會存檔", out)

    def test_failed_save_keeps_the_old_file_and_the_chat(self) -> None:
        http_ = FakeHttp(reply=numbered_replies)
        with isolated(http_):
            chat("選單 3", *turns(1))
            before = history_store.HISTORY_PATH.read_bytes()
            with patch("agent.history_store.os.replace", side_effect=PermissionError("denied")):
                out = chat("選單 3", "第2句問話", "第3句問話")
            self.assertEqual(history_store.HISTORY_PATH.read_bytes(), before)
        self.assertIn("對話存檔失敗", out)
        self.assertEqual(sent_history(http_.replies()[-1]), expected(1, 2))


class FakeGenai:
    """取代 genai.Client：串流逐段回傳，非串流回傳 whole；記下每次請求的歷史與溫度。"""

    def __init__(self, parts, whole=REPLY) -> None:
        self.parts, self.whole, self.streams, self.wholes = parts, whole, [], []
        self.models = SimpleNamespace(generate_content=self.generate, generate_content_stream=self.stream)

    def generate(self, *, model, contents, config):
        if config.response_mime_type:
            return SimpleNamespace(text=JUDGE_JSON, candidates=None)
        self.wholes.append(config)
        if isinstance(self.whole, Exception):
            raise self.whole
        return SimpleNamespace(text=self.whole, candidates=None)

    def stream(self, *, model, contents, config):
        self.streams.append((contents, config))
        for part in self.parts:
            if isinstance(part, Exception):
                raise part
            yield SimpleNamespace(text=part)


def google_chat(client: FakeGenai, mode: str, *inputs: str) -> tuple[str, str]:
    """回傳 (終端機輸出, 使用者看到的台詞)。"""
    with patch("agent.llm.providers.genai.Client", return_value=client):
        out = chat(mode, *inputs)
    shown = re.findall(r"🤖 AI: (.*?)(?=\n)", out, flags=re.DOTALL)
    return out, "".join(shown)


def last_sent(client: FakeGenai) -> list[tuple[str, str]]:
    contents = client.streams[-1][0]
    return [(c.role, c.parts[0].text) for c in contents][:-1] if isinstance(contents, list) else []


class StreamedReplyTests(unittest.TestCase):
    def check(self, parts, visible: str, whole=REPLY, notice: str = "") -> str:
        """第一輪送出 parts，第二輪檢查帶入的歷史＝第一輪實際看到的字。"""
        client = FakeGenai(parts, whole)
        with isolated(env=GOOGLE_ENV):
            out, shown = google_chat(client, "選單 3", "第一句")
            self.assertEqual(shown, visible)
            if notice:
                self.assertIn(notice, out)
            google_chat(client, "選單 3", "第二句")
        self.assertEqual(last_sent(client), [("user", "第一句"), ("model", visible)] if visible else [])
        return out

    def test_shown_text_equals_history(self) -> None:
        text = "哼，我才沒有在等你，只是剛好醒著而已，你想太多了啦。"
        long = "這句話很長，" * 60 + "結束。"
        self.check([text[:3], text[3:15], text[15:], "\n"], text)
        self.check([long[:30], long[30:]], long)
        self.check(["<think>先想", "一下</think>\n", text], text)
        self.check([f'{{"response": "{text}"}}'], text)

    def test_any_chunking_only_appends(self) -> None:
        raw = "<think>先想</think>\n哼，3<5 你都不會？\n\n<think>再想</think>真是的，<th 我教你啦。 \n"
        final = "哼，3<5 你都不會？\n\n真是的，<th 我教你啦。"
        shown = ""
        for end in range(1, len(raw) + 1):
            text = streamable_text(raw[:end])
            self.assertTrue(text.startswith(shown), (shown, text))
            shown = text
        self.assertEqual(streamable_text(raw, finished=True), final)
        self.check(list("哼，我才沒有在等你，只是剛好醒著而已啦，3<5 你都不會？你想太多了<"),
                   "哼，我才沒有在等你，只是剛好醒著而已啦，3<5 你都不會？你想太多了<")

    def test_too_short_stream_is_retried_before_it_is_shown(self) -> None:
        self.check(["嗯"], REPLY)

    def test_break_after_partial_output_keeps_exactly_what_was_shown(self) -> None:
        part = "哼，我才沒有在等你，只是剛好醒著而已，你想太"
        self.check([part, ConnectionError("network down")], part, notice="回覆中斷")

    def test_failure_before_anything_is_shown(self) -> None:
        self.check([ConnectionError("network down")], REPLY)
        out = self.check([ConnectionError("network down")], "", whole=ConnectionError("network down"), notice="沒有取得回覆")
        self.assertNotIn("串流失敗", out)

    def test_false_artifact_claim_is_checked_before_it_is_shown(self) -> None:
        client = FakeGenai(["那當然，我剛寫的詩怎麼可能不好，你要好好珍惜喔。"], "你記錯了吧，我剛才根本沒有寫詩，別亂說啦，真是的。")
        with isolated(env=GOOGLE_ENV), patch("agent.nodes.judge._check_fake_praise", return_value=True):
            _, shown = google_chat(client, "選單 2", "你剛寫的詩很好")
        self.assertEqual(shown, client.whole)
        self.assertEqual(client.streams, [])


class TelemetryTests(unittest.TestCase):
    def test_logged_parameters_are_the_ones_sent(self) -> None:
        for mode in MODES:
            for length, temperature, tokens in (("short", 0.75, 50), ("medium", 0.85, 90), ("long", 0.92, 150)):
                with self.subTest(mode=mode, length=length), \
                        patch("agent.nodes.tone._decide_response_length", return_value=length):
                    http_ = FakeHttp()
                    with isolated(http_) as folder:
                        out = chat(mode, "你好")
                        log = (folder / "prompts.md").read_text(encoding="utf-8")
                    payload = http_.replies()[-1]
                    self.assertEqual((payload["temperature"], payload["max_tokens"]), (temperature, tokens))
                    self.assertIn(f"| 🌡️ 溫度 | {temperature} |", log)
                    self.assertIn("| 🤖 模型 | `fake-model` |", log)
                    self.assertIn("| 🔌 後端 | VllmProvider（非串流） |", log)
                    self.assertIn("串流: 未使用", out)
                    client = FakeGenai([REPLY])
                    with isolated(env=GOOGLE_ENV) as folder:
                        out, _ = google_chat(client, mode, "你好")
                        log = (folder / "prompts.md").read_text(encoding="utf-8")
                    self.assertEqual(client.streams[-1][1].temperature, temperature)
                    self.assertIn(f"| 🌡️ 溫度 | {temperature} |", log)
                    self.assertIn("| 🤖 模型 | `fake-gemini` |", log)
                    self.assertIn("| 🔌 後端 | GoogleAIStudioProvider（串流） |", log)
                    self.assertIn("串流: 使用中", out)

    def test_first_text_time_counts_from_sending_and_failures_have_none(self) -> None:
        clock = FakeClock()

        def after(seconds, result):
            def answer(payload, timeout):
                clock.now += seconds
                return result
            return answer

        http_ = FakeHttp(judge=after(2, JUDGE_JSON), reply=after(3, REPLY))
        with isolated(http_, clock=clock) as folder:
            chat("選單 3", "你好")
            http_.reply = after(1, "")
            chat("選單 3", "你好")
            log = (folder / "prompts.md").read_text(encoding="utf-8")
        ok, failed = log.split("## 📌 場景")[1:]
        self.assertIn("| ⏱️ 首字延遲 | 5000ms |", ok)
        self.assertIn("| 📨 結果 | ok |", ok)
        self.assertIn("| 📞 LLM 呼叫 | judge 1 次（請求 1）、response 1 次（請求 1） |", ok)
        self.assertIn("| ⏱️ 首字延遲 | 無（沒有送出文字） |", failed)
        self.assertIn("| 📨 結果 | failed：模型回傳空內容 |", failed)
        self.assertIn("response 1 次（請求 3）", failed)


class ScriptedValidationTests(unittest.TestCase):
    def test_scripted_run_does_not_touch_saved_chat(self) -> None:
        http_ = FakeHttp(reply=numbered_replies)
        with isolated(http_) as folder:
            chat("選單 3", *turns(2))
            before = (folder / "data" / "chat_history.json").read_bytes()
            http_.reply = ""
            out = io.StringIO()
            with redirect_stdout(out):
                main.continuous_validation()
            self.assertEqual((folder / "data" / "chat_history.json").read_bytes(), before)
        self.assertNotIn("暫時故障中", out.getvalue())
        self.assertIn("沒有取得回覆", out.getvalue())


if __name__ == "__main__":
    unittest.main()
