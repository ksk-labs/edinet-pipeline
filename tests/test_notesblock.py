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
        # 外貨単位の金額見出しは列ラベルに残す（空文字にしない）。
        # 円単位の見出しは円換算係数として保持されるため落としてよい
        body = ("<p>1．注記</p><p>（単位：百万円）</p>"
                + _table([["", "金額（千USD）"],
                          ["現金", "100"], ["預金", "50"],
                          ["合計", "150"]])
                + "<p>2．セグメント情報</p>"
                "<p>当社は単一セグメントであります。</p>")
        result = _parse(body)
        tables = [t for n in result["notes"] for s in n["sections"]
                  for t in s["tables"]]
        self.assertEqual(tables[0]["columns"][1]["label_ja"],
                         "金額（千USD）")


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

    def _se_parsed(self, cols, rows, members=None):
        comps = {}
        for j, (key, group) in enumerate(cols, start=1):
            comps[j] = {"key": key, "label_ja": key, "span": None,
                        "col": j, "group_key": group,
                        "group_label": group, "bare": None}
        if members:
            for j, ms in members.items():
                comps[j]["members"] = ms
        data = [{"label": label, "key": textblock.label_key(label),
                 "values": {j + 1: v for j, v in enumerate(vals)}}
                for label, vals in rows]
        return {"unit_mult": 1_000_000, "components": comps,
                "data_rows": data, "width": len(cols) + 1}

    def test_group_member_leaf_without_members(self):
        # S8: members 未確定でもグループ見出しから構成列を特定する
        cols = [("資本金", None), ("利益剰余金", None),
                ("在外換算差額", "その他の資本の構成要素"),
                ("確定給付再測定", "その他の資本の構成要素"),
                ("その他の資本の構成要素合計", "その他の資本の構成要素"),
                ("株主資本合計", None), ("非支配持分", None),
                ("資本合計", None)]
        rows = [("期首残高", [100, 50, 10, 5, 15, 165, 20, 185]),
                ("期末残高", [100, 60, 10, 5, 15, 175, 20, 195])]
        roles = textblock._se_column_roles(self._se_parsed(cols, rows))
        self.assertIn(4, roles["leaves"])
        self.assertNotIn(4, roles["group_totals"])

    def test_legit_nested_subtotal_column(self):
        # S8 回帰: 正当な入れ子小計列（累計額）は小計として扱う
        cols = [("資本金", None), ("利益剰余金", None),
                ("在外換算差額", "その他の資本の構成要素"),
                ("確定給付再測定", "その他の資本の構成要素"),
                ("その他の包括利益累計額", "その他の資本の構成要素"),
                ("株主資本合計", None), ("非支配持分", None),
                ("資本合計", None)]
        rows = [("期首残高", [100, 50, 10, 5, 15, 165, 20, 185]),
                ("期末残高", [100, 60, 12, 6, 18, 178, 20, 198])]
        roles = textblock._se_column_roles(self._se_parsed(cols, rows))
        self.assertIn(5, roles["group_totals"])
        self.assertNotIn(5, roles["leaves"])


class NotesBlockReviewFixTest(unittest.TestCase):
    """PR #89 レビューの再現入力を故障ケースとして固定する。"""

    def _tables(self, result):
        return [t for n in result["notes"] for s in n["sections"]
                for t in s["tables"]]

    def test_prior_current_unit_mismatch_withholds(self):
        # M1: 前期千円・当期百万円の同形表は結合せず数値を出さない
        body = ("<p>1．セグメント情報</p><p>前連結会計年度</p>"
                "<p>（単位：千円）</p>" + _table(SEG_TABLE)
                + "<p>当連結会計年度</p><p>（単位：百万円）</p>"
                + _table(SEG_TABLE))
        result = _parse(body)
        self.assertEqual(result["segments"], [])
        self.assertIn("SEGMENT_TEXTBLOCK_VERIFY_FAILED:unit_mismatch",
                      result["problems"])

    def test_column_split_unit_mismatch_withholds(self):
        # M1: 左千円・右百万円の列分割表は結合しない
        body = ("<p>1．セグメント情報</p><p>当連結会計年度</p>"
                + _table([["", "事業A （千円）", "事業B （千円）"],
                          ["売上高", "100", "50"]])
                + _table([["", "事業C （百万円）", "調整額 （百万円）",
                           "連結 （百万円）"],
                          ["売上高", "10", "△5", "155"]]))
        result = _parse(body)
        self.assertEqual(result["segments"], [])
        self.assertIn("SEGMENT_TEXTBLOCK_VERIFY_FAILED:unit_mismatch",
                      result["problems"])

    def test_row_join_unit_mismatch_withholds(self):
        # M1: 同じ列の表の行結合でも単位一致が必須
        left = [["", "事業A", "事業B", "計", "連結"],
                ["売上高", "100", "50", "150", "150"]]
        right = [["", "事業A", "事業B", "計", "連結"],
                 ["営業利益", "20", "10", "30", "30"]]
        body = ("<p>1．セグメント情報</p><p>当連結会計年度</p>"
                "<p>（単位：千円）</p>" + _table(left)
                + "<p>（単位：百万円）</p>" + _table(right))
        result = _parse(body)
        self.assertEqual(result["segments"], [])
        self.assertIn("SEGMENT_TEXTBLOCK_VERIFY_FAILED:unit_mismatch",
                      result["problems"])

    def test_single_segment_negation_and_unrelated(self):
        # M3: 否定文・無関係な文では single_segment を立てない
        for phrase in ("当社のセグメントは単一ではなく、複数であります。",
                       "単一の事業年度における表示であります。",
                       # 否定形全般（述語の否定・二重否定）では立てない
                       "当社は単一の事業セグメントとなっておりません。",
                       "当社は単一の報告セグメントではありません。",
                       "当社の報告セグメントは1つではありません。",
                       "当社のセグメントは『事業A』のみではありません。",
                       "当社のセグメントは「事業A」のみではありません。",
                       "区分すべきセグメントが存在しないわけでは"
                       "ありません。",
                       "複数の事業セグメントを有していないわけでは"
                       "ありません。",
                       # 「とは違」系・読点で切れる述語・汎用「ず」形
                       "当社は単一の報告セグメントとは違います。",
                       "当社は単一の報告セグメントとは、いえません。",
                       "当社は単一の報告セグメントとは言い切れず、"
                       "複数であります。",
                       "当社は単一の報告セグメントに当たらず、"
                       "複数であります。",
                       "当社は単一の報告セグメントとは認められず、"
                       "複数であります。",
                       "当社のセグメントは1つとは違います。",
                       "当社の報告セグメントは1つとは違います。",
                       # 対比・過去・仮定の述語では立てない
                       "当社は単一の報告セグメントとは別であります。",
                       "当社は単一の報告セグメントとは程遠い状況です。",
                       "従来は単一の報告セグメントでありましたが、"
                       "当期より複数のセグメントとなっております。",
                       "当社は単一の報告セグメントであったため、"
                       "前期は記載を省略しておりました。",
                       "単一の報告セグメントである場合には"
                       "記載を省略します。",
                       # 動詞句を挟む過去進行形・読点前の過去・
                       # 仮定標識・仮定述語・対比一般論
                       "当社は単一の報告セグメントで運営して"
                       "おりました。",
                       "当社は単一の報告セグメントとして事業を"
                       "営んでおりました。",
                       "当社は単一の報告セグメントで事業を"
                       "行っておりました。",
                       "当社は単一の報告セグメントとして運営して"
                       "まいりました。",
                       "前期は、当社は単一の報告セグメントで"
                       "あります。",
                       "従来、当社は単一の報告セグメントで"
                       "あります。",
                       "前連結会計年度においては、当社は単一の"
                       "報告セグメントであります。",
                       "仮に、当社は単一の報告セグメントで"
                       "あります。",
                       "もしも、当社は単一の報告セグメントで"
                       "あります。",
                       "当社は単一の報告セグメントであると仮定"
                       "すれば、記載を省略します。",
                       "単一の報告セグメントに比べて、複数"
                       "セグメントの場合は記載が増えます。",
                       # 過去期間の主題（相対期間・経過時間・起点）
                       "前々期は、当社は単一の報告セグメントで"
                       "あります。",
                       "昨期は、当社は単一の報告セグメントで"
                       "あります。",
                       "創業当初は、当社は単一の報告セグメントで"
                       "あります。",
                       "数年前は、当社は単一の報告セグメントで"
                       "あります。",
                       # 動詞句を挟む仮定・条件形
                       "当社は単一の報告セグメントとみなした"
                       "場合に限り、記載を省略します。",
                       "当社は単一の報告セグメントであるものと"
                       "して扱う場合には、記載を省略します。",
                       # 未来の期間・予定・見込みの述語
                       "来期から当社は単一の報告セグメントと"
                       "なります。",
                       "次期以降、当社は単一の報告セグメントに"
                       "なる予定であります。",
                       "将来的に当社は単一の報告セグメントと"
                       "なる見込みであります。",
                       # 主語が他者・見かけの述語
                       "他社は単一の報告セグメントでありますが、"
                       "当社は複数の事業を営んでおります。",
                       "当社は単一の報告セグメントであるかの"
                       "ように見えますが、実際は複数の事業を"
                       "営んでおります。",
                       # 前提・近似・他者との比較・区分記載・多角化
                       "単一の報告セグメントを前提とした場合の"
                       "参考情報を記載しております。",
                       "当社は単一の報告セグメントに近い事業構成で"
                       "ありますが、複数のセグメントに区分して"
                       "おります。",
                       "当社はほぼ単一の報告セグメントでありますが、"
                       "重要性の観点から区分して記載しております。",
                       "単一の報告セグメントである企業と比較して、"
                       "当社は事業が多角化しております。",
                       "おおむね単一の報告セグメントでありますが、"
                       "区分して表示しております。"):
            body = ("<p>1．セグメント情報</p><p>" + phrase + "</p>")
            result = _parse(body)
            self.assertFalse(result["single_segment"], phrase)
            self.assertIn("SEGMENT_TEXTBLOCK_NOT_FOUND",
                          result["problems"], phrase)
        # セグメント節の外の言及でも立てない
        body = ("<p>1．作成の基礎</p>"
                "<p>当社は単一の報告セグメントであります。</p>"
                "<p>2．セグメント情報</p><p>本文です。</p>")
        self.assertFalse(_parse(body)["single_segment"])

    def test_single_segment_not_set_when_table_failed(self):
        # M3: 検算失敗表がある場合は言及があっても単一としない
        bad = [row[:] for row in SEG_TABLE]
        bad[1][-1] = "999"
        body = ("<p>1．セグメント情報</p>"
                "<p>当社は単一の報告セグメントであります。</p>"
                "<p>当連結会計年度</p><p>（単位：百万円）</p>"
                + _table(bad))
        result = _parse(body)
        self.assertFalse(result["single_segment"])
        self.assertIn("SEGMENT_TEXTBLOCK_VERIFY_FAILED:identity",
                      result["problems"])

    def test_notes_broken_amount_cell_withholds(self):
        # M4: 金額列の壊れたセルは文字列で素通ししない
        for broken in ("23,099-", "100 50"):
            body = ("<p>1．注記</p><p>（単位：百万円）</p>"
                    + _table([["", "金額"],
                              ["現金", "10"],
                              ["預金", broken],
                              ["債券", "20"]])
                    + "<p>2．セグメント情報</p>"
                    "<p>当社は単一セグメントであります。</p>")
            result = _parse(body)
            self.assertEqual(self._tables(result), [], broken)
            self.assertTrue(any(
                p.endswith(":strict_grammar")
                for p in result["problems"]), result["problems"])

    def test_notes_year_column_and_year_header(self):
        # M4: 満期年度列の年を金額にせず、見出しの年をデータにしない
        body = ("<p>1．注記</p><p>（単位：百万円）</p>"
                + _table([["", "満期年度", "金額"],
                          ["社債", "2030", "100"]])
                + _table([["", "2016", "2017"],
                          ["現金", "10", "20"]])
                + "<p>2．セグメント情報</p>"
                "<p>当社は単一セグメントであります。</p>")
        result = _parse(body)
        tables = self._tables(result)
        self.assertEqual(tables[0]["columns"][1]["kind"], "count")
        self.assertEqual(tables[0]["rows"][0]["cells"][1], 2030)
        self.assertEqual(tables[0]["rows"][0]["cells"][2], 100_000_000)
        self.assertEqual(
            [c["label_ja"] for c in tables[1]["columns"][1:]],
            ["2016", "2017"])
        self.assertEqual(len(tables[1]["rows"]), 1)

    def test_notes_stack_check_all_methods_fail_closed(self):
        # M5: 資産合計が積み上げと合わない表は数値を出さない
        body = ("<p>1．注記</p><p>（単位：百万円）</p>"
                + _table([["", "金額"],
                          ["流動資産", "100"],
                          ["固定資産", "50"],
                          ["資産合計", "999"]])
                + "<p>2．セグメント情報</p>"
                "<p>当社は単一セグメントであります。</p>")
        result = _parse(body)
        self.assertEqual(self._tables(result), [])
        self.assertTrue(any(p.endswith(":stack_check")
                            for p in result["problems"]))

    def test_extra_period_column_reason_coded(self):
        # M6: 移行日列がある転置表は理由コードで残す
        body = ("<p>1．セグメント情報</p><p>売上収益</p>"
                "<p>（単位：百万円）</p>"
                + _table([["", "移行日", "前連結会計年度",
                           "当連結会計年度"],
                          ["事業A", "80", "90", "100"],
                          ["事業B", "30", "40", "50"],
                          ["小計", "110", "130", "150"],
                          ["合計", "110", "130", "150"]]))
        result = _parse(body)
        self.assertIn("SEGMENT_TEXTBLOCK_VERIFY_FAILED:extra_period",
                      result["problems"])

    def test_amount_unit_cells_not_dropped(self):
        # M6: 期間×指標転置型の単位つき金額を落とさない
        body = ("<p>1．セグメント情報</p><p>（単位：百万円）</p>"
                + _table([["", "前連結会計年度", "前連結会計年度",
                           "当連結会計年度", "当連結会計年度"],
                          ["", "売上高", "減価償却費", "売上高",
                           "減価償却費"],
                          ["事業A", "90", "8百万円", "100", "10百万円"],
                          ["事業B", "40", "4百万円", "50", "5百万円"],
                          ["計", "130", "12百万円", "150", "15百万円"],
                          ["調整額", "△5", "0", "△5", "0"],
                          ["連結", "125", "12百万円", "145", "15百万円"]]))
        result = _parse(body)
        self.assertEqual(len(result["segments"]), 1, result["problems"])
        rows = {r["label_ja"]: r for r in result["segments"][0]["rows"]}
        self.assertEqual(rows["減価償却費"]["values"][0][-1], 15_000_000)

    def test_unit_inheritance_stops_at_section(self):
        # S1: 前の節の単位を次の節へ継承しない
        body = ("<p>1．注記</p><p>（単位：千円）</p>"
                + _table([["", "金額"], ["現金", "10"]])
                + "<p>2．セグメント情報</p><p>当連結会計年度</p>"
                + _table(SEG_TABLE))
        result = _parse(body)
        self.assertEqual(result["segments"], [])
        self.assertIn("SEGMENT_TEXTBLOCK_VERIFY_FAILED:unit_unknown",
                      result["problems"])

    def test_anchor_ambiguous_candidates_withhold(self):
        # S2: 同名本体行の値が食い違う場合は any-match で通さない
        body = ("<p>1．セグメント情報</p><p>当連結会計年度</p>"
                "<p>（単位：百万円）</p>" + _table(SEG_TABLE))
        anchors = [
            {"label_ja": "売上高", "period_idx": 0,
             "value": 155_000_000},
            {"label_ja": "売上高", "period_idx": 0,
             "value": 999_000_000},
        ]
        result = _parse(body, anchors=anchors)
        self.assertEqual(result["segments"], [])
        self.assertIn("SEGMENT_TEXTBLOCK_VERIFY_FAILED:anchor",
                      result["problems"])

    def test_anchor_exact_label_preferred_over_synonym(self):
        # 当期純利益と親会社帰属分は定義の違う同義群。同名の
        # 本体行がある場合はそれだけと照合し、親会社帰属分の
        # 値の違いで不合格にしない（印刷値=本体値の実例型）
        rows = [SEG_TABLE[0], SEG_TABLE[1],
                ["当期純利益", "", "", "", "", "", "40"]]
        body = ("<p>1．セグメント情報</p><p>当連結会計年度</p>"
                "<p>（単位：百万円）</p>" + _table(rows))
        anchors = [
            {"label_ja": "売上高", "period_idx": 0,
             "value": 155_000_000},
            {"label_ja": "当期純利益", "period_idx": 0,
             "value": 40_000_000},
            {"label_ja": "親会社の所有者に帰属する当期純利益",
             "period_idx": 0, "value": 37_000_000},
        ]
        result = _parse(body, anchors=anchors)
        self.assertEqual(len(result["segments"]), 1,
                         result["problems"])
        # 同名が無く同義行どうしが食い違う場合は従来どおり止める
        anchors = anchors[1:]
        rows[2][0] = "セグメント資産"
        body = ("<p>1．セグメント情報</p><p>当連結会計年度</p>"
                "<p>（単位：百万円）</p>" + _table(rows))
        anchors = [
            {"label_ja": "資産合計", "period_idx": 0,
             "value": 40_000_000},
            {"label_ja": "総資産", "period_idx": 0,
             "value": 41_000_000},
        ]
        result = _parse(body, anchors=anchors)
        self.assertEqual(result["segments"], [])
        self.assertIn("SEGMENT_TEXTBLOCK_VERIFY_FAILED:anchor",
                      result["problems"])

    def test_period_sentence_does_not_set_period(self):
        # S3: 比較の文で後続表を前期にしない
        body = ("<p>1．セグメント情報</p>"
                "<p>前連結会計年度と比較しております。</p>"
                "<p>（単位：百万円）</p>" + _table(SEG_TABLE))
        result = _parse(body)
        self.assertEqual(result["segments"], [])
        self.assertIn("SEGMENT_TEXTBLOCK_VERIFY_FAILED:period_unknown",
                      result["problems"])

    def test_single_term_token_period_unknown(self):
        # S3: 第N期が1件だけの表は当期と推測しない
        body = ("<p>1．セグメント情報</p><p>第50期</p>"
                "<p>（単位：百万円）</p>" + _table(SEG_TABLE))
        result = _parse(body)
        self.assertEqual(result["segments"], [])
        self.assertIn("SEGMENT_TEXTBLOCK_VERIFY_FAILED:period_unknown",
                      result["problems"])

    def test_region_columns_not_segment_without_context(self):
        # S4: 文脈が無くても地域別列はセグメント表にしない
        body = ("<p>1．セグメント情報</p><p>当連結会計年度</p>"
                "<p>（単位：百万円）</p>"
                + _table([["", "日本", "海外", "計", "調整額", "連結"],
                          ["売上高", "60", "40", "100", "0", "100"]]))
        result = _parse(body)
        self.assertEqual(result["segments"], [])
        self.assertEqual(len(self._tables(result)), 1)

    def test_heading_and_table_in_same_div(self):
        # S5: 見出しと表が同じ div にあっても節切りする
        inner = ("<div><p>1．セグメント情報</p>"
                 "<p>当連結会計年度</p><p>（単位：百万円）</p>"
                 + _table(SEG_TABLE) + "</div>")
        result = _parse(inner)
        self.assertEqual(len(result["segments"]), 1, result["problems"])

    def test_decimal_with_unit_cell(self):
        # S9: 小数＋円・小数＋百万円を読める
        self.assertEqual(notesblock._cell_value("165.53円"),
                         ("decimal", 165.53))
        kind, value = notesblock._cell_value("1.5百万円")
        self.assertEqual(kind, "amount_unit")
        self.assertEqual(value[0] * value[1], 1_500_000)

    def test_mixed_percent_in_amount_row_withholds(self):
        # M6: 金額行に％セルが混ざる表は不合格にする
        bad = [row[:] for row in SEG_TABLE]
        bad[1][1] = "10％"
        body = ("<p>1．セグメント情報</p><p>当連結会計年度</p>"
                "<p>（単位：百万円）</p>" + _table(bad))
        result = _parse(body)
        self.assertEqual(result["segments"], [])
        self.assertIn("SEGMENT_TEXTBLOCK_VERIFY_FAILED:strict_grammar",
                      result["problems"])

    def test_segment_label_unit_mismatch_withholds(self):
        # 列・行ラベルの単位混在は全表形式で unit_mismatch にする
        # （円の列・行を百万円換算しない）
        bodies = [
            # 通常型・列ラベル
            "<p>1．セグメント情報</p><p>当連結会計年度</p>"
            "<p>（単位：百万円）</p>"
            + _table([["", "事業A（円）", "事業B（百万円）",
                       "計（百万円）", "連結（百万円）"],
                      ["売上高", "100000000", "50", "150", "150"]]),
            # 通常型・行ラベル
            "<p>1．セグメント情報</p><p>当連結会計年度</p>"
            "<p>（単位：百万円）</p>"
            + _table([["", "事業A", "事業B", "計", "連結"],
                      ["売上高（円）", "100000000", "50000000",
                       "150000000", "150000000"],
                      ["営業利益（百万円）", "20", "10", "30", "30"]]),
            # 転置型・行ラベル
            "<p>1．セグメント情報</p><p>売上高</p>"
            "<p>（単位：百万円）</p>"
            + _table([["", "前連結会計年度", "当連結会計年度"],
                      ["事業A（円）", "90000000", "100000000"],
                      ["事業B（百万円）", "40", "50"],
                      ["小計（百万円）", "130", "150"],
                      ["調整額（百万円）", "△5", "△5"],
                      ["連結（百万円）", "125", "145"]]),
            # 転置型・期間列ラベル
            "<p>1．セグメント情報</p><p>売上高</p>"
            + _table([["", "前連結会計年度（千円）",
                       "当連結会計年度（百万円）"],
                      ["事業A", "90000", "100"],
                      ["事業B", "40000", "50"],
                      ["小計", "130000", "150"],
                      ["連結", "130000", "150"]]),
            # セグメント群×副指標転置型・群ラベル
            "<p>1．セグメント情報</p><p>（単位：百万円）</p>"
            + _table([["項目", "2014年度", "2015年度"],
                      ["事業A（円）：", "", ""],
                      ["外部顧客に対するもの", "80", "90"],
                      ["セグメント間取引", "10", "10"],
                      ["計", "90", "100"],
                      ["事業B：", "", ""],
                      ["外部顧客に対するもの", "40", "50"],
                      ["セグメント間取引", "0", "0"],
                      ["計", "40", "50"],
                      ["全社及び消去", "△5", "△5"],
                      ["連結合計", "125", "145"]]),
            # 2列ラベル転置型・金額列ラベル
            "<p>1．セグメント情報</p>"
            + _table([["", "項目", "前連結会計年度 金額（円）",
                       "百分比（％）", "当連結会計年度 金額（百万円）",
                       "百分比（％）"],
                      ["事業A", "売上高", "80000000", "64.0",
                       "90", "62.1"],
                      ["", "計", "90000000", "72.0", "100", "69.0"],
                      ["事業B", "売上高", "40000000", "32.0",
                       "50", "34.5"],
                      ["", "計", "40000000", "32.0", "50", "34.5"]]),
            # 期間×指標転置型・指標ラベル
            "<p>1．セグメント情報</p><p>（単位：百万円）</p>"
            + _table([["", "前連結会計年度", "前連結会計年度",
                       "当連結会計年度", "当連結会計年度"],
                      ["", "売上高（円）", "減価償却費",
                       "売上高（円）", "減価償却費"],
                      ["事業A", "90000000", "8", "100000000", "10"],
                      ["事業B", "40000000", "4", "50000000", "5"],
                      ["計", "130000000", "12", "150000000", "15"],
                      ["調整額", "△5000000", "0", "△5000000", "0"],
                      ["連結", "125000000", "12", "145000000", "15"]]),
            # 通常型・列ラベル「円単位」変形
            "<p>1．セグメント情報</p><p>当連結会計年度</p>"
            "<p>（単位：百万円）</p>"
            + _table([["", "事業A（円単位）", "事業B（百万円）",
                       "計", "連結"],
                      ["売上高", "100", "50", "150", "150"]]),
            # 通常型・列ラベル隅付き括弧変形
            "<p>1．セグメント情報</p><p>当連結会計年度</p>"
            "<p>（単位：百万円）</p>"
            + _table([["", "事業A\u3010円\u3011",
                       "事業B（百万円）", "計", "連結"],
                      ["売上高", "100", "50", "150", "150"]]),
            # 通常型・行ラベル「千円単位」変形
            "<p>1．セグメント情報</p><p>当連結会計年度</p>"
            "<p>（単位：百万円）</p>"
            + _table([["", "事業A", "事業B", "計", "連結"],
                      ["売上高（千円単位）", "100", "50", "150",
                       "150"],
                      ["営業利益（百万円）", "20", "10", "30",
                       "30"]]),
            # 転置型・指標見出し段落の単位
            "<p>1．セグメント情報</p><p>売上高（円）</p>"
            "<p>（単位：百万円）</p>"
            + _table([["", "前連結会計年度", "当連結会計年度"],
                      ["事業A", "90", "100"],
                      ["事業B", "40", "50"],
                      ["小計", "130", "150"],
                      ["連結", "130", "150"]]),
            # 転置型・文形の指標見出し段落の単位
            "<p>1．セグメント情報</p><p>（単位：百万円）</p>"
            "<p>売上高は次のとおりであります（円）。</p>"
            + _table([["", "前連結会計年度", "当連結会計年度"],
                      ["事業A", "90", "100"],
                      ["事業B", "40", "50"],
                      ["小計", "130", "150"],
                      ["連結", "130", "150"]]),
            "<p>1．セグメント情報</p><p>（単位：百万円）</p>"
            "<p>売上高は次のとおりであります（単位：円）。</p>"
            + _table([["", "前連結会計年度", "当連結会計年度"],
                      ["事業A", "90", "100"],
                      ["事業B", "40", "50"],
                      ["小計", "130", "150"],
                      ["連結", "130", "150"]]),
        ]
        # ラベル単位の非標準形（コロン・引用括弧・建て・で表示・
        # 通貨コード）も列ラベル単位として検査する
        for label in ("事業A:円", "事業A「円」", "事業A（円建て）",
                      "事業A（円で表示）", "事業A（JPY）",
                      "事業A（円貨）", "事業A（日本円）",
                      "事業A（円／株）", "事業A,円",
                      # 分母一般形・外貨ラベル・括弧変形
                      "事業A（円／台）", "事業A（円／店舗）",
                      "事業A（円／m2）", "事業A（百万円／台）",
                      "事業A（ドル）", "事業A（千ドル）",
                      "事業A（USD）", "事業A（千USD）",
                      "事業A（ユーロ）", "事業A（人民元）",
                      "事業A\u3016円\u3017",
                      "事業A\u3018円\u3019",
                      # 接頭辞つき外貨名（接頭辞＋通貨名の基部）・
                      # 換算・相当接尾・括弧変形の一般形
                      "事業A（英ポンド）", "事業A（スイスフラン）",
                      "事業A（香港ドル）", "事業A（千英ポンド）",
                      "事業A（ニュージーランドドル）",
                      "事業A（台湾ドル）",
                      "事業A（円換算）", "事業A（ドル換算）",
                      "事業A（円相当額）", "事業A（千円相当）",
                      "事業A\u301a円\u301b",
                      # 万進複合・SI・英語・区切り修飾・非貨幣次元
                      "事業A（千万円）", "事業A（百円）",
                      "事業A（十円）", "事業A（in yen）",
                      "事業A（円・税込）", "事業A（％）",
                      "事業A（ポイント）", "事業A（千台）",
                      "事業A（トン）", "事業A（k円）"):
            bodies.append(
                "<p>1．セグメント情報</p><p>当連結会計年度</p>"
                "<p>（単位：百万円）</p>"
                + _table([["", label, "事業B（百万円）", "計",
                           "連結"],
                          ["売上高", "100", "50", "150", "150"]]))
        for body in bodies:
            result = _parse(body)
            self.assertEqual(result["segments"], [], body)
            self.assertIn(
                "SEGMENT_TEXTBLOCK_VERIFY_FAILED:unit_mismatch",
                result["problems"], body)
        # 転置型・文形指標見出しの外貨・分母単位も止める
        for ctx in ("売上高は次のとおりであります（千ドル）。",
                    "売上高は次のとおりであります（円／台）。",
                    "売上高は次のとおりであります（英ポンド）。",
                    "売上高（USD）は次のとおりであります。"):
            body = ("<p>1．セグメント情報</p>"
                    "<p>（単位：百万円）</p><p>" + ctx + "</p>"
                    + _table([["", "前連結会計年度",
                               "当連結会計年度"],
                              ["事業A", "90", "100"],
                              ["事業B", "40", "50"],
                              ["小計", "130", "150"],
                              ["連結", "130", "150"]]))
            result = _parse(body)
            self.assertEqual(result["segments"], [], ctx)
            self.assertIn(
                "SEGMENT_TEXTBLOCK_VERIFY_FAILED:unit_mismatch",
                result["problems"], ctx)
        # ラベル単位が表単位と一致する表は従来どおり取る
        body = ("<p>1．セグメント情報</p><p>当連結会計年度</p>"
                "<p>（単位：百万円）</p>"
                + _table([["", "事業A（百万円）", "事業B（百万円）",
                           "計（百万円）", "連結（百万円）"],
                          ["売上高（百万円）", "100", "50", "150",
                           "150"]]))
        result = _parse(body)
        self.assertEqual(len(result["segments"]), 1,
                         result["problems"])
        self.assertEqual(
            result["segments"][0]["rows"][0]["values"][0][-1],
            150_000_000)
        # 百万JPY は百万円と等価なので不一致にならず表が出る
        body = ("<p>1．セグメント情報</p><p>当連結会計年度</p>"
                "<p>（単位：百万円）</p>"
                + _table([["", "事業A（百万JPY）", "事業B（百万円）",
                           "計", "連結"],
                          ["売上高", "100", "50", "150", "150"]]))
        result = _parse(body)
        self.assertEqual(len(result["segments"]), 1,
                         result["problems"])
        # 換算・相当接尾は単位を変えないため、百万円相当・
        # 百万円換算は百万円と一致し表が出る
        for label in ("事業A（百万円相当）", "事業A（百万円換算）",
                      # M円・百万円・税込・JPY million も百万円と等価
                      "事業A（M円）", "事業A（百万円・税込）",
                      "事業A（JPY million）"):
            body = ("<p>1．セグメント情報</p>"
                    "<p>当連結会計年度</p>"
                    "<p>（単位：百万円）</p>"
                    + _table([["", label, "事業B", "計", "連結"],
                              ["売上高", "100", "50", "150",
                               "150"]]))
            result = _parse(body)
            self.assertEqual(len(result["segments"]), 1,
                             (label, result["problems"]))

    def test_notes_percent_row_dimension_kept(self):
        # 金額列の中の割合行は、行次元 dimension=percent を保持して
        # 割合値のまま出し、金額の積み上げ検算には入れない。
        # 行次元の宣言が無い割合セルの混入は従来どおり止める
        for label in ("増加率", "増加率（％）"):
            body = ("<p>1．注記</p><p>（単位：百万円）</p>"
                    + _table([["", "金額"],
                              ["現金", "100"],
                              ["預金", "50"],
                              [label, "12.5％"],
                              ["合計", "150"]])
                    + "<p>2．セグメント情報</p>"
                    "<p>当社は単一セグメントであります。</p>")
            result = _parse(body)
            tables = self._tables(result)
            self.assertEqual(len(tables), 1, (label, result["problems"]))
            self.assertEqual(tables[0]["columns"][1]["kind"], "amount")
            self.assertEqual(tables[0]["rows"][2]["dimension"],
                             "percent")
            self.assertEqual(tables[0]["rows"][2]["cells"][1], 12.5)
            self.assertEqual(tables[0]["rows"][0]["cells"][1],
                             100_000_000)
        body = ("<p>1．注記</p><p>（単位：百万円）</p>"
                + _table([["", "金額"], ["現金", "100"],
                          ["預金", "12.5％"], ["合計", "150"]])
                + "<p>2．セグメント情報</p>"
                "<p>当社は単一セグメントであります。</p>")
        result = _parse(body)
        self.assertEqual(self._tables(result), [])
        self.assertTrue(any(
            p.endswith(":strict_grammar")
            for p in result["problems"]), result["problems"])


    def test_single_only_present_affirmative(self):
        # 現在肯定でない文（未来・条件・疑問・対比・引用・過去）は
        # 言い換えによらず単一と立てない
        for phrase in (
                "来期より単一の報告セグメントとなります。",
                "当社は単一の報告セグメントへの変更を検討しております。",
                "単一の報告セグメントに該当する場合には、"
                "記載を省略いたします。",
                "単一の報告セグメントであることを前提として"
                "記載しております。",
                "当社が単一の報告セグメントであるか否かは、"
                "現在検討中であります。",
                "当社は単一の報告セグメントというよりは、"
                "複数の事業を営んでおります。",
                "前期は「単一の報告セグメントである」と記載して"
                "おりましたが、当期より事業別に区分しております。",
                "当社は単一の報告セグメントであり続けてきましたが、"
                "現在は事業別に管理しております。",
                # 正規形でない文は言い換えによらず立てない
                "過年度は単一の報告セグメントであります。",
                "明年度は単一の報告セグメントとなります。",
                "仮定の話として単一の報告セグメントであります。",
                "当社は単一の報告セグメントとなることが見込まれます。",
                "親会社は単一の報告セグメントであります。",
                "競合他社の場合、単一の報告セグメントであります。",
                "当社は単一の報告セグメントでありますが、"
                "3つの事業を営んでおります。",
                "当社は単一の報告セグメントである旨を開示しております。",
                "当社は単一の報告セグメントであると考えております。",
                "当社の事業は複数にわたりますが、"
                "単一の報告セグメントであります。",
                "当社は単一の報告セグメントでありますので、"
                "複数の事業を営んでおります。",
                "他社は単一の報告セグメントでありますので、"
                "記載を省略しております。",
                # 変更形の対照: 未来・他者・検討中・他者所有の引用
                "来期より『医薬事業』の単一セグメントに変更"
                "いたします。",
                "他社は前連結会計年度末より『医薬事業』の単一"
                "セグメントに変更しております。",
                "前連結会計年度末より『他社の医薬事業』の単一"
                "セグメントに変更しております。"):
            body = "<p>1．セグメント情報</p><p>" + phrase + "</p>"
            result = _parse(body)
            self.assertFalse(result["single_segment"], phrase)
            self.assertIn("SEGMENT_TEXTBLOCK_NOT_FOUND",
                          result["problems"], phrase)
        for phrase in ("当社は単一の報告セグメントであります。",
                       "当社は単一の報告セグメントであるものの、"
                       "地域別情報を開示しております。",
                       "当社の報告セグメントは単一であります。",
                       # 前期複数→当期単一と実在書類の正規形
                       "前期は複数の事業を営んでおりましたが、"
                       "当期は単一の報告セグメントであります。",
                       "当社は単一の報告セグメントでないわけでは"
                       "ありません。",
                       "当社は1つのセグメント、すなわち医薬品開発に"
                       "おいて事業活動を行っています。",
                       "報告セグメントは医薬品事業単一となっています。",
                       "飲食事業の単一セグメントとなっております。",
                       # 理由の肯定形（でありますので／から／
                       # であることから）と従来複数→当期単一
                       "当社は単一の報告セグメントでありますので、"
                       "セグメント情報の記載を省略しております。",
                       "当社は単一の報告セグメントでありますから、"
                       "セグメント情報の記載を省略しております。",
                       "当社は単一の報告セグメントであることから、"
                       "セグメント情報の記載を省略しております。",
                       "従来は複数のセグメントでありましたが、"
                       "当期より単一の報告セグメントとなりました。",
                       "当社グループは衣料品販売事業の単一セグメント"
                       "であるためその記載を省略しております。",
                       # 変更述語＋引用事業名（発効時点つき）
                       "従来2つを報告セグメントとしておりましたが、"
                       "前連結会計年度末より『医薬事業』の単一"
                       "セグメントに変更しております。",
                       "前連結会計年度末より単一セグメントに変更して"
                       "おります。"):
            body = "<p>1．セグメント情報</p><p>" + phrase + "</p>"
            self.assertTrue(_parse(body)["single_segment"], phrase)

    def test_label_unit_structural_variants(self):
        # 倍率・通貨表記・宣言語・区切りの変形も単位宣言として
        # 解釈し、宣言と違うものは unit_mismatch で止める
        for label in ("事業A（千万円）", "事業A（百円）",
                      "事業A（十円）", "事業A（10億円）",
                      "事業A（jpy）", "事業A（ＪＰＹ）",
                      "事業A（¥百万）", "事業A（金額単位：円）",
                      "事業A（円：）", "事業A_円", "事業A（円・株）",
                      # 接頭辞つき外貨・換算相当接尾・括弧変形
                      "事業A（中国人民元）", "事業A（南アフリカランド）",
                      "事業A（ドル建て金額）", "事業A（豪ドルベース）",
                      "事業A（ポンド・スターリング）",
                      "事業A（ユーロ圏通貨）", "事業A（円に換算）",
                      "事業A（円へ換算した額）", "事業A（円換算ベース）",
                      "事業A（円相当の金額）", "事業A＜円＞"):
            body = ("<p>1．セグメント情報</p><p>当連結会計年度</p>"
                    "<p>（単位：百万円）</p>"
                    + _table([["", label, "事業B", "計", "連結"],
                              ["売上高", "100", "50", "150", "150"]]))
            result = _parse(body)
            self.assertEqual(result["segments"], [], label)
            self.assertTrue(
                {"SEGMENT_TEXTBLOCK_VERIFY_FAILED:unit_mismatch",
                 "SEGMENT_TEXTBLOCK_VERIFY_FAILED:strict_grammar"}
                & set(result["problems"]), label)

    def test_label_unit_equivalent_suffix_controls(self):
        # 等価と厳密に確定できる接尾は素通しする
        for label in ("事業A（百万円換算後）", "事業A（百万円に換算）",
                      "事業A（百万円ベース）",
                      "事業A（百万JPY）"):
            body = ("<p>1．セグメント情報</p><p>当連結会計年度</p>"
                    "<p>（単位：百万円）</p>"
                    + _table([["", label, "事業B", "計", "連結"],
                              ["売上高", "100", "50", "150", "150"]]))
            result = _parse(body)
            self.assertEqual(len(result["segments"]), 1,
                             (label, result["problems"]))

    def test_notes_dimension_column_mix_withholds(self):
        # 次元宣言列は金額列に限らず、異次元セル混入で止める
        for head, cell in (("件数（件）", "12.5％"),
                           ("構成比（％）", "5件"),
                           ("構成比（％）", "100円"),
                           ("件数（件）", "100円"),
                           ("株式数（株）", "12.5％"),
                           ("割合（％）", "5名")):
            body = ("<p>1．注記</p><p>（単位：百万円）</p>"
                    + _table([["", head], ["現金", "100"],
                              ["預金", "50"], ["その他", cell],
                              ["合計", "150"]])
                    + "<p>2．セグメント情報</p>"
                    "<p>当社は単一セグメントであります。</p>")
            result = _parse(body)
            self.assertEqual(self._tables(result), [], head)
            self.assertTrue(any(
                p.endswith(":strict_grammar")
                for p in result["problems"]), result["problems"])



    def test_fail_closed_structural_variants(self):
        # 列挙でなく構造で止める: 他者主語・未実現・複数肯定、
        # 万進複合の誤読、SI・英語・税込・次元単位、次元列混入
        for phrase in (
                "子会社においては、単一の報告セグメントであります。",
                "関連会社は単一の報告セグメントであります。",
                "業界全体では単一の報告セグメントであります。",
                "取引先は単一の報告セグメントであります。",
                "当社は単一の報告セグメントへの集約を検討中です。",
                "当社は単一の報告セグメント化を目標としております。",
                "当社は単一の報告セグメントでありますが、"
                "報告セグメントは3区分であります。",
                "当社は単一の報告セグメントとみなされる場合があります。"):
            body = "<p>1．セグメント情報</p><p>" + phrase + "</p>"
            self.assertFalse(_parse(body)["single_segment"], phrase)
        body = ("<p>1．セグメント情報</p>"
                "<p>報告セグメントは医薬品事業のみであります。</p>")
        self.assertTrue(_parse(body)["single_segment"])
        for label in ("事業A（十百万円）", "事業A（千百万円）",
                      "事業A（一万万円）", "事業A（2百万円）",
                      "事業A（k円）", "事業A（G円）",
                      "事業A（ポイント）", "事業A（千台）",
                      "事業A（トン）", "事業A（円・税込）",
                      "事業A（in yen）",
                      "事業A（in thousands of yen）",
                      "事業A（thousands of USD）",
                      "事業A（％表示）"):
            body = ("<p>1．セグメント情報</p><p>当連結会計年度</p>"
                    "<p>（単位：百万円）</p>"
                    + _table([["", label, "事業B", "計", "連結"],
                              ["売上高", "100", "50", "150", "150"]]))
            result = _parse(body)
            self.assertEqual(result["segments"], [], label)
            self.assertTrue(
                {"SEGMENT_TEXTBLOCK_VERIFY_FAILED:unit_mismatch",
                 "SEGMENT_TEXTBLOCK_VERIFY_FAILED:strict_grammar"}
                & set(result["problems"]), label)
        for label in ("事業A（M円）", "事業A（100万円）",
                      "事業A（1000千円）", "事業A（百万円・税込）",
                      "事業A（in millions of yen）",
                      "事業A（百万JPY）", "事業A（JPY million）"):
            body = ("<p>1．セグメント情報</p><p>当連結会計年度</p>"
                    "<p>（単位：百万円）</p>"
                    + _table([["", label, "事業B", "計", "連結"],
                              ["売上高", "100", "50", "150", "150"]]))
            result = _parse(body)
            self.assertEqual(len(result["segments"]), 1,
                             (label, result["problems"]))
        for head, cell in (("比率（％）", "5名"),
                           ("人数（名）", "12.5％"),
                           ("台数（台）", "100円"),
                           ("重量（トン）", "5件")):
            body = ("<p>1．注記</p><p>（単位：百万円）</p>"
                    + _table([["", head], ["現金", "100"],
                              ["預金", "50"], ["その他", cell],
                              ["合計", "150"]])
                    + "<p>2．セグメント情報</p>"
                    "<p>当社は単一セグメントであります。</p>")
            result = _parse(body)
            self.assertEqual(self._tables(result), [], head)
            self.assertTrue(any(
                p.endswith(":strict_grammar")
                for p in result["problems"]), result["problems"])

    def test_single_other_subject_prefix_and_prior_topic(self):
        # 他者主語が事業名接頭辞に隠れる形と、前節が他者・非現在
        # 主題の形は、言及の節の接頭辞によらず単一と立てない
        for phrase in (
                "他社の飲食事業の単一セグメントであります。",
                "親会社の飲食事業の単一セグメントであります。",
                "子会社の事業の単一セグメントであります。",
                "取引先の飲食事業の単一セグメントであります。",
                "親会社については、単一の報告セグメントであります。",
                "親会社については、飲食事業の単一セグメントで"
                "あります。",
                "親会社については、当社は単一の報告セグメントで"
                "あります。",
                "前期については、飲食事業の単一セグメントであります。",
                "来期については、当社は単一の報告セグメントで"
                "あります。"):
            body = "<p>1．セグメント情報</p><p>" + phrase + "</p>"
            self.assertFalse(_parse(body)["single_segment"], phrase)
        for phrase in (
                "飲食事業の単一セグメントとなっております。",
                "当社の飲食事業の単一セグメントであります。",
                "当社については、単一の報告セグメントであります。",
                "当社グループは、これらの付帯事業の単一セグメント"
                "であるため、記載を省略しております。"):
            body = "<p>1．セグメント情報</p><p>" + phrase + "</p>"
            self.assertTrue(_parse(body)["single_segment"], phrase)

    def test_notes_physical_dimension_columns(self):
        # 列挙外の物理次元宣言列は単位文法で次元列として扱い、
        # 表の百万円単位で金額として読まない。異次元セルは止める
        for head in ("面積（㎡）", "距離（km）", "重量（kg）",
                     "重量（g）", "容量（リットル）", "長さ（m）",
                     "時間（時間）", "日数（日）", "濃度（ppm）",
                     "温度（℃）"):
            body = ("<p>1．注記</p><p>（単位：百万円）</p>"
                    + _table([["", head], ["甲", "100"],
                              ["乙", "50"], ["丙", "30"],
                              ["合計", "180"]])
                    + "<p>2．セグメント情報</p>"
                    "<p>当社は単一セグメントであります。</p>")
            result = _parse(body)
            tables = self._tables(result)
            self.assertEqual(len(tables), 1, (head, result["problems"]))
            self.assertIn(tables[0]["columns"][1]["kind"],
                          ("count", "decimal"), head)
            self.assertIsNone(tables[0]["columns"][1]["unit_yen"],
                              head)
            self.assertEqual(tables[0]["rows"][0]["cells"][1], 100,
                             head)
        for head, cell in (("面積（㎡）", "12.5％"),
                           ("重量（kg）", "100円"),
                           ("温度（℃）", "5件")):
            body = ("<p>1．注記</p><p>（単位：百万円）</p>"
                    + _table([["", head], ["甲", "100"],
                              ["乙", "50"], ["丙", cell],
                              ["合計", "150"]])
                    + "<p>2．セグメント情報</p>"
                    "<p>当社は単一セグメントであります。</p>")
            result = _parse(body)
            self.assertEqual(self._tables(result), [], head)
            self.assertTrue(any(
                p.endswith(":strict_grammar")
                for p in result["problems"]), result["problems"])

    def test_label_unit_modifier_and_physical_dimension(self):
        # 単位核に近似・範囲・見込み・換算前・率等の修飾が付く
        # 形と、後置倍率の外貨・外貨建ては、等価と厳密解釈
        # できないため unit_mismatch で止める
        for label in ("事業A（US$千）", "事業A（百万円未満）",
                      "事業A（百万円程度）", "事業A（百万円換算前）",
                      "事業A（百万円概算）", "事業A（百万円弱）",
                      "事業A（百万円強）", "事業A（ユーロ千）",
                      "事業A（百万円見込み）", "事業A（百万円予定）",
                      "事業A（百万円上限）", "事業A（百万円以下）",
                      "事業A（百万円以上）", "事業A（百万円前後）",
                      "事業A（円換算前）", "事業A（外貨建て）",
                      "事業A（百万円毎）",
                      # 同じ構造の変形（修飾の言い換え・前置・後置）
                      "事業A（百万円超）", "事業A（百万円余り）",
                      "事業A（百万円ほど）", "事業A（ドル千）",
                      "事業A（豪ドル千）", "事業A（約百万円）",
                      "事業A（上限百万円）", "事業A百万円程度",
                      "事業Aユーロ千",
                      # 近似の前置・後置、期間換算の前置、前置修飾
                      # の一般形（言い換えによらず止める）
                      "事業A（概ね百万円）", "事業A（おおむね百万円）",
                      "事業A（百万円概ね）", "事業A（年換算百万円）",
                      "事業A（月換算百万円）", "事業A（日換算百万円）",
                      "事業A年換算百万円", "事業A（推定百万円）"):
            body = ("<p>1．セグメント情報</p><p>当連結会計年度</p>"
                    "<p>（単位：百万円）</p>"
                    + _table([["", label, "事業B", "計", "連結"],
                              ["売上高", "100", "50", "150", "150"]]))
            result = _parse(body)
            self.assertEqual(result["segments"], [], label)
            self.assertTrue(
                {"SEGMENT_TEXTBLOCK_VERIFY_FAILED:unit_mismatch",
                 "SEGMENT_TEXTBLOCK_VERIFY_FAILED:strict_grammar"}
                & set(result["problems"]), label)
        for label in ("事業A（百万円）", "事業A（百万円相当）",
                      "事業A（百万円換算後）", "事業A（円安）",
                      "事業A（自己株式控除後）",
                      # 等価と確定できる接頭は、単位核が表単位と
                      # 一致する場合だけ素通しする
                      "事業A（連結百万円）", "事業A（換算後百万円）",
                      "事業A（調整後百万円）", "事業A（個別百万円）",
                      "事業A（円換算後百万円）",
                      "事業A（個別百万円換算後）",
                      "事業A（連結百万円相当）"):
            body = ("<p>1．セグメント情報</p><p>当連結会計年度</p>"
                    "<p>（単位：百万円）</p>"
                    + _table([["", label, "事業B", "計", "連結"],
                              ["売上高", "100", "50", "150", "150"]]))
            result = _parse(body)
            self.assertEqual(len(result["segments"]), 1,
                             (label, result["problems"]))
        # 物理次元見出し（照度lx・騒音dB・SI単位名）は次元列
        # として扱い、円セル混入は strict_grammar で止める
        for head in ("照度（lx）", "騒音（dB）", "光度（カンデラ）",
                     "光束（ルーメン）", "エネルギー（ジュール）",
                     "力（ニュートン）", "電圧（ボルト）",
                     "電流（アンペア）", "抵抗（オーム）",
                     "物質量（モル）", "熱量（カロリー）"):
            body = ("<p>1．注記</p><p>（単位：百万円）</p>"
                    + _table([["", head], ["現金", "100"],
                              ["預金", "50"], ["その他", "0円"],
                              ["合計", "150"]])
                    + "<p>2．セグメント情報</p>"
                    "<p>当社は単一セグメントであります。</p>")
            result = _parse(body)
            self.assertEqual(self._tables(result), [], head)
            self.assertTrue(any(
                p.endswith(":strict_grammar")
                for p in result["problems"]), result["problems"])

    def test_segment_equivalent_prefix_different_multiplier(self):
        # 等価接頭つきでも単位核の倍率が表単位と異なれば止める
        # （接頭を剥がして照合しないと千円を百万円と誤換算する）
        for prefix in ("連結", "個別", "合計", "当期", "前期",
                       "換算後", "円換算後", "調整後", "消去後",
                       "控除後"):
            for unit in ("千円", "億円", "千円換算後", "千円相当",
                         "億円相当", "千円建て", "千円ベース",
                         "千円額", "千円単位", "千円表示",
                         # 等価接尾の文法外の後置修飾も止める
                         "千円程度", "百万円程度", "千円換算済み",
                         "千円に相当する額", "百万円弱"):
                label = f"事業A（{prefix}{unit}）"
                body = ("<p>1．セグメント情報</p><p>当連結会計年度</p>"
                        "<p>（単位：百万円）</p>"
                        + _table([["", label, "事業B", "計", "連結"],
                                  ["売上高", "100", "50", "150",
                                   "150"]]))
                result = _parse(body)
                self.assertEqual(result["segments"], [], label)
                self.assertIn(
                    "SEGMENT_TEXTBLOCK_VERIFY_FAILED:unit_mismatch",
                    result["problems"], label)
        for label in ("事業A（連結個別千円相当）",
                      "事業A（連結個別千円）",
                      # 次元核・区切り・修飾挟み込みも止める
                      "事業A（個別千株程度）", "事業A（個別千件程度）",
                      "事業A（連結千件相当）", "事業A（個別%程度）",
                      "事業A（個別・千円程度）",
                      "事業A（連結・千円相当）",
                      "事業A（連結、個別千円相当）",
                      "事業A（個別-千円程度）",
                      "事業A（連結概ね千円程度）",
                      "事業A（個別概ね千円相当）",
                      "事業A（概ね個別千円程度）",
                      "事業A（約個別千円程度）",
                      "事業A（概ね千円程度）",
                      "事業A（概ね千円相当）",
                      "事業A（個別；千円程度）",
                      "事業A（個別=千円程度）",
                      "事業A（個別〜千円程度）",
                      "事業A（連結推定千円程度）",
                      "事業A（連結実質千円相当）",
                      "事業A個別千株程度",
                      "事業A（連結大体千円程度）",
                      "事業A（連結近く千円程度）",
                      "事業A（連結おおむね百万円相当）",
                      "事業A（ほぼ個別百万円相当）",
                      "事業A（個別」千株程度）",
                      "事業A（個別】千件相当）",
                      "事業A（個別株程度）", "事業A（個別トン程度）",
                      "事業A（個別〉千トン程度）",
                      "事業A（個別」千株）",
                      "事業A連結おおむね百万円相当",
                      "事業A連結大体百万円相当",
                      "事業A（個別株水準）", "事業A（個別km）",
                      "事業A個別株程度",
                      "事業A（個別」株程度）",
                      "事業A（個別」千世帯）",
                      "事業Aおおむね百万円相当",
                      "事業Aおおむね連結百万円相当",
                      "事業A個別株見込み", "事業A個別株",
                      "事業A（個別」株）", "事業A（個別」km）",
                      "事業A大体連結百万円相当",
                      "事業A暫定百万円相当",
                      "事業A（個別]株）", "事業A（個別）株）",
                      "事業A水準連結百万円相当",
                      "事業A暫定・百万円相当",
                      "事業A見込百万円相当",
                      "事業A目安百万円相当",
                      "事業A目安連結百万円相当",
                      "事業Aアバウト百万円相当",
                      "売上高目安百万円相当",
                      "国内事業目安百万円相当",
                      "事業A切り上げ前百万円相当",
                      "日本ラフ百万円相当",
                      "日本（目安）百万円相当",
                      "日本目安1百万円相当",
                      "日目安百万円相当",
                      "日本凡百万円相当",
                      "目安百万円相当",
                      "日本目安（百万円相当）",
                      "売上高目安（百万円相当）",
                      "日本米ドル相当",
                      "売上高米ドル相当",
                      "日目安百万円",
                      "日本凡百万円",
                      "日本目安（百万円）",
                      "日目安（百万円相当）",
                      "日本米ドル",
                      "日本株表示",
                      "日本円程度",
                      "目安（百万円相当）",
                      "日目安（百万円）",
                      "日目安：百万円相当",
                      "日目安株",
                      "日本目安トン",
                      "日凡（百万円）",
                      "日約株",
                      "目安株",
                      "日（目安株表示）",
                      "事業A（目安）百万円",
                      "凡（百万円）",
                      "ラフドル",
                      "事業A（目安）連結百万円",
                      "日ほぼ株弱",
                      "事業A百万円目安",
                      "株目安",
                      "事業A（百万円）ほぼ",
                      "事業A（仮）-百万円",
                      "ほぼ割",
                      "目安社",
                      "個別百万円目安",
                      "日本株目安",
                      "円仮",
                      "百分目安",
                      "日目安",
                      "百万円-目安",
                      "百万円（目安）",
                      "千円目安A",
                      "千円数",
                      "百万円[目安]",
                      "百万円（目安）相当",
                      "金額割およそ",
                      "金額割仮",
                      "ha仮",
                      "トン-目安",
                      "百万円【目安】",
                      "(円仮)",
                      "[百万円]目安",
                      "ha(目安)表示",
                      "日haおよそ",
                      "ha【目安】",
                      "事業A（百万円）-目安",
                      "ほぼ［百万円］",
                      "事業A［目安］連結百万円",
                      "ha・【目安】",
                      "“百万円”目安",
                      "ha【目安】・相当",
                      "ha【【目安】】",
                      "ＨＡ【目安】",
                      "ほぼ【百万円】",
                      "%(アバウト)-相当",
                      "“百万円目安”",
                      "ha“目安”",
                      "事業A（百万円）+目安",
                      "ha【目安】+相当",
                      "ha‚目安’",
                      "ha“目安”・相当",
                      "ＨＡ“目安”",
                      "事業A（百万円）×目安",
                      "｟百万円｠目安",
                      "ha｟目安｠",
                      "ha×相当",
                      'ha"目安"',
                      "ha❛目安❜",
                      "„百万円“目安",
                      "千円%目安相当",
                      "ha＜目安",
                      "百万円X目安",
                      "千円X相当",
                      "目安X百万円",
                      "事業A（個別」千円）",
                      "百万円【目安】",
                      "ha¥相当",
                      "事業A（連結百万円相当）X目安",
                      "Ha✕目安",
                      '"目安ha"',
                      "金額：USD目安",
                      "だいたいX百万円",
                      "h\u200da目安",
                      "事業A（百万円）（目安）",
                      "ざっくりX百万円",
                      "金額：USD目安損",
                      "金額：Ha目安損",
                      "程度Ha",
                      "月額Ha",
                      "「ざっくりHa」",
                      "百万円APPROX",
                      "売上額Ha", "売上Ha", "評価Ha", "時価Ha",
                      "総額kG", "ざっくり感X（百万円）",
                      "近似的X（百万円）", "丸い数字X百万円",
                      "補間X百万円", "売上cM", "売上Kw", "売上（Ha）", "売上XHa"):
            body = ("<p>1．セグメント情報</p><p>当連結会計年度</p>"
                    "<p>（単位：百万円）</p>"
                    + _table([["", label, "事業B", "計", "連結"],
                              ["売上高", "100", "50", "150", "150"]]))
            result = _parse(body)
            self.assertEqual(result["segments"], [], label)
            self.assertTrue(
                {"SEGMENT_TEXTBLOCK_VERIFY_FAILED:unit_mismatch",
                 "SEGMENT_TEXTBLOCK_VERIFY_FAILED:strict_grammar"}
                & set(result["problems"]), label)

    def test_notes_dimension_noun_sa_and_yield(self):
        # 歩留まり（比率名詞）と「さ」語尾の物理量名詞（明るさ・
        # 重さ・速さ）は、単位記号が無くても金額列として読まない
        for head in ("歩留まり", "歩留り", "シェア", "明るさ", "重さ", "速さ",
                     'ha"目安"', "ha❛目安❜", "千円%目安相当",
                     "事業A（個別」千円）", "百万円【目安】",
                     "ha¥相当",
                     "事業A（連結百万円相当）X目安",
                     "Ha✕目安", "金額：USD目安",
                     "だいたいX百万円", "金額：千円目安損",
                     "金額：百万円目安損", "事業A（10百万円）",
                     "事業A（K円）"):
            body = ("<p>1．注記</p><p>（単位：百万円）</p>"
                    + _table([["", head], ["現金", "100"],
                              ["合計", "100"]])
                    + "<p>2．セグメント情報</p>"
                    "<p>当社は単一セグメントであります。</p>")
            result = _parse(body)
            tables = self._tables(result)
            self.assertEqual(len(tables), 1, (head, result["problems"]))
            self.assertNotEqual(tables[0]["columns"][1]["kind"],
                                "amount", head)
            self.assertEqual(tables[0]["rows"][0]["cells"][1], 100,
                             head)

    def test_notes_mixed_dimension_split_table_withheld(self):
        # 分割で次元見出しが落ちる混在次元表（株式数（株）／権利
        # 行使価格（円）／本源的価値総額（百万円））は、株数や
        # 円価格を百万円金額として読まず表ごと止める
        body = ("<p>1．株式に基づく報酬</p><p>（単位：百万円）</p>"
                + _table([
                    ["", "株式数", "加重平均", "加重平均",
                     "本源的価値総額"],
                    ["", "(株）", "権利行使価格", "残存年数",
                     "（百万円）"],
                    ["", "", "（円）", "（年）", ""],
                    ["期首現在未行使残高", "―", "―", "", ""],
                    ["付与", "208,800", "1", "", ""],
                    ["権利行使", "―", "―", "", ""],
                    ["資格喪失・期限切れ", "―", "―", "", ""],
                    ["期末現在未行使残高", "208,800", "1", "29.05",
                     "329"],
                    ["付与", "172,900", "1", "", ""],
                    ["権利行使", "△2,400", "1", "", ""],
                    ["資格喪失・期限切れ", "―", "―", "", ""],
                    ["期末現在未行使残高", "379,300", "1", "28.08",
                     "392"]])
                + "<p>2．セグメント情報</p>"
                "<p>当社は単一セグメントであります。</p>")
        result = _parse(body)
        self.assertEqual(self._tables(result), [], result["problems"])
        self.assertTrue(any(
            p.endswith(":strict_grammar")
            for p in result["problems"]), result["problems"])


class NotesBlockRemainderTest(unittest.TestCase):
    """残件の型（見出し様式・転置・入れ子・注記表の形）の故障ケース。"""

    def _tables(self, result):
        return [t for n in result["notes"] for s in n["sections"]
                for t in s["tables"]]

    def test_heading_styles_and_year_heading_not_section(self):
        for heading in ("Ｒ セグメント情報", "⑱ セグメント情報",
                        "（注24）セグメント情報"):
            body = ("<p>1．作成の基礎</p><p>" + heading + "</p>"
                    "<p>2014年度及び2015年3月31日現在</p>"
                    "<p>（単位：百万円）</p>" + _table(SEG_TABLE)
                    + "<p>2015年度及び2016年3月31日現在</p>"
                    + _table(SEG_TABLE))
            result = _parse(body)
            self.assertEqual(len(result["segments"]), 1,
                             (heading, result["problems"]))

    def test_single_segment_business_phrases(self):
        for phrase in (
                "当社は単一の事業セグメントとなっております。",
                "複数の事業セグメントを有しておりません。",
                "区分すべきセグメントが存在しないため"
                "記載を省略しております。",
                # 後続節の否定は単一の言及を否定しない
                "当社は単一の報告セグメントであるため、"
                "セグメント情報の記載をしておりません。",
                "単一の事業セグメントから発生しているため"
                "記載を省略しております。",
                "当社は単一の報告セグメントであります。",
                "当社は単一の報告セグメントに違いありません。",
                "当社のセグメントは1つであります。",
                # 現在形の肯定・現在の状態への変化は立てる
                "当社は単一の報告セグメントとなりました。",
                "当社は単一の報告セグメントとして事業を"
                "営んでおります。",
                "当期も当社は単一の報告セグメントであります。"):
            body = "<p>1．セグメント情報</p><p>" + phrase + "</p>"
            self.assertTrue(_parse(body)["single_segment"], phrase)
        body = ("<p>1．セグメント情報</p>"
                "<p>複数の事業セグメントを有しております。</p>")
        self.assertFalse(_parse(body)["single_segment"])

    def test_region_columns_with_internal_row_are_segment(self):
        rows = [["", "日本", "欧州", "計", "消去又は全社", "連結"],
                ["外部顧客に対する売上高", "60", "40", "100", "0",
                 "100"],
                ["セグメント間の内部売上高", "10", "5", "15", "△15",
                 "0"],
                ["計", "70", "45", "115", "△15", "100"]]
        body = ("<p>1．セグメント情報</p><p>当連結会計年度</p>"
                "<p>（単位：百万円）</p>" + _table(rows))
        result = _parse(body)
        self.assertEqual(len(result["segments"]), 1, result["problems"])

    def test_transposed_fiscal_and_era_period_columns(self):
        for cols in (["2014年度", "2015年度"],
                     ["平成27年3月期", "平成28年3月期"],
                     ["平成26年度", "平成27年度"]):
            body = ("<p>1．セグメント情報</p><p>売上高</p>"
                    "<p>（単位：百万円）</p>"
                    + _table([["", cols[0], cols[1]],
                              ["事業A", "90", "100"],
                              ["事業B", "40", "50"],
                              ["小計", "130", "150"],
                              ["調整額", "△5", "△5"],
                              ["連結", "125", "145"]]))
            result = _parse(body)
            self.assertEqual(len(result["segments"]), 1,
                             (cols, result["problems"]))
            self.assertEqual(
                result["segments"][0]["rows"][0]["values"][0][-1],
                145_000_000)

    def test_transposed_group_submetric(self):
        rows = [["項目", "2014年度", "2015年度"],
                ["事業A：", "", ""],
                ["外部顧客に対するもの", "80", "90"],
                ["セグメント間取引", "10", "10"],
                ["計", "90", "100"],
                ["事業B：", "", ""],
                ["外部顧客に対するもの", "40", "50"],
                ["セグメント間取引", "0", "0"],
                ["計", "40", "50"],
                ["全社及び消去", "△5", "△5"],
                ["連結合計", "125", "145"]]
        body = ("<p>1．セグメント情報</p><p>（単位：百万円）</p>"
                + _table(rows))
        result = _parse(body)
        self.assertEqual(len(result["segments"]), 1, result["problems"])
        labels = [r["label_ja"]
                  for r in result["segments"][0]["rows"]]
        self.assertIn("計", labels)

    def test_transposed_two_label_with_percent_and_join(self):
        head = ["", "項目", "前連結会計年度 金額（百万円）",
                "百分比（％）", "当連結会計年度 金額（百万円）",
                "百分比（％）"]
        left = [head,
                ["事業A", "外部顧客に対する売上高", "80", "64.0",
                 "90", "62.1"],
                ["", "セグメント間の内部売上高", "10", "8.0",
                 "10", "6.9"],
                ["", "計", "90", "72.0", "100", "69.0"],
                ["事業B", "外部顧客に対する売上高", "40", "32.0",
                 "50", "34.5"],
                ["", "セグメント間の内部売上高", "0", "0.0",
                 "0", "0.0"],
                ["", "計", "40", "32.0", "50", "34.5"],
                ["消去", "外部顧客に対する売上高", "0", "0.0",
                 "0", "0.0"],
                ["", "セグメント間の内部売上高", "△10", "△8.0",
                 "△10", "△6.9"],
                ["", "計", "△10", "△8.0", "△10", "△6.9"]]
        right = [head,
                 ["連結", "外部顧客に対する売上高", "120", "96.0",
                  "140", "96.6"],
                 ["", "セグメント間の内部売上高", "0", "0.0",
                  "0", "0.0"],
                 ["", "計", "120", "96.0", "140", "96.6"]]
        body = ("<p>1．セグメント情報</p>" + _table(left)
                + _table(right))
        result = _parse(body)
        self.assertEqual(len(result["segments"]), 1, result["problems"])
        kinds = [r["kind"] for r in result["segments"][0]["rows"]]
        self.assertIn("percent", kinds)

    def test_layout_table_flattened(self):
        inner = _table(SEG_TABLE)
        body = ("<div><table>"
                "<tr><td>摘要</td></tr>"
                "<tr><td><p>1．セグメント情報</p>"
                "<p>当連結会計年度</p><p>（単位：百万円）</p>"
                + inner + "</td></tr></table></div>")
        result = _parse(body)
        self.assertEqual(len(result["segments"]), 1, result["problems"])

    def test_multiline_cell_expansion(self):
        body = ("<p>1．注記</p><p>（単位：百万円）</p>"
                "<div><table>"
                "<tr><td></td><td>金額</td></tr>"
                "<tr><td><p>事業A</p><p>事業B</p></td>"
                "<td><p>100</p><p>50</p></td></tr>"
                "<tr><td>合計</td><td>150</td></tr>"
                "</table></div>"
                "<p>2．セグメント情報</p>"
                "<p>当社は単一セグメントであります。</p>")
        result = _parse(body)
        tables = self._tables(result)
        self.assertEqual(len(tables), 1, result["problems"])
        self.assertEqual([r["label_ja"] for r in tables[0]["rows"]],
                         ["事業A", "事業B", "合計"])

    def test_notes_legitimate_notations(self):
        self.assertEqual(notesblock._cell_value("(8.0％)")[0], "text")
        self.assertEqual(notesblock._cell_value("20％-50％")[0], "text")
        self.assertEqual(notesblock._cell_value("(1）")[0], "text")
        self.assertEqual(notesblock._cell_value("40,000 (40,000)"),
                         ("amount", 40000))
        kind, value = notesblock._cell_value("資本金 70百万円")
        self.assertEqual((kind, value[0] * value[1]),
                         ("amount_unit", 70_000_000))
        self.assertEqual(notesblock._cell_value("112円07銭"),
                         ("decimal", 112.07))
        self.assertEqual(notesblock._cell_value("23,099-")[0], "bad")
        self.assertEqual(notesblock._cell_value("100 50")[0], "bad")

    def test_notes_row_units_and_count_declaration(self):
        body = ("<p>1．注記</p>"
                + _table([["", "前年度", "当年度"],
                          ["当期利益（百万円）", "100", "120"],
                          ["加重平均株式数（千株）", "10", "12"],
                          ["1株当たり当期利益（円）", "10", "10"]])
                + "<p>（単位：千株）</p>"
                + _table([["", "株式数"],
                          ["発行済株式数", "1,000"],
                          ["自己株式数", "100"],
                          ["合計", "1,100"]])
                + "<p>2．セグメント情報</p>"
                "<p>当社は単一セグメントであります。</p>")
        result = _parse(body)
        tables = self._tables(result)
        self.assertEqual(len(tables), 2, result["problems"])
        self.assertEqual(tables[0]["rows"][0]["cells"][1],
                         100_000_000)
        self.assertEqual(tables[0]["rows"][1]["cells"][1], 10_000)
        self.assertEqual(tables[1]["columns"][1]["kind"], "count")

    def test_notes_net_subtotal_and_rollforward(self):
        body = ("<p>1．注記</p><p>（単位：百万円）</p>"
                + _table([["", "金額"],
                          ["債権", "100"],
                          ["控除：貸倒引当金", "△10"],
                          ["債権－純額", "90"],
                          ["その他債権", "50"],
                          ["控除：貸倒引当金", "△5"],
                          ["その他債権－純額", "45"],
                          ["債権－純額合計", "135"]])
                + _table([["", "金額"],
                          ["期首残高", "100"],
                          ["増加額", "20"],
                          ["減少額", "△5"],
                          ["期末残高", "115"]])
                + "<p>2．セグメント情報</p>"
                "<p>当社は単一セグメントであります。</p>")
        result = _parse(body)
        self.assertEqual(len(self._tables(result)), 2,
                         result["problems"])

    def test_notes_source_arithmetic_mismatch_withheld(self):
        body = ("<p>1．注記</p><p>（単位：百万円）</p>"
                + _table([["", "金額"],
                          ["現金", "100"],
                          ["預金", "50"],
                          ["合計", "999"]])
                + "<p>2．セグメント情報</p>"
                "<p>当社は単一セグメントであります。</p>")
        result = _parse(body)
        self.assertEqual(self._tables(result), [])
        self.assertTrue(any(p.endswith(":stack_check")
                            for p in result["problems"]))

    def test_notes_parenthesized_negative_and_unit_label(self):
        body = ("<p>1．注記</p>"
                + _table([["", "金額：百万円 取得原価",
                           "金額：百万円 評価損", "金額：百万円 公正価値"],
                          ["債券", "100", "(5)", "95"],
                          ["株式", "50", "(1)", "49"],
                          ["合計", "150", "(6)", "144"]])
                + "<p>2．セグメント情報</p>"
                "<p>当社は単一セグメントであります。</p>")
        result = _parse(body)
        tables = self._tables(result)
        self.assertEqual(len(tables), 1, result["problems"])
        self.assertEqual(tables[0]["rows"][0]["cells"][2],
                         -5_000_000)

    def test_notes_amount_column_majority_not_reclassified(self):
        # 金額見出し列は割合・件数セルが過半でも percent/count 列へ
        # 再分類しない。割合・件数行は行次元を保持して出し、
        # 金額行だけを円換算する。
        # 単位つき金額見出し（金額（百万円）等）は列ラベルから
        # 除かれるため見出し全体で判定し、金額様見出し
        # （帳簿価額・売上高・取得原価・評価額等）は円単位宣言と
        # 金額セルの存在という構造で判定する
        for rows in (
                [["", "金額"], ["現金", "100"],
                 ["増加率", "12.5％"], ["減少率", "3.0％"],
                 ["構成比", "40.0％"]],
                [["", "金額"], ["現金", "100"],
                 ["件数", "5件"], ["店舗数", "3件"],
                 ["社数", "2社"]],
                [["", "金額（百万円）"], ["現金", "100"],
                 ["増加率", "12.5％"], ["減少率", "3.0％"],
                 ["構成比", "40.0％"]],
                [["", "金額（千円）"], ["現金", "100"],
                 ["件数", "5件"], ["店舗数", "3件"],
                 ["社数", "2社"]],
                [["", "金額（円）"], ["現金", "100"],
                 ["増加率", "12.5％"], ["減少率", "3.0％"],
                 ["構成比", "40.0％"]],
                [["", "残高金額（百万円）"], ["現金", "100"],
                 ["件数", "5件"], ["店舗数", "3件"],
                 ["社数", "2社"]],
                [["", "帳簿価額"], ["現金", "100"],
                 ["増加率", "12.5％"], ["減少率", "3.0％"],
                 ["構成比", "40.0％"]],
                [["", "売上高"], ["現金", "100"],
                 ["件数", "5件"], ["店舗数", "3件"],
                 ["社数", "2社"]],
                [["", "取得原価"], ["現金", "100"],
                 ["増加率", "12.5％"], ["減少率", "3.0％"],
                 ["構成比", "40.0％"]],
                [["", "評価額"], ["現金", "100"],
                 ["件数", "5件"], ["店舗数", "3件"],
                 ["社数", "2社"]],
                # 割合・件数が少数でも金額列への混入として止める
                [["", "金額（百万円）"], ["現金", "100"],
                 ["預金", "50"], ["件数", "5件"], ["合計", "150"]],
                [["", "金額（百万円）"], ["現金", "100"],
                 ["預金", "50"], ["増加率", "12.5％"],
                 ["合計", "150"]],
                # 金額名詞の語尾によらない見出しも構造で守る
                [["", "減損損失"], ["現金", "100"], ["預金", "50"],
                 ["件数", "5件"], ["合計", "150"]],
                [["", "減損損失"], ["現金", "100"],
                 ["増加率", "12.5％"], ["減少率", "3.0％"],
                 ["構成比", "40.0％"]],
                [["", "現金及び預金"], ["現金", "100"],
                 ["増加率", "12.5％"], ["減少率", "3.0％"],
                 ["構成比", "40.0％"]],
                [["", "有形固定資産"], ["現金", "100"],
                 ["増加率", "12.5％"], ["減少率", "3.0％"],
                 ["構成比", "40.0％"]],
                [["", "借入金"], ["現金", "100"],
                 ["増加率", "12.5％"], ["減少率", "3.0％"],
                 ["構成比", "40.0％"]]):
            body = ("<p>1．注記</p><p>（単位：百万円）</p>"
                    + _table(rows)
                    + "<p>2．セグメント情報</p>"
                    "<p>当社は単一セグメントであります。</p>")
            result = _parse(body)
            tables = self._tables(result)
            self.assertEqual(len(tables), 1, (rows, result["problems"]))
            self.assertEqual(tables[0]["columns"][1]["kind"], "amount")
            self.assertTrue(any(
                r["dimension"] in ("percent", "count")
                for r in tables[0]["rows"]), rows)
        # 外貨見出しは decimal 列＋行次元で取り、括弧負数先頭行は
        # 金額行として取る。単位宣言なし・金額セルなしは止める
        for unit, rows, published in (
                ("百万円", [["", "売上高（千ドル）"],
                            ["現金", "100"], ["増加率", "12.5％"],
                            ["減少率", "3.0％"],
                            ["構成比", "40.0％"]], True),
                ("百万円", [["", "売上高（ユーロ）"],
                            ["現金", "100"], ["増加率", "12.5％"],
                            ["減少率", "3.0％"],
                            ["構成比", "40.0％"]], True),
                (None, [["", "減損損失"], ["現金", "100"],
                        ["増加率", "12.5％"], ["減少率", "3.0％"],
                        ["構成比", "40.0％"]], False),
                (None, [["", "現金及び預金"], ["現金", "100"],
                        ["増加率", "12.5％"], ["減少率", "3.0％"],
                        ["構成比", "40.0％"]], False),
                ("百万円", [["", "減損損失"],
                            ["増加率", "12.5％"],
                            ["減少率", "3.0％"]], False),
                ("百万円", [["", "売上高"], ["件数", "5件"],
                            ["店舗数", "3件"]], False),
                ("百万円", [["", "減損損失"], ["現金", "（100）"],
                            ["増加率", "12.5％"],
                            ["減少率", "3.0％"],
                            ["構成比", "40.0％"]], True)):
            decl = ("<p>（単位：" + unit + "）</p>") if unit else ""
            body = ("<p>1．注記</p>" + decl + _table(rows)
                    + "<p>2．セグメント情報</p>"
                    "<p>当社は単一セグメントであります。</p>")
            result = _parse(body)
            tables = self._tables(result)
            self.assertEqual(len(tables), 1 if published else 0,
                             (rows, result["problems"]))
            if published:
                self.assertTrue(any(
                    r["dimension"] == "percent"
                    for r in tables[0]["rows"]), rows)
        # 金額構成比（％）列は割合列として従来どおり取る
        body = ("<p>1．注記</p><p>（単位：百万円）</p>"
                + _table([["", "金額", "金額構成比（％）"],
                          ["現金", "100", "66.7"],
                          ["預金", "50", "33.3"],
                          ["合計", "150", "100.0"]])
                + "<p>2．セグメント情報</p>"
                "<p>当社は単一セグメントであります。</p>")
        result = _parse(body)
        tables = self._tables(result)
        self.assertEqual(len(tables), 1, result["problems"])
        self.assertEqual(tables[0]["columns"][2]["kind"], "percent")

    def test_notes_row_unit_column(self):
        body = ("<p>1．注記</p>"
                + _table([["項目", "単位", "前年度", "当年度"],
                          ["当期利益", "（百万円）", "100", "120"],
                          ["平均株式数", "（千株）", "10", "12"],
                          ["1株当たり利益", "（円）", "10", "10"]])
                + "<p>2．セグメント情報</p>"
                "<p>当社は単一セグメントであります。</p>")
        result = _parse(body)
        tables = self._tables(result)
        self.assertEqual(len(tables), 1, result["problems"])
        self.assertEqual(tables[0]["rows"][1]["cells"][1], 10_000)

    def test_whitelist_general_form_fault_cases(self):
        # 許可形外は修飾の言い換え・区切り・括弧種・次元核・
        # 通貨の種類によらず止める（語彙列挙で受けない）
        seg_head = ("<p>1．セグメント情報</p><p>当連結会計年度</p>"
                    "<p>（単位：百万円）</p>")
        for label in ("ab10a百万円", "SALESVA", "abVA", "売上ABCD"):
            for rows in (
                    [["", label, "事業B", "計", "連結"],
                     ["売上高", "100", "50", "150", "150"]],
                    [["", "事業A", "事業B", "計", "連結"],
                     [label, "100", "50", "150", "150"]]):
                result = _parse(seg_head + _table(rows))
                self.assertEqual(result["segments"], [], label)
        for cell in ("百万円backxofxenvelope", "USD100", "EUR100",
                     "100JPY", "^様子100百万円", "100&lt;&lt;估计&gt;&gt;",
                     "100&lt;&lt;估测&gt;&gt;", "ざ）っくり100百万円",
                     "100（ざ1っくり）", "100（估1量）",
                     "から欄補い100百万円", "空欄つめ100百万円",
                     "空欄詰め100百万円", "通算中位100百万円",
                     "中位個数100百万円", "100（空1欄補い）",
                     "100(空欄補い&gt;&gt;"):
            rows = [["", "事業A", "事業B", "計", "連結"],
                    ["売上高", cell, "50", "150", "150"]]
            result = _parse(seg_head + _table(rows))
            self.assertEqual(result["segments"], [], cell)
            body = ("<p>1．注記</p><p>（単位：百万円）</p>"
                    + _table([["", "金額（百万円）"], ["現金", cell],
                              ["合計", "100"]])
                    + "<p>2．セグメント情報</p>"
                    "<p>当社は単一セグメントであります。</p>")
            tables = self._tables(_parse(body))
            self.assertTrue(
                not tables
                or tables[0]["columns"][1]["kind"] != "amount"
                or tables[0]["rows"][0]["cells"][1] != 100_000_000,
                cell)
        # 英字の桁語・通貨語は完全な単位句でない限り位置・
        # 大小文字によらず止める（列見出し・行ラベル・注記）
        for label in ("sales in thousands", "sales in billions",
                      "revenue in thousands", "事業A in thousands",
                      "thousands sales", "sales thousands",
                      "in thousands", "thousand yen sales",
                      "USD sales", "EUR sales", "JPY sales",
                      "dollar sales", "US dollar sales",
                      "euro sales", "pound sales", "won sales",
                      "yuan sales", "sales in pounds",
                      "Sales in Thousands", "Dollar Sales",
                      "Usd Sales", "Rupee Sales", "sales in millions",
                      "sales in K", "sales in 000",
                      "thousands of dollars sales",
                      "Kip sales", "Bolivar sales", "Cop sales",
                      "Zloty sales", "Yens sales", "Myriad sales",
                      "Percent sales", "Shares sales", "gyen sales",
                      "10 million yen sales", "Half million yen sales",
                      "Double million yen sales",
                      "million yen 10 sales",
                      "sales in 10 millions of yen",
                      "Gourde sales", "Sheqel sales", "Gold sales",
                      "Xcg sales", "Sle sales", "Zwg sales",
                      "Xau sales", "Xdr sales", "Zloties sales",
                      "Koruny sales", "Mcop sales",
                      "Byens sales", "Busds sales", "Cops sales",
                      "Inches sales", "Gourde sales", "Toea sales",
                      "Percentage sales", "Kilowatts sales",
                      "Megabytes sales", "Zetta sales",
                      "Undecillion sales",
                      "Tenfold million yen sales",
                      "Third million yen sales",
                      "10 (million yen) sales",
                      "Laari sales", "Chetrum sales",
                      "Centesimo sales", "Copsales",
                      "Milliondollarsales", "Dollarassets",
                      "Horsepower sales", "Squaremeters sales",
                      "Megapixels sales",
                      "Quattuordecillion sales",
                      "Centillion sales", "Santeem sales",
                      "Denarius sales", "Dollarebitda",
                      "Exbibytes sales",
                      "Unvigintillion sales",
                      "Quadruple million yen sales",
                      "Btc sales", "Bitcoin sales",
                      "Soldo sales", "Litecoin sales",
                      "Dollarreceivables",
                      "Kilopascal sales",
                      "Tresvigintillion sales",
                      "Billionth million yen sales",
                      "Lire sales", "Binancecoin sales",
                      "Dollarreceivable",
                      "Decipascal sales",
                      "Tresquadragintillion sales",
                      "Quintillionth million yen sales",
                      "Toncoin sales", "Dollarfairvalue",
                      "Poundforce sales",
                      "Unquadragintilliard sales",
                      "Twentyfirst million yen sales",
                      "Livre sales", "Hyperliquid sales",
                      "Dollaroperatingexpenses",
                      "Poundal sales",
                      "Quadringentilliard sales",
                      "Twentyfirsts million yen sales",
                      "Mkmkmillion sales",
                      "Googolundecuplex sales",
                      "Render sales", "Dollarcostofsales",
                      "Britishthermalunit sales",
                      "Quadringentimillinillion sales",
                      "Halves million yen sales",
                      "Dodrans Turnover",
                      "Turnover in Dodrans",
                      "Dodrans Japan sales", "Dodranssales",
                      "Dollarcostofgoods",
                      "Dollarcontractassets",
                      "Dodrans Turnover North America United States",
                      "Dodrans。", "ドドランス建て売上高",
                      "斤表示", "石表示", "U S D sales",
                      "ドドランス建売上高", "斤ベース売上高",
                      "挺表示", "U. S. D. sales",
                      "Jall sales",
                      "ドドランスにて表示した売上高",
                      "錠表示", "斤建売上高",
                      "U . S . D . sales",
                      "Mcops sales",
                      "Kcops sales", "Gcops sales",
                      "sales in Mcops", "Dayen sales",
                      "Dajpy sales", "Ducat sales",
                      "Dem sales", "Buck sales",
                      "Tiin sales", "Lwei sales",
                      "Fening sales", "Millime sales",
                      "Schilling sales", "Markka sales",
                      "Penni sales", "Lepton sales",
                      "Guinea sales", "Groat sales",
                      "Centas sales", "Sent sales",
                      "Greenback sales", "Quid sales",
                      "Loonie sales", "Toonie sales",
                      "Aussie sales", "Kiwi sales",
                      "Randjie sales", "Arab sales",
                      "sales in Arab", "Frf sales",
                      "Itl sales", "Esp sales",
                      "Mmillion sales", "Marab sales",
                      "Mpercent sales", "Mdouble sales",
                      "Halier sales", "Oyra sales",
                      "Fiver sales", "Solana sales",
                      "Nil sales", "Pip sales",
                      "Chalkos sales", "Ether sales",
                      "Babbage sales", "Mkmillion sales",
                      "Bushel sales", "Hyperpyron sales",
                      "Optimism sales",
                      "Mkkmillion sales",
                      "Mancus total sales",
                      "Bracteate Japan sales",
                      "Mancussales", "売上高Mancus",
                      "Mancusprofits", "Croeseidrevenues",
                      "Mancus Fees", "収入Mancus",
                      "売上高マンカス", "マンカス売上高",
                      "売上高斤",
                      "ドドランスで表示した売上高",
                      "単位がドドランス売上高",
                      "斤を単位とする売上高",
                      "斤-ベース売上高",
                      "斤・表示売上高",
                      "斤で換算した売上高",
                      "単位は斤売上高",
                      "壱斤", "膳表示", "US D sales",
                      "ドドランス標記売上高",
                      "ドドランス（標記）売上高",
                      "ドドランスを基礎とした売上高",
                      "単位、ドドランス", "貨幣はドドランス",
                      "斤標記売上高", "斤を介した売上高",
                      "艘表示", "一錠", "垓斤",
                      "ドドランス・標記", "ドドランス…対価",
                      "一艘掲記", "（一艘）売上高",
                      "建値はドドランス", "建値斤",
                      "恒河沙斤", "どどらんす標記",
                      "US-D標記", "階標記", "は斤",
                      "ドドランス・申告", "申告ドドランス",
                      "申告斤", "斤・申告", "ドドランス//申告",
                      "どどらんす・標記", "壹斤",
                      "（申告）ドドランス", "ドドランス受け取り",
                      "一頁申告", "US-D・標記",
                      "ドドランス標記事業", "申告ドドランス事業",
                      "ドドランス・その他・申告",
                      "二輪車用ドドランス標記",
                      "部門によるドドランス・申告売上高",
                      "事業別ドドランス標記", "地域基準斤申告",
                      "店舗でのどどらんす標記",
                      "部門によるUS-D・標記", "事業斤申告",
                      "会社斤・申告", "工場申告斤", "事業間申告",
                      "申告斤です", "どどらんす標記です",
                      "売上高どどら", "申告でな",
                      "申告US-D・標記", "U-D・標記", "一秤申告",
                      "秤・標記", "申告秤", "一束申告",
                      "ドドランス・申告・内訳明細情報一覧表の"
                      "各項目に関する説明文の合計額等に関する"
                      "注記売上高", "ドドランス対策標記事業",
                      "ドル申告", "事業斤",
                      "秤報告", "報告秤", "秤報告事業",
                      "U-D報告", "U-D報告事業", "報告UK事業",
                      "（秤報告）", "ドル・その他・申告",
                      "ユーロ・その他・報告",
                      "レート・その他・申告", "レート報告事業",
                      "報告レート事業", "レート申告売上高",
                      "部門によるレート報告売上高",
                      "二輪車用レート報告",
                      "ドドランス取得事業", "取得ドドランス事業",
                      "一盞申告", "盞・取得", "取得盞",
                      "盞取得事業", "一盞売上高", "（一盞）",
                      "U-D取得事業", "取得UK事業", "申告&amp;でな",
                      "売上高.どどら", "ド報告事業", "ド取得事業",
                      "申告ド事業", "集合秤報告事業",
                      "U-D報告対策事業",
                      "内訳明細情報、一覧表の各項目、金額の合計"
                      "に関する説明文US-D・標記",
                      "内訳明細情報、一覧表の各項目、金額の合計"
                      "に関する説明文一秤申告",
                      "申告でな内訳明細情報一覧表の各項目に関する"
                      "説明文の合計額等に関する注記です",
                      "ドル申告事業内訳明細情報、一覧表の各項目、"
                      "金額の合計に関する説明文",
                      "レート申告営業所", "申告ドル費用",
                      "秤取得営業所", "盞報告営業所",
                      "報告UK営業所", "ド報告営業所",
                      "ドドランス公示事業", "公示ドドランス事業",
                      "ドル・その他・公示", "秤公示事業",
                      "U-D公示事業", "公示UK事業", "ドル調達",
                      "ドル・他・申告", "レート株式申告事業",
                      "申告他レート事業", "U1申告事業",
                      "申告U-1事業", "U.S取得事業",
                      "ドル申告支店内訳明細情報、一覧表の各項目、"
                      "金額の合計に関する説明文",
                      "ドドランス購買事業内訳明細情報一覧表の"
                      "各項目に関する説明文の合計額等に関する"
                      "注記です",
                      # 句点の後置・前置・挿入、単字カタカナと
                      # 宣言語の区切り挟み、英字1字コード、
                      # 未登録単独漢字、同義語と未知語の区切り
                      # 複合、長文接頭接尾、混書・略語・単字尾
                      "レート申告営業所。", "。レート申告営業所",
                      "申告。レート営業所", "猫報。告営業所",
                      "ド・申告営業所", "ド、公示費用",
                      "ド/税金情報", "ド-申告営業所",
                      "U申告営業所", "申告U営業所",
                      "U・申告営業所", "Ｕ公示事業",
                      "猫申告営業所", "申告猫営業所",
                      "猫・申告営業所", "龍公示事業",
                      "公示龍事業", "猫配達営業所",
                      "公示・ドドランス事業",
                      "ドドランス・公示グループ",
                      "その他・ドドランス事業",
                      "あ" * 45 + "猫申告営業所",
                      "猫申告営業所" + "あ" * 45,
                      "あ" * 45 + "ド・申告営業所",
                      "ドる申告営業所", "ゆーろ公示事業",
                      "IT公示営業所", "EBITDA公示費用",
                      "レート申", "レート公",
                      # 散文例外・句読点・単字コードの位置と
                      # 挟み・単独漢字の挿入と終端と位置・
                      # 単字カタカナ字形・略語挿入・複合許可の
                      # 内側・偶数漢字と接辞漢字
                      "レート申告営業所あいう。",
                      "レート申告営業所である。",
                      "レート申告営業所。あいう",
                      "IT公示営業所です。",
                      "猫申告営業所…", "…猫申告営業所",
                      "猫…申告営業所", "猫申告営業所.",
                      "申告営業所U", "U 申告営業所",
                      "Uあ申告営業所", "U&amp;X申告営業所",
                      "申告Uあ営業所", "猫＆申告営業所",
                      "申告1猫営業所", "猫あ申告営業所",
                      "猫（申告）営業所", "猫申告売上",
                      "申告猫金額", "猫営業所申告",
                      "猫事業取得", "ヶ申告営業所",
                      "申告ヵ営業所", "カ月申告営業所",
                      "ド・申告額",
                      "ド・申告営業所部門会社工場支店本社本部"
                      "地域店舗分野市場",
                      "ITあ申告営業所", "IT公示基準営業所",
                      "IT公示関連営業所", "IT公示金融営業所",
                      "ドドランス・猫プロダクツ事業",
                      "ドドランス・公示プロダクツ事業",
                      "猫龍申告営業所", "申告猫龍営業所",
                      "前申告営業所", "申告前営業所",
                      "猫龍産申告営業所",
                      # 散文例外の文形・単字カタカナ挟み・
                      # 英字コードと同義語・宣言語の尾・
                      # 複合許可の修飾語
                      "レート申告営業所はとおり。",
                      "は猫申告営業所です。",
                      "猫申告営業所はあいうえおかきくけこ"
                      "さしすせそたちつてとです。",
                      "ド・・申告営業所", "ド1申告営業所",
                      "申告営業所・・ド", "申告営業所あド",
                      "U開示営業所", "開示営業所U",
                      "ITあ開示営業所", "猫申告営業所1",
                      "猫申告営業所（注）", "猫申告窓口1",
                      "猫決済営業所1",
                      "ドドランス・猫龍プロダクツ事業",
                      "ドドランス・産業猫プロダクツ事業",
                      "あ" * 45 + "U申告営業所",
                      "U申告営業所" + "あ" * 45,
                      # 散文例外の核・単字カタカナ助詞挟み・
                      # 英字コード同居の終端・宣言語位置文法・
                      # 複合許可の組合せ
                      "部門会社工場支店本社本部地域店舗、"
                      "レート申告営業所はとおりです。",
                      "申告レート営業所を参照ください。",
                      "猫申告営業所に該当します。",
                      "猫伝達損益はとおりです。",
                      "ドは申告営業所", "申告営業所はド",
                      "ヶは申告営業所",
                      "イ．申告営業所はあいうえおかきくけこ"
                      "さしすせそたちつてとです。",
                      "U開示項目", "開示項目IT",
                      "猫開示窓口1", "開示猫区分1",
                      "猫決済項目", "決済猫方法",
                      "猫決済営業所備考", "決済決済営業所",
                      "猫注決済営業所",
                      "ドドランス・産業日本プロダクツ事業",
                      "セグメント・産業申告プロダクツ事業",
                      # 余分な要素の同居（接辞・所有格・英字
                      # コード長さ・宣言語位置・散文節・列挙）
                      "非決済事業はとおりです。",
                      "仕入事業上はとおりです。",
                      "1．申告項目はあいうえおかきくけこ"
                      "さしすせそたちつてとです。",
                      "（イ）開示営業所はあいうえおかきくけこ"
                      "さしすせそたちつてとです。",
                      "レートから公表営業所はとおりです。",
                      "開示営業所のド", "申告猫項目のド",
                      "申告項目備考のド", "申告営業所3ヶ月間",
                      "U非開示", "開示前U", "U開示及項目",
                      "開示項目IFRS", "U123申告営業所", "AI伝達",
                      "非決済営業所", "決済非営業所",
                      "保有保管事業", "猫の決済営業所",
                      "猫申告営業所備考欄", "猫郵送損益",
                      # 余分な要素の同居の境界（修飾語後置・
                      # 区切り・所有格・英字コード・散文述語）
                      "申告営業所連結", "申告事業書", "申告区域猫",
                      "報知営業所猫", "申告営業所・猫",
                      "（注）猫開示営業所", "一覧表開示項目",
                      "開示一覧表項目", "猫龍虎開示項目",
                      "申告営業所猫龍虎", "申告・項目のド",
                      "申告項目、のド", "申告項目・のド",
                      "AI購入・営業所", "U12取得", "取得U12",
                      "表示科目等IFRS", "U猫龍", "猫龍U",
                      "申告事業Usa",
                      "猫開示項目は以下の通りです。",
                      "申告営業所猫は以下の通りです",
                      "申告営業所の猫はとおりです。",
                      "その1．猫開示営業所はとおりです。",
                      "申告営業所猫である。",
                      # 余分な要素の同居の一般形（同義語・尾・
                      # 前置・中置・区切り・所有格・英字コード・
                      # 散文主語、括弧単位の迂回を含む）
                      "報知営業所猫龍", "猫龍報知営業所",
                      "連結報知営業所", "報知猫龍営業所",
                      "申告営業所開示", "申告連結価格猫",
                      "申告連結価格等", "開示産業猫価格",
                      "申告販売代理店猫", "開示猫龍虎豹営業所",
                      "備考及開示項目", "取得営業所猫龍",
                      "申告事業は猫", "申告事業から猫",
                      "申告営業所猫あい", "申告項目のど",
                      "申告項目の龍", "申告項目の1", "申告部のド",
                      "AI項目のド", "申告項目のド（百万円）",
                      "U.購入", "購入.U", "Uは購入", "購入はU",
                      "U猫龍・営業所", "IFRS16表示科目猫龍虎豹",
                      "表示科目猫龍虎豹IFRIC", "猫申告項目Usa",
                      "申告事業猫龍虎豹狼Usa1",
                      "報知営業所猫は以下の通りでございます。",
                      "猫報知営業所は以下の通りでございます",
                      "猫龍虎豹申告営業所は以下の通りでございます。",
                      "申告の営業所の猫は以下の通りでございます。",
                      "レートレート申告営業所は以下の通りでございます。",
                      "その1．報知営業所猫は以下のとおりです。",
                      # 余分な要素の同居の一般形（既知修飾語・
                      # 名詞・ひらがな助動詞・接辞・及並・長い
                      # 既知語列・所有格単字・英字コード区切り・
                      # 散文主語・括弧単位の名前側）
                      "連結開示営業所", "開示連結営業所",
                      "開示営業所日本", "資産開示営業所",
                      "開示営業所内訳", "報知営業所海外",
                      "取得連結営業所", "連結取得営業所",
                      "取得営業所海外", "開示前後内外営業所",
                      "開示日本海外営業所", "連結及開示科目",
                      "産業個別及開示項目", "申告です営業所猫龍",
                      "です申告営業所猫龍", "申告営業所猫龍です",
                      "猫龍です開示営業所",
                      "医療機器信用損失構造改革退職所得報酬勤務"
                      "関係整理住宅損害銀行証券申告営業所猫龍",
                      "申告価格の1", "プラン項目のド",
                      "U...購入", "購入---U", "U（注）購入",
                      "申告営業所内訳明細一覧状況IFRS",
                      "IFRS16表示科目あい",
                      "申告営業所猫龍を参照されたい。",
                      "猫龍申告営業所の内容は以下のとおりです。",
                      "当社の申告連結営業所は以下のとおりで"
                      "あります。",
                      "第100．申告連結営業所は以下のとおりです。",
                      "連結申告営業所（百万円）",
                      "申告営業所猫龍売上高百万円相当",
                      "連結開示価格", "申告連結価格内訳", "申告として営業所猫龍", "として申告営業所猫龍", "申告営業所猫龍における", "猫龍として開示営業所", "取得事業として海外", "報知営業所として猫龍", "申告へ費用日本", "日本開示1営業所", "取得・事業海外", "連結保険営業所", "前払連結営業所", "前払営業所海外", "報道事業海外", "連結貸借営業所", "貸借連結営業所", "申費用日本", "取得価格日本", "連結取得価格", "取得連結価格", "申告支局猫龍", "開示日本価格", "申告12価格", "開示海外単価", "個別開示項目あかさ", "公表市場価格として", "表示科目としてIFRS", "申告猫龍の猫", "取得事業海外は上記のとおりです。", "第100．申告連結営業所は上記のとおりです。", "なお保険事業海外は上記のとおりです。", "当社の申告連結営業所は上記のとおりであります。", "あかさ申告営業所（百万円）", "申告によれば営業所（百万円）", "保険事業海外売上高百万円相当", "申告営業所あかさ売上高百万円相当", "申告として営業所における猫龍", "として申告における営業所猫龍", "猫龍として開示営業所における", "申告営業所として日本における", "および申告営業所猫龍", "申告および費用日本", "連結および開示営業所", "申告営業所および猫龍", "連結・運営営業所", "運営・連結営業所", "猫龍連結施設", "連結猫龍施設", "申告日本グループ", "申告支援課猫龍", "申個別営業所", "申告アジア営業所", "アジア営業所猫龍", "申告営業所のあか", "申告営業所その他の猫", "取得事業海外も上記のとおりです。", "申告地域日本をご覧ください。", "当社における報道営業所猫龍は上記のとおりです。", "連結・営業所猫龍営業利益百万円相当", "申告および連結営業所および猫龍虎豹", "申告における連結営業所における猫龍虎豹", "アジア連結営業所", "連結アジア営業所", "アジア欧州営業所", "アジアヨーロッパ営業所", "アジア・連結営業所", "連結カナダ事業", "開示連結内訳", "連結申告構成", "申告ホールディングス猫龍", "猫龍申告ホールディングス", "連結ホールディングス猫龍", "申告日本ホールディングス", "申告財団猫龍", "申告委員会猫龍", "連結ネットワーク猫龍", "申告猫龍局虎豹", "猫龍所申告虎豹", "申告猫龍体", "申告営業所その他の内訳明細", "申告部門その他の虎豹狼", "申告営業所を通じて猫龍", "連結を通じて開示営業所", "申告に基づき項目猫龍", "連結・カナダ部門", "申告猫龍申告", "連結猫龍内訳", "申告開示内訳猫龍", "連結ネットワーク猫龍虎豹", "アジアカ事業", "申告開示内訳", "連結日本内訳猫龍", "セグメント申告猫龍", "連結ネットワークカナダ事業", "連結猫課", "申告する連結内訳猫龍", "非申告内訳猫龍", "申告開示内訳猫龍および虎豹", "申告開示内訳猫龍営業利益百万円相当", "連結ネットワーク猫龍虎豹は上記のとおりです。", "内訳営業所その他の内訳明細", "連結営業所の内訳", "（申告開示内訳猫龍）", "連結（猫龍内訳）", "事業A（連結猫龍内訳）", "カアジア事業", "内訳申告猫龍", "アジア内訳猫龍", "申告内訳その他の内訳", "未申告内訳猫龍", "連結カナダ事業", "内訳連結海外内訳", "予算実績内訳", "予算実績内訳猫龍", "開示公表の内訳", "連結日本の内訳", "内訳アジアヨーロッパ内訳", "ネットワーク猫龍内訳", "予算内訳猫龍", "内訳予算猫龍", "見通しネットワーク猫龍", "申告営業所その他内訳", "申告内訳その他の連結", "連結営業所のアジア", "申告開示内訳明細一覧状況内容猫龍は上記のとおりです。", "申告開示内訳明細一覧状況内容猫龍であります", "（申告開示）内訳猫龍", "（内訳申告）猫龍", "アジア・カネットワーク事業", "申告・猫龍", "猫龍基準表示科目", "申告開示内訳猫龍に対する事業", "その他猫龍内訳", "申告開示公表ネットワーク", "申告内訳のネットワーク", "申告営業所その他あかさ", "予算前期へ構成", "内訳予算実績合計", "予算営業合計", "前期営業利益", "内訳開示公表一覧", "内訳連結海外一覧", "予算内訳猫非龍", "連結明細猫長龍", "アジア南米残高", "ネットワーク猫龍内容", "ネットワークの猫龍合計", "連結ネットワーク・ス", "申告その他猫龍", "猫龍その他の内訳", "申告する営業所のネットワーク", "事業A（猫龍内訳）", "（猫龍虎豹）事業", "予算実績見通し", "申告開示公表", "内訳申告開示ネットワーク", "実績明細一覧状況内訳猫龍", "予算実績の内訳猫龍", "明細有価証券猫龍", "内訳有価証券猫龍", "予算実績猫龍", "連結ネットワーク内容は以下のとおりです", "申告営業所内容を表す", "内訳明細内容である", "申告する合計の連結", "申告する合計のネットワーク", "内容123猫龍", "内容協会猫龍", "内容資産猫龍", "有形固定猫龍", "申告開示への該当状況あか", "予算の実績合計", "予算実績見通し猫龍", "事業申告開示合計", "予算実績合計猫龍", "売上予算合計", "予算売上合計", "申告の開示合計", "申告および開示合計", "アジアネットワーク・プロ事業", "予算実績合計猫龍に対する事業", "事業する営業所その他事業", "事業する営業所の内訳", "有形固定あか", "申告もの開示合計", "個別開示項目その他", "申告猫開示合計", "予算実績内訳猫龍事業部門会社科目店舗工場支店本社営業所項目費用",
                      # 異種修飾の積み重ねと新語彙の残り
                      "予算実績人数", "予算売上実績合計",
                      "提出承認残高", "申告四半期合計",
                      "北海道関東内訳は下記のとおりです",
                      "ネットワーク猫事業", "月額年額比率",
                      "売上予算収益合計", "研究開発売上高",
                      "（北海道東北事業）", "アジア／欧州残高",
                      "主要な北海道東北内容", "提出する明細の内訳",
                      "予算実績における合計", "金額経常利益事業",
                      "東北クラウド猫事業", "調査猫合計",
                      "当連結会計年度における事業の状況は以下の猫龍とおりであります",
                      # 新語彙・新地理名・指標名詞の積み重ね等
                      "監査税務合計", "神奈川埼玉合計",
                      "金額数量件数合計", "価格売上収益合計",
                      "予算----実績合計", "その他（単位：猫龍）",
                      "一般管理ネットワーク合計",
                      "猫龍虎監査税務合計", "監査的猫税務合計",
                      "申告しております事業の合計",
                      "提出した企画部の内訳",
                      "監査税務内訳は以下のとおりでございます",
                      "主要な神奈川埼玉内容猫龍",
                      "監査税務合計各種猫龍", "事業A﹙猫龍﹚",
                      "報告セグメントの売上高及び利益に関する"
                      "情報は以下のとおりです猫龍虎",
                      # 新意味分野・新地理名・指標名詞の積み重ね等（修正73）
                      "降雨降雪合計", "野球柔道合計", "横浜神戸合計",
                      "重量容積密度合計", "上限予算実績", "予算実績上限",
                      "降雨と降雪合計", "予算の実績の合計", "一般管理予算",
                      "国内不動産費用予算合計",
                      "申告させていただいております営業所の合計",
                      "重量容積内訳は下記の表のとおりです",
                      "堅調な横浜神戸内容猫龍", "アンモニアカーボン事業",
                      "横浜神戸合計諸般猫龍", "重量容積における合計",
                      "予算実績としての部門",
                      # 新意味分野・新地理名・新指標・新見出し語等（修正74）
                      "鉄道船舶合計", "野鳥昆虫合計", "惑星恒星合計",
                      "酸素水素合計", "赤色青色合計", "帽子手袋合計",
                      "沼津磐田合計", "ペルーコロンビア合計",
                      "圧力流量回転合計", "累計予算実績", "予算実績集計",
                      "沼津と磐田と焼津合計", "予算の実績の監査の合計",
                      "予算実績としての監査部門",
                      "予算実績における監査の内訳",
                      "その他（単位換算済）", "（百万円単位）事業A",
                      "予麒麟算実績合計", "予鳳凰的算実績合計",
                      "一時的な鉄道船舶内容猫龍",
                      "バイオマスソフトウェア事業",
                      "クラウドプラットフォーム事業",
                      # 修飾積み重ね・新見出し語・単位括弧悪用等（修正75）
                      "上腕前腕合計", "味噌醤油残高", "竹林藤花合計",
                      "北見千歳合計", "ウィーン・トリノ事業",
                      "粘度硬度強度合計", "伸度強度残高",
                      "予算実績世帯数", "中計予算実績",
                      "桜花梅花中計", "アルトオーケストラ事業",
                      "スマートフォンタブレット事業",
                      "粘度および硬度および強度残高",
                      "粘度の硬度の強度の合計",
                      "その他（単位換算後）", "その他（百万円相当額）",
                      "（百万円単位）", "報告セグメント野球柔道合計",
                      "野球柔道合計調整消去",
                      "粘度硬度に関する強度の合計",
                      "粘度硬度強度における合計",
                      "野球させていただく所存です営業所の合計",
                      # 修飾積み重ね・件数尾辞・換算括弧悪用等（修正76）
                      "地下鉄路線バス合計", "路線バス客船残高",
                      "星雲銀河総和", "予算実績本数", "総和予算実績",
                      "テニスゴルフ事業", "サーバーファイアウォール事業",
                      "星雲ないし銀河合計", "福岡ないし佐賀ないし長崎合計",
                      "その他（為替換算後）", "（為替換算後）その他",
"全社共通星雲銀河合計",
                      "星雲銀河合計直接原価", "星雲銀河内鬱訳",
                      "福岡佐賀事鬱業", "星雲銀河に係る彗星の合計",
                      "予算実績を通じて監査の合計",
                      "堅調な福岡佐賀内容麒麟",
                      # 未知積み重ね・件数尾辞・カタカナ積み重ね等（修正77）
                      "松柏杉檜分類", "杉檜松柏工程", "予算実績画数",
                      "松柏杉檜冊数", "画数予算実績", "画数松柏杉檜",
                      "ピアノバイオリン事業", "ソファテーブル事業",
                      "バンコク・クアラルンプール事業",
                      "偏差偏り合計", "偏り偏差残高",
                      "松柏・杉檜合計", "松柏同時に杉檜合計",
                      "松柏杉檜内瑪瑙的訳",
                      "松柏杉檜合計報告セグメントの売上高及び利益に"
                      "関する情報は以下のとおりです",
                      # 要素積み重ね・動詞形容詞積み重ね等（修正78）
                      "青空白雲動向", "事業青空白雲赤城",
                      "金銀銅鉄匹数", "猫犬合計",
                      "サッカーテニス事業", "ピザ・グラタン事業",
                      "働く歌う合計", "高い安い合計",
                      "加重平均回帰係数合計", "一般管理金銀銅鉄",
                      "青空および白雲部門", "青空 白雲合計",
                      "東京大阪に応じた名古屋の合計",
                      "東京大阪残高東京",
                      "一進一退の東京大阪内容金銀",
                      "青空白雲事業報告セグメントの売上高及び利益に"
                      "関する情報は以下のとおりです",
                      # 要素積み重ね・動詞ない形積み重ね等（修正79）
                      "テレビミキサー事業", "倉庫工場合計",
                      "整形外科神経内科残高", "太陽月光係数",
                      "係数太陽月光", "ピアノギタースカラー",
                      "紅茶・コーヒー事業", "カード・コマ事業",
                      "働かない泳がない合計", "走って跳んで合計",
                      "ギターーピアノ事業", "ピアノギタピアノー事業",
                      "ｺｰﾋｰｺｺｱ事業", "凧風船合計",
                      "ピアノギターバイオリン部門",
                      "報告セグメントの売上高及桜花梅花事業び利益に"
                      "関する情報は以下のとおりです",
                      # 要素・動詞活用形・形容詞積み重ね等（修正80）
                      "バスセダン事業", "アムステルダム・パリ事業",
                      "ウィンドウバス事業", "走ります跳びます合計",
                      "働け歌え合計", "走れる踊れる合計",
                      "赤い青い世帯数", "会員数赤い青い",
                      "赤い世帯数青い合計", "①②事業",
                      "柴犬灰狼セグメント", "今バス事業",
                      "第1バス事業", "野猫第1柴犬合計",
                      "桃子・芒果合計", "バスタクシバスー事業",
                      "予の算実績合計",
                      "報告セグメントの売上高及林檎蜜柑内訳び利益に"
                      "関する情報は以下のとおりです",
                      # 要素・受身形・漢数字積み重ね等（修正81）
                      "ワルツタンゴ事業", "ワルツータンゴ事業",
                      "アテナ・ヘラ事業", "カメラとスマートフォン合計",
                      "一二事業", "壱弐事業", "走られる跳ばれる合計",
                      "柔道剣道区画数", "区画数柔道剣道",
                      "三味線琴音研究所", "柔道の剣道残高",
                      "多少非常に合計", "静かな賑やかな合計",
                      "報告セグメントの売上高及とても非常に合計び利益に"
                      "関する情報は以下のとおりです",
                      # 要素・代名詞・漢数字積み重ね等（修正82）
                      "コーラサイダー事業", "コーラーサイダー事業",
                      "プリン・パイ事業", "コーラソコーラーダ事業",
                      "廿卅事業", "壹貳事業", "私僕合計",
                      "ますますくっきり合計", "爽やかな麗らかな合計",
                      "見られる売れる合計", "鯛魚の鮪漁残高",
                      "孔雀白鳥診療所", "孔雀白鳥羽数", "羽数孔雀白鳥",
                      "報告セグメントの売上高及立春啓蟄内訳び利益に"
                      "関する情報は以下のとおりです",
                      # 要素・代名詞・漢数字積み重ね等（修正83）
                      "アボカドマンゴー事業", "アボカドーマンゴー事業",
                      "ケトル・ミル事業", "アアボカドボカドマンゴー事業",
                      "一の二事業", "お前貴方合計",
                      "投げられる捕れる合計", "真珠の珊瑚残高",
                      "真珠珊瑚残高の", "アボカドーアボカド事業",
                      "あなたあんた事業当事業年度に係る計算書類の"
                      "注記は以下のとおりであります",
                      "報告セグメントの売上高及彗星流星び利益に"
                      "関する情報は以下のとおりです",
                      # 新分野要素・漢数字接続・長音重なり等（修正84）
                      "チワワプードル事業", "エダムーゴーダ事業",
                      "バゲッターチワワ事業", "天道虫松虫水族館",
                      "一の二の一事業", "一と二事業", "百の千事業",
                      "壱の弐事業", "百秭事業", "泳がない投げない合計",
                      "コーラーーーー事業", "蜜蜂（注）（注）蟻巣合計",
                      "あかねあおい合計当事業年度に係る計算書類の"
                      "注記は以下のとおりであります",
                      # 新分野カタカナ・漢数字新字・副詞積み重ね等（修正85）
                      "アネモネクロッカス事業", "アネモネークロッカス事業",
                      "ツル・ペンギン事業", "モヒートーーマルガリータ事業",
                      "モヒートモヒートマルガリータ事業", "廿の卅事業",
                      "廿と洞合計", "澗劫事業", "急激に顕著に合計",
                      "牡丹花芍薬花内訳は下記の如くであります",
                      "玄武岩花崗岩残高彗星",
                      "かなり相当に合計当事業年度に係る計算書類の"
                      "注記は以下のとおりであります",
                      # 新分野カタカナ・丸囲み字・大数中黒接続等（修正86）
                      "カマンベールパルメザン事業",
                      "カマンベールーパルメザン事業",
                      "アニメ映画・ウエスタン事業",
                      "ウエスタンーカマンベール事業",
                      "㊒㊕事業", "㊒・㊕合計", "劫・澗事業",
                      "客船船室貨物船倉合計", "客船船室と貨物船倉合計",
                      "知れる見られる合計",
                      "真鯛味噌汁醤油味塩麹鰹節合計",
                      "天守閣櫓門前内訳は下記の如くであります。",
                      "かなり相当に合計当事業年度に係る計算書類の"
                      "注記は以下のとおりであります",
                      # 新分野カタカナ・丸英字・動詞語尾反復等（修正87）
                      "サッカーバレーボール事業",
                      "サッカーーバレーボール事業",
                      "ハーブティー・モカ事業",
                      "銀河系星雲団競技場", "作業場銀河系星雲団",
                      "Ⓐ・Ⓑ合計", "ⒶⒼ事業",
                      "会います見ます合計", "読まない見ない内訳",
                      "銀河系       星雲団合計",
                      "積乱雲層積雲内訳は下記の如くであります。",
                      "クッキーーサッカー事業",
                      "こちらそちら事業当事業年度に係る計算書類の"
                      "注記は以下のとおりであります",
                      # 新分野要素・動詞活用反復・助詞挿入等（修正88）
                      "アジサイウメ事業", "アジサイーウメ事業",
                      "アジサイ・ウメ事業", "サクラーチワワ事業",
                      "深海魚漁港区体育館", "巡視船鉋工場合計",
                      "鉄床場と鉋工場合計",
                      "会い直す作り直す合計", "読んである書いてある内訳",
                      "決算の実績合計", "決算実績合計の",
                      "決算実績合計深海魚",
                      "燕巣塔鶯啼谷内訳は下記の如くであります。",
                      "さくらうめのはな合計当事業年度に係る計算書類の"
                      "注記は以下のとおりであります",
                      # 新分野要素・動詞活用反復・助詞挿入等（修正89）
                      "クスクスタコス事業", "クスクスータコス事業",
                      "クロワッサン・ナン事業", "銀河団星雲帯測候所",
                      "星雲帯溶岩流冷凍庫", "琴柱台鼓皮面合計",
                      "琴柱台の鼓皮面残高", "健康増進磬子台仏壇厨",
                      "代表的な琴柱台鼓皮面内容星雲帯",
                      "見てしまう聞いてしまう合計",
                      "見てみる聞いてみる内訳",
                      "あめあがりゆきどけ合計当事業年度に係る計算書類の"
                      "注記は以下のとおりであります",
                      # 新分野要素の積み重ね・指標語接続等（修正90）
                      "カブトムシクワガタムシ事業",
                      "アリ・クワガタムシ事業", "アリーガ事業",
                      "積乱雲巻積雲事務局",
                      "スヴァールバルヤンマイエン事業", "兎牛事業",
                      "事業123", "事業A2026", "第123事業",
                      "積乱雲事業合計", "売上高積乱雲",
                      "積乱雲売上高", "売上高・玄武岩合計",
                      "事業A（積乱雲）", "在庫日数回転日数合計",
                      "代表的な積乱雲巻積雲内容高積雲",
                      "積乱雲巻積雲合計健康増進",
                      "ｶﾌﾞﾄﾑｼｸﾜｶﾞﾀﾑｼ事業",
                      "積乱雲" + "あ" * 51 + "巻積雲合計",
                      "古い積乱雲巻積雲合計",
                      "積乱雲巻積雲においては高積雲の合計",
                      # 新分野要素の積み重ね・組織/分類尾辞等（修正91）
                      "恒星光度惑星軌道合計", "下刈り回数主伐面積合計",
                      "アキタイヌコーギー事業",
                      "アキタイヌーコーギー事業",
                      "アンドラエストニア事業", "恒星光度惑星軌道協会",
                      "恒星光度惑星軌道科", "山川事業", "星雲事業",
                      "決恒星光度算実績合計",
                      "テティラノサウルスィラノサウルス"
                      "トリケラトプス事業",
                      "営業利益・酸化還元合計",
                      "再購入率推奨度指数合計",
                      "恒星光度主惑星軌道合計",
                      "厚い恒星光度惑星軌道合計",
                      "出汁素材煮汁濃度人材育成",
                      "下刈り回数と主伐面積合計",
                      "恒星光度型惑星軌道合計", "恒星光度売掛金",
                      # 新分野要素の積み重ね・組織/分類尾辞等（修正92）
                      "筆圧変化墨色濃淡合計", "胎土粒度釉薬配合合計",
                      "ダイヤモンドルビー事業",
                      "ダイヤモンドールビー事業",
                      "フィジートンガ事業", "筆圧変化墨色濃淡審議会",
                      "筆圧変化墨色濃淡亜門", "鳥魚事業",
                      "草木花葉事業", "決筆圧変化算実績合計",
                      "ダダイヤモンドイヤモンドルビー事業",
                      "営業利益・筆圧変化合計",
                      "客室稼働率客室単価合計",
                      "筆圧変化主墨色濃淡合計",
                      "厚い筆圧変化墨色濃淡合計",
                      "国際交流筆圧変化墨色濃淡合計",
                      "筆圧変化と墨色濃淡合計",
                      "筆圧変化型墨色濃淡合計", "筆圧変化売掛金",
                      "亜筆圧変化墨色濃淡合計",
                      "筆圧変化墨色濃淡対策室",
                      # ブロック対・地名/新分野要素の積み重ね等（修正93）
                      "堤防高さ土砂堆積合計",
                      "堤防高さと土砂堆積合計",
                      "気圧配置・風向風速・降水強度合計",
                      "火山ガス量地殻変動合計",
                      "置き配率値不在率値合計",
                      "アルバハイチ事業", "エダムブリー事業",
                      "エダムーブリー事業",
                      "ティラノサウルストリケラトプス事業",
                      "潮位変化事業合計",
                      "気圧配置789風向風速合計",
                      "売上高潮位変化", "潮位変化売上高",
                      "売上高・潮位変化合計",
                      "子育て支援気圧配置風向風速合計",
                      # 混合ブロック対・接続、動詞命令形対、
                      # 地名位置、新分野要素の積み重ね等（修正94）
                      "デジタル化保存媒体合計",
                      "デジタル化と絞り値合計",
                      "絞り値のデジタル化事業",
                      "下水処理送水ポンプ合計",
                      "在庫数量及び棚卸差異部門",
                      "会え見ろ合計", "見ろ会え内訳",
                      "オーレスンデンマーク事業",
                      "デンマークスヴァールバル事業",
                      "アクションアドベンチャー事業",
                      "アクションーアドベンチャー事業",
                      "モノポリーカタン事業", "お玉鍋事業",
                      "列車運行営業利益", "営業利益列車運行",
                      "岸壁延長荷役機械商業振興",
                      "交流室管制塔下滑走路長",
                      # 新分野要素の組織尾辞・複合語・指標語接続・
                      # 形容詞句・括弧内、動詞可能形の対等（修正95）
                      "耕地面積播種面積交流課",
                      "アイリスアネモネ事業",
                      "アイリスーアネモネ事業",
                      "アルジェリアアンゴラ事業",
                      "森林面積造林面積健康増進",
                      "健康増進森林面積造林面積",
                      "漁獲量値営業利益", "営業利益耕地面積",
                      "便利な耕地面積播種面積合計",
                      "交流課耕地面積播種面積",
                      "ピザ・カルパッチョ事業",
                      "耕地面積播種面積上目",
                      "寝られる走れる合計",
                      "事業A（耕地面積）",
                      "（耕地面積）事業A",
                      "アンドロメダカシオペヤオリオン部門",
                      # 新分野要素の積み重ね・長音・中黒接続・
                      # 組織尾辞・複合語・指標語接続・と接続・
                      # 分類尾辞・括弧内等（修正96）
                      "ヘリウムネオン事業",
                      "アオサーアオノリ事業",
                      "アゼルバイジャンアルメニア事業",
                      "枠調整数検眼件数統括課",
                      "交流室視力検査度数測定",
                      "視力検査度数測定合計商業振興",
                      "交通安全針交換数電池交換残高",
                      "視力検査営業利益", "営業利益視力検査",
                      "乾燥工程と伸び率値合計",
                      "乾燥工程伸び率値合計",
                      "アルゴン・リチウム事業",
                      "視力検査度数測定上目",
                      "事業A（視力検査）",
                      "（視力検査）事業A",
                      "クオーツフローライトマラカイト部門",
                      # 新分野要素の積み重ね・長音・中黒接続・
                      # 組織尾辞・複合語・指標語接続・括弧内・
                      # 半角・助詞句・長散文埋め込み等（修正97）
                      "アクイラカシオペア事業",
                      "アクイラーカシオペア事業",
                      "アルバニアウクライナ事業",
                      "女王蜂数巣箱点検交流事業団",
                      "交流局巣箱点検蜂群管理",
                      "原料浸漬蒸煮工程人権啓発",
                      "児童福祉原料浸漬蒸煮工程",
                      "巣箱点検営業利益",
                      "営業利益巣箱点検蜂群管理",
                      "エルダーフラワー・マテ事業",
                      "事業A（巣箱点検蜂群管理）",
                      "（巣箱点検蜂群管理）事業A",
                      "ｶﾏﾝﾍﾞｰﾙﾌﾞﾘｰ事業",
                      "巣箱点検蜂群管理を契機として採蜜量値部門",
                      "原料浸漬蒸煮工程内訳前連結会計年度のセグメント情報等の開示に関する事項は次のとおりです",
                      "巣箱点検                                                   蜂群管理合計",
                      # 新分野要素の積み重ね・長音・地名・
                      # 組織尾辞前置・分類尾辞・複合語・
                      # 丸数字接続・指標語接続・括弧内・
                      # 半角・助詞句・長散文埋め込み等（修正98）
                      "イルゼキカルゼイ事業",
                      "イルゼキーカルゼイ事業",
                      "キルバニアクルゼニア事業",
                      "交流審議会漆液精製木地選別",
                      "漆液精製木地選別偶蹄亜目",
                      "漆液精製木地選別合計伝統芸能継承",
                      "①②③⒈⒉⒊事業", "⒈⒉⒊⒋⒌⒍事業",
                      "漆液精製営業利益",
                      "営業利益漆液精製木地選別",
                      "事業A（漆液精製木地選別）",
                      "（漆液精製）事業A",
                      "ｻﾞﾙﾒｱｷﾙﾊﾞｲ事業",
                      "ザルメアキルバイトルネウ部門",
                      "漆液精製木地選別を契機として下塗作業部門",
                      "漆液精製木地選別前連結会計年度のセグメント情報等の開示に関する事項は次のとおりです",
                      "漆液精製                                                   木地選別合計",
                      # 新分野要素のカタカナ積み重ね・長音接続・
                      # 地名積み重ね・分野横断積み重ね（修正99）
                      "カルノアアカルノアイ事業",
                      "カルノアアーカルノアイ事業",
                      "ケルザニアソルビニア事業",
                      "繭煮熟紙湿し合計",
                      "セルノアセルノイ事業",
                      "セルノアーセルノイ事業",
                      "セルノシアセルノニア事業",
                      "交流協議会楮皮剥取煮熟工程",
                      "楮皮剥取煮熟工程営業利益",
                      "事業A（楮皮剥取煮熟工程）",
                      # 新分野要素のカタカナ積み重ね・長音接続・
                      # 地名積み重ね・指標語接続・組織尾辞前置（修正100）
                      "カルノチカルノツ事業",
                      "カルノチーカルノツ事業",
                      "カルノニアソルキニア事業",
                      "硝子熔解吹竿操作数合計",
                      "交流同盟会硝子熔解吹竿操作数",
                      "営業利益硝子熔解吹竿操作数",
                      "事業A（硝子熔解吹竿操作数）"):
            for rows in (
                    [["", label, "事業B", "計", "連結"],
                     ["売上高", "100", "50", "150", "150"]],
                    [["", "事業A", "事業B", "計", "連結"],
                     [label, "100", "50", "150", "150"]]):
                result = _parse(seg_head + _table(rows))
                self.assertEqual(result["segments"], [], label)
            body = ("<p>1．注記</p><p>（単位：百万円）</p>"
                    + _table([["", label], ["現金", "100"],
                              ["合計", "100"]])
                    + "<p>2．セグメント情報</p>"
                    "<p>当社は単一セグメントであります。</p>")
            tables = self._tables(_parse(body))
            self.assertTrue(
                not tables
                or tables[0]["columns"][1]["kind"] != "amount"
                or tables[0]["rows"][0]["cells"][1] != 100_000_000,
                label)
        # 桁が重なる複合は等価と確定せず止める
        for label in ("百万Myen sales", "M million yen sales"):
            rows = [["", label, "事業B", "計", "連結"],
                    ["売上高", "100", "50", "150", "150"]]
            result = _parse(seg_head + _table(rows))
            self.assertEqual(result["segments"], [], label)
        # 完全な単位句は表単位と照合して通し、食い違えば止める
        for label in ("sales in millions of yen", "millions of yen",
                      "million yen sales", "North America",
                      "United States", "sales", "revenue", "Sales",
                      "Real Estate", "million-yen sales",
                      "¥ million sales", "M yen sales",
                      "sales in Myen", "myen sales", "mJPY sales",
                      "Myens sales", "EBITDA sales", "Brazil", "Egypt",
                      "Denmark", "Canada", "Brazil sales",
                      "Accounting sales", "Caribbean sales",
                      "Bond sales", "Grant sales",
                      "Grant Japan sales", "Grant total sales",
                      "Accounting Japan sales",
                      "Japan total sales", "Hong Kong",
                      "Middle East", "Totalsales", "Japansales",
                      "Operatingincome", "百分比",
                      "Japan Charges", "日本収入",
                      "部門による売上高", "店舗での売上高",
                      "部門基準売上高", "二輪車用クラッチ",
                      "四輪車用クラッチ", "事業部による売上高",
                      "ウエアラブル・産業プロダクツ事業",
                      "AI事業", "報告セグメント", "輸出事業",
                      "ドドランス・産業プロダクツ事業",
                      "開示事業", "主要な為替レートは以下のとおりです。",
                      "イ．各セグメントの売上高は以下のとおりです。",
                      "未行使のオ", "契約上のキ", "従業員給付",
                      "資本的支出", "非流動資産", "税引前利益",
                      "未決済残高",
                      "公表市場価格", "個別開示項目",
                      
                      "医療機器事業", "信用損失費用", "生命保険費用", "海外技術系事業",
                      "金融費用の内訳は、以下のとおりであります。",
                      "各報告セグメントの事業内容は、以下のとおりであります。",
                      "棚卸資産の内訳は、次のとおりです。",
                      "マーケティングソリューション事業",
                      "エネルギートレード事業", "アジア事業",
                      "欧州事業", "国内事業", "海外事業",
                      "期末残高", "研究開発費",
                      "監査事業", "税務部門", "ドイツ事業",
                      "ネットワークシステム事業",
                      "降雨事業", "野球部門", "横浜事業", "スイス事業",
                      "メタバース事業", "ドローン事業",
                      "北海道および東北残高",
                      "売上高（単位：百万円相当）",
                      "鉄道事業", "沼津事業", "ペルー事業",
                      "バイオマス事業", "センサー事業",
                      "事業A（百万円単位）",
                      "その他（百万円単位）", "アジア・パシフィック事業",
                      "コンシューマ事業", "ショッピングセンター事業",
                      "その他（単位：百万円相当）",
                      "テニス事業", "サーバー事業", "福岡事業",
                      "北海道および東北残高", "（単位：百万円）",
                      "松柏事業", "ピアノ事業",
                      "ソファ事業", "バンコク事業",
                      "ヘルスケア・スキンケア事業",
                      "契約残存年数",
                      "青空事業", "サッカー事業", "ピザ事業",
                      "青空部門", "ピザ部門",
                      "太陽事業", "コーヒー事業",
                      "桜花部門", "ギターー事業",
                      "バス事業", "トラック事業",
                      "ウィンドウ事業", "カメラ事業",
                      "ワルツ事業", "ピアノ事業", "コーラ事業",
                      "孔雀事業", "サイダー事業",
                      "アボカド事業", "マンゴー事業",
                      "真珠事業", "アボカドー事業",
                      "チワワ事業", "エダム事業",
                      "蜜蜂事業", "チワワー事業",
                      "アネモネ事業", "モヒートー事業",
                      "彗星事業", "彗星部門",
                      "カマンベール事業", "ウエスタンー事業",
                      "真鯛事業", "㊒事業", "劫事業",
                      "サッカー事業", "サッカーー事業",
                      "銀河系事業", "Ⓐ事業", "クッキー事業",
                      "アジサイ事業", "サクラー事業", "ウメ事業",
                      "ダックスフント事業", "唐辛子部門",
                      "クスクス事業", "クスクスー事業", "ナン事業",
                      "アンドロメダ事業", "フォックストロット事業",
                      "ガス田事業",
                      # 単独要素＋事業は通常形（修正90）
                      "カブトムシ事業", "クワガタムシ事業",
                      "ツバメ事業", "サクラ事業",
                      "スヴァールバル事業", "卓球事業",
                      # 単独要素＋事業は通常形（修正91）
                      "アキタイヌ事業", "オリオン事業", "アンドラ事業",
                      "刺し網長事業", "受け身形事業",
                      # 単独要素＋事業は通常形（修正92）
                      "ダイヤモンド事業", "フィジー事業",
                      "アサリ事業", "型取り法事業",
                      "盆踊り歌事業",
                      # 単独要素＋事業は通常形（修正93）
                      "堤防高さ事業", "アルバ事業",
                      "エダム事業", "キューバ事業",
                      "ブリティッシュショートヘア事業",
                      # 単独要素・単独地名＋事業は通常形（修正94）
                      "アクション事業", "モノポリー事業",
                      "エストニア事業", "デンマーク事業",
                      "クラシックミュージック事業",
                      # 単独要素・単独地名＋事業は通常形（修正95）
                      "アイリス事業", "エジプト事業",
                      "マンゴー事業", "トマト事業",
                      # 単独要素・単独地名＋事業は通常形（修正96）
                      "ヘリウム事業", "アゼルバイジャン事業",
                      "アオサ事業", "クオーツ事業",
                      # 単独要素・単独地名＋事業は通常形（修正97）
                      "アクイラ事業", "エストニア事業",
                      "ｶﾏﾝﾍﾞｰﾙ事業", "カマンベール事業",
                      # 単独要素・単独地名・単独記号＋事業は通常形（修正98）
                      "ザルメア事業", "ザルメキア事業",
                      "ｻﾞﾙﾒｱ事業", "ヴェルミア事業", "①事業",
                      # 単独要素＋事業は通常形（修正99）
                      "カルノアア事業", "紙湿し事業",
                      "セルノア事業", "セルノニア事業",
                      # 単独要素＋事業は通常形（修正100）
                      "カルノチ事業", "ソルキチ事業",
                      "ソルキシア事業"):
            rows = [["", label, "事業B", "計", "連結"],
                    ["売上高", "100", "50", "150", "150"]]
            result = _parse(seg_head + _table(rows))
            self.assertEqual(len(result["segments"]), 1,
                             (label, result["problems"]))
        # 単独要素＋合計は通常形だが、列見出しでは合計列の
        # 役割になるため、行ラベルとして通ることを確かめる
        for label in ("星雲帯合計", "銀河団合計",
                      "積乱雲合計", "玄武岩合計",
                      "下刈り回数合計", "漬け込み液合計",
                      "麹菌株合計",
                      # 単独要素＋合計は通常形（修正92）
                      "型取り法合計", "盆踊り歌合計",
                      "借景構成合計",
                      # 単独要素・助詞句・確立形は通常形（修正93）
                      "地殻変動合計", "柴犬合計",
                      "連結財務諸表の資産合計",
                      "マーケティングソリューション事業",
                      # 単独ブロック・助詞句・確立形は通常形（修正94）
                      "送水ポンプ事業", "絞り値合計",
                      "報告セグメント資産合計",
                      "海外製造系及びサービス系事業",
                      # 単独要素・通常形は通す（修正95）
                      "予約件数合計", "光冬事業",
                      "事業A（百万円）",
                      # 単独要素・通常形は通す（修正96）
                      "検眼件数合計", "山島事業",
                      # 単独要素・通常形は通す（修正97）
                      "星虹合計", "星虹事業",
                      # 単独漢字対＋事業／合計は通常形（修正98）
                      "龘靐事業", "龘靐合計",
                      # 単独要素＋合計は通常形（修正99）
                      "紙湿し合計", "繭煮熟合計",
                      "龖龗事業",
                      # 単独要素＋合計は通常形（修正100）
                      "龖龗合計"):
            rows = [["", "事業A", "事業B", "計", "連結"],
                    [label, "100", "50", "150", "150"]]
            result = _parse(seg_head + _table(rows))
            self.assertEqual(len(result["segments"]), 1,
                             (label, result["problems"]))
        rows = [["", "million yen sales", "事業B", "計", "連結"],
                ["売上高", "100", "50", "150", "150"]]
        result = _parse(
            "<p>1．セグメント情報</p><p>当連結会計年度</p>"
            "<p>（単位：千円）</p>" + _table(rows))
        self.assertEqual(result["segments"], [])
        # 通常形は通す（列見出し単位後置形を含む）
        for label in ("事業A（百万円）", "営業利益（百万円）",
                      "その他及び修正消去（百万円）",
                      "前連結会計年度（百万円）", "EBITDA", "SALES",
                      "事業A（連結・百万円相当）"):
            rows = [["", label, "事業B", "計", "連結"],
                    ["売上高", "100", "50", "150", "150"]]
            result = _parse(seg_head + _table(rows))
            self.assertEqual(len(result["segments"]), 1,
                             (label, result["problems"]))
        rows = [["", "事業A", "事業B", "計", "連結"],
                ["売上高", "100百万円（注）", "50", "150", "150"]]
        result = _parse(seg_head + _table(rows))
        self.assertEqual(len(result["segments"]), 1,
                         result["problems"])


if __name__ == "__main__":
    unittest.main()
