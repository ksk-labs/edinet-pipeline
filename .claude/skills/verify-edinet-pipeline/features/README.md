# edinet-pipeline verification map

このディレクトリは `edinet-pipeline` の利用者向け挙動を検証するための正本マップである。検証を実行する前にこの索引を読み、該当する機能ファイルをレシピとして使うこと。

## Baseline preconditions

- 主サーフェス（提供層 HTTP API）は `serving_harness.mjs launch --run-id "$RUN_ID"` で `127.0.0.1` の一時ポートに隔離起動する。**既定は実データモード**で、公開 Hugging Face データセット `Yoshi-Dai/financial-lakehouse-v2` の実 Gold/マスタ 10 ファイルから `pipeline.serving_sync.build_target()` で構築した実 `serving.sqlite` を使う。
- 状態ディレクトリは `${TMPDIR:-/tmp}/edinet-pipeline-verify-$RUN_ID`（`os.tmpdir()` 配下の使い捨て SQLite DB 約 100〜150MB）、証跡ディレクトリは `${EDINET_VERIFY_ARTIFACTS_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/edinet-pipeline-verify/artifacts}/$RUN_ID`（リポジトリ外）を使う。取得キャッシュは `${EDINET_VERIFY_CACHE_DIR:-${XDG_CACHE_HOME:-$HOME/.cache}/edinet-pipeline-verify}/hf-inputs`（state_dir の外）に置き、cleanup 後も残る。並行実行しても状態が共有されないようにする。
- `snapshot_date`・`gold_generated_at`・各表件数・会社 ID/名称/証券コードは実データのスナップショット更新で変わる。**固定の合成値（架空の会社名・コード・ID）を期待値にしない**。実行時に `/v1/meta`・`/v1/companies` 等の応答や `doctor` の SQLite 実測値から取得して判定する。
- 合成シード（架空 4 社）は `launch --synthetic` を明示したときだけ使う。実データ検証の代役にはしない。
- 駆動前に `serving_harness.mjs doctor --run-id "$RUN_ID"` を実行し、`"status": "healthy"`（PID 所有権・`workers/serving_api.js` SHA-256・SQLite 件数・`/v1/meta` の `snapshot_date` と件数一致・CORS）を確認する。
- この検証 run が起動していないインスタンスは絶対に操作・停止しない。
- 本番の D1・本番認証情報・EDINET API へは接続・書き込みしない。Hugging Face `Yoshi-Dai/financial-lakehouse-v2` は公開データをトークンなしで読み取り専用で取得するだけに使う。

## Driving conventions

- 各レシピは特に明記がない限りベースライン状態から開始する。
- 座標や実装内部の非公開関数ではなく、公開ルート（`/v1/...`）・クエリ引数・HTTP ヘッダ・公開 CLI コマンドを使う。
- コマンドは引用符とフラグをそのままリテラルとして扱う。
- 提供層 HTTP API の操作と証跡取得は `serving_harness.mjs capture`（または `curl`）で実行する。
- 構文検査・単体テスト・AST ガードは `helpers/run_checks.sh` で実行する。
- CLI の実入力変換は `helpers/run_cli_sample.py`（実 EDINET zip `S100Y7EJ`、`doc_type=120`）を使う。
- 検証終了時（失敗時も含む）に `serving_harness.mjs cleanup --run-id "$RUN_ID"` を実行する。state_dir だけを削除し、証跡ディレクトリと取得キャッシュは削除しない。

## Proof and skip reporting

- 最終状態だけでなく、操作（リクエストまたはコマンド）と結果状態の両方を記録する。
- HTTP API 証跡にはメソッド・URL・リクエストヘッダ・HTTP ステータス・レスポンスヘッダ（CORS を含む）・JSON 本文・`worker_sha256`・`data_mode` を残す。
- CLI 証跡にはコマンド・stdout・stderr・終了コード・`fixture_kind`・実入力の由来・実 Silver との照合結果を残す。
- すべての証跡に機能 ID と使用した入口を記録する。
- 到達できない経路がある場合は、試行したコマンドと未充足の前提条件をそのまま報告する。別の入口で代用して検証済みにしない。

## Feature entry contract

各機能ファイルは H1 タイトルと利用者から見える挙動の 1 段落で始まり、次の 4 つの H2 をこの順序で持つ。

1. `Sub-features` は短い ID と 1 行ずつの挙動を列挙する。
2. `How to get to it (user POV)` は利用者側の全入口を列挙する。
3. `Driving it with <harness>` は `Preconditions:` で始まり、各操作・実行コマンド・観測結果を組にした箇条書きを並べる。
4. `Gotchas` は検証を浪費・無効化する落とし穴を列挙する。

## Features

- [Meta and HTTP contract](./serving-api-meta.md) は `/v1/meta`、CORS 付与、`OPTIONS` プリフライト、`405` / `404` 応答を扱う。
- [Search companies](./serving-api-companies.md) は `/v1/companies` の名称検索（`q` と LIKE エスケープ）、コード検索（`code`）、ページングと `400` 検証を扱う。
- [Company detail and time series](./serving-api-company-detail.md) は `/v1/companies/:id` と `annual` / `quarterly` / `dividends` / `events` の取得順と `404` 応答を扱う。
- [Screen companies by indicator](./serving-api-screen.md) は `/v1/screen` の指標指定・上下限フィルタ・降順整列・未知指標 / 不正値拒否を扱う。
- [Pipeline CLI and guards](./pipeline-cli-and-guards.md) は Worker テスト、`list_repo_files` AST ガード、`pipeline.cli` の実 EDINET 1 書類変換（冪等性・実 Silver 照合含む）と `serving_sync --dry-run` の注意点を扱う。
- [Release and backfill checks](./release-and-backfill-checks.md) は `tests/equiv_check.py`（`arelle` 版更新時の標本照合）と `verification/reconcile_backfill.py`（バックフィル全数照合）の保証範囲と位置づけを扱う。
