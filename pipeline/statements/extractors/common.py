"""抽出器と生成器の共通定義（定義の正本はここだけ）。"""
import re
import os
import shutil


def safe_extract_zip(zf, dest):
    """zip の各項目を dest 配下だけへ展開する。

    絶対パスや ``..`` で dest の外を指す項目は拒否する。提出者 zip は
    外部入力のため、展開先の境界をここで強制する。同名項目が重複する
    場合は先に現れたものを正とし、後のものは捨てる。実例
    （2026-12-16 実測）では、再梱包時に生成インスタンスが二重に
    追加され、後のものは同梱画像への参照が欠けていた。数値の正しさは
    生成側の Silver 照合と完全性検証が担保し、食い違えば partial に
    落ちるため、先勝ちでも誤読にはならない。
    """
    root = os.path.realpath(dest)
    seen = set()
    for info in zf.infolist():
        name = info.filename.replace("\\", "/")
        if not name or name.endswith("/"):
            continue
        target = os.path.realpath(os.path.join(root, name))
        if os.path.commonpath([root, target]) != root:
            raise ValueError(f"zip entry escapes destination: {info.filename}")
        if target in seen:
            continue
        seen.add(target)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with zf.open(info) as src, open(target, "wb") as dst:
            shutil.copyfileobj(src, dst)


def silver_element(ns, local):
    """要素の名前空間とローカル名を Silver の element 表記へ寄せる。

    提出者拡張名前空間は企業分が Eコード、ファンド分が fund_code
    （Gコード）で、Silver はどちらもコード接頭辞で格納する（実測）。
    """
    for family in ("jppfs", "jpigp", "jpcrp", "jpdei"):
        if f"/{family}/" in ns:
            return f"{family}_cor:{local}"
    m = re.search(r"/(?:asr|drs)/(?:\d+/)?([EG]\d+-\d+)/", ns)
    return f"{m.group(1)}:{local}" if m else local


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


def main_instance_path(td):
    """manifest_PublicDoc.xml の先頭インスタンス（主セット）のパスを返す。

    複数インスタンス書類では追加セットではなく主セットを読む。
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
