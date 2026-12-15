"""連結注記テキストブロック解析器（米国基準・旧様式 IFRS）。

連結注記全体が1個のテキストブロック要素
（NotesToConsolidatedFinancialStatements{USGAAP|IFRS}TextBlock）に
入る書類について、番号付き節へ切り、節内の全表を一般グリッドとして
保持し、セグメント節の表は既存 segments 形式へ構造化する。

検証（通らなければその表の数値は出さず理由コードを返す）:
- 金額セルの厳格文法（textblock.parse_amount。推測で読まない）
- セグメント表: 合計列＝セグメント列の和、計上額列＝合計＋調整・
  その他列の恒等式（許容幅は textblock._tol の導出による。
  「その他」の置き場所は候補制）と、同名・同義の本体諸表行との
  アンカー照合（同名行があるのに合わない表は不合格）
- 注記一般表: スタック検算の全ての合計行（方法を問わず、1件でも
  許容幅を超えればその表の数値は出さない。fail-closed）
- 結合（前・当期、列分割、行結合）は単位・列役割・行種別が一致
  する場合だけ行う。不一致は数値を出さず unit_mismatch で残す
- 単位宣言の継承は同じ節の中だけ（節をまたがない）
- 単位が特定できない金額表は不合格（円換算を推測しない）

会社名・書類 ID による分岐は無い。列の役割はラベル語彙だけで決める。
"""
import re
from functools import lru_cache

try:
    from . import textblock as tb
except ImportError:  # スクリプトとして直接実行された場合
    import textblock as tb

NOTES_BLOCK_LOCALS = (
    "NotesToConsolidatedFinancialStatementsUSGAAPTextBlock",
    "NotesToConsolidatedFinancialStatementsIFRSTextBlock",
)

# 番号付き節見出し: 注23 / 6． / 24 / 23： / ※20 / (19) / ローマ数字。
# 文の途中の列挙（「2．〜含まれております。」）を見出しと誤認しない
# よう、短く、句点で終わらないものだけを受ける。
_HEADING_RE = re.compile(
    r"^(?:注\s*(\d+)|※\s*(\d+)|[（(]\s*(\d+)\s*[）)]|(\d+)\s*[．.、:：]?"
    r"|([Ⅰ-Ⅻ]+)|([IVX]{1,5}))\s*(?=\S)")
_SINGLE_RE = re.compile(
    r"単一[のな]?(?:報告)?セグメント|セグメント[はが]単一|"
    r"[1１一]つの(?:報告)?セグメント|単一の事業(?!年度|期間)(?:のみ|だけ|であります|である|として)|"
    r"報告セグメントは[1１一]つ|"
    r"複数の(?:事業)?セグメントを有しておりません|"
    r"複数の(?:事業)?セグメントを有していない|"
    r"(?:報告)?セグメントは「[^」]+」のみ|"
    r"(?:報告)?セグメントは[^、。]{0,20}のみとなるため|"
    r"(?:報告)?セグメントが[1１一]つであるため|"
    r"(?:報告)?セグメントは[^、。]{0,24}単一|"
    r"区分すべき[^、。]{0,12}セグメントが存在しない")
_SINGLE_NEGATION_RE = re.compile(
    r"単一[^。]{0,8}(?:ではなく|ではない|でない|とはいえない|とは言えない)"
    r"|セグメント[はが][^。]{0,12}複数"
    r"|複数の(?:事業)?セグメントを有して(?:おり|いる)")


def _single_segment_mentioned(text):
    """単一セグメントの言及か。否定文（単一ではなく複数等）は除く。"""
    for sentence in re.split(r"。", text or ""):
        if _SINGLE_RE.search(sentence) and \
                not _SINGLE_NEGATION_RE.search(sentence):
            return True
    return False


_NON_SEGMENT_CONTEXT_RE = re.compile(
    r"地域別|製品別|商品別|主要な顧客|主要顧客|所在地別|仕向地別|"
    r"売上収益の分解|収益の分解|サービスに関する情報|サービス別|"
    r"製品及びサービスに関する情報|製品に関する情報|"
    r"製品及びサービスご|製品ごとの|"
    r"地域に関する情報|地域ごとの情報|主要な地域|"
    r"顧客との契約から生じる収益の分解")
_PERCENT_RE = re.compile(r"^[△▲(（-]?\s*[\d,]+(?:\.\d+)?\s*[%％]$")
_DECIMAL_RE = re.compile(r"^[△▲(（-]?\s*[\d,]+\.\d+\s*[)）]?$")
_UNIT_SUFFIX_RE = re.compile(
    r"^(.*?)\s*(百万円|千円|億円|十億円|円)$")


def unit_declaration(text):
    """文字列全体が単位宣言（（単位：百万円）等）なら円換算係数を返す。"""
    m = re.fullmatch(r"[（(]?\s*単位\s*[:：]?\s*([^\s）)]+)\s*[）)]?",
                     tb.norm(text or ""))
    if m and m.group(1) in tb.UNITS:
        return tb.UNITS[m.group(1)]
    return None


def period_heading(text):
    """見出し段落が単一期間（前／当）の宣言なら期間番号を返す。

    文（句点・「ます／です」終わり、比較の叙述）は期間宣言ではない。
    「前連結会計年度と比較しております。」のような文で後続表の
    期間を推測しないため、見出しらしい形だけを受ける。
    """
    t = tb.norm(text or "")
    if len(t) > 60 or "。" in t or t.endswith(("ます", "です")):
        return None
    m = re.search(r"(前|当)(?:連結)?(?:会計年度|事業年度|会計期間|期末|年度)",
                  t)
    if not m:
        return None
    if m.start() <= 2 or f"（{m.group(0)}" in t or f"({m.group(0)}" in t \
            or len(t) <= 20:
        return {"当": 0, "前": 1}[m.group(1)]
    return None


def _heading_number(text):
    """節見出しなら節番号（取れなければ None でなく文字列）を返す。

    見出しでなければ False を返す。
    """
    t = tb.norm(text or "").translate(
        str.maketrans("ＩＶＸＬＣＤＭ", "IVXLCDM"))
    if not t or len(t) > 60 or t.endswith(("。", "ます", "です")):
        return False
    m = _HEADING_RE.match(t)
    if not m:
        return False
    # 番号の後に続く見出し本文が無い、または数字だけの行は見出しでない
    rest = t[m.end():].strip(" ．.、:：")
    if not rest or rest.replace(",", "").isdigit():
        return False
    for i, g in enumerate(m.groups()):
        if g is not None:
            if not g.isdigit():
                return g
            # （1）形式は節内の列挙であることが多いため区別する
            return ("paren", int(g)) if i == 2 else int(g)
    return False


def _items(el):
    """ブロックを文書順の項目列にする。

    表を含む要素は再帰して中の見出し・単位・期間の文も項目化する
    （見出しと表が同じ div にある形で節切りを失わないため）。
    表の中へは降りない（入れ子表の二重計上を防ぐ）。
    戻り値: [("text", 文字列) | ("table", table要素), ...]
    """
    out = []

    def tag(node):
        return str(node.tag).rsplit("}", 1)[-1].lower()

    def walk(node, is_root=False):
        if not is_root and tag(node) == "table":
            out.append(("table", node))
            return
        if node.find(".//table") is None:
            t = tb.norm("".join(node.itertext()))
            if t:
                out.append(("text", t))
            return
        if node.text and tb.norm(node.text):
            out.append(("text", tb.norm(node.text)))
        for ch in node:
            walk(ch)
            if ch.tail and tb.norm(ch.tail):
                out.append(("text", tb.norm(ch.tail)))

    walk(el, is_root=True)
    return out


@lru_cache(maxsize=200000)
def _cell_value(raw):
    """セル文字列を型付き値にする。

    戻り値: (kind, value)。kind は amount（表示単位の整数）/ percent /
    decimal / text / empty。金額として読めない数値らしいセルは
    ("bad", raw) を返し、呼び出し側で表を不合格にする。
    金額末尾の単位（「1,020,279百万円」）は単位として分離する。
    """
    t = tb.norm(raw or "")
    if t in ("", "―", "—", "-", "–", "‐", "－", "−", "ー"):
        return ("empty", None)
    m = _UNIT_SUFFIX_RE.match(t)
    if m and re.search(r"\d", m.group(1)):
        try:
            return ("amount_unit", (tb.parse_amount(m.group(1)),
                                    tb.UNITS[m.group(2)]))
        except ValueError:
            pass
        # 小数＋単位（「165.53円」「1.5百万円」）は小数として読む
        dm = re.fullmatch(r"([△▲(（-]?[\d,]+\.\d+)\s*[)）]?",
                          m.group(1))
        if dm:
            neg = dm.group(1)[0] in "△▲(（-"
            num = float(re.sub(r"[^\d.]", "", dm.group(1)))
            num = -num if neg else num
            if tb.UNITS[m.group(2)] == 1:
                return ("decimal", num)
            return ("amount_unit", (num, tb.UNITS[m.group(2)]))
        return ("bad", raw)
    try:
        v = tb.parse_amount(t)
    except ValueError:
        v = None
        bad = True
    else:
        bad = False
    if not bad:
        return ("amount", v) if v is not None else ("empty", None)
    if _PERCENT_RE.match(t):
        neg = t[0] in "△▲(（-"
        num = float(re.sub(r"[^\d.]", "", t))
        return ("percent", -num if neg else num)
    if _DECIMAL_RE.match(t):
        neg = t[0] in "△▲(（-"
        num = float(re.sub(r"[^\d.]", "", t))
        return ("decimal", -num if neg else num)
    m = re.fullmatch(r"([△▲(（-]?[\d,]+(?:\.\d+)?)\s*(株|名|件|人|社|個|倍|年)", t)
    if m:
        try:
            v = tb.parse_amount(m.group(1))
        except ValueError:
            v = None
        if v is not None:
            return ("count", v)
        neg = t[0] in "△▲(（-"
        num = float(re.sub(r"[^\d.]", "", m.group(1)))
        return ("decimal", -num if neg else num)
    # 数値らしいのに厳格文法を通らないセル（連結した金額等）は
    # 推測で読まず不合格の根拠にする。日付・期間区分・名称は文字列。
    if "," in t or "，" in t:
        if re.fullmatch(r"[△▲(（+\-－−]?\s*[\d,，]+\s*[)）]?", t):
            return ("bad", raw)
    if re.search(r"\d", t) and re.fullmatch(
            r"[△▲(（+\-－−]?\s*[\d,，.．]+\s*[%％円株名件倍]?\s*[)）]?", t):
        return ("bad", raw)
    # 連結・破損した数値らしいセル（「23,099-」「100 50」等）は
    # 文字列として素通しせず不合格の根拠にする
    if re.search(r"\d", t) and re.fullmatch(
            r"[△▲(（+\-－−]?\s*[\d,，.．\s]+[%％円株名件倍]?"
            r"\s*[)）\-－−]?", t):
        return ("bad", raw)
    return ("text", t)


def _grid(tbl):
    """表を文字列グリッドにし、全空の行・列（間隔列）を落とす。"""
    grid, _w = tb._grid_rows(tbl.findall(".//tr"))
    rows = [[tb.norm(c[0]) for c in r] for r in grid]
    rows = [r for r in rows if any(r)]
    if not rows:
        return []
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    keep = [j for j in range(width)
            if j == 0 or any(r[j] for r in rows)]
    rows = [[r[j] for j in keep] for r in rows]
    # colspan で見出しだけが繰り返されデータが空の列（間隔列）を落とす
    data_idx = [i for i, r in enumerate(rows) if _is_data_row(r)]
    if data_idx:
        first = data_idx[0]
        keep = [0]
        for j in range(1, len(rows[0])):
            if all(not rows[i][j] for i in data_idx) and all(
                    rows[i][j] in ("", rows[i][j - 1])
                    for i in range(first)):
                continue
            keep.append(j)
        rows = [[r[j] for j in keep] for r in rows]
    return rows


def _is_data_row(row):
    # 見出し行の年（「2016」「2017」）を金額データ行と誤認しない。
    # ラベルが空で、数値セルが全て4桁の年だけの行は見出しである
    if not row[0]:
        vals = [_cell_value(c) for c in row[1:] if c]
        if vals and all(k == "amount" and 1900 <= v <= 2099
                        for k, v in vals):
            return False
    return any(_cell_value(c)[0] in ("amount", "amount_unit", "percent",
                                      "decimal", "bad")
               for c in row[1:])


def _split_header(rows):
    """先頭の見出し行群とデータ行群に分ける。"""
    i = 0
    while i < len(rows) and not _is_data_row(rows[i]):
        i += 1
    return rows[:i], rows[i:]


def _column_labels(header, width):
    """列ごとの見出しラベル（見出し行群の連結、重複と単位行を除く）。"""
    labels = []
    for j in range(width):
        parts = []
        for r in header:
            t = r[j] if j < len(r) else ""
            if not t or t in parts:
                continue
            if tb._amount_header_unit(t) is not None:
                continue
            if unit_declaration(t) is not None:
                continue
            parts.append(t)
        # 期間・グループの見出しは列名ではない（他に部分がある場合）
        leaf = [t for t in parts
                if t not in ("報告セグメント", "調整額")
                and period_heading(t) is None
                and not re.fullmatch(r"第\d+期|\d{4}年度|前年度|当年度", t)]
        labels.append(" ".join(leaf or parts))
    return labels


def _table_unit(header, rows, inherited):
    """表の金額単位（円換算係数）。特定できなければ None。"""
    for r in header + rows[:2]:
        for c in r:
            u = unit_declaration(c)
            if u:
                return u
            m = re.search(r"単位\s*[:：]?\s*([^\s）)]+)", c)
            if m and m.group(1) in tb.UNITS:
                return tb.UNITS[m.group(1)]
    units = set()
    for r in header:
        for c in r:
            u = tb._amount_header_unit(c)
            if u in tb.UNITS:
                units.add(tb.UNITS[u])
            m = re.search(r"[（(](百万円|千円|億円|十億円)[）)]", c)
            if m:
                units.add(tb.UNITS[m.group(1)])
    if len(units) == 1:
        return units.pop()
    return inherited


def _parse_grid_table(tbl, inherited_unit):
    """注記一般表1表をグリッドとして解釈する。

    戻り値: (table dict または None, 失敗検証名または None,
    単位宣言だけの表ならその単位)
    """
    rows = _grid(tbl)
    if not rows:
        return None, None, None
    # 単位だけの表は後続の表への単位宣言として吸収する
    units = {unit_declaration(c) for r in rows for c in r} - {None}
    if len(rows) == 1 and len(units) == 1 and all(
            unit_declaration(c) is not None or not c for c in rows[0]):
        return None, None, units.pop()
    header, data = _split_header(rows)
    width = len(rows[0])
    labels = _column_labels(header, width)
    unit = _table_unit(header, rows, inherited_unit)
    # 列の種類: データ行の非空セルの過半が数値なら数値列
    col_kind = []
    for j in range(width):
        kinds = [_cell_value(r[j])[0] for r in data if r[j]]
        numeric = sum(1 for k in kinds
                      if k in ("amount", "amount_unit", "percent",
                               "decimal", "bad", "count"))
        header_text = " ".join(r[j] for r in header if j < len(r))
        # 年・件数・割合等の列は、表の金額単位を継承して円にしない。
        # 列ラベル（期間等のグループ見出しを除いた葉）の語彙で決める
        leaf = labels[j]
        amount_leaf = bool(re.search(r"金額|残高", leaf))
        count_col = not amount_leaf and bool(re.search(
            r"年度|年次|満期|期限|期日|件数|人数|社数|個数|名数|"
            r"店舗数|従業員数|株数|株式数|千株", leaf))
        ratio_col = not amount_leaf and bool(re.search(
            r"割合|比率|構成比|利率|利回り|倍率|（％）|\(%\)|％$|%$",
            leaf))
        non_yen = bool(re.search(
            r"千株|株数|（株）|\(株\)|社数|（人）|\(人\)|千通貨単位|"
            r"通貨単位|（個）|\(個\)|（名）|\(名\)", header_text)) or \
            any(k == "count" for k in kinds) or count_col
        if j == 0 or not kinds or numeric * 2 < len(kinds):
            col_kind.append("label" if j == 0 else "text")
        elif ratio_col and not any(k == "amount_unit" for k in kinds):
            col_kind.append("percent" if any(k == "percent" for k in kinds)
                            else "decimal")
        elif non_yen and not any(k == "amount_unit" for k in kinds):
            col_kind.append("count")
        elif all(k in ("percent", "empty") for k in kinds):
            col_kind.append("percent")
        elif any(k == "decimal" for k in kinds) and not any(
                k in ("amount", "amount_unit") for k in kinds):
            col_kind.append("decimal")
        else:
            col_kind.append("amount")
    # 列ごとの単位: 見出しの括弧単位が優先、無ければ表の単位
    col_unit = []
    for j in range(width):
        u = None
        for r in header:
            hu = tb._amount_header_unit(r[j]) if j < len(r) else None
            if hu in tb.UNITS:
                u = tb.UNITS[hu]
        col_unit.append(u if u is not None else unit)
    out_rows = []
    for r in data:
        cells = []
        for j in range(width):
            kind, v = _cell_value(r[j])
            if col_kind[j] == "amount":
                if kind == "bad":
                    return None, "strict_grammar", None
                if kind == "amount":
                    if col_unit[j] is None:
                        return None, "unit_unknown", None
                    cells.append(v * col_unit[j])
                elif kind == "amount_unit":
                    cells.append(v[0] * v[1])
                elif kind in ("percent", "decimal", "count"):
                    cells.append(v)
                elif kind == "empty":
                    cells.append(None)
                elif any(ch.isdigit() for ch in str(v)):
                    # 数字を含む文字列セル（連結金額・範囲等）は
                    # 金額列では推測で読まず表を不合格にする
                    return None, "strict_grammar", None
                else:
                    # 金額列の文字列セル（「該当なし」等）は文字列のまま
                    cells.append(v)
            elif col_kind[j] in ("percent", "decimal", "count"):
                if kind == "bad":
                    return None, "strict_grammar", None
                if kind == "text" and any(ch.isdigit() for ch in str(v)):
                    return None, "strict_grammar", None
                if kind == "amount_unit":
                    return None, "strict_grammar", None
                cells.append(v if kind in ("percent", "decimal",
                                           "amount", "count") else
                             None if kind == "empty" else v)
            else:
                cells.append(r[j] if r[j] else None)
        out_rows.append({"label_ja": r[0], "cells": cells})
    table = {
        "columns": [{"label_ja": labels[j], "kind": col_kind[j],
                     "unit_yen": col_unit[j] if col_kind[j] == "amount"
                     else None}
                    for j in range(width)],
        "rows": out_rows,
        "_display": data, "_col_kind": col_kind, "_col_unit": col_unit,
    }
    return table, None, None


def _verify_grid_table(table, trunc):
    """注記一般表の検算。失敗検証名または None を返す。

    stack_verify の全ての合計行検算を合否に使う（方法を問わない）。
    1件でも許容幅を超えればその表の数値は出さない（fail-closed）。
    ロールフォワード等の非加算表で合計行が積み上げと合わない場合も
    数値は出さず、理由コードで残す。
    """
    data = table["_display"]
    for j, kind in enumerate(table["_col_kind"]):
        if kind != "amount":
            continue
        rows = []
        for r in data:
            vals = [_cell_value(r[jj]) for jj in range(len(r))]
            has = any(k in ("amount", "amount_unit")
                      for k, _v in vals[1:])
            ck, cv = vals[j]
            v = cv[0] if ck == "amount_unit" else \
                cv if ck == "amount" else None
            rows.append({"kind": "row", "label": r[0],
                         "key": tb.label_key(r[0]),
                         "prior": None, "current": v,
                         "_has": has})
        for r in rows:
            if not r.pop("_has") and r["current"] is None:
                r["kind"] = "header"
        rows = tb.classify(rows)
        checks, _ = tb.stack_verify(rows, "current", trunc)
        bad = [c for c in checks if c["within"] is False]
        if bad:
            return "stack_check"
        table.setdefault("verification", []).append({
            "column": j,
            "checks": len(checks),
            "exact": sum(1 for c in checks if c["exact"]),
            "within": sum(1 for c in checks if c["within"]),
        })
    return None


# --- セグメント表 ---

def _column_role(label):
    """列ラベルの語彙だけで列の役割を決める。"""
    k = tb.label_key(label or "")
    k = re.sub(r"[（(]注.*$", "", k)
    k = re.sub(r"[（(].*?[）)]", "", k)
    k = re.sub(r"^(?:前|当)(?:連結)?(?:会計年度|事業年度|年度|期末)", "", k)
    if not k:
        return "segment"
    if any(w in k for w in ("調整", "消去")):
        return "adjust"
    if k.startswith("連結") or k.endswith("計上額"):
        return "consolidated"
    if k in ("合計", "計", "合計額", "総計") or \
            k.endswith(("セグメント計", "セグメント合計", "小計")):
        return "total"
    if any(w in k for w in ("調整", "消去", "全社")) or \
            k.startswith("セグメント間取引"):
        return "adjust"
    if k.startswith("その他"):
        return "other"
    return "segment"


def _segment_candidate(header, data, context):
    """セグメント列を持つ表かどうか（列ラベルの役割で判定）。"""
    if context and _NON_SEGMENT_CONTEXT_RE.search(context):
        return False
    if not data or len(data[0]) < 3:
        return False
    labels = _column_labels(header, len(data[0]))
    # 「うち」列は内訳の部分集合であり、合計の構成列ではない。
    # そのような表は注記一般表として保持する
    if any(lab.startswith("うち") for lab in labels[1:]):
        return False
    if any(r[0].startswith("うち") for r in data):
        return False
    # 移行日だけの表は当期・前期のセグメント表ではない
    if labels[1:] and all("移行日" in lab for lab in labels[1:]):
        return False
    roles = [_column_role(lab) for lab in labels[1:]]
    # 地域別表は列ラベル自体でも止める（文脈見出しが取れない形でも
    # セグメント表にしない。注記一般表へ回す）
    region_labels = {"日本", "国内", "海外", "国外", "米国", "北米",
                     "南米", "欧州", "ヨーロッパ", "アジア", "中国",
                     "韓国", "台湾", "インド", "オセアニア",
                     "その他地域", "北米・欧州", "アジア・オセアニア"}
    seg_labels_all = [lab for lab, role in zip(labels[1:], roles)
                      if role == "segment"]
    if seg_labels_all and all(
            lab in region_labels or lab.endswith("地域")
            for lab in seg_labels_all):
        return False
    segs = roles.count("segment")
    has_total = "total" in roles or "consolidated" in roles
    if segs >= 1 and has_total and "total" in roles and (
            segs + roles.count("other") >= 2 or "adjust" in roles):
        return True
    if segs >= 1 and "consolidated" in roles and "adjust" in roles:
        return True
    # 列分割表の部品: セグメント列だけの表、合計・調整・連結だけの表。
    # 期間列だけの表（地域別・製品別の前当比較、調整表）は部品ではない
    seg_labels = [lab for lab, role in zip(labels[1:], roles)
                  if role == "segment"]

    def is_period_label(lab):
        return period_heading(lab) is not None or bool(re.fullmatch(
            r"(?:第\d+期|\d{4}年度|\d{4}年\d{1,2}月期|"
            r"\d{4}年\d{1,2}月\d{1,2}日|前年度|当年度)"
            r"(?:\s*[（(].*[）)])?", lab))

    if segs >= 2 and not has_total and not all(
            is_period_label(lab) for lab in seg_labels) and not all(
            lab in ("金額", "構成比", "構成比（％）", "比率", "割合")
            or "構成比" in lab for lab in seg_labels):
        # セグメント列のデータが金額であること（名称列の表を除く）
        numeric = 0
        total_cells = 0
        for j, role in enumerate(roles, start=1):
            if role != "segment":
                continue
            for r in data:
                if r[j]:
                    total_cells += 1
                    if _cell_value(r[j])[0] in (
                            "amount", "amount_unit"):
                        numeric += 1
        if total_cells and numeric * 2 >= total_cells:
            return True
    return has_total and "adjust" in roles and segs == 0


def _parse_segment_table(rows, inherited_unit, context):
    """セグメント表1表（単一期間）を解釈する。

    戻り値: (parsed または None, 失敗検証名または None)
    parsed: {columns: [{label_ja, role}], rows: [{label_ja, values
    (表示単位), kind}], unit_yen}
    """
    # ％記号だけの列（値の右に置かれる様式）を落とし、％行を記録する
    percent_rows = set()
    drop = []
    for j in range(1, len(rows[0])):
        cells = [r[j] for r in rows if _is_data_row(r)]
        if cells and all(c in ("", "％", "%") for c in cells) \
                and any(c in ("％", "%") for c in cells):
            drop.append(j)
            percent_rows |= {i for i, r in enumerate(rows)
                             if r[j] in ("％", "%")}
    if drop:
        rows = [[c for j, c in enumerate(r) if j not in drop]
                for r in rows]
    header, data = _split_header(rows)
    if not _segment_candidate(header, data, context):
        return None, None
    # 注記番号列は金額列ではないため落とす
    labels0 = _column_labels(header, len(rows[0]))
    drop = [j for j in range(1, len(rows[0]))
            if labels0[j] in ("注記", "注記番号", "注")]
    if drop:
        rows = [[c for j, c in enumerate(r) if j not in drop]
                for r in rows]
        header, data = _split_header(rows)
    width = len(rows[0])
    labels = _column_labels(header, width)
    # 列ごとに違う単位が宣言された表は単一単位で読めない
    header_units = set()
    for r in header:
        for c in r:
            hu = tb._amount_header_unit(c)
            if hu in tb.UNITS:
                header_units.add(tb.UNITS[hu])
            m = re.search(r"[（(](百万円|千円|億円|十億円)[）)]", c)
            if m:
                header_units.add(tb.UNITS[m.group(1)])
    if len(header_units) > 1:
        return None, "unit_mismatch"
    unit = _table_unit(header, rows, inherited_unit)
    if unit is None:
        return None, "unit_unknown"
    columns = [{"label_ja": labels[j], "role": _column_role(labels[j])}
               for j in range(1, width)]
    out_rows = []
    for ri, r in enumerate(data):
        vals = [_cell_value(c) for c in r[1:]]
        if len(header) + ri in percent_rows:
            if any(k not in ("amount", "decimal", "percent", "empty")
                   for k, _v in vals):
                return None, "strict_grammar"
            out_rows.append({
                "label_ja": r[0], "kind": "percent",
                "values": [v if k in ("amount", "decimal", "percent")
                           else None for k, v in vals]})
            continue
        kinds = {k for k, _v in vals if k != "empty"}
        if not kinds:
            out_rows.append({"label_ja": r[0], "kind": "amount",
                             "values": [None] * len(vals)})
            continue
        if "bad" in kinds:
            return None, "strict_grammar"
        if kinds <= {"percent"}:
            out_rows.append({"label_ja": r[0], "kind": "percent",
                             "values": [v for _k, v in vals]})
            continue
        if kinds <= {"decimal"}:
            out_rows.append({"label_ja": r[0], "kind": "decimal",
                             "values": [v for _k, v in vals]})
            continue
        if kinds - {"amount", "amount_unit"}:
            texts = [r[1 + j] for j, (k, _v) in enumerate(vals)
                     if k == "text"]
            if texts and all(t == r[0] for t in texts):
                # colspan で見出しが全列に繰り返されるグループ行
                out_rows.append({"label_ja": r[0], "kind": "amount",
                                 "values": [None] * len(vals)})
                continue
            if texts and not r[0] and len(set(texts)) == 1:
                # ラベルが中列に置かれ計上額列だけに値がある行。
                # 単位つき金額（「10百万円」）も落とさず読む
                values = []
                for k, v in vals:
                    if k == "amount":
                        values.append(v)
                    elif k == "amount_unit":
                        if v[1] != unit:
                            return None, "unit_mismatch"
                        values.append(v[0])
                    elif k in ("empty", "text"):
                        values.append(None)
                    else:
                        return None, "strict_grammar"
                out_rows.append({"label_ja": texts[0],
                                 "kind": "amount", "values": values})
                continue
            # 金額列に文字列が混ざる行は指標行として読めない
            if texts:
                return None, "strict_grammar"
        if kinds - {"amount", "amount_unit"}:
            # 金額行に％・小数・件数が混ざる行は種別を特定できない。
            # セルを None に落として素通しせず表を不合格にする
            return None, "strict_grammar"
        values = []
        for k, v in vals:
            if k == "amount":
                values.append(v)
            elif k == "amount_unit":
                if v[1] != unit:
                    return None, "unit_mismatch"
                values.append(v[0])
            else:
                values.append(None)
        out_rows.append({"label_ja": r[0], "kind": "amount",
                         "values": values})
    return {"columns": columns, "rows": out_rows, "unit_yen": unit}, None


def _verify_segment(parsed, trunc):
    """恒等式の検算（列の位置による一般規則＋候補モデル）。

    基本形: 左から右へ構成列（セグメント・その他・調整）を積み上げ、
    合計列・計上額列で積み上げと照合して基数をその列の値へ置き換える。
    「その他」が合計列の前にある様式と後にある様式、合計列が2つある
    様式も同じ規則で読める。基本形で合わない場合は、その他列が合計列
    の後でも合計に含まれる形（other_inside）と、合計が全構成列の和で
    計上額と一致する形（total_all）を候補として試す。どの候補でも
    合わなければ不合格（数値は出さない）。
    戻り値: (placement または None, checks)
    """
    roles = [c["role"] for c in parsed["columns"]]
    if roles.count("consolidated") > 1:
        return None, []
    first_total = next((j for j, r in enumerate(roles) if r == "total"),
                       None)
    placement = "inside_total" if first_total is not None and any(
        r == "other" for r in roles[:first_total]) else "outside_total"

    def check_row(row, model):
        """1行の検算。(ok, checks) を返す。検算対象が無ければ ok。"""
        vals = row["values"]
        checks = []

        def add(role, v, computed, n):
            diff = v - computed
            tol = tb._tol(n, trunc)
            checks.append({"label_ja": row["label_ja"], "column": role,
                           "diff": diff, "tolerance": tol,
                           "within": abs(diff) <= tol})
            return abs(diff) <= tol

        if model == "position":
            base = None
            acc = 0
            n_acc = 0
            has_component = False
            for j, role in enumerate(roles):
                v = vals[j]
                if role in ("total", "consolidated"):
                    if v is not None and (base is not None
                                          or has_component):
                        n = n_acc + (1 if base is not None else 0)
                        if not add(role, v, (base or 0) + acc, n):
                            return False, checks
                    if v is not None:
                        base, acc, n_acc = v, 0, 0
                        has_component = False
                else:
                    if v is not None:
                        has_component = True
                    acc += v or 0
                    n_acc += 1
            return True, checks
        # other_inside / total_all: 合計列は1つだけの形
        if roles.count("total") != 1:
            return False, checks
        tj = roles.index("total")
        total = vals[tj]
        if total is None:
            return True, checks
        if model == "other_inside":
            inside = [j for j, r in enumerate(roles)
                      if r in ("segment", "other")
                      or (r == "adjust" and j < tj)]
            after = [j for j, r in enumerate(roles)
                     if r == "adjust" and j > tj]
        else:  # total_all
            inside = [j for j, r in enumerate(roles)
                      if r in ("segment", "other", "adjust")]
            after = []
        if not any(vals[j] is not None for j in inside):
            return True, checks
        if not add("total", total,
                   sum(vals[j] or 0 for j in inside), len(inside)):
            return False, checks
        if "consolidated" in roles:
            cj = roles.index("consolidated")
            if vals[cj] is not None:
                computed = total + sum(vals[j] or 0 for j in after)
                if not add("consolidated", vals[cj], computed,
                           len(after) + 1):
                    return False, checks
        return True, checks

    rows = [r for r in parsed["rows"] if r["kind"] == "amount"
            and any(v is not None for v in r["values"])]
    for model, name in (("position", placement),
                        ("other_inside", "other_inside_total"),
                        ("total_all", "total_all_components")):
        checks = []
        ok = True
        for row in rows:
            row_ok, row_checks = check_row(row, model)
            checks.extend(row_checks)
            if not row_ok:
                ok = False
                break
        if ok and checks:
            return name, checks
        if model == "position":
            position_checks = checks
    return None, position_checks


# 同名・同義アンカー: セグメント行ラベル -> 本体諸表行ラベルの候補群
_ANCHOR_GROUPS = [
    ({"売上高", "売上収益", "営業収益", "外部収益", "外部顧客への売上高",
      "外部顧客からの売上収益", "外部顧客向け売上高",
      "外部顧客に対する売上高", "外部顧客に対する売上収益",
      "売上収益合計"},
     {"売上高", "売上収益", "営業収益"}),
    ({"営業利益"}, {"営業利益"}),
    ({"税引前利益", "税引前当期純利益", "税金等調整前当期純利益",
      "税金等調整前当期純利益（△）"},
     {"税引前利益", "税引前当期純利益", "税金等調整前当期純利益"}),
    ({"当期純利益", "親会社の所有者に帰属する当期純利益",
      "親会社株主に帰属する当期純利益"},
     {"当期純利益", "親会社の所有者に帰属する当期純利益",
      "親会社株主に帰属する当期純利益"}),
    ({"セグメント資産", "資産合計", "総資産"},
     {"資産合計", "資産の部合計", "総資産"}),
    ({"セグメント負債", "負債合計"}, {"負債合計"}),
    ({"資本合計", "純資産合計", "純資産の部合計"},
     {"資本合計", "純資産合計", "純資産の部合計"}),
]


def _anchor_check(parsed, period_idx, anchors, trunc):
    """計上額列（合計列だけの表は合計列）の同名・同義行が本体諸表と
    合うか。合わなければ False。

    同名の本体行が複数あり値が食い違う場合は、どれか1つに合っても
    特定できないため不合格にする（any-match で通さない）。
    タグ付け諸表のアンカーがある場合は、テキストブロック生成諸表の
    アンカーより優先する（同じ印刷表同士の照合を避ける）。
    """
    roles = [c["role"] for c in parsed["columns"]]
    if not anchors:
        return True
    if "consolidated" in roles:
        cj = roles.index("consolidated")
    elif "total" in roles and set(roles) <= {"segment", "total"}:
        # 合計列だけの表（調整・その他が無い）は合計＝計上額として照合
        cj = roles.index("total")
    else:
        return True
    unit = parsed["unit_yen"]
    tol = (1 if trunc else 0.5) * unit
    for row in parsed["rows"]:
        if row["kind"] != "amount":
            continue
        v = row["values"][cj]
        if v is None:
            continue
        key = tb.label_key(row["label_ja"])
        for seg_labels, stmt_labels in _ANCHOR_GROUPS:
            if key not in seg_labels:
                continue
            cands = [a for a in anchors
                     if a["period_idx"] == period_idx
                     and tb.label_key(a["label_ja"]) in stmt_labels]
            tagged = [a["value"] for a in cands
                      if a.get("source") != "textblock"]
            values = tagged or [a["value"] for a in cands]
            if not values:
                continue
            distinct = []
            for c in values:
                if not any(abs(c - d) <= tol for d in distinct):
                    distinct.append(c)
            if len(distinct) > 1:
                return False
            if abs(v * unit - distinct[0]) > tol:
                return False
    return True


def _split_period_groups(rows):
    """期間行グループ型（1表に前・当の行グループ）を期間ごとに割る。

    戻り値: [(period_idx, rows), ...]。割れなければ [(None, rows)]。
    """
    groups = []
    cur_period = None
    cur = []
    header = []
    seen_data = False
    for r in rows:
        p = period_heading(r[0]) if r and not _is_data_row(r) else None
        if p is None and r and not _is_data_row(r):
            m = re.fullmatch(r"(\d{4})年\d{1,2}月期", r[0])
            if m:
                p = ("year", int(m.group(1)))
        if p is not None and len(r[0]) <= 40:
            if seen_data:
                groups.append((cur_period, header + cur))
                cur = []
            cur_period = p
            continue
        if _is_data_row(r):
            seen_data = True
        elif not seen_data:
            header.append(r)
            continue
        cur.append(r)
    if cur:
        groups.append((cur_period, header + cur))
    if len(groups) >= 2 and all(p is not None for p, _ in groups):
        return groups
    return [(None, rows)]


def _period_columns(header, width):
    """転置型の期間列を特定する。

    戻り値: ({期間番号: 列番号}, 余分な期間列があるか) または None。
    前／当の表示を優先し、無ければ日付の新旧で当期・前期を決める。
    移行日等の第3の期間列は余分として知らせ、呼び出し側で注記一般表
    としても保持する（数値を落とさないため）。
    """
    labels = _column_labels(header, width)
    cols = {}
    dates = {}
    extra = False
    for j in range(1, width):
        lab = labels[j]
        if "移行日" in lab:
            extra = True
            continue
        pi = period_heading(lab)
        if pi is None:
            if "当" in lab and "前" not in lab:
                pi = 0
            elif "前" in lab and "当" not in lab:
                pi = 1
        if pi is not None:
            if pi in cols:
                return None
            cols[pi] = j
            continue
        m = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日", lab)
        if m:
            dates[j] = tuple(int(x) for x in m.groups())
            continue
        return None
    if cols:
        if set(cols) != {0, 1}:
            return None
        return cols, extra or bool(dates)
    if len(dates) < 2:
        return None
    ordered = sorted(dates, key=lambda j: dates[j])
    return {1: ordered[-2], 0: ordered[-1]}, len(ordered) > 2


def _is_period_text(text):
    return period_heading(text) is not None or bool(
        re.search(r"(?:前|当)(?:連結)?(?:会計年度|事業年度|年度|期末)",
                  text or "")) or unit_declaration(text) is not None


def _transposed_segment(rows, inherited_unit, context):
    """転置型（行＝セグメント、列＝前・当期）をセグメント表へ変換する。

    指標ごとにセグメント行が繰り返され合計・計上額行で閉じる形、
    指標ごとの表（文脈が指標名）で小計・調整・合計行を持つ形、
    指標見出し行で区切られる形を受ける。地域別・製品別の文脈は
    対象外。戻り値: [(period_idx, parsed), ...] または None
    """
    if context and _NON_SEGMENT_CONTEXT_RE.search(context):
        return None
    if not rows or len(rows[0]) not in (3, 4):
        return None
    header, data = _split_header(rows)
    width = len(rows[0])
    pc = _period_columns(header, width)
    if pc is None:
        return None
    period_cols, extra_period = pc
    unit = _table_unit(header, rows, inherited_unit)
    if unit is None:
        return None
    # 見出し行群に指標名が置かれる形（「減価償却費 | 前… | 当…」）
    metric = None
    for r in header:
        if r[0] and r[0] not in ("名称", "区分", "項目") and all(
                _is_period_text(c) or not c for c in r[1:]):
            metric = r[0].rstrip("：:")
    if metric is None and context:
        m = re.sub(r"^[a-zA-Z][．.]\s*", "", context)
        if len(m) <= 40 and "。" not in m:
            metric = m.rstrip("：:")

    def role_of(label):
        key = tb.label_key(label)
        if any(w in key for w in ("調整", "消去", "全社")):
            return "adjust"
        if key.startswith("連結"):
            return "consolidated"
        if key in ("合計", "計", "小計") or key.endswith(("計", "合計")):
            return "total"
        return _column_role(label)

    # グループへ切る。各グループは指標1件分の行群で、合計行で閉じ、
    # その後の調整・計上額・追加行を取り込む。
    groups = []
    cur = None
    attaching = False
    metric_locked = metric is not None and not (
        context and metric in ("セグメント損益", "セグメント情報"))

    def new_group():
        return {"metric": metric, "components": [], "total": None,
                "total_label": None, "consolidated": None,
                "extras": [], "closed": False, "after": [],
                "order": []}

    for r in data:
        label = r[0]
        cells = [r[period_cols[0]], r[period_cols[1]]]
        vals = [_cell_value(c) for c in cells]
        if any(k == "bad" for k, _v in vals):
            return None
        if all(k == "empty" for k, _v in vals):
            if not label:
                continue
            if "調整項目" in label and cur is not None and \
                    cur["metric"] and cur["metric"] in label:
                # 「セグメント損益と税引前利益との調整項目」等は
                # 直前グループへの追加行の見出し
                attaching = True
                continue
            if cur is not None and (cur["components"] or cur["closed"]):
                groups.append(cur)
                cur = None
            metric = label.rstrip("：:")
            metric_locked = True
            attaching = False
            continue
        if all(k == "text" for k, _v in vals if k != "empty") and \
                all(_is_period_text(c) or not c for c in cells):
            # 指標見出し行（値セルに期間・単位表示）または期間見出しの繰返し
            if label:
                if cur is not None and (cur["components"]
                                        or cur["closed"]):
                    groups.append(cur)
                    cur = None
                metric = label.rstrip("：:")
                metric_locked = True
                attaching = False
            continue
        if any(k not in ("amount", "amount_unit", "empty")
               for k, _v in vals):
            return None
        values = []
        for k, v in vals:
            if k == "amount":
                values.append(v)
            elif k == "amount_unit":
                if v[1] != unit:
                    return None
                values.append(v[0])
            else:
                values.append(None)
        role = role_of(label)
        if cur is None:
            cur = new_group()
        if not cur["closed"]:
            if role == "total":
                cur["total"] = values
                cur["total_label"] = label
                cur["order"].append("合計")
                name = re.sub(r"\s*(計|合計)$", "", label).strip()
                if tb.label_key(label) not in ("小計", "合計", "計") \
                        and name and not metric_locked:
                    # 「売上高 計」のような閉じ行は指標名を持つ
                    cur["metric"] = name
                cur["closed"] = True
                continue
            if role == "consolidated":
                cur["consolidated"] = values
                cur["closed"] = True
                continue
            if any(lab == label for lab, _r, _v in cur["components"]):
                # セグメント行の繰り返しは次の指標グループの開始
                groups.append(cur)
                metric = None
                metric_locked = False
                cur = new_group()
            cur["components"].append((label, role, values))
            cur["order"].append(label)
            continue
        # 合計で閉じた後の行
        if role == "segment" and any(
                lab == label for lab, _r, _v in cur["components"]):
            groups.append(cur)
            metric = None
            metric_locked = False
            cur = new_group()
            cur["components"].append((label, role, values))
            cur["order"].append(label)
            continue
        if role == "consolidated" and cur["consolidated"] is None:
            cur["consolidated"] = values
            continue
        if cur["consolidated"] is not None:
            cur["extras"].append((label, values))
            continue
        if role in ("adjust", "other"):
            if any(lab == label for lab, _r, _v in cur["components"]):
                cur["extras"].append((label, values))
            else:
                cur["components"].append(
                    (label, role if role in ("adjust", "other")
                     else "adjust", values))
                cur["after"].append(label)
                cur["order"].append(label)
            continue
        # 計上額行か追加行かは算術で決める（合計＋調整＝その値なら計上額）
        is_cons = True
        for pi in (0, 1):
            if values[pi] is None or cur["total"] is None or \
                    cur["total"][pi] is None:
                continue
            computed = cur["total"][pi] + sum(
                v[pi] or 0 for lab, _r, v in cur["components"]
                if lab in cur["after"])
            if abs(values[pi] - computed) > tb._tol(4, True):
                is_cons = False
        if is_cons and cur["total"] is not None:
            cur["consolidated"] = values
        else:
            # 合計の後に置かれた構成行（のれん等）として取り込む。
            # 計上額行が後で来れば恒等式で照合される
            cur["components"].append((label, "adjust", values))
            cur["after"].append(label)
            cur["order"].append(label)
            cur.setdefault("pending_extra", []).append(label)
    if cur is not None and (cur["components"] or cur["closed"]):
        groups.append(cur)
    # 計上額行が来なかったグループの pending_extra は追加行へ戻す
    for g in groups:
        if g["consolidated"] is None and g.get("pending_extra"):
            keep = []
            for lab, role, v in g["components"]:
                if lab in g["pending_extra"]:
                    g["extras"].append((lab, v))
                else:
                    keep.append((lab, role, v))
            g["components"] = keep
            g["order"] = [lab for lab in g["order"]
                          if lab not in g["pending_extra"]]
    if any(lab.startswith("うち") for g in groups
           for lab, _r, _v in g["components"]):
        return None
    groups = [g for g in groups if g["components"]]
    if not groups:
        return None
    seg_labels = []
    for g in groups:
        for lab, role, _v in g["components"]:
            if role == "segment" and lab not in seg_labels:
                seg_labels.append(lab)
    if len(seg_labels) < 2 and not any(
            g["total"] is not None or g["consolidated"] is not None
            for g in groups):
        return None
    if not any(g["total"] is not None or g["consolidated"] is not None
               for g in groups):
        return None
    # 列: 構成列（出現順、合計列は最初の閉じ位置）＋計上額列
    columns = []
    seen = set()
    role_by_label = {}
    for g in groups:
        for lab, role, _v in g["components"]:
            role_by_label.setdefault(lab, role)
    for g in groups:
        for lab in g["order"]:
            if lab not in seen:
                seen.add(lab)
                columns.append({
                    "label_ja": lab,
                    "role": "total" if lab == "合計"
                    else role_by_label[lab]})
    has_cons = any(g["consolidated"] is not None or g["extras"]
                   for g in groups)
    if has_cons:
        columns.append({"label_ja": "連結", "role": "consolidated"})
    out = []
    for pi in (0, 1):
        out_rows = []
        for g in groups:
            by_label = {lab: v[pi] for lab, _r, v in g["components"]}
            values = []
            for c in columns:
                if c["role"] == "total":
                    values.append(g["total"][pi]
                                  if g["total"] else None)
                elif c["role"] == "consolidated":
                    values.append(g["consolidated"][pi]
                                  if g["consolidated"] else None)
                else:
                    values.append(by_label.get(c["label_ja"]))
            out_rows.append({
                "label_ja": g["metric"] or g["total_label"] or "合計",
                "kind": "amount", "values": values})
            for lab, v in g["extras"]:
                ev = [None] * len(columns)
                if has_cons:
                    ev[-1] = v[pi]
                out_rows.append({"label_ja": lab, "kind": "amount",
                                 "values": ev})
        parsed = {"columns": columns, "rows": out_rows,
                  "unit_yen": unit}
        if extra_period:
            parsed["extra_period"] = True
        out.append((pi, parsed))
    return out



def _split_stacked(rows):
    """1つの物理表に積まれた複数表を見出し行の繰り返しで割る。"""
    header, data = _split_header(rows)
    if not data:
        return [rows]
    header_cells = {c for r in header for c in r if c}
    parts = []
    cur = list(rows)
    # 先頭の見出し行群の後で、見出しらしい行が再び現れたら割る
    idx = len(header)
    start = 0
    for i in range(idx + 1, len(rows)):
        r = rows[i]
        if _is_data_row(r) or r[0]:
            continue
        cells = [c for c in r[1:] if c]
        if len(cells) < 2:
            continue
        if all(c in header_cells or _column_role(c) != "segment"
               or c in ("報告セグメント",) for c in cells):
            parts.append(rows[start:i])
            start = i
    parts.append(rows[start:])
    return [p for p in parts if len(p) > 1] or [rows]


def _transposed_period_metric(rows, inherited_unit, context):
    """期間×指標の列を持つ転置型（行＝セグメント）を変換する。

    見出し1行目が期間、2行目が指標で、データ行がセグメント・合計・
    調整・連結の順に並ぶ形。戻り値: [(period_idx, parsed), ...] または None
    """
    if context and _NON_SEGMENT_CONTEXT_RE.search(context):
        return None
    header, data = _split_header(rows)
    if len(header) < 2 or not data:
        return None
    width = len(rows[0])
    period_cols = []
    for j in range(1, width):
        pi = period_heading(header[0][j])
        if pi is None:
            return None
        period_cols.append((pi, header[1][j]))
    if len({pi for pi, _m in period_cols}) != 2:
        return None
    metrics = []
    for _pi, m in period_cols:
        if m not in metrics:
            metrics.append(m)
    unit = _table_unit(header, rows, inherited_unit)
    if unit is None:
        return None
    # データ行を列へ: 合計行より前はセグメント／その他、後は調整、
    # 連結で始まる行は計上額
    columns = []
    row_values = []   # (column index, [values per (period,metric)])
    seen_total = False
    for r in data:
        vals = [_cell_value(c) for c in r[1:]]
        if any(k == "bad" for k, _v in vals):
            return None
        if all(k == "empty" for k, _v in vals):
            continue  # グループ見出し行
        key = tb.label_key(r[0])
        if key.startswith("連結"):
            role = "consolidated"
        elif key.endswith(("計", "合計")):
            role = "total"
            seen_total = True
        elif seen_total:
            role = "adjust"
        else:
            role = _column_role(r[0])
            if role in ("total", "consolidated"):
                role = "segment"
        columns.append({"label_ja": r[0], "role": role})
        converted = []
        for k, v in vals:
            if k == "amount":
                converted.append(v)
            elif k == "amount_unit":
                # 単位つき金額を None に落とさない。表の単位と違う
                # 場合は円換算が表単位で割り切れる場合だけ読む
                if v[1] == unit:
                    converted.append(v[0])
                elif (v[0] * v[1]) % unit == 0:
                    converted.append(v[0] * v[1] // unit)
                else:
                    return None
            elif k == "empty":
                converted.append(None)
            else:
                return None
        row_values.append(converted)
    if not any(c["role"] == "total" for c in columns) or \
            sum(1 for c in columns if c["role"] == "segment") < 2:
        return None
    out = []
    for pi in (0, 1):
        out_rows = []
        for metric in metrics:
            col_js = [j for j, (p2, m2) in enumerate(period_cols)
                      if p2 == pi and m2 == metric]
            if len(col_js) != 1:
                return None
            j = col_js[0]
            values = [rv[j] for rv in row_values]
            out_rows.append({"label_ja": metric, "kind": "amount",
                             "values": values})
        out.append((pi, {"columns": columns, "rows": out_rows,
                         "unit_yen": unit}))
    return out



def _split_period_columns(rows):
    """前・当の列対を持つ表を期間ごとに割る。

    見出し行に前／当の期間表示があり、各データ列へ期間を割り当て
    られる場合だけ割る。戻り値: [(period_idx, rows), ...]
    """
    header, data = _split_header(rows)
    if not header or not data:
        return [(None, rows)]
    width = len(rows[0])
    col_period = {}
    for j in range(1, width):
        for r in header:
            pi = period_heading(r[j])
            if pi is not None:
                col_period[j] = pi
                break
    if set(col_period.values()) != {0, 1} or len(col_period) != width - 1:
        return [(None, rows)]
    # 転置型（期間列が1列ずつ）は割らない。列対は期間ごとに2列以上
    if min(list(col_period.values()).count(pi) for pi in (0, 1)) < 2:
        return [(None, rows)]
    out = []
    for pi in (1, 0):
        cols = [0] + [j for j in range(1, width)
                      if col_period[j] == pi]
        out.append((pi, [[r[j] for j in cols] for r in rows]))
    return out


def parse_notes_block(el, full_name, trunc=False, periods=None,
                      anchors=None):
    """注記ブロック要素を解析する。

    periods: 本体諸表の期間（当期・前期の dict 列）。セグメント表の
    期間表示に使う。anchors: [{label_ja, period_idx, value}]（円）。
    戻り値: {notes, segments, single_segment, problems, verification,
    segment_filled, notes_filled}
    """
    items = _items(el)
    problems = []
    # 節切り: 番号が連番で進む見出しだけを主節とし、節内の列挙
    # （(1)(2) 等）は主節の中に残す。セグメント見出しは番号によらず
    # 主節として切り、連番の基準をその番号へ合わせる。
    sections = []
    cur = {"heading": None, "number": None, "items": []}
    sections.append(cur)
    context = None    # 直近の短い段落（表の文脈）
    inherited_unit = None
    inherited_period = None
    unit_at = {}      # id(table要素) -> 継承単位
    context_at = {}
    period_at = {}    # id(table要素) -> 継承期間

    def scan_declaration(text):
        nonlocal inherited_unit, inherited_period
        if len(text) > 60:
            return
        m = re.search(r"単位\s*[:：]?\s*([^\s）)]+)", text)
        if m and m.group(1) in tb.UNITS:
            inherited_unit = tb.UNITS[m.group(1)]
        elif re.fullmatch(r"[（(](百万円|千円|億円|十億円)[）)]", text):
            inherited_unit = tb.UNITS[text[1:-1]]
        p = period_heading(text)
        if p is not None:
            inherited_period = p
            return
        m = re.match(r"第(\d+)期(?:[（(]|$)", text)
        if m:
            inherited_period = ("term", int(m.group(1)))
            return
        m = re.fullmatch(r"(\d{4})年度", text)
        if m:
            inherited_period = ("year", int(m.group(1)))

    last_main = None
    # 主節の番号様式は最初の見出しで決まる（注N／N．／（N）のいずれか）。
    # 主節様式でない見出しは節内の列挙として主節の中に残す。
    main_style = None
    for kind, payload in items:
        if kind == "text":
            n = _heading_number(payload)
            if n is not False:
                main_style = "paren" if isinstance(n, tuple) else \
                    "roman" if isinstance(n, str) else "main"
                break

    def style_of(num):
        return "paren" if isinstance(num, tuple) else \
            "roman" if isinstance(num, str) else "main"

    def num_of(num):
        return num[1] if isinstance(num, tuple) else num

    for kind, payload in items:
        if kind == "text":
            num = _heading_number(payload)
            is_main = False
            if num is not False:
                if "セグメント" in payload:
                    is_main = True
                elif style_of(num) == main_style and (
                        last_main is None
                        or num_of(num) == last_main + 1):
                    is_main = True
                elif cur["heading"] and "セグメント" in cur["heading"] \
                        and style_of(num) == style_of(cur["number"]) \
                        and isinstance(num_of(num), int) \
                        and isinstance(num_of(cur["number"]), int) \
                        and num_of(num) > num_of(cur["number"]) \
                        and not _NON_SEGMENT_CONTEXT_RE.search(payload):
                    # セグメント小節の次の同様式見出しで小節を終える
                    is_main = True
            if is_main:
                cur = {"heading": payload, "number": num, "items": []}
                sections.append(cur)
                if style_of(num) == main_style and \
                        isinstance(num_of(num), int):
                    last_main = num_of(num)
                context = payload
                inherited_period = None
                # 単位宣言の継承は節内だけ。節をまたいで前の節の単位を
                # 引き継ぐと、単位を取り違えても検算では止まらない
                inherited_unit = None
                scan_declaration(payload)
                continue
            if len(payload) <= 60 and unit_declaration(payload) is None \
                    and period_heading(payload) is None \
                    and not re.fullmatch(r"第\d+期|\d{4}年度", payload):
                # 地域別・製品別の文脈はセグメント文脈が来るまで保持する
                if not (context and _NON_SEGMENT_CONTEXT_RE.search(
                        context) and "セグメント" not in payload):
                    context = payload
            scan_declaration(payload)
            cur["items"].append((kind, payload))
        else:
            rows = _grid(payload)
            if len(rows) == 1 and not _is_data_row(rows[0]):
                # 題名・単位だけの表は後続表への宣言として吸収する
                title = " ".join(c for c in rows[0] if c)
                if title:
                    if unit_declaration(title) is None:
                        context = title
                    scan_declaration(title)
                    for c in rows[0]:
                        scan_declaration(c)
                continue
            unit_at[id(payload)] = inherited_unit
            context_at[id(payload)] = context
            period_at[id(payload)] = inherited_period
            cur["items"].append((kind, payload))
    sections = [s for s in sections if s["items"] or s["heading"]]
    numbered = [s for s in sections if s["heading"]]
    if not numbered:
        problems.append("NOTES_TEXTBLOCK_NOT_FOUND")

    seg_sections = [s for s in sections
                    if s["heading"] and "セグメント" in s["heading"]]
    # 単一セグメントの言及はセグメント節の中だけを見る。無関係な節の
    # 文や否定文で single_segment を立てない
    single_phrase = any(
        kind == "text" and _single_segment_mentioned(payload)
        for s in seg_sections for kind, payload in s["items"])

    # 全表を文書順に処理する。セグメント節の表はまずセグメント表
    # として試し、候補でなければ注記一般表へ回す。
    notes_out = []
    seg_parsed = []   # (period_idx, parsed, placement, checks)
    seg_failures = []
    notes_filled = 0
    for si, sec in enumerate(sections):
        tables_out = []
        table_idx = 0
        pending_split = []  # 列分割表の結合候補（parsed, period_idx）
        sec_unit = None     # 節内で直前に確定した金額単位
        for kind, payload in sec["items"]:
            if kind != "table":
                continue
            table_idx += 1
            rows = _grid(payload)
            if not rows:
                continue
            in_seg_section = sec in seg_sections and not (
                context_at.get(id(payload))
                and "移行日" in context_at[id(payload)]
                and period_at.get(id(payload)) is None)
            handled = False
            if in_seg_section:
                for period_idx, stacked in _split_period_groups(rows):
                    stacked_unit = unit_at.get(id(payload)) or sec_unit
                    for stacked_rows in _split_stacked(stacked):
                      pm = _transposed_period_metric(
                          stacked_rows, stacked_unit,
                          context_at.get(id(payload)))
                      if pm and all(_verify_segment(tp, trunc)[0]
                                    for _pi, tp in pm):
                          for pi, tp in pm:
                              placement, checks = _verify_segment(
                                  tp, trunc)
                              seg_parsed.append(
                                  (pi, tp, placement, checks))
                              handled = True
                          continue
                      for col_pi, sub_rows in _split_period_columns(
                              stacked_rows):
                          # 転置型（列が期間）を先に試す。列分割表の部品と
                          # 誤認しないためである
                          trans = _transposed_segment(
                              sub_rows, stacked_unit,
                              context_at.get(id(payload))) or \
                              _transposed_period_metric(
                                  sub_rows, stacked_unit,
                                  context_at.get(id(payload)))
                          if trans:
                              for pi, tp in trans:
                                  if tp.get("extra_period"):
                                      # 移行日等の第3期間列の数値は
                                      # セグメント表に入らないため、
                                      # 理由コードで残す（無音で落とさない）
                                      seg_failures.append("extra_period")
                                  placement, checks = _verify_segment(
                                      tp, trunc)
                                  if placement:
                                      seg_parsed.append(
                                          (pi, tp, placement, checks))
                                  else:
                                      seg_failures.append("identity")
                                  handled = True
                              continue
                          parsed, failure = _parse_segment_table(
                              sub_rows, stacked_unit,
                              context_at.get(id(payload)))
                          if parsed is None and failure is None:
                              continue
                          if failure is not None:
                              seg_failures.append(failure)
                              handled = True
                              continue
                          pi = period_idx
                          # 表頭の期間行（前年度／当年度の列見出し）
                          if pi is None:
                              head_periods = {
                                  period_heading(c)
                                  for r in sub_rows[:2] for c in r} - {None}
                              if len(head_periods) == 1:
                                  pi = head_periods.pop()
                          if pi is None:
                              for r in sub_rows[:2]:
                                  for c in r:
                                      m = re.fullmatch(r"第(\d+)期", c)
                                      if m:
                                          pi = ("term", int(m.group(1)))
                                      m = re.fullmatch(r"(\d{4})年度", c)
                                      if m:
                                          pi = ("year", int(m.group(1)))
                          if pi is None:
                              pi = period_at.get(id(payload))
                          pending_split.append((parsed, pi))
                          stacked_unit = parsed["unit_yen"]
                          sec_unit = parsed["unit_yen"]
                          handled = True
            if handled:
                continue
            table, failure, _u = _parse_grid_table(
                payload, unit_at.get(id(payload)))
            if table is None:
                if failure:
                    problems.append(
                        f"NOTES_TEXTBLOCK_TABLE_FAILED:{si}/{table_idx}"
                        f":{failure}")
                continue
            failure = _verify_grid_table(table, trunc)
            if failure:
                problems.append(
                    f"NOTES_TEXTBLOCK_TABLE_FAILED:{si}/{table_idx}"
                    f":{failure}")
                continue
            for key in ("_display", "_col_kind", "_col_unit"):
                table.pop(key, None)
            table["index"] = table_idx
            tables_out.append(table)
            notes_filled += sum(
                1 for r in table["rows"] for c in r["cells"]
                if isinstance(c, (int, float)))
        # 列分割表の結合: 行ラベルが同一で列ラベルが互いに素な
        # 連続表を結合してから検算する。単独で検算を通る表は
        # 結合しない。
        while pending_split:
            parsed, pi = pending_split.pop(0)
            placement, checks = _verify_segment(parsed, trunc)
            def _col_key(cols):
                return [re.sub(r"[（(]注.*?[）)]", "", c["label_ja"])
                        for c in cols]
            if pending_split and pi == pending_split[0][1] and \
                    _col_key(parsed["columns"]) == \
                    _col_key(pending_split[0][0]["columns"]) and \
                    [c["role"] for c in parsed["columns"]] == \
                    [c["role"] for c in pending_split[0][0]["columns"]] and \
                    not ({r["label_ja"] for r in parsed["rows"]}
                         & {r["label_ja"]
                            for r in pending_split[0][0]["rows"]}):
                if parsed["unit_yen"] != pending_split[0][0]["unit_yen"]:
                    # 行結合で単位が違う表同士は結合せず、数値も出さない
                    pending_split.pop(0)
                    seg_failures.append("unit_mismatch")
                    continue
                # 同じ列で積まれた表（その他の項目等）は行を結合する
                nxt = pending_split.pop(0)[0]
                parsed = {"columns": parsed["columns"],
                          "rows": parsed["rows"] + nxt["rows"],
                          "unit_yen": parsed["unit_yen"]}
                placement, checks = _verify_segment(parsed, trunc)
            if pending_split and (not placement or not _verify_segment(
                    pending_split[0][0], trunc)[0]):
                nxt, npi = pending_split[0]
                disjoint = not (
                    {c["label_ja"] for c in parsed["columns"]}
                    & {c["label_ja"]
                       for c in nxt["columns"]})
                if disjoint and pi == npi and \
                        parsed["unit_yen"] != nxt["unit_yen"]:
                    # 列分割表の結合で単位が違う場合は結合せず、
                    # どちらの数値も出さず理由コードで残す
                    pending_split.pop(0)
                    seg_failures.append("unit_mismatch")
                    continue
                if disjoint and pi == npi:
                    # 行ラベル（出現順つき）で対応付けて結合する
                    def keyed(rows):
                        seen = {}
                        out = []
                        for r in rows:
                            n = seen.get(r["label_ja"], 0)
                            seen[r["label_ja"]] = n + 1
                            out.append(((r["label_ja"], n), r))
                        return out
                    left = keyed(parsed["rows"])
                    right = dict(keyed(nxt["rows"]))
                    if any(r1["kind"] != right[key]["kind"]
                           for key, r1 in left if key in right):
                        pending_split.pop(0)
                        seg_failures.append("kind_mismatch")
                        continue
                    merged_rows = []
                    for key, r1 in left:
                        r2 = right.pop(key, None)
                        merged_rows.append({
                            "label_ja": r1["label_ja"],
                            "kind": r1["kind"],
                            "values": r1["values"] + (
                                r2["values"] if r2 else
                                [None] * len(nxt["columns"]))})
                    for _key, r2 in right.items():
                        merged_rows.append({
                            "label_ja": r2["label_ja"],
                            "kind": r2["kind"],
                            "values": [None] * len(
                                parsed["columns"])
                            + r2["values"]})
                    merged = {
                        "columns": parsed["columns"]
                        + nxt["columns"],
                        "rows": merged_rows,
                        "unit_yen": parsed["unit_yen"],
                    }
                    placement, checks = _verify_segment(
                        merged, trunc)
                    if placement:
                        pending_split.pop(0)
                        parsed = merged
            if placement and pi is not None:
                seg_parsed.append((pi, parsed, placement, checks))
            elif placement and pi is None:
                seg_failures.append("period_unknown")
            else:
                seg_failures.append("identity")
        if tables_out or sec["heading"]:
            notes_out.append({
                "kind": None, "topic": sec["heading"],
                "basis": "consolidated", "source": "textblock",
                "role": full_name, "definition": None,
                "periods": periods or [],
                "sections": [{
                    "section_element": None,
                    "section_label_ja": sec["heading"],
                    "role": full_name,
                    "tables": tables_out,
                }],
            })

    # 期間トークン（第N期・YYYY年度）は、2件以上あって最大が当期と
    # 特定できる場合だけ解決する。1件だけの場合は本体諸表の期間
    # （年度トークンと期間末年の一致）と突き合わせ、それでも特定
    # できなければ period_unknown にする（前期だけの表を当期と
    # 推測しない）
    token_values = {}
    for pi, _p, _pl, _c in seg_parsed:
        if isinstance(pi, tuple):
            token_values.setdefault(pi[0], set()).add(pi[1])
    resolved = []
    for pi, parsed, placement, checks in seg_parsed:
        if isinstance(pi, tuple):
            values = token_values[pi[0]]
            if len(values) >= 2:
                diff = max(values) - pi[1]
                pi = diff if diff in (0, 1) else None
            elif pi[0] == "year" and periods:
                pi = next(
                    (i for i, per in enumerate(periods[:2])
                     if str(per.get("end") or "")[:4] == str(pi[1])),
                    None)
            else:
                pi = None
        if pi is None:
            seg_failures.append("period_unknown")
            continue
        if not _anchor_check(parsed, pi, anchors, trunc):
            seg_failures.append("anchor")
            continue
        resolved.append((pi, parsed, placement, checks))
    seg_parsed = resolved
    for failure in seg_failures:
        code = f"SEGMENT_TEXTBLOCK_VERIFY_FAILED:{failure}"
        if code not in problems:
            problems.append(code)

    # 前・当の表を同じ形で結合し、既存 segments 形式にする
    # 同じ形で単位が違う前・当表は結合せず、数値も出さない
    shape_units = {}
    for pi, parsed, placement, checks in seg_parsed:
        shape_key = (
            tuple(re.sub(r"[（(]注.*?[）)]", "", c["label_ja"])
                  for c in parsed["columns"]),
            tuple(c["role"] for c in parsed["columns"]),
            tuple((r["label_ja"], r["kind"]) for r in parsed["rows"]))
        shape_units.setdefault(shape_key, set()).add(parsed["unit_yen"])
    if any(len(units) > 1 for units in shape_units.values()):
        seg_parsed = [
            item for item in seg_parsed
            if len(shape_units[(
                tuple(re.sub(r"[（(]注.*?[）)]", "", c["label_ja"])
                      for c in item[1]["columns"]),
                tuple(c["role"] for c in item[1]["columns"]),
                tuple((r["label_ja"], r["kind"])
                      for r in item[1]["rows"]))]) == 1]
        if "unit_mismatch" not in seg_failures:
            seg_failures.append("unit_mismatch")
            code = "SEGMENT_TEXTBLOCK_VERIFY_FAILED:unit_mismatch"
            if code not in problems:
                problems.append(code)
    segment_tables = []
    segment_filled = {}
    by_shape = {}
    for pi, parsed, placement, checks in seg_parsed:
        shape = (tuple(re.sub(r"[（(]注.*?[）)]", "", c["label_ja"])
                       for c in parsed["columns"]),
                 tuple(c["role"] for c in parsed["columns"]),
                 tuple((r["label_ja"], r["kind"])
                       for r in parsed["rows"]),
                 parsed["unit_yen"])
        entry = by_shape.get(shape)
        if entry is None or pi in entry["periods_done"]:
            entry = {"parsed": parsed, "placement": placement,
                     "checks": [], "periods_done": set(),
                     "values": {}}
            by_shape.setdefault(shape, entry)
            if entry not in segment_tables:
                segment_tables.append(entry)
            # 同じ形・同じ期間の重複表は別表として保持する
            if pi in entry["periods_done"]:
                entry = {"parsed": parsed, "placement": placement,
                         "checks": [], "periods_done": set(),
                         "values": {}}
                segment_tables.append(entry)
        entry["periods_done"].add(pi)
        entry["checks"].extend(
            {**c, "period_idx": pi} for c in checks)
        for ri, row in enumerate(parsed["rows"]):
            entry["values"].setdefault(ri, {})[pi] = row["values"]
    out_segments = []
    for i, entry in enumerate(segment_tables):
        parsed = entry["parsed"]
        unit = parsed["unit_yen"]
        columns = []
        cons_label = next(
            (c["label_ja"] for c in parsed["columns"]
             if c["role"] == "consolidated"), None)
        total_label = next(
            (c["label_ja"] for c in parsed["columns"]
             if c["role"] == "total"), None)
        for c in parsed["columns"]:
            if c["role"] == "consolidated":
                depth, parent = 1, None
            elif c["role"] == "total":
                depth, parent = 2, cons_label
            elif c["role"] == "other" and \
                    entry["placement"] == "outside_total":
                depth, parent = 2, cons_label
            elif c["role"] in ("segment", "other"):
                depth = 3 if total_label else 2
                parent = total_label or cons_label
            else:  # adjust
                depth, parent = 2, cons_label
            columns.append({
                "member": None, "local": None,
                "label_ja": c["label_ja"], "depth": depth,
                "parent": parent, "role": c["role"],
            })
        rows = []
        filled = 0
        for ri, row in enumerate(parsed["rows"]):
            values = []
            for pi in (0, 1):
                per = entry["values"].get(ri, {}).get(pi)
                if per is None:
                    values.append([None] * len(columns))
                elif row["kind"] == "amount":
                    values.append([v * unit if v is not None else None
                                   for v in per])
                    filled += sum(1 for v in per if v is not None)
                else:
                    values.append(list(per))
            rows.append({
                "depth": 1, "label_ja": row["label_ja"],
                "element": None, "abstract": False, "scaffold": False,
                "kind": row["kind"], "values": values,
            })
        section = f"textblock-{i + 1:02d}"
        out_segments.append({
            "kind": "SEGMENT", "basis": "consolidated",
            "source": "textblock", "role": full_name,
            "section": section, "definition": None,
            "periods": periods or [], "columns": columns, "rows": rows,
            "identity_others_placement": entry["placement"],
            "verification": entry["checks"],
        })
        segment_filled[f"{section}/consolidated"] = filled

    # 検算に失敗したセグメント表がある場合は、言及があっても
    # 単一セグメントとは判定しない（失敗理由コードが残る）
    single_segment = bool(single_phrase and not out_segments
                          and not seg_failures)
    if not out_segments and not single_segment and not seg_failures:
        problems.append("SEGMENT_TEXTBLOCK_NOT_FOUND")
    return {
        "notes": notes_out,
        "segments": out_segments,
        "single_segment": single_segment,
        "problems": problems,
        "segment_filled": segment_filled,
        "notes_filled": notes_filled,
        "verification": {
            "sections": len(numbered),
            "segment_tables": len(out_segments),
            "segment_failures": seg_failures,
            # 恒等式で照合されなかった金額行の件数（計上額列だけに
            # 値がある行等）。後から数えられる形で記録する
            "segment_unverified_rows": sum(
                1 for _pi, parsed, _pl, checks in seg_parsed
                for row in parsed["rows"]
                if row["kind"] == "amount"
                and any(v is not None for v in row["values"])
                and row["label_ja"] not in
                {c["label_ja"] for c in checks}),
        },
    }


def parse_notes_zip(zip_path, trunc=False, periods=None, anchors=None):
    """zip から注記ブロックを探して解析する。無ければ None。"""
    blocks = tb.load_statement_blocks(zip_path)
    if "NOTES" not in blocks:
        return None
    full, el = blocks["NOTES"]
    return parse_notes_block(el, full, trunc=trunc, periods=periods,
                             anchors=anchors)
