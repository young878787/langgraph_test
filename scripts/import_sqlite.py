"""一次性：把 data/discord/chat.sqlite3 匯入 PostgreSQL。先停 bot、跑過 alembic upgrade head。

用法：.venv/bin/python scripts/import_sqlite.py [SQLite 路徑]
目的庫必須是空的。逐列比對全部相同才提交，成功後原檔改名為 *.imported。只印筆數，不印內容。
"""
import json
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from dotenv import load_dotenv

from agent import postgres

COLUMNS = {
    "profile": ("id", "paused", "binding", "snapshot"),
    "seen": ("message", "at"),
    "turns": ("id", "kind", "at", "message", "content", "generation", "delivery", "outcome",
              "visible", "pending", "recovery"),
    "parts": ("turn", "seq", "nonce", "message", "content", "at"),
}
FLAGS = ("paused", "visible", "pending")
DOCUMENTS = ("snapshot", "recovery")


def source(path):
    """唯讀取出四張表，轉成 PostgreSQL 讀回來的樣子。"""
    db = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True, timeout=1)
    try:
        # 持有讀取交易，四張表是同一個時點。
        db.execute("BEGIN")
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("SQLite 損壞")
        tables = {}
        for table, columns in COLUMNS.items():
            rows = []
            for values in db.execute(f"SELECT {','.join(columns)} FROM {table} ORDER BY 1,2"):
                row = dict(zip(columns, values))
                row.update({key: bool(row[key]) for key in FLAGS if key in row})
                row.update({key: json.loads(row[key]) for key in DOCUMENTS if row.get(key)})
                rows.append(tuple(row.values()))
            tables[table] = rows
        return tables
    finally:
        db.close()


def load(url, tables):
    with postgres.connect(url) as db:
        postgres.lock(db)
        if postgres.version(db) != postgres.head():
            raise ValueError("先執行 alembic upgrade head")
        for table in COLUMNS:
            if db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]:
                raise ValueError(f"{table} 已有資料，不匯入")
        for table, columns in COLUMNS.items():
            marks = ",".join(["%s"] * len(columns))
            for row in tables[table]:
                db.execute(f"INSERT INTO {table}({','.join(columns)}) VALUES({marks})",
                           [json.dumps(value) if isinstance(value, dict) else value for value in row])
            found = db.execute(f"SELECT {','.join(columns)} FROM {table}").fetchall()
            if len(found) != len(tables[table]) or any(row not in found for row in tables[table]):
                raise ValueError(f"{table} 比對不符")
        # 帶 id 寫入不會推進序號，不校正的話新對話會撞上既有主鍵。
        db.execute("""SELECT setval(pg_get_serial_sequence('turns','id'), max(id)) FROM turns
                      HAVING max(id) IS NOT NULL""")


def main():
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "data" / "discord" / "chat.sqlite3"
    load_dotenv(ROOT / ".env")
    tables = source(path)
    load(os.environ["DATABASE_URL"], tables)
    path.rename(path.with_name(path.name + ".imported"))
    print("匯入完成，逐列比對相同：" + "、".join(f"{table} {len(rows)}" for table, rows in tables.items()))


if __name__ == "__main__":
    main()
