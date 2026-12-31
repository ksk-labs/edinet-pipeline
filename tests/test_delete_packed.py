"""pipeline.delete_packed のテスト (詰め済み個別ファイルの削除)。

実行: リポジトリのルートで `python -m unittest discover -s tests`
"""
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline import delete_packed, pack


class FakeApi:
    """list_repo_tree / get_paths_info / create_commit の最小スタブ。"""

    def __init__(self, files):
        self.files = dict(files)
        self.commits = []

    def list_repo_tree(self, repo, path_in_repo=None, recursive=True,
                       repo_type="dataset"):
        prefix = path_in_repo.rstrip("/") + "/"
        return [SimpleNamespace(path=p, size=len(b))
                for p, b in sorted(self.files.items())
                if p.startswith(prefix)]

    def get_paths_info(self, repo, paths, repo_type="dataset"):
        return [SimpleNamespace(path=p, size=len(self.files[p]))
                for p in paths if p in self.files]

    def create_commit(self, repo_id=None, repo_type=None, operations=None,
                      commit_message=None):
        self.commits.append([op.path_in_repo for op in operations])
        for op in operations:
            self.files.pop(op.path_in_repo, None)


class DeletePackedTest(unittest.TestCase):
    def setUp(self):
        self.members = {
            "raw/edinet/2026/11/16/zip/D1.zip": b"PK one",
            "raw/edinet/2026/11/16/pdf/D1.pdf": b"%PDF one",
            "raw/edinet/2026/11/17/zip/D2.zip": b"PK two" * 200,
        }
        blob, rows = pack.build_pack(self.members,
                                     "packs/raw/2026/11/month.tar")
        self.files = dict(self.members)
        self.files["packs/raw/2026/11/month.tar"] = blob
        self.files["packs/index/raw-2026-11.jsonl"] = pack.index_bytes(rows)
        # 索引に無い新規分と、詰め込み後に変わった分
        self.files["raw/edinet/2026/11/18/zip/D3.zip"] = b"PK new"
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def download_fn(self, repo, path, repo_type="dataset",
                    force_download=True):
        local = os.path.join(self.tmp.name, os.path.basename(path))
        with open(local, "wb") as f:
            f.write(self.files[path])
        return local

    def run_it(self, execute=False, chunk_size=2):
        api = FakeApi(self.files)
        summary = delete_packed.run(
            "raw", "2026-11", execute=execute, api=api,
            chunk_size=chunk_size, download_fn=self.download_fn)
        return summary, api

    def test_dry_run_deletes_nothing(self):
        summary, api = self.run_it()
        self.assertEqual(summary["deletable"], 3)
        self.assertEqual(summary["unindexed"], 1)
        self.assertEqual(summary["deleted"], 0)
        self.assertEqual(api.commits, [])
        self.assertEqual(len(api.files), len(self.files))

    def test_execute_deletes_only_indexed_in_chunks(self):
        summary, api = self.run_it(execute=True)
        self.assertEqual(summary["deleted"], 3)
        self.assertEqual(summary["commits"], 2)
        for path in self.members:
            self.assertNotIn(path, api.files)
        # 包み・索引・索引に無い新規分は残る
        self.assertIn("packs/raw/2026/11/month.tar", api.files)
        self.assertIn("packs/index/raw-2026-11.jsonl", api.files)
        self.assertIn("raw/edinet/2026/11/18/zip/D3.zip", api.files)

    def test_size_mismatch_is_not_deleted(self):
        self.files["raw/edinet/2026/11/16/zip/D1.zip"] = b"PK changed!"
        summary, api = self.run_it(execute=True)
        self.assertEqual(summary["size_mismatched"], 1)
        self.assertEqual(summary["deleted"], 2)
        self.assertIn("raw/edinet/2026/11/16/zip/D1.zip", api.files)

    def test_daily_pack_reference_is_deleted(self):
        # 日次包みを指す索引行も当月分として削除できる
        daily = {"raw/edinet/2026/11/20/zip/D9.zip": b"PK daily"}
        blob, rows = pack.build_pack(daily, "packs/raw/2026/11/20.tar")
        self.files.update(daily)
        self.files["packs/raw/2026/11/20.tar"] = blob
        _, month_rows = pack.build_pack(
            self.members, "packs/raw/2026/11/month.tar")
        self.files["packs/index/raw-2026-11.jsonl"] = pack.index_bytes(
            month_rows + rows)
        summary, api = self.run_it(execute=True)
        self.assertEqual(summary["deleted"], 4)
        self.assertNotIn("raw/edinet/2026/11/20/zip/D9.zip", api.files)
        self.assertIn("packs/raw/2026/11/20.tar", api.files)

    def test_missing_daily_pack_stops(self):
        daily = {"raw/edinet/2026/11/20/zip/D9.zip": b"PK daily"}
        _, rows = pack.build_pack(daily, "packs/raw/2026/11/20.tar")
        self.files.update(daily)
        _, month_rows = pack.build_pack(
            self.members, "packs/raw/2026/11/month.tar")
        self.files["packs/index/raw-2026-11.jsonl"] = pack.index_bytes(
            month_rows + rows)
        with self.assertRaises(RuntimeError):
            self.run_it(execute=True)

    def test_missing_pack_stops(self):
        del self.files["packs/raw/2026/11/month.tar"]
        with self.assertRaises(RuntimeError):
            self.run_it(execute=True)

    def test_rerun_after_delete_is_idempotent(self):
        _, api = self.run_it(execute=True)
        self.files = api.files
        summary, api2 = self.run_it(execute=True)
        self.assertEqual(summary["deletable"], 0)
        self.assertEqual(summary["deleted"], 0)
        self.assertEqual(api2.commits, [])


if __name__ == "__main__":
    unittest.main()
