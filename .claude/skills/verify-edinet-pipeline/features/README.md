# edinet-pipeline verification map

このディレクトリは `edinet-pipeline` の利用者向け挙動を検証するための正本マップである。検証を実行する前にこの索引を読み、該当する機能ファイルをレシピとして使うこと。

## Baseline preconditions

- 主サーフェス（提供層 HTTP API）は `serving_harness.mjs launch --run-id "$RUN_ID"` で `127.0.0.1` の一時ポートに隔離起動する。
- 状態ディレクトリは `${TMPDIR:-/tmp}/edinet-pipeline-verify-$RUN_ID`（`os.tmpdir()` 配下の使い捨て SQLite DB）、証跡ディレクトリは `${EDINET_VERIFY_ARTIFACTS_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/edinet-pipeline-verify/artifacts}/$RUN_ID`（リポジトリ外）を使う。並行実行しても状態が共有されないようにする。
- 初期シードには 4 社（`1`: `株式会社アルファ` / `E00001` / `11110`、`2`: `株式会社ベータ` / `E00002` / `22220`、`3`: `株式会社ガンマ` / `E00003` / 証券コードなし、`4`: `株式会社テスト100%_x\y` / `E00004` / `44440`）と `snapshot_date: "2026-11-20"` が入る。
- 駆動前に `serving_harness.mjs doctor --run-id "$RUN_ID"` を実行し、`"status": "healthy"`（PID 所有権・`workers/serving_api.js` SHA-256・SQLite 件数・`/v1/meta` 一致）を確認する。
- この検証 run が起動していないインスタンスは絶対に操作・停止しない。
- 本番の D1・Hugging Face `Yoshi-Dai/financial-lakehouse-v2`・EDINET API には接続・書き込みしない。

## Driving conventions

- 各レシピは特に明記がない限りベースライン状態から開始する。
- 座標や実装内部の非公開関数ではなく、公開ルート（`/v1/...`）・クエリ引数・HTTP ヘッダ・公開 CLI コマンドを使う。
- コマンドは引用符とフラグをそのままリテラルとして扱う。
- 提供層 HTTP API の操作と証跡取得は `serving_harness.mjs capture`（または `curl`）で実行する。
- 構文検査・単体テスト・AST ガードは `helpers/run_checks.sh` で実行する。
- 検証終了時（失敗時も含む）に `serving_harness.mjs cleanup --run-id "$RUN_ID"` を実行する。証跡ディレクトリは削除しない。

## Proof and skip reporting

- 最終状態だけでなく、操作（リクエストまたはコマンド）と結果状態の両方を記録する。
- HTTP API 証跡にはメソッド・URL・リクエストヘッダ・HTTP ステータス・レスポンスヘッダ（CORS を含む）・JSON 本文・`worker_sha256` を残す。
- CLI 証跡にはコマンド・stdout・stderr・終了コードを残す。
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
- [Pipeline CLI and guards](./pipeline-cli-and-guards.md) は Worker テスト、`list_repo_files` AST ガード、`pipeline.cli` 最小 1 書類変換（冪等性含む）と `serving_sync --dry-run` の注意点を扱う。
- [Release and backfill checks](./release-and-backfill-checks.md) は `tests/equiv_check.py`（`arelle` 版更新時の標本照合）と `verification/reconcile_backfill.py`（バックフィル全数照合）の保証範囲と位置づけを扱う。
