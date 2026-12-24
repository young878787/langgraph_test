"""露西亞情緒引擎 v1（參考實作，只用標準函式庫，不呼叫 LLM）

用法：
    from emotion_engine import EmotionEngine, Lifecycle
    eng = EmotionEngine("emotion_cards.json", rel=0.5)
    eng.event("teased", conf=0.9, now=12.0)     # hook 觸發時呼叫
    eng.begin_turn(now=14.0)                    # 每次要讓 Talker 開口前呼叫
    eng.prompt_block()                          # 放在 prompt 最後面的動態區塊
    eng.sampling()                              # temperature 等參數
    eng.voice()                                 # TTS、停頓、Live2D 指示

直接執行本檔會跑自我測試與情境模擬：python emotion_engine.py
"""
import json
import math
import os
import random
from collections import Counter, deque

TEMP_TIERS = (0.65, 0.80, 0.95)          # 沉穩、一般、放開
SELECT_MIN = 0.20                        # 低於此強度視為平靜
SWITCH_MARGIN = 0.12                     # 新情緒要贏這麼多才換卡（防止抖動）
MOOD_TAU_PULL = 90.0                     # 情緒拉動心情的時間常數（秒）
MOOD_TAU_HOME = 1200.0                   # 心情回到個性基準的時間常數（秒）
HABIT_WINDOW = 120.0                     # 同一事件在這段時間內重複會鈍化
HABIT_FACTOR = 0.6                       # 稱讚聽多了會麻痺
HABIT_FACTOR_NEG = 0.85                  # 被嗆比較不會麻痺
POSITIVE = ("happy", "proud", "curious")  # 壞事發生時會被壓下去的情緒
MIN_CONF = 0.5


def clamp(x, lo, hi):
    return max(lo, min(hi, x))


class EmotionEngine:
    def __init__(self, cards_path=None, rel=0.5, mood_affects_turn=True, quarrel_level="full"):
        assert quarrel_level in ("off", "mild", "full")          # 不吵架／會拌嘴不冷戰／都有
        self.quarrel_level = quarrel_level
        path = cards_path or os.path.join(os.path.dirname(os.path.abspath(__file__)), "emotion_cards.json")
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        self.cards, self.events, self.actions = data["cards"], data["events"], data["actions"]
        self.home = list(data["baseline"]["pad"])
        self.I = {k: 0.0 for k in self.cards if k != "calm"}
        self.mood = list(self.home)
        self.rel = rel                                   # 關係值 0~1，變化最慢
        self.mood_affects_turn = mood_affects_turn
        self.now = 0.0
        self.card = "calm"
        self.temp_idx = 1
        self.quarrel, self.q_since, self.q_turns = "none", 0.0, 0
        self.recent = deque(maxlen=64)
        self.audit = Counter()                           # 每個機制實際執行幾次
        self.log = []

    # ---------- 時間 ----------
    def advance(self, now):
        """依真實經過時間衰減；離線幾天後也只要呼叫一次。"""
        left = max(0.0, now - self.now)
        while left > 1e-9:
            dt = min(left, 1.0 if left < 600 else left / 200)
            for k in self.I:
                self.I[k] *= 0.5 ** (dt / self.cards[k]["half_life_s"])
                if self.I[k] < 1e-4:
                    self.I[k] = 0.0
            total = sum(self.I.values())
            weight = min(1.0, total)
            for i in range(3):
                target = self.home[i]
                if total > 0:
                    pull = sum(v * self.cards[k]["pad"][i] for k, v in self.I.items()) / total
                    target = (1 - weight) * self.home[i] + weight * pull
                tau = MOOD_TAU_HOME + (MOOD_TAU_PULL - MOOD_TAU_HOME) * weight
                self.mood[i] += (1 - math.exp(-dt / tau)) * (target - self.mood[i])
            left -= dt
        self.now = max(self.now, now)
        self._quarrel_tick()

    # ---------- 評估（OCC 查表） ----------
    def event(self, name, conf=1.0, now=None):
        if now is not None:
            self.advance(now)
        if conf < MIN_CONF:
            self.audit["low_conf_dropped"] += 1
            return {}
        ev = self.events[name]
        n = sum(1 for t, e in self.recent if e == name and self.now - t < HABIT_WINDOW)
        habit = 1.0 if ev.get("override") else (HABIT_FACTOR_NEG if ev["valence"] < 0 else HABIT_FACTOR) ** n
        if n:
            self.audit["habituation"] += 1
        self.recent.append((self.now, name))
        mood_gain = clamp(1 + 0.5 * self.mood[0] * ev["valence"], 0.6, 1.5)   # 心情差時壞事更刺
        rel_gain = 0.5 + self.rel if ev.get("via_rel") else 1.0               # 對方的情緒要經過關係
        for k, s in ev.get("scale", {}).items():
            self.I[k] *= s
        delta = {}
        for k, base in ev["pulse"].items():
            d = clamp(base * conf * habit * mood_gain * rel_gain, 0, 1)
            before = self.I[k]
            self.I[k] = before + d * (1 - before)                             # 飽和加法，永遠不超過 1
            delta[k] = round(self.I[k] - before, 3)
        if ev["valence"] < 0:                                                 # 對立抑制：不會一邊火大一邊開心
            for k in POSITIVE:
                self.I[k] *= 1 - 0.8 * min(1.0, sum(max(0.0, x) for x in delta.values()))
        self.rel = clamp(self.rel + ev["rel"] * conf * habit, 0, 1)
        if self.quarrel_level == "off":
            self.I["annoyed"] = min(self.I["annoyed"], 0.4)
        self.audit["event"] += 1
        self._quarrel_event(name)
        self.log.append((round(self.now, 1), name, delta))
        return delta

    # ---------- 吵架狀態機 ----------
    def _set_q(self, s):
        if s != self.quarrel:
            self.quarrel, self.q_since = s, self.now
            self.audit["quarrel:" + s] += 1
            if s in ("none", "spat"):
                self.q_turns = 0

    def _quarrel_event(self, name):
        if name == "user_distress":
            self._set_q("none")                                               # 對方真的難過：立刻停戰
        elif name == "apologized" and self.quarrel in ("spat", "cold"):
            self._set_q("makeup")
        elif self.I["annoyed"] >= 0.5 and self.quarrel in ("none", "makeup"):
            self._set_q("spat")
        elif name == "insulted" and self.quarrel == "spat" and self.q_turns >= 2 and self.quarrel_level == "full":
            self._set_q("cold")

    def _quarrel_tick(self):
        age = self.now - self.q_since
        if self.quarrel == "spat" and (self.I["annoyed"] < 0.25 or self.q_turns >= 6 or age > 180):
            self._set_q("makeup")
        elif self.quarrel == "cold" and age > 60:
            self._set_q("makeup")                                             # 她自己給台階，不讓冷戰拖下去
        elif self.quarrel == "makeup" and age > 60:
            self._set_q("none")
        if self.quarrel == "makeup":
            self.I["annoyed"] = min(self.I["annoyed"], 0.24)
            cap = 0.15 + 0.45 * min(1.0, (self.now - self.q_since) / 60)      # 和好後開心要慢慢回來
            self.I["happy"] = min(self.I["happy"], cap)

    # ---------- 選卡 ----------
    def begin_turn(self, now=None):
        if now is not None:
            self.advance(now)
        if self.quarrel in ("spat", "cold"):
            self.q_turns += 1
        best = max(self.I, key=self.I.get)
        cur = self.I.get(self.card, 0.0)
        if self.I[best] < SELECT_MIN:
            new = "calm"
        elif self.card == "calm" or cur < SELECT_MIN or self.I[best] > cur + SWITCH_MARGIN:
            new = best
        else:
            new = self.card
        if new != self.card:
            self.audit["card_switch"] += 1
        self.card = new
        want = clamp(1 + self.cards[new]["temp_tier"], 0, 2)
        self.temp_idx += clamp(want - self.temp_idx, -1, 1)                   # 一輪最多換一階
        self.audit["turn"] += 1
        return new

    def second(self):
        rest = [(v, k) for k, v in self.I.items() if k != self.card and v >= 0.3]
        return max(rest)[1] if rest else None

    # ---------- 輸出 ----------
    @staticmethod
    def degree(v):
        return "一點點" if v < 0.45 else ("明顯" if v < 0.7 else "強烈")

    def mood_word(self):
        p, a, _ = self.mood
        if p > 0.3:
            return "心情很好，精神也好" if a > 0.15 else "心情很好，懶洋洋的"
        if p < -0.1:
            return "心情不太好，有點躁" if a > 0.15 else "心情不太好，沒什麼力氣"
        return "心情普通"

    def prompt_block(self):
        c = self.cards[self.card]
        head = c["zh"] if self.card == "calm" else self.degree(self.I[self.card]) + c["zh"]
        sec = self.second()
        if sec:
            head += "，底下還藏著" + self.cards[sec]["zh"]
        lines = [
            "[露西亞此刻的內在狀態｜只影響語氣，不要說出來]",
            "底色：" + self.mood_word(),
            "現在：" + head + "。" + c["stance"],
            "想要：" + c["want"],
            "說話方式：" + c["speak"] + "；最多 %d 句" % c["max_sentences"],
            "避免：" + c["avoid"],
        ]
        q = {"spat": "你們正在拌嘴，還沒吵完，不要突然變溫柔。",
             "cold": "你在賭氣，回得很短，但留一條門縫。",
             "makeup": "剛吵完，你找了個台階下，彆扭但已經不氣了。"}.get(self.quarrel)
        if q:
            lines.append("關係狀態：" + q)
        return "\n".join(lines)

    def stage_direction(self, action, **slots):
        """主動開口時接在 prompt_block() 後面的隱藏舞台指示，例如 stage_direction("new_topic", topic="那首歌")。"""
        return self.actions[action].format(**slots)

    def sampling(self):
        return {"temperature": TEMP_TIERS[self.temp_idx], "max_sentences": self.cards[self.card]["max_sentences"]}

    def voice(self):
        c = self.cards[self.card]
        off = c["threshold_offset"] if self.mood_affects_turn else 0.0
        return {"tts": c["tts"], "live2d": c["live2d"], "pause_scale": c["pause_scale"],
                "threshold_offset": clamp(off, -0.5, 0.5)}


class Lifecycle:
    """冷場、找話題、主動開口。只決定「做什麼」，內容交給 Talker。"""
    FOLLOW, TOPIC, MUMBLE, DORMANT = 6.0, 14.0, 45.0, 600.0
    MAX_UNANSWERED = 3

    def __init__(self, live=False, seed=0):
        self.live = live
        self.rng = random.Random(seed)
        self.reset(0.0)
        self.closed = False
        self.topics = deque(maxlen=20)          # 近期話題 id；「談到哪、結論是什麼」請存進記憶庫
        self.audit = Counter()

    def reset(self, now):
        """使用者一開口就呼叫：所有待辦的主動發話全部作廢。"""
        self.t0, self.unanswered, self.stage, self.next_at = now, 0, "talk", None
        self.closed = False

    def goodbye(self):
        self.closed = True                      # 說了再見就讓他走，不挽留

    def _jit(self, x):
        return x * self.rng.uniform(0.8, 1.2)

    def tick(self, now, ai_asked=False, trailing=False, present=True, quiet_hours=False, pace=1.0):
        """pace：對方低落時傳 1.8，等久一點再開口。"""
        gap = now - self.t0
        if self.closed or quiet_hours:
            return None
        if self.live:                           # 直播不能空窗，但也不針對沉默的觀眾
            if self.next_at is None:
                self.next_at = now + self._jit(10)
            if now >= self.next_at:
                self.next_at = now + self._jit(14)
                return self._emit("monologue")
            return None
        if self.unanswered >= self.MAX_UNANSWERED or not present or gap > self.DORMANT:
            if self.stage != "dormant":
                self.stage = "dormant"
                return self._emit("company_silence", count=False)
            return None
        if self.stage == "talk" and trailing and gap >= 2.5 * pace:
            self.stage = "nudged"
            return self._emit("nudge")          # 「然後……」遞一個話頭
        if self.stage in ("talk", "nudged") and gap >= (self.FOLLOW + (3 if ai_asked else 0)) * pace:
            self.stage = "followed"
            return self._emit("follow_up")
        if self.stage == "followed" and gap >= (self.TOPIC + (6 if ai_asked else 0)) * pace:
            self.stage, self.next_at = "topic", now + self._jit(self.MUMBLE)
            return self._emit("new_topic")
        if self.stage == "topic" and now >= self.next_at:
            self.next_at = now + self._jit(self.MUMBLE * 2)
            return self._emit("self_talk")
        return None

    def _emit(self, kind, count=True):
        if count and kind != "nudge":
            self.unanswered += 1
        self.audit[kind] += 1
        return kind

    def pick_topic(self, candidates):
        """candidates: [{id, source, relevance, novelty}]；近期聊過的直接剔除。"""
        w = {"open_loop": 1.0, "memory": 0.9, "event": 0.7, "self": 0.6, "generic": 0.2}
        pool = [c for c in candidates if c["id"] not in self.topics]
        if not pool:
            return None
        best = max(pool, key=lambda c: w[c["source"]] * (0.6 * c["relevance"] + 0.4 * c["novelty"]))
        self.topics.append(best["id"])
        return best


# ===================== 自我測試與模擬 =====================
def _tests():
    e = EmotionEngine()
    for _ in range(200):
        e.event("insulted", now=e.now + 1)
    assert all(0 <= v <= 1 for v in e.I.values()), "強度超出範圍"
    assert e.quarrel in ("cold", "makeup", "spat")

    e = EmotionEngine()
    e.event("insulted", now=0); e.event("insulted", now=5); e.begin_turn(6)
    assert e.card == "annoyed" and e.quarrel == "spat"
    e.event("user_distress", now=10); e.begin_turn(10)
    assert e.card == "care" and e.quarrel == "none" and e.I["annoyed"] == 0, "對方難過時必須立刻停戰"

    e = EmotionEngine()                          # 離線三天後回到基準
    e.event("insulted", now=0); e.advance(3 * 86400)
    assert e.begin_turn() == "calm" and max(abs(a - b) for a, b in zip(e.mood, e.home)) < 0.01

    for lv in ("off", "mild"):                   # 吵架開關
        e = EmotionEngine(quarrel_level=lv); seen = set()
        for t in range(40):
            e.event("insulted", now=t * 3); e.begin_turn(); seen.add(e.quarrel)
        assert "cold" not in seen and (lv == "mild" or "spat" not in seen), (lv, seen)
    assert "那首歌" in e.stage_direction("new_topic", topic="那首歌")

    a, b = EmotionEngine(), EmotionEngine()      # 分段更新與一次更新要一致
    for x in (a, b):
        x.event("praised", now=0)
    for t in range(1, 301):
        a.advance(t)
    b.advance(300)
    assert abs(a.I["happy"] - b.I["happy"]) < 1e-9 and abs(a.mood[0] - b.mood[0]) < 1e-9

    e = EmotionEngine(); prev = e.temp_idx       # 溫度一輪最多一階
    rng = random.Random(1); names = list(e.events)
    for t in range(3000):
        e.event(rng.choice(names), conf=rng.random(), now=t * 4.0); e.begin_turn()
        assert abs(e.temp_idx - prev) <= 1; prev = e.temp_idx
        assert all(-1 <= m <= 1 for m in e.mood)

    e = EmotionEngine(rel=0.6)                   # 道歉後不可瞬間變開心；心情要先沉再回來
    for t, n in [(0, "praised"), (20, "teased"), (30, "insulted"), (40, "insulted")]:
        e.event(n, now=t); e.begin_turn()
    e.event("apologized", now=70); low = e.mood[0]
    assert e.begin_turn() in ("hurt", "shy"), e.card
    assert low < 0.05, low
    e.advance(70 + 7200); assert abs(e.mood[0] - e.home[0]) < 0.02, e.mood   # 兩小時內回到基準

    worst = 0                                    # 最壞情況：吵到底之後停火，多久離開負面卡
    for seed in range(200):
        rng = random.Random(seed); e = EmotionEngine(rel=rng.random()); t = 0
        for _ in range(12):
            t += rng.uniform(2, 8); e.event(rng.choice(["insulted", "teased"]), now=t); e.begin_turn()
        stop = t
        while e.begin_turn(t) in ("annoyed", "hurt", "sad"):
            t += 5
        worst = max(worst, t - stop)
    lc = Lifecycle(); t, acts = 0.0, []
    while t < 1200:
        x = lc.tick(t)
        if x: acts.append((round(t, 1), x))
        t += 0.5
    assert sum(1 for _, x in acts if x in ("follow_up", "new_topic", "self_talk")) == 3
    lc = Lifecycle(); assert lc.tick(6.0, pace=1.8) is None and lc.tick(10.9, pace=1.8) == "follow_up"
    lc = Lifecycle(); lc.goodbye()
    assert all(lc.tick(t) is None for t in range(0, 4000, 5)), "說再見後不可再主動挽留"
    return worst, acts


def _scenario():
    print("\n情境：開心聊天 → 被嗆 → 拌嘴 → 道歉 → 和好")
    e = EmotionEngine(rel=0.6)
    steps = [(0, "topic_liked"), (15, "praised"), (40, "teased"), (52, "insulted"), (62, "insulted"),
             (75, None), (90, "apologized"), (105, None), (130, None), (160, "user_happy"), (240, None), (600, None),
             (1500, None)]
    print("%5s %-13s %-9s %-7s %5s %6s %6s" % ("秒", "事件", "情緒卡", "吵架", "溫度", "不爽", "心情P"))
    rows = []
    for t, name in steps:
        if name: e.event(name, now=t)
        c = e.begin_turn(t)
        row = (t, name or "-", e.cards[c]["zh"], e.quarrel, e.sampling()["temperature"], e.I["annoyed"], e.mood[0])
        rows.append(row)
        print("%5d %-13s %-9s %-7s %5.2f %6.2f %6.2f" % row)
    print("\n拌嘴中的 prompt 區塊範例：")
    x = EmotionEngine(rel=0.6)
    x.event("teased", now=0); x.event("insulted", now=10); x.event("insulted", now=20); x.begin_turn(21)
    print(x.prompt_block()); print(x.sampling(), x.voice())
    print("\n機制稽核：", dict(e.audit))
    return rows


if __name__ == "__main__":
    worst, acts = _tests()
    print("全部測試通過")
    print("連續挨罵 12 次後停火，最久 %.0f 秒離開負面情緒卡（200 組隨機測試）" % worst)
    print("一對一完全沒人回應時的主動行為：", acts)
    _scenario()
