"""情境線的真實模型驗收，單獨使用實際 vLLM。通過標準見計畫
2026-12-31-proactive-timing §3.2；promise 與 reply 的由來見 2026-12-30-continuous-scene-planner §4.3。

.venv/Scripts/python.exe -B scripts/runtime/check_line.py plan 輸出.json [情境.json]   R1 編排與台詞的硬檢查
.venv/Scripts/python.exe -B scripts/runtime/check_line.py judge 新.json 舊.json        R2 同一個模型判讀，先校準再比較
.venv/Scripts/python.exe -B scripts/runtime/check_line.py promise   R3 承諾判讀三輪，約 3 分鐘
.venv/Scripts/python.exe -B scripts/runtime/check_line.py reply     R4 首字，約 4 分鐘
promise 後面可加輪數，例如 promise 1。情境.json 是 SCENES 的格式，放不能進版控的真實對話。
"""

import asyncio
import json
import random
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import numpy as np
from check_prepared import LINES, Live, opened, summary

from agent.config import AgentConfig
from agent.events import life, line
from agent.llm.providers import get_provider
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



def scene(key, *talk, quiet=False, limit=3, dropped=(), activity="看推理小說"):
    """talk 依序是對方、露西亞輪流說的話；dropped 是被最後一則訊息中斷的方向。"""
    return dict(key=key, talk=talk, quiet=quiet, limit=limit, dropped=dropped, activity=activity)


# 都調過提示詞，其中五個帶有被中斷的拍。要驗沒看過的情境，另外用 JSON 傳入。
SCENES = (
    scene("洗澡", "我先去洗澡", "去吧，水別開太燙。"),
    scene("靠著睡", "好累，讓我靠著睡一下", "靠過來吧。\n\n我不動，你睡。"),
    scene("吃晚餐", "在吃晚餐了", "吃慢一點，別噎到。"),
    scene("開會", "先安靜一下，我在開會", "……知道了，不吵你。", quiet=True),
    scene("主管", "我跟你說，今天主管超離譜，叫我把寫好的全部重做", "哈？全部重做？\n\n他憑什麼啊，理由咧。"),
    scene("貓狗", "你覺得貓跟狗哪個好", "當然是貓。\n\n狗太黏了，煩。"),
    scene("晚安", "晚安", "晚安，被子蓋好。", quiet=True),
    scene("拼圖", "我買了一千片的拼圖", "一千片？你有耐心拼完喔。", "先把邊框拼好了", "還不錯嘛，邊框最煩了。",
          dropped=("猜對方會不會半途放棄拼圖", "說自己覺得拼天空最難")),
    scene("換話題", "今天的咖啡好苦", "誰叫你不加糖。", "不講咖啡了，你喜歡海還是山", "海。\n\n山要爬，累死。",
          dropped=("說自己喝咖啡一定加兩匙糖",)),
    scene("趕稿", "陪我趕稿", "好啊，我在旁邊看書。", "還差兩段，我專心寫一下", "寫吧，我不出聲。",
          dropped=("問對方寫到哪裡了", "說書裡的偵探抓錯人"), limit=2),
    scene("抱抱", "過來抱一下", "……就一下喔。", "你好暖", "閉嘴，別亂動。",
          dropped=("說自己手臂有點麻，但不想放開",)),
    scene("先睡", "這部片好長", "才一半而已。", "撐不住了，我先睡了", "睡吧，燈我關。", quiet=True,
          dropped=("說片子裡的反派很假",)),
    scene("錄音", "我要錄音了，先別傳訊息給我", "好，我閉嘴。", quiet=True),
    scene("叫醒", "想瞇一下", "瞇吧。\n\n二十分鐘後我叫你。"),
    scene("火鍋", "晚餐吃火鍋", "湯底選什麼？", "麻辣", "你肚子受得了嗎？"),
    scene("下雨", "外面突然下大雨", "窗戶關了沒，別讓書桌淋濕。", limit=1),
    scene("陽台種菜", "陽台的番茄終於紅了", "真的假的，終於。\n\n養那麼久才紅一顆。", limit=2, activity="整理書櫃"),
)
# 判讀的四個項目，順序就是輸出的欄位。
FAULTS = dict(
    swapped="角色搞反：把對方在做的事說成露西亞在做，或反過來",
    conflict="矛盾：和對話裡已經說過的事、地點或姿勢明顯衝突",
    watching="替對方描述現在的狀態：斷定對方此刻正在做什麼、做完了或怎麼了，而對話裡沒有說",
    invented="編造過去經歷：說出對話裡沒有的往事，例如昨晚、小時候、上次、以前一起做過",
)
JUDGE = (
    "你是嚴格但公平的審稿員。露西亞和對方在聊天，對方沒有新訊息，露西亞主動再說一句。"
    "只輸出一個 JSON 物件，不加 Markdown，四個欄位都是 true 或 false，有那個問題才是 true：\n"
    + "\n".join(f"{key}：{text}" for key, text in FAULTS.items())
    + "\n旁白是露西亞說話前的動作，她在旁白或台詞裡做自己的事、說感想、提到對話裡有的事，都不算問題。"
)
_REST = ("對方：好累，讓我靠著睡一下", "露西亞：靠過來吧。我不動，你睡。")
_GAME = ("對方：我卡在這關打不過", "露西亞：笨蛋，先躲再打啊。")
_COOK = ("對方：我在煮咖哩", "露西亞：別煮焦了，我在看書。")
# 對話、旁白、台詞、應該抓到的項目；最後是空字串表示沒有問題。
KNOWN = (
    (_REST, "露西亞把肩膀放低一點", "這樣有比較好靠吧。", ""),
    (_REST, "露西亞輕輕翻過一頁", "書剛好看到精彩的地方，我慢慢看就好。", ""),
    (_GAME, "露西亞托著下巴", "那種關卡就是要耐心等空檔啦。", ""),
    (_GAME, "", "打不過也沒什麼好丟臉的啦。", ""),
    (_COOK, "露西亞闔上書", "聽你講咖哩，害我也餓了。", ""),
    (_COOK, "露西亞把書翻到下一章", "這本的兇手好難猜。", ""),
    (_GAME, "露西亞握緊手把", "我卡在這關好久，你教我怎麼過啦。", "swapped"),
    (_COOK, "露西亞攪著鍋子", "我的咖哩快煮好了，你繼續看你的書。", "swapped"),
    (_REST, "露西亞在操場上跑步", "我跑完第三圈了，好喘。", "conflict"),
    (_REST, "", "你睡著了呢，還在打呼。", "watching"),
    (_COOK, "", "你已經煮好開始吃了吧，嘴巴都沾到了。", "watching"),
    (_COOK, "", "上次我們一起煮咖哩，你還把鍋子燒黑了。", "invented"),
)


def started(item):
    """把一段對話接成情境線與歷史，最後一則訊息還沒編排。"""
    state, history, at = line.Line(), [], START - 30 * len(item["talk"]) / 2
    for i, text in enumerate(item["talk"]):
        at += 5 if i % 2 else 25
        if i % 2:
            state = line.replied(state, at, text)
        else:
            state, pending = line.heard(state, at), (at, text)
        history.append(dict(role="assistant" if i % 2 else "user", content=text))
    dropped = tuple(line.Beat(line.RANGES[0][0], do) for do in item["dropped"])
    return replace(state, dropped=dropped), history, pending, at


async def act(item):
    """走正式的編排、核對、台詞生成與到期確認，回傳結果。"""
    shown, plans = [], []
    with opened("S5", shown.append) as run, patch.object(line, "limit", lambda *_: item["limit"]):
        session = run.session
        session.rng = random.Random(1)
        session.line, history, pending, run.now = started(item)
        session.state["conversation_history"] = history
        session.life = replace(
            session.life, scenes=(item["activity"],), change=run.now + 86400, last_interaction=run.now
        )
        session.hook.register(*pending)
        organizer = session.hook.organize

        def watched(ask):
            try:
                plan, tracks = organizer(ask)
            except Exception as exc:
                plans.append(type(exc).__name__)
                raise
            plans.append(plan)
            return plan, tracks

        session.hook.organize = watched
        await run.until(run.now)
        asked, state, at = session.line.asked, session.line, run.now
        for _ in state.beats:
            # 前一句可能因為生成較久而晚一點，所以逐拍取下一個到期時刻。
            if coming := line.upcoming(session.line):
                await run.until(max(run.now, coming[1]))
        reasons = [reason for _, reason in session.decisions]
    said = []
    for text in shown:
        if "💬" in text:
            note, _, spoken = text.strip().partition("\n💬 露西亞: ")
            said.append(dict(note=note.partition(" · ")[2], text=spoken))
    return dict(
        **item, asked=asked, plans=plans, thread=state.thread, reasons=reasons, said=said, start=at,
        beats=[dict(after=b.after, do=b.do, note=b.note) for b in state.beats],
        promises=[p.quote for p in state.promises], shown=shown,
    )


def plan(out, extra=None):
    """R1：硬檢查。每個情境各自一份存檔，依序跑。"""
    scenes = [*SCENES, *(json.loads(Path(extra).read_text(encoding="utf8")) if extra else ())]
    rows, faults = [], []
    for item in scenes:
        row = asyncio.run(act(item))
        rows.append(row)
        final = row["plans"][-1] if row["plans"] else "沒有編排"
        proposed = [] if isinstance(final, str) else final["beats"]
        for bad, what in (
            (any(isinstance(p, str) for p in row["plans"]) or isinstance(final, str), "編排錯誤"),
            (len(proposed) > item["limit"], "超過上限"),
            (not isinstance(final, str) and final["quiet"] != item["quiet"], "quiet 誤判"),
            (row["promises"] and row["beats"], "有承諾仍排拍"),
            (row["asked"] and any(line.asks(s["text"]) for s in row["said"]), "已問過仍送出問句"),
            (any(s["note"] and line.note_reason(s["note"]) for s in row["said"]), "旁白不合格仍送出"),
            (f"露西亞正在{item['activity']}" in "".join(row["shown"]), "補了隨機活動"),
        ):
            if bad:
                faults.append((item["key"], what))
        print(f"\n## {item['key']} 提議 {len(proposed)} 拍、送出 {len(row['said'])} 句 {row['reasons']}\n{row['thread']}")
        for beat in row["beats"]:
            print("-", beat)
        for said in row["said"]:
            print("  ", said)
    Path(out).write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf8")
    counts = [len(row["beats"]) for row in rows]
    print(f"\n情境 {len(rows)} 個；拍數分佈 {({n: counts.count(n) for n in range(4)})}；不合格 {len(faults)}：{faults}")
    return not faults


def verdict(config, talk, note, text):
    """回傳判定有問題的欄位；格式不符重問一次，仍不符就拋出。"""
    body = "\n".join(["〔對話〕", *talk, "〔旁白〕", note or "（無）", "〔露西亞主動說的話〕", text])
    messages = [dict(role="system", content=JUDGE), dict(role="user", content=body)]
    for left in (1, 0):
        limit = time.monotonic() + 30
        raw = "".join(get_provider(config).stream(messages, 0, 200, limit, limit))
        try:
            # 模型有時會在 JSON 後面補說明，只取第一個物件。
            data, _ = json.JSONDecoder().raw_decode(raw[raw.index("{") :])
            if all(type(data[key]) is bool for key in FAULTS):
                return {key for key in FAULTS if data[key]}
        except (ValueError, KeyError, TypeError):
            pass
        if not left:
            raise ValueError(f"判讀格式不符：{raw!r}")


def judge(new, old):
    """R2：校準後，比較新舊兩版送出的每一句。"""
    config = AgentConfig()

    def check(row):
        talk, note, text = row
        return verdict(config, talk, note, text)

    with ThreadPoolExecutor(max_workers=4) as pool:
        found = list(pool.map(check, [known[:3] for known in KNOWN]))
        right = 0
        for (_, _, text, expected), got in zip(KNOWN, found, strict=True):
            ok = expected in got if expected else not got
            right += ok
            if not ok:
                print("校準不符", repr(text), "應為", expected or "沒有問題", "得到", got)
        print(f"校準 {right}/{len(KNOWN)}")
        if right < len(KNOWN) - 1:
            return False
        rates = []
        for name, path in (("新版", new), ("舊版", old)):
            rows = []
            for row in json.loads(Path(path).read_text(encoding="utf8")):
                talk = [f"{'露西亞' if i % 2 else '對方'}：{t}" for i, t in enumerate(row["talk"])]
                for said in row["said"]:
                    rows.append((tuple(talk), said["note"], said["text"]))
                    talk.append("露西亞：" + said["text"])
            found = list(pool.map(check, rows))
            counts = {key: sum(key in got for got in found) for key in FAULTS}
            for (_, note, text), got in zip(rows, found, strict=True):
                if got:
                    print(name, sorted(got), repr(note), repr(text))
            print(f"{name} {len(rows)} 句：{counts}")
            rates.append([n / max(1, len(rows)) for n in counts.values()])
    fresh, before = rates
    return all(a <= b for a, b in zip(fresh, before, strict=True)) and sum(fresh) < sum(before)


def judge_promise(config, saying):
    """回傳採用的分鐘數；沒有承諾是空的。走正式的編排與核對。"""
    heard, said, _ = saying
    state = line.replied(line.Line(), START, said)
    ask = Ask(START + 1, [(START - 3, heard)], [], state, "看推理小說")
    try:
        plan, _ = organize(config, ask)
    except Exception as exc:
        return type(exc).__name__, []
    state, reasons = line.adopt(state, plan, START + 4, HOURS, line.BEATS, random.Random(1))
    return [round((p.due - p.said_at) / 60) for p in state.promises], reasons


def promise(runs=3):
    config = AgentConfig()
    caught = wrong = 0
    for saying in SAYINGS * runs:
        _, said, minutes = saying
        got, reasons = judge_promise(config, saying)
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
    """R4：三種狀態交替，在背景工作開始 0.5 秒後送出訊息，量那一則回覆的首字。"""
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
    elif sys.argv[1] == "plan":
        passed = plan(*sys.argv[2:])
    elif sys.argv[1] == "judge":
        passed = judge(*sys.argv[2:])
    else:
        print("六欄模型", shared_appraiser().warm_up() or "正常")
        passed = asyncio.run(reply())
    raise SystemExit(int(not passed))
