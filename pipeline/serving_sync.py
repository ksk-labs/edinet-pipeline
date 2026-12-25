"""提供層 (Cloudflare D1) への同期 (P2-T6、仕様 #15 §9)。

v2 データセット (Yoshi-Dai/financial-lakehouse-v2) の現行ファイル
(Gold と会社マスタ) を目標状態とし、Cloudflare D1 との差分を、
無料枠の書き込み上限 (100,000 行/日) に対する予算の範囲で適用する。

方式 (設計の正本は Issue #21 の設計書 §4):

- 目標状態は入力 parquet から決定的に構築する。Gold 系テーブルは
  parquet のスキーマから列と型を導出し、会社マスタの現行ビュー
  (companies) は edinet_codes / identifier_history / securities
  から導出する (導出規則は build_company_rows と各 derive 関数の
  docstring が正本)。
- ローカルの SQLite ファイル (ミラー) が「D1 へ適用済みの状態」を
  保持する。差分は主キーと行ハッシュで取り、適用できた分だけを
  ミラーへも反映するため、途中で止まっても再開は差分の続きから
  始まる (冪等)。
- 適用は D1 REST の query エンドポイントへ SQL を送る。複数行
  INSERT は SQL 文の上限 (100 KB) の範囲で束ねる。各応答の
  meta.rows_written の実測値を UTC 日単位で状態ファイルへ累計し、
  1日の予算 (既定 90,000 行) を超える分は翌日へ回す。
- 目標スナップショットは全量適用が終わるまで固定する。毎回最新を
  取り直すと、日々変わる行の UPDATE が予算を食い続け、後段の
  テーブルへ届かない (2026-12-24 実測: 26日で計画が約1万しか
  減らず後段5表が0行)。固定中は入力を再取得せず、完了したら
  固定を解いて次回に最新を取る。適用順は全表の INSERT を先に、
  次に UPDATE、最後に DELETE とし、未投入の表が残らないように
  する。
- D1 への呼び出しは、応答を受けた 401・429・5xx に対して最大3回
  まで指数バックオフ付きで再試行する（2026-11-22 に 401 の間欠
  発生を実測したため。恒常的な失敗は回数を使い切って失敗する）。
- 資格情報は、環境変数 CLOUDFLARE_API_TOKEN があればそれで
  Cloudflare API を直接呼ぶ (GitHub Actions 用)。無ければ従来どおり
  Cloudflare コネクタのヘルパー (cf_api.py) を import して使う
  (Muse VM 用)。アカウント ID とデータベース UUID は引数で
  受け、コードには書かない。HTTP 層は差し替え可能で、単体テスト
  は Cloudflare へ接続しない。
- --hf-state 指定時は、同期状態 (mirror.sqlite と sync_state.json)
  を v2 データセットの serving/state/ へ保存し、開始時に復元する。
  Actions の実行環境は毎回消えるため、状態の置き場所は他の工程と
  同じ HF v2 にする (actions/cache は未使用期間で消え、状態の正本に
  ならない)。入力 cache/ は再取得可能なので保存しない。固定中の
  入力が手元に無ければ最新を取り直して固定し直す既存の挙動に任せる。
  状態を失った場合も、INSERT は OR REPLACE で冪等なため、予算の
  範囲で全量を再適用して再構築できる (目標から消えた行の削除は
  再構築では拾えず、行数不一致として complete にならない)。

使い方:
  python -m pipeline.serving_sync sync --work-dir DIR \
      --account-id ID --database-id UUID [--daily-budget 90000] \
      [--cf-api-path PATH] [--dry-run]
"""
import argparse
import gzip
import hashlib
import importlib.util
import io
import json
import math
import os
import shutil
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timezone

import pyarrow as pa
import pyarrow.parquet as pq

HF_BASE = ("https://huggingface.co/datasets/"
           "Yoshi-Dai/financial-lakehouse-v2/resolve/main")
INPUT_FILES = (
    "gold/annual.parquet",
    "gold/quarterly.parquet",
    "gold/dividends.parquet",
    "gold/summary.json",
    "master/companies.parquet",
    "master/securities.parquet",
    "master/edinet_codes.parquet",
    "master/identifier_history.parquet",
    "master/company_events.parquet",
    "master/company_relationships.parquet",
)
SQL_BYTE_LIMIT = 100_000
DEFAULT_DAILY_BUDGET = 90_000
# D1 呼び出しの再試行（2026-11-23 追加。2026-11-22 の 401 間欠発生への対応）。
# 2026-11-22、401 は1日に2回、多数の成功クエリのあとに発生し、直前の
# verify ではトークン active が確認されていた。応答を受け取ってからの
# 401 は実行前に拒否されたもので、再送は同じ SQL を送り直すだけの安全
# な操作である。観測: 3回の実行で2回の発生、各実行は数千回の呼び出し
# を含むため、1呼び出しあたりの失敗確率は 10^-3 程度以下。独立なら
# 3回連続の失敗確率は 10^-9 程度で、試行回数3回（再試行2回）で孤立した
# 間欠失敗は拾える。恒常的な失敗は回数を使い切って失敗するため隠れない。
MAX_QUERY_ATTEMPTS = 3
QUERY_RETRY_BASE_DELAY_SECONDS = 2.0
NAME_KIND = "company_name"
DEFAULT_CF_API_PATH = ("~/workspace/custom-connectors/"
                       "custom.cloudflare/bin/cf_api.py")

GOLD_PRIMARY_KEYS = {
    "gold_annual": ("internal_id", "period_start", "period_end"),
    "gold_quarterly": ("internal_id", "period_start", "period_end", "doc_type"),
    "gold_dividends": ("internal_id", "period_start", "period_end",
                       "securities_code", "term_kind"),
}
TABLE_ORDER = (
    "companies", "securities", "gold_annual", "gold_annual_latest",
    "gold_quarterly", "gold_dividends", "relationships", "events",
)


def sqlite_type(field_type):
    """parquet (pyarrow) の型を SQLite の型へ対応させる。"""
    if pa.types.is_boolean(field_type):
        return "INTEGER"
    if pa.types.is_integer(field_type):
        return "INTEGER"
    if pa.types.is_floating(field_type):
        return "REAL"
    if pa.types.is_string(field_type) or pa.types.is_large_string(field_type):
        return "TEXT"
    if pa.types.is_date(field_type) or pa.types.is_timestamp(field_type):
        return "TEXT"
    raise ValueError(f"unsupported parquet type: {field_type}")


def normalize_value(value):
    """parquet の値を SQLite へ載せられる形へそろえる。

    真偽値は 0/1、NaN と無限大は欠損 (NULL) として扱う。Gold の
    double 列は欠損を NaN で持つ場合があり、そのままでは行ハッシュ
    と SQL リテラルが安定しないため、ここで一律に NULL へ寄せる。
    """
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return value


def row_hash(row, columns):
    payload = json.dumps([row.get(c) for c in columns],
                         ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def sql_literal(value):
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    return "'" + str(value).replace("'", "''") + "'"


def _column_defs(spec, extra_columns=()):
    pk = spec["primary_key"]
    single_int_pk = (len(pk) == 1
                     and dict(spec["columns"])[pk[0]] == "INTEGER")
    parts = []
    for name, col_type in list(spec["columns"]) + list(extra_columns):
        if single_int_pk and name == pk[0]:
            parts.append(f'"{name}" INTEGER PRIMARY KEY')
        else:
            parts.append(f'"{name}" {col_type}')
    if not single_int_pk:
        pk_sql = ", ".join(f'"{c}"' for c in pk)
        parts.append(f"PRIMARY KEY ({pk_sql})")
    return ", ".join(parts)


def create_table_sql(spec):
    return (f'CREATE TABLE IF NOT EXISTS "{spec["name"]}" '
            f'({_column_defs(spec)})')


def create_index_sqls(spec):
    return [
        f'CREATE INDEX IF NOT EXISTS "{index_name}" '
        f'ON "{spec["name"]}" ({", ".join(chr(34) + c + chr(34) for c in cols)})'
        for index_name, cols in spec["indexes"]
    ]


def _pk_where(spec, values):
    parts = []
    for col in spec["primary_key"]:
        value = values[col]
        if value is None:
            parts.append(f'"{col}" IS NULL')
        else:
            parts.append(f'"{col}" = {sql_literal(value)}')
    return " AND ".join(parts)


def insert_sql(spec, rows):
    cols = [c for c, _ in spec["columns"]]
    col_sql = ", ".join(f'"{c}"' for c in cols)
    values = ", ".join(
        "(" + ", ".join(sql_literal(row.get(c)) for c in cols) + ")"
        for row in rows)
    # OR REPLACE: 状態 (ミラー) を失って再構築するとき、既に D1 に
    # ある行への再適用で主キー衝突にならず冪等に上書きできる。
    return (f'INSERT OR REPLACE INTO "{spec["name"]}" '
            f'({col_sql}) VALUES {values}')


def update_sql(spec, row):
    pk = set(spec["primary_key"])
    sets = ", ".join(
        f'"{c}" = {sql_literal(row.get(c))}'
        for c, _ in spec["columns"] if c not in pk)
    return f'UPDATE "{spec["name"]}" SET {sets} WHERE {_pk_where(spec, row)}'


def delete_sql(spec, key_values):
    return f'DELETE FROM "{spec["name"]}" WHERE {_pk_where(spec, key_values)}'


def batched_insert_sqls(spec, rows, byte_limit=SQL_BYTE_LIMIT):
    """INSERT 文を byte_limit (UTF-8 バイト数) の範囲で束ねる。"""
    cols = [c for c, _ in spec["columns"]]
    col_sql = ", ".join(f'"{c}"' for c in cols)
    prefix = f'INSERT OR REPLACE INTO "{spec["name"]}" ({col_sql}) VALUES '
    prefix_len = len(prefix.encode("utf-8"))
    batch = []
    batch_len = prefix_len
    for row in rows:
        fragment = "(" + ", ".join(
            sql_literal(row.get(c)) for c in cols) + ")"
        # 単一行だけで上限を超える場合は、D1 へ送っても必ず失敗し
        # その行を含むテーブル以降が毎回同じ場所で止まり続けるため、
        # 明示的に止める (N-3)。
        if prefix_len + len(fragment.encode("utf-8")) > byte_limit:
            raise ValueError(
                f"single row exceeds SQL byte limit "
                f"({byte_limit} bytes) for table {spec['name']}: "
                f"row is {prefix_len + len(fragment.encode('utf-8'))} "
                f"bytes")
        # 行どうしの区切り ", " は2バイト（カンマ＋空白）。
        frag_len = len(fragment.encode("utf-8")) + (2 if batch else 0)
        if batch and batch_len + frag_len > byte_limit:
            yield prefix + ", ".join(batch), len(batch)
            batch = []
            batch_len = prefix_len
            frag_len = len(fragment.encode("utf-8"))
        batch.append(fragment)
        batch_len += frag_len
    if batch:
        yield prefix + ", ".join(batch), len(batch)


def derive_current_edinet_code(code_rows):
    """会社の現行 EDINET コードを決める。

    最新スナップショットに残るコードのうち last_seen_date が最新の
    もの。同点の場合は、コードリスト由来の接続 (jcn_strong /
    jcn_corroborated 等) を v1 索引由来 (initial_v1) より優先し、
    それでも同点ならコードの辞書順で最小のものにする (決定的規則。
    実データでは5社が同点になり、この規則で一意に決まる)。
    """
    best = {}
    for row in code_rows:
        if not row["in_latest_snapshot"]:
            continue
        iid = row["internal_id"]
        rank = (row["last_seen_date"],
                0 if row["assignment_basis"] == "initial_v1" else 1)
        current = best.get(iid)
        if (current is None or rank > current[0]
                or (rank == current[0] and row["edinet_code"] < current[1])):
            best[iid] = (rank, row["edinet_code"])
    return {iid: code for iid, (_, code) in best.items()}


def derive_current_name(history_rows):
    """会社の現行名を決める。

    identifier_history の kind = company_name (実データの実値) の
    行から、last_observed_date が最新、同点なら observation_count
    が最大のもの。それでも同点なら値の辞書順で最小のものにする
    (実データでは未解決の同点は0件)。
    """
    best = {}
    for row in history_rows:
        if row["kind"] != NAME_KIND:
            continue
        iid = row["internal_id"]
        rank = (row["last_observed_date"], row["observation_count"])
        current = best.get(iid)
        if (current is None or rank > current[0]
                or (rank == current[0] and row["value"] < current[1])):
            best[iid] = (rank, row["value"])
    return {iid: value for iid, (_, value) in best.items()}


def build_company_rows(companies, codes, names, security_rows):
    """会社マスタの現行ビュー (companies テーブル) を構築する。"""
    primary = {}
    for row in security_rows:
        if row["is_primary"]:
            primary[row["internal_id"]] = row
    rows = []
    for company in companies:
        iid = company["internal_id"]
        main = primary.get(iid)
        rows.append({
            "internal_id": iid,
            "edinet_code": codes.get(iid),
            "name": names.get(iid),
            "status": company["status"],
            "primary_securities_code":
                main["securities_code"] if main else None,
            "security_kind": main["security_kind"] if main else None,
        })
    return rows


def derive_latest_annual(annual_rows):
    """会社ごとの最新 annual 行 (period_end 最大) を抜く。

    period_end が同点の場合は period_start が大きい方を最新とする
    (実データでは21社に同点があり、より後に始まった期間を直近の
    期間として扱う決定的規則)。
    """
    best = {}
    for row in annual_rows:
        iid = row["internal_id"]
        rank = (row["period_end"], row["period_start"])
        if iid not in best or rank > best[iid][0]:
            best[iid] = (rank, row)
    return [best[iid][1] for iid in sorted(best)]


def _read_parquet(cache_dir, rel):
    path = os.path.join(cache_dir, rel.replace("/", "_"))
    table = pq.read_table(path)
    columns = [field.name for field in table.schema]
    rows = [{c: normalize_value(row[c]) for c in columns}
            for row in table.to_pylist()]
    return table.schema, rows


def _parquet_spec(name, cache_dir, rel, primary_key, indexes, write_factor):
    schema, rows = _read_parquet(cache_dir, rel)
    columns = [(field.name, sqlite_type(field.type)) for field in schema]
    return {"name": name, "columns": columns,
            "primary_key": list(primary_key), "indexes": indexes,
            "rows": rows, "write_factor": write_factor}


def build_target(cache_dir):
    """入力ファイルから D1 の目標状態 (テーブル仕様と行) を作る。"""
    with open(os.path.join(cache_dir, "gold_summary.json"),
              encoding="utf-8") as f:
        summary = json.load(f)
    _, companies = _read_parquet(cache_dir, "master/companies.parquet")
    _, security_rows = _read_parquet(cache_dir, "master/securities.parquet")
    _, code_rows = _read_parquet(cache_dir, "master/edinet_codes.parquet")
    _, history_rows = _read_parquet(cache_dir,
                                    "master/identifier_history.parquet")
    codes = derive_current_edinet_code(code_rows)
    names = derive_current_name(history_rows)
    company_rows = build_company_rows(companies, codes, names, security_rows)

    specs = {}
    specs["companies"] = {
        "name": "companies",
        "columns": [("internal_id", "INTEGER"), ("edinet_code", "TEXT"),
                    ("name", "TEXT"), ("status", "TEXT"),
                    ("primary_securities_code", "TEXT"),
                    ("security_kind", "TEXT")],
        "primary_key": ["internal_id"],
        "indexes": [("idx_companies_edinet_code", ["edinet_code"])],
        "rows": company_rows, "write_factor": 2,
    }
    specs["securities"] = {
        "name": "securities",
        "columns": [("internal_id", "INTEGER"), ("securities_code", "TEXT"),
                    ("security_kind", "TEXT"), ("is_primary", "INTEGER")],
        "primary_key": ["internal_id", "securities_code"],
        "indexes": [("idx_securities_code", ["securities_code"])],
        "rows": [{"internal_id": r["internal_id"],
                  "securities_code": r["securities_code"],
                  "security_kind": r["security_kind"],
                  "is_primary": 1 if r["is_primary"] else 0}
                 for r in security_rows],
        "write_factor": 3,
    }
    for table, rel in (("gold_annual", "gold/annual.parquet"),
                       ("gold_quarterly", "gold/quarterly.parquet"),
                       ("gold_dividends", "gold/dividends.parquet")):
        specs[table] = _parquet_spec(table, cache_dir, rel,
                                     GOLD_PRIMARY_KEYS[table], [], 2)
    latest = {"name": "gold_annual_latest",
              "columns": specs["gold_annual"]["columns"],
              "primary_key": specs["gold_annual"]["primary_key"],
              "indexes": [],
              "rows": derive_latest_annual(specs["gold_annual"]["rows"]),
              "write_factor": 2}
    specs["gold_annual_latest"] = latest
    specs["events"] = _parquet_spec(
        "events", cache_dir, "master/company_events.parquet", ("event_id",),
        [("idx_events_company", ["internal_id", "disclosed_at"]),
         ("idx_events_related", ["related_internal_id"])], 4)
    specs["relationships"] = _parquet_spec(
        "relationships", cache_dir, "master/company_relationships.parquet",
        ("parent_edinet_code", "subsidiary_edinet_code", "relation_kind"),
        [("idx_relationships_parent", ["parent_internal_id"]),
         ("idx_relationships_subsidiary", ["subsidiary_internal_id"])], 4)
    meta = {"snapshot_date": summary["snapshot_date"],
            "gold_generated_at": summary["generated_at"]}
    return specs, meta


def compute_diff(mirror_hashes, spec):
    """ミラー (適用済み) と目標の差分を INSERT / UPDATE / DELETE に分ける。"""
    columns = [c for c, _ in spec["columns"]]
    target = {}
    for row in spec["rows"]:
        key = tuple(row.get(c) for c in spec["primary_key"])
        target[key] = row
    inserts, updates = [], []
    for key, row in target.items():
        if key not in mirror_hashes:
            inserts.append(row)
        elif mirror_hashes[key] != row_hash(row, columns):
            updates.append(row)
    deletes = [key for key in mirror_hashes if key not in target]
    return inserts, updates, deletes


class BudgetLedger:
    """UTC 日単位の書き込み実績 (rows_written) を状態ファイルに持つ。"""

    def __init__(self, path, daily_budget):
        self.path = path
        self.daily_budget = daily_budget
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                self.state = json.load(f)
        else:
            self.state = {"days": {}, "applied_snapshot_date": None}

    def _today(self):
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def used_today(self):
        return self.state["days"].get(self._today(), 0)

    def remaining(self):
        return self.daily_budget - self.used_today()

    def add(self, rows_written):
        today = self._today()
        self.state["days"][today] = self.state["days"].get(today, 0) \
            + rows_written
        self.save()

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.state, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)


def _is_retryable_query_status(status):
    """D1 呼び出しの失敗のうち、再試行してよい HTTP ステータスか。

    401 は通常は恒常的な認証失敗だが、この経路では 2026-11-22 に
    間欠発生が実測されているため再試行対象にする。429 と 5xx は
    一過性の混雑・障害の定番で再試行する。400 系のその他（SQLITE_TOOBIG
    を含む検証エラー、403、404）は再送しても同じ結果になるため対象外。
    ネットワーク例外（URLError 等）は応答を受け取れていないため、適用
    済みかどうかの判定がつかず再送しない（従来どおり即失敗）。
    """
    return status == 401 or status == 429 or 500 <= status <= 599


class D1Error(RuntimeError):
    pass


class D1Client:
    """D1 REST の query エンドポイントへの薄いラッパ。

    call は cf_api.call と同じ署名 (method, path, body) ->
    (status, dict) の関数で、テストでは差し替える。呼び出しは
    _call_with_retry を通し、応答を受けた 401・429・5xx に限り
    最大 MAX_QUERY_ATTEMPTS 回まで指数バックオフ付きで再試行する
    （2026-11-22 の 401 間欠発生への対応）。
    """

    def __init__(self, call, account_id, database_id,
                 max_attempts=MAX_QUERY_ATTEMPTS,
                 retry_base_delay_s=QUERY_RETRY_BASE_DELAY_SECONDS):
        self._call = call
        self._base = f"/accounts/{account_id}/d1/database/{database_id}"
        self._max_attempts = max_attempts
        self._retry_base_delay_s = retry_base_delay_s

    def _call_with_retry(self, method, path, body=None):
        """transport 呼び出しを、再試行対象の失敗に限り繰り返す。

        成功した応答を返す。失敗した応答は、再試行対象で試行回数が
        残っていれば指数バックオフ（初回 2秒、次に 4秒）で待って送り直し、
        対象外か回数を使い切ったら最後の応答をそのまま返す。呼び出し側は
        従来どおり D1Error を raise する。失敗した呼び出しに rows_written
        は無いため、予算台帳への二重計上は起きない。
        """
        for attempt in range(1, self._max_attempts + 1):
            status, resp = self._call(method, path, body)
            if status == 200 and resp.get("success"):
                return status, resp
            if (_is_retryable_query_status(status)
                    and attempt < self._max_attempts):
                time.sleep(self._retry_base_delay_s * (2 ** (attempt - 1)))
                continue
            return status, resp

    def query(self, sql):
        status, resp = self._call_with_retry(
            "POST", self._base + "/query", {"sql": sql})
        if status != 200 or not resp.get("success"):
            raise D1Error(f"D1 query failed: status={status} resp={resp}")
        result = resp["result"][0]
        rows = result.get("results") or []
        rows_written = (result.get("meta") or {}).get("rows_written") or 0
        return rows, rows_written

    def database_info(self):
        status, resp = self._call_with_retry("GET", self._base)
        if status != 200 or not resp.get("success"):
            raise D1Error(f"D1 database info failed: status={status}")
        return resp["result"]


CLOUDFLARE_API_BASE = "https://api.cloudflare.com/client/v4"
HF_STATE_REPO = "Yoshi-Dai/financial-lakehouse-v2"
HF_STATE_PREFIX = "serving/state"
HF_DIAG_PREFIX = "serving/diag"


def cloudflare_call(token, opener=urllib.request.urlopen):
    """環境変数のトークンで Cloudflare API を直接呼ぶ call を返す。

    cf_api.call と同じ署名 (method, path, body) -> (status, dict)。
    HTTP エラー応答も例外にせず status と本文を返し、再試行の判定は
    D1Client 側に任せる。
    """
    def call(method, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(
            CLOUDFLARE_API_BASE + path, data=data, method=method,
            headers={"Authorization": f"Bearer {token}",
                     "Content-Type": "application/json"})
        try:
            with opener(req, timeout=120) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                return exc.code, json.loads(raw)
            except ValueError:
                return exc.code, {"success": False,
                                  "errors": [{"message": raw[:200].decode(
                                      "utf-8", "replace")}]}
    return call


def _hf_api():
    from huggingface_hub import HfApi
    return HfApi(token=os.environ.get("HF_TOKEN"))


def restore_state(work_dir, api=None):
    """HF v2 の serving/state/ から同期状態を復元する。

    ローカルにミラーがある場合は上書きしない。HF 側に状態が無い
    (初回) 場合は何もせず、空の状態から始める。
    """
    if os.path.exists(os.path.join(work_dir, "mirror.sqlite")):
        return False
    from huggingface_hub import hf_hub_download
    from huggingface_hub.utils import EntryNotFoundError
    os.makedirs(work_dir, exist_ok=True)
    try:
        gz = hf_hub_download(HF_STATE_REPO,
                             f"{HF_STATE_PREFIX}/mirror.sqlite.gz",
                             repo_type="dataset",
                             token=os.environ.get("HF_TOKEN"))
        state = hf_hub_download(HF_STATE_REPO,
                                f"{HF_STATE_PREFIX}/sync_state.json",
                                repo_type="dataset",
                                token=os.environ.get("HF_TOKEN"))
    except EntryNotFoundError:
        return False
    with gzip.open(gz, "rb") as src, open(
            os.path.join(work_dir, "mirror.sqlite"), "wb") as dst:
        shutil.copyfileobj(src, dst)
    shutil.copyfile(state, os.path.join(work_dir, "sync_state.json"))
    return True


def save_state(work_dir, api=None):
    """同期状態を HF v2 の serving/state/ へ保存する。

    ミラーは gzip して送る (実測 41MB -> 15MB。*.gz は v2 の
    .gitattributes で LFS 対象)。途中失敗時も呼ぶことで、適用済み
    分から再開できる。
    """
    mirror = os.path.join(work_dir, "mirror.sqlite")
    if not os.path.exists(mirror):
        return False
    conn = sqlite3.connect(mirror)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    gz_path = mirror + ".gz"
    with open(mirror, "rb") as src, gzip.open(gz_path, "wb") as dst:
        shutil.copyfileobj(src, dst)
    api = api or _hf_api()
    for local, name in ((gz_path, "mirror.sqlite.gz"),
                        (os.path.join(work_dir, "sync_state.json"),
                         "sync_state.json")):
        if os.path.exists(local):
            api.upload_file(path_or_fileobj=local,
                            path_in_repo=f"{HF_STATE_PREFIX}/{name}",
                            repo_id=HF_STATE_REPO, repo_type="dataset",
                            commit_message="serving sync state")
    return True

def _redact(text):
    """診断記録へ出す文字列から秘密の値を伏せる。"""
    for name in ("CLOUDFLARE_API_TOKEN", "HF_TOKEN"):
        secret = os.environ.get(name)
        if secret:
            text = text.replace(secret, "<redacted>")
    return text


def _diag_record(stage, exc):
    """失敗を機械可読な記録にする。秘密の値は伏せる。"""
    return {
        "status": "failed",
        "stage": stage,
        "error_type": type(exc).__name__,
        "error_message": _redact(str(exc))[:2000],
        "failed_at": datetime.now(timezone.utc).isoformat(),
        "github_run_id": os.environ.get("GITHUB_RUN_ID"),
    }


def write_progress(work_dir, stage, **extra):
    """到達段階を work_dir/progress.json へ残す (失敗時の切り分け用)。

    診断の HF アップロードと同じ経路に依存しないよう、まずローカル
    ファイルへ書き、ワークフローの失敗ステップが Issue へ投稿する。
    """
    record = {"stage": stage,
              "at": datetime.now(timezone.utc).isoformat(),
              "github_run_id": os.environ.get("GITHUB_RUN_ID")}
    record.update(extra)
    try:
        os.makedirs(work_dir, exist_ok=True)
        with open(os.path.join(work_dir, "progress.json"), "w",
                  encoding="utf-8") as f:
            json.dump(record, f, ensure_ascii=False, indent=1)
    except OSError:
        pass
    return record


def read_progress(work_dir):
    try:
        with open(os.path.join(work_dir, "progress.json"),
                  encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def write_diag(work_dir, stage, exc, upload=False, api=None):
    """失敗記録を work_dir/diag.json へ書き、指定時は HF へも送る。

    Actions のジョブログと artifact は取得できない経路があるため、
    失敗の型・メッセージ・段階を HF v2 serving/diag/ と標準出力
    (tee 先の result.json) の両方へ残し、次回に原因を切り分け
    られるようにする。診断自体の失敗で元の例外を隠さないよう、
    ここでは例外を外へ出さず記録へ残す。
    """
    record = _diag_record(stage, exc)
    record["progress"] = read_progress(work_dir)
    if upload:
        stamp = record["failed_at"].replace(":", "").replace("-", "")
        name = f"{stamp}-{record['github_run_id'] or 'local'}.json"
        record["diag_path"] = f"{HF_DIAG_PREFIX}/{name}"
    local = None
    try:
        os.makedirs(work_dir, exist_ok=True)
        local = os.path.join(work_dir, "diag.json")
        with open(local, "w", encoding="utf-8") as f:
            json.dump(record, f, ensure_ascii=False, indent=1)
    except Exception as diag_exc:  # 診断の失敗で元例外を隠さない
        local = None
        record["diag_write_error"] = _redact(
            f"{type(diag_exc).__name__}: {diag_exc}")[:500]
    if upload:
        name = record["diag_path"].rsplit("/", 1)[1]
        try:
            api = api or _hf_api()
            api.upload_file(
                path_or_fileobj=local or io.BytesIO(json.dumps(
                    record, ensure_ascii=False, indent=1).encode()),
                path_in_repo=f"{HF_DIAG_PREFIX}/{name}",
                repo_id=HF_STATE_REPO, repo_type="dataset",
                commit_message="serving sync diag")
        except Exception as diag_exc:  # 診断の失敗で元例外を隠さない
            # アップロード自体の失敗もローカル記録へ残す。HF 経路が
            # 原因そのものの場合、ここが唯一の手がかりになる。
            record.pop("diag_path", None)
            record["diag_upload_error"] = _redact(
                f"{type(diag_exc).__name__}: {diag_exc}")[:500]
            if local:
                try:
                    with open(local, "w", encoding="utf-8") as f:
                        json.dump(record, f, ensure_ascii=False, indent=1)
                except OSError:
                    pass
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        try:
            with open(summary, "a", encoding="utf-8") as f:
                f.write("```json\n" + json.dumps(
                    record, ensure_ascii=False, indent=1) + "\n```\n")
        except OSError:
            pass
    return record


def load_cf_module(cf_api_path=None):
    path = os.path.expanduser(
        cf_api_path or os.environ.get("CF_API_PATH") or DEFAULT_CF_API_PATH)
    spec = importlib.util.spec_from_file_location("cf_api", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _verify_download(path, rel, expected_length):
    size = os.path.getsize(path)
    if expected_length is not None and size != int(expected_length):
        raise OSError(
            f"{rel}: downloaded {size} bytes, "
            f"Content-Length is {expected_length}")
    if rel.endswith(".parquet"):
        with open(path, "rb") as f:
            f.seek(-4, os.SEEK_END)
            if f.read() != b"PAR1":
                raise OSError(f"{rel}: parquet footer magic missing")


def download_inputs(cache_dir):
    os.makedirs(cache_dir, exist_ok=True)
    for rel in INPUT_FILES:
        dest = os.path.join(cache_dir, rel.replace("/", "_"))
        url = f"{HF_BASE}/{rel}"
        last_error = None
        for attempt in range(3):
            try:
                with urllib.request.urlopen(url, timeout=300) as resp:
                    expected_length = resp.headers.get("Content-Length")
                    with open(dest + ".tmp", "wb") as f:
                        shutil.copyfileobj(resp, f)
                # copyfileobj は接続切断による短い読み取りを例外に
                # しないため、確定前に完全性を確認する。
                _verify_download(dest + ".tmp", rel, expected_length)
                os.replace(dest + ".tmp", dest)
                break
            except OSError as exc:
                last_error = exc
                time.sleep(2 ** attempt)
        else:
            raise last_error


META_SPEC = {
    "name": "serving_meta",
    "columns": [("key", "TEXT"), ("value", "TEXT")],
    "primary_key": ["key"],
    "indexes": [],
    "rows": [],
    "write_factor": 2,
}


def _mirror_connect(path):
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _mirror_ensure_table(conn, spec):
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (spec["name"],)).fetchone()
    if not exists:
        defs = _column_defs(spec, extra_columns=[("_row_hash", "TEXT")])
        conn.execute(f'CREATE TABLE "{spec["name"]}" ({defs})')
        return
    existing = {r[1] for r in conn.execute(
        f'PRAGMA table_info("{spec["name"]}")')}
    for name, col_type in spec["columns"]:
        if name not in existing:
            conn.execute(
                f'ALTER TABLE "{spec["name"]}" ADD COLUMN '
                f'"{name}" {col_type}')
    if "_row_hash" not in existing:
        conn.execute(
            f'ALTER TABLE "{spec["name"]}" ADD COLUMN "_row_hash" TEXT')


def _mirror_hashes(conn, spec):
    pk = spec["primary_key"]
    cols = ", ".join(f'"{c}"' for c in pk)
    hashes = {}
    for row in conn.execute(
            f'SELECT {cols}, "_row_hash" FROM "{spec["name"]}"'):
        hashes[tuple(row[:-1])] = row[-1]
    return hashes


def _mirror_upsert(conn, spec, row):
    # 先に当該主キーの既存行を削除してから挿入する。SQLite の複合
    # 主キーは NULL を含む行の一意性を強制しないため、INSERT OR
    # REPLACE だけでは NULL キーの行が置換されずに旧行が残る
    # (M-1)。削除の条件は _mirror_delete と同じ NULL 安全な形。
    key = tuple(row.get(c) for c in spec["primary_key"])
    _mirror_delete(conn, spec, key)
    columns = [c for c, _ in spec["columns"]]
    values = [row.get(c) for c in columns]
    values.append(row_hash(row, columns))
    col_sql = ", ".join(f'"{c}"' for c in columns) + ', "_row_hash"'
    marks = ", ".join("?" for _ in values)
    conn.execute(
        f'INSERT OR REPLACE INTO "{spec["name"]}" ({col_sql}) '
        f'VALUES ({marks})', values)


def _mirror_delete(conn, spec, key):
    where = " AND ".join(
        f'"{c}" IS NULL' if v is None else f'"{c}" = ?'
        for c, v in zip(spec["primary_key"], key))
    params = [v for v in key if v is not None]
    conn.execute(f'DELETE FROM "{spec["name"]}" WHERE {where}', params)


def _d1_ensure_schema(client, ledger, specs):
    for spec in specs:
        _, written = client.query(create_table_sql(spec))
        ledger.add(written)
        for sql in create_index_sqls(spec):
            _, written = client.query(sql)
            ledger.add(written)
        rows, _ = client.query(f'PRAGMA table_info("{spec["name"]}")')
        existing = {r["name"] for r in rows}
        if not existing:
            continue
        for name, col_type in spec["columns"]:
            if name not in existing:
                _, written = client.query(
                    f'ALTER TABLE "{spec["name"]}" ADD COLUMN '
                    f'"{name}" {col_type}')
                ledger.add(written)


def _apply_table(client, ledger, conn, spec, diff):
    """1テーブル分の差分を予算の範囲で適用する。

    戻り値は (適用した演算数, 予算切れで止まったか)。
    """
    inserts, updates, deletes = diff
    applied = 0
    factor = spec["write_factor"]
    for key in deletes:
        if factor > ledger.remaining():
            return applied, True
        key_row = dict(zip(spec["primary_key"], key))
        _, written = client.query(delete_sql(spec, key_row))
        ledger.add(written)
        _mirror_delete(conn, spec, key)
        applied += 1
    for row in updates:
        if factor > ledger.remaining():
            return applied, True
        _, written = client.query(update_sql(spec, row))
        ledger.add(written)
        _mirror_upsert(conn, spec, row)
        applied += 1
    # 主キーに NULL を含む行は OR REPLACE でも一意性が効かず、
    # 再構築時に重複する。NULL 安全な削除を先に行ってから入れる。
    pending = []
    for row in inserts:
        if any(row.get(c) is None for c in spec["primary_key"]):
            if factor > ledger.remaining():
                return applied, True
            _, written = client.query(delete_sql(spec, row))
            ledger.add(written)
            _, written = client.query(insert_sql(spec, [row]))
            ledger.add(written)
            _mirror_upsert(conn, spec, row)
            applied += 1
        else:
            pending.append(row)
    while pending:
        capacity = ledger.remaining() // factor
        if capacity <= 0:
            return applied, True
        sql, count = next(iter(batched_insert_sqls(spec, pending)))
        taken = pending[:count]
        if count > capacity:
            taken = pending[:capacity]
            sql = insert_sql(spec, taken)
        _, written = client.query(sql)
        ledger.add(written)
        for row in taken:
            _mirror_upsert(conn, spec, row)
        applied += len(taken)
        pending = pending[len(taken):]
    return applied, False


def _upsert_meta(client, ledger, conn, values):
    for key, value in values.items():
        row = {"key": key, "value": value}
        sql = (f'INSERT OR REPLACE INTO "serving_meta" ("key", "value") '
               f'VALUES ({sql_literal(key)}, {sql_literal(value)})')
        _, written = client.query(sql)
        ledger.add(written)
        _mirror_upsert(conn, META_SPEC, row)
    conn.commit()


def run_sync(work_dir, client=None, daily_budget=DEFAULT_DAILY_BUDGET,
             dry_run=False, progress=None):
    """同期を1回実行し、結果の要約 (dict) を返す。"""
    progress = progress or (lambda stage, **kw: None)
    progress("download_inputs")
    cache_dir = os.path.join(work_dir, "cache")
    ledger = BudgetLedger(os.path.join(work_dir, "sync_state.json"),
                          daily_budget)
    pinned = ledger.state.get("pinned_snapshot_date")
    summary_path = os.path.join(cache_dir, "gold_summary.json")
    cached = None
    if os.path.exists(summary_path):
        with open(summary_path, encoding="utf-8") as f:
            cached = json.load(f).get("snapshot_date")
    # 固定中の目標が手元にある間は再取得しない。手元に無い場合
    # (キャッシュの一部消失を含む) は最新を取り直して固定し直す
    # しかない。
    cache_complete = all(
        os.path.exists(os.path.join(cache_dir, rel.replace("/", "_")))
        for rel in INPUT_FILES)
    if pinned is None or cached != pinned or not cache_complete:
        if not dry_run or cached is None or not cache_complete:
            download_inputs(cache_dir)
    progress("build_target")
    specs, meta = build_target(cache_dir)
    if not dry_run and ledger.state.get("applied_snapshot_date") \
            != meta["snapshot_date"] and pinned != meta["snapshot_date"]:
        ledger.state["pinned_snapshot_date"] = meta["snapshot_date"]
        ledger.save()
    progress("mirror", snapshot_date=meta["snapshot_date"])
    conn = _mirror_connect(os.path.join(work_dir, "mirror.sqlite"))
    all_specs = [META_SPEC] + [specs[name] for name in TABLE_ORDER]
    for spec in all_specs:
        _mirror_ensure_table(conn, spec)
    conn.commit()

    diffs = {}
    total_ops = 0
    for name in TABLE_ORDER:
        diff = compute_diff(_mirror_hashes(conn, specs[name]), specs[name])
        diffs[name] = diff
        total_ops += sum(len(part) for part in diff)
    report = {
        "snapshot_date": meta["snapshot_date"],
        "gold_generated_at": meta["gold_generated_at"],
        "planned_ops": total_ops,
        "applied_ops": 0,
        "rows_written_today": ledger.used_today(),
        "complete": False,
        "dry_run": dry_run,
        "pinned_snapshot_date": ledger.state.get("pinned_snapshot_date"),
    }
    if total_ops == 0 and \
            ledger.state.get("applied_snapshot_date") == meta["snapshot_date"]:
        report["complete"] = True
        report["status"] = "noop"
        if not dry_run and "pinned_snapshot_date" in ledger.state:
            ledger.state.pop("pinned_snapshot_date")
            ledger.save()
            report["pinned_snapshot_date"] = None
        return report
    if dry_run:
        report["estimated_rows_written"] = sum(
            sum(len(part) for part in diffs[name])
            * specs[name]["write_factor"] for name in TABLE_ORDER)
        report["status"] = "planned"
        return report

    progress("d1_schema", planned_ops=total_ops)
    _d1_ensure_schema(client, ledger, all_specs)
    progress("d1_apply", planned_ops=total_ops)
    stopped = False
    # 全表の INSERT → UPDATE → DELETE の順。表ごとに最後までやると
    # 前段の UPDATE で予算が尽き、後段の表が空のまま残る。
    for kind in range(3):
        for name in TABLE_ORDER:
            diff = tuple(part if i == kind else []
                         for i, part in enumerate(diffs[name]))
            applied, stopped = _apply_table(
                client, ledger, conn, specs[name], diff)
            report["applied_ops"] += applied
            conn.commit()
            if stopped:
                break
        if stopped:
            break
    counts = {}
    mismatches = {}
    for name in TABLE_ORDER:
        rows, _ = client.query(
            f'SELECT COUNT(*) AS n FROM "{name}"')
        counts[name] = rows[0]["n"]
        mirror_count = conn.execute(
            f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
        if counts[name] != mirror_count:
            mismatches[name] = {"d1": counts[name], "mirror": mirror_count}
    # 版情報は全量適用が済んだ場合のみ進める。行数に不一致がある
    # 状態は全量適用が実測で確認できていないため complete にしない
    # (S-1)。synced_at と table_counts の記録は残す。
    complete = (not stopped and report["applied_ops"] == total_ops
                and not mismatches)
    meta_values = {
        "synced_at": datetime.now(timezone.utc).isoformat(),
        "table_counts": json.dumps(counts, ensure_ascii=False),
    }
    if complete:
        meta_values["snapshot_date"] = meta["snapshot_date"]
        meta_values["gold_generated_at"] = meta["gold_generated_at"]
        ledger.state["applied_snapshot_date"] = meta["snapshot_date"]
        ledger.state.pop("pinned_snapshot_date", None)
        ledger.save()
    _upsert_meta(client, ledger, conn, meta_values)
    info = client.database_info()
    report.update({
        "status": "complete" if complete else "partial",
        "complete": complete,
        "rows_written_today": ledger.used_today(),
        "table_counts": counts,
        "count_mismatches": mismatches,
        "d1_file_size": info.get("file_size"),
    })
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(prog="pipeline.serving_sync")
    sub = parser.add_subparsers(dest="command", required=True)
    sync_parser = sub.add_parser("sync")
    sync_parser.add_argument("--work-dir", required=True)
    sync_parser.add_argument("--account-id")
    sync_parser.add_argument("--database-id")
    sync_parser.add_argument("--daily-budget", type=int,
                             default=DEFAULT_DAILY_BUDGET)
    sync_parser.add_argument("--cf-api-path")
    sync_parser.add_argument("--hf-state", action="store_true",
                             help="同期状態を HF v2 へ保存・復元する")
    sync_parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    write_progress(args.work_dir, "client_setup")
    stage = "client_setup"
    try:
        return _main_sync(args)
    except Exception as exc:
        record = write_diag(args.work_dir, stage, exc,
                            upload=args.hf_state)
        print(json.dumps(record, ensure_ascii=False, indent=1))
        return 1


def _main_sync(args):
    client = None
    if not args.dry_run:
        if not args.account_id or not args.database_id:
            raise ValueError(
                "sync には --account-id と --database-id が必要")
        token = os.environ.get("CLOUDFLARE_API_TOKEN")
        if token and not args.cf_api_path:
            call = cloudflare_call(token)
        else:
            call = load_cf_module(args.cf_api_path).call
        client = D1Client(call, args.account_id, args.database_id)
    stage = "restore_state"
    try:
        if args.hf_state:
            write_progress(args.work_dir, "restore_state")
            restore_state(args.work_dir)
        stage = "run_sync"
        write_progress(args.work_dir, "run_sync")
        run_failed = False
        try:
            report = run_sync(
                args.work_dir, client=client,
                daily_budget=args.daily_budget, dry_run=args.dry_run,
                progress=lambda st, **kw: write_progress(
                    args.work_dir, st, **kw))
        except BaseException:
            run_failed = True
            raise
        finally:
            if args.hf_state and not args.dry_run:
                # 状態保存の失敗が元の例外を隠さないよう分ける。
                # 保存できなければ次回は空から再構築になるが、
                # 原因は diag へ残る。単独の保存失敗も失敗として
                # 外へ出し、成功扱いにしない。
                try:
                    write_progress(args.work_dir, "save_state")
                    save_state(args.work_dir)
                except Exception as save_exc:
                    if run_failed:
                        write_diag(args.work_dir, "save_state", save_exc,
                                   upload=args.hf_state)
                    else:
                        stage = "save_state"
                        raise
    except Exception as exc:
        record = write_diag(args.work_dir, stage, exc,
                            upload=args.hf_state)
        print(json.dumps(record, ensure_ascii=False, indent=1))
        return 1
    write_progress(args.work_dir, "done",
                   status=report.get("status"))
    print(json.dumps(report, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
