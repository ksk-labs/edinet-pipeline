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
  する場合だけ行う。不一致は数値を出さず unit_mismatch で残す。
  セグメント表の列・行・指標見出し段落（文形の指標見出しを
  含む）のラベル単位が混在するか表単位と違う場合も全表形式で
  unit_mismatch とし、注記一般表の金額列（単位つき金額見出し・
  貨幣単位を宣言する見出し・金額セルと割合・件数セルが混ざる
  列・貨幣単位宣言のある表で見出しが他次元を宣言していない列）
  は割合・件数が少数でも過半でも再分類せず、割合・件数・円換算
  できない小数が混ざる表は厳格文法不合格とする。単一セグメント
  の言及は現在形の肯定述語の場合だけ立て、対比・過去・仮定・
  条件・未来・推量・見かけの述語、読点前の過去・未来・仮定
  標識、他者を主語とする文、複数事業の肯定がある文では立て
  ない、という列挙方式は言い換えで破れるため採らない。単一は
  現在肯定の正規形に厳密一致する場合だけ立て、ラベル単位は
  表単位と等価と厳密解釈できる場合だけ素通しし、それ以外の
  単位様の宣言は unit_mismatch で止める。単位核に近似・範囲・
  上限下限・見込み予定・換算前・率等の修飾が付く形（百万円
  未満・百万円程度・百万円換算前・百万円見込み・百万円毎等）、
  後置倍率の外貨（ユーロ千・US$千等）、外貨建ても同じ構造で
  止める。事業名接頭辞の所有格が
  他者の組織である形と、前節の主題が他者・非現在である形では
  言及の節の接頭辞によらず立てない。注記一般表の次元宣言列は
  単位文法で共通に判定し（面積・距離・重量・容量・長さ・時間・
  濃度・温度・照度lx・騒音dB等の物理次元を含む）、異次元セルを全て厳格文法で
  止める。分割で次元見出しが落ちる混在次元表も表ごと止める。
  注記一般表の列ラベルは、単位が円換算係数として保持される
  場合だけ落とし、外貨等の保持されない単位の見出しは残す
- 単位宣言の継承は同じ節の中だけ（節をまたがない）
- 単位が特定できない金額表は不合格（円換算を推測しない）

会社名・書類 ID による分岐は無い。列の役割はラベル語彙だけで決める。
"""
import re
import unicodedata
from functools import lru_cache

try:
    from . import textblock as tb
    from .labelgrammar import (
        _BRACKET_CLOSE,
        _BRACKET_OPEN,
        _UNIT_DIMENSION,
        _dimension_unit,
        _norm_unit_text,
        _parse_unit_expr,
        label_units,
        normal_label,
    )
except ImportError:  # スクリプトとして直接実行された場合
    import textblock as tb
    from labelgrammar import (
        _BRACKET_CLOSE,
        _BRACKET_OPEN,
        _UNIT_DIMENSION,
        _dimension_unit,
        _norm_unit_text,
        _parse_unit_expr,
        label_units,
        normal_label,
    )

NOTES_BLOCK_LOCALS = (
    "NotesToConsolidatedFinancialStatementsUSGAAPTextBlock",
    "NotesToConsolidatedFinancialStatementsIFRSTextBlock",
)

# 番号付き節見出し: 注23 / 6． / 24 / 23： / ※20 / (19) / （注24） /
# ローマ数字 / 全角英字1文字 / 丸数字。文の途中の列挙
# （「2．〜含まれております。」）を見出しと誤認しないよう、短く、
# 句点で終わらないものだけを受ける。
_HEADING_RE = re.compile(
    r"^(?:[（(]\s*注\s*(\d+)\s*[）)]|注\s*(\d+)|※\s*(\d+)"
    r"|[（(]\s*(\d+)\s*[）)]|(\d+)\s*[．.、:：]?"
    r"|([Ⅰ-Ⅻ]+)|([IVX]{1,5})|([A-Z])|([①-⑳]))\s*(?=\S)")
_SINGLE_RE = re.compile(
    r"単一[のな]?(?:事業|報告)?セグメント|"
    r"(?:事業|報告)?セグメント[はが]単一|"
    r"[1１一]つの(?:事業|報告)?セグメント|"
    r"単一の事業(?!年度|期間)(?:のみ|だけ|であります|である|として)|"
    r"(?:事業|報告)?セグメントは[1１一]つ(?=[でとにの、。]|だけ|のみ|$)|"
    r"複数の(?:事業)?セグメントを有しておりません|"
    r"複数の(?:事業)?セグメントを有していない|"
    r"(?:事業|報告)?セグメントは[「『][^」』]+[」』]のみ|"
    r"(?:事業|報告)?セグメントは[^、。]{0,24}のみ"
    r"(?=であります|である|です|であり)|"
    r"(?:事業|報告)?セグメントは[^、。]{0,24}のみとなるため|"
    r"(?:事業|報告)?セグメントが[1１一]つであるため|"
    r"(?:事業|報告)?セグメントは[^、。]{0,24}単一|"
    r"区分すべき[^、。]{0,12}セグメントが存在しない")
# 複数セグメント・複数事業であることの肯定文。単一の言及と
# 同文にあれば立てない。「複数のセグメントとなっております」の
# ような現在・結果の述語も複数の肯定として見る（過去形の複数
# 言及は現在の単一を否定しないため、述語は現在・結果形に限る）。
# 対象はセグメントに限らず事業一般（複数の事業を営んでおります
# 等）も同じ。「実際は複数の…」の実態の肯定も同じ
_SINGLE_MULTIPLE_RE = re.compile(
    r"(?:セグメント|事業)[はが][^。]{0,12}複数"
    r"|複数の(?:事業|報告)?(?:セグメント|事業)を"
    r"(?:有して|営んで|行って|展開して|持って)"
    r"(?:おります|います|いる|おり(?!ません))"
    r"|複数の(?:事業|報告)?(?:セグメント|事業)(?:と|に)"
    r"(?:なっております|なっています|なっている|となっております|"
    r"なります|となります|なりました|となりました)"
    r"|複数の(?:事業|報告)?(?:セグメント|事業)"
    r"(?:であります|である|です)(?![が、])"
    r"|実際(?:は|には|のところ)[^。]{0,20}複数")
# 言及の直後の述語の否定形。「有しておりません」「存在しない」の
# ように否定自体が単一の言及である形は言及パターン側に含まれる
# ため、否定判定は言及の終わりより後だけを見る（「有していない
# わけではありません」の二重否定は後側で落ちる）。否定形は言い回し
# の列挙でなく一般形で見る: ない・ません・なく系、「ず」形
# （言い切れず・当たらず・認められず等）、「ぬ」形、「とは違／異な」
# 系。肯定の慣用形（違いない・変わりない等）は否定として数えない
_SINGLE_NEGATION_RE = re.compile(
    r"ない|なかっ|なけれ|ません|じゃない|なく|"
    r"[ぁ-ん]ず(?=[、。にで一-龥]|$)|非ず|"
    r"[ぁ-ん]ぬ(?=[、。一-龥]|$)|まい(?=[、。]|$)|"
    r"とは違|とは異な|非該当|言い難|いい難|言いがた|いいがた")
_SINGLE_AFFIRMATIVE_IDIOM_RE = re.compile(
    r"(?:間違い|違い|疑い|変わり|相違|もれ)"
    r"(?:ない|ありません|ございません|なく)|少なく|"
    r"かならず|とりあえず|まず")
# 単一と立てるのは、言及を含む節が現在肯定の正規形に厳密に
# 一致する場合だけである（fail-closed）。正規形は、節の冒頭が
# 当社・当期等の自社／現在の主題、事業名の「の」、空のいずれか
# で、言及の直後が現在形の肯定述語で閉じ、後続節がある場合は
# 記載省略・開示・多岐等の限定された形だけである。否定・未来・
# 条件等の標識が「無い」ことを根拠に立てる方式は言い換えで
# 破れるため採らない。正規形に一致しない文は理由コードつきで
# 止まる（無音の誤判定より過剰停止を優先する）。実在書類の
# 正規形（当社は1つのセグメント、すなわち…事業活動を行って
# います／報告セグメントは○○事業単一となっています／
# 飲食事業の単一セグメントとなっております／区分すべき
# セグメントが存在しないため…等）はこの形に含める
_SINGLE_CLAUSE_PREFIX_RE = re.compile(
    r"^(?:"
    # 自社・現在の主題（当期も当社は、等を含む）
    r"(?:(?:当期|当年度|当連結会計年度|当事業年度|当会計期間|"
    r"本年度|今年度|今期|現在)(?:は|も|においては|では)?)?"
    r"(?:当(?:社グループ|社|グループ|行|金庫|組合|法人|財団|機構)"
    r"(?:は|が|も|については|に関しては|におきましては)|"
    r"当(?:社グループ|社|グループ)の(?:報告|事業)?|"
    r"当(?:期|年度|連結会計年度|事業年度|会計期間)"
    r"(?:は|も|においては|では|については|に関しては|より|から))|"
    # 対比・比較の後に自社／現在が来る形
    r"[^、。]{1,24}と異なり当(?:社グループ|社)(?:は|が)|"
    r"[^、。]{1,24}(?:と比較し|と比較して|と同様に|に引き続き)"
    r"当期(?:は|も)(?:当(?:社グループ|社)(?:は|が))?|"
    # 現在まで続く起点
    r"(?:創業当初|設立当初|当初|従来|以前)から"
    r"(?:当(?:社グループ|社)(?:は|が))?|"
    # 事業名の「の」（飲食事業の単一セグメント等）。自社主題の
    # 後に事業名が続く形（当社グループは衣料品販売事業の単一
    # セグメントであるため…）も同じ正規形である
    r"(?:当(?:社グループ|社|グループ)(?:は|が))?"
    r"[^、。はがをにへとで]{1,30}事業の|"
    # 変更の発効時点＋引用事業名（従来2つを報告セグメントとして
    # おりましたが、前連結会計年度末より『医薬事業』の単一
    # セグメントに変更しております）。引用内は「の」を含まない
    # 事業名に限る（他者の所有格を事業名と誤認しない）
    r"(?:(?:前|当)(?:連結)?(?:会計年度|事業年度|年度|期)"
    r"(?:末)?(?:より|から)|当期(?:より|から))"
    r"(?:[「『][^」』、。の]{1,30}事業[」』]の)?|"
    r"[「『][^」』、。の]{1,30}事業[」』]の|"
    r")$")
# 言及より前の節にある仮定・条件の標識。前の節が仮定・条件で
# あれば、言及の節が正規形でも現在の肯定ではない
_SINGLE_PRIOR_HYPOTHETICAL_RE = re.compile(
    r"^(?:仮に|もしも|もし|仮定|想定|前提|条件)|"
    r"(?:仮定|想定|前提|条件)(?:として|では|において|のもと|上は)|"
    r"場合(?:には|は|においては|にあっては|に限り)?$|"
    r"(?:であれば|ならば|とすれば|とすると)$")
# 言及より前の節が現在でない期間の主題・開始点である形。
# 期間表現は相対標識＋期間名詞の構造で見る。譲歩の節
# （前期は複数の事業を営んでおりましたが、）の後に現在の主題
# の節が来る場合は現在の言及として見るため除く
_SINGLE_PRIOR_NONCURRENT_RE = re.compile(
    r"^(?:(?:前々|前|昨|一昨|来|次|翌|明)(?:連結)?"
    r"(?:会計年度|事業年度|会計期間|年度|四半期|中間期|期|年|月)?"
    r"|過年度|過去の[^、。]{0,12}|将来の[^、。]{0,12}|"
    r"今後の[^、。]{0,12}|次の[^、。]{0,12}|来る[^、。]{0,12}|"
    r"従来|以前|旧来|昔|かつて|(?:創業|設立)?当初|初期|将来|今後|数[年月期]後|"
    r"(?:数|\d+|[一二三四五六七八九十]+)[年月期](?:前|後))"
    r"(?:の[^、。]{0,16})?"
    r"(?:については|に関しては|につきましては|におきましては|"
    r"は|においては|には|では|も|から|以降|より|に|末は|"
    r"末には|末時点では|時点では|の頃は|の体制では)?$")
# 言及より前の節が他者の主題だけである形（親会社については、
# 単一…等）。言及の節に自社／事業名の接頭辞があっても、前節の
# 主題が他者・非現在なら現在の肯定ではないため、接頭辞の有無に
# よらず止める。自社／現在／セグメント開示そのものの主題は除く
_SINGLE_PRIOR_OTHER_RE = re.compile(
    r"^[^、。]{1,40}(?:については|に関しては|につきましては|"
    r"におきましては|においては|では|において|は)$")
_SINGLE_SELF_MARK_RE = re.compile(
    r"当(?:社グループ|社|グループ|行|金庫|組合|法人|財団|機構)|"
    r"当期|当年度|現在")
_SINGLE_PRIOR_ALLOWED_RE = re.compile(
    r"^(?:(?:報告|事業)?セグメント(?:情報|に関する情報|の開示|"
    r"開示|情報の記載|の記載)?|セグメント情報(?:の記載)?)"
    r"(?:については|に関しては|につきましては|は)$")
# 事業名接頭辞の中の組織の所有格（他社の飲食事業の等）。所有者が
# 自社の正規形そのものでない組織名詞＋「の」は、事業名の一部では
# なく他者の主題である（これらの付帯事業の・物流機器の製造事業の
# ような事業名内部の「の」とは所有者の形で区別する）
_SINGLE_ORG_POSSESSIVE_RE = re.compile(
    r"([^、。はがをにへとで]{1,16}?"
    r"(?:会社|社|グループ|法人|組合|金庫|財団|機構|団体|企業|"
    r"業界|取引先|競合|相手方|顧客))の")
_SINGLE_SELF_POSSESSOR_RE = re.compile(
    r"^当(?:社グループ|社|グループ|行|金庫|組合|法人|財団|機構)$")
# 言及直後の現在形肯定述語。述語の直後は文末か、限定された
# 後続節（_SINGLE_CONTINUATION_RE）でなければならない。
# 「であることを前提」「であるか否か」「である旨」「であると
# 考え」「である可能性」「を維持」「のまま」「体制」等、述語が
# 名詞化・疑問化・推量化する形は肯定述語として閉じていない
_SINGLE_PREDICATE_RE = re.compile(
    r"^(?:でないわけではありません|でないわけではない|"
    r"に違いありません|に違いない|"
    r"となっております|となっています|となっており|"
    r"となりました|になりました|"
    r"として(?:取り扱って|扱って|開示して|報告して|記載して|"
    r"事業を営んで|運営して|展開して)?おります|"
    r"と(?:判断|認識)しております|"
    r"から構成されて(?:おります|います)|"
    r"で構成されております|"
    r"で(?:事業を展開して|事業を営んで|運営して)おります|"
    r"だけです|だけである|だけであり|"
    r"のみであります|のみである|のみであり|のみです|"
    r"(?:に|へ)変更(?:しております|しています|いたしました|"
    r"しました)|"
    r"であるものの|であります|でありながら|であり|である|"
    r"です|だ|とはいえ)")
# 理由の述語は記載省略等の後続節が続く場合だけ肯定である
_SINGLE_REASON_RE = re.compile(
    r"^(?:であるため|のため|となるため|から発生しているため|"
    r"で組織されているため|でありますので|でありますから|"
    r"でありますことから|であることから|であるので|であるから|"
    r"である為|ですので|ですから)")
# 後続節の限定形: 記載省略・開示、すなわち事業活動、多岐。
# 複数事業の肯定（3つの事業を営んでおります等）はこの形に
# 一致しないため立てない
_SINGLE_CONTINUATION_RE = re.compile(
    r"^(?:(?:が|ものの|とはいえ|ため)?、?[^、。こと旨]*?"
    r"(?:記載|開示|表示)(?:を|は)?"
    r"(?:省略しております|省略しています|省略いたしております|"
    r"しておりません|いたしません|行っておりません|"
    r"しております|しています|いたしております)|"
    r"、すなわち[^。]*事業活動を行って(?:います|おります|いる)|"
    r"(?:が|ものの|とはいえ)?、?[^、。]*多岐にわた"
    r"(?:ります|っております))$")
# 後続節・言及内部の複数肯定の標識
_SINGLE_PLURALITY_RE = re.compile(
    r"複数|(?:[2-9２-９]|[二三四五六七八九十]+)つ(?:の|に)|"
    r"事業部門|部門を有|区分して|区分され|分かれて|"
    r"セグメント数は|セグメントは(?:[2-9]|[二三四五])")
# 言及自体が述語で閉じている形（有しておりません・存在しない・
# のみとなるため・であるため・のみ・だけ等で終わる言及）は
# 直後が文末か限定された後続節なら肯定である
_SINGLE_CLOSED_MENTION_RE = re.compile(
    r"(?:有しておりません|有していない|存在しない|のみとなるため|"
    r"であるため|であります|である|として|のみ|だけ)$")


def _single_segment_mentioned(text):
    """単一セグメントの現在肯定の言及か。正規形の場合だけ立てる。"""
    for sentence in re.split(r"。", text or ""):
        if not sentence:
            continue
        clauses = sentence.split("、")
        # 節ごとの開始位置
        starts = []
        pos = 0
        for clause in clauses:
            starts.append(pos)
            pos += len(clause) + 1
        for match in _SINGLE_RE.finditer(sentence):
            if match.start() and sentence[match.start() - 1] == "非":
                continue
            before = sentence[:match.start()]
            # 引用の中の言及は現在の肯定ではない
            if before.count("「") > before.count("」") or \
                    before.count("『") > before.count("』"):
                continue
            # 言及内部に未来・仮定・複数等の標識がある形は除く
            # （複数のセグメントを有しておりません自体は除く）
            mention = match.group(0)
            if "有して" not in mention and \
                    _SINGLE_PLURALITY_RE.search(mention):
                continue
            if re.search(r"将来|今後|場合|仮定|前提|予定|見込|"
                         r"検討|来期|前期|他社", mention):
                continue
            ci = max(i for i, st in enumerate(starts)
                     if st <= match.start())
            clause_prefix = sentence[starts[ci]:match.start()]
            if not _SINGLE_CLAUSE_PREFIX_RE.match(clause_prefix):
                continue
            # 前の節: 仮定・条件、現在でない期間、他者の主題
            prior = clauses[:ci]
            if any(_SINGLE_PRIOR_HYPOTHETICAL_RE.search(c)
                   for c in prior):
                continue
            current_clause = bool(re.search(
                r"当期|当年度|現在|当社|当グループ", clause_prefix)
                or re.match(
                    r"(?:前|当)(?:連結)?(?:会計年度|事業年度|年度|期)"
                    r"(?:末)?(?:より|から)", clause_prefix))
            # 事業名接頭辞（○○事業の単一…）は、所有格が他者の
            # 組織である形と、事業名内部に「の」を含みながら自社の
            # 主題が文中に確立していない形では立てない。素の事業名
            # （飲食事業の）と、自社主題の節に続く事業名内部の「の」
            # （当社グループは、これらの付帯事業の単一…）は正規形
            if clause_prefix.endswith("事業の"):
                org = _SINGLE_ORG_POSSESSIVE_RE.search(clause_prefix)
                head_possessor = re.match(
                    r"^([^、。はがをにへとでの]{1,16})の",
                    clause_prefix)
                if head_possessor and re.search(
                        r"(?:会社|社|グループ|法人|組合|金庫|財団|"
                        r"機構|団体|企業|業界|取引先|競合|相手方|"
                        r"顧客)$", head_possessor.group(1)) and not \
                        _SINGLE_SELF_POSSESSOR_RE.match(
                            head_possessor.group(1)):
                    continue
                if org and not _SINGLE_SELF_POSSESSOR_RE.match(
                        org.group(1)):
                    continue
                inner = clause_prefix[:-len("事業の")]
                if "の" in inner and not _SINGLE_SELF_MARK_RE.search(
                        clause_prefix) and not any(
                        _SINGLE_SELF_MARK_RE.search(c) for c in prior):
                    continue
            blocked = False
            for c in prior:
                if c in ("なお", "また", "加えて"):
                    continue
                # 前の節の複数肯定は、過去の譲歩＋現在の主題の
                # 場合だけ現在の単一と両立する
                if _SINGLE_PLURALITY_RE.search(c) and not (
                        current_clause and re.search(
                            r"おりました|でありました|でした|"
                            r"であった", c)):
                    blocked = True
                if _SINGLE_PRIOR_NONCURRENT_RE.match(c) and not (
                        current_clause and
                        c.endswith(("が", "ものの", "けれども"))):
                    blocked = True
                elif _SINGLE_PRIOR_OTHER_RE.match(c) and (
                        re.search(r"親会社|子会社|関連会社|他社|競合|"
                                  r"取引先|業界|相手方|顧客", c)
                        or not _SINGLE_SELF_MARK_RE.search(c)) and not \
                        _SINGLE_PRIOR_ALLOWED_RE.match(c):
                    blocked = True
            if blocked:
                continue
            tail = sentence[match.end():]
            # 言い換えの後続節（、すなわち○○において事業活動を
            # 行っています）は限定された後続節として肯定である
            if tail.startswith("、すなわち") and \
                    _SINGLE_CONTINUATION_RE.match(tail) and not \
                    _SINGLE_PLURALITY_RE.search(tail):
                return True
            reason = _SINGLE_REASON_RE.match(tail)
            if reason:
                rest = tail[reason.end():]
                if _SINGLE_CONTINUATION_RE.match(rest) and not \
                        _SINGLE_PLURALITY_RE.search(rest):
                    return True
                continue
            pred = _SINGLE_PREDICATE_RE.match(tail)
            if pred:
                rest = tail[pred.end():]
                if (not rest or
                        _SINGLE_CONTINUATION_RE.match(rest)) and \
                        not _SINGLE_PLURALITY_RE.search(rest):
                    return True
                continue
            if _SINGLE_CLOSED_MENTION_RE.search(mention):
                if (not tail or
                        _SINGLE_CONTINUATION_RE.match(tail)) and \
                        not _SINGLE_PLURALITY_RE.search(tail):
                    return True
    return False


_NON_SEGMENT_CONTEXT_RE = re.compile(
    r"地域別(?!セグメント)|製品別|商品別|主要な顧客|主要顧客|"
    r"所在地別(?!セグメント)|仕向地別|製品カテゴリ[ー]?別|"
    r"売上収益の分解|収益の分解|サービスに関する情報|サービス別|"
    r"製品及びサービスに関する情報|製品に関する情報|"
    r"製品及びサービスご|製品ごとの|"
    r"地域に関する情報|地域ごと|主要な地域|"
    r"顧客との契約から生じる収益の分解")
_PERCENT_RE = re.compile(r"^[△▲-]?\s*[\d,]+(?:\.\d+)?\s*[%％]$")
_DECIMAL_RE = re.compile(r"^[△▲-]?\s*[\d,]+\.\d+$")
_UNIT_SUFFIX_RE = re.compile(
    r"^(.*?)\s*(百万円|千円|億円|十億円|円)$")
_ERA_OFFSET = {"平成": 1988, "令和": 2018, "昭和": 1925}


def _era_year(era, n):
    return _ERA_OFFSET[era] + int(n)


def _period_token(text):
    """年度・年月期・和暦の期間表示を比較可能なトークンにする。

    ("year", 開始年) は「2014年度」「平成26年度」、
    ("year_end", 終了年) は「2015年3月期」「平成27年3月31日現在」。
    """
    t = tb.norm(text or "")
    m = re.match(r"(\d{4})年度(?:及び\d{4}年\d{1,2}月\d{1,2}日現在)?"
                 r"(?:\s*[（(][^）)]*[）)])?\s*$", t)
    if m:
        return ("year", int(m.group(1)))
    m = re.match(r"(\d{4})年度及び", t)
    if m:
        return ("year", int(m.group(1)))
    m = re.fullmatch(r"(\d{4})年\d{1,2}月(?:期|期現在|現在)?", t)
    if m:
        return ("year_end", int(m.group(1)))
    m = re.fullmatch(r"(\d{4})年\d{1,2}月\d{1,2}日(?:現在)?", t)
    if m:
        return ("year_end", int(m.group(1)))
    m = re.fullmatch(r"(平成|令和|昭和)(\d+)年度", t)
    if m:
        return ("year", _era_year(m.group(1), m.group(2)))
    m = re.fullmatch(r"(平成|令和|昭和)(\d+)年\d{1,2}月"
                     r"(?:期|期現在|現在)?", t)
    if m:
        return ("year_end", _era_year(m.group(1), m.group(2)))
    m = re.fullmatch(r"(平成|令和|昭和)(\d+)年\d{1,2}月\d{1,2}日"
                     r"(?:現在)?", t)
    if m:
        return ("year_end", _era_year(m.group(1), m.group(2)))
    return None


def _period_date_key(text):
    """期間列ラベルの新旧判定キー（年月日・年度・年月期・和暦）。"""
    t = tb.norm(text or "")
    m = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日", t)
    if m:
        return tuple(int(x) for x in m.groups())
    m = re.search(r"(平成|令和|昭和)(\d+)年(\d{1,2})月(\d{1,2})日", t)
    if m:
        return (_era_year(m.group(1), m.group(2)),
                int(m.group(3)), int(m.group(4)))
    m = re.search(r"(\d{4})年(\d{1,2})月期", t)
    if m:
        return (int(m.group(1)), int(m.group(2)), 1)
    m = re.search(r"(平成|令和|昭和)(\d+)年(\d{1,2})月期", t)
    if m:
        return (_era_year(m.group(1), m.group(2)),
                int(m.group(3)), 1)
    m = re.search(r"(\d{4})年度", t)
    if m:
        return (int(m.group(1)), 1, 1)
    m = re.search(r"(平成|令和|昭和)(\d+)年度", t)
    if m:
        return (_era_year(m.group(1), m.group(2)), 1, 1)
    return None


def unit_declaration(text):
    """文字列全体が単位宣言（（単位：百万円）等）なら円換算係数を返す。"""
    m = re.fullmatch(_BRACKET_OPEN + r"?\s*単位\s*[:：]?\s*"
                     r"([^\s）)］\]」』〉》〕｝}\u3011\u3017\u3019"
                     r"\u301b\u301e\u301f＞»›]+)\s*" + _BRACKET_CLOSE + r"?",
                     tb.norm(text or ""))
    if m and m.group(1) in tb.UNITS:
        return tb.UNITS[m.group(1)]
    return None


def unit_declaration_any(text):
    """単位宣言を (種別, 値) で返す。円以外も継承対象にする。

    円は ("yen", 係数)、件数・株式等は ("count", 単位名)、
    割合は ("percent", 単位名)、外貨は ("foreign", 単位名)。
    """
    t = tb.norm(text or "")
    m = re.fullmatch(_BRACKET_OPEN + r"?\s*単位\s*[:：]?\s*"
                     r"([^\s）)］\]」』〉》〕｝}\u3011\u3017\u3019"
                     r"\u301b\u301e\u301f＞»›]+)\s*" + _BRACKET_CLOSE + r"?", t)
    if not m:
        m = re.fullmatch(_BRACKET_OPEN
                         + r"(百万円|千円|億円|十億円|円|千株|株|"
                         r"株式数|％|%|倍|年|件|名|人|社|個)"
                         + _BRACKET_CLOSE, t)
    if not m:
        return None
    u = m.group(1)
    if u in tb.UNITS:
        return ("yen", tb.UNITS[u])
    if u in ("％", "%"):
        return ("percent", u)
    if re.search(r"ドル|ユーロ|ポンド|元|ウォン|バーツ|ルピー|"
                 r"フラン|ペソ|レアル|ルーブル|クローネ|クローナ|"
                 r"シリング|ディナール|リンギット|ルピア|通貨", u):
        return ("foreign", u)
    return ("count", u)


def period_heading(text):
    """見出し段落が単一期間（前／当）の宣言なら期間番号を返す。

    文（句点・「ます／です」終わり、比較の叙述）は期間宣言ではない。
    「前連結会計年度と比較しております。」のような文で後続表の
    期間を推測しないため、見出しらしい形だけを受ける。
    """
    t = tb.norm(text or "")
    # 「当連結会計年度（自 … 至 …）における報告セグメントごとの
    # 実績は以下の通りです。」は文頭で期間を宣言する形だけ受ける
    m = re.match(r"^(前|当)(?:連結)?(?:会計年度|事業年度)"
                 r"[（(]自.+?至.+?[）)]における", t)
    if m:
        return {"当": 0, "前": 1}[m.group(1)]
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
    t = tb.norm(text or "").translate(str.maketrans(
        "ＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺ",
        "ABCDEFGHIJKLMNOPQRSTUVWXYZ"))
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
        if g is None:
            continue
        if i == 7:      # 全角英字1文字（Ｒ セグメント情報等）
            return ("letter", ord(g))
        if i == 8:      # 丸数字（⑱ セグメント情報等）
            return ("paren", ord(g) - ord("①") + 1)
        if not g.isdigit():
            return g
        # 年度見出し（2014年度及び…）は節見出しではない。節を切ると
        # セグメント表が節外に出るため、期間宣言として別に読む
        if 1900 <= int(g) <= 2099 and rest.startswith("年"):
            return False
        # （1）形式は節内の列挙であることが多いため区別する
        return ("paren", int(g)) if i == 3 else int(g)
    return False


def _tag(node):
    return str(node.tag).rsplit("}", 1)[-1].lower()


def _direct_rows(tbl):
    """表自身の行（入れ子表の行を含まない）。"""
    rows = []
    for tr in tbl.iter():
        if _tag(tr) != "tr":
            continue
        node = tr.getparent()
        while node is not None and _tag(node) != "table":
            node = node.getparent()
        if node is tbl:
            rows.append(tr)
    return rows


def _direct_cells(tr):
    return [c for c in tr if _tag(c) in ("td", "th")]


def _has_nested_table(cell):
    return any(_tag(n) == "table" for n in cell.iter()
               if n is not cell)


def _is_layout_table(tbl):
    """本文と実表を入れるレイアウト表か。

    1セル行が大半で、そのセルに本文と入れ子表が入る形だけを
    平坦化する。複数セル行の各セルに1列の入れ子表が入る形は
    実表として保持し、_grid で行を展開する。
    """
    rows = _direct_rows(tbl)
    if not rows:
        return False
    nested = [c for r in rows for c in _direct_cells(r)
              if _has_nested_table(c)]
    if not nested:
        return False
    if any(sum(1 for c in _direct_cells(r)
               if _has_nested_table(c)) >= 2 for r in rows):
        return False
    single = sum(1 for r in rows if len(_direct_cells(r)) <= 1)
    if single * 5 >= len(rows) * 4:
        return True
    # 摘要列＋本文列のように、入れ子が同じ列に並び他列が短い
    # ラベルだけの形もレイアウトである
    cols = set()
    for r in rows:
        for j, c in enumerate(_direct_cells(r)):
            if _has_nested_table(c):
                cols.add(j)
    if len(cols) == 1:
        j0 = cols.pop()
        others = [tb.norm("".join(c.itertext()))
                  for r in rows for j, c in enumerate(_direct_cells(r))
                  if j != j0]
        if all(len(t) <= 20 for t in others):
            return True
    return False


def _items(el):
    """ブロックを文書順の項目列にする。

    表を含む要素は再帰して中の見出し・単位・期間の文も項目化する
    （見出しと表が同じ div にある形で節切りを失わないため）。
    レイアウト表は平坦化し、セル内の本文と実表を文書順に出す。
    戻り値: [("text", 文字列) | ("table", table要素), ...]
    """
    out = []

    def add_text(t):
        t = tb.norm(t or "")
        if t:
            out.append(("text", t))

    def walk_table(tbl):
        rows = _direct_rows(tbl)
        cells = [_direct_cells(r) for r in rows]
        # 摘要列だけの本文表（見出しと段落が1セルに入る形）は
        # 表ではなく本文として平坦化する
        if rows and all(len(c) == 1 for c in cells) and \
                not any(_has_nested_table(c[0]) for c in cells):
            texts = [tb.norm("".join(c[0].itertext())) for c in cells]
            if texts and (texts[0] == "摘要" or
                          max(len(t) for t in texts) > 200) and \
                    not any(_is_data_row([t]) for t in texts):
                for c in cells:
                    walk(c[0])
                return
        if not _is_layout_table(tbl):
            out.append(("table", tbl))
            return
        for tr in _direct_rows(tbl):
            for cell in _direct_cells(tr):
                walk(cell)

    def walk(node, is_root=False):
        if not is_root and _tag(node) == "table":
            walk_table(node)
            return
        children = list(node)
        block = is_root or any(
            _tag(ch) in ("p", "div", "table", "ul", "ol", "li",
                         "h1", "h2", "h3", "h4", "section")
            for ch in children)
        if not block:
            add_text("".join(node.itertext()))
            return
        add_text(node.text)
        for ch in children:
            walk(ch)
            add_text(ch.tail)

    walk(el, is_root=True)
    return out


@lru_cache(maxsize=200000)
def _cell_value(raw):
    """セル文字列を型付き値にする。

    戻り値: (kind, value)。kind は amount（表示単位の整数）/ percent /
    decimal / count / text / empty。金額として読めるのは通常の
    金額セル形（素の数値・単位つき数値・注記参照つき等）の
    許可形だけとし、数字や単位核を含む許可形外のセルは
    修飾の言い換え・区切り・括弧種・通貨の種類によらず
    ("bad", raw) で止める（fail-closed）。日付・期間・範囲・
    見出し形は単一数値ではないため文字列として保持する。
    """
    t = unicodedata.normalize("NFKC", tb.norm(raw or ""))
    t = re.sub(r"[\u200b-\u200d\ufeff\u2060\u00ad\ufe00-\ufe0f]",
               "", t)
    if t in ("", "―", "—", "-", "–", "‐", "−", "ー"):
        return ("empty", None)
    # 金額の前の注記参照（(注3)229,941・※3 1,234等）は落とす
    t = re.sub(r"^(?:\(注\d*\)|※\d*)\s*(?=[△▲-]?\d)", "", t)
    # 単一数値でない通常形（注記参照・範囲・括弧付き割合・
    # 日付・期間・見出し）は文字列として保持する
    if re.fullmatch(r"\(\d{1,2}\)(?:[,、]\(\d{1,2}\))?|\d+\)|"
                    r"\(\d{1,2}(?:,\d{1,2})+\)", t) or \
            re.fullmatch(r"[△▲-]?\s*[\d,]+(?:\.\d+)?\s*[%円倍]?\s*"
                         r"[-~]\s*[\d,]+(?:\.\d+)?\s*[%円倍]?|"
                         r"[~]\s*[\d,]+(?:\.\d+)?\s*[%円]?|"
                         r"[\d,]+(?:\.\d+)?\s*[%円]?\s*[~]", t) or \
            re.fullmatch(r"\(\s*[\d,]+(?:\.\d+)?\s*[%倍]\s*\)|"
                         r"\([\d,]+\.\d+\)", t) or \
            re.fullmatch(r"(?:平成|令和|昭和)?\d+年(?:\d+月"
                         r"(?:\d+日)?)?(?:期|度|末|現在)?|"
                         r"\d{4}/\d{1,2}/\d{1,2}|第\d+(?:期|四半期)|"
                         r"\d+(?:ヶ月|ヵ月|カ月|週間|四半期)(?:間)?|"
                         r"(?:IFRS|IAS|IFRIC)第\d+号|第\d+号", t) or \
            re.fullmatch(r"\d+株当たり[一-龥ぁ-んァ-ヶー]*"
                         r"(?:\([^()]*\))?", t) or \
            re.fullmatch(r"[^\d()]+(?:\([^()]*\))?", t) and \
            not re.search(r"百万円|千円|億円|十億円", t):
        return ("text", t)
    if re.fullmatch(r"[^\d()]+\([^()]*\)|\([^()]*\)", t) or \
            re.fullmatch(r"(?:単位|金額単位|表示単位|金額)[:：].+|"
                         r".*\(自.*至.*\)", t):
        # 見出し形（金額（百万円）・面積（㎡）・期間括弧等）
        return ("text", t)
    # 主値＋括弧注記（100(注)・100(間接所有)・40,000 (40,000)等）。
    # 括弧内は注記参照・内数・単一かなの許可形だけを通す
    m = re.fullmatch(r"(.+?)\s*\((注\d*|※\d*|間接所有|"
                     r"[\d,]+(?:\.\d+)?%?|[ぁ-んァ-ヶ])\)", t)
    if m and not t.startswith("("):
        inner = _cell_value(m.group(1))
        if inner[0] in ("amount", "amount_unit", "percent",
                        "decimal", "count"):
            return inner
        return ("bad", raw)
    # 1株当たり金額・円銭表記
    m = re.fullmatch(r"([△▲-]?[\d,]+(?:\.\d+)?)\s*円\s*/\s*株", t)
    if m:
        neg = m.group(1)[0] in "△▲-"
        num = float(re.sub(r"[^\d.]", "", m.group(1)))
        return ("decimal", -num if neg else num)
    m = re.fullmatch(r"([△▲-]?[\d,]+)円(\d{1,2})銭", t)
    if m:
        neg = m.group(1)[0] in "△▲-"
        num = int(m.group(1).lstrip("△▲-").replace(",", "")) \
            + int(m.group(2)) / 100
        return ("decimal", -num if neg else num)
    # 単位が前に置かれる形（百万円 460）
    m = re.fullmatch(r"(百万円|千円|億円|十億円|円)\s+"
                     r"([△▲-]?[\d,]+)", t)
    if m:
        return ("amount_unit",
                (tb.parse_amount(m.group(2)), tb.UNITS[m.group(1)]))
    # 単位つき金額。ラベル前置は通常の金額名詞だけを通す
    m = re.fullmatch(r"(?:資本金|売上高|現金|普通配当)?\s*"
                     r"([△▲]?[\d,]+(?:\.\d+)?)"
                     r"(百万円|千円|億円|十億円|円)", t)
    if m:
        body, unit = m.group(1), tb.UNITS[m.group(2)]
        if "." in body:
            neg = body[0] in "△▲"
            num = float(re.sub(r"[^\d.]", "", body))
            num = -num if neg else num
            return ("decimal", num) if unit == 1 else \
                ("amount_unit", (num, unit))
        return ("amount_unit", (tb.parse_amount(body), unit))
    # 素の数値・割合・小数・件数
    if re.fullmatch(r"[△▲-]?[\d,]+|\([\d,]+\)", t):
        v = tb.parse_amount(t)
        return ("amount", v) if v is not None else ("empty", None)
    if _PERCENT_RE.match(t):
        neg = t[0] in "△▲-"
        num = float(re.sub(r"[^\d.]", "", t))
        return ("percent", -num if neg else num)
    if _DECIMAL_RE.match(t):
        neg = t[0] in "△▲-"
        num = float(re.sub(r"[^\d.]", "", t))
        return ("decimal", -num if neg else num)
    m = re.fullmatch(r"([△▲-]?[\d,]+(?:\.\d+)?)\s*"
                     r"(千株|株|名|件|人|社|個|倍|年)", t)
    if m:
        if "." not in m.group(1):
            v = tb.parse_amount(m.group(1))
            return ("count", v * 1000 if m.group(2) == "千株" else v)
        neg = t[0] in "△▲-"
        num = float(re.sub(r"[^\d.]", "", m.group(1)))
        return ("decimal", -num if neg else num)
    # 許可形外で数字・単位核を含むセルは推測で読まず止める。
    # 通貨セル・修飾セル・区切りや括弧を挟んだ形もここで止まる
    if re.search(r"\d|百万円|千円|億円|十億円", t):
        return ("bad", raw)
    return ("text", t)



def _cell_lines(cell):
    """セルの行リスト（p・br・入れ子表の行で区切る）。

    1セルに複数行の値が積まれた様式を、行の対応を保って展開する
    ために使う。空行も位置情報として残す（末尾の空行だけ落とす）。
    """
    nested = [n for n in cell.iter()
               if n is not cell and _tag(n) == "table"]
    if nested:
        lines = []
        for tbl in nested:
            for tr in _direct_rows(tbl):
                lines.append(tb.norm(" ".join(
                    tb.norm("".join(c.itertext()))
                    for c in _direct_cells(tr))))
        while lines and not lines[-1]:
            lines.pop()
        return lines or [""]
    lines = [""]

    def add(t):
        if t:
            lines[-1] += t

    def walk(node):
        if _tag(node) == "br":
            lines.append("")
            return
        block = _tag(node) in ("p", "div", "li")
        if block and lines[-1].strip():
            lines.append("")
        add(node.text or "")
        for ch in node:
            walk(ch)
            add(ch.tail or "")
        if block:
            lines.append("")

    add(cell.text or "")
    for ch in cell:
        walk(ch)
        add(ch.tail or "")
    lines = [tb.norm(x) for x in lines]
    while lines and not lines[-1]:
        lines.pop()
    return lines or [""]


def _grid(tbl):
    """表を文字列グリッドにし、全空の行・列（間隔列）を落とす。

    直接の行だけを使い（入れ子表の行を混ぜない）、セル内の複数行は
    値列に2件以上の非空行がある場合だけ行へ展開する。rowspan で
    繰り越された値セルは空にする（金額の二重計上を防ぐ。ラベル列は
    繰り越しを残す）。
    """
    grid = []
    carry = {}      # col -> [残り行数, lines]
    for tr in _direct_rows(tbl):
        row = []
        col = 0
        cells = _direct_cells(tr)
        ci = 0
        while ci < len(cells) or col in carry:
            if col in carry:
                rem, lines = carry[col]
                row.append(lines if col == 0 else [""])
                if rem == 1:
                    del carry[col]
                else:
                    carry[col] = [rem - 1, lines]
                col += 1
                continue
            if ci >= len(cells):
                break
            cell = cells[ci]
            ci += 1
            lines = _cell_lines(cell)
            try:
                cs = max(1, int(cell.get("colspan") or 1))
            except ValueError:
                cs = 1
            try:
                rs = max(1, int(cell.get("rowspan") or 1))
            except ValueError:
                rs = 1
            for _ in range(cs):
                row.append(lines)
                if rs > 1:
                    carry[col] = [rs - 1, lines]
                col += 1
        grid.append(row)
    rows = []
    for row in grid:
        if any(sum(1 for x in lines if x) >= 2
               for lines in row[1:]):
            n = max(len(lines) for lines in row)
            for i in range(n):
                rows.append([
                    lines[i] if i < len(lines) else ""
                    for lines in row])
        else:
            rows.append([tb.norm(" ".join(lines)) for lines in row])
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
    kinds = [_cell_value(c)[0] for c in row[1:]]
    # ラベルなし行の bad セルだけではデータ行にしない（単位修飾
    # 見出し行を見出しとして扱い、列側の判定で止めるため）。
    # ラベルつき行の bad セルは金額行の厳格文法で止める
    if any(k in ("amount", "amount_unit", "percent", "decimal")
           or (k == "bad" and row[0])
           or (k == "count" and not re.fullmatch(
               r"(?:19|20)\d{2}年", c or ""))
           for k, c in zip(kinds, row[1:])):
        # 件数セル（5件等）の行はデータ行。ただし「2015年」の
        # ような4桁年の見出しセルは件数ではない
        return True
    # ラベルつき行の括弧数値は括弧負数のデータ行であり、見出し行
    # へ吸収しない（現金 （100）等。注記参照の行はラベルが無い形
    # が通常であり、金額行の取り落としより厳格側に倒す）
    return bool(row[0]) and any(
        re.fullmatch(r"[（(][\d,]+(?:\.\d+)?[）)]", c or "")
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
            # 金額見出し（金額（百万円）等）は、単位が円換算係数
            # として保持される場合だけ列ラベルから落とす。外貨等
            # の保持されない単位（金額（千USD）等）を落とすと、
            # 数値の単位が空文字ラベルに消えてしまうため残す
            amt_unit = tb._amount_header_unit(t)
            if amt_unit is not None and (amt_unit in tb.UNITS or any(
                    isinstance(u, int) for u in label_units([t]))):
                continue
            if unit_declaration_any(t) is not None:
                continue
            parts.append(t)
        # 期間・グループの見出しは列名ではない（他に部分がある場合）
        leaf = [t for t in parts
                if t != "報告セグメント"
                and period_heading(t) is None
                and _period_token(t) is None
                and not re.fullmatch(r"第\d+期|前年度|当年度", t)]
        labels.append(" ".join(leaf or parts))
    return labels


def _inherited_yen(inherited):
    if isinstance(inherited, int):
        return inherited
    if isinstance(inherited, tuple) and inherited[0] == "yen":
        return inherited[1]
    return None


def _pure_unit_declaration(text, header=False):
    """セル全体が単位宣言なら円換算係数を返す。

    ラベルに埋め込まれた宣言（事業A（金額単位：円）等）は表単位
    ではなくラベル単位であり、表の宣言・継承単位を上書きしない。
    括弧単位だけのセル（（百万円）等）は見出し行にある場合だけ
    表宣言とし、データ行の行単位セルを表宣言と誤認しない。
    """
    u = unit_declaration(text)
    if u:
        return u
    t = unicodedata.normalize("NFKC", text or "").replace(" ", "")
    m = re.fullmatch(r"(?:金額単位|表示単位|単位|金額)[:：=は]?"
                     r"([^）)]+)", t)
    if m:
        v = _parse_unit_expr(m.group(1))
        return v if isinstance(v, int) else None
    if not header:
        return None
    v = _parse_unit_expr(t.strip("（()）[]"))
    return v if isinstance(v, int) and (
        t.strip("（()）[]") != t or t in tb.UNITS) else None


def _table_unit(header, rows, inherited):
    """表の金額単位（円換算係数）。特定できなければ None。

    純粋な宣言セル、継承された宣言、見出しラベル単位（単一の
    場合のみ）の順で決める。ラベル埋め込みの単位が表の宣言を
    上書きして他列まで誤換算する形を無くす。
    """
    for i, r in enumerate(header + rows[:2]):
        for c in r:
            u = _pure_unit_declaration(c, header=i < len(header))
            if u:
                return u
    yen = _inherited_yen(inherited)
    if yen:
        return yen
    units = set()
    for r in header:
        for c in r:
            u = tb._amount_header_unit(c)
            if u in tb.UNITS:
                units.add(tb.UNITS[u])
            units |= {x for x in label_units([c])
                      if isinstance(x, int)}
    if len(units) == 1:
        return units.pop()
    return None


def _table_unit_any(header, rows, inherited):
    for r in header + rows[:2]:
        for c in r:
            u = unit_declaration_any(c)
            if u:
                return u
    yen = _table_unit(header, rows, inherited)
    if yen:
        return ("yen", yen)
    return inherited if isinstance(inherited, tuple) else None


# 次元そのものを名乗る見出し名詞（面積・重量・時間等）。単位記号
# の括弧書きが無くても、見出し末尾がこの名詞なら次元宣言列である
_DIMENSION_NOUN_RE = re.compile(
    r"(?:面積|距離|重量|質量|容量|長さ|高さ|幅|厚さ|直径|半径|"
    r"濃度|温度|湿度|密度|粘度|硬度|角度|緯度|経度|"
    r"照度|輝度|光度|光束|光量|騒音|音圧|音量|振動|"
    r"電圧|電流|抵抗|電荷|静電容量|インダクタンス|磁束|"
    r"エネルギー|熱量|仕事量|物質量|トルク|気圧|水圧|油圧|"
    r"加速度|角速度|流量|流速|水量|雨量|排出量|使用量|"
    r"消費量|生産量|販売量|在庫量|数量|発電量|充電量|放電量|"
    r"照射量|線量|放射能|燃費|走行距離|飛行距離|航続距離|"
    r"時間|日数|年数|月数|体積|速度|圧力|電力量|電力|"
    r"周波数|波長|振幅|周期|件数|人数|社数|個数|名数|株数|"
    r"株式数|台数|店舗数|世帯数|戸数|頭数|回数|口数|席数|室数|"
    r"棟数|筆数|本数|枚数|ポイント数|従業員数|オプション数|"
    # 量・度・数・さで終わる見出しは数量・物理量・件数の宣言で
    # あり金額ではない（制度・年度・程度・限度は除く。明るさ・
    # 重さ・速さ等の物理量名詞、歩留まり等の比率名詞を含む）
    r"子会社数|単位数|歩留ま?り|シェア|力|量|数|さ|"
    r"(?<![制年程限])度)$")


def _segment_unit(label_texts, header, rows, inherited, context=None):
    """セグメント表の単位とラベル単位の不一致か。

    戻り値: (unit または None, unit_mismatch か)。表単位は純粋な
    宣言セルと継承宣言で決め、ラベル埋め込みの単位では決めない
    （宣言と食い違うラベル単位を見落とさないため）。宣言が無く
    ラベル単位が単一の円係数ならそれを表単位にする。分母つき・
    他次元・解釈不能のラベル単位は金額総額の表単位と一致しない
    ため unit_mismatch で止める。指標見出し段落（context）の
    単位もラベル単位として検査する。
    """
    if context and ((len(context) <= 40 and "。" not in context)
                    or label_units([context])):
        label_texts = [context, *label_texts]
    units = set()
    for label in label_texts:
        for u in label_units([label]):
            # 百分比（％）・株式数（株）のように次元そのものを
            # 名乗る列・行は金額列とは別次元として変換側で扱う
            # ため、金額の表単位との不一致には数えない。
            # 事業A（％）・体積（㎥）のように金額列のラベルに
            # 他次元が付く形は数えて止める
            if u == "unknown:%" and re.search(
                    r"百分比|百分率|構成比|割合|比率|率|比", label or ""):
                continue
            if isinstance(u, str) and u.startswith("unknown:") and \
                    re.search(r"件数|人数|社数|個数|名数|株式数|株数|"
                              r"従業員数|店舗数|台数|世帯数|戸数|"
                              r"頭数|回数|口数|席数|室数|棟数|筆数|"
                              r"本数|枚数|ポイント数|オプション数|"
                              r"子会社数", label or "") and \
                    _dimension_unit(u[len("unknown:"):]):
                continue
            units.add(u)
    unit = None
    for i, r in enumerate(header + rows[:2]):
        for c in r:
            unit = _pure_unit_declaration(c, header=i < len(header))
            if unit:
                break
        if unit:
            break
    if unit is None:
        unit = _inherited_yen(inherited)
    if unit is None:
        if units:
            if len(units) == 1:
                only = next(iter(units))
                if isinstance(only, int):
                    return only, False
            return None, True
        unit = _table_unit(header, rows, inherited)
    return unit, len(units) > 1 or bool(units) and unit not in units


def _row_unit(label):
    """行ラベルが単位を決める形なら (種別, 係数) を返す。"""
    t = label or ""
    m = re.search(r"[（(](百万円|千円|億円|十億円|円|千株|株|"
                  r"株式数|％|%|倍|年|件|名|人|社|個)[）)]\s*$", t)
    if not m:
        m = re.search(r"\s(百万円|千円|億円|十億円|円|千株|株|％|%)\s*$",
                      t)
    if m:
        u = m.group(1)
        if u in tb.UNITS:
            return ("yen", tb.UNITS[u])
        if u in ("％", "%"):
            return ("percent", 1)
        if u == "千株":
            return ("count", 1000)
        return ("count", 1)
    if re.search(r"株式数|株数|オプション数|子会社数|店舗数|"
                 r"従業員数|人数|件数|社数|個数|名数|ポイント数|"
                 r"普通株式増加数|子会社の数|子会社数|関連会社数|"
                 r"交付する株式数", t):
        return ("count", 1)
    if re.search(r"1株当たり|行使価額|行使価格", t):
        return ("yen", 1)
    if re.search(r"比率|割合|構成比|増加率|減少率|税率|利率|利回り|"
                 r"歩留ま?り|シェア",
                 t):
        return ("percent", 1)
    if _DIMENSION_NOUN_RE.search(
            re.sub(r"[（(][^）)]*[）)]\s*$", "", t)):
        # 物理量・数量の行（明るさ・重さ・件数等）は金額ではなく
        # その次元の数値として保持する
        return ("decimal", 1)
    return None


def _unit_cell(cell, prev=None):
    """単位名だけのセルの単位。〃 は直前の単位を引き継ぐ。"""
    return unit_declaration_any(cell) or (
        ("yen", tb.UNITS[cell]) if cell in tb.UNITS
        else prev if cell == "〃" else None)


def _drop_columns(rows, drop):
    return [[c for j, c in enumerate(r) if j not in drop]
            for r in rows]


def _parse_grid_rows(rows, inherited_unit):
    """注記一般表1表をグリッドとして解釈する。

    戻り値: (table dict または None, 失敗検証名または None,
    単位宣言だけの表ならその単位)
    """
    if not rows:
        return None, None, None
    # 単位だけの表は後続の表への単位宣言として吸収する
    units = {unit_declaration(c) for r in rows for c in r} - {None}
    if len(rows) == 1 and len(units) == 1 and all(
            unit_declaration(c) is not None or not c for c in rows[0]):
        return None, None, units.pop()
    # 単位名だけの列（値の右に百万円等が並ぶ様式）は表単位へ吸収する
    declared = None
    if len(rows[0]) > 2:
        drop = []
        for j in range(1, len(rows[0])):
            cells = [r[j] for r in rows if r[j]]
            vals = [_unit_cell(c, ("ditto", c)) for c in cells]
            if cells and all(vals) and len(set(vals)) == 1:
                drop.append(j)
                declared = vals[0]
        if drop:
            rows = _drop_columns(rows, drop)
            if declared and declared[0] == "yen":
                inherited_unit = declared[1]
            elif declared:
                inherited_unit = declared
    header, data = _split_header(rows)
    # 全列に繰り返される長文見出し行はデータではない
    data = [r for r in data if not (
        len(r) > 1 and len({c for c in r if c}) == 1 and
        _cell_value(r[0])[0] == "text" and
        (len(r[0]) > 30 or "次のとおり" in r[0]))]
    width = len(rows[0])
    labels = _column_labels(header, width)
    unit_any = _table_unit_any(header, rows, inherited_unit)
    unit = _table_unit(header, rows, inherited_unit)
    row_units = [_row_unit(r[0]) for r in data]
    # 行ごとの単位列（（百万円）・（千株）・株等が並ぶ列）を吸収する
    if width > 2:
        for j in range(1, width):
            cells = [r[j] for r in data if r[j]]
            vals = [_unit_cell(c, ("ditto", c)) for c in cells]
            if cells and all(vals) and len(cells) * 2 >= len(data):
                prev_u = None
                for ri, r in enumerate(data):
                    u = _unit_cell(r[j], prev_u)
                    if u:
                        prev_u = u
                        row_units[ri] = (u[0], u[1] if u[0] == "yen"
                                         else 1000 if u[1] == "千株"
                                         else 1)
                data = _drop_columns(data, [j])
                header = _drop_columns(header, [j])
                rows = header + data
                width -= 1
                labels = _column_labels(header, width)
                break
    # 単位つき見出し行（授権株式数（株）等）の単位を後続行へ継承する
    group_unit = None
    for ri, r in enumerate(data):
        if not any(_cell_value(c)[0] in (
                "amount", "amount_unit", "decimal", "percent")
                for c in r[1:]):
            if row_units[ri]:
                group_unit = row_units[ri]
            elif re.search(r"普通株式|株式数", r[0]):
                group_unit = ("count", 1)
        elif row_units[ri] is None and group_unit:
            row_units[ri] = group_unit
    # 大半の行が同じ円単位を持つ表はその単位を表単位にする
    yen_row_units = [u[1] for u in row_units if u and u[0] == "yen"]
    if unit is None and yen_row_units and \
            len(set(yen_row_units)) == 1 and \
            len(yen_row_units) * 2 >= len(data):
        unit = yen_row_units[0]
    # 列の種類: データ行の非空セルの過半が数値なら数値列
    col_kind = []
    col_dim = []        # 列見出しが宣言する次元（％・件・台・トン等）
    amount_guard = []   # 割合・件数過半でも再分類しない金額列か
    decimal_guard = []  # 小数列へも再分類しない金額・残高見出し列か
    for j in range(width):
        kinds = []
        for r in data:
            if not r[j]:
                continue
            k = _cell_value(r[j])[0]
            if k == "text" and re.fullmatch(
                    r"[（(][\d,]+(?:\.\d+)?[）)]", r[j]):
                k = "decimal" if "." in r[j] else "amount"
            kinds.append(k)
        kinds = [k for k in kinds if k != "empty"]
        numeric = sum(1 for k in kinds
                      if k in ("amount", "amount_unit", "percent",
                               "decimal", "bad", "count"))
        header_cells = [r[j] for r in header if j < len(r)]
        header_text = " ".join(header_cells)
        leaf = labels[j]
        # 金額列の宣言は列ラベルだけでなく見出し行全体で見る。
        # 「金額（百万円）」「残高金額（百万円）」のような単位つき
        # 金額見出しは _column_labels が列ラベルから除くため、
        # ラベルだけ見ると金額列であることが消える。見出しに
        # 円単位の宣言（帳簿価額（百万円）等）がある列も金額列。
        # ただし金額構成比（％）のように割合を宣言する見出しは
        # 割合列として扱い、「（単位：百万円）」のような表単位の
        # 宣言セルは列の宣言ではないため除く。小数列への再分類
        # 防止は金額・残高見出しに限る（EPS（円）等の円単位
        # 見出しの小数列は1株当たり金額等の正当な小数表示）
        ratio_leaf = bool(re.search(
            r"割合|比率|構成比|百分比|％|%|(?:率|比)$",
            leaf.rstrip("：:")))
        strong_amount = bool(
            re.search(r"金額|残高", header_text)) and not ratio_leaf
        header_label_units = label_units([
            c for c in header_cells
            if not (unit_declaration_any(c) and "単位" in c)])
        # 次元宣言は単位文法（_dimension_unit）で共通に判定する。
        # 面積（㎡）・距離（km）・重量（kg）・容量（リットル）・
        # 長さ（m）・時間（時間）・日数（日）・濃度（ppm）・
        # 温度（℃）等の列挙外次元も、件数（件）等と同じく金額列
        # ではなく次元列として扱い、表の百万円単位で読まない
        dim_units = {_dimension_unit(u[len("unknown:"):])
                     for u in header_label_units
                     if isinstance(u, str)
                     and u.startswith("unknown:")} - {None}
        label_unit_mismatch = bool(
            unit and any(isinstance(u, int) and u != unit
                         for u in header_label_units)
            and re.search(
                r"(?:\d+(?:\.\d+)?|[MKGT])"
                r"(?:百万円|千円|億円|十億円|円)", header_text)
            and not re.search(r"相当|換算", header_text))
        yen_head = bool(any(isinstance(u, int) for u in header_label_units)
                        or any(c in tb.UNITS for c in header_cells)) \
            and not ratio_leaf and not label_unit_mismatch \
            and not any(
                isinstance(u, str) and u.startswith("unknown:")
                for u in header_label_units)
        # 次元名詞の見出しでも、円単位を明示する列（環境
        # エネルギー（百万円）等）は金額列である
        dimension_noun = bool(_DIMENSION_NOUN_RE.search(re.sub(
            r"(?:㎡|m2|㎥|m3|km|kg|mg|cm|mm|ppm|ppb|℃|°C|"
            r"リットル|kWh)$", "", re.sub(
                r"[（(][^）)]*[）)]\s*$", "",
                _norm_unit_text(leaf))))) and not yen_head
        # 見出しが貨幣単位（円・外貨・分母つき）を宣言する列は
        # 金額次元の列であり、割合・件数過半で再分類しない
        monetary_head = bool(any(
            isinstance(u, int) or re.search(
                r"円|jpy|¥|ドル|ユーロ|ポンド|ウォン|バーツ|"
                r"ルピー|フラン|usd|eur", str(u))
            for u in header_label_units)) and not ratio_leaf
        amount_leaf = strong_amount or yen_head
        count_col = bool(re.search(
            r"年度|年次|満期|期限|期日|件数|人数|社数|個数|名数|"
            r"店舗数|従業員数|株数|株式数|千株|オプション数|子会社数|"
            r"台数|世帯数|戸数|頭数|回数|口数|席数|室数|棟数|単位数|"
            r"筆数|本数|枚数|"
            r"発行済.*数|未行使.*数|権利数|ポイント数|子会社の数|"
            r"の数$|株$|耐用年数|償却年数|残存年数", leaf)) \
            or dimension_noun
        compound_count = bool(re.search(
            r"(?:株主数|株式数|件数|人数|社数|個数|名数|台数|"
            r"店舗数|世帯数|戸数).*(?:割合|比率|構成比)", leaf))
        ratio_col = bool(re.search(
            r"割合|比率|構成比|利率|利回り|倍率|百分比|（％）|\(%\)|"
            r"％$|%$|(?:率|比)$", leaf.rstrip("：:"))) \
            and not compound_count
        foreign_col = bool(re.search(
            r"ドル|ユーロ|ポンド|人民元|バーツ|ウォン|通貨単位",
            header_text)) or any(
                isinstance(u, str) and re.search(
                    r"ドル|ユーロ|ポンド|ウォン|バーツ|ルピー|"
                    r"フラン|usd|eur", u)
                for u in header_label_units)
        non_yen = foreign_col or bool(dim_units) or bool(re.search(
            r"千株|株数|社数|千通貨単位|通貨単位|株$",
            header_text)) or count_col
        note_col = leaf in ("注記", "注記番号", "注") or \
            "注記番号" in header_text or bool(re.search(
                r"年月日|発行日|償還期限|返済期限|基準日|効力発生日|"
                r"付与日|期日$", leaf))
        # 金額様見出し列は見出し語彙の列挙でなく構造で守る。
        # 次のいずれかで、割合・件数セルが少数でも過半でも
        # percent/count 列へ再分類せず金額列として扱う（混入は
        # 金額列の厳格文法で表ごと不合格になる）:
        # (1) 金額セルと割合・件数セルが同じ列に混ざり、見出しが
        #     割合・件数・期間・注記の次元を宣言していない
        #     （外貨見出し・単位宣言の無い表でも、金額セルを
        #     割合・件数として読む誤読を防ぐ）
        # (2) 見出しが貨幣単位を宣言し、割合・件数セルが混ざる
        # (3) 表に貨幣単位の宣言があり、見出しが他次元・期間を
        #     宣言しておらず、割合・件数セルのみの列である
        #     （減損損失等の金額様見出しの下の割合だけの列を
        #     percent 列として出さない。金額名詞の語尾によらない）
        # 期間見出しの「年度」は件数の宣言ではないため、期間
        # 見出しであることだけを理由とする非円判定は他次元の
        # 宣言として数えない
        period_leaf = period_heading(leaf) is not None or \
            _period_token(leaf) is not None or bool(
                re.fullmatch(r"第\d+期|前年度|当年度", leaf))
        pct_count_present = any(
            k in ("percent", "count") for k in kinds)
        other_dimension = ratio_col or count_col or note_col \
            or period_leaf
        mixed_amount = pct_count_present and not other_dimension \
            and not foreign_col \
            and any(k in ("amount", "amount_unit") for k in kinds)
        monetary_table = unit is not None or (
            unit_any is not None and unit_any[0] in ("yen", "foreign"))
        # (3) は値列が1列だけの表に限る。複数列の表では列見出しは
        # 区分・期間であり、割合・件数のみの列は正当な次元として
        # 取る。単一値列では見出しが列の次元そのものであるため、
        # 貨幣単位宣言と割合・件数セルの矛盾を止める
        unit_only_amount = pct_count_present and monetary_table \
            and width == 2 and not other_dimension \
            and not foreign_col \
            and not (non_yen and not period_leaf)
        amount_guard.append(amount_leaf or mixed_amount
                            or (monetary_head and pct_count_present
                                and not foreign_col)
                            or unit_only_amount)
        # 次元宣言のある列か。期間見出し（前年度等）は件数の
        # 宣言ではないため、金額単位つきセルがある列を件数列へ
        # 再分類しない。割合・件数・外貨の宣言がある列だけ、
        # 金額単位つきセルが混ざってもその次元の列として扱い、
        # 混入を厳格文法で止める
        explicit_dim = ratio_col or foreign_col or bool(dim_units) \
            or dimension_noun or bool(re.search(
                r"千株|オプション数|子会社数|発行済.*数|未行使.*数|"
                r"権利数|子会社の数|の数$|株$",
                header_text))
        decimal_guard.append(strong_amount)
        if compound_count:
            col_dim.append(
                "名" if "株主数" in leaf else
                "株" if "株式数" in leaf else
                "件" if "件数" in leaf else
                "人" if "人数" in leaf else
                "社" if "社数" in leaf else
                "個" if "個数" in leaf else
                "名" if "名数" in leaf else
                "台" if "台数" in leaf else
                "店舗" if "店舗数" in leaf else
                "世帯" if "世帯数" in leaf else "戸")
        elif len(dim_units) == 1:
            col_dim.append(next(iter(dim_units)))
        elif ratio_col:
            col_dim.append("%")
        else:
            noun_m = re.search(
                r"(件|人|社|個|名|株|台|店舗|世帯|戸|頭|回|口|席|"
                r"室|棟|筆|本|枚|ポイント)数", leaf)
            col_dim.append(noun_m.group(1) if noun_m else None)
        if j == 0 or note_col or not kinds or numeric * 2 < len(kinds):
            col_kind.append("label" if j == 0 else "text")
        elif (any(_dimension_unit(u[len("unknown:"):]) is None
                 for u in header_label_units
                 if isinstance(u, str)
                 and u.startswith("unknown:"))
                or label_unit_mismatch) and not yen_head:
            # 見出し単位が等価と確定できない列（個別株程度・
            # 暫定百万円相当等）は表単位の金額列として読まない
            col_kind.append("decimal" if foreign_col or
                            any(k == "decimal" for k in kinds)
                            else "count")
        elif foreign_col and not ratio_col:
            # 外貨宣言列は割合・件数行が過半でも percent/count 列へ
            # 再分類しない。外貨の印刷値を decimal として保持し、
            # 割合行は行次元で区別する
            col_kind.append("decimal")
        elif ratio_col:
            # 割合宣言列は金額単位セルが混ざっても金額列へ
            # 再分類しない（混入は厳格文法で止める）
            col_kind.append("percent" if any(k == "percent" for k in kinds)
                            or "％" in leaf or "%" in leaf
                            else "decimal")
        elif not amount_guard[j] and \
                kinds.count("percent") * 2 >= numeric and \
                not any(k == "amount_unit" for k in kinds):
            col_kind.append("percent")
        elif non_yen and ((explicit_dim and not foreign_col
                           and not ratio_col)
                          or not amount_guard[j]) and \
                (explicit_dim or
                 not any(k == "amount_unit" for k in kinds)):
            col_kind.append("decimal" if foreign_col or
                            any(k == "decimal" for k in kinds)
                            else "count")
        elif unit_any and unit_any[0] != "yen" \
                and not (amount_guard[j] and pct_count_present) \
                and not any(k == "amount_unit" for k in kinds) \
                and not any(u and u[0] == "yen" for u in row_units):
            col_kind.append(unit_any[0] if unit_any[0] in
                            ("percent", "count") else "decimal")
        elif not amount_guard[j] and \
                kinds.count("count") * 2 >= numeric and \
                not any(k == "amount_unit" for k in kinds):
            col_kind.append("count")
        elif not (amount_guard[j] and pct_count_present) \
                and row_units and sum(
                1 for u in row_units if u and u[0] == "count") * 2 >= \
                len([r for r in data if r[j]]) and \
                not any(k == "amount_unit" for k in kinds):
            col_kind.append("count")
        elif not decimal_guard[j] and any(
                k == "decimal" for k in kinds) and not any(
                k in ("amount", "amount_unit") for k in kinds):
            col_kind.append("decimal")
        else:
            col_kind.append("amount")
    # 列ごとの単位: 見出しの括弧単位・末尾単位が優先、無ければ表単位。
    # 単位つきセルが単一単位なら素の金額もその単位で読む
    col_unit = []
    for j in range(width):
        u = None
        for r in header:
            hu = tb._amount_header_unit(r[j]) if j < len(r) else None
            if hu in tb.UNITS:
                u = tb.UNITS[hu]
            m = re.search(r"[（(](百万円|千円|億円|十億円|円)[）)]",
                          r[j] if j < len(r) else "")
            if m:
                u = tb.UNITS[m.group(1)]
        m = re.search(r"(?:\s|[（(])(百万円|千円|億円|十億円|円)[）)]?$",
                      labels[j]) or re.search(
                          r"金額\s*[:：]\s*(百万円|千円|億円|十億円|円)",
                          labels[j])
        if m:
            u = tb.UNITS[m.group(1)]
        # 見出しラベルの円単位全般（千万円・百円・k円・M円・
        # in yen等）が単一なら列単位にする。表単位（百万円等）で
        # 読むと換算を取り違えるため、見出しの単位を優先する
        header_units = {x for r in header if j < len(r)
                        for x in label_units([r[j]])
                        if isinstance(x, int)}
        if len(header_units) == 1:
            u = header_units.pop()
        if u is None and re.search(r"行使価額|行使価格|株価|単価",
                                   labels[j]):
            u = 1
        cell_units = {v[1] for r in data
                      for k, v in [_cell_value(r[j])]
                      if k == "amount_unit"}
        if u is None and len(cell_units) == 1:
            u = cell_units.pop()
        col_unit.append(u if u is not None else unit)
    known_units = {col_unit[j] for j in range(width)
                   if col_kind[j] == "amount" and col_unit[j]}
    if len(known_units) == 1:
        only = known_units.pop()
        col_unit = [only if col_kind[j] == "amount" and
                    col_unit[j] is None else col_unit[j]
                    for j in range(width)]
    out_rows = []
    for ri, r in enumerate(data):
        cells = []
        for j in range(width):
            kind, v = _cell_value(r[j])
            ru = row_units[ri]
            # 金額・割合列の括弧付き数値は負数（注記参照列は文字列列
            # として既に分けられている）。所有割合の括弧は内数表示
            pm = re.fullmatch(r"[（(]([\d,]+(?:\.\d+)?)[）)]",
                              r[j] or "")
            if kind == "text" and pm and col_kind[j] in (
                    "amount", "percent", "decimal", "count") and \
                    not re.search(r"所有割合|持分比率|議決権",
                                  labels[j]):
                num = float(pm.group(1).replace(",", ""))
                kind = "amount" if col_kind[j] == "amount" and \
                    "." not in pm.group(1) else "decimal"
                v = -int(num) if kind == "amount" else -num
            if col_kind[j] == "amount":
                if kind == "bad":
                    return None, "strict_grammar", None
                if kind == "amount":
                    if ru and ru[0] in ("percent", "count", "decimal"):
                        # 行次元（割合・件数・物理量）の素の数値は、
                        # 行の dimension を保持してその次元の値として
                        # 入れる（円換算済み金額とは dimension で区別）
                        cells.append(v * ru[1])
                    elif ru:
                        cells.append(v * ru[1])
                    elif col_unit[j] is not None:
                        cells.append(v * col_unit[j])
                    else:
                        return None, "unit_unknown", None
                elif kind == "amount_unit":
                    cells.append(v[0] * v[1])
                elif kind == "decimal" and (
                        ru and ru[0] == "yen"
                        or ru is None and col_unit[j] == 1):
                    # 円に換算できる小数だけ金額列に入れる
                    cells.append(v * ru[1] if ru and ru[0] == "yen"
                                 else v)
                elif kind in ("percent", "decimal", "count"):
                    if ru and ((kind == "percent"
                                and ru[0] == "percent")
                               or (kind == "count"
                                   and ru[0] == "count")
                               or (kind == "decimal"
                                   and ru[0] in ("percent", "decimal"))):
                        # 行ラベルが宣言する次元とセルの次元が一致
                        # する場合は、行次元を保持して入れる
                        cells.append(v * ru[1])
                    else:
                        # 次元の宣言が無い割合・件数・小数の混入は、
                        # 列の単位表示と食い違い誤読になるため止める
                        return None, "strict_grammar", None
                elif kind == "empty" or str(v) in tb.UNITS or \
                        re.fullmatch(r"[（(]注[）)]\d*|\[\d+(?:\.\d+)?\]",
                                     str(v)):
                    cells.append(None if str(v) in tb.UNITS or
                                 kind == "empty" else v)
                elif any(ch.isdigit() for ch in str(v)):
                    if re.search(r"\d{4}年\d{1,2}月\d{1,2}日",
                                 str(v)):
                        cells.append(v)
                        continue
                    if re.search(r"[-－−～〜]", str(v)) and \
                            re.search(r"[%％]", str(v)):
                        # 割合の範囲表示は文字列として保持する
                        cells.append(v)
                        continue
                    # 数字を含む文字列セル（連結金額等）は金額列では
                    # 推測で読まず表を不合格にする
                    return None, "strict_grammar", None
                else:
                    cells.append(v)
            elif col_kind[j] in ("percent", "decimal", "count"):
                if kind == "bad":
                    return None, "strict_grammar", None
                if col_dim[j]:
                    cell_dim_m = re.fullmatch(
                        r"[（(]?[△▲-]?[\d,]+(?:\.\d+)?\s*"
                        r"((?:千|百|万)?" + _UNIT_DIMENSION
                        + r"|百万円|千円|億円|十億円|円)[）)]?",
                        _norm_unit_text(str(r[j] or "")))
                    if cell_dim_m:
                        cell_dim = _dimension_unit(
                            cell_dim_m.group(1)) or cell_dim_m.group(1)
                        if cell_dim != col_dim[j]:
                            return None, "strict_grammar", None
                # 次元宣言のある列（割合・件数・金額・円小数等）では
                # 宣言と異なる次元の接尾つきセルを数値化しない。
                # 金額列だけでなく全次元列に同じ構造を適用する
                # （件数列の％セル、構成比列の件セル等を無音で
                # その列の次元の数値として読まない）
                if kind in ("percent", "count") and \
                        kind != col_kind[j] and not (
                            kind == "percent" and
                            col_kind[j] == "decimal"):
                    return None, "strict_grammar", None
                if kind == "text" and col_kind[j] not in (
                        "percent", "decimal") and \
                        re.search(r"[%％]", str(v)):
                    return None, "strict_grammar", None
                if kind == "text" and col_kind[j] != "count" and \
                        re.fullmatch(r"[（(]?[△▲-]?[\d,]+(?:\.\d+)?"
                                     r"(?:千株|株|名|件|人|社|個)[）)]?",
                                     str(v)):
                    return None, "strict_grammar", None
                if kind == "text" and any(ch.isdigit() for ch in str(v)) \
                        and not re.search(
                            r"[-－−～〜]|^[（(].*[%％倍][）)]$|"
                            r"^[（(][\d,]+(?:\.\d+)?[）)]$|"
                            r"\d{4}年\d{1,2}月\d{1,2}日|"
                            r"^[（(]\d+[）)]|ドル|ユーロ|約", str(v)):
                    return None, "strict_grammar", None
                if kind == "amount_unit":
                    if ru and ru[0] == "yen":
                        cells.append(v[0] * v[1])
                    else:
                        return None, "strict_grammar", None
                elif kind == "amount" and ru:
                    cells.append(v * ru[1])
                else:
                    cells.append(v if kind in ("percent", "decimal",
                                               "amount", "count") else
                                 None if kind == "empty" else v)
            else:
                cells.append(r[j] if r[j] else None)
        ru = row_units[ri]
        out_rows.append({
            "label_ja": r[0], "cells": cells,
            "dimension": (ru[0] if ru and ru[0] != "yen" else None)})
    # 金額列に円次元の数値行が1行も無い表は、列の次元を金額と
    # 確定できない（割合・件数行だけの表を百万円列として出さない）
    for j in range(width):
        if col_kind[j] != "amount":
            continue
        numeric_rows = [r for r in out_rows
                        if isinstance(r["cells"][j], (int, float))]
        if numeric_rows and all(r["dimension"] for r in numeric_rows):
            return None, "strict_grammar", None
    table = {
        "columns": [{"label_ja": labels[j], "kind": col_kind[j],
                     "unit_yen": col_unit[j] if col_kind[j] == "amount"
                     else None}
                    for j in range(width)],
        "rows": out_rows,
        "_display": data, "_col_kind": col_kind, "_col_unit": col_unit,
        "_row_units": row_units,
    }
    return table, None, None


def _effective_label(row, col_kind):
    """積み上げ判定用ラベル。合計等が文字列列にある形も拾う。"""
    label = row[0]
    for j in range(1, len(row)):
        if col_kind[j] != "text":
            continue
        t = row[j]
        if t and len(t) <= 30 and re.search(
                r"合計|小計|税効果調整前|税効果調整後|調整前$|調整後$|"
                r"純額$|総額$|計$|純利益$|純損益$|税控除後$|当期利益$", t):
            return (label + " " + t).strip()
    return label


def _verify_grid_table(table, trunc):
    """注記一般表の検算。失敗検証名または None を返す。

    金額列ごとに積み上げ検算（合計行）を行い、合わない列は
    ロールフォワード（期首＋増減＝期末）と横方向の合計列検算で
    検証できる場合だけ通す。加重平均等の非加算列と、構成が
    列挙されていない年度範囲合計行は積み上げ対象ではない。
    どの形でも検証できない合計行が残れば数値は出さない。
    """
    data = table["_display"]
    col_kind = table["_col_kind"]
    col_unit = table["_col_unit"]
    row_units = table.get("_row_units") or [None] * len(data)
    labels = [c["label_ja"] for c in table["columns"]]

    def yen_value(ri, j):
        kind, v = _cell_value(data[ri][j])
        if kind == "amount_unit":
            return v[0] * v[1]
        if kind != "amount":
            return None
        ru = row_units[ri]
        if ru:
            return v * ru[1] if ru[0] == "yen" else None
        return v * (col_unit[j] or 1)

    def horizontal_ok():
        amount_cols = [j for j, k in enumerate(col_kind)
                       if k == "amount"]
        total_cols = [j for j in amount_cols
                      if re.search(r"合計|総計|計$|税効果調整前|"
                                   r"税効果調整後|純変動額", labels[j])]
        if len(amount_cols) < 3:
            return False
        # 合計が先頭列で内訳が後続列の形、合計＋指標の対列、
        # 期首＋増減＝期末の列ロールフォワード、取得原価＋評価益
        # ＋評価損＝公正価値の形も横方向で検算する
        def row_ok(ri, total_j, comp_js):
            total = yen_value(ri, total_j)
            vals = [yen_value(ri, j) for j in comp_js]
            vals = [v for v in vals if v is not None]
            if total is None or not vals:
                return None
            unit = col_unit[total_j] or 1
            return abs(total - sum(vals)) <= \
                tb._tol(len(vals), trunc) * unit
        formulas = []
        if amount_cols and re.search(r"合計|総計|計$",
                                     labels[amount_cols[0]]):
            formulas.append((amount_cols[0], amount_cols[1:]))
        for j in amount_cols:
            m = re.match(r"合計\s*(.+)$", labels[j])
            if m:
                comps = [jj for jj in amount_cols if jj != j
                         and labels[jj].endswith(m.group(1))
                         and not labels[jj].startswith("合計")]
                if comps:
                    formulas.append((j, comps))
        if len(amount_cols) >= 3 and \
                "期首" in labels[amount_cols[0]] and \
                "期末" in labels[amount_cols[-1]]:
            formulas.append((amount_cols[-1], amount_cols[:-1]))
        fair = [j for j in amount_cols
                if labels[j].endswith("公正価値")]
        for j in fair:
            comps = [jj for jj in amount_cols if jj != j and
                     re.search(r"取得原価|評価益|評価損", labels[jj])]
            # 同じ期間グループ（直前の公正価値列より後）の構成列だけ
            prev = max([x for x in fair if x < j], default=0)
            comps = [jj for jj in comps if prev < jj < j]
            if len(comps) >= 2:
                formulas.append((j, comps))
        level_cols = [j for j in amount_cols if "レベル" in labels[j]]
        if len(level_cols) >= 2:
            for j in amount_cols:
                if j not in level_cols and j > level_cols[-1]:
                    formulas.append((j, level_cols))
        if any("日本基準" in labels[j] for j in amount_cols) and \
                amount_cols and labels[amount_cols[-1]] == "IFRS":
            formulas.append((amount_cols[-1], amount_cols[:-1]))
        for total_j, comp_js in formulas:
            results = [row_ok(ri, total_j, comp_js)
                       for ri in range(len(data))]
            results = [x for x in results if x is not None]
            if results and all(results):
                return True
        checks = 0
        for ri in range(len(data)):
            base = 0
            n = 0
            has = False
            for j in amount_cols:
                v = yen_value(ri, j)
                if j in total_cols:
                    if v is not None and has:
                        unit = col_unit[j] or 1
                        if abs(v - base) > tb._tol(n, trunc) * unit:
                            return False
                        checks += 1
                    if v is not None:
                        base, n, has = v, 1, True
                elif v is not None:
                    base += v
                    n += 1
                    has = True
        return checks > 0

    horiz = horizontal_ok()
    for j, kind in enumerate(col_kind):
        if kind != "amount":
            continue
        base_unit = col_unit[j] or 1
        rows = []
        for ri, r in enumerate(data):
            vals = [_cell_value(c) for c in r]
            has = any(k in ("amount", "amount_unit")
                      for k, _v in vals[1:])
            yv = yen_value(ri, j)
            label = _effective_label(r, col_kind)
            depth = 0 if r[0] else next(
                (jj for jj in range(1, len(r))
                 if col_kind[jj] == "text" and r[jj]), 0)
            rows.append({"kind": "row", "label": label,
                         "key": tb.label_key(label),
                         "prior": None,
                         "current": yv / base_unit
                         if yv is not None else None,
                         "_has": has, "_ri": ri, "_depth": depth})
        for r in rows:
            if not r.pop("_has") and r["current"] is None:
                r["kind"] = "header"
        rows = tb.classify(rows)
        # 内訳の部分集合・年度範囲の集計行は積み上げ構成ではない
        for r in rows:
            if r["label"].startswith(("うち", "（うち")) or \
                    re.fullmatch(
                        r"\d{4}年度\s*[-－−～〜]\s*\d{4}年度\s*計",
                        r["label"]):
                r["kind"] = "other"
        # 親行の内訳（うち行から始まる連続行が親行と一致する形）は
        # 積み上げ構成に数えない
        for i, r in enumerate(rows):
            if r["kind"] != "item" or r["current"] is None or \
                    i + 1 >= len(rows) or \
                    not rows[i + 1]["label"].startswith("うち"):
                continue
            acc = 0
            for k in range(i + 1, len(rows)):
                if rows[k]["kind"] != "item" or \
                        rows[k]["current"] is None:
                    break
                acc += rows[k]["current"]
                if abs(r["current"] - acc) <= \
                        tb._tol(k - i, trunc):
                    for x in rows[i + 1:k + 1]:
                        x["kind"] = "other"
                    break
        # 親行の内訳行（後続連続行の和が親行と一致する合算行）
        for i, r in enumerate(rows):
            if r["kind"] != "item" or r["current"] is None or \
                    i + 1 >= len(rows):
                continue
            if not (r.get("_depth", 0) > 0 or re.search(
                    r"資産$|負債$|事業$|セグメント|貸付金$|債権$",
                    r["label"])):
                continue
            acc = 0
            for k in range(i + 1, len(rows)):
                if rows[k]["kind"] not in ("item", "other") or \
                        rows[k]["current"] is None:
                    break
                if rows[k]["kind"] == "item":
                    acc += rows[k]["current"]
                if abs(r["current"] - acc) <= \
                        tb._tol(k - i, trunc) and (
                        k > i + 1 or rows[k].get("_depth", 0) >
                        r.get("_depth", 0)):
                    for x in rows[i + 1:k + 1]:
                        x["kind"] = "other"
                    break
        # 控除・制度資産等は表示が正でも差引構成として読む
        for r in rows:
            if r["kind"] == "item" and r["current"] is not None and \
                    r["current"] > 0 and re.search(
                        r"^控除|制度資産$", r["label"]):
                r["current"] = -r["current"]
        # 構成明細が列挙されていない合計行だけの表は積み上げ対象外
        if not any(r["kind"] == "item" and r["current"] is not None
                   for r in rows):
            for r in rows:
                if r["kind"] == "total":
                    r["kind"] = "other"
        # 印刷小計（総額・純額・税効果調整前後・空ラベル等）が
        # 直前連続明細の和と一致する場合は構成明細を畳む
        folded_checks = 0
        changed = True
        while changed:
            changed = False
            for i, r in enumerate(rows):
                if r["kind"] != "item" or r["current"] is None:
                    continue
                key = r["key"]
                subtotal_like = (
                    not r["label"] or key.endswith(
                        ("総額", "純額", "差引額", "税効果調整前",
                         "税効果調整後", "調整前", "調整後"))
                    or key.endswith(("純利益", "純損益", "税控除後"))
                    or key in ("固定資産", "流動資産", "固定負債",
                               "流動負債", "資産", "負債",
                               "営業利益", "税引前利益",
                               "税引前当期利益", "当期利益"))
                if not subtotal_like:
                    continue
                # 差額行（取得資産計－引受負債計＝取得純資産等）
                if i >= 2 and rows[i - 1]["kind"] == "total" and \
                        rows[i - 2]["kind"] == "total" and \
                        None not in (rows[i - 1]["current"],
                                     rows[i - 2]["current"]) and \
                        abs(r["current"] - (rows[i - 2]["current"]
                                            - rows[i - 1]["current"])) \
                        <= tb._tol(2, trunc):
                    rows[i - 2:i + 1] = [r]
                    folded_checks += 1
                    changed = True
                    break
                # 差額行（負債合計－控除＝純負債等）
                if i >= 2 and rows[i - 2]["kind"] == "total" and \
                        rows[i - 1]["kind"] == "item" and \
                        "控除" in rows[i - 1]["label"] and \
                        None not in (rows[i - 1]["current"],
                                     rows[i - 2]["current"]) and \
                        abs(r["current"] - (rows[i - 2]["current"]
                                            - rows[i - 1]["current"])) \
                        <= tb._tol(2, trunc):
                    rows[i - 2:i + 1] = [r]
                    folded_checks += 1
                    changed = True
                    break
                start = i - 1
                while start >= 0 and rows[start]["kind"] == "item":
                    start -= 1
                found = None
                for s0 in range(i - 1, start, -1):
                    run = rows[s0:i]
                    vals = [x["current"] for x in run
                            if x["current"] is not None]
                    if len(vals) == 1 and not (
                            key.endswith("純額") and
                            run[0]["key"][:4] in key):
                        continue
                    if vals and abs(
                            r["current"] - sum(vals)) <= \
                            tb._tol(len(vals), trunc):
                        found = s0
                        break
                if found is not None:
                    rows[found:i + 1] = [r]
                    folded_checks += 1
                    changed = True
                    break
        checks, _ = tb.stack_verify(rows, "current", trunc)
        bad = [c for c in checks if c["within"] is False]
        if bad and not horiz:
            # ロールフォワード: 期首＋増減＝期末
            opening = [i for i, r in enumerate(rows)
                       if re.search(r"期首残高|期首$", r["label"])
                       and r["current"] is not None]
            closing = [i for i, r in enumerate(rows)
                       if re.search(r"期末残高|期末$", r["label"])
                       and r["current"] is not None]
            roll_ok = False
            if opening and closing and opening[0] < closing[-1]:
                mid = rows[opening[0] + 1:closing[-1]]
                for cand in ([r for r in mid if r["kind"] == "item"],
                             [r for r in mid if r["kind"] == "total"]):
                    vals = [r["current"] for r in cand
                            if r["current"] is not None]
                    if vals and abs(rows[opening[0]]["current"]
                                    + sum(vals)
                                    - rows[closing[-1]]["current"]) \
                            <= tb._tol(len(vals) + 1, trunc):
                        roll_ok = True
            non_additive = bool(re.search(
                r"加重平均|平均利率|平均価格|行使価格|株価|"
                r"1株当たり|単価", labels[j]))
            # 直前の合計行から明細を挟まない合計行（流動・非流動の
            # 内訳合計等）は構成が列挙されていないため対象外
            def _no_components(label):
                idx = [i for i, r in enumerate(rows)
                       if r["label"] == label and
                       r["kind"] == "total"]
                for i in idx:
                    k = i - 1
                    while k >= 0 and rows[k]["kind"] in (
                            "header", "other", "note"):
                        k -= 1
                    if k < 0 or rows[k]["kind"] == "total":
                        return True
                return False
            if all(_no_components(c["label"]) for c in bad):
                non_additive = True
            if not roll_ok and not non_additive:
                return "stack_check"
        table.setdefault("verification", []).append({
            "column": j,
            "checks": len(checks) + folded_checks,
            "exact": sum(1 for c in checks if c["exact"]),
            "within": sum(1 for c in checks if c["within"])
            + folded_checks,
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
    if any(w in k for w in ("調整", "消去", "本社部門")):
        return "adjust"
    if k.startswith("連結") or k.endswith("計上額"):
        return "consolidated"
    if k in ("合計", "計", "合計額", "総計") or \
            k.endswith(("合計", "小計")) or \
            (k.endswith("計") and len(k) >= 3):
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
    # 所在地が報告セグメントの表はセグメント間取引行を持つ。
    # 地域別情報（外部顧客売上・非流動資産だけ）は持たない
    internal_row = any(re.search(
        r"セグメント間|内部売上高|内部収益|所在地間|振替高", r[0])
        for r in data)
    if seg_labels_all and not internal_row and all(
            lab in region_labels or lab.endswith("地域")
            or "・" in lab and all(
                part in region_labels
                for part in re.split(r"[・/／]", lab))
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
        return period_heading(lab) is not None or \
            _period_token(lab) is not None or \
            _period_date_key(lab) is not None or bool(re.fullmatch(
                r"(?:第\d+期|前年度|当年度)(?:\s*[（(].*[）)])?", lab))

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


def _converted_values(vals, unit, text_none=False, strict=False):
    """(kind, value) 列を表示単位の金額列へ変換する。

    戻り値: (values, 失敗検証名)。単位つき金額が表単位と違う場合は
    unit_mismatch、strict では空・（text_none の場合）文字列以外の
    非金額セルを strict_grammar とする。
    """
    values = []
    for kind, v in vals:
        if kind == "amount":
            values.append(v)
        elif kind == "amount_unit":
            if v[1] != unit:
                return None, "unit_mismatch"
            values.append(v[0])
        elif kind == "empty" or (text_none and kind == "text") \
                or not strict:
            values.append(None)
        else:
            return None, "strict_grammar"
    return values, None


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
        rows = _drop_columns(rows, drop)
    header, data = _split_header(rows)
    if not _segment_candidate(header, data, context):
        return None, None
    # 注記番号列は金額列ではないため落とす
    labels0 = _column_labels(header, len(rows[0]))
    drop = [j for j in range(1, len(rows[0]))
            if labels0[j] in ("注記", "注記番号", "注")]
    if drop:
        rows = _drop_columns(rows, drop)
        header, data = _split_header(rows)
    width = len(rows[0])
    labels = _column_labels(header, width)
    # 列・行ラベルの単位が混在するか表単位と違う表は単一単位で
    # 読めない（割合・小数・件数だけの行のラベル単位は対象外）
    label_texts = [c for r in header for c in r]
    for r in data:
        kinds = {_cell_value(c)[0] for c in r[1:]} - {"empty"}
        if not kinds <= {"percent", "decimal", "count"}:
            label_texts.append(r[0])
    unit, mismatch = _segment_unit(
        label_texts, header, rows, inherited_unit, context)
    if mismatch:
        return None, "unit_mismatch"
    if unit is None:
        return None, "unit_unknown"
    columns = [{"label_ja": labels[j], "role": _column_role(labels[j])}
               for j in range(1, width)]
    out_rows = []
    for ri, r in enumerate(data):
        vals = []
        for c in r[1:]:
            kind, v = _cell_value(c)
            pm = re.fullmatch(r"[（(]([\d,]+)[）)]", c or "")
            if kind == "text" and pm:
                kind, v = "amount", -int(pm.group(1).replace(",", ""))
            vals.append((kind, v))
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
                values, failure = _converted_values(
                    vals, unit, text_none=True, strict=True)
                if failure:
                    return None, failure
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
        values, failure = _converted_values(vals, unit)
        if failure:
            return None, failure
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
            # 同名の本体行がある場合はそれだけと照合する。同義群
            # （当期純利益と親会社の所有者に帰属する当期純利益等）
            # は定義の違う行を含み、両方を候補にすると値の違いで
            # 常に不合格になる。同名が無い場合だけ同義行で照合し、
            # 同義行どうしが食い違う場合は従来どおり不合格にする
            exact = [a for a in cands
                     if tb.label_key(a["label_ja"]) == key]
            if exact:
                cands = exact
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
            p = _period_token(r[0])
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
        # 見出し行群のどこかに年度・年月期・和暦があれば新旧で決める
        raw = " ".join(r[j] for r in header if j < len(r))
        key = _period_date_key(lab) or _period_date_key(raw)
        if key:
            dates[j] = key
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
    return period_heading(text) is not None or \
        _period_token(text) is not None or bool(
            re.search(r"(?:前|当)(?:連結)?(?:会計年度|事業年度|年度|期末)",
                      text or "")) or \
        unit_declaration_any(text) is not None


def _transposed_preamble(rows, inherited_unit, context):
    """転置型共通の入口判定。

    戻り値: (header, data, period_cols, extra_period, unit,
    unit_mismatch) または None。unit_mismatch は形の検証が済むまで
    返さず、呼び出し側が最後に判定する。
    """
    if context and _NON_SEGMENT_CONTEXT_RE.search(context):
        return None
    if not rows or len(rows[0]) not in (3, 4):
        return None
    header, data = _split_header(rows)
    pc = _period_columns(header, len(rows[0]))
    if pc is None:
        return None
    period_cols, extra_period = pc
    unit, unit_mismatch = _segment_unit(
        [c for r in header for c in r] + [r[0] for r in data],
        header, rows, inherited_unit, context)
    if unit is None and not unit_mismatch:
        return None
    return header, data, period_cols, extra_period, unit, unit_mismatch


def _transposed_segment(rows, inherited_unit, context):
    """転置型（行＝セグメント、列＝前・当期）をセグメント表へ変換する。

    指標ごとにセグメント行が繰り返され合計・計上額行で閉じる形、
    指標ごとの表（文脈が指標名）で小計・調整・合計行を持つ形、
    指標見出し行で区切られる形を受ける。地域別・製品別の文脈は
    対象外。戻り値: [(period_idx, parsed), ...] または None
    """
    pre = _transposed_preamble(rows, inherited_unit, context)
    if pre is None:
        return None
    header, data, period_cols, extra_period, unit, unit_mismatch = pre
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
        if not key:
            return "total"      # 空ラベル行は合計行
        if any(w in key for w in ("調整", "消去", "全社", "本社部門")):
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
        values, failure = _converted_values(vals, unit)
        if failure:
            return None
        role = role_of(label)
        if cur is None:
            cur = new_group()
        # 指標名と同名の最終行（純売上高・税引前当期純利益・総資産等）
        # は計上額行である
        if role == "segment" and cur["components"] and (
                (cur["metric"] and tb.label_key(label) ==
                 tb.label_key(cur["metric"]))
                or tb.label_key(label) in (
                    "純売上高", "税引前当期純利益", "総資産")):
            role = "consolidated"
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
    if unit_mismatch:
        return "unit_mismatch"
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


def _amount_values(cells, unit):
    """期間列セルの金額変換。読めなければ None。"""
    vals = []
    for c in cells:
        kind, v = _cell_value(c)
        pm = re.fullmatch(r"[（(]([\d,]+)[）)]", c or "")
        if kind == "text" and pm:
            kind, v = "amount", -int(pm.group(1).replace(",", ""))
        vals.append((kind, v))
    values, _failure = _converted_values(vals, unit, strict=True)
    return values


def _transposed_group_metric(rows, inherited_unit, context):
    """セグメント群×副指標の転置型を変換する。

    空値のセグメント見出し行の下に副指標行（外部顧客に対するもの・
    セグメント間取引・計等）が群ごとに繰り返され、末尾に消去・
    連結合計行が置かれる形。副指標が群間で繰り返されない表
    （製品カテゴリー別等）は対象外。
    """
    pre = _transposed_preamble(rows, inherited_unit, context)
    if pre is None:
        return None
    header, data, period_cols, extra_period, unit, unit_mismatch = pre
    # 先頭群の見出しが表頭ラベルに融合する形
    head0 = " ".join(r[0] for r in header if r[0])
    first_group = None
    if header and header[-1][0].rstrip("：:") and \
            not any(header[-1][1:]):
        first_group = header[-1][0].rstrip("：:")
    if "：" in head0 or ":" in head0:
        parts = [x.strip() for x in re.split(r"[：:]", head0)
                 if x.strip()]
        if len(parts) >= 2 and parts[-1] not in ("項目", "名称", "区分"):
            first_group = parts[-1]
    groups = []
    cur = None
    finals = []       # (role, label, values)
    for r in data:
        label = r[0].strip()
        cells = [r[period_cols[0]], r[period_cols[1]]]
        vals = [_cell_value(c) for c in cells]
        if all(k == "empty" for k, _v in vals):
            if label:
                cur = {"label": label.rstrip("：:"), "subs": []}
                groups.append(cur)
            continue
        values = _amount_values(cells, unit)
        if values is None:
            return None
        key = tb.label_key(label)
        is_final = len(groups) >= 2 and cur is not None and \
            len(cur["subs"]) >= 2 and (
                any(w in key for w in ("消去", "全社", "調整"))
                or key.startswith("連結"))
        if is_final:
            role = "consolidated" if key.startswith("連結") \
                else "adjust"
            finals.append((role, label, values))
            continue
        if cur is None:
            if first_group is None:
                return None
            cur = {"label": first_group, "subs": []}
            groups.append(cur)
        cur["subs"].append((label, values))
    groups = [g for g in groups if g["subs"]]
    if len(groups) < 2 or not finals:
        return None
    seq = [lab for lab, _v in groups[0]["subs"]]
    if len(seq) < 2:
        return None
    for g in groups[1:]:
        labs = [lab for lab, _v in g["subs"]]
        if len(set(labs) & set(seq)) < 2 or \
                any(lab not in seq for lab in labs):
            return None
    if unit_mismatch:
        return "unit_mismatch"
    columns = [{"label_ja": g["label"],
                "role": _column_role(g["label"])}
               for g in groups]
    for role, label, _v in finals:
        columns.append({"label_ja": label, "role": role})
    total_sub = next((lab for lab in seq
                      if tb.label_key(lab) in ("計", "合計")), seq[-1])
    out = []
    for pi in (0, 1):
        out_rows = []
        for sub in seq:
            values = []
            for g in groups:
                by = dict(g["subs"])
                values.append(by[sub][pi] if sub in by else None)
            for _role, _label, fvals in finals:
                values.append(fvals[pi] if sub == total_sub else None)
            out_rows.append({"label_ja": sub, "kind": "amount",
                             "values": values})
        parsed = {"columns": columns, "rows": out_rows,
                  "unit_yen": unit}
        if extra_period:
            parsed["extra_period"] = True
        out.append((pi, parsed))
    return out


def _transposed_two_label(rows, inherited_unit, context):
    """2列ラベル転置型（セグメント名｜項目｜前金額｜百分比｜当金額…）。

    群ごとに指標行が繰り返される形を、列＝群・行＝指標へ変換する。
    百分比列は指標（百分比）の percent 行として保持する。
    """
    if context and _NON_SEGMENT_CONTEXT_RE.search(context):
        return None
    if not rows or len(rows[0]) < 5:
        return None
    header, data = _split_header(rows)
    if not header or not data:
        return None
    width = len(rows[0])
    amount_cols = {}
    percent_cols = {}
    last_pi = None
    for j in range(2, width):
        raw = " ".join(r[j] for r in header if j < len(r))
        pi = period_heading(raw)
        if pi is None:
            if "当" in raw and "前" not in raw:
                pi = 0
            elif "前" in raw and "当" not in raw:
                pi = 1
        if pi is None:
            # 百分比列は直前の金額列の期間を引き継ぐ
            pi = last_pi
        if pi is None:
            return None
        last_pi = pi
        if re.search(r"百分比|構成比|％|%", raw) and "金額" not in raw:
            percent_cols[pi] = j
        else:
            amount_cols[pi] = j
    if set(amount_cols) != {0, 1}:
        return None
    unit, unit_mismatch = _segment_unit(
        [c for r in header for c in r]
        + [c for r in data for c in r[:2]],
        header, rows, inherited_unit, context)
    if unit is None and not unit_mismatch:
        return None
    groups = []
    cur = None
    if header and header[-1][0].strip() and header[-1][1].strip() \
            and not any(header[-1][2:]):
        cur = {"label": header[-1][0].strip(), "metrics": []}
        groups.append(cur)
    for r in data:
        group_label = r[0].strip()
        metric = r[1].strip()
        cells = [r[amount_cols[0]], r[amount_cols[1]]]
        if all(_cell_value(c)[0] == "empty" for c in cells) and \
                group_label:
            # 群見出し行（指標名だけが置かれ値は空）
            cur = {"label": group_label, "metrics": []}
            groups.append(cur)
            continue
        if group_label and (cur is None or
                            cur["label"] != group_label):
            cur = {"label": group_label, "metrics": []}
            groups.append(cur)
        if cur is None or not metric:
            return None
        values = _amount_values(cells, unit)
        if values is None:
            return None
        pvals = [None, None]
        for pi, j in percent_cols.items():
            kind, v = _cell_value(r[j])
            if kind in ("amount", "decimal", "percent"):
                pvals[pi] = v
            elif kind != "empty":
                return None
        cur["metrics"].append((metric, values, pvals))
    groups = [g for g in groups if g["metrics"]]
    if not groups or any(len(g["metrics"]) < 2 for g in groups):
        return None
    if len(groups) == 1 and _column_role(groups[0]["label"]) not in (
            "consolidated", "adjust", "total"):
        return None
    canonical = [m for m, _v, _p in groups[0]["metrics"]]
    aligned = []
    for g in groups:
        metrics = g["metrics"]
        if len(metrics) == len(canonical):
            aligned.append(metrics)
            continue
        by_label = {m: (v, p) for m, v, p in metrics}
        row = []
        for m in canonical:
            if m in by_label:
                row.append((m, by_label[m][0], by_label[m][1]))
            else:
                row.append((m, [None, None], [None, None]))
        if sum(1 for m in canonical if m in by_label) < 2:
            return None
        aligned.append(row)
    if unit_mismatch:
        return "unit_mismatch"
    columns = [{"label_ja": g["label"],
                "role": _column_role(g["label"])}
               for g in groups]
    out = []
    for pi in (0, 1):
        out_rows = []
        for mi, metric in enumerate(canonical):
            out_rows.append({
                "label_ja": metric, "kind": "amount",
                "values": [aligned[gi][mi][1][pi]
                           for gi in range(len(groups))]})
            if percent_cols:
                out_rows.append({
                    "label_ja": metric + "（百分比）",
                    "kind": "percent",
                    "values": [aligned[gi][mi][2][pi]
                               for gi in range(len(groups))]})
        out.append((pi, {"columns": columns, "rows": out_rows,
                         "unit_yen": unit}))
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
        if _is_data_row(r):
            continue
        cells = [c for c in r[1:] if c]
        if len(cells) < 2:
            continue
        if all(c in header_cells or _column_role(c) != "segment"
               or c in ("報告セグメント",)
               or _period_token(c) is not None
               or _period_date_key(c) is not None
               or unit_declaration_any(c) is not None
               for c in cells):
            parts.append(rows[start:i])
            start = i
    parts.append(rows[start:])
    return [p for p in parts if len(p) > 1] or [rows]


def _header_dimensions(rows):
    """見出しが列ごとに宣言する次元の集合（円係数・次元名・外貨）。"""
    header, _data = _split_header(rows)
    dims = set()
    if not rows:
        return dims
    for j in range(1, len(rows[0])):
        cells = [r[j] for r in header if j < len(r)
                 and not (unit_declaration_any(r[j])
                          and "単位" in r[j])]
        for u in label_units(cells):
            if isinstance(u, int):
                dims.add(("yen", u))
            elif isinstance(u, str) and u.startswith("unknown:"):
                dim = _dimension_unit(u[len("unknown:"):])
                dims.add(("dim", dim) if dim else ("other", u))
            elif isinstance(u, str):
                dims.add(("other", u))
    return dims


def _split_drops_dimensions(rows, parts):
    """分割で次元見出しが落ちる混在次元表か。

    株式数（株）／権利行使価格（円）／本源的価値総額（百万円）の
    ように列ごとに次元が違う表を積み重ね分割すると、後続部分は
    次元見出しを失い、株数や円価格が表単位の百万円金額として
    読まれる。後続部分の見出しが元の次元宣言を全て再宣言して
    いない場合は、部分を出さず表ごと止める（fail-closed）。
    """
    if len(parts) < 2:
        return False
    dims = _header_dimensions(rows)
    if len(dims) < 2:
        return False
    return any(not dims <= _header_dimensions(part)
               for part in parts[1:])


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
    unit, unit_mismatch = _segment_unit(
        [c for r in header for c in r] + [r[0] for r in data],
        header, rows, inherited_unit, context)
    if unit is None and not unit_mismatch:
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
                elif unit and (v[0] * v[1]) % unit == 0:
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
    if unit_mismatch:
        return "unit_mismatch"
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

        def set_unit(u):
            # 指標見出し・文形見出しに埋め込まれた単位宣言で、
            # 既にある単位宣言を上書きしない。上書きすると
            # 「（単位：百万円）」の後の「売上高は次のとおりで
            # あります（単位：円）。」のような衝突が消え、表を
            # どちらの単位で読むか推測することになる。衝突は
            # 文脈単位の検査で unit_mismatch として止める。
            # 単位宣言だけの段落と長文段落中の宣言は従来どおり
            # 継承単位を更新する
            nonlocal inherited_unit
            new = u[1] if u[0] == "yen" else u
            if inherited_unit is not None and inherited_unit != new \
                    and (len(text) <= 60 or "とおり" in text) \
                    and unit_declaration_any(text) is None:
                return
            inherited_unit = new

        # 明示的な単位宣言は長文段落の中でも継承対象にする
        m = re.search(r"[（(]\s*単位\s*[:：]?\s*([^\s）)]+)\s*[）)]",
                      text)
        if m:
            u = unit_declaration_any("（単位：" + m.group(1) + "）")
            if u:
                set_unit(u)
        m = re.search(r"[（(](百万円|千円|億円|十億円|円|千株|株)"
                      r"[）)]\s*$", text)
        if m and len(text) <= 60:
            u = unit_declaration_any("（単位：" + m.group(1) + "）")
            if u:
                set_unit(u)
        if len(text) > 60:
            p = period_heading(text)
            if p is not None:
                inherited_period = p
            return
        if not m:
            u = unit_declaration_any(text)
            if u:
                set_unit(u)
            else:
                m2 = re.search(r"単位\s*[:：]?\s*([^\s）)]+)", text)
                if m2:
                    u = unit_declaration_any(
                        "（単位：" + m2.group(1) + "）")
                    if u:
                        set_unit(u)
        p = period_heading(text)
        if p is not None:
            inherited_period = p
            return
        m = re.match(r"第(\d+)期(?:[（(]|$)", text)
        if m:
            inherited_period = ("term", int(m.group(1)))
            return
        token = _period_token(text)
        if token is not None:
            inherited_period = token

    last_main = None
    # 主節の番号様式は最初の見出しで決まる（注N／N．／（N）のいずれか）。
    # 主節様式でない見出しは節内の列挙として主節の中に残す。
    main_style = None
    for kind, payload in items:
        if kind == "text":
            n = _heading_number(payload)
            if n is not False:
                main_style = n[0] if isinstance(n, tuple) else \
                    "roman" if isinstance(n, str) else "main"
                break

    def style_of(num):
        return num[0] if isinstance(num, tuple) else \
            "roman" if isinstance(num, str) else "main"

    def num_of(num):
        return num[1] if isinstance(num, tuple) else num

    for kind, payload in items:
        if kind == "text":
            num = _heading_number(payload)
            is_main = False
            if num is not False:
                if "セグメント" in payload and not (
                        cur["heading"] and "セグメント" in cur["heading"]
                        and style_of(num) == "paren"):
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
            if len(payload) <= 300 and \
                    _NON_SEGMENT_CONTEXT_RE.search(payload) and \
                    ("表" in payload or "内訳" in payload):
                # 製品カテゴリー別等の長文の表説明も文脈にする
                context = payload
            elif len(payload) <= 300 and "とおり" in payload and \
                    label_units([payload]):
                # 文形の指標見出し（長文でも）は表の文脈にし、
                # その単位宣言を表単位と照合する
                context = payload
            elif len(payload) <= 60 and \
                    unit_declaration_any(payload) is None \
                    and period_heading(payload) is None \
                    and _period_token(payload) is None \
                    and not re.fullmatch(r"第\d+期", payload):
                # 地域別・製品別の文脈は、短い見出しが来るまで保持する
                if not (context and _NON_SEGMENT_CONTEXT_RE.search(
                        context) and "セグメント" not in payload
                        and (len(payload) > 40
                             or payload.endswith(("ます", "です"))
                             or "次のとおり" in payload)):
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
                      if isinstance(pm, str):
                          seg_failures.append(pm)
                          handled = True
                          continue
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
                          ctx = context_at.get(id(payload))
                          trans = _transposed_group_metric(
                              sub_rows, stacked_unit, ctx) or \
                              _transposed_two_label(
                                  sub_rows, stacked_unit, ctx) or \
                              _transposed_segment(
                                  sub_rows, stacked_unit, ctx) or \
                              _transposed_period_metric(
                                  sub_rows, stacked_unit, ctx)
                          if isinstance(trans, str):
                              seg_failures.append(trans)
                              handled = True
                              continue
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
                                      # 同じ列の指標表同士は行結合の
                                      # 対象にするため pending へ回す
                                      pending_split.append((tp, pi))
                                  else:
                                      # 連結表が別表にある形は結合で
                                      # 恒等式が立つ場合がある
                                      pending_split.append((tp, pi))
                                  sec_unit = tp["unit_yen"]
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
                              for r in sub_rows[:3]:
                                  for c in r:
                                      m = re.fullmatch(r"第(\d+)期", c)
                                      if m:
                                          pi = ("term", int(m.group(1)))
                                      token = _period_token(c)
                                      if token is not None:
                                          pi = token
                          if pi is None:
                              pi = period_at.get(id(payload))
                          pending_split.append((parsed, pi))
                          stacked_unit = parsed["unit_yen"]
                          sec_unit = parsed["unit_yen"]
                          handled = True
            if handled:
                continue
            whole_header, _whole_data = _split_header(rows)
            whole_unit = _table_unit(
                whole_header, rows,
                unit_at.get(id(payload)) or sec_unit)
            stacked_parts = _split_stacked(rows)
            if len(stacked_parts) > 1 and all(
                    _column_labels(_split_header(part)[0],
                                   len(part[0])) ==
                    _column_labels(whole_header, len(rows[0]))
                    for part in stacked_parts):
                # 同じ見出しの繰り返しは1表の続きであり割らない
                stacked_parts = [rows]
            if _split_drops_dimensions(rows, stacked_parts):
                # 分割で次元見出しが落ちる混在次元表は、後続部分を
                # 表単位の金額として誤読しないよう表ごと止める
                problems.append(
                    f"NOTES_TEXTBLOCK_TABLE_FAILED:{si}/"
                    f"{table_idx}.0:strict_grammar")
                continue
            for sub_i, sub_rows in enumerate(stacked_parts):
                table, failure, _u = _parse_grid_rows(
                    sub_rows, whole_unit or
                    unit_at.get(id(payload)) or sec_unit)
                if table is None:
                    if failure:
                        problems.append(
                            f"NOTES_TEXTBLOCK_TABLE_FAILED:{si}/"
                            f"{table_idx}.{sub_i}:{failure}")
                    continue
                failure = _verify_grid_table(table, trunc)
                if failure:
                    problems.append(
                        f"NOTES_TEXTBLOCK_TABLE_FAILED:{si}/"
                        f"{table_idx}.{sub_i}:{failure}")
                    continue
                units = {c["unit_yen"] for c in table["columns"]
                         if c["kind"] == "amount" and c["unit_yen"]}
                if len(units) == 1:
                    sec_unit = units.pop()
                for key in ("_display", "_col_kind", "_col_unit",
                            "_row_units"):
                    table.pop(key, None)
                table["index"] = table_idx
                tables_out.append(table)
                notes_filled += sum(
                    1 for r in table["rows"] for c in r["cells"]
                    if isinstance(c, (int, float)))
        # 列分割表・行分割表の結合。相手は直後とは限らない
        # （前・当が交互に並ぶ転置表等）ため pending 内を前方探索し、
        # 同期間・同単位で結合後の恒等式が立つ相手だけを結合する。
        def _col_key(cols):
            return [re.sub(r"[（(]注.*?[）)]", "", c["label_ja"])
                    for c in cols]

        def _merge_columns(a, b, by_order=False):
            if by_order:
                if len(a["rows"]) != len(b["rows"]) or any(
                        r1["kind"] != r2["kind"] for r1, r2 in
                        zip(a["rows"], b["rows"])):
                    return None
                rows = [{"label_ja": r1["label_ja"],
                         "kind": r1["kind"],
                         "values": r1["values"] + r2["values"]}
                        for r1, r2 in zip(a["rows"], b["rows"])]
            else:
                def keyed(rows):
                    seen = {}
                    out = []
                    for r in rows:
                        n = seen.get(r["label_ja"], 0)
                        seen[r["label_ja"]] = n + 1
                        out.append(((r["label_ja"], n), r))
                    return out
                left = keyed(a["rows"])
                right = dict(keyed(b["rows"]))
                if any(r1["kind"] != right[key]["kind"]
                       for key, r1 in left if key in right):
                    return None
                rows = []
                for key, r1 in left:
                    r2 = right.pop(key, None)
                    rows.append({
                        "label_ja": r1["label_ja"], "kind": r1["kind"],
                        "values": r1["values"] + (
                            r2["values"] if r2 else
                            [None] * len(b["columns"]))})
                for _key, r2 in right.items():
                    rows.append({
                        "label_ja": r2["label_ja"], "kind": r2["kind"],
                        "values": [None] * len(a["columns"])
                        + r2["values"]})
            return {"columns": a["columns"] + b["columns"],
                    "rows": rows, "unit_yen": a["unit_yen"]}

        while pending_split:
            parsed, pi = pending_split.pop(0)
            # 行結合: 同じ列・互いに素な行ラベルの表を繰り返し結合
            while True:
                partner = None
                for idx, (nxt, npi) in enumerate(pending_split):
                    if npi == pi and \
                            _col_key(parsed["columns"]) == \
                            _col_key(nxt["columns"]) and \
                            [c["role"] for c in parsed["columns"]] == \
                            [c["role"] for c in nxt["columns"]] and \
                            not ({r["label_ja"] for r in parsed["rows"]}
                                 & {r["label_ja"]
                                    for r in nxt["rows"]}):
                        partner = idx
                        break
                if partner is None:
                    break
                nxt = pending_split.pop(partner)[0]
                if parsed["unit_yen"] != nxt["unit_yen"]:
                    seg_failures.append("unit_mismatch")
                    parsed = None
                    break
                parsed = {"columns": parsed["columns"],
                          "rows": parsed["rows"] + nxt["rows"],
                          "unit_yen": parsed["unit_yen"]}
            if parsed is None:
                continue
            placement, checks = _verify_segment(parsed, trunc)
            # 列結合: 互いに素な列で結合後恒等式が立つ相手を探す
            while True:
                merged_found = False
                for idx, (nxt, npi) in enumerate(pending_split):
                    if npi != pi:
                        continue
                    disjoint = not (
                        {c["label_ja"] for c in parsed["columns"]}
                        & {c["label_ja"] for c in nxt["columns"]})
                    if not disjoint:
                        continue
                    if placement and _verify_segment(nxt, trunc)[0]:
                        continue
                    if parsed["unit_yen"] != nxt["unit_yen"]:
                        continue
                    for by_order in (False, True):
                        merged = _merge_columns(parsed, nxt, by_order)
                        if merged is None:
                            continue
                        mplace, mchecks = _verify_segment(
                            merged, trunc)
                        if mplace:
                            pending_split.pop(idx)
                            parsed, placement, checks = \
                                merged, mplace, mchecks
                            merged_found = True
                            break
                    if merged_found:
                        break
                if not merged_found:
                    break
            if not placement:
                # 列分割の相手らしい表と単位が違う場合は理由を分ける
                for idx, (nxt, npi) in enumerate(pending_split):
                    if npi == pi and \
                            parsed["unit_yen"] != nxt["unit_yen"] and \
                            not ({c["label_ja"]
                                  for c in parsed["columns"]}
                                 & {c["label_ja"]
                                    for c in nxt["columns"]}) and \
                            ({r["label_ja"] for r in parsed["rows"]}
                             & {r["label_ja"] for r in nxt["rows"]}):
                        pending_split.pop(idx)
                        seg_failures.append("unit_mismatch")
                        parsed = None
                        break
                if parsed is None:
                    continue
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
            elif pi[0] in ("year", "year_end") and periods:
                def _start_year(per):
                    start = str(per.get("start") or "")
                    if start[:4].isdigit():
                        return int(start[:4])
                    end = str(per.get("end") or "")
                    if end[:4].isdigit():
                        month = int(end[5:7]) if end[5:7].isdigit() \
                            else 12
                        return int(end[:4]) if month == 12 \
                            else int(end[:4]) - 1
                    return None
                pi = next(
                    (i for i, per in enumerate(periods[:2])
                     if (_start_year(per) if pi[0] == "year"
                         else int(str(per.get("end") or "0")[:4] or 0))
                     == pi[1]),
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
