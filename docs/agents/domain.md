# Domain Docs

コードベースを調査するときに、エンジニアリング系スキルがこのリポジトリのドメイン文書を参照するための規則。

## 調査前に読むもの

- リポジトリルートの **`GLOSSARY.md`**
- **`docs/adr/`**: これから触る領域に関わる ADR を読む（multi-context の場合は `src/<context>/docs/adr/` も確認する）

これらのファイルが存在しない場合は**黙って進む**こと。欠落を指摘したり、先回りで作成を提案したりしない。用語や設計判断が実際に確定した時点で `/domain-modeling` スキルが遅延作成する。

## ファイル構成

single-context リポジトリ（このリポジトリの構成）:

```text
/
├── GLOSSARY.md
├── docs/adr/
│   ├── 0001-event-sourced-orders.md
│   └── 0002-postgres-for-write-model.md
└── pipeline/
```

multi-context リポジトリ（ルートに `GLOSSARY-MAP.md` がある場合）:

```text
/
├── GLOSSARY-MAP.md
├── docs/adr/                          ← システム全体の判断
└── src/
    ├── ordering/
    │   ├── GLOSSARY.md
    │   └── docs/adr/                  ← コンテキスト固有の判断
    └── billing/
        ├── GLOSSARY.md
        └── docs/adr/
```

## 用語集の語彙を使う

出力でドメイン概念に言及するとき（Issue タイトル、リファクタ提案、仮説、テスト名など）は、`GLOSSARY.md` の定義どおりの用語を使う。用語集が避けている同義語へ揺らさない。

必要な概念がまだ用語集にない場合は、プロジェクトが使っていない言葉を持ち込んでいる可能性（見直し）か、本当に抜けている用語がある可能性（`/domain-modeling` 向けの記録候補）のサインである。

## ADR との矛盾を明示する

出力が既存の ADR と矛盾する場合は、黙って上書きせず明示的に指摘する:

> _ADR-0007（イベントソーシングによる注文管理）と矛盾するが、再検討する価値がある理由: …_
