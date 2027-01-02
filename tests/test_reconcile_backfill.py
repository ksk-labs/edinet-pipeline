"""verification.reconcile_backfill の照合・失敗検出の回帰テスト。"""
import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

import pyarrow as pa
import pyarrow.parquet as pq

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RECONCILE_PATH = os.path.join(
    ROOT, "verification", "reconcile_backfill.py")

_INDEX_SCHEMA = pa.schema([
    ("doc_id", pa.string()),
    ("submit_at", pa.string()),
    ("xbrl_flag", pa.bool_()),
    ("raw_zip_path", pa.string()),
    ("doc_type", pa.string()),
])

_SILVER_SCHEMA = pa.schema([
    ("doc_id", pa.string()),
    ("element", pa.string()),
    ("value", pa.float64()),
    ("unit", pa.string()),
    ("context_start", pa.string()),
    ("context_end", pa.string()),
    ("dimension", pa.string()),
    ("submit_at", pa.string()),
    ("is_correction", pa.bool_()),
    ("parent_doc_id", pa.string()),
    ("superseded_by", pa.string()),
    ("point_in_time", pa.string()),
])


def _load_reconcile():
    spec = importlib.util.spec_from_file_location(
        "reconcile_backfill_test_target", RECONCILE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _silver_rows(doc_counts):
    rows = []
    for doc_id, count in doc_counts.items():
        for i in range(count):
            rows.append({
                "doc_id": doc_id,
                "element": f"jpcrp_cor:Element{i}",
                "value": float(i),
                "unit": "JPY",
                "context_start": "2026-01-01",
                "context_end": "2026-03-31",
                "dimension": "",
                "submit_at": "2026-03-10 09:00",
                "is_correction": False,
                "parent_doc_id": None,
                "superseded_by": None,
                "point_in_time": "as_filed",
            })
    return rows


def _write_index(path, rows):
    pq.write_table(pa.Table.from_pylist(rows, schema=_INDEX_SCHEMA), path)


def _index_row(doc_id, submit_at="2026-03-10 09:00", xbrl=True,
               raw_zip_path="raw/edinet/x.zip", doc_type="120"):
    return {"doc_id": doc_id, "submit_at": submit_at,
            "xbrl_flag": xbrl, "raw_zip_path": raw_zip_path,
            "doc_type": doc_type}


def _write_jsonl(path, entries):
    with open(path, "w", encoding="utf-8") as f:
        for e in entries:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")


class ReconcileMainTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache_dir = os.path.join(self.tmp.name, "cache")
        os.makedirs(self.cache_dir)
        self.index_path = os.path.join(self.tmp.name, "index.parquet")
        self.reconcile = _load_reconcile()
        self.download_calls = []

        def fake_download(url, dest, refresh=False, timeout=60):
            self.download_calls.append((url, dest, refresh))
            if os.path.exists(dest) and not refresh:
                return False
            raise FileNotFoundError(f"テスト用キャッシュに無い: {url}")

        patcher = mock.patch.object(
            self.reconcile, "_download", side_effect=fake_download)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _write_month(self, month, ledger_entries, silver_counts,
                     parse_entries=None, acquisition_entries=None,
                     silver_schema=_SILVER_SCHEMA, silver_rows=None):
        _write_jsonl(
            os.path.join(self.cache_dir, f"{month}-ledger.jsonl"),
            ledger_entries)
        rows = (_silver_rows(silver_counts)
                if silver_rows is None else silver_rows)
        pq.write_table(
            pa.Table.from_pylist(rows, schema=silver_schema),
            os.path.join(self.cache_dir, f"{month}-silver.parquet"))
        if parse_entries is not None:
            _write_jsonl(
                os.path.join(self.cache_dir, f"{month}-parse.jsonl"),
                parse_entries)
        if acquisition_entries is not None:
            _write_jsonl(
                os.path.join(self.cache_dir,
                             f"{month}-acquisition.jsonl"),
                acquisition_entries)

    def _run(self):
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = self.reconcile.main([
                "--index", self.index_path, "--since", "2026-03-01",
                "--until", "2026-03-31",
                "--cache-dir", self.cache_dir])
        result = json.loads(out.getvalue())
        return code, result, err.getvalue()

    def test_pass_with_recovered_and_explained_extra(self):
        _write_index(self.index_path, [
            _index_row("D1", raw_zip_path="raw/x.zip"),
            _index_row("D2", raw_zip_path="raw/x.zip"),
            _index_row("R", raw_zip_path=None),
        ])
        self._write_month(
            "2026-03",
            [
                {"doc_id": "D1", "status": "ok", "rows": 2},
                {"doc_id": "D2", "status": "ok", "rows": 1},
            ],
            {"D1": 2, "D2": 1, "R": 1},
            parse_entries=[{"doc_id": "R", "status": "ok", "rows": 1}],
            acquisition_entries=[
                {"doc_id": "R", "kind": "zip", "status": "ok"},
                {"doc_id": "R", "kind": "pdf", "status": "ok"},
            ])
        code, result, _ = self._run()
        self.assertEqual(code, 0)
        self.assertEqual(result["status"], "pass")
        self.assertEqual(result["failures"], {})
        self.assertEqual(result["coverage"]["parquet_rows"], 4)
        self.assertEqual(result["coverage"]["ledger_rows"], 3)
        self.assertEqual(
            result["missing_classification"]["recovered"], ["R"])
        self.assertEqual(
            result["missing_classification"]["unexplained"], [])
        self.assertEqual(
            [(d["doc_id"], d["rows"])
             for d in result["explained_extra_parquet_docs"]], [("R", 1)])
        self.assertEqual(result["unexplained_extra_parquet_docs"], [])
        self.assertEqual(result["schema_mismatches"], [])

    def test_unexplained_extra_parquet_doc_fails(self):
        _write_index(self.index_path, [_index_row("D1")])
        self._write_month(
            "2026-03",
            [{"doc_id": "D1", "status": "ok", "rows": 1}],
            {"D1": 1, "X": 2},
            parse_entries=[{"doc_id": "X", "status": "failed",
                            "error_kind": "RuntimeError"}])
        code, result, _ = self._run()
        self.assertEqual(code, 1)
        self.assertEqual(result["status"], "fail")
        self.assertEqual(result["failures"].get(
            "unexplained_extra_parquet_docs"), 1)
        self.assertEqual(
            [d["doc_id"] for d in result["unexplained_extra_parquet_docs"]],
            ["X"])
        self.assertEqual(
            result["unexplained_extra_parquet_docs"][0]["parse_status"],
            "failed")

    def test_ok_ledger_without_rows_fails(self):
        _write_index(self.index_path, [_index_row("D1")])
        self._write_month(
            "2026-03",
            [{"doc_id": "D1", "status": "ok"}],
            {})
        code, result, _ = self._run()
        self.assertEqual(code, 1)
        self.assertEqual(result["status"], "fail")
        self.assertGreaterEqual(
            result["failures"].get("invalid_ledger_entries", 0), 1)
        self.assertEqual(
            result["invalid_ledger_entries"][0]["reason"], "invalid_rows")

    def test_schema_drift_fails(self):
        _write_index(self.index_path, [_index_row("D1")])
        drift_schema = pa.schema([("doc_id", pa.string())])
        self._write_month(
            "2026-03",
            [{"doc_id": "D1", "status": "ok", "rows": 1}],
            {"D1": 1},
            silver_schema=drift_schema,
            silver_rows=[{"doc_id": "D1"}])
        code, result, _ = self._run()
        self.assertEqual(code, 1)
        self.assertEqual(result["failures"].get("schema_mismatches"), 1)
        details = result["schema_mismatches"][0]
        self.assertIn("element", details["missing_columns"])
        self.assertIn("value", details["missing_columns"])

    def test_empty_population_fails_without_downloads(self):
        _write_index(self.index_path, [
            _index_row("D1", xbrl=False),
            _index_row("D2", submit_at="2025-03-10 09:00"),
        ])
        code, result, _ = self._run()
        self.assertEqual(code, 1)
        self.assertEqual(result["status"], "fail")
        self.assertEqual(result["failures"], {"empty_population": 1})
        self.assertEqual(self.download_calls, [])

    def test_missing_month_file_fails(self):
        _write_index(self.index_path, [_index_row("D1")])
        code, result, _ = self._run()
        self.assertEqual(code, 1)
        self.assertEqual(result["failures"].get("missing_month_files"), 1)
        self.assertEqual(
            result["missing_month_files"][0]["month"], "2026-03")

    def test_failed_remaining_and_unexplained_no_zip_fail(self):
        _write_index(self.index_path, [
            _index_row("D1"),
            _index_row("U", raw_zip_path=None),
        ])
        self._write_month(
            "2026-03",
            [
                {"doc_id": "D1", "status": "failed",
                 "error_kind": "convert_error"},
            ],
            {},
            parse_entries=[],
            acquisition_entries=[])
        code, result, _ = self._run()
        self.assertEqual(code, 1)
        self.assertEqual(result["failures"].get("failed_remaining"), 1)
        self.assertEqual(result["missing_classification"]["unexplained"],
                         ["U"])
        self.assertEqual(result["missing_classification"]["total"], 1)


class ClassifyMissingHardeningTest(unittest.TestCase):
    def setUp(self):
        self.reconcile = _load_reconcile()
        self.no_zip = [{"doc_id": "X",
                        "submit_at": "2026-03-13 09:00"}]
        self.acq_ok = {"X": {"kind": "zip", "status": "ok"}}

    def _classify(self, parsed, doc_rows, acquired=None):
        acq = self.acq_ok if acquired is None else acquired
        return self.reconcile.classify_missing(
            self.no_zip, {"X": parsed} if parsed is not None else {},
            acq, doc_rows)

    def test_missing_rows_with_no_parquet_is_not_recovered(self):
        result = self._classify({"status": "ok"}, {})
        self.assertEqual(result["recovered"], [])
        self.assertEqual(result["unexplained"], ["X"])

    def test_ok_with_rows_but_doc_absent_from_parquet_is_not_recovered(self):
        result = self._classify({"status": "ok", "rows": 10}, {})
        self.assertEqual(result["recovered"], [])
        self.assertEqual(result["unexplained"], ["X"])

    def test_bool_or_negative_rows_are_not_recovered(self):
        for rows in (True, -1, "10", None):
            with self.subTest(rows=rows):
                result = self._classify(
                    {"status": "ok", "rows": rows}, {"X": 10})
                self.assertEqual(result["recovered"], [])
                self.assertEqual(result["unexplained"], ["X"])

    def test_explicit_matching_rows_is_recovered(self):
        result = self._classify(
            {"status": "ok", "rows": 10}, {"X": 10})
        self.assertEqual(result["recovered"], ["X"])
        self.assertEqual(result["unexplained"], [])


class DownloadAtomicityTest(unittest.TestCase):
    def test_failed_refresh_preserves_old_file_and_removes_tmp(self):
        module = _load_reconcile()
        with tempfile.TemporaryDirectory() as td:
            dest = os.path.join(td, "cached.bin")
            with open(dest, "wb") as f:
                f.write(b"old")

            class BrokenResponse:
                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

                def read(self, n):
                    raise OSError("connection reset")

            with mock.patch.object(module.urllib.request, "urlopen",
                                   return_value=BrokenResponse()):
                with self.assertRaises(OSError):
                    module._download("http://example.invalid/x", dest,
                                     refresh=True)
            with open(dest, "rb") as f:
                self.assertEqual(f.read(), b"old")
            self.assertEqual(os.listdir(td), ["cached.bin"])

    def test_successful_download_replaces_atomically(self):
        module = _load_reconcile()
        with tempfile.TemporaryDirectory() as td:
            dest = os.path.join(td, "cached.bin")

            class Response:
                def __init__(self):
                    self.chunks = [b"new", b""]

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

                def read(self, n):
                    return self.chunks.pop(0)

            with mock.patch.object(module.urllib.request, "urlopen",
                                   return_value=Response()):
                self.assertTrue(
                    module._download("http://example.invalid/x", dest))
            with open(dest, "rb") as f:
                self.assertEqual(f.read(), b"new")
            self.assertEqual(os.listdir(td), ["cached.bin"])


if __name__ == "__main__":
    unittest.main()
