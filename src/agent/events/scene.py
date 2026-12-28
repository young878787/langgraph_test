from datetime import datetime

ACTIVITIES = (
    "看推理小說",
    "打一款過不了的遊戲",
    "吃布丁",
    "整理房間",
    "聽歌",
    "看窗外下雨",
)


def choose(now, recent, sleep, wake, rng):
    hour = datetime.fromtimestamp(now).hour
    if hour == wake and "剛睡醒發呆" not in recent:
        return "剛睡醒發呆"
    if (hour + 1) % 24 == sleep and "準備睡覺" not in recent:
        return "準備睡覺"
    return rng.choice([a for a in ACTIVITIES if a not in recent])
