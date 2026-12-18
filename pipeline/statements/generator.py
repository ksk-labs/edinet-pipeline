"""工程3 財務諸表 JSON 生成器（書類単位）。

全社・全年度生成キャンペーンの生成器本体。入力の取得、台帳、配置は
pipeline.statements.campaign が担い、本モジュールは書類 zip と Silver 行と
書類メタから財務諸表 JSON を組み立てる。

手順:
1. 対象書類の zip を arelle (pre_tree.py、1回の読込) で読み、
   財務諸表ロール (BS/PL/CI/CF/SE、連結/個別) のツリー (順序・深さ・要素・
   日本語ラベル・抽象) を得る。対象ロールは日本基準 (jppfs) と IFRS
   (jpigp) の両方。ラベルは各書類自身の DTS から取る (辞書は使わない)。
   CI（包括利益計算書）は連結のみに存在し、BS/PL/CF と同じ手順で
   ツリー抽出して値を結合する。
   SE は資本内訳の軸 (ComponentsOfEquityAxis / ComponentsOfEquityIFRSAxis)
   配下の内訳項目を列（コンポーネント）とし、変動項目の LineItems 配下を
   行とする。
2. 値を Silver から結合する。結合キーは要素名+期間+次元で、
   連結は dimension=''、個別は '<接頭辞>_cor:NonConsolidatedMember'。
   SE では次元に資本の構成要素メンバーが付くため、Silver の dimension
   をメンバー集合に正規化して照合する（';' 結合の順序は不同）。
   SE の合計列（jppfs の NetAssetsMember、jpigp の EquityIFRSMember）は、
   軸の既定メンバーとして dimension なし（連結）／NonConsolidatedMember
   のみ（個別）の事実で表されるものとして扱う（明示の次元があれば
   そちらを優先）。
3. 書類メタは呼び出し側が catalog 形式で渡す。
4. 原典 PDF の URL は HF v2 の raw/edinet/<提出日>/pdf/<doc_id>.pdf とし、
   tree API で実在を確認できた場合のみ付ける。
5. CF の残高系（instant の事実）は、期末残高は期間の終了日、期首残高は
   期間の開始日の前日（前期末日）の instant で引く（終了日しか引かない
   フォールバックが期首残高に期末の値を入れる誤りの修正）。
6. 注記（財務諸表の内訳注記）: jpcrp の注記ロールのうち本体表に対応する
   5種（BS/PL/CF/SE/CI の「〜関係」ロール）と、IFRS の注記である
   jpigp のトピック別注記ロール（rol_Notes{トピック}
   {Consolidated}FinancialStatementsIFRS）を同じ抽出で得て、節単位に数値項目行の値を結合して、doc の notes に独立した
   節として保持する。注記は本体表の中ではなく注記セクションにあるため
   本体表へは付けず、トピックと本体表の対応付けも行わない（対応表の
   列挙が欠けの原因だった）。表示は注記節として源泉通りの位置に出す。
   jpcrp 側の節は TextBlock 見出し、jpigp 側は節見出しの TextBlock が
   無くロール自体が節であり、節見出しはロールの見出し要素
   （「注記事項－有形固定資産」等）を使う。対象パターンに合わない
   jpigp 注記ロールは、無音で欠けさせず NOTES_ROLE_UNSUPPORTED:
   <ロール名> の理由コードつき partial として記録する。値の結合期間は
   書類の当期・前期（PL、無ければ CI の期間）を使い、単一計算書型
   （PL が無く CI のみ）も同じ経路で入る。残高系は本体 CF と同じ
   instant の引き方をする。数値項目行を持たない節（本文テキストだけの
   注記）は構造化の対象外であり、注記の本文テキストそのものは
   テキスト層の範囲として取り込まない。セグメント情報・会計方針等の
   注記ロールと、有報の他セクション（株式・役員・従業員等）は
   財務諸表の内訳注記ではないため対象外（jpigp のセグメント情報は
   下記7の経路で扱う）。
7. セグメント情報: jpcrp のセグメント情報注記ロール
   (rol_NotesSegmentInformationEtc{Consolidated}FinancialStatements-NN) と
   IFRS の jpigp のセグメント情報注記ロール
   (rol_NotesSegmentInformation{Consolidated}FinancialStatementsIFRS-NN。
   軸・メンバーは jpcrp 共通で指標行が jpigp 要素になる)
   のうち、OperatingSegmentsAxis を持つ表（-02 セグメント表本体、
   -04 減損、-06 のれん等）を同じ抽出で得て、
   軸のメンバー階層（連結財務諸表計上額＞合計＞報告セグメント＞
   各報告セグメント、その他、調整額）を列、LineItems の指標行を行
   として、書類単位に segments へ格納する。セグメント名は提出者
   拡張メンバーの日本語ラベル（有報どおり）。年度でセグメント構成が
   変わる前提で、構成は書類ごとに保持し会社単位では固定しない。
   連結財務諸表計上額の列は軸の既定（次元なし／個別のみ）の事実で
   表される。単一セグメントの会社は表を作らず single_segment に
   記録する。恒等式（内部列の値＝子列の合計。合計＋調整額＝計上額
   を含む）は表示単位の丸め許容幅 0.5×単位×(構成件数+1) で検算し、
   結果を segment_verification に記録する。セグメント数値はタグ付け
   済み事実そのものであるため、検算の不一致（調整額列がタグ付け
   されていない様式等）は数値を差し止める理由にはせず、記録に残す。
   セグメント軸を持つ他セクションの事実（従業員数・設備投資の
   セグメント別内訳）はセグメント注記ではないため対象外。
   調整額列がタグ付けされておらず、合計と計上額の差が恒等式で
   説明できない書類については、セグメント注記内の差異調整表
   （DescriptionOfNatureAndAmountsOfDifferences...TextBlock）を
   決定的規則で解析し、指標ごとの調整内訳を取り込む。単位宣言が
   表の直前の段落や単位だけの別表に置かれる様式では、文書順に
   直近の単位宣言を継承し、見出しセル内の括弧単位
   （前連結会計年度（百万円）等）も読む。指標名の言い換えは列挙せず、
   セグメント表の全非抽象行を候補に値のアンカー照合で一意特定する。
   提出者が差異調整表自体を載せていない書類は、調整内訳を合成せず
   「提出者未開示」（reconciliation_undisclosed）として partial と
   区別して記録する。検証は
   報告セグメント計・連結計上額の表示値がタグ付け済みセグメント表の
   値と表示単位の範囲で一致すること（アンカー照合）と、
   セグメント計＋調整内訳の合計＝連結計上額の恒等式
   （許容幅 0.5×単位×(構成件数+1)）の両方を通す。通らない指標は
   取り込まず理由コードつきで記録し、数値は出さない。調整額列が
   タグ付けされている書類では解析を行わない（二重計上の防止）。
   取り込んだ調整内訳は source: segment_reconciliation_textblock
   として出所を区別して記録する。単一期間表で期間が見出しに無く
   テキストブロック要素の contextRef にだけある様式は、その期間を
   継承する。恒等式は期間ごとに判定し、合わない期間（源泉の算術
   不一致等）の数値だけを出さず理由コードを残し、合う期間は
   取り込む。印刷された連結計上額だけが誤りで、報告セグメント計の
   アンカー照合が成立し計算値がタグ付け連結計上額と従来の許容幅内
   で一致する期間は、連結計上額にタグ付け値を用いて内訳を取り込み、
   印刷値との差を検証記録に残す。検証の許容幅は変えない。

部分生成の扱い（無音の部分生成の禁止）:
- 生成後、書類の DTS に存在する諸表ロール（期待される表）と生成された
  statements を突き合わせ、欠けた表がある書類は status=partial として
  理由コードつきで台帳 (generation-ledger.jsonl) に記録する。
- 連結諸表がテキストブロックでしか提出されていない書類（米国基準、
  旧様式 IFRS）は、textblock.py でテキストブロック解析を試行する。
  検証（貸借一致・全小計のスタック検算・要約数値との照合・金額セルの
  厳格文法）を通った種別は source: textblock として出力する。通らな
  かった種別は TEXTBLOCK_VERIFY_FAILED:<種別>/consolidated:<検証名>
  （構造が決定的に特定できない場合は TEXTBLOCK_LAYOUT_UNSUPPORTED）
  の理由コードで partial として記録し、不合格の数値は出さない。
  テキストブロック要素自体が特定できない場合は従来どおり
  textblock_parse_pending:<種別>/consolidated で記録する。
- 米国基準・旧様式 IFRS の連結注記全体が1要素
  (NotesToConsolidatedFinancialStatements{USGAAP|IFRS}TextBlock) に
  入る書類は、notesblock.py で番号付き節へ切り、注記一般表を
  notes へ、セグメント表を segments へ構造化する。検算（厳格文法・
  恒等式・同名行アンカー・単位特定）を通らない表は数値を出さず
  SEGMENT_TEXTBLOCK_* / NOTES_TEXTBLOCK_* の理由コードで記録する。
  単一セグメント言及は single_segment へ、地域別・製品別表は注記
  一般表へ回す。タグ付けセグメント表・連結注記が既にある場合は
  重複させない。
- 書類単位の例外は隔離し、その書類を status=failed + 理由コードで
  台帳に残して残りの書類の生成を続ける。
- ファンド書類（府令030）: 諸表ロール・要素は企業分と同じ jppfs
  名前空間にあり、提出者拡張要素の接頭辞は fund_code（Gコード）。
  投資法人の投資主資本等変動計算書は SE と同じ手順で取り込む。
  複数インスタンス書類（ファミリーファンド等で複数の諸表セットを
  含む書類）は、実測では主インスタンスが本文のみで諸表を持たず、
  挿入インスタンスが各ファンドの諸表を持つ形だった。Silver は全
  セットの事実を同じ doc_id・要素・期間・次元で混在させ、値の帰属を
  区別できないため、複数インスタンス書類ではインスタンスごとに
  ツリーと事実を抽出し、インスタンス自身の事実で値を結合して
  instance の区別つきで取り込む。取り込めないセットがある場合は
  MULTI_INSTANCE_NOT_INCORPORATED の理由コードつき partial とする。
  単一インスタンス書類で同一キーに異なる値がある場合は競合として
  検出し、そのキーの値は結合しない（行順依存の選択をしない）。
  ただし manifest 外セットの混入等で、原典インスタンス自身の事実で
  一意に決まる競合キーはその値で結合する。
  競合が生成対象（諸表・注記・セグメント）で参照された場合だけ
  SILVER_VALUE_CONFLICT の理由コードつき partial とし、参照され
  ない競合（諸表外項目の訂正前後混在等）は silver_conflict_* に
  情報として記録する。
- 項目行（非抽象行）を持たないロール（見出しだけの連結ロール等）は
  作成されていない表として空表を出力せず、期待表からも外す。
  項目行はあるが値が無い表は EMPTY_STATEMENT として残す。諸表
  ロールも諸表事実も無い書類（表紙・役員等の訂正のみの訂正書類等）
  は no_statements_in_source として partial と区別し、諸表事実が
  あるのにロールが取れない形は NO_STATEMENTS として残す。
- 旧タクソノミ jpfr（非 iXBRL）のロール・要素は Silver の cte:／
  提出者拡張 asr: 接頭辞へ寄せて BS/PL/CF を読む。旧 SE ロール
  （ChangesInNetAssets）は抽出器が se_trees へ入れ、構成要素ごとの
  節を列へ転置して同じ形式で取り込む。

使い方: python -m pipeline.statements.generator --workspace DIR \
  --silver SILVER.parquet --catalog CATALOG.jsonl doc_id ...
対象書類の zip は <workspace>/zips/<doc_id>.zip に置く。arelle 抽出は
同じ Python 環境で subprocess 実行する（arelle-release が必要）。
"""
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import time
import traceback
import urllib.request
import zipfile
from datetime import date, datetime, timedelta, timezone

try:
    from . import notesblock as notesblock_parse
    from . import textblock as textblock_parse
    from .extractors.common import silver_element as _silver_element
    from .extractors.common import silver_member
except ImportError:  # スクリプトとして直接実行された場合
    import notesblock as notesblock_parse
    import textblock as textblock_parse
    from extractors.common import silver_element as _silver_element
    from extractors.common import silver_member

GENERATOR_VERSION = "statements-generator-33"
HF_DATASET = "Yoshi-Dai/financial-lakehouse-v2"
_PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))
EXTRACTOR_DIR = os.path.join(_PACKAGE_DIR, "extractors")
BASE = os.getcwd()
ARELLE_PY = sys.executable
WEBCACHE = os.path.join(BASE, "webcache")
_PDF_INDEX = None


def configure(workspace, webcache=None, python_executable=None,
              pdf_index=None):
    """書類ごとの作業場所と arelle の実行環境を設定する。

    workspace/zips/<doc_id>.zip を入力とし、抽出結果のキャッシュを
    workspace/work/ に置く。並行実行では書類ごとに workspace を分ける。
    pdf_index は {"YYYY/MM/DD": {"<doc_id>.pdf", ...}} 形式で渡すと、
    PDF 実在確認のネットワーク取得を行わない。None の場合は提出日ごとに
    HF tree API で確認する。
    """
    global BASE, ARELLE_PY, WEBCACHE, _PDF_INDEX
    BASE = os.path.abspath(workspace)
    WEBCACHE = os.path.abspath(webcache) if webcache else os.path.join(
        BASE, "webcache")
    ARELLE_PY = python_executable or sys.executable
    _PDF_INDEX = pdf_index
    os.makedirs(os.path.join(BASE, "zips"), exist_ok=True)
    os.makedirs(os.path.join(BASE, "work"), exist_ok=True)
    os.makedirs(WEBCACHE, exist_ok=True)
    return BASE
NONCONS_DIM = "jppfs_cor:NonConsolidatedMember"
# 諸表ロールの属するタクソノミ群（注記ロール等の jpcrp は対象外。
# 旧タクソノミ jpfr は非 iXBRL 形式の旧年度書類で使われる）
ROLE_FAMILIES = ("/role/jppfs/", "/role/jpigp/", "/jp/fr/gaap/role/")
OLD_ROLE_FAMILY = "/jp/fr/gaap/role/"


def silver_element(ns, local):
    """旧タクソノミ要素は Silver の cte:/asr: 接頭辞へ寄せる。"""
    if "/jp/fr/gaap/t/cte/" in ns:
        return f"cte:{local}"
    if "/jp/fr/gaap/" in ns:
        return f"asr:{local}"
    return _silver_element(ns, local)
# 個別（非連結）の次元メンバー。Silver では会計基準によらず常に
# jppfs 形式で格納される（実測）。
# SE の合計列は軸の既定メンバー（次元なしの事実）で表される
SE_DEFAULT_MEMBERS = {"jppfs_cor:NetAssetsMember", "jpigp_cor:EquityIFRSMember"}
# SE ツリーの目印要素（日本基準 / IFRS）
SE_AXIS_LOCALS = {"ComponentsOfEquityAxis", "ComponentsOfEquityIFRSAxis"}
SE_ITEMS_LOCALS = {"StatementOfChangesInEquityLineItems",
                   "StatementOfChangesInEquityIFRSLineItems",
                   # 投資法人（ファンド）の投資主資本等変動計算書
                   "StatementOfUnitholdersEquityLineItems",
                   # 社員資本等変動計算書（082000 等）
                   "StatementOfMembersEquityLineItems"}


def _load_json(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def is_consolidated_role(uri):
    """諸表ロールの連結／個別を判定する。

    連結ロールは名前に Consolidated を含む（rol_Consolidated〜、
    四半期の rol_QuarterlyConsolidatedStatementOfCashFlows-direct 等。
    直接法 CF の連結ロールも同じ形）。個別ロールは Consolidated を
    含まない（rol_StatementOfCashFlows-direct 等）。「rol_Consolidated」
    の部分一致では四半期連結を取りこぼすため、ロール名全体で見る。
    """
    name = uri.rsplit("/", 1)[-1]
    # 旧タクソノミの NonConsolidated〜 は個別（Consolidated を含む）
    return "Consolidated" in name and "NonConsolidated" not in name


def is_scaffold(local):
    return (
        local.endswith("Heading")
        or local.endswith("Table")
        or local.endswith("Axis")
        or local.endswith("Member")
        or local.endswith("LineItems")
    )


def dim_members(dim_str):
    """Silver の dimension 文字列をメンバー集合に正規化する。

    Silver の dimension はメンバーを ';' で結合した文字列で、結合順序は
    一定しない（例: 'A;B' と 'B;A' が同じ事実を指すことがある）。集合化して
    順序不同で照合する。'' は空集合。
    """
    if not dim_str:
        return frozenset()
    return frozenset(m.strip() for m in dim_str.split(";") if m.strip())


class _TrackedIndex(dict):
    """値索引。参照されたキーを記録し、Silver 競合キーが生成対象
    （諸表・注記・セグメント）で使われたかを判定する。"""

    def __init__(self):
        super().__init__()
        self.used = set()

    def get(self, key, default=None):
        self.used.add(key)
        return super().get(key, default)


def split_se_tree(rows_raw):
    """SE ツリーの平坦な行列を、列（内訳項目）と行（変動項目）に分ける。

    ツリーは StatementOfChangesInEquityTable の配下に
    ComponentsOfEquityAxis（列）と StatementOfChangesInEquityLineItems
    （行）を持つ。目印の行が見つからない場合は (None, None) を返す。
    戻り値: (components, line_items)
    components は {member, label_ja, depth} の列で、深さは軸からの相対値。
    line_items は行の生データ（ツリー順そのまま）。
    """
    axis_idx = None
    items_idx = None
    for i, r in enumerate(rows_raw):
        if r["local"] in SE_AXIS_LOCALS:
            axis_idx = i
        elif r["local"] in SE_ITEMS_LOCALS:
            items_idx = i
    if axis_idx is None or items_idx is None:
        return None, None
    axis_depth = rows_raw[axis_idx]["depth"]
    components = []
    for r in rows_raw[axis_idx + 1:]:
        if r["depth"] <= axis_depth:
            break
        components.append({
            "member": silver_element(r["ns"], r["local"]),
            "label_ja": r["label_ja"],
            "depth": r["depth"] - axis_depth,
        })
    items_depth = rows_raw[items_idx]["depth"]
    line_items = []
    for r in rows_raw[items_idx + 1:]:
        if r["depth"] <= items_depth:
            break
        line_items.append(r)
    return components, line_items


def load_catalog(path):
    byid = {}
    for line in open(path, encoding="utf-8"):
        r = json.loads(line)
        prev = byid.get(r["docID"])
        if prev is None or (prev.get("source") != "edinet_api" and r.get("source") == "edinet_api"):
            byid[r["docID"]] = r
    return byid


_pdf_cache = {}


def pdf_url_for(doc_id, submit_at):
    """提出日の pdf/ 一覧に実在すれば resolve URL を返す。"""
    if not submit_at:
        return None
    date = submit_at[:10].replace("-", "/")
    if _PDF_INDEX is not None:
        if f"{doc_id}.pdf" in _PDF_INDEX.get(date, set()):
            return (f"https://huggingface.co/datasets/{HF_DATASET}"
                    f"/resolve/main/raw/edinet/{date}/pdf/{doc_id}.pdf")
        return None
    if date not in _pdf_cache:
        url = f"https://huggingface.co/api/datasets/{HF_DATASET}/tree/main/raw/edinet/{date}/pdf"
        try:
            with urllib.request.urlopen(url) as fh:
                _pdf_cache[date] = {x["path"].split("/")[-1] for x in json.load(fh)}
        except Exception:
            _pdf_cache[date] = set()
    if f"{doc_id}.pdf" in _pdf_cache[date]:
        return f"https://huggingface.co/datasets/{HF_DATASET}/resolve/main/raw/edinet/{date}/pdf/{doc_id}.pdf"
    return None


def zip_instances(doc_id):
    """zip 内 PublicDoc のインスタンス一覧を manifest の順で返す。

    戻り値: [{"id": ..., "filename": ...}, ...]。先頭が主セット。
    複数インスタンス書類（ファミリーファンド等）では、主セット以外の
    諸表セットが FinancialInformationOfFundHeading 配下に挿入される。
    manifest が無い場合は PublicDoc の .xbrl ファイル一覧で代替する。
    zip 自体が無い場合は空リスト。
    """
    zip_path = os.path.join(BASE, "zips", f"{doc_id}.zip")
    if not os.path.exists(zip_path):
        return []
    try:
        with zipfile.ZipFile(zip_path) as z:
            names = z.namelist()
            manifest = [n for n in names
                        if n.endswith("manifest_PublicDoc.xml")]
            if manifest:
                x = z.read(manifest[0]).decode("utf-8", "replace")
                insts = [{"id": m.group(1), "filename": m.group(2)}
                         for m in re.finditer(
                             r'<instance[^>]*\bid="([^"]+)"[^>]*'
                             r'preferredFilename="([^"]+\.xbrl)"', x)]
                if insts:
                    return insts
            return [{"id": None, "filename": os.path.basename(n)}
                    for n in sorted(names)
                    if "/PublicDoc/" in n and n.endswith(".xbrl")]
    except Exception:
        return []


def _tree_cache_ok(out, doc_id):
    """ツリー抽出キャッシュが主インスタンスのものかを確認する。

    抽出器が追加セットを読んでいた時期のキャッシュ（複数インスタンス
    書類で主セット以外を読んだもの）を再利用しないため。instance を
    記録していない旧キャッシュは、単一インスタンス書類の場合のみ使う。
    """
    insts = zip_instances(doc_id)
    if not insts:
        return True
    try:
        cached = _load_json(out)
    except Exception:
        return False
    inst = cached.get("instance")
    if inst is None:
        return len(insts) <= 1
    return inst == insts[0]["filename"]


def _tree_error(tree):
    """抽出ツリーが DTS 不完全なら理由文字列を、正常なら None を返す。

    分類済みロールのツリーが空の形は、タクソノミ取得の一時失敗や
    壊れた webcache で arelle が例外なく返した不完全な読込である
    （2019-07 の NO_STATEMENTS 143件・E_EXCEPTION 1件・旧 SE の
    SE_SPLIT_FAILED 3件はいずれもこの形で、完全なタクソノミでは
    同じ書類が生成できることを実測した）。空ツリーを「作成されて
    いない表」として落とすと無音の欠けになるため、失敗にする。
    """
    if tree.get("error"):
        return str(tree["error"])
    for section in ("trees", "se_trees", "notes_trees",
                    "segment_trees"):
        for uri, tdata in (tree.get(section) or {}).items():
            if not tdata.get("rows"):
                return f"dts incomplete: empty tree {uri}"
    return None


def extract_tree(doc_id, instance=None):
    """arelle 抽出（pre_tree.py、1回の読込で全ツリー）。キャッシュが
    あれば再利用する。統合前の抽出器4本のキャッシュは
    extractor_version を持たないため再抽出する。instance を渡すと
    複数インスタンス書類のそのセットを読み、事実も含める。

    抽出が失敗したら、webcache を使わない別キャッシュで1回だけ
    再試行する。Actions のキャッシュはキー単位で不変であり、
    不完全なタクソノミ取得のまま保存されたキャッシュは再実行でも
    同じ空ツリーを返すため、同じキャッシュでの再試行では直らない。
    再試行用キャッシュはワーカーごとに共有し、タクソノミの再取得
    はワーカーあたり最初の失敗書類で済ませる。
    """
    suffix = "" if instance is None else "-" + re.sub(
        r"[^A-Za-z0-9_-]", "_", instance["id"])
    out = os.path.join(BASE, "work", f"tree-{doc_id}{suffix}.json")
    if os.path.exists(out):
        try:
            cached = _load_json(out)
        except Exception:
            cached = {}
        # 読込失敗（error）と DTS 不完全（空ツリー）のキャッシュは
        # 再利用しない。タクソノミ取得の一時失敗で空ツリーが固定
        # されると、諸表のある書類が NO_STATEMENTS として残る
        # （2021-04 の94件、2019-07 の143件）。
        if not _tree_error(cached) \
                and cached.get("extractor_version", 0) >= 5 and (
                cached.get("instance") == instance["filename"]
                if instance is not None
                else _tree_cache_ok(out, doc_id)):
            return out
    zip_path = os.path.join(BASE, "zips", f"{doc_id}.zip")
    if not os.path.exists(zip_path):
        raise FileNotFoundError(f"zip not found: {zip_path}")
    last_error = None
    for webcache in (WEBCACHE, WEBCACHE + "-retry"):
        os.makedirs(webcache, exist_ok=True)
        cmd = [ARELLE_PY, os.path.join(EXTRACTOR_DIR, "pre_tree.py"),
               zip_path, webcache, out]
        if instance is not None:
            cmd.append(instance["filename"])
        r = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=1200)
        print(f"  arelle: {r.stdout.strip()}")
        if r.returncode != 0:
            last_error = r.stderr[-500:]
            continue
        last_error = _tree_error(_load_json(out))
        if last_error is None:
            return out
    # 読込失敗は再試行可能な失敗にする（partial として確定
    # させない）。台帳の failed は次巡で再処理される。
    raise RuntimeError(
        f"arelle extraction failed for {doc_id}: {last_error}")


# 差異調整表（報告セグメント合計額と連結財務諸表計上額との差額及び
# 当該差額の主な内容）のテキストブロック要素（ローカル名）
SEG_RECON_LOCAL = ("DescriptionOfNatureAndAmountsOfDifferencesBetween"
                   "ReportableSegmentsTotalAndFinancialStatementsTextBlock")


def _unit_declaration(text):
    """文字列全体が単位宣言（（単位：百万円）等）なら円換算係数を返す。"""
    m = re.fullmatch(r"[（(]?\s*単位\s*[:：]?\s*([^\s）)]+)\s*[）)]?",
                     textblock_parse.norm(text or ""))
    if m and m.group(1) in textblock_parse.UNITS:
        return textblock_parse.UNITS[m.group(1)]
    return None


def _period_heading(text):
    """見出し段落が単一期間（前／当）の宣言なら期間番号を返す。"""
    t = textblock_parse.norm(text or "")
    if len(t) > 60:
        return None
    m = re.search(r"(前|当)(?:連結)?(?:会計年度|事業年度|会計期間|期末)", t)
    return {"当": 0, "前": 1}[m.group(1)] if m else None


def _table_rows(table):
    """表を文字列グリッドへ展開する。

    colspan/rowspan を展開し、セル内の複数 <p> は全セルで数が揃う行
    だけ複数行へ展開する（数が揃わない行は従来どおり平坦化し、
    解析側で不合格になる）。
    """
    grid, pending = [], {}
    for tr in table.iter("tr"):
        tds = [c for c in tr if c.tag in ("td", "th")]
        row, j, ti = [], 0, 0
        while ti < len(tds) or j in pending:
            if j in pending:
                lines, left = pending.pop(j)
                if left > 1:
                    pending[j] = (lines, left - 1)
                row.append(lines)
                j += 1
                continue
            if ti >= len(tds):
                break
            c = tds[ti]
            ti += 1
            ps = [textblock_parse.norm("".join(p.itertext()))
                  for p in c.iter("p")]
            lines = ps or [textblock_parse.norm("".join(c.itertext()))]
            try:
                colspan = max(1, int(c.get("colspan") or 1))
                rowspan = max(1, int(c.get("rowspan") or 1))
            except ValueError:
                colspan = rowspan = 1
            for _ in range(colspan):
                row.append(lines)
                if rowspan > 1:
                    pending[j] = (lines, rowspan - 1)
                j += 1
        if not any(any(lines) for lines in row):
            continue
        counts = {len(lines) for lines in row}
        if len(counts) == 1 and counts != {1}:
            n = counts.pop()
            grid.extend([lines[i] for lines in row] for i in range(n))
        else:
            grid.append([" ".join(lines) for lines in row])
    return grid


def load_segment_reconciliation(zip_path):
    """zip 内の PublicDoc iXBRL から差異調整表テキストブロックの表を集める。

    戻り値: (要素が見つかったか, [(表, 継承単位, 継承期間), ...])。表は
    行×セルの文字列リスト。単位宣言と単一期間の見出しは、表の直前の
    段落や単位だけの別表に置かれる様式があるため、文書順に辿って
    直近の宣言を各表へ継承させる（表内に単位行があればそちらが優先。
    単位が特定できない表は解析側で不合格になる）。
    """
    from lxml import etree
    tables = []
    found = False
    z = zipfile.ZipFile(zip_path)
    for name in z.namelist():
        if "/PublicDoc/" not in name or not name.endswith("_ixbrl.htm"):
            continue
        data = z.read(name)
        if b"DescriptionOfNatureAndAmountsOfDifferences" not in data:
            continue
        tree = etree.parse(io.BytesIO(data), etree.HTMLParser(encoding="utf-8"))
        for el in tree.iter():
            full = el.get("name") or ""
            if full.split(":")[-1] != SEG_RECON_LOCAL:
                continue
            found = True
            # 単一期間表で期間が見出しに無く、要素の contextRef
            # （CurrentYearDuration／Prior1YearDuration 等）にだけ
            # ある様式では、contextRef から期間を継承する。
            ctx = el.get("contextref") or el.get("contextRef") or ""
            ctx_period = 0 if ctx.startswith("CurrentYear") else \
                1 if ctx.startswith("Prior1Year") else None
            current = [None, ctx_period]  # 継承単位、継承期間

            def scan_text(text):
                # 単位宣言は見出し文の末尾に置かれる様式もあるため、
                # 全体の一致ではなく部分一致で拾う。見出し文は要素の
                # text や tail に置かれる場合がある。
                m = re.search(r"単位\s*[:：]?\s*([^\s）)]+)", text or "")
                if m and m.group(1) in textblock_parse.UNITS:
                    current[0] = textblock_parse.UNITS[m.group(1)]
                p = _period_heading(text)
                if p is not None:
                    current[1] = p

            def walk(node, in_table):
                if not in_table:
                    scan_text(node.text)
                for child in node:
                    if child.tag == "table" and not in_table:
                        rows = _table_rows(child)
                        nonempty = [r for r in rows if any(r)]
                        units = {_unit_declaration(c) for row in nonempty
                                 for c in row} - {None}
                        if len(nonempty) == 1 and len(units) == 1 \
                                and all(_unit_declaration(c) is not None
                                        or not c
                                        for c in nonempty[0]):
                            # 単位だけの表は後続の表への単位宣言
                            current[0] = units.pop()
                        elif nonempty:
                            # 表頭の項目名列に単一期間の見出しがある
                            # 表（その他の項目の前／当別表等）は、その
                            # 期間を当該表の期間とする。
                            head = {_period_heading(r[0])
                                    for r in rows[:2] if r} - {None}
                            tables.append((rows, current[0],
                                           head.pop() if len(head) == 1
                                           else current[1]))
                            # 単一期間の表の次に置かれる期間列の無い表
                            # （その他の項目等）は、その期間を引き継ぐ。
                            periods = {_period_heading(c)
                                       for row in rows[:2] for c in row}
                            periods.discard(None)
                            if len(periods) == 1:
                                current[1] = periods.pop()
                            elif len(periods) > 1:
                                current[1] = None
                        scan_text(child.tail)
                        continue
                    walk(child, in_table or child.tag == "table")
                    if not in_table:
                        scan_text(child.tail)

            walk(el, False)
    return found, tables


def parse_segment_reconciliation_table(raw, inherited_unit=None,
                                       inherited_period=None):
    """差異調整表1表を決定的規則で解釈し、指標ごとの一覧を返す。

    縦表（指標ごとの表。報告セグメント計・調整内訳・連結計上額の行と
    前／当の期間列、または見出し段落から継承した単一期間）と転置表
    （「その他の項目」。行が指標、列が報告セグメント計／その他／
    調整額／連結財務諸表計上額）の両方を読む。解釈できなければ空。戻り値は (指標一覧, 読めなかった表・行の件数)。
    金額セルは textblock_parse.parse_amount の厳格文法で読み、単位
    接尾辞（281,216百万円等）は単位として取る。解釈できないセルが
    ある縦表は全体を、転置表はその指標行だけを不合格にする（推測
    しない）。金額は円単位に換算して返す。期間は当期=0、前期=1。
    連結計上額の行はラベルではなく最終行の位置で判定する。
    """
    # 顧客との契約から生じる収益の分解表は差異調整表ではないため、
    # 読めない表として数えない（未開示判定を誤らせない）。
    flat = [re.sub(r"\s+", "", c) for row in raw for c in row]
    if any("顧客との契約から生じる収益" in c for c in flat) \
            and not any("計上額" in c for c in flat):
        return [], 0
    units = set()
    for row in raw:
        for c in row:
            m = re.search(r"単位\s*[:：]?\s*([^\s）)]+)", c)
            if m and m.group(1) in textblock_parse.UNITS:
                units.add(textblock_parse.UNITS[m.group(1)])
            # 見出しセル内の括弧表記（前連結会計年度（百万円）等）も単位。
            m = re.search(r"[（(](千円|百万円|億円|十億円|円)[）)]", c)
            if m:
                units.add(textblock_parse.UNITS[m.group(1)])
            # 金額セル内の単位接尾辞も単位。
            m = re.fullmatch(r"[△▲(（\-−－]?\s*[\d,，]+\s*"
                             r"(千円|百万円|億円|十億円|円)", c)
            if m:
                units.add(textblock_parse.UNITS[m.group(1)])
    if len(units) > 1:
        return [], 1
    unit = units.pop() if units else inherited_unit
    if unit is None:
        return [], 1

    def amount(cell):
        cell = re.sub(r"(千円|百万円|億円|十億円|円)$", "", cell.strip())
        # 金額なしのダッシュ字形「─」（U+2500）も金額なしとして読む
        if re.fullmatch(r"[─―—\-–‐－−]+", cell):
            return None
        # 桁区切りにピリオドを使う表記（4.378 等）も読む。恒等式と
        # アンカー照合が誤読を止める。
        if re.fullmatch(r"[△▲\-−－]?\d{1,3}(?:\.\d{3})+", cell):
            cell = cell.replace(".", "")
        v = textblock_parse.parse_amount(cell)
        return None if v is None else v * unit

    def is_footnote(row):
        # 表末尾の注記文行（（注）全社資産は…等）は金額行ではない
        return bool(row) and row[0].strip().startswith(("(注", "（注"))

    def period_of(cell):
        if "当" in cell and any(k in cell for k in ("年度", "期間", "期末")):
            return 0
        if "前" in cell and any(k in cell for k in ("年度", "期間", "期末")):
            return 1
        return None

    def period_cols(start):
        """start 行目から最大2行を縦に連結して期間列を判定する。

        期間見出しが「前連結」「会計年度」のように複数行へ割れる様式が
        あるため。戻り値: (列→期間, データ開始行)。
        """
        for n in (1, 2):
            if start + n > len(raw):
                break
            cp = {}
            for j in range(1, max(len(r) for r in raw[start:start + n])):
                cell = "".join(r[j] if j < len(r) else ""
                               for r in raw[start:start + n])
                if period_of(cell) is not None:
                    cp[j] = period_of(cell)
            if cp:
                return cp, start + n
        return {}, start

    # 転置表: 見出し行に報告セグメント計（「計」の無い表記もある）と
    # 連結計上額の列群がある。
    for i, row in enumerate(raw):
        keys = [textblock_parse.label_key(c) for c in row]
        if not any("報告セグメント" in k for k in keys[1:]) \
                or not any("計上額" in k for k in keys[1:]):
            continue
        # 列群の役割: base（報告セグメント計）/ cons（連結計上額）/
        # それ以外は調整内訳（その他・調整額等）。
        roles = []
        for c, k in zip(row, keys):
            if "報告セグメント" in k:
                roles.append("base")
            elif "計上額" in k:
                roles.append("cons")
            else:
                roles.append(c)
        # 期間行（見出し直下）か、継承した単一期間か。
        col_period, start = period_cols(i + 1)
        if not col_period:
            if inherited_period is None:
                return [], 1
            col_period = {j: inherited_period for j in range(1, len(row))}
        out, skipped = [], 0
        body_rows = raw[start:]
        for ri, row in enumerate(body_rows):
            if not row or not row[0] or is_footnote(row) or all(
                    _unit_declaration(c) is not None or not c
                    for c in row):
                continue  # 単位行・注記文行
            # 括弧つき指標行は内訳の表示であり、金額セルの括弧も
            # 負数ではなく内訳の印である。括弧を外して読む。直下に
            # 括弧付き内訳行が続く行の括弧付き金額も内訳金額として
            # 括弧を外す。
            label = row[0].strip()
            breakdown = len(label) >= 2 and label[0] in "（(" \
                and label[-1] in "）)"
            if breakdown:
                label = label[1:-1]
            else:
                nxt = next((r for r in body_rows[ri + 1:]
                            if r and r[0] and not is_footnote(r)), None)
                if nxt is not None:
                    nl = nxt[0].strip()
                    breakdown = len(nl) >= 2 and nl[0] in "（(" \
                        and nl[-1] in "）)"
            vals = {}
            try:
                for j, pi in col_period.items():
                    if j >= len(row):
                        raise ValueError("列不足")
                    cell = row[j].strip()
                    if breakdown and len(cell) >= 2 \
                            and cell[0] in "（(" and cell[-1] in "）)":
                        cell = cell[1:-1]
                    vals.setdefault(roles[j], {})[pi] = amount(cell)
            except ValueError:
                skipped += 1
                continue
            if "base" not in vals or "cons" not in vals:
                skipped += 1
                continue
            if all(v is None for d in vals.values() for v in d.values()):
                continue  # 金額の無い見出しの繰り返し行
            items = [{"label_ja": lab, "values": v}
                     for lab, v in vals.items()
                     if lab not in ("base", "cons")]
            out.append({"metric_label": label, "unit_yen": unit,
                        "segment_total": vals["base"],
                        "consolidated": vals["cons"], "items": items})
        return out, skipped

    # 縦表: 見出し行（指標名＋前／当の期間列）か、単一期間の見出し行。
    # 指標名のセルが空の様式もある（指標は最終行のラベルで分かる）。
    header_idx, col_period, data_start = None, {}, None
    for i, row in enumerate(raw):
        if not row:
            continue
        cp, nxt = period_cols(i)
        # 見出し行自体に期間列がある形と、次行が期間行の形の両方。
        # period_cols は i 行目から見るため、見出し行の期間列も拾う。
        if cp:
            header_idx, col_period, data_start = i, cp, nxt
            break
    if header_idx is None and inherited_period is not None:
        # 単一期間表: 金額列は位置ではなく「データ行がすべて金額
        # 文法で読める列」として同定する（項目名列が重複し金額列が
        # 3列目にある様式等）。候補が一意でなければ読まない。
        def parses(cell):
            try:
                return amount(cell)
            except ValueError:
                return False

        for i, row in enumerate(raw):
            if not row or not row[0] or "報告セグメント" in row[0]:
                continue
            data_rows = [r for r in raw[i + 1:]
                         if r and r[0] and not is_footnote(r)]
            if len(data_rows) < 2:
                continue
            cols = []
            for j in range(1, max(len(r) for r in data_rows)):
                cells = [r[j] if j < len(r) else "" for r in data_rows]
                vals = [parses(c) for c in cells]
                if all(v is not False for v in vals) \
                        and sum(v is not None for v in vals) >= 2 \
                        and parses(row[j] if j < len(row) else "") \
                        in (None, False):
                    cols.append(j)
            if len(cols) == 1:
                header_idx, data_start = i, i + 1
                col_period = {cols[0]: inherited_period}
                break
    if header_idx is None:
        return [], 1
    data = []
    for row in raw[data_start:]:
        if not row or not row[0] or is_footnote(row):
            continue
        try:
            vals = {pi: amount(row[j] if j < len(row) else "")
                    for j, pi in col_period.items()}
        except ValueError:
            # 報告セグメント計と調整内訳が1つの物理行に合体し、金額
            # セルに2値が入る様式は、項目名が「報告セグメント計＋
            # 残り」で期間列がすべて2値の場合に限り2行に分けて読む
            # （anchor 照合と恒等式で検証する）。
            label = row[0].strip()
            if not label.startswith("報告セグメント計") \
                    or not label[len("報告セグメント計"):].strip():
                return [], 1
            try:
                pairs = {}
                for j, pi in col_period.items():
                    toks = (row[j] if j < len(row) else "").split()
                    if len(toks) != 2:
                        raise ValueError("2値でない")
                    pairs[pi] = (amount(toks[0]), amount(toks[1]))
            except ValueError:
                return [], 1
            data.append(("報告セグメント計",
                         {pi: v[0] for pi, v in pairs.items()}))
            data.append((label[len("報告セグメント計"):].strip(),
                         {pi: v[1] for pi, v in pairs.items()}))
            continue
        data.append((row[0], vals))
    # 金額の無い先頭行は指標名の小見出し（その他の項目の内訳等）。
    metric_label = raw[header_idx][0]
    if data and all(v is None for v in data[0][1].values()):
        metric_label = data[0][0]
        data = data[1:]
    if len(data) < 2:
        return [], 1
    first_key = textblock_parse.label_key(data[0][0])
    if not (("セグメント" in first_key and "計" in first_key)
            or first_key == "合計"
            or (first_key.startswith("セグメント")
                and ("利益" in first_key or "損益" in first_key))):
        return [], 1
    items = [{"label_ja": lab, "values": vals} for lab, vals in data[1:-1]]
    return [{"metric_label": metric_label or data[-1][0],
             "unit_yen": unit,
             "segment_total": data[0][1], "consolidated": data[-1][1],
             "items": items}], 0


def expected_kind_from_uri(uri):
    """リンクロール URI から諸表の種別を判定する（期待される表の算出用）。

    抽出器の分類より広く取り、分類漏れそのものを検出できる
    ようにする。注記ロールや対象外のロールは None を返す。
    """
    if not any(f in uri for f in ROLE_FAMILIES) or "Notes" in uri:
        return None
    if "StatementOfChangesInEquity" in uri \
            or "StatementOfUnitholdersEquity" in uri \
            or "StatementOfMembersEquity" in uri \
            or "ChangesInNetAssets" in uri:  # 旧タクソノミの SE
        return "SE"
    if "BalanceSheet" in uri or "FinancialPosition" in uri:
        return "BS"
    if "CashFlows" in uri:
        return "CF"
    if "ComprehensiveIncome" in uri and "ProfitOrLoss" not in uri:
        return "CI"
    if "StatementOfIncome" in uri or "StatementsOfIncome" in uri \
            or "ProfitOrLoss" in uri:
        return "PL"
    return None


def instance_sidx(tree):
    """インスタンス自身の事実から Silver と同じキー形式の索引を作る。

    複数インスタンス書類では Silver が全セットの事実を混在させ値の
    帰属を区別できないため、値はインスタンスの事実から直接結合する。
    次元はメンバー名だけが分かるため、標準メンバーは jppfs_cor 形に
    寄せる（BS/PL/CF/CI の結合で使うのは次元なしと
    NonConsolidatedMember のみ。多次元の事実は結合対象にならない）。
    同一キーに異なる値がある場合は競合として結合しない。
    """
    sidx = {}
    conflict = set()
    for f in tree.get("facts", []):
        el = silver_element(f["ns"], f["local"])
        members = []
        for d in f.get("dims", []):
            member = d.split("=", 1)[-1]
            members.append(f"jppfs_cor:{member}")
        dim = ";".join(sorted(members))
        try:
            value = float(f["value"])
        except (TypeError, ValueError):
            continue
        k = (el, f["start"], f["end"], dim)
        if k in sidx and sidx[k] != value:
            conflict.add(k)
        else:
            sidx[k] = value
    for k in conflict:
        del sidx[k]
    return sidx


def _instance_fact_values(zip_path, filename):
    """原典インスタンス自身の数値事実を Silver と同じキー形式で返す。

    manifest 外セットの混入等で Silver に同一キーの異なる値が競合
    する場合に、帰属を原典で確定できるかを見るために使う。戻り値は
    {(要素, 開始, 終了, 次元メンバー集合): {値, ...}}。同一キーに
    JPY の事実がある場合は JPY の値だけを残す（Silver 側の二通貨
    優先と同じ）。読めない場合は空 dict（競合は解消しない）。
    """
    import xml.etree.ElementTree as ET

    try:
        with zipfile.ZipFile(zip_path) as z:
            name = next((n for n in z.namelist()
                         if n == filename
                         or n.endswith("/" + filename)), None)
            if name is None:
                return {}
            data = z.read(name)
    except Exception:
        return {}
    prefixes = {}
    try:
        for _event, (prefix, uri) in ET.iterparse(
                io.BytesIO(data), events=("start-ns",)):
            prefixes.setdefault(prefix, uri)
        root = ET.fromstring(data)
    except Exception:
        return {}

    def local(tag):
        return tag.rsplit("}", 1)[-1]

    def member_form(qname):
        prefix, _, loc = (qname or "").partition(":")
        ns = prefixes.get(prefix)
        return silver_member(ns, loc) if ns and loc else qname

    contexts = {}
    units = {}
    for el in root.iter():
        if local(el.tag) == "context" and el.get("id"):
            period = {}
            members = []
            for node in el.iter():
                name = local(node.tag)
                if name in ("instant", "startDate", "endDate") \
                        and node.text:
                    period[name] = node.text.strip()[:10]
                elif name == "explicitMember" and node.text:
                    members.append(member_form(node.text.strip()))
                elif name == "typedMember":
                    members.append(f"typed:{local(node.tag)}")
            if "instant" in period:
                start = end = period["instant"]
            elif "startDate" in period and "endDate" in period:
                start, end = period["startDate"], period["endDate"]
            else:
                continue
            contexts[el.get("id")] = (start, end, frozenset(members))
        elif local(el.tag) == "unit" and el.get("id"):
            measure = next((node.text.strip() for node in el.iter()
                            if local(node.tag) == "measure" and node.text),
                           "")
            units[el.get("id")] = measure
    by_key = {}
    for el in root.iter():
        ctx_ref = el.get("contextRef")
        if not ctx_ref or ctx_ref not in contexts or not el.text:
            continue
        if el.get("{http://www.w3.org/2001/XMLSchema-instance}nil") \
                in ("true", "1"):
            continue
        try:
            value = float(el.text.strip())
        except ValueError:
            continue
        ns = el.tag[1:].split("}", 1)[0] if el.tag.startswith("{") else ""
        start, end, members = contexts[ctx_ref]
        key = (silver_element(ns, local(el.tag)), start, end, members)
        measure = units.get(el.get("unitRef"), "")
        by_key.setdefault(key, {}).setdefault(measure, set()).add(value)
    out = {}
    for key, by_measure in by_key.items():
        jpy = [vals for measure, vals in by_measure.items()
               if measure.startswith("iso4217:JPY")]
        out[key] = set().union(*jpy) if jpy else \
            set().union(*by_measure.values())
    return out


def _instance_nil_elements(zip_path, filename):
    """原典インスタンスで nil（値なし）と明示された要素の集合。

    注記の数値行の事実が全て nil の書類は、源泉に値が無い形であり
    結合の欠けではない。Silver は nil の事実を持たないため、原典で
    確認する。読めない場合は空集合（従来どおり NOTES_EMPTY）。
    """
    import xml.etree.ElementTree as ET

    try:
        with zipfile.ZipFile(zip_path) as z:
            name = next((n for n in z.namelist()
                         if n == filename
                         or n.endswith("/" + filename)), None)
            if name is None:
                return set()
            data = z.read(name)
        root = ET.fromstring(data)
    except Exception:
        return set()
    out, valued = set(), set()
    for el in root.iter():
        if not el.tag.startswith("{"):
            continue
        ns, local = el.tag[1:].split("}", 1)
        if el.get("{http://www.w3.org/2001/XMLSchema-instance}nil") \
                in ("true", "1"):
            out.add(silver_element(ns, local))
        elif el.text and el.text.strip():
            valued.add(silver_element(ns, local))
    # 値つきでも現れる要素は nil のみとは言えない（Silver 側の
    # 欠けを源泉側と誤認しない）
    return out - valued


def _build_jpfr_se(uri, tdata, sidx):
    """旧タクソノミ jpfr の SE を通常の SE 形式へ組み立てる。

    jpfr の SE は軸を持たず、構成要素ごとの節（資本金・資本剰余金
    合計・純資産合計等）の下に前期末残高・当期変動額の内訳・当期末
    残高が並び、セルごとに要素が分かれる。節見出しを列（コンポー
    ネント）、変動項目ラベルを行として転置し、値は Silver の
    cte:/asr: 事実（次元なし）から結合する。組み立てられなければ
    None を返す。
    """
    rows_raw = tdata["rows"]
    blocks = []  # (見出し行, 残高要素, [(変動ラベル, 要素), ...])
    for i, r in enumerate(rows_raw):
        if not r["abstract"]:
            continue
        children = []
        for q in rows_raw[i + 1:]:
            if q["depth"] <= r["depth"]:
                break
            children.append(q)
        direct = [q for q in children if q["depth"] == r["depth"] + 1]
        opening = next((q for q in direct if not q["abstract"]
                        and q["label_ja"] in ("前期末残高", "当期首残高")),
                       None)
        closing = next((q for q in direct if not q["abstract"]
                        and q["label_ja"] == "当期末残高"), None)
        if opening is None or closing is None:
            continue
        movements = [(q["label_ja"], silver_element(q["ns"], q["local"]))
                     for q in children
                     if not q["abstract"]
                     and q["label_ja"] not in ("前期末残高", "当期首残高",
                                               "当期末残高")]
        blocks.append((r, silver_element(opening["ns"],
                                         opening["local"]), movements))
    if not blocks:
        return None
    move_els = {el for _r, _b, moves in blocks for _lab, el in moves}
    keys = sorted({(s, en) for (e, s, en, d) in sidx
                   if e in move_els and d == "" and s != en},
                  key=lambda p: (p[1], p[0]), reverse=True)[:2]
    if not keys:
        return None
    labels = []
    for _r, _b, moves in blocks:
        for lab, _el in moves:
            if lab not in labels and lab != "当期変動額合計":
                labels.append(lab)
    row_labels = ["前期末残高"] + labels
    if any(lab == "当期変動額合計"
           for _r, _b, moves in blocks for lab, _el in moves):
        row_labels.append("当期変動額合計")
    row_labels.append("当期末残高")
    rows = []
    filled = 0
    for lab in row_labels:
        values = []
        for (s, en) in keys:
            opening = (date.fromisoformat(s)
                       - timedelta(days=1)).isoformat()
            per_comp = []
            for _r, balance_el, moves in blocks:
                if lab == "前期末残高":
                    v = sidx.get((balance_el, opening, opening, ""))
                elif lab == "当期末残高":
                    v = sidx.get((balance_el, en, en, ""))
                else:
                    el = next((e for l, e in moves if l == lab), None)
                    v = sidx.get((el, s, en, "")) if el else None
                per_comp.append(v)
                if v is not None:
                    filled += 1
            values.append(per_comp)
        rows.append({"depth": 1, "label_ja": lab, "element": None,
                     "abstract": False, "scaffold": False,
                     "values": values})
    return {
        "kind": "SE",
        "basis": "consolidated" if is_consolidated_role(uri)
        else "non_consolidated",
        "role": uri, "method": None,
        "periods": [{"type": "duration", "start": s, "end": en,
                     "label": ["当期", "前期"][i]}
                    for i, (s, en) in enumerate(keys)],
        "components": [{"member": None, "label_ja": r["label_ja"],
                        "depth": r["depth"]} for r, _b, _m in blocks],
        "rows": rows, "_filled": filled,
    }


def build_statements(tree, sidx, instance=None):
    """BS/PL/CF/CI の諸表をツリーと値索引から組み立てる。"""
    statements = []
    for key, tdata in sorted(tree["trees"].items()):
        kind, uri = key.split(":", 1)
        if not any(f in uri for f in ROLE_FAMILIES) or "Notes" in uri \
                or kind not in ("BS", "PL", "CF", "CI"):
            continue  # 注記ロール (jpcrp) は対象外
        basis = "consolidated" if is_consolidated_role(uri) else "non_consolidated"
        # 旧タクソノミは連結個別の次元を持たず、事実は次元なしで入る
        dim = "" if basis == "consolidated" \
            or OLD_ROLE_FAMILY in uri else NONCONS_DIM
        method = None
        if kind == "CF":
            if uri.lower().endswith("indirect"):
                method = "indirect"
            elif uri.lower().endswith("direct"):
                method = "direct"
        rows_raw = tdata["rows"]
        if not any(not r["abstract"] for r in rows_raw):
            # 項目行の無いロール（見出しだけ）は諸表が作成されて
            # いない形であり、空表を出力せず期待表からも外す。
            tree.setdefault("_not_created_roles", []).append(uri)
            continue
        # 期間の決定: 明細行の要素について、この次元で存在する期間を集める
        period_keys = set()
        for r in rows_raw:
            if r["abstract"]:
                continue
            el = silver_element(r["ns"], r["local"])
            for (e, s, en, d) in sidx:
                if e == el and d == dim:
                    period_keys.add((s, en))
        if kind == "BS":
            keys = sorted({en for (s, en) in period_keys if s == en}, reverse=True)[:2]
            periods = [{"type": "instant", "end": en,
                        "label": ["当期末", "前期末"][i]} for i, en in enumerate(keys)]
            lookup = [(en, en) for en in keys]
        else:
            keys = sorted({(s, en) for (s, en) in period_keys if s != en},
                          key=lambda p: (p[1], p[0]), reverse=True)[:2]
            periods = [{"type": "duration", "start": s, "end": en,
                        "label": ["当期", "前期"][i]} for i, (s, en) in enumerate(keys)]
            lookup = list(keys)
        rows = []
        filled = 0
        for r in rows_raw:
            el = None if r["abstract"] else silver_element(r["ns"], r["local"])
            values = []
            for (s, en) in lookup:
                v = sidx.get((el, s, en, dim)) if el else None
                if v is None and el and kind in ("CF", "PL", "CI"):
                    # 残高系は instant の事実。期末残高は期間の終了日、
                    # 期首残高は期間の開始日の前日（前期末日）で引く。
                    # 終了日しか引かないと期首残高に期末の値が入る誤りになる。
                    # PL 内の残高系行（ファンドの期首・期末剰余金、
                    # 投資法人の前期繰越利益・当期未処分利益）も同じ。
                    label = r["label_ja"] or ""
                    opening = (date.fromisoformat(s) - timedelta(days=1)).isoformat()
                    if "期首" in label or "前期繰越" in label:
                        v = sidx.get((el, opening, opening, dim))
                        if v is None:
                            # 期首残高を期間終了日の instant でタグ付け
                            # する書類がある（実測）。開始日前日に無い
                            # 場合だけ終了日で引く。
                            v = sidx.get((el, en, en, dim))
                    else:
                        v = sidx.get((el, en, en, dim))
                        if v is None:
                            v = sidx.get((el, opening, opening, dim))
                values.append(v)
                if v is not None:
                    filled += 1
            rows.append({
                "depth": r["depth"],
                "label_ja": r["label_ja"],
                "element": el,
                "abstract": bool(r["abstract"]),
                "scaffold": is_scaffold(r["local"]),
                "values": values,
            })
        stmt = {
            "kind": kind, "basis": basis, "role": uri, "method": method,
            "periods": periods, "rows": rows,
            "_filled": filled,
        }
        if instance is not None:
            stmt["instance"] = instance["id"]
            stmt["instance_filename"] = instance["filename"]
        statements.append(stmt)
    return statements


def build(doc_id, catalog, silver_rows):
    meta = catalog[doc_id]
    # 二通貨タグ付け（USD/JPY 等）では JPY を正とする。同一キーに JPY の
    # 事実がある場合、そのキーの他通貨の事実は結合対象から外す
    # （通貨違いを値の競合として全表空にしない）。
    def _key(r):
        return (r["element"], r["context_start"], r["context_end"],
                r["dimension"])
    jpy_keys = {_key(r) for r in silver_rows
                if (r.get("unit") or "").startswith("iso4217:JPY")}
    if jpy_keys:
        silver_rows = [r for r in silver_rows
                       if (r.get("unit") or "").startswith("iso4217:JPY")
                       or _key(r) not in jpy_keys]
    tree = _load_json(extract_tree(doc_id))
    problems = []  # 部分生成の理由コード
    # 複数インスタンス書類（ファミリーファンド等）: 実測では主
    # インスタンスが本文のみで諸表を持たず、挿入インスタンスが各
    # ファンドの諸表を持つ。Silver は全セットの事実を同じ doc_id で
    # 混在させ値の帰属を区別できないため、セットごとにツリーと事実を
    # 抽出し、インスタンス自身の事実で値を結合して取り込む。
    instances = zip_instances(doc_id)
    multi_instance = len(instances) > 1
    instance_results = []  # セットごとの取り込み結果（doc へ記録）
    all_linkroles = []     # 期待表判定用（全セットのロールの和集合）
    not_created_roles = set()  # 項目行の無い（作成されていない）ロール
    # Silver 索引: (element, start, end, dimension) -> value。
    # 同一キーに異なる値がある場合は競合（複数インスタンス混在等）と
    # して検出し、そのキーは結合しない（Silver の行順で最後の値を
    # 採る無音の選択をしない）。
    sidx = _TrackedIndex()
    conflict_keys = set()
    for r in silver_rows:
        k = (r["element"], r["context_start"], r["context_end"],
             r["dimension"])
        if k in sidx and sidx[k] != r["value"]:
            conflict_keys.add(k)
        else:
            sidx[k] = r["value"]
    for k in conflict_keys:
        # 値は出さないがキーは残す（期間発見と使用判定のため）。
        sidx[k] = None
    # 正規化索引: dimension をメンバー集合化したもの（SE 用。';' 結合の順序不同）。
    # 競合キーはこちらでも結合しない。次元の結合順序だけが違う行どうしの
    # 競合（生キーでは競合にならないもの）も検出する。
    sidx_norm = _TrackedIndex()
    norm_conflict_keys = set()
    for r in silver_rows:
        k = (r["element"], r["context_start"], r["context_end"],
             dim_members(r["dimension"]))
        if k in sidx_norm and sidx_norm[k] != r["value"]:
            norm_conflict_keys.add(k)
        else:
            sidx_norm[k] = r["value"]
    for k in norm_conflict_keys:
        sidx_norm[k] = None
    if (conflict_keys or norm_conflict_keys) and not multi_instance \
            and instances:
        # manifest 外セットの混入等による Silver 競合は、原典
        # インスタンス自身の事実で一意に決まる場合に限りその値で
        # 結合する。決まらなければ競合として理由記録する
        # （行順依存の選択はしない）。
        inst_values = _instance_fact_values(
            os.path.join(BASE, "zips", f"{doc_id}.zip"),
            instances[0]["filename"])
        for k in list(conflict_keys):
            vals = inst_values.get(
                (k[0], k[1], k[2], dim_members(k[3])))
            if vals is not None and len(vals) == 1:
                sidx[k] = next(iter(vals))
                conflict_keys.discard(k)
        for k in list(norm_conflict_keys):
            vals = inst_values.get(k)
            if vals is not None and len(vals) == 1:
                sidx_norm[k] = next(iter(vals))
                norm_conflict_keys.discard(k)
    # 競合は生成対象で参照された場合だけ partial とし、使われない
    # 競合（諸表外項目の訂正前後混在等）は情報として記録する。
    # 判定は生成後の参照キーとの突合で行う（後段）。複数
    # インスタンス書類の競合は Silver の混在によるもので、値は
    # インスタンスの事実から結合するため生成の欠けではない。

    if multi_instance:
        statements = []
        for inst in instances:
            itree = _load_json(extract_tree(doc_id, inst))
            all_linkroles.extend(itree.get("linkroles", []))
            stmts = build_statements(itree, instance_sidx(itree),
                                     instance=inst)
            not_created_roles.update(itree.get("_not_created_roles", []))
            has_statement_role = any(
                key.split(":", 1)[0] in ("BS", "PL", "CF", "CI")
                and "Notes" not in key
                and key.split(":", 1)[1] not in not_created_roles
                for key in itree.get("trees", {}))
            incorporated = bool(stmts) and any(
                s["_filled"] > 0 for s in stmts)
            if has_statement_role and not incorporated:
                problems.append(
                    f"MULTI_INSTANCE_NOT_INCORPORATED:{inst['filename']}")
            instance_results.append({
                **inst,
                "has_statement_role": has_statement_role,
                "incorporated": incorporated,
                "statements": [f"{s['kind']}/{s['basis']}" for s in stmts],
            })
            statements.extend(stmts)
    else:
        statements = build_statements(tree, sidx)
        not_created_roles.update(tree.get("_not_created_roles", []))
    # --- 株主資本等変動計算書 / 投資主資本等変動計算書 (SE) ---
    for uri, tdata in sorted(tree["se_trees"].items()):
        if not any(f in uri for f in ROLE_FAMILIES) \
                or ("StatementOfChangesInEquity" not in uri
                    and "StatementOfUnitholdersEquity" not in uri
                    and "StatementOfMembersEquity" not in uri
                    and "ChangesInNetAssets" not in uri):
            continue
        basis = "consolidated" if is_consolidated_role(uri) else "non_consolidated"
        if "ChangesInNetAssets" in uri:
            # 旧タクソノミ jpfr の SE は軸を持たないため専用の組み立て
            stmt = _build_jpfr_se(uri, tdata, sidx)
            if stmt is None:
                problems.append(f"SE_SPLIT_FAILED:{basis}")
            else:
                statements.append(stmt)
            continue
        noncons_member = NONCONS_DIM
        if not any(not r["abstract"] for r in tdata["rows"]):
            not_created_roles.add(uri)  # 見出しだけ＝作成されていない
            continue
        components, line_items = split_se_tree(tdata["rows"])
        if line_items and not any(not r["abstract"] for r in line_items):
            not_created_roles.add(uri)
            continue
        if components is None or not components or not line_items:
            print(f"  SE skipped for {doc_id} {uri}: column/row split markers not found")
            problems.append(f"SE_SPLIT_FAILED:{basis}")
            continue
        comp_members = {c["member"] for c in components}
        # 期間の決定: 行の要素について、この SE に属する事実の期間を集める
        # （次元は内訳メンバー＋連結個別のみ、または軸の既定＝次元なし）。
        period_keys = set()
        for r in line_items:
            if r["abstract"]:
                continue
            el = silver_element(r["ns"], r["local"])
            for (e, s, en, mset) in sidx_norm:
                if e != el:
                    continue
                if (mset - {NONCONS_DIM}) <= comp_members:
                    period_keys.add((s, en))
        keys = sorted({(s, en) for (s, en) in period_keys if s != en},
                      key=lambda p: (p[1], p[0]), reverse=True)[:2]
        if not keys:
            print(f"  SE skipped for {doc_id} {uri}: no display periods found")
            problems.append(f"SE_NO_PERIODS:{basis}")
            continue
        periods = [{"type": "duration", "start": s, "end": en,
                    "label": ["当期", "前期"][i]} for i, (s, en) in enumerate(keys)]
        lookup = list(keys)

        def se_value(el, label, s, en, comp_member):
            # 内訳列の次元集合。合計列（SE_DEFAULT_MEMBERS）は軸の既定で、
            # 明示の次元が付かない事実（連結は次元なし、個別は
            # NonConsolidatedMember のみ）で表される。明示の次元があれば
            # そちらを優先する。
            if comp_member in SE_DEFAULT_MEMBERS:
                cand = [frozenset({comp_member}), frozenset()]
            else:
                cand = [frozenset({comp_member})]
            if basis == "non_consolidated":
                cand = [c | {noncons_member} for c in cand]
            if "期首" in (label or ""):
                opening = (date.fromisoformat(s) - timedelta(days=1)).isoformat()
                for c in cand:
                    v = sidx_norm.get((el, opening, opening, c))
                    if v is not None:
                        return v
                return None
            if "期末" in (label or ""):
                for c in cand:
                    v = sidx_norm.get((el, en, en, c))
                    if v is not None:
                        return v
                return None
            for c in cand:
                v = sidx_norm.get((el, s, en, c))
                if v is not None:
                    return v
            return None

        rows = []
        filled = 0
        for r in line_items:
            el = None if r["abstract"] else silver_element(r["ns"], r["local"])
            values = []
            for (s, en) in lookup:
                per_comp = []
                for c in components:
                    v = se_value(el, r["label_ja"], s, en, c["member"]) if el else None
                    per_comp.append(v)
                    if v is not None:
                        filled += 1
                values.append(per_comp)
            rows.append({
                "depth": r["depth"],
                "label_ja": r["label_ja"],
                "element": el,
                "abstract": bool(r["abstract"]),
                "scaffold": is_scaffold(r["local"]),
                "values": values,
            })
        statements.append({
            "kind": "SE", "basis": basis, "role": uri, "method": None,
            "periods": periods, "components": components, "rows": rows,
            "_filled": filled,
        })
    # --- 注記（財務諸表の内訳注記） ---
    # 注記は本体表の中ではなく注記セクションにあるため、本体表へ付けず
    # 節単位で独立に保持する（表示位置が源泉通りになる）。値の結合期間は
    # 書類の当期・前期（PL、無ければ CI の期間）を使う。単一計算書型
    # （PL が無く CI のみ）も同じ経路で入る。
    notes_data = {"trees": tree["notes_trees"],
                  "notes_roles_all": tree["notes_roles_all"]}
    stmt_by_key = {(s["kind"], s["basis"]): s for s in statements}
    notes = []
    notes_filled = {}

    def book_periods(basis):
        """書類の当期・前期（duration）。PL→CI→BS の順に取る。"""
        for kind in ("PL", "CI", "BS"):
            st = stmt_by_key.get((kind, basis))
            if st and st["periods"]:
                return st["periods"]
        return []

    # 期待表判定: jpigp の注記ロールがあるのに対象パターンに合わず
    # 抽出できていない場合は、無音で欠けさせず理由コードつき partial
    # にする（セグメント情報はセグメント経路の担当のため除く）。
    for uri in notes_data.get("notes_roles_all", []):
        if uri not in notes_data["trees"] \
                and "SegmentInformation" not in uri:
            code = f"NOTES_ROLE_UNSUPPORTED:{uri.rsplit('/', 1)[-1]}"
            if code not in problems:
                problems.append(code)
    for uri, tdata in sorted(notes_data["trees"].items()):
        kind, basis = tdata["kind"], tdata["basis"]
        rows_raw = tdata["rows"]
        items_idx = next((i for i, r in enumerate(rows_raw)
                          if r["local"].endswith("LineItems")), None)
        if items_idx is None:
            continue
        items_depth = rows_raw[items_idx]["depth"]
        sections = []
        cur = None
        for r in rows_raw[items_idx + 1:]:
            if r["depth"] <= items_depth:
                break
            if r["local"].endswith("TextBlock") or (
                    r.get("numeric") is False and not r["abstract"]
                    and not is_scaffold(r["local"])):
                # 本文テキストの節見出し。拡張要素は TextBlock 接尾辞を
                # 持たない形（誤記 TextBlok を含む）があるため、名前で
                # なく要素型（numeric）で判定する
                cur = {"section_element": silver_element(r["ns"], r["local"]),
                       "section_label_ja": r["label_ja"], "role": uri,
                       "_rows": []}
                sections.append(cur)
                continue
            if is_scaffold(r["local"]):
                continue
            if cur is None:
                # TextBlock 見出しの無い注記（jpigp のトピック別ロールは
                # ロール自体が節）。節見出しはロールの見出し要素を使う。
                cur = {"section_element": tdata.get("heading_element"),
                       "section_label_ja": tdata.get("heading_label_ja"),
                       "role": uri, "_rows": []}
                sections.append(cur)
            cur["_rows"].append(r)
        # 数値項目行（非抽象行）を持つ節だけが構造化の対象。
        # 本文テキストだけの節はテキスト層の範囲として残さない。
        sections = [sec for sec in sections
                    if any(not r["abstract"]
                           and r.get("numeric", True)
                           for r in sec["_rows"])]
        if not sections:
            continue
        dim = "" if basis == "consolidated" else \
            NONCONS_DIM
        periods = book_periods(basis)
        # 結合キーの候補列。残高系（instant の事実）は本体 CF と同じ
        # 引き方: 期首残高は開始日前日、期末等の残高は終了日を含める。
        period_cands = []
        for per in periods:
            if per["type"] == "instant":
                period_cands.append([(per["end"], per["end"])])
            else:
                s, en = per["start"], per["end"]
                opening = (date.fromisoformat(s)
                           - timedelta(days=1)).isoformat()
                period_cands.append([(s, en), (en, en), (opening, opening)])
        filled_key = f"{kind or tdata.get('topic')}/{basis}"
        for sec in sections:
            rows = []
            for r in sec.pop("_rows"):
                el = None if r["abstract"] or \
                    r.get("numeric", True) is False else \
                    silver_element(r["ns"], r["local"])
                values = []
                for cands in period_cands:
                    if el and "期首残高" in (r["label_ja"] or "") \
                            and len(cands) == 3:
                        cands = [cands[2], cands[1], cands[0]]
                    v = None
                    if el:
                        for (s, en) in cands:
                            v = sidx.get((el, s, en, dim))
                            if v is not None:
                                break
                    values.append(v)
                    if v is not None:
                        notes_filled[filled_key] = \
                            notes_filled.get(filled_key, 0) + 1
                rows.append({
                    "depth": r["depth"], "label_ja": r["label_ja"],
                    "element": el, "abstract": bool(r["abstract"]),
                    "scaffold": is_scaffold(r["local"]), "values": values,
                })
            sec["rows"] = rows
        # 値が1件も結合できなかった注記は、空の注記として出さず
        # 理由コードで残す（四半期・半期様式ロールが年次書類に
        # 混ざる形を含む。無音欠け防止）
        if not any(v is not None for sec in sections
                   for r in sec["rows"] for v in r["values"]):
            # 数値行の事実が原典で全て nil と明示され、Silver にも
            # その要素の値が一切無い場合は、源泉に値が無い注記で
            # あり結合の欠けではない（本文テキストはテキスト層に
            # 残る）。値が他期間・他次元にある場合は結合失敗として
            # 従来どおり理由コードで残す
            numeric_els = {r["element"] for sec in sections
                           for r in sec["rows"]
                           if r["element"] and not r["abstract"]}
            nil_els = _instance_nil_elements(
                os.path.join(BASE, "zips", f"{doc_id}.zip"),
                tree.get("instance") or "") \
                if numeric_els else set()
            if numeric_els and numeric_els <= nil_els and not any(
                    e in numeric_els for (e, _s, _en, _d) in sidx):
                continue
            if any(form in uri for form in (
                    "Quarterly", "SemiAnnual")):
                code = f"NOTES_ROLE_UNSUPPORTED:{uri.rsplit('/', 1)[-1]}"
            else:
                code = f"NOTES_EMPTY:{uri.rsplit('/', 1)[-1]}"
            if code not in problems:
                problems.append(code)
            continue
        notes.append({"kind": kind, "topic": tdata.get("topic"),
                      "basis": basis, "role": uri,
                      "definition": tdata.get("definition"),
                      "periods": periods, "sections": sections})
    # --- セグメント情報 ---
    # セグメント注記ロールのうち OperatingSegmentsAxis を持つ表を、
    # 軸メンバー階層＝列、LineItems の指標行＝行として取り込む。
    # 列の値は次元集合 {メンバー}（個別は +NonConsolidatedMember）で引き、
    # 連結財務諸表計上額（EntityTotalMember）は軸の既定として
    # 次元なし（連結）／NonConsolidatedMember のみ（個別）の事実で引く。
    seg_data = {"trees": tree["segment_trees"],
                "segment_roles_all": tree["segment_roles_all"]}
    segment_tables = []
    segment_filled = {}
    single_segment = False
    # 期待表判定: セグメント情報を含むロールがあるのに対象パターンに
    # 合わず抽出できていない場合は、無音で欠けさせず理由コードつき
    # partial にする（IFRS の jpigp ロールが対象外だった欠陥の再発防止）。
    for uri in seg_data.get("segment_roles_all", []):
        if uri not in seg_data["trees"]:
            code = f"SEGMENT_ROLE_UNSUPPORTED:{uri.rsplit('/', 1)[-1]}"
            if code not in problems:
                problems.append(code)
    for uri, tdata in sorted(seg_data["trees"].items()):
        basis, section = tdata["basis"], tdata["section"]
        rows_raw = tdata["rows"]
        if any("SingleSegment" in r["local"] for r in rows_raw):
            single_segment = True
        axis_idx = None
        items_idx = None
        for i, r in enumerate(rows_raw):
            if r["local"] == "OperatingSegmentsAxis":
                axis_idx = i
            elif r["local"].endswith("LineItems"):
                items_idx = i
        if axis_idx is None or items_idx is None:
            continue  # 概要・関連情報等のテキストのみのロール
        # 列: 軸配下のメンバー階層（ツリー順そのまま。深さは軸からの相対値）
        axis_depth = rows_raw[axis_idx]["depth"]
        columns = []
        stack = []  # (depth, local)
        for r in rows_raw[axis_idx + 1:]:
            if r["depth"] <= axis_depth:
                break
            while stack and stack[-1][0] >= r["depth"]:
                stack.pop()
            parent = stack[-1][1] if stack else None
            columns.append({
                "member": None if r["local"] == "EntityTotalMember"
                          else silver_member(r["ns"], r["local"]),
                "local": r["local"],
                "label_ja": r["label_ja"],
                "depth": r["depth"] - axis_depth,
                "parent": parent,
            })
            stack.append((r["depth"], r["local"]))
        # 行: LineItems 配下（TextBlock 行は本文テキストのため除く）
        items_depth = rows_raw[items_idx]["depth"]
        line_items = []
        for r in rows_raw[items_idx + 1:]:
            if r["depth"] <= items_depth:
                break
            if r["local"].endswith("TextBlock"):
                continue
            line_items.append(r)
        metric_els = [silver_element(r["ns"], r["local"])
                      for r in line_items if not r["abstract"]]
        if not columns or not metric_els:
            continue
        # 期間は本体表の当期・前期を使う。事実からの期間推定は、のれん
        # 残高（instant）のみ・償却額が調整額列のみ等の形で期間が決まらず
        # 表ごと落とす欠けを作っていたため行わない。
        keys = [(per["start"], per["end"]) for per in book_periods(basis)
                if per["type"] == "duration"]
        if not keys and meta.get("periodStart") and meta.get("periodEnd"):
            # 連結は BS のみで duration が導けない形（PL・CF・SE は
            # 個別のみ）では、書類メタの期間を当期とし、セグメント
            # 指標要素の事実がある期間だけを表の期間とする。事実の
            # 無い期間は作らない。
            cur = (meta["periodStart"], meta["periodEnd"])
            metric_set = set(metric_els)
            fact_periods = {(s, en) for (e, s, en, _m) in sidx_norm
                            if e in metric_set}
            if cur in fact_periods or (cur[1], cur[1]) in fact_periods:
                keys = [cur]
                prior_end = (date.fromisoformat(cur[0])
                             - timedelta(days=1)).isoformat()
                prior_starts = [s for (s, en) in fact_periods
                                if en == prior_end and s < en]
                if prior_starts:
                    keys.append((min(prior_starts), prior_end))
        if not keys:
            code = f"SEGMENT_EMPTY:{section}/{basis}"
            if code not in problems:
                problems.append(code)
            continue
        periods = [{"type": "duration", "start": s, "end": en,
                    "label": ["当期", "前期"][i]} for i, (s, en) in enumerate(keys)]

        def seg_value(el, s, en, col):
            if col["member"] is None:
                cand = [frozenset()]
            else:
                cand = [frozenset({col["member"]})]
            if basis == "non_consolidated":
                cand = [c | {NONCONS_DIM} for c in cand]
            for c in cand:
                v = sidx_norm.get((el, s, en, c))
                if v is not None:
                    return v
            for c in cand:  # 資産等の instant 指標は期間末日で引く
                v = sidx_norm.get((el, en, en, c))
                if v is not None:
                    return v
            return None

        rows = []
        filled = 0
        for r in line_items:
            el = None if r["abstract"] else silver_element(r["ns"], r["local"])
            values = []
            for (s, en) in keys:
                per_col = []
                for c in columns:
                    v = seg_value(el, s, en, c) if el else None
                    per_col.append(v)
                    if v is not None:
                        filled += 1
                values.append(per_col)
            rows.append({
                "depth": r["depth"], "label_ja": r["label_ja"],
                "element": el, "abstract": bool(r["abstract"]),
                "scaffold": is_scaffold(r["local"]), "values": values,
            })
        # filled 0 の表は源泉に数値が無い表（のれん残高ゼロ等）であり
        # 生成の欠けではない。表は残し、filled は台帳に記録する。
        # ただし四半期・半期様式ロールで値が空の表は、年次書類に
        # 混ざった期間様式として理由コードで残す
        if filled == 0 and any(form in uri for form in (
                "Quarterly", "SemiAnnual")):
            code = f"SEGMENT_ROLE_UNSUPPORTED:{uri.rsplit('/', 1)[-1]}"
            if code not in problems:
                problems.append(code)
        segment_tables.append({
            "kind": "SEGMENT", "basis": basis, "role": uri, "section": section,
            "definition": tdata.get("definition"),
            "periods": periods, "columns": columns, "rows": rows,
        })
        segment_filled[f"{section}/{basis}"] = filled
    # 恒等式の検算: 内部列の値 = 子列の合計（合計＋調整額＝計上額を含む）。
    # 事実の無い中間列はその子列へ展開する（合計列に事実が無く報告
    # セグメント計と調整額だけがある様式等）。許容幅は表示単位の丸めから
    # 0.5×単位×(構成件数+1)。単位は表の全値が割り切れる最大の
    # 100万／千／1円から推定する。不一致は記録のみで数値は差し止めない
    # （タグ付け済み事実そのものであり、調整額列がタグ付けされていない
    # 様式では恒等式が構造上成り立たないため）。
    seg_checks = []
    for tbl in segment_tables:
        vals = [v for r in tbl["rows"] for per in r["values"] for v in per
                if v is not None]
        unit = 1
        for cand_unit in (1000000, 1000):
            if vals and all(v % cand_unit == 0 for v in vals):
                unit = cand_unit
                break
        col_idx = {c["local"]: j for j, c in enumerate(tbl["columns"])}

        def run_identity_checks(children):
            def effective_children(local, per_values):
                """値のある子列へ展開する。戻り値 (値の列, 値の無い末端列の数)。"""
                out, missing = [], 0
                for child in children.get(local, []):
                    v = per_values[col_idx[child]]
                    if v is not None:
                        out.append(v)
                    elif child in children:
                        sub, sub_missing = effective_children(child, per_values)
                        out.extend(sub)
                        missing += sub_missing
                    else:
                        missing += 1
                return out, missing

            checks = []
            for r in tbl["rows"]:
                if r["abstract"] or r["element"] is None:
                    continue
                for i, per_values in enumerate(r["values"]):
                    for c in tbl["columns"]:
                        if c["local"] not in children:
                            continue
                        pv = per_values[col_idx[c["local"]]]
                        if pv is None:
                            continue
                        child_vals, missing = effective_children(
                            c["local"], per_values)
                        if not child_vals:
                            continue
                        diff = pv - sum(child_vals)
                        tol = 0.5 * unit * (len(child_vals) + 1)
                        status = ("exact" if diff == 0
                                  else "within_tolerance" if abs(diff) <= tol
                                  else "failed")
                        checks.append({
                            "section": tbl["section"], "basis": tbl["basis"],
                            "element": r["element"], "label_ja": r["label_ja"],
                            "period_idx": i, "column": c["local"],
                            "column_label_ja": c["label_ja"],
                            "value": pv, "sum_children": sum(child_vals),
                            "diff": diff, "tolerance": tol,
                            "n_components": len(child_vals),
                            "missing_leaf_columns": missing,
                            "unit_yen": unit, "status": status,
                        })
            return checks

        def children_map(others_outside_total=False):
            children = {}
            for c in tbl["columns"]:
                parent = c["parent"]
                if others_outside_total and parent == \
                        "TotalOfReportableSegmentsAndOthersMember" and \
                        c["local"].startswith(
                            "OperatingSegmentsNotIncludedInReportableSegments"):
                    parent = "EntityTotalMember"
                if parent:
                    children.setdefault(parent, []).append(c["local"])
            return children

        # 「その他」列の置き場所は提出者で揺れる: 合計に含める様式と、
        # 合計＝報告セグメント計のみでその他を合計の外（計上額の子）に
        # 置く様式（ファーストリテイリング IFRS で実測）がある。ツリーの
        # 階層は前者だが、算術が後者でしか合わない書類があるため、
        # 両候補で検算し、不一致の少ない方を採用して置き場所を記録する。
        checks = run_identity_checks(children_map())
        if any(c["local"].startswith(
                "OperatingSegmentsNotIncludedInReportableSegments")
               and c["parent"] == "TotalOfReportableSegmentsAndOthersMember"
               for c in tbl["columns"]):
            alt = run_identity_checks(children_map(others_outside_total=True))
            failed = sum(1 for c in checks if c["status"] == "failed")
            alt_failed = sum(1 for c in alt if c["status"] == "failed")
            if alt_failed < failed:
                checks = alt
                tbl["identity_others_placement"] = "outside_total"
            else:
                tbl["identity_others_placement"] = "inside_total"
        seg_checks.extend(checks)
    # 差異調整表（調整額の内訳）の取り込み:
    # セグメント表本体（-02）にタグ付けされた調整額列の値が無く、
    # 計上額列の恒等式が不一致になる書類について、セグメント注記内の
    # 差異調整表を決定的規則で解析する。調整額列がタグ付けされている
    # 書類では解析を行わない（二重計上の防止）。検証は (a) 報告
    # セグメント計がセグメント表のいずれかの列（連結計上額列・調整額列
    # を除く）のタグ付け値と表示単位の範囲（1単位）で一致して対象行が
    # 一意に特定できること、(b) 表内のセグメント計＋調整内訳の合計
    # ＝連結計上額（表示単位未満切り捨ての bound として許容幅は
    # 単位×構成件数）の両方を通す。連結計上額
    # の一致は必須にしない（未タグ付け・測定要素と異なる金額の書類が
    # あるため）。通らない指標は取り込まず、恒等式不一致の行に対応
    # する分だけ理由コードつきで記録し、数値は出さない。通った指標は
    # 恒等式検算へ調整内訳を組み込んで再判定し、出所を source:
    # segment_reconciliation_textblock として区別する。
    seg_recon_cells = 0
    for tbl in segment_tables:
        if tbl["section"] != "02":
            continue
        col_idx = {c["local"]: j for j, c in enumerate(tbl["columns"])}
        adj_j = col_idx.get("ReconcilingItemsMember")
        if adj_j is not None and any(
                r["values"][i][adj_j] is not None
                for r in tbl["rows"] for i in range(len(tbl["periods"]))):
            continue  # 調整額列がタグ付け済み（二重計上の防止）
        failed_checks = [
            c for c in seg_checks
            if c["section"] == tbl["section"] and c["basis"] == tbl["basis"]
            and c["column"] == "EntityTotalMember"
            and c["status"] == "failed"]
        if not failed_checks:
            continue
        zip_path = os.path.join(BASE, "zips", f"{doc_id}.zip")
        found, raw_tables = (False, [])
        if os.path.exists(zip_path):
            found, raw_tables = load_segment_reconciliation(zip_path)
        if not found or not raw_tables:
            # 提出者が差異調整表を載せていない。調整内訳は合成できない
            # ため数値は出さず、生成の欠け（partial）とは区別して
            # 「提出者未開示」として記録する。
            tbl["reconciliation_undisclosed"] = True
            continue
        parsed, unparsed = [], 0
        for raw, unit, period in raw_tables:
            ps, skipped = parse_segment_reconciliation_table(
                raw, unit, period)
            parsed.extend(ps)
            unparsed += skipped
        if not parsed:
            problems.append(
                f"SEGMENT_RECONCILIATION_LAYOUT_UNSUPPORTED:{tbl['basis']}")
            continue
        failed_els = {c["element"] for c in failed_checks}
        # 基準列の候補: 連結計上額列・調整額列を除く全セグメント列と、
        # 報告セグメント子列の合計（合計列が未タグ付けの書類用）。
        # 合計列・報告セグメント列を優先する。
        base_cands = []
        for local in ("TotalOfReportableSegmentsAndOthersMember",
                      "ReportableSegmentsMember"):
            if local in col_idx:
                base_cands.append((local, [col_idx[local]]))
        base_cands += [(c["local"], [col_idx[c["local"]]])
                       for c in tbl["columns"]
                       if c["local"] not in (
                           "EntityTotalMember", "ReconcilingItemsMember",
                           "TotalOfReportableSegmentsAndOthersMember",
                           "ReportableSegmentsMember")]
        child_js = [col_idx[c["local"]] for c in tbl["columns"]
                    if c["parent"] == "ReportableSegmentsMember"]
        if len(child_js) > 1:
            base_cands.append(("ReportableSegmentsMember:children_sum",
                               child_js))
        ej = col_idx.get("EntityTotalMember")

        def anchor(p):
            """報告セグメント計の一致で対象行と基準列を一意に特定する。

            全期間で報告セグメント計が一致する行を候補とする。前期の
            セグメント構成が組み替えられ報告セグメント計と「その他」の
            配分だけがタグ付け値と異なる書類では、全期間で連結計上額が
            一致し、少なくとも1期間で報告セグメント計が一致する行も
            候補とする。候補が複数立つ場合（親行と内訳行が同額等）は、
            連結計上額の一致、次に指標名と行ラベルの一致で一意化する。
            """
            by_el = {}
            fallback = {}
            metric_key = re.sub(
                r"^(連結)?(財務諸表|損益計算書|貸借対照表)の", "",
                textblock_parse.label_key(
                    p["metric_label"]).strip("（）"))
            for r in tbl["rows"]:
                if r["abstract"] or not r["element"]:
                    continue
                cons_match = {
                    pi for pi, c in p["consolidated"].items()
                    if c is not None and ej is not None
                    and pi < len(tbl["periods"])
                    and r["values"][pi][ej] is not None
                    and abs(c - r["values"][pi][ej]) <= p["unit_yen"]}
                cons_all = bool(cons_match) and cons_match == {
                    pi for pi, c in p["consolidated"].items()
                    if c is not None}
                row_key = textblock_parse.label_key(
                    r["label_ja"]).strip("（）")
                label_exact = bool(metric_key) and metric_key == row_key
                label_related = bool(metric_key) and bool(row_key) and (
                    metric_key in row_key or row_key in metric_key)
                for name, js in base_cands:
                    vals, seg_any, seg_all = {}, False, True
                    seg_match = set()
                    for pi, seg in p["segment_total"].items():
                        if pi >= len(tbl["periods"]):
                            if seg is not None:
                                seg_all = False
                            continue
                        parts = [r["values"][pi][j] for j in js]
                        if any(v is None for v in parts):
                            vals[pi] = None
                            if seg is not None:
                                seg_all = False
                            continue
                        vals[pi] = sum(parts)
                        if seg is not None:
                            if abs(seg - vals[pi]) <= p["unit_yen"]:
                                seg_any = True
                                seg_match.add(pi)
                            else:
                                seg_all = False
                    if seg_any and (seg_all or cons_all):
                        by_el.setdefault(
                            r["element"], (r, name, vals, cons_all))
                        break
                    # 連結計上額が全期間一致し指標名が対応する形
                    # （報告セグメント計がダッシュ、合計列が未タグ
                    # 付け等）と、1期間で報告セグメント計・連結
                    # 計上額の両方が一致し指標名が一致する形（前期の
                    # 組替等）は、候補が一意な場合に限り特定する。
                    if (cons_all and label_related) or (
                            label_exact and seg_match & cons_match):
                        fallback.setdefault(r["element"], (r, name, vals))
            if not by_el and len(fallback) == 1:
                return next(iter(fallback.values()))
            cands = list(by_el.values())
            if len(cands) == 1:
                return cands[0][:3]
            if len(cands) > 1:
                cons = [c for c in cands if c[3]]
                if len(cons) == 1:
                    return cons[0][:3]
                key = textblock_parse.label_key(
                    p["metric_label"]).strip("（）")
                labelled = [
                    c for c in cands
                    if key and (key == textblock_parse.label_key(
                        c[0]["label_ja"]).strip("（）")
                        or key in textblock_parse.label_key(
                            c[0]["label_ja"])
                        or textblock_parse.label_key(
                            c[0]["label_ja"]).strip("（）") in key)]
                # ラベル完全一致を包含一致より優先する
                exact = [c for c in labelled
                         if key == textblock_parse.label_key(
                             c[0]["label_ja"]).strip("（）")]
                if len(exact) == 1:
                    return exact[0][:3]
                if len(labelled) == 1:
                    return labelled[0][:3]
            return None

        metrics_out = []
        verify_failed = False
        resolved = {}
        for p in parsed:
            m = anchor(p)
            if m is None:
                # 転置表にはセグメント表に無い指標行も含まれるため、
                # 恒等式不一致の行に対応する指標だけを失敗として記録する。
                key = textblock_parse.label_key(p["metric_label"]).strip("（）")
                if any(key and (key in textblock_parse.label_key(c["label_ja"])
                                or textblock_parse.label_key(c["label_ja"])
                                in key)
                       and c["element"] not in resolved
                       for c in failed_checks):
                    verify_failed = True
                    problems.append(
                        f"SEGMENT_RECONCILIATION_VERIFY_FAILED:"
                        f"{tbl['basis']}:{p['metric_label']}:anchor")
                continue
            r, base_local, base_vals = m
            if resolved.get(r["element"], set()) & set(p["segment_total"]):
                continue  # 同じ指標・期間の重複（親行と内訳行等）
            # 恒等式は表内の値で検算する（報告セグメント計の配分が
            # タグ付け値と異なる組み替え書類があるため）。表示単位
            # 未満は切り捨て表示が通例であり、各表示値の誤差は1単位
            # 未満のため、|差| ≤ 構成件数（報告セグメント計＋内訳）が
            # 正確な bound になる。内訳を正の費用として差し引く様式
            # では符号を反転した場合だけ恒等式が合うため、その場合に
            # 限り内訳の符号を反転して取り込む。
            def identity(sign):
                verifs = []
                for pi in sorted(p["segment_total"]):
                    if p["consolidated"].get(pi) is None:
                        continue
                    item_vals = [it["values"].get(pi) or 0
                                 for it in p["items"]]
                    # 報告セグメント計のダッシュは金額なし（0）として
                    # 検算する（その他・調整額だけで計上額になる形）
                    computed = (p["segment_total"][pi] or 0) \
                        + sign * sum(item_vals)
                    diff = p["consolidated"][pi] - computed
                    tol = p["unit_yen"] * (1 + len(item_vals))
                    st = ("exact" if diff == 0
                          else "within_tolerance" if abs(diff) <= tol
                          else "failed")
                    verif = {"period_idx": pi, "diff": diff,
                             "tolerance": tol, "status": st}
                    if st == "failed" and ej is not None \
                            and pi < len(tbl["periods"]) \
                            and p["segment_total"][pi] is not None \
                            and base_vals.get(pi) is not None \
                            and abs(p["segment_total"][pi]
                                    - base_vals[pi]) <= p["unit_yen"]:
                        # 印刷された連結計上額だけが誤りで、計算値が
                        # タグ付け連結計上額と従来の許容幅内で一致する
                        # 場合は、その期間の内訳を取り込む。連結計上額
                        # の出力は印刷値ではなくタグ付け値とし、印刷値
                        # との差は検証記録に残す。タグ付け値とも合わ
                        # ない期間（表の算術自体の不一致）は不合格のまま。
                        tagged = r["values"][pi][ej]
                        if tagged is not None \
                                and abs(tagged - computed) <= tol:
                            verif.update(
                                diff=tagged - computed,
                                status=("exact" if tagged == computed
                                        else "within_tolerance"),
                                printed_consolidated=p["consolidated"][pi],
                                printed_diff=diff,
                                consolidated_source="tagged")
                    if verif["status"] == "failed" and ej is not None \
                            and pi < len(tbl["periods"]) \
                            and base_vals.get(pi) is not None:
                        # 対称形: 印刷された報告セグメント計だけが誤り
                        # で、印刷連結計上額がタグ付け値と一致し、
                        # タグ付け基準列＋内訳がタグ付け連結計上額と
                        # 従来の許容幅内で一致する場合は、その期間の
                        # 内訳を取り込む。報告セグメント計の出力は
                        # タグ付け値とし、印刷値との差は記録に残す。
                        tagged = r["values"][pi][ej]
                        computed2 = base_vals[pi] \
                            + sign * sum(item_vals)
                        if tagged is not None \
                                and abs(p["consolidated"][pi] - tagged) \
                                <= p["unit_yen"] \
                                and abs(tagged - computed2) <= tol:
                            verif.update(
                                diff=tagged - computed2,
                                status=("exact" if tagged == computed2
                                        else "within_tolerance"),
                                printed_segment_total=(
                                    p["segment_total"][pi]),
                                printed_diff=diff,
                                segment_total_source="tagged")
                    verifs.append(verif)
                return verifs

            verifs = identity(1)
            if not verifs or any(v["status"] == "failed" for v in verifs):
                flipped = identity(-1)
                if flipped and all(v["status"] != "failed"
                                   for v in flipped):
                    for it in p["items"]:
                        it["values"] = {
                            pi: (-v if v is not None else None)
                            for pi, v in it["values"].items()}
                    verifs = flipped
            # 恒等式は期間ごとに判定する。表の算術が合わない期間
            # （提出者の誤記等）は数値を出さず理由を記録し、合う
            # 期間だけを取り込む（検証基準は緩めない）。
            passed = [v for v in verifs if v["status"] != "failed"]
            failed_periods = {v["period_idx"] for v in verifs
                              if v["status"] == "failed"}
            if failed_periods and r["element"] in failed_els:
                verify_failed = True
                problems.append(
                    f"SEGMENT_RECONCILIATION_VERIFY_FAILED:"
                    f"{tbl['basis']}:{p['metric_label']}:identity")
            if not passed:
                continue
            for pi in failed_periods:
                p["segment_total"][pi] = None
                p["consolidated"][pi] = None
                for it in p["items"]:
                    it["values"][pi] = None
            for v in passed:
                if v.get("consolidated_source") == "tagged":
                    # 印刷値が誤りの期間はタグ付け値を出力する
                    p["consolidated"][v["period_idx"]] = \
                        r["values"][v["period_idx"]][ej]
                if v.get("segment_total_source") == "tagged":
                    p["segment_total"][v["period_idx"]] = \
                        base_vals[v["period_idx"]]
            resolved.setdefault(r["element"], set()).update(
                v["period_idx"] for v in passed)

            def per_list(d):
                return [d.get(i) for i in range(len(tbl["periods"]))]

            metrics_out.append({
                "metric_label": p["metric_label"],
                "element": r["element"], "label_ja": r["label_ja"],
                "unit_yen": p["unit_yen"], "base_column": base_local,
                "segment_total": per_list(p["segment_total"]),
                "items": [{"label_ja": it["label_ja"],
                           "values": per_list(it["values"])}
                          for it in p["items"]],
                "consolidated": per_list(p["consolidated"]),
                "verification": verifs,
            })
            seg_recon_cells += sum(
                1 for it in p["items"] for v in it["values"].values()
                if v is not None)
            # 恒等式検算へ調整内訳を組み込んで再判定する
            for c in failed_checks:
                if c["element"] != r["element"] \
                        or c["period_idx"] not in {
                            v["period_idx"] for v in passed}:
                    continue
                pi = c["period_idx"]
                item_vals = [it["values"].get(pi) or 0 for it in p["items"]]
                c["sum_children"] = (p["segment_total"][pi] or 0) \
                    + sum(item_vals)
                c["n_components"] = 1 + len(item_vals)
                c["diff"] = c["value"] - c["sum_children"]
                unit = max(c["unit_yen"], p["unit_yen"])
                c["tolerance"] = unit * c["n_components"]
                c["status"] = (
                    "exact" if c["diff"] == 0
                    else "within_tolerance"
                    if abs(c["diff"]) <= c["tolerance"] else "failed")
                c["reconciliation"] = {
                    "source": "segment_reconciliation_textblock",
                    "base_column": base_local,
                    "items": [{"label_ja": it["label_ja"],
                               "value": it["values"].get(pi)}
                              for it in p["items"]],
                }
        if metrics_out:
            tbl["reconciliation"] = {
                "source": "segment_reconciliation_textblock",
                "element": f"jpcrp_cor:{SEG_RECON_LOCAL}",
                "metrics": metrics_out,
            }
        # 未解消の恒等式不一致が残る場合。全表が読めたうえで指標の表が
        # 無いものは提出者未開示として partial と区別し、読めない表が
        # 残るものは欠けとして記録する（未開示と誤判定しない）。
        # 表はあるが検証を通らなかった分は VERIFY_FAILED で記録済み。
        if not verify_failed:
            unresolved = sorted({
                c["element"] for c in failed_checks
                if c["period_idx"] not in resolved.get(c["element"], set())})
            if unresolved and not unparsed:
                tbl["reconciliation_undisclosed_metrics"] = unresolved
            else:
                for el in unresolved:
                    problems.append(
                        f"SEGMENT_RECONCILIATION_MISSING_METRIC:"
                        f"{tbl['basis']}:{el}")
    segment_verification = {
        "checks": len(seg_checks),
        "exact": sum(1 for c in seg_checks if c["status"] == "exact"),
        "within_tolerance": sum(1 for c in seg_checks
                                if c["status"] == "within_tolerance"),
        "failed": [c for c in seg_checks if c["status"] == "failed"],
    }
    # --- 部分生成の検出（無音の部分生成の禁止） ---
    # DTS に存在する諸表ロール（期待される表）と生成結果を突き合わせる。
    expected = set()
    # 複数インスタンス書類は全セットのロールの和集合で期待を判定する。
    linkroles_for_expected = all_linkroles if multi_instance \
        else tree.get("linkroles", [])
    for lr in linkroles_for_expected:
        k = expected_kind_from_uri(lr["uri"])
        if k and lr["uri"] not in not_created_roles:
            b = "consolidated" if is_consolidated_role(lr["uri"]) else "non_consolidated"
            expected.add((k, b, lr["uri"]))
    generated = {(s["kind"], s["basis"], s["role"]) for s in statements}
    for (k, b, uri) in sorted(expected - generated):
        code = f"MISSING_STATEMENT:{k}/{b}"
        if code not in problems:
            problems.append(code)
    # 同じ kind/basis で値のある表がある場合の空表は、値の無い側の
    # ロール（IFRS 個別と日本基準個別の両方が DTS にある形等）の
    # 重複であり、落とす。残る空表は名前空間の不一致等の兆候なので
    # partial として残す。
    filled_keys = {(s["kind"], s["basis"]) for s in statements
                   if s["_filled"] > 0}
    statements = [s for s in statements
                  if s["_filled"] > 0
                  or (s["kind"], s["basis"]) not in filled_keys]
    for s in statements:
        if s["_filled"] == 0:
            code = f"EMPTY_STATEMENT:{s['kind']}/{s['basis']}"
            if code not in problems:
                problems.append(code)
    # 連結諸表がテキストブロックでしか提出されていない書類（米国基準・
    # 旧様式 IFRS）の分類。連結の表が生成できておらず、対応する
    # Consolidated〜TextBlock 要素が存在する場合に、後段のテキスト
    # ブロック解析工程への引き継ぎとして理由コードを付ける
    # （生成不可として確定する分類ではない）。
    tb_keywords = {
        "BS": ("BalanceSheet", "FinancialPosition"),
        "PL": ("StatementOfIncome",),
        "CF": ("CashFlows",),
        "SE": ("ChangesInEquity", "StatementOfEquity"),
    }
    textblocks = tree.get("textblocks", [])
    for k, kws in tb_keywords.items():
        if any(s["kind"] == k and s["basis"] == "consolidated" for s in statements):
            continue
        if any(tb.startswith("Consolidated") and any(kw in tb for kw in kws)
               for tb in textblocks):
            problems.append(f"textblock_parse_pending:{k}/consolidated")
    # テキストブロック解析の試行（後段工程の組み込み）:
    # pending の種別について textblock_parse で解析し、検証（貸借一致・
    # スタック検算・要約照合・金額セルの厳格文法）を通れば source:
    # textblock として statements に加える。通らなければ理由コードを
    # TEXTBLOCK_VERIFY_FAILED:<種別>/consolidated:<検証名>（構造が決定的に
    # 特定できない場合は TEXTBLOCK_LAYOUT_UNSUPPORTED:<種別>/consolidated）
    # に置き換えて記録し、不合格の数値は出さない。テキストブロック要素
    # 自体が特定できない種別は pending のまま残す。
    tb_report = None
    tb_kinds = [k for k in ("BS", "PL", "CF", "SE")
                if f"textblock_parse_pending:{k}/consolidated" in problems]
    if tb_kinds:
        tb_zip = os.path.join(BASE, "zips", f"{doc_id}.zip")
        if os.path.exists(tb_zip):
            # 競合キーの行はアンカー照合へ渡さない（行順依存の
            # 選択をしない。必要なアンカーが競合していれば検証
            # 不合格として partial に残る）。
            tb_statements, tb_report = \
                textblock_parse.generate_textblock_statements(
                    tb_zip,
                    [r for r in silver_rows if _key(r) not in conflict_keys],
                    meta)
            for kind in tb_kinds:
                code = f"textblock_parse_pending:{kind}/consolidated"
                rep = (tb_report or {}).get(kind)
                if kind in tb_statements:
                    st = tb_statements[kind]
                    filled = 0
                    for r in st["rows"]:
                        for v in r["values"]:
                            if isinstance(v, list):
                                filled += sum(1 for x in v if x is not None)
                            elif v is not None:
                                filled += 1
                    st["_filled"] = filled
                    statements.append(st)
                    problems.remove(code)
                elif rep and rep.get("status") == "absent":
                    # 表も金額も無いテキストブロックは連結諸表が作成
                    # されていない形であり、欠けではない
                    problems.remove(code)
                elif rep and rep.get("status") == "failed":
                    problems.remove(code)
                    if rep.get("failure") == "layout":
                        problems.append(
                            f"TEXTBLOCK_LAYOUT_UNSUPPORTED:{kind}/consolidated")
                    else:
                        problems.append(
                            f"TEXTBLOCK_VERIFY_FAILED:{kind}/consolidated:"
                            f"{rep.get('failure')}")
    # 連結注記テキストブロック（米国基準・旧様式 IFRS）の解析。
    # 本体諸表の成否によらず、注記ブロック要素があれば実行する
    # （partial 書類でもセグメント・注記を取る）。タグ付けの
    # セグメント表・連結注記が既にある場合は重複させない。
    notesblock_report = None
    if any(tb in notesblock_parse.NOTES_BLOCK_LOCALS
           for tb in tree.get("textblocks", [])):
        nb_zip = os.path.join(BASE, "zips", f"{doc_id}.zip")
        if not os.path.exists(nb_zip):
            # 注記ブロック要素があるのに zip が無い場合は無音にせず
            # 理由コードで残す
            problems.append("NOTES_TEXTBLOCK_ZIP_MISSING")
        else:
            cons = [st for st in statements
                    if st["basis"] == "consolidated"
                    and st["kind"] in ("BS", "PL", "CI")]
            nb_periods = []
            for kind in ("PL", "CI", "BS"):
                st = next((x for x in cons if x["kind"] == kind), None)
                if st and st["periods"]:
                    nb_periods = st["periods"]
                    break
            anchors = []
            for st in cons:
                for r in st["rows"]:
                    if r.get("abstract") or not r.get("label_ja"):
                        continue
                    for pi, v in enumerate(r["values"][:2]):
                        if isinstance(v, (int, float)):
                            anchors.append({
                                "label_ja": r["label_ja"],
                                "period_idx": pi, "value": v,
                                "source": st.get("source")})
            nb = notesblock_parse.parse_notes_zip(
                nb_zip,
                trunc=textblock_parse._truncation_stated(nb_zip),
                periods=nb_periods, anchors=anchors)
            if nb is None:
                problems.append("NOTES_TEXTBLOCK_NOT_FOUND")
            else:
                notesblock_report = dict(nb["verification"])
                # 抑制は、値のあるタグ付け連結注記・セグメント表が
                # ある場合だけ行う（個別のみ・値が空の表では
                # 注記ブロック側を捨てない）。抑制した場合は理由
                # コードで残し、抑制した側の失敗理由は持ち込まない
                tagged_notes_filled = any(
                    v is not None for n in notes
                    if n["basis"] == "consolidated"
                    for sec in n["sections"] for r in sec["rows"]
                    for v in r["values"])
                tagged_seg_filled = any(
                    v is not None for tbl in segment_tables
                    if tbl["basis"] == "consolidated"
                    for r in tbl["rows"] for per in r["values"]
                    for v in per)
                nb_notes_tables = sum(
                    len(sec["tables"]) for n in nb["notes"]
                    for sec in n["sections"])
                suppress_notes = tagged_notes_filled and nb_notes_tables
                suppress_segments = tagged_seg_filled and (
                    nb["segments"] or nb["single_segment"])
                for code in nb["problems"]:
                    if suppress_notes and code.startswith(
                            ("NOTES_TEXTBLOCK_TABLE_FAILED",
                             "NOTES_TEXTBLOCK_NOT_FOUND")):
                        continue
                    if suppress_segments and code.startswith(
                            "SEGMENT_TEXTBLOCK"):
                        continue
                    if code not in problems:
                        problems.append(code)
                if suppress_notes:
                    problems.append(
                        "NOTES_TEXTBLOCK_SUPPRESSED:tagged_notes_exist")
                    notesblock_report["suppressed_notes_tables"] = \
                        nb_notes_tables
                else:
                    notes.extend(nb["notes"])
                    if nb["notes_filled"]:
                        notes_filled["textblock/consolidated"] = \
                            nb["notes_filled"]
                if suppress_segments:
                    problems.append(
                        "SEGMENT_TEXTBLOCK_SUPPRESSED:"
                        "tagged_segments_exist")
                    notesblock_report["suppressed_segment_tables"] = \
                        len(nb["segments"])
                else:
                    segment_tables.extend(nb["segments"])
                    segment_filled.update(nb["segment_filled"])
                    if nb["single_segment"]:
                        single_segment = True
    # 諸表ロールも諸表事実も無い書類（表紙・役員等の訂正のみの
    # 訂正書類等）は、源泉に諸表が無い形として partial と区別する。
    # 諸表事実があるのにロールが取れていない形は欠けとして残す。
    no_statements_in_source = False
    if not statements and not expected and not problems:
        if any(r["element"].startswith(
                ("jppfs_cor:", "jpigp_cor:", "cte:"))
               for r in silver_rows):
            problems.append("NO_STATEMENTS")
        else:
            no_statements_in_source = True
    # Silver 競合: 生成対象で参照されたキーだけを partial とする。
    # 時点項目の参照は start=None のキーで行われるため、その形も見る。
    def _used_conflicts(conflicts, used):
        return {k for k in conflicts
                if k in used or (k[0], None, k[2], k[3]) in used}
    used_conflicts = _used_conflicts(conflict_keys, sidx.used)
    used_norm_conflicts = _used_conflicts(
        norm_conflict_keys, sidx_norm.used)
    if not multi_instance:
        if used_conflicts:
            problems.append(
                f"SILVER_VALUE_CONFLICT:{len(used_conflicts)}")
        if used_norm_conflicts:
            problems.append(
                f"SILVER_VALUE_CONFLICT_NORM:{len(used_norm_conflicts)}")
    status = "partial" if problems else "ok"

    # BS は連結→個別、PL・CI・CF・SE も同じ並びに整える
    order = {"BS": 0, "PL": 1, "CI": 2, "CF": 3, "SE": 4}
    statements.sort(key=lambda s: (order[s["kind"]], 0 if s["basis"] == "consolidated" else 1))
    stats = {f"{s['kind']}/{s['basis']}": s.pop("_filled") for s in statements}
    for k, n in notes_filled.items():
        stats[f"notes:{k}"] = n
    for k, n in segment_filled.items():
        stats[f"segments:{k}"] = n
    if seg_recon_cells:
        stats["segments:reconciliation"] = seg_recon_cells
    if expected and sum(stats.values()) == 0:
        # 期待される表があるのに値が1件も結合できていない形は、
        # 欠けとして固定せず再試行可能な失敗にする
        status = "failed"
        problems.append("ALL_FILLED_ZERO")
    if "NO_STATEMENTS" in problems:
        # 諸表事実があるのにロールが取れていない形は抽出側の
        # 一時失敗の可能性が高く、partial として確定させず
        # 再試行可能な失敗にする
        status = "failed"
    doc = {
        "schema_version": 1,
        "doc_id": doc_id,
        "parent_doc_id": meta.get("parentDocID"),
        "edinet_code": meta.get("edinetCode"),
        "sec_code": meta.get("secCode"),
        "filer_name": meta.get("filerName"),
        "doc_type": meta.get("docTypeCode"),
        "doc_description": meta.get("docDescription"),
        "period": {"start": meta.get("periodStart"), "end": meta.get("periodEnd")},
        "fiscal_year_end": meta.get("periodEnd"),
        "submit_at": meta.get("submitDateTime"),
        "pdf_url": pdf_url_for(doc_id, meta.get("submitDateTime")),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "generation_status": status,
        "generation_reasons": problems,
        "statements": statements,
        "notes": notes,
        "segments": segment_tables,
        "single_segment": single_segment and not segment_tables,
        "segment_verification": segment_verification,
    }
    if meta.get("fundCode"):
        doc["fund_code"] = meta["fundCode"]
    if len(instances) > 1:
        # セットごとに取り込み結果を記録する（諸表には instance の
        # 区別が付く）。
        doc["instances"] = instance_results
    if conflict_keys or norm_conflict_keys:
        # 使われない競合も情報として残す（partial とは区別する）。
        doc["silver_conflict_keys"] = len(conflict_keys)
        doc["silver_conflict_used_keys"] = len(used_conflicts)
        doc["silver_conflict_norm_keys"] = len(norm_conflict_keys)
        doc["silver_conflict_norm_used_keys"] = len(used_norm_conflicts)
    if tb_report:
        doc["textblock_verification"] = tb_report
    if notesblock_report:
        doc["notesblock_verification"] = notesblock_report
    if no_statements_in_source:
        doc["no_statements_in_source"] = True
    return doc, stats, status, problems



def main(argv=None):
    import argparse

    import pyarrow.compute as pc
    import pyarrow.parquet as pq

    parser = argparse.ArgumentParser(
        description="書類単位の財務諸表 JSON を生成する")
    parser.add_argument("--workspace", required=True,
                        help="zips/<doc_id>.zip を置く作業ディレクトリ")
    parser.add_argument("--silver", required=True, help="Silver parquet")
    parser.add_argument("--catalog", required=True,
                        help="catalog 形式の書類メタ JSONL")
    parser.add_argument("--webcache", help="arelle webcache")
    parser.add_argument("--out-dir", help="出力先（既定: workspace/data）")
    parser.add_argument("docs", nargs="+", help="対象 doc_id")
    args = parser.parse_args(argv)
    configure(args.workspace, webcache=args.webcache)
    out_dir = args.out_dir or os.path.join(BASE, "data")
    os.makedirs(out_dir, exist_ok=True)
    catalog = load_catalog(args.catalog)
    table = pq.read_table(args.silver)
    ledger_path = os.path.join(BASE, "generation-ledger.jsonl")
    failed = 0
    with open(ledger_path, "a", encoding="utf-8") as lfh:
        for doc_id in args.docs:
            t0 = time.perf_counter()
            rec = {"doc_id": doc_id,
                   "generated_at": datetime.now(timezone.utc).isoformat(),
                   "generator": GENERATOR_VERSION}
            try:
                if doc_id not in catalog:
                    raise KeyError(f"doc not in catalog: {doc_id}")
                sub = table.filter(pc.field("doc_id") == doc_id).to_pylist()
                if not sub:
                    rec.update(status="failed", reasons=["E_SILVER_MISSING"])
                else:
                    doc, stats, status, reasons = build(doc_id, catalog, sub)
                    out = os.path.join(out_dir, f"{doc_id}.json")
                    tmp = out + ".tmp"
                    with open(tmp, "w", encoding="utf-8") as fh:
                        json.dump(doc, fh, ensure_ascii=False,
                                  separators=(",", ":"))
                    os.replace(tmp, out)
                    with open(out, "rb") as fh:
                        payload = fh.read()
                    rec.update(
                        status=status, reasons=reasons,
                        statements=sorted(
                            f"{s['kind']}/{s['basis']}"
                            + ("(textblock)"
                               if s.get("source") == "textblock" else "")
                            for s in doc["statements"]),
                        bytes=len(payload),
                        sha256=hashlib.sha256(payload).hexdigest())
                    print(f"{doc_id} {doc['filer_name']} status={status} "
                          f"filled={stats} json={len(payload)}B "
                          f"({time.perf_counter() - t0:.1f}s)")
                    if reasons:
                        print(f"  reasons: {reasons}")
            except FileNotFoundError as e:
                rec.update(status="failed", reasons=[f"E_ZIP_MISSING:{e}"])
                print(f"{doc_id} FAILED E_ZIP_MISSING: {e}")
            except KeyError as e:
                rec.update(status="failed",
                           reasons=[f"E_CATALOG_MISSING:{e}"])
                print(f"{doc_id} FAILED E_CATALOG_MISSING: {e}")
            except Exception as e:
                rec.update(status="failed",
                           reasons=[f"E_EXCEPTION:{type(e).__name__}:{e}"],
                           traceback=traceback.format_exc()[-1500:])
                print(f"{doc_id} FAILED E_EXCEPTION: "
                      f"{type(e).__name__}: {e}")
            if rec.get("status") == "failed":
                failed += 1
            rec["elapsed_sec"] = round(time.perf_counter() - t0, 1)
            lfh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            lfh.flush()
    return 1 if failed else 0

if __name__ == "__main__":
    raise SystemExit(main())
