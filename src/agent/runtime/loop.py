"""常駐文字對話。由 Loop 單獨寫狀態，主動台詞在到期前備好，只在 deliver 確認後送出。"""

import asyncio
import logging
import random
import time
from collections import deque
from dataclasses import replace
from functools import partial

from agent import affect_store, history_store
from agent.affect.cards import TURN_RULE_RETURN
from agent.affect.engine import advance
from agent.affect.expression import WANTS, express
from agent.events import dialogue, life, line
from agent.events.base import Event
from agent.graph import new_state
from agent.llm.transport import run_background
from agent.nodes.response import generate_response
from agent.tracking.organize import Ask, organize, simple_plan
from agent.tracking.tracks import due, memory, select

from . import store
from .hooks import AfterReply

log = logging.getLogger(__name__)

READ_ONLY = ("hist", "tracks")
# 編排時附上本段最近幾則對話。
TALK = 12
# 主動台詞共用：她看不到對方，也只能說眼前的事。
PRESENT = "只說現在或剛剛的事，不編以前的經歷，不約新的時間。"


def dispatch(state, event, *settings):
    try:
        if event.name in dialogue.NAMES:
            return dialogue.apply(state, event)
        return life.apply(state, event, *settings)
    except Exception:
        log.exception("略過事件 %s", event.name)
        return state


class Loop:
    def __init__(self, session):
        self.session = session
        self.queue = asyncio.Queue(maxsize=32)
        self.background = None
        self.unread = 0

    async def submit(self, text):
        await self.queue.put(text)
        if text.lower() not in READ_ONLY:
            self.unread += 1
            if self.background and not self.background.done():
                self.background.cancel()
                log.info("對話優先，作廢背景工作")

    async def receive(self):
        return await self.queue.get()

    async def process(self, text):
        if text.lower() not in READ_ONLY:
            self.unread -= 1
        try:
            if text.lower() in ("quit", "exit"):
                return False
            await self.session.handle(text)
        except Exception:
            log.exception("處理對話失敗")
        finally:
            self.queue.task_done()
        return True

    async def run(self):
        try:
            while True:
                try:
                    async with asyncio.timeout(self.session.delay()):
                        text = await self.receive()
                except TimeoutError:
                    if self.unread:
                        continue
                    self.background = asyncio.create_task(self.session.prepare())
                    try:
                        await self.background
                    except asyncio.CancelledError:
                        if asyncio.current_task().cancelling():
                            raise
                        continue
                    except Exception:
                        log.exception("生命事件失敗")
                        self.session.abort()
                        continue
                    finally:
                        self.background = None
                    if not self.unread:
                        await self.session.deliver()
                    continue
                if not await self.process(text):
                    return
        finally:
            self.session.leave()


def clear_saved():
    history_store.clear()
    affect_store.clear()
    store.clear()


class Session:
    def __init__(
        self,
        config,
        state,
        reply,
        save,
        show_history,
        *,
        clock=time.time,
        rng=random,
        organizer=None,
        generate=generate_response,
        output=print,
        restored=None,
        send_line=None,
    ):
        self.config = config
        self.state = state
        self.reply = reply
        self.save = save
        self.show_history = show_history
        self.clock = clock
        self.rng = rng
        self.output = output
        self.generate = generate
        self.hook = AfterReply(organizer or partial(organize, config))
        for entry in state["conversation_history"]:
            if "pending_at" in entry:
                self.hook.register(entry["pending_at"], entry["content"])
        self.hours = (config.sleep_hour, config.wake_hour)
        self.turn = 0
        self.dialogue = dialogue.Dialogue()
        self.events = deque(maxlen=128)
        self.decisions = deque(maxlen=128)
        self.dirty_history = False
        self.writable = True
        self.send_line = send_line
        # target 是這次要說的事件與到期時刻，ready 是備好的台詞，cue 是方向、旁白與旁白的起算時刻。
        self.target = self.ready = None
        self.cue = "", "", None
        # taken 是送件前的情境線，確定沒送出時還原；spoken 是這次要說的那一筆安排。
        self.taken = self.spoken = None
        self.planning = False
        # 上一則顯示過的旁白動作，不連著用同一句。
        self.note = ""
        self.muted = ""
        if restored is not None:
            self.life, self.tracks, self.line = restored
            return
        self.life, self.tracks, self.line = life.Life(), [], line.Line()
        for name, loader in (
            ("life", store.load_life),
            ("tracks", store.load_tracks),
            ("line", store.load_line),
        ):
            try:
                setattr(self, name, loader())
            except (ValueError, OSError) as exc:
                self.output(f"存檔讀取失敗：{exc}")
                if isinstance(exc, OSError):
                    self.writable = False
        self.event("dialogue.user_returned")
        self.refresh()

    def event(self, name, *, at=None, **data):
        cause = self.events[-1].id if self.events else None
        event = Event(name, self.clock() if at is None else at, self.turn, cause, data)
        self.events.append(event)
        if name in dialogue.NAMES:
            self.dialogue = dispatch(self.dialogue, event)
        else:
            self.life = dispatch(self.life, event, *self.hours, self.rng)

    def planned(self):
        """所有還沒說的安排，每筆是事件名稱與內容；長聯絡的內容就是到期時刻。"""
        contact = self.life.contact
        return [*line.planned(self.line), *([("life.contact_due", contact)] if contact is not None else [])]

    def ended(self, name, item, reason):
        """一筆安排有了結局，reason 空字串表示說出口了。CLI 只記日誌，不另外保存。"""

    def planned_by(self, score, reason, raw):
        """一次編排的結果。CLI 只記日誌，不另外保存。"""

    def arrange(self, state, reason):
        """換成新的情境線，不見了的拍與承諾都記下為什麼沒說。"""
        left = line.planned(state)
        for entry in line.planned(self.line):
            if entry not in left:
                self.ended(*entry, reason)
        self.line = state

    def reschedule(self, reason="", now=None, **how):
        """另選長聯絡的時間。原本那筆還在的話，記下為什麼沒說。"""
        if self.life.contact is not None:
            self.ended("life.contact_due", self.life.contact, reason)
        now = self.clock() if now is None else now
        self.life = life.schedule(self.life, now, *self.hours, self.rng, **how)

    def drop(self, reason=""):
        """放棄準備中或已備好的台詞，安排照舊。"""
        if self.target or self.planning:
            self.record(reason)
        self.target = self.ready = None
        self.planning = False

    def discard(self, reason=""):
        """連同還沒說的拍一起作廢；她答應過的時間留著。被放棄的聯絡另選時間，不會立刻重新生成。"""
        contact = self.target and self.target[0] == "life.contact_due"
        self.drop(reason)
        if contact:
            self.reschedule(reason)
        self.arrange(line.heard(self.line, self.clock()), reason)

    def interrupted(self):
        """對方開口：還沒說的拍與長聯絡都取消，回覆之後重新安排。"""
        reason = "你開口了"
        self.drop(reason)
        if self.life.contact is not None:
            self.ended("life.contact_due", self.life.contact, reason)
            self.life = replace(self.life, contact=None)
        self.arrange(line.heard(self.line, self.clock()), reason)

    def abort(self):
        """準備時出錯：這次開口作廢，避免同一筆一直重試。"""
        if self.target:
            self.arrange(line.take(self.line, self.target[0], self.clock()), "生命事件失敗")
        self.discard("生命事件失敗")

    def leave(self):
        self.event("dialogue.user_left")

    def refresh(self):
        now = self.clock()
        asleep = life.sleeping(now, *self.hours)
        if asleep != self.life.asleep:
            self.event("life.sleep_started" if asleep else "life.woke_up")
        if not asleep and (not self.life.scenes or self.life.change <= now):
            self.event("life.scene_changed")
        if self.target is None:
            while True:
                state, reason = line.tidy(self.line, now, self.hours, skip=self.speakable())
                if not reason:
                    break
                self.arrange(state, reason)
                self.record(reason)

    def speakable(self):
        return True

    def activity(self):
        return self.life.scenes[-1] if self.life.scenes else "發呆"

    def scene(self):
        if not self.life.asleep and not self.life.scenes:
            return ""
        if self.life.asleep:
            return "露西亞剛被吵醒，還有點迷糊。"
        now = f"露西亞自己正在{self.activity()}"
        if self.line.thread or self.line.doing:
            doing = f"露西亞剛才：{self.line.doing}" if self.line.doing else ""
            now = "；".join(filter(None, (self.line.thread, doing)))[:80]
        return f"背景（對方問起才提）：{now}。別主動提背景，別把對方的假設當作曾經說過的事。"

    def persist(self):
        if not self.writable:
            return
        for fn, value in (
            (store.save_life, self.life),
            (store.save_tracks, self.tracks),
            (store.save_line, self.line),
        ):
            try:
                fn(value)
            except OSError as exc:
                self.output(f"存檔失敗：{exc}")

    async def flush(self):
        await asyncio.to_thread(self.persist)
        if self.dirty_history:
            await asyncio.to_thread(self.save, self.state)
            self.dirty_history = False

    def reset(self):
        self.drop("對話已清除")
        for entry in self.planned():
            self.ended(*entry, "對話已清除")
        self.state = new_state(self.config, self.clock())
        self.life = life.Life()
        self.tracks = []
        self.line = line.Line()
        self.hook = AfterReply(self.hook.organize)
        self.writable = True
        self.dirty_history = False
        self.turn = 0
        self.note = ""
        self.events.clear()
        self.decisions.clear()
        if self.send_line is None:
            self.event("dialogue.user_returned")
        else:
            self.dialogue = dialogue.Dialogue(connected=self.dialogue.connected)
        self.refresh()
        self.output("🔄 對話與情緒都已清除，追蹤與作息已重設。")

    async def handle(self, text):
        cmd = text.lower()
        if cmd == "hist":
            self.show_history(self.state)
            return
        if cmd == "tracks":
            self.output(
                "\n".join(
                    f"{i}. {t['what']} [{t['status']}]"
                    for i, t in enumerate(self.tracks, 1)
                )
                or "目前沒有追蹤事項"
            )
            return
        if cmd.split()[0] == "forget":
            self.discard("追蹤事項異動")
            self.line = line.forget(self.line)
            value = cmd.partition(" ")[2].strip()
            if value.isdecimal() and 1 <= int(value) <= len(self.tracks):
                self.tracks.pop(int(value) - 1)
                await self.flush()
                self.output("已移除追蹤事項")
            else:
                self.output("請輸入 forget 與有效編號")
            return
        if cmd == "reset":
            await asyncio.to_thread(clear_saved)
            self.reset()
            return
        await self.say(text)

    async def invoke(self, request, text):
        return await asyncio.to_thread(self.reply, request, text, self.turn)

    async def say(self, text, *, received=None):
        """已確認為一般文字。這裡不解讀終端機指令。"""
        self.turn += 1
        self.interrupted()
        self.refresh()
        self.event("dialogue.user_said", text=text)
        at = self.clock()
        items = select(self.tracks, at)
        context = self.scene()
        previous = self.life.last_interaction
        returning = previous is not None and at - previous >= 3 * 3600
        if returning:
            self.line = line.forget(self.line)
            context = self.scene()
        restriction = ""
        if items and due(items[0], at):
            self.event("life.track_due")
            context += "請直接問到期事項的進展，說出事項名稱，不假設結果。"
        else:
            if returning and self.life.scenes and not self.life.asleep:
                context = f"隔了一段時間又碰面，露西亞剛在{self.life.scenes[-1]}。"
            if items:
                context += "尚未到追蹤時間，這則不要主動問結果。"
            if returning:
                restriction = TURN_RULE_RETURN
            elif any(
                t["status"] in ("closed", "blocked") or t["asked_at"] is not None
                for t in self.tracks
            ):
                restriction = "對方主動重提時才接回舊事。若只是打招呼，只回一句問候。"
        request = {
            **self.state,
            "memory": memory(items, at),
            "scene": context,
            "turns": self.line.turns,
            "restriction": restriction,
        }
        try:
            self.state = await self.invoke(request, text)
        except Exception:
            self.event("dialogue.reply_failed", text="", proactive=False)
            self.reschedule(now=at, interaction=True)
            self.output("沒有取得回覆，這一輪不記入歷史。")
            self.record("回覆失敗")
            raise
        ok = self.state["response_outcome"] == "ok"
        self.event(
            "dialogue.reply_delivered" if ok else "dialogue.reply_failed",
            at=self.receipt_time(),
            text=self.state["response"],
            proactive=False,
        )
        now = self.clock()
        self.reschedule(now=now, interaction=True)
        if ok:
            self.line = line.replied(
                self.line, self.dialogue.answered, self.state["response"]
            )
            self.mark(items, now, self.state["response"])
            at = at if received is None else received
            self.state["conversation_history"][-2]["pending_at"] = at
            self.hook.register(at, text)
        else:
            self.record("回覆失敗")
        await self.save_turn()

    def receipt_time(self):
        return None

    async def save_turn(self):
        await asyncio.to_thread(self.save, self.state)
        self.dirty_history = False
        await asyncio.to_thread(self.persist)

    def mark(self, items, now, text):
        if items and due(items[0], now) and ("？" in text or "?" in text):
            items[0]["asked_at"] = now

    def delay(self):
        now = self.clock()
        self.explain(now)
        deadlines = [life.next_hour(now, self.hours[1 if self.life.asleep else 0])]
        if not self.life.asleep:
            deadlines.append(self.life.change)
        if self.ready:
            deadlines.append(self.target[1])
        else:
            planning = self.planning_at()
            if planning is not None:
                deadlines.append(planning)
            if upcoming := self.upcoming(now):
                deadlines.append(upcoming[1] - life.LEAD)
        return max(0, min(deadlines) - now)

    def planning_at(self):
        """下一次編排的時刻；沒有要編排是 None。"""
        return line.pending(self.line)

    def upcoming(self, now):
        """下一次主動發話的事件名稱與到期時刻。睡醒後才到期的，醒來再準備。"""
        if self.life.asleep:
            return None
        if due := line.upcoming(self.line):
            return due
        contact = self.life.contact
        if (
            self.line.since is None
            and contact is not None
            and (contact <= now or not life.sleeping(contact, *self.hours))
        ):
            return "life.contact_due", contact
        return None

    def idle(self, now):
        """完全沒有下一次開口的原因；空字串表示還會開口。"""
        if self.life.asleep:
            return "睡眠"
        if self.ready or self.planning_at() is not None or self.upcoming(now):
            return ""
        if self.life.last_interaction is None:
            return "還沒有對話"
        return "長聯絡次數已滿"

    def explain(self, now):
        """進入不會開口的狀態時記下原因，狀態沒變不重複記。"""
        reason = self.idle(now)
        if reason != self.muted:
            self.muted = reason
            if reason:
                self.record("不會主動開口：" + reason)

    def record(self, reason):
        self.decisions.append((self.clock(), reason))
        log.info("主動發話 %s", reason)

    def topic_history(self):
        # 主動發話只用本段對話。使用者主動接話仍有完整的 20 輪原文。
        history = self.state["conversation_history"]
        if self.line.turns:
            return history_store.recent(history, self.line.turns)
        # 話題剛結案或封鎖：只留她之後自己說的，免得一直重說同一句。
        start = len(history)
        while start and "event" in history[start - 1]:
            start -= 1
        return history[start:]

    def material(self, name, items):
        """這次要說的方向，同時記下旁白要用的內容。"""
        do, note, base = "", "", self.line.shown or self.life.last_interaction
        guess = "看不到對方，不要猜對方現在怎樣（睡著了、做完了）。"
        if name == "life.contact_due":
            self.cue = do, note, base
            if not self.life.scenes or self.life.unanswered >= 3:
                return ""
            moods = (
                "分享自己的小發現，不要求回覆",
                "坦率說有點想念",
                "很擔心，溫柔關心近況",
            )
            return (
                moods[self.life.unanswered]
                + "，尊重對方的時間，別提對方沉默，別責備、貶低、威脅或催促。"
                + f"露西亞自己正在{self.activity()}，只延伸她自己的情境，不得說成一起做過。"
                + PRESENT
            )
        if name == "life.promise_due":
            promise = self.line.promises[0]
            self.cue = promise.what, promise.note, promise.said_at
            return (
                f"露西亞之前說過「{promise.quote}」，現在時間到了。"
                f"這句要讓對方知道說好的時間到了：{promise.what}。{guess}{PRESENT}"
            )
        if items:
            self.cue = do, note, base
            return "換話題，問記憶裡到期的事。"
        beat = self.line.beats[0]
        self.cue = beat.do, beat.note, base
        ask = "不問對方問題。" if self.line.asked else ""
        return f"接下來要說的：{beat.do}。只說這件事，對話沒提過的細節不補。{guess}{ask}{PRESENT}"

    async def plan(self):
        """送達後立刻編排，每次回覆只有一次。結果核對後才採用。"""
        self.planning = True
        at = self.clock()
        # 分數消退到現在再給；只用來決定說幾次，不進聊天與台詞的提示詞。
        score = round(advance(self.state["affect"], at).now[WANTS], 2)
        ask = Ask(
            at,
            list(self.hook.pending),
            list(self.tracks),
            self.line,
            self.activity(),
            score,
            tuple(
                ("對方" if m["role"] == "user" else "露西亞", m["content"])
                for m in self.topic_history()[-TALK:]
            ),
        )
        result = await self.hook.run(ask)
        self.planning = False
        now = self.clock()
        if result is None:
            self.line, stopped = line.fail(self.line)
            reason = "編排連續失敗，情境線結束" if stopped else "編排失敗"
            self.record(reason)
            self.planned_by(score, f"{reason}：{self.hook.error}", self.hook.raw)
            if stopped and self.life.contact is not None and self.life.contact <= now:
                self.reschedule("編排失敗")
            return
        plan, tracks = result
        ended = {
            t["status"]
            for t in tracks
            if t["status"] in ("blocked", "closed") and t not in self.tracks
        }
        if ended:
            self.line = line.forget(self.line)
        if "blocked" in ended:
            # 模型會沿用還帶著那件事的舊情境，所以這次只說她手上的活動。
            slots = [b.get("slot") for b in plan["beats"]]
            plan = {**simple_plan(ask, quiet=plan["quiet"], busy=plan["busy"], promises=plan["promises"],
                                  slots=slots), "raw": plan.get("raw", "")}
        self.tracks = tracks
        state, reasons = line.adopt(self.line, plan, now, self.hours, self.rng)
        self.arrange(state, "承諾已取消")
        for reason in reasons:
            self.record(reason)
        self.planned_by(score, "；".join(reasons), plan.get("raw", ""))
        log.info("編排完成 turn=%s 拍數=%s", self.turn, len(state.beats))
        for message in self.state["conversation_history"]:
            if message.pop("pending_at", None) is not None:
                self.dirty_history = True

    async def prepare(self):
        """編排，或在到期前備好台詞，一次只做一件。已備好時只更新作息。"""
        self.refresh()
        if self.ready:
            return
        now = self.clock()
        planning = self.planning_at()
        if planning is not None and now >= planning:
            await self.plan()
            return
        upcoming = self.upcoming(now)
        if not upcoming or now < upcoming[1] - life.LEAD:
            return
        self.target = upcoming
        name = upcoming[0]
        contact = name == "life.contact_due"
        # 以說出口的時刻判斷作息、追蹤與情緒，不用生成當下的時刻。
        at = max(now, upcoming[1])
        # 問到期事項也算問對方一次，所以已經問過就不再插入。
        asking = name == "life.silence_due" and self.line.step and not self.line.asked
        items = (
            [t for t in select(self.tracks, at) if due(t, at)][:1]
            if contact or asking
            else []
        )
        material = self.material(name, items)
        reason = life.silence_reason(
            asleep=life.sleeping(at, *self.hours),
            busy=self.dialogue.busy or not self.dialogue.connected,
            unanswered=self.life.unanswered if contact else 0,
            material=material,
        )
        if reason:
            self.ready = reason, None, []
            return
        expression = express(
            advance(self.state["affect"], at), self.state["affect_levels"]
        )
        thread = "" if contact or items else self.line.thread
        request = {
            **self.state,
            "expression": expression,
            "user_input": "（主動開口，對方沒有新發言）" + material,
            "scene": (
                f"目前情境：{thread}。沒有新訊息，沿著這個情境說。"
                if thread
                else "沒有新訊息，接續已說過的細節。"
            )
            + "只說一句，不重複前文、不解釋規則。",
            "proactive": True,
            "memory": memory(items, at),
        }
        # 長間隔只提供已到期事項，避免模型從過去對話自行提前問結果。
        request["conversation_history"] = [] if contact else self.topic_history()
        request["restriction"] = ""
        try:
            async with asyncio.timeout(self.config.turn_timeout_seconds):
                result = await run_background(self.generate, request, self.config)
        except Exception as exc:
            log.warning("主動生成失敗 %s", type(exc).__name__)
            result = {"response_outcome": "failed", "response": ""}
        self.ready = "", result, items

    def objection(self, name, result, items, now):
        """到期當下重新確認，回傳不能說的原因；空字串表示可以說。"""
        if life.sleeping(now, *self.hours):
            return "睡眠"
        if result["response_outcome"] != "ok":
            return "生成失敗"
        if any(t not in self.tracks or not due(t, now) for t in items):
            return "追蹤事項已不能問"
        text = result["response"]
        said = [
            m["content"]
            for m in self.state["conversation_history"]
            if m["role"] == "assistant"
        ]
        if reason := life.line_reason(text, said):
            return reason
        # 說好的時間一定要回來，只檢查上面幾項。
        if name == "life.promise_due":
            return ""
        if line.makes_appointment(text):
            return "台詞約定新的時間"
        if name == "life.silence_due" and self.line.asked and line.asks(text):
            return "已經問過對方"
        return ""

    def check_line(self):
        """只發一次到期事件，並先記下這次開口。等待送件時仍須重查 objection。"""
        name = self.target[0]
        reason, result, items = self.ready
        self.target = self.ready = None
        now = self.clock()
        step = {"step": self.line.step + 1} if name == "life.silence_due" else {}
        self.event(name, **step)
        if items:
            self.event("life.track_due")
        reason = reason or self.objection(name, result, items, now)
        self.taken = self.line
        self.spoken = next(entry for entry in self.planned() if entry[0] == name)
        self.line = line.take(self.line, name, now)
        return name, result, items, reason

    def narration(self):
        """台詞上方的旁白與是否只有時間。只顯示，不進歷史、提示詞或日誌。"""
        _, note, base = self.cue
        passed = line.elapsed(self.clock() - base if base else 0)
        reason = line.note_reason(note, self.note)
        if reason:
            if note:
                self.record("旁白退回：" + reason)
            return passed, True
        self.note = note
        return f"{passed} · {note}", False

    def finish_line(self, name, result, items, reason, text):
        now = self.clock()
        cancelled = not text and reason == "cancelled"
        if cancelled:
            # 確定沒有送出，安排留著；新訊息或重連時再判斷。
            self.line = self.taken
        elif name == "life.contact_due":
            self.reschedule("" if text else reason, now, sent=bool(text))
        else:
            self.ended(*self.spoken, "" if text else reason)
        if not text:
            if result:
                self.event("dialogue.reply_failed", text="", proactive=True)
            self.record(reason)
            return None
        self.event("dialogue.reply_delivered", text=text, proactive=True)
        self.mark(items, now, text)
        self.line = line.spoke(self.line, now, text, self.cue[0])
        self.state["conversation_history"].append(
            dict(role="assistant", content=text, event=name, at=now)
        )
        self.record(name)
        self.dirty_history = True
        return name, text

    def confirm(self):
        """CLI 顯示與結算之間不讓出事件迴圈。"""
        name, result, items, reason = self.check_line()
        text = "" if reason else result["response"]
        if text:
            # 先存檔再顯示，中途關閉也不會重說。
            self.persist()
            self.output(f"\n{self.narration()[0]}\n💬 露西亞: {text}")
        return self.finish_line(name, result, items, reason, text)

    async def deliver(self):
        sent = None
        if self.ready and self.clock() >= self.target[1]:
            if self.send_line is None:
                sent = self.confirm()
            else:
                name, result, items, reason = self.check_line()
                text = ""
                if not reason:
                    note, plain = self.narration()
                    text, reason = await self.send_line(
                        name, result, items, note, plain
                    )
                sent = self.finish_line(name, result, items, reason, text)
        await self.flush()
        return sent
