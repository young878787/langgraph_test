# 模組結構與依賴

類別：結構檔。箭頭 `A --> B` 的意思是「A 在程式碼裡 `import` B（A 依賴 B）」，不是執行順序；執行順序見 [turn-pipeline.md](turn-pipeline.md)。
依賴以 `src/agent/` 下所有 `from agent.… import` 掃描得出，未發現循環 import；套件 `__init__.py` 的 re-export 不畫。

## L. 模組依賴

階段：靜態結構，無執行時序。節點名稱是 `src/agent/` 底下的模組（`nodes.<名稱>` 即 `agent.nodes` 套件下的模組、`llm.<名稱>` 即 `agent.llm` 套件下的模組）。

### L.1 入口與圖層

```mermaid
flowchart TD
    Main["main.py"] --> Graph["graph"]
    Main --> Gateway["discord_bot.gateway"]
    Gateway --> Inbox["discord_bot.inbox"]
    Gateway --> Session["discord_bot.session"]
    Gateway --> Audit["discord_bot.audit"]
    Gateway --> Database
    Gateway --> Sender["discord_bot.sender"]
    Session --> Graph
    Session --> Runtime["runtime.loop"]
    Inbox --> Runtime
    Session --> Sender
    Session --> Database["discord_bot.database"]
    Database --> Postgres["postgres"]
    Audit --> Postgres
    Sender --> Database
    Main --> Scenarios["scenarios"]
    Main --> HistoryStore["history_store"]
    Main --> AffectStore["affect_store"]
    Main --> Providers["llm.providers"]
    Main --> Logger["logger"]
    Main --> Appraisal["perception.rushia_appraisal"]
    AffectStore --> HistoryStore
    AffectStore --> Engine["affect.engine、affect.params"]
    Graph --> Appraise["nodes.appraise"]
    Graph --> Response["nodes.response"]
    Graph --> Writeback["nodes.writeback"]
    Graph --> State["state"]
    Graph --> Appraisal
    State --> Engine
```

### L.2 節點與 affect、llm、支援層

圖中省略各節點對 `config`、`state` 的依賴。

```mermaid
flowchart TD
    Appraise["nodes.appraise"] --> Engine["affect.engine"]
    Appraise --> Expression["affect.expression"]
    Appraise --> Appraisal["perception.rushia_appraisal"]
    Response["nodes.response"] --> Cards["affect.cards"]
    Response --> Providers["llm.providers"]
    Response --> OutputParser["llm.output_parser"]
    Response --> Logger["logger"]
    Writeback["nodes.writeback"] --> Engine
    Writeback --> Performance["affect.performance"]
    Performance --> Engine
    Performance --> Expression
    Cards --> Expression
    Logger --> Expression
    Expression --> Engine
    Engine --> Params["affect.params"]
    Appraisal --> Params
    Providers --> Config["config"]
```

- 最底層（不依賴 `agent` 內其他模組）：`config`、`utils`、`scenarios`、`llm.output_parser`、`history_store`、`affect.params`、`perception.*`（`perception.rushia_appraisal` 除外，它依賴 `affect.params` 的欄位與範圍）。
- `affect` 是純計算，不依賴 `nodes`、`llm`、`perception`；`affect.engine` 另依賴 `utils.clamp`。
- `perception` 子套件只在內部互相 import（`voice_session` → `asr` → `smart_turn`，`asr` 在函式內延遲 import `smart_turn`，`voice_session` 在函式內延遲 import `speech_emotion`），`__init__.py` 為空、不 re-export。語音模組目前沒有呼叫端（沒有前端、`main.py` 沒有語音模式）。
- `llm.providers` 在 import 時就會載入 `google.genai`；只要 import `agent.nodes` 就會載入，與選用哪個 backend 無關。

## M. 模組職責、設定與外部資源

階段：靜態說明。路徑相對於 repo 根目錄。

### M.1 `src/agent/` 模組職責

| 模組 | 職責 | 純函式／IO |
|---|---|---|
| `config` | `AgentConfig` dataclass：backend／模型、時限、輸出上限與保留輪數；模組載入時 `load_dotenv()` | 讀環境變數 |
| `state` | `AgentState` TypedDict | 純 |
| `graph` | `build_graph`（3 節點的 StateGraph）、`new_state` | 純 |
| `nodes.appraise` | 一句話 → 六欄變化 → 更新狀態 → 本輪表達 | 本機推論 |
| `nodes.response` | 邊收邊送一次回覆、重試一次、歸類 ok／partial／failed | 外部 LLM |
| `nodes.writeback` | 說出口後的緩和、最近 20 輪原文、`performance_output` | 純 |
| `llm.providers` | `MockProvider`、`VllmProvider`、`GoogleAIStudioProvider`，共同介面只有 `stream`；`get_provider`、`validate_backend`；失敗一律拋 `ProviderError` | 外部服務 |
| `llm.output_parser` | `clean_response`、`streamable_text`、`may_be_wrapped`；`to_taiwan`（OpenCC `s2tw`）、`complete_clauses` | 純 |
| `history_store` | 連續對話模式的原文存檔 `load`、`save`、`clear`；`write_replacing`、`set_aside` 供兩份存檔共用 | 檔案 IO |
| `postgres` | PostgreSQL 連線與逾時、單一寫入者鎖、結構版本；bot、`migrations/env.py` 與 `scripts/migrate.py` 共用 | 資料庫 IO |
| `affect_store` | 連續對話模式的六欄情緒存檔 `load`、`save`、`clear` | 檔案 IO |
| `logger` | 寫 `logs/runtime/error.log`、`logs/runtime/prompts.md` | 檔案 IO |
| `events`、`tracking` | 事件與作息規則、情境線與承諾的核對、追蹤更新及素材 | 純計算，organize 另有模型請求 |
| `runtime` | 常駐佇列、背景編排、生命、追蹤與情境線存檔、情境回放 | asyncio、檔案 |
| `scenarios` | `CASES` 六短兩長情境台詞 | 純 |
| `utils` | `clamp` | 純 |
| `affect.params` | 六欄參數表 `FIELDS`（平常值、半衰期、底色層範圍、承載權重、壓低誰）與引擎常數 | 純 |
| `affect.engine` | 情緒引擎：`advance` 消退、`stimulate` 套用變化、`overflow` 破防、`vent` 說出口後緩和；時間由參數傳入 | 純 |
| `affect.expression` | `express`：由六欄選情緒卡與級別、嘴硬與意願高低、temperature、句數，不含卡片文字；`describe` 給終端機與紀錄看 | 純 |
| `affect.performance` | `performance`：由同一份六欄算 Live2D 與 TTS 表現 | 純 |
| `perception.asr` | `StreamingSpeech`：Silero VAD 逐窗、sherpa-onnx 串流 ASR、partial／final 事件、Smart Turn＋靜音保底判停、60 s 上限（移植自 cmu_chat `voice.py`，不含標點、echo guard、narrative idle） | 讀 `AI_models/`、CPU 推論 |
| `perception.smart_turn` | numpy 版 Whisper log-mel、Smart Turn v3 ONNX → `END_OF_TURN` 機率（輸出是 logit，自己套 sigmoid） | 讀 `AI_models/`、CPU 推論 |
| `perception.voice_session` | `VoiceSession`：與傳輸層無關的前端接口（`start_capture`／`feed_pcm16`／`poll_events`／`stop_capture`，事件格式沿用 cmu_chat）；每個 final 交給 `speech-emotion` 背景執行緒，結果以之後的 `speech_emotion` 事件送出，上限見 M.6（決策見 [0003](../decisions/0003-speech-emotion.md)） | 同 `asr`、背景執行緒 |
| `perception.speech_emotion` | `OnnxScorer`、`score_audio`：一句的最後 ≤8 s 音訊 → 9 類機率、top、model_sha（emotion2vec_plus_base 自行匯出的 fp32 ONNX） | 讀 `AI_models/`、CPU 推論 |
| `affect.cards` | 角色卡、底線、情緒卡文字；`turn_thought` 組念頭、`build_messages` 組訊息（system 每輪相同） | 純 |
| `perception.rushia_appraisal` | `Appraiser`：單句 → 六個變化量（-2～+3），專用執行緒、`TIMEOUT_SECONDS`（0.3 秒）、同時最多 1 筆；缺檔、不符 manifest、例外、逾時都回空變化，遲到結果丟棄；`shared_appraiser` 是整個行程共用的一個 | 讀 `AI_models/`、CPU 推論、背景執行緒 |

### M.2 未接線的項目

以下為掃描 `main.py`、`scripts/`、`src/` 的結果（測試腳本引用不算正式呼叫）：

| 項目 | 現況 |
|---|---|
| `perception.voice_session`、`perception.asr`、`perception.smart_turn`、`perception.speech_emotion` | 沒有前端，只有測試使用 |
| state 的 `performance_output` | 每輪寫入，沒有外部輸出（Live2D、TTS 尚未接上） |

### M.3 環境變數（`.env.example`）

| 變數 | 對應欄位 | 預設 |
|---|---|---|
| `LLM_BACKEND` | `AgentConfig.backend` | 未設定或空白為 mock（另有 vllm、google／google_ai_studio／gemini）；其他值報錯，不轉 mock |
| `AI_API_URL`、`AI_API_KEY`、`AI_MODEL` | `providers.get_provider`、`AgentConfig.ai_model` | 模型未設定時為 BIRC-LLM，寫成空白則報錯；URL 必填，KEY 可空 |
| `GOOGLE_API_KEY`、`GOOGLE_MODEL` | `providers.get_provider`、`AgentConfig.google_model` | 模型 gemma-4-31b-it |

### M.4 外部資源

本機日誌依用途分目錄，手動重新導向也遵循此規則。執行日誌放 `logs/runtime/`，舊記憶摘要放 `logs/memory/`，測試與靜態檢查分放 `logs/tests/`、`logs/lint/`，離線回放放 `logs/replay/`，驗收報告放 `logs/acceptance/`（v3 專項放 `logs/acceptance/v3/`）。同一項目沿用固定檔名。

| 資源 | 寫入者 | 說明 |
|---|---|---|
| `logs/runtime/life.log` | `main.main` | 主動發話決策 |
| `logs/runtime/error.log` | `logger.log_error` | 例外紀錄 |
| `logs/runtime/prompts.md` | `logger.log_prompt` | 每輪輸入、回覆與結果、六欄與變化、念頭、實際後端／模型／溫度／串流、請求次數、六欄推論與首字、總耗時 |
| `data/life_state.json`、`data/tracks.json` | `runtime.store` | 作息、聯絡排程與追蹤原話，未加密 |
| `data/chat_history.json`（不進版控） | `history_store.save` | 選單 3 最近 20 輪對話原文，未加密；`reset` 會刪除 |
| `data/affect_state.json`（不進版控） | `affect_store.save` | 選單 3 的六欄、底色層、時間與級別；`reset` 會刪除 |
| 遠端 vLLM（OpenAI 相容 `/v1/chat/completions`） | `providers.VllmProvider` | `llm.transport` 以 `http.client` 直連，使用系統代理時走 `urllib`，單併發 SSE 串流；時限與重試見 [turn-pipeline F](turn-pipeline.md) |
| Google AI Studio（`google-genai`） | `providers.GoogleAIStudioProvider` | 串流；逾時取本輪剩餘時間，伺服器端期限（`X-Server-Timeout`）最少 10 秒。SDK 的逾時只限單次讀取 |
| `AI_models/`（只讀，不進版控） | `perception.*` | `x-asr-zh-tw-en-streaming-ft75m/`（ASR）、`silero-vad/`（VAD）、`smart-turn-v3/`（判停）、`rushia_emotion/`（六欄 fp32，見[交接頁](../plans/completed/2026-12-25-rushia-emotion-model.md)）；來源、sha256、授權見 [計畫書](../plans/completed/2026-12-14-voice-stt-smart-turn.md) §1.1、§5 |

### M.5 手動測試腳本（`scripts/`）

CI 不會執行這些腳本；在 repo 根目錄手動執行，建議先設 `LLM_BACKEND=mock` 避免真的呼叫外部 API。

| 腳本 | 形式 | 涵蓋 |
|---|---|---|
| `scripts/discord/test_*.py` | unittest | 本人 DM、PostgreSQL 交易與復原、結構版本與遷移、傳送取消、權限、生命週期、CLI 隔離。`cluster.py` 開暫存叢集 |
| `scripts/test_memory_changes.py` | 自製 assert | 短期上下文（契約 C17）：原文連續、截斷、重啟、沒有摘要呼叫；檔頭有舊摘要案例的逐項對應 |
| `scripts/chat/test_chat_failures.py` | unittest | 呼叫失敗、總時限、後端設定（假 HTTP、假時鐘） |
| `scripts/chat/test_chat_modes.py` | unittest | 選單 2、3 的歷史、重啟、reset、實送文字、對話與情緒兩份存檔的異常、紀錄數值 |
| `scripts/chat/test_vllm_stream.py` | unittest | 本機假 SSE 伺服器（真的 HTTP 連線）：切塊、空回應、首字逾時、中途斷線、錯誤狀態碼 |
| `scripts/test_output_parser_contract.py` | 自製 assert | `output_parser.clean_response` 與 provider 清理一致 |
| `scripts/test_voice_perception.py` | unittest | `perception.asr` 判停（替身模型）、`voice_session` 切塊與接口、`speech_emotion` 事件（替身 scorer）；本機有語音情緒模型時另跑真模型 |
| `scripts/voice/test_background_limits.py` | unittest | 60 秒上限後重啟、off 尾句、斷線、滿載、過期、多個 session（替身與 Event） |
| `scripts/affect/test_engine.py` | unittest | 情緒引擎：消退、壓低、破防、180 秒恢復上限（契約 A5）、新增情緒只改參數表 |
| `scripts/affect/test_appraisal.py` | unittest | 六欄推論的降級、逾時與 manifest 核對；本機有模型時另驗 20 句對照與延遲 |
| `scripts/affect/test_prompt.py` | unittest | 直接指定六欄，比對觸發的情緒卡、念頭文字、temperature、句數；訊息格式；長劇本的預期觸發 |
| `scripts/affect/trace_script.py` | 觸發總表 | 長劇本（`long_script.py`）逐句列出變化、狀態、觸發與念頭；`--given` 用計畫 A.2 的指定變化量 |
| `scripts/replay_pipeline.py` | 重播與真實驗收 | 見 [replay-pipeline.md](replay-pipeline.md) |

### M.6 觀察用評分的等待與佇列上限

語音情緒只供記錄（決策見 [0008](../decisions/0008-chat-voice-and-emotion-recovery.md)），不得讓回覆或 final 等待。

| 工作 | 佇列上限 | 等待上限 | 滿載時 | 過期與斷線 |
|---|---|---|---|---|
| 語音情緒（`VoiceSession`） | 每個 session `MAX_SESSION_EMOTIONS`（4）、全部 `MAX_EMOTIONS`（8），含執行中 | 0：`feed_pcm16`、`stop_capture`、`poll_events` 都不等 | 拒收最新一句，立刻回 `error` 有值的 `speech_emotion` | 超過 `EMOTION_EXPIRY_SECONDS`（10 秒）改回錯誤事件；`"disconnect"` 與重新 `start_capture` 會丟棄前一段的結果 |

- 執行中的推論無法中止，只標記放棄；名額要等執行緒真的取出才歸還，所以評分卡死時佇列也不會變長，新的一律拒收。
- `stop_capture("off")` 立即回傳最後一句 final 與 `capture_stopped`；還沒算完的語音情緒之後用 `poll_events` 取回。
- 達 60 秒上限後引擎會停止；再次 `start_capture` 會建立新引擎，前一句只留下 `unsubmitted`，不會重送。
- 2026-12-27 本機實測真模型：語音情緒滿載 8 筆、各 8 秒音訊，含載入模型共 6.3 秒。
