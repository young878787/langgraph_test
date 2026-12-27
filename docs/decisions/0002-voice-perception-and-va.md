# 0002 語音輸入判停與 VA 情緒記錄

- 狀態：採用（第 4 條被 [0008](0008-chat-voice-and-emotion-recovery.md) 修改；VA 已於 2026-12-27 由本機六欄模型取代並移除）
- 日期：2026-12-14
- 來源：[計畫書](../plans/completed/2026-12-14-voice-stt-smart-turn.md) §1、§5；使用者 2026-12-14 的決定

## 背景

- 專案只有鍵盤輸入，主目標是一對一語音情緒虛擬人（送出→首段聲音 < 2 秒）。`D:\cmu_chat` 已有驗證過的本機 CPU 串流語音辨識，判停是固定 VAD 靜音 1.2 s：短了切斷句中停頓，長了拖慢每一輪。
- 情緒完全由 LLM judge 產生；cmu_chat 的 VA 模型（ckiplab/bert-base-chinese 回歸，ONNX INT8，測試集 valence PCC 0.887、arousal PCC 0.732）可以不靠 LLM 給出每句分數。
- 實作時實測：onnx-community 的 Smart Turn int8 圖只用 `ai.onnx` opset 18、沒有外部資料，輸出是未經 sigmoid 的 logit；numpy 版 log-mel 與 transformers `WhisperFeatureExtractor` 的最大誤差 1.2e-7，機率差 0；VA 移植版與 cmu_chat 10 句逐句相同（model_sha `5858bf5a1a33`）。

## 決定

1. **判停 = Smart Turn＋靜音保底**：靜音首次達 0.3 s 且語音量 ≥ 0.2 s 時，用本句最後 8 s 跑 Smart Turn，機率 ≥ 0.5 即定稿；否則等到靜音 1.2 s 定稿。參數比照 cmu_chat 實作與其話輪規格，不另做量測或調參（使用者決定）。Smart Turn 載入或推論失敗時，該串流停用它、只用靜音判停。
2. **Smart Turn 用 `onnx-community/smart-turn-v3-ONNX` 的 `model_int8.onnx`**，特徵以 numpy 自實作，不引入 transformers／torch（使用者決定）。
3. **語音只做與傳輸層無關的接口**（`perception.voice_session.VoiceSession`），事件格式沿用 cmu_chat；收音由前端負責，WebSocket、本機麥克風、`main.py` 語音模式等前端出現再做（使用者決定）。標點模型不搬。
4. **VA 只記錄、不判斷**：在 `judge.judge_input` 入口並行打分數，寫入 `va_*` 欄位與 `logs/prompts.md`；沒有任何節點、prompt、validator 讀它（使用者決定）。
5. **模型只放本機 `AI_models/`、不進版控、不再散布**：情緒模型的基礎模型為 GPL-3.0、來源為私有 Release；ASR 模型未標示授權。
6. **延遲 SLO 的 t0 維持「系統判定講完」**：Smart Turn 縮短的是 t0 之前的等待，不計入 2 s SLO（使用者決定）。

## 後果

- Smart Turn 對中文（臺灣華語）的準確率沒有本地驗證；冒煙測試的一段錄音中 7 個 final 都由 Smart Turn 在 0.3 s 停頓後定稿。體感不佳時可退回純靜音判停。
- VA 模型在第一次 `judge_input` 才載入（2026-12-14 本機實測 import＋載入 2.4 s，之後每句約 15 ms），與 judge LLM 並行；mock 後端沒有 LLM 等待時會直接疊加在第一輪。
- Smart Turn 每次推論本機實測約 69 ms（`intra_op_num_threads=4`；1 執行緒 175 ms），發生在 t0 之前。
- 語音模組目前沒有呼叫端；final 文字接入 graph、barge-in、echo guard、冷場等屬於之後的計畫。
- 新增依賴：numpy、sherpa-onnx／sherpa-onnx-core 1.12.40、onnxruntime 1.32.0、tokenizers 0.23.3。
