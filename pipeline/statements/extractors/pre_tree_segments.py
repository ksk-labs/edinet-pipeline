"""工程3 生成器用: セグメント注記ロールのツリーと軸メンバーの抽出。

使い方: pre_tree_segments.py <zip_path> <webcache_dir> <out_json>

- 対象ロールは jpcrp のセグメント情報注記ロール
  rol_NotesSegmentInformationEtc{Consolidated}FinancialStatements-NN と、
  IFRS の jpigp のセグメント情報注記ロール
  rol_NotesSegmentInformation{Consolidated}FinancialStatementsIFRS-NN の全て。
  IFRS でも軸・メンバーは jpcrp の OperatingSegmentsAxis 共通で、
  指標行が jpigp 要素になる（2026-12-12 実測: プリモ・マテリアル）。
  あわせて、セグメント情報を含むロール URI の全一覧
  (segment_roles_all) を出し、対象パターンに合わないロールがある場合は
  生成器側で理由コードつき partial にして無音で欠けないようにする。
  -01 は概要テキスト、-02 がセグメント表本体（売上高・利益・資産等の指標行と
  OperatingSegmentsAxis のメンバー列）、-03 は関連情報（製品・地域・主要顧客。
  ほぼ TextBlock）、-04 以降は減損・のれん等のセグメント別内訳。
  単一セグメントの会社は -01 に DescriptionOfFactThatCompanysBusiness
  ComprisesSingleSegment を持ち、-02 が存在しない。
- あわせて、OperatingSegmentsAxis を持つ全事実について
  (要素, メンバー, 期間) の一覧を出す。Silver の dimension 文字列との
  対応付けの確認と、セグメント注記以外のセクション（従業員・設備投資等）に
  属するセグメント次元つき事実の切り分けに使う。
- メンバーの日本語ラベルは書類自身の DTS から取る（辞書は使わない）。
  報告セグメント名は提出者拡張タクソノミのメンバー要素であり、その
  ラベルが有報どおりのセグメント名になる。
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

SEG_ROLE_RE = re.compile(
    r"/role/(?:jpcrp/rol_NotesSegmentInformationEtc"
    r"|jpigp/rol_NotesSegmentInformation)"
    r"(Consolidated)?FinancialStatements(?:IFRS)?-(\d+)$")


def silver_element(ns, local):
    if "/jppfs/" in ns:
        return f"jppfs_cor:{local}"
    if "/jpigp/" in ns:
        return f"jpigp_cor:{local}"
    if "/jpcrp/" in ns:
        return f"jpcrp_cor:{local}"
    if "/jpdei/" in ns:
        return f"jpdei_cor:{local}"
    m = re.search(r"/(?:asr|drs)/(?:\d+/)?([EG]\d+-\d+)/", ns)
    if m:
        return f"{m.group(1)}:{local}"
    return local


def silver_member(ns, local):
    """Silver の dimension 文字列に現れるメンバー表記に寄せる。

    標準メンバーは jpcrp_cor:ReportableSegmentsMember の形、提出者拡張
    メンバーは jpcrp030000-asr_E01031-000:ChinaReportableSegmentsMember
    の形で Silver に入っている（実測）。
    """
    m = re.search(r"/(jp[a-z]+\d*)/(asr|drs)/.*?/([EG]\d+-\d+)/", ns)
    if m:
        return f"{m.group(1)}-{m.group(2)}_{m.group(3)}:{local}"
    return silver_element(ns, local)


def datestr(v):
    if v is None:
        return None
    if hasattr(v, "date") and callable(getattr(v, "date")):
        try:
            return v.date().isoformat()
        except Exception:
            pass
    return v.isoformat() if hasattr(v, "isoformat") else str(v)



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
    t0 = time.perf_counter()
    result = {"zip": zip_path, "trees": {}, "segment_facts": [],
              "segments_version": 3,
              "members": {}, "segment_roles_all": []}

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

        result["segment_roles_all"] = sorted(
            uri for uri in roles if "SegmentInformation" in uri)
        for uri, definition in sorted(roles.items()):
            m = SEG_ROLE_RE.search(uri)
            if not m:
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
            result["trees"][uri] = {
                "basis": "consolidated" if m.group(1) else "non_consolidated",
                "section": m.group(2),
                "definition": definition, "rows": rows}

        # OperatingSegmentsAxis を持つ事実と、そのメンバーのラベル。
        for fact in model.facts:
            if fact.isNil or not fact.isNumeric or fact.context is None:
                continue
            ctx = fact.context
            seg_member = None
            other_dims = []
            for dq, dv in ctx.qnameDims.items():
                if not (dv.isExplicit and dv.memberQname is not None):
                    other_dims.append(f"{dq.localName}=typed")
                    continue
                if dq.localName == "OperatingSegmentsAxis":
                    seg_member = dv.memberQname
                else:
                    other_dims.append(f"{dq.localName}={dv.memberQname.localName}")
            if seg_member is None:
                continue
            if ctx.isInstantPeriod:
                start = end = datestr(ctx.instantDate)
            elif ctx.isStartEndPeriod:
                start, end = datestr(ctx.startDatetime), datestr(ctx.endDate)
            else:
                start = end = None
            member_key = silver_member(seg_member.namespaceURI,
                                       seg_member.localName)
            result["segment_facts"].append({
                "element": silver_element(fact.concept.qname.namespaceURI,
                                          fact.concept.qname.localName),
                "member": member_key,
                "start": start, "end": end,
                "other_dims": sorted(other_dims),
                "value": str(fact.value),
            })
            if member_key not in result["members"]:
                concept = model.qnameConcepts.get(seg_member)
                result["members"][member_key] = {
                    "local": seg_member.localName,
                    "ns": seg_member.namespaceURI,
                    "label_ja": label_of(concept) if concept is not None else None,
                }

    result["elapsed_sec"] = round(time.perf_counter() - t0, 2)
    log_counter = Counter()
    for rec in cntlr.logHandler.logRecordBuffer:
        log_counter[(rec.messageCode or "(no code)", rec.levelname)] += 1
    result["log"] = [
        {"code": c, "level": lv, "count": n}
        for (c, lv), n in sorted(log_counter.items())][:30]
    with open(out_json, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=1)
    print(f"segment_trees={list(result['trees'].keys())} "
          f"segment_facts={len(result['segment_facts'])} "
          f"members={len(result['members'])} elapsed={result['elapsed_sec']}s")


if __name__ == "__main__":
    main()
