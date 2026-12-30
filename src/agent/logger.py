from __future__ import annotations

from contextvars import ContextVar
from pathlib import Path
from datetime import datetime
from typing import Optional

from agent.affect.expression import LABELS, describe

LOG_DIR = Path(__file__).parent.parent.parent / "logs" / "runtime"
error_sink = ContextVar("error_sink", default=None)
ERROR_LOG = LOG_DIR / "error.log"
PROMPT_MD = LOG_DIR / "prompts.md"


def init_logs() -> None:
    """初始化日誌檔案，每次啟動時清空舊日誌並重新開始記錄"""
    LOG_DIR.mkdir(parents=True, exist_ok=True)

    startup_info = f"{'=' * 80}\n=== 日誌開始: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} ===\n{'=' * 80}\n\n"

    try:
        with open(ERROR_LOG, "w", encoding="utf-8") as f:
            f.write(startup_info)
            f.flush()
    except Exception as e:
        print(f"警告：無法初始化錯誤日誌 {ERROR_LOG}: {e}")

    try:
        md_header = f"""# 📝 Prompts 日誌

> 生成時間: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}

---

"""
        with open(PROMPT_MD, "w", encoding="utf-8") as f:
            f.write(md_header)
            f.flush()
    except Exception as e:
        print(f"警告：無法初始化 Markdown 日誌 {PROMPT_MD}: {e}")


def log_error(
    module: str,
    function: str,
    error: Exception,
    context: Optional[dict] = None
) -> None:
    """
    記錄錯誤資訊到 error.log
    
    Args:
        module: 模組名稱
        function: 函數名稱
        error: 例外物件
        context: 額外的上下文資訊（選用）
    """
    if sink := error_sink.get():
        sink(type(error).__name__)
        return
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    
    log_entry = f"""
[{timestamp}] 錯誤
模組: {module}
函數: {function}
錯誤類型: {type(error).__name__}
錯誤資訊: {str(error)}
"""
    
    if context:
        log_entry += f"上下文: {context}\n"
    
    log_entry += "-" * 80 + "\n"
    
    try:
        with open(ERROR_LOG, "a", encoding="utf-8") as f:
            f.write(log_entry)
            f.flush()  # 立即寫入磁碟
    except Exception as e:
        print(f"警告：無法寫入錯誤日誌: {e}")


def log_prompt(turn: int, state: dict) -> None:
    """把一輪的輸入、回覆、情緒與實際請求參數寫進 prompts.md。數值都取自 state 裡的實際值。"""
    error = " ".join(state.get("response_error", "").split()).replace("|", "\\|")[:200]
    affect, expression, first_ms = state["affect"], state["expression"], state.get("ttfb_ms")
    deltas = state["affect_deltas"]
    rows = [
        ("📨 結果", f"{state['response_outcome']}{'：' + error if error else ''}"),
        ("🎭 情緒", describe(expression)),
        ("📈 變化", "、".join(f"{LABELS[k]} {v:+.2f}" for k, v in deltas.items()) or f"無（{state['appraisal_error']}）"),
        ("📊 回覆後的六欄", "、".join(f"{LABELS[k]} {v:.2f}" for k, v in affect.now.items())),
        ("🔌 後端", f"{state['llm_backend']}（{'串流' if state['streamed'] else '一次送出'}）"),
        ("🤖 模型", f"`{state['llm_model']}`"),
        ("📞 LLM 請求", f"{state['llm_attempts']} 次"),
        ("🌡️ 溫度", state["temperature"]),
        ("🧠 帶入歷史", f"{state['provider_history_count']} 則"),
        ("⏱️ 六欄推論", f"{state['appraisal_ms']:.0f}ms"),
        ("⏱️ 首字延遲", "無（沒有送出文字）" if first_ms is None else f"{first_ms:.0f}ms"),
        ("⏱️ 總耗時", f"{state['total_ms']:.0f}ms"),
    ]
    table = "\n".join(f"| {name} | {value} |" for name, value in rows)
    entry = f"""
## 📌 第 {turn} 輪

> 🕐 **時間**: {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}

### 🧑 使用者輸入
```
{state["user_input"]}
```

### 🤖 模型回應
```
{state["response"]}
```

### 📊 元數據
| 項目 | 值 |
|------|-----|
{table}

### 💭 念頭
```
{state["thought"]}
```

### 📦 原始模型輸出
```text
{state["raw_llm_response"].strip()}
```

---
"""
    with open(PROMPT_MD, "a", encoding="utf-8") as f:
        f.write(entry)
