# main.py 命令列入口

類別：流程檔。入口是 `python main.py`，箭頭＝執行順序。
`main.py` 是唯一的使用者入口；每一輪都落到 [turn-pipeline.md](turn-pipeline.md) 的圖（`graph.invoke`）。
`main.py` 開頭會先把 `src/` 放進 `sys.path`，所以 `ruff.toml` 對它放寬 E402。

## H. 啟動與模式選擇

階段：同步、單執行緒；只有 `input()` 會阻塞等使用者。

```mermaid
flowchart TD
    Start["main.main"] --> Logs["logger.init_logs<br/>建立 logs/ 與 error.log、prompts.md"]
    Logs --> Key{"providers.validate_backend 通過"}
    Key -- "否：後端未知、必填設定空白" --> Stop["❌ 印出缺少的設定並結束"]
    Key -- "是" --> Arg{"sys.argv 含 --continuous"}
    Arg -- "是" --> Cont["⏭️ main.scripted_validation<br/>逐輪進入 turn-pipeline A"]
    Arg -- "否" --> Menu{"選單輸入（預設 1）"}
    Menu -- "1" --> Cont
    Menu -- "2" --> Inter["⏭️ main.chat，memory=False<br/>逐輪進入 I"]
    Menu -- "3" --> Chat["⏭️ main.chat，memory=True<br/>逐輪進入 I"]
    Menu -- "4" --> Bye["⏭️ 離開"]
    Menu -- "其他" --> Bad["❌ 印出無效選擇並結束"]
```

三個模式的差異：

| 選單 | 函式 | 輸入來源 | 記憶與存檔 | 特有指令 |
|---|---|---|---|---|
| 1（或 `--continuous`） | `main.scripted_validation` | `scenarios.CONTINUOUS_SCENARIO`（17 句）逐輪自動送出 | 有記憶，不讀寫存檔 | 無 |
| 2 | `main.chat`（`memory=False`） | 鍵盤 `input()` | 不帶歷史、不讀寫存檔；她的情緒在執行期間延續 | `quit`／`exit` |
| 3 | `main.chat`（`memory=True`） | 鍵盤 `input()` | 啟動時由 `main._load_saved` 接回最近 10 輪與情緒 | `quit`／`exit`、`reset`（清除對話與情緒，含存檔）、`hist`（列歷史） |

- 開始前先跑 `main._warm_up` 載入六欄模型，否則第一句會逾時；載入失敗只提示，仍可聊天。
- 每輪都走 `main._run_turn`（見 I）；例外在迴圈內捕捉、記 `logger.log_error` 並印出後繼續，狀態維持前一輪。模式 2、3 按 `KeyboardInterrupt` 跳出。

## I. 單輪：顯示、存檔與紀錄

階段：同步。三個模式共用 `main._run_turn`，存檔只有模式 3；`main.py` 只負責顯示收到的文字。

```mermaid
flowchart TD
    Turn["使用者送出一輪"] --> Start["main._ReplyView.start<br/>開始計時"]
    Start --> Invoke["graph.invoke<br/>appraise、respond、writeback"]
    Invoke -. "每段文字" .-> Emit["_ReplyView.emit<br/>印出；第一段時記 ttfb_ms"]
    Invoke --> Finish["_ReplyView.finish<br/>寫入 ttfb_ms、total_ms"]
    Finish --> Log["main._log_turn 寫 logs/prompts.md"]
    Log --> Show["印出 expression.describe 與記憶輪數<br/>六欄沒有結果、回覆中斷或失敗時另加系統提示"]
    Show --> Mode{"模式 3"}
    Mode -- "否" --> Done["⏭️ 不存檔"]
    Mode -- "是" --> Save["main._save"]
    Save --> Reply{"response 非空"}
    Reply -- "是" --> History["✅ history_store.save<br/>data/chat_history.json"]
    Reply -- "否" --> Affect
    History --> Affect["✅ affect_store.save<br/>data/affect_state.json"]
```

- `ttfb_ms` 從使用者送出算到第一段文字印出，含六欄推論時間；沒有送出任何文字時為 None，紀錄寫「無（沒有送出文字）」，不得當成成功的首字。`total_ms` 是整輪。
- 紀錄的後端、模型、溫度、串流與請求次數都取自 state 裡的實際值，不取設定值。`logger.log_prompt` 失敗只記 `log_error`，不影響對話。
- 兩份存檔分開，都是未加密的 JSON，先寫暫存檔再替換，`/data/` 不進版控：對話原文（契約 C17），與六欄、底色層、時間、各欄級別。沒有取得回覆的那一輪不存對話，但情緒照存。
- 重啟後不預先推進時間，由下一輪的 appraise 一次補算，結果與沒有關閉相同。
- 其中一份損壞時改名為 `<檔名>.bad-<時間>` 保留，那一份從頭開始，另一份照常；讀不到（例如權限不足）時那一份本次不存檔，避免蓋掉既有內容。存檔失敗只提示。
