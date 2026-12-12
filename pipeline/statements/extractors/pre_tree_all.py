"""工程3 生成器用: BS・PL・CF の全ロール対応ツリー抽出 + 事実の完全な次元情報。

使い方: pre_tree_all.py <zip_path> <webcache_dir> <out_json>
- pre_tree.py の一般化。対象ロールは BS / PL / CI / CF を抽出するが、
  全リンクロールの一覧も結果に含める。
- 分類には IFRS (jpigp) のロール名も含める: 財政状態計算書
  (FinancialPosition) を BS、損益計算書 (ProfitOrLoss) を PL とする (F7)。
  包括利益計算書 (ComprehensiveIncome) は CI とする。ただし URI に
  ProfitOrLoss を含む合算様式（損益及び包括利益計算書）は PL とする。
- 事実は axis=member 形式の次元情報を保持する (連結/個別の切り分け確認用)。
- textblocks: テキストブロック要素 (〜TextBlock) の一覧も結果に含める。
  連結諸表がテキストブロックでしか提出されていない書類の検出用。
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
    from .common import safe_extract_zip
except ImportError:  # スクリプトとして直接実行された場合
    from common import safe_extract_zip

TARGET_PATTERNS = [
    ("BS", ("BalanceSheet", "FinancialPosition", "貸借対照表", "財政状態計算書")),
    ("PL", ("StatementOfIncome", "ProfitOrLoss", "損益計算書")),
    ("CF", ("StatementOfCashFlows", "CashFlows", "キャッシュ・フロー")),
]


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



def main_instance_path(td):
    """manifest_PublicDoc.xml の先頭インスタンス（主セット）のパスを返す。

    複数インスタンス書類（ファミリーファンド等で主セット以外の諸表
    セットを含む書類）では、追加セットではなく主セットの諸表を読む。
    manifest が無い・読めない場合は None（従来の選択に落とす）。
    """
    for root, _dirs, files in os.walk(td):
        if "manifest_PublicDoc.xml" in files:
            try:
                x = open(os.path.join(root, "manifest_PublicDoc.xml"),
                         encoding="utf-8").read()
            except Exception:
                return None
            m = re.search(r'<instance[^>]*preferredFilename="([^"]+\.xbrl)"', x)
            if m:
                p = os.path.join(root, m.group(1))
                if os.path.exists(p):
                    return p
            return None
    return None


def main():
    zip_path, webcache_dir, out_json = sys.argv[1:4]
    # 第4引数でインスタンスのファイル名を指定できる（複数インスタンス
    # 書類で挿入セットの諸表を抽出するため）。省略時は主セット。
    instance_override = sys.argv[4] if len(sys.argv) > 4 else None
    t0 = time.perf_counter()
    result = {"zip": zip_path, "linkroles": [], "trees": {}, "facts": []}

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
            json.dump(result, open(out_json, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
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

        # テキストブロック要素の一覧（数値でない事実も含む全事実から）。
        # 米国基準・旧様式 IFRS のように連結諸表がテキストブロックでしか
        # 提出されていない書類の検出に、生成器が使う。
        result["textblocks"] = sorted({
            fact.concept.qname.localName for fact in model.facts
            if fact.concept.qname.localName.endswith("TextBlock")
        })

        # 事実: 要素 + 期間 + 次元 (axis=member) + 値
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

        for uri, definition in sorted(roles.items()):
            kind = classify(uri, definition)
            if kind is None:
                continue
            rs = model.relationshipSet(XbrlConst.parentChild, uri)
            rows = []

            def walk(concept, depth, order, preferred):
                qn = concept.qname
                rows.append({
                    "depth": depth,
                    "order": order,
                    "qname": str(qn),
                    "local": qn.localName,
                    "ns": qn.namespaceURI,
                    "label_ja": label_of(concept, preferred),
                    "abstract": bool(concept.isAbstract),
                })
                children = rs.fromModelObject(concept)
                children.sort(key=lambda r: (r.order if r.order is not None else 0))
                for rel in children:
                    walk(rel.toModelObject, depth + 1, rel.order, rel.preferredLabel)

            for root in rs.rootConcepts:
                walk(root, 0, None, None)
            key = f"{kind}:{uri}"
            result["trees"][key] = {"kind": kind, "definition": definition, "rows": rows}

    result["elapsed_sec"] = round(time.perf_counter() - t0, 2)
    log_counter = Counter()
    for rec in cntlr.logHandler.logRecordBuffer:
        log_counter[(rec.messageCode or "(no code)", rec.levelname)] += 1
    result["log"] = [
        {"code": c, "level": lv, "count": n}
        for (c, lv), n in sorted(log_counter.items())][:30]
    with open(out_json, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=1)
    print(f"linkroles={len(result['linkroles'])} trees={list(result['trees'].keys())} "
          f"facts={len(result['facts'])} elapsed={result['elapsed_sec']}s")


if __name__ == "__main__":
    main()
