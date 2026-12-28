"""短期上下文（契約 C17）：只留最近的對話原文，超過就丟最舊的，不做摘要。

2026-12-27 摘要退場時由舊的七項摘要測試改寫，逐項對應（舊 → 新）：
1. clean_summary_output → 沒有摘要文字要清理；改驗原文一字不改（test_text_is_kept_verbatim）
2. validate_summary → 沒有摘要要把關；改驗 state 與提示詞都禁止摘要（test_tracking_without_summary）
3. build_structured_fallback → 「討厭青椒、拒絕懲罰」不再靠備援摘要保存；改驗原文直接送給模型（test_facts_reach_the_model_as_raw_text）
4. summarize_worker_rejects_mechanical_summary → 呼叫失敗不得改寫記憶（test_failed_call_does_not_change_memory）
5. summarize_worker_preserves_summary_without_extra_calls → 沒有額外呼叫（test_no_extra_calls_at_any_length）
6. writeback_persists_summary_and_uses_passed_config → 保留輪數依傳入設定，重啟後仍在（test_limit_follows_passed_config_and_survives_restart）
7. writeback_accumulates_long_term_memory → 逐輪累積，超過上限只丟最舊的（test_only_the_oldest_turns_are_dropped）
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "chat"))

from support import FakeHttp, history, isolated  # noqa: E402

from agent import history_store  # noqa: E402
from agent.affect.expression import express  # noqa: E402
from agent.config import AgentConfig  # noqa: E402
from agent.graph import build_graph, new_state  # noqa: E402
from agent.nodes.writeback import writeback  # noqa: E402

PEPPER = "你不是最討厭青椒嗎？等一下遊戲打輸就吃青椒。"
REFUSAL = "不要，我拒絕。打輸可以懲罰別的，但青椒不行。"


def assert_equal(actual, expected, label: str) -> None:
    if actual != expected:
        raise AssertionError(f"{label}\nexpected: {expected!r}\nactual:   {actual!r}")


def turn(user: str, reply: str, state: dict | None = None, config: AgentConfig | None = None) -> dict:
    config = config or AgentConfig()
    state = dict(state or new_state(config))
    state.update(user_input=user, response=reply)
    expression = express(state["affect"])
    state.update(response_outcome="ok", expression=expression)
    return {**state, **writeback(state, config)}


def test_text_is_kept_verbatim() -> None:
    user, reply = "摘要內容：* Input: 青椒\n\n  - Output: 好", "哼！\n第二行  有兩個空格"
    assert_equal(
        turn(user, reply)["conversation_history"],
        [{"role": "user", "content": user}, {"role": "assistant", "content": reply}],
        "history should keep both sides verbatim",
    )


def test_tracking_without_summary() -> None:
    http_ = FakeHttp()
    with isolated(http_):
        state = new_state(AgentConfig())
        state["memory"] = "<memory>明天面試</memory>"
        for i in range(12):
            state["user_input"] = f"第{i}句"
            state = build_graph(AgentConfig()).invoke(state)
    assert_equal("<memory>明天面試</memory>" in str(http_.payloads[-1]), True, "allow verified tracks")
    leftovers = {"memory_summary_buffer", "long_term_memory", "pending_summary"} & set(state)
    assert_equal(leftovers, set(), "state should not carry summary fields")
    assert_equal("長期記憶" in str(http_.payloads), False, "no request should mention long-term memory")


def test_facts_reach_the_model_as_raw_text() -> None:
    http_ = FakeHttp()
    with isolated(http_):
        state = turn(PEPPER, REFUSAL)
        state["user_input"] = "所以你要吃什麼？"
        build_graph(AgentConfig()).invoke(state)
    assert_equal(
        http_.payloads[0]["messages"][1:-1],
        [{"role": "user", "content": PEPPER}, {"role": "assistant", "content": REFUSAL}],
        "the preference and the refusal should reach the model unchanged",
    )


def test_failed_call_does_not_change_memory() -> None:
    with isolated(FakeHttp(reply="")):
        state = new_state(AgentConfig())
        state["conversation_history"] = history(9)
        state["user_input"] = "失敗的一句"
        state = build_graph(AgentConfig()).invoke(state)
    assert_equal(state["conversation_history"], history(9), "a failed call should leave history untouched")


def test_no_extra_calls_at_any_length() -> None:
    http_ = FakeHttp()
    with isolated(http_):
        state = new_state(AgentConfig())
        for i in range(21):
            state["user_input"] = f"第{i}句"
            state = build_graph(AgentConfig()).invoke(state)
    assert_equal(len(http_.payloads), 21, "every turn should make exactly one call, the reply")


def test_limit_follows_passed_config_and_survives_restart() -> None:
    config = AgentConfig()
    config.max_history_turns = 2
    with isolated():
        state = None
        for i in range(1, 4):
            state = turn(f"第{i}句問話", f"第{i}句回覆內容", state, config)
        assert_equal(state["conversation_history"], history(3)[2:], "writeback should honor the passed limit")
        history_store.save(state["conversation_history"])
        assert_equal(history_store.load(2), history(3)[2:], "saved turns should survive a restart")
        assert_equal(history_store.load(1), history(3)[4:], "a lower limit should drop the oldest turn on load")


def test_only_the_oldest_turns_are_dropped() -> None:
    state = None
    for i in range(1, 23):
        state = turn(f"第{i}句問話", f"第{i}句回覆內容", state)
        assert_equal(state["conversation_history"], history(i)[-40:], f"turn {i} should keep the last twenty turns")


def main() -> None:
    tests = [value for name, value in globals().items() if name.startswith("test_")]
    for test in tests:
        test()
        print(f"OK {test.__name__}")
    print(f"\n=== ALL {len(tests)} MEMORY TESTS PASSED ===")


if __name__ == "__main__":
    main()
