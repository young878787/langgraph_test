"""單一寫入者、結構版本、部署遷移與 SQLite 匯入。"""
import asyncio
import json
import os
import sqlite3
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
from fixtures import ROOT

from agent import postgres
from agent.config import AgentConfig
from agent.discord_bot import gateway
from agent.discord_bot.database import Database, Receipt, snapshot, storable
from agent.discord_bot.inbox import Inbox

sys.path.insert(0, str(ROOT / "scripts"))
import import_sqlite
import migrate

NOW = 1800000000.123456
BINDING = (11, 22, 33)
CONFIG = AgentConfig(backend="mock")

# 2026-12-31 前的 SQLite 結構，與正式舊檔相同。
OLD = """
CREATE TABLE profile (
    id INTEGER PRIMARY KEY CHECK(id=1), paused INTEGER NOT NULL, revoked TEXT NOT NULL, binding TEXT NOT NULL, clean INTEGER NOT NULL,
    consent TEXT NOT NULL CHECK(consent IN ('off','on','quiet')), snapshot TEXT NOT NULL
);
CREATE TABLE seen (message TEXT PRIMARY KEY, at REAL NOT NULL);
CREATE TABLE turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, at REAL NOT NULL,
    message TEXT UNIQUE, content TEXT, generation TEXT, delivery TEXT, outcome TEXT,
    visible INTEGER NOT NULL DEFAULT 0, pending INTEGER NOT NULL DEFAULT 0, recovery TEXT
);
CREATE TABLE parts (
    turn INTEGER REFERENCES turns ON DELETE CASCADE, seq INTEGER, nonce TEXT UNIQUE,
    message TEXT UNIQUE, content TEXT, at REAL, PRIMARY KEY(turn,seq)
);
"""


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
        """在暫存目錄放一份多了 0002 的遷移。"""
        folder = self.folder / "migrations"
        (folder / "versions").mkdir(parents=True)
        for file in ("env.py", "versions/0001_initial.py"):
            (folder / file).write_bytes((ROOT / "migrations" / file).read_bytes())
        (folder / "versions" / "0002_next.py").write_text(
            f'from alembic import op\nrevision = "0002"\ndown_revision = "0001"\n\n\n'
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
            (old / f"2026010{day}T000000Z-0001.dump").touch()
        self.run_on(url)
        self.assertEqual(self.ask(url, "SELECT version_num FROM alembic_version"), "0002")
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
                            LEGACY=self.folder / "none", stop=self.halt), \
                patch.dict(os.environ, DATABASE_URL=url), redirect_stdout(screen):
            self.assertEqual(migrate.main("unit"), 1)
        self.assertEqual(self.ask(url, "SELECT version_num FROM alembic_version"), "0001")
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
        self.assertEqual(self.ask(url, "SELECT version_num FROM alembic_version"), "0001")

    def test_legacy_file_blocks_deploy(self):
        legacy = self.folder / "chat.sqlite3"
        legacy.touch()
        with patch.object(migrate, "LEGACY", legacy), redirect_stdout(StringIO()):
            self.assertEqual(migrate.main("unit"), 1)


class Import(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "chat.sqlite3"
        self.url = cluster.database()
        from agent.events import life
        from agent.graph import new_state
        self.saved = snapshot(new_state(CONFIG, NOW), life.Life(), [])
        with sqlite3.connect(self.path) as db:
            db.executescript(OLD)
            db.execute("INSERT INTO profile VALUES(1,1,'99',?,0,'quiet',?)", (json.dumps(BINDING), self.saved))
            db.execute("INSERT INTO seen VALUES('100',?)", (NOW,))
            db.execute("INSERT INTO turns VALUES(32,'reply',?,'100','嗨','ok','ok','ok',1,1,NULL)", (NOW,))
            db.execute("INSERT INTO parts VALUES(32,0,'n','101','好。',?)", (NOW + 1,))
        db.close()

    def test_same_content_and_next_id(self):
        import_sqlite.load(self.url, import_sqlite.source(self.path))
        db = Database(self.url)
        try:
            state, _, _, seen, outcome = db.open(BINDING, CONFIG, NOW)
            self.assertEqual(state["conversation_history"], [
                dict(role="user", content="嗨", pending_at=NOW), dict(role="assistant", content="好。")])
            self.assertEqual((seen, outcome, db.paused), ({"100": NOW}, "ok", True))
            self.assertEqual(db.receive("200", NOW, "下一則"), 33)
        finally:
            asyncio.run(db.close())
        with self.assertRaisesRegex(ValueError, "已有資料"):
            import_sqlite.load(self.url, import_sqlite.source(self.path))

    def test_mismatch_rolls_back(self):
        tables = import_sqlite.source(self.path)
        with psycopg.connect(self.url) as db:
            db.execute("ALTER TABLE seen ALTER at TYPE real")
        with self.assertRaisesRegex(ValueError, "比對不符"):
            import_sqlite.load(self.url, tables)
        with psycopg.connect(self.url) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM profile").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
