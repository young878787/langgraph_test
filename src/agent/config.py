from __future__ import annotations

from dataclasses import dataclass, field
import os
from typing import Dict, List, Tuple
from dotenv import load_dotenv

load_dotenv()

DEFAULT_SENSITIVE_TOPICS = [
    "appearance",
    "body",
    "small chest",
    "flat chest",
]

DEFAULT_NEGATIVE_FEEDBACK = [
    "bad",
    "wrong",
    "stupid",
    "fail",
    "ugly",
    "small",
    "笨蛋",
    "白痴",
    "廢物",
    "沒用",
    "爛",
    "差勁",
    "討厭",
]

DEFAULT_AVOID_MARKERS = [
    "let's talk about",
    "maybe we should change the topic",
    "i would rather not discuss",
    "can we talk about something else",
]

DEFAULT_TASK_REQUEST_KEYWORDS = [
    "幫我",
    "請幫",
    "我要",
    "可以幫",
    "幫忙",
    "啟動",
    "執行",
    "創建",
    "寫一個",
    "寫個",
    "做一個",
    "help me",
    "please do",
    "can you",
    "generate",
    "create",
    "write",
    "make",
]

DEFAULT_QUESTIONING_KEYWORDS = [
    "你能幹嗎",
    "你真的會",
    "你懂嗎",
    "你不是真的",
    "你假装",
    "你謊言",
    "你按照眺本",
    "你不能",
    "你并不會",
    "are you sure",
    "you don't actually",
    "you're just",
    "prove it",
]

DEFAULT_PRAISE_KEYWORDS = [
    "厲害", "好棒", "好強", "很好", "真棒",
    "可愛", "喜歡你", "好喜歡", "很喜歡",
    "謝謝你", "感謝", "好開心", "開心",
    "佩服", "崇拜", "優秀", "完美",
]

DEFAULT_FLIRT_KEYWORDS = [
    "在意我", "在意你", "關心我", "關心你",
    "是不是喜歡", "是不是在意",
    "喜歡我", "喜歡你的", "喜歡這種",
    "你其實", "你明明",
    "反將", "被你",
]

DEFAULT_FAREWELL_KEYWORDS = [
    "晚安", "掰掰", "拜拜", "再見", "先走了", "要睡了",
    "去睡", "先閃", "先下了", "下線", "88", "bye",
    "good night", "gn", "掰", "要去睡", "我先走",
    "收工", "下台", "關台",
]

DEFAULT_CREATIVE_TASK_KEYWORDS = [
    "寫詩", "寫首詩", "寫一首", "作一首", "一首詩",
    "寫故事", "寫個故事", "寫一篇", "寫一篇文章",
    "創作", "作曲", "作詞", "作畫", "畫一幅",
    "寫歌", "寫小說", "寫文章", "寫劇本",
    "翻譯", "幫我翻", "翻成",
    "做一首", "寫程式", "寫code", "寫個程式",
    "劇本", "文案", "小說",
    "畫畫", "寫個詩", "編一首",
]


@dataclass
class AgentConfig:
    sensitive_topics: List[str] = field(default_factory=lambda: DEFAULT_SENSITIVE_TOPICS.copy())
    negative_feedback: List[str] = field(default_factory=lambda: DEFAULT_NEGATIVE_FEEDBACK.copy())
    avoid_markers: List[str] = field(default_factory=lambda: DEFAULT_AVOID_MARKERS.copy())
    task_request_keywords: List[str] = field(
        default_factory=lambda: DEFAULT_TASK_REQUEST_KEYWORDS.copy()
    )
    questioning_keywords: List[str] = field(
        default_factory=lambda: DEFAULT_QUESTIONING_KEYWORDS.copy()
    )
    praise_keywords: List[str] = field(
        default_factory=lambda: DEFAULT_PRAISE_KEYWORDS.copy()
    )
    flirt_keywords: List[str] = field(
        default_factory=lambda: DEFAULT_FLIRT_KEYWORDS.copy()
    )
    creative_task_keywords: List[str] = field(
        default_factory=lambda: DEFAULT_CREATIVE_TASK_KEYWORDS.copy()
    )
    farewell_keywords: List[str] = field(
        default_factory=lambda: DEFAULT_FAREWELL_KEYWORDS.copy()
    )
    emotion_bounds: Tuple[float, float] = (-1.0, 1.0)
    emotion_decay: float = 0.03
    volatility: float = 0.75
    defect_intensity: float = 0.85
    traits: Dict[str, float] = field(
        default_factory=lambda: {
            "tsundere": 0.85,
            "yandere": 0.4,
            "excuse_prone": 0.75,
            "liar": 0.7,
            "rambler": 0.3,
            "contradict_prone": 0.65,
            "overthinker": 0.7,
            "knowitall": 0.55,
            "perfectionist": 0.3,
        }
    )
    backend: str = field(default_factory=lambda: os.getenv("LLM_BACKEND", "mock"))
    ai_model: str = field(
        default_factory=lambda: os.getenv("AI_MODEL", "BIRC-LLM")
    )
    google_model: str = field(
        default_factory=lambda: os.getenv("GOOGLE_MODEL", "gemma-4-31b-it")
    )
    # 一輪從收到輸入起，judge 與回覆的所有請求、重試、等待共用的總時限；judge 最多用掉其中一段。
    turn_timeout_seconds: float = 30.0
    judge_timeout_seconds: float = 10.0
    temperature: float = 0.85
    retry_temperature: float = 0.3
    judge_temperature: float = field(
        default_factory=lambda: float(os.getenv("JUDGE_TEMPERATURE", "0.1"))
    )
    emotion_jitter: float = 0.04
    streaming_enabled: bool = True
    burst_threshold: int = 3
    memory_enabled: bool = True
    max_history_turns: int = 10
    memory_model: str = field(
        default_factory=lambda: os.getenv("MEMORY_MODEL", "gemma-4-31b-it")
    )
    memory_summary_threshold: int = field(
        default_factory=lambda: int(os.getenv("MEMORY_SUMMARY_THRESHOLD", "20"))
    )
    memory_max_output_tokens: int = field(
        default_factory=lambda: int(os.getenv("MEMORY_MAX_OUTPUT_TOKENS", "1000"))
    )
    short_chance: float = field(
        default_factory=lambda: float(os.getenv("SHORT_CHANCE", "0.45"))
    )
    long_chance: float = field(
        default_factory=lambda: float(os.getenv("LONG_CHANCE", "0.05"))
    )
    long_long_chance: float = field(
        default_factory=lambda: float(os.getenv("LONG_LONG_CHANCE", "0.0"))
    )
    verbose_temperature: float = field(
        default_factory=lambda: float(os.getenv("VERBOSE_TEMPERATURE", "0.92"))
    )
    judge_max_output_tokens: int = field(
        default_factory=lambda: int(os.getenv("JUDGE_MAX_OUTPUT_TOKENS", "150"))
    )
    short_max_tokens: int = field(
        default_factory=lambda: int(os.getenv("SHORT_MAX_TOKENS", "50"))
    )
    medium_max_tokens: int = field(
        default_factory=lambda: int(os.getenv("MEDIUM_MAX_TOKENS", "90"))
    )
    long_max_tokens: int = field(
        default_factory=lambda: int(os.getenv("LONG_MAX_TOKENS", "150"))
    )
    long_long_max_tokens: int = field(
        default_factory=lambda: int(os.getenv("LONG_LONG_MAX_TOKENS", "250"))
    )
    reasoning_model: bool = field(
        default_factory=lambda: os.getenv("REASONING_MODEL", "").lower() in ("1", "true", "yes")
    )
