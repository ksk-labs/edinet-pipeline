"""pipeline.pack_existing のテスト (既存分の月次詰め込み、削除なし)。

実行: リポジトリのルートで `python -m unittest discover -s tests`
"""
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from huggingface_hub.errors import EntryNotFoundError

from pipeline import pack, pack_existing


class FakeApi:
    """remote を dict で保持する偽 HfApi。削除操作は持たない。"""

    def __init__(self, remote):
        self.remote = remote
        self.commits = 0

    def list_repo_tree(self, repo, path_in_repo=None, recursive=True,
                       repo_type="dataset"):
        prefix = path_in_repo.rstrip("/") + "/"
        return [SimpleNamespace(path=p, size=len(b))
                for p, b in sorted(self.remote.items())
                if p.startswith(prefix)]

    def get_paths_info(self, repo, paths, repo_type="dataset"):
        return [SimpleNamespace(path=p) for p in paths if p in self.remote]

    def create_commit(self, repo_id, repo_type, operations,
                      commit_message):
        self.commits += 1
        for op in operations:
            assert op.__class__.__name__ == "CommitOperationAdd", op
            with open(op.path_or_fileobj, "rb") as f:
                self.remote[op.path_in_repo] = f.read()


def make_download(remote, broken=()):
    def download(repo_id, filename, repo_type="dataset", local_dir=None,
                 force_download=False):
        if filename in broken or filename not in remote:
            raise EntryNotFoundError(filename)
        path = os.path.join(local_dir, filename)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(remote[filename])
        return path
    return download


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
               api=None, broken=()):
        api = api or FakeApi(self.remote)
        with mock.patch.object(pack_existing, "hf_hub_download",
                               make_download(api.remote, broken)):
            summary = pack_existing.run(
                kind, month, dry_run=dry_run, api=api, work_dir=self.work)
        return summary, api

    def test_dry_run_reports_counts_without_upload(self):
        summary, api = self.run_it(dry_run=True)
        self.assertEqual(summary["members"], 3)
        self.assertEqual(
            summary["total_bytes"],
            sum(len(self.remote[p]) for p in self.remote
                if p.startswith("raw/edinet/2026/11/")))
        self.assertGreater(summary["pack_size_estimate"],
                           summary["total_bytes"])
        self.assertFalse(summary["uploaded"])
        self.assertEqual(api.commits, 0)
        self.assertNotIn("packs/raw/2026/11/month.tar", api.remote)

    def test_execute_packs_verifies_and_keeps_individuals(self):
        summary, api = self.run_it()
        self.assertTrue(summary["uploaded"])
        self.assertTrue(summary["verified"])
        self.assertIn("elapsed_sec", summary)
        blob = api.remote["packs/raw/2026/11/month.tar"]
        self.assertEqual(summary["pack_size"], len(blob))
        rows = pack.parse_index(api.remote["packs/index/raw-2026-11.jsonl"])
        self.assertTrue(pack.verify_pack(blob, rows))
        members = pack.read_pack(blob)
        for path, body in members.items():
            self.assertEqual(body, self.remote[path])
        # 個別ファイルは消さない
        for path in members:
            self.assertIn(path, api.remote)

    def test_rerun_is_idempotent_without_reupload(self):
        _summary, api = self.run_it()
        summary, _ = self.run_it(api=api)
        self.assertTrue(summary["already_packed"])
        self.assertFalse(summary["uploaded"])
        self.assertTrue(summary["verified"])
        self.assertEqual(api.commits, 1)

    def test_statements_doc_prefix_and_paths(self):
        self.remote = {
            "statements/doc/2026-11/OKDOC.json": b'{"doc_id":"OKDOC"}',
            "statements/doc/2026-11/PARTDOC.json": b'{"doc_id":"PART"}',
        }
        summary, api = self.run_it(kind="statements-doc")
        self.assertTrue(summary["verified"])
        self.assertIn("packs/statements-doc/2026/11/month.tar", api.remote)
        rows = pack.parse_index(
            api.remote["packs/index/statements-doc-2026-11.jsonl"])
        self.assertEqual({r["path"] for r in rows}, set(self.remote)
                         - {"packs/statements-doc/2026/11/month.tar",
                            "packs/index/statements-doc-2026-11.jsonl"})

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
        summary, api = self.run_it(kind="statements-doc")
        self.assertEqual(summary["carried_members"], 1)
        members = pack.read_pack(
            api.remote["packs/statements-doc/2026/11/month.tar"])
        self.assertEqual(set(members),
                         {"statements/doc/2026-11/OLD.json",
                          "statements/doc/2026-11/NEW.json"})

    def test_conflicting_member_stops_without_upload(self):
        carried = {"raw/edinet/2026/11/16/zip/D1.zip": b"PK different"}
        blob, rows = pack.build_pack(carried, "packs/raw/2026/11/month.tar")
        self.remote["packs/raw/2026/11/month.tar"] = blob
        self.remote["packs/index/raw-2026-11.jsonl"] = \
            pack.index_bytes(rows)
        api = FakeApi(self.remote)
        with self.assertRaises(RuntimeError):
            self.run_it(api=api)
        self.assertEqual(api.commits, 0)
        self.assertEqual(api.remote["packs/raw/2026/11/month.tar"], blob)

    def test_existing_pack_listed_but_undownloadable_stops(self):
        self.remote["packs/raw/2026/11/month.tar"] = b"existing"
        api = FakeApi(self.remote)
        with self.assertRaises(RuntimeError):
            self.run_it(api=api, broken={"packs/raw/2026/11/month.tar"})
        self.assertEqual(api.commits, 0)
        self.assertEqual(api.remote["packs/raw/2026/11/month.tar"],
                         b"existing")

    def test_daily_pack_rows_in_index_still_verify(self):
        # 月次索引は日次包み (discovery・reacquire) の行と共有。
        # 日次行があっても読み戻し照合は月次包みの行だけで行い、
        # verified に到達し、日次行は索引に残る。
        daily = {"raw/edinet/2026/11/20/zip/D9.zip": b"PK daily"}
        _blob, daily_rows = pack.build_pack(
            daily, "packs/raw/2026/11/20.tar")
        self.remote["packs/raw/2026/11/20.tar"] = _blob
        self.remote["packs/index/raw-2026-11.jsonl"] = \
            pack.index_bytes(daily_rows)
        summary, api = self.run_it()
        self.assertTrue(summary["uploaded"])
        self.assertTrue(summary["verified"])
        rows = pack.parse_index(api.remote["packs/index/raw-2026-11.jsonl"])
        self.assertIn("packs/raw/2026/11/20.tar",
                      {r["pack"] for r in rows})
        # 再実行も冪等に verified へ到達する
        summary, _ = self.run_it(api=api)
        self.assertTrue(summary["verified"])
        self.assertEqual(api.commits, 1)

    def test_invalid_month_and_kind_rejected(self):
        with self.assertRaises(ValueError):
            self.run_it(month="2026-13-01")
        with self.assertRaises(ValueError):
            pack_existing.target_prefix("unknown", "2026-11")


if __name__ == "__main__":
    unittest.main()
