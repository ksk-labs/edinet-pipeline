"""pipeline.gold の重要関数の property-based tests。

確定値の勝者決定 (訂正優先・提出日時・doc_id の決定的順序)、決算期間の
月数、次元区分、式評価、訂正系譜について、不変条件と独立に書いた参照
規則を照合する。ネットワーク・実データには依存しない。
"""
import calendar
import math
import os
import sys
import unittest
from datetime import date, timedelta

from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline import gold  # noqa: E402

PBT_EXAMPLES = int(os.environ.get("HYPOTHESIS_MAX_EXAMPLES", "60"))
PBT = settings(max_examples=PBT_EXAMPLES, deadline=None, derandomize=True,
               database=None,
               suppress_health_check=[HealthCheck.differing_executors])
DATE = st.dates(min_value=date(1900, 1, 1), max_value=date(2100, 12, 31))
SUBMIT_TIMES = ["2026-07-01 10:00:00", "2026-07-01 10:00:00",
                "2026-08-01 10:00:00", "2026-06-01 09:00:00"]


def _iso(d):
    return d.isoformat()


def _shift_months(year, month, delta):
    total = (year * 12 + month - 1) + delta
    return total // 12, total % 12 + 1


def _reference_winners(facts):
    """docstring の優先順を独立に計算する参照実装。"""
    finals = [f for f in facts if f["point_in_time"] == "final"]
    pool = finals if finals else list(facts)
    best_key = max((f["submit_at"] or "", f["doc_id"]) for f in pool)
    tied = [f for f in pool
            if (f["submit_at"] or "", f["doc_id"]) == best_key]
    return min(tied, key=lambda f: f["seq"])


class PeriodMonthsPropertyTest(unittest.TestCase):
    @PBT
    @given(
        start=DATE,
        delta=st.integers(0, 36),
    )
    def test_month_boundaries_give_inclusive_month_count(self, start, delta):
        ey, em = _shift_months(start.year, start.month, delta)
        end = date(ey, em, calendar.monthrange(ey, em)[1])
        start_first = date(start.year, start.month, 1)
        self.assertEqual(
            gold.period_months(_iso(start_first), _iso(end)), delta + 1)

    @PBT
    @given(
        year=st.integers(1900, 2090),
        month=st.integers(1, 12),
        delta=st.integers(0, 24),
        sday=st.integers(1, 28),
        eday=st.integers(1, 28),
    )
    def test_day_comparison_boundary(self, year, month, delta, sday, eday):
        ey, em = _shift_months(year, month, delta)
        start = date(year, month, sday)
        end = date(ey, em, eday)
        expected = delta + (1 if eday >= sday else 0)
        self.assertEqual(gold.period_months(_iso(start), _iso(end)), expected)

    @PBT
    @given(start=DATE, d1=st.integers(0, 2000), d2=st.integers(0, 2000))
    def test_monotonic_in_end_date(self, start, d1, d2):
        lo, hi = sorted((d1, d2))
        end_lo = start + timedelta(days=lo)
        end_hi = start + timedelta(days=hi)
        self.assertLessEqual(
            gold.period_months(_iso(start), _iso(end_lo)),
            gold.period_months(_iso(start), _iso(end_hi)))

    @PBT
    @given(
        start=DATE,
        years=st.integers(1, 5),
        d=st.integers(1, 28),
    )
    def test_shifting_both_dates_by_whole_years_preserves_count(
            self, start, years, d):
        s = date(start.year, start.month, d)
        e_year = s.year + 2
        end = date(e_year, s.month, d)
        shifted_start = date(s.year + years, s.month, d)
        shifted_end = date(end.year + years, end.month, d)
        self.assertEqual(
            gold.period_months(_iso(s), _iso(end)),
            gold.period_months(_iso(shifted_start), _iso(shifted_end)))


class DimensionClassPropertyTest(unittest.TestCase):
    @PBT
    @given(
        prefix=st.from_regex(r"[A-Za-z0-9_:-]{0,20}", fullmatch=True),
        non_consolidated=st.booleans(),
        separate_whitespace=st.booleans(),
    )
    def test_special_member_suffix_classification(self, prefix,
                                                   non_consolidated,
                                                   separate_whitespace):
        suffix = (gold.NON_CONSOLIDATED_MEMBER if non_consolidated
                  else "ConsolidatedMember")
        value = prefix + suffix
        if separate_whitespace:
            value = f" {value}  "
        expected = (gold.NON_CONSOLIDATED if non_consolidated
                    else gold.CONSOLIDATED)
        self.assertEqual(gold.dimension_class(value), expected)

    @PBT
    @given(
        first=st.from_regex(r"[A-Za-z][A-Za-z0-9_]{0,12}x", fullmatch=True),
        second=st.from_regex(r"[A-Za-z][A-Za-z0-9_]{0,12}x", fullmatch=True),
    )
    def test_other_or_multiple_dimensions_are_ignored(self, first, second):
        self.assertIsNone(gold.dimension_class(first))
        self.assertIsNone(
            gold.dimension_class(f"{first};{second}"))
        self.assertIsNone(
            gold.dimension_class(
                f"{first};{gold.NON_CONSOLIDATED_MEMBER}"))

    def test_empty_is_consolidated(self):
        self.assertEqual(gold.dimension_class(""), gold.CONSOLIDATED)


class ResolveWinnersPropertyTest(unittest.TestCase):
    @PBT
    @given(
        n_docs=st.integers(1, 4),
        n_facts=st.integers(1, 8),
        submit_idx=st.lists(st.integers(0, len(SUBMIT_TIMES) - 1),
                            min_size=1, max_size=4),
        doc_choice=st.lists(st.integers(0, 3), min_size=1, max_size=8),
        pit_choice=st.lists(st.sampled_from(["as_filed", "final"]),
                            min_size=1, max_size=8),
        values=st.lists(st.sampled_from([0.0, 1.0, 2.0, -3.0]),
                        min_size=1, max_size=8),
        rotate=st.integers(0, 9),
    )
    def test_winner_priority_permutation_and_stats(
            self, n_docs, n_facts, submit_idx, doc_choice, pit_choice,
            values, rotate):
        doc_ids = [f"D{i:02d}" for i in range(n_docs)]
        doc_map = {
            doc_id: {
                "edinet_code": "E00001",
                "doc_type": "130",
                "standard": "japan_gaap",
                "submit_at": SUBMIT_TIMES[submit_idx[i % len(submit_idx)]],
                "period_start": "2025-04-01",
                "period_end": "2026-03-31",
            }
            for i, doc_id in enumerate(doc_ids)
        }
        facts = []
        for seq in range(n_facts):
            doc_id = doc_ids[doc_choice[seq % len(doc_choice)] % n_docs]
            facts.append({
                "doc_id": doc_id,
                "element": "jpcrp_cor:NetSalesSummaryOfBusinessResults",
                "value": values[seq % len(values)],
                "unit": "iso4217:JPY",
                "context_start": "2025-04-01",
                "context_end": "2026-03-31",
                "dimension": "",
                "submit_at": doc_map[doc_id]["submit_at"],
                "point_in_time": pit_choice[seq % len(pit_choice)],
                "seq": seq,
            })
        expected = _reference_winners(facts)
        key = (1, "jpcrp_cor:NetSalesSummaryOfBusinessResults",
               "2025-04-01", "2026-03-31", gold.CONSOLIDATED,
               "iso4217:JPY")
        winners, stats = gold.resolve_winners(facts, doc_map, {"E00001": 1})
        self.assertEqual(winners[key]["doc_id"], expected["doc_id"])
        self.assertEqual(winners[key]["seq"], expected["seq"])
        self.assertEqual(winners[key]["value"], expected["value"])
        self.assertEqual(winners[key]["internal_id"], 1)
        self.assertEqual(winners[key]["dim_class"], gold.CONSOLIDATED)
        self.assertEqual(winners[key]["edinet_code"], "E00001")
        self.assertEqual(stats["facts"], n_facts)
        self.assertEqual(stats["unresolved_docs"], 0)
        self.assertEqual(stats["ignored_dimensions"], 0)
        losers = [f for f in facts if f["seq"] != expected["seq"]]
        same = sum(1 for f in losers if f["value"] == expected["value"])
        diff = len(losers) - same
        self.assertEqual(stats["same_value_discarded"], same)
        self.assertEqual(stats["differing_value_discarded"], diff)
        superseded = sum(
            1 for f in losers
            if f["value"] != expected["value"]
            and expected["point_in_time"] == "final"
            and f["point_in_time"] != "final")
        self.assertEqual(stats["correction_superseded"], superseded)
        # 入力順 (seq の並びを保ったまま回転) を変えても勝者と統計は不変
        shifted = facts[rotate % len(facts):] + facts[:rotate % len(facts)]
        winners2, stats2 = gold.resolve_winners(
            shifted, doc_map, {"E00001": 1})
        self.assertEqual(winners2[key]["seq"], expected["seq"])
        self.assertEqual(stats2, stats)

    def test_unresolved_and_non_target_dimensions_are_counted(self):
        doc_map = {"D1": {"edinet_code": "E1", "submit_at": "x"}}
        facts = [
            {"doc_id": "UNKNOWN", "element": "e", "value": 1.0,
             "unit": "u", "context_start": "s", "context_end": "e",
             "dimension": "", "submit_at": "x", "point_in_time": "as_filed",
             "seq": 0},
            {"doc_id": "D1", "element": "e", "value": 2.0,
             "unit": "u", "context_start": "s", "context_end": "e",
             "dimension": "seg:Member", "submit_at": "x",
             "point_in_time": "as_filed", "seq": 1},
        ]
        winners, stats = gold.resolve_winners(facts, doc_map, {"E1": 10})
        self.assertEqual(winners, {})
        self.assertEqual(stats["unresolved_docs"], 1)
        self.assertEqual(stats["unresolved_doc_ids"], ["UNKNOWN"])
        self.assertEqual(stats["ignored_dimensions"], 1)


class ResolveWinnersEdgePropertyTest(unittest.TestCase):
    def test_ignored_dimensions_accumulate_and_do_not_stop_loop(self):
        def f(seq, dimension, value):
            return {
                "doc_id": "D1", "element": "e", "value": value,
                "unit": "u", "context_start": "s", "context_end": "e",
                "dimension": dimension, "submit_at": "2026-01-01",
                "point_in_time": "as_filed", "seq": seq,
            }
        doc_map = {"D1": {"edinet_code": "E1", "submit_at": "x"}}
        facts = [f(0, "seg:A", 1.0), f(1, "seg:B", 2.0),
                 f(2, "", 3.0)]
        winners, stats = gold.resolve_winners(facts, doc_map, {"E1": 1})
        self.assertEqual(len(winners), 1)
        self.assertEqual(list(winners.values())[0]["value"], 3.0)
        self.assertEqual(stats["ignored_dimensions"], 2)
        self.assertEqual(stats["facts"], 1)

    def test_submit_at_none_and_doc_id_tie_rule(self):
        doc_map = {
            "D2": {"edinet_code": "E1", "submit_at": "2026-01-01"},
            "D1": {"edinet_code": "E1", "submit_at": "2026-01-01"},
        }
        def f(doc_id, submit_at, seq, value):
            return {
                "doc_id": doc_id, "element": "e", "value": value,
                "unit": "u", "context_start": "s", "context_end": "e",
                "dimension": "", "submit_at": submit_at,
                "point_in_time": "as_filed", "seq": seq,
            }
        facts = [f("D2", None, 0, 1.0), f("D1", "2026-01-01", 1, 2.0)]
        winners, _ = gold.resolve_winners(facts, doc_map, {"E1": 1})
        self.assertEqual(
            list(winners.values())[0]["doc_id"], "D1")
        # 同一提出日時では doc_id の大きい方が勝つ
        facts = [f("D1", "2026-01-01", 0, 1.0),
                 f("D2", "2026-01-01", 1, 2.0)]
        winners, _ = gold.resolve_winners(facts, doc_map, {"E1": 1})
        self.assertEqual(
            list(winners.values())[0]["doc_id"], "D2")


class EvalFormulaPropertyTest(unittest.TestCase):
    @st.composite
    def arithmetic_expression(draw):
        nonzero = [i for i in range(-9, 10) if i != 0]
        env = {
            "a": float(draw(st.sampled_from(nonzero))),
            "b": float(draw(st.sampled_from(nonzero))),
            "c": float(draw(st.sampled_from(nonzero))),
        }

        def nonzero_leaf():
            choice = draw(st.integers(0, 5))
            if choice < 3:
                name = ["a", "b", "c"][choice]
                return name, env[name]
            value = draw(st.integers(1, 9)) * draw(st.sampled_from([-1, 1]))
            return str(value), float(value)

        def build(depth):
            if depth == 0 or draw(st.booleans()):
                if draw(st.booleans()):
                    name = draw(st.sampled_from(["a", "b", "c"]))
                    return name, env[name]
                value = draw(st.integers(-9, 9))
                return str(value), float(value)
            if draw(st.integers(0, 5)) == 0:
                expr, value = build(depth - 1)
                return f"-({expr})", -value
            op = draw(st.sampled_from(["+", "-", "*", "/"]))
            left_expr, left_val = build(depth - 1)
            if op == "/":
                right_expr, right_val = nonzero_leaf()
            else:
                right_expr, right_val = build(depth - 1)
            if op == "+":
                value = left_val + right_val
            elif op == "-":
                value = left_val - right_val
            elif op == "*":
                value = left_val * right_val
            else:
                value = left_val / right_val
            return f"({left_expr} {op} {right_expr})", value

        expr, value = build(draw(st.integers(1, 3)))
        return expr, env, value

    @PBT
    @given(data=arithmetic_expression())
    def test_arithmetic_matches_python_reference(self, data):
        expr, env, expected = data
        actual = gold.eval_formula(expr, env)
        self.assertTrue(
            math.isclose(actual, expected, rel_tol=1e-12, abs_tol=1e-12),
            f"{expr} -> {actual}, expected {expected}")

    def test_missing_and_unsupported(self):
        with self.assertRaises(gold.Missing) as ctx:
            gold.eval_formula("a + b", {"a": 1.0})
        self.assertEqual(ctx.exception.args, ("b",))
        with self.assertRaises(gold.Missing) as ctx:
            gold.eval_formula("a / b", {"a": 1.0, "b": 0.0})
        self.assertEqual(ctx.exception.args, ("division by zero",))
        with self.assertRaises(gold.Missing):
            gold.eval_formula("a / (b - c)",
                              {"a": 1.0, "b": 2.0, "c": 2.0})
        for expr in ("a ** 2", "a // b", "len(a)"):
            with self.assertRaises(ValueError) as ctx:
                gold.eval_formula(expr, {"a": 2.0, "b": 1.0})
            self.assertIn("unsupported expression", str(ctx.exception))
        with self.assertRaises(ValueError) as ctx:
            gold.eval_formula("'text'", {})
        self.assertEqual(ctx.exception.args, ("unsupported constant",))

    def test_unary_minus_and_constants(self):
        self.assertEqual(gold.eval_formula("-a", {"a": 2.0}), -2.0)
        self.assertEqual(gold.eval_formula("3", {}), 3.0)
        self.assertEqual(gold.eval_formula("--a", {"a": 2.0}), 2.0)


class DocLineagePropertyTest(unittest.TestCase):
    def test_submit_time_keys_are_used_for_index_and_catalog(self):
        index_rows = [
            {"doc_id": "I1", "doc_type": "130", "parent_doc_id": "Q",
             "submit_at": "2026-06-01 10:00:00"},
            {"doc_id": "I9", "doc_type": "130", "parent_doc_id": "Q",
             "submit_at": None},
            {"doc_id": "IGNORE", "doc_type": "120",
             "parent_doc_id": "Q", "submit_at": "2027-01-01 00:00:00"},
        ]
        catalog_rows = [
            {"docID": "C1", "docTypeCode": "130", "parentDocID": "P",
             "submitDateTime": "2026-08-01 10:00:00"},
            {"docID": "C9", "docTypeCode": "130", "parentDocID": "P",
             "submitDateTime": None},
        ]
        self.assertEqual(
            gold.build_doc_lineage(index_rows, catalog_rows),
            {"Q": "I1", "P": "C1"})

    @PBT
    @given(
        n_index=st.integers(0, 5),
        n_catalog=st.integers(0, 5),
        doc_types=st.lists(st.sampled_from(["120", "130", "040"]),
                           min_size=0, max_size=5),
        catalog_types=st.lists(st.sampled_from(["120", "130", "040"]),
                               min_size=0, max_size=5),
        parents=st.lists(st.sampled_from([None, "P1", "P2", "P3"]),
                         min_size=0, max_size=5),
        catalog_parents=st.lists(st.sampled_from([None, "P1", "P2", "P3"]),
                                 min_size=0, max_size=5),
        submit_at=st.lists(
            st.sampled_from([None, "2026-06-01 10:00:00",
                             "2026-07-01 10:00:00",
                             "2026-07-01 10:00:00"]),
            min_size=0, max_size=5),
        catalog_submit=st.lists(
            st.sampled_from([None, "2026-06-01 10:00:00",
                             "2026-07-01 10:00:00",
                             "2026-08-01 10:00:00"]),
            min_size=0, max_size=5),
    )
    def test_latest_correction_per_parent(
            self, n_index, n_catalog, doc_types, catalog_types, parents,
            catalog_parents, submit_at, catalog_submit):
        index_rows = []
        for i in range(n_index):
            index_rows.append({
                "doc_id": f"I{i}",
                "doc_type": doc_types[i % len(doc_types)] if doc_types else "120",
                "parent_doc_id": (parents[i % len(parents)]
                                  if parents else None),
                "submit_at": (submit_at[i % len(submit_at)]
                              if submit_at else None),
            })
        catalog_rows = []
        for i in range(n_catalog):
            catalog_rows.append({
                "docID": f"C{i}",
                "docTypeCode": (catalog_types[i % len(catalog_types)]
                                if catalog_types else "120"),
                "parentDocID": (catalog_parents[i % len(catalog_parents)]
                                if catalog_parents else None),
                "submitDateTime": (catalog_submit[i % len(catalog_submit)]
                                   if catalog_submit else None),
            })
        expected = {}
        candidates = [
            (r["parent_doc_id"], (r.get("submit_at") or "", r["doc_id"]),
             r["doc_id"])
            for r in index_rows if r.get("doc_type") == "130"
            and r.get("parent_doc_id")
        ] + [
            (r["parentDocID"], (r.get("submitDateTime") or "", r["docID"]),
             r["docID"])
            for r in catalog_rows if r.get("docTypeCode") == "130"
            and r.get("parentDocID")
        ]
        for parent, key, doc_id in candidates:
            if parent not in expected or key > expected[parent][0]:
                expected[parent] = (key, doc_id)
        expected = {p: v[1] for p, v in expected.items()}
        self.assertEqual(
            gold.build_doc_lineage(index_rows, catalog_rows), expected)
        self.assertEqual(
            gold.build_doc_lineage(list(reversed(index_rows)),
                                   list(reversed(catalog_rows))),
            expected)


if __name__ == "__main__":
    unittest.main()
