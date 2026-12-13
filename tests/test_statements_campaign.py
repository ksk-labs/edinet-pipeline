"""工程3 財務諸表 JSON 生成キャンペーンの回帰テスト。

- マニフェストは有報・訂正有報だけを対象とし、段階1に企業分の
  全社直近年度とその訂正、段階3にファンド分を割り当てる。
- 再開判定は台帳 ok / skipped を飛ばし、partial / failed を再試行する。
- 月次生成は書類 JSON を書いてから台帳へ記録し、理由コードを残す。
- 集約は台帳と書類 JSON の sha256 を突き合わせ、欠けを公開しない。
- 生成器は作業場所を設定でき、抽出キャッシュから書類 JSON を組み立てる。
"""
import hashlib
import io
import json
import os
import shutil
import tarfile
import tempfile
import unittest
import zipfile
from contextlib import redirect_stderr
from types import SimpleNamespace
from unittest import mock

import pyarrow as pa
import pyarrow.parquet as pq
from huggingface_hub.errors import EntryNotFoundError, HfHubHTTPError

from pipeline import hf_sync
from pipeline.statements import campaign, generator, textblock
from pipeline.statements.extractors.common import safe_extract_zip


def _index_row(doc_id, **overrides):
    row = {
        "doc_id": doc_id,
        "edinet_code": "E00001",
        "code": "JP:12340",
        "company_name": "提出者株式会社",
        "submit_at": "2026-11-16 09:00",
        "title": "有価証券報告書",
        "doc_type": "120",
        "fund_code": None,
        "period_start": "2025-04-01",
        "period_end": "2026-03-31",
        "accounting_standard": "日本基準",
        "form_code": "030000",
        "ordinance_code": "010",
        "parent_doc_id": None,
        "xbrl_flag": True,
        "raw_zip_path": "raw/edinet/year=2026/month=11/day=16"
                        f"/zip/{doc_id}.zip",
    }
    row.update(overrides)
    return row


class ManifestTest(unittest.TestCase):
    def test_stages_latest_company_amendment_and_fund(self):
        rows = campaign.build_manifest([
            _index_row("OLD", submit_at="2025-11-16 09:00",
                       period_start="2024-04-01",
                       period_end="2025-03-31"),
            _index_row("NEW"),
            _index_row("AMEND", doc_type="130", parent_doc_id="NEW",
                       submit_at="2026-12-01 09:00"),
            _index_row("FUND", edinet_code="E00002", fund_code="G00001",
                       ordinance_code="030"),
            _index_row("OTHER", doc_type="140"),
        ], catalog_rows=[{
            "docID": "RECENT", "docTypeCode": "120",
            "ordinanceCode": "010", "edinetCode": "E00003",
            "secCode": "99990", "filerName": "直近株式会社",
            "submitDateTime": "2026-12-10 09:00",
            "periodStart": "2025-04-01", "periodEnd": "2026-03-31",
            "xbrlFlag": "1",
        }])
        by_id = {r["doc_id"]: r for r in rows}
        self.assertNotIn("OTHER", by_id)
        self.assertEqual(by_id["OLD"]["stage"], 2)
        self.assertEqual(by_id["NEW"]["stage"], 1)
        self.assertEqual(by_id["AMEND"]["stage"], 1)
        self.assertEqual(by_id["FUND"]["stage"], 3)
        self.assertEqual(by_id["RECENT"]["stage"], 1)
        self.assertEqual(by_id["NEW"]["sec_code"], "12340")
        self.assertEqual(by_id["RECENT"]["source"], "v2_catalog")

    def test_catalog_fills_missing_index_fields(self):
        rows = campaign.build_manifest(
            [_index_row("D1", period_end=None, title=None)],
            catalog_rows=[{
                "docID": "D1", "docTypeCode": "120",
                "periodEnd": "2026-03-31",
                "docDescription": "有価証券報告書",
            }])
        self.assertEqual(rows[0]["period_end"], "2026-03-31")
        self.assertEqual(rows[0]["doc_description"], "有価証券報告書")
        self.assertEqual(rows[0]["source"], "v1_index+v2_catalog")


class ResumeTest(unittest.TestCase):
    def test_ok_and_skipped_are_done_partial_and_failed_retry(self):
        rows = [{"doc_id": d, "stage": 1, "submit_at": "2026-11-16"}
                for d in ("OK", "SKIP", "PART", "FAIL", "NEW")]
        entries = [
            {"doc_id": "OK", "status": "ok",
             "generator_version": generator.GENERATOR_VERSION,
             "processed_at": "2026-12-12T00:00:00+00:00"},
            {"doc_id": "SKIP", "status": "skipped",
             "generator_version": generator.GENERATOR_VERSION,
             "processed_at": "2026-12-12T00:00:00+00:00"},
            {"doc_id": "PART", "status": "partial",
             "generator_version": generator.GENERATOR_VERSION,
             "processed_at": "2026-12-12T00:00:00+00:00"},
            {"doc_id": "FAIL", "status": "failed",
             "generator_version": generator.GENERATOR_VERSION,
             "processed_at": "2026-12-12T00:00:00+00:00"},
            # 古い ok より新しい partial が現在の状態になる。
            {"doc_id": "PART", "status": "ok",
             "generator_version": generator.GENERATOR_VERSION,
             "processed_at": "2026-12-11T00:00:00+00:00"},
        ]
        pending = campaign.pending_rows(rows, entries, stage=1)
        self.assertEqual([r["doc_id"] for r in pending],
                         ["FAIL", "NEW", "PART"])


class GeneratorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_configure_pdf_index_and_build_from_extractor_cache(self):
        workspace = os.path.join(self.tmp, "doc-work")
        generator.configure(
            workspace, pdf_index={"2026/11/16": {"D1.pdf"}})
        self.assertEqual(
            generator.pdf_url_for("D1", "2026-11-16 09:00"),
            "https://huggingface.co/datasets/"
            "Yoshi-Dai/financial-lakehouse-v2/resolve/main/"
            "raw/edinet/2026/11/16/pdf/D1.pdf")
        self.assertIsNone(generator.pdf_url_for("D2", "2026-11-16 09:00"))

        zip_path = os.path.join(workspace, "zips", "D1.zip")
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("XBRL/PublicDoc/main.xbrl", "<xbrl/>")
        caches = {
            "tree-D1.json": {
                "instance": "main.xbrl", "extractor_version": 1,
                "linkroles": [], "trees": {}, "se_trees": {},
                "notes_trees": {}, "notes_roles_all": [],
                "segment_trees": {}, "segment_roles_all": [],
                "facts": [], "textblocks": [],
            },
        }
        for name, value in caches.items():
            with open(os.path.join(workspace, "work", name), "w",
                      encoding="utf-8") as fh:
                json.dump(value, fh)
        doc, _stats, status, reasons = generator.build(
            "D1",
            {"D1": {
                "docID": "D1", "edinetCode": "E00001",
                "secCode": "12340", "filerName": "提出者株式会社",
                "docTypeCode": "120",
                "periodStart": "2025-04-01", "periodEnd": "2026-03-31",
                "submitDateTime": "2026-11-16 09:00",
            }},
            [{"element": "jppfs_cor:Assets",
              "context_start": "2026-03-31", "context_end": "2026-03-31",
              "dimension": "", "value": 100.0}])
        self.assertEqual(status, "partial")
        self.assertIn("NO_STATEMENTS", reasons)
        self.assertEqual(doc["generation_status"], "partial")
        self.assertTrue(doc["pdf_url"].endswith("/D1.pdf"))

    def test_old_extractor_cache_is_reextracted_once(self):
        # 統合前の抽出器4本のキャッシュ（extractor_version なし）は
        # 再利用せず、統合抽出器を1回だけ実行する。
        workspace = os.path.join(self.tmp, "doc-work")
        generator.configure(workspace, pdf_index={})
        zip_path = os.path.join(workspace, "zips", "D1.zip")
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("XBRL/PublicDoc/main.xbrl", "<xbrl/>")
        out = os.path.join(workspace, "work", "tree-D1.json")
        with open(out, "w", encoding="utf-8") as fh:
            json.dump({"instance": "main.xbrl", "trees": {}}, fh)

        def fake_run(cmd, **_kwargs):
            self.assertTrue(cmd[1].endswith("pre_tree.py"))
            with open(cmd[4], "w", encoding="utf-8") as fh:
                json.dump({"instance": "main.xbrl",
                           "extractor_version": 1, "trees": {}}, fh)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with mock.patch.object(generator.subprocess, "run",
                               side_effect=fake_run) as run:
            self.assertEqual(generator.extract_tree("D1"), out)
            # 新キャッシュは再利用し、2回目は実行しない。
            self.assertEqual(generator.extract_tree("D1"), out)
        self.assertEqual(run.call_count, 1)

    def test_textblock_amount_grammar_rejects_unreadable_cells(self):
        self.assertEqual(textblock.parse_amount("△1,234"), -1234)
        with self.assertRaises(Exception):
            textblock.parse_amount("約1,234")

    def test_safe_extract_zip_rejects_parent_escape(self):
        zip_path = os.path.join(self.tmp, "bad.zip")
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("../escape.txt", "x")
        with zipfile.ZipFile(zip_path) as zf:
            with self.assertRaises(ValueError):
                safe_extract_zip(zf, os.path.join(self.tmp, "out"))


class GeneratorFixTest(unittest.TestCase):
    """部分生成670件の根本原因修正（生成器版4）の回帰テスト。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.workspace = os.path.join(self.tmp, "doc-work")
        generator.configure(self.workspace, pdf_index={})
        zip_path = os.path.join(self.workspace, "zips", "D1.zip")
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("XBRL/PublicDoc/main.xbrl", "<xbrl/>")

    def _row(self, local, ns, label, depth=1, abstract=False):
        return {"depth": depth, "local": local, "ns": ns,
                "label_ja": label, "abstract": abstract}

    def _build(self, trees, notes_trees, segment_trees, silver):
        caches = {
            "tree-D1.json": {
                "instance": "main.xbrl", "extractor_version": 1,
                "linkroles": [], "trees": trees, "se_trees": {},
                "notes_trees": notes_trees,
                "notes_roles_all": list(notes_trees),
                "segment_trees": segment_trees,
                "segment_roles_all": list(segment_trees),
                "facts": [], "textblocks": []},
        }
        for name, value in caches.items():
            with open(os.path.join(self.workspace, "work", name), "w",
                      encoding="utf-8") as fh:
                json.dump(value, fh)
        return generator.build(
            "D1",
            {"D1": {"docID": "D1", "edinetCode": "E00001",
                    "secCode": "12340", "filerName": "提出者株式会社",
                    "docTypeCode": "120", "periodStart": "2025-04-01",
                    "periodEnd": "2026-03-31",
                    "submitDateTime": "2026-11-16 09:00"}},
            silver)

    def _fact(self, element, start, end, value, dimension="",
              unit="iso4217:JPY"):
        return {"element": element, "context_start": start,
                "context_end": end, "dimension": dimension,
                "value": value, "unit": unit}

    def test_notes_independent_segment_periods_and_jpy_priority(self):
        jppfs = "http://disclosure.edinet-fsa.go.jp/taxonomy/jppfs/2025-11-01/jppfs_cor"
        jpigp = "http://disclosure.edinet-fsa.go.jp/taxonomy/jpigp/2025-11-01/jpigp_cor"
        jpcrp = "http://disclosure.edinet-fsa.go.jp/taxonomy/jpcrp/2025-11-01/jpcrp_cor"
        trees = {
            "BS:http://x/role/jppfs/rol_ConsolidatedBalanceSheet": {
                "rows": [self._row("Assets", jppfs, "資産合計")]},
            "PL:http://x/role/jppfs/rol_ConsolidatedStatementOfIncome": {
                "rows": [self._row("OperatingIncome", jppfs, "営業利益")]},
        }
        notes_uri = ("http://x/role/jpigp/rol_NotesIntangibleAssets"
                     "ConsolidatedFinancialStatementsIFRS")
        notes_trees = {notes_uri: {
            "kind": None, "basis": "consolidated",
            "topic": "IntangibleAssets",
            "heading_element": "jpigp_cor:IntangibleAssetsHeading",
            "heading_label_ja": "注記事項－無形資産",
            "definition": None,
            "rows": [self._row("IntangibleAssetsLineItems", jpigp, "",
                               depth=0, abstract=True),
                     self._row("IntangibleAssets", jpigp, "無形資産")]}}
        seg_uri = ("http://x/role/jpcrp/rol_NotesSegmentInformationEtc"
                   "ConsolidatedFinancialStatements-06")
        segment_trees = {seg_uri: {
            "basis": "consolidated", "section": "06", "definition": None,
            "rows": [
                self._row("OperatingSegmentsAxis", jpcrp, "", depth=0,
                          abstract=True),
                self._row("ReportableSegmentsMember", jpcrp, "報告セグメント計"),
                self._row("EntityTotalMember", jpcrp, "連結財務諸表計上額"),
                self._row("SegmentInformationLineItems", jpcrp, "", depth=0,
                          abstract=True),
                self._row("Goodwill", jppfs, "のれん残高"),
            ]}}
        silver = [
            # 二通貨タグ付け: JPY を正とし競合にしない
            self._fact("jppfs_cor:Assets", "2026-03-31", "2026-03-31", 100.0),
            self._fact("jppfs_cor:Assets", "2026-03-31", "2026-03-31", 1.0,
                       unit="iso4217:USD"),
            self._fact("jppfs_cor:OperatingIncome", "2025-04-01",
                       "2026-03-31", 50.0),
            self._fact("jpigp_cor:IntangibleAssets", "2025-04-01",
                       "2026-03-31", 30.0),
            # のれん残高は instant のみ（期間推定では落ちていた形）
            self._fact("jppfs_cor:Goodwill", "2026-03-31", "2026-03-31",
                       10.0, dimension="jpcrp_cor:ReportableSegmentsMember"),
        ]
        doc, stats, status, reasons = self._build(
            trees, notes_trees, segment_trees, silver)
        self.assertNotIn("SILVER_VALUE_CONFLICT:1", reasons)
        self.assertFalse(any(r.startswith("NOTES_") for r in reasons),
                         reasons)
        self.assertFalse(any(r.startswith("SEGMENT_EMPTY")
                             for r in reasons), reasons)
        # 注記は本体表ではなく doc の notes に独立して入る
        self.assertEqual(len(doc["notes"]), 1)
        note = doc["notes"][0]
        self.assertEqual(note["topic"], "IntangibleAssets")
        self.assertEqual(
            note["sections"][0]["rows"][0]["values"], [30.0])
        for st in doc["statements"]:
            self.assertNotIn("notes", st)
        # セグメント表は本体期間で生成され instant 残高が入る
        self.assertEqual(len(doc["segments"]), 1)
        seg = doc["segments"][0]
        self.assertEqual(seg["periods"][0]["end"], "2026-03-31")
        self.assertIn(10.0, seg["rows"][0]["values"][0])
        # BS の値は JPY 側
        bs = next(s for s in doc["statements"] if s["kind"] == "BS")
        self.assertEqual(bs["rows"][0]["values"], [100.0])

    def test_recon_table_header_unit_and_anchor_all_rows(self):
        # 見出しセル内の括弧単位で表が読める
        raw = [["利益", "前連結会計年度（百万円）", "当連結会計年度（百万円）"],
               ["報告セグメント計", "90", "100"],
               ["全社費用", "△10", "△20"],
               ["連結財務諸表計上額", "80", "80"]]
        parsed, _ = generator.parse_segment_reconciliation_table(raw)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["unit_yen"], 1_000_000)
        self.assertEqual(parsed[0]["segment_total"][0], 100_000_000)

    def test_recon_anchor_matches_ordinary_income_by_value(self):
        # 指標名「利益」が経常利益行に対応する形。名前の列挙ではなく
        # 値のアンカー照合で特定できること。
        jppfs = "http://disclosure.edinet-fsa.go.jp/taxonomy/jppfs/2025-11-01/jppfs_cor"
        jpcrp = "http://disclosure.edinet-fsa.go.jp/taxonomy/jpcrp/2025-11-01/jpcrp_cor"
        zip_path = os.path.join(self.workspace, "zips", "D1.zip")
        html = (
            "<html><body>"
            '<ix:nonNumeric name="jpcrp_cor:DescriptionOfNatureAndAmounts'
            'OfDifferencesBetweenReportableSegmentsTotalAndFinancial'
            'StatementsTextBlock"><table>'
            "<tr><td>利益</td><td>前連結会計年度（百万円）</td>"
            "<td>当連結会計年度（百万円）</td></tr>"
            "<tr><td>報告セグメント計</td><td>90</td><td>100</td></tr>"
            "<tr><td>全社費用</td><td>△10</td><td>△20</td></tr>"
            "<tr><td>連結財務諸表計上額</td><td>80</td><td>80</td></tr>"
            "</table></ix:nonNumeric></body></html>")
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("XBRL/PublicDoc/main.xbrl", "<xbrl/>")
            zf.writestr("XBRL/PublicDoc/doc_ixbrl.htm", html)
        trees = {"PL:http://x/role/jppfs/rol_ConsolidatedStatementOfIncome": {
            "rows": [self._row("OperatingIncome", jppfs, "営業利益")]}}
        seg_uri = ("http://x/role/jpcrp/rol_NotesSegmentInformationEtc"
                   "ConsolidatedFinancialStatements-02")
        segment_trees = {seg_uri: {
            "basis": "consolidated", "section": "02", "definition": None,
            "rows": [
                self._row("OperatingSegmentsAxis", jpcrp, "", depth=0,
                          abstract=True),
                self._row("EntityTotalMember", jpcrp, "連結財務諸表計上額"),
                self._row("TotalOfReportableSegmentsAndOthersMember",
                          jpcrp, "合計", depth=2),
                self._row("SegmentInformationLineItems", jpcrp, "", depth=0,
                          abstract=True),
                self._row("OrdinaryIncome", jppfs, "経常利益"),
            ]}}
        total_dim = "jpcrp_cor:TotalOfReportableSegmentsAndOthersMember"
        silver = [
            self._fact("jppfs_cor:OperatingIncome", "2025-04-01",
                       "2026-03-31", 50.0),
            self._fact("jppfs_cor:OperatingIncome", "2024-04-01",
                       "2025-03-31", 40.0),
            self._fact("jppfs_cor:OrdinaryIncome", "2025-04-01",
                       "2026-03-31", 100_000_000.0, dimension=total_dim),
            self._fact("jppfs_cor:OrdinaryIncome", "2025-04-01",
                       "2026-03-31", 80_000_000.0),
            self._fact("jppfs_cor:OrdinaryIncome", "2024-04-01",
                       "2025-03-31", 90_000_000.0, dimension=total_dim),
            self._fact("jppfs_cor:OrdinaryIncome", "2024-04-01",
                       "2025-03-31", 80_000_000.0),
        ]
        doc, _stats, _status, reasons = self._build(
            trees, {}, segment_trees, silver)
        self.assertFalse(any("SEGMENT_RECONCILIATION" in r
                             for r in reasons), reasons)
        recon = doc["segments"][0]["reconciliation"]
        self.assertEqual(recon["metrics"][0]["element"],
                         "jppfs_cor:OrdinaryIncome")

    def test_recon_transposed_table(self):
        # 「その他の項目」転置表: 行が指標、列が報告セグメント計／
        # その他／調整額／連結財務諸表計上額（colspan 展開済みの形）。
        raw = [["その他の項目", "報告セグメント計", "報告セグメント計",
                "その他", "その他", "調整額", "調整額",
                "連結財務諸表計上額", "連結財務諸表計上額"],
               ["その他の項目", "前連結会計年度", "当連結会計年度",
                "前連結会計年度", "当連結会計年度",
                "前連結会計年度", "当連結会計年度",
                "前連結会計年度", "当連結会計年度"],
               ["減損損失", "100", "50", "―", "―", "△10", "△5",
                "90", "45"],
               ["支払利息", "20", "30", "1", "2", "△3", "△4",
                "18", "28"]]
        parsed, skipped = generator.parse_segment_reconciliation_table(
            raw, inherited_unit=1_000_000)
        self.assertEqual(skipped, 0)
        self.assertEqual([p["metric_label"] for p in parsed],
                         ["減損損失", "支払利息"])
        self.assertEqual(parsed[0]["segment_total"],
                         {1: 100_000_000, 0: 50_000_000})
        self.assertEqual(parsed[0]["consolidated"],
                         {1: 90_000_000, 0: 45_000_000})
        self.assertEqual([it["label_ja"] for it in parsed[0]["items"]],
                         ["その他", "調整額"])
        # 解釈できないセルがある指標行は読み飛ばされ、件数が返る
        # （提出者未開示と誤判定しないため）。
        raw[3][7] = "18（注）"
        parsed, skipped = generator.parse_segment_reconciliation_table(
            raw, inherited_unit=1_000_000)
        self.assertEqual([p["metric_label"] for p in parsed], ["減損損失"])
        self.assertEqual(skipped, 1)

    def test_recon_collapsed_single_period_suffix_and_final_label(self):
        # 複数行セル・単一期間様式・金額セル内単位接尾辞・最終行
        # ラベル変種（連結損益計算書の売上高）をまとめて読む。
        zip_path = os.path.join(self.workspace, "zips", "D1.zip")
        table = (
            "<table><tr><td colspan='2'><p>売上高</p></td></tr>"
            "<tr><td><p>報告セグメント計</p><p>セグメント間取引消去</p></td>"
            "<td><p>100百万円</p><p>△10百万円</p></td></tr>"
            "<tr><td><p>連結損益計算書の売上高</p></td>"
            "<td><p>90百万円</p></td></tr></table>")
        html = (
            "<html><body>"
            '<ix:nonNumeric name="jpcrp_cor:DescriptionOfNatureAndAmounts'
            'OfDifferencesBetweenReportableSegmentsTotalAndFinancial'
            'StatementsTextBlock">'
            "<p>前連結会計年度（自 2024年4月1日 至 2025年3月31日）</p>"
            + table +
            "<p>当連結会計年度（自 2025年4月1日 至 2026年3月31日）</p>"
            + table.replace("100", "200").replace("△10", "△20")
                   .replace("90", "180") +
            "</ix:nonNumeric></body></html>")
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("XBRL/PublicDoc/main.xbrl", "<xbrl/>")
            zf.writestr("XBRL/PublicDoc/doc_ixbrl.htm", html)
        found, tables = generator.load_segment_reconciliation(zip_path)
        self.assertTrue(found)
        parsed = [p for raw, unit, period in tables
                  for p in generator.parse_segment_reconciliation_table(
                      raw, unit, period)[0]]
        self.assertEqual([p["segment_total"] for p in parsed],
                         [{1: 100_000_000}, {0: 200_000_000}])
        self.assertEqual([p["consolidated"] for p in parsed],
                         [{1: 90_000_000}, {0: 180_000_000}])

    def test_recon_anchor_single_segment_and_undisclosed_metric(self):
        # 報告セグメント計を単一セグメント列が担う形でアンカーが通り、
        # 差異調整表の無い売上高は提出者未開示として partial と
        # 区別されること。
        jppfs = "http://disclosure.edinet-fsa.go.jp/taxonomy/jppfs/2025-11-01/jppfs_cor"
        jpcrp = "http://disclosure.edinet-fsa.go.jp/taxonomy/jpcrp/2025-11-01/jpcrp_cor"
        zip_path = os.path.join(self.workspace, "zips", "D1.zip")
        html = (
            "<html><body>"
            '<ix:nonNumeric name="jpcrp_cor:DescriptionOfNatureAndAmounts'
            'OfDifferencesBetweenReportableSegmentsTotalAndFinancial'
            'StatementsTextBlock"><table>'
            "<tr><td>利益</td><td>前連結会計年度（百万円）</td>"
            "<td>当連結会計年度（百万円）</td></tr>"
            "<tr><td>報告セグメント計</td><td>90</td><td>100</td></tr>"
            "<tr><td>全社費用</td><td>△10</td><td>△20</td></tr>"
            "<tr><td>連結財務諸表計上額</td><td>80</td><td>80</td></tr>"
            "</table></ix:nonNumeric></body></html>")
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("XBRL/PublicDoc/main.xbrl", "<xbrl/>")
            zf.writestr("XBRL/PublicDoc/doc_ixbrl.htm", html)
        trees = {"PL:http://x/role/jppfs/rol_ConsolidatedStatementOfIncome": {
            "rows": [self._row("OperatingIncome", jppfs, "営業利益")]}}
        seg_uri = ("http://x/role/jpcrp/rol_NotesSegmentInformationEtc"
                   "ConsolidatedFinancialStatements-02")
        segment_trees = {seg_uri: {
            "basis": "consolidated", "section": "02", "definition": None,
            "rows": [
                self._row("OperatingSegmentsAxis", jpcrp, "", depth=0,
                          abstract=True),
                self._row("EntityTotalMember", jpcrp, "連結財務諸表計上額"),
                self._row("ReportableSegmentsMember", jpcrp,
                          "報告セグメント", depth=2),
                self._row("SingleBusinessMember", jpcrp, "単一事業",
                          depth=3),
                self._row("SegmentInformationLineItems", jpcrp, "", depth=0,
                          abstract=True),
                self._row("NetSales", jppfs, "売上高"),
                self._row("OperatingIncome", jppfs, "営業利益"),
            ]}}
        single_dim = "jpcrp_cor:SingleBusinessMember"
        silver = []
        for el, cur, prev in (("jppfs_cor:NetSales", 500, 400),
                              ("jppfs_cor:OperatingIncome", 100, 90)):
            silver += [
                self._fact(el, "2025-04-01", "2026-03-31",
                           (cur - 20) * 1_000_000.0),
                self._fact(el, "2025-04-01", "2026-03-31",
                           cur * 1_000_000.0, dimension=single_dim),
                self._fact(el, "2024-04-01", "2025-03-31",
                           (prev - 10) * 1_000_000.0),
                self._fact(el, "2024-04-01", "2025-03-31",
                           prev * 1_000_000.0, dimension=single_dim),
            ]
        doc, _stats, _status, reasons = self._build(
            trees, {}, segment_trees, silver)
        self.assertFalse(any("SEGMENT_RECONCILIATION" in r
                             for r in reasons), reasons)
        seg = doc["segments"][0]
        self.assertEqual(seg["reconciliation"]["metrics"][0]["element"],
                         "jppfs_cor:OperatingIncome")
        self.assertEqual(seg["reconciliation"]["metrics"][0]["base_column"],
                         "SingleBusinessMember")
        self.assertEqual(seg["reconciliation_undisclosed_metrics"],
                         ["jppfs_cor:NetSales"])

    def test_jpy_prefix_and_noncons_dim_unified(self):
        # 1株当たり単位でも JPY 優先が効き、IFRS 個別の次元メンバーは
        # jppfs 形式へ一本化されていること。
        self.assertEqual(generator.NONCONS_DIM,
                         "jppfs_cor:NonConsolidatedMember")
        self.assertFalse(hasattr(generator, "NONCONS_BY_FAMILY"))
        jppfs = "http://disclosure.edinet-fsa.go.jp/taxonomy/jppfs/2025-11-01/jppfs_cor"
        trees = {"PL:http://x/role/jppfs/rol_ConsolidatedStatementOfIncome": {
            "rows": [self._row("OperatingIncome", jppfs, "営業利益")]}}
        silver = [
            self._fact("jppfs_cor:OperatingIncome", "2025-04-01",
                       "2026-03-31", 50.0,
                       unit="iso4217:JPY per xbrli:shares"),
            self._fact("jppfs_cor:OperatingIncome", "2025-04-01",
                       "2026-03-31", 1.0,
                       unit="iso4217:USD per xbrli:shares"),
        ]
        doc, _stats, _status, reasons = self._build(trees, {}, {}, silver)
        self.assertFalse(any("SILVER_VALUE_CONFLICT" in r
                             for r in reasons), reasons)
        self.assertEqual(doc["statements"][0]["rows"][0]["values"], [50.0])

    def test_recon_round3_table_shapes(self):
        # 残りpartial12件の表様式: 指標名セル空・セグメント利益計・
        # 小見出し行・調整内訳なし・括弧つき内訳行。
        raw = [["", "前連結会計年度", "当連結会計年度"],
               ["セグメント利益計", "90", "100"],
               ["のれん償却額", "△10", "△20"],
               ["連結損益計算書の経常利益", "80", "80"]]
        parsed, skipped = generator.parse_segment_reconciliation_table(
            raw, inherited_unit=1_000_000)
        self.assertEqual((len(parsed), skipped), (1, 0))
        self.assertEqual(parsed[0]["segment_total"][0], 100_000_000)
        # 小見出し行（金額なし）が指標名になる形と、内訳なしの形
        raw = [["その他の項目", "前連結会計年度", "当連結会計年度"],
               ["有形固定資産及び無形固定資産の増加額", "", ""],
               ["報告セグメント計", "90", "100"],
               ["連結財務諸表計上額", "90", "100"]]
        parsed, skipped = generator.parse_segment_reconciliation_table(
            raw, inherited_unit=1_000)
        self.assertEqual((len(parsed), skipped), (1, 0))
        self.assertEqual(parsed[0]["metric_label"],
                         "有形固定資産及び無形固定資産の増加額")
        self.assertEqual(parsed[0]["items"], [])
        # 転置表の括弧つき内訳行は負数ではなく内訳の印
        raw = [["その他の項目", "報告セグメント計", "報告セグメント計",
                "調整額", "調整額",
                "連結財務諸表計上額", "連結財務諸表計上額"],
               ["その他の項目", "前連結会計年度", "当連結会計年度",
                "前連結会計年度", "当連結会計年度",
                "前連結会計年度", "当連結会計年度"],
               ["特別損失", "467", "2,778", "△1,529", "△578",
                "467", "2,200"],
               ["（関係会社株式評価損）", "(420)", "(697)",
                "(△1,529)", "(△578)", "(420)", "(119)"],
               ["（減損損失）", "(－)", "(1,582)", "(－)", "(－)",
                "(－)", "(1,582)"]]
        parsed, skipped = generator.parse_segment_reconciliation_table(
            raw, inherited_unit=1_000_000)
        self.assertEqual(skipped, 0)
        by_label = {p["metric_label"]: p for p in parsed}
        self.assertEqual(
            by_label["関係会社株式評価損"]["segment_total"][0],
            697_000_000)
        self.assertEqual(
            by_label["関係会社株式評価損"]["consolidated"][0],
            119_000_000)
        self.assertEqual(by_label["減損損失"]["segment_total"][1], None)
        # その他・調整額列の無い転置表（調整なし）も読める
        raw = [["その他の項目", "報告セグメント計", "報告セグメント計",
                "連結財務諸表計上額", "連結財務諸表計上額"],
               ["その他の項目", "前連結会計年度", "当連結会計年度",
                "前連結会計年度", "当連結会計年度"],
               ["減価償却費", "90", "100", "90", "100"]]
        parsed, skipped = generator.parse_segment_reconciliation_table(
            raw, inherited_unit=1_000)
        self.assertEqual((len(parsed), skipped), (1, 0))
        self.assertEqual(parsed[0]["items"], [])

    def test_recon_round3_unit_and_period_inheritance(self):
        # 見出し文末尾の単位宣言、空行つき単位だけの表、単一期間の
        # 表に続く期間列の無い転置表への期間継承。
        zip_path = os.path.join(self.workspace, "zips", "D1.zip")
        html = (
            "<html><body>"
            '<ix:nonNumeric name="jpcrp_cor:DescriptionOfNatureAndAmounts'
            'OfDifferencesBetweenReportableSegmentsTotalAndFinancial'
            'StatementsTextBlock">'
            "４．差異調整に関する事項 (単位：千円）"
            "<table><tr><td>利益</td><td>前連結会計年度</td></tr>"
            "<tr><td>報告セグメント計</td><td>100</td></tr>"
            "<tr><td>セグメント間取引消去</td><td>△10</td></tr>"
            "<tr><td>連結財務諸表の営業利益</td><td>90</td></tr></table>"
            "<table><tr><td></td></tr>"
            "<tr><td>（単位：千円）</td></tr></table>"
            "<table><tr><td>その他の項目</td><td>報告セグメント計</td>"
            "<td>報告セグメント計</td><td>調整額</td><td>調整額</td>"
            "<td>連結財務諸表計上額</td><td>連結財務諸表計上額</td></tr>"
            "<tr><td>減価償却費</td><td>50</td><td>50</td><td>－</td>"
            "<td>－</td><td>50</td><td>50</td></tr></table>"
            "</ix:nonNumeric></body></html>")
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("XBRL/PublicDoc/main.xbrl", "<xbrl/>")
            zf.writestr("XBRL/PublicDoc/doc_ixbrl.htm", html)
        found, tables = generator.load_segment_reconciliation(zip_path)
        self.assertTrue(found)
        self.assertEqual(len(tables), 2)
        parsed = [p for raw, unit, period in tables
                  for p in generator.parse_segment_reconciliation_table(
                      raw, unit, period)[0]]
        self.assertEqual([p["metric_label"] for p in parsed],
                         ["利益", "減価償却費"])
        self.assertEqual(parsed[1]["segment_total"], {1: 50_000})

    def test_recon_round3_anchor_label_and_reclassification(self):
        # 親行と内訳行が同額の場合は指標名で一意化し、前期の配分が
        # 組み替えられた場合は連結計上額と当期の一致で特定する。
        # 内訳を正の費用として差し引く様式と、切り捨て表示の差も
        # 恒等式で確定する。
        jppfs = "http://disclosure.edinet-fsa.go.jp/taxonomy/jppfs/2025-11-01/jppfs_cor"
        jpcrp = "http://disclosure.edinet-fsa.go.jp/taxonomy/jpcrp/2025-11-01/jpcrp_cor"
        zip_path = os.path.join(self.workspace, "zips", "D1.zip")
        html = (
            "<html><body>"
            '<ix:nonNumeric name="jpcrp_cor:DescriptionOfNatureAndAmounts'
            'OfDifferencesBetweenReportableSegmentsTotalAndFinancial'
            'StatementsTextBlock">（単位：千円）'
            "<table><tr><td>売上高</td>"
            "<td>前連結会計年度（千円）</td>"
            "<td>当連結会計年度（千円）</td></tr>"
            "<tr><td>報告セグメント計</td><td>910</td><td>1,000</td></tr>"
            "<tr><td>「その他」の区分の売上高</td><td>90</td>"
            "<td>100</td></tr>"
            "<tr><td>セグメント間取引消去</td><td>△50</td>"
            "<td>△50</td></tr>"
            "<tr><td>連結財務諸表の売上高</td><td>950</td>"
            "<td>1,050</td></tr></table>"
            "<table><tr><td>その他の項目</td><td>報告セグメント計</td>"
            "<td>報告セグメント計</td><td>調整額</td><td>調整額</td>"
            "<td>連結財務諸表計上額</td><td>連結財務諸表計上額</td></tr>"
            "<tr><td>その他の項目</td><td>前連結会計年度</td>"
            "<td>当連結会計年度</td><td>前連結会計年度</td>"
            "<td>当連結会計年度</td><td>前連結会計年度</td>"
            "<td>当連結会計年度</td></tr>"
            "<tr><td>特別利益</td><td>300</td><td>100</td>"
            "<td>50</td><td>10</td><td>350</td><td>110</td></tr>"
            "<tr><td>（固定資産処分益）</td><td>300</td><td>100</td>"
            "<td>50</td><td>10</td><td>350</td><td>110</td></tr>"
            "</table></ix:nonNumeric></body></html>")
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("XBRL/PublicDoc/main.xbrl", "<xbrl/>")
            zf.writestr("XBRL/PublicDoc/doc_ixbrl.htm", html)
        trees = {"PL:http://x/role/jppfs/rol_ConsolidatedStatementOfIncome": {
            "rows": [self._row("OperatingIncome", jppfs, "営業利益")]}}
        seg_uri = ("http://x/role/jpcrp/rol_NotesSegmentInformationEtc"
                   "ConsolidatedFinancialStatements-02")
        segment_trees = {seg_uri: {
            "basis": "consolidated", "section": "02", "definition": None,
            "rows": [
                self._row("OperatingSegmentsAxis", jpcrp, "", depth=0,
                          abstract=True),
                self._row("EntityTotalMember", jpcrp, "連結財務諸表計上額"),
                self._row("TotalOfReportableSegmentsAndOthersMember",
                          jpcrp, "合計", depth=2),
                self._row("ReportableSegmentsMember", jpcrp,
                          "報告セグメント", depth=3),
                self._row("SegmentInformationLineItems", jpcrp, "",
                          depth=0, abstract=True),
                self._row("NetSales", jppfs, "売上高"),
                self._row("ExtraordinaryIncome", jppfs, "特別利益"),
                self._row("GainOnDisposalOfNoncurrentAssetsEI", jppfs,
                          "固定資産処分益"),
            ]}}
        total_dim = "jpcrp_cor:TotalOfReportableSegmentsAndOthersMember"
        reportable_dim = "jpcrp_cor:ReportableSegmentsMember"
        silver = []
        # 売上高: 当期は報告セグメント計1,000が一致するが、前期は
        # 配分組み替えでタグ付け900に対し表910。合計と連結は一致。
        for start, end, total, reportable, cons in (
                ("2025-04-01", "2026-03-31", 1_100, 1_000, 1_050),
                ("2024-04-01", "2025-03-31", 1_000, 900, 950)):
            silver += [
                self._fact("jppfs_cor:NetSales", start, end,
                           total * 1000.0, dimension=total_dim),
                self._fact("jppfs_cor:NetSales", start, end,
                           reportable * 1000.0, dimension=reportable_dim),
                self._fact("jppfs_cor:NetSales", start, end,
                           cons * 1000.0),
            ]
        for el in ("jppfs_cor:ExtraordinaryIncome",
                   "jppfs_cor:GainOnDisposalOfNoncurrentAssetsEI"):
            for start, end, reportable, cons in (
                    ("2025-04-01", "2026-03-31", 100, 110),
                    ("2024-04-01", "2025-03-31", 300, 350)):
                silver += [
                    self._fact(el, start, end, reportable * 1000.0,
                               dimension=reportable_dim),
                    self._fact(el, start, end, cons * 1000.0),
                ]
        silver += [
            self._fact("jppfs_cor:OperatingIncome", "2025-04-01",
                       "2026-03-31", 50.0),
            self._fact("jppfs_cor:OperatingIncome", "2024-04-01",
                       "2025-03-31", 40.0),
        ]
        doc, _stats, _status, reasons = self._build(
            trees, {}, segment_trees, silver)
        self.assertFalse(any("SEGMENT_RECONCILIATION" in r
                             for r in reasons), reasons)
        metrics = doc["segments"][0]["reconciliation"]["metrics"]
        self.assertEqual(
            {m["metric_label"]: m["element"] for m in metrics},
            {"売上高": "jppfs_cor:NetSales",
             "特別利益": "jppfs_cor:ExtraordinaryIncome",
             "固定資産処分益":
                 "jppfs_cor:GainOnDisposalOfNoncurrentAssetsEI"})

    def test_undisclosed_in_ledger_summary(self):
        # 提出者未開示は台帳と月次要約で数えられること。
        entries = [
            {"doc_id": "A", "status": "ok",
             "reconciliation_undisclosed": False,
             "reconciliation_undisclosed_metrics":
                 ["jppfs_cor:NetSales"],
             "processed_at": "2026-12-13T00:00:00+00:00"},
            {"doc_id": "B", "status": "ok",
             "reconciliation_undisclosed": True,
             "reconciliation_undisclosed_metrics": [],
             "processed_at": "2026-12-13T00:00:00+00:00"},
        ]
        summary = campaign._run_summary(
            "2026-06", 1, [{"doc_id": "A"}, {"doc_id": "B"}], [],
            entries, 0.0)
        self.assertEqual(
            summary["reconciliation_undisclosed_documents"], 2)
        self.assertEqual(
            summary["reconciliation_undisclosed_metrics"], 1)


class RemainderFixTest(unittest.TestCase):
    """残件6書類の根本原因修正（生成器版5）の回帰テスト。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _zip(self, html, name="doc.zip"):
        path = os.path.join(self.tmp, name)
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("XBRL/PublicDoc/doc_ixbrl.htm", html)
        return path

    def _rows(self, spec):
        rows = [{"kind": "row", "table": 0, "main": True,
                 "label": label, "key": textblock.label_key(label),
                 "prior": v, "current": v,
                 "prior_sub": None, "current_sub": None}
                for label, v in spec]
        return textblock.classify(rows)

    def test_unit_notation_colon_optional_and_no_bu_totals(self):
        self.assertIn("百万円",
                      textblock._se_unit_candidates("(単位 百万円)"))
        table = "".join(
            f"<tr><td>{label}</td><td>{v}</td><td>{v}</td></tr>"
            for label, v in [
                ("現金及び現金同等物", "100"),
                ("資産の部合計", "100"),
                ("借入金", "40"), ("負債合計", "40"),
                ("資本金", "60"),
                ("資本の部合計", "60"), ("負債及び資本合計", "100")])
        html = (
            "<html><body>"
            '<ix:nonNumeric name="jpcrp_cor:ConsolidatedBalanceSheet'
            'TextBlock"><table>'
            "<tr><td>(単位 百万円)</td><td>2025年3月31日</td>"
            "<td>2026年3月31日</td></tr>" + table +
            "</table></ix:nonNumeric></body></html>")
        silver = [{"element": e, "context_start": "2026-03-31",
                   "context_end": "2026-03-31", "dimension": "",
                   "value": 100_000_000.0}
                  for e in (
                      "jpcrp_cor:TotalAssetsIFRSSummaryOfBusinessResults",
                      "jpcrp_cor:CashAndCashEquivalentsIFRS"
                      "SummaryOfBusinessResults")]
        stmts, report = textblock.generate_textblock_statements(
            self._zip(html), silver,
            {"periodStart": "2025-04-01", "periodEnd": "2026-03-31"})
        self.assertEqual(report["BS"]["status"], "ok", report)
        self.assertIn("BS", stmts)

    def test_cf_net_label_ending_zougen(self):
        rows = self._rows([
            ("営業活動によるキャッシュ・フロー", 10),
            ("投資活動によるキャッシュ・フロー", -3),
            ("財務活動によるキャッシュ・フロー", -2),
            ("現金及び現金同等物の増減", 5),
            ("現金及び現金同等物の期首残高", 100),
            ("現金及び現金同等物の期末残高", 105)])
        kv = textblock.cf_key_values(rows)
        self.assertEqual(kv["net"]["key"], "現金及び現金同等物の増減")

    def test_alias_total_folds_without_double_count(self):
        rows = self._rows([
            ("資本の部", None), ("資本金", 60), ("利益剰余金", 40),
            ("親会社の所有者に帰属する持分合計", 100),
            ("資本合計", 100), ("負債及び資本合計", 100)])
        checks, _ = textblock.stack_verify(rows, "current")
        self.assertTrue(all(c["within"] for c in checks), checks)
        self.assertIn("last-total", [c["method"] for c in checks])

    def test_truncation_bound_only_when_stated(self):
        # 明細6件で差4: 四捨五入の bound 3.5 では不一致、切り捨ての
        # bound 6 では一致する
        spec = [("流動資産", None)] + [(f"明細{i}", 10) for i in range(6)] \
            + [("流動資産合計", 64)]
        rows = self._rows(spec)
        checks, _ = textblock.stack_verify(rows, "current")
        self.assertFalse(checks[-1]["within"])
        checks, _ = textblock.stack_verify(rows, "current", trunc=True)
        self.assertTrue(checks[-1]["within"])
        stated = self._zip(
            "<html><body>百万円未満は切り捨てで表示しております。"
            "</body></html>", "stated.zip")
        self.assertTrue(textblock._truncation_stated(stated))
        plain = self._zip("<html><body>百万円単位で表示しております。"
                          "</body></html>", "plain.zip")
        self.assertFalse(textblock._truncation_stated(plain))

    def test_absent_block_is_not_expected_but_amount_is(self):
        def run(body, name):
            html = ("<html><body>"
                    '<ix:nonNumeric name="jpcrp_cor:Consolidated'
                    'BalanceSheetTextBlock">' + body +
                    "</ix:nonNumeric></body></html>")
            return textblock.generate_textblock_statements(
                self._zip(html, name), [],
                {"periodStart": "2025-04-01",
                 "periodEnd": "2026-03-31"})[1]
        report = run("該当事項はありません。", "absent.zip")
        self.assertEqual(report["BS"]["status"], "absent")
        report = run("資産合計は1,234百万円であります。", "amount.zip")
        self.assertEqual(report["BS"]["status"], "failed")

    def test_segment_role_regex_accepts_type1_semi_annual(self):
        import ast
        import re as _re
        src_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "pipeline", "statements", "extractors",
            "pre_tree.py")
        with open(src_path, encoding="utf-8") as fh:
            tree = ast.parse(fh.read())
        pattern = next(
            eval(compile(ast.Expression(node.value), src_path, "eval"),
                 {"re": _re})
            for node in tree.body
            if isinstance(node, ast.Assign)
            and getattr(node.targets[0], "id", "") == "SEG_ROLE_RE")
        uri = ("http://x/role/jpcrp/rol_NotesSegmentInformationEtc"
               "Type1SemiAnnualConsolidatedFinancialStatements-01")
        self.assertEqual(pattern.search(uri).groups(),
                         ("Consolidated", "01"))

    def test_load_silver_by_doc_keeps_unit(self):
        path = os.path.join(self.tmp, "silver.parquet")
        pq.write_table(pa.table({
            "doc_id": ["D1"], "element": ["jppfs_cor:Assets"],
            "context_start": ["2026-03-31"],
            "context_end": ["2026-03-31"], "dimension": [""],
            "value": [100.0], "unit": ["iso4217:JPY"]}), path)
        grouped = campaign.load_silver_by_doc(path)
        self.assertEqual(grouped["D1"][0]["unit"], "iso4217:JPY")

    def test_all_filled_zero_is_retryable_failure(self):
        workspace = os.path.join(self.tmp, "doc-work")
        generator.configure(workspace, pdf_index={})
        zip_path = os.path.join(workspace, "zips", "D1.zip")
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("XBRL/PublicDoc/main.xbrl", "<xbrl/>")
        caches = {
            "tree-D1.json": {
                "instance": "main.xbrl", "extractor_version": 1,
                "linkroles": [{"uri": "http://x/role/jppfs/"
                               "rol_ConsolidatedBalanceSheet"}],
                "trees": {}, "se_trees": {}, "notes_trees": {},
                "notes_roles_all": [], "segment_trees": {},
                "segment_roles_all": [], "facts": [], "textblocks": []},
        }
        for name, value in caches.items():
            with open(os.path.join(workspace, "work", name), "w",
                      encoding="utf-8") as fh:
                json.dump(value, fh)
        doc, _stats, status, reasons = generator.build(
            "D1",
            {"D1": {"docID": "D1", "edinetCode": "E00001",
                    "secCode": "12340", "filerName": "提出者株式会社",
                    "docTypeCode": "120", "periodStart": "2025-04-01",
                    "periodEnd": "2026-03-31",
                    "submitDateTime": "2026-11-16 09:00"}},
            [{"element": "jppfs_cor:Assets",
              "context_start": "2026-03-31", "context_end": "2026-03-31",
              "dimension": "", "value": 100.0, "unit": "iso4217:JPY"}])
        self.assertEqual(status, "failed")
        self.assertIn("ALL_FILLED_ZERO", reasons)
        self.assertEqual(doc["generation_status"], "failed")

    def _bs_zip(self, header, rows, name="bs.zip"):
        table = "".join(
            "<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>"
            for row in [header] + rows)
        html = ("<html><body>"
                '<ix:nonNumeric name="jpcrp_cor:ConsolidatedBalanceSheet'
                'IFRSTextBlock"><table>' + table +
                "</table></ix:nonNumeric></body></html>")
        return self._zip(html, name)

    def _fact(self, element, start, end, value):
        return {"element": element, "context_start": start,
                "context_end": end, "dimension": "", "value": value}

    def test_parse_amount_strips_note_reference_prefix(self):
        # 金額の前の注記参照（※3、※1,※2 等）は金額の一部ではない。
        self.assertEqual(textblock.parse_amount("※3 3,513,605"), 3513605)
        self.assertEqual(textblock.parse_amount("※1,※2 △1,234"), -1234)
        with self.assertRaises(ValueError):
            textblock.parse_amount("※3 abc")

    def test_bs_three_columns_transition_date_and_extension_anchor(self):
        # 移行日・前・当の3列BS。最も新しい2列を前・当とし、移行日列
        # も検算する。資産合計アンカーは会社拡張要素（ローカル名一致）。
        path = self._bs_zip(
            ["（単位：千円）", "移行日（2023年4月1日）",
             "前連結会計年度（2024年3月31日）",
             "当連結会計年度（2025年3月31日）"],
            [["資産", "", "", ""],
             ["現金及び現金同等物", "10", "20", "30"],
             ["資産合計", "10", "20", "30"],
             ["負債及び純資産", "", "", ""],
             ["負債", "", "", ""],
             ["借入金", "4", "8", "12"],
             ["負債合計", "4", "8", "12"],
             ["資本", "", "", ""],
             ["資本金", "6", "12", "18"],
             ["純資産合計", "6", "12", "18"],
             ["負債及び純資産合計", "10", "20", "30"]])
        silver = [
            self._fact("E99999-000:TotalAssetsIFRS"
                       "SummaryOfBusinessResults",
                       "2025-03-31", "2025-03-31", 30_000.0),
            self._fact("jpcrp_cor:CashAndCashEquivalentsIFRS"
                       "SummaryOfBusinessResults",
                       "2025-03-31", "2025-03-31", 30_000.0)]
        stmts, report = textblock.generate_textblock_statements(
            path, silver,
            {"periodStart": "2024-04-01", "periodEnd": "2025-03-31"})
        self.assertEqual(report["BS"]["status"], "ok", report)
        self.assertIn("opening", report["BS"]["checks"]["stack"])
        row = next(r for r in stmts["BS"]["rows"]
                   if r["label_ja"] == "資産合計")
        self.assertEqual(row["values"], [30_000, 20_000])

    def test_bs_reversed_columns_negative_liabilities_no_grand_total(self):
        # 列順が当→前、負債が負数表示、総合計行が無いBSは日付で列を
        # 同定し、恒等式（資産+負債=純資産）で貸借一致を判定する。
        path = self._bs_zip(
            ["（単位：百万円）", "当連結会計年度（2025年3月31日）",
             "前連結会計年度（2024年3月31日）"],
            [["資産", "", ""],
             ["現金及び現金同等物", "100", "80"],
             ["資産合計", "100", "80"],
             ["負債", "", ""],
             ["借入金", "△40", "△30"],
             ["負債合計", "△40", "△30"],
             ["資本", "", ""],
             ["資本金", "60", "50"],
             ["純資産合計", "60", "50"],
             ["資本合計", "60", "50"]], "bs2.zip")
        silver = [
            self._fact("jpcrp_cor:TotalAssetsIFRS"
                       "SummaryOfBusinessResults",
                       "2025-03-31", "2025-03-31", 100_000_000.0),
            self._fact("jpcrp_cor:CashAndCashEquivalentsIFRS"
                       "SummaryOfBusinessResults",
                       "2025-03-31", "2025-03-31", 100_000_000.0)]
        stmts, report = textblock.generate_textblock_statements(
            path, silver,
            {"periodStart": "2024-04-01", "periodEnd": "2025-03-31"})
        self.assertEqual(report["BS"]["status"], "ok", report)
        row = next(r for r in stmts["BS"]["rows"]
                   if r["label_ja"] == "資産合計")
        self.assertEqual(row["values"], [100_000_000, 80_000_000])

    def test_bs_balance_identity_ambiguous_when_liabilities_zero(self):
        # 負債が0では正数・負数どちらの恒等式も成り立つため不合格。
        path = self._bs_zip(
            ["（単位：百万円）", "前連結会計年度（2024年3月31日）",
             "当連結会計年度（2025年3月31日）"],
            [["資産", "", ""],
             ["現金及び現金同等物", "80", "100"],
             ["資産合計", "80", "100"],
             ["負債", "", ""],
             ["借入金", "0", "0"],
             ["負債合計", "0", "0"],
             ["資本", "", ""],
             ["資本金", "80", "100"],
             ["純資産合計", "80", "100"]], "bs3.zip")
        silver = [self._fact("jpcrp_cor:TotalAssetsIFRS"
                             "SummaryOfBusinessResults",
                             "2025-03-31", "2025-03-31", 100_000_000.0)]
        _stmts, report = textblock.generate_textblock_statements(
            path, silver,
            {"periodStart": "2024-04-01", "periodEnd": "2025-03-31"})
        self.assertEqual(report["BS"]["status"], "failed", report)
        self.assertEqual(report["BS"]["failure"], "balance_check")

    def test_bs_leading_empty_column_and_deeper_indent_label(self):
        # 先頭の字下げ空列を項目名列にせず、より深い字下げの項目名も
        # 読む（楽天型）。
        path = self._bs_zip(
            ["（単位：百万円）", "", "", "2024年3月31日", "2025年3月31日"],
            [["", "資産の部", "", "", ""],
             ["", "現金及び現金同等物", "", "10", "20"],
             ["", "資産合計", "", "10", "20"],
             ["", "負債の部", "", "", ""],
             ["", "借入金", "", "4", "8"],
             ["", "負債合計", "", "4", "8"],
             ["", "資本の部", "", "", ""],
             ["", "", "資本金", "6", "12"],
             ["", "資本合計", "", "6", "12"],
             ["", "負債及び資本合計", "", "10", "20"]], "bs4.zip")
        silver = [
            self._fact("jpcrp_cor:TotalAssetsIFRS"
                       "SummaryOfBusinessResults",
                       "2025-03-31", "2025-03-31", 20_000_000.0),
            self._fact("jpcrp_cor:CashAndCashEquivalentsIFRS"
                       "SummaryOfBusinessResults",
                       "2025-03-31", "2025-03-31", 20_000_000.0)]
        stmts, report = textblock.generate_textblock_statements(
            path, silver,
            {"periodStart": "2024-04-01", "periodEnd": "2025-03-31"})
        self.assertEqual(report["BS"]["status"], "ok", report)
        labels = [r["label_ja"] for r in stmts["BS"]["rows"]]
        self.assertIn("資本金", labels)

    def test_se_separator_columns_and_old_style_anchor(self):
        # 内訳列の間の空の区切り列は列として扱わず、グループ見出しは
        # ラベルにしない。SE期末アンカーは旧様式要素名でも値が一致
        # すれば採用する。
        rows = [
            ["（単位：百万円）", "", "", "", "", "", "", ""],
            ["", "親会社の所有者に帰属する持分", "", "", "", "", "", ""],
            ["", "資本金", "", "利益剰余金", "", "合計", "", "資本合計"],
            ["2024年4月1日残高", "10", "", "5", "", "15", "", "15"],
            ["当期利益", "－", "", "3", "", "3", "", "3"],
            ["2025年3月31日残高", "10", "", "8", "", "18", "", "18"],
        ]
        table = "".join(
            "<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>"
            for row in rows)
        table = table.replace(
            "<td>親会社の所有者に帰属する持分</td><td></td><td></td>"
            "<td></td><td></td>",
            '<td colspan="5">親会社の所有者に帰属する持分</td>')
        html = ("<html><body>"
                '<ix:nonNumeric name="jpcrp_cor:ConsolidatedStatementOf'
                'ChangesInEquityIFRSTextBlock"><table>' + table +
                "</table></ix:nonNumeric></body></html>")
        silver = [
            self._fact("jpcrp_cor:RevenueIFRS"
                       "SummaryOfBusinessResults",
                       "2024-04-01", "2025-03-31", 100_000_000.0),
            self._fact("jpcrp_cor:NetAssetsSummaryOfBusinessResults",
                       "2025-03-31", "2025-03-31", 18_000_000.0)]
        stmts, report = textblock.generate_textblock_statements(
            self._zip(html, "se.zip"), silver,
            {"periodStart": "2024-04-01", "periodEnd": "2025-03-31"})
        self.assertEqual(report["SE"]["status"], "ok", report)
        labels = [c["label_ja"] for c in stmts["SE"]["components"]]
        self.assertEqual(labels,
                         ["資本金", "利益剰余金",
                          "親会社の所有者に帰属する持分合計", "資本合計"])


class RunMonthTestBase:
    """月次生成テストの共通 fixture。"""
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.work = os.path.join(self.tmp, "work")
        self.out = os.path.join(self.tmp, "out", "statements")
        self.zip_dir = os.path.join(self.tmp, "zips")
        os.makedirs(self.zip_dir)
        for doc_id in ("OKDOC", "PARTDOC", "FAILDOC"):
            with zipfile.ZipFile(
                    os.path.join(self.zip_dir, f"{doc_id}.zip"), "w") as zf:
                zf.writestr("XBRL/PublicDoc/main.xbrl", "<xbrl/>")
        rows = campaign.build_manifest([
            _index_row("OKDOC"),
            _index_row("PARTDOC", edinet_code="E00002"),
            _index_row("FAILDOC", edinet_code="E00003"),
            _index_row("NOXBRL", doc_type="130", parent_doc_id="OKDOC",
                       xbrl_flag=False),
        ])
        self.manifest = os.path.join(self.tmp, "manifest.jsonl")
        campaign.write_jsonl(self.manifest, rows)
        self.silver = os.path.join(self.tmp, "silver.parquet")
        pq.write_table(pa.table({
            "doc_id": ["OKDOC", "PARTDOC", "FAILDOC"],
            "element": ["jppfs_cor:Assets"] * 3,
            "value": [100.0, 200.0, 300.0],
            "unit": ["JPY"] * 3,
            "context_start": ["2026-03-31"] * 3,
            "context_end": ["2026-03-31"] * 3,
            "dimension": [""] * 3,
            "submit_at": ["2026-11-16 09:00"] * 3,
            "is_correction": [False] * 3,
            "parent_doc_id": [None] * 3,
            "superseded_by": [None] * 3,
            "point_in_time": ["as_filed"] * 3,
        }), self.silver)

    def _fake_build(self, doc_id, catalog, silver_rows):
        if doc_id == "FAILDOC":
            raise RuntimeError("boom")
        status = "partial" if doc_id == "PARTDOC" else "ok"
        reasons = ["MISSING_STATEMENT:CF/consolidated"] \
            if status == "partial" else []
        doc = {
            "schema_version": 1,
            "doc_id": doc_id,
            "parent_doc_id": None,
            "edinet_code": catalog[doc_id]["edinetCode"],
            "sec_code": catalog[doc_id]["secCode"],
            "filer_name": catalog[doc_id]["filerName"],
            "doc_type": "120",
            "period": {"start": "2025-04-01", "end": "2026-03-31"},
            "submit_at": "2026-11-16 09:00",
            "generation_status": status,
            "generation_reasons": reasons,
            "statements": [{"kind": "BS", "basis": "consolidated"}],
        }
        return doc, {"BS/consolidated": 1}, status, reasons

class RunMonthTest(RunMonthTestBase, unittest.TestCase):
    def test_run_records_statuses_reasons_and_resumes(self):
        with mock.patch.object(campaign.generator, "build",
                               side_effect=self._fake_build):
            summary = campaign.run_month(
                "2026-11", stage=1, work_dir=self.work, out_dir=self.out,
                manifest_file=self.manifest, silver_file=self.silver,
                zip_dir=self.zip_dir, workers=1, fetch_ledger=False,
                pdf_index={})
        self.assertEqual(summary["status_counts"],
                         {"failed": 1, "ok": 1, "partial": 1,
                          "skipped": 1})
        self.assertEqual(summary["reason_counts"]["XBRL_MISSING"], 1)
        self.assertEqual(
            summary["reason_counts"]["MISSING_STATEMENT"], 1)
        self.assertEqual(summary["reason_counts"]["E_EXCEPTION"], 1)
        ledger_path = os.path.join(
            self.out, "ledger", "month=2026-11.jsonl")
        entries = campaign.read_jsonl(ledger_path)
        latest = campaign.latest_ledger_entries(entries)
        self.assertTrue(os.path.exists(
            os.path.join(self.out, "doc", "2026-11", "OKDOC.json")))
        self.assertTrue(os.path.exists(
            os.path.join(self.out, "doc", "2026-11", "PARTDOC.json")))
        self.assertFalse(os.path.exists(
            os.path.join(self.out, "doc", "2026-11", "FAILDOC.json")))
        with open(os.path.join(self.out, "doc", "2026-11", "OKDOC.json"),
                  "rb") as fh:
            payload = fh.read()
        self.assertEqual(latest["OKDOC"]["sha256"],
                         hashlib.sha256(payload).hexdigest())

        # 再実行では ok / skipped を飛ばし、partial / failed だけを試す。
        calls = []

        def build_again(doc_id, catalog, silver_rows):
            calls.append(doc_id)
            return self._fake_build(doc_id, catalog, silver_rows)

        with mock.patch.object(campaign.generator, "build",
                               side_effect=build_again):
            campaign.run_month(
                "2026-11", stage=1, work_dir=self.work, out_dir=self.out,
                manifest_file=self.manifest, silver_file=self.silver,
                zip_dir=self.zip_dir, workers=1, fetch_ledger=False,
                pdf_index={})
        self.assertEqual(sorted(calls), ["FAILDOC", "PARTDOC"])

    def test_unknown_month_is_rejected(self):
        with self.assertRaises(ValueError):
            campaign.run_month(
                "2026-10", stage=1, work_dir=self.work, out_dir=self.out,
                manifest_file=self.manifest, silver_file=self.silver,
                zip_dir=self.zip_dir, workers=1, fetch_ledger=False,
                pdf_index={})

    def test_publish_is_one_commit_for_checkpoint(self):
        api = mock.Mock()
        with mock.patch.object(campaign.generator, "build",
                               side_effect=self._fake_build):
            campaign.run_month(
                "2026-11", stage=1, work_dir=self.work, out_dir=self.out,
                manifest_file=self.manifest, silver_file=self.silver,
                zip_dir=self.zip_dir, workers=1, fetch_ledger=False,
                pdf_index={}, upload=True, checkpoint_docs=100, api=api)
        self.assertEqual(api.create_commit.call_count, 1)
        operations = api.create_commit.call_args.kwargs["operations"]
        paths = [op.path_in_repo for op in operations]
        self.assertIn("statements/doc/2026-11/OKDOC.json", paths)
        self.assertIn("statements/doc/2026-11/PARTDOC.json", paths)
        self.assertIn("statements/ledger/month=2026-11.jsonl", paths)
        self.assertIn("statements/ledger/month=2026-11.summary.json",
                      paths)

    def test_tar_acquisition_extracts_only_wanted_zip(self):
        tar_path = os.path.join(self.tmp, "day.tar")
        with tarfile.open(tar_path, "w") as tf:
            for doc_id in ("OKDOC", "OTHER"):
                data = f"zip-{doc_id}".encode()
                info = tarfile.TarInfo(f"zip/{doc_id}.zip")
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
        row = campaign.build_manifest([_index_row("OKDOC")])[0]
        with mock.patch.object(campaign, "_download_or_none",
                               return_value=tar_path):
            acquired = campaign.acquire_zips([row], self.work)
        path, source = acquired["OKDOC"]
        self.assertEqual(source, "v1_tar")
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), b"zip-OKDOC")
        self.assertFalse(os.path.exists(tar_path))


class AggregateTest(unittest.TestCase):
    def _doc(self, doc_id, status="ok"):
        return {
            "doc_id": doc_id,
            "parent_doc_id": None,
            "edinet_code": "E00001",
            "fund_code": None,
            "sec_code": "12340",
            "filer_name": "提出者株式会社",
            "doc_type": "120",
            "period": {"start": "2025-04-01", "end": "2026-03-31"},
            "submit_at": "2026-11-16 09:00",
            "generation_status": status,
            "generation_reasons": [],
            "statements": [],
        }

    def test_aggregate_ok_only_by_default_and_partial_on_request(self):
        manifest = campaign.build_manifest([
            _index_row("OKDOC"),
            _index_row("PARTDOC", submit_at="2026-11-17 09:00"),
        ])
        documents = {}
        entries = []
        for doc_id, status in (("OKDOC", "ok"), ("PARTDOC", "partial")):
            doc = self._doc(doc_id, status)
            payload = json.dumps(doc).encode()
            sha = hashlib.sha256(payload).hexdigest()
            documents[doc_id] = (doc, sha)
            entries.append({"doc_id": doc_id, "status": status,
                            "reasons": [], "sha256": sha,
                            "processed_at": "2026-12-12T00:00:00+00:00"})
        companies, index = campaign.aggregate_documents(
            manifest, entries, documents)
        self.assertEqual(len(companies["E00001"]["documents"]), 1)
        self.assertFalse(index["include_partial"])
        companies, index = campaign.aggregate_documents(
            manifest, entries, documents, include_partial=True)
        self.assertEqual(len(companies["E00001"]["documents"]), 2)
        self.assertTrue(index["include_partial"])

    def test_aggregate_rejects_missing_or_mismatched_document(self):
        manifest = campaign.build_manifest([_index_row("OKDOC")])
        entries = [{"doc_id": "OKDOC", "status": "ok", "reasons": [],
                    "sha256": "0" * 64,
                    "processed_at": "2026-12-12T00:00:00+00:00"}]
        with self.assertRaises(ValueError):
            campaign.aggregate_documents(manifest, entries, {})
        doc = self._doc("OKDOC")
        with self.assertRaises(ValueError):
            campaign.aggregate_documents(
                manifest, entries, {"OKDOC": (doc, "1" * 64)})


class ReviewFixTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_amendment_chain_and_without_submit_month_summary(self):
        rows = campaign.build_manifest([
            _index_row("NEW"),
            _index_row("AMEND1", doc_type="130", parent_doc_id="NEW"),
            _index_row("AMEND2", doc_type="130", parent_doc_id="AMEND1"),
            _index_row("NODATE", submit_at=None),
        ])
        by_id = {r["doc_id"]: r for r in rows}
        self.assertEqual(by_id["AMEND2"]["stage"], 1)
        summary = campaign.manifest_summary(rows)
        self.assertEqual(summary["without_submit_month"], 1)
        self.assertEqual(summary["without_submit_month_doc_ids"],
                         ["NODATE"])

    def test_read_jsonl_strict_rejects_broken_manifest_line(self):
        path = os.path.join(self.tmp, "manifest.jsonl")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write('{"doc_id": "D1"}\nnot-json\n')
        self.assertEqual(len(campaign.read_jsonl(path)), 1)
        with self.assertRaises(ValueError):
            campaign.read_jsonl(path, strict=True)

    def test_old_generator_ok_is_pending_and_doc_ids_bypass_stage(self):
        rows = [{"doc_id": "OLD", "stage": 2,
                 "submit_at": "2026-11-16"}]
        entries = [{"doc_id": "OLD", "status": "ok",
                    "generator_version": "old-version",
                    "processed_at": "2026-12-12T00:00:00+00:00"}]
        self.assertEqual(
            [r["doc_id"] for r in campaign.pending_rows(
                rows, entries, stage=2)], ["OLD"])
        entries[0]["generator_version"] = generator.GENERATOR_VERSION
        self.assertEqual(campaign.pending_rows(rows, entries, stage=2),
                         [])
        self.assertEqual(
            [r["doc_id"] for r in campaign.pending_rows(
                rows, entries, stage=1, doc_ids=["OLD"])], ["OLD"])

    def test_fund_aggregate_uses_manifest_fund_code_when_doc_is_none(self):
        manifest = campaign.build_manifest([
            _index_row("FUND1", edinet_code="E00009",
                       fund_code="G00001", ordinance_code="030"),
            _index_row("FUND2", edinet_code="E00009",
                       fund_code="G00002", ordinance_code="030"),
        ])
        documents = {}
        entries = []
        for doc_id in ("FUND1", "FUND2"):
            doc = {
                "doc_id": doc_id, "parent_doc_id": None,
                "edinet_code": "E00009", "fund_code": None,
                "sec_code": None, "filer_name": "提出者",
                "doc_type": "120",
                "period": {"start": "2025-04-01", "end": "2026-03-31"},
                "submit_at": "2026-11-16 09:00",
                "generation_status": "ok", "generation_reasons": [],
                "statements": [],
            }
            sha = hashlib.sha256(json.dumps(doc).encode()).hexdigest()
            documents[doc_id] = (doc, sha)
            entries.append({"doc_id": doc_id, "status": "ok",
                            "reasons": [], "sha256": sha,
                            "processed_at": "2026-12-12T00:00:00+00:00"})
        companies, index = campaign.aggregate_documents(
            manifest, entries, documents)
        self.assertEqual(sorted(companies), ["G00001", "G00002"])
        self.assertEqual(companies["G00001"]["fund_code"], "G00001")
        self.assertEqual(
            index["companies"]["G00001"]["documents"][0]["generated_at"],
            "2026-12-12T00:00:00+00:00")

    def test_aggregate_excludes_orphan_ledger_document(self):
        manifest = campaign.build_manifest([_index_row("OKDOC")])
        doc = {"doc_id": "ORPHAN", "period": {}, "statements": []}
        sha = hashlib.sha256(json.dumps(doc).encode()).hexdigest()
        companies, index = campaign.aggregate_documents(
            manifest,
            [{"doc_id": "ORPHAN", "status": "ok", "sha256": sha,
              "processed_at": "2026-12-12T00:00:00+00:00"}],
            {"ORPHAN": (doc, sha)})
        self.assertEqual(companies, {})
        self.assertEqual(index["orphan_excluded"], 1)

    def test_pdf_index_paginates_and_logs_failure(self):
        class Item:
            def __init__(self, path):
                self.path = path

        api = mock.Mock()
        api.list_repo_tree.return_value = (
            Item(f"raw/edinet/2026/11/16/pdf/D{i}.pdf")
            for i in range(1005))
        rows = [{"submit_at": "2026-11-16 09:00"}]
        index = campaign.fetch_pdf_index(rows, api=api)
        self.assertEqual(len(index["2026/11/16"]), 1005)
        api.list_repo_tree.side_effect = RuntimeError("rate limited")
        with mock.patch("sys.stderr") as stderr:
            index = campaign.fetch_pdf_index(rows, api=api)
        self.assertEqual(index["2026/11/16"], set())
        self.assertTrue(stderr.write.called)

    def test_acquire_failures_are_isolated_with_reason_codes(self):
        row = campaign.build_manifest([_index_row("D1")])[0]
        with mock.patch.object(campaign, "_download_or_none",
                               side_effect=RuntimeError("boom")):
            path, reason = campaign._acquire_direct(row, self.tmp)
        self.assertIsNone(path)
        self.assertTrue(reason.startswith("E_ZIP_ACQUIRE:RuntimeError"))
        # tar が壊れていても v2 raw フォールバックへ進む。
        tar_path = os.path.join(self.tmp, "broken.tar")
        with open(tar_path, "wb") as fh:
            fh.write(b"not a tar")
        with mock.patch.object(campaign, "_download_or_none",
                               return_value=tar_path), \
                mock.patch.object(campaign, "_acquire_direct",
                                  return_value=("/tmp/D1.zip", "v2_raw")):
            acquired = campaign._acquire_tar_group(
                [row], "raw/edinet/2026/11/16.tar", self.tmp)
        self.assertEqual(acquired["D1"], ("/tmp/D1.zip", "v2_raw"))

    def test_generate_one_isolates_configure_and_copy_failures(self):
        row = campaign.build_manifest([_index_row("D1")])[0]
        campaign._SILVER_BY_DOC = {"D1": [{"element": "x"}]}
        task = (row, os.path.join(self.tmp, "missing.zip"), self.tmp,
                os.path.join(self.tmp, "out"),
                os.path.join(self.tmp, "webcache"), {})
        with mock.patch.object(campaign.generator, "configure",
                               side_effect=RuntimeError("no workspace")):
            entry = campaign._generate_one(task)
        self.assertTrue(entry["reasons"][0].startswith("E_WORKSPACE:"))
        entry = campaign._generate_one(task)
        self.assertTrue(entry["reasons"][0].startswith("E_ZIP_MISSING:"))
        self.assertFalse(os.path.exists(
            os.path.join(self.tmp, "docs", "D1")))

    def test_publish_interval_waits(self):
        api = mock.Mock()
        campaign._LAST_PUBLISH_AT = 100.0
        self.addCleanup(setattr, campaign, "_LAST_PUBLISH_AT", None)
        with mock.patch.object(campaign.time, "monotonic",
                               side_effect=[110.0, 130.0]), \
                mock.patch.object(campaign.time, "sleep") as sleep:
            campaign.publish_files(
                [("statements/doc/D1.json", __file__)], "msg", api=api,
                min_interval_sec=30)
        sleep.assert_called_once_with(20.0)

    def test_workflow_v1_revision_matches_campaign(self):
        path = os.path.join(os.path.dirname(__file__), "..", ".github",
                            "workflows", "statements_campaign.yml")
        with open(path, encoding="utf-8") as fh:
            self.assertIn(campaign.V1_REVISION, fh.read())

    def test_cli_rejects_zero_checkpoint_docs(self):
        with self.assertRaises(SystemExit):
            campaign.main(["run", "--month", "2026-11",
                           "--checkpoint-docs", "0"])


class PublishIdempotencyTest(unittest.TestCase):
    """publish_files の冪等化。コミット成立後の接続切断に対する
    再試行が「変更なし」で拒否されても、配置済みとして成功にし、
    無関係な 400 は伝播させる。"""

    def _http_error(self, status, message):
        return HfHubHTTPError(
            message,
            response=SimpleNamespace(
                status_code=status, headers={}, request=None),
            server_message=message)

    def _publish(self, api):
        return campaign.publish_files(
            [("statements/doc/D1.json", __file__)], "msg", api=api)

    def test_no_changes_after_connection_error_is_success(self):
        api = mock.Mock()
        api.create_commit.side_effect = [
            ConnectionError("connection reset by peer"),
            self._http_error(
                400, "No files have been modified since last commit"),
        ]
        stderr = io.StringIO()
        with mock.patch.object(campaign.time, "sleep"), \
                redirect_stderr(stderr):
            result = self._publish(api)
        self.assertIsNone(result)
        self.assertEqual(api.create_commit.call_count, 2)
        self.assertIn("already published", stderr.getvalue())

    def test_other_400_propagates(self):
        api = mock.Mock()
        api.create_commit.side_effect = self._http_error(
            400, "Invalid commit operation: path is not allowed")
        with mock.patch.object(campaign.time, "sleep"):
            with self.assertRaises(HfHubHTTPError):
                self._publish(api)
        self.assertEqual(api.create_commit.call_count, 1)

    def test_no_changes_text_with_5xx_propagates(self):
        api = mock.Mock()
        api.create_commit.side_effect = self._http_error(
            500, "No files have been modified")
        with mock.patch.object(campaign.time, "sleep"):
            with self.assertRaises(HfHubHTTPError):
                self._publish(api)

    def test_normal_success_is_unchanged(self):
        api = mock.Mock()
        api.create_commit.return_value = "commit-result"
        result = self._publish(api)
        self.assertEqual(result, "commit-result")
        self.assertEqual(api.create_commit.call_count, 1)
        kwargs = api.create_commit.call_args.kwargs
        self.assertEqual(kwargs["repo_id"], campaign.V2_REPO)
        self.assertEqual(kwargs["commit_message"], "msg")
        self.assertEqual(
            [op.path_in_repo for op in kwargs["operations"]],
            ["statements/doc/D1.json"])


class FailureRecordTest(unittest.TestCase):
    """ジョブ失敗時にエラー本文が成果物へ残ること。秘密は伏せる。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.work = os.path.join(self.tmp, "statements")

    def test_main_writes_failure_record_and_reraises(self):
        secret = "hf_" + "A" * 34
        error = RuntimeError(
            f"boom token={secret} Authorization: Bearer {secret}")
        with mock.patch.object(campaign, "run_month",
                               side_effect=error), \
                mock.patch.dict(os.environ, {"HF_TOKEN": secret}), \
                redirect_stderr(io.StringIO()):
            with self.assertRaises(RuntimeError):
                campaign.main(["run", "--month", "2026-11",
                               "--work-dir", self.work])
        path = os.path.join(self.work, "failure.txt")
        with open(path, encoding="utf-8") as fh:
            record = fh.read()
        self.assertIn("RuntimeError", record)
        self.assertIn("boom", record)
        self.assertIn("Traceback", record)
        self.assertNotIn(secret, record)
        self.assertIn("[redacted]", record)

    def test_main_success_writes_no_failure_record(self):
        with mock.patch.object(campaign, "run_month",
                               return_value={"ok": True}):
            result = campaign.main(["run", "--month", "2026-11",
                                    "--work-dir", self.work])
        self.assertEqual(result, 0)
        self.assertFalse(
            os.path.exists(os.path.join(self.work, "failure.txt")))

    def test_workflow_keeps_failure_evidence_for_all_jobs(self):
        path = os.path.join(os.path.dirname(__file__), "..", ".github",
                            "workflows", "statements_campaign.yml")
        with open(path, encoding="utf-8") as fh:
            workflow = fh.read()
        # manifest / run / aggregate / migrate-layout（一時）の
        # 4ジョブすべてが対象。移行完了後に3へ戻す。
        self.assertEqual(
            workflow.count("            work/statements/failure.txt"), 4)
        self.assertEqual(workflow.count("-stderr"), 8)

    def test_failure_record_published_to_hf_when_upload(self):
        # 成果物が読めない経路でもエラー本文を確認できるよう、
        # upload 有効時は失敗記録を HF へも配置する。配置は
        # publish_files (create_commit) ではなく upload_file 経路。
        secret = "hf_" + "B" * 34
        error = RuntimeError(f"boom token={secret}")
        fake_api = mock.Mock()
        with mock.patch.object(campaign, "run_month",
                               side_effect=error), \
                mock.patch.object(campaign, "HfApi",
                                  return_value=fake_api), \
                mock.patch.object(campaign, "publish_files") as publish, \
                mock.patch.dict(os.environ, {"HF_TOKEN": secret}), \
                redirect_stderr(io.StringIO()):
            with self.assertRaises(RuntimeError):
                campaign.main(["run", "--month", "2026-11",
                               "--work-dir", self.work, "--upload"])
        publish.assert_not_called()
        fake_api.upload_file.assert_called_once()
        kwargs = fake_api.upload_file.call_args.kwargs
        self.assertRegex(
            kwargs["path_in_repo"],
            r"^statements/failure/\d{4}-\d{2}/run-2026-11-\d{8}T\d{12}Z\.txt$")
        self.assertEqual(kwargs["repo_id"], campaign.V2_REPO)
        self.assertEqual(kwargs["repo_type"], "dataset")
        self.assertEqual(kwargs["path_or_fileobj"],
                         os.path.join(self.work, "failure.txt"))
        with open(kwargs["path_or_fileobj"], encoding="utf-8") as fh:
            record = fh.read()
        self.assertIn("boom", record)
        self.assertNotIn(secret, record)

    def test_failure_record_not_published_without_upload(self):
        fake_api = mock.Mock()
        with mock.patch.object(campaign, "run_month",
                               side_effect=RuntimeError("boom")), \
                mock.patch.object(campaign, "HfApi",
                                  return_value=fake_api), \
                redirect_stderr(io.StringIO()):
            with self.assertRaises(RuntimeError):
                campaign.main(["run", "--month", "2026-11",
                               "--work-dir", self.work])
        fake_api.upload_file.assert_not_called()

    def test_publish_failure_does_not_mask_original_error(self):
        # 配置自体が失敗しても、元の例外がそのまま伝播する。
        # 再試行対象でない例外を使い、バックオフ待ちを避ける。
        stderr = io.StringIO()
        fake_api = mock.Mock()
        fake_api.upload_file.side_effect = RuntimeError("hf down")
        with mock.patch.object(campaign, "run_aggregate",
                               side_effect=ValueError("original")), \
                mock.patch.object(campaign, "HfApi",
                                  return_value=fake_api), \
                redirect_stderr(stderr):
            with self.assertRaises(ValueError):
                campaign.main(["aggregate", "--work-dir", self.work,
                               "--upload"])
        self.assertIn("could not be published", stderr.getvalue())
        self.assertIn("hf down", stderr.getvalue())

    def test_success_marker_published_when_enabled(self):
        # 診断マーカーは環境変数で明示した場合だけ配置する。
        fake_api = mock.Mock()
        stdout = io.StringIO()
        with mock.patch.object(campaign, "run_month",
                               return_value={"ok": True}), \
                mock.patch.object(campaign, "HfApi",
                                  return_value=fake_api), \
                mock.patch.dict(os.environ,
                                {campaign.SUCCESS_MARKER_ENV: "true"}), \
                mock.patch("sys.stdout", stdout), \
                redirect_stderr(io.StringIO()):
            result = campaign.main(["run", "--month", "2026-11",
                                    "--work-dir", self.work,
                                    "--upload"])
        self.assertEqual(result, 0)
        self.assertIn('"ok": true', stdout.getvalue())
        fake_api.upload_file.assert_called_once()
        kwargs = fake_api.upload_file.call_args.kwargs
        self.assertRegex(
            kwargs["path_in_repo"],
            r"^statements/diag/\d{4}-\d{2}/run-2026-11-\d{8}T\d{12}Z\.txt$")
        self.assertEqual(kwargs["repo_id"], campaign.V2_REPO)
        self.assertEqual(kwargs["repo_type"], "dataset")
        with open(kwargs["path_or_fileobj"], encoding="utf-8") as fh:
            marker = fh.read()
        self.assertIn("command: run", marker)
        self.assertIn("target: 2026-11", marker)
        self.assertIn("completed_at: ", marker)

    def test_success_marker_not_published_by_default(self):
        # 通常運用では upload 有効でもマーカーを配置しない。
        # ジョブごとにコミットを1件消費し、頻度予算を圧迫するため。
        fake_api = mock.Mock()
        env = {k: v for k, v in os.environ.items()
               if k != campaign.SUCCESS_MARKER_ENV}
        with mock.patch.object(campaign, "run_month",
                               return_value={"ok": True}), \
                mock.patch.object(campaign, "HfApi",
                                  return_value=fake_api), \
                mock.patch.dict(os.environ, env, clear=True), \
                redirect_stderr(io.StringIO()):
            result = campaign.main(["run", "--month", "2026-11",
                                    "--work-dir", self.work,
                                    "--upload"])
        self.assertEqual(result, 0)
        fake_api.upload_file.assert_not_called()

    def test_success_marker_not_published_without_upload(self):
        fake_api = mock.Mock()
        with mock.patch.object(campaign, "run_month",
                               return_value={"ok": True}), \
                mock.patch.object(campaign, "HfApi",
                                  return_value=fake_api), \
                redirect_stderr(io.StringIO()):
            result = campaign.main(["run", "--month", "2026-11",
                                    "--work-dir", self.work])
        self.assertEqual(result, 0)
        fake_api.upload_file.assert_not_called()

    def test_success_marker_failure_does_not_fail_job(self):
        # マーカー配置の失敗はジョブを失敗させず、stderr へ残す。
        stderr = io.StringIO()
        fake_api = mock.Mock()
        fake_api.upload_file.side_effect = RuntimeError("hf down")
        with mock.patch.object(campaign, "run_aggregate",
                               return_value={"ok": True}), \
                mock.patch.object(campaign, "HfApi",
                                  return_value=fake_api), \
                mock.patch.dict(os.environ,
                                {campaign.SUCCESS_MARKER_ENV: "1"}), \
                redirect_stderr(stderr):
            result = campaign.main(["aggregate", "--work-dir", self.work,
                                    "--upload"])
        self.assertEqual(result, 0)
        self.assertIn("success marker could not be published",
                      stderr.getvalue())
        self.assertIn("hf down", stderr.getvalue())

    def test_broken_pipe_on_result_print_still_returns_zero(self):
        # tee の出力先が無くてパイプの読み手が消えた場合、結果の
        # 印字で BrokenPipeError になっても、コマンド自体が成功
        # していれば終了コードは 0 のままにする。
        class BrokenStdout:
            def write(self, _text):
                raise BrokenPipeError("pipe closed")

            def flush(self):
                raise BrokenPipeError("pipe closed")

            def fileno(self):
                raise OSError("no fd")

        stderr = io.StringIO()
        with mock.patch.object(campaign, "run_month",
                               return_value={"ok": True}), \
                mock.patch("sys.stdout", BrokenStdout()), \
                redirect_stderr(stderr):
            result = campaign.main(["run", "--month", "2026-11",
                                    "--work-dir", self.work])
        self.assertEqual(result, 0)
        self.assertIn("result could not be printed", stderr.getvalue())
        self.assertFalse(
            os.path.exists(os.path.join(self.work, "failure.txt")))

    def test_workflow_creates_work_dir_before_tee(self):
        # tee の出力先 work/ が無いと tee が起動直後に失敗し、
        # 結果印字の BrokenPipeError でジョブが落ちる。全ジョブ
        # （migrate-layout は一時）の tee ステップで先に作ること。
        # manifest の索引取得ステップ分と合わせて5か所。
        # 移行完了後に4へ戻す。
        path = os.path.join(os.path.dirname(__file__), "..", ".github",
                            "workflows", "statements_campaign.yml")
        with open(path, encoding="utf-8") as fh:
            workflow = fh.read()
        self.assertEqual(workflow.count("mkdir -p work"), 5)


class WorkersPoolTest(RunMonthTestBase, unittest.TestCase):
    def test_run_month_workers_two_and_cleanup(self):
        with mock.patch.object(campaign.generator, "build",
                               side_effect=self._fake_build):
            summary = campaign.run_month(
                "2026-11", stage=1, work_dir=self.work, out_dir=self.out,
                manifest_file=self.manifest, silver_file=self.silver,
                zip_dir=self.zip_dir, workers=2, fetch_ledger=False,
                pdf_index={})
        self.assertEqual(summary["status_counts"],
                         {"failed": 1, "ok": 1, "partial": 1,
                          "skipped": 1})
        self.assertFalse(os.path.exists(os.path.join(self.work, "docs",
                                                     "OKDOC")))
        # zip_dir のローカル写しは消さない。
        self.assertTrue(os.path.exists(
            os.path.join(self.zip_dir, "OKDOC.zip")))


class CommitRateLimitTest(unittest.TestCase):
    """HF コミット作成レート制限（128件/時）への待ち合わせ。

    段階1の全月 dispatch で93ジョブ中30件が 429 で失敗した。
    publish 経路は応答の retry-after に基づいて待ってから
    再試行し、待ち上限を超える場合は失敗させる。
    """

    def _rate_limited(self, message, headers=None):
        return HfHubHTTPError(
            message,
            response=SimpleNamespace(
                status_code=429, headers=headers or {}, request=None),
            server_message=message)

    def _publish(self, api):
        return campaign.publish_files(
            [("statements/doc/D1.json", __file__)], "msg", api=api)

    def test_waits_retry_after_minutes_then_succeeds(self):
        api = mock.Mock()
        api.create_commit.side_effect = [
            self._rate_limited(
                "429 Too Many Requests. You have exceeded the rate "
                "limit for repository commit creation (128 per hour). "
                "You can retry this action in 32 minutes."),
            "commit-result",
        ]
        stderr = io.StringIO()
        with mock.patch.object(campaign.time, "sleep") as sleep, \
                mock.patch.object(campaign.random, "uniform",
                                  return_value=0), \
                redirect_stderr(stderr):
            result = self._publish(api)
        self.assertEqual(result, "commit-result")
        self.assertEqual(api.create_commit.call_count, 2)
        sleep.assert_called_once_with(32 * 60.0)
        self.assertIn("rate limited", stderr.getvalue())

    def test_waits_retry_after_header_seconds(self):
        api = mock.Mock()
        api.upload_file.side_effect = [
            self._rate_limited("429", headers={"Retry-After": "90"}),
            "upload-result",
        ]
        with mock.patch.object(campaign.time, "sleep") as sleep, \
                mock.patch.object(campaign.random, "uniform",
                                  return_value=0), \
                redirect_stderr(io.StringIO()):
            result = campaign._upload_single_file(
                __file__, "statements/failure/x.txt", "msg", api=api)
        self.assertEqual(result, "upload-result")
        sleep.assert_called_once_with(90.0)

    def test_wait_beyond_cap_propagates_without_sleeping(self):
        api = mock.Mock()
        api.create_commit.side_effect = self._rate_limited(
            "You can retry this action in 120 minutes.")
        with mock.patch.object(campaign.time, "sleep") as sleep, \
                mock.patch.object(campaign.random, "uniform",
                                  return_value=0), \
                redirect_stderr(io.StringIO()):
            with self.assertRaises(HfHubHTTPError):
                self._publish(api)
        sleep.assert_not_called()
        self.assertEqual(api.create_commit.call_count, 1)

    def test_cumulative_wait_cap_propagates(self):
        # 40分待ちを2回（累計80分）までは許容し、3回目で
        # 累計上限90分を超えるため失敗させる。
        api = mock.Mock()
        api.create_commit.side_effect = [
            self._rate_limited(
                "You can retry this action in 40 minutes."),
            self._rate_limited(
                "You can retry this action in 40 minutes."),
            self._rate_limited(
                "You can retry this action in 40 minutes."),
            "commit-result",
        ]
        with mock.patch.object(campaign.time, "sleep") as sleep, \
                mock.patch.object(campaign.random, "uniform",
                                  return_value=0), \
                redirect_stderr(io.StringIO()):
            with self.assertRaises(HfHubHTTPError):
                self._publish(api)
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(api.create_commit.call_count, 3)

    def test_missing_retry_after_waits_default(self):
        api = mock.Mock()
        api.create_commit.side_effect = [
            self._rate_limited("429 Too Many Requests"),
            "commit-result",
        ]
        with mock.patch.object(campaign.time, "sleep") as sleep, \
                mock.patch.object(campaign.random, "uniform",
                                  return_value=0), \
                redirect_stderr(io.StringIO()):
            result = self._publish(api)
        self.assertEqual(result, "commit-result")
        sleep.assert_called_once_with(30 * 60.0)

    def test_workflow_parallelism_within_commit_budget(self):
        # 並行8・間隔300秒がコミット予算100件/時の導出と一致する。
        path = os.path.join(os.path.dirname(__file__), "..", ".github",
                            "workflows", "statements_campaign.yml")
        with open(path, encoding="utf-8") as fh:
            workflow = fh.read()
        self.assertIn("max-parallel: 8", workflow)
        self.assertIn('default: "300"', workflow)
        self.assertEqual(
            campaign.DEFAULT_CHECKPOINT_MIN_INTERVAL_SEC, 300)
        self.assertEqual(
            campaign.DEFAULT_AGGREGATE_MIN_INTERVAL_SEC, 45)
        # 小さいジョブの回転（約10分・1コミット）でも予算内。
        self.assertLessEqual(8 * 6, campaign.COMMIT_BUDGET_PER_HOUR)



class ShardingTest(unittest.TestCase):
    """HF の1ディレクトリ10,000ファイル上限に当たらない配置。

    書類は提出月別（最大月3,274件）、会社はキー先頭3文字別
    （会社キー全件11,430件、最大シャード929件）に分ける。
    """

    def test_aggregate_reads_sharded_doc_and_publishes_sharded_company(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        input_dir = os.path.join(tmp, "in")
        manifest = campaign.build_manifest([_index_row("OKDOC")])
        campaign.write_jsonl(os.path.join(input_dir, "manifest.jsonl"),
                             manifest)
        doc = AggregateTest()._doc("OKDOC")
        doc_path = os.path.join(input_dir, "doc", "2026-11",
                                "OKDOC.json")
        campaign.write_json(doc_path, doc)
        with open(doc_path, "rb") as fh:
            sha = hashlib.sha256(fh.read()).hexdigest()
        campaign.write_jsonl(
            os.path.join(input_dir, "ledger", "month=2026-11.jsonl"),
            [{"doc_id": "OKDOC", "status": "ok", "reasons": [],
              "sha256": sha,
              "processed_at": "2026-12-12T00:00:00+00:00"}])
        api = mock.Mock()
        result = campaign.run_aggregate(
            work_dir=os.path.join(tmp, "work"), input_dir=input_dir,
            out_dir=os.path.join(tmp, "out"), upload=True,
            publish_min_interval_sec=0, api=api)
        self.assertEqual(result["companies"], 1)
        paths = [op.path_in_repo
                 for call in api.create_commit.call_args_list
                 for op in call.kwargs["operations"]]
        self.assertIn("statements/company/E00/E00001.json", paths)
        self.assertIn("statements/index.json", paths)
        self.assertTrue(os.path.exists(os.path.join(
            tmp, "out", "company", "E00", "E00001.json")))

class _FakeRepoApi:
    """パス集合に対して Copy / Delete を適用する移行テスト用の偽 API。"""

    def __init__(self, paths):
        self.paths = set(paths)
        self.commits = []

    def list_repo_tree(self, repo_id, prefix, repo_type=None,
                       recursive=False):
        # HF はディレクトリ自体が無いと404になる。
        entries = [SimpleNamespace(path=p) for p in sorted(self.paths)
                   if p.startswith(prefix + "/")]
        if not entries:
            raise EntryNotFoundError(f"{prefix} not found")
        return entries

    def create_commit(self, repo_id=None, repo_type=None, operations=None,
                      commit_message=None):
        self.commits.append(operations)
        for op in operations:
            src = getattr(op, "src_path_in_repo", None)
            if src is not None:
                assert src in self.paths
                self.paths.add(op.path_in_repo)
            else:
                self.paths.discard(op.path_in_repo)
        return SimpleNamespace(commit_url="fake")


class MigrateLayoutTest(unittest.TestCase):
    """一時コマンド migrate-layout。移行完了後にテストごと削除する。"""

    def _manifest(self, tmp, rows):
        path = os.path.join(tmp, "manifest.jsonl")
        campaign.write_jsonl(path, rows)
        return path

    def test_moves_docs_deletes_companies_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = self._manifest(tmp, [
                {"doc_id": "A", "submit_month": "2026-11"},
                {"doc_id": "B", "submit_month": "2026-06"},
                {"doc_id": "C", "submit_month": "2026-06"},
            ])
            api = _FakeRepoApi({
                "statements/doc/A.json",
                "statements/doc/B.json",
                "statements/doc/C.json",
                # C はシャーディング後に再生成済み。平坦分だけ消す。
                "statements/doc/2026-06/C.json",
                "statements/company/E00001.json",
                "statements/company/G14001.json",
                "statements/company/E00/E00001.json",
            })
            result = campaign.run_migrate_layout(
                work_dir=tmp, manifest_file=manifest, api=api,
                upload=True, chunk=2, min_interval_sec=0)
            self.assertEqual(result["doc_flat_before"], 3)
            self.assertEqual(result["doc_moved"], 2)
            self.assertEqual(result["doc_already_sharded"], 1)
            self.assertEqual(result["doc_moved_by_month"],
                             {"2026-06": 1, "2026-11": 1})
            self.assertEqual(result["company_flat_before"], 2)
            self.assertEqual(result["doc_flat_after"], 0)
            self.assertEqual(result["company_flat_after"], 0)
            # 書類2塊（2件+1件）＋会社1塊。
            self.assertEqual(result["commits"], 3)
            self.assertEqual(api.paths, {
                "statements/doc/2026-11/A.json",
                "statements/doc/2026-06/B.json",
                "statements/doc/2026-06/C.json",
                "statements/company/E00/E00001.json",
            })
            # 再実行しても何も起きない。
            again = campaign.run_migrate_layout(
                work_dir=tmp, manifest_file=manifest, api=api,
                upload=True, chunk=2, min_interval_sec=0)
            self.assertEqual(again["doc_flat_before"], 0)
            self.assertEqual(again["commits"], 0)
            self.assertEqual(len(api.commits), 3)

    def test_company_dir_gone_after_migration_is_not_an_error(self):
        # 会社旧平坦分だけを消すと statements/company ごと消え、
        # 最終確認の列挙が404になる。空集合として完了すること。
        with tempfile.TemporaryDirectory() as tmp:
            manifest = self._manifest(tmp, [
                {"doc_id": "A", "submit_month": "2026-11"}])
            api = _FakeRepoApi({
                "statements/doc/A.json",
                "statements/company/E00001.json",
            })
            result = campaign.run_migrate_layout(
                work_dir=tmp, manifest_file=manifest, api=api,
                upload=True, min_interval_sec=0)
            self.assertEqual(result["company_flat_after"], 0)
            self.assertEqual(api.paths,
                             {"statements/doc/2026-11/A.json"})

    def test_repo_paths_404_is_empty_but_other_errors_propagate(self):
        def api_raising(exc):
            api = mock.Mock()
            api.list_repo_tree.side_effect = exc
            return api

        http_404 = HfHubHTTPError(
            "not found",
            response=SimpleNamespace(status_code=404, headers={},
                                     request=None),
            server_message="not found")
        self.assertEqual(
            campaign._repo_paths(api_raising(http_404),
                                 "statements/company"), set())
        http_403 = HfHubHTTPError(
            "forbidden",
            response=SimpleNamespace(status_code=403, headers={},
                                     request=None),
            server_message="forbidden")
        with self.assertRaises(HfHubHTTPError):
            campaign._repo_paths(api_raising(http_403),
                                 "statements/company")

    def test_unknown_doc_aborts_before_any_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = self._manifest(tmp, [
                {"doc_id": "A", "submit_month": "2026-11"}])
            api = _FakeRepoApi({"statements/doc/A.json",
                                "statements/doc/UNKNOWN.json"})
            with self.assertRaises(RuntimeError):
                campaign.run_migrate_layout(
                    work_dir=tmp, manifest_file=manifest, api=api,
                    upload=True, min_interval_sec=0)
            self.assertEqual(api.commits, [])

    def test_without_upload_only_plans(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = self._manifest(tmp, [
                {"doc_id": "A", "submit_month": "2026-11"}])
            api = _FakeRepoApi({"statements/doc/A.json",
                                "statements/company/E00001.json"})
            result = campaign.run_migrate_layout(
                work_dir=tmp, manifest_file=manifest, api=api)
            self.assertEqual(result["doc_moved"], 1)
            self.assertEqual(result["commits"], 0)
            self.assertEqual(api.commits, [])


if __name__ == "__main__":
    unittest.main()


class PartialFixCampaignTest(unittest.TestCase):
    """段階2 partial 修正（型5・failed・skipped）の回帰テスト。"""

    def test_amendment_inherits_parent_period(self):
        rows = campaign.build_manifest([
            _index_row("ORIG"),
            _index_row("AMEND1", doc_type="130", parent_doc_id="ORIG",
                       period_start=None, period_end=None),
            _index_row("AMEND2", doc_type="130", parent_doc_id="AMEND1",
                       period_start=None, period_end=None),
            # 親が母数に無い・提出者が食い違う場合は推定せず null。
            _index_row("ORPHAN", doc_type="130", parent_doc_id="MISSING",
                       period_start=None, period_end=None),
            _index_row("OTHER", doc_type="130", parent_doc_id="ORIG",
                       edinet_code="E99999",
                       period_start=None, period_end=None),
        ])
        by_id = {r["doc_id"]: r for r in rows}
        for doc_id in ("AMEND1", "AMEND2"):
            self.assertEqual(
                (by_id[doc_id]["period_start"],
                 by_id[doc_id]["period_end"]),
                ("2025-04-01", "2026-03-31"))
        for doc_id in ("ORPHAN", "OTHER"):
            self.assertIsNone(by_id[doc_id]["period_start"])
            self.assertIsNone(by_id[doc_id]["period_end"])

    def test_submit_date_tar_fallback_after_v2_missing(self):
        row = campaign.build_manifest([
            _index_row("D1", raw_zip_path=None)])[0]
        with tempfile.TemporaryDirectory() as tmp:
            tar_path = os.path.join(tmp, "day.tar")
            with tarfile.open(tar_path, "w") as tf:
                info = tarfile.TarInfo("zip/D1.zip")
                payload = b"zip-bytes"
                info.size = len(payload)
                tf.addfile(info, io.BytesIO(payload))
            downloads = []

            def fake_download(repo_id, filename, local_dir, revision=None):
                downloads.append((repo_id, filename))
                if repo_id == campaign.V2_REPO:
                    return None
                return tar_path

            with mock.patch.object(campaign, "_download_or_none",
                                   side_effect=fake_download):
                acquired = campaign.acquire_zips([row], tmp)
            path, source = acquired["D1"]
            self.assertEqual(source, "v1_tar")
            with open(path, "rb") as fh:
                self.assertEqual(fh.read(), b"zip-bytes")
            self.assertIn(
                (campaign.V1_REPO, "raw/edinet/2026/11/16.tar"), downloads)


class Stage2PartialGeneratorTest(unittest.TestCase):
    """段階2 partial 型7・型8・型9（生成器担当）の回帰テスト。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.workspace = os.path.join(self.tmp, "doc-work")
        generator.configure(self.workspace, pdf_index={})
        with zipfile.ZipFile(
                os.path.join(self.workspace, "zips", "D1.zip"), "w") as zf:
            zf.writestr("XBRL/PublicDoc/main.xbrl", "<xbrl/>")

    def _row(self, local, ns, label, depth=1, abstract=False):
        return {"depth": depth, "local": local, "ns": ns,
                "label_ja": label, "abstract": abstract}

    def _fact(self, element, start, end, value, dimension=""):
        return {"element": element, "context_start": start,
                "context_end": end, "dimension": dimension,
                "value": value, "unit": "iso4217:JPY"}

    def _build(self, trees, silver, linkroles=None, se_trees=None,
               segment_trees=None):
        cache = {
            "instance": "main.xbrl", "extractor_version": 1,
            "linkroles": linkroles or [], "trees": trees,
            "se_trees": se_trees or {}, "notes_trees": {},
            "notes_roles_all": [],
            "segment_trees": segment_trees or {},
            "segment_roles_all": list(segment_trees or {}),
            "facts": [], "textblocks": []}
        with open(os.path.join(self.workspace, "work", "tree-D1.json"),
                  "w", encoding="utf-8") as fh:
            json.dump(cache, fh)
        return generator.build(
            "D1",
            {"D1": {"docID": "D1", "edinetCode": "E00001",
                    "secCode": "12340", "filerName": "提出者株式会社",
                    "docTypeCode": "120", "periodStart": "2025-04-01",
                    "periodEnd": "2026-03-31",
                    "submitDateTime": "2026-11-16 09:00"}},
            silver)

    def test_recon_table_shapes_stage2(self):
        # ダッシュ字形「─」、注記文行、桁区切りピリオド
        raw = [["資産", "前連結会計年度", "当連結会計年度"],
               ["報告セグメント計", "100", "200"],
               ["セグメント間取引消去", "─", "─"],
               ["全社資産（注）", "4.378", "10"],
               ["連結財務諸表の資産合計", "4,478", "210"],
               ["(注) 全社資産は管理部門に係る資産であります。",
                "(注) 全社資産は管理部門に係る資産であります。",
                "(注) 全社資産は管理部門に係る資産であります。"]]
        parsed, skipped = generator.parse_segment_reconciliation_table(
            raw, inherited_unit=1_000_000)
        self.assertEqual(skipped, 0)
        self.assertEqual(parsed[0]["segment_total"],
                         {1: 100_000_000, 0: 200_000_000})
        self.assertEqual(parsed[0]["items"][1]["values"][1],
                         4_378_000_000)
        # 項目名列が重複し金額列が3列目の単一期間表
        raw = [["利益", "利益", "金額"],
               ["報告セグメント計", "報告セグメント計", "100"],
               ["全社費用", "全社費用", "△20"],
               ["連結財務諸表の営業利益", "連結財務諸表の営業利益", "80"]]
        parsed, skipped = generator.parse_segment_reconciliation_table(
            raw, inherited_unit=1_000_000, inherited_period=0)
        self.assertEqual((len(parsed), skipped), (1, 0))
        self.assertEqual(parsed[0]["consolidated"], {0: 80_000_000})
        # 単位表記にコロンが無い形と「計」の無い転置表見出し
        raw = [["", "", "(単位 百万円)"],
               ["その他の項目", "報告セグメント", "調整額",
                "連結財務諸表計上額"],
               ["減価償却費", "100", "─", "100"]]
        parsed, skipped = generator.parse_segment_reconciliation_table(
            raw, inherited_period=1)
        self.assertEqual((len(parsed), skipped), (1, 0))
        self.assertEqual(parsed[0]["segment_total"], {1: 100_000_000})
        # 収益分解表は差異調整表ではなく、読めない表に数えない
        raw = [["", "顧客との契約から生じる収益", "計"],
               ["報告セグメント計", "100", "100"],
               ["合計", "100", "100"]]
        self.assertEqual(
            generator.parse_segment_reconciliation_table(
                raw, inherited_unit=1000), ([], 0))

    def test_recon_context_ref_periods(self):
        # 期間が要素の contextRef にだけある単一期間表
        zip_path = os.path.join(self.workspace, "zips", "D1.zip")
        table = ("<table><tr><td>利益（千円）</td><td>利益（千円）</td></tr>"
                 "<tr><td>報告セグメント計</td><td>100</td></tr>"
                 "<tr><td>全社費用</td><td>△20</td></tr>"
                 "<tr><td>連結損益計算書の営業利益</td><td>80</td></tr>"
                 "</table>")
        html = ("<html><body>"
                '<ix:nonNumeric name="jpcrp_cor:DescriptionOfNatureAnd'
                'AmountsOfDifferencesBetweenReportableSegmentsTotalAnd'
                'FinancialStatementsTextBlock" '
                'contextRef="Prior1YearDuration">' + table +
                "</ix:nonNumeric>"
                '<ix:nonNumeric name="jpcrp_cor:DescriptionOfNatureAnd'
                'AmountsOfDifferencesBetweenReportableSegmentsTotalAnd'
                'FinancialStatementsTextBlock" '
                'contextRef="CurrentYearDuration">'
                + table.replace("100", "200").replace("△20", "△50")
                       .replace("80", "150") +
                "</ix:nonNumeric></body></html>")
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("XBRL/PublicDoc/main.xbrl", "<xbrl/>")
            zf.writestr("XBRL/PublicDoc/doc_ixbrl.htm", html)
        found, tables = generator.load_segment_reconciliation(zip_path)
        self.assertTrue(found)
        parsed = [p for raw, unit, period in tables
                  for p in generator.parse_segment_reconciliation_table(
                      raw, unit, period)[0]]
        self.assertEqual([p["segment_total"] for p in parsed],
                         [{1: 100_000}, {0: 200_000}])

    def test_empty_roles_and_no_statements_in_source(self):
        jppfs = ("http://disclosure.edinet-fsa.go.jp/taxonomy/jppfs/"
                 "2025-11-01/jppfs_cor")
        bs_uri = "http://x/role/jppfs/rol_ConsolidatedBalanceSheet"
        pl_uri = "http://x/role/jppfs/rol_StatementOfIncome"
        se_uri = ("http://x/role/jppfs/"
                  "rol_ConsolidatedStatementOfChangesInEquity")
        trees = {
            f"BS:{bs_uri}": {"rows": [
                self._row("ConsolidatedBalanceSheetHeading", jppfs,
                          "連結貸借対照表", depth=0, abstract=True)]},
            f"PL:{pl_uri}": {"rows": [
                self._row("NetSales", jppfs, "売上高")]},
        }
        se_trees = {se_uri: {"rows": [
            self._row("ConsolidatedStatementOfChangesInEquityHeading",
                      jppfs, "連結株主資本等変動計算書", depth=0,
                      abstract=True)]}}
        linkroles = [{"uri": u} for u in (bs_uri, pl_uri, se_uri)]
        silver = [self._fact("jppfs_cor:NetSales", "2025-04-01",
                             "2026-03-31", 100.0,
                             dimension=generator.NONCONS_DIM)]
        doc, _stats, status, reasons = self._build(
            trees, silver, linkroles=linkroles, se_trees=se_trees)
        self.assertEqual((status, reasons), ("ok", []))
        self.assertEqual([(s["kind"], s["basis"])
                          for s in doc["statements"]],
                         [("PL", "non_consolidated")])
        # 諸表事実もロールも無い書類は源泉に諸表が無い形
        doc, _stats, status, reasons = self._build(
            {}, [self._fact("jpdei_cor:NumberOfSubmissionDEI",
                            "2026-03-31", "2026-03-31", 1.0)])
        self.assertEqual((status, reasons), ("ok", []))
        self.assertTrue(doc["no_statements_in_source"])
        # 諸表事実があるのにロールが無い形は欠けとして残す
        _doc, _stats, status, reasons = self._build(
            {}, [self._fact("jppfs_cor:Assets", "2026-03-31",
                            "2026-03-31", 100.0)])
        self.assertEqual(status, "partial")
        self.assertIn("NO_STATEMENTS", reasons)

    def test_silver_conflict_only_when_used(self):
        jppfs = ("http://disclosure.edinet-fsa.go.jp/taxonomy/jppfs/"
                 "2025-11-01/jppfs_cor")
        trees = {"BS:http://x/role/jppfs/rol_ConsolidatedBalanceSheet": {
            "rows": [self._row("Assets", jppfs, "資産合計")]}}
        silver = [
            self._fact("jppfs_cor:Assets", "2026-03-31", "2026-03-31",
                       100.0),
            # 諸表外項目の競合は情報として記録し partial にしない
            self._fact("jpcrp_cor:NumberOfMaleDirectors", "2026-03-31",
                       "2026-03-31", 9.0),
            self._fact("jpcrp_cor:NumberOfMaleDirectors", "2026-03-31",
                       "2026-03-31", 11.0),
        ]
        doc, _stats, status, reasons = self._build(trees, silver)
        self.assertEqual((status, reasons), ("ok", []))
        self.assertEqual(doc["silver_conflict_keys"], 1)
        self.assertEqual(doc["silver_conflict_used_keys"], 0)
        # 生成対象で使われる競合は partial
        silver.append(self._fact("jppfs_cor:Assets", "2026-03-31",
                                 "2026-03-31", 200.0))
        doc, _stats, status, reasons = self._build(trees, silver)
        self.assertEqual(status, "partial")
        self.assertIn("SILVER_VALUE_CONFLICT:1", reasons)
        self.assertEqual(doc["silver_conflict_used_keys"], 1)

    def test_old_taxonomy_statements(self):
        # 旧タクソノミ jpfr（非 iXBRL）の BS は読み、SE は理由を残す
        ns = "http://info.edinet-fsa.go.jp/jp/fr/gaap/t/cte/2009-03-09"
        bs_uri = ("http://info.edinet-fsa.go.jp/jp/fr/gaap/role/"
                  "NonConsolidatedBalanceSheets")
        se_uri = ("http://info.edinet-fsa.go.jp/jp/fr/gaap/role/"
                  "NonConsolidatedStatementsOfChangesInNetAssets")
        trees = {f"BS:{bs_uri}": {"rows": [
            self._row("CashAndDeposits", ns, "現金及び預金")]}}
        silver = [self._fact("cte:CashAndDeposits", "2009-12-31",
                             "2009-12-31", 100.0)]
        doc, _stats, status, reasons = self._build(
            trees, silver,
            linkroles=[{"uri": bs_uri}, {"uri": se_uri}])
        self.assertEqual(status, "partial")
        self.assertEqual(reasons, ["MISSING_STATEMENT:SE/non_consolidated"])
        self.assertEqual(doc["statements"][0]["basis"],
                         "non_consolidated")
        self.assertEqual(doc["statements"][0]["rows"][0]["values"],
                         [100.0])
