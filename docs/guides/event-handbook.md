# 事件手冊

事件依觸發來源分類。共用 id、name、at（UTC 秒）、turn_id、cause_id、data。對話優先，追蹤事項本身不是事件。增刪改名須同步本表、程式與測試，已刪名稱不得重用。語音列為 P6 契約，目前只測狀態，不含播放。

Discord 沿用下表。Gateway 首次就緒及重連完成才發 user_returned，斷線發 user_left。本人新文字、`!reset` 及斷線先讓未送主動工作失效。到期事件與網路重試分開，429 不重發到期事件。一般回覆用最後回執時間計短沉默，部分送達或不明只發一次 reply_failed。主動回執才計次。指令和提示不進角色歷史。驗證見 [test_bot.py](../../scripts/discord/test_bot.py) 及 [test_delivery.py](../../scripts/discord/test_delivery.py)。

到期前 10 秒先備好主動台詞，備台詞本身不是事件。`life.silence_due`、`life.promise_due`、`life.contact_due`、`life.track_due` 都在到期確認時才發生；被使用者作廢的台詞不產生事件，只留決策紀錄。

| 名稱 | 時機與來源 | 作用 | 不得 | data | scripts/runtime 測試 |
|---|---|---|---|---|---|
| dialogue.user_started | 語音 speaking | 暫停、作廢未送出發話 | 由文字產生 | 無 | test_events.py |
| dialogue.user_paused | 語音 waiting | 繼續等 | 當作講完 | 無 | test_events.py |
| dialogue.user_said | 鍵盤、本人 DM 或語音 final | 作廢未送出發話、回覆、重算沉默 | 打斷文字 | text | test_loop.py |
| dialogue.reply_delivered | 回覆 ok | 寫歷史，回應使用者時立刻在背景編排 | 主動發話後再編排 | text, proactive | test_silence.py |
| dialogue.reply_interrupted | 語音確認打斷 | 只留已播部分 | 重講 | text | test_events.py |
| dialogue.reply_failed | 回覆 partial 或 failed | 只留已送部分 | 寫入錯誤 | text, proactive | test_loop.py |
| dialogue.user_left | 離開或斷線 | 暫停開口，安排保留 | 挽留 | 無 | test_loop.py |
| dialogue.user_returned | 啟動或重連 | 重算到期，逾期的拍跳過 | 補發過期的拍 | 無 | test_contact.py |
| life.silence_due | 情境線的下一拍到期 | 沿著情境說一句，step 是第幾拍，最多 3；最後一拍結算後短線結束 | 編排失敗、選擇安靜、對方很忙、要求安靜或等承諾時說話；補上對話沒有的細節 | step | test_silence.py, test_line.py |
| life.promise_due | 她自己說好的時間到了 | 回來接話，送出前先記下，說完短線結束 | 重說、睡覺時說、補說 15 分鐘前的 | 無 | test_line.py |
| life.contact_due | 情境線結束後，長間隔計時到期 | 主動聯絡 | 睡覺時備台詞或開口 | 無 | test_contact.py |
| life.track_due | 事項已可問 | 提供素材 | 單獨發話或重問 | 無 | test_tracking.py |
| life.scene_changed | 情境計時到期 | 換自己的活動 | 編造共同經歷 | 無 | test_silence.py |
| life.sleep_started | 本地作息入睡 | 停發話 | 固定深夜 | 無 | test_contact.py |
| life.woke_up | 本地作息醒來 | 重算到期 | 補發多次 | 無 | test_contact.py |
