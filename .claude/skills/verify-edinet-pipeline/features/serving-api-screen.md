# Screen companies by indicator

指標スクリーニングは、`gold_annual_latest` に対して許可リスト内の指標（`roe`・`net_sales` など 19 種）で NULL を除いて絞り込み、`min` / `max` の範囲条件と降順整列で会社を返す。

## Sub-features

- `screen-range` は指定指標の `min` 以上・`max` 以下の行を指標降順・`internal_id` 昇順で返す。
- `screen-null-excluded` は対象指標が `NULL` の会社を結果から除外する。
- `screen-indicator-guard` は未知または欠落した `indicator` を `400` で拒否する。
- `screen-bound-guard` は数値でない `min` / `max` を `400` で拒否する。

## How to get to it (user POV)

- `GET /v1/screen?indicator=<指標名>` を呼ぶ。
- `min=<数値>` / `max=<数値>` / `limit` / `offset` を付けて絞り込む。

## Driving it with serving-harness

Preconditions:

- `serving_harness.mjs launch --run-id "$RUN_ID"` でローカル API が起動している。
- `serving_harness.mjs doctor --run-id "$RUN_ID"` が `"status": "healthy"` を返す。
- シードの `gold_annual_latest` に `internal_id = 1`（`roe: 15.2`）、`2`（`roe: 8.4`）、`4`（`roe: null`）が入っている。

- **指標全件（NULL 除外）.** `GET /v1/screen?indicator=roe` を呼ぶ。`.claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs capture --run-id "$RUN_ID" --name screen-roe-all --path "/v1/screen?indicator=roe"` を実行する。HTTP `200`、`indicator: "roe"`、`total: 2`（`roe: null` の `internal_id = 4` は除外）、`items` が `[1, 2]` の降順で返る。
- **範囲絞り込み.** `GET /v1/screen?indicator=roe&min=10&max=20` を呼ぶ。`.claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs capture --run-id "$RUN_ID" --name screen-roe-range --path "/v1/screen?indicator=roe&min=10&max=20"` を実行する。HTTP `200`、`total: 1`、`items[0].internal_id === 1`、`items[0].roe === 15.2` が返る。
- **未知指標拒否.** `GET /v1/screen?indicator=password` を呼ぶ。`.claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs capture --run-id "$RUN_ID" --name screen-bad-indicator --path "/v1/screen?indicator=password"` を実行する。HTTP `400`、`error: "unknown or missing indicator"`、`access-control-allow-origin: *` が返る。
- **不正上限拒否.** `GET /v1/screen?indicator=roe&min=abc` を呼ぶ。`.claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs capture --run-id "$RUN_ID" --name screen-bad-min --path "/v1/screen?indicator=roe&min=abc"` を実行する。HTTP `400`、`error: "invalid min"` が返る。

## Gotchas

- 許可される `indicator` は `workers/serving_api.js` の `INDICATORS` 集合にある 19 個のみ（例: `net_sales`, `operating_income`, `roe`, `equity_ratio`, `dividend_per_share`）。それ以外は SQL インジェクション防止のため `400` で拒否される。
- `min=` のように空文字を渡した場合も `invalid min`（`400`）になる。
- 指標値が `NULL` の行は `min` / `max` を省略しても常に除外される。
