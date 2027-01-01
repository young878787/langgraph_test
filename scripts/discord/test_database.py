import asyncio
import json
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import cluster
import psycopg
from fixtures import ROOT, appraiser

from agent import logger
from agent.affect.engine import advance, overflow, vent
from agent.config import AgentConfig
from agent.discord_bot.audit import Audit
from agent.discord_bot.database import Database, Receipt, snapshot
from agent.discord_bot.session import BotSession
from agent.events import line
from agent.nodes.appraise import appraise
from agent.nodes.writeback import partial_ratio

NOW = 1800000000
BINDING = (11, 22, 33)
CONFIG = AgentConfig(backend="mock")


def crash(url, stop):
    """每個交易的 commit 前後直接中止子行程，由伺服器回滾未提交的交易。"""
    db = Database(url)
    state, life, tracks, *_ = db.open(BINDING, CONFIG, NOW)
    candidate = {**state, **appraise({**state, "user_input": "嗨"}, appraiser(), NOW),
                 "response_outcome": "ok"}
    count = 0

    transaction = db.db.transaction

    @contextmanager
    def before_commit():
        with transaction():
            yield
            if count == stop:
                os._exit(7)

    db.db.transaction = before_commit
    turn = None
    for action in (
        lambda turn: db.receive("1", NOW, "嗨"),
        lambda turn: db.before(turn, "reply", NOW, 0, "a", candidate),
        lambda turn: db.receipt(turn, 0, Receipt("2", "好。", NOW)),
        lambda turn: db.before(turn, "reply", NOW, 1, "b", candidate),
        lambda turn: db.commit(snapshot({**candidate, "affect": vent(candidate["affect"], 1)}, life, tracks),
                          NOW, turn=turn, last=(1, Receipt("3", "嗯。", NOW)),
                          generation="ok", delivery="ok", outcome="ok"),
    ):
        result = action(turn)
        if not count:
            turn = result
        if count + 1 == stop:
            os._exit(7)
        count += 2


QUOTE = "十分鐘後叫你。"


class FileSender:
    """把送出的內容記在檔案，中止後仍可數送了幾次。"""

    def __init__(self, path, stop=""):
        self.path, self.stop = path, stop

    async def send(self, text, key, valid, cancel):
        if cancel.is_set() or not valid():
            return None, "cancelled"
        if self.stop == "before":
            os._exit(7)
        with self.path.open("a", encoding="utf8") as stream:
            stream.write(text.replace("\n", "|") + "\n")
        if self.stop == "after":
            os._exit(7)
        return Receipt(str(1000 + self.path.stat().st_size), text, NOW + 600), "ok"


async def keep_promise(folder, url, stop="", first=False):
    """說好十分鐘後回來。stop 是中止的時機；不中止就說完並正常關閉。"""
    db = Database(url)
    restored = await db.call(db.open, BINDING, CONFIG, NOW)
    now = [NOW]

    def generate(state, config):
        if stop == "generating":
            os._exit(7)
        return dict(response="十分鐘到了，起來。", response_outcome="ok")

    session = BotSession(CONFIG, restored, db, FileSender(folder / "sent", stop), lambda *a, **k: None,
                         clock=lambda: now[0], appraiser=appraiser(), generate=generate)
    session.online = True
    session.event("dialogue.user_returned")
    session.refresh()
    if first:
        promise = line.Promise("叫醒", QUOTE, NOW, NOW + 600, "書早就闔上了")
        session.line = line.Line(promises=(promise,), shown=NOW)
        await session.commit()
        if stop == "timing":
            os._exit(7)
    now[0] = NOW + 600
    await session.prepare()
    await session.deliver()
    await db.close()
    return session


def aborted(commands):
    """中止點各用自己的資料庫，互不相依，同時跑。回傳各子行程的結束碼。"""
    def run(args):
        return subprocess.run([sys.executable, "-B", __file__, *map(str, args)], timeout=60, cwd=ROOT).returncode

    with ThreadPoolExecutor(max_workers=4) as pool:
        return list(pool.map(run, commands))


class Storage(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.url = cluster.database()

    def test_power_loss(self):
        cases = [(cluster.database(), stop) for stop in range(10)]
        for (url, stop), code in zip(cases, aborted(cases)):
            with self.subTest(stop=stop):
                self.assertEqual(code, 7)
                previous = None
                for _ in range(2):
                    db = Database(url)
                    try:
                        state, rhythm, tracks, seen, outcome = db.open(BINDING, CONFIG, NOW + 43200)
                        self.assertEqual(bool(seen), stop > 0)
                        history = state["conversation_history"]
                        self.assertEqual(len(history), 2 if stop >= 5 else 0)
                        if history:
                            self.assertEqual(history[-1]["content"], "好。嗯。" if stop == 9 else "好。")
                        self.assertEqual(outcome, "none" if not stop else "ok" if stop == 9
                                         else "partial" if stop >= 5 else "failed")
                        if stop >= 3:
                            estimate = appraise({**state, "user_input": "嗨",
                                                 "affect": self.initial}, appraiser(), NOW)
                            ratio = 1 if stop == 9 else partial_ratio("好。" if history else "",
                                                                    estimate["expression"].sentences[0])
                            self.assertEqual(state["affect"], vent(estimate["affect"], ratio))
                            self.assertEqual(overflow(advance(state["affect"], NOW + 180)), 0)
                        current = state, rhythm, tracks, outcome
                        if previous:
                            self.assertEqual(previous, current)
                        previous = current
                    finally:
                        db._close()

    def test_promise_at_most_once(self):
        """V6：計時中、寫台詞中、送件前、送件後未收到回執各中止一次再重開。"""
        totals = dict(timing=1, generating=1, before=0, after=1)
        cases = [(self.root / stop, cluster.database(), stop) for stop in totals]
        for folder, *_ in cases:
            folder.mkdir()
        for (folder, url, stop), code in zip(cases, aborted(cases)):
            total = totals[stop]
            with self.subTest(stop=stop):
                self.assertEqual(code, 7)
                for _ in range(2):
                    session = asyncio.run(keep_promise(folder, url))
                    self.assertEqual(session.line.promises, ())
                sent = folder / "sent"
                lines = sent.read_text(encoding="utf8").splitlines() if sent.exists() else []
                self.assertEqual(lines, ["-# 10 分鐘後 · 書早就闔上了|十分鐘到了，起來。"] * total)

    def test_snapshot_without_line(self):
        db = Database(self.url)
        state, rhythm, tracks, *_ = db.open(BINDING, CONFIG, NOW)
        old = json.loads(snapshot(state, rhythm, tracks))
        del old["line"]
        db.commit(json.dumps(old), NOW)
        db._close()
        db.open(BINDING, CONFIG, NOW)
        self.assertEqual(db.line, line.Line())
        db._close()

    def test_old_line_ends_after_loading(self):
        """V10：2026-12-31 的舊快照（已說 18 拍、還剩 3 拍）讀得進來，之後不再說舊的拍。"""
        db = Database(self.url)
        state, rhythm, tracks, *_ = db.open(BINDING, CONFIG, NOW)
        beats = tuple(line.Beat(NOW + after, "看書") for after in (900, 1800, 2700))
        story = line.Line(since=NOW, shown=NOW, step=18, turns=9, planned=True, asked=True, beats=beats)
        old = json.loads(snapshot(state, rhythm, tracks, story))
        del old["line"]["dropped"]
        db.commit(json.dumps(old), NOW)
        db._close()
        db.open(BINDING, CONFIG, NOW)
        self.assertEqual(db.line, story)
        ended, reason = line.tidy(db.line, NOW + 1, (23, 7), skip=True)
        self.assertEqual((line.upcoming(ended), line.pending(ended), reason), (None, None, "舊的安排結束"))
        db._close()

    def test_reply_cut_off_drops_planned_beats(self):
        db = Database(self.url)
        state, rhythm, tracks, *_ = db.open(BINDING, CONFIG, NOW)
        promise = line.Promise("叫醒", QUOTE, NOW, NOW + 600)
        story = line.Line(since=NOW, beats=(line.Beat(NOW + 45, "看書"),), promises=(promise,))
        db.commit(snapshot(state, rhythm, tracks, story), NOW)
        db.receive("1", NOW + 5, "嗨")
        db._close()
        db.open(BINDING, CONFIG, NOW + 10)
        self.assertEqual((db.line.since, db.line.beats, db.line.promises), (None, (), (promise,)))
        db._close()

    @property
    def initial(self):
        from agent.graph import new_state
        return new_state(CONFIG, NOW)["affect"]

    def test_context_retention_binding_reset_and_lock(self):
        db = Database(self.url)
        state, rhythm, tracks, *_ = db.open(BINDING, CONFIG, NOW)
        saved = snapshot(state, rhythm, tracks)
        for i in range(25):
            turn = db.receive(str(i), NOW, f"本人{i}")
            db.before(turn, "reply", NOW, 0, str(i),
                      dict(state, expression=type("E", (), {"sentences": (1, 2)}), response_outcome="ok"))
            db.commit(saved, NOW, turn=turn, last=(0, Receipt(str(100+i), "嗯。", NOW)),
                      generation="ok", delivery="ok", outcome="ok")
        with self.assertRaises(psycopg.errors.UniqueViolation):
            db.receive("1", NOW, "重複")
        db._close()
        with self.assertRaises(ValueError):
            db.open((11, 88, 33), CONFIG, NOW)
        db._close()
        state, *_, seen, outcome = db.open(BINDING, CONFIG, NOW + 43200)
        self.assertEqual(len(state["conversation_history"]), 40)
        self.assertEqual(state["conversation_history"][0]["content"], "本人5")
        self.assertEqual(len(seen), 25)
        self.assertEqual(db.db.execute("SELECT count(*) AS n FROM chat").fetchone()["n"], 50)
        db.commit(saved, NOW + 31*86400)
        self.assertEqual(db.db.execute("SELECT count(*) AS n FROM chat").fetchone()["n"], 40)
        db.db.execute("SET lock_timeout='100ms'")
        with psycopg.connect(self.url) as block:
            block.execute("LOCK TABLE seen IN ACCESS EXCLUSIVE MODE")
            with self.assertRaises(psycopg.errors.LockNotAvailable):
                db.receive("locked", NOW, "失敗")
        db.commit(saved, NOW, reset=True)
        self.assertFalse(db._history())
        self.assertEqual(db.db.execute("SELECT count(*) AS n FROM chat").fetchone()["n"], 40)
        db._close()

    def test_unconfirmed_contact_and_exactly_one_settlement(self):
        db = Database(self.url)
        state, rhythm, tracks, *_ = db.open(BINDING, CONFIG, NOW)
        for sent in (False, True):
            turn = db.before(None, "life.contact_due", NOW, 0, str(sent), {"response_outcome":"ok"})
            if sent:
                saved = snapshot(state, replace(rhythm, unanswered=1), tracks)
                db.commit(saved, NOW, turn=turn, last=(0, Receipt("100", "你好。", NOW)),
                          generation="ok", delivery="ok", outcome="ok")
                with self.assertRaises(ValueError):
                    db.commit(saved, NOW, turn=turn, outcome="ok")
            for _ in range(2):
                db._close()
                state, rhythm, tracks, *_ = db.open(BINDING, CONFIG, NOW)
                self.assertEqual(rhythm.unanswered, int(sent))
                self.assertEqual(len(state["conversation_history"]), int(sent))
        db._close()

    def test_rotation_and_secrets(self):
        log = self.root / "discord.log"
        for day in (0, 1, 8):
            audit = Audit(log, lambda day=day: NOW + day*86400)
            token = logger.error_sink.set(lambda kind, audit=audit: audit("error", error=kind))
            try:
                with patch.object(logger, "ERROR_LOG", self.root / "error.log"):
                    logger.log_error("response", "test", ValueError("fake-key"))
                audit("turn", token="fake-token", content="private-marker")
            finally:
                logger.error_sink.reset(token)
                audit.close()
            self.assertEqual(json.loads(log.read_text().splitlines()[0])["error"], "ValueError")
        self.assertEqual(list(self.root.iterdir()), [log])
        self.assertNotRegex(log.read_text(), "fake|private-marker")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[2].isdecimal():
        crash(sys.argv[1], int(sys.argv[2]))
    elif len(sys.argv) == 4 and Path(sys.argv[1]).is_dir():
        asyncio.run(keep_promise(Path(sys.argv[1]), sys.argv[2], sys.argv[3], first=True))
    else:
        unittest.main()
