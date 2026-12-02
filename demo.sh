#!/usr/bin/env bash
# 组合 NFT 整包交割账本 —— 演示入口。
# 用法：
#   bash demo.sh                      # 目标 http://127.0.0.1:8000
#   BASE_URL=http://127.0.0.1:8001 bash demo.sh
# 也可以直接运行：python3 scripts/demo.py [BASE_URL]
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON_BIN="${PYTHON:-python3}"

echo "==> NFT 整包交割演示，目标服务：${BASE_URL}"
exec "${PYTHON_BIN}" "${SCRIPT_DIR}/scripts/demo.py" "${BASE_URL}"
