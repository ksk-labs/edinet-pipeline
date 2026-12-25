import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from pipeline import pack_regen as pr
from pipeline.pack import build_pack, index_bytes, parse_index, read_pack, verify_pack
from pipeline.pack_regen import select_targets

TARGETS = {
    "statements/diag/a.json": b"diag-a",
    "statements/failure/b.json": b"fail-b",
    "dictionary/backfill/c.jsonl": b"dict-c",
    "gold/snapshots/date=2026-12-01/annual.parquet": b"P" * 100,
    "monitor/reports/date=2026-12-01/report.json": b"report",
}
LFS = {"gold/snapshots/date=2026-12-01/annual.parquet"}
OTHER = {"raw/edinet/x.pdf": b"raw",
         "gold/snapshots/date=2026-12-20/annual.parquet": b"latest"}


class FakeRemote:
    """HF リポジトリの偽物。ファイル数上限を preupload 同様に強制する。"""

    def __init__(self, files, lfs=()):
        self.files = dict(files)
        self.lfs = set(lfs)
        self.commits = []  # (add_paths, delete_paths)
        self.corrupt = {}  # path -> 読み戻しで返す別内容
        self.on_commit = None

    def list_repo_tree(self, repo, path_in_repo=None, recursive=False,
                       repo_type=None):
        return [SimpleNamespace(path=p, size=len(d),
                                lfs=object() if p in self.lfs else None)
                for p, d in sorted(self.files.items())
                if p.startswith(path_in_repo + "/")]

    def list_repo_files(self, repo, repo_type=None):
        return sorted(self.files)

    def get_paths_info(self, repo, paths, repo_type=None):
        return [SimpleNamespace(path=p) for p in paths if p in self.files]

    def create_commit(self, repo_id=None, repo_type=None, operations=None,
                      commit_message=None):
        adds = [op for op in operations if hasattr(op, "path_or_fileobj")]
        deletes = [op for op in operations
                   if not hasattr(op, "path_or_fileobj")]
        new = [op.path_in_repo for op in adds
               if op.path_in_repo not in self.files]
        if len(self.files) + len(new) > pr.FILE_LIMIT:
            raise RuntimeError("422: over the limit of files")
        for op in adds:
            self.files[op.path_in_repo] = op.path_or_fileobj
        for op in deletes:
            del self.files[op.path_in_repo]
        self.commits.append(([op.path_in_repo for op in adds],
                             [op.path_in_repo for op in deletes]))
        if self.on_commit:
            self.on_commit(self)

    def download(self, repo, path, repo_type=None, force_download=False):
        if path not in self.files:
            raise RuntimeError(f"not found: {path}")
        fd, local = tempfile.mkstemp()
        with os.fdopen(fd, "wb") as f:
            f.write(self.corrupt.get(path, self.files[path]))
        return local

    def run(self, limit):
        with mock.patch.object(pr, "HfApi", lambda: self), \
                mock.patch.object(pr, "hf_hub_download", self.download), \
                mock.patch.object(pr, "FILE_LIMIT", limit):
            return pr.run("repo", execute=True)

    def deleted_paths(self):
        return [p for _, ds in self.commits for p in ds]


def packed_members(remote):
    blob = remote.files[pr.PACK_PATH]
    rows = parse_index(remote.files[pr.INDEX_PATH])
    assert verify_pack(blob, rows)
    return read_pack(blob)


class SelectTargetsTest(unittest.TestCase):
    def test_only_allowed_prefixes(self):
        paths = [
            "statements/diag/2026-12/a.json",
            "statements/failure/2026-12/b.json",
            "statements/doc/2026-12/S100.json",
            "statements/company/abc/x.json",
            "statements/ledger/2026-12.jsonl",
            "raw/edinet/2026/01/01/pdf/S100.pdf",
            "master/edinet_codes.parquet",
            "gold/annual.parquet",
            "gold/snapshots/date=2026-12-01/annual.parquet",
            "gold/snapshots/date=2026-12-20/annual.parquet",
            "dictionary/backfill/x.jsonl",
            "monitor/reports/date=2026-12-01/report.json",
            "monitor/state.json",
        ]
        self.assertEqual(select_targets(paths), [
            "dictionary/backfill/x.jsonl",
            "gold/snapshots/date=2026-12-01/annual.parquet",
            "monitor/reports/date=2026-12-01/report.json",
            "statements/diag/2026-12/a.json",
            "statements/failure/2026-12/b.json",
        ])

    def test_gold_loose_file_excluded(self):
        paths = ["gold/snapshots/loose.parquet",
                 "gold/snapshots/date=2026-12-01/a.parquet",
                 "gold/snapshots/date=2026-12-20/a.parquet"]
        self.assertEqual(select_targets(paths),
                         ["gold/snapshots/date=2026-12-01/a.parquet"])


class StagingRouteTest(unittest.TestCase):
    def test_no_free_space_uses_staging_overwrite(self):
        # 空き0でも、新規ファイルを作らず一時置き場経路で完了する
        remote = FakeRemote({**TARGETS, **OTHER}, LFS)
        result = remote.run(limit=len(remote.files))
        self.assertEqual(result["route"], "staging")
        self.assertEqual(result["free_files"], 0)
        # 包み用一時置き場は LFS 追跡対象（最大の .parquet）
        self.assertEqual(result["staging"][0],
                         "gold/snapshots/date=2026-12-01/annual.parquet")
        # 最初のコミットは既存対象2件の上書きで、新規追加は無い
        self.assertEqual(set(remote.commits[0][0]), set(result["staging"]))
        self.assertTrue(set(result["staging"]) <= set(TARGETS))
        # 最終形: 対象は消え、包みに元内容が全件入り、他は残る
        self.assertEqual(packed_members(remote), TARGETS)
        self.assertEqual(set(remote.files),
                         {pr.PACK_PATH, pr.INDEX_PATH, *OTHER})
        self.assertEqual(result["deleted"], len(TARGETS))
        self.assertEqual(result["remaining_targets"], 0)

    def test_free_space_uses_direct_route(self):
        remote = FakeRemote({**TARGETS, **OTHER}, LFS)
        result = remote.run(limit=len(remote.files) + 2)
        self.assertEqual(result["route"], "direct")
        self.assertEqual(set(remote.commits[0][0]),
                         {pr.PACK_PATH, pr.INDEX_PATH})
        self.assertEqual(packed_members(remote), TARGETS)
        self.assertEqual(set(remote.files),
                         {pr.PACK_PATH, pr.INDEX_PATH, *OTHER})

    def test_readback_mismatch_does_not_delete(self):
        # 一時置き場の読み戻しが別内容なら削除コミットは出ない
        remote = FakeRemote({**TARGETS, **OTHER}, LFS)
        stage_pack = "gold/snapshots/date=2026-12-01/annual.parquet"
        remote.on_commit = lambda r: r.corrupt.update(
            {stage_pack: b"stale-pack"})
        with self.assertRaises(RuntimeError):
            remote.run(limit=len(remote.files))
        self.assertEqual(remote.deleted_paths(), [])
        self.assertTrue(set(TARGETS) <= set(remote.files))

    def test_stale_final_readback_does_not_delete(self):
        # 包みと索引がそろって別内容（古い読み戻し）でも削除されない
        remote = FakeRemote({**TARGETS, **OTHER}, LFS)
        stale_blob, stale_rows = build_pack(
            {p: b"XYZ" for p in TARGETS}, pr.PACK_PATH)
        remote.corrupt = {pr.PACK_PATH: stale_blob,
                          pr.INDEX_PATH: index_bytes(stale_rows)}
        with self.assertRaises(RuntimeError):
            remote.run(limit=len(remote.files) + 2)
        self.assertEqual(remote.deleted_paths(), [])

    def test_new_target_before_delete_stops(self):
        remote = FakeRemote({**TARGETS, **OTHER}, LFS)
        remote.on_commit = lambda r: r.files.update(
            {"statements/diag/new.json": b"new"})
        with self.assertRaises(RuntimeError):
            remote.run(limit=len(remote.files))
        self.assertEqual(remote.deleted_paths(), [])

    def test_too_few_targets_to_free_space_stops(self):
        files = {p: TARGETS[p] for p in sorted(TARGETS)[:3]}
        remote = FakeRemote(files, LFS)
        with self.assertRaises(RuntimeError):
            remote.run(limit=len(files))
        self.assertEqual(remote.commits, [])
        self.assertEqual(remote.files, files)


class ResumeTest(unittest.TestCase):
    def staged_files(self, keep=()):
        blob, rows = build_pack(TARGETS, pr.PACK_PATH)
        stage_pack = "gold/snapshots/date=2026-12-01/annual.parquet"
        stage_index = "dictionary/backfill/c.jsonl"
        files = {**OTHER, stage_pack: blob, stage_index: index_bytes(rows)}
        files.update({p: TARGETS[p] for p in keep})
        return files, stage_pack, stage_index

    def test_resume_from_staging_without_self_incorporation(self):
        # 一時置き場上書き直後（削除前）からの再実行
        keep = [p for p in TARGETS if p not in (
            "gold/snapshots/date=2026-12-01/annual.parquet",
            "dictionary/backfill/c.jsonl")]
        files, _, _ = self.staged_files(keep)
        remote = FakeRemote(files, LFS)
        result = remote.run(limit=len(files))
        self.assertEqual(result["route"], "staging")
        # 包み・索引自体が部材に取り込まれず、元内容が残る
        self.assertEqual(packed_members(remote), TARGETS)
        self.assertEqual(set(remote.files),
                         {pr.PACK_PATH, pr.INDEX_PATH, *OTHER})

    def test_resume_after_rest_deleted(self):
        # 一時置き場2件だけ残った状態（空きあり）からの再実行
        files, _, _ = self.staged_files()
        remote = FakeRemote(files, LFS)
        result = remote.run(limit=len(files) + 2)
        self.assertEqual(result["route"], "direct")
        self.assertEqual(packed_members(remote), TARGETS)
        self.assertEqual(set(remote.files),
                         {pr.PACK_PATH, pr.INDEX_PATH, *OTHER})

    def test_resume_final_placed_staging_index_left(self):
        # 最終配置済みで索引の一時置き場だけ残った状態
        blob, rows = build_pack(TARGETS, pr.PACK_PATH)
        files = {**OTHER, pr.PACK_PATH: blob,
                 pr.INDEX_PATH: index_bytes(rows),
                 "dictionary/backfill/c.jsonl": index_bytes(rows)}
        remote = FakeRemote(files, LFS)
        result = remote.run(limit=len(files))
        self.assertEqual(result["route"], "already-packed")
        self.assertEqual(packed_members(remote), TARGETS)
        self.assertEqual(set(remote.files),
                         {pr.PACK_PATH, pr.INDEX_PATH, *OTHER})

    def test_resume_final_pack_only(self):
        blob, _ = build_pack(TARGETS, pr.PACK_PATH)
        remote = FakeRemote({**TARGETS, **OTHER, pr.PACK_PATH: blob}, LFS)
        result = remote.run(limit=len(remote.files) + 1)
        self.assertEqual(result["route"], "direct")
        self.assertEqual(packed_members(remote), TARGETS)

    def test_lone_staging_index_without_pack_stops(self):
        # 包みがどこにも無い索引だけでは部材を復元できないので止める
        _, rows = build_pack(TARGETS, pr.PACK_PATH)
        files = {**TARGETS, **OTHER,
                 "dictionary/backfill/c.jsonl": index_bytes(rows)}
        remote = FakeRemote(files, LFS)
        with self.assertRaises(RuntimeError):
            remote.run(limit=len(files) + 2)
        self.assertEqual(remote.commits, [])

    def test_resume_staging_with_new_target_merges_it(self):
        keep = [p for p in TARGETS if p not in (
            "gold/snapshots/date=2026-12-01/annual.parquet",
            "dictionary/backfill/c.jsonl")]
        files, _, _ = self.staged_files(keep)
        files["statements/diag/new.json"] = b"new-diag"
        remote = FakeRemote(files, LFS)
        remote.run(limit=len(files))
        self.assertEqual(packed_members(remote),
                         {**TARGETS, "statements/diag/new.json": b"new-diag"})

    def test_corrupt_existing_pack_stops(self):
        blob, rows = build_pack({"statements/diag/old.json": b"old"},
                                pr.PACK_PATH)
        files = {**TARGETS, **OTHER, pr.PACK_PATH: blob,
                 pr.INDEX_PATH: index_bytes(
                     [{**rows[0], "sha256": "0" * 64}])}
        remote = FakeRemote(files, LFS)
        with self.assertRaises(RuntimeError):
            remote.run(limit=len(files) + 2)
        self.assertEqual(remote.commits, [])

    def test_dry_run_writes_nothing(self):
        remote = FakeRemote({**TARGETS, **OTHER}, LFS)
        with mock.patch.object(pr, "HfApi", lambda: remote), \
                mock.patch.object(pr, "hf_hub_download", remote.download):
            result = pr.run("repo", execute=False)
        self.assertEqual(result["paths"], sorted(TARGETS))
        self.assertEqual(remote.commits, [])


class MergeExistingPackTest(unittest.TestCase):
    def test_existing_pack_members_are_merged_not_lost(self):
        # 既存包みの集合と現在の対象が異なっても旧部材を失わない
        old = {"statements/diag/old.json": b"old-diag",
               "monitor/reports/date=2025-01-01/report.json": b"old-rep"}
        blob, rows = build_pack(old, pr.PACK_PATH)
        files = {**TARGETS, **OTHER, pr.PACK_PATH: blob,
                 pr.INDEX_PATH: index_bytes(rows)}
        remote = FakeRemote(files, LFS)
        result = remote.run(limit=len(files) + 2)
        self.assertEqual(result["members"], len(TARGETS) + len(old))
        self.assertEqual(packed_members(remote), {**old, **TARGETS})

    def test_existing_pack_merged_by_overwrite_when_full(self):
        old = {"statements/diag/old.json": b"old-diag"}
        blob, rows = build_pack(old, pr.PACK_PATH)
        files = {**TARGETS, **OTHER, pr.PACK_PATH: blob,
                 pr.INDEX_PATH: index_bytes(rows)}
        remote = FakeRemote(files, LFS)
        # 最終パスは既存なので新規は0件。空き0でも上書きで進む
        result = remote.run(limit=len(files))
        self.assertEqual(packed_members(remote), {**old, **TARGETS})
        self.assertEqual(set(remote.files),
                         {pr.PACK_PATH, pr.INDEX_PATH, *OTHER})


class ChooseStagingTest(unittest.TestCase):
    def test_largest_lfs_then_first_rest(self):
        found = {"a/x.parquet": 10, "a/y.parquet": 30, "a/z.json": 99}
        pack, index = pr.choose_staging(
            sorted(found), found, {"a/x.parquet", "a/y.parquet"})
        self.assertEqual((pack, index), ("a/y.parquet", "a/x.parquet"))


if __name__ == "__main__":
    unittest.main()
