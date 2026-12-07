#!/usr/bin/env bash
# ============================================================
# Panharmon（万籁）一键启动（自动启动两个服务）
#   1) 视频引擎 ComfyUI      → 仅本机内部端口 8188（后端代理调用，无需在浏览器打开）
#   2) 多媒体工作室网页      → http://127.0.0.1:8189（唯一入口；默认监听 0.0.0.0，局域网可访问）
# 用法:  ./start.sh
# 停止:  在本窗口按 Ctrl+C（两个服务一起停）
# ============================================================
set -euo pipefail
BASE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
mkdir -p "$BASE/logs"
PY="$BASE/python-venv/bin/python3"

# 从路径配置后端读取 ComfyUI 端口 / CUDA 可见设备 / 数据目录（项目根执行；读取失败回落默认）
wb_cfg() {
  ( cd "$BASE" && "$PY" -c "from wb import config; c=config.load(); print(c['$1']['$2'])" )
}
wb_path() {
  ( cd "$BASE" && "$PY" -c "from wb import config; c=config.load(); v=c['paths'].get('$1'); print(v if v else '')" )
}
CFG_PORT="$(wb_cfg comfyui port 2>/dev/null || echo 8188)"
CFG_CUDA="$(wb_cfg gpu cuda_visible_devices 2>/dev/null || echo 0)"
CFG_INPUT="$(wb_path input_root 2>/dev/null || true)"
CFG_OUTPUT="$(wb_path output_root 2>/dev/null || true)"

# 端口优先级：命令行参数 > 配置 > 8188
PORT="${1:-${CFG_PORT:-8188}}"
PAGE_PORT=8189
# 工作室网页监听地址：默认 0.0.0.0（局域网可访问，便于远程调试）；只允许本机时设 PANHARMON_WEB_HOST=127.0.0.1
WEB_HOST="${PANHARMON_WEB_HOST:-0.0.0.0}"
LAN_IP="$(hostname -I 2>/dev/null | awk '{print $1}')"

port_busy() { ss -ltn 2>/dev/null | grep -q ":$1 "; }

# 组装 ComfyUI 目录参数：仅使用配置中显式指定的目录；未配置时回落 ComfyUI 默认并打印醒目提示
COMFY_DIR_ARGS=()
if [ -n "$CFG_INPUT" ]; then
  COMFY_DIR_ARGS+=(--input-directory "$CFG_INPUT")
else
  echo "  ⚠️ 未配置输入目录（input_root）：ComfyUI 将使用其默认输入目录；上传/参考素材功能需先在工作台设置中选择。"
fi
if [ -n "$CFG_OUTPUT" ]; then
  mkdir -p "$CFG_OUTPUT/.temp" "$CFG_OUTPUT/video"
  COMFY_DIR_ARGS+=(--output-directory "$CFG_OUTPUT/video" --temp-directory "$CFG_OUTPUT/.temp")
else
  echo "  ⚠️ 未配置产物目录（output_root）：ComfyUI 将使用其默认输出/临时目录；生成与剪辑产物需先在工作台设置中选择。"
fi

# 已在运行的服务就不再重复启动
if port_busy "$PORT"; then
  echo "视频引擎已在运行（端口 $PORT）"
  COMFY_PID=""
else
  # 引擎只在启动时读取 extra_model_paths.yaml：先按当前配置刷新，再启动引擎
  ( cd "$BASE" && "$PY" -c "from pathlib import Path; from wb import config as c; Path('config/extra_model_paths.yaml').write_text(c.render_extra_model_paths(c.load()), encoding='utf-8')" ) \
    || echo "  ⚠️ 刷新 extra_model_paths.yaml 失败，引擎将使用上一次生成的模型目录映射。"
  echo "正在启动视频引擎（首次加载模型约需 1-3 分钟）……"
  export CUDA_VISIBLE_DEVICES="${CFG_CUDA:-0}"   # 按配置绑定 GPU，不占用语音服务的小显卡
  nohup "$PY" -s "$BASE/ComfyUI/main.py" \
    --listen 127.0.0.1 --port "$PORT" \
    "${COMFY_DIR_ARGS[@]}" \
    --extra-model-paths-config "$BASE/config/extra_model_paths.yaml" \
    < /dev/null > "$BASE/logs/comfyui.log" 2>&1 &
  COMFY_PID=$!
  echo "  （引擎日志：$BASE/logs/comfyui.log）"
fi

if port_busy "$PAGE_PORT"; then
  echo "工作室网页已在运行（端口 $PAGE_PORT）"
  PAGE_PID=""
else
  echo "正在启动工作室网页……"
  nohup "$PY" -m uvicorn app:app \
    --host "$WEB_HOST" --port "$PAGE_PORT" --app-dir "$BASE/webui" \
    < /dev/null > "$BASE/logs/h3page.log" 2>&1 &
  PAGE_PID=$!
fi

cleanup() {
  [ -n "${COMFY_PID:-}" ] && kill "$COMFY_PID" 2>/dev/null || true
  [ -n "${PAGE_PID:-}" ] && kill "$PAGE_PID" 2>/dev/null || true
  echo; echo "两个服务已停止。"
}
trap cleanup INT TERM

echo
echo "=============================================================="
echo "  ✅ 启动完成！用浏览器打开下面这个地址："
echo ""
echo "     ➡️  Panharmon · 万籁 工作室：  http://127.0.0.1:$PAGE_PORT"
if [ "$WEB_HOST" = "0.0.0.0" ] && [ -n "$LAN_IP" ]; then
  echo "        局域网 / 远程调试：        http://$LAN_IP:$PAGE_PORT"
fi
echo ""
echo "  首次使用：在「设置 → 路径」中选择模型、素材、产物目录；"
echo "  只想先看版式：打开右上角「示例数据」开关。"
echo "  在本窗口按 Ctrl+C 停止全部服务。"
echo "=============================================================="
wait
