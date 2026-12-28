#!/usr/bin/env python3
"""pipeline.cli の最小ローカル変換を隔離ディレクトリで 1 件通し実行し、証跡を残すヘルパー。

本番 D1・Hugging Face・EDINET API には一切接続しない。
入力（1 書類の最小 XBRL を含む zip を収めた日別 tar と jobs.csv）は
$STATE_DIR 配下の一時ディレクトリへ毎回生成し、cleanup（finally）で削除する。
証跡（コマンド・stdout・stderr・終了コード・出力ファイル一覧/サイズ・スキーマ・行数・
抽出行・冪等再実行の確認結果）はリポジトリ外の $ARTIFACTS_DIR へ保存し、削除しない。

使い方:
    PYTHONDONTWRITEBYTECODE=1 <python-with-deps> -B \
        .claude/skills/verify-edinet-pipeline/helpers/run_cli_sample.py \
        --run-id <RUN_ID>
"""
import argparse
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
import zipfile
from datetime import datetime, timezone

REPO_ROOT = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "..", "..")
)

DOC_ID = "S100DEMO"
SUBMIT_DAY = "2026-11-13"
SUBMIT_AT = f"{SUBMIT_DAY} 15:00"
RAW_ZIP_PATH = "raw/edinet/year=2026/month=11/day=13/zip/S100DEMO.zip"

SAMPLE_XBRL = """<?xml version="1.0" encoding="UTF-8"?>
<xbrli:xbrl
    xmlns:xbrli="http://www.xbrl.org/2003/instance"
    xmlns:xbrldi="http://xbrl.org/2006/xbrldi"
    xmlns:iso4217="http://www.xbrl.org/2003/iso4217"
    xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
    xmlns:jppfs_cor="http://disclosure.edinet-fsa.go.jp/taxonomy/jppfs/2025-11-01/jppfs_cor">
  <xbrli:context id="CurrentYearDuration">
    <xbrli:entity>
      <xbrli:identifier scheme="http://disclosure.edinet-fsa.go.jp">E99999-000</xbrli:identifier>
    </xbrli:entity>
    <xbrli:period>
      <xbrli:startDate>2025-04-01</xbrli:startDate>
      <xbrli:endDate>2026-03-31</xbrli:endDate>
    </xbrli:period>
    <xbrli:scenario>
      <xbrldi:explicitMember dimension="jppfs_cor:ConsolidatedOrNonConsolidatedAxis">jppfs_cor:ConsolidatedMember</xbrldi:explicitMember>
    </xbrli:scenario>
  </xbrli:context>
  <xbrli:unit id="JPY">
    <xbrli:measure>iso4217:JPY</xbrli:measure>
  </xbrli:unit>
  <jppfs_cor:NetSales contextRef="CurrentYearDuration" unitRef="JPY" decimals="-6">1234567000</jppfs_cor:NetSales>
  <jppfs_cor:OperatingIncome contextRef="CurrentYearDuration" unitRef="JPY" decimals="-6">234567000</jppfs_cor:OperatingIncome>
  <jppfs_cor:ExtraordinaryIncome contextRef="CurrentYearDuration" unitRef="JPY" xsi:nil="true"/>
  <jppfs_cor:CompanyNameText contextRef="CurrentYearDuration">株式会社ローカル検証</jppfs_cor:CompanyNameText>
</xbrli:xbrl>
""".encode("utf-8")


def default_state_dir(run_id):
    return os.path.join(tempfile.gettempdir(), f"edinet-pipeline-cli-{run_id}")


def default_artifacts_dir(run_id):
    base = os.environ.get("EDINET_VERIFY_ARTIFACTS_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state"),
        "edinet-pipeline-verify",
        "artifacts",
    )
    return os.path.join(base, run_id)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def build_local_fixture(input_dir):
    """$STATE_DIR/input に最小の 1 書類フィクスチャ (日別 tar + jobs.csv) を作る。"""
    tars_dir = os.path.join(input_dir, "tars")
    os.makedirs(tars_dir, exist_ok=True)

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("XBRL/PublicDoc/demo.xbrl", SAMPLE_XBRL)
    zip_bytes = zip_buf.getvalue()

    tar_path = os.path.join(tars_dir, f"{SUBMIT_DAY}.tar")
    with tarfile.open(tar_path, "w") as tf:
        info = tarfile.TarInfo(name=f"zip/{DOC_ID}.zip")
        info.size = len(zip_bytes)
        info.mtime = 0
        tf.addfile(info, io.BytesIO(zip_bytes))

    jobs_csv = os.path.join(input_dir, "jobs.csv")
    with open(jobs_csv, "w", encoding="utf-8", newline="") as f:
        f.write("doc_id,doc_type,parent_doc_id,submit_at,raw_zip_path\n")
        f.write(f"{DOC_ID},120,,{SUBMIT_AT},{RAW_ZIP_PATH}\n")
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


def main(argv=None):
    ap = argparse.ArgumentParser(description="pipeline.cli 最小ローカル変換の隔離実行")
    ap.add_argument("--run-id", required=True, help="検証 run ID（英数字と . _ -）")
    ap.add_argument("--state-dir", default=None, help="一時状態・出力ディレクトリ（完了時に削除）")
    ap.add_argument("--artifacts-dir", default=None, help="証跡保存ディレクトリ（完了後も保持）")
    args = ap.parse_args(argv)

    if not re.fullmatch(r"[A-Za-z0-9._-]+", args.run_id):
        ap.error("--run-id は英数字と . _ - のみで指定してください")

    import importlib.metadata
    import pyarrow.parquet as pq

    state_dir = os.path.abspath(args.state_dir or default_state_dir(args.run_id))
    artifacts_dir = os.path.abspath(args.artifacts_dir or default_artifacts_dir(args.run_id))
    if os.path.exists(state_dir):
        raise SystemExit(f"既存の state_dir があります: {state_dir}")
    os.makedirs(state_dir, exist_ok=True)
    os.makedirs(artifacts_dir, exist_ok=True)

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
        "fixture_doc_id": DOC_ID,
        "fixture_kind": "synthetic_minimal_xbrl_in_state_dir",
        "state_dir": state_dir,
        "artifacts_dir": artifacts_dir,
    }
    exit_code = 0
    try:
        input_dir = os.path.join(state_dir, "input")
        batch_state_dir = os.path.join(state_dir, "state")
        out_dir = os.path.join(state_dir, "out")
        tars_dir, jobs_csv = build_local_fixture(input_dir)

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

        # 期待アサーション: 数値2件のみ抽出、nil・非数値は除外
        elements = sorted((r["element"], r["value"]) for r in rows)
        assert table.num_rows == 2, f"期待 2 行に対し {table.num_rows} 行"
        assert elements == [
            ("jppfs_cor:NetSales", 1234567000.0),
            ("jppfs_cor:OperatingIncome", 234567000.0),
        ], f"想定外の抽出結果: {elements}"
        assert all(r["point_in_time"] == "as_filed" for r in rows)
        assert all(r["dimension"] == "jppfs_cor:ConsolidatedMember" for r in rows)
        assert run_summary["run"]["processed_ok"] == 1
        assert run_summary["run"]["failed"] == 0
        assert run_summary["run"]["stats_total"]["nil"] == 1
        assert run_summary["run"]["stats_total"]["non_numeric"] == 1

        # 冪等再実行（同じ state-dir で skipped_done=1、sha256 不変）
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
        evidence_path = os.path.join(artifacts_dir, "pipeline-cli-sample.json")
        with open(evidence_path, "w", encoding="utf-8") as f:
            json.dump(evidence, f, ensure_ascii=False, indent=2)
        surviving = sorted(os.listdir(artifacts_dir))
        print(json.dumps({
            "status": evidence["status"],
            "run_id": args.run_id,
            "evidence": evidence_path,
            "silver_num_rows": evidence.get("output", {}).get("silver_num_rows"),
            "silver_sha256": evidence.get("output", {}).get("silver_sha256"),
            "idempotency_ok": evidence.get("idempotency_ok"),
            "state_dir_removed": evidence["state_dir_removed"],
            "artifacts_dir_preserved": artifacts_dir,
            "surviving_artifacts": surviving,
            "error": evidence.get("error"),
        }, ensure_ascii=False, indent=2))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
