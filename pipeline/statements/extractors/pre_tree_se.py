"""工程3 生成器用: 株主資本等変動計算書 (SE) ロールのツリー抽出。

pre_tree_all.py の SE 版。BS/PL/CF ではなく StatementOfChangesInEquity / StatementOfUnitholdersEquity
ロールだけを抽出する（生成器の対象外だった表の項目集合を得るため）。

使い方: pre_tree_se.py <zip_path> <webcache_dir> <out_json>
"""
import json
import os
import re
import sys
import tempfile
import time
import zipfile

from arelle import Cntlr, XbrlConst
from arelle.ModelFormulaObject import FormulaOptions

try:
    from .common import safe_extract_zip
except ImportError:  # スクリプトとして直接実行された場合
    from common import safe_extract_zip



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
    result = {"zip": zip_path, "trees": {}, "se_roles_all": [],
              "se_version": 2}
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
            json.dump(result, open(out_json, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
            print("load failed")
            return
        result["se_roles_all"] = sorted({
            linkrole for (arcrole, linkrole, _lq, _aq) in model.baseSets.keys()
            if arcrole == XbrlConst.parentChild and linkrole
            and ("/role/jppfs/" in linkrole or "/role/jpigp/" in linkrole)})
        for (arcrole, linkrole, _lq, _aq) in model.baseSets.keys():
            if arcrole != XbrlConst.parentChild or not linkrole:
                continue
            if "StatementOfChangesInEquity" not in linkrole \
                    and "StatementOfUnitholdersEquity" not in linkrole \
                    and "StatementOfMembersEquity" not in linkrole:
                continue
            if "/role/jppfs/" not in linkrole and "/role/jpigp/" not in linkrole:
                continue
            rs = model.relationshipSet(XbrlConst.parentChild, linkrole)
            rows = []

            def walk(concept, depth, order, preferred):
                qn = concept.qname
                try:
                    lab = concept.label(preferredLabel=preferred, lang="ja")
                except Exception:
                    lab = None
                if not lab:
                    try:
                        lab = concept.label(lang="ja")
                    except Exception:
                        lab = None
                rows.append({
                    "depth": depth, "order": order, "qname": str(qn),
                    "local": qn.localName, "ns": qn.namespaceURI,
                    "label_ja": lab, "abstract": bool(concept.isAbstract),
                })
                children = rs.fromModelObject(concept)
                children.sort(key=lambda r: (r.order if r.order is not None else 0))
                for rel in children:
                    walk(rel.toModelObject, depth + 1, rel.order, rel.preferredLabel)

            for root in rs.rootConcepts:
                walk(root, 0, None, None)
            result["trees"][linkrole] = {"rows": rows}
    result["elapsed_sec"] = round(time.perf_counter() - t0, 2)
    with open(out_json, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=1)
    print(f"SE trees={list(result['trees'].keys())} elapsed={result['elapsed_sec']}s")


if __name__ == "__main__":
    main()
