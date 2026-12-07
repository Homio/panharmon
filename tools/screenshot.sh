#!/usr/bin/env bash
# ============================================================
# 无头浏览器截图 + console 错误采集。
#
# 用法:
#   tools/screenshot.sh <URL> <OUT_PNG> [WIDTH] [HEIGHT]
#
# 示例:
#   tools/screenshot.sh "http://127.0.0.1:8199/#/settings" /tmp/settings.png 1440 900
#
# 产物:
#   <OUT_PNG>              截图
#   <OUT_PNG>.console.log 浏览器 stderr / console 日志（含 CONSOLE 行）
#
# 说明: 本机 chromium(snap) 受限于权限，优先使用 google-chrome；
#       仅做本地验证，不启动常驻服务，不写 ~/.cache。
# ============================================================
set -euo pipefail

URL="${1:?usage: screenshot.sh <URL> <OUT_PNG> [WIDTH] [HEIGHT]}"
OUT="${2:?missing OUT_PNG}"
WIDTH="${3:-1440}"
HEIGHT="${4:-900}"

BIN=""
for candidate in google-chrome chromium-browser chromium; do
  if command -v "$candidate" >/dev/null 2>&1; then
    BIN="$candidate"
    break
  fi
done
if [ -z "$BIN" ]; then
  echo "未找到可用的 Chrome/Chromium" >&2
  exit 1
fi

mkdir -p "$(dirname "$OUT")"
CONSOLE_LOG="${OUT}.console.log"

# 关闭首次运行引导、禁用 GPU 与沙箱（本地容器环境），隔离临时用户数据目录到 /dev/shm 之外的本会话目录。
TMP_PROFILE="$(mktemp -d)"
trap 'rm -rf "$TMP_PROFILE"' EXIT

"$BIN" \
  --headless=new \
  --no-sandbox \
  --disable-gpu \
  --hide-scrollbars \
  --no-first-run \
  --disable-dev-shm-usage \
  --user-data-dir="$TMP_PROFILE" \
  --enable-logging=stderr \
  --v=0 \
  --virtual-time-budget=2500 \
  --window-size="${WIDTH},${HEIGHT}" \
  --screenshot="$OUT" \
  "$URL" 2> "$CONSOLE_LOG" || true

echo "截图: $OUT"
echo "console 日志: $CONSOLE_LOG"

# 汇总 console 报错（error / 未捕获异常），退出码不阻断截图产物。
if grep -iE 'CONSOLE.*(error|uncaught|exception)|Uncaught' "$CONSOLE_LOG" >/dev/null 2>&1; then
  echo "--- 检出 console 报错 ---"
  grep -iE 'CONSOLE.*(error|uncaught|exception)|Uncaught' "$CONSOLE_LOG" || true
  exit 2
else
  echo "console 无报错"
  exit 0
fi
