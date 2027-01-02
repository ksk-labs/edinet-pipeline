# edinet-pipeline verification map

検証を実行する前にこの索引を読み、該当する機能ファイルをレシピとして使う。

## Baseline

- 提供層 API は `serving_harness.mjs launch --run-id "$RUN_ID"` で隔離起動する（既定は公開 HF データ由来の実データモード）。
- 駆動前に `doctor` が `"status": "healthy"` を返すことを確認する。起動していない run は操作・停止しない。
- `snapshot_date`・件数・会社 ID/名称/コードは実データで変わる。固定の合成値を期待値にせず、実行時の応答や `doctor` の SQLite 実測値から取得する。
- 合成シードは `launch --synthetic` を明示したときだけ使う。
- 本番の D1・本番認証情報・EDINET API へは接続・書き込みしない。HF `Yoshi-Dai/financial-lakehouse-v2` は公開データをトークンなしで読み取り専用取得するだけに使う。

## Conventions

- 公開ルート（`/v1/...`）・クエリ・HTTP ヘッダ・公開 CLI コマンドだけを使い、内部関数やテスト専用経路で代用しない。
- HTTP の操作と証跡は `serving_harness.mjs capture`（または `curl`）で残す。コマンドは引用符とフラグをそのまま渡す。
- テストと AST ガードは `helpers/run_checks.sh`、CLI の実入力変換は `helpers/run_cli_sample.py` を使う。
- 終了時（失敗時も含む）に `cleanup` を実行し、`$STATE_DIR` だけを消して証跡と取得キャッシュを残す。
- 操作と結果状態の両方を残す。到達できない経路は試行コマンドと未充足の前提を報告し、別経路で検証済みにしない。
- 機能ファイルの見出し構造と相対リンクは `tests/test_verify_skill_docs.py` が検査する。

## Features

- [Meta and HTTP contract](./serving-api-meta.md) は `/v1/meta`、CORS 付与、`OPTIONS` プリフライト、`405` / `404` 応答を扱う。
- [Search companies](./serving-api-companies.md) は `/v1/companies` の名称検索（`q` と LIKE エスケープ）、コード検索（`code`）、ページングと `400` 検証を扱う。
- [Company detail and time series](./serving-api-company-detail.md) は `/v1/companies/:id` と `annual` / `quarterly` / `dividends` / `events` の取得順と `404` 応答を扱う。
- [Screen companies by indicator](./serving-api-screen.md) は `/v1/screen` の指標指定・上下限フィルタ・降順整列・未知指標 / 不正値拒否を扱う。
- [Pipeline CLI and guards](./pipeline-cli-and-guards.md) は Worker テスト、AST ガード、`pipeline.cli` の実 EDINET 1 書類変換、`serving_sync --dry-run` の注意点を扱う。
- [Release and backfill checks](./release-and-backfill-checks.md) は `tests/equiv_check.py` と `verification/reconcile_backfill.py` の保証範囲と位置づけを扱う。
