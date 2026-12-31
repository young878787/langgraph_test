"""所有遷移在同一筆交易內執行，失敗就整批回滾。只往前遷移，回退用備份還原。"""
import os

from alembic import context
from dotenv import load_dotenv
from sqlalchemy import create_engine, pool

from agent import postgres


def connect():
    # scripts/migrate.py 與測試直接給連線字串，手動執行 alembic 時讀 .env。
    url = context.config.attributes.get("url")
    if not url:
        load_dotenv(postgres.ROOT / ".env")
        url = os.environ["DATABASE_URL"]
    return postgres.connect(url, statement_timeout=0)


engine = create_engine("postgresql+psycopg://", creator=connect, poolclass=pool.NullPool)
with engine.connect() as connection:
    context.configure(connection=connection)
    if context.get_context().get_current_revision() != context.get_head_revision():
        # bot 執行中不改結構。查詢目前版本不受影響。
        postgres.lock(connection.connection.driver_connection)
    connection.rollback()
    with context.begin_transaction():
        context.run_migrations()
