"""測試用的一次性 PostgreSQL：開在暫存目錄、只聽 Unix socket，碰不到正式庫。"""
import atexit
import itertools
import shutil
import signal
import subprocess
import sys
import tempfile
from functools import cache
from pathlib import Path

from fixtures import ROOT  # noqa: F401  先設好 sys.path 並隔離 .env

import psycopg
from alembic import command

from agent import postgres

numbers = itertools.count(1)


def programs():
    found = shutil.which("initdb")
    folders = [Path(found).parent] if found else sorted(
        Path("/usr/lib/postgresql").glob("*/bin"), key=lambda p: int(p.parent.name))
    if not folders:
        raise RuntimeError("這些測試需要 PostgreSQL 伺服器程式（initdb、pg_ctl），例如 apt install postgresql")
    return folders[-1]


@cache
def start():
    folder = Path(tempfile.mkdtemp(prefix="pgtest-"))
    ctl = [programs() / "pg_ctl", "-D", folder / "data", "-w"]

    def stop():
        subprocess.run([*ctl, "-m", "immediate", "stop"], timeout=30, capture_output=True)
        shutil.rmtree(folder, ignore_errors=True)

    atexit.register(stop)
    # deploy.sh 逾時會送 SIGTERM，轉成正常結束才會關掉叢集。
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))
    subprocess.run([programs() / "initdb", "-D", folder / "data", "-A", "trust", "-U", "rushia",
                    "-E", "UTF8", "--no-sync"], check=True, timeout=60, capture_output=True)
    subprocess.run([*ctl, "-l", folder / "log", "-o", f"-c listen_addresses='' -k {folder} -c fsync=off", "start"],
                   check=True, timeout=60, stdout=subprocess.DEVNULL)
    return folder


def address(name):
    return f"postgresql://rushia@/{name}?host={start()}"


def admin(sql):
    with psycopg.connect(address("postgres"), autocommit=True) as db:
        db.execute(sql)


@cache
def template():
    admin("CREATE DATABASE template_rushia")
    command.upgrade(postgres.alembic(address("template_rushia")), "head")
    return "template_rushia"


def database(empty=False):
    """每次給一個全新的資料庫；empty 表示還沒跑過遷移。"""
    name = f"test_{next(numbers)}"
    admin(f"CREATE DATABASE {name} TEMPLATE {'template0' if empty else template()}")
    return address(name)
