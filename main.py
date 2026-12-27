from __future__ import annotations
import sys
import io
import os
import random
import time
from pathlib import Path

if sys.stdout.encoding != 'utf-8':
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8')

project_root = Path(__file__).parent
src_path = project_root / "src"
if str(src_path) not in sys.path:
    sys.path.insert(0, str(src_path))

from dotenv import load_dotenv
load_dotenv()

_seed = os.getenv("RANDOM_SEED", "")
if _seed:
    random.seed(int(_seed))
    import numpy as np
    try:
        np.random.seed(int(_seed))
    except Exception:
        pass

from agent import history_store
from agent.config import AgentConfig
from agent.graph import build_graph, new_state
from agent.llm.providers import get_provider, validate_backend
from agent.nodes.response import generation_params
from agent.scenario_runner import CONTINUOUS_SCENARIO
from agent.logger import init_logs, log_error, log_prompt


class _ReplyView:
    """把實際送出的文字印到終端機，並量從使用者送出到第一段文字出現的時間。"""

    def start(self) -> None:
        self._started = time.perf_counter()
        self._first_text_ms: float | None = None
        print("\n⏳ AI 思考中...  ", end="", flush=True)

    def _elapsed_ms(self) -> float:
        return (time.perf_counter() - self._started) * 1000

    def emit(self, text: str) -> None:
        if self._first_text_ms is None:
            self._first_text_ms = self._elapsed_ms()
            print(f"\r{' ' * 20}\r🤖 AI: ", end="")
        print(text, end="", flush=True)

    def finish(self, state: dict) -> None:
        state["ttfb_ms"] = self._first_text_ms
        state["total_ms"] = self._elapsed_ms()
        print()


def _turn_notice(state: dict) -> str:
    """這一輪不正常時的系統提示；正常時為空字串。提示不是台詞，不進歷史。"""
    reason = " ".join(str(state.get("response_error", "")).split())[:120]
    if state.get("response_outcome") == "failed":
        return f"⚠️  沒有取得回覆，這一輪不記入歷史（{reason}）"
    if state.get("response_outcome") == "partial":
        return f"⚠️  回覆中斷，歷史只保留已顯示的部分（{reason}）"
    if state.get("fallback_used"):
        return "⚠️  [後備模式] 模型回覆兩次未通過檢查，使用固定台詞"
    return ""


def _settings_line(config: AgentConfig, can_stream: bool) -> str:
    short, medium, long = (
        generation_params({"response_length": length}, config)[0] for length in ("short", "medium", "long")
    )
    streaming = "使用中" if can_stream and config.streaming_enabled else "未使用"
    memory = f"最近 {config.max_history_turns} 輪" if config.memory_enabled else "無"
    return (
        f"🔧 後端: {config.backend.strip() or 'mock'} | 溫度: 短 {short}／中 {medium}／長 {long} | "
        f"串流: {streaming} | 記憶: {memory}"
    )


def _remembered_turns(state: dict) -> int:
    return sum(entry["role"] == "user" for entry in state.get("conversation_history", []))


def _log_turn(state: dict, turn: int, user_input: str, function: str) -> None:
    stance = state.get("action_stance", "unknown")
    try:
        log_prompt(
            scenario_id=turn,
            user_input=user_input,
            system_prompt=str(state.get("system_prompt", "")),
            response=state.get("response", ""),
            action_stance=stance,
            tone=state.get("tone_hints", ""),
            defect_mode=stance,
            emotion=state.get("emotion", 0.0),
            model=state.get("llm_model"),
            temperature=state.get("temperature"),
            ttfb_ms=state.get("ttfb_ms"),
            total_ms=state.get("total_ms"),
            max_tokens=state.get("max_tokens"),
            trigger=state.get("trigger", ""),
            judge_source=state.get("judge_source", ""),
            judge_raw_response=state.get("judge_raw_response", ""),
            classifier_category=state.get("classifier_category", ""),
            judge_error=state.get("judge_error", ""),
            provider_history_count=state.get("provider_history_count"),
            provider_history_preview=state.get("provider_history_preview", ""),
            response_flow=state.get("response_flow", ""),
            response_goal=state.get("response_goal", ""),
            flow_reason=state.get("flow_reason", ""),
            raw_llm_response=state.get("raw_llm_response", ""),
            va_valence=state.get("va_valence"),
            va_arousal=state.get("va_arousal"),
            backend=state.get("llm_backend", ""),
            streamed=state.get("streamed", False),
            outcome=state.get("response_outcome", ""),
            error=state.get("response_error", ""),
            llm_calls=state.get("llm_calls"),
        )
    except Exception as e:
        log_error(module="main", function=function, error=e, context={"turn": turn, "reason": "log_prompt_failed"})


def _fmt_emotion_bar(value: float) -> str:
    num_fill = max(0, min(10, int((value + 1.0) / 2.0 * 10)))
    bar = "█" * num_fill + "░" * (10 - num_fill)
    label = "🔥 激動" if value > 0.3 else ("😊 溫和" if value > -0.3 else "😌 冷靜")
    return f"[{bar}] {label} {value:+.3f}"


def _fmt_emotion_trend(history: list[float]) -> str:
    if len(history) < 2:
        return ""
    width = 30
    mn, mx = min(history), max(history)
    rng = max(mx - mn, 0.2)
    lines = [""]
    for val in history:
        pos = int((val - mn) / rng * (width - 1))
        line = [" "] * width
        line[pos] = "●"
        lines.append("".join(line))
    return "\n".join(lines)


def _fmt_defect_emoji(defect_mode: str) -> str:
    from agent.state import STANCE_EMOJI
    return STANCE_EMOJI.get(defect_mode, f"❓ {defect_mode}")


def continuous_validation():
    config = AgentConfig()
    config.memory_enabled = True
    backend = config.backend.lower()

    print("\n" + "=" * 80)
    print("🎬 連續場景驗證 — 記憶加持 + 人格追蹤")
    print("=" * 80)
    print(_settings_line(config, can_stream=False))
    print("📋 場景設計: 一段自然對話，涵蓋寒暄→請求→質疑→和解→試探→信任")
    print("=" * 80)

    graph = build_graph(config)
    state = new_state(config)
    state["memory_enabled"] = True
    state["mode"] = "continuous"

    scenarios = list(CONTINUOUS_SCENARIO)
    total = len(scenarios)
    prev_emotion = 0.0
    emotion_history: list[float] = []
    stance_history: list[str] = []

    if backend in ("google", "google_ai_studio", "gemini"):
        print("\n⏳ 使用 Google API，每輪約 2-5 秒...\n")
    else:
        print()

    for idx, prompt in enumerate(scenarios, 1):
        state["user_input"] = prompt
        state["turn_count"] = idx

        print(f"┌{'─' * 70}┐")
        print(f"│ 第 {idx}/{total} 輪", end="")

        started = time.perf_counter()
        try:
            state = graph.invoke(state)
        except Exception as e:
            log_error(
                module="main",
                function="continuous_validation",
                error=e,
                context={"turn": idx, "prompt": prompt},
            )
            state.update(response="", response_outcome="failed", response_error=f"{type(e).__name__}: {e}")
        # 這個模式整輪完成才顯示，第一段文字出現的時間就是整輪時間。
        state["total_ms"] = (time.perf_counter() - started) * 1000
        state["ttfb_ms"] = state["total_ms"] if state.get("response") else None

        curr_emotion = state.get("emotion", prev_emotion)
        emotion_delta = curr_emotion - prev_emotion
        stance = state.get("action_stance", "deadpan")
        response = state.get("response", "")
        trigger = state.get("trigger", "")
        ch = state.get("conversation_history", [])
        memory_turns = _remembered_turns(state)

        if emotion_delta > 0.05:
            indicator = "📈"
        elif emotion_delta < -0.05:
            indicator = "📉"
        else:
            indicator = "➡️"

        print(f"  📝 記憶: {memory_turns} 輪")

        recent = ch[-6:-2] if len(ch) >= 6 else []
        if recent:
            ctx_strs = []
            for entry in recent:
                r = "U" if entry["role"] == "user" else "A"
                ctx_strs.append(f"{r}:{entry['content'][:25]}")
            print(f"│ ↳ 上下文: {' → '.join(ctx_strs)}")

        print("│")
        print(f"│ 🧑 你: {prompt}")
        print("│")
        print("│ 🤖 AI: ", end="" if response else "\n")
        for i in range(0, len(response), 66):
            if i == 0:
                print(f"{response[i:i+66]}")
            else:
                print(f"│     {response[i:i+66]}")
        print("│")
        print(f"│ 🎭 {_fmt_emotion_bar(curr_emotion)} {indicator} "
              f"│ {_fmt_defect_emoji(stance)} "
              f"│ 姿態:{stance} │")
        if trigger:
            print(f"│ ⚡ 觸發詞: {trigger}")
        if _turn_notice(state):
            print(f"│ {_turn_notice(state)}")
        print(f"└{'─' * 70}┘")
        print()

        _log_turn(state, idx, prompt, "continuous_validation")

        emotion_history.append(curr_emotion)
        stance_history.append(stance)
        prev_emotion = curr_emotion

    print(f"{'=' * 80}")
    print(f"📊 連續場景完成: {total} 輪")
    print(f"{'=' * 80}")

    print("\n🎭 情緒軌跡:")
    print(_fmt_emotion_trend(emotion_history))
    bar_end = max(0, min(20, int((prev_emotion + 1.0) / 2.0 * 20)))
    bar = "▓" * bar_end + "░" * (20 - bar_end)
    print(f"  起點: {emotion_history[0]:+.3f} → 終點: {prev_emotion:+.3f}  [{bar}]")

    print("\n🧠 策略分佈:")
    from collections import Counter
    strat_counts = Counter(stance_history)
    for s, c in strat_counts.most_common():
        bar_w = max(1, int(c / total * 20))
        print(f"  {_fmt_defect_emoji(s):<12} {'█' * bar_w} {c}次")

    print(f"\n📝 最終記憶: {_remembered_turns(state)} 輪對話")

    print(f"{'='*80}")


def interactive_chat():
    print("\n" + "=" * 70)
    print("💬 互動式聊天模式（每句獨立，不記得前面的對話）")
    print("=" * 70)
    print("提示：輸入 'quit' 或 'exit' 離開")
    print("=" * 70 + "\n")

    config = AgentConfig()
    config.memory_enabled = False
    print(_settings_line(config, get_provider(config).supports_streaming))

    view = _ReplyView()
    graph = build_graph(config, view.emit)
    state = new_state(config)
    chat_counter = 0

    while True:
        try:
            user_input = input("\n🧑 你: ").strip()
            if not user_input:
                continue
            if user_input.lower() in ['quit', 'exit']:
                break

            chat_counter += 1
            state["user_input"] = user_input
            view.start()
            state = graph.invoke(state)
            view.finish(state)
            _log_turn(state, chat_counter, user_input, "interactive_chat")

            print(
                f"  🎭 {_fmt_emotion_bar(state.get('emotion', 0.0))} | "
                f"🧭 {state.get('response_flow', '未設定')}"
            )
            if _turn_notice(state):
                print(f"  {_turn_notice(state)}")

        except KeyboardInterrupt:
            break
        except Exception as e:
            log_error(module="main", function="interactive_chat", error=e, context={"turn": chat_counter})
            print(f"\n❌ 錯誤: {str(e)}")


def _load_history(config: AgentConfig) -> tuple[list[dict[str, str]], bool]:
    """回傳 (上次的對話, 本次能不能存檔)。讀不到既有存檔時不存，避免蓋掉它。"""
    try:
        messages = history_store.load(config.max_history_turns)
    except ValueError as e:
        print(f"⚠️  {e}；這次從空白對話開始。")
        return [], True
    except OSError as e:
        log_error(module="main", function="_load_history", error=e)
        print(f"⚠️  讀不到對話存檔（{e}）；這次的對話不會存檔。")
        return [], False
    if messages:
        print(f"📝 已接回上次的對話（{len(messages) // 2} 輪），輸入 'reset' 可清除。")
    return messages, True


def _save_history(state: dict) -> None:
    try:
        history_store.save(state.get("conversation_history", []))
    except OSError as e:
        log_error(module="main", function="_save_history", error=e)
        print(f"  ⚠️  對話存檔失敗（{e}），重新啟動後可能接不上這一輪。")


def continuous_chat_mode():
    print("\n" + "=" * 70)
    print("💬 連續對話模式（記憶追蹤 + 情緒連續）")
    print("=" * 70)
    print("說明：AI 記得最近的對話原文，重新啟動後會接著聊；存檔在 data/chat_history.json")
    print("提示：輸入 'quit' / 'exit' 離開 | 'reset' 重置記憶 | 'hist' 顯示歷史")
    print("=" * 70 + "\n")

    config = AgentConfig()
    config.memory_enabled = True
    print(_settings_line(config, get_provider(config).supports_streaming))

    def _fresh_state(messages: list[dict[str, str]]):
        fresh = new_state(config)
        fresh["mode"] = "continuous"
        fresh["conversation_history"] = messages
        return fresh

    messages, can_save = _load_history(config)
    view = _ReplyView()
    graph = build_graph(config, view.emit)
    state = _fresh_state(messages)
    turn_number = 0

    while True:
        try:
            user_input = input("\n🧑 你: ").strip()
            if not user_input:
                continue

            if user_input.lower() == 'quit' or user_input.lower() == 'exit':
                break

            if user_input.lower() == 'reset':
                state = _fresh_state([])
                turn_number = 0
                history_store.clear()
                can_save = True
                print("🔄 記憶已重置！人格回到初始狀態。")
                continue

            if user_input.lower() == 'hist':
                ch = state.get("conversation_history", [])
                if not ch:
                    print("📝 尚無對話歷史。")
                else:
                    print(f"📝 對話歷史（共 {_remembered_turns(state)} 輪）：")
                    for i, entry in enumerate(ch):
                        role = "🧑 你" if entry["role"] == "user" else "🤖 AI"
                        content = entry["content"][:70].replace("\n", " ")
                        print(f"  {i+1:>2}. {role}: {content}{'...' if len(entry['content'])>70 else ''}")
                continue

            turn_number += 1
            state["user_input"] = user_input
            state["turn_count"] = turn_number
            view.start()
            state = graph.invoke(state)
            view.finish(state)
            if can_save and state.get("response"):
                _save_history(state)
            _log_turn(state, turn_number, user_input, "continuous_chat_mode")

            trigger = state.get("trigger", "")
            print(f"  🎭 {_fmt_emotion_bar(state.get('emotion', 0.0))} | "
                  f"{_fmt_defect_emoji(state.get('action_stance', 'unknown'))} | "
                  f"🧭 {state.get('response_flow', '未設定')} | "
                  f"📝 記憶: {_remembered_turns(state)} 輪 | "
                  f"{'⚡' + trigger if trigger else ''}")
            if _turn_notice(state):
                print(f"  {_turn_notice(state)}")

        except KeyboardInterrupt:
            break
        except Exception as e:
            log_error(module="main", function="continuous_chat_mode", error=e, context={"turn": turn_number})
            print(f"\n❌ 錯誤: {str(e)}")

    print(f"\n📊 對話結束。共 {turn_number} 輪。")
    print(f"🎭 最終人格狀態: {_fmt_emotion_bar(state.get('emotion', 0.0))}")
    print(f"📝 目前記得最近 {_remembered_turns(state)} 輪")


def main():
    init_logs()
    print("📝 日誌系統已初始化 (logs/error.log, logs/prompts.md)")

    try:
        validate_backend(AgentConfig())
    except RuntimeError as e:
        print(f"\n❌ {e}\n請在 .env 檔案中修正後再啟動。")
        return

    if "--continuous" in sys.argv:
        continuous_validation()
        return

    print("\n" + "=" * 70)
    print("🎭 缺陷人格 AI v3 — 連續對話 + 記憶追蹤")
    print("=" * 70)
    print("1. 連續場景驗證 (設計好的連續對話，測試記憶+情緒弧線) ← 推薦")
    print("2. 互動式聊天 (單輪對話，無記憶)")
    print("3. 連續對話模式 (自由聊天 + 記憶追蹤，重啟後續接)")
    print("4. 離開")
    print("=" * 70)

    choice = input("\n請選擇 (1-4, 預設 1): ").strip() or "1"

    if choice == "1":
        continuous_validation()
    elif choice == "2":
        interactive_chat()
    elif choice == "3":
        continuous_chat_mode()
    elif choice == "4":
        print("\n👋 掰掰！")
    else:
        print("\n❌ 無效選擇")


if __name__ == "__main__":
    main()
