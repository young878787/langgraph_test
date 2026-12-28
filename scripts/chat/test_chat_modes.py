"""兩個聊天模式的歷史、情緒存檔、重啟、實際送出內容與紀錄。只走 main.py 的入口，請求全部是替身。"""
from __future__ import annotations

import io
import json
import re
import time
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

from support import ATTACK, REPLY, FakeAppraiser, FakeClock, FakeHttp, isolated, sse

import main
from agent import affect_store, history_store
from agent.affect.engine import advance, initial_state, stimulate, vent
from agent.affect.expression import express
from agent.affect.params import FIELDS
from agent.llm.output_parser import streamable_text

GOOGLE_ENV = {"LLM_BACKEND": "google", "GOOGLE_API_KEY": "k", "GOOGLE_MODEL": "fake-gemini"}
MODES = {"選單 2": False, "選單 3": True}


def chat(mode: str, *inputs: str) -> str:
    out = io.StringIO()
    with patch("builtins.input", side_effect=[*inputs, "quit"]), redirect_stdout(out):
        main.chat(memory=MODES[mode])
    return out.getvalue()


def sent_history(payload: dict) -> list[dict]:
    """請求裡 system 與本句之間的歷史。"""
    return payload["messages"][1:-1]


def turns(count: int) -> list[str]:
    return [f"第{i}句問話" for i in range(1, count + 1)]


def numbered_replies(payload, timeout=None) -> str:
    return f"{payload['messages'][-1]['content'].splitlines()[0].replace('問話', '回覆')}，內容夠長可以通過各種最短長度的檢查。"


def expected(first: int, last: int) -> list[dict]:
    out = []
    for i in range(first, last + 1):
        out += [{"role": "user", "content": f"第{i}句問話"},
                {"role": "assistant", "content": f"第{i}句回覆，內容夠長可以通過各種最短長度的檢查。"}]
    return out


class HistoryWindowTests(unittest.TestCase):
    def test_memory_mode_sends_only_the_last_twenty_turns_and_never_summarises(self) -> None:
        for count in (9, 10, 11, 19, 20, 21):
            with self.subTest(turns=count):
                http_ = FakeHttp(reply=numbered_replies)
                with isolated(http_):
                    chat("選單 3", *turns(count), "最後一句問話")
                self.assertEqual(sent_history(http_.payloads[-1]), expected(max(1, count - 19), count))
                self.assertEqual(len(http_.payloads), count + 1)  # 每輪只有回覆這一次呼叫

    def test_menu_2_really_has_no_memory(self) -> None:
        http_ = FakeHttp(reply=numbered_replies)
        with isolated(http_) as folder:
            chat("選單 2", *turns(11))
            self.assertFalse((folder / "data").exists())
        self.assertEqual([sent_history(p) for p in http_.payloads], [[]] * 11)
        for payload in http_.payloads[1:]:
            self.assertNotIn("第1句", str(payload["messages"][:-1]) + payload["messages"][-1]["content"].splitlines()[0].replace("第11句", ""))


class RestartTests(unittest.TestCase):
    def test_restart_continues_and_menu_2_does_not_see_it(self) -> None:
        http_ = FakeHttp(reply=numbered_replies)
        with isolated(http_):
            chat("選單 3", *turns(21))
            chat("選單 2", "選單二的問話")
            self.assertEqual(sent_history(http_.payloads[-1]), [])
            chat("選單 3", "重啟後的問話")
        self.assertEqual(sent_history(http_.payloads[-1]), expected(2, 21))

    def test_reset_forgets_now_and_after_restart(self) -> None:
        http_ = FakeHttp(reply=numbered_replies)
        with isolated(http_):
            chat("選單 3", *turns(3), "reset", "重置後的問話")
            self.assertEqual(sent_history(http_.payloads[-1]), [])
            chat("選單 3", "reset")
            chat("選單 3", "重啟後的問話")
        self.assertEqual(sent_history(http_.payloads[-1]), [])

    def test_failed_turn_is_not_saved(self) -> None:
        http_ = FakeHttp(reply=numbered_replies)
        with isolated(http_):
            chat("選單 3", *turns(2))
            http_.reply = TimeoutError("timed out")
            out = chat("選單 3", "失敗的問話")
            http_.reply = numbered_replies
            chat("選單 3", "重啟後的問話")
        self.assertEqual(sent_history(http_.payloads[-1]), expected(1, 2))
        self.assertNotIn("💬 露西亞:", out)
        self.assertIn("沒有取得回覆", out)


class SavedFileTests(unittest.TestCase):
    def test_damaged_file_is_kept_aside_and_chat_still_works(self) -> None:
        for name, content in (("半截", b'{"version": 1, "mess'), ("不是 UTF-8", b"\xff\xfe\x00"), ("空檔", b""),
                              ("別的版本", b'{"version": 3, "messages": []}'),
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
                self.assertEqual(sent_history(http_.payloads[0]), [])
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
        self.assertEqual(sent_history(http_.payloads[-1]), expected(1, 2))


class FakeGenai:
    """取代 genai.Client：每次請求依序用 attempts 裡的一組片段，用完就一直用最後一組；記下每次請求。"""

    def __init__(self, *attempts) -> None:
        self.attempts, self.streams = attempts, []
        self.models = SimpleNamespace(generate_content_stream=self.stream)

    def stream(self, *, model, contents, config):
        self.streams.append((contents, config))
        for part in self.attempts[min(len(self.streams), len(self.attempts)) - 1]:
            if isinstance(part, Exception):
                raise part
            yield SimpleNamespace(text=part)


def google_chat(client: FakeGenai, mode: str, *inputs: str) -> tuple[str, str]:
    """回傳 (終端機輸出, 使用者看到的台詞)。"""
    with patch("agent.llm.providers.genai.Client", return_value=client):
        out = chat(mode, *inputs)
    shown = re.findall(r"💬 露西亞: (.*?)(?=\n  🎭)", out, flags=re.DOTALL)
    return out, "".join(shown)


def last_sent(client: FakeGenai) -> list[tuple[str, str]]:
    return [(c.role, c.parts[0].text) for c in client.streams[-1][0]][:-1]


class StreamedReplyTests(unittest.TestCase):
    def check(self, visible: str, *attempts, notice: str = "") -> str:
        """第一輪送出 attempts，第二輪檢查帶入的歷史＝第一輪實際看到的字。"""
        client = FakeGenai(*attempts)
        with isolated(env=GOOGLE_ENV):
            out, shown = google_chat(client, "選單 3", "第一句")
            self.assertEqual(shown.rstrip("\n"), visible)
            if notice:
                self.assertIn(notice, out)
            google_chat(client, "選單 3", "第二句")
        self.assertEqual(last_sent(client), [("user", "第一句"), ("model", visible)] if visible else [])
        return out

    def test_shown_text_equals_history(self) -> None:
        text = "哼，我才沒有在等你，只是剛好醒著而已，你想太多了啦。"
        long = "這句話很長，" * 60 + "結束。"
        self.check(text, [text[:3], text[3:15], text[15:], "\n"])
        self.check(long, [long[:30], long[30:]])
        self.check(text, ["<think>先想", "一下</think>\n", text])
        self.check(text, [f'{{"response": "{text}"}}'])
        self.check("嗯。", ["嗯", "。"])

    def test_simplified_output_is_always_converted(self) -> None:
        raw = "「喔」是什么意思，你在敷衍我吗。\n咖哩面包到底有几个？说清楚，我头发还没干"
        visible = "「喔」是什麼意思，你在敷衍我嗎。\n咖哩麵包到底有幾個？說清楚，我頭髮還沒幹"
        for size in (1, 4, len(raw)):
            with self.subTest(size=size):
                self.check(visible, [raw[i:i + size] for i in range(0, len(raw), size)])
        self.check("說清楚。", ['{"response": "说清楚。"}'])  # 整段收完才送的也要轉
        http_ = FakeHttp(reply=raw)
        with isolated(http_):
            self.assertIn(visible, chat("選單 3", "你好"))
            self.assertEqual(history_store.load(10)[-1]["content"], visible)

    def test_any_chunking_only_appends(self) -> None:
        raw = "<think>先想</think>\n哼，3<5 你都不會？\n\n<think>再想</think>真是的，<th 我教你啦。 \n"
        final = "哼，3<5 你都不會？\n\n真是的，<th 我教你啦。"
        shown = ""
        for end in range(1, len(raw) + 1):
            text = streamable_text(raw[:end])
            self.assertTrue(text.startswith(shown), (shown, text))
            shown = text
        self.assertEqual(streamable_text(raw, finished=True), final)
        tail = "哼，我才沒有在等你，只是剛好醒著而已啦，3<5 你都不會？你想太多了<"
        self.check(tail, list(tail))

    def test_break_after_partial_output_keeps_exactly_what_was_shown(self) -> None:
        part = "哼，我才沒有在等你，只是剛好醒著而已，"
        self.check(part, [part + "你想太", ConnectionError("network down")], notice="回覆中斷")

    def test_failure_before_anything_is_shown(self) -> None:
        down = [ConnectionError("network down")]
        self.check(REPLY, down, [REPLY])
        self.check("", down, notice="沒有取得回覆")


class TelemetryTests(unittest.TestCase):
    def test_logged_parameters_are_the_ones_sent(self) -> None:
        moods = FakeAppraiser({"滾": ATTACK})
        for mode in MODES:
            for text, temperature in (("你好", 0.8), ("滾", 0.65)):
                with self.subTest(mode=mode, text=text):
                    http_ = FakeHttp()
                    with isolated(http_, appraiser=moods) as folder:
                        chat(mode, text)
                        log = (folder / "prompts.md").read_text(encoding="utf-8")
                    self.assertEqual(http_.payloads[-1]["temperature"], temperature)
                    self.assertIn(f"| 🌡️ 溫度 | {temperature} |", log)
                    self.assertIn("| 🤖 模型 | `fake-model` |", log)
                    self.assertIn("| 🔌 後端 | VllmProvider（串流） |", log)
                    client = FakeGenai([REPLY])
                    with isolated(env=GOOGLE_ENV, appraiser=moods) as folder:
                        google_chat(client, mode, text)
                        log = (folder / "prompts.md").read_text(encoding="utf-8")
                    self.assertEqual(client.streams[-1][1].temperature, temperature)
                    self.assertIn(f"| 🌡️ 溫度 | {temperature} |", log)
                    self.assertIn("| 🤖 模型 | `fake-gemini` |", log)
                    self.assertIn("| 🔌 後端 | GoogleAIStudioProvider（一次送出） |", log)

    def test_first_text_time_counts_from_sending_and_failures_have_none(self) -> None:
        clock = FakeClock()

        def after(seconds, result):
            def answer(payload, timeout):
                clock.now += seconds
                return result
            return answer

        http_ = FakeHttp(reply=after(2, sse(*REPLY)))
        with isolated(http_, clock=clock) as folder:
            chat("選單 3", "你好")
            http_.reply = after(1, b"")
            chat("選單 3", "你好")
            log = (folder / "prompts.md").read_text(encoding="utf-8")
        ok, failed = log.split("## 📌 第 1 輪")[1:]
        self.assertIn("| ⏱️ 首字延遲 | 2000ms |", ok)
        self.assertIn("| 📨 結果 | ok |", ok)
        self.assertIn("| 📞 LLM 請求 | 1 次 |", ok)
        self.assertIn("| ⏱️ 首字延遲 | 無（沒有送出文字） |", failed)
        self.assertIn("| 📨 結果 | failed：連線在回覆結束前中斷 |", failed)
        self.assertIn("| 📞 LLM 請求 | 2 次 |", failed)


class SavedAffectTests(unittest.TestCase):
    """重啟後她還記得剛才的心情，時間照樣流逝。"""

    MOODS = {"滾": ATTACK}

    def thought(self, http_: FakeHttp) -> str:
        return http_.payloads[-1]["messages"][-1]["content"]

    def shift_saved_time(self, seconds: float) -> None:
        path = affect_store.AFFECT_PATH
        data = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**data, "at": data["at"] + seconds}), encoding="utf-8")

    def test_saving_and_loading_changes_nothing(self) -> None:
        for gap in (1.0, 90.0, 12 * 3600.0):
            for text_deltas in (ATTACK, {"shy": 3.0, "pleased": 3.0}):
                with self.subTest(gap=gap, deltas=text_deltas), isolated():
                    state, levels = initial_state(0.0), {}
                    for second in (0.0, 20.0):
                        state = stimulate(state, text_deltas, second)
                        levels = express(state, levels).levels
                        state = vent(state, 1.0)
                    affect_store.save(state, levels)
                    loaded, loaded_levels = affect_store.load()
                    kept, back = (advance(s, 20.0 + gap) for s in (state, loaded))
                    for f in FIELDS:
                        self.assertAlmostEqual(kept.now[f.name], back.now[f.name], delta=1e-6)
                        self.assertAlmostEqual(kept.base[f.name], back.base[f.name], delta=1e-6)
                    self.assertEqual(express(back, loaded_levels), express(kept, levels))

    def test_card_buffer_survives_restart(self) -> None:
        # 難過 0.22 在門檻 0.25 與緩衝後的 0.20 之間：剛才有難過才會繼續難過。
        level = 0.05 + 0.22 * 0.95
        now = {**initial_state(0.0).now, "sad_or_hurt": level}
        for before, expected in ((1, ("sad_or_hurt", 1)), (0, None)):
            with self.subTest(before=before), isolated():
                state = initial_state(0.0)
                affect_store.save(type(state)(now, state.base, 0.0), {"sad_or_hurt": before})
                cards = express(*affect_store.load()).cards
                self.assertEqual(cards, (expected,) if expected else ())

    def test_restart_keeps_the_mood_and_time_heals_it(self) -> None:
        for hours, still_upset in ((0, True), (12, False)):
            with self.subTest(hours=hours):
                http_ = FakeHttp()
                with isolated(http_, appraiser=FakeAppraiser(self.MOODS)):
                    chat("選單 3", "滾", "滾")
                    self.shift_saved_time(-hours * 3600)
                    chat("選單 3", "嗨")
                self.assertEqual("胸口發燙" in self.thought(http_), still_upset)
                self.assertEqual("這會兒精神很好" in self.thought(http_), not still_upset)

    def test_unanswered_turn_still_hurts(self) -> None:
        http_ = FakeHttp(reply=b"")
        with isolated(http_, appraiser=FakeAppraiser(self.MOODS)):
            chat("選單 3", "滾", "滾")
            http_.reply = REPLY
            chat("選單 3", "嗨")
        self.assertIn("胸口發燙", self.thought(http_))
        self.assertEqual(sent_history(http_.payloads[-1]), [])

    def test_reset_clears_the_mood_now_and_after_restart(self) -> None:
        http_ = FakeHttp()
        with isolated(http_, appraiser=FakeAppraiser(self.MOODS)):
            chat("選單 3", "滾", "滾", "reset", "嗨")
            self.assertIn("這會兒精神很好", self.thought(http_))
            chat("選單 3", "滾", "滾", "reset")
            self.assertFalse(affect_store.AFFECT_PATH.exists())
            chat("選單 3", "嗨")
        self.assertIn("這會兒精神很好", self.thought(http_))

    def test_menu_2_does_not_read_or_write_the_mood(self) -> None:
        http_ = FakeHttp()
        with isolated(http_, appraiser=FakeAppraiser(self.MOODS)):
            chat("選單 3", "滾", "滾")
            before = affect_store.AFFECT_PATH.read_bytes()
            chat("選單 2", "嗨")
            self.assertEqual(affect_store.AFFECT_PATH.read_bytes(), before)
        self.assertIn("這會兒精神很好", self.thought(http_))

    def test_damaged_mood_starts_over_and_keeps_the_history(self) -> None:
        good = {"version": 1, "at": 0.0, "levels": {},
                "now": {f.name: 0.9 for f in FIELDS}, "base": {f.name: f.rest for f in FIELDS}}
        broken = {
            "半截": '{"version": 1, "no',
            "別的版本": json.dumps({**good, "version": 2}),
            "少一欄": json.dumps({**good, "now": {"shy": 0.9}}),
            "超出範圍": json.dumps({**good, "now": {**good["now"], "shy": 1.5}}),
            "不是數字": json.dumps({**good, "base": {**good["base"], "shy": True}}),
            "NaN": json.dumps({**good, "at": float("nan")}),
            "級別不明": json.dumps({**good, "levels": {"shy": 9}}),
        }
        for name, content in broken.items():
            with self.subTest(content=name):
                http_ = FakeHttp()
                with isolated(http_) as folder:
                    chat("選單 3", "第一句")
                    affect_store.AFFECT_PATH.write_text(content, encoding="utf-8")
                    out = chat("選單 3", "嗨")
                    kept = [p.read_text(encoding="utf-8") for p in affect_store.AFFECT_PATH.parent.glob("affect_state.json.bad-*")]
                    self.assertIn("情緒存檔損壞", (folder / "error.log").read_text(encoding="utf-8"))
                    self.assertIsNotNone(affect_store.load())
                self.assertIn("情緒存檔損壞", out)
                self.assertEqual(kept, [content])
                self.assertIn("這會兒精神很好", self.thought(http_))
                self.assertEqual(len(sent_history(http_.payloads[-1])), 2)

    def test_clock_set_back_does_not_freeze_her(self) -> None:
        http_ = FakeHttp()
        with isolated(http_, appraiser=FakeAppraiser(self.MOODS)):
            chat("選單 3", "滾", "滾")
            self.shift_saved_time(24 * 3600)
            chat("選單 3", "嗨")
            state, _ = affect_store.load()
        self.assertLessEqual(state.at, time.time())
        self.assertIn("胸口發燙", self.thought(http_))

    def test_missing_model_is_reported_and_chat_still_works(self) -> None:
        http_ = FakeHttp()
        with isolated(http_, appraiser=FakeAppraiser(error="缺少本機六欄模型")):
            out = chat("選單 3", "滾")
        self.assertIn("六欄情緒模型無法使用", out)
        self.assertIn(REPLY, out)
        self.assertIn("這會兒精神很好", self.thought(http_))


class ScriptedValidationTests(unittest.TestCase):
    def test_scripted_run_does_not_touch_saved_chat(self) -> None:
        http_ = FakeHttp(reply=numbered_replies)
        with isolated(http_) as folder:
            chat("選單 3", *turns(2))
            before = (folder / "data" / "chat_history.json").read_bytes()
            http_.reply = ""
            out = io.StringIO()
            with redirect_stdout(out):
                main.scripted_validation()
            self.assertEqual((folder / "data" / "chat_history.json").read_bytes(), before)
        self.assertNotIn("暫時故障中", out.getvalue())
        self.assertIn("沒有取得回覆", out.getvalue())


if __name__ == "__main__":
    unittest.main()
