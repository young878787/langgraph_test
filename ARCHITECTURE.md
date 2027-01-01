# 架構

目標與邊界見[專案契約](docs/guides/project-contract.md)；本頁只列分層，流程與模組細節見 [docs/flows](docs/flows/README.md)。

對話、生命週期與追蹤的決策見 [ADR 0010](docs/decisions/0010-dialogue-life.md)，交付範圍見 [v3.0 結案計畫](docs/plans/completed/AI_VT_v3.0/AI_VT_v3.0.md)。主動發話的預備與到期確認見 [ADR 0011](docs/decisions/0011-prepared-proactive-lines.md)。

## 分層

| 層 | 位置 | 職責 |
|---|---|---|
| 入口 | `main.py`、`scripts/replay_pipeline.py` | 選單、顯示、存檔、紀錄、重播 |
| Discord 私訊 | `src/agent/discord_bot/` | 本人私訊、Gateway、送件、PostgreSQL 裡的對話、安排與運行紀錄。見[手冊](docs/guides/discord-text-server.md)、[ADR 0012](docs/decisions/0012-discord-text.md) 及 [ADR 0017](docs/decisions/0017-schedule-in-database.md) |
| 資料庫 | `src/agent/postgres.py`、`migrations/` | 連線、單一寫入者鎖、Alembic 結構版本。見[部署手冊](docs/guides/deploy.md#資料庫)及 [ADR 0015](docs/decisions/0015-postgres-storage.md) |
| 圖 | `src/agent/graph.py`、`src/agent/nodes/` | `appraise → respond → writeback`，Discord 在 respond 後加 delivery，兩路共用回寫 |
| 生命週期 | `src/agent/events/`、`src/agent/tracking/`、`src/agent/runtime/` | 作息、情境線與承諾的核對、背景編排、主動發話與存檔。見 [ADR 0013](docs/decisions/0013-continuous-scene-line.md)、[ADR 0016](docs/decisions/0016-short-line-ends.md)、[ADR 0017](docs/decisions/0017-schedule-in-database.md) |
| 情緒引擎 | `src/agent/affect/` | 六欄的累積、消退、破防、表達與提示詞；純計算 |
| 本機感知 | `src/agent/perception/` | 六欄推論；語音辨識、判停、語音情緒（尚未接前端） |
| LLM | `src/agent/llm/` | vLLM／Google／mock 串流與輸出整理 |

`affect` 不依賴 `nodes`、`llm`、`perception`。

## 效能目標

| 指標 | 目標 | 現況 |
|---|---|---|
| 文字首字 | P95 < 3 秒 | 2.11 秒（2026-12-27，真 vLLM 58 輪）；4.20 秒（2026-12-29，遠端偏慢時 20 輪），待重量 |
| 首段聲音 | < 2 秒（契約） | TTS 尚未接上 |
