# 測試

現行規則以此為準（[ADR 0001](../decisions/0001-docs-structure.md)）。

## 聊天、語音與情緒

- 先重現本次改動對應的案例，再以 `.venv/Scripts/python.exe -B scripts/test_voice_perception.py` 或 `.venv/Scripts/python.exe -B scripts/test_response_finalization.py` 驗證相關路徑。離線測試使用 mock、假 HTTP 和可控制的評分器，日誌隔離。詳細驗收見[修復計畫 §5](../plans/completed/2026-12-27-rushia-project-review.md)。
- 回歸時逐支執行 `scripts/test_*.py`、`scripts/chat/test_*.py`、`scripts/voice/test_*.py`、`scripts/affect/test_*.py`，2026-12-27 起沒有已知失敗。`scripts/test_memory_changes.py` 已改為短期上下文測試，檔頭逐項對應舊的摘要案例。保留有意變更的前後差異及理由。lint 不替代行為測試，CI 也不執行行為測試。
- 聊天與語音修復已於 2026-12-27 結案，接著是[六欄計畫](../plans/active/2026-12-24-rushia-six-field-emotion.md)的離線測試。另跑其子目錄測試，涵蓋成功、部分及完全未送出，使用可控時鐘驗 C13/A5 與 C18/A17。
