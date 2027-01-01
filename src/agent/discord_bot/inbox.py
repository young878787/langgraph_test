"""Gateway 同步保留 ID。只有 Loop 消費者改動角色狀態或提交資料。"""
import asyncio
import time
from dataclasses import dataclass

import discord

from agent.runtime.loop import Loop


@dataclass(frozen=True)
class Item:
    id: str
    text: str
    command: str
    at: float
    start: float


def accepted(message, owner, bot, channel):
    return (message.author.id != bot and not message.author.bot and message.webhook_id is None
            and message.type in (discord.MessageType.default, discord.MessageType.reply)
            and message.guild is None and message.author.id == owner
            and isinstance(message.channel, discord.DMChannel) and message.channel.id == channel
            and bool(message.content.strip()))


class Inbox(Loop):
    def __init__(self, session, binding, secrets=()):
        super().__init__(session)
        self.binding, self.secrets = binding, secrets
        self.wake = asyncio.Event()
        self.busy = self.closing = self.lost = False
        self.invalid = False

    def invalidate(self):
        self.invalid = True
        self.session.cancel.set()
        if self.background and not self.background.done():
            self.background.cancel()
        self.wake.set()

    def connection(self, online):
        if self.closing or self.session.online == online:
            return
        self.session.online = online
        if not online:
            self.lost = True
            self.invalidate()
        self.wake.set()

    def shutdown(self):
        self.closing = True
        self.invalidate()

    def accept(self, message):
        s = self.session
        if self.closing or not accepted(message, *self.binding):
            return
        key, text = str(message.id), message.content
        if key in s.seen or any(secret and secret in text for secret in self.secrets):
            return
        normalized = text.strip().lower()
        command = normalized if normalized.startswith("!") else ""
        item = Item(key, text, command, message.created_at.timestamp(), time.monotonic())
        # 查詢與打錯的指令不打斷準備中的台詞。
        change = command in ("", "!reset")
        if change:
            self.invalidate()
        if self.queue.full():
            self.busy = True
            self.wake.set()
            return
        self.queue.put_nowait((item, change))
        self.unread += int(change)
        s.seen[key] = item.at
        self.wake.set()

    async def receive(self):
        s = self.session
        while True:
            self.wake.clear()
            if s.fatal:
                raise RuntimeError("Discord 401")
            if self.closing:
                return None
            if self.lost or s.online != s.dialogue.connected or self.invalid:
                return "sync"
            if s.online and not self.queue.empty():
                item, change = self.queue.get_nowait()
                self.unread -= int(change)
                return item
            if s.online and self.busy:
                self.busy = False
                return "busy"
            await self.wake.wait()

    async def process(self, item):
        s = self.session
        if item is None:
            await s.flush()
            return False
        if item == "sync":
            if self.lost and s.dialogue.connected:
                s.leave()
                s.audit("disconnect")
            self.lost = False
            if self.invalid:
                s.drop("連線或輸入異動")
                s.cancel = asyncio.Event()
                self.invalid = False
            if s.online and not s.dialogue.connected:
                s.event("dialogue.user_returned")
                s.audit("ready")
                s.refresh()
                # 離線期間錯過的安排在這裡有了結局，立刻存檔。
                await s.commit()
            return True
        if item == "busy":
            await s.notice("佇列已滿，請稍後重送。")
            return True
        try:
            if item.command:
                await self.control(item)
            else:
                await s.respond(item)
        finally:
            self.queue.task_done()
        return True

    async def control(self, item):
        s, cmd = self.session, item.command
        if cmd == "!reset":
            s.reset()
            reply = "已重設上下文、情緒、作息與追蹤。"
        elif cmd == "!status":
            turns = sum(m["role"] == "user" for m in s.state["conversation_history"])
            reason = s.idle(s.clock())
            reply = (f"主動聯絡{f'關（{reason}）' if reason else '開'}，暖機{'完成' if s.warm else '降級'}，"
                     f"最近結果 {s.outcome}，記憶 {turns} 輪，{'睡眠' if s.life.asleep else '清醒'}，"
                     f"未回 {s.life.unanswered} 次。")
        else:
            reply = "未知指令，可用 !status 與 !reset。"
        await s.commit(command=(item.id, item.at), reset=cmd == "!reset")
        await s.notice(reply)
