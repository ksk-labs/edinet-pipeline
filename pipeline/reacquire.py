"""EDINET 全書類の再取得 (一次情報化)。

v1 (二次情報) から取り込んだ全書類を、EDINET API (一次情報) から
改めて取得し、提出日ごとの包み (packs/raw/YYYY/MM/DD.tar、部材名は
従来の raw/edinet/YYYY/MM/DD/{zip,pdf,attach,english}/<docID>) へ
詰めて置く。索引は月次 (packs/index/raw-YYYY-MM.jsonl) で、HF v2 の
100万ファイル上限への対応である (2026-12-26)。閲覧期間の満了が
近い最も過去の分から取得するため、対象月は昇順に処理する。取得できない書類 (閲覧期間満了・取下げ・不開示) は
v1 のまま残し、台帳へ v1由来 (二次情報) の印と理由を記録する。

- 列挙は書類一覧 API (提出日ごと)。legalStatus / withdrawalStatus /
  disclosureStatus で取得可否を判定する (EDINET API 仕様書 Version 2
  3-1-4〜3-1-7)。不開示書類の PDF は不開示通知に差し替わるため
  取得しない (v1 の実体を上書きしない)。
- 進捗は取得台帳 (reacquire/month=YYYY-MM/ledger.jsonl) で管理する。
  台帳で ok の原形と、日次取得の取得目録 (acquisition/) で ok の
  原形 (既に一次情報) は再取得しない (冪等・再開可能)。
- 原形は一定件数ごとに、提出日ごとの包みと月次索引をアップロード
  し、成功した分だけ ok を台帳へ書いて台帳も push する。既存の
  包みがある日は中身を引き継いで詰め直し、遠隔一覧にある包み・
  索引を取得できない場合は上書きで部材を失わないよう例外で止める。
  途中で落ちても、ok が実体より先に進むことはない。1書類の失敗で
  全体を止めず、失敗は理由つきで台帳へ記録して次回実行で再試行
  する。アップロード (flush) 自体が再試行を尽くして失敗した場合は、
  理由を summary と diag ファイル (月ごとに1ファイル上書き) へ残して
  stopped_early で止め、自動再dispatchが台帳から続ける。
- リクエスト間隔は discovery と同じ 1.1 秒。429 は HTTP 200 + JSON
  ボディの StatusCode で判定され、discovery のクライアントが再試行
  する。

再解析・再生成への接続: 再取得した zip は包みの中に置かれ、生成器は
v2 raw (個別ファイルが無ければ包み索引から Range 取得) を v1 tar より
優先して読む (pipeline.statements.campaign.acquire_zips)。
取得完了後は Silver の再解析と財務諸表 JSON の再生成を通常の
キャンペーンで回す。
"""
import argparse
import json
import os
import shutil
import sys
import time
import traceback
from calendar import monthrange
from datetime import date

from huggingface_hub import HfApi

from . import pack
from .discovery import (ARTIFACTS, DEFAULT_REPO, EdinetClient, EdinetError,
                        _download_if_exists, _now, _upload_file,
                        ensure_lfs_patterns, raw_path, sha256_bytes)
from .hf_sync import _with_retry
from .ledger import JsonlLedger

_KIND_BY_NAME = {a[0]: a for a in ARTIFACTS}

# 取得できない書類の台帳行の種別 (書類単位)。
DOC_KIND = "*"


def viewing_years(ordinance_code, doc_type_code, submit):
    """閲覧期間 (年)。EDINET API 仕様書 1-2-2 の延長期間表と、
    金融商品取引法の縦覧期間による。

    延長があるのは企業内容等開示府令 (010) の有価証券報告書・
    四半期報告書 (10年) と、2024-04-01 以後提出の半期報告書
    (10年。それ以前は5年) のみ。臨時報告書は 2024-04-01 より前が
    2年 (縦覧1年+延長1年)、以後が5年。自己株券買付状況報告書は
    1年。特定有価証券 (030) を含め、その他は5年。
    """
    if ordinance_code == "010":
        if doc_type_code in ("120", "130", "140", "150"):
            return 10
        if doc_type_code in ("160", "170"):
            return 10 if submit >= date(2024, 4, 1) else 5
        if doc_type_code in ("180", "190"):
            return 5 if submit >= date(2024, 4, 1) else 2
    if doc_type_code in ("220", "230"):
        return 1
    return 5


def classify(doc):
    """書類一覧の1行から取得不可の理由を返す。取得可能なら None。"""
    if str(doc.get("withdrawalStatus")) in ("1", "2"):
        return "withdrawn"
    if str(doc.get("legalStatus")) == "0":
        return "expired"
    if str(doc.get("disclosureStatus")) == "2":
        return "undisclosed"
    return None


def months_between(start, end):
    """YYYY-MM の昇順リスト (両端含む)。最も過去の分から処理する。"""
    y, m = int(start[:4]), int(start[5:7])
    ey, em = int(end[:4]), int(end[5:7])
    months = []
    while (y, m) <= (ey, em):
        months.append(f"{y:04d}-{m:02d}")
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return months


def _dates_of_month(month):
    y, m = int(month[:4]), int(month[5:7])
    return [f"{y:04d}-{m:02d}-{d:02d}"
            for d in range(1, monthrange(y, m)[1] + 1)]


def _key(entry):
    doc_id, kind = entry.get("doc_id"), entry.get("kind")
    return f"{doc_id}:{kind}" if doc_id and kind else None


def run_reacquire(months, work_dir, repo=DEFAULT_REPO, client=None,
                  api=None, batch_docs=500, max_docs=None, kinds=None,
                  time_budget_sec=None):
    """対象月 (昇順) の全書類を再取得し、実行サマリ (dict) を返す。"""
    api = api or HfApi()
    # 原形 (特に PDF) の LFS 追跡を汎用パターンに揃えてから上げる。
    # 揃っていないと .gitattributes の個別行が増え続け、やがて
    # 10 MiB を超えて raw の flush 自体が拒否される (discovery 参照)。
    ensure_lfs_patterns(api, repo,
                        os.path.join(work_dir, "state", "gitattributes"))
    wanted = [k for k in _KIND_BY_NAME if kinds is None or k in kinds]
    summary = {"months": list(months), "started_at": _now(),
               "listed": 0, "downloaded": 0, "skipped_done": 0,
               "expired": 0, "withdrawn": 0, "undisclosed": 0,
               "failed": 0, "failures": [], "list_failed": 0,
               "flush_failures": [], "stopped_early": False}
    attempted = 0
    deadline = (time.monotonic() + time_budget_sec
                if time_budget_sec else None)
    for month in months:
        state_dir = os.path.join(work_dir, "state")
        stage_dir = os.path.join(work_dir, "stage")
        os.makedirs(state_dir, exist_ok=True)
        ledger_local = os.path.join(state_dir, f"reacquire-{month}.jsonl")
        acq_local = os.path.join(state_dir, f"acquisition-{month}.jsonl")
        _download_if_exists(api, repo, f"reacquire/month={month}/ledger.jsonl",
                            ledger_local)
        _download_if_exists(api, repo,
                            f"acquisition/month={month}/ledger.jsonl",
                            acq_local)
        if not os.path.exists(ledger_local):
            open(ledger_local, "a", encoding="utf-8").close()
        ledger = JsonlLedger(ledger_local, _key)
        acq = JsonlLedger(acq_local, _key)
        # 既存包み・索引の実在判定に使う遠隔一覧。対象月の包み・
        # 索引だけを問い合わせ、全ファイル列挙はしない。flush で
        # 上げた分はその場で足し、一覧にあるのに取得できない包み・
        # 索引は上書きで部材を失わないよう例外で止める。
        pack_paths = [pack.index_path("raw", month)] + [
            pack.pack_path("raw", day) for day in _dates_of_month(month)]
        remote = {info.path for info in _with_retry(
            "get_paths_info",
            lambda: api.get_paths_info(repo, pack_paths,
                                       repo_type="dataset"))}
        pending_ok, pending_failed, staged_docs = [], [], 0
        packs_done = appended = False
        flush_failures_before = len(summary["flush_failures"])

        def push_ledger():
            _upload_file(api, repo, ledger_local,
                         f"reacquire/month={month}/ledger.jsonl",
                         f"reacquire {month}: ledger")

        def upload_packs():
            """pending_ok を提出日ごとの包みと月次索引で上げる。

            既存包みがある日は中身を引き継いで詰め直す (再開可能・
            冪等)。索引は flush のたびに取り直して統合する。遠隔
            一覧にある包み・索引を取得できない場合は例外を出し、
            新規分だけの上書きで既存部材・索引行を失わない。
            """
            index_repo_path = pack.index_path("raw", month)
            index_local = os.path.join(state_dir, "pack-index.jsonl")
            index_rows = []
            if _download_if_exists(api, repo, index_repo_path,
                                   index_local):
                with open(index_local, "rb") as f:
                    index_rows = pack.parse_index(f.read())
            elif index_repo_path in remote:
                raise RuntimeError(
                    "existing pack index listed but not downloadable: "
                    f"{index_repo_path}")
            days = sorted({e["path"].split("/")[2] + "-"
                           + e["path"].split("/")[3] + "-"
                           + e["path"].split("/")[4]
                           for e in pending_ok})
            for day in days:
                pack_repo_path = pack.pack_path("raw", day)
                members = {}
                existing_local = os.path.join(
                    stage_dir, f"existing-{day}.tar")
                if _download_if_exists(api, repo, pack_repo_path,
                                       existing_local):
                    members = pack.extract_pack_file(
                        existing_local,
                        os.path.join(stage_dir, f"existing-{day}"))
                elif pack_repo_path in remote:
                    raise RuntimeError(
                        "existing pack listed but not downloadable: "
                        f"{pack_repo_path}")
                for entry in pending_ok:
                    if entry["path"].split("/")[2:5] == day.split("-"):
                        members[entry["path"]] = os.path.join(
                            stage_dir, entry["path"])
                pack_local = os.path.join(stage_dir, f"pack-{day}.tar")
                rows = pack.build_pack_file(members, pack_repo_path,
                                            pack_local)
                if not pack.verify_pack_file(pack_local, rows):
                    raise RuntimeError(
                        f"pack verify failed: {pack_repo_path}")
                _upload_file(api, repo, pack_local, pack_repo_path,
                             f"reacquire {month}: raw pack {day}")
                remote.add(pack_repo_path)
                index_rows = pack.merge_index(index_rows, rows)
                with open(index_local, "wb") as f:
                    f.write(pack.index_bytes(index_rows))
                _upload_file(api, repo, index_local, index_repo_path,
                             f"reacquire {month}: pack index")
                remote.add(index_repo_path)

        def flush():
            """包み・索引→台帳の順で push する。失敗したら False。

            アップロード自体の再試行は discovery 側 (_with_retry) が
            行う。ここでは再試行を尽くした失敗で全体を落とさず、
            summary と diag ファイルへ理由を残し、呼び出し側が
            stopped_early で止めて自動再dispatchに続きを委ねる。
            ok の台帳行は包みと索引のアップロード成功後にだけ追記
            するため、失敗しても ok が実体より先行することはない。
            再dispatch時は台帳に ok が無い分を再取得して詰め直す
            (既存包みの引き継ぎで冪等)。
            """
            nonlocal pending_ok, pending_failed, staged_docs
            nonlocal packs_done, appended
            try:
                if pending_ok and not packs_done:
                    upload_packs()
                    packs_done = True
                if not appended:
                    for entry in pending_ok + pending_failed:
                        ledger.append(entry)
                    appended = True
                push_ledger()
            except Exception as e:
                diag = {"month": month, "error_kind": type(e).__name__,
                        "error": client._sanitize(f"{e}")[:500],
                        "pending_ok": len(pending_ok),
                        "pending_failed": len(pending_failed),
                        "packs_done": packs_done, "updated_at": _now()}
                summary["flush_failures"].append(diag)
                print(f"flush {month} failed: {diag}", file=sys.stderr)
                try:
                    diag_local = os.path.join(state_dir, "diag.json")
                    with open(diag_local, "w", encoding="utf-8") as f:
                        json.dump(diag, f, ensure_ascii=False)
                    # diag は月ごとに1ファイル上書きし、新規ファイルを
                    # 増やさない (ファイル数上限への対応)。
                    _upload_file(api, repo, diag_local,
                                 f"reacquire/month={month}/diag.json",
                                 f"reacquire {month}: flush diag")
                except Exception as diag_error:
                    print(f"diag {month} failed: {diag_error!r}",
                          file=sys.stderr)
                return False
            shutil.rmtree(stage_dir, ignore_errors=True)
            pending_ok, pending_failed, staged_docs = [], [], 0
            packs_done = appended = False
            return True

        for day in _dates_of_month(month):
            if summary["stopped_early"]:
                break
            try:
                data = client.fetch_list(day)
            except EdinetError:
                # 10年を経過したファイル日付は一覧自体が無い。
                # その日の書類は全件閲覧期間満了である。
                summary["list_failed"] += 1
                continue
            for doc in data.get("results") or []:
                doc_id = doc.get("docID")
                # 修正・不開示等の発生行 (opeDateTime あり) は提出書類
                # そのものではないため対象にしない。原行が更新される。
                if not doc_id or doc.get("opeDateTime"):
                    continue
                summary["listed"] += 1
                reason = classify(doc)
                if reason:
                    latest = ledger.latest.get(f"{doc_id}:{DOC_KIND}")
                    if not latest or latest.get("status") != reason:
                        ledger.append({
                            "doc_id": doc_id, "kind": DOC_KIND,
                            "status": reason, "source": "v1_secondary",
                            "trust": "low", "reason": reason,
                            "legal_status": doc.get("legalStatus"),
                            "withdrawal_status": doc.get("withdrawalStatus"),
                            "disclosure_status": doc.get("disclosureStatus"),
                            "updated_at": _now()})
                    summary[reason] += 1
                    continue
                doc = dict(doc, _target_date=day)
                targets = []
                for kind in wanted:
                    _, type_, flag, _ = _KIND_BY_NAME[kind]
                    if str(doc.get(flag)) != "1":
                        continue
                    latest = ledger.latest.get(f"{doc_id}:{kind}")
                    if latest and latest.get("status") == "ok":
                        summary["skipped_done"] += 1
                        continue
                    existing = acq.latest.get(f"{doc_id}:{kind}")
                    if existing and existing.get("status") == "ok":
                        # 日次取得済み = 既に一次情報。再取得しない。
                        ledger.append({
                            "doc_id": doc_id, "kind": kind, "status": "ok",
                            "sha256": existing.get("sha256"),
                            "size": existing.get("size"),
                            "path": existing.get("path"),
                            "source": "edinet_api",
                            "note": "existing_acquisition",
                            "fetched_at": existing.get("fetched_at"),
                            "updated_at": _now()})
                        summary["skipped_done"] += 1
                        continue
                    targets.append((kind, type_, raw_path(doc, kind)))
                if not targets:
                    continue
                if max_docs is not None and attempted >= max_docs:
                    summary["stopped_early"] = True
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    # 時間予算切れ。残りは自動再実行が台帳から続ける。
                    summary["stopped_early"] = True
                    break
                attempted += 1
                staged_docs += 1
                for kind, type_, path in targets:
                    try:
                        body = client.fetch_document(doc_id, type_)
                    except Exception as e:  # 1書類の失敗で全体を止めない
                        pending_failed.append({
                            "doc_id": doc_id, "kind": kind,
                            "status": "failed",
                            "error_kind": type(e).__name__,
                            "error": client._sanitize(f"{e}")[:500],
                            "path": path, "source": "v1_secondary",
                            "trust": "low", "updated_at": _now()})
                        summary["failed"] += 1
                        summary["failures"].append(
                            {"doc_id": doc_id, "kind": kind,
                             "error_kind": type(e).__name__})
                        continue
                    local = os.path.join(stage_dir, path)
                    os.makedirs(os.path.dirname(local), exist_ok=True)
                    with open(local, "wb") as f:
                        f.write(body)
                    pending_ok.append({
                        "doc_id": doc_id, "kind": kind, "status": "ok",
                        "sha256": sha256_bytes(body), "size": len(body),
                        "path": path, "source": "edinet_api",
                        "source_id": doc_id, "fetched_at": _now(),
                        "redistribution": "allowed", "updated_at": _now()})
                    summary["downloaded"] += 1
                if staged_docs >= batch_docs and not flush():
                    # flush 失敗のまま取得を続けると stage が膨らみ、
                    # HF 障害時に EDINET 取得だけが無駄になる。止めて
                    # 自動再dispatch (台帳から再開) に委ねる。
                    summary["stopped_early"] = True
                    break
        if (len(summary["flush_failures"]) == flush_failures_before
                and not flush()):
            summary["stopped_early"] = True
    summary["finished_at"] = _now()
    summary["requests"] = client.request_count
    return summary


def main(argv=None):
    ap = argparse.ArgumentParser(description="EDINET 全書類の再取得 (一次情報化)")
    ap.add_argument("--start-month", required=True,
                    help="開始提出月 YYYY-MM (最も過去の分から)")
    ap.add_argument("--end-month", required=True, help="終了提出月 YYYY-MM")
    ap.add_argument("--work-dir", required=True, help="作業ディレクトリ")
    ap.add_argument("--repo", default=DEFAULT_REPO)
    ap.add_argument("--batch-docs", type=int, default=500,
                    help="アップロードをまとめる書類数")
    ap.add_argument("--max-docs", type=int, default=None,
                    help="今回試行する書類数の上限 (動作確認用)")
    ap.add_argument("--kinds", default=None,
                    help="対象の種別 (カンマ区切り。既定は zip,pdf,attach,english)")
    ap.add_argument("--time-budget-minutes", type=float, default=None,
                    help="時間予算 (分)。切れたら stopped_early で終わる")
    ap.add_argument("--interval", type=float, default=1.1,
                    help="EDINET API のリクエスト間隔 (秒)")
    args = ap.parse_args(argv)
    kinds = None
    if args.kinds:
        kinds = [k.strip() for k in args.kinds.split(",") if k.strip()]
        unknown = [k for k in kinds if k not in _KIND_BY_NAME]
        if unknown:
            ap.error(f"未知の種別です: {unknown}")
    if not os.environ.get("EDINET_API_KEY"):
        print(json.dumps({"status": "failed",
                          "error": "EDINET_API_KEY が設定されていません"},
                         ensure_ascii=False), file=sys.stderr)
        return 1
    client = EdinetClient(os.environ["EDINET_API_KEY"],
                          interval=args.interval)
    try:
        summary = run_reacquire(
            months_between(args.start_month, args.end_month), args.work_dir,
            repo=args.repo, client=client, batch_docs=args.batch_docs,
            max_docs=args.max_docs, kinds=kinds,
            time_budget_sec=(args.time_budget_minutes * 60
                             if args.time_budget_minutes else None))
    except EdinetError as e:
        print(json.dumps({"status": "failed",
                          "error": client._sanitize(f"{e}")},
                         ensure_ascii=False), file=sys.stderr)
        return 1
    except Exception:
        traceback.print_exc()
        return 1
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
