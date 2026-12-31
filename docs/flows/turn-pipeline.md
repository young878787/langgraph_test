# 單輪管線（graph.invoke）

類別：流程檔。入口是 `graph.build_graph` 編出的 LangGraph，箭頭＝執行順序。
一輪＝一次 `graph.invoke(state)`；`state` 是 `state.AgentState`（TypedDict、`total=False`），節點只回傳要更新的欄位，由 LangGraph 合併。
呼叫端見 [cli-entrypoints.md](cli-entrypoints.md)（`main.py`）與 [replay-pipeline.md](replay-pipeline.md)。模組依賴見 [module-structure.md](module-structure.md)。

B～E（judge、emotion、stance、tone）已於 2026-12-27 隨舊情緒系統移除，字母不重用。

## A. 管線總覽

階段：LangGraph 同步執行，共 3 個節點；一輪只有 `respond` 會呼叫外部 LLM，正常時 1 次。
契約 C1：她只有一份情緒狀態 `state["affect"]`，念頭、temperature、Live2D、TTS 都由它算出。決策見 [0008](../decisions/0008-chat-voice-and-emotion-recovery.md)。

```mermaid
flowchart TD
    Input["呼叫端寫入 state[user_input]"] --> Appraise["nodes.appraise.appraise<br/>節點 appraise，見 N"]
    Appraise --> Respond["response.generate_response<br/>節點 respond，見 F；文字產生時呼叫 build_graph 的 emit"]
    Respond -- "非同步平台" --> Delivery["delivery 核對平台回執，只留已確認前綴"] --> Writeback
    Respond -- "CLI" --> Writeback["writeback.writeback<br/>節點 writeback，見 G"]
    Writeback --> Done["✅ 回傳完整 state"]
```

各節點寫入的 state 欄位：

| 圖節點 | 寫入欄位 |
|---|---|
| appraise | affect、affect_levels、affect_deltas、expression、appraisal_error、appraisal_ms |
| respond | response、response_outcome、response_error、raw_llm_response、thought、llm_backend、llm_model、llm_attempts、temperature、streamed、provider_history_count |
| writeback | performance_output；有送出文字時另寫 affect（說出口後的緩和）、conversation_history |

- `graph.build_graph` 可傳入 `appraiser` 與 `clock`（測試與重播用）；預設是 `rushia_appraisal.shared_appraiser` 與 `time.time`。`clock` 要能跨重啟比較，所以不用 monotonic。
- `ttfb_ms`、`total_ms` 不由節點寫入，由 `main.py` 從使用者送出起算（見 cli-entrypoints I）。

## N. appraise：一句話如何改變她

階段：本機 CPU 推論（專用執行緒，最多等 `rushia_appraisal.TIMEOUT_SECONDS`，0.3 秒），其餘是純計算；不呼叫 LLM（契約 C18）。

```mermaid
flowchart TD
    Start["nodes.appraise.appraise"] --> Clock["狀態時間晚於現在時改用現在<br/>系統時鐘被調回也照常消退"]
    Clock --> Infer["Appraiser.appraise(user_input)"]
    Infer --> Got{"時限內有結果"}
    Got -- "是" --> Deltas["六個變化量"]
    Got -- "否：缺檔、例外、逾時、仍在忙" --> Empty["⚠️ 變化為空<br/>原因寫 appraisal_error"]
    Deltas --> Merge["engine.merge_deltas<br/>加上久別回來的 engine.return_deltas<br/>與本段聊了幾輪的 engine.talk_deltas"]
    Empty --> Merge
    Merge --> Stim["engine.stimulate<br/>先補算經過時間的消退，再套用變化"]
    Stim --> Express["expression.express<br/>情緒卡、嘴硬、意願、temperature、句數"]
    Express --> Out["✅ affect、affect_levels、expression"]
```

- `affect_levels` 是上一輪各欄的級別，讓詞卡在門檻附近不會來回跳。
- 公式與門檻見[六欄計畫 §1.2～§1.3](../plans/completed/2026-12-24-rushia-six-field-emotion.md)；數值不進提示詞。

## F. respond：產生回覆

階段：外部 LLM 串流呼叫。`emit` 是呼叫端顯示文字的函式。

```mermaid
flowchart TD
    Start["response.generate_response"] --> Build["cards.build_messages<br/>system 固定、最近 20 輪原文、本句＋念頭＋硬規則"]
    Build --> Call[["provider.stream"]]
    Call --> Chunk["output_parser.streamable_text<br/>去掉思考區塊、扣住結尾空白"]
    Chunk --> Wrapped{"尚未送出且 may_be_wrapped"}
    Wrapped -- "是" --> Hold["先扣住，結束時用 clean_response 整理"]
    Wrapped -- "否" --> Emit["收完一個子句（到標點）就<br/>output_parser.to_taiwan 後 emit"]
    Hold --> End{"怎麼結束"}
    Emit --> End
    End -- "正常結束、有文字" --> Ok["✅ outcome=ok"]
    End -- "已送出後中斷" --> Partial["⚠️ outcome=partial<br/>保留已送出的部分，沒收完的子句不送，不重試"]
    End -- "沒有文字" --> Again{"第 1 次、可重試、仍在首字時限內"}
    Again -- "是" --> Call
    Again -- "否" --> Failed["❌ outcome=failed、response 為空字串<br/>原因只寫 response_error"]
```

- **歷史等於實送文字**（契約 C10）：`emit` 收到的文字串起來就是 `response`；送出後不截斷、不修正、不換台詞。
- **一律轉成臺灣繁體**：每個子句送出前都用 OpenCC `s2tw` 轉換，顯示、歷史與存檔是同一份轉換後的文字；`raw_llm_response` 保留模型原文。`s2tw` 把輸入當成簡體，本來就正確的「不准」也會變成「不準」。
- **失敗不說話**（契約 C15）：沒有罐頭台詞；空內容、逾時、斷線、HTTP 錯誤都是 `providers.ProviderError`。
- 可重試：空內容、連線錯誤、沒有正常結尾、HTTP 429／500／502／503／504。最多 `response.MAX_ATTEMPTS`（2）次，不等待，共用同一時限。逾時與其他 HTTP 錯誤不重試。
- 時限：整輪 `AgentConfig.turn_timeout_seconds`（30 秒）；第一段模型文字 `AgentConfig.first_text_timeout_seconds`（15 秒，含排隊、連線與重試），只用於 `limits_first_text` 為 True 的 vLLM。Google 只受整輪時限。回放的首字 P95 驗收門檻仍是 3 秒。
- vLLM 用 SSE：每次讀取前把連線的讀取逾時改成剩餘時間；收到 `[DONE]` 才算正常結束，keep-alive 不算文字。同一程序內的聊天、主動發話、背景整理共用一個名額，逐次執行到串流關閉。直連時只重用同來源且已讀完 HTTP 回應的連線；中斷、逾時或伺服器要求關閉就捨棄。背景整理仍限 10 秒、不重試。
- `streamed` 只在文字真的分段送出時為 True。`AgentConfig.max_output_tokens`（200）只防模型停不下來；長度由念頭後的句數規則決定。

## G. writeback：狀態回寫

階段：同步純函式；不呼叫 LLM、不碰檔案。存檔由 `main.py` 在圖外處理（見 cli-entrypoints I）。

```mermaid
flowchart TD
    Start["writeback.writeback"] --> Perf["performance.performance<br/>由本輪六欄算 live2d、tts（只寫入 state，現無外部輸出）"]
    Perf --> Any{"response 非空"}
    Any -- "否" --> Skip["⏭️ 不記歷史、不緩和<br/>聽到這句話的感受照樣留著"]
    Any -- "是" --> Vent["engine.vent<br/>依說出口的比例緩和"]
    Vent --> Memory{"memory_enabled"}
    Memory -- "是" --> Add["✅ 追加兩則原文，只留最後<br/>AgentConfig.max_history_turns 輪（20 次使用者發言）"]
    Memory -- "否" --> Out["✅ 只更新 affect"]
```

- 說出口的比例：完整送出是 1；中斷時＝已講完的句數 ÷ 本輪最少句數，最多 1（初值，見六欄計畫 §5）。
- `conversation_history` 保留原文，不做摘要。v2 可讀 v1，待整理的原話附 pending_at，主動台詞附 event、at，組請求時只留最近 6 則主動台詞，再合併相鄰 assistant。旁白不寫入。另在本句附上最多 3 筆已核對原話的 `<memory>`，不含已結案、封鎖或問過的事項。
- 相隔至少 3 小時再碰面，到期事項優先。沒有到期事項時，只在請求內標出新對話起點，單純問候只接她自己的近況。使用者主動重提仍可查閱原文。沉默後的主動發話只使用本段對話，遇到長間隔、結案或封鎖就重新起算；結案或封鎖後只帶她自己之後說的主動台詞。
