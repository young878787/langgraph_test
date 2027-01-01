# Discord 本人私訊服務

這是單人文字服務。以下指令以 Windows 為例，Linux 主機的安裝與常駐見[部署手冊](deploy.md)。實際試聊、真人判讀、開機自動啟動及超過 72 小時的運行仍待驗證。先用前景模式驗收，通過後再安排常駐。入口與流程見[流程 O](../flows/cli-entrypoints.md)，設計理由見 [ADR 0012](../decisions/0012-discord-text.md)、[ADR 0014](../decisions/0014-discord-no-consent-gate.md) 與 [ADR 0017](../decisions/0017-schedule-in-database.md)。

## 試聊前

1. 確認只在本人 DM 使用，Bot 從空白狀態開始，CLI 保留原有存檔。確認接受下方資料政策、程式執行中就會主動聯絡，以及完整停機期間不補收。
2. 在 [Discord Developer Portal](https://discord.com/developers/applications) 建立專用 Bot，關閉公開安裝。裝到本人控制的私人伺服器，確認能開啟一對一私訊。只訂閱 DM，不需要管理員、訊息內容特權、成員、狀態或語音權限。發佈可存取的資料政策與更正、刪除途徑後，將其網址填入 Portal。
3. 使用低權限帳號執行，限制專案的 `.env`、`data/`、`logs/runtime/` 及暫存與備份存取權。核對磁碟靜態加密、系統時區 `Taipei Standard Time`、本機六欄模型 `AI_models/rushia_emotion/` 及到 Discord、模型服務的對外連線。無需公開連接埠。
4. 在專案根的 `.env` 內填入 `DISCORD_BOT_TOKEN` 和 `DISCORD_OWNER_ID`。前者用 Bot Token，後者用本人「複製使用者 ID」的數字。不要把密鑰放在命令列、排程 XML、對話或驗收紀錄中。
5. 明確設定 `LLM_BACKEND`。vLLM 需要 `AI_API_URL` 和 `AI_MODEL`，可選 `AI_API_KEY`。遠端用 HTTPS，本機迴圈位址可用 HTTP。Google 使用既有 `GOOGLE_API_KEY`、`GOOGLE_MODEL`。`DATABASE_URL` 指向 PostgreSQL，建立方式見[部署手冊](deploy.md)。先確認服務商的資料用途、保留及訓練條款。未設定或 mock 均拒絕啟動。

在根目錄以 PowerShell 執行。安裝指令會更新專案虛擬環境。

```powershell
uv pip install --python .venv\Scripts\python.exe -r requirements.txt
.venv\Scripts\python.exe -B -X utf8 main.py --discord
```

直接傳私訊就開始聊天，不必下指令。用 `!status` 核對暖機、主動聯絡與記憶。伺服器訊息應無反應。結束前景程序用 Ctrl+C。不要與 `--continuous` 一起使用。

## 資料使用與本人操作

限本人試聊。僅處理新文字，不下載附件或抓取連結。普通文字含 `quit`、`reset`、`hist` 只當對話，驚嘆號開頭留給指令。服務為核對身分與去重保存綁定及必要 ID。程式會將文字、近期上下文和相關追蹤給設定的模型生成回覆、整理事項或安排主動開口。六欄描述露西亞。原文不用於訓練或人員側寫，改善服務僅使用去識別或彙總資料。

| 操作 | 結果 |
|---|---|
| `!status` | 主動聯絡是否開啟（關閉時附原因）、暖機、最近結果、記憶輪數、作息與未回次數。不影響沉默計時 |
| `!reset` | **立即執行，不再確認。** 重設上下文、情緒、作息、追蹤與說好的時間，保留查閱紀錄 |
| 清除全部資料 | 關閉程式後執行 `TRUNCATE profile, seen, turns, parts, actions, events RESTART IDENTITY;`，並刪除 `data/backup/`、`data/discord/` 與 `logs/runtime/` 的 `discord.log*`、`migrate.log` |

沒有新訊息時她會再說 1～3 次，次數與時段由 AI 決定，每次間隔 45 秒～20 分鐘；你在忙、道別或要她安靜時可能不說。你一開口，還沒說的就取消，回覆後重新安排。她說好 3 小時內要回來的時間會回來。之後的長聯絡間隔 3～12 小時，睡眠延後，連續三次未回即停。想讓她安靜，直接說「先不要傳訊息」，長聯絡仍會有；要完全停止就關閉程式。不想再被問的事，跟她說別再問。

主動台詞上方的小字是旁白，寫出過了多久與她沒說出口的心裡話；沒有合適的內容時只寫過了多久。旁白存在資料庫的安排裡，不進對話，她之後也讀不到。重新啟動後照常主動開口，不論上次是否正常關閉。

對話原文、安排與運行紀錄都不設清除期限，只供查閱。她聊天時讀的仍是最近 20 輪及其間的主動發話、待整理原文與有效追蹤。完整清除後核對六張表為空，備份與 `discord.log*` 均已消失；後者是 2027-01-01 之前的舊紀錄，新版不再產生。空的程序鎖檔可保留。只有升級資料庫結構前會自動備份，留最近 3 份；自行另存的備份與匯出需同步處理。平台、外部模型副本另行管理，不保證物理抹除。重開應無舊上下文。

## 本機查閱與排錯

運行紀錄在 `events`，每筆有時刻、事件名稱、`turn` 與 `data`。預定開口的安排在 `actions`，一筆一列。勿公開原文、ID 或密鑰。遠端連入見[部署手冊](deploy.md#遠端連入)。以下查詢顯示最近一天的紀錄，請在私人終端執行。若要查單輪，將 WHERE 換為 `WHERE turn = 3`。

```sql
SELECT turn, time, direction, message, kind, content, outcome, delivery
FROM chat WHERE time >= now() - interval '1 day' ORDER BY turn, time, message;
```

`turns` 的 `generation` 是模型結果，`delivery` 記最後傳輸狀態，`outcome` 是回寫結果。用 `parts` 的 `turn,seq` 查分段。輸入時間取平台建立時間，輸出時間取本機確認時間，`platform_ms` 另從平台訊息 ID 計算首則建立時間差。成功僅表示平台接受。沒有主動開口時，先看下面第三個查詢的 `reason`，再查 `events` 裡 `event` 為 `decision` 的紀錄。本人未必看見或已讀。

`actions.status` 是 `pending`（等時間到）、`sending`（送出中）、`sent`（說了）、`dropped`（沒說，`reason` 有原因）。查詢依序是目前排了什麼、某個時刻還排著什麼、最近的安排與結局、AI 當時怎麼排。把 `:t` 換成要看的時刻，例如 `extract(epoch FROM timestamptz '2026-12-31 20:30+08')`。

```sql
SELECT kind, to_timestamp(due) AS 到期, status, detail->>'do' AS 方向, detail->>'note' AS 旁白
  FROM actions WHERE status IN ('pending', 'sending') ORDER BY due;

SELECT turn, kind, to_timestamp(due) AS 到期, status, reason
  FROM actions WHERE at <= :t AND (ended_at IS NULL OR ended_at > :t) ORDER BY due;

SELECT a.turn, to_timestamp(a.at) AS 排定, a.kind, to_timestamp(a.due) AS 到期,
       round((a.ended_at - a.due)::numeric, 1) AS 差幾秒, a.status, a.reason
  FROM actions a ORDER BY a.id DESC LIMIT 50;

SELECT to_timestamp(at) AS 時間, turn, data->>'score' AS 分數, data->>'raw' AS 原始輸出, data->>'reason' AS 原因
  FROM events WHERE event = 'plan' ORDER BY id DESC LIMIT 20;
```

- 佇列滿時依通知重送。尚未提交的排隊訊息可能因停機遺失。程序重啟不掃描私訊或重跑未完成生成。
- `unknown` 代表平台是否接受無法確認。僅保留已確認前綴，先檢查平台，避免自行重複送出。送達不明或 403 時暫停主動開口，重啟後仍暫停，你下次傳訊息就恢復。403 先修復權限。401 停機核對設定。
- 綁定不符、資料庫連不上、已有另一個寫入者、結構版本不符或提交失敗時停止服務。先確認帳號、`DATABASE_URL`、PostgreSQL 狀態與 `alembic current`，不要直接改資料。不要用 CLI 的 reset 修理。運行紀錄寫入失敗只在本機警示，對話照常。若需回退，停排程、確認程序退出，保留受保護的 Bot 資料，再切回原 CLI。

## 前景驗收與常駐

先做本人 DM 與公會拒收測試。試說「明天下午三點要面試」並追問時間，連發三則，累計 25 輪並中途重啟。逐則比對平台 ID、原文、情緒、整理、安靜、重返與追蹤。重設和清除只在隔離測試資料上操作。實際等候短沉默，於預備時傳新訊息，測短暫斷網、跨夜睡眠及長聯絡。真人另判讀虛構危機案例、相處自然度與三次未回時是否造成壓力。

同模型交替測 CLI 與 Discord，無背景、剛取消編排、剛取消生成各組每路至少 20 輪。分列排隊、本機推論、首字、全文、儲存、送達、主動到期偏差的中位數、P95（higher）、最大值與失敗數。CLI 首字與平台首則分列。不要以平台接受時間推算手機顯示時間。

只有前景及人工驗收通過後才做常駐測試。Windows 工作排程器設定開機觸發、未登入仍執行、低權限帳號、不啟動新執行個體、取消執行時間限制、失敗每分鐘重試至多三次。程式填專案內 `.venv\Scripts\python.exe` 完整路徑，引數填 `-B -X utf8 main.py --discord`，起始目錄填專案根。確認中文路徑、開機尚未連網、登出、重開機、重複啟動及短暫失網，觀察超過 72 小時。主機休眠或關機時無法服務。若送達與歷史不符、重複計次、資料污染或危機回覆不合格，停用排程並回退。
