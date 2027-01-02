# /correct・/no-prose 実行記録（2027-01-02、PR #140 フォローアップ）

対象: PR #140 のマージ後 main (`14095dc`) からのフォローアップ。
新しい規則「PR を ready にする前に `/correct` と `/no-prose` を実行する」に
対して、再発防止の仕組みと散文の棚卸しを行った。

## /correct

### 特定した繰り返しのミス区分

1. **例外・失敗・欠損の黙殺（fail-open）**
   - 証拠: `f515e3a` が `pipeline/serving_sync.py` の再送ループに
     `except D1Error: pass` を入れ、`8d45750` が「D1Error 握りつぶし」を
     修正。`fb3ba42`（既存パック取得失敗で停止）、`7523630`（読み戻し照合
     強化）、`fa9d318`（照合スクリプトの空母数・None 一致・補助目録取得
     失敗の黙殺を修正）も同じ系統。
   - 対策レベル: AST ガード
     `tests/test_no_silent_exceptions.py`。`pipeline/`・`verification/`・
     `.claude/skills/` の Python で、本体が `pass` / `continue` のみの
     `except` ハンドラを検査する。既存の 26 件はファイル・関数・例外型ごと
     のベースラインに凍結し、新規追加とベースラインの肥大化を失敗にする。
   - 上位の対策が取れなかった理由: 例外の扱いは関数ごとに異なり、全箇所を
     型で「記録または伝播必須」にすることは共通の戻り値型が無く困難。
     新しい抽象化は広範囲の改修になるため、AST ガードで追加を止めた。

2. **PR ready 前の必須手順の未実行**
   - 証拠: PR #140 は `/correct` と `/no-prose` を実行しないまま ready 化・
     マージされた（`gh pr view 140` の本文に実行マーカーなし）。
   - 対策レベル: CI ゲート。`verification/pr_ready_gate.py` が ready な PR
     本文に `<!-- pr-gate: correct -->` と `<!-- pr-gate: no-prose -->` が
     あるかを検査し、`.github/workflows/tests.yml` の `ready-gate` ジョブが
     `pull_request` の `edited` / `ready_for_review` を含むイベントで実行。
     draft は通過させ、ready で不足なら失敗にする。テストは
     `tests/test_pr_ready_gate.py`。
   - 上位の対策が取れなかった理由: 「実際にスキルを実行したか」はリポジトリ
     外の行為であり、GitHub 上で機械的に検証できるのは実行結果の申告まで。
     申告マーカーを ready の必要条件にすることで未実行のまま ready に
     する経路を塞いだ。

3. **保管庫の全件一覧 (`list_repo_files`) の使用**（既存対応済み）
   - 証拠: `c8f2769`・`5130db6`・`ed181b8`・`9ae66d0`。
   - 対応済み: `pipeline.hf_sync.list_files` への集約と
     `tests/test_no_list_repo_files.py`。今回新規の対策は不要。規則表に
     強制手段として明記した。

### 実在の過去ミスでの失敗証明

- `git show f515e3a:pipeline/serving_sync.py` をスキャナへ渡すと
  `pipeline/serving_sync.py:_apply_table:D1Error` を検出し、ベースライン外
  として失敗する。
- `git show 2e0c2af:verification/reconcile_backfill.py` を渡すと
  `verification/reconcile_backfill.py:main:Exception` を検出し、ベースライン
  外として失敗する。
- `gh pr view 140 --json body --jq .body` を
  `PR_BODY=... PR_DRAFT=false python3 verification/pr_ready_gate.py` へ渡すと、
  2 マーカー不足で終了コード 1。

### 規則表

`AGENTS.md` に規則と強制手段の表を追加した（既存の運用規則はレビュー、
機械強制できるものはテスト・CI ジョブへ対応付け）。

## /no-prose

### 棚卸しと分類

対象はリポジトリ内のエージェント向け散文ファイル（合計 105,937 バイト）。
分類結果:

- コード・テスト・ヘルパーの実装を言い換えていた記述（Python 探索順、
  doctor の検査項目、CI の実行手順、ヘルパーのコマンド一覧、固定件数・
  古い実測値など）は削除した。
- 機械強制できる規則はテストへ移した: features の見出し規約と相対リンク
  の検査を `tests/test_verify_skill_docs.py` に追加し、`features/README.md`
  の散文規約を削除。例外黙殺と PR ready マーカーは上記のテスト・CI へ。
- 残した文書: `AGENTS.md`（規則表）, `GLOSSARY.md`, `docs/adr/*`,
  `docs/STATE.md`, `docs/2026-12-26-hf-pack-design.md`, `docs/agents/*`,
  `README.md`, `docs/records/*`。ここは設計判断・運用方針・状態記録・
  実測証跡であり、コードへ置き換えられない判断コールなので残した。
- `SKILL.md` の「実入力で検証できない箇所」の表は、外部認証・大容量
  データが必要な判断と必要物を記録した運用上の正本として残した。

### バイト数の変化（変更ファイル）

| ファイル | 前 | 後 |
| --- | ---: | ---: |
| `AGENTS.md` | 1,109 | 1,899 |
| `docs/agents/domain.md` | 2,178 | 784 |
| `.claude/skills/verify-edinet-pipeline/SKILL.md` | 28,404 | 9,531 |
| `.claude/skills/verify-edinet-pipeline/features/README.md` | 5,793 | 2,914 |
| `.claude/skills/verify-edinet-pipeline/features/pipeline-cli-and-guards.md` | 7,477 | 4,899 |
| `.claude/skills/verify-edinet-pipeline/features/release-and-backfill-checks.md` | 8,929 | 8,908 |
| `.claude/skills/verify-edinet-pipeline/features/serving-api-companies.md` | 6,135 | 5,949 |
| `.claude/skills/verify-edinet-pipeline/features/serving-api-company-detail.md` | 5,588 | 5,440 |
| `.claude/skills/verify-edinet-pipeline/features/serving-api-meta.md` | 4,950 | 4,723 |
| `.claude/skills/verify-edinet-pipeline/features/serving-api-screen.md` | 4,303 | 4,028 |
| 対象全体（未変更文書を含む） | 105,937 | 80,146 |

削減は 25,791 バイト（約 24.3%）。`AGENTS.md` は規則表追加で増えたが、
対象全体では大幅に削減した。

### 残した散文の扱い

残した文書は運用・安全・ドメイン判断の規約であり、コードや型に置き換え
られない。Step 3 の blinded ablation eval（複数条件・複数試行・独立
judge）は本タスクでは実施していない。さらに削る判断が必要なら、残した
文書を対象に Step 3 の評価を実施して合格したものだけ残すのが次の手順。

## 検証

- 新規ガードテスト 10 件合格
  (`tests/test_no_silent_exceptions.py`, `tests/test_pr_ready_gate.py`,
  `tests/test_verify_skill_docs.py`)。
- 全 `python -m unittest discover -s tests` と `run_checks.sh all`、
  CI の `ready-gate` / `test` / `worker-test` / `verify` は PR で確認。

Executor: implementer
Co-authored-by: Yoshi_Dai <156129744+Yoshi-Dai-1@users.noreply.github.com>
