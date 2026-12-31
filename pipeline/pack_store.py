"""HF 保管庫のパック読み書きを束ねる深モジュール (PR 1: 基盤追加のみ)。

既存の `pipeline/pack.py` のストリーミングヘルパーを再利用し、
`PackRepository` の単一境界越しに状態確認・二重読み取得・原子的
コミット (競合検出・再取得・再統合・検証強度指定つき) を提供する。
既存呼び出し元と `pipeline/pack.py` は本 PR では変更しない。
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
import os
from pathlib import Path
import random
import re
import shutil
import sys
import tempfile
import threading
import time
from typing import Any, Literal, Protocol
import urllib.error
import urllib.parse
import urllib.request

from huggingface_hub import CommitOperationAdd, HfApi, hf_hub_download
from huggingface_hub.errors import EntryNotFoundError, HfHubHTTPError

from . import pack

# pipeline/hf_sync.py および pipeline/statements/campaign.py の実証済み定数と揃える。
# pyarrow 依存と循環参照を避けるためここでは直接定義する。
DEFAULT_REPO = "Yoshi-Dai/financial-lakehouse-v2"

RATE_LIMIT_MAX_WAIT_SEC = 65 * 60
RATE_LIMIT_MAX_TOTAL_WAIT_SEC = 90 * 60
RATE_LIMIT_DEFAULT_WAIT_SEC = 30 * 60
RATE_LIMIT_JITTER_SEC = 180.0
RETRY_BACKOFF_DELAYS: tuple[float, ...] = (5, 15, 30, 60, 120)
DEFAULT_RANGE_TIMEOUT_SEC = 60.0

_NO_CHANGES_MARKERS = (
    "no files have been modified",
    "no changes",
    "not modified",
    "no modifications",
    "nothing to commit",
)
_RETRY_AFTER_TEXT_RE = re.compile(
    r"retry (?:this action )?in (\d+)\s*(minutes?|seconds?)",
    re.IGNORECASE,
)
_MONTH_RE = re.compile(r"^(\d{4})-(\d{2})$")
_DAY_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_RAW_MEMBER_RE = re.compile(r"^raw/edinet/(\d{4})/(\d{2})/(\d{2})/.+$")
_STATEMENTS_DOC_MEMBER_RE = re.compile(r"^statements/doc/(\d{4})-(\d{2})/.+$")

PackKind = Literal["raw", "statements-doc"]
VerifyMode = Literal["none", "presence", "full"]
CommitOutcome = Literal["committed", "no_changes"]
_VALID_KINDS = ("raw", "statements-doc")
_VALID_VERIFY_MODES = ("none", "presence", "full")


class PackConflictError(RuntimeError):
    """遠隔コミット競合 (HTTP 409 / 412)。"""


class PackMemberConflictError(RuntimeError):
    """既存パック部材と異なる sha256 が overwrite=False で渡された。"""


class _ShortRangeReadError(OSError):
    """HTTP Range 取得の応答バイト数が要求長に一致しない。"""


@dataclass(frozen=True)
class RemoteObjectInfo:
    oid: str | None
    size: int | None


@dataclass(frozen=True)
class PackStatus:
    kind: PackKind
    month: str
    indexed_paths: frozenset[str]
    existing_index: bool
    existing_packs: frozenset[str]


@dataclass(frozen=True)
class FetchResult:
    local_path: Path
    source: Literal["unpacked", "pack"]
    size: int
    sha256: str | None = None


@dataclass(frozen=True)
class CommitResult:
    kind: PackKind
    period: str
    pack_path: str
    index_path: str
    pack_sha256: str
    pack_size: int
    index_size: int
    carried_members: int
    packed_members: int
    member_paths: frozenset[str]
    uploaded: bool
    already_packed: bool
    no_changes: bool
    verified: bool
    verify_mode: VerifyMode
    attempts: int


class PackRepository(Protocol):
    """hf-pack-store が所有する最小の遠隔保管庫境界。"""

    def exists(
        self, paths: Sequence[str], *, revision: str | None = None
    ) -> dict[str, RemoteObjectInfo]: ...

    def download(
        self,
        path: str,
        dest: Path,
        *,
        revision: str | None = None,
        force: bool = False,
    ) -> bool: ...

    def read_range(
        self,
        path: str,
        offset: int,
        size: int,
        *,
        revision: str | None = None,
    ) -> bytes: ...

    def commit(
        self, operations: Mapping[str, Path], message: str
    ) -> CommitOutcome: ...


def _http_status(exc: BaseException) -> int | None:
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status is None:
        status = getattr(exc, "status_code", None)
    if status is None and isinstance(exc, urllib.error.HTTPError):
        status = exc.code
    return status


def _is_no_changes_error(exc: BaseException) -> bool:
    if not isinstance(exc, HfHubHTTPError):
        return False
    status = _http_status(exc)
    if status is None or not 400 <= status < 500:
        return False
    text = " ".join(
        part for part in (str(exc), getattr(exc, "server_message", None))
        if part
    ).lower()
    return any(marker in text for marker in _NO_CHANGES_MARKERS)


def _retry_after_sec(exc: BaseException) -> float | None:
    headers = getattr(getattr(exc, "response", None), "headers", None)
    if headers is None and isinstance(exc, urllib.error.HTTPError):
        headers = exc.headers
    if headers:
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
        if part
    )
    match = _RETRY_AFTER_TEXT_RE.search(text)
    if match:
        amount = int(match.group(1))
        return float(
            amount * 60 if match.group(2).lower().startswith("m") else amount
        )
    return None


def _validate_kind(kind: str) -> PackKind:
    if kind not in _VALID_KINDS:
        raise ValueError(f"unsupported pack kind: {kind!r}")
    return kind  # type: ignore[return-value]


def _validate_month(month: str) -> str:
    match = _MONTH_RE.match(month or "")
    if not match:
        raise ValueError(f"month must be YYYY-MM: {month!r}")
    y, m = int(match.group(1)), int(match.group(2))
    date(y, m, 1)
    return month


def _validate_day(day: str) -> str:
    match = _DAY_RE.match(day or "")
    if not match:
        raise ValueError(f"day must be YYYY-MM-DD: {day!r}")
    date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    return day


def _validate_period(period: str) -> tuple[str, str]:
    """period (YYYY-MM または YYYY-MM-DD) を検証し (period, month) を返す。"""
    if not isinstance(period, str):
        raise ValueError(f"period must be YYYY-MM or YYYY-MM-DD: {period!r}")
    if _MONTH_RE.match(period):
        return period, _validate_month(period)
    if _DAY_RE.match(period):
        _validate_day(period)
        return period, period[:7]
    raise ValueError(f"period must be YYYY-MM or YYYY-MM-DD: {period!r}")


def _validate_member_path(path: str) -> None:
    if (
        not path
        or path.startswith("/")
        or "\\" in path
        or ".." in path.split("/")
    ):
        raise ValueError(f"invalid pack member path: {path!r}")


def _resolve_member(path: str) -> tuple[PackKind, str]:
    """部材パスから (kind, month) を解決する。"""
    raw_match = _RAW_MEMBER_RE.match(path)
    if raw_match:
        y, m, d = (int(v) for v in raw_match.groups())
        date(y, m, d)
        return "raw", f"{y:04d}-{m:02d}"
    stmt_match = _STATEMENTS_DOC_MEMBER_RE.match(path)
    if stmt_match:
        y, m = (int(v) for v in stmt_match.groups())
        date(y, m, 1)
        return "statements-doc", f"{y:04d}-{m:02d}"
    raise ValueError(f"cannot resolve pack kind/month for path: {path!r}")


def _atomic_write_bytes(dest: Path, data: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=".pack-tmp-")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp_name, dest)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _atomic_install_file(src: Path, dest: Path) -> None:
    """src を dest へ原子的に配置する (通常ファイルは zero-copy replace)。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if src.resolve() == dest.resolve() and not src.is_symlink():
        return
    if not src.is_symlink():
        try:
            os.replace(src, dest)
            return
        except OSError:
            pass
    fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=".pack-tmp-")
    try:
        os.close(fd)
        shutil.copyfile(src, tmp_name)
        os.replace(tmp_name, dest)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


class HfPackRepository:
    """Hugging Face Hub 向けの `PackRepository` 実装。"""

    def __init__(
        self,
        repo: str = DEFAULT_REPO,
        *,
        token: str | None = None,
        max_wait_sec: float = RATE_LIMIT_MAX_WAIT_SEC,
        max_total_wait_sec: float = RATE_LIMIT_MAX_TOTAL_WAIT_SEC,
        default_wait_sec: float = RATE_LIMIT_DEFAULT_WAIT_SEC,
        jitter_sec: float = RATE_LIMIT_JITTER_SEC,
        min_commit_interval_sec: float = 0.0,
        range_timeout_sec: float = DEFAULT_RANGE_TIMEOUT_SEC,
        backoff_delays: Sequence[float] = RETRY_BACKOFF_DELAYS,
        api: Any = None,
        http_opener: Callable[..., Any] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
        jitter_fn: Callable[[float], float] | None = None,
        download_fn: Callable[..., str] | None = None,
    ) -> None:
        self._repo = repo
        self._token = (
            token if token is not None else os.environ.get("HF_TOKEN")
        ) or None
        self._max_wait_sec = max_wait_sec
        self._max_total_wait_sec = max_total_wait_sec
        self._default_wait_sec = default_wait_sec
        self._jitter_sec = jitter_sec
        self._min_commit_interval_sec = min_commit_interval_sec
        self._range_timeout_sec = range_timeout_sec
        self._backoff_delays = tuple(backoff_delays)
        self._api = api if api is not None else HfApi()
        self._http_opener = http_opener or urllib.request.urlopen
        self._sleep = sleep_fn
        self._monotonic = monotonic_fn
        self._jitter = (
            jitter_fn
            if jitter_fn is not None
            else (lambda upper: random.uniform(0.0, upper))
        )
        self._download_fn = download_fn or hf_hub_download
        self._last_commit_at: float | None = None

    def _with_backoff(self, what: str, fn: Callable[[], Any]) -> Any:
        for attempt in range(len(self._backoff_delays) + 1):
            try:
                return fn()
            except Exception as exc:
                status = _http_status(exc)
                retryable = (
                    status == 429
                    or (status is not None and status >= 500)
                    or (status is None and isinstance(exc, OSError))
                )
                if attempt >= len(self._backoff_delays) or not retryable:
                    raise
                print(
                    f"{what}: retry {attempt + 1} after {type(exc).__name__}",
                    file=sys.stderr,
                )
                self._sleep(self._backoff_delays[attempt])

    def exists(
        self, paths: Sequence[str], *, revision: str | None = None
    ) -> dict[str, RemoteObjectInfo]:
        path_list = list(paths)
        if not path_list:
            return {}
        infos = self._with_backoff(
            "get_paths_info",
            lambda: self._api.get_paths_info(
                self._repo,
                path_list,
                repo_type="dataset",
                revision=revision,
                token=self._token,
            ),
        )
        out: dict[str, RemoteObjectInfo] = {}
        for info in infos:
            size = getattr(info, "size", None)
            if size is None:
                continue
            oid = getattr(info, "blob_id", None)
            if oid is None:
                oid = getattr(info, "oid", None)
            if oid is None:
                lfs = getattr(info, "lfs", None)
                oid = getattr(lfs, "sha256", None) if lfs is not None else None
            out[info.path] = RemoteObjectInfo(oid=oid, size=size)
        return out

    def download(
        self,
        path: str,
        dest: Path,
        *,
        revision: str | None = None,
        force: bool = False,
    ) -> bool:
        dest = Path(dest)
        with tempfile.TemporaryDirectory(prefix="pack-dl-") as tmp_dir:
            try:
                got = self._with_backoff(
                    f"download {path}",
                    lambda: self._download_fn(
                        repo_id=self._repo,
                        filename=path,
                        repo_type="dataset",
                        revision=revision,
                        local_dir=tmp_dir,
                        force_download=force,
                        token=self._token,
                    ),
                )
            except EntryNotFoundError:
                return False
            except Exception as exc:
                if _http_status(exc) == 404:
                    return False
                raise
            _atomic_install_file(Path(got), dest)
            return True

    def read_range(
        self,
        path: str,
        offset: int,
        size: int,
        *,
        revision: str | None = None,
    ) -> bytes:
        if offset < 0 or size < 0:
            raise ValueError(
                f"invalid range for {path}: offset={offset}, size={size}"
            )
        if size == 0:
            return b""
        encoded_path = urllib.parse.quote(path, safe="/")
        url = pack.HF_BASE.format(repo=self._repo, path=encoded_path)
        if revision:
            encoded_rev = urllib.parse.quote(revision, safe="")
            url = url.replace("/resolve/main/", f"/resolve/{encoded_rev}/")
        headers = {"Range": f"bytes={offset}-{offset + size - 1}"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        req = urllib.request.Request(url, headers=headers)

        def fetch_once() -> bytes:
            with self._http_opener(
                req, timeout=self._range_timeout_sec
            ) as resp:
                data = resp.read(size + 1)
            if len(data) != size:
                raise _ShortRangeReadError(
                    f"short range read for {path}: "
                    f"expected {size} bytes, got {len(data)}"
                )
            return data

        return self._with_backoff(f"range {path}", fetch_once)

    def commit(
        self, operations: Mapping[str, Path], message: str
    ) -> CommitOutcome:
        if not operations:
            return "no_changes"
        if (
            self._min_commit_interval_sec > 0
            and self._last_commit_at is not None
        ):
            wait = self._min_commit_interval_sec - (
                self._monotonic() - self._last_commit_at
            )
            if wait > 0:
                self._sleep(wait)

        ops = [
            CommitOperationAdd(
                path_in_repo=repo_path, path_or_fileobj=str(local_path)
            )
            for repo_path, local_path in sorted(operations.items())
        ]
        attempt = 0
        waited_total = 0.0
        while True:
            try:
                self._api.create_commit(
                    repo_id=self._repo,
                    repo_type="dataset",
                    operations=ops,
                    commit_message=message,
                    token=self._token,
                )
                self._last_commit_at = self._monotonic()
                return "committed"
            except Exception as exc:
                status = _http_status(exc)
                if status in (409, 412):
                    raise PackConflictError(
                        f"commit conflict (HTTP {status}): {message}"
                    ) from exc
                if _is_no_changes_error(exc):
                    self._last_commit_at = self._monotonic()
                    return "no_changes"
                if status == 429:
                    wait = _retry_after_sec(exc)
                    if wait is None:
                        wait = self._default_wait_sec
                    jitter = (
                        self._jitter(self._jitter_sec)
                        if self._jitter_sec > 0
                        else 0.0
                    )
                    wait += jitter
                    if (
                        wait > self._max_wait_sec
                        or waited_total + wait > self._max_total_wait_sec
                    ):
                        print(
                            f"pack commit: rate limit wait {wait:.0f}s "
                            "exceeds cap, giving up",
                            file=sys.stderr,
                        )
                        raise
                    print(
                        f"pack commit: rate limited (429), waiting "
                        f"{wait:.0f}s before retry",
                        file=sys.stderr,
                    )
                    self._sleep(wait)
                    waited_total += wait
                    continue
                retryable = (
                    (status is not None and status >= 500)
                    or (status is None and isinstance(exc, OSError))
                )
                if attempt >= len(self._backoff_delays) or not retryable:
                    raise
                print(
                    f"pack commit: retry {attempt + 1} after "
                    f"{type(exc).__name__}",
                    file=sys.stderr,
                )
                self._sleep(self._backoff_delays[attempt])
                attempt += 1


def _pack_fingerprint(
    info: RemoteObjectInfo | None,
) -> tuple[Any, ...]:
    if info is None:
        return ("absent",)
    if info.oid is not None:
        return ("oid", info.oid)
    return ("size", info.size)


class HfPackStore:
    """パック保管庫の状態確認・二重読み取得・原子的コミットを提供する深モジュール。"""

    def __init__(
        self,
        repo: str = DEFAULT_REPO,
        *,
        work_dir: str | Path,
        revision: str | None = None,
        token: str | None = None,
        storage: PackRepository | None = None,
        min_commit_interval_sec: float = 0.0,
    ) -> None:
        self._repo = repo
        self._work_dir = Path(work_dir).resolve()
        self._revision = revision
        self._token = (
            token if token is not None else os.environ.get("HF_TOKEN")
        ) or None
        self._storage: PackRepository = (
            storage
            if storage is not None
            else HfPackRepository(
                repo,
                token=self._token,
                min_commit_interval_sec=min_commit_interval_sec,
            )
        )
        self._index_cache: dict[
            tuple[PackKind, str, str | None], dict[str, dict[str, Any]]
        ] = {}
        self._index_lock = threading.Lock()

    def _scratch_root(self) -> Path:
        root = self._work_dir / "pack-store-scratch"
        root.mkdir(parents=True, exist_ok=True)
        return root

    def _get_cached_index(
        self, kind: PackKind, month: str
    ) -> dict[str, dict[str, Any]]:
        key = (kind, month, self._revision)
        with self._index_lock:
            cached = self._index_cache.get(key)
            if cached is not None:
                return cached
            idx_path = pack.index_path(kind, month)
            with tempfile.TemporaryDirectory(
                dir=self._scratch_root(), prefix="idx-"
            ) as tmp_dir:
                local = Path(tmp_dir) / "index.jsonl"
                found = self._storage.download(
                    idx_path, local, revision=self._revision
                )
                if not found:
                    rows: dict[str, dict[str, Any]] = {}
                else:
                    rows = {
                        r["path"]: r
                        for r in pack.parse_index(local.read_bytes())
                    }
            self._index_cache[key] = rows
            return rows

    def _invalidate_index_cache(self, kind: PackKind, month: str) -> None:
        with self._index_lock:
            self._index_cache.pop((kind, month, self._revision), None)
            if self._revision is not None:
                self._index_cache.pop((kind, month, None), None)

    def status(
        self, kind: PackKind, month: str, *, days: Iterable[str] = ()
    ) -> PackStatus:
        """対象月のパック索引と指定日・月次パックの存在状態を返す。"""
        kind = _validate_kind(kind)
        month = _validate_month(month)
        idx_path = pack.index_path(kind, month)
        pack_paths = [pack.pack_path(kind, month)]
        for day in sorted(set(days)):
            _validate_day(day)
            if day[:7] != month:
                raise ValueError(
                    f"day {day!r} does not belong to month {month!r}"
                )
            pack_paths.append(pack.pack_path(kind, day))

        info = self._storage.exists(
            [idx_path, *pack_paths], revision=self._revision
        )
        existing_index = idx_path in info
        existing_packs = frozenset(p for p in pack_paths if p in info)
        indexed_paths: frozenset[str] = frozenset()
        if existing_index:
            with tempfile.TemporaryDirectory(
                dir=self._scratch_root(), prefix="status-"
            ) as tmp_dir:
                local = Path(tmp_dir) / "index.jsonl"
                if not self._storage.download(
                    idx_path, local, revision=self._revision
                ):
                    raise RuntimeError(
                        "existing pack index listed but not downloadable: "
                        f"{idx_path}"
                    )
                rows = pack.parse_index(local.read_bytes())
                indexed_paths = frozenset(r["path"] for r in rows)
        return PackStatus(
            kind=kind,
            month=month,
            indexed_paths=indexed_paths,
            existing_index=existing_index,
            existing_packs=existing_packs,
        )

    def fetch(
        self,
        path: str,
        dest: str | Path | None = None,
        *,
        prefer_unpacked: bool = True,
        missing_ok: bool = False,
    ) -> FetchResult | None:
        """部材を個別ファイル優先 (既定) またはパック Range 取得で取得する。"""
        kind, month = _resolve_member(path)
        dest_path = (
            Path(dest)
            if dest is not None
            else self._work_dir / "fetched" / path
        )

        if prefer_unpacked:
            with tempfile.TemporaryDirectory(
                dir=self._scratch_root(), prefix="fetch-"
            ) as tmp_dir:
                tmp_file = Path(tmp_dir) / "member"
                if self._storage.download(
                    path, tmp_file, revision=self._revision
                ):
                    size = tmp_file.stat().st_size
                    _atomic_install_file(tmp_file, dest_path)
                    return FetchResult(
                        local_path=dest_path,
                        source="unpacked",
                        size=size,
                        sha256=None,
                    )

        row = self._get_cached_index(kind, month).get(path)
        if row is None:
            if missing_ok:
                return None
            raise FileNotFoundError(f"pack member not found: {path}")

        if row["size"] == 0:
            body = b""
        else:
            body = self._storage.read_range(
                row["pack"],
                row["offset"],
                row["size"],
                revision=self._revision,
            )
        actual_sha = pack.sha256_bytes(body)
        if len(body) != row["size"] or actual_sha != row["sha256"]:
            raise ValueError(f"pack member mismatch: {path}")
        _atomic_write_bytes(dest_path, body)
        return FetchResult(
            local_path=dest_path,
            source="pack",
            size=len(body),
            sha256=actual_sha,
        )

    def commit(
        self,
        kind: PackKind,
        period: str,
        members: Mapping[str, str | Path],
        *,
        message: str,
        overwrite: bool = False,
        extra_files: Mapping[str, str | Path] | None = None,
        verify: VerifyMode = "presence",
        max_conflict_retries: int = 3,
    ) -> CommitResult:
        """部材を既存パックと統合して単一コミットで配置し、指定強度で検証する。"""
        kind = _validate_kind(kind)
        period, month = _validate_period(period)
        if verify not in _VALID_VERIFY_MODES:
            raise ValueError(f"unsupported verify mode: {verify!r}")
        if max_conflict_retries < 0:
            raise ValueError("max_conflict_retries must be >= 0")

        pack_repo_path = pack.pack_path(kind, period)
        index_repo_path = pack.index_path(kind, month)
        extra_map = {k: Path(v) for k, v in (extra_files or {}).items()}
        for reserved in (pack_repo_path, index_repo_path):
            if reserved in extra_map:
                raise ValueError(
                    f"extra_files must not override {reserved!r}"
                )

        incoming_paths: dict[str, Path] = {}
        incoming_sha: dict[str, str] = {}
        for member_path, local in members.items():
            _validate_member_path(member_path)
            local_path = Path(local)
            incoming_paths[member_path] = local_path
            incoming_sha[member_path] = pack.sha256_file(local_path)

        with tempfile.TemporaryDirectory(
            dir=self._scratch_root(), prefix="commit-"
        ) as tmp_dir:
            scratch = Path(tmp_dir)
            existing_tar = scratch / "existing.tar"
            existing_dir = scratch / "existing"
            index_download = scratch / "remote-index.jsonl"
            built_tar = scratch / "pack.tar"
            built_index = scratch / "index.jsonl"
            readback_dir = scratch / "readback"

            last_pack_fp: tuple[Any, ...] | None = None
            carried_members: dict[str, Path] = {}
            carried_sha: dict[str, str] = {}
            existing_pack_sha: str | None = None
            built_rows: list[dict[str, Any]] = []
            built_pack_sha = ""
            built_pack_size = 0
            merged_index_rows: list[dict[str, Any]] = []
            merged_index_bytes = b""
            commit_outcome: Literal["committed", "no_changes", "skipped"] = (
                "skipped"
            )
            attempts = 0

            for attempt in range(max_conflict_retries + 1):
                attempts = attempt + 1
                info_map = self._storage.exists(
                    [pack_repo_path, index_repo_path]
                )
                pack_info = info_map.get(pack_repo_path)
                index_info = info_map.get(index_repo_path)
                pack_fp = _pack_fingerprint(pack_info)

                # 書き込みではキャッシュを信じず、毎回最新の遠隔索引を取得する。
                existing_index_bytes: bytes | None = None
                index_rows: list[dict[str, Any]] = []
                if index_info is not None:
                    if not self._storage.download(
                        index_repo_path, index_download, force=True
                    ):
                        raise RuntimeError(
                            "existing pack index listed but not downloadable: "
                            f"{index_repo_path}"
                        )
                    existing_index_bytes = index_download.read_bytes()
                    index_rows = pack.parse_index(existing_index_bytes)

                # 遠隔パックは初回または oid/有無/サイズ変化時のみ再取得・再展開する。
                if last_pack_fp != pack_fp:
                    shutil.rmtree(existing_dir, ignore_errors=True)
                    if existing_tar.exists():
                        existing_tar.unlink()
                    carried_members = {}
                    carried_sha = {}
                    existing_pack_sha = None
                    if pack_info is not None:
                        if not self._storage.download(
                            pack_repo_path, existing_tar, force=True
                        ):
                            raise RuntimeError(
                                "existing pack listed but not downloadable: "
                                f"{pack_repo_path}"
                            )
                        existing_pack_sha = pack.sha256_file(existing_tar)
                        extracted = pack.extract_pack_file(
                            existing_tar, existing_dir
                        )
                        existing_tar.unlink()
                        carried_members = {
                            p: Path(lp) for p, lp in extracted.items()
                        }
                        carried_sha = {
                            p: pack.sha256_file(lp)
                            for p, lp in carried_members.items()
                        }
                    last_pack_fp = pack_fp

                    for member_path, new_sha in incoming_sha.items():
                        old_sha = carried_sha.get(member_path)
                        if (
                            old_sha is not None
                            and old_sha != new_sha
                            and not overwrite
                        ):
                            raise PackMemberConflictError(
                                f"pack member conflict for {member_path}: "
                                f"existing sha256={old_sha}, "
                                f"new sha256={new_sha}"
                            )

                    merged_members = dict(carried_members)
                    merged_members.update(incoming_paths)
                    if not merged_members:
                        raise ValueError(
                            f"no members to pack for {pack_repo_path}"
                        )

                    built_rows = pack.build_pack_file(
                        merged_members, pack_repo_path, built_tar
                    )
                    expected_sha = dict(carried_sha)
                    expected_sha.update(incoming_sha)
                    if {r["path"]: r["sha256"] for r in built_rows} != (
                        expected_sha
                    ):
                        raise RuntimeError("pack members differ from inputs")
                    if not pack.verify_pack_file(built_tar, built_rows):
                        raise RuntimeError(
                            f"pack verify failed: {pack_repo_path}"
                        )
                    built_pack_sha = pack.sha256_file(built_tar)
                    built_pack_size = built_tar.stat().st_size

                merged_index_rows = pack.merge_index(index_rows, built_rows)
                merged_index_bytes = pack.index_bytes(merged_index_rows)

                already_packed = (
                    not extra_map
                    and existing_pack_sha is not None
                    and existing_pack_sha == built_pack_sha
                    and existing_index_bytes is not None
                    and existing_index_bytes == merged_index_bytes
                )
                if already_packed:
                    commit_outcome = "skipped"
                    break

                built_index.write_bytes(merged_index_bytes)
                operations: dict[str, Path] = {
                    pack_repo_path: built_tar,
                    index_repo_path: built_index,
                }
                operations.update(extra_map)
                try:
                    commit_outcome = self._storage.commit(operations, message)
                    break
                except PackConflictError:
                    if attempt >= max_conflict_retries:
                        raise
                    continue

            shutil.rmtree(existing_dir, ignore_errors=True)
            if commit_outcome in ("committed", "no_changes"):
                self._invalidate_index_cache(kind, month)

            if verify == "presence":
                after = self._storage.exists(
                    [pack_repo_path, index_repo_path]
                )
                if pack_repo_path not in after or index_repo_path not in after:
                    raise RuntimeError(
                        "pack or index missing after commit: "
                        f"{pack_repo_path}, {index_repo_path}"
                    )
            elif verify == "full":
                # 月次パック (~3.7GB) のディスク消費を抑えるため読み戻し前に削除する。
                if built_tar.exists():
                    built_tar.unlink()
                readback_dir.mkdir(parents=True, exist_ok=True)
                remote_pack = readback_dir / "pack.tar"
                remote_index = readback_dir / "index.jsonl"
                if not self._storage.download(
                    pack_repo_path, remote_pack, force=True
                ):
                    raise RuntimeError(
                        "packed file not readable after commit: "
                        f"{pack_repo_path}"
                    )
                if not self._storage.download(
                    index_repo_path, remote_index, force=True
                ):
                    raise RuntimeError(
                        "pack index not readable after commit: "
                        f"{index_repo_path}"
                    )
                remote_index_bytes = remote_index.read_bytes()
                if remote_index_bytes != merged_index_bytes:
                    raise RuntimeError("remote index differs from local")
                if pack.sha256_file(remote_pack) != built_pack_sha:
                    raise RuntimeError("remote pack differs from local")
                remote_rows = pack.parse_index(remote_index_bytes)
                pack_rows = [
                    r for r in remote_rows if r["pack"] == pack_repo_path
                ]
                if not pack.verify_pack_file(remote_pack, pack_rows):
                    raise RuntimeError("remote pack verification failed")

            return CommitResult(
                kind=kind,
                period=period,
                pack_path=pack_repo_path,
                index_path=index_repo_path,
                pack_sha256=built_pack_sha,
                pack_size=built_pack_size,
                index_size=len(merged_index_bytes),
                carried_members=len(carried_members),
                packed_members=len(built_rows),
                member_paths=frozenset(r["path"] for r in built_rows),
                uploaded=(commit_outcome == "committed"),
                already_packed=(commit_outcome == "skipped"),
                no_changes=(commit_outcome == "no_changes"),
                verified=True,
                verify_mode=verify,
                attempts=attempts,
            )
