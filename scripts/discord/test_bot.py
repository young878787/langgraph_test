import asyncio
import hashlib
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fixtures import ROOT, appraiser
import discord
import main

from agent import logger
from agent.config import AgentConfig
from agent.llm.providers import ProviderError
from agent.discord_bot.database import Database, Receipt
from agent.discord_bot.gateway import Gateway, exclusive, settings
from agent.discord_bot.inbox import Inbox, PRIVACY
from agent.discord_bot.session import BotSession
from agent.perception.rushia_appraisal import Appraiser
from agent.runtime.replay import Replies, START, fixture

BINDING = (11, 22, 33)


def message(key, text, *, author=11, bot=False, channel=33, **changes):
    data = dict(id=key, content=text, guild=None, webhook_id=None, type=discord.MessageType.default,
                created_at=datetime.fromtimestamp(START), channel=Mock(spec=discord.DMChannel, id=channel),
                author=SimpleNamespace(id=author, bot=bot, name="同名"))
    return SimpleNamespace(**{**data, **changes})


def hashes():
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in (ROOT / "data").glob("*.json")}


class FakeSender:
    def __init__(self):
        self.sent = []
        self.count = 0
        self.at = START + 2
        self.codes = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()

    async def send(self, text, key, valid, cancel):
        if cancel.is_set() or not valid():
            return None, "cancelled"
        self.sent.append(text)
        self.count += 1
        self.started.set()
        await self.release.wait()
        code = self.codes.pop(0) if self.codes else "ok"
        if code != "ok":
            return None, code
        return Receipt(str(10000+self.count), text, self.at), code


class Service(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.before = hashes()
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.now = START
        self.sender = FakeSender()
        self.provider = Replies()
        self.config = AgentConfig(backend="mock")
        self.path = Path(self.tmp) / "chat.sqlite3"
        self.gateway = Gateway()
        self.metrics = []
        self.addAsyncCleanup(self.finish)
        await self.open()

    async def open(self):
        self.db = Database(self.path)
        saved = await self.db.call(self.db.open, BINDING, self.config, self.now)
        self.s = BotSession(self.config, saved, self.db, self.sender,
                            lambda event, **kw: self.metrics.append((event, kw)),
                            clock=lambda: self.now, appraiser=appraiser(), provider=self.provider,
                            organizer=fixture, generate=lambda *args: dict(response="今天好嗎？",response_outcome="ok"))
        self.loop = Inbox(self.s, BINDING, ("fake-token", "fake-key"))
        self.gateway.inbox = self.loop
        self.gateway.dispatch("ready")
        await self.step()

    async def finish(self):
        await self.db.close()
        self.assertEqual(hashes(), self.before)
        self.assertNotRegex(str(self.metrics), "fake-token|fake-key|private-marker")

    def push(self, key, text, **kwargs):
        self.gateway.dispatch("message", message(key, text, **kwargs))

    async def step(self):
        item = await asyncio.wait_for(self.loop.receive(), 1)
        await self.loop.process(item)

    async def drain(self):
        while (self.loop.stop or self.loop.invalid or not self.loop.queue.empty()
               or self.loop.lost or self.loop.busy or self.s.dialogue.connected != self.s.online):
            await self.step()

    async def start(self):
        self.push(1, "說明")
        await self.drain()
        self.assertIn(PRIVACY, self.sender.sent[-1])
        self.push(2, "!start")
        await self.drain()
        self.assertTrue(self.s.allowed())

    async def test_no_early_grant_or_queued_replay(self):
        # Windows 的 monotonic 約 15 毫秒才跳一次，同一刻的先後不能靠它判斷。
        with patch("agent.discord_bot.inbox.time.monotonic", return_value=time.monotonic()):
            self.push(1, "private-marker")
            self.push(2, "!start")
            self.push(2, "!start")
            self.assertEqual(self.loop.queue.qsize(), 2)
            await self.drain()
            self.assertEqual(self.s.consent, "off")
        self.push(3, "!start")
        await self.drain()
        self.assertTrue(self.s.allowed())

    async def test_paused_contact_survives_restart(self):
        await self.start()
        self.sender.codes = ["unknown"]
        self.push(3, "嗨")
        await self.drain()
        await self.db.close(True)
        await self.open()
        self.assertFalse(self.s.allowed())
        self.push(4, "回來了")
        await self.drain()
        self.assertTrue(self.s.allowed())

    async def test_proactive_reason_and_asked_once_after_restart(self):
        await self.start()
        self.s.tracks = [dict(what="追蹤",status="open",quote="好",said_at=START-5,
                              ask_after=START-1,asked_at=None)]
        self.s.life = replace(self.s.life, contact=self.now)
        await self.s.prepare()
        await self.s.deliver()
        self.assertEqual(self.s.tracks[0]["asked_at"],START)
        self.assertEqual(sum(m.get("purpose") == "proactive" for _, m in self.metrics), 1)
        for _ in range(2):
            await self.db.close(True)
            await self.open()
            self.assertEqual(self.s.tracks[0]["asked_at"],START)
            self.assertEqual(self.s.life.unanswered,1)
            self.assertEqual(self.s.state["conversation_history"][-1]["content"],"今天好嗎？")

    async def test_offline_replay_does_not_authorize_an_older_start(self):
        await self.start()
        self.push(5,"!stop")
        await self.drain()
        await self.db.close(True)
        await self.open()
        self.push(4,"!start")
        await self.drain()
        self.assertFalse(self.s.allowed())

    async def test_failed_model_is_private_and_next_turn_runs(self):
        await self.start()
        error = Path(self.tmp) / "error.log"
        self.enterContext(patch.object(logger, "ERROR_LOG",error))
        sink = logger.error_sink.set(lambda kind: self.s.audit("error", error=kind))
        stream = self.provider.stream
        try:
            self.provider.stream = Mock(side_effect=ProviderError("private-marker fake-key fake-token"))
            self.push(3,"private-marker")
            await self.drain()
        finally:
            logger.error_sink.reset(sink)
            self.provider.stream = stream
        self.assertFalse(error.exists())
        self.assertEqual(self.s.outcome,"failed")
        self.assertFalse(self.s.state["conversation_history"])
        self.assertTrue(self.s.state["affect"].can_vent)
        self.assertTrue(any(e == "error" for e, _ in self.metrics))
        self.assertNotRegex(str(self.sender.sent), "fake-key|fake-token|private-marker")
        self.assertIn(b"private-marker", self.path.read_bytes())
        self.assertNotIn(b"fake-token", self.path.read_bytes())
        self.push(4,"第二輪")
        await self.drain()
        self.assertEqual(self.s.outcome,"ok")

    async def test_filters_and_consent(self):
        for i, kw in enumerate([dict(author=12),dict(author=22),dict(bot=True),dict(webhook_id=42),
                                dict(guild=object()),dict(channel=99),dict(type=discord.MessageType.pins_add)]):
            self.push(50+i,"private-marker", **kw)
        self.loop.accept(SimpleNamespace(**{**vars(message(99,"群組")), "channel":Mock(spec=discord.GroupChannel,id=33)}))
        self.push(60,"  ", attachments=[object()])
        self.push(61,"fake-key")
        self.gateway.dispatch("message_edit", message(62,"a"), message(62,"b"))
        self.assertEqual(self.loop.queue.qsize(), 0)
        self.assertFalse(self.s.seen)
        self.push(63, "private-marker")
        await self.drain()
        self.assertEqual(self.provider.index, 0)
        self.assertEqual(self.s.turn, 0)
        self.assertIsNone(self.s.life.last_interaction)
        self.assertNotIn(b"private-marker", self.path.read_bytes())
        self.assertIsNone(self.s.delay())

    async def test_real_loop_dedup_order_restart_and_cli_isolation(self):
        await self.start()
        lines = ["quit", "exit", "hist", "reset", "reset"] + [f"第{i}輪" for i in range(20)]
        task = asyncio.create_task(self.loop.run())
        try:
            for i, text in enumerate(lines, 10):
                self.push(i, text, attachments=[object()])
                self.push(i, text)
            await asyncio.wait_for(self.loop.queue.join(), 15)
            self.assertEqual(self.provider.index, 25)
            self.assertEqual(self.loop.unread, 0)
        finally:
            self.loop.shutdown()
            await asyncio.wait_for(task, 2)
        await self.db.close(True)
        self.now += 43200
        await self.open()
        self.assertEqual([m["content"] for m in self.s.state["conversation_history"]
                          if m["role"]=="user"], lines[-20:])
        self.push(10,"quit")
        self.push(2,"!start")
        self.assertEqual(self.loop.queue.qsize(), 0)
        self.assertIsNone(self.s.line.since)
        self.assertTrue(self.s.allowed())

    async def test_full_stop_then_older_start_and_replay(self):
        await self.start()
        for i in range(32):
            self.push(i+3, "!start" if i == 0 else "文字")
        self.push(35,"拒收")
        self.assertNotIn("35", self.s.seen)
        self.assertEqual(self.loop.unread, 32)
        self.push(36,"!stop")
        self.assertFalse(self.s.allowed())
        await self.step()
        self.assertEqual(self.s.consent, "quiet")
        await self.step()
        await self.step()
        self.assertEqual(self.s.consent, "quiet")
        self.assertEqual(self.loop.unread, 31)
        self.assertTrue(self.loop.busy)
        self.push(36,"!stop")
        self.assertIsNone(self.loop.stop)

    async def test_stop_chat_start_read_reset_and_delete(self):
        await self.start()
        self.push(3,"!stop")
        self.push(4,"嗨")
        await self.drain()
        self.assertEqual(self.s.consent, "quiet")
        self.assertGreater(self.s.delay(), 300)
        self.assertEqual(self.s.dialogue.answered, START + 2)
        self.assertEqual(self.s.hook.pending, [(START,"嗨")])
        self.push(5,"!start")
        self.push(6,"你好")
        await self.drain()
        self.assertTrue(self.s.allowed())
        at = self.s.dialogue.answered
        for i, cmd in enumerate(("!hist","!tracks","!privacy","!status"),7):
            self.push(i,cmd)
        await self.drain()
        self.assertEqual(self.s.dialogue.answered, at)
        self.assertEqual(self.s.line.since, at)
        self.s.tracks = [dict(what="追蹤",status="open",quote="好",said_at=START,ask_after=None,asked_at=None)]
        self.push(11, "!forget 2")
        await self.drain()
        self.assertTrue(self.s.tracks)
        self.push(12, "!forget 1")
        self.push(13, "!reset")
        await self.drain()
        self.assertFalse(self.s.tracks)
        self.loop.prompt = "!reset", time.monotonic()-31
        self.push(14, "!reset confirm")
        await self.drain()
        self.assertTrue(self.s.turn)
        self.push(15, "!reset")
        await self.drain()
        self.push(16, "!reset confirm")
        await self.drain()
        self.assertFalse(self.s.state["conversation_history"])
        self.push(17, "!erase")
        await self.drain()
        self.push(18, "!erase confirm")
        await self.step()
        await self.step()
        self.assertTrue(self.loop.erase and self.loop.closing)

    async def test_disconnect_replay_then_ready(self):
        await self.start()
        for i, event in enumerate(("resumed", "ready"), 10):
            self.gateway.dispatch("disconnect")
            self.assertFalse(self.s.allowed())
            self.push(i, "!stop")
            self.gateway.dispatch(event)
            self.gateway.dispatch(event)
            await self.drain()
            self.assertFalse(self.s.allowed())
        self.assertEqual(sum(e.name=="dialogue.user_returned" for e in self.s.events), 3)
        self.assertEqual(sum(e.name=="dialogue.user_left" for e in self.s.events), 2)
        self.assertIsNone(self.s.life.last_interaction)

    async def test_partial_and_unknown(self):
        await self.start()
        self.provider.stream = lambda *args: iter(["先說。"+"文"*2000+"後段。"])
        self.sender.codes = ["ok","unknown"]
        self.push(3, "嗨")
        await self.drain()
        self.assertEqual(self.s.outcome, "partial")
        self.assertEqual(self.s.state["conversation_history"][-1]["content"], "先說。")
        self.assertFalse(self.s.allowed())
        self.assertIsNone(self.s.line.since)
        self.assertEqual(sum(e.name=="dialogue.reply_failed" for e in self.s.events),1)
        self.sender.codes = ["forbidden"]
        self.push(4,"第二次")
        await self.drain()
        self.assertEqual(len(self.s.state["conversation_history"]), 2)
        self.assertEqual(self.s.consent,"quiet")

    async def contact(self):
        await self.start()
        self.s.life = replace(self.s.life, contact=self.now)
        await self.s.prepare()
        self.sender.started.clear()

    async def test_revoke_while_preparing_post(self):
        await self.contact()
        reached,release = asyncio.Event(),asyncio.Event()
        call = self.db.call

        async def blocked(fn,*args,**kwargs):
            result = await call(fn,*args,**kwargs)
            if fn == self.db.before:
                reached.set()
                await release.wait()
            return result

        self.db.call = blocked
        task = asyncio.create_task(self.s.deliver())
        await asyncio.wait_for(reached.wait(), 2)
        self.push(3,"!stop")
        release.set()
        await task
        self.assertFalse(self.sender.started.is_set())
        self.assertEqual(self.s.life.unanswered, 0)
        self.assertGreater(self.s.life.contact,self.now)

    async def test_in_flight_finishes_once(self):
        await self.contact()
        self.sender.release.clear()
        task = asyncio.create_task(self.s.deliver())
        await asyncio.wait_for(self.sender.started.wait(), 2)
        self.push(3,"新文字")
        self.sender.release.set()
        await task
        self.assertEqual(self.s.life.unanswered,1)
        self.assertEqual(len(self.s.state["conversation_history"]), 1)
        await self.drain()
        self.assertEqual(self.s.life.unanswered,0)
        self.assertEqual(len(self.s.state["conversation_history"]), 3)

    async def test_real_appraisal_fake_platform(self):
        scorer = Appraiser()
        self.addCleanup(scorer.close)
        self.assertEqual(await asyncio.to_thread(scorer.warm_up), "")
        from agent.graph import build_graph
        self.s.graph = build_graph(self.config, appraiser=scorer, clock=self.s.clock,
                                   provider=self.provider, deliver=self.s.delivery)
        await self.start()
        self.push(3, "明天下午三點要面試")
        await self.drain()
        self.assertFalse(self.s.state["appraisal_error"])
        self.assertEqual(len(self.s.state["affect_deltas"]), 6)
        self.assertEqual(self.s.state["response"], self.sender.sent[-1])
        self.assertTrue(self.s.state["performance_output"])

    async def test_sleep_and_three_confirmed_contacts(self):
        await self.start()
        self.push(3, "嗨")
        await self.drain()
        self.s.discard()
        self.now += 3*3600
        self.s.life = replace(self.s.life, contact=self.now)
        await self.s.prepare()
        await self.s.deliver()
        self.assertTrue(self.s.life.asleep)
        self.assertEqual(self.s.life.unanswered, 0)
        self.now += 8*3600
        for i in range(3):
            self.s.generate = lambda *args, i=i: dict(response=f"今天第{i}次看窗外。", response_outcome="ok")
            self.s.life = replace(self.s.life, contact=self.now)
            await self.s.prepare()
            await self.s.deliver()
            self.assertEqual(self.s.life.unanswered, i+1)
        self.assertIsNone(self.s.life.contact)
        self.push(4,"回來了")
        await self.drain()
        self.assertEqual(self.s.life.unanswered,0)

    async def test_held_line_loses_track(self):
        await self.start()
        self.s.tracks = [dict(what="追蹤",status="open",quote="好",said_at=START-5,
                              ask_after=START-1,asked_at=None)]
        self.s.life = replace(self.s.life, contact=self.now)
        await self.s.prepare()
        self.s.tracks.clear()
        self.assertIsNone(await self.s.deliver())
        self.assertEqual(self.s.life.unanswered,0)
        self.assertEqual(self.s.decisions[-1][1],"追蹤事項已不能問")

    async def test_cancel_generation_after_organizing_then_restart(self):
        await self.start()
        self.push(3, "已整理的原話")
        await self.drain()
        self.now += 2
        await self.s.prepare()
        self.assertFalse(self.s.hook.pending)
        self.now += 35
        started = asyncio.Event()

        async def generating(*args):
            started.set()
            await asyncio.Event().wait()

        with patch("agent.runtime.loop.run_background", generating):
            task = asyncio.create_task(self.s.prepare())
            self.loop.background = task
            await asyncio.wait_for(started.wait(), 2)
            self.push(4, "新的原話")
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.loop.background = None
        await self.drain()
        self.assertEqual(self.s.hook.pending, [(START,"新的原話")])
        await self.db.close(True)
        await self.open()
        self.assertEqual(self.s.hook.pending, [(START,"新的原話")])

    async def test_new_text_during_preflight_and_read_only(self):
        await self.contact()
        self.push(3,"!hist")
        await self.drain()
        self.assertTrue(self.s.ready)
        cancel = self.s.cancel
        self.push(4,"嗨")
        self.assertTrue(cancel.is_set())
        await self.drain()
        self.assertFalse(self.s.ready)
        self.assertEqual(self.s.life.unanswered,0)

    def plan(self, *beats, promises=()):
        self.s.hook.organize = lambda ask: (
            dict(quiet=False, thread="露西亞在看書", promises=list(promises), beats=list(beats)), ask.tracks)

    async def advance(self, seconds):
        end = self.now + seconds
        while (wait := self.s.delay()) is not None and self.now + wait <= end:
            self.now += wait
            await self.s.prepare()
            await self.s.deliver()
        self.now = self.sender.at = end

    def spoken(self):
        return [m for m in self.s.state["conversation_history"] if "event" in m]

    def reasons(self):
        return [m["reason"] for e, m in self.metrics if e == "decision"]

    async def test_note_is_shown_but_never_saved(self):
        """V10：旁白和台詞同一則送出，回執、歷史、!hist、提示詞與日誌都沒有旁白。"""
        unique = "露西亞轉著獨一無二的筆"
        await self.start()
        seen = []
        generate = self.s.generate
        self.s.generate = lambda state, config: seen.append(str(state)) or generate(state, config)
        self.push(3, "嗨")
        await self.drain()
        self.plan(dict(after=45, do="說筆", note=unique))
        await self.advance(48)
        self.assertEqual(self.sender.sent[-1], f"-# 過了一會兒 · {unique}\n今天好嗎？")
        self.assertEqual([m["content"] for m in self.spoken()], ["今天好嗎？"])
        self.plan(dict(after=45, do="說書"))
        self.push(4, "你在幹嘛")
        await self.drain()
        self.push(5, "!hist")
        await self.drain()
        self.assertIn("今天好嗎？", self.sender.sent[-1])
        await self.db.close(True)
        await self.open()
        rows = await self.db.call(
            lambda: self.db.db.execute("SELECT content FROM parts UNION ALL SELECT content FROM turns").fetchall())
        self.assertEqual(sum(unique in s for s in self.sender.sent), 1)
        for text in (*[str(r[0]) for r in rows], *seen, str(self.metrics),
                     str(self.s.state["conversation_history"])):
            self.assertNotIn(unique, text)
        self.assertIn(("narration", dict(plain_note=False)), self.metrics)

    async def test_changed_platform_text_is_unknown(self):
        await self.start()
        self.push(3, "嗨")
        await self.drain()
        self.plan(dict(after=45, do="說筆", note="露西亞轉筆"))
        send = self.sender.send

        async def changed(*args):
            receipt, code = await send(*args)
            return replace(receipt, content="旁白和台詞都變了"), code

        self.sender.send = changed
        await self.advance(48)
        self.assertFalse(self.spoken())
        self.assertFalse(self.s.allowed())
        self.s.delay()
        self.assertEqual(self.reasons()[-1], "不會主動開口：送達結果不明")

    async def test_disabled_after_crash_is_explained_once(self):
        """V7"""
        await self.start()
        self.push(3, "嗨")
        await self.drain()
        await self.advance(5)
        await self.db.close(False)
        self.sender.sent.clear()
        self.metrics.clear()
        await self.open()
        for event in ("disconnect", "resumed"):
            self.gateway.dispatch(event)
            await self.drain()
        self.s.delay()
        warned = [t for t in self.sender.sent if "未正常關閉" in t]
        self.assertEqual(warned, ["【系統】主動聯絡因上次未正常關閉而暫停，傳 !start 恢復。"])
        self.assertNotIn("未正常關閉", str(self.s.state["conversation_history"]))
        self.assertIn("不會主動開口：上次未正常關閉", self.reasons())
        await self.advance(600)
        self.assertFalse(self.spoken())
        calls = self.s.hook.calls
        self.push(4, "!start")
        await self.drain()
        await self.advance(46)
        self.assertEqual(self.s.hook.calls, calls + 1)
        self.assertEqual(len(self.spoken()), 1)

    async def test_every_way_to_be_silent_has_a_reason(self):
        self.s.delay()
        self.assertEqual(self.reasons(), ["不會主動開口：尚未同意"])
        await self.start()
        self.push(3, "嗨")
        await self.drain()
        for action, reason in (
            (lambda: self.push(4, "!stop"), "主動功能已停用"),
            (lambda: self.push(5, "!start"), None),
            (lambda: self.gateway.dispatch("disconnect"), "離線"),
        ):
            before = len(self.reasons())
            action()
            await self.drain()
            for _ in range(3):
                self.s.delay()
            new = [r for r in self.reasons()[before:] if r.startswith("不會主動開口")]
            self.assertEqual(new, [f"不會主動開口：{reason}"] if reason else [])

    async def test_disconnect_keeps_the_line(self):
        await self.start()
        self.push(3, "嗨")
        await self.drain()
        self.s.generate = lambda *args: dict(response=f"第{self.sender.count}件事。", response_outcome="ok")
        await self.advance(10)
        for away, spoken, reason in ((20, 1, None), (400, 1, "逾期跳過")):
            self.gateway.dispatch("disconnect")
            await self.drain()
            await self.advance(away)
            before = len(self.reasons())
            self.gateway.dispatch("resumed")
            await self.drain()
            await self.advance(20)
            self.assertEqual(len(self.spoken()), spoken)
            self.assertEqual("逾期跳過" in self.reasons()[before:], bool(reason))
        await self.advance(300)
        self.assertGreater(len(self.spoken()), 1)

    async def test_promise_waits_for_reconnect_but_not_after_unknown(self):
        quote = "十分鐘後叫你。"
        for code, sent in (("ok", 1), ("unknown", 1)):
            with self.subTest(code):
                await self.start() if not self.s.allowed() else None
                self.provider.stream = lambda *args: iter([quote])
                self.push(int(time.monotonic_ns()), "想睡一下")
                await self.drain()
                self.plan(promises=[dict(id=0, what="叫醒", quote=quote, minutes=10)])
                await self.advance(5)
                self.assertEqual(len(self.s.line.promises), 1)
                self.gateway.dispatch("disconnect")
                await self.drain()
                await self.advance(700)
                self.assertEqual(len(self.s.line.promises), 1)
                self.sender.sent.clear()
                self.sender.codes = [code]
                self.gateway.dispatch("resumed")
                await self.drain()
                await self.advance(5)
                self.assertEqual(len(self.sender.sent), sent)
                self.assertTrue(self.sender.sent[0].startswith("-# 11 分鐘後 · "))
                self.assertFalse(self.s.line.promises)
                self.s.paused = False
                await self.advance(60)
                due = [e for e in self.s.events if e.name == "life.promise_due"]
                self.assertEqual(len({e.turn_id for e in due}), len(due))
                self.assertEqual(sum("11 分鐘後" in t for t in self.sender.sent), sent)
                self.s.state["conversation_history"].clear()

    async def test_quiet_mode_still_keeps_old_words(self):
        """停用時不安排開口，原話快放不下才整理追蹤。"""
        await self.start()
        self.push(3, "!stop")
        for i in range(15):
            self.push(10 + i, f"第{i}句")
        await self.drain()
        self.assertEqual(self.s.delay(), 0)
        await self.advance(600)
        self.assertEqual(self.s.hook.calls, 1)
        self.assertFalse(self.s.hook.pending)
        self.assertFalse(self.spoken())

    async def test_storage_error_stops_loop(self):
        await self.start()
        self.db.commit = Mock(side_effect=sqlite3.OperationalError("fake-key"))
        self.push(3,"!stop")
        with self.assertRaises(sqlite3.OperationalError):
            await self.loop.run()
        self.assertFalse(self.s.allowed())
        self.assertNotIn("停止",self.sender.sent[-1])


class Startup(unittest.TestCase):
    def test_backend_and_flags(self):
        env = dict(DISCORD_OWNER_ID="11", DISCORD_BOT_TOKEN="fake-token", AI_MODEL="test",
                   AI_API_URL="https://example.invalid", LLM_BACKEND="vllm")
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(settings()[1], 11)
        for overrides in (dict(LLM_BACKEND="mock"),dict(LLM_BACKEND=""),dict(DISCORD_OWNER_ID="bad"),
                          dict(AI_API_URL="http://external.invalid"), dict(DISCORD_BOT_TOKEN="")):
            with patch.dict(os.environ, {**env, **overrides}, clear=True), self.assertRaises(ValueError):
                settings()
        with patch.object(sys, "argv", ["main.py", "--discord", "--continuous"]), patch.object(main, "init_logs") as logs:
            with self.assertRaises(SystemExit):
                main.main()
            logs.assert_not_called()

    @unittest.skipUnless(sys.platform == "win32", "Windows 程序鎖")
    def test_lock(self):
        with tempfile.TemporaryDirectory() as tmp, exclusive(Path(tmp)):
            with self.assertRaises(OSError), exclusive(Path(tmp)):
                self.fail("重複啟動")


if __name__ == "__main__":
    unittest.main()
