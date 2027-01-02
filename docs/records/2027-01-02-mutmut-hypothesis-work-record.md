# mutmut・Hypothesis 導入作業記録（2027-01-02）

## 目的

通常の例示テストでは見逃しやすい境界・数値・照合の誤りを補うため、
壊れると影響が大きい箇所に限定して property-based tests (Hypothesis) と
変異テスト (mutmut) を導入した。選定基準・対象・対象外・実行手順の
正本は `docs/mutation-testing.md` とする。

## 対象

- `pipeline/convert_core.py`
- `pipeline/gold.py` の純粋関数（`period_months`, `dimension_class`,
  `resolve_winners`, `eval_formula`, `build_doc_lineage`）
- `pipeline/pack.py`
- `pipeline/serving_sync.py` の純粋関数（`normalize_value`,
  `sql_literal`, `row_hash`, `batched_insert_sqls`, `insert_sql`,
  `update_sql`, `delete_sql`, `compute_diff`, `derive_current_edinet_code`,
  `derive_current_name`, `derive_latest_annual`, `build_company_rows`）

本番コードは変更していない。

## 追加物

- `tests/test_convert_core_properties.py`
- `tests/test_gold_properties.py`
- `tests/test_pack_properties.py`
- `tests/test_serving_sync_properties.py`
- `requirements-dev.txt`（Hypothesis、mutmut、pytest）
- `pyproject.toml`（`[tool.mutmut]` の対象 4 モジュールと property tests の選択）
- `verification/run_mutmut.sh`（mutmut 実行時は `HYPOTHESIS_MAX_EXAMPLES=8`）
- `.github/workflows/tests.yml` の `test` ジョブを `requirements-dev.txt` に変更
- `docs/mutation-testing.md`

## 検証

- 追加 property-based tests: 91 件合格。
- 既存テストを含む全テスト: 892 件合格 (`python -m unittest discover -s tests`)。
- mutmut ベースライン (初回): killed 1652 / survived 217 / timeout 7 / no tests 1
  (total 1877、mutation score 88.0%)。
- 追加テストで 158 件の surviving mutant を殺した後の最終結果:
  killed 1810 / survived 59 / timeout 7 / no tests 1 (mutation score 96.4%)。
  残存 59 件は等価変異・性能・防御設定の変異として
  `docs/mutation-testing.md` に分類を記録した。

## 未解決・限界

- mutmut は実行時間・メモリが大きいため CI には載せず、ローカル手順とする。
- 対象は 4 箇所に限定し、リポジトリ全体の変異テストは行わない。
