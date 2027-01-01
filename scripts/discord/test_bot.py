import asyncio
import hashlib
import itertools
import os
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import cluster
from fixtures import ROOT, appraiser
import discord
import main
import psycopg

from agent import logger
from agent.config import AgentConfig
from agent.llm.providers import ProviderError
from agent.discord_bot.audit import Audit
from agent.discord_bot.database import Database, Receipt
from agent.discord_bot.gateway import Gateway, exclusive, settings
from agent.discord_bot.inbox import Inbox
from agent.discord_bot.session import BotSession
from agent.perception.rushia_appraisal import Appraiser
from agent.runtime import replay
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
        # 替身每次只排一拍。
        self.enterContext(patch.object(replay, "SLOTS", ("short",)))
        self.now = START
        self.sender = FakeSender()
        self.provider = Replies()
        self.config = AgentConfig(backend="mock")
        self.url = cluster.database()
        self.gateway = Gateway()
        self.metrics = []
        self.addAsyncCleanup(self.finish)
        await self.open()

    async def open(self):
        self.db = Database(self.url)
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

    def stored(self):
        """資料庫裡所有列的文字。"""
        with psycopg.connect(self.url) as db:
            tables = [name for name, in db.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname='public'").fetchall()]
            return "".join(str(db.execute(f"SELECT t::text FROM {name} t").fetchall()) for name in tables)

    def push(self, key, text, **kwargs):
        self.gateway.dispatch("message", message(key, text, **kwargs))

    async def step(self):
        item = await asyncio.wait_for(self.loop.receive(), 1)
        await self.loop.process(item)

    async def drain(self):
        while (self.loop.invalid or not self.loop.queue.empty()
               or self.loop.lost or self.loop.busy or self.s.dialogue.connected != self.s.online):
            await self.step()

    async def test_paused_contact_survives_restart(self):
        self.sender.codes = ["unknown"]
        self.push(3, "嗨")
        await self.drain()
        await self.db.close()
        await self.open()
        self.assertFalse(self.s.allowed())
        self.push(4, "回來了")
        await self.drain()
        self.assertTrue(self.s.allowed())

    async def test_proactive_reason_and_asked_once_after_restart(self):
        self.s.tracks = [dict(what="追蹤",status="open",quote="好",said_at=START-5,
                              ask_after=START-1,asked_at=None)]
        self.contact_at(self.now)
        await self.s.prepare()
        await self.s.deliver()
        self.assertEqual(self.s.tracks[0]["asked_at"],START)
        self.assertEqual(sum(m.get("purpose") == "proactive" for _, m in self.metrics), 1)
        for _ in range(2):
            await self.db.close()
            await self.open()
            self.assertEqual(self.s.tracks[0]["asked_at"],START)
            self.assertEqual(self.s.life.unanswered,1)
            self.assertEqual(self.s.state["conversation_history"][-1]["content"],"今天好嗎？")

    async def test_failed_model_is_private_and_next_turn_runs(self):
        error = Path(self.enterContext(tempfile.TemporaryDirectory())) / "error.log"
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
        self.assertIn("private-marker", self.stored())
        self.assertNotIn("fake-token", self.stored())
        self.push(4,"第二輪")
        await self.drain()
        self.assertEqual(self.s.outcome,"ok")

    async def test_events_are_stored_and_a_broken_log_does_not_stop_chat(self):
        """V8：運行紀錄寫進 events；寫不進去時對話照常。"""
        bad = cluster.database(empty=True)
        for key, url, failed in ((3, self.url, False), (4, bad, True)):
            audit = Audit(url, lambda: self.now)
            self.s.audit = lambda event, audit=audit, **kw: (self.metrics.append((event, kw)), audit(event, **kw))
            self.metrics.clear()
            self.push(key, "嗨")
            with patch("sys.stderr"):
                await self.drain()
                await self.advance(2)
                await self.s.flush()
                await asyncio.to_thread(audit.close)
            self.assertEqual((self.s.outcome, audit.failed), ("ok", failed))
        with psycopg.connect(self.url) as db:
            stored = [name for name, in db.execute("SELECT event FROM events ORDER BY id").fetchall()]
            score, raw = db.execute("SELECT data->>'score',data->>'raw' FROM events WHERE event='plan' LIMIT 1").fetchone()
        self.assertTrue({"received", "first_receipt", "sent", "settled", "completed", "plan"} <= set(stored))
        self.assertEqual((0 <= float(score) <= 1, stored.count("plan")), (True, 2))
        self.assertIsNotNone(raw)

    async def test_filters(self):
        for i, kw in enumerate([dict(author=12),dict(author=22),dict(bot=True),dict(webhook_id=42),
                                dict(guild=object()),dict(channel=99),dict(type=discord.MessageType.pins_add)]):
            self.push(50+i,"private-marker", **kw)
        self.loop.accept(SimpleNamespace(**{**vars(message(99,"群組")), "channel":Mock(spec=discord.GroupChannel,id=33)}))
        self.push(60,"  ", attachments=[object()])
        self.push(61,"fake-key")
        self.gateway.dispatch("message_edit", message(62,"a"), message(62,"b"))
        self.assertEqual(self.loop.queue.qsize(), 0)
        self.assertFalse(self.s.seen)
        self.assertEqual(self.provider.index, 0)
        self.assertEqual(self.s.turn, 0)
        self.assertIsNone(self.s.life.last_interaction)
        self.assertNotIn("private-marker", self.stored())

    async def test_real_loop_dedup_order_restart_and_cli_isolation(self):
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
        await self.db.close()
        self.now += 43200
        await self.open()
        self.assertEqual([m["content"] for m in self.s.state["conversation_history"]
                          if m["role"]=="user"], lines[-20:])
        self.push(10,"quit")
        self.assertEqual(self.loop.queue.qsize(), 0)
        self.assertIsNone(self.s.line.since)
        self.assertTrue(self.s.allowed())

    async def test_full_queue_rejects_and_can_resend(self):
        for i in range(32):
            self.push(i+3, "文字")
        self.push(35,"拒收")
        self.assertNotIn("35", self.s.seen)
        self.assertEqual(self.loop.unread, 32)
        self.assertTrue(self.loop.busy)
        await self.step()
        await self.step()
        self.assertEqual(self.loop.unread, 31)
        self.push(35,"重送")
        self.assertIn("35", self.s.seen)

    async def test_first_message_status_and_immediate_reset(self):
        """第一則就直接聊天，!reset 不必確認，已刪除的指令不影響對話。"""
        self.push(3,"嗨")
        await self.drain()
        self.assertEqual(self.provider.index, 1)
        self.assertEqual(self.s.hook.pending, [(START,"嗨")])
        at = self.s.dialogue.answered
        self.push(4,"!status")
        await self.drain()
        self.assertIn("主動聯絡開", self.sender.sent[-1])
        for i, cmd in enumerate(("!start","!stop","!privacy","!hist","!tracks","!forget 1","!erase"),5):
            self.push(i,cmd)
            await self.drain()
            self.assertIn("未知指令", self.sender.sent[-1])
        self.assertTrue(self.s.allowed())
        self.assertEqual((self.s.dialogue.answered, self.s.line.since), (at, at))
        self.s.tracks = [dict(what="追蹤",status="open",quote="好",said_at=START,ask_after=None,asked_at=None)]
        self.push(20, "!reset")
        await self.drain()
        self.assertFalse(self.s.tracks or self.s.state["conversation_history"] or self.s.hook.pending)
        self.push(21, "!status")
        await self.drain()
        self.assertIn("主動聯絡關（還沒有對話）", self.sender.sent[-1])
        await self.db.close()
        await self.open()
        self.assertFalse(self.s.state["conversation_history"])
        self.push(22, "你好")
        await self.drain()
        await self.next_line()
        self.assertEqual(len(self.spoken()), 1)

    async def test_disconnect_replay_then_ready(self):
        for i, event in enumerate(("resumed", "ready"), 10):
            self.gateway.dispatch("disconnect")
            self.assertFalse(self.s.allowed())
            self.push(i, "!status")
            self.gateway.dispatch(event)
            self.gateway.dispatch(event)
            await self.drain()
            self.assertTrue(self.s.allowed())
        self.assertEqual(sum(e.name=="dialogue.user_returned" for e in self.s.events), 3)
        self.assertEqual(sum(e.name=="dialogue.user_left" for e in self.s.events), 2)
        self.assertIsNone(self.s.life.last_interaction)

    async def test_partial_and_unknown(self):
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
        self.assertFalse(self.s.allowed())
        self.push(5,"第三次")
        await self.drain()
        self.assertTrue(self.s.allowed())

    async def test_forbidden_line_resumes_on_next_message(self):
        await self.contact()
        self.sender.codes = ["forbidden"]
        await self.s.deliver()
        self.s.delay()
        self.assertEqual(self.reasons()[-1], "不會主動開口：上次送件失敗或結果不明")
        await self.db.close()
        await self.open()
        self.assertFalse(self.s.allowed())
        self.push(3,"嗨")
        await self.drain()
        await self.next_line()
        self.assertEqual(len(self.spoken()), 1)

    def contact_at(self, at):
        """把長聯絡改到指定時刻，原本那筆記為改期。"""
        if self.s.life.contact is not None:
            self.s.ended("life.contact_due", self.s.life.contact, "測試改期")
        self.s.life = replace(self.s.life, contact=at)

    async def contact(self):
        self.contact_at(self.now)
        await self.s.prepare()
        self.sender.started.clear()

    async def test_new_text_while_preparing_post(self):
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
        self.push(3,"新文字")
        release.set()
        await task
        self.assertFalse(self.sender.started.is_set())
        self.assertEqual(self.s.life.unanswered, 0)
        await self.drain()
        self.assertGreater(self.s.life.contact,self.now)

    async def actions(self):
        return await self.db.call(lambda: self.db.db.execute("SELECT * FROM actions ORDER BY id").fetchall())

    async def test_long_beat_fires_from_the_database(self):
        """V1：只排一拍長的，重開後仍在 10～20 分鐘之間說出，那一列標成說了。"""
        self.push(3, "嗨")
        await self.drain()
        start = self.now
        self.plan(dict(slot="long", pace="long", do="說筆", note="筆轉了又轉"))
        await self.advance(5)
        await self.db.close()
        await self.open()
        await self.advance(start + 590 - self.now)
        self.assertFalse(self.spoken())
        await self.advance(start + 1215 - self.now)
        self.assertEqual(len(self.spoken()), 1)
        beat = next(r for r in await self.actions() if r["kind"] == "life.silence_due")
        self.assertEqual((beat["status"], beat["reason"]), ("sent", None))
        self.assertTrue(600 <= beat["due"] - start <= 1205, beat["due"] - start)

    async def test_new_text_cancels_at_every_stage(self):
        """V3：排定、備稿、送件前、送件中收到新訊息。還沒送的舊拍與長聯絡都取消並有原因，承諾留著。"""
        quote = "一分鐘後叫你。"
        plans = {"life.silence_due": dict(beats=[dict(slot="short", do=do) for do in ("說筆", "說書")]),
                 "life.promise_due": dict(promises=[dict(id=0, what="叫醒", quote=quote, minutes=1)])}
        for kind, stage in itertools.product(plans, ("排定", "備稿", "送件前", "送件中")):
            with self.subTest(kind, stage=stage):
                await self.db.close()
                self.url, self.sender, self.now = cluster.database(), FakeSender(), START
                await self.open()
                self.provider.stream = lambda *args: iter([quote])
                self.push(3, "嗨")
                await self.drain()
                self.plan(*plans[kind].get("beats", ()), promises=plans[kind].get("promises", ()))
                await self.advance(2)
                old = [r for r in await self.actions() if r["status"] == "pending"]
                self.assertEqual(len(old), 3 if kind == "life.silence_due" else 2)
                if stage != "排定":
                    self.now = self.s.upcoming(self.now)[1]
                    await self.s.prepare()
                    self.assertEqual(self.s.ready[0], "")
                self.sender.sent.clear()
                self.sender.started.clear()
                task = await self.deliver_until(stage) if stage.startswith("送件") else None
                self.push(4, "新文字")
                self.sender.release.set()
                if task:
                    await task
                await self.drain()
                sending = stage == "送件中"
                self.assertEqual(sum(text.startswith("-# ") for text in self.sender.sent), int(sending))
                rows = {r["id"]: r for r in await self.actions()}
                first = next(r["id"] for r in old if r["kind"] == kind)
                for key in (r["id"] for r in old):
                    row = rows[key]
                    self.assertEqual((row["status"], row["reason"]),
                                     ("sent", None) if sending and key == first else
                                     ("pending", None) if row["kind"] == "life.promise_due" else
                                     ("dropped", "你開口了"), row["kind"])

    async def deliver_until(self, stage):
        """送到一半停住：送件前是已存檔但還沒送，送件中是平台還沒回覆。"""
        if stage == "送件中":
            self.sender.release.clear()
            task = asyncio.create_task(self.s.deliver())
            await asyncio.wait_for(self.sender.started.wait(), 2)
            return task
        reached, release, call = asyncio.Event(), self.sender.release, self.db.call
        release.clear()

        async def blocked(fn, *args, **kwargs):
            result = await call(fn, *args, **kwargs)
            if fn == self.db.before and not reached.is_set():
                reached.set()
                await release.wait()
            return result

        self.db.call = blocked
        task = asyncio.create_task(self.s.deliver())
        await asyncio.wait_for(reached.wait(), 2)
        return task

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
        self.push(3, "明天下午三點要面試")
        await self.drain()
        self.assertFalse(self.s.state["appraisal_error"])
        self.assertEqual(len(self.s.state["affect_deltas"]), 6)
        self.assertEqual(self.s.state["response"], self.sender.sent[-1])
        self.assertTrue(self.s.state["performance_output"])

    async def test_sleep_and_three_confirmed_contacts(self):
        self.push(3, "嗨")
        await self.drain()
        self.s.discard("測試")
        self.now += 3*3600
        self.contact_at(self.now)
        await self.s.prepare()
        await self.s.deliver()
        self.assertTrue(self.s.life.asleep)
        self.assertEqual(self.s.life.unanswered, 0)
        self.now += 8*3600
        for i in range(3):
            self.s.generate = lambda *args, i=i: dict(response=f"今天第{i}次看窗外。", response_outcome="ok")
            self.contact_at(self.now)
            await self.s.prepare()
            await self.s.deliver()
            self.assertEqual(self.s.life.unanswered, i+1)
        self.assertIsNone(self.s.life.contact)
        self.push(4,"回來了")
        await self.drain()
        self.assertEqual(self.s.life.unanswered,0)

    async def test_held_line_loses_track(self):
        self.s.tracks = [dict(what="追蹤",status="open",quote="好",said_at=START-5,
                              ask_after=START-1,asked_at=None)]
        self.contact_at(self.now)
        await self.s.prepare()
        self.s.tracks.clear()
        self.assertIsNone(await self.s.deliver())
        self.assertEqual(self.s.life.unanswered,0)
        self.assertEqual(self.s.decisions[-1][1],"追蹤事項已不能問")

    async def test_cancel_generation_after_organizing_then_restart(self):
        self.push(3, "已整理的原話")
        await self.drain()
        self.now += 2
        await self.s.prepare()
        self.assertFalse(self.s.hook.pending)
        self.now = self.s.line.beats[0].due - 5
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
        await self.db.close()
        await self.open()
        self.assertEqual(self.s.hook.pending, [(START,"新的原話")])

    async def test_new_text_during_preflight_and_read_only(self):
        await self.contact()
        self.push(3,"!status")
        await self.drain()
        self.assertTrue(self.s.ready)
        cancel = self.s.cancel
        self.push(4,"嗨")
        self.assertTrue(cancel.is_set())
        await self.drain()
        self.assertFalse(self.s.ready)
        self.assertEqual(self.s.life.unanswered,0)

    async def next_line(self):
        """跑到短線的下一拍剛說完；第一次會先跑完編排。"""
        await self.advance(2)
        await self.advance(self.s.line.beats[0].due - self.now)

    def plan(self, *beats, promises=()):
        self.s.hook.organize = lambda ask: (
            dict(quiet=False, busy=False, thread="露西亞在看書", promises=list(promises), beats=list(beats)), ask.tracks)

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
        """V10：旁白和台詞同一則送出，回執、歷史、提示詞與日誌都沒有旁白。"""
        unique = "獨一無二的筆轉了又轉"
        seen = []
        generate = self.s.generate
        self.s.generate = lambda state, config: seen.append(str(state)) or generate(state, config)
        self.push(3, "嗨")
        await self.drain()
        self.plan(dict(slot="short", do="說筆", note=unique))
        await self.next_line()
        self.assertRegex(self.sender.sent[-1], f"^-# (過了一會兒|[12] 分鐘後) · {unique}\n今天好嗎？$")
        self.assertEqual([m["content"] for m in self.spoken()], ["今天好嗎？"])
        self.plan(dict(slot="short", do="說書"))
        self.push(4, "你在幹嘛")
        await self.drain()
        await self.db.close()
        await self.open()
        rows = await self.db.call(
            lambda: self.db.db.execute("SELECT content FROM parts UNION ALL SELECT content FROM turns").fetchall())
        self.assertEqual(sum(unique in s for s in self.sender.sent), 1)
        for text in (*[str(r["content"]) for r in rows], *seen, str(self.metrics),
                     str(self.s.state["conversation_history"])):
            self.assertNotIn(unique, text)
        self.assertIn(("narration", dict(plain_note=False)), self.metrics)
        self.assertIn(("model", dict(attempts=1, purpose="organize")), self.metrics)

    async def test_changed_platform_text_is_unknown(self):
        self.push(3, "嗨")
        await self.drain()
        self.plan(dict(slot="short", do="說筆", note="筆轉了又轉"))
        send = self.sender.send

        async def changed(*args):
            receipt, code = await send(*args)
            return replace(receipt, content="旁白和台詞都變了"), code

        self.sender.send = changed
        await self.next_line()
        self.assertFalse(self.spoken())
        self.assertFalse(self.s.allowed())
        self.s.delay()
        self.assertEqual(self.reasons()[-1], "不會主動開口：上次送件失敗或結果不明")

    async def test_restart_keeps_talking_without_commands(self):
        """重開後不必下指令就會開口。"""
        self.push(3, "嗨")
        await self.drain()
        await self.db.close()
        self.sender.sent.clear()
        await self.open()
        await self.next_line()
        self.assertEqual(len(self.spoken()), 1)
        self.assertEqual(len(self.sender.sent), 1)
        self.assertNotIn("【系統】", self.sender.sent[0])

    async def test_every_way_to_be_silent_has_a_reason(self):
        self.s.delay()
        self.assertEqual(self.reasons(), ["不會主動開口：還沒有對話"])
        self.push(3, "嗨")
        await self.drain()
        for action, reason in (
            (lambda: self.gateway.dispatch("disconnect"), "離線"),
            (lambda: self.gateway.dispatch("resumed"), None),
            (lambda: self.s.check_error("unknown"), "上次送件失敗或結果不明"),
            (lambda: self.push(4, "回來了"), None),
        ):
            before = len(self.reasons())
            action()
            await self.drain()
            for _ in range(3):
                self.s.delay()
            new = [r for r in self.reasons()[before:] if r.startswith("不會主動開口")]
            self.assertEqual(new, [f"不會主動開口：{reason}"] if reason else [])

    async def test_disconnect_keeps_the_line(self):
        self.push(3, "嗨")
        await self.drain()
        self.s.generate = lambda *args: dict(response=f"第{self.sender.count}件事。", response_outcome="ok")
        with patch.object(replay, "SLOTS", ("short", "short", "mid")):
            await self.advance(10)
        for late, spoken, reason in ((20, 1, None), (60, 1, "逾期跳過")):
            self.gateway.dispatch("disconnect")
            await self.drain()
            await self.advance(self.s.line.beats[0].due + late - self.now)
            before = len(self.reasons())
            self.gateway.dispatch("resumed")
            await self.drain()
            await self.advance(20)
            self.assertEqual(len(self.spoken()), spoken)
            self.assertEqual("逾期跳過" in self.reasons()[before:], bool(reason))
        await self.next_line()
        self.assertEqual(len(self.spoken()), 2)
        self.assertIsNone(self.s.line.since)

    async def test_promise_waits_for_reconnect_but_not_after_unknown(self):
        quote = "十分鐘後叫你。"
        for code, sent in (("ok", 1), ("unknown", 1)):
            with self.subTest(code):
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
                self.assertTrue(self.sender.sent[0].startswith("-# 11 分鐘後\n"))
                self.assertFalse(self.s.line.promises)
                self.s.paused = False
                await self.advance(60)
                due = [e for e in self.s.events if e.name == "life.promise_due"]
                self.assertEqual(len({e.turn_id for e in due}), len(due))
                self.assertEqual(sum("11 分鐘後" in t for t in self.sender.sent), sent)
                self.s.state["conversation_history"].clear()

    async def test_storage_error_stops_loop(self):
        self.db.commit = Mock(side_effect=psycopg.OperationalError("fake-key"))
        self.push(3,"!reset")
        with self.assertRaises(psycopg.OperationalError):
            await self.loop.run()
        self.assertFalse(self.sender.sent)


class Startup(unittest.TestCase):
    def test_backend_and_flags(self):
        env = dict(DISCORD_OWNER_ID="11", DISCORD_BOT_TOKEN="fake-token", AI_MODEL="test",
                   AI_API_URL="https://example.invalid", LLM_BACKEND="vllm",
                   DATABASE_URL="postgresql://rushia@127.0.0.1/rushia")
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(settings()[1], 11)
        for overrides in (dict(LLM_BACKEND="mock"),dict(LLM_BACKEND=""),dict(DISCORD_OWNER_ID="bad"),
                          dict(AI_API_URL="http://external.invalid"), dict(DISCORD_BOT_TOKEN=""),
                          dict(DATABASE_URL="")):
            with patch.dict(os.environ, {**env, **overrides}, clear=True), self.assertRaises(ValueError):
                settings()
        with patch.object(sys, "argv", ["main.py", "--discord", "--continuous"]), patch.object(main, "init_logs") as logs:
            with self.assertRaises(SystemExit):
                main.main()
            logs.assert_not_called()

    def test_lock(self):
        with tempfile.TemporaryDirectory() as tmp, exclusive(Path(tmp)):
            with self.assertRaises(OSError), exclusive(Path(tmp)):
                self.fail("重複啟動")


if __name__ == "__main__":
    unittest.main()
