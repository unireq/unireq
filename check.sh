#!/usr/bin/env bash
# unireq 验收脚本：ruff lint + ruff format 检查 + 语法编译 + 单元测试
# 用法：./check.sh（Git Bash / macOS / Linux）；可用 PYTHON=python3 覆盖解释器
set -euo pipefail

cd "$(dirname "$0")"

PYTHON="${PYTHON:-python}"

echo "[1/4] ruff check"
"$PYTHON" -m ruff check .

echo "[2/4] ruff format --check"
"$PYTHON" -m ruff format --check .

echo "[3/4] compileall"
"$PYTHON" -m compileall -q unireq tests

echo "[4/4] unittest"
"$PYTHON" -m unittest discover -s tests -t .

echo "OK: all checks passed"
