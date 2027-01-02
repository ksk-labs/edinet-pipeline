---
name: verify-edinet-pipeline
description: "edinet-pipeline の提供層読み取り専用 HTTP API（workers/serving_api.js、D1/SQLite バックエンド）と Python CLI パイプライン（pipeline/）をローカルで隔離起動・操作・証跡保存して検証するスキル。API のルーティング・検索・スクリーニング・CORS や CLI ガード・回帰チェックを実動作で確認するときに使う。"
---

# verify-edinet-pipeline

`edinet-pipeline` の検証は次の2面を対象にする。

- **提供層 HTTP API:** `workers/serving_api.js` を Node.js の `node:http` / `node:sqlite` で `127.0.0.1` の一時ポートに隔離起動し、公開ルートを叩く。
- **Python CLI パイプライン:** `pipeline/` の CLI（`python3 -m pipeline.cli`、`pipeline.taxonomy`、`pipeline.gold`、`pipeline.serving_sync` など）と回帰チェック。

既定は実データモード。公開 HF データセット `Yoshi-Dai/financial-lakehouse-v2` をトークンなし HTTPS で読み取り、`pipeline.serving_sync.build_target()` と同じ経路で SQLite を作る。**本番 D1・本番認証情報・EDINET API・HF への書き込みは一切しない。** スナップショット日・件数・会社名は変わるため、固定値ではなく実行時に取得した値で判定する。

## Launch

前提: Node.js 22.13 以降または 24、Python 3.12、初回の `huggingface.co` への HTTPS 通信（2回目以降はキャッシュでオフライン可）。EDINET API キーは使わない。

```bash
python3 -m venv /tmp/edinet-verify-venv
/tmp/edinet-verify-venv/bin/pip install -r requirements.txt
PYTHON_BIN=/tmp/edinet-verify-venv/bin/python
```

実データのハーネス起動と CLI 変換には `requirements.txt` の依存が必要。`run_checks.sh worker` / `guard` / `stdlib` は依存なしでも動くが、`all` には venv を使う。Python の探索順やオプションは `serving_harness.mjs --help` と実装を正とする。

```bash
RUN_ID="run-$(date +%Y%m%d-%H%M%S)-$$"
.claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs launch --run-id "$RUN_ID"
```

起動結果は JSON の `status: "ready"`・`data_mode: "real"`・`url` で確認する。`snapshot_date` と `expected_tables` は実データの値に従う。状態・証跡・キャッシュの置き場所は起動結果と `--help` に従い、`cleanup` は状態ディレクトリだけを消す。`--synthetic` は境界ケース再現用のレガシーモードで、通常の検証には使わない。

### CLI 実入力変換

```bash
PYTHONDONTWRITEBYTECODE=1 "$PYTHON_BIN" -B \
  .claude/skills/verify-edinet-pipeline/helpers/run_cli_sample.py \
  --run-id "$RUN_ID"
```

実 EDINET 書類1件で `pipeline.cli` の変換→冪等再実行を行い、実 Silver との抽出値照合まで確認する。出力の `fixture_kind`・`doc_id`・zip SHA-256・照合結果を証跡に残す（`superseded_by` の扱いは Gotchas 参照）。

### Doctor

操作の前に読み取り専用の健全性チェックを実行し、終了コード 0 と `status: "healthy"` を確認する。検査項目の実装は `serving_harness.mjs` を正とする。

```bash
.claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs doctor --run-id "$RUN_ID"
```

### テストとガード

```bash
PATH="/tmp/edinet-verify-venv/bin:$PATH" .claude/skills/verify-edinet-pipeline/helpers/run_checks.sh worker
PATH="/tmp/edinet-verify-venv/bin:$PATH" .claude/skills/verify-edinet-pipeline/helpers/run_checks.sh guard
PATH="/tmp/edinet-verify-venv/bin:$PATH" .claude/skills/verify-edinet-pipeline/helpers/run_checks.sh stdlib
PATH="/tmp/edinet-verify-venv/bin:$PATH" .claude/skills/verify-edinet-pipeline/helpers/run_checks.sh all
```

## Drive

機能ごとのレシピは [features/README.md](./features/README.md) を読む。実データの会社は `/v1/companies` や `/v1/meta` の応答から動的に選び、リクエストと結果は `serving_harness.mjs capture` で保存する。

```bash
H=.claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs
node "$H" capture --run-id "$RUN_ID" --name meta-get --path "/v1/meta"
node "$H" capture --run-id "$RUN_ID" --name companies-first --path "/v1/companies?limit=1"
```

## Evidence

証跡は `$ARTIFACTS_DIR/$RUN_ID/`（リポジトリ外）に残る。合格の判断材料は次のとおり。

- **利用者経路:** HTTP は公開ルート、CLI は公開コマンドを使い、内部関数やテスト専用経路で代用しない。
- **操作と結果の対:** `capture` の `request`・`response`・`worker_sha256`・`data_mode`、CLI の実行コマンド・stdout/stderr・終了コード・照合結果を残す。
- **周辺状態:** HTTP ステータス・CORS・`snapshot_date`・SQLite 実測件数、CLI の実入力の出所と実 Silver 照合を確認する。
- **未到達の明示:** 実行できない経路は試行コマンドと未充足の前提を報告し、別経路で検証済みにしない。
- **dry-run の実挙動:** `pipeline.serving_sync sync --dry-run` は D1 書き込みだけを省略し、入力キャッシュ不足時は HF へ通信する。オフライン安全と決めつけない。

## Cleanup

```bash
.claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs cleanup --run-id "$RUN_ID"
```

失敗時も必ず実行する。`cleanup` は `$STATE_DIR` だけを削除し、`$ARTIFACTS_DIR` と取得キャッシュは残す。`--cache-dir` に `$STATE_DIR` 配下を指定しない。他 run のプロセスには触れない。

## Helpers

- [helpers/prepare_real_db.py](./helpers/prepare_real_db.py) — 公開 HF 10 入力から実データの `serving.sqlite` を作る。
- [helpers/serving_harness.mjs](./helpers/serving_harness.mjs) — 隔離起動・doctor・capture・cleanup。
- [helpers/run_checks.sh](./helpers/run_checks.sh) — Worker / AST ガード / テスト。
- [helpers/run_cli_sample.py](./helpers/run_cli_sample.py) — 実 EDINET 書類1件の `pipeline.cli` 変換・冪等性・実 Silver 照合。

## 検証ゲートと限界

- 日常の PR 検証は `.github/workflows/tests.yml` の `test` / `worker-test` / `verify` と `ready-gate`。詳細な保証範囲は [features/release-and-backfill-checks.md](./features/release-and-backfill-checks.md) を正とする。
- `tests/equiv_check.py`・`verification/reconcile_backfill.py`・`verification/check_sample_regression.py` は通常の `verify` では実行しない重いゲートであり、保証範囲と必要な外部資源は feature 文書に従う。

以下はローカル/CI では実入力化できない検証と、実入力化に必要なもの。

| 検証対象 | 実入力化できない理由 | 必要なもの |
| --- | --- | --- |
| Cloudflare Workers 本番ランタイム | Node.js `node:http` + Web 標準オブジェクトの代役。Workers 固有の制限・互換日付・エッジキャッシュは未検証 | Cloudflare アカウントと wrangler / Miniflare（またはステージング Worker） |
| Cloudflare D1 の本番制約・挙動 | `node:sqlite` の読み取り専用 SQLite の代役。行数上限・SQL 100KB 制限・無料枠日次上限 code 7500・遅延・D1 REST 応答差は未検証 | `CLOUDFLARE_API_TOKEN`・アカウント ID・本番と分離した D1 DB |
| `pipeline.serving_sync` の本番 D1 書き込み経路 | 認証情報と実 D1 DB が必要。単体テストは fake transport のみ | 検証用 Cloudflare 認証情報と D1 DB（書き込み後に読み戻せる環境） |
| EDINET API の実通信（`discovery`・`reacquire`・`backfill_missing`・`monitor` 等） | トークンなしは 401。HF の取得済みデータでは実レスポンス・レート制限を確認できない | 有効な `EDINET_API_KEY`（秘密管理）と外部通信許可 |
| `tests/equiv_check.py` の標本8書類照合 | 標本 zip の取得に `EDINET_API_KEY` が必要。`arelle-release==2.47.5` とタクソノミキャッシュも別途必要 | 標本8 zip、`arelle-release==2.47.5`、`--webcache-dir` のキャッシュ |
| `verification/reconcile_backfill.py` の v1 索引母数照合 | 固定リビジョンの v1 索引 parquet がリポジトリに無く大容量。全母数の値・意味の独立再計算には raw zip と独立抽出器も必要 | 固定リビジョンの v1 索引 parquet、対象期間キャッシュ、値検証には raw zip と独立抽出器 |
| `run_cli_sample.py` の `superseded_by` 完全一致 | 単一書類の入力には v1 索引全体が無く、後続訂正から系譜を計算できない。同列を除外して他列を照合している | 対象書類を含む v1 索引 parquet または訂正系譜入力 |
| `pipeline.parse` 等の arelle ベース抽出・statements 生成 | `arelle-release==2.47.5` とタクソノミキャッシュが標準依存外 | arelle 導入済み環境とタクソノミキャッシュ |
| `packs/raw/2026/10/15.tar` からの doc_type=120 抽出 | このパックには訂正版 130 のみで原本 120 が無い | 原本 120 を含むパック。現状は実 120 `S100Y7EJ` を別パックの offset から取得して検証 |
| `--synthetic` の合成4社シード | `%`・`_`・`\` を含む社名や `latest_annual` 無し会社など境界ケースの固定再現に必要 | 実在会社を毎回動的に検索する手順、または固定スナップショットの実データ fixture |
