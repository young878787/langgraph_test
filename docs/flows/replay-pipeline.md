# 決策管線重播（replay_pipeline）

類別：流程檔。入口是 `python scripts/replay_pipeline.py`，箭頭＝執行順序。
用途：不經 LangGraph、預設不產生回覆，逐輪重跑 judge → emotion → stance → tone，輸出決策表以便比對路由。對應的圖路徑見 [turn-pipeline.md](turn-pipeline.md)。

## J. 一輪重播

階段：同步；預設 `--with-response` 關閉，只有 `judge.judge_input` 在非 mock 後端時會打外部 LLM。
參數：`--scenario`（`continuous`、`simple`、`architecture`、`keyword-dependency`）、`--text`（可重複）、`--limit`、`--seed`（預設 7）、`--verbose`、`--with-response`。

```mermaid
flowchart TD
    Start["replay_pipeline._run_turn"] --> Judge["judge.judge_input<br/>結果 state.update"]
    Judge --> Gate{"emotion.should_apply_emotion_event"}
    Gate -- "True" --> Emotion["emotion.update_emotion"]
    Gate -- "False" --> Tick["emotion.tick_emotion"]
    Emotion --> Stance["defect.decide_defect_strategy"]
    Tick --> Stance
    Stance --> Tone["tone.build_tone_strategy"]
    Tone --> Resp{"--with-response"}
    Resp -- "是" --> Gen[["response.generate_response"]]
    Resp -- "否" --> Fb["validators.fallback_response<br/>固定台詞，不打 LLM"]
    Gen --> Wb
    Fb --> Wb["replay_pipeline._minimal_writeback"]
    Wb --> Row["✅ 組成決策表一列<br/>--verbose 加印 appraisal、diff、projection"]
```

與圖路徑的差異：

- 圖由本腳本手動串接，沒有 `graph.build_graph`；`EmotionGate` 的判斷與 turn-pipeline A 相同。
- `replay_pipeline._minimal_writeback` 只更新 `turn_count`、`conversation_history`（保留最後 40 則）、`stance_history`、`response_flow_history`、`last_task_status`；**不做**長期記憶摘要、`trigger_counters`、`history_summary`、`performance_output`。
- 因此重播的 `last_task_status`（供 fake_praise 判斷）有更新，但 `history_summary`、長期記憶不會出現在 prompt，與真實管線的後期輪次不完全等價。
- 以 `--seed` 呼叫 `random.seed`，使 `defect._weighted_pick`、`tone_flow._weighted_pick` 可重現。
