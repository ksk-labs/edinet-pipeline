# Pipeline CLI and guards

パイプライン CLI とガードの検証入口。AST ガードの対象は `tests/test_no_list_repo_files.py`・`tests/test_no_silent_exceptions.py`、CLI 変換は `pipeline.cli`、スクリプト検査は `helpers/run_checks.sh` を使う。

## Sub-features

- `cli-worker-tests` は `workers/serving_api.js` の構文チェックと単体テストを実行する。
- `cli-ast-guard` は `pipeline/` の `list_repo_files` 禁止と、`pipeline/`・`verification/`・`.claude/skills/` の例外黙殺禁止を検査する。
- `cli-stdlib-tests` は外部パッケージ不要の単体テストを実行する。
- `cli-full-tests` は `requirements.txt` 導入済み環境で全 `tests/` を実行する。
- `cli-local-convert` は公開 HF の実 EDINET 書類 1 件（有価証券報告書 `S100Y7EJ`, doc_type=120）で `pipeline.cli` の変換・冪等再実行・実 Silver 照合を検証する。
- `cli-serving-sync-dry-run` は D1 書き込みを省略して同期計画 JSON を確認する（キャッシュ不足時は通信する）。

## How to get to it (user POV)

- リポジトリルートで `.claude/skills/verify-edinet-pipeline/helpers/run_checks.sh <worker|guard|stdlib|all>` を実行する。`all` は venv の python を `PATH` に通す。
- `requirements.txt` 導入済み環境で `python3 -m pipeline.cli`、`python3 -m pipeline.taxonomy diff`、`python3 verification/check_sample_regression.py` を実行する。
- CI では `.github/workflows/tests.yml` が unittest・Worker テスト・実データ verify を実行する。

## Driving it with run_checks.sh

Preconditions:

- Node.js 22/24 と Python 3.12 が `PATH` にある。
- `all` および `run_cli_sample.py` / 実データ harness の起動には、別途作成した venv に `pip install -r requirements.txt` が必要（例: `/tmp/edinet-verify-venv`）。
- `run_cli_sample.py` は初回のみ `huggingface.co` へのトークンなし HTTPS 通信で実 zip・pack index・実 Silver を取得し、キャッシュする。

- **Worker 検査.** `.claude/skills/verify-edinet-pipeline/helpers/run_checks.sh worker` を実行し、終了コード `0` を確認する。
- **AST ガード.** `.claude/skills/verify-edinet-pipeline/helpers/run_checks.sh guard` を実行し、終了コード `0` を確認する。
- **依存なしテスト.** `.claude/skills/verify-edinet-pipeline/helpers/run_checks.sh stdlib` を実行し、終了コード `0` を確認する。
- **全テスト（依存導入済み環境）.** `PATH="/tmp/edinet-verify-venv/bin:$PATH" .claude/skills/verify-edinet-pipeline/helpers/run_checks.sh all` を実行し、終了コード `0` を確認する。
- **実 EDINET 書類 1 件変換（依存導入済み環境）.** `PYTHONDONTWRITEBYTECODE=1 "$PYTHON_BIN" -B .claude/skills/verify-edinet-pipeline/helpers/run_cli_sample.py --run-id "$RUN_ID"` を実行する。1 回目は `processed_ok=1`・`failed=0` と実 Silver との抽出値一致、2 回目は `skipped=1`・`ok=0`・`silver.parquet` の SHA-256 不変を確認する。証跡には `fixture_kind`・実 doc_id・zip SHA-256・pack offset・照合結果が残る。
- **証跡記録.** コマンド・stdout・stderr・終了コードを `2>&1 | tee "$ARTIFACTS_DIR/<name>.log"` で保存する（`unittest` は結果を stderr に出力する）。

## Gotchas

- `tests/equiv_check.py` と `verification/reconcile_backfill.py` の保証範囲・外部通信依存は [release-and-backfill-checks.md](./release-and-backfill-checks.md) を参照する。
- `tests/equiv_check.py` の標本 8 書類は `EDINET_API_KEY`・`arelle-release==2.47.5`・タクソノミキャッシュが必要で、標準 `requirements.txt` には含まれない。
- `python3 -m pipeline.serving_sync sync --dry-run` は D1 書き込みをスキップするが、`work_dir/cache` が不完全なら Hugging Face へ HTTPS 通信する。オフライン安全とみなさないこと。実データ検証の入力キャッシュは `work_dir/cache` へコピーして再利用できる。
- `pipeline/discovery.py`・`pipeline/backfill_missing.py`・`pipeline.reacquire.py` は `EDINET_API_KEY`、`pipeline/statements/campaign.py` は `HF_TOKEN` を参照する。秘密情報をログやリポジトリに出さない。
- `pyarrow` と `huggingface_hub` が無い環境では実データ harness 起動・`run_checks.sh all`・`run_cli_sample.py` が `ModuleNotFoundError` で失敗する。未実施の理由と合わせて報告する。
- `pipeline.parse` や `pipeline.statements.campaign` の実パースには `arelle-release==2.47.5` が別途必要。
- `run_cli_sample.py` の実 Silver 照合は単一書類の `jobs.csv` を使うため `superseded_by` を比較対象外にしている（後続訂正の系譜を計算する索引全体が無い）。他列は完全一致する。
