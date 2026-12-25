import os
import tempfile
import unittest
from unittest import mock

from pipeline import pack_regen as pr
from pipeline.pack import build_pack, index_bytes
from pipeline.pack_regen import select_targets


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


class StaleReadbackTest(unittest.TestCase):
    def test_stale_pack_and_index_do_not_delete(self):
        # 包みと索引がそろって別内容（古い読み戻し）でも削除されない
        found = {"statements/diag/a.json": 3}
        members = {"statements/diag/a.json": b"abc"}
        stale_blob, stale_rows = build_pack(
            {"statements/diag/a.json": b"XYZ"}, pr.PACK_PATH)
        commits = []

        class FakeApi:
            def create_commit(self, **kw):
                commits.append(kw)

        with tempfile.TemporaryDirectory() as tmp:
            pf = os.path.join(tmp, "pack.tar")
            inf = os.path.join(tmp, "index.jsonl")
            with open(pf, "wb") as f:
                f.write(stale_blob)
            with open(inf, "wb") as f:
                f.write(index_bytes(stale_rows))
            with mock.patch.object(pr, "HfApi", lambda: FakeApi()), \
                    mock.patch.object(pr, "list_targets",
                                      lambda a, r: dict(found)), \
                    mock.patch.object(pr, "download_members",
                                      lambda repo, targets: dict(members)), \
                    mock.patch.object(
                        pr, "hf_hub_download",
                        lambda repo, p, repo_type=None, force_download=False:
                        pf if p == pr.PACK_PATH else inf):
                with self.assertRaises(RuntimeError):
                    pr.run("repo", execute=True)
        # 包み配置の1コミットだけで、削除コミットは出ない
        self.assertEqual(len(commits), 1)


if __name__ == "__main__":
    unittest.main()
