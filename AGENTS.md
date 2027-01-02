# AGENTS.md（edinet-pipeline）

## 目的
EDINET の開示書類を毎日自動で取得・解析し、型つきデータへ変換するパイプライン。データ本体は Hugging Face の financial-lakehouse-v2 に置く。

## 規則と強制手段
| 規則 | 強制手段 |
| --- | --- |
| 成果物は日本語で書く。 | レビュー（機械強制なし） |
| コミットには Executor トレーラを付ける（例: `Executor: implementer`）。 | レビュー（機械強制なし） |
| API キー等の秘密をリポジトリとログに出さない。 | レビュー（機械強制なし） |
| 既存資産（ARIA-3、financial-lakehouse）へは読み取りのみで、書き込まない。 | レビュー（機械強制なし） |
| 保管庫の一覧は接頭辞取得 `pipeline.hf_sync.list_files` を使い、`list_repo_files` を直接呼ばない。 | `tests/test_no_list_repo_files.py`（CI `test`） |
| 例外・欠損・失敗を黙って `pass` / `continue` しない。 | `tests/test_no_silent_exceptions.py`（CI `test`） |
| PR を ready にする前に `/correct` と `/no-prose` を実行し、結果と `<!-- pr-gate: correct -->` / `<!-- pr-gate: no-prose -->` を PR 本文に残す。 | `verification/pr_ready_gate.py` と `.github/workflows/tests.yml` の `ready-gate`（CI） |

## Agent skills

### Issue tracker

課題と仕様は GitHub Issues で管理する（種別宣言行・`spec` ラベル・トリアージ5語などの規則あり）。詳細は `docs/agents/issue-tracker.md` を参照。

### Triage labels

トリアージ5語（`needs-triage` / `needs-info` / `ready-for-agent` / `ready-for-human` / `wontfix`）を標準名のまま使用する。詳細は `docs/agents/triage-labels.md` を参照。

### Domain docs

single-context（ルートの `GLOSSARY.md` と `docs/adr/`）。詳細は `docs/agents/domain.md` を参照。
