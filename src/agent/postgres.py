"""PostgreSQL 連線、單一寫入者鎖與結構版本。bot、Alembic 與部署腳本共用。"""
from pathlib import Path

import psycopg
from alembic.config import Config
from alembic.script import ScriptDirectory
from psycopg.rows import tuple_row

ROOT = Path(__file__).resolve().parents[2]
# 同一個資料庫只有一個寫入者：bot 或遷移。數字只要固定、不和同庫其他鎖重複。
LOCK = 20261231


def connect(url, *, statement_timeout=10000, **options):
    """逾時單位為毫秒，statement_timeout=0 表示不限。"""
    return psycopg.connect(
        url, connect_timeout=5,
        options=f"-c lock_timeout=5000 -c statement_timeout={statement_timeout}", **options)


def lock(connection):
    """鎖跟著連線，連線結束或程序中止就釋放。別的程序持有時，等 5 秒後拋 LockNotAvailable。"""
    connection.execute("SELECT pg_advisory_lock(%s)", (LOCK,))


def alembic(url):
    config = Config(ROOT / "alembic.ini")
    config.attributes["url"] = url
    return config


def head():
    return ScriptDirectory.from_config(alembic(None)).get_current_head()


def version(connection):
    """資料庫目前的結構版本，還沒遷移過是 None。"""
    with connection.cursor(row_factory=tuple_row) as cursor:
        if cursor.execute("SELECT to_regclass('alembic_version')").fetchone()[0] is None:
            return None
        row = cursor.execute("SELECT version_num FROM alembic_version").fetchone()
        return row and row[0]
