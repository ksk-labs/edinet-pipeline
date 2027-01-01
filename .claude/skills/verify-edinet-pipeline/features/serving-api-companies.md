# Search companies

会社検索は、実データの会社一覧を `internal_id` 昇順で取得し、名称の部分一致（`q`）、EDINET コードまたは主証券コードの完全一致（`code`）、ページング（`limit` / `offset`）で絞り込める。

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

- Python venv が作成済みで、`serving_harness.mjs launch --run-id "$RUN_ID"` が実データモード（既定）でローカル API を起動している。
- `serving_harness.mjs doctor --run-id "$RUN_ID"` が `"status": "healthy"` を返す。
- 会社 ID・名称・コード・件数は実 HF データのスナップショットに依存する。以下の手順で実在会社の値を `/v1/companies` の応答から取得してから使い、固定の合成値（架空の会社名・コード等）を期待しない。実データ例（2026-12-29 時点）: `internal_id: 1` は `カネコ種苗株式会社`（`edinet_code: "E00004"`、`primary_securities_code: "13760"`）。値は更新され得る。

```bash
H=.claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs
# 実在会社を取得して、ID・名称（URL エンコード済み）・コードを取り出す
node "$H" capture --run-id "$RUN_ID" --name companies-first --path "/v1/companies?limit=1"
FIRST_JSON="$ARTIFACTS_DIR/companies-first.json"
FIRST_ID=$(node -e 'const d=JSON.parse(require("fs").readFileSync(process.argv[1])); process.stdout.write(String(d.response.body.items[0].internal_id))' "$FIRST_JSON")
FIRST_NAME=$(node -e 'const d=JSON.parse(require("fs").readFileSync(process.argv[1])); process.stdout.write(d.response.body.items[0].name)' "$FIRST_JSON")
FIRST_CODE=$(node -e 'const d=JSON.parse(require("fs").readFileSync(process.argv[1])); const it=d.response.body.items[0]; process.stdout.write(String(it.edinet_code || it.primary_securities_code || ""))' "$FIRST_JSON")
Q=$(node -e 'process.stdout.write(encodeURIComponent(process.argv[1]))' "$FIRST_NAME")
```

- **全件一覧.** 条件なしで取得する。`.claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs capture --run-id "$RUN_ID" --name companies-all --path "/v1/companies"` を実行する。HTTP `200`、`total` が `/v1/meta` の `tables.companies` と一致し、`items` が `internal_id` 昇順で返る。
- **名称検索.** 上で取得した実在会社の名称で検索する。`node "$H" capture --run-id "$RUN_ID" --name companies-q --path "/v1/companies?q=$Q"` を実行する。HTTP `200`、`total >= 1`、`items` に `internal_id == FIRST_ID` の会社が含まれ、各 `name` が検索語（`FIRST_NAME`）を含む。
- **LIKE エスケープ.** ワイルドカード文字を URL エンコードして送る。`node "$H" capture --run-id "$RUN_ID" --name companies-q-escape --path "/v1/companies?q=%25"`（`%` のリテラル検索）と `--path "/v1/companies?q=%5C"`（`\` のリテラル検索）を実行する。HTTP `200` で、`total` が全社数（`/v1/meta.tables.companies`）より十分小さいこと（全件が混入しないこと）を確認する。リテラル `%` を含む会社名が実データにあればその会社だけが返る。`_` も同様に `q=%5F` で検証できる。
- **コード検索（EDINET コードまたは主証券コード）.** 上で取得した `FIRST_CODE`（空なら `edinet_code` を持つ会社を `/v1/companies?limit=5` から選ぶ）で検索する。`node "$H" capture --run-id "$RUN_ID" --name companies-code --path "/v1/companies?code=$FIRST_CODE"` を実行する。HTTP `200`、`total >= 1`、`items` に `internal_id == FIRST_ID` が含まれ、各 `items` の `edinet_code` または `primary_securities_code` が `FIRST_CODE` と一致する。
- **ページング.** `limit=2&offset=1` で取得し、`/v1/companies?limit=3` の 2〜3 件目の `internal_id` と一致することを確認する。`.claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs capture --run-id "$RUN_ID" --name companies-paging --path "/v1/companies?limit=2&offset=1"` を実行する。HTTP `200`、`total` が全社数と一致し、`items` は最大 2 件で `internal_id` 昇順。
- **不正 limit.** `limit=-1` を送る。`.claude/skills/verify-edinet-pipeline/helpers/serving_harness.mjs capture --run-id "$RUN_ID" --name companies-bad-limit --path "/v1/companies?limit=-1"` を実行する。HTTP `400`、`error: "invalid limit or offset"`、`access-control-allow-origin: *` が返る。

## Gotchas

- 実データの会社名には全角スペース・特殊文字が含まれることがある。`q` は必ず `encodeURIComponent` などで URL エンコードする。
- `limit` が 500 を超える場合はエラーにならず 500 に丸められる。
- `q` が空文字のときは条件が付かず全件検索になる。
- `code` は部分一致ではなく完全一致で、`edinet_code` と `primary_securities_code` の両方を OR で照合する（副次証券コードはヒットしない）。`primary_securities_code` が null の会社もいるため、会社によっては `edinet_code` を使う。
- 実データの会社件数・先頭の会社・ID は HF スナップショット更新で変わる。`companies-first` で得た値をそのまま次のリクエストに使うこと。
