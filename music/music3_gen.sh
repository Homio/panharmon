#!/usr/bin/env bash
# MiniMax-Music3 一键生成脚本
# 用法: ./music3_gen.sh <歌词文件> <风格描述> <输出wav> [时长秒] [seed]
# 示例: ./music3_gen.sh lyrics.txt "acoustic pop, warm female vocals" song.wav 30 7
set -euo pipefail
BASE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="$BASE/../python-venv/bin/python3"   # 全工作台共用环境，由 ./setup.sh 创建

if [ "$#" -lt 3 ]; then
  echo "用法: $0 <歌词文件> <风格描述> <输出wav> [时长秒=30] [seed=7]" >&2
  echo '示例: '"$0"' lyrics.txt "acoustic pop, warm female vocals" song.wav 30 7' >&2
  exit 1
fi

LYRICS="$1"; PROMPT="$2"; OUT="$3"; DUR="${4:-30}"; SEED="${5:-7}"

exec "$PY" "$BASE/music3_gen.py" \
  --lyrics "$LYRICS" \
  --prompt "$PROMPT" \
  --out "$OUT" \
  --duration "$DUR" \
  --seed "$SEED"
