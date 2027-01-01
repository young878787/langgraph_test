# ADR 索引

ADR 只記「為什麼」。**專案目標與邊界看 `docs/guides/project-contract.md`，現行規則看 `docs/guides/coding-style.md`、`docs/guides/testing.md` 與 lint**；要知道理由或要推翻規則時，先在這裡找到相關的 ADR 再打開。

- **被修改／取代**：後來修改或取代這份部分內容的 ADR。
- **強制方式**：違反時會擋下來的檢查（寫法見下）；`—` 表示只靠文字或人工。
- 新增 ADR、改狀態行時同步這張表；`<文件一致性測試>` 檢查一致性。

| 編號 | 標題 | 狀態 | 領域 | 被修改／取代 | 強制方式 |
|---|---|---|---|---|---|
| [0001](0001-docs-structure.md) | 文件結構 | 採用 | 文件 | — | — |
| [0002](0002-voice-perception-and-va.md) | 語音輸入判停與 VA 情緒記錄 | 採用 | 語音、情緒 | [0008](0008-chat-voice-and-emotion-recovery.md) 第 4 條 | `test:scripts/test_voice_perception.py` |
| [0003](0003-speech-emotion.md) | 語音情緒（emotion2vec）與 ASR 並行記錄 | 採用 | 語音、情緒 | [0008](0008-chat-voice-and-emotion-recovery.md) 第 3、4 條 | `test:scripts/test_voice_perception.py` |
| [0004](0004-project-contract.md) | 專案契約：目標、邊界與短期上下文 | 採用 | 專案 | — | — |
| [0005](0005-no-semantic-event-classification.md) | 不做語意事件分類，改為回覆後自由解讀 | 採用 | 情緒 | [0008](0008-chat-voice-and-emotion-recovery.md) 第 2、3 條 | — |
| [0006](0006-proactive-contact-and-sleep.md) | 長時間主動找人與作息 | 採用 | 生命週期 | — | — |
| [0007](0007-six-field-emotion.md) | 六欄情緒定義 | 採用 | 情緒 | — | — |
| [0008](0008-chat-voice-and-emotion-recovery.md) | 先修聊天與語音，六欄由本機估算並限時恢復 | 採用 | 聊天、語音、情緒 | — | — |
| [0009](0009-six-field-emotion-engine.md) | 六欄情緒引擎接入聊天 | 採用 | 情緒、聊天 | — | `test:scripts/affect/test_engine.py`、`test:scripts/affect/test_prompt.py` |
| [0010](0010-dialogue-life.md) | 對話、生命週期與追蹤 | 採用 | 聊天、記憶 | [0013](0013-continuous-scene-line.md) 第 1 條 | `test:scripts/runtime/test_events.py` |
| [0011](0011-prepared-proactive-lines.md) | 主動發話先備好台詞，到期確認後才送出 | 採用 | 生命週期、聊天 | [0013](0013-continuous-scene-line.md) 第 1、2 條 | `test:scripts/runtime/test_loop.py`、`test:scripts/runtime/test_silence.py` |
| [0012](0012-discord-text.md) | Discord 私訊以平台回執結算 | 採用 | 聊天、保存 | [0014](0014-discord-no-consent-gate.md) 第 1 條、[0015](0015-postgres-storage.md) 第 3 條、[0017](0017-schedule-in-database.md) 第 5 條 | `test:scripts/discord/` |
| [0013](0013-continuous-scene-line.md) | 沉默時沿同一條情境線持續開口，由 AI 提議、後端核對 | 採用 | 生命週期、聊天、保存 | [0014](0014-discord-no-consent-gate.md) 第 1、2 條、[0016](0016-short-line-ends.md) 第 1、2、3、6 條、[0017](0017-schedule-in-database.md) 第 7 條 | `test:scripts/runtime/test_line.py`、`test:scripts/discord/test_database.py` |
| [0014](0014-discord-no-consent-gate.md) | Discord 不設主動聯絡開關 | 採用 | 聊天、生命週期 | — | `test:scripts/discord/test_bot.py` |
| [0015](0015-postgres-storage.md) | 持久資料存 PostgreSQL，結構由 Alembic 管理 | 採用 | 保存、部署 | — | `test:scripts/discord/test_postgres.py`、`test:scripts/discord/test_database.py` |
| [0016](0016-short-line-ends.md) | 沉默時最多再說三次就交給長聯絡，次數由互動意願與 AI 共同決定 | 採用 | 生命週期、聊天、情緒 | [0017](0017-schedule-in-database.md) 第 1、3、7 條 | `test:scripts/runtime/test_line.py`、`test:scripts/affect/test_engine.py` |
| [0017](0017-schedule-in-database.md) | 開口的次數與時段交給 AI，每筆安排與結局都存進資料庫 | 採用 | 生命週期、聊天、保存 | — | `test:scripts/runtime/test_line.py`、`test:scripts/discord/test_database.py`、`test:scripts/discord/test_schedule.py`、`test:scripts/discord/test_postgres.py` |

## 引用寫法

| 前綴 | 指的是 | 例 |
|---|---|---|
| `rule:` | ast-grep 規則 id（`rules/`） | `rule:subprocess-needs-timeout` |
| `eslint:` | ESLint 自訂規則名 | `eslint:no-window-show` |
| `contract:` | `.importlinter` 的契約 | `contract:C1` |
| `npm:` | `package.json` 的指令 | `npm:typecheck` |
| `test:` | repo 裡的測試檔或目錄 | `test:tests/unit/test_x.py` |
| `script:` | repo 裡的腳本 | `script:scripts/check_file_lines.py` |

統一寫法的好處是可以寫測試檢查「引用的東西真的存在」（第 7 節）。


## 規則

1. **只記理由**：背景、當時的實測、使用者的決定、取捨。寫成之後**內文不再修改**，只有狀態行可以補註。
2. 編號四位數、只增不重用；檔名 `NNNN-slug.md`（slug 小寫英數與 `-`）。
3. **改決定**（同一個 commit 做完）：
   - 先問使用者；
   - 新增一份 ADR 寫理由，狀態行寫「修改 [舊號] 第 N 條」或「取代 [舊號]」；
   - 舊 ADR 狀態行補註「第 N 條被 [新號] 修改／被 [新號] 取代」；
   - 更新 `docs/decisions/README.md` 索引；
   - 更新 coding-style／testing.md 的現行規則。
4. 放寬 lint 設定、自訂規則、依賴契約、行數上限，**等同改決策**，比照第 3 條。

## 範本

```markdown
# NNNN <標題>

- 狀態：採用（修改 [MMMM](MMMM-slug.md) 第 N 條）
- 日期：YYYY-MM-DD
- 來源：[計畫書](../plans/completed/YYYY-MM-DD-slug.md) §N；使用者 YYYY-MM-DD 的決定

## 背景

<為什麼需要決定；當時的實測數字>

## 決定

1. **<重點>**：<內容>
2. ...

## 後果

- <這個決定帶來的限制、還沒解決的問題、之後被哪份 ADR 處理（只能在狀態行補，內文寫成時就定了）>
```

狀態用：`採用`、`棄用`、`被 NNNN 取代`。

