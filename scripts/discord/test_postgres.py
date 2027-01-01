"""單一寫入者、結構版本與部署遷移。"""
import asyncio
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import cluster
import psycopg
from alembic import command
from fixtures import ROOT

from agent import postgres
from agent.config import AgentConfig
from agent.discord_bot import gateway
from agent.discord_bot.database import Database, Receipt, snapshot, storable
from agent.discord_bot.inbox import Inbox
from agent.events.life import Life
from agent.graph import new_state

sys.path.insert(0, str(ROOT / "scripts"))
import migrate

NOW = 1800000000.123456
BINDING = (11, 22, 33)
CONFIG = AgentConfig(backend="mock")


class Writer(unittest.TestCase):
    def setUp(self):
        self.url = cluster.database()
        self.db = Database(self.url)
        self.addCleanup(lambda: asyncio.run(self.db.close()))

    def refused(self, url, error):
        """不得登入 Discord。"""
        login = AsyncMock()
        with patch.object(gateway, "bind", login), patch.object(gateway, "Appraiser", Mock()):
            with self.assertRaises(error):
                asyncio.run(gateway.serve("token", 11, CONFIG, url, Mock()))
        login.assert_not_called()

    def test_second_writer_is_refused(self):
        self.db.open(BINDING, CONFIG, NOW)
        with patch.object(postgres, "lock", self.impatient):
            self.refused(self.url, psycopg.errors.LockNotAvailable)
        self.db._close()
        other = Database(self.url)
        other.connect()
        asyncio.run(other.close())

    @staticmethod
    def impatient(connection):
        connection.execute("SET lock_timeout='100ms'")
        connection.execute("SELECT pg_advisory_lock(%s)", (postgres.LOCK,))

    def test_wrong_version_or_no_server_never_logs_in(self):
        with psycopg.connect(self.url) as db:
            db.execute("UPDATE alembic_version SET version_num='old'")
        self.refused(self.url, ValueError)
        self.refused(cluster.database(empty=True), ValueError)
        self.refused("postgresql://rushia@127.0.0.1:1/rushia", psycopg.OperationalError)

    def test_fraction_and_unstorable_characters(self):
        state, rhythm, tracks, *_ = self.db.open(BINDING, CONFIG, NOW)
        tracks.append(dict(what="a\0b", quote="\ud83d", said_at=NOW, status="open", ask_after=None, asked_at=None))
        turn = self.db.receive("1", NOW, "嗨\0\ud83d")
        self.db.before(turn, "reply", NOW, 0, "n", dict(
            state, expression=Mock(sentences=(1, 2)), response_outcome="ok"))
        self.db.commit(snapshot(state, rhythm, tracks), NOW, turn=turn, last=(0, Receipt("2", "好\0。", NOW)),
                       generation="ok", delivery="ok", outcome="ok")
        self.db._close()
        state, _, tracks, seen, _ = self.db.open(BINDING, CONFIG, NOW)
        self.assertEqual([m["content"] for m in state["conversation_history"]], ["嗨?", "好。"])
        self.assertEqual((tracks[0]["what"], tracks[0]["quote"], seen), ("ab", "?", {"1": NOW}))
        self.assertEqual(storable({"a": ("露西亞", 1.5, None)}), {"a": ["露西亞", 1.5, None]})

    def test_chat_view_has_readable_time(self):
        self.db.open(BINDING, CONFIG, NOW)
        self.db.receive("1", NOW, "嗨")
        row = self.db.db.execute("SELECT * FROM chat").fetchone()
        self.assertEqual((row["time"].timestamp(), row["at"], row["direction"], row["content"]), (NOW, NOW, "in", "嗨"))

    def test_database_password_is_a_secret(self):
        session = Mock(seen={}, queue=None)
        with patch.object(gateway, "Inbox", side_effect=lambda s, b, secrets: Inbox(session, b, secrets)) as inbox, \
                patch.object(gateway, "bind", AsyncMock(return_value=BINDING)), \
                patch.object(gateway, "supervise", AsyncMock()), patch.object(gateway, "Appraiser", Mock()), \
                patch.object(gateway, "BotSession", Mock()):
            asyncio.run(gateway.serve("token", 11, CONFIG, self.url.replace("rushia@", "rushia:db-secret@"), Mock()))
        self.assertIn("db-secret", inbox.call_args.args[2])


class Deploy(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.halt = Mock()

    def scripts(self, body):
        """在暫存目錄放一份多了 0003 的遷移。"""
        folder = self.folder / "migrations"
        (folder / "versions").mkdir(parents=True)
        for file in ("env.py", "versions/0001_initial.py", "versions/0002_schedule.py"):
            (folder / file).write_bytes((ROOT / "migrations" / file).read_bytes())
        (folder / "versions" / "0003_next.py").write_text(
            f'from alembic import op\nrevision = "0003"\ndown_revision = "0002"\n\n\n'
            f'def upgrade():\n    op.execute("CREATE TABLE extra(id int)")\n    op.execute("{body}")\n')
        real = postgres.alembic

        def config(url):
            result = real(url)
            result.set_main_option("script_location", str(folder))
            return result
        self.enterContext(patch.object(postgres, "alembic", config))

    def run_on(self, url):
        return migrate.migrate(url, self.halt, self.folder / "backup")

    def ask(self, url, sql):
        with psycopg.connect(url) as db:
            return db.execute(sql).fetchone()[0]

    def test_current_is_left_running(self):
        self.run_on(cluster.database())
        self.halt.assert_not_called()
        self.assertFalse((self.folder / "backup").exists())

    def test_empty_database(self):
        url = cluster.database(empty=True)
        self.run_on(url)
        self.halt.assert_called_once()
        self.assertEqual(self.ask(url, "SELECT version_num FROM alembic_version"), postgres.head())

    def test_backup_before_upgrade(self):
        url = cluster.database()
        with psycopg.connect(url) as db:
            db.execute("INSERT INTO seen VALUES('1',1)")
        self.scripts("SELECT 1")
        old = self.folder / "backup"
        old.mkdir()
        for day in range(1, 5):
            (old / f"2026010{day}T000000Z-0002.dump").touch()
        self.run_on(url)
        self.assertEqual(self.ask(url, "SELECT version_num FROM alembic_version"), "0003")
        files = sorted(old.iterdir())
        self.assertEqual(len(files), 3)
        self.assertEqual(stat.S_IMODE(files[-1].stat().st_mode), 0o600)
        listed = subprocess.run([cluster.programs() / "pg_restore", "--list", files[-1]],
                                check=True, timeout=30, capture_output=True, text=True).stdout
        self.assertIn("TABLE DATA public seen", listed)
        self.assertNotIn("extra", listed)

    def test_failed_upgrade_changes_nothing_and_hides_details(self):
        url = cluster.database()
        self.scripts("SELECT 'private-marker'::int")
        screen = StringIO()
        with patch.multiple(migrate, LOG=self.folder / "migrate.log", BACKUPS=self.folder / "backup",
                            stop=self.halt), \
                patch.dict(os.environ, DATABASE_URL=url), redirect_stdout(screen):
            self.assertEqual(migrate.main("unit"), 1)
        self.assertEqual(self.ask(url, "SELECT version_num FROM alembic_version"), "0002")
        self.assertIsNone(self.ask(url, "SELECT to_regclass('extra')"))
        self.assertNotIn("private-marker", screen.getvalue())
        self.assertIn("private-marker", (self.folder / "migrate.log").read_text(encoding="utf-8"))

    def test_running_bot_blocks_upgrade(self):
        url = cluster.database()
        self.scripts("SELECT 1")
        with postgres.connect(url) as bot:
            postgres.lock(bot)
            with patch.object(postgres, "lock", Writer.impatient), self.assertRaises(Exception) as caught:
                self.run_on(url)
            self.assertIn("lock timeout", str(caught.exception))
        self.assertEqual(self.ask(url, "SELECT version_num FROM alembic_version"), "0002")


def old_snapshot(rhythm, **story):
    """0001 時期的快照：拍記的是離上一句幾秒，承諾與長聯絡都在裡面。"""
    state = new_state(CONFIG, NOW)
    saved = json.loads(snapshot(state, Life(last_interaction=NOW, **rhythm), []))
    saved["life"]["contact"] = rhythm.get("contact")
    saved["line"] = dict(since=None, shown=NOW, step=0, turns=3, planned=True, failed=0, asked=False, thread="看書",
                         doing="", beats=[], promises=[], said=[], dropped=[dict(after=45, do="舊的", note="")])
    saved["line"].update(story)
    return json.dumps(saved)


class Schedule(unittest.TestCase):
    """V6：0001 的安排搬進 actions，時刻不變；升級前的備份還原得回來。"""

    BEATS = [dict(after=97, do="說書", note="露西亞翻書"), dict(after=301, do="說貓", note="")]
    PROMISE = dict(what="叫醒", quote="十分鐘後叫你。", said_at=NOW - 3, due=NOW + 597, note="")
    CASES = {
        "有拍": (dict(contact=NOW + 20000.25), dict(since=NOW, beats=BEATS)),
        "有承諾": (dict(contact=NOW + 20000.25), dict(promises=[PROMISE])),
        "只有長聯絡": (dict(contact=NOW + 20000.25), {}),
        "全空": (dict(unanswered=3), {}),
    }

    def old_database(self, saved):
        url = cluster.database(empty=True)
        command.upgrade(postgres.alembic(url), "0001")
        with psycopg.connect(url) as db:
            db.execute("INSERT INTO profile VALUES(1,false,%s,%s)", (json.dumps(BINDING), saved))
            db.execute("INSERT INTO turns(kind,at,message,content,outcome,visible) VALUES('reply',%s,'1','嗨','ok',true)",
                       (NOW,))
            db.execute("INSERT INTO parts VALUES(1,0,'n','2','嗯。',%s)", (NOW,))
            db.execute("INSERT INTO seen VALUES('1',%s)", (NOW,))
        return url

    def rows(self, url, *tables):
        with psycopg.connect(url) as db:
            return [db.execute(f"SELECT t::text FROM {table} t ORDER BY 1").fetchall() for table in tables]

    def test_schedule_moves_and_backup_restores(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        old = ("profile", "turns", "parts", "seen")
        for name, (rhythm, story) in self.CASES.items():
            with self.subTest(name):
                url = self.old_database(old_snapshot(rhythm, **story))
                before = self.rows(url, *old, "alembic_version")
                migrate.migrate(url, Mock(), folder / name)
                self.assertEqual(self.rows(url, *old), before[:-1])
                db = Database(url)
                _, life, *_ = db.open(BINDING, CONFIG, NOW + 5)
                self.assertEqual(life.contact, rhythm.get("contact"))
                self.assertEqual([b.due for b in db.line.beats], [NOW + 97, NOW + 97 + 301] * bool(story.get("beats")))
                self.assertEqual([p.due for p in db.line.promises], [p["due"] for p in story.get("promises", ())])
                self.assertEqual(db.line.dropped, ("舊的",))
                db._close()
                back = cluster.database(empty=True)
                (dump,) = (folder / name).iterdir()
                subprocess.run([cluster.programs() / "pg_restore", "--no-owner", f"--dbname={back}", dump],
                               check=True, timeout=60, capture_output=True)
                self.assertEqual(self.rows(back, *old, "alembic_version"), before)
                self.assertEqual(before[-1], [("(0001)",)])
                with psycopg.connect(back) as db:
                    self.assertIsNone(db.execute("SELECT to_regclass('actions')").fetchone()[0])


if __name__ == "__main__":
    unittest.main()
