#!/usr/bin/env python3
"""pipeline.cli の実 EDINET 書類 1 件ローカル変換を隔離ディレクトリで通し実行し、証跡を残すヘルパー。

本番 D1・EDINET API には接続しない。入力には公開 Hugging Face データセット
Yoshi-Dai/financial-lakehouse-v2 の実 EDINET zip（有価証券報告書 doc_type=120）
1 件を使う。取得した pack index・zip・実 Silver は `--cache-dir` にキャッシュし、
再実行時は取得済みファイルを再利用できる。

実入力の出所（2026-12 時点で確認）:
- doc_id S100Y7EJ / doc_type 120（原本、訂正ではない） / 提出日 2026-05-29
- HF の `packs/index/raw-2026-05.jsonl` が指す pack 内
  `raw/edinet/2026/05/29/zip/S100Y7EJ.zip`（offset/size/sha256 は索引で確認）を
  HTTP Range リクエストで 1 件だけ取得する。
- submit_at は実 Silver `silver/month=2026-05/silver.parquet` の同 doc_id 行から
  取得し、`silver/month=2026-05/ledger.jsonl` の status/rows と一致を確認する。
- `packs/raw/2026/10/15.tar` は 58 zip を含むが、有価証券報告書は訂正版
  S100Z8HN (doc_type=130) のみで原本 120 が無かったため使っていない。

使い方:
    PYTHONDONTWRITEBYTECODE=1 <python-with-deps> -B \
        .claude/skills/verify-edinet-pipeline/helpers/run_cli_sample.py \
        --run-id <RUN_ID> [--cache-dir DIR]
"""
import argparse
import csv
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
import zipfile
from collections import Counter
from datetime import datetime, timezone

REPO_ROOT = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "..", "..")
)
HF_BASE = (
    "https://huggingface.co/datasets/Yoshi-Dai/financial-lakehouse-v2/resolve/main"
)
PACK_INDEX_REL = "packs/index/raw-2026-05.jsonl"
DOC_ID = "S100Y7EJ"
DOC_TYPE = "120"
SILVER_MONTH = "2026-05"
SILVER_PARQUET_REL = f"silver/month={SILVER_MONTH}/silver.parquet"
SILVER_LEDGER_REL = f"silver/month={SILVER_MONTH}/ledger.jsonl"
HF_SOURCE_PATH = "raw/edinet/2026/05/29/zip/S100Y7EJ.zip"


def default_state_dir(run_id):
    return os.path.join(tempfile.gettempdir(), f"edinet-pipeline-cli-{run_id}")


def default_artifacts_dir(run_id):
    base = os.environ.get("EDINET_VERIFY_ARTIFACTS_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state"),
        "edinet-pipeline-verify",
        "artifacts",
    )
    return os.path.join(base, run_id)


def default_cache_dir():
    base = os.environ.get("EDINET_VERIFY_CACHE_DIR") or os.path.join(
        os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache"),
        "edinet-pipeline-verify",
    )
    return os.path.join(base, "cli-real-input")


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def fetch_url(url, dest, expected_sha256=None, headers=None, timeout=120):
    """URL を dest へ取得する。キャッシュが有効なら再利用し、更新有無を返す。"""
    if os.path.exists(dest):
        if expected_sha256 is None or sha256_file(dest) == expected_sha256:
            return False
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    tmp = dest + ".tmp"
    last_error = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers=headers or {})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                if headers and "Range" in headers and status != 206:
                    raise RuntimeError(
                        f"HTTP Range リクエストが 206 を返しませんでした: status={status}"
                    )
                with open(tmp, "wb") as f:
                    shutil.copyfileobj(resp, f)
            if expected_sha256 is not None:
                actual = sha256_file(tmp)
                if actual != expected_sha256:
                    raise OSError(
                        f"SHA-256 不一致: {url} expected={expected_sha256} actual={actual}"
                    )
            os.replace(tmp, dest)
            return True
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            if os.path.exists(tmp):
                os.remove(tmp)
            if attempt < 2:
                time.sleep(2 ** attempt)
    raise last_error


def load_pack_entry(cache_dir):
    index_path = os.path.join(cache_dir, "packs_index_raw-2026-05.jsonl")
    downloaded = fetch_url(
        f"{HF_BASE}/{PACK_INDEX_REL}",
        index_path,
    )
    entry = None
    with open(index_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            if row.get("path") == HF_SOURCE_PATH:
                entry = row
                break
    if entry is None:
        raise RuntimeError(f"pack index に対象 zip が見つかりません: {HF_SOURCE_PATH}")
    return entry, index_path, downloaded


def fetch_real_zip(cache_dir):
    entry, index_path, index_downloaded = load_pack_entry(cache_dir)
    zip_path = os.path.join(cache_dir, f"{DOC_ID}.zip")
    pack_url = f"{HF_BASE}/{entry['pack']}"
    offset = int(entry["offset"])
    size = int(entry["size"])
    end = offset + size - 1
    downloaded = fetch_url(
        pack_url,
        zip_path,
        expected_sha256=entry["sha256"],
        headers={"Range": f"bytes={offset}-{end}"},
    )
    if os.path.getsize(zip_path) != size:
        raise RuntimeError(
            f"zip サイズが pack index と不一致: expected={size} actual={os.path.getsize(zip_path)}"
        )
    return {
        "zip_path": zip_path,
        "pack_entry": entry,
        "pack_index_path": index_path,
        "downloaded": downloaded or index_downloaded,
        "fetched": {
            "pack_index": index_downloaded,
            "zip": downloaded,
        },
    }


def fetch_silver(cache_dir):
    parquet_path = os.path.join(cache_dir, "silver_2026-05.parquet")
    ledger_path = os.path.join(cache_dir, "silver_ledger_2026-05.jsonl")
    parquet_downloaded = fetch_url(
        f"{HF_BASE}/{SILVER_PARQUET_REL}",
        parquet_path,
    )
    ledger_downloaded = fetch_url(
        f"{HF_BASE}/{SILVER_LEDGER_REL}",
        ledger_path,
    )
    return {
        "parquet_path": parquet_path,
        "ledger_path": ledger_path,
        "fetched": {
            "silver_parquet": parquet_downloaded,
            "silver_ledger": ledger_downloaded,
        },
    }


def find_silver_rows(parquet_path):
    import pyarrow.compute as pc
    import pyarrow.parquet as pq

    table = pq.read_table(parquet_path)
    mask = pc.equal(table["doc_id"], DOC_ID)
    return table.filter(mask).to_pylist()


def find_ledger_entry(ledger_path):
    entries = []
    with open(ledger_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            if row.get("doc_id") == DOC_ID:
                entries.append(row)
    return entries[-1] if entries else None


def raw_zip_path_from_hf_path(path):
    """HF の raw パスを pipeline.cli が解釈する v1 索引形式へ変換する。"""
    import re as _re

    m = _re.match(r"^raw/edinet/(\d{4})/(\d{2})/(\d{2})/(zip/.+)$", path or "")
    if not m:
        raise RuntimeError(f"想定外の pack 内パスです: {path}")
    year, month, day, rest = m.groups()
    return f"raw/edinet/year={year}/month={month}/day={day}/{rest}"


def build_local_fixture(input_dir, zip_bytes, submit_at, raw_zip_path):
    """$STATE_DIR/input に実 zip から日別 tar と jobs.csv を作る。"""
    tars_dir = os.path.join(input_dir, "tars")
    os.makedirs(tars_dir, exist_ok=True)

    tar_path = os.path.join(tars_dir, f"{submit_at[:10]}.tar")
    with tarfile.open(tar_path, "w") as tf:
        info = tarfile.TarInfo(name=f"zip/{DOC_ID}.zip")
        info.size = len(zip_bytes)
        info.mtime = 0
        tf.addfile(info, io.BytesIO(zip_bytes))

    jobs_csv = os.path.join(input_dir, "jobs.csv")
    with open(jobs_csv, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["doc_id", "doc_type", "parent_doc_id", "submit_at", "raw_zip_path"])
        writer.writerow([DOC_ID, DOC_TYPE, "", submit_at, raw_zip_path])
    return tars_dir, jobs_csv


def list_tree(root):
    entries = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(filenames):
            full = os.path.join(dirpath, name)
            entries.append({
                "path": os.path.relpath(full, root).replace(os.sep, "/"),
                "size_bytes": os.path.getsize(full),
                "sha256": sha256_file(full),
            })
    return entries


def run_cli(cmd, env):
    proc = subprocess.run(
        cmd,
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    return {
        "command": cmd,
        "returncode": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
    }


def compare_with_silver(local_rows, silver_rows):
    compare_columns = [
        "doc_id", "element", "value", "unit", "context_start", "context_end",
        "dimension", "submit_at", "is_correction", "parent_doc_id",
        "point_in_time",
    ]

    def as_counter(rows):
        return Counter(tuple(r.get(c) for c in compare_columns) for r in rows)

    local_counter = as_counter(local_rows)
    silver_counter = as_counter(silver_rows)
    only_local = local_counter - silver_counter
    only_silver = silver_counter - local_counter
    return {
        "hf_rows": len(silver_rows),
        "local_rows": len(local_rows),
        "compared_columns": compare_columns,
        "ignored_columns": ["superseded_by"],
        "ignored_reason": (
            "単一書類の jobs.csv では索引全体の訂正系譜を持たないため "
            "superseded_by は比較対象外（HF Silver では後続訂正 S100Z8HN を指す）"
        ),
        "matched": not only_local and not only_silver,
        "only_local_count": sum(only_local.values()),
        "only_silver_count": sum(only_silver.values()),
        "only_local_sample": [list(k) for k in list(only_local)[:5]],
        "only_silver_sample": [list(k) for k in list(only_silver)[:5]],
        "superseded_by_hf": sorted({r.get("superseded_by") for r in silver_rows if r.get("superseded_by")}),
        "superseded_by_local": sorted({r.get("superseded_by") for r in local_rows if r.get("superseded_by")}),
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description="pipeline.cli 実 EDINET 書類 1 件ローカル変換の隔離実行")
    ap.add_argument("--run-id", required=True, help="検証 run ID（英数字と . _ -）")
    ap.add_argument("--state-dir", default=None, help="一時状態・出力ディレクトリ（完了時に削除）")
    ap.add_argument("--artifacts-dir", default=None, help="証跡保存ディレクトリ（完了後も保持）")
    ap.add_argument("--cache-dir", default=None, help="HF 実入力・実 Silver のキャッシュ")
    args = ap.parse_args(argv)

    if not re.fullmatch(r"[A-Za-z0-9._-]+", args.run_id):
        ap.error("--run-id は英数字と . _ - のみで指定してください")

    import importlib.metadata
    import pyarrow.parquet as pq

    state_dir = os.path.abspath(args.state_dir or default_state_dir(args.run_id))
    artifacts_dir = os.path.abspath(args.artifacts_dir or default_artifacts_dir(args.run_id))
    cache_dir = os.path.abspath(args.cache_dir or default_cache_dir())
    if os.path.exists(state_dir):
        raise SystemExit(f"既存の state_dir があります: {state_dir}")
    os.makedirs(state_dir, exist_ok=True)
    os.makedirs(artifacts_dir, exist_ok=True)
    os.makedirs(cache_dir, exist_ok=True)

    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    evidence = {
        "run_id": args.run_id,
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "python_executable": sys.executable,
        "python_version": sys.version,
        "packages": {
            pkg: importlib.metadata.version(pkg)
            for pkg in ("lxml", "pyarrow", "PyYAML", "huggingface_hub")
        },
        "fixture_kind": "real_hf_edinet_zip_doc_type_120",
        "fixture_doc_id": DOC_ID,
        "fixture_doc_type": DOC_TYPE,
        "fixture_hf_source_path": HF_SOURCE_PATH,
        "fixture_pack_index": PACK_INDEX_REL,
        "fixture_silver_month": SILVER_MONTH,
        "state_dir": state_dir,
        "artifacts_dir": artifacts_dir,
        "cache_dir": cache_dir,
    }
    exit_code = 0
    try:
        zip_info = fetch_real_zip(cache_dir)
        silver_info = fetch_silver(cache_dir)
        zip_bytes = open(zip_info["zip_path"], "rb").read()
        zip_sha = hashlib.sha256(zip_bytes).hexdigest()
        pack_entry = zip_info["pack_entry"]
        assert zip_sha == pack_entry["sha256"], "取得 zip の SHA-256 が pack index と不一致"
        assert pack_entry["path"] == HF_SOURCE_PATH, (
            f"pack index のパスが期待と異なります: {pack_entry['path']}"
        )
        raw_zip_path = raw_zip_path_from_hf_path(pack_entry["path"])
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            names = zf.namelist()
        if not any("jpcrp030000-asr" in name for name in names):
            raise RuntimeError(
                "取得 zip に有価証券報告書 (jpcrp030000-asr) の様式がありません"
            )

        silver_rows = find_silver_rows(silver_info["parquet_path"])
        if not silver_rows:
            raise RuntimeError(f"HF 実 Silver に {DOC_ID} の行がありません")
        submit_values = sorted({r.get("submit_at") for r in silver_rows})
        if len(submit_values) != 1 or not submit_values[0]:
            raise RuntimeError(f"HF Silver から submit_at を一意に確認できません: {submit_values}")
        submit_at = submit_values[0]
        ledger_entry = find_ledger_entry(silver_info["ledger_path"])
        if not ledger_entry or ledger_entry.get("status") != "ok":
            raise RuntimeError(f"HF Silver 目録に {DOC_ID} の ok 行がありません: {ledger_entry}")

        evidence["fixture"] = {
            "doc_id": DOC_ID,
            "doc_type": DOC_TYPE,
            "submit_at": submit_at,
            "raw_zip_path": raw_zip_path,
            "hf_source_path": HF_SOURCE_PATH,
            "source_pack": pack_entry["pack"],
            "pack_offset": pack_entry["offset"],
            "pack_size": pack_entry["size"],
            "zip_sha256": zip_sha,
            "zip_size_bytes": len(zip_bytes),
            "hf_silver_ledger": {
                "path": SILVER_LEDGER_REL,
                "status": ledger_entry.get("status"),
                "rows": ledger_entry.get("rows"),
                "zip_sha256": ledger_entry.get("zip_sha256"),
            },
            "hf_silver_parquet": {
                "path": SILVER_PARQUET_REL,
                "rows_for_doc": len(silver_rows),
            },
            "verification": {
                "doc_id_matches_zip_entry": pack_entry["path"] == HF_SOURCE_PATH,
                "submit_at_from_hf_silver": submit_at,
                "raw_zip_path_from_pack_path": raw_zip_path,
                "doc_type_basis": (
                    "原本の有価証券報告書 (jpcrp030000-asr)。"
                    "HF Silver の is_correction=false / parent_doc_id=null / "
                    "point_in_time=as_filed とも一致"
                ),
                "note": (
                    "packs/raw/2026/10/15.tar の 58 zip を確認したが、"
                    "有価証券報告書は訂正版 S100Z8HN (doc_type=130) のみで "
                    "doc_type=120 が無かったため、原本 120 の S100Y7EJ を "
                    "packs/index/raw-2026-05.jsonl の pack offset から取得した。"
                    "なお acquisition/month=2026-10/ledger.jsonl は現行 HF "
                    "データセットに存在しないため、silver/month=2026-05 の "
                    "実 parquet と ledger、packs/index を照合に使った。"
                ),
            },
        }
        evidence["fetched"] = {
            **zip_info["fetched"],
            **silver_info["fetched"],
        }

        input_dir = os.path.join(state_dir, "input")
        batch_state_dir = os.path.join(state_dir, "state")
        out_dir = os.path.join(state_dir, "out")
        tars_dir, jobs_csv = build_local_fixture(
            input_dir, zip_bytes, submit_at, raw_zip_path
        )
        evidence["fixture_raw_zip_path"] = raw_zip_path
        # tars_dir の tar 名は submit_at の提出日と一致している必要がある。
        if not os.path.isfile(os.path.join(tars_dir, f"{submit_at[:10]}.tar")):
            raise RuntimeError("提出日から作った日別 tar が見つかりません")

        cmd = [
            sys.executable, "-B", "-m", "pipeline.cli",
            "--jobs-csv", jobs_csv,
            "--tars-dir", tars_dir,
            "--state-dir", batch_state_dir,
            "--out-dir", out_dir,
            "--strict",
        ]

        run1 = run_cli(cmd, env)
        evidence["run1"] = run1
        with open(os.path.join(artifacts_dir, "pipeline-cli-run1.log"), "w", encoding="utf-8") as f:
            f.write(f"CMD: {' '.join(cmd)}\nRC: {run1['returncode']}\n--- STDOUT ---\n{run1['stdout']}\n--- STDERR ---\n{run1['stderr']}\n")
        if run1["returncode"] != 0:
            exit_code = 1
            raise RuntimeError(f"1回目の pipeline.cli が失敗 (rc={run1['returncode']})")

        silver_path = os.path.join(out_dir, "silver.parquet")
        table = pq.read_table(silver_path)
        rows = table.to_pylist()
        schema = [{"name": field.name, "type": str(field.type)} for field in table.schema]
        with open(os.path.join(out_dir, "run_summary.json"), encoding="utf-8") as f:
            run_summary = json.load(f)
        with open(os.path.join(batch_state_dir, "ledger.jsonl"), encoding="utf-8") as f:
            ledger_lines = [json.loads(line) for line in f if line.strip()]

        silver_sha1 = sha256_file(silver_path)
        evidence["output"] = {
            "out_files": list_tree(out_dir),
            "state_files": list_tree(batch_state_dir),
            "silver_schema": schema,
            "silver_num_rows": table.num_rows,
            "silver_rows": rows,
            "silver_sha256": silver_sha1,
            "run_summary": run_summary,
            "ledger_entries": ledger_lines,
        }

        run_meta = run_summary["run"]
        assert run_meta["processed_ok"] == 1, f"processed_ok != 1: {run_meta}"
        assert run_meta["failed"] == 0, f"failed != 0: {run_meta}"
        assert run_meta["skipped_done"] == 0, f"skipped_done != 0: {run_meta}"
        assert table.num_rows > 0, "silver 行数が 0"
        assert ledger_lines and ledger_lines[-1].get("status") == "ok"
        assert ledger_lines[-1].get("rows") == table.num_rows
        assert ledger_lines[-1].get("zip_sha256") == zip_sha

        comparison = compare_with_silver(rows, silver_rows)
        evidence["hf_silver_comparison"] = comparison
        assert comparison["matched"], (
            "実 Silver と抽出値が不一致: "
            f"only_local={comparison['only_local_count']} "
            f"only_silver={comparison['only_silver_count']}"
        )

        # 冪等再実行（同じ state-dir で skipped=1、sha256 不変）
        run2 = run_cli(cmd, env)
        evidence["run2_idempotency"] = run2
        with open(os.path.join(artifacts_dir, "pipeline-cli-run2.log"), "w", encoding="utf-8") as f:
            f.write(f"CMD: {' '.join(cmd)}\nRC: {run2['returncode']}\n--- STDOUT ---\n{run2['stdout']}\n--- STDERR ---\n{run2['stderr']}\n")
        if run2["returncode"] != 0:
            exit_code = 1
            raise RuntimeError(f"2回目の pipeline.cli (冪等性) が失敗 (rc={run2['returncode']})")
        silver_sha2 = sha256_file(silver_path)
        assert silver_sha2 == silver_sha1, "再実行で silver.parquet の SHA-256 が変化"
        assert "skipped=1" in run2["stdout"], f"skipped=1 が無い: {run2['stdout']}"
        assert "ok=0" in run2["stdout"], f"ok=0 が無い: {run2['stdout']}"
        evidence["idempotency_ok"] = True
        evidence["silver_sha256_after_rerun"] = silver_sha2
        evidence["status"] = "passed"
    except Exception as exc:
        evidence["status"] = "failed"
        evidence["error"] = f"{type(exc).__name__}: {exc}"
        exit_code = 1
    finally:
        if os.path.exists(state_dir):
            shutil.rmtree(state_dir)
        evidence["state_dir_removed"] = not os.path.exists(state_dir)
        evidence["cache_dir_preserved"] = os.path.isdir(cache_dir)
        evidence_path = os.path.join(artifacts_dir, "pipeline-cli-sample.json")
        with open(evidence_path, "w", encoding="utf-8") as f:
            json.dump(evidence, f, ensure_ascii=False, indent=2)
        surviving = sorted(os.listdir(artifacts_dir))
        print(json.dumps({
            "status": evidence["status"],
            "run_id": args.run_id,
            "fixture_kind": evidence["fixture_kind"],
            "fixture_doc_id": DOC_ID,
            "fixture_doc_type": DOC_TYPE,
            "evidence": evidence_path,
            "silver_num_rows": evidence.get("output", {}).get("silver_num_rows"),
            "silver_sha256": evidence.get("output", {}).get("silver_sha256"),
            "hf_silver_matched": evidence.get("hf_silver_comparison", {}).get("matched"),
            "idempotency_ok": evidence.get("idempotency_ok"),
            "state_dir_removed": evidence["state_dir_removed"],
            "cache_dir_preserved": evidence["cache_dir_preserved"],
            "artifacts_dir_preserved": artifacts_dir,
            "surviving_artifacts": surviving,
            "error": evidence.get("error"),
        }, ensure_ascii=False, indent=2))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
