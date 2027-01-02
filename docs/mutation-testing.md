# 変異テストと property-based tests の対象と運用

## 目的

通常の例示テストでは見逃しやすい境界・数値・照合の誤りを、Hypothesis の
property-based tests と mutmut の変異テストで補う。リポジトリ全体は対象に
せず、壊れると影響が大きい箇所だけを明示的な基準で選ぶ。

## 選定基準

1. **失敗時の被害が大きい**: 金銭・数値・単位・期間・ID の誤り、静かな
   データ破損、アーカイブ破損、パス脱出、SQL 破損・同期欠落につながる。
2. **入力の組合せと境界が多い**: スケール・符号・桁区切り・ゼロ、訂正と
   同一提出日時、決算期末、任意バイト列とパス、引用符・Unicode・NULL・
   バイト上限など、例示テストだけでは取りこぼす入力がある。
3. **テストで不変条件を書ける**: 往復性、冪等性、単調性、保存則、参照
   実装との同値性、異常入力の拒否として表現できる。
4. **既存 CI と両立できる**: ネットワーク・実データ・外部認証に依存せず、
   決定的に短時間で実行できる。
5. **変異テストの対象を絞れる**: モジュール内の危険な計算・照合関数に
   テストを対応させ、対象外の I/O や CLI へ変異が広がらない。

## 選定した対象

| 対象 | 危険な関数 | 危険性の具体的内容と影響 |
| --- | --- | --- |
| `pipeline/convert_core.py` | `parse_xbrl`, `parse_inline_xbrl`, `_parse_ix_number`, `parse_units`, `parse_contexts`, `normalize_prefix`, `convert_document` | XBRL の `scale`・符号・`numunitdecimal`(円/銭)・`numcommadecimal` を誤ると、Silver の全金額が桁・符号ごと静かに壊れる。Inline XBRL との同値性、重複除去キーの `Decimal`、拡張要素名の接尾辞除去、壊れた XML の回復も失敗すると抽出欠落・重複・要素名不一致になる。 |
| `pipeline/gold.py` | `period_months`, `dimension_class`, `resolve_winners`, `eval_formula`, `build_doc_lineage` | 訂正 (`final`)・提出日時・`doc_id` の優先順を誤ると、確定値として古い値や別会社の次元を採用し、Gold の財務指標と訂正系譜が誤る。`period_months` の境界は変則決算フラグと年次期間の採用可否を左右する。式評価の除算・欠損処理の誤りは指標値を誤らせる。 |
| `pipeline/pack.py` | `build_pack`, `verify_pack`, `build_pack_file`, `verify_pack_file`, `extract_pack_file`, `merge_index`, `month_of_path` ほか | パックの tar 構成・offset・sha256 照合・索引統合・展開パスの検査を誤ると、原本のサイレントな破損・改ざん見逃し・索引の古い行の残留・展開先外への書き込みが起きる。ストリーミング実装と一括実装の不一致も保存物の再現性を壊す。 |
| `pipeline/serving_sync.py` | `normalize_value`, `sql_literal`, `row_hash`, `batched_insert_sqls`, `insert_sql`, `update_sql`, `delete_sql`, `compute_diff`, `derive_current_edinet_code`, `derive_current_name`, `derive_latest_annual`, `build_company_rows` | SQL リテラルの引用符エスケープ漏れは構文破壊・SQL 注入になる。NaN/Inf の残留、UTF-8 バイト上限の計算誤り、`INSERT`/`UPDATE`/`DELETE` の差分分類ミス、現行コード・名称・最新年次の非決定的な選択は、提供層のデータ欠落や誤表示を起こす。 |

## 対象外にした候補

| 候補 | 対象外の理由 |
| --- | --- |
| `pipeline/gold.py` の I/O・CLI・アップロード (`fetch_inputs`, `write_outputs`, `upload_outputs`, `cmd_*`) | HF とファイル入出力が中心で、property-based test の不変条件より結合テスト向き。変異対象は純粋な計算・照合関数に絞る。 |
| `pipeline/parse.py` と `pipeline/statements/*` | arelle や大きな書類処理に依存し実行が重い。変換規則の純粋な入口である `convert_core.py` を先に固める。 |
| `pipeline/pack_store.py` | HF transport・再試行・競合再取得を含むため、まず tar と索引の純粋な整合性を `pack.py` で固める。既存の境界テストも多い。 |
| `pipeline/reconstruct_v1.py` | 会社 ID の再構成も重要だが、履歴全体の parquet バッチ処理であり、今回選んだ 4 箇所より変更の影響範囲が限定的。ID 決定規則の一部は `serving_sync.py` の `derive_*` で検査している。 |
| `pipeline/company_master.py`, `pipeline/codelist.py`, `pipeline/discovery.py`, `pipeline/taxonomy.py` | 外部 API・CSV ダウンロード・大きな状態機械が中心で、ネットワーク非依存の決定的な property に落としにくい。既存テストと実データ検証の領域。 |

## property-based tests

追加したテストは `tests/test_convert_core_properties.py`、
`tests/test_gold_properties.py`、`tests/test_pack_properties.py`、
`tests/test_serving_sync_properties.py`。すべて `python -m unittest discover -s tests`
で実行される。Hypothesis は `derandomize=True`、`database=None` で実行環境や
過去の失敗例ファイルに依存せず決定的にする。ネットワーク・実データは使わない。

主な不変条件:

- `convert_core`: XBRL と Inline XBRL の同値性、数値・スケール・符号の参照
  実装一致、単位の numerator/denominator 順序、期間の instant/期間、要素名の
  接尾辞除去、重複除去とメタデータ写像、不正値の分類。
- `gold`: 暦月数の境界・単調性・年シフト不変性、次元区分、勝者決定の参照
  実装一致と入力順不変性・統計保存則、数式評価の Python 参照実装一致、
  訂正系譜の最新訂正選択と入力順不変性。
- `pack`: パック作成・読取・verify の往復と冪等性、索引の round-trip と
  新しい行優先のマージ、ストリーミング実装と一括実装のバイト同値性、
  改ざん・欠落・重複の検出、展開パス脱出の拒否、Range 取得。
- `serving_sync`: 値正規化の冪等性、SQL リテラルの独立パーサ・SQLite での
  往復、行ハッシュの参照実装一致、INSERT の UTF-8 バイト上限分割と SQLite
  実行、差分の分類と適用後の保存則、現行ビュー選択の参照実装一致と入力順
  不変性。

## mutmut の設定と実行

`pyproject.toml` の `[tool.mutmut]` で、上記 4 モジュールだけを対象にし、
危険箇所の property-based tests に対応する行だけを変異させる
(`mutate_only_covered_lines = true`)。対象外の関数・ファイルは変異しない。
テスト側は環境変数 `HYPOTHESIS_MAX_EXAMPLES` で Hypothesis の例数を切り替え、
CI の通常実行は既定の例数、mutmut 実行時は 8 例に絞って現実的な時間に収める
(境界例は例示テストと property の生成戦略で固定している)。

```bash
python3 -m venv /tmp/edinet-dev-venv
/tmp/edinet-dev-venv/bin/pip install -r requirements-dev.txt
PYTHON_BIN=/tmp/edinet-dev-venv/bin/python verification/run_mutmut.sh
/tmp/edinet-dev-venv/bin/python -m mutmut results
```

`verification/run_mutmut.sh` は毎回 `mutants/` を作り直して実行し、結果を
`mutants/` に残す。CI の `test` ジョブでは Hypothesis のテストを実行するが、
mutmut は実行時間とメモリ使用量が大きいため CI には載せず、このローカル
手順で実行する。

### ベースライン結果

対象 4 モジュールの危険関数に対して mutmut を実行した。初回ベースライン
(追加テスト前) と、明白な surviving mutant を追加テストで殺した後の結果を
示す。最終結果は `mutmut export-cicd-stats` の値と一致する。

| 対象 | total | killed | survived | timeout | no tests | suspicious |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `pipeline/convert_core.py` | 840 | 819 | 21 | 0 | 0 | 0 |
| `pipeline/gold.py` | 288 | 283 | 5 | 0 | 0 | 0 |
| `pipeline/pack.py` | 418 | 384 | 27 | 7 | 0 | 0 |
| `pipeline/serving_sync.py` | 331 | 324 | 6 | 0 | 1 | 0 |
| 合計 | 1877 | 1810 | 59 | 7 | 1 | 0 |

- 初回ベースライン: killed 1652 / survived 217 / timeout 7 / no tests 1
  (mutation score 88.0%)。
- 追加テスト後: killed 1810 / survived 59 / timeout 7 / no tests 1
  (mutation score 96.4%)。追加テストで 158 個の surviving mutant を殺した。
- 実行環境: Python 3.12、mutmut 3.10.0、Hypothesis 6.179.0、pytest 9.2.0。
  `HYPOTHESIS_MAX_EXAMPLES=8` で全 1877 変異を約 16 分 (2 worker) で走査した。
  CI の通常テストは既定の例数 (40〜60) で実行する。
- timeout 7 件はいずれも `pipeline/pack.py` のチャンク読み取り・検証系で、
  読み取りサイズの変異により処理が進まなくなったものを mutmut のタイムアウトが
  捕捉した。
- no tests 1 件は `pipeline/serving_sync.py` の `run_sync` のデフォルト引数
  行で、選定した危険関数 (不変条件テストの対象) の外にある。

### 残存変異と扱い

残った 59 件は、追加テストで落とせない等価変異または性能・防御設定の変異で、
データ破損や誤値を起こすものではないと確認した。

| 対象 | 件数 | 分類 |
| --- | ---: | --- |
| `convert_core` | 21 | `format(Decimal, "F")` と `"f"`、`decode("UTF-8")` と `"utf-8"` の別名、`new_stats()` が全キーを初期化するため到達しない `.get` の既定値、1 文書につき最大1回の回復回数、`lxml` の既定動作と同じパーサ設定、`fmt` 未指定時の既定分岐、XML 名前空間 URI に `}` を含まないことによる `partition`/`rpartition` 同値。 |
| `gold` | 5 | 最終的に上書きされる `resolve_winners` の初期 stats 値、優先順位の 1 と 2 の順序同値、同一キーでの `>`/`>=` 同値。 |
| `pack` | 27 | 無圧縮 tar に対する `tarfile.open` の既定 mode、チャンク読み取りサイズ (出力ハッシュは同一)、先行する offset/size 照合で到達しない防御的境界条件、HTTP ヘッダの大文字小文字、`ensure_ascii=None`/`UTF-8` 別名、10 文字日付に対する `day[8:11]` と `day[8:10]` の同値。 |
| `serving_sync` | 6 | 0/1 の rank に対する 2 の順序同値、同一値比較での `<=`/`<` 同値、`ensure_ascii=None`/`UTF-8` 別名、配列 payload では使われない JSON の key separator。 |

## 制約と今後の拡張

本番コードの挙動は変更していない。対象は 4 箇所に限定しており、リポジトリ
全体の変異テストは行わない。他の I/O や大規模モジュールは、必要になった時点で
同じ選定基準に従って個別に追加する。
