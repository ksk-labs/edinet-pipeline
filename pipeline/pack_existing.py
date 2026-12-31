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
材料にする。包みと索引の状態確認・引き継ぎ統合・原本 sha256 照合・
原子的コミット・読み戻し再照合は HfPackStore に委譲する。
(downloads/ の個別ファイルは commit() 内の包み構築で参照するため、
commit() 完了後の finally で削除する。読み戻し時は HfPackStore が
ローカルの pack.tar を先に消してから取得するため、ピーク消費を抑え
つつも構築中は downloads/ が残るトレードオフがある。)
"""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import sys
import time

from huggingface_hub import HfApi

from . import pack
from .hf_sync import _with_retry
from .pack_store import HfPackRepository, HfPackStore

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


def _pack_size_estimate(sizes):
    """tar の見込みサイズ (部材ヘッダ512+512境界への詰め+終端1024)。"""
    return sum(512 + -(-size // 512) * 512 for size in sizes) + 1024


def run(kind, month, dry_run=True, repo=DEFAULT_REPO, api=None,
        work_dir="work/pack-existing", storage=None, store=None):
    """1か月分を詰める。dry_run では件数・総バイト・見込みだけ返す。"""
    if not _MONTH_RE.match(month or ""):
        raise ValueError(f"month は YYYY-MM で指定してください: {month}")
    prefix = target_prefix(kind, month)
    pack_repo_path = pack.pack_path(kind, month)
    index_repo_path = pack.index_path(kind, month)
    api = api or HfApi()
    repo_client = storage if storage is not None else HfPackRepository(
        repo, api=api)
    work_dir = os.path.abspath(work_dir)
    pack_store = store if store is not None else HfPackStore(
        repo, work_dir=work_dir, storage=repo_client)
    started = time.monotonic()
    targets = _list_targets(api, repo, prefix)
    status = pack_store.status(kind, month)
    existing_pack = pack_repo_path in status.existing_packs
    summary = {
        "kind": kind, "month": month, "dry_run": dry_run,
        "prefix": prefix, "pack": pack_repo_path,
        "index": index_repo_path,
        "members": len(targets),
        "total_bytes": sum(targets.values()),
        "pack_size_estimate": _pack_size_estimate(targets.values()),
        "existing_pack": existing_pack,
        "existing_index": status.existing_index,
        "uploaded": False, "verified": False,
    }
    if dry_run:
        summary["elapsed_sec"] = round(time.monotonic() - started, 3)
        return summary
    if not targets and not existing_pack:
        raise ValueError(f"対象がありません: {prefix}")

    downloads = os.path.join(work_dir, "downloads")
    os.makedirs(downloads, exist_ok=True)
    try:
        # 部材のダウンロード (個別ファイルは削除しない)。
        download_started = time.monotonic()
        downloaded = {}
        for path in sorted(targets):
            local = Path(downloads) / path
            if not repo_client.download(path, local):
                raise RuntimeError(
                    f"target listed but not downloadable: {path}")
            if local.stat().st_size != targets[path]:
                raise RuntimeError(f"size mismatch: {path}")
            downloaded[path] = local
        summary["download_sec"] = round(
            time.monotonic() - download_started, 3)

        # 既存包み・索引の引き継ぎ統合、衝突 fail-closed、構築照合、
        # コミット、読み戻し全件再照合を HfPackStore へ委譲する。
        commit_started = time.monotonic()
        result = pack_store.commit(
            kind, month, downloaded,
            message=f"pack existing {kind} {month}",
            overwrite=False, verify="full")
        summary["commit_sec"] = round(time.monotonic() - commit_started, 3)
        summary["carried_members"] = result.carried_members
        summary["packed_members"] = result.packed_members
        summary["pack_size"] = result.pack_size
        summary["index_size"] = result.index_size
        summary["uploaded"] = result.uploaded
        if result.already_packed:
            summary["already_packed"] = True
        summary["verified"] = result.verified
    finally:
        # commit() 内の包み構築で参照するため完了後に消す。
        shutil.rmtree(downloads, ignore_errors=True)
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
