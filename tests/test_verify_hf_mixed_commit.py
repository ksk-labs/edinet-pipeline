"""verification/verify_hf_mixed_commit.py と対応ワークフローのオフラインテスト。"""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

import yaml
from huggingface_hub import CommitOperationAdd
from huggingface_hub.errors import HfHubHTTPError, RepositoryNotFoundError

from pipeline.pack_store import HfPackRepository, HfPackStore
from verification import verify_hf_mixed_commit as verifier

FAKE_TOKEN = "hf_TESTSECRETTOKENVALUE1234567890"


class _FakeResponse:
    def __init__(self, status_code: int, headers: dict[str, str] | None = None):
        self.status_code = status_code
        self.headers = headers or {}
        self.request = SimpleNamespace(
            method="GET", url="https://huggingface.co/"
        )


class _FakeRangeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


class _FakeHfApi:
    """HfApi の最小オフライン偽実装（scratch repo ライフサイクル + コミット検証）。"""

    def __init__(
        self,
        *,
        namespace: str = "test-user",
        preexisting_repos: set[str] | None = None,
        still_exists_checks_after_delete: int = 0,
        never_404_after_delete: bool = False,
        fail_create_commit_on_call: int | None = None,
        fail_create_commit_exc: Exception | None = None,
        delete_raises: Exception | None = None,
    ) -> None:
        self.namespace = namespace
        self.repos: dict[str, dict[str, bytes]] = {
            repo_id: {} for repo_id in (preexisting_repos or set())
        }
        self.still_exists_checks_after_delete = still_exists_checks_after_delete
        self.never_404_after_delete = never_404_after_delete
        self.fail_create_commit_on_call = fail_create_commit_on_call
        self.fail_create_commit_exc = fail_create_commit_exc
        self.delete_raises = delete_raises

        self.create_calls: list[dict[str, object]] = []
        self.delete_calls: list[dict[str, object]] = []
        self.repo_info_calls: list[str] = []
        self.commit_calls: list[dict[str, object]] = []
        self.deleted_repos: set[str] = set()
        self._post_delete_checks: dict[str, int] = {}

    def whoami(self, *, token: str | None = None):
        return {"name": self.namespace}

    def repo_info(
        self,
        repo_id: str,
        *,
        repo_type: str | None = None,
        token: str | None = None,
    ):
        self.repo_info_calls.append(repo_id)
        if repo_id in self.deleted_repos:
            if self.never_404_after_delete:
                return SimpleNamespace(id=repo_id)
            seen = self._post_delete_checks.get(repo_id, 0) + 1
            self._post_delete_checks[repo_id] = seen
            if seen <= self.still_exists_checks_after_delete:
                return SimpleNamespace(id=repo_id)
            raise RepositoryNotFoundError(
                f"404 Client Error: Repository Not Found for {repo_id}",
                response=_FakeResponse(404),
            )
        if repo_id in self.repos:
            return SimpleNamespace(id=repo_id)
        raise RepositoryNotFoundError(
            f"404 Client Error: Repository Not Found for {repo_id}",
            response=_FakeResponse(404),
        )

    def create_repo(
        self,
        repo_id: str,
        *,
        repo_type: str | None = None,
        private: bool | None = None,
        exist_ok: bool = False,
        token: str | None = None,
    ):
        self.create_calls.append({
            "repo_id": repo_id,
            "repo_type": repo_type,
            "private": private,
            "exist_ok": exist_ok,
        })
        if repo_id in self.repos and not exist_ok:
            raise HfHubHTTPError(
                "409 Conflict: repo exists",
                response=_FakeResponse(409),
            )
        self.repos[repo_id] = {}
        return f"https://huggingface.co/datasets/{repo_id}"

    def delete_repo(
        self,
        repo_id: str,
        *,
        repo_type: str | None = None,
        token: str | None = None,
    ):
        self.delete_calls.append({
            "repo_id": repo_id,
            "repo_type": repo_type,
        })
        if self.delete_raises is not None:
            raise self.delete_raises
        if repo_id not in self.repos:
            raise RepositoryNotFoundError(
                f"404 Client Error: Repository Not Found for {repo_id}",
                response=_FakeResponse(404),
            )
        del self.repos[repo_id]
        self.deleted_repos.add(repo_id)

    def get_paths_info(
        self,
        repo_id: str,
        paths: list[str],
        *,
        repo_type: str | None = None,
        revision: str | None = None,
        token: str | None = None,
    ):
        store = self.repos[repo_id]
        out = []
        for path in paths:
            if path in store:
                data = store[path]
                out.append(SimpleNamespace(
                    path=path,
                    size=len(data),
                    blob_id=hashlib.sha1(data).hexdigest(),
                ))
        return out

    def create_commit(
        self,
        repo_id: str,
        operations,
        *,
        commit_message: str,
        repo_type: str | None = None,
        token: str | None = None,
    ):
        call_num = len(self.commit_calls) + 1
        op_items = []
        for op in operations:
            assert isinstance(op, CommitOperationAdd)
            data = Path(op.path_or_fileobj).read_bytes()
            op_items.append((op.path_in_repo, data))
        self.commit_calls.append({
            "repo_id": repo_id,
            "repo_type": repo_type,
            "message": commit_message,
            "paths": [p for p, _ in op_items],
        })
        if (
            self.fail_create_commit_on_call is not None
            and call_num == self.fail_create_commit_on_call
        ):
            raise (
                self.fail_create_commit_exc
                or RuntimeError(f"boom with token {FAKE_TOKEN}")
            )
        store = self.repos[repo_id]
        changed = False
        for repo_path, data in op_items:
            if store.get(repo_path) != data:
                changed = True
                break
        if not changed:
            raise HfHubHTTPError(
                "400 Bad Request: No files have been modified",
                response=_FakeResponse(400),
            )
        for repo_path, data in op_items:
            store[repo_path] = data
        return SimpleNamespace(commit_url=f"https://example/{repo_id}/commit/{call_num}")

    def list_repo_files(self, *args, **kwargs):
        raise AssertionError("list_repo_files must never be called")


def _make_repo_factory(api: _FakeHfApi):
    def factory(repo_id: str, token: str, _api):
        verifier.validate_scratch_repo_id(repo_id)

        def download_fn(
            *,
            repo_id: str,
            filename: str,
            repo_type: str,
            revision: str | None,
            local_dir: str,
            force_download: bool,
            token: str | None,
        ) -> str:
            store = api.repos.get(repo_id, {})
            if filename not in store:
                raise HfHubHTTPError(
                    f"404 Not Found: {filename}",
                    response=_FakeResponse(404),
                )
            dest = Path(local_dir) / filename.replace("/", "__")
            dest.write_bytes(store[filename])
            return str(dest)

        def http_opener(req, timeout=None):
            assert req.headers.get("Authorization") == f"Bearer {token}"
            range_hdr = req.headers.get("Range", "")
            assert range_hdr.startswith("bytes=")
            start_s, end_s = range_hdr[len("bytes="):].split("-", 1)
            start, end = int(start_s), int(end_s)
            prefix = f"https://huggingface.co/datasets/{repo_id}/resolve/main/"
            assert req.full_url.startswith(prefix)
            rel_path = req.full_url[len(prefix):]
            data = api.repos[repo_id][rel_path]
            return _FakeRangeResponse(data[start : end + 1])

        return HfPackRepository(
            repo_id,
            token=token,
            api=api,
            download_fn=download_fn,
            http_opener=http_opener,
            sleep_fn=lambda _: None,
            backoff_delays=(),
        )

    return factory


class SafetyGuardTest(unittest.TestCase):
    def test_rejects_production_and_invalid_repo_ids(self):
        bad_ids = [
            "Yoshi-Dai/financial-lakehouse-v2",
            "yoshi-dai/financial-lakehouse-v2",
            "Yoshi-Dai/other-dataset",
            "test-user/edinet-pack-verify-",
            "test-user/edinet-pack-verify-UPPER",
            "test-user/edinet-pack-verify-bad_char",
            "edinet-pack-verify-no-namespace",
            "a/b/edinet-pack-verify-too-deep",
            "test user/edinet-pack-verify-space",
            "test-user/edinet-pack-verify-ok\n",
            "",
        ]
        for bad in bad_ids:
            with self.subTest(repo_id=bad):
                with self.assertRaises(ValueError):
                    verifier.validate_scratch_repo_id(bad)

    def test_accepts_valid_scratch_repo_id(self):
        repo_id = verifier.build_scratch_repo_id(
            "dynamic-ns", "GHA_123/4", hex8="deadbeef"
        )
        self.assertEqual(repo_id, "dynamic-ns/edinet-pack-verify-gha-123-4-deadbeef")
        self.assertEqual(verifier.validate_scratch_repo_id(repo_id), repo_id)


class VerifyExecutionTest(unittest.TestCase):
    def test_happy_path_runs_all_5_cases_and_deletes_with_404_confirmation(self):
        api = _FakeHfApi(
            namespace="alice-org",
            still_exists_checks_after_delete=1,
        )
        sleeps: list[float] = []
        with tempfile.TemporaryDirectory() as td:
            state_file = Path(td) / "state.txt"
            report_file = Path(td) / "report.json"
            code, report = verifier.run_verification(
                state_file=state_file,
                report_file=report_file,
                run_tag="unit-42",
                token=FAKE_TOKEN,
                api=api,
                repo_factory=_make_repo_factory(api),
                store_factory=lambda r, wd, tok, repo: HfPackStore(
                    r, work_dir=wd, token=tok, storage=repo
                ),
                sleep_fn=sleeps.append,
            )

            self.assertEqual(code, 0)
            self.assertTrue(report["all_passed"])
            self.assertEqual(report["namespace"], "alice-org")
            self.assertRegex(
                report["repo_id"],
                r"^alice-org/edinet-pack-verify-unit-42-[0-9a-f]{8}$",
            )
            self.assertEqual(
                state_file.read_text(encoding="utf-8").strip(),
                report["repo_id"],
            )

            # create_repo は private=True / exist_ok=False / dataset
            self.assertEqual(len(api.create_calls), 1)
            self.assertEqual(api.create_calls[0]["repo_type"], "dataset")
            self.assertTrue(api.create_calls[0]["private"])
            self.assertFalse(api.create_calls[0]["exist_ok"])

            # 5ケース全通過
            self.assertEqual(
                [c["name"] for c in report["cases"]],
                list(verifier.CASE_NAMES),
            )
            self.assertTrue(all(c["passed"] for c in report["cases"]))
            # Case 2 がパック・索引上書きと新規 extra を同一コミットで送る
            self.assertEqual(
                sorted(api.commit_calls[1]["paths"]),
                sorted([
                    "packs/raw/2026/11/01.tar",
                    "packs/index/raw-2026-11.jsonl",
                    verifier.LEDGER_PATH,
                    verifier.SUMMARY_PATH,
                ]),
            )
            # Case 5 の outcome を記録
            self.assertEqual(
                report["cases"][4]["details"]["outcome"], "no_changes"
            )

            # 削除と 404 再試行確認
            self.assertEqual(len(api.delete_calls), 1)
            self.assertEqual(api.delete_calls[0]["repo_id"], report["repo_id"])
            self.assertTrue(report["cleanup"]["deleted"])
            self.assertTrue(report["cleanup"]["deletion_confirmed_404"])
            self.assertEqual(report["cleanup"]["confirm_attempts"], 2)
            self.assertEqual(len(sleeps), 1)
            self.assertNotIn(report["repo_id"], api.repos)

            # トークン非漏洩
            report_text = report_file.read_text(encoding="utf-8")
            self.assertNotIn(FAKE_TOKEN, report_text)
            self.assertNotIn(FAKE_TOKEN, json.dumps(report))

    def test_case2_failure_still_deletes_and_returns_nonzero_without_leaking_token(self):
        api = _FakeHfApi(
            namespace="bob",
            fail_create_commit_on_call=2,
            fail_create_commit_exc=RuntimeError(f"commit failed {FAKE_TOKEN}"),
        )
        with tempfile.TemporaryDirectory() as td:
            state_file = Path(td) / "state.txt"
            report_file = Path(td) / "report.json"
            code, report = verifier.run_verification(
                state_file=state_file,
                report_file=report_file,
                run_tag="fail-case2",
                token=FAKE_TOKEN,
                api=api,
                repo_factory=_make_repo_factory(api),
                sleep_fn=lambda _: None,
            )

            self.assertEqual(code, 1)
            self.assertFalse(report["all_passed"])
            self.assertTrue(report["cases"][0]["passed"])
            self.assertFalse(report["cases"][1]["passed"])
            self.assertEqual(report["cases"][1]["status"], "failed")
            self.assertIn("[REDACTED]", report["cases"][1]["error"])
            self.assertEqual(report["cases"][2]["status"], "skipped")
            self.assertTrue(report["cleanup"]["deleted"])
            self.assertTrue(report["cleanup"]["deletion_confirmed_404"])
            self.assertEqual(len(api.delete_calls), 1)
            report_text = report_file.read_text(encoding="utf-8")
            self.assertNotIn(FAKE_TOKEN, report_text)

    def test_delete_confirmation_failure_returns_nonzero(self):
        api = _FakeHfApi(namespace="carol", never_404_after_delete=True)
        with tempfile.TemporaryDirectory() as td:
            state_file = Path(td) / "state.txt"
            report_file = Path(td) / "report.json"
            code, report = verifier.run_verification(
                state_file=state_file,
                report_file=report_file,
                run_tag="no-404",
                token=FAKE_TOKEN,
                api=api,
                repo_factory=_make_repo_factory(api),
                sleep_fn=lambda _: None,
            )
            self.assertEqual(code, 1)
            self.assertFalse(report["all_passed"])
            self.assertTrue(report["cleanup"]["deleted"])
            self.assertFalse(report["cleanup"]["deletion_confirmed_404"])
            self.assertEqual(
                report["cleanup"]["confirm_attempts"],
                verifier.MAX_DELETE_CONFIRM_ATTEMPTS,
            )

    def test_preexisting_repo_aborts_without_create_or_delete(self):
        repo_id = "dave/edinet-pack-verify-dup-deadbeef"
        api = _FakeHfApi(namespace="dave", preexisting_repos={repo_id})
        orig_build = verifier.build_scratch_repo_id
        verifier.build_scratch_repo_id = (
            lambda ns, tag=None, hex8=None: orig_build(
                ns, tag, hex8="deadbeef"
            )
        )
        try:
            with tempfile.TemporaryDirectory() as td:
                state_file = Path(td) / "state.txt"
                code, report = verifier.run_verification(
                    state_file=state_file,
                    run_tag="dup",
                    token=FAKE_TOKEN,
                    api=api,
                    repo_factory=_make_repo_factory(api),
                    sleep_fn=lambda _: None,
                )
        finally:
            verifier.build_scratch_repo_id = orig_build

        self.assertEqual(code, 1)
        self.assertFalse(report["all_passed"])
        self.assertEqual(api.create_calls, [])
        self.assertEqual(api.delete_calls, [])
        self.assertIn(repo_id, api.repos)

    def test_delete_only_removes_scratch_repo_and_confirms_404(self):
        repo_id = "eve/edinet-pack-verify-orphan-12345678"
        api = _FakeHfApi(namespace="eve", preexisting_repos={repo_id})
        with tempfile.TemporaryDirectory() as td:
            state_file = Path(td) / "state.txt"
            state_file.write_text(repo_id + "\n", encoding="utf-8")
            code, report = verifier.delete_only_from_state_file(
                state_file=state_file,
                token=FAKE_TOKEN,
                api=api,
                sleep_fn=lambda _: None,
            )
        self.assertEqual(code, 0)
        self.assertTrue(report["all_passed"])
        self.assertTrue(report["cleanup"]["deleted"])
        self.assertTrue(report["cleanup"]["deletion_confirmed_404"])
        self.assertNotIn(repo_id, api.repos)

    def test_delete_only_refuses_production_and_non_scratch_names(self):
        for bad in (
            "Yoshi-Dai/financial-lakehouse-v2",
            "eve/some-other-dataset",
        ):
            with self.subTest(repo_id=bad):
                api = _FakeHfApi(namespace="eve", preexisting_repos={bad})
                with tempfile.TemporaryDirectory() as td:
                    state_file = Path(td) / "state.txt"
                    state_file.write_text(bad + "\n", encoding="utf-8")
                    code, report = verifier.delete_only_from_state_file(
                        state_file=state_file,
                        token=FAKE_TOKEN,
                        api=api,
                        sleep_fn=lambda _: None,
                    )
                self.assertEqual(code, 1)
                self.assertFalse(report["all_passed"])
                self.assertEqual(api.delete_calls, [])
                self.assertEqual(api.repo_info_calls, [])
                self.assertIn(bad, api.repos)

    def test_delete_only_skips_when_state_file_missing_or_empty(self):
        api = _FakeHfApi()
        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "missing.txt"
            code, report = verifier.delete_only_from_state_file(
                state_file=missing,
                token=FAKE_TOKEN,
                api=api,
                sleep_fn=lambda _: None,
            )
            self.assertEqual(code, 0)
            self.assertTrue(report["skipped"])

            empty = Path(td) / "empty.txt"
            empty.write_text("  \n", encoding="utf-8")
            code2, report2 = verifier.delete_only_from_state_file(
                state_file=empty,
                token=FAKE_TOKEN,
                api=api,
                sleep_fn=lambda _: None,
            )
            self.assertEqual(code2, 0)
            self.assertTrue(report2["skipped"])
        self.assertEqual(api.delete_calls, [])

    def test_delete_only_handles_already_deleted_404(self):
        repo_id = "frank/edinet-pack-verify-gone-12345678"
        api = _FakeHfApi(namespace="frank")
        api.deleted_repos.add(repo_id)
        with tempfile.TemporaryDirectory() as td:
            state_file = Path(td) / "state.txt"
            state_file.write_text(repo_id + "\n", encoding="utf-8")
            code, report = verifier.delete_only_from_state_file(
                state_file=state_file,
                token=FAKE_TOKEN,
                api=api,
                sleep_fn=lambda _: None,
            )
        self.assertEqual(code, 0)
        self.assertTrue(report["all_passed"])
        self.assertTrue(report["cleanup"]["deleted"])
        self.assertEqual(report["cleanup"]["delete_note"], "already_not_found")
        self.assertTrue(report["cleanup"]["deletion_confirmed_404"])

    def test_main_stdout_and_stderr_never_contain_token(self):
        class _BoomApi:
            def whoami(self, *, token=None):
                raise RuntimeError(f"auth error echoing {FAKE_TOKEN}")

        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with tempfile.TemporaryDirectory() as td:
            state_file = Path(td) / "state.txt"
            report_file = Path(td) / "report.json"
            with (
                mock.patch.dict("os.environ", {"HF_TOKEN": FAKE_TOKEN}),
                mock.patch.object(verifier, "HfApi", return_value=_BoomApi()),
                redirect_stdout(out_buf),
                redirect_stderr(err_buf),
            ):
                code = verifier.main([
                    "--state-file",
                    str(state_file),
                    "--report-file",
                    str(report_file),
                ])
            self.assertEqual(code, 1)
            report_text = report_file.read_text(encoding="utf-8")
        self.assertNotIn(FAKE_TOKEN, out_buf.getvalue())
        self.assertNotIn(FAKE_TOKEN, err_buf.getvalue())
        self.assertNotIn(FAKE_TOKEN, report_text)
        self.assertIn("[REDACTED]", out_buf.getvalue())


class WorkflowYamlTest(unittest.TestCase):
    def test_workflow_is_dispatch_only_and_has_always_cleanup(self):
        root = Path(__file__).resolve().parent.parent
        wf_path = root / ".github" / "workflows" / "verify_hf_mixed_commit.yml"
        wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
        # PyYAML parses bare `on` as boolean True
        triggers = wf.get("on", wf.get(True))
        self.assertEqual(list(triggers.keys()), ["workflow_dispatch"])
        self.assertEqual(wf.get("permissions"), {"contents": "read"})
        steps = wf["jobs"]["verify"]["steps"]
        always_steps = [s for s in steps if s.get("if") == "always()"]
        self.assertGreaterEqual(len(always_steps), 3)
        self.assertTrue(
            any("--delete-only" in s.get("run", "") for s in always_steps)
        )
        self.assertTrue(
            any(
                str(s.get("uses", "")).startswith("actions/upload-artifact@")
                for s in always_steps
            )
        )


if __name__ == "__main__":
    unittest.main()
