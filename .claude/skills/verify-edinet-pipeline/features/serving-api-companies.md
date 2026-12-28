# Search companies

会社検索は、会社一覧を `internal_id` 昇順で取得し、名称の部分一致（`q`）、EDINET コードまたは主証券コードの完全一致（`code`）、ページング（`limit` / `offset`）で絞り込める。

## Sub-features

- `companies-list` は条件なしの会社一覧と `total` を返す。
- `companies-query` は `q` を名称部分一致として検索する。
- `companies-escape` は `q` 内の `%`・`_`・`\` をリテラルとしてエスケープする。
- `companies-code` は `code` を `edinet_code` と `primary_securities_code` の両方に完全一致で当てる。
- `companies-paging` は `limit`（上限 500 へ丸め）・`offset` を適用し、負数・非整数を `400` で拒否する。

## How to get to it (user POV)

- `GET /v1/companies` にアクセスする。
- `GET /v1/companies?q=<名称>` で名称検索する。
- `GET /v1/companies?code=<EDINETコードまたは証券コード>` でコード検索する。
- `limit` と `offset` を組み合わせてページングする。

## Driving it with serving-harness

Preconditions:

- `serving_harness.mjs launch --run-id "$RUN_ID"` でローカル API が起動している。
- `serving_harness.mjs doctor --run-id "$RUN_ID"` が `"status": "healthy"` を返す。
- シードに `株式会社アルファ`（`E00001` / `11110`）、`株式会社ベータ`（`E00002` / `22220`）、`株式会社ガンマ`（`E00003`）、`株式会社テスト100%_x\y`（`E00004` / `44440`）が存在する。

- **全件一覧.** 条件なしで取得する。`.claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs capture --run-id "$RUN_ID" --name companies-all --path "/v1/companies"` を実行する。HTTP `200`、`total: 4`、`items` が `internal_id` 昇順 `[1, 2, 3, 4]` で返る。
- **名称検索.** `q=アルファ` で絞る。`.claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs capture --run-id "$RUN_ID" --name companies-q-alpha --path "/v1/companies?q=%E3%82%A2%E3%83%AB%E3%83%95%E3%82%A1"` を実行する。HTTP `200`、`total: 1`、`items[0].edinet_code === "E00001"` が返る。
- **LIKE エスケープ.** `q=100%_x\y` で検索する。`.claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs capture --run-id "$RUN_ID" --name companies-q-escape --path "/v1/companies?q=100%25_x%5Cy"` を実行する。HTTP `200`、`total: 1`、`items[0].internal_id === 4` のみ一致する（他社がワイルドカードで混入しない）。
- **コード検索（証券コード）.** `code=22220` で検索する。`.claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs capture --run-id "$RUN_ID" --name companies-code-sec --path "/v1/companies?code=22220"` を実行する。HTTP `200`、`total: 1`、`items[0].name === "株式会社ベータ"` が返る。
- **ページング.** `limit=2&offset=1` で取得する。`.claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs capture --run-id "$RUN_ID" --name companies-paging --path "/v1/companies?limit=2&offset=1"` を実行する。HTTP `200`、`total: 4`、`items` に `internal_id` `[2, 3]` が返る。
- **不正 limit.** `limit=-1` を送る。`.claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs capture --run-id "$RUN_ID" --name companies-bad-limit --path "/v1/companies?limit=-1"` を実行する。HTTP `400`、`error: "invalid limit or offset"`、`access-control-allow-origin: *` が返る。

## Gotchas

- `q` の URL エンコードを忘れると `%` が不正なクエリになり得る。`100%_x\y` は `100%25_x%5Cy` とエンコードする。
- `limit` が 500 を超える場合はエラーにならず 500 に丸められる。
- `q` が空文字のときは条件が付かず全件検索になる。
- `code` は部分一致ではなく完全一致で、`edinet_code` と `primary_securities_code` の両方を OR で照合する（副次証券コード `11111` はヒットしない）。
