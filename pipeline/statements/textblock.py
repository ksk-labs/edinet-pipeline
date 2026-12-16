"""テキストブロック解析器（generator.py の後段工程）。

連結諸表がテキストブロックでしか提出されていない書類（米国基準の連結、
旧様式 IFRS の連結）について、テキストブロック内の HTML 表を決定的な
規則で解析し、タグ付け書類と同じ JSON 形式の statements を作る。

方式は 2026-12-12 の実測で検証した決定的規則・検算方法・誤読防止規則・
丸め許容幅の導出に従う。作業記録は docs/records/ を参照。

検証の担保（すべてを通らなければ、その種別は不合格として理由コードを
返し、数値は呼び出し側で JSON に出さない）:
(a) 貸借一致（BS: 資産合計 = 負債側の総合計、許容幅 1 単位）
(b) 全小計のスタック検算（許容幅は _tol の導出による）
(c) タグ付け済み要約数値（Silver）との円単位照合（許容幅 0.5 単位）
(d) 金額セルの厳格文法（解釈できないセルがあれば不合格。推測で読まない）

丸めの扱い: 表示値は表示単位への四捨五入であり、明細・小計とも真値から
最大で表示単位の半分ずれる。表示単位未満の切り捨てが源泉に明記されて
いる書類では、切り捨ての正確な bound を使う（_tol 参照）。検算は完全
一致を前提にせず、ずれを実測して許容幅と比較する。0 や空欄の明細も
「単位の半分未満の真値がありうる明細」として構成件数に数える。
"""
import difflib
import io
import re
import zipfile
from datetime import date, timedelta
from lxml import etree

FW = str.maketrans("０１２３４５６７８９", "0123456789")
UNITS = {"百万円": 1_000_000, "千円": 1_000, "円": 1, "億円": 100_000_000,
         "十億円": 1_000_000_000}

# 種別ごとのテキストブロック要素名の判定キーワード（ローカル名に対する部分一致）
BLOCK_KEYWORDS = {
    "BS": ("BalanceSheet", "FinancialPosition"),
    "PL": ("StatementOfIncome", "ProfitOrLoss"),
    "CF": ("CashFlows",),
    "SE": ("ChangesInEquity", "StatementOfEquity", "ShareholdersEquity"),
}

# 要約（主要な経営指標等）のタグ付け要素。照合 (c) の対応表。
# 会計基準ごとに要素名が異なるため、候補を基準の別なく列挙し、事実が
# ある方を使う（米国基準 → IFRS の順）。値の照合方法は基準によらない。
SUMMARY_ELEMENTS = {
    "total_assets": ("jpcrp_cor:TotalAssetsUSGAAPSummaryOfBusinessResults",
                     "jpcrp_cor:TotalAssetsIFRSSummaryOfBusinessResults"),
    "equity_incl_nci": ("jpcrp_cor:EquityIncludingPortionAttributableToNonControllingInterestUSGAAPSummaryOfBusinessResults",
                        "jpcrp_cor:TotalEquityIFRSSummaryOfBusinessResults"),
    "equity_parent": ("jpcrp_cor:EquityAttributableToOwnersOfParentUSGAAPSummaryOfBusinessResults",
                      "jpcrp_cor:EquityAttributableToOwnersOfParentIFRSSummaryOfBusinessResults"),
    "cash": ("jpcrp_cor:CashAndCashEquivalentsUSGAAPSummaryOfBusinessResults",
             "jpcrp_cor:CashAndCashEquivalentsIFRSSummaryOfBusinessResults"),
    "revenues": ("jpcrp_cor:RevenuesUSGAAPSummaryOfBusinessResults",
                 "jpcrp_cor:RevenueIFRSSummaryOfBusinessResults"),
    "profit_before_tax": ("jpcrp_cor:ProfitLossBeforeTaxUSGAAPSummaryOfBusinessResults",
                          "jpcrp_cor:ProfitLossBeforeTaxIFRSSummaryOfBusinessResults"),
    "net_income_parent": ("jpcrp_cor:NetIncomeLossAttributableToOwnersOfParentUSGAAPSummaryOfBusinessResults",
                          "jpcrp_cor:ProfitLossAttributableToOwnersOfParentIFRSSummaryOfBusinessResults"),
    "cf_operating": ("jpcrp_cor:CashFlowsFromUsedInOperatingActivitiesUSGAAPSummaryOfBusinessResults",
                     "jpcrp_cor:CashFlowsFromUsedInOperatingActivitiesIFRSSummaryOfBusinessResults"),
    "cf_investing": ("jpcrp_cor:CashFlowsFromUsedInInvestingActivitiesUSGAAPSummaryOfBusinessResults",
                     "jpcrp_cor:CashFlowsFromUsedInInvestingActivitiesIFRSSummaryOfBusinessResults"),
    "cf_financing": ("jpcrp_cor:CashFlowsFromUsedInFinancingActivitiesUSGAAPSummaryOfBusinessResults",
                     "jpcrp_cor:CashFlowsFromUsedInFinancingActivitiesIFRSSummaryOfBusinessResults"),
    "operating_income": ("jpcrp_cor:OperatingIncomeLossUSGAAPSummaryOfBusinessResults",
                         "jpcrp_cor:OperatingIncomeLossIFRSSummaryOfBusinessResults"),
}

# 旧様式（日本基準用の要約要素名・会社拡張の別名）の候補。上の候補に
# 事実が無い場合だけ使う。旧様式の値は別基準の数値として併記される
# 場合があるため、解析値と一致した場合だけアンカーとして採用し、
# 一致しなければ「アンカー無し」として扱う（不一致で不合格には
# しない。必須アンカーでは結局不合格になる）。
SUMMARY_FALLBACK = {
    "total_assets": ("TotalAssetsSummaryOfBusinessResults",),
    "equity_incl_nci": ("NetAssetsSummaryOfBusinessResults",),
    "cash": ("CashAndCashEquivalentsSummaryOfBusinessResults",),
    "revenues": ("NetSalesSummaryOfBusinessResults",
                 "OperatingRevenue2AndNetSalesSummaryOfBusinessResults"
                 "InternationalFinancialReportingStandards"),
    "net_income_parent": (
        "ProfitLossAttributableToOwnersOfParentSummaryOfBusinessResults",
        "NetIncomeLossSummaryOfBusinessResults"),
    "cf_operating": (
        "NetCashProvidedByUsedInOperatingActivitiesSummaryOfBusinessResults",),
    "cf_investing": (
        "NetCashProvidedByUsedInInvestingActivitiesSummaryOfBusinessResults",),
    "cf_financing": (
        "NetCashProvidedByUsedInFinancingActivitiesSummaryOfBusinessResults",),
    "operating_income": (
        "OperatingIncomeLossSummaryOfBusinessResults",
        "OperatingIncomeIFRSSummaryOfBusinessResults",
        "OperatingProfitIFRSSummaryOfBusinessResults"),
}


class TextblockFailure(Exception):
    """検証不合格。code は理由コードの末尾（呼び出し側で理由コード化する）。"""

    def __init__(self, code, message=""):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def norm(s):
    s = s.replace("　", " ").replace("\xa0", " ")
    s = re.sub(r"\s+", " ", s).strip()
    return s.translate(FW)


def label_key(s):
    t = norm(s)
    # 列挙接頭辞（「1 現金…」「Ⅰ 流動資産」など）を落とす。数字の直後に空白が
    # ある場合だけを対象とし、「1年以内に…」のような名称自体は落とさない。
    t = re.sub(r"^(\d+|[Ⅰ-Ⅻ]+)\s+", "", t)
    t = re.sub(r"^\d+[．.、]\s*", "", t)
    t = re.sub(r"^[（(]\d+[）)]\s*", "", t)
    t = re.sub(r"\s+", "", t)
    t = t.replace("1株当り", "1株当たり")
    t = t.replace("(", "（").replace(")", "）")
    # 末尾の注記参照（「売上高（注3）」「有形固定資産（注5及び6）」等）は
    # 項目名の一部ではないため落とす
    t = re.sub(r"[（(]注[^（）()]*[）)]$", "", t)
    return t


def parse_amount(raw):
    """金額セルの厳格な解釈。解釈不能なら ValueError（推測で読まない）。"""
    t = raw.replace("　", " ").replace("\xa0", " ").strip().translate(FW)
    # 金額の前の注記参照（「※3 1,234」「※1,※2 △1,234」等）は
    # 金額の一部ではないため落とす
    t = re.sub(r"^(?:※\s*(?:\d+\s*[,、]?\s*)?)+", "", t).strip()
    if t in ("", "―", "—", "-", "–", "‐", "－", "−", "ー"):
        return None
    neg = False
    if t[0] in "△▲":
        neg = True
        t = t[1:].strip()
    if len(t) >= 2 and ((t[0] == "(" and t[-1] == ")")
                        or (t[0] == "（" and t[-1] == "）")):
        neg = True
        t = t[1:-1].strip()
    if t and t[0] in "−－-":
        neg = True
        t = t[1:].strip()
    t = t.translate(FW).replace(",", "").replace("，", "")
    if not re.fullmatch(r"\d+", t):
        raise ValueError(f"金額として解釈不能なセル: {raw!r}")
    v = int(t)
    return -v if neg else v


def _cell_text(c):
    return "".join(c.itertext())


def _cells(tr):
    return [c for c in tr if c.tag in ("td", "th")]


def _colspan(c):
    try:
        return max(1, int(c.get("colspan") or 1))
    except ValueError:
        return 1


def _amount_header_unit(text):
    """ヘッダセルが金額列なら単位文字列を返す（金額（百万円）/ 金額(百万円) /
    （百万円）のいずれの表記も受ける）。金額列でなければ None。"""
    t = norm(text)
    m = re.search(r"金額\s*[（(](.+?)[）)]", t)
    if m:
        return m.group(1)
    m = re.fullmatch(r"[（(](.+?)[）)]", t)
    if m and m.group(1) in UNITS:
        return m.group(1)
    if t in UNITS:
        # 旧様式 IFRS の様式: ヘッダセルが単位名そのもの（「百万円」等）
        return t
    return None


def _grid_rows(trs, with_origin=False):
    """tr のリストを colspan/rowspan 展開した物理グリッドにする。

    各セルは (text, colspan, origin_start_col)。由来する元セルの
    colspan と開始位置を持つ（ヘッダのグループ範囲の判定用）。
    with_origin=True の場合は各セルに由来行の添字を加えた
    (text, colspan, origin_start_col, origin_row) を返す（rowspan で
    繰り越されたセルは由来行が現在行より前になる）。
    戻り値: (grid, width)。各行は width まで空セルで埋める。
    """
    grid = []
    carry = {}  # col -> (残り rowspan, text, colspan, start, origin_row)
    for ri, tr in enumerate(trs):
        row = []
        col = 0
        cells = _cells(tr)
        ci = 0
        while ci < len(cells) or col in carry:
            if col in carry:
                rem, text, cs, start, orow = carry[col]
                row.append((text, cs, start, orow) if with_origin
                           else (text, cs, start))
                if rem == 1:
                    del carry[col]
                else:
                    carry[col] = (rem - 1, text, cs, start, orow)
                col += 1
                continue
            if ci >= len(cells):
                break
            c = cells[ci]
            ci += 1
            text = _cell_text(c)
            cs = _colspan(c)
            try:
                rs = max(1, int(c.get("rowspan") or 1))
            except ValueError:
                rs = 1
            start0 = col
            for _ in range(cs):
                row.append((text, cs, start0, ri) if with_origin
                           else (text, cs, start0))
                if rs > 1:
                    carry[col] = (rs - 1, text, cs, start0, ri)
                col += 1
        grid.append(row)
    width = max((len(r) for r in grid), default=0)
    for r in grid:
        pad = ("", 1, -1, -1) if with_origin else ("", 1, -1)
        r.extend([pad] * (width - len(r)))
    return grid, width


def _phys_from_grid(grid_row, row_idx, width, label_col=0):
    """グリッド行からデータ行解析用の物理セル列を作る。

    rowspan で繰り越されたセルは、金額が初出行に属するため空として
    扱う（ラベル列はテキストを残し、繰り越しかどうかを別に返す）。
    戻り値: (phys, label_carried, overflow)。overflow は width の外に
    空でない自セルがある場合 True。
    """
    phys = []
    label_carried = False
    overflow = False
    for j, (text, _cs, _start, orow) in enumerate(grid_row):
        carried = 0 <= orow < row_idx
        if j <= label_col:
            if j == label_col:
                label_carried = carried and bool(norm(text))
            phys.append(text)
        elif j < width:
            phys.append("" if carried else text)
        elif not carried and norm(text):
            overflow = True
    while len(phys) < width:
        phys.append("")
    return phys[:width], label_carried, overflow


_UNIT_NOTATION_RE = re.compile(r"単位\s*[：:]?\s*([^\s）)]+)")


def _table_unit_notation(tbl):
    """表の先頭2行にある「単位：X」表記を返す（無ければ None）。"""
    for tr in tbl.findall(".//tr")[:2]:
        for c in _cells(tr):
            m = _UNIT_NOTATION_RE.search(norm(_cell_text(c)))
            if m and m.group(1) in UNITS:
                return m.group(1)
    return None


def _block_unit_hint(tables, el=None):
    """ブロック内の表の先頭行と、最初の表より前のテキストから
    「単位：X」表記を探す（単位表記が本表と別の小さな表や、表の外の
    見出し行に置かれる様式用）。複数あって食い違えば None。"""
    found = {u for u in (_table_unit_notation(t) for t in tables) if u}
    if el is not None:
        parts = []
        for node in el.iter():
            if node is el:
                parts.append(node.text or "")
                continue
            if node.tag == "table":
                break
            parts.append(node.text or "")
            parts.append(node.tail or "")
        for m in _UNIT_NOTATION_RE.finditer(norm(" ".join(parts))):
            if m.group(1) in UNITS:
                found.add(m.group(1))
    return next(iter(found)) if len(found) == 1 else None


def _label_col(grid, hidx, groups):
    """項目名列を同定する: 金額列より前で、金額のあるデータ行の
    過半数に文字列（金額として読めないテキスト）がある最初の列。
    先頭に字下げ用の空列がある様式では、その空列を項目名列に
    しない（合計行だけ先頭列から始まる様式でも、明細行の項目名列
    が過半数を占める）。注記番号の列は数値だけのため項目名列に
    ならない。過半数の列が無ければ文字列の最も多い列とする。"""
    first = min(s for s, _ in groups)
    amount_rows = []
    for row in grid[hidx + 1:]:
        for start, span in groups:
            hit = False
            for k in range(span):
                if start + k < len(row):
                    try:
                        hit = parse_amount(row[start + k][0]) is not None
                    except ValueError:
                        hit = False
                if hit:
                    break
            if hit:
                amount_rows.append(row)
                break
    counts = []
    for j in range(first):
        n = 0
        for row in amount_rows:
            t = norm(row[j][0]) if j < len(row) else ""
            if not t:
                continue
            try:
                parse_amount(t)
            except ValueError:
                n += 1
        counts.append(n)
    for j, n in enumerate(counts):
        if n * 2 > len(amount_rows):
            return j
    return counts.index(max(counts)) if counts and max(counts) else 0


def _row_label(grid_row, label_col, first_group):
    """グリッド行から項目名を取る。項目名列が空の行は、より深い
    字下げ列（項目名列より右で金額列より前）の文字列、無ければ
    項目名列より前の列の文字列（部見出しが先頭列から始まる様式）
    を使う。注記番号などの数値セルは項目名にしない。"""
    def txt(j):
        return norm(grid_row[j][0]) if j < len(grid_row) else ""
    if txt(label_col):
        return txt(label_col)
    for j in range(label_col + 1, first_group):
        t = txt(j)
        if t and grid_row[j][2] == j \
                and not re.fullmatch(r"[△▲\-−\s]*[\d,，]+株", t):
            try:
                parse_amount(t)
            except ValueError:
                return t
    for j in range(label_col):
        if txt(j):
            return txt(j)
    return ""


def _colname(n_groups, ci):
    """groups の添字から列名を返す（単一期間は当期のみ）。"""
    if n_groups == 1:
        return "current"
    return ("prior", "current", "opening")[ci]


def _order_cols(cols, texts):
    """金額列を期間の順序で並べ替える。cols は [(開始位置, colspan,
    unit)]、texts は各列の期間見出しテキスト。

    列の同定は位置ではなく日付で行う: 全列に日付があり期末日が
    互いに異なれば、期末日の新しい順に当期・前期とし、3列目は
    移行日等の最も古い列として末尾に置く（検証専用）。日付が無い
    場合は期間見出しの語（移行日・前・当）で並べ、それも決まら
    なければ2列の場合だけ位置順（前期・当期）とする。3列で順序が
    決まらなければ None（誤読を避けて数値表として扱わない）。
    戻り値: [前期, 当期] または [前期, 当期, 移行日等] の cols。
    """
    ends = []
    for t in texts:
        ds = _dates_in(t)
        ends.append(ds[-1] if ds else None)
    if all(ends) and len(set(ends)) == len(ends):
        order = sorted(range(len(cols)), key=lambda i: ends[i])
    else:
        ranks = []
        for t in texts:
            if "移行日" in t or "前々" in t:
                ranks.append(0)
            elif "当" in t:
                ranks.append(2)
            elif "前" in t:
                ranks.append(1)
            else:
                ranks.append(None)
        if all(r is not None for r in ranks) \
                and len(set(ranks)) == len(ranks):
            order = sorted(range(len(cols)), key=lambda i: ranks[i])
        elif len(cols) == 2:
            return list(cols)
        else:
            return None
    cols = [cols[i] for i in order]
    # 古い順 [移行日, 前期, 当期] を [前期, 当期, 移行日] にする
    return cols[-2:] + cols[:-2]


def _two_col_layout(trs, unit_hint=None):
    """2列（前期・当期）表のレイアウトを決定的に判定する。

    対応する様式:
    - 金額ヘッダ様式: 先頭4行以内に金額ヘッダセル（金額（単位）等）が
      2つまたは3つある行。ヘッダ行の物理位置は colspan/rowspan を展開
      したグリッドで決める（区分・注記番号が rowspan で金額ヘッダ行へ
      降りてくる様式を含む）。日付行はヘッダ行の1つ上。
    - 単位表記様式: 金額ヘッダが無く、先頭4行以内に「（単位：百万円）」
      等の単位表記と、日付を含むセルが2つまたは3つある日付行を持つ表。
      日付セルの列が金額列で、日付行がヘッダ行になる。
    3列の表（IFRS 移行日の財政状態計算書等）は最も新しい2列を
    前期・当期とし、残りの列は検証専用として groups の末尾に置く。
    列順が当期・前期の表も日付で同定する（_order_cols 参照）。

    金額ヘッダセルが1つまたは4つ以上ある表は数値表として扱わない
    （None）。戻り値: dict(hidx, groups=[(開始物理位置, colspan,
    unit), ...], width, above={物理位置: テキスト}, main) または None。
    groups は [前期, 当期] または [前期, 当期, 移行日等] の順。
    """
    if len(trs) < 2:
        return None
    grid, _ = _grid_rows(trs)
    head = grid[:4]
    # 金額ヘッダ様式。金額として読めるセルを持つ行（データ行）より
    # 後ろはヘッダではない（1株当たり節見出しの「（円）」セル等を
    # 金額ヘッダと誤認しない）。
    for hidx, row in enumerate(head):
        def _amounts(r):
            n = 0
            for j, (t, _cs, start) in enumerate(r):
                if start != j:
                    continue
                try:
                    if parse_amount(t) is not None:
                        n += 1
                except ValueError:
                    pass
            return n
        if _amounts(row) >= 2:
            break
        cols = []
        for j, (t, cs, start) in enumerate(row):
            if start != j:
                continue
            u = _amount_header_unit(t)
            if u is not None:
                cols.append((j, cs, u))
        if 2 <= len(cols) <= 3:
            width = max(len(r) for r in grid[:hidx + 1])
            above = {}
            if hidx > 0:
                above = {j: norm(grid[hidx - 1][j][0])
                         for j in range(width)}
            # 日付・期間見出しはヘッダセル自体にも書かれる様式がある
            # （「前連結会計年度(2016年3月31日)（百万円）」等）ため、
            # 上の行とヘッダセルの両方から取る
            for j, _cs, _u in cols:
                above[j] = (above.get(j, "") + " "
                            + norm(row[j][0])).strip()
            cols = _order_cols(cols, [above.get(s, "") for s, _, _ in cols])
            if cols is None:
                return None
            hdr_texts = [norm(t) for t, _, _ in row]
            is_main = any(_dates_in(t) for t in above.values()) \
                or any(label_key(t) == "注記番号" for t in hdr_texts)
            return {"hidx": hidx, "groups": cols, "width": width,
                    "above": above, "main": is_main}
        if cols:
            return None
    # 単位表記様式（単位表記は本表の先頭行、または直前の別表に
    # 「（単位：百万円）」だけが置かれる様式があるため unit_hint も受ける）
    unit = None
    for row in head:
        for t, _, _ in row:
            m = _UNIT_NOTATION_RE.search(norm(t))
            if m and m.group(1) in UNITS:
                unit = m.group(1)
    if unit is None:
        unit = unit_hint
    for hidx, row in enumerate(head):
        date_cols = [(j, cs) for j, (t, cs, start) in enumerate(row)
                     if start == j and _dates_in(t)]
        if not 2 <= len(date_cols) <= 3:
            continue
        col_unit = unit
        if col_unit is None:
            # 期間見出しセル末尾の括弧に単位が入る様式
            # （「前連結会計年度(自…至…)（百万円）」）。全列で
            # 一致する場合だけ受ける。
            found = set()
            for j, _cs in date_cols:
                m = re.search(r"[（(]([^（）()]+)[）)]\s*$",
                              norm(row[j][0]))
                found.add(m.group(1) if m else None)
            if len(found) == 1 and found.pop() in UNITS:
                col_unit = re.search(r"[（(]([^（）()]+)[）)]\s*$",
                                     norm(row[date_cols[0][0]][0])
                                     ).group(1)
        if col_unit is None:
            continue
        cols = [(j, cs, col_unit) for j, cs in date_cols]
        width = max(len(r) for r in grid[:hidx + 1])
        above = {j: norm(row[j][0]) for j in range(width)}
        # 金額／百分比の2段見出し: 日付行の直下が金額列位置で「金額」、
        # 隣接サブ列で「百分比／比率／％」の見出し行なら、その行と
        # 続く％記号行を見出しの続きとして読み飛ばし、金額サブ列
        # だけを金額列とする
        if hidx + 1 < len(grid) and all(cs >= 2 for _, cs, _ in cols):
            nxt = grid[hidx + 1]
            if all(norm(nxt[j][0]) == "金額"
                   and norm(nxt[j + 1][0]) in ("百分比", "比率", "％", "%")
                   for j, _cs, _u in cols):
                cols = [(j, 1, col_unit) for j, _cs, _u in cols]
                hidx += 1
                if hidx + 1 < len(grid):
                    sym = grid[hidx + 1]
                    if all(norm(sym[j][0]) in ("", "％", "%")
                           and norm(sym[j + 1][0]) in ("％", "%")
                           for j, _cs, _u in cols):
                        hidx += 1
        # 見出し継続行: 自／至の日付が別行に分かれる様式では、
        # 金額列が日付断片か空で金額として読めるセルが無い行を
        # 見出しとして合併し、データ行にしない。
        while hidx + 1 < len(grid):
            nxt = grid[hidx + 1]
            frag = [norm(nxt[j][0]) for j, _cs, _u in cols]
            if not all(not f or _dates_in(f) for f in frag) \
                    or not any(_dates_in(f) for f in frag):
                break
            if any(norm(nxt[j][0]) and label_key(nxt[j][0])
                   not in ("注記番号", "注記")
                   for j in range(min(c[0] for c in cols))):
                break
            for (j, _cs, _u), f in zip(cols, frag):
                above[j] = above.get(j, "") + f
            hidx += 1
        cols = _order_cols(cols, [above.get(s, "") for s, _, _ in cols])
        if cols is None:
            return None
        return {"hidx": hidx, "groups": cols, "width": width,
                "above": above, "main": True}
    return None


def _one_col_layout(trs, unit_hint=None):
    """単一期間（当期のみ）の表のレイアウト判定。

    単位表記と、日付を含むセルがちょうど1つある日付行を持つ表だけを
    受ける。2列様式の表がブロック内に無い場合の代替としてのみ使う。
    """
    if len(trs) < 2:
        return None
    grid, _ = _grid_rows(trs)
    head = grid[:4]
    unit = None
    for row in head:
        for t, _, _ in row:
            m = _UNIT_NOTATION_RE.search(norm(t))
            if m and m.group(1) in UNITS:
                unit = m.group(1)
    if unit is None:
        unit = unit_hint
    if unit is None:
        return None
    for hidx, row in enumerate(head):
        cols = [(j, cs, unit) for j, (t, cs, start) in enumerate(row)
                if start == j and j > 0 and _dates_in(t)]
        if len(cols) == 1:
            width = max(len(r) for r in grid[:hidx + 1])
            above = {j: norm(row[j][0]) for j in range(width)}
            return {"hidx": hidx, "groups": cols, "width": width,
                    "above": above, "main": True}
    return None


_DATE_RE = re.compile(r"(\d{4})年(\d{1,2})月(\d{1,2})日")
_ERA_RE = re.compile(r"(平成|令和|昭和)(元|\d{1,2})年(\d{1,2})月(\d{1,2})日")
_ERA_BASE = {"平成": 1988, "令和": 2018, "昭和": 1925}


def _dates_in(text):
    t = (text or "").translate(FW)
    out = []
    for m in _DATE_RE.finditer(t):
        out.append((m.start(), f"{m.group(1)}-{int(m.group(2)):02d}-"
                                f"{int(m.group(3)):02d}"))
    for m in _ERA_RE.finditer(t):
        year = _ERA_BASE[m.group(1)] + (1 if m.group(2) == "元"
                                        else int(m.group(2)))
        out.append((m.start(), f"{year}-{int(m.group(3)):02d}-"
                                f"{int(m.group(4)):02d}"))
    return [d for _, d in sorted(out)]


def load_statement_blocks(zip_path):
    """zip 内の PublicDoc iXBRL から連結テキストブロック要素を集める。

    戻り値: {kind: (full_element_name, element)}（kind は BS/PL/CF/SE、
    連結注記全体の要素は NOTES）
    """
    z = zipfile.ZipFile(zip_path)
    blocks = {}
    for name in z.namelist():
        if "/PublicDoc/" not in name or not name.endswith("_ixbrl.htm"):
            continue
        data = z.read(name)
        if b"TextBlock" not in data:
            continue
        tree = etree.parse(io.BytesIO(data), etree.HTMLParser(encoding="utf-8"))
        for el in tree.iter():
            full = el.get("name") or ""
            local = full.split(":")[-1]
            if local in ("NotesToConsolidatedFinancialStatements"
                         "USGAAPTextBlock",
                         "NotesToConsolidatedFinancialStatements"
                         "IFRSTextBlock"):
                # 連結注記全体のブロック（notesblock.py が解析する）
                blocks.setdefault("NOTES", (full, el))
                continue
            if not local.startswith("Consolidated") \
                    or not local.endswith("TextBlock"):
                continue
            for kind, kws in BLOCK_KEYWORDS.items():
                if kind in blocks:
                    continue
                if any(kw in local for kw in kws):
                    # 包括利益計算書は PL と誤判定しない。損益計算書と
                    # 包括利益計算書の合併要素（StatementOfIncomeAnd
                    # ...ComprehensiveIncome）は PL ブロックとして読む
                    # （表が無ければ absent 判定で未作成と確定する）。
                    if kind == "PL" and "ComprehensiveIncome" in local \
                            and "StatementOfIncomeAnd" not in local:
                        continue
                    blocks[kind] = (full, el)
    return blocks


def classify(rows):
    """行の種別付け（実測報告書の規則）。

    section: 「（資産の部）」「資産の部」等の部見出し
    note: ラベル全体が括弧で囲まれた行（金額欄に株数が入る注記行を含む）
    header: 金額が両期とも無い行（グループ見出し）
    total: key が「合計」「小計」「計」で終わる行
    item: それ以外
    """
    for r in rows:
        if r["kind"] != "row":
            continue
        if re.fullmatch(r"（?.+の部）?", r["key"]):
            r["kind"] = "section"
        elif ((r["label"].startswith("（") and r["label"].endswith("）"))
              or (r["label"].startswith("(") and r["label"].endswith(")"))):
            r["kind"] = "note"
        elif r["prior"] is None and r["current"] is None \
                and r.get("opening") is None:
            r["kind"] = "header"
        elif r["key"].endswith("合計") or r["key"].endswith("小計") \
                or r["key"].endswith("計"):
            r["kind"] = "total"
        else:
            r["kind"] = "item"
    return rows


def _tol(k, trunc):
    """検算の許容幅（表示単位）。四捨五入は 0.5×(構成件数+1)。
    切り捨ての明記がある書類では、各明細と合計の誤差が1単位未満の
    ため |差| ≤ 構成件数が正確な bound になる。"""
    return float(k) if trunc else 0.5 * (k + 1)


def stack_verify(rows, col, trunc=False):
    """スタック方式で全ての合計行を検算し、ずれを実測する（実測報告書 §4）。

    col は 'prior' か 'current'。累計は (合計値, 構成する表示値の個数 k) の組で
    保持する。各 check: {label, value, computed, diff, n_components,
    tolerance=0.5*(k+1), exact, within, method}。

    合計行の解釈は値ではなく構造で決める。候補となる解釈を決定的な
    優先順で試し、許容幅に入った最初の解釈を採用する:
      - 'group': 接頭辞が開いているグループ見出しと一致する場合はその
        グループ以降の合計。接頭辞の構成要素集合（「及び／および／・」
        で分割）が見出しの構成要素集合と一致する場合（「資本及び負債
        合計」と見出し「負債及び資本」の語順違い）も同じ。接頭辞が空
        （裸の「合計」「計」）の場合は名前つきグループすべての合計
        （野村ホールディングスの資本の「計」のように、注記行が
        グループを挟む様式に対応する）。構成件数0のグループ候補は
        作らない（空見出し直後の合計には検算すべき和が無い）。
      - 'group-partial': 接頭辞が複合見出し（「負債及び資本」等）の
        先頭構成要素と一致する場合は、その見出し配下の現在の累計
        （見出しの一部だけを閉じる部分合計。見出しは閉じない）。
      - 'grand': key に「及び」「および」「・」を含み、閉じたセクションが
        ある場合はセクションをまたいだ総合計。
      - 'stack-sum': 現在のスタック全体の合計。
      - 'last-total-plus': 直前の主要合計 + その後の明細・グループ小計。
      - 'since-total': 直前の主要合計より後の明細・グループ小計のみ
        （例: 負債合計の後に来る当社株主資本合計）。
      - 'major-sum': stack-sum で確定した主要合計どうしの合計 + その後の
        明細（例: 負債および資本合計 = 負債合計 + 資本合計）。
    どの解釈でも合わない合計行は「合算行」（直後に内訳明細が続く様式）の
    解釈を試す（実測報告書 §3 の誤読防止規則 2）。

    明細行に小計列の値が併記されている場合（富士フイルムの様式:
    明細列と小計列のペアで、最終明細行にグループ小計が併記される）は、
    その小計も検算対象にする（method 'printed-subtotal'）。
    """
    checks = []
    stack = []            # [ [sum, count], ... ] 末尾が現在のグループ
    open_groups = []      # グループ見出しの key（stack と並行）
    closed = [0, 0]       # 閉じたセクションの [合計, 件数]
    majors = []           # stack-sum / grand / major-sum で確定した主要合計
    majors_all = []       # セクションをまたいだ主要合計（総合計の候補用）
    last_total = None     # 直前に確定した合計行の値（種類を問わない）
    pending = [0, 0]      # 直前の合計行より後の明細・項目の [合計, 件数]
    cur_table = None
    consumed = set()      # 合算行の内訳として消費済みの行番号
    prev_item_key = None  # 直前の明細行の key（印刷小計行の判定用）

    def ensure():
        if not stack:
            stack.append([0, 0])
            open_groups.append(None)

    def stack_sum():
        return sum(s for s, _ in stack)

    def stack_cnt():
        return sum(c for _, c in stack)

    def add_pending(v):
        pending[0] += v
        pending[1] += 1

    for idx, r in enumerate(rows):
        if idx in consumed:
            continue
        if r.get("table") != cur_table:
            cur_table = r.get("table")
            stack = []
            open_groups = []
            closed = [0, 0]
            majors = []
            majors_all = []
            last_total = None
            pending = [0, 0]
            prev_item_key = None
        if r["kind"] in ("other", "note"):
            continue
        v = r[col]
        sub = r.get(col + "_sub")
        if r["kind"] == "section":
            if stack:
                closed[0] += stack_sum()
                closed[1] += stack_cnt()
            stack = [[0, 0]]
            open_groups = [None]
            majors = []
            last_total = None
            pending = [0, 0]
        elif r["kind"] == "header":
            ensure()
            stack.append([0, 0])
            open_groups.append(r["key"])
        elif r["kind"] == "item":
            ensure()
            # 「合計」等で終わらないラベルの印刷小計行（IFRS の
            # 「親会社の所有者に帰属する持分」「売上総利益」等）:
            # 現在のグループの実行合計と一致する明細行は、明細として
            # 加算すると二重計上になるため、小計として畳む。判定は
            # 構造と値の一致だけで決め、直前の明細行と同ラベルの行は
            # 畳まない（同額の明細が並ぶ様式を小計と誤認しないため）。
            if v is not None and r["key"] != prev_item_key:
                # 最内グループだけでなく、複数グループをまたいだ合計と
                # 一致する印刷小計行（ラベルが複数行に分かれる様式等）
                # も小計として畳む。内側のレベルから順に試す。
                folded = False
                for m in range(len(stack) - 1, 0, -1):
                    s_m = sum(s for s, _ in stack[m:])
                    c_m = sum(c for _, c in stack[m:])
                    if c_m >= 2 and abs(v - s_m) <= _tol(c_m, trunc):
                        checks.append(
                            {"label": r["label"], "value": v,
                             "computed": s_m, "diff": v - s_m,
                             "n_components": c_m,
                             "tolerance": _tol(c_m, trunc),
                             "exact": v == s_m, "within": True,
                             "method": "printed-subtotal-row"})
                        stack = stack[:m] + [[v, c_m]]
                        open_groups = open_groups[:m] + [open_groups[m]]
                        last_total = v
                        pending = [0, 0]
                        prev_item_key = r["key"]
                        folded = True
                        break
                if folded:
                    continue
            prev_item_key = r["key"]
            # 空欄・0表示の明細も「単位の半分未満の真値がありうる明細」として数える
            stack[-1][0] += v if v is not None else 0
            stack[-1][1] += 1
            add_pending(v if v is not None else 0)
            if sub is not None:
                computed, k = stack[-1][0], stack[-1][1]
                diff = sub - computed
                tol = _tol(k, trunc)
                checks.append({"label": r["label"] + "（小計列）",
                               "value": sub, "computed": computed,
                               "diff": diff, "n_components": k,
                               "tolerance": tol, "exact": diff == 0,
                               "within": abs(diff) <= tol,
                               "method": "printed-subtotal"})
        elif r["kind"] == "total":
            ensure()
            if r["key"].endswith("合計") or r["key"].endswith("小計"):
                prefix = r["key"][:-2]
            else:
                prefix = r["key"][:-1]
            named = [i for i, g in enumerate(open_groups) if g is not None]
            candidates = []  # (method, computed, k, group_level)

            def _parts(text):
                return [p for p in re.split(r"及び|および|・",
                                            text.rstrip("：:")) if p]

            if prefix:
                for i in named:
                    # グループ見出し末尾の「：」は様式上の符丁として落とす
                    head = open_groups[i].rstrip("：:")
                    if head == prefix.rstrip("：:") \
                            or sorted(_parts(head)) == sorted(_parts(prefix)):
                        candidates.append(
                            ("group",
                             sum(s for s, _ in stack[i:]),
                             sum(c for _, c in stack[i:]), i))
                        break
                    if len(_parts(head)) > 1 \
                            and _parts(head)[0] == prefix.rstrip("：:"):
                        # 複合見出し配下で先頭構成要素だけを閉じる
                        # 部分合計（「負債及び資本」配下の「負債合計」）
                        candidates.append(
                            ("group-partial",
                             sum(s for s, _ in stack[i:]),
                             sum(c for _, c in stack[i:]), i))
                        break
            elif named:
                # 裸の「合計」「計」は、最も内側の名前つきグループを
                # 閉じる場合と、注記行を挟んで外側のグループを閉じる
                # 場合があるため、内側→外側の順に候補にする
                for i0 in dict.fromkeys((named[-1], named[0])):
                    candidates.append(
                        ("group", sum(s for s, _ in stack[i0:]),
                         sum(c for _, c in stack[i0:]), i0))
            if named and len(stack) > 1:
                # 接頭辞がグループ見出しと一致しない小計（「差引計」等）は
                # 最内グループの合計として解釈できる場合がある
                candidates.append(
                    ("group", stack[-1][0], stack[-1][1], len(stack) - 1))
            if prefix and len(_parts(prefix)) >= 2:
                # 複合合計（「負債及び資本合計」「負債・資本合計」）は、
                # 各構成要素の直前主要合計（「負債合計」「資本の部
                # 合計」等）の和でも検算する。部見出し様式では資産側
                # を含む閉じたセクションの和が二重計上になり、グルー
                # プ見出し様式ではスタックが資本側だけになるため。
                part_rows = []
                for part in _parts(prefix):
                    found = None
                    for pr in reversed(rows[:idx]):
                        if pr.get("table") == cur_table \
                                and pr.get("kind") == "total" \
                                and pr.get("main", True) \
                                and pr["key"] in (part + "合計",
                                                  part + "の部合計") \
                                and pr[col] is not None:
                            found = pr
                            break
                    if found is None or found in part_rows:
                        part_rows = None
                        break
                    part_rows.append(found)
                if part_rows:
                    candidates.append(
                        ("parts-sum",
                         sum(pr[col] for pr in part_rows),
                         len(part_rows), None))
            if prefix:
                # 帰属内訳の部分合計（「親会社の所有者に帰属する当期
                # 利益合計」= 直前の継続・非継続明細の和）のように、
                # 合計行と長い接頭辞を共有する直前連続明細の和も候補
                # にする。接頭辞を共有しない明細は含めない。
                run = []
                for pr in reversed(rows[:idx]):
                    if pr.get("table") != cur_table \
                            or pr.get("kind") != "item":
                        break
                    shared = 0
                    for a, b in zip(pr["key"], r["key"]):
                        if a != b:
                            break
                        shared += 1
                    if shared < 8:
                        break
                    run.append(pr)
                present = [pr[col] for pr in run if pr[col] is not None]
                if len(run) >= 2 and present:
                    candidates.append(
                        ("prefix-sum", sum(present), len(present), None))
            if closed[1] > 0 and ("及び" in r["key"] or "および" in r["key"]
                                  or "・" in r["key"]):
                candidates.append(("grand", stack_sum() + closed[0],
                                   stack_cnt() + closed[1], None))
            # BS が表分割され、負債合計が前の表、資本の部と総合計が
            # 後の表にある様式: 総合計 = 負債合計（別表）+ 資本側の
            # スタック合計。同一表内の場合はスタックに既に含まれる
            # ため対象にしない。
            if r["key"].startswith("負債") and r["key"].endswith("合計") \
                    and ("資本" in r["key"] or "純資産" in r["key"]):
                for pi, pr in enumerate(rows[:idx]):
                    if pr.get("kind") == "total" and pr.get("main") \
                            and pr["key"] == "負債合計" \
                            and pr.get("table") != cur_table \
                            and pr[col] is not None:
                        # 負債合計の後に置かれる償還可能非支配持分等の
                        # 中間区分の明細も総合計の構成要素になる
                        mezz = []
                        for q in rows[pi + 1:idx]:
                            if q.get("table") != pr.get("table") \
                                    or q.get("kind") != "item" \
                                    or not q.get("main"):
                                break
                            if q[col] is not None:
                                mezz.append(q)
                        candidates.append(
                            ("liab-plus-equity",
                             stack_sum() + pr[col]
                             + sum(q[col] for q in mezz),
                             stack_cnt() + 1 + len(mezz), None))
                        break
            if r["key"] in ("資本合計", "純資産合計"):
                for pr in reversed(rows[:idx]):
                    if pr.get("kind") == "total" and pr.get("main") \
                            and pr["key"] in ("株主資本合計",
                                              "当社株主資本合計") \
                            and pr.get("table") != cur_table \
                            and pr[col] is not None:
                        candidates.append(
                            ("prev-equity-plus",
                             stack_sum() + pr[col], stack_cnt() + 1, None))
                        break
            if last_total is not None and pending[1] == 0:
                # 直前の合計と同額で間に明細が無い別名合計（非支配持分が
                # 無い場合の「資本合計＝親会社持分合計」等）は畳む
                candidates.append(("last-total", last_total, 1, None))
            candidates.append(("stack-sum", stack_sum(), stack_cnt(), None))
            if last_total is not None and pending[1] > 0:
                candidates.append(("last-total-plus",
                                   last_total + pending[0],
                                   pending[1] + 1, None))
                candidates.append(("since-total", pending[0], pending[1],
                                   None))
            if majors:
                candidates.append(("major-sum",
                                   sum(majors) + pending[0],
                                   pending[1] + len(majors), None))
            if prefix:
                # 表分割でグループの前半の小計が別表にある様式:
                # 負債合計 = 流動負債合計（前表）+ 非流動負債合計
                # （当表のスタック）等
                prev_subs = [pr for pr in rows[:idx]
                             if pr.get("kind") == "total"
                             and pr.get("main")
                             and pr.get("table") != cur_table
                             and pr["key"].endswith(prefix + "合計")
                             and pr["key"] != r["key"]
                             and pr[col] is not None]
                if prev_subs:
                    candidates.append(
                        ("prev-table-group",
                         stack_sum() + sum(pr[col] for pr in prev_subs),
                         stack_cnt() + len(prev_subs), None))
            if len(majors_all) >= 2 and pending[1] == 0:
                # 部（資産の部・負債の部・資本の部等）をまたぐ総合計は
                # 直近2つの主要合計の和になる（負債合計+資本合計等）。
                # 資産側の主要合計は総合計と同額のため closed の全和
                # では二重計上になる。
                candidates.append(("last-two-majors",
                                   majors_all[-1] + majors_all[-2], 2, None))
            # 構成件数0のグループ候補は作らない（空見出し直後の合計は
            # グループ検算の対象にしない）
            candidates = [c for c in candidates
                          if not (c[0] in ("group", "group-partial")
                                  and c[2] == 0)]
            matched = None
            if v is None:
                matched = (candidates[0][0], candidates[0][1],
                           candidates[0][2], candidates[0][3])
            else:
                for cand in candidates:
                    if abs(v - cand[1]) <= _tol(cand[2], trunc):
                        matched = cand
                        break
            if matched is None:
                # 合算行の解釈: 直後の明細の先頭からの累計が表示値と一致する
                # 最短の箇所までを内訳として消費し、この行自体は明細1件として扱う
                acc = 0
                eaten = []
                j = idx + 1
                while (j < len(rows) and rows[j].get("table") == cur_table
                       and rows[j]["kind"] == "item"):
                    iv = rows[j][col]
                    acc += iv if iv is not None else 0
                    eaten.append(j)
                    if abs(v - acc) <= _tol(len(eaten), trunc):
                        break
                    j += 1
                else:
                    eaten = []
                if eaten:
                    diff = v - acc
                    checks.append({"label": r["label"], "value": v,
                                   "computed": acc, "diff": diff,
                                   "n_components": len(eaten),
                                   "tolerance": _tol(len(eaten), trunc),
                                   "exact": diff == 0, "within": True,
                                   "method": "combined-line"})
                    consumed.update(eaten)
                    stack[-1][0] += v
                    stack[-1][1] += 1
                    add_pending(v)
                    continue
                matched = candidates[0]
            method, computed, k, glevel = matched
            if v is not None:
                diff = v - computed
                tol = _tol(k, trunc)
                checks.append({"label": r["label"], "value": v,
                               "computed": computed, "diff": diff,
                               "n_components": k, "tolerance": tol,
                               "exact": diff == 0,
                               "within": abs(diff) <= tol,
                               "method": method})
            fold_value = v if v is not None else computed
            if method == "group-partial":
                # 見出しを閉じず、そのレベルの累計を合計値へ置き換える。
                # 上位の総合計では印刷された部分合計1件として数える。
                stack = stack[:glevel] + [[fold_value, 1]]
                open_groups = open_groups[:glevel + 1]
            elif method == "group" and r["key"] in ("小計", "計") \
                    and glevel is not None and glevel >= 1:
                # 裸の小計・計はグループを閉じず、そのグループ内の
                # 印刷小計として畳む（後に減価償却累計額と純額合計が
                # 続く様式に対応する）
                stack = stack[:glevel] + [[fold_value, k]]
                open_groups = open_groups[:glevel + 1]
            elif method == "group":
                while len(stack) > glevel:
                    stack.pop()
                    open_groups.pop()
                ensure()
                stack[-1][0] += fold_value
                stack[-1][1] += 1
            elif method in ("last-total-plus", "last-total"):
                # 値は「直前の合計 + その後の明細」として既にスタック側に
                # 反映されているため、スタックは変更しない
                pass
            elif method in ("grand", "last-two-majors", "parts-sum"):
                stack = [[fold_value, 1]]
                open_groups = [None]
                closed = [0, 0]
                majors.append(fold_value)
                majors_all.append(fold_value)
            elif method == "prefix-sum":
                # 部分合計の構成明細だけを合計値へ置き換える
                stack = [[stack_sum() - computed + fold_value,
                          max(stack_cnt() - k + 1, 1)]]
                open_groups = [None]
            elif method == "since-total":
                # 直前の合計以降の明細分だけをこの合計に置き換え、それ
                # 以前のグループ小計はスタックに残す
                stack = [[stack_sum() - pending[0] + fold_value,
                          max(stack_cnt() - pending[1] + 1, 1)]]
                open_groups = [None]
            else:  # stack-sum / major-sum: ブロックを閉じる
                stack = [[fold_value, 1]]
                open_groups = [None]
                if method in ("stack-sum", "major-sum"):
                    majors.append(fold_value)
                    majors_all.append(fold_value)
            last_total = fold_value
            pending = [0, 0]
    final = stack_sum() + closed[0]
    return checks, final


def parse_two_col_table(el, strict):
    """BS/PL 型のテキストブロック（金額列が前期・当期の2列）を解析する。

    表ごとにレイアウトを決定的に判定する:
    - 金額ヘッダ行（金額（単位）を含む行）を探し、金額列がちょうど2列の表
      だけを数値表として扱う。金額ヘッダに colspan がある表（富士
      フイルム・オムロン等）では、各年は (明細, 小計) または (空, 値) の
      サブ列ペアになるため、物理列へ展開してからサブ列を合成する
      （値がある方が1つならそれを、両方に値があれば小計側＝最後の
      サブ列を取る）。
    - データ行は「物理幅がヘッダ行と一致する」行だけとし、金額列の位置
      から前期・当期の金額を取る。物理幅が異なる行（日付と金額を並べた
      注記行など）は構造行 (other) として数え、金額としては決して
      読まない。
    - ヘッダに「注記番号」列がある表、または日付行に完全な日付がある表を
      本表 (main) とし、無い表（変動持分事業体の内訳表など、同じ「資産
      合計」等の行を持つ別表）は本表と区別する（実測報告書 §3 の誤読
      防止規則 1）。
    - 単位は本表の単位を正とする。本表でない表が異なる単位を持つ場合
      （野村ホールディングスの十億円単位の要約表、1株当たり情報の円
      単位の表など）は、その表の行を金額として読まない。

    strict=True（BS）では、データ行の金額セルが解釈不能なら例外にする。
    strict=False（PL）では、金額として読めない行（1株当たり金額の
    「165.53円」など、セル自体が円単位・小数を明示する行に限る）を
    金額行として扱わない。それ以外の解釈不能セルは例外にする。

    戻り値: (unit_mult, col_dates, rows)
    col_dates: {'prior': [dates...], 'current': [dates...]}（日付行の各金額列
    に対応するセルから抽出した日付。BS は期末日1つ、PL は自・至の2つ）
    rows: dict(label, key, prior, current, table, main, kind)
    """
    tables = el.findall(".//table")
    if not tables:
        raise TextblockFailure("layout", "テキストブロック内に table が無い")
    # 第1パス: 表ごとのレイアウト判定
    unit_hint = _block_unit_hint(tables, el)
    layouts = []
    prev_unit = None
    for tbl in tables:
        trs = tbl.findall(".//tr")
        lay = {"trs": trs, "numeric": False}
        if len(trs) >= 2:
            tl = _two_col_layout(
                trs, unit_hint=prev_unit or unit_hint)
            if tl is not None:
                units = [u for _, _, u in tl["groups"]]
                if any(u not in UNITS for u in units):
                    raise TextblockFailure("layout",
                                           f"未知の単位表記: {units}")
                if len(set(units)) > 1:
                    raise TextblockFailure("layout",
                                           "1つの表の中で単位が異なる")
                lay.update(numeric=True, hidx=tl["hidx"],
                           unit=UNITS[units[0]], main=tl["main"],
                           width=tl["width"],
                           groups=[(s, cs) for s, cs, _ in tl["groups"]],
                           above=tl["above"])
        notation = _table_unit_notation(tbl)
        if notation:
            prev_unit = notation
        layouts.append(lay)
    # 継続表: 見出し行が無くレイアウト判定できない表でも、直前の本表と
    # 物理幅が一致し、金額列位置のセルがすべて厳格文法で読める場合は、
    # 直前表のレイアウト（金額列位置・単位・本表区分）を継承して読む
    # （BS 後半表に見出し行が無い様式）。先頭の空行は読み飛ばす。
    # 継承するのは列位置と単位だけで、数値は従来どおり全検算を通す。
    for i in range(1, len(layouts)):
        lay, prev = layouts[i], layouts[i - 1]
        if lay.get("numeric") or not prev.get("numeric") \
                or not prev.get("main") \
                or _table_unit_notation(tables[i]):
            continue
        grid, width = _grid_rows(lay["trs"])
        if width != prev["width"]:
            continue
        first = next((ri for ri, row in enumerate(grid)
                      if any(norm(c[0]) for c in row)), None)
        if first is None:
            continue
        has_amount = False
        readable = True
        for row in grid[first:]:
            for start, span in prev["groups"]:
                for k in range(span):
                    try:
                        if parse_amount(row[start + k][0]) is not None:
                            has_amount = True
                    except ValueError:
                        readable = False
        if readable and has_amount:
            lay.update(numeric=True, hidx=first - 1, unit=prev["unit"],
                       main=True, width=prev["width"],
                       groups=prev["groups"], above=prev["above"])
    if not any(l.get("numeric") for l in layouts):
        # 2列様式の表が無いブロックでは、単一期間（当期のみ）様式を試す
        prev_unit = None
        for lay, tbl in zip(layouts, tables):
            trs = lay["trs"]
            if len(trs) >= 2:
                tl = _one_col_layout(
                    trs, unit_hint=prev_unit or unit_hint)
                if tl is not None:
                    units = [u for _, _, u in tl["groups"]]
                    lay.update(numeric=True, hidx=tl["hidx"],
                               unit=UNITS[units[0]], main=tl["main"],
                               width=tl["width"],
                               groups=[(s, cs)
                                       for s, cs, _ in tl["groups"]],
                               above=tl["above"])
            notation = _table_unit_notation(tbl)
            if notation:
                prev_unit = notation
    # 単位の決定: 本表の単位を正とする。本表どうしで単位が異なる場合は、
    # データ行の最も多い本表の単位を正とする（1株当たり情報のように
    # 円単位の別表が本表の体裁を持つ場合があるため）。同数なら特定
    # できないものとして失敗させる。
    main_units = {l["unit"] for l in layouts
                  if l.get("numeric") and l.get("main")}
    if len(main_units) > 1:
        mains = [l for l in layouts if l.get("numeric") and l.get("main")]
        mains.sort(key=lambda l: len(l["trs"]) - l["hidx"] - 1,
                   reverse=True)
        best = len(mains[0]["trs"]) - mains[0]["hidx"] - 1
        if len(mains) > 1 and best == len(mains[1]["trs"]) \
                - mains[1]["hidx"] - 1:
            raise TextblockFailure("layout",
                                   "本表の間で単位が異なり特定できない")
        unit_mult = mains[0]["unit"]
        for l in mains[1:]:
            if l["unit"] != unit_mult:
                l["numeric"] = False
    elif main_units:
        unit_mult = next(iter(main_units))
    else:
        nums = [l for l in layouts if l.get("numeric")]
        if not nums:
            raise TextblockFailure("layout",
                                   "単位表記（金額（…））が見つからない")
        unit_mult = nums[0]["unit"]
    # 第2パス: 行の解析
    col_dates = {"prior": [], "current": [], "opening": []}
    rows = []
    for tidx, lay in enumerate(layouts):
        trs = lay["trs"]
        # 「1株当たり」を含むラベル行以降は1株当たり情報の節として扱う
        # （単位の宣言が節の見出し行側にある様式への対応）
        per_share = False
        if not lay.get("numeric") or lay["unit"] != unit_mult:
            for tr in trs:
                cs = _cells(tr)
                rows.append({"kind": "other", "table": tidx, "main": False,
                             "label": norm(_cell_text(cs[0])) if cs else ""})
            continue
        for ci, (start, _span) in enumerate(lay["groups"]):
            colname = _colname(len(lay["groups"]), ci)
            dates = _dates_in(lay["above"].get(start, ""))
            if dates and not col_dates[colname]:
                col_dates[colname] = dates
        grid, _gw = _grid_rows(trs, with_origin=True)
        label_col = _label_col(grid, lay["hidx"], lay["groups"])
        for ri in range(lay["hidx"] + 1, len(trs)):
            cs = _cells(trs[ri])
            # rowspan で繰り越された空セル・金額セルがある行は、素の
            # 物理幅では列がずれるため、グリッド展開で列を合わせる。
            # 繰り越しの金額は初出行に属するものとして空にし、二重に
            # 数えない。ラベル自体が繰り越しの行（継続行）と、全幅に
            # 広がる単一セル行は金額行として読まない。
            phys, label_carried, overflow = _phys_from_grid(
                grid[ri], ri, lay["width"], label_col)
            label = _row_label(grid[ri], label_col,
                               min(s for s, _ in lay["groups"]))
            if "1株当たり" in label or "1株当り" in label:
                per_share = True
            if label_carried or overflow or (
                    len(cs) == 1 and _colspan(cs[0]) < lay["width"]):
                rows.append({"kind": "other", "table": tidx,
                             "main": lay["main"], "label": label})
                continue
            bad_cells = []
            values = {"prior": None, "current": None, "opening": None}
            subs_out = {"prior": None, "current": None, "opening": None}
            for ci, (start, span) in enumerate(lay["groups"]):
                colname = _colname(len(lay["groups"]), ci)
                subs = []
                for k in range(span):
                    try:
                        subs.append(parse_amount(phys[start + k]))
                    except ValueError:
                        subs.append(None)
                        bad_cells.append(phys[start + k])
                present = [v for v in subs if v is not None]
                if not present:
                    values[colname] = None
                    subs_out[colname] = None
                elif len(present) == 1:
                    values[colname] = present[0]
                    subs_out[colname] = None
                elif subs[0] is not None and subs[-1] is not None:
                    # 明細列と小計列の両方に値がある行（富士フイルム様式）:
                    # 明細列がこの行の値で、小計列は印刷されたグループ
                    # 小計として検算対象にする
                    values[colname] = subs[0]
                    subs_out[colname] = subs[-1]
                else:
                    values[colname] = present[-1]
                    subs_out[colname] = None
            if bad_cells and (not label
                              or all("株" in t for t in bad_cells)):
                # 空ラベルの断片行と、株式数を金額欄に書く注記行は
                # 金額行ではない
                rows.append({"kind": "other", "table": tidx,
                             "main": lay["main"], "parse_error": True,
                             "label": label})
                continue
            if bad_cells and all(
                    re.fullmatch(r"[（(]?\s*(?:単位\s*[:：]\s*)?"
                                 r"(?:円|千円|百万円|億円|十億円)\s*[）)]?",
                                 norm(t))
                    for t in bad_cells) \
                    and all(v is None for v in values.values()) \
                    and all(v is None for v in subs_out.values()):
                # 1株当たり節の見出し行に置かれる単位宣言セル
                # （「（単位：円）」）は金額ではなく構造行である。
                # 他の金額列に値が無い行だけを対象とする。
                rows.append({"kind": "other", "table": tidx,
                             "main": lay["main"], "parse_error": True,
                             "label": label})
                continue
            if bad_cells:
                # PL (strict=False) では、別単位の行と、1株当たり情報の
                # 節の小数セル（円単位の1株当たり金額）は金額行として
                # 扱わない（金額列の数値ではないため）
                if not strict and all(_is_foreign_unit_cell(t)
                                      or (per_share and _is_decimal_cell(t))
                                      for t in bad_cells):
                    rows.append({"kind": "other", "table": tidx,
                                 "main": lay["main"], "parse_error": True,
                                 "label": label})
                    continue
                raise TextblockFailure(
                    "strict_grammar",
                    f"金額として解釈不能なセルを含む行: {label!r}")
            rows.append({
                "kind": "row", "table": tidx, "main": lay["main"],
                "label": label, "key": label_key(label),
                "prior": values["prior"], "current": values["current"],
                "opening": values["opening"],
                "prior_sub": subs_out["prior"],
                "current_sub": subs_out["current"],
                "opening_sub": subs_out["opening"],
            })
    return unit_mult, col_dates, rows


def _is_foreign_unit_cell(raw):
    """セルが「円単位・小数」を明示する金額か（1株当たり金額など）。

    空でなく、金額として解釈不能で、かつ「円」を含み小数点を持つ場合
    だけを対象とする。それ以外は誤読防止のため対象にしない。
    """
    t = raw.replace("　", " ").strip()
    if t in ("", "―", "—", "-", "–", "‐", "－", "−", "ー"):
        return False
    try:
        parse_amount(t)
        return False
    except ValueError:
        pass
    t2 = t.translate(FW)
    return "円" in t2 and ("." in t2 or "．" in t2
                           or re.search(r"\d+\s*円\s*\d+\s*銭", t2)
                           is not None
                           or re.fullmatch(r"[△▲－―\-−\s]*円", t2)
                           is not None)


def _is_decimal_cell(raw):
    """小数を含む金額状のセルか。

    1株当たり金額（円単位の小数）のように、表示単位の整数金額では
    あり得ないセルを判定する。括弧・△の符号は除いて判定する。
    """
    t = raw.replace("　", " ").replace("\xa0", " ").strip()
    if len(t) >= 2 and ((t[0] == "(" and t[-1] == ")")
                        or (t[0] == "（" and t[-1] == "）")):
        t = t[1:-1].strip()
    if t and t[0] in "△▲−－-":
        t = t[1:].strip()
    t = t.translate(FW).replace(",", "").replace("，", "")
    return re.fullmatch(r"\d+\.\d+", t) is not None


def parse_cf_table(el):
    """CF 型のテキストブロックを解析する。

    レイアウトは表ごとに決定的に判定する:
    - 金額ヘッダに colspan=2 がある表（小松製作所・オムロン・富士フイルム）:
      各年は (明細, 小計) のサブ列ペア、または (値, 空) のペア。サブ列のうち
      値がある方が1つならそれを、両方に値があれば小計側（2番目）を取る。
    - それ以外: 金額ヘッダ列の位置がそのまま金額列（前期・当期）。
    表が複数に分かれている場合は行を連結する（野村ホールディングス）。
    データ行は「物理幅がヘッダ行と一致する」行だけを対象とし、金額セルが
    解釈不能なら例外にする（厳格文法）。

    戻り値: (unit_mult, col_dates, rows)
    """
    tables = el.findall(".//table")
    if not tables:
        raise TextblockFailure("layout", "テキストブロック内に table が無い")
    unit_mult = None
    unit_hint = _block_unit_hint(tables, el)
    prev_unit = None
    col_dates = {"prior": [], "current": [], "opening": []}
    rows = []
    prev_layout = None  # (width, groups, unit) 継続表の継承用
    # 2列様式の表が無いブロックでは単一期間様式を試す
    single = not any(
        _two_col_layout(t.findall(".//tr"), unit_hint=unit_hint)
        for t in tables if len(t.findall(".//tr")) >= 2)
    for tidx, tbl in enumerate(tables):
        trs = tbl.findall(".//tr")
        if len(trs) < 2:
            continue
        tl = (_one_col_layout(trs, unit_hint=prev_unit or unit_hint)
              if single else
              _two_col_layout(trs, unit_hint=prev_unit or unit_hint))
        notation = _table_unit_notation(tbl)
        if notation:
            prev_unit = notation
        if tl is None and prev_layout is not None \
                and not notation:
            # 継続表: 見出し行が無くレイアウト判定できない表でも、
            # 直前表と物理幅が一致し金額列位置のセルがすべて厳格
            # 文法で読める場合は、直前表のレイアウトを継承する
            # （BS の継続表と同じ規則）。
            pwidth, pgroups, punit = prev_layout
            grid0, width0 = _grid_rows(trs)
            if width0 == pwidth:
                first = next((ri for ri, row in enumerate(grid0)
                              if any(norm(c[0]) for c in row)), None)
                readable = first is not None
                has_amount = False
                if readable:
                    for row in grid0[first:]:
                        for start, span in pgroups:
                            for k in range(span):
                                try:
                                    if parse_amount(
                                            row[start + k][0]) is not None:
                                        has_amount = True
                                except ValueError:
                                    readable = False
                if readable and has_amount:
                    unit_name = next(u for u, m in UNITS.items()
                                     if m == punit)
                    tl = {"hidx": first - 1, "width": pwidth,
                          "groups": [(s, cs, unit_name)
                                     for s, cs in pgroups],
                          "above": {}}
        if tl is None:
            continue
        hidx = tl["hidx"]
        width = tl["width"]
        for _, _, u in tl["groups"]:
            if u not in UNITS:
                raise TextblockFailure("layout", f"未知の単位表記: {u}")
            if unit_mult is None:
                unit_mult = UNITS[u]
            elif unit_mult != UNITS[u]:
                raise TextblockFailure("layout", "表間で単位が異なる")
        groups = []  # (開始物理位置, colspan) 前期・当期の順
        for ci, (start, span, _u) in enumerate(tl["groups"]):
            colname = _colname(len(tl["groups"]), ci)
            dates = _dates_in(tl["above"].get(start, ""))
            if dates and not col_dates[colname]:
                col_dates[colname] = dates
            groups.append((start, span))
        prev_layout = (width, groups, unit_mult)
        grid, _gw = _grid_rows(trs, with_origin=True)
        label_col = _label_col(grid, hidx, groups)
        for ri in range(hidx + 1, len(trs)):
            cs = _cells(trs[ri])
            # rowspan の繰り越しがある行はグリッド展開で列を合わせ、
            # 繰り越しの金額は初出行に属するものとして空にする
            # （parse_two_col_table と同じ規則）。
            phys, label_carried, overflow = _phys_from_grid(
                grid[ri], ri, width, label_col)
            label = _row_label(grid[ri], label_col,
                               min(s for s, _ in groups))
            if label_carried or overflow or len(cs) == 1:
                # ラベルが繰り越しの継続行と、全幅に広がる単一セル行
                # （補足開示の見出し・注記文）は金額行として読まない
                rows.append({"kind": "other", "table": tidx, "main": True,
                             "label": label})
                continue
            values = {"prior": None, "current": None, "opening": None}
            subs_out = {"prior": None, "current": None, "opening": None}
            has_amount_text = False
            bad_amount = False
            for ci, (start, span) in enumerate(groups):
                colname = _colname(len(groups), ci)
                subs = []
                for k in range(span):
                    t = phys[start + k]
                    if t.replace("　", " ").strip() not in ("",):
                        has_amount_text = True
                    try:
                        subs.append(parse_amount(t))
                    except ValueError:
                        if label:
                            raise TextblockFailure(
                                "strict_grammar",
                                f"CF の金額セルが解釈不能: {label!r}")
                        bad_amount = True
                        subs.append(None)
                present = [v for v in subs if v is not None]
                if not present:
                    values[colname] = None
                    subs_out[colname] = None
                elif len(present) == 1:
                    values[colname] = present[0]
                    subs_out[colname] = None
                elif subs[0] is not None and subs[-1] is not None:
                    # 明細列と小計列の両方に値がある行: 明細列がこの行の値
                    values[colname] = subs[0]
                    subs_out[colname] = subs[-1]
                else:
                    values[colname] = present[-1]
                    subs_out[colname] = None
            if bad_amount:
                # 空ラベルの断片行は金額行ではない
                rows.append({"kind": "other", "table": tidx, "main": True,
                             "label": label})
            elif not has_amount_text:
                rows.append({"kind": "row", "table": tidx, "main": True,
                             "label": label, "key": label_key(label),
                             "prior": None, "current": None,
                             "opening": None})
            else:
                rows.append({"kind": "row", "table": tidx, "main": True,
                             "label": label, "key": label_key(label),
                             "prior": values["prior"],
                             "current": values["current"],
                             "opening": values["opening"],
                             "prior_sub": subs_out["prior"],
                             "current_sub": subs_out["current"],
                             "opening_sub": subs_out["opening"]})
    if unit_mult is None:
        raise TextblockFailure("layout", "単位表記（金額（…））が見つからない")
    return unit_mult, col_dates, rows


def cf_key_values(rows):
    """CF の主要行を構造的な特徴で決定的に探す（実測報告書・crosscheck の規則）。

    小計行のラベルは「…（純額）」型と、セクション見出しと同文の型がある。
    """
    def find(pred):
        for r in rows:
            if r.get("kind") in ("item", "total") and pred(r["key"]):
                return r
        return None

    def find_after(anchor, pred):
        seen = False
        for r in rows:
            if r is anchor:
                seen = True
                continue
            if seen and r.get("kind") in ("item", "total") and pred(r["key"]):
                return r
        return None

    def find_between(anchor_a, anchor_b, pred):
        seen = False
        for r in rows:
            if r is anchor_a:
                seen = True
                continue
            if anchor_b is not None and r is anchor_b:
                break
            if seen and r.get("kind") in ("item", "total") and pred(r["key"]):
                return r
        return None

    def _cf_section_candidates(prefix):
        # 「営業活動による（純）キャッシュ・フロー」「営業活動から得た
        # 現金＜純額＞」等の小計行候補。見出し行は値が無く kind が
        # header になるため、item/total に限れば誤認しない。
        return [r for r in rows
                if r.get("kind") in ("item", "total")
                and r["key"].startswith(prefix)
                and ("キャッシュ" in r["key"] or "純額" in r["key"]
                     or "純増" in r["key"] or "純減" in r["key"]
                     or "純現金" in r["key"])]

    def _idx(r):
        return next(i for i, x in enumerate(rows) if x is r)

    # 区分小計は区分内で最後の候補行とする（税引前小計「営業活動から
    # 生じたキャッシュ・フロー」の後に法人所得税支払と真の小計が
    # 続く様式で、最初の候補を取ると差が税支払額と一致して落ちる）。
    op_c = _cf_section_candidates("営業活動")
    inv_c = _cf_section_candidates("投資活動")
    fin_c = _cf_section_candidates("財務活動")
    op = ([r for r in op_c if not inv_c or _idx(r) < _idx(inv_c[0])]
          or op_c or [None])[-1]
    inv = ([r for r in inv_c if not fin_c or _idx(r) < _idx(fin_c[0])]
           or inv_c or [None])[-1]
    fin = fin_c[-1] if fin_c else None
    # 調整行（売却目的保有への振替・新規連結・連結除外等に伴う現金の
    # 増減）は純増減行の前・純増減と期首の間・期首と期末の間の
    # どこにも置かれる。原因語＋現金で同定し、net 候補からは外す。
    _ADJ_CAUSES = ("売却目的", "振替", "新規連結", "連結除外",
                   "決算期変更", "合併", "会社分割", "事業譲渡")

    def _is_adj(k):
        return "現金" in k and any(c in k for c in _ADJ_CAUSES)

    def _net_pred(k):
        if _is_adj(k):
            return False
        # 末尾括弧（（△は減少）等）と末尾の「/」（増加/(減少)）を
        # 除いてから末尾判定する
        k = re.sub(r"（[^）]*）$", "", k).rstrip("/／")
        return ("増減額" in k or "純増減" in k
                or "純増加" in k or "純減少" in k
                or k.endswith("純増") or k.endswith("純減")
                or k.endswith("増減")
                or "増加（△減少）" in k or "増加額（純額）" in k
                or "減少額（純額）" in k or "増減額（純額）" in k
                or "増加（減少）額" in k or "増加（減少）" in k
                or ("現金" in k and (k.endswith("増加額")
                                     or k.endswith("減少額")
                                     or k.endswith("増加")
                                     or k.endswith("減少")
                                     or "増加・減少" in k
                                     or "減少・増加" in k))
                or k.startswith("純キャッシュ"))

    # 純増減額は財務活動の小計より後で探す（明細行の「増加」等と
    # 誤認しない）。「現金」で始まる行を優先する。
    net = None
    if fin is not None:
        net = find_after(fin, lambda k: k.startswith("現金")
                         and _net_pred(k)) \
            or find_after(fin, _net_pred)
    beg = find(lambda k: "期首" in k and "残高" in k)
    end = find(lambda k: "期末" in k and "残高" in k)
    # 為替の影響行: 財務活動の小計より後にある行のうち、為替/換算と
    # 影響/変動/差額を含むもの。純増減額の前（営業+投資+財務+為替=
    # 純増減の様式）と後（期首+純増減+為替=期末の様式）のどちらにも
    # 現れるため、恒等式への組み込みは位置で決める（cf_identity_checks）。
    # 営業活動の明細行（為替差損益等）は財務活動の小計より前にあるため
    # 対象にならない。
    fx = None
    if fin is not None:
        fin_idx = next(i for i, r in enumerate(rows) if r is fin)
        skip = {id(x) for x in (op, inv, fin, net, beg, end)
                if x is not None}
        for r in rows[fin_idx + 1:]:
            if id(r) in skip or r.get("kind") not in ("item", "total"):
                continue
            if ("為替" in r["key"] or "換算" in r["key"]) \
                    and ("影響" in r["key"] or "変動" in r["key"]
                         or "差額" in r["key"]):
                fx = r
                break
    adj = []
    if fin is not None:
        skip = {id(x) for x in (op, inv, fin, net, beg, end, fx)
                if x is not None}
        adj = [r for r in rows[_idx(fin) + 1:]
               if id(r) not in skip
               and r.get("kind") in ("item", "total")
               and _is_adj(r["key"])
               and (end is None or _idx(r) < _idx(end))]
    return {
        "op": op,
        "inv": inv,
        "fin": fin,
        "fx": fx,
        "net": net,
        "beg": beg,
        "end": end,
        "adj": adj,
    }


def cf_identity_checks(rows, trunc=False, _fx_flip=False):
    """CF の恒等式の検算: 営業+投資+財務(+為替) = 純増加額、期首+純増加 = 期末。

    為替行の帰属は印刷位置だけで決めず、位置どおりの帰属で両恒等式
    が成立しない場合は反対の帰属も試し、成立する帰属が1通りだけの
    場合にそれを採用する（どちらも成立しない場合は位置どおりの
    不合格を返す）。許容幅は変えない。
    許容幅は 0.5 × (構成件数 + 1) 単位。戻り値: (checks, missing)
    """
    kv = cf_key_values(rows)
    missing = [k for k in ("op", "inv", "fin", "net", "beg", "end")
               if kv[k] is None]
    checks = []
    if missing:
        return checks, missing
    # 為替行の位置: 純増減額より後にある場合は第2恒等式に組み込む
    fx_after_net = False
    net_idx = next(i for i, r in enumerate(rows) if r is kv["net"])
    if kv["fx"] is not None:
        fx_idx = next(i for i, r in enumerate(rows) if r is kv["fx"])
        fx_after_net = (fx_idx > net_idx) != _fx_flip
    # 調整行の位置: 純増減額より前は第1恒等式、後は第2恒等式
    adj_before = [r for r in kv["adj"]
                  if next(i for i, x in enumerate(rows) if x is r)
                  < net_idx]
    adj_after = [r for r in kv["adj"] if r not in adj_before]
    for col in ("prior", "current"):
        parts = [kv["op"], kv["inv"], kv["fin"]]
        if kv["fx"] is not None and not fx_after_net:
            parts.append(kv["fx"])
        parts.extend(r for r in adj_before if r[col] is not None)
        if any(p[col] is None for p in parts) or kv["net"][col] is None:
            checks.append({"identity": "op+inv+fin(+fx)=net", "col": col,
                           "diff": None, "exact": None, "within": None})
            continue
        s = sum(p[col] for p in parts)
        d = kv["net"][col] - s
        tol = _tol(len(parts), trunc)
        checks.append({"identity": "op+inv+fin(+fx)=net", "col": col,
                       "diff": d, "tolerance": tol, "exact": d == 0,
                       "within": abs(d) <= tol})
        if kv["beg"][col] is None or kv["end"][col] is None:
            checks.append({"identity": "beg+net=end", "col": col,
                           "diff": None, "exact": None, "within": None})
            continue
        parts2 = [kv["beg"][col], kv["net"][col]]
        id2 = "beg+net=end"
        if fx_after_net and kv["fx"] is not None \
                and kv["fx"][col] is not None:
            parts2.append(kv["fx"][col])
            id2 = "beg+net(+fx)=end"
        for r in adj_after:
            if r[col] is not None:
                parts2.append(-r[col] if "控除" in r["key"] else r[col])
                id2 = "beg+net(+adj)=end"
        # 期首残高と期末残高の間にある調整行（連結子会社の決算期変更に
        # 伴う増減、売却目的保有への分類による控除等）も恒等式の
        # 構成要素になる。「控除」を含む行は差し引く。
        beg_idx = next(i for i, r in enumerate(rows) if r is kv["beg"])
        end_idx = next(i for i, r in enumerate(rows) if r is kv["end"])
        skip = {id(x) for k, x in kv.items()
                if x is not None and k != "adj"}
        skip |= {id(r) for r in kv["adj"]}
        for r in rows[beg_idx + 1:end_idx]:
            if id(r) in skip or r.get("kind") not in ("item", "total"):
                continue
            if "残高" in r["key"] and ("期首" in r["key"]
                                       or "期末" in r["key"]):
                # 期首残高が2行ある様式（連結財政状態計算書計上額と
                # 振戻後の期首残高）の2行目を調整行として二重に
                # 数えない
                continue
            if r[col] is None:
                continue
            parts2.append(-r[col] if "控除" in r["key"] else r[col])
            id2 = "beg+net(+adj)=end"
        s2 = sum(parts2)
        d2 = kv["end"][col] - s2
        tol2 = _tol(len(parts2), trunc)
        checks.append({"identity": id2, "col": col, "diff": d2,
                       "tolerance": tol2, "exact": d2 == 0,
                       "within": abs(d2) <= tol2})
    if not _fx_flip and kv["fx"] is not None \
            and any(c["within"] is False for c in checks):
        flipped, _ = cf_identity_checks(rows, trunc, _fx_flip=True)
        if flipped and all(c["within"] is not False for c in flipped) \
                and any(c["within"] for c in flipped):
            return flipped, missing
    return checks, missing


def _expand_grid(tbl):
    """colspan/rowspan を展開した物理グリッドを返す（_grid_rows 参照）。"""
    return _grid_rows(tbl.findall(".//tr"))


def _se_unit_candidates(text):
    out = []
    for m in re.finditer(r"金額\s*[（(](.+?)[）)]", text):
        out.append(m.group(1))
    for m in re.finditer(r"金額\s*[：:]\s*([^\s、）)]+)", text):
        out.append(m.group(1))
    for m in re.finditer(r"単位\s*[：:]?\s*([^\s）)]+)", text):
        out.append(m.group(1))
    m = re.search(r"[（(]([^（）()]+)[）)]\s*$", norm(text))
    if m:
        out.append(m.group(1))
    return out


def _se_unit_candidates_block(text):
    """ブロック周辺のテキストから単位候補を取る（明示パターンのみ）。"""
    out = []
    for m in re.finditer(r"金額\s*[（(](.+?)[）)]", text):
        out.append(m.group(1))
    for m in re.finditer(r"金額\s*[：:]\s*([^\s、）)]+)", text):
        out.append(m.group(1))
    for m in re.finditer(r"単位\s*[：:]?\s*([^\s）)]+)", text):
        out.append(m.group(1))
    return out


def _clean_component_label(text):
    """内訳列の見出しから単位表記を除いた表示名を返す。"""
    t = norm(text)
    # 末尾の注記マーカー（「資本合計（修正再表示）※」等）は列名ではない
    t = re.sub(r"[※＊*]\d*\s*$", "", t)
    t = re.sub(r"\s*[（(](?:金額[：:]?\s*)?[^（）()]*?[）)]\s*$", "", t)
    return t.strip()


def _se_data_start(grid, width):
    """列1以降に金額として読めるセルがある最初の行の添字。無ければ None。"""
    for ri, row in enumerate(grid):
        for j in range(1, width):
            t = row[j][0]
            if t.replace("　", " ").strip() in ("", "―", "—", "-", "–", "‐",
                                                "－", "−", "ー"):
                continue
            try:
                parse_amount(t)
                return ri
            except ValueError:
                continue
    return None


def _parse_se_table(tbl, block_unit_texts):
    """SE の1表を解析する。

    戻り値: {unit_mult, components, data_rows}
    components: [{key, label_ja, span}]（物理列の順。span はグループ見出しの
    (開始列, colspan) — グループ小計列の範囲判定用）
    data_rows: [{label, key, values: {col_index: int|None}}]
    col_index は components の添字ではなく物理列番号。
    """
    grid, width = _expand_grid(tbl)
    if width < 3 or not grid:
        raise TextblockFailure("layout", "SE の表の列数が不足している")
    data_start = _se_data_start(grid, width)
    if data_start is None or data_start == 0:
        raise TextblockFailure("layout", "SE のデータ行が特定できない")
    header = grid[:data_start]
    # 単位: ヘッダ内の表記を優先し、無ければブロック周辺の表記を使う
    cand = []
    for row in header:
        for (t, _, _) in row:
            cand.extend(_se_unit_candidates(t))
            m = re.fullmatch(r"[（(](.+?)[）)]", norm(t))
            if m and m.group(1) in UNITS:
                cand.append(m.group(1))
            if norm(t) in UNITS:
                cand.append(norm(t))
    cand = [c for c in cand if c in UNITS]
    if not cand:
        for t in block_unit_texts:
            c2 = [c for c in _se_unit_candidates_block(t) if c in UNITS]
            if c2:
                cand = c2
                break
    if not cand:
        raise TextblockFailure("layout", "SE の単位表記が見つからない")
    if len(set(cand)) != 1:
        raise TextblockFailure("layout", "SE の単位表記が複数ある")
    unit_mult = UNITS[cand[0]]
    # 単位行の検出: 金額列の位置に単位名そのものが並ぶヘッダ行がある
    # 様式（列方向に分割された表など）では、その行が金額列の範囲を
    # 決める。単位名や金額ヘッダだけのセルは列ラベルの出所にしない。
    def _is_unit_cell(t):
        # 単位名そのもの、または括弧で囲んだ単位名（(百万円) 等）
        nt = norm(t)
        if nt in UNITS:
            return True
        m = re.fullmatch(r"[（(](.+?)[）)]", nt)
        return bool(m and m.group(1) in UNITS)

    unit_row = None
    amount_cols = None
    for ri, row in enumerate(header):
        cols = {j for j in range(1, width) if _is_unit_cell(row[j][0])}
        if len(cols) >= 2:
            unit_row = ri
            amount_cols = cols
    # 表の末尾等の全幅注記行（ラベルセルが全列を覆う行）はデータ行
    # ではないため除外する
    data_grid = [row for row in grid[data_start:]
                 if not (row[0][1] >= width and norm(row[0][0]))]
    # 内訳列の同定: データ行に金額かダッシュがある列だけを内訳列と
    # し、全行空の区切り列は列として扱わない。単位行がある様式では
    # 単位名のある列に限る。
    data_cols = set()
    for row in data_grid:
        for j in range(1, width):
            t = row[j][0].replace("　", " ").strip()
            if not t:
                continue
            if t in ("―", "—", "-", "–", "‐", "－", "−", "ー"):
                data_cols.add(j)
                continue
            try:
                if parse_amount(t) is not None:
                    data_cols.add(j)
            except ValueError:
                pass
    if amount_cols is not None:
        data_cols &= amount_cols
    # 株式数列は金額列ではない。グループ見出しの覆い判定に数えると、
    # 「普通株式（株式数・金額）」の金額列のラベルがグループ見出し
    # として外れ、内訳列ラベルが特定できなくなる（米国基準SE）。
    def _is_share_count_col(j):
        for row in header:
            t = row[j][0]
            key = label_key(_clean_component_label(t))
            if "株式数" in key or "株式総数" in key \
                    or "千株" in norm(t) or "(株)" in norm(t) \
                    or "（株）" in norm(t):
                return True
        return False

    data_cols = {j for j in data_cols if not _is_share_count_col(j)}
    # 金額セルが colspan で2列にまたがる列は、由来セルが同じ物理列群
    # を1列に畳む（継続列は同じ値の重複であり内訳列ではない）
    data_cols = {j for j in data_cols if not (
        any(norm(row[j][0]) for row in data_grid)
        and all(row[j][2] < j for row in data_grid if norm(row[j][0])))}

    def covers_group(start, cs):
        # 複数の内訳列を覆うセルはグループ見出しであり、列ラベル
        # ではない（区切り列まで含む colspan のラベルセルは除く）
        return sum(1 for j in data_cols if start <= j < start + cs) >= 2

    # 内訳列のラベル: 表頭の最も深い行の値を正とし、グループ見出し
    # セルはラベル候補から外す
    labels = {}
    for j in sorted(data_cols):
        label = ""
        label_row = None
        for ri, row in enumerate(header):
            if ri == unit_row:
                continue
            if label_key(row[0][0]) in ("注記番号", "注記"):
                continue  # 注記番号行のセルは列ラベルではない
            t, cs, start = row[j]
            if not norm(t) or (cs >= 2 and covers_group(start, cs)):
                continue
            cleaned = _clean_component_label(t)
            if _is_unit_cell(t):
                continue  # 単位名そのものはラベルではない
            m = re.fullmatch(r"[（(](.+?)[）)]", norm(t))
            if m and ("株" in m.group(1) or m.group(1) in UNITS):
                continue  # (千株) 等の株式数単位はラベルではない
            if label_key(cleaned) in ("", "金額"):
                continue  # 金額ヘッダだけのセルはラベルではない
            label = t
            label_row = ri
        labels[j] = (label, label_row)
    labeled = [j for j in sorted(labels)
               if label_key(_clean_component_label(labels[j][0]))]
    components = {}
    for j in sorted(data_cols):
        label, label_row = labels[j]
        raw = norm(label)
        key = label_key(_clean_component_label(label))
        if key.startswith("注記"):
            continue  # 注記事項列・注記番号列は内訳列ではない
        if "(株)" in raw or "（株）" in raw or "千株" in raw \
                or "株式数" in key or "株式総数" in key:
            continue  # 株式数列は金額列ではない（オムロンの発行済株式数列）
        if not key or key.startswith("金額"):
            if labeled and j < labeled[0]:
                continue  # 先頭の注記番号列など、ラベルの無い列
            # 無ラベルで全値が空・ダッシュの列は区切り列である
            try:
                if all(parse_amount(row[j][0]) is None
                       for row in data_grid):
                    continue
            except ValueError:
                pass
            raise TextblockFailure(
                "layout", f"SE の内訳列ラベルが特定できない: {raw!r}")
        # ラベルが裸の「合計」「小計」「計」だけの列は、それが閉じる
        # グループ見出しで修飾して列を特定する（列方向に分割された
        # 表で、グループ小計と株主資本合計がともに「合計」とだけ
        # 印刷される様式への対応）。修飾しても重複する場合は、列
        # 方向分割の結合後に構成列の値検証で特定できる場合がある
        # ため、ここでは不合格にしない（_se_column_roles で確定する）。
        bare = key if key in ("合計", "小計", "計") else None
        # グループ見出し: ラベル行より上にある、複数の内訳列を覆う
        # ヘッダセルのうち最も深い行のもの（グループ小計列の構成列の
        # 判定用）。裸の合計列では、直上にある単独の見出しセル
        # （その他の資本の構成要素の下の「合計」等）もグループとする。
        group_key = None
        group_label = None
        if label_row is not None:
            for ri in range(label_row - 1, -1, -1):
                t, cs, start = header[ri][j]
                if not norm(t) or _is_unit_cell(t):
                    continue
                gk = label_key(_clean_component_label(t))
                if not gk or gk == key or gk == "金額" \
                        or gk.startswith("注記"):
                    continue
                if cs >= 2 and covers_group(start, cs):
                    group_key = gk
                    group_label = _clean_component_label(t)
                    break
                if bare and cs == 1 and gk not in ("合計", "小計", "計") \
                        and not gk.endswith("合計"):
                    group_key = gk
                    group_label = _clean_component_label(t)
                    break
        label_ja = _clean_component_label(label)
        if bare and group_key:
            key = group_key + key
            label_ja = group_label + label_ja
        elif bare and j == max(data_cols) and any(
                c.get("bare") for c in components.values()):
            # 裸の合計列が複数ある様式で、グループ見出しの無い最終列
            # の裸の合計は資本合計である
            key = label_ja = "資本合計"
        if not bare and any(c["key"] == key
                            for c in components.values()):
            # 括弧書きを落とすと重複する場合に限り、括弧書きを列キー
            # に残して区別する（利益剰余金と利益剰余金（IFRS移行時の
            # 累積換算差額）が並ぶ様式）
            def _paren_key(raw_label):
                t = re.sub(r"[※＊*]\d*\s*$", "", norm(raw_label))
                return label_key(t), t

            alt, alt_label = _paren_key(label)
            dup = next(c for c in components.values()
                       if c["key"] == key)
            dup_alt, dup_label = _paren_key(dup.get("raw_label", ""))
            if alt != key and all(c["key"] != alt
                                  for c in components.values()):
                key, label_ja = alt, alt_label
            elif dup_alt != dup["key"] and dup_alt != key:
                dup["key"], dup["label_ja"] = dup_alt, dup_label
            else:
                raise TextblockFailure(
                    "layout", f"SE の内訳列ラベルが重複する: {key!r}")
        components[j] = {"key": key, "label_ja": label_ja,
                         "span": None, "col": j, "group_key": group_key,
                         "group_label": group_label, "bare": bare,
                         "raw_label": label}
    if len(components) < 2:
        raise TextblockFailure("layout", "SE の内訳列が不足している")
    # グループ小計列の構成列: span が取れない場合は、同じグループ
    # 見出しを持つ leaf 列の集合で代える
    for j, comp in components.items():
        if comp["span"] is None and comp["key"].endswith(("合計", "計")) \
                and comp.get("group_key"):
            members = [jj for jj, c in components.items()
                       if jj != j and c.get("group_key") == comp["group_key"]
                       and not c["key"].endswith(("合計", "計"))]
            if members:
                # 単一構成列のグループ小計も構成列を確定する
                # （等値照合が課される）
                comp["members"] = members
    # データ行（項目名列は金額列より前の文字列列として同定する）
    label_col = _label_col(grid, data_start - 1,
                           [(j, 1) for j in sorted(components)])
    data_rows = []
    for row in data_grid:
        label = _row_label(row, label_col, min(components))
        if not label:
            continue
        values = {}
        for j, comp in components.items():
            t = row[j][0]
            try:
                values[j] = parse_amount(t)
            except ValueError:
                raise TextblockFailure(
                    "strict_grammar",
                    f"SE の金額セルが解釈不能: {label!r} 列 {comp['label_ja']!r}")
        data_rows.append({"label": label, "key": label_key(label),
                          "values": values})
    return {"unit_mult": unit_mult, "components": components,
            "data_rows": data_rows, "width": width}


def _is_se_subtotal_row(row):
    """区間小計行（所有者との取引額合計等）かどうか。残高行は含まない。
    小計行では内訳列の値が内部振替を除いた範囲で印刷され、合計列の
    値と範囲が異なる様式があるため、行方向の構成照合の対象から
    外し、列方向の小計照合で担保する。"""
    key = re.sub(r"（[^）]*）$", "", row["key"])
    return key.endswith(("合計", "小計", "計")) \
        and "残高" not in row["key"] and "現在" not in row["key"]


def _se_column_roles(parsed, trunc=False):
    """SE の列の役割を決定的に定める。

    grand: 最終列（key が「合計」で終わることが必須）
    nci: key に「非支配持分」を含む列（無い場合もある）
    equity: nci の直前、無ければ grand の直前の列（株主資本側の合計列）
    group_totals: それ以外の「合計」で終わる列（グループ小計）
    leaves: 上記のいずれでもない列
    """
    cols = sorted(parsed["components"])
    comps = parsed["components"]

    def total_like(j):
        return (comps[j]["key"].endswith(("合計", "総額"))
                or comps[j]["key"] in ("純資産", "資本"))

    nci = None
    for j in cols:
        if "非支配持分" in comps[j]["key"]:
            nci = j
    if total_like(cols[-1]):
        grand = cols[-1]
    elif total_like(cols[0]) and nci == cols[-1]:
        # 総合計列が先頭にあり、内訳列と非支配持分が続く様式
        grand = cols[0]
    else:
        raise TextblockFailure("layout", "SE の最終列が合計列ではない")
    if grand == cols[0] and len(cols) > 1 and not total_like(cols[-1]):
        equity = None  # 株主資本合計は内訳列の合計として導出する
    else:
        ref = nci if nci is not None else grand
        equity = cols[cols.index(ref) - 1] if cols.index(ref) >= 1 else None
    equity_candidate = equity
    if equity is not None and (
            "その他の資本の構成要素" in comps[equity]["key"]
            and comps[equity]["key"].endswith(("合計", "計"))):
        # 非支配持分の直前列がグループ小計であり、株主資本合計列が
        # 印刷されていない様式では、株主資本合計は導出する
        equity = None
        equity_candidate = None
    if equity is not None and not (
            comps[equity]["key"].endswith(("合計", "計"))
            or comps[equity]["key"] in ("株主資本", "当社株主資本", "資本")):
        # 株主資本合計列が印刷されず、内訳列と非支配持分・総合計だけの
        # 様式（グループ見出し「株主資本」の下に内訳が並ぶ）では、
        # 株主資本合計は内訳列の合計として導出する（equity=None）。
        # ただし親会社持分列に「合計」が付かない様式は下で値検証する。
        equity = None
    if equity is None and len(cols) < 3:
        raise TextblockFailure("layout", "SE の株主資本合計列が特定できない")
    group_totals = [j for j in cols
                    if j not in (grand, nci, equity)
                    and (comps[j]["key"].endswith("合計")
                         or (comps[j]["key"].endswith("計")
                             and comps[j].get("members")))]
    leaves = [j for j in cols if j not in (grand, nci, equity)
              and j not in group_totals]
    # 「合計」で終わらないグループ小計列（その他の包括利益累計額等）:
    # 列名が他の leaf 列のグループ見出しと一致し、全行で構成列の和と
    # 一致する場合だけグループ小計として扱う
    grouped_members = set()
    for g in group_totals:
        members = comps[g].get("members")
        if not members:
            # members が未確定でも、同じグループ見出しを持つ leaf 列は
            # そのグループ小計の構成列として扱う
            members = [j for j in leaves if j != g
                       and comps[g].get("group_key")
                       and comps[j].get("group_key")
                       == comps[g]["group_key"]]
        grouped_members |= set(members)
    for j in list(leaves):
        if j == equity_candidate or (
                j in grouped_members
                and not comps[j]["key"].endswith(
                    ("合計", "小計", "累計額", "計"))):
            # 既存グループ小計の構成列は、それ自体が小計列ではない。
            # ただし小計らしい名前の列（累計額等）は正当な入れ子
            # 小計の可能性があるため、推定対象から外さない
            continue
        base = comps[j]["key"][:-1] if comps[j]["key"].endswith("計") \
            else comps[j]["key"]
        members = [jj for jj in leaves if jj != j
                   and comps[jj].get("group_key")
                   in (comps[j]["key"], base)]
        def fits_members(ms):
            checked = 0
            for row in parsed["data_rows"]:
                if _is_se_subtotal_row(row):
                    continue
                if row["values"].get(j) is None:
                    continue
                if not any(row["values"].get(m) is not None for m in ms):
                    continue
                checked += 1
                total = sum(row["values"].get(m) or 0 for m in ms)
                if abs(row["values"][j] - total) > _tol(len(ms), trunc):
                    return False
            return checked > 0

        if len(members) < 2 or not fits_members(members):
            # グループ見出しで構成列が決まらない小計列（累積その他
            # の包括利益等）は、直前の連続した leaf 列のうち全行で
            # 一致する範囲がちょうど1つの場合だけそれを構成列とする
            before = [jj for jj in leaves if jj < j
                      and jj != equity_candidate]
            ranges = [before[i:] for i in range(len(before) - 1)]
            good = [ms for ms in ranges if fits_members(ms)]
            if len(good) == 1:
                members = good[0]
            elif len(members) < 2:
                continue
        if len(members) >= 2 and not fits_members(members):
            # 列方向分割でグループ見出しが付かない構成列が1つある様式:
            # グループ見出しの無い leaf を1つ加えて一致する集合が
            # ちょうど1つの場合だけそれを構成列とする
            extra = [members + [jj] for jj in leaves
                     if jj != j and jj not in members
                     and not comps[jj].get("group_key")
                     and fits_members(members + [jj])]
            members = extra[0] if len(extra) == 1 else None
        if members:
            comps[j]["members"] = members
            leaves.remove(j)
            group_totals.append(j)
    if equity is None and equity_candidate in leaves and (
            "帰属する持分" in comps[equity_candidate]["key"]
            or ("親会社" in comps[equity_candidate]["key"]
                and "持分" in comps[equity_candidate]["key"])):
        # 「親会社の所有者に帰属する持分」（合計なし）列は、全行で
        # 印刷階層の構成項（グループ小計を1項とし構成列を除く）の
        # 合計と一致する場合に限り株主資本合計とする
        cand = equity_candidate
        grouped = set()
        for g in group_totals:
            grouped |= set(comps[g].get("members") or [])
        members = [j for j in group_totals if comps[j].get("members")] \
            + [j for j in leaves if j != cand and j not in grouped]
        checked = 0
        fits_all = bool(members)
        for row in parsed["data_rows"]:
            if _is_se_subtotal_row(row):
                continue
            if row["values"].get(cand) is None and not any(
                    row["values"].get(j) is not None for j in members):
                continue
            checked += 1
            total = sum(row["values"].get(j) or 0 for j in members)
            if abs((row["values"].get(cand) or 0) - total) \
                    > _tol(len(members), trunc):
                fits_all = False
                break
        if fits_all and checked:
            equity = cand
            leaves.remove(cand)
    # グループ小計列の構成列の確定: 構造（グループ見出し）から決めた
    # 構成列で全行の検算が合わない場合は、同じグループ見出しを持つ
    # leaf 列の集合のうち、全行で値が一致するものがちょうど1つある
    # 場合だけそれを構成列とし、裸の合計ラベルの修飾もそのグループ
    # に直す（列方向分割で小計列のグループ見出しが別表にある様式）。
    # 一致する集合が無い・複数ある場合は構造のままにし、検算で
    # 不合格にする（推測で読まない）。
    def fits(g, members):
        checked = 0
        for row in parsed["data_rows"]:
            if _is_se_subtotal_row(row):
                continue
            if row["values"].get(g) is None:
                continue
            if not any(row["values"].get(j) is not None for j in leaves):
                continue
            checked += 1
            total = sum(row["values"].get(j) or 0 for j in members)
            if abs(row["values"][g] - total) > _tol(len(members), trunc):
                return False
        return checked > 0

    for g in group_totals:
        comp = comps[g]
        if comp.get("members") and fits(g, comp["members"]):
            continue
        cands = {}
        for j in leaves:
            if comps[j].get("group_key"):
                cands.setdefault(comps[j]["group_key"], []).append(j)
        good = [(gk, ms) for gk, ms in cands.items()
                if len(ms) >= 2 and fits(g, ms)]
        if len(good) == 1:
            gk, ms = good[0]
            comp["members"] = ms
            comp["group_key"] = gk
            if comp.get("bare"):
                comp["key"] = gk + comp["bare"]
                glabel = next((comps[j].get("group_label") for j in ms
                               if comps[j].get("group_label")), gk)
                comp["label_ja"] = glabel + comp["bare"]
            continue
        # グループ見出しと構成列がずれる様式（小計が新株予約権列等を
        # 含む）では、小計直前の連続した内訳列のうち全行で一致する
        # 範囲がちょうど1つの場合だけそれを構成列とする
        before = [j for j in leaves if j < g]
        ranges = [before[i:] for i in range(len(before) - 1)]
        good_ranges = [ms for ms in ranges if fits(g, ms)]
        if len(good_ranges) == 1:
            comp["members"] = good_ranges[0]
    keys = [comps[j]["key"] for j in cols]
    if len(set(keys)) != len(keys):
        dup = next(k for k in keys if keys.count(k) > 1)
        raise TextblockFailure(
            "layout", f"SE の内訳列ラベルが重複する: {dup!r}")
    return {"grand": grand, "nci": nci, "equity": equity,
            "group_totals": group_totals, "leaves": leaves}


def _se_verify_period(parsed, roles, period_rows, trunc=False):
    """SE の1期間分を検証する: 行方向の検算（列の突き合わせ）と、
    列方向のチェックポイント検算（期首 + 変動 = 期末）。

    戻り値: checks の dict（件数と失敗した検算のラベル一覧）
    """
    comps = parsed["components"]
    grand, nci, equity = roles["grand"], roles["nci"], roles["equity"]
    leaves, group_totals = roles["leaves"], roles["group_totals"]
    failures = []
    counts = {"row_checks": 0, "column_checks": 0, "row_exact": 0,
              "column_exact": 0, "max_abs_diff": 0}

    def val(row, j):
        v = row["values"].get(j)
        return v if v is not None else 0

    # --- 行方向: 合計列 = 構成列の合計 ---
    for row in period_rows:
        has_any = any(row["values"].get(j) is not None
                      for j in comps)
        if not has_any:
            continue  # 見出し行
        leaf_has = any(row["values"].get(j) is not None for j in leaves)
        # 印刷階層による構成項: 値のあるグループ小計列はその小計を
        # 1項とし、構成列は数えない。値の無いグループは構成列で数える。
        def composition_terms():
            terms = []
            grouped = set()
            for g in group_totals:
                if comps[g].get("members") \
                        and row["values"].get(g) is not None:
                    terms.append(g)
                    grouped |= set(comps[g]["members"])
            terms += [j for j in leaves if j not in grouped]
            return terms

        if leaf_has:
            # グループ小計列: 構成列の集合（members があればそれを、
            # 無ければヘッダの span 内の leaves）との突き合わせ。
            # 区間小計行は内訳列と合計列で範囲が異なる様式があるため
            # 行方向では照合せず、列方向の小計照合で担保する。
            for g in group_totals if not _is_se_subtotal_row(row) else []:
                if comps[g].get("members"):
                    members = comps[g]["members"]
                else:
                    span = comps[g]["span"]
                    if span is None:
                        failures.append(
                            f"row:{row['label']}:グループ小計列の範囲不明")
                        continue
                    start, cs = span
                    members = [j for j in leaves if start <= j < start + cs]
                s = sum(val(row, j) for j in members)
                k = len(members)
                counts["row_checks"] += 1
                _d = abs(val(row, g) - s)
                counts["row_exact"] += _d == 0
                counts["max_abs_diff"] = max(counts["max_abs_diff"], _d)
                if _d > _tol(k, trunc):
                    failures.append(f"row:{row['label']}:{comps[g]['label_ja']}")
            if equity is not None:
                # 株主資本合計列 = 印刷階層の構成項の合計
                terms = composition_terms()
                s = sum(val(row, j) for j in terms)
                counts["row_checks"] += 1
                _d = abs(val(row, equity) - s)
                counts["row_exact"] += _d == 0
                counts["max_abs_diff"] = max(counts["max_abs_diff"], _d)
                if _d > _tol(len(terms), trunc):
                    failures.append(f"row:{row['label']}:株主資本合計")
        # 総合計列 = 株主資本合計（無ければ印刷階層の構成項の合計）
        # + 非支配持分
        if equity is not None:
            s = val(row, equity)
            k_grand = 2
        else:
            terms = composition_terms()
            s = sum(val(row, j) for j in terms)
            k_grand = len(terms) + 1
        s += val(row, nci) if nci is not None else 0
        counts["row_checks"] += 1
        _d = abs(val(row, grand) - s)
        counts["row_exact"] += _d == 0
        counts["max_abs_diff"] = max(counts["max_abs_diff"], _d)
        if _d > _tol(k_grand, trunc):
            failures.append(f"row:{row['label']}:総合計")
    # --- 列方向: 期首 + 変動の積み上げ = 期末（チェックポイント方式） ---
    opening = period_rows[0]
    closing = period_rows[-1]
    changes = period_rows[1:-1]
    # 期首残高の直後に調整額と「期首残高（調整後）」が置かれる様式では、
    # 調整後残高を期首として扱い、調整区間自体も列方向に検算する
    for i in range(1, len(period_rows) - 1):
        key = period_rows[i]["key"]
        if i <= 4 and ("残高" in key or _dates_in(period_rows[i]["label"])) \
                and (any(m in key for m in (
                    "調整後", "修正再表示後", "修正後", "遡及適用後",
                    "反映した", "反映後"))
                    or ("残高" in key and any(
                        "累積" in r["key"] for r in period_rows[1:i]))) \
                and any(any(m in r["key"] for m in (
                        "会計方針", "累積", "調整", "遡及", "適用", "修正"))
                        for r in period_rows[1:i]):
            for j in sorted(comps):
                computed = val(period_rows[0], j) + sum(
                    val(r, j) for r in period_rows[1:i])
                counts["column_checks"] += 1
                _d = abs(val(period_rows[i], j) - computed)
                counts["column_exact"] += _d == 0
                counts["max_abs_diff"] = max(counts["max_abs_diff"], _d)
                if _d > _tol(i, trunc):
                    failures.append(
                        f"column:{comps[j]['label_ja']}:期首残高（調整後）")
            opening = period_rows[i]
            changes = period_rows[i + 1:-1]
            break
    for j in sorted(comps):
        # この列のスタック: 見出し行（全列とも値なし）はグループを開く。
        # 合計・小計・計で終わる行と、leaf 列に値が無く合計列側にだけ値が
        # ある行（暗黙の小計）は、グループの検算と畳み込みの対象にする。
        stack = [[0, 0]]  # [sum, count]
        groups = [None]
        prev_key = None  # この列で直前に値を持った行の key
        pending = [0, 0]  # 直前の小計行より後の明細の [合計, 件数]
        section_subtotals = []  # 区間小計の値（後続合計との照合用）
        last_total = None  # 直前の小計行の値（同額の別名小計の判定用）
        adj_base = None  # 期首の累積影響額（変動額合計に含まれない）
        details_since_total = 0

        def push_group(key):
            stack.append([0, 0])
            groups.append(key)

        def fold(v):
            stack.pop()
            groups.pop()
            if not stack:
                stack.append([0, 0])
                groups.append(None)
            stack[-1][0] += v
            stack[-1][1] += 1

        for row_idx, row in enumerate(changes):
            v = row["values"].get(j)
            row_has_any = any(row["values"].get(c) is not None for c in comps)
            if not row_has_any:
                push_group(row["key"])
                continue
            if v is None:
                continue
            if row_idx == 0 and ("累積" in row["key"]
                                 or "調整額" in row["key"]):
                # 期首の累積影響額・調整額は包括利益等の小計には
                # 含まれないため、スタックの基底として分ける
                stack = [[v, 1], [0, 0]]
                groups = ["adjustment", None]
                adj_base = v
                prev_key = row["key"]
                continue
            # 小計行ラベル末尾の符号注記（「当期包括損失合計（△）」）
            # は判定の前に除く
            _key = re.sub(r"（[^）]*）$", "", row["key"])
            is_total_label = (_key.endswith("合計")
                              or _key.endswith("小計")
                              or _key.endswith("計"))
            leaf_has = any(row["values"].get(c) is not None
                           for c in leaves)
            # leaf 列に値が無く株主資本合計列に値がある行は、その列の
            # 小計（例: 富士フイルムの「包括利益」行）として扱う
            implicit_subtotal = (equity is not None and not leaf_has
                                 and row["values"].get(equity) is not None)
            # 「合計」等で終わらない印刷小計行（IFRS の「当期包括利益」
            # 等）: 小計らしいラベルに限り、スタックのいずれかのレベル
            # 以上の合計と一致し、直前に値を持った行とラベルが異なる
            # 場合は小計として畳む。明細ラベルは値が偶然一致しても
            # 明細として扱う（振替・配当金等の誤判定防止）。
            fold_label = (
                (("包括利益" in row["key"] or "包括損失" in row["key"])
                 and "その他の包括利益" not in row["key"]
                 and "その他の包括損失" not in row["key"])
                or ("所有者" in row["key"] and any(
                    m in row["key"] for m in ("取引", "配分", "拠出")))
                or row["key"] in ("当期変動額", "持分変動額", "変動額",
                                  "当期増減額"))
            fold_match = False
            if fold_label and not is_total_label \
                    and not implicit_subtotal \
                    and row["key"] != prev_key:
                for m in range(len(stack) - 1, -1, -1):
                    ccnt = sum(c for _, c in stack[m:])
                    if ccnt < 1:
                        continue
                    csum = sum(x for x, _ in stack[m:])
                    if abs(v - csum) <= _tol(ccnt, trunc):
                        fold_match = True
                        break
            if is_total_label and details_since_total == 0 \
                    and last_total is not None \
                    and abs(v - last_total) <= _tol(1, trunc):
                # 明細を挟まない同額の小計行は直前小計の別名であり、
                # 二重に畳まない（所有者との取引額等合計等）
                counts["column_checks"] += 1
                counts["column_exact"] += v == last_total
                pending = [0, 0]
                prev_key = row["key"]
                continue
            if is_total_label or implicit_subtotal or fold_match:
                # 候補: 最内レベルから順に、各レベル以降の合計
                # （包括利益の小計のように、グループ+サブグループを
                # まとめて閉じる小計もあるため）
                counts["column_checks"] += 1
                matched_m = None
                matched_diff = None
                for m in range(len(stack) - 1, -1, -1):
                    csum = sum(x for x, _ in stack[m:])
                    ccnt = sum(c for _, c in stack[m:])
                    if abs(v - csum) <= _tol(ccnt, trunc):
                        matched_m = m
                        matched_diff = abs(v - csum)
                        break
                if matched_m is None and adj_base is not None:
                    # 当期変動額合計が期首の累積影響額を含まない様式
                    csum = sum(x for x, _ in stack) - adj_base
                    ccnt = sum(c for _, c in stack)
                    if abs(v - csum) <= _tol(ccnt, trunc):
                        matched_diff = abs(v - csum)
                        stack = [[adj_base + v, ccnt]]
                        groups = [None]
                        matched_m = -1
                if matched_m is None:
                    # 区間小計の解釈: 直前の小計行より後の明細だけの
                    # 合計（IFRS の「所有者との取引額等合計」のように、
                    # 変動行を区間に区切る小計）として合う場合は、
                    # その区間を印刷小計で置き換えて畳む
                    if pending[1] >= 1 \
                            and abs(v - pending[0]) <= _tol(pending[1], trunc):
                        matched_diff = abs(v - pending[0])
                        tsum = sum(x for x, _ in stack) - pending[0] + v
                        tcnt = sum(c for _, c in stack) - pending[1] + 1
                        stack = [[tsum, tcnt]]
                        groups = [None]
                        matched_m = -1
                matched_by_subtotals = False
                if matched_m is None and len(section_subtotals) >= 2:
                    # 所有者との取引合計が、所有者拠出合計と子会社持分
                    # 変動合計等の区間小計の和である様式
                    ssum = sum(section_subtotals) + pending[0]
                    scnt = len(section_subtotals) + pending[1]
                    if abs(v - ssum) <= _tol(scnt, trunc):
                        matched_diff = abs(v - ssum)
                        matched_m = -1
                        matched_by_subtotals = True
                        section_subtotals = []
                if matched_diff is not None:
                    counts["column_exact"] += matched_diff == 0
                    counts["max_abs_diff"] = max(
                        counts["max_abs_diff"], matched_diff)
                if matched_m is None and "その他の包括利益" in row["key"] \
                        and row["key"].endswith("合計"):
                    # その他の包括利益合計行が列方向では明細そのもので
                    # ある様式（構成要素は列方向に展開され明細行が無い）
                    # では明細として扱う。当期包括利益小計と期末残高で
                    # 検算されるため検証は緩まない。
                    counts["column_checks"] -= 1
                    stack[-1][0] += v
                    stack[-1][1] += 1
                    pending[0] += v
                    pending[1] += 1
                    details_since_total += 1
                    prev_key = row["key"]
                    continue
                if matched_m is None:
                    failures.append(
                        f"column:{comps[j]['label_ja']}:{row['label']}")
                    fold(v)
                elif matched_m >= 0:
                    ccnt = sum(c for _, c in stack[matched_m:])
                    if matched_m == 1 and groups[0] == "adjustment":
                        stack = [[stack[0][0] + v, stack[0][1] + ccnt]]
                        groups = [None]
                    else:
                        stack = stack[:matched_m] + [[v, ccnt]]
                        groups = groups[:matched_m] + [None]
                if matched_m is not None and not matched_by_subtotals \
                        and row["key"].endswith("合計") and any(
                            m in row["key"] for m in
                            ("所有者", "拠出", "分配", "子会社")):
                    # 区間小計は蓄積し、後続の合計が区間小計の和として
                    # 照合できるようにする
                    section_subtotals.append(v)
                pending = [0, 0]
                last_total = v
                details_since_total = 0
            else:
                stack[-1][0] += v
                stack[-1][1] += 1
                pending[0] += v
                pending[1] += 1
                details_since_total += 1
            prev_key = row["key"]
        total = sum(s for s, _ in stack)
        k = sum(c for _, c in stack) + 1  # 期首の表示も構成件数に数える
        counts["column_checks"] += 1
        computed = val(opening, j) + total
        _d = abs(val(closing, j) - computed)
        counts["column_exact"] += _d == 0
        counts["max_abs_diff"] = max(counts["max_abs_diff"], _d)
        if _d > _tol(k, trunc):
            failures.append(f"column:{comps[j]['label_ja']}:期末残高")
    return {"failures": failures, "counts": counts}


def _parse_se_standard(el, block_unit_texts, trunc=False,
                       split_stacked=False):
    """SE のテキストブロックを解析し、期間分割と検証までを行う。

    期間の分割は決定的に行う:
    - 表が2つある場合は各表が1期間（前期・当期の順）。
    - 表が1つの場合は、日付または「現在」「残高」を含み総合計列に値が
      ある行を境界とし、境界がちょうど3つ（期首・中間・期末）ある場合に
      2期間へ分ける（境界行は両期間で共有する）。
    戻り値: {unit_mult, periods: [{components, rows}], roles}
    （periods は前期・当期の時系列順）
    """
    tables = el.findall(".//table")
    # 内側の表を包む外側の表は容器であり、内側の表と二重に数えない
    tables = [t for t in tables if not t.findall(".//table")]
    # 単位表記だけが置かれた小さな表（列数3未満）は SE の表ではない
    tables = [t for t in tables
              if max((len(_cells(tr)) for tr in t.findall(".//tr")),
                     default=0) >= 3]
    if not tables:
        raise TextblockFailure("layout", "テキストブロック内に table が無い")
    import copy as _copy

    def combined(trs):
        tbl = etree.Element("table")
        for tr in trs:
            tbl.append(_copy.deepcopy(tr))
        return tbl

    if split_stacked:
        # 列分割した2表が単一 table 要素に縦積みされた様式: 空白行
        # に続いて注記列を持つヘッダ行が再出現する箇所で分割し、
        # 既存の列分割結合へ渡す
        expanded = []
        for tbl in tables:
            trs = tbl.findall(".//tr")
            texts = [[norm(_cell_text(c)) for c in _cells(tr)]
                     for tr in trs]
            start = 0
            for i, row in enumerate(texts):
                if i <= start or any(row):
                    continue
                j = next((k for k in range(i + 1, len(texts))
                          if any(texts[k])), None)
                # 空白行の後にグループ見出し行を挟んで注記列を持つ
                # ヘッダ行が再出現する様式もある
                hdr = j is not None and any(
                    any(t in ("注記", "注記番号") for t in texts[k])
                    and sum(1 for t in texts[k] if t) >= 3
                    for k in range(j, min(j + 3, len(texts))))
                if hdr:
                    expanded.append(combined(trs[start:i]))
                    start = j
            expanded.append(combined(trs[start:]) if start else tbl)
        tables = expanded

    parsed_tables = []
    parsed_elems = []
    pending = None  # (width, trs) ヘッダだけの表
    for tbl in tables:
        grid, width = _expand_grid(tbl)
        if _se_data_start(grid, width) is None:
            # ヘッダだけの表は次の表へ前置して結合する
            trs = tbl.findall(".//tr")
            pending = (width, (pending[1] if pending else []) + trs)
            continue
        elem = tbl
        if pending is not None:
            if pending[0] == width:
                elem = combined(pending[1] + tbl.findall(".//tr"))
            pending = None
        try:
            parsed = _parse_se_table(elem, block_unit_texts)
        except TextblockFailure as e:
            # 第2期間の表にヘッダが無い様式では、幅と列位置が一致
            # する場合に限り前の表のヘッダを再利用する
            if e.code != "layout" or not parsed_elems:
                raise
            prev = parsed_elems[-1]
            pgrid, pwidth = _expand_grid(prev)
            pds = _se_data_start(pgrid, pwidth)
            if pwidth != width or pds is None:
                raise
            elem = combined(prev.findall(".//tr")[:pds]
                            + tbl.findall(".//tr"))
            parsed = _parse_se_table(elem, block_unit_texts)
        parsed_tables.append(parsed)
        parsed_elems.append(elem)
    if pending is not None or not parsed_tables:
        raise TextblockFailure("layout", "SE のデータ行が特定できない")
    unit_mult = parsed_tables[0]["unit_mult"]
    for p in parsed_tables[1:]:
        if p["unit_mult"] != unit_mult:
            raise TextblockFailure("layout", "SE の表間で単位が異なる")
    if len(parsed_tables) == 1:
        return _se_from_single_table(parsed_tables[0], trunc)
    # 列方向に分割された表は結合して単一表として期間分割する
    merged = _try_merge_column_split(parsed_tables)
    if merged is not None:
        return _se_from_single_table(merged, trunc)
    # 期間方向の分割: 表の組（各組は列方向分割の結合または単一表）
    # 2組への分割がちょうど1通り決まる場合だけを受ける。表順が
    # 期間ごとに分かれる様式（前期左、当期左、前期右、当期右）も
    # 行ラベル系列の一致で組分けできる。
    def merge_group(group):
        return group[0] if len(group) == 1 \
            else _try_merge_column_split(group)

    n = len(parsed_tables)
    # まず連続分割（通常の表順）を試し、決まらない場合に限り
    # 非連続の組分け（表順が期間ごとに分かれる様式）を試す
    contiguous = [(tuple(range(k)), tuple(range(k, n)))
                  for k in range(1, n)]
    groups = [contiguous]
    if n <= 6:
        from itertools import combinations
        groups.append([
            ((0,) + rest,
             tuple(i for i in range(n) if i not in (0,) + rest))
            for r in range(n)
            for rest in combinations(range(1, n), r)
            if len(rest) + 1 < n])
    splits = []
    for candidates in groups:
        splits = []
        for group_a, group_b in candidates:
            a = merge_group([parsed_tables[i] for i in group_a])
            b = merge_group([parsed_tables[i] for i in group_b])
            if a is not None and b is not None:
                splits.append((a, b))
        if splits:
            break
    if len(splits) != 1:
        raise TextblockFailure(
            "layout",
            f"SE の表の数が想定外: {len(parsed_tables)}")
    pair = list(splits[0])

    def first_date(p):
        for r in p["data_rows"]:
            ds = _dates_in(r["label"])
            if ds:
                return ds[-1]
        return None

    # 期間の順序は位置ではなく期首残高行等の日付で決める
    d0, d1 = first_date(pair[0]), first_date(pair[1])
    if d0 and d1 and d0 > d1:
        pair.reverse()
    periods = []
    for p in pair:
        if len(p["data_rows"]) < 2:
            raise TextblockFailure("layout", "SE の期間行が不足している")
        periods.append({"components": p["components"],
                        "rows": p["data_rows"], "parsed": p})
    return {"unit_mult": unit_mult, "periods": periods,
            "roles": [_se_column_roles(p, trunc) for p in pair]}


def _se_from_single_table(p, trunc=False):
    """SE の単一表（両期間を行の区間として含む表。列方向に分割された
    表を結合したものを含む）を期間分割する。

    日付または「現在」「残高」を含み総合計列に値がある行を境界とし、
    境界がちょうど3つ（期首・中間・期末）ある場合に2期間へ分ける
    （境界行は両期間で共有する）。日付差が1日以内の先行区間（期首
    残高の調整の前置き）は期間ではなく lead_in として分ける。
    """
    unit_mult = p["unit_mult"]
    roles = _se_column_roles(p, trunc)
    grand = roles["grand"]
    bounds = []
    for i, row in enumerate(p["data_rows"]):
        # 境界行: 「現在」「残高」を含む行、または日付だけの行
        # （「2014年1月1日」等）で、総合計列に値があるもの
        date_only = _dates_in(row["label"]) and re.fullmatch(
            r"[\d年月日時点現在残高期首末修正後（）() ]+", norm(row["label"]))
        dated_boundary = _dates_in(row["label"]) and any(
            m in row["key"] for m in
            ("期首", "期末", "年度末", "年度首", "現在", "残高"))
        if ("現在" in row["key"] or "残高" in row["key"] or date_only
                or dated_boundary) \
                and row["values"].get(grand) is not None:
            bounds.append(i)
    if len(bounds) == 2:
        # 単一期間（期首・期末のみ）の様式: 前期は期首残高行だけの
        # 期間として扱い、当期の検算とアンカーで担保する
        a, b = bounds
        periods = [
            {"components": p["components"],
             "rows": p["data_rows"][a:a + 1], "parsed": p},
            {"components": p["components"],
             "rows": p["data_rows"][a:b + 1], "parsed": p}]
        return {"unit_mult": unit_mult, "periods": periods,
                "roles": [roles, roles], "lead_in": None,
                "adjustment": False}
    if len(bounds) < 3:
        raise TextblockFailure(
            "layout",
            f"SE 単一表の期間境界が特定できない: {len(bounds)}")
    segs = [(bounds[i], bounds[i + 1])
            for i in range(len(bounds) - 1)]

    def seg_dates(seg):
        d0 = _dates_in(p["data_rows"][seg[0]]["label"])
        d1 = _dates_in(p["data_rows"][seg[1]]["label"])
        return (d0[-1] if d0 else None, d1[-1] if d1 else None)

    lead_in = None
    adjustment = False
    while len(segs) > 2:
        # 変動行が無く日付差が1日以内の区間は、前期末残高と当期首
        # 残高が別行に印刷された境界の重複であり、期間ではない
        dropped = False
        for i, (a, b) in enumerate(segs):
            d0, d1 = seg_dates((a, b))
            if d0 and d1 and abs((date.fromisoformat(d1)
                                  - date.fromisoformat(d0)).days) <= 1 \
                    and not any(v is not None
                                for r in p["data_rows"][a + 1:b]
                                for v in r["values"].values()):
                segs.pop(i)
                dropped = True
                break
        if dropped:
            continue
        d0, d1 = seg_dates(segs[0])
        if d0 and d1 and (date.fromisoformat(d1)
                          - date.fromisoformat(d0)).days <= 1:
            a, b = segs.pop(0)
            lead_in = {"components": p["components"],
                       "rows": p["data_rows"][a:b + 1], "parsed": p}
            continue
        if len(segs) == 3:
            # 先行区間が累積影響額だけからなる調整区間の場合
            a, b = segs[0]
            change_rows = p["data_rows"][a + 1:b]
            if change_rows and all(
                    any(m in r["key"] for m in
                        ("累積", "適用", "組替", "調整額", "会計方針",
                         "修正再表示", "遡及")) for r in change_rows) \
                    and any(m in p["data_rows"][b]["key"] for m in
                            ("期首", "修正再表示後", "修正後", "調整後",
                             "反映")):
                lead_in = {"components": p["components"],
                           "rows": p["data_rows"][a:b + 1], "parsed": p}
                segs = segs[1:]
                continue
            # 中間区間が会計基準変更等の累積影響額だけからなる調整区間
            # （前期末残高 → 累積影響額 → 当期首残高）の場合は、期間
            # ではなく調整として分け、検算対象にする
            a, b = segs[1]
            change_rows = p["data_rows"][a + 1:b]
            end_key = p["data_rows"][b]["key"]
            md0, md1 = seg_dates(segs[1])
            date_ok = (md0 and md1 and (date.fromisoformat(md1)
                                        - date.fromisoformat(md0)).days
                       <= 1)
            if change_rows and all(
                    any(m in r["key"] for m in
                        ("累積", "適用", "組替", "調整額", "会計方針",
                         "修正再表示", "遡及")) for r in change_rows) \
                    and (any(m in end_key for m in
                             ("期首", "修正再表示後", "修正後", "調整後",
                              "反映")) or date_ok):
                lead_in = {"components": p["components"],
                           "rows": p["data_rows"][a:b + 1], "parsed": p}
                adjustment = True
                segs = [segs[0], segs[2]]
                continue
        break
    if len(segs) != 2:
        raise TextblockFailure(
            "layout",
            f"SE 単一表の期間が2つに特定できない: 区間 {len(segs)}")
    periods = [{"components": p["components"],
                "rows": p["data_rows"][a:b + 1], "parsed": p}
               for (a, b) in segs]
    return {"unit_mult": unit_mult, "periods": periods,
            "roles": [roles, roles], "lead_in": lead_in,
            "adjustment": adjustment}


def _try_merge_column_split(tables):
    """列方向に分割された2表を1表へ結合できる場合に結合した表を返し、
    できなければ None を返す。

    結合の条件（決定的）: 内訳列の key が互いに素で、データ行の
    ラベル列（key の列）が対応付けられること。対応付けはラベル列の
    系列照合で行い、片方の表にだけある行は、その行の値が全て空
    （ダッシュ等）の場合だけ許す。期間方向に分割された表は内訳列が
    重なるため、この条件には当たらない。グループ小計列の構成列
    （members）は表をまたいで再導出する。
    """
    if len(tables) < 2:
        return None
    if len(tables) > 2:
        merged = _try_merge_column_split(tables[:2])
        if merged is None:
            return None
        return _try_merge_column_split([merged] + tables[2:])
    keys = [[r["key"] for r in t["data_rows"]] for t in tables]
    if not keys[0] or not keys[1] or keys[0][0] != keys[1][0] \
            or keys[0][-1] != keys[1][-1]:
        return None
    opcodes = difflib.SequenceMatcher(None, keys[0], keys[1]).get_opcodes()
    aligned = []  # (表0の行index or None, 表1の行index or None)
    for tag, i1, i2, j1, j2 in opcodes:
        if tag == "equal":
            aligned.extend(zip(range(i1, i2), range(j1, j2)))
            continue
        rows = [(0, i) for i in range(i1, i2)] \
            + [(1, j) for j in range(j1, j2)]
        if any(v is not None
               for t, idx in rows
               for v in tables[t]["data_rows"][idx]["values"].values()):
            aligned = None
            break
        aligned.extend((i, None) for i in range(i1, i2))
        aligned.extend((None, j) for j in range(j1, j2))
    if aligned is None:
        # 行数が同じで先頭・末尾ラベルが一致し、大半のラベルが一致
        # する場合は、源泉側の表記ゆれとして位置対応で結合する。
        # 結合後の算術検算で担保する。
        if len(keys[0]) != len(keys[1]) or sum(
                a == b for a, b in zip(keys[0], keys[1])) \
                <= len(keys[0]) // 2:
            return None
        aligned = list(zip(range(len(keys[0])), range(len(keys[1]))))
    seen = set()
    for t in tables:
        # 裸の合計列は修飾が重複しうるため互いに素の判定から外し、
        # 結合後の構成列検証（_se_column_roles）で確定する
        ks = {c["key"] for c in t["components"].values()
              if not c.get("bare")}
        if seen & ks:
            return None
        seen |= ks
    components = {}
    remap = []
    nxt = 1
    for t in tables:
        m = {}
        for j in sorted(t["components"]):
            c = t["components"][j]
            components[nxt] = {"key": c["key"], "label_ja": c["label_ja"],
                               "span": None, "col": nxt,
                               "group_key": c.get("group_key"),
                               "group_label": c.get("group_label"),
                               "bare": c.get("bare")}
            m[j] = nxt
            nxt += 1
        remap.append(m)
    for j, comp in components.items():
        if comp["key"].endswith("合計") and comp.get("group_key"):
            members = [jj for jj, c in components.items()
                       if jj != j
                       and c.get("group_key") == comp["group_key"]
                       and not c["key"].endswith("合計")]
            if members:
                comp["members"] = members
    data_rows = []
    for i, j in aligned:
        values = {}
        label = key = None
        for m, t, idx in zip(remap, tables, (i, j)):
            if idx is None:
                continue
            r = t["data_rows"][idx]
            label, key = r["label"], r["key"]
            for jj, v in r["values"].items():
                values[m[jj]] = v
        data_rows.append({"label": label, "key": key, "values": values})
    return {"unit_mult": tables[0]["unit_mult"],
            "components": components,
            "data_rows": data_rows, "width": nxt}


def parse_se(el, block_unit_texts, trunc=False):
    """SE のテキストブロックを解析する。

    標準様式を先に試し、レイアウトが特定できない場合にだけ転置様式
    （構成要素ごとのセクション×年度列）の解析を試す。転置様式も
    決定的な構造条件を満たさなければ、標準様式の失敗をそのまま返す。
    """
    try:
        return _parse_se_standard(el, block_unit_texts, trunc)
    except TextblockFailure as e:
        if e.code == "strict_grammar":
            try:
                return _parse_se_standard(el, block_unit_texts, trunc,
                                          split_stacked=True)
            except TextblockFailure:
                raise e
        if e.code != "layout":
            raise
        try:
            return _parse_se_transposed(el, block_unit_texts, trunc)
        except TextblockFailure:
            raise e


def _parse_transposed_sections(body):
    """転置様式SEの本文を行列からセクション構造へ分解する。

    body: [(label, prior_text, current_text), ...]（全表分を連結したもの）
    セクションの判定規則（決定的）:
    - 金額セルが両列とも空の行は見出し行とする。データ行を持たない
      未閉セクションの直後の見出しはその子セクション、データ行を持つ
      未閉セクションの途中の見出しはそのセクション内の小見出しとする。
    - 期首残高行・期末残高行はラベルで判定し、期末残高行が最も内側の
      未閉セクションを閉じる。
    - leaf セクションは期末残高行をちょうど1つ持たなければならない。
    金額セルは厳格文法で読み、読めなければ不合格とする。
    """
    sections = []
    stack = []

    def new_section(label):
        return {"label": label, "key": label_key(label), "opening": None,
                "opening_label": None, "closing": None,
                "closing_label": None, "rows": [], "children": []}

    for label, t1, t2 in body:
        if not label:
            continue
        key = label_key(label)
        if t1.strip() == "" and t2.strip() == "":
            top = stack[-1] if stack else None
            if top is not None and top["closing"] is None \
                    and (top["rows"] or top["opening"] is not None) \
                    and not top["children"]:
                # データ行を持つ未閉セクション内の小見出し
                top["rows"].append({"label": label, "key": key,
                                    "kind": "header",
                                    "values": (None, None)})
                continue
            sec = new_section(label)
            if top is not None and top["closing"] is None \
                    and not top["rows"] and top["opening"] is None:
                # 未閉セクションの直後の見出しはその子セクション
                # （グループ見出しの直後の小見出し、またはグループの
                # 残りの子セクション）
                top["children"].append(sec)
            elif top is None:
                sections.append(sec)
            else:
                raise TextblockFailure(
                    "layout", "転置様式SE: セクションが閉じていない")
            stack.append(sec)
            continue
        try:
            v1 = parse_amount(t1)
            v2 = parse_amount(t2)
        except ValueError:
            raise TextblockFailure(
                "strict_grammar",
                f"転置様式SEの金額セルが解釈不能: {label!r}")
        if not stack:
            if key.endswith("合計") or "帰属する持分" in key:
                # 合計セクションが1行（期末値だけ）で印刷される様式
                sec = new_section(label)
                sec["closing"] = (v1, v2)
                sec["closing_label"] = label
                sections.append(sec)
                if key in ("資本合計", "純資産合計", "資本の部合計",
                           "負債及び純資産合計"):
                    break  # 総合計の後の表は補足（包括利益の帰属等）
                continue
            raise TextblockFailure(
                "layout", "転置様式SE: セクション外のデータ行")
        top = stack[-1]
        if key.endswith("合計") and top["children"] \
                and top["opening"] is None and top["closing"] is None:
            # グループ見出しの下の子セクションを閉じる合計行
            top["label"] = label
            top["key"] = key
            top["closing"] = (v1, v2)
            top["closing_label"] = label
            stack.pop()
            if key in ("資本合計", "純資産合計", "資本の部合計",
                       "負債及び純資産合計"):
                break  # 総合計の後の補足セクションは読まない
            continue
        if key in ("期首残高", "当期首残高"):
            if top["opening"] is not None or top["rows"] or top["children"]:
                raise TextblockFailure(
                    "layout", "転置様式SE: 期首残高行の位置が不正")
            top["opening"] = (v1, v2)
            top["opening_label"] = label
        elif key in ("期末残高", "当期末残高"):
            if top["closing"] is not None:
                raise TextblockFailure(
                    "layout", "転置様式SE: 期末残高行が重複する")
            top["closing"] = (v1, v2)
            top["closing_label"] = label
            stack.pop()
        else:
            top["rows"].append({"label": label, "key": key,
                                "kind": "change", "values": (v1, v2)})

    def check_tree(sec):
        if not sec["children"] and sec["closing"] is None:
            raise TextblockFailure(
                "layout",
                f"転置様式SE: セクション {sec['label']!r} に期末残高が無い")
        for ch in sec["children"]:
            check_tree(ch)

    for sec in sections:
        check_tree(sec)
    if len(sections) < 3 and not (
            len(sections) == 1 and len(sections[0]["children"]) >= 2):
        raise TextblockFailure(
            "layout", "転置様式SE: セクションが不足している")
    return sections


def _parse_se_transposed(el, block_unit_texts, trunc=False):
    """転置様式の SE（構成要素ごとのセクション×年度列）を解析する。

    決定的な構造条件を満たす場合だけを対象とする:
    - 全表がラベル列+金額2列（注記番号列があってもよい）で、金額
      ヘッダ行と期間ラベル（日付）を持ち、表間で単位と期間列が
      一致する。金額ヘッダが無い場合は期間ラベル行の2列を金額列と
      し、単位はブロック内の単位表記から取る。
    - 本文が _parse_transposed_sections の規則でセクション列に分解
      できる。
    - 最後のトップレベルセクションが総合計（key が「合計」で終わる）、
      非支配持分セクションの直前（無ければ総合計の直前）が株主資本
      合計セクションである。
    戻り値は標準形と同じ形に "transposed" を加えたもの。合計系
    セクションの期首・変動は印刷値が無いため構成要素の合計として
    導出し、各セルに _prov（構成する印刷値の個数）と _printed
    （直接印刷された値か）を持たせる。
    """
    tables = [t for t in el.findall(".//table")
              if not t.findall(".//table")]
    if not tables:
        raise TextblockFailure("layout", "テキストブロック内に table が無い")
    unit_mult = None
    col_ends = None
    body = []
    for tbl in tables:
        grid, width = _expand_grid(tbl)
        if width < 3 or not grid:
            continue  # 単位だけの小表は本表候補から除外する
        if _se_data_start(grid, width) is None:
            continue  # 単位だけの表など、データ行の無い表は除外する
        hidx = None
        amount_cols = None
        date_row = None
        for ri, row in enumerate(grid[:4]):
            cols = [(j, _amount_header_unit(row[j][0]))
                    for j in range(1, width)
                    if _amount_header_unit(row[j][0]) is not None]
            if len(cols) == 2:
                hidx = ri
                amount_cols = cols
                break
            dcols = [j for j in range(1, width) if _dates_in(row[j][0])]
            if len(dcols) == 2 and date_row is None:
                date_row = (ri, dcols)
        if hidx is None and date_row is not None:
            # 金額ヘッダが無く期間ラベル行だけの様式: 単位は表内・
            # ブロック内の単位表記から取る
            ri, dcols = date_row
            cand = [c for row in grid[:ri + 1] for (t, _, _) in row
                    for c in _se_unit_candidates(t) if c in UNITS]
            if not cand:
                hint = _block_unit_hint(tables, el)
                cand = [hint] if hint else [c for t in block_unit_texts
                        for c in _se_unit_candidates_block(t)
                        if c in UNITS]
            if len(set(cand)) != 1:
                raise TextblockFailure(
                    "layout", "転置様式SE: 単位が特定できない")
            hidx = ri
            amount_cols = [(j, cand[0]) for j in dcols]
            date_row = (ri, dcols)
        if hidx is None:
            raise TextblockFailure(
                "layout", "転置様式SE: 金額ヘッダが特定できない")
        units = [u for _, u in amount_cols]
        if units[0] != units[1] or units[0] not in UNITS:
            raise TextblockFailure("layout", "転置様式SE: 単位が特定できない")
        if unit_mult is None:
            unit_mult = UNITS[units[0]]
        elif unit_mult != UNITS[units[0]]:
            raise TextblockFailure(
                "layout", "転置様式SE: 表間で単位が異なる")
        if date_row is not None and date_row[0] == hidx:
            above = grid[hidx]
        elif hidx == 0:
            raise TextblockFailure(
                "layout", "転置様式SE: 期間ラベル行が無い")
        else:
            above = grid[hidx - 1]
        ends = []
        for j, _u in amount_cols:
            ds = _dates_in(above[j][0])
            if not ds:
                raise TextblockFailure(
                    "layout", "転置様式SE: 期間ラベルに日付が無い")
            ends.append(ds[-1])
        if col_ends is None:
            col_ends = ends
        elif col_ends != ends:
            raise TextblockFailure(
                "layout", "転置様式SE: 表間で期間列が異なる")
        positions = [j for j, _u in amount_cols]
        for row in grid[hidx + 1:]:
            body.append((norm(row[0][0]), row[positions[0]][0],
                         row[positions[1]][0]))
    sections = _parse_transposed_sections(body)
    # セクション内の「その他の資本の構成要素」行が後続行の和と
    # 一致する場合は小計行として印を付ける（二重計上防止）
    def mark_subtotals(sec):
        rows = sec["rows"]
        for idx, r in enumerate(rows):
            if r["kind"] != "change" or not r["key"].endswith("構成要素"):
                continue
            for k in range(2, len(rows) - idx):
                details = rows[idx + 1:idx + 1 + k]
                if any(d["kind"] != "change" for d in details):
                    break
                if all(r["values"][c] is None or abs(
                        r["values"][c] - sum(d["values"][c] or 0
                                             for d in details))
                        <= _tol(k, trunc) for c in range(2)) and any(
                        r["values"][c] is not None for c in range(2)):
                    r["kind"] = "subtotal"
                    r["subtotal_of"] = [d["key"] for d in details]
                    break
        for ch in sec["children"]:
            mark_subtotals(ch)

    for sec in sections:
        mark_subtotals(sec)
    tops = sections
    # 「資本」等の容器セクション1つに全構成要素が入る様式では、
    # 容器を総合計とし、その子セクションをトップレベルとして扱う
    container = len(tops) == 1 and bool(tops[0]["children"]) \
        and tops[0]["key"].endswith("合計")
    if container:
        tops = tops[0]["children"] + tops
    grand_sec = tops[-1]
    if not grand_sec["key"].endswith("合計"):
        raise TextblockFailure(
            "layout", "転置様式SE: 最終セクションが合計でない")
    nci_sec = None
    for s in tops:
        if "非支配持分" in s["key"]:
            nci_sec = s
    ref = nci_sec if nci_sec is not None else grand_sec
    ri = next(i for i, s in enumerate(tops) if s is ref)
    if ri < 1 or not (tops[ri - 1]["key"].endswith("合計")
                      or "帰属する持分" in tops[ri - 1]["key"]):
        raise TextblockFailure(
            "layout", "転置様式SE: 株主資本合計セクションが特定できない")
    equity_sec = tops[ri - 1]
    flat = []
    for s in tops:
        flat.append((s, 1))
        if s is not grand_sec:
            for ch in s["children"]:
                flat.append((ch, 2))
    if container:
        member_secs = [s for s, _ in flat if not s["children"]
                       and s is not grand_sec and s is not equity_sec
                       and s is not nci_sec]
    else:
        member_secs = equity_sec["children"] or [s for s in tops
                       if s is not grand_sec and s is not equity_sec
                       and s is not nci_sec]
    components = {}
    comp_of = {}
    for i, (s, _d) in enumerate(flat, start=1):
        components[i] = {"key": s["key"], "label_ja": s["label"],
                         "span": None, "col": i, "group_key": None}
        comp_of[id(s)] = i
    roles = {
        "grand": comp_of[id(grand_sec)],
        "nci": comp_of[id(nci_sec)] if nci_sec is not None else None,
        "equity": comp_of[id(equity_sec)],
        "group_totals": [comp_of[id(s)] for s in tops
                         if s["children"] and s is not grand_sec],
        "leaves": [comp_of[id(s)] for s, _ in flat
                   if not s["children"] and s is not grand_sec
                   and s is not equity_sec and s is not nci_sec],
        "children_of": {comp_of[id(s)]: [comp_of[id(ch)]
                                         for ch in s["children"]]
                        for s in tops
                        if s["children"] and s is not grand_sec
                        and s is not equity_sec},
        "members_of_equity": [comp_of[id(s)] for s in member_secs],
    }
    opening_label = None
    closing_label = None
    change_rows = []
    seen_keys = set()
    for s, _d in flat:
        if s["opening_label"] is not None and opening_label is None:
            opening_label = s["opening_label"]
        if s["closing_label"] is not None and closing_label is None:
            closing_label = s["closing_label"]
        for r in s["rows"]:
            if r["key"] not in seen_keys:
                seen_keys.add(r["key"])
                change_rows.append((r["label"], r["key"], r["kind"],
                                    r.get("subtotal_of")))
    if opening_label is None or closing_label is None:
        raise TextblockFailure(
            "layout", "転置様式SE: 期首・期末残高行が特定できない")

    def printed_cell(tup, c):
        if tup is None:
            return (None, 0, False)
        v = tup[c]
        return (v, 1 if v is not None else 0, True)

    def combine(cells):
        present = [(v, p) for (v, p, _pr) in cells if v is not None]
        if not present:
            return (None, 0, False)
        return (sum(v for v, _ in present),
                sum(p for _, p in present), False)

    def sec_cell(s, kind, key, c):
        if s is equity_sec:
            if kind == "closing":
                return printed_cell(s["closing"], c)
            return combine([sec_cell(m, kind, key, c)
                            for m in member_secs])
        if s is grand_sec:
            if kind == "closing":
                return printed_cell(s["closing"], c)
            if kind == "opening" and s["opening"] is not None:
                return printed_cell(s["opening"], c)
            cells = [sec_cell(equity_sec, kind, key, c)]
            if nci_sec is not None:
                cells.append(sec_cell(nci_sec, kind, key, c))
            return combine(cells)
        if s["children"]:
            if kind == "closing" and s["closing"] is not None:
                return printed_cell(s["closing"], c)
            if kind == "opening" and s["opening"] is not None:
                return printed_cell(s["opening"], c)
            return combine([sec_cell(ch, kind, key, c)
                            for ch in s["children"]])
        if kind == "opening":
            return printed_cell(s["opening"], c)
        if kind == "closing":
            return printed_cell(s["closing"], c)
        for r in s["rows"]:
            if r["kind"] in ("change", "subtotal") and r["key"] == key:
                v = r["values"][c]
                return (v, 1 if v is not None else 0, True)
        return (None, 0, False)

    order = sorted(range(2), key=lambda c: col_ends[c])
    periods = []
    for pi in range(2):
        c = order[pi]

        def make_row(label, key, kind):
            values = {}
            prov = {}
            printed = {}
            for i, (s, _d) in enumerate(flat, start=1):
                v, p, pr = sec_cell(s, kind, key, c)
                values[i] = v
                prov[i] = p
                printed[i] = pr
            return {"label": label, "key": key, "values": values,
                    "_prov": prov, "_printed": printed}

        rows_out = [make_row(opening_label, label_key(opening_label),
                             "opening")]
        for label, key, kind, subtotal_of in change_rows:
            if kind == "header":
                rows_out.append({
                    "label": label, "key": key,
                    "values": {i: None for i in components},
                    "_prov": {i: 0 for i in components},
                    "_printed": {i: False for i in components}})
            else:
                row = make_row(label, key, "change")
                if subtotal_of:
                    row["_subtotal_of"] = subtotal_of
                rows_out.append(row)
        rows_out.append(make_row(closing_label, label_key(closing_label),
                                 "closing"))
        periods.append({"components": components, "rows": rows_out,
                        "parsed": {"transposed": True}})
    return {"unit_mult": unit_mult, "periods": periods,
            "roles": [roles, roles], "transposed": True,
            "sections": sections}


def _se_verify_transposed(se, trunc=False):
    """転置様式SEの検証（標準SEと同じ水準）。

    - 列恒等式: 各コンポーネントで 期首 + 変動の合計 = 期末。許容幅は
      構成する印刷値の個数から 0.5 × (個数 + 1)。
    - 期末行の横合計: 印刷された合計値と構成要素の期末値の突き合わせ
      （グループ合計・株主資本合計・総合計）。導出値どうしの一致は
      検算として数えない。
    - 連続性: leaf セクションの当期期首 = 前期末（許容幅1単位）。
    """
    failures = []
    period_counts = []
    roles = se["roles"][0]
    comps = se["periods"][0]["components"]
    for pi, period in enumerate(se["periods"]):
        rows = period["rows"]
        counts = {"row_checks": 0, "column_checks": 0, "row_exact": 0,
              "column_exact": 0, "max_abs_diff": 0}
        opening, closing = rows[0], rows[-1]
        changes = rows[1:-1]

        def cross_check(total_j, member_js):
            v = closing["values"].get(total_j)
            if v is None or not closing["_printed"].get(total_j):
                return
            s = sum(closing["values"].get(m) or 0 for m in member_js)
            k = sum(closing["_prov"].get(m, 0) for m in member_js)
            counts["row_checks"] += 1
            _d = abs(v - s)
            counts["row_exact"] += _d == 0
            counts["max_abs_diff"] = max(counts["max_abs_diff"], _d)
            if _d > _tol(k, trunc):
                failures.append(
                    f"period{pi}:期末:{comps[total_j]['label_ja']}")

        for g, members in roles["children_of"].items():
            cross_check(g, members)
        cross_check(roles["equity"], roles["members_of_equity"])
        grand_members = [roles["equity"]]
        if roles["nci"] is not None:
            grand_members.append(roles["nci"])
        cross_check(roles["grand"], grand_members)
        for j in sorted(comps):
            ov = opening["values"].get(j)
            cv = closing["values"].get(j)
            if cv is None and closing["_printed"].get(j):
                # 期末残高が「－」と印刷されている場合は0として検算する
                cv = 0
            if cv is None:
                failures.append(
                    f"period{pi}:期末値なし:{comps[j]['label_ja']}")
                continue
            s = ov if ov is not None else 0
            prov = opening["_prov"].get(j, 0) + closing["_prov"].get(j, 0)
            # 小計行（後続明細行の和と一致する行）は二重に積まず、
            # 小計として検算する
            by_key = {r["key"]: r for r in changes}
            for idx, r in enumerate(changes):
                v = r["values"].get(j)
                if v is None:
                    continue
                if r.get("_subtotal_of"):
                    if not r["_printed"].get(j):
                        continue  # 導出列は明細側で検算される
                    total = sum(by_key[k]["values"].get(j) or 0
                                for k in r["_subtotal_of"] if k in by_key)
                    counts["column_checks"] += 1
                    counts["column_exact"] += v == total
                    counts["max_abs_diff"] = max(
                        counts["max_abs_diff"], abs(v - total))
                    if abs(v - total) > _tol(len(r["_subtotal_of"]), trunc):
                        failures.append(
                            f"period{pi}:小計:{comps[j]['label_ja']}")
                    continue
                s += v
                prov += r["_prov"].get(j, 0)
            counts["column_checks"] += 1
            _d = abs(cv - s)
            counts["column_exact"] += _d == 0
            counts["max_abs_diff"] = max(counts["max_abs_diff"], _d)
            if _d > _tol(prov, trunc):
                failures.append(f"period{pi}:列:{comps[j]['label_ja']}")
        period_counts.append(counts)
    continuity = 0
    p0, p1 = se["periods"]
    leaf_js = [j for j in sorted(comps)
               if j not in roles["children_of"]
               and j not in (roles["equity"], roles["grand"])]
    for j in leaf_js:
        prev_close = p0["rows"][-1]["values"].get(j)
        cur_open = p1["rows"][0]["values"].get(j)
        if prev_close is not None and cur_open is not None:
            continuity += 1
            if abs(cur_open - prev_close) > 1:
                failures.append(f"連続性:{comps[j]['label_ja']}")
    return {"failures": failures, "periods": period_counts,
            "continuity": continuity}


def _first_row(rows, keys, main_only=True):
    for r in rows:
        if r.get("kind") not in ("item", "total"):
            continue
        if main_only and not r.get("main"):
            continue
        if r["key"] in keys:
            return r
    return None


def _compare(parsed_units, mult, silver_yen):
    """解析値（表示単位）と要約の円単位値を照合する。許容幅 0.5 単位。"""
    if parsed_units is None or silver_yen is None:
        return None
    diff_units = (parsed_units * mult - silver_yen) / mult
    return {"diff_units": diff_units,
            "exact": parsed_units * mult == silver_yen,
            "within": abs(diff_units) <= 0.5}


def _doc_periods(facts, meta, bs_dates):
    """書類の期間 [(前期 start, 前期 end), (当期 start, 当期 end)] を導く。

    期末日は BS の日付行（あれば）を優先し、無ければ書類メタの期末日を
    使う。開始日は Silver の duration コンテキスト（その期末日に終わる
    最長の期間）から取る。前期の期末日は BS の前期末、無ければ当期の
    開始日の前日とする。導けない要素は None を返す。
    """
    durations = sorted({(s, e) for (_, s, e) in facts.keys()
                        if s and e and s < e})

    def longest_start_ending(end):
        cands = [s for (s, e) in durations if e == end]
        return min(cands) if cands else None

    current_end = bs_dates[1] if bs_dates else meta.get("periodEnd")
    if not current_end:
        return None
    current_start = longest_start_ending(current_end) \
        or meta.get("periodStart")
    if not current_start:
        return None
    current = (current_start, current_end)
    if bs_dates and bs_dates[0]:
        prior_end = bs_dates[0]
    else:
        prior_end = (date.fromisoformat(current_start)
                     - timedelta(days=1)).isoformat()
    prior_start = longest_start_ending(prior_end)
    if prior_start is None:
        # 前期の開始日が事実から取れない場合（単一期間表示など）は、
        # 当期と同じ長さの期間として導く（前期の値は表示されていない）
        length = (date.fromisoformat(current_end)
                  - date.fromisoformat(current_start)).days
        prior_start = (date.fromisoformat(prior_end)
                       - timedelta(days=length)).isoformat()
    prior = (prior_start, prior_end)
    return [prior, current]


def _emit_rows(rows, mult, main_only):
    """BS/PL/CF の行を JSON の rows 形式に変換する。値は円単位。

    other（構造行）・note（括弧書きの注記行）は表示対象外として落とす。
    """
    has_main = any(r.get("main") for r in rows)
    out = []
    group_open = False
    for r in rows:
        if r.get("kind") in ("other", "note"):
            continue
        if main_only and has_main and not r.get("main"):
            continue
        if r["kind"] in ("section", "header"):
            out.append({"depth": 0 if r["kind"] == "section" else 1,
                        "label_ja": r["label"], "element": None,
                        "abstract": True, "scaffold": False,
                        "values": [None, None]})
            group_open = r["kind"] == "header"
        else:
            cur = r["current"] * mult if r["current"] is not None else None
            pri = r["prior"] * mult if r["prior"] is not None else None
            out.append({"depth": 2 if group_open else 1,
                        "label_ja": r["label"], "element": None,
                        "abstract": False, "scaffold": False,
                        "values": [cur, pri]})
            if r["kind"] == "total":
                group_open = False
    return out


_TRUNCATION_RE = re.compile(
    r"(?:百万円|千円|億円|十億円|単位)未満"
    r"(?:の(?:端数|金額)(?:については|は|を)?|[はを、]?)?"
    r"(?:切り捨て|切捨て)"
    r"|(?:百万円|千円|億円|十億円)単位で(?:切り捨て|切捨て)")
# 連結財務諸表について四捨五入が明記されている場合は、個別財務諸表や
# 「従来…切り捨て」の文で切り捨て扱いにしない（許容幅を不当に
# 広げないため。テキストブロックは連結諸表である）。
_ROUNDING_CONSOLIDATED_RE = re.compile(
    r"連結財務諸表[^。]{0,120}四捨五入")
_AMOUNT_IN_TEXT_RE = re.compile(
    r"\d{1,3}(?:,\d{3})+|\d+\s*(?:百万円|千円|億円|十億円|円)")


def _truncation_stated(zip_path):
    """表示単位未満の切り捨てが源泉に明記されているか。"""
    texts = []
    with zipfile.ZipFile(zip_path) as z:
        for name in z.namelist():
            if "/PublicDoc/" not in name \
                    or not name.endswith("_ixbrl.htm"):
                continue
            data = z.read(name)
            if "切り捨て".encode() in data or "切捨て".encode() in data \
                    or "四捨五入".encode() in data:
                texts.append(data.decode("utf-8", errors="ignore"))
    if any(_ROUNDING_CONSOLIDATED_RE.search(t) for t in texts):
        return False
    return any(_TRUNCATION_RE.search(t) for t in texts)


def _block_absent(el):
    """表も金額も無いテキストブロック（連結諸表が作成されていない形）。"""
    if el.findall(".//table"):
        return False
    text = "".join(el.itertext()).translate(FW)
    return not _AMOUNT_IN_TEXT_RE.search(text)


def generate_textblock_statements(zip_path, silver_rows, meta):
    """テキストブロックのみの連結諸表を生成する。

    戻り値: (statements, report)
    statements: {kind: statement dict}（検証を通った種別のみ）
    report: {kind: {status, checks, failure, message}}（対象種別すべて）
    """
    blocks = load_statement_blocks(zip_path)
    trunc = _truncation_stated(zip_path)
    facts = {}
    for r in silver_rows:
        if not r["dimension"]:
            facts[(r["element"], r["context_start"], r["context_end"])] = \
                r["value"]
    statements = {}
    report = {}
    for kind in list(blocks):
        if _block_absent(blocks[kind][1]):
            report[kind] = {"status": "absent"}
            del blocks[kind]
    parsed = {}  # kind -> 中間結果（照合の相互参照用）

    # 要約事実はローカル名で引く（会社拡張要素として同じローカル名で
    # タグ付けされる場合があるため名前空間は問わない）。標準名前空間
    # の事実があればそれを優先し、拡張どうしで値が食い違う場合は
    # 特定できないものとして扱う。
    local_facts = {}
    for (element, start, end), v in facts.items():
        local_facts.setdefault(
            (element.split(":")[-1], start, end), {})[element] = v

    def fact_at_any(elements, start, end):
        if isinstance(elements, str):
            elements = (elements,)
        for el_name in elements:
            d = local_facts.get((el_name.split(":")[-1], start, end))
            if not d:
                continue
            for name, v in d.items():
                if name.startswith("jpcrp_cor:"):
                    return v
            vals = set(d.values())
            if len(vals) == 1:
                return vals.pop()
        return None

    anchor_basis = [None]  # 現在のテキストブロック要素が示す会計基準

    def anchor_compare(parsed_units, mult, key, start, end):
        """要約アンカーとの照合。標準候補に事実があればその照合結果を
        返し（不一致は呼び出し側で不合格）、無ければ旧様式候補を
        試して一致した場合だけ照合結果を返す。テキストブロック要素名
        が示す基準（IFRS／米国基準）の要約要素を優先し、別基準の
        比較数値を当期諸表のアンカーにしない。"""
        elements = SUMMARY_ELEMENTS[key]
        if anchor_basis[0]:
            same = tuple(e for e in elements if anchor_basis[0] in e)
            other = tuple(e for e in elements if anchor_basis[0] not in e)
            c = _compare(parsed_units, mult,
                         fact_at_any(same, start, end))
            if c is not None:
                return c
            # 別基準の比較数値は、一致する場合だけアンカーとして
            # 採用する（対応基準の事実が無い書類で別基準の値を
            # 当期諸表の照合先にしない）。
            c = _compare(parsed_units, mult,
                         fact_at_any(other, start, end))
            if c is not None and c["within"]:
                return c
        else:
            c = _compare(parsed_units, mult,
                         fact_at_any(elements, start, end))
            if c is not None:
                return c
        c = _compare(parsed_units, mult,
                     fact_at_any(SUMMARY_FALLBACK.get(key, ()), start, end))
        return c if c is not None and c["within"] else None

    # ---- BS ----
    bs_dates = None
    if "BS" in blocks:
        try:
            full, el = blocks["BS"]
            anchor_basis[0] = ("IFRS" if "IFRS" in full else
                               "USGAAP" if "USGAAP" in full else None)
            unit, col_dates, rows = parse_two_col_table(el, strict=True)
            if col_dates["current"]:
                # 検証に失敗しても、他種別の期間導出には日付行を使う
                bs_dates = (col_dates["prior"][-1]
                            if col_dates["prior"] else None,
                            col_dates["current"][-1])
            rows = classify(rows)
            checks = {"stack": {}, "crosscheck": {}}
            cols = ["prior", "current"]
            if any(r.get("opening") is not None for r in rows):
                cols.append("opening")  # 移行日列も検算に使う
            for col in cols:
                ch, _ = stack_verify(rows, col, trunc)
                bad = [c for c in ch if c["within"] is False]
                checks["stack"][col] = {
                    "total": len(ch), "exact": sum(1 for c in ch if c["exact"]),
                    "within": sum(1 for c in ch if c["within"])}
                if bad:
                    raise TextblockFailure(
                        "stack_check",
                        f"スタック検算の不一致 {len(bad)} 件（{col}）: "
                        + ", ".join(c["label"] for c in bad[:3]))
            if not any(r.get("main") for r in rows):
                raise TextblockFailure("layout", "本表が特定できない")
            ta = _first_row(rows, ("資産合計", "資産の部合計"))
            tle = None
            for r in rows:
                if r.get("kind") in ("item", "total") and r.get("main") \
                        and r["key"].startswith("負債") \
                        and r["key"].endswith("合計") \
                        and ("資本" in r["key"] or "純資産" in r["key"]):
                    tle = r
                    break
            # 純資産合計と資本合計が併記される様式では、非支配持分を
            # 含む純資産合計を優先する
            na_row = _first_row(rows, ("純資産合計",)) \
                or _first_row(rows, ("資本合計", "資本の部合計"))
            liab = _first_row(rows, ("負債合計",))
            if ta is None or (tle is None and (liab is None
                                               or na_row is None)):
                raise TextblockFailure("balance_check",
                                       "本表の総合計行が特定できない")
            bal = {}
            for col in cols:
                if ta[col] is None:
                    if col == "prior" and ta["current"] is not None:
                        # 単一期間表示では前期列が無い
                        bal[col] = {"diff": None, "within": True}
                        continue
                    raise TextblockFailure("balance_check",
                                           f"総合計の値が無い（{col}）")
                if tle is not None:
                    if tle[col] is None:
                        if col == "prior" and tle["current"] is not None:
                            bal[col] = {"diff": None, "within": True}
                            continue
                        raise TextblockFailure(
                            "balance_check", f"総合計の値が無い（{col}）")
                    d = ta[col] - tle[col]
                else:
                    # 総合計行が無い様式は恒等式で判定する。負債が
                    # 正数表示なら資産=負債+純資産、負数表示なら
                    # 資産+負債=純資産。符号は実値で決め、両方の形が
                    # 成り立つ場合（負債がほぼ0）は特定できないもの
                    # として不合格にする。
                    if liab[col] is None or na_row[col] is None:
                        raise TextblockFailure(
                            "balance_check", f"総合計の値が無い（{col}）")
                    d_pos = ta[col] - (liab[col] + na_row[col])
                    d_neg = ta[col] + liab[col] - na_row[col]
                    if abs(d_pos) <= 1 and abs(d_neg) <= 1:
                        raise TextblockFailure(
                            "balance_check",
                            f"貸借一致の形が特定できない（{col}）")
                    d = d_pos if liab[col] > 0 else d_neg
                bal[col] = {"diff": d, "within": abs(d) <= 1}
                if abs(d) > 1:
                    raise TextblockFailure(
                        "balance_check",
                        f"貸借一致の不一致（{col}）: ずれ {d} 単位")
            checks["balance"] = bal
            prior_end = col_dates["prior"][-1] if col_dates["prior"] else None
            cur_end = col_dates["current"][-1] if col_dates["current"] else None
            if not cur_end:
                raise TextblockFailure("period_unknown",
                                       "BS の日付行から期末日が取れない")
            bs_dates = (prior_end, cur_end)
            # 照合 (c): 資産合計はアンカー（照合可能で許容幅内が必須）。
            # 資産合計の要約事実が無い場合は、持分（親会社帰属または
            # 非支配持分込み）と現金の2つの要約アンカーが両方とも
            # 許容幅内で一致することを代替の必須条件とする。
            cc = {}
            eq_row = _first_row(rows, ("株主資本合計", "当社株主資本合計",
                                       "親会社の所有者に帰属する持分",
                                       "親会社の所有者に帰属する持分合計"))
            cash_row = _first_row(rows, ("現金及び現金同等物",
                                         "現金および現金同等物"))
            for name, row, elem in (
                    ("equity_incl_nci", na_row, "equity_incl_nci"),
                    ("equity_parent", eq_row, "equity_parent")):
                if row is None:
                    cc[name] = None
                    continue
                c = anchor_compare(row["current"], unit, elem,
                                   cur_end, cur_end)
                if name == "equity_parent" and c is not None \
                        and not c["within"] and na_row is not None:
                    # 要約の親会社持分要素に資本合計（非支配持分込み）
                    # がタグ付けされている様式では、資本合計行と正確に
                    # 一致する場合に限り非支配持分込み資本のアンカー
                    # として扱う。どちらとも合わなければ不合格のまま。
                    c2 = anchor_compare(na_row["current"], unit, elem,
                                        cur_end, cur_end)
                    if c2 is not None and c2["within"]:
                        c = c2
                        cc["equity_parent_is_total"] = True
                cc[name] = c
                if c is not None and not c["within"]:
                    raise TextblockFailure(
                        "crosscheck", f"{name} が要約と不一致")
            anchor = anchor_compare(ta["current"], unit, "total_assets",
                                    cur_end, cur_end)
            cc["total_assets"] = anchor
            if anchor is None:
                equity_ok = any(cc[name] is not None and cc[name]["within"]
                                for name in ("equity_incl_nci",
                                             "equity_parent"))
                cash_c = anchor_compare(
                    cash_row["current"], unit, "cash",
                    cur_end, cur_end) if cash_row is not None else None
                if not (equity_ok and cash_c is not None
                        and cash_c["within"]):
                    raise TextblockFailure("crosscheck_anchor",
                                           "資産合計の要約事実が無い")
                cc["alternative_anchors"] = True
            elif not anchor["within"]:
                raise TextblockFailure(
                    "crosscheck",
                    f"資産合計が要約と不一致: ずれ {anchor['diff_units']} 単位")
            checks["crosscheck"] = cc
            parsed["BS"] = {"unit": unit, "rows": rows, "full": full,
                            "dates": bs_dates, "ta": ta, "na": na_row,
                            "cash": cash_row, "checks": checks}
            report["BS"] = {"status": "pending_crosscheck_cash",
                            "checks": checks}
        except TextblockFailure as e:
            report["BS"] = {"status": "failed", "failure": e.code,
                            "message": e.message}
        except Exception as e:  # noqa: BLE001 隔離して理由を記録する
            report["BS"] = {"status": "failed", "failure": "exception",
                            "message": f"{type(e).__name__}: {e}"}

    periods = _doc_periods(facts, meta, bs_dates)

    # ---- PL ----
    if "PL" in blocks:
        try:
            if periods is None or periods[0] is None or periods[1][0] is None:
                raise TextblockFailure("period_unknown",
                                       "書類の期間が導けない")
            full, el = blocks["PL"]
            anchor_basis[0] = ("IFRS" if "IFRS" in full else
                               "USGAAP" if "USGAAP" in full else None)
            unit, col_dates, rows = parse_two_col_table(el, strict=False)
            rows = classify(rows)
            checks = {"stack": {}, "crosscheck": {}}
            for col in ("prior", "current"):
                ch, _ = stack_verify(rows, col, trunc)
                # PL ではグループ方式（グループ見出しとの対応が構造的に
                # 特定できる検算）だけを合否に使う
                bad = [c for c in ch if c["within"] is False
                       and c["method"] in ("group", "group-partial",
                                           "combined-line")]
                checks["stack"][col] = {
                    "total": len(ch),
                    "exact": sum(1 for c in ch if c["exact"]),
                    "within": sum(1 for c in ch if c["within"]),
                    "enforced": sum(1 for c in ch
                                    if c["method"] in ("group",
                                                        "group-partial",
                                                        "combined-line")),
                    "failed_enforced": len(bad)}
                if bad:
                    raise TextblockFailure(
                        "stack_check",
                        f"グループ検算の不一致 {len(bad)} 件（{col}）: "
                        + ", ".join(c["label"] for c in bad[:3]))
            cur_start, cur_end = periods[1]
            # 収益アンカーの候補を構造で列挙する。収益の定義（売上収益
            # のみか、その他営業収益込みか、1株当たり情報の後の補助の
            # 総額行か）は提出者で揺れるため、候補を1行に決め打ちせず、
            # 要約値と許容幅0.5単位で一致する候補がちょうど1つ（値が
            # 異なる候補の複数一致は不可）の場合にその候補で照合を通す。
            # 1株当たり情報の節より後ろの行は本体の候補から外す。
            rev_keys = ("売上高", "純売上高", "売上収益", "営業収益計",
                        "営業収益", "営業収入", "収益合計", "営業収益合計",
                        "収益", "事業収益")
            rev_cands = []
            after_eps = False
            for r in rows:
                if "1株当たり" in r.get("label", "") \
                        or "1株当り" in r.get("label", ""):
                    after_eps = True
                if after_eps or r.get("kind") not in ("item", "total"):
                    continue
                if r["key"] in rev_keys or any(
                        r["key"].startswith(k + "（") for k in rev_keys):
                    # 基本名＋括弧書きの限定（「売上収益（酒税控除
                    # 後）」等）も収益候補にする
                    rev_cands.append(r)
            if not any(r.get("main") for r in rev_cands):
                pass  # 本表候補が無ければ非本表の候補も使う（従来どおり）
            else:
                rev_cands = [r for r in rev_cands if r.get("main")]
            # 「売上高／営業収益」グループ見出し + 明細の様式: グループ
            # 合計行、明細の合計、「その他」を含まない明細の合計を候補
            # に加える
            in_rev = False
            rev_items = []
            for r in rows:
                if "1株当たり" in r.get("label", "") \
                        or "1株当り" in r.get("label", ""):
                    break
                if r.get("kind") == "header" and "その他" not in r["key"] \
                        and (
                        r["key"] in ("売上高", "営業収益")
                        or r["key"].startswith(
                            ("売上高及び", "売上高および",
                             "営業収益及び", "営業収益および"))):
                    in_rev = True
                    continue
                if not in_rev:
                    continue
                if r.get("kind") == "total" \
                        or (r.get("kind") == "item" and r["key"] == ""):
                    if r not in rev_cands:
                        rev_cands.append(r)
                    break
                if r.get("kind") in ("header", "section"):
                    break
                if r.get("kind") == "item":
                    rev_items.append(r)
            for label, items in (
                    ("売上高（明細合計）", rev_items),
                    ("売上高（その他を除く明細合計）",
                     [r for r in rev_items if "その他" not in r["key"]])):
                if items:
                    rev_cands.append({
                        "label": label,
                        "prior": sum(r["prior"] or 0 for r in items)
                        if any(r["prior"] is not None for r in items)
                        else None,
                        "current": sum(r["current"] or 0 for r in items)
                        if any(r["current"] is not None for r in items)
                        else None})
            if not rev_cands:
                # 「提携からの収益」のように収益源泉を冠する単一収益行。
                # 金融収益・その他の収益・持分法投資利益など収益本体
                # でない行は候補にしない
                for r in rows:
                    if r.get("kind") == "item" and r.get("main") \
                            and r["key"].endswith("収益") \
                            and not r["key"].startswith(
                                ("金融", "その他", "持分法")):
                        rev_cands.append(r)
                        break
            rev_matches = []
            for cand in rev_cands:
                c = anchor_compare(cand["current"], unit, "revenues",
                                   cur_start, cur_end)
                if c is not None and c["within"]:
                    rev_matches.append((cand, c))
            matched_values = {cand["current"] for cand, _ in rev_matches}
            anchor = rev_matches[0][1] if len(matched_values) == 1 else None
            checks["crosscheck"]["revenues"] = anchor
            # 他の照合行（損失形のラベルも拾う）
            other_checks = {}
            for name, keys, elem in (
                    ("profit_before_tax",
                     ("税引前当期純利益", "税引前利益", "税引前当期損失",
                      "税引前損失"),
                     "profit_before_tax"),
                    ("net_income_parent",
                     ("当社株主に帰属する当期純利益", "親会社株主に帰属する当期純利益"),
                     "net_income_parent"),
                    ("operating_income", ("営業利益", "営業損失"),
                     "operating_income")):
                row = _first_row(rows, keys, main_only=False)
                c = anchor_compare(row["current"], unit, elem,
                                   cur_start, cur_end) if row else None
                if name == "operating_income" and (
                        c is None or not c["within"]):
                    # 要約の営業利益が調整後営業利益でタグ付けされて
                    # いる様式では、調整後営業利益／損失の行と正確に
                    # 一致する場合に限りその候補で照合を通す
                    adj = _first_row(
                        rows, ("調整後営業利益", "調整後営業損失"),
                        main_only=False)
                    if adj is not None:
                        c2 = anchor_compare(adj["current"], unit, elem,
                                            cur_start, cur_end)
                        if c2 is not None and c2["within"]:
                            c = c2
                checks["crosscheck"][name] = c
                other_checks[name] = c
            if anchor is None:
                # 収益行の当期がダッシュで要約の収益事実も無い場合は、
                # 税引前利益（損失）の要約アンカーの一致を代替の必須
                # 条件とする（収益行の出力は原典どおり値なしのまま）
                rev_fact = fact_at_any(
                    SUMMARY_ELEMENTS["revenues"]
                    + SUMMARY_FALLBACK.get("revenues", ()),
                    cur_start, cur_end)
                tax_c = other_checks["profit_before_tax"]
                if all(cand["current"] is None for cand in rev_cands) \
                        and rev_fact is None \
                        and tax_c is not None and tax_c["within"]:
                    checks["crosscheck"]["alternative_anchor"] = \
                        "profit_before_tax"
                elif not rev_cands or rev_fact is None:
                    raise TextblockFailure(
                        "crosscheck_anchor",
                        "売上高の行または要約事実が無い")
                else:
                    first = anchor_compare(rev_cands[0]["current"], unit,
                                           "revenues", cur_start, cur_end)
                    diff = first["diff_units"] if first else None
                    raise TextblockFailure(
                        "crosscheck",
                        f"売上高が要約と不一致: ずれ {diff} 単位")
            for name, c in other_checks.items():
                if c is not None and not c["within"]:
                    raise TextblockFailure(
                        "crosscheck", f"{name} が要約と不一致")
            p_periods = [
                {"type": "duration", "start": cur_start, "end": cur_end,
                 "label": "当期"},
                {"type": "duration", "start": periods[0][0],
                 "end": periods[0][1], "label": "前期"},
            ]
            parsed["PL"] = {"unit": unit, "rows": rows, "full": full,
                            "checks": checks}
            statements["PL"] = {
                "kind": "PL", "basis": "consolidated", "role": full,
                "method": None, "source": "textblock",
                "periods": p_periods,
                "rows": _emit_rows(rows, unit, main_only=True),
            }
            report["PL"] = {"status": "ok", "checks": checks}
        except TextblockFailure as e:
            report["PL"] = {"status": "failed", "failure": e.code,
                            "message": e.message}
        except Exception as e:  # noqa: BLE001
            report["PL"] = {"status": "failed", "failure": "exception",
                            "message": f"{type(e).__name__}: {e}"}

    # ---- CF ----
    if "CF" in blocks:
        try:
            if periods is None or periods[0] is None or periods[1][0] is None:
                raise TextblockFailure("period_unknown",
                                       "書類の期間が導けない")
            full, el = blocks["CF"]
            anchor_basis[0] = ("IFRS" if "IFRS" in full else
                               "USGAAP" if "USGAAP" in full else None)
            unit, col_dates, rows = parse_cf_table(el)
            rows = classify(rows)
            checks = {"identity": {}, "crosscheck": {}}
            idc, missing = cf_identity_checks(rows, trunc)
            if missing:
                raise TextblockFailure(
                    "cf_identity", f"主要行が特定できない: {missing}")
            bad = [c for c in idc if c["within"] is False]
            checks["identity"] = {
                "total": len(idc), "exact": sum(1 for c in idc if c.get("exact")),
                "within": sum(1 for c in idc if c["within"])}
            if bad or any(c["within"] is None and c["col"] == "current"
                          for c in idc):
                raise TextblockFailure("cf_identity",
                                       "CF の恒等式が成立しない")
            kv = cf_key_values(rows)
            cur_start, cur_end = periods[1]
            compared = 0
            for name, key in (("cf_operating", "op"), ("cf_investing", "inv"),
                              ("cf_financing", "fin")):
                row = kv[key]
                c = anchor_compare(row["current"], unit, name,
                                   cur_start, cur_end) if row else None
                checks["crosscheck"][name] = c
                if c is not None:
                    compared += 1
                    if not c["within"]:
                        raise TextblockFailure(
                            "crosscheck", f"{name} が要約と不一致")
            if compared == 0:
                raise TextblockFailure(
                    "crosscheck_anchor", "CF の要約照合が1件もできない")
            p_periods = [
                {"type": "duration", "start": cur_start, "end": cur_end,
                 "label": "当期"},
                {"type": "duration", "start": periods[0][0],
                 "end": periods[0][1], "label": "前期"},
            ]
            parsed["CF"] = {"unit": unit, "rows": rows, "full": full,
                            "kv": kv, "checks": checks}
            statements["CF"] = {
                "kind": "CF", "basis": "consolidated", "role": full,
                "method": None, "source": "textblock",
                "periods": p_periods,
                "rows": _emit_rows(rows, unit, main_only=True),
            }
            report["CF"] = {"status": "ok", "checks": checks}
        except TextblockFailure as e:
            report["CF"] = {"status": "failed", "failure": e.code,
                            "message": e.message}
        except Exception as e:  # noqa: BLE001
            report["CF"] = {"status": "failed", "failure": "exception",
                            "message": f"{type(e).__name__}: {e}"}

    # ---- BS の現金の照合（オリックス型の定義差は説明済みとして扱う） ----
    if "BS" in parsed:
        p = parsed["BS"]
        anchor_basis[0] = ("IFRS" if "IFRS" in p["full"] else
                           "USGAAP" if "USGAAP" in p["full"] else None)
        unit = p["unit"]
        cur_end = p["dates"][1]
        cash_row = p["cash"]
        cc = p["checks"]["crosscheck"]
        cash_cmp = None
        explained = False
        if cash_row is not None:
            cash_cmp = anchor_compare(cash_row["current"], unit, "cash",
                                      cur_end, cur_end)
            if cash_cmp is not None and not cash_cmp["within"]:
                # 実測報告書 §5: CF 期末残高が要約と一致し、制限付き現金
                # （使途制限付現金・制限付き現金等）が差額と一致すれば、
                # 現金の定義差として説明済みとする。候補行のいずれかが
                # 差額と一致すればよい（合計行自体は値が大きく一致しない）
                cf_end = None
                if "CF" in parsed:
                    cf_end = parsed["CF"]["kv"]["end"]
                restricted_vals = []
                for kind in ("BS", "CF"):
                    if kind in parsed:
                        for r in parsed[kind]["rows"]:
                            if "制限付" in r.get("key", "") \
                                    and "現金" in r.get("key", "") \
                                    and r["current"] is not None:
                                restricted_vals.append(
                                    r["current"] * parsed[kind]["unit"] / unit)
                if cf_end is not None and restricted_vals:
                    c2 = anchor_compare(cf_end["current"],
                                        parsed["CF"]["unit"], "cash",
                                        cur_end, cur_end)
                    diff_bs = abs(cash_cmp["diff_units"])
                    if c2 is not None and c2["within"] and any(
                            abs(diff_bs - abs(rv)) <= 0.5
                            for rv in restricted_vals):
                        explained = True
                if not explained and cf_end is not None \
                        and "CF" in parsed:
                    c2 = anchor_compare(cf_end["current"],
                                        parsed["CF"]["unit"], "cash",
                                        cur_end, cur_end)
                    if c2 is not None and c2["within"]:
                        cf_unit_ratio = parsed["CF"]["unit"] / unit
                        for r in parsed["CF"]["rows"]:
                            if "継続事業" in r.get("key", "") \
                                    and "期末残高" in r["key"] \
                                    and "非継続" not in r["key"] \
                                    and r["current"] is not None \
                                    and abs(r["current"] * cf_unit_ratio
                                            - cash_row["current"]) <= 0.5:
                                explained = True
                        if ("拘束" in cf_end.get("key", "")
                                or "制限" in cf_end.get("key", "")) \
                                and cash_cmp["diff_units"] < 0:
                            explained = True
                if not explained and cf_end is not None \
                        and cc.get("total_assets") is not None \
                        and cc["total_assets"]["within"]:
                    # BS の現金と CF・要約の現金の定義差（分別管理・
                    # 担保等の扱い）で説明行が無い形。資産合計アンカー
                    # が一致し、スタック検算と貸借一致が合格し（parsed
                    # にあること自体がその証拠）、検証を通った CF の
                    # 期末残高が要約現金と一致する場合に限り、定義差
                    # として記録して BS を不合格にしない。差額は
                    # checks に残す。
                    c2 = anchor_compare(cf_end["current"],
                                        parsed["CF"]["unit"], "cash",
                                        cur_end, cur_end)
                    if c2 is not None and c2["within"]:
                        explained = True
                        cc["cash_definition_difference"] = \
                            cash_cmp["diff_units"]
                if not explained:
                    report["BS"] = {
                        "status": "failed", "failure": "crosscheck",
                        "message": "現金が要約と不一致（定義差の説明も不成立）",
                        "checks": p["checks"]}
                    del parsed["BS"]
        if "BS" in parsed:
            cc["cash"] = cash_cmp
            cc["cash_explained_by_restricted"] = explained
            statements["BS"] = {
                "kind": "BS", "basis": "consolidated", "role": p["full"],
                "method": None, "source": "textblock",
                "periods": [
                    {"type": "instant", "end": p["dates"][1], "label": "当期末"},
                    {"type": "instant", "end": p["dates"][0], "label": "前期末"},
                ],
                "rows": _emit_rows(p["rows"], unit, main_only=True),
            }
            report["BS"] = {"status": "ok", "checks": p["checks"]}

    # ---- SE ----
    if "SE" in blocks:
        try:
            if periods is None or periods[0] is None or periods[1][0] is None:
                raise TextblockFailure("period_unknown",
                                       "書類の期間が導けない")
            full, el = blocks["SE"]
            anchor_basis[0] = ("IFRS" if "IFRS" in full else
                               "USGAAP" if "USGAAP" in full else None)
            unit_texts = []
            node = el
            for _ in range(4):
                node = node.getparent()
                if node is None:
                    break
                unit_texts.append("".join(node.itertext()))
            se = parse_se(el, unit_texts, trunc)
            unit = se["unit_mult"]
            checks = {"periods": [], "crosscheck": {}}
            if se.get("lead_in") is not None:
                lv = _se_verify_period(se["lead_in"]["parsed"],
                                       se["roles"][0],
                                       se["lead_in"]["rows"], trunc)
                checks["lead_in"] = lv["counts"]
                if lv["failures"]:
                    raise TextblockFailure(
                        "se_verify",
                        "期首調整区間の検算不一致: "
                        + ", ".join(lv["failures"][:4]))
            if se.get("transposed"):
                tv = _se_verify_transposed(se, trunc)
                checks["periods"] = tv["periods"]
                checks["continuity"] = tv["continuity"]
                if tv["failures"]:
                    raise TextblockFailure(
                        "se_verify",
                        "転置様式SEの検算不一致: "
                        + ", ".join(tv["failures"][:4]))
            comp_keys = None
            # 要約アンカーの要素と対応列（資本合計か親会社合計か）を、
            # 当期期末の事実の有無とどちらの列に一致するかで書類ごとに
            # 決める。移行書類では旧基準の要約事実が前期に残り、要素の
            # 定義がずれた書類では資本合計の値が親会社持分の要素に
            # タグ付けされるため、候補順で拾うと相手を間違える。
            # 前期も同じ要素・同じ列で一致が必須であり、検証は緩まない。
            def _closing_val(pi, coltype):
                r = se["roles"][pi]
                j = r["grand"] if coltype == "grand" else r.get("equity")
                if j is None:
                    return None
                return se["periods"][pi]["rows"][-1]["values"].get(j)

            _pairs = []
            for _key, _col in (("equity_incl_nci", "grand"),
                               ("equity_parent", "equity")):
                for _el in SUMMARY_ELEMENTS[_key] \
                        + SUMMARY_FALLBACK.get(_key, ()):
                    _pairs.append((_el, _col, True))
                    _pairs.append((_el, "equity" if _col == "grand"
                                   else "grand", False))
            _viable = []
            for _el, _col, _normal in _pairs:
                _ok = True
                _seen_current = False
                for _pi in (1, 0):
                    _end = periods[_pi][1]
                    _fact = fact_at_any((_el,), _end, _end)
                    if _fact is None:
                        continue
                    if _pi == 1:
                        _seen_current = True
                    _c = _compare(_closing_val(_pi, _col), unit, _fact)
                    if _c is None or not _c["within"]:
                        _ok = False
                        break
                if _ok and _seen_current:
                    _viable.append((_el, _col, _normal))
            _normal_viable = [p for p in _viable if p[2]]
            if _normal_viable:
                # 同じ列に複数要素が一致する場合は要素を一意に決め
                # られないため、列ごとに最初の1つだけを使う
                _selected = []
                for _p in _normal_viable:
                    if all(q[1] != _p[1] for q in _selected):
                        _selected.append(_p)
            elif len(_viable) == 1:
                _selected = _viable
            else:
                _selected = []
            for pi, period in enumerate(se["periods"]):
                roles = se["roles"][pi]
                if not se.get("transposed"):
                    v = _se_verify_period(period["parsed"], roles,
                                          period["rows"], trunc)
                    checks["periods"].append(v["counts"])
                    if v["failures"]:
                        raise TextblockFailure(
                            "se_verify",
                            f"期間{pi} の検算不一致: "
                            + ", ".join(v["failures"][:4]))
                # 期末の総合計のアンカー: BS の純資産合計（あれば必須）、
                # 要約の純資産合計（事実があれば必須）。どちらも無ければ不合格。
                grand = roles["grand"]
                closing = period["rows"][-1]
                end = periods[pi][1]
                se_total = closing["values"].get(grand)
                anchored = False
                summary_vs_bs_na = False
                if "BS" in parsed and parsed["BS"]["na"] is not None:
                    colname = "current" if pi == 1 else "prior"
                    bs_val = parsed["BS"]["na"][colname]
                    # SE 総合計列と同名の BS 合計行があればそちらを
                    # アンカーにする（償還可能非支配持分を含む純資産合計と
                    # 資本合計が併記される様式に対応する）
                    grand_key = period["components"][grand]["key"]
                    for r in parsed["BS"]["rows"]:
                        if r.get("kind") == "total" \
                                and r.get("key") == grand_key \
                                and r[colname] is not None:
                            if r[colname] != bs_val:
                                # 要約の純資産は BS 純資産合計の定義に
                                # 従うため、要約照合はそちらで行う
                                summary_vs_bs_na = True
                            bs_val = r[colname]
                            break
                    if bs_val is not None and se_total is not None:
                        anchored = True
                        if abs(se_total - bs_val) > 1:
                            raise TextblockFailure(
                                "crosscheck",
                                f"SE 期末残高が BS と不一致（期間{pi}）")
                c = None
                if _selected and not summary_vs_bs_na:
                    for _el, _col, _normal in _selected:
                        _val = se_total if _col == "grand" else (
                            closing["values"].get(roles["equity"])
                            if roles.get("equity") is not None else None)
                        c = _compare(_val, unit,
                                     fact_at_any((_el,), end, end))
                        checks["crosscheck"][
                            f"period{pi}_equity_{_col}"] = c
                        if c is not None:
                            anchored = True
                            if not c["within"]:
                                raise TextblockFailure(
                                    "crosscheck",
                                    f"SE 期末残高が要約と不一致（期間{pi}）")
                else:
                    c = anchor_compare(
                        parsed["BS"]["na"]["current" if pi == 1 else "prior"]
                        if summary_vs_bs_na else se_total, unit,
                        "equity_incl_nci", end, end)
                    checks["crosscheck"][f"period{pi}_equity_incl_nci"] = c
                    if c is not None:
                        anchored = True
                        if not c["within"]:
                            raise TextblockFailure(
                                "crosscheck",
                                f"SE 期末残高が要約と不一致（期間{pi}）")
                if not _selected and c is None \
                        and roles.get("equity") is not None:
                    # 純資産合計の要約事実が無い場合は、親会社持分合計列
                    # と要約の親会社持分との照合をアンカーとする
                    eq_val = closing["values"].get(roles["equity"])
                    c2 = anchor_compare(eq_val, unit, "equity_parent",
                                        end, end)
                    checks["crosscheck"][f"period{pi}_equity_parent"] = c2
                    if c2 is not None:
                        anchored = True
                        if not c2["within"]:
                            raise TextblockFailure(
                                "crosscheck",
                                f"SE 期末残高が要約と不一致（期間{pi}）")
                if not anchored and pi == 0:
                    # 単一期間表示の前期（期首残高行のみ）は、当期期首と
                    # 同一行であることで接続が担保される
                    g1 = se["roles"][1]["grand"]
                    cur_open = se["periods"][1]["rows"][0]["values"].get(g1)
                    if se_total is not None and se_total == cur_open:
                        anchored = True
                if not anchored:
                    raise TextblockFailure(
                        "crosscheck_anchor",
                        f"SE 期末残高のアンカーが無い（期間{pi}）")
            # 前期の期末 = 当期の期首（総合計列）の確認
            g0 = se["roles"][0]["grand"]
            g1 = se["roles"][1]["grand"]
            prev_close = se["periods"][0]["rows"][-1]["values"].get(g0)
            cur_open = se["periods"][1]["rows"][0]["values"].get(g1)
            if prev_close is not None and cur_open is not None \
                    and abs(prev_close - cur_open) > _tol(2, trunc) \
                    and not se.get("adjustment"):
                # 調整区間がある場合は lead_in の検算が前期末→当期首の
                # 接続を担保するため、直接の一致は求めない
                raise TextblockFailure(
                    "se_verify", "前期末残高と当期期首残高が一致しない")
            # 出力の組み立て: components は当期の列構成を正とする
            cur_p, prior_p = se["periods"][1], se["periods"][0]
            comps = []
            for j in sorted(cur_p["components"]):
                comps.append({"member": None,
                              "label_ja": cur_p["components"][j]["label_ja"],
                              "depth": 1, "_key": cur_p["components"][j]["key"],
                              "_col": j})
            prior_col_by_key = {c["key"]: j for j, c in
                                prior_p["components"].items()}
            for c in prior_p["components"].values():
                if all(x["_key"] != c["key"] for x in comps):
                    comps.append({"member": None, "label_ja": c["label_ja"],
                                  "depth": 1, "_key": c["key"], "_col": None})

            def row_values(period, row, is_current):
                vals = []
                for comp in comps:
                    if is_current:
                        j = comp["_col"]
                        v = row["values"].get(j) if j is not None else None
                    else:
                        j = prior_col_by_key.get(comp["_key"])
                        v = row["values"].get(j) if j is not None else None
                    vals.append(v * unit if v is not None else None)
                return vals

            # values は [当期の行ベクトル, 前期の行ベクトル] の形にする
            merged = []
            prior_by_key = {}
            for row in prior_p["rows"]:
                prior_by_key.setdefault(row["key"], row)
            for row in cur_p["rows"]:
                prow = prior_by_key.get(row["key"])
                merged.append({
                    "depth": 1, "label_ja": row["label"], "element": None,
                    "abstract": all(v is None
                                    for v in row["values"].values()),
                    "scaffold": False,
                    "values": [row_values(cur_p, row, True),
                               row_values(prior_p, prow, False)
                               if prow is not None else
                               [None] * len(comps)],
                })
            cur_keys = {r["key"] for r in cur_p["rows"]}
            for row in prior_p["rows"]:
                if row["key"] not in cur_keys:
                    merged.append({
                        "depth": 1, "label_ja": row["label"],
                        "element": None,
                        "abstract": all(v is None
                                        for v in row["values"].values()),
                        "scaffold": False,
                        "values": [[None] * len(comps),
                                   row_values(prior_p, row, False)],
                    })
            for comp in comps:
                del comp["_key"]
                del comp["_col"]
            statements["SE"] = {
                "kind": "SE", "basis": "consolidated", "role": full,
                "method": None, "source": "textblock",
                "periods": [
                    {"type": "duration", "start": periods[1][0],
                     "end": periods[1][1], "label": "当期"},
                    {"type": "duration", "start": periods[0][0],
                     "end": periods[0][1], "label": "前期"},
                ],
                "components": comps,
                "rows": merged,
            }
            parsed["SE"] = {"checks": checks}
            report["SE"] = {"status": "ok", "checks": checks}
        except TextblockFailure as e:
            report["SE"] = {"status": "failed", "failure": e.code,
                            "message": e.message}
        except Exception as e:  # noqa: BLE001
            report["SE"] = {"status": "failed", "failure": "exception",
                            "message": f"{type(e).__name__}: {e}"}

    return statements, report
