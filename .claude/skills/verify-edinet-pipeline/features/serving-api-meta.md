# Meta and HTTP contract

Meta と HTTP 契約は、提供層 API の現在スナップショット情報（実 HF データ由来の `snapshot_date`・生成時刻・同期時刻・各テーブル行数）を返し、すべての応答に公開 API 用の CORS ヘッダを付け、`GET` / `OPTIONS` 以外のメソッドと未知ルートを適切なステータスで拒否する。

## Sub-features

- `meta-read` は実 DB の `snapshot_date`・`gold_generated_at`・`synced_at`・8 表の `tables` 件数を返す。
- `meta-cors` は正常応答・エラー応答・`405` 応答のすべてに `Access-Control-Allow-Origin: *` を付ける。
- `meta-preflight` は `OPTIONS` プリフライトに `204` と許可メソッド・要求ヘッダを返す。
- `meta-method-guard` は `GET` / `OPTIONS` 以外を `405` で拒否し `snapshot_date` を返す。
- `meta-not-found` は未定義パスを `404` で拒否し `snapshot_date` を返す。

## How to get to it (user POV)

- `GET /v1/meta` にリクエストする（末尾スラッシュ有無どちらも可）。
- 任意パスに `OPTIONS`（`Origin`・`Access-Control-Request-Method`・`Access-Control-Request-Headers` 付き）を送信する。
- `POST /v1/meta` など `GET` / `OPTIONS` 以外のメソッドを送信する。
- `GET /v1/unknown` など未定義のパスにリクエストする。

## Driving it with serving-harness

Preconditions:

- Python venv が作成済みで、`serving_harness.mjs launch --run-id "$RUN_ID"` が実データモード（既定）でローカル API を起動している。実 DB は公開 HF の実 Gold/マスタから作られる。
- `serving_harness.mjs doctor --run-id "$RUN_ID"` が `"status": "healthy"` を返す。
- `snapshot_date` と各表件数は実 DB（変わり得る）から決まる。固定値を期待せず、`doctor` または `state.json` の `snapshot_date`・`expected_tables` を正とする。

- **Meta 取得.** `GET /v1/meta` を呼ぶ。`.claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs capture --run-id "$RUN_ID" --name meta-get --path "/v1/meta"` を実行する。HTTP `200`、`access-control-allow-origin: *`、`snapshot_date` が `doctor` の値（実 DB の `serving_meta.snapshot_date`）と一致し、`tables` に 8 表（`companies`, `securities`, `gold_annual`, `gold_annual_latest`, `gold_quarterly`, `gold_dividends`, `relationships`, `events`）の正の件数が入る。件数は `doctor` の `sqlite_db` 実測値と一致する。
- **プリフライト応答.** クロスオリジン `OPTIONS` を送る。`.claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs capture --run-id "$RUN_ID" --name meta-preflight --method OPTIONS --path "/v1/companies" --header "Origin: https://example.page" --header "Access-Control-Request-Method: GET" --header "Access-Control-Request-Headers: Content-Type, X-Custom"` を実行する。HTTP `204`、`access-control-allow-origin: *`、`access-control-allow-methods` に `GET, OPTIONS`、`access-control-allow-headers` に `Content-Type, X-Custom` が返る。
- **非 GET 拒否.** `POST /v1/meta` を送る。`.claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs capture --run-id "$RUN_ID" --name meta-post-405 --method POST --path "/v1/meta"` を実行する。HTTP `405`、`access-control-allow-origin: *`、`error: "method not allowed"`、`snapshot_date` が `meta-get` と同じ実 DB の値で返る。
- **未知ルート.** `GET /v1/does-not-exist` を送る。`.claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs capture --run-id "$RUN_ID" --name meta-unknown-404 --path "/v1/does-not-exist"` を実行する。HTTP `404`、`access-control-allow-origin: *`、`error: "not found"`、`snapshot_date` が `meta-get` と同じ値で返る。
- **証跡確認.** 保存された JSON ファイル（`$ARTIFACTS_DIR/meta-get.json` ほか）に `request`・`response`・`worker_sha256`・`data_mode: "real"` が揃っていることを確認する。

## Gotchas

- `workers/serving_api.js` はパス末尾のスラッシュを正規化するため `/v1/meta/` も `200` を返す。
- `serving_meta` の読み取りに失敗しても Worker は例外を握りつぶし、`snapshot_date: null` のまま応答を続ける。DB 不整合を見逃さないよう `doctor` の `sqlite_db` と `http_meta` 照合を併用する。
- `snapshot_date` や表件数は HF データセットの更新で変わる。実データの例（2026-12-29 時点では `snapshot_date: "2026-12-29"`、`companies: 11946` など）を固定期待値として書かない。
- `OPTIONS` で `Access-Control-Request-Headers` を省略した場合は既定値 `Content-Type` が返る。
- 合成シードで確認したい場合だけ `launch --synthetic` を使う。その場合は固定の合成スナップショット日付と 4 社シードになるが、実データ検証の代わりにはならない。
