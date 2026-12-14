# 本機即時語音輸入：串流 STT＋Smart Turn 判停接口，VA 情緒接入入口分析

狀態：**已結案（2026-12-14）**：本機串流 STT＋Smart Turn 判停接口、VA 情緒在 judge 入口只記錄，驗收 V1～V6、R1、R2 全部通過（第 5 節），決策見 [ADR 0002](../../decisions/0002-voice-perception-and-va.md)。使用者 2026-12-14 確認：Smart Turn 改用 `onnx-community/smart-turn-v3-ONNX` 並檢查病毒；收音暫定由前端負責、目前沒有前端，先準備接口；判停參數與測試比照 `D:\cmu_chat` 實作，不另做量測；VA 打分數模組放在入口分析（judge），只記錄分數、不寫任何判斷；標點模型不搬；Smart Turn 特徵以 numpy 自實作、不引入 transformers；延遲 SLO 的 t0 維持「系統判定講完」。使用者 2026-12-14 要求依本計畫完整實作（分支 `語音輸入`）。

對齊主目標（一對一語音情緒虛擬人、送出→首段聲音 < 2 秒）：

| 支柱 | 推進內容 | 是否在關鍵路徑 |
|---|---|---|
| 延遲 | Smart Turn 讓完整句在短靜音後就定稿，不必等滿固定靜音 | 判停等待發生在 t0（系統判定講完）之前，不計入 2 s SLO；改善的是使用者體感 |
| 生命週期 | 語音輸入接口是 barge-in、冷場、插話的前提；本次只做「聽」 | 否 |
| 情緒 | 每輪使用者句子取得 VA（效價／喚醒）分數並寫入 state，供日後取代或輔助 LLM 情緒判斷 | 與 judge LLM 並行，預期不增加延遲 |

---

## 0. 問題

- 專案只有鍵盤輸入（`main.py` 的 `input()`，見 [cli-entrypoints.md](../../flows/cli-entrypoints.md) H／I），沒有音訊輸入，也沒有前端。
- `D:\cmu_chat` 已有驗證過的本機 CPU 串流語音辨識（`backend/app/voice.py`）：sherpa-onnx 串流 transducer＋Silero VAD v6，判停為固定 VAD 靜音 1.2 s；README 實測 RTF 約 0.10。
- 固定靜音門檻兩難：短了會切斷句中停頓，長了拖慢每一輪。Smart Turn 依語調判斷「講完了沒」，可在短靜音時提早定稿。
- 本專案的情緒完全由 LLM judge 產生（[turn-pipeline.md](../../flows/turn-pipeline.md) B、C），`MockProvider` 下恆為 tick。`D:\cmu_chat` 的 VA 模型（ckiplab/bert-base-chinese 回歸，ONNX INT8；測試集 valence PCC 0.887、arousal PCC 0.732）可以不靠 LLM 給出每句分數。
- 本專案的現況限制：
  - `src/agent/` 直接底下已有 10 個程式檔，正好是 `scripts/check_dir_files.py` 的上限，新程式必須放子套件。
  - `.venv`（Python 3.11.9）沒有 numpy、onnxruntime、sherpa-onnx、tokenizers。
  - 測試是手動執行的 `scripts/test_*.py`（unittest），CI 沒有單元測試 job。

## 1. 設計

### 1.1 模型（`AI_models/`，已入庫）

| 路徑 | 來源 | 大小 | 用途 | 授權／備註 |
|---|---|---|---|---|
| `x-asr-zh-tw-en-streaming-ft75m/` `encoder.int8.onnx`、`decoder.onnx`、`joiner.int8.onnx`、`tokens.txt` | `D:\cmu_chat\models\` | 133 MB | 臺灣華語／英語串流 ASR | 檔案內未標示授權，不進版控 |
| `silero-vad/silero_vad_v6.onnx` | 同上 | 2.3 MB | VAD | MIT |
| `cmu_emo_bert/onnx/` `emotion_va_int8.onnx`、`tokenizer.json`、`tokenizer_config.json`、`export_report.json` | `D:\cmu_chat\models\cmu_emo_bert\onnx\` | 99 MB | VA 情緒 | 基礎模型 GPL-3.0、來源為私有 Release，**僅本機使用，不得再散布** |
| `smart-turn-v3/` `model_int8.onnx`、`config.json`、`preprocessor_config.json` | HF `onnx-community/smart-turn-v3-ONNX`（commit `dbd0313`，2025-12-12，base model `pipecat-ai/smart-turn-v3`） | 8.2 MB | 話輪結束判斷 | BSD-2-Clause |

- 不搬：標點模型（使用者決定）、`cmu_emo_bert/torch/`、FP32 ONNX、`experiments/`、`_dl/`。
- `.gitignore` 已加 `AI_models/`。
- Smart Turn 選用 `model_int8.onnx`：同一個 repo 有 fp32／fp16／int8／uint8／q4／q4f16／bnb4 八種版本，int8 對應 pipecat 官方的 CPU 版本（官方 CPU 版就是 int8）。model card 沒有寫上游是 v3.0、v3.1 還是 v3.2；訓練資料標的是 smart-turn-data-v3.1。
- 前處理以 `preprocessor_config.json` 為準：WhisperFeatureExtractor、80 mel、n_fft 400、hop 160、8 s（128000 samples、800 frames）、16 kHz、dither 0。輸出只有一個標籤 `END_OF_TURN`。

### 1.2 程式模組（新子套件 `src/agent/perception/`）

| 檔案 | 內容 | 來源 |
|---|---|---|
| `perception/__init__.py` | 空，不 re-export，避免文字模式 import 到語音依賴 | 新 |
| `perception/asr.py` | `StreamingSpeech`：VAD 視窗化、串流解碼、partial／final 事件、60 s 上限，加上 Smart Turn 判停分支（1.3）。模型路徑改指 `AI_models/`。**不移植**：標點、`echo_guard`（還沒有 TTS 播放）、`narrative_idle`（冷場屬生命週期，另案） | `cmu_chat/backend/app/voice.py` |
| `perception/smart_turn.py` | ONNX session（CPU）、保留最後 8 s／不足時左側補零（同 pipecat `audio_utils`）、numpy 實作 Whisper log-mel、回傳 `END_OF_TURN` 機率。輸入與輸出名稱以實際載入的 session 為準（檔頭可見 `input_features`），實作時確認輸出已經過 sigmoid，還是需要自己套 sigmoid | pipecat `inference.py`（BSD-2）＋onnx-community 的設定 |
| `perception/voice_session.py` | **前端接口**（1.4），不依賴任何傳輸層 | 新 |
| `perception/va_emotion.py` | `OnnxScorer`、`score_text()`：單句 → (V, A, model_sha)，clip 到 1～9；tokenizer 第一段固定為空字串 | `cmu_chat/backend/app/emotion.py` 的 scorer 部分；EMA、dynamics、問診路由不移植 |

依賴方向：`perception` 不 import `agent` 的其他模組；`agent.nodes.judge` 只在函式內延遲 import `perception.va_emotion`；其他模組不 import `perception`。

### 1.3 判停流程與參數（比照 cmu_chat，不另做量測）

```text
PCM16 區塊 → float32 → VAD 逐窗（512 samples）
  ├ 語音窗：重設靜音計時、清除「本段靜音已檢查」旗標、ASR 續解碼、送 partial
  └ 靜音窗：靜音計時累加
       ├ 靜音首次達 0.3 s 且語音量 ≥ 0.2 s → smart_turn(本句最後 8 s，含尾端靜音) → p
       │    p ≥ 0.5 → 定稿，reason="smart_turn"
       │    p < 0.5 → 標記本段已檢查，繼續等；使用者再開口就回到語音窗
       ├ 靜音達 1.2 s → 定稿，reason="pause"（保底）
       └ 單句達 60 s → reason="limit"，送 unsubmitted＋capture_stopped
定稿 = ASR 補 1 s 合成靜音，沖出模型 lookahead → 取 final 文字（不加標點）
```

| 參數 | 值 | 依據 |
|---|---|---|
| `SAMPLE_RATE` | 16000 | cmu_chat `voice.py` |
| VAD threshold／`MIN_SPEECH_SECONDS`／`PRE_ROLL_SECONDS`／`FLUSH_PAD_SECONDS`／`MAX_UTTERANCE_SECONDS` | 0.5／0.2／0.5／1.0／60 | cmu_chat `voice.py` |
| ASR | `num_threads=2`、`provider="cpu"`、`greedy_search` | cmu_chat `voice.py` |
| `SILENCE_SECONDS`（保底） | 1.2 | cmu_chat `voice.py` 的實作值（cmu_chat 的話輪規格文件寫 1.5 s，這裡以實作為準） |
| `TURN_CHECK_SECONDS` | 0.3 | cmu_chat `docs/example/AI VT 話輪決策規格（插話與沉默）.md`「停頓 > 300ms」 |
| `TURN_THRESHOLD` | 0.5 | 同一份規格「p_end 門檻 = 0.5」（不含個性偏移，動機分數本次不做）；pipecat 官方也是 0.5 |

- 本句音訊緩衝只保留最後 8 s，記憶體固定。
- 判「未完成」後使用者又開口，下次對**整句**重跑，不是只跑新片段（pipecat README 的建議）。
- Smart Turn 載入失敗或推論拋例外：記一次錯誤，本 session 停用 Smart Turn、退回純靜音判停，不中斷對話。

### 1.4 前端接口（`perception/voice_session.py`）

收音方式暫定由前端負責；這次只做與傳輸層無關的 Python 接口。訊息格式沿用 cmu_chat 的前後端契約，之後接 WebSocket 只需要轉發。

| 方向 | 方法／事件 | 內容 |
|---|---|---|
| 前端 → 後端 | `VoiceSession.start_capture()` | 建立串流（預載模型，回傳是否可用） |
| 前端 → 後端 | `VoiceSession.feed_pcm16(data: bytes) -> list[dict]` | PCM16 little-endian、16 kHz、單聲道，任意長度（cmu_chat 前端每塊 1600 samples＝100 ms） |
| 前端 → 後端 | `VoiceSession.stop_capture(reason="off") -> list[dict]` | 沖出殘留音訊並收尾；`reason` 可為 `off`／`disconnect` |
| 後端 → 前端 | `{"type":"speech_state","state":"speaking"/"waiting"/"listening", ...}` | 狀態變化 |
| 後端 → 前端 | `{"type":"partial","utterance_id","text"}` | 暫定文字 |
| 後端 → 前端 | `{"type":"final","utterance_id","text","reason":"smart_turn"/"pause"/"off","turn_prob"}` | 定稿，呼叫端拿 `text` 進入一輪對話；`turn_prob` 為最後一次 Smart Turn 機率，沒跑時為 None |
| 後端 → 前端 | `{"type":"unsubmitted",...}`、`{"type":"capture_stopped","message"}`、`{"type":"error","stage","message"}` | 同 cmu_chat |

- `VoiceSession` 內部包一個 `StreamingSpeech`；一個連線對應一個 session，呼叫端必須依序餵資料（同 cmu_chat：每個連線一個 worker）。
- **不做**：WebSocket／HTTP 伺服器（需要 fastapi／websockets 依賴，等前端出現再做）、`main.py` 語音選單、本機麥克風（sounddevice）、final 文字接入 graph 的呼叫端。

### 1.5 VA 打分數接入入口分析（`judge.judge_input`）

- `judge_input` 開頭用執行緒送出 `va_emotion.score_text(user_input)`，與 classifier 及 judge LLM 呼叫並行；所有 return 路徑（LLM 成功、rule fallback）回傳前收結果。
- 新增 state 欄位（`state.AgentState`）：`va_valence: float | None`、`va_arousal: float | None`、`va_model_sha: str`、`va_error: str`。模型缺檔或推論失敗時 V／A 為 None，`va_error` 記原因，這一輪照常進行。
- **不寫判斷**：沒有任何節點、prompt、validator 讀這些欄位；`emotion`、`character_state`、`category` 的計算完全不變。
- 可觀察性：`logger.log_prompt` 增加 V／A 兩個可選參數，`main.py` 三處呼叫補傳，寫進 `logs/prompts.md`。
- `scripts/replay_pipeline.py` 呼叫 `judge_input`，所以也會得到 VA 欄位；它的輸出內容不變（不印 VA）。

### 1.6 依賴（`requirements.txt` 追加，版本沿用 cmu_chat 已驗證的組合）

| 套件 | 版本 | 用途 |
|---|---|---|
| numpy | `>=1.26,<3` | 音訊陣列、log-mel |
| sherpa-onnx、sherpa-onnx-core | `==1.12.40` | ASR、VAD |
| onnxruntime | `==1.32.0` | Smart Turn、VA |
| tokenizers | `==0.23.3` | VA tokenizer（不需要 transformers／torch） |

不引入 transformers（使用者 2026-12-14 確認）：Smart Turn 的特徵以 numpy 實作，靠 V3 對 transformers 比對數值；transformers 只裝在 scratchpad 的臨時 venv，不進 `requirements.txt`。

不在範圍：

- 前端、WebSocket 伺服器、本機麥克風收音、`main.py` 語音模式。
- TTS、barge-in、回音抑制、冷場主動開口、附和／插話、動機分數與個性偏移門檻。
- VA 分數影響任何行為；VA 的 EMA／dynamics 規則。
- 標點、GPU 推論、聲紋、模型重新訓練、Smart Turn 中文微調。
- 判停參數的實測與調參（使用者決定比照 cmu_chat，不另測）。
- 錄音存檔：音訊只在記憶體中。

## 2. 實作步驟

1. ~~模型入庫、`.gitignore`、Smart Turn 下載與病毒檢查~~ → **已完成**（第 5 節）。
2. **依賴**：`requirements.txt` 追加 1.6 的套件並安裝進 `.venv`；用 onnxruntime 載入 `model_int8.onnx`，列出輸入／輸出名稱、shape、op domain。
   → 驗證：`.venv/Scripts/python -c "import numpy, sherpa_onnx, onnxruntime, tokenizers"` 結束碼為 0；同一個行程內 sherpa 與 onnxruntime 各建一個 session 不衝突；Smart Turn 圖只有標準 op domain（`ai.onnx`／`com.microsoft`）、沒有外部資料檔引用。
3. **`perception/smart_turn.py`** → 驗證：V3。
4. **`perception/asr.py`＋`perception/voice_session.py`** → 驗證：V2。
5. **`perception/va_emotion.py`＋judge 接入＋state 欄位＋log** → 驗證：V4、V5、R1。
6. **測試** `scripts/test_voice_perception.py`、`scripts/test_va_entry.py` → 驗證：V2、V4、V6。
7. **文件同步**（結案時）：`docs/flows/turn-pipeline.md`（judge 寫入欄位加 VA）、`docs/flows/module-structure.md`（perception）、`ARCHITECTURE.md`；ADR 0002 記錄「Smart Turn＋短靜音判停、參數比照 cmu_chat」「VA 僅記錄不判斷」「模型僅本機、不進版控」。
   → 驗證：用 grep 確認文件裡引用的模組、函式、欄位都存在。

## 3. 驗收計畫

基準：commit `87c9066`（`main`）。

### 3.1 自動化（離線）

| 項目 | 指令 | 通過標準 | 失敗時 |
|---|---|---|---|
| V1 模型完整性 | 每個檔案對來源算 `sha256sum`；Smart Turn 對 HF LFS 公告值 | 全部相同（**已通過**，第 5 節） | 重新複製／下載 |
| V2 判停與接口 | `.venv/Scripts/python scripts/test_voice_perception.py` | 0 failed。移植 cmu_chat `test_voice.py` 中不涉及標點、echo、idle 的案例（partial 早於 final 且音訊不重複、短雜音不出 final、60 s 長句變 unsubmitted、靜音邊界附近 stop 不定稿補零音訊、封包間隔使前段靜音資格失效），並新增：①短靜音＋替身 p=0.9 → final、reason=`smart_turn`；②p=0.1 → 不出 final，同一段靜音不再重跑；③p=0.1 後靜音達 1.2 s → reason=`pause`；④替身拋例外 → 停用並退回靜音判停；⑤Smart Turn 收到恰好 128000 samples 的最後 8 s；⑥`feed_pcm16` 任意切塊（1、511、1600、4000 bytes 偶數切法）的事件序列相同 | 修程式，不放寬測試 |
| V3 log-mel 一致性 | 在 scratchpad 的臨時 venv 裝 transformers；5 組固定訊號（全靜音、440 Hz 正弦、固定種子白噪、1 s 短音、10 s 長音）分別經 numpy 實作與 `WhisperFeatureExtractor.from_pretrained(AI_models/smart-turn-v3)` | 特徵最大絕對誤差 ≤ 1e-4；餵進同一個 ONNX 的機率差 ≤ 1e-3 | 修 numpy 實作；修不好就停下回報，改問是否引入 transformers |
| V4 VA 一致性與接入 | (a) 10 句固定中文句，本專案 `va_emotion.score_text` 與 cmu_chat `backend.app.emotion.score_text`（在 cmu_chat 的環境執行）比對；(b) `scripts/test_va_entry.py`：替身 provider 下 judge 的 LLM 成功與 rule fallback 兩條路徑都帶出 `va_*` 欄位；替身 scorer 拋例外時 V／A 為 None、`va_error` 非空，其他欄位與無 VA 時相同 | (a) 每句 V、A 差 ≤ 1e-6，model_sha 都是 `5858bf5a1a33`；(b) 0 failed | 查 tokenizer 設定；不改測試句 |
| V5 檢查會咬人 | (a) 暫時把 `TURN_THRESHOLD` 改成 1.01 跑 V2；(b) 暫時把 `AI_models/silero-vad/silero_vad_v6.onnx` 改名後 `start_capture()`；(c) 暫時讓 judge 不收 VA 結果跑 V4(b)；各自還原 | (a) 案例①FAIL；(b) 回傳不可用並帶出含路徑的錯誤；(c) FAIL；還原後全部 PASS，`git diff` 不含暫時修改 | 測試寫錯，修測試 |
| V6 既有測試與 lint | 改動前後各跑既有的 5 支 `scripts/test_*.py`；`bash D:/Rushia_on/scripts/lint.sh langgraph_test`；`scripts/check_file_lines.py`、`scripts/check_dir_files.py` | 既有腳本的結果與基準相同（基準若有失敗，失敗集合一致）；lint 0 違規；新檔 ≤ 800 行、資料夾 ≤ 10 檔 | 修到通過，不放寬設定 |

### 3.2 真實環境

| 項目 | 操作 | 通過標準 | 失敗時 |
|---|---|---|---|
| R1 文字模式行為不變 | `LLM_BACKEND=mock RANDOM_SEED=1`，用 stdin 餵選單 3、固定 5 句＋`quit`，基準 commit 與改動後各跑一次；比對時去掉含 `ms` 的計時行 | 終端輸出逐行相同；`logs/prompts.md` 只多出 V／A 行 | 停下回報 |
| R2 真模型冒煙 | scratchpad 腳本：用 ffmpeg 把 `D:\cmu_chat\data\voice\test.m4a`（只讀，不複製）轉成 PCM16，以 100 ms 切塊餵 `VoiceSession` | 模型都載入成功；至少 1 個 final；每個 final 的 `turn_prob` 為 None 或落在 [0, 1]；沒有例外 | 停下回報 |

### 3.3 人工（使用者判斷）

無。判停參數使用者已決定比照 cmu_chat，不另行調整。

### 3.4 不在本次範圍

- 判停品質（誤切率、判停延遲）、ASR RTF、Smart Turn 延遲的量測。
- 2 s SLO 端到端：沒有 TTS，t1 不存在。
- 前端串接、噪音環境、非 Windows 平台。

## 4. 風險與假設

- **Smart Turn 中文品質未經本地驗證**：官方列出支援 Chinese，但沒有分語言的準確率，也沒說明是否涵蓋臺灣華語；int8 比 fp32 略差。使用者決定不另測；之後若體感不佳，可退回純靜音判停（程式保留這條路）。
- **onnx-community 版沒有標示上游版本**（v3.0／3.1／3.2），也沒有寫輸出是否已經過 sigmoid；步驟 2 實際載入確認，V3 用同一個 ONNX 比對。
- **特徵實作差異**：numpy log-mel 與 transformers 在 padding、mel filter、log clamp 的細節上可能不同，由 V3 把關。
- **VA 首輪延遲**：VA 模型（99 MB）在第一次 `judge_input` 時才載入，與 judge LLM 並行；若載入比 LLM 慢，第一輪會被拖慢。mock 後端沒有 LLM 等待，VA 推論時間會直接疊加。
- **Windows 上 sherpa-onnx 與 onnxruntime 各帶一份 onnxruntime DLL**：cmu_chat 用相同的釘版組合在同一行程運作，假設沿用無衝突，步驟 2 實測。
- **授權**：情緒模型的基礎模型為 GPL-3.0、來源為私有 Release；ASR 模型授權未標示。全部只存放在本機 `AI_models/`，不進版控、不再散布。
- **病毒檢查的範圍**：Defender 簽章掃描＋sha256 與 HF 公告值相符＋HF 頁面標示 Safe。ONNX 是 protobuf 圖，不含可執行碼；步驟 2 再確認沒有自訂 op 與外部資料引用。
- **SLO 定義（已決）**：t0 維持「系統判定講完」（使用者 2026-12-14 確認）。Smart Turn 縮短的是 t0 之前的等待，不反映在 2 s SLO 數字上；本計畫的關鍵路徑影響只有 t0 之後的定稿收尾（沖出 lookahead），以及 judge 內與 LLM 並行的 VA 推論。
- **既有問題（基準時發現，不在本計畫修）**：`main.py` 設了 `RANDOM_SEED` 時會 `import numpy`，目前 `.venv` 沒有 numpy，所以直接崩潰。步驟 2 裝 numpy 之後這條路徑才跑得起來；R1 的基準必須在裝好依賴後，用**未改動的程式**重跑。

## 5. 實作結果

### 步驟 1：模型入庫（2026-12-14，已實際執行確認）

- Smart Turn 先下載到 scratchpad 的隔離資料夾 → sha256 與 HF LFS 公告值比對 → `MpCmdRun.exe -Scan -ScanType 3`（病毒碼 1.465.81.0，2026-12-13 更新）掃描，結束碼 0、無威脅 → 複製到 `AI_models/smart-turn-v3/`。
- `git status --porcelain` 不出現 `AI_models/`。

| 檔案 | 大小 | sha256 | 比對 |
|---|---|---|---|
| `cmu_emo_bert/onnx/emotion_va_int8.onnx` | 99M | `5858bf5a1a33a2eb110b89c788c3a70f883f51db98226cd0f511c4daaf3f5c47` | 與來源相同 |
| `cmu_emo_bert/onnx/export_report.json` | 16K | `a31254d444e4c754298a787d3d6d02e8e9e09bf922acd5e3565080d23172c5d7` | 與來源相同 |
| `cmu_emo_bert/onnx/tokenizer.json` | 432K | `e3664152464ac6604e88e0b5348cb0819f5e2b75dc0a3f976dd4ab5058441b01` | 與來源相同 |
| `cmu_emo_bert/onnx/tokenizer_config.json` | 1.0K | `44896d13e462c801e4b20c1bdf36b0e3d259ccbfa726d5c359dc310304cbfbee` | 與來源相同 |
| `silero-vad/silero_vad_v6.onnx` | 2.3M | `1a153a22f4509e292a94e67d6f9b85e8deb25b4988682b7e174c65279d8788e3` | 與來源相同 |
| `smart-turn-v3/model_int8.onnx` | 8.2M（8575793 bytes） | `c7f028757737e005359b8dfcb9b17d2e8181eb13caefcf5d1c8498d54ddb198e` | 與 HF LFS 公告值相同 |
| `smart-turn-v3/config.json` | 1.2K | `293957012175d4d73dea9da6c831006e53f4d2a058e09d6dc4d40332f690024d` | HF 未公告（非 LFS） |
| `smart-turn-v3/preprocessor_config.json` | 313B | `c2310f78284598a414454e16a655f43164c10a07067905089ad20c5966672cd0` | HF 未公告（非 LFS） |
| `x-asr-zh-tw-en-streaming-ft75m/decoder.onnx` | 14M | `0d6d200e0a3c6e70ab6bf063b174b532e638d458e74c5a406c83c1eaec993b05` | 與來源相同 |
| `x-asr-zh-tw-en-streaming-ft75m/encoder.int8.onnx` | 116M | `9a92f64387787ff47ace05edaedc1e6774b231e790e283330018b14f4a1b3e07` | 與來源相同 |
| `x-asr-zh-tw-en-streaming-ft75m/joiner.int8.onnx` | 3.1M | `f8c88ae06fa13ea83335660e7235e19cb4f57aad0a82882a35126202b96c2a7d` | 與來源相同 |
| `x-asr-zh-tw-en-streaming-ft75m/tokens.txt` | 56K | `3a286a8dd2015c08d27314b1641f9be86aa3274c49fb452fbb4170bee6c22737` | 與來源相同 |

合計 241 MB。

### 驗收基準（2026-12-14，commit `87c9066`，未改動程式，已實際執行確認）

| 項目 | 結果 |
|---|---|
| V6 既有測試 | `test_emotion_architecture` OK；`test_judge_task_facts` OK；`test_output_parser_contract` PASS；`test_response_finalization` OK；**`test_memory_changes` 結束碼 1**（最後一行 `actual: 'structured_fallback'`），改動前就已失敗 |
| R1 文字模式 | `LLM_BACKEND=mock RANDOM_SEED=1` 在 `main.py:23` 因 `ModuleNotFoundError: No module named 'numpy'` 崩潰，基準尚未取得（見第 4 節） |

### 步驟 2～7（2026-12-14，分支 `語音輸入`，基準 `87c9066`，已實際執行確認）

步驟 2 實測：

- `uv pip install -r requirements.txt` 進 `.venv`：numpy 2.4.6、sherpa-onnx／sherpa-onnx-core 1.12.40、onnxruntime 1.32.0、tokenizers 0.23.3；連帶裝入 huggingface-hub 等 tokenizers 依賴，`idna` 由 3.13 升到 3.22。四個套件 import 結束碼 0。
- Smart Turn 圖：輸入 `input_features` `[batch, 80, 800]` float，輸出 `logits` `[batch, 1]`，最後一個節點是 `Add`，**未經 sigmoid**，程式自己套；opset 只有 `ai.onnx` 18，316 個節點全在標準 domain，沒有自訂 function、沒有外部資料 tensor。
- 同一行程內 sherpa-onnx（ASR＋VAD）與 onnxruntime（Smart Turn、VA）並存無衝突（R1、R2）。
- sherpa-onnx 1.12.40 的 Silero VAD v6 `window_size()` 是 **576**，不是 1.3 的 512；程式照 cmu_chat 讀 `window_size()`，不寫死。

| 項目 | 結果 |
|---|---|
| V2 判停與接口 | `scripts/test_voice_perception.py` 18 tests OK（判停與接口 14 個、VA 接入 4 個）。①～⑥全部涵蓋；⑥ 1、511、1600、4000 bytes 切塊 × p=0.1／0.9 與整塊結果相同（奇數 bytes 的半個 sample 併入下一次）。另加「再開口後對整句重跑」與「語音量 < 0.2 s 不跑 Smart Turn」 |
| V3 log-mel | 5 組訊號特徵最大絕對誤差 0～1.19e-7，同一 ONNX 機率差 0（例：440 Hz 0.908727 vs 0.908727） |
| V4 (a) VA 一致性 | 10 句 V、A 與 cmu_chat 逐句相同（差 ≤ 1e-6），model_sha 全為 `5858bf5a1a33` |
| V4 (b) VA 接入 | LLM 成功、rule fallback 兩條路徑都帶 `va_*`；替身 scorer 拋例外時 V／A 為 None、`va_error` 含原因，其餘欄位與 VA 正常時相同；換一組 VA 分數 judge 其餘輸出不變；真模型 sha `5858bf5a1a33`、分數在 1～9 |
| V5 (a) | `TURN_THRESHOLD=1.01`：只有案例① `test_complete_turn_finalizes_after_short_pause` FAIL |
| V5 (b) | VAD 模型改名後 `start_capture()` 回傳 False，`error` 為「缺少本機 Silero VAD 模型檔：<完整路徑>」 |
| V5 (c) | judge 不收 VA：VA 接入測試 4 個子案例 ERROR；三項還原後 sha256 與暫改前相同、測試全 OK、模型檔名與 sha256 復原 |
| V6 既有測試 | 4 支與基準相同通過；`test_memory_changes` 結束碼 1，輸出與基準 worktree（`87c9066`）逐行相同（只差檔案路徑），既有失敗 |
| V6 lint | `lint.sh langgraph_test` 0 違規；含未追蹤新檔的檔數／行數檢查 0 違規（`scripts/` 10 檔、`src/agent/perception/` 4 檔，最長新檔 360 行） |
| R1 文字模式 | 基準與改動後各在 `87c9066` 的臨時 worktree 執行（改動後套上本次 diff，`AI_models` 以 junction 指向本機）：終端輸出 46 行逐行相同；`logs/prompts.md` 只多 5 行「💓 VA 效價／喚醒」，其餘差異只有時間戳記；5 行數值與直接 `score_text` 該輪輸入相同 |
| R2 真模型冒煙 | `test.m4a` 19.8 s：模型全部載入（2.99 s）、Smart Turn 啟用；7 個 final，reason 全為 `smart_turn`，`turn_prob` 0.87～0.98；2 個 `error`（stage `asr`，有語音但無文字，與 cmu_chat 行為相同）；無例外；處理 2.85 s（RTF 0.144） |

偏離計畫與補充（實作時決定，未改設計內文）：

- **測試合併成一支**：`scripts/` 原有 9 個程式檔，計畫的兩支新測試會讓它變 11 個、超過 `check_dir_files.py` 上限 10（未進版控前檢查抓不到）。`test_va_entry.py` 的內容併入 `scripts/test_voice_perception.py`；V4(b)、V5(c) 改跑這支。
- **「封包間隔使前段靜音資格失效」沒有移植**：cmu_chat 這個案例測的是 `narrative_idle` 的 `invalidate_idle()`，屬於本計畫不移植的冷場功能。
- **Smart Turn 執行緒數**：`intra_op_num_threads=4`（與 VA 相同）。本機實測每次推論：1 執行緒 175 ms、2 執行緒 107 ms、4 執行緒 69 ms、預設（12 核）52 ms；log-mel 約 8 ms。
- **VA 載入時間**：本機實測 import＋載入 2.4 s，之後每句約 15 ms；落在第一輪 `judge_input`（見第 4 節風險）。
- **Smart Turn 停用的「記一次錯誤」**：`perception` 不能 import `agent.logger`，改用標準 `logging` 記一次，原因同時存在 `StreamingSpeech.turn_error`；前端事件格式不變。
- `start_capture()` 回傳 bool，失敗原因放 `VoiceSession.error`；未開始收音就 `feed_pcm16` 回傳 `{"type":"error","stage":"protocol"}`；`final` 與 `unsubmitted` 都帶 `turn_prob`。
- `ARCHITECTURE.md` 仍是空白範本，沒有可同步的既有內容，未修改；模組職責寫在 `docs/flows/module-structure.md`。

尚未驗證：判停品質、ASR RTF 與 Smart Turn 延遲的正式量測、前端串接（均不在範圍，見 3.4）。
