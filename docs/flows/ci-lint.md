# CI 與 lint 檢查

類別：流程檔。入口是 push 或 pull request，箭頭＝執行順序；各 job 互相獨立、平行執行。
設定在 `.github/workflows/lint.yml`；本機可在 repo 根目錄執行同樣的指令。

## K. lint workflow

階段：GitHub Actions；每個 job `timeout-minutes` 為 5。

```mermaid
flowchart TD
    Event["push 或 pull_request"] --> Ruff["job ruff<br/>uvx ruff@0.17.5 check ."]
    Event --> AstTest["job ast-grep<br/>ast-grep test（rule-tests/）"]
    Event --> Lines["job file-limits<br/>scripts/check_file_lines.py"]
    Event --> Sync["job lint-sync<br/>scripts/check_lint_sync.py"]
    AstTest --> AstScan["ast-grep scan（rules/）"]
    Lines --> Dirs["scripts/check_dir_files.py"]
    Ruff --> Result{"所有 job 通過"}
    AstScan --> Result
    Dirs --> Result
    Sync --> Result
    Result -- "是" --> Pass["✅ CI 綠燈"]
    Result -- "否" --> Fail["❌ 任一 job 失敗即紅燈"]
```

| 檢查 | 規則來源 | 重點 |
|---|---|---|
| ruff | `ruff.base.toml`（工具箱同步）＋`ruff.toml`（專案例外） | 通用只開 F、E4、E7、E9、B，專案加開 ASYNC、RUF006；`main.py`、`scripts/*.py`、`src/agent/scenario_runner.py` 豁免 E402；排除 `docs/plans/example/`（只供參考） |
| ast-grep | `rules/`、`sgconfig.yml`；案例在 `rule-tests/` | 通用：`no-environ-write`、`subprocess-needs-timeout`、`httpx-client-needs-timeout`；專案自有：`urlopen-needs-timeout`、`queue-needs-maxsize`、`executor-needs-max-workers`、`no-sleep-polling` |
| file-limits | `scripts/check_file_lines.py`、`scripts/check_dir_files.py` | 單檔 `MAX_LINES`（800）行；單一資料夾直接子程式檔 `MAX_FILES`（10）個，`__init__.py` 不計 |
| lint-sync | `lint-sync.sha256` | 列在清單內的檔案（工具箱同步檔）不得手改，雜湊計算前去掉 `\r` |

- ASYNC、RUF006 與 4 條專案自有規則對應的守則與例外寫法見 [concurrency.md](../guides/concurrency.md) 第 4 節。
- 其他 workflow：`.github/workflows/opencode-review.yml` 在 PR 開啟或更新時自動做 AI code review；`.github/workflows/opencode.yml` 只在留言含 `/oc` 或 `/opencode` 時觸發。兩者都不是 lint 的一部分，也不阻擋合併。
- 專案目前**沒有**自動化單元測試 job；`scripts/test_*.py` 是手動執行的獨立腳本（見 [module-structure.md](module-structure.md) 的 M）。
- 現況提醒：`src/agent/nodes/` 目前恰有 10 個 `.py`（不含 `__init__.py`），等於 `check_dir_files.MAX_FILES` 的上限；再新增一個程式檔就會讓 `file-limits` 失敗。`tone.py備份` 副檔名不是 `.py`，不計入。
