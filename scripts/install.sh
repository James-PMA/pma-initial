#!/usr/bin/env bash
# PMA 初始版 · 一键安装
# 做四件事：建虚拟环境(.venv) -> 装依赖 -> 初始化空库 -> 后台启动服务并等它就绪。
# 用法：
#   bash scripts/install.sh                         # 安装并启动，然后提示去起名
#   bash scripts/install.sh --name "小满"           # 安装、启动，并顺手起好名字
#   bash scripts/install.sh --name "小满" --owner "张三"
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
NAME=""
OWNER=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --name) NAME="${2:-}"; shift 2 ;;
    --owner) OWNER="${2:-}"; shift 2 ;;
    -h|--help) sed -n '2,8p' "$0"; exit 0 ;;
    *) echo "未知参数：$1" >&2; exit 2 ;;
  esac
done

PYTHON_BIN="${PMA_PYTHON:-python3}"
if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
  echo "找不到 python3，请先安装 Python 3.10 或更高版本。" >&2
  exit 1
fi
PYVER="$("$PYTHON_BIN" -c 'import sys;print("%d.%d"%sys.version_info[:2])')"
MAJOR="${PYVER%%.*}"; MINOR="${PYVER##*.}"
if [ "$MAJOR" -lt 3 ] || { [ "$MAJOR" -eq 3 ] && [ "$MINOR" -lt 10 ]; }; then
  echo "需要 Python 3.10+，当前是 ${PYVER}。" >&2
  exit 1
fi

cd "$ROOT"

echo "[1/4] 建虚拟环境 .venv ..."
if [ ! -x ".venv/bin/python" ]; then
  "$PYTHON_BIN" -m venv .venv
fi
PY="$ROOT/.venv/bin/python"

echo "[2/4] 安装依赖 ..."
"$PY" -m pip install --quiet --upgrade pip
"$PY" -m pip install --quiet -r requirements.txt

echo "[3/4] 初始化空库 ..."
mkdir -p data logs audit
"$PY" -c "from pma import db; db.init_db().close(); print('  空库就绪：data/pma.db（0 张卡）')"

PORT="${PMA_PORT:-8077}"
HOST="${PMA_HOST:-127.0.0.1}"
BASE="http://$HOST:$PORT"

if curl -s -m 2 "$BASE/health" >/dev/null 2>&1; then
  echo "  服务已在运行：$BASE"
else
  echo "[4/4] 后台启动服务（${BASE}）..."
  nohup bash scripts/start_pma.sh >/dev/null 2>&1 &
  echo $! > logs/pma.pid
  READY=0
  for _ in $(seq 1 40); do
    if curl -s -m 2 "$BASE/health" >/dev/null 2>&1; then READY=1; break; fi
    sleep 0.5
  done
  if [ "$READY" -ne 1 ]; then
    echo "服务没起来，最近日志：" >&2
    tail -n 30 logs/pma.log >&2 || true
    exit 1
  fi
  echo "  服务已就绪：$BASE/health"
fi

if [ -n "$NAME" ]; then
  echo "起名字：$NAME"
  PMA_BASE_URL="$BASE" "$PY" scripts/set_name.py --name "$NAME" ${OWNER:+--owner "$OWNER"}
else
  echo
  echo "安装完成。还差最后一步 —— 给它起个名字（只能做一次，之后改名用 --force）："
  echo "    $PY scripts/set_name.py --name \"你想叫的名字\" --owner \"你的称呼\""
  echo "起好名字后，运行 $PY scripts/mount_cli.py status 确认 named=true。"
fi
