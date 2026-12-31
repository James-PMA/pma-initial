#!/usr/bin/env bash
# 启动 PMA 记忆服务（默认 http://127.0.0.1:8077）。
# 单 worker：sqlite 单写者，多进程只会放大锁竞争。
# 写接口需要 X-PMA-Token；token 首次启动自动生成到 data/pma.token（0600）。
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
if [ -x "$ROOT/.venv/bin/python" ]; then
  PY="$ROOT/.venv/bin/python"
else
  PY="${PMA_PYTHON:-python3}"
fi
mkdir -p "$ROOT/logs" "$ROOT/data" "$ROOT/audit"
cd "$ROOT"

# 真实执行总闸：默认关。打开后 delegate 的落盘动作才会真的写文件。
export PMA_ALLOW_REAL_EXEC="${PMA_ALLOW_REAL_EXEC:-0}"

exec "$PY" -m uvicorn pma.api:create_app --factory \
  --host "${PMA_HOST:-127.0.0.1}" --port "${PMA_PORT:-8077}" --workers 1 \
  --log-level info >> "$ROOT/logs/pma.log" 2>&1
