"""pipeline.pack_store の境界・契約テスト。"""
from __future__ import annotations

import concurrent.futures
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import urllib.error

from huggingface_hub.errors import EntryNotFoundError, HfHubHTTPError

from pipeline import pack
from pipeline.pack_store import (
    HfPackRepository,
    HfPackStore,
    PackConflictError,
    PackMemberConflictError,
    RATE_LIMIT_DEFAULT_WAIT_SEC,
    RATE_LIMIT_MAX_WAIT_SEC,
    RemoteObjectInfo,
)
from tests.fake_pack_repo import InMemoryPackRepository


class _FakeResponse:
    def __init__(
        self,
        status_code: int,
        *,
        headers: dict[str, str] | None = None,
        text: str = "",
    ) -> None:
        self.status_code = status_code
        self.headers = headers or {}
        self.text = text
        self.request = None


def _http_error(
    status_code: int,
    message: str = "error",
    *,
    headers: dict[str, str] | None = None,
    server_message: str | None = None,
) -> HfHubHTTPError:
    return HfHubHTTPError(
        message,
        response=_FakeResponse(status_code, headers=headers, text=message),
        server_message=server_message,
    )


class _FakeUrlResponse:
    def __init__(self, body: bytes) -> None:
        self._buf = io.BytesIO(body)

    def read(self, size: int = -1) -> bytes:
        return self._buf.read(size)

    def __enter__(self) -> _FakeUrlResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def _write_local(root: Path, rel: str, data: bytes) -> Path:
    dest = root / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    return dest


def _seed_pack(
    repo: InMemoryPackRepository,
    kind: str,
    period: str,
    members: dict[str, bytes],
    *,
    extra_index_rows: list[dict[str, object]] | None = None,
    revision: str | None = None,
) -> tuple[str, str, bytes, list[dict[str, object]]]:
    month = period[:7]
    p_path = pack.pack_path(kind, period)
    i_path = pack.index_path(kind, month)
    blob, rows = pack.build_pack(members, p_path)
    all_rows = pack.merge_index(extra_index_rows or [], rows)
    repo.set_file(p_path, blob, revision=revision)
    repo.set_file(i_path, pack.index_bytes(all_rows), revision=revision)
    return p_path, i_path, blob, all_rows


class PackStoreStatusTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.work_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_status_missing_month(self) -> None:
        repo = InMemoryPackRepository()
        store = HfPackStore(work_dir=self.work_dir, storage=repo)
        st = store.status("raw", "2026-12", days=["2026-12-01", "2026-12-02"])
        self.assertEqual(st.kind, "raw")
        self.assertEqual(st.month, "2026-12")
        self.assertFalse(st.existing_index)
        self.assertEqual(st.existing_packs, frozenset())
        self.assertEqual(st.indexed_paths, frozenset())

    def test_status_reports_index_and_existing_packs(self) -> None:
        repo = InMemoryPackRepository()
        m1 = "raw/edinet/2026/12/01/zip/S100A.zip"
        m2 = "raw/edinet/2026/12/02/pdf/S100B.pdf"
        day1_pack, _, _, rows1 = _seed_pack(
            repo, "raw", "2026-12-01", {m1: b"zip-1"}
        )
        month_pack, _, _, _ = _seed_pack(
            repo,
            "raw",
            "2026-12",
            {m2: b"pdf-2"},
            extra_index_rows=rows1,
        )
        store = HfPackStore(work_dir=self.work_dir, storage=repo)
        st = store.status(
            "raw", "2026-12", days=["2026-12-01", "2026-12-03"]
        )
        self.assertTrue(st.existing_index)
        self.assertEqual(
            st.existing_packs, frozenset({day1_pack, month_pack})
        )
        self.assertEqual(st.indexed_paths, frozenset({m1, m2}))

    def test_status_listed_but_undownloadable_index_fails_closed(self) -> None:
        repo = InMemoryPackRepository()
        _, i_path, _, _ = _seed_pack(
            repo,
            "raw",
            "2026-12-01",
            {"raw/edinet/2026/12/01/zip/S100A.zip": b"abc"},
        )
        repo.undownloadable.add(i_path)
        store = HfPackStore(work_dir=self.work_dir, storage=repo)
        with self.assertRaisesRegex(RuntimeError, "not downloadable"):
            store.status("raw", "2026-12")

    def test_status_rejects_day_outside_month(self) -> None:
        repo = InMemoryPackRepository()
        store = HfPackStore(work_dir=self.work_dir, storage=repo)
        with self.assertRaises(ValueError):
            store.status("raw", "2026-12", days=["2026-11-30"])


class PackStoreFetchTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.work_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_fetch_prefers_unpacked_by_default(self) -> None:
        path = "raw/edinet/2026/12/01/zip/S100A.zip"
        repo = InMemoryPackRepository({path: b"unpacked-body"})
        _seed_pack(repo, "raw", "2026-12-01", {path: b"packed-body"})
        store = HfPackStore(work_dir=self.work_dir, storage=repo)
        dest = self.work_dir / "out.zip"

        res = store.fetch(path, dest)
        assert res is not None
        self.assertEqual(res.source, "unpacked")
        self.assertEqual(res.local_path, dest)
        self.assertEqual(res.size, len(b"unpacked-body"))
        self.assertIsNone(res.sha256)
        self.assertEqual(dest.read_bytes(), b"unpacked-body")
        self.assertEqual(repo.range_calls, [])

    def test_fetch_falls_back_to_pack_and_verifies_sha256(self) -> None:
        path = "raw/edinet/2026/12/01/pdf/S100B.pdf"
        repo = InMemoryPackRepository()
        _seed_pack(repo, "raw", "2026-12-01", {path: b"%PDF-1.7 test"})
        store = HfPackStore(work_dir=self.work_dir, storage=repo)
        dest = self.work_dir / "doc.pdf"

        res = store.fetch(path, dest)
        assert res is not None
        self.assertEqual(res.source, "pack")
        self.assertEqual(res.size, len(b"%PDF-1.7 test"))
        self.assertEqual(res.sha256, pack.sha256_bytes(b"%PDF-1.7 test"))
        self.assertEqual(dest.read_bytes(), b"%PDF-1.7 test")

    def test_fetch_prefer_unpacked_false_reads_pack_directly(self) -> None:
        path = "statements/doc/2026-12/S100C.json"
        repo = InMemoryPackRepository({path: b'{"from":"unpacked"}'})
        _seed_pack(
            repo, "statements-doc", "2026-12", {path: b'{"from":"pack"}'}
        )
        store = HfPackStore(work_dir=self.work_dir, storage=repo)
        dest = self.work_dir / "stmt.json"

        res = store.fetch(path, dest, prefer_unpacked=False)
        assert res is not None
        self.assertEqual(res.source, "pack")
        self.assertEqual(dest.read_bytes(), b'{"from":"pack"}')
        # 個別ファイルに対する download は発生していないこと。
        self.assertFalse(any(p == path for p, _, _ in repo.download_calls))

    def test_fetch_size_zero_skips_range_request(self) -> None:
        path = "statements/doc/2026-12/S100EMPTY.json"
        repo = InMemoryPackRepository()
        _seed_pack(repo, "statements-doc", "2026-12", {path: b""})
        store = HfPackStore(work_dir=self.work_dir, storage=repo)
        dest = self.work_dir / "empty.json"

        res = store.fetch(path, dest, prefer_unpacked=False)
        assert res is not None
        self.assertEqual(res.source, "pack")
        self.assertEqual(res.size, 0)
        self.assertEqual(res.sha256, pack.sha256_bytes(b""))
        self.assertEqual(dest.read_bytes(), b"")
        self.assertEqual(repo.range_calls, [])

    def test_fetch_missing_ok_true_and_false(self) -> None:
        repo = InMemoryPackRepository()
        store = HfPackStore(work_dir=self.work_dir, storage=repo)
        path = "raw/edinet/2026/12/05/zip/MISSING.zip"
        self.assertIsNone(store.fetch(path, missing_ok=True))
        with self.assertRaises(FileNotFoundError):
            store.fetch(path, missing_ok=False)

    def test_fetch_sha256_or_size_mismatch_raises_value_error(self) -> None:
        path = "raw/edinet/2026/12/01/zip/S100BAD.zip"
        repo = InMemoryPackRepository()
        _seed_pack(repo, "raw", "2026-12-01", {path: b"abcdef"})
        store = HfPackStore(work_dir=self.work_dir, storage=repo)
        dest = self.work_dir / "bad.zip"

        repo.range_override = lambda _p, _o, _s, _b: b"abcdeX"
        with self.assertRaisesRegex(ValueError, "mismatch"):
            store.fetch(path, dest, prefer_unpacked=False)
        self.assertFalse(dest.exists())

        repo.range_override = lambda _p, _o, _s, _b: b"abc"
        with self.assertRaisesRegex(ValueError, "mismatch"):
            store.fetch(path, dest, prefer_unpacked=False)
        self.assertFalse(dest.exists())

    def test_fetch_index_cache_is_thread_safe_and_reused(self) -> None:
        p1 = "statements/doc/2026-12/S100A.json"
        p2 = "statements/doc/2026-12/S100B.json"
        repo = InMemoryPackRepository()
        _, i_path, _, _ = _seed_pack(
            repo,
            "statements-doc",
            "2026-12",
            {p1: b'{"id":"A"}', p2: b'{"id":"B"}'},
        )
        store = HfPackStore(work_dir=self.work_dir, storage=repo)

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            futs = [
                pool.submit(
                    store.fetch,
                    p1 if i % 2 == 0 else p2,
                    self.work_dir / f"out-{i}.json",
                    prefer_unpacked=False,
                )
                for i in range(8)
            ]
            results = [f.result() for f in futs]

        self.assertEqual(len(results), 8)
        idx_downloads = [c for c in repo.download_calls if c[0] == i_path]
        self.assertEqual(len(idx_downloads), 1)

    def test_fetch_revision_pinning_propagates(self) -> None:
        path = "raw/edinet/2026/12/01/zip/S100REV.zip"
        repo = InMemoryPackRepository()
        _seed_pack(repo, "raw", "2026-12-01", {path: b"main-data"})
        _seed_pack(
            repo, "raw", "2026-12-01", {path: b"rev-data"}, revision="rev1"
        )
        store = HfPackStore(
            work_dir=self.work_dir, storage=repo, revision="rev1"
        )
        res = store.fetch(path, prefer_unpacked=False)
        assert res is not None
        self.assertEqual(res.local_path.read_bytes(), b"rev-data")
        self.assertTrue(
            all(rev == "rev1" for _, rev, _ in repo.download_calls)
        )
        self.assertTrue(
            all(rev == "rev1" for _, _, _, rev in repo.range_calls)
        )

    def test_fetch_rejects_unresolvable_path(self) -> None:
        store = HfPackStore(
            work_dir=self.work_dir, storage=InMemoryPackRepository()
        )
        with self.assertRaises(ValueError):
            store.fetch("silver/month=2026-12/silver.parquet")


class PackStoreCommitTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.work_dir = Path(self._tmp.name)
        self.src_dir = self.work_dir / "src"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_commit_member_conflict_fails_closed_by_default(self) -> None:
        member = "raw/edinet/2026/12/01/zip/S100A.zip"
        repo = InMemoryPackRepository()
        _seed_pack(repo, "raw", "2026-12-01", {member: b"original"})
        store = HfPackStore(work_dir=self.work_dir, storage=repo)
        incoming = _write_local(self.src_dir, "a.zip", b"modified")

        with self.assertRaises(PackMemberConflictError):
            store.commit(
                "raw",
                "2026-12-01",
                {member: incoming},
                message="conflict test",
            )
        self.assertEqual(repo.commit_calls, [])

    def test_commit_overwrite_true_replaces_member(self) -> None:
        member = "raw/edinet/2026/12/01/zip/S100A.zip"
        repo = InMemoryPackRepository()
        _seed_pack(repo, "raw", "2026-12-01", {member: b"original"})
        store = HfPackStore(work_dir=self.work_dir, storage=repo)
        incoming = _write_local(self.src_dir, "a.zip", b"modified")

        res = store.commit(
            "raw",
            "2026-12-01",
            {member: incoming},
            message="overwrite test",
            overwrite=True,
            verify="full",
        )
        self.assertTrue(res.uploaded)
        self.assertTrue(res.verified)
        fetched = store.fetch(member, prefer_unpacked=False)
        assert fetched is not None
        self.assertEqual(fetched.local_path.read_bytes(), b"modified")

    def test_commit_identical_sha256_is_idempotent_and_skips_upload(
        self,
    ) -> None:
        member = "raw/edinet/2026/12/01/zip/S100A.zip"
        repo = InMemoryPackRepository()
        _seed_pack(repo, "raw", "2026-12-01", {member: b"same-content"})
        store = HfPackStore(work_dir=self.work_dir, storage=repo)
        incoming = _write_local(self.src_dir, "a.zip", b"same-content")

        res = store.commit(
            "raw",
            "2026-12-01",
            {member: incoming},
            message="idempotent",
            verify="full",
        )
        self.assertTrue(res.already_packed)
        self.assertFalse(res.uploaded)
        self.assertTrue(res.verified)
        self.assertEqual(repo.commit_calls, [])

    def test_commit_extra_files_prevents_already_packed_and_commits_atomically(
        self,
    ) -> None:
        member = "statements/doc/2026-12/S100A.json"
        repo = InMemoryPackRepository()
        _seed_pack(repo, "statements-doc", "2026-12", {member: b'{"ok":true}'})
        store = HfPackStore(work_dir=self.work_dir, storage=repo)
        incoming = _write_local(self.src_dir, "a.json", b'{"ok":true}')
        ledger = _write_local(self.src_dir, "ledger.jsonl", b'{"doc":"A"}\n')
        ledger_repo = "statements/ledger/month=2026-12.jsonl"

        res = store.commit(
            "statements-doc",
            "2026-12",
            {member: incoming},
            extra_files={ledger_repo: ledger},
            message="checkpoint with ledger",
        )
        self.assertFalse(res.already_packed)
        self.assertTrue(res.uploaded)
        self.assertEqual(len(repo.commit_calls), 1)
        payload, _ = repo.commit_calls[0]
        self.assertIn(pack.pack_path("statements-doc", "2026-12"), payload)
        self.assertIn(pack.index_path("statements-doc", "2026-12"), payload)
        self.assertEqual(payload[ledger_repo], b'{"doc":"A"}\n')

    def test_commit_listed_but_undownloadable_pack_or_index_fails_closed(
        self,
    ) -> None:
        member = "raw/edinet/2026/12/01/zip/S100A.zip"
        other = "raw/edinet/2026/12/01/zip/S100B.zip"
        incoming = _write_local(self.src_dir, "b.zip", b"new")

        repo_pack = InMemoryPackRepository()
        p_path, _, _, _ = _seed_pack(
            repo_pack, "raw", "2026-12-01", {member: b"old"}
        )
        repo_pack.undownloadable.add(p_path)
        store_pack = HfPackStore(work_dir=self.work_dir / "p", storage=repo_pack)
        with self.assertRaisesRegex(RuntimeError, "not downloadable"):
            store_pack.commit(
                "raw", "2026-12-01", {other: incoming}, message="fail pack"
            )

        repo_idx = InMemoryPackRepository()
        _, i_path, _, _ = _seed_pack(
            repo_idx, "raw", "2026-12-01", {member: b"old"}
        )
        repo_idx.undownloadable.add(i_path)
        store_idx = HfPackStore(work_dir=self.work_dir / "i", storage=repo_idx)
        with self.assertRaisesRegex(RuntimeError, "not downloadable"):
            store_idx.commit(
                "raw", "2026-12-01", {other: incoming}, message="fail index"
            )

    def test_commit_409_index_only_change_does_not_redownload_pack(
        self,
    ) -> None:
        m_day1 = "raw/edinet/2026/12/01/zip/S100A.zip"
        m_day1_new = "raw/edinet/2026/12/01/zip/S100B.zip"
        m_day2 = "raw/edinet/2026/12/02/zip/S100C.zip"
        repo = InMemoryPackRepository()
        p_day1, i_path, _, rows_day1 = _seed_pack(
            repo, "raw", "2026-12-01", {m_day1: b"day1-a"}
        )

        # 初回コミット前にキャッシュを温めておき、commit が invalidate するかも確認。
        store = HfPackStore(work_dir=self.work_dir, storage=repo)
        self.assertIsNotNone(store.fetch(m_day1, prefer_unpacked=False))

        def concurrent_other_day_commit(r: InMemoryPackRepository) -> None:
            p2, _, _, _ = _seed_pack(
                r,
                "raw",
                "2026-12-02",
                {m_day2: b"day2-c"},
                extra_index_rows=rows_day1,
            )
            self.assertTrue(p2.endswith("02.tar"))

        repo.conflicts_remaining = 1
        repo.after_conflict_hook = concurrent_other_day_commit
        incoming = _write_local(self.src_dir, "b.zip", b"day1-b")

        res = store.commit(
            "raw",
            "2026-12-01",
            {m_day1_new: incoming},
            message="add day1 b",
        )
        self.assertEqual(res.attempts, 2)
        self.assertTrue(res.uploaded)

        # パックのダウンロードは初回のみ (索引だけ変わった再試行では再取得しない)。
        pack_downloads = [c for c in repo.download_calls if c[0] == p_day1]
        self.assertEqual(len(pack_downloads), 1)
        idx_downloads = [c for c in repo.download_calls if c[0] == i_path]
        # fetch 用 1 + commit attempt1 1 + commit attempt2 1 = 3
        self.assertEqual(len(idx_downloads), 3)

        # 統合後の索引に両日の部材が残っていること。
        rows = pack.parse_index(repo.files[i_path])
        self.assertEqual(
            {r["path"] for r in rows}, {m_day1, m_day1_new, m_day2}
        )
        # キャッシュが無効化され、再 fetch で新しい部材が取れること。
        got = store.fetch(m_day1_new, prefer_unpacked=False)
        assert got is not None
        self.assertEqual(got.local_path.read_bytes(), b"day1-b")

    def test_commit_409_pack_oid_change_redownloads_and_merges_pack(
        self,
    ) -> None:
        m_a = "raw/edinet/2026/12/01/zip/S100A.zip"
        m_b = "raw/edinet/2026/12/01/zip/S100B.zip"
        m_c = "raw/edinet/2026/12/01/zip/S100C.zip"
        repo = InMemoryPackRepository()
        p_path, i_path, _, _ = _seed_pack(
            repo, "raw", "2026-12-01", {m_a: b"a"}
        )

        def concurrent_same_pack_update(r: InMemoryPackRepository) -> None:
            _seed_pack(r, "raw", "2026-12-01", {m_a: b"a", m_c: b"c"})

        repo.conflicts_remaining = 1
        repo.after_conflict_hook = concurrent_same_pack_update
        store = HfPackStore(work_dir=self.work_dir, storage=repo)
        incoming = _write_local(self.src_dir, "b.zip", b"b")

        res = store.commit(
            "raw", "2026-12-01", {m_b: incoming}, message="add b"
        )
        self.assertEqual(res.attempts, 2)
        self.assertEqual(res.member_paths, frozenset({m_a, m_b, m_c}))
        # oid が変化したのでパックを2回ダウンロードしていること。
        pack_downloads = [c for c in repo.download_calls if c[0] == p_path]
        self.assertEqual(len(pack_downloads), 2)
        rows = pack.parse_index(repo.files[i_path])
        self.assertEqual({r["path"] for r in rows}, {m_a, m_b, m_c})

    def test_commit_409_without_oid_uses_size_change_detection(self) -> None:
        m_a = "raw/edinet/2026/12/01/zip/S100A.zip"
        m_b = "raw/edinet/2026/12/01/zip/S100B.zip"
        m_c = "raw/edinet/2026/12/01/zip/S100C.zip"
        repo = InMemoryPackRepository(omit_oid=True)
        p_path, _, _, _ = _seed_pack(
            repo, "raw", "2026-12-01", {m_a: b"a"}
        )
        repo.conflicts_remaining = 1
        repo.after_conflict_hook = lambda r: _seed_pack(
            r, "raw", "2026-12-01", {m_a: b"a", m_c: b"c" * 16384}
        )
        store = HfPackStore(work_dir=self.work_dir, storage=repo)
        incoming = _write_local(self.src_dir, "b.zip", b"b")

        res = store.commit(
            "raw", "2026-12-01", {m_b: incoming}, message="size fallback"
        )
        self.assertEqual(res.member_paths, frozenset({m_a, m_b, m_c}))
        pack_downloads = [c for c in repo.download_calls if c[0] == p_path]
        self.assertEqual(len(pack_downloads), 2)

    def test_commit_409_exhaustion_raises_conflict_error(self) -> None:
        m_a = "raw/edinet/2026/12/01/zip/S100A.zip"
        repo = InMemoryPackRepository()
        repo.conflicts_remaining = 5
        store = HfPackStore(work_dir=self.work_dir, storage=repo)
        incoming = _write_local(self.src_dir, "a.zip", b"a")

        with self.assertRaises(PackConflictError):
            store.commit(
                "raw",
                "2026-12-01",
                {m_a: incoming},
                message="always conflict",
                max_conflict_retries=2,
            )
        self.assertEqual(len(repo.commit_calls), 3)

    def test_commit_validates_period_and_reserved_extra_files(self) -> None:
        repo = InMemoryPackRepository()
        store = HfPackStore(work_dir=self.work_dir, storage=repo)
        incoming = _write_local(self.src_dir, "a.zip", b"a")
        m_a = "raw/edinet/2026/12/01/zip/S100A.zip"

        for bad_period in ("2026-13", "2026-12-32", "20261201", ""):
            with self.assertRaises(ValueError):
                store.commit(
                    "raw", bad_period, {m_a: incoming}, message="bad period"
                )

        with self.assertRaises(ValueError):
            store.commit(
                "raw",
                "2026-12-01",
                {m_a: incoming},
                extra_files={pack.pack_path("raw", "2026-12-01"): incoming},
                message="reserved override",
            )

    def test_commit_no_changes_is_idempotent_and_invalidates_cache(
        self,
    ) -> None:
        m_a = "raw/edinet/2026/12/01/zip/S100A.zip"
        repo = InMemoryPackRepository()
        store = HfPackStore(work_dir=self.work_dir, storage=repo)
        # 空の状態でキャッシュを作る
        self.assertIsNone(store.fetch(m_a, missing_ok=True))

        # コミット自体は no_changes を返すがキャッシュは無効化されること。
        repo.force_no_changes_count = 1
        incoming = _write_local(self.src_dir, "a.zip", b"hello")
        res = store.commit(
            "raw",
            "2026-12-01",
            {m_a: incoming},
            message="no changes test",
            verify="none",
        )
        self.assertTrue(res.no_changes)
        self.assertFalse(res.uploaded)
        self.assertFalse(res.already_packed)
        self.assertEqual(res.verify_mode, "none")
        # 次の fetch は古い空キャッシュを使わず索引を取り直す。
        idx_before = sum(
            1
            for p, _, _ in repo.download_calls
            if p == pack.index_path("raw", "2026-12")
        )
        self.assertIsNone(store.fetch(m_a, missing_ok=True))
        idx_after = sum(
            1
            for p, _, _ in repo.download_calls
            if p == pack.index_path("raw", "2026-12")
        )
        self.assertEqual(idx_after, idx_before + 1)

    def test_commit_invalidates_pinned_revision_index_cache(self) -> None:
        m_a = "raw/edinet/2026/12/01/zip/S100A.zip"
        m_b = "raw/edinet/2026/12/01/zip/S100B.zip"
        repo = InMemoryPackRepository()
        _seed_pack(repo, "raw", "2026-12-01", {m_a: b"rev-a"}, revision="rev1")
        store = HfPackStore(
            work_dir=self.work_dir, storage=repo, revision="rev1"
        )
        # 固定リビジョンの索引キャッシュを温める
        res = store.fetch(m_a, prefer_unpacked=False)
        self.assertIsNotNone(res)
        self.assertIn(("raw", "2026-12", "rev1"), store._index_cache)
        # None キーが併存している場合も同時に無効化されること
        store._index_cache[("raw", "2026-12", None)] = {}

        incoming = _write_local(self.src_dir, "b.zip", b"new-b")
        store.commit(
            "raw",
            "2026-12-01",
            {m_b: incoming},
            message="invalidate pinned rev",
            verify="none",
        )
        self.assertNotIn(("raw", "2026-12", "rev1"), store._index_cache)
        self.assertNotIn(("raw", "2026-12", None), store._index_cache)

        idx_before = sum(
            1
            for p, rev, _ in repo.download_calls
            if p == pack.index_path("raw", "2026-12") and rev == "rev1"
        )
        res2 = store.fetch(m_a, prefer_unpacked=False)
        self.assertIsNotNone(res2)
        idx_after = sum(
            1
            for p, rev, _ in repo.download_calls
            if p == pack.index_path("raw", "2026-12") and rev == "rev1"
        )
        self.assertEqual(idx_after, idx_before + 1)

    def test_commit_verify_modes_none_presence_full_and_tar_deleted_before_readback(
        self,
    ) -> None:
        m_a = "raw/edinet/2026/12/01/zip/S100A.zip"
        incoming = _write_local(self.src_dir, "a.zip", b"data-a")

        # verify="none": commit 後の exists() は呼ばない。
        repo_none = InMemoryPackRepository()
        store_none = HfPackStore(
            work_dir=self.work_dir / "none", storage=repo_none
        )
        res_none = store_none.commit(
            "raw",
            "2026-12-01",
            {m_a: incoming},
            message="none",
            verify="none",
        )
        self.assertEqual(len(repo_none.exists_calls), 1)
        self.assertEqual(res_none.verify_mode, "none")

        # verify="presence": 遠隔欠落を検出する。
        repo_pres = InMemoryPackRepository()
        p_path = pack.pack_path("raw", "2026-12-01")
        repo_pres.drop_on_commit.add(p_path)
        store_pres = HfPackStore(
            work_dir=self.work_dir / "pres", storage=repo_pres
        )
        with self.assertRaisesRegex(RuntimeError, "missing after commit"):
            store_pres.commit(
                "raw",
                "2026-12-01",
                {m_a: incoming},
                message="presence fail",
                verify="presence",
            )

        # verify="full": 読み戻し前にローカル pack.tar を消してから force=True で落とす。
        tar_existed_at_readback: list[bool] = []

        class _CheckingRepo(InMemoryPackRepository):
            def download(
                self,
                path: str,
                dest: Path,
                *,
                revision: str | None = None,
                force: bool = False,
            ) -> bool:
                if path == p_path and force:
                    scratch = full_work / "pack-store-scratch"
                    found_tar = list(scratch.rglob("pack.tar"))
                    tar_existed_at_readback.append(bool(found_tar))
                return super().download(
                    path, dest, revision=revision, force=force
                )

        full_work = self.work_dir / "full"
        repo_full = _CheckingRepo()
        store_full = HfPackStore(work_dir=full_work, storage=repo_full)
        res_full = store_full.commit(
            "raw",
            "2026-12-01",
            {m_a: incoming},
            message="full ok",
            verify="full",
        )
        self.assertTrue(res_full.verified)
        self.assertEqual(tar_existed_at_readback, [False])
        # force=True の読み戻しが pack と index 両方に発行されたこと。
        i_path = pack.index_path("raw", "2026-12")
        self.assertIn((p_path, None, True), repo_full.download_calls)
        self.assertIn((i_path, None, True), repo_full.download_calls)
        # 一時ディレクトリが掃除されていること。
        scratch = full_work / "pack-store-scratch"
        self.assertEqual(list(scratch.iterdir()), [])


class HfPackRepositoryAdapterTest(unittest.TestCase):
    def test_token_and_revision_propagate_across_operations(self) -> None:
        calls: dict[str, object] = {}

        class _FakeApi:
            def get_paths_info(
                self, repo_id, paths, *, repo_type, revision, token
            ):
                calls["exists"] = (repo_id, list(paths), repo_type, revision, token)
                obj = mock.Mock()
                obj.path = paths[0]
                obj.size = 42
                obj.blob_id = "abc123"
                return [obj]

            def create_commit(
                self, repo_id, *, repo_type, operations, commit_message, token
            ):
                calls["commit"] = (repo_id, repo_type, len(operations), token)

        def fake_download(**kwargs):
            calls["download"] = kwargs
            dest = Path(kwargs["local_dir"]) / "f.bin"
            dest.write_bytes(b"hello")
            return str(dest)

        def fake_opener(req, timeout=None):
            calls["range"] = (req.full_url, dict(req.header_items()), timeout)
            return _FakeUrlResponse(b"ell")

        with mock.patch.dict(os.environ, {"HF_TOKEN": "secret-tok"}):
            adapter = HfPackRepository(
                "org/repo",
                api=_FakeApi(),
                download_fn=fake_download,
                http_opener=fake_opener,
                range_timeout_sec=12.5,
            )

        info = adapter.exists(["packs/raw/2026/12/01.tar"], revision="pin1")
        self.assertEqual(
            info["packs/raw/2026/12/01.tar"],
            RemoteObjectInfo(oid="abc123", size=42),
        )
        self.assertEqual(
            calls["exists"],
            ("org/repo", ["packs/raw/2026/12/01.tar"], "dataset", "pin1", "secret-tok"),
        )

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "out.bin"
            self.assertTrue(
                adapter.download("packs/raw/2026/12/01.tar", dest, revision="pin1")
            )
            self.assertEqual(dest.read_bytes(), b"hello")
        self.assertEqual(calls["download"]["revision"], "pin1")
        self.assertEqual(calls["download"]["token"], "secret-tok")

        got = adapter.read_range(
            "packs/raw/2026/12/01.tar", 1, 3, revision="pin1"
        )
        self.assertEqual(got, b"ell")
        url, headers, timeout = calls["range"]
        self.assertIn("/resolve/pin1/packs/raw/2026/12/01.tar", url)
        lower_headers = {k.lower(): v for k, v in headers.items()}
        self.assertEqual(lower_headers["authorization"], "Bearer secret-tok")
        self.assertEqual(lower_headers["range"], "bytes=1-3")
        self.assertEqual(timeout, 12.5)

        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "a.bin"
            f.write_bytes(b"data")
            self.assertEqual(
                adapter.commit({"packs/raw/2026/12/01.tar": f}, "msg"),
                "committed",
            )
        self.assertEqual(calls["commit"], ("org/repo", "dataset", 1, "secret-tok"))

    def test_download_returns_false_only_on_404_or_entry_not_found(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "out"
            a1 = HfPackRepository(
                "org/repo",
                api=mock.Mock(),
                download_fn=mock.Mock(
                    side_effect=EntryNotFoundError("missing")
                ),
            )
            self.assertFalse(a1.download("a", dest))

            a2 = HfPackRepository(
                "org/repo",
                api=mock.Mock(),
                download_fn=mock.Mock(side_effect=_http_error(404, "not found")),
            )
            self.assertFalse(a2.download("a", dest))

            a3 = HfPackRepository(
                "org/repo",
                api=mock.Mock(),
                download_fn=mock.Mock(
                    side_effect=_http_error(401, "unauthorized")
                ),
            )
            with self.assertRaises(HfHubHTTPError):
                a3.download("a", dest)

    def test_commit_429_honors_retry_after_header_and_body(self) -> None:
        sleeps: list[float] = []
        attempts = [0]

        class _RateLimitApi:
            def create_commit(self, **kwargs):
                attempts[0] += 1
                if attempts[0] == 1:
                    raise _http_error(
                        429, "rate limited", headers={"Retry-After": "120"}
                    )
                if attempts[0] == 2:
                    raise _http_error(
                        429,
                        "too many",
                        server_message="You can retry this action in 2 minutes.",
                    )
                return None

        adapter = HfPackRepository(
            "org/repo",
            api=_RateLimitApi(),
            sleep_fn=sleeps.append,
            jitter_fn=lambda _u: 10.0,
        )
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "x"
            f.write_bytes(b"1")
            self.assertEqual(adapter.commit({"p": f}, "m"), "committed")
        self.assertEqual(sleeps, [130.0, 130.0])

    def test_commit_429_default_wait_and_max_wait_cap(self) -> None:
        sleeps: list[float] = []
        attempts = [0]

        class _DefaultWaitApi:
            def create_commit(self, **kwargs):
                attempts[0] += 1
                if attempts[0] == 1:
                    raise _http_error(429, "slow down")
                return None

        adapter = HfPackRepository(
            "org/repo",
            api=_DefaultWaitApi(),
            sleep_fn=sleeps.append,
            jitter_fn=lambda _u: 5.0,
        )
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "x"
            f.write_bytes(b"1")
            self.assertEqual(adapter.commit({"p": f}, "m"), "committed")
        self.assertEqual(sleeps, [RATE_LIMIT_DEFAULT_WAIT_SEC + 5.0])

        # max_wait_sec 超過時は sleep せずに例外を送出する。
        cap_sleeps: list[float] = []

        class _TooLongApi:
            def create_commit(self, **kwargs):
                raise _http_error(
                    429,
                    "wait long",
                    headers={"Retry-After": str(int(RATE_LIMIT_MAX_WAIT_SEC) + 1)},
                )

        cap_adapter = HfPackRepository(
            "org/repo",
            api=_TooLongApi(),
            sleep_fn=cap_sleeps.append,
            jitter_fn=lambda _u: 0.0,
        )
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "x"
            f.write_bytes(b"1")
            with self.assertRaises(HfHubHTTPError):
                cap_adapter.commit({"p": f}, "m")
        self.assertEqual(cap_sleeps, [])

    def test_commit_no_changes_and_conflict_mapping(self) -> None:
        api_nc = mock.Mock()
        api_nc.create_commit.side_effect = _http_error(
            400, "Bad request", server_message="No files have been modified."
        )
        adapter_nc = HfPackRepository("org/repo", api=api_nc)
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "x"
            f.write_bytes(b"1")
            self.assertEqual(adapter_nc.commit({"p": f}, "m"), "no_changes")

        for status in (409, 412):
            api_cf = mock.Mock()
            api_cf.create_commit.side_effect = _http_error(status, "conflict")
            adapter_cf = HfPackRepository("org/repo", api=api_cf)
            with tempfile.TemporaryDirectory() as tmp:
                f = Path(tmp) / "x"
                f.write_bytes(b"1")
                with self.assertRaises(PackConflictError):
                    adapter_cf.commit({"p": f}, "m")
            self.assertEqual(api_cf.create_commit.call_count, 1)

        # 無関係な 400 は no_changes に変換しない。
        api_bad = mock.Mock()
        api_bad.create_commit.side_effect = _http_error(400, "invalid path")
        adapter_bad = HfPackRepository("org/repo", api=api_bad)
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "x"
            f.write_bytes(b"1")
            with self.assertRaises(HfHubHTTPError):
                adapter_bad.commit({"p": f}, "m")

    def test_range_retries_short_read_and_transient_errors(self) -> None:
        sleeps: list[float] = []
        calls = [0]

        def flaky_opener(req, timeout=None):
            calls[0] += 1
            if calls[0] == 1:
                raise urllib.error.HTTPError(
                    req.full_url, 503, "busy", {}, None
                )
            if calls[0] == 2:
                return _FakeUrlResponse(b"ab")  # short read
            return _FakeUrlResponse(b"abcd")

        adapter = HfPackRepository(
            "org/repo",
            api=mock.Mock(),
            http_opener=flaky_opener,
            sleep_fn=sleeps.append,
            backoff_delays=(1.0, 2.0, 3.0),
        )
        got = adapter.read_range("packs/raw/2026/12/01.tar", 0, 4)
        self.assertEqual(got, b"abcd")
        self.assertEqual(calls[0], 3)
        self.assertEqual(sleeps, [1.0, 2.0])


if __name__ == "__main__":
    unittest.main()
