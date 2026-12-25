"""reacquire.yml の plan ジョブに対する回帰テスト。

実行: リポジトリのルートで `python3 -m unittest tests.test_reacquire_workflow -v`
"""
import json
import os
import subprocess
import tempfile
import unittest

import yaml


def _expected_months(start, end):
    y, m = int(start[:4]), int(start[5:7])
    ey, em = int(end[:4]), int(end[5:7])
    out = []
    while (y, m) <= (ey, em):
        out.append(f"{y:04d}-{m:02d}")
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return out


class WorkflowPlanTest(unittest.TestCase):
    """終了月を固定値にせず、実行時点の UTC 月まで生成することを確認する。"""

    def _run_plan(self, fixed_utc_now, shards_json=""):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, ".github/workflows/reacquire.yml"),
                  encoding="utf-8") as f:
            wf = yaml.safe_load(f)
        steps = wf["jobs"]["plan"]["steps"]
        script = next(s["run"] for s in steps if s.get("id") == "plan")
        with tempfile.TemporaryDirectory() as td:
            site = os.path.join(td, "sitecustomize.py")
            with open(site, "w", encoding="utf-8") as f:
                f.write(
                    "import datetime as _dt, os\n"
                    "_fixed = os.environ.get('TEST_FIXED_UTC_NOW')\n"
                    "if _fixed:\n"
                    "    _now = _dt.datetime.fromisoformat(_fixed)\n"
                    "    class _FakeDatetime(_dt.datetime):\n"
                    "        @classmethod\n"
                    "        def now(cls, tz=None):\n"
                    "            return _now if tz is None else _now.astimezone(tz)\n"
                    "        @classmethod\n"
                    "        def utcnow(cls):\n"
                    "            return _now.replace(tzinfo=None)\n"
                    "    _dt.datetime = _FakeDatetime\n"
                )
            out = os.path.join(td, "github_output")
            pythonpath = os.pathsep.join(
                filter(None, [td, os.environ.get("PYTHONPATH")]))
            env = dict(os.environ,
                       GITHUB_OUTPUT=out,
                       SHARDS_JSON=shards_json,
                       PYTHONPATH=pythonpath,
                       TEST_FIXED_UTC_NOW=fixed_utc_now)
            proc = subprocess.run(["bash", "-euo", "pipefail", "-c", script],
                                  env=env, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            with open(out, encoding="utf-8") as f:
                for line in f:
                    if line.startswith("shards="):
                        return json.loads(line.split("=", 1)[1])
        self.fail("shards output was not written to GITHUB_OUTPUT")

    def test_plan_uses_current_utc_month_across_year_rollover(self):
        for now_iso, end_month in (
            ("2026-12-31T23:59:59+00:00", "2026-12"),
            ("2027-01-01T00:00:00+00:00", "2027-01"),
        ):
            with self.subTest(now_iso=now_iso):
                expected = [[m, m] for m in _expected_months(
                    "2016-12", end_month)]
                self.assertEqual(self._run_plan(now_iso), expected)

    def test_plan_respects_shards_json_override(self):
        override = [["2025-01", "2025-01"]]
        self.assertEqual(
            self._run_plan("2027-01-15T00:00:00+00:00",
                           shards_json=json.dumps(override)),
            override)


if __name__ == "__main__":
    unittest.main()
