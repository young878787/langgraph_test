"""逐筆安排的結局：隨機聊天、斷線、失敗與中止七天，再只用手冊的查詢還原。"""
import asyncio
import bisect
import itertools
import json
import os
import pickle
import random
import re
import sys
import tempfile
import unittest
from collections import Counter
from contextlib import contextmanager
from datetime import datetime
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import cluster
import psycopg
from fixtures import ROOT, appraiser
from psycopg.rows import dict_row
from test_bot import message
from test_database import BINDING, CONFIG, NOW, QUOTE, aborted, together

from agent import logger
from agent.discord_bot.database import Database, Receipt, describe
from agent.discord_bot.inbox import Inbox
from agent.discord_bot.session import BotSession
from agent.events import line
from agent.llm.providers import MockProvider, ProviderError


def queries():
    """私訊手冊裡給人查閱的 SQL，測試直接拿來跑，寫錯就會失敗。"""
    guide = (ROOT / "docs/guides/discord-text-server.md").read_text(encoding="utf8")
    found = [q for block in re.findall(r"```sql\n(.*?)```", guide, re.S) for q in block.split(";") if "FROM" in q]
    return [q.replace("%", "%%").replace(":t ", "%(t)s ").replace(":t)", "%(t)s)") for q in found]


class Crash(BaseException):
    """模擬程式在任一時刻中止。"""


class World(MockProvider):
    """一個種子的七天：隨機聊天、斷線、平台失敗與中斷，跑正式的 BotSession 與資料庫。

    kill 是 (時機, 第幾次)，到了就直接結束程序。"""

    def __init__(self, url, seed, log=None, kill=("", 0), now=NOW):
        self.url, self.rng, self.now = url, random.Random(seed), now
        self.log, self.kill, self.hits = log, kill, 0
        self.posted, self.endings, self.timeline = [], {}, []
        self.reopened, self.crashed, self.failures, self.calm = set(), set(), 0, False
        self.keys = itertools.count(int(now))

    def point(self, name):
        """可能中止的時機。"""
        if name == self.kill[0]:
            self.hits += 1
            if self.hits == self.kill[1]:
                self.log.with_name("clock").write_text(str(self.now))
                os._exit(7)
        if not self.kill[0] and not self.calm and self.rng.random() < 0.02:
            self.failures += 1
            raise Crash

    async def open(self):
        self.db = Database(self.url)
        restored = await self.db.call(self.db.open, BINDING, CONFIG, self.now)
        transaction = self.db.db.transaction

        @contextmanager
        def risky():
            with transaction():
                yield
                self.point("settling" if self.committing else "")
            self.point({"receive": "received", "before": "sending"}.get(self.step, ""))

        self.db.db.transaction = risky
        for name in ("receive", "before", "commit"):
            setattr(self.db, name, partial(self.call, name, getattr(self.db, name)))
        self.s = BotSession(CONFIG, restored, self.db, self, lambda *a, **k: None, clock=lambda: self.now,
                            rng=self.rng, appraiser=appraiser(), provider=self, organizer=self.organize,
                            generate=self.generate)
        ended = self.s.ended

        def noted(name, item, reason):
            ended(name, item, reason)
            self.endings.setdefault((name, describe(item)[0]), set()).add(self.s.endings[-1][2])

        self.s.ended = noted
        self.inbox = Inbox(self.s, BINDING)
        self.inbox.connection(True)
        self.reopened.add(self.now)

    def call(self, step, fn, *args, **kwargs):
        # 有結果的那次提交才是結算，其餘提交不算。
        self.step, self.committing = step, step == "commit" and kwargs.get("turn") is not None
        return fn(*args, **kwargs)

    def stream(self, *args):
        if self.rng.random() < 0.03:
            raise ProviderError("生成失敗")
        yield f"第{next(self.keys)}句。" + (QUOTE if self.rng.random() < 0.2 else "")

    def generate(self, state, config):
        if self.rng.random() < 0.05:
            raise ProviderError("生成失敗")
        number = 1 if self.rng.random() < 0.05 else next(self.keys)
        return dict(response=f"窗外第{number}片葉子{'掉了。' if self.rng.random() < 0.8 else '掉了嗎？'}", response_outcome="ok")

    def organize(self, ask):
        if self.rng.random() < 0.05:
            raise ValueError("格式不符")
        beats = [dict(slot=self.rng.choice([*line.SLOTS]), do=f"方向{next(self.keys)}", note="想再說一句")
                 for _ in range(self.rng.choice((0, 1, 1, 2, 2, 3, 4)))]
        promises = [dict(id=0, what="叫醒", quote=QUOTE, minutes=10)] if ask.line.said and QUOTE in ask.line.said[-1].text else []
        return dict(quiet=False, busy=self.rng.random() < 0.1, thread="看書", promises=promises, beats=beats,
                    raw="原始輸出"), ask.tracks

    async def send(self, text, key, valid, cancel):
        """假平台。回執遺失與中止時，訊息其實已經送出。"""
        if self.rng.random() < 0.05:
            self.say()
        if cancel.is_set() or not valid():
            return None, "cancelled"
        code = "ok" if self.calm or self.rng.random() < 0.93 else self.rng.choice(
            ("unknown", "rate_limited", "failed", "forbidden"))
        entry = None
        if text.startswith("-# "):
            name, item = self.s.spoken
            entry = [name, describe(item)[0], code, self.now]
            if code in ("ok", "unknown"):
                self.posted.append(entry)
                if self.log:
                    with self.log.open("a", encoding="utf8") as stream:
                        stream.write(json.dumps(entry) + "\n")
                if code == "ok":
                    # 回執還沒存好就中止的，只能算結果不明。
                    entry[2] = "lost"
                    self.point("sent")
                    entry[2] = code
        if code != "ok":
            return None, code
        if self.rng.random() < 0.05:
            self.say()
        return Receipt(str(next(self.keys)), text, self.now), code

    def say(self):
        text = "!reset" if self.rng.random() < 0.01 else "嗨"
        self.inbox.accept(message(next(self.keys), text, created_at=datetime.fromtimestamp(self.now)))

    async def settle(self):
        """處理完所有輸入與連線變動。"""
        inbox = self.inbox
        while (inbox.invalid or inbox.lost or inbox.busy or self.s.dialogue.connected != self.s.online
               or (self.s.online and not inbox.queue.empty())):
            await inbox.process(await inbox.receive())

    async def guarded(self, action):
        """做一件事。中止就立刻重開；重開本身也可能再中止。最後記下目前排著的安排。"""
        while True:
            try:
                await action()
                break
            except Crash:
                self.crashed.add(self.now)
                await asyncio.to_thread(self.db._close)
                action = self.restart
        self.timeline.append((self.now, sorted((n, describe(i)[0]) for n, i in self.s.planned())))

    async def restart(self):
        await self.open()
        await self.settle()

    async def act(self):
        await self.s.prepare()
        await self.s.deliver()
        await self.settle()

    async def run(self, days=7):
        logger.error_sink.set(lambda kind: None)
        rng, end = self.rng, self.now + days * 86400
        await self.guarded(self.restart)
        while self.now < end:
            # 多半連著聊幾句，之後隔幾小時。
            pause = rng.expovariate(1 / 60) if rng.random() < 0.5 else rng.expovariate(1 / 18000)
            await self.until(min(end, self.now + pause))
            roll = rng.random()
            if roll < 0.06:
                self.inbox.connection(False)
                await self.guarded(self.settle)
                await self.until(self.now + rng.expovariate(1 / 600))
                self.inbox.connection(True)
                await self.guarded(self.settle)
            elif roll < 0.1:
                await self.db.close()
                self.now += rng.expovariate(1 / 1800)
                await self.guarded(self.restart)
            else:
                self.say()
                await self.guarded(self.settle)
        # 收尾：恢復連線，讓到期的都處理完。
        self.calm = True
        self.say()
        await self.guarded(self.settle)
        await self.until(self.now + 7200)
        await self.db.close()

    def week(self, days=7):
        asyncio.run(self.run(days))
        return self

    async def until(self, end):
        for _ in range(10000):
            wait = self.s.delay()
            if wait is None or self.now + wait > end:
                break
            self.now += wait
            await self.guarded(self.act)
        else:
            raise AssertionError("同一時刻一直重做")
        self.now = end


def audit_rows(test, url, world):
    """V4：每筆安排都有結局，說過的不重說，送出的都查得到。"""
    with psycopg.connect(url, row_factory=dict_row) as db:
        rows = db.execute("SELECT * FROM actions ORDER BY id").fetchall()
        spoken = db.execute("SELECT id FROM turns WHERE kind<>'reply' AND outcome='ok' ORDER BY id").fetchall()
    count = Counter(r["status"] for r in rows)
    test.assertEqual(count["sending"], 0)
    test.assertEqual(len(rows), count["sent"] + count["dropped"] + count["pending"])
    test.assertEqual(sorted(r["sent"] for r in rows if r["status"] == "sent"), [r["id"] for r in spoken])
    posted = Counter((name, due) for name, due, *_ in world.posted)
    test.assertEqual([k for k, n in posted.items() if n > 1], [], "重說")
    outcome = {}
    for r in rows:
        # 長聯絡改期後可能落在同一個起床時刻，同一時刻會有不只一列。
        outcome.setdefault((r["kind"], r["due"]), []).append((r["status"], r["reason"]))
    test.assertEqual(posted.keys() - outcome, set(), "漏記")
    return rows, outcome


class Schedule(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_seven_days_of_random_interruptions(self):
        """V4、V5：20 組種子各跑七天，隨機中斷；再只用手冊的查詢還原 200 個隨機時刻。"""
        rng = random.Random(0)
        now_query, at_query, recent_query, plan_query = queries()[1:]
        total, kinds, reasons, failures = Counter(), Counter(), Counter(), 0
        urls = [cluster.database() for _ in range(20)]
        # 五個子行程各跑四組，省下重複啟動的時間。
        self.assertEqual(set(aborted([("week", self.root, n, *urls[n::5]) for n in range(5)], __file__)), {0})
        for seed, url in enumerate(urls):
            with self.subTest(seed=seed):
                world = SimpleNamespace(**pickle.loads((self.root / str(seed)).read_bytes()))
                rows, outcome = audit_rows(self, url, world)
                for name, due, code, at in world.posted:
                    # 收到回執但結算前就中止的，也只能算結果不明。
                    allowed = {("sent", None)} if code == "ok" else {("dropped", "結果不明")}
                    allowed |= {("dropped", "結果不明")} if at in world.crashed else set()
                    self.assertTrue(allowed & set(outcome[name, due]), (name, due, code))
                for row in rows:
                    total[row["status"]] += 1
                    reasons[row["reason"]] += 1
                    kinds[row["kind"]] += row["status"] == "sent"
                    if row["status"] == "dropped" and row["ended_at"] not in world.reopened:
                        self.assertIn(row["reason"], world.endings[row["kind"], row["due"]])
                    if row["status"] == "pending":
                        self.assertGreater(row["due"], world.now)
                failures += world.failures
                with psycopg.connect(url) as db:
                    times = [t for t, _ in world.timeline]
                    for _ in range(10):
                        at = rng.uniform(times[0], times[-1])
                        found = db.execute(at_query, dict(t=at)).fetchall()
                        kept = world.timeline[bisect.bisect_right(times, at) - 1][1]
                        found = sorted((kind, due.timestamp()) for _, kind, due, *_ in found)
                        self.assertEqual([kind for kind, _ in found], [kind for kind, _ in kept])
                        # 顯示用的時刻只到微秒。
                        self.assertTrue(all(abs(a - b) < 1e-5 for (_, a), (_, b) in zip(found, kept)), (found, kept))
                    self.assertEqual(len(db.execute(now_query).fetchall()), sum(r["status"] == "pending" for r in rows))
                    recent = db.execute(recent_query).fetchall()
                    self.assertEqual([r[-2:] for r in recent], [(r["status"], r["reason"]) for r in rows[:-51:-1]])
                    plans = db.execute(plan_query).fetchall()
                    self.assertTrue(plans and all(0 <= float(p[2]) <= 1 and p[3] is not None for p in plans))
        print(dict(total), dict(kinds), dict(reasons), f"中斷 {failures} 次")
        self.assertEqual(len([k for k, n in kinds.items() if n]), 3)
        self.assertGreater(failures, 100)

    def test_killed_process_never_repeats(self):
        """V4：收訊後、標記送出中、送出後、結算提交前，各直接結束程序 5 次再重開。"""
        cases = []
        for stop, n in itertools.product(("received", "sending", "sent", "settling"), range(1, 6)):
            folder = self.root / f"{stop}{n}"
            folder.mkdir()
            cases.append((folder, cluster.database(), stop, n))

        def resume(folder, url, stop, n):
            code, = aborted([(folder, url, stop, n, "world")], __file__)
            world = World(url, n, folder / "posted", now=float((folder / "clock").read_text()))
            world.calm = True
            return code, world.week(days=1)

        for (folder, url, stop, n), (code, world) in zip(cases, together(resume, cases)):
            with self.subTest(stop=stop, n=n):
                self.assertEqual(code, 7)
                world.posted = [json.loads(s) for s in (folder / "posted").read_text().splitlines()]
                audit_rows(self, url, world)


if __name__ == "__main__":
    if sys.argv[1:2] == ["week"]:
        root, first, *urls = sys.argv[2:]
        names = ("posted", "endings", "timeline", "reopened", "crashed", "failures", "now")
        for seed, url in zip(range(int(first), 20, 5), urls):
            # 重開時另選的時間用模組的亂數，一起固定，同一種子才重現得出來。
            random.seed(seed)
            world = World(url, seed).week()
            (Path(root) / str(seed)).write_bytes(pickle.dumps({name: getattr(world, name) for name in names}))
    elif sys.argv[-1] == "world":
        folder, url, stop, n, _ = sys.argv[1:]
        World(url, int(n), Path(folder) / "posted", (stop, int(n))).week()
    else:
        unittest.main()
