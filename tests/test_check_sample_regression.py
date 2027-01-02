"""verification.check_sample_regression のスキーマ・空入力検出テスト。"""
import contextlib
import importlib.util
import io
import os
import tempfile
import unittest

import pyarrow as pa
import pyarrow.parquet as pq

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT_PATH = os.path.join(
    ROOT, "verification", "check_sample_regression.py")

BASE_FIELDS = [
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
]
ACTUAL_SCHEMA = pa.schema(BASE_FIELDS)
EXPECTED_SCHEMA = pa.schema([
    ("doc_id", pa.string()),
    ("cell", pa.string()),
] + BASE_FIELDS[1:])


def _load_module():
    spec = importlib.util.spec_from_file_location(
        "check_sample_regression_test_target", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _row(doc_id="D1", element="jpcrp_cor:NetSales", value=100.0,
         cell="JG-L"):
    return {
        "doc_id": doc_id, "cell": cell, "element": element,
        "value": value, "unit": "JPY",
        "context_start": "2026-01-01", "context_end": "2026-12-31",
        "dimension": "", "submit_at": "2026-03-10 09:00",
        "is_correction": False, "parent_doc_id": None,
        "superseded_by": None, "point_in_time": "as_filed",
    }


def _strip_cell(rows):
    return [{k: v for k, v in r.items() if k != "cell"} for r in rows]


class CheckSampleRegressionTest(unittest.TestCase):
    def setUp(self):
        self.module = _load_module()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.expected = os.path.join(self.tmp.name, "expected.parquet")
        self.actual = os.path.join(self.tmp.name, "actual.parquet")

    def _write(self, path, rows, schema):
        pq.write_table(pa.Table.from_pylist(rows, schema=schema), path)

    def _run(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = self.module.main([
                "--expected", self.expected, "--actual", self.actual])
        return code, out.getvalue()

    def test_ignores_cell_column_and_passes(self):
        rows = [_row(), _row(element="jpcrp_cor:Assets", value=200.0)]
        self._write(self.expected, rows, EXPECTED_SCHEMA)
        self._write(self.actual, _strip_cell(rows), ACTUAL_SCHEMA)
        code, out = self._run()
        self.assertEqual(code, 0, out)
        self.assertIn("結果: 一致", out)

    def test_missing_non_key_column_fails(self):
        rows = [_row()]
        self._write(self.expected, rows, EXPECTED_SCHEMA)
        schema = pa.schema(BASE_FIELDS[:-1])
        actual_rows = [
            {k: v for k, v in r.items()
             if k != "cell" and k != "point_in_time"}
            for r in rows]
        self._write(self.actual, actual_rows, schema)
        code, out = self._run()
        self.assertEqual(code, 1, out)
        self.assertIn("実績に無い列", out)
        self.assertIn("point_in_time", out)
        self.assertIn("スキーマ不一致", out)

    def test_extra_column_in_actual_fails(self):
        rows = [_row()]
        self._write(self.expected, rows, EXPECTED_SCHEMA)
        schema = pa.schema(BASE_FIELDS + [("new_column", pa.string())])
        actual_rows = [
            dict({k: v for k, v in r.items() if k != "cell"},
                 new_column="x")
            for r in rows]
        self._write(self.actual, actual_rows, schema)
        code, out = self._run()
        self.assertEqual(code, 1, out)
        self.assertIn("実績に余分な列", out)
        self.assertIn("new_column", out)

    def test_schema_type_mismatch_fails(self):
        rows = [_row(value=100.0)]
        self._write(self.expected, rows, EXPECTED_SCHEMA)
        schema = pa.schema([
            (name, pa.int64() if name == "value" else typ)
            for name, typ in BASE_FIELDS])
        actual_rows = _strip_cell(rows)
        actual_rows[0]["value"] = 100
        self._write(self.actual, actual_rows, schema)
        code, out = self._run()
        self.assertEqual(code, 1, out)
        self.assertIn("型不一致 value", out)

    def test_both_empty_inputs_fail(self):
        self._write(self.expected, [], EXPECTED_SCHEMA)
        self._write(self.actual, [], ACTUAL_SCHEMA)
        code, out = self._run()
        self.assertEqual(code, 1, out)
        self.assertIn("expected が空", out)
        self.assertIn("actual が空", out)

    def test_missing_key_column_fails_cleanly(self):
        rows = [_row()]
        self._write(self.expected, rows, EXPECTED_SCHEMA)
        schema = pa.schema([c for c in BASE_FIELDS if c[0] != "value"])
        actual_rows = [
            {k: v for k, v in r.items() if k not in ("cell", "value")}
            for r in rows]
        self._write(self.actual, actual_rows, schema)
        code, out = self._run()
        self.assertEqual(code, 1, out)
        self.assertIn("必須列がありません", out)
        self.assertIn("value", out)

    def test_multiset_difference_detected(self):
        rows = [_row(), _row()]
        self._write(self.expected, rows, EXPECTED_SCHEMA)
        self._write(self.actual, _strip_cell(rows[:1]), ACTUAL_SCHEMA)
        code, out = self._run()
        self.assertEqual(code, 1, out)
        self.assertIn("期待にのみある行 1", out)

    def test_nan_values_are_normalized_for_comparison(self):
        rows = [_row(value=float("nan"))]
        self._write(self.expected, rows, EXPECTED_SCHEMA)
        self._write(self.actual, _strip_cell(rows), ACTUAL_SCHEMA)
        code, out = self._run()
        # キー列の value は schema 上 double なので型は一致する。
        # NaN 同士を同一視し、比較自体は失敗しない。
        self.assertNotIn("MISMATCH", out)
        self.assertIn("結果: 一致", out)
        self.assertEqual(code, 0, out)


if __name__ == "__main__":
    unittest.main()
