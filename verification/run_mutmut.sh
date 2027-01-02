#!/usr/bin/env bash
# 選定した危険箇所に mutmut を実行する。
# 使い方:
#   PYTHON_BIN=/path/to/venv/bin/python verification/run_mutmut.sh
# 事前に PYTHON_BIN の環境へ `pip install -r requirements-dev.txt` を済ませる。
# 結果は mutants/ に残る。詳細は
#   "$PYTHON_BIN" -m mutmut results
# で確認できる。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

PYTHON_BIN="${PYTHON_BIN:-python3}"
if ! "$PYTHON_BIN" -c "import mutmut" >/dev/null 2>&1; then
  echo "mutmut が見つかりません。先に $PYTHON_BIN -m pip install -r requirements-dev.txt を実行してください。" >&2
  exit 1
fi

# mutmut の子プロセスでは Hypothesis の例数を絞り、CI の通常テスト
# (既定の例数) と両立させずに現実的な時間で全変異を回す。
export HYPOTHESIS_MAX_EXAMPLES="${HYPOTHESIS_MAX_EXAMPLES:-8}"

rm -rf mutants
exec "$PYTHON_BIN" -m mutmut run "$@"
