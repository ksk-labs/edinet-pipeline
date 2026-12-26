"""既存の個別ファイルを月次包みへ詰める (移行用、削除は含めない)。

対象は raw (raw/edinet/YYYY/MM/ 配下) と statements-doc
(statements/doc/YYYY-MM/ 配下) の1か月分。部材をダウンロードして
月次包み (packs/<kind>/YYYY/MM/month.tar) と月次索引
(packs/index/<kind>-YYYY-MM.jsonl) を作り、原本 sha256 と全件
照合してからアップロードし、読み戻して再照合する。個別ファイルの
削除はここでは行わない (照合結果をユーザーへ示し確認を得てから
別途行う。docs/2026-12-26-hf-pack-design.md)。

既存の月次包み・索引がある場合は中身を引き継いで統合する。
包みにだけある部材 (生成側が包みへ直接書いた分など) を上書きで
失わないためである。同じ path で個別ファイルと包み部材の内容が
食い違う場合は、どちらが正か決められないため例外で止める。
一覧にある包み・索引を取得できない場合も例外で止める。
再実行は冪等で、既存の包み・索引が作るものと一致すれば
再アップロードしない。

所要時間と包みサイズを summary (JSON) へ記録し、1か月実測の
材料にする。作業ディレクトリのピーク使用量を抑えるため、包みの
構築・照合後は部材の写しを、アップロード後はローカル包みを
消してから読み戻す (原本 sha256 は保持する)。
"""
import argparse
import json
import os
import re
import shutil
import sys
import time

from huggingface_hub import CommitOperationAdd, HfApi, hf_hub_download
from huggingface_hub.errors import EntryNotFoundError

from . import pack
from .hf_sync import _with_retry

DEFAULT_REPO = "Yoshi-Dai/financial-lakehouse-v2"
_MONTH_RE = re.compile(r"^\d{4}-\d{2}$")


def target_prefix(kind, month):
    """対象接頭辞。kind は raw / statements-doc。"""
    if kind == "raw":
        return f"raw/edinet/{month[:4]}/{month[5:7]}/"
    if kind == "statements-doc":
        return f"statements/doc/{month}/"
    raise ValueError(f"未知の kind です: {kind}")


def _list_targets(api, repo, prefix):
    """接頭辞配下のファイル一覧を path -> size で返す。"""
    items = _with_retry(
        "list_repo_tree",
        lambda: list(api.list_repo_tree(
            repo, path_in_repo=prefix.rstrip("/"), recursive=True,
            repo_type="dataset")))
    found = {}
    for item in items:
        path = getattr(item, "path", None)
        size = getattr(item, "size", None)
        if path and size is not None and path.startswith(prefix):
            found[path] = size
    return found


def _existing_paths(api, repo, paths):
    infos = _with_retry(
        "get_paths_info",
        lambda: api.get_paths_info(repo, paths, repo_type="dataset"))
    return {info.path for info in infos}


def _download(repo, path, local_dir, force=False):
    """HF 上のファイルを落としてローカルパスを返す。無ければ None。"""
    try:
        return _with_retry(
            f"download {path}",
            lambda: hf_hub_download(
                repo_id=repo, filename=path, repo_type="dataset",
                local_dir=local_dir, force_download=force))
    except EntryNotFoundError:
        return None


def _pack_size_estimate(sizes):
    """tar の見込みサイズ (部材ヘッダ512+512境界への詰め+終端1024)。"""
    return sum(512 + -(-size // 512) * 512 for size in sizes) + 1024


def run(kind, month, dry_run=True, repo=DEFAULT_REPO, api=None,
        work_dir="work/pack-existing"):
    """1か月分を詰める。dry_run では件数・総バイト・見込みだけ返す。"""
    if not _MONTH_RE.match(month or ""):
        raise ValueError(f"month は YYYY-MM で指定してください: {month}")
    prefix = target_prefix(kind, month)
    pack_repo_path = pack.pack_path(kind, month)
    index_repo_path = pack.index_path(kind, month)
    api = api or HfApi()
    started = time.monotonic()
    targets = _list_targets(api, repo, prefix)
    existing = _existing_paths(api, repo,
                               [pack_repo_path, index_repo_path])
    summary = {
        "kind": kind, "month": month, "dry_run": dry_run,
        "prefix": prefix, "pack": pack_repo_path,
        "index": index_repo_path,
        "members": len(targets),
        "total_bytes": sum(targets.values()),
        "pack_size_estimate": _pack_size_estimate(targets.values()),
        "existing_pack": pack_repo_path in existing,
        "existing_index": index_repo_path in existing,
        "uploaded": False, "verified": False,
    }
    if dry_run:
        summary["elapsed_sec"] = round(time.monotonic() - started, 3)
        return summary
    if not targets and pack_repo_path not in existing:
        raise ValueError(f"対象がありません: {prefix}")

    work_dir = os.path.abspath(work_dir)
    downloads = os.path.join(work_dir, "downloads")
    os.makedirs(downloads, exist_ok=True)

    # 既存包み・索引の引き継ぎ。一覧にあるのに取得できない場合は
    # 上書きで部材・索引行を失わないよう例外で止める。
    members = {}
    original_sha = {}
    existing_pack_local = None
    if pack_repo_path in existing:
        existing_pack_local = _download(repo, pack_repo_path, downloads)
        if not existing_pack_local:
            raise RuntimeError(
                "existing pack listed but not downloadable: "
                f"{pack_repo_path}")
        members = pack.extract_pack_file(
            existing_pack_local, os.path.join(work_dir, "existing"))
        for path, local in members.items():
            original_sha[path] = pack.sha256_file(local)
    summary["carried_members"] = len(members)
    index_rows = []
    existing_index_bytes = None
    if index_repo_path in existing:
        local = _download(repo, index_repo_path, downloads)
        if not local:
            raise RuntimeError(
                "existing pack index listed but not downloadable: "
                f"{index_repo_path}")
        with open(local, "rb") as f:
            existing_index_bytes = f.read()
        index_rows = pack.parse_index(existing_index_bytes)

    # 部材のダウンロードと原本 sha256 の記録。
    download_started = time.monotonic()
    for path in sorted(targets):
        local = _download(repo, path, downloads)
        if not local:
            raise RuntimeError(f"target listed but not downloadable: "
                               f"{path}")
        if os.path.getsize(local) != targets[path]:
            raise RuntimeError(f"size mismatch: {path}")
        sha = pack.sha256_file(local)
        if path in original_sha and original_sha[path] != sha:
            raise RuntimeError(
                f"individual file and pack member differ: {path}")
        original_sha[path] = sha
        members[path] = local
    summary["download_sec"] = round(time.monotonic() - download_started, 3)
    summary["packed_members"] = len(members)

    # 包みの構築と原本との全件照合 (集合・サイズ・sha256・offset)。
    build_started = time.monotonic()
    pack_local = os.path.join(work_dir, "pack.tar")
    rows = pack.build_pack_file(members, pack_repo_path, pack_local)
    if {r["path"]: r["sha256"] for r in rows} != original_sha:
        raise RuntimeError("pack members differ from originals")
    if not pack.verify_pack_file(pack_local, rows):
        raise RuntimeError(f"pack verify failed: {pack_repo_path}")
    merged_rows = pack.merge_index(index_rows, rows)
    index_bytes = pack.index_bytes(merged_rows)
    pack_sha = pack.sha256_file(pack_local)
    summary["build_sec"] = round(time.monotonic() - build_started, 3)
    summary["pack_size"] = os.path.getsize(pack_local)
    summary["index_size"] = len(index_bytes)
    existing_pack_sha = (pack.sha256_file(existing_pack_local)
                         if existing_pack_local else None)
    # 部材の写しは照合済みのため消し、読み戻し分の空きを作る。
    shutil.rmtree(downloads, ignore_errors=True)
    shutil.rmtree(os.path.join(work_dir, "existing"), ignore_errors=True)

    already = (existing_pack_sha == pack_sha
               and existing_index_bytes == index_bytes)
    if already:
        # 既存の包み・索引が作るものと一致する。再アップロード
        # せず、読み戻し照合へ進む (冪等)。
        summary["already_packed"] = True
    else:
        index_local = os.path.join(work_dir, "index.jsonl")
        with open(index_local, "wb") as f:
            f.write(index_bytes)
        upload_started = time.monotonic()
        _with_retry(
            "pack_existing commit",
            lambda: api.create_commit(
                repo_id=repo, repo_type="dataset",
                operations=[
                    CommitOperationAdd(path_in_repo=pack_repo_path,
                                       path_or_fileobj=pack_local),
                    CommitOperationAdd(path_in_repo=index_repo_path,
                                       path_or_fileobj=index_local),
                ],
                commit_message=f"pack existing {kind} {month}"))
        summary["upload_sec"] = round(
            time.monotonic() - upload_started, 3)
        summary["uploaded"] = True
    # ローカル包みを消してから読み戻し、置かれた実物で再照合する。
    os.remove(pack_local)
    readback_started = time.monotonic()
    readback_dir = os.path.join(work_dir, "readback")
    remote_pack = _download(repo, pack_repo_path, readback_dir,
                            force=True)
    remote_index = _download(repo, index_repo_path, readback_dir,
                             force=True)
    if not remote_pack or not remote_index:
        raise RuntimeError("packed files not readable after upload")
    with open(remote_index, "rb") as f:
        remote_rows = pack.parse_index(f.read())
    key = lambda r: (r["path"], r["pack"], r["offset"], r["size"],
                     r["sha256"])
    if sorted(map(key, remote_rows)) != sorted(map(key, merged_rows)):
        raise RuntimeError("remote index differs from local")
    if pack.sha256_file(remote_pack) != pack_sha:
        raise RuntimeError("remote pack differs from local")
    # 月次索引は日次包み (discovery・reacquire) の行と共有のため、
    # 読み戻し照合は月次包みを指す行だけに絞る。索引全体の整合は
    # 上の remote_rows と merged_rows の一致確認で見ている。
    month_rows = [r for r in remote_rows if r["pack"] == pack_repo_path]
    if not pack.verify_pack_file(remote_pack, month_rows):
        raise RuntimeError("remote pack verification failed")
    summary["readback_sec"] = round(time.monotonic() - readback_started, 3)
    summary["verified"] = True
    summary["elapsed_sec"] = round(time.monotonic() - started, 3)
    return summary


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="既存の個別ファイルを月次包みへ詰める (削除なし)")
    ap.add_argument("--kind", required=True,
                    choices=("raw", "statements-doc"))
    ap.add_argument("--month", required=True, help="対象月 YYYY-MM")
    ap.add_argument("--dry-run", action=argparse.BooleanOptionalAction,
                    default=True,
                    help="件数・総バイト・見込みだけ出す (既定)")
    ap.add_argument("--repo", default=DEFAULT_REPO)
    ap.add_argument("--work-dir", default="work/pack-existing")
    args = ap.parse_args(argv)
    summary = run(args.kind, args.month, dry_run=args.dry_run,
                  repo=args.repo, work_dir=args.work_dir)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
