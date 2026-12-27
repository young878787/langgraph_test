# 模組結構與依賴

類別：結構檔。箭頭 `A --> B` 的意思是「A 在程式碼裡 `import` B（A 依賴 B）」，不是執行順序；執行順序見 [turn-pipeline.md](turn-pipeline.md)。
依賴以 `src/agent/` 下所有 `from agent.… import` 掃描得出，未發現循環 import；套件 `__init__.py` 的 re-export 不畫。

## L. 模組依賴

階段：靜態結構，無執行時序。節點名稱是 `src/agent/` 底下的模組（`nodes.<名稱>` 即 `agent.nodes` 套件下的模組、`llm.<名稱>` 即 `agent.llm` 套件下的模組）。

### L.1 入口與圖層

每個 `nodes.*` 與 `state` 都依賴 `config`、`state`（`emotion` 另依賴 `utils.clamp`），圖中省略這些底層邊。

```mermaid
flowchart TD
    Main["main.py"] --> Graph["graph"]
    Main --> Scenario["scenario_runner"]
    Main --> Response["nodes.response"]
    Main --> HistoryStore["history_store"]
    Main --> Providers["llm.providers"]
    Scenario --> Graph
    Graph --> Judge["nodes.judge"]
    Graph --> Emotion["nodes.emotion"]
    Graph --> Defect["nodes.defect"]
    Graph --> Tone["nodes.tone<br/>含 tone_flow、tone_goal、tone_performance"]
    Graph --> Response
    Graph --> Writeback["nodes.writeback"]
    Judge --> Classifier["nodes.classifier"]
    Graph --> State["state"]
    State --> Config["config"]
```

### L.2 節點與 llm、支援層

```mermaid
flowchart TD
    Judge["nodes.judge"] --> Judging["llm.judging<br/>與 llm.judge_validators"]
    Judge --> Providers["llm.providers"]
    Judge --> TaskStatus["task_status"]
    Judge --> Logger["logger"]
    Judge -. "函式內延遲 import" .-> VaEmotion["perception.va_emotion"]
    Response["nodes.response"] --> Prompting["llm.prompting"]
    Response --> Providers
    Response --> Validators["llm.validators"]
    Response --> OutputParser["llm.output_parser"]
    Response --> Logger
    Writeback["nodes.writeback"] --> OutputParser
    Writeback --> TaskStatus
    Tone["nodes.tone_flow"] --> Vocab["llm.vocab"]
    Prompting --> Vocab
    Prompting --> OutputParser
    Prompting --> TaskStatus
    Providers --> OutputParser
    Providers --> Logger
    Judging --> OutputParser
    Judging --> TaskStatus
    TaskStatus --> OutputParser
```

- 最底層（不依賴 `agent` 內其他模組）：`config`、`utils`、`llm.output_parser`、`llm.vocab`、`history_store`、`nodes.tone_performance`、`affect.params`、`perception.*`（`perception.rushia_appraisal` 除外，它依賴 `affect.params` 的欄位與範圍）。
- `affect` 子套件：`cards` → `expression` → `engine` → `params`，`engine` 另依賴 `utils.clamp`。它與 `perception.rushia_appraisal` 尚未接上對話，只有 `scripts/affect/` 使用（[六欄計畫](../plans/active/2026-12-24-rushia-six-field-emotion.md)第一階段）。
- `perception` 子套件只在內部互相 import（`voice_session` → `asr` → `smart_turn`，`asr` 在函式內延遲 import `smart_turn`，`voice_session` 在函式內延遲 import `speech_emotion`），`__init__.py` 為空、不 re-export；除了 `nodes.judge` 的延遲 import，沒有其他模組 import `perception`。語音模組目前沒有呼叫端（沒有前端、`main.py` 沒有語音模式）。
- `state` 只依賴 `config`；`logger` 只依賴 `state`。
- `llm.providers` 在 import 時就會載入 `google.genai`；只要 import `agent.nodes` 就會載入，與選用哪個 backend 無關。

## M. 模組職責、設定與外部資源

階段：靜態說明。路徑相對於 repo 根目錄。

### M.1 `src/agent/` 模組職責

| 模組 | 職責 | 純函式／IO |
|---|---|---|
| `config` | `AgentConfig` dataclass：關鍵字清單、情緒參數、traits、backend／模型、長度與保留輪數；模組載入時 `load_dotenv()` | 讀環境變數 |
| `state` | `AgentState` TypedDict、各 Literal 型別、`STANCE_LABELS`／`STANCE_DESCRIPTIONS`／`STANCE_EMOJI`、`initial_state` | 純 |
| `graph` | `build_graph`（7 節點的 StateGraph）、`new_state` | 純 |
| `nodes.classifier` | 關鍵字訊號 → 規則分類（`classify_input`） | 純 |
| `nodes.judge` | LLM Judge＋rule fallback（`judge_input`、`_run_smart_fallback`）；並行記錄 VA 分數（`_start_va`、`_score_va`） | 外部 LLM、背景執行緒 |
| `nodes.emotion` | `character_state` 更新與投影成單一 `emotion` | 純 |
| `nodes.defect` | `action_stance` 抽樣 | 純（隨機） |
| `nodes.tone` | 組 goal、flow、length、hints 與外顯方式 | 純 |
| `nodes.tone_goal` | `decide_response_goal` | 純 |
| `nodes.tone_flow` | `FLOW_MATRIX` 與 `decide_response_flow` | 純（隨機） |
| `nodes.tone_performance` | character_state → resolved_emotion → acting_brief → expression_projection | 純 |
| `nodes.response` | 產生回覆（串流與非串流）、守門、重試、fallback | 外部 LLM |
| `nodes.writeback` | 最近 10 輪原文、trigger 計數、task status、Live2D／TTS 對應 | 純 |
| `llm.providers` | `MockProvider`、`VllmProvider`、`GoogleAIStudioProvider`、`get_provider`、`validate_backend`；失敗一律拋 `ProviderError` | 外部服務 |
| `llm.prompting` | 回覆用 system prompt 組裝（6 個區塊＋字數、近期台詞、狀態摘要） | 純（詞彙素材有隨機） |
| `llm.judging` | Judge 的 system／user prompt 與 `VALID_CATEGORIES` | 純 |
| `llm.judge_validators` | Judge JSON 解析與正規化、rule 版 event_analysis | 純 |
| `llm.validators` | 回覆守門 `finalize_response`、風格訊號、fallback 台詞 | 純（fallback 台詞有隨機） |
| `llm.output_parser` | `clean_response`、`smart_truncate`、`streamable_text`、`may_be_wrapped` | 純 |
| `llm.vocab` | 依情緒區間抽詞彙素材（`get_emotion_zone`、`sample_vocab_palette`、`sample_tone_tweak`） | 純（隨機，模組層級去重佇列） |
| `task_status` | 任務成果事實（`last_task_status`）、fake_praise 判斷、prompt／摘要格式化 | 純 |
| `history_store` | 連續對話模式的原文存檔 `load`、`save`、`clear` | 檔案 IO |
| `logger` | 寫 `logs/error.log`、`logs/prompts.md` | 檔案 IO |
| `scenario_runner` | `SCENARIOS`（15 句）、`CONTINUOUS_SCENARIO`（17 句）與獨立場景執行函式 | 讀 `.env`、打 LLM |
| `utils` | `clamp` | 純 |
| `affect.params` | 六欄參數表 `FIELDS`（平常值、半衰期、底色層範圍、承載權重、壓低誰）與引擎常數 | 純 |
| `affect.engine` | 情緒引擎：`advance` 消退、`stimulate` 套用變化、`overflow` 破防、`vent` 說出口後緩和；時間由參數傳入 | 純 |
| `affect.expression` | `express`：由六欄選情緒卡與級別、嘴硬與意願高低、temperature、句數，不含卡片文字 | 純 |
| `perception.asr` | `StreamingSpeech`：Silero VAD 逐窗、sherpa-onnx 串流 ASR、partial／final 事件、Smart Turn＋靜音保底判停、60 s 上限（移植自 cmu_chat `voice.py`，不含標點、echo guard、narrative idle） | 讀 `AI_models/`、CPU 推論 |
| `perception.smart_turn` | numpy 版 Whisper log-mel、Smart Turn v3 ONNX → `END_OF_TURN` 機率（輸出是 logit，自己套 sigmoid） | 讀 `AI_models/`、CPU 推論 |
| `perception.voice_session` | `VoiceSession`：與傳輸層無關的前端接口（`start_capture`／`feed_pcm16`／`poll_events`／`stop_capture`，事件格式沿用 cmu_chat）；每個 final 交給 `speech-emotion` 背景執行緒，結果以之後的 `speech_emotion` 事件送出，上限見 M.6（決策見 [0003](../decisions/0003-speech-emotion.md)） | 同 `asr`、背景執行緒 |
| `perception.speech_emotion` | `OnnxScorer`、`score_audio`：一句的最後 ≤8 s 音訊 → 9 類機率、top、model_sha（emotion2vec_plus_base 自行匯出的 fp32 ONNX） | 讀 `AI_models/`、CPU 推論 |
| `affect.cards` | 角色卡、底線、情緒卡文字；`turn_thought` 組念頭、`build_messages` 組訊息（system 每輪相同） | 純 |
| `perception.rushia_appraisal` | `Appraiser`：單句 → 六個變化量（-2～+3），專用執行緒、`TIMEOUT_SECONDS`（0.1 秒）、同時最多 1 筆；缺檔、不符 manifest、例外、逾時都回空變化，遲到結果丟棄 | 讀 `AI_models/`、CPU 推論、背景執行緒 |
| `perception.va_emotion` | `OnnxScorer`、`score_text`：單句 → (V, A, model_sha)，clip 到 1～9（移植自 cmu_chat `emotion.py` 的 scorer） | 讀 `AI_models/`、CPU 推論 |

### M.2 已無呼叫者或未接線的項目

以下為掃描 `main.py`、`scripts/`、`src/` 的結果（測試腳本引用不算正式呼叫）：

| 項目 | 現況 |
|---|---|
| `memory`（`src/agent/memory.py`） | 檔頭標示 DEPRECATED，沒有任何 import |
| `src/agent/nodes/tone.py備份` | 被 git 追蹤的備份檔，沒有 import；副檔名非 `.py`，lint 與行數檢查不處理 |
| `prompting.build_memory_context`、`prompting.build_contents_for_gemini`、`logger.log_raw_io` | 只有定義，沒有呼叫 |
| `validators.is_on_strategy` | 只被 `llm/__init__` re-export 與 `scripts/test_response_finalization.py` 使用 |
| `AgentConfig.short_chance`、`long_chance`、`long_long_chance`、`burst_threshold`、`retry_temperature`、`avoid_markers` | 只有定義，沒有任何讀取（`.env.example` 的 `SHORT_CHANCE` 等亦無作用） |
| state 的 `emotion_decay`、`volatility`、`defect_intensity`、`emotion_jitter`、`burst_pending` | 由 `state.initial_state`／`writeback` 寫入，沒有節點讀取 |
| state 的 `stream_phase`、`chat_vibe` | `prompting` 會讀，但沒有任何程式寫入非預設值，恆為 `unknown`／空字串 |
| state 的 `artifact_observation` | `task_status.build_task_status` 會讀，但正式流程沒有寫入（只有測試注入），因此成果是否產出只會是 policy 推定或 unknown |
| `providers.MockProvider.generate` 的「策略：…」分支 | 對應舊版 prompt；現行 prompt 不含這些字樣，mock 回覆恆為預設台詞 |
| `AgentConfig.streaming_enabled` | `response.generate_response` 會讀，但只有 `supports_streaming` 為 True 的 provider（目前只有 Google）會真的串流 |

### M.3 環境變數（`.env.example`）

| 變數 | 對應欄位 | 預設 |
|---|---|---|
| `LLM_BACKEND` | `AgentConfig.backend` | 未設定或空白為 mock（另有 vllm、google／google_ai_studio／gemini）；其他值報錯，不轉 mock |
| `AI_API_URL`、`AI_API_KEY`、`AI_MODEL` | `providers.get_provider`、`AgentConfig.ai_model` | 模型未設定時為 BIRC-LLM，寫成空白則報錯；URL 必填，KEY 可空 |
| `GOOGLE_API_KEY`、`GOOGLE_MODEL` | `providers.get_provider`、`AgentConfig.google_model` | 模型 gemma-4-31b-it |
| `REASONING_MODEL` | `AgentConfig.reasoning_model` | 關；開啟時 prompt 允許 `<think>` |
| `JUDGE_TEMPERATURE`、`JUDGE_MAX_OUTPUT_TOKENS` | Judge 取樣設定 | 0.1、150 |
| `VERBOSE_TEMPERATURE` | long／long_long 的 temperature | 0.92 |
| `SHORT_MAX_TOKENS`、`MEDIUM_MAX_TOKENS`、`LONG_MAX_TOKENS`、`LONG_LONG_MAX_TOKENS` | 各長度的輸出上限 | 50、90、150、250 |
| `RANDOM_SEED` | 由 `main.py`、`scenario_runner` 讀取並設種子 | 空（不固定） |

### M.4 外部資源

| 資源 | 寫入者 | 說明 |
|---|---|---|
| `logs/error.log` | `logger.log_error` | 例外紀錄 |
| `logs/prompts.md` | `logger.log_prompt` | 每輪 prompt、回覆與結果、實際後端／模型／溫度／串流、首字與總耗時、呼叫次數、姿態、節奏、judge 來源、VA 效價／喚醒等 |
| `data/chat_history.json`（不進版控） | `history_store.save` | 選單 3 最近 10 輪對話原文，未加密；`reset` 會刪除 |
| 遠端 vLLM（OpenAI 相容 `/v1/chat/completions`） | `providers.VllmProvider` | `urllib` 直連，單次請求逾時為 30 秒與本輪剩餘時間取小、最多嘗試 3 次（429／5xx 指數退避） |
| Google AI Studio（`google-genai`） | `providers.GoogleAIStudioProvider` | 逾時與次數同上，伺服器端期限（`X-Server-Timeout`）最少 10 秒；`generate_stream` 不自行重試。SDK 的逾時只限單次讀取，非串流回應若慢慢吐資料可能超過總時限 |
| `AI_models/`（只讀，不進版控） | `perception.*` | `x-asr-zh-tw-en-streaming-ft75m/`（ASR）、`silero-vad/`（VAD）、`smart-turn-v3/`（判停）、`cmu_emo_bert/onnx/`（VA）、`rushia_emotion/`（六欄 fp32，見[交接頁](../plans/active/2026-12-25-rushia-emotion-model.md)）；來源、sha256、授權見 [計畫書](../plans/completed/2026-12-14-voice-stt-smart-turn.md) §1.1、§5 |

### M.5 手動測試腳本（`scripts/`）

CI 不會執行這些腳本；在 repo 根目錄手動執行，建議先設 `LLM_BACKEND=mock` 避免真的呼叫外部 API。

| 腳本 | 形式 | 涵蓋 |
|---|---|---|
| `scripts/test_emotion_architecture.py` | unittest | emotion、tone、judge 解析、prompt 組裝 |
| `scripts/test_judge_task_facts.py` | unittest | judge fallback、task status、fake_praise、emotion gate |
| `scripts/test_memory_changes.py` | 自製 assert | 短期上下文（契約 C17）：原文連續、截斷、重啟、沒有摘要呼叫；檔頭有舊摘要案例的逐項對應 |
| `scripts/chat/test_chat_failures.py` | unittest | 呼叫失敗、總時限、後端設定（假 HTTP、假時鐘） |
| `scripts/chat/test_chat_modes.py` | unittest | 選單 2、3 的歷史、重啟、reset、實送文字、存檔異常、紀錄數值 |
| `scripts/test_output_parser_contract.py` | 自製 assert | `output_parser.clean_response` 與 provider 清理一致 |
| `scripts/test_response_finalization.py` | 自製 assert | `validators.finalize_response` 與 fallback |
| `scripts/test_voice_perception.py` | unittest | `perception.asr` 判停（替身模型）、`voice_session` 切塊與接口、`speech_emotion` 事件（替身 scorer）、judge 的 VA 欄位；本機有 VA／語音情緒模型時另跑真模型 |
| `scripts/voice/test_background_limits.py` | unittest | 60 秒上限後重啟、off 尾句、斷線、滿載、過期、多個 session、慢 VA（替身與 Event） |
| `scripts/affect/test_engine.py` | unittest | 情緒引擎：消退、壓低、破防、180 秒恢復上限（契約 A5）、新增情緒只改參數表 |
| `scripts/affect/test_appraisal.py` | unittest | 六欄推論的降級、逾時與 manifest 核對；本機有模型時另驗 20 句對照與延遲 |
| `scripts/affect/test_prompt.py` | unittest | 直接指定六欄，比對觸發的情緒卡、念頭文字、temperature、句數；訊息格式；長劇本的預期觸發 |
| `scripts/affect/trace_script.py` | 觸發總表 | 長劇本（`long_script.py`）逐句列出變化、狀態、觸發與念頭；`--given` 用計畫 A.2 的指定變化量 |
| `scripts/replay_pipeline.py` | 決策重播 | 見 [replay-pipeline.md](replay-pipeline.md) |

### M.6 觀察用評分的等待與佇列上限

VA 與語音情緒只供記錄（決策見 [0008](../decisions/0008-chat-voice-and-emotion-recovery.md)），不得讓回覆或 final 等待。

| 工作 | 佇列上限 | 等待上限 | 滿載時 | 過期與斷線 |
|---|---|---|---|---|
| VA（`judge._start_va`、`judge._collect_va`） | 1 筆（`judge._VA_SLOT`） | 0：judge 結束時沒算完就略過 | 略過本輪，`va_error` 記原因 | 遲到的結果不會被讀取，不跨輪 |
| 語音情緒（`VoiceSession`） | 每個 session `MAX_SESSION_EMOTIONS`（4）、全部 `MAX_EMOTIONS`（8），含執行中 | 0：`feed_pcm16`、`stop_capture`、`poll_events` 都不等 | 拒收最新一句，立刻回 `error` 有值的 `speech_emotion` | 超過 `EMOTION_EXPIRY_SECONDS`（10 秒）改回錯誤事件；`"disconnect"` 與重新 `start_capture` 會丟棄前一段的結果 |

- 執行中的推論無法中止，只標記放棄；名額要等執行緒真的取出才歸還，所以評分卡死時佇列也不會變長，新的一律拒收。
- `stop_capture("off")` 立即回傳最後一句 final 與 `capture_stopped`；還沒算完的語音情緒之後用 `poll_events` 取回。
- 達 60 秒上限後引擎會停止；再次 `start_capture` 會建立新引擎，前一句只留下 `unsubmitted`，不會重送。
- 2026-12-27 本機實測真模型：VA 第一次約 680 ms、之後 10～13 ms；語音情緒滿載 8 筆、各 8 秒音訊，含載入模型共 6.3 秒。
