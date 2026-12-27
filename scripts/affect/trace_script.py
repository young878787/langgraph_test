"""長劇本觸發總表：逐句列出變化量、六欄狀態、觸發的情緒卡、temperature、句數與完整念頭。不呼叫 LLM。

在 repo 根目錄執行：
  .venv/Scripts/python.exe scripts/affect/trace_script.py            用本機六欄模型（H1）
  .venv/Scripts/python.exe scripts/affect/trace_script.py --given    用計畫 A.2 指定的變化量
  加上 --unsent：每一句都沒有送出回覆，因此沒有說出口後的緩和
"""
from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Iterator

from long_script import FIELD_ORDER, LINES, deltas

from agent.affect.cards import turn_thought
from agent.affect.engine import AffectState, initial_state, merge_deltas, overflow, return_deltas, stimulate, vent
from agent.affect.expression import Expression, express
from agent.perception.rushia_appraisal import AppraisalUnavailable, score_text

SHORT = ("害羞", "開心", "生氣", "難過", "表達軸", "意願")
NAMES = dict(zip(FIELD_ORDER, SHORT, strict=True))
LEVELS = {1: "明顯", 2: "強烈"}
SIDES = {-1: "低", 0: "中", 1: "高"}


def walk(appraise: Callable[[int], dict[str, float]], delivered: float, facts: bool = True,
         ) -> Iterator[tuple[int, dict, dict, AffectState, Expression]]:
    """（句號, 模型或指定的變化, 併入可觀測事實後的變化, 回覆前的狀態, 表達）；回覆在下一句之前送出。facts=False 時不併入事實。"""
    state, levels = initial_state(0.0), None
    for index, (minute, *_) in enumerate(LINES):
        raw = appraise(index)
        merged = merge_deltas(raw, return_deltas(minute * 60 - state.at) if facts else {})
        state = stimulate(state, merged, minute * 60)
        result = express(state, levels)
        yield index + 1, raw, merged, state, result
        state, levels = vent(state, delivered), result.levels


def describe(result: Expression) -> str:
    cards = ("＋" if result.side_by_side else "、").join(f"{NAMES[name]}（{LEVELS[level]}）" for name, level in result.cards)
    return (cards or "平靜") + ("，破防" if result.breaking else "")


def numbers(values: dict[str, float]) -> str:
    return "  ".join(f"{NAMES[name]} {values[name]:+.2f}" for name in FIELD_ORDER)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--given", action="store_true", help="用計畫 A.2 指定的變化量，不讀模型")
    parser.add_argument("--unsent", action="store_true", help="每一句都沒有送出回覆")
    args = parser.parse_args()

    def appraise(index: int) -> dict[str, float]:
        return deltas(LINES[index][3]) if args.given else score_text(LINES[index][2])

    try:
        for number, raw, merged, state, result in walk(appraise, 0.0 if args.unsent else 1.0):
            minute, part, text, _ = LINES[number - 1]
            print(f"\n{number:>2}. [{minute:g} 分｜{part}] {text}")
            print(f"    變化  {numbers(raw)}")
            if merged != raw:
                print(f"    併入  {numbers(merged)}（隔很久才回來）")
            print(f"    狀態  {numbers(state.now).replace('+', ' ')}  溢出 {overflow(state):.2f}")
            print(f"    觸發  {describe(result)}｜嘴硬 {SIDES[result.masking]}｜意願 {SIDES[result.wants]}"
                  f"｜temperature {result.temperature:.2f}｜句數 {result.sentences[0]}～{result.sentences[1]}")
            print(f"    念頭  {turn_thought(result)}")
    except AppraisalUnavailable as exc:
        print(f"無法使用六欄模型：{exc}\n模型交付前可改用 --given。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
