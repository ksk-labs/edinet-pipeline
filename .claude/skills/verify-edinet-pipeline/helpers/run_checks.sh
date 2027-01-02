#!/usr/bin/env bash
# edinet-pipeline の読み取り専用チェック（構文検査・Worker テスト・Python テスト/AST ガード）を実行する。
# 使い方:
#   .claude/skills/verify-edinet-pipeline/helpers/run_checks.sh <worker|guard|stdlib|all>
set -euo pipefail

MODE="${1:-all}"
REPO_ROOT="$(cd "$(dirname "$0")/../../../.." && pwd)"
cd "$REPO_ROOT"

run_worker() {
  echo "[worker] node --check workers/serving_api.js"
  node --check workers/serving_api.js
  echo "[worker] node --test workers/serving_api.test.mjs"
  node --test workers/serving_api.test.mjs
}

run_guard() {
  echo "[guard] python3 -B -m unittest tests/test_no_list_repo_files.py tests/test_no_silent_exceptions.py tests/test_pr_ready_gate.py tests/test_verify_skill_docs.py -v"
  python3 -B -m unittest \
    tests/test_no_list_repo_files.py \
    tests/test_no_silent_exceptions.py \
    tests/test_pr_ready_gate.py \
    tests/test_verify_skill_docs.py \
    -v
}

run_stdlib() {
  echo "[stdlib] 外部依存 (pyarrow / huggingface_hub) 不要の単体テスト"
  python3 -B -m unittest \
    tests/test_no_list_repo_files.py \
    tests/test_notesblock.py \
    tests/test_pack.py \
    tests/test_reacquire_workflow.py \
    -v
}

run_all() {
  run_worker
  echo "[python] python3 -B -m unittest discover -s tests -v"
  python3 -B -m unittest discover -s tests -v
}

case "$MODE" in
  worker) run_worker ;;
  guard) run_guard ;;
  stdlib) run_stdlib ;;
  all) run_all ;;
  *)
    echo "使い方: $0 <worker|guard|stdlib|all>" >&2
    exit 2
    ;;
esac
