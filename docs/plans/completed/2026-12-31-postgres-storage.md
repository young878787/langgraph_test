# Discord 資料改存 PostgreSQL，以 Alembic 管理結構

狀態：**已結案（2026-12-31）**：Discord 資料已切換到 PostgreSQL，結構由 Alembic 管理，一次性匯入腳本已移除。決策見 [ADR 0015](../../decisions/0015-postgres-storage.md)。使用者 2026-12-31 確認：只搬 Discord、遠端用 SSH 通道、直接在 `main` 開發並先停 bot、資料庫密碼放 `.env`、資料庫與帳號都命名為 `langgraph_test`。

## 0. 問題

- 對話、情緒、排程存在主機上的 `data/discord/chat.sqlite3`，只能登入主機後用唯讀指令查閱，無法用資料庫工具遠端連入。
- 建表語句寫死在 `src/agent/discord_bot/database.py` 的 `SCHEMA`，只在檔案不存在時執行。沒有版本紀錄，改結構只能遷就舊庫，例如 `profile` 的 `revoked`、`clean`、`consent` 已停用仍留著。
- 防重複啟動靠本機檔案鎖 `service.lock`。資料庫可遠端連入後，它擋不住另一台主機的 bot 同時寫同一份資料。

現況（2026-12-31 唯讀查詢）：

| 項目 | 內容 |
|---|---|
| 正式資料 | `profile` 1、`seen` 9、`turns` 32、`parts` 32 筆，全部已結算，完整性 ok |
| 主機 | PostgreSQL 18.7 執行中，只聽 `127.0.0.1` 與 `::1`；同一個叢集供 `cmu_chat` 使用，該專案 ADR 0019 決定只聽 localhost |
| 服務 | `rushia-discord.service` 直接從 `~/langgraph_test` 執行，這裡同時是部署目錄 |
| CLI | 主機的 `data/` 沒有任何 CLI JSON 存檔 |
| 測試基準 | `scripts/discord/test_*.py` 5 支、44 項全過（基準 `0fb0362`） |

## 1. 設計

### 1.1 總覽

| 項目 | 做法 |
|---|---|
| 驅動 | `psycopg[binary]==3.3.11`，沿用現有手寫 SQL、單一寫入執行緒與 `Database` 的方法介面，`session.py` 不改 |
| 結構管理 | `alembic==1.20.1`，手寫遷移、不建 ORM。只有 4 張表，加 ORM 會多一份要同步的定義 |
| 設定 | `.env`（0600）放含密碼的 `DATABASE_URL`，由 `deploy/setup_postgres.sh` 產生隨機密碼寫入 |
| 後端數量 | 只留 PostgreSQL，移除 SQLite 執行路徑，不做雙寫 |
| 之後的規則 | 新增的持久資料一律進 PostgreSQL，結構一律經 Alembic。寫入 ADR 0015 與 coding-style |

### 1.2 帳號與遠端連線

資料庫與帳號都叫 `langgraph_test`（使用者 2026-12-31 決定：只用一個帳號，以專案命名）。這個帳號擁有該資料庫，bot、遷移與遠端查閱共用，不能建庫、建角色。

- 收回 `PUBLIC` 對這個庫的連線權，`cmu_chat` 的帳號連不進來。
- 閒置交易 5 分鐘逾時，避免遠端工具忘了關的視窗卡住 bot 或遷移。
- **遠端走 SSH 通道**，PostgreSQL 維持只聽 localhost。在自己的電腦執行：

  ```bash
  ssh -N -L 15432:127.0.0.1:5432 <帳號>@<主機>
  psql "host=127.0.0.1 port=15432 dbname=langgraph_test user=langgraph_test"
  ```

  DBeaver、pgAdmin、TablePlus 可在連線設定直接填 SSH，不必另開終端。
- **執行中不要遠端修改資料。** bot 把狀態留在記憶體，下一次提交會覆蓋 `profile.snapshot`。要改先停服務。

### 1.3 資料表

| SQLite | PostgreSQL | 原因 |
|---|---|---|
| `at REAL` | `double precision` | PostgreSQL 的 `real` 只有 4 位元組，實測 `1798675200.123456` 會變成 `1798675200.0` |
| `visible`、`pending`、`paused` INTEGER | `boolean` | 直接寫入整數 1 會被拒絕（實測 `DatatypeMismatch`） |
| `snapshot`、`recovery` TEXT | `jsonb` | 可遠端直接查欄位。實測浮點與中文來回相等；鍵的順序會變，六欄由 `affect_store._parse` 依 `FIELDS` 重排，不受影響 |
| `id AUTOINCREMENT` | `bigint` identity | 匯入後必須校正序號，見 §1.5 |
| `profile.revoked`、`clean`、`consent` | 刪除 | 已停用，當初只為沿用舊庫而保留 |
| `chat` 檢視 | 保留，加 `time timestamptz` | 遠端查閱不必自行換算；資料庫時區設 `Asia/Taipei` |

### 1.4 程式行為

| 項目 | 做法 |
|---|---|
| 交易 | 用 `with conn.transaction()`。psycopg 的 `with conn` 離開時會**關閉連線**（實測），不能照搬 SQLite 寫法 |
| 逾時 | `connect_timeout=5`、`lock_timeout=5s`、`statement_timeout=10s`（concurrency S4） |
| 單一寫入者 | 連線後取得 `pg_advisory_lock`，取不到就停止。鎖跟著連線走，實測強制中止後 1 ms 內可重新取得。`service.lock` 保留，仍保護本機日誌 |
| 版本檢查 | 啟動時核對 `alembic_version` 等於程式的最新版本，不符就停止。bot 不自行遷移 |
| 啟動順序 | 先連資料庫、取鎖、核對版本，再登入 Discord。資料庫沒開時不會反覆登入；帳號綁定仍在登入後核對 |
| 斷線 | 不在程序內重連。PostgreSQL 重啟時 bot 結束，由 systemd 60 秒後重啟並走既有復原流程，提交結果不明時才不會猜錯 |
| NUL 字元 | PostgreSQL 文字欄拒收 `\x00`，SQLite 可以。寫入前移除，避免一則訊息讓服務停止 |

### 1.5 舊資料匯入

一次性腳本 `scripts/import_sqlite.py`，結案時刪除：

1. 唯讀開啟 SQLite，檢查完整性。目的庫不是空的就拒絕。
2. 一筆交易寫入四張表，再用 `setval` 把序號設為最大 `id`。實測沒校正時，新資料從 2 開始編號，寫到既有的 32 就撞主鍵。
3. 逐列、逐欄比對來源與目的，不同就整筆回滾。只印筆數，不印內容。
4. 成功後把原檔改名為 `chat.sqlite3.imported`。

`deploy.sh` 看到未匯入的 `chat.sqlite3` 就停止，避免 bot 對著空庫啟動、從零開始。

### 1.6 部署

`deploy/deploy.sh` 在測試通過後、重啟前呼叫 `scripts/migrate.py`：

1. 資料庫版本已是最新就略過以下步驟。
2. 停服務 → `pg_dump` 到 `data/backup/`（0600，留最近 3 份）→ `alembic upgrade head`。
3. 遷移失敗時整批回滾並停止部署（實測失敗的版本不留半張表）。此時程式已更新，服務維持停止，修正後重跑。

- 遷移也要取得同一把 advisory lock，bot 還在跑時不會改結構。
- `--no-restart` 不遷移。
- repo 公開，資料庫錯誤可能帶出資料列內容，Alembic 與 `pg_dump` 的輸出只寫本機日誌。
- 只往前遷移，不寫 `downgrade`；要回退就還原備份。

### 1.7 測試

- 以主機的 `initdb` 在暫存目錄開一次性叢集，不需要 sudo，也碰不到正式庫。實測建立與啟動約 0.8 秒。
- 遷移跑一次做成範本庫，每項測試複製一份，實測約 36 ms。
- 斷電測試原本靠 SQLite 的 `set_trace_callback`，改成包住 `transaction()`，在提交前後直接 `os._exit`。10 個中止點與預期值不變。
- 在 Windows 跑這幾支測試也需要安裝 PostgreSQL，手冊會註明以 Linux 為準。

不在範圍：CLI 的 JSON 存檔、多使用者、連線池、主從複寫、每日定時備份、對區網開放 5432。

## 2. 實作步驟

使用者決定直接在 `main` 開發，bot 於開發前停止。

1. 加依賴、`alembic.ini`、`migrations/env.py`、`0001_initial.py`、測試用的暫存叢集。→ 暫存庫 `alembic upgrade head` 後 `--check-heads` 通過
2. 改寫 `database.py`，調整 `gateway.py` 的設定與啟動順序，更新 `test_database.py`、`test_bot.py`。→ V1、V2
3. 寫匯入腳本，用正式 SQLite 的副本演練到暫存叢集。→ V3
4. 改 `deploy.sh`、`.env.example`，新增 `deploy/setup_postgres.sh`。→ V4
5. 新增 ADR 0015（修改 0012 第 3 條），同步 ARCHITECTURE、flows、deploy／testing／Discord 手冊（查閱、清除、備份政策）。→ V5
6. 正式切換（§3.2），需使用者在場同意。

## 3. 驗收計畫

### 3.1 自動化（離線）

| 項目 | 指令 | 通過標準 | 失敗時 |
|---|---|---|---|
| V1 儲存行為不變 | `scripts/discord/test_*.py` 逐支執行 | 原有 44 項的情境全數保留且 0 fail，含 10 個中止點與承諾最多送一次 | 修程式，不放寬測試 |
| V2 新增保護 | 同上，新增案例 | 第二個 bot 取不到鎖、版本不符、資料庫沒開都會停止，且後兩者不登入 Discord；小數秒與 NUL 案例通過 | 修程式 |
| V3 匯入 | 以正式庫副本執行 | 四表筆數相同、逐欄相等；下一個 `turns.id` 為最大值加 1；重跑被拒絕；新舊程式讀出的歷史、六欄、排程、追蹤相同 | 停下回報 |
| V4 部署腳本 | 以暫存叢集演練有遷移、無遷移、遷移失敗 | 依序為先備份再升級、略過、停止且結構不變 | 修腳本 |
| V5 檢查會咬人 | 分別暫時拿掉 `setval`、advisory lock、版本檢查 | 各自對應的測試 FAIL，還原後 PASS，`git diff` 無殘留 | 修測試 |
| V6 全套 | `deploy.sh` 的測試迴圈，加 ruff、ast-grep、行數與檔數檢查 | 0 failed、0 違規。`test_appraisal.py` 只容許既有的時間超限 | 修到通過 |

### 3.2 真實環境（正式切換）

| 項目 | 操作 | 通過標準 | 失敗時 |
|---|---|---|---|
| R1 建庫 | 執行 `deploy/setup_postgres.sh`（sudo） | 帳號可連線；`cmu_chat` 帳號連不進 `langgraph_test` | 停下，服務不受影響 |
| R2 測試 | `deploy/deploy.sh --no-restart` | 測試通過 | 停下，bot 維持停止 |
| R3 匯入 | 停服務 → 備份 SQLite → 遷移 → 匯入 | 筆數與逐欄比對相符 | 清空新庫，原 SQLite 未改動 |
| R4 啟動 | `deploy/deploy.sh` | 出現「服務已連上 Discord」 | 依 §4 回退 |

### 3.3 人工（使用者判斷）

| 項目 | 做法 | 通過標準 |
|---|---|---|
| H1 記憶延續 | `!status`，再聊一件切換前提過的事 | 記憶輪數與切換前一致，接得上話 |
| H2 遠端連入 | 從自己的電腦查 `chat` | 看得到剛才的對話 |
| H3 刪除舊檔 | 確認運作正常後 | 使用者同意才刪 `chat.sqlite3.imported` 與備份 |

## 4. 風險與假設

- **回退會遺失新對話。** 切換後要退回 SQLite，需還原舊版程式並把原檔改回原名，切換後的對話不會帶回，不另寫反向轉換。
- **多一個會停的服務。** PostgreSQL 停超過約 5 分鐘，會用完 systemd 的 10 分鐘 5 次重啟額度，恢復後要手動 `reset-failed` 再啟動。手冊會寫明。
- **提交變慢但無感。** 實測中位數 0.41 ms（SQLite 0.08 ms），相對 LLM 回覆可忽略。
- **私訊的副本變多。** 遷移前備份、遠端工具的匯出都不受 30 天清理管理，手冊的「服務不建立備份」與清除步驟要一併改寫。
- 假設 `pg_hba.conf` 是 Ubuntu 預設值（本機 TCP 用密碼驗證）。目前帳號無權讀取，R1 時核對。

## 5. 實作結果

2026-12-31，`main` 工作目錄（基準 `0fb0362`，尚未提交），已實際執行確認：

| 項目 | 結果 |
|---|---|
| V1 | 原有 44 項全過，含 10 個中止點與 4 個承諾中止點 |
| V2 | `test_postgres.py` 13 項全過 |
| V3 | 正式庫副本：profile 1、seen 9、turns 33、parts 33，逐欄相等，下一個 id 為 34，重跑被拒絕。新舊程式讀出的歷史、六欄、級別、排程、追蹤、情境線、去重、暫停狀態雜湊全部相同 |
| V4 | `scripts/migrate.py` 的無遷移、空庫、先備份再升級、失敗回滾、bot 執行中皆有測試。`setup_postgres.sh` 在暫存叢集演練通過。`deploy.sh` 於 R4 整支執行通過 |
| V5 | 在副本分別拿掉 `setval`、bot 的鎖、遷移的鎖、版本檢查，對應測試各自失敗；未破壞的對照組通過 |
| V6 | 22 支測試 0 失敗，ruff、ast-grep、行數、檔數、同步檔檢查 0 違規 |
| R1 | 建立 `langgraph_test` 資料庫與帳號；密碼連線成功、錯誤密碼被拒；`cmu_chat` 無連線權 |
| R2、R4 | `deploy.sh` 一次跑完：22 支測試通過，服務已連上 Discord，重啟 0 次 |
| R3 | profile 1、seen 9、turns 33、parts 33 逐列比對相同，下一個 id 為 34 |

| 切換後寫入 | 第 34 筆（主動開口）已送達並結算，編號接續 33 |

上表為移除匯入腳本前的結果。結案時 `test_postgres.py` 一併移除匯入與舊檔檢查的 3 項，剩 10 項。

尚未驗證：H1 記憶延續與 H2 遠端連入沒有使用者的明確回報；使用者 2026-12-31 指示結案。H3 舊檔 `chat.sqlite3.imported` 仍保留在主機，等使用者決定是否刪除。§1 標「實測」的數字來自暫存目錄的獨立叢集。

## 6. 已確認（均採建議）

| 決定 | 建議 | 另一個選項 |
|---|---|---|
| D1 範圍 | 只搬 Discord。主機上沒有 CLI 存檔，CLI 也能維持不需資料庫就執行 | CLI 的 5 份 JSON 一起搬，之後跑 CLI 都要連得到資料庫 |
| D2 遠端方式 | SSH 通道，不改 PostgreSQL 網路設定 | 對區網開放 5432。會連帶改變 `cmu_chat` 只聽 localhost 的決定，還要處理憑證與防火牆 |
