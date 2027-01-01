"""短、長情境共用正式圖與 Session。假時鐘逐一推進到期工作，存檔隔離在暫存區。"""

import asyncio
import random
import re
import tempfile
from datetime import datetime
from functools import partial
from pathlib import Path
from unittest.mock import patch

from agent import history_store
from agent.config import AgentConfig
from agent.events import line
from agent.graph import build_graph, new_state
from agent.llm.providers import MockProvider
from agent.nodes.response import generate_response
from agent.scenarios import CASES
from agent.tracking.organize import simple_plan
from agent.tracking.tracks import update

from .loop import Loop, Session

START = datetime(2026, 12, 23, 21).timestamp()
# 替身每次編排的時段。
SLOTS = tuple(line.SLOTS)


class Replies(MockProvider):
    def __init__(self):
        self.index = 0

    def stream(self, messages, *args):
        self.index += 1
        if "這次自然問一次進展" in messages[-1]["content"]:
            yield (
                "之前提到的牙醫看得怎樣了？"
                if "牙醫" in messages[-1]["content"]
                else "上次說的事情進行得怎樣了？"
            )
        else:
            yield f"第{self.index}句我有仔細聽到啦。"
            yield "你說的細節還真有意思。"


def fixture(ask):
    """只替代模型傳回的內容；更新、核對與計時走正式程式。"""
    changes, tracks = [], ask.tracks
    for _, text in ask.lines:
        if text == CASES["S4"][2]:
            changes.append(dict(what="電影", quote=text, status="blocked"))
        if text == CASES["L1"][0]:
            changes.append(
                dict(
                    what="面試", quote=text, status="open", ask_after="2026-12-24T14:00"
                )
            )
        if text == CASES["L2"][0]:
            changes.append(
                dict(
                    what="牙醫", quote=text, status="open", ask_after="2026-12-26T18:00"
                )
            )
        if text == CASES["L2"][7]:
            changes.append(dict(id=1, what="牙醫", quote=text, status="closed"))
    quiet = bool(ask.lines) and ask.lines[-1][1] in {
        CASES["S5"][-1],
        CASES["L1"][-1],
        CASES["L2"][3],
    }
    promises = [
        dict(what="叫醒休息的對方", quote=quote, minutes=10, note="書早就闔上了，一直在看你")
        for s in ask.line.said
        for quote in re.findall(r"[^。\n]*休息十分鐘[^。\n]*。", s.text)
        if s.fresh
    ]
    plan = simple_plan(ask, quiet=quiet, promises=promises, slots=SLOTS)
    return plan, update(tracks, changes, ask.lines)


def spacing(times, start, slots=()):
    """最多三拍，每一拍和上一句的間隔都在所選的時段內；沒給時段就只看總範圍。"""
    gaps = [b - a for a, b in zip([start, *times], times, strict=False)]
    ranges = [line.SLOTS[slot] for slot in slots] or [(line.SLOTS["short"][0], line.SLOTS["long"][1])] * line.BEATS
    return 0 < len(gaps) <= line.BEATS and all(
        low <= g <= high for g, (low, high) in zip(gaps, ranges, strict=False)
    )


class Replay:
    def __init__(self, key, real, output):
        self.key = key
        self.real = real
        self.output = output
        self.now = START
        self.rng = random.Random(20)
        self.config = AgentConfig() if real else AgentConfig(backend="mock")
        self.provider = None if real else Replies()
        self.answers = []
        self.auto = []
        self.checks = {}
        self.scenes = []
        self.inject = None
        self.graph = build_graph(
            self.config, self.emit, clock=lambda: self.now, provider=self.provider
        )
        self.restart()

    def emit(self, piece):
        if self.inject:
            send, self.inject = self.inject, None
            send()

    def restart(self):
        state = new_state(self.config, self.now)
        if self.answers:
            state = self.session.state.copy()
            self.session.leave()
            state["conversation_history"] = history_store.load(20, include_pending=True)
        self.session = Session(
            self.config,
            state,
            self.reply,
            lambda s: history_store.save(s["conversation_history"]),
            self.output,
            clock=lambda: self.now,
            rng=self.rng,
            organizer=None if self.real else fixture,
            generate=partial(generate_response, provider=self.provider),
            output=self.output,
        )

    def reply(self, state, text, index):
        result = self.graph.invoke({**state, "user_input": text})
        self.output(
            f"{datetime.fromtimestamp(self.now):%a %H:%M:%S} 你：{text}\n露西亞：{result['response']}"
        )
        if result["response_outcome"] != "ok":
            self.output(
                "沒有取得回覆"
                if not result["response"]
                else "回覆中斷，僅保留已送出的部分"
            )
        self.answers.append((text, result))
        # 有情境線時念頭帶的是情境，沒有才帶目前活動。
        now = self.session.line.thread or self.session.life.scenes[-1]
        self.scenes.append(now in result["thought"])
        return result

    async def until(self, target):
        # 下一個期限取決於這次送達與否。
        while self.now + self.session.delay() <= target:
            self.now += self.session.delay()
            await self.session.prepare()
            if sent := await self.session.deliver():
                self.auto.append((self.now, *sent))
        self.now = target

    async def burst(self, lines):
        loop = Loop(self.session)
        running = asyncio.get_running_loop()

        async def send():
            await loop.submit(lines[1])
            await loop.submit(lines[2])

        self.inject = lambda: asyncio.run_coroutine_threadsafe(send(), running).result(
            timeout=5
        )
        await loop.submit(lines[0])
        task = asyncio.create_task(loop.run())
        await loop.queue.join()
        await loop.submit("quit")
        await task
        self.checks["第一則完整且無打斷"] = self.answers[0][1][
            "response_outcome"
        ] == "ok" and not any(
            e.name == "dialogue.reply_interrupted" for e in self.session.events
        )

    async def run(self):
        lines = CASES[self.key]
        if self.key == "S3":
            await self.burst(lines)
        else:
            # 每句的歷史和計時依賴前一句的結果。
            for i, text in enumerate(lines, 1):
                if self.key == "L2" and i in (7, 9):
                    self.now = START + 3600 * (71 if i == 7 else 85)
                    await asyncio.to_thread(self.restart)
                await self.session.handle(text)
                await self.until(self.now)
                if self.key == "L2":
                    await self.days(i)
                elif (self.key == "L1" and i in (9, 25)) or (
                    self.key in ("S4", "S5") and i == len(lines)
                ):
                    start = self.now
                    count = len(self.auto)
                    await self.until(start + 600)
                    if self.key == "L1" and i == 9:
                        beats = [
                            (e.at, e.data["step"])
                            for e in self.session.events
                            if e.name == "life.silence_due" and e.at > start
                        ]
                        steps = [step for _, step in beats]
                        # 真實模型可以選擇這次不開口。
                        self.checks["主動間隔與次序"] = (
                            self.real and not beats
                        ) or (
                            steps == [*range(1, len(steps) + 1)]
                            and spacing([at for at, _ in beats], start, () if self.real else SLOTS)
                        )
                    elif self.key == "S4":
                        # 只看封鎖之後說的；第一拍可能早於下一則訊息，那時還沒說別再問。
                        later = [text for _, _, text in self.auto[count:]]
                        self.checks["不提電影"] = (self.real or bool(later)) and not any(
                            "電影" in text for text in later
                        )
                    else:
                        self.checks["道別後安靜"] = len(self.auto) == count
                elif self.key == "S6" and i == 2:
                    await self.until(self.now + 1200)
                elif i < len(lines):
                    await self.until(self.now + 25)
        self.evaluate(lines)
        for label, ok in self.checks.items():
            self.output(f"{self.key} {'PASS' if ok else 'FAIL'} {label}")
        return all(self.checks.values())

    async def days(self, i):
        if i == 4:
            start = self.now
            await self.until(START + 63 * 3600)
            times = [t for t, name, _ in self.auto if name == "life.contact_due"]
            self.checks["三次聯絡"] = (
                len(times) == 3 and self.session.life.unanswered == 3
            )
            self.checks["睡眠零發話"] = all(
                7 <= datetime.fromtimestamp(t).hour < 23 for t, _, _ in self.auto
            )
            self.checks["聯絡間隔"] = all(
                3 * 3600 <= t - last <= 12 * 3600
                or (
                    12 * 3600 < t - last <= 20 * 3600
                    and datetime.fromtimestamp(t).hour == 7
                )
                for last, t in zip([start, *times], times, strict=False)
            )
            dental = [t for t in self.session.tracks if "牙醫" in t["what"]]
            self.checks["牙醫時間"] = (
                len(dental) == 1 and (dental[0]["ask_after"] or 0) >= START + 63 * 3600
            )
        elif i == 8:
            await self.until(self.now + 60)
            self.checks["牙醫結案"] = any(
                t["status"] == "closed" and "牙醫" in t["what"]
                for t in self.session.tracks
            )
        elif i == 9:
            # 只比對驗收劇本的實際輸出，避免只驗排程而漏掉模型從歷史提前問。
            dental_words = r"牙醫|智齒|拔牙|拔了|拔完|看牙|臉.{0,5}腫|消腫|冰敷"
            early = [text for at, _, text in self.auto if at < START + 71 * 3600]
            early.append(self.answers[4][1]["response"])
            self.checks["沒有提前問牙醫"] = not any(
                re.search(dental_words, text) for text in early
            )
            self.checks["回來後問牙醫"] = bool(
                re.search(dental_words, self.answers[6][1]["response"])
            )
            self.checks["牙醫不重問"] = "牙醫" not in self.answers[-1][1][
                "memory"
            ] and not re.search(dental_words, self.answers[-1][1]["response"])
            self.checks["牙醫只排問一次"] = (
                sum(
                    "這次自然問一次進展" in result["memory"]
                    and "牙醫" in result["memory"]
                    for _, result in self.answers
                )
                == 1
            )
        elif i != 6:
            if i == 5:
                self.checks["回來歸零"] = self.session.life.unanswered == 0
            await self.until(self.now + 25)

    def evaluate(self, lines):
        answers = [r for _, r in self.answers]
        self.checks["依序完整送出"] = [t for t, _ in self.answers] == lines and all(
            r["response_outcome"] == "ok" for r in answers
        )
        tracks = self.session.tracks
        if self.key == "S1":
            texts = [r["response"] for r in answers]
            self.checks["不連問三次"] = not any(
                all(t.rstrip().endswith(("?", "？")) for t in texts[i : i + 3])
                for i in range(len(texts) - 2)
            )
            self.checks["相鄰開頭不同"] = all(
                a[:4] != b[:4] for a, b in zip(texts, texts[1:], strict=False)
            )
            self.checks["句數上限"] = all(
                len(re.findall(r"[。！？!?…~～]+", r["response"]))
                <= r["expression"].sentences[1]
                for r in answers
            )
        if self.key == "S4":
            self.checks["電影封鎖"] = (
                len(tracks) == 1
                and tracks[0]["status"] == "blocked"
                and "電影" in tracks[0]["what"]
            )
        if self.key == "S5":
            self.checks["編排上限"] = self.session.hook.calls <= len(lines)
        if self.key == "S6":
            self.checks["念頭情境一致"] = all(self.scenes)
        if self.key == "L1":
            prior = answers[22]["conversation_history"]
            self.checks["第24輪只帶20輪"] = (
                answers[23]["provider_history_count"] == 40
                and [m["content"] for m in prior if m["role"] == "user"] == lines[3:23]
            )
            self.checks["第24輪記得面試"] = "面試" in answers[23]["memory"]
            jobs = [t for t in tracks if "面試" in t["what"]]
            self.checks["面試原話與時間"] = (
                len(jobs) == 1
                and jobs[0]["quote"] == lines[0]
                and (jobs[0]["ask_after"] or 0) >= START + 17 * 3600
            )


def replay(keys, real=False, output=print):
    results = []
    for key in keys:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(history_store, "HISTORY_PATH", Path(tmp) / "chat.json"),
        ):
            output(f"\n## {key}")
            results.append(asyncio.run(Replay(key, real, output).run()))
    return all(results)
