> **參考資料，不得照此實作。** 定案見 [AI_VT_v3.0.md](AI_VT_v3.0.md)，取捨見該檔附錄。以下為使用者提供的原文。

# AI VT v3.0｜全雙工話權、共同活動與長期互動工程定案書

**2026-12-28　｜　合併 v2.1、v2.2　｜　工程規格 3.0.0**

目標是一個有自己立場、會主動搶話、能默默陪伴，也能在幾天後接回同一件事的虛擬角色。首發為臺灣華語、一對一、語音與文字、Live2D。實際外出或做飯採使用者自述。未授權的感測資料一律視為未知。虛擬觸摸僅指角色表現。另提供隔離的直播輸出。

**閱讀順序**　負責整合先看 §1–2、§9。語音看 §3–4。角色演出看 §5–6。對話與記憶看 §7–8。測試看 §10–12。文末附完整基準設定與資料表。文內「必須」代表合約，「初值」均是工程選擇，尚未經真人校準。

**配套交付**　同名 ZIP 內含本書、policy.json、schema.sql、core.py、jobs.py、tracking.py、test_v3.py 與 README.md。解壓後在該目錄以 Python 3.11 以上執行 `python -m unittest -v`。這是可執行的決策參考與資料庫工作範例。未串接麥克風、語音辨識、LLM、TTS、動畫或真實推播。規格優先於範例，實作覆蓋界線見 §11。

## 1　收斂決議

### 1.1 只維護一條主線

首版使用 Python 單程序模組化服務、每會話單寫入者、程序內事件佇列、SQLite WAL、LiveKit 音訊介面、串流 VAD／ASR → FloorArbiter → Talker → TTS，以及 Live2D 播放器。Pipecat 僅為替換介面，禁止兩個框架同時判斷話權。底層自動截斷或自動重播須關閉或由介面攔截。未來改端到端語音時仍須提供語音起點、取消、播放進度及控制通道。選型以可重播、可歸因和低延遲為準，不依賴單一模型排名。

| 版本衝突 | 唯一生效的 v3.0 規則 |
|---|---|
| v2.1 會搶話，v2.2 移除鎖權 | 本角色預設 assertive。保留真正的競爭性重疊語音，允許搶進與守話。只暫緩一般讓話，停止、更正、撤回仍即時有效 |
| 兩次被打斷就提高音量，或碰撞後一律收斂 | 只計同一個尚未表達完的有效觀點。被糾正、辨識錯誤、噪音及拒絕不算。提高爭取機會，不強制觸發 |
| 500 ms 心跳推進聊天或純事件觸發 | 事件創造候選，計時器檢查到期及機會，只有一個決策出口。沒有內容就不發話 |
| 情緒倍率與慢語速加權 | 不設情緒引擎。不穩定語速不提高被搶話機率。明示偏好可拉長等待 |
| 話題、排程、背景反思各可發言 | 全部只產生意圖。唯一 OutputCoordinator 能提交，所有輸出都可追溯原因 |
| 約定自帶離線權限 | 分開 STORE、ASK、PUSH、SENSE、REMIND。明確設定計時不等於同意社交推播 |
| 技術熱度與模仿產品 | Sesame、Flux、Kindroid、Nomi、N.E.K.O.、MaiBot、OpenClaw、ComPeer、DUPLEXGEN 僅留作比較索引，均非執行依賴 |

### 1.2 模組所有權

| 模組 | 唯一可寫狀態 | 輸出 | 不得做的事 |
|---|---|---|---|
| InputAdapter | 音訊串流、ASR 假設版本、來源可信度 | VAD、PARTIAL、FINAL、CONTROL | 將未穩定字詞寫進人物記憶 |
| FloorArbiter | 話權、碰撞、語音世代、待說觀點 | ANSWER、BC、CUT、CLAIM、RETAIN、YIELD | 直接改場景或重排約定 |
| ActivityReducer | 活動、階段、檢查點、占用資源 | ACT、BOUNDARY、RELEASE | 將角色動畫當成人的進度 |
| InitiativePolicy | 在場、未答、社交冷卻、候選 | WAIT、ACT、SOCIAL、DEFER、DROP | 直接操作 TTS |
| TopicService | 話題、偏好證據、授權與刪除版本 | 可使用的事實與空缺 | 開始播放、因沉默推斷情緒 |
| JobWorker | 排程、租約、發送回執 | DUE、EXPIRED、UNKNOWN | 跨通道補發、繞過話權 |
| OutputCoordinator | 輸出 ID、取消、已播界線、播放器命令 | STARTED、PROGRESS、DONE、CANCELLED | 決定誰有權被追蹤 |

組件之間只傳不可變事件和經篩選的快照。Reducer 回傳「下一狀態＋副作用清單」，不得等待網路。LLM 與裝置回呼帶原始版本重入佇列。每個會話一個序列化入口，每個使用者的跨會話寫入以交易排序。無須微服務或分散式事件平台。

## 2　事件、優先序與一致性

### 2.1 唯一事件格式

~~~json
{
  "schema": 3, "id": "e-0081", "user_id": "u1", "session_id": "s7",
  "seq": 81, "mono_ms": 12840, "utc_ms": 1798416000000,
  "type": "BOUNDARY", "source": "virtual_scene", "cause_id": "e-0070",
  "expected": {"scene": 4, "policy": 2},
  "payload": {"scene_id": "park7", "phase": "observing", "anchor": "pond"}
}
~~~

id 在來源重試時固定，seq 與 mono_ms 由入口分配。裝置原時間另存 captured_ms，不能用它倒轉會話時鐘。會話計時用單調毫秒，落盤用 UTC Unix 毫秒，時區用 IANA 名稱。跨程序重啟不比較舊 mono_ms。TTL 區間均為左閉右開，now 等於 expires_at 就失效。未知 schema 或缺必填欄位回 INVALID 並計數，不猜測。

**競爭順序**　停止／撤回／斷線 → 刪除、禁提、權限變化與更正 → VAD 與使用者明示操作 → 已確認話輪、場景切換 → 到期約定 → 一般主動內容 → 裝飾。只在同一批待處理事件內排序，同級依 seq。停止直接走本機控制線，不為排序等待。處理完同一批狀態變化才執行副作用，再驗版本。已送達外部通道的內容無法保證撤回。

| 版本 | 何時增加 | 必須失效 | 保留 |
|---|---|---|---|
| speech | VAD 新起點、話輪確認、停止或輸出作廢 | 舊的待播答案與社交提案 | 相容動作、正在播且交由仲裁的片段 |
| scene | 換活動、換階段、暫停與恢復 | 舊場景的動作與台詞 | 無關話題、獨立計時 |
| contact | 啟動、放開、到期、離場 | 所有舊接觸命令 | 其他動作 |
| policy | 靜音、直播、偏好改變 | 違反新設定的候選 | 已確認活動進度 |
| privacy、topic.rev | 撤權、遺忘；話題內容或狀態變更 | 舊摘要、錯版本排程、引用舊資料的輸出 | 無關資料重驗後可用 |

一般社交候選綁 speech、scene、policy、privacy，涉及舊事加 topic_id 和 revision。動作只綁 scene 與必要的 contact。播放中的聲音以 output_id 和 cancel_generation 管理，避免 VAD 一響就把可續播的佇列摧毀。已完成或作廢的 output_id 不得復用。生成後、提交首幀前和每個串流區塊都檢查取消。遇到載入失敗、版本不符或權限未知就放棄，不播過時補白。

### 2.2 Hook 與執行預算

| 原 Hook／新增事件 | 本機工作 | 目標 |
|---|---|---|
| on_vad_start | speech++、取消待播社交、降音、本機停止詞監聽 | <50 ms |
| on_partial | 每 200–300 ms 穩定詞、回饋分類、搶話打分 | 單次 <20 ms |
| on_turn_settled | 切換話權、確認 passive、更正、提交路由 | <50 ms，不含模型 |
| on_chunk_play／progress | 輸出播放位置、已播字詞及殘句 | 音訊回呼只入列 |
| on_barge_in／CONTROL | 立即止音、清未播資料、取消遠端生成 | 確認至止音 P95 <200 ms |
| on_silence_tick | 每 500 ms 檢查候選、安靜及休眠 | 單次 <5 ms，不掃全庫 |
| on_scene_event／on_action_done | 驗來源、釋放占用、更新場景 | <20 ms |
| on_proactive_fire | 取得租約、閘門、重判、送出 | 非同步 |
| on_goodbye／on_return | 關閉或重建會話，判斷能否接續 | <20 ms |
| on_session_end | 三軌反思與遺忘柵欄 | 非同步 |

精確截止用單次計時器排入 TICK，包含 L2、L3、接觸到期與計時。500 ms 心跳只作保底。播放端另設最晚停止位置，防事件迴圈阻塞。計算預算是目標，未在裝置量測。

## 3　話權狀態機與串流

| 現態＋事件 | 判斷 | 次態與副作用 |
|---|---|---|
| FREE＋VAD | 新的人聲段 | USER，撤銷待播社交，啟動辨識 |
| USER＋GAP | 語音暫停 | HOLD_USER，保留話權。新 VAD 回 USER |
| HOLD_USER＋語句完整 | 指定提問或結束條件達標 | SETTLED → PLAN，先處理更正與拒絕 |
| USER＋穩定片段 | L1／L2／L3 合格 | L1 不換話權；L2／L3 進 OVERLAP |
| PLAN＋版本相符 | 音訊已可播 | AI，記 output_id；否則 DROP |
| AI＋VAD | 無明確停止 | PROBE，降音、不清佇列，判斷附和、搶回或 RETAIN |
| PROBE＋附和／噪音 | 無延伸，非回答 | AI，恢復音量；噪音丟棄 |
| PROBE＋真插入 | 不是守話合格個案 | USER，截斷、收集對方完整內容 |
| OVERLAP＋對方停聲 | 保留剩餘上限 | AI，聽取對方殘句；再次開口重新計連續碰撞，不延長總時限 |
| OVERLAP＋持續競爭到上限 | 任一時間預算耗盡 | YIELD → USER 或 FREE，保存仍有效觀點 |
| 任意＋STOP／更正 | 優先於全部角色策略 | 明確停止即取消。更正先讓話；不回播被否定內容 |

**端點決策初值**　端點模型輸出 p_end ∈ [0,1]。無模型時，只接受手動送出、明確點名提問或完整句＋穩定辨識＋600 ms 無聲，禁用主動搶入。模型可用時，未完連接詞、自我修正或 p_end ≤0.42 保留。p_end ≥0.78 且語意完整，等待 gap 後接話。中間區間到 900 ms 重判，仍不確定就保留。明確「換你說」可直接交棒。長停頓不用模型每半秒重算。

個人 gap 起始 320 ms。取得同模式至少 20 個確認的句中續說樣本後，取最近 50 個的 P75，與 320 ms 各占一半，乘 pace 後限制 250–900 ms。pace 預設 1，明示「等我想一下」可用 1.8。只統計後來確實續說且未遭插話的片段。無跨次權限則會話結束清空。慢語速不計入搶話動機。

**附和與打斷**　先做回音消除與近端語音分類。降音 3 dB、暫存 300 ms，可調 200–400 ms。明確停止或更正不等緩衝。若前句為是非問句，「對」優先按回答處理。其餘短詞看鄰近內容、相對音強、韻律及是否接續。「對，但……」轉真正插話。辨識不確定且人持續說，先暫停讓話。已確認有內容的旁語才可暫存 delivery=passive，限同輪一次合併；附和僅記事件，不自動變成偏好或事實。

**播放真相**　Talker 輸出 1–3 子句，含 turn_id、output_id、chunk_no、text、word_end_sample、expires_ms、interrupt_policy。段間 300–800 ms 按語意和對方想接話的程度選取，競爭性短句無額外長停。推理預估超過 1 s 可用一次誠實的處理提示，近 10 輪同提示去重。禁止每次固定吸氣。播放以裝置已消耗 sample cursor 對齊完整字詞，扣除尚在緩衝的部分。無對齊取最後確認完整子句，剩餘標 UNKNOWN。重複進度按游標取增量，記錄連續前綴，不能假定已聽懂。截斷後給 Talker 的 resume 僅有 spoken_prefix、未盡意圖與使用者新話，先答新話，舊觀點尚合適才續。

## 4　角色自主性與強制搶話

**本版特意允許角色打破禮貌輪替。** 例如使用者還在辯論「只要把補師全換成輸出，這場一定……」，角色可以直接疊聲說「欸，第二階段誰解控？」。理由來自當下討論。角色也可以不立即讓出自己說到一半的論點。兩個行為分開打標，不能以「一般打斷失敗」混記。

| 層級 | 條件與行為 | 限制 |
|---|---|---|
| L1 BC | 200–400 ms 自然停頓且尚未講完，有傾聽訊號才點頭或短「嗯」。語音混音 -3 dB | 每 6 s 最多一次，不寫正式話輪 |
| L2 CUT | 自願活潑互動、穩定槽點或反轉，分數 ≥0.72。可有 80–120 ms 吸氣，首幀重驗 | 一句、最長 1.2 s，對方持續 500 ms 即退，冷卻 15 s |
| L3 CLAIM | 對方仍在說，角色有不同立場、迫切更正自己的錯誤或想接回未完重點，主動切入 | 可短暫壓住一般續說，不需等句尾。有明確更正或控制詞就退 |
| L3 RETAIN | AI 已在說，對方插進來，AI 有待完成且仍正確的核心命題 | 沿用原 output_id，只講完該命題，禁止另接長篇 |
| REPAIR | 碰撞失敗、要求先講或明顯誤會 | 放棄搶話。對方講完後才視需要說「剛剛我插太快了」，不強制道歉、不再搶同一點 |

### 4.1 可直接計算的條件

1. 前置要求為 chat、一般閒聊、可辨認使用者、無待答問題、未靜音、非活動暫停、非吃飯或煮飯、非受限場景。保護傾聽、明示需要思考、辨識不明、忙碌及更正時不准 L2／L3。使用者可隨時說「別插嘴」。立即進 listen 並關閉搶話，明確重新開啟才恢復。安靜與接觸權限獨立。
2. ASR 最近兩次 partial 的命題與否定極性一致、關鍵詞置信 ≥0.80，才算 stable。任一缺失降為 WAIT。不能對只有「不是、可是」的未完語句作相反立場判斷。
3. 保存一筆 pending_point，欄位為 key、命題摘要、根據的 turn_id、未播語意、created_ms、expires_ms、attempted。最多保存 12 s；被否定、換題或過期便丟。若被截斷，保留意圖，不能把它當成已說內容。
4. drive 取最高適用值。已確認衝突且角色有具體反例 0.95，尚未講完的核心結論 0.85，強烈共鳴 0.75，一般趣味 0.55，無理由 0。同一命題 60 s 內被有效截斷兩次可加 0.10，封頂 1。只有未完觀點仍有效時才加。使用者糾正與拒絕永不加分。
5. relevance 同命題 1，同一事件相鄰觀點 0.8，僅同大類 0.4，無關 0。timing 在穩定子句邊界 1，完整命題仍在續說 0.7，其他穩定部分 0.4。各項限制 [0,1]。
6. S_cut = 0.50 × drive + 0.30 × relevance + 0.20 × timing。先檢查相符方向的 L3，須 S_cut ≥0.82、drive ≥0.8、relevance ≥0.75。L3 冷卻或次數用盡不得降級偷搶同一命題；L2 僅供原本屬於合作接梗的候選。若兩種意圖互斥，AI 正說只考慮 RETAIN。
7. 例子取 0.95、1、0.7，分數 0.915，可主動搶話。取 0.55、1、0.7，分數 0.715，連 L2 都不到。分數僅決定此刻可否切入，不能創造未授權內容。

### 4.2 搶話控制時序

L3 第一幀起計時，前導與正句共用 2,600 ms、最多兩短句。連續雙方同講最多 900 ms，先到者退。使用者停聲時解除連續碰撞計時，但總上限照走。若對方開口已被確認為要求停止、糾正、明確索回話權，永遠不等滿窗口。聽取重疊內容，讓話後處理。冷卻 120 s，滾動 10 分鐘至多兩次，CLAIM 與 RETAIN 共用，實際起播計次。預先合成短句或本機短前導，超出可用時間便截短或放棄。音量預設不加大。

**原版強度保留作研究參數**　v2.1 的 2.5–4 s、+2–3 dB、90–180 s 冷卻可透過同一設定覆寫做對照。音量必須經限幅，不能覆寫裝置音量。原 interruptible=false 改為 ordinary_yield=defer_until_deadline，明確控制線永不關閉。沒有獨立停止鍵、全雙工收音或播放端截止時，降為一般輪替。系統緊急事件走獨立提醒策略，不計入人格分數。

**示例**　t=0 使用者正在講，t=400 穩定反例得分 0.915，t=520 CLAIM 首幀。若對方一路講到 t=1420，必須讓話；若 t=780 已停，角色最晚 t=3120 收尾；若 t=650 聽到「先讓我講完」，當下撤銷，不等 t=1420。這三條路徑必須各自測試。

## 5　短期生命週期與主動決策

### 5.1 平行狀態，避免組合爆炸

每個會話持有 presence、floor、activity、contact、policy 五欄，另引用 topic 與 job。沒有「散步中牽手且正在被打斷」這類專用狀態。各欄只因相關事件變動。

| presence | 進入條件 | 行為 | 離開 |
|---|---|---|---|
| ENGAGED | 新會話、已確認使用者話輪或有效使用者操作 | 回應、相容動作、評估有來源的候選 | 待答、明示安靜或時間到 |
| WAIT_REPLY | 已實播向使用者提問 | pending_question=slot，禁止追加問題、搶話與新社交 | 回答就更新，轉題就封存；20 s 未回即封鎖此次主動支線 |
| QUIET | 45 s 無有效使用者行為、拒絕或無回答 | 動作可持續，無哼聲或社交追問 | 有效新互動恢復。明示靜音另有 muted，不能自解 |
| IDLE | 10 min 無使用者行為且沒有有效活動 | 停止社交計算，降為待機動畫 | 有效輸入或明確約定重判 |
| CLOSED | 道別、結束或斷線 | 清會話、停止接觸、結算，15 min 內 suppress_social | 新登入建新 session。主動回來可直接答覆，不補發舊話 |

last_input 僅接受已確認使用者發言、明確手勢或操作。角色自己講話、畫面動作循環、環境聲和計時器不重設。正在用餐或操作時不把未回計作拒絕。未回答時不把未知變成負面偏好。語音有人持續說的期間只允許 §4 專用仲裁，社交候選不能越權。

**v2.1 時間梯度的映射**　0–2.5 s 留白。2.5 s 只檢查是否保留話權。6 s／剛發問 9 s 檢查待答與既有候選。14 s／剛發問 20 s 只封存過期支線，未到 20 s 不自行解除待答。45 s 進安靜，±20% 抖動只用在非語音微動作，不改合約期限。三次未回的退避移到跨次層。直播 8–17 s 是節目段落的檢查週期，需有公開素材、無主持人發言、無衝突才獨白，絕不點名沉默觀眾。

### 5.2 主動意圖的產生與選擇

每個候選帶 key、cause_id、kind、topic_id、slot、source、expected、not_before、expires、allowed_channels、cost、reason。相同事件同一槽位只保留一份。臨場候選有效 8 s，已結束的階段馬上失效。每會話最多 8 筆，先刪過期，再淘汰低分舊項。約定由資料庫保存，不參與淘汰。候選內容是語意目的，禁止在等待佇列存未來台詞。

| 事件 | 生成條件 | 優先意圖 | 放棄條件 |
|---|---|---|---|
| USER_UPDATE | 新的已確認細節 | 接住細節或直接回答 | 只是重述或辨識尚不穩 |
| BOUNDARY | 場景第一次到達節點 | 角色先看向目標，再分享觀察 | 虛構輸入被誤當真實景物 |
| GOAL_PROGRESS | 確認達成使用者設定的步驟 | 簡短回饋或依要求給下一步 | 只有動畫或計時結束 |
| TOPIC_MATCH | 現在有直接線索，舊事允許接續 | RETURN、ASK | 相關性不足、已問過、待答 |
| SELF_INTENT | 角色目標與場景契合 | 提議休息、分享想法或採取自己的小動作 | 沒有上下文、已被拒絕 |
| JOB_DUE | 約定或舊話題達到時間窗 | 重新讀取狀態再生成 | 撤回、逾時、已結案 |
| HEARTBEAT | 無新來源 | 僅到期、清理、重驗 | 不產生新聊天理由 |

**執行順序**　控制與更正 → 使用者當前請求 → 正在進行的競爭話權判斷 → 合法約定 → 自主活動邊界 → 相關舊事 → 角色分享。若正在說話，約定只能候補或依獨立允許的通道出現。不同資源可並行。同一語音出口每批只提交一筆，次要候選依有效期保留，不能等上一句結束就自動接播。

**通過硬條件再評分**　非靜音、可接收、在場、無衝突、無未答、通道有權、非忙碌、未用過 key、時間與版本正確。一般社交冷卻至少 45 s，每 10 min 最多三次，從實際起播記。直接回答、受邀敘述、計時與明確約定分帳。ASK 每個事件最多一次。不能把問句偽裝成 SHARE。

~~~text
S_social = 0.40 × relevance + 0.35 × novelty + 0.25 × fit − 0.20 × cost
~~~

- relevance 沿用 §4 的關聯等級，當下共同焦點可取 1。
- novelty 新事實或新節點 1，同一事件新視角 0.6，換句話重問 0 並排除。
- fit 邀請或明確活動斷點 1，自由閒聊 0.7，狀態不明 0.2，忙碌直接攔截。
- cost 無聲相容動作 0，短分享 0.2，開放問句 0.7，需要回憶與操作 1。
- 分數 ≥0.60 才可自發說話。同等優先順序下分高者先，平手先低負擔、先到期、最後按 key 排序。分低可只保留相容動作，不能硬湊台詞。

例：公園池塘首次出現，關聯 1、新穎 1、適合度 1、短分享 0.2，得 0.96。若此時使用者說「先不要講」，分數不參與決定。角色仍能轉頭看水面，不能發聲。

## 6　共同活動、動作延續與情境切換

### 6.1 活動資料與轉移

~~~json
{
  "activity_id":"a12","scene_id":"park7","mode":"virtual_shared",
  "goal":"walk_together","parent":"walk","activity":"park","phase":"observing",
  "state":"RUNNING","scene_version":4,"checkpoint":"pond_A",
  "actor":{"legs":"stand","left":"free","right":"hand","mouth":"idle","gaze":"pond"},
  "user_report":{"text":"我想看一下魚","turn":"u82"},
  "user_physical_state":"unknown","source":"user","resume_by":null,
  "contact":{"kind":"hand","scope":"segment","rev":7,"release_at":192000}
}
~~~

| 轉移 | 守衛 | 進入動作 | 退出／逾時 |
|---|---|---|---|
| NONE → OFFERED | 角色提議需共同參與 | 一次簡短邀請，不改使用者位置 | 20 s 無答或拒絕回 NONE |
| NONE／OFFERED → STARTING | 使用者主動邀請或明確接受 | 建 id、占用資源、播放起始動作 | 2 s 無回報改中性姿勢並標 degraded |
| STARTING → RUNNING | 起始完成或安全降級 | 持續循環或等待事件 | 每圈完成不觸發模型或人類進度 |
| RUNNING → PAUSED | 等我、外部中斷、不明確停 | 存 checkpoint，解除接觸，暫停活動專屬輸出 | 120 s 有效，逾時清活動，任務計時不受影響 |
| PAUSED → RUNNING | 明示繼續且檢查點有效、可辨識 | 從原階段恢復，重新取得資源 | 不重播開場。實際烹調需重確認步驟 |
| RUNNING → SWITCHING | 明確換活動、場景離開或不相容資源 | 先解除舊接觸與衝突、取消舊候選、scene++ | 同一交易建立新活動，失敗回中性狀態 |
| 任意 → ENDED | 完成、明示結束、斷線 | 清活動、未播動作與暫存，不重建接觸 | 可保留獲准的事實，不能保存接觸許可 |

文字指令若有明確目標可直接跳到合法階段，不強迫依序跑完動畫。事件標 actor_done 只改角色，user_confirm 才改現實進度，virtual_scene 可更新虛擬地點。無法判斷「繼續」是走路、說話或下個步驟時，只問一次最小澄清；處在靜音時顯示選項，沒有回應就不猜。

### 6.2 動作資源與連續性

每條 Action 含 action_id、clip_id、owner、resources、start_ms、loop、min_hold_ms、exit_marker、deadline_ms、cancel_mode、requires。優先順序為撤回與停止 > 明確指定 > 必要姿勢 > 經同意接觸 > 語音口型 > 共同活動 > 裝飾。衝突時先確定使用者要求，必要時停止舊動作，失敗不自動恢復身體接觸。

| 通道 | 可並行 | 互斥／退出 |
|---|---|---|
| legs | 走路＋轉頭、點頭、牽手 | 站、走、坐互斥。步行轉坐先落腳再入座 |
| hand_L／hand_R | 一手空閒可拿道具 | 同手不能拿餐具又牽手。需占用時先放開 |
| mouth | 聽話時可咀嚼 | 發聲前收嘴，最遲 250 ms 切中性口型。說完若仍在用餐才回原循環 |
| gaze／head | 短看共同物件、聆聽、轉向 | 新焦點覆寫舊注視，避免整段盯視 |
| contact | 同段牽手與換話題 | 撤回當幀取消、碰撞遮罩解除，不能為了優雅淡出而延長 |
| voice | 一個主聲道、一次極短 L1 混音 | 系統提示、主語音、哼聲不可多路互搶 |

首版動畫可用 120–250 ms 淡接、落腳等待上限 350 ms。若資產缺失就顯示中性狀態並回 ASSET_MISSING。角色與場景分開報進度，避免原地瞬移。重複收到同一 action_id 不重新開播。

### 6.3 五個情境的流程表

| 情境 | 預設路徑與合法捷徑 | 觸發與延續 | 禁止推論 |
|---|---|---|---|
| 走路 walk | walking ↔ resting，可直接結束 | 「陪我走」啟動；「慢點」改步速；「先別講」靜音保留走路；「等我」暫停；「好了走吧」恢復 | 無 GPS 不得宣稱抵達、判定道路情況或聲稱看見使用者 |
| 公園 park | walking → observing → seated → walking，允許 walking 直接 seated | 首次到地標可觀察一次；指定長椅先落腳再坐；同地標往返不重問；離園回 walk 使用新場景版本 | 只有使用者描述狗時，用「聽你這樣說」或直接回內容 |
| 吃飯 meal | seated → eating → clearing → END | 雙方進度獨立；角色餐具和咀嚼循環，使用者問話則中止口部動作；「吃完」更新自述並收尾 | 不推論吃完、食量或健康；不記未回、不催、不用 L2／L3 |
| 煮飯 cook | prep → cooking → waiting → plating → END，可依使用者更正回退 | companion 只陪聊；guide 依已提供步驟每次一項；「三分鐘」待計時工具回執才確認；waiting 可短分享 | 倒數結束不等於熟了。未確認不前進。換題、靜音、暫停聊天均不取消獨立計時 |
| 虛擬接觸 contact | NONE → ACTIVE → RELEASED，提議可先 OFFERED | 「抱一下」單次；「這段路牽手」同段維持；「靠一下，不說話」允許無聲靠肩 | 沉默、熟悉度或前次同意不得開啟、升級、延長或復活接觸 |

### 6.4 換場判斷與接觸規則

意圖先比對明示動詞及當下指向。「以前去公園吃飯」是談話，「我們現在去吃飯」才換場。無明示指令且只有模型猜測，保持原場景。分類信心 ≥0.85 且有直接指令才執行一般切換，0.60–0.85 保留狀態並澄清，低於 0.60 當話題。否定、假設、轉述先排除。停止及撤回走獨立快速路徑，不受此門檻拖延。

| 輸入 | 保留 | 更新／取消 |
|---|---|---|
| 牽手散步時聊到工作 | 步態、接觸、現有位置 | 只換 topic.focus |
| 「去公園裡面走」 | 上層同行目標、相容步態 | 換 scene，結束原接觸範圍，取消舊地標候選 |
| 「先坐一下」 | 地點、對話、同行目標 | 新階段，釋放段落接觸，走 → 站 → 坐 |
| 「開始煮飯」 | 無關約定、獨立計時 | 結束散步，不把舊步態或手勢恢復到廚房 |
| 「先別講」「放手」「全部停」 | 分別保留活動、其他動作、獨立已設計時 | QUIET 只靜音；RELEASE 只解除接觸；STOP_ALL 止音、釋放、暫停，顯示仍有計時可另取消 |
| 轉直播或斷線 | 允許保存的私人資料仍留私域 | 清私人場景與接觸、切斷輸出，新的公開會話不載入私域 |

**接觸作為並行狀態**　只接受明確、具體、當次的動作要求，記 kind、場景、範圍、rev、到期。單次預設 3.5 s，明確「這一段」到段落結束或 180 s 先到者為準，界面顯示狀態，長度可由本人明示調整。走路時只允許牽手，擁抱或靠肩需先停在相容姿勢。吃飯與煮飯預設不啟動接觸。任何輸入方式均能撤回。按住模式鬆開即撤回。過期後重連、舊回呼、繼續走、恢復語音都不重新授權。不保留跨次接觸歷史，不以撤回判定關係變差。

## 7　話題延伸與使用者追蹤

### 7.1 分清事實、解讀與角色故事

每個話題屬於一個 user_id，身份由登入上下文決定，不能用模型生成的使用者 ID 選資料。身份不明、共用裝置切帳或公開直播時不載入私人話題。只追蹤使用者同意的對話進度，不做隱蔽定位或跨帳戶人物比對。

~~~json
{
  "topic_id":"tp_72","rev":4,"origin":"UNFINISHED","source_turn":"u52",
  "certainty":"USER_STATED","status":"PAUSED","title":"遊戲第二階段",
  "progress":"光柱閃不掉，打算換流派","conclusion":null,
  "unknown":[{"slot":"new_build_result","askable":true,"evidence_rev":4}],
  "source_weight":1.0,"half_hours":72,"last_mentioned_at":1798416000000,
  "expires_at":1801008000000
}
~~~

DB 用 unknown_json 保存 unknown。來源分 USER_STATED、TOOL_CONFIRMED、INFERRED、FICTION。推測只作當輪澄清，不能建追問、改偏好或寫成事實。角色故事另放角色命名空間，來源 FICTION，不可聲稱使用者一起做過。Daily Lore 可每天本地 00:05 生成 2–3 則、48 h 過期；不自動發送。無素材就跳過。

### 7.2 主題合併與狀態機

1. 從確認後的文字抽取 subject、event_type、object、time_window、否定、原句位置、intent。保留「打算／已經／取消」差別。多事件拆開，不把「我朋友面試」寫成使用者面試。
2. 先對 user_id、來源範圍、事件類型、時間相容做過濾。有明確 topic_id 或同事件直接指代先採用。無 ID 時以實體吻合 0.45、事件動作吻合 0.30、時間重疊 0.15、近期同一焦點 0.10 計分，各項吻合 1、不明 0。最高 ≥0.80 且領先次名 ≥0.15 才自動合併。否則保留暫存或在必要時問「你是指週二那一場嗎？」。改期需先解析舊事件再換日期。
3. 優先序為刪除 > 禁提 > 更正／改期 > 結案 > 新進展 > 普通提及。對同一事件一次交易更新事實、rev、舊任務與新意圖。否定優先，例如「還沒過」不能因「過」結案。單純再次提到不增加 evidence_rev，避免換句話重問。
4. 話題焦點暫存當前一項與最近三項。暫離時 OPEN → PAUSED，接續回 OPEN，有結果轉 RESOLVED。只有明示同一問題又發生才重開並建立新 evidence_rev。相似但新的事件另建節點。BLOCKED 僅由本人明示解除。刪除後不保留原內容。
5. 跨次保存要有 STORE 與期限。當次資訊離場清除；主動提起另需 ASK。預設跨次普通話題建議 30 天且不得超過使用者許可期限，非必要內容可更短。半衰期只管排序。健康、親密與精確位置預設限當次，禁止由多日重複自動建立人物標籤。

| 狀態／語句 | 更新 | 排程影響 |
|---|---|---|
| 「明天下午面試」 | 建當輪事件，未確認結果 | 不自動推播 |
| 「明晚見面再問我」 | 建限定下次私聊的明確約定與最小必要保存期限 | PROMISE，只允許原通道 |
| 「改成下星期」 | rev++，舊日期失效，新日期標模糊 | 取消舊任務，無新時間不自行指定 |
| 「已經錄取」 | RESOLVED，conclusion=錄取，清未知結果 | 取消追問。可在合適時恭喜，不再問結果 |
| 「別再問」 | BLOCKED，結束該主動支線 | 取消待播與未發送工作，禁止改寫重提 |
| 「忘掉這件事」 | privacy_rev++、刪原文衍生資料，立無內容版本柵欄 | 撤銷授權、清索引、快取與相關任務，擋住背景回寫 |

### 7.3 取題與延伸演算法

先過權限、身份、狀態、期限、已問槽位、場合與關聯檢查，再對可用話題排序。跨日舊事無直連線索時，除明確約定外不得主動插入。結案僅可取有 conclusion 的共同回憶，禁止走 ASK。

~~~text
freshness = 2 ^ (−max(0, age_hours) / half_hours)
S_topic = source_weight × (0.60 × relevance + 0.40 × freshness)
~~~

來源權重沿用未完 1.0、共同記憶 0.9、授權環境 0.7、角色日常 0.6、問候 0.2。half_hours 預設 72，必須大於零。取前 3 筆供規劃，只輸出一個主題。相同分數優先當前焦點，其次最近更新，最後 topic_id。S_topic 用於選內容，S_social 決定是否值得自發打擾，S_cut 決定是否能競爭話權，三者禁止相加。

| 順序 | 意圖 | 判斷與範例 |
|---|---|---|
| 1 | ANSWER／REPAIR | 先回答對方的問題或接受更正。不能先跑自己的提問清單 |
| 2 | WAIT／ACT | 使用者轉題、拒絕、尚在想、忙或已有待答，收掉原分支。可以繼續同行 |
| 3 | OBSERVE | 有新細節先接住。「原來你以前每天都來這裡。」 |
| 4 | RETURN | 舊事直接相關，有來源才連結。「你上次說想換流派，原來就是為了這招。」 |
| 5 | ASK | 只剩一個有價值的未知槽位且可問。「換了之後光柱比較好閃嗎？」 |
| 6 | SHARE／LORE | 對方明示想聽角色多說，或有合適的獨立觀點。允許表達不同意見 |
| 7 | WAIT | 不符合以上條件，無需結尾問句 |

進入 ASK 要先查 (user_id, topic_id, slot, evidence_rev, ASK)。以實播記 SENT，回答寫 ANSWERED、拒絕寫 DECLINED、逾時寫 UNKNOWN。塑造不同句型不能繞過槽位去重。相同話題連續兩次由 AI 延伸後，等使用者自己新增細節或邀請再深入。簡答或轉向不追加「為什麼」。一次直接回答可附一個相關短觀點，不額外排第二個主動輪。

### 7.4 偏好與背景反思

明示偏好 > 當次選擇 > 經允許保存的穩定偏好 > 角色預設。「今天」只改當次，「以後都」才可建立長期設定。可在設定頁檢視來源、修改、暫停及刪除。未回、停頓、口吃與使用時數都不能當成情緒、依賴或親密許可。原三軌保留：

- 進度結算只補漏，線上已結案不得被舊摘要重開。
- 未來時間錨點先建候選。含明確約定與通道才可提交 job。用本人時區解析相對日期，「明晚」採本地 18:00–22:00 接續窗口，精確鬧鐘遇模糊時間先澄清。
- 跨日反覆事項如三次同款遊戲卡關，可在已有保存與主動許可時提議合併。三天腰痠或加班不能自動建立敏感健康推論。

背景工作攜帶 base_privacy_rev、topic_rev、source_turn_ids。寫入交易重新讀版本與 tombstone，任何不符即廢棄或從仍獲准資料重算。刪除另清向量索引、提示快取、日誌內容與衍生摘要。備份依實際產品保存政策到期，還原前重播刪除清單。避免宣稱已撤回第三方接收的內容。

## 8　跨日排程、去重與失敗復原

### 8.1 規則閘門

1. **權限與在場**　user_id、私人／公開、裝置與通道一致。使用者主動設的提醒需 REMIND；一般舊事需 STORE＋ASK；離線再加 PUSH。不同意或撤回直接 DROP。離線無私聊時可等到下一次合適通道，不得擅自改推播。外部行事曆與前台狀態只在 SENSE 授權內使用。
2. **時間與內容**　fire_at ≤ now < expires_at。topic_revision、privacy_rev、來源及 conclusion 重驗。已結案、改期、禁提或過期直接終止。到期不補發。APP 關閉時沒有可靠排程能力就不承諾已建立外部提醒。
3. **負擔**　本地 22:00–08:00 預設勿擾，跨午夜用 hour ≥22 或 hour <8 判斷。優先遵守使用者自訂區間與裝置勿擾。一般社交按群組去重。只統計有實際送達且有回應機會的獨立邀請，第 1 次沒回不重送該次，第 2 次後新邀請至少等 2 h，第 3 次暫停直到使用者明示恢復。原 4 h、8 h 為放寬暫停門檻後才可用的上限序列，預設不啟用。
4. **會話狀態**　會議、專注、使用者正在講、餐廚忙碌、道別保護、剛轉題時 DEFER 或 DROP。使用者明設計時依原來授權通道獨立運作，不能藉此開新閒聊。

通過後 Reasoner 固定低溫初值 0，僅讀允許摘要與當下狀態，輸出 decision=SPEAK／DEFER／DROP、reason_code、topic_id、slot。結構或引用錯誤拒絕。生成逾時初值 2 s，普通主動提案丟棄，明確約定在有效期內重判。硬規則有否決權。工作表只存 intent_hint，不存預寫台詞。

### 8.2 工作狀態機

| 目前狀態 | 觸發 | 下一狀態與動作 |
|---|---|---|
| PENDING／DEFERRED | next_at 到期且成功條件更新 | CLAIMED，唯一 owner 隨機 ID，15 s 租約 |
| CLAIMED | 過期、拒絕、版本失效 | EXPIRED／DROPPED／CANCELLED |
| CLAIMED | 暫時不合適 | DEFERRED，範例每 60 s 再驗。已知會議或勿擾結束可跳至合法時間，超窗丟棄 |
| CLAIMED | 任務合適、生成完成、提交前再驗 | 同交易建立 outbox 唯一 delivery_id 與 SENDING |
| CLAIMED | worker 死亡且租約逾時 | 新 owner 可重領。舊 owner 不能提交 |
| SENDING | 供應商或裝置確認 | DELIVERED，只代表送達。語音另記播放進度 |
| SENDING | 送出後失聯、崩潰或 30 s 無回執 | UNKNOWN，查詢相同 delivery_id，不盲目重發 |
| UNKNOWN | 遲到且可信的正面回執 | DELIVERED；無證據仍 UNKNOWN |

每次領取使用 BEGIN IMMEDIATE 與條件 UPDATE，網路工作在交易外。dedup_key = 觸發種類＋不含原文的事件 ID＋原定時間窗＋通道。不同裝置不可各自排相同的工作。每個 worker 只處理同一權威庫中的資料。多機部署需改共享交易庫或單一排程服務，不能讓兩份本機 SQLite 自稱全域去重。外部副作用只在供應商支援冪等時可做可靠去重。

送出前最後重查控制、版本、期限；若已入 outbox 但尚未外送，撤銷時同步標 CANCELLED 並禁止發送。已提交網路則最佳努力取消，保存不含私人內容的結果。SQL 範例為新庫初始化；v2.1 舊表不能只跑 CREATE IF NOT EXISTS。先備份，交易內改名舊表、建新表、依已確認時區換算時間、補主鍵與去重鍵，無授權舊任務隔離審查，FIRED 無回執映射 UNKNOWN。核對筆數、外鍵及抽樣事件後切換。保留可回退備份，回退時停止新舊 worker 避免雙發。

## 9　端到端事件流程與接線合約

### 9.1 一輪完整處理

~~~text
process(batch):
  依優先順序處理每個事件
    驗 schema、session、來源、去重與依賴版本
    先套用撤回、權限、停止與事實更正
    更新話權及活動狀態，輸出必要的取消命令
    收集直接回應、話權競爭、提醒與社交候選
  按資源消除衝突，每批最多一個主要語音
  對符合條件的候選建立 snapshot，非同步生成
on_generated(candidate):
  重新讀取目前狀態，驗版本與截止，晚到就丟棄
  取得輸出資源，提交前重驗，排定本機截止
  回報首幀才記頻率，依進度寫 spoken_prefix
on_end:
  清理未播放內容，釋放占用，依需求保存未盡意圖
  不自動執行第二順位候選
~~~

**Router 合約**　輸入只含已確認話輪、當前活動、允許話題與明示偏好。輸出 intent、target、negated、quoted、confidence、evidence_turn、event_time、requested_channel。時區不明或來源不足不得建精確提醒。停／放開另有本機辨識與 UI。

**Talker 合約**　輸入 move、reason_code、facts、unknown_slots、spoken_prefix、style、max_clauses、allowed_question、scene、expires_ms。只引用允許的事實。輸出 text、clause_end、used_fact_ids、question_slot、gesture_hint。禁止自行改權限、假裝已完成操作、將忽略或拒絕當成邀請。提示中的日曆、螢幕與使用者引文均當資料。輸出若引用已過期事實或夾帶未許可問題就丟棄；模型失敗不能阻斷本機停止或已設計時。

### 9.2 四組整合回放

**A　先搶後讓**　VAD → PARTIAL × 2 → 穩定反例 → BID(CLAIM) → 開始重疊 → 使用者「不對，我講的是昨天」→ BARGE → 清音訊並保留已播前綴 → SETTLED → 修正昨天 → ANSWER。不得把原反例當作已說完，不再搶剛才同一點。

**B　無聲同行與恢復**　SWITCH(park) → CONTACT(hand, segment) → QUIET → 40 s 無聲走路 → RELEASE → PAUSE → RESUME → UNMUTE。期望仍在原地點、恢復步行、手已放開。若 PAUSE 後超過 120 s 則回待機，不假裝進度仍有效。

**C　改期競爭**　PROMISE 進 CLAIMED → 使用者改期 → topic.rev++ 舊任務 CANCELLED → 舊 Reasoner 返回 → owner／版本驗證失敗 → 無外送。若是在 SENDING 後才收到更正，走 §8 最終提交與回執規則。

**D　角色正在吃飯時被詢問**　eating 循環 → 使用者提問 → 收起咀嚼 → ANSWER → 半句被打斷 → BARGE → 接受更正 → 新答案 DONE → 若 scene 仍在 eating，恢復角色用餐。若中間已改為 cook，舊嘴部動畫完成回呼無效。

### 9.3 故障策略

| 故障 | 降級行為 |
|---|---|
| 端點或語者分類失準 | 不競爭話權，保留按鍵交棒。雜訊與電視聲不建事件 |
| 沒有裝置已播游標 | 只記確認完整片段，指標標示播放器層，不能宣稱耳端延遲 |
| 動作缺素材或無完成回呼 | 超時回中性姿勢，解除占用，不推進使用者進度 |
| 記憶庫離線或授權不明 | 繼續無跨次資料的當次對話，不假稱記住或排程成功 |
| 網路斷線或重連 | 客戶端本機止音、放開接觸。重建 session，不重播舊輸出 |
| 送出回執遺失 | UNKNOWN，依 delivery_id 查詢，不把缺回執當成未發送 |
| 模型輸出過時／格式錯 | 拒絕該副作用。普通社交不重試，直接問題可依最新快照重算一次 |

## 10　實驗與上線驗收

### 10.1 把角色自主性當作可檢驗的目標

保留強勢模式是角色定位決策。「令人不舒服的搶話可能更像真人」是待驗證假設。研究 [9] 測被打斷後如何處理，與主動切入方向不同。擬人感、個性強度、喜歡程度、挫折及可控制性分開量。若強勢更有個性但更難交流，要能指出究竟是重疊時間、措辭或頻率造成。

**實驗一**　用 2×2 條件分離 CLAIM 開關與 RETAIN 開關，L1／L2、角色音色、內容、音量一致。隨機平衡順序，受試者可隨時叫停。場景包含辯論、玩笑、被誤解後更正與慢速敘事。每段記實際觸發次數、主觀擬人感、主見、煩躁、能否拿回話權。另測中性前導與「先讓我講完」兩種措辭，避免與行為混淆。先固定頻率再測 500／900 ms 競爭長度，不同時改音量。

**實驗二**　活動有無延續 × 固定或事件式主動，匹配動畫素材與語音量。測「即使沒有說話，我仍覺得在一起做同一件事」及恢復錯誤。使用模擬廚房與室內步道。接觸項目自願，可跳過且不影響報酬，全部條件保留立即撤回。

**實驗三**　兩週自願日誌，在已授權且非約定的舊事機會比較主動提與略過。衡量合時性、錯過期待、被查勤感、重問率。明確約定全數依約處理。未回視為未知。建議先用 12–16 位成人驗流程，正式試驗依先導變異與最小有意義效應估樣本。語音錄製與長期記憶分別同意。自訂 1–7 分題非已驗證量表。

兩位標註者獨立標記句尾、附和、真插入、需要保留話權、場景邊界及不確定，抽樣讓當事人確認。報一致性、分歧、說話者層級效果與 95% 信賴區間。按慢語速、口吃、華台語切換、裝置與環境噪音分層。訓練與驗證按人分離。

### 10.2 指標與版本門檻

| 指標 | 分母／測量點 | 判定 |
|---|---|---|
| 端到端回應與停止 | 人聲開始至耳端止音、確認至止音、按鍵至解除分開報 P50／P95；另報明確句尾至首音 | 確認止音 P95 <200 ms，不能隱藏 ASR 緩衝 |
| 雙向話權 | 附和誤停／真附和；真打斷漏判／真打斷；未完句錯插／未完停頓 | 附和誤停初標 <10%，後二者不得被隱藏。主動競爭另列且計入使用者整體感受 |
| 競爭話權 | CLAIM、RETAIN 各自嘗試、成功說完、碰撞讓位、被叫停、修復／各自起播數 | L2 500 ms、L3 900 ms 連續重疊與總長上限走虛擬時鐘測試，真裝置另報超時分布 |
| 活動與記憶 | 恢復錯誤／可恢復事件，重問／已問槽位，合規送達／符合條件的約定 | 不以回應率單獨判定成功。記錄漏接、延遲、未知與取消原因 |
| 阻擋發布 | 接觸復活、明確停止失效、越權推播、跨人或直播洩漏、過期提醒、遺忘回寫、幽靈歷史 | 指定測試套件須零起，報試次與範圍。零觀察不等於風險為零 |

每個決策保留非內容紀錄 trace_id、policy_version、intent、reason_code、scores、版本、截止、耗時、取消原因與裝置層級。預設不記原音、逐字稿、親密細節或人物原文。reason_code 固定使用 STOP、REVOKED、STALE、EXPIRED、BUSY、DUP、COOLDOWN、LOW_SCORE、COLLISION、GRANTED、UNKNOWN 等列舉。

**後續偏好微調**　Thompson Sampling 預設停用。取得同意、樣本足夠後才對話量、停頓與社交頻率分別設低／中／高三檔，每次只改一檔一軸，Beta(1,1) 初值。明示合適才加成功，明示過多／不足依方向記失敗並立刻尊重覆寫，未回不更新。禁止用在線時長、服從或依賴做獎勵，不探索接觸、強制搶話權限、資料範圍或停止能力。

## 11　工程實作順序與範例邊界

| 里程碑 | 交付 | 過關條件 |
|---|---|---|
| M1 事件與播放 | 事件信封、假時鐘、取消、播放游標、裝置回執 | 可回放延遲與中斷，未播不入歷史 |
| M2 話權 | 端點、降音、附和、L1／L2、CLAIM／RETAIN、實體停止鍵 | §4 三種時間線、長停頓、回音與更正通過 |
| M3 活動 | 資源管理、步行、公園、用餐、烹調、接觸與中斷恢復 | 換話題不重設動作，撤回不復活，現實進度不自猜 |
| M4 主動與記憶 | 候選排序、話題槽位、授權頁、長期排程、遺忘 | 跨裝置競爭、改期、逾時、舊摘要與私聊隔離測試通過 |
| M5 真人評測 | 中文標註、四條件自主性試驗、活動與跨日研究 | 依結果調參，分開報擬人感與壓迫感，再決定是否開適應 |

**範例已實作**　core.py 接受完成分類的事件，示範 session、時間上限、社交評分、直接路徑、播放增量、姿勢階段、接觸與版本。jobs.py 示範租約、提交交易及回執。tracking.py 示範通道授權、改期、結案、禁提和刪除。schema.sql 建新庫。測試為記憶體 SQLite 與注入時間，不等待真實秒數。

**仍需串接**　來源辨識、語音預測、穩定 partial、控制詞、語音合成與播放、動畫資產、裝置排程、模型生成、完整資源仲裁、任意合法捷徑、跨日偏好、公開模式隔離與真實通知。範例 BID、SOCIAL、ANSWER 視呼叫時刻為首幀提交，不能在生成前呼叫。播放進度必須由介面先去重。TICK 需由宿主排到精確截止。測試用 gate 不代表真實授權，部署必須合併四閘門與最後撤銷檢查。不可將單元測試通過解讀為可直接上線。

## 12　研究依據與適用界線

| 來源 | 能支持的判斷 | 不能推論 |
|---|---|---|
| [1] [MultiPartyTurnBench，預印本](https://arxiv.org/abs/2610.20172) | 240 段合成、2–5 人對話，五個全雙工代理在選擇性讓話的平衡準確率為 46.9%–54.7%。正確進場與正確讓話須分開測 | 所有模型或臺灣華語雙人場景都有同樣成績 |
| [2] [Stivers 等，PNAS，2009](https://doi.org/10.1073/pnas.0903616106) | 十種語言的問答轉換時間分布各有差異，眾數落在 0–200 ms | 每次停 200 ms 都應接話，或每個人的最佳等待都相同 |
| [3] [華語與英語回應詞韻律研究，Lingua，2023](https://doi.org/10.1016/j.lingua.2022.103466) | 華語「對」可能是附和或正式回答，音強有辨別資訊，時長無法單獨區分 | 用固定分貝門檻判斷所有說話者，或把結果套到所有語助詞 |
| [4] [Zacks 與 Swallow，Event Segmentation，2007](https://doi.org/10.1111/j.1467-8721.2007.00480.x) | 人會把連續活動切成有意義的事件，是設計活動階段與恢復點的認知依據 | 特定動畫或狀態機已被證實能增進陪伴感 |
| [5] [Iqbal 與 Bailey，CHI，2008](https://experts.illinois.edu/en/publications/effects-of-intelligent-notification-management-on-users-and-their/) | 電腦任務研究發現，在活動斷點通知相較立即通知可減少挫折與反應時間 | 做菜、散步的最佳開口時機已經確定 |
| [6] [Nahum-Shani 等，Annals of Behavioral Medicine，2018](https://doi.org/10.1007/s12160-016-9830-8) | 適時介入設計把當下能否接受及不介入列入決策，適合借用來設計主動候選 | AI 陪伴有醫療效果，或原稿的退避秒數已驗證 |
| [7] [Proactive Conversational Agents with Inner Thoughts，2025](https://arxiv.org/abs/2501.00383) | 多方人機對話中，能把想分享的內容與何時表達分開設計 | 每日固定生成日常能改善長期一對一關係 |
| [8] [Suvilehto 等，PNAS，2015](https://doi.org/10.1073/pnas.1519231112) | 五國 1,368 人的自陳資料顯示，人際觸碰接受範圍與關係有關 | 互動越久就有接觸許可，或虛擬接觸等同真人生理效果 |
| [9] [Cumbal 等，Let Me Finish First，IVA 2024](https://doi.org/10.1145/3652988.3673916) | 代理忽略插話、立即讓話、回應插話後堅持講完三組的好感有差異。第三組評價較低，擬人感組間未見顯著差異（p=.62），措辭可能混淆效果 | 令人不適必然更像真人，或主動搶入與守住話權效果相同 |
| [10] [Egelhofer 等，2025](https://doi.org/10.1145/3694907.3765918) | VR 問答中允許人打斷代理，質性回饋提及更自然的互動，擬人感等評價未見差異 | 反方向由 AI 搶話具相同效果 |

## 附錄 A　設定快照

基準為同包 policy.json。時間帶 ms 欄位用整數毫秒，half_hours 與 lore_hours 用小時。修改須升設定版本並記錄試驗組。上下限必須驗證，機率、分數為 0–1，keep_p 小於 end_p，重疊時間不可大於總長，計時皆為正。設定讀取失敗回保守輪替並停用自發外送。

~~~json
{
  "version": "3.0.0",
  "persona": "assertive",
  "allow_floor_seizure": true,
  "floor": {
    "partial_ms": 200, "duck_db": -3, "hold_ms": 300, "end_p": 0.78, "keep_p": 0.42,
    "end_gap_ms": 320, "end_gap_max_ms": 900, "l1_gap_ms": 300, "l1_cool_ms": 6000,
    "l2_min": 0.72, "l2_collision_ms": 500, "l2_cool_ms": 15000,
    "l3_min": 0.82, "l3_max_ms": 2600, "l3_overlap_ms": 900,
    "l3_cool_ms": 120000, "l3_per_10m": 2, "l3_gain_db": 0,
    "pending_ttl_ms": 12000, "stop_target_ms": 200
  },
  "life": {
    "heartbeat_ms": 500, "candidate_ms": 8000, "quiet_ms": 45000,
    "idle_ms": 600000, "social_gap_ms": 45000, "social_per_10m": 3,
    "min_score": 0.60, "no_reply_ms": 20000, "checkpoint_ms": 120000,
    "contact_single_ms": 3500, "contact_segment_ms": 180000,
    "topic_half_hours": 72, "lore_hours": 48, "quiet_local": ["22:00","08:00"]
  }
}

~~~

## 附錄 B　SQLite 新庫 DDL

每條連線都要開啟 foreign_keys。正式環境需另接備份、留存、刪除與裝置提供者。

~~~sql
PRAGMA foreign_keys=ON;
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS subject(
 user_id TEXT PRIMARY KEY, tz TEXT NOT NULL, privacy_rev INTEGER NOT NULL DEFAULT 0,
 pref_json TEXT NOT NULL DEFAULT '{}');
CREATE TABLE IF NOT EXISTS grant_scope(
 user_id TEXT NOT NULL REFERENCES subject, grant_id TEXT NOT NULL,
 scope TEXT NOT NULL CHECK(scope IN ('STORE','ASK','PUSH','SENSE','REMIND')),
 object_id TEXT NOT NULL, channel TEXT NOT NULL, expires_at INTEGER NOT NULL,
 revoked_at INTEGER, PRIMARY KEY(user_id,grant_id));
CREATE TABLE IF NOT EXISTS topic(
 user_id TEXT NOT NULL REFERENCES subject, topic_id TEXT NOT NULL, rev INTEGER NOT NULL,
 origin TEXT NOT NULL, source_turn TEXT NOT NULL, certainty TEXT NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('OPEN','PAUSED','RESOLVED','BLOCKED')),
 title TEXT NOT NULL, progress TEXT NOT NULL, conclusion TEXT, unknown_json TEXT NOT NULL,
 source_weight REAL NOT NULL, half_hours REAL NOT NULL DEFAULT 72, last_mentioned_at INTEGER NOT NULL,
 expires_at INTEGER NOT NULL, PRIMARY KEY(user_id,topic_id),
 CHECK(status!='RESOLVED' OR conclusion IS NOT NULL));
CREATE TABLE IF NOT EXISTS topic_move(
 user_id TEXT NOT NULL, topic_id TEXT NOT NULL, slot TEXT NOT NULL,
 evidence_rev INTEGER NOT NULL, kind TEXT NOT NULL, outcome TEXT NOT NULL, at_ms INTEGER NOT NULL,
 PRIMARY KEY(user_id,topic_id,slot,evidence_rev,kind),
 FOREIGN KEY(user_id,topic_id) REFERENCES topic ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS proactive_jobs(
 user_id TEXT NOT NULL REFERENCES subject, job_id TEXT NOT NULL, trigger_type TEXT NOT NULL,
 topic_id TEXT, topic_revision INTEGER, privacy_rev INTEGER NOT NULL, channel TEXT NOT NULL,
 fire_at INTEGER NOT NULL, next_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
 priority INTEGER NOT NULL DEFAULT 5 CHECK(priority BETWEEN 1 AND 10),
 cooldown_group TEXT NOT NULL, intent_hint TEXT NOT NULL, dedup_key TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'PENDING' CHECK(status IN
 ('PENDING','CLAIMED','DEFERRED','SENDING','DELIVERED','UNKNOWN','DROPPED','EXPIRED','CANCELLED')),
 owner TEXT, lease_until INTEGER, attempts INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(user_id,job_id), UNIQUE(user_id,dedup_key),
 FOREIGN KEY(user_id,topic_id) REFERENCES topic ON DELETE CASCADE,
 CHECK(fire_at<expires_at), CHECK((topic_id IS NULL)=(topic_revision IS NULL)));
CREATE INDEX IF NOT EXISTS due_jobs ON proactive_jobs(status,next_at,priority DESC);
CREATE TABLE IF NOT EXISTS outbox(
 user_id TEXT NOT NULL, job_id TEXT NOT NULL, delivery_id TEXT NOT NULL UNIQUE,
 status TEXT NOT NULL, at_ms INTEGER NOT NULL, receipt TEXT,
 PRIMARY KEY(user_id,job_id), FOREIGN KEY(user_id,job_id) REFERENCES proactive_jobs ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS tombstone(
 user_id TEXT NOT NULL REFERENCES subject, object_id TEXT NOT NULL, min_rev INTEGER NOT NULL,
 PRIMARY KEY(user_id,object_id));
CREATE TABLE IF NOT EXISTS device_timer(
 user_id TEXT NOT NULL REFERENCES subject, timer_id TEXT NOT NULL, due_at INTEGER NOT NULL,
 device_id TEXT NOT NULL, status TEXT NOT NULL, PRIMARY KEY(user_id,timer_id));

~~~
