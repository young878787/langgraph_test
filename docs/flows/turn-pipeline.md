# 單輪管線（graph.invoke）

類別：流程檔。入口是 `graph.build_graph` 編出的 LangGraph，箭頭＝執行順序。
一輪＝一次 `graph.invoke(state)`；`state` 是 `state.AgentState`（TypedDict、`total=False`），節點只回傳要更新的欄位，由 LangGraph 合併。
呼叫端見 [cli-entrypoints.md](cli-entrypoints.md)（`main.py`）與 [replay-pipeline.md](replay-pipeline.md)（不經 LangGraph 的重播）。模組依賴見 [module-structure.md](module-structure.md)。

## A. 管線總覽

階段：LangGraph 同步執行，單執行緒（唯一例外：`judge` 把 VA 打分數丟到背景執行緒並行，judge 結束時已算完才收，見 B）；`judge`、`respond` 會呼叫外部 LLM，其餘節點是純函式。
圖共 7 個節點；`classifier.classify_input` 不是圖節點，由 `judge.judge_input` 內部呼叫。

```mermaid
flowchart TD
    Input["呼叫端寫入 state[user_input]"] --> Judge["judge.judge_input<br/>節點 judge"]
    Judge --> EmotionGate{"graph._should_skip_emotion<br/>emotion.should_apply_emotion_event"}
    EmotionGate -- "True：LLM 判斷成功<br/>且非「normal 且少於 5 字」" --> Emotion["emotion.update_emotion<br/>節點 emotion"]
    EmotionGate -- "False：rule fallback、低信心<br/>或「normal 且少於 5 字」" --> Tick["emotion.tick_emotion<br/>節點 emotion_tick"]
    Emotion --> Stance["defect.decide_defect_strategy<br/>節點 stance"]
    Tick --> Stance
    Stance --> Tone["tone.build_tone_strategy<br/>節點 tone"]
    Tone --> Respond["response.generate_response<br/>節點 respond；文字產生時呼叫 build_graph 的 emit"]
    Respond --> Writeback["writeback.writeback<br/>節點 writeback"]
    Writeback --> Done["✅ 回傳完整 state"]
```

各節點寫入的 state 欄位：

| 圖節點 | 函式 | 寫入欄位 |
|---|---|---|
| judge | `judge.judge_input` | category、classifier_category、trigger、keyword_signals、keyword_confidence、uncertain_flag、judge_source、judge_raw_response、judge_error、fake_praise、ambiguous_flag、sarcasm_possible、requires_action、intent_target、event_analysis、va_valence、va_arousal、va_model_sha、va_error、turn_deadline、llm_calls |
| emotion／emotion_tick | `emotion.update_emotion`／`emotion.tick_emotion` | emotion、last_category、consecutive_same_category、character_state、character_state_diff、state_transition_reason |
| stance | `defect.decide_defect_strategy` | action_stance、consecutive_same_stance |
| tone | `tone.build_tone_strategy` | tone_hints、response_length、response_goal、response_flow、flow_reason、resolved_emotion、acting_brief、expression_projection |
| respond | `response.generate_response` | response、response_outcome、response_error、llm_calls、llm_backend、llm_model、temperature、streamed、system_prompt、fallback_used、response_validation、max_tokens、provider_history_count、provider_history_preview、raw_llm_response |
| writeback | `writeback.writeback` | stance_history、response_flow_history、trigger_counters、history_summary、burst_pending、conversation_history、turn_count、last_task_status、performance_output（並透傳 system_prompt、provider_history_*） |

備註：

- `defect` 與 `tone_flow` 用 `random` 抽樣；`main.py`、`scenario_runner` 依環境變數 `RANDOM_SEED` 設種子，圖本身不設。
- `graph.new_state` 呼叫 `state.initial_state`，初始值來自 `config.AgentConfig`。

## B. judge：事件分析與 rule fallback

階段：先跑純函式關鍵字分類，再最多 2 次外部 LLM 呼叫；失敗時退回純函式規則。每輪在此寫入 `turn_deadline`（`AgentConfig.turn_timeout_seconds`，30 秒），judge 最多用掉 `judge_timeout_seconds`（10 秒）。VA 打分數在 `judge-va` 背景執行緒（本機 ONNX，CPU）與上述步驟並行。
決策見 [0002](../decisions/0002-voice-perception-and-va.md)。
`judge._safe_llm_call` 吞掉 provider 例外並回傳 None，整個行程只在第一次失敗時 `logger.log_error`（全域旗標 `judge._LLM_JUDGE_FAILURE_REPORTED`）。

```mermaid
flowchart TD
    Start["judge.judge_input"] --> VaStart["judge._start_va<br/>送出 judge._score_va(user_input)"]
    VaStart -. "judge-va 執行緒" .-> VaScore["perception.va_emotion.score_text<br/>首次呼叫才載入模型"]
    VaScore -. "Future" .-> VaJoin["judge._collect_va<br/>LlmOk／RuleOut／FakeOut 回傳前收；沒算完就略過，不等"]
    Start --> Classify["classifier.classify_input<br/>關鍵字訊號 → 規則分類與 keyword_confidence"]
    Classify --> Prompt["judging.build_judge_prompts<br/>近 4 則歷史、情緒值、traits、上一個任務狀態"]
    Prompt --> Call1[["provider.generate_json 第 1 次<br/>AgentConfig.judge_temperature、judge_max_output_tokens"]]
    Call1 --> Parse1{"judge_validators.parse_judge_output_v2<br/>回傳 dict？"}
    Parse1 -- "有效" --> LlmOk
    Parse1 -- "None，且沒有取得回應<br/>provider 內部已重試過" --> Fallback
    Parse1 -- "None：非 JSON、category 無效" --> Call2[["provider.generate_json 第 2 次"]]
    Call2 --> Parse2{"parse_judge_output_v2<br/>回傳 dict？"}
    Parse2 -- "有效" --> LlmOk["✅ judge_source=llm、appraisal_confidence=high<br/>event_analysis＝完整 JSON；fake_praise 另行計算"]
    Parse2 -- "None" --> Fallback["judge._run_smart_fallback<br/>採 classifier 結果 + judge_validators 的 rule 版 event_analysis"]
    Fallback --> FakeGate{"task_status.is_fake_praise_for_unproduced_task"}
    FakeGate -- "True" --> FakeOut["⚠️ category 強制改 questioning<br/>ambiguous_flag=True、fake_praise=True"]
    FakeGate -- "False" --> RuleOut["⚠️ judge_source=rule、appraisal_confidence=low<br/>intensity=0.1、state_delta_suggestion 為空"]
```

- `judge_validators.parse_judge_output_v2` 會把 `intensity`／`risk` clamp 到 0～1、`state_delta_suggestion` 每個 key clamp 到 ±0.2、未知 event_type 退回 category，並把調整記進 `validation_warnings`。
- LLM 成功路徑不會因 fake_praise 改 category，只設 `fake_praise` 旗標與 `ambiguous_flag`；後續 `defect`、`tone_goal`、`tone_flow`、`validators` 各自讀這個旗標。
- fallback 路徑的 `event_analysis` 由 `judge_validators.build_rule_event_analysis` 起頭，再覆寫 intensity、relationship_signal 等。
- 兩條路徑都不改 `state["emotion"]`；情緒是否吃事件由 A 的 `EmotionGate` 決定（rule／低信心一律只衰減）。
- `MockProvider` 對 judge 回的是一般台詞字串（非 JSON），所以 `LLM_BACKEND=mock` 時 judge 恆走 fallback 路徑、情緒恆為 tick。
- VA 欄位只記錄：沒有任何節點、prompt、validator 讀 `va_*`；`logger.log_prompt` 把 V／A 寫進 `logs/prompts.md`。同時最多一筆在算，judge 結束時沒算完、或前一輪還沒算完，本輪就略過，不排隊也不等待（第一輪載入模型時通常會略過）。模型缺檔、缺依賴、推論失敗或略過時 V／A 為 None、`va_error` 記原因，這一輪照常進行。
- `judge._score_va` 在函式內延遲 import `agent.perception.va_emotion`，模組載入時不需要 numpy／onnxruntime。

## C. emotion：character_state 更新

階段：純函式、無 IO。`emotion.tick_emotion` 就是 `apply_event=False` 的 `emotion.update_emotion`。
13 維 `character_state` 以 `emotion.BASELINE_STATE` 為基準；`state["emotion"]`（−1～1）是從 character_state 投影出來的單一數值。

```mermaid
flowchart TD
    Start["emotion.update_emotion"] --> Repeat["連續同 category 計數<br/>emotion._repetition_factor：1→1.0、2→0.75、3→0.50、≥4→0.35"]
    Repeat --> Apply{"apply_event"}
    Apply -- "True（emotion 節點）" --> Base["emotion.BASE_DELTAS[event_type 或 category]<br/>× intensity × repetition_factor"]
    Apply -- "False（emotion_tick 節點）" --> Decay
    Base --> Llm["event_analysis[state_delta_suggestion]<br/>× emotion.LLM_DELTA_BLEND（0.20）× intensity<br/>只收 BASELINE_STATE 內的 key 與非 bool 數值"]
    Llm --> Decay["emotion.DECAY_RATES 逐維相乘<br/>embarrassment、tension、annoyance、hostility、boundary_pressure、playfulness"]
    Decay --> Pull["13 維各向 BASELINE_STATE 回拉 5%（內嵌常數）<br/>clamp 到 0.0～1.0"]
    Pull --> Project["emotion.project_activation<br/>ACTIVATION_WEIGHTS 加權差 × emotion.PROJECTION_SCALE（2.5）<br/>clamp 到 AgentConfig.emotion_bounds"]
    Project --> Out["✅ emotion、character_state、character_state_diff、state_transition_reason、last_category、consecutive_same_category"]
```

- tick 路徑仍會更新 `last_category`、`consecutive_same_category`（用 judge 設的 category）。
- `emotion.ACTIVATION_WEIGHTS` 只含 energy、tension、embarrassment、annoyance、hostility 五維；mood、intimacy 等不影響投影出的 `emotion`，只影響 tone 的 resolved_emotion。
- `event_analysis["intensity"]` 缺值時用 0.5；rule fallback 設 0.1，但 fallback 一律走 tick，用不到。
- `state_transition_reason["kind"]` 為 `event+decay` 或 `decay_only`，`scripts/replay_pipeline.py` 用它顯示情緒政策。

## D. stance：action_stance 抽樣

階段：純函式、帶隨機（`defect._weighted_pick`）。只決定「人格姿態」，不決定回覆目的與節奏（那是 E）。

```mermaid
flowchart TD
    Start["defect.decide_defect_strategy"] --> Base["defect._base_options<br/>依 category 給（姿態, 權重）清單<br/>emotion < -0.3 為 low、≥ 0.3 為 high"]
    Base --> Adjust["defect._apply_judge_adjustments<br/>依 event_type、tone、relationship_signal、risk 乘係數"]
    Adjust --> Fake{"state[fake_praise]"}
    Fake -- "True" --> Override["清單整個換成<br/>deadpan 0.55、defensive_counter 0.35、authoritative_bluffing 0.10"]
    Fake -- "False" --> Avoid
    Override --> Avoid{"defect._avoid_repeated_stance<br/>stance_history 尾端連續重複次數"}
    Avoid -- "歷史為空" --> Pick
    Avoid -- "重複 ≥ 2 且還有其他姿態" --> Drop["剔除上一個姿態"]
    Avoid -- "其餘：重複 1 次權重 ×0.45，否則 ×0.15" --> Penalty["降權上一個姿態"]
    Drop --> Pick["defect._weighted_pick"]
    Penalty --> Pick
    Pick --> Out["✅ action_stance、consecutive_same_stance"]
```

`defect._base_options` 的候選姿態（權重細節以程式為準）：

| category | 候選 action_stance |
|---|---|
| creative_task | dismissive、deadpan、tsundere_service |
| sensitive_topic | dismissive、deadpan、defensive_counter |
| negative_feedback | defensive_counter、authoritative_bluffing、tsundere_service、deadpan、dismissive |
| farewell | tsundere_service、vulnerable_leak、dismissive、deadpan |
| praise、flirt | vulnerable_leak、tsundere_service、deadpan、dismissive |
| task_request | tsundere_service、sudden_competence、authoritative_bluffing、deadpan、dismissive；emotion ≥ 0.3 時加 emotion_burst |
| questioning | authoritative_bluffing、defensive_counter、deadpan、tsundere_service、dismissive |
| normal 與其餘 | tsundere_service、chaotic_rant、authoritative_bluffing、dismissive、deadpan、vulnerable_leak |

- `emotion_burst` 只有 task_request 且情緒偏高才會出現；`chaotic_rant` 只出現在 normal 類。
- `state.ActionStance` 有 9 種姿態；`STANCE_LABELS`、`STANCE_DESCRIPTIONS`、`STANCE_EMOJI` 另含 `error`（供 log／顯示用，不會被抽中）。

## E. tone：回覆目的、節奏、長度與語氣

階段：純函式（`tone_flow` 帶隨機）、無 IO。`tone.build_tone_strategy` 依序呼叫 E.1～E.4，最後組出給 prompt 用的欄位。
優先序是設計重點：Response Goal（做什麼）＞ Response Flow（句子節奏）＞ Action Stance（語氣包裝），見 `prompting` 的提示文字。

### E.1 response_goal

```mermaid
flowchart TD
    Start["tone_goal.decide_response_goal"] --> Fake{"state[fake_praise]"}
    Fake -- "True" --> Repair["✅ repair_misunderstanding"]
    Fake -- "False" --> Farewell{"category == farewell"}
    Farewell -- "是" --> Close["✅ close_conversation"]
    Farewell -- "否" --> Bound{"category 為 creative_task 或 sensitive_topic"}
    Bound -- "是" --> Boundary["✅ maintain_boundary"]
    Bound -- "否" --> Neg{"category == negative_feedback"}
    Neg -- "是" --> Risk{"event_analysis[risk] ≥ 0.45（內嵌常數）"}
    Risk -- "是" --> Boundary
    Risk -- "否" --> Ack["✅ acknowledge_emotion"]
    Neg -- "否" --> Sarc{"state[sarcasm_possible]"}
    Sarc -- "True" --> Repair
    Sarc -- "False" --> Ans{"category 為 task_request 或 questioning"}
    Ans -- "是" --> Answer["✅ answer_user"]
    Ans -- "否" --> Praise{"category 為 praise 或 flirt"}
    Praise -- "是" --> Ack
    Praise -- "否" --> Banter["✅ continue_banter"]
```

### E.2 response_flow

```mermaid
flowchart TD
    Start["tone_flow.decide_response_flow"] --> Zone["vocab.get_emotion_zone(emotion)<br/>< -0.3 cold、< 0.3 normal、< 0.7 warm、其餘 hot"]
    Zone --> Matrix["tone_flow.FLOW_MATRIX[action_stance][zone]<br/>stance 查不到用 tsundere_service、zone 查不到用 normal"]
    Matrix --> Fake{"state[fake_praise]"}
    Fake -- "True" --> Override["清單換成 deadpan_deny 0.55、counter_accuse 0.35、deny_then_soften 0.10<br/>略過 category 與 goal 調整"]
    Fake -- "False" --> Cat["tone_flow._apply_category_flow_adjustments"]
    Cat --> Goal["tone_flow._apply_goal_flow_adjustments"]
    Override --> Avoid
    Goal --> Avoid["tone_flow._avoid_repeated_flow<br/>規則同 D 的 defect._avoid_repeated_stance"]
    Avoid --> Pick["tone_flow._weighted_pick"]
    Pick --> Out["✅ response_flow、flow_reason"]
```

### E.3 resolved_emotion 優先序

`tone_performance.resolve_vtuber_emotion` 把 `character_state` 算成 4 組分數，依序判斷、先中先贏：

```mermaid
flowchart TD
    Start["tone_performance.resolve_vtuber_emotion"] --> Firm{"score_firm_boundary > 0.40"}
    Firm -- "是" --> Boundary["✅ style=boundary（serious／firm）"]
    Firm -- "否" --> Sad{"score_soft_sad > 0.40"}
    Sad -- "是" --> Honest["✅ style=honest（sad／soft）"]
    Sad -- "否" --> Mock{"score_mock_angry > 0.35"}
    Mock -- "是" --> Teasing["✅ style=teasing（angry／mock）"]
    Mock -- "否" --> Tsun{"score_tsundere > 0.45"}
    Tsun -- "是" --> Tsundere["✅ style=tsundere（shy／happy）"]
    Tsun -- "否" --> Happy{"mood > 0.65 且 playfulness > 0.5"}
    Happy -- "是" --> Playful["✅ style=teasing（happy／playful）"]
    Happy -- "否" --> Normal["✅ style=normal（neutral／calm）"]
```

### E.4 長度、tone_hints 與外顯方式

```mermaid
flowchart TD
    Start["tone.build_tone_strategy"] --> Goal["E.1 tone_goal.decide_response_goal"]
    Goal --> Flow["E.2 tone_flow.decide_response_flow"]
    Flow --> Resolve["E.3 tone_performance.resolve_vtuber_emotion"]
    Resolve --> Brief["tone_performance.build_acting_brief"]
    Brief --> Proj["tone_performance.build_expression_projection<br/>只留 style、display、tone、intensity、avoid 前 2 項"]
    Proj --> Len["tone._decide_response_length"]
    Len --> Hints["tone._build_tone_hints"]
    Hints --> Merge["tone._merge_expression_projection"]
    Merge --> Out["✅ tone_hints、response_length、response_goal、response_flow、flow_reason、resolved_emotion、acting_brief、expression_projection"]
```

- `tone._decide_response_length`：先看 stance／category——dismissive、deadpan、style=boundary、sensitive_topic → short；chaotic_rant、authoritative_bluffing、emotion_burst → long；其餘 medium。再由 flow 覆寫——dry_answer、deadpan_deny、hard_deflect → short；spiral_rant、burst_then_comply、overhelp_then_deny → long。`long_long` 型別上存在但 tone 不會產出。
- `tone._build_tone_hints` 優先序：fake_praise → sarcasm_possible → goal=maintain_boundary → goal=close_conversation → ambiguous_flag → tsundere_service 依情緒微調 → 預設「保持自然的實況主語氣。」。
- `tone._merge_expression_projection` 在 style=normal、fake_praise、sarcasm_possible、goal=close_conversation、「goal=maintain_boundary 且 style≠boundary」、或 display 為空時，直接回傳原 hints，不附外顯方式。
- `acting_brief` 完整存入 state，但語言端（prompt）只吃 projection，避免它變成第二個 router（見 `tone_performance.build_expression_projection` 的 docstring）。

## F. respond：產生回覆與守門

階段：外部 LLM 呼叫（最多 1 次正常 + 1 次修正重試），全部計入 `turn_deadline`。串流與非串流走同一個函式；呼叫端用 `graph.build_graph(config, emit)` 的 `emit` 接收要顯示的文字。

### F.1 主流程

```mermaid
flowchart TD
    Start["response.generate_response"] --> Build["prompting.build_prompts<br/>system prompt 依序：Base Persona、Live Context、Goal、Stance、Flow、字數上限、最近台詞、狀態摘要、輸出要求"]
    Build --> Can{"有 emit、streaming_enabled、provider.supports_streaming<br/>且不是 fake_praise"}
    Can -- "是" --> Stream["⏭️ F.2 串流"]
    Can -- "否" --> Hist{"state[memory_enabled] 且 conversation_history 非空"}
    Hist -- "是" --> CallH[["provider.generate_with_history"]]
    Hist -- "否" --> CallP[["provider.generate"]]
    CallH --> Got{"取得內容<br/>（providers.ProviderError＝沒有）"}
    CallP --> Got
    Got -- "否" --> Failed["❌ response 為空字串、response_outcome=failed<br/>原因只寫 response_error"]
    Got -- "是" --> Coerce["response.coerce_plain_response<br/>output_parser.smart_truncate 到 max_output_tokens"]
    Coerce --> Valid1{"validators.validate_response_invariants<br/>空字串、短於最短可讀長度、承認未產出的成果"}
    Valid1 -- "valid" --> Ok["✅ response＝LLM 輸出<br/>response_validation 記 style_score 與 style_signals"]
    Valid1 -- "invalid（有 retry）" --> Retry[["provider 重試 1 次<br/>附 validators.corrective_instruction"]]
    Retry --> Valid2{"validate_response_invariants"}
    Valid2 -- "valid" --> Ok
    Valid2 -- "空字串" --> Failed
    Valid2 -- "有內容但 invalid" --> Fallback["validators.fallback_response_with_metadata<br/>依 category／stance 的固定台詞"]
    Fallback --> Valid3{"validate_response_invariants"}
    Valid3 -- "valid" --> FbOut["⚠️ fallback_used=True<br/>fallback_reason、fallback_template_id"]
    Valid3 -- "invalid" --> Safety["⚠️ safety.unproduced_artifact.1 或 safety.readable.1<br/>固定安全句"]
```

### F.2 串流

```mermaid
flowchart TD
    Start[["provider.generate_stream"]] --> Chunk["output_parser.streamable_text<br/>去掉思考區塊、扣住結尾空白"]
    Chunk --> Gate{"已開始送出，或同時符合：<br/>validate_response_invariants 有效、may_be_wrapped 為否"}
    Gate -- "否" --> Hold["先扣住，繼續收"]
    Gate -- "是" --> Emit["emit 新增的文字"]
    Hold --> End{"收完或 ProviderError"}
    Emit --> End
    End -- "已送出、正常收完" --> Ok["✅ outcome=ok<br/>response＝實際送出的文字"]
    End -- "已送出、中途失敗" --> Partial["⚠️ outcome=partial<br/>保留已送出的部分，不重試"]
    End -- "未送出、正常收完" --> Clean["⏭️ 整段清理後回 F.1 守門"]
    End -- "未送出、失敗" --> Again["⏭️ 回 F.1 非串流呼叫<br/>仍受 turn_deadline 限制"]
```

- **歷史等於實送文字**（契約 C10）：`emit` 收到的文字串起來就是 `response`。非串流在守門後、`writeback` 前一次送出整段；串流送出後不截斷、不修正、不換台詞。
- `streamed` 只在文字真的分段送出時為 True；扣到最後才整段送出的不算。
- 目前只有 `providers.GoogleAIStudioProvider` 的 `supports_streaming` 為 True；mock、vLLM 走 F.1。

### F.3 參數與守門

依 `state["response_length"]` 決定生成參數（`response.generation_params`，串流與非串流相同，實際值寫入 state 的 `temperature`、`max_tokens`）：

| response_length | temperature | max_output_tokens | 最短可讀長度 |
|---|---|---|---|
| short | 0.75（內嵌） | `AgentConfig.short_max_tokens`（50） | 2 |
| medium（含未知值） | `AgentConfig.temperature`（0.85） | `AgentConfig.medium_max_tokens`（90） | 5 |
| long | `AgentConfig.verbose_temperature`（0.92） | `AgentConfig.long_max_tokens`（150） | 15 |
| long_long | `AgentConfig.verbose_temperature`（0.92） | `AgentConfig.long_long_max_tokens`（250） | 20 |

- `validators.validate_response_invariants` 只擋正確性（空、過短、fake_praise 時說出「我寫的」類字樣）；人格風格由 `validators.score_style_alignment` 只記錄訊號、不擋。
- **失敗不說話**（契約 C15）：空內容、逾時、斷線、HTTP 錯誤一律由 provider 拋 `providers.ProviderError`，不回傳錯誤字串。`response` 為空字串，`fallback_used` 為 False，`writeback` 不寫歷史、姿態、任務結果，也不清 `trigger_counters`（沒有送出就不算宣洩）。
- 固定台詞只用在「有內容、但連續兩次未通過檢查」，不用來遮蓋呼叫失敗。
- 重試只有一層：每次 provider 呼叫最多 `providers.MAX_ATTEMPTS`（3）次嘗試，等待與重試都不得超過 `turn_deadline`。`llm_calls` 依用途分開記邏輯呼叫數 `calls` 與實際請求數 `attempts`。
- `ttfb_ms`、`total_ms` 不由節點寫入，由 `main.py` 從使用者送出起算（見 cli-entrypoints I）。

## G. writeback：狀態回寫

階段：同步純函式；不呼叫 LLM、不碰檔案。對話原文的存檔由 `main.py` 在圖外處理（見 cli-entrypoints I）。

```mermaid
flowchart TD
    Start["writeback.writeback"] --> Any{"response 非空"}
    Any -- "否" --> Skip["⏭️ 只更新 turn_count、burst_pending<br/>歷史、姿態、任務狀態、trigger_counters 不變"]
    Any -- "是" --> Hist["追加 stance_history、response_flow_history、trigger_counters<br/>stance 為 emotion_burst 時清空 trigger_counters"]
    Hist --> Append{"memory_enabled"}
    Append -- "是" --> Add["conversation_history 追加 user／assistant 兩則原文"]
    Append -- "否" --> Trim
    Add --> Trim["只留最後 AgentConfig.max_history_turns × 2 則<br/>（10 輪＝20 則），更舊的丟掉"]
    Trim --> Status["task_status.build_task_status<br/>組 last_task_status 與 history_summary 字串"]
    Status --> Perf["組 performance_output：live2d、tts<br/>（只寫入 state，現無外部輸出）"]
    Perf --> Out["✅ 回傳更新欄位；turn_count 加 1"]
```

- `conversation_history` 是唯一的對話記憶（契約 C17）：只有原文，不做摘要，沒有長期記憶。
- `history_summary` 是純狀態字串（turn、stance、flow、emotion、trigger、task、最近話題），由程式組成，不是 LLM 摘要。
- `task_status.build_task_status` 只在 category 為 creative_task／task_request 時重算，否則沿用上一輪的 `last_task_status`；下一輪 judge 用它判斷 fake_praise（見 B）。它含上一句請求的原文，所以 `memory_enabled` 為 False 時固定為空。
