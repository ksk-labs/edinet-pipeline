# Pipeline CLI and guards

パイプライン CLI とガードは、Worker の構文・単体テスト、`pipeline/` 配下の全一覧取得（`list_repo_files`）禁止 AST ガード、および `pipeline/` の各種 CLI（Silver 変換・タクソノミ差分・D1 同期など）のローカル検証入口を提供する。

## Sub-features

- `cli-worker-tests` は `workers/serving_api.js` の構文チェックと 14 件の単体テストを実行する。
- `cli-ast-guard` は `pipeline/` 配下に未承認の `list_repo_files` 呼び出しが増えていないことを AST で検証する。
- `cli-stdlib-tests` は外部パッケージ不要の単体テストを実行する。
- `cli-full-tests` は `requirements.txt` 導入済み環境で全 `tests/` を実行する。
- `cli-local-convert` は公開 HF の実 EDINET 書類 1 件（有価証券報告書 `S100Y7EJ`, doc_type=120）を実入力にして `pipeline.cli` の変換・冪等再実行・実 Silver 照合を検証する。
- `cli-serving-sync-dry-run` は D1 書き込みを省略して同期計画 JSON を確認する（ただしキャッシュ不足時は通信が発生する点に注意）。

## How to get to it (user POV)

- リポジトリルートで `.claude/skills/verify-edinet-pipeline/helpers/run_checks.sh <worker|guard|stdlib|all>` を実行する。`all` は venv の python を `PATH` に通して実行する。
- `requirements.txt` 導入済み環境で `python3 -m pipeline.cli`、`python3 -m pipeline.taxonomy diff`、`python3 verification/check_sample_regression.py` を実行する。
- CI では `.github/workflows/tests.yml` が `python -m unittest discover -s tests -v` と `node --check workers/serving_api.js && node --test workers/serving_api.test.mjs` を実行し、`verify` ジョブで実データの harness と `run_cli_sample.py` を実行する。

## Driving it with run_checks.sh

Preconditions:

- Node.js 22/24 と Python 3.12 が `PATH` にある。
- `all` および `run_cli_sample.py` / 実データ harness の起動には、別途作成した venv に `pip install -r requirements.txt`（`lxml==6.1.3`・`pyarrow==26.0.1`・`huggingface_hub==2.4.0`・`pyyaml==6.0.3`）が必要（例: `/tmp/edinet-verify-venv`）。`PATH="/tmp/edinet-verify-venv/bin:$PATH"` で `run_checks.sh` の `python3` も venv を指す。
- `run_cli_sample.py` は初回のみ `huggingface.co` へのトークンなし HTTPS 通信で実 zip・pack index・実 Silver を取得する（約 7.7MB）。キャッシュは既定で `~/.cache/edinet-pipeline-verify/cli-real-input`（`--cache-dir` で変更可）。

- **Worker 検査.** `.claude/skills/verify-edinet-pipeline/helpers/run_checks.sh worker` を実行する。終了コード `0`、`pass 14`、`fail 0` が出力される。
- **AST ガード.** `.claude/skills/verify-edinet-pipeline/helpers/run_checks.sh guard` を実行する。終了コード `0`、`Ran 2 tests`、`OK` が出力される。
- **依存なしテスト.** `.claude/skills/verify-edinet-pipeline/helpers/run_checks.sh stdlib` を実行する。`tests/test_no_list_repo_files.py`・`test_notesblock.py`・`test_pack.py`・`test_reacquire_workflow.py` がすべて合格し終了コード `0` で終わる（2026-12 時点で 77 tests OK）。
- **全テスト（依存導入済み環境）.** `PATH="/tmp/edinet-verify-venv/bin:$PATH" .claude/skills/verify-edinet-pipeline/helpers/run_checks.sh all` を実行する。Worker テストと `tests/` の全テストが合格し終了コード `0` で終わる（2026-12 時点で 764 tests OK）。
- **実 EDINET 書類 1 件変換（依存導入済み環境）.** `PYTHONDONTWRITEBYTECODE=1 "$PYTHON_BIN" -B .claude/skills/verify-edinet-pipeline/helpers/run_cli_sample.py --run-id "$RUN_ID"` を実行する。実在の有価証券報告書 `S100Y7EJ`（doc_type=120、提出日 2026-05-29、2026-12 時点で 544 行）が `jobs.csv` と日別 tar（実 zip そのまま）に使われ、1 回目で `processed_ok=1`・`failed=0`・`skipped_done=0` と実 Silver `silver/month=2026-05/silver.parquet` の同 doc_id 行との抽出値一致（`superseded_by` を除く全比較列、差分 0）、2 回目で `skipped=1`・`ok=0`・`failed=0`・`silver.parquet` の SHA-256 不変を確認できる。`$STATE_DIR` は自動削除され、`$ARTIFACTS_DIR/pipeline-cli-sample.json` とログ 2 件が残る。証跡には `fixture_kind: "real_hf_edinet_zip_doc_type_120"`・実 doc_id・zip SHA-256・pack offset・照合結果が記録される。
- **実入力の出所メモ.** `packs/raw/2026/10/15.tar` の 58 zip を確認したところ、有価証券報告書は訂正版 `S100Z8HN`（doc_type=130）のみで原本の doc_type=120 が無かった。そのため原本 120 の `S100Y7EJ` を `packs/index/raw-2026-05.jsonl` の offset/size/sha256 に従って `packs/raw/2026/05/29.tar` から HTTP Range で 1 件取得している。`acquisition/month=2026-10/ledger.jsonl` は現行 HF データセットに存在しないため、`silver/month=2026-05/ledger.jsonl` と実 parquet、pack index で doc_id・submit_at・raw_zip_path を確認する。
- **証跡記録.** コマンド・stdout・stderr・終了コードを `2>&1 | tee "$ARTIFACTS_DIR/<name>.log"` で保存する（`unittest` は結果を stderr に出力する）。

## Gotchas

- `tests/equiv_check.py` と `verification/reconcile_backfill.py` は日常のローカル PR 検証ではなく、`arelle` 更新時／バックフィル完了判定用のゲートツールである。保証範囲・外部通信依存・盲点は [release-and-backfill-checks.md](./release-and-backfill-checks.md) を参照する。
- `tests/equiv_check.py` の標本 8 書類は `EDINET_API_KEY`・`arelle-release==2.47.5`・タクソノミキャッシュが必要で、標準 `requirements.txt` には含まれない。通常の `verify` ジョブでは実行しない。
- `python3 -m pipeline.serving_sync sync --dry-run` は D1 書き込みをスキップするが、`work_dir/cache` に 10 個の入力ファイルが揃っていなければ `download_inputs()` が Hugging Face へ HTTPS 通信する（`pipeline/serving_sync.py`）。オフライン検証では `--dry-run` を安全とみなさないこと。実データ検証で得た入力キャッシュ（`prepare_real_db.py` の `--cache-dir`）は `serving_sync` のファイル名形式と同じなので、`work_dir/cache` へコピーすれば再利用できる。
- `pipeline/discovery.py`・`pipeline/backfill_missing.py`・`pipeline.reacquire.py` は環境変数 `EDINET_API_KEY` を要求し、`pipeline/statements/campaign.py` は `HF_TOKEN` を参照する。秘密情報をログやリポジトリに出さないこと。鍵なしの EDINET API は 401 になる。
- `pyarrow` と `huggingface_hub` が無い環境では実データ harness 起動・`run_checks.sh all`・`run_cli_sample.py` が `ModuleNotFoundError` で失敗する。省略した場合は未実施の理由と合わせて報告する。
- `pipeline.parse` や `pipeline.statements.campaign` の実パースには `arelle-release==2.47.5` が別途必要（`.github/workflows/daily_parse.yml` 参照）。
- `run_cli_sample.py` の実 Silver 照合は単一書類の `jobs.csv` を使うため `superseded_by` を比較対象外にしている（実 Silver は後続訂正 `S100Z8HN` を指すが、jobs.csv には索引全体の訂正系譜が無い）。他列は完全一致する。
