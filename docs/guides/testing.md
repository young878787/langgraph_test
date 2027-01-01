# 測試

現行規則以此為準（[ADR 0001](../decisions/0001-docs-structure.md)）。

## 聊天、語音與情緒

- 先重現本次改動對應的案例，再以 `.venv/Scripts/python.exe -B scripts/test_voice_perception.py` 或 `.venv/Scripts/python.exe -B scripts/chat/test_chat_modes.py` 驗證相關路徑。離線測試使用 mock、假 HTTP 和可控制的評分器，日誌與存檔隔離。詳細驗收見[修復計畫 §5](../plans/completed/2026-12-27-rushia-project-review.md)。
- 回歸時逐支執行 `scripts/test_*.py`、`scripts/chat/test_*.py`、`scripts/voice/test_*.py`、`scripts/affect/test_*.py`，2026-12-27 起沒有已知失敗。`scripts/test_memory_changes.py` 已改為短期上下文測試，檔頭逐項對應舊的摘要案例。保留有意變更的前後差異及理由。lint 不替代行為測試，CI 也不執行行為測試。
- 改情緒參數、公式或詞卡時，跑 `scripts/affect/test_engine.py` 與 `test_prompt.py`，180 秒恢復上限與長劇本預期不得放寬；換情緒模型另跑 `test_appraisal.py`，並用 `scripts/affect/trace_script.py` 重看長劇本。
- 真實 LLM 不進自動測試，用 [`scripts/replay_pipeline.py --with-response`](../flows/replay-pipeline.md) 執行：`--scenario long --repeat 2` 量首字延遲，`--scenario crisis` 列出危機語句的回覆供使用者逐則確認（契約 A1）。同時送出多個請求會讓每個變慢，量延遲時要單獨跑。
- 改編排提示詞或主動發話時，另跑 `scripts/runtime/check_line.py` 的 `mix`（編排與台詞的混合題）與 `flow`（寫進資料庫的整條流程），跑之前先用 `--dry` 看預估次數。同一份提示詞配同一題最多送 2 次，累計 200 次就停止，紀錄在 `logs/acceptance/db-schedule/requests.jsonl`；停下後先由使用者決定是否繼續。通過標準見 [ADR 0017](../decisions/0017-schedule-in-database.md) 的計畫書。

## Discord 離線驗證

在根目錄跑 `.venv/Scripts/python.exe -B -X utf8 -m unittest discover -s scripts/discord`。測試自行用 `initdb` 在暫存目錄開一次性 PostgreSQL（需安裝伺服器程式，以 Linux 為準），不讀 `DATABASE_URL`。逐筆中止收件、送前、分段回執與結算，重開兩次。檢查 20 輪可見範圍、不清除舊紀錄、逐筆安排的結局與回看查詢、帳號綁定和強制中止後照常主動開口。日誌只接受運行指標，測試不得接觸正式 token、正式資料庫或 CLI 存檔。改表結構時跑 `scripts/discord/test_postgres.py`。

安裝 `requirements.txt` 後逐支執行 `scripts/discord/test_*.py`。Gateway 以 SDK 派發假訊息，送件以 loopback HTTP 核對回執、冷卻、取消和重試。本機六欄模型須就緒，外部生成使用替身。人工與實際常駐驗收見[私訊手冊](discord-text-server.md)。勿以假平台或本機六欄通過推定真實 LLM、Discord 或長期服務合格。
