"""原本等を月・日単位の包み (tar) へ詰める基盤。

HF v2 が100万ファイル上限に達し、書類1件=1ファイルでは数十年
運営できないため、原本は包み1ファイルへ詰め、索引で引く。
包みは無圧縮 tar で、部材は元の repo パスを名前としてそのまま
入れる。索引は月ごとに1ファイル (jsonl、上書き) で、各行は
path・pack・offset・size・sha256 を持つ。読み出しは索引を引いて
包みへ Range 取得し、sha256 で照合する。索引や部材が無ければ
従来の個別ファイルへフォールバックする (移行中の二重読み)。
"""
import hashlib
import io
import json
import os
import tarfile
import urllib.request

HF_BASE = "https://huggingface.co/datasets/{repo}/resolve/main/{path}"


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def pack_path(kind, day):
    """包みの repo パス。day は YYYY-MM-DD (日次) か YYYY-MM (月次)。"""
    y, m = day[:4], day[5:7]
    name = day[8:10] if len(day) == 10 else "month"
    return f"packs/{kind}/{y}/{m}/{name}.tar"


def index_path(kind, month):
    return f"packs/index/{kind}-{month}.jsonl"


def build_pack(members, pack_repo_path):
    """members (path -> bytes) から包みと索引行を作る。

    戻り値は (包みの bytes, 索引行の list)。部材は path 順に詰め、
    同じ入力からは同じ包みになる (冪等)。offset は包み内での
    部材データ開始位置で、Range 取得に使う。
    """
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for path in sorted(members):
            data = members[path]
            info = tarfile.TarInfo(path)
            info.size = len(data)
            info.mtime = 0
            tar.addfile(info, io.BytesIO(data))
    blob = buf.getvalue()
    rows = []
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:") as tar:
        for info in tar.getmembers():
            if info.isfile():
                rows.append({
                    "path": info.name, "pack": pack_repo_path,
                    "offset": info.offset_data, "size": info.size,
                    "sha256": sha256_bytes(members[info.name]),
                })
    return blob, rows


def read_pack(data):
    """包みの bytes を path -> bytes へ展開し、各部材を返す。"""
    members = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as tar:
        for info in tar.getmembers():
            if info.isfile():
                members[info.name] = tar.extractfile(info).read()
    return members


def verify_pack(data, rows):
    """包みの中身が索引行と全件一致するか照合する。

    部材の集合・サイズ・sha256 がすべて一致すれば True。
    個別ファイル削除の前提条件はこの照合の合格である。
    """
    members = read_pack(data)
    if len(rows) != len({r["path"] for r in rows}):
        return False
    if set(members) != {r["path"] for r in rows}:
        return False
    for r in rows:
        body = members[r["path"]]
        if len(body) != r["size"] or sha256_bytes(body) != r["sha256"]:
            return False
        if data[r["offset"]:r["offset"] + r["size"]] != body:
            return False
    return True


def merge_index(old_rows, new_rows):
    """索引行を path 単位で統合する (新しい行が勝つ)。"""
    by_path = {r["path"]: r for r in old_rows}
    by_path.update({r["path"]: r for r in new_rows})
    return [by_path[p] for p in sorted(by_path)]


def index_bytes(rows):
    return "".join(
        json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n"
        for r in rows).encode("utf-8")


def parse_index(data):
    return [json.loads(line) for line in data.decode("utf-8").splitlines()
            if line.strip()]


def fetch_range(repo, path, offset, size, opener=None):
    """包みから部材の範囲だけを取得する。"""
    url = HF_BASE.format(repo=repo, path=path)
    req = urllib.request.Request(
        url, headers={"Range": f"bytes={offset}-{offset + size - 1}"})
    open_fn = opener or urllib.request.urlopen
    with open_fn(req) as resp:
        return resp.read()


def fetch_member(repo, row, opener=None):
    """索引行から部材を取得し、sha256 照合して返す。"""
    if row["size"] == 0:
        body = b""
    else:
        body = fetch_range(repo, row["pack"], row["offset"], row["size"],
                           opener=opener)
    if len(body) != row["size"] or sha256_bytes(body) != row["sha256"]:
        raise ValueError(f"pack member mismatch: {row['path']}")
    return body


def month_of_path(path):
    """raw/edinet/YYYY/MM/DD/... 形式のパスから YYYY-MM を返す。"""
    parts = path.split("/")
    if len(parts) >= 5 and parts[0] == "raw":
        return f"{parts[2]}-{parts[3]}"
    return None
