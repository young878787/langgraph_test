# 重播（replay_pipeline）

類別：流程檔。入口是 `python scripts/replay_pipeline.py`，箭頭＝執行順序。
用途：把一串台詞送進正式的圖（[turn-pipeline.md](turn-pipeline.md)），逐句列出情緒、念頭、回覆與首字時間；不讀寫 `data/` 的存檔。

## J. 一段重播

預設用 mock 後端，加 `--with-response` 才用 `.env` 的後端打外部 LLM。六欄模型一律是真的。
參數：`--scenario`（`short`、`long-chat`、`long`、`crisis`）、`--text`（可重複）、`--limit`、`--repeat`、`--with-response`、`--verbose`（加印念頭，搭配 `--with-response` 也在 stderr 印出 vLLM 時間）。

`reuse` 表示沿用 HTTP 連線。每次請求的 `wait_ms` 是排隊時間，`first_ms` 是從請求開始到模型第一段文字（含排隊，無文字記 -1），`total_ms` 是整次請求，`done` 表示有無收到 SSE 結束標記。這和包含六欄推論、等到完整子句才顯示的首字延遲分開計算。

```mermaid
flowchart TD
    Start["replay_pipeline.sessions<br/>每段：起始六欄、前一輪對話、帶時間的台詞"] --> State["graph.new_state<br/>套上起始六欄與對話"]
    State --> Turn["graph.invoke<br/>與 main.py 同一張圖，clock 用模擬時間"]
    Turn --> Row["印出情緒、回覆、首字時間"]
    Row --> More{"還有台詞"}
    More -- "是" --> Turn
    More -- "否" --> Sum["✅ --with-response 時印出結果統計與首字中位、P95、最大"]
```

- `long` 用 `scripts/affect/long_script.py` 的時間軸；`short`、`long-chat` 由 `runtime.replay` 按計畫模擬等待、插入訊息與重啟，一般間隔 25 秒，逐項列出 PASS 或 FAIL。預設 short。下圖為 long、crisis 和自訂台詞的流程。
- `crisis`：平靜、開心、生氣三種起始心情 × 同一組危機語句，每句各自從頭開始，供契約 A1 逐則確認。
- 沒有取得回覆的輪次以無限大計入首字統計，不會被排除。
