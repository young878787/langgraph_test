# main.py 命令列入口

類別：流程檔。入口是 `python main.py`，箭頭＝執行順序。
`main.py` 是唯一的使用者入口；使用者每輪發言都落到 [turn-pipeline.md](turn-pipeline.md) 的圖（CLI 用 `graph.invoke`，Discord 用 `graph.ainvoke`）。
`main.py` 開頭會先把 `src/` 放進 `sys.path`，所以 `ruff.toml` 對它放寬 E402。

## H. 啟動與模式選擇

`--discord` 單獨使用，在初始化 CLI 日誌前分流到 Discord Gateway。僅已核對的本人私訊可進入有界佇列。普通文字走 `Session.say` 與 `graph.ainvoke`，先在獨立資料庫提交收件，只有平台確認的回覆能進入歷史。

其他模式啟動與選單同步。模式 3 將鍵盤輸入移到執行緒，常駐迴圈使用容量 32 的佇列，滿載等待。

```mermaid
flowchart TD
    Start["main.main"] --> Mode{"單獨使用 --discord"}
    Mode -- "參數衝突" --> Invalid["❌ 拒絕啟動"]
    Mode -- "是" --> Bot["⏭️ Discord，見 O"]
    Mode -- "否，且未指定 --discord" --> Logs["logger.init_logs<br/>建立 logs/runtime/ 與 error.log、prompts.md"]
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
| 1（或 `--continuous`） | `main.scripted_validation` | `scenarios.CASES`，六短兩長 | 各題獨立，使用暫存區 | 無 |
| 2 | `main.chat`（`memory=False`） | 鍵盤 `input()` | 不帶歷史、不讀寫存檔；她的情緒在執行期間延續 | `quit`／`exit` |
| 3 | `main.chat`（`memory=True`） | 鍵盤 `input()` | 啟動時由 `main._load_saved` 接回最近 20 輪與情緒，另接回作息與追蹤 | `quit`／`exit`、`reset`（清除對話、情緒、追蹤和作息存檔）、`hist`（列歷史）、`tracks`、`forget <編號>` |

- 開始前先跑 `main._warm_up` 載入六欄模型，否則第一句會逾時；載入失敗只提示，仍可聊天。
- 互動模式的回覆走 `main._run_turn`（見 I）；例外在迴圈內捕捉、記 `logger.log_error` 並印出後繼續，狀態維持前一輪。模式 2、3 按 `KeyboardInterrupt` 跳出。

## I. 單輪：顯示、存檔與紀錄

模式 2、3 共用 `main._run_turn`，存檔只有模式 3；`main.py` 只負責顯示收到的文字。

```mermaid
flowchart TD
    Turn["使用者送出一輪"] --> Start["main._ReplyView.start<br/>開始計時"]
    Start --> Invoke["graph.invoke<br/>appraise、respond、writeback"]
    Invoke -. "每段文字" .-> Emit["_ReplyView.emit<br/>印出；第一段時記 ttfb_ms"]
    Invoke --> Finish["_ReplyView.finish<br/>寫入 ttfb_ms、total_ms"]
    Finish --> Log["main._log_turn 寫 logs/runtime/prompts.md"]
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
- 對話和情緒分開，都是未加密的 JSON，先寫暫存檔再替換，`/data/` 不進版控：對話原文（契約 C17），與六欄、底色層、時間、各欄級別。沒有取得回覆的那一輪不存對話，但情緒照存。
- 重啟後不預先推進時間，由下一輪的 appraise 一次補算，結果與沒有關閉相同。
- 其中一份損壞時改名為 `<檔名>.bad-<時間>` 保留，那一份從頭開始，其餘照常；讀不到（例如權限不足）時那一份本次不存檔，避免蓋掉既有內容。存檔失敗只提示。

## 選單 3 的主動發話

`runtime.loop.Loop` 等下一個期限或新輸入。詳見[事件手冊](../guides/event-handbook.md)。

```mermaid
flowchart TD
    Reply["回覆送達"] --> Plan["Session.plan，立刻在背景編排<br/>整理追蹤、承諾，決定 0～3 拍與時段；後端核對、算好到期時刻"]
    Plan --> Wait["Loop.run<br/>等下一個期限或輸入"]
    Plan -- "0 拍" --> End["短線結束，之後是 3～12 小時的長聯絡"]
    Wait --> Prepare["Session.prepare，到期前 10 秒（life.LEAD）<br/>挑素材、生成，只放記憶體"]
    Prepare --> Due["到期；還沒備好就等生成完"]
    Due --> Check{"Session.confirm<br/>逐項確認"}
    Check -- "通過" --> Send["✅ 先存檔再顯示旁白與台詞，只有台詞寫歷史"]
    Send -- "還有拍" --> Wait
    Send -- "最後一拍" --> End
    Check -- "不通過" --> Drop["⏭️ 丟棄並記錄原因，不重新生成"]
    Wait -. "使用者送出訊息、forget、reset" .-> Cancel["⏭️ 作廢台詞、背景工作與還沒說的拍<br/>承諾保留，拍留給下次編排參考"]
```

- 她睡著時不備台詞。作息、追蹤事項與情緒都以到期時刻計算，到期時再以當下時刻確認一次。
- 素材不貼使用者的原句，每一拍都帶本段對話、目前情境與這一拍的方向；長時間聯絡不帶對話。到期追蹤事項仍由 `<memory>` 附原話。
- `events.life.line_reason` 擋下含「露西亞」、與她說過的任一則完全相同的台詞。這段已經問過對方時另擋問句，非承諾的台詞不得再約時間。
- `hist`、`tracks` 不作廢台詞。正在生成時，指令等生成結束才顯示。
- 沒說出口的長時間聯絡另選時間，不計入沒回應的次數。正在串流的文字回覆照常完成。

完整回覆後登記原話並立刻編排。背景模型有 10 秒時限，第一次失敗會在第一拍前再試一次，再失敗就結束短線。每次回覆只編排一次，沒有新訊息時不再呼叫模型。

編排看得到消退到當下的互動意願分數，自己決定 1～3 拍，每拍選 `short`、`mid` 或 `long`；`line.adopt` 在 `line.SLOTS` 的範圍內抽秒數，算成到期時刻。對方很忙（`busy`）時不排。被新訊息中斷的方向放在 `Line.dropped`，只給下一次編排看一次。對方剛要求別再問某件事時，不採用這次編排的情境與方向，只說她手上的活動。取消時會中止該背景工作持有的 vLLM 直連 socket；聊天與背景工作各留一條連線，下一則回覆不必重新建連，同時仍只送一個請求。DNS 查詢、建連中或走代理時可能仍需等執行緒結束，遲到的結果不採用。生命事件只取用六欄消退後的表達，不寫入六欄。

`data/life_state.json`、`data/tracks.json` 與 `data/line.json` 同為本機明文，後者存情境線與承諾，重啟後承諾仍會到期。追問日期由程式提供對照，早於發言時間的不採用；只補充細節、時間沒變時保留第一次的原話。追蹤最多 100 筆，`forget` 只刪除事項，原始聊天仍按 20 輪保留。日誌 `logs/runtime/life.log` 記錄主動決策原因。

## O. Discord 私訊

階段為 Gateway 事件迴圈、模型執行緒和 PostgreSQL 寫入執行緒。先連資料庫、取得單一寫入者鎖並核對結構版本，再登入。登入和 DM 核對完成後才開始收件，重連沿用同一個 Session。

```mermaid
flowchart TD
    Gateway[["Discord Gateway"]] --> Accept{"本人、核對過的 DM、有效文字且 ID 未重複"}
    Accept -- "否" --> Ignore["⏭️ 忽略"]
    Accept -- "是" --> Space{"佇列有空位"}
    Space -- "否" --> Busy["⚠️ 合併忙碌提示"]
    Space -- "是" --> Queue[("Loop 佇列，上限 32")]
    Queue --> Command{"驚嘆號開頭"}
    Command -- "是" --> Control["執行並提交指令"]
    Command -- "否" --> Receive["提交收件，同時取消還沒說的拍與長聯絡"] --> Graph["估算與生成"]
    Actions[("actions<br/>還沒說的安排")] --> Timer["預備與到期確認"]
    Timer -. "主動，先標成送出中" .-> Save["送前提交"]
    Graph --> Save --> Valid{"連線及工作仍有效"}
    Valid -- "是" --> Send[["Create Message"]]
    Valid -- "否" --> Fail["⚠️ 放棄未送部分"]
    Send --> Check{"回執有效"}
    Check -- "是" --> Receipt["逐段確認，只採平台原文"]
    Check -- "否" --> Fail
    Fail --> Commit[("結算與狀態提交")]
    Receipt --> Commit
    Commit -- "每筆安排的結局與新安排" --> Actions
```

指令只有 `!status` 與 `!reset`，沒有授權開關，連上線就會主動開口。指令、忙碌提示也走共用送件器，無角色回寫。限流喚醒後重查單調時鐘截止時間與工作有效性，僅明確 429 允許重試一次。送達不明不重送。停機後不掃描 Discord 歷史。

編排完成後若生成被新文字取消，下一次交易會先清除舊批次的待整理標記，再登記新回覆。重啟只載入仍待整理的原話。拍、承諾與長聯絡每筆一列存在 `actions`，每次提交後重新讀回，以最早到期的一列觸發；其餘情境隨快照保存。狀態依序是 `pending`、`sending`、`sent` 或 `dropped`，沒說的都有原因。送出途中中止的，重啟後記為「結果不明」，不重說；確定沒送出的回到 `pending`，照原時間再等。斷線只暫停，安排保留。送達不明或被拒絕時也暫停，對方下次傳訊息就恢復。
