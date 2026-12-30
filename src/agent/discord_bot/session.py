"""沿用 Session 的角色規則，所有對外可見狀態都經同一個 Loop 提交。"""
import asyncio
import time
from dataclasses import replace

from agent.events import line
from agent.graph import build_graph
from agent.runtime.loop import Session

from .database import snapshot
from .sender import nonce, split


def elapsed(start):
    return (time.monotonic() - start) * 1000


class BotSession(Session):
    def __init__(self, config, restored, db, sender, audit, *, appraiser=None, provider=None,
                 warm=True, **options):
        state, rhythm, tracks, consent, seen, outcome = restored
        self.db, self.sender, self.audit = db, sender, audit
        self.consent, self.seen, self.outcome = consent, seen, outcome
        self.warm = warm
        self.online = False
        self.paused = db.paused
        self.fatal = False
        self.cancel = asyncio.Event()
        self.revoked = False
        self.settlement = {}
        self.clear_pending = False
        super().__init__(config, state, None, None, None, restored=(rhythm, tracks, db.line),
                         send_line=self.proactive, output=lambda _: None, **options)
        self.graph = build_graph(config, appraiser=appraiser, clock=self.clock, provider=provider,
                                 deliver=self.delivery)

    def record(self, reason):
        super().record(reason)
        self.audit("decision", reason=reason)

    def allowed(self):
        return (self.online and self.dialogue.connected and self.consent == "on"
                and not self.revoked and not self.paused and not self.cancel.is_set())

    def delay(self):
        if not self.dialogue.connected or self.consent == "off":
            self.explain(self.clock())
            return None
        return super().delay()

    def speakable(self):
        return self.allowed()

    def upcoming(self, now):
        return super().upcoming(now) if self.allowed() else None

    def planning_at(self):
        if self.allowed():
            return super().planning_at()
        # 停用時不安排開口，只在原話快放不下時整理追蹤，每輪最多一次。
        crowded = len(self.hook.pending) >= 15 and self.tried != self.turn
        return self.clock() if crowded else None

    def idle(self, now):
        if self.consent == "off":
            return "尚未同意"
        if self.revoked or self.consent != "on":
            return "上次未正常關閉" if self.db.unclean else "主動功能已停用"
        if self.paused:
            return "送達結果不明"
        if not self.online or not self.dialogue.connected:
            return "離線"
        # 新訊息或重連正在處理，還不是停用。
        return self.muted if self.cancel.is_set() else super().idle(now)

    def reopen(self):
        """重新啟用後，本段對話還在就立刻重新編排。"""
        self.db.unclean = False
        self.line = line.reopen(self.line, self.clock())

    async def prepare(self):
        previous, prepared = self.hook.calls, self.ready
        try:
            await super().prepare()
        finally:
            if self.hook.calls != previous:
                # 整理完成後，生成仍可被新文字取消。下一筆交易須先清掉舊批次。
                if not self.hook.pending:
                    self.clear_pending = True
                self.audit("model", attempts=1, purpose="organize")
        if prepared is None and self.ready and self.ready[1]:
            self.audit("model", attempts=self.ready[1].get("llm_attempts", 1), purpose="proactive")

    def check_line(self):
        self.audit("due", due_ms=(self.clock() - self.target[1])*1000)
        return super().check_line()

    async def commit(self, **changes):
        started = time.monotonic()
        expired = await self.db.call(self.db.commit, snapshot(self.state, self.life, self.tracks, self.line),
                           self.consent, self.clock(), paused=self.paused, organized=self.clear_pending,
                           limit=self.config.max_history_turns, **changes)
        self.clear_pending = False
        for message in expired:
            self.seen.pop(message, None)
        self.audit("commit", turn=changes.get("turn"), storage_ms=elapsed(started))
        self.dirty_history = False

    async def flush(self):
        await self.commit(**self.settlement)
        if self.settlement:
            self.outcome = self.settlement["outcome"]
            self.audit("settled", **{k: self.settlement[k] for k in
                                      ("turn", "generation", "delivery", "outcome")})
            self.settlement = {}

    async def save_turn(self):
        await self.flush()

    def receipt_time(self):
        last = self.settlement.get("last")
        return last[1].at if last else None

    async def respond(self, item):
        self.paused = False
        started = time.monotonic()
        turn = await self.db.call(self.db.receive, item.id, item.at, item.text)
        self.settlement = dict(turn=turn, generation="failed", outcome="failed", delivery="none")
        self.audit("received", turn=turn, queue_ms=(started-item.start)*1000, storage_ms=elapsed(started))
        self.incoming_time = item.at
        await self.say(item.text, received=item.at)
        self.audit("completed", turn=turn, total_ms=elapsed(item.start),
                   affect=self.state["affect"].now)

    async def invoke(self, request, text):
        self.generating = time.monotonic()
        return await self.graph.ainvoke({**request, "user_input": text})

    async def delivery(self, candidate):
        self.audit("model", turn=self.settlement["turn"], purpose="reply",
                   attempts=candidate["llm_attempts"], generate_ms=elapsed(self.generating),
                   temperature=candidate["temperature"], appraisal_ms=candidate["appraisal_ms"],
                   degraded=bool(candidate["appraisal_error"]), deltas=candidate["affect_deltas"],
                   first_ms=candidate.get("ttfb_ms"))
        return await self.transmit("reply", candidate, [])

    async def proactive(self, name, result, items, note, plain):
        if len(list(split(f"-# {note}\n" + result["response"]))) != 1:
            return "", "台詞長度不符"
        self.settlement = dict(turn=None)
        self.audit("narration", plain_note=plain)
        text, _ = await self.transmit(name, result, items, note)
        return text, self.settlement["delivery"]

    def check_error(self, reason):
        if reason == "unknown":
            self.paused = True
        if reason in ("forbidden", "unauthorized"):
            self.revoked = True
            if self.consent == "on":
                self.consent = "quiet"
            self.fatal = reason == "unauthorized"
        if reason != "ok":
            self.audit("transport", reason=reason)

    async def transmit(self, kind, candidate, items, note=""):
        proactive = kind != "reply"
        cancel = self.cancel if proactive else asyncio.Event()

        def valid():
            if not proactive:
                return self.online
            return (self.allowed() and not self.dialogue.busy and
                    not self.objection(kind, candidate, items, self.clock()))

        pieces = list(split(candidate["response"]))
        text, code = "", "none"
        generation = candidate["response_outcome"]
        # check_line 已從 self.line 扣掉這次開口，和送件紀錄同一筆交易存好才送。
        saved = snapshot(self.state, self.life, self.tracks, self.line) if proactive else None
        started = time.monotonic()
        # 每段依賴前一段回執已提交。最末回執留待與狀態同一筆交易。
        for seq, piece in enumerate(pieces):
            key = nonce()
            turn = await self.db.call(self.db.before, self.settlement["turn"], kind, self.clock(),
                                      seq, key, candidate, items[0]["said_at"] if items else None,
                                      saved)
            self.settlement["turn"] = turn
            shown = f"-# {note}\n{piece}" if note else piece
            receipt, code = await self.sender.send(shown, key, valid, cancel)
            if receipt and note:
                # 旁白只給人看。平台內容和送出的一致，才把台詞本身寫進回執。
                if receipt.content.strip() == shown.strip():
                    receipt = replace(receipt, content=piece)
                else:
                    receipt, code = None, "unknown"
            if not receipt:
                self.check_error(code)
                break
            if not proactive and seq == 0:
                platform_at = ((int(receipt.message) >> 22) + 1420070400000)
                self.audit("first_receipt", turn=turn, platform_ms=platform_at-self.incoming_time*1000)
            text += receipt.content
            if seq == len(pieces) - 1:
                self.settlement["last"] = (seq, receipt)
            else:
                await self.db.call(self.db.receipt, turn, seq, receipt)
        complete = code == "ok"
        outcome = generation if complete else "partial" if text else "failed"
        self.settlement.update(generation=generation, delivery=code, outcome=outcome)
        self.audit("sent", turn=self.settlement["turn"], delivery_ms=elapsed(started), delivery=code)
        return text, complete

    async def notice(self, text):
        # 系統說明與分頁不進角色歷史。
        for page in split("【系統】" + text):
            receipt, reason = await self.sender.send(page, nonce(), lambda: self.online, asyncio.Event())
            if not receipt:
                self.check_error(reason)
                if self.revoked or self.paused:
                    await self.commit()
                return False
        return True
