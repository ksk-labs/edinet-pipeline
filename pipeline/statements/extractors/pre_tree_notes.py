"""工程3 生成器用: 財務諸表の注記ロールのツリー抽出 + 全ロールの要素帰属。

使い方: pre_tree_notes.py <zip_path> <webcache_dir> <out_json>

- 対象ロールは次の2群:
  (1) jpcrp の財務諸表注記ロールのうち、本体表に対応する5種:
      rol_Notes{Consolidated}{BalanceSheet, StatementOfIncome,
      StatementOfCashFlows, StatementOfChangesInEquity,
      StatementOfComprehensiveIncome}。
      セグメント情報・会計方針等の注記ロールは対象外（生成器の範囲外）。
  (2) jpigp のトピック別注記ロール
      rol_Notes{トピック}ConsolidatedFinancialStatementsIFRS
      （IFRS の注記。節見出しの TextBlock は無く、ロール自体が節。
      注記は本体表へ付けず独立した節として保持するため、トピックと
      本体表の対応付けは行わない。セグメント情報のトピックは
      セグメント経路の担当のため除く。
- あわせて、全リンクロールについて非抽象要素の一覧 (element_roles) と、
  jpigp の注記ロール全件の一覧 (notes_roles_all) を出力する。後者は
  生成器の期待表判定（対象パターンに合わない jpigp 注記ロールの検出）に
  使う。前者は完全性検証が「どのロールにも属さない事実」や「財務諸表の
  注記でない他セクションの事実」を分類するために使う。
- ラベルは pre_tree_all.py と同じく書類自身の DTS から取る。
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

NOTE_ROLE_RE = re.compile(
    r"/role/jpcrp/rol_Notes(Consolidated)?"
    r"(BalanceSheet|StatementOfIncome|StatementOfCashFlows|"
    r"StatementOfChangesInEquity|StatementOfComprehensiveIncome)$")
KIND_OF = {"BalanceSheet": "BS", "StatementOfIncome": "PL",
           "StatementOfCashFlows": "CF", "StatementOfChangesInEquity": "SE",
           "StatementOfComprehensiveIncome": "CI"}
# jpigp のトピック別注記ロール。IFRS の注記は jpcrp の「〜関係」
# ロールには無く、トピック単位のロールに分かれる（2026-12-12 実測）。
# 連結は ...ConsolidatedFinancialStatementsIFRS、個別は Consolidated
# なしの形。トピックの列挙はせず、形に合う全ロールを抽出する。
JPIGP_NOTE_ROLE_RE = re.compile(
    r"/role/jpigp/rol_Notes(.+?)(Consolidated)?FinancialStatementsIFRS$")


def main():
    zip_path, webcache_dir, out_json = sys.argv[1:4]
    t0 = time.perf_counter()
    result = {"zip": zip_path, "trees": {}, "element_roles": {},
              "notes_roles_all": [], "notes_version": 4}

    cntlr = Cntlr.Cntlr(logFileName="logToBuffer")
    cntlr.webCache.cacheDir = webcache_dir
    cntlr.webCache.enabled = True
    cntlr.modelManager.validateDisclosureSystem = False
    cntlr.modelManager.formulaOptions = FormulaOptions()

    with tempfile.TemporaryDirectory() as td:
        with zipfile.ZipFile(zip_path) as zf:
            safe_extract_zip(zf, td)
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
            rs = model.relationshipSet(XbrlConst.parentChild, uri)
            elements = set()
            rows = []

            def walk(concept, depth, order, preferred):
                qn = concept.qname
                if not concept.isAbstract:
                    elements.add(silver_element(qn.namespaceURI, qn.localName))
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
            result["element_roles"][uri] = sorted(elements)
            if "/role/jpigp/rol_Notes" in uri:
                # 期待表判定用: jpigp 注記ロールの全件（対象パターンに
                # 合わないものも含む。生成器が無音の欠けを検出する）。
                result["notes_roles_all"].append(uri)
            m = NOTE_ROLE_RE.search(uri)
            if m:
                kind = KIND_OF[m.group(2)]
                basis = "consolidated" if m.group(1) else "non_consolidated"
                result["trees"][uri] = {
                    "kind": kind, "basis": basis,
                    "definition": definition, "rows": rows}
                continue
            m = JPIGP_NOTE_ROLE_RE.search(uri)
            if m and "SegmentInformation" not in m.group(1):
                topic = m.group(1)
                # 節見出しはロールの見出し要素（深さ0の Heading 行）。
                heading = next(
                    (r for r in rows
                     if r["depth"] == 0 and r["local"].endswith("Heading")),
                    None)
                result["trees"][uri] = {
                    "kind": None,
                    "basis": ("consolidated" if m.group(2)
                              else "non_consolidated"),
                    "topic": topic,
                    "heading_element": (
                        silver_element(heading["ns"], heading["local"])
                        if heading else None),
                    "heading_label_ja": (
                        heading["label_ja"] if heading else None),
                    "definition": definition, "rows": rows}

    result["elapsed_sec"] = round(time.perf_counter() - t0, 2)
    log_counter = Counter()
    for rec in cntlr.logHandler.logRecordBuffer:
        log_counter[(rec.messageCode or "(no code)", rec.levelname)] += 1
    result["log"] = [
        {"code": c, "level": lv, "count": n}
        for (c, lv), n in sorted(log_counter.items())][:30]
    with open(out_json, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=1)
    print(f"note_trees={list(result['trees'].keys())} "
          f"roles={len(result['element_roles'])} elapsed={result['elapsed_sec']}s")


if __name__ == "__main__":
    main()
