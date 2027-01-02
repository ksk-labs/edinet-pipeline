#!/usr/bin/env python3
"""標本回帰チェック: 本番変換の出力が試作の確定値と一致するかを確認する。

試作の確定値 (prototype/output/silver_sample.parquet、21,079行) と
本番バッチの結合結果 (silver.parquet) を、行の多重集合として比べる。

比較は2段階:
1. 受け入れ条件のキー (書類・要素・期間・次元・単位・値) での完全一致。
2. 共通する全列 (試作側の cell 列を除く) での完全一致。

加えて、空の入力とスキーマの食い違い (列の欠落・余分・型不一致) を
失敗にする。以前は実際に無い列を「共通列」から黙って除いていたため、
列欠落や追加を見逃していた。スキーマが一致しない場合は差分の有無に
かかわらず終了コード 1 を返す。NaN は正規化して同一視する。

使い方:
    python verification/check_sample_regression.py \
        --expected prototype/output/silver_sample.parquet \
        --actual /path/to/out/silver.parquet

終了コード: スキーマ・多重集合の両方が一致すれば 0、しなければ 1。
"""
import argparse
import hashlib
import math
import sys
from collections import Counter

import pyarrow.parquet as pq

KEY_COLUMNS = ["doc_id", "element", "context_start", "context_end",
               "dimension", "unit", "value"]
# 試作の標本専用列。本番スキーマには含めない。
IGNORED_EXPECTED_COLUMNS = {"cell"}


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _normalize_value(value):
    if isinstance(value, float) and math.isnan(value):
        return ("__nan__",)
    return value


def as_multiset(table, columns):
    rows = table.select(columns).to_pylist()
    return Counter(tuple(_normalize_value(r[c]) for c in columns)
                   for r in rows)


def compare(name, expected, actual, columns):
    e = as_multiset(expected, columns)
    a = as_multiset(actual, columns)
    only_e = e - a
    only_a = a - e
    print(f"[{name}] 期待 {sum(e.values())} 行 / 実績 {sum(a.values())} 行 / "
          f"期待にのみある行 {sum(only_e.values())} / 実績にのみある行 {sum(only_a.values())}")
    for label, diff in (("期待にのみ", only_e), ("実績にのみ", only_a)):
        for row, n in sorted(diff.items(), key=lambda kv: repr(kv[0]))[:10]:
            print(f"  {label} x{n}: {row}")
    return not only_e and not only_a


def schema_check(expected, actual):
    """比較対象の列と型が一致するかを調べる。"""
    expected_columns = [c for c in expected.column_names
                        if c not in IGNORED_EXPECTED_COLUMNS]
    actual_columns = list(actual.column_names)
    missing_in_actual = [c for c in expected_columns
                         if c not in actual_columns]
    unexpected_in_actual = [c for c in actual_columns
                            if c not in expected_columns]
    type_mismatch = []
    for col in expected_columns:
        if col in actual_columns:
            et = expected.schema.field(col).type
            at = actual.schema.field(col).type
            if et != at:
                type_mismatch.append({
                    "column": col, "expected": str(et), "actual": str(at)})
    return {
        "expected_columns": expected_columns,
        "actual_columns": actual_columns,
        "missing_in_actual": missing_in_actual,
        "unexpected_in_actual": unexpected_in_actual,
        "type_mismatch": type_mismatch,
        "ignored_expected_columns": [
            c for c in expected.column_names
            if c in IGNORED_EXPECTED_COLUMNS],
        "ok": not (missing_in_actual or unexpected_in_actual or type_mismatch),
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description="標本回帰チェック")
    ap.add_argument("--expected", required=True, help="試作の確定値 parquet")
    ap.add_argument("--actual", required=True, help="本番バッチの結合結果 parquet")
    args = ap.parse_args(argv)

    print(f"expected sha256: {sha256_file(args.expected)}")
    print(f"actual   sha256: {sha256_file(args.actual)}")
    expected = pq.read_table(args.expected)
    actual = pq.read_table(args.actual)
    print(f"expected rows: {expected.num_rows}, actual rows: {actual.num_rows}")

    failures = []
    if expected.num_rows == 0:
        failures.append("expected が空")
    if actual.num_rows == 0:
        failures.append("actual が空")

    schema = schema_check(expected, actual)
    print(f"[スキーマ] 比較列 期待 {len(schema['expected_columns'])} / "
          f"実績 {len(schema['actual_columns'])} / "
          f"除外 {schema['ignored_expected_columns']}")
    if not schema["ok"]:
        print(f"  実績に無い列: {schema['missing_in_actual']}")
        print(f"  実績に余分な列: {schema['unexpected_in_actual']}")
        for item in schema["type_mismatch"]:
            print(f"  型不一致 {item['column']}: 期待 {item['expected']} / "
                  f"実績 {item['actual']}")
        failures.append("スキーマ不一致")

    missing_key_columns = [
        c for c in KEY_COLUMNS
        if c not in expected.column_names or c not in actual.column_names]
    ok_key = False
    ok_full = False
    if missing_key_columns:
        print(f"[受け入れキー] 必須列がありません: {missing_key_columns}")
        failures.append("受け入れキー列不足")
    else:
        ok_key = compare("受け入れキー", expected, actual, KEY_COLUMNS)
        if not ok_key:
            failures.append("受け入れキー不一致")
        shared = [
            c for c in schema["expected_columns"]
            if c in actual.column_names]
        ok_full = compare("共通全列", expected, actual, shared)
        if not ok_full:
            failures.append("共通全列不一致")

    passed = not failures and ok_key and ok_full
    print("結果:", "一致" if passed else "不一致")
    if failures:
        print("失敗理由:", ", ".join(failures))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
