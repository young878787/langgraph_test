# 實作守則

現行規則以此為準（[ADR 0001](../decisions/0001-docs-structure.md)）。

- 非同步、併發與排程：見 [concurrency.md](concurrency.md)。

- 聊天與語音以[專案契約](project-contract.md) C10、C13、C15、C18 為準。送出或播放確認交由狀態層處理，禁止把生成完成當成已送出。恢復按真實秒數計算，不能依賴回合數、安慰關鍵字或額外的 LLM 判斷。
