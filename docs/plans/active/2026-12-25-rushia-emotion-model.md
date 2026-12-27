# Rushia 情緒模型：交接頁

狀態：**訓練暫停，未交付**。[聊天與語音修復](../completed/2026-12-27-rushia-project-review.md)已於 2026-12-27 結案，接著驗六欄。保留 12/25 訓練端獨立分工，接受現成 `lineM1-s0` 的準確度，不重訓。第一階段不呼叫真實 LLM。

**本頁只負責連結與交接，不重複訓練細節。** 訓練資料與訓練結果以[訓練計畫](file:///D:/cmu_emo_bert/docs/plans/active/2026-12-25-rushia-emotion-model.md)為準。現有模型接收條件見本頁 §3，執行順序依 [ADR 0008](../../decisions/0008-chat-voice-and-emotion-recovery.md)。涉及 C2、C15、C18、C19。

## 1. 三份文件

| 文件 | 內容 | 誰執行 |
|---|---|---|
| [訓練計畫](file:///D:/cmu_emo_bert/docs/plans/active/2026-12-25-rushia-emotion-model.md) | 4,000 句資料、7:3 切分、訓練、考題、匯出 | 在 `D:\cmu_emo_bert` 開的對話 |
| [情緒引擎計畫](2026-12-24-rushia-six-field-emotion.md) | 情緒累積、消退、破防、詞卡、串流 | 在本專案開的對話 |
| [專案契約 4.1](../../guides/project-contract.md) | 六欄定義，兩邊共同遵守 | 只有使用者能決定修改 |

## 2. 分開執行

| 順序 | 訓練端（`D:\cmu_emo_bert`） | 情緒引擎（本專案） |
|---|---|---|
| 目前 | 暫停，不要求匯出 | 修復計畫已於 2026-12-27 結案，可進下一列 |
| P4 通過後可並行 | 匯出 `lineM1-s0` | 六欄步驟 1、4，步驟 0 文件已同步 |
| 交會點 | 交付 ONNX | 步驟 2，依第 3 節接收 |
| 交付後 | 維持暫停 | 步驟 3、5，使用者確認後才進第二階段 |

以下交接指令只在 P4 通過、開始六欄工作後使用。

- 訓練端：`把 models/rushia/experiments/lineM1-s0 匯出成 ONNX fp32 與 INT8，放到 models/rushia/onnx/，附 tokenizer 與 manifest.json（來源、檔案雜湊、只看本句的輸入格式、六欄順序、20 句對照樣本與 INT8 輸出），鍵名依 langgraph_test 交接頁第 3.1 節。用驗證集比較，六欄的相關各自下降要小於 0.01。不重訓、不看測試集、不動 VA 模型檔。`
- 情緒引擎：`讀 docs/plans/active/2026-12-24-rushia-six-field-emotion.md，做第一階段步驟 1（修復計畫已結案），不需要等模型。`

兩邊都不得修改對方的 repo。需要對方改動時，停下告訴使用者。

## 3. 接收模型

1. 確認匯出一致：六欄的相關各自下降 < 0.01（情緒引擎計畫 V3）。訓練計畫的準確度門檻不作為接收條件（使用者 2026-12-27 決定）。
2. 把 `D:\cmu_emo_bert\models\rushia\onnx\` 的 INT8、tokenizer、`manifest.json` 複製到 `AI_models/rushia_emotion/`（不進版控）。
3. 核對 `manifest.json`：來源是 `lineM1-s0`、檔案雜湊、輸入格式、六欄順序。
4. 跑情緒引擎計畫的 V4：20 句對照樣本的輸出差 < 1e-3。
5. 用該計畫附錄的長劇本產生觸發總表，給使用者看（H1）。

任何一步不符就退回訓練端，不在本專案修改模型。

### 3.1 `manifest.json` 的鍵

`perception.rushia_appraisal` 載入時核對前四列，不符就不使用模型，該輪只做時間消退。

| 鍵 | 內容 |
|---|---|
| `source` | `"lineM1-s0"` |
| `fields` | 六欄名稱，順序同契約 4.1 |
| `model_file`、`tokenizer_file` | 同資料夾內的檔名：INT8 ONNX 與 `tokenizer.json` |
| `sha256` | `{檔名: 完整小寫 sha256}`，至少含上面兩個檔 |
| `input` | 說明用：第一段固定空字串、第二段為本句、最長 256 token |
| `samples` | 20 筆 `{"text": 本句, "output": [六個 INT8 原始輸出]}` |
| `metrics` | 說明用：FP32 與 INT8 在驗證集 280 句的六欄相關（V3） |

模型輸入名稱為 `input_ids`、`token_type_ids`、`attention_mask`；只有一個輸出，形狀 `(1, 6)`，未裁切。

## 4. 會影響兩邊的變更

| 變更 | 要同步的地方 |
|---|---|
| 六欄增刪或改變意義 | 契約 4.1、新 ADR、重新標註與訓練、情緒引擎參數表 |
| 輸入格式（目前只看本句） | 訓練計畫 1.2、情緒引擎計畫 1.4 |
| 輸出範圍或順序 | 訓練計畫 1.2、情緒引擎計畫 1.2 與 1.4 |

## 5. 等使用者處理

- P4 通過後再通知訓練端匯出 `lineM1-s0`（第 2 節有可以直接貼的指示）。
- 之後要不要改善模型，依失敗檢討第 6、7 節再決定；擬考題與確認強度門檻一併順延。

## 6. 交付結果

尚未交付。第一輪訓練（2026-12-25）未達標：換成沒看過的情境時，四種情緒的相關為 0.53～0.61，門檻為 0.65～0.75；鬥嘴約三成被誤判成生氣或難過。原因與後續選項見[失敗檢討](file:///D:/cmu_emo_bert/docs/plans/active/2026-12-25-rushia-failure-review.md)。
