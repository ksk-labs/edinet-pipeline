#!/usr/bin/env python3
"""公開 Hugging Face データセットの実データから検証用 serving.sqlite を作る。

`pipeline.serving_sync` が本番 D1 へ同期するのと同じ 10 入力ファイル
（Gold と会社マスタ）をトークンなし HTTPS で取得し、`build_target()` が
返す実テーブル仕様・行・meta を使って、`serving_sync` と同じスキーマと
インデックスを持つ SQLite データベースを `$STATE_DIR/serving.sqlite` に作る。

本番 D1・EDINET API へは接続しない。取得した入力ファイルは
`--cache-dir`（既定: `${XDG_CACHE_HOME:-$HOME/.cache}/edinet-pipeline-verify/hf-inputs`）
にキャッシュし、次回以降は全ファイルが揃っていれば通信せず再利用する。
`--input-dir` を指定すると、そのディレクトリの入力を通信なしで使う。

使い方:
    /tmp/edinet-verify-venv/bin/python prepare_real_db.py \
        --state-dir /tmp/edinet-pipeline-verify-run1 \
        [--cache-dir DIR] [--input-dir DIR]
"""
import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone

HELPER_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.abspath(os.path.join(HELPER_DIR, "..", "..", "..", ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from pipeline.serving_sync import (  # noqa: E402
    INPUT_FILES,
    META_SPEC,
    TABLE_ORDER,
    build_target,
    create_index_sqls,
    create_table_sql,
    download_inputs,
)


def default_cache_dir():
    base = os.environ.get("EDINET_VERIFY_CACHE_DIR") or os.path.join(
        os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache"),
        "edinet-pipeline-verify",
    )
    return os.path.join(base, "hf-inputs")


def has_all_inputs(directory):
    return all(
        os.path.isfile(os.path.join(directory, rel.replace("/", "_")))
        for rel in INPUT_FILES
    )


def missing_inputs(directory):
    return [
        rel
        for rel in INPUT_FILES
        if not os.path.isfile(os.path.join(directory, rel.replace("/", "_")))
    ]


def build_database(specs, meta, db_path):
    tmp_path = db_path + ".tmp"
    if os.path.exists(tmp_path):
        os.remove(tmp_path)
    conn = sqlite3.connect(tmp_path)
    try:
        counts = {}
        for table in TABLE_ORDER:
            spec = specs[table]
            conn.execute(create_table_sql(spec))
            columns = [name for name, _ in spec["columns"]]
            placeholders = ", ".join("?" for _ in columns)
            col_sql = ", ".join(f'"{c}"' for c in columns)
            # build_target は全表の行を Python オブジェクトで返すため、
            # 1 表ずつ挿入して参照を落とし、ピークメモリを抑える。
            conn.executemany(
                f'INSERT OR REPLACE INTO "{spec["name"]}" ({col_sql}) '
                f"VALUES ({placeholders})",
                (
                    tuple(row.get(c) for c in columns)
                    for row in spec["rows"]
                ),
            )
            spec["rows"] = None
            for index_sql in create_index_sqls(spec):
                conn.execute(index_sql)
            counts[table] = conn.execute(
                f'SELECT COUNT(*) FROM "{spec["name"]}"'
            ).fetchone()[0]

        conn.execute(create_table_sql(META_SPEC))
        synced_at = datetime.now(timezone.utc).isoformat()
        meta_values = {
            "snapshot_date": meta["snapshot_date"],
            "gold_generated_at": meta["gold_generated_at"],
            "synced_at": synced_at,
            "table_counts": json.dumps(counts, ensure_ascii=False),
        }
        conn.executemany(
            'INSERT OR REPLACE INTO "serving_meta" ("key", "value") '
            "VALUES (?, ?)",
            list(meta_values.items()),
        )
        conn.commit()
    finally:
        conn.close()
    os.replace(tmp_path, db_path)
    return meta_values, counts


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="HF 公開データから検証用の実データ serving.sqlite を作る"
    )
    ap.add_argument("--state-dir", required=True, help="serving.sqlite を作る状態ディレクトリ")
    ap.add_argument(
        "--cache-dir",
        default=None,
        help="HF 入力ファイルの取得キャッシュ（既定: ~/.cache/edinet-pipeline-verify/hf-inputs）",
    )
    ap.add_argument(
        "--input-dir",
        default=None,
        help="取得済み入力を置いたディレクトリ（指定時は通信しない）",
    )
    args = ap.parse_args(argv)

    state_dir = os.path.abspath(args.state_dir)
    os.makedirs(state_dir, exist_ok=True)
    db_path = os.path.join(state_dir, "serving.sqlite")

    if args.input_dir:
        input_dir = os.path.abspath(args.input_dir)
        missing = missing_inputs(input_dir)
        if missing:
            print(
                json.dumps(
                    {
                        "status": "error",
                        "error": "--input-dir に必要な入力ファイルがありません",
                        "input_dir": input_dir,
                        "missing": missing,
                    },
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
            return 2
        cache_dir = input_dir
        source = "input_dir"
        downloaded = False
    else:
        cache_dir = os.path.abspath(args.cache_dir or default_cache_dir())
        os.makedirs(cache_dir, exist_ok=True)
        missing = missing_inputs(cache_dir)
        downloaded = bool(missing)
        if downloaded:
            print(
                f"[prepare_real_db] HF から入力 {len(missing)} 件を含む "
                f"10 ファイルを取得します: {cache_dir}",
                file=sys.stderr,
            )
            download_inputs(cache_dir)
        source = "cache_dir"
        if not has_all_inputs(cache_dir):
            missing = missing_inputs(cache_dir)
            print(
                json.dumps(
                    {
                        "status": "error",
                        "error": "入力ファイルの取得後も不足があります",
                        "cache_dir": cache_dir,
                        "missing": missing,
                    },
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
            return 2

    specs, meta = build_target(cache_dir)
    meta_values, counts = build_database(specs, meta, db_path)
    print(
        json.dumps(
            {
                "status": "prepared",
                "db_path": db_path,
                "state_dir": state_dir,
                "cache_dir": cache_dir,
                "source": source,
                "downloaded": downloaded,
                "snapshot_date": meta_values["snapshot_date"],
                "gold_generated_at": meta_values["gold_generated_at"],
                "synced_at": meta_values["synced_at"],
                "table_counts": counts,
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
