"""注記ラベルの文法（labelgrammar）の直接テスト。"""
import re
import unittest

from pipeline.statements import labelgrammar


class NormalLabelContractTest(unittest.TestCase):
    def test_empty_and_none_are_normal(self):
        for text in (None, "", " ", "\u3000"):
            with self.subTest(text=text):
                self.assertIs(labelgrammar.normal_label(text), True)

    def test_typical_normal_labels(self):
        for text in (
                "売上高", "営業利益", "経常利益", "売上収益",
                "有形固定資産", "のれん", "現金及び預金",
                "販売費及び一般管理費", "法人税等",
                "親会社株主に帰属する当期純利益",
                "事業A", "その他", "連結", "個別", "合計",
                "研究開発", "売上高及び売上高",
                "EBITDA", "SALES", "sales", "Brazil", "Hong Kong",
                "North America", "Cebrace",
                "売上高（百万円）", "売上高（％）", "売上高（件）",
                "その他及び修正消去（百万円）"):
            with self.subTest(text=text):
                self.assertIs(labelgrammar.normal_label(text), True)

    def test_structural_and_unknown_labels_are_rejected(self):
        for text in (
                "ab10a百万円", "SALESVA", "abVA", "売上ABCD",
                "sales in thousands", "sales in millions of yen",
                "USD sales", "million yen sales", "Dodrans。",
                "マンカス売上高", "売上高マンカス", "ざっくり売上高",
                "売上高（空欄補い）", "売上高（ざっくり）",
                "売上高・売上高", "売上高の売上高",
                'ha"目安"', "千円%目安相当", "事業A（個別」千円）",
                "あ" * 45 + "猫申告営業所",
                "IT公示営業所", "猫龍申告営業所", "売上高斤",
                "ドドランス標記売上高",
                "売上高（百万円程度）", "売上高（百万円見込み）",
                "売上高（百万円換算前）", "売上高（ユーロ千）",
                "売上高（US$千）", "売上高（豪ドル建て）",
                "売上高（一万万円）", "売上高（十億円）",
                "売上高（100万円）", "売上高（k円）",
                "売上高（M円）", "株式会社テスト", "有限会社テスト"):
            with self.subTest(text=text):
                self.assertIs(labelgrammar.normal_label(text), False)

    def test_stacking_rule_group_boundaries(self):
        # 修正75・76（二要素の積み重ね＋事業）から修正75〜78の型までの
        # 代表例。単独要素＋事業は通し、積み重ね・接続は止める。
        cases = {
            "ピアノ事業": True,
            "サッカー事業": True,
            "桜花事業": True,
            "売上高及び営業利益": True,
            "ピアノバイオリン事業": False,
            "ピアノ・バイオリン事業": False,
            "ピアノ及びバイオリン事業": False,
            "サッカー・テニス事業": False,
            "桜花梅花事業": False,
            "桜花・梅花事業": False,
            "売上高・営業利益": False,
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertIs(labelgrammar.normal_label(text), expected)


class LabelUnitsContractTest(unittest.TestCase):
    def setUp(self):
        labelgrammar._LABEL_UNITS_CACHE.clear()

    def assertUnits(self, text, expected):
        self.assertEqual(labelgrammar.label_units([text]), expected, text)

    def test_empty_and_none_inputs(self):
        self.assertEqual(labelgrammar.label_units([]), set())
        self.assertEqual(labelgrammar.label_units([None]), set())
        self.assertUnits("", set())
        self.assertUnits("売上高", set())

    def test_yen_coefficients(self):
        cases = {
            "売上高（円）": {1},
            "売上高（千円）": {1000},
            "売上高（百万円）": {1000000},
            "売上高（億円）": {100000000},
            "売上高（十億円）": {1000000000},
            "売上高（１００万円）": {1000000},
            "売上高（k円）": {1000},
            "売上高（M円）": {1000000},
            "売上高（G円）": {1000000000},
            "売上高（T円）": {1000000000000},
            "金額：百万円": {1000000},
            "売上高（in millions of yen）": {1000000},
            "million yen (売上高)": {1000000},
            "売上高 million yen": {1000000},
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertUnits(text, expected)

    def test_unknown_markers_and_dimensions(self):
        cases = {
            "マンカス売上高": {"unknown:マンカス売上高"},
            "売上高（ざっくり百万円）": {"unknown:ざっくり百万円"},
            "売上高（百万円程度）": {"unknown:百万円程度"},
            "売上高（百万円見込み）": {"unknown:百万円見込み"},
            "売上高（百万円換算前）": {"unknown:百万円換算前"},
            "売上高（約百万円）": {"unknown:約百万円"},
            "売上高（ユーロ千）": {"unknown:ユーロ千"},
            "売上高（千USD）": {"unknown:USD"},
            "売上高（m円）": {"unknown:m円"},
            "売上高（一万万円）": {"unknown:一万万円"},
            "件数（件）": {"unknown:件"},
            "株式数（株）": {"unknown:株"},
            "従業員数（名）": {"unknown:名"},
            "面積（㎡）": {"unknown:m2"},
            "重量（kg）": {"unknown:kg"},
            "距離（km）": {"unknown:km"},
            "時間（時間）": {"unknown:時間"},
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertUnits(text, expected)

    def test_unknown_percent(self):
        for text in ("売上高（％）", "売上高（%）", "構成比（％）"):
            with self.subTest(text=text):
                self.assertUnits(text, {"unknown:%"})

    def test_denominator_units(self):
        cases = {
            "売上高（円/株）": {"1/株"},
            "売上高（千円/株）": {"1000/株"},
            "売上高（百万円／株）": {"1000000/株"},
            "売上高（円・株）": {"1/株"},
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertUnits(text, expected)

    def test_unit_conflict(self):
        self.assertUnits(
            "売上高（百万円）売上高（千円）",
            {1000, 1000000, "unknown:unit-conflict"})
        self.assertUnits(
            "売上高（百万円）（千円）",
            {1000, 1000000, "unknown:unit-conflict",
             "unknown:売上高（百万円）（千円）"})
        self.assertEqual(
            labelgrammar.label_units(
                ["売上高（百万円）", "売上高（千円）"]),
            {1000, 1000000, "unknown:unit-conflict"})

    def test_single_string_cache_returns_fresh_set(self):
        cache = labelgrammar._LABEL_UNITS_CACHE
        first = labelgrammar.label_units(["売上高（百万円）"])
        self.assertEqual(first, {1000000})
        first.add(1000)
        first.add("polluted")
        second = labelgrammar.label_units(["売上高（百万円）"])
        self.assertEqual(second, {1000000})
        self.assertIsNot(first, second)
        self.assertEqual(cache["売上高（百万円）"], frozenset({1000000}))
        self.assertIsInstance(cache["売上高（百万円）"], frozenset)

    def test_multi_string_input_skips_single_cache(self):
        cache = labelgrammar._LABEL_UNITS_CACHE
        result = labelgrammar.label_units(
            ["売上高（百万円）", "売上高（千円）"])
        self.assertEqual(result, {1000, 1000000, "unknown:unit-conflict"})
        self.assertEqual(cache, {})

    def test_whitelist_and_unit_declaration_forms(self):
        cases = {
            "売上高（百万円）": {1000000},
            "その他及び修正消去（百万円）": {1000000},
            "売上高（連結・百万円相当）": {1000000},
            "売上高（千円相当）": {1000},
            "売上高（円換算後）": {1},
            "売上高百万円単位": {1000000},
            "売上高千円相当": {1000},
            "売上高円": {1},
            "単位：百万円": {1000000},
            "表示単位：百万円": {1000000},
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertUnits(text, expected)

    def test_english_phrase_recursion(self):
        cases = {
            "in millions of yen sales": {1000000},
            "sales in millions of yen": {1000000},
            "売上高（in thousands of yen）": {1000},
            "売上高（JPY million）": {1000000},
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertUnits(text, expected)


class SharedHelperContractTest(unittest.TestCase):
    def test_public_interface(self):
        self.assertEqual(
            labelgrammar.__all__, ["normal_label", "label_units"])

    def test_norm_unit_text(self):
        self.assertEqual(labelgrammar._norm_unit_text(None), "")
        self.assertEqual(labelgrammar._norm_unit_text(" 売上高 "), "売上高")
        self.assertEqual(
            labelgrammar._norm_unit_text("１００万円"), "100万円")
        self.assertEqual(
            labelgrammar._norm_unit_text("￥１，０００"), "¥1,000")
        self.assertEqual(labelgrammar._norm_unit_text("Cafe\u0301"), "Cafe")
        self.assertEqual(labelgrammar._norm_unit_text("ｱｲｳ"), "アイウ")
        self.assertEqual(
            labelgrammar._norm_unit_text("【百万円】"), "【百万円】")

    def test_parse_unit_expr(self):
        cases = {
            "百万円": 1000000,
            "千円": 1000,
            "100万円": 1000000,
            "JPY million": 1000000,
            "円/株": "1/株",
            "千円/株": "1000/株",
            "USD million": "unknown:USDmillion",
            "千ドル": "unknown:千ドル",
            "％": "unknown:%",
            "㎡": "unknown:m2",
            "2016年": None,
            "売上高": None,
            "": None,
            None: None,
        }
        for expr, expected in cases.items():
            with self.subTest(expr=expr):
                self.assertEqual(
                    labelgrammar._parse_unit_expr(expr), expected)

    def test_dimension_unit(self):
        cases = {
            "%": "%",
            "％": "%",
            "件": "件",
            "㎡": "m2",
            "km/h": "km/h",
            "時間": "時間",
            "2016年": None,
            "売上高": None,
            "面積": None,
        }
        for expr, expected in cases.items():
            with self.subTest(expr=expr):
                self.assertEqual(
                    labelgrammar._dimension_unit(expr), expected)

    def test_unit_dimension_regex(self):
        for unit in ("%", "件", "㎡", "km", "kg", "時間", "℃", "dB"):
            with self.subTest(unit=unit):
                self.assertTrue(
                    re.fullmatch(labelgrammar._UNIT_DIMENSION, unit))
        for text in ("謎", "売上高", "A"):
            with self.subTest(text=text):
                self.assertFalse(
                    re.fullmatch(labelgrammar._UNIT_DIMENSION, text))

    def test_bracket_patterns(self):
        for text in ("（百万円）", "(百万円)", "【百万円】",
                     "〔百万円〕", "＜百万円＞", "«百万円»",
                     "「百万円」"):
            with self.subTest(text=text):
                m = re.fullmatch(
                    labelgrammar._BRACKET_OPEN + r"(.+)"
                    + labelgrammar._BRACKET_CLOSE, text)
                self.assertIsNotNone(m)
                self.assertEqual(m.group(1), "百万円")


if __name__ == "__main__":
    unittest.main()
