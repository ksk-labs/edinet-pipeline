#!/usr/bin/env python3
"""上書きと新規追加を混ぜた HF create_commit 挙動を手動検証するスクリプト。

docs/2026-12-26-hf-pack-design.md:51 で未確認とされていた、
同一 create_commit 内での既存ファイル上書きと新規ファイル追加の混在挙動を、
一時的な非公開 scratch dataset repo に対して実測する。

安全規則:
- 本番 repo (Yoshi-Dai/financial-lakehouse-v2) への操作をハード拒否する。
- 作成・コミット・削除・確認のすべてで
  `^[^/\\s]+/edinet-pack-verify-[a-z0-9-]+$` のみを許可する。
- 名前空間は `api.whoami(token=...)["name"]` から動的に解決する。
- 作成前に repo_info で未存在を確認し、private=True / exist_ok=False で作成する。
- 作成直後に --state-file へ repo_id を永続化し、--delete-only による
  if: always() 後始末にも対応する。
- --repo <existing_scratch_repo> 指定時は既存非公開 scratch repo を使い、
  create_repo / delete_repo / --state-file 書き込みを行わず、
  finally で作成したテストファイルのみ CommitOperationDelete で削除する。
- HF_TOKEN を stdout / stderr / レポート JSON のいずれにも出力しない。
- api.list_repo_files は使用しない。
"""
from __future__ import annotations

import argparse
from collections.abc import Callable
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from typing import Any
import uuid

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from huggingface_hub import CommitOperationDelete, HfApi  # noqa: E402
from huggingface_hub.errors import (  # noqa: E402
    HfHubHTTPError,
    RepositoryNotFoundError,
)

from pipeline import pack  # noqa: E402
from pipeline.pack_store import (  # noqa: E402
    HfPackRepository,
    HfPackStore,
    PackMemberConflictError,
)

FORBIDDEN_REPOS: frozenset[str] = frozenset({
    "Yoshi-Dai/financial-lakehouse-v2",
})
_FORBIDDEN_REPOS_LOWER: frozenset[str] = frozenset(
    r.lower() for r in FORBIDDEN_REPOS
)
SCRATCH_REPO_RE = re.compile(r"^[^/\s]+/edinet-pack-verify-[a-z0-9-]+$")
_TAG_SANITIZE_RE = re.compile(r"[^a-z0-9-]+")
_MULTI_DASH_RE = re.compile(r"-{2,}")
_HF_TOKEN_LIKE_RE = re.compile(r"hf_[A-Za-z0-9]{10,}")

MAX_DELETE_CONFIRM_ATTEMPTS = 3
CONFIRM_RETRY_DELAYS: tuple[float, ...] = (1.0, 2.0)

VERIFY_KIND = "raw"
VERIFY_DAY = "2026-11-01"
VERIFY_MONTH = "2026-11"
MEMBER_1 = "raw/edinet/2026/11/01/doc/S100VFY1.txt"
MEMBER_2 = "raw/edinet/2026/11/01/doc/S100VFY2.txt"
LEDGER_PATH = "verify/2026-11/ledger.jsonl"
SUMMARY_PATH = "verify/2026-11/summary.json"
EXTRA2_PATH = "verify/2026-11/extra2.json"
TARGET_PATHS: tuple[str, ...] = (
    pack.pack_path(VERIFY_KIND, VERIFY_DAY),
    pack.index_path(VERIFY_KIND, VERIFY_MONTH),
    LEDGER_PATH,
    SUMMARY_PATH,
    EXTRA2_PATH,
)

CASE_NAMES: tuple[str, ...] = (
    "seed_pack",
    "mixed_pack_overwrite_and_new_extras",
    "mixed_repo_overwrite_and_add",
    "conflict_fail_closed",
    "no_changes_idempotent",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _http_status(exc: BaseException) -> int | None:
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status is None:
        status = getattr(exc, "status_code", None)
    return status


def _is_not_found_error(exc: BaseException) -> bool:
    if isinstance(exc, RepositoryNotFoundError):
        return True
    return _http_status(exc) == 404


def sanitize_text(value: Any, secret: str | None = None) -> str:
    """例外文字列等からトークン値を除去する。"""
    text = str(value)
    if secret:
        text = text.replace(secret, "[REDACTED]")
    return _HF_TOKEN_LIKE_RE.sub("[REDACTED]", text)


def validate_scratch_repo_id(repo_id: str) -> str:
    """scratch dataset repo ID を厳格に検証する。"""
    if not isinstance(repo_id, str) or not repo_id:
        raise ValueError(f"refusing invalid scratch repo id: {repo_id!r}")
    if repo_id in FORBIDDEN_REPOS or repo_id.lower() in _FORBIDDEN_REPOS_LOWER:
        raise ValueError(f"refusing forbidden production repo: {repo_id!r}")
    if not SCRATCH_REPO_RE.fullmatch(repo_id):
        raise ValueError(f"refusing non-scratch repo id: {repo_id!r}")
    return repo_id


def _sanitize_run_tag(run_tag: str | None) -> str:
    raw = (run_tag or "manual").strip().lower()
    cleaned = _TAG_SANITIZE_RE.sub("-", raw)
    cleaned = _MULTI_DASH_RE.sub("-", cleaned).strip("-")
    if not cleaned:
        cleaned = "manual"
    return cleaned[:24].rstrip("-") or "manual"


def build_scratch_repo_id(
    namespace: str,
    run_tag: str | None = None,
    *,
    hex8: str | None = None,
) -> str:
    """名前空間と実行タグから一意な scratch repo ID を組み立てて検証する。"""
    if (
        not isinstance(namespace, str)
        or not namespace
        or "/" in namespace
        or any(ch.isspace() for ch in namespace)
    ):
        raise ValueError(f"invalid HF namespace from whoami: {namespace!r}")
    tag = _sanitize_run_tag(run_tag)
    suffix = (hex8 if hex8 is not None else uuid.uuid4().hex[:8]).lower()
    repo_id = f"{namespace}/edinet-pack-verify-{tag}-{suffix}"
    return validate_scratch_repo_id(repo_id)


def _write_state_file(state_file: Path, repo_id: str) -> None:
    """作成した scratch repo ID を state_file へ即座に永続化する。"""
    validate_scratch_repo_id(repo_id)
    state_file.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=state_file.parent, prefix=".hf-scratch-state-"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(repo_id + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, state_file)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _write_report_file(report_file: Path | None, report: dict[str, Any]) -> None:
    if report_file is None:
        return
    report_file.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=report_file.parent, prefix=".hf-verify-report-"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, report_file)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _cleanup_scratch_repo(
    api: Any,
    repo_id: str,
    token: str,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
    allow_already_missing: bool = False,
) -> dict[str, Any]:
    """scratch repo を削除し、repo_info の 404 で削除完了を確認する。"""
    validate_scratch_repo_id(repo_id)
    result: dict[str, Any] = {
        "repo_id": repo_id,
        "delete_attempted": False,
        "deleted": False,
        "repo_deleted": False,
        "delete_error": None,
        "delete_note": None,
        "deletion_confirmed_404": False,
        "confirm_attempts": 0,
        "confirm_error": None,
        "files_cleanup_attempted": False,
        "files_deleted": False,
        "files_cleanup_error": None,
        "files_cleanup_note": None,
        "deleted_paths": [],
    }
    result["delete_attempted"] = True
    try:
        api.delete_repo(repo_id=repo_id, repo_type="dataset", token=token)
        result["deleted"] = True
        result["repo_deleted"] = True
    except Exception as exc:
        if allow_already_missing and _is_not_found_error(exc):
            result["deleted"] = True
            result["repo_deleted"] = True
            result["delete_note"] = "already_not_found"
        else:
            result["delete_error"] = (
                f"{type(exc).__name__}: {sanitize_text(exc, token)}"
            )

    for attempt in range(1, MAX_DELETE_CONFIRM_ATTEMPTS + 1):
        result["confirm_attempts"] = attempt
        try:
            api.repo_info(repo_id=repo_id, repo_type="dataset", token=token)
            result["confirm_error"] = "repo_still_exists"
        except Exception as exc:
            if _is_not_found_error(exc):
                result["deletion_confirmed_404"] = True
                result["confirm_error"] = None
                break
            result["confirm_error"] = (
                f"{type(exc).__name__}: {sanitize_text(exc, token)}"
            )
        if attempt < MAX_DELETE_CONFIRM_ATTEMPTS:
            delay = CONFIRM_RETRY_DELAYS[
                min(attempt - 1, len(CONFIRM_RETRY_DELAYS) - 1)
            ]
            sleep_fn(delay)

    return result


def _cleanup_test_files(
    api: Any,
    repo: Any,
    repo_id: str,
    token: str,
) -> dict[str, Any]:
    """--repo モードで作成したテストファイルのみを単一コミットで削除する。"""
    validate_scratch_repo_id(repo_id)
    result: dict[str, Any] = {
        "repo_id": repo_id,
        "delete_attempted": False,
        "deleted": False,
        "repo_deleted": False,
        "delete_error": None,
        "delete_note": None,
        "deletion_confirmed_404": False,
        "confirm_attempts": 0,
        "confirm_error": None,
        "files_cleanup_attempted": True,
        "files_deleted": False,
        "files_cleanup_error": None,
        "files_cleanup_note": None,
        "deleted_paths": [],
    }
    try:
        existing_map = repo.exists(TARGET_PATHS)
        to_delete = sorted(p for p in TARGET_PATHS if p in existing_map)
        if not to_delete:
            result["files_deleted"] = True
            result["files_cleanup_note"] = "no_target_files_present"
            return result
        operations = [
            CommitOperationDelete(path_in_repo=p) for p in to_delete
        ]
        api.create_commit(
            repo_id=repo_id,
            repo_type="dataset",
            operations=operations,
            commit_message="verify: cleanup scratch test files",
            token=token,
        )
        result["files_deleted"] = True
        result["deleted_paths"] = to_delete
    except Exception as exc:
        result["files_cleanup_error"] = (
            f"{type(exc).__name__}: {sanitize_text(exc, token)}"
        )
    return result


def _default_repo_factory(repo_id: str, token: str, api: Any) -> HfPackRepository:
    validate_scratch_repo_id(repo_id)
    return HfPackRepository(repo_id, token=token, api=api)


def _default_store_factory(
    repo_id: str, work_dir: Path, token: str, repo: Any
) -> HfPackStore:
    validate_scratch_repo_id(repo_id)
    return HfPackStore(repo_id, work_dir=work_dir, token=token, storage=repo)


def _download_and_check_sha(
    repo: Any,
    remote_path: str,
    expected_bytes: bytes,
    dest_dir: Path,
    label: str,
) -> dict[str, Any]:
    local = dest_dir / f"{label}.bin"
    found = repo.download(remote_path, local, force=True)
    if not found:
        raise RuntimeError(f"remote file missing: {remote_path}")
    actual_sha = pack.sha256_file(local)
    expected_sha = pack.sha256_bytes(expected_bytes)
    if actual_sha != expected_sha:
        raise RuntimeError(
            f"sha256 mismatch for {remote_path}: "
            f"expected={expected_sha}, actual={actual_sha}"
        )
    return {
        "path": remote_path,
        "size": local.stat().st_size,
        "sha256": actual_sha,
        "sha256_match": True,
    }


def _fetch_member_and_check(
    store: Any,
    member_path: str,
    expected_bytes: bytes,
    dest_dir: Path,
    label: str,
) -> dict[str, Any]:
    local = dest_dir / f"{label}.bin"
    fetched = store.fetch(member_path, dest=local, prefer_unpacked=True)
    if fetched is None:
        raise RuntimeError(f"member fetch returned None: {member_path}")
    actual_bytes = Path(fetched.local_path).read_bytes()
    actual_sha = pack.sha256_bytes(actual_bytes)
    expected_sha = pack.sha256_bytes(expected_bytes)
    if actual_bytes != expected_bytes or actual_sha != expected_sha:
        raise RuntimeError(
            f"member mismatch for {member_path}: "
            f"expected={expected_sha}, actual={actual_sha}"
        )
    return {
        "path": member_path,
        "source": fetched.source,
        "size": fetched.size,
        "sha256": actual_sha,
        "sha256_match": True,
    }


def _run_cases(
    repo: Any,
    store: Any,
    payload_dir: Path,
    token: str,
) -> list[dict[str, Any]]:
    payload_dir.mkdir(parents=True, exist_ok=True)
    fetch_dir = payload_dir / "fetch"
    fetch_dir.mkdir(parents=True, exist_ok=True)

    bytes_v1 = b"edinet-pack-verify member1 version 1\n"
    bytes_v2 = b"edinet-pack-verify member1 version 2 (overwritten)\n"
    bytes_new = b"edinet-pack-verify member2 brand new\n"
    bytes_conflict = b"edinet-pack-verify member1 conflicting payload\n"
    ledger_v1 = (
        json.dumps({"seq": 1, "doc": "S100VFY1", "status": "ok"}) + "\n"
    ).encode("utf-8")
    summary_v1 = json.dumps({"seq": 1, "count": 2}).encode("utf-8")
    ledger_v2 = (
        json.dumps({"seq": 2, "doc": "S100VFY2", "status": "ok"}) + "\n"
    ).encode("utf-8")
    extra2_v1 = json.dumps({"kind": "extra2", "version": 1}).encode("utf-8")

    files = {
        "m1_v1": (payload_dir / "m1_v1.bin", bytes_v1),
        "m1_v2": (payload_dir / "m1_v2.bin", bytes_v2),
        "m2_new": (payload_dir / "m2_new.bin", bytes_new),
        "m1_conflict": (payload_dir / "m1_conflict.bin", bytes_conflict),
        "ledger_v1": (payload_dir / "ledger_v1.jsonl", ledger_v1),
        "summary_v1": (payload_dir / "summary_v1.json", summary_v1),
        "ledger_v2": (payload_dir / "ledger_v2.jsonl", ledger_v2),
        "extra2_v1": (payload_dir / "extra2_v1.json", extra2_v1),
    }
    for local_path, data in files.values():
        local_path.write_bytes(data)

    pack_repo_path = pack.pack_path(VERIFY_KIND, VERIFY_DAY)
    index_repo_path = pack.index_path(VERIFY_KIND, VERIFY_MONTH)

    def case_seed_pack() -> dict[str, Any]:
        res = store.commit(
            VERIFY_KIND,
            VERIFY_DAY,
            {MEMBER_1: files["m1_v1"][0]},
            message="verify: seed_pack",
            overwrite=False,
            verify="full",
        )
        if not res.uploaded or not res.verified:
            raise RuntimeError(
                f"unexpected seed_pack result: uploaded={res.uploaded}, "
                f"verified={res.verified}"
            )
        exists_map = repo.exists([pack_repo_path, index_repo_path])
        if pack_repo_path not in exists_map or index_repo_path not in exists_map:
            raise RuntimeError(
                f"pack or index missing in exists(): {sorted(exists_map)}"
            )
        m1_check = _fetch_member_and_check(
            store, MEMBER_1, bytes_v1, fetch_dir, "c1_m1"
        )
        return {
            "uploaded": res.uploaded,
            "verified": res.verified,
            "attempts": res.attempts,
            "pack_path": res.pack_path,
            "index_path": res.index_path,
            "pack_size": res.pack_size,
            "index_size": res.index_size,
            "m1": m1_check,
        }

    def case_mixed_pack_overwrite_and_new_extras() -> dict[str, Any]:
        res = store.commit(
            VERIFY_KIND,
            VERIFY_DAY,
            {
                MEMBER_1: files["m1_v2"][0],
                MEMBER_2: files["m2_new"][0],
            },
            extra_files={
                LEDGER_PATH: files["ledger_v1"][0],
                SUMMARY_PATH: files["summary_v1"][0],
            },
            message="verify: mixed_pack_overwrite_and_new_extras",
            overwrite=True,
            verify="full",
        )
        if not res.uploaded or not res.verified:
            raise RuntimeError(
                "unexpected mixed_pack result: "
                f"uploaded={res.uploaded}, verified={res.verified}"
            )
        m1_check = _fetch_member_and_check(
            store, MEMBER_1, bytes_v2, fetch_dir, "c2_m1"
        )
        m2_check = _fetch_member_and_check(
            store, MEMBER_2, bytes_new, fetch_dir, "c2_m2"
        )
        ledger_check = _download_and_check_sha(
            repo, LEDGER_PATH, ledger_v1, fetch_dir, "c2_ledger"
        )
        summary_check = _download_and_check_sha(
            repo, SUMMARY_PATH, summary_v1, fetch_dir, "c2_summary"
        )
        return {
            "uploaded": res.uploaded,
            "verified": res.verified,
            "attempts": res.attempts,
            "pack_size": res.pack_size,
            "index_size": res.index_size,
            "m1": m1_check,
            "m2": m2_check,
            "ledger": ledger_check,
            "summary": summary_check,
        }

    def case_mixed_repo_overwrite_and_add() -> dict[str, Any]:
        outcome = repo.commit(
            {
                LEDGER_PATH: files["ledger_v2"][0],
                EXTRA2_PATH: files["extra2_v1"][0],
            },
            message="verify: mixed_repo_overwrite_and_add",
        )
        if outcome != "committed":
            raise RuntimeError(
                f"expected outcome 'committed', got {outcome!r}"
            )
        ledger_check = _download_and_check_sha(
            repo, LEDGER_PATH, ledger_v2, fetch_dir, "c3_ledger"
        )
        extra2_check = _download_and_check_sha(
            repo, EXTRA2_PATH, extra2_v1, fetch_dir, "c3_extra2"
        )
        return {
            "outcome": outcome,
            "ledger": ledger_check,
            "extra2": extra2_check,
        }

    def case_conflict_fail_closed() -> dict[str, Any]:
        raised = False
        error_message = None
        try:
            store.commit(
                VERIFY_KIND,
                VERIFY_DAY,
                {MEMBER_1: files["m1_conflict"][0]},
                message="verify: conflict_fail_closed",
                overwrite=False,
                verify="full",
            )
        except PackMemberConflictError as exc:
            raised = True
            error_message = sanitize_text(exc, token)
        if not raised:
            raise RuntimeError(
                "expected PackMemberConflictError for overwrite=False conflict"
            )
        m1_check = _fetch_member_and_check(
            store, MEMBER_1, bytes_v2, fetch_dir, "c4_m1"
        )
        return {
            "conflict_raised": True,
            "conflict_message": error_message,
            "m1_unchanged": m1_check,
        }

    def case_no_changes_idempotent() -> dict[str, Any]:
        outcome: Any = None
        hf_error: dict[str, Any] | None = None
        try:
            outcome = repo.commit(
                {EXTRA2_PATH: files["extra2_v1"][0]},
                message="verify: no_changes_idempotent",
            )
        except Exception as exc:
            hf_error = {
                "type": type(exc).__name__,
                "status_code": _http_status(exc),
                "server_message": (
                    sanitize_text(getattr(exc, "server_message", ""), token)
                    if getattr(exc, "server_message", None)
                    else None
                ),
                "message": sanitize_text(exc, token),
            }
            return {
                "outcome": None,
                "hf_error": hf_error,
                "_failed": True,
                "_error": f"{hf_error['type']}: {hf_error['message']}",
            }
        details: dict[str, Any] = {
            "outcome": outcome,
            "hf_error": hf_error,
        }
        if outcome != "no_changes":
            details["_failed"] = True
            details["_error"] = (
                f"expected outcome 'no_changes', got {outcome!r}"
            )
        return details

    runners: list[tuple[str, Callable[[], dict[str, Any]]]] = [
        ("seed_pack", case_seed_pack),
        (
            "mixed_pack_overwrite_and_new_extras",
            case_mixed_pack_overwrite_and_new_extras,
        ),
        ("mixed_repo_overwrite_and_add", case_mixed_repo_overwrite_and_add),
        ("conflict_fail_closed", case_conflict_fail_closed),
        ("no_changes_idempotent", case_no_changes_idempotent),
    ]

    results: list[dict[str, Any]] = []
    failed = False
    for name, fn in runners:
        if failed:
            results.append({
                "name": name,
                "status": "skipped",
                "passed": False,
                "details": {},
            })
            continue
        t0 = time.monotonic()
        try:
            details = fn()
            elapsed = round(time.monotonic() - t0, 3)
            case_failed = bool(details.pop("_failed", False))
            case_error = details.pop("_error", None)
            if case_failed:
                failed = True
                results.append({
                    "name": name,
                    "status": "failed",
                    "passed": False,
                    "elapsed_sec": elapsed,
                    "error_type": "AssertionError",
                    "error": sanitize_text(case_error, token),
                    "details": details,
                })
            else:
                results.append({
                    "name": name,
                    "status": "passed",
                    "passed": True,
                    "elapsed_sec": elapsed,
                    "details": details,
                })
        except Exception as exc:
            elapsed = round(time.monotonic() - t0, 3)
            failed = True
            err_info: dict[str, Any] = {
                "name": name,
                "status": "failed",
                "passed": False,
                "elapsed_sec": elapsed,
                "error_type": type(exc).__name__,
                "error": sanitize_text(exc, token),
                "details": {},
            }
            if isinstance(exc, HfHubHTTPError):
                err_info["status_code"] = _http_status(exc)
                srv_msg = getattr(exc, "server_message", None)
                if srv_msg:
                    err_info["server_message"] = sanitize_text(srv_msg, token)
            results.append(err_info)
    return results


def run_verification(
    *,
    state_file: str | Path | None = None,
    existing_repo: str | None = None,
    report_file: str | Path | None = None,
    run_tag: str | None = None,
    work_dir: str | Path | None = None,
    token: str | None = None,
    api: Any = None,
    repo_factory: Callable[[str, str, Any], Any] | None = None,
    store_factory: Callable[[str, Path, str, Any], Any] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[int, dict[str, Any]]:
    """scratch repo 上で5ケースを検証し、finally で後始末する。

    existing_repo が未指定なら一時非公開 repo を作成・削除・404確認する。
    existing_repo 指定時は既存非公開 scratch repo を使い、
    create_repo / delete_repo / state_file 書き込みを行わず、
    作成したテストファイルのみ CommitOperationDelete で削除する。
    """
    resolved_token = (
        token if token is not None else os.environ.get("HF_TOKEN")
    ) or ""
    use_existing = existing_repo is not None
    state_path = Path(state_file) if state_file is not None else None
    report_path = Path(report_file) if report_file is not None else None
    report: dict[str, Any] = {
        "mode": "verify",
        "repo_mode": "existing" if use_existing else "ephemeral_create",
        "started_at": _utc_now_iso(),
        "finished_at": None,
        "repo_id": None,
        "namespace": None,
        "private": True,
        "setup_error": None,
        "cases": [],
        "cleanup": {
            "repo_id": None,
            "delete_attempted": False,
            "deleted": False,
            "repo_deleted": False,
            "delete_error": None,
            "delete_note": None,
            "deletion_confirmed_404": False,
            "confirm_attempts": 0,
            "confirm_error": None,
            "files_cleanup_attempted": False,
            "files_deleted": False,
            "files_cleanup_error": None,
            "files_cleanup_note": None,
            "deleted_paths": [],
        },
        "all_passed": False,
    }

    if not use_existing and state_path is None:
        report["setup_error"] = "--state-file is required unless --repo is specified"
        report["finished_at"] = _utc_now_iso()
        _write_report_file(report_path, report)
        return 1, report

    if not resolved_token:
        report["setup_error"] = "HF_TOKEN is not set"
        report["finished_at"] = _utc_now_iso()
        _write_report_file(report_path, report)
        return 1, report

    hf_api = api if api is not None else HfApi()
    make_repo = repo_factory or _default_repo_factory
    make_store = store_factory or _default_store_factory
    created_repo_id: str | None = None
    active_repo_id: str | None = None
    active_repo: Any = None
    should_cleanup_files = False
    tmp_ctx: tempfile.TemporaryDirectory[str] | None = None

    try:
        if use_existing:
            target_repo_id = validate_scratch_repo_id(existing_repo)
            report["repo_id"] = target_repo_id
            report["namespace"] = target_repo_id.split("/", 1)[0]

            # 既存 repo が実在し、かつ非公開であることを書き込み前に確認する。
            info = hf_api.repo_info(
                repo_id=target_repo_id,
                repo_type="dataset",
                token=resolved_token,
            )
            if getattr(info, "private", False) is not True:
                raise ValueError(
                    f"refusing non-private existing repo: {target_repo_id!r}"
                )

            if work_dir is not None:
                resolved_work_dir = Path(work_dir)
                resolved_work_dir.mkdir(parents=True, exist_ok=True)
            else:
                tmp_ctx = tempfile.TemporaryDirectory(prefix="hf-verify-")
                resolved_work_dir = Path(tmp_ctx.name)

            repo = make_repo(target_repo_id, resolved_token, hf_api)
            store = make_store(
                target_repo_id,
                resolved_work_dir / "store",
                resolved_token,
                repo,
            )
            existing_targets = repo.exists(TARGET_PATHS)
            if existing_targets:
                raise RuntimeError(
                    "scratch repo already contains verification target files: "
                    f"{sorted(existing_targets)}"
                )
            active_repo_id = target_repo_id
            active_repo = repo
            should_cleanup_files = True
            report["cases"] = _run_cases(
                repo, store, resolved_work_dir / "payloads", resolved_token
            )
        else:
            assert state_path is not None
            whoami_info = hf_api.whoami(token=resolved_token)
            namespace = whoami_info["name"]
            report["namespace"] = namespace
            target_repo_id = build_scratch_repo_id(namespace, run_tag)
            validate_scratch_repo_id(target_repo_id)
            report["repo_id"] = target_repo_id

            # 作成前に必ず未存在を確認する（既存 repo を決して上書き・削除しない）。
            already_exists = False
            try:
                hf_api.repo_info(
                    repo_id=target_repo_id,
                    repo_type="dataset",
                    token=resolved_token,
                )
                already_exists = True
            except Exception as exc:
                if not _is_not_found_error(exc):
                    raise
            if already_exists:
                raise RuntimeError(
                    f"scratch repo already exists before creation: {target_repo_id}"
                )

            validate_scratch_repo_id(target_repo_id)
            hf_api.create_repo(
                repo_id=target_repo_id,
                repo_type="dataset",
                private=True,
                exist_ok=False,
                token=resolved_token,
            )
            created_repo_id = target_repo_id
            _write_state_file(state_path, created_repo_id)

            if work_dir is not None:
                resolved_work_dir = Path(work_dir)
                resolved_work_dir.mkdir(parents=True, exist_ok=True)
            else:
                tmp_ctx = tempfile.TemporaryDirectory(prefix="hf-verify-")
                resolved_work_dir = Path(tmp_ctx.name)

            repo = make_repo(created_repo_id, resolved_token, hf_api)
            store = make_store(
                created_repo_id,
                resolved_work_dir / "store",
                resolved_token,
                repo,
            )
            report["cases"] = _run_cases(
                repo, store, resolved_work_dir / "payloads", resolved_token
            )
    except Exception as exc:
        report["setup_error"] = (
            f"{type(exc).__name__}: {sanitize_text(exc, resolved_token)}"
        )
    finally:
        if use_existing:
            if (
                should_cleanup_files
                and active_repo_id is not None
                and active_repo is not None
            ):
                report["cleanup"] = _cleanup_test_files(
                    hf_api,
                    active_repo,
                    active_repo_id,
                    resolved_token,
                )
        elif created_repo_id is not None:
            report["cleanup"] = _cleanup_scratch_repo(
                hf_api,
                created_repo_id,
                resolved_token,
                sleep_fn=sleep_fn,
            )
        if tmp_ctx is not None:
            tmp_ctx.cleanup()

    cases = report["cases"]
    cases_passed = (
        len(cases) == len(CASE_NAMES)
        and all(c.get("passed") is True for c in cases)
    )
    cleanup = report["cleanup"]
    if use_existing:
        cleanup_ok = cleanup.get("files_deleted") is True
    else:
        cleanup_ok = (
            cleanup.get("deleted") is True
            and cleanup.get("deletion_confirmed_404") is True
        )
    report["all_passed"] = (
        report["setup_error"] is None and cases_passed and cleanup_ok
    )
    report["finished_at"] = _utc_now_iso()
    _write_report_file(report_path, report)
    return (0 if report["all_passed"] else 1), report


def delete_only_from_state_file(
    *,
    state_file: str | Path,
    report_file: str | Path | None = None,
    token: str | None = None,
    api: Any = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[int, dict[str, Any]]:
    """state_file に記録された scratch repo のみを削除して 404 を確認する。"""
    resolved_token = (
        token if token is not None else os.environ.get("HF_TOKEN")
    ) or ""
    state_path = Path(state_file)
    report_path = Path(report_file) if report_file is not None else None
    report: dict[str, Any] = {
        "mode": "delete_only",
        "started_at": _utc_now_iso(),
        "finished_at": None,
        "skipped": False,
        "reason": None,
        "error": None,
        "cleanup": None,
        "all_passed": False,
    }

    if not state_path.exists():
        report["skipped"] = True
        report["reason"] = "state_file_missing"
        report["all_passed"] = True
        report["finished_at"] = _utc_now_iso()
        _write_report_file(report_path, report)
        return 0, report

    raw_repo_id = state_path.read_text(encoding="utf-8").strip()
    if not raw_repo_id:
        report["skipped"] = True
        report["reason"] = "state_file_empty"
        report["all_passed"] = True
        report["finished_at"] = _utc_now_iso()
        _write_report_file(report_path, report)
        return 0, report

    try:
        target_repo_id = validate_scratch_repo_id(raw_repo_id)
    except ValueError as exc:
        report["error"] = sanitize_text(exc, resolved_token)
        report["finished_at"] = _utc_now_iso()
        _write_report_file(report_path, report)
        return 1, report

    if not resolved_token:
        report["error"] = "HF_TOKEN is not set"
        report["finished_at"] = _utc_now_iso()
        _write_report_file(report_path, report)
        return 1, report

    hf_api = api if api is not None else HfApi()
    cleanup = _cleanup_scratch_repo(
        hf_api,
        target_repo_id,
        resolved_token,
        sleep_fn=sleep_fn,
        allow_already_missing=True,
    )
    report["cleanup"] = cleanup
    report["all_passed"] = (
        cleanup.get("deleted") is True
        and cleanup.get("deletion_confirmed_404") is True
    )
    report["finished_at"] = _utc_now_iso()
    _write_report_file(report_path, report)
    return (0 if report["all_passed"] else 1), report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Verify mixed overwrite + add Hugging Face create_commit behavior "
            "against a temporary private scratch dataset repository."
        )
    )
    parser.add_argument(
        "--state-file",
        required=False,
        default=None,
        help="Path to persist created scratch repo_id for fallback cleanup.",
    )
    parser.add_argument(
        "--repo",
        default=None,
        help=(
            "Pre-created private edinet-pack-verify-* dataset repo "
            "(skips create_repo/delete_repo and cleans up only test files)."
        ),
    )
    parser.add_argument(
        "--report-file",
        default=None,
        help="Path to write the JSON verification/cleanup report.",
    )
    parser.add_argument(
        "--run-tag",
        default=None,
        help="Short tag included in the scratch repo name.",
    )
    parser.add_argument(
        "--work-dir",
        default=None,
        help="Optional working directory for temporary pack/payload files.",
    )
    parser.add_argument(
        "--delete-only",
        action="store_true",
        help="Delete only the scratch repo recorded in --state-file.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.delete_only and args.repo is not None:
        report: dict[str, Any] = {
            "mode": "delete_only",
            "started_at": _utc_now_iso(),
            "finished_at": _utc_now_iso(),
            "error": "--delete-only cannot be combined with --repo",
            "all_passed": False,
        }
        if args.report_file:
            _write_report_file(Path(args.report_file), report)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 1
    if args.delete_only:
        if not args.state_file:
            report = {
                "mode": "delete_only",
                "started_at": _utc_now_iso(),
                "finished_at": _utc_now_iso(),
                "error": "--state-file is required for --delete-only",
                "all_passed": False,
            }
            if args.report_file:
                _write_report_file(Path(args.report_file), report)
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 1
        code, report = delete_only_from_state_file(
            state_file=args.state_file,
            report_file=args.report_file,
        )
    else:
        default_tag = args.run_tag
        if not default_tag:
            run_id = os.environ.get("GITHUB_RUN_ID")
            run_attempt = os.environ.get("GITHUB_RUN_ATTEMPT")
            if run_id:
                default_tag = (
                    f"gha-{run_id}-{run_attempt}"
                    if run_attempt
                    else f"gha-{run_id}"
                )
            else:
                default_tag = "manual"
        code, report = run_verification(
            state_file=args.state_file,
            existing_repo=args.repo,
            report_file=args.report_file,
            run_tag=default_tag,
            work_dir=args.work_dir,
        )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
