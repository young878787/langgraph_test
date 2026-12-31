"""情境線：沒有新訊息時，她最多再開口三次，何時開口、說哪個方向。只做計算，AI 的提議在這裡核對後才採用。"""

import math
import re
from dataclasses import dataclass, replace
from datetime import datetime

from .life import next_hour, sleeping

# 三拍各自距離上一句的秒數範圍（初值）。AI 只選節奏，秒數由這裡在範圍的三等分裡隨機取。
RANGES = ((45, 180), (120, 600), (300, 1200))
PACES = ("soon", "normal", "later")
BEATS = len(RANGES)
PROMISES = 3
PROMISE_MINUTES = 180
# 程式沒開或斷線而錯過的承諾，這段時間內還會補說。
LATE = 15 * 60
# 超過到期時刻這麼久才輪到的拍直接跳過，不補說。
OVERDUE = 30
# 編排失敗幾次就停，也就是只多試一次。
FAILURES = 2
# 重試要趕在第一拍開始寫台詞之前。
RETRY = RANGES[0][0] - 20

_NUMBER = r"[\d一二兩三四五六七八九十半]+\s*個?半?"
_TIME = re.compile(_NUMBER + r"(?:分鐘?|小時|鐘頭|點|刻)")
_DURATION = re.compile(_NUMBER + r"(?:分鐘|小時|鐘頭)")
_PAST = re.compile(_NUMBER + r"(?:分鐘?|小時|鐘頭)(?:以|之)?前")
_NEW_TIME = re.compile(
    rf"{_NUMBER}(?:分鐘|小時|鐘頭)(?:以|之)?[後內]|(?:再|等(?!了))[^。！？!?，\n]{{0,3}}{_NUMBER}(?:分鐘|小時|鐘頭)"
)
# 她常省略問號，也算問。寧可多算一次，少問一句。
_ASKS = re.compile(
    r"[?？]|(?:嗎|了沒有?|人呢)(?=\W|$)|[說講]來聽聽"
    r"|[你妳][^。！\n]*(?:要不要|什麼|哪|沒(?=[，。]|$))"
    r"|到底[^。！\n]*(?:多|幾|有沒有|是不是|要不要|想不想)"
    r"|要不要我|幾[點號](?=[，。]|$)"
)
_NOTE_WORDS = re.compile(
    r"[你妳]|[「」『』\"“”]|[A-Za-z]{2,}|分鐘|小時|時間|計時|排程|系統|承諾"
)
# 旁白裡的「對方」只能是她動作的受詞，寫法不在這裡面的一律當成在描述對方。
_TOUCHES = re.compile(
    r"[讓給替幫]對方"
    r"|(?:[把向朝往對跟和陪等靠貼抱摟牽握拉扶推勾環拍摸蹭戳催轉想]|(?<!現)在)[著住過回]?對方"
    r"(?![正還已又也在沒不睡醒累笑哭說走離])"
    r"|[看望盯瞄到][著向了]?對方(?=$|[，。、；的那這手臉肩身背頭]|螢幕)"
)


@dataclass(frozen=True)
class Beat:
    after: float
    do: str
    note: str = ""


@dataclass(frozen=True)
class Promise:
    what: str
    quote: str
    said_at: float
    due: float
    note: str = ""


@dataclass(frozen=True)
class Said:
    at: float
    text: str
    # 還沒核對過有沒有承諾；主動台詞不得約時間，不必核對。
    fresh: bool = False


@dataclass(frozen=True)
class Line:
    # 上一句或上一拍結算的時刻；None 表示情境線已結束。
    since: float | None = None
    # 上一則看得到的訊息，只用來寫旁白的經過時間。
    shown: float | None = None
    step: int = 0
    turns: int = 0
    planned: bool = False
    failed: int = 0
    asked: bool = False
    thread: str = ""
    doing: str = ""
    beats: tuple[Beat, ...] = ()
    promises: tuple[Promise, ...] = ()
    said: tuple[Said, ...] = ()
    # 被新訊息中斷、還沒說的拍，只給下一次編排參考。
    dropped: tuple[Beat, ...] = ()


def asks(text):
    return bool(_ASKS.search(text))


def makes_appointment(text):
    return bool(_NEW_TIME.search(text))


def limit(wants, turns):
    """這次最多幾拍。wants 是互動意願的級別（-1 低、0 中、1 高），也不超過本段輪數。"""
    return min(wants + 2, turns)


def heard(state, at):
    """對方有新訊息：還沒說的拍作廢，和承諾、情境一起留給下一次編排判斷。"""
    return replace(
        state,
        since=None,
        shown=at,
        step=0,
        beats=(),
        dropped=state.beats or state.dropped,
        planned=False,
    )


def forget(state):
    """不再沿用這段情境，只留承諾和還沒核對的台詞。"""
    return replace(
        state,
        thread="",
        doing="",
        turns=0,
        said=tuple(s for s in state.said if s.fresh),
        dropped=(),
    )


def close(state):
    return replace(forget(state), since=None, beats=())


def lapse(state):
    """因編排失敗或睡覺而結束：情境不再沿用，但聊過的輪數照算。"""
    return replace(close(state), turns=state.turns)


def replied(state, at, text):
    return replace(
        state,
        since=at,
        shown=at,
        step=0,
        turns=state.turns + 1,
        planned=False,
        failed=0,
        asked=asks(text),
        beats=(),
        said=(*state.said, Said(at, text, True))[-20:],
    )


def pending(state):
    """下一次編排的時刻。每次回覆後只編排一次，編排過就是 None。"""
    if state.since is None or state.planned:
        return None
    return state.since + (RETRY if state.failed else 0)


def upcoming(state):
    """下一次開口的事件與到期時刻。等承諾時安靜，不說中間的拍。"""
    if state.promises:
        return "life.promise_due", state.promises[0].due
    if state.since is not None and state.beats:
        return "life.silence_due", state.since + state.beats[0].after
    return None


def adopt(state, plan, now, hours, most, rng):
    """核對編排結果，most 是這次最多幾拍。回傳新狀態與不採用的原因；原因不含對話內容。"""
    reasons = []
    promises = list(state.promises)
    for item in plan["promises"]:
        reason = _promise(item, state, promises, now, hours)
        if reason:
            reasons.append(reason)
    promises.sort(key=lambda p: p.due)
    state = replace(
        state,
        planned=True,
        failed=0,
        promises=tuple(promises),
        said=tuple(replace(s, fresh=False) for s in state.said[-8:]),
        dropped=(),
    )
    if plan["quiet"]:
        return close(state), [*reasons, "要求安靜"]
    state = replace(state, thread=plan["thread"].strip()[:40] or state.thread)
    if promises:
        # 說好的時間到之前不說別的，說完這段就結束。
        if plan["beats"]:
            reasons.append("有承諾，不排拍")
        return replace(state, since=None), reasons
    if not plan["beats"]:
        return replace(state, since=None), [*reasons, "編排選擇安靜"]
    if len(plan["beats"]) > most:
        reasons.append("超過上限")
    beats, after = [], 0
    for item in plan["beats"][:most]:
        if not isinstance(item, dict) or not _text(item.get("do")):
            reasons.append("拍沒有方向")
            continue
        pace = item.get("pace")
        if pace not in PACES:
            reasons.append("拍的節奏不符")
            pace = "normal"
        low, high = RANGES[len(beats)]
        part = (high - low) / len(PACES)
        start = low + part * PACES.index(pace)
        # 後一拍不比前一拍短。
        after = max(after, round(rng.uniform(start, start + part)))
        beats.append(Beat(after, item["do"].strip()[:40], _text(item.get("note"))))
    if not beats:
        return replace(state, since=None), [*reasons, "沒有可用的拍"]
    return replace(state, beats=tuple(beats)), reasons


def _promise(item, state, promises, now, hours):
    """新增或移除一筆承諾，回傳不採用的原因。編號以編排當時的順序為準。"""
    if not isinstance(item, dict):
        return "承諾格式不符"
    index = item.get("id", 0)
    if type(index) is not int or not 0 <= index <= len(state.promises):
        return "承諾編號不符"
    if index:
        old = state.promises[index - 1]
        if item.get("status") in ("done", "cancelled") and old in promises:
            promises.remove(old)
            return "承諾已取消"
        return ""
    quote, minutes = _text(item.get("quote")), item.get("minutes")
    source = next((s for s in state.said if s.fresh and quote and quote in s.text), None)
    if source is None:
        return "承諾原話不符"
    if any(p.quote == quote for p in promises):
        return "承諾重複"
    # 說的是鐘點時由這裡換算，不用 AI 自己算的分鐘數。
    if isinstance(item.get("at"), str) and not _DURATION.search(quote):
        minutes = _until(item["at"], source.at)
    if (
        not _number(minutes)
        or not 1 <= minutes <= PROMISE_MINUTES
        or not _TIME.search(quote)
        or _PAST.search(quote)
    ):
        return "承諾時間不符"
    due = source.at + minutes * 60
    if due + LATE < now:
        return "承諾已過期"
    if sleeping(due, *hours):
        return "承諾落在睡眠時間"
    if len(promises) >= PROMISES:
        return "承諾已滿"
    what = _text(item.get("what"))[:40] or "回來找對方"
    promises.append(Promise(what, quote, source.at, due, _text(item.get("note"))))
    return ""


def fail(state):
    """編排失敗。回傳新狀態與是否停止。"""
    failed = state.failed + 1
    if failed >= FAILURES:
        return replace(lapse(state), failed=failed), True
    return replace(state, failed=failed), False


def tidy(state, now, hours, *, skip):
    """清掉不會再說的安排，回傳新狀態與原因。skip 為 False 時不跳過逾期的拍（功能停用中）。"""
    reasons, kept = [], []
    for promise in state.promises:
        if sleeping(promise.due, *hours) or (promise.due <= now and sleeping(now, *hours)):
            reasons.append("承諾落在睡眠時間")
        elif promise.due + LATE < now:
            reasons.append("承諾錯過太久")
        else:
            kept.append(promise)
    if reasons:
        state = replace(state, promises=tuple(kept))
    if state.since is None:
        return state, reasons
    if state.step >= BEATS or (state.planned and (state.promises or not state.beats)):
        # 只有舊版存檔會這樣：說滿三拍、等續編，或承諾之後還排了拍。
        return replace(state, since=None, beats=()), [*reasons, "舊的安排結束"]
    due = upcoming(state)
    beat = due and due[0] == "life.silence_due"
    # 睡覺時被叫醒聊天，仍要編排一次才能整理原話；排出來的拍不說。
    if next_hour(state.since, hours[0]) <= now or (beat and sleeping(due[1], *hours)):
        return lapse(state), [*reasons, "睡眠"]
    if beat and skip and due[1] + OVERDUE < now:
        return take(state, due[0], now), [*reasons, "逾期跳過"]
    return state, reasons


def take(state, name, now):
    """送件前先記下這次開口，之後不論是否送達都不會再說同一筆。"""
    since = now if state.since is not None else None
    if name == "life.promise_due":
        return replace(state, since=since, promises=state.promises[1:])
    if name == "life.silence_due":
        beats = state.beats[1:]
        # 最後一拍結算後這段就結束，之後交給長聯絡。
        return replace(
            state, since=since if beats else None, step=state.step + 1, beats=beats
        )
    return state


def spoke(state, now, text, do):
    return replace(
        state,
        since=now if state.since is not None else None,
        shown=now,
        asked=state.asked or asks(text),
        doing=do or state.doing,
        said=(*state.said, Said(now, text))[-20:],
    )


def note_reason(note, previous=""):
    """旁白不能用的原因；空字串表示可以用。"""
    for condition, reason in (
        (not note.strip(), "沒有旁白"),
        (len(note) > 30, "過長"),
        ("\n" in note, "多行"),
        (_NOTE_WORDS.search(note), "用詞不符"),
        ("對方" in _TOUCHES.sub("", note), "描述對方"),
        (note == previous, "重複"),
    ):
        if condition:
            return reason
    return ""


def elapsed(seconds):
    if seconds < 60:
        return "過了一會兒"
    if seconds < 3600:
        return f"{int(seconds // 60)} 分鐘後"
    return f"{int(seconds // 3600)} 小時後"


def _until(clock, start):
    """從 start 到下一個 HH:MM 有幾分鐘；格式不對是 None。"""
    try:
        time = datetime.strptime(clock.strip(), "%H:%M")
    except ValueError:
        return None
    local = datetime.fromtimestamp(start)
    seconds = local.replace(hour=time.hour, minute=time.minute, second=0, microsecond=0).timestamp() - start
    return seconds % 86400 / 60


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)
