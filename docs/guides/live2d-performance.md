# 虛擬人表演黃金範本（Live2D）

給實作虛擬人 Live2D 表演層的實作者。本文件規定表演層的模組分工、資料流、五態話輪、逐幀合成、表情與微動作、嘴型與播放回報，並附參考數值與時序；第 12 節整理業界現行做法與採用路線。

- 表中數值為已在真人互動中調過的**參考預設值**，換模型或換角色個性時可調整，但結構、通道分工與守門規則不得改動。
- 參數名以 Live2D 官方範例模型 Hiyori 為準；換模型時依第 10 節重新對照。
- 表演層只負責呈現：不呼叫 LLM、不改寫回覆內容、不寫對話狀態或記憶。情緒與內容以後端對話流程為準。

## 1. 模組與資料流

| 層 | 建議命名 | 職責 |
|---|---|---|
| 後端排程器 | `AvatarRuntime` | 每條連線一個；依序呼叫話輪狀態機與 `base`／`posture`／`gaze`／`additive` 四通道及短應聲，產生 `avatar_plan`（話輪狀態與過渡時間、姿勢、呼吸、眨眼、點頭、手臂、表情、微動作、短應聲） |
| 後端話輪狀態機 | `TurnState` | 五態話輪判定與過渡時間（第 4 節） |
| 後端反應來源 | `cues` | 由文字或情緒狀態決定（表情，微動作）；參考實作為 BM25 詞庫比對，其他路線見第 12.3 節 |
| 後端等待判定 | `waiting()` | 判斷使用者是否在等後端，值改變時送內部事件 `avatar_waiting`（不送前端） |
| 前端傳輸快取 | `channel` | 驗證、去重、保存最後一份持續姿勢、通知 listener |
| 前端掛載 | `mount` | 載入 Cubism Core 與渲染器、取景、接管 SDK 更新點 |
| 前端合成器 | `AvatarMotion` | 計畫通道（generation、sequence、看門狗）、把計畫分給四通道、依序疊加後寫入模型參數 |
| 前端四通道 | `base`／`posture`／`gaze`／`additive` | 呼吸與漂移／頭身、額外姿勢、手臂／注視、眨眼、眼位補償／表情、點頭、微動作、口型 |
| 前端計畫契約 | `contract`、`kinematics`、`rig` | 計畫驗證；彈簧與曲線；模型參數對照與表情數值表 |
| 前端播放 | `playback` | 回覆朗讀與短應聲播放；提供嘴型音量；回報 `audible`／`yielding` 話輪時間點 |

流程：對話事件 → `AvatarRuntime` 排程（到期或被喚醒才出新計畫）→ WebSocket `avatar_plan` → 前端 `channel` 驗證並通知 → 角色面板呼叫 `applyPlan()` → `AvatarMotion.update()` 每幀合成 → SDK 物理運算與 pose。

後端觸發點：

| 事件 | 排程器呼叫 | 表演效果 |
|---|---|---|
| 對話 session 狀態變化 | `set_engaged` | 進行中且使用者已出聲或輸入 → 聆聽；否則掛機 |
| 使用者文字送出 | `acknowledge_text`、`react_user(final=True)` | 0.8～1.4 秒後點頭一次；觸發反應 |
| ASR partial／final | `react_user` | 觸發反應（partial 只評新增尾段） |
| 語音狀態 `speech_state` | `voice_event` | 使用者發話中改專注表情；停頓時可能出「嗯／摁摁」 |
| 回覆送出 | `acknowledge_reply` | 回覆不以「好／收到／嗯／摁」開頭時先播短應聲 |
| `reply_delivered` | `nod` | 回覆送達點頭一次 |
| 後端開始／結束處理（`avatar_waiting`） | `set_waiting` | 使用者在等且持續 350 ms → 思考；結束 → 聆聽或掛機 |
| `playback` audible | `set_speaking(True)` | 第一段音訊實際發聲 → 說話 |
| `playback` yielding | `playback_yielding` | 最後一句剩 0.4 秒 → 交棒 |
| `playback` ended | `set_speaking(False)` | 沒收到 yielding 時補進交棒；`started` 只供回音比對，不切狀態 |
| `playback` segment | `speech_segment` | 依該句原文切換表情與微動作 |
| reset／停止 | `pause`／`reset` | 清除反應與待播動作 |

## 2. 載入與掛載

- 資源：Cubism Core（`live2dcubismcore.min.js`）與模型 `*.model3.json` 由建置工具複製到靜態目錄，不入版控；渲染器（PixiJS 與 Live2D 外掛）只在掛載模組動態載入。
- 畫布：透明背景、抗鋸齒、解析度上限 2 倍。
- 取景：載入時算一次全部網格的範圍，以「網格高度 × 0.58」為半身高度決定縮放，上下留 16 px；窄高容器允許裁切兩側。`ResizeObserver` 重新取景，不累積縮放誤差；縮放畫布會清空 WebGL 緩衝，所以取景後同步 `render()`，不讓空畫布被呈現。
- 接管 SDK：停用模型自帶 motion（`motionManager.update` 回 false）、眨眼、呼吸、滑鼠注視；把自然動作更新點換成 `AvatarMotion.update`。SDK 更新順序為 motion → blink → focus → natural movements → physics → pose，所以頭髮與衣物物理、ArmA／ArmB 部件淡化仍由 SDK 處理，每個受控參數只寫一次。
- 相容修補：渲染器與 Cubism Core 版本有 render order 差異時才補；模型有 Offscreen 時不補，維持明確失敗。
- 頁面隱藏（`visibilitychange`）時停 ticker、清除一次性動作，回來的第一幀 dt 歸零，不補演。
- 載入失敗：顯示「虛擬人暫時無法載入」與重新載入按鈕，文字與語音對話不受影響。
- 狀態文字：`待機中`／`聆聽中`／`思考中`／`說話中`（交棒也顯示說話中），以 `aria-live="polite"` 呈現。

## 3. 計畫接收與守門

- 雙重驗證：前端 `channel` 與 `AvatarMotion.applyPlan` 都跑計畫驗證（與後端計畫模型同範圍、拒絕多餘欄位）；錯誤訊息不回填原始 payload。
- 世代與序號：`generation` 不符或 `sequence` 未遞增一律丟棄；連線 `ready` 時世代歸零。
- 看門狗：計畫收到超過 10 秒、或 10 秒內沒有新計畫，視為斷線。
- 快取計畫：`channel` 保存最後一份計畫但刪掉 `gaze.blink`／`additive.nod`／`additive.micro`／`backchannel`，Live2D 晚於計畫掛載時只套用姿勢與表情，不補演一次性動作（10 秒內才套用）。
- 一次只演一個：眨眼、點頭、微動作正在演時，新的同類動作不插入；頁面隱藏時不接一次性動作。
- 斷線、錯誤、重設：目標回中性、表情回 neutral、狀態回 idle；正在演的微動作照原軌跡在 350 ms 內淡出，進行中的點頭位移與速度交回彈簧，不會突然抬頭。

## 4. 五態話輪與基底

狀態判定優先序：說話中 > 交棒 > 使用者發話中（停話後 0.6 秒內）的聆聽 > 思考 > 投入對話的聆聽 > 掛機。換狀態時立即重排頭、身、注視，重設額外姿勢，手臂延後 0.3～0.6 秒跟上；交棒與掛機清除反應。

| 轉換 | 觸發 | `turn.blend_ms` |
|---|---|---|
| → 聆聽 | 投入對話、VAD `speaking`、`waiting` 結束 | 500 |
| → 思考 | `waiting` 為真持續 350 ms（期間使用者出聲就跳過） | 600 |
| → 說話 | `playback audible`；打斷誤判（0.6 秒內停話且朗讀仍在播）回說話 | 300 |
| → 交棒 | `playback yielding`，或 `ended` 補進；維持 0.8 秒 | 500 |
| 說話／思考 → 聆聽（使用者打斷） | VAD `speaking` 持續 150 ms | 200 |
| 交棒 → 聆聽／掛機 | 交棒 0.8 秒結束 | 500／1500 |
| 其他（如 stop、reset 回掛機） | — | 該狀態的 `move_ms` |

`blend_ms` 只在轉換後的 `blend_ms` 內有效，之後的計畫帶該狀態的 `move_ms`。

| 項目 | 掛機 idle | 聆聽 listening | 思考 thinking | 說話 speaking | 交棒 yielding |
|---|---|---|---|---|---|
| 頭／身幅度（正規化） | 0.72／0.60 | 0.62／0.50 | 頭固定（見頭部列）／0.50 | 0.75／0.88 | 維持進入時姿勢 |
| 換姿勢間隔 | 2.4～4.8 s | 2.0～3.6 s | 身體 2.0～3.6 s | 1.6～3.0 s | 不換 |
| 眨眼間隔 | 2.3～4.5 s | 2.6～4.8 s | 2.6～4.8 s | 2.3～4.6 s | 2.6～4.8 s |
| 呼吸幅度（週期 4.3～5.9 s） | 0.86 | 0.72 | 0.72 | 0.94 | 0.72 |
| 身體前傾基準 `body_y` | 0 | 0.30 | 0.30 | 0.10 | 0.30 |
| 主要移動時間 `move_ms` | 1800 | 1500 | 1500 | 1500 | 1500 |
| 額外姿勢間隔／幅度 | 8～14 s／0.85 | 5～9 s／0.75 | 不排 | 4～7 s／1.0 | 不排 |
| 手臂基準／變化範圍／間隔 | −0.15／0.25／5～9 s | −0.30／0.20／4～7 s | −0.30／0.20／4～7 s | −0.20／0.45／1.6～3.0 s | −0.30／0（收斂） |
| 注視 | 每 2.2～4.8 s 往八方向之一瞥 0.65～1.15 s 再回來 | 看著使用者，每 1.6～3.2 s 微小跳視 | 往側上方（x ∓0.35、y 0.35），不跳視 | 同聆聽 | 回中心，不跳視 |
| 頭部 | 隨姿勢排程 | 隨姿勢排程 | 頭 X／Y 回中、歪頭 Z ±0.3（身體換重心後 0.18～0.42 秒到） | 隨姿勢排程 | 維持進入時姿勢 |
| 表情底色 | neutral | warm；使用者發話中 attentive | thinking | warm | warm |

- 思考的側邊左右交替：每次進入思考換邊，注視與歪頭同方向。
- 交棒進入時前端讓尚未淡出的微動作開始淡出。
- 頭跟在身體換重心後 0.18～0.42 秒才動；新目標保證與舊目標有可見差距（≥ 幅度 × 0.55）。
- 額外姿勢（`gesture`）輪流不重複：轉頭（turn）、換重心（shift）、前傾（lean）、好奇歪頭（tilt），左右隨機，演完保持 1.4～2.8 秒後回中性。
- 手臂左右同向加小幅不對稱，避免鏡像。

## 5. 逐幀合成（`AvatarMotion.update`）

**彈簧**：所有連續量都用精確積分的臨界阻尼彈簧（無過衝、位置與速度連續），以 1/240 秒細分，30／60／120 Hz 結果一致；dt 上限 80 ms。

| 通道 | 彈簧速率 | 說明 |
|---|---|---|
| 頭 | 4 ÷ min(`move_ms`, `blend_ms`)(s) | 前置彈簧 ×2.5，換目標時加速度連續 |
| 身體 | 5 ÷ min(`move_ms`, `blend_ms`)(s) | 同上 |
| 注視 | max(18, 5 ÷ `blend_ms`(s)) | 眼睛先動，頭再跟上；打斷 200 ms 時加快到 25 |
| 額外姿勢、手臂 | 5 ÷ `move_ms`(s) | 前置彈簧 ×2.5 |
| 表情 | 6.5 ÷ `fade_ms`(s) | 兩級串聯，`fade_ms` 約為到達 95% 的時間 |

在彈簧結果上疊加（全部乘 `postureScale`）：

- **持續漂移**：頭、身各軸兩個互質週期的正弦（約 3.7～9.7 秒），停住時仍有可見微動。
- **頭跟身擺盪**：頭 X／Z 取身體漂移延後 0.4 秒的 40%／45%，形成鏈式擺盪，頭髮由物理接續。
- **額外姿勢**：上限頭 X 22°、Y 12°、Z 18°，身 X 8°、Y 6°、Z 7°。
- **點頭**（`nod`，後端 amount 0.12～0.18、750～1100 ms）：前端放大 5 倍（約 8～13°），身體下沉 35%，尾端小幅回彈。
- **呼吸**：`ParamBreath` 全幅、肩膀同相起伏，身體 Y 約 1.6°、頭輕點；週期與幅度在 0.8 秒內平滑換成新值。
- **手臂漂移**：左右週期不同，另加與呼吸同相 6% 的抬放。
- **注視補償**：歪頭時眼球反向補償（頭 X × 0.32、身 X × 0.08、頭 Y × 0.23），保持看著使用者。
- **眨眼**：閉合／停住／張開以 smoothstep 走完（後端約 80～105／65～90／140～185 ms）；換表情時若沒在眨眼，自動眨一次（90／60／170 ms）遮住臉部參數變化。

## 6. 表情

每組都列出全部臉部通道，未列的回中性值，任兩組之間都能平順過渡。後端預設 `fade_ms` 900；反應淡入 700 ms、結束淡出 1400 ms。

| 名稱 | 外觀 | 何時出現 |
|---|---|---|
| `neutral` | 嘴角微笑（MouthForm 0.8），眉眼中性 | 掛機、斷線 |
| `warm` | 嘴角上揚、輕笑眼、微紅臉、眉略抬 | 聆聽、說話底色；附和、說完、道謝、說明 |
| `attentive` | 嘴角半收、眉抬起 | 使用者發話中；虛擬人邀請對方說話 |
| `concerned` | 嘴角下垂、眉心上提 | 使用者不舒服、難過 |
| `soothing` | 柔和笑眼、臉紅、眉微垂 | 使用者不確定；虛擬人安慰 |
| `thinking` | 兩眉高低不一、嘴角放平 | 虛擬人提問 |
| `pleased` | 明顯笑眼、臉紅、眉抬 | 使用者開心、好轉 |

表情清單是封閉集合；新增表情時必須同時補齊全部臉部通道數值與觸發條件。

## 7. 微動作

疊加在持續動作上；有 attack／release 的用五次 smoothstep 包絡（起訖位置、速度、加速度皆為零），點頭類用 sin²。`direction` 決定左右，後端保證連續兩次左右交替。

| 名稱 | 長度（±8%） | 動作 | 觸發 |
|---|---|---|---|
| `deep_nod` | 1400 ms | 深點頭一次，身體跟 35% | 使用者說完、虛擬人道謝 |
| `double_nod` | 1500 ms | 連點兩下，第二下 85% | 使用者開心、附和 |
| `lean_in` | 2400 ms | 身體前傾、頭微低微歪 | 使用者難過、虛擬人邀請 |
| `think_tilt` | 2600 ms | 歪頭、視線往側上方 | 虛擬人提問 |
| `shrug` | 1500 ms | 聳肩（只用呼吸剩下的行程）、頭微歪 | 使用者不確定 |
| `hand_chest` | 3200 ms | 切到 ArmB，雙手收到鎖骨前、頭微低 | 使用者難受、虛擬人安慰 |
| `explain` | 3000 ms | 切到 ArmB，手舉到肩旁向外攤開、左右不等量、輕微強調起伏 | 虛擬人說明 |

- ArmB 部件切換：寫 pose 虛擬參數 `PartArmA`／`PartArmB`（顯示 B 時 A=0、B=1），SDK pose 以 0.5 秒交叉淡化；收回時提早換回 ArmA，淡出期間 ArmB 參數維持原姿勢 0.7 秒避免變形。模型缺 ArmB 參數或 `reducedMotion` 時不切換，只演頭身部分。
- 後端節流：微動作彼此至少間隔 5 秒、不與待播點頭重疊；使用者同類反應 8 秒內不重觸發、換類至少停留 2 秒；反應維持使用者 3.5 秒／虛擬人 8 秒；虛擬人朗讀中不處理使用者文字並清除使用者反應。

## 8. 嘴型與聲音（`playback`）

- 嘴型來源優先順序：串流 TTS 朗讀與短應聲 → 依 `AnalyserNode` 實際音量（約 43 ms 窗、RMS 扣 0.01 門檻、平方根曲線，上限 0.88）；音訊下載中嘴巴閉合；瀏覽器 `speechSynthesis` 備援用估算曲線；沒在播放回 null。
- 控制器再做包絡：張嘴 50 ms、閉嘴 120 ms 時間常數，小於 0.005 視為閉合。`ParamMouthForm` 由表情決定，張口只寫 `ParamMouthOpenY`。
- 說話與交棒由前端送出的 `playback` 驅動（後端回推計畫），不是由音量判斷：TTS 第一段音訊實際開始播放時回報 `audible`（下載期間不算說話，由短應聲遮住）；最後一句知道長度後，在剩 0.4 秒（`YIELD_LEAD_SECONDS`）時回報 `yielding`；`speechSynthesis` 備援在呼叫朗讀時回報 `audible`、不回報 `yielding`，交棒由 `ended` 補進。每則回覆各回報一次。
- 短應聲：計畫帶 `backchannel.clip` 時才播；虛擬人已在發聲、計畫超過 1 秒、或使用者又開口就不播、不補播。朗讀會等應聲播完才開始。播出時畫面底部中央顯示應聲字卡 1.2 秒（`aria-hidden`；絕對定位浮在畫布上，不改變版面，否則容器被擠壓會觸發重新取景）。

## 9. 減少動態

- 依 `prefers-reduced-motion`（未指定時）並即時跟隨系統設定變更；變更時 0.3 秒內漸變縮幅。
- 姿勢、漂移、點頭、微動作幅度縮為 30%，呼吸縮為 55%；注視不縮；不切換 ArmB 部件。

## 10. 寫入的模型參數

| 群組 | 參數（Hiyori） |
|---|---|
| 頭／身／眼球 | `ParamAngleX/Y/Z`（±24°／14°／16°）、`ParamBodyAngleX/Y/Z`（±8°／4°／7°）、`ParamEyeBallX/Y`（±0.8） |
| 眼、呼吸、肩、嘴 | `ParamEyeLOpen`、`ParamEyeROpen`、`ParamBreath`、`ParamShoulder`、`ParamMouthOpenY`、`ParamMouthForm` |
| 手臂 | `ParamArmLA/RA`（±10，以預設姿勢為中心）、`ParamArmLB/RB`（±10）、`PartArmA`／`PartArmB` |
| 表情 | `ParamEyeLSmile/RSmile`、`ParamCheek`、`ParamBrowLY/RY`、`ParamBrowLForm/RForm`、`ParamBrowLAngle/RAngle`、`ParamBrowLX/RX` |

所有寫入都夾在模型實際範圍內；模型缺少的參數列在診斷介面的 `missingParameters`，不建立虛擬參數。換模型時必須重新確認角度上限、表情方向與 ArmB 姿勢。

## 11. 驗收清單

| 類別 | 項目 | 通過標準 |
|---|---|---|
| 前端單元測試 | 控制器、生命週期、微動作、動作合成、掛載、話輪速率、傳輸快取、角色面板、`audible`／`yielding` 回報 | 測試全過；30／60／120 Hz 合成結果一致 |
| 後端單元測試 | 排程、話輪狀態機、短應聲、反應來源、`waiting`、WebSocket 接線 | 測試全過；第 4 節轉換表每列至少一個案例 |
| 隔離預覽頁 | 可切五態、輸入句子以使用者或虛擬人身分走真實反應來源，不需對話後端、麥克風或模型 | 人工目視每態、每表情、每微動作各一次 |
| 診斷介面 | `getDiagnostics()` 回傳狀態、目標與目前值、表情、微動作進度、ArmB、缺少參數與最後錯誤 | 換模型後 `missingParameters` 經人工確認 |
| 真人驗收 | 思考與交棒的外觀與時機、外放喇叭回音造成的打斷誤判（150 ms 門檻）、動作自然度、表情與微動作觸發時機與誤觸率（真人語速、口語、ASR 錯字）、應聲節奏、音色與回音過濾 | 由使用者判定；測試通過不等於表演自然 |

## 12. 業界做法與採用路線

查證日期 2026-12-14。

### 12.1 渲染與 SDK

| 來源 | 重點 | 採用建議 |
|---|---|---|
| [Cubism SDK for Web](https://docs.live2d.com/en/cubism-sdk-tutorials/top) 官方範例 | 官方 TypeScript Framework；有依 wav 音量做嘴型的範例 | 想脫離第三方渲染器時的基準實作 |
| PixiJS v8＋Cubism 5 渲染器：[`@naari3/pixi-live2d-display`](https://cdn.jsdelivr.net/npm/@naari3/pixi-live2d-display@1.2.5/README.md)、[`untitled-pixi-live2d-engine`](https://www.pkgstats.com/pkg:untitled-pixi-live2d-engine) | 原 `pixi-live2d-display`（guansss）停在 0.5.0-beta、PixiJS v6／v7；社群 fork 支援 PixiJS v8 與 Cubism 5 Core | 第 2 節掛載方式不變，只換渲染器；採用前必須確認維護狀態與授權 |

### 12.2 嘴型

| 路線 | 重點 | 採用建議 |
|---|---|---|
| 音量包絡（本範本第 8 節） | `AnalyserNode` RMS → `ParamMouthOpenY` | 預設；零依賴、延遲最低 |
| [Cubism MotionSync for Web](https://docs.live2d.com/en/cubism-sdk-manual/cubism-sdk-motionsync-plugin-for-web/) | 官方外掛，內建 CRI Lipsync（由 Live2D 授權、免版稅），依音訊推母音口型；需 MotionSync Core，支援 Cubism 5 R1 beta1 以上，部分頁面標示 beta；模型需在 Editor 設定 motion-sync | 模型已設定 motion-sync 且要母音口型時再導入；導入後只取代第 8 節的 `ParamMouthOpenY` 來源，話輪仍由 `playback` 回報驅動 |

### 12.3 表情與動作的驅動來源

| 路線 | 代表 | 做法 | 取捨 |
|---|---|---|---|
| 後端反應來源（本範本） | — | 後端依文字或情緒狀態決定表情與微動作，前端只演計畫 | 表演與 LLM 解耦，可節流、可測；需維護對應表 |
| LLM 行內情緒標籤 | [Open-LLM-VTuber `emotionMap`](https://docs.llmvtuber.com/en/docs/user-guide/live2d)、AITuberKit `[happy]` | 表情關鍵字自動載入 system prompt，LLM 在回覆中輸出標籤，標籤從 TTS 文字中剝除後驅動表情 | 表情與台詞同步；但標籤會佔用 prompt，且會與[角色對話提示詞規格](prompt-spec.md)「只輸出說出口的話」衝突，採用前必須先改該規格 |
| 外部驅動 | [VTube Studio Public API](https://github.com/DenchiSoft/VTubeStudio) | WebSocket（預設 `ws://localhost:8001`），需使用者在 VTube Studio 開啟 Plugin API；`InjectParameterDataRequest` 每個參數至少每秒重送一次，否則控制權交回原來源；表情用 hotkey 切換 | 適合直播與桌面；與本範本的自繪前端二擇一，不混用 |
| 完整角色平台 | [Project AIRI](https://github.com/moeru-ai/airi) | 自架 AI 伴侶平台，含語音、Live2D／VRM、眨眼、注視、待機動作 | 可參考整體架構與模組切分，不直接沿用其數值 |

採用路線：

1. 維持本範本：後端出計畫、前端合成，表情由後端反應來源決定。
2. 情緒狀態要驅動表情時，在後端反應來源加一條「情緒狀態 → 表情底色」對應，不改前端契約。
3. 改用 LLM 行內標籤或 VTube Studio 外部驅動，都會改變資料流與提示詞規格，必須先經使用者決定。
