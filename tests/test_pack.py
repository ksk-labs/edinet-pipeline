import io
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
