"""PR を ready にする前の /correct と /no-prose 実行確認ゲート。

draft PR は素通りさせ、ready な PR の本文に次のマーカーが両方あるかを
検査する。マーカーが無ければ終了コード 1 を返す。

    <!-- pr-gate: correct -->
    <!-- pr-gate: no-prose -->

CI では `.github/workflows/tests.yml` の `ready-gate` ジョブが
`PR_BODY` と `PR_DRAFT` 環境変数を渡してこのスクリプトを実行する。
"""
import argparse
import os
import sys

REQUIRED_MARKERS = {
    "correct": "<!-- pr-gate: correct -->",
    "no-prose": "<!-- pr-gate: no-prose -->",
}


def missing_markers(body, draft=False):
    """ready な PR に不足している必須マーカー名を返す。"""
    if draft:
        return []
    body = body or ""
    return [name for name, marker in REQUIRED_MARKERS.items()
            if marker not in body]


def main(argv=None):
    ap = argparse.ArgumentParser(description="PR ready ゲート")
    ap.add_argument("--body-env", default="PR_BODY",
                    help="PR 本文を入れた環境変数名")
    ap.add_argument("--draft-env", default="PR_DRAFT",
                    help="draft 真偽値を入れた環境変数名")
    args = ap.parse_args(argv)
    body = os.environ.get(args.body_env, "")
    draft = os.environ.get(args.draft_env, "").strip().lower() == "true"
    missing = missing_markers(body, draft=draft)
    if not missing:
        if draft:
            print("draft のため ready ゲートを省略 (/correct と /no-prose は"
                  " ready 前に必須)")
        else:
            print("ready ゲート合格: /correct と /no-prose のマーカーを確認")
        return 0
    print("PR 本文に次の実行マーカーがありません: "
          + ", ".join(f"{name} ({REQUIRED_MARKERS[name]})"
                      for name in missing))
    print("ready にする前に /correct と /no-prose を実行し、結果と上記"
          "マーカーを PR 本文へ追記してください。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
