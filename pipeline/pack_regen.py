"""再生成可能な層を1つの包みへ詰めて個別ファイルを削除し空きを作る。

HF v2 が100万ファイル上限に達し、包みと索引自体（新規2ファイル）を
置く空きが要るため、診断・失敗記録、過去スナップショット、監視
レポート等の再生成可能な層を pack.py の形式で1包みに詰め、全件
ハッシュ照合が済んでから個別ファイルだけを削除する。記録は包みに
残る。原本・諸表・台帳・会社マスタ・要約最新版には触れない。
対象は接頭辞の許可一覧で固定し、迷うものは含めない。gold の
スナップショットは最新日付の分を残す（配信入力でありうるため）。
"""
import argparse
import json
import sys

from huggingface_hub import CommitOperationAdd, CommitOperationDelete, HfApi, hf_hub_download

from .hf_sync import _with_retry
from .pack import build_pack, index_bytes, parse_index, verify_pack

DEFAULT_REPO = "Yoshi-Dai/financial-lakehouse-v2"
TARGET_PREFIXES = (
    "statements/diag/",
    "statements/failure/",
    "gold/snapshots/",
    "dictionary/backfill/",
    "monitor/reports/",
)
PACK_PATH = "packs/regen/regen.tar"
INDEX_PATH = "packs/index/regen.jsonl"


def select_targets(paths):
    """許可接頭辞に一致する対象だけを選び、gold最新スナップショットを除く。"""
    # gold は日付ディレクトリ配下だけを対象にし、直下の迷うものは含めない
    targets = sorted(p for p in paths
                     if any(p.startswith(pre) for pre in TARGET_PREFIXES)
                     and not (p.startswith("gold/snapshots/")
                              and len(p.split("/")) <= 3))
    snap_dates = sorted({p.split("/")[2] for p in targets
                         if p.startswith("gold/snapshots/")
                         and len(p.split("/")) > 3})
    if snap_dates:
        latest = snap_dates[-1]
        targets = [p for p in targets
                   if not p.startswith(f"gold/snapshots/{latest}/")]
    for p in targets:
        assert any(p.startswith(pre) for pre in TARGET_PREFIXES), p
    return targets


def list_targets(api, repo):
    """対象接頭辞のファイル一覧（path -> size）を実測する。"""
    found = {}
    for prefix in TARGET_PREFIXES:
        try:
            items = _with_retry("list_repo_tree", lambda pre=prefix:
                                list(api.list_repo_tree(
                                    repo, path_in_repo=pre.rstrip("/"),
                                    recursive=True, repo_type="dataset")))
        except Exception:
            continue
        for item in items:
            path = getattr(item, "path", None)
            size = getattr(item, "size", None)
            if path and size is not None:
                found[path] = size
    return found


def download_members(repo, targets):
    members = {}
    for path in targets:
        local = _with_retry("download", lambda p=path: hf_hub_download(
            repo, p, repo_type="dataset"))
        with open(local, "rb") as f:
            members[path] = f.read()
    return members


def run(repo, execute=False):
    api = HfApi()
    found = list_targets(api, repo)
    targets = select_targets(sorted(found))
    total_size = sum(found[p] for p in targets)
    by_prefix = {}
    for p in targets:
        for pre in TARGET_PREFIXES:
            if p.startswith(pre):
                by_prefix[pre] = by_prefix.get(pre, 0) + 1
    result = {"targets": len(targets), "total_size": total_size,
              "by_prefix": by_prefix, "pack": PACK_PATH,
              "index": INDEX_PATH, "executed": False}
    if not execute:
        result["paths"] = targets
        return result
    if not targets:
        raise RuntimeError("no targets found; refusing to proceed")
    members = download_members(repo, targets)
    for p in targets:
        if len(members[p]) != found[p]:
            raise RuntimeError(f"size mismatch: {p}")
    blob, rows = build_pack(members, PACK_PATH)
    if not verify_pack(blob, rows):
        raise RuntimeError("local pack verification failed")
    result["pack_size"] = len(blob)
    _with_retry("upload pack", lambda: api.create_commit(
        repo_id=repo, repo_type="dataset",
        operations=[
            CommitOperationAdd(path_in_repo=PACK_PATH, path_or_fileobj=blob),
            CommitOperationAdd(path_in_repo=INDEX_PATH,
                               path_or_fileobj=index_bytes(rows)),
        ],
        commit_message="pack regenerable layer into one archive"))
    # 削除前に、置いた包みと索引を読み戻して全件照合する
    pack_local = _with_retry("download pack", lambda: hf_hub_download(
        repo, PACK_PATH, repo_type="dataset", force_download=True))
    index_local = _with_retry("download index", lambda: hf_hub_download(
        repo, INDEX_PATH, repo_type="dataset", force_download=True))
    with open(pack_local, "rb") as f:
        remote_blob = f.read()
    with open(index_local, "rb") as f:
        remote_rows = parse_index(f.read())
    if {r["path"] for r in remote_rows} != set(targets):
        raise RuntimeError("remote index target set mismatch; not deleting")
    # 包みと索引どうしの整合だけでは、古い包み・索引の読み戻しでも
    # 通ってしまう。原本から作った索引行と包み自体の一致まで見る
    key = lambda r: (r["path"], r["pack"], r["offset"], r["size"], r["sha256"])
    if sorted(map(key, remote_rows)) != sorted(map(key, rows)):
        raise RuntimeError("remote index differs from local; not deleting")
    if remote_blob != blob:
        raise RuntimeError("remote pack differs from local; not deleting")
    if not verify_pack(remote_blob, remote_rows):
        raise RuntimeError("remote pack verification failed; not deleting")
    result["verified"] = True
    # 削除直前に再一覧し、包みに無い新規分が混ざっていないか確認する
    now = select_targets(sorted(list_targets(api, repo)))
    extra = [p for p in now if p not in set(targets)]
    if extra:
        raise RuntimeError(f"new targets appeared, not in pack: {extra[:5]}")
    _with_retry("delete targets", lambda: api.create_commit(
        repo_id=repo, repo_type="dataset",
        operations=[CommitOperationDelete(path_in_repo=p) for p in targets],
        commit_message="remove packed regenerable files"))
    after = select_targets(sorted(list_targets(api, repo)))
    result["deleted"] = len(targets)
    result["remaining_targets"] = len(after)
    result["executed"] = True
    return result


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="再生成可能な層を詰めて個別ファイルを削除する")
    ap.add_argument("--repo", default=DEFAULT_REPO)
    ap.add_argument("--execute", action="store_true",
                    help="実際に包みを置き、照合後に削除する（既定は一覧のみ）")
    args = ap.parse_args(argv)
    print(json.dumps(run(args.repo, execute=args.execute),
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
