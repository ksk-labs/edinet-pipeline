# AGENTS.md（edinet-pipeline）

## 目的
EDINET の開示書類を毎日自動で取得・解析し、型つきデータへ変換するパイプライン。データ本体は Hugging Face の financial-lakehouse-v2 に置く。

## 規則
- 成果物は日本語で書く。
- コミットには Executor トレーラを付ける（例: Executor: implementer）。
- API キー等の秘密をリポジトリとログに出さない。
- 既存資産（ARIA-3、financial-lakehouse）へは読み取りのみで、書き込まない。

## Agent skills

### Issue tracker

課題と仕様は GitHub Issues で管理する（種別宣言行・`spec` ラベル・トリアージ5語などの規則あり）。詳細は `docs/agents/issue-tracker.md` を参照。

### Triage labels

トリアージ5語（`needs-triage` / `needs-info` / `ready-for-agent` / `ready-for-human` / `wontfix`）を標準名のまま使用する。詳細は `docs/agents/triage-labels.md` を参照。

### Domain docs

single-context（ルートの `GLOSSARY.md` と `docs/adr/`）。詳細は `docs/agents/domain.md` を参照。
