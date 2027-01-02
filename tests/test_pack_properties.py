"""pipeline.pack の property-based tests。

パック (無圧縮 tar) の構成・索引・sha256 照合・パス解決・展開について、
往復性、冪等性、改ざん検出、ストリーミング実装と一括実装の同値性、
安全でないパスの拒否を検査する。ネットワーク・実データには依存しない。
"""
import hashlib
import io
import os
import sys
import tarfile
import tempfile
import unittest
from datetime import date
from unittest import mock

from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline import pack  # noqa: E402

PBT_EXAMPLES = int(os.environ.get("HYPOTHESIS_MAX_EXAMPLES", "40"))
PBT = settings(max_examples=PBT_EXAMPLES, deadline=None, derandomize=True,
               database=None,
               suppress_health_check=[HealthCheck.differing_executors])
SEGMENT = st.from_regex(r"[A-Za-z0-9_-]{1,10}", fullmatch=True)
SAFE_PATH = st.lists(SEGMENT, min_size=1, max_size=3).map("/".join)
KIND = st.sampled_from(["raw", "statements-doc"])


@st.composite
def pack_members(draw, max_items=5):
    n = draw(st.integers(0, max_items))
    names = draw(st.lists(SAFE_PATH, min_size=n, max_size=n, unique=True))
    bodies = draw(st.lists(st.binary(min_size=0, max_size=200),
                           min_size=n, max_size=n))
    return dict(zip(names, bodies))


@st.composite
def index_rows(draw):
    n = draw(st.integers(0, 5))
    rows = []
    rows.extend(draw(st.lists(
        st.fixed_dictionaries({
            "path": SAFE_PATH,
            "pack": st.sampled_from(["packs/raw/2026/12/26.tar",
                                     "packs/raw/2026/12/month.tar"]),
            "offset": st.integers(0, 100000),
            "size": st.integers(0, 100000),
            "sha256": st.from_regex(r"[0-9a-f]{64}", fullmatch=True),
        }), min_size=n, max_size=n)))
    return rows


def _range_opener(data):
    def opener(req):
        rng = req.headers["Range"]
        start, end = rng.removeprefix("bytes=").split("-")
        return io.BytesIO(data[int(start):int(end) + 1])
    return opener


class PathPropertyTest(unittest.TestCase):
    @PBT
    @given(kind=KIND, d=st.dates(min_value=date(1900, 1, 1),
                                 max_value=date(2100, 12, 31)))
    def test_pack_path_day_and_month(self, kind, d):
        day = d.isoformat()
        month = day[:7]
        self.assertEqual(
            pack.pack_path(kind, day),
            f"packs/{kind}/{d.year:04d}/{d.month:02d}/{d.day:02d}.tar")
        self.assertEqual(
            pack.pack_path(kind, month),
            f"packs/{kind}/{d.year:04d}/{d.month:02d}/month.tar")
        self.assertEqual(
            pack.index_path(kind, month),
            f"packs/index/{kind}-{month}.jsonl")

    @PBT
    @given(
        d=st.dates(min_value=date(1900, 1, 1), max_value=date(2100, 12, 31)),
        tail=st.lists(SAFE_PATH, min_size=1, max_size=2),
    )
    def test_month_of_raw_path(self, d, tail):
        path = (f"raw/edinet/{d.year:04d}/{d.month:02d}/{d.day:02d}/"
                + "/".join(tail))
        self.assertEqual(pack.month_of_path(path),
                         f"{d.year:04d}-{d.month:02d}")
        self.assertIsNone(pack.month_of_path("other/edinet/2026/12/a"))
        self.assertIsNone(pack.month_of_path("raw/edinet/2026/12"))
        self.assertEqual(pack.month_of_path("raw/edinet/2026/12/x"),
                         "2026-12")


class HashPropertyTest(unittest.TestCase):
    @PBT
    @given(data=st.binary(min_size=0, max_size=4096))
    def test_sha256_bytes_matches_hashlib(self, data):
        self.assertEqual(pack.sha256_bytes(data),
                         hashlib.sha256(data).hexdigest())

    @PBT
    @given(data=st.binary(min_size=0, max_size=4096))
    def test_sha256_file_matches_bytes(self, data):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "body")
            with open(path, "wb") as f:
                f.write(data)
            self.assertEqual(pack.sha256_file(path),
                             hashlib.sha256(data).hexdigest())

    def test_sha256_file_across_chunk_boundary(self):
        data = bytes(range(256)) * 4097
        self.assertGreater(len(data), 1024 * 1024)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "large")
            with open(path, "wb") as f:
                f.write(data)
            self.assertEqual(pack.sha256_file(path),
                             hashlib.sha256(data).hexdigest())

    def test_sha256_file_reads_bounded_chunks(self):
        data = b"x" * (1024 * 1024 + 1)

        class _FakeFile:
            def __init__(self):
                self._buf = io.BytesIO(data)
                self.read_sizes = []

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, size=-1):
                self.read_sizes.append(size)
                return self._buf.read(size)

        fake = _FakeFile()
        with mock.patch("builtins.open", return_value=fake):
            digest = pack.sha256_file("ignored")
        self.assertEqual(digest, hashlib.sha256(data).hexdigest())
        self.assertTrue(fake.read_sizes)
        for size in fake.read_sizes:
            self.assertIsInstance(size, int)
            self.assertGreater(size, 0)
            self.assertLessEqual(size, 1024 * 1024)
        self.assertGreaterEqual(len(fake.read_sizes), 2)


class BuildPackPropertyTest(unittest.TestCase):
    @PBT
    @given(members=pack_members())
    def test_build_read_verify_and_idempotence(self, members):
        pack_path = "packs/raw/2026/12/26.tar"
        blob, rows = pack.build_pack(members, pack_path)
        self.assertEqual(pack.read_pack(blob), members)
        self.assertTrue(pack.verify_pack(blob, rows))
        blob2, rows2 = pack.build_pack(members, pack_path)
        self.assertEqual(blob2, blob)
        self.assertEqual(rows2, rows)
        self.assertEqual([r["path"] for r in rows], sorted(members))
        for row in rows:
            body = members[row["path"]]
            self.assertEqual(row["size"], len(body))
            self.assertEqual(row["sha256"], pack.sha256_bytes(body))
            self.assertEqual(row["pack"], pack_path)
            self.assertEqual(
                blob[row["offset"]:row["offset"] + row["size"]], body)
        if rows:
            # 索引行の重複と余分な行は不合格
            self.assertFalse(
                pack.verify_pack(blob, rows + [rows[0]]))
            self.assertFalse(pack.verify_pack(blob, rows[:-1]))
            self.assertFalse(pack.verify_pack(blob, rows + [{
                **rows[0], "path": "extra/file",
            }]))
            # 部材データの改ざんは不合格
            row = next((r for r in rows if r["size"] > 0), None)
            if row is not None:
                tampered = bytearray(blob)
                tampered[row["offset"]] ^= 0xFF
                self.assertFalse(pack.verify_pack(bytes(tampered), rows))

    @PBT
    @given(members=pack_members())
    def test_streaming_build_matches_in_memory_and_extracts(self, members):
        pack_path = "packs/statements-doc/2026-12/month.tar"
        expected_blob, expected_rows = pack.build_pack(members, pack_path)
        with tempfile.TemporaryDirectory() as tmp:
            local_files = {}
            for i, (path, body) in enumerate(members.items()):
                local = os.path.join(tmp, f"member-{i}")
                with open(local, "wb") as f:
                    f.write(body)
                local_files[path] = local
            out = os.path.join(tmp, "pack.tar")
            rows = pack.build_pack_file(local_files, pack_path, out)
            with open(out, "rb") as f:
                self.assertEqual(f.read(), expected_blob)
            self.assertEqual(rows, expected_rows)
            self.assertTrue(pack.verify_pack_file(out, rows))
            extract_dir = os.path.join(tmp, "extract")
            extracted = pack.extract_pack_file(out, extract_dir)
            self.assertEqual(set(extracted), set(members))
            root = os.path.realpath(extract_dir) + os.sep
            for path, local in extracted.items():
                self.assertTrue(os.path.realpath(local).startswith(root))
                with open(local, "rb") as f:
                    self.assertEqual(f.read(), members[path])

    @PBT
    @given(members=pack_members())
    def test_streaming_verify_detects_mutated_rows(self, members):
        assume(bool(members))
        pack_path = "packs/raw/2026/12/26.tar"
        with tempfile.TemporaryDirectory() as tmp:
            local_files = {}
            for i, (path, body) in enumerate(members.items()):
                local = os.path.join(tmp, f"member-{i}")
                with open(local, "wb") as f:
                    f.write(body)
                local_files[path] = local
            out = os.path.join(tmp, "pack.tar")
            rows = pack.build_pack_file(local_files, pack_path, out)
            bad_offset = [dict(r) for r in rows]
            bad_offset[0]["offset"] += 1
            self.assertFalse(pack.verify_pack_file(out, bad_offset))
            bad_sha = [dict(r) for r in rows]
            bad_sha[0]["sha256"] = "0" * 64
            self.assertFalse(pack.verify_pack_file(out, bad_sha))
            self.assertFalse(pack.verify_pack_file(out, rows + [rows[0]]))
            self.assertFalse(pack.verify_pack_file(out, rows[:-1]))

    def test_streaming_build_rejects_duplicate_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            local = os.path.join(tmp, "a")
            with open(local, "wb") as f:
                f.write(b"a")
            with self.assertRaisesRegex(
                    ValueError, "^duplicate pack member path$"):
                pack.build_pack_file(
                    [("raw/a", local), ("raw/a", local)],
                    "packs/raw/2026/12/26.tar",
                    os.path.join(tmp, "pack.tar"))


class ExtractTraversalPropertyTest(unittest.TestCase):
    @PBT
    @given(evil=st.sampled_from([
        "../escape.txt", "a/../../escape.txt",
    ]))
    def test_escaping_member_is_rejected(self, evil):
        with tempfile.TemporaryDirectory() as tmp:
            tar_path = os.path.join(tmp, "evil.tar")
            with tarfile.open(tar_path, "w") as tar:
                data = b"x"
                info = tarfile.TarInfo(evil)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
            dest = os.path.join(tmp, "dest")
            os.makedirs(dest)
            with self.assertRaisesRegex(ValueError, "escapes dest"):
                pack.extract_pack_file(tar_path, dest)
            self.assertEqual(os.listdir(dest), [])
            self.assertFalse(
                os.path.exists(os.path.join(tmp, "escape.txt")))

    def test_absolute_member_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            tar_path = os.path.join(tmp, "evil.tar")
            outside = os.path.join(tmp, "outside.txt")
            with tarfile.open(tar_path, "w") as tar:
                data = b"x"
                info = tarfile.TarInfo(outside)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
            dest = os.path.join(tmp, "dest")
            os.makedirs(dest)
            with self.assertRaisesRegex(ValueError, "escapes dest"):
                pack.extract_pack_file(tar_path, dest)
            self.assertFalse(os.path.exists(outside))


class IndexPropertyTest(unittest.TestCase):
    @PBT
    @given(old=index_rows(), new=index_rows())
    def test_merge_index_new_wins_and_sorted(self, old, new):
        merged = pack.merge_index(old, new)
        self.assertEqual([r["path"] for r in merged],
                         sorted({r["path"] for r in old} |
                                {r["path"] for r in new}))
        by_new = {r["path"]: r for r in new}
        by_old = {r["path"]: r for r in old}
        for row in merged:
            expected = by_new.get(row["path"], by_old.get(row["path"]))
            self.assertEqual(row, expected)

    @PBT
    @given(rows=index_rows())
    def test_index_bytes_parse_roundtrip(self, rows):
        encoded = pack.index_bytes(rows)
        self.assertEqual(pack.parse_index(encoded), rows)
        if not rows:
            self.assertEqual(encoded, b"")

    def test_index_bytes_has_sorted_keys(self):
        rows = [{"path": "a", "pack": "p", "offset": 1, "size": 2,
                 "sha256": "x"}]
        self.assertEqual(
            pack.index_bytes(rows),
            b'{"offset": 1, "pack": "p", "path": "a", '
            b'"sha256": "x", "size": 2}\n')

    def test_hash_reader_passes_requested_size(self):
        class _Raw:
            def __init__(self):
                self.sizes = []

            def read(self, size=-1):
                self.sizes.append(size)
                return b"abc" if len(self.sizes) == 1 else b""

        raw = _Raw()
        reader = pack._HashReader(raw)
        self.assertEqual(reader.read(5), b"abc")
        self.assertEqual(raw.sizes, [5])

    def test_index_roundtrip_unicode_path(self):
        rows = [{"path": "raw/edinet/2026/12/26/日本語ファイル.pdf",
                 "pack": "packs/raw/2026/12/26.tar", "offset": 0,
                 "size": 1, "sha256": "0" * 64}]
        encoded = pack.index_bytes(rows)
        self.assertIn("日本語".encode("utf-8"), encoded)
        self.assertEqual(pack.parse_index(encoded), rows)


class FetchMemberPropertyTest(unittest.TestCase):
    @PBT
    @given(members=pack_members())
    def test_fetch_member_returns_expected_body(self, members):
        blob, rows = pack.build_pack(members, "packs/raw/2026/12/26.tar")
        for row in rows:
            if row["size"] == 0:
                def opener(req):
                    raise AssertionError("size 0 should not request range")
                self.assertEqual(
                    pack.fetch_member("repo", row, opener=opener), b"")
            else:
                self.assertEqual(
                    pack.fetch_member("repo", row, opener=_range_opener(blob)),
                    members[row["path"]])

    def test_fetch_member_detects_mismatch(self):
        blob, rows = pack.build_pack(
            {"raw/a": b"abc"}, "packs/raw/2026/12/26.tar")
        row = rows[0]
        wrong = bytes([blob[row["offset"]] ^ 0xFF]) + blob[
            row["offset"] + 1:row["offset"] + row["size"]]
        self.assertNotEqual(wrong, b"abc")
        with self.assertRaisesRegex(ValueError, "pack member mismatch"):
            pack.fetch_member(
                "repo", row, opener=lambda req: io.BytesIO(wrong))

    def test_fetch_member_forwards_repo_revision_and_token(self):
        seen = {}

        def opener(req):
            seen["url"] = req.full_url
            seen["range"] = req.get_header("Range")
            seen["auth"] = req.get_header("Authorization")
            return io.BytesIO(b"abc")

        row = {"path": "raw/a", "pack": "packs/raw/2026/12/26.tar",
               "offset": 4, "size": 3, "sha256": pack.sha256_bytes(b"abc")}
        self.assertEqual(
            pack.fetch_member("repo-x", row, opener=opener,
                              revision="rev1", token="tok"),
            b"abc")
        self.assertEqual(
            seen["url"],
            "https://huggingface.co/datasets/repo-x/resolve/rev1/"
            "packs/raw/2026/12/26.tar")
        self.assertEqual(seen["range"], "bytes=4-6")
        self.assertEqual(seen["auth"], "Bearer tok")

    def test_fetch_range_request_headers_and_revision(self):
        seen = {}

        def opener(req):
            seen["url"] = req.full_url
            seen["range"] = req.get_header("Range")
            seen["auth"] = req.get_header("Authorization")
            return io.BytesIO(b"xy")

        body = pack.fetch_range(
            "repo", "packs/raw/2026/12/26.tar", 10, 2,
            opener=opener, revision="abc123", token="secret")
        self.assertEqual(body, b"xy")
        self.assertIn("/resolve/abc123/", seen["url"])
        self.assertEqual(seen["range"], "bytes=10-11")
        self.assertEqual(seen["auth"], "Bearer secret")


if __name__ == "__main__":
    unittest.main()
