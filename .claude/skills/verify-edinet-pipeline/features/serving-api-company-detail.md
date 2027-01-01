# Company detail and time series

会社詳細と時系列は、指定した `internal_id` の実データ会社基本情報・証券コード一覧・最新通期サマリを取得し、配下の実データ `annual`・`quarterly`・`dividends`・`events` を降順ページングで閲覧できる。

## Sub-features

- `detail-summary` は `company`・`securities`（`is_primary` 降順）・`latest_annual` を返す（実データに当期データが無い会社は `latest_annual: null`）。
- `detail-annual` は `gold_annual` を `period_end` 降順（同点は `period_start` 降順）で返す。
- `detail-quarterly` は `gold_quarterly` を `period_end` 降順（同点は `period_start` 降順）で返す。
- `detail-dividends` は `gold_dividends` を `period_end` 降順（同点は `period_start` 降順）で返す。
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

- Python venv が作成済みで、`serving_harness.mjs launch --run-id "$RUN_ID"` が実データモード（既定）でローカル API を起動している。
- `serving_harness.mjs doctor --run-id "$RUN_ID"` が `"status": "healthy"` を返す。
- 会社 ID・名称・件数は HF スナップショットで変わる。`/v1/companies?limit=1`（または `/v1/screen?indicator=net_sales&limit=1`）で実在会社の `internal_id` を取得してから使う。存在しない ID の確認には `999999999` のような実在しない大きな整数を使う。実データ例（2026-12-29 時点）: `internal_id: 1` は `カネコ種苗株式会社`（`edinet_code: "E00004"`、証券コード `13760`）。

```bash
H=.claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs
node "$H" capture --run-id "$RUN_ID" --name companies-first --path "/v1/companies?limit=1"
CID=$(node -e 'const d=JSON.parse(require("fs").readFileSync(process.argv[1])); process.stdout.write(String(d.response.body.items[0].internal_id))' "$ARTIFACTS_DIR/companies-first.json")
```

- **会社詳細.** `GET /v1/companies/$CID` を取得する。`node "$H" capture --run-id "$RUN_ID" --name company-detail --path "/v1/companies/$CID"` を実行する。HTTP `200`、`company.internal_id == CID`、`company.edinet_code` / `name` が実データの値（`companies-first` と一致）、`securities` が配列で `is_primary` 降順、`latest_annual` がオブジェクトまたは `null` で、存在する場合は `internal_id == CID`。
- **通期時系列.** `node "$H" capture --run-id "$RUN_ID" --name company-annual --path "/v1/companies/$CID/annual"` を実行する。HTTP `200`、`items` が `period_end` 降順（同点は `period_start` 降順）で返る。実データでは年次行が 0 件の会社もあり得るため、件数は固定値にせず `total` と `items.length` の関係（`limit` 既定 50 以下）を確認する。
- **四半期時系列.** `node "$H" capture --run-id "$RUN_ID" --name company-quarterly --path "/v1/companies/$CID/quarterly"` を実行する。HTTP `200`、`items` が `period_end` 降順。件数は固定にしない。
- **配当時系列.** `node "$H" capture --run-id "$RUN_ID" --name company-dividends --path "/v1/companies/$CID/dividends"` を実行する。HTTP `200`、`items` が `period_end` 降順。件数は固定にしない。
- **イベント降順.** `node "$H" capture --run-id "$RUN_ID" --name company-events --path "/v1/companies/$CID/events"` を実行する。HTTP `200`、`items` が `disclosed_at` 降順・`event_id` 昇順で、各イベントの `internal_id == CID`。イベントが 0 件の会社もあるため、非空の場合は先頭の `disclosed_at` が最大であることを確認する。
- **存在しない会社.** `GET /v1/companies/999999999` を取得する。`node "$H" capture --run-id "$RUN_ID" --name company-not-found --path "/v1/companies/999999999"` を実行する。HTTP `404`、`error: "company not found"`、`snapshot_date` が `/v1/meta` と同じ実データの値、`access-control-allow-origin: *` が返る。

## Gotchas

- `internal_id` は正規表現 `/^\/v1\/companies\/(\d+)$/` に一致する必要があるため、非数字 ID（例 `/v1/companies/not-a-number`）や負数は `400` ではなく `404`（`not found`）になる。
- 実データには `latest_annual` が無い会社（`null`）や、`annual` / `quarterly` / `dividends` / `events` が 0 件の会社がある。固定件数（旧シードの 2 件など）を期待しない。
- 実データの `gold_*` は公式の列以外に `market`・`has_correction`・`generated_at` 等も含むため、時系列レスポンスの各行には追加列が返り得る。必須フィールド（`internal_id`・`period_start`・`period_end`）で整列を確認する。
- 実データの会社 ID を取るには、まず `/v1/companies` で一覧を取得する。固定の `internal_id` が常に存在するとは限らないため、一覧から取得した ID を使う。
- `relationships` テーブルは実データにも存在するが、現行の `workers/serving_api.js` には公開ルートが無い。
