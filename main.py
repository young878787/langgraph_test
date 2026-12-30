from __future__ import annotations
import asyncio
import logging
import sys
import io
import time
from pathlib import Path

if sys.stdout and sys.stdout.encoding != 'utf-8':
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8')

project_root = Path(__file__).parent
src_path = project_root / "src"
if str(src_path) not in sys.path:
    sys.path.insert(0, str(src_path))

from agent import affect_store, history_store, logger
from agent.affect.expression import describe
from agent.config import AgentConfig
from agent.graph import build_graph, new_state
from agent.llm.providers import validate_backend
from agent.logger import init_logs, log_error, log_prompt
from agent.perception import rushia_appraisal
from agent.scenarios import CASES
from agent.runtime.replay import replay
from agent.runtime.loop import Loop, Session


class _ReplyView:
    """把實際送出的文字印到終端機，並量從使用者送出到第一段文字出現的時間。"""

    def start(self) -> None:
        self._started = time.perf_counter()
        self._first_text_ms: float | None = None
        print("\n⏳ 思考中...  ", end="", flush=True)

    def _elapsed_ms(self) -> float:
        return (time.perf_counter() - self._started) * 1000

    def emit(self, text: str) -> None:
        if self._first_text_ms is None:
            self._first_text_ms = self._elapsed_ms()
            print(f"\r{' ' * 20}\r💬 露西亞: ", end="")
        print(text, end="", flush=True)

    def finish(self, state: dict) -> None:
        state["ttfb_ms"] = self._first_text_ms
        state["total_ms"] = self._elapsed_ms()
        print()


def _turn_notice(state: dict) -> str:
    """這一輪不正常時的系統提示；正常時為空字串。提示不是台詞，不進歷史。"""
    reason = " ".join(state["response_error"].split())[:120]
    if state["response_outcome"] == "failed":
        return f"⚠️  沒有取得回覆，這一輪不記入歷史（{reason}）"
    if state["response_outcome"] == "partial":
        return f"⚠️  回覆中斷，歷史只保留已顯示的部分（{reason}）"
    return ""


def _settings_line(config: AgentConfig) -> str:
    memory = f"最近 {config.max_history_turns} 輪" if config.memory_enabled else "無"
    return f"🔧 後端: {config.backend.strip() or 'mock'} | 記憶: {memory}"


def _remembered_turns(state: dict) -> int:
    return sum(m["role"] == "user" for m in state["conversation_history"])


def _log_turn(state: dict, turn: int) -> None:
    try:
        log_prompt(turn, state)
    except Exception as e:
        log_error(module="main", function="_log_turn", error=e, context={"turn": turn, "reason": "log_prompt_failed"})


def _warm_up() -> None:
    """先載入六欄模型，否則第一句會逾時。載入失敗仍可聊天，只是她的情緒不會因對方的話而變。"""
    error = rushia_appraisal.shared_appraiser().warm_up()
    if error:
        log_error(module="main", function="_warm_up", error=RuntimeError(error))
        print(f"⚠️  六欄情緒模型無法使用，情緒只會隨時間消退（{error}）")


def _run_turn(graph, view: _ReplyView, state: dict, user_input: str, turn: int) -> dict:
    """跑一輪並顯示、記錄。圖本身出錯時狀態不變，往上拋。"""
    view.start()
    state = graph.invoke({**state, "user_input": user_input})
    view.finish(state)
    _log_turn(state, turn)
    print(f"  🎭 {describe(state['expression'])}｜📝 記憶 {_remembered_turns(state)} 輪")
    if state["appraisal_error"]:
        print(f"  ⚠️  這一句沒有算到感受（{state['appraisal_error']}）")
    if _turn_notice(state):
        print(f"  {_turn_notice(state)}")
    return state


def scripted_validation():
    """逐題模擬時間，不讀寫正式存檔。"""
    _warm_up()
    if not replay(CASES,real=True):
        print("部分情境未通過，請檢查上方 FAIL。")


def _load_saved(config: AgentConfig) -> tuple[dict, dict]:
    """回傳 (接回上次的狀態, 兩份存檔各自能不能寫)。讀不到既有存檔時不寫，避免蓋掉它。"""
    state, writable = new_state(config), {"對話": True, "情緒": True}

    def read(name: str, load):
        try:
            return load()
        except ValueError as e:
            log_error(module="main", function="_load_saved", error=e)
            print(f"⚠️  {e}；這次的{name}從頭開始。")
        except OSError as e:
            log_error(module="main", function="_load_saved", error=e)
            print(f"⚠️  讀不到{name}存檔（{e}）；這次的{name}不會存檔。")
            writable[name] = False
        return None

    messages = read("對話", lambda: history_store.load(config.max_history_turns, include_pending=True))
    affect = read("情緒", affect_store.load)
    if messages:
        state["conversation_history"] = messages
        print(f"📝 已接回上次的對話（{_remembered_turns(state)} 輪），輸入 'reset' 可清除。")
    if affect:
        state["affect"], state["affect_levels"] = affect
    return state, writable


def _save(state: dict, writable: dict) -> None:
    def write(name: str, save) -> None:
        try:
            save()
        except OSError as e:
            log_error(module="main", function="_save", error=e)
            print(f"  ⚠️  {name}存檔失敗（{e}），重新啟動後可能接不上這一輪。")

    if writable["對話"] and state["response"]:
        write("對話", lambda: history_store.save(state["conversation_history"]))
    if writable["情緒"]:
        # 沒有取得回覆的那一輪，她還是聽到了，所以情緒照存。
        write("情緒", lambda: affect_store.save(state["affect"], state["affect_levels"]))


def _print_history(state: dict) -> None:
    print(f"📝 對話歷史（共 {_remembered_turns(state)} 輪）：")
    for i, entry in enumerate(state["conversation_history"], 1):
        role = "🧑 你" if entry["role"] == "user" else "💬 露西亞"
        content = entry["content"].replace("\n", " ")
        print(f"  {i:>2}. {role}: {content[:70]}{'...' if len(content) > 70 else ''}")


async def _console(session):
    loop = Loop(session)

    async def read():
        while True:
            try:
                text = (await asyncio.to_thread(input, "\n🧑 你: ")).strip()
            except (EOFError, KeyboardInterrupt):
                text = "quit"
            if text:
                await loop.submit(text)
                if text.lower() in ("quit", "exit"):
                    return

    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(read())
        await loop.run()


def chat(memory: bool):
    """memory：記得最近的對話，並在重新啟動後接回對話與情緒；否則每句獨立，不讀寫存檔。"""
    config = AgentConfig()
    config.memory_enabled = memory
    print("\n" + "=" * 70)
    if memory:
        print("💬 連續對話模式：記得最近的對話，重新啟動後接著聊；存檔在 data/")
        print("提示：'quit' 或 'exit' 離開 | 'reset' 全部清除 | 'tracks' 列出追蹤 | 'forget <編號>' 刪除 | 'hist' 顯示歷史")
    else:
        print("💬 互動式聊天模式（每句獨立，不記得前面的對話）")
        print("提示：'quit' 或 'exit' 離開")
    print("=" * 70)
    print(_settings_line(config))
    _warm_up()

    state, writable = _load_saved(config) if memory else (new_state(config), {})
    view = _ReplyView()
    graph = build_graph(config, view.emit)
    if memory:
        session = Session(
            config, state, lambda current, text, index: _run_turn(graph, view, current, text, index),
            lambda current: _save(current, writable), _print_history,
        )
        try:
            asyncio.run(_console(session))
        except KeyboardInterrupt:
            pass
        print(f"\n📊 對話結束，共 {session.turn} 輪。")
        return
    turn = 0
    while True:
        try:
            user_input = input("\n🧑 你: ").strip()
            command = user_input.lower()
            if not user_input:
                continue
            if command in ("quit", "exit"):
                break
            turn += 1
            state = _run_turn(graph, view, state, user_input, turn)
        except KeyboardInterrupt:
            break
        except Exception as e:
            log_error(module="main", function="chat", error=e, context={"turn": turn})
            print(f"\n❌ 錯誤: {e}")
    print(f"\n📊 對話結束，共 {turn} 輪。")


def main():
    if "--discord" in sys.argv:
        if sys.argv[1:] != ["--discord"]:
            raise SystemExit("--discord 必須單獨使用")
        from agent.discord_bot.gateway import run
        return run()
    init_logs()
    runtime_log = logging.getLogger("agent.runtime")
    handler = None
    previous_level = runtime_log.level
    if not runtime_log.handlers:
        try:
            handler = logging.FileHandler(logger.LOG_DIR / "life.log", mode="w", encoding="utf8")
            runtime_log.addHandler(handler)
            runtime_log.setLevel(logging.INFO)
        except OSError:
            print("生命事件紀錄無法寫入。")
    try:
        _run_cli()
    finally:
        if handler is not None:
            runtime_log.removeHandler(handler)
            handler.close()
            runtime_log.setLevel(previous_level)


def _run_cli():
    print("📝 日誌系統已初始化 (logs/runtime/)")

    try:
        validate_backend(AgentConfig())
    except RuntimeError as e:
        print(f"\n❌ {e}\n請在 .env 檔案中修正後再啟動。")
        return

    if "--continuous" in sys.argv:
        scripted_validation()
        return

    print("\n" + "=" * 70)
    print("🎭 露西亞")
    print("=" * 70)
    print("1. 連續場景驗證 (自動跑設計好的連續對話)")
    print("2. 互動式聊天 (每句獨立，無記憶)")
    print("3. 連續對話模式 (自由聊天，重新啟動後接著聊)")
    print("4. 離開")
    print("=" * 70)

    choice = input("\n請選擇 (1-4, 預設 1): ").strip() or "1"

    if choice == "1":
        scripted_validation()
    elif choice in ("2", "3"):
        chat(memory=choice == "3")
    elif choice == "4":
        print("\n👋 掰掰！")
    else:
        print("\n❌ 無效選擇")


if __name__ == "__main__":
    main()
