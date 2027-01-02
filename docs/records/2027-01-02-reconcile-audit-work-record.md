# 照合スクリプト監査・硬化（2027-01-02）

## 対象

- `verification/reconcile_backfill.py`
- `verification/check_sample_regression.py`
- `tests/equiv_check.py`（関連する照合ゲート）
- 関連テスト・スキル文書

## 監査結果（修正前）

### 何を照合していたか

- `verification/reconcile_backfill.py`: 固定リビジョンの v1 索引
  (`doc_id`, `submit_at`, `xbrl_flag`, `raw_zip_path`, `doc_type`) を母数に、
  v2 の `silver/month=YYYY-MM/ledger.jsonl` の状態・記録行数と
  `silver.parquet` の `doc_id` 件数を突き合わせる。未収穫書類は
  取得目録・解析目録・parquet 行数から 4 区分に分類する。
  母数の網羅性と行数一致は確認するが、抽出結果の値・要素・単位・期間・
  次元・訂正系譜の中身は見ていない。v2 側の目録と parquet は同じ変換
  パイプラインの成果物であり、意味の独立再計算ではない。
- `verification/check_sample_regression.py`: 試作確定値
  (`prototype/output/silver_sample.parquet`, 21,079 行) と本番 Silver を
  受け入れキー・共通全列の多重集合で比較する差分検出。
- `tests/equiv_check.py`: 8 標本 9,078 事実の固定ハッシュ
  (`tests/equiv_samples.json`) と arelle 抽出を比較する回帰ゲート。
  期待値は既存 Silver から 2026-11-17 に計算したスナップショットであり、
  原文 XBRL からの独立再計算ではない（`--silver-dir` で Silver 実物とも照合）。

### 見つけた信頼性の穴

- `reconcile_backfill.py` は母数が空でも 0 件の差分として終了コード 0。
- silver 目録の `status=ok` に行数が無い場合、`counts.get(doc_id)` と
  `rows` がともに `None` になり行数不一致を検出せず通過しうる。
- `classify_missing` の recovered 判定も `doc_rows.get(doc_id) == rows`
  なので、両方 `None` の欠損データを recovered に誤分類しうる。
- silver 目録に無い書類が parquet に余分にあっても、`total_rows_parquet`
  を表示するだけで失敗にしていなかった。逆に正当な日次解析・補完解析の
  追加分 (parse 目録由来) を区別する仕組みも無かった。
- parquet のスキーマ (列・型) と `doc_id` の妥当性を検査していなかった。
- 目録の壊れた/不正な行、月をまたぐ重複、ジョブ月と目録月のずれを
  検査していなかった。
- `--cache-dir` の既存ファイルは無条件に再利用され、ダウンロードは
  直接書き込みで中断時に部分ファイルをキャッシュとして残しうる。
  V2 の `main` リビジョンは可変で固定手段が無かった。
- 補助目録 (`parse` / `acquisition`) の取得失敗を握りつぶし、結果に
  残さなかった。
- `check_sample_regression.py` は「共通列」だけを比べるため、実績側で
  非キー列が欠落・追加されても黙って無視した。空の入力同士でも合格。
- `equiv_check.py` は `--doc-ids` に未知 ID を渡しても無視し、対象が
  0 件でも合格にできた。

## 修正内容

- `verification/reconcile_backfill.py`:
  - JSON 結果に `status` (`pass`/`fail`)、`failures` (項目別件数)、
    `coverage` (母数・検査月数・行数・説明済み追加分) を追加。
  - 空母数、`rows` 不正な ok 目録、不明 status、壊れた目録行、スキーマ
    不一致、`doc_id` 不正、月をまたぐ重複、目録と索引の月ずれ、
    non-ok 目録なのに parquet に存在する書類を失敗にする。
  - parquet の余分な書類を parse 目録の ok + 行数一致で説明できれば
    `explained_extra_parquet_docs` に計上し、説明できなければ
    `unexplained_extra_parquet_docs` として失敗にする。
  - `classify_missing` の recovered は行数が 0 以上の整数であり、
    parquet に実在して一致する場合だけに限定。
  - `_download` を一時ファイル + `os.replace` にし、失敗時に既存
    キャッシュを壊さず部分ファイルも残さない。timeout を追加。
    キャッシュ再利用は既定のまま `--refresh` で再取得、`--v2-revision`
    で V2 リビジョンを固定可能。結果に `input` を記録。
  - 補助目録の取得失敗は `missing_aux_files` に残す。
  - 出力の集計・一覧をソートし決定的にした。
- `verification/check_sample_regression.py`:
  - 空入力 (expected / actual) を失敗にする。
  - `cell` 以外の列について、実績側の列欠落・余分・型不一致を
    スキーマ不一致として失敗にする。
  - 必須キー列欠落を例外ではなく明示的な不一致にする。
  - NaN を正規化して多重集合比較し、差分表示順を決定的にした。
- `tests/equiv_check.py`:
  - マニフェストの構造・doc_id 重複・`total_facts` 整合を検査。
  - `--doc-ids` の未知 ID・空指定・対象 0 件を失敗にする。
  - 欠落 zip・抽出失敗・Silver 読取失敗・Silver 不一致の件数を明示。
- テスト追加: `tests/test_reconcile_backfill.py` (13 件)、
  `tests/test_check_sample_regression.py` (8 件)、
  `tests/test_equiv_check.py` (6 件)。
- 文書更新: `.claude/skills/verify-edinet-pipeline/SKILL.md`、
  `.claude/skills/verify-edinet-pipeline/features/release-and-backfill-checks.md`。

## 検証

- 新規テスト 27 件 + 既存 `tests/test_backfill_missing.py` 13 件合格。
- 全テスト `python -m unittest discover -s tests` 791 件合格。
- `check_sample_regression.py` を実在の試作 parquet と `cell` 列を
  除いたコピーで実行し、スキーマ一致・21,079 行一致・終了コード 0 を確認。
- 実 v1 索引 parquet と実 HF v2 データでの `reconcile_backfill.py` 実行は
  未実施（下記の理由）。

## 直せない箇所と必要物

- **全母数の値・意味の検証:** `reconcile_backfill.py` が保証するのは
  doc_id 網羅性・行数・スキーマ・分類まで。全書類の抽出値の正しさを
  独立再計算するには v1 raw zip（日別 tar、大容量）と独立抽出器、
  および全月分の実行時間が必要。固定リビジョンの v1 索引 parquet も
  リポジトリに無く大容量なので、実 HF に対する全数照合は環境依存。
- **期待値の独立性:** `equiv_check.py` の固定ハッシュは既存 Silver 由来で
  あり、既存 Silver と arelle の共通誤りは検出できない。原文から独立に
  期待値を作る運用・データ整備が必要。標本 zip 取得には EDINET API キー、
  `arelle-release==2.47.5`、タクソノミキャッシュが必要。
- **unobtainable 理由の妥当性:** 取得目録の `EdinetError` と理由文字列が
  実際に EDINET 側の恒常的取得不能かは記録を信頼する。検証するには
  EDINET API への再問い合わせ（API キーと通信许可）が必要。
- **v2 キャッシュの鮮度:** `--refresh` で取り直せるが、HF の `main` が
  進むと既定キャッシュは古くなりうる。運用で `--v2-revision` 固定と
  `--refresh` のどちらかを選ぶ必要がある。
- **照合結果の意味的裏付け:** `check_sample_regression.py` の試作値は
  `prototype/output/verification_report_step2.md` の独立再抽出で裏付け
  られているが、本番側の全件値検証は上記の raw zip が必要。

Executor: implementer
Co-authored-by: Yoshi_Dai <156129744+Yoshi-Dai-1@users.noreply.github.com>
