"""工程3 生成器用: arelle モデル1回の読込で全ツリーを抽出する。

使い方: pre_tree.py <zip_path> <webcache_dir> <out_json> [instance_filename]

本体表（BS/PL/CI/CF）・株主資本等変動計算書（SE）・財務諸表の注記・
セグメント情報のツリーと、全リンクロール一覧、テキストブロック要素一覧を
1回の読込で出す。以前は抽出器4本がそれぞれモデルを読み直していた
（1書類あたり読込4回）。値の供給は Silver のままで、ここで出すのは
構造（ツリー・ラベル・ロール一覧）だけである。複数インスタンス書類の
各セット用にインスタンスのファイル名を指定した場合は、そのセットの
数値事実（facts）も出す（Silver が全セット混在のため値の帰属を
区別できない経路で使う）。

分類の規則:
- 本体表は日本基準（jppfs）と IFRS（jpigp）の両方。財政状態計算書
  (FinancialPosition) を BS、損益計算書 (ProfitOrLoss) を PL、
  包括利益計算書 (ComprehensiveIncome) は CI とする。ただし URI に
  ProfitOrLoss を含む合算様式（損益及び包括利益計算書）は PL とする。
- SE は StatementOfChangesInEquity / StatementOfUnitholdersEquity /
  StatementOfMembersEquity ロール（jppfs / jpigp）と、旧タクソノミ
  jpfr の ChangesInNetAssets ロール。
- 注記は jpcrp の本体表対応5種の「〜関係」ロールと、jpigp の
  トピック別注記ロール（rol_Notes{トピック}{Consolidated}
  FinancialStatementsIFRS。セグメント情報のトピックは除く）。
  jpigp 注記ロールの全件一覧（notes_roles_all）も出し、対象パターンに
  合わないロールを生成器が理由コードつき partial にできるようにする。
- セグメント情報は jpcrp / jpigp のセグメント情報注記ロール全て。
  セグメント情報を含むロール URI の全一覧（segment_roles_all）も出す。
- ラベルは書類自身の DTS から取る（辞書は使わない）。
"""
import json
import os
import re
import sys
import tempfile
import time
import zipfile
from collections import Counter

from arelle import Cntlr, XbrlConst
from arelle.ModelFormulaObject import FormulaOptions

try:
    from .common import main_instance_path, safe_extract_zip, silver_element
except ImportError:  # スクリプトとして直接実行された場合
    from common import main_instance_path, safe_extract_zip, silver_element

# 版5: DTS が不完全にしか読めていない抽出（分類済みロールの
# ツリーが空、表示リンクの概念が未解決）を error にするため、
# 旧キャッシュ（版4以下）を再利用しない。タクソノミ取得の一時
# 失敗や壊れた webcache では arelle は例外なく空ツリーを返し、
# 諸表のある書類が NO_STATEMENTS になっていた（2019-07 の143件）
EXTRACTOR_VERSION = 5
TARGET_PATTERNS = [
    ("BS", ("BalanceSheet", "FinancialPosition", "貸借対照表", "財政状態計算書")),
    ("PL", ("StatementOfIncome", "ProfitOrLoss", "損益計算書")),
    ("CF", ("StatementOfCashFlows", "CashFlows", "キャッシュ・フロー")),
]
NOTE_ROLE_RE = re.compile(
    r"/role/jpcrp/rol_Notes(Consolidated)?"
    r"(BalanceSheet|StatementOfIncome|StatementOfCashFlows|"
    r"StatementOfChangesInEquity|StatementOfComprehensiveIncome)$")
KIND_OF = {"BalanceSheet": "BS", "StatementOfIncome": "PL",
           "StatementOfCashFlows": "CF", "StatementOfChangesInEquity": "SE",
           "StatementOfComprehensiveIncome": "CI"}
JPIGP_NOTE_ROLE_RE = re.compile(
    r"/role/jpigp/rol_Notes(.+?)"
    r"(?:CondensedQuarterly|CondensedSemiAnnual)?"
    r"(Consolidated)?FinancialStatementsIFRS$")
# jpcrp 本体表対応注記の期間様式つきロール（四半期・半期）。生成対象の
# 年次形ではないため抽出はせず、notes_roles_all に入れて生成器が
# NOTES_ROLE_UNSUPPORTED として表面化させる（無音欠け防止）。
JPCRP_NOTE_PERIOD_ROLE_RE = re.compile(
    r"/role/jpcrp/rol_Notes(?:Quarterly|SemiAnnual|Type1SemiAnnual)"
    r"(?:Consolidated)?(?:BalanceSheet|StatementOfIncome|"
    r"StatementOfCashFlows|StatementOfChangesInEquity|"
    r"StatementOfComprehensiveIncome)$")
SEG_ROLE_RE = re.compile(
    r"/role/(?:jpcrp/rol_NotesSegmentInformationEtc"
    r"|jpigp/rol_NotesSegmentInformation)"
    r"(?:Type1SemiAnnual|SemiAnnual|Quarterly|CondensedQuarterly|"
    r"CondensedSemiAnnual)?(Consolidated)?FinancialStatements"
    r"(?:IFRS)?-(\d+)$")


def datestr(v):
    if v is None:
        return None
    if hasattr(v, "date") and callable(getattr(v, "date")):
        try:
            return v.date().isoformat()
        except Exception:
            pass
    return v.isoformat() if hasattr(v, "isoformat") else str(v)


def classify(uri, definition):
    # 包括利益計算書は PL と誤判定しない。URI に ComprehensiveIncome を
    # 含み ProfitOrLoss を含まないロールを CI とする。
    if "ComprehensiveIncome" in uri and "ProfitOrLoss" not in uri:
        return "CI"
    text = f"{uri} {definition or ''}"
    for kind, pats in TARGET_PATTERNS:
        if any(p in text for p in pats):
            return kind
    return None


def main():
    zip_path, webcache_dir, out_json = sys.argv[1:4]
    # 第4引数でインスタンスのファイル名を指定できる（複数インスタンス
    # 書類で挿入セットの諸表を抽出するため）。省略時は主セット。
    instance_override = sys.argv[4] if len(sys.argv) > 4 else None
    t0 = time.perf_counter()
    result = {"zip": zip_path, "extractor_version": EXTRACTOR_VERSION,
              "linkroles": [], "textblocks": [], "facts": [],
              "trees": {}, "se_trees": {}, "notes_trees": {},
              "notes_roles_all": [], "segment_trees": {},
              "segment_roles_all": []}

    cntlr = Cntlr.Cntlr(logFileName="logToBuffer")
    cntlr.webCache.cacheDir = webcache_dir
    cntlr.webCache.enabled = True
    cntlr.modelManager.validateDisclosureSystem = False
    cntlr.modelManager.formulaOptions = FormulaOptions()

    with tempfile.TemporaryDirectory() as td:
        with zipfile.ZipFile(zip_path) as zf:
            safe_extract_zip(zf, td)
        inst = None
        if instance_override:
            for root, _dirs, files in os.walk(td):
                if instance_override in files:
                    inst = os.path.join(root, instance_override)
                    break
        if inst is None:
            inst = main_instance_path(td)
        if inst is None:
            for root, _dirs, files in os.walk(td):
                for fn in sorted(files):
                    if fn.endswith(".xbrl") and "asr" in fn:
                        inst = os.path.join(root, fn)
        result["instance"] = os.path.basename(inst)
        model = cntlr.modelManager.load(inst)
        if model is None:
            result["error"] = "load failed"
            json.dump(result, open(out_json, "w", encoding="utf-8"),
                      ensure_ascii=False, indent=1)
            print("load failed")
            return

        roles = {}
        for (arcrole, linkrole, _lq, _aq) in model.baseSets.keys():
            if arcrole == XbrlConst.parentChild and linkrole:
                rt = model.roleTypes.get(linkrole)
                definition = None
                if rt:
                    definition = getattr(rt[0], "definition", None)
                roles[linkrole] = definition
        result["linkroles"] = [
            {"uri": u, "definition": d} for u, d in sorted(roles.items())]
        result["notes_roles_all"] = [
            u for u in sorted(roles) if "/role/jpigp/rol_Notes" in u
            or JPCRP_NOTE_PERIOD_ROLE_RE.search(u)]
        result["segment_roles_all"] = sorted(
            uri for uri in roles if "SegmentInformation" in uri)

        # テキストブロック要素の一覧。米国基準・旧様式 IFRS のように
        # 連結諸表がテキストブロックでしか提出されていない書類の
        # 検出に、生成器が使う。
        if any(fact.concept is None for fact in model.facts):
            raise ValueError("unresolved fact concept (DTS incomplete)")
        result["textblocks"] = sorted({
            fact.concept.qname.localName for fact in model.facts
            if fact.concept.qname.localName.endswith("TextBlock")
        })

        if instance_override:
            # 複数インスタンス書類の各セットの値結合用。要素 + 期間 +
            # 次元 (axis=member) + 値。
            for fact in model.facts:
                if fact.isNil or not fact.isNumeric or fact.context is None:
                    continue
                ctx = fact.context
                if ctx.isInstantPeriod:
                    start = end = datestr(ctx.instantDate)
                elif ctx.isStartEndPeriod:
                    start, end = datestr(ctx.startDatetime), datestr(ctx.endDate)
                else:
                    start = end = None
                dims = []
                for dq, dv in ctx.qnameDims.items():
                    if dv.isExplicit and dv.memberQname is not None:
                        dims.append(f"{dq.localName}={dv.memberQname.localName}")
                    else:
                        dims.append(f"{dq.localName}=typed")
                result["facts"].append({
                    "qname": str(fact.concept.qname),
                    "local": fact.concept.qname.localName,
                    "ns": fact.concept.qname.namespaceURI,
                    "start": start, "end": end,
                    "dims": sorted(dims),
                    "value": str(fact.value),
                })

        def label_of(concept, preferred=None):
            try:
                lab = concept.label(preferredLabel=preferred, lang="ja")
            except Exception:
                lab = None
            if not lab:
                try:
                    lab = concept.label(lang="ja")
                except Exception:
                    lab = None
            return lab

        def walk_rows(uri):
            rs = model.relationshipSet(XbrlConst.parentChild, uri)
            rows = []

            def walk(concept, depth, order, preferred):
                if concept is None:
                    raise ValueError(
                        "unresolved concept in presentation "
                        "linkbase (DTS incomplete)")
                qn = concept.qname
                rows.append({
                    "depth": depth,
                    "order": order,
                    "qname": str(qn),
                    "local": qn.localName,
                    "ns": qn.namespaceURI,
                    "label_ja": label_of(concept, preferred),
                    "abstract": bool(concept.isAbstract),
                    "numeric": bool(getattr(concept, "isNumeric", False)),
                })
                children = rs.fromModelObject(concept)
                children.sort(key=lambda r: (r.order if r.order is not None else 0))
                for rel in children:
                    walk(rel.toModelObject, depth + 1, rel.order, rel.preferredLabel)

            for root in rs.rootConcepts:
                walk(root, 0, None, None)
            return rows

        for uri, definition in sorted(roles.items()):
            kind = classify(uri, definition)
            if kind is not None:
                result["trees"][f"{kind}:{uri}"] = {
                    "kind": kind, "definition": definition,
                    "rows": walk_rows(uri)}
            if (("/role/jppfs/" in uri or "/role/jpigp/" in uri) and (
                    "StatementOfChangesInEquity" in uri
                    or "StatementOfUnitholdersEquity" in uri
                    or "StatementOfMembersEquity" in uri)) or (
                    "/jp/fr/gaap/role/" in uri
                    and "ChangesInNetAssets" in uri):
                # 旧タクソノミ jpfr の SE（株主資本等変動計算書）も
                # se_trees へ入れる。要素名の寄せは生成器側で BS/PL/CF
                # と同じ規則（cte:/asr:）で行う。
                result["se_trees"][uri] = {"rows": walk_rows(uri)}
            m = NOTE_ROLE_RE.search(uri)
            if m:
                result["notes_trees"][uri] = {
                    "kind": KIND_OF[m.group(2)],
                    "basis": "consolidated" if m.group(1)
                    else "non_consolidated",
                    "definition": definition, "rows": walk_rows(uri)}
            else:
                m = JPIGP_NOTE_ROLE_RE.search(uri)
                if m and "SegmentInformation" not in m.group(1):
                    rows = walk_rows(uri)
                    # 節見出しはロールの見出し要素（深さ0の Heading 行）。
                    heading = next(
                        (r for r in rows
                         if r["depth"] == 0
                         and r["local"].endswith("Heading")),
                        None)
                    result["notes_trees"][uri] = {
                        "kind": None,
                        "basis": ("consolidated" if m.group(2)
                                  else "non_consolidated"),
                        "topic": m.group(1),
                        "heading_element": (
                            silver_element(heading["ns"], heading["local"])
                            if heading else None),
                        "heading_label_ja": (
                            heading["label_ja"] if heading else None),
                        "definition": definition, "rows": rows}
            m = SEG_ROLE_RE.search(uri)
            if m:
                result["segment_trees"][uri] = {
                    "basis": "consolidated" if m.group(1)
                    else "non_consolidated",
                    "section": m.group(2),
                    "definition": definition, "rows": walk_rows(uri)}

    # 分類済みロールは表示リンクのアークを持つため、概念が解決
    # できていれば見出し行だけでも行が1つ以上ある。空ツリーは
    # DTS の不完全な読込であり、空のまま生成へ渡さない
    empty = [uri for section in ("trees", "se_trees", "notes_trees",
                                  "segment_trees")
             for uri, tdata in result[section].items()
             if not tdata["rows"]]
    if empty:
        result["error"] = (
            f"dts incomplete: empty tree {empty[0]} "
            f"({len(empty)} trees)")
    result["elapsed_sec"] = round(time.perf_counter() - t0, 2)
    log_counter = Counter()
    for rec in cntlr.logHandler.logRecordBuffer:
        log_counter[(rec.messageCode or "(no code)", rec.levelname)] += 1
    result["log"] = [
        {"code": c, "level": lv, "count": n}
        for (c, lv), n in sorted(log_counter.items())][:30]
    with open(out_json, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=1)
    print(f"linkroles={len(result['linkroles'])} "
          f"trees={len(result['trees'])} se={len(result['se_trees'])} "
          f"notes={len(result['notes_trees'])} "
          f"segments={len(result['segment_trees'])} "
          f"facts={len(result['facts'])} elapsed={result['elapsed_sec']}s")


if __name__ == "__main__":
    main()
