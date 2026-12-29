# AI VT 3.0.0 工程參考包

本包只供參考，對應[原始規格](../../completed/AI_VT_v3.0/AI_VT_v3.0_原始規格.md)。交付範圍見 [v3.0 結案計畫](../../completed/AI_VT_v3.0/AI_VT_v3.0.md)。Python 3.11+，無第三方套件。於解壓目錄執行以下指令。Windows 亦可用 py -3.12 代替 python。

~~~sh
python -m unittest -v
~~~

## 最小事件回放

~~~python
from core import Session
s = Session()
assert s.step("1", 0, "SWITCH", activity="park") == "START"
assert s.step("2", 10, "VAD") == "LISTEN"
assert s.step("3", 520, "BID", kind="CLAIM", key="point7", stable=True,
              drive=.95, relevance=1, timing=.7) == "CLAIM"
assert s.step("4", 1420, "TICK") == "YIELD"
assert s.phase == "walking"
~~~

## 整合時的輸入

- 每輪以新的 Session 起始，step(eid, t, op, **payload) 中 eid 為會話內唯一字串、t 為自 0 起算的單調毫秒。時間相同的事件由上游先排序。音訊回呼以 oid 指定輸出 ID，ANSWER 為 eid，CUT、CLAIM 和 SOCIAL 為 key，RETAIN 沿用先前 ID。
- VAD 只送語音段起點，GAP 保留話權，BACKCHANNEL 僅在確認附和時使用。BARGE 為確定讓話，SETTLED 為新話輪確認。明確停止永遠優先。呼叫 BID 前先檢查場景、來源、重疊、內容目的及穩定性。傳入的 drive、relevance、timing 已由上游計算。
- SOCIAL 需帶 move、key、allowed、token、expires、relevance、novelty、fit、cost。token 在生成前用 s.token("speech","scene","policy","privacy") 產生。接觸回呼用 s.token("scene","contact")。外部工作一律先比對 session_id。同步測試可省略部分 token，非同步整合不可省略。
- 角色主動輸出只在第一幀已可提交時呼叫。若宿主沒有硬截止或可靠停止能力，先設 s.assertive=False 並停用 BID。TICK 只檢查狀態，請在 deadline、碰撞上限、接觸及暫停截止時主動排入。NO_CUT 會切 listen 並關閉強勢。經使用者明確重啟後在會話單寫入者設 s.assertive=True，再發 MODE(chat)。
- jobs.connect() 預設使用記憶體。以檔案路徑建立新庫前請確認目標。claim 使用唯一 owner；prepare 的 gate 回呼必須同步、無網路，並驗證 tracking.grant_ok 及其他四閘門。範例未提供真實傳送器。test_v3.py 的固定授權僅供測試。
- 此包無外部服務連線。資料表與交易只示範本機新庫。請依原始規格 §8、§11 補齊外送、復原、版本柵欄與介面。測試範圍以 test_v3.py 為準。
