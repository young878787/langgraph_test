"""部署時升級資料庫結構：已是最新就略過，否則停服務、備份、升級。由 deploy.sh 呼叫。

用法：python scripts/migrate.py <systemd 使用者服務名>
Actions 紀錄是公開的，資料庫錯誤可能帶出私訊內容，細節只寫進 logs/runtime/migrate.log。
"""
import os
import subprocess
import sys
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from alembic import command
from dotenv import load_dotenv
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from agent import postgres

BACKUPS = ROOT / "data" / "backup"
LOG = ROOT / "logs" / "runtime" / "migrate.log"
LEGACY = ROOT / "data" / "discord" / "chat.sqlite3"
KEEP = 3


def stop(unit):
    subprocess.run(["systemctl", "--user", "stop", unit], check=True, timeout=90)


def backup(url, version, folder):
    """密碼經環境變數交給 pg_dump，不出現在程序列表。"""
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = folder / f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{version}.dump"
    parts = conninfo_to_dict(url)
    env = {**os.environ, "PGPASSWORD": parts.pop("password", None) or ""}
    try:
        # 先建好只有本人可讀的檔案，pg_dump 再寫入。
        target.touch(mode=0o600)
        subprocess.run(["pg_dump", "--format=custom", f"--file={target}", f"--dbname={make_conninfo(**parts)}"],
                       check=True, timeout=600, env=env, capture_output=True, text=True)
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    for old in sorted(folder.glob("*.dump"))[:-KEEP]:
        old.unlink()
    return target


def migrate(url, halt, folder=BACKUPS):
    """回傳做了什麼。升級失敗時整批回滾，服務維持停止。"""
    with postgres.connect(url) as connection:
        found = postgres.version(connection)
    if found == postgres.head():
        return "資料庫結構已是最新"
    halt()
    if found:
        backup(url, found, folder)
    command.upgrade(postgres.alembic(url), "head")
    return f"資料庫結構 {found or '空白'} → {postgres.head()}"


def main(unit):
    if LEGACY.exists():
        print("::error::data/discord/chat.sqlite3 還沒匯入，先執行 scripts/import_sqlite.py")
        return 1
    load_dotenv(ROOT / ".env")
    try:
        print(migrate(os.environ["DATABASE_URL"], lambda: stop(unit)))
    except Exception as exc:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as log:
            log.write(time.strftime("%FT%TZ ", time.gmtime()) + traceback.format_exc() + (getattr(exc, "stderr", None) or ""))
        LOG.chmod(0o600)
        print(f"::error::資料庫升級失敗（{type(exc).__name__}），在主機上看 logs/runtime/migrate.log")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
