"""テスト用のメモリ内 PackRepository 実装。"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import hashlib
from pathlib import Path
import threading

from pipeline.pack_store import (
    CommitOutcome,
    PackConflictError,
    RemoteObjectInfo,
)


def _oid_of(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


class InMemoryPackRepository:
    """`PackRepository` の共有インメモリ偽実装。

    revision ごとのスナップショット、oid 追跡、および以下の障害注入を支える:
    - commit_hooks: commit ごとに先に呼ばれるフック (409/412 競合や並行書き込み模擬)
    - next_commit_outcome: 指定回数だけ `"no_changes"` 等の結果を強制
    - undownloadable: exists() では見せるが download() では False を返すパス集合
    - download_errors: download() で例外を送出するパス -> 例外辞書
    - range_override: (path, offset, size) -> bytes の差し替え (破損/短読模擬)
    - drop_on_commit: commit() が `"committed"` を返すのに遠隔へ反映しないパス集合
    """

    def __init__(
        self,
        initial: Mapping[str, bytes] | None = None,
        *,
        revisions: Mapping[str, Mapping[str, bytes]] | None = None,
        omit_oid: bool = False,
    ) -> None:
        self._lock = threading.Lock()
        self.files: dict[str, bytes] = dict(initial or {})
        self.revisions: dict[str, dict[str, bytes]] = {
            rev: dict(mapping) for rev, mapping in (revisions or {}).items()
        }
        self.omit_oid = omit_oid
        self.undownloadable: set[str] = set()
        self.download_errors: dict[str, Exception] = {}
        self.range_override: Callable[[str, int, int, bytes], bytes] | None = None
        self.drop_on_commit: set[str] = set()
        self.commit_hooks: list[
            Callable[[InMemoryPackRepository, Mapping[str, Path], str], None]
        ] = []
        self.force_no_changes_count: int = 0
        self.conflicts_remaining: int = 0
        self.after_conflict_hook: (
            Callable[[InMemoryPackRepository], None] | None
        ) = None

        # 呼び出し記録
        self.exists_calls: list[tuple[tuple[str, ...], str | None]] = []
        self.download_calls: list[tuple[str, str | None, bool]] = []
        self.range_calls: list[tuple[str, int, int, str | None]] = []
        self.commit_calls: list[tuple[dict[str, bytes], str]] = []

    def _store_for(self, revision: str | None) -> dict[str, bytes]:
        if revision is None:
            return self.files
        return self.revisions.get(revision, {})

    def set_file(
        self, path: str, data: bytes, *, revision: str | None = None
    ) -> None:
        with self._lock:
            if revision is None:
                self.files[path] = data
            else:
                self.revisions.setdefault(revision, {})[path] = data

    def exists(
        self, paths: Sequence[str], *, revision: str | None = None
    ) -> dict[str, RemoteObjectInfo]:
        path_list = list(paths)
        with self._lock:
            self.exists_calls.append((tuple(path_list), revision))
            store = self._store_for(revision)
            out: dict[str, RemoteObjectInfo] = {}
            for path in path_list:
                if path in store:
                    data = store[path]
                    oid = None if self.omit_oid else _oid_of(data)
                    out[path] = RemoteObjectInfo(oid=oid, size=len(data))
            return out

    def download(
        self,
        path: str,
        dest: Path,
        *,
        revision: str | None = None,
        force: bool = False,
    ) -> bool:
        with self._lock:
            self.download_calls.append((path, revision, force))
            if path in self.download_errors:
                raise self.download_errors[path]
            if path in self.undownloadable:
                return False
            store = self._store_for(revision)
            if path not in store:
                return False
            data = store[path]
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        return True

    def read_range(
        self,
        path: str,
        offset: int,
        size: int,
        *,
        revision: str | None = None,
    ) -> bytes:
        with self._lock:
            self.range_calls.append((path, offset, size, revision))
            store = self._store_for(revision)
            if path not in store:
                raise FileNotFoundError(f"missing remote file: {path}")
            body = store[path][offset : offset + size]
            override = self.range_override
        if override is not None:
            return override(path, offset, size, body)
        return body

    def commit(
        self, operations: Mapping[str, Path], message: str
    ) -> CommitOutcome:
        payload = {
            repo_path: Path(local_path).read_bytes()
            for repo_path, local_path in operations.items()
        }
        if self.commit_hooks:
            hook = self.commit_hooks.pop(0)
            hook(self, operations, message)
        with self._lock:
            self.commit_calls.append((payload, message))
            if self.conflicts_remaining > 0:
                self.conflicts_remaining -= 1
                hook_after = self.after_conflict_hook
                # ロック外でフックを呼んで set_file() の再入デッドロックを避ける。
            else:
                hook_after = None
                if self.force_no_changes_count > 0:
                    self.force_no_changes_count -= 1
                    return "no_changes"
                for repo_path, data in payload.items():
                    if repo_path not in self.drop_on_commit:
                        self.files[repo_path] = data
                return "committed"
        if hook_after is not None:
            hook_after(self)
        raise PackConflictError(f"simulated commit conflict: {message}")
