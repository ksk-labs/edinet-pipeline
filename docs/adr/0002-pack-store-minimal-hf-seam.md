# hf-pack-store が最小の HF 境界（PackRepository）を所有する

`pipeline/pack_store.py` を深化させるにあたり、リポジトリ全体の `hf_sync` 統合を前提にすると変更範囲が広がり、**パック**読み書きの重複・競合リスク解消が止まってしまう。そこで本設計では、**保管層**への外部境界を `hf-pack-store` 自身が所有する最小の `PackRepository`（`exists` / `download` / `read_range` / `commit` の4操作）に限定して定義し、Range 転送・一時ファイル・時計やスリープは個別の外部ポートに分割しない。

また、PR 1〜3 の対象は主要読み書き経路に絞り、`pack_regen.py`（および `pipeline/pack.py` の既存メモリ版ヘルパー）、`backfill_missing.py`、`workers/serving_api.js` は変更対象外とする。代わりに JSONL 形式の**パック索引**と `packs/...` のパス規則はそのまま維持し、既存ツールや配信 Worker との互換を保つ。

## 影響・トレードオフ

- `pipeline/pack.py` を無変更のまま再利用するため `pack_regen.py` への回帰リスクを避けられ、テストでは単一の偽リポジトリ実装（`InMemoryPackRepository`）で境界全体を検証できる。
- `hf_sync` 側のリトライや HF 呼び出しとは一時的に二重管理が残る（ただし `Retry-After` や `no-changes` 判定の定数・規則は既存実装と揃える）。リポジトリ全体の HF 層統合が必要になった時点で改めて検討する。
