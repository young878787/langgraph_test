# Linux 部署

部署主機以 systemd 使用者服務跑 [Discord 私訊服務](discord-text-server.md)（`rushia-discord.service`）。資料政策、本人操作與驗收以該手冊為準；手冊中的 PowerShell 指令與 Windows 工作排程器，在 Linux 上由本頁取代。

## 第一次安裝

1. 需要 `git`、`curl`、`uv`、PostgreSQL 伺服器（含 `pg_dump`）、已登入的 `gh`，並執行 `loginctl enable-linger`。
2. `git clone` 到 `~/langgraph_test`，執行 `cp .env.example .env && chmod 600 .env`，填入金鑰。
3. 執行 `deploy/setup_postgres.sh`（需要 sudo）：建立都叫 `langgraph_test` 的資料庫與帳號，把隨機密碼寫進 `.env`。
4. 執行 `deploy/deploy.sh`：建 `.venv`、裝依賴、下載模型、跑離線測試，填好 `DISCORD_BOT_TOKEN` 後會啟動服務。
5. 安裝 runner：依 repo 的 Settings → Actions → Runners → New self-hosted runner 下載到 `~/actions-runner-langgraph`，`config.sh` 加 `--labels langgraph-deploy`，再把 `deploy/github-actions-runner-langgraph.service` 複製到 `~/.config/systemd/user/` 並 `systemctl --user enable --now` 它。

## 更新

- GitHub：Actions → Deploy → Run workflow（分支選 `main`）。
- 主機上：`deploy/update.sh`。

兩者都只快轉 `main`。部署目錄有未提交修改或不在 `main` 時停止。

## 資料庫

結構以 Alembic 管理（[ADR 0015](../decisions/0015-postgres-storage.md)）。部署時 `scripts/migrate.py` 發現有新遷移，會停服務、以 `pg_dump` 備份到 `data/backup/`（留最近 3 份）再升級；沒有就略過。升級失敗會整批回滾，服務維持停止，細節在 `logs/runtime/migrate.log`。`--no-restart` 不升級。

```bash
.venv/bin/alembic current                    # 目前版本
.venv/bin/alembic revision --rev-id 0003 -m "add notes"   # 新增遷移，編號接續，在 upgrade() 手寫 SQL
.venv/bin/alembic upgrade head               # 手動升級，先停服務
pg_restore --clean --if-exists -d "$DATABASE_URL" data/backup/<檔名>   # 還原，先停服務
```

### 遠端連入

PostgreSQL 只聽主機的 localhost。在自己的電腦開 SSH 通道，用帳號 `langgraph_test` 連入，密碼在 `.env` 的 `DATABASE_URL`：

```bash
ssh -N -L 15432:127.0.0.1:5432 <帳號>@<主機>
psql "host=127.0.0.1 port=15432 dbname=langgraph_test user=langgraph_test"
```

DBeaver、pgAdmin 等工具可直接在連線設定填 SSH，資料庫主機填 `127.0.0.1`、連接埠 `5432`。常用的是 `chat` 檢視。這個帳號可以讀寫，**服務執行中不要修改資料**：狀態在記憶體中，下一次提交會覆蓋。只是查閱時，建議在工具裡把連線設成唯讀。

## 排錯

PostgreSQL 停止時服務會結束，每 60 秒重試，10 分鐘內 5 次後放棄。資料庫恢復後執行 `systemctl --user reset-failed rushia-discord && systemctl --user start rushia-discord`。


部署中任何一支離線測試失敗就停止、不重啟服務。例外是 `scripts/affect/test_appraisal.py`：它含推論時間上限，主機忙碌時會超過，失敗只出警告。

```bash
systemctl --user status rushia-discord
journalctl --user -u rushia-discord -n 50
psql -d langgraph_test -c "SELECT to_timestamp(at), event, turn, data FROM events ORDER BY id DESC LIMIT 20"
systemctl --user stop rushia-discord      # 停止服務
```

## 公開 repo 與自架 runner

repo 是公開的，自架 runner 在主機上以一般使用者身分執行。保持 Settings → Actions → General → Fork pull request workflows 為「Require approval for all external contributors」，**不要核准看不懂的 fork workflow**：fork 可以自行寫 `runs-on: self-hosted`。Actions 紀錄公開可讀。
