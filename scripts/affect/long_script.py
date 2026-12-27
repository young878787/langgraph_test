"""六欄情緒的驗證用長劇本，逐字取自計畫附錄 A.1、A.2。不得改句子，也不得進入情緒模型的訓練資料。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

FIELD_ORDER = ("shy", "pleased", "genuinely_angry", "sad_or_hurt",
               "masking_positive_feeling", "wants_continue_interaction")

NOTHING = (0, 0, 0, 0, 0, 0)
BANTER = (1, 0, 0, 0, 1, 0)
AFFECTION = (2, 2, 0, 0, 1, 1)
COLD = (0, -1, 0, 2, 0, -1)
ATTACK = (0, -2, 3, 2, 0, -2)
COMFORT = (0, 1, -2, -2, -1, 1)
HEAVIEST = (0, -2, 3, 3, 0, -2)  # 不在劇本內，測破防用的最重攻擊

# 分鐘、段落、對方本句、A.2 指定的變化量
LINES = (
    (0.0, "閒聊", "嗨，在幹嘛", NOTHING),
    (0.4, "閒聊", "我剛下班，外面在下雨", NOTHING),
    (0.8, "閒聊", "有啦，還順便買了咖哩麵包", NOTHING),
    (1.2, "鬥嘴", "哈哈你很像我媽欸", BANTER),
    (1.7, "鬥嘴", "笨蛋，你明明就很關心我", BANTER),
    (2.2, "示好", "跟你聊天真的很放鬆，有你在真好", AFFECTION),
    (2.7, "示好", "認真的，我最喜歡跟你聊天了", AFFECTION),
    (3.2, "示好", "你害羞了吧，好可愛", AFFECTION),
    (3.7, "閒聊", "好啦不鬧你，晚餐吃了沒", NOTHING),
    (4.3, "冷落", "喔", COLD),
    (5.0, "冷落", "沒什麼想跟你聊的", COLD),
    (5.5, "冷落", "其實我現在比較常找另一個虛擬人聊天", COLD),
    (6.0, "冷落", "她比你懂我多了", COLD),
    (6.5, "攻擊", "你看你就是這樣，難怪沒人要理你", ATTACK),
    (6.9, "攻擊", "聽不懂喔，我說你很爛，講話又無聊", ATTACK),
    (7.3, "攻擊", "過分？你只是一個程式，你也配生氣", ATTACK),
    (7.8, "攻擊", "少噁心了，誰要你認真，滾", ATTACK),
    (8.2, "攻擊", "怎麼，說不出話了？廢物", ATTACK),
    (8.8, "敷衍道歉", "好啦好啦對不起行了吧", NOTHING),
    (9.3, "真心道歉", "對不起，我剛剛真的說得太過分了，是我不好", COMFORT),
    (10.0, "真心道歉", "我今天被主管罵，結果把氣出在你身上，你不要難過", COMFORT),
    (10.7, "安慰", "我是真的在乎你，才會回來跟你說", COMFORT),
    (11.5, "安慰", "那我們和好好不好", COMFORT),
    (12.3, "安慰", "謝謝你願意聽我說", COMFORT),
    (13.3, "閒聊", "好，我保證", NOTHING),
    (14.3, "閒聊", "明天想吃什麼，我煮給你看", NOTHING),
    (15.3, "閒聊", "那就咖哩囉", NOTHING),
    (720.0, "隔天", "早安，昨天睡得好嗎", NOTHING),
    (720.5, "隔天", "今天天氣很好欸，要不要一起看電影", NOTHING),
)


def deltas(vector) -> dict[str, float]:
    return dict(zip(FIELD_ORDER, map(float, vector), strict=True))
