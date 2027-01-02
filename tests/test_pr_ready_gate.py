"""PR ready ゲート (/correct と /no-prose の実行マーカー) のテスト。"""
import contextlib
import importlib.util
import io
import os
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT_PATH = os.path.join(ROOT, "verification", "pr_ready_gate.py")
WORKFLOW_PATH = os.path.join(ROOT, ".github", "workflows", "tests.yml")

GOOD_BODY = (
    "## 変更\n\n結果\n\n"
    "<!-- pr-gate: correct -->\n"
    "<!-- pr-gate: no-prose -->\n"
    "<!-- bot: engineering-lead -->\n"
)

# PR #140 の本文には /correct と /no-prose のマーカーが無く、ready 化後に
# ルール違反が判明した。同じ形の本文が失敗することを固定する。
PAST_BAD_BODY = (
    "## 概要\n\n照合スクリプトの修正です。\n\n"
    "### 検証\n\n- 全 791 tests OK\n\n"
    "<!-- bot: engineering-lead -->\n"
)


def _load_module():
    spec = importlib.util.spec_from_file_location(
        "pr_ready_gate_test_target", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PrReadyGateTest(unittest.TestCase):
    def setUp(self):
        self.module = _load_module()

    def _run(self, body, draft="false"):
        out = io.StringIO()
        with mock.patch.dict(
                os.environ, {"PR_BODY": body, "PR_DRAFT": draft}, clear=False):
            with contextlib.redirect_stdout(out):
                code = self.module.main([])
        return code, out.getvalue()

    def test_ready_pr_missing_markers_fails(self):
        code, out = self._run(PAST_BAD_BODY)
        self.assertEqual(code, 1)
        self.assertIn("correct", out)
        self.assertIn("no-prose", out)
        self.assertIn("<!-- pr-gate: correct -->", out)

    def test_ready_pr_missing_one_marker_fails(self):
        body = PAST_BAD_BODY + "<!-- pr-gate: correct -->\n"
        code, out = self._run(body)
        self.assertEqual(code, 1)
        self.assertIn("no-prose", out)
        self.assertNotIn("correct (", out)

    def test_draft_pr_without_markers_passes(self):
        code, out = self._run(PAST_BAD_BODY, draft="true")
        self.assertEqual(code, 0)
        self.assertIn("draft", out)

    def test_ready_pr_with_both_markers_passes(self):
        code, out = self._run(GOOD_BODY)
        self.assertEqual(code, 0)
        self.assertIn("合格", out)
        self.assertEqual(self.module.missing_markers(GOOD_BODY), [])

    def test_workflow_runs_gate_on_ready_for_review(self):
        with open(WORKFLOW_PATH, encoding="utf-8") as f:
            workflow = f.read()
        self.assertIn("ready_for_review", workflow)
        self.assertIn("verification/pr_ready_gate.py", workflow)
        self.assertIn("PR_BODY", workflow)
        self.assertIn("PR_DRAFT", workflow)


if __name__ == "__main__":
    unittest.main()
