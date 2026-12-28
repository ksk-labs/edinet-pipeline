"""pipeline.serving_sync のテスト (P2-T6)。

実行: リポジトリのルートで `python -m unittest discover -s tests`
Cloudflare へは接続せず、D1 は SQLite で模したフェイクで置き換える。
"""
import io
import json
import math
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pyarrow as pa
import pyarrow.parquet as pq

from pipeline.serving_sync import (
    BudgetLedger, D1Client, D1DailyLimitError, D1Error, MAX_QUERY_ATTEMPTS,
    batched_insert_sqls, build_company_rows, cloudflare_call,
    compute_diff, create_table_sql, delete_sql, derive_current_edinet_code,
    derive_current_name, derive_latest_annual, download_inputs, insert_sql,
    main, row_hash, run_sync, sqlite_type,
    update_sql, write_diag, write_progress,
)

GEN = "2026-11-20T00:00:00+00:00"
PROV = {"source_kind": "test", "source_id": "test",
        "generated_at": GEN, "redistribution": "test"}


class FakeD1:
    """D1 REST を SQLite で模したフェイク (call の署名は cf_api と同じ)。"""

    def __init__(self):
        self.conn = sqlite3.connect(":memory:")
        self.queries = []

    def call(self, method, path, body=None):
        if method == "GET":
            return 200, {"success": True, "result": {"file_size": 4242}}
        sql = body["sql"]
        self.queries.append(sql)
        cur = self.conn.execute(sql)
        if cur.description:
            cols = [d[0] for d in cur.description]
            results = [dict(zip(cols, row)) for row in cur.fetchall()]
            written = 0
        else:
            results = []
            written = cur.rowcount if cur.rowcount > 0 else 0
        self.conn.commit()
        return 200, {"success": True, "result": [
            {"success": True, "results": results,
             "meta": {"rows_written": written}}]}

    def client(self):
        return D1Client(self.call, "acct", "dbid")

    def rows(self, table):
        cur = self.conn.execute(f'SELECT * FROM "{table}"')
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]


def write_parquet(cache_dir, rel, table):
    path = os.path.join(cache_dir, rel.replace("/", "_"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    pq.write_table(table, path)


def build_fixture_cache(cache_dir):
    """同期の入力一式 (小さな標本) を cache_dir へ書く。"""
    os.makedirs(cache_dir, exist_ok=True)
    prov_cols = {
        "source_kind": pa.array(["test"] * 3),
        "source_id": pa.array(["test"] * 3),
        "generated_at": pa.array([GEN] * 3),
        "redistribution": pa.array(["test"] * 3),
    }
    write_parquet(cache_dir, "master/companies.parquet", pa.table({
        "internal_id": pa.array([1, 2, 3], pa.int64()),
        "status": pa.array(["active", "active", "absent"]),
        "disappearance_reason": pa.array([None, None, "merged"]),
        "successor_internal_id": pa.array([None, None, None], pa.int64()),
        "first_seen_date": pa.array(["2020-01-01"] * 3),
        "last_seen_date": pa.array(["2026-11-19"] * 3),
        **prov_cols,
    }))
    write_parquet(cache_dir, "master/edinet_codes.parquet", pa.table({
        "internal_id": pa.array([1, 2, 2], pa.int64()),
        "edinet_code": pa.array(["E00001", "E00002", "E00003"]),
        "assignment_basis": pa.array(
            ["new_in_codelist", "initial_v1", "jcn_strong"]),
        "connected_from": pa.array([None, None, None]),
        "filer_role": pa.array(["filer"] * 3),
        "first_seen_date": pa.array(["2020-01-01"] * 3),
        "last_seen_date": pa.array(
            ["2026-11-19", "2026-11-19", "2025-01-01"]),
        "in_latest_snapshot": pa.array([True, True, False]),
        **prov_cols,
    }))
    write_parquet(cache_dir, "master/identifier_history.parquet", pa.table({
        "internal_id": pa.array([1, 1, 2, 3, 1], pa.int64()),
        "edinet_code": pa.array(
            ["E00001", "E00001", "E00002", "E00009", "E00001"]),
        "kind": pa.array(["company_name", "company_name", "company_name",
                          "company_name", "corporate_number"]),
        "value": pa.array(["旧アルファ", "株式会社アルファ", "株式会社ベータ",
                           "株式会社ガンマ", "1000000000001"]),
        "source_value": pa.array([""] * 5),
        "value_normalized": pa.array([""] * 5),
        "change_key": pa.array([""] * 5),
        "is_placeholder": pa.array([False] * 5),
        "first_observed_date": pa.array(
            ["2020-01-01", "2023-05-01", "2020-01-01", "2020-01-01",
             "2020-01-01"]),
        "last_observed_date": pa.array(
            ["2023-04-30", "2026-11-19", "2026-11-19", "2026-11-19",
             "2026-11-19"]),
        "observation_count": pa.array([3, 9, 4, 2, 9], pa.int64()),
        **{k: pa.array([v[0]] * 5) for k, v in prov_cols.items()},
        "source_sha256": pa.array(["x" * 64] * 5),
    }))
    write_parquet(cache_dir, "master/securities.parquet", pa.table({
        "internal_id": pa.array([1, 2], pa.int64()),
        "edinet_code": pa.array(["E00001", "E00002"]),
        "securities_code": pa.array(["11110", "22220"]),
        "security_kind": pa.array(["普通株式", "普通株式"]),
        "reserve_digit": pa.array(["0", "0"]),
        "is_primary": pa.array([True, True]),
        "primary_basis": pa.array(["latest_snapshot"] * 2),
        "first_observed_date": pa.array(["2020-01-01"] * 2),
        "last_observed_date": pa.array(["2026-11-19"] * 2),
        "observation_count": pa.array([9, 4], pa.int64()),
        "in_latest_snapshot": pa.array([True, True]),
        **{k: pa.array([v[0]] * 2) for k, v in prov_cols.items()},
    }))
    write_parquet(cache_dir, "gold/annual.parquet", pa.table({
        "internal_id": pa.array([1, 1, 2], pa.int64()),
        "edinet_code": pa.array(["E00001", "E00001", "E00002"]),
        "market": pa.array(["JP"] * 3),
        "period_start": pa.array(
            ["2023-04-01", "2024-04-01", "2024-04-01"]),
        "period_end": pa.array(["2024-03-31", "2025-03-31", "2025-03-31"]),
        "period_months": pa.array([12, 12, 12], pa.int64()),
        "is_irregular": pa.array([False] * 3),
        "net_sales": pa.array([100.0, 120.0, float("nan")], pa.float64()),
        "source_doc_id": pa.array(["S1", "S2", "S3"]),
        **{k: pa.array([v[0]] * 3) for k, v in prov_cols.items()},
    }))
    write_parquet(cache_dir, "gold/quarterly.parquet", pa.table({
        "internal_id": pa.array([1], pa.int64()),
        "edinet_code": pa.array(["E00001"]),
        "period_start": pa.array(["2024-04-01"]),
        "period_end": pa.array(["2024-06-30"]),
        "doc_type": pa.array(["四半期報告書"]),
        "net_sales": pa.array([30.0], pa.float64()),
        **{k: pa.array([v[0]]) for k, v in prov_cols.items()},
    }))
    write_parquet(cache_dir, "gold/dividends.parquet", pa.table({
        "internal_id": pa.array([1], pa.int64()),
        "edinet_code": pa.array(["E00001"]),
        "securities_code": pa.array([None], pa.string()),
        "period_start": pa.array(["2024-04-01"]),
        "period_end": pa.array(["2025-03-31"]),
        "term_kind": pa.array(["annual"]),
        "amount_per_share": pa.array([50.0], pa.float64()),
        **{k: pa.array([v[0]]) for k, v in prov_cols.items()},
    }))
    write_parquet(cache_dir, "master/company_events.parquet", pa.table({
        "event_id": pa.array(["ev1", "ev2"]),
        "internal_id": pa.array([1, 2], pa.int64()),
        "edinet_code": pa.array(["E00001", "E00002"]),
        "event_kind": pa.array(["representative_change"] * 2),
        "disclosed_at": pa.array(
            ["2025-06-01T00:00:00+00:00", "2025-07-01T00:00:00+00:00"]),
        "related_internal_id": pa.array([None, None], pa.int64()),
        **{k: pa.array([v[0]] * 2) for k, v in prov_cols.items()},
        "source_sha256": pa.array(["x" * 64] * 2),
    }))
    write_parquet(cache_dir, "master/company_relationships.parquet",
                  pa.table({
        "parent_internal_id": pa.array([1], pa.int64()),
        "parent_edinet_code": pa.array(["E00001"]),
        "subsidiary_internal_id": pa.array([None], pa.int64()),
        "subsidiary_edinet_code": pa.array(["E99999"]),
        "relation_kind": pa.array(["large_holding"]),
        "first_observed_date": pa.array(["2025-01-01"]),
        "last_observed_date": pa.array(["2025-01-01"]),
        "observation_count": pa.array([1], pa.int64()),
        **{k: pa.array([v[0]]) for k, v in prov_cols.items()},
        "source_sha256": pa.array(["x" * 64]),
    }))
    with open(os.path.join(cache_dir, "gold_summary.json"), "w",
              encoding="utf-8") as f:
        json.dump({"snapshot_date": "2026-11-20", "generated_at": GEN}, f)


class TypeMappingTest(unittest.TestCase):
    def test_sqlite_type(self):
        self.assertEqual(sqlite_type(pa.int64()), "INTEGER")
        self.assertEqual(sqlite_type(pa.int32()), "INTEGER")
        self.assertEqual(sqlite_type(pa.float64()), "REAL")
        self.assertEqual(sqlite_type(pa.string()), "TEXT")
        self.assertEqual(sqlite_type(pa.bool_()), "INTEGER")
        self.assertEqual(sqlite_type(pa.date32()), "TEXT")

    def test_sqlite_type_unsupported(self):
        with self.assertRaises(ValueError):
            sqlite_type(pa.binary())


class CurrentViewTest(unittest.TestCase):
    def test_code_prefers_latest_snapshot_and_seen_date(self):
        rows = [
            {"internal_id": 1, "edinet_code": "E00002",
             "assignment_basis": "jcn_strong", "last_seen_date": "2025-01-01",
             "in_latest_snapshot": True},
            {"internal_id": 1, "edinet_code": "E00001",
             "assignment_basis": "initial_v1", "last_seen_date": "2026-01-01",
             "in_latest_snapshot": True},
            {"internal_id": 1, "edinet_code": "E00003",
             "assignment_basis": "jcn_strong", "last_seen_date": "2026-06-01",
             "in_latest_snapshot": False},
        ]
        self.assertEqual(derive_current_edinet_code(rows), {1: "E00001"})

    def test_code_tie_prefers_codelist_basis_then_smaller_code(self):
        rows = [
            {"internal_id": 1, "edinet_code": "E00009",
             "assignment_basis": "initial_v1", "last_seen_date": "2026-11-19",
             "in_latest_snapshot": True},
            {"internal_id": 1, "edinet_code": "E00008",
             "assignment_basis": "jcn_strong", "last_seen_date": "2026-11-19",
             "in_latest_snapshot": True},
        ]
        self.assertEqual(derive_current_edinet_code(rows), {1: "E00008"})

    def test_name_uses_company_name_kind_and_recency(self):
        rows = [
            {"internal_id": 1, "kind": "company_name", "value": "旧名称",
             "last_observed_date": "2020-01-01", "observation_count": 10},
            {"internal_id": 1, "kind": "company_name", "value": "現名称",
             "last_observed_date": "2026-01-01", "observation_count": 1},
            {"internal_id": 1, "kind": "corporate_number",
             "value": "1000000000001", "last_observed_date": "2026-06-01",
             "observation_count": 99},
            {"internal_id": 2, "kind": "company_name", "value": "乙",
             "last_observed_date": "2026-01-01", "observation_count": 5},
            {"internal_id": 2, "kind": "company_name", "value": "甲",
             "last_observed_date": "2026-01-01", "observation_count": 3},
        ]
        self.assertEqual(derive_current_name(rows),
                         {1: "現名称", 2: "乙"})

    def test_build_company_rows_missing_values(self):
        companies = [{"internal_id": 7, "status": "absent"}]
        rows = build_company_rows(companies, {}, {}, [])
        self.assertEqual(rows, [{
            "internal_id": 7, "edinet_code": None, "name": None,
            "status": "absent", "primary_securities_code": None,
            "security_kind": None}])

    def test_latest_annual_tie_breaks_by_period_start(self):
        rows = [
            {"internal_id": 1, "period_end": "2025-03-31",
             "period_start": "2024-04-01", "net_sales": 1.0},
            {"internal_id": 1, "period_end": "2025-03-31",
             "period_start": "2025-01-01", "net_sales": 2.0},
            {"internal_id": 1, "period_end": "2024-03-31",
             "period_start": "2023-04-01", "net_sales": 3.0},
        ]
        latest = derive_latest_annual(rows)
        self.assertEqual(len(latest), 1)
        self.assertEqual(latest[0]["net_sales"], 2.0)


SPEC = {
    "name": "t",
    "columns": [("internal_id", "INTEGER"), ("period_end", "TEXT"),
                ("value", "REAL")],
    "primary_key": ["internal_id", "period_end"],
    "indexes": [],
    "rows": [],
    "write_factor": 2,
}


class DiffAndSqlTest(unittest.TestCase):
    def test_compute_diff_classifies(self):
        rows = [
            {"internal_id": 1, "period_end": "2024-03-31", "value": 1.0},
            {"internal_id": 1, "period_end": "2025-03-31", "value": 2.0},
            {"internal_id": 2, "period_end": "2025-03-31", "value": 3.0},
        ]
        spec = dict(SPEC, rows=rows)
        columns = [c for c, _ in SPEC["columns"]]
        mirror = {
            (1, "2024-03-31"): row_hash(rows[0], columns),
            (1, "2025-03-31"): "stale-hash",
            (9, "2020-03-31"): "gone",
        }
        inserts, updates, deletes = compute_diff(mirror, spec)
        self.assertEqual([r["internal_id"] for r in inserts], [2])
        self.assertEqual([r["value"] for r in updates], [2.0])
        self.assertEqual(deletes, [(9, "2020-03-31")])

    def test_insert_sql_escapes_quotes(self):
        spec = {"name": "companies",
                "columns": [("internal_id", "INTEGER"), ("name", "TEXT")],
                "primary_key": ["internal_id"], "indexes": [],
                "rows": [], "write_factor": 2}
        sql = insert_sql(spec, [{"internal_id": 1, "name": "O'Brien"}])
        self.assertIn("'O''Brien'", sql)

    def test_update_and_delete_sql_with_null_key(self):
        spec = {"name": "gold_dividends",
                "columns": [("internal_id", "INTEGER"),
                            ("securities_code", "TEXT"),
                            ("amount", "REAL")],
                "primary_key": ["internal_id", "securities_code"],
                "indexes": [], "rows": [], "write_factor": 2}
        row = {"internal_id": 1, "securities_code": None, "amount": 5.0}
        self.assertIn('"securities_code" IS NULL', update_sql(spec, row))
        self.assertIn('"securities_code" IS NULL',
                      delete_sql(spec, row))

    def test_create_table_sql_single_int_pk(self):
        sql = create_table_sql(SPEC | {"primary_key": ["internal_id"]})
        self.assertIn('"internal_id" INTEGER PRIMARY KEY', sql)

    def test_batched_insert_sqls_respects_byte_limit(self):
        spec = {"name": "companies",
                "columns": [("internal_id", "INTEGER"), ("name", "TEXT")],
                "primary_key": ["internal_id"], "indexes": [],
                "rows": [], "write_factor": 2}
        rows = [{"internal_id": i, "name": "あ" * 4000}
                for i in range(30)]
        total = 0
        batches = list(batched_insert_sqls(spec, rows, byte_limit=30_000))
        self.assertGreater(len(batches), 1)
        for sql, count in batches:
            self.assertLessEqual(len(sql.encode("utf-8")), 30_000)
            total += count
        self.assertEqual(total, 30)

    def test_batched_insert_sqls_counts_separator_bytes(self):
        # 区切り ", " は2バイト。1バイトとして数えると、多数の
        # 小さい行を束ねたバッチの実長が上限を超える（2026-11-20
        # の初回同期で companies の最初のバッチが 101,119 バイト
        # になり D1 の SQLITE_TOOBIG で失敗した）。
        spec = {"name": "companies",
                "columns": [("internal_id", "INTEGER"), ("name", "TEXT")],
                "primary_key": ["internal_id"], "indexes": [],
                "rows": [], "write_factor": 2}
        rows = [{"internal_id": i, "name": "x"}
                for i in range(2000)]
        total = 0
        batches = list(batched_insert_sqls(spec, rows, byte_limit=10_000))
        self.assertGreater(len(batches), 1)
        for sql, count in batches:
            self.assertLessEqual(len(sql.encode("utf-8")), 10_000)
            total += count
        self.assertEqual(total, 2000)

    def test_batched_insert_sqls_rejects_oversize_single_row(self):
        # N-3: 単一行だけで上限を超える場合は明示的に止める。
        spec = {"name": "companies",
                "columns": [("internal_id", "INTEGER"), ("name", "TEXT")],
                "primary_key": ["internal_id"], "indexes": [],
                "rows": [], "write_factor": 2}
        rows = [{"internal_id": 1, "name": "あ" * 40000}]
        with self.assertRaises(ValueError):
            list(batched_insert_sqls(spec, rows, byte_limit=30_000))


class BudgetLedgerTest(unittest.TestCase):
    def test_accumulates_and_persists(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "state.json")
            ledger = BudgetLedger(path, 100)
            self.assertEqual(ledger.remaining(), 100)
            ledger.add(30)
            self.assertEqual(ledger.remaining(), 70)
            reloaded = BudgetLedger(path, 100)
            self.assertEqual(reloaded.used_today(), 30)
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            self.assertEqual(reloaded.state["days"], {today: 30})


UNAUTH_401 = (401, {"success": False, "result": None,
                     "errors": [{"code": 10000,
                                 "message": "Authentication error"}],
                     "messages": []})
TOO_BIG_400 = (400, {"success": False, "result": None,
                     "errors": [{"code": 7500,
                                 "message": "statement too long: SQLITE_TOOBIG"}],
                     "messages": []})


def _ok_query(rows=None, written=0):
    return 200, {"success": True, "result": [
        {"success": True, "results": rows or [],
         "meta": {"rows_written": written}}]}


class ScriptedCall:
    """D1Client へ渡す、応答を台本どおりに返す call。"""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def call(self, method, path, body=None):
        self.calls.append((method, path, body))
        if self.script:
            return self.script.pop(0)
        return _ok_query()


class D1ClientRetryTest(unittest.TestCase):
    def _client(self, script):
        call = ScriptedCall(script)
        client = D1Client(call.call, "acct", "dbid",
                          retry_base_delay_s=0)
        return client, call

    def test_401_then_success_retries(self):
        # 2026-11-22 の再現: 401 のあと再試行で成功する。
        client, call = self._client(
            [UNAUTH_401, _ok_query([{"n": 3}])])
        rows, written = client.query(
            "SELECT COUNT(*) AS n FROM \"t\"")
        self.assertEqual(rows, [{"n": 3}])
        self.assertEqual(written, 0)
        self.assertEqual(len(call.calls), 2)

    def test_retryable_statuses_then_success(self):
        for status in (429, 500, 502, 503):
            client, call = self._client([
                (status, {"success": False, "result": None,
                          "errors": [], "messages": []}),
                _ok_query()])
            rows, _ = client.query("SELECT 1")
            self.assertEqual(rows, [])
            self.assertEqual(len(call.calls), 2)

    def test_retry_exhausted_raises_after_max_attempts(self):
        client, call = self._client([UNAUTH_401] * MAX_QUERY_ATTEMPTS)
        with self.assertRaises(D1Error):
            client.query("SELECT 1")
        self.assertEqual(len(call.calls), MAX_QUERY_ATTEMPTS)

    def test_400_sqlite_toobig_not_retried(self):
        # SQLITE_TOOBIG は送り直しても同じ結果になるため即失敗。
        client, call = self._client([TOO_BIG_400])
        with self.assertRaises(D1Error):
            client.query("INSERT ...")
        self.assertEqual(len(call.calls), 1)

    def test_daily_limit_7500_is_partial_signal_not_retried(self):
        limit = (400, {"success": False, "result": None,
                       "errors": [{"code": 7500, "message":
                                   "Your account has exceeded D1's free "
                                   "tier daily row write limit"}],
                       "messages": []})
        client, call = self._client([limit])
        with self.assertRaises(D1DailyLimitError):
            client.query("INSERT ...")
        self.assertEqual(len(call.calls), 1)

    def test_toobig_7500_is_not_daily_limit(self):
        client, call = self._client([TOO_BIG_400])
        with self.assertRaises(D1Error) as ctx:
            client.query("INSERT ...")
        self.assertNotIsInstance(ctx.exception, D1DailyLimitError)

    def test_403_not_retried(self):
        client, call = self._client([
            (403, {"success": False, "result": None,
                   "errors": [{"code": 10001, "message": "Forbidden"}],
                   "messages": []})])
        with self.assertRaises(D1Error):
            client.query("SELECT 1")
        self.assertEqual(len(call.calls), 1)

    def test_database_info_retries(self):
        client, call = self._client([
            (503, {"success": False, "result": None,
                   "errors": [], "messages": []}),
            (200, {"success": True, "result": {"file_size": 4242}})])
        self.assertEqual(client.database_info(), {"file_size": 4242})
        self.assertEqual(len(call.calls), 2)

    def test_retry_delay_grows_exponentially(self):
        scripted = ScriptedCall([
            (500, {"success": False, "result": None,
                   "errors": [], "messages": []})] * 3)
        client = D1Client(scripted.call, "acct", "dbid")
        with mock.patch("time.sleep") as sleep:
            with self.assertRaises(D1Error):
                client.query("SELECT 1")
        self.assertEqual([c.args for c in sleep.call_args_list],
                         [(2.0,), (4.0,)])
        self.assertEqual(len(scripted.calls), 3)


class SyncEndToEndTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.work_dir = self.tmp.name
        build_fixture_cache(os.path.join(self.work_dir, "cache"))
        patcher = mock.patch("pipeline.serving_sync.download_inputs",
                             lambda cache_dir: None)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)
        self.fake = FakeD1()

    def test_full_sync_then_noop(self):
        report = run_sync(self.work_dir, client=self.fake.client())
        self.assertEqual(report["status"], "complete")
        self.assertTrue(report["complete"])
        self.assertEqual(report.get("count_mismatches", {}), {})
        self.assertEqual(report["d1_file_size"], 4242)
        companies = {r["internal_id"]: r for r in self.fake.rows("companies")}
        self.assertEqual(companies[1]["edinet_code"], "E00001")
        self.assertEqual(companies[1]["name"], "株式会社アルファ")
        self.assertEqual(companies[1]["primary_securities_code"], "11110")
        self.assertEqual(companies[2]["edinet_code"], "E00002")
        self.assertIsNone(companies[3]["edinet_code"])
        annual = self.fake.rows("gold_annual")
        self.assertEqual(len(annual), 3)
        nan_row = [r for r in annual if r["internal_id"] == 2][0]
        self.assertIsNone(nan_row["net_sales"])
        latest = self.fake.rows("gold_annual_latest")
        self.assertEqual(len(latest), 2)
        self.assertEqual(
            [r for r in latest if r["internal_id"] == 1][0]["period_end"],
            "2025-03-31")
        self.assertEqual(len(self.fake.rows("gold_dividends")), 1)
        self.assertEqual(len(self.fake.rows("relationships")), 1)
        meta = {r["key"]: r["value"]
                for r in self.fake.rows("serving_meta")}
        self.assertEqual(meta["snapshot_date"], "2026-11-20")
        counts = json.loads(meta["table_counts"])
        self.assertEqual(counts["gold_annual"], 3)

        second = run_sync(self.work_dir, client=self.fake.client())
        self.assertEqual(second["status"], "noop")
        self.assertEqual(second["planned_ops"], 0)

    def test_budget_stops_and_next_day_resumes(self):
        report = run_sync(self.work_dir, client=self.fake.client(),
                          daily_budget=2)
        self.assertEqual(report["status"], "partial")
        self.assertFalse(report["complete"])
        self.assertEqual(report["applied_ops"], 1)
        meta = {r["key"]: r["value"]
                for r in self.fake.rows("serving_meta")}
        self.assertNotIn("snapshot_date", meta)
        state_path = os.path.join(self.work_dir, "sync_state.json")
        with open(state_path, encoding="utf-8") as f:
            state = json.load(f)
        state["days"] = {"2000-01-01": state["days"][
            datetime.now(timezone.utc).strftime("%Y-%m-%d")]}
        with open(state_path, "w", encoding="utf-8") as f:
            json.dump(state, f)
        resumed = run_sync(self.work_dir, client=self.fake.client())
        self.assertEqual(resumed["status"], "complete")
        meta = {r["key"]: r["value"]
                for r in self.fake.rows("serving_meta")}
        self.assertEqual(meta["snapshot_date"], "2026-11-20")

    def test_pinned_snapshot_not_redownloaded_until_complete(self):
        # 目標固定の回帰: 部分適用の間は入力を再取得せず、完了で
        # 固定が解けること (毎回最新を取ると UPDATE が予算を食い
        # 続けて後段の表へ届かない)。
        downloads = []
        with mock.patch("pipeline.serving_sync.download_inputs",
                        lambda cache_dir: downloads.append(cache_dir)):
            report = run_sync(self.work_dir, client=self.fake.client(),
                              daily_budget=2)
            self.assertEqual(report["status"], "partial")
            self.assertEqual(report["pinned_snapshot_date"],
                             "2026-11-20")
            self.assertEqual(len(downloads), 1)
            state_path = os.path.join(self.work_dir, "sync_state.json")
            with open(state_path, encoding="utf-8") as f:
                state = json.load(f)
            state["days"] = {}
            with open(state_path, "w", encoding="utf-8") as f:
                json.dump(state, f)
            resumed = run_sync(self.work_dir, client=self.fake.client())
            self.assertEqual(resumed["status"], "complete")
            self.assertEqual(len(downloads), 1)
            with open(state_path, encoding="utf-8") as f:
                state = json.load(f)
            self.assertNotIn("pinned_snapshot_date", state)
            run_sync(self.work_dir, client=self.fake.client())
            self.assertEqual(len(downloads), 2)

    def test_inserts_applied_before_updates_across_tables(self):
        # 適用順の回帰: 予算が INSERT 1件分しか無いとき、前段の表
        # (gold_annual) の UPDATE より後段の表 (gold_dividends) の
        # INSERT が先に適用されること。
        run_sync(self.work_dir, client=self.fake.client())
        cache_dir = os.path.join(self.work_dir, "cache")
        annual = pq.read_table(
            os.path.join(cache_dir, "gold_annual.parquet"))
        rows = annual.to_pylist()
        rows[0]["net_sales"] = 999.0
        write_parquet(cache_dir, "gold/annual.parquet",
                      pa.Table.from_pylist(rows, schema=annual.schema))
        dividends = pq.read_table(
            os.path.join(cache_dir, "gold_dividends.parquet"))
        drows = dividends.to_pylist()
        extra = dict(drows[0])
        extra["internal_id"] = 2
        write_parquet(cache_dir, "gold/dividends.parquet",
                      pa.Table.from_pylist(drows + [extra],
                                           schema=dividends.schema))
        state_path = os.path.join(self.work_dir, "sync_state.json")
        with open(state_path, encoding="utf-8") as f:
            state = json.load(f)
        state["days"] = {}
        with open(state_path, "w", encoding="utf-8") as f:
            json.dump(state, f)
        report = run_sync(self.work_dir, client=self.fake.client(),
                          daily_budget=2)
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["applied_ops"], 1)
        self.assertEqual(len(self.fake.rows("gold_dividends")), 2)
        annual_rows = self.fake.rows("gold_annual")
        self.assertNotIn(999.0, [r["net_sales"] for r in annual_rows])

    def test_null_key_dividend_update_propagates(self):
        # M-1 の再現: 主キーに NULL を含む dividends 行の値の更新が、
        # D1 へ正しく伝わり、ミラーに旧行が残留しないこと。
        run_sync(self.work_dir, client=self.fake.client())
        cache_dir = os.path.join(self.work_dir, "cache")
        dividends = pq.read_table(
            os.path.join(cache_dir, "gold_dividends.parquet"))
        rows = dividends.to_pylist()
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0]["securities_code"])
        rows[0]["amount_per_share"] = 60.0
        write_parquet(cache_dir, "gold/dividends.parquet",
                      pa.Table.from_pylist(rows, schema=dividends.schema))
        report = run_sync(self.work_dir, client=self.fake.client())
        self.assertEqual(report["status"], "complete")
        self.assertEqual(report["applied_ops"], 1)
        self.assertEqual(report.get("count_mismatches", {}), {})
        rows = self.fake.rows("gold_dividends")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["amount_per_share"], 60.0)
        mirror = sqlite3.connect(os.path.join(self.work_dir, "mirror.sqlite"))
        mirror_count = mirror.execute(
            'SELECT COUNT(*) FROM "gold_dividends"').fetchone()[0]
        mirror.close()
        self.assertEqual(mirror_count, 1)

    def test_mismatch_blocks_snapshot_advance(self):
        # S-1 の回帰: 行数に不一致がある回は complete にせず、
        # snapshot_date を進めないこと。
        run_sync(self.work_dir, client=self.fake.client())
        cache_dir = os.path.join(self.work_dir, "cache")
        annual = pq.read_table(
            os.path.join(cache_dir, "gold_annual.parquet"))
        rows = annual.to_pylist()
        rows[0]["net_sales"] = 999.0
        write_parquet(cache_dir, "gold/annual.parquet",
                      pa.Table.from_pylist(rows, schema=annual.schema))
        with open(os.path.join(cache_dir, "gold_summary.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"snapshot_date": "2026-11-21",
                       "generated_at": GEN}, f)
        extra = dict(self.fake.rows("gold_annual")[0])
        extra["internal_id"] = 99
        cols = list(extra)
        self.fake.conn.execute(
            f'INSERT INTO "gold_annual" '
            f'({", ".join(chr(34) + c + chr(34) for c in cols)}) '
            f'VALUES ({", ".join("?" for _ in cols)})',
            [extra[c] for c in cols])
        self.fake.conn.commit()
        report = run_sync(self.work_dir, client=self.fake.client())
        self.assertEqual(report["status"], "partial")
        self.assertFalse(report["complete"])
        self.assertIn("gold_annual", report["count_mismatches"])
        meta = {r["key"]: r["value"]
                for r in self.fake.rows("serving_meta")}
        self.assertEqual(meta["snapshot_date"], "2026-11-20")
        with open(os.path.join(self.work_dir, "sync_state.json"),
                  encoding="utf-8") as f:
            state = json.load(f)
        self.assertEqual(state["applied_snapshot_date"], "2026-11-20")

    def test_update_and_delete_propagate(self):
        run_sync(self.work_dir, client=self.fake.client())
        cache_dir = os.path.join(self.work_dir, "cache")
        annual = pq.read_table(
            os.path.join(cache_dir, "gold_annual.parquet")).to_pylist()
        annual[0]["net_sales"] = 999.0
        write_parquet(cache_dir, "gold/annual.parquet",
                      pa.Table.from_pylist(annual))
        events = pq.read_table(
            os.path.join(cache_dir, "master_company_events.parquet"))
        write_parquet(cache_dir, "master/company_events.parquet",
                      events.slice(0, 1))
        report = run_sync(self.work_dir, client=self.fake.client())
        self.assertEqual(report["status"], "complete")
        self.assertEqual(report["applied_ops"], 2)
        row = [r for r in self.fake.rows("gold_annual")
               if r["source_doc_id"] == "S1"][0]
        self.assertEqual(row["net_sales"], 999.0)
        self.assertEqual(len(self.fake.rows("events")), 1)

    def test_transient_401_is_retried_without_double_count(self):
        # 2026-11-22 の 401 間欠発生の再現: 最初の呼び出しだけ 401
        # で失敗し、再試行で成功する。予算台帳は成功分の rows_written
        # だけを累計する（二重計上なし）。
        written = []

        class FlakyFakeD1(FakeD1):
            def __init__(self):
                super().__init__()
                self.failed_once = False

            def call(self, method, path, body=None):
                if not self.failed_once and method == "POST":
                    self.failed_once = True
                    return UNAUTH_401
                status, resp = super().call(method, path, body)
                if method == "POST":
                    written.append(
                        resp["result"][0]["meta"]["rows_written"])
                return status, resp

        flaky = FlakyFakeD1()
        client = D1Client(flaky.call, "acct", "dbid",
                          retry_base_delay_s=0)
        report = run_sync(self.work_dir, client=client)
        self.assertEqual(report["status"], "complete")
        self.assertEqual(report.get("count_mismatches", {}), {})
        with open(os.path.join(self.work_dir, "sync_state.json"),
                  encoding="utf-8") as f:
            state = json.load(f)
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        self.assertEqual(state["days"][today], sum(written))


class FakeResponse(io.BytesIO):
    def __init__(self, body, headers):
        super().__init__(body)
        self.headers = headers

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class DownloadInputsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        buf = io.BytesIO()
        pq.write_table(pa.table({"a": [1, 2]}), buf)
        self.parquet = buf.getvalue()
        self.dest = os.path.join(self.tmp.name, "master_companies.parquet")
        for target, value in (
                ("pipeline.serving_sync.INPUT_FILES",
                 ("master/companies.parquet",)),
                ("pipeline.serving_sync.time.sleep", lambda s: None)):
            patcher = mock.patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def download(self, responses):
        with mock.patch("pipeline.serving_sync.urllib.request.urlopen",
                        side_effect=responses) as urlopen:
            download_inputs(self.tmp.name)
        return urlopen.call_count

    def test_short_read_retries_and_only_complete_file_is_kept(self):
        truncated = self.parquet[:len(self.parquet) // 2]
        calls = self.download([
            FakeResponse(truncated,
                         {"Content-Length": str(len(self.parquet))}),
            FakeResponse(self.parquet,
                         {"Content-Length": str(len(self.parquet))}),
        ])
        self.assertEqual(calls, 2)
        with open(self.dest, "rb") as f:
            self.assertEqual(f.read(), self.parquet)

    def test_bad_parquet_magic_retries_without_content_length(self):
        calls = self.download([
            FakeResponse(b"PAR1" + b"x" * 100, {}),
            FakeResponse(self.parquet, {}),
        ])
        self.assertEqual(calls, 2)
        with open(self.dest, "rb") as f:
            self.assertEqual(f.read(), self.parquet)

    def test_exhausted_retries_keep_previous_file(self):
        with open(self.dest, "wb") as f:
            f.write(self.parquet)
        truncated = self.parquet[:10]
        responses = [
            FakeResponse(truncated,
                         {"Content-Length": str(len(self.parquet))})
            for _ in range(3)]
        with self.assertRaises(OSError):
            self.download(responses)
        with open(self.dest, "rb") as f:
            self.assertEqual(f.read(), self.parquet)


class CloudflareCallTest(unittest.TestCase):
    """環境変数トークンによる直接 API 経路 (Actions 用)。"""

    def test_sends_bearer_token_and_parses_response(self):
        seen = {}

        class Resp:
            status = 200

            def read(self):
                return b'{"success": true, "result": []}'

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def opener(req, timeout=None):
            seen["url"] = req.full_url
            seen["method"] = req.get_method()
            seen["auth"] = req.get_header("Authorization")
            seen["body"] = json.loads(req.data)
            return Resp()

        call = cloudflare_call("tok", opener=opener)
        status, resp = call("POST", "/accounts/a/d1/database/d/query",
                            {"sql": "SELECT 1"})
        self.assertEqual(status, 200)
        self.assertTrue(resp["success"])
        self.assertEqual(
            seen["url"],
            "https://api.cloudflare.com/client/v4"
            "/accounts/a/d1/database/d/query")
        self.assertEqual(seen["auth"], "Bearer tok")
        self.assertEqual(seen["body"], {"sql": "SELECT 1"})

    def test_http_error_returns_status_and_body(self):
        import io as _io
        import urllib.error

        def opener(req, timeout=None):
            raise urllib.error.HTTPError(
                req.full_url, 429, "Too Many Requests", {},
                _io.BytesIO(b'{"success": false, "errors": []}'))

        call = cloudflare_call("tok", opener=opener)
        status, resp = call("POST", "/x", {"sql": "SELECT 1"})
        self.assertEqual(status, 429)
        self.assertFalse(resp["success"])


class StatePersistenceTest(SyncEndToEndTest):
    """状態ファイル (mirror + sync_state) の引き継ぎと再開。

    Actions では actions/cache がこの2ファイルを次回へ運ぶ。
    ここでは写しで往復を模し、再開が noop になることを見る。
    """

    def test_state_files_roundtrip_resumes_noop(self):
        import shutil
        report = run_sync(self.work_dir, client=self.fake.client())
        self.assertEqual(report["status"], "complete")
        restored = os.path.join(self.work_dir, "restored")
        os.makedirs(os.path.join(restored, "cache"))
        conn = sqlite3.connect(os.path.join(self.work_dir,
                                            "mirror.sqlite"))
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.close()
        for name in ("mirror.sqlite", "sync_state.json"):
            shutil.copyfile(os.path.join(self.work_dir, name),
                            os.path.join(restored, name))
        for name in os.listdir(os.path.join(self.work_dir, "cache")):
            shutil.copyfile(os.path.join(self.work_dir, "cache", name),
                            os.path.join(restored, "cache", name))
        report = run_sync(restored, client=self.fake.client())
        # 引き継いだミラーで差分がほぼ無く、再構築にならない
        self.assertIn(report["status"], ("noop", "complete"))
        self.assertEqual(report.get("count_mismatches", {}), {})
        self.assertLess(report["planned_ops"], 5)


class DailyLimitPartialTest(SyncEndToEndTest):
    """無料枠上限で partial 正常終了し、状態が残ること。"""

    def test_limit_during_apply_returns_partial(self):
        calls = {"n": 0}
        orig = self.fake.call

        def limited(method, path, body=None):
            if method == "POST" and body and \
                    body["sql"].startswith("INSERT"):
                calls["n"] += 1
                if calls["n"] > 2:
                    return 400, {"success": False, "result": None,
                                 "errors": [{"code": 7500, "message":
                                             "Your account has exceeded "
                                             "D1's free tier daily row "
                                             "write limit"}],
                                 "messages": []}
            return orig(method, path, body)

        report = run_sync(self.work_dir,
                          client=D1Client(limited, "acct", "dbid",
                                          retry_base_delay_s=0))
        self.assertEqual(report["status"], "partial")
        self.assertFalse(report["complete"])
        self.assertEqual(report["stop_reason"], "d1_daily_write_limit")
        self.assertTrue(os.path.exists(
            os.path.join(self.work_dir, "sync_state.json")))
        self.assertTrue(os.path.exists(
            os.path.join(self.work_dir, "mirror.sqlite")))
        # 上限が解ければ続きから完了できる
        report = run_sync(self.work_dir, client=self.fake.client())
        self.assertEqual(report["status"], "complete")


class RebuildAfterStateLossTest(SyncEndToEndTest):
    """状態を失っても INSERT OR REPLACE で再構築できること。"""

    def test_rebuild_after_mirror_and_state_loss(self):
        report = run_sync(self.work_dir, client=self.fake.client())
        self.assertEqual(report["status"], "complete")
        conn = sqlite3.connect(os.path.join(self.work_dir,
                                            "mirror.sqlite"))
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.close()
        for name in ("mirror.sqlite", "sync_state.json"):
            os.remove(os.path.join(self.work_dir, name))
        for suffix in ("-wal", "-shm"):
            path = os.path.join(self.work_dir, "mirror.sqlite" + suffix)
            if os.path.exists(path):
                os.remove(path)
        report = run_sync(self.work_dir, client=self.fake.client())
        self.assertEqual(report["status"], "complete")
        self.assertEqual(report.get("count_mismatches", {}), {})


class DiagTest(unittest.TestCase):
    """失敗が機械可読に残り、秘密が混ざらないこと。HF へは書かない。"""

    def test_write_diag_redacts_secret(self):
        with tempfile.TemporaryDirectory() as work, mock.patch.dict(
                os.environ, {"CLOUDFLARE_API_TOKEN": "secret-value",
                             "GITHUB_RUN_ID": "123"}):
            record = write_diag(
                work, "run_sync",
                RuntimeError("auth failed for secret-value"))
            self.assertEqual(record["stage"], "run_sync")
            self.assertNotIn("secret-value", record["error_message"])
            self.assertNotIn("diag_path", record)
            with open(os.path.join(work, "diag.json"),
                      encoding="utf-8") as f:
                self.assertEqual(json.load(f)["github_run_id"], "123")

    def test_main_failure_writes_diag_and_returns_1(self):
        with tempfile.TemporaryDirectory() as work, mock.patch(
                "pipeline.serving_sync.run_sync",
                side_effect=D1Error("D1 query failed: status=403")), \
                mock.patch.dict(os.environ,
                                {"CLOUDFLARE_API_TOKEN": "x"}):
            code = main(["sync", "--work-dir", work,
                         "--account-id", "a", "--database-id", "d"])
            self.assertEqual(code, 1)
            with open(os.path.join(work, "diag.json"),
                      encoding="utf-8") as f:
                record = json.load(f)
            self.assertEqual(record["stage"], "run_sync")
            self.assertIn("403", record["error_message"])

    def test_write_diag_local_failure_does_not_raise(self):
        with tempfile.TemporaryDirectory() as work, mock.patch.dict(
                os.environ, {"HF_TOKEN": "secret-value"}):
            blocker = os.path.join(work, "blocker")
            with open(blocker, "w", encoding="utf-8") as f:
                f.write("x")
            record = write_diag(os.path.join(blocker, "sub"), "run_sync",
                                RuntimeError("orig"))
            self.assertEqual(record["error_message"], "orig")
            self.assertIn("diag_write_error", record)
            self.assertNotIn("secret-value", record["diag_write_error"])


class Diag2Test(unittest.TestCase):
    """診断がローカルと Issue 経路へ残ること。"""

    def test_progress_embedded_in_local_diag(self):
        with tempfile.TemporaryDirectory() as work, mock.patch.dict(
                os.environ, {"HF_TOKEN": "secret-value"}):
            write_progress(work, "d1_schema", planned_ops=3)
            record = write_diag(work, "run_sync", RuntimeError("boom"))
            self.assertNotIn("diag_path", record)
            self.assertEqual(record["progress"]["stage"], "d1_schema")
            with open(os.path.join(work, "diag.json"),
                      encoding="utf-8") as f:
                local = json.load(f)
            self.assertNotIn("secret-value", json.dumps(local))
            self.assertEqual(local["progress"]["planned_ops"], 3)

    def test_client_setup_failure_writes_diag(self):
        with tempfile.TemporaryDirectory() as work, mock.patch.dict(
                os.environ, {"CLOUDFLARE_API_TOKEN": ""}):
            code = main(["sync", "--work-dir", work])
            self.assertEqual(code, 1)
            with open(os.path.join(work, "diag.json"),
                      encoding="utf-8") as f:
                record = json.load(f)
            self.assertEqual(record["stage"], "client_setup")
            self.assertEqual(record["progress"]["stage"], "client_setup")

    def test_workflow_reports_failure_to_issue(self):
        path = os.path.join(os.path.dirname(__file__), "..", ".github",
                            "workflows", "serving_sync.yml")
        with open(path, encoding="utf-8") as f:
            workflow = f.read()
        self.assertIn("issues: write", workflow)
        self.assertIn("if: failure()", workflow)
        self.assertIn("gh issue comment 21", workflow)
        self.assertIn("progress.json", workflow)
        self.assertIn("actions/cache/restore", workflow)
        self.assertIn("actions/cache/save", workflow)
        self.assertNotIn("--hf-state", workflow)


class Issue104FixTest(SyncEndToEndTest):
    def _append_new_companies(self, new_ids):
        cache_dir = os.path.join(self.work_dir, "cache")
        path = os.path.join(cache_dir, "master_companies.parquet")
        table = pq.read_table(path)
        rows = table.to_pylist()
        template = dict(rows[0])
        for cid in new_ids:
            rows.append(dict(template, internal_id=cid))
        write_parquet(cache_dir, "master/companies.parquet",
                      pa.Table.from_pylist(rows, schema=table.schema))
        state_path = os.path.join(self.work_dir, "sync_state.json")
        with open(state_path, encoding="utf-8") as f:
            state = json.load(f)
        state["days"] = {}
        with open(state_path, "w", encoding="utf-8") as f:
            json.dump(state, f)

    def _mirror_company_ids(self):
        conn = sqlite3.connect(os.path.join(self.work_dir, "mirror.sqlite"))
        try:
            return [r[0] for r in conn.execute(
                'SELECT internal_id FROM "companies" ORDER BY internal_id')]
        finally:
            conn.close()

    def test_insert_batch_constraint_retries_per_row(self):
        run_sync(self.work_dir, client=self.fake.client())
        self._append_new_companies([4, 5])
        orig_call = self.fake.call
        insert_calls = []

        def failing_call(method, path, body=None):
            sql = (body or {}).get("sql", "")
            if method == "POST" and 'INSERT OR REPLACE INTO "companies"' in sql:
                insert_calls.append(sql)
                if len(insert_calls) == 1:
                    return 400, {"success": False, "errors": [
                        {"code": 7500,
                         "message": "UNIQUE constraint failed: companies.internal_id"}]}
            return orig_call(method, path, body)

        report = run_sync(
            self.work_dir,
            client=D1Client(failing_call, "acct", "dbid", retry_base_delay_s=0))
        self.assertEqual(len(insert_calls), 3)
        self.assertEqual(report["status"], "complete")
        self.assertTrue(report["complete"])
        self.assertEqual(
            sorted(r["internal_id"] for r in self.fake.rows("companies")),
            [1, 2, 3, 4, 5])
        self.assertEqual(self._mirror_company_ids(), [1, 2, 3, 4, 5])

    def test_per_row_retry_propagates_daily_limit_without_mirror_drift(self):
        run_sync(self.work_dir, client=self.fake.client())
        self._append_new_companies([4, 5])
        orig_call = self.fake.call
        insert_calls = []

        def failing_call(method, path, body=None):
            sql = (body or {}).get("sql", "")
            if method == "POST" and 'INSERT OR REPLACE INTO "companies"' in sql:
                insert_calls.append(sql)
                if len(insert_calls) == 1:
                    return 400, {"success": False, "errors": [
                        {"code": 7500,
                         "message": "UNIQUE constraint failed: companies.internal_id"}]}
                if len(insert_calls) == 3:
                    return 400, {"success": False, "errors": [
                        {"code": 7500,
                         "message": "free tier daily row write limit exceeded"}]}
            return orig_call(method, path, body)

        report = run_sync(
            self.work_dir,
            client=D1Client(failing_call, "acct", "dbid", retry_base_delay_s=0))
        self.assertEqual(report["status"], "partial")
        self.assertFalse(report["complete"])
        self.assertEqual(report["stop_reason"], "d1_daily_write_limit")
        self.assertEqual(
            sorted(r["internal_id"] for r in self.fake.rows("companies")),
            [1, 2, 3, 4])
        self.assertEqual(self._mirror_company_ids(), [1, 2, 3, 4])

    def test_per_row_retry_propagates_other_d1_error_without_mirror_drift(self):
        run_sync(self.work_dir, client=self.fake.client())
        self._append_new_companies([4, 5])
        orig_call = self.fake.call
        insert_calls = []

        def failing_call(method, path, body=None):
            sql = (body or {}).get("sql", "")
            if method == "POST" and 'INSERT OR REPLACE INTO "companies"' in sql:
                insert_calls.append(sql)
                if len(insert_calls) == 1:
                    return 400, {"success": False, "errors": [
                        {"code": 7500,
                         "message": "UNIQUE constraint failed: companies.internal_id"}]}
                if len(insert_calls) == 3:
                    return 400, {"success": False, "errors": [
                        {"code": 7500,
                         "message": "SQLITE_TOOBIG: string or blob too big"}]}
            return orig_call(method, path, body)

        with self.assertRaises(D1Error):
            run_sync(
                self.work_dir,
                client=D1Client(failing_call, "acct", "dbid", retry_base_delay_s=0))
        self.assertNotIn(5, self._mirror_company_ids())

