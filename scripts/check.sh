#!/usr/bin/env bash
# Checks the code without running it. Stops at the first problem.
#
#   scripts/check.sh
#
# To fix style problems:  uv run ruff check --fix && uv run ruff format
set -euo pipefail
cd "$(dirname "$0")/.."

echo "1. Style"
uv run ruff check
uv run ruff format --check

echo "2. Types"
uv run --group compare pyright   # with LangGraph and DBOS, because the comparison uses them

echo "3. Folder rules"
uv run lint-imports
