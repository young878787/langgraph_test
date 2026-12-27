# 0003 語音情緒（emotion2vec）與 ASR 並行記錄

- 狀態：採用（第 3、4 條被 [0008](0008-chat-voice-and-emotion-recovery.md) 修改）
- 日期：2026-12-15
- 來源：使用者 2026-12-15 的決定（用途比照 VA、用獨立事件、之後再接 graph、授權僅自用學習不另處理）

## 背景

- [0002](0002-voice-perception-and-va.md) 的 VA 只看文字；語氣、哭腔、生氣等聲音線索沒有任何來源。
- [emotion2vec/emotion2vec_plus_base](https://huggingface.co/emotion2vec/emotion2vec_plus_base)（約 90M 參數、9 類：angry、disgusted、fearful、happy、neutral、other、sad、surprised、unknown）官方只有 PyTorch `model.pt`，要 torch＋FunASR 才能跑；專案的感知模組都只用 onnxruntime＋numpy。
- 2026-12-15 本機實測（i5-10400F）：
  - 自行匯出的 fp32 ONNX（含波形正規化、mean pooling、分類頭）與 FunASR 推論在 20 段音訊（0.5～20 s）上機率最大差 1e-5、top-1 全同。
  - 動態 INT8 不可用：整體量化 2/20 段 top-1 翻轉且慢 4～5 倍（CNN 特徵抽取變成 `ConvInteger`）；只量化 MatMul（per-channel）9/20 翻轉。
  - fp32、`intra_op_num_threads=4`：1 s 73 ms、2 s 110 ms、4 s 253 ms、8 s 635 ms。
  - 以真實錄音（19.8 s、7～8 句）按真實時間餵 `VoiceSession`：定稿後 147～257 ms 收到情緒事件（第一句含模型載入與雜湊約 1.9 s）；ASR 定稿文字與不跑情緒時完全相同，`StreamingSpeech` 每 100 ms 音訊塊平均 12.4 → 12.3 ms。情緒推論連續不停跑的壓力情境下 ASR 平均 20.8 ms、p95 68 ms。

## 決定

1. **用 fp32 ONNX，不用 INT8**：`AI_models/emotion2vec_plus_base/onnx/emotion2vec_plus_base.fp32.onnx`（sha256 `9f9c87338e40…`），輸入 16 kHz mono float32 波形 `[1, samples]`，輸出 `logits [1, 9]`、`embedding [1, 768]`；softmax 在 `perception.speech_emotion` 做。
2. **輸入是每個 final 的最後 ≤8 s 音訊**：沿用 `StreamingSpeech.turn_audio`（含 pre-roll 與定稿前的靜音），延遲上限約 650 ms。`unsubmitted`（60 s 上限、斷線）不評分。
3. **與 ASR 並行、不延後 final**：`VoiceSession` 把音訊丟給單一 `speech-emotion` 背景執行緒，final 立即回傳；結果以獨立事件 `{"type": "speech_emotion", "utterance_id", "top", "scores", "model_sha", "error"}` 在之後的 `feed_pcm16` 送出，`stop_capture("off")` 會等完剩下的結果，`"disconnect"` 丟棄。失敗時 `top`／`scores`／`model_sha` 為空、`error` 有訊息，收音不受影響。
4. **只記錄、不判斷**（比照 VA）：沒有任何節點、prompt、validator 讀它；接入 graph 屬之後的計畫。
5. **匯出工具不進專案**：torch／FunASR 只在獨立環境用一次；匯出腳本放在本機 `AI_models/emotion2vec_plus_base/export_onnx.py`（`scripts/` 已達程式檔數上限），原始檔在同目錄 `source/`（`model.pt` sha256 與 HF LFS 一致，Defender 掃描無威脅）。模型授權為 FunASR model license，僅自用學習、不進版控、不再散布。

## 後果

- 對臺灣華語的情緒準確度沒有本地驗證（沒有標註資料）；1 s 以下的短句多半是 `other`。
- 模型在第一個 final 才於背景載入（約 373 MB），常駐記憶體未量測。
- 情緒事件比 final 晚到，前端或之後的 graph 接線要用 `utterance_id` 對應。
- 不新增 requirements 依賴。
