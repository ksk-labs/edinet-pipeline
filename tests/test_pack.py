import io
import os
import tempfile
import unittest

from pipeline import pack


class PackTest(unittest.TestCase):
    def setUp(self):
        self.members = {
            "raw/edinet/2026/12/26/pdf/S100AAAA.pdf": b"%PDF-aaaa",
            "raw/edinet/2026/12/26/zip/S100AAAA.zip": b"PK\x03\x04" * 100,
            "raw/edinet/2026/12/26/zip/S100BBBB.zip": b"",
        }
        self.pack_path = pack.pack_path("raw", "2026-12-26")
        self.data, self.rows = pack.build_pack(self.members, self.pack_path)

    def test_paths(self):
        self.assertEqual(self.pack_path, "packs/raw/2026/12/26.tar")
        self.assertEqual(pack.pack_path("raw", "2026-12"),
                         "packs/raw/2026/12/month.tar")
        self.assertEqual(pack.index_path("raw", "2026-12"),
                         "packs/index/raw-2026-12.jsonl")
        self.assertEqual(
            pack.month_of_path("raw/edinet/2026/12/26/zip/X.zip"),
            "2026-12")

    def test_roundtrip_and_verify(self):
        self.assertEqual(pack.read_pack(self.data), self.members)
        self.assertTrue(pack.verify_pack(self.data, self.rows))

    def test_verify_detects_tamper(self):
        bad = bytearray(self.data)
        row = self.rows[0]
        bad[row["offset"]] ^= 0xFF
        self.assertFalse(pack.verify_pack(bytes(bad), self.rows))

    def test_idempotent(self):
        data2, rows2 = pack.build_pack(self.members, self.pack_path)
        self.assertEqual(self.data, data2)
        self.assertEqual(self.rows, rows2)

    def test_range_fetch_member(self):
        def opener(req):
            rng = req.headers["Range"]
            start, end = rng.removeprefix("bytes=").split("-")
            body = self.data[int(start):int(end) + 1]
            return io.BytesIO(body)
        for row in self.rows:
            if row["size"] == 0:
                continue
            self.assertEqual(
                pack.fetch_member("repo", row, opener=opener),
                self.members[row["path"]])

    def test_fetch_empty_member_without_range_request(self):
        row = next(r for r in self.rows if r["size"] == 0)

        def opener(req):
            raise AssertionError("size 0 部材で取得してはいけない")
        self.assertEqual(pack.fetch_member("repo", row, opener=opener), b"")

    def test_verify_detects_duplicate_index_rows(self):
        self.assertFalse(
            pack.verify_pack(self.data, self.rows + [self.rows[0]]))

    def test_streaming_build_and_verify_match_in_memory(self):
        with tempfile.TemporaryDirectory() as tmp:
            files = {}
            for path, body in self.members.items():
                local = os.path.join(tmp, path.replace("/", "_"))
                with open(local, "wb") as f:
                    f.write(body)
                files[path] = local
            out = os.path.join(tmp, "pack.tar")
            rows = pack.build_pack_file(files, self.pack_path, out)
            with open(out, "rb") as f:
                self.assertEqual(f.read(), self.data)
            self.assertEqual(rows, self.rows)
            self.assertTrue(pack.verify_pack_file(out, rows))
            # 展開も1件ずつで、元の部材へ戻る
            extracted = pack.extract_pack_file(
                out, os.path.join(tmp, "extracted"))
            for path, body in self.members.items():
                with open(extracted[path], "rb") as f:
                    self.assertEqual(f.read(), body)

    def test_streaming_verify_detects_tamper_and_bad_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            files = {}
            for path, body in self.members.items():
                local = os.path.join(tmp, path.replace("/", "_"))
                with open(local, "wb") as f:
                    f.write(body)
                files[path] = local
            out = os.path.join(tmp, "pack.tar")
            rows = pack.build_pack_file(
                list(files.items()), self.pack_path, out)
            # offset の改変・重複行・欠けた行・余分な行はすべて不合格
            bad = [dict(r) for r in rows]
            bad[0]["offset"] += 1
            self.assertFalse(pack.verify_pack_file(out, bad))
            self.assertFalse(pack.verify_pack_file(out, rows + [rows[0]]))
            self.assertFalse(pack.verify_pack_file(out, rows[1:]))
            extra = rows + [{"path": "raw/x", "pack": self.pack_path,
                             "offset": 0, "size": 0,
                             "sha256": pack.sha256_bytes(b"")}]
            self.assertFalse(pack.verify_pack_file(out, extra))
            # 部材バイトの改変も不合格
            with open(out, "r+b") as f:
                f.seek(rows[0]["offset"])
                f.write(b"X")
            self.assertFalse(pack.verify_pack_file(out, rows))

    def test_streaming_build_rejects_duplicate_member(self):
        with tempfile.TemporaryDirectory() as tmp:
            local = os.path.join(tmp, "a.bin")
            with open(local, "wb") as f:
                f.write(b"a")
            with self.assertRaises(ValueError):
                pack.build_pack_file(
                    [("raw/a", local), ("raw/a", local)],
                    self.pack_path, os.path.join(tmp, "pack.tar"))

    def test_index_merge(self):
        old = [{"path": "a", "pack": "p1", "offset": 0, "size": 1,
                "sha256": "x"}]
        new = [{"path": "a", "pack": "p2", "offset": 5, "size": 1,
                "sha256": "y"},
               {"path": "b", "pack": "p2", "offset": 9, "size": 1,
                "sha256": "z"}]
        merged = pack.merge_index(old, new)
        self.assertEqual([r["pack"] for r in merged], ["p2", "p2"])
        self.assertEqual(pack.parse_index(pack.index_bytes(merged)),
                         merged)


if __name__ == "__main__":
    unittest.main()
