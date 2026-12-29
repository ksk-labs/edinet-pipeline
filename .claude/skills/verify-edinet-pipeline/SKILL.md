---
name: verify-edinet-pipeline
description: "edinet-pipeline の提供層読み取り専用 HTTP API（workers/serving_api.js、D1/SQLite バックエンド）と Python CLI パイプライン（pipeline/）をローカルで隔離起動・操作・証跡保存して検証するスキル。API のルーティング・検索・スクリーニング・CORS や CLI ガード・回帰チェックを実動作で確認するときに使う。"
---

# verify-edinet-pipeline

`edinet-pipeline` は2つの利用者向け面（サーフェス）を持つ。

- **主サーフェス（ローカル HTTP API）:** Cloudflare Worker `workers/serving_api.js`（公開・読み取り専用 JSON API、認証なし、GET/OPTIONS のみ、`env.DB` で D1 に接続）。ローカル検証では Node.js 22/24 組み込みの `node:http` と `node:sqlite` を使い、本体を改変せずそのまま `127.0.0.1` の一時ポートで起動する。
- **副サーフェス（Python CLI パイプライン）:** `pipeline/` 配下のバッチ・点検・同期コマンド（入口は `python3 -m pipeline.cli`、`pipeline.taxonomy`、`pipeline.gold`、`pipeline.serving_sync` など）。本番では GitHub Actions から Hugging Face `Yoshi-Dai/financial-lakehouse-v2` や Cloudflare D1・EDINET API に接続する。ローカル検証では **外部書き込み API や本番データに絶対に触れず**、単体テスト・AST ガード・ローカルファイル入力のみを使う。

## Launch

実行環境の前提:

- **Node.js:** 22.13 以降または 24（`node:sqlite` をフラグなしで使用するため。CI の `.github/workflows/tests.yml` の `verify` ジョブは `node-version: "22"` を使用）。
- **Python:** 3.12（`venv` モジュール付き。CI の `verify` ジョブは `python-version: "3.12"` を使用）。

### 1. 提供層 API（隔離インスタンス）の起動

提供層 API を隔離インスタンスとして起動する。空の状態ディレクトリに使い捨て SQLite DB（`pipeline/serving_sync.py` と同じ 9 表スキーマ）を作成・シードし、`GET /v1/meta` が期待の `snapshot_date` と全表件数で HTTP 200 を返すまで待機してから戻る。

```bash
RUN_ID="run-$(date +%Y%m%d-%H%M%S)-$$"
.claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs launch --run-id "$RUN_ID"
```

起動成功の判定（JSON 出力を確認）:

- `"status": "ready"`
- `"url": "http://127.0.0.1:<port>"`（`--port 0` が既定のため、異なる `--run-id` なら並行起動しても衝突しない）
- `"state_dir": "${TMPDIR:-/tmp}/edinet-pipeline-verify-$RUN_ID"`（`os.tmpdir()` 配下。PID・SQLite・一時コピー `.mjs`・ログを置く）
- `"artifacts_dir": "<XDG_STATE_HOME または ~/.local/state>/edinet-pipeline-verify/artifacts/$RUN_ID"`（リポジトリ外。`.gitignore` が無いためリポジトリ内に証跡を置かない）

任意オプション:

- `--state-dir DIR`: 状態ディレクトリを上書き
- `--artifacts-dir DIR`: 証跡ディレクトリを上書き（環境変数 `EDINET_VERIFY_ARTIFACTS_DIR` でもベースを指定可）
- `--port N`: 固定ポートを使う場合（既定 `0` = 自動割り当て）

### 2. Python 仮想環境（venv）の作成と依存インストール

副サーフェス（Python CLI）には常駐サーバはない。`helpers/run_checks.sh worker` / `guard` / `stdlib` は追加パッケージ不要だが、`helpers/run_checks.sh all` と `helpers/run_cli_sample.py` には `requirements.txt`（`lxml==6.1.3`・`pyarrow==26.0.1`・`huggingface_hub==2.4.0`・`pyyaml==6.0.3`）が必要。リポジトリ外に venv を作って導入する（CI の `verify` ジョブと同じ手順）。

```bash
VENV_DIR="${TMPDIR:-/tmp}/edinet-verify-venv"
python3 -m venv "$VENV_DIR"
"$VENV_DIR/bin/pip" install -r requirements.txt
PYTHON_BIN="$VENV_DIR/bin/python"
```

`pipeline.cli` による 1 書類ローカル変換を隔離環境で確認するには、上の `$PYTHON_BIN` を指定して `helpers/run_cli_sample.py` を実行する（入力の最小 XBRL tar と `jobs.csv` を一時ディレクトリへ作り、変換→冪等再実行→出力削除まで自動実行する）。

```bash
PYTHONDONTWRITEBYTECODE=1 "$PYTHON_BIN" -B \
  .claude/skills/verify-edinet-pipeline/helpers/run_cli_sample.py \
  --run-id "$RUN_ID"
```

`serving_harness.mjs capture` は負系（`204` / `400` / `404` / `405`）も記録できるよう非 200 応答では終了コード `0` を返す。CI の `verify` ジョブでは正常系ルートに対して `status === 200` を明示的に検査し、200 以外なら失敗させる。

## Doctor

何かおかしいと感じたら、操作の前にまず読み取り専用の健全性チェックを実行する。

```bash
.claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs doctor --run-id "$RUN_ID"
```

確認する項目（すべて合格で終了コード `0`・`"status": "healthy"`）:

1. `state_file`: `$STATE_DIR/state.json` が存在する
2. `pid_alive`: 記録された PID が生存している
3. `process_ownership`: `/proc/<pid>/cmdline` にハーネスパスと該当 `--state-dir` が含まれる（別 run を誤認しない）
4. `worker_sha256`: 起動時に読み込んだ `workers/serving_api.js` の SHA-256 が作業ツリーの現行ファイルと一致する（古いコードの取り残しを検出）
5. `sqlite_db`: `$STATE_DIR/serving.sqlite` が存在し全 8 表の行数が読み取れる
6. `http_meta`: `GET /v1/meta` が HTTP 200、`Access-Control-Allow-Origin: *`、`snapshot_date` と全表件数が SQLite 実測値・起動時シード件数と一致する

## Drive

ルートと安定ハンドルは [features/README.md](./features/README.md) の機能マップに従う。各リクエストは `serving_harness.mjs capture`（証跡保存付き）または `curl` で直接駆動する。

```bash
# 証跡保存付きでリクエストを送信（JSON でリクエスト/レスポンス一式を保存）
.claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs capture \
  --run-id "$RUN_ID" \
  --name companies-search \
  --path "/v1/companies?q=%E3%82%A2%E3%83%AB%E3%83%95%E3%82%A1"

# 任意ヘッダ・メソッド（例: OPTIONS プリフライト）
.claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs capture \
  --run-id "$RUN_ID" \
  --name preflight-companies \
  --method OPTIONS \
  --path "/v1/companies" \
  --header "Origin: https://example.page" \
  --header "Access-Control-Request-Method: GET" \
  --header "Access-Control-Request-Headers: Content-Type"
```

副サーフェスの読み取り専用チェック:

```bash
.claude/skills/verify-edinet-pipeline/helpers/run_checks.sh worker
.claude/skills/verify-edinet-pipeline/helpers/run_checks.sh guard
.claude/skills/verify-edinet-pipeline/helpers/run_checks.sh stdlib
```

## Evidence

証跡の保存先: `${EDINET_VERIFY_ARTIFACTS_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/edinet-pipeline-verify/artifacts}/$RUN_ID/`（リポジトリ外のため `git status` を汚さず、`cleanup` 後も必ず残る）。

合格証跡の基準:

- **実際の利用者経路を通す:** 内部関数呼び出しやテスト専用エンドポイントではなく、HTTP 経由で `workers/serving_api.js` の実ルート（`/v1/...`）を叩く。
- **操作と結果を両方残す:** `capture` は `request`（method/url/path/headers）、`response`（status/headers/body）、`worker_sha256`、`captured_at` をセットで JSON 保存する。
- **副作用・周辺状態も確認する:** 応答 JSON だけでなく HTTP ステータス、CORS ヘッダ（`Access-Control-Allow-Origin: *`）、`snapshot_date`、SQLite 側の行数との一致を照合する。CLI 証跡ではコマンド・stdout・stderr・終了コードを残す。
- **状態・ポートを隔離する:** 本番 D1・HF v2・EDINET API は使わない。モック／代役は本番境界（`env.DB`）のみに限定する。
- **dry-run の実挙動を確かめる:** `python3 -m pipeline.serving_sync sync --dry-run` は **D1 書き込みのみを省略**し、`work_dir/cache` が不完全なら `download_inputs()` で Hugging Face へ HTTPS 通信を行う（`pipeline/serving_sync.py` 参照）。名前を信じてオフライン安全とみなさないこと。

## Cleanup

検証終了後（失敗時も必ず）に実行する。

```bash
.claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs cleanup --run-id "$RUN_ID"
```

挙動:

- **プロセス名による一括 kill はしない。** `state.json` に記録された PID の `/proc/<pid>/cmdline` がハーネスパスと `--state-dir` に一致する場合だけ `SIGTERM`（5 秒後も生存なら `SIGKILL`）を送る。
- 削除するのは `$STATE_DIR`（`serving.sqlite`・`serving_api_loaded.mjs`・`state.json`・`server.log`）のみ。
- `$ARTIFACTS_DIR` は絶対に削除しない。出力 JSON の `surviving_artifacts` で証跡の残存を確認できる。

## Helpers

すべて実行可能（`chmod +x`）で、リポジトリ外への書き込みは `$STATE_DIR` と `$ARTIFACTS_DIR` のみ。

- [helpers/serving_harness.mjs](./helpers/serving_harness.mjs) — 提供層 API の隔離起動・健全性確認・証跡保存・安全停止。
  - `node .claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs launch --run-id "$RUN_ID"`
  - `node .claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs doctor --run-id "$RUN_ID"`
  - `node .claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs capture --run-id "$RUN_ID" --name <name> --path "/v1/..."`
  - `node .claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs cleanup --run-id "$RUN_ID"`
- [helpers/run_checks.sh](./helpers/run_checks.sh) — Worker 構文・単体テストおよび Python テスト／AST ガードの実行。
  - `.claude/skills/verify-edinet-pipeline/helpers/run_checks.sh worker`
  - `.claude/skills/verify-edinet-pipeline/helpers/run_checks.sh guard`
  - `.claude/skills/verify-edinet-pipeline/helpers/run_checks.sh stdlib`
  - `.claude/skills/verify-edinet-pipeline/helpers/run_checks.sh all`（`requirements.txt` 導入済み環境）
- [helpers/run_cli_sample.py](./helpers/run_cli_sample.py) — `pipeline.cli` の最小 1 書類ローカル変換・冪等性確認・証跡保存・一時状態削除。
  - `PYTHONDONTWRITEBYTECODE=1 "$PYTHON_BIN" -B .claude/skills/verify-edinet-pipeline/helpers/run_cli_sample.py --run-id "$RUN_ID"`

## リリース／バックフィル検証ツールの位置づけ

日常のローカル PR 検証と切り分け、以下の 2 ツールは特定工程のゲートとして扱う（詳細は [features/release-and-backfill-checks.md](./features/release-and-backfill-checks.md)）。

- `tests/equiv_check.py`（＋ `tests/equiv_samples.json`）: **`arelle` 版更新時**の標本 8 書類等価性照合（9,078 事実）。要 `arelle-release==2.47.5`・標本 zip（取得に `EDINET_API_KEY` が必要）・タクソノミキャッシュ。抽出事実の厳密多重集合一致を保証し、標本外・訂正系譜列・共通誤りは保証しない。
- `verification/reconcile_backfill.py`: **バックフィル／補完取得／移行完了時**の v1 索引母数と v2 月次成果物の全数照合。要 `pyarrow`・v1 索引 parquet（キャッシュ欠落時はトークンなし HTTPS で HF 公開データセットを取得）。`doc_id` 網羅性と行数一致・未収穫 4 区分分類を保証し、値の中身・鮮度確認・`packs/...` 移行後・Gold/D1 整合は保証しない。

## 代役環境と実環境の違い

ローカルの `serving_harness.mjs` は次の代役セットアップを行うが、本番（Cloudflare Workers + D1）では異なる。実環境検証までは未検証として扱うこと。

- **ランタイム:** Node.js `node:http` と Web `Request`/`Response` で Workers ランタイムを代役している（Cloudflare 固有の制限・互換日付 `2026-11-20` の挙動差・エッジキャッシュは未検証）。
- **データベース:** `node:sqlite` (`DatabaseSync`, `readOnly: true`) で Cloudflare D1 を代役している（D1 REST の行数上限・SQL 文 100 KB 制限・遅延・無料枠日次上限は未検証）。
- **シードデータ:** `serving_harness.mjs` が架空の 4 社（`E00001`〜`E00004`）と 9 表を直接投入している（本番は `pipeline.serving_sync` が HF v2 の parquet から同期）。
- **Python 依存:** 既定のローカル環境によっては `pyarrow`・`huggingface_hub`・`arelle-release==2.47.5` が未導入のため、全テスト (`all`) や `pipeline.cli` / `pipeline.parse` の実走には別途インストールが必要。
