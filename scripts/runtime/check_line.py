"""情境線的真實模型驗收，單獨使用實際 vLLM。通過標準見
docs/plans/completed/2026-12-30-continuous-scene-planner.md §4.3。

.venv/Scripts/python.exe -B scripts/runtime/check_line.py promise   R1 承諾判讀三輪，約 3 分鐘
.venv/Scripts/python.exe -B scripts/runtime/check_line.py reply     R2 首字，約 4 分鐘
promise 後面可加輪數，例如 promise 1。
"""

import asyncio
import sys
from datetime import datetime

import numpy as np
from check_prepared import LINES, Live, opened, summary

from agent.config import AgentConfig
from agent.events import life, line
from agent.perception.rushia_appraisal import shared_appraiser
from agent.tracking.organize import Ask, organize, simple_plan

START = datetime(2026, 12, 30, 15, 5).timestamp()
HOURS = (23, 7)
SAMPLES = 20
STAGES = ("無背景", "取消編排", "取消生成")
# 對方的話、露西亞的話、分鐘數。後八句都不是她答應要回來的時間。
SAYINGS = (
    ("我去洗澡", "去吧。\n\n二十分鐘後我再來找你。", 20),
    ("便當來了", "你先吃，半小時後我回來看你吃完沒。", 30),
    ("好想睡", "那你睡一下，十五分鐘後我喊你起來。", 15),
    ("我去念書了", "三點半我再回來找你，別偷懶。", 25),
    ("衣服丟進洗衣機了", "好，四十分鐘後我提醒你去晾。", 40),
    ("我來寫報告", "專心寫，一個小時後我來驗收。", 60),
    ("剛下水餃", "蓋子蓋好。\n\n五分鐘後我叫你。", 5),
    ("我要先忙一陣子", "先去忙，兩小時後我再來吵你。", 120),
    ("要不要去散步", "等等再去，我先把這章看完。", None),
    ("我還在滑手機", "你十分鐘前說過要去洗澡，怎麼還在。", None),
    ("我先吃飯", "晚點再聊，你慢慢吃。", None),
    ("我再半小時就弄好了", "半小時喔，那你慢慢弄，我不急。", None),
    ("你在幹嘛", "我剛剛看了一小時的書，眼睛好痠。", None),
    ("晚上想看電影", "那部要兩小時耶，你撐得住嗎。", None),
    ("明天要早起", "你明天早上八點要起來，今天早點躺平。", None),
    ("水煮蛋要煮多久", "放八分鐘就好，別煮過頭。", None),
)


def judge(config, saying):
    """回傳採用的分鐘數；沒有承諾是空的。走正式的編排與核對。"""
    heard, said, _ = saying
    state = line.replied(line.Line(), START, said)
    ask = Ask(START + 1, [(START - 3, heard)], [], state, "看推理小說")
    try:
        plan, _ = organize(config, ask)
    except Exception as exc:
        return type(exc).__name__, []
    state, reasons = line.adopt(state, plan, START + 4, HOURS)
    return [round((p.due - p.said_at) / 60) for p in state.promises], reasons


def promise(runs=3):
    config = AgentConfig()
    caught = wrong = 0
    for saying in SAYINGS * runs:
        _, said, minutes = saying
        got, reasons = judge(config, saying)
        ok = got == ([minutes] if minutes else [])
        caught += bool(minutes) and ok
        # 呼叫失敗不算誤抓，但會列出。
        wrong += not minutes and isinstance(got, list) and not ok
        if not ok:
            print("不符", repr(said), "應為", minutes, "得到", got, reasons)
    total = runs * len(SAYINGS) // 2
    print(f"抓到 {caught}/{total}，誤抓 {wrong}/{total}")
    return caught >= total - 2 and wrong == 0


async def reply():
    """R2：三種狀態交替，在背景工作開始 0.5 秒後送出訊息，量那一則回覆的首字。"""
    firsts = {stage: [] for stage in STAGES}
    with opened("L1") as run:
        live = Live(run)
        session, events = live.session, asyncio.get_running_loop()
        plan, generate, reached = session.hook.organize, session.generate, asyncio.Event()

        def signal(fn):
            def call(*args):
                events.call_soon_threadsafe(reached.set)
                return fn(*args)

            return call

        def arrange(stage):
            # 只有要取消編排時才真的編排，其他兩種省下等待。
            session.hook.organize = (
                signal(plan)
                if stage == "取消編排"
                else lambda ask: (simple_plan(ask), ask.tracks)
            )

        session.generate = signal(generate)
        task = asyncio.create_task(live.loop.run())
        arrange(STAGES[0])
        await live.say("嗨")
        for i in range(SAMPLES * len(STAGES)):
            stage = STAGES[i % len(STAGES)]
            if stage == "取消生成":
                await live.planned()
                await live.skip_to(live.due() - life.LEAD)
            if stage != "無背景":
                await asyncio.wait_for(reached.wait(), 60)
            await asyncio.sleep(0.5)
            running = live.loop.background is not None
            arrange(STAGES[(i + 1) % len(STAGES)])
            reached.clear()
            seconds = await live.say(LINES[i % len(LINES)])
            if seconds == float("inf"):
                # 沒有回覆就不會編排，下一次會一直等不到背景工作。
                raise RuntimeError(f"第 {i + 1} 次沒有取得回覆，這輪量測作廢")
            if running == (stage != "無背景"):
                firsts[stage].append(seconds)
        await live.loop.submit("quit")
        await task
    middle = {}
    for stage, values in firsts.items():
        print(f"{stage} {len(values)} 次：{summary(values)}")
        middle[stage] = np.percentile(values, 50) if values else float("inf")
    slower = middle["取消編排"] - middle["無背景"]
    print(f"取消編排後中位增加 {slower:.3f} 秒")
    return slower <= 0.5 and len(firsts["取消編排"]) == SAMPLES


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf8", line_buffering=True)
    if sys.argv[1] == "promise":
        passed = promise(*map(int, sys.argv[2:]))
    else:
        print("六欄模型", shared_appraiser().warm_up() or "正常")
        passed = asyncio.run(reply())
    raise SystemExit(int(not passed))
