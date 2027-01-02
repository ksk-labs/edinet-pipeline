"""バックフィルの全数照合 (S2-T2)。

母数は固定リビジョンの v1 索引で xbrl_flag=true かつ提出日が対象期間に
入る書類。変換側は v2 データセットの silver/month=YYYY-MM/ にある
目録 (ledger.jsonl) と結合 (silver.parquet)。

照合項目:
1. 母数のうちジョブになった書類 (raw_zip_path あり) がすべて、
   その月の目録で最新状態 ok になっている (漏れがない)。
2. 目録で ok の書類がすべて母数に含まれる (余分がない)。
3. 書類ごとの行数が、目録の記録と結合 parquet の実数で一致する。
4. failed のまま残る書類は error_kind ごとに集計して列挙する
   (未説明の差分として扱い、ゼロでなければ終了コード 1)。
5. raw_zip_path が空でジョブにならなかった書類は別枠で数え、
   doc_type などの内訳を示す (索引側の事情として説明対象)。
6. S2-T6 (Issue #26) の補完取得の照合: 5 の書類はすべて、次の
   どれかに分類されなければならない (classify_missing)。
   - recovered: 取得目録が ok で、解析目録が ok で、結合 parquet の
     行数が解析目録の記録と一致する (Silver に追加済み)。
   - unobtainable: 取得目録の最新行が failed で、error_kind が
     EdinetError (EDINET 側の恒常的な取得不能) かつ error に理由が
     記録されているものだけ。一時的な失敗 (upload_unconfirmed、
     429/5xx の再試行枯渇、OSError 等) と理由の無い failed は
     終端にせず unexplained に倒す。
   - quarantined: 取得できたが解析で隔離された (解析目録の最新行が
     quarantined。Silver には入っていないため未説明として扱う)。
   - unexplained: 上のどれでもない (未説明。終了コード 1)。
7. 結合 parquet のスキーマ (列と型)、doc_id の妥当性、月をまたぐ
   重複を検査する。silver 目録に無い parquet の書類は、対応する
   解析目録 (parse/month=YYYY-MM/ledger.jsonl) が ok で行数が
   一致する場合だけ「解析目録由来の追加」として説明済みにし、
   説明できない書類は unexplained_extra_parquet_docs として失敗にする。

母数が空 (対象期間・索引の誤り) の場合は照合完了とみなさず失敗にする。
目録の壊れた行・不正な行、parquet のスキーマ不一致も失敗にする。
結果は JSON で標準出力に出す。status は "pass" / "fail"、
failures は失敗した照合項目と件数の辞書 (すべて 0 なら合格)。
終了コードは失敗が無ければ 0、あれば 1。

v2 は公開データセットなので、取得はトークンなしの HTTPS で行う。
--cache-dir に既存ファイルがあれば再利用し、--refresh で再取得する。
取得は一時ファイル経由で原子的に置き換えるため、中断した部分ファイルを
キャッシュとして残さない。v2 の既定リビジョンは main (可変) だが、
--v2-revision でコミットを固定できる。
"""
import argparse
import datetime
import json
import os
import sys
import urllib.request
from collections import Counter

import pyarrow.parquet as pq

V2_BASE = "https://huggingface.co/datasets/Yoshi-Dai/financial-lakehouse-v2/resolve/main"
DEFAULT_V2_REVISION = "main"
DOWNLOAD_TIMEOUT_SEC = 60

UNOBTAINABLE_ERROR_KIND = "EdinetError"

# pipeline.batch.SILVER_SCHEMA と同じ列と型 (verification 単体で動くように
# ここでは pipeline パッケージを import しない)。
SILVER_SCHEMA = {
    "doc_id": "string",
    "element": "string",
    "value": "double",
    "unit": "string",
    "context_start": "string",
    "context_end": "string",
    "dimension": "string",
    "submit_at": "string",
    "is_correction": "bool",
    "parent_doc_id": "string",
    "superseded_by": "string",
    "point_in_time": "string",
}


def _download(url, dest, refresh=False, timeout=DOWNLOAD_TIMEOUT_SEC):
    """URL を dest へ取得する。既存ファイルがあれば refresh 時だけ上書き。

    一時ファイルへ書いてから os.replace する。途中で失敗しても
    既存のキャッシュと部分ファイルを壊さない。戻り値は取得したら True、
    キャッシュ再利用なら False。
    """
    if os.path.exists(dest) and not refresh:
        return False
    parent = os.path.dirname(dest)
    if parent:
        os.makedirs(parent, exist_ok=True)
    req = urllib.request.Request(
        url, headers={"User-Agent": "reconcile-backfill"})
    tmp = f"{dest}.tmp.{os.getpid()}"
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r, \
                open(tmp, "wb") as f:
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
        os.replace(tmp, dest)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    return True


def _v2_url(path, revision=None):
    if revision and revision != DEFAULT_V2_REVISION:
        base = V2_BASE.rsplit("/", 1)[0] + "/" + revision
    else:
        base = V2_BASE
    return f"{base}/{path}"


def _valid_count(value):
    """目録の rows が 0 以上の整数か (bool は不可)。"""
    return isinstance(value, int) and not isinstance(value, bool) \
        and value >= 0


def _is_unobtainable(acquired):
    """取得目録の failed 行が終端の「取得不能」に当たるかを判定する。

    終端にできるのは、EDINET 側の恒常的な取得不能を示す
    EdinetError で、理由 (error) が記録されている場合だけである。
    upload_unconfirmed (EDINET からは取得できており再実行で回復
    する)、_RetryableHttpError (429/5xx の再試行枯渇)、OSError 等の
    一時的な失敗と、理由が空の failed は終端にしない。
    """
    if acquired is None or acquired.get("status") != "failed":
        return False
    if acquired.get("error_kind") != UNOBTAINABLE_ERROR_KIND:
        return False
    error = acquired.get("error")
    return isinstance(error, str) and bool(error.strip())


def classify_missing(no_zip, parse_latest, acq_latest, doc_rows):
    """未収穫だった書類を recovered / unobtainable / quarantined /
    unexplained に分類する (照合項目 6)。

    no_zip: 索引行のリスト (doc_id と submit_at を持つ)。
    parse_latest: doc_id -> 解析目録の最新行。
    acq_latest: doc_id -> 取得目録の最新行 (kind=zip のもの)。
    doc_rows: doc_id -> 結合 parquet での実行数 (無い書類は欠落)。
    """
    recovered = []
    unobtainable = []
    quarantined = []
    unexplained = []
    for r in no_zip:
        doc_id = r["doc_id"]
        month = (r["submit_at"] or "")[:7]
        parsed = parse_latest.get(doc_id)
        acquired = acq_latest.get(doc_id)
        parsed_rows = parsed.get("rows") if isinstance(parsed, dict) else None
        if (parsed is not None and parsed.get("status") == "ok"
                and acquired is not None
                and acquired.get("status") == "ok"
                and _valid_count(parsed_rows)
                and doc_id in doc_rows
                and doc_rows.get(doc_id) == parsed_rows):
            recovered.append(doc_id)
        elif parsed is not None and parsed.get("status") == "quarantined":
            quarantined.append({"doc_id": doc_id, "month": month,
                                "reason": parsed.get("reason")})
        elif _is_unobtainable(acquired):
            unobtainable.append({"doc_id": doc_id, "month": month,
                                 "error_kind": acquired.get("error_kind"),
                                 "error": acquired.get("error")})
        else:
            unexplained.append(doc_id)
    return {"recovered": sorted(recovered),
            "unobtainable": sorted(unobtainable,
                                   key=lambda x: x["doc_id"]),
            "quarantined": sorted(quarantined,
                                  key=lambda x: x["doc_id"]),
            "unexplained": sorted(unexplained)}


def _read_latest_jsonl(path, key_of, require_key=False):
    """JSONL の最新行をキーごとの辞書で返す。

    戻り値: (latest, malformed_lines, invalid_entries)。
    ファイルが無ければ空。壊れた行・辞書でない行は黙って落とさず数える。
    """
    latest = {}
    malformed = 0
    invalid = 0
    if not os.path.exists(path):
        return latest, malformed, invalid
    with open(path, encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            try:
                e = json.loads(line)
            except ValueError:
                malformed += 1
                continue
            if not isinstance(e, dict):
                invalid += 1
                continue
            key = key_of(e)
            if not key:
                if require_key:
                    invalid += 1
                continue
            latest[key] = e
    return latest, malformed, invalid


def _load_latest_jsonl(path, key_of):
    """JSONL の最新行をキーごとの辞書で返す。ファイルが無ければ空。"""
    latest, _, _ = _read_latest_jsonl(path, key_of)
    return latest


def _sorted_counter(counter):
    return {k: counter[k]
            for k in sorted(counter, key=lambda x: (x is None, str(x)))}


def _silver_schema_errors(parquet_path):
    schema = pq.ParquetFile(parquet_path).schema_arrow
    actual = {field.name: str(field.type) for field in schema}
    missing = [c for c in SILVER_SCHEMA if c not in actual]
    unexpected = [c for c in schema.names if c not in SILVER_SCHEMA]
    type_mismatch = [
        {"column": c, "expected": SILVER_SCHEMA[c], "actual": actual[c]}
        for c in SILVER_SCHEMA
        if c in actual and actual[c] != SILVER_SCHEMA[c]
    ]
    if not (missing or unexpected or type_mismatch):
        return None
    return {"missing_columns": missing,
            "unexpected_columns": unexpected,
            "type_mismatch": type_mismatch}


def _is_iso_date(value):
    try:
        datetime.date.fromisoformat(value)
        return len(value) == 10
    except (TypeError, ValueError):
        return False


def main(argv=None):
    ap = argparse.ArgumentParser(description="バックフィルの全数照合")
    ap.add_argument("--index", required=True, help="固定リビジョンの v1 索引 parquet")
    ap.add_argument("--since", default="2021-11-01", help="対象の開始日 YYYY-MM-DD")
    ap.add_argument("--until", default=None,
                    help="対象の終了日 YYYY-MM-DD (省略時は上限なし)")
    ap.add_argument("--cache-dir", required=True, help="v2 の月次ファイルの置き場所")
    ap.add_argument("--refresh", action="store_true",
                    help="キャッシュを無視して v2 から取得し直す")
    ap.add_argument("--v2-revision", default=None,
                    help="v2 のリビジョン (既定 main。コミット固定を推奨)")
    args = ap.parse_args(argv)

    if not _is_iso_date(args.since):
        ap.error("--since は YYYY-MM-DD 形式で指定してください")
    if args.until is not None and not _is_iso_date(args.until):
        ap.error("--until は YYYY-MM-DD 形式で指定してください")
    if args.until is not None and args.since > args.until:
        ap.error("--since は --until 以前の日付にしてください")
    revision = args.v2_revision or DEFAULT_V2_REVISION

    table = pq.read_table(args.index, columns=[
        "doc_id", "submit_at", "xbrl_flag", "raw_zip_path", "doc_type"])
    rows = table.to_pylist()
    population = [r for r in rows
                  if r["xbrl_flag"] and (r["submit_at"] or "")[:10] >= args.since
                  and (args.until is None
                       or (r["submit_at"] or "")[:10] <= args.until)]
    population_doc_ids = [r.get("doc_id") for r in population]
    invalid_population_rows = [
        {"index": i, "reason": "missing doc_id"}
        for i, r in enumerate(population)
        if not r.get("doc_id")
    ]
    doc_id_counts = Counter(
        d for d in population_doc_ids if isinstance(d, str) and d)
    duplicate_population_doc_ids = sorted(
        d for d, n in doc_id_counts.items() if n > 1)
    empty_population = len(population) == 0
    no_zip = [r for r in population
              if r.get("doc_id") and not r.get("raw_zip_path")]
    jobs = {}
    for r in population:
        doc_id = r.get("doc_id")
        if r.get("raw_zip_path") and doc_id:
            jobs[doc_id] = (r["submit_at"] or "")[:7]
    job_months = set(jobs.values())
    months = sorted(job_months)
    print(f"population={len(population)} jobs={len(jobs)} "
          f"no_zip={len(no_zip)} months={len(months)}", file=sys.stderr)

    os.makedirs(args.cache_dir, exist_ok=True)

    def download(url_path, dest_name):
        return _download(_v2_url(url_path, revision),
                         os.path.join(args.cache_dir, dest_name),
                         refresh=args.refresh)

    ok_docs = {}       # doc_id -> (month, rows)
    failed_docs = {}   # doc_id -> (month, error_kind)
    row_mismatch = []
    missing_month_files = []
    schema_mismatches = []
    parquet_read_errors = []
    malformed_ledger_lines = []
    invalid_ledger_entries = []
    invalid_parquet_doc_ids = []
    duplicate_ledger_doc_ids = []
    duplicate_parquet_doc_ids = []
    ledger_month_mismatch = []
    parquet_docs_with_non_ok_ledger = []
    total_rows_parquet = 0
    doc_rows = {}      # doc_id -> 結合 parquet での実行数 (全月)
    ledger_month_by_doc = {}
    parquet_month_by_doc = {}
    malformed_ledger_doc_ids = set()
    parquet_extra_docs = {}  # doc_id -> (month, count)
    aux_cache = {}
    aux_missing = []

    for month in months:
        ledger_path = os.path.join(args.cache_dir, f"{month}-ledger.jsonl")
        parquet_path = os.path.join(args.cache_dir, f"{month}-silver.parquet")
        try:
            download(f"silver/month={month}/ledger.jsonl",
                     f"{month}-ledger.jsonl")
            download(f"silver/month={month}/silver.parquet",
                     f"{month}-silver.parquet")
        except Exception as e:  # 月の成果物が無い場合は差分として記録する
            missing_month_files.append({"month": month, "error": str(e)})
            continue

        latest, malformed, invalid = _read_latest_jsonl(
            ledger_path, lambda e: e.get("doc_id"), require_key=True)
        if malformed:
            malformed_ledger_lines.append({
                "file": f"silver/month={month}/ledger.jsonl",
                "count": malformed})
        if invalid:
            invalid_ledger_entries.append({
                "file": f"silver/month={month}/ledger.jsonl",
                "reason": "invalid_ledger_entry", "count": invalid})

        schema_errors = _silver_schema_errors(parquet_path)
        if schema_errors:
            schema_mismatches.append(dict(schema_errors, month=month))
        counts = Counter()
        try:
            doc_ids = pq.read_table(
                parquet_path, columns=["doc_id"]).column(
                    "doc_id").to_pylist()
        except Exception as e:
            parquet_read_errors.append({"month": month, "error": str(e)})
            doc_ids = None
        if doc_ids is not None:
            invalid_ids = sum(
                1 for d in doc_ids if not isinstance(d, str) or not d)
            if invalid_ids:
                invalid_parquet_doc_ids.append(
                    {"month": month, "rows": invalid_ids})
            counts = Counter(
                d for d in doc_ids if isinstance(d, str) and d)
            total_rows_parquet += len(doc_ids)
            for doc_id, n in counts.items():
                doc_rows[doc_id] = doc_rows.get(doc_id, 0) + n

        for doc_id, n in counts.items():
            prev = parquet_month_by_doc.get(doc_id)
            if prev is not None and prev != month:
                duplicate_parquet_doc_ids.append({
                    "doc_id": doc_id, "months": sorted([prev, month])})
            else:
                parquet_month_by_doc[doc_id] = month
            if doc_id not in latest:
                parquet_extra_docs[doc_id] = (month, n)

        for doc_id, e in latest.items():
            prev = ledger_month_by_doc.get(doc_id)
            if prev is not None and prev != month:
                duplicate_ledger_doc_ids.append({
                    "doc_id": doc_id, "months": sorted([prev, month])})
            else:
                ledger_month_by_doc[doc_id] = month
            if doc_id in jobs and jobs[doc_id] != month:
                ledger_month_mismatch.append({
                    "doc_id": doc_id, "ledger_month": month,
                    "index_month": jobs[doc_id]})
            status = e.get("status")
            if status == "ok":
                row_count = e.get("rows")
                if not _valid_count(row_count):
                    malformed_ledger_doc_ids.add(doc_id)
                    invalid_ledger_entries.append({
                        "month": month, "doc_id": doc_id,
                        "reason": "invalid_rows", "rows": row_count})
                    continue
                ok_docs[doc_id] = (month, row_count)
                if counts.get(doc_id) != row_count:
                    row_mismatch.append({
                        "doc_id": doc_id, "month": month,
                        "ledger_rows": row_count,
                        "parquet_rows": counts.get(doc_id)})
            elif status == "failed":
                failed_docs[doc_id] = (month, e.get("error_kind"))
                if doc_id in counts:
                    parquet_docs_with_non_ok_ledger.append({
                        "doc_id": doc_id, "month": month,
                        "status": status, "parquet_rows": counts[doc_id]})
            else:
                malformed_ledger_doc_ids.add(doc_id)
                invalid_ledger_entries.append({
                    "month": month, "doc_id": doc_id,
                    "reason": "unknown_status", "status": status})
                if doc_id in counts:
                    parquet_docs_with_non_ok_ledger.append({
                        "doc_id": doc_id, "month": month,
                        "status": status, "parquet_rows": counts[doc_id]})

    # ジョブが無い月でも、未収穫書類の recovered 判定には parquet の
    # 行数が要る。対象月の parquet だけ読む (目録の照合は行わない)。
    classification_only_months = sorted(
        {(r["submit_at"] or "")[:7] for r in no_zip} - job_months)
    for month in classification_only_months:
        parquet_path = os.path.join(args.cache_dir, f"{month}-silver.parquet")
        try:
            download(f"silver/month={month}/silver.parquet",
                     f"{month}-silver.parquet")
        except Exception as e:
            aux_missing.append({
                "kind": "silver_parquet", "month": month,
                "error": str(e)})
            continue
        schema_errors = _silver_schema_errors(parquet_path)
        if schema_errors:
            schema_mismatches.append(dict(schema_errors, month=month))
        try:
            doc_ids = pq.read_table(
                parquet_path, columns=["doc_id"]).column(
                    "doc_id").to_pylist()
        except Exception as e:
            parquet_read_errors.append({"month": month, "error": str(e)})
            continue
        invalid_ids = sum(
            1 for d in doc_ids if not isinstance(d, str) or not d)
        if invalid_ids:
            invalid_parquet_doc_ids.append(
                {"month": month, "rows": invalid_ids})
        counts = Counter(d for d in doc_ids if isinstance(d, str) and d)
        total_rows_parquet += len(doc_ids)
        for doc_id, n in counts.items():
            doc_rows[doc_id] = doc_rows.get(doc_id, 0) + n

    def load_aux(kind, month):
        key = (kind, month)
        if key in aux_cache:
            return aux_cache[key]
        if kind == "parse":
            dest_name = f"{month}-parse.jsonl"
            url_path = f"parse/month={month}/ledger.jsonl"
            key_of = lambda e: e.get("doc_id")
            require_key = True
        else:
            dest_name = f"{month}-acquisition.jsonl"
            url_path = f"acquisition/month={month}/ledger.jsonl"
            key_of = (lambda e: e.get("doc_id")
                      if e.get("kind") == "zip" else None)
            require_key = False
        dest = os.path.join(args.cache_dir, dest_name)
        try:
            download(url_path, dest_name)
        except Exception as e:
            # 目録が無い月は「記録なし」として分類側で扱う (結果に残す)
            aux_missing.append({"kind": kind, "month": month,
                                "error": str(e)})
            aux_cache[key] = {}
            return {}
        latest, malformed, invalid = _read_latest_jsonl(
            dest, key_of, require_key=require_key)
        if malformed:
            malformed_ledger_lines.append({
                "file": f"{kind}/month={month}/ledger.jsonl",
                "count": malformed})
        if invalid:
            invalid_ledger_entries.append({
                "file": f"{kind}/month={month}/ledger.jsonl",
                "reason": "invalid_ledger_entry", "count": invalid})
        aux_cache[key] = latest
        return latest

    # 照合項目 6: 未収穫だった書類の分類 (S2-T6)。
    parse_latest = {}
    acq_latest = {}
    for month in sorted({(r["submit_at"] or "")[:7] for r in no_zip}):
        parse_latest.update(load_aux("parse", month))
        acq_latest.update(load_aux("acquisition", month))
    missing_classification = classify_missing(
        no_zip, parse_latest, acq_latest, doc_rows)

    # silver 目録に無い parquet 書類 (日次解析・補完解析の追加分) を
    # 解析目録で説明できるか確認する。
    extra_by_month = {}
    for doc_id, (month, count) in parquet_extra_docs.items():
        extra_by_month.setdefault(month, {})[doc_id] = count
    explained_extra_parquet_docs = []
    unexplained_extra_parquet_docs = []
    for month in sorted(extra_by_month):
        parse_month = load_aux("parse", month)
        for doc_id in sorted(extra_by_month[month]):
            count = extra_by_month[month][doc_id]
            parsed = parse_month.get(doc_id)
            parsed_rows = (parsed.get("rows")
                           if isinstance(parsed, dict) else None)
            if (isinstance(parsed, dict)
                    and parsed.get("status") == "ok"
                    and _valid_count(parsed_rows)
                    and parsed_rows == count):
                explained_extra_parquet_docs.append({
                    "doc_id": doc_id, "month": month, "rows": count})
            else:
                unexplained_extra_parquet_docs.append({
                    "doc_id": doc_id, "month": month,
                    "parquet_rows": count,
                    "parse_status": (parsed.get("status")
                                     if isinstance(parsed, dict) else None),
                    "parse_rows": parsed_rows})

    job_ids = set(jobs)
    ok_ids = set(ok_docs)
    missing_from_ledger = sorted(
        job_ids - ok_ids - set(failed_docs) - malformed_ledger_doc_ids)
    extra_in_ledger = sorted(ok_ids - job_ids)
    extra_failed_in_ledger = sorted(set(failed_docs) - job_ids)
    total_rows_ledger = sum(r for _, r in ok_docs.values())
    result = {
        "status": None,
        "failures": {},
        "input": {
            "index_rows": len(rows),
            "since": args.since,
            "until": args.until,
            "v2_revision": revision,
            "refresh": bool(args.refresh),
        },
        "coverage": {
            "population": len(population),
            "jobs": len(jobs),
            "job_months": len(job_months),
            "months_checked": len(job_months) - len({
                x["month"] for x in missing_month_files}),
            "ok_docs": len(ok_docs),
            "failed_docs": len(failed_docs),
            "no_zip_docs": len(no_zip),
            "parquet_rows": total_rows_parquet,
            "ledger_rows": total_rows_ledger,
            "parquet_extra_docs_explained":
                len(explained_extra_parquet_docs),
            "parquet_extra_docs_unexplained":
                len(unexplained_extra_parquet_docs),
        },
        "population": len(population),
        "jobs": len(jobs),
        "no_zip_path": {
            "count": len(no_zip),
            "doc_type_counts": _sorted_counter(
                Counter(r["doc_type"] for r in no_zip)),
            "months": _sorted_counter(
                Counter((r["submit_at"] or "")[:7] for r in no_zip)),
            "doc_ids": sorted(r["doc_id"] for r in no_zip),
        },
        "ok": len(ok_docs),
        "failed_remaining": {
            "count": len(failed_docs),
            "by_kind": _sorted_counter(
                Counter(k for _, k in failed_docs.values())),
            "docs": sorted(
                ({"doc_id": d, "month": m, "error_kind": k}
                 for d, (m, k) in failed_docs.items()),
                key=lambda x: x["doc_id"]),
        },
        "missing_classification": {
            "total": len(no_zip),
            "recovered": missing_classification["recovered"],
            "recovered_count": len(missing_classification["recovered"]),
            "unobtainable": missing_classification["unobtainable"],
            "unobtainable_count":
                len(missing_classification["unobtainable"]),
            "quarantined": missing_classification["quarantined"],
            "quarantined_count":
                len(missing_classification["quarantined"]),
            "unexplained": missing_classification["unexplained"],
            "unexplained_count":
                len(missing_classification["unexplained"]),
        },
        "missing_from_ledger": missing_from_ledger,
        "extra_in_ledger": extra_in_ledger,
        "extra_failed_in_ledger": extra_failed_in_ledger,
        "row_mismatch": sorted(row_mismatch,
                               key=lambda x: (x["doc_id"], x["month"])),
        "missing_month_files": sorted(
            missing_month_files, key=lambda x: x["month"]),
        "schema_mismatches": sorted(
            schema_mismatches, key=lambda x: x["month"]),
        "parquet_read_errors": sorted(
            parquet_read_errors, key=lambda x: x["month"]),
        "malformed_ledger_lines": sorted(
            malformed_ledger_lines, key=lambda x: x["file"]),
        "invalid_ledger_entries": invalid_ledger_entries,
        "invalid_parquet_doc_ids": sorted(
            invalid_parquet_doc_ids, key=lambda x: x["month"]),
        "duplicate_index_doc_ids": duplicate_population_doc_ids,
        "invalid_population_rows": invalid_population_rows,
        "duplicate_ledger_doc_ids": sorted(
            duplicate_ledger_doc_ids,
            key=lambda x: (x["doc_id"], x["months"])),
        "duplicate_parquet_doc_ids": sorted(
            duplicate_parquet_doc_ids,
            key=lambda x: (x["doc_id"], x["months"])),
        "ledger_month_mismatch": sorted(
            ledger_month_mismatch,
            key=lambda x: (x["doc_id"], x["ledger_month"])),
        "parquet_docs_with_non_ok_ledger": sorted(
            parquet_docs_with_non_ok_ledger,
            key=lambda x: (x["doc_id"], x["month"])),
        "explained_extra_parquet_docs": sorted(
            explained_extra_parquet_docs,
            key=lambda x: (x["month"], x["doc_id"])),
        "unexplained_extra_parquet_docs": sorted(
            unexplained_extra_parquet_docs,
            key=lambda x: (x["month"], x["doc_id"])),
        "missing_aux_files": sorted(
            aux_missing, key=lambda x: (x["kind"], x["month"])),
        "total_rows_ledger": total_rows_ledger,
        "total_rows_parquet": total_rows_parquet,
    }
    failure_counts = {
        "empty_population": int(empty_population),
        "invalid_population_rows": len(invalid_population_rows),
        "duplicate_index_doc_ids": len(duplicate_population_doc_ids),
        "missing_from_ledger": len(missing_from_ledger),
        "extra_in_ledger": len(extra_in_ledger),
        "extra_failed_in_ledger": len(extra_failed_in_ledger),
        "row_mismatch": len(row_mismatch),
        "missing_month_files": len(missing_month_files),
        "schema_mismatches": len(schema_mismatches),
        "parquet_read_errors": len(parquet_read_errors),
        "malformed_ledger_lines": sum(
            x["count"] for x in malformed_ledger_lines),
        "invalid_ledger_entries": sum(
            x.get("count", 1) for x in invalid_ledger_entries),
        "invalid_parquet_doc_ids": sum(
            x["rows"] for x in invalid_parquet_doc_ids),
        "duplicate_ledger_doc_ids": len(duplicate_ledger_doc_ids),
        "duplicate_parquet_doc_ids": len(duplicate_parquet_doc_ids),
        "ledger_month_mismatch": len(ledger_month_mismatch),
        "parquet_docs_with_non_ok_ledger":
            len(parquet_docs_with_non_ok_ledger),
        "unexplained_extra_parquet_docs":
            len(unexplained_extra_parquet_docs),
        "failed_remaining": len(failed_docs),
        "missing_classification_quarantined":
            len(missing_classification["quarantined"]),
        "missing_classification_unexplained":
            len(missing_classification["unexplained"]),
    }
    failures = {k: v for k, v in sorted(failure_counts.items()) if v}
    result["failures"] = failures
    result["status"] = "fail" if failures else "pass"
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
