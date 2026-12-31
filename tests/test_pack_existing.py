"""pipeline.pack_existing のテスト (既存分の月次詰め込み、削除なし)。

実行: リポジトリのルートで `python -m unittest discover -s tests`
"""
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline import pack, pack_existing
from pipeline.pack_store import PackMemberConflictError
from tests.fake_pack_repo import InMemoryPackRepository


class ListOnlyApi:
    """list_repo_tree のみを提供する最小スタブ (パック操作は InMemoryPackRepository)。"""

    def __init__(self, files):
        self._files = files

    def list_repo_tree(self, repo, path_in_repo=None, recursive=True,
                       repo_type="dataset"):
        prefix = path_in_repo.rstrip("/") + "/"
        return [SimpleNamespace(path=p, size=len(b))
                for p, b in sorted(self._files.items())
                if p.startswith(prefix)]


class PackExistingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = os.path.join(self.tmp.name, "work")
        self.remote = {
            "raw/edinet/2026/11/16/zip/D1.zip": b"PK one",
            "raw/edinet/2026/11/16/pdf/D1.pdf": b"%PDF one",
            "raw/edinet/2026/11/17/zip/D2.zip": b"PK two" * 200,
            "raw/edinet/2026/12/01/zip/D3.zip": b"PK other month",
        }

    def run_it(self, kind="raw", month="2026-11", dry_run=False,
               repo=None, broken=()):
        if repo is None:
            repo = InMemoryPackRepository(self.remote)
        repo.undownloadable.update(broken)
        api = ListOnlyApi(repo.files)
        summary = pack_existing.run(
            kind, month, dry_run=dry_run, api=api,
            work_dir=self.work, storage=repo)
        return summary, repo

    def test_dry_run_reports_counts_without_upload(self):
        summary, repo = self.run_it(dry_run=True)
        self.assertEqual(summary["members"], 3)
        self.assertEqual(
            summary["total_bytes"],
            sum(len(self.remote[p]) for p in self.remote
                if p.startswith("raw/edinet/2026/11/")))
        self.assertGreater(summary["pack_size_estimate"],
                           summary["total_bytes"])
        self.assertFalse(summary["uploaded"])
        self.assertEqual(len(repo.commit_calls), 0)
        self.assertNotIn("packs/raw/2026/11/month.tar", repo.files)

    def test_execute_packs_verifies_and_keeps_individuals(self):
        summary, repo = self.run_it()
        self.assertTrue(summary["uploaded"])
        self.assertTrue(summary["verified"])
        self.assertIn("elapsed_sec", summary)
        self.assertIn("commit_sec", summary)
        blob = repo.files["packs/raw/2026/11/month.tar"]
        self.assertEqual(summary["pack_size"], len(blob))
        rows = pack.parse_index(repo.files["packs/index/raw-2026-11.jsonl"])
        self.assertTrue(pack.verify_pack(blob, rows))
        members = pack.read_pack(blob)
        for path, body in members.items():
            self.assertEqual(body, self.remote[path])
        # 個別ファイルは消さない
        for path in members:
            self.assertIn(path, repo.files)
        # verify="full" により強制読み戻しが行われる
        forced = [p for p, _rev, f in repo.download_calls if f]
        self.assertIn("packs/raw/2026/11/month.tar", forced)
        self.assertIn("packs/index/raw-2026-11.jsonl", forced)
        # commit 完了後に downloads/ は片付けられている
        self.assertFalse(os.path.exists(os.path.join(self.work, "downloads")))

    def test_rerun_is_idempotent_without_reupload(self):
        _summary, repo = self.run_it()
        summary, _ = self.run_it(repo=repo)
        self.assertTrue(summary["already_packed"])
        self.assertFalse(summary["uploaded"])
        self.assertTrue(summary["verified"])
        self.assertEqual(len(repo.commit_calls), 1)

    def test_statements_doc_prefix_and_paths(self):
        self.remote = {
            "statements/doc/2026-11/OKDOC.json": b'{"doc_id":"OKDOC"}',
            "statements/doc/2026-11/PARTDOC.json": b'{"doc_id":"PART"}',
        }
        summary, repo = self.run_it(kind="statements-doc")
        self.assertTrue(summary["verified"])
        self.assertIn("packs/statements-doc/2026/11/month.tar", repo.files)
        rows = pack.parse_index(
            repo.files["packs/index/statements-doc-2026-11.jsonl"])
        self.assertEqual({r["path"] for r in rows}, set(self.remote))

    def test_existing_pack_only_member_is_carried(self):
        # 生成側が包みへ直接書いた部材 (個別ファイル無し) を失わない
        carried = {"statements/doc/2026-11/NEW.json": b'{"doc_id":"NEW"}'}
        blob, rows = pack.build_pack(
            carried, "packs/statements-doc/2026/11/month.tar")
        self.remote = {
            "statements/doc/2026-11/OLD.json": b'{"doc_id":"OLD"}',
            "packs/statements-doc/2026/11/month.tar": blob,
            "packs/index/statements-doc-2026-11.jsonl":
                pack.index_bytes(rows),
        }
        summary, repo = self.run_it(kind="statements-doc")
        self.assertEqual(summary["carried_members"], 1)
        members = pack.read_pack(
            repo.files["packs/statements-doc/2026/11/month.tar"])
        self.assertEqual(set(members),
                         {"statements/doc/2026-11/OLD.json",
                          "statements/doc/2026-11/NEW.json"})

    def test_conflicting_member_stops_without_upload(self):
        carried = {"raw/edinet/2026/11/16/zip/D1.zip": b"PK different"}
        blob, rows = pack.build_pack(carried, "packs/raw/2026/11/month.tar")
        self.remote["packs/raw/2026/11/month.tar"] = blob
        self.remote["packs/index/raw-2026-11.jsonl"] = \
            pack.index_bytes(rows)
        repo = InMemoryPackRepository(self.remote)
        with self.assertRaises(PackMemberConflictError):
            self.run_it(repo=repo)
        self.assertEqual(len(repo.commit_calls), 0)
        self.assertEqual(repo.files["packs/raw/2026/11/month.tar"], blob)

    def test_existing_pack_listed_but_undownloadable_stops(self):
        self.remote["packs/raw/2026/11/month.tar"] = b"existing"
        repo = InMemoryPackRepository(self.remote)
        with self.assertRaises(RuntimeError):
            self.run_it(repo=repo, broken={"packs/raw/2026/11/month.tar"})
        self.assertEqual(len(repo.commit_calls), 0)
        self.assertEqual(repo.files["packs/raw/2026/11/month.tar"],
                         b"existing")

    def test_daily_pack_rows_in_index_still_verify(self):
        # 月次索引は日次包み (discovery・reacquire) の行と共有。
        # 日次行があっても読み戻し照合は月次包みの行だけで行い、
        # verified に到達し、日次行は索引に残る。
        daily = {"raw/edinet/2026/11/20/zip/D9.zip": b"PK daily"}
        daily_blob, daily_rows = pack.build_pack(
            daily, "packs/raw/2026/11/20.tar")
        self.remote["packs/raw/2026/11/20.tar"] = daily_blob
        self.remote["packs/index/raw-2026-11.jsonl"] = \
            pack.index_bytes(daily_rows)
        summary, repo = self.run_it()
        self.assertTrue(summary["uploaded"])
        self.assertTrue(summary["verified"])
        rows = pack.parse_index(repo.files["packs/index/raw-2026-11.jsonl"])
        self.assertIn("packs/raw/2026/11/20.tar",
                      {r["pack"] for r in rows})
        # 再実行も冪等に verified へ到達する
        summary, _ = self.run_it(repo=repo)
        self.assertTrue(summary["verified"])
        self.assertEqual(len(repo.commit_calls), 1)

    def test_invalid_month_and_kind_rejected(self):
        with self.assertRaises(ValueError):
            self.run_it(month="2026-13-01")
        with self.assertRaises(ValueError):
            pack_existing.target_prefix("unknown", "2026-11")


if __name__ == "__main__":
    unittest.main()
