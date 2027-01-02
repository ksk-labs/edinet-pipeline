"""tests/equiv_check.py の対象選定・マニフェスト検証の回帰テスト。"""
import contextlib
import importlib.util
import io
import json
import os
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT_PATH = os.path.join(ROOT, "tests", "equiv_check.py")


def _load_module():
    spec = importlib.util.spec_from_file_location(
        "equiv_check_test_target", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _fact(element="jpcrp_cor:NetSales", value=100.0):
    return {
        "element": element,
        "context_start": "2025-04-01",
        "context_end": "2026-03-31",
        "dimension": "",
        "unit": "JPY",
        "value": value,
    }


class EquivCheckTest(unittest.TestCase):
    def setUp(self):
        self.module = _load_module()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.zips_dir = os.path.join(self.tmp.name, "zips")
        self.webcache_dir = os.path.join(self.tmp.name, "webcache")
        os.makedirs(self.zips_dir)
        os.makedirs(self.webcache_dir)
        self.manifest_path = os.path.join(self.tmp.name, "samples.json")
        patcher = mock.patch.object(
            self.module, "MANIFEST", self.manifest_path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _sample(self, doc_id, facts):
        digest, count = self.module.canon_hash(facts)
        return {"doc_id": doc_id, "month": "2026-03",
                "facts": count, "facts_sha256": digest}

    def _write_manifest(self, samples, total_facts=None):
        if total_facts is None:
            total_facts = sum(s["facts"] for s in samples)
        with open(self.manifest_path, "w", encoding="utf-8") as f:
            json.dump({"purpose": "test", "samples": samples,
                       "total_facts": total_facts}, f)

    def _touch_zip(self, doc_id):
        with open(os.path.join(self.zips_dir, doc_id + ".zip"), "wb") as f:
            f.write(b"dummy")

    def _run(self, args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = self.module.main([
                "--zips-dir", self.zips_dir,
                "--webcache-dir", self.webcache_dir] + args)
        return code, out.getvalue()

    def test_unknown_doc_id_fails_without_extraction(self):
        self._write_manifest([self._sample("A", [_fact()])])
        with mock.patch.object(self.module, "extract_facts") as extract:
            code, out = self._run(["--doc-ids", "B"])
        self.assertEqual(code, 1)
        self.assertIn("マニフェストに無い doc_id", out)
        extract.assert_not_called()

    def test_empty_doc_ids_fails(self):
        self._write_manifest([self._sample("A", [_fact()])])
        code, out = self._run(["--doc-ids", " , "])
        self.assertEqual(code, 1)
        self.assertIn("--doc-ids が空です", out)

    def test_empty_manifest_or_total_mismatch_fails(self):
        self._write_manifest([])
        code, out = self._run([])
        self.assertEqual(code, 1)
        self.assertIn("samples", out)
        self._write_manifest(
            [self._sample("A", [_fact()])], total_facts=999)
        code, out = self._run([])
        self.assertEqual(code, 1)
        self.assertIn("total_facts", out)

    def test_pass_and_subset_selection(self):
        facts_a = [_fact(value=100.0), _fact(element="jpcrp_cor:Assets",
                                             value=200.0)]
        facts_b = [_fact(value=300.0)]
        self._write_manifest([
            self._sample("A", facts_a),
            self._sample("B", facts_b),
        ])
        self._touch_zip("A")
        self._touch_zip("B")
        extract_map = {"A": (facts_a, None), "B": (facts_b, None)}

        def fake_extract(zip_path, webcache_dir, out_path):
            doc_id = os.path.basename(zip_path)[:-len(".zip")]
            return extract_map[doc_id]

        with mock.patch.object(self.module, "extract_facts",
                               side_effect=fake_extract):
            code, out = self._run(["--doc-ids", "A"])
        self.assertEqual(code, 0, out)
        self.assertIn("SELECTED DOCS: 1 / 2", out)
        self.assertIn("TOTAL DOCS: 1", out)
        self.assertIn("TOTAL MISMATCH DOCS: 0", out)

    def test_missing_zip_and_hash_mismatch_fail(self):
        facts = [_fact()]
        self._write_manifest([self._sample("A", facts)])
        with mock.patch.object(self.module, "extract_facts") as extract:
            code, out = self._run([])
        self.assertEqual(code, 1)
        self.assertIn("TOTAL MISSING ZIPS: 1", out)
        self.assertIn("TOTAL MISMATCH DOCS: 1", out)
        extract.assert_not_called()

        self._touch_zip("A")
        with mock.patch.object(
                self.module, "extract_facts",
                return_value=([_fact(value=999.0)], None)):
            code, out = self._run([])
        self.assertEqual(code, 1)
        self.assertIn("MISMATCH extracted=1 expected=1", out)

    def test_missing_silver_file_is_reported_as_mismatch(self):
        facts = [_fact()]
        self._write_manifest([self._sample("A", facts)])
        self._touch_zip("A")
        empty_silver_dir = os.path.join(self.tmp.name, "silver")
        os.makedirs(empty_silver_dir)
        with mock.patch.object(
                self.module, "extract_facts", return_value=(facts, None)):
            code, out = self._run(["--silver-dir", empty_silver_dir])
        self.assertEqual(code, 1)
        self.assertIn("Silver 実物を読めません", out)
        self.assertIn("TOTAL SILVER MISMATCHES: 1", out)


if __name__ == "__main__":
    unittest.main()
