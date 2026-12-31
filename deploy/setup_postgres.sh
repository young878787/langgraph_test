#!/usr/bin/env bash
# 一次性：建立本專案的資料庫與帳號（都叫 langgraph_test），隨機密碼直接寫進 .env，不顯示在畫面上。
# 需要 sudo（以 postgres 身分執行 psql）。已有 DATABASE_URL 時停止，不覆蓋。
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
read -ra psql <<< "${SETUP_PSQL:-sudo -u postgres psql}"
env_file="${SETUP_ENV:-.env}"
name=langgraph_test

if grep -qE '^DATABASE_URL=.+' "$env_file"; then
    echo "$env_file 已有 DATABASE_URL，不重建" >&2
    exit 1
fi
password="$(openssl rand -hex 24)"

# 密碼經標準輸入傳入，不出現在程序列表
"${psql[@]}" -X -q -v ON_ERROR_STOP=1 -d postgres <<SQL
CREATE ROLE $name LOGIN PASSWORD '$password';
-- 遠端工具忘了關的交易不能卡住 bot 或遷移
ALTER ROLE $name SET idle_in_transaction_session_timeout = '5min';
CREATE DATABASE $name OWNER $name ENCODING 'UTF8' TEMPLATE template0;
REVOKE ALL ON DATABASE $name FROM PUBLIC;
ALTER DATABASE $name SET timezone = 'Asia/Taipei';
SQL

sed -i -E '/^DATABASE_URL=$/d' "$env_file"
cat >> "$env_file" <<ENV

# PostgreSQL，由 deploy/setup_postgres.sh 產生。bot、Alembic 與遠端連入共用
DATABASE_URL=postgresql://$name:$password@127.0.0.1:5432/$name
ENV
chmod 600 "$env_file"
echo "資料庫與帳號 $name 已建立，連線設定已寫入 $env_file"
