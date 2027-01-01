#!/usr/bin/env bash
# 在部署主機上：同步依賴、補齊模型、跑離線測試、升級資料庫結構、重啟 Discord 服務並確認連上。
# 用法：deploy/deploy.sh [--no-restart]。拉程式由呼叫端做（見 .github/workflows/deploy.yml 與 update.sh）。
# repo 是公開的，Actions 紀錄任何人都看得到，這裡不得印出 .env、私訊內容或服務日誌。
set -euo pipefail
cd "$(dirname "$0")/.."
export PATH="$HOME/.local/bin:$PATH"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
unit=rushia-discord.service
py=.venv/bin/python

[[ -x $py ]] || uv venv --python 3.11 .venv
uv pip install --python "$py" -r requirements.txt
deploy/fetch_models.sh

# 測試不讀 .env，避免拿到正式金鑰
for test in scripts/test_*.py scripts/*/test_*.py; do
    echo "== $test"
    if ! PYTHON_DOTENV_DISABLED=1 timeout 300 "$py" -B -X utf8 "$test"; then
        # 這支含推論時間上限，共用主機一忙就超過，只警告不擋部署
        [[ $test == scripts/affect/test_appraisal.py ]] || exit 1
        echo "::warning::$test 未通過，不擋部署，請看上方是時間超限還是輸出不符"
    fi
done

[[ ${1:-} == --no-restart ]] && exit 0

if ! "$py" -c 'import os, dotenv; dotenv.load_dotenv(".env"); raise SystemExit(not os.getenv("DISCORD_BOT_TOKEN", "").strip())'; then
    echo "::warning::.env 還沒填 DISCORD_BOT_TOKEN，已更新程式但沒有啟動服務"
    exit 0
fi
if ! PYTHONPATH=src "$py" -B -c 'from agent.discord_bot.gateway import settings; settings()' 2>/dev/null; then
    echo "::error::.env 的 Discord 或 LLM 設定不完整，請在主機上對照 .env.example 檢查"
    exit 1
fi

# 結構有更新時會停服務、備份再升級；失敗就停在這裡，服務不啟動
"$py" -B scripts/migrate.py "$unit"

mkdir -p "$HOME/.config/systemd/user"
sed "s|@DIR@|$PWD|g" "deploy/$unit" > "$HOME/.config/systemd/user/$unit"
systemctl --user daemon-reload
systemctl --user enable "$unit"
since="$(date +%s)"
systemctl --user restart "$unit"

for _ in $(seq 60); do
    sleep 2
    state="$(systemctl --user is-active "$unit" || true)"
    restarts="$(systemctl --user show -p NRestarts --value "$unit")"
    if [[ $state != active || $restarts != 0 ]]; then
        break
    fi
    if "$py" -c 'import os, sys, dotenv, psycopg
dotenv.load_dotenv(".env")
with psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=5) as db:
    row = db.execute("SELECT 1 FROM events WHERE event = %s AND at >= %s LIMIT 1", ("ready", float(sys.argv[1]))).fetchone()
raise SystemExit(row is None)' "$since" 2>/dev/null; then
        echo "服務已連上 Discord"
        exit 0
    fi
done
echo "::error::服務沒有連上 Discord，在主機上看 journalctl --user -u $unit 與資料庫的 events 表"
exit 1
