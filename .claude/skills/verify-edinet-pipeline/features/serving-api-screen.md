# Screen companies by indicator

指標スクリーニングは、実 HF Gold 由来の `gold_annual_latest` に対して許可リスト内の指標（`roe`・`net_sales` など 19 種）で NULL を除いて絞り込み、`min` / `max` の範囲条件と降順整列で会社を返す。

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

- Python venv が作成済みで、`serving_harness.mjs launch --run-id "$RUN_ID"` が実データモード（既定）でローカル API を起動している。
- `serving_harness.mjs doctor --run-id "$RUN_ID"` が `"status": "healthy"` を返す。
- `gold_annual_latest` は実データのスナップショットで変わるため、`total` や特定会社の `roe` を固定値にしない。実データ例（2026-12-29 時点）: `indicator=roe` の `total` は 4766 件、先頭は `internal_id: 1428`・`roe: 2564.9` など。値は更新され得る。

```bash
H=.claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs
node "$H" capture --run-id "$RUN_ID" --name screen-roe --path "/v1/screen?indicator=roe&limit=5"
ROE_TOP=$(node -e 'const d=JSON.parse(require("fs").readFileSync(process.argv[1])); process.stdout.write(String(d.response.body.items[0].roe))' "$ARTIFACTS_DIR/screen-roe.json")
```

- **指標全件（NULL 除外）.** `GET /v1/screen?indicator=roe&limit=5` を呼ぶ。上の `capture` を実行し、HTTP `200`、`indicator: "roe"`、`total > 0`、`items` が最大 5 件で、各 `item.roe` が非 `null`、`roe` 降順（同点は `internal_id` 昇順）であることを確認する。`total` は実 DB の `gold_annual_latest` で `roe IS NOT NULL` の件数と一致する。
- **範囲絞り込み.** 実レスポンスの先頭の `roe`（`ROE_TOP`）を使って `node "$H" capture --run-id "$RUN_ID" --name screen-roe-range --path "/v1/screen?indicator=roe&min=$ROE_TOP&max=$ROE_TOP"` を実行する。HTTP `200`、`total >= 1`、`items` の全行で `roe == ROE_TOP`（同値の会社が複数ある場合は `internal_id` 昇順）で、範囲外の値が混ざらないことを確認する。
- **未知指標拒否.** `GET /v1/screen?indicator=password` を呼ぶ。`.claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs capture --run-id "$RUN_ID" --name screen-bad-indicator --path "/v1/screen?indicator=password"` を実行する。HTTP `400`、`error: "unknown or missing indicator"`、`access-control-allow-origin: *` が返る。
- **不正上限拒否.** `GET /v1/screen?indicator=roe&min=abc` を呼ぶ。`.claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs capture --run-id "$RUN_ID" --name screen-bad-min --path "/v1/screen?indicator=roe&min=abc"` を実行する。HTTP `400`、`error: "invalid min"` が返る。

## Gotchas

- 許可される `indicator` は `workers/serving_api.js` の `INDICATORS` 集合にある 19 個のみ（例: `net_sales`, `operating_income`, `roe`, `equity_ratio`, `dividend_per_share`）。それ以外は SQL インジェクション防止のため `400` で拒否される。
- `min=` のように空文字を渡した場合も `invalid min`（`400`）になる。
- 指標値が `NULL` の行は `min` / `max` を省略しても常に除外される。`roe` のような比率指標は実データで極端な値（数千など）を含むことがあるため、固定の上下限を前提にせず実レスポンスから値を取る。
- `total` と件数は実スナップショット更新で変わる。件数の絶対値ではなく、SQLite 実測（`/v1/meta` とは別に該当指標の非 NULL 行数）や返却順序・範囲条件で検証する。
- `limit` / `offset` の検証は `/v1/companies` と同じ `parsePaging` を通る。
