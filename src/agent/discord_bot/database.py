"""單一寫入者。交易內不碰模型或網路，只有已確認的回執可重建歷史。"""
import asyncio
import json
import random
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from functools import partial

from agent import affect_store, history_store
from agent.affect.engine import vent
from agent.events import life, line
from agent.graph import new_state
from agent.nodes.writeback import partial_ratio
from agent.runtime.store import parse_life, parse_line, parse_tracks

SCHEMA = """
CREATE TABLE profile (
    id INTEGER PRIMARY KEY CHECK(id=1), paused INTEGER NOT NULL, revoked TEXT NOT NULL, binding TEXT NOT NULL, clean INTEGER NOT NULL,
    consent TEXT NOT NULL CHECK(consent IN ('off','on','quiet')), snapshot TEXT NOT NULL
);
CREATE TABLE seen (message TEXT PRIMARY KEY, at REAL NOT NULL);
CREATE TABLE turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, at REAL NOT NULL,
    message TEXT UNIQUE, content TEXT, generation TEXT, delivery TEXT, outcome TEXT,
    visible INTEGER NOT NULL DEFAULT 0, pending INTEGER NOT NULL DEFAULT 0, recovery TEXT
);
CREATE TABLE parts (
    turn INTEGER REFERENCES turns ON DELETE CASCADE, seq INTEGER, nonce TEXT UNIQUE,
    message TEXT UNIQUE, content TEXT, at REAL, PRIMARY KEY(turn,seq)
);
CREATE VIEW chat AS
    SELECT id AS turn, at, 'in' AS direction, message, kind, content, outcome, delivery
      FROM turns WHERE message IS NOT NULL
    UNION ALL
    SELECT turn, p.at, 'out', p.message, kind, p.content, outcome, delivery
      FROM parts p JOIN turns t ON t.id=p.turn WHERE p.message IS NOT NULL;
"""


@dataclass(frozen=True)
class Receipt:
    message: str
    content: str
    at: float


def feelings(state):
    return dict(version=1, **asdict(state["affect"]), levels=state["affect_levels"])


def snapshot(state, rhythm, tracks, story=None):
    return json.dumps(dict(affect=feelings(state), life=asdict(rhythm), tracks=tracks,
                           line=asdict(story or line.Line())))


def parse_affect(data):
    affect, levels = affect_store._parse(json.dumps(data))
    if type(data["can_vent"]) is not bool:
        raise ValueError("invalid affect")
    return replace(affect, can_vent=data["can_vent"]), levels


class Database:
    def __init__(self, path):
        self.path = path
        self.db = None
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="discord-db")

    async def call(self, fn, *args, **kwargs):
        # 只有 Loop 依序提交，等交易成功才處理下一件。
        return await asyncio.get_running_loop().run_in_executor(
            self.worker, partial(fn, *args, **kwargs)
        )

    async def close(self, clean=False):
        try:
            await self.call(self._close, clean)
        finally:
            await asyncio.to_thread(self.worker.shutdown)

    def _close(self, clean):
        if self.db is not None:
            try:
                if clean:
                    with self.db:
                        self.db.execute("UPDATE profile SET clean=1")
            finally:
                self.db.close()
                self.db = None

    def open(self, binding, config, now):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fresh = not self.path.exists()
        self.db = db = sqlite3.connect(self.path, timeout=1)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA synchronous=FULL")
        if db.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
            raise ValueError("unexpected journal mode")
        key = json.dumps(binding)
        state = new_state(config, now)
        with db:
            if fresh:
                db.executescript("BEGIN IMMEDIATE;" + SCHEMA)
                db.execute("INSERT INTO profile VALUES(1,0,'0',?,1,'off',?)",
                           (key, snapshot(state, life.Life(), [])))
            else:
                db.execute("BEGIN IMMEDIATE")
                if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise ValueError("integrity")
            row = db.execute("SELECT * FROM profile WHERE id=1").fetchone()
            if not row or row["binding"] != key:
                raise ValueError("binding")
            data = json.loads(row["snapshot"])
            state["affect"], state["affect_levels"] = parse_affect(data["affect"])
            rhythm, tracks = parse_life(data["life"]), parse_tracks(data)
            # 舊快照沒有情境線，當成還沒開始。
            self.line = parse_line(data["line"]) if "line" in data else line.Line()
            consent = row["consent"]
            self.paused = bool(row["paused"])
            self.revocation = int(row["revoked"])
            self.unclean = not row["clean"] and consent == "on"
            if self.unclean:
                consent = "quiet"
            for unfinished in db.execute("SELECT * FROM turns WHERE outcome IS NULL").fetchall():
                rhythm = self._recover(unfinished, state, rhythm, config)
            self._trim(config.max_history_turns)
            state["conversation_history"] = self._history()
            db.execute("UPDATE profile SET clean=0, consent=?, snapshot=?",
                       (consent, snapshot(state, rhythm, tracks, self.line)))
            self._expire(now)
            seen = dict(db.execute("SELECT message,at FROM seen"))
            last = db.execute("SELECT outcome FROM turns ORDER BY id DESC LIMIT 1").fetchone()
        return state, rhythm, tracks, consent, seen, last[0] if last else "none"

    def _recover(self, row, state, rhythm, config):
        # 最後一次成功回執和整輪必定一起提交，未結輪只能有前綴。
        turn, kind = row["id"], row["kind"]
        parts = self.db.execute("SELECT * FROM parts WHERE turn=? ORDER BY seq", (turn,)).fetchall()
        text = "".join(p["content"] or "" for p in parts)
        result = "unknown" if parts and not parts[-1]["message"] else "interrupted"
        self.db.execute("UPDATE turns SET outcome=?,delivery=?,visible=?,recovery=NULL WHERE id=?",
                        ("partial" if text else "failed", result, bool(text), turn))
        if kind == "reply":
            # 這則訊息進來時還沒重存快照，之前安排的拍一併作廢。
            self.line = line.heard(self.line, row["at"])
        if kind == "reply" and row["recovery"]:
            info = json.loads(row["recovery"])
            affect, levels = parse_affect(info["affect"])
            state["affect"] = vent(affect, partial_ratio(text, info["minimum"]))
            state["affect_levels"] = levels
        if kind in ("reply", "life.contact_due"):
            rhythm = life.schedule(rhythm, row["at"], config.sleep_hour, config.wake_hour,
                                   random, interaction=kind == "reply")
        return rhythm

    def _history(self):
        messages = []
        for row in self.db.execute("SELECT * FROM turns WHERE visible ORDER BY id"):
            parts = self.db.execute("SELECT content,at FROM parts WHERE turn=? AND message IS NOT NULL ORDER BY seq",
                                    (row["id"],)).fetchall()
            if not parts or any(not p["content"] for p in parts):
                raise ValueError("missing receipt")
            reply = dict(role="assistant", content="".join(p["content"] for p in parts))
            if row["kind"] == "reply":
                user = dict(role="user", content=row["content"])
                if row["pending"]:
                    user["pending_at"] = row["at"]
                messages.append(user)
            else:
                reply.update(event=row["kind"], at=parts[-1]["at"])
            messages.append(reply)
        return history_store._parse(json.dumps(dict(version=2, messages=messages)))

    def receive(self, message, at, content):
        with self.db as db:
            db.execute("INSERT INTO seen VALUES(?,?)", (message, at))
            return db.execute("INSERT INTO turns(kind,at,message,content) VALUES('reply',?,?,?)",
                              (at, message, content)).lastrowid

    def before(self, turn, kind, at, seq, nonce, candidate, track=None, saved=None):
        """送件前記錄。saved 是已扣掉這次開口的快照，中斷後不會再說同一筆。"""
        with self.db as db:
            if saved is not None:
                db.execute("UPDATE profile SET snapshot=?", (saved,))
            if turn is None:
                turn = db.execute("INSERT INTO turns(kind,at) VALUES(?,?)", (kind, at)).lastrowid
            info = dict(track=track)
            if kind == "reply":
                info.update(affect=feelings(candidate), minimum=candidate["expression"].sentences[0])
            db.execute("UPDATE turns SET generation=?,recovery=? WHERE id=?",
                       (candidate["response_outcome"], json.dumps(info), turn))
            db.execute("INSERT INTO parts(turn,seq,nonce) VALUES(?,?,?)", (turn, seq, nonce))
            return turn

    def receipt(self, turn, seq, receipt):
        with self.db:
            self._receipt(turn, seq, receipt)

    def _receipt(self, turn, seq, receipt):
        changed = self.db.execute(
            "UPDATE parts SET message=?,content=?,at=? WHERE turn=? AND seq=? AND message IS NULL",
            (receipt.message, receipt.content, receipt.at, turn, seq))
        if changed.rowcount != 1:
            raise ValueError("unexpected receipt")

    def _trim(self, limit):
        self.db.execute("""UPDATE turns SET visible=0,pending=0 WHERE visible AND id <
            (SELECT id FROM turns WHERE visible AND kind='reply' ORDER BY id DESC LIMIT 1 OFFSET ?)""",
            (limit - 1,))

    def _expire(self, now):
        cutoff = now - 30 * 86400
        self.db.execute("DELETE FROM turns WHERE at<? AND NOT visible AND NOT pending AND outcome IS NOT NULL",
                        (cutoff,))
        expired = self.db.execute("""DELETE FROM seen WHERE at<? AND message NOT IN
            (SELECT message FROM turns WHERE visible AND message IS NOT NULL) RETURNING message""",
            (cutoff,))
        return [row[0] for row in expired]

    def commit(self, saved, consent, now, *, command=None, reset=False, organized=False, paused=False, revoked=None,
               turn=None, last=None, generation=None, delivery=None, outcome=None, limit=20):
        with self.db as db:
            if command:
                db.execute("INSERT INTO seen VALUES(?,?)", command)
            if revoked is not None:
                db.execute("UPDATE profile SET revoked=?", (str(revoked),))
            if reset:
                db.execute("UPDATE turns SET visible=0,pending=0 WHERE visible")
            if organized:
                db.execute("UPDATE turns SET pending=0 WHERE pending")
            if turn is not None:
                if last:
                    self._receipt(turn, *last)
                changed = db.execute("""UPDATE turns SET generation=?,delivery=?,outcome=?,
                    visible=?,pending=(kind='reply' AND ?='ok'),recovery=NULL
                    WHERE id=? AND outcome IS NULL""",
                    (generation, delivery, outcome, outcome != "failed", outcome, turn))
                if changed.rowcount != 1:
                    raise ValueError("duplicate settlement")
                self._trim(limit)
            db.execute("UPDATE profile SET snapshot=?,consent=?,paused=?", (saved, consent, paused))
            return self._expire(now)


def erase(path, log):
    """寫入者、日誌都已關閉。僅刪除此服務管理的固定檔案。"""
    for suffix in ("-journal", "-wal", "-shm", ""):
        path.with_name(path.name + suffix).unlink(missing_ok=True)
    log.unlink(missing_ok=True)
    for file in log.parent.glob(log.name + ".[0-9]*"):
        if file.name.removeprefix(log.name + ".").isdigit():
            file.unlink(missing_ok=True)
