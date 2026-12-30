"""常駐文字對話。由 Loop 單獨寫狀態，主動台詞在到期前備好，只在 deliver 確認後送出。"""

import asyncio
import logging
import random
import time
from collections import deque
from functools import partial

from agent import affect_store, history_store
from agent.affect.cards import TURN_RULE_RETURN
from agent.affect.engine import advance
from agent.affect.expression import express
from agent.events import dialogue, life
from agent.events.base import Event
from agent.graph import new_state
from agent.llm.transport import run_background
from agent.nodes.response import generate_response
from agent.tracking.organize import organize
from agent.tracking.tracks import due, memory, select

from . import store
from .hooks import AfterReply

log = logging.getLogger(__name__)

READ_ONLY = ("hist", "tracks")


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
                        self.session.discard("生命事件失敗")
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
        self.topic_turns = 0
        self.last_line = ""
        self.dialogue = dialogue.Dialogue()
        self.events = deque(maxlen=128)
        self.decisions = deque(maxlen=128)
        self.dirty_history = False
        self.writable = True
        self.target = None
        self.send_line = send_line
        self.discard()
        if restored is not None:
            self.life, self.tracks = restored
            return
        self.life = life.Life()
        self.tracks = []
        for loader in (store.load_life, store.load_tracks):
            try:
                if loader is store.load_life:
                    self.life = loader()
                else:
                    self.tracks = loader()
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

    def discard(self, reason=""):
        """放棄這段沉默，連同準備中或已備好的台詞。被放棄的聯絡另選時間，不會立刻重新生成。"""
        if self.target:
            self.record(reason)
            if self.target[0] == "life.contact_due":
                self.life = life.schedule(
                    self.life, self.clock(), *self.hours, self.rng
                )
        self.target = None
        self.ready = None
        self.step = 3
        self.quiet = False
        self.organized = False
        self.batch = False

    def leave(self):
        self.event("dialogue.user_left")

    def refresh(self):
        now = self.clock()
        asleep = life.sleeping(now, *self.hours)
        if asleep != self.life.asleep:
            self.event("life.sleep_started" if asleep else "life.woke_up")
        if not asleep and (not self.life.scenes or self.life.change <= now):
            self.event("life.scene_changed")

    def scene(self):
        if not self.life.asleep and not self.life.scenes:
            return ""
        if self.life.asleep:
            return "露西亞剛被吵醒，還有點迷糊。"
        return f"背景（對方問起才提）：露西亞自己正在{self.life.scenes[-1]}。別主動提背景，別把對方的假設當作曾經說過的事。"

    def persist(self):
        if not self.writable:
            return
        for fn, value in (
            (store.save_life, self.life),
            (store.save_tracks, self.tracks),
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
        self.discard("對話已清除")
        self.state = new_state(self.config, self.clock())
        self.life = life.Life()
        self.tracks = []
        self.hook = AfterReply(self.hook.organize)
        self.writable = True
        self.dirty_history = False
        self.turn = 0
        self.topic_turns = 0
        self.last_line = ""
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
        self.discard("對方有新訊息")
        self.refresh()
        self.event("dialogue.user_said", text=text)
        at = self.clock()
        items = select(self.tracks, at)
        context = self.scene()
        previous = self.life.last_interaction
        returning = previous is not None and at - previous >= 3 * 3600
        if returning:
            self.topic_turns = 0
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
            "restriction": restriction,
        }
        try:
            self.state = await self.invoke(request, text)
        except Exception:
            self.event("dialogue.reply_failed", text="", proactive=False)
            self.life = life.schedule(
                self.life, at, *self.hours, self.rng, interaction=True
            )
            self.output("沒有取得回覆，這一輪不記入歷史。")
            raise
        ok = self.state["response_outcome"] == "ok"
        self.event(
            "dialogue.reply_delivered" if ok else "dialogue.reply_failed",
            at=self.receipt_time(),
            text=self.state["response"],
            proactive=False,
        )
        now = self.clock()
        self.life = life.schedule(
            self.life, now, *self.hours, self.rng, interaction=True
        )
        if ok:
            self.topic_turns += 1
            self.last_line = self.state["response"]
            self.mark(items, now, self.state["response"])
            at = at if received is None else received
            self.state["conversation_history"][-2]["pending_at"] = at
            self.hook.register(at, text)
            self.batch = len(self.hook.pending) >= 15
            self.step = 0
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
        if self.batch:
            return 0
        deadlines = [life.next_hour(now, self.hours[1 if self.life.asleep else 0])]
        if not self.life.asleep:
            deadlines.append(self.life.change)
        if self.ready:
            deadlines.append(self.target[1])
        elif upcoming := self.upcoming(now):
            deadlines.append(upcoming[1] - life.LEAD)
        return max(0, min(deadlines) - now)

    def upcoming(self, now):
        """下一次主動發話的事件名稱與到期時刻。睡醒後才到期的，醒來再準備。"""
        asleep, contact = self.life.asleep, self.life.contact
        if self.step < 3:
            at = self.dialogue.answered + life.delays(self.dialogue.question)[self.step]
            if not asleep or life.sleeping(at, *self.hours):
                return "life.silence_due", at
        elif (
            contact is not None
            and not asleep
            and (contact <= now or not life.sleeping(contact, *self.hours))
        ):
            return "life.contact_due", contact
        return None

    def record(self, reason):
        self.decisions.append((self.clock(), reason))
        log.info("主動發話 %s", reason)

    def topic_history(self):
        # 主動發話只用本段對話。使用者主動接話仍有完整的 20 輪原文。
        if not self.topic_turns:
            return []
        return history_store.recent(
            self.state["conversation_history"], self.topic_turns
        )

    def material(self, contact, items):
        if not self.life.scenes:
            return ""
        activity = f"露西亞自己正在{self.life.scenes[-1]}，只延伸她自己的情境，不得說成一起做過。"
        if contact:
            moods = (
                "分享自己的小發現，不要求回覆",
                "坦率說有點想念",
                "很擔心，溫柔關心近況",
            )
            return (
                moods[self.life.unanswered]
                + "，尊重對方的時間，別提對方沉默，別責備、貶低、威脅或催促。"
                + activity
            )
        if self.step == 2:
            return (
                "只自言自語，加一個新細節，不談對方，不問問題，不期待回應。"
                + activity
                + (
                    f"剛才說過：「{self.last_line}」，不要重複。"
                    if self.last_line
                    else ""
                )
            )
        if self.step == 1 and items:
            return "換話題，問記憶裡到期的事。"
        if not self.topic_turns:
            return "" if self.step == 0 else "換話題，聊自己的興趣，不重提之前的事。"
        if self.step == 0:
            if self.dialogue.question:
                return "對方還沒回答露西亞剛才的問題。先說一點自己的看法，再換個好回答的問法，不要重複原句。"
            return "從最後一輪對話挑一個還沒聊到的細節，接著說。"
        if self.topic_turns >= 3:
            return "從前面的對話挑一件和剛才不同、還沒聊完的事接回去。對方說過不想聊的不要提。"
        return "換話題，聊自己的活動。" + activity

    async def prepare(self):
        """到期前先整理、挑素材並生成，結果只放在記憶體。已備好時只更新作息。"""
        self.refresh()
        if self.ready:
            return
        now = self.clock()
        upcoming = self.upcoming(now)
        if upcoming and now >= upcoming[1] - life.LEAD:
            self.target = upcoming
        contact = self.target is not None and self.target[0] == "life.contact_due"
        if self.batch or (
            self.target and not contact and self.step == 0 and not self.organized
        ):
            self.batch = False
            result = await self.hook.run(self.turn, self.tracks)
            if result is None:
                self.settle("整理失敗")
                return
            if any(
                t["status"] in ("blocked", "closed") and t not in self.tracks
                for t in result[1]
            ):
                self.topic_turns = 0
                self.last_line = ""
            self.quiet, self.tracks = result
            log.info("after_reply turn=%s calls=1", self.turn)
            self.organized = True
            for message in self.state["conversation_history"]:
                message.pop("pending_at", None)
            self.dirty_history = True
            if self.quiet:
                self.settle("要求安靜")
                return
        if not self.target:
            return
        # 以說出口的時刻判斷作息、追蹤與情緒，不用生成當下的時刻。
        at = max(self.clock(), self.target[1])
        items = (
            [t for t in select(self.tracks, at) if due(t, at)][:1]
            if contact or self.step == 1
            else []
        )
        material = self.material(contact, items)
        reason = life.silence_reason(
            asleep=life.sleeping(at, *self.hours),
            busy=self.dialogue.busy or not self.dialogue.connected,
            quiet=self.quiet and not contact,
            step=self.life.unanswered if contact else self.step,
            material=material,
            organized=contact or self.organized,
        )
        if reason:
            self.ready = reason, None, []
            return
        expression = express(
            advance(self.state["affect"], at), self.state["affect_levels"]
        )
        request = {
            **self.state,
            "expression": expression,
            "user_input": "（主動開口，對方沒有新發言）" + material,
            "scene": "沒有新訊息，接續已說過的細節。只說一句新的話，不重複前文、不解釋規則。",
            "proactive": True,
            "memory": memory(items, at),
        }
        # 長間隔只提供已到期事項，避免模型從過去對話自行提前問結果。自言自語不接對話，也不帶。
        request["conversation_history"] = (
            [] if contact or self.step == 2 else self.topic_history()
        )
        request["restriction"] = ""
        try:
            async with asyncio.timeout(self.config.turn_timeout_seconds):
                result = await run_background(self.generate, request, self.config)
        except Exception as exc:
            log.warning("主動生成失敗 %s", type(exc).__name__)
            result = {"response_outcome": "failed", "response": ""}
        self.ready = "", result, items

    def settle(self, reason):
        """整理後決定這段沉默不開口。"""
        self.record(reason)
        self.target = None
        self.step = 3

    def objection(self, contact, result, items, now):
        """到期當下重新確認，回傳不能說的原因；空字串表示可以說。"""
        if life.sleeping(now, *self.hours):
            return "睡眠"
        if self.quiet and not contact:
            return "要求安靜"
        if result["response_outcome"] != "ok":
            return "生成失敗"
        if any(t not in self.tracks or not due(t, now) for t in items):
            return "追蹤事項已不能問"
        said = [
            m["content"]
            for m in self.state["conversation_history"]
            if m["role"] == "assistant"
        ]
        return life.line_reason(
            result["response"], said, solo=not contact and self.step == 2
        )

    def check_line(self):
        """只發一次到期事件。等待送件時仍須重查 objection。"""
        name = self.target[0]
        reason, result, items = self.ready
        self.target = self.ready = None
        contact = name == "life.contact_due"
        self.event(name, **({} if contact else {"step": self.step + 1}))
        if items:
            self.event("life.track_due")
        reason = reason or self.objection(contact, result, items, self.clock())
        return name, result, items, reason

    def finish_line(self, name, result, items, reason, text):
        now = self.clock()
        if name == "life.contact_due":
            self.life = life.schedule(
                self.life, now, *self.hours, self.rng, sent=bool(text)
            )
        else:
            self.step += 1
        if not text:
            if result:
                self.event("dialogue.reply_failed", text="", proactive=True)
            self.record(reason)
            return None
        self.event("dialogue.reply_delivered", text=text, proactive=True)
        self.mark(items, now, text)
        self.last_line = text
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
            self.output(f"\n💬 露西亞: {text}")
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
                    text, reason = await self.send_line(name, result, items)
                sent = self.finish_line(name, result, items, reason, text)
        await self.flush()
        return sent
