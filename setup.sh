#!/usr/bin/env bash
# ============================================================
#  Panharmon（万籁）工作台 · Python 环境一键安装 / 更新
#
#    ./setup.sh            安装：不存在 python-venv 则创建，按 requirements.txt 精确安装，最后自检
#    ./setup.sh --update   升级：全部依赖升到最新兼容版（diffusers 除外），并刷新 requirements.txt
#    ./setup.sh --rebuild  重建：删除 python-venv 后重新安装（环境坏了用）
#    ./setup.sh --check    自检：只验证现有环境能 import / 有 CUDA，不改任何东西
#
#  可选环境变量：
#    PYTHON_BIN=/usr/bin/python3.12        指定解释器（默认依次找 python3.12 / 3.13 / 3.11 / 3.10 / python3，需 3.10–3.13）
#    PIP_INDEX_URL=https://pypi.org/simple 指定 pip 源（默认阿里云镜像 https://mirrors.aliyun.com/pypi/simple/，海外可直接用官方源）
#
#  产物：python-venv/（约 7 GB：GPU 版 torch + CUDA 运行库 5.3G + ComfyUI 前端/模板 0.7G + ML 库）
#  该目录已在 .gitignore 中，开源仓库不携带，任何人 clone 后运行本脚本即可复现。
# ============================================================
set -euo pipefail

BASE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV="$BASE/python-venv"
PY="$VENV/bin/python3"
REQ="$BASE/requirements.txt"
DIFFUSERS_TARBALL="$BASE/music/diffusers-pr-dafe3733.tar.gz"
DIFFUSERS_REF="dafe3733"   # huggingface/diffusers PR #14456 合并前的提交；Music3 的 ModularPipeline 依赖它

log()  { printf '\033[1;34m[setup]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[setup]\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31m[setup] 错误:\033[0m %s\n' "$*" >&2; exit 1; }

MODE=install
case "${1:-}" in
  ""|--install) MODE=install ;;
  --update)     MODE=update ;;
  --rebuild)    MODE=rebuild ;;
  --check)      MODE=check ;;
  -h|--help)    sed -n '2,18p' "$0"; exit 0 ;;
  *) die "未知参数: $1（可用 --update / --rebuild / --check）" ;;
esac

# ---------- 选解释器 ----------
PYTHON_BIN=""
pick_python() {
  local cands=()
  if [ -n "${PYTHON_BIN:-}" ]; then
    "$PYTHON_BIN" -c 'import sys; sys.exit(0 if (3,10)<=sys.version_info[:2]<=(3,13) else 1)' \
      || die "PYTHON_BIN=$PYTHON_BIN 不是 3.10–3.13"
    return
  fi
  cands=(python3.12 python3.13 python3.11 python3.10 python3)
  for c in "${cands[@]}"; do
    command -v "$c" >/dev/null 2>&1 || continue
    if "$c" -c 'import sys; sys.exit(0 if (3,10)<=sys.version_info[:2]<=(3,13) else 1)'; then
      PYTHON_BIN="$(command -v "$c")"; return
    fi
  done
  die "找不到 Python 3.10–3.13（Ubuntu: sudo apt install python3.12 python3.12-venv）"
}

# ---------- 选 pip 源：默认阿里云镜像（国内可靠、海外可用），官方源可用环境变量覆盖 ----------
# 注：本机实测 PyPI 官方 simple 索引能通但下载会中断，故不做自动探测，直接用镜像。
pick_index() {
  INDEX="${PIP_INDEX_URL:-https://mirrors.aliyun.com/pypi/simple/}"
}
pip_install() { "$PY" -m pip install -i "$INDEX" "$@"; }

# ---------- diffusers：固定 PR 版，绝不走 PyPI ----------
install_diffusers() {
  if [ -f "$DIFFUSERS_TARBALL" ]; then
    log "安装 diffusers（本地 PR 包 dafe3733）"
    pip_install --no-deps --force-reinstall "$DIFFUSERS_TARBALL"
  else
    command -v git >/dev/null 2>&1 || die "缺少 $DIFFUSERS_TARBALL 且无 git，无法安装 diffusers PR 版"
    warn "本地无 $DIFFUSERS_TARBALL，改从 GitHub 拉 diffusers@$DIFFUSERS_REF"
    pip_install --no-deps --force-reinstall "diffusers @ git+https://github.com/huggingface/diffusers@${DIFFUSERS_REF}"
  fi
}

# ---------- 锁文件 ----------
freeze_to_req() {
  {
    echo "# Panharmon（万籁）工作台 · Python 依赖锁"
    echo "# 由 setup.sh 生成 / 刷新（./setup.sh --update 会升级并重写本文件），请勿手改"
    echo "# 生成: $(date +%F)  来源环境: $("$PY" -c 'import sys; print("Python %d.%d" % sys.version_info[:2])')"
    echo "# 注意: diffusers 不在此列 —— Music3 依赖 huggingface/diffusers PR #14456 合并前的版本，"
    echo "#       固定由 setup.sh 从 diffusers-pr-dafe3733.tar.gz（仓库内）单独安装，绝不走 PyPI"
    "$PY" -m pip freeze 2>/dev/null | grep -viE '^(diffusers|pip|setuptools|wheel)(==| @)'
  } > "$REQ"
  log "已刷新 requirements.txt（$(grep -cE '==' "$REQ") 个包）"
}

# ---------- 自检 ----------
self_check() {
  [ -x "$PY" ] || die "python-venv 不存在，先运行 ./setup.sh"
  log "自检 $PY"
  BASE="$BASE" "$PY" - <<'PYEOF'
import importlib, os, sys
sys.path.insert(0, os.environ["BASE"])
ok = True
def chk(mod, attr=None):
    global ok
    try:
        m = importlib.import_module(mod)
        if attr:
            getattr(m, attr)
        print(f"  ✓ {mod:<14} {getattr(m, '__version__', '')}")
    except Exception as e:
        ok = False
        print(f"  ✗ {mod:<14} {type(e).__name__}: {str(e)[:80]}")
for mod, attr in [("torch", None), ("torchvision", None), ("torchaudio", None),
                  ("transformers", None), ("accelerate", None),
                  ("diffusers", "ModularPipeline"),
                  ("cv2", None), ("av", None), ("soundfile", None),
                  ("fastapi", None), ("uvicorn", None), ("pydantic", None),
                  ("edge_tts", None), ("piper", None), ("comfy_kitchen", None)]:
    chk(mod, attr)
# 路径配置后端自检：可导入且 resolve 可运行（不触网、不加载模型）
try:
    from wb import config as wb_cfg
    wb_cfg.load()
    wb_cfg.resolve()
    print("  ✓ wb.config      load/resolve 可运行")
except Exception as e:
    ok = False
    print(f"  ✗ wb.config      {type(e).__name__}: {str(e)[:80]}")
import torch
n = torch.cuda.device_count()
print(f"  CUDA 可用: {torch.cuda.is_available()}  设备数: {n}")
if n == 0:
    print("  ⚠ 无可用 CUDA：H3 / Music3 无法运行，AI 剪辑只能走 --no-vlm")
sys.exit(0 if ok else 1)
PYEOF
}

# ---------- 各模式 ----------
do_install() {
  pick_python; pick_index
  if [ -d "$VENV" ] && [ ! -x "$PY" ]; then
    warn "$VENV 残缺，删除重建"; rm -rf -- "$VENV"
  fi
  if [ ! -x "$PY" ]; then
    "$PYTHON_BIN" -m venv --help >/dev/null 2>&1 || die "缺少 venv 模块（Ubuntu: sudo apt install python3.12-venv）"
    log "创建虚拟环境 $VENV（解释器 $PYTHON_BIN）"
    "$PYTHON_BIN" -m venv "$VENV"
  else
    log "python-venv 已存在，复用"
  fi
  log "pip 源: $INDEX"
  log "升级 pip"; pip_install -q -U pip
  [ -f "$REQ" ] || die "缺少 $REQ"
  log "按锁文件安装 $(grep -cE '^[A-Za-z0-9_.-]+==' "$REQ") 个包（首次需下载约 5–6 GB，之后走缓存）…"
  pip_install -r "$REQ"
  install_diffusers
  mkdir -p "$BASE/logs" "$BASE/config"
  self_check
  log "完成 ✅  启动工作台: ./start.sh"
}

do_update() {
  [ -x "$PY" ] || die "python-venv 不存在，先运行 ./setup.sh"
  pick_index
  log "pip 源: $INDEX"
  local before names
  before=$("$PY" -m pip freeze 2>/dev/null | sort)
  log "升级 pip"; pip_install -q -U pip
  names=$(sed -E 's/[=<>!~].*//; s/[[:space:]]//g; /^#|^$/d' "$REQ" | grep -vix 'diffusers' | sort -u)
  log "升级 $(echo "$names" | wc -l) 个包到最新兼容版（diffusers 单独保护）…"
  if ! pip_install -U $names; then
    die "升级失败，环境可能处于半升级状态。建议 ./setup.sh --rebuild 从锁文件重建"
  fi
  install_diffusers
  freeze_to_req
  echo; log "关键包版本变化（旧 → 新）:"
  local after; after=$("$PY" -m pip freeze 2>/dev/null | sort)
  for p in torch triton transformers accelerate comfyui-frontend-package comfyui-workflow-templates opencv-python-headless fastapi; do
    local o n; o=$(echo "$before" | grep -i "^$p==" || true); n=$(echo "$after" | grep -i "^$p==" || true)
    [ "$o" != "$n" ] && printf '    %-32s → %s\n' "${o:-（新增）}" "${n:-（移除）}"
  done
  echo
  self_check
  log "完成 ✅  requirements.txt 已同步为当前版本"
}

do_rebuild() {
  [ -d "$VENV" ] && { warn "删除 $VENV"; rm -rf -- "$VENV"; }
  do_install
}

do_check() { self_check; log "自检通过 ✅"; }

case "$MODE" in
  install) do_install ;;
  update)  do_update ;;
  rebuild) do_rebuild ;;
  check)   do_check ;;
esac
