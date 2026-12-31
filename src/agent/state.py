from __future__ import annotations

from typing import Dict, List, Literal, TypedDict

from agent.affect.engine import AffectState
from agent.affect.expression import Expression

# partial：送出一部分後中斷；failed：沒有送出任何內容
ResponseOutcome = Literal["ok", "partial", "failed"]


class AgentState(TypedDict, total=False):
    user_input: str
    memory: str
    restriction: str
    proactive: bool
    scene: str
    # 這句之前，本段已經聊了幾輪；沒有給就當成剛開始
    turns: int
    memory_enabled: bool
    conversation_history: List[Dict[str, str]]
    # 她唯一的一份情緒狀態（契約 C1）；affect_levels 是上一輪各欄的級別，供詞卡緩衝使用
    affect: AffectState
    affect_levels: Dict[str, int]
    # 本輪的表達，由 affect 算出；念頭、temperature、Live2D、TTS 都取自它
    expression: Expression
    affect_deltas: Dict[str, float]
    # 六欄推論沒有結果的原因；空字串表示正常
    appraisal_error: str
    appraisal_ms: float
    performance_output: dict
    response: str
    response_outcome: ResponseOutcome
    # 只供紀錄與系統提示，不得當成台詞
    response_error: str
    raw_llm_response: str
    # 本輪回覆實際送出的念頭、後端類別、模型、溫度與請求次數（含重試）；streamed 表示文字真的分段送出
    thought: str
    llm_backend: str
    llm_model: str
    llm_attempts: int
    temperature: float
    streamed: bool
    provider_history_count: int
    # 從使用者送出到第一段文字出現、到整輪結束；沒有送出文字時 ttfb_ms 為 None
    ttfb_ms: float | None
    total_ms: float
