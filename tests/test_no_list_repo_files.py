"""pipeline/ 配下で未承認の list_repo_files 呼び出しが増えないことを検証する。

保管庫は約100万ファイル規模であり、全一覧取得 (api.list_repo_files) は
日次工程の制限時間を超える (2026-12-28 実測: codelist 約56分、
company-master は60分で打ち切り)。対象接頭辞だけを引く
pipeline.hf_sync.list_files を使うこと。
"""
import ast
import os
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PIPELINE_DIR = os.path.join(REPO_ROOT, "pipeline")

# リポジトリ全体のファイル数を FILE_LIMIT (100万件) と実測比較する
# 必要があるため、例外として全一覧取得を許可する。
ALLOWED_LIST_REPO_FILES = {
    "pipeline/pack_regen.py": (
        "FILE_LIMIT との空きファイル数実測のためリポジトリ全件数が必要"
    ),
}


def find_list_repo_files_calls(pipeline_dir=PIPELINE_DIR, repo_root=REPO_ROOT):
    """pipeline/ 配下の *.list_repo_files(...) 呼び出しを列挙する。"""
    hits = []
    for root, dirs, files in os.walk(pipeline_dir):
        dirs.sort()
        for name in sorted(files):
            if not name.endswith(".py"):
                continue
            full = os.path.join(root, name)
            rel = os.path.relpath(full, repo_root).replace(os.sep, "/")
            with open(full, encoding="utf-8") as f:
                source = f.read()
            tree = ast.parse(source, filename=rel)
            for node in ast.walk(tree):
                if (isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "list_repo_files"):
                    hits.append((rel, node.lineno))
    return sorted(hits)


class NoUnapprovedListRepoFilesTest(unittest.TestCase):
    def test_no_unapproved_list_repo_files_in_pipeline(self):
        hits = find_list_repo_files_calls()
        violations = [
            f"{path}:{lineno}"
            for path, lineno in hits
            if path not in ALLOWED_LIST_REPO_FILES
        ]
        self.assertEqual(
            violations,
            [],
            "未承認の list_repo_files 呼び出しが pipeline/ に見つかりました: "
            f"{violations}。"
            "接頭辞取得の pipeline.hf_sync.list_files(api, repo, *prefixes) "
            "へ置き換えてください（全件数が必須の場合のみ理由を添えて "
            "ALLOWED_LIST_REPO_FILES に登録）。",
        )

    def test_allowlist_has_no_stale_entries(self):
        used = {path for path, _ in find_list_repo_files_calls()}
        stale = sorted(set(ALLOWED_LIST_REPO_FILES) - used)
        self.assertEqual(
            stale,
            [],
            f"ALLOWED_LIST_REPO_FILES に不要なエントリがあります: {stale}",
        )


if __name__ == "__main__":
    unittest.main()
