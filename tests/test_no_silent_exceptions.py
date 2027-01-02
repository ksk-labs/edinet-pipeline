"""例外を黙って pass/continue する新しいハンドラを禁止する AST ガード。

過去に D1 再送ループの `except D1Error: pass` (pipeline/serving_sync.py) や
照合補助目録取得の `except Exception: pass` (verification/reconcile_backfill.py)
で失敗が隠れた。既存の黙殺ハンドラは 2027-01-02 の /correct 時点の
ベースラインとして凍結し、新規追加を失敗にする。減った項目は削除する。
"""
import ast
import collections
import os
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCAN_DIRS = ("pipeline", "verification", ".claude/skills")

# 既存の黙殺ハンドラ (パス:関数:例外型 -> 件数)。
# 新規追加は禁止。ベースラインを増やすのではなく、失敗を記録して伝播するか、
# 呼び出し側へ戻り値・状態で返す形に直すこと。
ALLOWED_SILENT_HANDLERS = {
    "pipeline/pack_regen.py:list_targets:Exception": 1,
    "pipeline/pack_store.py:_retry_after_sec:(TypeError, ValueError)": 1,
    "pipeline/pack_store.py:_atomic_write_bytes:OSError": 1,
    "pipeline/pack_store.py:_atomic_install_file:OSError": 2,
    "pipeline/parse.py:_load_jsonl:ValueError": 1,
    "pipeline/parse.py:_datestr:Exception": 1,
    "pipeline/serving_deploy.py:make_raw_put.raw_put:json.JSONDecodeError": 1,
    "pipeline/serving_sync.py:write_progress:OSError": 1,
    "pipeline/serving_sync.py:write_diag:OSError": 1,
    "pipeline/statements/campaign.py:_retry_after_sec:(TypeError, ValueError)": 1,
    "pipeline/statements/campaign.py:_acquire_tar_group:OSError": 1,
    "pipeline/statements/campaign.py:run_month.finish:OSError": 1,
    "pipeline/statements/campaign.py:_print_result:Exception": 2,
    "pipeline/statements/extractors/pre_tree.py:datestr:Exception": 1,
    "pipeline/statements/generator.py:instance_sidx:(TypeError, ValueError)": 1,
    "pipeline/statements/generator.py:_instance_fact_values:ValueError": 1,
    "pipeline/statements/textblock.py:_two_col_layout._amounts:ValueError": 1,
    "pipeline/statements/textblock.py:_is_foreign_unit_cell:ValueError": 1,
    "pipeline/statements/textblock.py:_se_data_start:ValueError": 1,
    "pipeline/statements/textblock.py:_parse_se_table:ValueError": 2,
    "pipeline/taxonomy.py:load_arelle_taxonomies:Exception": 1,
    "pipeline/taxonomy.py:run_check:Exception": 1,
    "verification/reconcile_backfill.py:_download:OSError": 1,
}


def _exception_text(node):
    return ast.unparse(node.type) if node.type is not None else "bare"


def find_silent_handlers(source, relpath):
    """本体が pass/continue だけの except ハンドラを列挙する。"""
    tree = ast.parse(source, filename=relpath)
    hits = []

    class Visitor(ast.NodeVisitor):
        def __init__(self):
            self.scope = []

        def visit_FunctionDef(self, node):
            self.scope.append(node.name)
            self.generic_visit(node)
            self.scope.pop()

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_ClassDef(self, node):
            self.scope.append(node.name)
            self.generic_visit(node)
            self.scope.pop()

        def visit_ExceptHandler(self, node):
            body = [
                stmt for stmt in node.body
                if not (isinstance(stmt, ast.Expr)
                        and isinstance(stmt.value, ast.Constant)
                        and isinstance(stmt.value.value, str))
            ]
            if len(body) == 1 and isinstance(body[0], (ast.Pass, ast.Continue)):
                qualname = ".".join(self.scope) or "<module>"
                key = f"{relpath}:{qualname}:{_exception_text(node)}"
                hits.append({
                    "key": key,
                    "line": node.lineno,
                    "path": relpath,
                    "function": qualname,
                    "action": "pass" if isinstance(body[0], ast.Pass)
                    else "continue",
                })
            self.generic_visit(node)

    Visitor().visit(tree)
    return hits


def collect_repo_handlers(repo_root=REPO_ROOT):
    hits = []
    for root in SCAN_DIRS:
        base = os.path.join(repo_root, root)
        if not os.path.isdir(base):
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if d != "__pycache__")
            for filename in sorted(filenames):
                if not filename.endswith(".py"):
                    continue
                path = os.path.join(dirpath, filename)
                relpath = os.path.relpath(path, repo_root).replace(os.sep, "/")
                with open(path, encoding="utf-8") as f:
                    hits.extend(find_silent_handlers(f.read(), relpath))
    return hits


class NoSilentExceptionsTest(unittest.TestCase):
    def test_no_new_silent_exception_handlers(self):
        hits = collect_repo_handlers()
        current = collections.Counter(h["key"] for h in hits)
        allowed = collections.Counter(ALLOWED_SILENT_HANDLERS)
        extra = current - allowed
        self.assertEqual(
            dict(extra), {},
            "例外を黙って pass/continue するハンドラが増えました:\n"
            + "\n".join(
                f"  {h['path']}:{h['line']} {h['function']} "
                f"(except {h['key'].rsplit(':', 1)[1]}) -> {h['action']}"
                for h in hits if h["key"] in extra))
        stale = allowed - current
        self.assertEqual(
            dict(stale), {},
            "ALLOWED_SILENT_HANDLERS に不要なエントリがあります: "
            f"{sorted(stale)}")

    def test_detects_past_d1_error_swallow(self):
        source = (
            "def _apply_table():\n"
            "    try:\n"
            "        work()\n"
            "    except D1Error:\n"
            "        pass\n")
        hits = find_silent_handlers(source, "pipeline/serving_sync.py")
        self.assertEqual(len(hits), 1)
        self.assertEqual(
            hits[0]["key"], "pipeline/serving_sync.py:_apply_table:D1Error")
        self.assertNotIn(hits[0]["key"], ALLOWED_SILENT_HANDLERS)

    def test_detects_past_reconcile_aux_download_swallow(self):
        source = (
            "def main():\n"
            "    for url in urls:\n"
            "        try:\n"
            "            download(url)\n"
            "        except Exception:\n"
            "            pass\n")
        hits = find_silent_handlers(
            source, "verification/reconcile_backfill.py")
        self.assertEqual(len(hits), 1)
        self.assertEqual(
            hits[0]["key"],
            "verification/reconcile_backfill.py:main:Exception")
        self.assertNotIn(hits[0]["key"], ALLOWED_SILENT_HANDLERS)


if __name__ == "__main__":
    unittest.main()
