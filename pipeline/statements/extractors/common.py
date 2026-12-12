"""抽出器共通の zip 展開。"""
import os
import shutil


def safe_extract_zip(zf, dest):
    """zip の各項目を dest 配下だけへ展開する。

    絶対パスや ``..`` で dest の外を指す項目は拒否する。提出者 zip は
    外部入力のため、展開先の境界をここで強制する。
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
            raise ValueError(f"duplicate zip entry: {info.filename}")
        seen.add(target)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with zf.open(info) as src, open(target, "wb") as dst:
            shutil.copyfileobj(src, dst)
