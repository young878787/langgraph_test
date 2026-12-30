# Discord 本人私訊服務

這是 Windows 上的單人文字服務。實際試聊、真人判讀、開機自動啟動及超過 72 小時的運行仍待驗證。先用前景模式驗收，通過後再安排常駐。入口與流程見[流程 O](../flows/cli-entrypoints.md)，設計理由見 [ADR 0012](../decisions/0012-discord-text.md)。

## 試聊前

1. 確認只在本人 DM 使用，Bot 從空白狀態開始，CLI 保留原有存檔。確認接受下方資料政策、`!start` 同時授權聊天與主動聯絡，以及完整停機期間不補收。
2. 在 [Discord Developer Portal](https://discord.com/developers/applications) 建立專用 Bot，關閉公開安裝。裝到本人控制的私人伺服器，確認能開啟一對一私訊。只訂閱 DM，不需要管理員、訊息內容特權、成員、狀態或語音權限。發佈可存取的資料政策與更正、刪除途徑後，將其網址填入 Portal。
3. 使用低權限帳號執行，限制專案的 `.env`、`data/discord/`、`logs/runtime/` 及暫存與備份存取權。核對磁碟靜態加密、系統時區 `Taipei Standard Time`、本機六欄模型 `AI_models/rushia_emotion/` 及到 Discord、模型服務的對外連線。無需公開連接埠。
4. 在專案根的 `.env` 內填入 `DISCORD_BOT_TOKEN` 和 `DISCORD_OWNER_ID`。前者用 Bot Token，後者用本人「複製使用者 ID」的數字。不要把密鑰放在命令列、排程 XML、對話或驗收紀錄中。
5. 明確設定 `LLM_BACKEND`。vLLM 需要 `AI_API_URL` 和 `AI_MODEL`，可選 `AI_API_KEY`。遠端用 HTTPS，本機迴圈位址可用 HTTP。Google 使用既有 `GOOGLE_API_KEY`、`GOOGLE_MODEL`。先確認服務商的資料用途、保留及訓練條款。未設定或 mock 均拒絕啟動。

在根目錄以 PowerShell 執行。安裝指令會更新專案虛擬環境。

```powershell
uv pip install --python .venv\Scripts\python.exe -r requirements.txt
.venv\Scripts\python.exe -B -X utf8 main.py --discord
```

首次傳一則私訊，讀完說明後再傳 `!start`。用 `!status` 核對暖機、主動聯絡與記憶。伺服器訊息應無反應。結束前景程序用 Ctrl+C。不要與 `--continuous` 一起使用。

## 資料使用與本人操作

限本人試聊。僅處理新文字，不下載附件或抓取連結。普通文字含 `quit`、`reset`、`hist` 只當對話，驚嘆號開頭留給命令。服務為核對身分與去重保存綁定及必要 ID。最近撤回 ID 會保留至完整清除，避免舊授權重播。啟用後會將文字、近期上下文和相關追蹤給設定的模型生成回覆、整理事項或安排主動開口。六欄描述露西亞。原文不用於訓練或人員側寫，改善服務僅使用去識別或彙總資料。

| 操作 | 結果 |
|---|---|
| `!privacy`、`!status` | 查閱說明或啟用後的狀態，包含最近結果與未回次數 |
| `!start` | 同意試聊與主動聯絡。沒有新訊息時她會接著說自己在做的事，間隔由約 45 秒拉長到約 30 分鐘，直到你回覆、道別、她睡覺或 `!stop`。她說好 3 小時內要回來的時間會回來。之後的長聯絡間隔 3～12 小時，睡眠延後，連續三次未回即停 |
| `!stop` | 即使佇列已滿也立即阻止新的主動請求。既有聊天與追蹤整理可繼續。在途請求可能仍送達。`!start` 後立刻重新安排，不必先聊一句 |
| `!hist`、`!tracks` | 分頁查看目前上下文或追蹤。這些查詢不改沉默計時 |
| `!forget 3` | 移除第 3 筆追蹤並停本段主動開口。保留原話及日誌。需要更正時可重新提供正確內容 |
| `!reset` → `!reset confirm` | 讀完範圍後 30 秒內確認。重設上下文、情緒、作息、追蹤與說好的時間，保留授權與查閱紀錄 |
| `!erase` → `!erase confirm` | 30 秒內另行確認。停收並結束程序，關閉資料庫和日誌後刪除服務管理的本機資料。受理通知尚不能證明刪除完成 |

主動台詞上方的小字是旁白，寫出過了多久、她在做什麼。旁白不存進對話或日誌。若服務上次未正常關閉，上線時會提示一次，傳 `!start` 才恢復主動開口。

額外原文保留 30 天，現行最近 20 輪及其間的主動發話、待整理原文與有效追蹤按用途保留。運行日誌以 UTC 日輪替，保留當日及前六日，單檔約 4 MiB。清理在啟動及後續寫入時進行。停機期間不執行清理。完整清除後核對資料庫及其 journal、WAL、SHM 與 `discord.log` 和輪替檔均已消失。空的程序鎖檔可保留。服務不建立備份，自行另存的備份需同步處理。平台、外部模型副本另行管理，不保證物理抹除。重開應只能看到使用說明，無舊授權或上下文。

## 本機查閱與排錯

`logs/runtime/discord.log` 每行一筆 JSON，按 `turn` 對照資料庫。勿公開原文、ID 或密鑰。以下查詢僅在本機顯示最近一天的紀錄，請在私人終端執行。若要查單輪，將 WHERE 換為 `WHERE turn = 3`。

```powershell
@'
import sqlite3
db = sqlite3.connect("file:data/discord/chat.sqlite3?mode=ro", uri=True, timeout=1)
try:
    for row in db.execute("""
        SELECT turn,datetime(at,'unixepoch'),direction,message,kind,content,outcome,delivery
        FROM chat WHERE at >= unixepoch('now','-1 day') ORDER BY turn,at,message
    """):
        print(row)
finally:
    db.close()
'@ | .venv\Scripts\python.exe -B -X utf8 -c "import sys; exec(sys.stdin.buffer.read().decode('utf-8-sig'))"
```

`turns` 的 `generation` 是模型結果，`delivery` 記最後傳輸狀態，`outcome` 是回寫結果。用 `parts` 的 `turn,seq` 查分段。輸入時間取平台建立時間，輸出時間取本機確認時間，`platform_ms` 另從平台訊息 ID 計算首則建立時間差。成功僅表示平台接受。沒有主動開口時，查 `event` 為 `decision` 的紀錄，`reason` 會寫原因。本人未必看見或已讀。

- 佇列滿時依通知重送。尚未提交的排隊訊息可能因停機遺失。程序重啟不掃描私訊或重跑未完成生成。
- `unknown` 代表平台是否接受無法確認。僅保留已確認前綴，先檢查平台，避免自行重複送出。403 先修復權限，非正常退出或權限恢復後用 `!start` 重新授權。401 停機核對設定。
- 綁定不符、資料庫鎖定、損壞或提交失敗時停止服務，先保護原檔，確認帳號、程序鎖、磁碟、存取權與資料完整性。不要用 CLI 的 reset 修理。日誌寫入失敗會在本機警示。若需回退，停排程、確認程序退出，保留受保護的 Bot 資料，再切回原 CLI。

## 前景驗收與常駐

先做本人 DM 與公會拒收測試。試說「明天下午三點要面試」並追問時間，連發三則，累計 25 輪並中途重啟。逐則比對平台 ID、原文、情緒、整理、安靜、重返與追蹤。重設和清除只在隔離測試資料上操作。實際等候短沉默，於預備時傳新訊息，測短暫斷網、跨夜睡眠及長聯絡。真人另判讀虛構危機案例、相處自然度與三次未回時是否造成壓力。

同模型交替測 CLI 與 Discord，無背景、剛取消編排、剛取消生成各組每路至少 20 輪。分列排隊、本機推論、首字、全文、儲存、送達、主動到期偏差的中位數、P95（higher）、最大值與失敗數。CLI 首字與平台首則分列。不要以平台接受時間推算手機顯示時間。

只有前景及人工驗收通過後才做常駐測試。Windows 工作排程器設定開機觸發、未登入仍執行、低權限帳號、不啟動新執行個體、取消執行時間限制、失敗每分鐘重試至多三次。程式填專案內 `.venv\Scripts\python.exe` 完整路徑，引數填 `-B -X utf8 main.py --discord`，起始目錄填專案根。確認中文路徑、開機尚未連網、登出、重開機、重複啟動及短暫失網，觀察超過 72 小時。主機休眠或關機時無法服務。若撤回失效、送達與歷史不符、重複計次、資料污染或危機回覆不合格，停用排程並回退。
