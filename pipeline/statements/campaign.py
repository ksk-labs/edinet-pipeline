"""財務諸表 JSON の全社・全年度生成キャンペーン。

段階と配置は 2026-12-12 の生成計画に従う。

- 母数は有価証券報告書（120）と訂正有価証券報告書（130）の全件。
  マニフェスト（statements/manifest.jsonl）に提出月と段階を持たせる。
  段階1は企業分（府令010、証券コードあり、XBRL あり）の全社直近年度と
  その訂正書類。段階2は
  企業分の残り、段階3はファンド分（府令030）。
- 生成は提出月単位。書類 zip は v2 raw (個別ファイルが無ければ
  包み索引から Range 取得) を優先し、無い書類は v1 日次 tar を使う。
  Silver は提出月の silver/month=<提出月>/silver.parquet を1回だけ
  読む。
- 再開判定は「マニフェスト − 台帳で完了した分」。完了は ok と
  XBRL なしの skipped。partial / failed は理由コードつきで台帳に残し、
  再実行で再試行する。書類 JSON を書いてから台帳へ記録する。
- HF への配置は書類 JSON を提出月ごとの包み
  packs/statements-doc/YYYY/MM/month.tar (部材名は従来の
  statements/doc/<提出月>/<doc_id>.json) と月次索引
  packs/index/statements-doc-YYYY-MM.jsonl へ詰め、台帳
  statements/ledger/month=<提出月>.jsonl・summary と同じコミットに
  置く。HF v2 の100万ファイル上限への対応である (2026-12-26)。
  既存包みがある月は中身を引き継いで詰め直す。集約側の読み出しは
  個別ファイルが無ければ索引から Range 取得して sha256 照合する
  (二重読み)。会社ファイル・索引・台帳の形は変えない。月次
  ジョブ内では一定件数ごとにまとめて1コミットにし、書類ごとの
  コミットはしない。
- 日次（段階4）は v2 catalog の新規書類をマニフェストへ追加し、
  当月・前月の未完了分を生成して、索引と食い違う会社だけを増分集約
  する。daily_parse の後段で毎日実行し、公開から表示までの遅れを
  取得・解析の連鎖の範囲に収める。
- 集約は台帳と書類 JSON を突き合わせ、
  statements/company/<キー先頭3文字>/<キー>.json（会社キーは全件で
  11,430件あり平坦では上限を超える。先頭3文字の最大は929件）と
  statements/index.json を決定的に再構築する。既定では ok 分だけを入れ、
  partial を含める場合は明示指定する。全社集約は会社キーで16シャードへ
  分け、各シャードが対象書類だけを取得して会社ファイルを配置し、
  最後に索引断片を統合して index.json を置く（単独ジョブでは
  書類88,070件・4.0GBの snapshot 取得が支配的で、350分上限に
  収まらなかった。2026-12-18 実測）。
"""
import argparse
import concurrent.futures
import hashlib
import json
import multiprocessing
import os
import random
import re
import shutil
import sys
import tarfile
import threading
import time
import traceback
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone

import pyarrow.parquet as pq
from huggingface_hub import CommitOperationAdd, HfApi, \
    hf_hub_download, snapshot_download
from huggingface_hub.errors import EntryNotFoundError, HfHubHTTPError

from .. import pack
from ..hf_sync import _with_retry
from ..ledger import JsonlLedger
from . import generator

V1_REPO = "Yoshi-Dai/financial-lakehouse"
V2_REPO = "Yoshi-Dai/financial-lakehouse-v2"
# v1 は既存バックフィルと同じ固定リビジョンだけを読む。索引の照合は
# ワークフロー側で SHA-256 を確認してから渡す。
V1_REVISION = "43540407ea82f792551e145598b1cf50cde6cb78"

MANIFEST_PATH = "statements/manifest.jsonl"
MANIFEST_SUMMARY_PATH = "statements/manifest-summary.json"
DOC_PATH = "statements/doc/{month}/{doc_id}.json"
LEDGER_PATH = "statements/ledger/month={month}.jsonl"
SUMMARY_PATH = "statements/ledger/month={month}.summary.json"
COMPANY_PATH = "statements/company/{shard}/{key}.json"
INDEX_PATH = "statements/index.json"
FAILURE_PATH = "statements/failure/{month}/{name}"
DIAG_PATH = "statements/diag/{month}/{name}"

TARGET_DOC_TYPES = ("120", "130")
DONE_STATUSES = ("ok", "skipped")
DEFAULT_CHECKPOINT_DOCS = 500
# HF のコミット作成レート制限は128件/時（2026-12-12 の段階1
# dispatch で 429 本文により実測確定）。同じ v2 リポジトリへは
# 日次パイプラインもコミットするため、その分として28件/時を
# 差し引き、生成キャンペーンの予算を100件/時とする。
# checkpoint 件数500は、月次ジョブの通常規模（平均677件）では
# 2コミット、最大規模（3,274件）でも7コミットに収まる件数として
# 選んだ。件数だけでは生成が速い場合に頻度が上がるため、時間
# 間隔の下限も併用する。
# 段階1の実測では、小さい月ジョブは約10分で回転し、当時は
# 最終 checkpoint と成功マーカーの2コミットを作っていた。
# 並行20では 20 * 2 * (60 / 10) = 240件/時となり、予算を大きく
# 超えて93ジョブ中30件が 429 で失敗した。成功マーカーを既定で
# 無効化すると小さいジョブは1コミットになり、回転による頻度は
# 並行数 * (60 / 10) 件/時である。予算100件/時に対して並行8なら
# 48件/時で、開始時刻の同期によるバーストと日次分の揺れを
# 吸収できる。生成の壁時計は最大月の直列分割が支配的であり、
# 並行を20から8へ下げても段階1全体の所要はほぼ変わらない。
# run の間隔下限は、並行8ジョブが連続 checkpoint しても予算を
# 超えない 8 * 3600 / 100 = 288 秒を切り上げて300秒とする
# （500件の生成自体が通常これより長く、間隔が効くのは生成が
# 速い場合の歯止めである）。aggregate は単独実行でも予算を
# 超えない 3600 / 100 = 36 秒を切り上げて45秒とする。
# aggregate のシャードは16並行のため、同じ導出で
# 16 * 3600 / 100 = 576 秒を切り上げて600秒とする。
# 並行度を変える場合はこの導出で間隔も変える。
COMMIT_BUDGET_PER_HOUR = 100
DEFAULT_CHECKPOINT_MIN_INTERVAL_SEC = 300
DEFAULT_AGGREGATE_MIN_INTERVAL_SEC = 45
DEFAULT_AGGREGATE_SHARD_MIN_INTERVAL_SEC = 600
# aggregate のシャード数。2026-12-18 実測で対象は ok 書類87,191件・
# 10,885社であり、16シャードでは1シャードあたり書類5,101〜5,825件・
# 630〜713社に分かれる（会社キーの SHA-256 剰余。均衡は実測）。
# 単独ジョブの前段306分は snapshot 取得（書類88,070件・4.0GB）が
# 支配的で、計画・構築の読み書きは標本実測の換算で約12分だった。
# シャード化で取得・構築・配置のすべてが約1/16になり、1ジョブは
# 取得約18分（単独時の約5件/秒換算）＋配置（500社/コミットで
# 最大2コミット、間隔600秒）でも1時間以内に収まる。350分上限に
# 対して6倍以上の余裕があり、書類数が数倍になっても収まる。
AGGREGATE_SHARDS = 16
# 書類・台帳ファイルの並行取得数。snapshot_download の既定8並行では
# 1ファイルごとの往復が支配的だったため、その2倍とする。
# シャードあたり約5,500件を16並行で取得する。
AGGREGATE_DOWNLOAD_WORKERS = 16
# 429 の待ち合わせ上限。制限の窓は1時間であり、retry-after は
# 最大でも約60分である。1回の待ちは窓＋余裕の65分、1回の配置
# 呼び出しでの累計待ちは90分までとする。ジョブ timeout 350分に
# 対し、最大月ジョブの生成（1,200件で約132分、2026-12-12 実測）
# と合わせても収まる範囲であり、上限を超える場合は失敗させて
# 台帳からの再開に委ねる。
RATE_LIMIT_MAX_WAIT_SEC = 65 * 60
RATE_LIMIT_MAX_TOTAL_WAIT_SEC = 90 * 60
# 診断用成功マーカーは通常運用では配置しない（ジョブごとに
# コミットを1件消費し、頻度予算を圧迫するため）。切り分けが
# 必要な場合だけ、この環境変数で明示的に有効化する。
SUCCESS_MARKER_ENV = "STATEMENTS_SUCCESS_MARKER"
_TAR_RE = re.compile(
    r"raw/edinet/year=(\d{4})/month=(\d{2})/day=(\d{2})/zip/")


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _text(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat(sep=" ", timespec="seconds")
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip()
    return text or None


def _bool(value):
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in ("1", "true", "yes", "y")


def _sec_code(value):
    text = _text(value)
    if text and text.startswith("JP:"):
        return text[3:]
    return text


def _submit_month(submit_at):
    text = _text(submit_at)
    return text[:7] if text and len(text) >= 7 else None


def _company_key(row):
    return row.get("fund_code") or row.get("edinet_code") or \
        row.get("sec_code") or row.get("doc_id")


def tar_path_of(raw_zip_path):
    """v1 索引の raw_zip_path から日次 tar の配置先を作る。"""
    if not raw_zip_path:
        return None
    match = _TAR_RE.match(raw_zip_path)
    if not match:
        return None
    year, month, day = match.groups()
    return f"raw/edinet/{year}/{month}/{day}.tar"


def _manifest_row_from_index(row):
    submit_at = _text(row.get("submit_at"))
    return {
        "doc_id": row["doc_id"],
        "submit_month": _submit_month(submit_at),
        "submit_at": submit_at,
        "doc_type": _text(row.get("doc_type")),
        "ordinance_code": _text(row.get("ordinance_code")),
        "form_code": _text(row.get("form_code")),
        "edinet_code": _text(row.get("edinet_code")),
        "fund_code": _text(row.get("fund_code")),
        "sec_code": _sec_code(row.get("code")),
        "filer_name": _text(row.get("company_name")),
        "doc_description": _text(row.get("title")),
        "period_start": _text(row.get("period_start")),
        "period_end": _text(row.get("period_end")),
        "parent_doc_id": _text(row.get("parent_doc_id")),
        "xbrl_flag": _bool(row.get("xbrl_flag")),
        "raw_zip_path": _text(row.get("raw_zip_path")),
        "accounting_standard": _text(row.get("accounting_standard")),
        "source": "v1_index",
    }


def _manifest_row_from_catalog(row):
    submit_at = _text(row.get("submitDateTime"))
    return {
        "doc_id": row["docID"],
        "submit_month": _submit_month(submit_at),
        "submit_at": submit_at,
        "doc_type": _text(row.get("docTypeCode")),
        "ordinance_code": _text(row.get("ordinanceCode")),
        "form_code": _text(row.get("formCode")),
        "edinet_code": _text(row.get("edinetCode")),
        "fund_code": _text(row.get("fundCode")),
        "sec_code": _sec_code(row.get("secCode")),
        "filer_name": _text(row.get("filerName")),
        "doc_description": _text(row.get("docDescription")),
        "period_start": _text(row.get("periodStart")),
        "period_end": _text(row.get("periodEnd")),
        "parent_doc_id": _text(row.get("parentDocID")),
        "xbrl_flag": _bool(row.get("xbrlFlag")),
        "raw_zip_path": None,
        "accounting_standard": None,
        "source": "v2_catalog",
    }


def assign_stages(rows):
    """マニフェスト行へ生成段階を付ける。

    段階1は府令010・証券コードあり・XBRL ありの有報から会社ごとに
    直近年度を選び、その書類を親とする訂正有報も含める。XBRL なしの
    有報は直近年度の候補にしないため、直近有報が XBRL なしの会社では
    XBRL ありの前年度が段階1になる。訂正の親が訂正である連鎖も、
    親を辿って段階1へ含める。訂正だけを後回しにすると直近年度の
    確定値が画面に出ないためである。ファンドは段階3、それ以外
    （府令020を含む）は段階2とする。
    """
    latest = {}
    for row in rows:
        if row.get("doc_type") != "120" or not row.get("xbrl_flag"):
            continue
        if row.get("ordinance_code") != "010" or not row.get("sec_code"):
            continue
        key = row.get("edinet_code") or row.get("sec_code")
        if not key:
            continue
        rank = (row.get("period_end") or "", row.get("submit_at") or "",
                row["doc_id"])
        if key not in latest or rank > latest[key][0]:
            latest[key] = (rank, row["doc_id"])
    stage1 = {doc_id for _rank, doc_id in latest.values()}
    # parent_doc_id が原本を指す場合も直前の訂正を指す場合も拾えるよう、
    # 追加が止まるまで連鎖を辿る。
    changed = True
    while changed:
        changed = False
        for row in rows:
            if row.get("doc_type") == "130" and \
                    row["doc_id"] not in stage1 and \
                    row.get("parent_doc_id") in stage1:
                stage1.add(row["doc_id"])
                changed = True
    for row in rows:
        if row["doc_id"] in stage1:
            row["stage"] = 1
        elif row.get("ordinance_code") == "030" or row.get("fund_code"):
            row["stage"] = 3
        else:
            row["stage"] = 2
    return rows


def build_manifest(index_rows, catalog_rows=()):
    """v1 索引と v2 catalog 台帳から対象書類マニフェストを作る。"""
    by_id = {}
    for row in index_rows:
        if _text(row.get("doc_type")) not in TARGET_DOC_TYPES:
            continue
        item = _manifest_row_from_index(row)
        by_id[item["doc_id"]] = item
    for row in catalog_rows:
        if _text(row.get("docTypeCode")) not in TARGET_DOC_TYPES:
            continue
        if not row.get("docID"):
            continue
        item = _manifest_row_from_catalog(row)
        existing = by_id.get(item["doc_id"])
        if existing is None:
            by_id[item["doc_id"]] = item
            continue
        for key, value in item.items():
            if existing.get(key) in (None, "") and value not in (None, ""):
                existing[key] = value
        existing["source"] = "v1_index+v2_catalog"
    _inherit_parent_periods(by_id)
    rows = sorted(by_id.values(),
                  key=lambda r: (r.get("submit_at") or "", r["doc_id"]))
    return assign_stages(rows)


def _inherit_parent_periods(by_id):
    """訂正書類へ親書類の期間を引き継ぐ。

    訂正書類は索引・catalog とも期間が空であるため、親を一意に
    辿れて提出者が一致する場合だけ入れ、辿れない・食い違う場合は
    null のままにする（期間を推定しない）。
    """
    for row in by_id.values():
        if row.get("period_start") and row.get("period_end"):
            continue
        seen = {row["doc_id"]}
        parent = by_id.get(row.get("parent_doc_id"))
        while parent and parent["doc_id"] not in seen:
            seen.add(parent["doc_id"])
            if row.get("edinet_code") and parent.get("edinet_code") \
                    and row["edinet_code"] != parent["edinet_code"]:
                break
            if parent.get("period_start") and parent.get("period_end"):
                if all(not row.get(k) or row[k] == parent[k]
                       for k in ("period_start", "period_end")):
                    row["period_start"] = parent["period_start"]
                    row["period_end"] = parent["period_end"]
                break
            parent = by_id.get(parent.get("parent_doc_id"))


def manifest_summary(rows):
    return {
        "generated_at": _now(),
        "generator_version": generator.GENERATOR_VERSION,
        "documents": len(rows),
        "xbrl_documents": sum(1 for r in rows if r.get("xbrl_flag")),
        "without_xbrl": sum(1 for r in rows if not r.get("xbrl_flag")),
        "by_stage": dict(sorted(Counter(
            str(r.get("stage")) for r in rows).items())),
        "by_doc_type": dict(sorted(Counter(
            r.get("doc_type") or "" for r in rows).items())),
        "by_ordinance": dict(sorted(Counter(
            r.get("ordinance_code") or "" for r in rows).items())),
        "submit_months": sorted({r["submit_month"] for r in rows
                                  if r.get("submit_month")}),
        # 提出月が取れない行はどの月次ジョブでも処理されないため、
        # 件数を要約へ明示して無音で残さない。
        "without_submit_month": sum(
            1 for r in rows if not r.get("submit_month")),
        "without_submit_month_doc_ids": [
            r["doc_id"] for r in rows if not r.get("submit_month")][:20],
    }


def catalog_meta(row):
    """マニフェスト行を生成器が読む catalog 形式へ写す。"""
    return {
        "docID": row["doc_id"],
        "edinetCode": row.get("edinet_code"),
        "secCode": row.get("sec_code"),
        "filerName": row.get("filer_name"),
        "fundCode": row.get("fund_code"),
        "docTypeCode": row.get("doc_type"),
        "docDescription": row.get("doc_description"),
        "periodStart": row.get("period_start"),
        "periodEnd": row.get("period_end"),
        "submitDateTime": row.get("submit_at"),
        "parentDocID": row.get("parent_doc_id"),
    }


def write_json(path, value):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(value, fh, ensure_ascii=False, separators=(",", ":"))
        fh.write("\n")
    os.replace(tmp, path)


def write_jsonl(path, rows):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def read_jsonl(path, strict=False):
    """JSONL を読む。

    台帳は壊れた行を「記録なし」として再生成側へ倒せるため既定では
    読み飛ばす。マニフェストや catalog のように、行を落とすと対象
    書類が無音で外れる入力は strict=True で例外にする。
    """
    rows = []
    if not path or not os.path.exists(path):
        return rows
    with open(path, encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except ValueError:
                if strict:
                    raise ValueError(
                        f"JSONL の壊れた行があります: {path}:{lineno}")
                continue
    return rows


def latest_ledger_entries(entries):
    """台帳行から doc_id ごとの最新状態を作る。"""
    latest = {}
    for entry in entries:
        doc_id = entry.get("doc_id")
        if not doc_id:
            continue
        rank = (entry.get("processed_at") or entry.get("generated_at") or "",
                entry.get("generator_version") or "")
        if doc_id not in latest or rank >= latest[doc_id][0]:
            latest[doc_id] = (rank, entry)
    return {doc_id: entry for doc_id, (_rank, entry) in latest.items()}


def pending_rows(rows, ledger_entries, stage=0, doc_ids=None,
                 max_docs=None):
    """再開判定を通った未完了行を返す。

    ok / skipped は飛ばす。ただし ok は生成器の版が現行と一致する
    場合だけ完了とし、生成器を直した後の旧版 ok は再生成する
    （版混在の防止）。doc_ids 明示時は完了判定と stage フィルタの
    両方を迂回する明示再実行とする。
    """
    latest = latest_ledger_entries(ledger_entries)
    wanted = set(doc_ids or ())
    pending = []
    for row in rows:
        if wanted:
            if row["doc_id"] not in wanted:
                continue
        else:
            if stage and row.get("stage") != stage:
                continue
            entry = latest.get(row["doc_id"])
            if entry and entry.get("status") == "skipped":
                continue
            if entry and entry.get("status") == "ok" and \
                    entry.get("generator_version") == \
                    generator.GENERATOR_VERSION:
                continue
        pending.append(row)
    pending.sort(key=lambda r: (r.get("submit_at") or "", r["doc_id"]))
    if max_docs:
        pending = pending[:max_docs]
    return pending


def _download_or_none(repo_id, filename, local_dir, revision=None):
    try:
        return _with_retry(
            f"download {filename}",
            lambda: hf_hub_download(
                repo_id=repo_id, filename=filename, repo_type="dataset",
                revision=revision, local_dir=local_dir))
    except EntryNotFoundError:
        return None


_LAST_PUBLISH_AT = None

# HF が「変更なし」のコミットを拒否するときの本文の目印。実文言は
# ログ経路の制約で未確認のため、想定しうる言い回しを列挙する。
_NO_CHANGES_MARKERS = (
    "no files have been modified",
    "no changes",
    "not modified",
    "no modifications",
    "nothing to commit",
)


def _is_no_changes_error(exc):
    """HF の「変更なし」拒否かどうかを、状態コードと本文の両方で判定する。

    create_commit がサーバー側で成立した後に接続が切れると、再試行は
    同一内容のコミットになり、HF は変更なしとして 400 系で拒否する。
    配置自体は済んでいるため成功として扱うが、無関係な 400 を
    握りつぶさないよう、本文に変更なしの目印がある場合に限る。
    """
    if not isinstance(exc, HfHubHTTPError):
        return False
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status is None:
        status = getattr(exc, "status_code", None)
    if status is None or not 400 <= status < 500:
        return False
    text = " ".join(
        part for part in (str(exc), getattr(exc, "server_message", None))
        if part).lower()
    return any(marker in text for marker in _NO_CHANGES_MARKERS)


def _http_status(exc):
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status is None:
        status = getattr(exc, "status_code", None)
    return status


# 429 本文の再試行案内。実文言は 2026-12-12 の失敗記録で確認した
# "You can retry this action in 32 minutes." である。秒表記と
# Retry-After ヘッダも取得できる形で拾う。
_RETRY_AFTER_TEXT_RE = re.compile(
    r"retry (?:this action )?in (\d+)\s*(minutes?|seconds?)",
    re.IGNORECASE)


def _retry_after_sec(exc):
    """429 応答から再試行までの待ち秒数を取る。取れなければ None。"""
    headers = getattr(getattr(exc, "response", None), "headers", None) or {}
    raw = None
    for key, value in headers.items():
        if key.lower() == "retry-after":
            raw = value
            break
    if raw is not None:
        try:
            return max(0.0, float(raw))
        except (TypeError, ValueError):
            pass
    text = " ".join(
        part for part in (str(exc), getattr(exc, "server_message", None))
        if part)
    match = _RETRY_AFTER_TEXT_RE.search(text)
    if match:
        amount = int(match.group(1))
        return float(amount * 60 if match.group(2).lower().startswith("m")
                     else amount)
    return None


def _with_commit_retry(what, fn):
    """HF コミット作成を、429 の待ち合わせつきで再試行する。

    通常の一時失敗（5xx・接続エラー）は既存の _with_retry と同じ
    指数バックオフで扱う。429 は制限の窓が1時間であり短い
    バックオフでは解けないため、応答の retry-after に基づいて
    待ってから再試行する。待ちには上限を設け（1回65分・累計
    90分）、超える場合は例外を伝播させて台帳からの再開に委ねる。
    同時に待った並行ジョブが一斉に再試行して再び上限へ当たる
    ことを避けるため、待ちへ最大180秒の揺らぎを加える。
    hf_sync 側の共通経路は日次パイプラインと共有するため変えず、
    待ち合わせは statements 側に閉じる。
    """
    delays = (5, 15, 30, 60, 120)
    attempt = 0
    waited_total = 0.0
    while True:
        try:
            return fn()
        except Exception as exc:
            if _http_status(exc) == 429:
                wait = _retry_after_sec(exc)
                if wait is None:
                    # 案内が取れない場合は窓の残りを推定できないため、
                    # 既定として窓の半分を待つ。
                    wait = 30 * 60.0
                wait += random.uniform(0, 180)
                if (wait > RATE_LIMIT_MAX_WAIT_SEC
                        or waited_total + wait
                        > RATE_LIMIT_MAX_TOTAL_WAIT_SEC):
                    print(f"{what}: rate limit wait {wait:.0f}s exceeds "
                          f"cap, giving up: {exc!r}", file=sys.stderr)
                    raise
                print(f"{what}: rate limited (429), waiting "
                      f"{wait:.0f}s before retry: {exc!r}",
                      file=sys.stderr)
                time.sleep(wait)
                waited_total += wait
                continue
            status = _http_status(exc)
            retryable = (status is not None and status >= 500) or \
                (status is None and isinstance(exc, OSError))
            if attempt >= len(delays) or not retryable:
                raise
            print(f"{what}: retry {attempt + 1} after error: {exc!r}",
                  file=sys.stderr)
            time.sleep(delays[attempt])
            attempt += 1


def _commit_operations(operations, message, api, min_interval_sec=0):
    """操作列を HF へ1コミットで配置する。

    min_interval_sec は同一プロセス内のコミット間隔の下限。HF の
    コミット作成レート制限（約128件/時）に対する時間基準の歯止めで、
    生成が速い場合でも頻度が上限を超えないようにする。429 の
    待ち合わせは _with_commit_retry が担う。

    配置は冪等に扱う。コミット成立後の接続切断に対する再試行が
    「変更なし」で拒否された場合は、配置済みとして成功を返す。
    """
    global _LAST_PUBLISH_AT
    if not operations:
        return None
    if min_interval_sec and _LAST_PUBLISH_AT is not None:
        wait = min_interval_sec - (time.monotonic() - _LAST_PUBLISH_AT)
        if wait > 0:
            time.sleep(wait)
    try:
        result = _with_commit_retry(
            "statements commit",
            lambda: api.create_commit(
                repo_id=V2_REPO, repo_type="dataset",
                operations=operations, commit_message=message))
    except HfHubHTTPError as exc:
        if not _is_no_changes_error(exc):
            raise
        print(f"statements commit: already published, no changes: {exc!r}",
              file=sys.stderr)
        result = None
    _LAST_PUBLISH_AT = time.monotonic()
    return result


def publish_files(files, message, api=None, min_interval_sec=0):
    """(配置先, ローカルパス) の列を HF へ1コミットで置く。"""
    operations = [CommitOperationAdd(path_in_repo=path,
                                     path_or_fileobj=local)
                  for path, local in files]
    return _commit_operations(operations, message, api or HfApi(),
                              min_interval_sec)


def _pack_index_rows(kind, month, work_dir, revision=None, cache=None,
                     lock=None):
    """包み索引を path -> 行で返す。索引が無ければ空。

    cache は (kind, month, revision) -> 行辞書。並行取得では lock で
    索引の取得だけを直列化し、同じ索引を重ねて落とさない。
    """
    key = (kind, month, revision)
    if cache is not None and key in cache:
        return cache[key]
    if lock is not None:
        with lock:
            return _pack_index_rows(kind, month, work_dir,
                                    revision=revision, cache=cache)
    local = _download_or_none(
        V2_REPO, pack.index_path(kind, month),
        os.path.join(work_dir, "downloads"), revision=revision)
    rows = {}
    if local:
        with open(local, "rb") as fh:
            rows = {r["path"]: r for r in pack.parse_index(fh.read())}
    if cache is not None:
        cache[key] = rows
    return rows


def _fetch_packed_body(kind, month, path, work_dir, revision=None,
                       cache=None, lock=None):
    """包み索引から部材を Range 取得し sha256 照合して返す。

    索引・部材が無ければ None。照合不一致は例外にする (欠けた
    入力として黙って進めない)。
    """
    row = _pack_index_rows(kind, month, work_dir, revision=revision,
                           cache=cache, lock=lock).get(path)
    if row is None:
        return None
    return pack.fetch_member(
        V2_REPO, row, revision=revision,
        token=os.environ.get("HF_TOKEN") or None)


def _fill_missing_docs(missing, local_root, work_dir, revision=None):
    """個別ファイルで取れなかった書類 JSON を包みから補い、残りを返す。

    補えた分は local_root 配下の従来配置へ書き、集約側の読み出し
    (入力ディレクトリ走査) は変えない。
    """
    cache = {}
    remaining = []
    for path in missing:
        parts = path.split("/")
        month = parts[2] if len(parts) >= 4 else None
        body = _fetch_packed_body(
            "statements-doc", month, path, work_dir,
            revision=revision, cache=cache) if month else None
        if body is None:
            remaining.append(path)
            continue
        dest = os.path.join(local_root, path)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "wb") as fh:
            fh.write(body)
    return remaining


def _remote_existing(api, paths):
    """paths のうち遠隔に実在するものの集合を返す。"""
    infos = _with_retry(
        "get_paths_info",
        lambda: api.get_paths_info(V2_REPO, paths, repo_type="dataset"))
    return {info.path for info in infos}


def fetch_catalog_rows(work_dir):
    """v2 catalog 台帳の全行を読む。直近書類の補完に使う。"""
    local_dir = os.path.join(work_dir, "catalog-snapshot")
    _with_retry(
        "catalog snapshot",
        lambda: snapshot_download(
            repo_id=V2_REPO, repo_type="dataset", local_dir=local_dir,
            allow_patterns=["catalog/month=*/ledger.jsonl"]))
    rows = []
    for root, _dirs, files in os.walk(local_dir):
        for name in sorted(files):
            if name == "ledger.jsonl":
                rows.extend(read_jsonl(os.path.join(root, name), strict=True))
    return rows


def load_catalog_dir(path):
    rows = []
    for root, _dirs, files in os.walk(path):
        for name in sorted(files):
            if name.endswith(".jsonl"):
                rows.extend(read_jsonl(os.path.join(root, name), strict=True))
    return rows


def load_silver_by_doc(path, wanted=None):
    """Silver parquet を doc_id ごとの行列へ分ける。"""
    table = pq.read_table(path)
    wanted = set(wanted) if wanted is not None else None
    grouped = defaultdict(list)
    for row in table.to_pylist():
        doc_id = row.get("doc_id")
        if wanted is not None and doc_id not in wanted:
            continue
        grouped[doc_id].append({
            "element": row.get("element"),
            "context_start": _text(row.get("context_start")),
            "context_end": _text(row.get("context_end")),
            "dimension": row.get("dimension") or "",
            "value": row.get("value"),
            "unit": row.get("unit"),
        })
    return dict(grouped)


def fetch_pdf_index(rows, api=None):
    """提出日ごとの PDF 実在一覧を1回ずつ取得する。

    一覧取得は HfApi.list_repo_tree を使い、tree API のページングを
    ライブラリ側で辿らせる（繁忙日でも切り捨てない）。取得に失敗した
    日は pdf_url が付かない劣化になるため、黙って空集合にせず
    標準エラーへ理由を出す。提出日ごとに最大31回の取得が月次ジョブ
    ごとに発生し、20ジョブ並行では未認証 API 取得が集中する点は
    作業記録に残す。
    """
    index = {}
    dates = sorted({(r.get("submit_at") or "")[:10].replace("-", "/")
                    for r in rows if r.get("submit_at")})
    api = api or HfApi()
    for day in dates:
        try:
            items = api.list_repo_tree(
                V2_REPO, path_in_repo=f"raw/edinet/{day}/pdf",
                repo_type="dataset", recursive=False)
            index[day] = {item.path.rsplit("/", 1)[-1] for item in items
                          if getattr(item, "path", "").endswith(".pdf")}
        except Exception as exc:
            print(f"warning: PDF 実在確認に失敗しました {day}: "
                  f"{type(exc).__name__}: {exc}", file=sys.stderr)
            index[day] = set()
    return index


_SILVER_BY_DOC = {}
_WORKER_SLOT = 0


def _init_worker(counter):
    """プロセスプールのワーカーへ安定したスロット番号を割り当てる。

    arelle webcache を worker-<slot> で分けることで、actions/cache から
    復元した前回ジョブのキャッシュを今回も使えるようにする
    （pid で分けると復元分が使われない）。
    """
    global _WORKER_SLOT
    with counter.get_lock():
        _WORKER_SLOT = counter.value
        counter.value += 1


def _ledger_entry(row, status, reasons, started, **extra):
    entry = {
        "doc_id": row["doc_id"],
        "submit_month": row.get("submit_month"),
        "stage": row.get("stage"),
        "status": status,
        "reasons": list(reasons),
        "generator_version": generator.GENERATOR_VERSION,
        "processed_at": _now(),
        "elapsed_sec": round(time.perf_counter() - started, 3),
    }
    entry.update(extra)
    return entry


def _generate_one(task):
    """1書類を生成する。失敗は月次ジョブを落とさず理由コードで返す。

    configure・zip コピー・生成・出力書き込みのすべてを隔離し、
    書類ごとの作業ディレクトリ（zip 写しと抽出ツリー）は成否に
    かかわらず消す。書類 JSON は out_dir 側に残るため、checkpoint
    前に消しても成果物は失われない。
    """
    row, zip_path, work_dir, out_dir, webcache, pdf_index = task
    started = time.perf_counter()
    doc_id = row["doc_id"]
    doc_workspace = os.path.join(work_dir, "docs", doc_id)
    try:
        silver_rows = _SILVER_BY_DOC.get(doc_id) or []
        if not silver_rows:
            return _ledger_entry(row, "failed", ["E_SILVER_MISSING"],
                                 started)
        try:
            generator.configure(
                doc_workspace,
                webcache=os.path.join(webcache,
                                      f"worker-{_WORKER_SLOT}"),
                pdf_index=pdf_index)
        except Exception as exc:
            return _ledger_entry(
                row, "failed",
                [f"E_WORKSPACE:{type(exc).__name__}:{exc}"], started,
                traceback=traceback.format_exc()[-1500:])
        dest_zip = os.path.join(doc_workspace, "zips", f"{doc_id}.zip")
        try:
            if os.path.abspath(zip_path) != os.path.abspath(dest_zip):
                shutil.copyfile(zip_path, dest_zip)
        except FileNotFoundError as exc:
            return _ledger_entry(
                row, "failed", [f"E_ZIP_MISSING:{exc}"], started)
        except Exception as exc:
            return _ledger_entry(
                row, "failed",
                [f"E_ZIP_COPY:{type(exc).__name__}:{exc}"], started,
                traceback=traceback.format_exc()[-1500:])
        try:
            doc, stats, status, reasons = generator.build(
                doc_id, {doc_id: catalog_meta(row)}, silver_rows)
        except FileNotFoundError as exc:
            return _ledger_entry(
                row, "failed", [f"E_ZIP_MISSING:{exc}"], started)
        except Exception as exc:
            return _ledger_entry(
                row, "failed",
                [f"E_EXCEPTION:{type(exc).__name__}:{exc}"], started,
                traceback=traceback.format_exc()[-1500:])
        out_path = os.path.join(out_dir, "doc", row["submit_month"],
                                f"{doc_id}.json")
        try:
            write_json(out_path, doc)
            with open(out_path, "rb") as fh:
                payload = fh.read()
        except Exception as exc:
            return _ledger_entry(
                row, "failed",
                [f"E_OUTPUT_WRITE:{type(exc).__name__}:{exc}"], started,
                traceback=traceback.format_exc()[-1500:])
        return _ledger_entry(
            row, status, reasons, started,
            statements=sorted(
                f"{s['kind']}/{s['basis']}"
                + ("(textblock)" if s.get("source") == "textblock" else "")
                for s in doc.get("statements", [])),
            # 提出者未開示は書類JSONのセグメント表にだけ記録されて
            # いたため、台帳集計では常に0件に見えていた。台帳へも
            # 記録し、集計で確定できるようにする。
            reconciliation_undisclosed=any(
                s.get("reconciliation_undisclosed")
                for s in doc.get("segments", [])),
            reconciliation_undisclosed_metrics=sorted({
                el for s in doc.get("segments", [])
                for el in s.get("reconciliation_undisclosed_metrics")
                or []}),
            filled=stats,
            bytes=len(payload),
            sha256=hashlib.sha256(payload).hexdigest(),
            local_path=out_path)
    finally:
        shutil.rmtree(doc_workspace, ignore_errors=True)


def _direct_zip_path(row):
    day = (row.get("submit_at") or "")[:10].replace("-", "/")
    if len(day) != 10:
        return None
    return f"raw/edinet/{day}/zip/{row['doc_id']}.zip"


def _acquire_direct(row, work_dir, index_cache=None, index_lock=None):
    """v2 raw の zip を取得する。失敗は理由コードで返し伝播させない。

    個別ファイルが無ければ包み索引から Range 取得する (二重読み)。
    どちらも一次情報である。
    """
    filename = _direct_zip_path(row)
    if not filename:
        return None, "E_ZIP_PATH_MISSING"
    local_dir = os.path.join(work_dir, "downloads")
    try:
        path = _download_or_none(V2_REPO, filename, local_dir)
        dest = os.path.join(work_dir, "zips", f"{row['doc_id']}.zip")
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if path:
            # downloads 側に写しを残さないよう移動する。
            shutil.move(path, dest)
            return dest, "v2_raw"
        parts = filename.split("/")
        body = _fetch_packed_body(
            "raw", f"{parts[2]}-{parts[3]}", filename, work_dir,
            cache=index_cache, lock=index_lock)
        if body is None:
            return None, "E_ZIP_MISSING:v2_raw"
        with open(dest, "wb") as fh:
            fh.write(body)
        return dest, "v2_raw_pack"
    except Exception as exc:
        return None, f"E_ZIP_ACQUIRE:{type(exc).__name__}:{exc}"


def _submit_tar_path(row):
    """提出日から v1 日次 tar の配置先を組み立てる。"""
    day = (row.get("submit_at") or "")[:10].replace("-", "/")
    return f"raw/edinet/{day}.tar" if len(day) == 10 else None


def _acquire_tar_group(rows, tar_path, work_dir):
    """日次 tar を1回取得し、必要な zip だけを取り出す。

    tar の取得・展開の失敗はグループ全体を落とさず、書類ごとに
    理由コードで返す。
    tar 内の対象は zip/ 配下の項目だけに限る（同名ファイルの後勝ちを
    防ぐ）。
    """
    local_dir = os.path.join(work_dir, "downloads")
    found = {}
    tar_local = None
    try:
        tar_local = _download_or_none(
            V1_REPO, tar_path, local_dir, revision=V1_REVISION)
    except Exception as exc:
        print(f"warning: tar 取得に失敗しました {tar_path}: "
              f"{type(exc).__name__}: {exc}", file=sys.stderr)
    if tar_local:
        wanted = {r["doc_id"] for r in rows}
        try:
            with tarfile.open(tar_local) as tf:
                for member in tf.getmembers():
                    parts = member.name.replace(chr(92), "/").split("/")
                    if "zip" not in parts[:-1]:
                        continue
                    base = parts[-1]
                    doc_id = base[:-4] if base.endswith(".zip") else None
                    if doc_id not in wanted or not member.isfile() \
                            or doc_id in found:
                        continue
                    dest = os.path.join(work_dir, "zips",
                                        f"{doc_id}.zip")
                    try:
                        os.makedirs(os.path.dirname(dest), exist_ok=True)
                        src = tf.extractfile(member)
                        if src is None:
                            continue
                        with src, open(dest, "wb") as fh:
                            shutil.copyfileobj(src, fh)
                    except Exception as exc:
                        print(f"warning: tar 内 zip の取り出しに失敗"
                              f"しました {doc_id}: "
                              f"{type(exc).__name__}: {exc}",
                              file=sys.stderr)
                        continue
                    found[doc_id] = (dest, "v1_tar")
        except Exception as exc:
            print(f"warning: tar 展開に失敗しました {tar_path}: "
                  f"{type(exc).__name__}: {exc}", file=sys.stderr)
        finally:
            try:
                os.remove(tar_local)
            except OSError:
                pass
    for row in rows:
        if row["doc_id"] not in found:
            found[row["doc_id"]] = (None, "E_ZIP_MISSING:v1_tar+v2_raw")
    return found


def acquire_zips(rows, work_dir, zip_dir=None):
    """対象書類の zip を取得し doc_id -> (path, source/reason) を返す。

    v2 raw の個別 zip (EDINET API から取得した一次情報) を優先し、
    無い書類だけ v1 日次 tar (二次情報) へフォールバックする。
    再取得が進むほど一次情報で生成される。
    """
    acquired = {}
    pending = []
    for row in rows:
        doc_id = row["doc_id"]
        if zip_dir:
            local = os.path.join(zip_dir, f"{doc_id}.zip")
            if os.path.exists(local):
                acquired[doc_id] = (local, "local")
                continue
        pending.append(row)
    index_cache, index_lock = {}, threading.Lock()
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futures = {pool.submit(_acquire_direct, row, work_dir,
                               index_cache, index_lock):
                   row["doc_id"] for row in pending}
        for future in concurrent.futures.as_completed(futures):
            doc_id = futures[future]
            try:
                acquired[doc_id] = future.result()
            except Exception as exc:
                acquired[doc_id] = (
                    None, f"E_ZIP_ACQUIRE:{type(exc).__name__}:{exc}")
    tar_groups = defaultdict(list)
    for row in pending:
        if acquired[row["doc_id"]] == (None, "E_ZIP_MISSING:v2_raw"):
            tar_path = tar_path_of(row.get("raw_zip_path")) \
                or _submit_tar_path(row)
            if tar_path:
                tar_groups[tar_path].append(row)
    for tar_path in sorted(tar_groups):
        acquired.update(_acquire_tar_group(
            tar_groups[tar_path], tar_path, work_dir))
    return acquired

def _merge_ledger_file(path, remote_entries):
    """ローカル台帳とリモート台帳の履歴を統合して書き戻す。"""
    entries = read_jsonl(path)
    seen = {json.dumps(e, ensure_ascii=False, sort_keys=True)
            for e in entries}
    for entry in remote_entries:
        key = json.dumps(entry, ensure_ascii=False, sort_keys=True)
        if key not in seen:
            entries.append(entry)
            seen.add(key)
    entries.sort(key=lambda e: (
        e.get("processed_at") or e.get("generated_at") or "",
        e.get("doc_id") or ""))
    write_jsonl(path, entries)
    return entries


def _run_summary(month, stage, target, pending, entries, started,
                 silver_sha256=None):
    latest = latest_ledger_entries(entries)
    target_ids = {r["doc_id"] for r in target}
    status_counts = Counter(
        latest[d].get("status") for d in target_ids if d in latest)
    reason_counts = Counter()
    for doc_id in target_ids:
        entry = latest.get(doc_id)
        if not entry:
            continue
        for reason in entry.get("reasons") or []:
            reason_counts[str(reason).split(":", 1)[0]] += 1
    return {
        "month": month,
        "stage": stage,
        "generator_version": generator.GENERATOR_VERSION,
        "updated_at": _now(),
        "elapsed_sec": round(time.perf_counter() - started, 3),
        "target_documents": len(target),
        "pending_at_start": len(pending),
        "status_counts": dict(sorted(status_counts.items())),
        "reconciliation_undisclosed_documents": sum(
            1 for d in target_ids
            if latest.get(d, {}).get("reconciliation_undisclosed")
            or latest.get(d, {}).get(
                "reconciliation_undisclosed_metrics")),
        "reconciliation_undisclosed_metrics": sum(
            len(latest.get(d, {}).get(
                "reconciliation_undisclosed_metrics") or [])
            for d in target_ids),
        "unprocessed": len(target_ids - set(latest)),
        "reason_counts": dict(sorted(reason_counts.items())),
        # Silver 入力の版を記録し、再開をまたいだ入力変化を検出できる
        # ようにする（台帳の sha256 は出力側の照合である）。
        "silver_sha256": silver_sha256,
    }


def run_month(month, stage=0, work_dir="work/statements", out_dir=None,
              manifest_file=None, silver_file=None, zip_dir=None,
              workers=3, max_docs=None, doc_ids=None, upload=False,
              fetch_ledger=True, checkpoint_docs=DEFAULT_CHECKPOINT_DOCS,
              checkpoint_min_interval_sec=
              DEFAULT_CHECKPOINT_MIN_INTERVAL_SEC,
              pdf_index=None, api=None):
    """提出月1か月分の未完了書類を生成する。"""
    global _SILVER_BY_DOC
    started = time.perf_counter()
    work_dir = os.path.abspath(work_dir)
    out_dir = os.path.abspath(out_dir or os.path.join(work_dir, "out",
                                                      "statements"))
    os.makedirs(work_dir, exist_ok=True)
    os.makedirs(os.path.join(out_dir, "ledger"), exist_ok=True)

    if not manifest_file:
        manifest_file = _download_or_none(
            V2_REPO, MANIFEST_PATH, os.path.join(work_dir, "downloads"))
        if not manifest_file:
            raise FileNotFoundError(
                f"{MANIFEST_PATH} がありません。先に manifest を実行して"
                "ください")
    manifest = [r for r in read_jsonl(manifest_file, strict=True)
                if r.get("submit_month") == month]
    if not manifest:
        raise ValueError(f"マニフェストに提出月 {month} の書類がありません")
    if doc_ids:
        # 明示再実行は stage フィルタも迂回する（pending_rows と同じ扱い）。
        wanted = set(doc_ids)
        target = [r for r in manifest if r["doc_id"] in wanted]
    else:
        target = [r for r in manifest
                  if not stage or r.get("stage") == stage]
    if not target:
        raise ValueError(
            f"提出月 {month}・段階 {stage} の対象書類がありません")

    ledger_local = os.path.join(out_dir, "ledger", f"month={month}.jsonl")
    remote_entries = []
    if fetch_ledger:
        remote = _download_or_none(
            V2_REPO, LEDGER_PATH.format(month=month),
            os.path.join(work_dir, "downloads"))
        if remote:
            remote_entries = read_jsonl(remote)
    entries = _merge_ledger_file(ledger_local, remote_entries)
    ledger = JsonlLedger(ledger_local, lambda e: e.get("doc_id"))
    pending = pending_rows(manifest, entries, stage=stage,
                           doc_ids=doc_ids, max_docs=max_docs)

    unpublished = []
    processed_since_checkpoint = 0
    last_checkpoint_at = None
    silver_sha256 = None
    # 月次包みの部材 (path -> ローカルパス) と既存索引行。最初の
    # checkpoint で既存包み・索引を引き継ぎ、以後は積み上げる。
    pack_members = None
    pack_index_state = []

    def checkpoint(force=False):
        nonlocal processed_since_checkpoint, last_checkpoint_at
        nonlocal pack_members, pack_index_state, api
        if not upload:
            return
        if not force and processed_since_checkpoint < checkpoint_docs:
            return
        if not unpublished and processed_since_checkpoint == 0:
            return
        if last_checkpoint_at is not None and checkpoint_min_interval_sec:
            wait = checkpoint_min_interval_sec - \
                (time.monotonic() - last_checkpoint_at)
            if wait > 0:
                if not force:
                    # 生成を止めず、次回の記録時にまとめて配置する。
                    return
                time.sleep(wait)
        summary = _run_summary(month, stage, target, pending,
                               read_jsonl(ledger_local), started,
                               silver_sha256=silver_sha256)
        summary_local = os.path.join(
            out_dir, "ledger", f"month={month}.summary.json")
        write_json(summary_local, summary)
        files = []
        if unpublished:
            # 書類 JSON は個別配置でなく月次包み＋索引で置く。台帳・
            # summary と同じコミットであり、包みが無いのに台帳だけ
            # ok になる状態は作らない。
            pack_repo_path = pack.pack_path("statements-doc", month)
            index_repo_path = pack.index_path("statements-doc", month)
            if pack_members is None:
                api = api or HfApi()
                existing = _remote_existing(
                    api, [pack_repo_path, index_repo_path])
                carried = {}
                if pack_repo_path in existing:
                    local = _download_or_none(
                        V2_REPO, pack_repo_path,
                        os.path.join(work_dir, "downloads"))
                    if not local:
                        # 一覧にある包みを取得できないまま新規分だけで
                        # 上書きすると既存部材を失う。
                        raise RuntimeError(
                            "existing pack listed but not downloadable: "
                            f"{pack_repo_path}")
                    carried = pack.extract_pack_file(
                        local, os.path.join(work_dir, "pack-existing",
                                            month))
                if index_repo_path in existing:
                    local = _download_or_none(
                        V2_REPO, index_repo_path,
                        os.path.join(work_dir, "downloads"))
                    if not local:
                        raise RuntimeError(
                            "existing pack index listed but not "
                            f"downloadable: {index_repo_path}")
                    with open(local, "rb") as fh:
                        pack_index_state = pack.parse_index(fh.read())
                # 取得がすべて済んでから引き継ぎ済みとする。失敗時に
                # 空のまま進むと既存部材を上書きで失う。
                pack_members = carried
            for doc_id, path in unpublished:
                pack_members[DOC_PATH.format(month=month,
                                             doc_id=doc_id)] = path
            pack_local = os.path.join(
                out_dir, "pack", f"statements-doc-{month}.tar")
            rows = pack.build_pack_file(pack_members, pack_repo_path,
                                        pack_local)
            if not pack.verify_pack_file(pack_local, rows):
                raise RuntimeError(f"pack verify failed: {pack_repo_path}")
            pack_index_state = pack.merge_index(pack_index_state, rows)
            index_local = os.path.join(
                out_dir, "pack", f"statements-doc-{month}.jsonl")
            os.makedirs(os.path.dirname(index_local), exist_ok=True)
            with open(index_local, "wb") as fh:
                fh.write(pack.index_bytes(pack_index_state))
            files.append((pack_repo_path, pack_local))
            files.append((index_repo_path, index_local))
        files.append((LEDGER_PATH.format(month=month), ledger_local))
        files.append((SUMMARY_PATH.format(month=month), summary_local))
        publish_files(
            files,
            f"statements: {month} stage={stage} "
            f"{len(unpublished)} documents",
            api=api)
        unpublished.clear()
        processed_since_checkpoint = 0
        last_checkpoint_at = time.monotonic()

    def record(entry):
        nonlocal processed_since_checkpoint
        local_path = entry.pop("local_path", None)
        if silver_sha256:
            entry["silver_sha256"] = silver_sha256
        ledger.append(entry)
        if local_path:
            unpublished.append((entry["doc_id"], local_path))
        processed_since_checkpoint += 1
        checkpoint()

    generatable = []
    for row in pending:
        if not row.get("xbrl_flag"):
            record(_ledger_entry(row, "skipped", ["XBRL_MISSING"],
                                 time.perf_counter()))
        else:
            generatable.append(row)

    if generatable:
        if not silver_file:
            silver_file = _download_or_none(
                V2_REPO, f"silver/month={month}/silver.parquet",
                os.path.join(work_dir, "downloads"))
        if not silver_file or not os.path.exists(silver_file):
            for row in generatable:
                record(_ledger_entry(
                    row, "failed", ["E_SILVER_MONTH_MISSING"],
                    time.perf_counter()))
        else:
            with open(silver_file, "rb") as fh:
                silver_sha256 = hashlib.sha256(fh.read()).hexdigest()
            _SILVER_BY_DOC = load_silver_by_doc(
                silver_file, wanted={r["doc_id"] for r in generatable})
            if pdf_index is None:
                pdf_index = fetch_pdf_index(generatable)
            acquired = acquire_zips(generatable, work_dir, zip_dir=zip_dir)
            tasks = []
            for row in generatable:
                zip_path, source = acquired.get(
                    row["doc_id"], (None, "E_ZIP_MISSING"))
                if not zip_path:
                    reason = source if str(source).startswith("E_") \
                        else f"E_ZIP_MISSING:{source}"
                    record(_ledger_entry(
                        row, "failed", [reason], time.perf_counter()))
                else:
                    tasks.append((row, zip_path, work_dir, out_dir,
                                  os.path.join(work_dir, "webcache"),
                                  pdf_index, source))
            def finish(task, entry):
                entry["source_zip"] = task[6]
                record(entry)
                # 取得した zip は書類ごとに消し、月次ジョブの終わりまで
                # 残さない。zip_dir 指定のローカル写しは消さない。
                if task[6] != "local":
                    try:
                        os.remove(task[1])
                    except OSError:
                        pass

            if workers <= 1:
                for task in tasks:
                    finish(task, _generate_one(task[:6]))
            else:
                ctx = multiprocessing.get_context("fork")
                counter = ctx.Value("i", 0)
                with concurrent.futures.ProcessPoolExecutor(
                        max_workers=workers, mp_context=ctx,
                        initializer=_init_worker,
                        initargs=(counter,)) as pool:
                    futures = {pool.submit(_generate_one, task[:6]): task
                               for task in tasks}
                    for future in concurrent.futures.as_completed(futures):
                        task = futures[future]
                        try:
                            entry = future.result()
                        except Exception as exc:
                            entry = _ledger_entry(
                                task[0], "failed",
                                [f"E_WORKER_EXCEPTION:"
                                 f"{type(exc).__name__}:{exc}"],
                                time.perf_counter(),
                                traceback=traceback.format_exc()[-1500:])
                        finish(task, entry)
    checkpoint(force=True)
    summary = _run_summary(month, stage, target, pending,
                           read_jsonl(ledger_local), started,
                           silver_sha256=silver_sha256)
    summary_local = os.path.join(out_dir, "ledger",
                                 f"month={month}.summary.json")
    write_json(summary_local, summary)
    summary["ledger_path"] = ledger_local
    summary["summary_path"] = summary_local
    summary["out_dir"] = out_dir
    return summary


def run_manifest(index_file, work_dir="work/statements", out_dir=None,
                 catalog_dir=None, fetch_catalog=False, upload=False,
                 api=None):
    """全対象書類のマニフェストを作る。"""
    work_dir = os.path.abspath(work_dir)
    out_dir = os.path.abspath(out_dir or os.path.join(work_dir, "out",
                                                      "statements"))
    os.makedirs(work_dir, exist_ok=True)
    index_rows = pq.read_table(index_file).to_pylist()
    catalog_rows = []
    if catalog_dir:
        catalog_rows.extend(load_catalog_dir(catalog_dir))
    if fetch_catalog:
        catalog_rows.extend(fetch_catalog_rows(work_dir))
    rows = build_manifest(index_rows, catalog_rows)
    summary = manifest_summary(rows)
    manifest_local = os.path.join(out_dir, "manifest.jsonl")
    summary_local = os.path.join(out_dir, "manifest-summary.json")
    write_jsonl(manifest_local, rows)
    write_json(summary_local, summary)
    if upload:
        publish_files(
            [(MANIFEST_PATH, manifest_local),
             (MANIFEST_SUMMARY_PATH, summary_local)],
            f"statements: manifest {len(rows)} documents", api=api)
    summary["manifest_path"] = manifest_local
    summary["summary_path"] = summary_local
    return summary


def _merged_company_fields(row, doc, doc_id):
    """会社キーの材料を合流する。None は相手側の値を上書きしない。

    マニフェスト側を正とし、欠けている項目だけ書類 JSON で補う。
    旧版生成器の書類 JSON に fund_code が無くても、マニフェストの
    fund_code で集約され、複数ファンドが提出者単位で混ざらない。
    """
    merged = {"doc_id": doc_id}
    for field in ("fund_code", "edinet_code", "sec_code", "filer_name"):
        merged[field] = row.get(field) or doc.get(field)
    return merged


def _index_document(entry, doc, sha256):
    return {
        "doc_id": doc.get("doc_id"),
        "parent_doc_id": doc.get("parent_doc_id"),
        "doc_type": doc.get("doc_type"),
        "period_start": doc.get("period", {}).get("start"),
        "period_end": doc.get("period", {}).get("end"),
        "submit_at": doc.get("submit_at"),
        "generated_at": entry.get("processed_at"),
        "status": entry.get("status"),
        "reasons": entry.get("reasons") or [],
        "sha256": sha256,
    }


def _aggregate_shard(key, shards):
    """会社キーから集約シャード番号を決定的に決める。"""
    return int(hashlib.sha256(key.encode()).hexdigest()[:8], 16) % shards


def _generated_at(entries):
    """集約成果物の generated_at。入力だけで決まる値にする。

    実行時刻を入れると再実行のたびに全会社ファイルが変わり、
    配置済み判定ができず途中失敗からの再開で全量を再配置する。
    対象書類の台帳 processed_at の最大値なら、入力が同じ限り
    内容が一致し、既存ファイルのハッシュ比較で配置を飛ばせる。
    """
    return max((e.get("processed_at") or "" for e in entries),
               default="") or None


def aggregate_documents(manifest_rows, ledger_entries, documents,
                        include_partial=False):
    """台帳と書類 JSON から会社ファイルと索引の中身を作る。

    documents は doc_id -> (書類 JSON, sha256)。台帳で対象なのに
    書類 JSON が無い、または sha256 が合わない場合は例外にして、
    欠けた集約を公開しない。マニフェストに無い台帳書類は対象外とし、
    件数を索引へ記録する（マニフェスト再生成で外れた書類を会社
    ファイルへ残し続けないため）。
    """
    manifest = {r["doc_id"]: r for r in manifest_rows}
    latest = latest_ledger_entries(ledger_entries)
    included_statuses = ("ok", "partial") if include_partial else ("ok",)
    by_company = defaultdict(list)
    missing = []
    mismatched = []
    orphan_excluded = []
    for doc_id, entry in sorted(latest.items()):
        if entry.get("status") not in included_statuses:
            continue
        if doc_id not in manifest:
            orphan_excluded.append(doc_id)
            continue
        if doc_id not in documents:
            missing.append(doc_id)
            continue
        doc, sha256 = documents[doc_id]
        if entry.get("sha256") and entry["sha256"] != sha256:
            mismatched.append(doc_id)
            continue
        row = manifest[doc_id]
        fields = _merged_company_fields(row, doc, doc_id)
        by_company[_company_key(fields)].append(
            (row, entry, doc, sha256, fields))
    if missing or mismatched:
        raise ValueError(
            f"集約対象の書類 JSON が不足または不一致です: "
            f"missing={missing[:20]} mismatched={mismatched[:20]}")

    companies = {}
    index_companies = {}
    included_entries = []
    for key in sorted(by_company):
        items = sorted(
            by_company[key],
            key=lambda x: (x[2].get("period", {}).get("end") or
                           x[0].get("period_end") or "",
                           x[2].get("submit_at") or "",
                           x[2].get("doc_id") or ""))
        included_entries.extend(entry for _r, entry, _d, _s, _f in items)
        latest_fields = items[-1][4]
        companies[key] = {
            "schema_version": 1,
            "company_key": key,
            "edinet_code": latest_fields.get("edinet_code"),
            "fund_code": latest_fields.get("fund_code"),
            "sec_code": latest_fields.get("sec_code"),
            "filer_name": latest_fields.get("filer_name"),
            "generated_at": _generated_at(
                [entry for _r, entry, _d, _s, _f in items]),
            "documents": [doc for _row, _entry, doc, _sha, _f in items],
        }
        index_companies[key] = {
            "company_key": key,
            "edinet_code": latest_fields.get("edinet_code"),
            "fund_code": latest_fields.get("fund_code"),
            "sec_code": latest_fields.get("sec_code"),
            "filer_name": latest_fields.get("filer_name"),
            "documents": [_index_document(entry, doc, sha256)
                          for _row, entry, doc, sha256, _f in items],
        }
    index = {
        "schema_version": 1,
        "generated_at": _generated_at(included_entries),
        "include_partial": include_partial,
        "orphan_excluded": len(orphan_excluded),
        "companies": index_companies,
    }
    return companies, index


def _load_manifest_ledger(input_dir):
    manifest_rows = read_jsonl(
        os.path.join(input_dir, "manifest.jsonl"), strict=True)
    entries = []
    ledger_dir = os.path.join(input_dir, "ledger")
    if os.path.isdir(ledger_dir):
        for name in sorted(os.listdir(ledger_dir)):
            if name.endswith(".jsonl"):
                entries.extend(read_jsonl(os.path.join(ledger_dir, name)))
    return manifest_rows, entries


def _aggregate_targets(manifest_rows, ledger_entries,
                       include_partial=False, shard=None,
                       shards=AGGREGATE_SHARDS):
    """集約対象書類を (doc_id -> (マニフェスト行, 台帳行)) で返す。

    シャード指定時はマニフェスト行の会社キーで振り分ける。書類
    JSON 側のコードで最終会社キーが変わる書類は、振り分け先の
    シャードで検出して索引統合側へ回す（run_aggregate 参照）ため、
    ここでの振り分けは取得範囲の決定だけに使う。マニフェストに
    無い台帳書類はシャードによらず orphan として数える。
    """
    manifest = {r["doc_id"]: r for r in manifest_rows}
    latest = latest_ledger_entries(ledger_entries)
    included_statuses = ("ok", "partial") if include_partial else ("ok",)
    targets = {}
    orphan_excluded = []
    for doc_id, entry in sorted(latest.items()):
        if entry.get("status") not in included_statuses:
            continue
        if doc_id not in manifest:
            orphan_excluded.append(doc_id)
            continue
        row = manifest[doc_id]
        if shard is not None and \
                _aggregate_shard(_company_key(row), shards) != shard:
            continue
        targets[doc_id] = (row, entry)
    return targets, orphan_excluded


def _aggregate_plan(input_dir, include_partial=False, shard=None,
                    shards=AGGREGATE_SHARDS):
    """集約対象を1書類ずつ検証し、会社ごとのメタデータだけを保持する。

    全書類 JSON をメモリへ載せないための前段。書類本体は会社ごとに
    書き出す段階で改めて1件ずつ読む。
    """
    manifest_rows, entries = _load_manifest_ledger(input_dir)
    targets, orphan_excluded = _aggregate_targets(
        manifest_rows, entries, include_partial=include_partial,
        shard=shard, shards=shards)
    by_company = defaultdict(list)
    missing = []
    mismatched = []
    for doc_id, (row, entry) in sorted(targets.items()):
        path = os.path.join(input_dir, "doc", row["submit_month"],
                            f"{doc_id}.json")
        if not os.path.exists(path):
            missing.append(doc_id)
            continue
        with open(path, "rb") as fh:
            payload = fh.read()
        sha256 = hashlib.sha256(payload).hexdigest()
        if entry.get("sha256") and entry["sha256"] != sha256:
            mismatched.append(doc_id)
            continue
        doc = json.loads(payload.decode("utf-8"))
        fields = _merged_company_fields(row, doc, doc_id)
        by_company[_company_key(fields)].append({
            "doc_id": doc_id,
            "path": path,
            "sha256": sha256,
            "entry": entry,
            "fields": fields,
            "sort_key": (doc.get("period", {}).get("end") or
                         row.get("period_end") or "",
                         doc.get("submit_at") or "", doc_id),
            "index_document": _index_document(entry, doc, sha256),
        })
    if missing or mismatched:
        raise ValueError(
            f"集約対象の書類 JSON が不足または不一致です: "
            f"missing={missing[:20]} mismatched={mismatched[:20]}")
    return by_company, orphan_excluded


def _download_repo_files(paths, local_dir, revision=None):
    """HF のファイル列を並行取得し、無かったパス列を返す。

    snapshot_download はリポジトリ全体のツリー列挙から始まるため、
    対象が決まっている集約では使わない（2026-12-18 実測で、
    台帳130件だけの snapshot でも7分以上ファイルが落ちてこなかった）。
    """
    def one(path):
        try:
            _with_retry(
                f"download {path}",
                lambda: hf_hub_download(
                    repo_id=V2_REPO, filename=path, repo_type="dataset",
                    revision=revision, local_dir=local_dir))
            return None
        except EntryNotFoundError:
            return path

    with concurrent.futures.ThreadPoolExecutor(
            max_workers=AGGREGATE_DOWNLOAD_WORKERS) as executor:
        return [path for path in executor.map(one, paths) if path]


def _fetch_manifest_ledger(work_dir, api=None, revision=None):
    """マニフェストと台帳を固定リビジョンで取得する。

    シャード間で入力が食い違わないよう、リビジョンを1つに固定して
    全取得に使う。未指定なら現在の HEAD を固定する。
    """
    api = api or HfApi()
    if revision is None:
        revision = _with_retry(
            "repo info",
            lambda: api.repo_info(V2_REPO, repo_type="dataset")).sha
    local_dir = os.path.join(work_dir, "aggregate-input")
    ledger_paths = sorted(
        item.path for item in _with_retry(
            "ledger tree",
            lambda: list(api.list_repo_tree(
                V2_REPO, path_in_repo="statements/ledger",
                repo_type="dataset", revision=revision)))
        if item.path.endswith(".jsonl"))
    missing = _download_repo_files(
        [MANIFEST_PATH] + ledger_paths, local_dir, revision=revision)
    if missing:
        raise FileNotFoundError(
            f"集約入力が取得できません: {missing[:20]}")
    input_dir = os.path.join(local_dir, "statements")
    manifest_rows, entries = _load_manifest_ledger(input_dir)
    return input_dir, revision, manifest_rows, entries


def _fetch_aggregate_input(work_dir, include_partial=False, shard=None,
                           shards=AGGREGATE_SHARDS, api=None,
                           revision=None):
    """集約入力を取得する。書類は対象シャード分だけ落とす。"""
    input_dir, revision, manifest_rows, entries = \
        _fetch_manifest_ledger(work_dir, api=api, revision=revision)
    targets, _orphan = _aggregate_targets(
        manifest_rows, entries, include_partial=include_partial,
        shard=shard, shards=shards)
    doc_paths = [DOC_PATH.format(month=row["submit_month"], doc_id=doc_id)
                 for doc_id, (row, _entry) in sorted(targets.items())]
    missing = _download_repo_files(
        doc_paths, os.path.join(work_dir, "aggregate-input"),
        revision=revision)
    if missing:
        # 個別ファイルが無い分は包み索引から補う (二重読み)。
        missing = _fill_missing_docs(
            missing, os.path.join(work_dir, "aggregate-input"),
            work_dir, revision=revision)
    if missing:
        missing_ids = [path.rsplit("/", 1)[-1][:-len(".json")]
                       for path in missing]
        raise ValueError(
            f"集約対象の書類 JSON が不足または不一致です: "
            f"missing={missing_ids[:20]} mismatched=[]")
    return input_dir, revision


def _remote_hashes(api, revision=None):
    """配置済み会社ファイルと索引のハッシュを path -> (blob, sha256)。

    取得に失敗した場合は空を返し、全量配置へ倒す（内容は決定的な
    ため、同一内容の再配置は HF 側の変更なし拒否でも吸収される）。
    """
    try:
        items = list(api.list_repo_tree(
            V2_REPO, path_in_repo="statements/company",
            repo_type="dataset", recursive=True, revision=revision))
        items += list(api.get_paths_info(
            V2_REPO, [INDEX_PATH], repo_type="dataset",
            revision=revision))
    except Exception as exc:
        print(f"warning: 配置済みハッシュを取得できませんでした: "
              f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return {}
    hashes = {}
    for item in items:
        lfs = getattr(item, "lfs", None)
        sha256 = lfs.get("sha256") if isinstance(lfs, dict) else \
            getattr(lfs, "sha256", None)
        hashes[item.path] = (getattr(item, "blob_id", None), sha256)
    return hashes


def _already_published(local, remote):
    """ローカルファイルが配置済み内容と一致するか。"""
    if not remote:
        return False
    blob_id, sha256 = remote
    with open(local, "rb") as fh:
        payload = fh.read()
    if sha256:
        return hashlib.sha256(payload).hexdigest() == sha256
    if not blob_id:
        return False
    header = b"blob " + str(len(payload)).encode() + b"\0"
    return hashlib.sha1(header + payload).hexdigest() == blob_id


def _publish_changed(files, message, api, publish_chunk,
                     publish_min_interval_sec, remote_hashes):
    """配置済みと一致するファイルを除いて配置し、配置件数を返す。"""
    changed = [(path, local) for path, local in files
               if not _already_published(local, remote_hashes.get(path))]
    for start in range(0, len(changed), publish_chunk):
        chunk = changed[start:start + publish_chunk]
        text = message if len(files) == 1 else \
            f"{message} {start + 1}-{start + len(chunk)} of {len(changed)}"
        publish_files(chunk, text, api=api,
                      min_interval_sec=publish_min_interval_sec)
    return len(changed)


def run_aggregate(work_dir="work/statements", input_dir=None,
                  out_dir=None, include_partial=False, upload=False,
                  publish_chunk=250,
                  publish_min_interval_sec=
                  DEFAULT_AGGREGATE_MIN_INTERVAL_SEC,
                  shard=None, shards=AGGREGATE_SHARDS, revision=None,
                  api=None):
    """書類 JSON 群から会社ファイルと索引を再構築する。

    shard 指定時は、そのシャードの会社ファイルだけを配置し、索引は
    断片ファイル（index-fragment-<shard>.json）へ書く。索引の統合は
    run_aggregate_index が担う。書類 JSON 側のコードで最終会社キーが
    別シャードになる書類は配置せず、断片の foreign へ記録して統合側
    で会社を完成させる（全書類はちょうど1シャードで検証されるため、
    foreign の列挙は完全である）。
    書類本体は会社単位で逐次読み、全量をメモリへ載せない。
    """
    if shard is not None and not 0 <= shard < shards:
        raise ValueError(f"shard は 0..{shards - 1} で指定してください: "
                         f"{shard}")
    work_dir = os.path.abspath(work_dir)
    out_dir = os.path.abspath(out_dir or os.path.join(work_dir, "out",
                                                      "statements"))
    os.makedirs(work_dir, exist_ok=True)
    if not input_dir:
        input_dir, revision = _fetch_aggregate_input(
            work_dir, include_partial=include_partial, shard=shard,
            shards=shards, api=api, revision=revision)
    by_company, orphan_excluded = _aggregate_plan(
        input_dir, include_partial=include_partial, shard=shard,
        shards=shards)
    files = []
    index_companies = {}
    foreign = []
    documents_count = 0
    examined_entries = []
    for key in sorted(by_company):
        items = sorted(by_company[key], key=lambda x: x["sort_key"])
        documents_count += len(items)
        examined_entries.extend(item["entry"] for item in items)
        if shard is not None and _aggregate_shard(key, shards) != shard:
            foreign.extend({"company_key": key, "doc_id": item["doc_id"]}
                           for item in items)
            continue
        docs = []
        for item in items:
            with open(item["path"], encoding="utf-8") as fh:
                docs.append(json.load(fh))
        latest_fields = items[-1]["fields"]
        company = {
            "schema_version": 1,
            "company_key": key,
            "edinet_code": latest_fields.get("edinet_code"),
            "fund_code": latest_fields.get("fund_code"),
            "sec_code": latest_fields.get("sec_code"),
            "filer_name": latest_fields.get("filer_name"),
            "generated_at": _generated_at(
                [item["entry"] for item in items]),
            "documents": docs,
        }
        local = os.path.join(out_dir, "company", key[:3], f"{key}.json")
        write_json(local, company)
        files.append((COMPANY_PATH.format(shard=key[:3], key=key), local))
        index_companies[key] = {
            "company_key": key,
            "edinet_code": latest_fields.get("edinet_code"),
            "fund_code": latest_fields.get("fund_code"),
            "sec_code": latest_fields.get("sec_code"),
            "filer_name": latest_fields.get("filer_name"),
            "documents": [item["index_document"] for item in items],
        }
    result = {
        "companies": len(index_companies),
        "examined_companies": len(by_company),
        "changed_companies": len(files),
        "documents": documents_count,
        "foreign_documents": len(foreign),
        "orphan_excluded": len(orphan_excluded),
        "include_partial": include_partial,
        "shard": shard,
        "shards": shards,
        "revision": revision,
        "out_dir": out_dir,
    }
    index_local = None
    if shard is not None:
        fragment = {
            "schema_version": 1,
            "shard": shard,
            "shards": shards,
            "revision": revision,
            "include_partial": include_partial,
            "orphan_excluded": len(orphan_excluded),
            "generated_at": _generated_at(examined_entries),
            "companies": index_companies,
            "foreign": sorted(foreign, key=lambda x: x["doc_id"]),
        }
        fragment_local = os.path.join(
            out_dir, f"index-fragment-{shard}.json")
        write_json(fragment_local, fragment)
        result["fragment_path"] = fragment_local
    else:
        index = {
            "schema_version": 1,
            "generated_at": _generated_at(examined_entries),
            "include_partial": include_partial,
            "orphan_excluded": len(orphan_excluded),
            "companies": index_companies,
        }
        index_local = os.path.join(out_dir, "index.json")
        write_json(index_local, index)
        result["index_path"] = index_local
    if upload:
        api = api or HfApi()
        remote_hashes = _remote_hashes(api, revision=revision)
        result["changed_companies"] = _publish_changed(
            files, "statements: aggregate companies", api, publish_chunk,
            publish_min_interval_sec, remote_hashes)
        if index_local:
            result["index_changed"] = bool(_publish_changed(
                [(INDEX_PATH, index_local)], "statements: aggregate index",
                api, 1, publish_min_interval_sec, remote_hashes))
    return result


def run_aggregate_index(fragment_dir, work_dir="work/statements",
                        input_dir=None, out_dir=None, upload=False,
                        publish_chunk=250,
                        publish_min_interval_sec=
                        DEFAULT_AGGREGATE_MIN_INTERVAL_SEC,
                        revision=None, api=None):
    """シャード索引断片を統合し、index.json を配置する。

    断片の欠け・重複・入力条件（シャード数、include_partial、
    orphan 件数、リビジョン）の不一致は例外にして、欠けた索引を
    公開しない。foreign 書類がある会社は、その会社の全書類を
    取得し直して会社ファイルを完成させてから索引へ入れる。
    """
    work_dir = os.path.abspath(work_dir)
    out_dir = os.path.abspath(out_dir or os.path.join(work_dir, "out",
                                                      "statements"))
    os.makedirs(work_dir, exist_ok=True)
    fragments = []
    for root, _dirs, names in os.walk(fragment_dir):
        for name in sorted(names):
            if re.fullmatch(r"index-fragment-\d+\.json", name):
                with open(os.path.join(root, name),
                          encoding="utf-8") as fh:
                    fragments.append(json.load(fh))
    if not fragments:
        raise ValueError(f"索引断片がありません: {fragment_dir}")
    shards = fragments[0]["shards"]
    if sorted(f["shard"] for f in fragments) != list(range(shards)):
        raise ValueError(
            f"索引断片のシャードが揃っていません: "
            f"{sorted(f['shard'] for f in fragments)} / {shards}")
    for field in ("shards", "include_partial", "orphan_excluded",
                  "revision"):
        if len({f.get(field) for f in fragments}) != 1:
            raise ValueError(f"索引断片の {field} が一致しません")
    fragment_revision = fragments[0].get("revision")
    if revision and fragment_revision and revision != fragment_revision:
        raise ValueError("索引断片のリビジョンと指定が一致しません")
    revision = revision or fragment_revision
    include_partial = fragments[0]["include_partial"]
    companies = {}
    foreign = []
    for fragment in fragments:
        for key, company in fragment["companies"].items():
            if key in companies:
                raise ValueError(f"索引断片で会社が重複しています: {key}")
            companies[key] = company
        foreign.extend(fragment.get("foreign") or [])
    if len({x["doc_id"] for x in foreign}) != len(foreign):
        raise ValueError("索引断片の foreign 書類が重複しています")
    generated_at = max(
        (f.get("generated_at") or "" for f in fragments), default="") \
        or None
    files = []
    if foreign:
        affected = sorted({x["company_key"] for x in foreign})
        doc_ids = {key: {d["doc_id"] for d in
                         companies.get(key, {}).get("documents", [])}
                   for key in affected}
        for item in foreign:
            doc_ids[item["company_key"]].add(item["doc_id"])
        wanted = sorted({doc_id for ids in doc_ids.values()
                         for doc_id in ids})
        fetched = not input_dir
        if input_dir:
            manifest_rows, entries = _load_manifest_ledger(input_dir)
        else:
            input_dir, revision, manifest_rows, entries = \
                _fetch_manifest_ledger(work_dir, api=api,
                                       revision=revision)
        manifest = {r["doc_id"]: r for r in manifest_rows}
        doc_paths = {}
        for doc_id in wanted:
            row = manifest.get(doc_id)
            if row is None:
                raise ValueError(
                    f"foreign 書類がマニフェストにありません: {doc_id}")
            doc_paths[doc_id] = DOC_PATH.format(
                month=row["submit_month"], doc_id=doc_id)
        if fetched:
            missing = _download_repo_files(
                sorted(doc_paths.values()),
                os.path.dirname(os.path.abspath(input_dir)),
                revision=revision)
            if missing:
                missing = _fill_missing_docs(
                    missing, os.path.dirname(os.path.abspath(input_dir)),
                    work_dir, revision=revision)
            if missing:
                raise ValueError(
                    f"集約対象の書類 JSON が不足または不一致です: "
                    f"missing={missing[:20]} mismatched=[]")
        documents = {}
        for doc_id in wanted:
            row = manifest[doc_id]
            path = os.path.join(input_dir, "doc", row["submit_month"],
                                f"{doc_id}.json")
            if not os.path.exists(path):
                raise ValueError(
                    f"集約対象の書類 JSON が不足または不一致です: "
                    f"missing=[{doc_id!r}] mismatched=[]")
            with open(path, "rb") as fh:
                payload = fh.read()
            documents[doc_id] = (
                json.loads(payload.decode("utf-8")),
                hashlib.sha256(payload).hexdigest())
        rebuilt, sub_index = aggregate_documents(
            [manifest[doc_id] for doc_id in wanted], entries, documents,
            include_partial=include_partial)
        if sorted(rebuilt) != affected:
            raise ValueError(
                f"foreign 会社の再構築結果が一致しません: "
                f"{sorted(rebuilt)} / {affected}")
        for key in affected:
            local = os.path.join(out_dir, "company", key[:3],
                                 f"{key}.json")
            write_json(local, rebuilt[key])
            files.append((COMPANY_PATH.format(shard=key[:3], key=key),
                          local))
            companies[key] = sub_index["companies"][key]
        generated_at = max(generated_at or "",
                           sub_index.get("generated_at") or "") or None
    index = {
        "schema_version": 1,
        "generated_at": generated_at,
        "include_partial": include_partial,
        "orphan_excluded": fragments[0]["orphan_excluded"],
        "companies": {key: companies[key] for key in sorted(companies)},
    }
    index_local = os.path.join(out_dir, "index.json")
    write_json(index_local, index)
    result = {
        "companies": len(companies),
        "changed_companies": len(files),
        "documents": sum(len(c["documents"])
                         for c in companies.values()),
        "foreign_documents": len(foreign),
        "orphan_excluded": index["orphan_excluded"],
        "include_partial": include_partial,
        "shards": shards,
        "revision": revision,
        "index_path": index_local,
        "out_dir": out_dir,
    }
    if upload:
        api = api or HfApi()
        remote_hashes = _remote_hashes(api, revision=revision)
        result["changed_companies"] = _publish_changed(
            files, "statements: aggregate companies", api, publish_chunk,
            publish_min_interval_sec, remote_hashes)
        result["index_changed"] = bool(_publish_changed(
            [(INDEX_PATH, index_local)], "statements: aggregate index",
            api, 1, publish_min_interval_sec, remote_hashes))
    return result


# --- 段階4 日次差分 ---

def merge_catalog_into_manifest(existing_rows, catalog_rows):
    """既存マニフェストへ catalog の新規書類だけを追加する。

    日次取得で増えた書類の入口である。既存行は書き換えず（v1 索引
    由来の raw_zip_path 等を保つ）、新規行だけを catalog から作る。
    段階は全体で付け直すため、新しい有報が段階1になり前年度は
    段階2へ移る。生成済み書類の再生成判定は台帳の版で行うため、
    段階の付け直しで完了分が再生成されることはない。
    戻り値は (行列, 追加した doc_id 列)。
    """
    by_id = {r["doc_id"]: dict(r) for r in existing_rows}
    added = []
    for row in catalog_rows:
        if _text(row.get("docTypeCode")) not in TARGET_DOC_TYPES:
            continue
        if not row.get("docID") or row["docID"] in by_id:
            continue
        item = _manifest_row_from_catalog(row)
        by_id[item["doc_id"]] = item
        added.append(item["doc_id"])
    if not added:
        return list(existing_rows), []
    _inherit_parent_periods(by_id)
    rows = sorted(by_id.values(),
                  key=lambda r: (r.get("submit_at") or "", r["doc_id"]))
    return assign_stages(rows), sorted(added)


def daily_months(today=None):
    """日次生成の対象提出月（前月と当月、JST）。

    取得は前日分まで、解析はその後段であるため、新規書類の提出月は
    当月か前月に限られる。前月分を含めることで、月替わり直後の
    取りこぼしと partial / failed の再試行も同じ連鎖で回収する。
    それより古い partial は源泉側の理由で残るものが大半であり、
    毎日再試行しても結果は変わらないため対象にしない。
    """
    if today is None:
        today = datetime.now(timezone(timedelta(hours=9))).date()
    previous = (today.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    return [previous, today.strftime("%Y-%m")]


def _stale_companies(manifest_rows, ledger_entries, index):
    """索引に未反映の ok 書類を持つ会社キーの集合。

    台帳で ok なのに索引の書類一覧に無い、または sha256 が食い違う
    書類があれば、その会社を増分集約の対象にする。前回の日次が
    生成後・集約前に落ちても、翌日の実行がここで回収する。
    """
    rows = {r["doc_id"]: r for r in manifest_rows}
    indexed = {doc["doc_id"]: doc.get("sha256")
               for company in (index or {}).get("companies", {}).values()
               for doc in company.get("documents", [])}
    stale = set()
    for doc_id, entry in latest_ledger_entries(ledger_entries).items():
        if entry.get("status") != "ok" or doc_id not in rows:
            continue
        if indexed.get(doc_id) != entry.get("sha256"):
            stale.add(_company_key(rows[doc_id]))
    return stale


def _download_ledger_entries(months, work_dir):
    entries = []
    for month in sorted(set(months)):
        remote = _download_or_none(
            V2_REPO, LEDGER_PATH.format(month=month),
            os.path.join(work_dir, "downloads"))
        if remote:
            entries.extend(read_jsonl(remote))
    return entries


def _rebuild_companies(keys, manifest_rows, work_dir, out_dir,
                       local_doc_dir=None, api=None):
    """指定会社だけ会社ファイルと索引断片を再構築する。"""
    rows = [r for r in manifest_rows if _company_key(r) in keys]
    entries = _download_ledger_entries(
        [r["submit_month"] for r in rows if r.get("submit_month")],
        work_dir)
    latest = latest_ledger_entries(entries)
    documents = {}
    index_cache = {}
    for row in rows:
        entry = latest.get(row["doc_id"])
        if not entry or entry.get("status") != "ok":
            continue
        doc_path = DOC_PATH.format(month=row["submit_month"],
                                   doc_id=row["doc_id"])
        local = os.path.join(local_doc_dir, row["submit_month"],
                             f"{row['doc_id']}.json") \
            if local_doc_dir else None
        if not local or not os.path.exists(local):
            local = _download_or_none(
                V2_REPO, doc_path, os.path.join(work_dir, "downloads"))
        if local:
            with open(local, "rb") as fh:
                payload = fh.read()
        else:
            # 個別ファイルが無ければ包み索引から補う (二重読み)。
            payload = _fetch_packed_body(
                "statements-doc", row["submit_month"], doc_path,
                work_dir, cache=index_cache)
        if payload is None:
            raise FileNotFoundError(
                f"集約対象の書類 JSON がありません: {row['doc_id']}")
        documents[row["doc_id"]] = (
            json.loads(payload.decode("utf-8")),
            hashlib.sha256(payload).hexdigest())
    companies, sub_index = aggregate_documents(rows, entries, documents)
    files = []
    for key in sorted(companies):
        local = os.path.join(out_dir, "company", key[:3], f"{key}.json")
        write_json(local, companies[key])
        files.append((COMPANY_PATH.format(shard=key[:3], key=key), local))
    return files, sub_index["companies"]


def run_daily(work_dir="work/statements", out_dir=None, months=None,
              workers=3, upload=False, dry_run=False, manifest_file=None,
              catalog_dir=None, fetch_catalog=True, api=None):
    """段階4 日次差分。新規書類の追加・生成・増分集約を1回で行う。

    失敗は例外としてジョブを落とし、翌日の実行が台帳と索引の
    食い違いから回収する（生成済みは台帳で飛ばし、未集約は
    _stale_companies が拾う）。dry_run は対象の列挙だけで、
    生成も配置もしない。
    """
    work_dir = os.path.abspath(work_dir)
    out_dir = os.path.abspath(out_dir or os.path.join(work_dir, "out",
                                                      "statements"))
    os.makedirs(work_dir, exist_ok=True)
    months = months or daily_months()
    if not manifest_file:
        manifest_file = _download_or_none(
            V2_REPO, MANIFEST_PATH, os.path.join(work_dir, "downloads"))
        if not manifest_file:
            raise FileNotFoundError(
                f"{MANIFEST_PATH} がありません。先に manifest を実行して"
                "ください")
    existing = read_jsonl(manifest_file, strict=True)
    catalog_rows = []
    if catalog_dir:
        catalog_rows.extend(load_catalog_dir(catalog_dir))
    if fetch_catalog:
        catalog_rows.extend(fetch_catalog_rows(work_dir))
    rows, added = merge_catalog_into_manifest(existing, catalog_rows)
    # 取得・解析が1か月超止まると、追加書類の提出月が前月より古く
    # なる。その月も生成・増分集約の対象へ合流させ、取りこぼしを
    # 自動回収する（古い partial の毎日再試行はしない）。
    added_ids = set(added)
    months = sorted(set(months) | {
        r["submit_month"] for r in rows
        if r["doc_id"] in added_ids and r.get("submit_month")})
    result = {"months": months, "added_documents": len(added),
              "added_doc_ids": added[:20], "dry_run": dry_run}
    manifest_local = os.path.join(out_dir, "manifest.jsonl")
    write_jsonl(manifest_local, rows)
    if added and upload and not dry_run:
        summary_local = os.path.join(out_dir, "manifest-summary.json")
        write_json(summary_local, manifest_summary(rows))
        publish_files(
            [(MANIFEST_PATH, manifest_local),
             (MANIFEST_SUMMARY_PATH, summary_local)],
            f"statements: daily manifest +{len(added)} documents",
            api=api)
    month_rows = {m: [r for r in rows if r.get("submit_month") == m]
                  for m in months}
    if dry_run:
        result["pending"] = {}
        for month in months:
            entries = _download_ledger_entries([month], work_dir)
            result["pending"][month] = len(pending_rows(
                month_rows[month], entries))
        return result
    result["runs"] = {}
    for month in months:
        if not month_rows[month]:
            continue
        summary = run_month(month, stage=0, work_dir=work_dir,
                            out_dir=out_dir,
                            manifest_file=manifest_local,
                            workers=workers, upload=upload, api=api)
        result["runs"][month] = {
            "pending_at_start": summary["pending_at_start"],
            "status_counts": summary["status_counts"],
            "reason_counts": summary["reason_counts"],
        }
    index_file = _download_or_none(
        V2_REPO, INDEX_PATH, os.path.join(work_dir, "downloads"))
    if not index_file:
        # 索引が無い状態では増分集約の前提が崩れるため、全量集約で
        # 作り直す（通常運用では起きない）。
        result["aggregate"] = run_aggregate(
            work_dir=work_dir, out_dir=out_dir, upload=upload, api=api)
        return result
    with open(index_file, encoding="utf-8") as fh:
        index = json.load(fh)
    entries = _download_ledger_entries(months, work_dir)
    # 生成直後の台帳はローカル out 側が最新であるため、そちらを
    # 後ろに重ねて最新判定へ反映する。
    for month in months:
        local_ledger = os.path.join(out_dir, "ledger",
                                    f"month={month}.jsonl")
        if os.path.exists(local_ledger):
            entries.extend(read_jsonl(local_ledger))
    stale = _stale_companies(rows, entries, index)
    result["stale_companies"] = sorted(stale)
    if stale:
        files, companies = _rebuild_companies(
            stale, rows, work_dir, out_dir,
            local_doc_dir=os.path.join(out_dir, "doc"), api=api)
        index.setdefault("companies", {}).update(companies)
        index["generated_at"] = _now()
        index_local = os.path.join(out_dir, "index.json")
        write_json(index_local, index)
        files.append((INDEX_PATH, index_local))
        if upload:
            for start in range(0, len(files), 250):
                publish_files(
                    files[start:start + 250],
                    "statements: daily aggregate "
                    f"{len(stale)} companies",
                    api=api,
                    min_interval_sec=DEFAULT_AGGREGATE_MIN_INTERVAL_SEC)
    return result


def _positive_int(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("1以上で指定してください")
    return number


def _non_negative_float(value):
    number = float(value)
    if number < 0:
        raise argparse.ArgumentTypeError("0以上で指定してください")
    return number


_SECRET_PATTERNS = (
    # HF トークンの形。例外本文へ混ざっても記録に残さない。
    re.compile(r"hf_[A-Za-z0-9]{10,}"),
    # Authorization ヘッダの値。
    re.compile(r"(?i)(authorization\s*[:=]\s*(?:bearer\s+)?)\S+"),
)


def _redact_secrets(text):
    """失敗記録へ秘密が混ざらないよう伏せる。

    環境変数 HF_TOKEN の実値が本文に現れた場合はそのまま置換し、
    トークンの形をした文字列と Authorization の値も伏せる。
    """
    token = os.environ.get("HF_TOKEN")
    if token:
        text = text.replace(token, "[redacted]")
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(
            lambda m: (m.group(1) + "[redacted]")
            if m.lastindex else "[redacted]", text)
    return text


def _write_failure_record(work_dir, exc):
    """例外のトレースバックを作業ディレクトリへ残す。

    ジョブのログ本文を取得できない経路があるため、失敗の実物を
    成果物（artifact）へ載せられる形でファイルに書く。書き出しに
    失敗しても元の例外を隠さないよう、ここでは例外を伝播させない。
    戻り値は書いたファイルのパスで、書けなかった場合は None。
    """
    try:
        os.makedirs(work_dir, exist_ok=True)
        path = os.path.join(work_dir, "failure.txt")
        header = (f"failed_at: {datetime.now(timezone.utc).isoformat()}\n"
                  f"exception: {type(exc).__name__}: {exc}\n\n")
        body = "".join(traceback.format_exception(
            type(exc), exc, exc.__traceback__))
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(_redact_secrets(header + body))
        print(f"failure record written: {path}", file=sys.stderr)
        return path
    except Exception as write_exc:  # noqa: BLE001 元の例外を隠さない
        print(f"failure record could not be written: {write_exc!r}",
              file=sys.stderr)
        return None


def _command_target(args):
    if args.command == "run":
        return args.month
    if args.command == "aggregate" and getattr(args, "shard", None) \
            is not None:
        return f"shard{args.shard}"
    return "all"


def _upload_single_file(local_path, path_in_repo, message, api=None):
    """単一ファイルを HF へ配置する (upload_file 経路)。

    日次パイプライン (hf_sync.push_ledger) で実績のある経路であり、
    診断記録の配置は create_commit を使う publish_files とは分ける。
    ジョブ失敗の切り分けで、どちらの経路が成立したかを見分けるため。
    """
    api = api or HfApi()
    return _with_commit_retry("upload_file", lambda: api.upload_file(
        path_or_fileobj=local_path,
        path_in_repo=path_in_repo,
        repo_id=V2_REPO, repo_type="dataset",
        commit_message=message))


def _publish_failure_record(args, local_path, api=None):
    """失敗記録を HF へ配置する。配置の失敗は元の例外を隠さない。

    成果物（artifact）は取得経路の制約で読めない場合があるため、
    確実に読める HF の statements/failure/ へも置く。ファイル名は
    コマンド・対象・日時で一意にし、並行ジョブどうしで衝突しない。
    配置は publish_files (create_commit) ではなく upload_file 経路を
    使う。run / aggregate が配置成立直後に失敗し続け、create_commit
    経由の失敗記録が一度も配置されなかったため、経路を分けて
    切り分けられる形にする。
    """
    target = _command_target(args)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    name = f"{args.command}-{target}-{stamp}.txt"
    path = FAILURE_PATH.format(month=f"{stamp[:4]}-{stamp[4:6]}",
                               name=name)
    try:
        _upload_single_file(
            local_path, path,
            f"statements: failure record {args.command} {target}",
            api=api)
        print(f"failure record published: {path}", file=sys.stderr)
    except Exception as publish_exc:  # noqa: BLE001 元の例外を隠さない
        print(f"failure record could not be published: {publish_exc!r}",
              file=sys.stderr)


def _publish_success_marker(args, api=None):
    """コマンド正常完了の診断マーカーを HF へ配置する。

    ジョブ失敗の切り分け用であり、通常運用では配置しない
    （main が環境変数 SUCCESS_MARKER_ENV の明示時だけ呼ぶ）。
    main の正常完了時点でマーカーを置くことで、マーカーが
    配置されてジョブが失敗すれば main 終了後 (シェル・tee・
    インタプリタ終了処理) の問題、マーカーも失敗記録も無ければ
    配置経路自体の問題、と切り分けられる。マーカー配置の失敗は
    ジョブを失敗させず、stderr へ記録するだけにする。
    """
    target = _command_target(args)
    completed_at = datetime.now(timezone.utc)
    stamp = completed_at.strftime("%Y%m%dT%H%M%S%fZ")
    name = f"{args.command}-{target}-{stamp}.txt"
    try:
        os.makedirs(args.work_dir, exist_ok=True)
        local_path = os.path.join(args.work_dir, "success-marker.txt")
        with open(local_path, "w", encoding="utf-8") as fh:
            fh.write(f"command: {args.command}\n"
                     f"target: {target}\n"
                     f"completed_at: {completed_at.isoformat()}\n")
        path = DIAG_PATH.format(month=f"{stamp[:4]}-{stamp[4:6]}",
                                name=name)
        _upload_single_file(
            local_path, path,
            f"statements: success marker {args.command} {target}",
            api=api)
        print(f"success marker published: {path}", file=sys.stderr)
    except Exception as marker_exc:  # noqa: BLE001 成功を妨げない
        print(f"success marker could not be published: {marker_exc!r}",
              file=sys.stderr)


def _print_result(result):
    """結果 JSON を stdout へ印字する。印字の失敗で落とさない。

    コマンド自体が成功していれば、結果の印字は証跡にすぎない。
    tee の出力先が無くてパイプの読み手が消えた場合などに
    BrokenPipeError で exit 1 になると、配置まで済んだジョブが
    失敗として扱われてしまう。印字失敗は stderr へ記録するだけに
    留め、終了コードには影響させない。stderr 側も読み手が消えて
    いる場合があるため、その記録の失敗も握りつぶす。終了時の
    フラッシュで再びエラーにならないよう、stdout は /dev/null へ
    向け直す。
    """
    try:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except BrokenPipeError as exc:
        try:
            print(f"result could not be printed: {exc!r}",
                  file=sys.stderr)
        except Exception:  # noqa: BLE001 stderr の読み手も消えている
            pass
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
        except Exception:  # noqa: BLE001 向け直し失敗も終了を妨げない
            pass


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="財務諸表 JSON 生成キャンペーン")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("manifest", help="対象書類マニフェストを作る")
    p.add_argument("--index", required=True, help="v1 documents_index.parquet")
    p.add_argument("--work-dir", default="work/statements")
    p.add_argument("--out-dir")
    p.add_argument("--catalog-dir")
    p.add_argument("--fetch-catalog", action="store_true")
    p.add_argument("--upload", action="store_true")

    p = sub.add_parser("run", help="提出月1か月分を生成する")
    p.add_argument("--month", required=True, help="提出月 YYYY-MM")
    p.add_argument("--stage", type=int, default=0,
                   help="0=全段階、1=直近年度、2=企業分の残り、3=ファンド")
    p.add_argument("--work-dir", default="work/statements")
    p.add_argument("--out-dir")
    p.add_argument("--manifest-file")
    p.add_argument("--silver-file")
    p.add_argument("--zip-dir")
    p.add_argument("--workers", type=_positive_int, default=3)
    p.add_argument("--max-docs", type=_positive_int)
    p.add_argument("--doc-id", action="append", dest="doc_ids")
    p.add_argument("--checkpoint-docs", type=_positive_int,
                   default=DEFAULT_CHECKPOINT_DOCS)
    p.add_argument("--checkpoint-min-interval-sec",
                   type=_non_negative_float,
                   default=DEFAULT_CHECKPOINT_MIN_INTERVAL_SEC)
    p.add_argument("--no-fetch-ledger", action="store_true")
    p.add_argument("--upload", action="store_true")

    p = sub.add_parser("aggregate", help="会社ファイルと索引を再構築する")
    p.add_argument("--work-dir", default="work/statements")
    p.add_argument("--input-dir", help="statements ディレクトリ")
    p.add_argument("--out-dir")
    p.add_argument("--include-partial", action="store_true")
    p.add_argument("--publish-chunk", type=_positive_int, default=250)
    p.add_argument("--publish-min-interval-sec",
                   type=_non_negative_float,
                   default=DEFAULT_AGGREGATE_MIN_INTERVAL_SEC)
    p.add_argument("--shard", type=int,
                   help="集約シャード番号（指定時は索引断片を書く）")
    p.add_argument("--shards", type=_positive_int,
                   default=AGGREGATE_SHARDS)
    p.add_argument("--revision", help="入力を固定する HF リビジョン")
    p.add_argument("--upload", action="store_true")

    p = sub.add_parser("aggregate-index",
                       help="シャード索引断片を統合して索引を配置する")
    p.add_argument("--fragment-dir", required=True)
    p.add_argument("--work-dir", default="work/statements")
    p.add_argument("--input-dir", help="statements ディレクトリ")
    p.add_argument("--out-dir")
    p.add_argument("--publish-chunk", type=_positive_int, default=250)
    p.add_argument("--publish-min-interval-sec",
                   type=_non_negative_float,
                   default=DEFAULT_AGGREGATE_MIN_INTERVAL_SEC)
    p.add_argument("--revision", help="入力を固定する HF リビジョン")
    p.add_argument("--upload", action="store_true")

    p = sub.add_parser("daily", help="段階4 日次差分（追加・生成・増分集約）")
    p.add_argument("--work-dir", default="work/statements")
    p.add_argument("--out-dir")
    p.add_argument("--months", help="対象提出月（カンマ区切り、空なら前月・当月）")
    p.add_argument("--workers", type=_positive_int, default=3)
    p.add_argument("--manifest-file")
    p.add_argument("--catalog-dir")
    p.add_argument("--no-fetch-catalog", action="store_true")
    p.add_argument("--dry-run", action="store_true",
                   help="対象の列挙だけを行い、生成も配置もしない")
    p.add_argument("--upload", action="store_true")

    args = parser.parse_args(argv)
    try:
        if args.command == "manifest":
            result = run_manifest(
                args.index, work_dir=args.work_dir, out_dir=args.out_dir,
                catalog_dir=args.catalog_dir,
                fetch_catalog=args.fetch_catalog, upload=args.upload)
        elif args.command == "run":
            result = run_month(
                args.month, stage=args.stage, work_dir=args.work_dir,
                out_dir=args.out_dir, manifest_file=args.manifest_file,
                silver_file=args.silver_file, zip_dir=args.zip_dir,
                workers=args.workers, max_docs=args.max_docs,
                doc_ids=args.doc_ids, upload=args.upload,
                fetch_ledger=not args.no_fetch_ledger,
                checkpoint_docs=args.checkpoint_docs,
                checkpoint_min_interval_sec=
                args.checkpoint_min_interval_sec)
        elif args.command == "aggregate":
            result = run_aggregate(
                work_dir=args.work_dir, input_dir=args.input_dir,
                out_dir=args.out_dir, include_partial=args.include_partial,
                upload=args.upload, publish_chunk=args.publish_chunk,
                publish_min_interval_sec=args.publish_min_interval_sec,
                shard=args.shard, shards=args.shards,
                revision=args.revision)
        elif args.command == "aggregate-index":
            result = run_aggregate_index(
                args.fragment_dir, work_dir=args.work_dir,
                input_dir=args.input_dir, out_dir=args.out_dir,
                upload=args.upload, publish_chunk=args.publish_chunk,
                publish_min_interval_sec=args.publish_min_interval_sec,
                revision=args.revision)
        else:  # daily
            result = run_daily(
                work_dir=args.work_dir, out_dir=args.out_dir,
                months=args.months.split(",") if args.months else None,
                workers=args.workers, upload=args.upload,
                dry_run=args.dry_run, manifest_file=args.manifest_file,
                catalog_dir=args.catalog_dir,
                fetch_catalog=not args.no_fetch_catalog)
    except Exception as exc:
        # 失敗の実物を成果物へ残してから、従来どおり失敗として伝える。
        # upload 有効時は HF へも配置し、成果物が読めない経路でも
        # エラー本文を確認できるようにする。
        local_path = _write_failure_record(args.work_dir, exc)
        if args.upload and local_path:
            _publish_failure_record(args, local_path)
        raise
    if args.upload and os.environ.get(SUCCESS_MARKER_ENV, "").lower() \
            in ("1", "true", "yes"):
        # 正常完了の診断マーカー。既定では配置しない（ジョブごとに
        # コミットを1件消費し、頻度予算を圧迫するため）。切り分けが
        # 必要な場合だけ環境変数で明示的に有効化する。結果の印字より
        # 前に置き、ジョブがこの後で失敗した場合に main 終了後の
        # 問題と切り分ける。
        _publish_success_marker(args)
    # 結果印字は失敗記録の対象にしない。コマンド自体は成功して
    # おり、印字の失敗（BrokenPipe 等）でジョブを落とさない。
    _print_result(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
