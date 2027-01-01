"""單一寫入者。交易內不碰模型或網路，只有已確認的回執可重建歷史。"""
import asyncio
import json
import random
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from functools import partial

from psycopg.rows import dict_row

from agent import affect_store, history_store, postgres
from agent.affect.engine import vent
from agent.events import life, line
from agent.graph import new_state
from agent.nodes.writeback import partial_ratio
from agent.runtime.store import parse_life, parse_line, parse_tracks


@dataclass(frozen=True)
class Receipt:
    message: str
    content: str
    at: float


@dataclass(frozen=True)
class Changes:
    """一筆交易要一起寫的安排變動。每筆安排是 (事件名稱, 內容)。"""

    planned: tuple = ()  # 目前所有還沒說的安排
    ended: tuple = ()  # (事件名稱, 內容, 原因)，原因空字串是說出口了
    plans: tuple = ()  # (時刻, 編排的分數、原始輸出與原因)


def describe(item):
    """一筆安排的到期時刻與存進 detail 的內容。"""
    if isinstance(item, line.Beat):
        return item.due, dict(do=item.do, note=item.note, slot=item.slot)
    if isinstance(item, line.Promise):
        return item.due, dict(do=item.what, note=item.note, quote=item.quote, said_at=item.said_at)
    return item, {}


def restore(row):
    """describe 的反向。"""
    kind, due, info = row["kind"], row["due"], row["detail"]
    if kind == "life.silence_due":
        return kind, line.Beat(due, info["do"], info["note"], info["slot"])
    if kind == "life.promise_due":
        return kind, line.Promise(info["do"], info["quote"], info["said_at"], due, info["note"])
    return kind, due


def arranged(story, rhythm, entries):
    """以資料庫裡還沒說的安排為準，放回情境線與作息。"""
    found = {name: [] for name in ("life.silence_due", "life.promise_due", "life.contact_due")}
    for name, item in entries:
        found[name].append(item)
    beats, promises, contact = found.values()
    return (replace(story, beats=tuple(beats), promises=tuple(promises)),
            replace(rhythm, contact=contact[0] if contact else None))


def feelings(state):
    return dict(version=1, **asdict(state["affect"]), levels=state["affect_levels"])


def storable(value):
    """PostgreSQL 不收 NUL 與落單的代理字元，留著會讓整筆交易失敗、服務停止。"""
    if isinstance(value, str):
        return value.replace("\0", "").encode("utf-8", "replace").decode("utf-8")
    if isinstance(value, dict):
        return {key: storable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [storable(item) for item in value]
    return value


def snapshot(state, rhythm, tracks, story=None):
    """情緒、作息、追蹤與目前情境。還沒說的安排在 actions，不重複存。"""
    life, story = asdict(rhythm), asdict(story or line.Line())
    for data, keys in ((life, ("contact",)), (story, ("beats", "promises"))):
        for key in keys:
            del data[key]
    return json.dumps(storable(dict(affect=feelings(state), life=life, tracks=tracks, line=story)))


def parse_affect(data):
    affect, levels = affect_store._parse(json.dumps(data))
    if type(data["can_vent"]) is not bool:
        raise ValueError("invalid affect")
    return replace(affect, can_vent=data["can_vent"]), levels


class Database:
    def __init__(self, url):
        self.url = url
        self.db = None
        # 還沒說的安排對應的列，以及正在送出的那一列。
        self.rows, self.sending = {}, None
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="discord-db")

    async def call(self, fn, *args, **kwargs):
        # 只有 Loop 依序提交，等交易成功才處理下一件。
        return await asyncio.get_running_loop().run_in_executor(
            self.worker, partial(fn, *args, **kwargs)
        )

    async def close(self):
        try:
            await self.call(self._close)
        finally:
            await asyncio.to_thread(self.worker.shutdown)

    def _close(self):
        if self.db is not None:
            self.db.close()
            self.db = None

    def connect(self):
        """登入 Discord 前先確認資料庫可用、沒有別的寫入者、結構版本相符。"""
        # 斷線不重連：提交結果可能不明，結束後由下次啟動從已提交的事實復原。
        self.db = postgres.connect(self.url, autocommit=True, row_factory=dict_row)
        postgres.lock(self.db)
        # 遷移也要這把鎖，取得後版本就不會再變。
        expected, found = postgres.head(), postgres.version(self.db)
        if found != expected:
            raise ValueError(f"database version {found}, expected {expected}")

    def open(self, binding, config, now):
        if self.db is None:
            self.connect()
        db = self.db
        key = json.dumps(binding)
        state = new_state(config, now)
        with db.transaction():
            if db.execute("""SELECT NOT EXISTS (SELECT FROM profile) AND NOT EXISTS (SELECT FROM turns)
                             AS fresh""").fetchone()["fresh"]:
                db.execute("INSERT INTO profile(id,paused,binding,snapshot) VALUES(1,false,%s,%s)",
                           (key, snapshot(state, life.Life(), [])))
            row = db.execute("SELECT * FROM profile WHERE id=1").fetchone()
            if not row or row["binding"] != key:
                raise ValueError("binding")
            data = row["snapshot"]
            state["affect"], state["affect_levels"] = parse_affect(data["affect"])
            # 還沒說的安排以 actions 為準，不看舊快照裡的。舊快照沒有情境線，當成還沒開始。
            rhythm, tracks = parse_life({**data["life"], "contact": None}), parse_tracks(data)
            self.line = (parse_line({**data["line"], "beats": [], "promises": []})
                         if "line" in data else line.Line())
            self.paused = row["paused"]
            # 送出途中中止的，結果不明，不重送。
            db.execute("UPDATE actions SET status='dropped',reason='結果不明',ended_at=%s WHERE status='sending'",
                       (now,))
            for unfinished in db.execute("SELECT * FROM turns WHERE outcome IS NULL").fetchall():
                rhythm = self._recover(unfinished, state, rhythm, config, now)
            self._load()
            if rhythm.contact is not None:
                self._sync(now, Changes([*self.rows, ("life.contact_due", rhythm.contact)]))
            self.line, rhythm = arranged(self.line, rhythm, self.rows)
            self._trim(config.max_history_turns)
            state["conversation_history"] = self._history()
            db.execute("UPDATE profile SET snapshot=%s", (snapshot(state, rhythm, tracks, self.line),))
            seen = {row["message"]: row["at"] for row in db.execute("SELECT message,at FROM seen")}
            last = db.execute("SELECT outcome FROM turns ORDER BY id DESC LIMIT 1").fetchone()
        return state, rhythm, tracks, seen, last["outcome"] if last else "none"

    def _load(self):
        self.rows = {restore(row): row["id"] for row in self.db.execute(
            "SELECT * FROM actions WHERE status='pending' ORDER BY due,id")}
        self.sending = None

    def _sync(self, now, changes, sent=None, sent_at=None):
        """把安排的變動寫進 actions。sent 是說出口的那一輪；沒說出口的都要有原因，空白由資料庫擋下。"""
        db, rows = self.db, dict(self.rows)
        turn = db.execute("SELECT max(id) AS id FROM turns").fetchone()["id"]

        def insert(entry):
            due, info = describe(entry[1])
            return db.execute("INSERT INTO actions(turn,kind,at,due,detail) VALUES(%s,%s,%s,%s,%s) RETURNING id",
                              (turn, entry[0], now, due, json.dumps(storable(info)))).fetchone()["id"]

        def drop(action, reason):
            db.execute("UPDATE actions SET status='dropped',reason=%s,ended_at=%s WHERE id=%s", (reason, now, action))

        for at, data in changes.plans:
            db.execute("INSERT INTO events(at,event,turn,data) VALUES(%s,'plan',%s,%s)",
                       (at, turn, json.dumps(storable(data))))
        for *entry, reason in changes.ended:
            # 排好還沒存檔就取消的，也留一列。
            action = rows.pop(tuple(entry), None) or insert(entry)
            if reason:
                drop(action, reason)
            else:
                db.execute("UPDATE actions SET status='sent',sent=%s,ended_at=%s WHERE id=%s", (sent, sent_at, action))
        for entry in changes.planned:
            if entry not in rows:
                rows[entry] = insert(entry)
        for entry, action in rows.items():
            if entry not in changes.planned:
                drop(action, None)
            elif action == self.sending:
                # 確定沒送出，照原時間再等。
                db.execute("UPDATE actions SET status='pending' WHERE id=%s", (action,))
        self._load()

    def _recover(self, row, state, rhythm, config, now):
        # 最後一次成功回執和整輪必定一起提交，未結輪只能有前綴。
        turn, kind = row["id"], row["kind"]
        parts = self.db.execute("SELECT * FROM parts WHERE turn=%s ORDER BY seq", (turn,)).fetchall()
        text = "".join(p["content"] or "" for p in parts)
        result = "unknown" if parts and not parts[-1]["message"] else "interrupted"
        self.db.execute("UPDATE turns SET outcome=%s,delivery=%s,visible=%s,recovery=NULL WHERE id=%s",
                        ("partial" if text else "failed", result, bool(text), turn))
        if kind == "reply":
            self.line = line.heard(self.line, row["at"])
        if kind in ("reply", "life.contact_due"):
            # 正常情況收訊或送件前就改好了，這裡只處理舊版程式中止時留下的。
            self.db.execute("""UPDATE actions SET status='dropped',reason=%s,ended_at=%s
                WHERE status='pending' AND (kind='life.contact_due' OR (kind='life.silence_due' AND %s))""",
                ("你開口了" if kind == "reply" else "結果不明", now, kind == "reply"))
        if kind == "reply" and row["recovery"]:
            info = row["recovery"]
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
            parts = self.db.execute("SELECT content,at FROM parts WHERE turn=%s AND message IS NOT NULL ORDER BY seq",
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

    def receive(self, message, at, content, now=None, saved=None, changes=None):
        """收訊與取消還沒說的安排在同一筆交易。"""
        with self.db.transaction():
            if changes is not None:
                self._sync(now, changes)
                self.db.execute("UPDATE profile SET snapshot=%s", (saved,))
            self.db.execute("INSERT INTO seen(message,at) VALUES(%s,%s)", (message, at))
            return self.db.execute("""INSERT INTO turns(kind,at,message,content)
                VALUES('reply',%s,%s,%s) RETURNING id""", (at, message, storable(content))).fetchone()["id"]

    def before(self, turn, kind, at, seq, nonce, candidate, track=None, saved=None, action=None, changes=None):
        """送件前記錄。action 是這次要說的安排，先標成送出中，中斷後不會再說同一筆。"""
        db = self.db
        with db.transaction():
            if action is not None:
                db.execute("UPDATE profile SET snapshot=%s", (saved,))
                self._sync(at, changes)
                self.sending = self.rows[action]
                db.execute("UPDATE actions SET status='sending' WHERE id=%s", (self.sending,))
            if turn is None:
                turn = db.execute("INSERT INTO turns(kind,at) VALUES(%s,%s) RETURNING id",
                                  (kind, at)).fetchone()["id"]
            info = dict(track=track)
            if kind == "reply":
                info.update(affect=feelings(candidate), minimum=candidate["expression"].sentences[0])
            db.execute("UPDATE turns SET generation=%s,recovery=%s WHERE id=%s",
                       (candidate["response_outcome"], json.dumps(info), turn))
            db.execute("INSERT INTO parts(turn,seq,nonce) VALUES(%s,%s,%s)", (turn, seq, nonce))
            return turn

    def receipt(self, turn, seq, receipt):
        with self.db.transaction():
            self._receipt(turn, seq, receipt)

    def _receipt(self, turn, seq, receipt):
        changed = self.db.execute(
            "UPDATE parts SET message=%s,content=%s,at=%s WHERE turn=%s AND seq=%s AND message IS NULL",
            (receipt.message, storable(receipt.content), receipt.at, turn, seq))
        if changed.rowcount != 1:
            raise ValueError("unexpected receipt")

    def _trim(self, limit):
        self.db.execute("""UPDATE turns SET visible=false,pending=false WHERE visible AND id <
            (SELECT id FROM turns WHERE visible AND kind='reply' ORDER BY id DESC LIMIT 1 OFFSET %s)""",
            (limit - 1,))

    def commit(self, saved, now, *, command=None, reset=False, organized=False, paused=False,
               turn=None, last=None, generation=None, delivery=None, outcome=None, limit=20, changes=None):
        """狀態與安排一起提交，回傳還沒說的安排，依到期時刻排序。"""
        db = self.db
        with db.transaction():
            if command:
                db.execute("INSERT INTO seen(message,at) VALUES(%s,%s)", command)
            if reset:
                db.execute("UPDATE turns SET visible=false,pending=false WHERE visible")
            if organized:
                db.execute("UPDATE turns SET pending=false WHERE pending")
            if turn is not None:
                if last:
                    self._receipt(turn, *last)
                changed = db.execute("""UPDATE turns SET generation=%s,delivery=%s,outcome=%s,
                    visible=%s,pending=(kind='reply' AND %s='ok'),recovery=NULL
                    WHERE id=%s AND outcome IS NULL""",
                    (generation, delivery, outcome, outcome != "failed", outcome, turn))
                if changed.rowcount != 1:
                    raise ValueError("duplicate settlement")
                self._trim(limit)
            db.execute("UPDATE profile SET snapshot=%s,paused=%s", (saved, paused))
            if changes is not None:
                self._sync(now, changes, turn, last[1].at if last else None)
            return [*self.rows]
