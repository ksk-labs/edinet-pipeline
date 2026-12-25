import unittest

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


if __name__ == "__main__":
    unittest.main()
