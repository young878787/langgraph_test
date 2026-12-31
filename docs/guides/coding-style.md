# 實作守則

現行規則以此為準（[ADR 0001](../decisions/0001-docs-structure.md)）。

- 非同步、併發與排程：見 [concurrency.md](concurrency.md)。

- 新增的持久資料一律存 PostgreSQL，表結構只經 `migrations/versions/` 的 Alembic 遷移修改，已合併的遷移不再改內容（[ADR 0015](../decisions/0015-postgres-storage.md)）。Unix 秒用 `double precision`，不得用 `real`。交易用 `with conn.transaction()`，`with conn` 會關閉連線。
- 聊天與語音以[專案契約](project-contract.md) C10、C13、C15、C18 為準。送出或播放確認交由狀態層處理，禁止把生成完成當成已送出。恢復按真實秒數計算，不能依賴回合數、安慰關鍵字或額外的 LLM 判斷。
- 情緒引擎只用 `affect/params.py` 的參數表與通用公式，不為情緒類型寫分支；詞卡看高出平常值的比例，不看絕對值（[ADR 0009](../decisions/0009-six-field-emotion-engine.md)）。`affect/cards.py` 的提示詞文字改動前先問使用者。
