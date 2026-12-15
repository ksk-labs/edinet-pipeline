"""連結注記テキストブロック解析（米国基準・旧様式 IFRS）の回帰テスト。"""
import ast
import os
import re
import unittest

from pipeline.statements import notesblock, textblock


def _block(body):
    return textblock.etree.fromstring(f"<div>{body}</div>")


def _table(rows):
    trs = "".join(
        "<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>"
        for row in rows)
    return f"<div><table>{trs}</table></div>"


def _parse(body, **kwargs):
    return notesblock.parse_notes_block(
        _block(body),
        "jpcrp_cor:NotesToConsolidatedFinancialStatementsIFRSTextBlock",
        **kwargs)


SEG_TABLE = [
    ["", "事業A", "事業B", "計", "その他", "調整額", "連結"],
    ["売上高", "100", "50", "150", "10", "△5", "155"],
    ["営業利益", "20", "10", "30", "1", "△2", "29"],
]


class NotesBlockSegmentTest(unittest.TestCase):
    def test_basic_segment_table(self):
        body = ("<p>1．作成の基礎</p><p>本文です。</p>"
                "<p>2．セグメント情報</p><p>当連結会計年度</p>"
                "<p>（単位：百万円）</p>" + _table(SEG_TABLE)
                + "<p>3．現金及び現金同等物</p>"
                + _table([["", "金額"], ["現金", "10"]]))
        result = _parse(body)
        self.assertEqual(len(result["segments"]), 1)
        seg = result["segments"][0]
        self.assertEqual(
            [c["role"] for c in seg["columns"]],
            ["segment", "segment", "total", "other", "adjust",
             "consolidated"])
        self.assertEqual(seg["rows"][0]["values"][0][-1], 155_000_000)
        self.assertFalse(result["single_segment"])

    def test_identity_failure_withholds_values(self):
        bad = [row[:] for row in SEG_TABLE]
        bad[1][-1] = "999"
        body = ("<p>1．セグメント情報</p><p>当連結会計年度</p>"
                "<p>（単位：百万円）</p>" + _table(bad))
        result = _parse(body)
        self.assertEqual(result["segments"], [])
        self.assertIn("SEGMENT_TEXTBLOCK_VERIFY_FAILED:identity",
                      result["problems"])

    def test_single_segment_and_region_table_to_notes(self):
        body = ("<p>1．セグメント情報</p>"
                "<p>当社は単一の報告セグメントであります。</p>"
                "<p>地域別情報</p><p>（単位：百万円）</p>"
                + _table([["", "日本", "海外", "合計"],
                          ["売上高", "60", "40", "100"]]))
        result = _parse(body)
        self.assertTrue(result["single_segment"])
        self.assertEqual(result["segments"], [])
        tables = [t for n in result["notes"] for s in n["sections"]
                  for t in s["tables"]]
        self.assertEqual(len(tables), 1)

    def test_transposed_metric_tables_with_dates(self):
        body = ("<p>注4．セグメント情報</p><p>売上収益</p>"
                + _table([["", "", "（単位：百万円）"],
                          ["", "2016年3月31日", "2017年3月31日"],
                          ["事業A", "90", "100"],
                          ["事業B", "40", "50"],
                          ["その他", "5", "10"],
                          ["小計", "135", "160"],
                          ["全社及び消去", "△5", "△5"],
                          ["合計", "130", "155"]]))
        result = _parse(body)
        self.assertEqual(len(result["segments"]), 1)
        seg = result["segments"][0]
        self.assertEqual(seg["rows"][0]["label_ja"], "売上収益")
        self.assertEqual(seg["rows"][0]["values"][0][-1], 155_000_000)
        self.assertEqual(seg["rows"][0]["values"][1][-1], 130_000_000)

    def test_column_split_tables_join(self):
        body = ("<p>1．セグメント情報</p><p>当連結会計年度</p>"
                + _table([["", "事業A （百万円）", "事業B （百万円）"],
                          ["売上高", "100", "50"]])
                + _table([["", "事業C （百万円）", "調整額 （百万円）",
                           "連結 （百万円）"],
                          ["売上高", "10", "△5", "155"]]))
        result = _parse(body)
        self.assertEqual(len(result["segments"]), 1)
        self.assertEqual(len(result["segments"][0]["columns"]), 5)

    def test_stacked_tables_in_one_physical_table(self):
        rows = [["", "事業A", "事業B", "計", "連結"],
                ["売上高", "90", "40", "130", "130"],
                ["", "事業A", "事業B", "計", "連結"],
                ["売上高", "100", "50", "150", "150"]]
        # 1物理表に積まれた前・当表は見出しの繰り返しで割る
        body = ("<p>1．セグメント情報</p><p>当連結会計年度</p>"
                "<p>（単位：百万円）</p>" + _table(rows))
        result = _parse(body)
        # 期間文脈が同じ積み重ねは別表として2表出る（数値は落とさない）
        self.assertEqual(len(result["segments"]), 2)
        values = sorted(seg["rows"][0]["values"][0][-1]
                        for seg in result["segments"])
        self.assertEqual(values, [130_000_000, 150_000_000])

    def test_anchor_mismatch_withholds(self):
        body = ("<p>1．セグメント情報</p><p>当連結会計年度</p>"
                "<p>（単位：百万円）</p>" + _table(SEG_TABLE))
        anchors = [{"label_ja": "売上高", "period_idx": 0,
                    "value": 999_000_000}]
        result = _parse(body, anchors=anchors)
        self.assertEqual(result["segments"], [])
        self.assertIn("SEGMENT_TEXTBLOCK_VERIFY_FAILED:anchor",
                      result["problems"])

    def test_unit_unknown_and_strict_grammar_withhold(self):
        body = ("<p>1．セグメント情報</p><p>当連結会計年度</p>"
                + _table(SEG_TABLE))
        result = _parse(body)
        self.assertEqual(result["segments"], [])
        self.assertIn("SEGMENT_TEXTBLOCK_VERIFY_FAILED:unit_unknown",
                      result["problems"])
        bad = [row[:] for row in SEG_TABLE]
        bad[1][1] = "100 50"
        body = ("<p>1．セグメント情報</p><p>当連結会計年度</p>"
                "<p>（単位：百万円）</p>" + _table(bad))
        result = _parse(body)
        self.assertEqual(result["segments"], [])
        self.assertIn("SEGMENT_TEXTBLOCK_VERIFY_FAILED:strict_grammar",
                      result["problems"])

    def test_notes_general_table_and_count_unit(self):
        body = ("<p>1．株式</p>"
                + _table([["", "株式数（株）"],
                          ["発行済株式数", "1,000"]])
                + "<p>2．セグメント情報</p>"
                "<p>当社は単一セグメントであります。</p>")
        result = _parse(body)
        tables = [t for n in result["notes"] for s in n["sections"]
                  for t in s["tables"]]
        self.assertEqual(tables[0]["columns"][1]["kind"], "count")
        self.assertEqual(tables[0]["rows"][0]["cells"][1], 1000)


class RoleRegexTest(unittest.TestCase):
    def _pattern(self, name):
        src_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "pipeline", "statements", "extractors", "pre_tree.py")
        with open(src_path, encoding="utf-8") as fh:
            tree = ast.parse(fh.read())
        return next(
            eval(compile(ast.Expression(node.value), src_path, "eval"),
                 {"re": re})
            for node in tree.body
            if isinstance(node, ast.Assign)
            and getattr(node.targets[0], "id", "") == name)

    def test_segment_role_all_period_forms(self):
        pattern = self._pattern("SEG_ROLE_RE")
        uris = [
            "http://x/role/jpcrp/rol_NotesSegmentInformationEtc"
            "ConsolidatedFinancialStatements-01",
            "http://x/role/jpcrp/rol_NotesSegmentInformationEtc"
            "QuarterlyConsolidatedFinancialStatements-01",
            "http://x/role/jpcrp/rol_NotesSegmentInformationEtc"
            "SemiAnnualConsolidatedFinancialStatements-01",
            "http://x/role/jpcrp/rol_NotesSegmentInformationEtc"
            "Type1SemiAnnualConsolidatedFinancialStatements-01",
            "http://x/role/jpigp/rol_NotesSegmentInformation"
            "ConsolidatedFinancialStatementsIFRS-01",
            "http://x/role/jpigp/rol_NotesSegmentInformation"
            "CondensedQuarterlyConsolidatedFinancialStatementsIFRS-01",
            "http://x/role/jpigp/rol_NotesSegmentInformation"
            "CondensedSemiAnnualConsolidatedFinancialStatementsIFRS-01",
        ]
        for uri in uris:
            self.assertEqual(pattern.search(uri).groups(),
                             ("Consolidated", "01"), uri)

    def test_jpcrp_note_period_roles_surface(self):
        pattern = self._pattern("JPCRP_NOTE_PERIOD_ROLE_RE")
        for form in ("Quarterly", "SemiAnnual", "Type1SemiAnnual"):
            uri = (f"http://x/role/jpcrp/rol_Notes{form}"
                   "ConsolidatedBalanceSheet")
            self.assertIsNotNone(pattern.search(uri), uri)
        annual = "http://x/role/jpcrp/rol_NotesConsolidatedBalanceSheet"
        self.assertIsNone(pattern.search(annual))


class SeColumnRolesFesoTest(unittest.TestCase):
    def test_group_member_leaf_is_not_inferred_as_subtotal(self):
        # 既存グループ小計（その他の資本の構成要素合計）の構成列である
        # leaf 列は、直前列の和と偶然一致しても小計列にしない
        cols = [("資本金", None), ("利益剰余金", None),
                ("在外換算差額", "その他の資本の構成要素"),
                ("確定給付再測定", "その他の資本の構成要素"),
                ("その他の資本の構成要素合計", "その他の資本の構成要素"),
                ("株主資本合計", None), ("非支配持分", None),
                ("資本合計", None)]
        comps = {}
        for j, (key, group) in enumerate(cols, start=1):
            comps[j] = {"key": key, "label_ja": key, "span": None,
                        "col": j, "group_key": group,
                        "group_label": group, "bare": None}
        comps[5]["members"] = [3, 4]
        rows = [("期首残高", [100, 50, 10, 5, 15, 165, 20, 185]),
                ("当期利益", [None, 10, None, None, None, 10, None, 10]),
                ("期末残高", [100, 60, 10, 5, 15, 175, 20, 195])]
        data = [{"label": label, "key": textblock.label_key(label),
                 "values": {j + 1: v for j, v in enumerate(vals)}}
                for label, vals in rows]
        parsed = {"unit_mult": 1_000_000, "components": comps,
                  "data_rows": data, "width": len(cols) + 1}
        roles = textblock._se_column_roles(parsed)
        self.assertEqual(roles["group_totals"], [5])
        self.assertIn(4, roles["leaves"])


if __name__ == "__main__":
    unittest.main()
