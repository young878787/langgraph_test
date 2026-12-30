"""Gateway 同步保留 ID。只有 Loop 消費者改動角色狀態或提交資料。"""
import asyncio
import time
from dataclasses import dataclass

import discord

from agent.events import life, line
from agent.runtime.loop import Loop

PRIVACY = (
    "限本人試聊。文字及近期上下文會交給設定的外部模型生成回覆、整理追蹤及安排主動開口。"
    "六欄只描述露西亞。請勿提供憑證或敏感資訊。額外原文保留 30 天，運行日誌最多 7 天。"
    "最近 20 輪、待整理內容及追蹤按用途保留。用 !hist、!tracks 查閱，!forget 編號 移除追蹤，"
    "!reset 重設後可重新提供正確資料。!erase 可另行確認刪除本機資料，平台與模型業者副本另管。"
    "傳 !start 同意聊天與主動聯絡。你沒有新訊息時，她會接著說自己在做的事，"
    "間隔由約 45 秒逐漸拉長到約 30 分鐘，直到你回覆、道別、她睡覺或 !stop。她說好 3 小時內要回來的時間會回來。"
    "之後的長聯絡每隔 3～12 小時，睡眠延後，連續三次未回即停。!stop 僅停主動，!start 可恢復。!status 查看狀態。"
)
READ = {"!hist", "!tracks", "!status", "!privacy"}


@dataclass(frozen=True)
class Item:
    id: str
    text: str
    command: str
    at: float
    start: float
    informed: bool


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
        self.stop = None
        self.revocation = session.db.revocation
        self.busy = self.closing = self.erase = self.lost = False
        self.prompt = None
        self.warned = False
        self.informed = session.consent != "off"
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
        item = Item(key, text, command, message.created_at.timestamp(), time.monotonic(),
                    self.informed)
        if command == "!stop":
            if message.id <= self.revocation:
                return
            self.revocation = message.id
            s.revoked = True
            if self.stop:
                s.seen.pop(self.stop.id, None)
            self.stop = item
            self.invalidate()
        else:
            change = command not in READ and (s.consent != "off" or command == "!start")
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
            if self.stop:
                item, self.stop = self.stop, None
                return item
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
                if s.consent != "off":
                    s.refresh()
                if s.db.unclean and not self.warned:
                    self.warned = True
                    await s.notice("主動聯絡因上次未正常關閉而暫停，傳 !start 恢復。")
            return True
        if item == "busy":
            await s.notice("佇列已滿，請稍後重送。")
            return True
        try:
            if not item.command and s.consent != "off":
                await s.respond(item)
            else:
                await self.control(item)
        finally:
            if item.command != "!stop":
                self.queue.task_done()
        return True

    async def control(self, item):
        s, cmd = self.session, item.command
        reset = False
        if cmd == "!stop":
            s.drop("已撤回")
            if s.consent == "on":
                s.consent = "quiet"
            s.db.unclean = False
            reply = "已停止主動聯絡。"
        elif cmd == "!privacy" or (s.consent == "off" and not item.informed):
            reply = PRIVACY
        elif cmd == "!start":
            if int(item.id) <= self.revocation:
                reply = "已收到較新的停用要求，未啟用主動聯絡。"
            else:
                s.drop("重新啟用")
                s.reopen()
                s.refresh()
                if s.life.last_interaction is not None:
                    s.life = life.schedule(s.life, s.clock(), *s.hours, s.rng)
                s.paused = False
                s.consent = "on"
                reply = "已啟用試聊及主動聯絡。"
        elif cmd in ("!erase", "!reset") and (cmd == "!erase" or s.consent != "off"):
            scope = ("刪除本機對話、狀態、授權與運行日誌並停止服務，平台和外部副本另管。"
                     if cmd == "!erase" else "重設上下文、情緒、作息與追蹤，保留查閱紀錄。")
            reply = scope + f"請在 30 秒內傳 {cmd} confirm。"
        elif cmd in ("!erase confirm", "!reset confirm"):
            if (self.prompt and self.prompt[0] + " confirm" == cmd
                    and 0 <= item.start - self.prompt[1] <= 30):
                self.prompt = None
                if cmd == "!erase confirm":
                    self.erase = True
                    self.shutdown()
                    reply = "已受理，停止服務後清除本機資料。"
                else:
                    s.reset()
                    reset = True
                    reply = "已重設，舊查閱紀錄仍依期限保留。"
            else:
                reply = "請先發出重設或刪除要求，並在 30 秒內確認。"
        elif s.consent == "off":
            reply = PRIVACY
        elif cmd == "!status":
            turns = sum(m["role"] == "user" for m in s.state["conversation_history"])
            reply = (f"主動聯絡{'開' if s.allowed() else '關'}，暖機{'完成' if s.warm else '降級'}，"
                     f"最近結果 {s.outcome}，記憶 {turns} 輪，{'睡眠' if s.life.asleep else '清醒'}，"
                     f"未回 {s.life.unanswered} 次。")
        elif cmd == "!hist":
            reply = "\n".join(f"{m['role']}｜{m['content']}" for m in s.state["conversation_history"]) or "尚無歷史。"
        elif cmd == "!tracks":
            reply = "\n".join(f"{i}. {t['what']} [{t['status']}]" for i,t in enumerate(s.tracks,1)) or "尚無追蹤。"
        elif cmd.split()[:1] == ["!forget"]:
            value = cmd.partition(" ")[2].strip()
            if value.isdecimal() and 1 <= int(value) <= len(s.tracks):
                s.discard("追蹤事項異動")
                s.line = line.forget(s.line)
                s.tracks.pop(int(value) - 1)
                reply = "已移除追蹤並停止本段短沉默，原話與日誌保留。"
            else:
                reply = "請輸入 !forget 與有效編號。"
        else:
            reply = "未知指令，請用 !privacy 查看說明。"
        await s.commit(command=(item.id, item.at), reset=reset,
                       revoked=item.id if cmd == "!stop" else None)
        if cmd == "!start" and s.consent == "on":
            if int(item.id) <= self.revocation:
                return
            s.revoked = False
        if await s.notice(reply):
            if reply == PRIVACY:
                self.informed = True
            elif cmd in ("!reset", "!erase"):
                self.prompt = cmd, time.monotonic()
