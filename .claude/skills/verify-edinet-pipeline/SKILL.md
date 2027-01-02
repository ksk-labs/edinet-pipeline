---
name: verify-edinet-pipeline
description: "edinet-pipeline の提供層読み取り専用 HTTP API（workers/serving_api.js、D1/SQLite バックエンド）と Python CLI パイプライン（pipeline/）をローカルで隔離起動・操作・証跡保存して検証するスキル。API のルーティング・検索・スクリーニング・CORS や CLI ガード・回帰チェックを実動作で確認するときに使う。"
---

# verify-edinet-pipeline

`edinet-pipeline` は2つの利用者向け面（サーフェス）を持つ。

- **主サーフェス（ローカル HTTP API）:** Cloudflare Worker `workers/serving_api.js`（公開・読み取り専用 JSON API、認証なし、GET/OPTIONS のみ、`env.DB` で D1 に接続）。ローカル検証では Node.js 22/24 組み込みの `node:http` と `node:sqlite` を使い、本体を改変せずそのまま `127.0.0.1` の一時ポートで起動する。
- **副サーフェス（Python CLI パイプライン）:** `pipeline/` 配下のバッチ・点検・同期コマンド（入口は `python3 -m pipeline.cli`、`pipeline.taxonomy`、`pipeline.gold`、`pipeline.serving_sync` など）。本番では GitHub Actions から Hugging Face `Yoshi-Dai/financial-lakehouse-v2` や Cloudflare D1・EDINET API に接続する。ローカル検証では **公開 HF データセットの読み取り（トークンなし HTTPS）だけ** を実データ源に使い、D1・EDINET API・HF への書き込みは絶対にしない。

既定の検証は実データで行う。公開 HF データセット `Yoshi-Dai/financial-lakehouse-v2` の現行ファイルをトークンなし HTTPS で取得し、`pipeline.serving_sync` と同じスキーマ・実データで `serving.sqlite` を組み立てて HTTP API を検証し、`pipeline.cli` は実 EDINET 書類 zip 1 件で通し変換する。スナップショット日や件数・会社名は更新されるため、固定値ではなく実行時に取得した値で確認する。

## Launch

実行環境の前提:

- **Node.js:** 22.13 以降または 24（`node:sqlite` をフラグなしで使用するため。CI の `.github/workflows/tests.yml` の `verify` ジョブは `node-version: "22"` を使用）。
- **Python:** 3.12（`venv` モジュール付き。CI の `verify` ジョブは `python-version: "3.12"` を使用）。
- **ネットワーク:** 初回起動時に `huggingface.co` へのトークンなし HTTPS 通信（実データ取得）を行う。取得物はキャッシュされるため、2 回目以降は同じキャッシュがあればオフラインでも再実行できる。EDINET API キーは不要（使わない）。

### 1. Python 仮想環境（venv）の作成と依存インストール（必須）

実データモードのハーネス起動（`prepare_real_db.py`）と `helpers/run_cli_sample.py` は `requirements.txt` の依存（`pyarrow`・`lxml`・`huggingface_hub`・`pyyaml`）を使う。必ずリポジトリ外に venv を作って導入する（system pip は externally-managed で失敗する場合がある）。`run_checks.sh worker` / `guard` / `stdlib` は依存なしでも動くが、`all` には同じ venv を使う。

```bash
python3 -m venv /tmp/edinet-verify-venv
/tmp/edinet-verify-venv/bin/pip install -r requirements.txt
PYTHON_BIN=/tmp/edinet-verify-venv/bin/python
```

`serving_harness.mjs` は実データモードで以下の順に Python を探し、`import pyarrow, lxml` が通るものを自動使用する。`/tmp/edinet-verify-venv/bin/python` が既定の第一候補。

1. `--python PATH`
2. 環境変数 `EDINET_VERIFY_PYTHON`
3. `${TMPDIR:-/tmp}/edinet-verify-venv/bin/python`
4. `/tmp/edinet-verify-venv/bin/python`
5. リポジトリ直下の `.venv/bin/python`、`python3`

### 2. 提供層 API（実データの隔離インスタンス）の起動

既定は実データモード。`helpers/prepare_real_db.py` が公開 HF の入力 10 ファイル（`pipeline/serving_sync.py` の `HF_BASE` / `INPUT_FILES`）を取得（キャッシュ可）して `pipeline.serving_sync.build_target()` を呼び、`serving_sync` と同じテーブルスキーマ・インデックスの 8 表と `serving_meta`（`snapshot_date`・`gold_generated_at`・`synced_at`・`table_counts`）を持つ `serving.sqlite` を状態ディレクトリに作る。`serve` はその実 DB をそのまま読み取り専用で使う（架空のシードは既定では入らない）。

```bash
RUN_ID="run-$(date +%Y%m%d-%H%M%S)-$$"
.claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs launch --run-id "$RUN_ID"
# 明示的に指定する場合
# .claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs launch --run-id "$RUN_ID" --real-data
```

起動成功の判定（JSON 出力を確認）:

- `"status": "ready"`
- `"data_mode": "real"`
- `"url": "http://127.0.0.1:<port>"`（`--port 0` が既定のため、異なる `--run-id` なら並行起動しても衝突しない）
- `"snapshot_date"` は実データの `gold/summary.json`（`serving_meta.snapshot_date`）の値。固定値ではない（2026-12 時点では `2026-12-29`）。会社数・財務行数などもスナップショット更新で変わるため、出力や `/v1/meta` から確認する。
- `"expected_tables"` は実 DB の 8 表の実件数（`companies`・`securities`・`gold_annual`・`gold_annual_latest`・`gold_quarterly`・`gold_dividends`・`relationships`・`events`）。
- `"state_dir": "${TMPDIR:-/tmp}/edinet-pipeline-verify-$RUN_ID"`（`os.tmpdir()` 配下。PID・実データ `serving.sqlite`（約 100〜150MB）・一時コピー `.mjs`・ログを置く）
- `"artifacts_dir": "<XDG_STATE_HOME または ~/.local/state>/edinet-pipeline-verify/artifacts/$RUN_ID"`（リポジトリ外。`.gitignore` が無いためリポジトリ内に証跡を置かない）
- `"cache_dir"` は取得キャッシュ（既定: `${XDG_CACHE_HOME:-~/.cache}/edinet-pipeline-verify/hf-inputs`、環境変数 `EDINET_VERIFY_CACHE_DIR` があれば `<その値>/hf-inputs`）。`cleanup` では削除しない。

任意オプション:

- `--state-dir DIR`: 状態ディレクトリを上書き（`cleanup` で削除される唯一のディレクトリ）
- `--artifacts-dir DIR`: 証跡ディレクトリを上書き（環境変数 `EDINET_VERIFY_ARTIFACTS_DIR` でもベースを指定可）
- `--cache-dir DIR`: HF 入力の取得キャッシュ先を上書き（`cleanup` では消さない）
- `--input-dir DIR`: あらかじめ取得済みの 10 入力ファイル（`download_inputs` のフラット配置: `gold_annual.parquet` 等）を置いたディレクトリを通信なしで使う
- `--python PATH`: `prepare_real_db.py` を実行する Python を明示
- `--port N`: 固定ポートを使う場合（既定 `0` = 自動割り当て）
- `--synthetic`: 従来の架空 4 社シード（合成値）を明示的に使うレガシーモード。通常の検証では使わない（固定の合成例に依存した検証を避けるため）。`--real-data` と同時指定は不可。

起動時間の目安: 取得キャッシュがある状態で約 15〜30 秒（`build_target` と SQLite 構築を含む）。キャッシュがない初回は 10 ファイルのダウンロード（数十 MB）が加わる。

### 3. pipeline.cli の実 EDINET 書類 1 件変換

副サーフェス（Python CLI）には常駐サーバはない。`helpers/run_cli_sample.py` は公開 HF の実 EDINET zip 1 件（有価証券報告書 `S100Y7EJ`、doc_type=120、提出日 2026-05-29）を実入力にして、`jobs.csv` と日別 tar を状態ディレクトリに作って `pipeline.cli` を 1 回目→冪等再実行の順に走らせ、実 Silver `silver/month=2026-05/silver.parquet` の同 doc_id 行と抽出値を照合する。

```bash
PYTHONDONTWRITEBYTECODE=1 "$PYTHON_BIN" -B \
  .claude/skills/verify-edinet-pipeline/helpers/run_cli_sample.py \
  --run-id "$RUN_ID"
```

- 実入力 zip は `packs/index/raw-2026-05.jsonl` の offset/size/sha256 を使い、`packs/raw/2026/05/29.tar` から HTTP Range で 1 件だけ取得する（月次 pack 全体は取得しない）。`packs/raw/2026/10/15.tar` の 58 zip を確認したところ有価証券報告書は訂正版 `S100Z8HN`（doc_type=130）のみで原本 120 が無かったため、原本 120 の `S100Y7EJ` を採用している。
- `submit_at` は実 Silver parquet の同 doc_id 行、`raw_zip_path` は pack index の path を v1 索引形式（`raw/edinet/year=2026/month=05/day=29/zip/S100Y7EJ.zip`）に変換して使う。`acquisition/month=2026-10/ledger.jsonl` は現行 HF データセットに存在しないため、`silver/month=2026-05/ledger.jsonl` と実 parquet、pack index で確認する。
- 取得キャッシュは既定で `${XDG_CACHE_HOME:-~/.cache}/edinet-pipeline-verify/cli-real-input`（環境変数 `EDINET_VERIFY_CACHE_DIR` があれば `<その値>/cli-real-input`、`--cache-dir` で上書き）。初回は pack index・zip・実 Silver parquet・ledger の計約 7.7MB を取得し、2 回目以降はキャッシュを使う。
- 1 回目で `processed_ok=1`・`failed=0`・`silver` 行数 > 0（2026-12 時点では 544 行）、実 Silver との抽出値照合一致、2 回目で `skipped=1`・`ok=0`・`silver.parquet` の SHA-256 不変を確認する。`$STATE_DIR` は自動削除され、`$ARTIFACTS_DIR/pipeline-cli-sample.json` とログ 2 件が残る。証跡には `fixture_kind: "real_hf_edinet_zip_doc_type_120"`・実 doc_id・zip SHA-256・pack offset・HF Silver 照合結果を記録する。

`serving_harness.mjs capture` は負系（`204` / `400` / `404` / `405`）も記録できるよう非 200 応答では終了コード `0` を返す。CI の `verify` ジョブでは正常系ルートに対して `status === 200` を明示的に検査し、200 以外なら失敗させる。実会社 ID・名称・コードは固定の合成値を使わず `/v1/companies` の応答から取得して検査する。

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
6. `http_meta`: `GET /v1/meta` が HTTP 200、`Access-Control-Allow-Origin: *`、`snapshot_date` と全表件数が SQLite 実測値・起動時期待件数（実 DB の件数）と一致する

実データモードでも同じ 6 項目で、`snapshot_date`・件数は実 DB の値と照合する。出力には `data_mode: "real"` が付く。

## Drive

ルートと安定ハンドルは [features/README.md](./features/README.md) の機能マップに従う。各リクエストは `serving_harness.mjs capture`（証跡保存付き）または `curl` で直接駆動する。実データはスナップショット更新で ID・名称・件数が変わるため、**固定の合成会社や固定件数を前提にせず**、まず `/v1/companies` や `/v1/meta` から実在の会社 ID・名称・コードを取得してから詳細・検索・スクリーニングを叩く。

```bash
H=.claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs
# 実データの基本メタ（snapshot_date と 8 表件数）
node "$H" capture --run-id "$RUN_ID" --name meta-get --path "/v1/meta"
# 実在会社を 1 件取得し、その internal_id / name / code から次のパスを組み立てる
node "$H" capture --run-id "$RUN_ID" --name companies-first --path "/v1/companies?limit=1"
```

証跡 JSON（`$ARTIFACTS_DIR/companies-first.json`）から `response.body.items[0].internal_id` 等を読み、`encodeURIComponent` で名称をエンコードして検索・詳細・screen へ進む（詳細な手順は各 feature ファイル参照）。

```bash
# 任意ヘッダ・メソッド（例: OPTIONS プリフライト）
node "$H" capture --run-id "$RUN_ID" --name preflight-companies --method OPTIONS \
  --path "/v1/companies" --header "Origin: https://example.page" \
  --header "Access-Control-Request-Method: GET" \
  --header "Access-Control-Request-Headers: Content-Type"
```

副サーフェスの読み取り専用チェック:

```bash
PATH="/tmp/edinet-verify-venv/bin:$PATH" .claude/skills/verify-edinet-pipeline/helpers/run_checks.sh worker
PATH="/tmp/edinet-verify-venv/bin:$PATH" .claude/skills/verify-edinet-pipeline/helpers/run_checks.sh guard
PATH="/tmp/edinet-verify-venv/bin:$PATH" .claude/skills/verify-edinet-pipeline/helpers/run_checks.sh stdlib
PATH="/tmp/edinet-verify-venv/bin:$PATH" .claude/skills/verify-edinet-pipeline/helpers/run_checks.sh all   # venv 依存導入済み環境
```

## Evidence

証跡の保存先: `${EDINET_VERIFY_ARTIFACTS_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/edinet-pipeline-verify/artifacts}/$RUN_ID/`（リポジトリ外のため `git status` を汚さず、`cleanup` 後も必ず残る）。

合格証跡の基準:

- **実際の利用者経路を通す:** 内部関数呼び出しやテスト専用エンドポイントではなく、HTTP 経由で `workers/serving_api.js` の実ルート（`/v1/...`）を叩く。実データの会社は `/v1/companies` 等の応答から動的に選ぶ。
- **操作と結果を両方残す:** `capture` は `request`（method/url/path/headers）、`response`（status/headers/body）、`worker_sha256`、`data_mode`、`captured_at` をセットで JSON 保存する。
- **副作用・周辺状態も確認する:** 応答 JSON だけでなく HTTP ステータス、CORS ヘッダ（`Access-Control-Allow-Origin: *`）、実データの `snapshot_date`、SQLite 側の行数との一致を照合する。CLI 証跡ではコマンド・stdout・stderr・終了コード、実入力の出所（`fixture_kind`・doc_id・zip SHA-256・HF Silver 照合結果）を残す。
- **状態・ポートを隔離する:** 本番 D1・EDINET API・HF への書き込みは行わない。HF v2 は公開データセットの読み取りのみ（トークンなし HTTPS）。モック／代役は本番境界（`env.DB` のローカル SQLite 化）に限定する。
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
- 取得キャッシュ（`cache_dir`）も削除しない。出力 JSON の `cache_dir_preserved` で残存を確認できる。`--cache-dir` に `$STATE_DIR` 配下を指定しないこと。
- `run_cli_sample.py` も同様に `$STATE_DIR` だけを削除し、取得キャッシュと `$ARTIFACTS_DIR` を残す。

## Helpers

すべて実行可能（`chmod +x`）で、リポジトリ外への書き込みは `$STATE_DIR`・`$ARTIFACTS_DIR`・取得キャッシュのみ。

- [helpers/prepare_real_db.py](./helpers/prepare_real_db.py) — 公開 HF の 10 入力ファイル（tokenless、キャッシュ可）から `pipeline.serving_sync.build_target` で実データの `serving.sqlite` を作る。
  - `"$PYTHON_BIN" -B .claude/skills/verify-edinet-pipeline/helpers/prepare_real_db.py --state-dir "$STATE_DIR" [--cache-dir DIR] [--input-dir DIR]`
- [helpers/serving_harness.mjs](./helpers/serving_harness.mjs) — 提供層 API の隔離起動・健全性確認・証跡保存・安全停止。既定は実データ、`--synthetic` で架空 4 社シード。
  - `node .claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs launch --run-id "$RUN_ID"`
  - `node .claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs doctor --run-id "$RUN_ID"`
  - `node .claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs capture --run-id "$RUN_ID" --name <name> --path "/v1/..."`
  - `node .claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs cleanup --run-id "$RUN_ID"`
- [helpers/run_checks.sh](./helpers/run_checks.sh) — Worker 構文・単体テストおよび Python テスト／AST ガードの実行（`PATH` で venv の python を使う）。
  - `.claude/skills/verify-edinet-pipeline/helpers/run_checks.sh worker`
  - `.claude/skills/verify-edinet-pipeline/helpers/run_checks.sh guard`
  - `.claude/skills/verify-edinet-pipeline/helpers/run_checks.sh stdlib`
  - `.claude/skills/verify-edinet-pipeline/helpers/run_checks.sh all`（`requirements.txt` 導入済み環境）
- [helpers/run_cli_sample.py](./helpers/run_cli_sample.py) — 実 EDINET 書類 1 件（`S100Y7EJ`, doc_type=120）で `pipeline.cli` の変換・冪等再実行・実 HF Silver 照合・証跡保存・一時状態削除を行う。
  - `PYTHONDONTWRITEBYTECODE=1 "$PYTHON_BIN" -B .claude/skills/verify-edinet-pipeline/helpers/run_cli_sample.py --run-id "$RUN_ID" [--cache-dir DIR]`

## リリース／バックフィル検証ツールの位置づけ

日常のローカル PR 検証と切り分け、以下の 2 ツールは特定工程のゲートとして扱う（詳細は [features/release-and-backfill-checks.md](./features/release-and-backfill-checks.md)）。

- `tests/equiv_check.py`（＋ `tests/equiv_samples.json`）: **`arelle` 版更新時**の標本 8 書類等価性照合（9,078 事実）。要 `arelle-release==2.47.5`・標本 zip（取得に `EDINET_API_KEY` が必要）・タクソノミキャッシュ。抽出事実の厳密多重集合一致を保証し、標本外・訂正系譜列・共通誤りは保証しない。未知の `--doc-ids` や空の標本は失敗にする。
- `verification/reconcile_backfill.py`: **バックフィル／補完取得／移行完了時**の v1 索引母数と v2 月次成果物の全数照合。要 `pyarrow`・v1 索引 parquet（キャッシュ欠落時はトークンなし HTTPS で HF 公開データセットを取得）。`doc_id` 網羅性・行数一致・スキーマ/重複検査・解析目録による追加分の説明・未収穫 4 区分分類を保証し、空母数や壊れた目録も失敗にする。値の中身・鮮度確認・`packs/...` 移行後・Gold/D1 整合は保証しない（`--refresh`・`--v2-revision` でキャッシュ/リビジョンを固定できる）。
- `verification/check_sample_regression.py`: 試作 Silver 標本 (21,079 行) と本番 Silver の多重集合比較。空入力・スキーマの列欠落/余分/型不一致も失敗にする。

## CI（`.github/workflows/tests.yml` の `verify` ジョブ）

`verify` ジョブは実入力で検証する。GitHub ホストランナーから `huggingface.co` へのトークンなし HTTPS 通信が必須で、EDINET API キーや Cloudflare 認証情報は使わない。

- `verify` ジョブは venv を作成し、`EDINET_VERIFY_PYTHON` でその Python をハーネスへ渡す。`EDINET_VERIFY_CACHE_DIR` と証跡ディレクトリは `$RUNNER_TEMP` 配下に置く（ジョブ内では残るが、実行ごとに使い捨て）。
- 実データのハーネス起動（10 ファイル取得＋ SQLite 構築）→ `doctor` → 実データの会社を `/v1/companies` から取得して検索・詳細・`/v1/screen?indicator=roe` が HTTP 200 であることの `capture` 検査 → `cleanup` → `run_cli_sample.py`（実 EDINET zip 取得＋変換＋冪等性＋ HF Silver 照合）を順に実行する。
- 実会社 ID・名称は固定の合成値ではなく `/v1/companies` の応答から取得するため、スナップショット更新で会社 ID や件数が変わっても壊れない。`snapshot_date` や会社件数・検索 total を固定値として断言しない。
- 実行時間の目安: venv 作成・依存導入に約 1〜2 分、実データ取得＋ SQLite 構築に初回 30〜60 秒、CLI 実入力取得（約 7.7MB）＋変換に約 10〜30 秒。合計おおむね 3〜5 分程度（回線速度・ランナー性能で変動）。CI ではキャッシュをジョブ間で共有しないため、毎回 HF から取得する。

## 代役環境と実環境の違い

ローカルの `serving_harness.mjs` は次の代役セットアップを行うが、本番（Cloudflare Workers + D1）では異なる。実環境検証までは未検証として扱うこと。

- **ランタイム:** Node.js `node:http` と Web `Request`/`Response` で Workers ランタイムを代役している（Cloudflare 固有の制限・互換日付 `2026-11-20` の挙動差・エッジキャッシュは未検証）。
- **データベース:** `node:sqlite` (`DatabaseSync`, `readOnly: true`) で Cloudflare D1 を代役している（D1 REST の行数上限・SQL 文 100 KB 制限・遅延・無料枠日次上限は未検証）。
- **データ:** 既定は公開 HF `Yoshi-Dai/financial-lakehouse-v2` の実データ（10 入力ファイル、トークンなし取得）から `pipeline.serving_sync.build_target` で作ったローカル SQLite。本番は `pipeline.serving_sync` が同じ入力から D1 へ同期するが、D1 への実書き込みと D1 側制約はこのハーネスでは検証しない。`--synthetic` の架空 4 社シードはレガシーな隔離用で、実データ検証の代わりにはならない。
- **Python 依存:** 実データハーネス起動（`prepare_real_db.py`）と `run_cli_sample.py`、`run_checks.sh all` には `requirements.txt` の導入が必要。`arelle-release==2.47.5` や `EDINET_API_KEY` は通常の検証では使わない。

## 実入力で検証できない箇所（理由と必要なもの）

以下は今回実入力化できなかった／通常の CI では実行しない検証である。実データで代替できる部分は実データ化済みで、ここに挙げるのは本番境界または外部認証・大容量データが必須のもの。

| 検証対象 | 実入力で検証できない理由 | 何があれば実入力化できるか |
| --- | --- | --- |
| Cloudflare Workers 本番ランタイム（互換日付・エッジキャッシュ・リクエスト/レスポンス上限） | ローカルは Node.js `node:http` + Web 標準オブジェクトで代役。Workers 固有のランタイム差は再現できない | Cloudflare アカウントと wrangler / Miniflare（またはステージング Worker）で `workers/serving_api.js` を実際の Workers ランタイムに載せて起動できる環境 |
| Cloudflare D1 の本番制約・挙動（行数上限、SQL 100KB 制限、無料枠日次上限 code 7500、遅延、D1 REST の応答差） | ローカルは `node:sqlite` の読み取り専用 SQLite。同じ SQL 方言でも D1 固有の制限・エラーは再現できない | `CLOUDFLARE_API_TOKEN`・アカウント ID・テスト用 D1 データベース ID（本番と分離した検証用 DB） |
| `pipeline.serving_sync` の本番 D1 書き込み経路（`--dry-run` なしの同期、予算・部分完了・再試行の実通信） | D1 書き込みには Cloudflare API 認証情報と実 D1 DB が必要。単体テストは fake transport のみ。`--dry-run` は D1 へ書かないが入力キャッシュ不足時は HF へ通信する | 上と同じ検証用 Cloudflare 認証情報・D1 DB（または D1 互換の実書き込み先）。書き込み後に実 D1 を読み戻せる環境 |
| EDINET API の実通信（`pipeline.discovery`・`reacquire`・`backfill_missing`・`monitor` 等のライブ取得） | トークンなしでは HTTP 401。取得済み HF データは読めるが EDINET API の実レスポンス・レート制限は確認できない | 有効な `EDINET_API_KEY`（CI の secrets 等、ログに出力しない管理）と EDINET API への外部通信許可 |
| `tests/equiv_check.py` の標本 8 書類照合（`tests/equiv_samples.json`・9,078 事実） | 標本 8 書類の zip は EDINET API `type=1` 取得に `EDINET_API_KEY` が必要。また `arelle-release==2.47.5` とタクソノミキャッシュが別途必要で、標準の `requirements.txt` には含まれない | `EDINET_API_KEY` で取得した標本 8 zip（または同等の zips ディレクトリ）、`arelle-release==2.47.5`、取得済みタクソノミキャッシュ（`--webcache-dir`） |
| `verification/reconcile_backfill.py` の v1 索引母数照合 | v2 側は公開 HF からトークンなし取得できるが、固定リビジョンの v1 索引 parquet（`--index`）がリポジトリに無く、大容量のため通常 PR 検証には置いていない。全母数の値・意味の独立再計算には raw EDINET zip（日別 tar）と独立抽出器も必要 | 固定リビジョンの v1 索引 parquet と対象期間のキャッシュ（または HF 通信許可）、値検証まで行う場合は raw zip と独立抽出器。`--index` が用意できれば実 HF v2 データで全数照合できる |
| `run_cli_sample.py` の `superseded_by` 列の完全一致 | 単一書類の `jobs.csv` には v1 索引全体が無く、後続訂正から決まる `superseded_by` を計算できない。現在は同列を照合対象外にして差分を証跡へ記録し、他の抽出列・`is_correction`・`parent_doc_id`・`point_in_time` を実 Silver と照合している | 対象書類を含む v1 索引 parquet（または訂正書類を含む jobs.csv と系譜入力）を渡せるようにすること |
| `pipeline.parse` 等の arelle ベース抽出・statements 生成の実データ検証 | `arelle-release==2.47.5` とタクソノミキャッシュが必要で、`requirements.txt` の標準依存外。タクソノミ取得に外部通信を伴う | `arelle-release==2.47.5` 導入済み環境とタクソノミキャッシュ（ネットワークまたは事前取得した cache） |
| `packs/raw/2026/10/15.tar` からの doc_type=120 抽出 | この pack の 58 zip を確認したところ有価証券報告書は訂正版 `S100Z8HN`（doc_type=130）のみで、原本の doc_type=120 が含まれていなかった | 10/15 の原本 120 を含む pack（または月次 pack 側の該当 zip）。現状は実 120 の原本 `S100Y7EJ` を別 pack の offset から取得して検証している |
| `--synthetic` の合成 4 社シード（明示オプションとして残置） | 既定は実データだが、`%`・`_`・`\` を含む社名や `latest_annual` が無い会社など境界ケースを決定的に再現する用途で合成シードを明示オプションに残している。実データにも類似ケースはあるが、件数・該当会社がスナップショット更新で変わるため境界ケースの固定再現には合成が必要。通常の検証・CI では使わない | 合成シードを完全に削除するには、境界ケース（LIKE エスケープ用の社名、財務なし会社、イベントあり会社等）を満たす実在会社を毎回動的に検索する手順を feature レシピへ追加するか、固定スナップショットを指定できる実データ fixture を用意すること |
