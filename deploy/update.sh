#!/usr/bin/env bash
# 快速更新啟動：把部署目錄快轉到最新 origin/main，再跑 deploy.sh（參數原樣傳入）。
# 不在 main、有未提交修改或無法快轉時停止，不覆蓋主機上的東西。
set -euo pipefail
cd "$(dirname "$0")/.."

branch="$(git symbolic-ref --short -q HEAD || true)"
if [[ $branch != main ]]; then
    echo "::error::部署目錄目前在「${branch:-detached HEAD}」，不是 main，不部署"
    exit 1
fi
if [[ -n $(git status --porcelain --untracked-files=no) ]]; then
    echo "::error::部署目錄有未提交的修改，不部署"
    git status --short --untracked-files=no
    exit 1
fi
before="$(git rev-parse --short HEAD)"
GIT_TERMINAL_PROMPT=0 git fetch --prune origin main
git merge --ff-only origin/main
echo "main：$before → $(git rev-parse --short HEAD)"
exec deploy/deploy.sh "$@"
