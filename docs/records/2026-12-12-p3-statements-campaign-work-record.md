# 工程3 財務諸表 JSON 生成キャンペーン段階1準備 作業記録

- 対象: 全社・全年度生成キャンペーン段階1の準備として、試作生成器を
  edinet-pipeline へ移し、マニフェスト・月次生成・集約と GitHub Actions
  ワークフローを配線する。
- 基準 main: `5d2d0d531732715b13dcb2af51e840f84260db27`
- 作業コピー: `~/workspace/goals/edinet/hidden_files/p3-stage1-prep/repo`
- 実施役: implementer（プッシュ・PR 作成・レビュー・マージはメインが行う）
- 本記録の時点では GitHub へのプッシュ、PR 作成、マージ、HF への
  アップロードは行っていない。

## 1. 設計の決定

### 1.1 配置と段階

- 生成器一式は `pipeline/statements/` 配下に置く。
  - `generator.py`: 試作 `generate_json.py` の移植。
  - `textblock.py`: 試作 `textblock_parse.py` の移植。
  - `extractors/pre_tree_all.py`、`pre_tree_se.py`、`pre_tree_notes.py`、
    `pre_tree_segments.py`: 生成器が実際に使う抽出器4本。
  - 旧前提検証用 `pre_tree.py` は現行生成器から使われていないため入れない。
  - `campaign.py`: マニフェスト、月次生成、集約、HF 配置の配線。
- 対象は有価証券報告書（120）と訂正有価証券報告書（130）の全件。
- 段階1は計画書の集計条件に合わせ、府令010・証券コードあり・XBRL ありの
  有報から会社ごとに直近年度を選ぶ。加えて、その直近有報を親とする
  訂正有報も段階1に含める。訂正を段階2へ後回しにすると、段階1で画面へ
  接続した直近年度が確定値にならないためである。
- 段階2は企業分の残り、段階3はファンド分（府令030）とする。
- v1 索引だけを使ったローカル実測では、マニフェストは90,594件、
  XBRL あり87,302件、XBRL なし3,292件。段階1は4,790件で、内訳は
  直近有報4,450件とその訂正340件である。v2 catalog 台帳で直近書類を
  補完すると件数は変わる。

### 1.2 入力

- 書類メタは、v1 索引（固定リビジョン、ワークフローで SHA-256 照合）と
  v2 catalog 台帳を合成する。v1 索引に無い直近書類は catalog 側から加え、
  既存書類は不足項目だけを catalog で補う。
- 書類 zip は v1 日次 tar を主経路とし、日単位で取得して必要な zip だけを
  取り出し、tar は処理後に消す。tar に無い場合と v1 索引に無い直近書類は、
  v2 `raw/edinet/<提出日>/zip/<doc_id>.zip` を補完経路とする。
- Silver は提出月の `silver/month=<提出月>/silver.parquet` を1回だけ読み、
  対象書類分だけをメモリに載せる。
- PDF 実在確認は書類ごとではなく提出日ごとに1回だけ行い、結果を
  生成ワーカーへ渡す。旧年度 PDF が v2 raw に無い場合は `pdf_url` を
  付けない。日次 tar からの旧年度 PDF 取り出しは今回の範囲外である。
- 抽出器の zip 展開は、絶対パスや `..` で展開先の外を指す項目を拒否する
  共通処理へ寄せた。提出者 zip は外部入力であるためである。

### 1.3 生成、台帳、再開

- 生成は提出月単位で、ジョブ内は既定3プロセス。書類ごとに作業
  ディレクトリを分け、arelle webcache もワーカーごとに分けて競合を避ける。
- 配置先は計画どおり次とする。
  - `statements/manifest.jsonl`
  - `statements/manifest-summary.json`
  - `statements/doc/<doc_id>.json`
  - `statements/ledger/month=<提出月>.jsonl`
  - `statements/ledger/month=<提出月>.summary.json`
  - `statements/company/<キー>.json`
  - `statements/index.json`
- 再開判定は「マニフェスト − 台帳で完了した分」。完了は `ok` と
  XBRL なしの `skipped`。`partial` / `failed` は理由コードつきで台帳に
  残し、再実行で再試行する。
- 書類 JSON を原子的に書いてから台帳へ記録する。台帳だけが進んで
  成果物が欠けたまま再開で飛ばされる状態を作らないためである。
- HF への配置は500書類ごとに、書類 JSON・台帳・要約をまとめて1コミット
  とする。500件の根拠は、HF コミット作成レート制限（約128件/時、
  2026-11-20 実測）に対し、月次ジョブの通常規模（平均677件）では
  2コミット、最大規模（3,274件）でも7コミットに収まることである。
- 同じ提出月の run は台帳ファイルを共有するため、ワークフローの
  concurrency で直列化する。異なる提出月は最大20ジョブまで並行実行する。
  20は計画の仮置きであり、ksk-labs の同時実行上限は未確認である。

### 1.4 集約

- 集約は台帳と書類 JSON を突き合わせ、会社ファイルと索引を決定的に
  再構築する。台帳で対象なのに書類 JSON が無い場合、または sha256 が
  合わない場合は例外にして、欠けた集約を公開しない。
- 既定では計画どおり `ok` 分だけを集約する。`partial` も含める場合は
  `--include-partial` またはワークフロー入力で明示する。段階1の画面接続で
  partial を表示するかどうかは、集約実行時の判断事項として残る。
- 会社キーはファンドでは `fund_code`、それ以外では `edinet_code` を使う。
  ファンドを提出者単位で束ねると複数ファンドが混ざるためである。
  複数ファンド書類の表示名の取り方は未決のままである。

## 2. 変更範囲

- `.github/workflows/statements_campaign.yml`
  - `manifest` / `run` / `aggregate` の手動 dispatch。
  - run は提出月 JSON 配列を matrix とし、最大20並行、同一月は直列化。
  - arelle は既存ワークフローと同じ `arelle-release==2.47.5` 固定。
  - v1 索引は固定リビジョンから取得し SHA-256 を照合する。
- `pipeline/statements/generator.py`
  - 試作生成器の移植。固定パスを `configure(workspace, webcache,
    python_executable, pdf_index)` で設定可能にした。
  - CLI は `--workspace`、`--silver`、`--catalog` と doc_id を明示する形。
- `pipeline/statements/textblock.py`
  - テキストブロック解析器の移植。検証基準は変更していない。
- `pipeline/statements/extractors/`
  - 抽出器4本と、安全な zip 展開の共通処理。
- `pipeline/statements/campaign.py`
  - マニフェスト生成、月次生成、台帳・再開判定、HF 配置、集約。
- `tests/test_statements_campaign.py`
  - マニフェストの段階割り当て、再開判定、理由コード、月次生成、
    HF コミット集約、tar 取得、集約の欠落検出、生成器の主要経路。
- `docs/records/2026-12-12-p3-statements-campaign-work-record.md`
  - 本記録。

既存モジュールの変更はない。`requirements.txt` も変更していない。
arelle は既存ワークフローと同じく生成ワークフロー側で固定版を入れる。

## 3. テストと実測

### 3.1 追加テスト

```
~/workspace/goals/edinet/hidden_files/t3/venv/bin/python \
  -m unittest tests.test_statements_campaign -v
```

結果: 12件合格。

### 3.2 既存テストスイート

```
~/workspace/goals/edinet/hidden_files/t3/venv/bin/python \
  -m unittest discover -s tests -v
node --test workers/serving_api.test.mjs
```

結果: Python 399件合格（既存387件＋追加12件）、JS 14件合格。

### 3.3 実書類1件の生成確認

試作データの `S100ZJE8`（旭化学工業株式会社）を、移植後の生成器と
arelle venv で生成した。

- 結果: `status=ok`、理由コードなし、JSON 63,776バイト。
- 試作 JSON と比べ、`generated_at` を除いて完全一致した。
- ローカル実行時間は83.9秒だった。計画書の単価（平均10.4秒/件）は
  温状態の試作実測であり、今回のローカル1件とは条件が違う。
  ランナー上の単価は段階1の実 dispatch で測る必要がある。

### 3.4 マニフェストのローカル実測

v1 索引のローカル写しを使い、catalog 補完なしでマニフェストを作った。

- 全件: 90,594件
- XBRL あり: 87,302件
- XBRL なし: 3,292件
- 段階1: 4,790件（直近有報4,450件＋その訂正340件）
- 段階2: 49,713件
- 段階3: 36,091件
- 提出月: 2016-03 から 2026-11 まで129か月

HF v2 の実物では、`catalog/month=2026-12/ledger.jsonl` と
`silver/month=2026-12/silver.parquet` の実在を確認した。
catalog 補完後の最終件数は manifest 実行で確定する。

## 4. 未確認と確認方法

- GitHub Actions の matrix、concurrency、cache、artifact の実挙動は
  未確認。確認方法は、PR マージ後に `manifest` を1回 dispatch し、
  次に小さい提出月または `max_docs` 付きで `run` を dispatch すること。
- HF への `create_commit` 実アップロードは未確認。確認方法は同じ
  小規模 run で、書類 JSON・台帳・要約が1コミットで置かれることを
  HF 側のコミットとファイル一覧で照合すること。
- ksk-labs の同時実行上限は未確認。確認方法は段階1で複数月を
  dispatch し、同時実行数と待ち時間を Actions の実行記録で測ること。
- ランナー上の生成単価と最大月ジョブの所要時間は未確認。確認方法は
  段階1の月次ジョブで、台帳の `elapsed_sec` とジョブ時間を集計すること。
  350分に収まらない月が出た場合は、提出月をさらに分割する。
- v2 catalog 台帳による直近書類補完の完全性は未確認。確認方法は
  manifest 実行後に、v1 索引の最終提出日より後の書類が catalog 側から
  入っていることと、Silver 月次分・raw zip の実在を突き合わせること。
- 集約で partial を含めるかどうかは未決。確認方法は段階1生成後に
  partial の件数と理由コード内訳を見て、画面接続の集約条件を決めること。
  既定は計画どおり ok のみである。
- 会社ファイル最大サイズは未確認。確認方法は段階1集約後に
  `statements/company/` の最大ファイルサイズを測ること。
- ファンド集約単位の表示名、複数ファンド書類の表示名は未決。
  確認方法は段階3の前に、複数ファンド書類の実物で表示名候補を
  突き合わせること。今回の集約キーは `fund_code` である。
- 旧年度 PDF の個別リンクは未対応。確認方法は、v1 日次 tar 内の PDF を
  取り出す仕組みを別途作り、旧年度書類でリンク実在を照合すること。
- EDINET API 経路は今回使っていないため未実測のままである。
  確認方法は、必要になった時点で Actions 内の repo secret を使い、
  窓内書類で取得可否と429挙動を測ること。
- v1 の未認証取得の継続性は保証がない。取得できなくなった場合は、
  窓外分の入力経路を再検討する。

## 5. プッシュに必要な情報

- ブランチ名案: `p3-statements-campaign-stage1`
- コミット構成案:
  1. `feat(statements): 財務諸表JSON生成器と生成キャンペーンを追加`
     - `pipeline/statements/` 一式と
       `.github/workflows/statements_campaign.yml`
     - Executor: implementer
  2. `test(statements): 生成キャンペーンの回帰テストと作業記録を追加`
     - `tests/test_statements_campaign.py` と本記録
     - Executor: implementer
- PR 本文には必須3節「目的」「変更範囲」「完了条件」と
  フロー分岐、チケット参照が必要である。チケット番号はメインが
  段階1の受け皿を確認して入れる。
- マージ後は、まず `manifest`、次に小規模 `run`、その後に段階1の
  全月 dispatch という順で進める。小規模 run の台帳と HF 配置を
  照合してから全量へ広げる。

## 6. code-review 指摘への対応（2026-12-12）

レビュー報告書 `2026-12-12-p3-stage1-code-review.md` の must-fix 2件、
should-fix 12件、note 12件へ対応した。プッシュ・PR 作成・マージは
行っていない。

### 6.1 must-fix

- M-1: `pipeline/statements/textblock.py` を現行試作
  `p3-proto/textblock_parse.py` から再同期した。移植元ファイルの
  sha256 は
  `63f2278da8ac59db2142279f1d1db89a32728b902b0e98325194b4a5df837a08`
  で、リポジトリ側との差分は冒頭 docstring のモジュール名と参照先の
  2か所だけである。rowspan 繰り越し処理
  （`_grid_rows(with_origin=True)`、`_phys_from_grid`）を含む。
  生成器の版は `statements-generator-2` へ上げ、旧版で ok になった
  書類は再開判定で再生成対象になるようにした（S-10 と連動）。
- M-2: 集約の会社キー合流を、None でない値を優先する形へ直した。
  マニフェスト側を正とし、欠けた項目だけ書類 JSON で補う。
  書類 JSON の `fund_code` が None でもマニフェストの `fund_code` で
  集約されることを、ファンド2件のテストで確認した。

### 6.2 should-fix

- S-1: `read_jsonl(strict=True)` を追加し、マニフェストと catalog の
  読み込みを厳格化した。壊れた行は例外になる。台帳は従来どおり
  読み飛ばして再生成側へ倒す。提出月が取れない行は
  manifest-summary の `without_submit_month` と doc_id 先頭20件へ
  明示する。
- S-2: `_generate_one` の隔離範囲を configure・zip コピー・生成・
  出力書き込みまで広げ、失敗を `E_WORKSPACE` / `E_ZIP_COPY` /
  `E_OUTPUT_WRITE` 等の理由コードつき failed として返す。
- S-3: zip 取得フェーズの例外を隔離した。tar 取得・展開・個別取り出しの
  失敗は警告ログを出して v2 raw へフォールバックし、直接取得の失敗は
  `E_ZIP_ACQUIRE` の理由コードで台帳へ残る。ThreadPool の例外も
  書類単位で記録する。
- S-4: arelle webcache を pid ではなくワーカーのスロット番号
  （worker-0/1/2…）で分けるようにした。actions/cache のキーも
  提出月ごとに分け、restore-keys で前回分を復元して更新保存できる
  形にした。
- S-5: PDF 実在確認を `HfApi.list_repo_tree` へ変え、tree API の
  ページングを辿るようにした。失敗した提出日は標準エラーへ警告を
  出す。提出日ごとに最大31回の取得が20ジョブ並行で集中する点は
  未確認事項として残す。
- S-6: 書類ごとの作業ディレクトリは生成後に成否にかかわらず消し、
  取得した zip も記録後に消す。`zip_dir` 指定のローカル写しは消さない。
  直接取得は downloads から移動して写しを残さない。
- S-7: HF コミット頻度へ時間間隔の下限を入れた。run は最大20並行と
  約128件/時から `20 * 3600 / 128 = 562.5` 秒を切り上げて570秒、
  aggregate は単独実行として `3600 / 128 = 28.125` 秒を切り上げて
  30秒を既定にした。並行度を変える場合は同じ導出で
  `--checkpoint-min-interval-sec` を変える。checkpoint が間隔内の
  場合は生成を止めず次回へ繰り越し、最終 checkpoint だけ待つ。
- S-8: 集約を会社単位の逐次処理へ変えた。対象書類は1件ずつ検証して
  メタデータだけを保持し、会社ファイル書き出し時にその会社の書類だけを
  読み直す。全書類 JSON をメモリへ載せない。snapshot ダウンロード自体は
  全量分がディスクに残るため、段階2の集約前にディスクと所要時間を
  実測する必要がある。
- S-9: 繁忙月の再分割は、同一提出月を `months_json` に複数回入れて
  `max_docs`（目安1,700件）を付け、concurrency で直列化された
  ジョブが未完了分を順に処理する運用とする。最大月3,274件でも
  計画単価10.4秒/件・3プロセスで約3.2時間＋tar 転送であり350分に
  収まる見込みだが、これは計画単価による見積もりである。開始条件は、
  段階1の実 dispatch で月次ジョブの所要時間が300分を超える月が出た
  時点で、その月以降を `max_docs=1700` 分割へ切り替えること。
  並行分割は台帳ファイル競合のため行わない。
- S-10: 再開判定で、ok は生成器の版が現行と一致する場合だけ完了と
  する。生成器を直して版を上げれば旧版 ok は再生成される。
  `doc_ids` 明示時は完了判定と stage フィルタの両方を迂回する。
- S-11: workers=2 の ProcessPool 経路の run_month テストを追加した。
  checkpoint 途中発火、v2 raw フォールバック、リモート台帳統合、
  Silver 月次欠落は未検証のまま残し、確認方法は小規模 dispatch の
  台帳照合とする。
- S-12: `assign_stages` の docstring を実装へ合わせ、訂正の連鎖
  （親が訂正）を辿って段階1へ含めるようにした。府令020は段階2に
  入る。計画の「企業分010を先行」との関係では、020は企業分の残り
  として段階2で扱う。

### 6.3 note

- N-1: マニフェスト再生成で対象が縮む場合の歯止めは未実装。
  開始条件は manifest dispatch のたびに manifest-summary の件数を
  前回と照合する運用とし、件数が減った場合は run へ進まず原因を
  確認する。
- N-2: 集約はマニフェストに無い台帳書類を対象外とし、件数を
  index の `orphan_excluded` へ記録する形へ変えた。
- N-3: 会社ファイルと index は `generated_at` 以外が同じ既存ファイルを
  書き直さず、アップロード対象からも外す。
- N-4: index の書類項目へ生成日時（台帳の `processed_at`）を
  `generated_at` として追加した。
- N-5: workflow の v1 固定リビジョンと `campaign.V1_REVISION` の
  一致をテストで照合する。
- N-6: CLI の `--checkpoint-docs`、`--workers`、`--max-docs`、
  `--publish-chunk` に1以上の下限を入れた。
- N-7: 複数インスタンス用抽出の subprocess にも timeout 1200秒を
  入れた。
- N-8: safe_extract_zip は同名項目の上書きを例外にした。展開後
  サイズ上限は未実装であり、開始条件は段階1の実 dispatch で
  ランナーのディスク使用量が問題になった時点とする。入力は EDINET
  公式 zip である前提を記録する。
- N-9: tar 内の対象 zip は `zip/` 配下の項目だけに限定した。
- N-10: `doc_ids` 明示時は stage フィルタも迂回する形へそろえた。
- N-11: `hf_sync._with_retry` の私的関数 import は、既存モジュール
  無変更の制約下で維持する。公開名への昇格は、hf_sync を変更する
  次の PR の開始条件とする。
- N-12: Silver 入力の sha256 を月次要約と台帳行へ記録し、再開を
  またいだ入力変化を検出できるようにした。

### 6.4 検証

- 追加テストを含め `tests.test_statements_campaign` は24件合格。
  全スイートは Python 411件合格、JS 14件合格。
- 実書類 `S100ZJE8`（旭化学工業）を移植後の生成器で生成し、
  試作 JSON と `generated_at` を除いて完全一致した（status=ok）。
- rowspan を含む米国基準書類 `S10078D2`（クボタ、2016年提出）で、
  旧版 textblock では CF・SE が不合格だったものが現行版では全種別
  ok になり、生成結果は試作 JSON と `generated_at` を除いて
  完全一致した。

### 6.5 残る未確認と確認方法

- checkpoint 途中発火、v2 raw フォールバック、リモート台帳統合、
  Silver 月次欠落の実経路は未検証。確認方法はマージ後の小規模
  dispatch で台帳と HF 配置を照合すること。
- PDF 実在確認の未認証 API 集中（最大31回×20ジョブ）のレート制限
  影響は未確認。確認方法は段階1 dispatch 時の警告ログ集計。
- 集約 snapshot のディスク使用量と所要時間は段階2規模で未実測。
  確認方法は段階1集約後の実測を外挿し、段階2集約前に判断すること。
- 繁忙月の所要時間は計画単価による見積もりであり未実測。確認方法は
  段階1月次ジョブの `elapsed_sec` とジョブ時間の集計。

## 7. publish の冪等化（2026-12-12）

### 7.1 背景と仮説

マージ後の小規模 run（2026-11・段階1・10件）の実地確認で、生成と
HF 配置（書類 JSON・台帳・要約の1コミット）は成功したのに、ジョブが
配置直後に exit 1 で失敗した。HF 側のコミットは1件のみで、配置物は
揃っている。

整合する説明は仮説である: `create_commit` がサーバー側で成立した後に
接続が切れ、`_with_retry` の再試行が同一内容のコミットになって
「変更なし」として拒否され、その例外が伝播した。エラー本文はログ
経路の制約で未確認であり、実文言も未確認である。確認方法は、次回
run のジョブ成否と、失敗時に stderr へ残る
`statements commit: already published, no changes: ...` の記録である。

### 7.2 対応

- `pipeline/statements/campaign.py` の `publish_files` を冪等化した。
  `HfHubHTTPError` のうち、状態コードが 400 系で、本文
  （例外文字列と `server_message`）に変更なしの目印
  （`no files have been modified`、`no changes`、`not modified`、
  `no modifications`、`nothing to commit`）を含むものだけを
  配置済みとして成功にし、stderr へ記録する。それ以外のエラーは
  従来どおり伝播させる。状態コードと本文の両方を要求するのは、
  無関係な 400 や、本文が偶然一致する 5xx を握りつぶさないためである。
- 判定は `_is_no_changes_error` に切り出した。目印の一覧は実文言が
  未確認のため想定しうる言い回しの列挙であり、実文言が判明したら
  一覧を実物に合わせて絞る。

### 7.3 検証

- 偽 api のテスト4件を追加した（`PublishIdempotencyTest`）:
  接続系エラーの後に変更なし 400 が返ると成功になること、変更なし
  以外の 400 が伝播すること、変更なしの本文でも 5xx は伝播すること、
  通常成功が従来どおりであること。
- 全スイートは Python 415件合格（411件＋追加4件）、JS 14件合格。

## 8. textblock 再同期の確認・生成器版更新・失敗記録の確保（2026-12-12）

### 8.1 textblock 再同期の確認

米国基準全件適用（160件すべて ok）で試作側
`p3-proto/textblock_parse.py` が更新されたため、リポジトリ側
`pipeline/statements/textblock.py` の再同期を予定した。実物で
突き合わせた結果、差分は docstring 2か所のみで、解析の実体は
既に一致していた。試作側の最終更新は第6節の再同期より前であり、
米国基準全件で検証を通った解析器は既にリポジトリへ入っている。
`generate_json.py` 側も、米国基準作業側との差分は入力パスのみで
生成の実体は一致していた。したがって textblock.py 本体の変更は
行っていない。

生成器版は `statements-generator-3` へ上げた。米国基準160件の
検証を通った状態を版として区切り、既存の ok 書類は再生成対象に
なる（小規模 run 分のみで件数は小さい）。

回帰確認は、rowspan を含む米国基準書類 `S10078D2`（クボタ）と
試作6書類、JT（`S10077KB`）、ジョイフル（`S10074JN`）の計9件を
リポジトリ側生成器で再生成し、全件 status=ok で、試作 JSON と
`generated_at` を除いて完全一致した。

### 8.2 ジョブ失敗の原因は未特定

小規模 run は publish 冪等化（第7節）の後も、生成と HF 配置が
成功した直後に exit 1 で失敗した。冪等化の仮説では説明できて
おらず、原因は未特定である。エラー本文はログ経路の制約で
取得できていない。次の手は、失敗の実物を成果物で受け取る形に
変えたうえで再実行し、エラー本文を特定することである。

### 8.3 失敗記録の確保

- `campaign.main` で例外を捕捉し、トレースバックを作業
  ディレクトリの `failure.txt` へ書いてから再送出する。
  書き出し自体が失敗しても元の例外を隠さない。
- 記録には秘密を残さない。環境変数 `HF_TOKEN` の実値、
  `hf_` で始まるトークンの形、Authorization の値は伏せる。
- ワークフローの manifest / run / aggregate の3ジョブすべてで、
  stderr をログファイルへ残し（画面表示は従来どおり）、
  stderr ログと `failure.txt` を成果物へ含める。stdout の
  結果 JSON は従来どおり単独で残る。

### 8.4 検証

- 失敗記録のテスト3件を追加した（`FailureRecordTest`）:
  例外時に `failure.txt` が書かれて再送出されることと秘密が
  伏せられること、成功時に書かれないこと、ワークフローの
  3ジョブすべてが失敗証跡を成果物へ含めること。
- 全スイートは Python 418件合格（415件＋追加3件）、JS 14件合格。
- stderr の tee 形式は、失敗時の終了コードが保たれ、stderr が
  ファイルと画面の両方へ出て、結果 JSON が汚れないことを
  ローカルで実測した。

### 8.5 失敗記録の HF 配置（2026-12-12 追記）

成果物（artifact）は取得経路のリダイレクト制約で読めない場合が
あるため、`failure.txt` を成果物へ残すだけではエラー本文を
確認できない。確実に読める経路として、upload 有効時は失敗記録を
HF v2 の `statements/failure/` 配下へも配置する形へ広げた。

- ファイル名はコマンド・対象（run は提出月、他は `all`）・
  日時（UTC、マイクロ秒まで）で一意にし、並行ジョブどうしで
  衝突しない。内容は `failure.txt` と同じで、秘密の伏せ処理を
  適用済みのものである。
- 配置自体が失敗した場合は、その旨を stderr へ記録し、元の例外を
  隠さない（配置の失敗が元の例外を置き換えない）。
- テスト3件を追加した（upload 有効時に配置先と内容が正しいこと、
  upload 無効時に配置しないこと、配置失敗時に元の例外が伝播する
  こと）。全スイートは Python 421件合格（418件＋追加3件）、
  JS 14件合格。
- 次回 run で失敗した場合は、`statements/failure/` の記録から
  エラー本文を特定する。配置まで失敗した場合は、そのこと自体が
  配置経路の故障を示す証跡になる。

### 8.6 診断記録の配置経路の分離と成功マーカー（2026-12-12 追記）

第8.5節の失敗記録配置の後も、run / aggregate ジョブは生成・集約と
HF 配置（コミット成立を確認）が済んだ直後に exit 1 で失敗し続け、
失敗記録は一度も配置されなかった。実測の内訳は次のとおり。

- manifest ジョブは2回とも成功した（`publish_files` の
  create_commit で配置し、結果を印字して終了）。
- run は workers=1・1件でも同じ形で失敗した。並行処理は
  関係しない。
- aggregate も会社ファイルと索引のコミット成立後に失敗した。
  ローカルで配置なしの aggregate は正常終了する。

切り分けのため、診断記録の配置経路を分けた。

- 失敗記録の配置を `publish_files`（create_commit）から
  `HfApi.upload_file`（単一ファイル配置。日次パイプラインの
  `hf_sync.push_ledger` で実績のある経路）へ変更した。配置先は
  従来どおり `statements/failure/` 配下で、ファイル名も従来どおり
  コマンド・対象・日時で一意にする。配置失敗時に元の例外を
  隠さない性質は保つ。
- 成功マーカーを追加した。`main` でコマンドが正常に完了し
  upload 有効な場合、結果の印字の前に、コマンド・対象・完了日時を
  含む小さなテキストを upload_file で `statements/diag/` 配下へ
  配置する。マーカー配置の失敗はジョブを失敗させず、stderr へ
  記録するだけにする。

切り分けの判定は次のとおり。

- 失敗記録が配置されれば、例外本文から原因を特定できる。
- 成功マーカーが配置されてジョブが失敗すれば、`main` 終了後
  （シェル・tee・インタプリタ終了処理）の問題である。
- どちらも配置されなければ、配置経路自体の問題である。

テストは失敗記録の配置経路の確認（upload_file 経由で
`publish_files` を呼ばないこと）へ更新し、成功マーカーの
テスト3件（upload 有効時に配置先と内容が正しいこと、upload
無効時に配置しないこと、マーカー配置失敗が成功を妨げないこと）を
追加した。全スイートは Python 424件合格（421件＋追加3件）、
JS 14件合格。

### 8.7 ジョブ失敗の原因特定と修正（2026-12-12 追記）

第8.6節の診断記録で切り分けた結果、成功マーカーが
`statements/diag/` へ配置されたうえでジョブが失敗した。
`main` 自体は正常完了しており、失敗はその後（シェル・tee・
結果印字）にあることが確定した。

原因は tee の出力先である。run / aggregate ジョブは
`work/` ディレクトリを作らないまま
`tee work/statements-result-*.json` と stderr ログの tee を
起動していたため、tee が起動直後に失敗してパイプの読み手が
消え、`main` の最後の結果印字で BrokenPipeError となり
exit 1 になっていた。生成・集約と HF 配置はその前に済んで
いたため、「配置成立直後に失敗する」形に見えていた。
manifest ジョブは索引取得ステップで `mkdir -p work` が
あったため成功していた。失敗記録が配置されなかったのも、
例外が失敗記録の対象であるコマンド実行中ではなく、成功後の
結果印字で起きていたためである。

修正は次の2点である。

- ワークフローの manifest / run / aggregate の3ジョブ
  すべてで、tee を使うステップの前に `mkdir -p work` を
  入れ、stderr ログと結果 JSON の両方の出力先が存在する
  ことを保証した。
- `campaign main` の結果印字を `_print_result` へ分け、
  BrokenPipeError が起きてもコマンド自体が成功していれば
  exit 0 で終わる形にした。印字失敗は stderr へ記録する
  だけに留め、stderr の読み手も消えている場合の記録失敗も
  握りつぶす。終了時のフラッシュで再びエラーにならない
  よう stdout は /dev/null へ向け直す。結果印字は失敗記録
  の対象にしない（コマンド自体は成功しており、失敗として
  記録するのは実態と合わないため）。

テスト2件を追加した（結果印字で BrokenPipeError が起きても
終了コードが 0 で失敗記録を書かないこと、ワークフローの
3ジョブすべてで tee の前に `work/` を作ること）。
全スイートは Python 426件合格（424件＋追加2件）、
JS 14件合格。
