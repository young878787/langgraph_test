#!/usr/bin/env bash
# 下載缺少或雜湊不符的本機模型到 AI_models/（不進版控）。可重複執行。
# 語音兩個模型（Silero VAD、Smart Turn）目前沒有前端使用，體積小所以一起放。
set -euo pipefail
cd "$(dirname "$0")/.."

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

ok() { [[ -f $1 ]] && echo "$2  $1" | sha256sum --status -c -; }

get() { # 目的路徑 sha256 網址
    ok "$1" "$2" && return 0
    echo "下載 $1"
    curl -fsSL --retry 3 --connect-timeout 30 --max-time 900 -o "$tmp/file" "$3"
    ok "$tmp/file" "$2" || { echo "雜湊不符：$3" >&2; exit 1; }
    mkdir -p "$(dirname "$1")"
    mv "$tmp/file" "$1"
}

# 六欄情緒模型：打包成一個 zip 放在本 repo 的 Release
emotion=AI_models/rushia_emotion
if ! { [[ -f $emotion/manifest.json && -f $emotion/tokenizer.json && -f $emotion/rushia_emotion_fp32.onnx ]]; }; then
    zip="$tmp/rushia.zip"
    get "$zip" 2afb9016a7822ba18563e7c23b85b72773734933e791a659b5d57d27c0c913e5 \
        https://github.com/young878787/langgraph_test/releases/download/rushia-emotion-lineM1-s0/rushia-emotion-lineM1-s0-fp32.zip
    python3 -I -c 'import sys, zipfile; zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])' "$zip" "$tmp/unzip"
    mkdir -p "$emotion"
    mv "$tmp"/unzip/AI_models/rushia_emotion/* "$emotion/"
fi

smart=https://huggingface.co/onnx-community/smart-turn-v3-ONNX/resolve/dbd03130e87854011fa8c2f203077f2cbfc3adad
get AI_models/smart-turn-v3/model_int8.onnx \
    c7f028757737e005359b8dfcb9b17d2e8181eb13caefcf5d1c8498d54ddb198e "$smart/onnx/model_int8.onnx"
get AI_models/smart-turn-v3/config.json \
    293957012175d4d73dea9da6c831006e53f4d2a058e09d6dc4d40332f690024d "$smart/config.json"
get AI_models/smart-turn-v3/preprocessor_config.json \
    c2310f78284598a414454e16a655f43164c10a07067905089ad20c5966672cd0 "$smart/preprocessor_config.json"

# Silero VAD 放在私有 repo cmu_chat 的 Release，需要主機的 gh 已登入
vad=AI_models/silero-vad/silero_vad_v6.onnx
vad_sha=1a153a22f4509e292a94e67d6f9b85e8deb25b4988682b7e174c65279d8788e3
if ! ok "$vad" "$vad_sha"; then
    echo "下載 $vad"
    gh release download local-assets -R young878787/cmu_chat -p 1a153a22f4509e29.onnx -O "$tmp/vad"
    ok "$tmp/vad" "$vad_sha" || { echo "雜湊不符：$vad" >&2; exit 1; }
    mkdir -p "$(dirname "$vad")"
    mv "$tmp/vad" "$vad"
fi
echo "模型就緒"
