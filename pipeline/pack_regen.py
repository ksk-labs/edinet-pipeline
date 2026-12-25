"""再生成可能な層を1つの包みへ詰めて個別ファイルを削除し空きを作る。

HF v2 が100万ファイル上限に達し、包みと索引自体（新規2ファイル）を
置く空きが要るため、診断・失敗記録、過去スナップショット、監視
レポート等の再生成可能な層を pack.py の形式で1包みに詰め、全件
ハッシュ照合が済んでから個別ファイルだけを削除する。記録は包みに
残る。原本・諸表・台帳・会社マスタ・要約最新版には触れない。
対象は接頭辞の許可一覧で固定し、迷うものは含めない。gold の
スナップショットは最新日付の分を残す（配信入力でありうるため）。

上限ちょうどで空きが無い場合は、対象ファイル2件を一時置き場として
包み・索引で上書きし（元内容は包みの中にある）、読み戻し照合後に
残りを削除して空きを作ってから最終パスへ置き、再照合して一時
置き場を削除する。既存の包み・一時置き場がある状態からの再実行
では、それらを部材として取り込まず、既存部材と現在の対象を統合
した包みを作る（旧部材を失う上書きをしない）。
"""
import argparse
import json
import sys

from huggingface_hub import CommitOperationAdd, CommitOperationDelete, HfApi, hf_hub_download

from .hf_sync import _with_retry
from .pack import build_pack, index_bytes, parse_index, read_pack, verify_pack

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
# HF のリポジトリ当たりファイル数上限（execute 時の422応答で実測）
FILE_LIMIT = 1_000_000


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
    """対象接頭辞のファイル一覧（path -> size）と LFS 追跡集合を実測する。"""
    found, lfs = {}, set()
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
                if getattr(item, "lfs", None):
                    lfs.add(path)
    return found, lfs


def download_members(repo, targets):
    members = {}
    for path in targets:
        members[path] = _download(repo, path)
    return members


def _download(repo, path):
    local = _with_retry("download", lambda: hf_hub_download(
        repo, path, repo_type="dataset", force_download=True))
    with open(local, "rb") as f:
        return f.read()


def _commit(api, repo, operations, message):
    if operations:
        _with_retry(message, lambda: api.create_commit(
            repo_id=repo, repo_type="dataset", operations=operations,
            commit_message=message))


def _upload_pair(api, repo, pack_path, index_path, blob, rows):
    _commit(api, repo, [
        CommitOperationAdd(path_in_repo=pack_path, path_or_fileobj=blob),
        CommitOperationAdd(path_in_repo=index_path,
                           path_or_fileobj=index_bytes(rows)),
    ], "pack regenerable layer into one archive")


def _verify_remote(repo, pack_path, index_path, blob, rows):
    """置いた包みと索引を読み戻し、ローカルと全件一致するか照合する。

    包みと索引どうしの整合だけでは、古い包み・索引の読み戻しでも
    通ってしまう。原本から作った索引行と包み自体の一致まで見る。
    不一致なら例外を出し、呼び出し側は削除へ進まない。
    """
    remote_blob = _download(repo, pack_path)
    remote_rows = parse_index(_download(repo, index_path))
    key = lambda r: (r["path"], r["pack"], r["offset"], r["size"], r["sha256"])
    if sorted(map(key, remote_rows)) != sorted(map(key, rows)):
        raise RuntimeError("remote index differs from local; not deleting")
    if remote_blob != blob:
        raise RuntimeError("remote pack differs from local; not deleting")
    if not verify_pack(remote_blob, remote_rows):
        raise RuntimeError("remote pack verification failed; not deleting")


def _check_no_extra(api, repo, allowed):
    """削除直前に再一覧し、包みに無い新規分が混ざっていないか確認する。"""
    now = select_targets(sorted(list_targets(api, repo)[0]))
    extra = [p for p in now if p not in set(allowed)]
    if extra:
        raise RuntimeError(f"new targets appeared, not in pack: {extra[:5]}")
    return now


def _delete(api, repo, paths):
    _commit(api, repo,
            [CommitOperationDelete(path_in_repo=p) for p in paths],
            "remove packed regenerable files")
    return len(paths)


def _index_rows(data, own_path):
    """索引らしい内容なら索引行を返す。そうでなければ None。

    一時置き場の索引は、自分の元パスを含む行集合を持ち、全行の
    pack が最終パスを指す。偶然の一致を避けるため両方を要求する。
    """
    try:
        rows = parse_index(data)
    except Exception:
        return None
    if not rows or not all(isinstance(r, dict) for r in rows):
        return None
    if len(rows) != len({r.get("path") for r in rows}):
        return None
    if any(r.get("pack") != PACK_PATH or not {"path", "offset", "size",
                                               "sha256"} <= set(r)
           for r in rows):
        return None
    return rows if own_path in {r["path"] for r in rows} else None


def _pack_members(data, own_path):
    """包みらしい内容なら部材を返す。そうでなければ None。

    一時置き場の包みは、自分の元パスを部材に含み、部材から作り
    直すとバイト一致する（build_pack は決定的）。
    """
    try:
        members = read_pack(data)
    except Exception:
        return None
    if own_path not in members:
        return None
    return members if build_pack(members, PACK_PATH)[0] == data else None


def detect_staging(members):
    """対象の中の一時置き場（包み・索引）を探す。

    戻り値は (pack_path, index_path, staged_members, staged_rows)。
    片方だけ残った状態も返し、部材が揃わない場合は呼び出し側が
    例外で止める。一時置き場自体は部材として取り込まない。
    """
    packs = [(p, _pack_members(d, p)) for p, d in members.items()]
    packs = [(p, m) for p, m in packs if m is not None]
    indexes = [(p, _index_rows(d, p)) for p, d in members.items()]
    indexes = [(p, r) for p, r in indexes if r is not None]
    if len(packs) > 1 or len(indexes) > 1:
        raise RuntimeError("multiple staging packs/indexes; not deleting")
    pack_path, staged = packs[0] if packs else (None, {})
    index_path, rows = indexes[0] if indexes else (None, None)
    if pack_path and index_path:
        if not verify_pack(members[pack_path], rows):
            raise RuntimeError("staging pack/index mismatch; not deleting")
    elif pack_path:
        rows = build_pack(staged, PACK_PATH)[1]
    return pack_path, index_path, staged, rows


def choose_staging(targets, found, lfs, pack_path=None, index_path=None):
    """一時置き場2件を決定的に選ぶ。

    包み用は LFS 追跡対象の最大のもの（大きな包みを LFS で置く
    ため。無ければ最大のもの）、索引用は残りの先頭。既に一時
    置き場がある場合はそれを再利用する。
    """
    rest = [p for p in targets if p not in (pack_path, index_path)]
    if pack_path is None:
        pool = [p for p in rest if p in lfs] or rest
        pack_path = sorted(pool, key=lambda p: (-found[p], p))[0]
        rest.remove(pack_path)
    if index_path is None:
        index_path = rest[0]
    return pack_path, index_path


def run(repo, execute=False):
    api = HfApi()
    found, lfs = list_targets(api, repo)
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

    # 最終パスの既存包み・索引（あれば部材を統合の土台にする）
    infos = _with_retry("get_paths_info", lambda: api.get_paths_info(
        repo, [PACK_PATH, INDEX_PATH], repo_type="dataset"))
    existing = {i.path for i in infos}
    final_blob = _download(repo, PACK_PATH) if PACK_PATH in existing else None
    final_rows = (parse_index(_download(repo, INDEX_PATH))
                  if INDEX_PATH in existing else None)
    desired = {}
    if final_blob is not None:
        if final_rows is not None and not verify_pack(final_blob, final_rows):
            raise RuntimeError("existing pack/index mismatch; not deleting")
        desired.update(read_pack(final_blob))

    members = download_members(repo, targets)
    for p in targets:
        if len(members[p]) != found[p]:
            raise RuntimeError(f"size mismatch: {p}")
    stage_pack, stage_index, staged, staged_rows = detect_staging(members)
    staging = {p for p in (stage_pack, stage_index) if p}
    # 優先順位: 最終包み < 一時置き場 < 現在の対象（新しいものが勝つ）
    desired.update(staged)
    desired.update({p: members[p] for p in targets if p not in staging})
    for rows in (final_rows, staged_rows):
        if rows and not {r["path"] for r in rows} <= set(desired):
            raise RuntimeError("pack members missing; not deleting")
    if not desired:
        raise RuntimeError("no targets found; refusing to proceed")
    blob, rows = build_pack(desired, PACK_PATH)
    if not verify_pack(blob, rows):
        raise RuntimeError("local pack verification failed")
    result["pack_size"] = len(blob)
    result["members"] = len(desired)

    if final_blob == blob and final_rows is not None:
        # 最終形が既に置かれている。再照合して残った対象だけ消す
        _verify_remote(repo, PACK_PATH, INDEX_PATH, blob, rows)
        _check_no_extra(api, repo, targets)
        result["route"] = "already-packed"
        result["deleted"] = _delete(api, repo, targets)
    else:
        # 空きを実測して経路を分岐する（前提にしない）
        total = len(_with_retry("list_repo_files", lambda:
                                api.list_repo_files(repo, repo_type="dataset")))
        free = FILE_LIMIT - total
        needed = len({PACK_PATH, INDEX_PATH} - existing)
        result["free_files"] = free
        if free >= needed:
            _upload_pair(api, repo, PACK_PATH, INDEX_PATH, blob, rows)
            _verify_remote(repo, PACK_PATH, INDEX_PATH, blob, rows)
            _check_no_extra(api, repo, targets)
            result["route"] = "direct"
            result["deleted"] = _delete(api, repo, targets)
        else:
            if len(targets) < 2 or free + len(targets) - 2 < needed:
                raise RuntimeError(
                    "not enough targets to free space for the pack")
            stage_pack, stage_index = choose_staging(
                targets, found, lfs, stage_pack, stage_index)
            result["route"] = "staging"
            result["staging"] = [stage_pack, stage_index]
            # 既存対象2件の上書きなので新規ファイルは増えない
            _upload_pair(api, repo, stage_pack, stage_index, blob, rows)
            _verify_remote(repo, stage_pack, stage_index, blob, rows)
            _check_no_extra(api, repo, targets)
            rest = [p for p in targets if p not in (stage_pack, stage_index)]
            deleted = _delete(api, repo, rest)
            _upload_pair(api, repo, PACK_PATH, INDEX_PATH, blob, rows)
            _verify_remote(repo, PACK_PATH, INDEX_PATH, blob, rows)
            _check_no_extra(api, repo, [stage_pack, stage_index])
            result["deleted"] = deleted + _delete(
                api, repo, [stage_pack, stage_index])
    result["verified"] = True
    after = select_targets(sorted(list_targets(api, repo)[0]))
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
