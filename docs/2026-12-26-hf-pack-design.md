# HF保管庫の詰め込み移行 設計（2026-12-26）

ユーザー承認: 2026-12-26 03:41「進めてください」。数十年運営が前提で、
保管庫分割は根本解決でないため不採用。データを一切失わない。

## 実測（2026-12-25）

- 合計約999,997件で上限100万件に到達。新規追加のみ422拒否、
  既存ファイルの上書きは可能。
- raw 898,525件・約454GB、statements 99,621件（doc 88,256・
  company 10,906）。この2つで99.8%。
- PDF速度実測: 包みへのRange部分取得は直接取得と同等。索引を
  毎回取ると約2秒増えるため、索引はWorker側に保持する。

## 形

- 包み: 無圧縮tar。部材名は元のrepoパスそのまま。
  新規日次分は packs/raw/YYYY/MM/DD.tar（1日1ファイル）、
  既存分の移行は月単位 packs/raw/YYYY/MM/month.tar。
  statements/docも同じ形（packs/statements-doc/...）。
  会社ファイルとD1要約は今の形のまま。
- 索引: packs/index/<種別>-YYYY-MM.jsonl（月1ファイル、上書き）。
  各行は path・pack・offset・size・sha256。
- 読み出し: 索引を引いて包みへRange取得しsha256照合。
  索引・部材が無ければ個別ファイルへフォールバック（二重読み）。
  画面のPDFはWorkerが索引を保持して同じ経路で返す。
- 冪等・再開: 包みは部材集合から決定的に作る。既存包みがある日は
  中身を引き継いで詰め直す。目録のokは包みと索引の実在確認後だけ。
- 削除の前提: 包みの中身が元と全件一致（部材集合・サイズ・
  sha256・offset範囲）する照合合格。照合結果をユーザーへ示し
  確認を得てから個別ファイルを消す。

## 塊の順序

1. 基盤と日次取得の切り替え（本PR）: pipeline/pack.py、
   discoveryの原本保存を日次包みへ、parseの読み出しフォールバック。
2. 空きの確保: 包みと索引自体が新規ファイルのため、開始には
   空きが要る。再生成可能な層（diag・failure等約1,000件）の
   削除はユーザー確認事項。日付つき小ファイル（codelist・gold・
   monitor等）は年数百件規模で数十年でも問題にならないため、
   空きができれば今の形で再開できる。
3. reacquire・statements生成の書き込み切り替え。
4. 既存raw・statements/docの月単位詰め込みと全件照合。
   照合合格分からユーザー確認のうえ個別ファイル削除。
5. WorkerのPDF配信（索引保持＋Range取得）と速度の実物確認。

## 留保

- 包み1ファイルの大きさ: raw月平均約3.7GB。HFの1ファイル上限と
  アップロード時間は移行実施時に実測し、超える月は分割する。
- 上書きと新規追加を混ぜたコミットの挙動: **実測確認済み（2026-12-31）**。
  - 実行: https://github.com/ksk-labs/edinet-pipeline/actions/runs/52918308839
  - 対象: 事前作成した非公開検証用 dataset repo `Yoshi-Dai/edinet-pack-verify-scratch`（本番 `Yoshi-Dai/financial-lakehouse-v2` には一切触れていない）。
  - 合格（4/5 ケース）:
    - `seed_pack` (2.784s): 初期パック・索引コミット、`verify="full"` と読み戻し SHA-256 一致。
    - `mixed_pack_overwrite_and_new_extras` (3.735s): 単一 `HfPackStore.commit` で既存の `packs/raw/2026/11/01.tar`・`packs/index/raw-2026-11.jsonl` の上書きと新規 `verify/2026-11/ledger.jsonl`・`verify/2026-11/summary.json` の追加を同時実行し、`verify="full"` と `m1`(v2)・`m2`(new)・`ledger`・`summary` 全件の SHA-256 一致を確認。
    - `mixed_repo_overwrite_and_add` (0.678s): `HfPackRepository.commit` で `ledger.jsonl` 上書きと新規 `extra2.json` 追加を同時実行し、双方の SHA-256 一致を確認。
    - `conflict_fail_closed` (0.999s): `overwrite=False` 競合時に `PackMemberConflictError` を送出し、遠隔 `m1` が不変であることを確認。
  - ケース5観測（`no_changes_idempotent`, 0.175s）: 同一バイト列（`verify/2026-11/extra2.json`）の再コミット時、実 HF は 4xx の `"no-changes"` エラーではなく正常成功（`outcome="committed"`, `hf_error=null`）を返した。検証スクリプトが `"no_changes"` を厳格に要求したため終了コード 1 となったが、運用上の障害ではない（`HfPackRepository.commit` は通常成功と 4xx `"no-changes"` の両方を冪等に許容する）。
  - 後始末: 作成した5ファイルは `CommitOperationDelete` で全件削除済み（`files_deleted: true`, `files_cleanup_error: null`）。事前作成 repo 自体はオーナーによる手動削除のため残置。
  - PR #132/#133 で追加した一時検証ワークフロー・スクリプト・テスト3ファイルは本 PR で削除済み。

## 本塊の実装（2026-12-26、ローカル実装とテストまで）

塊3・4のコードを実装した。reacquire の flush は提出日ごとの包み
＋月次索引へ切り替え、diag は月ごとに1ファイル上書きにした。
statements 生成の checkpoint は月次包み＋索引を台帳・summary と
同じコミットに置き、集約側（_fetch_aggregate_input、foreign 補完、
日次増分集約、zip 取得）は個別ファイルが無ければ索引から Range
取得して sha256 照合する二重読みにした。既存分は
pipeline/pack_existing.py と手動 dispatch ワークフロー
pack_existing.yml（kind・month・dry_run 既定 true）で月単位に
詰め、原本 sha256 と全件照合、読み戻し再照合まで行う。個別
ファイル削除は含めない。包みの作成・照合は pipeline/pack.py の
ストリーミング版（build_pack_file / verify_pack_file）を使い、
月次包みをメモリへ載せない。push・dispatch・削除は未実施で、
1か月実測（所要時間・包みサイズは summary へ記録）が次の確認。

## Worker PDF配信の設計（未実装、塊5）

画面の原典 PDF は、個別ファイル削除後も同じ URL で返せるよう
Worker が包みから引く。実装はこの塊では行わない。

- 経路: 既存 PDF URL（提出日と doc_id を含む形）を Worker が受け、
  部材パス raw/edinet/YYYY/MM/DD/pdf/<doc_id>.pdf を組み立てる。
  まず個別ファイルがあれば従来どおり返し、無ければ月次索引
  packs/index/raw-YYYY-MM.jsonl を引いて包みへ Range 取得する
  （二重読み。移行中・削除前後で URL を変えない）。
- 索引保持: 索引は月ごとに Worker 側へ保持する（Cache API または
  メモリ、月単位で失効時刻つき）。毎回索引を取ると約2秒増える
  実測があるため、通常要求では保持分だけを使う。保持分に部材が
  無い場合は索引を1回だけ取り直してから判定する（新規提出分と
  詰め直しへの追随）。索引の取得失敗時は保持分があればそれを使い、
  無ければ 502 を返す（404 と混同しない）。
- Range取得: 索引行の pack・offset・size で HF へ
  Range: bytes=offset-(offset+size-1) を送る。認証が要る場合は
  Worker の secret からトークンを付け、応答やログへ出さない。
  取得したバイト列は索引行の sha256 と照合してから返す。
  クライアント側の Range 要求（PDF ビューアの部分読み）には、
  照合済み全体からの切り出しで応えるか、全体を 200 で返す
  （どちらにするかは速度確認で決める）。
- キャッシュ: PDF 本体は Cache API へ置いてよい。キャッシュ鍵は
  部材パスと索引行の sha256 の組とし、詰め直しで offset が
  変わっても内容が同じなら再利用できる形にする。照合に失敗した
  応答はキャッシュしない。
- 応答: 索引を取り直しても部材が無く、個別ファイルも無ければ
  404。sha256 照合失敗・包み取得失敗は 502 とし、壊れた PDF を
  200 で返さない。Content-Type は application/pdf、ファイル名は
  <doc_id>.pdf とする。
- 速度確認方法: 実装後に実物で測る。対象は小さい PDF と大きい
  PDF、索引保持が温かい場合と冷たい場合（索引取り直し含む）、
  本体キャッシュ有無の各条件で、従来の個別ファイル直接取得と
  Worker 経由の応答時間を複数回測って中央値とばらつきを比べる。
  包みへの Range 部分取得自体は直接取得と同等という実測
  （2026-12-25）があるため、差が出る場合は索引保持とキャッシュ
  の効きを切り分けて確認する。404・照合失敗（索引行を意図的に
  ずらした試験用月）・新規提出直後（索引取り直し）の応答も
  あわせて確認する。
