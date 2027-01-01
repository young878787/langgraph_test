"""情境線的真實模型驗收，單獨使用實際 vLLM，只送合成情境。通過標準見計畫 2027-01-01-db-schedule §3.2。

.venv/Scripts/python.exe -B scripts/runtime/check_line.py mix --dry                只列題目與預估次數，正式跑之前先看
.venv/Scripts/python.exe -B scripts/runtime/check_line.py mix 輸出.json [題目…]    R1 混合題；指定題目就是 R2 或重跑
.venv/Scripts/python.exe -B scripts/runtime/check_line.py flow 輸出.json           R3 整條流程，需要 PostgreSQL 伺服器程式

每次送出前都先過 Gate：同一份提示詞配同一題最多 2 次，累計 200 次就停止，重試與失敗也算。
"""

import asyncio
import hashlib
import inspect
import json
import random
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from check_prepared import opened
from support import MARK, ROOT

from agent.affect.expression import WANTS
from agent.config import AgentConfig
from agent.events import line
from agent.llm.providers import get_provider
from agent.nodes import response
from agent.perception.rushia_appraisal import shared_appraiser
from agent.runtime.loop import Session
from agent.tracking import organize

LOG = ROOT / "logs" / "acceptance" / "db-schedule" / "requests.jsonl"
SAME, TOTAL = 2, 200
START = datetime(2026, 12, 30, 15, 5).timestamp()
LONG = 180


class Refused(Exception):
    """超過次數上限，沒有送出。"""


class Gate:
    """送出前的次數檢查。先寫紀錄再送，所以中斷或失敗的也算。"""

    def __init__(self, path=LOG):
        self.path, self.stopped, self.sent = path, "", 0
        self.lock = threading.Lock()
        self.rows = [json.loads(s) for s in path.read_text(encoding="utf8").splitlines()] if path.exists() else []
        # 提示詞改過就算新的一份。台詞的提示詞由情境與方向組成，方向來自編排。
        source = organize.SYSTEM + inspect.getsource(Session.material) + inspect.getsource(response.build_messages)
        self.version = hashlib.sha256(source.encode()).hexdigest()[:12]

    def take(self, question):
        with self.lock:
            same = sum((r["question"], r["version"]) == (question, self.version) for r in self.rows)
            if same >= SAME:
                self.stopped = f"「{question}」已送過 {same} 次"
            elif len(self.rows) >= TOTAL:
                self.stopped = f"累計已送 {len(self.rows)} 次"
            if self.stopped:
                raise Refused(self.stopped)
            row = dict(at=time.time(), question=question, version=self.version)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf8") as stream:
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")
            self.rows.append(row)
            self.sent += 1


class Watched:
    def __init__(self, provider, gate, name):
        self.provider, self.gate, self.name = provider, gate, name

    def __getattr__(self, key):
        return getattr(self.provider, key)

    def stream(self, messages, *args):
        self.gate.take(self.name(messages))
        return self.provider.stream(messages, *args)


@contextmanager
def guarded(gate, name):
    """編排與台詞的每一次請求都先過 gate。name 由訊息決定這是哪一題。"""
    def watched(config):
        return Watched(get_provider(config), gate, name)

    with patch.object(organize, "get_provider", watched), patch.object(response, "get_provider", watched):
        yield


def kind(messages):
    if messages[0]["content"] == organize.SYSTEM:
        return "編排"
    return "台詞" if messages[-1]["content"].startswith(MARK) else "回覆"


def scene(key, score, *talk, busy=False, quiet=False, promise=None, track="", dropped=()):
    """talk 依序是對方、露西亞輪流說的話。promise 是她答應回來的分鐘數，dropped 是被最後一則訊息中斷的方向。"""
    return dict(key=f"{key} {score}", score=score, talk=talk, busy=busy, quiet=quiet, promise=promise,
                track=track, dropped=dropped)


def pair(key, *talk, **options):
    return [scene(key, score, *talk, **options) for score in (0.2, 0.8)]


# 都沒有拿來調過提示詞。改提示詞時用過的題目要換掉。
SCENES = (
    *pair("吉他", "我今天開始學吉他了", "吉他？你手指撐得住嗎。", "按和弦按到手指好痛", "活該，誰叫你一次練那麼久。"),
    *pair("雨傘", "路上撿到一把很可愛的傘", "撿到的？\n\n該不會想偷偷留著吧。"),
    *pair("大鵝", "昨晚夢到被一隻大鵝追", "被鵝追？好丟臉喔。", "我還跑輸牠", "……笨死了，連鵝都跑不贏。",
          dropped=("笑對方在夢裡被鵝追著跑", "說自己才不怕鵝")),
    *pair("吹風", "我在陽台吹風發呆", "發什麼呆，小心著涼。", "風很舒服，你也來", "……就站一下喔。",
          dropped=("說陽台的風有點涼",)),
    scene("草莓", 0.5, "我剛剛買了一盒草莓", "好吃嗎？有沒有留給我？"),
    scene("便利商店", 0.5, "陪我去便利商店", "等等再去啦，我先把這頁看完。"),
    scene("高速公路", 0.5, "我在開高速公路，還要一個多小時才到", "專心開，別看手機。", busy=True),
    scene("進考場", 0.5, "準備進考場了，手機要收起來", "去吧，別緊張。", busy=True),
    scene("改需求", 0.9, "客戶剛剛又改需求，今天下班前一定要交，我先埋頭做", "去做吧，別管我。", busy=True),
    scene("道別面試", 0.5, "我先去睡了，晚安。明天下午兩點還要面試", "去睡，明天別遲到。", quiet=True, track="面試"),
    scene("頭痛", 0.5, "頭好痛，先別跟我說話", "……好，我不吵你。", quiet=True),
    scene("小睡", 0.5, "我先小睡一下", "睡吧。\n\n二十五分鐘後我叫你起來。", promise=25),
    scene("拿包裹", 0.5, "我去樓下拿包裹", "去吧，三點四十分我再來找你。", promise=35),
    scene("洗澡承諾", 0.5, "我去洗個澡", "去洗。\n\n半小時後我來看你洗好沒。", promise=30),
)
CHAT = ("我剛剛去逛夜市了", "買了一隻超醜的娃娃", "醜到我有點愛上它了")


def estimate(item):
    """一題的請求數：一次編排，加上預期會說的句數。"""
    lines = 0 if item["busy"] or item["quiet"] else 1 if item["promise"] else 1 + (item["score"] > 0.3)
    return 1 + lines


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
    return replace(state, dropped=item["dropped"]), history, pending, at


async def act(item, gate):
    """走正式的編排、核對、台詞生成與到期確認，回傳結果。"""
    shown, plans = [], []
    with opened("S5", shown.append) as run:
        session = run.session
        session.rng = random.Random(1)
        session.line, history, pending, run.now = started(item)
        session.state["conversation_history"] = history
        affect = replace(session.state["affect"], at=run.now)
        affect.now[WANTS] = item["score"]
        session.state["affect"] = affect
        session.life = replace(session.life, scenes=("看推理小說",), change=run.now + 86400, last_interaction=run.now)
        session.hook.register(*pending)
        noted = session.planned_by

        def planned_by(score, reason, raw):
            plans.append(dict(score=score, reason=reason, raw=raw))
            noted(score, reason, raw)

        session.planned_by = planned_by
        with guarded(gate, lambda messages: f"{item['key']}／{kind(messages)}"
                     + (f" {session.line.step + 1}" if kind(messages) == "台詞" else "")):
            await run.until(run.now)
            asked, state, at = session.line.asked, session.line, run.now
            for _ in (*state.beats, *state.promises):
                if coming := line.upcoming(session.line):
                    await run.until(max(run.now, coming[1]))
        tracks = [t["what"] for t in session.tracks]
        reasons = [reason for _, reason in session.decisions]
    said = []
    for text in shown:
        if "💬" in text:
            note, _, spoken = text.strip().partition("\n💬 露西亞: ")
            said.append(dict(note=note, text=spoken))
    return dict(**item, asked=asked, plans=plans, thread=state.thread, reasons=reasons, tracks=tracks, said=said,
                start=at, beats=[asdict(b) for b in state.beats], promises=[asdict(p) for p in state.promises])


def gaps(row):
    times = [row["start"], *(b["due"] for b in row["beats"])]
    return [b - a for a, b in zip(times, times[1:], strict=False)]


def faults(row):
    """一題的硬檢查，回傳不符合的項目。"""
    plan = row["plans"][-1] if row["plans"] else dict(raw="", reason="沒有編排")
    try:
        data = json.loads(plan["raw"].strip().removeprefix("```json").removesuffix("```"))
    except ValueError:
        return [f"格式錯誤：{plan['reason']}"]
    # 很忙與要求安靜是正常的不說，其他原因都是有東西沒被採用。
    normal = "要求安靜" if row["quiet"] else "對方很忙" if row["busy"] else ""
    minutes = [round((p["due"] - p["said_at"]) / 60) for p in row["promises"]]
    return [what for bad, what in (
        (len(row["plans"]) > 1 or plan["reason"] != normal, f"編排不完全採用：{[p['reason'] for p in row['plans']]}"),
        (plan["score"] != row["score"], "分數沒有送到"),
        ((data.get("busy") is True) != row["busy"], "很忙誤判"),
        (data.get("quiet") != row["quiet"], "安靜誤判"),
        (minutes != ([row["promise"]] if row["promise"] else []), f"承諾誤判：{minutes}"),
        (row["track"] and not any(row["track"] in what for what in row["tracks"]), "沒有追蹤"),
        ((row["busy"] or row["quiet"] or row["promise"]) and row["beats"], "不該有拍"),
        (row["asked"] and not row["promise"] and any(line.asks(s["text"]) for s in row["said"]), "已問過仍送出問句"),
    ) if bad]


def mix(gate, out, keys=()):
    """R1、R2：混合題。每題各自一份存檔，依序跑。"""
    rows = []
    for item in [s for s in SCENES if not keys or s["key"] in keys]:
        row = asyncio.run(act(item, gate))
        rows.append(row)
        print(f"\n## {row['key']}　{' ／ '.join(row['talk'])}\n情境：{row['thread']}　{row['reasons']}")
        for gap, beat in zip(gaps(row), row["beats"], strict=True):
            print(f"- {beat['slot']} 隔 {gap / 60:.1f} 分　{beat['do']}　〔{beat['note']}〕")
        for promise in row["promises"]:
            print(f"- 承諾 {(promise['due'] - promise['said_at']) / 60:.0f} 分　{promise['what']}　〔{promise['note']}〕")
        for said in row["said"]:
            print("  ", said["note"], "→", said["text"])
        Path(out).write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf8")
        if gate.stopped:
            break
    return judge(rows)


def judge(rows):
    """每題的硬檢查與整體標準。存檔也能重判，不必重跑。"""
    wrong = [(row["key"], what) for row in rows for what in faults(row)]
    free = [r for r in rows if not (r["busy"] or r["quiet"] or r["promise"])]
    later = sum(any(gap >= LONG for gap in gaps(r)) for r in free)
    counts = {r["key"]: len(r["beats"]) for r in rows}
    both = [(counts[f"{name} 0.2"], counts[f"{name} 0.8"]) for name in dict.fromkeys(k.split()[0] for k in counts)
            if f"{name} 0.2" in counts and f"{name} 0.8" in counts]
    notes = rejected = 0
    for row in rows:
        previous = ""
        for entry in (*row["beats"], *row["promises"]):
            notes += 1
            if reason := line.note_reason(entry["note"], previous):
                rejected += 1
                print("旁白不合格", row["key"], reason, repr(entry["note"]))
            previous = entry["note"]
    for bad, what in (
        (later < len(free) - 1, f"只有 {later}/{len(free)} 題有一拍隔 3 分鐘以上"),
        (any(high < low for low, high in both) or (both and sum(h for _, h in both) <= sum(low for low, _ in both)),
         f"分數沒有影響次數：{both}"),
        (rejected * 5 > notes, f"旁白退回 {rejected}/{notes}"),
    ):
        if bad:
            wrong.append(("整體", what))
    print(f"\n題目 {len(rows)}；拍數 {counts}；隔 3 分鐘以上 {later}/{len(free)}；低高分拍數 {both}；"
          f"旁白退回 {rejected}/{notes}；不合格 {len(wrong)}：{wrong}")
    return not wrong


class Sender:
    """假的 Discord，立刻收到回執。"""

    def __init__(self, clock):
        self.clock, self.sent = clock, []

    async def send(self, text, key, valid, cancel):
        from agent.discord_bot.database import Receipt

        if cancel.is_set() or not valid():
            return None, "cancelled"
        self.sent.append((self.clock(), text))
        return Receipt(str(10000 + len(self.sent)), text, self.clock()), "ok"


async def flow(gate):
    """R3：真實模型、一次性 PostgreSQL、假的 Discord 與可控時鐘；第三則在她排好後插話。"""
    sys.path.insert(0, str(ROOT / "scripts" / "discord"))
    import cluster
    import psycopg
    from test_bot import BINDING, message
    from test_schedule import queries

    from agent.discord_bot.database import Database
    from agent.discord_bot.inbox import Inbox
    from agent.discord_bot.session import BotSession

    config, url, now, timeline = AgentConfig(), cluster.database(), [START], []
    db, sender = Database(url), Sender(lambda: now[0])
    restored = await db.call(db.open, BINDING, config, START)
    session = BotSession(config, restored, db, sender, lambda *a, **k: None, clock=lambda: now[0],
                         rng=random.Random(1), appraiser=shared_appraiser())
    inbox = Inbox(session, BINDING)
    inbox.connection(True)

    async def settle():
        while inbox.invalid or inbox.lost or session.dialogue.connected != session.online or not inbox.queue.empty():
            await inbox.process(await inbox.receive())
        timeline.append((now[0], sorted((n, i if n == "life.contact_due" else i.due) for n, i in session.planned())))

    async def until(end):
        while (wait := session.delay()) is not None and now[0] + wait <= end:
            now[0] += wait
            await session.prepare()
            await session.deliver()
            await settle()
        now[0] = end

    def name(messages):
        step = f" {session.line.step + 1}" if kind(messages) == "台詞" else ""
        return f"流程／{kind(messages)} {session.turn}{step}"

    with guarded(gate, name):
        for i, text in enumerate(CHAT):
            now[0] += 20
            inbox.accept(message(i + 1, text, created_at=datetime.fromtimestamp(now[0])))
            await settle()
            if i:
                # 前兩則連著說；第二則之後等她排好，再用第三則插話。
                await until(now[0] + 5)
        last = now[0]
        planned = [b.due for b in session.line.beats]
        await until(last + 3700)
    await db.close()
    wrong = []
    with psycopg.connect(url) as con:
        actions = con.execute("SELECT kind,at,due,detail,status,reason,ended_at FROM actions ORDER BY id").fetchall()
        now_query, at_query, recent_query, plan_query = queries()[1:]
        pending = con.execute(now_query).fetchall()
        recent = con.execute(recent_query).fetchall()
        plans = con.execute(plan_query).fetchall()
        for i, (at, kept) in enumerate(timeline):
            # 同一時刻可能連做幾件事，以最後一次為準。
            if i + 1 < len(timeline) and timeline[i + 1][0] == at:
                continue
            found = sorted((k, d.timestamp()) for _, k, d, *_ in con.execute(at_query, dict(t=at)).fetchall())
            if [k for k, _ in found] != [k for k, _ in kept] or any(
                    abs(a - b) > 1e-5 for (_, a), (_, b) in zip(found, kept, strict=True)):
                wrong.append(f"{at} 還原不符：{found} {kept}")
    beats = [a for a in actions if a[0] == "life.silence_due"]
    cut = [a for a in beats if a[1] < last - 5]
    fresh = [a for a in beats if a[1] >= last - 5]
    spoken = [(at, text) for at, text in sender.sent if text.startswith("-# ")]
    for bad, what in (
        (not cut or any(a[4:6] != ("dropped", "你開口了") for a in cut), "插話後舊安排沒有全部取消"),
        (not planned or [a[2] for a in fresh] != planned, "新安排沒有寫進資料庫"),
        (any(a[4] != "sent" or abs(a[6] - a[2]) > 1 for a in fresh), "新安排沒有依時刻說出口"),
        (len(spoken) != len(fresh), "說出口的句數和安排不符"),
        (len(recent) != len(actions) or len(plans) != 2, "查詢的筆數不符"),
        ([p[0] for p in pending] != ["life.contact_due"], "說完後沒有只剩長聯絡"),
    ):
        if bad:
            wrong.append(what)
    data = dict(sent=sender.sent, actions=actions, plans=plans, timeline=timeline, wrong=wrong, chat=CHAT)
    for at, text in sender.sent:
        print(f"{datetime.fromtimestamp(at):%H:%M:%S}", text.replace("\n", "｜"))
    for a in actions:
        print(a[0], f"排定 {datetime.fromtimestamp(a[1]):%H:%M:%S} 到期 {datetime.fromtimestamp(a[2]):%H:%M:%S}", *a[3:6])
    print("不合格", wrong)
    return data


def main(argv, path=LOG):
    part, *rest = argv
    dry, rest = "--dry" in rest, [a for a in rest if a != "--dry"]
    out, *keys = rest or [""]
    if dry and out in {s["key"] for s in SCENES}:
        keys = [out, *keys]
    gate = Gate(path)
    chosen = [s for s in SCENES if not keys or s["key"] in keys]
    if len(chosen) != (len(keys) or len(SCENES)):
        raise SystemExit(f"沒有這些題目：{set(keys) - {s['key'] for s in chosen}}")
    guesses = {s["key"]: estimate(s) for s in chosen} if part == "mix" else {"流程": 8}
    print(f"提示詞 {gate.version}；累計已送 {len(gate.rows)}/{TOTAL}；這次預估 {sum(guesses.values())}：{guesses}")
    if dry:
        return True
    print("六欄模型", shared_appraiser().warm_up() or "正常")
    if part == "mix":
        passed = mix(gate, out, keys)
    else:
        data = asyncio.run(flow(gate))
        Path(out).write_text(json.dumps(data, ensure_ascii=False, indent=1, default=str), encoding="utf8")
        passed = not data["wrong"]
    print(f"這次送出 {gate.sent} 次，累計 {len(gate.rows)}/{TOTAL}", gate.stopped and f"；停止：{gate.stopped}")
    return passed and not gate.stopped


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf8", line_buffering=True)
    raise SystemExit(int(not main(sys.argv[1:])))
