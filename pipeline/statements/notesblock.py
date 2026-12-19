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
except ImportError:  # スクリプトとして直接実行された場合
    import textblock as tb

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
# 開き・閉じの括弧類全般（単位宣言・ラベル単位で共通に使う）
_BRACKET_OPEN = (r"[（(［\[「『〈《〔｛{<\u3010\u3016\u3018\u301a\u301d"
                 r"\ufe59\ufe5b\ufe5d\uff62＜«‹]")
_BRACKET_CLOSE = (r"[）)］\]」』〉》〕｝}>\u3011\u3017\u3019\u301b\u301e"
                  r"\u301f\ufe5a\ufe5c\ufe5e\uff63＞»›]")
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
    decimal / count / text / empty。金額として読めない数値らしい
    セルは ("bad", raw) を返し、呼び出し側で表を不合格にする。
    範囲・括弧付き割合・注記参照・日付は単一数値ではないため
    文字列として保持する（符号を推測しない）。
    """
    t = unicodedata.normalize("NFKC", tb.norm(raw or ""))
    t = re.sub(r"[\u200b-\u200d\ufeff\u2060\u00ad]", "", t)
    decomposed = unicodedata.normalize("NFD", t)
    t = unicodedata.normalize("NFC", "".join(
        ch for i, ch in enumerate(decomposed)
        if not (unicodedata.category(ch) == "Mn" and i
                and decomposed[i - 1].isascii()
                and decomposed[i - 1].isalnum())))
    t = re.sub(r"[\ufe00-\ufe0f]", "", t)
    t = t.translate(str.maketrans({
        "æ": "ae", "Æ": "AE", "ø": "o", "Ø": "O", "đ": "d",
        "Đ": "D", "œ": "oe", "Œ": "OE", "ß": "ss", "ł": "l",
        "Ł": "L", "þ": "th", "Þ": "TH", "ð": "d", "Ð": "D",
        "ħ": "h", "Ħ": "H", "ŋ": "n", "Ŋ": "N", "ƒ": "f",
        "ɑ": "a", "ə": "e", "ʃ": "s", "ı": "i"}))
    t = re.sub(r"(?<=[A-Za-z])[^A-Za-z0-9]+(?=[A-Za-z])", "", t)
    t = re.sub(r"(?<=[一-龥ァ-ヶーぁ-ん])[^0-9一-龥ァ-ヶーぁ-ん（()）\[\]]+"
               r"(?=[一-龥ァ-ヶーぁ-ん])", "", t)
    _kata = "".join(chr(ord(ch) - 0x60) if "ァ" <= ch <= "ヶ"
                    else ch for ch in t)
    if t in ("", "―", "—", "-", "–", "‐", "－", "−", "ー"):
        return ("empty", None)
    # 注記参照が金額の前に置かれる形（（注3）229,941等）
    t = re.sub(r"^[（(](?:注|※)[^）)]*[）)]\s*"
               r"(?=[△▲-]?[\d,]{4,}|[△▲-]?[\d,]+\.\d)", "", t)
    # 注記参照列の値（(1）・10）・(6),(9) 等、2桁まで）は金額では
    # ない。3桁以上の括弧数値は括弧負数として下で読む
    if re.fullmatch(r"[（(]\d{1,2}[）)](?:[,、][（(]\d{1,2}[）)])*",
                    t) or \
            re.fullmatch(r"\d+[）)]", t) or \
            re.fullmatch(r"[（(]\d{1,2}(?:[,、]\d{1,2})+[）)]", t):
        return ("text", t)
    # 範囲表記（20％-50％・2.0～2.6・100.54円－120.75円）は
    # 単一数値として読まず文字列で保持する
    if re.fullmatch(r"[△▲-]?\s*[\d,]+(?:\.\d+)?\s*[%％円倍]?\s*"
                    r"[-－−～〜]\s*[\d,]+(?:\.\d+)?\s*[%％円倍]?", t) or \
            re.fullmatch(r"[～〜]\s*[\d,]+(?:\.\d+)?\s*[%％円]?", t) or \
            re.fullmatch(r"[\d,]+(?:\.\d+)?\s*[%％円]?\s*[～〜]", t):
        return ("text", t)
    # 括弧付き割合・倍率（加重平均の表示等）は負号と断定できない
    if re.fullmatch(r"[（(]\s*[\d,]+(?:\.\d+)?\s*[%％倍]\s*[）)]", t):
        return ("text", t)
    # 括弧付き小数は負数か内数表示か列の性質で決める
    if re.fullmatch(r"[（(][\d,]+\.\d+[）)]", t):
        return ("text", t)
    # 外貨表示は円換算を推測せず文字列で保持する
    if re.search(r"\d", t) and re.search(
            r"米ドル|加ドル|豪ドル|ドル|ユーロ|ポンド|人民元|"
            r"タイバーツ|バーツ|ウォン|ルピー|フラン|USD|EUR", t):
        return ("text", t)
    # 1株当たり金額・円銭表記
    m = re.fullmatch(r"([△▲-]?[\d,]+(?:\.\d+)?)\s*円\s*[/／]\s*株", t)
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
    if re.fullmatch(r"[△▲-]?[\d,]+(?:\.\d+)?"
                    r"(?:百万円|千円|億円|十億円|円)?"
                    r"[^0-9A-Za-z一-龥ァ-ヶーぁ-ん\s]"
                    r"[^0-9A-Za-z一-龥ァ-ヶーぁ-ん\s]"
                    r"[^0-9A-Za-z一-龥ァ-ヶーぁ-ん\s]", t):
        return ("bad", raw)
    # 主値＋括弧注記（40,000 (40,000)・100.00 (100.00)・
    # 40.20％ (間接所有)）は主値だけを数値として読む
    _ps, _pe = _BRACKET_CHARS
    _ps, _pe = _ps + "<", _pe + ">"
    m = re.fullmatch(r"(.+?)\s*[" + re.escape(_ps + "«‹“‘„")
                     + r"]([^" + re.escape(_pe + "»›”’")
                     + r"]*)[" + re.escape(_pe + "»›”’") + r"]", t)
    if m and not t.startswith(("（", "(")):
        inner = _cell_value(m.group(1))
        if inner[0] in ("amount", "amount_unit", "percent",
                        "decimal", "count"):
            # 括弧内に単位修飾がある形（1（百万円目安）等）は
            # 主値だけを正確な数値として読まない
            if (m.group(2) and re.search(r"様|估计|估算|估計|推估|估测|估量|测算|推测|ザックリ|ざっくり", m.group(2))) or \
                    (m.group(2) and not re.fullmatch(
                    r"[一-龥ァ-ヶーぁ-ん0-9,.\s%％]+",
                    m.group(2))) or re.search(
                    _MODIFIER_WORD
                    + r"|[~≈≒∼≃±～〜∽∿\u2190-\u25b1\u25b4-\u2bff"
                    r"\u02b0-\u02ff\u0300-\u036f\ufe4b-\ufe4f"
                    r"\u301c\u3030]", m.group(2),
                    re.IGNORECASE):
                return ("bad", raw)
            return inner
    # 修飾語＋数値（目安100・想定100等、単位の有無によらない）は
    # 正確な数値として読まない
    if re.fullmatch(
            r"(?:[^\w\s△▲(（\d]|" + _MODIFIER_WORD
            + r")[^0-9一-龥ァ-ヶーぁ-ん]*[△▲-]?[\d,]+"
            r"(?:\.\d+)?(?:百万円|千円|億円|十億円|円)?", t,
            re.IGNORECASE) or re.fullmatch(
            _MODIFIER_WORD
            + r"[^0-9一-龥ァ-ヶーぁ-ん]*[△▲-]?[\d,]+(?:\.\d+)?"
            r"(?:百万円|千円|億円|十億円|円)?", t) or re.fullmatch(
            r"[△▲-]?[\d,]+(?:\.\d+)?"
            r"[^0-9一-龥ァ-ヶーぁ-ん]*" + _MODIFIER_WORD, t) \
            or re.fullmatch(
            r"[△▲-]?[\d,]+(?:\.\d+)?"
            r"(?:百万円|千円|億円|十億円|円)"
            r"[^0-9一-龥ァ-ヶーぁ-ん]*" + _MODIFIER_WORD, t,
            re.IGNORECASE) or re.fullmatch(
            r"[△▲-]?[\d,]+(?:\.\d+)?"
            r"(?:百万円|千円|億円|十億円|円)?"
            r"[~≈≒∼≃±～〜∽∿\u2190-\u25b1\u25b4-\u2bff\ufe4b"
            r"\ufe4f]+", t) or re.match(
            r"[A-Za-z]{2,}[^0-9A-Za-z]*[△▲-]?[\d,]+", t) \
            or re.match(
            r"[一-龥ァ-ヶーぁ-ん]+値[^0-9一-龥ァ-ヶーぁ-ん]*"
            r"[△▲-]?[\d,]+", t) or re.match(
            _MODIFIER_WORD
            + r"[一-龥ァ-ヶーぁ-ん\s]*[A-Za-z]*[一-龥ァ-ヶーぁ-ん\s]*"
            r"[^0-9一-龥ァ-ヶーぁ-んA-Za-z]*[△▲-]?[\d,]+",
            unicodedata.normalize("NFC", "".join(
                ch for ch in unicodedata.normalize("NFD", t)
                if unicodedata.category(ch) != "Mn"
                or ch in "\u3099\u309a")),
            re.IGNORECASE) or re.match(
            _MODIFIER_WORD
            + r"[一-龥ァ-ヶーぁ-ん\s]*[A-Za-z]*[一-龥ァ-ヶーぁ-ん\s]*"
            r"[^0-9一-龥ァ-ヶーぁ-んA-Za-z]*[△▲-]?[\d,]+",
            _kata, re.IGNORECASE) or re.fullmatch(
            r"(?:百万円|千円|億円|十億円|円)[^0-9A-Za-z一-龥ァ-ヶーぁ-ん]*"
            + _MODIFIER_WORD, t, re.IGNORECASE) or re.fullmatch(
            r"(?:百万円|千円|億円|十億円|円)[^0-9A-Za-z一-龥ァ-ヶーぁ-ん]*"
            + _MODIFIER_WORD, _kata, re.IGNORECASE):
        return ("bad", raw)
    if re.search(r"様", t) and re.search(r"[0-9]", t) and \
            not re.search(r"様子|様々|多様|仕様|模様", t) or \
            re.match(r"様", t) or re.match(
            r"[^\x00-\x7f一-龥ァ-ヶーぁ-ん△▲]", t) \
            or re.match(r"[^\x00-\x7f][A-Za-z]{3,}", t) \
            or re.match(r"[A-Za-z]\s*[0-9]", t):
        return ("bad", raw)
    # 単位が前に置かれる形（百万円 460）
    m = re.fullmatch(r"(百万円|千円|億円|十億円|円)\s+(.+)", t)
    if m:
        try:
            return ("amount_unit",
                    (tb.parse_amount(m.group(2)), tb.UNITS[m.group(1)]))
        except ValueError:
            return ("bad", raw)
    m = _UNIT_SUFFIX_RE.match(t)
    if m and re.search(r"\d", m.group(1)):
        # ラベル＋金額単位（資本金 70百万円・普通配当 6円）。
        # 約・およそ等の概数表示は正確な数値として読まない
        prefix = re.match(r"^([^\d△▲(（-]*?)\s*"
                          r"([△▲(（-]?[\d,]+(?:\.\d+)?)$",
                          m.group(1))
        body = m.group(1)
        if prefix and prefix.group(1) and re.search(
                _MODIFIER_WORD
                + r"|[~≈≒∼≃±～〜∽∿\u2190-\u25b1\u25b4-\u2bff"
                r"\ufe4b\ufe4f\u0300-\u036f_]", prefix.group(1),
                re.IGNORECASE):
            return ("bad", raw)
        if prefix and prefix.group(1):
            body = prefix.group(2)
        try:
            return ("amount_unit", (tb.parse_amount(body),
                                    tb.UNITS[m.group(2)]))
        except ValueError:
            pass
        # 小数＋単位（「165.53円」「1.5百万円」）は小数として読む
        dm = re.fullmatch(r"([△▲(（-]?[\d,]+\.\d+)\s*[)）]?", body)
        if dm:
            neg = dm.group(1)[0] in "△▲(（-"
            num = float(re.sub(r"[^\d.]", "", dm.group(1)))
            num = -num if neg else num
            if tb.UNITS[m.group(2)] == 1:
                return ("decimal", num)
            return ("amount_unit", (num, tb.UNITS[m.group(2)]))
        return ("bad", raw)
    # 括弧の左右が混ざる負数（（2,140) 等）
    if len(t) >= 2 and t[0] in "(（" and t[-1] in ")）":
        try:
            return ("amount", -abs(tb.parse_amount(t[1:-1])))
        except (ValueError, TypeError):
            pass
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
        try:
            v = tb.parse_amount(m.group(1))
        except ValueError:
            v = None
        if v is not None:
            if m.group(2) == "千株":
                v *= 1000
            return ("count", v)
        neg = t[0] in "△▲-"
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
    if any(_cell_value(c)[0] in ("amount", "amount_unit", "percent",
                                  "decimal", "bad")
           or (_cell_value(c)[0] == "count" and not re.fullmatch(
               r"(?:19|20)\d{2}年", c or ""))
           for c in row[1:]):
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
                    isinstance(u, int) for u in _label_units([t]))):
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
            units |= {x for x in _label_units([c])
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


# 列・行ラベルに明示された単位。言い換えの列挙でなく構造で見る:
# 正規化（全角→半角・大小文字・記号ゆれ）したうえで、通貨・
# 次元標識を含む括弧書き・宣言語つきの形・接尾は全て単位宣言
# として解釈し、倍率＋通貨＋分母＋接尾（換算・相当・建て・
# ベース・で表示等）の文法に厳密に一致する場合だけ等価判定
# する。文法に一致しない単位様の宣言（¥百万のように順序が
# 違う形、ドル建て金額・豪ドルベース・円に換算・ポンド・
# スターリング・ユーロ圏通貨等）は推測で素通りさせず、表単位
# と一致しない値として返し unit_mismatch で止める
# （fail-closed）。外貨名は接頭辞＋通貨名の基部の一般形で見る
# （中国人民元・南アフリカランド等。接頭辞は列挙しない）
_UNIT_CURRENCY = r"(?:日本円貨|日本円|円貨|円|[Jj][Pp][Yy]|¥)"
_UNIT_MULTIPLIER = (
    r"(?:\d+(?:\.\d+)?(?:(?:千|百|十)(?:兆|億|万)|"
    r"兆|億|万|千|百|十)?|"
    r"[一二三四五六七八九十百千]+(?:兆|億|万)?"
    r"(?:[一二三四五六七八九十百千]+)?|兆|億|万)")
# 次元単位の文法はここを唯一の正本とし、ラベル単位・注記一般表の
# 次元宣言列・セル次元の判定は全てこの文法を共通に使う。列挙外の
# 物理次元（面積・距離・重量・容量・長さ・時間・濃度・温度等）が
# 金額列として読まれる形を、列側の別列挙では塞げないためである
_UNIT_DIMENSION = (r"(?:%|ポイント|[Pp][Tt]|件|株|名|人|社|個|口|倍|"
                   r"トン|台|店舗|世帯|戸|本|枚|頭|羽|匹|回|席|室|"
                   r"棟|筆|店|校|園|床|機|両|隻|基|組|式|点|票|通|"
                   r"部|冊|巻|着|足|丁|張|面|筋|束|箱|袋|缶|瓶|"
                   r"㎡|m2|m²|km2|km²|㎥|m3|m³|ha|坪|畳|町歩|反|歩|"
                   r"石|斗|升|合|貫|匁|度|回転|周|割|厘|"
                   r"km|cm|mm|m|kg|mg|g|t|リットル|ml|mL|L|l|"
                   r"時間|日数|日|年|月|週|分|秒|℃|℉|°C|°F|ppm|ppb|"
                   # SI 基本・組立単位とその日本語名、音・光等の
                   # 物理単位。記号は列識別子と紛れる大文字1文字
                   # （A・V・J等）を除き、照度lx・騒音dB・光度cd・
                   # 光束lmのような2文字以上の記号で判定する
                   r"kWh|Wh|kW|MW|GW|W|kHz|MHz|GHz|Hz|kcal|cal|"
                   r"kPa|MPa|GPa|Pa|kJ|MJ|kV|mV|mA|kΩ|Ω|ohm|"
                   r"lx|lm|cd|dB|Bq|Gy|Sv|kat|rad|sr|mol|Wb|°|"
                   r"rpm|ルクス|ルーメン|カンデラ|デシベル|ベル|"
                   r"ネーパー|アンペア|ボルト|オーム|ジュール|"
                   r"ニュートン|パスカル|ヘルツ|ケルビン|モル|"
                   r"ワット|クーロン|ファラド|ジーメンス|"
                   r"ウェーバ|テスラ|ヘンリー|ベクレル|グレイ|"
                   r"シーベルト|カタール|ラジアン|ステラジアン|"
                   r"カロリー|馬力|気圧|バール|トル|ガウス|"
                   r"ポアズ|ストークス|ダイン|エルグ|"
                   r"オングストローム|海里|ノット|フィート|"
                   r"インチ|ヤード|マイル|オンス|ガロン|"
                   r"バレル|エーカー|ヘクタール|アール)")
# 外貨名の基部。地域・国名の接頭辞は基部の前に任意に付く
_UNIT_FOREIGN_BASE = (
    r"(?:人民元|ドル|ユーロ|ポンド|ウォン|バーツ|ルピー|フラン|"
    r"ペソ|レアル|ルーブル|ディルハム|リヤル|クローネ|クローナ|"
    r"ズロチ|フォリント|コルナ|レウ|リラ|ランド|シリング|"
    r"ディナール|ドン|リンギット|ルピア|タカ|リエル|チャット|"
    r"テンゲ|ソム|マナト|ドラム|レフ|クーナ|デナール|レク|"
    r"スターリング|外貨|通貨単位|通貨|元|"
    r"[A-Za-z]{0,3}[\$€£])")
_UNIT_FOREIGN = (r"(?:(?:[A-Za-z]{1,4}|[一-龥ァ-ヶー・]{0,12}?)"
                 + _UNIT_FOREIGN_BASE
                 + r"|[A-Za-z]{3})")
# 単位そのものを変えない接尾の文法（換算・相当・建て・ベース・
# で表示等）。接尾がこの文法に一致しない単位様の形は等価と
# 確定できないため unit_mismatch 側に倒す
_UNIT_SUFFIX = (
    r"(?:(?:に|へ)?(?:換算|相当)(?:の|した|して)?"
    r"(?:額|金額|後|値|ベース)?|ベース|建て(?:金額|額)?|建|"
    r"で(?:表示|表記)|単位|通貨|表示|表記|額|金額|"
    r"[・、,，;；]?(?:税込|税別|税抜)|"
    r"・スターリング|圏通貨)*")
_UNIT_MARKER_RE = re.compile(
    r"円|jpy|¥|%|件|株|名|人|社|個|口|倍|トン|ドル|ユーロ|"
    r"ポンド|ウォン|バーツ|ルピー|フラン|ペソ|レアル|ルーブル|"
    r"ディルハム|リヤル|クローネ|クローナ|ズロチ|フォリント|"
    r"コルナ|レウ|リラ|ランド|シリング|ディナール|ドン|"
    r"リンギット|ルピア|タカ|リエル|チャット|テンゲ|ソム|"
    r"マナト|ドラム|レフ|クーナ|デナール|レク|スターリング|"
    r"元|外貨|通貨|単位|建て|ベース|換算|相当|ポイント|台|店舗|"
    r"世帯|戸|頭|羽|匹|回|席|室|棟|筆|本|枚|"
    r"[Uu][Ss][Dd]|[Ee][Uu][Rr]|[Gg][Bb][Pp]|[Cc][Hh][Ff]|"
    r"[Cc][Nn][Yy]|[Kk][Rr][Ww]|[Aa][Uu][Dd]|[Cc][Aa][Dd]|"
    r"[Hh][Kk][Dd]|[Tt][Ww][Dd]|[Ss][Gg][Dd]|"
    r"yen|Yen|YEN|dollars?|Dollars?|euros?|Euros?|"
    r"thousands?|millions?|billions?|trillions?|"
    r"Thousands?|Millions?|Billions?|Trillions?|\$|€|£")
_KANJI_DIGIT = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
                "六": 6, "七": 7, "八": 8, "九": 9}
_KANJI_PLACE = {"十": 10, "百": 100, "千": 1000}
_KANJI_SECTION = {"万": 10000, "億": 100000000,
                  "兆": 1000000000000}


def _norm_unit_text(text):
    t = unicodedata.normalize("NFKC", text or "")
    # 英字への結合記号（ha+結合アクセント等）は核の判定を
    # すり抜けるため落とす。和語の濁点等は保持する
    decomposed = unicodedata.normalize("NFD", t)
    t = unicodedata.normalize("NFC", "".join(
        ch for i, ch in enumerate(decomposed)
        if not (unicodedata.category(ch) == "Mn" and i
                and decomposed[i - 1].isascii()
                and decomposed[i - 1].isalnum())))
    t = t.replace("￥", "¥").replace(" ", "")
    # 括弧・引用符・区切り記号の変形を一般形へ寄せる。
    # 開き括弧類は（、閉じ括弧類は）、その他の記号は・とし、
    # 単位判定が文字の列挙に依存しないようにする
    keep = set("%¥$€£：:=（）［］｛｝【】〔〕〈〉《》「」『』<>＜＞"
               "・、,，;；〜~—-－/／|｜_→+＋*＊×&＃#@＠。"
               "㎡㎥℃℉°Ωµ²³")
    out = []
    for ch in t:
        if ch.isalnum() or ch in keep or \
                "一" <= ch <= "龥" or "ァ" <= ch <= "ヶ" or \
                ch == "ー" or "ぁ" <= ch <= "ん":
            out.append(ch)
        elif unicodedata.category(ch) in ("Ps", "Pi"):
            out.append("（")
        elif unicodedata.category(ch) in ("Pe", "Pf"):
            out.append("）")
        else:
            out.append("・")
    return "".join(out)


def _multiplier_value(token):
    if token[0].isdigit():
        value = 1.0
        m = re.fullmatch(r"(\d+(?:\.\d+)?)([兆億万千百十]*)",
                         token)
        value = float(m.group(1))
        for ch in m.group(2):
            value *= _KANJI_PLACE.get(
                ch, _KANJI_SECTION.get(ch, 1))
        return int(value) if value == int(value) else value
    total = section = number = 0
    for ch in token:
        if ch in _KANJI_DIGIT:
            number = _KANJI_DIGIT[ch]
        elif ch in _KANJI_PLACE:
            section += (number or 1) * _KANJI_PLACE[ch]
            number = 0
        else:
            total += (section + number or 1) * _KANJI_SECTION[ch]
            section = number = 0
    return total + section + number


def _parse_unit_expr(expr):
    """単位表現を円換算係数・別次元文字列・解釈不能文字列にする。

    単位様でなければ None。倍率＋通貨＋接尾の文法に厳密に
    一致する場合だけ係数を返し、外貨・他次元・順序違い・
    文法に一致しない接尾は表単位と一致しない文字列で返す。
    """
    t = _norm_unit_text(expr).rstrip("。")
    t = re.sub(r"(?:を|で)?(?:示して|表示して|表して)"
               r"(?:おります|います)$", "", t)
    t = re.sub(r"(?:しております|しています|いたしております|"
               r"であります|である|です|だ)$", "", t)
    t = re.sub(r"^(?:表示単位|金額単位|通貨単位|表示通貨|単位|"
               r"通貨|金額)[:：=は・]?", "", t)
    t = t.strip("・,、;；:：")
    if not t:
        return None
    # 分母つき（円／株・円・株等）は金額総額と別次元
    parts = re.split(r"[/／]", t, maxsplit=1)
    if len(parts) == 1:
        parts = re.split(r"[・,、]", t, maxsplit=1)
        if len(parts) > 1 and parts[1] in ("税込", "税別", "税抜"):
            parts = [parts[0]]
        elif len(parts) > 1 and not re.fullmatch(
                _UNIT_DIMENSION + r"|単位",
                parts[1]):
            parts = [t]
    if len(parts) > 1:
        base = _parse_unit_expr(parts[0])
        if isinstance(base, (int, float)):
            return f"{base}/{parts[1]}"
        return f"unknown:{t}" if _UNIT_MARKER_RE.search(t) \
            or _dimension_unit(t) is not None \
            or isinstance(base, str) else None
    m = re.fullmatch(r"(" + _UNIT_MULTIPLIER + r")?("
                     + _UNIT_CURRENCY + r")" + _UNIT_SUFFIX, t)
    if m:
        return _multiplier_value(m.group(1)) if m.group(1) else 1
    # SI接頭辞つき円（k円=千円、M円=百万円、G円=十億円）。
    # 小文字 m はミリ／百万のどちらか決められないため等価と
    # 確定せず unknown 側に倒す
    m = re.fullmatch(r"([kKMGT])(?:円|[Jj][Pp][Yy]|[Yy][Ee][Nn])"
                     + _UNIT_SUFFIX, t)
    if m:
        return {"k": 1000, "K": 1000, "M": 1000000,
                "G": 1000000000, "T": 1000000000000}[m.group(1)]
    # 英語の単位表現（in yen・in millions of yen・million yen・
    # JPY million等。倍率と通貨の順序によらず、円だけ係数を返す。
    # 外貨は unknown 側に倒す）
    m = re.fullmatch(
        r"(?:in)?(thousands?|millions?|billions?|trillions?)?"
        r"(?:of)?(yen|jpy|dollars?|usd|euros?|eur|pounds?|gbp|"
        r"yuan|cny|won|krw)"
        r"|(yen|jpy|dollars?|usd|euros?|eur|pounds?|gbp|yuan|cny|"
        r"won|krw)(thousands?|millions?|billions?|trillions?)",
        t, re.IGNORECASE)
    if m:
        scale = (m.group(1) or m.group(4) or "").lower().rstrip("s")
        factor = {"thousand": 1000, "million": 1000000,
                  "billion": 1000000000,
                  "trillion": 1000000000000}.get(scale, 1)
        currency = (m.group(2) or m.group(3)).lower()
        if currency in ("yen", "jpy"):
            return factor
        return f"unknown:{t}"
    # 次元単位（㎡・km・kg・リットル・m・時間・日・ppm・℃等）は
    # 金額総額と別次元として unknown で返す。数字＋年・月・日は
    # 期間表示（2016年・3月等）であり次元宣言ではない
    if _dimension_unit(t) is not None:
        return f"unknown:{t}"
    if _UNIT_MARKER_RE.search(t):
        return f"unknown:{t}"
    return None


def _dimension_unit(expr):
    """単位表現が次元単位なら正規化した次元名を、でなければ None。

    倍率（千株・千㎡等）と接尾（表示・単位等）は落として次元その
    ものを返す。注記一般表の次元宣言列とセル次元の照合は、列側の
    別列挙ではなくこの文法で判定する。
    """
    t = _norm_unit_text(expr).rstrip("。")
    if re.fullmatch(r"\d+(?:年|月|日)", t):
        return None
    m = re.fullmatch(r"(?:" + _UNIT_MULTIPLIER + r")?("
                     + _UNIT_DIMENSION + r")" + _UNIT_SUFFIX, t)
    if m:
        return "%" if m.group(1) in ("％", "%") else m.group(1)
    # 複合次元（km/h・m/s2・W/m2・kg・m・cd/m2等）は次元単位の
    # 商・積であり、単独では識別子と紛れる時間記号も分母では
    # 次元として読む
    token = (r"(?:(?:" + _UNIT_MULTIPLIER + r")?"
             + _UNIT_DIMENSION + r"[0-9²³]?|h|min|sec|s[0-9²³]?)")
    if re.fullmatch(token + r"(?:[/／・]" + token + r")+"
                    + _UNIT_SUFFIX, t):
        return t
    return None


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


_BRACKET_RE = re.compile(
    _BRACKET_OPEN + r"([^）)］\]」』〉》〕｝}>\u3011\u3017\u3019"
    r"\u301b\u301e\u301f\ufe5a\ufe5c\ufe5e\uff63＞»›]*)"
    + _BRACKET_CLOSE)
# 単位宣言の位置にある表現の文法（外貨・次元も含む）
_UNIT_CORE_RE = (
    r"(?:(?:"
    + _UNIT_MULTIPLIER + r")?(?:"
    + _UNIT_CURRENCY + r"|"
    + _UNIT_FOREIGN + r"|"
    + _UNIT_DIMENSION + r")"
    r"|[kKmMGT](?:円|[Jj][Pp][Yy]|[Yy][Ee][Nn])"
    r"|(?:in)?(?:thousands?|millions?|billions?|trillions?)?"
    r"(?:of)?(?:yen|jpy|dollars?|usd|euros?|eur|pounds?|gbp|"
    r"yuan|cny|won|krw)"
    r"|(?:yen|jpy|dollars?|usd|euros?|eur|pounds?|gbp|yuan|cny|"
    r"won|krw)(?:thousands?|millions?|billions?|trillions?)"
    r"|(?:Thousands?|Millions?|Billions?|Trillions?)?"
    r"(?:Yen|JPY|Dollars?|USD|Euros?|EUR|Pounds?|GBP))"
    + _UNIT_SUFFIX)
_UNIT_CORE_FULL_RE = re.compile(r"^" + _UNIT_CORE_RE + r"$",
                                re.IGNORECASE)
# 文末・ラベル末尾の単位表現（事業A千円・売上高は豪ドルで
# 表示しております・円換算で表示しております等）
_UNIT_TAIL_RE = re.compile(
    r"((?:(?:"
    + _UNIT_MULTIPLIER + r")?(?:"
    + _UNIT_CURRENCY + r"|"
    + _UNIT_FOREIGN + r"|%|㎡|㎥|km|kg|mg|cm|mm|ppm|ppb|℃|"
    # カタカナ単位名はモジュール等の語尾と紛れるため末尾判定に
    # 入れない（括弧書きの次元判定では単位文法で見る）
    r"リットル|kWh|lx|dB|lm|cd|Pa|Hz|mol|坪|畳)"
    r"|[kKMGT](?:円|[Jj][Pp][Yy])"
    r"|(?:in)?(?:thousands?|millions?|billions?|trillions?)?"
    r"(?:of)?(?:yen|jpy|dollars?|usd|euros?|eur)"
    r"|(?:yen|jpy|dollars?|usd|euros?|eur)"
    r"(?:thousands?|millions?|billions?|trillions?))"
    + _UNIT_SUFFIX
    + r"(?:で(?:表示|表記))?"
    r"(?:しております|しています|いたしております|"
    r"であります|である|です)?)$")


# 値の意味を変える修飾の文法（近似・範囲・上限下限・見込み予定・
# 換算前・率）。単位核にこれが付く形は、単位そのものが表単位と
# 同じでも等価と厳密解釈できないため unit_mismatch 側に倒す。
# 百万円未満・百万円程度・百万円換算前・百万円見込み・百万円毎・
# 円換算前等は、修飾の言い換えを列挙するのではなく「単位核＋
# 等価接尾でない修飾」という構造で止める
_UNIT_MODIFIER = (
    r"(?:未満|以下|以上|以内|超え|超|余り|余|ほど|くらい|"
    r"ぐらい|近辺|前後|程度|概算|概数|概ね|おおむね|およそ|"
    r"ほぼ|約|弱|強|"
    r"水準|規模|見込み|見込|見通し|予定|予想|予測|目標|計画|"
    r"予算|上限|下限|最大|最小|暫定|速報|未監査|監査前|"
    r"確定前|修正前|訂正前|換算前|切り捨て前|切捨て前|"
    r"四捨五入前|丸め前|毎月|毎年|毎日|毎期|毎回|毎|"
    r"当たり|あたり|台)")
_UNIT_ANY_CORE = (r"(?:" + _UNIT_CURRENCY + r"|" + _UNIT_FOREIGN
                  + r"|" + _UNIT_DIMENSION + r")")


def _modified_unit_value(core):
    """単位核＋修飾／修飾＋単位核の形なら unknown を返す。

    倍率つき単位核（百万円・千ドル・千株等）に等価接尾でない
    修飾が付く形は修飾の種類によらず止める。倍率なしの単位核は
    修飾の文法・後置倍率（ユーロ千・US$千等）・通貨ペア
    （ドル円等）が付く場合だけ止め、円安・ドル高のような市場
    条件の語は単位宣言としない。修飾が単位核の前に付く形
    （約百万円・上限百万円等）も同じく止める。
    """
    if re.fullmatch(r"(?:" + _UNIT_MULTIPLIER + r")(?:"
                    + _UNIT_CURRENCY + r"|" + _UNIT_FOREIGN
                    + r").+", core):
        return f"unknown:{core}"
    # 倍率＋次元は修飾が付く場合だけ止める（2014年4月1日の
    # ような日付・期間表示を単位宣言と誤認しないため）
    if re.fullmatch(r"(?:" + _UNIT_MULTIPLIER + r")"
                    + _UNIT_DIMENSION + _UNIT_MODIFIER + r".*",
                    core):
        return f"unknown:{core}"
    if re.fullmatch(_UNIT_ANY_CORE + _UNIT_MODIFIER + r".*",
                    core):
        return f"unknown:{core}"
    if re.fullmatch(r"(?:" + _UNIT_CURRENCY + r"|"
                    + _UNIT_FOREIGN + r")"
                    r"(?:千|万|億|兆|百|十)", core):
        return f"unknown:{core}"
    if re.fullmatch(r"(?:" + _UNIT_CURRENCY + r"|"
                    + _UNIT_FOREIGN + r")"
                    r"(?:" + _UNIT_CURRENCY + r"|"
                    + _UNIT_FOREIGN + r")", core):
        return f"unknown:{core}"
    m = re.fullmatch(
        r"(?:" + _UNIT_MODIFIER
        + r"|月額|年額|日額|週額|月次|年次|日次|週次|"
        r"税引前|控除前|調整前|消去前|未換算)(?:金額|額)?"
        r"((?:" + _UNIT_MULTIPLIER + r")?" + _UNIT_ANY_CORE
        + r")", core)
    if m:
        return f"unknown:{core}"
    # 金額名詞＋単位核（金額百万円・残高千円等）は単位核その
    # ものの宣言として解釈する
    m = re.fullmatch(
        r"(?:金額|残高|価額|売上高|総額|純額|評価額)"
        r"((?:" + _UNIT_MULTIPLIER + r")?(?:"
        + _UNIT_CURRENCY + r"|" + _UNIT_FOREIGN + r"))", core)
    if m:
        v = _parse_unit_expr(m.group(1))
        return v if v is not None else f"unknown:{core}"
    # 前置修飾の一般形: 等価と確定できる接頭（範囲・期間・換算
    # 完了・調整完了）以外が単位核の前に付く形は、修飾の言い
    # 換え（概ね百万円・年換算百万円等）によらず止める。単位核
    # そのもの（米ドル等の外貨名を含む）は対象にしない
    if not _UNIT_CORE_FULL_RE.match(core):
        # 次元核（日・部・両等）で終わる日付・区分名は対象にしない。
        # 前置修飾で止めるのは通貨核の場合だけである
        m = re.fullmatch(
            r"(.+?)((?:" + _UNIT_MULTIPLIER + r")?(?:"
            + _UNIT_CURRENCY + r"|" + _UNIT_FOREIGN + r"))", core)
        if m and m.group(1) not in (
                "連結", "個別", "合計", "当期", "前期", "換算後",
                "円換算後", "調整後", "消去後", "控除後") and not (
                # EBIT・EBITDA等の英字略語は通貨コードではない
                re.fullmatch(r"[A-Za-z]+", core)):
            return f"unknown:{core}"
    if core in ("換算前", "換算前額", "未換算"):
        return f"unknown:{core}"
    return None


_UNIT_PREFIX = (r"(?:連結|個別|合計|当期|前期|円換算後|換算後|"
                r"調整後|消去後|控除後)")
# 倍率つき単位核（千円・百万円・千株等。倍率は千・万等の
# 位取りを含む形だけとし、日付の年月日は単位核にしない）と
# 倍率なしの通貨・外貨核、%核
_UNIT_CORE2 = (
    r"(?:(?:\d+(?:\.\d+)?(?:千|百|十)(?:兆|億|万)?|"
    r"(?:\d+(?:\.\d+)?)?(?:兆|億|万)|"
    r"[一二三四五六七八九十百千]+(?:兆|億|万)?)(?:"
    + _UNIT_CURRENCY + r"|" + _UNIT_FOREIGN + r"|"
    + _UNIT_DIMENSION + r")|"
    + _UNIT_CURRENCY + r"|" + _UNIT_FOREIGN + r"|%|ポイント)")
_UNIT_FRONT_MODIFIER = (
    r"(?:推定|実質|名目|年換算|月換算|日換算|税引後|税引前|"
    r"外貨換算|円換算|換算|調整前|消去前|控除前|未換算|"
    r"大体|近く|大凡|大方|略|想定|暫定|概算|見込|月額|"
    r"年額|日額|週額|仮|任意|"
    + _UNIT_MODIFIER[3:-1] + r")")
# 等価と確定できない修飾の語彙（前置修飾＋言い換え）。ラベル・
# 金額セルの判定はこの語彙を共通に使う
_BRACKET_CHARS = (
    "".join(chr(c) for c in range(0x10000)
            if unicodedata.category(chr(c)) == "Ps"),
    "".join(chr(c) for c in range(0x10000)
            if unicodedata.category(chr(c)) == "Pe"))
_MODIFIER_WORD = (r"(?:目安|凡そ|凡|アバウト|ラフ|だいたい|"
                  r"おおよそ|あらかた|ざっと|ざっくり|大まか|"
                  r"おおまか|おおかた|あらまし|近似|推計|推算|"
                  r"試算|見積もり|見積|仮定|見当|見通|予報|展望|"
                  r"丸め|四捨五入|切り上げ|切り捨て|切捨て|"
                  r"端数処理|目安値|概算値|近似値|推定値|"
                  r"見込み額|想定内|予定額|目標額|から欄補い|空欄つめ|空き欄ウメ|欠欄ウメ|期間中位|中位額|空欄詰め|空欄おぎない|通算中位|中位個数|空欄補い|から欄つめ|累積中位|中位数|空欄ウメ|から欄ウメ|累計中位|中位値|循環因子|こーるどでっく|空白ウメ|から欄うめ|累計中位値|空所うめ|估量|测算|推测|空白うめ|循環要素|累計中央値|ほっとでっく|ざっくり|空白埋め|空欄うめ|空所埋め|循環要因|循環成分|循環除去|累積中央値|累計平均|拡張平均|拡大平均|全期間平均|期間平均|窓平均|後方平均|前方平均|中心平均|典型額|標準額|基準額|正常額|定常額|巡航額|収益力|分け前|配り前|頭数割り|代入値|欠測代入|欠損代入|年換算値|実質換算|名目換算|基準価格|ストレス値|下振れ値|上振れ値|悲観値|楽観値|埋め戻し|曜日要因|休日要因|趨勢値|循環値|推估|估算|估計|約数|概数|コールドデック|中心中央値|ローリング中央値|基準値|正常値|定常収益力|巡航収益力|構造収益力|潜在収益力|ストレステスト|上振れシナリオ|悲観シナリオ|稼働要因|割り付け計算|空欄埋め|欠落埋め|埋め草|つじつま合わせ|辻褄合わせ|帳尻合わせ|数合わせ|景気循環|循環調整|不規則調整|暦日数|稼働調整|休日調整|曜日調整|閏年|累積平均|後方中央値|代表値|典型値|標準値|経常収益力|コア収益力|持続収益力|分け配り|平均代入|単一代入|確率的代入|ホットデック|ハイパス|バンドパス|基準年価格|固定価格|連鎖価格|ストレス分析|下振れ|ブートストラップ|ジャックナイフ|リサンプリング|埋戻し|暦日要因|営業日要因|稼働日要因|代入法|弾力性|中心値|変動除去|要因除去|配り|最頻値|後方移動平均|中心化移動平均|単純算術平均|中心移動平均|カーネル平滑|四半期換算|穴埋|埋め戻し|欠損埋め|変動調整|季節因子|暦日調整|営業日数|稼働日数|振り分|割振り|配り分け|分け合い|算術平均|二乗平均|移動中央値|ローパス|循環変動|不規則変動|内挿|多重代入|回帰代入|正常化|標準化|基準化|モンテカルロ|感度|シナリオ分析|季節除去|暦要因|均等配り|調整済み|実質値|物価調整|為替調整|構造的収益力|経常的収益力|うるう年調整|欠損補填|指数加重|桁丸め|中央値推計|きりの良い|調整額ベース|穴埋め|埋め合わせ|補てん|季節変動|季節要因|振り分け|振分|割り振り|按配|分配|分担|均等割り|比例割り|頭割り|山分け|ローリング平均|トレーリング平均|有効数字|実力|基礎的収益力|正常収益力|平常値|トレンド|季節性|暦調整|営業日調整|稼働日調整|年率化|単純平均|加重平均|幾何平均|調和平均|回帰値|モデル値|シミュレーション|感応度|感度分析|きりがいい|調整値|補填|補充|指数平滑|季節調整|週割り|時間割り|日割|月割り|配分|割付|割当|割り当て|丸み|平滑|平準化|実力値|欠測|大体|要約|補完|補正|平滑化|ならし|均し|移動平均|日割り|きりのいい数字|きれいな数字|丸めた数字|配賦計算|ざっくり目|ざっくり|概算的|仮置き|切上げ|切下げ|切り下げ|端数|類推|外挿|計画値|暫定値|推計値|ざっくり値|仮決め|丸い数字|概形|補間|補外|按分|配賦|予算値|目標値|速報値|概数値|大略|見込み値|想定値|類推値|換算値|"
                  r"approx(?:imately)?|about|around|almost|"
                  r"circa|ca|c(?=[^a-z])|near|close ?to|closeto|"
                  r"of ?the ?order ?of|oftheorderof|on ?the ?order ?of|ontheorderof|in ?the ?region ?of|intheregionof|in ?the ?vicinity ?of|inthevicinityof|in ?round ?numbers|inroundnumbers|ballpark|more ?or ?less|moreorless|estimated?|estimate|est|"
                  r"forecast|projected|roughly|nearly|constantprice|workingday|tradingday|leapyear|roughvalue|envelopevalue|magnitudevalue|roundvalue|ewma|backofenvelope|backoftheenvelope|orderofsize|withinrange|moreless|plusminus|givetake|roundterms|highside|lowside|centraltendency|fingerintheair|midpoint|roughandready|deseasonalise|deseasonalises|deseasonalisation|constantprices|coreearnings|constantfx|neutralcurrency|comparablebasis|deseasonalize|deseasonalizes|deseasonalization|annualize|annualise|annualizes|annualises|detrend|realterms|constantcurrency|likeforlike|organicgrowth|coreprofit|normalization|normalise|normalize|adjusting|adjusts|annualising|annualisation|annualization|smooth|smoothened|detrended|deseasonalized|deseasonalised|deseasonalising|apportion|extrapolate|interpolate|impute|prorate|over|under|above|below|wellunder|wellover|slightlybelow|alittlebelow|abitbelow|farunder|justshy|ashadebelow|smoothing|normalisation|normalised|normalizing|prorating|apportioning|interpolating|extrapolating|imputing|adjusted|adjustment|seasonally|annualised|annualized|runrate|proforma|illustrative|scenario|sensitivity|unaudited|rounding|slightlyover|alittleover|exceeding|maximum|apportionment|extrapolation|imputation|underlying|roundish|rounded|roundfigures?|roundnumbers?|roughfigures?|magnitudeorder|justbelow|justabove|slightlyunder|abitunder|intheregion|inthevicinity|atminimum|atmaximum|minimum|ceiling|floorvalue|closish|roughish|prorated|prorata|apportioned|interpolated|extrapolated|imputed|smoothed|normalized|interpolation|roundly|guesstimate|neighbourhood|neighborhood|justunder|justover|giveortake|plusorminus|upto|atmost|atleast|provisional|preliminary|tentative|nominal|guidance|target|budget|outlook|closeenough|orderofmagnitude|inroundfigures?|roundedto|roundingto|closeinvalue|justshyof|ashadeunder|ashadeover|northof|southof|inexcessof|nomorethan|nolessthan|atthemost|attheleast|provisionally|preliminarily|tentatively|nominally|guidancevalue|targetvalue|budgeted|outlookvalue|"
                  + _UNIT_FRONT_MODIFIER[3:-1] + r")")
_UNIT_FRONT_RE = re.compile(
    r"^(.*?)(" + _UNIT_CORE2 + r")(.*)$")
_UNIT_FRONT_EQ_RE = re.compile(
    r"^((?:" + _UNIT_PREFIX
    + r"|[^0-9A-Za-z一-龥ァ-ヶーぁ-ん%¥$€£]+)+)("
    + _UNIT_CORE2 + r")(.*)$")


def _prefixed_unit_value(core):
    """前置要素＋単位核＋後続の形なら単位の値を返す。

    前置要素は種類を列挙せず、単位核の前に付く任意の文字列
    として受ける。等価接頭と区切りだけが前置し、後続が等価
    接尾の文法に一致する場合だけ単位核（倍率・通貨・次元）
    を表単位との照合へ渡し、それ以外（漢字・ひらがなの修飾
    を含む前置、等価接尾文法外の後続）は unknown で止める。
    倍率なしの通貨・外貨核に前置が無く後続が等価接尾でない
    形（円安・元本等）は単位宣言としない。
    """
    m = _UNIT_FRONT_EQ_RE.match(core) or \
        _UNIT_FRONT_RE.match(core)
    if m:
        front, unit, trailing = m.groups()
        residue = re.sub(_UNIT_PREFIX, "", front)
        residue = re.sub(r"[^0-9A-Za-z一-龥ァ-ヶーぁ-ん]+", "",
                         residue)
        if front or re.fullmatch(_UNIT_SUFFIX, trailing) \
                or re.search(r"(?:千|百|十|兆|億|万)", unit) \
                or re.search(_UNIT_CORE2 + r"|程度|相当|換算",
                             trailing):
            if not residue and re.fullmatch(_UNIT_SUFFIX,
                                           trailing):
                return _parse_unit_expr(unit)
            return f"unknown:{core}"
    # 倍率なしの次元核（個別株程度・個別km等）。子会社数・
    # 店舗数のような件数名詞（次元＋数）は対象にしない
    for dm in re.finditer(_UNIT_DIMENSION, core):
        front, unit = core[:dm.start()], dm.group(0)
        trailing = core[dm.end():]
        if trailing.startswith("数") and not re.search(
                r"程度|相当|換算|建て|ベース|弱|ほど|くらい|"
                r"ぐらい|前後|概ね|おおむね|ほぼ|約",
                trailing[1:]):
            continue
        if not front and trailing and not re.match(
                r"(?:程度|相当|換算|建て|ベース|水準|推定|弱|"
                r"ほど|くらい|ぐらい|前後|概ね|おおむね|ほぼ|約)",
                trailing):
            continue
        residue = re.sub(_UNIT_PREFIX, "", front)
        residue = re.sub(r"[^0-9A-Za-z一-龥ァ-ヶーぁ-ん]+", "",
                         residue)
        if residue and trailing and not re.match(
                r"(?:程度|相当|換算|建て|ベース|水準|推定|弱|"
                r"ほど|くらい|ぐらい|前後|概ね|おおむね|ほぼ|約|"
                r"数(?:程度|相当|換算|弱|ほど|くらい|前後))",
                trailing):
            # 自己株式控除後のような通常語は対象にしない
            continue
        if not residue and re.fullmatch(_UNIT_SUFFIX, trailing):
            return _parse_unit_expr(unit)
        return f"unknown:{core}"
    return None


def _unit_declaration_value(expr):
    """宣言位置の表現が単位宣言ならその値を、でなければ None。

    括弧書き・区切り接尾の中に通貨・次元標識が含まれるだけでは
    宣言ではない（自己株式控除後・消去又は全社・社外取締役を
    除く等）。単位の文法に一致するか、通貨記号・宣言語で始まる
    場合だけ宣言として解釈し、等価と確定できないものは
    unit_mismatch 側に倒す。
    """
    t = _norm_unit_text(expr).rstrip("。")
    t = re.sub(r"(?:を|で)?(?:示して|表示して|表して)"
               r"(?:おります|います)$", "", t)
    t = re.sub(r"(?:しております|しています|いたしております|"
               r"であります|である|です|だ)$", "", t)
    core = re.sub(r"^(?:表示単位|金額単位|通貨単位|表示通貨|単位|"
                  r"通貨|金額)[:：=は・]?", "", t).strip(
                      "・,、;；:：()（）[]［］{}｛｝<>＜＞「」『』")
    if not core:
        return None
    if _UNIT_CORE_FULL_RE.match(core) or \
            re.fullmatch(_UNIT_CORE_RE + r"[/／・,、][^/／・,、]+",
                         core):
        # CIS・EPSのような通貨でない3文字略語や20年のような
        # 期間表示は、文法の形だけでは単位宣言としない
        return _parse_unit_expr(expr)
    v = _modified_unit_value(core)
    if v is not None:
        return v
    v = _prefixed_unit_value(core)
    if v is not None:
        return v
    if core[0] in "¥$€£%" or re.match(
            r"^(?:表示単位|金額単位|通貨単位|表示通貨|単位|通貨|"
            r"金額)[:：=は]", t):
        return _parse_unit_expr(expr)
    # 単位様だが文法に一致しない括弧書き（一万万円等）も宣言
    # として解釈し、等価と確定できないものは unknown で止める。
    # 自己株式控除後・消去又は全社・円安等は単位の形で終わら
    # ないか単位の形で始まらないため宣言ではない
    if len(core) <= 20 and _UNIT_MARKER_RE.search(core) and \
            re.match(r"^(?:\d|[一二三四五六七八九十百千兆億万]|"
                     r"¥|\$|€|£|%|in|thousands?|millions?|"
                     r"billions?|trillions?|yen|jpy|usd|eur|gbp|"
                     r"円|ドル|ユーロ|ポンド|ウォン|バーツ|ルピー|"
                     r"フラン|ペソ|レアル|ルーブル|元|ポイント|"
                     r"件|株|名|人|社|個|口|倍|トン|台|店舗)",
                     core, re.IGNORECASE) and re.search(
                r"(?:円|jpy|¥|%|ポイント|pt|件|株|名|人|社|個|口|"
                r"倍|トン|台|店舗|ドル|ユーロ|ポンド|ウォン|"
                r"バーツ|ルピー|フラン|ペソ|レアル|ルーブル|元|"
                r"通貨|単位|建て|ベース|換算|相当|usd|eur|gbp|"
                r"yen|dollars?|euros?)"
                r"(?:換算|相当|建て|ベース|単位|表示|表記|額|"
                r"金額|税込|税別|税抜)*$", core, re.IGNORECASE):
        v = _parse_unit_expr(expr)
        return v if v is not None else f"unknown:{core}"
    return None


def _label_units(texts):
    """ラベル群に明示された単位の集合（係数または別次元文字列）。"""
    units = set()
    for text in texts:
        t = _norm_unit_text(text).rstrip("。")
        # 括弧書き: 単位宣言の位置にある括弧だけを解釈する
        for content in _BRACKET_RE.findall(t):
            v = _unit_declaration_value(content)
            if v is not None:
                units.add(v)
        # 括弧書きの修飾＋単位核（日本（目安）百万円相当等）は
        # 括弧内が等価接頭でない限り止める
        m = re.search(
            _BRACKET_OPEN
            + r"([^）)］\]」』〉》〕｝}>\u3011\u3017\u3019"
            r"\u301b\u301e\u301f\ufe5a\ufe5c\ufe5e\uff63"
            r"＞»›]*)" + _BRACKET_CLOSE
            + r"[・、,，;；:：=〜~—\-－/／|｜_→+＋*＊×&＃#@＠]*"
            r"(?:" + _UNIT_PREFIX
            + r"[・、,，;；:：=〜~—\-－/／|｜_→+＋*＊×&＃#@＠]*)?"
            + _UNIT_CORE2
            + r"(?:相当|換算後|換算|建て|ベース|額|単位|表示)?",
            t)
        if m and not re.fullmatch(
                r"(?:" + _UNIT_PREFIX
                + r"|[^0-9A-Za-z一-龥ァ-ヶーぁ-ん]+)+",
                m.group(1)):
            units.add(f"unknown:{m.group(0)}")
        # 修飾＋括弧内単位核（日本目安（百万円相当）等）は
        # 括弧の前の和語列が修飾の形なら止める
        m = re.search(
            r"^(.+?)" + _BRACKET_OPEN + r"(?:" + _UNIT_PREFIX
            + r"[・、,，;；:：=〜~—\-－/／|｜_]*)?"
            + _UNIT_CORE2
            + r"(相当|換算後|換算|建て|ベース|額|単位|表示|"
            r"程度|弱|ほど|くらい|ぐらい|前後|概ね|おおむね|"
            r"ほぼ|約|大体|近く|水準|推定|強)?"
            + _BRACKET_CLOSE + r"$", t)
        if m:
            seg = re.sub(r"[^0-9A-Za-z一-龥ァ-ヶーぁ-ん]+", "",
                          m.group(1))
            wm = re.search(r"([一-龥ァ-ヶーぁ-ん]+)$", seg)
            if wm and not seg.endswith(
                    ("金額", "残高", "構成比", "割合", "比率",
                     "百分比", "百分率", "高", "額", "益", "損",
                     "費", "原価", "計")) and not re.fullmatch(
                    _UNIT_PREFIX, seg) and (
                    re.search(r"[0-9A-Za-z]", seg[:wm.start()])
                    or len(wm.group(1)) >= 1):
                units.add(f"unknown:{m.group(0)}")
        # 括弧内修飾＋単位核・次元核（日（目安株表示）等）は
        # 括弧内の核の前に等価接頭以外の和語があれば止める
        for content in _BRACKET_RE.findall(t):
            if re.fullmatch(
                    r"(?:" + _UNIT_PREFIX
                    + r"[・、,，;；:：=〜~—\-－/／|｜_]*)?"
                    + _UNIT_CORE2
                    + r"(?:相当|換算後|換算|建て|ベース|額|"
                    r"単位|表示)?", content) or \
                    isinstance(_parse_unit_expr(content), int):
                continue
            m = re.search(
                r"^(.+?)((?:" + _UNIT_CORE2 + r"|"
                + _UNIT_DIMENSION + r")"
                r"(?:相当|換算後|換算|建て|ベース|額|単位|"
                r"表示)?)$", content)
            if m and not re.fullmatch(
                    r"(?:" + _UNIT_PREFIX
                    + r"|[^0-9A-Za-z一-龥ァ-ヶーぁ-ん]+)+",
                    m.group(1)):
                units.add(f"unknown:{content}")
        # 宣言語つきの形（金額単位：円・単位は円等）は位置を問うが、
        # 値は単位表現の範囲だけを取り、後続の文を混ぜない
        for m in re.finditer(
                r"(?:表示単位|金額単位|通貨単位|表示通貨|金額|単位|"
                r"通貨)[:：=は](" + _UNIT_CORE_RE
                + r"|¥[^、。）)］\]」』〉》〕｝}>]{1,6})"
                r"(?=$|[、。）)］\]」』〉》〕｝}>]|です|であります|"
                r"である|しております|しています|を|に|は|が|"
                r"評価損|評価益|売上高|営業利益|経常利益|純利益|"
                r"残高|金額)", t):
            v = _parse_unit_expr(m.group(1))
            if v is not None:
                units.add(v)
        # 区切り接尾（事業A_円・事業A-円・事業A／円・事業A:円等）。
        # 括弧書きの中身は括弧側で解釈済みのため接尾から除く。
        # 文の最後の節（当社の投資有価証券です等）は宣言ではない
        bare = _BRACKET_RE.sub("", t).rstrip(
            ")］」』〉》〕｝}>")
        m = re.search(r"[_／/・\-—,，、;；|｜:：=]"
                      r"([^_／/・\-—,，、;；|｜:：=]+)$", bare)
        if m and not re.search(
                r"(?:する|した|しております|しています|であります|"
                r"である|です|ます)$", m.group(1)):
            v = _unit_declaration_value(m.group(1))
            if v is not None:
                units.add(v)
        # 単位表現で終わる形（事業A円・売上高千円単位・
        # 百万円で表示しております・豪ドルで表示しております等）。
        # ブランド・還元のようにラベル全体が通貨名の基部で終わる
        # 語である形は単位宣言ではない
        m = _UNIT_TAIL_RE.search(bare)
        if m and not (m.start() == 0 and re.fullmatch(
                r"[ァ-ヶー]{1,2}(?:ランド|ドル|元|ドン|レク)",
                m.group(1))):
            expr = m.group(1)
            if len(t) > 30 or "。" in (text or ""):
                expr = re.sub(
                    r"^[△▲-]?[\d,]+(?=[十百千万億兆])", "", expr)
            v = _parse_unit_expr(expr)
            if v is not None:
                units.add(v)
        # 単位核＋修飾で終わる形（事業A百万円程度・売上高は
        # 円換算前で表示しております・事業Aユーロ千等）も、
        # 括弧書きと同じ構造で unit_mismatch 側に倒す
        m = re.search(
            r"((?:(?:" + _UNIT_MULTIPLIER + r")?"
            + _UNIT_CURRENCY + r"|ドル|ユーロ|ポンド|ウォン|"
            r"バーツ|ルピー|フラン|ペソ|レアル|ルーブル|人民元|"
            r"外貨|[A-Za-z]{0,3}[\$€£]|usd|eur|gbp|%|㎡|㎥|"
            r"lx|dB|lm|cd|Pa|Hz|mol|坪|畳)"
            + _UNIT_MODIFIER
            + r"|(?:" + _UNIT_MODIFIER
            + r"|月額|年額|日額|週額|月次|年次|日次|週次|"
            r"年換算|月換算|日換算|税引前|控除前|調整前|消去前|"
            r"未換算)(?:金額|額)?"
            r"(?:(?:" + _UNIT_MULTIPLIER + r")?"
            + _UNIT_CURRENCY + r")"
            r"|(?:ドル|ユーロ|ポンド|ウォン|バーツ|ルピー|"
            r"フラン|ペソ|レアル|ルーブル|人民元|外貨|"
            r"[A-Za-z]{0,3}[\$€£]|usd|eur|gbp)"
            r"(?:千|万|億|兆))"
            r"(?:で(?:表示|表記)|として(?:表示|表記))?"
            r"(?:しております|しています|であります|である|"
            r"です)?$", bare, re.IGNORECASE)
        if m:
            units.add(f"unknown:{m.group(1)}")
        m = re.search(r"[a-z0-9](%|件|株|名|人|個|口|倍)$",
                      bare)
        if m:
            units.add(f"unknown:{m.group(1)}")
        # 括弧なしで単位核＋等価接尾文法外の後続が末尾に付く
        # 形（事業A個別千株程度、閉じ括弧で括弧外に残った
        # 次元核等）も止める
        bare2 = bare.rstrip(")］」』〉》〕｝}>】〗〙〛﹚﹜）")
        m = re.search(
            r"((?:\d+(?:\.\d+)?(?:千|百|十)(?:兆|億|万)?|"
            r"(?:\d+(?:\.\d+)?)?(?:兆|億|万)|"
            r"[一二三四五六七八九十百千]+(?:兆|億|万)?)(?:"
            + _UNIT_CURRENCY + r"|" + _UNIT_FOREIGN
            + r"|" + _UNIT_DIMENSION + r")|%|ポイント)(.*)$",
            bare2)
        if m and not re.search(
                r"(?:年|月|日|週|時間|分|秒)$", m.group(1)):
            # 単位核直前に等価接頭があり、その後に修飾等の
            # 残余が挟まる形（連結おおむね百万円相当等）は止める
            before = bare2[:m.start()]
            pm = None
            for pm in re.finditer(_UNIT_PREFIX, before):
                pass
            residue = ""
            # 修飾語は列挙せず、ラベル名（英数字を含む）の後に
            # 付く短い和語を修飾として扱う（事業A目安・
            # 事業Aアバウト等）。等価接頭と区切りだけが前置する
            # 場合だけ通す
            def _modifier_tail(seg):
                seg = re.sub(
                    r"[^0-9A-Za-z一-龥ァ-ヶーぁ-ん]+", "", seg)
                seg = re.sub(r"[0-9]+$", "", seg)
                wm = re.search(r"([一-龥ァ-ヶーぁ-ん]+)$", seg)
                # 単位核の前の和語はラベル名か修飾か区別
                # できない（日目安百万円・日本凡百万円等）ため、
                # 和語があれば止める。括弧書きの単位宣言
                # （日本（百万円）等）は対象外
                return bool(wm)
            if re.search(
                    r"(?:金額|単位|通貨)[:：=]$",
                    before.rstrip()):
                residue = ""
            elif pm:
                residue = re.sub(
                    r"[^0-9A-Za-z一-龥ァ-ヶーぁ-ん]+", "",
                    before[pm.end():])
                if not residue and (
                        re.search(
                            r"(?:[ぁ-ん]{2,}|"
                            + _UNIT_FRONT_MODIFIER + r")$",
                            re.sub(
                                r"[^0-9A-Za-z一-龥ァ-ヶーぁ-ん]+$",
                                "", before[:pm.start()]))
                        or _modifier_tail(before[:pm.start()])):
                    # 修飾＋接頭（目安連結百万円相当等）
                    residue = "modifier"
            elif _modifier_tail(before) or re.search(
                    _UNIT_FRONT_MODIFIER + r"$", re.sub(
                        r"[^0-9A-Za-z一-龥ァ-ヶーぁ-ん]+$", "",
                        before)):
                # 修飾だけ・修飾＋区切り（目安・百万円相当等）
                residue = "modifier"
            if residue:
                units.add(f"unknown:{m.group(0)}")
            elif m.group(2):
                if re.fullmatch(_UNIT_SUFFIX, m.group(2)):
                    v = _parse_unit_expr(m.group(1))
                    if v is not None:
                        units.add(v)
                elif re.match(
                        r"(?:程度|相当|換算|建て|ベース|水準|推定|"
                        r"弱|ほど|くらい|ぐらい|前後|概ね|"
                        r"おおむね|ほぼ|約|大体|近く|見込み|"
                        r"あいまい|強)", m.group(2)):
                    units.add(f"unknown:{m.group(0)}")
            elif re.search(_UNIT_DIMENSION + r"$", m.group(1)):
                # 後続なしの次元核（閉じ括弧で括弧外に残った
                # 千株等）も表単位との照合へ渡す
                v = _parse_unit_expr(m.group(1))
                if v is not None:
                    units.add(v)
        # 和語＋倍率なし外貨核・次元核＋等価接尾で終わる形
        # （日本米ドル・日本株表示等）も止める
        m = re.search(
            r"^(.*?)(" + _UNIT_FOREIGN_BASE
            + r"(?:相当|換算後|換算|建て|ベース|額|単位|表示|"
            r"程度|弱|ほど|くらい|ぐらい|前後|概ね|おおむね|"
            r"ほぼ|約|大体|近く|水準|推定|強)?|"
            + _UNIT_DIMENSION
            + r"(相当|換算後|換算|建て|ベース|額|単位|表示|"
            r"程度|弱|ほど|くらい|ぐらい|前後|概ね|おおむね|"
            r"ほぼ|約|大体|近く|水準|推定|強)?)"
            r"$", bare2)
        _dim_min = 1
        if m and m.group(1) and not re.search(
                r"(?:金額|単位|通貨)[:：=]$",
                m.group(1).rstrip()) and not re.fullmatch(
                    r"(?:" + _UNIT_PREFIX
                    + r"|[^0-9A-Za-z一-龥ァ-ヶーぁ-ん]+)+",
                    m.group(1)) and len(re.sub(
                        r"[^0-9A-Za-z一-龥ァ-ヶーぁ-ん]+", "",
                        m.group(1))) >= _dim_min and not re.search(
                        r"(?:年度|月期|全社|本社|移行日|基準日|"
                        r"発行日|決算日|開始日|終了日|"
                        r"\d+年\d+月\d+日)$",
                        bare2):
            if bare2 != "日本":
                units.add(f"unknown:{m.group(0)}")
        m = re.search(
            r"(" + _UNIT_DIMENSION + r")"
            r"(程度|相当|換算後|換算|建て|ベース|水準|推定|"
            r"弱|ほど|くらい|ぐらい|前後|概ね|おおむね|ほぼ|"
            r"約|大体|近く).*$", bare2)
        if m and not m.group(1) in ("年", "月", "日", "週",
                                    "時間", "分", "秒"):
            units.add(f"unknown:{m.group(0)}")
        # 接頭＋倍率なし次元核＋任意後続（個別株見込み・
        # 個別株・個別トン等。件数名詞の次元＋数は除く）と、
        # 閉じ括弧の後に残った次元核（個別」株等）
        m = re.search(
            _UNIT_PREFIX + r"[・、,，;；:：=〜~—\-－/／|｜_]*"
            r"(" + _UNIT_DIMENSION + r")(.*)$", bare2)
        if m and not m.group(1) in ("年", "月", "日", "週",
                                    "時間", "分", "秒") and not (
                m.group(2).startswith("数") and not re.search(
                    r"程度|相当|換算|弱|ほど|くらい|前後|概ね|"
                    r"おおむね|ほぼ|約", m.group(2)[1:])):
            units.add(f"unknown:{m.group(0)}")
        m = re.search(
            r"[^0-9A-Za-z一-龥ァ-ヶーぁ-ん（(\[［{｛<＜「『]"
            r"(" + _UNIT_DIMENSION
            + r")(.*)$", t)
        if m and not m.group(1) in ("年", "月", "日", "週",
                                    "時間", "分", "秒"):
            units.add(f"unknown:{m.group(0)}")
        # 引用符括弧の単位核＋後置修飾（“百万円”目安等）と
        # 単位核＋引用符括弧修飾（百万円“目安”等）
        m = re.search(
            r"[“‘‚＂\"\'⟨⟦｟〚‹«〖]" + _UNIT_CORE2
            + r"([一-龥ァ-ヶーぁ-ん]*)"
            r"[”’＂\"\'⟩⟧｠〛›»〗]"
            r"[・、,，;；:：=〜~—\-－/／|｜_→+＋*＊×&＃#@＠]*"
            r"([一-龥ァ-ヶーぁ-ん]*)$", t)
        if m and (m.group(1) and not re.fullmatch(
                _UNIT_SUFFIX, m.group(1))
                or m.group(2) and not re.fullmatch(
                    _UNIT_SUFFIX, m.group(2))):
            units.add(f"unknown:{m.group(0)}")
        m = re.search(
            r"(?:" + _UNIT_CORE2 + r"|" + _UNIT_DIMENSION
            + r")[・、,，;；:：=〜~—\-－/／|｜_→+＋*＊×&＃#@＠]*"
            r"[“‘‚＂\"\'⟨⟦｟〚‹«〖]([^”’＂\"\'⟩⟧｠〛›»〗]*)"
            r"[”’＂\"\'⟩⟧｠〛›»〗]"
            r"[・、,，;；:：=〜~—\-－/／|｜_→+＋*＊×&＃#@＠]*"
            r"(?:相当|換算後|換算|建て|ベース|額|単位|表示)?$",
            t, re.IGNORECASE)
        if m and not re.fullmatch(
                r"(?:" + _UNIT_PREFIX
                + r"|[^0-9A-Za-z一-龥ァ-ヶーぁ-ん]+)+",
                m.group(1)):
            units.add(f"unknown:{m.group(0)}")
        # 単位核＋後置修飾（千円目安・株目安・%目安等）は
        # 後続が等価接尾文法に一致しない限り止める。次元核＋
        # 数（株式数等）の件数名詞は対象外
        for src in [bare2, *_BRACKET_RE.findall(t)]:
            if re.search(r"(?:金額|単位|通貨)[:：]", src) or \
                    re.search(r"(?:比率|割合|構成比|百分比|"
                              r"百分率)$", src):
                continue
            for pos in range(len(src)):
                m = re.match(
                    r"(" + _UNIT_CORE2 + r"|" + _UNIT_DIMENSION
                    + r")([・、,，;；:：=〜~—\-－/／|｜_→+＋*＊"
                    r"×&＃#@＠]*)"
                    r"([一-龥ァ-ヶーぁ-ん]+[0-9A-Za-z]?)$",
                    src[pos:])
                if not m:
                    continue
                core, tail = m.group(1), m.group(3)
                if re.search(r"[×&＃#@＠]", m.group(2)):
                    units.add(f"unknown:{src}")
                    break
                if re.fullmatch(_UNIT_SUFFIX, tail) or \
                        core == "百分" and tail in ("比", "率") \
                        or core == "円" and tail == "安" and \
                        src != bare2:
                    continue
                if tail == "数" and re.fullmatch(
                        _UNIT_DIMENSION, core):
                    continue
                pm = re.match(_UNIT_PREFIX, src)
                if pm and pos < pm.end():
                    continue
                if re.match(_UNIT_PREFIX, src[pos:]):
                    continue
                if re.fullmatch(_UNIT_DIMENSION, core) and (
                        pos > 0 and re.search(
                            r"[一-龥ァ-ヶーぁ-ん]$", src[:pos])
                        and not (len(tail) == 2 and core not in
                                 "年月日週分秒度部"
                                 or re.search(
                                     r"(?:金額|高|額|益|損|費)$",
                                     src[:pos])
                                 or re.search(r"[0-9A-Za-z]",
                                              core))
                        or core in "年月日週分秒度"
                        and len(tail) == 1
                        or len(tail) == 1 and re.fullmatch(
                            _UNIT_DIMENSION, tail)):
                    continue
                units.add(f"unknown:{src}")
                break
        # 単位核＋括弧書き修飾（百万円（目安）・株（目安）等）
        m = re.search(
            r"(?:" + _UNIT_CORE2 + r"|" + _UNIT_DIMENSION
            + r")[・、,，;；:：=〜~—\-－/／|｜_→+＋*＊×&＃#@＠]*"
            + _BRACKET_OPEN
            + r"(.*)"
            + r"(?:" + _BRACKET_CLOSE + r"|[”’])"
            + r"[・、,，;；:：=〜~—\-－/／|｜_→+＋*＊×&＃#@＠]*"
            r"(?:相当|換算後|換算|建て|ベース|額|単位|表示)?$",
            t, re.IGNORECASE)
        if m and not re.fullmatch(
                r"(?:" + _UNIT_PREFIX
                + r"|[^0-9A-Za-z一-龥ァ-ヶーぁ-ん]+)+",
                m.group(1)):
            units.add(f"unknown:{m.group(0)}")
        # 括弧単位＋後置修飾（事業A（百万円）ほぼ等）
        m = re.search(
            _BRACKET_OPEN + r"(?:" + _UNIT_PREFIX
            + r"[・、,，;；:：=〜~—\-－/／|｜_]*)?"
            + _UNIT_CORE2
            + r"(?:相当|換算後|換算|建て|ベース|額|単位|表示)?"
            + _BRACKET_CLOSE
            + r"[・、,，;；:：=〜~—\-－/／|｜_→+＋*＊×&＃#@＠]*"
            r"([一-龥ァ-ヶーぁ-ん]+)$", t)
        if m and not re.fullmatch(_UNIT_SUFFIX, m.group(1)):
            units.add(f"unknown:{m.group(0)}")
        # 一般形の受け皿: 正規化後に核と修飾の間に区切り・括弧・
        # 英数字・他文字体系・不可視文字が挟まる形は、通常の
        # 単位宣言の形（ラベル＋括弧内単位、宣言語＋単位、
        # 英数字ラベル＋単位、等価接頭＋単位＋等価接尾）でない
        # 限り止める。核と等価接尾の間に区切りが挟まる形も同じ
        core_re = r"(?:" + _UNIT_CORE2 + r"|" + _UNIT_DIMENSION + r")"
        if re.search(core_re + r"|(?i:ha|kg|km|cm|mm|ml|pt|m2|km2|m3|kwh|wh|kw|mw|gw|hz|kcal|cal|kpa|mpa|gpa|pa|kj|mj|kv|mv|ma|lx|lm|cd|db|bq|gy|sv|kat|rad|sr|mol|wb|rpm|ppm|ppb)", t) or \
                re.search(_MODIFIER_WORD, t) and re.search(
                    r"[^0-9A-Za-z一-龥ァ-ヶーぁ-ん]", t) or \
                re.search(r"[一-龥ァ-ヶーぁ-ん][A-Za-z]{2,}$", t) or \
                re.search(r"[a-z]{3,}(?:[A-Z][A-Za-z0-9]*|"
                          r"[0-9][A-Za-z0-9]*)$", t):
            label = r"(?:[0-9A-Za-z]*[一-龥ァ-ヶーぁ-ん]*" \
                    r"(?:高|額|益|損|費|原価|価値|残高|金額|計|率|比" \
                    r"|積|度|離|量|数)|[一-龥ァ-ヶーぁ-ん]*" \
                    r"[0-9A-Za-z]+|" + _UNIT_PREFIX + r")?"
            normal = re.fullmatch(
                label + _BRACKET_OPEN
                + r"(?:(?:(?:" + _UNIT_PREFIX
                + r"[・、,，;；:：=—\-－/／|｜_→+＋*＊×&＃#@＠]*"
                r"|[、,，;；:：=—\-－/／|｜_→+＋*＊×&＃#@＠]+"
                r"|(?:\d+(?:\.\d+)?|[MKGT])))*"
                + core_re + _UNIT_SUFFIX
                + r"|円安)" + _BRACKET_CLOSE + _UNIT_SUFFIX,
                t, re.IGNORECASE) or re.fullmatch(
                r"(?:表示単位|金額単位|通貨単位|表示通貨|単位|"
                r"通貨|金額)[:：=](?:(?:" + _UNIT_PREFIX
                + r"|[・、,，;；:：=〜~—\-－/／|｜_→+＋*＊×&＃#@＠]+|(?:\d+(?:\.\d+)?|[MKGT])))*"
                + core_re + _UNIT_SUFFIX
                + r"(?:評価損|評価益|売上高|営業利益|経常利益|"
                r"純利益|残高|金額)?",
                t, re.IGNORECASE) or re.fullmatch(
                r"(?:[一-龥ァ-ヶーぁ-ん]*[0-9A-Za-z]+)?(?:"
                + _UNIT_PREFIX
                + r")?" + core_re + _UNIT_SUFFIX,
                t, re.IGNORECASE) or re.fullmatch(
                r"(?:平成|令和|昭和)?\d+年(?:\d+月(?:\d+日)?)?"
                r"(?:期|度|現在|末)?|"
                r"[一-龥ァ-ヶーぁ-ん]*(?:高|額|益|損|費|原価|"
                r"価値|残高|金額|計|率|比|積|度|離|量|数)"
                r"(?:(?:\d+(?:\.\d+)?(?:千|百|十)(?:兆|億|万)?|"
                r"(?:\d+(?:\.\d+)?)?(?:兆|億|万)|"
                r"[一二三四五六七八九十百千]+(?:兆|億|万)?)"
                + _UNIT_CURRENCY + r"|" + _UNIT_CURRENCY
                + r"|%)" + _UNIT_SUFFIX, t, re.IGNORECASE) or (
                re.fullmatch(
                    r"[^（）]*?" + _BRACKET_OPEN + r"([^（）]+)"
                    + _BRACKET_CLOSE, t)
                and (isinstance(_parse_unit_expr(
                        re.fullmatch(
                            r"[^（）]*?" + _BRACKET_OPEN + r"([^（）]+)"
                            + _BRACKET_CLOSE, t).group(1)), int)
                     and re.fullmatch(
                        r"[A-Za-z ]+|(?:表示単位|金額単位|通貨単位|"
                        r"表示通貨|単位|通貨|金額)[:：=].+",
                        re.fullmatch(
                            r"[^（）]*?" + _BRACKET_OPEN + r"([^（）]+)"
                            + _BRACKET_CLOSE, t).group(1))
                     or not re.search(
                    _UNIT_CORE2 + r"|" + _UNIT_DIMENSION
                    + r"(?:相当|換算|建て|ベース|額|単位|表示)|"
                    r"(?i:ha|kg|km|cm|mm|ml|pt)"
                    + _MODIFIER_WORD + r"|" + _MODIFIER_WORD
                    + r"(?i:ha|kg|km|cm|mm|ml|pt)",
                    re.fullmatch(
                        r"[^（）]*?" + _BRACKET_OPEN + r"([^（）]+)"
                        + _BRACKET_CLOSE, t).group(1),
                    re.IGNORECASE)))
            if normal and (
                    re.search(_MODIFIER_WORD, t, re.IGNORECASE)
                    and "（" not in t and "(" not in t
                    or re.search(
                        r"(?:表示単位|金額単位|通貨単位|表示通貨|"
                        r"単位|通貨|金額)[:：=](?:"
                        + _UNIT_DIMENSION + r"|" + _UNIT_FOREIGN
                        + r")", t, re.IGNORECASE) \
                    or re.match( \
                        r"[^0-9A-Za-z一-龥ァ-ヶーぁ-ん]" \
                        r"[0-9A-Za-z]+(?:" + core_re + r")", t, \
                        re.IGNORECASE) \
                    or re.search( \
                        r"(?:高|額|益|損|費|原価|価値|残高|金額|" \
                        r"計|率|比|積|度|離|量|数)(?:" \
                        + _UNIT_DIMENSION + r"|" + _UNIT_FOREIGN \
                        + r")$", t, re.IGNORECASE) \
                    or re.search( \
                        _MODIFIER_WORD \
                        + r"(?:感|的|値|目|額|内|の)*[0-9A-Za-z]+"
                        r"(?:"
                        + core_re + r"|" + _BRACKET_OPEN
                        + r"[^（）]*" + core_re + r")", t,
                        re.IGNORECASE)
                    or re.search(
                        r"[一-龥ァ-ヶーぁ-ん](?:[Xx]|[0-9](?![年月日]))(?:"
                        + core_re + r"|" + _BRACKET_OPEN
                        + r"[^（）]*" + core_re + r")", t,
                        re.IGNORECASE)
                    or re.search(
                        r"[一-龥ァ-ヶーぁ-ん]"
                        r"(?:Ha|hA|HA|kG|KG|kM|KM)$", t)
                    or re.match(
                        r"[A-Za-z]+\d+(?:" + core_re + r"|"
                        + _BRACKET_OPEN + r"[^（）]*" + core_re
                        + r")", t, re.IGNORECASE)
                    or re.search(
                        r"[一-龥ァ-ヶーぁ-ん][A-Za-z0-9]{2,}"
                        r"(?:$|[Xx]|表示|額|単位)", t)
                    or re.match(
                        r"[A-Za-z]{2,3}[一-龥ァ-ヶーぁ-ん]", t)
                    or re.search(
                        _BRACKET_OPEN + r"[A-Za-z]{2,3}"
                        + _BRACKET_CLOSE, t)
                    or re.search(
                        r"[A-Za-z]{1,}(?:Ha|hA|HA|kG|KG|kM|KM|cM|CM|mM|MM|"
                        r"Kw|kW|hZ|HZ|pA|PA|Db|DB|PPM|kw|hz|va|kva|mva|var|kvar|ah|wh|kwh|mwh|gwh|pa|kpa|bar|kj|db|bq|gy|sv|wb|kv|mv|ma)$", t)
                    or re.search(
                        r"[a-z]{3,}(?:[A-Z][A-Za-z0-9]*|"
                        r"[0-9][A-Za-z0-9]*)$", t)
                    or re.search(
                        r"[一-龥ァ-ヶーぁ-ん][A-Za-z][0-9]", t)
                    or re.search(
                        r"[一-龥ァ-ヶーぁ-ん][A-Za-z]{2,}"
                        r"[一-龥ァ-ヶーぁ-ん]", t)
                    or re.match(
                        r"[A-Za-z0-9]+[A-Za-z]" + _BRACKET_OPEN
                        + r"[^（）]*" + core_re, t,
                        re.IGNORECASE)
                    or re.match(
                        r"[A-Za-z]+[0-9]+[A-Za-z]+(?:" + core_re
                        + r")", t, re.IGNORECASE)
                    or re.search(
                        r"[一-龥ァ-ヶーぁ-ん][A-Za-z]{2,}$", t)
                    or re.search(r"(?<=[A-Za-z])[0-9]+(?=[A-Za-z])",
                                 t) and re.search(
                        _MODIFIER_WORD,
                        re.sub(r"(?<=[A-Za-z])[0-9]+(?=[A-Za-z])",
                               "", t), re.IGNORECASE)
                    or re.search(_UNIT_PREFIX + r"[0-9A-Za-z]", t)
                    or re.search(
                        _MODIFIER_WORD
                        + r"(?:の|値|額|内|と|に|た|り)?"
                        r"[0-9A-Za-z]+(?:"
                        + core_re + r"|" + _BRACKET_OPEN
                        + r"[^（）]*" + core_re + r")|"
                        + _MODIFIER_WORD + r"(?:の|値|額|内)?"
                        + core_re + r"$", t, re.IGNORECASE)
                    or re.search(
                        core_re
                        + r"[^0-9A-Za-z一-龥ァ-ヶーぁ-ん"
                        r"）)］\]」』〉》〕｝}>]+"
                        r"(?:相当|換算後|換算|建て|ベース|額|単位|"
                        r"表示|表記)", t, re.IGNORECASE)):
                normal = None
            if not normal:
                rest = re.sub(core_re + r"|(?i:ha|kg|km|cm|mm|ml|pt|m2|km2|m3|kwh|wh|kw|mw|gw|hz|kcal|cal|kpa|mpa|gpa|pa|kj|mj|kv|mv|ma|lx|lm|cd|db|bq|gy|sv|kat|rad|sr|mol|wb|rpm|ppm|ppb)", "", t)
                rest = re.sub(_UNIT_PREFIX, "", rest)
                rest = re.sub(
                    r"相当|換算後|換算|建て|ベース|額|単位|表示|"
                    r"表記|通貨|税込|税別|税抜", "", rest)
                extra_word = re.search(
                    r"[一-龥ァ-ヶーぁ-ん]", rest) or re.search(
                    _MODIFIER_WORD, t, re.IGNORECASE)
                sep_between = re.search(
                    core_re
                    + r"[^0-9A-Za-z一-龥ァ-ヶーぁ-ん]+"
                    r"(?:相当|換算後|換算|建て|ベース|額|単位|"
                    r"表示|表記)", t, re.IGNORECASE) or \
                    re.search(
                        core_re + r"[0-9A-Za-z]+"
                        r"(?:相当|換算後|換算|建て|ベース|額|単位|"
                        r"表示|表記|[一-龥ァ-ヶーぁ-ん])",
                        t, re.IGNORECASE)
                has_sep = re.search(
                    r"[^0-9A-Za-z一-龥ァ-ヶーぁ-ん¥$€£]", t)
                alnum_between = re.search(
                    r"(?:[一-龥ァ-ヶーぁ-ん][0-9A-Za-z]"
                    r"[一-龥ァ-ヶーぁ-ん]|[0-9A-Za-z]"
                    r"[一-龥ァ-ヶーぁ-ん])", t) and \
                    not re.match(r"^[0-9A-Za-z]+", t)
                if sep_between or re.search(
                        r"[一-龥ァ-ヶーぁ-ん]"
                        r"(?:Ha|hA|HA|kG|KG|kM|KM)$", t) \
                        or re.match(
                        r"[A-Za-z]+\d+(?:" + core_re + r"|"
                        + _BRACKET_OPEN + r"[^（）]*" + core_re
                        + r")", t, re.IGNORECASE) \
                    or re.search( \
                        r"[一-龥ァ-ヶーぁ-ん][A-Za-z]{2,3}" \
                        r"(?:$|[Xx0-9]|表示|額|単位)", t) \
                    or re.match( \
                        r"[A-Za-z]{2,3}[一-龥ァ-ヶーぁ-ん]", t) \
                    or re.search( \
                        _BRACKET_OPEN + r"[A-Za-z]{2,3}" \
                        + _BRACKET_CLOSE, t) \
                    or re.search( \
                        r"[a-z]{3,}(?:[A-Z][A-Za-z0-9]*|" \
                        r"[0-9][A-Za-z0-9]*)$", t) or re.search( \
                        r"[一-龥ァ-ヶーぁ-ん][A-Za-z][0-9]", t) \
                    or re.search( \
                        r"[一-龥ァ-ヶーぁ-ん][A-Za-z]{2,}" \
                        r"[一-龥ァ-ヶーぁ-ん]", t) or re.match( \
                        r"[A-Za-z0-9]+[A-Za-z]" + _BRACKET_OPEN \
                        + r"[^（）]*" + core_re, t, \
                        re.IGNORECASE) or re.search( \
                        r"[A-Za-z]{1,}(?:Ha|hA|HA|kG|KG|kM|KM|cM|CM|mM|MM|" \
                        r"Kw|kW|hZ|HZ|pA|PA|Db|DB|PPM|kw|hz|va|kva|mva|var|kvar|ah|wh|kwh|mwh|gwh|pa|kpa|bar|kj|db|bq|gy|sv|wb|kv|mv|ma)$", t) or re.search( \
                        r"(?:高|額|益|損|費|原価|価値|残高|金額|"
                        r"計|率|比|積|度|離|量|数)(?:"
                        + _UNIT_DIMENSION + r"|" + _UNIT_FOREIGN
                        + r")$", t, re.IGNORECASE) \
                        or (extra_word and
                                   (has_sep or alnum_between
                                    or re.search(_MODIFIER_WORD,
                                                 t, re.IGNORECASE))) \
                        or has_sep and re.search(
                            r"[^0-9A-Za-z一-龥ァ-ヶーぁ-ん]",
                            rest):
                    units.add(f"unknown:{t}")
    return units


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
                    or _label_units([context])):
        label_texts = [context, *label_texts]
    units = set()
    for label in label_texts:
        for u in _label_units([label]):
            # 百分比（％）・件数（件）のように次元そのものを名乗る
            # 列は金額列とは別次元の列として変換側で扱うため、
            # 金額の表単位との不一致には数えない。事業A（％）の
            # ように金額列のラベルに他次元が付く形は数える
            if u == "unknown:%" and re.search(
                    r"百分比|百分率|構成比|割合|比率|率|比", label or ""):
                continue
            if isinstance(u, str) and u.startswith("unknown:") and \
                    _dimension_unit(u[len("unknown:"):]) and \
                    _DIMENSION_NOUN_RE.search(re.sub(
                        r"[（(][^）)]*[）)]\s*$", "",
                        _norm_unit_text(label or ""))):
                continue
            if isinstance(u, str) and u.startswith("unknown:") and \
                    re.search(r"[一-龥ァ-ヶーぁ-ん]", label or "") and \
                    not re.search(r"[A-Za-z]{2,}", label or "") and \
                    _norm_unit_text(label).strip(
                        "()[]{}<>") == u.rsplit(":", 1)[1] and \
                    (re.fullmatch(_UNIT_PREFIX
                                  + r"(?:合計|総計|計)",
                                  _norm_unit_text(label)) or
                    not re.search(_MODIFIER_WORD,
                                  _norm_unit_text(label)) and
                    not re.search(
                        r"(?:[^一-龥ァ-ヶーぁ-ん]*"
                        r"(?:[一-龥ァ-ヶーぁ-ん]+"
                        r"[^一-龥ァ-ヶーぁ-ん]*)+"
                        + _UNIT_CORE2
                        + r"[^一-龥ァ-ヶーぁ-ん]*|"
                        + _UNIT_CORE2
                        + r"(?:[^一-龥ァ-ヶーぁ-ん]*"
                        r"[一-龥ァ-ヶーぁ-ん]+)+"
                        r"[^一-龥ァ-ヶーぁ-ん]*|"
                        + _UNIT_DIMENSION
                        + r"(?:[^一-龥ァ-ヶーぁ-ん]*"
                        r"(?:相当|換算後|換算|建て|ベース|額|単位|"
                        r"表示|程度|弱|ほど|くらい|ぐらい|前後|"
                        r"概ね|おおむね|ほぼ|約|大体|近く|水準|"
                        r"推定|強|[一-龥ァ-ヶーぁ-ん]+))+"
                        r"[^一-龥ァ-ヶーぁ-ん]*|"
                        r"(?:[一-龥ァ-ヶーぁ-ん]+"
                        r"[^一-龥ァ-ヶーぁ-ん]*)+"
                        + _UNIT_DIMENSION
                        + r"[^一-龥ァ-ヶーぁ-ん]*|"
                        + _UNIT_DIMENSION + r")$",
                        _norm_unit_text(label).strip(
                            "()[]{}<>"), re.IGNORECASE)):
                continue
            if isinstance(u, str) and u.startswith("unknown:") and \
                    re.search(r"件数|人数|社数|個数|名数|株式数|株数",
                              label or "") and \
                    u.rsplit(":", 1)[1] in ("件", "人", "社", "個",
                                            "名", "株"):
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
        label_units = _label_units([
            c for c in header_cells
            if not (unit_declaration_any(c) and "単位" in c)])
        # 次元宣言は単位文法（_dimension_unit）で共通に判定する。
        # 面積（㎡）・距離（km）・重量（kg）・容量（リットル）・
        # 長さ（m）・時間（時間）・日数（日）・濃度（ppm）・
        # 温度（℃）等の列挙外次元も、件数（件）等と同じく金額列
        # ではなく次元列として扱い、表の百万円単位で読まない
        dim_units = {_dimension_unit(u[len("unknown:"):])
                     for u in label_units
                     if isinstance(u, str)
                     and u.startswith("unknown:")} - {None}
        label_unit_mismatch = bool(
            unit and any(isinstance(u, int) and u != unit
                         for u in label_units)
            and re.search(
                r"(?:\d+(?:\.\d+)?|[MKGT])"
                r"(?:百万円|千円|億円|十億円|円)", header_text)
            and not re.search(r"相当|換算", header_text))
        yen_head = bool(any(isinstance(u, int) for u in label_units)
                        or any(c in tb.UNITS for c in header_cells)) \
            and not ratio_leaf and not label_unit_mismatch \
            and not any(
                isinstance(u, str) and u.startswith("unknown:")
                for u in label_units)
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
            for u in label_units)) and not ratio_leaf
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
                for u in label_units)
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
                 and (re.search(_MODIFIER_WORD,
                                u[len("unknown:"):],
                                re.IGNORECASE)
                      or not re.fullmatch(
                     r"(?:百万円|千円|億円|十億円|円)"
                     r"[一-龥]*(?:高|額|益|損|費|原価|価値|残高|"
                     r"金額)",
                     u[len("unknown:"):]))
                 for u in label_units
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
                        for x in _label_units([r[j]])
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
        for u in _label_units(cells):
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
                    _label_units([payload]):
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
