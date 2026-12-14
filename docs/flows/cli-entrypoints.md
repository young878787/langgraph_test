# main.py 命令列入口

類別：流程檔。入口是 `python main.py`，箭頭＝執行順序。
`main.py` 是唯一的使用者入口；每一輪都落到 [turn-pipeline.md](turn-pipeline.md) 的圖（`graph.invoke`）。
`main.py` 開頭會先把 `src/` 放進 `sys.path`、載入 `.env`、依 `RANDOM_SEED` 設亂數種子，所以 `ruff.toml` 對它放寬 E402。

## H. 啟動與模式選擇

階段：同步、單執行緒；只有 `input()` 會阻塞等使用者。

```mermaid
flowchart TD
    Start["main.main"] --> Logs["logger.init_logs<br/>建立 logs/ 與 error.log、prompts.md、memory.md"]
    Logs --> Arg{"sys.argv 含 --continuous"}
    Arg -- "是" --> Cont["⏭️ main.continuous_validation<br/>逐輪進入 turn-pipeline A"]
    Arg -- "否" --> Key{"AgentConfig.backend == openrouter 且<br/>OPENROUTER_API_KEY 為空或長度 < 30"}
    Key -- "是" --> Stop["❌ 印出錯誤並結束（key 開頭不是 sk-or- 只警告）"]
    Key -- "否" --> Menu{"選單輸入（預設 1）"}
    Menu -- "1" --> Cont
    Menu -- "2" --> Inter["⏭️ main.interactive_chat<br/>逐輪進入 I"]
    Menu -- "3" --> Chat["⏭️ main.continuous_chat_mode<br/>逐輪進入 I"]
    Menu -- "4" --> Bye["⏭️ 離開"]
    Menu -- "其他" --> Bad["❌ 印出無效選擇並結束"]
```

三個模式的差異：

| 選單 | 函式 | 輸入來源 | state 起點 | 串流條件 | 特有指令 |
|---|---|---|---|---|---|
| 1（或 `--continuous`） | `main.continuous_validation` | `scenario_runner.CONTINUOUS_SCENARIO`（17 句）逐輪自動送出 | `graph.new_state`；`memory_enabled=True`、`mode="continuous"` | 恆不串流 | 無；結束時印情緒軌跡、姿態分佈 |
| 2 | `main.interactive_chat` | 鍵盤 `input()` | `graph.new_state`，不另設 `mode`／`turn_count` | 見 I | `quit`／`exit` |
| 3 | `main.continuous_chat_mode` | 鍵盤 `input()` | `graph.new_state`；`memory_enabled=True`、`mode="continuous"`，並自己累計 `turn_count` | 見 I | `quit`／`exit`、`reset`（重建 state）、`hist`（列歷史） |

- 選單 2 的說明文字寫「無記憶」，但 `state.initial_state` 的 `memory_enabled` 取自 `config.AgentConfig.memory_enabled`（預設 True），所以實際上選單 2 同樣會累積 `conversation_history` 與長期記憶。
- 模式 1 的每輪例外由 `continuous_validation` 自己捕捉：`logger.log_error` 後改用固定台詞並把 `action_stance` 設為 deadpan，不中斷場景。
- 模式 2、3 的例外在迴圈內捕捉、印出錯誤後繼續下一輪；`KeyboardInterrupt` 跳出迴圈。
- 每輪結束都呼叫 `logger.log_prompt`（寫 `logs/prompts.md`），其失敗只記 `log_error`，不影響對話。

## I. 單輪：非串流與串流

階段：同步；串流路徑會逐 chunk 印出，並在圖外自行做後處理與 `writeback`。
串流條件：`AgentConfig.streaming_enabled`（預設 True）**且** `AgentConfig.backend` 為 `google`、`google_ai_studio`、`gemini` 其中之一；其餘後端（含 mock、openrouter）走非串流。
只有模式 2、3 有串流；模式 1 一律非串流。

```mermaid
flowchart TD
    Turn["使用者送出一輪"] --> Mode{"streaming_enabled 且 backend 為 google 系"}
    Mode -- "否" --> Invoke["graph.invoke<br/>完整圖：含 respond、writeback"]
    Mode -- "是" --> InvokePart["graph.invoke<br/>build_graph(interrupt_before_respond=True)，停在 respond 前"]
    Invoke --> Log
    InvokePart --> Prompt["prompting.build_prompts<br/>依 response_length 選 max_output_tokens"]
    Prompt --> Stream[["provider.generate_stream<br/>逐 chunk 印出並量 ttfb_ms、total_ms"]]
    Stream --> Err{"串流過程拋例外"}
    Err -- "是" --> Fallback[["provider.generate（模式 3 先試 generate_with_history）"]]
    Err -- "否" --> Final
    Fallback --> Final["main._finalize_streamed_response<br/>clean_response → coerce_plain_response → smart_truncate → validators.finalize_response"]
    Final --> Wb["writeback.writeback<br/>main.py 手動呼叫並 state.update"]
    Wb --> Log["logger.log_prompt 寫 logs/prompts.md"]
    Log --> Show["✅ 顯示情緒條、姿態、節奏、後備模式提示"]
```

- 串流路徑下 `response.generate_response` **不會執行**；它的後處理（清理、截斷、`validators.finalize_response`、修正重試、fallback）由 `main._finalize_streamed_response` 重做一遍，政策與圖路徑一致（見 turn-pipeline F）。
- 若 `finalize_response` 有重試或 fallback，終端機已印出原始串流內容，之後再追加一行「↪️ 修正後回覆」；寫進 `state["response"]` 與歷史的是修正後版本。
- `providers.GoogleAIStudioProvider.generate_stream` 失敗時不拋例外，而是 yield 一段「[串流失敗: …]」文字；所以上圖 `Err` 的「是」分支對 Google 後端實務上很少觸發，失敗文字會直接進入 `finalize_response`（長度足夠即視為有效回覆）。
- 非串流路徑的 `ttfb_ms` 為 None；串流路徑才有數值，`log_prompt` 照單記錄。
- `providers.OpenRouterProvider.generate_stream`（以及 mock）本身是整段生成後逐字吐出，但因上述條件不會被 `main.py` 用到。
