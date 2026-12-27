# main.py 命令列入口

類別：流程檔。入口是 `python main.py`，箭頭＝執行順序。
`main.py` 是唯一的使用者入口；每一輪都落到 [turn-pipeline.md](turn-pipeline.md) 的圖（`graph.invoke`）。
`main.py` 開頭會先把 `src/` 放進 `sys.path`、載入 `.env`、依 `RANDOM_SEED` 設亂數種子，所以 `ruff.toml` 對它放寬 E402。

## H. 啟動與模式選擇

階段：同步、單執行緒；只有 `input()` 會阻塞等使用者。

```mermaid
flowchart TD
    Start["main.main"] --> Logs["logger.init_logs<br/>建立 logs/ 與 error.log、prompts.md"]
    Logs --> Key{"providers.validate_backend 通過"}
    Key -- "否：後端未知、必填設定空白" --> Stop["❌ 印出缺少的設定並結束"]
    Key -- "是" --> Arg{"sys.argv 含 --continuous"}
    Arg -- "是" --> Cont["⏭️ main.continuous_validation<br/>逐輪進入 turn-pipeline A"]
    Arg -- "否" --> Menu{"選單輸入（預設 1）"}
    Menu -- "1" --> Cont
    Menu -- "2" --> Inter["⏭️ main.interactive_chat<br/>逐輪進入 I"]
    Menu -- "3" --> Chat["⏭️ main.continuous_chat_mode<br/>逐輪進入 I"]
    Menu -- "4" --> Bye["⏭️ 離開"]
    Menu -- "其他" --> Bad["❌ 印出無效選擇並結束"]
```

三個模式的差異：

| 選單 | 函式 | 輸入來源 | 記憶 | 顯示方式 | 特有指令 |
|---|---|---|---|---|---|
| 1（或 `--continuous`） | `main.continuous_validation` | `scenario_runner.CONTINUOUS_SCENARIO`（17 句）逐輪自動送出 | 有，但不讀寫存檔 | 整輪完成才顯示 | 無；結束時印情緒軌跡、姿態分佈 |
| 2 | `main.interactive_chat` | 鍵盤 `input()` | 無（`memory_enabled=False`）；情緒數值仍逐輪累積 | 見 I | `quit`／`exit` |
| 3 | `main.continuous_chat_mode` | 鍵盤 `input()` | 有；啟動時由 `history_store.load` 接回最近 10 輪 | 見 I | `quit`／`exit`、`reset`（重建 state 並刪除存檔）、`hist`（列歷史） |

- 模式 1 的每輪例外由 `continuous_validation` 自己捕捉：`logger.log_error` 後記為 `response_outcome="failed"`，顯示系統提示，不中斷場景。
- 模式 2、3 的例外在迴圈內捕捉、印出錯誤後繼續下一輪；`KeyboardInterrupt` 跳出迴圈。
- 每輪結束都由 `main._log_turn` 呼叫 `logger.log_prompt`（寫 `logs/prompts.md`），其失敗只記 `log_error`，不影響對話。

## I. 單輪：顯示、存檔與紀錄

階段：同步。模式 2、3 共用；串流與否由 `response.generate_response` 決定（見 turn-pipeline F），`main.py` 只負責顯示收到的文字。

```mermaid
flowchart TD
    Turn["使用者送出一輪"] --> Start["main._ReplyView.start<br/>開始計時"]
    Start --> Invoke["graph.invoke<br/>完整圖：含 respond、writeback"]
    Invoke -. "每段文字" .-> Emit["_ReplyView.emit<br/>印出；第一段時記 ttfb_ms"]
    Invoke --> Finish["_ReplyView.finish<br/>寫入 ttfb_ms、total_ms"]
    Finish --> Save{"模式 3、可存檔且 response 非空"}
    Save -- "是" --> Store["history_store.save<br/>寫暫存檔再替換 data/chat_history.json"]
    Save -- "否" --> Log
    Store --> Log["main._log_turn 寫 logs/prompts.md"]
    Log --> Outcome{"main._turn_notice"}
    Outcome -- "ok" --> Ok["✅ 情緒條、姿態、節奏、記憶輪數"]
    Outcome -- "partial、failed、固定台詞" --> Notice["⚠️ 同左，另加系統提示"]
```

- `ttfb_ms` 從使用者送出算到第一段文字印出，含 judge 時間；沒有送出任何文字時為 None，紀錄寫「無（沒有送出文字）」，不得當成成功的首字。`total_ms` 是整輪。
- 紀錄的後端、模型、溫度、串流與呼叫次數都取自 state 裡的實際值，不取設定值。
- 存檔（契約 C17）只有對話原文與版本號，是未加密的 JSON，`/data/` 不進版控。檔案損壞時改名為 `chat_history.json.bad-<時間>` 保留，從空白開始；讀不到（例如權限不足）時本次不存檔，避免蓋掉既有內容。
- 存檔失敗只提示，對話照常；情緒數值不存，重啟後回到初值。
