import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from fixtures import ROOT, appraiser

from agent import logger
from agent.affect.engine import advance, overflow, vent
from agent.config import AgentConfig
from agent.discord_bot.audit import Audit
from agent.discord_bot.database import Database, Receipt, erase, snapshot
from agent.nodes.appraise import appraise
from agent.nodes.writeback import partial_ratio

NOW = 1800000000
BINDING = (11, 22, 33)
CONFIG = AgentConfig(backend="mock")


def crash(path, stop):
    """每個交易的 commit 前後直接中止子行程，包含真實的 rollback journal。"""
    db = Database(path)
    state, life, tracks, *_ = db.open(BINDING, CONFIG, NOW)
    candidate = {**state, **appraise({**state, "user_input": "嗨"}, appraiser(), NOW),
                 "response_outcome": "ok"}
    count = 0

    def before_commit(sql):
        if sql == "COMMIT" and count == stop:
            os._exit(7)

    db.db.set_trace_callback(before_commit)
    turn = None
    for action in (
        lambda turn: db.receive("1", NOW, "嗨"),
        lambda turn: db.before(turn, "reply", NOW, 0, "a", candidate),
        lambda turn: db.receipt(turn, 0, Receipt("2", "好。", NOW)),
        lambda turn: db.before(turn, "reply", NOW, 1, "b", candidate),
        lambda turn: db.commit(snapshot({**candidate, "affect": vent(candidate["affect"], 1)}, life, tracks),
                          "on", NOW, turn=turn, last=(1, Receipt("3", "嗯。", NOW)),
                          generation="ok", delivery="ok", outcome="ok"),
    ):
        result = action(turn)
        if not count:
            turn = result
        if count + 1 == stop:
            os._exit(7)
        count += 2


class Storage(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "chat.sqlite3"

    def test_power_loss(self):
        for stop in range(10):
            with self.subTest(stop=stop):
                path = self.root / str(stop)
                result = subprocess.run([sys.executable, "-B", __file__, str(path), str(stop)],
                                        timeout=30, cwd=ROOT)
                self.assertEqual(result.returncode, 7)
                previous = None
                for _ in range(2):
                    db = Database(path)
                    try:
                        state, rhythm, tracks, consent, seen, outcome = db.open(BINDING, CONFIG, NOW + 43200)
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
                        self.assertNotEqual(consent, "on")
                        current = state, rhythm, tracks, outcome
                        if previous:
                            self.assertEqual(previous, current)
                        previous = current
                    finally:
                        db._close(False)

    @property
    def initial(self):
        from agent.graph import new_state
        return new_state(CONFIG, NOW)["affect"]

    def test_context_retention_binding_reset_and_lock(self):
        db = Database(self.path)
        state, rhythm, tracks, *_ = db.open(BINDING, CONFIG, NOW)
        saved = snapshot(state, rhythm, tracks)
        for i in range(25):
            turn = db.receive(str(i), NOW, f"本人{i}")
            db.before(turn, "reply", NOW, 0, str(i),
                      dict(state, expression=type("E", (), {"sentences": (1, 2)}), response_outcome="ok"))
            db.commit(saved, "on", NOW, turn=turn, last=(0, Receipt(str(100+i), "嗯。", NOW)),
                      generation="ok", delivery="ok", outcome="ok")
        with self.assertRaises(sqlite3.IntegrityError):
            db.receive("1", NOW, "重複")
        db._close(True)
        with self.assertRaises(ValueError):
            db.open((11, 88, 33), CONFIG, NOW)
        db._close(False)
        state, *_, consent, seen, outcome = db.open(BINDING, CONFIG, NOW + 43200)
        self.assertEqual(consent, "on")
        self.assertEqual(len(state["conversation_history"]), 40)
        self.assertEqual(state["conversation_history"][0]["content"], "本人5")
        self.assertEqual(len(seen), 25)
        self.assertEqual(db.db.execute("SELECT count(*) FROM chat").fetchone()[0], 50)
        db.commit(saved, "quiet", NOW + 31*86400)
        self.assertEqual(db.db.execute("SELECT count(*) FROM chat").fetchone()[0], 40)
        block = sqlite3.connect(self.path)
        try:
            block.execute("BEGIN IMMEDIATE")
            with self.assertRaises(sqlite3.OperationalError):
                db.receive("locked", NOW, "失敗")
        finally:
            block.close()
        db.commit(saved, "on", NOW, reset=True)
        self.assertFalse(db._history())
        self.assertEqual(db.db.execute("SELECT count(*) FROM chat").fetchone()[0], 40)
        db._close(False)
        self.assertEqual(db.open(BINDING, CONFIG, NOW)[3], "quiet")
        db._close(True)

    def test_unconfirmed_contact_and_exactly_one_settlement(self):
        db = Database(self.path)
        state, rhythm, tracks, *_ = db.open(BINDING, CONFIG, NOW)
        for sent in (False, True):
            turn = db.before(None, "life.contact_due", NOW, 0, str(sent), {"response_outcome":"ok"})
            if sent:
                saved = snapshot(state, replace(rhythm, unanswered=1), tracks)
                db.commit(saved, "on", NOW, turn=turn, last=(0, Receipt("100", "你好。", NOW)),
                          generation="ok", delivery="ok", outcome="ok")
                with self.assertRaises(ValueError):
                    db.commit(saved, "on", NOW, turn=turn, outcome="ok")
            for _ in range(2):
                db._close(False)
                state, rhythm, tracks, *_ = db.open(BINDING, CONFIG, NOW)
                self.assertEqual(rhythm.unanswered, int(sent))
                self.assertEqual(len(state["conversation_history"]), int(sent))
        db._close(True)

    def test_rotation_secrets_and_erasure(self):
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
        for ext in ("", "-journal", "-wal", "-shm"):
            Path(str(self.path) + ext).touch()
        erase(self.path, log)
        self.assertEqual(list(self.root.iterdir()), [])
        db = Database(self.path)
        try:
            state, rhythm, tracks, consent, seen, last = db.open(BINDING, CONFIG, NOW)
            self.assertEqual((state["conversation_history"], tracks, consent, seen, last),
                             ([], [], "off", {}, "none"))
        finally:
            db._close(True)


if __name__ == "__main__":
    if len(sys.argv) == 3:
        crash(Path(sys.argv[1]), int(sys.argv[2]))
    else:
        unittest.main()
