# Release and backfill checks

リリース／依存更新／バックフィル用の照合ツール（`tests/equiv_check.py` と `verification/reconcile_backfill.py`）は、日常のローカル PR 検証ではなく、`arelle` の版更新時・バックフィル完了後・補完取得やデータ移行の完了判定に使う重量級の照合入口である。

## Sub-features

- `equiv-arelle-sample` は `tests/equiv_check.py` で標本 8 書類（`tests/equiv_samples.json`、計 9,078 事実）の `pipeline.parse extract-one` 出力を固定期待値と照合する。
- `equiv-silver-direct` は `--silver-dir` 指定時に該当月の Silver parquet 実物とも多重集合で直接照合する。
- `reconcile-population` は `verification/reconcile_backfill.py` で v1 索引母数と v2 月次 `ledger.jsonl` / `silver.parquet` の漏れ・余分・行数一致・`failed` 残存を全数照合する。
- `reconcile-structure` は同スクリプトで結合 parquet のスキーマ (列・型)、`doc_id` の妥当性、月をまたぐ重複、silver 目録に無い parquet 書類の解析目録による説明可否まで検査する。
- `reconcile-missing-classification` は `raw_zip_path` 空の書類を `recovered` / `unobtainable` / `quarantined` / `unexplained` の 4 区分へ分類する。
- `reconcile-classify-unit` は `classify_missing` 関数の判定規則を `tests/test_backfill_missing.py`・`tests/test_reconcile_backfill.py` でオフライン検証する。
- `sample-regression` は `verification/check_sample_regression.py` で試作の確定値 (`prototype/output/silver_sample.parquet`) と本番 Silver の多重集合を比較する。空入力とスキーマの欠落・余分・型不一致も失敗にする (`tests/test_check_sample_regression.py`)。

## How to get to it (user POV)

- `arelle` 版更新時に `python tests/equiv_check.py --zips-dir <DIR> --webcache-dir <DIR> [--silver-dir <DIR>] [--doc-ids ID,...]` を実行する。
- バックフィル・補完取得の完了判定時に `python verification/reconcile_backfill.py --index <v1_index.parquet> --since <YYYY-MM-DD> [--until <YYYY-MM-DD>] --cache-dir <DIR> [--v2-revision <SHA>] [--refresh]` を実行する。
- 判定規則の日常テストとして `python -B -m unittest tests/test_backfill_missing.py tests/test_reconcile_backfill.py tests/test_check_sample_regression.py tests/test_equiv_check.py -v`（`requirements.txt` 導入済み環境）を実行する。

## Driving it with external-boundary-tools

Preconditions:

- 両ツールとも日常のローカル PR 検証（オフライン・秘密情報なし）の必須対象ではない。
- `tests/equiv_check.py` には `requirements.txt` + `arelle-release==2.47.5`、標本 8 書類の `<doc_id>.zip`（EDINET API `type=1` 取得に `EDINET_API_KEY` が必要）、およびタクソノミキャッシュが必要。EDINET の実行は `-s`/`--silent` の下で実行し、取得したタクソノミを `--webcache-dir` へ保存したら以後オフライン再実行できる。
- `verification/reconcile_backfill.py` には `pyarrow`、固定リビジョンの v1 索引 parquet、および対象月の v2 ファイル（`--cache-dir` に無ければトークンなしで Hugging Face 公開データセットへ HTTPS 通信）が必要。
- どちらも通常の `verify` CI ジョブには入れない（`EDINET_API_KEY` や外部パッケージ・大容量データが必要）。実入力化できない理由と必要物は [SKILL.md](../SKILL.md) の「実入力で検証できない箇所」も参照。

- **等価性標本照合（`arelle` 更新時）.** `PYTHONDONTWRITEBYTECODE=1 <python-with-arelle> -B tests/equiv_check.py --zips-dir "$ZIPS_DIR" --webcache-dir "$WEBCACHE_DIR" --silver-dir "$SILVER_DIR"` を実行する。全 8 書類が `OK` かつ `TOTAL MISMATCH DOCS: 0` で終了コード `0` を返す（不一致・zip 欠落・隔離・失敗は `1`）。`--doc-ids` の未知 ID・空指定、マニフェストの空 samples・`total_facts` 不一致も終了コード `1` にする。
- **バックフィル全数照合.** `PYTHONDONTWRITEBYTECODE=1 <python-with-deps> -B verification/reconcile_backfill.py --index "$INDEX_PARQUET" --since 2021-11-01 --until 2026-11-30 --cache-dir "$CACHE_DIR"` を実行する。標準出力に照合 JSON (`status` は `"pass"` / `"fail"`、`failures` に失敗項目と件数、`coverage` に母数・検査月数・枚数)、標準エラーに母数要約が出て、失敗が 0 件なら終了コード `0`（いずれか残存で `1`）。空の母数・スキーマ不一致・目録の壊れた/不正な行・説明できない余分な parquet 書類・月をまたぐ重複も失敗になる。
- **分類規則の単体確認（ローカル可）.** `PYTHONDONTWRITEBYTECODE=1 <python-with-deps> -B -m unittest tests/test_backfill_missing.py tests/test_reconcile_backfill.py tests/test_check_sample_regression.py tests/test_equiv_check.py -v` を実行する。一時失敗（`upload_unconfirmed`・`_RetryableHttpError`・`OSError`・理由なし `EdinetError`）が `unobtainable` ではなく `unexplained` へ倒れること、`rows` 欠落の ok 目録や空入力・列欠落を見逃さないことを含め全件合格し終了コード `0` になる。
- **保証範囲の使い分け.**
  - `tests/equiv_check.py` が **保証すること:** 標本 8 書類における `[element, context_start, context_end, dimension, unit, repr(float(value))]` の厳密一致（許容差なし）と件数一致、および `--silver-dir` 指定時の Silver 実物との多重集合一致。
  - `tests/equiv_check.py` が **保証しないこと:** 標本 8 書類以外の全書類、訂正系譜列（`submit_at`, `is_correction`, `parent_doc_id`, `superseded_by`, `point_in_time`）、スキーマ型・列順、`float()` 変換で丸められる差、既存 Silver と arelle の共通誤り。期待値は既存 Silver から計算した固定スナップショットであり、原文 XBRL からの独立再抽出ではない。
  - `verification/reconcile_backfill.py` が **保証すること:** v1 索引母数に対する `doc_id` の網羅性、月次 `ledger.jsonl` と `silver.parquet` の行数一致、結合 parquet のスキーマ (列・型) と `doc_id` の妥当性、月をまたぐ重複の検出、未収穫書類の 4 区分分類（理由付き `EdinetError` 以外の一時失敗を終了コード `0` にしない）、silver 目録に無い parquet 書類の解析目録による説明可否、空母数の失敗扱い。
  - `verification/reconcile_backfill.py` が **保証しないこと:** 抽出結果の中身（要素・値・単位・期間・次元・訂正系譜・重複有無の正しさ）、`xbrl_flag=false` 等の母数外書類、`unobtainable` 判定理由の現実妥当性、`--cache-dir` 内既存ファイルと v2 `main` の鮮度・同一性 (`--refresh` / `--v2-revision` で運用補完)、`packs/...` 移行後や Gold / D1 の整合。
  - `verification/check_sample_regression.py` が **保証すること:** 試作 21,079 行との受け入れキー・共通全列の多重集合一致、空入力とスキーマの列欠落・余分・型不一致の失敗。**保証しないこと:** 試作値そのものの正しさ（試作値は `prototype/output/verification_report_step2.md` の独立再抽出報告で裏付け）と、`cell` 列を除く列順の一致。

## Gotchas

- 両ツールに `--dry-run` / `--offline` フラグは無い。`reconcile_backfill.py` は `--cache-dir` にファイルが無いと自動で Hugging Face へ HTTPS 取得し、ファイルが存在すると既定では再利用する（鮮度を確かめたいときは `--refresh`、再現性を固定したいときは `--v2-revision`）。
- `reconcile_backfill.py` の v2 取得は一時ファイル経由の原子的置換なので部分ファイルをキャッシュに残さない。`parse/month=...` と `acquisition/month=...` の取得失敗は握りつぶさず `missing_aux_files` に残し、分類は `unexplained` 側へ倒れる。
- `tests/equiv_check.py` は `extract-one` を一時ディレクトリで回すだけで Silver / HF へ書き込まないが、`webcache` が空だと `arelle` が外部通信してタクソノミを取りに行く。
- `equiv_samples.json` の期待値は 2026-11-17 時点で固定されている。`arelle` の版更新以外で期待値を書き換えて不一致を消してはならない。
- 標本 zip を取得するための `EDINET_API_KEY` をリポジトリやログに出さないこと。
- `verification/reconcile_backfill.py` の値・意味の正しさは保証しない。全母数の独立再計算には raw EDINET zip（v1 の日別 tar）と independent extractor が必要で、索引も大容量のため通常の CI では実行しない。
