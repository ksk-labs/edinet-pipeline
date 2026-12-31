"""pipeline.reacquire のテスト (EDINET 全書類の再取得)。

実行: リポジトリのルートで `python -m unittest discover -s tests`
"""
import json
import os
import sys
import tempfile
import unittest
from datetime import date
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline import discovery, hf_sync, pack, reacquire
from tests.fake_pack_repo import InMemoryPackRepository
from tests.test_discovery import FakeHfApi, make_hf_download, read_ledger


class LedgerFailApi(FakeHfApi):
    """台帳アップロードだけが失敗する偽 HfApi (diag は通る)。"""

    def upload_file(self, path_or_fileobj, path_in_repo, **kw):
        if path_in_repo.endswith("ledger.jsonl"):
            raise RuntimeError("ledger conflict boom")
        return super().upload_file(path_or_fileobj, path_in_repo, **kw)


def make_doc(doc_id, submit="2026-11-16 09:00", **kw):
    doc = {"docID": doc_id, "submitDateTime": submit,
           "xbrlFlag": "1", "pdfFlag": "1", "attachDocFlag": "0",
           "englishDocFlag": "0", "legalStatus": "1",
           "withdrawalStatus": "0", "disclosureStatus": "0",
           "opeDateTime": None}
    doc.update(kw)
    return doc


class FakeClient:
    def __init__(self, docs_by_date, errors=None):
        self._docs = docs_by_date
        self._errors = errors or {}
        self.request_count = 0
        self.doc_calls = []
        self.list_calls = []

    def fetch_list(self, day):
        self.list_calls.append(day)
        return {"metadata": {"status": "200"},
                "results": self._docs.get(day, [])}

    def fetch_document(self, doc_id, type_):
        self.doc_calls.append((doc_id, type_))
        self.request_count += 1
        if (doc_id, type_) in self._errors:
            raise self._errors[(doc_id, type_)]
        return b"PK fake" if type_ == 1 else b"%PDF fake"

    def _sanitize(self, text):
        return str(text)


class ClassifyTest(unittest.TestCase):
    def test_classify(self):
        self.assertIsNone(reacquire.classify(make_doc("D1")))
        self.assertEqual(reacquire.classify(
            make_doc("D1", legalStatus="0")), "expired")
        self.assertEqual(reacquire.classify(
            make_doc("D1", withdrawalStatus="2", legalStatus="0")),
            "withdrawn")
        self.assertEqual(reacquire.classify(
            make_doc("D1", disclosureStatus="2")), "undisclosed")

    def test_viewing_years(self):
        self.assertEqual(reacquire.viewing_years(
            "010", "120", date(2016, 6, 1)), 10)
        self.assertEqual(reacquire.viewing_years(
            "030", "120", date(2021, 6, 1)), 5)
        self.assertEqual(reacquire.viewing_years(
            "010", "160", date(2023, 6, 1)), 5)
        self.assertEqual(reacquire.viewing_years(
            "010", "160", date(2024, 6, 1)), 10)
        self.assertEqual(reacquire.viewing_years(
            "010", "180", date(2023, 6, 1)), 2)
        self.assertEqual(reacquire.viewing_years(
            "010", "220", date(2025, 6, 1)), 1)
        self.assertEqual(reacquire.viewing_years(
            "060", "350", date(2021, 6, 1)), 5)

    def test_months_between_oldest_first(self):
        self.assertEqual(reacquire.months_between("2016-12", "2017-02"),
                         ["2016-12", "2017-01", "2017-02"])


class RunReacquireTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = os.path.join(self.tmp.name, "work")
        self.cache = os.path.join(self.tmp.name, "cache")

    def run_it(self, client, remote=None, api=None, pack_repo=None, **kw):
        if api is None:
            api = FakeHfApi(remote if remote is not None else {})
        if pack_repo is None:
            pack_repo = InMemoryPackRepository(
                {p: b for p, b in api.remote.items()
                 if p.startswith("packs/")})
        with mock.patch.object(
                discovery, "hf_hub_download",
                make_hf_download(api.remote, self.cache)):
            summary = reacquire.run_reacquire(
                ["2026-11"], self.work, client=client, api=api,
                storage=pack_repo, **kw)
        return summary, api, pack_repo

    def test_downloads_and_records_provenance(self):
        client = FakeClient({"2026-11-16": [make_doc("D1")]})
        summary, api, pack_repo = self.run_it(client)
        self.assertEqual(summary["downloaded"], 2)
        # 原形は個別ファイルでなく提出日ごとの包み＋月次索引へ入る
        self.assertNotIn("raw/edinet/2026/11/16/zip/D1.zip", pack_repo.files)
        self.assertNotIn("raw/edinet/2026/11/16/pdf/D1.pdf", pack_repo.files)
        blob = pack_repo.files["packs/raw/2026/11/16.tar"]
        members = pack.read_pack(blob)
        self.assertEqual(members["raw/edinet/2026/11/16/zip/D1.zip"],
                         b"PK fake")
        self.assertEqual(members["raw/edinet/2026/11/16/pdf/D1.pdf"],
                         b"%PDF fake")
        rows = pack.parse_index(
            pack_repo.files["packs/index/raw-2026-11.jsonl"])
        self.assertTrue(pack.verify_pack(blob, rows))
        self.assertEqual({r["path"] for r in rows}, set(members))
        rows = read_ledger(api.remote, "reacquire/month=2026-11/ledger.jsonl")
        ok = [r for r in rows if r["status"] == "ok"]
        self.assertEqual(len(ok), 2)
        self.assertTrue(all(r["source"] == "edinet_api" for r in ok))
        self.assertTrue(all(r["sha256"] for r in ok))

    def test_impossible_docs_marked_v1_secondary(self):
        docs = [make_doc("D1", legalStatus="0", submitDateTime=None),
                make_doc("D2", withdrawalStatus="2", legalStatus="0",
                         submitDateTime=None),
                make_doc("D3", disclosureStatus="2")]
        client = FakeClient({"2026-11-16": docs})
        summary, api, _ = self.run_it(client)
        self.assertEqual(client.doc_calls, [])
        self.assertEqual((summary["expired"], summary["withdrawn"],
                          summary["undisclosed"]), (1, 1, 1))
        rows = read_ledger(api.remote, "reacquire/month=2026-11/ledger.jsonl")
        self.assertEqual({r["status"] for r in rows},
                         {"expired", "withdrawn", "undisclosed"})
        self.assertTrue(all(r["source"] == "v1_secondary"
                            and r["trust"] == "low" for r in rows))

    def test_rerun_skips_done_and_existing_acquisition(self):
        client = FakeClient({"2026-11-16": [make_doc("D1")]})
        _, api, pack_repo = self.run_it(client)
        client2 = FakeClient({"2026-11-16": [make_doc("D1")]})
        summary, _, _ = self.run_it(
            client2, remote=api.remote, pack_repo=pack_repo)
        self.assertEqual(client2.doc_calls, [])
        self.assertEqual(summary["skipped_done"], 2)
        # 日次取得済み (acquisition ok) も再取得しない
        acq = json.dumps({"doc_id": "D9", "kind": "zip", "status": "ok",
                          "sha256": "x", "size": 1,
                          "path": "raw/edinet/2026/11/16/zip/D9.zip",
                          "fetched_at": "2026-11-17T00:00:00+00:00"})
        remote = {"acquisition/month=2026-11/ledger.jsonl":
                  (acq + "\n").encode()}
        client3 = FakeClient({"2026-11-16": [
            make_doc("D9", pdfFlag="0")]})
        summary, api, _ = self.run_it(client3, remote=remote)
        self.assertEqual(client3.doc_calls, [])
        rows = read_ledger(api.remote, "reacquire/month=2026-11/ledger.jsonl")
        self.assertEqual(rows[-1]["note"], "existing_acquisition")

    def test_failure_isolated_and_recorded(self):
        client = FakeClient(
            {"2026-11-16": [make_doc("D1"), make_doc("D2")]},
            errors={("D1", 1): discovery.EdinetError("boom")})
        summary, api, _ = self.run_it(client)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["downloaded"], 3)
        rows = read_ledger(api.remote, "reacquire/month=2026-11/ledger.jsonl")
        failed = [r for r in rows if r["status"] == "failed"]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["source"], "v1_secondary")

    def test_time_budget_stops_early_for_auto_redispatch(self):
        client = FakeClient({"2026-11-16": [make_doc("D1")]})
        summary, _, _ = self.run_it(client, time_budget_sec=0.000001)
        # 予算切れは取得せず stopped_early (自動再実行が続きを担う)
        self.assertTrue(summary["stopped_early"])
        self.assertEqual(client.doc_calls, [])

    def test_flush_failure_recorded_and_stops_early(self):
        # 台帳アップロード失敗で全体を落とさず、理由を summary と
        # diag へ残して stopped_early で止める。ok 台帳は遠隔に
        # 出ない (実体より先行しない)。再実行で再取得される。
        client = FakeClient({"2026-11-16": [make_doc("D1")]})
        summary, api, pack_repo = self.run_it(client, api=LedgerFailApi({}))
        self.assertTrue(summary["stopped_early"])
        self.assertEqual(len(summary["flush_failures"]), 1)
        self.assertIn("ledger conflict boom",
                      summary["flush_failures"][0]["error"])
        # 包みと索引は上がっているが、ok 台帳は遠隔に出ない
        self.assertIn("packs/raw/2026/11/16.tar", pack_repo.files)
        self.assertIn("packs/index/raw-2026-11.jsonl", pack_repo.files)
        self.assertNotIn("reacquire/month=2026-11/ledger.jsonl",
                         api.remote)
        # diag は月ごとに1ファイル (日時つき新規ファイルを作らない)
        diag = [p for p in api.remote
                if p.startswith("reacquire/month=2026-11/diag")]
        self.assertEqual(diag, ["reacquire/month=2026-11/diag.json"])
        self.assertIn("ledger conflict boom",
                      api.remote[diag[0]].decode("utf-8"))
        # 再実行で再び失敗しても diag は同じ1ファイルの上書き
        client2 = FakeClient({"2026-11-16": [make_doc("D1")]})
        summary2, _, _ = self.run_it(client2, api=api, pack_repo=pack_repo)
        self.assertTrue(summary2["stopped_early"])
        diag2 = [p for p in api.remote
                 if p.startswith("reacquire/month=2026-11/diag")]
        self.assertEqual(diag2, ["reacquire/month=2026-11/diag.json"])

    def test_batch_flush_failure_stops_downloading(self):
        client = FakeClient(
            {"2026-11-16": [make_doc("D1"), make_doc("D2")]})
        summary, _, _ = self.run_it(client, api=LedgerFailApi({}),
                                    batch_docs=1)
        self.assertTrue(summary["stopped_early"])
        self.assertEqual({doc for doc, _ in client.doc_calls}, {"D1"})

    def test_retryable_includes_commit_conflict(self):
        for status, expected in ((409, True), (412, True), (429, True),
                                 (503, True), (400, False), (403, False)):
            exc = RuntimeError("x")
            exc.response = mock.Mock(status_code=status)
            self.assertEqual(hf_sync._retryable(exc), expected, status)

    def test_workflow_shards_concurrency_and_redispatch(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, ".github/workflows/reacquire.yml"),
                  encoding="utf-8") as f:
            wf = f.read()
        self.assertIn("[[m, m] for m in months]", wf)  # 1か月シャード
        self.assertIn("concurrency:", wf)
        self.assertIn("reacquire-${{ matrix.shard[0] }}", wf)
        self.assertIn("--time-budget-minutes 300", wf)
        self.assertIn("gh workflow run reacquire.yml", wf)
        # 失敗・取消でも再dispatchし、max_docs 指定時はしない
        self.assertIn("always() && inputs.max_docs == ''", wf)
        # 全体並行度: ワークフロー単位 concurrency + queue: max
        self.assertIn("group: reacquire\n  queue: max", wf)
        # 無限再dispatch防止: 連続失敗の上限
        self.assertIn("failures < 5", wf)

    def test_existing_pack_members_carried_over(self):
        # 既存包みのある日は中身を引き継いで詰め直し、索引も統合する
        old_members = {"raw/edinet/2026/11/16/zip/D0.zip": b"PK old"}
        blob, rows = pack.build_pack(old_members,
                                     "packs/raw/2026/11/16.tar")
        pack_repo = InMemoryPackRepository({
            "packs/raw/2026/11/16.tar": blob,
            "packs/index/raw-2026-11.jsonl": pack.index_bytes(rows),
        })
        client = FakeClient({"2026-11-16": [make_doc("D1")]})
        summary, _api, pack_repo = self.run_it(client, pack_repo=pack_repo)
        self.assertEqual(summary["flush_failures"], [])
        members = pack.read_pack(pack_repo.files["packs/raw/2026/11/16.tar"])
        self.assertEqual(members["raw/edinet/2026/11/16/zip/D0.zip"],
                         b"PK old")
        self.assertIn("raw/edinet/2026/11/16/zip/D1.zip", members)
        index = pack.parse_index(
            pack_repo.files["packs/index/raw-2026-11.jsonl"])
        self.assertEqual({r["path"] for r in index}, set(members))
        self.assertTrue(pack.verify_pack(
            pack_repo.files["packs/raw/2026/11/16.tar"], index))

    def test_overwrite_replaces_existing_v1_member(self):
        # 一次情報化のため overwrite=True で既存部材を置き換えつつ、
        # 別部材は保持される。
        old_members = {
            "raw/edinet/2026/11/16/zip/D0.zip": b"PK keep",
            "raw/edinet/2026/11/16/zip/D1.zip": b"PK v1-old",
        }
        blob, rows = pack.build_pack(old_members,
                                     "packs/raw/2026/11/16.tar")
        pack_repo = InMemoryPackRepository({
            "packs/raw/2026/11/16.tar": blob,
            "packs/index/raw-2026-11.jsonl": pack.index_bytes(rows),
        })
        client = FakeClient({"2026-11-16": [make_doc("D1", pdfFlag="0")]})
        summary, api, pack_repo = self.run_it(client, pack_repo=pack_repo)
        self.assertEqual(summary["flush_failures"], [])
        members = pack.read_pack(pack_repo.files["packs/raw/2026/11/16.tar"])
        self.assertEqual(members["raw/edinet/2026/11/16/zip/D0.zip"],
                         b"PK keep")
        self.assertEqual(members["raw/edinet/2026/11/16/zip/D1.zip"],
                         b"PK fake")
        rows = read_ledger(api.remote, "reacquire/month=2026-11/ledger.jsonl")
        self.assertEqual([r["status"] for r in rows], ["ok"])

    def test_existing_pack_listed_but_undownloadable_stops(self):
        # 一覧にある包みを取得できないまま上書きすると部材を失うため
        # 例外で止め、ok 台帳も出さない
        pack_path = "packs/raw/2026/11/16.tar"
        pack_repo = InMemoryPackRepository({pack_path: b"existing pack bytes"})
        pack_repo.undownloadable.add(pack_path)
        client = FakeClient({"2026-11-16": [make_doc("D1")]})
        summary, api, pack_repo = self.run_it(client, pack_repo=pack_repo)
        self.assertTrue(summary["stopped_early"])
        self.assertEqual(len(summary["flush_failures"]), 1)
        self.assertEqual(pack_repo.files[pack_path], b"existing pack bytes")
        self.assertNotIn("reacquire/month=2026-11/ledger.jsonl",
                         api.remote)
        self.assertIn("reacquire/month=2026-11/diag.json", api.remote)

    def test_index_upload_failure_keeps_ok_out_of_ledger(self):
        # 包みが上がっても索引が失敗すれば ok は台帳へ出ない
        pack_repo = InMemoryPackRepository()
        pack_repo.drop_on_commit.add("packs/index/raw-2026-11.jsonl")
        client = FakeClient({"2026-11-16": [make_doc("D1")]})
        summary, api, pack_repo = self.run_it(client, pack_repo=pack_repo)
        self.assertTrue(summary["stopped_early"])
        self.assertIn("packs/raw/2026/11/16.tar", pack_repo.files)
        self.assertNotIn("packs/index/raw-2026-11.jsonl", pack_repo.files)
        self.assertNotIn("reacquire/month=2026-11/ledger.jsonl",
                         api.remote)

    def test_event_rows_skipped(self):
        client = FakeClient({"2026-11-16": [
            make_doc("D1", opeDateTime="2026-11-16 10:00")]})
        summary, _, _ = self.run_it(client)
        self.assertEqual(summary["listed"], 0)
        self.assertEqual(client.doc_calls, [])


class LfsGitattributesTest(unittest.TestCase):
    """2026-12-20 実測の故障: *.pdf の汎用パターンが無く PDF ごとに
    .gitattributes へ個別行が増え、10 MiB 直前まで肥大して新しい
    PDF を含む flush が全件拒否された。その再発防止の故障ケース。
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = os.path.join(self.tmp.name, "work")
        self.cache = os.path.join(self.tmp.name, "cache")

    def test_prunes_covered_lines_and_is_idempotent(self):
        bloated = (
            "*.zip filter=lfs diff=lfs merge=lfs -text\n"
            "raw/edinet/2026/11/16/pdf/D0.pdf"
            " filter=lfs diff=lfs merge=lfs -text\n"
            "reacquire/month=2026-11/ledger.jsonl"
            " filter=lfs diff=lfs merge=lfs -text\n")
        fixed = discovery._lfs_gitattributes(bloated)
        self.assertIn("*.pdf filter=lfs diff=lfs merge=lfs -text\n", fixed)
        self.assertNotIn("D0.pdf", fixed)
        # 汎用パターンで覆われない個別行は残す
        self.assertIn("ledger.jsonl filter=lfs", fixed)
        self.assertEqual(discovery._lfs_gitattributes(fixed), fixed)

    def test_flush_with_large_pdf_after_bloated_gitattributes(self):
        class LargePdfClient(FakeClient):
            def fetch_document(self, doc_id, type_):
                if type_ == 2:
                    return b"%PDF" + b"x" * (11 * 1024 * 1024)
                return super().fetch_document(doc_id, type_)

        per_file = "".join(
            f"raw/edinet/2026/11/16/pdf/D{i}.pdf"
            " filter=lfs diff=lfs merge=lfs -text\n" for i in range(2000))
        remote = {".gitattributes": (
            "*.zip filter=lfs diff=lfs merge=lfs -text\n"
            + per_file).encode()}
        api = FakeHfApi(remote)
        pack_repo = InMemoryPackRepository()

        def check_lfs_patterns(_repo, operations, _message):
            attrs = api.remote.get(".gitattributes", b"").decode()
            if any(p.endswith(".tar") for p in operations) and (
                    "*.tar filter=lfs" not in attrs):
                raise RuntimeError(
                    "push rejected: files larger than 10 MiB"
                    " Offending files: - .gitattributes")

        pack_repo.commit_hooks.append(check_lfs_patterns)
        client = LargePdfClient({"2026-11-16": [make_doc("D1")]})
        with mock.patch.object(
                discovery, "hf_hub_download",
                make_hf_download(api.remote, self.cache)):
            summary = reacquire.run_reacquire(
                ["2026-11"], self.work, client=client, api=api,
                storage=pack_repo)
        self.assertEqual(summary["flush_failures"], [])
        self.assertFalse(summary["stopped_early"])
        self.assertGreater(
            len(pack_repo.files["packs/raw/2026/11/16.tar"]),
            10 * 1024 * 1024)
        self.assertNotIn("raw/edinet/2026/11/16/pdf/D1.pdf", pack_repo.files)
        attrs = api.remote[".gitattributes"].decode()
        self.assertIn("*.pdf filter=lfs", attrs)
        self.assertNotIn("pdf/D", attrs)
        rows = read_ledger(api.remote, "reacquire/month=2026-11/ledger.jsonl")
        self.assertEqual(
            len([r for r in rows if r["status"] == "ok"]), 2)

    def test_ensure_retries_conflict_and_rereads(self):
        # 並行ジョブが先に直して競合 (409) したら、取り直して終わる。
        class ConflictApi(FakeHfApi):
            def upload_file(self, path_or_fileobj, path_in_repo, **kw):
                if path_in_repo == ".gitattributes":
                    self.remote[".gitattributes"] = (
                        "*.pdf filter=lfs diff=lfs merge=lfs -text\n"
                        "*.tar filter=lfs diff=lfs merge=lfs -text\n"
                        "*.zip filter=lfs diff=lfs merge=lfs -text\n"
                    ).encode()
                    exc = RuntimeError("conflict")
                    exc.response = mock.Mock(status_code=409)
                    raise exc
                return super().upload_file(
                    path_or_fileobj, path_in_repo, **kw)

        api = ConflictApi({".gitattributes": b"*.zip filter=lfs\n"})
        local = os.path.join(self.tmp.name, "state", "gitattributes")
        with mock.patch.object(
                discovery, "hf_hub_download",
                make_hf_download(api.remote, self.cache)), \
                mock.patch.object(hf_sync.time, "sleep", lambda s: None):
            changed = discovery.ensure_lfs_patterns(api, "repo", local)
        self.assertFalse(changed)


if __name__ == "__main__":
    unittest.main()
