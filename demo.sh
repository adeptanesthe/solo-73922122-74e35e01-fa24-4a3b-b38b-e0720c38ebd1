#!/usr/bin/env bash
# 组合 NFT 整包交割账本 + 待分版税分账领款 —— 演示入口。
# 用法：
#   bash demo.sh                      # 目标 http://127.0.0.1:8000
#   BASE_URL=http://127.0.0.1:8001 bash demo.sh
# 也可以直接运行：
#   python3 scripts/demo.py [BASE_URL]            完整业务故事（含第 9 章版税拆包后领款）
#   python3 scripts/royalty_tail_demo.py [BASE_URL] 尾差分配 + 重送幂等专项
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON_BIN="${PYTHON:-python3}"

echo "==> NFT 整包交割 + 版税分账演示，目标服务：${BASE_URL}"

echo; echo "########## 1/2 完整端到端故事 scripts/demo.py ##########"
"${PYTHON_BIN}" "${SCRIPT_DIR}/scripts/demo.py" "${BASE_URL}"

echo; echo "########## 2/2 尾差分配与重送专项 scripts/royalty_tail_demo.py ##########"
"${PYTHON_BIN}" "${SCRIPT_DIR}/scripts/royalty_tail_demo.py" "${BASE_URL}"

echo; echo "==> 全部演示脚本通过。"
