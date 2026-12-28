"""常駐文字對話。由 Loop 單獨寫狀態，生成中的主動台詞只在 deliver 送出。"""

import asyncio
import logging
import random
import time
from collections import deque
from functools import partial

from agent import affect_store, history_store
from agent.affect.engine import advance
from agent.affect.expression import express
from agent.events import dialogue, life
from agent.events.base import Event
from agent.graph import new_state
from agent.nodes.response import generate_response
from agent.tracking.organize import organize
from agent.tracking.tracks import due, memory, select

from . import store
from .hooks import AfterReply


def dispatch(state, event, *settings):
    try:
        if event.name in dialogue.NAMES:
            return dialogue.apply(state, event)
        return life.apply(state, event, *settings)
    except Exception:
        logging.exception("略過事件 %s", event.name)
        return state


class Loop:
    def __init__(self, session):
        self.session = session
        self.queue = asyncio.Queue(maxsize=32)
        self.background = None
        self.revision = 0

    async def submit(self, text):
        self.revision += 1
        if self.background and not self.background.done():
            self.background.cancel()
        await self.queue.put(text)

    async def run(self):
        try:
            while True:
                try:
                    async with asyncio.timeout(self.session.delay()):
                        text = await self.queue.get()
                except TimeoutError:
                    revision = self.revision
                    self.background = asyncio.create_task(self.session.due())
                    try:
                        result = await self.background
                    except asyncio.CancelledError:
                        if asyncio.current_task().cancelling():
                            raise
                        self.session.discard()
                        continue
                    except Exception:
                        logging.exception("生命事件失敗")
                        self.session.discard()
                        continue
                    finally:
                        self.background = None
                    if revision == self.revision and self.queue.empty():
                        await self.session.deliver(result)
                    else:
                        self.session.discard()
                    continue
                try:
                    if text.lower() in ("quit", "exit"):
                        return
                    await self.session.handle(text)
                except Exception:
                    logging.exception("處理對話失敗")
                finally:
                    self.queue.task_done()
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
        self.hours = (config.sleep_hour, config.wake_hour)
        self.turn = 0
        self.dialogue = dialogue.Dialogue()
        self.events = deque(maxlen=128)
        self.decisions = deque(maxlen=128)
        self.writable = True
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
        self.discard()
        self.event("dialogue.user_returned")
        self.refresh()

    def event(self, name, **data):
        cause = self.events[-1].id if self.events else None
        event = Event(name, self.clock(), self.turn, cause, data)
        self.events.append(event)
        if name in dialogue.NAMES:
            self.dialogue = dispatch(self.dialogue, event)
        else:
            self.life = dispatch(self.life, event, *self.hours, self.rng)

    def discard(self):
        self.step = 3
        self.quiet = False
        self.organized = False
        self.batch = False
        self.used = set()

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
        if self.life.asleep:
            return "露西亞剛被吵醒，還有點迷糊。"
        return f"露西亞自己正在{self.life.scenes[-1]}，細節沿用已說過的話，別說成一起做過。"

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

    def reset(self):
        self.state = new_state(self.config, self.clock())
        self.life = life.Life()
        self.tracks = []
        self.hook = AfterReply(self.hook.organize)
        self.writable = True
        self.turn = 0
        self.events.clear()
        self.decisions.clear()
        self.discard()
        self.event("dialogue.user_returned")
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
            value = cmd.partition(" ")[2].strip()
            if value.isdecimal() and 1 <= int(value) <= len(self.tracks):
                self.tracks.pop(int(value) - 1)
                await asyncio.to_thread(self.persist)
                self.output("已移除追蹤事項")
            else:
                self.output("請輸入 forget 與有效編號")
            return
        if cmd == "reset":
            await asyncio.to_thread(clear_saved)
            self.reset()
            return
        self.turn += 1
        self.discard()
        self.refresh()
        self.event("dialogue.user_said", text=text)
        at = self.clock()
        items = select(self.tracks, at)
        if items and due(items[0], at):
            self.event("life.track_due")
        request = {**self.state, "memory": memory(items, at), "scene": self.scene()}
        try:
            self.state = await asyncio.to_thread(self.reply, request, text, self.turn)
        except Exception:
            self.event("dialogue.reply_failed", text="", proactive=False)
            raise
        ok = self.state["response_outcome"] == "ok"
        self.event(
            "dialogue.reply_delivered" if ok else "dialogue.reply_failed",
            text=self.state["response"],
            proactive=False,
        )
        now = self.clock()
        self.life = life.schedule(
            self.life, now, *self.hours, self.rng, interaction=True
        )
        if ok:
            self.mark(items, now)
            self.hook.register(at, text)
            self.batch = len(self.hook.pending) >= 15
            self.step = 0
        await asyncio.to_thread(self.save, self.state)
        await asyncio.to_thread(self.persist)

    def mark(self, items, now):
        if items and due(items[0], now):
            items[0]["asked_at"] = now

    def delay(self):
        now = self.clock()
        if self.batch:
            return 0
        deadlines = [life.next_hour(now, self.hours[1 if self.life.asleep else 0])]
        if not self.life.asleep:
            deadlines.append(self.life.change)
            if self.life.contact is not None:
                deadlines.append(self.life.contact)
        if self.step < 3:
            deadlines.append(
                self.dialogue.answered + life.delays(self.dialogue.question)[self.step]
            )
        return max(0, min(deadlines) - now)

    def record(self, reason):
        self.decisions.append((self.clock(), reason))
        logging.info("主動發話 %s", reason)

    def material(self, contact, items):
        activity = self.scene()
        if contact:
            moods = ("輕輕鬧彆扭", "有點委屈，坦率說想念", "很擔心，溫柔關心近況")
            return moods[self.life.unanswered] + "，別責備、威脅或催促。" + activity
        if self.step == 2:
            return "只自言自語，不問問題，不期待回應。" + activity
        if self.step == 1 and items and due(items[0], self.clock()):
            return "換話題，問記憶裡到期的事。"
        if any(
            t["status"] == "blocked" and t["said_at"] >= self.dialogue.answered - 600
            for t in self.tracks
        ):
            return "" if self.step == 0 else "換話題，聊自己的興趣，不重提之前的事。"
        users = [
            m["content"]
            for m in self.state["conversation_history"]
            if m["role"] == "user"
        ]
        fresh = [v for v in reversed(users) if v not in self.used]
        if fresh:
            self.used.add(fresh[0])
            return (
                "追問剛才的一個具體細節："
                if self.step == 0
                else "換個話題，接回之前聊過的："
            ) + fresh[0]
        return "" if self.step == 0 else "換話題，聊自己的活動。" + activity

    async def due(self):
        self.refresh()
        now = self.clock()
        short = (
            self.step < 3
            and now
            >= self.dialogue.answered + life.delays(self.dialogue.question)[self.step]
        )
        contact = (
            not self.life.asleep
            and self.life.contact is not None
            and now >= self.life.contact
        )
        if self.batch or (short and self.step == 0 and not self.organized):
            self.batch = False
            result = await self.hook.run(self.turn, self.tracks)
            if result is None:
                self.record("整理失敗")
                self.step = 3
                return None
            self.quiet, self.tracks = result
            self.organized = True
            if self.quiet:
                self.record("要求安靜")
                self.step = 3
                return None
        if not short and not contact:
            return None
        name = "life.contact_due" if contact else "life.silence_due"
        self.event(name, **({} if contact else {"step": self.step + 1}))
        items = select(self.tracks, now) if contact or self.step == 1 else []
        if items and due(items[0], now):
            self.event("life.track_due")
        material = self.material(contact, items)
        reason = life.silence_reason(
            asleep=self.life.asleep,
            busy=self.dialogue.busy or not self.dialogue.connected,
            quiet=self.quiet and not contact,
            step=self.life.unanswered if contact else self.step,
            material=material,
            organized=contact or self.organized,
        )
        if not contact:
            self.step += 1
        if reason:
            self.record(reason)
            return None
        expression = express(
            advance(self.state["affect"], now), self.state["affect_levels"]
        )
        request = {
            **self.state,
            "expression": expression,
            "user_input": "（主動開口，對方沒有新發言）" + material,
            "scene": self.scene(),
            "memory": memory(items, now),
        }
        async with asyncio.timeout(self.config.turn_timeout_seconds):
            result = await asyncio.to_thread(self.generate, request, self.config)
        return name, result, items

    async def deliver(self, pending):
        if pending:
            name, result, items = pending
            now = self.clock()
            ok = result["response_outcome"] == "ok" and not life.sleeping(
                now, *self.hours
            )
            if name == "life.contact_due":
                self.life = life.schedule(
                    self.life, now, *self.hours, self.rng, sent=ok
                )
            if ok:
                text = result["response"]
                self.output(f"\n💬 露西亞: {text}")
                self.event("dialogue.reply_delivered", text=text, proactive=True)
                self.mark(items, now)
                self.state["conversation_history"].append(
                    dict(role="assistant", content=text, event=name, at=now)
                )
                self.record(name)
                await asyncio.to_thread(self.save, self.state)
            else:
                self.event("dialogue.reply_failed", text="", proactive=True)
                self.record("睡眠或生成失敗")
        await asyncio.to_thread(self.persist)
