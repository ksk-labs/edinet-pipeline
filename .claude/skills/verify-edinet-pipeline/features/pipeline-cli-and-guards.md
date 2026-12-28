# Pipeline CLI and guards

パイプライン CLI とガードは、Worker の構文・単体テスト、`pipeline/` 配下の全一覧取得（`list_repo_files`）禁止 AST ガード、および `pipeline/` の各種 CLI（Silver 変換・タクソノミ差分・D1 同期など）のローカル検証入口を提供する。

## Sub-features

- `cli-worker-tests` は `workers/serving_api.js` の構文チェックと 14 件の単体テストを実行する。
- `cli-ast-guard` は `pipeline/` 配下に未承認の `list_repo_files` 呼び出しが増えていないことを AST で検証する。
- `cli-stdlib-tests` は外部パッケージ不要の単体テストを実行する。
- `cli-full-tests` は `requirements.txt` 導入済み環境で全 `tests/` を実行する。
- `cli-local-convert` は最小 1 書類のローカル XBRL（`$STATE_DIR` 内に一時生成）で `pipeline.cli` の変換と冪等再実行を検証する。
- `cli-serving-sync-dry-run` は D1 書き込みを省略して同期計画 JSON を確認する（ただしキャッシュ不足時は通信が発生する点に注意）。

## How to get to it (user POV)

- リポジトリルートで `.claude/skills/verify-edinet-pipeline/helpers/run_checks.sh <worker|guard|stdlib|all>` を実行する。
- `requirements.txt` 導入済み環境で `python3 -m pipeline.cli`、`python3 -m pipeline.taxonomy diff`、`python3 verification/check_sample_regression.py` を実行する。
- CI では `.github/workflows/tests.yml` が `python -m unittest discover -s tests -v` と `node --check workers/serving_api.js && node --test workers/serving_api.test.mjs` を実行する。

## Driving it with run_checks.sh

Preconditions:

- Node.js 22/24 と Python 3.12 が `PATH` にある。
- `all` および `pipeline.cli` / `pipeline.taxonomy` の実行時のみ、`pip install -r requirements.txt`（`lxml==6.1.3`・`pyarrow==26.0.1`・`huggingface_hub==2.4.0`・`pyyaml==6.0.3`）が必要。

- **Worker 検査.** `.claude/skills/verify-edinet-pipeline/helpers/run_checks.sh worker` を実行する。終了コード `0`、`pass 14`、`fail 0` が出力される。
- **AST ガード.** `.claude/skills/verify-edinet-pipeline/helpers/run_checks.sh guard` を実行する。終了コード `0`、`Ran 2 tests`、`OK` が出力される。
- **依存なしテスト.** `.claude/skills/verify-edinet-pipeline/helpers/run_checks.sh stdlib` を実行する。`tests/test_no_list_repo_files.py`・`test_notesblock.py`・`test_pack.py`・`test_reacquire_workflow.py` がすべて合格し終了コード `0` で終わる。
- **全テスト（依存導入済み環境）.** `.claude/skills/verify-edinet-pipeline/helpers/run_checks.sh all` を実行する。Worker テストと `tests/` の全テストが合格し終了コード `0` で終わる。
- **最小 1 書類変換（依存導入済み環境）.** `PYTHONDONTWRITEBYTECODE=1 "$PYTHON_BIN" -B .claude/skills/verify-edinet-pipeline/helpers/run_cli_sample.py --run-id "$RUN_ID"` を実行する。1 回目で `processed_ok=1`・`failed=0`・数値 2 行（`nil` と非数値が除外され `as_filed`・次元付き）が出力され、2 回目で `skipped=1`・`ok=0`・`silver.parquet` の SHA-256 不変を確認できる。`$STATE_DIR` は自動削除され、`$ARTIFACTS_DIR/pipeline-cli-sample.json` とログ 2 件が残る。
- **証跡記録.** コマンド・stdout・stderr・終了コードを `2>&1 | tee "$ARTIFACTS_DIR/<name>.log"` で保存する（`unittest` は結果を stderr に出力する）。

## Gotchas

- `tests/equiv_check.py` と `verification/reconcile_backfill.py` は日常のローカル PR 検証ではなく、`arelle` 更新時／バックフィル完了判定用のゲートツールである。保証範囲・外部通信依存・盲点は [release-and-backfill-checks.md](./release-and-backfill-checks.md) を参照する。

- `python3 -m pipeline.serving_sync sync --dry-run` は D1 書き込みをスキップするが、`work_dir/cache` に 10 個の入力ファイルが揃っていなければ `download_inputs()` が Hugging Face へ HTTPS 通信する（`pipeline/serving_sync.py`）。オフライン検証では `--dry-run` を安全とみなさないこと。
- `pipeline/discovery.py`・`pipeline/backfill_missing.py`・`pipeline/reacquire.py` は環境変数 `EDINET_API_KEY` を要求し、`pipeline/statements/campaign.py` は `HF_TOKEN` を参照する。秘密情報をログやリポジトリに出さないこと。
- `pyarrow` と `huggingface_hub` が無い環境では `run_checks.sh all` が `ModuleNotFoundError` で失敗する。省略した場合は未実施の理由と合わせて報告する。
- `pipeline.parse` や `pipeline.statements.campaign` の実パースには `arelle-release==2.47.5` が別途必要（`.github/workflows/daily_parse.yml` 参照）。
