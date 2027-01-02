"""verify-edinet-pipeline スキル文書の構造とリンクを検査する。

`features/README.md` の「Feature entry contract」に書かれていた見出し規則と
リンク切れ防止をテストへ移した。散文の規約ではなく実行可能なチェックで
担保する。
"""
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKILL_DIR = os.path.join(
    ROOT, ".claude", "skills", "verify-edinet-pipeline")
FEATURES_DIR = os.path.join(SKILL_DIR, "features")
LINK_RE = re.compile(r"\[[^\]]+\]\(([^)]+)\)")


def _markdown_files(root):
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d != "__pycache__")
        for name in sorted(filenames):
            if name.endswith(".md"):
                out.append(os.path.join(dirpath, name))
    return out


def _headings_outside_code_fences(text):
    headings = []
    in_fence = False
    for line in text.splitlines():
        if line.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if line.startswith("# "):
            headings.append(("h1", line[2:].strip()))
        elif line.startswith("## "):
            headings.append(("h2", line[3:].strip()))
    return headings


class VerifySkillDocsTest(unittest.TestCase):
    def test_relative_markdown_links_resolve(self):
        missing = []
        for path in _markdown_files(SKILL_DIR):
            with open(path, encoding="utf-8") as f:
                text = f.read()
            for target in LINK_RE.findall(text):
                if target.startswith(("http://", "https://", "mailto:")):
                    continue
                rel = target.split("#", 1)[0]
                if not rel:
                    continue
                resolved = os.path.normpath(
                    os.path.join(os.path.dirname(path), rel))
                if not os.path.exists(resolved):
                    missing.append(
                        f"{os.path.relpath(path, ROOT)} -> {target}")
        self.assertEqual(missing, [], f"リンク切れ: {missing}")

    def test_feature_files_follow_entry_contract(self):
        expected_prefixes = [
            ("h2", "Sub-features"),
            ("h2", "How to get to it (user POV)"),
            ("h2", "Driving it with "),
            ("h2", "Gotchas"),
        ]
        errors = []
        for path in sorted(_markdown_files(FEATURES_DIR)):
            if os.path.basename(path) == "README.md":
                continue
            with open(path, encoding="utf-8") as f:
                headings = _headings_outside_code_fences(f.read())
            rel = os.path.relpath(path, ROOT)
            if not headings or headings[0][0] != "h1":
                errors.append(f"{rel}: H1 が無い")
            h2s = [text for level, text in headings if level == "h2"]
            if len(h2s) != len(expected_prefixes):
                errors.append(
                    f"{rel}: H2 数が {len(expected_prefixes)} でない: {h2s}")
                continue
            for actual, (_, expected) in zip(h2s, expected_prefixes):
                if expected.endswith(" "):
                    if not actual.startswith(expected):
                        errors.append(
                            f"{rel}: H2 が {expected}* でない: {actual}")
                elif actual != expected:
                    errors.append(
                        f"{rel}: H2 が {expected} でない: {actual}")
        self.assertEqual(errors, [], "\n".join(errors))


if __name__ == "__main__":
    unittest.main()
