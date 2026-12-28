# Company detail and time series

会社詳細と時系列は、指定した `internal_id` の会社基本情報・証券コード一覧・最新通期サマリを取得し、配下の `annual`・`quarterly`・`dividends`・`events` を降順ページングで閲覧できる。

## Sub-features

- `detail-summary` は `company`・`securities`（`is_primary` 降順）・`latest_annual` を返す。
- `detail-annual` は `gold_annual` を `period_end` 降順で返す。
- `detail-quarterly` は `gold_quarterly` を `period_end` 降順で返す。
- `detail-dividends` は `gold_dividends` を `period_end` 降順で返す。
- `detail-events` は `events` を `disclosed_at` 降順・`event_id` 昇順で返す。
- `detail-not-found` は存在しない `internal_id` に `404` と CORS ヘッダを返す。

## How to get to it (user POV)

- `GET /v1/companies/<internal_id>` を開く。
- `GET /v1/companies/<internal_id>/annual` を開く。
- `GET /v1/companies/<internal_id>/quarterly` を開く。
- `GET /v1/companies/<internal_id>/dividends` を開く。
- `GET /v1/companies/<internal_id>/events` を開く。

## Driving it with serving-harness

Preconditions:

- `serving_harness.mjs launch --run-id "$RUN_ID"` でローカル API が起動している。
- `serving_harness.mjs doctor --run-id "$RUN_ID"` が `"status": "healthy"` を返す。
- シードに `internal_id = 1`（`E00001`、証券 2 件、通期 2 期、四半期 1 件、配当 1 件、イベント 2 件）が存在し、`internal_id = 999` は存在しない。

- **会社詳細.** `GET /v1/companies/1` を取得する。`.claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs capture --run-id "$RUN_ID" --name company-1-detail --path "/v1/companies/1"` を実行する。HTTP `200`、`company.edinet_code === "E00001"`、`securities` の先頭が `11110`（`is_primary: 1`）、`latest_annual.period_end === "2025-03-31"` が返る。
- **通期時系列.** `GET /v1/companies/1/annual` を取得する。`.claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs capture --run-id "$RUN_ID" --name company-1-annual --path "/v1/companies/1/annual"` を実行する。HTTP `200`、`total: 2`、`items` が `2025-03-31` → `2024-03-31` の降順で返る。
- **イベント降順.** `GET /v1/companies/1/events` を取得する。`.claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs capture --run-id "$RUN_ID" --name company-1-events --path "/v1/companies/1/events"` を実行する。HTTP `200`、`total: 2`、`items[0].event_id === "ev2"`（`2025-07-01`）が先頭に来る。
- **存在しない会社.** `GET /v1/companies/999` を取得する。`.claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs capture --run-id "$RUN_ID" --name company-999-404 --path "/v1/companies/999"` を実行する。HTTP `404`、`error: "company not found"`、`snapshot_date: "2026-11-20"`、`access-control-allow-origin: *` が返る。

## Gotchas

- `internal_id` は正規表現 `/^\/v1\/companies\/(\d+)$/` に一致する必要があるため、非数字 ID（例 `/v1/companies/E00001`）は `400` ではなく `404`（`not found`）になる。
- `latest_annual` が無い会社（シードの `internal_id = 3`）では `latest_annual: null` が返る。
- `relationships` テーブルはシードに含まれるが、現行の `workers/serving_api.js` には公開ルートが無い。
