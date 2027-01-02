"""pipeline.serving_sync の危険箇所の property-based tests。

提供層 (D1) へ送る値の正規化、SQL リテラルのエスケープ、行ハッシュ、
INSERT のバイト上限分割、差分分類、現行ビューの決定規則を検証する。
Cloudflare へは接続せず、SQL はインメモリ SQLite で実際に実行する。
"""
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import unittest
from datetime import date, datetime, timezone

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline import serving_sync as ss  # noqa: E402

PBT_EXAMPLES = int(os.environ.get("HYPOTHESIS_MAX_EXAMPLES", "50"))
PBT = settings(max_examples=PBT_EXAMPLES, deadline=None, derandomize=True,
               database=None,
               suppress_health_check=[HealthCheck.differing_executors])

VALUE = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(min_value=-10 ** 9, max_value=10 ** 9),
    st.floats(allow_nan=True, allow_infinity=True),
    st.text(max_size=20),
    st.dates(),
    st.datetimes(timezones=st.one_of(st.none(), st.timezones())),
)

SPEC = {
    "name": "items",
    "columns": [("id", "INTEGER"), ("name", "TEXT"), ("amount", "REAL")],
    "primary_key": ["id"],
    "indexes": [("idx_items_name", ["name"])],
    "rows": [],
    "write_factor": 2,
}


class NormalizeValuePropertyTest(unittest.TestCase):
    def _expected(self, value):
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
            return None
        if isinstance(value, datetime):
            return value.isoformat()
        if isinstance(value, date):
            return value.isoformat()
        return value

    @PBT
    @given(value=VALUE)
    def test_normalization_and_idempotence(self, value):
        expected = self._expected(value)
        normalized = ss.normalize_value(value)
        self.assertEqual(normalized, expected)
        if isinstance(normalized, float) and math.isnan(normalized):
            self.fail("NaN must not survive normalization")
        self.assertEqual(ss.normalize_value(normalized), normalized)

    def test_nan_and_infinity_are_null(self):
        for value in (float("nan"), float("inf"), float("-inf")):
            self.assertIsNone(ss.normalize_value(value))
        self.assertEqual(ss.normalize_value(True), 1)
        self.assertEqual(ss.normalize_value(False), 0)


class SqlLiteralPropertyTest(unittest.TestCase):
    @PBT
    @given(value=st.one_of(
        st.none(),
        st.booleans(),
        st.integers(min_value=-10 ** 12, max_value=10 ** 12),
        st.floats(allow_nan=False, allow_infinity=False),
        st.text(max_size=40),
    ))
    def test_literal_reference_implementation(self, value):
        literal = ss.sql_literal(value)
        if value is None:
            self.assertEqual(literal, "NULL")
        elif isinstance(value, bool):
            self.assertEqual(literal, "1" if value else "0")
        elif isinstance(value, int):
            self.assertEqual(literal, str(value))
        elif isinstance(value, float):
            self.assertEqual(literal, repr(value))
        else:
            self.assertEqual(literal, "'" + value.replace("'", "''") + "'")
            self.assertTrue(literal.startswith("'") and literal.endswith("'"))
            inner = literal[1:-1]
            self.assertEqual(inner.replace("''", "'"), value)
            for run in re.findall("'+", inner):
                self.assertEqual(len(run) % 2, 0)

    def test_sqlite_roundtrip_for_tricky_strings(self):
        conn = sqlite3.connect(":memory:")
        strings = [
            "O'Brien", "a''b", "'; DROP TABLE items; --",
            "日本語\n\t", "", "'", '"', "\\", "%_",
        ]
        for value in strings:
            got = conn.execute("SELECT " + ss.sql_literal(value)).fetchone()[0]
            self.assertEqual(got, value)
        for value in (None, True, False, 0, -12, 1.25, -2.5):
            got = conn.execute("SELECT " + ss.sql_literal(value)).fetchone()[0]
            if isinstance(value, bool):
                self.assertEqual(got, int(value))
            else:
                self.assertEqual(got, value)


class RowHashPropertyTest(unittest.TestCase):
    def test_hash_sensitive_to_unicode_and_separators(self):
        row = {"a": "日本語", "b": "x"}
        columns = ["a", "b"]
        expected = hashlib.sha256(json.dumps(
            ["日本語", "x"], ensure_ascii=False,
            separators=(",", ":")).encode("utf-8")).hexdigest()
        self.assertEqual(ss.row_hash(row, columns), expected)
        self.assertNotEqual(
            ss.row_hash({"a": "日本語", "b": "x"}, ["b", "a"]),
            expected)

    @PBT
    @given(
        columns=st.lists(
            st.from_regex(r"[a-z_][a-z0-9_]{0,8}", fullmatch=True),
            min_size=0, max_size=5, unique=True),
        extra=st.dictionaries(
            st.from_regex(r"[a-z_][a-z0-9_]{0,8}", fullmatch=True),
            st.one_of(
                st.none(), st.booleans(),
                st.integers(min_value=-10 ** 6, max_value=10 ** 6),
                st.floats(allow_nan=False, allow_infinity=False),
                st.text(max_size=12)),
            max_size=5),
    )
    def test_hash_matches_reference_and_is_deterministic(self, columns,
                                                         extra):
        row = dict(extra)
        expected = hashlib.sha256(
            json.dumps([row.get(c) for c in columns],
                       ensure_ascii=False,
                       separators=(",", ":")).encode("utf-8")).hexdigest()
        first = ss.row_hash(row, columns)
        second = ss.row_hash(row, columns)
        self.assertEqual(first, expected)
        self.assertEqual(first, second)


class SqlGenerationPropertyTest(unittest.TestCase):
    @PBT
    @given(
        n_rows=st.integers(0, 8),
        names=st.lists(
            st.text(alphabet=st.characters(blacklist_characters=["\x00"]),
                    max_size=16),
            min_size=8, max_size=8),
        amounts=st.lists(st.sampled_from([None, 0.0, 1.5, -2.25, 3.0]),
                         min_size=8, max_size=8),
        slack=st.integers(0, 40),
    )
    def test_batched_insert_sql_executes_and_respects_limit(
            self, n_rows, names, amounts, slack):
        rows = [{"id": i + 1, "name": names[i], "amount": amounts[i]}
                for i in range(n_rows)]
        prefix = f'INSERT OR REPLACE INTO "items" ("id", "name", "amount") VALUES '
        max_row = max(
            (len(ss.insert_sql(SPEC, [row]).encode("utf-8"))
             for row in rows), default=len(prefix.encode("utf-8")))
        byte_limit = max(max_row + slack, len(prefix.encode("utf-8")) + 1)
        batches = list(ss.batched_insert_sqls(
            SPEC, rows, byte_limit=byte_limit))
        self.assertEqual(sum(count for _, count in batches), len(rows))
        rebuilt = []
        for sql, count in batches:
            self.assertLessEqual(len(sql.encode("utf-8")), byte_limit)
            self.assertGreater(count, 0)
            part = rows[len(rebuilt):len(rebuilt) + count]
            self.assertEqual(sql, ss.insert_sql(SPEC, part))
            rebuilt.extend(part)
        self.assertEqual(rebuilt, rows)
        conn = sqlite3.connect(":memory:")
        conn.execute(ss.create_table_sql(SPEC))
        for index_sql in ss.create_index_sqls(SPEC):
            conn.execute(index_sql)
        for sql, _ in batches:
            conn.execute(sql)
        conn.commit()
        got = [{"id": r[0], "name": r[1], "amount": r[2]}
               for r in conn.execute(
                   'SELECT "id", "name", "amount" FROM "items" ORDER BY "id"')]
        expected = sorted(rows, key=lambda r: r["id"])
        self.assertEqual(got, expected)

    @PBT
    @given(text=st.text(alphabet="abcdefghij", min_size=1, max_size=200),
           slack=st.integers(0, 50))
    def test_single_row_over_limit_raises(self, text, slack):
        row = {"id": 1, "name": text, "amount": 1.0}
        row_len = len(ss.insert_sql(SPEC, [row]).encode("utf-8"))
        byte_limit = max(1, row_len - 1 - slack)
        with self.assertRaisesRegex(
                ValueError, "single row exceeds SQL byte limit") as ctx:
            list(ss.batched_insert_sqls(SPEC, [row], byte_limit=byte_limit))
        self.assertIn(
            f"row is {len(ss.insert_sql(SPEC, [row]).encode('utf-8'))} bytes",
            str(ctx.exception))

    def test_batch_byte_limit_boundaries(self):
        rows = [{"id": 1, "name": "a", "amount": 1.0},
                {"id": 2, "name": "b", "amount": 2.0}]
        one_len = len(ss.insert_sql(SPEC, [rows[0]]).encode("utf-8"))
        self.assertEqual(
            [(sql, count) for sql, count in ss.batched_insert_sqls(
                SPEC, [rows[0]], byte_limit=one_len)],
            [(ss.insert_sql(SPEC, [rows[0]]), 1)])
        two_len = len(ss.insert_sql(SPEC, rows).encode("utf-8"))
        batches = list(ss.batched_insert_sqls(
            SPEC, rows, byte_limit=two_len))
        self.assertEqual(len(batches), 1)
        self.assertEqual(batches[0][1], 2)
        # ちょうど収まらない大きな上限では分割され、上限も超えない
        batches = list(ss.batched_insert_sqls(
            SPEC, rows, byte_limit=two_len - 1))
        self.assertEqual(sum(count for _, count in batches), 2)
        for sql, _ in batches:
            self.assertLessEqual(len(sql.encode("utf-8")), two_len - 1)
        # 単一行が上限ちょうどでも受理される
        row = {"id": 9, "name": "z", "amount": 3.0}
        row_len = len(ss.insert_sql(SPEC, [row]).encode("utf-8"))
        self.assertEqual(
            list(ss.batched_insert_sqls(SPEC, [row], byte_limit=row_len)),
            [(ss.insert_sql(SPEC, [row]), 1)])

    def test_ddl_and_multi_column_index_shape(self):
        spec = {
            "name": "t",
            "columns": [("id", "INTEGER"), ("a", "TEXT"), ("b", "REAL")],
            "primary_key": ["id"],
            "indexes": [("idx_ab", ["a", "b"])],
            "rows": [],
            "write_factor": 1,
        }
        ddl = ss.create_table_sql(spec)
        self.assertIn('"id" INTEGER PRIMARY KEY', ddl)
        self.assertNotIn('PRIMARY KEY ("id")', ddl)
        composite = dict(spec, primary_key=["a", "id"])
        ddl2 = ss.create_table_sql(composite)
        self.assertIn('PRIMARY KEY ("a", "id")', ddl2)
        self.assertNotIn("INTEGER PRIMARY KEY", ddl2)
        self.assertEqual(
            ss.create_index_sqls(spec),
            ['CREATE INDEX IF NOT EXISTS "idx_ab" ON "t" ("a", "b")'])
        conn = sqlite3.connect(":memory:")
        conn.execute(ddl)
        for index_sql in ss.create_index_sqls(spec):
            conn.execute(index_sql)
        conn.execute(ss.insert_sql(spec, [
            {"id": 1, "a": "x", "b": 1.0},
            {"id": 2, "a": "y", "b": 2.0},
        ]))
        updated = {"id": 1, "a": "x", "b": 9.0}
        update_sql = ss.update_sql(spec, updated)
        self.assertIn('"b" = 9.0', update_sql)
        conn.execute(update_sql)
        conn.commit()
        self.assertEqual(
            conn.execute('SELECT "b" FROM "t" WHERE "id" = 1').fetchone()[0],
            9.0)

    def test_update_and_delete_with_null_key(self):
        spec = {
            "name": "nullable_key",
            "columns": [("id", "INTEGER"), ("code", "TEXT"),
                        ("value", "TEXT")],
            "primary_key": ["id", "code"],
            "indexes": [],
            "rows": [],
            "write_factor": 1,
        }
        conn = sqlite3.connect(":memory:")
        conn.execute(ss.create_table_sql(spec))
        conn.execute(ss.insert_sql(spec, [
            {"id": 1, "code": None, "value": "a"},
            {"id": 1, "code": "X", "value": "b"},
            {"id": 2, "code": None, "value": "c"},
        ]))
        conn.execute(ss.update_sql(
            spec, {"id": 1, "code": None, "value": "updated"}))
        self.assertIn('"code" IS NULL', ss.delete_sql(
            spec, {"id": 2, "code": None}))
        conn.execute(ss.delete_sql(spec, {"id": 2, "code": None}))
        conn.commit()
        got = conn.execute(
            'SELECT "id", "code", "value" FROM "nullable_key" '
            'ORDER BY "id", "code"').fetchall()
        self.assertEqual(got, [(1, None, "updated"), (1, "X", "b")])
        self.assertIn(
            " AND ",
            ss.delete_sql(spec, {"id": 1, "code": None}))
        self.assertIn(
            " AND ",
            ss.update_sql(spec, {"id": 1, "code": "X", "value": "v"}))


class ComputeDiffPropertyTest(unittest.TestCase):
    PERIODS = ["2024-03-31", "2025-03-31", "2026-03-31"]

    @PBT
    @given(
        keys=st.lists(
            st.tuples(st.integers(1, 4),
                      st.sampled_from(PERIODS)),
            min_size=0, max_size=6, unique=True),
        values=st.lists(st.sampled_from([None, 0.0, 1.5, -2.25, 10.0]),
                        min_size=6, max_size=6),
        states=st.lists(st.sampled_from(["absent", "same", "stale"]),
                        min_size=6, max_size=6),
        extra_count=st.integers(0, 3),
        reverse=st.booleans(),
    )
    def test_diff_classifies_and_applies_cleanly(self, keys, values, states,
                                                extra_count, reverse):
        spec = dict(SPEC)
        columns = [c for c, _ in SPEC["columns"]]
        rows = [
            {"id": key[0], "name": f"n{i}", "amount": values[i],
             "period_end": key[1]}
            for i, key in enumerate(keys)
        ]
        spec["rows"] = rows
        spec["primary_key"] = ["id", "period_end"]
        target_keys = {(r["id"], r["period_end"]) for r in rows}
        correct = {
            (r["id"], r["period_end"]): ss.row_hash(r, columns)
            for r in rows
        }
        mirror = {}
        for i, key in enumerate(keys):
            state = states[i]
            if state == "same":
                mirror[key] = correct[key]
            elif state == "stale":
                mirror[key] = "stale-" + str(i)
        for i in range(extra_count):
            mirror[("extra", i)] = "gone-" + str(i)
        if reverse:
            spec["rows"] = list(reversed(spec["rows"]))
            mirror = dict(reversed(list(mirror.items())))
        inserts, updates, deletes = ss.compute_diff(mirror, spec)
        expected_inserts = {
            (r["id"], r["period_end"]) for r in rows
            if (r["id"], r["period_end"]) not in mirror}
        expected_updates = {
            (r["id"], r["period_end"]) for r in rows
            if (r["id"], r["period_end"]) in mirror
            and mirror[(r["id"], r["period_end"])] != correct[
                (r["id"], r["period_end"])]}
        expected_deletes = {k for k in mirror if k not in target_keys}
        self.assertEqual(
            {(r["id"], r["period_end"]) for r in inserts},
            expected_inserts)
        self.assertEqual(
            {(r["id"], r["period_end"]) for r in updates},
            expected_updates)
        self.assertEqual(set(deletes), expected_deletes)
        self.assertFalse(expected_inserts & expected_updates)
        # 差分を適用すると目標状態のハッシュに一致する
        applied = dict(mirror)
        for row in inserts + updates:
            applied[(row["id"], row["period_end"])] = ss.row_hash(
                row, columns)
        for key in deletes:
            applied.pop(key)
        self.assertEqual(applied, correct)


class CurrentViewPropertyTest(unittest.TestCase):
    @PBT
    @given(
        rows=st.lists(st.fixed_dictionaries({
            "internal_id": st.integers(1, 3),
            "edinet_code": st.sampled_from(["E00001", "E00002", "E00003"]),
            "assignment_basis": st.sampled_from([
                "initial_v1", "jcn_strong", "new_in_codelist"]),
            "last_seen_date": st.sampled_from([
                "2025-01-01", "2026-01-01", "2026-11-19"]),
            "in_latest_snapshot": st.booleans(),
        }), max_size=10),
    )
    def test_current_edinet_code_ranking(self, rows):
        expected = {}
        for iid in {r["internal_id"] for r in rows}:
            eligible = [r for r in rows if r["internal_id"] == iid
                        and r["in_latest_snapshot"]]
            if not eligible:
                continue
            def rank(r):
                return (r["last_seen_date"],
                        0 if r["assignment_basis"] == "initial_v1" else 1)
            best_rank = max(rank(r) for r in eligible)
            expected[iid] = min(
                r["edinet_code"] for r in eligible if rank(r) == best_rank)
        self.assertEqual(ss.derive_current_edinet_code(rows), expected)
        self.assertEqual(
            ss.derive_current_edinet_code(list(reversed(rows))), expected)

    @PBT
    @given(
        rows=st.lists(st.fixed_dictionaries({
            "internal_id": st.integers(1, 3),
            "kind": st.sampled_from(["company_name", "corporate_number"]),
            "value": st.sampled_from(["甲", "乙", "丙", "A", "B"]),
            "last_observed_date": st.sampled_from([
                "2025-01-01", "2026-01-01", "2026-11-19"]),
            "observation_count": st.integers(0, 10),
        }), max_size=10),
    )
    def test_current_name_ranking(self, rows):
        expected = {}
        for iid in {r["internal_id"] for r in rows}:
            eligible = [r for r in rows if r["internal_id"] == iid
                        and r["kind"] == ss.NAME_KIND]
            if not eligible:
                continue
            best_rank = max(
                (r["last_observed_date"], r["observation_count"])
                for r in eligible)
            expected[iid] = min(
                r["value"] for r in eligible
                if (r["last_observed_date"], r["observation_count"])
                == best_rank)
        self.assertEqual(ss.derive_current_name(rows), expected)
        self.assertEqual(
            ss.derive_current_name(list(reversed(rows))), expected)

    @PBT
    @given(
        rows=st.lists(st.fixed_dictionaries({
            "internal_id": st.integers(1, 3),
            "period_start": st.sampled_from([
                "2023-04-01", "2024-04-01", "2025-01-01"]),
            "period_end": st.sampled_from([
                "2024-03-31", "2025-03-31", "2026-03-31"]),
            "net_sales": st.integers(0, 100),
        }), max_size=10, unique_by=lambda r: (
            r["internal_id"], r["period_start"], r["period_end"])),
    )
    def test_latest_annual_selection(self, rows):
        best = {}
        for row in rows:
            iid = row["internal_id"]
            rank = (row["period_end"], row["period_start"])
            if iid not in best or rank > best[iid][0]:
                best[iid] = (rank, row)
        expected = [best[iid][1] for iid in sorted(best)]
        self.assertEqual(ss.derive_latest_annual(rows), expected)
        self.assertEqual(ss.derive_latest_annual(list(reversed(rows))),
                         expected)

    def test_latest_annual_keeps_first_on_complete_tie(self):
        rows = [
            {"internal_id": 1, "period_start": "2024-04-01",
             "period_end": "2025-03-31", "net_sales": 1.0},
            {"internal_id": 1, "period_start": "2024-04-01",
             "period_end": "2025-03-31", "net_sales": 2.0},
        ]
        self.assertEqual(
            [r["net_sales"] for r in ss.derive_latest_annual(rows)], [1.0])
        self.assertEqual(
            [r["net_sales"] for r in ss.derive_latest_annual(
                list(reversed(rows)))], [2.0])

    def test_build_company_rows_with_primary_and_missing_fields(self):
        companies = [{"internal_id": 1, "status": "active"},
                     {"internal_id": 2, "status": "absent"}]
        sec_rows = [{"internal_id": 1, "securities_code": "11110",
                     "security_kind": "普通株式", "is_primary": True}]
        got = ss.build_company_rows(
            companies, {1: "E1"}, {1: "甲"}, sec_rows)
        self.assertEqual(got, [
            {"internal_id": 1, "edinet_code": "E1", "name": "甲",
             "status": "active", "primary_securities_code": "11110",
             "security_kind": "普通株式"},
            {"internal_id": 2, "edinet_code": None, "name": None,
             "status": "absent", "primary_securities_code": None,
             "security_kind": None},
        ])

    def test_name_and_code_ties_are_lexicographic_minimum(self):
        history = [
            {"internal_id": 1, "kind": "company_name", "value": "B",
             "last_observed_date": "2026-01-01", "observation_count": 2},
            {"internal_id": 1, "kind": "company_name", "value": "A",
             "last_observed_date": "2026-01-01", "observation_count": 2},
            {"internal_id": 1, "kind": "company_name", "value": "C",
             "last_observed_date": "2026-01-01", "observation_count": 1},
        ]
        self.assertEqual(ss.derive_current_name(history), {1: "A"})
        self.assertEqual(
            ss.derive_current_name(list(reversed(history))), {1: "A"})
        codes = [
            {"internal_id": 1, "edinet_code": "E9",
             "assignment_basis": "jcn_strong",
             "last_seen_date": "2026-01-01", "in_latest_snapshot": True},
            {"internal_id": 1, "edinet_code": "E1",
             "assignment_basis": "jcn_strong",
             "last_seen_date": "2026-01-01", "in_latest_snapshot": True},
        ]
        self.assertEqual(ss.derive_current_edinet_code(codes), {1: "E1"})

    @PBT
    @given(
        companies=st.lists(st.fixed_dictionaries({
            "internal_id": st.integers(1, 5),
            "status": st.sampled_from(["active", "absent"]),
        }), unique_by=lambda r: r["internal_id"], max_size=4),
        security_specs=st.lists(st.tuples(
            st.integers(1, 5),
            st.sampled_from(["11110", "22220", None]),
            st.sampled_from([True, False]),
        ), max_size=4),
    )
    def test_build_company_rows_primary_security(self, companies,
                                                 security_specs):
        primaries = {}
        sec_rows = []
        for iid, code, is_primary in security_specs:
            if is_primary:
                primaries[iid] = (code, "普通株式")
            sec_rows.append({
                "internal_id": iid, "securities_code": code,
                "security_kind": "普通株式", "is_primary": is_primary,
            })
        codes = {c["internal_id"]: f"E{c['internal_id']:05d}"
                 for c in companies}
        names = {c["internal_id"]: f"会社{c['internal_id']}"
                 for c in companies}
        got = ss.build_company_rows(companies, codes, names, sec_rows)
        expected = []
        for company in companies:
            iid = company["internal_id"]
            primary = primaries.get(iid)
            expected.append({
                "internal_id": iid,
                "edinet_code": codes[iid],
                "name": names[iid],
                "status": company["status"],
                "primary_securities_code":
                    primary[0] if primary else None,
                "security_kind": primary[1] if primary else None,
            })
        self.assertEqual(got, expected)


if __name__ == "__main__":
    unittest.main()
