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

from pipeline import hf_sync, pack
from pipeline.pack_store import HfPackStore
from pipeline.statements import campaign, generator, textblock
from pipeline.statements.extractors.common import safe_extract_zip
from tests.fake_pack_repo import InMemoryPackRepository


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
                "instance": "main.xbrl", "extractor_version": 5,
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
        # 諸表事実があるのにロールが取れない形は抽出の一時失敗と
        # みなし、partial で確定させず再試行可能な failed にする
        self.assertEqual(status, "failed")
        self.assertIn("NO_STATEMENTS", reasons)
        self.assertEqual(doc["generation_status"], "failed")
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
                           "extractor_version": 5, "trees": {}}, fh)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with mock.patch.object(generator.subprocess, "run",
                               side_effect=fake_run) as run:
            self.assertEqual(generator.extract_tree("D1"), out)
            # 新キャッシュは再利用し、2回目は実行しない。
            self.assertEqual(generator.extract_tree("D1"), out)
        self.assertEqual(run.call_count, 1)

    def test_load_failed_tree_is_retryable_failure(self):
        # arelle 読込失敗（error）のツリーは再利用せず再抽出し、
        # 再抽出でも失敗すれば例外（台帳 failed で再試行）にする。
        # 空ツリーのまま生成すると諸表のある書類が NO_STATEMENTS の
        # partial として確定してしまう（2021-04 の94件）。
        workspace = os.path.join(self.tmp, "doc-work")
        generator.configure(workspace, pdf_index={})
        zip_path = os.path.join(workspace, "zips", "D1.zip")
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("XBRL/PublicDoc/main.xbrl", "<xbrl/>")
        out = os.path.join(workspace, "work", "tree-D1.json")
        with open(out, "w", encoding="utf-8") as fh:
            json.dump({"instance": "main.xbrl", "extractor_version": 5,
                       "error": "load failed", "trees": {}}, fh)

        def fake_run(cmd, **_kwargs):
            with open(cmd[4], "w", encoding="utf-8") as fh:
                json.dump({"instance": "main.xbrl",
                           "extractor_version": 5,
                           "error": "load failed", "trees": {}}, fh)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with mock.patch.object(generator.subprocess, "run",
                               side_effect=fake_run) as run:
            with self.assertRaises(RuntimeError):
                generator.extract_tree("D1")
        # 通常キャッシュと再試行用キャッシュで1回ずつ実行する
        self.assertEqual(run.call_count, 2)

    def test_empty_tree_retries_with_fresh_webcache(self):
        # DTS 不完全（分類済みロールのツリーが空）は、壊れた
        # webcache を避けて別キャッシュで再抽出する。空ツリーの
        # まま生成すると諸表のある書類が NO_STATEMENTS になる
        # （2019-07 の143件。完全なタクソノミでは生成できる）。
        workspace = os.path.join(self.tmp, "doc-work")
        generator.configure(workspace, pdf_index={})
        zip_path = os.path.join(workspace, "zips", "D1.zip")
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("XBRL/PublicDoc/main.xbrl", "<xbrl/>")
        out = os.path.join(workspace, "work", "tree-D1.json")
        empty = {"instance": "main.xbrl", "extractor_version": 5,
                 "trees": {"BS:http://x/role/jppfs/rol_BalanceSheet":
                           {"kind": "BS", "rows": []}}}
        good = {"instance": "main.xbrl", "extractor_version": 5,
                "trees": {"BS:http://x/role/jppfs/rol_BalanceSheet":
                          {"kind": "BS", "rows": [
                              {"depth": 0, "local": "Assets",
                               "ns": "http://x/jppfs_cor",
                               "label_ja": "資産", "abstract": False,
                               "numeric": True}]}}}
        caches = []

        def fake_run(cmd, **_kwargs):
            caches.append(cmd[3])
            with open(cmd[4], "w", encoding="utf-8") as fh:
                json.dump(empty if len(caches) == 1 else good, fh)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with mock.patch.object(generator.subprocess, "run",
                               side_effect=fake_run) as run:
            self.assertEqual(generator.extract_tree("D1"), out)
        self.assertEqual(run.call_count, 2)
        self.assertTrue(caches[1].endswith("-retry"), caches)
        self.assertNotEqual(caches[0], caches[1])

    def test_empty_tree_both_caches_is_retryable_failure(self):
        # 再試行でも空ツリーなら例外（台帳 failed で再試行）にし、
        # 空のまま生成へ渡さない
        workspace = os.path.join(self.tmp, "doc-work")
        generator.configure(workspace, pdf_index={})
        zip_path = os.path.join(workspace, "zips", "D1.zip")
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("XBRL/PublicDoc/main.xbrl", "<xbrl/>")

        def fake_run(cmd, **_kwargs):
            with open(cmd[4], "w", encoding="utf-8") as fh:
                json.dump(
                    {"instance": "main.xbrl", "extractor_version": 5,
                     "trees": {"BS:http://x/role/jppfs/rol_BalanceSheet":
                               {"kind": "BS", "rows": []}}}, fh)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with mock.patch.object(generator.subprocess, "run",
                               side_effect=fake_run) as run:
            with self.assertRaises(RuntimeError):
                generator.extract_tree("D1")
        self.assertEqual(run.call_count, 2)

    def test_textblock_amount_grammar_rejects_unreadable_cells(self):
        self.assertEqual(textblock.parse_amount("△1,234"), -1234)
        with self.assertRaises(Exception):
            textblock.parse_amount("約1,234")

    def test_se_share_count_column_is_not_amount_column(self):
        # 「普通株式（株式数・金額）」様式（米国基準SE）: 株式数列を
        # グループ見出しの覆い判定に数えると金額列のラベル
        # 「普通株式」が外れて特定できなくなる。
        html = (
            "<table>"
            "<tr><td rowspan='2'></td><td colspan='2'>普通株式</td>"
            "<td rowspan='2'>累積欠損</td><td rowspan='2'>合計</td></tr>"
            "<tr><td>株式数(千株)</td><td>金額</td></tr>"
            "<tr><td>期首残高</td><td>36,517</td><td>22,647,363</td>"
            "<td>△3,543,280</td><td>19,038,253</td></tr>"
            "<tr><td>当期純損失</td><td>―</td><td>―</td>"
            "<td>△3,952,549</td><td>△3,952,549</td></tr>"
            "<tr><td>期末残高</td><td>37,878</td><td>22,647,363</td>"
            "<td>△7,495,829</td><td>15,085,704</td></tr>"
            "</table>")
        tbl = textblock.etree.fromstring(html)
        parsed = textblock._parse_se_table(tbl, ["(単位：千円)"])
        keys = [c["key"] for c in parsed["components"].values()]
        self.assertEqual(keys, ["普通株式", "累積欠損", "合計"])

    def test_safe_extract_zip_rejects_parent_escape(self):
        zip_path = os.path.join(self.tmp, "bad.zip")
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("../escape.txt", "x")
        with zipfile.ZipFile(zip_path) as zf:
            with self.assertRaises(ValueError):
                safe_extract_zip(zf, os.path.join(self.tmp, "out"))

    def test_safe_extract_zip_duplicate_identical_entry(self):
        zip_path = os.path.join(self.tmp, "dup.zip")
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("a/b.txt", "same")
            zf.writestr("a/b.txt", "same")
        out = os.path.join(self.tmp, "out")
        with zipfile.ZipFile(zip_path) as zf:
            safe_extract_zip(zf, out)
        self.assertEqual(open(os.path.join(out, "a", "b.txt")).read(), "same")

    def test_safe_extract_zip_duplicate_differing_entry_keeps_first(self):
        zip_path = os.path.join(self.tmp, "dup2.zip")
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("a.txt", "one")
            zf.writestr("a.txt", "two")
        out = os.path.join(self.tmp, "out")
        with zipfile.ZipFile(zip_path) as zf:
            safe_extract_zip(zf, out)
        self.assertEqual(open(os.path.join(out, "a.txt")).read(), "one")



class SeTextblockFixTest(unittest.TestCase):
    """SE テキストブロック partial 修正（型 X/S/L/V）の回帰テスト。"""

    def _parsed(self, cols, rows):
        comps = {}
        for j, (key, group) in enumerate(cols, start=1):
            comps[j] = {"key": key, "label_ja": key, "span": None,
                        "col": j, "group_key": group,
                        "group_label": group, "bare": None}
        data = [{"label": label, "key": textblock.label_key(label),
                 "values": {j + 1: v for j, v in enumerate(vals)}}
                for label, vals in rows]
        return {"unit_mult": 1_000_000, "components": comps,
                "data_rows": data, "width": len(cols) + 1}

    def _verify(self, parsed):
        roles = textblock._se_column_roles(parsed)
        return textblock._se_verify_period(
            parsed, roles, parsed["data_rows"])["failures"]

    def test_amount_dash_typo_and_full_width_note_row(self):
        self.assertIsNone(textblock.parse_amount("ー"))
        html = ("<table>"
                "<tr><td></td><td>注記事項</td><td>資本金</td>"
                "<td>利益剰余金</td><td>資本合計（修正再表示）※</td></tr>"
                "<tr><td>期首残高</td><td>1</td><td>10</td><td>5</td>"
                "<td>15</td></tr>"
                "<tr><td>当期利益</td><td></td><td>ー</td><td>3</td>"
                "<td>3</td></tr>"
                "<tr><td>期末残高</td><td></td><td>10</td><td>8</td>"
                "<td>18</td></tr>"
                "<tr><td colspan='5'>「連結財務諸表注記事項」参照</td></tr>"
                "</table>")
        parsed = textblock._parse_se_table(
            textblock.etree.fromstring(html), ["(単位：百万円)"])
        keys = [c["key"] for c in parsed["components"].values()]
        self.assertEqual(keys, ["資本金", "利益剰余金", "資本合計"])
        self.assertEqual(len(parsed["data_rows"]), 3)

    def test_colspan_amount_and_paren_duplicate_columns(self):
        html = ("<table>"
                "<tr><td></td><td>資本金</td><td>利益剰余金</td>"
                "<td>利益剰余金（移行時差額）</td><td>資本合計</td></tr>"
                "<tr><td>期首残高</td><td colspan='2'>10</td><td>5</td>"
                "<td>15</td></tr>"
                "<tr><td>期末残高</td><td colspan='2'>10</td><td>5</td>"
                "<td>15</td></tr></table>")
        # 資本金列の金額セルが2列にまたがる場合は1列に畳み、括弧書き
        # で重複する列は括弧書きを残して区別する
        parsed = textblock._parse_se_table(
            textblock.etree.fromstring(html), ["(単位：百万円)"])
        keys = [c["key"] for c in parsed["components"].values()]
        self.assertEqual(keys, ["資本金", "利益剰余金", "資本合計"])
        # 括弧書きだけが違う列が並ぶ場合は括弧書きを残して区別する
        html = ("<table>"
                "<tr><td></td><td>利益剰余金</td>"
                "<td>利益剰余金（移行時差額）</td><td>資本合計</td></tr>"
                "<tr><td>期首残高</td><td>10</td><td>5</td><td>15</td></tr>"
                "<tr><td>期末残高</td><td>10</td><td>5</td><td>15</td></tr>"
                "</table>")
        parsed = textblock._parse_se_table(
            textblock.etree.fromstring(html), ["(単位：百万円)"])
        keys = [c["key"] for c in parsed["components"].values()]
        self.assertEqual(keys, ["利益剰余金", "利益剰余金（移行時差額）",
                                "資本合計"])

    def test_column_roles_parent_without_total_and_group_kei(self):
        parsed = self._parsed(
            [("資本金", "親会社持分"), ("利益剰余金", "親会社持分"),
             ("在外換算差額", "その他の資本の構成要素"),
             ("確定給付再測定", "その他の資本の構成要素"),
             ("その他の資本の構成要素計", "その他の資本の構成要素"),
             ("親会社の所有者に帰属する持分", None),
             ("非支配持分", None), ("資本合計", None)],
            [("期首残高", [10, 5, 2, 1, 3, 18, 2, 20]),
             ("当期利益", [None, 3, None, None, None, 3, None, 3]),
             ("期末残高", [10, 8, 2, 1, 3, 21, 2, 23])])
        roles = textblock._se_column_roles(parsed)
        self.assertEqual(roles["equity"], 6)
        self.assertEqual(roles["group_totals"], [5])
        self.assertEqual(self._verify(parsed), [])

    def test_column_roles_equity_unprinted_and_member_range(self):
        # 非支配持分の直前がグループ小計なら株主資本合計は未印刷。
        # 小計の構成列はグループ見出しとずれても直前の連続範囲で決まる。
        parsed = self._parsed(
            [("資本金", None), ("新株予約権", "親会社持分"),
             ("在外換算差額", "その他の資本の構成要素"),
             ("その他の資本の構成要素合計", "その他の資本の構成要素"),
             ("非支配持分", None), ("資本合計", None)],
            [("期首残高", [10, 2, 3, 5, 1, 16]),
             ("期末残高", [10, 2, 4, 6, 1, 17])])
        roles = textblock._se_column_roles(parsed)
        self.assertIsNone(roles["equity"])
        self.assertEqual(parsed["components"][4]["members"], [2, 3])
        self.assertEqual(self._verify(parsed), [])

    def test_verify_section_subtotals_fold_and_oci_detail(self):
        parsed = self._parsed(
            [("利益剰余金", None), ("在外換算差額", None),
             ("株主資本合計", None), ("資本合計", None)],
            [("期首残高", [100, 0, 100, 100]),
             ("当期利益", [10, None, 10, 10]),
             ("その他の包括利益合計", [None, 4, 4, 4]),
             ("当期包括利益合計", [10, 4, 14, 14]),
             ("配当金", [-3, None, -3, -3]),
             ("所有者による拠出合計", [-3, None, -3, -3]),
             ("振替", [None, -4, -4, -4]),
             ("子会社持分変動合計", [None, -4, -4, -4]),
             ("所有者との取引額合計", [-3, -4, -7, -7]),
             ("期末残高", [107, 0, 107, 107])])
        self.assertEqual(self._verify(parsed), [])

    def test_verify_detail_row_is_not_folded(self):
        # 明細行の値が直前までの合計と偶然一致しても小計と誤判定しない
        parsed = self._parsed(
            [("利益剰余金", None), ("株主資本合計", None),
             ("資本合計", None)],
            [("期首残高", [100, 100, 100]),
             ("当期利益", [10, 10, 10]),
             ("配当金", [-10, -10, -10]),
             ("期末残高", [100, 100, 100])])
        self.assertEqual(self._verify(parsed), [])

    def test_verify_adjusted_opening_variants(self):
        parsed = self._parsed(
            [("利益剰余金", None), ("株主資本合計", None),
             ("資本合計", None)],
            [("期首残高", [100, 100, 100]),
             ("会計方針の変更の影響", [-5, -5, -5]),
             ("修正再表示後期首残高", [95, 95, 95]),
             ("当期利益", [10, 10, 10]),
             ("期末残高", [105, 105, 105])])
        self.assertEqual(self._verify(parsed), [])

    def _se_element(self, tables):
        html = "<div>" + "".join(
            "<table>" + "".join(
                "<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>"
                for row in table) + "</table>"
            for table in tables) + "</div>"
        return textblock.etree.fromstring(html)

    def test_headerless_second_period_and_header_only_table(self):
        header = [["", "資本金", "利益剰余金", "資本合計"]]
        prior = header + [["2016年1月1日残高", "10", "5", "15"],
                          ["当期利益", "－", "3", "3"],
                          ["2016年12月31日残高", "10", "8", "18"]]
        current = [["2017年1月1日残高", "10", "8", "18"],
                   ["当期利益", "－", "2", "2"],
                   ["2017年12月31日残高", "10", "10", "20"]]
        se = textblock.parse_se(self._se_element([prior, current]),
                                ["(単位：百万円)"])
        self.assertEqual(len(se["periods"]), 2)
        # ヘッダだけの表が分離する様式
        se = textblock.parse_se(
            self._se_element([prior, header, current]),
            ["(単位：百万円)"])
        self.assertEqual(len(se["periods"]), 2)

    def test_table_order_and_label_typo_merge(self):
        def left(year, close):
            return [["", "資本金", "資本剰余金"],
                    [f"{year}年1月1日残高", "10", "0"],
                    ["会計方針の変更", "－", "－"],
                    [f"{year}年12月31日残高", "10", "0"]]

        def right(year, open_, close, typo=False):
            return [["", "利益剰余金", "資本合計"],
                    [f"{year}年1月1日残高", str(open_), str(open_ + 10)],
                    ["会社方針の変更" if typo else "会計方針の変更",
                     "－", "－"],
                    [f"{year}年12月31日残高", str(close),
                     str(close + 10)]]

        # 表順が前期左・当期左・前期右・当期右でも組分けできる
        se = textblock.parse_se(self._se_element(
            [left(2016, 10), left(2017, 10),
             right(2016, 5, 8), right(2017, 8, 10)]),
            ["(単位：百万円)"])
        self.assertEqual(len(se["periods"]), 2)
        # 列分割表の行ラベル表記ゆれは位置対応で結合する
        se = textblock.parse_se(self._se_element(
            [left(2016, 10), right(2016, 5, 8, typo=True)]),
            ["(単位：百万円)"])
        self.assertEqual(len(se["periods"]), 2)

    def test_transposed_equity_row_and_attribution_after_grand(self):
        rows = [
            ["", "注記", "前連結会計年度（自 2016年4月1日 至 2017年3月31日）",
             "当連結会計年度（自 2017年4月1日 至 2018年3月31日）"],
            ["資本金", "", "", ""],
            ["期首残高", "", "10", "10"],
            ["期末残高", "", "10", "10"],
            ["利益剰余金", "", "", ""],
            ["期首残高", "", "5", "8"],
            ["当期利益", "", "3", "2"],
            ["期末残高", "", "8", "10"],
            ["当社の所有者に帰属する持分", "", "18", "20"],
            ["非支配持分", "", "", ""],
            ["期首残高", "", "1", "1"],
            ["配当金", "", "△3", "△3"],
            ["その他の資本の構成要素", "", "3", "3"],
            ["在外換算差額", "", "2", "2"],
            ["確定給付再測定", "", "1", "1"],
            ["期末残高", "", "1", "1"],
            ["資本合計", "", "19", "21"],
            ["当期包括利益の帰属", "", "", ""],
            ["当社の所有者", "", "3", "2"],
            ["当期包括利益合計", "", "3", "2"],
        ]
        unit_table = [["", "", "", "(単位：百万円)"]]
        se = textblock.parse_se(self._se_element([unit_table, rows]), [])
        self.assertTrue(se.get("transposed"))
        self.assertEqual(
            textblock._se_verify_transposed(se)["failures"], [])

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

    def _row(self, local, ns, label, depth=1, abstract=False,
             numeric=True):
        return {"depth": depth, "local": local, "ns": ns,
                "label_ja": label, "abstract": abstract,
                "numeric": numeric}

    def _build(self, trees, notes_trees, segment_trees, silver,
               textblocks=None):
        caches = {
            "tree-D1.json": {
                "instance": "main.xbrl", "extractor_version": 5,
                "linkroles": [], "trees": trees, "se_trees": {},
                "notes_trees": notes_trees,
                "notes_roles_all": list(notes_trees),
                "segment_trees": segment_trees,
                "segment_roles_all": list(segment_trees),
                "facts": [], "textblocks": textblocks or []},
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


    def test_empty_period_form_note_reason_coded(self):
        # 空注記・期間様式注記は空の注記として出さず理由コードで残す
        jpigp = "http://x/taxonomy/jpigp_cor"
        uri = ("http://x/role/jpigp/rol_NotesIntangibleAssets"
               "CondensedQuarterlyConsolidatedFinancialStatementsIFRS")
        notes_trees = {uri: {
            "kind": None, "basis": "consolidated",
            "topic": "IntangibleAssets",
            "heading_element": "jpigp_cor:IntangibleAssetsHeading",
            "heading_label_ja": "無形資産", "definition": None,
            "rows": [self._row("IntangibleAssetsLineItems", jpigp, "",
                               depth=0, abstract=True),
                     self._row("IntangibleAssets", jpigp, "無形資産")]}}
        doc, _stats, _status, reasons = self._build(
            {}, notes_trees, {}, [])
        self.assertEqual(doc["notes"], [])
        self.assertTrue(any(r.startswith("NOTES_ROLE_UNSUPPORTED:")
                            for r in reasons), reasons)

    def test_text_type_extension_note_is_not_notes_empty(self):
        # TextBlock 接尾辞の無い拡張テキスト要素（誤記 TextBlok を
        # 含む）だけの注記ロールは本文テキストの範囲であり、
        # 数値行の空注記として partial にしない。数値行があるのに
        # 値が結合できない注記は従来どおり NOTES_EMPTY で残す
        jpcrp = "http://x/taxonomy/jpcrp_cor"
        ext = "http://x/taxonomy/jpcrp030000-asr_E00001-000"
        uri = "http://x/role/jpcrp/rol_NotesBalanceSheet"
        rows = [self._row("NotesBalanceSheetLineItems", jpcrp, "",
                          depth=0, abstract=True, numeric=False),
                self._row("NotesRegardingGuaranteeObligationsTextBlock",
                          jpcrp, "保証債務", numeric=False),
                self._row("NotesRegardingFinancialCovenantClauses",
                          ext, "財務制限条項", numeric=False),
                self._row("NotesRegardingResearchTextBlok",
                          ext, "研究開発", numeric=False)]
        notes_trees = {uri: {"kind": "BS", "basis": "non_consolidated",
                             "definition": None, "rows": rows}}
        doc, _stats, _status, reasons = self._build(
            {}, notes_trees, {}, [])
        self.assertFalse(any(r.startswith("NOTES_EMPTY")
                             for r in reasons), reasons)
        rows.append(self._row("GuaranteeObligations", jpcrp, "保証債務額"))
        doc, _stats, _status, reasons = self._build(
            {}, notes_trees, {}, [])
        self.assertTrue(any(r.startswith("NOTES_EMPTY")
                            for r in reasons), reasons)

    def test_notes_empty_nil_only_is_source_side(self):
        # 数値行の事実が原典で nil と明示され Silver に値が無い
        # 注記は、源泉に値が無い形であり NOTES_EMPTY にしない。
        # Silver に値があるのに結合できない場合は従来どおり残す
        jpcrp = "http://x/taxonomy/jpcrp_cor"
        jppfs = ("http://disclosure.edinet-fsa.go.jp/taxonomy/"
                 "jppfs/2025-11-01/jppfs_cor")
        uri = "http://x/role/jpcrp/rol_NotesBalanceSheet"
        rows = [self._row("NotesBalanceSheetLineItems", jpcrp, "",
                          depth=0, abstract=True, numeric=False),
                self._row("NotesRegardingGuaranteeTextBlock",
                          jpcrp, "保証債務", numeric=False),
                self._row("GuaranteeObligations", jppfs, "保証債務額")]
        notes_trees = {uri: {"kind": "BS", "basis": "non_consolidated",
                             "definition": None, "rows": rows}}
        zip_path = os.path.join(self.workspace, "zips", "D1.zip")
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr(
                "XBRL/PublicDoc/main.xbrl",
                '<xbrl xmlns:jppfs_cor="http://disclosure.edinet-fsa'
                '.go.jp/taxonomy/jppfs/2025-11-01/jppfs_cor"'
                ' xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
                '<jppfs_cor:GuaranteeObligations xsi:nil="true"'
                ' contextRef="c1" unitRef="JPY"/></xbrl>')
        doc, _stats, _status, reasons = self._build(
            {}, notes_trees, {}, [])
        self.assertFalse(any(r.startswith("NOTES_EMPTY")
                             for r in reasons), reasons)
        silver = [self._fact("jppfs_cor:GuaranteeObligations",
                             "2020-03-31", "2020-03-31", 10.0)]
        doc, _stats, _status, reasons = self._build(
            {}, notes_trees, {}, silver)
        self.assertTrue(any(r.startswith("NOTES_EMPTY")
                            for r in reasons), reasons)
        # 同一要素が値つきでも現れる場合は nil のみと扱わない
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr(
                "XBRL/PublicDoc/main.xbrl",
                '<xbrl xmlns:jppfs_cor="http://disclosure.edinet-fsa'
                '.go.jp/taxonomy/jppfs/2025-11-01/jppfs_cor"'
                ' xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
                '<jppfs_cor:GuaranteeObligations xsi:nil="true"'
                ' contextRef="c1" unitRef="JPY"/>'
                '<jppfs_cor:GuaranteeObligations contextRef="c2"'
                ' unitRef="JPY">10</jppfs_cor:GuaranteeObligations>'
                '</xbrl>')
        doc, _stats, _status, reasons = self._build(
            {}, notes_trees, {}, [])
        self.assertTrue(any(r.startswith("NOTES_EMPTY")
                            for r in reasons), reasons)

    def test_notesblock_zip_missing_reason_coded(self):
        # 注記ブロック要素があるのに zip が無い場合は無音にしない
        os.remove(os.path.join(self.workspace, "zips", "D1.zip"))
        doc, _stats, _status, reasons = self._build(
            {}, {}, {}, [],
            textblocks=["NotesToConsolidatedFinancialStatements"
                        "IFRSTextBlock"])
        self.assertIn("NOTES_TEXTBLOCK_ZIP_MISSING", reasons)

    def test_notesblock_suppression_reason_coded(self):
        # タグ付け注記がある場合の抑制は理由コードで残し、抑制した
        # 側の失敗理由は持ち込まない
        jppfs = "http://disclosure.edinet-fsa.go.jp/taxonomy/jppfs/2025-11-01/jppfs_cor"
        jpigp = "http://disclosure.edinet-fsa.go.jp/taxonomy/jpigp/2025-11-01/jpigp_cor"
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
        silver = [
            self._fact("jppfs_cor:Assets", "2026-03-31", "2026-03-31",
                       100.0),
            self._fact("jppfs_cor:OperatingIncome", "2025-04-01",
                       "2026-03-31", 50.0),
            self._fact("jpigp_cor:IntangibleAssets", "2025-04-01",
                       "2026-03-31", 30.0),
        ]
        nb = {"notes": [{"basis": "consolidated", "sections": [
                  {"tables": [{"columns": [], "rows": []}]}]}],
              "segments": [], "single_segment": False,
              "problems": ["NOTES_TEXTBLOCK_TABLE_FAILED:1/1:stack_check"],
              "segment_filled": {}, "notes_filled": 3,
              "verification": {}}
        with mock.patch.object(generator.notesblock_parse,
                               "parse_notes_zip", return_value=nb):
            doc, _stats, _status, reasons = self._build(
                trees, notes_trees, {}, silver,
                textblocks=["NotesToConsolidatedFinancialStatements"
                            "IFRSTextBlock"])
        self.assertIn("NOTES_TEXTBLOCK_SUPPRESSED:tagged_notes_exist",
                      reasons)
        self.assertFalse(any("TABLE_FAILED" in r for r in reasons),
                         reasons)
        self.assertEqual(len(doc["notes"]), 1)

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

    def test_cf_identity_label_variants_and_adjustment_rows(self):
        # 末尾括弧つき純増減、税引前小計、振替調整行（純増減の前と
        # 純増減・期首の間）の同定。恒等式は完全一致する形。
        rows = self._rows([
            ("営業活動から生じたキャッシュ・フロー", 130),
            ("法人所得税の支払額", -30),
            ("営業活動によるキャッシュ・フロー", 100),
            ("投資活動によるキャッシュ・フロー", -40),
            ("財務活動によるキャッシュ・フロー", -20),
            ("売却目的で保有する資産への振替に伴う"
             "現金及び現金同等物の増減額", -5),
            ("現金及び現金同等物の増加額（△は減少）", 35),
            ("新規連結に伴う現金及び現金同等物の増加額", 3),
            ("現金及び現金同等物の期首残高", 100),
            ("現金及び現金同等物の期末残高", 138)])
        kv = textblock.cf_key_values(rows)
        self.assertEqual(kv["op"]["current"], 100)
        self.assertEqual(kv["net"]["current"], 35)
        checks, missing = textblock.cf_identity_checks(rows)
        self.assertEqual(missing, [])
        self.assertTrue(all(c["within"] for c in checks), checks)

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
                "instance": "main.xbrl", "extractor_version": 5,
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



    def test_se_crosscheck_selects_summary_element_and_column(self):
        # 移行書類: 前期に旧基準（米国基準）の要約事実が残っても、
        # 当期と一致する IFRS 要素で両期間を照合する。資本合計の値が
        # 親会社持分要素にタグ付けされた書類では対応列を資本合計とする。
        rows = [
            ["（単位：百万円）", "", "", "", ""],
            ["", "資本金", "利益剰余金", "非支配持分", "資本合計"],
            ["2023年4月1日残高", "10", "5", "1", "16"],
            ["当期利益", "－", "3", "0", "3"],
            ["2024年3月31日残高", "10", "8", "1", "19"],
            ["当期利益", "－", "2", "0", "2"],
            ["2025年3月31日残高", "10", "10", "1", "21"],
        ]
        table = "".join(
            "<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>"
            for row in rows)
        html = ("<html><body>"
                '<ix:nonNumeric name="jpcrp_cor:ConsolidatedStatementOf'
                'ChangesInEquityIFRSTextBlock"><table>' + table +
                "</table></ix:nonNumeric></body></html>")
        meta = {"periodStart": "2024-04-01", "periodEnd": "2025-03-31"}
        silver = [
            self._fact("jpcrp_cor:EquityIncludingPortionAttributableTo"
                       "NonControllingInterestUSGAAP"
                       "SummaryOfBusinessResults",
                       "2024-03-31", "2024-03-31", 25_000_000.0),
            self._fact("jpcrp_cor:TotalEquityIFRS"
                       "SummaryOfBusinessResults",
                       "2024-03-31", "2024-03-31", 19_000_000.0),
            self._fact("jpcrp_cor:TotalEquityIFRS"
                       "SummaryOfBusinessResults",
                       "2025-03-31", "2025-03-31", 21_000_000.0)]
        _stmts, report = textblock.generate_textblock_statements(
            self._zip(html, "se-x1.zip"), silver, meta)
        self.assertEqual(report["SE"]["status"], "ok", report)
        silver = [
            self._fact("jpcrp_cor:EquityAttributableToOwnersOfParent"
                       "IFRSSummaryOfBusinessResults",
                       "2024-03-31", "2024-03-31", 19_000_000.0),
            self._fact("jpcrp_cor:EquityAttributableToOwnersOfParent"
                       "IFRSSummaryOfBusinessResults",
                       "2025-03-31", "2025-03-31", 21_000_000.0)]
        _stmts, report = textblock.generate_textblock_statements(
            self._zip(html, "se-x2.zip"), silver, meta)
        self.assertEqual(report["SE"]["status"], "ok", report)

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

    def _run_month_upload(self, api, download_side_effect=None):
        with mock.patch.object(campaign.generator, "build",
                               side_effect=self._fake_build), \
                mock.patch.object(
                    campaign, "_download_or_none",
                    side_effect=download_side_effect
                    or (lambda *a, **kw: None)):
            return campaign.run_month(
                "2026-11", stage=1, work_dir=self.work, out_dir=self.out,
                manifest_file=self.manifest, silver_file=self.silver,
                zip_dir=self.zip_dir, workers=1, fetch_ledger=False,
                pdf_index={}, upload=True, checkpoint_docs=100, api=api)

    def test_publish_is_one_commit_for_checkpoint(self):
        api = mock.Mock()
        api.get_paths_info.return_value = []
        self._run_month_upload(api)
        self.assertEqual(api.create_commit.call_count, 1)
        operations = api.create_commit.call_args.kwargs["operations"]
        paths = [op.path_in_repo for op in operations]
        # 書類 JSON は個別配置でなく月次包み＋索引、台帳・summary は
        # 同じコミット
        self.assertNotIn("statements/doc/2026-11/OKDOC.json", paths)
        self.assertNotIn("statements/doc/2026-11/PARTDOC.json", paths)
        self.assertIn("packs/statements-doc/2026/11/month.tar", paths)
        self.assertIn("packs/index/statements-doc-2026-11.jsonl", paths)
        self.assertIn("statements/ledger/month=2026-11.jsonl", paths)
        self.assertIn("statements/ledger/month=2026-11.summary.json",
                      paths)
        by_path = {op.path_in_repo: op.path_or_fileobj
                   for op in operations}
        with open(by_path["packs/statements-doc/2026/11/month.tar"],
                  "rb") as fh:
            blob = fh.read()
        with open(by_path["packs/index/statements-doc-2026-11.jsonl"],
                  "rb") as fh:
            rows = pack.parse_index(fh.read())
        self.assertTrue(pack.verify_pack(blob, rows))
        self.assertEqual(
            {r["path"] for r in rows},
            {"statements/doc/2026-11/OKDOC.json",
             "statements/doc/2026-11/PARTDOC.json"})

    def test_checkpoint_carries_existing_pack_members(self):
        old = {"statements/doc/2026-11/OLDDOC.json": b'{"doc_id":"OLD"}'}
        blob, rows = pack.build_pack(
            old, "packs/statements-doc/2026/11/month.tar")
        pack_local = os.path.join(self.tmp, "existing.tar")
        index_local = os.path.join(self.tmp, "existing.jsonl")
        with open(pack_local, "wb") as fh:
            fh.write(blob)
        with open(index_local, "wb") as fh:
            fh.write(pack.index_bytes(rows))
        api = mock.Mock()
        api.get_paths_info.return_value = [
            SimpleNamespace(path="packs/statements-doc/2026/11/month.tar"),
            SimpleNamespace(
                path="packs/index/statements-doc-2026-11.jsonl")]

        def download(repo_id, filename, local_dir, revision=None):
            if filename.endswith("month.tar"):
                return pack_local
            if filename.startswith("packs/index/"):
                return index_local
            return None
        self._run_month_upload(api, download_side_effect=download)
        operations = api.create_commit.call_args.kwargs["operations"]
        by_path = {op.path_in_repo: op.path_or_fileobj
                   for op in operations}
        with open(by_path["packs/statements-doc/2026/11/month.tar"],
                  "rb") as fh:
            members = pack.read_pack(fh.read())
        self.assertEqual(
            members["statements/doc/2026-11/OLDDOC.json"],
            b'{"doc_id":"OLD"}')
        self.assertIn("statements/doc/2026-11/OKDOC.json", members)
        with open(by_path["packs/index/statements-doc-2026-11.jsonl"],
                  "rb") as fh:
            index_rows = pack.parse_index(fh.read())
        self.assertEqual({r["path"] for r in index_rows}, set(members))

    def test_checkpoint_existing_pack_undownloadable_stops(self):
        api = mock.Mock()
        api.get_paths_info.return_value = [
            SimpleNamespace(path="packs/statements-doc/2026/11/month.tar")]
        with self.assertRaises(RuntimeError):
            self._run_month_upload(api)
        api.create_commit.assert_not_called()

    def test_tar_acquisition_extracts_only_wanted_zip(self):
        tar_path = os.path.join(self.tmp, "day.tar")
        with tarfile.open(tar_path, "w") as tf:
            for doc_id in ("OKDOC", "OTHER"):
                data = f"zip-{doc_id}".encode()
                info = tarfile.TarInfo(f"zip/{doc_id}.zip")
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
        row = campaign.build_manifest([_index_row("OKDOC")])[0]
        repo = InMemoryPackRepository()
        store = HfPackStore(
            campaign.V2_REPO, work_dir=self.work, storage=repo)
        v1_calls = []

        def fake_download(repo_id, filename, local_dir, revision=None):
            v1_calls.append((repo_id, filename, revision))
            return tar_path

        with mock.patch.object(campaign, "_download_or_none",
                               side_effect=fake_download):
            acquired = campaign.acquire_zips([row], self.work, store=store)
        path, source = acquired["OKDOC"]
        self.assertEqual(source, "v1_tar")
        self.assertEqual(
            v1_calls,
            [(campaign.V1_REPO, "raw/edinet/2026/11/16.tar",
              campaign.V1_REVISION)])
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
        repo = InMemoryPackRepository()
        repo.download_errors["raw/edinet/2026/11/16/zip/D1.zip"] = \
            RuntimeError("boom")
        store = HfPackStore(
            campaign.V2_REPO, work_dir=self.tmp, storage=repo)
        path, reason = campaign._acquire_direct(row, self.tmp, store=store)
        self.assertIsNone(path)
        self.assertTrue(reason.startswith("E_ZIP_ACQUIRE:RuntimeError"))
        # tar が壊れていても理由コードで隔離される。
        tar_path = os.path.join(self.tmp, "broken.tar")
        with open(tar_path, "wb") as fh:
            fh.write(b"not a tar")
        with mock.patch.object(campaign, "_download_or_none",
                               return_value=tar_path):
            acquired = campaign._acquire_tar_group(
                [row], "raw/edinet/2026/11/16.tar", self.tmp)
        self.assertEqual(acquired["D1"],
                         (None, "E_ZIP_MISSING:v1_tar+v2_raw"))
        # v2 raw (一次情報) があれば tar より優先される。
        raw_repo = InMemoryPackRepository(
            {"raw/edinet/2026/11/16/zip/D1.zip": b"PK unpacked"})
        raw_store = HfPackStore(
            campaign.V2_REPO, work_dir=self.tmp, storage=raw_repo)
        acquired = campaign.acquire_zips([row], self.tmp, store=raw_store)
        path, source = acquired["D1"]
        self.assertEqual(source, "v2_raw")
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), b"PK unpacked")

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
        # manifest / run / aggregate シャード / aggregate 索引 /
        # daily の5ジョブすべてが対象。
        self.assertEqual(
            workflow.count("            work/statements/failure.txt"), 5)
        self.assertEqual(workflow.count("-stderr"), 10)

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
        # 結果印字の BrokenPipeError でジョブが落ちる。全ジョブの
        # tee ステップで先に作ること。manifest の索引取得ステップ分と
        # 合わせて6か所。
        path = os.path.join(os.path.dirname(__file__), "..", ".github",
                            "workflows", "statements_campaign.yml")
        with open(path, encoding="utf-8") as fh:
            workflow = fh.read()
        self.assertEqual(workflow.count("mkdir -p work"), 6)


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
        # aggregate は16シャード並行・間隔600秒で予算内。
        self.assertIn("max-parallel: 16", workflow)
        self.assertIn("--publish-min-interval-sec 600", workflow)
        self.assertIn("--publish-chunk 500", workflow)
        self.assertEqual(campaign.AGGREGATE_SHARDS, 16)
        self.assertEqual(
            campaign.DEFAULT_AGGREGATE_SHARD_MIN_INTERVAL_SEC, 600)
        self.assertLessEqual(
            campaign.AGGREGATE_SHARDS * 3600
            / campaign.DEFAULT_AGGREGATE_SHARD_MIN_INTERVAL_SEC,
            campaign.COMMIT_BUDGET_PER_HOUR)
        # 小さいジョブの回転（約10分・1コミット）でも予算内。
        self.assertLessEqual(8 * 6, campaign.COMMIT_BUDGET_PER_HOUR)



class PackDualReadTest(unittest.TestCase):
    """個別ファイルが無い分を包み索引から補う二重読み (HfPackStore 境界)。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _seed_pack(self, repo, kind, period, members, *, revision=None):
        pack_path = pack.pack_path(kind, period)
        index_path = pack.index_path(kind, period[:7])
        blob, rows = pack.build_pack(members, pack_path)
        repo.set_file(pack_path, blob, revision=revision)
        repo.set_file(index_path, pack.index_bytes(rows), revision=revision)
        return pack_path, index_path

    def test_fill_missing_docs_from_pack(self):
        doc_path = "statements/doc/2026-11/OKDOC.json"
        body = b'{"doc_id":"OKDOC"}'
        rev = "rev-fixed-1"
        repo = InMemoryPackRepository()
        _pack_path, idx_path = self._seed_pack(
            repo, "statements-doc", "2026-11", {doc_path: body},
            revision=rev)
        store = HfPackStore(
            campaign.V2_REPO, work_dir=self.tmp, revision=rev, storage=repo)
        root = os.path.join(self.tmp, "aggregate-input")
        remaining = campaign._fill_missing_docs(
            [doc_path, "statements/doc/2026-11/NONE.json"],
            root, self.tmp, revision=rev, store=store)
        self.assertEqual(remaining, ["statements/doc/2026-11/NONE.json"])
        with open(os.path.join(root, doc_path), "rb") as fh:
            self.assertEqual(fh.read(), body)
        # prefer_unpacked=False のため個別ファイルは取得し直さず索引だけ1回引く。
        self.assertEqual(repo.download_calls, [(idx_path, rev, False)])
        self.assertTrue(
            all(r == rev for _p, _o, _s, r in repo.range_calls))

    def test_fill_missing_docs_checksum_mismatch_fails_closed(self):
        doc_path = "statements/doc/2026-11/BAD.json"
        repo = InMemoryPackRepository()
        self._seed_pack(
            repo, "statements-doc", "2026-11", {doc_path: b'{"ok":true}'})
        repo.range_override = lambda _p, _o, _s, body: b"X" + body[1:]
        store = HfPackStore(
            campaign.V2_REPO, work_dir=self.tmp, storage=repo)
        root = os.path.join(self.tmp, "aggregate-input")
        with self.assertRaises(ValueError):
            campaign._fill_missing_docs(
                [doc_path], root, self.tmp, store=store)
        self.assertFalse(os.path.exists(os.path.join(root, doc_path)))

    def test_acquire_direct_falls_back_to_raw_pack(self):
        row = campaign.build_manifest([_index_row("D1")])[0]
        zip_path = "raw/edinet/2026/11/16/zip/D1.zip"
        repo = InMemoryPackRepository()
        self._seed_pack(
            repo, "raw", "2026-11-16", {zip_path: b"PK packed"})
        store = HfPackStore(
            campaign.V2_REPO, work_dir=self.tmp, storage=repo)
        path, source = campaign._acquire_direct(row, self.tmp, store=store)
        self.assertEqual(source, "v2_raw_pack")
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), b"PK packed")

    def test_acquire_direct_prefers_unpacked_over_pack(self):
        row = campaign.build_manifest([_index_row("D1")])[0]
        zip_path = "raw/edinet/2026/11/16/zip/D1.zip"
        repo = InMemoryPackRepository({zip_path: b"PK unpacked"})
        self._seed_pack(
            repo, "raw", "2026-11-16", {zip_path: b"PK packed"})
        store = HfPackStore(
            campaign.V2_REPO, work_dir=self.tmp, storage=repo)
        path, source = campaign._acquire_direct(row, self.tmp, store=store)
        self.assertEqual(source, "v2_raw")
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), b"PK unpacked")
        self.assertEqual(repo.range_calls, [])

    def test_acquire_zips_three_stage_fallback_order(self):
        rows = campaign.build_manifest([
            _index_row("U1"),
            _index_row("P1"),
            _index_row("T1"),
            _index_row("M1"),
        ])
        repo = InMemoryPackRepository(
            {"raw/edinet/2026/11/16/zip/U1.zip": b"from-unpacked"})
        _pack_path, idx_path = self._seed_pack(
            repo, "raw", "2026-11-16",
            {"raw/edinet/2026/11/16/zip/P1.zip": b"from-pack"})
        store = HfPackStore(
            campaign.V2_REPO, work_dir=self.tmp, storage=repo)
        tar_path = os.path.join(self.tmp, "day.tar")
        with tarfile.open(tar_path, "w") as tf:
            data = b"from-v1-tar"
            info = tarfile.TarInfo("zip/T1.zip")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        v1_calls = []

        def fake_download(repo_id, filename, local_dir, revision=None):
            v1_calls.append((repo_id, filename, revision))
            return tar_path

        with mock.patch.object(campaign, "_download_or_none",
                               side_effect=fake_download):
            acquired = campaign.acquire_zips(rows, self.tmp, store=store)

        self.assertEqual(acquired["U1"][1], "v2_raw")
        self.assertEqual(acquired["P1"][1], "v2_raw_pack")
        self.assertEqual(acquired["T1"][1], "v1_tar")
        self.assertEqual(acquired["M1"], (None, "E_ZIP_MISSING:v1_tar+v2_raw"))
        for doc_id, expected in (
                ("U1", b"from-unpacked"),
                ("P1", b"from-pack"),
                ("T1", b"from-v1-tar")):
            with open(acquired[doc_id][0], "rb") as fh:
                self.assertEqual(fh.read(), expected)
        self.assertEqual(
            v1_calls,
            [(campaign.V1_REPO, "raw/edinet/2026/11/16.tar",
              campaign.V1_REVISION)])
        idx_downloads = [
            p for p, _rev, _force in repo.download_calls if p == idx_path]
        self.assertEqual(len(idx_downloads), 1)

    def test_rebuild_companies_falls_back_to_pack_and_reuses_index(self):
        manifest = campaign.build_manifest([
            _index_row("D1", edinet_code="E00001"),
            _index_row("D2", edinet_code="E00001"),
        ])
        doc1 = AggregateTest()._doc("D1")
        doc2 = AggregateTest()._doc("D2")
        raw1 = json.dumps(doc1, ensure_ascii=False).encode("utf-8")
        raw2 = json.dumps(doc2, ensure_ascii=False).encode("utf-8")
        repo = InMemoryPackRepository()
        _pack_path, idx_path = self._seed_pack(
            repo, "statements-doc", "2026-11",
            {
                "statements/doc/2026-11/D1.json": raw1,
                "statements/doc/2026-11/D2.json": raw2,
            })
        store = HfPackStore(
            campaign.V2_REPO, work_dir=self.tmp, storage=repo)
        entries = [
            {"doc_id": "D1", "status": "ok",
             "sha256": hashlib.sha256(raw1).hexdigest(),
             "processed_at": "2026-11-17T00:00:00+00:00"},
            {"doc_id": "D2", "status": "ok",
             "sha256": hashlib.sha256(raw2).hexdigest(),
             "processed_at": "2026-11-17T00:00:00+00:00"},
        ]
        with mock.patch.object(campaign, "_download_ledger_entries",
                               return_value=entries):
            files, companies = campaign._rebuild_companies(
                {"E00001"}, manifest, self.tmp,
                os.path.join(self.tmp, "out"), store=store)
        self.assertEqual(len(files), 1)
        self.assertEqual(
            [d["doc_id"] for d in companies["E00001"]["documents"]],
            ["D1", "D2"])
        idx_downloads = [
            p for p, _rev, _force in repo.download_calls if p == idx_path]
        self.assertEqual(len(idx_downloads), 1)

    def test_rebuild_companies_missing_raises_file_not_found(self):
        manifest = campaign.build_manifest([_index_row("MISS")])
        repo = InMemoryPackRepository()
        store = HfPackStore(
            campaign.V2_REPO, work_dir=self.tmp, storage=repo)
        entries = [{"doc_id": "MISS", "status": "ok",
                    "processed_at": "2026-11-17T00:00:00+00:00"}]
        with mock.patch.object(campaign, "_download_ledger_entries",
                               return_value=entries):
            with self.assertRaises(FileNotFoundError):
                campaign._rebuild_companies(
                    {"E00001"}, manifest, self.tmp,
                    os.path.join(self.tmp, "out"), store=store)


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


class ShardAggregateTest(unittest.TestCase):
    """シャード集約の和集合が従来の全社集約と一致すること。

    書類 JSON 側のコードで最終会社キーが別シャードになる書類
    （foreign）を含め、索引統合で会社が完成することも確かめる。
    """

    def _build_input(self, tmp):
        input_dir = os.path.join(tmp, "in")
        # foreign 書類のマニフェスト会社キーと最終会社キーが
        # 4シャードで別になる提出者コードを選ぶ。
        foreign_edinet = next(
            f"E{i:05d}" for i in range(100, 1000)
            if campaign._aggregate_shard(f"E{i:05d}", 4)
            != campaign._aggregate_shard("G99999", 4))
        specs = [
            # doc_id, manifest上書き, doc上書き, status
            ("DOC1", {}, {}, "ok"),
            ("DOC2", {"period_start": "2024-04-01",
                      "period_end": "2025-03-31"}, {}, "ok"),
            ("DOC3", {"edinet_code": "E00002"},
             {"edinet_code": "E00002"}, "ok"),
            ("DOC4", {"edinet_code": "E00002"},
             {"edinet_code": "E00002"}, "partial"),
            ("FUND1", {"edinet_code": "E00009", "fund_code": "G00001",
                       "ordinance_code": "030"},
             {"edinet_code": "E00009", "fund_code": "G00001"}, "ok"),
            # マニフェストに fund_code が無く、書類側で最終キーが
            # G99999 になる foreign 書類。
            ("FOREIGN1", {"edinet_code": foreign_edinet},
             {"edinet_code": foreign_edinet, "fund_code": "G99999"},
             "ok"),
            ("FOREIGN2", {"edinet_code": foreign_edinet,
                          "fund_code": "G99999", "ordinance_code": "030"},
             {"edinet_code": foreign_edinet, "fund_code": "G99999"},
             "ok"),
        ]
        manifest = campaign.build_manifest(
            [_index_row(doc_id, **over) for doc_id, over, _d, _s in specs])
        campaign.write_jsonl(os.path.join(input_dir, "manifest.jsonl"),
                             manifest)
        entries = []
        for doc_id, _over, doc_over, status in specs:
            doc = AggregateTest()._doc(doc_id, status)
            doc.update(doc_over)
            path = os.path.join(input_dir, "doc", "2026-11",
                                f"{doc_id}.json")
            campaign.write_json(path, doc)
            with open(path, "rb") as fh:
                sha = hashlib.sha256(fh.read()).hexdigest()
            entries.append({"doc_id": doc_id, "status": status,
                            "reasons": [], "sha256": sha,
                            "processed_at": "2026-12-12T00:00:00+00:00"})
        entries.append({"doc_id": "ORPHAN", "status": "ok", "reasons": [],
                        "sha256": "0" * 64,
                        "processed_at": "2026-12-12T00:00:00+00:00"})
        campaign.write_jsonl(
            os.path.join(input_dir, "ledger", "month=2026-11.jsonl"),
            entries)
        return input_dir

    def _company_files(self, out_dir):
        found = {}
        for root, _dirs, names in os.walk(os.path.join(out_dir, "company")):
            for name in names:
                path = os.path.join(root, name)
                with open(path, "rb") as fh:
                    found[os.path.relpath(path, out_dir)] = fh.read()
        return found

    def test_shards_union_equals_full_aggregate(self):
        for include_partial in (False, True):
            with self.subTest(include_partial=include_partial):
                tmp = tempfile.mkdtemp()
                self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
                input_dir = self._build_input(tmp)
                full_out = os.path.join(tmp, "full")
                campaign.run_aggregate(
                    work_dir=os.path.join(tmp, "work-full"),
                    input_dir=input_dir, out_dir=full_out,
                    include_partial=include_partial)
                fragment_dir = os.path.join(tmp, "fragments")
                shard_out = os.path.join(tmp, "shard-out")
                foreign_total = 0
                for shard in range(4):
                    result = campaign.run_aggregate(
                        work_dir=os.path.join(tmp, f"work-{shard}"),
                        input_dir=input_dir, out_dir=shard_out,
                        include_partial=include_partial,
                        shard=shard, shards=4)
                    foreign_total += result["foreign_documents"]
                    nested = os.path.join(fragment_dir, f"shard{shard}")
                    os.makedirs(nested, exist_ok=True)
                    shutil.copy(result["fragment_path"], nested)
                self.assertEqual(foreign_total, 1)
                merged = campaign.run_aggregate_index(
                    fragment_dir, work_dir=os.path.join(tmp, "work-index"),
                    input_dir=input_dir, out_dir=shard_out)
                with open(os.path.join(full_out, "index.json"),
                          encoding="utf-8") as fh:
                    full_index = json.load(fh)
                with open(os.path.join(shard_out, "index.json"),
                          encoding="utf-8") as fh:
                    shard_index = json.load(fh)
                self.assertEqual(shard_index, full_index)
                self.assertEqual(self._company_files(shard_out),
                                 self._company_files(full_out))
                self.assertEqual(merged["companies"],
                                 len(full_index["companies"]))
                self.assertEqual(full_index["orphan_excluded"], 1)
                self.assertEqual(
                    full_index["generated_at"],
                    "2026-12-12T00:00:00+00:00")

    def test_aggregate_is_deterministic(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        input_dir = self._build_input(tmp)
        outputs = []
        for name in ("one", "two"):
            out_dir = os.path.join(tmp, name)
            campaign.run_aggregate(
                work_dir=os.path.join(tmp, f"work-{name}"),
                input_dir=input_dir, out_dir=out_dir)
            outputs.append(self._company_files(out_dir))
        self.assertEqual(outputs[0], outputs[1])

    def test_resume_skips_already_published_files(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        input_dir = self._build_input(tmp)
        first_out = os.path.join(tmp, "first")
        campaign.run_aggregate(
            work_dir=os.path.join(tmp, "work-first"),
            input_dir=input_dir, out_dir=first_out)

        def blob_id(payload):
            header = b"blob " + str(len(payload)).encode() + b"\0"
            return hashlib.sha1(header + payload).hexdigest()

        remote = {}
        for rel, payload in self._company_files(first_out).items():
            remote["statements/" + rel.replace(os.sep, "/")] = payload
        with open(os.path.join(first_out, "index.json"), "rb") as fh:
            remote[campaign.INDEX_PATH] = fh.read()

        class FakeApi:
            def __init__(self):
                self.commits = []

            def list_repo_tree(self, repo_id, path_in_repo=None,
                               repo_type=None, recursive=False,
                               revision=None):
                return [SimpleNamespace(path=path,
                                        blob_id=blob_id(payload),
                                        lfs=None)
                        for path, payload in remote.items()
                        if path.startswith("statements/company/")]

            def get_paths_info(self, repo_id, paths, repo_type=None,
                               revision=None):
                return [SimpleNamespace(path=path,
                                        blob_id=blob_id(remote[path]),
                                        lfs=None) for path in paths]

            def create_commit(self, **kwargs):
                self.commits.append(kwargs)
                return SimpleNamespace(commit_url="https://example.invalid")

        api = FakeApi()
        result = campaign.run_aggregate(
            work_dir=os.path.join(tmp, "work-resume"),
            input_dir=input_dir, out_dir=os.path.join(tmp, "resume"),
            upload=True, publish_min_interval_sec=0, api=api)
        self.assertEqual(result["changed_companies"], 0)
        self.assertFalse(result["index_changed"])
        self.assertEqual(api.commits, [])

    def test_shard_downloads_only_its_documents_at_pinned_revision(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        input_dir = self._build_input(tmp)
        fixture = {}
        for root, _dirs, names in os.walk(input_dir):
            for name in names:
                path = os.path.join(root, name)
                rel = os.path.join("statements", os.path.relpath(path, input_dir))
                with open(path, "rb") as fh:
                    fixture[rel.replace(os.sep, "/")] = fh.read()
        downloaded = []

        def fake_download(repo_id, filename, repo_type=None,
                          revision=None, local_dir=None):
            downloaded.append((filename, revision))
            local = os.path.join(local_dir, filename)
            os.makedirs(os.path.dirname(local), exist_ok=True)
            with open(local, "wb") as fh:
                fh.write(fixture[filename])
            return local

        api = mock.Mock()
        api.repo_info.return_value = SimpleNamespace(sha="a" * 40)
        api.list_repo_tree.return_value = [SimpleNamespace(
            path="statements/ledger/month=2026-11.jsonl")]
        shard = campaign._aggregate_shard("E00001", 4)
        with mock.patch.object(campaign, "hf_hub_download",
                               side_effect=fake_download):
            result = campaign.run_aggregate(
                work_dir=os.path.join(tmp, "work"), out_dir=os.path.join(
                    tmp, "out"), shard=shard, shards=4, api=api)
        self.assertEqual(result["revision"], "a" * 40)
        self.assertTrue(all(revision == "a" * 40
                            for _path, revision in downloaded))
        doc_paths = sorted(path for path, _rev in downloaded
                           if "/doc/" in path)
        rows, entries = campaign._load_manifest_ledger(input_dir)
        targets, _orphan = campaign._aggregate_targets(
            rows, entries, shard=shard, shards=4)
        self.assertEqual(doc_paths, sorted(
            f"statements/doc/2026-11/{doc_id}.json"
            for doc_id in targets))
        self.assertIn("statements/doc/2026-11/DOC1.json", doc_paths)
        self.assertLess(len(doc_paths), 7)
        self.assertTrue(os.path.exists(result["fragment_path"]))

    def test_index_merge_rejects_missing_or_inconsistent_fragments(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        input_dir = self._build_input(tmp)
        fragment_dir = os.path.join(tmp, "fragments")
        os.makedirs(fragment_dir)
        for shard in range(3):
            result = campaign.run_aggregate(
                work_dir=os.path.join(tmp, f"work-{shard}"),
                input_dir=input_dir, out_dir=os.path.join(tmp, "out"),
                shard=shard, shards=4)
            shutil.copy(result["fragment_path"], fragment_dir)
        with self.assertRaises(ValueError):
            campaign.run_aggregate_index(
                fragment_dir, work_dir=os.path.join(tmp, "work-index"),
                input_dir=input_dir, out_dir=os.path.join(tmp, "out"))
        result = campaign.run_aggregate(
            work_dir=os.path.join(tmp, "work-3"), input_dir=input_dir,
            out_dir=os.path.join(tmp, "out"), shard=3, shards=4)
        shutil.copy(result["fragment_path"], fragment_dir)
        fragment_path = os.path.join(fragment_dir, "index-fragment-0.json")
        with open(fragment_path, encoding="utf-8") as fh:
            fragment = json.load(fh)
        fragment["orphan_excluded"] += 1
        campaign.write_json(fragment_path, fragment)
        with self.assertRaises(ValueError):
            campaign.run_aggregate_index(
                fragment_dir, work_dir=os.path.join(tmp, "work-index"),
                input_dir=input_dir, out_dir=os.path.join(tmp, "out"))


class DailyTest(unittest.TestCase):
    """段階4 日次差分。新規追加・対象月・増分集約の判定。"""

    def _catalog_row(self, doc_id, **overrides):
        row = {
            "docID": doc_id, "docTypeCode": "120",
            "ordinanceCode": "010", "formCode": "030000",
            "edinetCode": "E00001", "fundCode": None,
            "secCode": "12340", "filerName": "提出者株式会社",
            "docDescription": "有価証券報告書",
            "periodStart": "2026-04-01", "periodEnd": "2027-03-31",
            "submitDateTime": "2026-12-15 09:00", "parentDocID": None,
            "xbrlFlag": True,
        }
        row.update(overrides)
        return row

    def test_merge_adds_only_new_target_docs_and_restages(self):
        existing = campaign.build_manifest([_index_row("OLD")])
        rows, added = campaign.merge_catalog_into_manifest(existing, [
            self._catalog_row("NEW"),
            self._catalog_row("OLD"),  # 既存は書き換えない
            self._catalog_row("OTHER", docTypeCode="140"),  # 対象外
            self._catalog_row("AMEND", docTypeCode="130",
                              parentDocID="NEW", periodStart=None,
                              periodEnd=None),
        ])
        self.assertEqual(added, ["AMEND", "NEW"])
        by_id = {r["doc_id"]: r for r in rows}
        # 既存行の v1 由来情報は保たれる。
        self.assertTrue(by_id["OLD"]["raw_zip_path"])
        # 新しい有報が段階1になり、前年度は段階2へ移る。
        self.assertEqual(by_id["NEW"]["stage"], 1)
        self.assertEqual(by_id["AMEND"]["stage"], 1)
        self.assertEqual(by_id["OLD"]["stage"], 2)
        # 訂正は親の期間を引き継ぐ。
        self.assertEqual(by_id["AMEND"]["period_end"], "2027-03-31")
        # 追加が無ければ既存をそのまま返す。
        rows2, added2 = campaign.merge_catalog_into_manifest(
            rows, [self._catalog_row("NEW")])
        self.assertEqual(added2, [])
        self.assertEqual(rows2, rows)

    def test_daily_months_previous_and_current(self):
        from datetime import date
        self.assertEqual(campaign.daily_months(date(2026, 12, 16)),
                         ["2026-11", "2026-12"])
        self.assertEqual(campaign.daily_months(date(2027, 1, 1)),
                         ["2026-12", "2027-01"])

    def test_stale_companies_detects_unindexed_and_changed(self):
        rows = campaign.build_manifest([_index_row("A"),
                                        _index_row("B", edinet_code="E00002",
                                                   code="JP:99990")])
        entries = [
            {"doc_id": "A", "status": "ok", "sha256": "aaa",
             "processed_at": "2026-12-15T00:00:00+00:00"},
            {"doc_id": "B", "status": "ok", "sha256": "bbb",
             "processed_at": "2026-12-15T00:00:00+00:00"},
        ]
        index = {"companies": {"E00001": {"documents": [
            {"doc_id": "A", "sha256": "aaa"}]}}}
        self.assertEqual(
            campaign._stale_companies(rows, entries, index), {"E00002"})
        index["companies"]["E00001"]["documents"][0]["sha256"] = "old"
        self.assertEqual(
            campaign._stale_companies(rows, entries, index),
            {"E00001", "E00002"})

    def test_run_daily_dry_run_enumerates_without_upload(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = os.path.join(tmp, "manifest.jsonl")
            campaign.write_jsonl(
                manifest, campaign.build_manifest([_index_row("OLD")]))
            catalog_dir = os.path.join(tmp, "catalog")
            os.makedirs(catalog_dir)
            campaign.write_jsonl(
                os.path.join(catalog_dir, "ledger.jsonl"),
                [self._catalog_row("NEW")])
            with mock.patch.object(campaign, "_download_ledger_entries",
                                   return_value=[]), \
                    mock.patch.object(campaign, "publish_files") as pub:
                result = campaign.run_daily(
                    work_dir=os.path.join(tmp, "work"),
                    months=["2026-11", "2026-12"], dry_run=True,
                    manifest_file=manifest, catalog_dir=catalog_dir,
                    fetch_catalog=False)
            self.assertEqual(result["added_documents"], 1)
            self.assertEqual(result["pending"],
                             {"2026-11": 1, "2026-12": 1})
            pub.assert_not_called()

    def test_run_daily_includes_old_added_month(self):
        # 1か月超の停止後に追加された古い提出月の書類も対象月へ入る。
        with tempfile.TemporaryDirectory() as tmp:
            manifest = os.path.join(tmp, "manifest.jsonl")
            campaign.write_jsonl(
                manifest, campaign.build_manifest([_index_row("OLD")]))
            catalog_dir = os.path.join(tmp, "catalog")
            os.makedirs(catalog_dir)
            campaign.write_jsonl(
                os.path.join(catalog_dir, "ledger.jsonl"),
                [self._catalog_row(
                    "LATE", submitDateTime="2026-08-15 09:00")])
            with mock.patch.object(campaign, "_download_ledger_entries",
                                   return_value=[]):
                result = campaign.run_daily(
                    work_dir=os.path.join(tmp, "work"),
                    months=["2026-11", "2026-12"], dry_run=True,
                    manifest_file=manifest, catalog_dir=catalog_dir,
                    fetch_catalog=False)
            self.assertEqual(result["months"],
                             ["2026-08", "2026-11", "2026-12"])
            self.assertEqual(result["pending"]["2026-08"], 1)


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
            repo = InMemoryPackRepository()
            store = HfPackStore(
                campaign.V2_REPO, work_dir=tmp, storage=repo)
            downloads = []

            def fake_download(repo_id, filename, local_dir, revision=None):
                downloads.append((repo_id, filename, revision))
                return tar_path

            with mock.patch.object(campaign, "_download_or_none",
                                   side_effect=fake_download):
                acquired = campaign.acquire_zips([row], tmp, store=store)
            path, source = acquired["D1"]
            self.assertEqual(source, "v1_tar")
            with open(path, "rb") as fh:
                self.assertEqual(fh.read(), b"zip-bytes")
            self.assertEqual(
                downloads,
                [(campaign.V1_REPO, "raw/edinet/2026/11/16.tar",
                  campaign.V1_REVISION)])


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

    def _row(self, local, ns, label, depth=1, abstract=False,
             numeric=True):
        return {"depth": depth, "local": local, "ns": ns,
                "label_ja": label, "abstract": abstract,
                "numeric": numeric}

    def _fact(self, element, start, end, value, dimension=""):
        return {"element": element, "context_start": start,
                "context_end": end, "dimension": dimension,
                "value": value, "unit": "iso4217:JPY"}

    def _build(self, trees, silver, linkroles=None, se_trees=None,
               segment_trees=None):
        cache = {
            "instance": "main.xbrl", "extractor_version": 5,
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
        # 諸表事実があるのにロールが無い形は再試行可能な失敗
        _doc, _stats, status, reasons = self._build(
            {}, [self._fact("jppfs_cor:Assets", "2026-03-31",
                            "2026-03-31", 100.0)])
        self.assertEqual(status, "failed")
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


class BsPlSegmentFixTest(unittest.TestCase):
    """BS・PL テキストブロック系とセグメント差異調整系の partial 修正
    （型 BS-1〜BS-4、LAY-1、PL-1〜PL-5、SEG-1、MIS-1、SEGEMPTY-1、
    SILVER-1）の回帰テスト。SEG-2・SEG-3 は源泉側の不一致として
    partial のままであることも確認する。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.workspace = os.path.join(self.tmp, "doc-work")
        generator.configure(self.workspace, pdf_index={})
        with zipfile.ZipFile(
                os.path.join(self.workspace, "zips", "D1.zip"), "w") as zf:
            zf.writestr("XBRL/PublicDoc/main.xbrl", "<xbrl/>")

    def _row(self, local, ns, label, depth=1, abstract=False,
             numeric=True):
        return {"depth": depth, "local": local, "ns": ns,
                "label_ja": label, "abstract": abstract,
                "numeric": numeric}

    def _fact(self, element, start, end, value, dimension=""):
        return {"element": element, "context_start": start,
                "context_end": end, "dimension": dimension,
                "value": value, "unit": "iso4217:JPY"}

    def _build(self, trees, silver, linkroles=None, se_trees=None,
               segment_trees=None):
        cache = {
            "instance": "main.xbrl", "extractor_version": 5,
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

    def _tb_row(self, label, kind, current):
        return {"kind": kind, "label": label,
                "key": textblock.label_key(label), "table": 0,
                "main": True, "prior": current, "current": current,
                "opening": None, "prior_sub": None, "current_sub": None,
                "opening_sub": None}

    def test_stack_group_partial_and_reversed_grand_total(self):
        # BS-1: 複合見出し「負債及び資本」配下の部分合計「負債合計」と
        # 語順違いの総合計「資本及び負債合計」が検算を通ること。
        # 部分合計の値が合わない場合は従来どおり不合格になること。
        def rows(liab_total):
            return [
                self._tb_row("資産", "header", None),
                self._tb_row("現金", "item", 100),
                self._tb_row("資産合計", "total", 100),
                self._tb_row("負債及び資本", "header", None),
                self._tb_row("非流動負債", "header", None),
                self._tb_row("借入金", "item", 30),
                self._tb_row("非流動負債合計", "total", 30),
                self._tb_row("流動負債", "header", None),
                self._tb_row("買掛金", "item", 20),
                self._tb_row("流動負債合計", "total", 20),
                self._tb_row("負債合計", "total", liab_total),
                self._tb_row("資本", "header", None),
                self._tb_row("資本金", "item", 50),
                self._tb_row("資本合計", "total", 50),
                self._tb_row("資本及び負債合計", "total", 100),
            ]
        checks, _ = textblock.stack_verify(rows(50), "current")
        self.assertTrue(all(c["within"] for c in checks), checks)
        self.assertIn("group-partial", [c["method"] for c in checks])
        checks, _ = textblock.stack_verify(rows(55), "current")
        bad = [c for c in checks if not c["within"]]
        self.assertTrue(any(c["label"] == "負債合計" for c in bad), checks)

    def test_stack_empty_group_total_not_group_checked(self):
        # PL-5: 空見出し直後の合計は構成件数0のグループ検算で落とさない
        rows = [
            self._tb_row("親会社の所有者", "item", 53),
            self._tb_row("親会社の所有者に帰属する非継続事業から生じた"
                         "当期利益", "header", None),
            self._tb_row("親会社の所有者に帰属する当期利益合計",
                         "total", 53),
        ]
        checks, _ = textblock.stack_verify(rows, "current")
        self.assertFalse(any(c["method"] in ("group", "group-partial")
                             and not c["within"] for c in checks), checks)

    def _parse(self, html, strict=False):
        el = textblock.etree.fromstring(f"<div>{html}</div>")
        return textblock.parse_two_col_table(el, strict=strict)

    def test_layout_trailing_unit_and_date_in_header(self):
        # LAY-1: 期間見出し末尾の（単位）と見出しセル内の日付
        _unit, dates, rows = self._parse(
            "<table><tr><td></td>"
            "<td>前連結会計年度(2025年3月31日)（百万円）</td>"
            "<td>当連結会計年度(2026年3月31日)（百万円）</td></tr>"
            "<tr><td>現金及び現金同等物</td><td>90</td><td>100</td></tr>"
            "<tr><td>資産合計</td><td>90</td><td>100</td></tr></table>",
            strict=True)
        self.assertEqual(dates["current"], ["2026-03-31"])
        self.assertEqual(rows[-1]["current"], 100)

    def test_pl_amount_percent_two_tier_header(self):
        # PL-3: 金額／百分比の2段見出しと％記号行を読み飛ばす
        _unit, _dates, rows = self._parse(
            "<table><tr><td colspan='6'>(単位：百万円)</td></tr>"
            "<tr><td></td><td>注記番号</td>"
            "<td colspan='2'>前年度(自 2024年4月1日 至 2025年3月31日)</td>"
            "<td colspan='2'>当年度(自 2025年4月1日 至 2026年3月31日)</td></tr>"
            "<tr><td></td><td>注記番号</td><td>金額</td><td>百分比</td>"
            "<td>金額</td><td>百分比</td></tr>"
            "<tr><td></td><td></td><td></td><td>％</td>"
            "<td></td><td>％</td></tr>"
            "<tr><td>売上高</td><td>1</td><td>900</td><td>100.0</td>"
            "<td>1,000</td><td>100.0</td></tr></table>")
        sales = next(r for r in rows if r.get("key") == "売上高")
        self.assertEqual((sales["prior"], sales["current"]), (900, 1000))

    def test_pl_per_share_unit_declaration_row(self):
        # PL-2: 1株当たり節の単位宣言セルは構造行として扱う。
        # 数値状の解釈不能セルは従来どおり不合格になること。
        _unit, _dates, rows = self._parse(
            "<table><tr><td colspan='4'>(単位：百万円)</td></tr>"
            "<tr><td></td><td>注記</td>"
            "<td>前連結会計年度（自 2024年4月1日 至 2025年3月31日）</td>"
            "<td>当連結会計年度（自 2025年4月1日 至 2026年3月31日）</td></tr>"
            "<tr><td>売上収益</td><td>4</td><td>900</td><td>1,000</td></tr>"
            "<tr><td>1株当たり利益</td><td>28</td><td></td>"
            "<td>（単位：円）</td></tr>"
            "<tr><td>基本的1株当たり利益</td><td></td>"
            "<td>300.00</td><td>359.93</td></tr></table>")
        self.assertEqual(
            next(r for r in rows if r.get("key") == "売上収益")["current"],
            1000)
        with self.assertRaises(textblock.TextblockFailure):
            self._parse(
                "<table><tr><td colspan='3'>(単位：百万円)</td></tr>"
                "<tr><td></td>"
                "<td>前連結会計年度（自 2024年4月1日 至 2025年3月31日）</td>"
                "<td>当連結会計年度（自 2025年4月1日 至 2026年3月31日）</td></tr>"
                "<tr><td>売上収益</td><td>900</td><td>約1,000</td></tr>"
                "</table>")

    def test_bs_continuation_table_without_header(self):
        # BS-3: 見出し行の無い後半表が直前本表のレイアウトを継承する
        _unit, _dates, rows = self._parse(
            "<table>"
            "<tr><td></td><td>注記</td>"
            "<td>前連結会計年度（2025年12月31日）</td>"
            "<td>当連結会計年度（2026年12月31日）</td></tr>"
            "<tr><td></td><td></td><td>千円</td><td>千円</td></tr>"
            "<tr><td>資産</td><td></td><td></td><td></td></tr>"
            "<tr><td>現金及び現金同等物</td><td>7</td>"
            "<td>90</td><td>100</td></tr>"
            "<tr><td>資産合計</td><td></td><td>90</td><td>100</td></tr>"
            "</table>"
            "<table>"
            "<tr><td></td><td></td><td></td><td></td></tr>"
            "<tr><td>負債及び資本</td><td></td><td></td><td></td></tr>"
            "<tr><td>負債</td><td></td><td></td><td></td></tr>"
            "<tr><td>借入金</td><td></td><td>40</td><td>50</td></tr>"
            "<tr><td>負債合計</td><td></td><td>40</td><td>50</td></tr>"
            "<tr><td>資本</td><td></td><td></td><td></td></tr>"
            "<tr><td>資本金</td><td></td><td>50</td><td>50</td></tr>"
            "<tr><td>資本合計</td><td></td><td>50</td><td>50</td></tr>"
            "<tr><td>負債及び資本合計</td><td></td>"
            "<td>90</td><td>100</td></tr>"
            "</table>", strict=True)
        tle = next(r for r in rows
                   if r.get("key") == "負債及び資本合計")
        self.assertTrue(tle["main"])
        self.assertEqual(tle["current"], 100)

    def _tb_zip(self, blocks):
        # blocks: {要素ローカル名: 表HTML}
        path = os.path.join(self.tmp, "tb.zip")
        body = "".join(
            f'<ix:nonNumeric name="jpcrp_cor:{name}">{html}'
            "</ix:nonNumeric>" for name, html in blocks.items())
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("XBRL/PublicDoc/doc_ixbrl.htm",
                        f"<html><body>{body}</body></html>")
        return path

    def _tb_table(self, rows, unit="百万円"):
        trs = "".join(
            "<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>"
            for row in rows)
        return (f"<table><tr><td colspan='3'>(単位：{unit})</td></tr>"
                "<tr><td></td>"
                "<td>前連結会計年度（2025年3月31日）</td>"
                "<td>当連結会計年度（2026年3月31日）</td></tr>"
                f"{trs}</table>")

    def _summary(self, element, start, end, value_million):
        return {"element": element, "context_start": start,
                "context_end": end, "dimension": "",
                "value": value_million * 1_000_000.0}

    def test_bs_cash_definition_difference_and_alt_anchors(self):
        # BS-2: 資産合計アンカー一致＋全検算合格＋CF期末残高が要約と
        # 一致すれば、BS現金の定義差は記録して不合格にしない。
        # BS-4: 資産合計の要約事実が無くても持分＋現金の両アンカー
        # 一致で通る。どちらか欠ければ不合格のまま。
        bs = self._tb_table([
            ["資産", "", ""],
            ["現金及び現金同等物", "60", "62"],
            ["その他資産", "40", "48"],
            ["資産合計", "100", "110"],
            ["負債及び資本", "", ""],
            ["負債", "", ""],
            ["借入金", "45", "50"],
            ["負債合計", "45", "50"],
            ["資本", "", ""],
            ["親会社の所有者に帰属する持分", "55", "60"],
            ["資本合計", "55", "60"],
            ["負債及び資本合計", "100", "110"],
        ])
        cf = self._tb_table([
            ["営業活動によるキャッシュ・フロー", "8", "10"],
            ["投資活動によるキャッシュ・フロー", "△4", "△5"],
            ["財務活動によるキャッシュ・フロー", "△2", "△3"],
            ["現金及び現金同等物の増加額", "2", "2"],
            ["現金及び現金同等物の期首残高", "56", "58"],
            ["現金及び現金同等物の期末残高", "58", "60"],
        ])
        meta = {"periodStart": "2025-04-01", "periodEnd": "2026-03-31"}
        blocks = {
            "ConsolidatedStatementOfFinancialPositionIFRSTextBlock": bs,
            "ConsolidatedStatementOfCashFlowsIFRSTextBlock": cf,
        }
        silver = [
            self._summary(
                "jpcrp_cor:TotalAssetsIFRSSummaryOfBusinessResults",
                "2026-03-31", "2026-03-31", 110),
            self._summary(
                "jpcrp_cor:CashAndCashEquivalentsIFRSSummaryOfBusinessResults",
                "2026-03-31", "2026-03-31", 60),
            self._summary(
                "jpcrp_cor:CashFlowsFromUsedInOperatingActivitiesIFRS"
                "SummaryOfBusinessResults",
                "2025-04-01", "2026-03-31", 10),
        ]
        statements, report = textblock.generate_textblock_statements(
            self._tb_zip(blocks), silver, meta)
        self.assertEqual(report["BS"]["status"], "ok", report)
        self.assertIn("BS", statements)
        self.assertEqual(
            report["BS"]["checks"]["crosscheck"]
            ["cash_definition_difference"], 2.0)
        # BS-4: 資産合計アンカーなし、持分＋現金アンカーあり
        # （現金は要約と一致する形に変える）
        bs_alt = bs.replace("<td>62</td>", "<td>60</td>") \
                   .replace("<td>48</td>", "<td>50</td>")
        blocks["ConsolidatedStatementOfFinancialPositionIFRSTextBlock"] \
            = bs_alt
        silver_alt = [
            self._summary(
                "jpcrp_cor:EquityAttributableToOwnersOfParentIFRS"
                "SummaryOfBusinessResults",
                "2026-03-31", "2026-03-31", 60),
            self._summary(
                "jpcrp_cor:CashAndCashEquivalentsIFRSSummaryOfBusinessResults",
                "2026-03-31", "2026-03-31", 60),
            silver[2],
        ]
        _statements, report = textblock.generate_textblock_statements(
            self._tb_zip(blocks), silver_alt, meta)
        self.assertEqual(report["BS"]["status"], "ok", report)
        self.assertTrue(
            report["BS"]["checks"]["crosscheck"]["alternative_anchors"])
        # 現金アンカーが欠ければ代替アンカーは成立しない
        _statements, report = textblock.generate_textblock_statements(
            self._tb_zip(blocks), silver_alt[:1] + silver_alt[2:], meta)
        self.assertEqual(report["BS"]["status"], "failed", report)
        self.assertEqual(report["BS"]["failure"], "crosscheck_anchor")

    def test_pl_revenue_candidates_and_loss_alt_anchor(self):
        # PL-1: その他営業収益込み合計ではなく売上収益のみが要約と
        # 一致する候補で通る。1株当たり情報の後の補助「売上高」は
        # 候補にしない。PL-4: 収益ダッシュ＋要約事実なしは税引前
        # 損失アンカーで通る。
        meta = {"periodStart": "2025-04-01", "periodEnd": "2026-03-31"}
        pl = self._tb_table([
            ["営業収益", "", ""],
            ["売上収益", "180", "200"],
            ["その他の営業収益", "25", "30"],
            ["営業収益合計", "205", "230"],
            ["税引前当期純利益", "40", "50"],
            ["1株当たり利益", "", ""],
            ["売上高", "700", "800"],
        ])
        blocks = {"ConsolidatedStatementOfIncomeIFRSTextBlock": pl}
        silver = [
            self._summary(
                "jpcrp_cor:RevenueIFRSSummaryOfBusinessResults",
                "2025-04-01", "2026-03-31", 200),
            self._summary(
                "jpcrp_cor:ProfitLossBeforeTaxIFRSSummaryOfBusinessResults",
                "2025-04-01", "2026-03-31", 50),
        ]
        statements, report = textblock.generate_textblock_statements(
            self._tb_zip(blocks), silver, meta)
        self.assertEqual(report["PL"]["status"], "ok", report)
        self.assertIn("PL", statements)
        # 一致する候補が無ければ従来どおり不合格
        silver[0] = self._summary(
            "jpcrp_cor:RevenueIFRSSummaryOfBusinessResults",
            "2025-04-01", "2026-03-31", 999)
        _statements, report = textblock.generate_textblock_statements(
            self._tb_zip(blocks), silver, meta)
        self.assertEqual(report["PL"]["status"], "failed", report)
        self.assertEqual(report["PL"]["failure"], "crosscheck")
        # PL-4
        pl_loss = self._tb_table([
            ["事業収益", "80", "―"],
            ["研究開発費", "200", "300"],
            ["営業損失", "△120", "△300"],
            ["税引前当期損失", "△120", "△300"],
        ])
        blocks = {"ConsolidatedStatementOfIncomeIFRSTextBlock": pl_loss}
        silver = [
            self._summary(
                "jpcrp_cor:ProfitLossBeforeTaxIFRSSummaryOfBusinessResults",
                "2025-04-01", "2026-03-31", -300),
            self._summary(
                "jpcrp_cor:OperatingIncomeLossIFRSSummaryOfBusinessResults",
                "2025-04-01", "2026-03-31", -300),
        ]
        statements, report = textblock.generate_textblock_statements(
            self._tb_zip(blocks), silver, meta)
        self.assertEqual(report["PL"]["status"], "ok", report)
        self.assertEqual(
            report["PL"]["checks"]["crosscheck"]["alternative_anchor"],
            "profit_before_tax")

    def _segment_build(self, printed_cons, tagged_cons,
                       printed_seg=100, tagged_seg=100):
        # 差異調整表: 報告セグメント計100＋調整△20。印刷された
        # 連結計上額とタグ付け値を与えて取り込み可否を見る。
        jppfs = ("http://disclosure.edinet-fsa.go.jp/taxonomy/jppfs/"
                 "2025-11-01/jppfs_cor")
        jpcrp = ("http://disclosure.edinet-fsa.go.jp/taxonomy/jpcrp/"
                 "2025-11-01/jpcrp_cor")
        zip_path = os.path.join(self.workspace, "zips", "D1.zip")
        html = (
            "<html><body>"
            '<ix:nonNumeric name="jpcrp_cor:DescriptionOfNatureAndAmounts'
            'OfDifferencesBetweenReportableSegmentsTotalAndFinancial'
            'StatementsTextBlock"><table>'
            "<tr><td>利益</td><td>前連結会計年度（百万円）</td>"
            "<td>当連結会計年度（百万円）</td></tr>"
            "<tr><td>報告セグメント計</td><td>90</td>"
            f"<td>{printed_seg}</td></tr>"
            "<tr><td>全社費用</td><td>△10</td><td>△20</td></tr>"
            f"<tr><td>連結財務諸表計上額</td><td>80</td>"
            f"<td>{printed_cons}</td></tr>"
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
                self._row("SegmentInformationLineItems", jpcrp, "",
                          depth=0, abstract=True),
                self._row("OperatingIncome", jppfs, "営業利益"),
            ]}}
        total_dim = "jpcrp_cor:TotalOfReportableSegmentsAndOthersMember"
        silver = [
            self._fact("jppfs_cor:OperatingIncome", "2025-04-01",
                       "2026-03-31", tagged_cons * 1_000_000.0),
            self._fact("jppfs_cor:OperatingIncome", "2024-04-01",
                       "2025-03-31", 80_000_000.0),
            self._fact("jppfs_cor:OperatingIncome", "2025-04-01",
                       "2026-03-31", tagged_seg * 1_000_000.0,
                       dimension=total_dim),
            self._fact("jppfs_cor:OperatingIncome", "2024-04-01",
                       "2025-03-31", 90_000_000.0, dimension=total_dim),
        ]
        return self._build(trees, silver, segment_trees=segment_trees)

    def test_segment_printed_consolidated_typo_uses_tagged(self):
        # SEG-1: 印刷値だけ誤り（85、計算値80＝タグ付け値）なら
        # タグ付け値を出力して取り込む
        doc, _stats, _status, reasons = self._segment_build(85, 80)
        self.assertFalse(any("SEGMENT_RECONCILIATION" in r
                             for r in reasons), reasons)
        metric = doc["segments"][0]["reconciliation"]["metrics"][0]
        self.assertEqual(metric["consolidated"][0], 80_000_000.0)
        verif = metric["verification"][0]
        self.assertEqual(verif["consolidated_source"], "tagged")
        self.assertEqual(verif["printed_consolidated"], 85_000_000)
        # SEG-2: 計算値が印刷値ともタグ付け値とも合わない場合は
        # 数値を出さず partial のまま
        doc, _stats, status, reasons = self._segment_build(85, 85)
        self.assertEqual(status, "partial")
        self.assertTrue(any(r.endswith(":identity") for r in reasons),
                        reasons)
        metric = doc["segments"][0]["reconciliation"]["metrics"][0]
        self.assertIsNone(metric["consolidated"][0])
        self.assertIsNone(metric["segment_total"][0])

    def test_segment_printed_segment_total_typo_uses_tagged(self):
        # SEG-A: 印刷された報告セグメント計だけ誤り（110、タグ付け
        # 100＋調整△20＝連結計上額80）ならタグ付け値を出力して
        # 取り込む。タグ付け基準列でも合わなければ partial のまま。
        doc, _stats, _status, reasons = self._segment_build(
            80, 80, printed_seg=110, tagged_seg=100)
        self.assertFalse(any("SEGMENT_RECONCILIATION" in r
                             for r in reasons), reasons)
        metric = doc["segments"][0]["reconciliation"]["metrics"][0]
        self.assertEqual(metric["segment_total"][0], 100_000_000.0)
        verif = metric["verification"][0]
        self.assertEqual(verif["segment_total_source"], "tagged")
        self.assertEqual(verif["printed_segment_total"], 110_000_000)
        doc, _stats, status, reasons = self._segment_build(
            80, 80, printed_seg=110, tagged_seg=105)
        self.assertEqual(status, "partial")
        self.assertTrue(any(r.endswith(":identity") for r in reasons),
                        reasons)

    def test_segment_periods_from_meta_when_bs_only(self):
        # SEGEMPTY-1: 連結は BS のみでも書類メタ期間と指標事実から
        # セグメント表の期間を導く
        jppfs = ("http://disclosure.edinet-fsa.go.jp/taxonomy/jppfs/"
                 "2025-11-01/jppfs_cor")
        jpcrp = ("http://disclosure.edinet-fsa.go.jp/taxonomy/jpcrp/"
                 "2025-11-01/jpcrp_cor")
        trees = {"BS:http://x/role/jppfs/rol_ConsolidatedBalanceSheet": {
            "rows": [self._row("Assets", jppfs, "資産合計")]}}
        seg_uri = ("http://x/role/jpcrp/rol_NotesSegmentInformationEtc"
                   "ConsolidatedFinancialStatements-02")
        segment_trees = {seg_uri: {
            "basis": "consolidated", "section": "02", "definition": None,
            "rows": [
                self._row("OperatingSegmentsAxis", jpcrp, "", depth=0,
                          abstract=True),
                self._row("ReportableSegmentsMember", jpcrp,
                          "報告セグメント計"),
                self._row("EntityTotalMember", jpcrp, "連結財務諸表計上額"),
                self._row("SegmentInformationLineItems", jpcrp, "",
                          depth=0, abstract=True),
                self._row("NetSales", jppfs, "売上高"),
            ]}}
        silver = [
            self._fact("jppfs_cor:Assets", "2026-03-31", "2026-03-31",
                       100.0),
            self._fact("jppfs_cor:NetSales", "2025-04-01", "2026-03-31",
                       200.0,
                       dimension="jpcrp_cor:ReportableSegmentsMember"),
            self._fact("jppfs_cor:NetSales", "2025-04-01", "2026-03-31",
                       200.0),
            self._fact("jppfs_cor:NetSales", "2024-04-01", "2025-03-31",
                       180.0,
                       dimension="jpcrp_cor:ReportableSegmentsMember"),
            self._fact("jppfs_cor:NetSales", "2024-04-01", "2025-03-31",
                       180.0),
        ]
        doc, _stats, _status, reasons = self._build(
            trees, silver, segment_trees=segment_trees)
        self.assertFalse(any(r.startswith("SEGMENT_EMPTY")
                             for r in reasons), reasons)
        seg = doc["segments"][0]
        self.assertEqual(
            [(p["start"], p["end"]) for p in seg["periods"]],
            [("2025-04-01", "2026-03-31"), ("2024-04-01", "2025-03-31")])

    def test_jpfr_se_transposed_components(self):
        # MIS-1: jpfr の SE ロールを構成要素列へ転置して取り込む
        ns = "http://info.edinet-fsa.go.jp/jp/fr/gaap/t/cte/2009-03-09"
        se_uri = ("http://info.edinet-fsa.go.jp/jp/fr/gaap/role/"
                  "NonConsolidatedStatementsOfChangesInNetAssets")
        rows = [
            self._row("StatementsOfChangesInNetAssetsAbstract", ns,
                      "株主資本等変動計算書", depth=0, abstract=True),
            self._row("CapitalStockSSAbstract", ns, "資本金",
                      depth=1, abstract=True),
            self._row("CapitalStock", ns, "前期末残高", depth=2),
            self._row("ChangesOfItemsDuringThePeriodCAPAbstract", ns,
                      "当期変動額", depth=2, abstract=True),
            self._row("IssuanceOfNewSharesCAP", ns, "新株の発行",
                      depth=3),
            self._row("TotalChangesOfItemsDuringThePeriodCAP", ns,
                      "当期変動額合計", depth=3),
            self._row("CapitalStock", ns, "当期末残高", depth=2),
            self._row("NetAssetsSSAbstract", ns, "純資産合計",
                      depth=1, abstract=True),
            self._row("NetAssets", ns, "前期末残高", depth=2),
            self._row("ChangesOfItemsDuringThePeriodNAAbstract", ns,
                      "当期変動額", depth=2, abstract=True),
            self._row("IssuanceOfNewSharesNA", ns, "新株の発行",
                      depth=3),
            self._row("TotalChangesOfItemsDuringThePeriodNA", ns,
                      "当期変動額合計", depth=3),
            self._row("NetAssets", ns, "当期末残高", depth=2),
        ]
        silver = [
            self._fact("cte:CapitalStock", "2025-03-31", "2025-03-31",
                       100.0),
            self._fact("cte:CapitalStock", "2026-03-31", "2026-03-31",
                       110.0),
            self._fact("cte:NetAssets", "2025-03-31", "2025-03-31",
                       100.0),
            self._fact("cte:NetAssets", "2026-03-31", "2026-03-31",
                       110.0),
            self._fact("cte:IssuanceOfNewSharesCAP", "2025-04-01",
                       "2026-03-31", 10.0),
            self._fact("cte:TotalChangesOfItemsDuringThePeriodCAP",
                       "2025-04-01", "2026-03-31", 10.0),
            self._fact("cte:IssuanceOfNewSharesNA", "2025-04-01",
                       "2026-03-31", 10.0),
            self._fact("cte:TotalChangesOfItemsDuringThePeriodNA",
                       "2025-04-01", "2026-03-31", 10.0),
        ]
        doc, _stats, status, reasons = self._build(
            {}, silver, linkroles=[{"uri": se_uri}],
            se_trees={se_uri: {"rows": rows}})
        self.assertEqual((status, reasons), ("ok", []))
        se = doc["statements"][0]
        self.assertEqual([c["label_ja"] for c in se["components"]],
                         ["資本金", "純資産合計"])
        by_label = {r["label_ja"]: r["values"] for r in se["rows"]}
        self.assertEqual(by_label["前期末残高"], [[100.0, 100.0]])
        self.assertEqual(by_label["新株の発行"], [[10.0, 10.0]])
        self.assertEqual(by_label["当期末残高"], [[110.0, 110.0]])
        # SE-10: 期首行ラベルが「当期首残高」の旧様式も組み立てる
        rows2 = [dict(r, label_ja="当期首残高")
                 if r["label_ja"] == "前期末残高" else r for r in rows]
        doc, _stats, status, reasons = self._build(
            {}, silver, linkroles=[{"uri": se_uri}],
            se_trees={se_uri: {"rows": rows2}})
        self.assertEqual((status, reasons), ("ok", []))

    def test_silver_conflict_resolved_by_instance_fact(self):
        # SILVER-1: manifest 外セット混入による競合は、原典
        # インスタンス自身の事実で一意に決まる場合だけ解消する。
        # インスタンス内でも競合する場合は partial のまま。
        jppfs = ("http://disclosure.edinet-fsa.go.jp/taxonomy/jppfs/"
                 "2025-11-01/jppfs_cor")
        trees = {"BS:http://x/role/jppfs/rol_ConsolidatedBalanceSheet": {
            "rows": [self._row("Assets", jppfs, "資産合計")]}}
        silver = [
            self._fact("jppfs_cor:Assets", "2026-03-31", "2026-03-31",
                       100.0),
            self._fact("jppfs_cor:Assets", "2026-03-31", "2026-03-31",
                       999.0),
        ]

        def write_instance(values):
            facts = "".join(
                f'<jppfs_cor:Assets contextRef="C1" unitRef="JPY">'
                f"{v}</jppfs_cor:Assets>" for v in values)
            xml = (
                '<xbrl xmlns="http://www.xbrl.org/2003/instance" '
                'xmlns:xbrli="http://www.xbrl.org/2003/instance" '
                f'xmlns:jppfs_cor="{jppfs}">'
                '<xbrli:context id="C1"><xbrli:entity>'
                '<xbrli:identifier scheme="x">E00001</xbrli:identifier>'
                "</xbrli:entity><xbrli:period>"
                "<xbrli:instant>2026-03-31</xbrli:instant>"
                "</xbrli:period></xbrli:context>"
                '<xbrli:unit id="JPY"><xbrli:measure>iso4217:JPY'
                "</xbrli:measure></xbrli:unit>"
                f"{facts}</xbrl>")
            manifest = (
                '<manifest><list><instance id="main" '
                'preferredFilename="main.xbrl"/></list></manifest>')
            with zipfile.ZipFile(
                    os.path.join(self.workspace, "zips", "D1.zip"),
                    "w") as zf:
                zf.writestr("XBRL/PublicDoc/manifest_PublicDoc.xml",
                            manifest)
                zf.writestr("XBRL/PublicDoc/main.xbrl", xml)

        write_instance([100])
        doc, _stats, status, reasons = self._build(trees, silver)
        self.assertEqual((status, reasons), ("ok", []))
        self.assertEqual(doc["statements"][0]["rows"][0]["values"],
                         [100.0])
        write_instance([100, 999])
        doc, _stats, status, reasons = self._build(trees, silver)
        self.assertEqual(status, "partial")
        self.assertIn("SILVER_VALUE_CONFLICT:1", reasons)


class V10FixTest(unittest.TestCase):
    """版10修正（2026-12-15 分類 B1・B2・B4・B5/P3・P1・P2・P4・P5・
    P6・P7、SE-1・SE-2・SE-5・SE-6・SE-8・SE-9・SE-10、CF-1〜CF-5、
    PL-1、SEG-M1・SEG-M2・SEG-A・SEG-C）の回帰テスト。検証基準・
    許容幅を緩めていないこともあわせて確認する。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _tb_row(self, label, kind, current):
        return {"kind": kind, "label": label,
                "key": textblock.label_key(label), "table": 0,
                "main": True, "prior": current, "current": current,
                "opening": None, "prior_sub": None, "current_sub": None,
                "opening_sub": None}

    def _parse(self, html, strict=False):
        el = textblock.etree.fromstring(f"<div>{html}</div>")
        return textblock.parse_two_col_table(el, strict=strict)

    def _tb_zip(self, blocks, extra_text=""):
        path = os.path.join(self.tmp, "tb.zip")
        body = "".join(
            f'<ix:nonNumeric name="jpcrp_cor:{name}">{html}'
            "</ix:nonNumeric>" for name, html in blocks.items())
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("XBRL/PublicDoc/doc_ixbrl.htm",
                        f"<html><body>{extra_text}{body}</body></html>")
        return path

    def _tb_table(self, rows, unit="百万円"):
        trs = "".join(
            "<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>"
            for row in rows)
        return (f"<table><tr><td colspan='3'>(単位：{unit})</td></tr>"
                "<tr><td></td>"
                "<td>前連結会計年度（2025年3月31日）</td>"
                "<td>当連結会計年度（2026年3月31日）</td></tr>"
                f"{trs}</table>")

    def _summary(self, element, start, end, value_million):
        return {"element": element, "context_start": start,
                "context_end": end, "dimension": "",
                "value": value_million * 1_000_000.0}

    def test_stack_parts_sum_and_prefix_sum(self):
        # B1: 部見出し様式の「負債及び資本合計」は負債合計＋資本合計
        # で検算する（資産側を含む和では二重計上になる）
        rows = [
            self._tb_row("資産の部", "section", None),
            self._tb_row("現金", "item", 100),
            self._tb_row("資産合計", "total", 100),
            self._tb_row("負債の部", "section", None),
            self._tb_row("借入金", "item", 40),
            self._tb_row("負債合計", "total", 40),
            self._tb_row("資本の部", "section", None),
            self._tb_row("資本金", "item", 60),
            self._tb_row("資本合計", "total", 60),
            self._tb_row("負債及び資本合計", "total", 100),
        ]
        checks, _ = textblock.stack_verify(rows, "current")
        self.assertTrue(all(c["within"] for c in checks), checks)
        self.assertIn("parts-sum", [c["method"] for c in checks])
        # 合わない総合計は従来どおり不合格
        rows[-1] = self._tb_row("負債及び資本合計", "total", 105)
        checks, _ = textblock.stack_verify(rows, "current")
        self.assertTrue(any(not c["within"] for c in checks), checks)
        # P6: 帰属内訳の部分合計は接頭辞を共有する直前明細の和
        rows = [
            self._tb_row("当期利益", "item", 80),
            self._tb_row("親会社の所有者", "item", 71),
            self._tb_row("非支配持分", "item", 9),
            self._tb_row("親会社の所有者に帰属する継続事業から生じた"
                         "当期利益", "item", 68),
            self._tb_row("親会社の所有者に帰属する非継続事業から生じた"
                         "当期利益", "item", 3),
            self._tb_row("親会社の所有者に帰属する当期利益合計",
                         "total", 71),
        ]
        checks, _ = textblock.stack_verify(rows, "current")
        self.assertTrue(all(c["within"] for c in checks), checks)
        self.assertIn("prefix-sum", [c["method"] for c in checks])

    def test_truncation_notation_variants(self):
        # B2/CF-5: 切り捨て明記の表記ゆれを検出する。四捨五入明記が
        # 連結財務諸表についてある場合は切り捨て扱いにしない
        for note in ("百万円未満の端数を切り捨てて表示",
                     "百万円未満の端数は切り捨て",
                     "百万円未満の金額を切り捨て",
                     "単位未満を切り捨て",
                     "百万円未満を切捨て",
                     "千円未満を切捨て",
                     "単位未満切捨て",
                     "百万円未満の端数は切捨てで表示"):
            path = self._tb_zip({}, extra_text=f"<p>{note}</p>")
            self.assertTrue(textblock._truncation_stated(path), note)
        path = self._tb_zip(
            {}, extra_text="<p>連結財務諸表の金額は百万円未満を四捨五入"
                           "して表示。個別財務諸表は百万円未満の端数を"
                           "切り捨てて表示</p>")
        self.assertFalse(textblock._truncation_stated(path))
        path = self._tb_zip({}, extra_text="<p>表示単位未満の端数処理"
                                          "については注記を参照</p>")
        self.assertFalse(textblock._truncation_stated(path))

    def test_pl_per_share_variants(self):
        # P4: 節見出し行の「（円）」だけのセルは構造行
        # P5: 「1株当り」表記でも1株当たり節として小数セルを読む
        _unit, _dates, rows = self._parse(
            "<table><tr><td colspan='3'>(単位：百万円)</td></tr>"
            "<tr><td></td>"
            "<td>前連結会計年度（自 2024年4月1日 至 2025年3月31日）</td>"
            "<td>当連結会計年度（自 2025年4月1日 至 2026年3月31日）</td></tr>"
            "<tr><td>売上収益</td><td>900</td><td>1,000</td></tr>"
            "<tr><td>1株当り当期利益</td><td>(円)</td><td>（円）</td></tr>"
            "<tr><td>基本的1株当り当期利益</td>"
            "<td>84.15</td><td>90.20</td></tr></table>")
        self.assertEqual(
            next(r for r in rows if r.get("key") == "売上収益")["current"],
            1000)
        # 金額値と単位セルが混在する行は従来どおり不合格
        with self.assertRaises(textblock.TextblockFailure):
            self._parse(
                "<table><tr><td colspan='3'>(単位：百万円)</td></tr>"
                "<tr><td></td>"
                "<td>前連結会計年度（自 2024年4月1日 至 2025年3月31日）</td>"
                "<td>当連結会計年度（自 2025年4月1日 至 2026年3月31日）</td></tr>"
                "<tr><td>売上収益</td><td>900</td><td>（円）</td></tr>"
                "</table>")

    def test_cf_identity_variants(self):
        # CF-1: 為替行の印刷位置と帰属が逆でも、成立する帰属が
        # 1通りだけなら採用する。CF-2: 期首残高2行を二重に数えない。
        # CF-3: 純増減ラベル「増加/(減少)」を特定する。
        def row(label, v):
            return {"kind": "item", "label": label,
                    "key": textblock.label_key(label), "table": 0,
                    "main": True, "prior": v, "current": v,
                    "opening": None}
        rows = [
            row("営業活動によるキャッシュ・フロー", 100),
            row("投資活動によるキャッシュ・フロー", -30),
            row("財務活動によるキャッシュ・フロー", -20),
            row("現金及び現金同等物の増加/(減少)", 50),
            row("現金及び現金同等物の期首残高（連結財政状態計算書計上額）",
                200),
            row("売却目的で保有する資産の振戻額", 5),
            row("現金及び現金同等物の期首残高", 205),
            row("現金及び現金同等物に係る換算差額", -3),
            row("現金及び現金同等物の期末残高", 252),
        ]
        # 増減額は営業+投資+財務のみ、為替は期首+増減+為替=期末側
        # （205+50-3=252）。印刷位置は期首・期末間だが帰属は同じ。
        rows = textblock.classify(rows)
        checks, missing = textblock.cf_identity_checks(rows)
        self.assertEqual(missing, [])
        self.assertTrue(all(c["within"] for c in checks), checks)
        # 為替が純増減に含まれ、印刷位置は期首・期末間の形
        rows2 = [
            row("営業活動によるキャッシュ・フロー", 100),
            row("投資活動によるキャッシュ・フロー", -30),
            row("財務活動によるキャッシュ・フロー", -20),
            row("現金及び現金同等物の増加額", 47),
            row("現金及び現金同等物の期首残高", 200),
            row("現金及び現金同等物に係る換算差額", -3),
            row("現金及び現金同等物の期末残高", 247),
        ]
        rows2 = textblock.classify(rows2)
        checks, missing = textblock.cf_identity_checks(rows2)
        self.assertTrue(all(c["within"] for c in checks), checks)
        # どちらの帰属でも成立しない場合は不合格のまま
        rows2[-1] = row("現金及び現金同等物の期末残高", 260)
        rows2 = textblock.classify(rows2)
        checks, _ = textblock.cf_identity_checks(rows2)
        self.assertTrue(any(c["within"] is False for c in checks), checks)

    def test_cf_continuation_table_without_header(self):
        # CF-4: ヘッダの無い継続表が直前表のレイアウトを継承する
        html = (
            "<table><tr><td colspan='3'>(単位：百万円)</td></tr>"
            "<tr><td></td>"
            "<td>前連結会計年度（自 2024年4月1日 至 2025年3月31日）</td>"
            "<td>当連結会計年度（自 2025年4月1日 至 2026年3月31日）</td></tr>"
            "<tr><td>営業活動によるキャッシュ・フロー</td>"
            "<td>90</td><td>100</td></tr></table>"
            "<table>"
            "<tr><td>投資活動によるキャッシュ・フロー</td>"
            "<td>△30</td><td>△40</td></tr>"
            "<tr><td>財務活動によるキャッシュ・フロー</td>"
            "<td>△20</td><td>△10</td></tr>"
            "<tr><td>現金及び現金同等物の増加額</td>"
            "<td>40</td><td>50</td></tr>"
            "<tr><td>現金及び現金同等物の期首残高</td>"
            "<td>160</td><td>200</td></tr>"
            "<tr><td>現金及び現金同等物の期末残高</td>"
            "<td>200</td><td>250</td></tr></table>")
        el = textblock.etree.fromstring(f"<div>{html}</div>")
        _unit, _dates, rows = textblock.parse_cf_table(el)
        rows = textblock.classify(rows)
        checks, missing = textblock.cf_identity_checks(rows)
        self.assertEqual(missing, [])
        self.assertTrue(all(c["within"] for c in checks), checks)

    def test_anchor_basis_and_variants(self):
        # B5/P3: IFRS書類では別基準（米国基準）の要約事実より
        # IFRS要約を優先する。B4: 資本合計が親会社持分要素で
        # タグ付けされていても資本合計行との一致で通す。
        # P1: 調整後営業利益、P2: 括弧付き売上収益行。
        meta = {"periodStart": "2025-04-01", "periodEnd": "2026-03-31"}
        bs = self._tb_table([
            ["資産", "", ""],
            ["現金及び現金同等物", "60", "62"],
            ["その他資産", "40", "48"],
            ["資産合計", "100", "110"],
            ["負債及び資本", "", ""],
            ["負債", "", ""],
            ["借入金", "45", "50"],
            ["負債合計", "45", "50"],
            ["資本", "", ""],
            ["親会社の所有者に帰属する持分", "50", "55"],
            ["非支配持分", "5", "5"],
            ["資本合計", "55", "60"],
            ["負債及び資本合計", "100", "110"],
        ])
        pl = self._tb_table([
            ["売上収益（酒税込み）", "1,100", "1,200"],
            ["酒税", "△100", "△200"],
            ["売上収益（酒税控除後）", "1,000", "1,000"],
            ["金融収益", "10", "12"],
            ["調整後営業利益", "90", "100"],
            ["営業利益", "80", "95"],
            ["税引前当期純利益", "85", "98"],
        ])
        blocks = {
            "ConsolidatedStatementOfFinancialPositionIFRSTextBlock": bs,
            "ConsolidatedStatementOfIncomeIFRSTextBlock": pl,
        }
        silver = [
            # 米国基準の比較数値（別基準）と IFRS 要約が併存する
            self._summary(
                "jpcrp_cor:TotalAssetsUSGAAPSummaryOfBusinessResults",
                "2026-03-31", "2026-03-31", 999),
            self._summary(
                "jpcrp_cor:TotalAssetsIFRSSummaryOfBusinessResults",
                "2026-03-31", "2026-03-31", 110),
            # 資本合計60が親会社持分要素でタグ付けされている
            self._summary(
                "jpcrp_cor:EquityAttributableToOwnersOfParentIFRS"
                "SummaryOfBusinessResults",
                "2026-03-31", "2026-03-31", 60),
            self._summary(
                "jpcrp_cor:RevenuesUSGAAPSummaryOfBusinessResults",
                "2025-04-01", "2026-03-31", 999),
            self._summary(
                "jpcrp_cor:RevenueIFRSSummaryOfBusinessResults",
                "2025-04-01", "2026-03-31", 1000),
            self._summary(
                "jpcrp_cor:OperatingIncomeLossIFRS"
                "SummaryOfBusinessResults",
                "2025-04-01", "2026-03-31", 100),
            self._summary(
                "jpcrp_cor:ProfitLossBeforeTaxIFRS"
                "SummaryOfBusinessResults",
                "2025-04-01", "2026-03-31", 98),
        ]
        statements, report = textblock.generate_textblock_statements(
            self._tb_zip(blocks), silver, meta)
        self.assertEqual(report["BS"]["status"], "ok", report)
        self.assertEqual(report["PL"]["status"], "ok", report)
        self.assertIn("BS", statements)
        self.assertIn("PL", statements)

    def test_pl_no_revenue_alt_anchor(self):
        # P7: 収益行も収益要約事実も無く、金融収益だけがある場合は
        # 税引前損失アンカーの一致で代替を認める
        meta = {"periodStart": "2025-04-01", "periodEnd": "2026-03-31"}
        pl = self._tb_table([
            ["研究開発費", "200", "300"],
            ["一般管理費", "50", "60"],
            ["金融収益", "10", "12"],
            ["営業損失", "△240", "△348"],
            ["税引前当期損失", "△240", "△348"],
        ])
        blocks = {"ConsolidatedStatementOfIncomeIFRSTextBlock": pl}
        silver = [
            self._summary(
                "jpcrp_cor:ProfitLossBeforeTaxIFRS"
                "SummaryOfBusinessResults",
                "2025-04-01", "2026-03-31", -348),
            self._summary(
                "jpcrp_cor:OperatingIncomeLossIFRS"
                "SummaryOfBusinessResults",
                "2025-04-01", "2026-03-31", -348),
        ]
        _statements, report = textblock.generate_textblock_statements(
            self._tb_zip(blocks), silver, meta)
        self.assertEqual(report["PL"]["status"], "ok", report)

    def test_segment_reconciliation_variants(self):
        # SEG-M1: 先頭行「セグメント利益」を報告セグメント計として読む
        raw = [
            ["利益", "前連結会計年度（百万円）", "当連結会計年度（百万円）"],
            ["セグメント利益", "23,783", "23,779"],
            ["セグメント間取引消去", "△103", "1"],
            ["その他", "△603", "△1,561"],
            ["連結損益計算書の経常利益", "23,077", "22,219"],
        ]
        parsed, skipped = generator.parse_segment_reconciliation_table(raw)
        self.assertEqual(skipped, 0)
        self.assertEqual(parsed[0]["segment_total"],
                         {1: 23_783_000_000, 0: 23_779_000_000})
        # SEG-M2: 合体行を2行に分けて読む
        raw = [
            ["売上高", "前連結会計年度（百万円）",
             "当連結会計年度（百万円）"],
            ["報告セグメント計 本社管理部門及び各報告セグメント間の"
             "相殺消去", "21 -", "41 △17"],
            ["連結財務諸表の売上高", "21", "23"],
        ]
        parsed, skipped = generator.parse_segment_reconciliation_table(raw)
        self.assertEqual(skipped, 0)
        self.assertEqual(parsed[0]["segment_total"],
                         {1: 21_000_000, 0: 41_000_000})
        self.assertEqual(parsed[0]["items"][0]["values"],
                         {1: None, 0: -17_000_000})
        # SEG-C: 内訳行が続く行の括弧付き計上額は内訳金額として読む
        raw = [
            ["", "報告セグメント計", "その他", "調整額",
             "連結財務諸表計上額"],
            ["", "前連結会計年度（百万円）", "前連結会計年度（百万円）",
             "前連結会計年度（百万円）", "前連結会計年度（百万円）"],
            ["特別損失", "248", "-", "△233", "(14)"],
            ["（関係会社株式評価損）", "164", "-", "△149", "(14)"],
            ["（抱合せ株式消滅差損）", "83", "-", "△83", "(―)"],
        ]
        parsed, skipped = generator.parse_segment_reconciliation_table(raw)
        self.assertEqual(skipped, 0)
        by_label = {p["metric_label"]: p for p in parsed}
        self.assertEqual(by_label["特別損失"]["consolidated"],
                         {1: 14_000_000})

    def test_combined_income_block_absent(self):
        # PL-1: 損益・包括利益合併要素で表も金額も無ければ absent
        path = self._tb_zip({
            "ConsolidatedStatementOfIncomeAndConsolidatedStatementOf"
            "ComprehensiveIncomeTextBlock":
                "<p>連結損益計算書は作成しておりません。</p>",
        })
        blocks = textblock.load_statement_blocks(path)
        self.assertIn("PL", blocks)
        self.assertTrue(textblock._block_absent(blocks["PL"][1]))

    def _se_parsed(self, cols, rows):
        comps = {}
        for j, (key, group) in enumerate(cols, start=1):
            comps[j] = {"key": key, "label_ja": key, "span": None,
                        "col": j, "group_key": group,
                        "group_label": group, "bare": None}
        data = [{"label": label, "key": textblock.label_key(label),
                 "values": {j + 1: v for j, v in enumerate(vals)}}
                for label, vals in rows]
        return {"unit_mult": 1_000_000, "components": comps,
                "data_rows": data, "width": len(cols) + 1}

    def _se_verify(self, parsed):
        roles = textblock._se_column_roles(parsed)
        return roles, textblock._se_verify_period(
            parsed, roles, parsed["data_rows"])["failures"]

    def test_se_cumulative_oci_and_parent_without_total(self):
        # SE-1: 累積その他の包括利益の小計列と「合計」なし親会社持分列
        parsed = self._se_parsed(
            [("資本金", None), ("利益剰余金", None),
             ("売却可能金融資産評価損益", None),
             ("在外営業活動体の換算損益", None),
             ("累積その他の包括利益", None),
             ("親会社の所有者に帰属する持分", None),
             ("非支配持分", None), ("資本合計", None)],
            [("期首残高", [10, 50, 2, 3, 5, 65, 5, 70]),
             ("当期利益", [None, 10, None, None, None, 10, None, 10]),
             ("その他の包括利益", [None, None, 1, -1, 0, 0, None, 0]),
             ("期末残高", [10, 60, 3, 2, 5, 75, 5, 80])])
        roles, failures = self._se_verify(parsed)
        self.assertEqual(failures, [])
        self.assertEqual(roles["equity"], 6)
        self.assertIn(5, roles["group_totals"])
        self.assertEqual(parsed["components"][5]["members"], [3, 4])

    def test_se_subtotal_sign_note_and_increase_row(self):
        # SE-2: 「当期包括損失合計（△）」を小計行として畳む
        # SE-6: 「当期増減額」行を期間総変動の小計として畳む
        parsed = self._se_parsed(
            [("利益剰余金", None), ("株主資本合計", None),
             ("資本合計", None)],
            [("期首残高", [100, 100, 100]),
             ("当期損失", [-10, -10, -10]),
             ("その他の包括損失", [-4, -4, -4]),
             ("当期包括損失合計（△）", [-14, -14, -14]),
             ("配当金", [-3, -3, -3]),
             ("所有者との取引額合計", [-3, -3, -3]),
             ("当期増減額", [-17, -17, -17]),
             ("期末残高", [83, 83, 83])])
        _roles, failures = self._se_verify(parsed)
        self.assertEqual(failures, [])

    def test_se_single_member_group_total(self):
        # SE-5: 単一構成列のグループ小計列
        parsed = self._se_parsed(
            [("資本金", None),
             ("売却可能金融資産", "その他の資本の構成要素"),
             ("その他の資本の構成要素合計", "その他の資本の構成要素"),
             ("株主資本合計", None), ("資本合計", None)],
            [("期首残高", [10, 5, 5, 15, 15]),
             ("その他の包括利益", [None, 2, 2, 2, 2]),
             ("期末残高", [10, 7, 7, 17, 17])])
        parsed["components"][3]["members"] = [2]
        roles, failures = self._se_verify(parsed)
        self.assertEqual(failures, [])
        self.assertIn(3, roles["group_totals"])

    def _se_element(self, tables):
        html = "<div>" + "".join(
            "<table>" + "".join(
                "<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>"
                for row in table) + "</table>"
            for table in tables) + "</div>"
        return textblock.etree.fromstring(html)

    def test_se_stacked_column_split_table(self):
        # SE-8: 列分割2表が単一 table に縦積みされた様式
        rows = [
            ["", "注記", "資本金", "利益剰余金"],
            ["2016年1月1日残高", "", "10", "5"],
            ["当期利益", "", "－", "3"],
            ["2016年12月31日残高", "", "10", "8"],
            ["", "", "", ""],
            ["", "注記", "株主資本合計", "資本合計"],
            ["2016年1月1日残高", "", "15", "15"],
            ["当期利益", "", "3", "3"],
            ["2016年12月31日残高", "", "18", "18"],
        ]
        se = textblock.parse_se(self._se_element([rows]),
                                ["(単位：百万円)"])
        self.assertEqual(len(se["periods"]), 2)

    def test_se_transposed_unit_only_small_table(self):
        # SE-9: 転置様式の前に置かれた単位だけの小表を除外する
        rows = [
            ["", "注記", "前連結会計年度（自 2016年4月1日 至 2017年3月31日）",
             "当連結会計年度（自 2017年4月1日 至 2018年3月31日）"],
            ["資本金", "", "", ""],
            ["期首残高", "", "10", "10"],
            ["期末残高", "", "10", "10"],
            ["利益剰余金", "", "", ""],
            ["期首残高", "", "5", "8"],
            ["当期利益", "", "3", "2"],
            ["期末残高", "", "8", "10"],
            ["株主資本合計", "", "18", "20"],
            ["資本合計", "", "18", "20"],
        ]
        unit_table = [["（単位：百万円）"]]
        se = textblock.parse_se(
            self._se_element([unit_table, rows]), [])
        self.assertTrue(se.get("transposed"))
        self.assertEqual(
            textblock._se_verify_transposed(se)["failures"], [])
