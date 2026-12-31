"""月次包みへ詰め済みの個別ファイルを削除する (移行用)。

対象は raw / statements-doc の1か月分。月次索引
(packs/index/<kind>-YYYY-MM.jsonl) に含まれ、かつ月次包み
(packs/<kind>/YYYY/MM/month.tar) の実在を確認でき、かつ現在の
個別ファイルのサイズが索引と一致するものだけを削除する。
索引に無い個別ファイル (詰め込み後に増えた分など) と、サイズが
索引と食い違うもの (詰め込み後に変わった分) は削除しない。
包み・索引自体には触れない。

削除は chunk 件ごとのコミットに分け、再実行は冪等である
(消えた分は一覧に出ないため、続きから進む)。既定は一覧のみ
(dry-run) で、--execute のときだけ削除する。削除の前提
(包みと元の全件照合) は pack_existing 側で済んでいることと、
ユーザー確認は docs/2026-12-26-hf-pack-design.md に従う。
"""
import argparse
import json
import re
import sys
import time

from huggingface_hub import CommitOperationDelete, HfApi, hf_hub_download

from . import pack
from .hf_sync import _with_retry
from .pack_existing import target_prefix

DEFAULT_REPO = "Yoshi-Dai/financial-lakehouse-v2"
_MONTH_RE = re.compile(r"^\d{4}-\d{2}$")
DEFAULT_CHUNK_SIZE = 5000


def select_deletable(rows, listed, prefix, pack_repo_path):
    """索引行と現在の一覧から削除対象を選ぶ。

    戻り値は (削除対象 path の list, 索引に無い個別の list,
    サイズ不一致の list)。索引の形が想定と違う場合は例外で止める
    (誤った索引で消さないため)。
    """
    indexed = {}
    for row in rows:
        path = row.get("path")
        if not path or not path.startswith(prefix):
            raise ValueError(f"索引 path が対象接頭辞の外です: {path}")
        if row.get("pack") != pack_repo_path:
            raise ValueError(f"索引 pack が月次包みと違います: {row}")
        if path in indexed:
            raise ValueError(f"索引 path が重複しています: {path}")
        indexed[path] = row.get("size")
    deletable, unindexed, mismatched = [], [], []
    for path in sorted(listed):
        if path not in indexed:
            unindexed.append(path)
        elif listed[path] != indexed[path]:
            mismatched.append(path)
        else:
            deletable.append(path)
    return deletable, unindexed, mismatched


def _list_targets(api, repo, prefix):
    """接頭辞配下のファイル一覧を path -> size で返す。"""
    try:
        items = _with_retry(
            "list_repo_tree",
            lambda: list(api.list_repo_tree(
                repo, path_in_repo=prefix.rstrip("/"), recursive=True,
                repo_type="dataset")))
    except Exception as exc:
        # 接頭辞ごと消えた月は対象なしとして扱う (再実行の冪等性)。
        if type(exc).__name__ in ("EntryNotFoundError",
                                  "RemoteEntryNotFoundError"):
            return {}
        raise
    found = {}
    for item in items:
        path = getattr(item, "path", None)
        size = getattr(item, "size", None)
        if path and size is not None and path.startswith(prefix):
            found[path] = size
    return found


def _download(repo, path, download_fn=None):
    fn = download_fn or hf_hub_download
    local = _with_retry("download", lambda: fn(
        repo, path, repo_type="dataset", force_download=True))
    with open(local, "rb") as f:
        return f.read()


def _pack_exists(api, repo, pack_repo_path):
    infos = _with_retry(
        "get_paths_info",
        lambda: api.get_paths_info(repo, [pack_repo_path],
                                   repo_type="dataset"))
    return any(getattr(info, "path", None) == pack_repo_path
               and getattr(info, "size", None) is not None
               for info in infos)


def run(kind, month, execute=False, repo=DEFAULT_REPO, api=None,
        chunk_size=DEFAULT_CHUNK_SIZE, download_fn=None):
    """1か月分の詰め済み個別ファイルを削除する。"""
    if not _MONTH_RE.match(month or ""):
        raise ValueError(f"month は YYYY-MM で指定してください: {month}")
    if chunk_size <= 0:
        raise ValueError(f"chunk_size は正の数で指定してください: {chunk_size}")
    prefix = target_prefix(kind, month)
    pack_repo_path = pack.pack_path(kind, month)
    index_repo_path = pack.index_path(kind, month)
    api = api or HfApi()
    started = time.monotonic()
    rows = pack.parse_index(_download(repo, index_repo_path, download_fn))
    if not _pack_exists(api, repo, pack_repo_path):
        raise RuntimeError(f"月次包みがありません: {pack_repo_path}")
    listed = _list_targets(api, repo, prefix)
    deletable, unindexed, mismatched = select_deletable(
        rows, listed, prefix, pack_repo_path)
    summary = {
        "kind": kind, "month": month, "execute": execute,
        "prefix": prefix, "pack": pack_repo_path,
        "index": index_repo_path, "index_rows": len(rows),
        "listed": len(listed), "deletable": len(deletable),
        "unindexed": len(unindexed), "size_mismatched": len(mismatched),
        "deleted": 0, "commits": 0,
    }
    if mismatched:
        summary["size_mismatched_sample"] = mismatched[:5]
    if execute:
        for i in range(0, len(deletable), chunk_size):
            chunk = deletable[i:i + chunk_size]
            _with_retry(
                "delete_packed",
                lambda chunk=chunk: api.create_commit(
                    repo_id=repo, repo_type="dataset",
                    operations=[CommitOperationDelete(path_in_repo=p)
                                for p in chunk],
                    commit_message=(
                        f"remove packed {kind} files for {month}")))
            summary["deleted"] += len(chunk)
            summary["commits"] += 1
    summary["elapsed_sec"] = round(time.monotonic() - started, 3)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="月次包みへ詰め済みの個別ファイルを削除する")
    parser.add_argument("--kind", required=True,
                        choices=("raw", "statements-doc"))
    parser.add_argument("--month", required=True, help="YYYY-MM")
    parser.add_argument("--execute", action="store_true",
                        help="実際に削除する (既定は一覧のみ)")
    parser.add_argument("--chunk-size", type=int,
                        default=DEFAULT_CHUNK_SIZE)
    args = parser.parse_args(argv)
    summary = run(args.kind, args.month, execute=args.execute,
                  chunk_size=args.chunk_size)
    print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
