"""pipeline.convert_core の property-based tests。

Silver 変換の中核 (数値・スケール・符号・単位・期間・要素名) について、
通常の例示テストでは拾い切れない入力の組み合わせで不変条件を検査する。
ネットワーク・実データには依存せず、Hypothesis の derandomize で決定的に
実行する。
"""
import io
import os
import sys
import unittest
import zipfile
from decimal import Decimal, InvalidOperation

from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st
from lxml import etree

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline import convert_core  # noqa: E402

PBT_EXAMPLES = int(os.environ.get("HYPOTHESIS_MAX_EXAMPLES", "50"))
PBT = settings(max_examples=PBT_EXAMPLES, deadline=None, derandomize=True,
               database=None,
               suppress_health_check=[HealthCheck.differing_executors])

XBRL_NS = convert_core.XBRL_NS
XSI_NS = convert_core.XSI_NS
IX_NS = convert_core.IX_NS

MEASURE = st.from_regex(r"[A-Za-z][A-Za-z0-9_]*:[A-Za-z][A-Za-z0-9_]*", fullmatch=True)
PREFIX_BASE = st.from_regex(r"[A-Za-z][A-Za-z0-9_-]{0,12}", fullmatch=True)
DOC_ID = st.from_regex(r"[A-Z0-9]{4,10}", fullmatch=True)


def _group_digits(n, sep):
    digits = str(n)
    groups = []
    while digits:
        groups.insert(0, digits[-3:])
        digits = digits[:-3]
    return sep.join(groups)


@st.composite
def decimal_text(draw):
    """カンマ区切りを含みうる数値文字列と、その Decimal を返す。"""
    whole = draw(st.integers(min_value=0, max_value=999_999))
    frac_len = draw(st.integers(min_value=0, max_value=4))
    frac = (draw(st.integers(min_value=0, max_value=10 ** frac_len - 1))
            if frac_len else 0)
    negative = draw(st.booleans())
    use_commas = draw(st.booleans())
    whole_s = f"{whole:,}" if use_commas else str(whole)
    sign = "-" if negative else ""
    if frac_len:
        text = f"{sign}{whole_s}.{frac:0{frac_len}d}"
    else:
        text = f"{sign}{whole_s}"
    spaces = draw(st.sampled_from(["", " ", "  "]))
    return f"{spaces}{text}{spaces}", Decimal(text.replace(",", ""))


def _expected_after_scale(value, scale):
    expected = value * (Decimal(10) ** scale) if scale is not None else value
    return Decimal(0) if expected == 0 else expected


def _xbrl_xml(*, value_text, scale=None, measure="iso4217:JPY",
              context_id="c1", context_ref=None, start="2025-04-01",
              end="2026-03-31", dimension_xml="", nil=False, unit=True):
    if context_ref is None:
        context_ref = context_id
    scale_attr = "" if scale is None else f' scale="{scale}"'
    nil_attr = ' xsi:nil="true"' if nil else ""
    unit_ref = ' unitRef="u1"' if unit else ""
    unit_xml = (
        f'<xbrli:unit id="u1"><xbrli:measure>{measure}</xbrli:measure>'
        f"</xbrli:unit>" if unit else "")
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<xbrli:xbrl xmlns:xbrli="{XBRL_NS}" xmlns:xsi="{XSI_NS}" '
        'xmlns:iso4217="http://www.xbrl.org/2003/iso4217" '
        'xmlns:ex="http://example.test/2025-11-01/2025-11-02/ex">'
        f'<xbrli:context id="{context_id}">'
        '<xbrli:entity><xbrli:identifier scheme="http://example.test">'
        "E00001</xbrli:identifier></xbrli:entity>"
        f'<xbrli:period><xbrli:startDate>{start}</xbrli:startDate>'
        f'<xbrli:endDate>{end}</xbrli:endDate></xbrli:period>'
        f"{dimension_xml}</xbrli:context>"
        f"{unit_xml}"
        f'<ex:Item contextRef="{context_ref}"{unit_ref}{scale_attr}{nil_attr}>'
        f"{value_text}</ex:Item></xbrli:xbrl>"
    ).encode("utf-8")


def _inline_xml(*, value_text, scale=None, measure="iso4217:JPY",
                format_attr="ixt:numdotdecimal", sign=None,
                context_id="c1", context_ref=None, start="2025-04-01",
                end="2026-03-31", dimension_xml="", nil=False, unit=True,
                continuation=None):
    if context_ref is None:
        context_ref = context_id
    scale_attr = "" if scale is None else f' scale="{scale}"' 
    sign_attr = "" if sign is None else f' sign="{sign}"'
    format_value = f' format="{format_attr}"' if format_attr else ""
    nil_attr = ' xsi:nil="true"' if nil else ""
    unit_ref = ' unitRef="u1"' if unit else ""
    cont_attr = f' continuedAt="{continuation[0]}"' if continuation else ""
    cont_xml = (
        f'<ix:continuation id="{continuation[0]}">'
        f"{continuation[1]}</ix:continuation>" if continuation else "")
    unit_xml = (
        f'<xbrli:unit id="u1"><xbrli:measure>{measure}</xbrli:measure>'
        f"</xbrli:unit>" if unit else "")
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<xbrli:xbrl xmlns:xbrli="{XBRL_NS}" xmlns:ix="{IX_NS}" '
        f'xmlns:xsi="{XSI_NS}" xmlns:ex="http://example.test/2025-11-01/'
        '2025-11-02/ex">'
        f'<ix:header><ix:resources><xbrli:context id="{context_id}">'
        '<xbrli:entity><xbrli:identifier scheme="http://example.test">'
        "E00001</xbrli:identifier></xbrli:entity>"
        f'<xbrli:period><xbrli:startDate>{start}</xbrli:startDate>'
        f'<xbrli:endDate>{end}</xbrli:endDate></xbrli:period>'
        f"{dimension_xml}</xbrli:context>{unit_xml}"
        "</ix:resources></ix:header>"
        f'<ix:nonFraction name="ex:Item" contextRef="{context_ref}"{unit_ref}'
        f'{format_value}{scale_attr}{sign_attr}{nil_attr}{cont_attr}>'
        f"{value_text}</ix:nonFraction>{cont_xml}</xbrli:xbrl>"
    ).encode("utf-8")


class NormalizePrefixPropertyTest(unittest.TestCase):
    @PBT
    @given(
        base=PREFIX_BASE,
        dates=st.lists(st.dates().map(lambda d: d.isoformat()),
                       min_size=0, max_size=3),
        numbers=st.lists(st.integers(0, 999999).map(str),
                         min_size=0, max_size=3),
    )
    def test_trailing_date_and_numeric_segments_are_stripped(self, base,
                                                             dates, numbers):
        suffix = []
        for pair in zip(dates, numbers):
            suffix.extend(pair)
        if not suffix:
            suffix = [dates[0]] if dates else [numbers[0]] if numbers else []
        uri = "http://disclosure.example/" + "/".join([base, *suffix])
        self.assertEqual(convert_core.normalize_prefix(uri), base)
        self.assertEqual(convert_core.normalize_prefix(uri + "/"), base)

    @PBT
    @given(
        first=PREFIX_BASE,
        second=st.from_regex(r"[A-Za-z][A-Za-z0-9_-]{0,12}", fullmatch=True),
    )
    def test_non_special_tail_is_kept(self, first, second):
        uri = f"http://disclosure.example/{first}/{second}"
        self.assertEqual(convert_core.normalize_prefix(uri), second)

    def test_empty_uri_returns_empty(self):
        self.assertEqual(convert_core.normalize_prefix(""), "")
        self.assertEqual(convert_core.normalize_prefix("/"), "")
        self.assertEqual(convert_core.normalize_prefix("2025-01-01"),
                         "2025-01-01")
        self.assertEqual(convert_core.normalize_prefix("123"), "123")
        self.assertEqual(convert_core.normalize_prefix("ex/2025-01-01"),
                         "ex")
        self.assertEqual(convert_core.normalize_prefix("ex/123"), "ex")


class ParseUnitsPropertyTest(unittest.TestCase):
    @PBT
    @given(measure=MEASURE)
    def test_simple_measure_is_preserved(self, measure):
        root = etree.fromstring(
            f'<xbrli:unit xmlns:xbrli="{XBRL_NS}" id="u1">'
            f"<xbrli:measure>{measure}</xbrli:measure></xbrli:unit>")
        self.assertEqual(convert_core.parse_units(root), {"u1": measure})

    @PBT
    @given(
        nums=st.lists(MEASURE, min_size=1, max_size=3),
        dens=st.lists(MEASURE, min_size=0, max_size=3),
    )
    def test_divide_joins_numerator_and_denominator_in_order(self, nums,
                                                              dens):
        num_xml = "".join(
            f"<xbrli:unitNumerator><xbrli:measure>{m}</xbrli:measure>"
            "</xbrli:unitNumerator>" for m in nums)
        den_xml = "".join(
            f"<xbrli:unitDenominator><xbrli:measure>{m}</xbrli:measure>"
            "</xbrli:unitDenominator>" for m in dens)
        root = etree.fromstring(
            f'<xbrli:unit xmlns:xbrli="{XBRL_NS}" id="u1">'
            f"<xbrli:divide>{num_xml}{den_xml}</xbrli:divide></xbrli:unit>")
        expected = "/".join(nums)
        if dens:
            expected += " per " + "/".join(dens)
        self.assertEqual(convert_core.parse_units(root), {"u1": expected})

    def test_unit_without_measure_or_divide_is_empty(self):
        root = etree.fromstring(
            f'<xbrli:unit xmlns:xbrli="{XBRL_NS}" id="u1"/>')
        self.assertEqual(convert_core.parse_units(root), {"u1": ""})

    def test_empty_measure_text_is_empty(self):
        root = etree.fromstring(
            f'<xbrli:unit xmlns:xbrli="{XBRL_NS}" id="u1">'
            "<xbrli:measure/></xbrli:unit>")
        self.assertEqual(convert_core.parse_units(root), {"u1": ""})


class ParseContextsPropertyTest(unittest.TestCase):
    @PBT
    @given(
        start=st.dates(),
        end=st.dates(),
        instant=st.booleans(),
    )
    def test_period_start_end(self, start, end, instant):
        if instant:
            period = f"<xbrli:instant>{start.isoformat()}</xbrli:instant>"
            expected_start = expected_end = start.isoformat()
        else:
            period = (f"<xbrli:startDate>{start.isoformat()}</xbrli:startDate>"
                      f"<xbrli:endDate>{end.isoformat()}</xbrli:endDate>")
            expected_start, expected_end = start.isoformat(), end.isoformat()
        root = etree.fromstring(
            f'<xbrli:xbrl xmlns:xbrli="{XBRL_NS}">'
            '<xbrli:context id="c1"><xbrli:entity>'
            '<xbrli:identifier scheme="http://example.test">E1'
            "</xbrli:identifier></xbrli:entity>"
            f"<xbrli:period>{period}</xbrli:period></xbrli:context>"
            "</xbrli:xbrl>")
        contexts = convert_core.parse_contexts(root)
        self.assertEqual(set(contexts), {"c1"})
        self.assertEqual(contexts["c1"], (expected_start, expected_end, ""))

    @PBT
    @given(members=st.lists(
        st.from_regex(r"[A-Za-z][A-Za-z0-9_]{0,10}:[A-Za-z][A-Za-z0-9_]{0,10}",
                      fullmatch=True),
        min_size=1, max_size=4))
    def test_explicit_members_are_joined_with_semicolons(self, members):
        dim_xml = "".join(
            f"<xbrldi:explicitMember dimension=\"d{i}\">{m}"
            "</xbrldi:explicitMember>"
            for i, m in enumerate(members))
        root = etree.fromstring(
            f'<xbrli:xbrl xmlns:xbrli="{XBRL_NS}" '
            'xmlns:xbrldi="http://xbrl.org/2006/xbrldi">'
            '<xbrli:context id="c1"><xbrli:entity>'
            '<xbrli:identifier scheme="http://example.test">E1'
            "</xbrli:identifier></xbrli:entity>"
            "<xbrli:period><xbrli:instant>2025-04-01</xbrli:instant>"
            f"</xbrli:period><xbrli:segment>{dim_xml}</xbrli:segment>"
            "</xbrli:context></xbrli:xbrl>")
        self.assertEqual(
            convert_core.parse_contexts(root)["c1"][2],
            ";".join(members))

    def test_typed_member_uses_text_content(self):
        root = etree.fromstring(
            f'<xbrli:xbrl xmlns:xbrli="{XBRL_NS}" '
            'xmlns:xbrldi="http://xbrl.org/2006/xbrldi" '
            'xmlns:ex="http://example.test/ex">'
            '<xbrli:context id="c1"><xbrli:entity>'
            '<xbrli:identifier scheme="http://example.test">E1'
            "</xbrli:identifier></xbrli:entity>"
            "<xbrli:period><xbrli:instant>2025-04-01</xbrli:instant>"
            "</xbrli:period><xbrli:scenario>"
            '<xbrldi:typedMember dimension="d"><ex:Domain>'
            "  値  </ex:Domain></xbrldi:typedMember>"
            "</xbrli:scenario></xbrli:context></xbrli:xbrl>")
        self.assertEqual(
            convert_core.parse_contexts(root)["c1"][2], "値")

    def test_missing_period_empty_values_and_empty_dimension_members(self):
        root = etree.fromstring(
            f'<xbrli:xbrl xmlns:xbrli="{XBRL_NS}" '
            'xmlns:xbrldi="http://xbrl.org/2006/xbrldi" '
            'xmlns:ex="http://example.test/ex">'
            '<xbrli:context id="c1"><xbrli:entity>'
            '<xbrli:identifier scheme="http://example.test">E1'
            "</xbrli:identifier></xbrli:entity></xbrli:context>"
            '<xbrli:context id="c2"><xbrli:entity>'
            '<xbrli:identifier scheme="http://example.test">E1'
            "</xbrli:identifier></xbrli:entity><xbrli:period>"
            "<xbrli:instant/></xbrli:period></xbrli:context>"
            '<xbrli:context id="c3"><xbrli:entity>'
            '<xbrli:identifier scheme="http://example.test">E1'
            "</xbrli:identifier></xbrli:entity><xbrli:period>"
            "<xbrli:startDate/></xbrli:period></xbrli:context>"
            '<xbrli:context id="c4"><xbrli:entity>'
            '<xbrli:identifier scheme="http://example.test">E1'
            "</xbrli:identifier></xbrli:entity><xbrli:period>"
            "<xbrli:endDate/></xbrli:period>"
            '<xbrli:segment>'
            '<xbrldi:explicitMember dimension="d1"/>'
            '<xbrldi:typedMember dimension="d2"><ex:Domain>'
            "<ex:A>12</ex:A><ex:B>34</ex:B></ex:Domain>"
            "</xbrldi:typedMember></xbrli:segment>"
            "</xbrli:context>"
            '<xbrli:context id="c5"><xbrli:entity>'
            '<xbrli:identifier scheme="http://example.test">E1'
            "</xbrli:identifier></xbrli:entity><xbrli:period>"
            "<xbrli:instant>2025-04-01</xbrli:instant></xbrli:period>"
            '<xbrli:scenario><xbrldi:typedMember dimension="d3">'
            "<Domain/></xbrldi:typedMember></xbrli:scenario>"
            "</xbrli:context></xbrli:xbrl>")
        contexts = convert_core.parse_contexts(root)
        self.assertEqual(contexts["c1"], (None, None, ""))
        self.assertEqual(contexts["c2"], ("", "", ""))
        self.assertEqual(contexts["c3"], ("", None, ""))
        self.assertEqual(contexts["c4"], (None, "", "1234"))
        self.assertEqual(contexts["c5"], ("2025-04-01", "2025-04-01",
                                          "Domain"))


class ParseXbrlPropertyTest(unittest.TestCase):
    @PBT
    @given(decimal=decimal_text(),
           scale=st.one_of(st.none(), st.integers(-3, 6)))
    def test_numeric_value_scale_and_roundtrip(self, decimal, scale):
        text, base = decimal
        expected = _expected_after_scale(base, scale)
        out_of_scope = convert_core._new_out_of_scope()
        facts, stats = convert_core.parse_xbrl(
            _xbrl_xml(value_text=text, scale=scale), "D1", out_of_scope)
        self.assertEqual(len(facts), 1)
        fact = facts[0]
        self.assertEqual(fact["element"], "ex:Item")
        self.assertEqual(
            fact["element_ns"],
            "http://example.test/2025-11-01/2025-11-02/ex")
        self.assertEqual(fact["value_dec"], expected)
        self.assertEqual(fact["value_raw"], format(expected, "f"))
        self.assertEqual(fact["value"], float(expected))
        self.assertEqual(fact["unit"], "iso4217:JPY")
        self.assertEqual(fact["context_start"], "2025-04-01")
        self.assertEqual(fact["context_end"], "2026-03-31")
        self.assertEqual(fact["dimension"], "")
        self.assertEqual(fact["source"], "xbrl")
        self.assertEqual(stats["numeric"], 1)
        self.assertEqual(stats["non_numeric"], 0)
        self.assertEqual(stats["nil"], 0)
        self.assertEqual(stats["unparseable"], 0)
        self.assertEqual(stats["no_context"], 0)
        self.assertEqual(stats["recovered"], 0)
        self.assertEqual(out_of_scope, convert_core._new_out_of_scope())

    @PBT
    @given(text=st.text(alphabet="0123456789.,- ", min_size=1, max_size=30))
    def test_invalid_or_ambiguous_text_is_classified_consistently(self, text):
        out_of_scope = convert_core._new_out_of_scope()
        try:
            value = Decimal(text.strip().replace(",", ""))
        except InvalidOperation:
            facts, stats = convert_core.parse_xbrl(
                _xbrl_xml(value_text=text), "D1", out_of_scope)
            self.assertEqual(facts, [])
            self.assertEqual(stats["unparseable"], 1)
            self.assertEqual(len(out_of_scope["unparseable"]), 1)
        else:
            assume(value.is_finite())
            facts, stats = convert_core.parse_xbrl(
                _xbrl_xml(value_text=text), "D1", out_of_scope)
            self.assertEqual(len(facts), 1)
            expected = Decimal(0) if value == 0 else value
            self.assertEqual(facts[0]["value_dec"], expected)
            self.assertEqual(stats["numeric"], 1)


class InlineXbrlPropertyTest(unittest.TestCase):
    @PBT
    @given(
        magnitude=st.integers(min_value=0, max_value=999_999),
        frac_len=st.integers(min_value=0, max_value=4),
        negative=st.booleans(),
        scale=st.one_of(st.none(), st.integers(-3, 6)),
    )
    def test_xbrl_and_inline_xbrl_agree(self, magnitude, frac_len,
                                        negative, scale):
        frac = 0
        if frac_len:
            frac = magnitude % (10 ** frac_len)
            whole = magnitude // (10 ** frac_len)
        else:
            whole = magnitude
        if frac_len:
            mag_text = f"{whole:,}.{frac:0{frac_len}d}"
        else:
            mag_text = f"{whole:,}"
        signed_text = ("-" if negative else "") + mag_text
        expected = _expected_after_scale(
            Decimal(("-" if negative else "") + mag_text.replace(",", "")),
            scale)
        xbrl_out = convert_core._new_out_of_scope()
        xbrl_facts, _ = convert_core.parse_xbrl(
            _xbrl_xml(value_text=signed_text, scale=scale),
            "D1", xbrl_out)
        inline_bytes = _inline_xml(
            value_text=mag_text, scale=scale,
            sign="-" if negative else None)
        root = etree.fromstring(inline_bytes)
        inline_out = convert_core._new_out_of_scope()
        inline_facts, inline_stats = convert_core.parse_inline_xbrl(
            root, "D1", inline_out,
            convert_core.parse_contexts(root),
            convert_core.parse_units(root))
        self.assertEqual(len(xbrl_facts), 1)
        self.assertEqual(len(inline_facts), 1)
        self.assertEqual(xbrl_facts[0]["value_dec"], expected)
        self.assertEqual(inline_facts[0]["value_dec"], expected)
        for key in ("element", "value", "value_raw", "value_dec", "unit",
                    "context_start", "context_end", "dimension",
                    "context_ref"):
            self.assertEqual(xbrl_facts[0][key], inline_facts[0][key], key)
        self.assertEqual(inline_facts[0]["source"], "ixbrl")
        self.assertEqual(inline_stats["numeric"], 1)
        self.assertEqual(inline_out, convert_core._new_out_of_scope())

    @PBT
    @given(value=st.integers(0, 999_999),
           frac_len=st.integers(0, 4),
           fmt=st.sampled_from(["", "numdotdecimal", "numcommadecimal"]))
    def test_parse_ix_number_formats(self, value, frac_len, fmt):
        if frac_len:
            frac = value % (10 ** frac_len)
            whole = value // (10 ** frac_len)
            frac_text = f"{frac:0{frac_len}d}"
        else:
            frac = 0
            whole = value
            frac_text = ""
        if fmt == "numcommadecimal":
            whole_s = _group_digits(whole, ".")
            text = (f"{whole_s},{frac_text}" if frac_len else whole_s)
            expected = Decimal(whole) + (
                Decimal(frac) / Decimal(10 ** frac_len) if frac_len
                else Decimal(0))
        else:
            whole_s = _group_digits(whole, ",")
            text = (f"{whole_s}.{frac_text}" if frac_len else whole_s)
            expected = Decimal(whole) + (
                Decimal(frac) / Decimal(10 ** frac_len) if frac_len
                else Decimal(0))
        self.assertEqual(
            convert_core._parse_ix_number(f" {text}\u3000", fmt), expected)

    @PBT
    @given(yen=st.integers(0, 999_999), sen=st.integers(0, 99))
    def test_parse_ix_number_yen_sen(self, yen, sen):
        text = f"{yen:,}円{sen:02d}銭"
        expected = Decimal(yen) + Decimal(sen) / Decimal(100)
        self.assertEqual(
            convert_core._parse_ix_number(text, "numunitdecimal"), expected)

    def test_inline_special_formats_and_continuation(self):
        cases = [
            ("1.234,56", "numcommadecimal", None, Decimal("1234.56")),
            ("87円56銭", "numunitdecimal", None, Decimal("87.56")),
            ("87円", "numunitdecimal", None, Decimal("87")),
        ]
        for text, fmt, sign, expected in cases:
            root = etree.fromstring(_inline_xml(
                value_text=text, format_attr=f"ixt:{fmt}", sign=sign))
            facts, stats = convert_core.parse_inline_xbrl(
                root, "D1", convert_core._new_out_of_scope(),
                convert_core.parse_contexts(root),
                convert_core.parse_units(root))
            self.assertEqual(stats["numeric"], 1)
            self.assertEqual(facts[0]["value_dec"], expected)
        root = etree.fromstring(_inline_xml(
            value_text="12,", continuation=("c1", "345")))
        facts, _ = convert_core.parse_inline_xbrl(
            root, "D1", convert_core._new_out_of_scope(),
            convert_core.parse_contexts(root),
            convert_core.parse_units(root))
        self.assertEqual(facts[0]["value_dec"], Decimal("12345"))

    def test_parse_ix_number_strips_internal_whitespace(self):
        self.assertEqual(
            convert_core._parse_ix_number("1 234", ""), Decimal("1234"))
        self.assertEqual(
            convert_core._parse_ix_number("1\u3000234", ""),
            Decimal("1234"))
        self.assertEqual(
            convert_core._parse_ix_number("87 円 56 銭", "numunitdecimal"),
            Decimal("87.56"))
        self.assertEqual(
            convert_core._parse_ix_number("1,234円", "numunitdecimal"),
            Decimal("1234"))
        self.assertEqual(
            convert_core._parse_ix_number("12,345", "numunitdecimal"),
            Decimal("12345"))

    def test_inline_edge_cases(self):
        root = etree.fromstring(
            f'<xbrli:xbrl xmlns:xbrli="{XBRL_NS}" xmlns:ix="{IX_NS}" '
            'xmlns:iso4217="http://www.xbrl.org/2003/iso4217" '
            'xmlns:foo="http://example.test/2025-01-01/2025-11-02/ex">'
            '<ix:header><ix:resources><xbrli:context id="c1">'
            '<xbrli:entity><xbrli:identifier scheme="http://example.test">'
            "E1</xbrli:identifier></xbrli:entity><xbrli:period>"
            "<xbrli:startDate>2025-04-01</xbrli:startDate>"
            "<xbrli:endDate>2026-03-31</xbrli:endDate>"
            "</xbrli:period></xbrli:context>"
            '<xbrli:unit id="u1"><xbrli:measure>iso4217:JPY'
            "</xbrli:measure></xbrli:unit></ix:resources></ix:header>"
            '<ix:nonFraction name="foo:Item" contextRef="c1" unitRef="u1" '
            'format="ixt:numdotdecimal" continuedAt="c2">12</ix:nonFraction>'
            '<ix:continuation id="c2">34<foo:Part>56</foo:Part>'
            "</ix:continuation>"
            '<ix:nonFraction contextRef="c1" unitRef="u1">7'
            "</ix:nonFraction>"
            '<ix:nonFraction name="foo:NoFmt" contextRef="c1" unitRef="u1" '
            'format="date">2025-04-01</ix:nonFraction>'
            '<ix:nonFraction name="foo:NoFmt" contextRef="c1" unitRef="u1">'
            "1,000</ix:nonFraction>"
            '<ix:nonFraction name="foo:BadCtx" contextRef="missing" '
            'unitRef="u1">1</ix:nonFraction>'
            '<ix:nonNumeric name="foo:Text" contextRef="c1">x'
            "</ix:nonNumeric>"
            "</xbrli:xbrl>")
        out_of_scope = convert_core._new_out_of_scope()
        facts, stats = convert_core.parse_inline_xbrl(
            root, "D1", out_of_scope,
            convert_core.parse_contexts(root),
            convert_core.parse_units(root))
        self.assertEqual(
            [(f["element"], f["value_dec"]) for f in facts],
            [("ex:Item", Decimal("123456")), ("", Decimal("7")),
             ("ex:NoFmt", Decimal("1000"))])
        self.assertEqual(facts[0]["element_ns"],
                         "http://example.test/2025-01-01/2025-11-02/ex")
        self.assertEqual(facts[0]["value_raw"], "123456")
        self.assertEqual(facts[1]["element_ns"], "")
        self.assertEqual(stats["numeric"], 3)
        self.assertEqual(stats["non_numeric"], 2)
        self.assertEqual(stats["no_context"], 1)
        self.assertEqual(len(out_of_scope["non_numeric"]), 2)
        self.assertEqual(len(out_of_scope["no_context"]), 1)

    def test_inline_out_of_scope_before_valid_and_continuations(self):
        root = etree.fromstring(
            f'<xbrli:xbrl xmlns:xbrli="{XBRL_NS}" xmlns:ix="{IX_NS}" '
            f'xmlns:xsi="{XSI_NS}" '
            'xmlns:iso4217="http://www.xbrl.org/2003/iso4217" '
            'xmlns:foo="http://example.test/2025-01-01/2025-11-02/ex">'
            '<ix:header><ix:resources><xbrli:context id="c1">'
            '<xbrli:entity><xbrli:identifier scheme="http://example.test">'
            "E1</xbrli:identifier></xbrli:entity><xbrli:period>"
            "<xbrli:startDate>2025-04-01</xbrli:startDate>"
            "<xbrli:endDate>2026-03-31</xbrli:endDate>"
            "</xbrli:period></xbrli:context>"
            '<xbrli:unit id="u1"><xbrli:measure>iso4217:JPY'
            "</xbrli:measure></xbrli:unit></ix:resources></ix:header>"
            '<ix:nonFraction name="foo:Nil1" contextRef="c1" unitRef="u1" '
            'xsi:nil="true">1</ix:nonFraction>'
            '<ix:nonFraction name="foo:Nil2" contextRef="c1" unitRef="u1" '
            'xsi:nil="true">1</ix:nonFraction>'
            '<ix:nonFraction name="foo:NoUnit" contextRef="c1">1'
            "</ix:nonFraction>"
            '<ix:nonFraction name="foo:NoUnit2" contextRef="c1">1'
            "</ix:nonFraction>"
            '<ix:nonNumeric name="foo:Text" contextRef="c1">x'
            "</ix:nonNumeric>"
            '<ix:nonFraction name="foo:BadCtx1" contextRef="missing" '
            'unitRef="u1">1</ix:nonFraction>'
            '<ix:nonFraction name="foo:BadCtx2" contextRef="missing" '
            'unitRef="u1">1</ix:nonFraction>'
            '<ix:nonFraction name="foo:Date" contextRef="c1" unitRef="u1" '
            'format="ixt:date">2025-04-01</ix:nonFraction>'
            '<ix:nonFraction name="foo:Bad1" contextRef="c1" unitRef="u1">'
            + ("z" * 90) + "</ix:nonFraction>"
            '<ix:nonFraction name="foo:Bad2" contextRef="c1" unitRef="u1" '
            'scale="oops">1</ix:nonFraction>'
            '<ix:nonFraction name="foo:Bad3" contextRef="c1" unitRef="u1">'
            "bad3</ix:nonFraction>"
            '<ix:nonFraction name="foo:UnitMissing" contextRef="c1" '
            'unitRef="missing">1</ix:nonFraction>'
            '<ix:nonFraction name="foo:ContUnit" contextRef="c1" '
            'unitRef="u1" continuedAt="u1">7</ix:nonFraction>'
            '<ix:nonFraction name="foo:Bar:Baz" contextRef="c1" '
            'unitRef="u1">8</ix:nonFraction>'
            '<ix:nonFraction name="foo:Multi" contextRef="c1" unitRef="u1">'
            "1<foo:Sub>2</foo:Sub>3</ix:nonFraction>"
            '<ix:nonFraction name="foo:UnknownCont" contextRef="c1" '
            'unitRef="u1" continuedAt="missing">9</ix:nonFraction>'
            '<ix:nonFraction name="foo:Exp" contextRef="c1" unitRef="u1">'
            "1E+10</ix:nonFraction>"
            '<ix:nonFraction name="foo:Valid" contextRef="c1" unitRef="u1">'
            "42</ix:nonFraction>"
            "</xbrli:xbrl>")
        out_of_scope = convert_core._new_out_of_scope()
        facts, stats = convert_core.parse_inline_xbrl(
            root, "D1", out_of_scope,
            convert_core.parse_contexts(root),
            convert_core.parse_units(root))
        self.assertEqual(
            [(f["element"], f["value_dec"]) for f in facts],
            [("ex:UnitMissing", Decimal(1)),
             ("ex:ContUnit", Decimal(7)),
             ("ex:Bar:Baz", Decimal(8)),
             ("ex:Multi", Decimal(123)),
             ("ex:UnknownCont", Decimal(9)),
             ("ex:Exp", Decimal("1E+10")),
             ("ex:Valid", Decimal(42))])
        self.assertEqual(facts[0]["unit"], "")
        self.assertEqual(facts[5]["value_raw"], "10000000000")
        self.assertEqual(facts[6]["element_ns"],
                         "http://example.test/2025-01-01/2025-11-02/ex")
        self.assertEqual(stats["nil"], 2)
        # NoUnit, NoUnit2, Text, Date は unit なし/非数値/日付
        self.assertEqual(stats["non_numeric"], 4)
        self.assertEqual(stats["no_context"], 2)
        self.assertEqual(stats["unparseable"], 3)
        self.assertEqual(stats["numeric"], 7)
        self.assertEqual(out_of_scope["nil"], [
            ("D1", "Nil1"), ("D1", "Nil2")])
        self.assertEqual(out_of_scope["non_numeric"], [
            ("D1", "NoUnit"), ("D1", "NoUnit2"), ("D1", "Text"),
            ("D1", "Date")])
        self.assertEqual(out_of_scope["no_context"], [
            ("D1", "BadCtx1"), ("D1", "BadCtx2")])
        self.assertEqual(out_of_scope["unparseable"], [
            ("D1", "Bad1", "z" * 80), ("D1", "Bad2", "bad scale oops"),
            ("D1", "Bad3", "bad3")])

    def test_inline_unprefixed_name_does_not_use_default_namespace(self):
        root = etree.fromstring(
            f'<xbrli:xbrl xmlns:xbrli="{XBRL_NS}" xmlns:ix="{IX_NS}" '
            'xmlns="http://example.test/2025-01-01/2025-11-02/ex" '
            'xmlns:iso4217="http://www.xbrl.org/2003/iso4217">'
            '<ix:header><ix:resources><xbrli:context id="c1">'
            '<xbrli:entity><xbrli:identifier scheme="http://example.test">'
            "E1</xbrli:identifier></xbrli:entity><xbrli:period>"
            "<xbrli:startDate>2025-04-01</xbrli:startDate>"
            "<xbrli:endDate>2026-03-31</xbrli:endDate>"
            "</xbrli:period></xbrli:context>"
            '<xbrli:unit id="u1"><xbrli:measure>iso4217:JPY'
            "</xbrli:measure></xbrli:unit></ix:resources></ix:header>"
            '<ix:nonFraction name="Item" contextRef="c1" unitRef="u1">1'
            "</ix:nonFraction></xbrli:xbrl>")
        facts, _ = convert_core.parse_inline_xbrl(
            root, "D1", convert_core._new_out_of_scope(),
            convert_core.parse_contexts(root),
            convert_core.parse_units(root))
        self.assertEqual(facts[0]["element"], "Item")
        self.assertEqual(facts[0]["element_ns"], "")

    def test_inline_out_of_scope_classification(self):
        cases = [
            (dict(value_text="100", nil=True), "nil"),
            (dict(value_text="100", unit=False), "non_numeric"),
            (dict(value_text="100", context_ref="missing"), "no_context"),
            (dict(value_text="not-a-number"), "unparseable"),
            (dict(value_text="100", scale="bad"), "unparseable"),
        ]
        for kwargs, expected_key in cases:
            root = etree.fromstring(_inline_xml(**kwargs))
            out_of_scope = convert_core._new_out_of_scope()
            facts, stats = convert_core.parse_inline_xbrl(
                root, "D1", out_of_scope,
                convert_core.parse_contexts(root),
                convert_core.parse_units(root))
            self.assertEqual(facts, [], kwargs)
            self.assertEqual(stats["numeric"], 0, kwargs)
            self.assertEqual(stats[expected_key], 1, kwargs)
            self.assertEqual(len(out_of_scope[expected_key]), 1, kwargs)
        root = etree.fromstring(_inline_xml(value_text="100", nil=True))
        out_of_scope = convert_core._new_out_of_scope()
        convert_core.parse_inline_xbrl(
            root, "D1", out_of_scope, convert_core.parse_contexts(root),
            convert_core.parse_units(root))
        self.assertEqual(out_of_scope["nil"], [("D1", "Item")])


class ParseXbrlClassificationTest(unittest.TestCase):
    def test_nil_non_numeric_no_context_unparseable_bad_scale(self):
        cases = [
            (dict(value_text="100", nil=True), "nil",
             [("D1", "Item")]),
            (dict(value_text="100", unit=False), "non_numeric",
             [("D1", "Item")]),
            (dict(value_text="100", context_ref="missing"), "no_context",
             [("D1", "Item")]),
            (dict(value_text="abc"), "unparseable",
             [("D1", "Item", "abc")]),
            (dict(value_text="100", scale="bad"), "unparseable",
             [("D1", "Item", "bad scale bad")]),
        ]
        for kwargs, key, expected in cases:
            out_of_scope = convert_core._new_out_of_scope()
            facts, stats = convert_core.parse_xbrl(
                _xbrl_xml(**kwargs), "D1", out_of_scope)
            self.assertEqual(facts, [], kwargs)
            self.assertEqual(stats[key], 1, kwargs)
            self.assertEqual(out_of_scope[key], expected, kwargs)

    def test_edge_facts_and_raw_format(self):
        def parse(data):
            oos = convert_core._new_out_of_scope()
            facts, stats = convert_core.parse_xbrl(data, "D1", oos)
            return facts, stats, oos

        # 空テキストは unparseable として detail が空になる
        facts, stats, oos = parse(_xbrl_xml(value_text=""))
        self.assertEqual(facts, [])
        self.assertEqual(oos["unparseable"], [("D1", "Item", "")])
        # 符号付きゼロは 0 に正規化される
        facts, _, _ = parse(_xbrl_xml(value_text="-0"))
        self.assertEqual(facts[0]["value_dec"], Decimal(0))
        self.assertEqual(facts[0]["value_raw"], "0")
        # 長い不正テキストは 80 文字に切り詰める
        facts, stats, oos = parse(_xbrl_xml(value_text="x" * 90))
        self.assertEqual(facts, [])
        self.assertEqual(len(oos["unparseable"][0][2]), 80)
        # 未定義の unitRef は空文字の unit になる
        data = _xbrl_xml(value_text="1").replace(
            b'unitRef="u1"', b'unitRef="missing"')
        facts, _, _ = parse(data)
        self.assertEqual(facts[0]["unit"], "")
        # 名前空間のない直接要素も要素名をそのまま保持する
        data = _xbrl_xml(value_text="1").replace(
            b"<ex:Item", b"<Item").replace(b"</ex:Item>", b"</Item>")
        facts, _, _ = parse(data)
        self.assertEqual(facts[0]["element"], "Item")
        self.assertEqual(facts[0]["element_ns"], "")
        # 指数表記は value_raw で固定小数点に展開する
        facts, _, _ = parse(_xbrl_xml(value_text="1E+10"))
        self.assertEqual(facts[0]["value_raw"], "10000000000")

    def test_malformed_entity_without_semicolon_is_recovered(self):
        data = _xbrl_xml(value_text="100").replace(
            b"<ex:Item", b"<ex:Note> A &gt B </ex:Note><ex:Item")
        out_of_scope = convert_core._new_out_of_scope()
        facts, stats = convert_core.parse_xbrl(data, "D1", out_of_scope)
        self.assertEqual(len(facts), 1)
        self.assertEqual(stats["recovered"], 1)

    def test_valid_entity_does_not_mark_recovered(self):
        data = _xbrl_xml(value_text="100").replace(
            b"<ex:Item", b"<ex:Note> A &gt; B </ex:Note><ex:Item")
        facts, stats = convert_core.parse_xbrl(
            data, "D1", convert_core._new_out_of_scope())
        self.assertEqual(len(facts), 1)
        self.assertEqual(stats["recovered"], 0)

    def test_out_of_scope_accumulates_then_continues_to_valid_fact(self):
        data = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            f'<xbrli:xbrl xmlns:xbrli="{XBRL_NS}" xmlns:xsi="{XSI_NS}" '
            'xmlns:iso4217="http://www.xbrl.org/2003/iso4217" '
            'xmlns:ex="http://example.test/2025-11-01/2025-11-02/ex">'
            '<xbrli:context id="c1"><xbrli:entity>'
            '<xbrli:identifier scheme="http://example.test">E1'
            "</xbrli:identifier></xbrli:entity><xbrli:period>"
            "<xbrli:startDate>2025-04-01</xbrli:startDate>"
            "<xbrli:endDate>2026-03-31</xbrli:endDate>"
            "</xbrli:period></xbrli:context>"
            '<xbrli:unit id="u1"><xbrli:measure>iso4217:JPY'
            "</xbrli:measure></xbrli:unit>"
            '<ex:N1 contextRef="c1" unitRef="u1" xsi:nil="true"/>'
            '<ex:N2 contextRef="c1" unitRef="u1" xsi:nil="true"/>'
            '<ex:NoUnit contextRef="c1">x</ex:NoUnit>'
            '<ex:BadCtx contextRef="missing" unitRef="u1">1</ex:BadCtx>'
            '<ex:Bad1 contextRef="c1" unitRef="u1">bad1</ex:Bad1>'
            '<ex:Bad2 contextRef="c1" unitRef="u1">bad2</ex:Bad2>'
            '<ex:N3 contextRef="c1" unitRef="u1" xsi:nil="true"/>'
            '<ex:BadCtx2 contextRef="missing" unitRef="u1">1</ex:BadCtx2>'
            '<ex:Valid contextRef="c1" unitRef="u1">42</ex:Valid>'
            "</xbrli:xbrl>").encode("utf-8")
        out_of_scope = convert_core._new_out_of_scope()
        facts, stats = convert_core.parse_xbrl(data, "D1", out_of_scope)
        self.assertEqual(
            [(f["element"], f["value_dec"]) for f in facts],
            [("ex:Valid", Decimal(42))])
        self.assertEqual(stats["nil"], 3)
        self.assertEqual(stats["non_numeric"], 1)
        self.assertEqual(stats["no_context"], 2)
        self.assertEqual(stats["unparseable"], 2)
        self.assertEqual(stats["numeric"], 1)
        self.assertEqual(out_of_scope["nil"], [
            ("D1", "N1"), ("D1", "N2"), ("D1", "N3")])
        self.assertEqual(out_of_scope["non_numeric"], [("D1", "NoUnit")])
        self.assertEqual(out_of_scope["no_context"], [
            ("D1", "BadCtx"), ("D1", "BadCtx2")])
        self.assertEqual(out_of_scope["unparseable"], [
            ("D1", "Bad1", "bad1"), ("D1", "Bad2", "bad2")])

    def test_parser_handles_huge_text_node_and_recovery(self):
        huge = "x" * (11 * 1024 * 1024)
        note = f"<ex:Note>{huge}</ex:Note>"
        data = _xbrl_xml(value_text="100").replace(
            b"</xbrli:xbrl>", (note + "</xbrli:xbrl>").encode("utf-8"))
        facts, stats = convert_core.parse_xbrl(
            data, "D1", convert_core._new_out_of_scope())
        self.assertEqual(len(facts), 1)
        self.assertEqual(stats["numeric"], 1)
        self.assertEqual(stats["no_context"], 1)
        malformed = _xbrl_xml(value_text="100").replace(
            b"</xbrli:xbrl>",
            (note + "<ex:Bad> A &gt B </ex:Bad></xbrli:xbrl>").encode())
        facts, stats = convert_core.parse_xbrl(
            malformed, "D1", convert_core._new_out_of_scope())
        self.assertEqual(len(facts), 1)
        self.assertEqual(stats["recovered"], 1)

    def test_malformed_entity_recovery_preserves_text(self):
        data = _xbrl_xml(value_text="100", measure="iso&ampY")
        out_of_scope = convert_core._new_out_of_scope()
        facts, stats = convert_core.parse_xbrl(data, "D1", out_of_scope)
        self.assertEqual(len(facts), 1)
        self.assertEqual(facts[0]["unit"], "iso&Y")
        self.assertEqual(stats["recovered"], 1)

    def test_counts_accumulate_for_multiple_facts(self):
        data = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            f'<xbrli:xbrl xmlns:xbrli="{XBRL_NS}" xmlns:xsi="{XSI_NS}" '
            'xmlns:iso4217="http://www.xbrl.org/2003/iso4217" '
            'xmlns:ex="http://example.test/2025-11-01/2025-11-02/ex">'
            '<xbrli:context id="c1"><xbrli:entity>'
            '<xbrli:identifier scheme="http://example.test">E1'
            "</xbrli:identifier></xbrli:entity><xbrli:period>"
            "<xbrli:startDate>2025-04-01</xbrli:startDate>"
            "<xbrli:endDate>2026-03-31</xbrli:endDate>"
            "</xbrli:period></xbrli:context>"
            '<xbrli:unit id="u1"><xbrli:measure>iso4217:JPY'
            "</xbrli:measure></xbrli:unit>"
            '<ex:A contextRef="c1" unitRef="u1" xsi:nil="true"/>'
            '<ex:B contextRef="c1" unitRef="u1" xsi:nil="true"/>'
            '<ex:C contextRef="c1">100</ex:C>'
            '<ex:D contextRef="c1">100</ex:D>'
            '<ex:E contextRef="c1" unitRef="u1">bad1</ex:E>'
            '<ex:F contextRef="c1" unitRef="u1">bad2</ex:F>'
            '<ex:G contextRef="missing" unitRef="u1">1</ex:G>'
            '<ex:H contextRef="missing" unitRef="u1">1</ex:H>'
            '<ex:I contextRef="c1" unitRef="u1" scale="bad">1</ex:I>'
            '<ex:J contextRef="c1" unitRef="u1" scale="bad">1</ex:J>'
            "</xbrli:xbrl>").encode("utf-8")
        out_of_scope = convert_core._new_out_of_scope()
        facts, stats = convert_core.parse_xbrl(data, "D1", out_of_scope)
        self.assertEqual(facts, [])
        self.assertEqual(stats["nil"], 2)
        self.assertEqual(stats["non_numeric"], 2)
        self.assertEqual(stats["no_context"], 2)
        self.assertEqual(stats["unparseable"], 4)
        self.assertEqual(stats["numeric"], 0)
        self.assertEqual(len(out_of_scope["nil"]), 2)
        self.assertEqual(len(out_of_scope["non_numeric"]), 2)
        self.assertEqual(len(out_of_scope["no_context"]), 2)
        self.assertEqual(len(out_of_scope["unparseable"]), 4)


class ConvertDocumentPropertyTest(unittest.TestCase):
    @PBT
    @given(
        doc_id=DOC_ID,
        n_facts=st.integers(1, 3),
        is_correction=st.booleans(),
        parent_doc_id=DOC_ID,
        submit_at=st.sampled_from([
            "2026-06-01 10:00:00", "2026-07-01 09:30:00",
            "2026-08-01 00:00:00"]),
        superseded_by=st.one_of(st.none(), DOC_ID),
        first_value=st.integers(0, 9999),
        first_scale=st.one_of(st.none(), st.integers(-2, 4)),
    )
    def test_zip_conversion_deduplicates_and_maps_metadata(
            self, doc_id, n_facts, is_correction, parent_doc_id, submit_at,
            superseded_by, first_value, first_scale):
        xbrl_items = []
        inline_items = []
        expected_rows = []
        for i in range(n_facts):
            value = first_value + i
            scale = first_scale if i == 0 else None
            value_ok_text = f"{value:,}"
            xbrl_items.append(
                f'<ex:Item{i} contextRef="c1" unitRef="u1"'
                + ("" if scale is None else f' scale="{scale}"')
                + f">{value_ok_text}</ex:Item{i}>")
            inline_items.append(
                f'<ix:nonFraction name="ex:Item{i}" contextRef="c1" '
                f'unitRef="u1" format="ixt:numdotdecimal"'
                + ("" if scale is None else f' scale="{scale}"')
                + f">{value_ok_text}</ix:nonFraction>")
            expected = _expected_after_scale(Decimal(value), scale)
            expected_rows.append((f"ex:Item{i}", expected))
        # inline のみに存在する事実を1件足し、重複除去後の残り方を検査する
        inline_only_value = first_value + 100
        inline_items.append(
            '<ix:nonFraction name="ex:IxOnly" contextRef="c1" unitRef="u1" '
            f'format="ixt:numdotdecimal">{inline_only_value}</ix:nonFraction>')
        expected_rows.append(("ex:IxOnly", Decimal(inline_only_value)))
        xbrl_doc = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            f'<xbrli:xbrl xmlns:xbrli="{XBRL_NS}" '
            'xmlns:iso4217="http://www.xbrl.org/2003/iso4217" '
            'xmlns:ex="http://example.test/2025-11-01/2025-11-02/ex">'
            '<xbrli:context id="c1"><xbrli:entity>'
            '<xbrli:identifier scheme="http://example.test">E1'
            "</xbrli:identifier></xbrli:entity><xbrli:period>"
            "<xbrli:startDate>2025-04-01</xbrli:startDate>"
            "<xbrli:endDate>2026-03-31</xbrli:endDate>"
            "</xbrli:period></xbrli:context>"
            '<xbrli:unit id="u1"><xbrli:measure>iso4217:JPY'
            "</xbrli:measure></xbrli:unit>"
            + "".join(xbrl_items) + "</xbrli:xbrl>").encode("utf-8")
        inline_doc = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            f'<xbrli:xbrl xmlns:xbrli="{XBRL_NS}" xmlns:ix="{IX_NS}" '
            'xmlns:ex="http://example.test/2025-11-01/2025-11-02/ex">'
            '<ix:header><ix:resources><xbrli:context id="c1">'
            '<xbrli:entity><xbrli:identifier scheme="http://example.test">'
            "E1</xbrli:identifier></xbrli:entity><xbrli:period>"
            "<xbrli:startDate>2025-04-01</xbrli:startDate>"
            "<xbrli:endDate>2026-03-31</xbrli:endDate>"
            "</xbrli:period></xbrli:context>"
            '<xbrli:unit id="u1"><xbrli:measure>iso4217:JPY'
            "</xbrli:measure></xbrli:unit></ix:resources></ix:header>"
            + "".join(inline_items) + "</xbrli:xbrl>").encode("utf-8")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("instance.xbrl", xbrl_doc)
            zf.writestr("PublicDoc/ixbrl.htm", inline_doc)
        meta = {
            "doc_id": doc_id, "submit_at": submit_at,
            "is_correction": is_correction,
            "parent_doc_id": parent_doc_id if is_correction else None,
            "superseded_by": superseded_by,
        }
        rows, stats, by_source, out_of_scope, ix_new = (
            convert_core.convert_document(buf.getvalue(), meta))
        self.assertEqual(len(rows), len(expected_rows))
        self.assertEqual(
            [(r["element"], Decimal(str(r["value"]))) for r in rows],
            expected_rows)
        self.assertEqual(ix_new, 1)
        self.assertEqual(stats["numeric"], n_facts * 2 + 1)
        self.assertEqual(by_source["xbrl"]["numeric"], n_facts)
        self.assertEqual(by_source["ixbrl"]["numeric"], n_facts + 1)
        self.assertEqual(out_of_scope, convert_core._new_out_of_scope())
        expected_pit = "final" if is_correction else "as_filed"
        for row in rows:
            self.assertEqual(row["doc_id"], doc_id)
            self.assertEqual(row["submit_at"], submit_at)
            self.assertEqual(row["unit"], "iso4217:JPY")
            self.assertEqual(row["point_in_time"], expected_pit)
            self.assertEqual(row["is_correction"], is_correction)
            self.assertEqual(
                row["parent_doc_id"],
                parent_doc_id if is_correction else None)
            self.assertEqual(row["superseded_by"], superseded_by)

    def test_document_detection_variants_and_errors(self):
        inline_doc = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            f'<xbrli:xbrl xmlns:xbrli="{XBRL_NS}" xmlns:ix="{IX_NS}" '
            'xmlns:ex="http://example.test/2025-11-01/2025-11-02/ex">'
            '<ix:header><ix:resources><xbrli:context id="c1">'
            '<xbrli:entity><xbrli:identifier scheme="http://example.test">'
            "E1</xbrli:identifier></xbrli:entity><xbrli:period>"
            "<xbrli:startDate>2025-04-01</xbrli:startDate>"
            "<xbrli:endDate>2026-03-31</xbrli:endDate>"
            "</xbrli:period></xbrli:context>"
            '<xbrli:unit id="u1"><xbrli:measure>iso4217:JPY'
            "</xbrli:measure></xbrli:unit></ix:resources></ix:header>"
            '<ix:nonFraction name="ex:Item" contextRef="c1" unitRef="u1" '
            'format="ixt:numdotdecimal">100</ix:nonFraction>'
            "</xbrli:xbrl>").encode("utf-8")
        xbrl_doc = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            f'<xbrli:xbrl xmlns:xbrli="{XBRL_NS}" '
            'xmlns:iso4217="http://www.xbrl.org/2003/iso4217" '
            'xmlns:ex="http://example.test/2025-11-01/2025-11-02/ex">'
            '<xbrli:context id="c1"><xbrli:entity>'
            '<xbrli:identifier scheme="http://example.test">E1'
            "</xbrli:identifier></xbrli:entity><xbrli:period>"
            "<xbrli:startDate>2025-04-01</xbrli:startDate>"
            "<xbrli:endDate>2026-03-31</xbrli:endDate>"
            "</xbrli:period></xbrli:context>"
            '<xbrli:unit id="u1"><xbrli:measure>iso4217:JPY'
            "</xbrli:measure></xbrli:unit>"
            '<ex:Item contextRef="c1" unitRef="u1">100</ex:Item>'
            "</xbrli:xbrl>").encode("utf-8")
        # 拡張子の大文字・ixbrl を含まないファイル名・壊れた htm・
        # 無関係な txt・別ディレクトリのリソース分離を1つの zip で検査する
        xbrl_doc = xbrl_doc.replace(
            b"</xbrli:xbrl>",
            b'<ex:NilItem contextRef="c1" unitRef="u1" xsi:nil="true" '
            b'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"/>'
            b"</xbrli:xbrl>")
        extra_doc = inline_doc.replace(b"ex:Item", b"ex:Extra").replace(
            b"</ix:resources>",
            b'<xbrli:context id="c2"><xbrli:entity>'
            b'<xbrli:identifier scheme="http://example.test">E1'
            b"</xbrli:identifier></xbrli:entity><xbrli:period>"
            b"<xbrli:startDate>2024-04-01</xbrli:startDate>"
            b"<xbrli:endDate>2025-03-31</xbrli:endDate>"
            b"</xbrli:period></xbrli:context></ix:resources>").replace(
            b"</xbrli:xbrl>",
            b'<ix:nonFraction name="ex:Extra2" contextRef="c2" '
            b'unitRef="u1" format="ixt:numdotdecimal">200</ix:nonFraction>'
            b'<ix:nonFraction name="ex:InNil" contextRef="c1" unitRef="u1" '
            b'xsi:nil="true" xmlns:xsi="http://www.w3.org/2001/'
            b'XMLSchema-instance">1</ix:nonFraction>'
            b"</xbrli:xbrl>")
        inline_body = inline_doc.split(b"?>", 1)[1]
        long_html = (
            b'<?xml version="1.0" encoding="UTF-8"?><!--' +
            (b"p" * 4096) + b"-->" + inline_body)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("INSTANCE.XBRL", xbrl_doc)
            zf.writestr(
                "INSTANCE2.XBRL",
                _xbrl_xml(value_text="50").replace(
                    b"ex:Item", b"ex:Second"))
            zf.writestr("PublicDoc/REPORT.HTM", inline_doc)
            zf.writestr(
                "PublicDoc/bad.htm",
                b'<x x="inlineXBRL"><not-closed')
            zf.writestr(
                "PublicDoc/prefix.htm", b"<ix:broken")
            # 4087 バイト目から始まる marker は先頭 4096 バイトに収まらない。
            # 検出された場合だけ ex:Late が増えるので検出漏れを検査できる。
            late_comment = (
                b"<!--" + (b" " * 4083) + b"inlineXBRL" + b"-->")
            late_body = inline_doc.replace(
                b"ex:Item", b"ex:Late").split(b"?>", 1)[1]
            zf.writestr("PublicDoc/late.htm", late_comment + late_body)
            # ixbrl を含むファイル名で検出される .htm と .html
            zf.writestr("PublicDoc/ixbrl.html", long_html)
            ixbrl2_body = inline_doc.replace(
                b"ex:Item", b"ex:OnlyForHtm").split(b"?>", 1)[1]
            long_html2 = (
                b'<?xml version="1.0" encoding="UTF-8"?><!--' +
                (b"q" * 4096) + b"-->" + ixbrl2_body)
            zf.writestr("PublicDoc/ixbrl2.htm", long_html2)
            zf.writestr("notes_ixbrl.txt", b"inlineXBRL <not-xml")
            zf.writestr("PublicDoc/extra.html", extra_doc)
            # 不正 UTF-8 を ignore で読み飛ばして検出し、XML 解析は失敗させる
            zf.writestr(
                "PublicDoc/invalid_utf8.htm",
                b'<?xml version="1.0"?><!-- \xff -->' + inline_body)
        meta = {
            "doc_id": "D1", "submit_at": "2026-06-01 10:00:00",
            "is_correction": False, "parent_doc_id": None,
            "superseded_by": None,
        }
        rows, stats, by_source, out_of_scope, ix_new = (
            convert_core.convert_document(buf.getvalue(), meta))
        self.assertEqual(
            sorted(r["element"] for r in rows),
            ["ex:Extra", "ex:Extra2", "ex:Item", "ex:OnlyForHtm",
             "ex:Second"])
        by_element = {r["element"]: r for r in rows}
        self.assertEqual(by_element["ex:Extra"]["context_start"],
                         "2025-04-01")
        self.assertEqual(by_element["ex:Extra"]["context_end"],
                         "2026-03-31")
        self.assertEqual(by_element["ex:Extra2"]["context_start"],
                         "2024-04-01")
        self.assertEqual(by_element["ex:Extra2"]["context_end"],
                         "2025-03-31")
        self.assertEqual(by_element["ex:Item"]["dimension"], "")
        self.assertEqual(stats["numeric"], 7)
        self.assertEqual(stats["nil"], 2)
        self.assertEqual(stats["ix_parse_errors"], 3)
        self.assertEqual(by_source["xbrl"]["numeric"], 2)
        self.assertEqual(by_source["xbrl"]["nil"], 1)
        self.assertEqual(by_source["ixbrl"]["numeric"], 5)
        self.assertEqual(by_source["ixbrl"]["nil"], 1)
        self.assertEqual(out_of_scope["nil"], [
            ("D1", "NilItem"), ("D1", "InNil")])
        self.assertEqual(ix_new, 3)

    def test_inline_huge_text_node_is_parsed_in_document(self):
        big = b"x" * (11 * 1024 * 1024)
        inline = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<xbrli:xbrl xmlns:xbrli="' + XBRL_NS.encode() +
            b'" xmlns:ix="' + IX_NS.encode() +
            b'" xmlns:iso4217="http://www.xbrl.org/2003/iso4217" '
            b'xmlns:ex="http://example.test/2025-11-01/2025-11-02/ex">'
            b'<ix:header><ix:resources><xbrli:context id="c1">'
            b'<xbrli:entity><xbrli:identifier scheme="http://e.test">E1'
            b"</xbrli:identifier></xbrli:entity><xbrli:period>"
            b"<xbrli:startDate>2025-04-01</xbrli:startDate>"
            b"<xbrli:endDate>2026-03-31</xbrli:endDate>"
            b"</xbrli:period></xbrli:context>"
            b'<xbrli:unit id="u1"><xbrli:measure>iso4217:JPY'
            b"</xbrli:measure></xbrli:unit></ix:resources></ix:header>"
            b'<ix:continuation id="big">' + big + b"</ix:continuation>"
            b'<ix:nonFraction name="ex:Item" contextRef="c1" unitRef="u1" '
            b'format="ixt:numdotdecimal">100</ix:nonFraction>'
            b"</xbrli:xbrl>")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("PublicDoc/ixbrl.htm", inline)
        meta = {
            "doc_id": "D1", "submit_at": "2026-06-01 10:00:00",
            "is_correction": False, "parent_doc_id": None,
            "superseded_by": None,
        }
        rows, stats, _, _, _ = convert_core.convert_document(
            buf.getvalue(), meta)
        self.assertEqual([r["element"] for r in rows], ["ex:Item"])
        self.assertNotIn("ix_parse_errors", stats)

    def test_multi_directory_contexts_are_not_merged(self):
        def inline_doc(start, end, element, value):
            return (
                '<?xml version="1.0" encoding="UTF-8"?>'
                f'<xbrli:xbrl xmlns:xbrli="{XBRL_NS}" xmlns:ix="{IX_NS}" '
                'xmlns:ex="http://example.test/2025-11-01/2025-11-02/ex">'
                '<ix:header><ix:resources><xbrli:context id="c1">'
                '<xbrli:entity><xbrli:identifier scheme="http://example.test">'
                "E1</xbrli:identifier></xbrli:entity><xbrli:period>"
                f"<xbrli:startDate>{start}</xbrli:startDate>"
                f"<xbrli:endDate>{end}</xbrli:endDate>"
                "</xbrli:period></xbrli:context>"
                '<xbrli:unit id="u1"><xbrli:measure>iso4217:JPY'
                "</xbrli:measure></xbrli:unit></ix:resources></ix:header>"
                f'<ix:nonFraction name="ex:{element}" contextRef="c1" '
                f'unitRef="u1">{value}</ix:nonFraction>'
                "</xbrli:xbrl>").encode("utf-8")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("PublicDir/ixbrl_a.htm", inline_doc(
                "2024-04-01", "2025-03-31", "A", 1))
            zf.writestr("AuditDir/ixbrl_b.htm", inline_doc(
                "2025-04-01", "2026-03-31", "B", 2))
        meta = {
            "doc_id": "D1", "submit_at": "2026-06-01 10:00:00",
            "is_correction": False, "parent_doc_id": "PARENT",
            "superseded_by": None,
        }
        rows, stats, _, _, _ = convert_core.convert_document(
            buf.getvalue(), meta)
        self.assertEqual(
            [(r["element"], r["context_start"], r["context_end"])
             for r in rows],
            [("ex:A", "2024-04-01", "2025-03-31"),
             ("ex:B", "2025-04-01", "2026-03-31")])
        self.assertEqual(rows[0]["parent_doc_id"], None)

    def test_bad_zip_raises(self):
        with self.assertRaises(zipfile.BadZipFile):
            convert_core.convert_document(b"not a zip", {
                "doc_id": "D1", "submit_at": "2026-01-01 00:00:00",
                "is_correction": False, "parent_doc_id": None,
                "superseded_by": None,
            })


if __name__ == "__main__":
    unittest.main()
