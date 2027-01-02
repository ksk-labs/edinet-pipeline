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
# 英語の桁語と通貨語（名詞・コード）。桁語だけ・通貨語だけの
# 句は単位宣言として確定できないため、完全な単位句（桁＋通貨、
# 通貨＋桁、in＋通貨）でない限り通常ラベルとして通さない
_SCALE_EN = (r"(?:hundreds?|thousands?|millions?|billions?|"
             r"trillions?|quadrillions?|lakhs?|crores?)")
_CURR_EN = (r"(?:yen|jpy|dollars?|usd|euros?|eur|pounds?|gbp|"
            r"yuan|cny|rmb|won|krw|rupees?|inr|francs?|chf|"
            r"pesos?|mxn|reals?|reais|brl|rubles?|roubles?|rub|"
            r"krona|kronor|krone|kroner|sek|nok|dkk|ringgit|myr|"
            r"baht|thb|rupiah|idr|dong|vnd|lira|try|rand|zar|"
            r"shekels?|ils|dinars?|dirhams?|aed|riyals?|sar|"
            r"hkd|twd|sgd|aud|cad|nzd|pln|huf|czk|php|sterling|"
            r"renminbi)")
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
    r"(?i:yen|dollars?|euros?|pounds?|yuan|won|rupees?|"
    r"francs?|pesos?|reals?|rubles?|hundreds?|thousands?|"
    r"millions?|billions?|trillions?|quadrillions?|lakhs?|"
    r"crores?)|\$|€|£")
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
        r"(?:in)?(" + _SCALE_EN + r")?(?:of)?(" + _CURR_EN + r")"
        r"|(" + _CURR_EN + r")(" + _SCALE_EN + r")",
        t, re.IGNORECASE)
    if m:
        scale = (m.group(1) or m.group(4) or "").lower().rstrip("s")
        factor = {"hundred": 100, "thousand": 1000,
                  "million": 1000000, "billion": 1000000000,
                  "trillion": 1000000000000,
                  "quadrillion": 1000000000000000,
                  "lakh": 100000, "crore": 10000000}.get(scale, 1)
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
    r"|(?i:(?:in)?" + _SCALE_EN + r"?(?:of)?" + _CURR_EN
    + r"|" + _CURR_EN + _SCALE_EN + r"))"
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
    r"|(?i:(?:in)?" + _SCALE_EN + r"?(?:of)?" + _CURR_EN
    + r"|" + _CURR_EN + _SCALE_EN + r"))"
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


# 通常ラベルの許可形。英字語は通常の指標名・会社名・単位表記の
# 形だけを通し、指標名詞や英字語に次元核が付く形（SALESVA・
# abVA・売上ABCD・VA売上等）は核の種類・位置・大小文字に
# よらず止める。修飾語彙の列挙には頼らない
_NORMAL_EN = {
    "EBITDA", "EBIT", "SALES", "REVENUE", "PROFIT", "INCOME",
    "ASSETS", "LIABILITIES", "EQUITY", "CASH", "EPS", "PER",
    "PBR", "ROE", "ROA", "ROIC", "IFRS", "IAS", "IFRIC",
    "FVTOCI", "FVTPL",
    "IT", "DX", "AI", "EV", "FC", "UK", "US", "USA",
    "Inc", "Ltd", "Corp", "GmbH", "AG", "SA", "BV", "NV",
    "PLC", "LLC", "Co", "VaR", "IoT",
}

# 通常セグメント名の許可語彙（小文字）。未知の英字語＋指標語
# （sales・revenue・profit・assets等）の形は、単位語彙の
# 列挙では閉じないため、通常名として許可した語以外は
# fail-closed で止める一般形にする。許可語彙の出所は
# 地理名（ISO 3166の国・地域名と主要都市・米州名・
# 日本の地方名）、事業・部門の通常名（業種・製品・
# 財務修飾の一般語）、通常固有名詞の留保
# （Grant・Jackson・Franklin・Lincoln・Washington等）。
# 通貨名・次元語と同形の語（leone・real・nickel・gold等）
# は許可に入れない（Real Estate は既存の隣接形で通す）。
# Mall・Ball・Iron・Cash・Gross・Score は通常語優先の
# 留保として許可する
_NORMAL_WORD_EN = set(
    "japan china korea taiwan hong kong mongolia india "
    "pakistan bangladesh nepal bhutan srilanka myanmar "
    "thailand vietnam cambodia laos malaysia singapore "
    "indonesia philippines brunei timor afghanistan iran "
    "iraq israel jordan lebanon syria turkey yemen oman "
    "qatar bahrain kuwait arabia emirates kazakhstan "
    "uzbekistan turkmenistan kyrgyzstan tajikistan georgia "
    "armenia azerbaijan russia belarus ukraine moldova "
    "romania bulgaria serbia croatia bosnia montenegro "
    "albania macedonia slovenia slovakia hungary poland "
    "czech austria switzerland netherlands belgium "
    "luxembourg ireland iceland norway sweden finland "
    "denmark estonia latvia lithuania portugal spain italy "
    "greece cyprus malta monaco andorra liechtenstein "
    "france germany britain england scotland wales europe "
    "asia africa america oceania pacific atlantic caribbean "
    "mediterranean scandinavia nordic baltic balkans "
    "caucasus siberia anatolia iberia benelux morocco "
    "algeria tunisia libya egypt sudan ethiopia eritrea "
    "djibouti somalia kenya tanzania uganda rwanda burundi "
    "mozambique madagascar mauritius seychelles comoros "
    "zambia zimbabwe botswana namibia angola gabon congo "
    "cameroon nigeria ghana senegal mali burkina faso "
    "liberia sierra benin togo niger chad sahara "
    "canada mexico brazil argentina chile colombia "
    "venezuela ecuador bolivia paraguay uruguay guyana "
    "suriname belize guatemala honduras nicaragua panama "
    "jamaica haiti bahamas barbados trinidad tobago "
    "grenada dominica antigua barbuda cuba peru australia "
    "zealand fiji papua samoa tonga vanuatu kiribati "
    "solomon micronesia palau nauru tuvalu marshall "
    "north south east west central middle far latin "
    "united states kingdom republic federation emirate "
    "alabama alaska arizona arkansas california colorado "
    "connecticut delaware florida hawaii idaho illinois "
    "indiana iowa kansas kentucky louisiana maine maryland "
    "massachusetts michigan minnesota mississippi missouri "
    "montana nebraska nevada hampshire jersey york carolina "
    "dakota ohio oklahoma oregon pennsylvania rhode "
    "tennessee texas utah vermont virginia washington "
    "wisconsin wyoming tokyo osaka nagoya yokohama kobe "
    "kyoto fukuoka sapporo sendai hiroshima kitakyushu "
    "chiba saitama kawasaki niigata hamamatsu kumamoto "
    "sagamihara okayama shizuoka funabashi kagoshima "
    "hachioji kawaguchi himeji matsuyama utsunomiya "
    "higashiosaka nishinomiya oita kanazawa fukuyama "
    "amagasaki nagasaki yokosuka toyama gifu hirakata "
    "ichikawa kanto kansai chubu tohoku hokkaido kyushu "
    "shikoku chugoku kinki tokai hokuriku okinawa london "
    "paris berlin madrid rome vienna amsterdam brussels "
    "zurich geneva milan munich hamburg frankfurt "
    "stockholm oslo helsinki copenhagen dublin lisbon "
    "athens warsaw prague budapest bucharest sofia zagreb "
    "belgrade bratislava ljubljana tallinn riga vilnius "
    "reykjavik beijing shanghai guangzhou shenzhen taipei "
    "seoul busan bangkok jakarta manila hanoi delhi mumbai "
    "bangalore chennai kolkata hyderabad pune ahmedabad "
    "karachi lahore dhaka kathmandu colombo yangon "
    "kualalumpur singapore sydney melbourne brisbane perth "
    "adelaide auckland wellington toronto vancouver "
    "montreal calgary ottawa winnipeg edmonton halifax "
    "houston dallas chicago boston seattle denver atlanta "
    "miami phoenix detroit portland austin nashville "
    "memphis baltimore milwaukee albuquerque tucson mesa "
    "sacramento omaha tulsa arlington wichita bakersfield "
    "tampa aurora anaheim riverside stockton lexington "
    "henderson greensboro plano newark lincoln orlando "
    "irvine cincinnati pittsburgh anchorage lexington "
    "accounting automotive aerospace defense healthcare "
    "medical consumer industrial commercial residential "
    "agriculture mining petroleum electric power energy "
    "water transport logistics trading manufacturing "
    "construction engineering technology digital online "
    "offline mobile cloud security entertainment gaming "
    "sports cosmetics credit investment finance financial "
    "consulting outsourcing staffing education publishing "
    "broadcasting advertising marketing distribution "
    "merchandise equipment machinery electronics "
    "components devices systems solutions services "
    "products materials chemicals plastics rubber timber "
    "forestry fisheries livestock dairy meat seafood "
    "restaurant catering tourism travel leisure fitness "
    "beauty fashion luxury jewelry watches toys games "
    "music movies animation comics retail wholesale "
    "banking insurance securities leasing rental shipping "
    "airline railway hotel media software hardware "
    "semiconductor semiconductors estate property housing "
    "furniture apparel beverage beverages tobacco food "
    "foods pharma pharmaceutical pharmaceuticals chemical "
    "textile textiles paper glass cement steel iron "
    "copper aluminum aluminium zinc oil gas coal bond "
    "bonds loan loans deposit deposits asset assets "
    "liability liabilities equity capital debt cash gross "
    "net operating ordinary extraordinary recurring "
    "nonoperating pretax aftertax domestic overseas "
    "international global worldwide foreign local regional "
    "national corporate consolidated standalone external "
    "internal intersegment unallocated eliminations "
    "elimination adjustment adjustments other total "
    "general special specific principal main core "
    "strategic emerging developed mature growth value "
    "premium standard basic advanced direct indirect "
    "new existing acquired discontinued continuing "
    "reported underlying adjusted comparable organic "
    "constant currency translation hedging derivatives "
    "treasury pension retirement benefit benefits "
    "compensation personnel labor material materials "
    "fuel logistics shipping maintenance insurance rent "
    "lease interest dividend dividends tax taxes royalty "
    "royalties license licensing subscription subscriptions "
    "advertising commission commissions fee fees rental "
    "mortgage consumer corporate institutional retail "
    "wholesale commercial industrial residential "
    "agricultural marine aviation automotive railway "
    "shipbuilding machinery electrical electronic "
    "information communication communications network "
    "networks data internet platform platforms marketplace "
    "commerce payment payments fintech insurtech "
    "biotech biopharma diagnostics therapeutics devices "
    "instruments precision optical optics photonics "
    "robotics automation factory factories plant plants "
    "refinery refineries smelter smelters mine mines "
    "well wells field fields pipeline pipelines terminal "
    "terminals warehouse warehouses store stores shop "
    "shops mall ball mkall kall score stop open convertible one first grant jackson franklin "
    "lincoln smith johnson brown taylor miller davis "
    "garcia wilson moore anderson thomas jackson white "
    "harris martin thompson garcia martinez robinson "
    "clark rodriguez lewis lee walker hall allen young "
    "hernandez king wright lopez hill scott green adams "
    "baker nelson carter mitchell perez roberts turner "
    "phillips campbell parker evans edwards collins "
    "stewart sanchez morris rogers reed cook morgan bell "
    "murphy bailey rivera cooper richardson cox howard "
    "ward torres peterson ramirez james watson "
    "brooks kelly sanders price bennett wood barnes ross "
    "henderson coleman jenkins perry powell patterson "
    "hughes flores butler simmons foster gonzales bryant "
    "alexander russell griffin diaz hayes note notes "
    "segment segments business businesses division "
    "divisions group groups company companies subsidiary "
    "subsidiaries affiliate affiliates branch branches "
    "office offices region regions area areas market "
    "markets customer customers client clients product "
    "products service services solution solutions system "
    "systems device devices component components part "
    "parts material materials equipment machinery vehicle "
    "vehicles automobile automobiles motorcycle motorcycles "
    "aircraft ship ships vessel vessels train trains "
    "truck trucks bus buses bicycle bicycles appliance "
    "appliances computer computers phone phones smartphone "
    "smartphones tablet tablets camera cameras printer "
    "printers display displays panel panels battery "
    "batteries motor motors engine engines turbine "
    "turbines pump pumps valve valves sensor sensors "
    "cable cables wire wires fiber fibers resin resins "
    "film films sheet sheets plate plates pipe pipes "
    "tube tubes wire wires coil coils "
    "spring springs bearing bearings gear gears shaft "
    "shafts housing housings casing casings frame frames "
    "panel panels module modules assembly "
    "assemblies dakar kampala havana accra abidjan lagos "
    "abuja kinshasa luanda maputo lusaka harare gaborone "
    "windhoek antananarivo nairobi khartoum tripoli "
    "algiers tunis rabat casablanca cairo jerusalem "
    "beirut damascus baghdad tehran kabul islamabad "
    "male thimphu ulaanbaatar pyongyang vientiane penh "
    "naypyidaw bandar seri begawan dili suva moresby "
    "noumea papeete honolulu buenos aires santiago lima "
    "bogota quito lapaz asuncion montevideo brasilia "
    "saopaulo riodejaneiro caracas georgetown "
    "paramaribo cayenne kingston nassau domingo juan "
    "salesforce millionaire dollhouse estate mall ball "
    "tall small call fall gall pall wall hall "
    "city addis ababa salaam phnom port santo san "
    "comprehensive retained current noncurrent fixed tangible "
    "intangible long short term shareholder shareholders "
    "stockholder stockholders same free flow after high low "
    "nonprofit profitability and the for with without "
    "including excluding selling administrative annual "
    "quarterly monthly daily yearly fiscal calendar prior "
    "previous following initial final average weighted "
    "diluted outstanding issued common preferred cashier "
    "cashless funding costume stakeholder username name "
    "holder rational".split())

# 英字の単位・通貨語は有限で閉じた類（桁語・通貨名・通貨
# コード）として扱う。これらを含む句は、円の単位表記として
# 厳密に解釈できる形（in millions of yen・million yen・
# JPY million等）だけをその係数で通し、それ以外（裸の
# thousands・USD sales・dollar sales等）は前置・後置・句内
# の位置によらず unknown で止める
_SCALE_FACTOR_EN = {"ten": 10, "hundred": 100, "thousand": 1000,
             "million": 10 ** 6, "billion": 10 ** 9,
             "trillion": 10 ** 12, "quadrillion": 10 ** 15,
             "quintillion": 10 ** 18, "sextillion": 10 ** 21,
             "septillion": 10 ** 24, "octillion": 10 ** 27,
             "nonillion": 10 ** 30, "decillion": 10 ** 33,
             "myriad": 10000, "dozen": 12, "grand": 1000,
             "kilo": 1000, "mega": 10 ** 6, "giga": 10 ** 9,
             "tera": 10 ** 12, "peta": 10 ** 15, "exa": 10 ** 18,
             "hazar": 1000, "lakh": 100000, "crore": 10 ** 7,
             "arab": 10 ** 9, "kharab": 10 ** 11,
             "nil": 10 ** 13, "padma": 10 ** 15,
             "shankh": 10 ** 17, "mahashankh": 10 ** 19,
             "zetta": 10 ** 21, "yotta": 10 ** 24,
             "ronna": 10 ** 27, "quetta": 10 ** 30,
             "undecillion": 10 ** 36, "duodecillion": 10 ** 39,
             "tredecillion": 10 ** 42, "quattuordecillion": 10 ** 45,
             "quindecillion": 10 ** 48, "sexdecillion": 10 ** 51,
             "septendecillion": 10 ** 54,
             "octodecillion": 10 ** 57,
             "novemdecillion": 10 ** 60,
             "vigintillion": 10 ** 63, "centillion": 10 ** 303,
             "deka": 10,
             "milliard": 10 ** 9, "billiard": 10 ** 15,
             "trilliard": 10 ** 21,
             "mn": 10 ** 6, "mm": 10 ** 6, "bn": 10 ** 9,
             "tn": 10 ** 12}
# -illion/-illiard 列は語幹の組み合わせで生成する
# （unvigintillion〜novemnonagintillion、ducentillion〜
# nongentillion、millinillion、quadrilliard〜undecilliard）
for _i, _stem in enumerate(
        ("vigint", "trigint", "quadragint", "quinquagint",
         "sexagint", "septuagint", "octogint", "nonagint")):
    _base = 63 + 30 * _i
    _SCALE_FACTOR_EN[_stem + "illion"] = 10 ** _base
    for _j, _pre in enumerate(
            ("un", "duo", "tre", "quattuor", "quin", "sex",
             "septen", "octo", "novem")):
        _SCALE_FACTOR_EN[_pre + _stem + "illion"] = \
            10 ** (_base + 3 * (_j + 1))
for _i, _stem in enumerate(
        ("cent", "ducent", "trecent", "quadringent", "quingent",
         "sescent", "septingent", "octingent", "nongent")):
    _SCALE_FACTOR_EN[_stem + "illion"] = 10 ** (303 + 300 * _i)
_SCALE_FACTOR_EN["millinillion"] = 10 ** 3003
for _i, _stem in enumerate(
        ("quadr", "quint", "sext", "sept", "oct", "non", "dec",
         "undec")):
    _SCALE_FACTOR_EN[_stem + "illiard"] = 10 ** (18 + 6 * _i)
for _i, _stem in enumerate(
        ("duodec", "tredec", "quattuordec", "quindec", "sexdec",
         "septendec", "octodec", "novemdec", "vigint",
         "trigint")):
    _SCALE_FACTOR_EN[_stem + "illiard"] = 10 ** (66 + 6 * _i)
for _j, _pre in enumerate(
        ("un", "duo", "tre", "tres", "quattuor", "quin", "sex",
         "septen", "septem", "octo", "novem")):
    _SCALE_FACTOR_EN[_pre + "centillion"] = 10 ** (306 + 3 * _j)
    _SCALE_FACTOR_EN[_pre + "vigintillion"] = 10 ** (66 + 3 * _j)
_SCALE_FACTOR_EN["unmillinillion"] = 10 ** 3006
for _j, _pre in enumerate(
        ("un", "duo", "tre", "tres", "quattuor", "quin", "sex",
         "ses", "septen", "septem", "octo", "novem")):
    _SCALE_FACTOR_EN[_pre + "trigintillion"] = 10 ** (96 + 3 * _j)
    _SCALE_FACTOR_EN[_pre + "ducentillion"] = 10 ** (606 + 3 * _j)
    _SCALE_FACTOR_EN[_pre + "vigintillion"] = 10 ** (66 + 3 * _j)
_SCALE_FACTOR_EN["duomillinillion"] = 10 ** 6003
_SCALE_FACTOR_EN["unvigintilliard"] = 10 ** 129
_SCALE_FACTOR_EN["millinilliard"] = 10 ** 3006
for _j, _pre in enumerate(
        ("un", "duo", "tre", "tres", "quattuor", "quin", "sex",
         "ses", "septen", "septem", "octo", "novem")):
    for _i, _stem in enumerate(
            ("quadragint", "quinquagint", "sexagint",
             "septuagint", "octogint", "nonagint")):
        _SCALE_FACTOR_EN[_pre + _stem + "illion"] = \
            10 ** (126 + 30 * _i + 3 * _j)
    for _i, _stem in enumerate(
            ("trecent", "quadringent", "quingent", "sescent",
             "septingent", "octingent", "nongent")):
        _SCALE_FACTOR_EN[_pre + _stem + "illion"] = \
            10 ** (906 + 300 * _i + 3 * _j)
    _SCALE_FACTOR_EN[_pre + "vigintilliard"] = 10 ** (66 + 3 * _j)
    _SCALE_FACTOR_EN[_pre + "trigintilliard"] = 10 ** (96 + 3 * _j)
for _i, _stem in enumerate(
        ("quadragint", "quinquagint", "sexagint", "septuagint",
         "octogint", "nonagint", "duocent", "trecent")):
    _SCALE_FACTOR_EN[_stem + "illiard"] = 10 ** (126 + 30 * _i)
_SCALE_FACTOR_EN["unmillinilliard"] = 10 ** 3009
_SCALE_FACTOR_EN["duomillinilliard"] = 10 ** 6006
for _j, _pre in enumerate(
        ("un", "duo", "tre", "tres", "quattuor", "quin", "sex",
         "ses", "septen", "septem", "octo", "novem")):
    for _i, _stem in enumerate(
            ("quadragint", "quinquagint", "sexagint",
             "septuagint", "octogint", "nonagint")):
        _SCALE_FACTOR_EN[_pre + _stem + "illiard"] = \
            10 ** (126 + 30 * _i + 3 * _j)
    _SCALE_FACTOR_EN[_pre + "millinillion"] = \
        10 ** (3006 + 3 * _j)
    _SCALE_FACTOR_EN[_pre + "trecentilliard"] = \
        10 ** (906 + 3 * _j)
_SCALE_FACTOR_EN["vigintimillinillion"] = 10 ** 60003
for _i, _stem in enumerate(
        ("quadringenti", "quingenti", "sescenti",
         "septingenti", "octingenti", "nongenti")):
    _SCALE_FACTOR_EN[_stem + "millinillion"] = \
        10 ** (120003 + 30000 * _i)
    _SCALE_FACTOR_EN[_stem + "millinilliard"] = \
        10 ** (120006 + 30000 * _i)
    _SCALE_FACTOR_EN["un" + _stem + "millinillion"] = \
        10 ** (120006 + 30000 * _i)
    for _pre in ("un", "duo", "tre", "tres", "quattuor",
                 "quin", "sex", "ses", "septen", "septem",
                 "octo", "novem"):
        _SCALE_FACTOR_EN[_pre + _stem + "millinillion"] = \
            10 ** (120006 + 30000 * _i)
for _w in ("koti", "ayutam", "niyutam", "prayutam", "arbuda",
           "nyarbuda", "samudra", "parardha", "asankhyeya",
           "milliarde", "billiarde", "trilliarde",
           "quadrilliarde", "quintilliarde", "sextilliarde",
           "septilliarde", "octilliarde", "nonilliarde",
           "decilliarde", "centilliarde", "millinilliarde",
           "rontillion", "quectillion", "duplex", "triplex",
           "quadruplex", "quintuplex", "sextuplex",
           "septuplex", "octuplex", "nonuplex", "decuplex",
           "undecuplex"):
    _SCALE_FACTOR_EN[_w] = 10 ** 9
for _i, _stem in enumerate(
        ("quadringent", "quingent", "sescent", "septingent",
         "octingent", "nongent")):
    _SCALE_FACTOR_EN[_stem + "illiard"] = 10 ** (1206 + 300 * _i)
    _SCALE_FACTOR_EN["un" + _stem + "illiard"] = \
        10 ** (1209 + 300 * _i)
_SCALE_FACTOR_EN["uncentilliard"] = 10 ** 309
for _j, _pre in enumerate(
        ("tre", "quattuor", "quin", "sex", "septen", "octo",
         "novem", "viginti", "triginti", "quadraginti",
         "quinquaginti", "sexaginti", "septuaginti",
         "octoginti", "nonaginti", "ducenti", "trecenti")):
    _SCALE_FACTOR_EN[_pre + "millinillion"] = 10 ** (9003 + 3 * _j)
    _SCALE_FACTOR_EN[_pre + "millinilliard"] = 10 ** (9006 + 3 * _j)
for _w in ("billinillion", "trillinillion", "quadrillinillion",
           "micrillion", "nanillion", "picillion", "femtillion",
           "attillion", "zeptillion", "neel", "padam",
           "shankha", "mahashankha", "miliard", "biliard",
           "triliard", "quadriliard"):
    _SCALE_FACTOR_EN[_w] = 10 ** 9
# 通貨名・補助単位名・廃止通貨名・慣用名の閉じた集合。
# 出所: 現行名は ISO 4217 維持機関 SIX Financial Information
# の List One（現行通貨・ファンド、2026-12-19確認）、廃止名は
# 同 List Three（歴史的通貨、2026-12-20確認。markka・
# schilling・ekwele・talonas・karbovanet・zaire等）と旧通貨名
# （ducat・taler・gulden・guinea・groat・kreuzer等）、補助単位名
# は現行通貨の補助単位（chetrum・laari・mongo・kurus・tiin・
# tiyin・pya・iraimbilanja・lwei・qindarka・fening・millime・
# centas・sent・penni・lepton等）、慣用名は greenback・buck・
# quid・loonie・toonie・aussie・kiwi・randjie・fiver・tenner・
# simoleon・smacker・tanner・dosh・wonga 等、補助単位の続き
# （halier・oyra・oyrur・stotin・likuta・sengi・cauri・
# bipkwele・pruta・kak）、廃止名の続き（tical・toman・qiran・
# abbasi・shahi・pahlavi・daric・chervonets・altyn・denga・
# polushka・pengo・krajczar・punt・perper・banica・onza・
# doblon・vintem・pataco・akce・kurush・nasri・kharub・
# buqsha・zalat・hwan・grivna・sapeca）、暗号資産とその
# 補助単位（satoshi・lamport・lovelace・dai・qnt等。solana・
# gwei・xmr・zec・hbarは既収）、取引単位語（pip・tick・lot・
# pipette。為替・市場取引の最小変動単位と取引単位の慣用名）、
# 古代・歴史的通貨名（ギリシャ・ローマ・ユダヤの額面名
# chalkos・cistophorus・diobol・dupondius・gerah・beka・
# kikar・maneh・mina・mite・prutah・quadrans・semis・
# sextans・siglos・talent・triens・triobol・uncia・zuzと
# 同類の dichalkon・hemiobol・tetrobol・nummus・maah等、
# ターレル系 reichsthaler・speciesthaler・vereinsthaler・
# joachimsthaler・conventionsthalerと -taler 異綴り・
# marienthaler等、libra）、暗号資産名（avalanche・compound・
# cosmos・curve・ether・jupiter・maker・orca・pancakeswap・
# ripple・stellar・sushiswapと同類の quickswap等）と
# 古代・中世通貨名の続き（bolognino・piccolo・bagattino・
# sesino・soldino・matapan・ducaton・fanam・pagoda・pim・
# wen・tongbao・yuanbao・mangir・mahmudi・kasu・dam・
# aurelianus・miliarense・stamenon・pieceofeight・cob）、
# 暗号資産名と補助単位の続き（optimism・mantle・blast・
# linea・scroll・taiko・drift・brett・turbo・drop・
# stroop・planck・sun・shard・near・pudgy・mog・goat）、
# ETH補助単位（babbage・shannon・szabo。Ethereumの額面表の
# kwei・mwei・microether・milliether等も同表）。集合は
# 空白区切りの文字列として持ち、行数を抑える（データ分離は
# 配布経路での読み込み失敗の危険が増えるため採らない）
_CURRENCY_NAME_EN = set(
    "afghani agora agorot andorran anga argentino ariary att aurar "
    "aussie austral avo baht baisa baiza balboa ban bani batzen "
    "bceao beac benjamin birr bolivar boliviano buck butut cedi "
    "cent centai centas centavo centesimi centesimo centime centimo "
    "cfa cfp chetrum chon colon conto cordoba crown cruzado "
    "cruzeiro dalasi denar deni denier dime dinar dinari diram "
    "dirham dirhami dobra doit dollar dong doubloon drachma dram "
    "ducat ecu ekwele emalangeni escudo eurco euro eyrir farthing "
    "fen fening feninga filler fils florin fomento forint franc "
    "fuerte gold gourde greenback groat groschen grosz guarani "
    "guilder guinea gulden halala haler halfpenny hao heller ho "
    "hryvni hryvnia indexadas inti inversion iraimbilanja jeon jiao "
    "karbovanet khoum khoums kina kip kiwi kobo kopeck kopek "
    "kopiyka koruna koruny kreuzer krona krone kronen kroner kronor "
    "kroon kuna kurus kuruslar kwacha kwanza kyat laari lari lat "
    "lei leis lek lempira leone lepta lepton leu lev liard "
    "lilangeni lipa lira lisente litas loonie loti luma lwei "
    "malagasy maloti manat mark marka markka meticais metical "
    "millieme millime millimes milreis moidore mongo mvdol naira "
    "nakfa ngultrum ngwee nickel nuevo ore oro ouguiya paanga paisa "
    "palladium para pataca patacon pence penni penny peseta pesewa "
    "peso pfennig piaster piastre pistole platinum poisha pound "
    "previsional pul pula pya qapik qindarka qindarke qirsh quetzal "
    "quid qurush rand randjie rappen reais reajustado real reis "
    "renminbi rhodesian rial riel ringgit rixdollar riyal riyali "
    "rouble ruble rufiyaa rupee rupiah ryal santim santims satang "
    "sawbuck schilling sdr sen sene seniti sent sente senti sentimo "
    "sequin shekel sheqel shilling silver sixpence soberano sol som "
    "somoni sou sovereign sterling stiver stotinka stotinki sucre "
    "sum syli taka tala taler talonas tambala tenge testoon tetri "
    "thaler thebe threepence tiin tiyin toea tolar toonie tugrik "
    "twonie twoonie tyiyn udi unidad unidades uruguayo valor vatu "
    "wir won xu yemeni yen yuan zaire zecchino zloty "
    "halfpence santeem kapiejka tenne tiyn halere haleru "
    "kopeyka grosh groshe tyiyndar denarius denarii "
    "sestertius sestertii aureus aurei solidus solidi "
    "bezant maravedi obol tetradrachm stater drachm "
    "follis folles tremissis siliqua siliquae zecchini "
    "doppia scudo scudi testone grosso grossi bitcoin "
    "ethereum btc eth xbt usdt usdc xrp ada doge ltc bnb "
    "matic shib trx avax xlm soldo denaro quattrino "
    "baiocco stuiver duit penning daler skilling "
    "rigsdaler zlotych leva dinara kune lipe litai "
    "santimi krooni markkaa drachmae korun fulus halalat "
    "darahim riyalat salung fuang tael sycee candareen "
    "pice cowrie mohur koban tsubo pyeong litecoin "
    "dogecoin cardano solana tether polkadot chainlink "
    "monero zcash filecoin algorand arbitrum uniswap "
    "tezos iota qtum gwei wei xmr zec xtz hbar lunc cro "
    "okb usdd frax ggp jep tvd cnh soldi denari "
    "quattrini baiocchi carlino ducato fiorino duiten "
    "penningen riksdaler speciedaler runstycke pfenning "
    "dukaten leeuwendaalder rijksdaalder tostao tostoes "
    "lati pennia kronur forintok cediwa dananir tamlung "
    "kauri tola bigha maund hedera aptos shiba finney "
    "algo vet fil eos apt arb halier oyra oyrur oyru stotin "
    "likuta makuta sengi cauri bipkwele pruta prutot kak "
    "tical toman qiran kran abbasi shahi pahlavi daric "
    "chervonets chervontsy altyn denga dengi polushka "
    "pengo krajczar krajcar punt perper banica onza doblon "
    "dobla vintem vintens pataco akce akche kurush gurush "
    "nasri kharub buqsha buksha zalat hwan grivna grivnya "
    "sapeca fiver tenner simoleon smacker tanner dosh wonga "
    "satoshi lamport lovelace dai qnt lire carlini "
    "fiorini ducatti testoni doppie daalder oortje "
    "runstycken pfennige rentenmark reichsmark "
    "papiermark duro vellon blanca cuartillo ochavo "
    "macuquina louisdor tournois assignat groszy grosze "
    "korona koronak pengok leke tolara didrachm "
    "hemidrachm fals mithqal qirat habba ashrafi tanka "
    "manilla mitako momme catty picul liang shaku koku "
    "ryo mon shu kan binancecoin cronos fantom zilliqa "
    "kaspa sats aave synthetix decentraland enjin chiliz "
    "theta elrond multiversx raydium wormhole lido "
    "balancer injective immutable stacks pepe floki bonk "
    "wif pyth sui sei strk ethfi eigenlayer etherfi "
    "notcoin taproot ordinals bch bsv dash dcr egld xec "
    "zil icx ont kava celo ftm gmx dydx ldo rndr inj imx "
    "stx kas jup ray tia dym xai nfp meme pol tfuel hnt "
    "iotx cfx dukate florijn livres dirhems paise kanme "
    "toncoin dogwifhat celestia ondo pendle ethena "
    "zksync starknet worldcoin aethir rocketpool steth "
    "cbeth sweth karak usde pyusd fdusd bittensor akash "
    "arweave singularitynet fetchai internetcomputer wld "
    "ena tao fet agix icp pip tick lot pipette chalkos "
    "chalkoi cistophorus cistophori diobol dupondius gerah "
    "beka kikar maneh mina minae mite prutah quadrans "
    "quadrantes semis semisses sextans sextantes siglos "
    "dodrans quincunx septunx dextans deunx bes "
    "talent talenta triens trientes triobol uncia unciae "
    "zuz zuzim reichsthaler speciesthaler vereinsthaler "
    "joachimsthaler conventionsthaler libra librae "
    "avalanche compound cosmos curve ether jupiter maker "
    "orca pancakeswap ripple stellar sushiswap babbage "
    "shannon szabo dichalkon hemiobol tetrobol pentobol "
    "decadrachm nummus miliaresion histamenon tetarteron "
    "basilicon stavraton maah darkemon adarkon kesitah "
    "marienthaler laubthaler albertusthaler reichstaler "
    "speciestaler vereinstaler joachimstaler "
    "conventionstaler kronentaler kwei mwei microether "
    "milliether kether mether gether tron quickswap "
    "velodrome aerodrome jito kamino meteora axie livre "
    "dirhem florijnen octadrachm tridrachm chhatak "
    "silbermark ostmark notgeld santimo dukats talars "
    "fiorin penninge hyperliquid morpho layerzero renzo "
    "puffer lombard solv stakestone dinero pxeth wbeth "
    "sfrxeth frxeth ankreth ethx lseth stmatic stsol "
    "sanctum marinade storj siacoin livepeer audius "
    "vechain hashgraph kusama osmosis thorchain "
    "chainflip zetachain axelar stargate synapse connext "
    "berachain initia hype jto kmno zro rseth lpt ksm "
    "osmo axl stg acx popcat neiro spx fartcoin pnut "
    "aixbt zerebro griffain usdy usdm usdb usdx crvusd "
    "dola paxos paxg xaut usdp hexobol heptobol enneobol "
    "obolos drachme didrachmon tetradrachmon octadrachmon "
    "nummi miliaresia histamena tetartera stavrata "
    "shekelim dupondii victoriatus quinarius "
    "antoninianus argenteus tremisses nomisma hyperpyron "
    "aspron trachy follaro libella sembella teruncius "
    "burgthaler kruisdaalder statendaalder "
    "provintiedaalder traderjoe pangolin spookyswap "
    "spiritswap biswap apeswap babyswap waultswap "
    "jetswap julswap hyperjump elkfinance parisis asper "
    "zolota mangir konventionstaler laubtaler "
    "dodekadrachm chalkous tetrachalkon quadrigatus "
    "bigatus miliarense keration basilikon hyperpyra "
    "tornesello soldino tornese bolognino picciolo "
    "sesino tankah jital falus rupiya chhertum "
    "ichibugin render mantle linea scroll taiko convex "
    "yearn aevo vertex drift lifinity cropper aldrin "
    "saber mercurial solend ramses chronos velocimeter "
    "equalizer swapbased baseswap alienbase dfyn "
    "honeyswap platypus yieldyak benqi euler radiant "
    "moonwell sonne geist exactly notional clearpool "
    "truefi centrifuge kelp swell stader ankr stakewise "
    "originether cvx yfi bal snx perp vrtx velo aero chr "
    "rdnt well gfi tru cfg weeth stmeth wmeth usdn usdj "
    "eurc jpyc brz tryb idrt moodeng chillguy gigachad "
    "retardio michi ponke maneki myro samo bome mew "
    "wojak milady toshi degen bolognino "
    "piccolo bagattino sesino soldino matapan ducaton "
    "fanam pagoda pim wen tongbao yuanbao mangir "
    "mahmudi kasu dam aurelianus miliarense stamenon "
    "pieceofeight cob optimism mantle blast linea "
    "scroll taiko drift brett turbo drop stroop "
    "planck sun shard near pudgy mog goat".split())
# 次元名詞・補助単位。金額の単位ではないため、通常ラベル
# としては通さず unknown で止める
_DIMENSION_EN = {
    "percent", "permille", "permyriad", "point", "share",
    "ton", "tonne", "kilogram", "gram", "milligram", "liter",
    "litre", "milliliter", "millilitre", "meter", "metre",
    "centimeter", "centimetre", "millimeter", "millimetre",
    "kilometer", "kilometre", "hour", "minute", "second",
    "unit", "head", "barrel", "gallon", "ounce", "inch",
    "foot", "feet", "yard", "mile", "acre", "hectare",
    "watt", "volt", "ampere", "ohm", "joule", "calorie",
    "hertz", "degree", "radian", "mole", "kelvin", "celsius",
    "fahrenheit", "milli", "centi", "deci", "deca", "hecto",
    "micro", "nano", "pico", "femto", "atto", "zepto",
    "yocto", "ronto", "quecto", "bps", "ppt", "ppm", "ppb",
    "pct", "percentage", "amp", "byte", "kilobyte",
    "megabyte", "gigabyte", "terabyte", "petabyte",
    "kilowatt", "megawatt", "gigawatt", "terawatt",
    "mbps", "gbps", "kbps", "tbps", "zillion", "gazillion",
    "bajillion", "jillion", "squillion", "googol",
    "googolplex", "horsepower", "decibel", "pixel",
    "megapixel", "bit", "kilobit", "megabit", "gigabit",
    "terabit", "kibi", "mebi", "gibi", "tebi", "pebi",
    "rpm", "squaremeter", "squaremetre", "cubicmeter",
    "cubicmetre", "squarefoot", "squarefeet", "squareinch",
    "squarekilometer", "squareyard", "squaremile",
    "cubicfoot", "cubicfeet", "cubicinch", "basispoint",
    "lightyear", "lumen", "parsec", "angstrom", "knot",
    "farad", "becquerel", "sievert", "katal", "lux",
    "candela", "steradian", "radian", "hertz", "joule",
    "volt", "ohm", "henry", "gray", "exbibyte", "zebibyte",
    "yobibyte", "nibble", "octet", "dyne", "erg", "poise",
    "nit", "stilb", "phot", "gal", "barye", "torr", "psi",
    "mmhg", "btu", "therm", "furlong", "nauticalmile",
    "micron", "astronomicalunit", "squarecentimeter",
    "squaremillimeter", "cubiccentimeter",
    "cubicmillimeter", "cubicyard", "centiare",
    "metricton", "longton", "shortton", "carat",
    "troyounce", "fortnight", "kilohm", "megohm",
    "gradian", "arcminute", "arcsecond", "molarity",
    "molality", "fps", "pph", "googolplexian", "myria",
    "myriameter", "stokes", "gauss", "oersted",
    "maxwell", "lambert", "nanovolt", "kilopascal",
    "megapascal", "hectopascal", "millibar",
    "squarecentimetre", "cubiccentimetre",
    "squaremillimetre", "cubicmillimetre", "gramme",
    "kilogramme", "millisiemens", "kilosiemens",
    "footcandle", "apostilb", "pennyweight", "troypound",
    "cubit", "mph", "kph", "flops", "tflops", "gflops",
    "mflops", "perbillion", "osmolarity", "gon",
    "googolduplex", "googoltriplex", "gigapascal",
    "centibar", "kilobar", "squarekilometre",
    "cubickilometre", "squaredecimetre",
    "cubicdecimetre", "squaredecameter",
    "cubicdecameter", "microsiemens", "kmh", "mps",
    "rps", "iops", "pflops", "osmolality", "normality",
    "rankine", "reaumur", "googolplexiplex",
}
# 次元基部へのSI接頭辞形（Decipascal・Millinewton・
# Kilodalton等）と面積体積の接頭辞形は一般形で生成する
_DIMENSION_EN |= {
    "pascal", "newton", "atmosphere", "dalton", "roentgen",
    "curie", "siemens", "bar", "barn", "rad", "rem", "var",
    "nox", "skot", "bril", "talbot", "candlepower",
    "newtonmeter", "kilopond", "kilogramforce", "wattpeak",
    "brakehorsepower", "deciare", "mips", "bogomips",
    "dotsperinch", "wordsperminute", "pagesperminute",
    "osmole", "milliosmole", "milliequivalent",
    "microequivalent", "partspermillion", "partsperbillion",
    "partspertrillion", "percapita", "peremployee",
    "perworker", "percustomer", "delisle", "romer",
    "centigrade", "annum", "perannum", "svedberg",
    "plancktime", "googolquadruplex", "googolquintuplex",
    "poundforce", "ounceforce", "gramforce", "tonneforce",
    "poiseuille", "cubicmile", "perhousehold", "perorder",
    "pertransaction", "perday", "perweek", "permonth",
    "peryear", "partsperthousand", "googolsextuplex",
    "googolseptuplex", "googoloctuplex", "googolnonuplex",
    "googoldecuplex", "poundal", "tonforce", "rhe",
    "abmho", "statmho", "boardfoot", "stere", "hogshead",
    "bushel", "peck", "fluidounce", "tablespoon",
    "teaspoon", "firkin", "kilderkin", "hundredweight",
    "longhundredweight", "shorthundredweight", "lustrum",
    "indiction", "olympiad", "siderealday", "solarday",
    "perbranch", "perfactory", "perplant", "pervehicle",
    "perflight", "perpassenger", "perroom", "perbed",
    "perpatient", "perstudent", "perteacher", "perdoctor",
    "pernurse", "perresident", "perfamily", "perperson",
    "perindividual", "permember", "persubscriber",
    "peruser", "peraccount", "perdevice", "perphone",
    "percomputer", "partspergoogol", "electronvolt",
    "chevalvapeur", "hefnerkerze", "rutherford",
    "gilbert", "cps", "bpm", "robibyte", "quebibyte",
    "characterspersecond", "framespersecond",
    "revolutionsperminute", "pieze",
    "technicalatmosphere", "hartree", "rydberg",
    "minilot", "standardlot", "roundlot", "oddlot",
    "boardlot", "contractsize", "pint", "quart", "fathom", "league",
    "stone", "grain", "scruple", "cord", "dunam",
    "arpent", "morgen", "vara", "chain", "rod", "perch",
    "hand", "span", "ell", "gill", "minim",
    "apothecaries", "acrefoot", "britishthermalunit",
    "metrichorsepower", "ampereturn", "kerma", "molar",
    "molal", "osmol", "internationalunit",
    "atomicmassunit", "unifiedatomicmassunit",
    "electronmass", "protonmass", "neutronmass",
    "bohrmagneton", "nuclearmagneton", "fermi",
    "statutemile", "cable", "perch", "pole", "barleycorn",
    "pica", "didot", "cicero", "agate", "mil", "thou",
    "dunam", "rood", "fluiddram", "minim",
    "dessertspoon", "saltspoon", "coffeespoon",
    "wineglass", "oilbarrel", "keg", "cask", "tun",
    "puncheon", "tierce", "rundlet", "greatgross",
    "bakersdozen", "longhundred", "ream", "quire",
    "bundle", "bolt", "hank", "skein", "spool", "bobbin",
    "decade", "century", "millennium", "eon", "epoch",
    "semester", "trimester", "siderealyear",
    "tropicalyear", "anomalisticyear", "lunaryear",
    "siderealmonth", "synodicmonth", "shake", "jiffy",
    "mach", "revolutionspersecond", "charactersperminute",
    "linesperminute", "breathsperminute", "stepsperday",
    "fulllot", "nanilot", "futurescontract",
    "optionscontract", "tradingunit", "minimumlot",
    "maximumlot", "lotsize", "contractunit",
    "deliveryunit", "settlementunit", "ticksize",
    "googolplexplex", "googolplexianth", "percentile",
    "quartile", "quintile", "decile", "tercile", "sextile",
    "septile", "octile", "nonile", "ventile"}
_DIMENSION_EN |= {
    p + b for p in ("deci", "centi", "milli", "micro", "nano",
                    "pico", "femto", "atto", "zepto", "yocto",
                    "deca", "hecto", "kilo", "mega", "giga",
                    "tera", "peta", "exa", "zetta", "yotta")
    for b in list(_DIMENSION_EN)}
_DIMENSION_EN |= {
    a + p + b for a in ("square", "cubic")
    for p in ("deci", "centi", "milli", "micro", "nano",
              "pico", "femto", "atto", "zepto", "yocto",
              "deca", "hecto", "kilo", "mega", "giga", "tera",
              "peta", "exa", "zetta", "yotta", "ronto",
              "quecto")
    for b in ("meter", "metre")}
_DIMENSION_EN |= {"partsper" + w for w in _SCALE_FACTOR_EN}
_DIMENSION_EN |= {"googol" + w + "plex" for w in
                  ("undecuple", "duodecuple", "tredecuple",
                   "quattuordecuple", "quindecuple",
                   "sexdecuple", "septendecuple",
                   "octodecuple", "novemdecuple",
                   "vigintuple", "centuple", "milluple",
                   "myriad", "thousand", "hundred", "million",
                   "billion", "trillion", "quadrillion",
                   "decillion", "vigintillion", "centillion",
                   "millinillion")}
_DIMENSION_EN |= {w.replace("upleplex", "uplex")
                  for w in list(_DIMENSION_EN)
                  if w.startswith("googol")}
# 単位句に隣接する数値倍率の英字数詞（Half million yen等）
_MULT_WORD_EN = {
    "zero", "two", "three", "four", "five", "six", "seven",
    "eight", "nine", "eleven", "twelve", "thirteen",
    "fourteen", "fifteen", "sixteen", "seventeen", "eighteen",
    "nineteen", "twenty", "thirty", "forty", "fifty", "sixty",
    "seventy", "eighty", "ninety", "half", "quarter",
    "double", "triple", "twice", "thrice", "single",
    "doubled", "halved", "tripled", "quadrupled", "third",
    "fourth", "fifth", "sixth", "seventh", "eighth",
    "ninth", "tenth", "eleventh", "twelfth", "twentieth",
    "thirtieth", "fortieth", "fiftieth", "hundredth",
    "thousandth", "millionth", "times", "quadruple",
    "quintuple", "sextuple", "septuple", "octuple",
    "nonuple", "decuple", "centuple", "treble", "trebled",
    "quintupled", "sextupled", "septupled", "octupled",
    "billionth", "trillionth", "doubling", "tripling",
    "halving", "quadrupling", "undecuple", "duodecuple",
    "tredecuple", "quattuordecuple", "quindecuple",
    "sexdecuple", "septendecuple", "octodecuple",
    "novemdecuple", "vigintuple", "nonupled", "decupled",
    "centupled", "quadrillionth", "quintupling",
    "millionths", "hundredths", "thousandths", "fifths",
    "eighths", "tenths", "thirds", "fourths", "sixths",
    "sevenths", "ninths", "billionths", "trillionths",
}
# 倍率語の序数・複数・-tuple/-tupling形は一般形で生成する
_MULT_WORD_EN |= {
    w + "th" for w in list(_SCALE_FACTOR_EN)
    if w.endswith("illion") or w.endswith("illiard")}
_MULT_WORD_EN |= {w + "s" for w in list(_MULT_WORD_EN)
                  if w.endswith("th")}
_MULT_WORD_EN |= {
    "thirteenth", "fourteenth", "fifteenth", "sixteenth",
    "seventeenth", "eighteenth", "nineteenth", "sixtieth",
    "seventieth", "ninetieth", "sextupling", "septupling",
    "octupling", "nonupling", "decupling", "centupling",
    "trebling", "trigintuple", "quadragintuple",
    "undecupled", "duodecupled", "vigintupled"}
_MULT_WORD_EN |= {w + "s" for w in list(_MULT_WORD_EN)
                  if w.endswith("th")}
_MULT_WORD_EN |= {
    a + b for a in ("twenty", "thirty", "forty", "fifty",
                    "sixty", "seventy", "eighty", "ninety")
    for b in ("first", "second", "third", "fourth", "fifth",
              "sixth", "seventh", "eighth", "ninth")}
_MULT_WORD_EN |= {"onehundredth", "onethousandth",
                  "quartering", "thirding"}
_MULT_WORD_EN |= {w + "s" for w in list(_MULT_WORD_EN)
                  if w.endswith(("ing", "fold", "uple",
                                 "upled"))}
_MULT_WORD_EN |= {"googol" + w + "plex" for w in _MULT_WORD_EN
                  if w.endswith("uple")}
_MULT_WORD_EN |= {w + "s" for w in list(_MULT_WORD_EN)}
_MULT_WORD_EN |= {"one" + w for w in list(_MULT_WORD_EN)
                  if w.endswith(("th", "half", "quarter",
                                 "third"))}
_MULT_WORD_EN |= {w + "thing" for w in
                  ("fif", "six", "seven", "eigh", "nin", "ten")}
_MULT_WORD_EN |= {a + "fold" for a in
                  ("twenty", "thirty", "forty", "fifty",
                   "sixty", "seventy", "eighty", "ninety",
                   "double", "triple", "quadruple", "twelve")}
_MULT_WORD_EN |= {a + "folds" for a in
                  ("twenty", "thirty", "forty", "fifty",
                   "sixty", "seventy", "eighty", "ninety",
                   "double", "triple", "quadruple", "twelve")}
for _stem in ("quinquagint", "sexagint", "septuagint",
              "octogint", "nonagint", "trigint", "quadragint",
              "vigint", "undec", "duodec"):
    _MULT_WORD_EN |= {_stem + "uple", _stem + "uples",
                      _stem + "upled", _stem + "upleds",
                      _stem + "upling"}
_MULT_WORD_EN |= {w + "fold" for w in _SCALE_FACTOR_EN}
_MULT_WORD_EN |= {w + "folds" for w in _SCALE_FACTOR_EN}
_MULT_WORD_EN |= {
    "halves", "twohalves", "oneandahalf", "halfagain",
    "doubly", "triply", "quadruply", "quintuply",
    "sextuply", "septuply", "octuply", "nonuply",
    "decuply", "centuply", "milluply", "quartered",
    "eleventhing", "twelfthing", "twentiething",
    "hundredthing", "thousandthing", "millionthing",
    "billionthing", "firsting", "seconding",
    "ducentuple", "quadringentuple", "quingentuple",
    "sescentuple", "septingentuple", "octingentuple",
    "nongentuple", "milluple", "thousanduple",
    "hundreduple", "millionuple", "billionuple",
    "dozenuple", "scoreuple", "grossuple", "hundredfirst",
    "thousandfirst", "millionfirst", "billionfirst",
    "onehundredfirst", "onegoogolth", "onegoogolplexth",
    "googolth", "googolplexth"}
_MULT_WORD_EN |= {w + "folded" for w in _SCALE_FACTOR_EN}
_MULT_WORD_EN |= {a + "folded" for a in ("two", "ten")}
# 通貨コード。主要コードは大小文字によらず、それ以外は
# 大文字・頭大文字の形だけをコードとして読む（英単語と紛れる
# コードは含めない。大文字形は通常英字語の許可形外で止まる）
# 出所: ISO 4217 維持機関 SIX Financial Information の
# List One（現行通貨・ファンド、2026-12-19確認）と List Three
# （歴史的通貨、2026-12-20確認。DEM・FRF・ITL・ESP・NLG・
# BEF・ATS・FIM・GRD・IEP・PTE・LUF・MTL・CYP・EEK・LVL・
# LTL・SKK・SIT・TRL・ROL・RUR・MZM・GHC・SDD・VEB・PEI・
# ARA・BRC 等の廃止コードを網羅）。RMB・NTD は慣用コード。
# 集合は空白区切りの文字列として持ち、行数を抑える
_CODE_EN = set(
    "ADP AED AFA AFN ALK ALL AMD ANG AOA AOK AON AOR ARA ARP ARS "
    "ARY ATS AUD AWG AYM AZM AZN BAD BAM BBD BDT BEC BEF BEL BGJ "
    "BGK BGL BGN BHD BIF BMD BND BOB BOP BOV BRB BRC BRE BRL BRN "
    "BRR BSD BTN BUK BWP BYB BYN BYR BZD CAD CDF CHC CHE CHF CHW "
    "CLF CLP CNY COP COU CRC CSD CSJ CSK CUC CUP CVE CYP CZK DDM "
    "DEM DJF DKK DOP DZD ECS ECV EEK EGP ERN ESA ESB ESP ETB EUR "
    "FIM FJD FKP FRF GBP GEK GEL GHC GHP GHS GIP GMD GNE GNF GNS "
    "GQE GRD GTQ GWE GWP GYD HKD HNL HRD HRK HTG HUF IDR IEP ILP "
    "ILR ILS INR IQD IRR ISJ ISK ITL JMD JOD JPY KES KGS KHR KMF "
    "KPW KRW KWD KYD KZT LAJ LAK LBP LKR LRD LSL LSM LTL LTT LUC "
    "LUF LUL LVL LVR LYD MAD MDL MGA MGF MKD MLF MMK MNT MOP MRO "
    "MRU MTL MTP MUR MVQ MVR MWK MXN MXP MXV MYR MZE MZM MZN NAD "
    "NGN NIC NIO NLG NOK NPR NTD NZD OMR PAB PEH PEI PEN PES PGK "
    "PHP PKR PLN PLZ PTE PYG QAR RHD RMB ROK ROL RON RSD RUB RUR "
    "RWF SAR SBD SCR SDD SDG SDP SEK SGD SHP SIT SKK SLE SLL SOS SRD SRG "
    "SSP STD STN SUR SVC SYP SZL THB TJR TJS TMM TMT TND TOP TPE "
    "TRL TRY TTD TWD TZS UAH UAK UGS UGW UGX USD USN USS UYI UYN "
    "UYP UYU UYW UZS VEB VED VEF VES VNC VND VUV WST XAD XAF XAG "
    "XAU XBA XBB XBC XBD XCD XCG XDR XEU XFO XFU XOF XPD XPF XPT "
    "XRE XSU XTS XUA XXX YDD YER YUD YUM YUN ZAL ZAR ZMK ZMW ZRN "
    "ZRZ ZWC ZWD ZWG ZWL ZWN ZWR".split())
_MAJOR_CODE_EN = {
    "usd", "eur", "jpy", "gbp", "cny", "krw", "aud", "cad",
    "hkd", "twd", "sgd", "chf", "nzd", "sek", "nok", "dkk",
    "pln", "thb", "inr", "brl", "mxn", "zar", "rmb",
}


_SI_EN = {"k": 1000, "K": 1000, "M": 10 ** 6, "m": 10 ** 6,
          "G": 10 ** 9, "g": 10 ** 9, "T": 10 ** 12,
          "t": 10 ** 12, "B": 10 ** 9, "b": 10 ** 9,
          "P": 10 ** 15, "p": 10 ** 15, "E": 10 ** 18,
          "e": 10 ** 18, "Z": 10 ** 21, "z": 10 ** 21,
          "Y": 10 ** 24, "y": 10 ** 24}
# SI接頭辞の英字（係数表に無い q・r・h・d・c・n・f・a も
# 接着形は等価と確定せず止める）と2文字接頭辞 da（デカ）
_SI_LETTER_EN = set("kmgtbpezyqrhdcnfa")
# 単位語の全類（桁語・通貨名・次元語・倍率語・コード）。
# 接着形は残りの類を列挙で追わず、この和集合に対する
# 一般形で読む: SI接頭辞・da＋単位語（mmillion・marab・
# mpercent・mdouble・mcops・dayen等）は類・複数形・位置に
# よらず同じ形として止める（円だけ係数を返す）。all だけは
# Mall・Ball等の通常語と同形のため除く（通常ラベル優先）。
# 通貨名の残りだけは任意の単一英字でも読む（iyen・xyen等。
# コード・桁・次元・倍率の残りはSIでない接頭辞では読まず、
# Iron等の通常語を止めない）
_UNIT_WORD_EN = (set(_SCALE_FACTOR_EN) | _CURRENCY_NAME_EN
                 | _DIMENSION_EN | _MULT_WORD_EN
                 | {c.lower() for c in _CODE_EN})
_GLUE_UNIT_EN = (
    _UNIT_WORD_EN
    | {p + w for p in _SI_LETTER_EN | {"da"}
       for w in _UNIT_WORD_EN if w != "all"}
    | {p + w for p in "abcdefghijklmnopqrstuvwxyz"
       for w in _CURRENCY_NAME_EN})
_GLUE_WORD_EN = _GLUE_UNIT_EN | {
    "sales", "revenue", "profit", "income", "earnings",
    "assets", "liabilities", "equity", "cash", "total",
    "other", "segment", "business", "ebitda", "margin",
    "growth", "orders", "bookings", "billings", "volume",
    "price", "expense", "expenses", "tax", "dividend",
    "dividends", "capex", "turnover", "receipts",
    "proceeds", "shipments", "inventory", "loans",
    "deposits", "reserves", "depreciation", "amortization",
    "goodwill", "backlog", "subscribers", "users",
    "customers", "stores", "balance", "capital", "debt",
    "loss", "losses", "gain", "gains", "cost", "costs",
    "value", "amount", "payments", "borrowings", "funds",
    "receivables", "payables", "premiums", "claims",
    "pensions", "royalties", "employees", "production",
    "yield", "ratio", "provisions", "buybacks",
    "headcount", "headcounts", "netincome", "eps", "roe",
    "roa", "per", "share", "shares", "stock", "price",
    "workers", "staff", "capacity", "rate", "stake",
    "prepayments", "accruals", "allowances",
    "repurchases", "distributions", "contributions",
    "benefits", "wages", "bonuses", "leases",
    "subscriptions", "research", "overhead",
    "interestexpense", "operatingincome", "pretax",
    "aftertax", "impairments", "salary", "workforce",
    "freecashflow", "grossmargin", "interestincome",
    "interestrate", "servicerevenue", "productrevenue",
    "subscriptionrevenue", "advertisingrevenue",
    "licenserevenue", "commissionincome", "feeincome",
    "rentalincome", "leaseincome", "investmentincome",
    "creditlosses", "creditcosts", "fundingcosts",
    "borrowingcosts", "laborcosts", "personnelcosts",
    "materialcosts", "energycosts", "fuelcosts",
    "logisticscosts", "shippingcosts", "maintenancecosts",
    "insurancecosts", "rentexpense", "leaseexpense",
    "capitalexpenditure", "bookvalue", "marketvalue",
    "enterprisevalue", "currentassets", "fixedassets",
    "tangibleassets", "intangibleassets",
    "currentliabilities", "longtermliabilities",
    "retainedearnings", "treasurystock", "commonstock",
    "preferredstock", "operatingcashflow",
    "investingcashflow", "financingcashflow",
    "operatingmargin", "netmargin", "currentratio",
    "quickratio", "interestcoverage", "payoutratio",
    "bookvaluepershare", "cashflowpershare",
    "impairmentcharges", "stockcompensation",
    "retirementbenefits", "restructuringcharges",
    "writeoffs", "writedowns", "fairvalue",
    "unrealizedgains", "realizedgains", "foreignexchange",
    "currencytranslation", "hedginggains",
    "nonoperatingincome", "extraordinaryitems",
    "discontinuedoperations", "sellingexpenses",
    "administrativeexpenses", "marketingexpenses",
    "operatingexpenses", "generaladministrative",
    "sellinggeneraladministrative", "netassets",
    "shareholderequity", "stockholdersequity",
    "marketcapitalization", "netassetvalue",
    "tangiblebookvalue", "returnonequity",
    "returnonassets", "returnonsales", "netloss",
    "operatingloss", "grossloss", "foreigncurrency",
    "exchangerate", "effectivetaxrate", "discountrate",
    "dilutedshares", "basicshares", "outstandingshares",
    "weightedaverageshares", "transactionvolume",
    "grossmerchandisevolume", "underwritingincome",
    "tradingincome", "commissionexpense", "feeexpense",
    "costofsales", "costofrevenue", "accountspayable",
    "accountsreceivable", "prepaidexpenses",
    "deferredrevenue", "deferredtax", "pricetosales",
    "pricetoearnings", "pricetobook", "cashconversion",
    "returnoncapitalemployed", "netincomeattributable",
    "comprehensiveincome", "othercomprehensiveincome",
    "grossprofitmargin", "of", "and", "before", "after",
    "paid", "received", "goods", "sold", "general",
    "right", "use", "contract", "noncontrolling",
    "accumulated", "research", "development",
    "extraordinary", "nonoperating", "interest"}
_GLUE_WORD_EN |= {w[:-1] for w in list(_GLUE_WORD_EN)
                  if w.endswith("s") and len(w) > 3}
_GLUE_WORD_EN |= {w[:-3] + "y" for w in list(_GLUE_WORD_EN)
                  if w.endswith("ies")}
_GLUE_WORD_EN |= {w[:-2] for w in list(_GLUE_WORD_EN)
                  if w.endswith("es") and len(w) > 4}
_DIMENSION_EN |= {"per" + w for w in list(_GLUE_WORD_EN)
                  if len(w) >= 3}
_DIMENSION_EN |= {"per" + w for w in (
    "shop", "outlet", "location", "facility", "warehouse",
    "office", "school", "hospital", "clinic", "hotel",
    "restaurant", "airport", "port", "station", "train",
    "bus", "taxi", "truck", "car", "motorcycle", "bicycle",
    "boat", "ship", "aircraft", "seat", "ticket", "invoice",
    "payment", "loan", "policy", "claim", "contract",
    "project", "program", "course", "class", "lesson",
    "lecture", "exam", "question", "word", "character",
    "page", "line", "paragraph", "chapter", "book",
    "article", "post", "comment", "download", "upload",
    "click", "view", "impression", "conversion", "lead",
    "prospect", "client", "partner", "vendor", "supplier",
    "manager", "executive", "director", "item", "product",
    "sku", "batch", "pack", "package", "box", "case",
    "pallet", "container", "dose", "tablet", "capsule",
    "injection", "procedure", "operation", "surgery",
    "admission", "discharge", "visit", "consultation",
    "appointment", "booking", "reservation")}


def _double_si_unit(part):
    """二重SI接頭辞＋単位語の接着形（mkmillion等）か。

    接頭辞はSI英字・daの2段までとし（3段以上は Denmark
    等の通常地名と紛れるため読まない）、残りは単位語の
    全類の和集合で読む。all だけは Mall・Ball等の通常語
    優先の留保を二重形にも及ぼし除く。
    """
    firsts = []
    if part.startswith("da"):
        firsts.append(part[2:])
    if part[:1] in _SI_LETTER_EN:
        firsts.append(part[1:])
    for rest1 in firsts:
        seconds = []
        if rest1.startswith("da"):
            seconds.append(rest1[2:])
        if rest1[:1] in _SI_LETTER_EN:
            seconds.append(rest1[1:])
        for rest in seconds:
            cands = {rest}
            if rest.endswith("ies"):
                cands.add(rest[:-3] + "y")
            if rest.endswith("es"):
                cands.add(rest[:-2])
            if rest.endswith("s"):
                cands.add(rest[:-1])
            if "all" not in cands and cands & _UNIT_WORD_EN:
                return True
    return False


def _en_unit_kind(tok):
    """英字語が桁語・通貨語なら (種別, 係数) を返す。

    通貨語の係数は円の場合だけ数値で、外貨は None とする
    （Myen・kJPYのような SI 接頭辞つきも同じ類で読む）。
    """
    low = tok.lower()
    if low in _NORMAL_WORD_EN:
        return None
    # 複数形の候補（francs・zloties・quetzales・soles等）を
    # 同じ類で読む。頭大文字の複数形が通常名として素通し
    # しないための一般形
    bases = {low}
    if low.endswith("ies"):
        bases.add(low[:-3] + "y")
    if low.endswith("es"):
        bases.add(low[:-2])
    if low.endswith("s"):
        bases.add(low[:-1])
    for base in bases:
        if base in _SCALE_FACTOR_EN:
            return ("scale", _SCALE_FACTOR_EN[base])
    if bases & _CURRENCY_NAME_EN:
        return ("currency", 1 if "yen" in bases else None)
    if bases & _DIMENSION_EN:
        return ("currency", None)
    # 三重以上のSI接頭辞形（Mkkmillion・Mkkpercent・
    # Mkkyen・Mkmkmillion等）も段数によらず等価と確定せず
    # 止める。残りが2文字以下のコード形（Dakar等の地名の
    # 偶然の分割）と all（Mall・Ball等の通常語優先の留保。
    # Mkallも同じ）は読まない。Denmark・Canada等の地名は
    # 通常名許可語彙で先に通す
    for base in bases:
        for i in range(3, len(base)):
            if (all(c in _SI_LETTER_EN for c in base[:i])
                    and len(base[i:]) >= 3
                    and base[i:] != "all"
                    and base[i:] in _UNIT_WORD_EN):
                return ("currency", None)
    # 通貨コードの複数形（Cops・Usds・Jpys等）も同じ類で読む
    for base in bases:
        if base.upper() in _CODE_EN and (
                tok[0].isupper() or base in _MAJOR_CODE_EN):
            return ("currency", 1 if base == "jpy" else None)
    # 単位語・通貨コード・指標語の接着複合（Dollarsales・
    # Copsales・Salesmillion・Milliondollarsales等）は、
    # 要素数・順序によらず等価と確定せず止める。語全体が
    # 単位語・コード・指標語の列に分割できる場合だけ読む
    unit_words = _GLUE_UNIT_EN
    glue_words = _GLUE_WORD_EN

    def _glue_base(part):
        cands = {part}
        if part.endswith("ies"):
            cands.add(part[:-3] + "y")
        if part.endswith("es"):
            cands.add(part[:-2])
        if part.endswith("s"):
            cands.add(part[:-1])
        return cands

    # 到達位置ごとに (要素数, 単位要素を含むか) を保持する
    reach = {0: {(0, False)}}
    for i in range(len(low)):
        if i not in reach:
            continue
        for j in range(i + 2, len(low) + 1):
            cands = _glue_base(low[i:j])
            dbl = _double_si_unit(low[i:j])
            if not cands & glue_words and not dbl:
                continue
            is_unit = bool(cands & unit_words) or dbl
            for count, has_unit in reach[i]:
                reach.setdefault(j, set()).add(
                    (count + 1, has_unit or is_unit))
    if any(count >= 2 and has_unit
           for count, has_unit in reach.get(len(low), ())):
        return ("currency", None)
    # 接頭辞＋単位語の接着形。SI接頭辞・da＋単位語の全類
    # （Mmillion・Marab・Mpercent・Mdouble・Mcops・
    # Dayen等）と、任意の単一英字＋通貨名（Myen・Busd・
    # Ayen等）を、複数形の残りも含め同じ一般形で読む。
    # SI係数で読める円だけ係数を返し（da は10倍）、
    # それ以外は等価と確定せず止める。all だけは Mall・
    # Ball等の通常語と同形のため除く（M+ALL の単位形は
    # 通常ラベルを優先する）
    for prefix, coef in ((low[:2], 10), (low[:1],
                                          _SI_EN.get(tok[0]))):
        if prefix == "da":
            rest = low[2:]
        elif len(prefix) == 1 and prefix.isalpha():
            rest = low[1:]
        else:
            continue
        if not rest:
            continue
        rests = {rest}
        if rest.endswith("ies"):
            rests.add(rest[:-3] + "y")
        if rest.endswith("es"):
            rests.add(rest[:-2])
        if rest.endswith("s"):
            rests.add(rest[:-1])
        if "all" in rests:
            continue
        if rests & _CURRENCY_NAME_EN or rests & _MAJOR_CODE_EN \
                or (prefix in _SI_LETTER_EN | {"da"}
                    and rests & _UNIT_WORD_EN):
            yen = bool(rests & {"yen", "jpy"})
            return ("currency", coef if yen else None)
    # 二重SI接頭辞＋単位語（Mkmillion・DaMmillion等）は
    # 係数の積と確定せず止める
    if _double_si_unit(low):
        return ("currency", None)
    return None


def _english_unit_phrase(text):
    """英字単位句を (単位値, 句を除いた残り) で返す。無ければ None。

    句は桁語・通貨語と接続語 in・of の隣接列として位置に
    よらず切り出す。円の単位表記として厳密に解釈できる形
    だけ係数を返し、裸の桁語・外貨・文法外の並びは unknown
    とする。百万JPY・million円のような和語倍率・円との
    複合も同じ句として読む。
    """
    s = unicodedata.normalize("NFKC", text or "")
    toks = list(re.finditer(r"[A-Za-z]+", s))
    kinds = [_en_unit_kind(m.group(0)) for m in toks]
    for i, m in enumerate(toks):
        if m.group(0).lower() == "real" and i + 1 < len(toks) \
                and toks[i + 1].group(0).lower() == "estate":
            kinds[i] = None
    first = [i for i, k in enumerate(kinds) if k]
    if not first:
        return None

    def adjacent(x, y):
        return re.fullmatch(r"[\s\-/]*",
                            s[toks[x].end():toks[y].start()])

    def connector(i):
        return toks[i].group(0).lower() in ("in", "of")

    a = b = first[0]
    while a > 0 and (kinds[a - 1] or connector(a - 1)) \
            and adjacent(a - 1, a):
        a -= 1
    while b + 1 < len(toks) and (kinds[b + 1]
                                 or connector(b + 1)) \
            and adjacent(b, b + 1):
        b += 1
    seq = [(toks[i].group(0).lower(), kinds[i])
           for i in range(a, b + 1)]
    if seq and seq[0] == ("in", None):
        seq = seq[1:]
    core = [k for _w, k in seq if k]
    valid = bool(core)
    if any(k is None for _w, k in seq):
        # 接続語は桁語列と通貨語の間に1つだけ置ける
        at = [i for i, (_w, k) in enumerate(seq) if k is None]
        left = [k for _w, k in seq[:at[0]]] if len(at) == 1 else []
        right = [k for _w, k in seq[at[0] + 1:]] \
            if len(at) == 1 else []
        valid = len(at) == 1 and bool(left) and bool(right) and (
            all(k[0] == "scale" for k in left)
            and len(right) == 1 and right[0][0] == "currency"
            or len(left) == 1 and left[0][0] == "currency"
            and all(k[0] == "scale" for k in right))
    scales = [k[1] for k in core if k[0] == "scale"]
    currencies = [k[1] for k in core if k[0] == "currency"]
    valid = valid and len(currencies) <= 1 and core in (
        [k for k in core if k[0] == "scale"]
        + [k for k in core if k[0] == "currency"],
        [k for k in core if k[0] == "currency"]
        + [k for k in core if k[0] == "scale"])
    factor = 1
    for scale in scales:
        factor *= scale
    is_yen = bool(currencies and currencies[0])
    if is_yen:
        factor *= currencies[0]
    start, end = toks[a].start(), toks[b].end()
    pre, post = s[:start], s[end:]
    # 数値倍率が隣接する形（10 million yen・million yen 10・
    # Half million yen等）は倍率を落として表単位と一致扱いに
    # せず止める。倍率1だけは換算が正しいため通す
    def _num_adjacent(text, before):
        # 括弧・ピリオド区切り（10 (million yen)・10. million
        # yen等）でも倍率の隣接として読む
        sep = r"[\s\-/().]*"
        if before:
            m = re.search(
                r"([0-9][0-9,]*(?:\.[0-9]+)?)" + sep + r"$", text)
            w = re.search(r"([A-Za-z]+)" + sep + r"$", text)
            frac = re.search(r"[½¼¾⅓⅔⅛]" + sep + r"$", text)
        else:
            m = re.match(
                sep + r"([0-9][0-9,]*(?:\.[0-9]+)?)(?![0-9])",
                text)
            w = re.match(sep + r"([A-Za-z]+)", text)
            frac = re.match(sep + r"[½¼¾⅓⅔⅛]", text)
        if m:
            return float(m.group(1).replace(",", "")) != 1
        return bool(frac) or bool(w and (
            w.group(1).lower() in _MULT_WORD_EN
            or w.group(1).lower().endswith("fold")))

    if _num_adjacent(pre, True) or _num_adjacent(post, False):
        valid = False
    # 和語倍率・円・¥・SI 接頭辞が隣接する複合（百万JPY・
    # million円・M yen等）も同じ句として読む。桁語や通貨語と
    # 重なる複合は等価と確定せず止める
    composites = []
    mult = re.search(r"([一二三四五六七八九十百千万億兆]+)$", pre)
    si = re.search(r"(?:^|[\s\-/（(])([kKmMgGtTbBpPeEzZyY])[\s\-/]*$", pre)
    if mult:
        composites.append(_multiplier_value(mult.group(1)))
        pre = pre[:mult.start(1)]
    elif si:
        composites.append(_SI_EN[si.group(1)])
        pre = pre[:si.start(1)]
    elif re.search(r"[円¥][\s\-/]*$", pre):
        composites.append(None)
        pre = re.sub(r"[円¥][\s\-/]*$", "", pre)
    mult = re.match(r"([一二三四五六七八九十百千万億兆]+)"
                    r"(?=$|[\s\-/（）()])", post)
    si = re.match(r"[\s\-/]*([kKmMgGtTbBpPeEzZyY])(?=$|[\s\-/）)])", post)
    if mult:
        composites.append(_multiplier_value(mult.group(1)))
        post = post[mult.end(1):]
    elif si:
        composites.append(_SI_EN[si.group(1)])
        post = post[si.end(1):]
    elif re.match(r"[\s\-/]*[円¥]", post):
        composites.append(None)
        post = re.sub(r"^[\s\-/]*[円¥]", "", post)
    for composite in composites:
        if composite is None:
            if not currencies:
                is_yen = True
            else:
                valid = False
        elif currencies and not scales and currencies[0] == 1 \
                and len(composites) == 1:
            factor *= composite
        elif scales or currencies:
            valid = False
    value = factor if valid and is_yen else \
        "unknown:" + _norm_unit_text(s[start:end])
    # 句を囲んでいた括弧の残骸はラベル名の一部ではない
    rest = re.sub(r"[（(][\s・,，;；:：\-/]*[）)]", " ",
                  pre + " " + post)
    return value, rest


# 小文字のみの英字語は、通常の指標・区分語だけを通す。未知の
# 小文字語（salesva・abar・amw等）は次元核を含む形と区別
# できないため止める（foobar等の未知小文字ラベルは誤停止）
_LOWER_EN = {
    "sales", "revenue", "profit", "income", "assets",
    "liabilities", "equity", "cash", "total", "other",
    "segment", "business", "japan", "asia", "europe",
    "america", "global", "domestic", "overseas", "corporate",
    "energy", "adjustment", "adjustments", "eliminations",
}
_METRIC_JP = r"(?:売上|収益|利益|資産|負債|資本|金額|残高|総額|純額|損益)"
_METRIC_EN = (r"(?:sales|sale|revenue|revenues|profit|income|"
              r"earnings|assets|liabilities|equity|dividends|"
              r"orders|bookings|billings|shipments|production|"
              r"turnover|margin|growth|volume|price|expense|"
              r"expenses|tax|dividend|capex|inventory|balance|"
              r"capital|debt|cost|costs|value|amount|"
              r"receivables|payables|claims|employees|yield|"
              r"ratio|cashflow|ebitda|loss|losses|gain|gains|"
              r"cash|total|other|segment|business|goodwill|"
              r"backlog|subscribers|users|customers|stores|"
              r"funds|payments|borrowings|loans|deposits|"
              r"reserves|depreciation|amortization|premiums|"
              r"pensions|royalties|provisions|buybacks|"
              r"headcount|workers|staff|capacity|rate|stake|"
              r"profits|incomes|equities|margins|volumes|"
              r"amounts|balances|fees|fee|charges|charge|"
              r"expenditure|expenditures|outlay|spending|"
              r"disbursements|collections|remittances|"
              r"withdrawals|takings|outturn|proceeds|"
              r"receipts|investment|investments|prices)")
# 指標語を含むラベルでは、許可語彙・指標語・通常略語以外の
# 英字語は位置によらず（許可修飾語の挿入・接着・和語指標の
# 前後）fail-closed で止める一般形。金額指標語は通常名と
# して通し、数量・比率の指標語は金額指標と同居すれば止める
_METRIC_WORD_EN = set(
    "sale sales revenue profit income earning earnings asset "
    "assets liability liabilities equity dividend dividends "
    "order orders booking bookings billing billings shipment "
    "shipments production".split())
_AMOUNT_WORD_EN = set(
    "margin growth expense cost amount balance value turnover "
    "receipt proceed inventory backlog capex depreciation "
    "amortization goodwill reserve premium claim pension "
    "borrowing receivable payable fund loss gain wage salary "
    "research overhead impairment lease contribution "
    "distribution repurchase allowance accrual prepayment "
    "provision buyback royalty loan deposit debt capital tax "
    "interest rent subscription payment cash ebitda ebit "
    "business segment total other cashflow fee charge "
    "expenditure outlay spending disbursement collection "
    "remittance withdrawal taking outturn investment price "
    "outflow inflow outgo appropriation allocation subsidy "
    "amortisation".split())
_COUNT_WORD_EN = set(
    "volume capacity headcount subscriber user worker staff "
    "workforce yield stake stock share employee ratio rate "
    "person people case square cubic unit quantity count "
    "number area size weight length height width depth "
    "distance speed temperature percent percentage point "
    "index".split())
_JP_AMOUNT = (r"(?:売上|収益|利益|資産|負債|資本|金額|残高|"
              r"総額|純額|損益|合計|総計|小計|原価|費用|配当|"
              r"受注|出荷|生産|販売|営業|経常|経費|管理費|"
              r"人件費|収入|支出|借入|預金|貸出|支払|受取|"
              r"手数料|料金|価格|単価|在庫|棚卸|引当|積立|"
              r"剰余|評価額|調達|返済|償還|回収|資金|損失|"
              r"利得|譲渡|取得|処分|償却|減価|貸付|出資|"
              r"投資|融資|保証|債務|債権|利息|利子|賃料|"
              r"使用料|会費|保険料|年金|給与|賞与|報酬|"
              r"委託|外注|広告|宣伝|研究|開発|設備|購入|"
              r"売却)")
_JP_COUNT = (r"(?:従業員|店舗数|数量|件数|株数|人数|台数|"
             r"世帯|戸数|面積|容量|比率|割合|構成比|利回り|"
             r"稼働率|回転率|シェア|歩留)")
_ALL_WORD_EN = _METRIC_WORD_EN | _AMOUNT_WORD_EN \
    | _COUNT_WORD_EN


def _plural_en(word):
    forms = {word, word + "s", word + "es"}
    if word.endswith("y"):
        forms.add(word[:-1] + "ies")
    return forms


_GLUE_PIECES_EN = set()
for _w in (_NORMAL_WORD_EN | _METRIC_WORD_EN
           | _AMOUNT_WORD_EN | _LOWER_EN | {"in", "of"}):
    _GLUE_PIECES_EN |= _plural_en(_w)
_GLUE_TRIGGER_EN = set()
for _w in _ALL_WORD_EN:
    _GLUE_TRIGGER_EN |= {f for f in _plural_en(_w)
                         if len(f) >= 4}


def _sing_en(low):
    cands = {low, low.removesuffix("s"),
             low.removesuffix("es")}
    if low.endswith("ies"):
        cands.add(low[:-3] + "y")
    return cands


def _glued_trigger(low, words=None):
    # 接着した指標語（単複とも）が前後に付く形。残りが
    # 3文字以上ある場合だけ発動する（Totalsales等の通常
    # 接着形は _glued_ok の分割で通す）
    if words is not None and words is not _ALL_WORD_EN:
        forms = set()
        for w in words:
            forms |= {f for f in _plural_en(w) if len(f) >= 4}
    else:
        forms = _GLUE_TRIGGER_EN
    return any(low[:i] in forms or low[i:] in forms
               for i in range(3, len(low) - 2))


def _glued_ok(low):
    # 接着形（Mancussales・Salesmancus等）は、許可語彙・
    # 指標語・金額指標語の列に全体を分割できる場合だけ通す
    pieces = _GLUE_PIECES_EN
    reach = {0}
    for i in range(len(low)):
        if i not in reach:
            continue
        for j in range(i + 2, len(low) + 1):
            if low[i:j] in pieces:
                reach.add(j)
    return len(low) in reach


# SI単位記号の単一英字。事業Aのような区分名は通すが、指標
# 名詞に付く形（売上A・A売上・sales-A等）は次元核として止める
_SI_SINGLE = set("ABCFG HJKLM NSTVW".replace(" ", ""))


def _english_ok(s):
    """英字部分が通常ラベルの形なら True。"""
    if re.fullmatch(r"[A-Z][&/][A-Z](?:事業|部門)?", s.strip()):
        return True
    # 000・0000は千・万単位の略記であり通常ラベルではない
    if re.search(r"(?<![0-9])0{3,}(?![0-9])", s) and \
            re.search(r"[A-Za-z]", s):
        return False
    _toks = [t.lower() for t in re.findall(r"[A-Za-z]+", s)]
    _all_words = _ALL_WORD_EN
    has_metric = bool(re.search(_JP_AMOUNT, s)) or any(
        _sing_en(t) & _METRIC_WORD_EN
        or _glued_trigger(t, _METRIC_WORD_EN) for t in _toks)
    has_trigger = has_metric or bool(
        re.search(_JP_COUNT, s)) or any(
        _sing_en(t) & _all_words
        or _glued_trigger(t, _all_words) for t in _toks)

    def _allowed(tok, after):
        low = tok.lower()
        if _sing_en(low) & (_NORMAL_WORD_EN | _METRIC_WORD_EN
                            | _AMOUNT_WORD_EN):
            return True
        if low == "real" and re.match(r"(?i)estate\b", after):
            return True
        # 数量・比率の指標語は、金額指標と同居しなければ通す
        return bool(_sing_en(low) & _COUNT_WORD_EN) \
            and not has_metric

    for m in re.finditer(r"[A-Za-z]+", s):
        tok = m.group(0)
        before = s[:m.start()].rstrip()
        after = s[m.end():].lstrip()
        # 区切りを挟んだ隣接（売上-Kw・sales-Kw等）も隣接とみなす
        before_core = re.sub(r"[^A-Za-z0-9一-龥ぁ-んァ-ヶー]+$",
                             "", before)
        after_core = re.sub(r"^[^A-Za-z0-9一-龥ぁ-んァ-ヶー]+",
                            "", after)
        jp_adj = bool(re.search(r"[一-龥ぁ-んァ-ヶー]$",
                                before_core)) or bool(
            re.match(r"[一-龥ぁ-んァ-ヶー]", after_core))
        metric_adj = bool(
            re.search(_METRIC_JP + r"$", before_core)
            or re.match(_METRIC_JP, after_core)
            or re.search(r"(?i)(?:^|[^A-Za-z])" + _METRIC_EN
                         + r"(?:\s+(?:in|of))?$", before_core)
            or re.match(r"(?i)" + _METRIC_EN + r"(?:$|[^A-Za-z])",
                        after_core))
        if tok in ("in", "of", "In", "Of"):
            continue
        # 桁語・通貨語は通常ラベルの一部として通さない。単位句
        # として切り出された残りだけがここへ来る。Real Estate
        # の real は通貨名ではない
        if _en_unit_kind(tok) and not (
                tok.lower() == "real"
                and re.match(r"(?i)estate\b", after)):
            return False
        if len(tok) == 1:
            # in K・in M等の桁略記は単位宣言として止める
            if tok in "KMBTPEZY" and re.search(
                    r"(?i)(?:^|[^A-Za-z])in$|\$$", before):
                return False
            # 事業A・売上X・M&Aは通す。指標名詞に付くSI記号
            # （売上A・A売上・sales-A等）と小文字単一英字
            # （売上a・sales-a等）は次元核として止める
            if tok.islower():
                # iPhone・eBayのような camelCase の先頭だけ通す
                if not re.match(r"[A-Z][a-z]", after):
                    return False
                continue
            if tok in _SI_SINGLE and metric_adj:
                return False
            # 売上V-Aのように和語の後に単一英字が区切りを挟んで
            # 続く形も次元核として止める
            if before and re.search(r"[一-龥ぁ-んァ-ヶー][A-Za-z]"
                                    r"[^A-Za-z0-9一-龥ぁ-んァ-ヶー]$",
                                    before) or \
                    after and re.match(
                        r"[^A-Za-z0-9一-龥ぁ-んァ-ヶー][A-Za-z]"
                        r"(?:$|[^A-Za-z])", after) and jp_adj:
                return False
            continue
        if tok in _NORMAL_EN:
            continue
        if re.fullmatch(r"[A-Z][a-z]", tok):
            if (jp_adj or metric_adj or has_trigger) \
                    and not _allowed(tok, after):
                return False
            continue
        if re.fullmatch(r"[A-Z][a-z]+", tok):
            # 未知の英字語＋指標語（Bushel sales・sales in
            # Bushel・Optimism sales等）は、通常名許可語彙に
            # 無い限り fail-closed で止める一般形。地理名・
            # 事業名・通常固有名詞は許可語彙で通す
            # 未知の英字語は位置によらず（Mancus total sales・
            # Mancus Japan sales・Mancussales・売上高Mancus・
            # 負債合計Mancus等）、通常名許可語彙・指標語・
            # 金額指標語に無い限り fail-closed で止める一般形。
            # 地理名・事業名・通常固有名詞は許可語彙で通す
            # （Grant Japan sales・Accounting Japan sales・
            # Japan total sales等）。接着形は許可語彙・指標語・
            # 金額指標語の列に分割できる場合だけ通す
            low = tok.lower()
            if (has_trigger
                    or _glued_trigger(low, _all_words)) \
                    and not _allowed(tok, after) \
                    and not _glued_ok(low):
                return False
            # Sales・Automotive等。売上Salesのような指標名詞＋
            # 英字語と、Salesmwのような指標語＋小文字接尾は
            # 次元核の形として止める
            if re.search(_METRIC_JP + r"$", before_core):
                return False
            low = tok.lower()
            if any(low.startswith(w) and len(low) - len(w) <= 4
                   for w in ("sales", "revenue", "profit",
                             "income")) and low not in _LOWER_EN:
                return False
            continue
        if re.fullmatch(r"[a-z]+", tok):
            if jp_adj or tok not in _LOWER_EN:
                return False
            continue
        # 大文字語・混合ケース（SALESVA・abVA・SalesVA・NOx等）
        return False
    return True


def _normal_name(name):
    """ラベル名部分が通常形なら True。"""
    s = unicodedata.normalize("NFKC", name or "").strip()
    if not s or len(s) > 40:
        return False
    if re.search(r"[^一-龥ぁ-んァ-ヶーA-Za-z0-9・、&/ .\-]", s):
        return False
    if re.search(r"\d[A-Za-z]|[A-Za-z]\d[A-Za-z]", s) and not \
            re.search(r"(?:IFRS|IAS|IFRIC)第\d+号|\d+株当たり", s):
        return False
    if "様" in re.sub(r"仕様|様子|多様|模様|様々|様式|様相", "", s):
        return False
    return _english_ok(s)


def _bracket_unit_value(content):
    """括弧内が等価接頭＋単位核＋等価接尾の形ならその値を返す。"""
    core = content.strip()
    prefix = r"(?:連結|個別|合計|当期|前期|円換算後|換算後|調整後|消去後|控除後)"
    while True:
        stripped = re.sub(r"^" + prefix + r"[・、,/]?", "", core)
        stripped = re.sub(r"[・、,/]" + prefix + r"$", "", stripped)
        if stripped == core:
            break
        core = stripped
    if not core:
        return None
    return _unit_declaration_value(core)


def _whitelist_label_units(t, original=None):
    """通常宣言形・通常ラベル形なら単位集合を、でなければ None。

    その他及び修正消去（百万円）のような列見出し単位後置形、
    事業A（連結・百万円相当）のような等価接尾形、金額：百万円
    のような宣言形は、名前部分が通常形で単位部分が単位文法に
    一致する場合だけを通す。
    """
    if original and re.search(
            r"[\[\]【】〔〕〈〉《》「」『』<>{}［］｛｝]", original):
        return None
    m = re.fullmatch(r"(.+?)[（(]([^（）()]+)[）)]", t)
    if m and _normal_name(m.group(1)) and not (
            _extra_element_stop60(m.group(1))
            or _extra_element_stop61(m.group(1))
            or _extra_element_stop62(m.group(1))
            or _extra_element_stop63(m.group(1))
            or _extra_element_stop64(m.group(1))
            or _extra_element_stop66(m.group(1))
            or _extra_element_stop67(m.group(1))
            or _extra_element_stop68(m.group(1))
            or _extra_element_stop69(m.group(1))
            or _extra_element_stop70(m.group(1))
            or _extra_element_stop71(m.group(1))
            or _extra_element_stop72(m.group(1))
            or _extra_element_stop73(m.group(1))
            or _extra_element_stop74(m.group(1))
            or _extra_element_stop75(t)
            or _extra_element_stop76(t)
            or _extra_element_stop77(t)
            or _extra_element_stop78(t)
            or _extra_element_stop79(t)
            or _extra_element_stop80(t)
            or _extra_element_stop81(t)
            or _extra_element_stop82(t)
            or _extra_element_stop83(t)
            or _extra_element_stop84(t)
            or _extra_element_stop85(t)
            or _extra_element_stop86(t)
            or _extra_element_stop87(t)
            or _extra_element_stop88(t)
            or _extra_element_stop89(t)
            or _extra_element_stop90(t)
            or _extra_element_stop91(t)
            or _extra_element_stop92(t)
            or _extra_element_stop93(t)
            or _extra_element_stop94(t)
            or _extra_element_stop95(t)) and not (
            # 日本目安（百万円）のように修飾の形で終わる名前は
            # 通常の列見出し単位後置形として通さない
            re.search(r"[安位値感的仮凡約概]$|[感的][A-Z0-9]$", m.group(1))
            or re.search(r"[一-龥][ぁ-ん]+$", m.group(1))
            and not re.search(r"(?:その他|もの|こと)$", m.group(1))):
        v = _bracket_unit_value(m.group(2))
        if v is not None:
            return {v}
    m = re.fullmatch(r"(金額|単位|金額単位|表示単位)[:：]"
                     r"(.+?)(評価損|評価益|売上高|営業利益|"
                     r"経常利益|純利益|残高|金額)?", t)
    if m:
        v = _bracket_unit_value(m.group(2))
        if v is not None:
            return {v}
    if re.fullmatch(r"(?:連結|個別)?(?:合計|総計|計)", t):
        return set()
    m = re.fullmatch(r"(.+?)(?:連結|個別|合計|当期|前期|調整後|"
                     r"換算後|円換算後|消去後|控除後)?("
                     + _UNIT_CORE2 + r")"
                     r"(相当|換算後|表示|単位|額|ベース|建て)", t)
    if m and _normal_name(m.group(1)) and not \
            _extra_element_stop63(m.group(1)) and not \
            _extra_element_stop64(m.group(1)) and not \
            _extra_element_stop66(m.group(1)) and not \
            _extra_element_stop67(m.group(1)) and not \
            _extra_element_stop68(m.group(1)) and not \
            _extra_element_stop69(m.group(1)) and not \
            _extra_element_stop70(m.group(1)) and not \
            _extra_element_stop71(m.group(1)) and not \
            _extra_element_stop72(m.group(1)) and not \
            _extra_element_stop73(m.group(1)) and not \
            _extra_element_stop74(m.group(1)) and not \
            _extra_element_stop75(m.group(1)) and not \
            _extra_element_stop76(m.group(1)) and not \
            _extra_element_stop77(m.group(1)) and not \
            _extra_element_stop78(m.group(1)) and not \
            _extra_element_stop79(m.group(1)) and not \
            _extra_element_stop80(m.group(1)) and not \
            _extra_element_stop81(m.group(1)) and not \
            _extra_element_stop82(m.group(1)) and not \
            _extra_element_stop83(m.group(1)) and not \
            _extra_element_stop84(m.group(1)) and not \
            _extra_element_stop85(m.group(1)) and not \
            _extra_element_stop86(m.group(1)) and not \
            _extra_element_stop87(m.group(1)) and not \
            _extra_element_stop88(m.group(1)) and not \
            _extra_element_stop89(m.group(1)) and not \
            _extra_element_stop90(m.group(1)) and not \
            _extra_element_stop91(m.group(1)) and not \
            _extra_element_stop92(m.group(1)) and not \
            _extra_element_stop93(m.group(1)) and not \
            _extra_element_stop94(m.group(1)) and not \
            _extra_element_stop95(m.group(1)) and not \
            re.search(r"\d$", m.group(1)) and \
            (re.fullmatch(r"[一-龥]+(?:業|上|高|額|益|損|費|計|社|部|門)[A-Z]", m.group(1))
             or re.search(r"(?:高|額|益|損|費|原価|残高|金額|計|"
                          r"収益|資産|負債|資本|利益|損失|売上)$",
                          m.group(1))
             or m.group(1) in ("日本", "その他", "全社", "消去",
                               "連結", "個別", "合計", "欧州",
                               "海外", "国内", "アジア", "北米")
             or m.group(1) in _NORMAL_EN
             or m.group(1) in ("sales", "revenue")) and not \
            re.search(r".+(?:連結|個別|合計|当期|前期|調整後|"
                      r"換算後|消去後|控除後).+", m.group(1)):
        v = _parse_unit_expr(m.group(2))
        if v is not None:
            return {v}
    return None


# カタカナの通常事業名・地理名。指標語と同居する未知の
# カタカナ語（マンカス売上高・売上高マンカス等）は
# 位置によらず止める一般形の許可側
_KATA_OK = {
    "レンジ", "エンド", "アドバイザリー", "カラー",
    "ファントム", "ストック", "プラン", "ビークル",
    "プライベート", "エクイティ", "デット", "ファンド", "リスク",
    "ユーロ", "ドル", "レート", "ガラス",
    "ローン", "シンジケート", "アレンジ", "フェアネス", "オピニオン",
    "ポートフォリオ", "ウェルス", "ショート", "ロング",
    "その他", "アウトソーシング", "アウトプット", "アエロスペース",
    "アグリカルチャー", "アザー", "アジア", "アジャストメント",
    "アセット", "アセンブリー", "アトランティック", "アドバタイジング",
    "アニメ", "アパレル", "アビエーション", "アプライアンス",
    "アメリカ", "インシュアランス", "インターナショナル", "インターナル",
    "インダストリアル", "インフラ", "インプット", "インベストメント",
    "ウイスキー", "ウェルネス", "ウォッチ", "ウォーター",
    "ウオッチ", "エアクラフト", "エアライン", "エクイップメント",
    "エクスターナル", "エクスポージャー", "エデュケーション", "エネルギー",
    "エレクトリック", "エレクトロニクス", "エンジニアリング", "エンジン",
    "エンターテインメント", "エンティティ", "オイル", "オセアニア",
    "オフライン", "オペレーション", "オペレーティング", "オンライン",
    "オートモーティブ", "オートモービル", "オーバーシーズ", "カスタマー",
    "カテゴリー", "カメラ", "カリビアン", "カンパニー",
    "ガス", "キャッシュ", "キャピタル", "キャンディ",
    "ギア", "クラウド", "クレジット", "グラス",
    "グループ", "グローバル", "ケミカル", "ケーブル",
    "ゲーミング", "ゲーム", "コア", "コイル",
    "コスト", "コスメ", "コスメティクス", "コマーシャル",
    "コミック", "コミットメント", "コリア", "コンサルティング",
    "コンシューマー", "コンストラクション", "コンソリデーテッド", "コンテンツ",
    "コンピューター", "コンポーネント", "コーヒー", "コーポレーション",
    "コーポレート", "サービシング", "サービス", "シェア",
    "システム", "シッピング", "シャフト", "シャンパン",
    "シート", "ジェネラル", "ジャパン", "ジュエリー",
    "ジュース", "スタッフィング", "ストラクチャード", "スナック",
    "スプリング", "スペシャル", "スポーツ", "スマートフォン",
    "セキュリティ", "セグメント", "セミコンダクター", "センサー",
    "センシング", "セールス", "ソフトウェア", "ソリューション",
    "タイワン", "タックス", "タブレット", "タービン",
    "チャイナ", "チャネル", "チューブ", "チョコレート",
    "チーズ", "ツーリズム", "テクノロジー", "ディストリビューション",
    "ディスプレイ", "ディフェンス", "デジタル", "デバイス",
    "デベロップメント", "デュレーション", "デリバティブ", "データ",
    "トラック", "トラベル", "トランスポート", "トレイン",
    "トレーディング", "トータル", "ドメスティック", "ナショナル",
    "ヌードル", "ネット", "ネットワーク", "ノースアメリカ",
    "ハウジング", "ハンドラー", "ハードウェア", "バイオ",
    "バス", "バター", "バッテリー", "バルブ",
    "バンキング", "パイプ", "パシフィック", "パネル",
    "パブリッシング", "パワー", "ヒエラルキー", "ビジネス",
    "ビューティー", "ビークル", "ビール", "ファイナンス",
    "ファイバー", "ファッション", "ファーマ", "フィットネス",
    "フィナンシャル", "フィルム", "フォン", "フォーリン",
    "フレーム", "フレームワーク", "フロー", "フード",
    "ブランド", "ブレッド", "ブロードキャスティング", "プラットフォーム",
    "プランニング", "プリンター", "プレート", "プロジェクター",
    "プロダクション", "プロダクト", "プロパティ", "プロフォーマ",
    "ヘッジ", "ヘルスケア", "ベアリング", "ベッセル",
    "ベース", "ホテル", "ホールセール", "ホールディング",
    "ホールディングス", "ポイント", "ポンプ", "マイニング",
    "マシナリー", "マテリアル", "マニュファクチャリング", "マネジメント",
    "マリン", "マーケット", "マーケティング", "マーチャンダイズ",
    "ミュージック", "ミルク", "ムーブメント", "メイン",
    "メディア", "メディカル", "モジュール", "モデル",
    "モバイル", "モビリティ", "モーター", "モーターサイクル",
    "ヨーロッパ", "ユーティリティ", "ライス", "ライフサイエンス", "ライフスタイル",
    "ライン", "リアルエステート", "リストラクチャリング", "リテール",
    "リージョナル", "リース", "レジデンシャル", "レジャー",
    "レジン", "レストラン", "レベル", "レンタル",
    "レールウェイ", "ロジスティクス", "ローカル", "ワイヤー",
    "ワイン", "ワールドワイド",
}
_KANJI_UNIT = (
    "斤勺畝里間尺寸朱才毛糸忽尋丈町石両分厘反歩貫匁"
    "俵升合斗坪畳名人社個口倍台戸本枚頭羽匹回席室棟"
    "筆店校園床機隻基組式点票通部冊巻着足丁張面筋束"
    "箱袋缶瓶挺領把杯皿梱帖釜樽函匙鉢壺籠椀掴握摘撮"
    "畦陌阡錙銖鎰鈞仞咫跬双対包刻幅揃文段軸連銭頃"
    "錠服剤粒滴房軒階層封葉枝茎膳砲艦艇輌顆斛駄塊輪尾脚門折")


# 宣言・動作名詞と終端名詞の位置文法（一般形）: 宣言・動作
# 名詞＋終端名詞だけの通常形（購買事業・開示事業等）は通し、
# 余分な要素（単独漢字・接辞・未知の2字修飾語・宣言の対・
# 尾の漢字・助詞挟み・代理要素・英字コード・単字カタカナの
# 所有格・期間表示・列挙と散文の述語）が同居する形は、要素の
# 字面・位置・列挙字形・述語の言い換えによらず止める。
# 修飾語として説明できる2字語（連結・個別・市場・繰延等）と
# 所有格の通常形（未行使のオ等、前の複合語が3字以下）と
# 会計基準略語の参照形（IFRS表示科目・FVTPL金融資産等）は通す
_D60 = frozenset(
    "申告 開示 公表 発表 報告 登録 記録 保管 保有 査定 鑑定 "
    "見積 請求 入金 出金 送金 標記 決済 届出 提出 交付 受領 "
    "支払 受取 精算 換金 両替 表示 表記 明記 記載 計上 算定 "
    "評価 明示 掲記 測定 計測 算出 受払 公示 告知 通知 連絡 "
    "購買 調達 供給 輸出 輸入 製造 買収 申請 承認 監査 保険 "
    "税金 伝達 発信 案内 説明 紹介 掲載 提示 送付 配布 公知 "
    "告示 申込 登記 認定 許可 認可 審査 検査 調査 確認 検証 "
    "計算 配達 配送 運送 郵送".split())
_ACT60 = frozenset(
    "取得 売却 購入 販売 仕入 在庫 棚卸 取引 売買 譲渡 担保 "
    "借入 貸付 預金 積立 引当 償却 減損 決算 予算 実績 見込 "
    "予想 計画 目標 配当 増資 減資 分割 承継 委託 受託 契約 "
    "解約 更新 締結 発行 償還 利息 配賦 按分 集計 控除 加算 "
    "振替 繰越 繰延 前払 未払 前受 未収 買掛 売掛 手形 為替 "
    "相場 対価 処分 返済 引受 募集".split())
_DALL60 = _D60 | _ACT60
_E60 = frozenset(
    "営業所 事務所 事業部 売上高 合計額 事業 部門 会社 費用 "
    "資産 負債 現金 数量 単価 価格 件数 総額 内訳 明細 一覧 "
    "情報 状況 推移 動向 利益 収益 残高 工場 支店 本社 本部 "
    "地域 店舗 分野 市場 売上 金額 収入 支出 損益 倉庫 施設 "
    "機関 組織 単位 比率 窓口 法人 割合 拠点 項目 科目 区分 "
    "分類 対象 範囲 期間 時点 方法 基準 内容 結果 状態 規模 "
    "水準 程度 様式 形式 種類 部類 本店 支社 営業部 子会社 "
    "関連会社 書類".split())
_ORG60 = frozenset(
    "事業 部門 会社 営業所 事務所 事業部 工場 本社 本部 支店 "
    "店舗 地域 項目 支店 本店 営業部 子会社 関連会社".split())
_MOD60 = frozenset(
    "為替 平均 期末 期首 期中 換算 予約 金利 割引 実効 法定 "
    "負担 政策 基準 公定 市場 実勢 日本 韓国 台湾 中国 香港 "
    "英国 米国 欧州 海外 国内 アジア 北米 南米 全社 連結 個別 "
    "産業 繰延 生命 残存 当期 当初 損益 減価 提供 制限 可能 "
    "金融 営業 管理 一般 特別 経常 親会社 子会社 関連 対象 "
    "重要 主要 新規 既存 将来 現在 過去 固定 流動 有形 無形 "
    "自己 他社 当社 会社 事業 地域 部門 店舗 工場 本社 価格 "
    "数量 金額 売上 収益 利益 費用 資産 負債 資本 株式 債券 "
    "借入 貸付 預金 現金 商品 製品 原材料 仕掛 完成 半導体 "
    "自動車 電子 機械 化学 食品 医薬 建設 不動産 運輸 通信 "
    "情報 技術 研究 開発 製造 販売 購買 調達 物流 倉庫 "
    "配送".split())
_AFFIX60 = ("非未不純対当総再既各本同他全新旧前後内外上下有無"
            "住先年月日額金益損費率的料首動差")
_DCHAR60 = frozenset("".join(_DALL60))


def _e60_at(sk, i):
    for el in (3, 2):
        if len(sk[i:i + el]) == el and sk[i:i + el] in _E60:
            return el
    return 0


def _decl_extra60(sk, prose=False):
    n = len(sk)
    if n < 4 or n > 11:
        return False
    if sk[1:3] in _DALL60:
        el = _e60_at(sk, 3)
        if el:
            tail = n - (3 + el)
            if prose:
                return True
            if tail == 0 and (sk[3:3 + el] in _ORG60 or
                              sk[3:3 + el] in
                              ("書類", "損益", "金額", "価格")
                              and sk[0] not in _AFFIX60):
                return True
            if tail >= 1 and sk[3:3 + el] in (
                    "営業所", "事務所", "事業部", "支店", "本店"):
                return True
        if prose and n <= 7:
            return True
    if sk[:2] in _DALL60:
        el = _e60_at(sk, 3)
        if el:
            tail = n - (3 + el)
            if prose:
                return True
            if tail == 0 and (sk[3:3 + el] in _ORG60
                              or sk[3:3 + el] == "書類"
                              or sk[2] not in "益損差額金率費"
                              and sk[3:3 + el] in
                              ("損益", "金額", "価格")):
                return True
            if sk[3:3 + el] in ("営業所", "事務所", "事業部",
                                "支店", "本店"):
                return True
        if prose and n <= 7:
            return True
    if n >= 6 and sk[:2] in _DALL60 and sk[2:4] in _DALL60 \
            and sk[4:] in _ORG60:
        return True
    if n in (6, 7) and _e60_at(sk, 4) == n - 4:
        if sk[2:4] in _DALL60 and sk[:2] not in _MOD60 \
                and sk[:2] not in _DALL60:
            return True
        if sk[:2] in _DALL60 and sk[2:4] not in _MOD60 \
                and sk[2:4] not in _DALL60:
            return True
    el = _e60_at(sk, 2) if sk[:2] in _DALL60 else 0
    if el and n == 2 + el + 1 and (prose or sk[2:2 + el] in
                                   ("営業所", "事務所", "事業部")):
        return True
    if prose:
        if n in (4, 5) and sk[:2] in _DALL60 \
                and _e60_at(sk, 2) == n - 2:
            return True
        if 5 <= n <= 7 and (sk[-3:] in _E60 or sk[-2:] in _E60):
            if any(sk[i:i + 2] in _DALL60 for i in range(n - 1)):
                return True
            if n == 5 and sk[1] in _DCHAR60:
                return True
    return False


def _extra_element_stop60(s):
    if len(s) > 40:
        return False
    core = s.rstrip("。")
    if re.fullmatch(r"[一-龥]{4,}の[ァ-ヶー]", core):
        return True
    if len(core) <= 16:
        for m in re.finditer(
                r"(?<![A-Za-z0-9])(?:[A-Z]+[0-9]*|[0-9]+[A-Z]+)"
                r"(?![A-Za-z0-9])", core):
            code = m.group(0)
            runs = []
            b = re.search(r"[一-龥及並]+$", core[:m.start()])
            a = re.match(r"[一-龥及並]+", core[m.end():])
            if b:
                runs.append(b.group(0))
            if a:
                runs.append(a.group(0))
            for run in runs:
                rr = run.replace("及", "").replace("並", "")
                exempt = code.rstrip("0123456789") in (
                    "IFRS", "IAS", "IFRIC", "ASU", "FVTPL",
                    "FVTOCI", "EBITDA")
                if len(rr) >= 3:
                    if exempt and (re.search(
                            r"表示科目|金融資産|金融負債", rr)
                            or rr == "移行日"):
                        continue
                    return True
                if len(rr) == 2 and (rr in _D60 or len(code) == 1
                                     and rr in _ACT60):
                    return True
    subj = None
    pm = re.match(r"^(.+?)[はがを]([ぁ-ん、，]+)$", core)
    if pm and re.search(r"とおり|です|ます|である|ください|該当|"
                        r"参照|いいます|当たります", pm.group(2)):
        subj = pm.group(1)
    else:
        m = re.match(
            r"^(.+?)(?:につきましては以下のとおりです|"
            r"をご参照ください|に該当いたします|に当たります|"
            r"をいいます|は下記のとおりであります|でございます|"
            r"となっております|となります|であります)$", core)
        if m and not re.search(r"[はがを]", m.group(1)):
            subj = m.group(1)
    if subj is not None:
        subj2 = re.sub(r"^\([^()]*\)", "", subj)
        subj2 = re.sub(r"^[^一-龥ァ-ヶーA-Za-zぁ-ん]+", "", subj2)
        subj2 = re.sub(r"^[ァ-ヶーA-Za-z0-9][．、.）):：\-・]",
                       "", subj2)
        clause = subj2.split("、")[-1].split("，")[-1]
        kskel = re.sub(r"[^一-龥]", "", clause)
        skel = re.sub(r"[^一-龥ァ-ヶーA-Za-z0-9]", "", clause)
        if len(skel) <= 12:
            if "の" in clause and not re.match(r"^[一-龥]の",
                                               clause) \
                    and not re.match(
                        r"^[一-龥]{2}の(?:[ァ-ヶー]{2,}|[A-Z])",
                        clause) \
                    and not re.search(
                        r"としての(?:[一-龥]{2}|[ァ-ヶー]{2,})",
                        clause) \
                    and not re.match(r"^[ァ-ヶー]{2,}の", clause) \
                    and not re.match(
                        r"^[ァ-ヶー]{2,}[一-龥]{2}の", clause):
                pass
            elif len(kskel) >= 6 and kskel[-4:-2] in _DALL60 \
                    and _e60_at(kskel, len(kskel) - 2) == 2:
                return True
            elif _decl_extra60(kskel, True):
                return True
            elif re.search(r"[ァ-ヶー]{2,}", clause) \
                    and len(kskel) >= 4 and any(
                        kskel[i:i + 2] in _DALL60
                        for i in range(len(kskel) - 1)) \
                    and _e60_at(kskel, len(kskel) - 3) == 3:
                return True
    if len(core) <= 16 and "。" not in s and not re.search(
            r"[ァ-ヶーA-Za-z]",
            core.replace("ヶ", "").replace("ヵ", "")):
        sk = re.sub(r"[^一-龥]", "", core)
        if re.search(r"[0-9０-９三六]ヶ|ヶ月|ヵ月|カ月", core):
            sk2 = re.sub(r"^[月年日間]|[月年日間]$", "", sk)
            if _decl_extra60(sk2) or (
                    len(sk2) in (4, 5) and sk2[:2] in _DALL60
                    and _e60_at(sk2, 2) == len(sk2) - 2):
                return True
        if re.fullmatch(r"[一-龥]+[0-9]?", core):
            if _decl_extra60(sk):
                return True
        elif re.fullmatch(
                r"[一-龥]+(?:[のへとでもやなはがをに]|から|まで)"
                r"[一-龥]+", core):
            if re.search(r"の[一-龥]{2}$", core) \
                    and not re.match(r"^[一-龥]の", core) \
                    and not re.search(r"^[一-龥]{2}の[一-龥]",
                                      core):
                pass
            elif _decl_extra60(sk):
                return True
    return False



# 余分な要素の同居の境界（一般形）: 宣言名詞＋終端名詞の
# 骨格に余分な要素（修飾語の後置・未知の終端・区切り要素・
# 長い尾・所有格単字の区切り挿入・英字コードの分割同居・
# 散文述語の言い換え）が同居する形は、要素の位置・字面・
# 骨格長によらず止める。修飾語前置の通常形（個別開示項目・
# 公表市場価格・専門店事業等）と所有格の通常形は通す
_ORG_SUFFIX61 = "所部課店点域区地場館院態種"
_END61 = _ORG60 | {"費用", "項目", "拠点"}


def _a61(s, fallback=True):
    if len(s) > 40 or re.search(
            r"[ァ-ヶーA-Za-z]", s.replace("ヶ", "").replace("ヵ", "")):
        return False
    h = re.findall(r"[ぁ-ん]", s)
    if h and not (len(h) == 1 and h[0] not in "のはがをにへとでもやな"):
        return False
    sk = re.sub(r"[^一-龥]", "", re.sub(r"\([^()]*\)", "", s))
    n = len(sk)
    if n < 5:
        return False
    if sk[:2] in _D60:
        el = _e60_at(sk, 2)
        if el and n > 2 + el:
            tail, mid = sk[2 + el:], sk[2:2 + el]
            if tail in ("及", "並", "等"):
                pass
            elif mid in _MOD60 and mid not in _ORG60 and tail in (
                    "価格", "単価"):
                pass
            elif len(tail) == 1 or tail[:2] in _MOD60 or \
                    tail[:2] not in _DALL60 | _E60 | _MOD60 or \
                    len(tail) >= 3:
                return True
        if 5 <= n <= 7 and sk[-1] not in "及並等" and not el \
                and sk[2:-1] not in _DALL60 | _E60 | _MOD60 \
                and sk[-2] in _ORG_SUFFIX61:
            return True
        if 5 <= n <= 7 and sk[-1] in _ORG_SUFFIX61 \
                and _e60_at(sk, 3) == 0 and len(sk[3:]) >= 2 \
                and sk[3:] not in _DALL60 | _E60 | _MOD60:
            return True
        for i in range(3, n - 1):
            el2 = _e60_at(sk, i)
            if el2 and i + el2 in (n, n - 1) \
                    and sk[i:i + el2] in _END61 and i - 2 <= 3:
                return True
    if sk[:2] not in _DALL60 | _E60 | _MOD60:
        el = _e60_at(sk, 2)
        if el and n == 2 + el + 1 and sk[-1] not in "及並等" \
                and sk[2:2 + el] in _END61:
            return True
    for i in range(1, 11):
        if i + 2 > n:
            break
        if sk[i:i + 2] in _D60:
            prefix = sk[:i]
            if len(prefix) == 2 and prefix in _MOD60:
                continue
            if prefix[-1] in "及並":
                continue
            rest = sk[i + 2:]
            el = _e60_at(sk, i + 2)
            if el and sk[i + 2:i + 2 + el] in _END61 \
                    and i + 2 + el >= n - 1 and not (
                        sk[i + 2 + el:] in ("等", "及", "並")
                        and len(prefix) >= 2):
                return True
            el3 = _e60_at(sk, i + 3) if len(rest) >= 3 else 0
            if el3 and sk[i + 3:i + 3 + el3] in _END61 \
                    and i + 3 + el3 >= n - 1:
                return True
            if len(rest) >= 2 and rest[-1] in _ORG_SUFFIX61 \
                    and rest not in _DALL60 | _E60 | _MOD60:
                return True
    if n == 5 and sk[3:5] == "項目":
        return True
    return fallback and _decl_extra60(sk)


def _subj61(subj):
    subj = re.sub(r"^\([^()]*\)", "", subj)
    clause = subj.split("、")[-1].split("，")[-1]
    sk = re.sub(r"[^一-龥]", "", re.sub(r"\([^()]*\)", "", clause))
    if not 5 <= len(sk) <= 8 or len(clause) > 8 \
            or clause.count("の") > 1 or re.search(
                r"[ぁ-ん]", clause.replace("の", "")):
        return False
    if any(sk[i:i + 2] in _D60 for i in range(len(sk) - 1)) \
            and _a61(sk, False):
        return True
    if sk[:2] in _D60:
        el = _e60_at(sk, 2)
        if el and sk[2:2 + el] in _ORG60 \
                and _e60_at(sk, 2 + el) == len(sk) - 2 - el \
                and sk[2 + el:] in _ORG60:
            return True
    return False


def _extra_element_stop61(s):
    core = s.rstrip("。")
    m = re.match(r"^(.+)の[ァ-ヶー]$", core)
    if m and len(re.sub(r"[^一-龥]", "", m.group(1))) >= 4:
        return True
    m = re.fullmatch(r"[A-Za-z]{1,2}[0-9]*([一-龥]{2})", core) or \
        re.fullmatch(r"([一-龥]{2})[A-Za-z]{1,2}[0-9]*", core)
    if m and m.group(1) not in _ORG60 | {"項目"}:
        return True
    m = re.match(r"^[A-Za-z]+[0-9]*([一-龥]{2})[・とや、の\-/]"
                 r"[一-龥]{2,3}$", core) or re.match(
                     r"^[一-龥]{2,3}[・とや、の\-/]([一-龥]{2})"
                     r"[A-Za-z]+[0-9]*$", core)
    if m and m.group(1) in _DALL60:
        return True
    for code in ("IFRS", "IAS", "IFRIC", "ASU", "FVTPL",
                 "FVTOCI", "EBITDA"):
        if code in core and len(core) <= 12:
            sk = re.sub(r"[^一-龥]", "", core.replace(code, ""))
            if re.search(r"表示科目|金融資産|金融負債", sk) and sk not in (
                    "表示科目", "金融資産", "金融負債", "移行日"):
                return True
    if re.search(r"[A-Z][a-z]+", core) and len(core) <= 12:
        sk = re.sub(r"[^一-龥]", "", core)
        if len(sk) >= 4 and sk[:2] in _D60 and (
                sk[2:4] in _E60 or sk[2:5] in _E60):
            return True
    enum = bool(re.match(r"^その[0-9]+[．.、]", core))
    body = re.sub(r"^その[0-9]+[．.、]", "", s.strip())
    m = re.match(r"^(.+?)(?:については|に関しては|につきましては|"
                 r"につきまして|には|は|が|も)(.+)$", body) or re.match(
                     r"^(.+?)(?:に該当|と称|と呼|を意味)(.*)$", body) \
        or re.match(r"^(.+?)(である.*)$", body)
    if m and re.search(r"です|ます|である|ください|とおり|通り|"
                       r"該当|意味|称し|呼び|示し|覧", m.group(2)):
        if _subj61(m.group(1)):
            return True
        if enum:
            sk = re.sub(r"[^一-龥]", "", m.group(1))
            if sk[:2] in _D60 and _e60_at(sk, 2) == len(sk) - 2 \
                    and len(re.findall(r"[ぁ-ん]", m.group(2))) >= 8:
                return True
    return _a61(s)



# 余分な要素の同居の一般形（位置と文法）: 終端名詞を核に、
# 修飾部が既知の名詞複合語へ分割できず余分な要素（未知の
# 2字語・長い前置や中置・及並を挟む前置・区切り要素・尾）
# が同居する形、所有格の単字尾、英字コードと動作名詞の
# 区切り同居、散文述語の主語に余分な要素が同居する形は、
# 宣言語の同義語・尾の長さと字面・区切り字形・主語の長さ
# と構成・述語の言い換えによらず止める。通常の名詞複合語
# （医療機器事業・信用損失費用・金融費用の内訳等）と
# 修飾語前置の通常形は通す
_ORGEND62 = frozenset(
    "営業所 事務所 事業部 営業部 事業 部門 会社 項目 費用 "
    "拠点 店舗 工場 支店 本社 本部 地域 本店 支社 子会社 "
    "関連会社 科目 価格 単価 窓口 施設 機関 組織 単位 法人".split())
_ORGEND_B62 = frozenset(
    "営業所 事務所 事業部 営業部 事業 部門 会社 項目 費用 "
    "拠点 店舗 工場 支店 本社 本部 地域 本店 支社 子会社 "
    "関連会社".split())
_NOUN62 = frozenset(
    "機器 医療 信用 損失 構造 改革 退職 所得 報酬 勤務 関係 "
    "整理 住宅 損害 銀行 証券 戦略 制度 地球 環境 材料 融資 "
    "個人 音響 統合 対照 貸借 有価 財政 経営 成績 業績 詳細 "
    "変動 上昇 下落 統括 投資 取締役 従業員 合計 総額 純損益 "
    "営業利益 経常利益 純利益 総利益 売上高 利益 金額 収益 "
    "売上 損益 資産 負債 資本 現金 預金 商品 製品 債券 内訳 "
    "明細 状況 内容 構成 一覧 情報 推移 動向 結果 状態 規模 "
    "水準 程度 様式 形式 種類 部類 区分 分類 対象 範囲 期間 "
    "時点 方法 基準 比率 割合 数量 件数 収入 支出 残高 株式 "
    "借入 貸付 従業 店舗 工場 地域 部門 事業 会社 費用 項目 "
    "科目 価格 単価 市場 分野 倉庫 施設 機関 組織 単位 窓口 "
    "法人 拠点 本社 本部 支店 本店 支社 子会社 関連会社 "
    "営業所 事務所 事業部 営業部 関係会社 親会社 商工業 "
    "工業 商業 農業 林業 漁業 鉱業 建設業 製造業 卸売 小売 "
    "運輸業 通信業 金融業 保険業 不動産業 飲食 運営 管理 "
    "品質 総務 人事 広報 法務 企画 開発 研究 製造 販売 購買 "
    "調達 物流 配送 顧客 対応 相談 連絡 代理 販売店 代理店 "
    "相談所 研究部 管理部 開発部 開発室 課長 部長 社長 会長 "
    "役員 株主 資金 生成 支配 共同 企業 事業体 持分 帰属 "
    "非支配 実現 未実現 引当金 準備金 積立金 剰余金 資本金 "
    "資本剰余 利益剰余 自己株式 新株 予約権 社債 借入金 "
    "貸付金 売掛金 買掛金 受取手形 支払手形 棚卸資産 "
    "有形固定 無形固定 固定資産 流動資産 流動負債 固定負債 "
    "純資産 株主資本 評価換算 繰延税金 法人税 住民税 事業税 "
    "所得税 消費税 固定資産税 償却費 減価償却 減損損失 "
    "評価損 評価益 売却損 売却益 為替差損 為替差益 金利費用 "
    "支払利息 受取利息 配当金 受取配当 支払配当 役員報酬 "
    "従業員給付 退職給付 確定給付 確定拠出 年金費用 勤務費用 "
    "利息費用 期待運用 数理計算 仮定 前提条件 割引率 昇給率 "
    "退職率 死亡率 給付 持分法 適用 税引前 調整 耐用 年数 "
    "見積 以外 長期 性質 包括 所在 差異 分析 認識 継続 "
    "第三者 債務 保証 影響 品目 集合".split())
_KNOWN62 = _MOD60 | _E60 | _NOUN62 | _DALL60
_TAIL62 = frozenset(
    "内訳 明細 一覧 状況 内容 構成 合計 総額 株式 資産 負債 "
    "収入 関係 整理 統括 投資 取締役 従業員 有価証券 財政 "
    "経営 成績 業績 詳細 情報 変動 上昇 下落 関連 金融 営業 "
    "経常 純利益 総利益 売上高 利益 金額 収益 売上 損益 現金 "
    "預金 資本 債券 数量 件数 支出 残高 比率 割合 推移 動向 "
    "結果 状態 規模 水準 程度 様式 形式 種類 部類 区分 分類 "
    "対象 範囲 期間 時点 方法 基準 名簿 名前 名称 税額 税率 "
    "帯域".split())
_AFFIX62 = frozenset(
    "別資計非未不純対当総再既各本同他全新旧前後内外上下有無"
    "住先年月日額金益損費率的料首動差表書簿税性化者体員用向"
    "系型式点画線切間道所外高部課店室口場館院域区地及並等又"
    "係主")


def _sk62(s):
    s = unicodedata.normalize("NFKC", s or "")
    return re.sub(r"[^一-龥]", "", re.sub(r"\([^()]*\)", "", s))


def _end62(sk, i, pool):
    for el in (4, 3, 2):
        if len(sk[i:i + el]) == el and sk[i:i + el] in pool:
            return el
    return 0


def _seg62(sk, pool=_KNOWN62):
    reach = {0}
    for i in range(len(sk)):
        if i not in reach:
            continue
        for el in (2, 3, 4):
            if sk[i:i + el] in pool:
                reach.add(i + el)
        if sk[i] in _AFFIX62:
            reach.add(i + 1)
    return len(sk) in reach


def _tail62(tail, prefix):
    if tail in _ORGEND_B62 or tail in (
            "価格", "単価", "科目", "連結", "個別", "備考"):
        return False
    if len(tail) == 1:
        if tail in "数率額高費益損別名税帯他係関":
            return True
        return tail in "等及" and _seg62(prefix)
    if tail[0] in "前後" and len(tail) >= 3 and tail[1:3] in \
            _TAIL62 | {"営業", "経常"}:
        return True
    return _seg62(tail, _TAIL62 | _NOUN62 | _E60 | _MOD60)


def _core62(s):
    sk = _sk62(s)
    n = len(sk)
    if n < 4 or n > 24 or len(s) > 24:
        return False
    if sk.startswith("株式会社") or sk.endswith("株式会社"):
        return False
    if sk[:2] in _D60 and sk[-2:] in ("価格", "単価") and n > 4:
        mid = sk[2:-2]
        if not (len(mid) == 2 and mid in _MOD60):
            return True
    for i in range(2, min(5, n - 1)):
        el = _end62(sk, i, _ORGEND62)
        if el and i + el < n:
            if sk[i:i + el] in ("価格", "単価") and \
                    len(sk[i + el:]) == 1 and sk[i + el:] in "等及猫":
                return True
            if not _tail62(sk[i + el:], sk[:i]):
                return True
    for el in (3, 2):
        if n - el >= 4 and sk[n - el:] in _ORGEND_B62:
            if not _seg62(sk[:n - el]):
                return True
            break
    for i in range(n - 3):
        if sk[i:i + 2] in _DALL60:
            el = _end62(sk, i + 2, _ORGEND_B62)
            if el and i + 2 + el < n and not _tail62(
                    sk[i + 2 + el:], sk[:i + 2]):
                return True
    if sk[:2] in _DALL60 and 6 <= n <= 9 and \
            sk[-2] in "所部課店点域区地場館院室口" and \
            sk[-1] not in "及並等" and _end62(sk, 2, _ORGEND62) == 0:
        return True
    return 7 <= n <= 8 and sk[2] in "及並" and \
        sk[3:5] in _DALL60 and sk[5:] in ("項目", "費用")


def _extra_element_stop62(s):
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    m = re.fullmatch(r"(.+)の(.)", re.sub(r"\([^()]*\)", "", core))
    if m and re.search(r"[一-龥ァ-ヶーA-Za-z0-9]$", m.group(1)) and \
            re.fullmatch(r"[一-龥ぁ-んァ-ヶーA-Za-z0-9]", m.group(2)):
        pre = m.group(1)
        psk = _sk62(pre)
        if len(psk) >= 4 and len(core) <= 16 and (
                psk[-2:] in _ORGEND_B62 or psk[-3:] in _ORGEND_B62):
            return True
        if len(psk) == 3 and psk[:2] in _D60 and \
                psk[2] in "所部課店点域区地場館院室":
            return True
        if re.match(r"^[A-Za-z]+", pre) and psk in _ORGEND62:
            return True
    if re.fullmatch(r"[A-Za-z]{1,4}[^一-龥A-Za-z]{1,2}([一-龥]{2})",
                    core) and re.search(
                        r"([一-龥]{2})$", core).group(1) in _DALL60:
        return True
    if re.fullmatch(r"([一-龥]{2})[^一-龥A-Za-z]{1,2}[A-Za-z]{1,4}",
                    core) and core[:2] in _DALL60:
        return True
    if re.match(r"^[A-Za-z]{1,4}[一-龥]{2}"
                r"[・、,，;；:：=〜~\-/／|｜_]", core):
        return True
    sk = _sk62(core)
    if re.search(r"[A-Za-z]", core) and len(core) <= 16 and \
            len(sk) <= 10 and not re.search(r"[ぁ-ん]", core):
        if any(w in sk for w in ("表示科目", "金融資産", "金融負債",
                                 "移行日")) and sk not in (
                "表示科目", "金融資産", "金融負債", "移行日"):
            return True
        if re.search(r"[A-Z][a-z]+|[a-z]+[A-Z]", core):
            for i in range(len(sk) - 1):
                if sk[i:i + 2] in _D60 and _end62(sk, i + 2, _ORGEND62):
                    return True
            if len(sk) >= 6 and any(
                    _end62(sk, i, _ORGEND62)
                    for i in range(2, len(sk) - 1)):
                return True
    body = re.sub(
        r"^(?:その[0-9]+|第[0-9]+|注[0-9]+|[0-9]+|[ァ-ヶ]|"
        r"[a-zA-Z]|[①-⑳])[．.、）)]", "", core)
    body = re.sub(r"^\([^()]*\)", "", body)
    pm = re.match(
        r"^(.+?)(?:については|に関しては|につきましては|"
        r"につきまして|には|は|が|も|を|と|に)(.+)$",
        body) if len(core) <= 34 else None
    subj = None
    if pm and re.search(
            r"です|ます|である|ございます|おります|ください|"
            r"とおり|通り|該当|意味|称し|呼ん|示し|覧|当たります|"
            r"なります|なって|あります", pm.group(2)):
        subj = pm.group(1)
    else:
        m2 = re.match(
            r"^(.+?)(である|であります|でございます|"
            r"となっております|となりました|になります|"
            r"に当たります|に該当いたします|を意味いたします|"
            r"と称しております|と呼んでおります).*$",
            body) if len(core) <= 34 else None
        if m2:
            subj = m2.group(1)
    if subj is not None and len(subj) <= 16 and len(_sk62(subj)) <= 12:
        ssk = _sk62(subj)
        for el in (3, 2):
            if len(ssk) - el == 3 and ssk[-el:] in _ORGEND_B62:
                if not (el == 2 and ssk[-3:] in _ORGEND_B62):
                    pre = ssk[:3]
                    if pre[:2] in _DALL60 or not _seg62(pre):
                        return True
                break
        if _core62(subj):
            return True
        if re.search(r"[A-Za-z]|[ァ-ヶー]{2,}", subj) and \
                len(ssk) >= 4 and ssk[:2] in _DALL60 and \
                _end62(ssk, 2, _ORGEND_B62) == len(ssk) - 2:
            return True
        for i in range(len(ssk) - 1):
            if ssk[i:i + 2] in _DALL60:
                el = _end62(ssk, i + 2, _ORGEND_B62)
                if el and (i > 0 or i + 2 + el < len(ssk)) and not (
                        i + 2 + el < len(ssk) and _tail62(
                            ssk[i + 2 + el:], ssk[:i + 2])):
                    return True
        for i in range(2, len(ssk) - 1):
            el = _end62(ssk, i, _ORGEND_B62)
            if el and i + el < len(ssk) and not _tail62(
                    ssk[i + el:], ssk[:i]):
                return True
    hruns = re.findall(r"[ぁ-ん]+", core)
    particles = {"から", "まで", "より", "ほど", "だけ", "のみ",
                 "など", "くらい", "ぐらい", "ばかり", "こそ",
                 "さえ", "でも", "には", "では", "への", "との"}
    if not re.search(r"です|ます|である|ございます|おります|"
                     r"ください", core) and all(
            len(r) == 1 or r in particles or
            core.endswith(r) and len(r) <= 3 for r in hruns):
        return _core62(core)
    return False



# 余分な要素の同居の一般形（位置と文法）: 宣言・動作名詞と
# 終端名詞の核に、既知の修飾語・名詞、ひらがなの助動詞、
# 接辞、及・並、長い既知語の列、所有格単字、英字コードの
# 区切り同居、散文の主語構成、括弧単位の名前側など、余分な
# 要素が前・中・後のどこに同居しても、要素の字面・長さ・
# 述語の言い換えによらず止める。核だけの通常形（開示事業・
# 調査事業等）と確立した複合語（個別開示項目・公表市場価格、
# 会計基準略語＋表示科目・金融資産・金融負債の核だけの形）、
# 動詞句を含む通常の散文・複合語（表示科目・計上科目・
# 保険費用・税金費用・発行会社・取引価格、宣言＋修飾＋価格・単価の価格複合語等）は通す
_DECL63 = (_D60 - frozenset(
    "保険 税金 表示 表記 明記 記載 計上 算定 評価 測定 計測 "
    "算出 計算 保有 保管 支払 受取 請求 見積 査定 鑑定 承認 "
    "許可 認可 審査 検査 確認 検証 監査 登録 記録 申請 登記 "
    "認定 申込 購買 調達 供給 輸出 輸入 製造 買収 配達 配送 "
    "運送 郵送 入金 出金 送金 精算 換金 両替 受払 標記 掲記"
    .split())) | frozenset(
    "報知 披露 公開 掲示 送達 布告 宣伝 広告 通報 通告 周知 "
    "配信".split())
_ACT63 = _ACT60 - frozenset(
    "前払 未払 前受 未収 繰延 繰越 引当 償却 減損 棚卸 在庫 "
    "借入 貸付 預金 積立 利息 配賦 按分 集計 控除 加算 振替 "
    "相場 対価 手形 為替 売掛 買掛 承継 担保 予算 実績 見込 "
    "予想 計画 目標 増資 減資 分割 委託 受託 解約 更新 締結 "
    "償還 処分 返済 引受 募集 仕入".split())
_E_ACT63 = _ORGEND62 - {"会社", "価格", "単価", "科目"}
_COPULA63 = re.compile(
    r"^(?:です|ます|である|でした|ました|ですね|ますね|"
    r"ございます|おります|ください|でしょう|あい|あいう|だ|"
    r"だった|であろう|かもしれ|せん|ない|ありません|あります|"
    r"なります|となります|いたします|の|は|を|が|も|に関して|"
    r"につき|については|なお|あ|い|う|え|お)+$")
_CODE_SEP63 = re.compile(
    r"^[A-Za-z]{1,4}(?:[^一-龥A-Za-z]|\([^()]*\))+"
    r"(?:" + "|".join(sorted(_DECL63 | _ACT63)) + r")$|"
    r"^(?:" + "|".join(sorted(_DECL63 | _ACT63)) + r")"
    r"(?:[^一-龥A-Za-z]|\([^()]*\))+[A-Za-z]{1,4}$")


def _label_like63(t):
    return all(_COPULA63.match(r)
               for r in re.findall(r"[ぁ-ん]+", t))


def _subject63(core):
    t = re.sub(r"^(?:その[0-9]+|第[0-9]+|注[0-9]+|[0-9]+|"
               r"[ァ-ヶぁ-んa-zA-Z]|[①-⑳])[．.、）)]", "", core)
    t = re.sub(r"^(?:（注）|\(注\)|注記[:：]|※|【[0-9]+】|"
               r"\[[0-9]+\]|（[0-9a-zA-Z]）|\([0-9a-zA-Z]\))",
               "", t)
    m = re.match(
        r"^(.+?)(?:の内容は|の詳細については|に関して、|につき、|"
        r"については|に関しては|につきましては|は以下の|は次の|"
        r"は下記|は別紙|は後述|を参照|は省略|は添付|は別添|"
        r"は、以下の|である。なお|です。なお)", t)
    if m:
        return m.group(1)
    m = re.match(
        r"^(.+?)[はがを](?:以下|次|下記|別|後述|参照|省略|添付|"
        r"とおり|通り|です|ます|である|ございます|おります|"
        r"ください|該当|意味|称し|呼び|示し|覧|当たります|"
        r"なります|なって|あります|以下の項目|次の項目)", t)
    return m.group(1) if m else t


def _extra_element_stop63(s):
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    if not core:
        return False
    m = re.fullmatch(r"(.+)の(.)", re.sub(r"\([^()]*\)", "", core))
    if m and re.fullmatch(r"[一-龥ぁ-んァ-ヶーA-Za-z0-9]",
                          m.group(2)):
        pre = m.group(1)
        if len(pre) >= 4 and not re.search(r"[ぁ-ん]", pre) and \
                any(_sk62(pre).endswith(e) for e in _ORGEND62):
            return True
    if re.search(r"[A-Za-z]", core):
        if _CODE_SEP63.match(core):
            return True
        if len(core) <= 24 and _label_like63(core) and (
                re.match(r"^(?:IFRS|IAS|IFRIC|ASU|FVTPL|FVTOCI|"
                         r"EBITDA)[0-9]*(?:表示科目|金融資産|"
                         r"金融負債).+$", core)
                or re.match(r"^(?:表示科目|金融資産|金融負債)"
                            r".+[A-Za-z][A-Za-z0-9]*$", core)):
            return True
    subj = re.sub(r"(?:\([^()]*\))+$", "", _subject63(core))
    if re.fullmatch(r"(?:" + "|".join(sorted(_DECL63)) +
                    r")[一-龥]{2}(?:価格|単価)", subj):
        return False
    if subj in ("個別開示項目", "公表市場価格") or re.match(
            r"^個別開示項目(?:[前後]|\([^()]*\)[:：]?$)", subj) \
            or re.match(r"^(?:個別開示項目|公表市場価格)"
                        r"[ぁ-ん]+$", subj):
        return False
    if not _label_like63(subj):
        return False
    for i in range(len(subj) - 1):
        d = subj[i:i + 2]
        if d in _DECL63 and subj[i + 2:i + 3] == "の":
            rest = subj[i + 3:]
            for el in (4, 3, 2):
                if rest[:el] in _ORGEND62 and (i > 0 or rest[el:]):
                    return True
        pool = _ORGEND62 if d in _DECL63 else \
            _E_ACT63 if d in _ACT63 else None
        if pool is None:
            continue
        rest = subj[i + 2:]
        for j in range(len(rest) - 1):
            gap = rest[:j]
            if gap and not (re.fullmatch(r"[一-龥]+", gap)
                            or _COPULA63.match(gap)):
                continue
            for el in (4, 3, 2):
                if rest[j:j + el] in pool:
                    return bool(subj[:i] or gap or rest[j + el:])
    return False



# 余分な要素の同居の一般形（位置と文法）: 終端名詞を核に、
# 範囲修飾語（連結・個別・日本・海外・産業・金融・国内・
# 市場）や宣言・動作名詞（除外語彙・同義語を含む類全体）と
# 余分な要素（範囲修飾語・未知語・ひらがな句・間隔の字種・
# 数字・英字コード・所有格単字）が前・中・後のどこに同居
# しても、要素の字面・終端の字形・例外経路・散文述語の
# 言い換え・列挙字形・括弧単位や単位接尾の許可経路によらず
# 止める。核だけの通常形と確立した複合語（個別開示項目・
# 公表市場価格・生命保険費用・日本基準表示科目・医療機器
# 事業等）、所有格・内訳等の通常構成、動詞句を含む通常の
# 散文は通す。矛盾形「個別開示項目」は通常形として通す
_SCOPE64 = frozenset("連結 個別 日本 海外 産業 金融 国内 市場".split())
_END64 = (
    "営業拠点", "事業拠点", "関連会社", "営業所", "事務所",
    "事業部", "営業部", "子会社", "出張所", "連絡所", "営業課",
    "事業課", "事業室", "営業室", "派出所", "駐在所", "研究所",
    "実験室", "配送所", "管理部", "開発部", "研究部", "事業",
    "部門", "会社", "項目", "費用", "価格", "単価", "科目",
    "店舗", "工場", "支店", "本社", "本部", "本店", "支社",
    "支局", "支部", "分室", "分所", "倉庫")
_DALL64 = _DALL60 | _DECL63
_KNOWN64 = _KNOWN62 | _MOD60 | _SCOPE64


def _subject64(core):
    t = re.sub(r"^(?:その|第|注)?[0-9]+[．.、）)]", "", core)
    t = re.sub(r"^[^一-龥ぁ-んァ-ヶーA-Za-z0-9]{0,3}"
               r"(?:[ァ-ヶぁ-んA-Za-z])[．.、）)]", "", t)
    t = re.sub(r"^(?:（注）|\(注\)|注記[:：]|※|【[0-9]+】|"
               r"\[[0-9]+\]|（[0-9a-zA-Z]）|\([0-9a-zA-Z]\))",
               "", t)
    t = re.sub(r"^なお", "", t)
    m = re.match(r"^(.+?)(?:については|に関しては|につきましては|"
                 r"は|が|を)(.+)$", t)
    if m and re.search(
            r"です|ます|である|とおり|通り|ください|参照|省略|"
            r"割愛|であります|ございます|おります|ごとく|如く|"
            r"ようで|形で|内容で|項目で|事項で|こと$|せよ$",
            m.group(2)):
        return m.group(1)
    return t


def _extra_element_stop64(s):
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    if not core:
        return False
    m = re.fullmatch(r"(.+)の(.)", re.sub(r"\([^()]*\)", "", core))
    if m and len(m.group(1)) >= 4 and re.fullmatch(
            r"[一-龥ぁ-んァ-ヶーA-Za-z0-9]", m.group(2)):
        pre = m.group(1)
        psk = _sk62(pre)
        if not core.endswith("その他") and \
                not pre.startswith("の") and \
                not re.search(r"[ぁ-ん]{2,}", pre) and (
                any(d in psk for d in _DALL64)
                or any(e in psk for e in _END64)
                or any(x in psk for x in _SCOPE64)):
            return True
    subj = re.sub(r"の詳細$", "", _subject64(core))
    subj = re.sub(
        r"^(?:[一-龥]{2})の(?=(?:申告|開示|公表|決済|報告|調査|"
        r"取得|保険|表示))", "", subj)
    subj = re.sub(r"(?:\([^()]*\))+$", "", subj)
    if re.search(r"(?:百万円|千円)(?:相当)?$", subj):
        subj = re.sub(
            r"(?:売上高|営業利益|利益|収益|金額)?"
            r"(?:百万円|千万円|万円|千円|円)(?:相当)?$", "", subj)
    subj = re.sub(r"(?:売上高|営業利益|経常利益|純利益|収益|"
                  r"金額|残高)$", "", subj) \
        if re.search(r"(?:営業所|事業|項目|費用|部門|会社|価格|"
                     r"単価|科目)(?:[ぁ-ん]+)?(?:売上高|営業利益|"
                     r"経常利益|純利益|収益|金額|残高)$", subj) \
        else subj
    sk = _sk62(subj)
    hira = re.findall(r"[ぁ-ん]+", subj)
    if re.match(r"^(?:表示科目|金融資産|金融負債).+[A-Za-z]{2,}$",
                subj) and "の" not in subj:
        return True
    if sk in ("個別開示項目", "公表市場価格"):
        return bool(
            (any(len(h) >= 2 for h in hira)
             and not re.search(r"(?:がある|がない|のある|のない)",
                               subj))
            or re.search(r"[0-9A-Za-z]", subj))
    ends = []
    for e in _END64:
        i = sk.find(e)
        while i >= 0:
            ends.append((i, e))
            i = sk.find(e, i + 1)
    if not ends:
        return False
    if "株式会社" in sk or "及び" in subj or "および" in subj \
            or "以外" in subj or "又は" in subj:
        return False
    if len(subj) > 16 or len(sk) > 10 or "の" in subj \
            or len(hira) >= 2:
        return False
    if re.search(r"[ァ-ヶー]{3,}", subj) and not re.search(
            r"(?:日本|海外|連結|個別|産業|金融|国内|市場)$", sk):
        return False
    if "・" in subj and not any(d in sk for d in _DALL64):
        return False
    for i, e in ends:
        pre, post = sk[:i], sk[i + len(e):]
        extra = pre + post
        has_scope = any(x in sk for x in _SCOPE64)
        has_d = any(d in sk for d in _DALL64)
        if has_d and len(extra) == 2 and extra in _DALL64:
            if any(len(h) >= 2 for h in hira) \
                    or re.search(r"[0-9]", subj):
                return True
        if has_scope and len(extra) >= 2 and not sk.endswith(
                ("基準表示科目", "基準計上科目")):
            rest = extra
            for x in _SCOPE64:
                if x in rest:
                    rest = rest.replace(x, "", 1)
                    break
            if len(rest) == 2 or (post and len(rest) <= 3):
                return True
        if has_d and len(extra) >= 2 and not sk.endswith(
                ("基準表示科目", "基準計上科目")):
            rest = extra
            for d in _DALL64:
                if d in rest:
                    rest = rest.replace(d, "", 1)
                    break
            if not rest:
                continue
            dpos = [sk.find(d) for d in _DALL64 if d in sk]
            adjacent = any(
                sk[j:j + 2 + len(e)] in
                [d + e for d in _DALL64 if sk[j:j + 2] == d]
                for j in dpos)
            if post:
                if post in ("及び", "及", "並", "等") or (
                        len(post) == 1
                        and post in "名数率額高費益損別税他係関"):
                    continue
                if post.startswith("者") or sk.endswith(
                        ("引当金", "準備金", "積立金")):
                    continue
                if _seg62(post) and not any(
                        x in post for x in _SCOPE64) \
                        and post not in _SCOPE64 and len(post) >= 3:
                    continue
                return True
            if any(x in rest for x in _SCOPE64):
                return True
            if rest not in _KNOWN64 and not _seg62(rest):
                return True
            if not adjacent:
                if _seg62(pre) and e in ("科目", "項目", "費用",
                                         "会社"):
                    continue
                return True
            continue
        if has_d and len(pre) >= 4 and not post and not sk.endswith(
                ("基準表示科目", "基準計上科目")):
            rest = pre
            for d in _DALL64:
                if d in rest:
                    rest = rest.replace(d, "", 1)
                    break
            if len(rest) >= 2 and rest not in _KNOWN64 \
                    and not _seg62(rest):
                return True
    return len(sk) == 5 and sk[0] in _DCHAR60 \
        and sk[1:3] in _END64 and sk[3:] in _SCOPE64


# 修飾要素の積み重ねの一般形: 接続句(助詞+漢字1字+平仮名の動詞句、
# および等)を剥がし、骨格を宣言・範囲・地理の修飾要素、組織の頭
# (語尾と組織接尾字の形)、既知名詞、未知要素へ分ける。修飾要素の
# 積み重ね(地理どうしを含む)、修飾要素+片仮名・未知の余分、未知・
# 組織の頭の後の修飾要素、宣言+組織の頭+余分、組織の頭+余分、
# その他の所有表現は、要素数・接続語の反復・地理と範囲の組合せ・
# 語尾類義語・組織接尾字・尾の長さによらず止める。宣言どうし・
# 範囲どうしの複合、動詞活用や助詞でつながる修飾、既知の片仮名
# 複合、単字の接尾、確立した複合語は通す。
_ENDVAR65 = frozenset("施設 機関 組織 単位 法人 地域 拠点 窓口".split())
_END65 = frozenset(_END64) | _ENDVAR65
_GEO65 = frozenset(
    "アジア ヨーロッパ アメリカ オセアニア アフリカ ユーラシア "
    "中東 北米 南米 欧州 米国 英国 中国 韓国 台湾 香港".split())


def _skeleton65(s):
    t = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    t = re.sub(r"(?:は|が|を|も|と|にて|において|における|に関して|"
               r"に関する|につき|については|に|へ)?"
               r"(?:上記|下記|以下|次|別紙|添付|後述)(?:の)?"
               r"(?:とおり|通り|項目|事項)?"
               r"(?:です|ます|である|であります|ください|参照)?$",
               "", t)
    t = re.sub(r"(?:を|は|が)?(?:ご)?(?:参照|覧|確認)"
               r"(?:ください|下さい|願います)?$", "", t)
    t = re.sub(r"(?:です|ます|である|であります|ください|下さい|"
               r"願います|となります|になります)$", "", t)
    t = re.sub(r"および|及び|又は|または|並びに|ならびに|その他|"
               r"株式会社|有限会社|合同会社", "", t)
    t = re.sub(r"\([^()]*\)", "", t)
    t = re.sub(r"[^一-龥ァ-ヶーA-Za-z0-9]", "", t)
    if re.search(r"(?:百万円|千円)(?:相当)?$", t):
        t = re.sub(r"(?:売上高|営業利益|経常利益|純利益|収益|金額|"
                   r"残高)?(?:百万円|千万円|万円|千円|円)(?:相当)?$",
                   "", t)
    m = re.search(r"(?:売上高|営業利益|経常利益|純利益|収益|金額|"
                  r"残高)$", t)
    if m and m.start() >= 4:
        t = t[:m.start()]
    return t


_GEOKATA66 = tuple(g for g in _GEO65 if re.fullmatch(r"[ァ-ヶー]+", g))
_ORGSUF66 = "部課室体所店社場館院局庁省会組班係門区県市町村港駅校園団合地"
_MOD66 = ("decl", "scope", "geo")
_EXTRA66 = ("kata", "unknown", "code", "decl1")
_HEAD66 = ("end", "endvar", "known")


def _skeleton66(s):
    t = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    # connective verb phrase: particle + single kanji stem + hiragana
    t = re.sub(r"(?<=[をにへとがはも])[一-龥](?=[ぁ-ん])", "", t)
    t = re.sub(r"(?<=[一-龥ァ-ヶー])[一-龥]"
               r"(?=(?:せて|して|わせて|めて|けて))", "", t)
    sk = _skeleton65(t)
    return re.sub(r"[等及並]+$", "", sk) if len(sk) > 2 else sk


def _elements66(sk):
    n = len(sk)
    best = [(10**9, None)] * (n + 1)
    best[n] = (0, [])
    for i in range(n - 1, -1, -1):
        cand = []
        m = re.match(r"[ァ-ヶー]+", sk[i:])
        if m:
            w = m.group(0)
            if w not in _KATA_OK and any(
                    w.startswith(g) and len(w) - len(g) >= 2
                    for g in _GEOKATA66):
                g = max((g for g in _GEOKATA66
                         if w.startswith(g) and len(w) - len(g) >= 2),
                        key=len)
                cand.append((0, "geo", g))
            elif w not in _KATA_OK and any(
                    w.endswith(g) and len(w) - len(g) >= 2
                    for g in _GEOKATA66):
                g = max((g for g in _GEOKATA66
                         if w.endswith(g) and len(w) - len(g) >= 2),
                        key=len)
                cand.append((0, "kata", w[:-len(g)]))
            else:
                cand.append((0, "endvar" if w == "グループ" else
                             "geo" if w in _GEO65 else "kata", w))
        m = re.match(r"[A-Za-z0-9]+", sk[i:])
        if m:
            cand.append((0, "code", m.group(0)))
        # modifier/head words before known, known before suffix forms
        for pool in ("mod", "known"):
            for el in (4, 3, 2):
                w = sk[i:i+el]
                if len(w) != el:
                    continue
                if pool == "mod" and (w in _DALL64
                                      or w in _SCOPE64
                                      or w in _END65
                                      or w in _GEO65):
                    cand.append((0, "geo" if w in _GEO65 else
                                 "decl" if w in _DALL64 else
                                 "scope" if w in _SCOPE64 else
                                 "endvar" if w in _ENDVAR65 else
                                 "end", w))
                if pool == "known" and w in _KNOWN64 \
                        and w not in _DALL64 \
                        and w not in _SCOPE64 \
                        and w not in _END65 \
                        and w not in _GEO65:
                    # known org-suffix compound reads as endvar
                    kind = "endvar" if el == 3 and w[2] in _ORGSUF66 \
                        and w[:2] in _KNOWN64 | _END65 \
                        else "known"
                    cand.append((0, kind, w))
        if i + 2 < n and sk[i+2] in _ORGSUF66 \
                and sk[i+1] not in _ORGSUF66 \
                and sk[i:i+3] not in _KNOWN64 \
                and sk[i:i+2] not in _DALL64 \
                and sk[i:i+2] not in _SCOPE64 \
                and sk[i:i+2] not in _GEO65:
            cand.append((0 if sk[i+2] in "部課室体" and sk[i:i+2] in _KNOWN64 | _END65 else 1, "endvar", sk[i:i+3]))
        if i + 1 < n and sk[i+1] in _ORGSUF66 \
                and sk[i:i+2] not in _KNOWN64 \
                and sk[i:i+2] not in _DALL64 \
                and sk[i:i+2] not in _SCOPE64 \
                and sk[i:i+2] not in _GEO65:
            cand.append((1, "endvar", sk[i:i+2]))
        if sk[i] in _DCHAR60:
            cand.append((1, "decl1", sk[i]))
        for el, cost in ((2, 2), (1, 2), (3, 3)):
            if i + el <= n:
                cand.append((cost, "unknown", sk[i:i+el]))
        cand.sort(key=lambda c: c[1] == "endvar" and c[0] == 1)
        for cost, kind, w in cand:
            j = i + len(w)
            if j <= n and cost + best[j][0] < best[i][0]:
                best[i] = (cost + best[j][0], [(kind, w)] + best[j][1])
    return best[0][1]


def _kata_ok_like66(w):
    return w in _KATA_OK or w == "ユニクロ" or any(
        len(p) >= 3 and (w.startswith(p) or w.endswith(p))
        for p in _KATA_OK)


def _extra_element_stop66(s, prose=True):
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    if not core:
        return False
    if prose and len(core) <= 40 and re.search(
            r"です|ます|である|であります|ございます|おります|"
            r"ください|とおり|通り|いたします|なります|あります|"
            r"参照|該当いたします|意味いたします", core):
        subj = _subject64(core)
        if subj != core:
            if len(_elements66(_skeleton66(subj))) > 4:
                return False
            return _extra_element_stop66(subj, prose=False)
    # sonota possessive: modifier+org head before, any tail
    m = re.fullmatch(r"(.+?)その他の(.+)", re.sub(r"\([^()]*\)", "", core))
    if m:
        pels = _elements66(_skeleton66(m.group(1)))
        pk = [k for k, _ in pels]
        if len(pels) == 2 and pk[0] in _MOD66 \
                and pk[1] in ("end", "endvar"):
            return True
    m = re.fullmatch(r"(.+)の(?:その他)?(.{1,2})",
                     re.sub(r"\([^()]*\)", "", core))
    if m:
        psk, tail = _skeleton66(m.group(1)), m.group(2)
        if len(psk) <= 7 and tail not in _KNOWN64 \
                and tail not in _TAIL62 and not _seg62(tail) \
                and any(d in psk for d in _DALL64) \
                and (any(0 <= psk.find(d) < psk.find(e)
                         for d in _DALL64 if d in psk
                         for e in _END65 if e in psk)
                     or psk[-1:] in "項所部課室体"):
            return True
    sk = _skeleton66(core)
    if not sk or len(sk) > 24 \
            or sk.startswith(("個別開示項目", "公表市場価格")) \
            or sk.endswith(("基準表示科目", "基準計上科目")):
        return False
    els = _elements66(sk)
    kinds = [k for k, _ in els]
    if len(els) == 2:
        a, b = kinds
        if a in _MOD66 and b in _MOD66 and a != b and re.search(
                r"(?:残高|売上高|営業利益|経常利益|純利益|利益|"
                r"収益|金額|百万円|千円)$",
                re.sub(r"[^一-龥ァ-ヶーA-Za-z0-9]", "", core)):
            return True
        return any(kinds[i] in _MOD66
                   and kinds[1 - i] == "endvar"
                   and els[1 - i][1] not in _ENDVAR65
                   and len(els[1 - i][1]) == 3
                   for i in (0, 1))
    if len(els) < 3 or len(els) > 7:
        return False
    # modifier stacking (decl+decl / scope+scope compounds pass)
    if kinds[0] in _MOD66 and kinds[1] in _MOD66 and not (
            kinds[0] == kinds[1] and kinds[0] != "geo") and not (
            kinds[2] == "unknown"
            and els[2][1][:1] in "系名計書料前後者向先") and not re.match(
            re.escape(els[0][1])
            + r"(?:する|した|される|された|に|の|へ|を|が|は|も|と|で)"
            + re.escape(els[1][1]), core):
        return True
    # modifier + kata/code extra
    if kinds[0] in _MOD66 and kinds[1] == "kata" and not (
            _kata_ok_like66(els[1][1]) and (
                kinds[2] in _HEAD66 or len(els) > 3
                or kinds[2] == "unknown"
                and len(els[2][1]) == 1
                or kinds[2] == "decl1")):
        return True
    if kinds[0] in _MOD66 and kinds[1] == "code" \
            and kinds[2] != "known":
        return True
    if kinds[0] in ("scope", "geo") and kinds[1] == "unknown" \
            and kinds[2] in ("end", "endvar"):
        return True
    # unknown/decl1 + modifier + kata/org head
    if kinds[1] in _MOD66 and (
            kinds[2] in ("end", "endvar") and (
                len(els) == 3 or kinds[3] in _EXTRA66 + _MOD66)
            or kinds[2] == "kata" and len(els) == 3
            and len(els[0][1]) == 2 and len(els[2][1]) >= 4) and (
            kinds[0] == "unknown" and len(els[0][1]) >= 2
            or kinds[0] == "decl1"
            and els[0][1] not in _AFFIX60) and not re.match(
            re.escape(els[0][1]) + r"[なのでに]"
            + re.escape(els[1][1]), core):
        return True
    # kata/endvar + decl + extra/head (kata_ok compound passes)
    if kinds[1] == "decl" and kinds[0] == "endvar" \
            and (len(els[0][1]) >= 3 or els[0][1] == "グループ") \
            and kinds[2] in _EXTRA66 + _HEAD66:
        return True
    if kinds[1] == "decl" and kinds[0] == "kata" \
            and not _kata_ok_like66(els[0][1]) \
            and (kinds[2] in ("end", "endvar", "kata", "code")
                 or kinds[2] == "unknown" and len(els[2][1]) >= 2):
        return True
    # scope/geo second after unknown/kata/org head, head/extra third
    if kinds[1] in ("scope", "geo") \
            and kinds[0] in ("unknown", "kata", "end", "endvar") \
            and len(els[0][1]) >= 2 \
            and not (kinds[0] == "endvar" and len(els[0][1]) < 3) \
            and not (kinds[0] == "unknown" and len(els) > 3) \
            and kinds[2] in ("end", "endvar", "kata", "unknown",
                             "code") \
            and not (kinds[0] == "kata" and kinds[2] == "kata") \
            and not re.match(re.escape(els[0][1]) + r"[なのでに]"
                             + re.escape(els[1][1]), core):
        return True
    # dot-separated scope + known + org head (fix65 form)
    if len(els) == 3 and kinds[2] in ("end", "endvar") and \
            set(kinds[:2]) == {"scope", "known"} and re.search(
                r"(?:^|[・、/／:：;；|｜-])(?:"
                + "|".join(_SCOPE64) + r")[・、/／:：;；|｜-]|"
                r"[・、/／:：;；|｜-](?:"
                + "|".join(_SCOPE64) + r")", core):
        return True
    # decl + org head + extra
    if kinds[0] == "decl" and kinds[1] in ("end", "endvar") and (
            kinds[2] in _MOD66 or kinds[2] == "code"
            or kinds[2] == "kata" and not _kata_ok_like66(els[2][1])
            or kinds[2] == "unknown" and len(els[2][1]) >= 2
            or any(k in _MOD66 or k == "code"
                   or k == "unknown" and len(w) >= 2
                   or k == "kata" and not _kata_ok_like66(w)
                   for k, w in els[3:])):
        return True
    # decl anywhere + org head + extra/modifier
    for i, k in enumerate(kinds[:-2]):
        if k == "decl" and kinds[i + 1] in ("end", "endvar") and els[i][1] + els[i + 1][1] not in _KNOWN64 and (
                kinds[i + 2] in ("scope", "geo") or kinds[i + 2] == "code"
                or kinds[i + 2] == "unknown" and len(els) <= 5
                and len(els[i + 2][1]) >= 2
                or kinds[i + 2] == "kata"
                and not _kata_ok_like66(els[i + 2][1])):
            return True
    # org head preceded by unknown, modifier before the unknown
    for i, k in enumerate(kinds):
        if k == "endvar" and i >= 2 \
                and kinds[i - 1] == "unknown" \
                and len(els[i - 1][1]) >= 2 and any(
                    kk in _MOD66 for kk in kinds[:i - 1]):
            return True
    if len(els) == 4 and kinds[0] in ("known", "unknown") \
            and kinds[1] == "unknown" and kinds[2] in ("end", "endvar") \
            and kinds[3] == "unknown" and "における" in core:
        return True
    # org head followed by extra, modifier before it
    if len(els) <= 5:
        for i, k in enumerate(kinds[:-1]):
            if k in ("end", "endvar") and kinds[i + 1] in (
                    "unknown", "code", "kata") and not (
                    kinds[i + 1] == "unknown"
                    and (len(els[i + 1][1]) < 2
                         or els[i + 1][1] in _TAIL62)) and not (
                    kinds[i + 1] == "kata"
                    and _kata_ok_like66(els[i + 1][1])) and any(
                    kk in _MOD66 for kk in kinds[:i]) and not (
                    i >= 2 and kinds[i - 1] == "known"
                    and kinds[0] != "decl"):
                return True
    return False


# 説明できない要素の同居の一般形（位置と文法）: 骨格を強い宣言・
# 範囲・地理の修飾要素、終端・既知名詞、既知片仮名、未知要素へ
# 分け直し（確立した複合語を優先）、既知語彙の字で説明できない
# 漢字対を含む未知要素が修飾要素と同居する形、同種修飾語の積み
# 重ねに既知の尾が続く形、修飾要素と未知語幹の組織接尾形、既知
# 片仮名・地理片仮名の境界に余分な要素がある形、その他の所有
# 表現と組織核の所有格に余分な尾がある形は、要素数・接続語・
# 区切り・括弧・助詞・接頭単字・単位接尾の許可経路・散文述語・
# 長い前置や尾によらず止める。会社名形、動詞句を含む通常の
# 散文、区切りで並ぶ通常の事業名、確立した複合語は通す。
_STRONG67 = _DECL63 | _ACT63
_KNOWN67 = _KNOWN64 | {"貨幣"}
_CHAR67 = set(_AFFIX62) | set(_ORGSUF66) | _DCHAR60 | set(_AFFIX60)
for _pool67 in (_KNOWN67, _DALL64, _SCOPE64, _END65, _MOD60,
                _NOUN62, _TAIL62, _E60, _ORGEND62, _GEO65):
    for _w67 in _pool67:
        _CHAR67.update(_w67)
_KATA67 = {}
for _p67 in list(_KATA_OK) + list(_GEO65) + ["ユニクロ", "グループ"]:
    _KATA67.setdefault(_p67[0], []).append(_p67)
_MOD67 = ("decl", "scope", "geo")


def _elements67(sk):
    n = len(sk)
    best = [((10**9, 0, 0), None)] * (n + 1)
    best[n] = ((0, 0, 0), [])
    for i in range(n - 1, -1, -1):
        cand = []
        m = re.match(r"[ァ-ヶー]+", sk[i:])
        if m:
            w = m.group(0)
            for p in _KATA67.get(w[0], ()):
                if w.startswith(p):
                    cand.append((0, "geo" if p in _GEO65 else
                                 "endvar" if p == "グループ"
                                 else "kata", p))
            cand.append((1, "kataunk", w))
        m = re.match(r"[A-Za-z0-9]+", sk[i:])
        if m:
            cand.append((0, "code", m.group(0)))
        for el in (4, 3, 2):
            w = sk[i:i + el]
            if len(w) != el:
                continue
            if w in _GEO65:
                cand.append((0, "geo", w))
            elif w in _STRONG67:
                cand.append((0, "decl", w))
            elif w in _SCOPE64:
                cand.append((0, "scope", w))
            elif w in _END65:
                cand.append((0, "endvar" if w in _ENDVAR65
                             else "end", w))
            elif w in _KNOWN67:
                cand.append((0, "known", w))
        cand.sort(key=lambda c: -(len(c[2])
                                  if c[1] == "known" else 0))
        if i + 2 < n and sk[i + 2] in _ORGSUF66 \
                and sk[i + 1] not in _ORGSUF66 \
                and sk[i:i + 3] not in _KNOWN67 \
                and sk[i:i + 2] not in _DALL64 | _SCOPE64 | _GEO65:
            cand.append((1, "endvar", sk[i:i + 3]))
        if i + 1 < n and sk[i + 1] in _ORGSUF66 \
                and sk[i:i + 2] not in _KNOWN67 \
                and sk[i:i + 2] not in _DALL64 | _SCOPE64 | _GEO65:
            cand.append((1, "endvar", sk[i:i + 2]))
        if sk[i] in _DCHAR60:
            cand.append((1, "decl1", sk[i]))
        for el, cost in ((2, 2), (1, 2), (3, 3)):
            if i + el <= n:
                cand.append((cost, "unknown", sk[i:i + el]))
        for cost, kind, w in cand:
            j = i + len(w)
            if j <= n:
                val = (cost + best[j][0][0],
                       best[j][0][1] - (kind in _MOD67
                                         or kind in ("known",
                                                     "kata")),
                       best[j][0][2] + 1)
                if val < best[i][0]:
                    best[i] = (val, [(kind, w)] + best[j][1])
    return best[0][1]


def _unexpl_pair67(els):
    seq = [ch for _, w in els for ch in w]
    return any(c1 not in _CHAR67 and c2 not in _CHAR67
               and re.fullmatch(r"[一-龥]", c1)
               and re.fullmatch(r"[一-龥]", c2)
               for c1, c2 in zip(seq, seq[1:]))


def _kata_stop67(core, kinds):
    has_mod = any(k in _MOD67 for k in kinds)
    has_head = any(k in ("end", "endvar", "known") for k in kinds)
    for run in re.findall(r"[ァ-ヶー]+", core):
        if run in _KATA_OK or run == "ユニクロ" \
                or run in _GEO65:
            continue
        reach = {0}
        for i in range(len(run)):
            if i in reach:
                for p in _KATA67.get(run[i], ()):
                    if run.startswith(p, i):
                        reach.add(i + len(p))
        if len(run) in reach:
            continue
        if has_head and any(
                p in run and len(p) < len(run)
                for p in _GEO65
                if re.fullmatch(r"[ァ-ヶー]+", p)):
            return True
        if has_mod and has_head:
            return True
    return False


_HIRA67 = ("および", "ならびに", "または", "併せて", "あわせて",
           "とともに", "に加えて", "を通じて", "に当たり",
           "に際し", "を踏まえ", "に伴い", "に応じて", "に基づき",
           "に関して", "について", "に対して", "により",
           "によって", "をもって", "を用いて", "における",
           "に関する", "として", "その他の", "その他", "する",
           "した", "される", "された", "かつ", "の", "に", "へ",
           "を", "が", "は", "も", "と", "で")


def _prose_like67(core):
    h = "".join(re.findall(r"[ぁ-ん]+", core))
    for a in sorted(_HIRA67, key=len, reverse=True):
        h = h.replace(a, "")
    return bool(h)


def _extra_element_stop67(s, depth=0):
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    if not core or depth > 2:
        return False
    if core.endswith(("株式会社", "有限会社", "合同会社",
                      "有限公司")):
        return False
    if re.search(r"に対する|に係る|による|への|として指定|"
                 r"指定した", core):
        return False
    outer_els = _elements67(
        _skeleton66(re.sub(r"\([^()]*\)", "", core)))
    for inner in re.findall(r"\(([^()]*)\)", core):
        if inner and len(core) <= 24 \
                and _extra_element_stop67(inner, depth + 1):
            return True
        if inner and len(core) <= 20 and len(outer_els) <= 3 \
                and len(_elements67(_skeleton66(inner))) <= 4 \
                and any(k in _MOD67 + ("known",)
                        for k, _ in outer_els) \
                and _unexpl_pair67(
                    _elements67(_skeleton66(inner))):
            return True
    if re.search(r"です|ます|である|であります|ございます|"
                 r"おります|ください|とおり|通り|いたします|"
                 r"なります|あります|参照", core):
        subj = _subject64(core)
        if subj != core:
            if len(_elements67(_skeleton66(subj))) <= 6 \
                    and len(_skeleton66(subj)) <= 16 \
                    and not _prose_like67(subj) \
                    and "、" not in subj:
                return _extra_element_stop67(subj, depth + 1)
            return False
    sk = _skeleton66(core)
    if not sk or sk.startswith(("個別開示項目", "公表市場価格")) \
            or sk.endswith(("基準表示科目", "基準計上科目")):
        return False
    els = _elements67(sk)
    kinds = [k for k, _ in els]
    has_mod = any(k in _MOD67 for k in kinds)
    if has_mod and (len(els) >= 3 or kinds[0] in _MOD67) \
            and _unexpl_pair67(els):
        pair_idx = [i for i, (k, w) in enumerate(els)
                    if any(a not in _CHAR67 and b not in _CHAR67
                           for a, b in zip(w, w[1:]))]
        for i in range(len(els) - 1):
            if els[i][1][-1:] not in _CHAR67 \
                    and els[i + 1][1][:1] not in _CHAR67 \
                    and re.fullmatch(r"[一-龥]", els[i][1][-1:]) \
                    and re.fullmatch(r"[一-龥]",
                                     els[i + 1][1][:1]):
                pair_idx += [i, i + 1]
        mod_idx = [i for i, k in enumerate(kinds) if k in _MOD67]
        if len(els) > 7 and re.search(r"[ぁ-ん]", core):
            close = False
        elif "・" in core and len(els) > 5:
            close = False
        elif len(els) == 2 and core.endswith(els[1][1]):
            close = False
        elif kinds[-1] in _MOD67 and "の" in core \
                and pair_idx and max(pair_idx) < len(els) - 1:
            close = False
        elif pair_idx and max(pair_idx) == len(els) - 1 \
                and len(els) >= 2 and kinds[-2] in _MOD67 \
                and core.endswith("の" + els[-1][1]):
            close = False
        else:
            close = any(
                hi - lo <= 4 or all(
                    kinds[t] in ("known", "end", "endvar",
                                 "kata", "decl1")
                    for t in range(lo + 1, hi))
                for i in pair_idx for j in mod_idx
                for lo, hi in [(min(i, j), max(i, j))])
        if close and (len(els) <= 5 or not _prose_like67(core)):
            return True
    if len(els) >= 3 and kinds[0] == kinds[1] \
            and kinds[0] in _MOD67 \
            and kinds[2] in ("known", "kata") \
            and els[0][1] + els[1][1] in core \
            and not _prose_like67(core) and "の" not in core \
            and (len(els) <= 5 or all(
                k in ("known", "end", "kata") for k in kinds[2:])):
        return True
    if has_mod and len(els) <= 7 and any(
            k == "endvar" and len(w) == 2
            and w[0] not in _CHAR67 for k, w in els):
        return True
    if _kata_stop67(core, kinds) and "・" not in core \
            and (len(els) <= 7 or not _prose_like67(core)):
        return True
    m = re.fullmatch(r"(.+?)その他の(.+)",
                     re.sub(r"\([^()]*\)", "", core))
    if m:
        pre, tail = m.group(1), m.group(2)
        yels = _elements67(_skeleton66(tail))
        pels = _elements67(_skeleton66(pre))
        if _unexpl_pair67(yels) and len(els) <= 7 \
                and not re.search(r"[ぁ-ん]", pre):
            return True
        if pels and not re.search(r"[ぁ-ん]", pre + tail) \
                and "、" not in pre + tail:
            if len(yels) >= 2 and all(
                    k in ("known", "end", "endvar")
                    for k, _ in yels) and len(els) <= 6:
                return True
            if len(yels) == 1 and yels[0][0] == "known" \
                    and len(pels) >= 2 and any(
                        k in _MOD67 for k, _ in pels):
                return True
    m = re.fullmatch(r"(.+)の(.+)",
                     re.sub(r"\([^()]*\)", "", core))
    if m and not _prose_like67(core.replace("の", "")):
        pels = _elements67(_skeleton66(m.group(1)))
        yels = _elements67(_skeleton66(m.group(2)))
        pk = [k for k, _ in pels]
        if len(yels) == 1 and yels[0][0] == "known" and pk \
                and pk[-1] == "end" and pels[-1][1] in (
                    "営業所", "事業", "部門", "会社", "店舗",
                    "工場", "支店", "本社", "本部", "事業部",
                    "営業部") and any(k in _MOD67 for k in pk) \
                and len(pels) <= 3:
            return True
    return False



# 説明できない要素の同居の一般形（位置と文法）: 文書・列挙の
# 頭（内訳・明細・一覧・状況・構成）に要素が2つ以上前置する形、
# 同種の修飾要素（宣言・範囲・地理）の積み重ねに頭が続く形、
# 説明できない漢字対を含む未知要素が既知要素と同居する短い
# ラベル形・長い要素列、片仮名の境界の残り字、その他・所有格
# の尾、括弧内の修飾要素、散文の主語、免除表現の前部は、要素
# の位置・接続語・区切り・括弧・助詞・述語の言い換えによらず
# 止める。所有格の通常形（制度資産の内訳等）、動詞句を含む
# 通常の散文、確立した複合語は通す
_TAIL68 = {"内訳", "明細", "一覧", "状況", "構成"}
_HIRA68 = tuple(sorted(_HIRA67 + (
    "から", "まで", "より", "など", "くらい", "ほど", "へと",
    "にて", "し", "その"), key=len, reverse=True))

def _prose_like68(core):
    h = "".join(re.findall(r"[ぁ-ん]+", core))
    for a in _HIRA68:
        h = h.replace(a, "")
    return bool(h)

def _pair_idx68(els):
    # unexplained kanji pair inside an unknown element, or across
    # an unknown element boundary
    out = []
    for i, (k, w) in enumerate(els):
        if k == "unknown" and any(
                a not in _CHAR67 and b not in _CHAR67
                for a, b in zip(w, w[1:])):
            out.append(i)
    for i in range(len(els) - 1):
        if "unknown" not in (els[i][0], els[i + 1][0]):
            continue
        a, b = els[i][1][-1:], els[i + 1][1][:1]
        if a not in _CHAR67 and b not in _CHAR67 \
                and re.fullmatch(r"[一-龥]", a) \
                and re.fullmatch(r"[一-龥]", b):
            out += [i, i + 1]
    return sorted(set(out))

def _els68(s):
    return _elements67(_skeleton66(s))

def _tail_rule68(core, els):
    kinds = [k for k, _ in els]
    pidx = _pair_idx68(els)
    for i, (k, w) in enumerate(els):
        if w in _TAIL68 and i >= 2 and not re.search(r"の" + w, core):
            if len(els) <= 5 and not re.search(r"[へをがはもで]", core) \
                    and (i == len(els) - 1
                         or els[i + 1][0] in ("unknown", "kata", "code")):
                return True
            if pidx and any(kk in _MOD67 for kk in kinds) and \
                    sum(1 for _, x in els if x in _TAIL68) >= 2:
                return True
    return False

def _stacking68(core, els):
    kinds = [k for k, _ in els]
    if "および" in core or "ならびに" in core or len(els) > 5:
        return False
    for i in range(len(els) - 3):
        if kinds[i] == kinds[i + 1] == kinds[i + 2] \
                and kinds[i] in _MOD67:
            return True
    for i in range(len(els) - 2):
        if kinds[i] == kinds[i + 1] and kinds[i] in _MOD67:
            after = els[i + 2]
            if after[1] in _TAIL68 or after[0] in ("end", "endvar"):
                if i == 0 or kinds[i - 1] in ("known", "end", "kata", "endvar"):
                    return True
    return False

def _pair_rule68(core, els):
    kinds = [k for k, _ in els]
    pidx = _pair_idx68(els)
    if not pidx:
        return False
    label_like = not _prose_like68(core)
    # short label: pair element with a document head / kata / known
    if len(els) == 3 and label_like:
        others = [els[i] for i in range(3) if i not in pidx]
        if any(w in _TAIL68 for k, w in others) and pidx[-1] >= 1:
            return True
        if pidx[-1] == 2 and "の" not in core and \
                any(k == "kata" for k, w in others):
            return True
    # label-like chain: modifiers + known-class elements + pair at end
    if len(els) >= 4 and label_like and pidx[-1] == len(els) - 1 \
            and sum(1 for k in kinds if k in _MOD67) >= 1 \
            and all(k in _MOD67 + ("known", "end", "endvar", "kata")
                    or i in pidx for i, k in enumerate(kinds)) \
            and (sum(1 for _, w in els if w in _TAIL68) >= 2
                 or sum(1 for k in kinds if k in _MOD67) >= 2
                 or "kata" in kinds):
        return True
    # established-compound suffix with extra pair/modifier before it
    sk = "".join(w for _, w in els)
    if sk.endswith(("基準表示科目", "基準計上科目")) and len(els) >= 4:
        return True
    return False

def _subj_stop68(subj):
    els = _els68(subj)
    kinds = [k for k, _ in els]
    if len(els) < 4:
        return False
    pidx = _pair_idx68(els)
    if not pidx or pidx[-1] != len(els) - 1:
        return False
    if any(k == "unknown" for k in kinds[:-1]) and \
            not all(k in _MOD67 + ("known", "end", "kata") or
                    (k == "unknown" and i == len(els) - 2)
                    for i, k in enumerate(kinds[:-1])):
        return False
    if sum(1 for _, w in els if w in _TAIL68) >= 2:
        return True
    if any(kinds[i] == kinds[i + 1] and kinds[i] in _MOD67
           for i in range(len(kinds) - 1)):
        return True
    if sum(1 for k in kinds if k in _MOD67) >= 2 and \
            any(w in _TAIL68 for _, w in els):
        return True
    return False

def _extra_element_stop68(s, depth=0):
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    if not core or depth > 3:
        return False
    if core.endswith(("株式会社", "有限会社", "合同会社", "有限公司")):
        return False
    m = re.match(r"(.+?)(?:に対する|に係る|による|への|として指定|指定した)(.*)$", core)
    if m and len(_els68(m.group(1))) <= 6 \
            and not _prose_like68(m.group(1)) \
            and _extra_element_stop68(m.group(1), depth + 1):
        return True
    if re.search(r"です|ます|である|であります|ございます|おります|"
                 r"ください|とおり|通り|いたします|なります|あります|参照", core):
        subj = _subject64(core)
        if subj == core:
            subj = re.sub(r"(?:であります|でございます|となります|"
                          r"になります|である|です|ます)$", "", core)
        if subj != core and _subj_stop68(subj):
            return True
        if subj != core:
            # still allow other rules on the whole core below
            pass
    # bracket contents count as part of the label when the inner
    # part carries a modifier and the combined form is abnormal
    inners = re.findall(r"[(\[（［｛{「『〈《〔【]([^()（）\[\]［］{}｛｝「」『』〈〉《》〔〕【】]*)[)\]）］｝}」』〉》〕】]", core)
    if inners:
        combined = re.sub(r"[()（）\[\]［］{}｛｝「」『』〈〉《》〔〕【】]", "", core)
        cels = _els68(combined)
        for inner in inners:
            iels = _els68(inner)
            if any(k in _MOD67 for k, _ in iels) and len(cels) >= 3 and \
                    (_tail_rule68(combined, cels) or _pair_rule68(combined, cels)
                     or _stacking68(combined, cels)):
                return True
    sk = _skeleton66(core)
    if not sk or sk in ("個別開示項目", "公表市場価格"):
        return False
    els = _elements67(sk)
    kinds = [k for k, _ in els]
    label_like = not _prose_like68(core)
    if label_like and _tail_rule68(core, els):
        return True
    if label_like and _stacking68(core, els):
        return True
    if _pair_rule68(core, els):
        return True
    if len(els) == 2 and kinds[0] in ("decl", "scope") and _pair_idx68(els) \
            and re.search(r"[・、/／:；|＝〜\- ]", core):
        return True
    if "その他" in core and "その他の" not in core \
            and len(els) <= 3 and _pair_idx68(els) and \
            any(w in _TAIL68 or k == "kata" for k, w in els):
        return True
    # kata remainder with modifier + head, dot separators included
    has_head = any(k in ("end", "endvar", "known") for k in kinds)
    has_mod = any(k in _MOD67 for k in kinds)
    if has_head and has_mod and label_like and len(els) <= 5:
        for run in re.findall(r"[ァ-ヶー]+", core):
            if run in _KATA_OK or run == "ユニクロ" or run in _GEO65:
                continue
            reach = {0}
            for i in range(len(run)):
                if i in reach:
                    for p in _KATA67.get(run[i], ()):
                        if run.startswith(p, i):
                            reach.add(i + len(p))
            if len(run) in reach:
                continue
            if any(p in run and len(p) < len(run)
                   for p in _KATA_OK | _GEO65):
                return True
    m = re.fullmatch(r"(.+?)(?:その他の|その他)(.+)",
                     re.sub(r"\([^()]*\)", "", core))
    if m:
        pre, tail = m.group(1), m.group(2)
        pels = _els68(pre)
        pk = [k for k, _ in pels]
        if (label_like or re.fullmatch(r"[ぁ-ん]+", tail)) \
                and "と" not in pre \
                and len(els) <= 7 and 2 <= len(pels) <= 5 \
                and pk[0] in _MOD67 \
                and pk[1] in ("end", "known", "kata", "endvar") + _MOD67:
            return True
    if "その他その他" in core:
        return True
    m = re.fullmatch(r"(.+)の(.+)", re.sub(r"\([^()]*\)", "", core))
    if m and label_like and "する" not in m.group(1):
        pre, tail = m.group(1), m.group(2)
        pels = _els68(pre)
        pk = [k for k, _ in pels]
        tels = _els68(tail)
        if len(pels) <= 5 and "、" not in core \
                and len(pels) >= 2 and pk[0] in _MOD67 and pk[-1] == "end":
            return True
        if len(pels) >= 3 and pk[0] == pk[1] and pk[0] in _MOD67 \
                and pels[-1][1] in _TAIL68 and len(tels) >= 2 \
                and all(k == "known" for k, _ in tels):
            return True
        if len(pels) >= 2 and pk[0] in _MOD67 and \
                any(w in _TAIL68 for _, w in pels) and \
                len(tels) == 1 and tels[0][0] in _MOD67 + ("kata",):
            return True
        if _pair_idx68(pels) and any(k in _MOD67 for k in pk) and \
                len(tels) == 1 and tels[0][0] in _MOD67:
            return True
    return False


# 次元修飾語の積み重ねと文書の頭への前置の一般形: 同種修飾
# 要素（宣言・範囲・地理）の積み重ね、文書の頭（内訳・明細・
# 一覧・状況・構成）に要素が2つ以上前置する形、説明できない
# 漢字対を含む未知要素が片仮名・文書の頭と同居する形、片仮名
# の残り字、その他・所有格の尾、括弧を外した結合形と括弧内、
# 期間・範囲・活動・状態を表す次元修飾語が2つ積み重なり頭が
# 続く形は止める。所有格の通常形、頭の後に述語が続く見出し、
# 及びで並ぶ地理名、確立した複合語は通す
_OBJECT69=set("当初 提供 制限 可能 親会社 子会社 関連 対象 会社 事業 地域 部門 店舗 工場 本社 価格 数量 金額 売上 収益 利益 費用 資産 負債 資本 株式 債券 預金 現金 商品 製品 原材料 仕掛 完成 半導体 自動車 電子 機械 化学 食品 医薬 建設 不動産 運輸 通信 情報 技術 倉庫 税金 保険 生命 損益 減価 適用".split())
_EXTRA69=set("営業 調整 卸売 小売 継続 見通し 見通 前期 通期 四半期 中間 期初 累計 単独 合算 消去 直営 加盟 生産 廃止 推定 確定 未定 予定 通常 特殊 臨時 一般 特定 指定 運営 総務 人事 広報 法務 企画 顧客 対応 相談 連絡 代理 支配 共同 持分 帰属 実現 未実現 分析 認識 影響 集合 品目 上期 下期 前年 当年 翌期 来期 今期 昨期 年度 月次 年次 日次 週次 半期".split())
_DIM69=(((_MOD60|_DALL60)-_TAIL62-_E60-_OBJECT69)|_EXTRA69)-_SCOPE64-_STRONG67
_DIMWORDS69=sorted([w for w in _DIM69 if len(w)>=2],key=len,reverse=True)
def _dim_at69(core,pos):
    for w in _DIMWORDS69:
        if core.startswith(w,pos): return w
    m=re.match(r"(?:前|当|通|翌|来|今|昨|上|下|四半|半|月|年|日|週|中|累)(?:期|年|度|次|間|初|末|首|中|計)",core[pos:])
    return m.group(0) if m and m.group(0) not in _OBJECT69 else None

def _extra_element_stop69(s,depth=0):
    core=unicodedata.normalize("NFKC",s or "").strip().rstrip("。")
    if not core or len(core)>30 or depth>2: return False
    if core.endswith(("株式会社","有限会社","合同会社","有限公司")): return False
    if core in ("個別開示項目","公表市場価格"): return False
    if re.search(r"[()（）\[\]［］{}｛｝「」『』〈〉《》〔〕]",core):
        inners=re.findall(r"[(（\[［｛{「『〈《〔【]([^()（）\[\]［］{}｛｝「」『』〈〉《》〔〕]*)[)）\]］｝}」』〉》〕】]",core)
        if not all(re.fullmatch(r"(注\d*|\d+|単位[:：].+|.+円相当|.+円)",i or "") for i in inners):
            combined=re.sub(r"[()（）\[\]［］{}｛｝「」『』〈〉《》〔〕]","",core)
            r=_extra_element_stop69(combined,depth+1)
            if r: return True
            for inner in inners:
                r=_extra_element_stop69(inner,depth+1)
                if r: return True
                ie=_els68(inner.replace("一覧","明細"))
                if _pair_idx68(ie) and len(inner)<=8 and "、" not in inner and (any(w in _TAIL68 for _,w in ie) or any(kk in _MOD67 for kk,_ in ie) or "その他" in inner or "の" in inner or (len(inner)>=4 and all(ch not in _CHAR67 for ch in inner))):
                    return True
    e=_els68(core.replace("一覧","明細")); k=[x for x,_ in e]; pidx=_pair_idx68(e)
    for i in range(len(e)-1):
        if k[i]==k[i+1] and k[i] in _MOD67 and e[i][1]!=e[i+1][1]:
            if e[i][1]+e[i+1][1] not in core: continue
            prev=e[i-1] if i else None
            after=e[i+2] if i+2<len(e) else None
            if prev is not None and prev[1] not in _TAIL68: continue
            if after is not None and after[0] in ("known","unknown","code","kata")+_MOD67 and (e[i+1][1]+after[1] in core or (after[1]=="明細" and core.endswith("一覧"))):
                return True
            if after is None and prev is not None: return True
            if after is None and re.search(r"(残高|収益|金額|売上高|営業利益|経常利益|純利益)$",core) and not core.endswith(e[i+1][1]):
                return True
            if after is None and _prose_like68(core) and re.search(r"[ぁ-ん]+$",core):
                return True
    for i in range(len(e)-2):
        if k[i]==k[i+1]==k[i+2] and k[i] in _MOD67 and len({e[i][1],e[i+1][1],e[i+2][1]})>=2:
            if k[i] in ("geo","scope") and re.search(r"及び|・|、",core): continue
            return True
    for i,(kk,w) in enumerate(e):
        if w in _TAIL68 and i>=2:
            if (("の"+w) in core or "の一覧" in core) and i==len(e)-1 and not pidx: continue
            if re.search(re.escape(w)+r"[」』）)]?(項目|要素)?(は|が|に|に関する|について)[、,]?(以下|上記|下記|次の|とおり|通り|記載|であります|です|ます)",core): continue
            if not pidx and re.search(re.escape(w)+r"(項目|要素)?(は|が|に|に関する|について).*(以下|上記|下記|次の|とおり|通り|記載|です|ます|であります)",core): continue
            if re.search(re.escape(w)+r"(は|が|及び|および).*(以下|上記|下記|次の|とおり|通り|です|ます|であります)",core) and ("の"+w) in core: continue
            if w=="構成" and i+1<len(e) and e[i+1][1]=="要素": continue
            if ("を"+w+"する") in core or ("への該当"+w) in core: continue
            return True
    if pidx and len(e) in (2,3) and k[0] in ("kata","endvar") and 1 in pidx and len(e[1][1])==2 and (len(e)==2 or k[2] in ("known","end")) and not _prose_like68(core):
        return True
    if pidx and e and e[0][1] in _TAIL68 and len(e)<=5 and all(kk in ("known","decl","decl1","unknown") for kk in k):
        return True
    if len(e)==3 and e[1][1] in _TAIL68 and e[2][0]=="unknown" and len(e[2][1])==3 and e[2][1][0] not in _CHAR67 and e[2][1][2] not in _CHAR67 and k[0] in ("known","end","endvar","kata")+_MOD67:
        return True
    runs=re.findall(r"[ァ-ヶー]+",core)
    if any(kk in _MOD67 for kk in k) and any(len(r)<=2 and r not in _KATA_OK and r not in _GEO65 for r in runs) and any(r in _KATA_OK or r in _GEO65 or r in ("ユニクロ","グループ") for r in runs):
        return True
    m=re.fullmatch(r"(.+?)(?:その他の|その他)(.+)",re.sub(r"\([^()]*\)","",core))
    if m:
        pre,tail=m.group(1),m.group(2)
        if re.fullmatch(r"[ぁ-ん]+",tail): return True
        if pidx and len(core)<=16 and not _prose_like68(core): return True
        if pidx and len(core)<=24 and len(_els68(pre))>=3 and "の" not in pre and "、" not in core: return True
        if len(_els68(pre))>=3 and "の" not in pre and "、" not in core and not _prose_like68(core) and len(_els68(tail.replace("一覧","明細")))<=1:
            return True
    m=re.fullmatch(r"(.+)の(.+)",re.sub(r"\([^()]*\)","",core))
    if m:
        pre,tail=m.group(1),m.group(2)
        pe=_els68(pre); pk=[x for x,_ in pe]; te=_els68(tail.replace("一覧","明細"))
        if "する" in pre and 2<=len(pe)<=3 and pk[0] in _MOD67 and pk[-1]=="end" and len(te)==1 and te[0][0] in _MOD67+("kata",):
            return True
        if len(pe)>=4 and sum(1 for _,w in pe if w in _TAIL68)>=2 and (pidx or (te and te[0][1] in _TAIL68)):
            return True
    pos=0
    while True:
        m=re.match(r"(内訳|明細|一覧|状況|構成|内容)",core[pos:])
        if not m: break
        pos+=len(m.group(0))
    w1=_dim_at69(core,pos)
    if w1:
        p2=pos+len(w1)
        conj=re.match(r"(および|ならびに|または|かつ)",core[p2:])
        if conj: p2+=len(conj.group(0))
        w2=_dim_at69(core,p2)
        if w2 and not (w1=="年度" and w2 in ("期首","期末","期初","期中")) and w1+w2 not in _NOUN62|_TAIL62|_KNOWN67:
            rest=core[p2+len(w2):]
            if rest=="" and pos>0: return True
            if re.fullmatch(r"(合計|資産|利益|価格|残高|収益|金額|内訳|明細|一覧|状況|構成)",rest): return True
            if re.fullmatch(r"[へをがはもでにの](内訳|明細|一覧|状況|構成)",rest): return True
            if rest=="見通し": return True
            if len(rest)==2 and all(ch not in _CHAR67 for ch in rest): return True
    return False


# 要素の積み重ねと説明できない漢字対の残りの一般形: 長い散文は
# 通し、説明できない漢字対が片仮名・文書の頭に隣接する形、短い
# ラベルの末尾、長い非散文の要素列、同種修飾要素の積み重ね、
# 文書の頭（内訳・明細・一覧・状況・構成・内容）への2要素以上
# の前置、その他・所有格でするを含む前部、次元修飾語の積み重
# なりに頭や説明できない尾が続く形、対象名詞と次元修飾語に
# 合計・事業が続く形、片仮名の残り字、括弧を外した結合形と
# 括弧内、確立した複合語にの・その他が続く形は止める。及びで
# 並ぶ地理名、所有格の通常形、同一語の通常形は通す
_DIM70 = set("予算 実績 見通し 見通 前期 当期 通期 四半期 中間 期末 期初 累計 単独 合算 調整 消去 全社 直営 加盟 卸売 小売 製造 物流 研究 開発 管理 営業 生産 購買 輸出 輸入 新規 既存 継続 廃止 譲渡 合併 分割 設立 解散 清算 増資 減資 借入 返済 投資 融資 保証 担保 引当 償却 評価 換算 表示 計上 算定 推定 確定 未定 予定 計画 目標 基準 標準 通常 特殊 臨時 経常 特別 一般 特定 指定 重要 主要 上期 下期 前年 当年 翌期 来期 今期 昨期 年度 月次 年次 日次 週次 半期 前年度 当年度 上半期 下半期 当四半期 前四半期 当月次 前年次 当期初 前期末".split())
_DIMWORDS70 = sorted(_DIM70, key=len, reverse=True)
_OBJ70 = sorted(set("売上 収益 利益 費用 資産 負債 資本 株式 預金 現金 商品 製品 価格 金額 事業 会社 部門 地域 店舗 工場".split()), key=len, reverse=True)
_TAIL70 = _TAIL68 | {"内容"}
_SEP70 = r"(?:の|・|、|と|や|及び|および|ならびに|または|かつ|[ぁ-ん]{1,3}|[一-龥])?"
_HEAD70 = r"(合計|総額|残高|事業|部門|会社|営業所|費用|内訳|明細|一覧|状況|構成|内容|資産|利益|価格|収益|金額)"


def _dim_at70(core, pos):
    for w in _DIMWORDS70:
        if core.startswith(w, pos):
            return w
    return None


def _unexpl_run70(els):
    out, run = [], []

    def flush(run):
        if run and sum(1 for i in run for ch in els[i][1]
                       if ch not in _CHAR67
                       and re.fullmatch(r"[一-龥]", ch)) >= 2:
            out.extend(run)

    for i, (k, w) in enumerate(els):
        if k == "unknown":
            run.append(i)
        else:
            flush(run)
            run = []
    flush(run)
    return out


def _extra_element_stop70(s, depth=0):
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    if not core or depth > 3:
        return False
    if core in ("個別開示項目", "公表市場価格"):
        return False
    if re.search(r"[()（）\[\]［］{}｛｝「」『』〈〉《》〔〕\u3010\u3011]", core):
        inners = re.findall(
            r"[(（\[［｛{「『〈《〔\u3010]([^()（）\[\]［］{}｛｝「」『』〈〉《》〔〕\u3010\u3011]*)[)）\]］｝}」』〉》〕\u3011]",
            core)

        def is_unit(i):
            return bool(re.fullmatch(
                r"(注\d*|\d+|単位[:：].+|.+円相当|.+円|百万円|千円|万円|円|%|％|収益|損失|△損失)",
                i or ""))

        bad = [i for i in inners if not is_unit(i)]
        if bad and len(core) <= 24:
            combined = re.sub(
                r"[()（）\[\]［］{}｛｝「」『』〈〉《》〔〕\u3010\u3011]", "", core)
            if _extra_element_stop70(combined, depth + 1):
                return True
            for inner in bad:
                if _extra_element_stop70(inner, depth + 1):
                    return True
                ie = _els68(inner.replace("、", "").replace("一覧", "明細"))
                if _unexpl_run70(ie) and any(w in _TAIL70 for _, w in ie):
                    return True
        core = re.sub(
            r"[(（\[［｛{「『〈《〔\u3010][^()（）\[\]［］{}｛｝「」『』〈〉《》〔〕\u3010\u3011]*[)）\]］｝}」』〉》〕\u3011]",
            "", core)
        if not core:
            return False
    for comp in ("個別開示項目", "公表市場価格"):
        if core.startswith(comp) and core[len(comp):] in ("の", "その他"):
            return True
    if len(core) > 24 and _prose_like68(core):
        return False
    e = _els68(core.replace("一覧", "明細"))
    k = [x for x, _ in e]
    pidx = _unexpl_run70(e)
    if pidx and not _prose_like68(core) and len(e) >= 9 and all(
            kk in _MOD67 + ("known", "end", "endvar", "kata")
            or ii in pidx for ii, kk in enumerate(k)):
        return True
    if pidx and len(e) <= 6 and len(core) <= 24:
        i, j = pidx[0], pidx[-1]
        left = e[i - 1] if i else None
        right = e[j + 1] if j + 1 < len(e) else None
        runlen = sum(len(e[t][1]) for t in pidx)
        if left and (left[0] == "kata" or left[1] in _TAIL70
                     or left[1] == "グループ") and runlen <= 4 \
                and "及び" not in core and "および" not in core:
            return True
        if right and right[1] in _TAIL70 and runlen <= 4 \
                and (e[j][1] + "の" + right[1]) not in core \
                and "の" not in core[:core.find(e[i][1])
                                      if e[i][1] in core else len(core)]:
            return True
        if j == len(e) - 1 and 3 <= len(e) <= 4 and left \
                and (runlen <= 2 or core.endswith(
                    ("有限公司", "株式会社", "有限会社", "合同会社"))) \
                and (left[1] in _TAIL70 or left[1] in ("合計", "総額")
                     or any(w in _DIM70 for _, w in e[:i])
                     or any(kk in _MOD67 for kk in k[:i])
                     or (len(e) == 3
                         and k[0] in ("known", "endvar", "code")
                         and k[1] in ("known", "endvar", "code"))) \
                and not _prose_like68(core):
            return True
        if right and right[0] == "end" and len(e) >= 4 \
                and (any(w in _DIM70 for _, w in e[:i])
                     or re.search(
                         r"に対する|に関する|を用いて|に係る|による|を踏まえ|に伴|に応じ|に基づ|に際し|に当たり|を示す|を表す|と定める",
                         core)):
            return True
    if len(core) <= 24 and len(e) >= 3 \
            and any(kk == "kataunk" for kk in k) \
            and any(kk in _MOD67 for kk in k) \
            and (any(kk == "kata" for kk in k)
                 or any(w.startswith("グループ")
                        for kk, w in e if kk == "kataunk")) \
            and k[-1] in ("end", "known"):
        return True
    for i in range(len(e) - 1 if len(core) <= 24
                   or not re.search(r"[ぁ-ん]", core) else 0):
        j = i + 1
        if k[i] in _MOD67 and k[j] == "unknown" \
                and len(e[j][1]) == 1 and j + 1 < len(e) \
                and k[j + 1] == k[i]:
            if (j + 2 < len(e)
                    and k[j + 2] in ("known", "end", "endvar")) \
                    or re.search(r"(残高|合計|売上高|営業利益|収益|金額)$",
                                 core):
                return True
            continue
        if k[i] == k[j] and k[i] in _MOD67:
            w1, w2 = e[i][1], e[j][1]
            m = re.search(
                re.escape(w1)
                + r"(の|・|、|と|や|及び|および|ならびに|または|かつ|における|において)"
                + re.escape(w2), core)
            sep = m.group(1) if m else None
            after = e[j + 1] if j + 1 < len(e) else None
            if sep in ("における", "において"):
                continue
            if sep in ("及び", "および", "ならびに"):
                if w1 != w2 and ((after and after[0] == "known")
                                 or re.search(r"(残高|合計)$", core)):
                    return True
                continue
            if i >= 1 and k[i - 1] != "decl1" and w1 + w2 in core \
                    and ((after and j + 1 == len(e) - 1
                          and after[0] in ("known", "end",
                                           "endvar", "kata"))
                         or re.search(
                             r"(残高|合計|売上高|営業利益|収益|金額)$", core)
                         or (not after and w1 in _DECL63
                             and w2 in _DECL63 and len(e) >= 4)):
                return True
            if sep and ((after
                         and after[1] in _TAIL70 | {"合計", "残高"})
                        or re.search(r"(残高|合計)$", core)):
                return True
            if after and after[0] == "known" \
                    and after[1] in _TAIL70 | {"合計"}:
                return True
            if w1 == w2 and (w1 + w2 in core or sep) and (i >= 1 or after):
                return True
    if len(core) <= 24:
        for i, (kk, w) in enumerate(e):
            if w in _TAIL70 and i >= 2:
                if "および" in core or "及び" in core:
                    continue
                wpos = core.find(w)
                if wpos > 0 and "の" in core[:wpos]:
                    continue
                if any(kk == "unknown" for kk in k[:i]) and not (
                        i >= 2 and k[0] == k[1] and k[0] in _MOD67):
                    continue
                if w == "内容":
                    if "な" in core[:wpos]:
                        continue
                    pre2 = i == 2 and (
                        (k[0] in _MOD67 and k[1] in ("kata", "end"))
                        or (e[0][1] in _TAIL70 and e[1][1] in _TAIL70))
                    if not (any(x in _DIM70 for _, x in e[:i])
                            or (i >= 2 and k[i - 2] == k[i - 1]
                                and k[i - 1] in _MOD67)
                            or pidx or pre2):
                        continue
                poss = ("の" + w) in core \
                    or (w == "明細" and "の一覧" in core)
                if poss and not pidx:
                    if i == len(e) - 1:
                        continue
                    if re.search(re.escape(w)
                                 + r"(は|が|に|に関する|について)", core) \
                            or (w == "明細"
                                and re.search(r"一覧(は|が|に)", core)):
                        continue
                return True
    m = re.fullmatch(r"(.+?)(?:その他の|その他)(.+)", core)
    if m and ("する" in m.group(1) or "している" in m.group(1)) \
            and len(_els68(m.group(1).replace("一覧", "明細"))) == 2 \
            and len(_els68(m.group(2).replace("一覧", "明細"))) == 1:
        return True
    m = re.fullmatch(r"(.+)の(.+)", core)
    if m and re.search(r"する|している", m.group(1)) \
            and "に関する" not in m.group(1) and len(core) <= 18:
        pe = _els68(m.group(1).replace("一覧", "明細"))
        if 2 <= len(pe) <= 3 \
                and all(kk != "unknown" for kk, _ in pe) \
                and (pe[-1][0] == "end" or pe[-1][1] == "合計") \
                and len(_els68(m.group(2).replace("一覧", "明細"))) == 1:
            return True
    if len(core) <= 12 and len(e) >= 2 \
            and all(kk in ("known", "end") for kk in k) \
            and re.fullmatch(r"[^ぁ-ん]+[ぁ-ん]{2}", core) \
            and core[-2:] not in ("への", "には", "では", "とは", "から",
                                  "まで", "より", "ので", "のに", "へは"):
        return True
    if len(core) <= 16 and re.search(r"状況[ぁ-ん]{2}$", core) \
            and core[-2:] not in ("への", "には", "では", "とは", "から",
                                  "まで", "より", "ので", "のに", "へは",
                                  "である", "します"):
        return True
    for pos in range(len(core)):
        w1 = _dim_at70(core, pos)
        if not w1:
            continue
        p2 = pos + len(w1)
        msep = re.match(_SEP70, core[p2:])
        cand = [p2] + ([p2 + len(msep.group(0))]
                       if msep and msep.group(0) else [])
        cand = [c for c in cand if c == p2 or not (
            len(core[p2:c]) == 1 and core[p2] in _CHAR67
            and core[p2] not in "非未不")]
        p3 = next((c for c in cand if _dim_at70(core, c)
                   or any(core.startswith(o, c) for o in _OBJ70)),
                  cand[-1])
        w2 = _dim_at70(core, p3)
        if w2 and not (w1 == "年度"
                       and w2 in ("期首", "期末", "期初", "期中")):
            rest = core[p3 + len(w2):]
            if re.match(r"(?:の|・|、|[ぁ-ん]{1,3})?" + _HEAD70, rest) \
                    and not (core[p2:p3] == "の" and "の" in rest):
                return True
            if pos == 0 and rest and len(rest) >= 2 \
                    and len(core) <= 18 \
                    and re.fullmatch(r"[一-龥ぁ-んA-Za-z0-9・、]+", rest) \
                    and not re.match(r"(費|額|金|率|高|益|損)", rest):
                re_els = _els68(rest.replace("一覧", "明細"))
                if _unexpl_run70(re_els) \
                        or re.fullmatch(r"[ぁ-ん]{2,}|[A-Za-z0-9]{2,}",
                                        rest) \
                        or (len(rest) == 2
                            and any(ch not in _CHAR67 for ch in rest)
                            and rest not in _KNOWN67):
                    return True
            if not rest and pos > 0 \
                    and core[:pos].endswith(tuple(_TAIL70)):
                return True
        for o in _OBJ70:
            if pos == 0 and core.startswith(o, p3):
                if re.match(r"(合計|事業)", core[p3 + len(o):]):
                    return True
                break
    for o in _OBJ70:
        if core.startswith(o, 0):
            p2 = len(o)
            msep = re.match(_SEP70, core[p2:])
            cand = [p2] + ([p2 + len(msep.group(0))]
                           if msep and msep.group(0) else [])
            p3 = next((c for c in cand if _dim_at70(core, c)), cand[-1])
            w = _dim_at70(core, p3)
            if w and re.match(r"(合計|事業)", core[p3 + len(w):]):
                return True
            break
    return False


# 異種修飾の積み重ねと新語彙の残りの一般形: 語彙（申告系・
# 範囲・地理・次元・指標名詞・片仮名）を拡張して要素列へ分け、
# 全体を占める積み重ね（異種修飾の混在・三重以上・対象名詞と
# 次元の交互・新区切り・な前置・散文述語の主語・前置詞句）、
# 説明できない1字・2字漢字が既知要素と同居する短い形と長い
# 散文への埋め込み、動詞形の所有格、括弧内と結合形を止める。
# 及びで並ぶ地理名、所有格の通常形、確立した複合語（研究開発
# 部門等）、単位のみ括弧形、通常の散文は通す
_MOD71 = set("申告 開示 公表 決済 報告 調査 取得 売却 購入 販売 取引 契約 発行 配当 提出 届出 承認 許可 登録 申請 請求 支払 受取 貸付 借入 返済 連結 個別 日本 海外 産業 金融 国内 市場 単体 本社 支社 全店 国外 域内 域外 全社 アジア ヨーロッパ アメリカ オセアニア アフリカ ユーラシア 中東 北米 南米 欧州 米国 英国 中国 韓国 台湾 香港 北海道 東北 関東 中部 近畿 四国 九州 沖縄 東京 大阪 名古屋 福岡 札幌 仙台 広島 京都 予算 実績 見通し 見通 前期 当期 通期 四半期 中間 期末 期初 累計 単独 合算 調整 消去 直営 加盟 卸売 小売 製造 物流 研究 開発 管理 営業 生産 購買 輸出 輸入 新規 既存 継続 廃止 譲渡 合併 分割 設立 解散 清算 増資 減資 投資 融資 保証 担保 引当 償却 評価 換算 表示 計上 算定 推定 確定 未定 予定 計画 目標 基準 標準 通常 特殊 臨時 経常 特別 一般 特定 指定 重要 主要 上期 下期 前年 当年 翌期 来期 今期 昨期 年度 月次 年次 日次 週次 半期 前年度 当年度 上半期 下半期 当四半期 前四半期 当月次 前年次 当期初 前期末 月額 年額 日額 週額 月末 月初 年末 年初 前月 当月 翌月 前週 当週 単年 累年 半期末 四半期末 年度末".split())
_METRIC71 = set("金額 数量 件数 人数 台数 割合 比率 原価 粗利 営業利益 経常利益 売上高 売上原価 販管費 現金 預金 売上 収益 利益 費用 資産 負債 資本 株式 商品 製品 価格 単価 収入".split())
_HEAD71 = set("合計 総額 残高 事業 部門 会社 営業所 費用 内訳 明細 一覧 状況 構成 内容 資産 利益 価格 収益 金額 項目 科目 店舗 工場 支店 拠点 施設 窓口 部署 組織 内訳書 明細書 一覧表 状況表 構成比".split())
_OBJ71 = set("売上 収益 利益 費用 資産 負債 資本 株式 預金 現金 商品 製品 価格 金額 地域 店舗 工場 部門 会社 事業".split())
_KATA71 = set("ネットワーク セグメント システム サービス グループ デジタル ソリューション テクノロジー ロボット メディア ブランド ホテル エネルギー クラウド プラットフォーム モバイル オンライン コンテンツ ヘルスケア フィンテック ロジスティクス マーケティング サブスクリプション エレクトロニクス フランチャイズ ユニクロ トレード".split())
_COMPOUND71 = {"日本国内", "国内海外", "連結個別", "基準表示",
               "産業金融", "発行株式", "金融費用", "金融資産",
               "営業収益", "売上収益", "販売取引", "一般管理",
               "年度期末", "香港中国"}
_VOCAB71 = {}
for _cls71, _pool71 in (("mod", _MOD71), ("metric", _METRIC71),
                        ("head", _HEAD71), ("obj", _OBJ71),
                        ("kata", _KATA71)):
    for _w71 in _pool71:
        _VOCAB71.setdefault(_w71, set()).add(_cls71)
_BYFIRST71 = {}
for _w71 in sorted(_VOCAB71, key=len, reverse=True):
    _BYFIRST71.setdefault(_w71[0], []).append(_w71)
_SEP71 = re.compile(
    r"^(?:[/／\-－&＆:：+＋~〜～|｜*＊=＝_＿;；・、\s.…‥]{1,3}|、の|の、)$")
_PRED71 = re.compile(
    r"(?:は|こそ|さえ|まで|だけ|のみ)?(?:以下|下記|左記|右記|別記|注記|上記|次|次の|以下に|次に)?の?(?:とおり|通り)(?:です|であります|となります|とします|とみなします|であった|だ)?$")
_NAADJ71 = re.compile(
    r"^(?:主要な|重要な|主な|大きな|小さな|新たな|主要的な|一般的な|具体的な|特定の|一定の)")
_CHAR71 = set("次帳含欠注与概値使因倒授齢活至幹該礎勘素段際短訂降満諸殺力針伴致回感土占戻喪扱獲面累座採編止転賃今超乏例複幅邦指号毎元補独展納正母義執索判燃弧晒始列偶則角具暫被倍我速都併陣追議渉少進源免似銭円潜光低訴修泉途足停希薄考慮助言観察断直接大避行価決生先国健鉄油脂定枠最銘柄作翌釈近百万了由催普安置強参終討反映味早図階層遡像診履到携択律装復意選但滞問題兆候厚思較盤家纂欄協起留探兼松便天互耗波必難訟荷心述趣旨轄仲依億粧武田夢界豪創順籍群縮遅側令把握読空徴貢献府輪摘埋蔵著何慣乗身脱僅賞否瞭維任充軽微優款極望悪陥援踏措語災多石頼違滅功滑削淡船舶競争寄繊航衣築離劣裁散抑視是禁透良好妥秩序善防衛堅搬捗雑吸搭脆弱拡易狙")
_BR71 = r"[()（）\[\]［］{}｛｝「」『』〈〉《》〔〕«»‹›“”‘’\"']"
_BRIN71 = r"[(（\[［｛{「『〈《〔\u3010«‹“‘\"']([^()（）\[\]［］{}｛｝「」『』〈〉《》〔〕\u3010\u3011«»‹›“”‘’\"']*)[)）\]］｝}」』〉》〕\u3011»›”’\"']"
_BRALL71 = r"[(（\[［｛{「『〈《〔\u3010«‹“‘\"'][^()（）\[\]［］{}｛｝「」『』〈〉《》〔〕\u3010\u3011«»‹›“”‘’\"']*[)）\]］｝}」』〉》〕\u3011»›”’\"']"


def _tokens71(core):
    out, i, n = [], 0, len(core)
    while i < n:
        w = next((w for w in _BYFIRST71.get(core[i], ())
                  if core.startswith(w, i)), None)
        if w:
            out.append((i, i + len(w), w, _VOCAB71[w]))
            i += len(w)
        else:
            i += 1
    return out


def _stack_seq71(seq):
    if len(seq) < 3:
        return False
    words = [t[2] for t in seq]
    cls = [t[3] for t in seq]
    if not (cls[-1] & {"head", "metric"}):
        return False
    if any(a + b in _COMPOUND71 for a, b in zip(words, words[1:])):
        return False
    if words[0] + words[1] == "研究開発" \
            and words[-1] in ("部門", "事業", "費用"):
        return False
    mods = sum("mod" in c for c in cls[:-1])
    if mods >= 2 and all(c & {"mod", "metric", "obj"}
                         for c in cls[:-1]):
        return True
    if mods == 1 and len(seq) >= 4 \
            and all(c & {"mod", "metric", "obj"} for c in cls[:-1]) \
            and any(c & {"metric", "obj"} for c in cls[:-1]):
        return True
    if len(seq) >= 3 and all("kata" in c for c in cls[:-1]) \
            and words[-1] == "内容":
        return True
    return all("metric" in c or "obj" in c for c in cls[:-1]) \
        and len(seq) == 3 and words[0] != "売上"


def _stack_stop71(core):
    toks = _tokens71(core)
    seqs, cur = [], []
    for t in toks:
        if cur:
            gap = core[cur[-1][1]:t[0]]
            if gap == "" or _SEP71.match(gap):
                cur.append(t)
                continue
            seqs.append(cur)
        cur = [t]
    if cur:
        seqs.append(cur)
    for seq in seqs:
        if seq[0][0]:
            continue
        post = core[seq[-1][1]:]
        if "".join(t[2] for t in seq).startswith(
                ("公表市場価格", "個別開示項目")):
            continue
        if post and not (re.fullmatch(r"等.*|あか|の", post)
                         or re.fullmatch(
                             r"(以下|次|下記|左記|右記)に?示す", post)
                         or (len(core) <= 24
                             and re.match(r"[ぁ-ん]", post))):
            continue
        if _stack_seq71(seq):
            return True
    m = re.fullmatch(
        r"(.+?)(における|に関する|に対する|への|として)"
        r"(合計|事業|残高|総額|内訳|明細|一覧|状況|構成|内容)", core)
    if m:
        tt = _tokens71(m.group(1))
        if len(tt) >= 2 and tt[0][0] == 0 \
                and tt[-1][1] == len(m.group(1)) \
                and all("mod" in t[3] for t in tt) \
                and not any(a[2] + b[2] in _COMPOUND71
                            for a, b in zip(tt, tt[1:])):
            return True
    return False


def _embedded_stack71(core):
    toks = _tokens71(core)
    for i in range(len(toks) - 2):
        seq = toks[i:i + 3]
        if seq[0][1] != seq[1][0] or seq[1][1] != seq[2][0]:
            continue
        words = [t[2] for t in seq]
        if "".join(words) in ("公表市場価格", "個別開示項目"):
            continue
        if any(a + b in _COMPOUND71
               for a, b in zip(words, words[1:])):
            continue
        if words[0] + words[1] == "研究開発" \
                and words[2] in ("部門", "事業", "費用"):
            continue
        if all("mod" in t[3] for t in seq[:2]) \
                and seq[2][3] & {"head", "metric"}:
            return True
    return False


def _unk71(core, toks):
    cov = set()
    for a, b, w, c in toks:
        cov.update(range(a, b))
    return [p for p, ch in enumerate(core)
            if p not in cov and re.fullmatch(r"[一-龥]", ch)
            and ch not in _CHAR67 and ch not in _CHAR71]


def _unknown_stop71(core):
    toks = _tokens71(core)
    unk = _unk71(core, toks)
    if not unk:
        return False
    if len(core) > 24:
        return len(unk) <= 2 \
            and (len(unk) == 1 or unk[1] == unk[0] + 1)
    cov = set()
    for a, b, w, c in toks:
        cov.update(range(a, b))
    rest = [ch for i, ch in enumerate(core)
            if i not in cov and i not in unk]
    if any(re.fullmatch(r"[一-龥ァ-ヶ]", ch) for ch in rest) \
            and not re.fullmatch(r"[ァ-ヶー]+", "".join(rest)):
        return False
    if len(toks) < 2 or len(unk) > 2 \
            or (len(unk) == 2 and unk[1] != unk[0] + 1):
        return False
    return any(c & {"head", "kata", "mod"} for _, _, _, c in toks)


def _kata_run71(core):
    for a, b, w, c in _tokens71(core):
        if "kata" not in c:
            continue
        m = re.fullmatch(
            r"([ァ-ヶー]{2,6})(合計|事業|残高|総額|内訳|明細)",
            core[b:])
        if m and m.group(1) not in _KATA71:
            return True
    return False


def _extra_element_stop71(s, depth=0):
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    if not core or depth > 3:
        return False
    if core in ("個別開示項目", "公表市場価格"):
        return False
    if core.endswith(("株式会社", "有限会社", "合同会社", "有限公司")):
        return False
    if re.search(_BR71, core):
        inners = re.findall(_BRIN71, core)

        def is_unit(i):
            return bool(re.fullmatch(
                r"(注\d*|\d+|単位[:：].+|.+円相当|.+円|百万円|千円|万円|円|%|％|収益|損失|△損失)",
                i or ""))

        bad = [i for i in inners if not is_unit(i)]
        if bad and len(core) <= 24:
            if _extra_element_stop71(re.sub(_BR71, "", core),
                                     depth + 1):
                return True
            for inner in bad:
                if _extra_element_stop71(inner, depth + 1):
                    return True
        core = re.sub(_BRALL71, "", core)
        if not core:
            return False
    m = _PRED71.search(core)
    if m and 0 < m.start() <= 20 \
            and _extra_element_stop71(core[:m.start()], depth + 1):
        return True
    m = _NAADJ71.match(core)
    if m and _stack_stop71(core[m.end():]):
        return True
    pv = re.search(
        r"(?:する|した|している|される|された|できる|できない)"
        r"(?:明細|部門|営業所|内訳|一覧|状況|構成|内容|事業|会社|店舗|工場|支店|拠点|施設|窓口|部署|組織|項目|科目|費用)の"
        r"(?:合計|残高|総額|事業|部門|会社|内訳|明細|一覧|状況|構成|内容|連結|個別|項目|科目|費用|営業所|店舗|工場)",
        core)
    if pv and pv.start() <= 4 and "に関する" not in core:
        return True
    if re.search(
            r"(?:する|した|している|される|された|できる|できない)"
            r"[ァ-ヶー]+(?:事業|部門|会社|店舗|工場)(?:事業|部門|会社|店舗|工場)の"
            r"(?:合計|残高|総額|事業|部門|会社|内訳|明細|一覧|状況|構成|内容|連結|個別)",
            core):
        return True
    if len(core) > 24:
        return _embedded_stack71(core) or _unknown_stop71(core)
    unk = _unk71(core, _tokens71(core))
    if re.search(r"[ぁ-ん]", core) and len(core) >= 8 \
            and core[-3] in "計業高額" and len(unk) >= 2 \
            and unk[-2:] == [len(core) - 2, len(core) - 1]:
        return True
    if unk and re.search(r"その他[一-龥]している[一-龥]$", core):
        return True
    if unk and re.search(
            r"(?:の[一-龥]{2}){2}$|の(?:連結|個別)の[一-龥]{2}$",
            core) and re.search(r"する|している", core):
        return True
    if unk and (re.search(r"[ぁ-ん]", core) or "的" in core) \
            and _embedded_stack71(core.replace("的", "")):
        return True
    return _stack_stop71(core) or _unknown_stop71(core) \
        or _kata_run71(core)


# 新語彙・新地理名の積み重ね、対象・指標名詞の三重積み重ね、
# 区切り長連・又は、単位括弧の悪用、複合語例外の前置・後置、
# 未知3字以上の挿入と的の隣接、長散文への埋め込み、所有格の
# 丁寧形・新名詞形・ずらし形、述語の新形、形容詞・各種の変形を
# 要素列の一般形で止める。及び等で並ぶ地理名、単位のみ括弧形、
# 研究開発部門等の確立形、通常の散文・固有名詞は通す
_DECL72 = set("申告 開示 公表 決済 報告 調査 取得 売却 購入 販売 取引 契約 発行 配当 提出 届出 承認 許可 登録 申請 請求 支払 受取 貸付 借入 返済".split())
_SCOPE72 = set("連結 個別 日本 海外 産業 金融 国内 市場 単体 本社 支社 全店 国外 域内 域外 全社".split())
_GEO72 = set("アジア ヨーロッパ アメリカ オセアニア アフリカ ユーラシア 中東 北米 南米 欧州 米国 英国 中国 韓国 台湾 香港 北海道 東北 関東 中部 近畿 四国 九州 沖縄 東京 大阪 名古屋 福岡 札幌 仙台 広島 京都".split())
_DIM72 = set("予算 実績 見通し 見通 前期 当期 通期 四半期 中間 期末 期初 累計 単独 合算 調整 消去 直営 加盟 卸売 小売 製造 物流 研究 開発 管理 営業 生産 購買 輸出 輸入 新規 既存 継続 廃止 譲渡 合併 分割 設立 解散 清算 増資 減資 投資 融資 保証 担保 引当 償却 評価 換算 表示 計上 算定 推定 確定 未定 予定 計画 目標 基準 標準 通常 特殊 臨時 経常 特別 一般 特定 指定 重要 主要 上期 下期 前年 当年 翌期 来期 今期 昨期 年度 月次 年次 日次 週次 半期 前年度 当年度 上半期 下半期 当四半期 前四半期 当月次 前年次 当期初 前期末 月額 年額 日額 週額 月末 月初 年末 年初 前月 当月 翌月 前週 当週 単年 累年 半期末 四半期末 年度末".split())

_METRIC72 = set("金額 数量 件数 人数 台数 割合 比率 原価 粗利 営業利益 経常利益 売上高 売上原価 販管費 現金 預金 売上 収益 利益 費用 資産 負債 資本 株式 商品 製品 価格 単価 収入".split())
_HEAD72 = set("合計 総額 残高 事業 部門 会社 営業所 費用 内訳 明細 一覧 状況 構成 内容 資産 利益 価格 収益 金額 項目 科目 店舗 工場 支店 拠点 施設 窓口 部署 組織 内訳書 明細書 一覧表 状況表 構成比".split())
_OBJ72 = set("売上 収益 利益 費用 資産 負債 資本 株式 預金 現金 商品 製品 価格 金額 地域 店舗 工場 部門 会社 事業".split())
_KATA72 = set("ネットワーク セグメント システム サービス グループ デジタル ソリューション テクノロジー ロボット メディア ブランド ホテル エネルギー クラウド プラットフォーム モバイル オンライン コンテンツ ヘルスケア フィンテック ロジスティクス マーケティング サブスクリプション エレクトロニクス フランチャイズ ユニクロ トレード".split())
_MOD72 = _DECL72 | _SCOPE72 | _GEO72 | _DIM72
_MOD72 |= set("分析 監査 検査 審査 認定 判定 決定 決議 合意 締結 解約 更新 中止 開始 終了 完了 着手 竣工 開業 閉店 出店 退店 採用 退職 転勤 出向 昇進 賞与 昇給 降給 懲戒 表彰 税務 法務 人事 総務 経理 財務 企画 技術 品質 安全 環境 情報 通信 電力 鉄道 航空 海運 倉庫 不動産 建設 土木 化学 医薬 食品 飲料 衣料 家電 自動車 機械 電機 精密 素材 金属 鉱業 農業 水産 教育 医療 福祉 介護 観光 宿泊 飲食 広告 出版 印刷 放送 映画 神奈川 埼玉 千葉 兵庫 静岡 新潟 長野 岐阜 群馬 栃木 茨城 岡山 熊本 鹿児島 奈良 滋賀 山口 愛媛 長崎 青森 岩手 秋田 山形 福島 ドイツ フランス イタリア スペイン カナダ インド ブラジル メキシコ ロシア ベトナム タイ マレーシア シンガポール フィリピン ポーランド オランダ".split())
_COMPOUND72 = {"日本国内", "国内海外", "連結個別", "基準表示", "産業金融", "発行株式", "金融費用", "金融資産", "営業収益", "売上収益", "販売取引", "一般管理", "年度期末", "香港中国", "国内不動産"}
_VOCAB72 = {}
for cls, pool in (("mod", _MOD72), ("metric", _METRIC72), ("head", _HEAD72), ("obj", _OBJ72), ("kata", _KATA72)):
    for w in pool:
        _VOCAB72.setdefault(w, set()).add(cls)
_WORDS72 = sorted(_VOCAB72, key=len, reverse=True)
_SEP72 = re.compile(r"^(?:[/／\-－&＆:：+＋~〜～|｜*＊=＝_＿;；・、\s.…‥]{1,3}|、の|の、)$")
_PRED72 = re.compile(r"(?:は|こそ|さえ|まで|だけ|のみ|につきましては|の詳細は)?(?:以下|下記|左記|右記|別記|注記|上記|次|次の|以下に|次に|下表|別表|上表|次表|添付|以下の表に示す)?の?(?:とおり|通り)(?:です|であります|となります|とします|とみなします|であった|だ|でございます|でございました)?$")
_NAADJ72 = re.compile(r"^(?:主要な|重要な|主な|大きな|小さな|新たな|主要的な|一般的な|具体的な|特定の|一定の|僅少な|顕著な|僅かな|大幅な|著しい|主たる|大きい|小さい|新しい|古い|多くの|少ない)")


_BYFIRST72 = {}
for _w in _WORDS72:
    _BYFIRST72.setdefault(_w[0], []).append(_w)


def _tokens72(core):
    out, i, n = [], 0, len(core)
    while i < n:
        w = next((w for w in _BYFIRST72.get(core[i], ())
                  if core.startswith(w, i)), None)
        if w:
            out.append((i, i + len(w), w, _VOCAB72[w]))
            i += len(w)
        else:
            i += 1
    return out



_CHAR72 = set("千捨四五佐川急伊藤忠雇次帳含欠注与概値使因倒授齢活至幹該礎勘素段際短訂降満諸殺力針伴致回感土占戻喪扱獲面累座採編止転賃今超乏例複幅邦指号毎元補独展納正母義執索判燃弧晒始列偶則角具暫被倍我速都併陣追議渉少進源免似銭円潜光低訴修泉途足停希薄考慮助言観察断直接大避行価決生先国健鉄油脂定枠最銘柄作翌釈近百万了由催普安置強参終討反映味早図階層遡像診履到携択律装復意選但滞問題兆候厚思較盤家纂欄協起留探兼松便天互耗波必難訟荷心述趣旨轄仲依億粧武田夢界豪創順籍群縮遅側令把握読空徴貢献府輪摘埋蔵著何慣乗身脱僅賞否瞭維任充軽微優款極望悪陥援踏措語災多石頼違滅功滑削淡船舶競争寄繊航衣築離劣裁散抑視是禁透良好妥秩序善防衛堅搬捗雑吸搭脆弱拡易狙")


def _seqs72(core):
    toks = _tokens72(core)
    out, cur = [], []
    for t in toks:
        if cur:
            gap = core[cur[-1][1]:t[0]]
            if gap == "" or _SEP72.match(gap):
                cur.append(t)
                continue
            out.append(cur)
        cur = [t]
    if cur:
        out.append(cur)
    return toks, out


def _stack_seq72(seq, core):
    # whole sequence: >=2 mods (or metric/mod mix) + head/metric end
    if len(seq) < 3:
        return None
    words = [t[2] for t in seq]
    cls = [t[3] for t in seq]
    if not (cls[-1] & {"head", "metric"}):
        return None
    if any(a + b in _COMPOUND72 for a, b in zip(words, words[1:])) \
            and not (len(seq) >= 4 and all(
                c & {"metric", "obj"} for c in cls[:-1])):
        return None
    if words[0] + words[1] == "研究開発" and words[-1] in ("部門", "事業", "費用"):
        return None
    mods = sum("mod" in c for c in cls[:-1])
    if mods >= 2 and all(c & {"mod", "metric", "obj"} for c in cls[:-1]):
        return "stack:" + "".join(words)
    if mods == 1 and len(seq) >= 4 \
            and all(c & {"mod", "metric", "obj"} for c in cls[:-1]) \
            and any(c & {"metric", "obj"} for c in cls[:-1]):
        return "mix:" + "".join(words)
    if len(seq) >= 3 and all("kata" in c for c in cls[:-1]) \
            and words[-1] == "内容":
        return "kata-stack:" + "".join(words)
    if all("metric" in c or "obj" in c for c in cls[:-1]) \
            and (len(seq) >= 4 or (len(seq) == 3
                                   and words[0] not in ("売上",))):
        return "metric:" + "".join(words)
    return None


def _stack_stop72(core):
    toks, ss = _seqs72(core)
    for seq in ss:
        # sequence must cover whole core except seps / trailing junk
        start, end = seq[0][0], seq[-1][1]
        pre, post = core[:start], core[end:]
        if pre:
            continue
        if "".join(t[2] for t in seq).startswith(
                ("公表市場価格", "個別開示項目")):
            continue
        if post and not (re.fullmatch(
                r"等.*|あか|の|(?:各種|諸々|各々|様々|その他)(?:の)?.*", post)
                or (re.fullmatch(r"[一-龥]{1,4}", post)
                    and len(_unk72(post, _tokens72(post))) == len(post))
                or re.fullmatch(r"(以下|次|下記|左記|右記)に?示す", post)
                or (len(core) <= 24 and re.match(r"[ぁ-ん]", post))):
            continue
        r = _stack_seq72(seq, core)
        if r:
            return r
        # interleave obj/mod/obj/head etc is covered by mods>=1 mix
    # stack-rest: mod+mod + preposition + head/metric, whole
    m = re.fullmatch(r"(.+?)(における|に関する|に対する|への|として)"
                     r"(合計|事業|残高|総額|内訳|明細|一覧|状況|構成|内容)", core)
    if m:
        tt = _tokens72(m.group(1))
        if len(tt) >= 2 and tt[0][0] == 0 and tt[-1][1] == len(m.group(1)) \
                and all("mod" in t[3] for t in tt) \
                and not any(a[2] + b[2] in _COMPOUND72
                            for a, b in zip(tt, tt[1:])):
            return "stack-rest:" + m.group(1)
    return None


def _embedded_stack72(core):
    toks = _tokens72(core)
    for i in range(len(toks) - 2):
        seq = toks[i:i + 3]
        if seq[0][1] != seq[1][0] or seq[1][1] != seq[2][0]:
            continue
        words = [t[2] for t in seq]
        if "".join(words) in ("公表市場価格", "個別開示項目"):
            continue
        if any(a + b in _COMPOUND72 for a, b in zip(words, words[1:])):
            continue
        if words[0] + words[1] == "研究開発" \
                and words[2] in ("部門", "事業", "費用"):
            continue
        if all("mod" in t[3] for t in seq[:2]) \
                and seq[2][3] & {"head", "metric"}:
            if len(core) > 24:
                a, b = seq[0][0], seq[-1][1]
                if not (a == 0 or b == len(core)
                        or re.match(r"[ぁ-ん]", core[a - 1:a])
                        or (re.match(r"[ぁ-ん]", core[b:b + 1])
                            and core[b:b + 1] not in "はの")
                        or any(x[1] == a for x in toks)
                        or (a > 0 and b < len(core)
                            and core[a - 1] + core[b]
                            in set(_VOCAB72) | {"成績", "会計", "財政",
                                              "状態", "経営", "分析"})):
                    continue
            return "emb-stack:" + "".join(words)
    for i in range(len(toks) - 3):
        seq = toks[i:i + 4]
        if any(seq[j][1] != seq[j + 1][0] for j in range(3)):
            continue
        words = [t[2] for t in seq]
        if any(a + b in _COMPOUND72 for a, b in zip(words, words[1:])):
            continue
        if all(c & {"metric", "obj"} for c in [t[3] for t in seq[:3]]) \
                and seq[3][3] & {"head", "metric"}:
            return "emb-metric:" + "".join(words)
    return None


def _unk72(core, toks):
    cov = set()
    for a, b, w, c in toks:
        cov.update(range(a, b))
    return [p for p, ch in enumerate(core)
            if p not in cov and re.fullmatch(r"[一-龥]", ch)
            and ch not in _CHAR67 and ch not in _CHAR72]


def _unknown_stop72(core):
    toks = _tokens72(core)
    unk = _unk72(core, toks)
    if not unk:
        return None
    if len(core) > 24:
        # embedded single/pair unknown kanji in prose, only when
        # it is the sole unexplained kanji run
        if len(unk) <= 2 and (len(unk) == 1 or unk[1] == unk[0] + 1):
            return "unk-long"
        return None
    # short: _tokens72 + unk run (+ single hiragana / digits / sep)
    cov = set()
    for a, b, w, c in toks:
        cov.update(range(a, b))
    rest = [ch for i, ch in enumerate(core)
            if i not in cov and i not in unk]
    if any(re.fullmatch(r"[一-龥ァ-ヶ]", ch) for ch in rest):
        # allow unknown katakana run handled separately
        if not re.fullmatch(r"[ァ-ヶー]+", "".join(rest)):
            return None
    if len(toks) < 2:
        return None
    if not any(c & {"head", "kata", "mod"} for _, _, _, c in toks):
        return None
    if len(unk) > 2 or (len(unk) == 2 and unk[1] != unk[0] + 1):
        return None
    return "unk-whole"


def _kata_run72(core):
    for a, b, w, c in _tokens72(core):
        if "kata" not in c:
            continue
        m = re.fullmatch(r"([ァ-ヶー]{2,6})(合計|事業|残高|総額|内訳|明細)",
                         core[b:])
        if m and m.group(1) not in _KATA72:
            return "kata-run:" + m.group(1)
    return None
    pre = _tokens72(m.group(1))
    if pre and pre[-1][1] == len(m.group(1)) \
            and any("kata" in t[3] for t in pre) \
            and m.group(2) not in _KATA72:
        return "kata-run:" + m.group(2)
    return None


_BR72 = r"[()（）\[\]［］{}｛｝「」『』〈〉《》〔〕«»‹›“”‘’\"']"
_BRIN72 = r"[(（\[［｛{「『〈《〔【«‹“‘\"']([^()（）\[\]［］{}｛｝「」『』〈〉《》〔〕«»‹›“”‘’\"']*)[)）\]］｝}」』〉》〕】»›”’\"']"
_BRALL72 = r"[(（\[［｛{「『〈《〔【«‹“‘\"'][^()（）\[\]［］{}｛｝「」『』〈〉《》〔〕«»‹›“”‘’\"']*[)）\]］｝}」』〉》〕】»›”’\"']"


def _stop72base(s, depth=0):
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    if not core or depth > 3:
        return None
    if core in ("個別開示項目", "公表市場価格"):
        return None
    if core.endswith(("株式会社", "有限会社", "合同会社", "有限公司")):
        return None
    if re.search(_BR72, core):
        inners = re.findall(_BRIN72, core)
        def is_unit(i):
            return bool(re.fullmatch(
                r"(注\d*|\d+|単位[:：].+|.+円相当|.+円|百万円|千円|万円|円|%|％|収益|損失|△損失)",
                i or ""))
        bad = [i for i in inners if not is_unit(i)]
        if bad and len(core) <= 24:
            combined = re.sub(_BR72, "", core)
            r = _stop72base(combined, depth + 1)
            if r:
                return "bracket-combined:" + r
            for inner in bad:
                r = _stop72base(inner, depth + 1)
                if r:
                    return "bracket-inner:" + r
        core = re.sub(_BRALL72, "", core)
        if not core:
            return None
    m = _PRED72.search(core)
    if m and 0 < m.start() <= 20:
        r = _stop72base(core[:m.start()], depth + 1)
        if r:
            return "pred-subj:" + r
    m = _NAADJ72.match(core)
    if m:
        r = _stack_stop72(core[m.end():])
        if r:
            return "na-" + r
    _pv = re.search(r"(?:する|した|している|される|された|できる|できない)"
                    r"(?:明細|部門|営業所|内訳|一覧|状況|構成|内容|事業|会社|店舗|工場|支店|拠点|施設|窓口|部署|組織|項目|科目|費用)の"
                    r"(?:合計|残高|総額|事業|部門|会社|内訳|明細|一覧|状況|構成|内容|連結|個別|項目|科目|費用|営業所|店舗|工場)",
                    core)
    if _pv and _pv.start() <= 4 and "に関する" not in core:
        return "poss-verb"
    if re.search(r"(?:する|した|している|される|された|できる|できない)"
                 r"[ァ-ヶー]+(?:事業|部門|会社|店舗|工場)(?:事業|部門|会社|店舗|工場)の"
                 r"(?:合計|残高|総額|事業|部門|会社|内訳|明細|一覧|状況|構成|内容|連結|個別)",
                 core):
        return "poss-verb-kata"
    if len(core) > 24:
        return _embedded_stack72(core) or _unknown_stop72(core)
    if re.search(r"[ぁ-ん]", core) and len(core) >= 8 \
            and core[-3] in "計業高額" \
            and len(_unk72(core, _tokens72(core))) >= 2 \
            and _unk72(core, _tokens72(core))[-2:] == [len(core) - 2,
                                                           len(core) - 1]:
        return "hira-insert"
    toks = _tokens72(core)
    unk = _unk72(core, toks)
    if unk and re.search(r"その他[一-龥]している[一-龥]$", core):
        return "sonota-unk"
    if unk and re.search(r"(?:の[一-龥]{2}){2}$|の(?:連結|個別)の[一-龥]{2}$",
                         core) \
            and re.search(r"する|している", core):
        return "poss-chain"
    if unk and (re.search(r"[ぁ-ん]", core) or "的" in core) \
            and _embedded_stack72(core.replace("的", "")):
        return "stack-unk-hira"
    return _stack_stop72(core) or _unknown_stop72(core) or _kata_run72(core)


UNIT72 = r"(?:[十百千万億兆]*円|千株|株|年|月|日|%|％|件|人|台|倍|ポイント|ドル|ユーロ)"
def _extra_element_stop72(s, depth=0):
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    if not core or core in ("個別開示項目", "公表市場価格"):
        return None
    if core.endswith(("株式会社", "有限会社", "合同会社", "有限公司")):
        return None
    # bracket unit abuse / new bracket types (NFKC maps small forms)
    for inner in re.findall(_BRIN72, core):
        m = re.fullmatch(r"単位[:：](.+)", inner or "")
        if m and not re.fullmatch(UNIT72, m.group(1)):
            return "unit-abuse:" + inner
        if re.fullmatch(r"注\d+[一-龥].*", inner or ""):
            return "note-abuse:" + inner
    if re.search(r"[﹙﹚﹛﹜﹝﹞]", s or ""):
        inners = re.findall(r"[﹙﹛﹝]([^﹚﹜﹞]*)[﹚﹜﹞]", s or "")
        if any(_extra_element_stop72(i, depth + 1) or len(_unk72(i, _tokens72(i))) >= 2
               for i in inners):
            return "bracket-newtype"
    # separator long / mixed / or-particle between known elements
    if re.search(r"[/／\-－&＆:：+＋~〜～|｜*＊=＝_＿;；・、\s.…‥]{4,}", core) \
            and _tokens72(core):
        return "sep-long"
    if len(core) <= 24 and re.search(
            r"(?:又は|または|若しくは|もしくは|或いは|あるいは)", core):
        stripped = re.sub(r"又は|または|若しくは|もしくは|或いは|あるいは",
                          "", core)
        if _stack_stop72(stripped) or _embedded_stack72(stripped):
            return "sep-or"
    # compound exemption prefix/suffix with substantial remainder
    for comp in _COMPOUND72:
        for rest in (core[len(comp):] if core.startswith(comp) else None,
                     core[:-len(comp)] if core.endswith(comp) else None):
            if rest and len(rest) >= 4 and not rest.startswith("費"):
                if _stack_stop72(rest) or _embedded_stack72(rest) \
                        or len(_unk72(rest, _tokens72(rest))) >= 2 \
                        or (_tokens72(rest) and _tokens72(rest)[0][0] == 0
                            and _tokens72(rest)[-1][1] == len(rest)
                            and len(_tokens72(rest)) >= 2
                            and _tokens72(rest)[-1][3]
                            & {"head", "metric"}):
                    return "compound-rest:" + comp + "/" + rest
    # unknown insertion: 3+ unknown kanji run, or teki+unknown
    toks = _tokens72(core)
    unk = _unk72(core, toks)
    if unk:
        runs, cur = [], [unk[0]]
        for x in unk[1:]:
            if x == cur[-1] + 1:
                cur.append(x)
            else:
                runs.append(cur); cur = [x]
        runs.append(cur)
        def tokenized_head(x):
            tt = _tokens72(x)
            return tt and tt[0][0] == 0 and tt[-1][1] == len(x) \
                and len(tt) >= 2 and tt[-1][3] & {"head", "metric"}
        if any(len(r) >= 3 for r in runs) and toks:
            if len(core) <= 24:
                for r in runs:
                    for i in range(len(r)):
                        for j in range(i + 3, len(r) + 1):
                            stripped = core[:r[i]] + core[r[j - 1] + 1:]
                            if _stack_stop72(stripped) \
                                    or tokenized_head(stripped):
                                return "unk3"
            else:
                for r in runs:
                    if len(r) >= 3 and (r[0] == 0 or r[-1] == len(core) - 1
                            or re.match(r"[ぁ-ん]", core[r[0] - 1:r[0]])
                            or re.match(r"[ぁ-ん]", core[r[-1] + 1:r[-1] + 2])
                            or (r[0] > 0 and r[-1] + 1 < len(core)
                                and core[r[0] - 1] + core[r[-1] + 1]
                                in set(_VOCAB72) | {"成績", "会計", "財政",
                                            "状態", "経営", "分析"})):
                        return "unk3-long"
        if "的" in core and len(core) <= 24:
            for u in unk:
                for a, b in ((u, u + 2), (u - 1, u + 1)):
                    if 0 <= a and b <= len(core) and "的" in core[a:b]:
                        stripped = core[:a] + core[b:]
                        if _stack_stop72(stripped) or tokenized_head(stripped):
                            return "unk-teki"
    # possessive polite / new noun / offset (any position)
    if len(core) <= 24:
        for m in re.finditer(
                r"(?:する|した|しております|されております|いたします|"
                r"いたしました|できました|しておる|なっております|"
                r"とされております|行っております|実施しております|"
                r"運営しております)(?:最中である)?"
                r"([一-龥ァ-ヶー]{2,5})の"
                r"(?:合計|残高|総額|内訳|明細|一覧|状況|構成|内容|事業|"
                r"部門|会社|項目|科目|費用|営業所|店舗|工場)", core):
            noun = m.group(1)
            pre_toks = [x for x in _tokens72(core[:m.start()])
                        if x[1] == m.start() and "mod" in x[3]]
            if pre_toks and (noun in _HEAD72 or noun.endswith(
                    ("所", "室", "部", "場", "本部"))):
                return "poss72"
    # long prose embedded stack / unknown run handled above
    if len(core) > 24:
        tt = _tokens72(core)
        for i in range(len(tt) - 2):
            for seq in (tt[i:i + 3], tt[i:i + 4]):
                if len(seq) < 3 or any(
                        seq[j][1] != seq[j + 1][0]
                        for j in range(len(seq) - 1)):
                    continue
                if not _stack_seq72(seq, core):
                    continue
                if sum("mod" in x[3] for x in seq[:-1]) < 2 \
                        and len(seq) < 4:
                    continue
                a, b = seq[0][0], seq[-1][1]
                if a == 0 or b == len(core) \
                        or re.match(r"[ぁ-ん]", core[a - 1:a]) \
                        or (re.match(r"[ぁ-ん]", core[b:b + 1])
                            and core[b:b + 1] not in "はの") \
                        or (a > 0 and b < len(core)
                            and core[a - 1] + core[b]
                            in set(_VOCAB72) | {"成績", "会計", "財政",
                                        "状態", "経営", "分析"}):
                    return "long-emb:" + "".join(x[2] for x in seq)
    return _stop72base(s, depth)




# 新意味分野・新地理名・指標名詞・カタカナ新語の積み重ね、
# 新見出し語の前置・後置、接続詞・の連鎖、複合語例外の
# 短い残り・費用残り、未知字挿入と的の隣接、長散文への
# 埋め込み、所有格の丁寧形、述語の新形、形容詞・各種の
# 変形を要素列の一般形で止める。及び等で並ぶ地理名の
# 事業形、単位のみ括弧形、研究開発部門等の確立形、
# 通常の散文・固有名詞は通す
_DECL73 = set("申告 開示 公表 決済 報告 調査 取得 売却 購入 販売 取引 契約 発行 配当 提出 届出 承認 許可 登録 申請 請求 支払 受取 貸付 借入 返済".split())
_SCOPE73 = set("連結 個別 日本 海外 産業 金融 国内 市場 単体 本社 支社 全店 国外 域内 域外 全社".split())
_GEO73 = set("アジア ヨーロッパ アメリカ オセアニア アフリカ ユーラシア 中東 北米 南米 欧州 米国 英国 中国 韓国 台湾 香港 北海道 東北 関東 中部 近畿 四国 九州 沖縄 東京 大阪 名古屋 福岡 札幌 仙台 広島 京都".split())
_DIM73 = set("予算 実績 見通し 見通 前期 当期 通期 四半期 中間 期末 期初 累計 単独 合算 調整 消去 直営 加盟 卸売 小売 製造 物流 研究 開発 管理 営業 生産 購買 輸出 輸入 新規 既存 継続 廃止 譲渡 合併 分割 設立 解散 清算 増資 減資 投資 融資 保証 担保 引当 償却 評価 換算 表示 計上 算定 推定 確定 未定 予定 計画 目標 基準 標準 通常 特殊 臨時 経常 特別 一般 特定 指定 重要 主要 上期 下期 前年 当年 翌期 来期 今期 昨期 年度 月次 年次 日次 週次 半期 前年度 当年度 上半期 下半期 当四半期 前四半期 当月次 前年次 当期初 前期末 月額 年額 日額 週額 月末 月初 年末 年初 前月 当月 翌月 前週 当週 単年 累年 半期末 四半期末 年度末".split())

_METRIC73 = set("金額 数量 件数 人数 台数 割合 比率 原価 粗利 営業利益 経常利益 売上高 売上原価 販管費 現金 預金 売上 収益 利益 費用 資産 負債 資本 株式 商品 製品 価格 単価 収入".split())
_HEAD73 = set("合計 総額 残高 事業 部門 会社 営業所 費用 内訳 明細 一覧 状況 構成 内容 資産 利益 価格 収益 金額 項目 科目 店舗 工場 支店 拠点 施設 窓口 部署 組織 内訳書 明細書 一覧表 状況表 構成比".split())
_OBJ73 = set("売上 収益 利益 費用 資産 負債 資本 株式 預金 現金 商品 製品 価格 金額 地域 店舗 工場 部門 会社 事業".split())
_KATA73 = set("ネットワーク セグメント システム サービス グループ デジタル ソリューション テクノロジー ロボット メディア ブランド ホテル エネルギー クラウド プラットフォーム モバイル オンライン コンテンツ ヘルスケア フィンテック ロジスティクス マーケティング サブスクリプション エレクトロニクス フランチャイズ ユニクロ トレード".split())
_MOD73 = _DECL73 | _SCOPE73 | _GEO73 | _DIM73
_MOD73 |= set("分析 監査 検査 審査 認定 判定 決定 決議 合意 締結 解約 更新 中止 開始 終了 完了 着手 竣工 開業 閉店 出店 退店 採用 退職 転勤 出向 昇進 賞与 昇給 降給 懲戒 表彰 税務 法務 人事 総務 経理 財務 企画 技術 品質 安全 環境 情報 通信 電力 鉄道 航空 海運 倉庫 不動産 建設 土木 化学 医薬 食品 飲料 衣料 家電 自動車 機械 電機 精密 素材 金属 鉱業 農業 水産 教育 医療 福祉 介護 観光 宿泊 飲食 広告 出版 印刷 放送 映画 神奈川 埼玉 千葉 兵庫 静岡 新潟 長野 岐阜 群馬 栃木 茨城 岡山 熊本 鹿児島 奈良 滋賀 山口 愛媛 長崎 青森 岩手 秋田 山形 福島 ドイツ フランス イタリア スペイン カナダ インド ブラジル メキシコ ロシア ベトナム タイ マレーシア シンガポール フィリピン ポーランド オランダ".split())
_MOD73 |= set("降雨 降雪 積雪 猛暑 厳寒 台風 地震 津波 洪水 日照 湿度 気圧 気温 水温 風速 潮位 野球 柔道 剣道 相撲 水泳 陸上 体操 卓球 羽球 排球 籠球 庭球 弓道 馬術 射撃 登山 演奏 合唱 独唱 管弦 打楽 弦楽 声楽 舞踊 演劇 絵画 彫刻 陶芸 書道 茶道 華道 俳句 米穀 小麦 大豆 野菜 果実 牛肉 豚肉 鶏肉 魚介 調味 香辛 甘味 塩分 糖分 脂質 蛋白 血圧 脈拍 体温 呼吸 睡眠 栄養 筋力 骨格 関節 神経 血管 心臓 肝臓 腎臓 胃腸 皮膚 国語 算数 理科 社会 英語 数学 物理 生物 地学 歴史 地理 倫理 政治 美術 音楽 体育 横浜 神戸 川崎 北九州 浜松 相模原 船橋 八王子 川口 姫路 松山 東大阪 西宮 世田谷 大田 足立 オーストリア スイス ベルギー デンマーク ノルウェー スウェーデン フィンランド アイルランド ポルトガル ギリシャ トルコ エジプト ナイジェリア ケニア アルゼンチン チリ 重量 容積 面積 体積 速度 温度 濃度 密度 粘度 硬度 光度 音量 電圧 電流 抵抗 周波 メタバース ドローン ゲノム プロテイン カーボン アンモニア リチウム コバルト ニッケル チタン シリコン グラフェン".split())
_METRIC73 |= set("重量 容積 面積 体積 速度 温度 濃度 密度 粘度 硬度 光度 音量 電圧 電流 抵抗 周波".split())
_OBJ73 |= set("重量 容積 面積 体積 速度 温度 濃度 密度 粘度 硬度 光度 音量 電圧 電流 抵抗 周波".split())
_HEAD73 |= set("総計 小計 平均 最大 最小 上限 下限 推移 変動 増減 差額 残額".split())
_KATA73 |= set("オーストリア スイス ベルギー デンマーク ノルウェー スウェーデン フィンランド アイルランド ポルトガル ギリシャ トルコ エジプト ナイジェリア ケニア アルゼンチン チリ メタバース ドローン ゲノム プロテイン カーボン アンモニア リチウム コバルト ニッケル チタン シリコン グラフェン".split())
GEO73 = _GEO73 | set("神奈川 埼玉 千葉 兵庫 静岡 新潟 長野 岐阜 群馬 栃木 茨城 岡山 熊本 鹿児島 奈良 滋賀 山口 愛媛 長崎 青森 岩手 秋田 山形 福島 ドイツ フランス イタリア スペイン カナダ インド ブラジル メキシコ ロシア ベトナム タイ マレーシア シンガポール フィリピン ポーランド オランダ 横浜 神戸 川崎 北九州 浜松 相模原 船橋 八王子 川口 姫路 松山 東大阪 西宮 世田谷 大田 足立 オーストリア スイス ベルギー デンマーク ノルウェー スウェーデン フィンランド アイルランド ポルトガル ギリシャ トルコ エジプト ナイジェリア ケニア アルゼンチン チリ".split())
_COMPOUND73 = {"日本国内", "国内海外", "連結個別", "基準表示", "産業金融", "発行株式", "金融費用", "金融資産", "営業収益", "売上収益", "販売取引", "一般管理", "年度期末", "香港中国", "国内不動産"}
_VOCAB73 = {}
for cls, pool in (("mod", _MOD73), ("metric", _METRIC73), ("head", _HEAD73), ("obj", _OBJ73), ("kata", _KATA73)):
    for w in pool:
        _VOCAB73.setdefault(w, set()).add(cls)
_WORDS73 = sorted(_VOCAB73, key=len, reverse=True)
_SEP_OK73 = re.compile(r"^(?:[/／\-－&＆:：+＋~〜～|｜*＊=＝_＿;；・、\s.…‥]{1,3}|、の|の、)$")
_PRED73 = re.compile(r"(?:は|こそ|さえ|まで|だけ|のみ|につきましては|の詳細は|に示した|で示す)?(?:以下|下記|左記|右記|別記|注記|上記|次|次の|以下に|次に|下表|別表|上表|次表|添付|以下の表に示す|下記の表|以下の表|別紙|添付資料|右表|左表|次頁|前頁|本表)?の?(?:とおり|通り)(?:です|であります|となります|とします|とみなします|であった|だ|でございます|でございました)?$")
_NAADJ73 = re.compile(r"^(?:主要な|重要な|主な|大きな|小さな|新たな|主要的な|一般的な|具体的な|特定の|一定の|僅少な|顕著な|僅かな|大幅な|著しい|主たる|大きい|小さい|新しい|古い|多くの|少ない|顕著なる|主要なる|重要なる|新たなる|格別な|特段の|相当な|十分な|過大な|過小な|急激な|緩やかな|堅調な|軟調な)")


_BYFIRST73 = {}
for _w in _WORDS73:
    _BYFIRST73.setdefault(_w[0], []).append(_w)


def _tokens73(core):
    out, i, n = [], 0, len(core)
    while i < n:
        w = next((w for w in _BYFIRST73.get(core[i], ())
                  if core.startswith(w, i)), None)
        if w:
            out.append((i, i + len(w), w, _VOCAB73[w]))
            i += len(w)
        else:
            i += 1
    return out



_CHAR73 = set("千捨四五佐川急伊藤忠雇次帳含欠注与概値使因倒授齢活至幹該礎勘素段際短訂降満諸殺力針伴致回感土占戻喪扱獲面累座採編止転賃今超乏例複幅邦指号毎元補独展納正母義執索判燃弧晒始列偶則角具暫被倍我速都併陣追議渉少進源免似銭円潜光低訴修泉途足停希薄考慮助言観察断直接大避行価決生先国健鉄油脂定枠最銘柄作翌釈近百万了由催普安置強参終討反映味早図階層遡像診履到携択律装復意選但滞問題兆候厚思較盤家纂欄協起留探兼松便天互耗波必難訟荷心述趣旨轄仲依億粧武田夢界豪創順籍群縮遅側令把握読空徴貢献府輪摘埋蔵著何慣乗身脱僅賞否瞭維任充軽微優款極望悪陥援踏措語災多石頼違滅功滑削淡船舶競争寄繊航衣築離劣裁散抑視是禁透良好妥秩序善防衛堅搬捗雑吸搭脆弱拡易狙")


def _seqs73(core):
    toks = _tokens73(core)
    out, cur = [], []
    for t in toks:
        if cur:
            gap = core[cur[-1][1]:t[0]]
            if gap == "" or _SEP_OK73.match(gap):
                cur.append(t)
                continue
            out.append(cur)
        cur = [t]
    if cur:
        out.append(cur)
    return toks, out


def _stack_seq73(seq, core):
    # whole sequence: >=2 mods (or metric/mod mix) + head/metric end
    if len(seq) < 3:
        return None
    words = [t[2] for t in seq]
    cls = [t[3] for t in seq]
    if not (cls[-1] & {"head", "metric"}):
        return None
    if any(a + b in _COMPOUND73 for a, b in zip(words, words[1:])) \
            and not (len(seq) >= 4 and all(
                c & {"metric", "obj"} for c in cls[:-1])):
        return None
    if words[0] + words[1] == "研究開発" and words[-1] in ("部門", "事業", "費用"):
        return None
    mods = sum("mod" in c for c in cls[:-1])
    if mods >= 2 and all(c & {"mod", "metric", "obj"} for c in cls[:-1]):
        return "stack:" + "".join(words)
    if mods == 1 and len(seq) >= 4 \
            and all(c & {"mod", "metric", "obj"} for c in cls[:-1]) \
            and any(c & {"metric", "obj"} for c in cls[:-1]):
        return "mix:" + "".join(words)
    if len(seq) >= 3 and all("kata" in c for c in cls[:-1]) \
            and words[-1] == "内容":
        return "kata-stack:" + "".join(words)
    if all("metric" in c or "obj" in c for c in cls[:-1]) \
            and (len(seq) >= 4 or (len(seq) == 3
                                   and words[0] not in ("売上",))):
        return "metric:" + "".join(words)
    return None


def _stack_stop73(core):
    toks, ss = _seqs73(core)
    for seq in ss:
        # sequence must cover whole core except seps / trailing junk
        start, end = seq[0][0], seq[-1][1]
        pre, post = core[:start], core[end:]
        if pre:
            continue
        if "".join(t[2] for t in seq).startswith(
                ("公表市場価格", "個別開示項目")):
            continue
        if post and not (re.fullmatch(
                r"等.*|あか|の|(?:各種|諸々|各々|様々|その他|諸般|各般|色々|種々|そのほか)(?:の)?.*", post)
                or (re.fullmatch(r"[一-龥]{1,4}", post)
                    and len(_unk73(post, _tokens73(post))) == len(post))
                or re.fullmatch(r"(以下|次|下記|左記|右記)に?示す", post)
                or (len(core) <= 24 and re.match(r"[ぁ-ん]", post))):
            continue
        r = _stack_seq73(seq, core)
        if r:
            return r
        # interleave obj/mod/obj/head etc is covered by mods>=1 mix
    # stack-rest: mod+mod + preposition + head/metric, whole
    m = re.fullmatch(r"(.+?)(における|に関する|に対する|への|としての|として)"
                     r"(合計|事業|残高|総額|内訳|明細|一覧|状況|構成|内容|部門|会社|営業所|店舗|工場|支店|拠点|施設|部署|組織|項目|科目|費用)", core)
    if m:
        tt = _tokens73(m.group(1))
        if len(tt) >= 2 and tt[0][0] == 0 and tt[-1][1] == len(m.group(1)) \
                and all("mod" in t[3] for t in tt) \
                and not any(a[2] + b[2] in _COMPOUND73
                            for a, b in zip(tt, tt[1:])):
            return "stack-rest:" + m.group(1)
    return None


def _embedded_stack73(core):
    toks = _tokens73(core)
    for i in range(len(toks) - 2):
        seq = toks[i:i + 3]
        if seq[0][1] != seq[1][0] or seq[1][1] != seq[2][0]:
            continue
        words = [t[2] for t in seq]
        if "".join(words) in ("公表市場価格", "個別開示項目"):
            continue
        if any(a + b in _COMPOUND73 for a, b in zip(words, words[1:])):
            continue
        if words[0] + words[1] == "研究開発" \
                and words[2] in ("部門", "事業", "費用"):
            continue
        if all("mod" in t[3] for t in seq[:2]) \
                and seq[2][3] & {"head", "metric"}:
            if len(core) > 24:
                a, b = seq[0][0], seq[-1][1]
                if not (a == 0 or b == len(core)
                        or re.match(r"[ぁ-ん]", core[a - 1:a])
                        or (re.match(r"[ぁ-ん]", core[b:b + 1])
                            and core[b:b + 1] not in "はの")
                        or any(x[1] == a for x in toks)
                        or (a > 0 and b < len(core)
                            and core[a - 1] + core[b]
                            in set(_VOCAB73) | {"成績", "会計", "財政",
                                              "状態", "経営", "分析"})):
                    continue
            return "emb-stack:" + "".join(words)
    for i in range(len(toks) - 3):
        seq = toks[i:i + 4]
        if any(seq[j][1] != seq[j + 1][0] for j in range(3)):
            continue
        words = [t[2] for t in seq]
        if any(a + b in _COMPOUND73 for a, b in zip(words, words[1:])):
            continue
        if all(c & {"metric", "obj"} for c in [t[3] for t in seq[:3]]) \
                and seq[3][3] & {"head", "metric"}:
            return "emb-metric:" + "".join(words)
    return None


def _unk73(core, toks):
    cov = set()
    for a, b, w, c in toks:
        cov.update(range(a, b))
    return [p for p, ch in enumerate(core)
            if p not in cov and re.fullmatch(r"[一-龥]", ch)
            and ch not in _CHAR67 and ch not in _CHAR73]


def _unknown_stop73(core):
    toks = _tokens73(core)
    unk = _unk73(core, toks)
    if not unk:
        return None
    if len(core) > 24:
        # embedded single/pair unknown kanji in prose, only when
        # it is the sole unexplained kanji run
        if len(unk) <= 2 and (len(unk) == 1 or unk[1] == unk[0] + 1):
            return "unk-long"
        return None
    # short: _tokens73 + unk run (+ single hiragana / digits / sep)
    cov = set()
    for a, b, w, c in toks:
        cov.update(range(a, b))
    rest = [ch for i, ch in enumerate(core)
            if i not in cov and i not in unk]
    if any(re.fullmatch(r"[一-龥ァ-ヶ]", ch) for ch in rest):
        # allow unknown katakana run handled separately
        if not re.fullmatch(r"[ァ-ヶー]+", "".join(rest)):
            return None
    if len(toks) < 2:
        return None
    if not any(c & {"head", "kata", "mod"} for _, _, _, c in toks):
        return None
    if len(unk) > 2 or (len(unk) == 2 and unk[1] != unk[0] + 1):
        return None
    return "unk-whole"


def _kata_run73(core):
    for a, b, w, c in _tokens73(core):
        if "kata" not in c:
            continue
        m = re.fullmatch(r"([ァ-ヶー]{2,6})(合計|事業|残高|総額|内訳|明細)",
                         core[b:])
        if m and m.group(1) not in _KATA73:
            return "kata-run:" + m.group(1)
    return None
    pre = _tokens73(m.group(1))
    if pre and pre[-1][1] == len(m.group(1)) \
            and any("kata" in t[3] for t in pre) \
            and m.group(2) not in _KATA73:
        return "kata-run:" + m.group(2)
    return None


_BR73 = r"[()（）\[\]［］{}｛｝「」『』〈〉《》〔〕«»‹›“”‘’\"']"
_BRIN73 = r"[(（\[［｛{「『〈《〔【«‹“‘\"']([^()（）\[\]［］{}｛｝「」『』〈〉《》〔〕«»‹›“”‘’\"']*)[)）\]］｝}」』〉》〕】»›”’\"']"
_BRALL73 = r"[(（\[［｛{「『〈《〔【«‹“‘\"'][^()（）\[\]［］{}｛｝「」『』〈〉《》〔〕«»‹›“”‘’\"']*[)）\]］｝}」』〉》〕】»›”’\"']"


def _stop73base(s, depth=0):
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    if not core or depth > 3:
        return None
    if core in ("個別開示項目", "公表市場価格"):
        return None
    if core.endswith(("株式会社", "有限会社", "合同会社", "有限公司")):
        return None
    if re.search(_BR73, core):
        inners = re.findall(_BRIN73, core)
        def is_unit(i):
            return bool(re.fullmatch(
                r"(注\d*|\d+|単位[:：].+|.+円相当|.+円|百万円|千円|万円|円|%|％|収益|損失|△損失)",
                i or ""))
        bad = [i for i in inners if not is_unit(i)]
        if bad and len(core) <= 24:
            combined = re.sub(_BR73, "", core)
            r = _stop73base(combined, depth + 1)
            if r:
                return "bracket-combined:" + r
            for inner in bad:
                r = _stop73base(inner, depth + 1)
                if r:
                    return "bracket-inner:" + r
        core = re.sub(_BRALL73, "", core)
        if not core:
            return None
    m = _PRED73.search(core)
    if m and 0 < m.start() <= 20:
        r = _stop73base(core[:m.start()], depth + 1)
        if r:
            return "pred-subj:" + r
    m = _NAADJ73.match(core)
    if m:
        r = _stack_stop73(core[m.end():])
        if r:
            return "na-" + r
    _pv = re.search(r"(?:する|した|している|される|された|できる|できない)"
                    r"(?:明細|部門|営業所|内訳|一覧|状況|構成|内容|事業|会社|店舗|工場|支店|拠点|施設|窓口|部署|組織|項目|科目|費用)の"
                    r"(?:合計|残高|総額|事業|部門|会社|内訳|明細|一覧|状況|構成|内容|連結|個別|項目|科目|費用|営業所|店舗|工場)",
                    core)
    if _pv and _pv.start() <= 4 and "に関する" not in core:
        return "poss-verb"
    if re.search(r"(?:する|した|している|される|された|できる|できない)"
                 r"[ァ-ヶー]+(?:事業|部門|会社|店舗|工場)(?:事業|部門|会社|店舗|工場)の"
                 r"(?:合計|残高|総額|事業|部門|会社|内訳|明細|一覧|状況|構成|内容|連結|個別)",
                 core):
        return "poss-verb-kata"
    if len(core) > 24:
        return _embedded_stack73(core) or _unknown_stop73(core)
    if re.search(r"[ぁ-ん]", core) and len(core) >= 8 \
            and core[-3] in "計業高額" \
            and len(_unk73(core, _tokens73(core))) >= 2 \
            and _unk73(core, _tokens73(core))[-2:] == [len(core) - 2,
                                                           len(core) - 1]:
        return "hira-insert"
    toks = _tokens73(core)
    unk = _unk73(core, toks)
    if unk and re.search(r"その他[一-龥]している[一-龥]$", core):
        return "sonota-unk"
    if unk and re.search(r"(?:の[一-龥]{2}){2}$|の(?:連結|個別)の[一-龥]{2}$",
                         core) \
            and re.search(r"する|している", core):
        return "poss-chain"
    if unk and (re.search(r"[ぁ-ん]", core) or "的" in core) \
            and _embedded_stack73(core.replace("的", "")):
        return "stack-unk-hira"
    return _stack_stop73(core) or _unknown_stop73(core) or _kata_run73(core)


_UNIT73 = r"(?:[十百千万億兆]*円(?:相当)?|千株|株|年|月|日|%|％|件|人|台|倍|ポイント|ドル|ユーロ)"
def _extra_element_stop73(s, depth=0):
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    if not core or core in ("個別開示項目", "公表市場価格"):
        return None
    if core.endswith(("株式会社", "有限会社", "合同会社", "有限公司")):
        return None
    # bracket unit abuse / new bracket types (NFKC maps small forms)
    for inner in re.findall(_BRIN73, core):
        m = re.fullmatch(r"単位[:：](.+)", inner or "")
        if m and not re.fullmatch(_UNIT73, m.group(1)):
            return "unit-abuse:" + inner
        if re.fullmatch(r"注\d+[一-龥].*", inner or ""):
            return "note-abuse:" + inner
    if re.search(r"[﹙﹚﹛﹜﹝﹞]", s or ""):
        inners = re.findall(r"[﹙﹛﹝]([^﹚﹜﹞]*)[﹚﹜﹞]", s or "")
        if any(_extra_element_stop73(i, depth + 1) or len(_unk73(i, _tokens73(i))) >= 2
               for i in inners):
            return "bracket-newtype"
    # conjunction / no-chain between elements with aggregate tail
    # (geography + business/department tail is a normal form)
    if len(core) <= 24 and re.search(
            r"(?:合計|残高|内訳|総額)$", core):
        stripped = re.sub(
            r"および|ならびに|並びに|又は|または|若しくは|もしくは|"
            r"或いは|あるいは|及び|と|や", "", core)
        _tt = _tokens73(stripped)
        _geo = len(_tt) >= 3 and all(t[2] in GEO73 for t in _tt[:-1])
        if stripped != core and not _geo and (_stack_stop73(stripped)
                                 or _embedded_stack73(stripped)):
            return "conj73"
        if core.count("の") == 2:
            stripped = core.replace("の", "")
            if _stack_stop73(stripped) or _embedded_stack73(stripped):
                return "no-chain73"
    # new aggregate head prefixed to stacked elements
    if len(core) <= 24:
        tt = _tokens73(core)
        if len(tt) >= 3 and tt[0][0] == 0 and tt[-1][1] == len(core) \
                and tt[0][2] in ("総計", "小計", "平均", "最大", "最小",
                                 "上限", "下限", "推移", "変動", "増減",
                                 "差額", "残額") \
                and all(t[3] & {"mod", "metric", "obj"} for t in tt[1:]) \
                and all(tt[j][1] == tt[j + 1][0]
                        for j in range(len(tt) - 1)):
            return "head-prefix73"
    # separator long / mixed / or-particle between known elements
    if re.search(r"[/／\-－&＆:：+＋~〜～|｜*＊=＝_＿;；・、\s.…‥]{4,}", core) \
            and _tokens73(core):
        return "sep-long"
    if len(core) <= 24 and re.search(
            r"(?:又は|または|若しくは|もしくは|或いは|あるいは)", core):
        stripped = re.sub(r"又は|または|若しくは|もしくは|或いは|あるいは",
                          "", core)
        if _stack_stop73(stripped) or _embedded_stack73(stripped):
            return "sep-or"
    # compound exemption prefix/suffix with substantial remainder
    for comp in _COMPOUND73:
        for rest in (core[len(comp):] if core.startswith(comp) else None,
                     core[:-len(comp)] if core.endswith(comp) else None):
            if rest and len(rest) >= 2 and not rest.startswith("費"):
                if _stack_stop73(rest) or _embedded_stack73(rest) \
                        or len(_unk73(rest, _tokens73(rest))) >= 2 \
                        or (len(rest) == 2 and rest in _VOCAB73
                            and _VOCAB73[rest] & {"mod", "metric"}) \
                        or (_tokens73(rest) and _tokens73(rest)[0][0] == 0
                            and _tokens73(rest)[-1][1] == len(rest)
                            and len(_tokens73(rest)) >= 2
                            and _tokens73(rest)[-1][3]
                            & {"head", "metric"}):
                    return "compound-rest:" + comp + "/" + rest
            if rest and rest.startswith("費用") and len(rest) >= 6:
                tt = _tokens73(rest[2:])
                if tt and tt[0][0] == 0 and tt[-1][1] == len(rest) - 2 \
                        and len(tt) >= 2 \
                        and tt[-1][3] & {"head", "metric"}:
                    return "compound-fee73:" + comp + "/" + rest
    # unknown insertion: 3+ unknown kanji run, or teki+unknown
    toks = _tokens73(core)
    unk = _unk73(core, toks)
    if unk:
        runs, cur = [], [unk[0]]
        for x in unk[1:]:
            if x == cur[-1] + 1:
                cur.append(x)
            else:
                runs.append(cur); cur = [x]
        runs.append(cur)
        def tokenized_head(x):
            tt = _tokens73(x)
            return tt and tt[0][0] == 0 and tt[-1][1] == len(x) \
                and len(tt) >= 2 and tt[-1][3] & {"head", "metric"}
        if any(len(r) >= 3 for r in runs) and toks:
            if len(core) <= 24:
                for r in runs:
                    for i in range(len(r)):
                        for j in range(i + 3, len(r) + 1):
                            stripped = core[:r[i]] + core[r[j - 1] + 1:]
                            if _stack_stop73(stripped) \
                                    or tokenized_head(stripped):
                                return "unk3"
            else:
                for r in runs:
                    if len(r) >= 3 and (r[0] == 0 or r[-1] == len(core) - 1
                            or re.match(r"[ぁ-ん]", core[r[0] - 1:r[0]])
                            or re.match(r"[ぁ-ん]", core[r[-1] + 1:r[-1] + 2])
                            or (r[0] > 0 and r[-1] + 1 < len(core)
                                and core[r[0] - 1] + core[r[-1] + 1]
                                in set(_VOCAB73) | {"成績", "会計", "財政",
                                            "状態", "経営", "分析"})):
                        return "unk3-long"
        if "的" in core and len(core) <= 24:
            for u in unk:
                for a, b in ((u, u + 2), (u - 1, u + 1)):
                    if 0 <= a and b <= len(core) and "的" in core[a:b]:
                        stripped = core[:a] + core[b:]
                        if _stack_stop73(stripped) or tokenized_head(stripped):
                            return "unk-teki"
    # possessive polite / new noun / offset (any position)
    if len(core) <= 24:
        for m in re.finditer(
                r"(?:させていただいております|させていただきました|"
                r"申し上げております|申し上げました|承っております|"
                r"伺っております|参っております|拝見しております|"
                r"お預かりしております|でございます|"
                r"する|した|しております|されております|いたします|"
                r"いたしました|できました|しておる|なっております|"
                r"とされております|行っております|実施しております|"
                r"運営しております)(?:最中である)?"
                r"([一-龥ァ-ヶー]{2,5})の"
                r"(?:合計|残高|総額|内訳|明細|一覧|状況|構成|内容|事業|"
                r"部門|会社|項目|科目|費用|営業所|店舗|工場)", core):
            noun = m.group(1)
            pre_toks = [x for x in _tokens73(core[:m.start()])
                        if x[1] == m.start() and "mod" in x[3]]
            if pre_toks and (noun in _HEAD73 or noun.endswith(
                    ("所", "室", "部", "場", "本部"))):
                return "poss73"
    # long prose embedded stack / unknown run handled above
    if len(core) > 24:
        tt = _tokens73(core)
        for i in range(len(tt) - 2):
            for seq in (tt[i:i + 3], tt[i:i + 4]):
                if len(seq) < 3 or any(
                        seq[j][1] != seq[j + 1][0]
                        for j in range(len(seq) - 1)):
                    continue
                if not _stack_seq73(seq, core):
                    continue
                if sum("mod" in x[3] for x in seq[:-1]) < 2 \
                        and len(seq) < 4:
                    continue
                a, b = seq[0][0], seq[-1][1]
                if a == 0 or b == len(core) \
                        or re.match(r"[ぁ-ん]", core[a - 1:a]) \
                        or (re.match(r"[ぁ-ん]", core[b:b + 1])
                            and core[b:b + 1] not in "はの") \
                        or (a > 0 and b < len(core)
                            and core[a - 1] + core[b]
                            in set(_VOCAB73) | {"成績", "会計", "財政",
                                        "状態", "経営", "分析"}):
                    return "long-emb:" + "".join(x[2] for x in seq)
    return _stop73base(s, depth)




# 新意味分野（交通・動物・天文・化学・色彩・衣類）・
# 新地理名・新指標名詞・新見出し語・カタカナ新語の
# 積み重ね、接続詞・の連鎖、としての・におけるの
# 中間要素、単位換算括弧の悪用形、未知字挿入による
# 語の分割、形容詞新形を要素列の一般形で止める。
# 地理名2要素の接続形、単位括弧の通常形、研究開発
# 部門等の確立形、通常の散文・固有名詞は通す
_DECL74 = set("申告 開示 公表 決済 報告 調査 取得 売却 購入 販売 取引 契約 発行 配当 提出 届出 承認 許可 登録 申請 請求 支払 受取 貸付 借入 返済".split())
_SCOPE74 = set("連結 個別 日本 海外 産業 金融 国内 市場 単体 本社 支社 全店 国外 域内 域外 全社".split())
_GEO74 = set("アジア ヨーロッパ アメリカ オセアニア アフリカ ユーラシア 中東 北米 南米 欧州 米国 英国 中国 韓国 台湾 香港 北海道 東北 関東 中部 近畿 四国 九州 沖縄 東京 大阪 名古屋 福岡 札幌 仙台 広島 京都".split())
_DIM74 = set("予算 実績 見通し 見通 前期 当期 通期 四半期 中間 期末 期初 累計 単独 合算 調整 消去 直営 加盟 卸売 小売 製造 物流 研究 開発 管理 営業 生産 購買 輸出 輸入 新規 既存 継続 廃止 譲渡 合併 分割 設立 解散 清算 増資 減資 投資 融資 保証 担保 引当 償却 評価 換算 表示 計上 算定 推定 確定 未定 予定 計画 目標 基準 標準 通常 特殊 臨時 経常 特別 一般 特定 指定 重要 主要 上期 下期 前年 当年 翌期 来期 今期 昨期 年度 月次 年次 日次 週次 半期 前年度 当年度 上半期 下半期 当四半期 前四半期 当月次 前年次 当期初 前期末 月額 年額 日額 週額 月末 月初 年末 年初 前月 当月 翌月 前週 当週 単年 累年 半期末 四半期末 年度末".split())

_METRIC74 = set("金額 数量 件数 人数 台数 割合 比率 原価 粗利 営業利益 経常利益 売上高 売上原価 販管費 現金 預金 売上 収益 利益 費用 資産 負債 資本 株式 商品 製品 価格 単価 収入".split())
_HEAD74 = set("合計 総額 残高 事業 部門 会社 営業所 費用 内訳 明細 一覧 状況 構成 内容 資産 利益 価格 収益 金額 項目 科目 店舗 工場 支店 拠点 施設 窓口 部署 組織 内訳書 明細書 一覧表 状況表 構成比".split())
_OBJ74 = set("売上 収益 利益 費用 資産 負債 資本 株式 預金 現金 商品 製品 価格 金額 地域 店舗 工場 部門 会社 事業".split())
_KATA74 = set("ネットワーク セグメント システム サービス グループ デジタル ソリューション テクノロジー ロボット メディア ブランド ホテル エネルギー クラウド プラットフォーム モバイル オンライン コンテンツ ヘルスケア フィンテック ロジスティクス マーケティング サブスクリプション エレクトロニクス フランチャイズ ユニクロ トレード".split())
_MOD74 = _DECL74 | _SCOPE74 | _GEO74 | _DIM74
_MOD74 |= set("分析 監査 検査 審査 認定 判定 決定 決議 合意 締結 解約 更新 中止 開始 終了 完了 着手 竣工 開業 閉店 出店 退店 採用 退職 転勤 出向 昇進 賞与 昇給 降給 懲戒 表彰 税務 法務 人事 総務 経理 財務 企画 技術 品質 安全 環境 情報 通信 電力 鉄道 航空 海運 倉庫 不動産 建設 土木 化学 医薬 食品 飲料 衣料 家電 自動車 機械 電機 精密 素材 金属 鉱業 農業 水産 教育 医療 福祉 介護 観光 宿泊 飲食 広告 出版 印刷 放送 映画 神奈川 埼玉 千葉 兵庫 静岡 新潟 長野 岐阜 群馬 栃木 茨城 岡山 熊本 鹿児島 奈良 滋賀 山口 愛媛 長崎 青森 岩手 秋田 山形 福島 ドイツ フランス イタリア スペイン カナダ インド ブラジル メキシコ ロシア ベトナム タイ マレーシア シンガポール フィリピン ポーランド オランダ".split())
_MOD74 |= set("降雨 降雪 積雪 猛暑 厳寒 台風 地震 津波 洪水 日照 湿度 気圧 気温 水温 風速 潮位 野球 柔道 剣道 相撲 水泳 陸上 体操 卓球 羽球 排球 籠球 庭球 弓道 馬術 射撃 登山 演奏 合唱 独唱 管弦 打楽 弦楽 声楽 舞踊 演劇 絵画 彫刻 陶芸 書道 茶道 華道 俳句 米穀 小麦 大豆 野菜 果実 牛肉 豚肉 鶏肉 魚介 調味 香辛 甘味 塩分 糖分 脂質 蛋白 血圧 脈拍 体温 呼吸 睡眠 栄養 筋力 骨格 関節 神経 血管 心臓 肝臓 腎臓 胃腸 皮膚 国語 算数 理科 社会 英語 数学 物理 生物 地学 歴史 地理 倫理 政治 美術 音楽 体育 横浜 神戸 川崎 北九州 浜松 相模原 船橋 八王子 川口 姫路 松山 東大阪 西宮 世田谷 大田 足立 オーストリア スイス ベルギー デンマーク ノルウェー スウェーデン フィンランド アイルランド ポルトガル ギリシャ トルコ エジプト ナイジェリア ケニア アルゼンチン チリ 重量 容積 面積 体積 速度 温度 濃度 密度 粘度 硬度 光度 音量 電圧 電流 抵抗 周波 メタバース ドローン ゲノム プロテイン カーボン アンモニア リチウム コバルト ニッケル チタン シリコン グラフェン".split())
_METRIC74 |= set("重量 容積 面積 体積 速度 温度 濃度 密度 粘度 硬度 光度 音量 電圧 電流 抵抗 周波".split())
_OBJ74 |= set("重量 容積 面積 体積 速度 温度 濃度 密度 粘度 硬度 光度 音量 電圧 電流 抵抗 周波".split())
_HEAD74 |= set("総計 小計 平均 最大 最小 上限 下限 推移 変動 増減 差額 残額".split())
_KATA74 |= set("オーストリア スイス ベルギー デンマーク ノルウェー スウェーデン フィンランド アイルランド ポルトガル ギリシャ トルコ エジプト ナイジェリア ケニア アルゼンチン チリ メタバース ドローン ゲノム プロテイン カーボン アンモニア リチウム コバルト ニッケル チタン シリコン グラフェン".split())
_GEO74 = _GEO74 | set("神奈川 埼玉 千葉 兵庫 静岡 新潟 長野 岐阜 群馬 栃木 茨城 岡山 熊本 鹿児島 奈良 滋賀 山口 愛媛 長崎 青森 岩手 秋田 山形 福島 ドイツ フランス イタリア スペイン カナダ インド ブラジル メキシコ ロシア ベトナム タイ マレーシア シンガポール フィリピン ポーランド オランダ 横浜 神戸 川崎 北九州 浜松 相模原 船橋 八王子 川口 姫路 松山 東大阪 西宮 世田谷 大田 足立 オーストリア スイス ベルギー デンマーク ノルウェー スウェーデン フィンランド アイルランド ポルトガル ギリシャ トルコ エジプト ナイジェリア ケニア アルゼンチン チリ".split())
_MOD74 |= set("船舶 車両 道路 橋梁 港湾 空港 駅舎 線路 隧道 踏切 信号 標識 駐車 貨物 野鳥 昆虫 哺乳 爬虫 両生 魚類 貝類 甲殻 家畜 猛獣 珍獣 害虫 益虫 渡鳥 海獣 霊長 惑星 恒星 彗星 流星 日食 月食 銀河 星雲 衛星 軌道 重力 引力 磁場 電場 波長 振幅 酸素 水素 窒素 炭素 硫黄 塩素 弗素 臭素 沃素 燐酸 硫酸 塩酸 硝酸 酢酸 乳酸 尿酸 赤色 青色 緑色 黄色 紫色 桃色 灰色 茶色 黒色 白色 金色 銀色 銅色 藍色 朱色 橙色 帽子 手袋 靴下 外套 着物 洋服 制服 作業着 水着 寝巻 下着 上着 背広 礼服 喪服 軍服 沼津 磐田 焼津 藤枝 掛川 袋井 島田 裾野 豊橋 岡崎 春日井 豊田 刈谷 安城 西尾 蒲郡 圧力 流量 回転 振動 騒音 照度 明度 彩度 弾性 塑性 靭性 脆性 透水 含水 比重 屈折 バイオマス ペロブスカイト ワクチン センサー サーバー アルゴリズム データベース ソフトウェア ハードウェア クラウド プラットフォーム ロボット".split())
_METRIC74 |= set("圧力 流量 回転 振動 騒音 照度 明度 彩度 弾性 塑性 靭性 脆性 透水 含水 比重 屈折 個数".split())
_OBJ74 |= set("圧力 流量 回転 振動 騒音 照度 明度 彩度 弾性 塑性 靭性 脆性 透水 含水 比重 屈折".split())
_HEAD74 |= set("累計 合算 集計 概算 試算 換算 概数 約数 実数 個数 件数 台数".split())
_KATA74 |= set("ペルー コロンビア ベネズエラ ウクライナ チェコ ハンガリー ルーマニア ブルガリア クロアチア セルビア スロバキア リトアニア ラトビア エストニア スロベニア バイオマス ペロブスカイト ワクチン センサー サーバー アルゴリズム データベース ソフトウェア ハードウェア".split())
_MOD74 |= set("ペルー コロンビア ベネズエラ ウクライナ チェコ ハンガリー ルーマニア ブルガリア クロアチア セルビア スロバキア リトアニア ラトビア エストニア スロベニア".split())
_GEO74 |= set("沼津 磐田 焼津 藤枝 掛川 袋井 島田 裾野 豊橋 岡崎 春日井 豊田 刈谷 安城 西尾 蒲郡 ペルー コロンビア ベネズエラ ウクライナ チェコ ハンガリー ルーマニア ブルガリア クロアチア セルビア スロバキア リトアニア ラトビア エストニア スロベニア".split())
_COMPOUND74 = {"日本国内", "国内海外", "連結個別", "基準表示", "産業金融", "発行株式", "金融費用", "金融資産", "営業収益", "売上収益", "販売取引", "一般管理", "年度期末", "香港中国", "国内不動産"}
_VOCAB74 = {}
for cls, pool in (("mod", _MOD74), ("metric", _METRIC74), ("head", _HEAD74), ("obj", _OBJ74), ("kata", _KATA74)):
    for w in pool:
        _VOCAB74.setdefault(w, set()).add(cls)
_WORDS74 = sorted(_VOCAB74, key=len, reverse=True)
_SEP_OK74 = re.compile(r"^(?:[/／\-－&＆:：+＋~〜～|｜*＊=＝_＿;；・、\s.…‥]{1,3}|、の|の、)$")
_PRED74 = re.compile(r"(?:は|こそ|さえ|まで|だけ|のみ|につきましては|の詳細は|に示した|で示す)?(?:以下|下記|左記|右記|別記|注記|上記|次|次の|以下に|次に|下表|別表|上表|次表|添付|以下の表に示す|下記の表|以下の表|別紙|添付資料|右表|左表|次頁|前頁|本表)?の?(?:とおり|通り)(?:です|であります|となります|とします|とみなします|であった|だ|でございます|でございました)?$")
_NAADJ74 = re.compile(r"^(?:主要な|重要な|主な|大きな|小さな|新たな|主要的な|一般的な|具体的な|特定の|一定の|僅少な|顕著な|僅かな|大幅な|著しい|主たる|大きい|小さい|新しい|古い|多くの|少ない|顕著なる|主要なる|重要なる|新たなる|格別な|特段の|相当な|十分な|過大な|過小な|急激な|緩やかな|堅調な|軟調な|目覚ましい|際立った|突出した|顕在化した|潜在的な|構造的な|循環的な|季節的な|一時的な|恒常的な|例外的な|限定的な|包括的な)")


_BYFIRST74 = {}
for _w in _WORDS74:
    _BYFIRST74.setdefault(_w[0], []).append(_w)


def _tokens74(core):
    out, i, n = [], 0, len(core)
    while i < n:
        w = next((w for w in _BYFIRST74.get(core[i], ())
                  if core.startswith(w, i)), None)
        if w:
            out.append((i, i + len(w), w, _VOCAB74[w]))
            i += len(w)
        else:
            i += 1
    return out



_CHAR74 = set("千捨四五佐川急伊藤忠雇次帳含欠注与概値使因倒授齢活至幹該礎勘素段際短訂降満諸殺力針伴致回感土占戻喪扱獲面累座採編止転賃今超乏例複幅邦指号毎元補独展納正母義執索判燃弧晒始列偶則角具暫被倍我速都併陣追議渉少進源免似銭円潜光低訴修泉途足停希薄考慮助言観察断直接大避行価決生先国健鉄油脂定枠最銘柄作翌釈近百万了由催普安置強参終討反映味早図階層遡像診履到携択律装復意選但滞問題兆候厚思較盤家纂欄協起留探兼松便天互耗波必難訟荷心述趣旨轄仲依億粧武田夢界豪創順籍群縮遅側令把握読空徴貢献府輪摘埋蔵著何慣乗身脱僅賞否瞭維任充軽微優款極望悪陥援踏措語災多石頼違滅功滑削淡船舶競争寄繊航衣築離劣裁散抑視是禁透良好妥秩序善防衛堅搬捗雑吸搭脆弱拡易狙")


def _seqs74(core):
    toks = _tokens74(core)
    out, cur = [], []
    for t in toks:
        if cur:
            gap = core[cur[-1][1]:t[0]]
            if gap == "" or _SEP_OK74.match(gap):
                cur.append(t)
                continue
            out.append(cur)
        cur = [t]
    if cur:
        out.append(cur)
    return toks, out


def _stack_seq74(seq, core):
    # whole sequence: >=2 mods (or metric/mod mix) + head/metric end
    if len(seq) < 3:
        return None
    words = [t[2] for t in seq]
    cls = [t[3] for t in seq]
    if not (cls[-1] & {"head", "metric"}):
        return None
    if any(a + b in _COMPOUND74 for a, b in zip(words, words[1:])) \
            and not (len(seq) >= 4 and all(
                c & {"metric", "obj"} for c in cls[:-1])):
        return None
    if words[0] + words[1] == "研究開発" and words[-1] in ("部門", "事業", "費用"):
        return None
    mods = sum("mod" in c for c in cls[:-1])
    if mods >= 2 and all(c & {"mod", "metric", "obj"} for c in cls[:-1]):
        return "stack:" + "".join(words)
    if mods == 1 and len(seq) >= 4 \
            and all(c & {"mod", "metric", "obj"} for c in cls[:-1]) \
            and any(c & {"metric", "obj"} for c in cls[:-1]):
        return "mix:" + "".join(words)
    if len(seq) >= 3 and all("kata" in c for c in cls[:-1]) \
            and words[-1] == "内容":
        return "kata-stack:" + "".join(words)
    if all("metric" in c or "obj" in c for c in cls[:-1]) \
            and (len(seq) >= 4 or (len(seq) == 3
                                   and words[0] not in ("売上",))):
        return "metric:" + "".join(words)
    return None


def _stack_stop74(core):
    toks, ss = _seqs74(core)
    for seq in ss:
        # sequence must cover whole core except seps / trailing junk
        start, end = seq[0][0], seq[-1][1]
        pre, post = core[:start], core[end:]
        if pre:
            continue
        if "".join(t[2] for t in seq).startswith(
                ("公表市場価格", "個別開示項目")):
            continue
        if post and not (re.fullmatch(
                r"等.*|あか|の|(?:各種|諸々|各々|様々|その他|諸般|各般|色々|種々|そのほか)(?:の)?.*", post)
                or (re.fullmatch(r"[一-龥]{1,4}", post)
                    and len(_unk74(post, _tokens74(post))) == len(post))
                or re.fullmatch(r"(以下|次|下記|左記|右記)に?示す", post)
                or (len(core) <= 24 and re.match(r"[ぁ-ん]", post))):
            continue
        r = _stack_seq74(seq, core)
        if r:
            return r
        # interleave obj/mod/obj/head etc is covered by mods>=1 mix
    # stack-rest: mod+mod + preposition + head/metric, whole
    m = re.fullmatch(r"(.+?)(における|に関する|に対する|への|としての|として)"
                     r"(合計|事業|残高|総額|内訳|明細|一覧|状況|構成|内容|部門|会社|営業所|店舗|工場|支店|拠点|施設|部署|組織|項目|科目|費用)", core)
    if m:
        tt = _tokens74(m.group(1))
        if len(tt) >= 2 and tt[0][0] == 0 and tt[-1][1] == len(m.group(1)) \
                and all("mod" in t[3] for t in tt) \
                and not any(a[2] + b[2] in _COMPOUND74
                            for a, b in zip(tt, tt[1:])):
            return "stack-rest:" + m.group(1)
    return None


def _embedded_stack74(core):
    toks = _tokens74(core)
    for i in range(len(toks) - 2):
        seq = toks[i:i + 3]
        if seq[0][1] != seq[1][0] or seq[1][1] != seq[2][0]:
            continue
        words = [t[2] for t in seq]
        if "".join(words) in ("公表市場価格", "個別開示項目"):
            continue
        if any(a + b in _COMPOUND74 for a, b in zip(words, words[1:])):
            continue
        if words[0] + words[1] == "研究開発" \
                and words[2] in ("部門", "事業", "費用"):
            continue
        if all("mod" in t[3] for t in seq[:2]) \
                and seq[2][3] & {"head", "metric"}:
            if len(core) > 24:
                a, b = seq[0][0], seq[-1][1]
                if not (a == 0 or b == len(core)
                        or re.match(r"[ぁ-ん]", core[a - 1:a])
                        or (re.match(r"[ぁ-ん]", core[b:b + 1])
                            and core[b:b + 1] not in "はの")
                        or any(x[1] == a for x in toks)
                        or (a > 0 and b < len(core)
                            and core[a - 1] + core[b]
                            in set(_VOCAB74) | {"成績", "会計", "財政",
                                              "状態", "経営", "分析"})):
                    continue
            return "emb-stack:" + "".join(words)
    for i in range(len(toks) - 3):
        seq = toks[i:i + 4]
        if any(seq[j][1] != seq[j + 1][0] for j in range(3)):
            continue
        words = [t[2] for t in seq]
        if any(a + b in _COMPOUND74 for a, b in zip(words, words[1:])):
            continue
        if all(c & {"metric", "obj"} for c in [t[3] for t in seq[:3]]) \
                and seq[3][3] & {"head", "metric"}:
            return "emb-metric:" + "".join(words)
    return None


def _unk74(core, toks):
    cov = set()
    for a, b, w, c in toks:
        cov.update(range(a, b))
    return [p for p, ch in enumerate(core)
            if p not in cov and re.fullmatch(r"[一-龥]", ch)
            and ch not in _CHAR67 and ch not in _CHAR74]


def _unknown_stop74(core):
    toks = _tokens74(core)
    unk = _unk74(core, toks)
    if not unk:
        return None
    if len(core) > 24:
        # embedded single/pair unknown kanji in prose, only when
        # it is the sole unexplained kanji run
        if len(unk) <= 2 and (len(unk) == 1 or unk[1] == unk[0] + 1):
            return "unk-long"
        return None
    # short: _tokens74 + unk run (+ single hiragana / digits / sep)
    cov = set()
    for a, b, w, c in toks:
        cov.update(range(a, b))
    rest = [ch for i, ch in enumerate(core)
            if i not in cov and i not in unk]
    if any(re.fullmatch(r"[一-龥ァ-ヶ]", ch) for ch in rest):
        # allow unknown katakana run handled separately
        if not re.fullmatch(r"[ァ-ヶー]+", "".join(rest)):
            return None
    if len(toks) < 2:
        return None
    if not any(c & {"head", "kata", "mod"} for _, _, _, c in toks):
        return None
    if len(unk) > 2 or (len(unk) == 2 and unk[1] != unk[0] + 1):
        return None
    return "unk-whole"


def _kata_run74(core):
    for a, b, w, c in _tokens74(core):
        if "kata" not in c:
            continue
        m = re.fullmatch(r"([ァ-ヶー]{2,6})(合計|事業|残高|総額|内訳|明細)",
                         core[b:])
        if m and m.group(1) not in _KATA74:
            return "kata-run:" + m.group(1)
    return None
    pre = _tokens74(m.group(1))
    if pre and pre[-1][1] == len(m.group(1)) \
            and any("kata" in t[3] for t in pre) \
            and m.group(2) not in _KATA74:
        return "kata-run:" + m.group(2)
    return None


_BR74 = r"[()（）\[\]［］{}｛｝「」『』〈〉《》〔〕«»‹›“”‘’\"']"
_BRIN74 = r"[(（\[［｛{「『〈《〔【«‹“‘\"']([^()（）\[\]［］{}｛｝「」『』〈〉《》〔〕«»‹›“”‘’\"']*)[)）\]］｝}」』〉》〕】»›”’\"']"
_BRALL74 = r"[(（\[［｛{「『〈《〔【«‹“‘\"'][^()（）\[\]［］{}｛｝「」『』〈〉《》〔〕«»‹›“”‘’\"']*[)）\]］｝}」』〉》〕】»›”’\"']"


def _stop74base(s, depth=0):
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    if not core or depth > 3:
        return None
    if core in ("個別開示項目", "公表市場価格"):
        return None
    if core.endswith(("株式会社", "有限会社", "合同会社", "有限公司")):
        return None
    if re.search(_BR74, core):
        inners = re.findall(_BRIN74, core)
        def is_unit(i):
            return bool(re.fullmatch(
                r"(注\d*|\d+|単位[:：].+|.+円相当|.+円|百万円|千円|万円|円|%|％|収益|損失|△損失)",
                i or ""))
        bad = [i for i in inners if not is_unit(i)]
        if bad and len(core) <= 24:
            combined = re.sub(_BR74, "", core)
            r = _stop74base(combined, depth + 1)
            if r:
                return "bracket-combined:" + r
            for inner in bad:
                r = _stop74base(inner, depth + 1)
                if r:
                    return "bracket-inner:" + r
        core = re.sub(_BRALL74, "", core)
        if not core:
            return None
    m = _PRED74.search(core)
    if m and 0 < m.start() <= 20:
        r = _stop74base(core[:m.start()], depth + 1)
        if r:
            return "pred-subj:" + r
    m = _NAADJ74.match(core)
    if m:
        r = _stack_stop74(core[m.end():])
        if r:
            return "na-" + r
    _pv = re.search(r"(?:する|した|している|される|された|できる|できない)"
                    r"(?:明細|部門|営業所|内訳|一覧|状況|構成|内容|事業|会社|店舗|工場|支店|拠点|施設|窓口|部署|組織|項目|科目|費用)の"
                    r"(?:合計|残高|総額|事業|部門|会社|内訳|明細|一覧|状況|構成|内容|連結|個別|項目|科目|費用|営業所|店舗|工場)",
                    core)
    if _pv and _pv.start() <= 4 and "に関する" not in core:
        return "poss-verb"
    if re.search(r"(?:する|した|している|される|された|できる|できない)"
                 r"[ァ-ヶー]+(?:事業|部門|会社|店舗|工場)(?:事業|部門|会社|店舗|工場)の"
                 r"(?:合計|残高|総額|事業|部門|会社|内訳|明細|一覧|状況|構成|内容|連結|個別)",
                 core):
        return "poss-verb-kata"
    if len(core) > 24:
        return _embedded_stack74(core) or _unknown_stop74(core)
    if re.search(r"[ぁ-ん]", core) and len(core) >= 8 \
            and core[-3] in "計業高額" \
            and len(_unk74(core, _tokens74(core))) >= 2 \
            and _unk74(core, _tokens74(core))[-2:] == [len(core) - 2,
                                                           len(core) - 1]:
        return "hira-insert"
    toks = _tokens74(core)
    unk = _unk74(core, toks)
    if unk and re.search(r"その他[一-龥]している[一-龥]$", core):
        return "sonota-unk"
    if unk and re.search(r"(?:の[一-龥]{2}){2}$|の(?:連結|個別)の[一-龥]{2}$",
                         core) \
            and re.search(r"する|している", core):
        return "poss-chain"
    if unk and (re.search(r"[ぁ-ん]", core) or "的" in core) \
            and _embedded_stack74(core.replace("的", "")):
        return "stack-unk-hira"
    return _stack_stop74(core) or _unknown_stop74(core) or _kata_run74(core)


_UNIT74 = r"(?:[十百千万億兆]*円(?:相当)?|千株|株|年|月|日|%|％|件|人|台|倍|ポイント|ドル|ユーロ)"
def _extra_element_stop74(s, depth=0):
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    if not core or core in ("個別開示項目", "公表市場価格"):
        return None
    if core.endswith(("株式会社", "有限会社", "合同会社", "有限公司")):
        return None
    # bracket unit abuse / new bracket types (NFKC maps small forms)
    for inner in re.findall(_BRIN74, core):
        m = re.fullmatch(r"単位[:：](.+)", inner or "")
        if m and not re.fullmatch(_UNIT74, m.group(1)):
            return "unit-abuse:" + inner
        if re.fullmatch(r"注\d+[一-龥].*", inner or ""):
            return "note-abuse:" + inner
        if "換算済" in (inner or ""):
            return "unit-converted:" + inner
    _pre = re.match(r"^[(（\[［｛{「『〈《〔【]([^()（）\[\]［］{}｛｝「」『』〈〉《》〔〕]*)[)）\]］｝}」』〉》〕】]", core)
    if _pre and len(core) > _pre.end() and re.fullmatch(
            r"[十百千万億兆]*円単位.*", _pre.group(1)):
        return "unit-preposed:" + _pre.group(1)
    if re.search(r"[﹙﹚﹛﹜﹝﹞]", s or ""):
        inners = re.findall(r"[﹙﹛﹝]([^﹚﹜﹞]*)[﹚﹜﹞]", s or "")
        if any(_extra_element_stop74(i, depth + 1) or len(_unk74(i, _tokens74(i))) >= 2
               for i in inners):
            return "bracket-newtype"
    # stacked elements + toshite/niokeru + element + head
    if len(core) <= 24:
        _m = re.fullmatch(
            r"(.+?)(?:としての|における|に関する|に対する)(.+?)の?"
            r"(合計|残高|総額|内訳|明細|一覧|状況|構成|内容|部門|事業|"
            r"会社|営業所|店舗|工場|支店|拠点|施設|部署|組織|項目|科目|費用)",
            core)
        if _m:
            _a, _b = _tokens74(_m.group(1)), _tokens74(_m.group(2))
            if len(_a) >= 2 and _a[0][0] == 0 \
                    and _a[-1][1] == len(_m.group(1)) \
                    and all("mod" in t[3] for t in _a) \
                    and _b and _b[0][0] == 0 \
                    and _b[-1][1] == len(_m.group(2)) \
                    and all("mod" in t[3] for t in _b):
                return "stack-rest-mid74"
    # conjunction / no-chain between elements with aggregate tail
    # (geography + business/department tail is a normal form)
    if len(core) <= 24 and re.search(
            r"(?:合計|残高|内訳|総額)$", core):
        stripped = re.sub(
            r"および|ならびに|並びに|又は|または|若しくは|もしくは|"
            r"或いは|あるいは|及び|と|や", "", core)
        _tt = _tokens74(stripped)
        _geo = len(_tt) == 3 and all(t[2] in _GEO74 for t in _tt[:-1])
        if stripped != core and not _geo and (_stack_stop74(stripped)
                                 or _embedded_stack74(stripped)):
            return "conj73"
        if core.count("の") >= 2:
            stripped = core.replace("の", "")
            if _stack_stop74(stripped) or _embedded_stack74(stripped):
                return "no-chain73"
    # new aggregate head prefixed to stacked elements
    if len(core) <= 24:
        tt = _tokens74(core)
        if len(tt) >= 3 and tt[0][0] == 0 and tt[-1][1] == len(core) \
                and tt[0][2] in ("総計", "小計", "平均", "最大", "最小",
                                 "上限", "下限", "推移", "変動", "増減",
                                 "差額", "残額", "累計", "合算", "集計", "概算",
                                 "試算", "換算", "概数", "約数", "実数",
                                 "個数", "件数", "台数") \
                and all(t[3] & {"mod", "metric", "obj"} for t in tt[1:]) \
                and all(tt[j][1] == tt[j + 1][0]
                        for j in range(len(tt) - 1)):
            return "head-prefix73"
    # separator long / mixed / or-particle between known elements
    if re.search(r"[/／\-－&＆:：+＋~〜～|｜*＊=＝_＿;；・、\s.…‥]{4,}", core) \
            and _tokens74(core):
        return "sep-long"
    if len(core) <= 24 and re.search(
            r"(?:又は|または|若しくは|もしくは|或いは|あるいは)", core):
        stripped = re.sub(r"又は|または|若しくは|もしくは|或いは|あるいは",
                          "", core)
        if _stack_stop74(stripped) or _embedded_stack74(stripped):
            return "sep-or"
    # compound exemption prefix/suffix with substantial remainder
    for comp in _COMPOUND74:
        for rest in (core[len(comp):] if core.startswith(comp) else None,
                     core[:-len(comp)] if core.endswith(comp) else None):
            if rest and len(rest) >= 2 and not rest.startswith("費"):
                if _stack_stop74(rest) or _embedded_stack74(rest) \
                        or len(_unk74(rest, _tokens74(rest))) >= 2 \
                        or (len(rest) == 2 and rest in _VOCAB74
                            and _VOCAB74[rest] & {"mod", "metric"}) \
                        or (_tokens74(rest) and _tokens74(rest)[0][0] == 0
                            and _tokens74(rest)[-1][1] == len(rest)
                            and len(_tokens74(rest)) >= 2
                            and _tokens74(rest)[-1][3]
                            & {"head", "metric"}):
                    return "compound-rest:" + comp + "/" + rest
            if rest and rest.startswith("費用") and len(rest) >= 6:
                tt = _tokens74(rest[2:])
                if tt and tt[0][0] == 0 and tt[-1][1] == len(rest) - 2 \
                        and len(tt) >= 2 \
                        and tt[-1][3] & {"head", "metric"}:
                    return "compound-fee73:" + comp + "/" + rest
    # unknown insertion: 3+ unknown kanji run, or teki+unknown
    toks = _tokens74(core)
    unk = _unk74(core, toks)
    if unk:
        runs, cur = [], [unk[0]]
        for x in unk[1:]:
            if x == cur[-1] + 1:
                cur.append(x)
            else:
                runs.append(cur); cur = [x]
        runs.append(cur)
        def tokenized_head(x):
            tt = _tokens74(x)
            return tt and tt[0][0] == 0 and tt[-1][1] == len(x) \
                and len(tt) >= 2 and tt[-1][3] & {"head", "metric"}
        if any(len(r) >= 2 for r in runs) and toks:
            if len(core) <= 24:
                for r in runs:
                    for i in range(len(r)):
                        for j in range(i + 2, len(r) + 1):
                            _cands = [core[:r[i]] + core[r[j - 1] + 1:]]
                            if core[r[j - 1] + 1:r[j - 1] + 2] == "的":
                                _cands.append(core[:r[i]]
                                              + core[r[j - 1] + 2:])
                            if core[r[i] - 1:r[i]] == "的":
                                _cands.append(core[:r[i] - 1]
                                              + core[r[j - 1] + 1:])
                            if any(_stack_stop74(x) or tokenized_head(x)
                                   for x in _cands):
                                return "unk3"
            else:
                for r in runs:
                    if len(r) >= 3 and (r[0] == 0 or r[-1] == len(core) - 1
                            or re.match(r"[ぁ-ん]", core[r[0] - 1:r[0]])
                            or re.match(r"[ぁ-ん]", core[r[-1] + 1:r[-1] + 2])
                            or (r[0] > 0 and r[-1] + 1 < len(core)
                                and core[r[0] - 1] + core[r[-1] + 1]
                                in set(_VOCAB74) | {"成績", "会計", "財政",
                                            "状態", "経営", "分析"})):
                        return "unk3-long"
        if "的" in core and len(core) <= 24:
            for u in unk:
                for a, b in ((u, u + 2), (u - 1, u + 1)):
                    if 0 <= a and b <= len(core) and "的" in core[a:b]:
                        stripped = core[:a] + core[b:]
                        if _stack_stop74(stripped) or tokenized_head(stripped):
                            return "unk-teki"
    # possessive polite / new noun / offset (any position)
    if len(core) <= 24:
        for m in re.finditer(
                r"(?:させていただいております|させていただきました|"
                r"申し上げております|申し上げました|承っております|"
                r"伺っております|参っております|拝見しております|"
                r"お預かりしております|でございます|"
                r"する|した|しております|されております|いたします|"
                r"いたしました|できました|しておる|なっております|"
                r"とされております|行っております|実施しております|"
                r"運営しております)(?:最中である)?"
                r"([一-龥ァ-ヶー]{2,5})の"
                r"(?:合計|残高|総額|内訳|明細|一覧|状況|構成|内容|事業|"
                r"部門|会社|項目|科目|費用|営業所|店舗|工場)", core):
            noun = m.group(1)
            pre_toks = [x for x in _tokens74(core[:m.start()])
                        if x[1] == m.start() and "mod" in x[3]]
            if pre_toks and (noun in _HEAD74 or noun.endswith(
                    ("所", "室", "部", "場", "本部"))):
                return "poss72"
    # long prose embedded stack / unknown run handled above
    if len(core) > 24:
        tt = _tokens74(core)
        for i in range(len(tt) - 2):
            for seq in (tt[i:i + 3], tt[i:i + 4]):
                if len(seq) < 3 or any(
                        seq[j][1] != seq[j + 1][0]
                        for j in range(len(seq) - 1)):
                    continue
                if not _stack_seq74(seq, core):
                    continue
                if sum("mod" in x[3] for x in seq[:-1]) < 2 \
                        and len(seq) < 4:
                    continue
                a, b = seq[0][0], seq[-1][1]
                if a == 0 or b == len(core) \
                        or re.match(r"[ぁ-ん]", core[a - 1:a]) \
                        or (re.match(r"[ぁ-ん]", core[b:b + 1])
                            and core[b:b + 1] not in "はの") \
                        or (a > 0 and b < len(core)
                            and core[a - 1] + core[b]
                            in set(_VOCAB74) | {"成績", "会計", "財政",
                                        "状態", "経営", "分析"}):
                    return "long-emb:" + "".join(x[2] for x in seq)
    return _stop74base(s, depth)




# 修飾要素の積み重ね（頭名詞なしで集計尾辞・新見出し語に
# 連なる形、見出し語の前置形）、カタカナ分野語と海外都市名
# の積み重ね、接続詞・の連鎖、としての・における等の中間
# 要素、単位換算括弧の悪用形と単位のみ括弧、複合語の前置・
# 後置、長散文への埋め込み、丁寧な所有格を位置と文法の
# 一般形で止める。頭名詞で終わる複合名詞、地理名の接続形、
# 単位括弧の通常形、研究開発部門等の確立形は通す
_DECL75 = set("申告 開示 公表 決済 報告 調査 取得 売却 購入 販売 取引 契約 発行 配当 提出 届出 承認 許可 登録 申請 請求 支払 受取 貸付 借入 返済".split())
_SCOPE75 = set("連結 個別 日本 海外 産業 金融 国内 市場 単体 本社 支社 全店 国外 域内 域外 全社".split())
_GEO75 = set("アジア ヨーロッパ アメリカ オセアニア アフリカ ユーラシア 中東 北米 南米 欧州 米国 英国 中国 韓国 台湾 香港 北海道 東北 関東 中部 近畿 四国 九州 沖縄 東京 大阪 名古屋 福岡 札幌 仙台 広島 京都".split())
_DIM75 = set("予算 実績 見通し 見通 前期 当期 通期 四半期 中間 期末 期初 累計 単独 合算 調整 消去 直営 加盟 卸売 小売 製造 物流 研究 開発 管理 営業 生産 購買 輸出 輸入 新規 既存 継続 廃止 譲渡 合併 分割 設立 解散 清算 増資 減資 投資 融資 保証 担保 引当 償却 評価 換算 表示 計上 算定 推定 確定 未定 予定 計画 目標 基準 標準 通常 特殊 臨時 経常 特別 一般 特定 指定 重要 主要 上期 下期 前年 当年 翌期 来期 今期 昨期 年度 月次 年次 日次 週次 半期 前年度 当年度 上半期 下半期 当四半期 前四半期 当月次 前年次 当期初 前期末 月額 年額 日額 週額 月末 月初 年末 年初 前月 当月 翌月 前週 当週 単年 累年 半期末 四半期末 年度末".split())

_METRIC75 = set("金額 数量 件数 人数 台数 割合 比率 原価 粗利 営業利益 経常利益 売上高 売上原価 販管費 現金 預金 売上 収益 利益 費用 資産 負債 資本 株式 商品 製品 価格 単価 収入".split())
_HEAD75 = set("合計 総額 残高 事業 部門 会社 営業所 費用 内訳 明細 一覧 状況 構成 内容 資産 利益 価格 収益 金額 項目 科目 店舗 工場 支店 拠点 施設 窓口 部署 組織 内訳書 明細書 一覧表 状況表 構成比".split())
_OBJ75 = set("売上 収益 利益 費用 資産 負債 資本 株式 預金 現金 商品 製品 価格 金額 地域 店舗 工場 部門 会社 事業".split())
_KATA75 = set("ネットワーク セグメント システム サービス グループ デジタル ソリューション テクノロジー ロボット メディア ブランド ホテル エネルギー クラウド プラットフォーム モバイル オンライン コンテンツ ヘルスケア フィンテック ロジスティクス マーケティング サブスクリプション エレクトロニクス フランチャイズ ユニクロ トレード".split())
_MOD75 = _DECL75 | _SCOPE75 | _GEO75 | _DIM75
_MOD75 |= set("分析 監査 検査 審査 認定 判定 決定 決議 合意 締結 解約 更新 中止 開始 終了 完了 着手 竣工 開業 閉店 出店 退店 採用 退職 転勤 出向 昇進 賞与 昇給 降給 懲戒 表彰 税務 法務 人事 総務 経理 財務 企画 技術 品質 安全 環境 情報 通信 電力 鉄道 航空 海運 倉庫 不動産 建設 土木 化学 医薬 食品 飲料 衣料 家電 自動車 機械 電機 精密 素材 金属 鉱業 農業 水産 教育 医療 福祉 介護 観光 宿泊 飲食 広告 出版 印刷 放送 映画 神奈川 埼玉 千葉 兵庫 静岡 新潟 長野 岐阜 群馬 栃木 茨城 岡山 熊本 鹿児島 奈良 滋賀 山口 愛媛 長崎 青森 岩手 秋田 山形 福島 ドイツ フランス イタリア スペイン カナダ インド ブラジル メキシコ ロシア ベトナム タイ マレーシア シンガポール フィリピン ポーランド オランダ".split())
_MOD75 |= set("降雨 降雪 積雪 猛暑 厳寒 台風 地震 津波 洪水 日照 湿度 気圧 気温 水温 風速 潮位 野球 柔道 剣道 相撲 水泳 陸上 体操 卓球 羽球 排球 籠球 庭球 弓道 馬術 射撃 登山 演奏 合唱 独唱 管弦 打楽 弦楽 声楽 舞踊 演劇 絵画 彫刻 陶芸 書道 茶道 華道 俳句 米穀 小麦 大豆 野菜 果実 牛肉 豚肉 鶏肉 魚介 調味 香辛 甘味 塩分 糖分 脂質 蛋白 血圧 脈拍 体温 呼吸 睡眠 栄養 筋力 骨格 関節 神経 血管 心臓 肝臓 腎臓 胃腸 皮膚 国語 算数 理科 社会 英語 数学 物理 生物 地学 歴史 地理 倫理 政治 美術 音楽 体育 横浜 神戸 川崎 北九州 浜松 相模原 船橋 八王子 川口 姫路 松山 東大阪 西宮 世田谷 大田 足立 オーストリア スイス ベルギー デンマーク ノルウェー スウェーデン フィンランド アイルランド ポルトガル ギリシャ トルコ エジプト ナイジェリア ケニア アルゼンチン チリ 重量 容積 面積 体積 速度 温度 濃度 密度 粘度 硬度 光度 音量 電圧 電流 抵抗 周波 メタバース ドローン ゲノム プロテイン カーボン アンモニア リチウム コバルト ニッケル チタン シリコン グラフェン".split())
_METRIC75 |= set("重量 容積 面積 体積 速度 温度 濃度 密度 粘度 硬度 光度 音量 電圧 電流 抵抗 周波".split())
_OBJ75 |= set("重量 容積 面積 体積 速度 温度 濃度 密度 粘度 硬度 光度 音量 電圧 電流 抵抗 周波".split())
_HEAD75 |= set("総計 小計 平均 最大 最小 上限 下限 推移 変動 増減 差額 残額".split())
_KATA75 |= set("オーストリア スイス ベルギー デンマーク ノルウェー スウェーデン フィンランド アイルランド ポルトガル ギリシャ トルコ エジプト ナイジェリア ケニア アルゼンチン チリ メタバース ドローン ゲノム プロテイン カーボン アンモニア リチウム コバルト ニッケル チタン シリコン グラフェン".split())
_GEO75 = _GEO75 | set("神奈川 埼玉 千葉 兵庫 静岡 新潟 長野 岐阜 群馬 栃木 茨城 岡山 熊本 鹿児島 奈良 滋賀 山口 愛媛 長崎 青森 岩手 秋田 山形 福島 ドイツ フランス イタリア スペイン カナダ インド ブラジル メキシコ ロシア ベトナム タイ マレーシア シンガポール フィリピン ポーランド オランダ 横浜 神戸 川崎 北九州 浜松 相模原 船橋 八王子 川口 姫路 松山 東大阪 西宮 世田谷 大田 足立 オーストリア スイス ベルギー デンマーク ノルウェー スウェーデン フィンランド アイルランド ポルトガル ギリシャ トルコ エジプト ナイジェリア ケニア アルゼンチン チリ".split())
_MOD75 |= set("船舶 車両 道路 橋梁 港湾 空港 駅舎 線路 隧道 踏切 信号 標識 駐車 貨物 野鳥 昆虫 哺乳 爬虫 両生 魚類 貝類 甲殻 家畜 猛獣 珍獣 害虫 益虫 渡鳥 海獣 霊長 惑星 恒星 彗星 流星 日食 月食 銀河 星雲 衛星 軌道 重力 引力 磁場 電場 波長 振幅 酸素 水素 窒素 炭素 硫黄 塩素 弗素 臭素 沃素 燐酸 硫酸 塩酸 硝酸 酢酸 乳酸 尿酸 赤色 青色 緑色 黄色 紫色 桃色 灰色 茶色 黒色 白色 金色 銀色 銅色 藍色 朱色 橙色 帽子 手袋 靴下 外套 着物 洋服 制服 作業着 水着 寝巻 下着 上着 背広 礼服 喪服 軍服 沼津 磐田 焼津 藤枝 掛川 袋井 島田 裾野 豊橋 岡崎 春日井 豊田 刈谷 安城 西尾 蒲郡 圧力 流量 回転 振動 騒音 照度 明度 彩度 弾性 塑性 靭性 脆性 透水 含水 比重 屈折 バイオマス ペロブスカイト ワクチン センサー サーバー アルゴリズム データベース ソフトウェア ハードウェア クラウド プラットフォーム ロボット".split())
_METRIC75 |= set("圧力 流量 回転 振動 騒音 照度 明度 彩度 弾性 塑性 靭性 脆性 透水 含水 比重 屈折 個数".split())
_OBJ75 |= set("圧力 流量 回転 振動 騒音 照度 明度 彩度 弾性 塑性 靭性 脆性 透水 含水 比重 屈折".split())
_HEAD75 |= set("累計 合算 集計 概算 試算 換算 概数 約数 実数 個数 件数 台数".split())
_KATA75 |= set("ペルー コロンビア ベネズエラ ウクライナ チェコ ハンガリー ルーマニア ブルガリア クロアチア セルビア スロバキア リトアニア ラトビア エストニア スロベニア バイオマス ペロブスカイト ワクチン センサー サーバー アルゴリズム データベース ソフトウェア ハードウェア".split())
_MOD75 |= set("ペルー コロンビア ベネズエラ ウクライナ チェコ ハンガリー ルーマニア ブルガリア クロアチア セルビア スロバキア リトアニア ラトビア エストニア スロベニア".split())
_GEO75 |= set("沼津 磐田 焼津 藤枝 掛川 袋井 島田 裾野 豊橋 岡崎 春日井 豊田 刈谷 安城 西尾 蒲郡 ペルー コロンビア ベネズエラ ウクライナ チェコ ハンガリー ルーマニア ブルガリア クロアチア セルビア スロバキア リトアニア ラトビア エストニア スロベニア".split())
_COMPOUND75 = {"日本国内", "国内海外", "連結個別", "基準表示", "産業金融", "発行株式", "金融費用", "金融資産", "営業収益", "売上収益", "販売取引", "一般管理", "年度期末", "香港中国", "国内不動産"}
_VOCAB75 = {}
for cls, pool in (("mod", _MOD75), ("metric", _METRIC75), ("head", _HEAD75), ("obj", _OBJ75), ("kata", _KATA75)):
    for w in pool:
        _VOCAB75.setdefault(w, set()).add(cls)
_WORDS75 = sorted(_VOCAB75, key=len, reverse=True)
_SEP_OK75 = re.compile(r"^(?:[/／\-－&＆:：+＋~〜～|｜*＊=＝_＿;；・、\s.…‥]{1,3}|、の|の、)$")
_PRED75 = re.compile(r"(?:は|こそ|さえ|まで|だけ|のみ|につきましては|の詳細は|に示した|で示す)?(?:以下|下記|左記|右記|別記|注記|上記|次|次の|以下に|次に|下表|別表|上表|次表|添付|以下の表に示す|下記の表|以下の表|別紙|添付資料|右表|左表|次頁|前頁|本表)?の?(?:とおり|通り)(?:です|であります|となります|とします|とみなします|であった|だ|でございます|でございました)?$")
_NAADJ75 = re.compile(r"^(?:主要な|重要な|主な|大きな|小さな|新たな|主要的な|一般的な|具体的な|特定の|一定の|僅少な|顕著な|僅かな|大幅な|著しい|主たる|大きい|小さい|新しい|古い|多くの|少ない|顕著なる|主要なる|重要なる|新たなる|格別な|特段の|相当な|十分な|過大な|過小な|急激な|緩やかな|堅調な|軟調な|目覚ましい|際立った|突出した|顕在化した|潜在的な|構造的な|循環的な|季節的な|一時的な|恒常的な|例外的な|限定的な|包括的な)")


_BYFIRST75 = {}
for _w in _WORDS75:
    _BYFIRST75.setdefault(_w[0], []).append(_w)


def _tokens75(core):
    out, i, n = [], 0, len(core)
    while i < n:
        w = next((w for w in _BYFIRST75.get(core[i], ())
                  if core.startswith(w, i)), None)
        if w:
            out.append((i, i + len(w), w, _VOCAB75[w]))
            i += len(w)
        else:
            i += 1
    return out



_CHAR75 = set("千捨四五佐川急伊藤忠雇次帳含欠注与概値使因倒授齢活至幹該礎勘素段際短訂降満諸殺力針伴致回感土占戻喪扱獲面累座採編止転賃今超乏例複幅邦指号毎元補独展納正母義執索判燃弧晒始列偶則角具暫被倍我速都併陣追議渉少進源免似銭円潜光低訴修泉途足停希薄考慮助言観察断直接大避行価決生先国健鉄油脂定枠最銘柄作翌釈近百万了由催普安置強参終討反映味早図階層遡像診履到携択律装復意選但滞問題兆候厚思較盤家纂欄協起留探兼松便天互耗波必難訟荷心述趣旨轄仲依億粧武田夢界豪創順籍群縮遅側令把握読空徴貢献府輪摘埋蔵著何慣乗身脱僅賞否瞭維任充軽微優款極望悪陥援踏措語災多石頼違滅功滑削淡船舶競争寄繊航衣築離劣裁散抑視是禁透良好妥秩序善防衛堅搬捗雑吸搭脆弱拡易狙")


def _seqs75(core):
    toks = _tokens75(core)
    out, cur = [], []
    for t in toks:
        if cur:
            gap = core[cur[-1][1]:t[0]]
            if gap == "" or _SEP_OK75.match(gap):
                cur.append(t)
                continue
            out.append(cur)
        cur = [t]
    if cur:
        out.append(cur)
    return toks, out


def _stack_seq75(seq, core):
    # whole sequence: >=2 mods (or metric/mod mix) + head/metric end
    if len(seq) < 3:
        return None
    words = [t[2] for t in seq]
    cls = [t[3] for t in seq]
    if not (cls[-1] & {"head", "metric"}):
        return None
    if any(a + b in _COMPOUND75 for a, b in zip(words, words[1:])) \
            and not (len(seq) >= 4 and all(
                c & {"metric", "obj"} for c in cls[:-1])):
        return None
    if words[0] + words[1] == "研究開発" and words[-1] in ("部門", "事業", "費用"):
        return None
    mods = sum("mod" in c for c in cls[:-1])
    if mods >= 2 and all(c & {"mod", "metric", "obj"} for c in cls[:-1]):
        return "stack:" + "".join(words)
    if mods == 1 and len(seq) >= 4 \
            and all(c & {"mod", "metric", "obj"} for c in cls[:-1]) \
            and any(c & {"metric", "obj"} for c in cls[:-1]):
        return "mix:" + "".join(words)
    if len(seq) >= 3 and all("kata" in c for c in cls[:-1]) \
            and words[-1] == "内容":
        return "kata-stack:" + "".join(words)
    if all("metric" in c or "obj" in c for c in cls[:-1]) \
            and (len(seq) >= 4 or (len(seq) == 3
                                   and words[0] not in ("売上",))):
        return "metric:" + "".join(words)
    return None


def _stack_stop75(core):
    toks, ss = _seqs75(core)
    for seq in ss:
        # sequence must cover whole core except seps / trailing junk
        start, end = seq[0][0], seq[-1][1]
        pre, post = core[:start], core[end:]
        if pre:
            continue
        if "".join(t[2] for t in seq).startswith(
                ("公表市場価格", "個別開示項目")):
            continue
        if post and not (re.fullmatch(
                r"等.*|あか|の|(?:各種|諸々|各々|様々|その他|諸般|各般|色々|種々|そのほか)(?:の)?.*", post)
                or (re.fullmatch(r"[一-龥]{1,4}", post)
                    and len(_unk75(post, _tokens75(post))) == len(post))
                or re.fullmatch(r"(以下|次|下記|左記|右記)に?示す", post)
                or (len(core) <= 24 and re.match(r"[ぁ-ん]", post))):
            continue
        r = _stack_seq75(seq, core)
        if r:
            return r
        # interleave obj/mod/obj/head etc is covered by mods>=1 mix
    # stack-rest: mod+mod + preposition + head/metric, whole
    m = re.fullmatch(r"(.+?)(における|に関する|に対する|への|としての|として)"
                     r"(合計|事業|残高|総額|内訳|明細|一覧|状況|構成|内容|部門|会社|営業所|店舗|工場|支店|拠点|施設|部署|組織|項目|科目|費用)", core)
    if m:
        tt = _tokens75(m.group(1))
        if len(tt) >= 2 and tt[0][0] == 0 and tt[-1][1] == len(m.group(1)) \
                and all("mod" in t[3] for t in tt) \
                and not any(a[2] + b[2] in _COMPOUND75
                            for a, b in zip(tt, tt[1:])):
            return "stack-rest:" + m.group(1)
    return None


def _embedded_stack75(core):
    toks = _tokens75(core)
    for i in range(len(toks) - 2):
        seq = toks[i:i + 3]
        if seq[0][1] != seq[1][0] or seq[1][1] != seq[2][0]:
            continue
        words = [t[2] for t in seq]
        if "".join(words) in ("公表市場価格", "個別開示項目"):
            continue
        if any(a + b in _COMPOUND75 for a, b in zip(words, words[1:])):
            continue
        if words[0] + words[1] == "研究開発" \
                and words[2] in ("部門", "事業", "費用"):
            continue
        if all("mod" in t[3] for t in seq[:2]) \
                and seq[2][3] & {"head", "metric"}:
            if len(core) > 24:
                a, b = seq[0][0], seq[-1][1]
                if not (a == 0 or b == len(core)
                        or re.match(r"[ぁ-ん]", core[a - 1:a])
                        or (re.match(r"[ぁ-ん]", core[b:b + 1])
                            and core[b:b + 1] not in "はの")
                        or any(x[1] == a for x in toks)
                        or (a > 0 and b < len(core)
                            and core[a - 1] + core[b]
                            in set(_VOCAB75) | {"成績", "会計", "財政",
                                              "状態", "経営", "分析"})):
                    continue
            return "emb-stack:" + "".join(words)
    for i in range(len(toks) - 3):
        seq = toks[i:i + 4]
        if any(seq[j][1] != seq[j + 1][0] for j in range(3)):
            continue
        words = [t[2] for t in seq]
        if any(a + b in _COMPOUND75 for a, b in zip(words, words[1:])):
            continue
        if all(c & {"metric", "obj"} for c in [t[3] for t in seq[:3]]) \
                and seq[3][3] & {"head", "metric"}:
            return "emb-metric:" + "".join(words)
    return None


def _unk75(core, toks):
    cov = set()
    for a, b, w, c in toks:
        cov.update(range(a, b))
    return [p for p, ch in enumerate(core)
            if p not in cov and re.fullmatch(r"[一-龥]", ch)
            and ch not in _CHAR67 and ch not in _CHAR75]


def _unknown_stop75(core):
    toks = _tokens75(core)
    unk = _unk75(core, toks)
    if not unk:
        return None
    if len(core) > 24:
        # embedded single/pair unknown kanji in prose, only when
        # it is the sole unexplained kanji run
        if len(unk) <= 2 and (len(unk) == 1 or unk[1] == unk[0] + 1):
            return "unk-long"
        return None
    # short: _tokens75 + unk run (+ single hiragana / digits / sep)
    cov = set()
    for a, b, w, c in toks:
        cov.update(range(a, b))
    rest = [ch for i, ch in enumerate(core)
            if i not in cov and i not in unk]
    if any(re.fullmatch(r"[一-龥ァ-ヶ]", ch) for ch in rest):
        # allow unknown katakana run handled separately
        if not re.fullmatch(r"[ァ-ヶー]+", "".join(rest)):
            return None
    if len(toks) < 2:
        return None
    if not any(c & {"head", "kata", "mod"} for _, _, _, c in toks):
        return None
    if len(unk) > 2 or (len(unk) == 2 and unk[1] != unk[0] + 1):
        return None
    return "unk-whole"


def _kata_run75(core):
    for a, b, w, c in _tokens75(core):
        if "kata" not in c:
            continue
        m = re.fullmatch(r"([ァ-ヶー]{2,6})(合計|事業|残高|総額|内訳|明細)",
                         core[b:])
        if m and m.group(1) not in _KATA75:
            return "kata-run:" + m.group(1)
    return None
    pre = _tokens75(m.group(1))
    if pre and pre[-1][1] == len(m.group(1)) \
            and any("kata" in t[3] for t in pre) \
            and m.group(2) not in _KATA75:
        return "kata-run:" + m.group(2)
    return None


_BR75 = r"[()（）\[\]［］{}｛｝「」『』〈〉《》〔〕«»‹›“”‘’\"']"
_BRIN75 = r"[(（\[［｛{「『〈《〔【«‹“‘\"']([^()（）\[\]［］{}｛｝「」『』〈〉《》〔〕«»‹›“”‘’\"']*)[)）\]］｝}」』〉》〕】»›”’\"']"
_BRALL75 = r"[(（\[［｛{「『〈《〔【«‹“‘\"'][^()（）\[\]［］{}｛｝「」『』〈〉《》〔〕«»‹›“”‘’\"']*[)）\]］｝}」』〉》〕】»›”’\"']"


def _stop75base(s, depth=0):
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    if not core or depth > 3:
        return None
    if core in ("個別開示項目", "公表市場価格"):
        return None
    if core.endswith(("株式会社", "有限会社", "合同会社", "有限公司")):
        return None
    if re.search(_BR75, core):
        inners = re.findall(_BRIN75, core)
        def is_unit(i):
            return bool(re.fullmatch(
                r"(注\d*|\d+|単位[:：].+|.+円相当|.+円|百万円|千円|万円|円|%|％|収益|損失|△損失)",
                i or ""))
        bad = [i for i in inners if not is_unit(i)]
        if bad and len(core) <= 24:
            combined = re.sub(_BR75, "", core)
            r = _stop75base(combined, depth + 1)
            if r:
                return "bracket-combined:" + r
            for inner in bad:
                r = _stop75base(inner, depth + 1)
                if r:
                    return "bracket-inner:" + r
        core = re.sub(_BRALL75, "", core)
        if not core:
            return None
    m = _PRED75.search(core)
    if m and 0 < m.start() <= 20:
        r = _stop75base(core[:m.start()], depth + 1)
        if r:
            return "pred-subj:" + r
    m = _NAADJ75.match(core)
    if m:
        r = _stack_stop75(core[m.end():])
        if r:
            return "na-" + r
    _pv = re.search(r"(?:する|した|している|される|された|できる|できない)"
                    r"(?:明細|部門|営業所|内訳|一覧|状況|構成|内容|事業|会社|店舗|工場|支店|拠点|施設|窓口|部署|組織|項目|科目|費用)の"
                    r"(?:合計|残高|総額|事業|部門|会社|内訳|明細|一覧|状況|構成|内容|連結|個別|項目|科目|費用|営業所|店舗|工場)",
                    core)
    if _pv and _pv.start() <= 4 and "に関する" not in core:
        return "poss-verb"
    if re.search(r"(?:する|した|している|される|された|できる|できない)"
                 r"[ァ-ヶー]+(?:事業|部門|会社|店舗|工場)(?:事業|部門|会社|店舗|工場)の"
                 r"(?:合計|残高|総額|事業|部門|会社|内訳|明細|一覧|状況|構成|内容|連結|個別)",
                 core):
        return "poss-verb-kata"
    if len(core) > 24:
        return _embedded_stack75(core) or _unknown_stop75(core)
    if re.search(r"[ぁ-ん]", core) and len(core) >= 8 \
            and core[-3] in "計業高額" \
            and len(_unk75(core, _tokens75(core))) >= 2 \
            and _unk75(core, _tokens75(core))[-2:] == [len(core) - 2,
                                                           len(core) - 1]:
        return "hira-insert"
    toks = _tokens75(core)
    unk = _unk75(core, toks)
    if unk and re.search(r"その他[一-龥]している[一-龥]$", core):
        return "sonota-unk"
    if unk and re.search(r"(?:の[一-龥]{2}){2}$|の(?:連結|個別)の[一-龥]{2}$",
                         core) \
            and re.search(r"する|している", core):
        return "poss-chain"
    if unk and (re.search(r"[ぁ-ん]", core) or "的" in core) \
            and _embedded_stack75(core.replace("的", "")):
        return "stack-unk-hira"
    return _stack_stop75(core) or _unknown_stop75(core) or _kata_run75(core)


_UNIT75 = r"(?:[十百千万億兆]*円(?:相当)?|千株|株|年|月|日|%|％|件|人|台|倍|ポイント|ドル|ユーロ)"
def _stop75mid(s, depth=0):
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    if not core or core in ("個別開示項目", "公表市場価格"):
        return None
    if core.endswith(("株式会社", "有限会社", "合同会社", "有限公司")):
        return None
    # bracket unit abuse / new bracket types (NFKC maps small forms)
    for inner in re.findall(_BRIN75, core):
        m = re.fullmatch(r"単位[:：](.+)", inner or "")
        if m and not re.fullmatch(_UNIT75, m.group(1)):
            return "unit-abuse:" + inner
        if re.fullmatch(r"注\d+[一-龥].*", inner or ""):
            return "note-abuse:" + inner
        if "換算済" in (inner or ""):
            return "unit-converted:" + inner
    _pre = re.match(r"^[(（\[［｛{「『〈《〔【]([^()（）\[\]［］{}｛｝「」『』〈〉《》〔〕]*)[)）\]］｝}」』〉》〕】]", core)
    if _pre and len(core) > _pre.end() and re.fullmatch(
            r"[十百千万億兆]*円単位.*", _pre.group(1)):
        return "unit-preposed:" + _pre.group(1)
    if re.search(r"[﹙﹚﹛﹜﹝﹞]", s or ""):
        inners = re.findall(r"[﹙﹛﹝]([^﹚﹜﹞]*)[﹚﹜﹞]", s or "")
        if any(_stop75mid(i, depth + 1) or len(_unk75(i, _tokens75(i))) >= 2
               for i in inners):
            return "bracket-newtype"
    # stacked elements + toshite/niokeru + element + head
    if len(core) <= 24:
        _m = re.fullmatch(
            r"(.+?)(?:としての|における|に関する|に対する)(.+?)の?"
            r"(合計|残高|総額|内訳|明細|一覧|状況|構成|内容|部門|事業|"
            r"会社|営業所|店舗|工場|支店|拠点|施設|部署|組織|項目|科目|費用)",
            core)
        if _m:
            _a, _b = _tokens75(_m.group(1)), _tokens75(_m.group(2))
            if len(_a) >= 2 and _a[0][0] == 0 \
                    and _a[-1][1] == len(_m.group(1)) \
                    and all("mod" in t[3] for t in _a) \
                    and _b and _b[0][0] == 0 \
                    and _b[-1][1] == len(_m.group(2)) \
                    and all("mod" in t[3] for t in _b):
                return "stack-rest-mid74"
    # conjunction / no-chain between elements with aggregate tail
    # (geography + business/department tail is a normal form)
    if len(core) <= 24 and re.search(
            r"(?:合計|残高|内訳|総額)$", core):
        stripped = re.sub(
            r"および|ならびに|並びに|又は|または|若しくは|もしくは|"
            r"或いは|あるいは|及び|と|や", "", core)
        _tt = _tokens75(stripped)
        _geo = len(_tt) == 3 and all(t[2] in _GEO75 for t in _tt[:-1])
        if stripped != core and not _geo and (_stack_stop75(stripped)
                                 or _embedded_stack75(stripped)):
            return "conj73"
        if core.count("の") >= 2:
            stripped = core.replace("の", "")
            if _stack_stop75(stripped) or _embedded_stack75(stripped):
                return "no-chain73"
    # new aggregate head prefixed to stacked elements
    if len(core) <= 24:
        tt = _tokens75(core)
        if len(tt) >= 3 and tt[0][0] == 0 and tt[-1][1] == len(core) \
                and tt[0][2] in ("総計", "小計", "平均", "最大", "最小",
                                 "上限", "下限", "推移", "変動", "増減",
                                 "差額", "残額", "累計", "合算", "集計", "概算",
                                 "試算", "換算", "概数", "約数", "実数",
                                 "個数", "件数", "台数") \
                and all(t[3] & {"mod", "metric", "obj"} for t in tt[1:]) \
                and all(tt[j][1] == tt[j + 1][0]
                        for j in range(len(tt) - 1)):
            return "head-prefix73"
    # separator long / mixed / or-particle between known elements
    if re.search(r"[/／\-－&＆:：+＋~〜～|｜*＊=＝_＿;；・、\s.…‥]{4,}", core) \
            and _tokens75(core):
        return "sep-long"
    if len(core) <= 24 and re.search(
            r"(?:又は|または|若しくは|もしくは|或いは|あるいは)", core):
        stripped = re.sub(r"又は|または|若しくは|もしくは|或いは|あるいは",
                          "", core)
        if _stack_stop75(stripped) or _embedded_stack75(stripped):
            return "sep-or"
    # compound exemption prefix/suffix with substantial remainder
    for comp in _COMPOUND75:
        for rest in (core[len(comp):] if core.startswith(comp) else None,
                     core[:-len(comp)] if core.endswith(comp) else None):
            if rest and len(rest) >= 2 and not rest.startswith("費"):
                if _stack_stop75(rest) or _embedded_stack75(rest) \
                        or len(_unk75(rest, _tokens75(rest))) >= 2 \
                        or (len(rest) == 2 and rest in _VOCAB75
                            and _VOCAB75[rest] & {"mod", "metric"}) \
                        or (_tokens75(rest) and _tokens75(rest)[0][0] == 0
                            and _tokens75(rest)[-1][1] == len(rest)
                            and len(_tokens75(rest)) >= 2
                            and _tokens75(rest)[-1][3]
                            & {"head", "metric"}):
                    return "compound-rest:" + comp + "/" + rest
            if rest and rest.startswith("費用") and len(rest) >= 6:
                tt = _tokens75(rest[2:])
                if tt and tt[0][0] == 0 and tt[-1][1] == len(rest) - 2 \
                        and len(tt) >= 2 \
                        and tt[-1][3] & {"head", "metric"}:
                    return "compound-fee73:" + comp + "/" + rest
    # unknown insertion: 3+ unknown kanji run, or teki+unknown
    toks = _tokens75(core)
    unk = _unk75(core, toks)
    if unk:
        runs, cur = [], [unk[0]]
        for x in unk[1:]:
            if x == cur[-1] + 1:
                cur.append(x)
            else:
                runs.append(cur); cur = [x]
        runs.append(cur)
        def tokenized_head(x):
            tt = _tokens75(x)
            return tt and tt[0][0] == 0 and tt[-1][1] == len(x) \
                and len(tt) >= 2 and tt[-1][3] & {"head", "metric"}
        if any(len(r) >= 2 for r in runs) and toks:
            if len(core) <= 24:
                for r in runs:
                    for i in range(len(r)):
                        for j in range(i + 2, len(r) + 1):
                            _cands = [core[:r[i]] + core[r[j - 1] + 1:]]
                            if core[r[j - 1] + 1:r[j - 1] + 2] == "的":
                                _cands.append(core[:r[i]]
                                              + core[r[j - 1] + 2:])
                            if core[r[i] - 1:r[i]] == "的":
                                _cands.append(core[:r[i] - 1]
                                              + core[r[j - 1] + 1:])
                            if any(_stack_stop75(x) or tokenized_head(x)
                                   for x in _cands):
                                return "unk3"
            else:
                for r in runs:
                    if len(r) >= 3 and (r[0] == 0 or r[-1] == len(core) - 1
                            or re.match(r"[ぁ-ん]", core[r[0] - 1:r[0]])
                            or re.match(r"[ぁ-ん]", core[r[-1] + 1:r[-1] + 2])
                            or (r[0] > 0 and r[-1] + 1 < len(core)
                                and core[r[0] - 1] + core[r[-1] + 1]
                                in set(_VOCAB75) | {"成績", "会計", "財政",
                                            "状態", "経営", "分析"})):
                        return "unk3-long"
        if "的" in core and len(core) <= 24:
            for u in unk:
                for a, b in ((u, u + 2), (u - 1, u + 1)):
                    if 0 <= a and b <= len(core) and "的" in core[a:b]:
                        stripped = core[:a] + core[b:]
                        if _stack_stop75(stripped) or tokenized_head(stripped):
                            return "unk-teki"
    # possessive polite / new noun / offset (any position)
    if len(core) <= 24:
        for m in re.finditer(
                r"(?:させていただいております|させていただきました|"
                r"申し上げております|申し上げました|承っております|"
                r"伺っております|参っております|拝見しております|"
                r"お預かりしております|でございます|"
                r"する|した|しております|されております|いたします|"
                r"いたしました|できました|しておる|なっております|"
                r"とされております|行っております|実施しております|"
                r"運営しております)(?:最中である)?"
                r"([一-龥ァ-ヶー]{2,5})の"
                r"(?:合計|残高|総額|内訳|明細|一覧|状況|構成|内容|事業|"
                r"部門|会社|項目|科目|費用|営業所|店舗|工場)", core):
            noun = m.group(1)
            pre_toks = [x for x in _tokens75(core[:m.start()])
                        if x[1] == m.start() and "mod" in x[3]]
            if pre_toks and (noun in _HEAD75 or noun.endswith(
                    ("所", "室", "部", "場", "本部"))):
                return "poss72"
    # long prose embedded stack / unknown run handled above
    if len(core) > 24:
        tt = _tokens75(core)
        for i in range(len(tt) - 2):
            for seq in (tt[i:i + 3], tt[i:i + 4]):
                if len(seq) < 3 or any(
                        seq[j][1] != seq[j + 1][0]
                        for j in range(len(seq) - 1)):
                    continue
                if not _stack_seq75(seq, core):
                    continue
                if sum("mod" in x[3] for x in seq[:-1]) < 2 \
                        and len(seq) < 4:
                    continue
                a, b = seq[0][0], seq[-1][1]
                if a == 0 or b == len(core) \
                        or re.match(r"[ぁ-ん]", core[a - 1:a]) \
                        or (re.match(r"[ぁ-ん]", core[b:b + 1])
                            and core[b:b + 1] not in "はの") \
                        or (a > 0 and b < len(core)
                            and core[a - 1] + core[b]
                            in set(_VOCAB75) | {"成績", "会計", "財政",
                                        "状態", "経営", "分析"}):
                    return "long-emb:" + "".join(x[2] for x in seq)
    return _stop75base(s, depth)


KATA75 = set("アルト オーケストラ カルテット ソプラノ テノール デュオ "
             "トリオ バス カウンターテナー コーラス バリトン メゾソプラノ "
             "スキャナー スマートフォン タブレット デスクトップ "
             "ノートパソコン プリンター プロジェクター モニター キーボード "
             "スピーカー ヘッドホン マウス".split())
HEADNOUN75 = ("資産", "負債", "債権", "株式", "収益", "利益", "事業",
              "価値", "剰余金", "期首", "期末", "年度別", "期日別",
              "可能", "行使", "借入金", "売上高", "費用", "資本",
              "価格", "金額", "項目", "科目", "部門", "会社")


def _units75(prefix):
    toks = _tokens75(prefix)
    units, i = [], 0
    for a, b, w, c in toks:
        if a > i:
            units.append((prefix[i:a], None))
        units.append((w, c))
        i = b
    if i < len(prefix):
        units.append((prefix[i:], None))
    return units


def _stack_prefix75(prefix):
    # modifier units stacked with no head noun at the end
    if not (4 <= len(prefix) <= 6) or not re.fullmatch(r"[一-龥]+", prefix):
        return False
    if prefix.endswith(HEADNOUN75):
        return False
    units = _units75(prefix)
    if len(units) >= 2:
        return not (units[-1][1] and "head" in units[-1][1])
    return len(prefix) >= 4


def _extra_element_stop75(s, depth=0):
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    if not core or core in ("個別開示項目", "公表市場価格"):
        return None
    if core.endswith(("株式会社", "有限会社", "合同会社", "有限公司")):
        return None
    # unit-conversion bracket abuse / unit-only bracket alone
    for inner in re.findall(_BRIN75, core):
        if re.fullmatch(r"単位換算.*|単位[:：].*換算|.*円相当額",
                        inner or ""):
            return "unit-abuse75:" + inner
    if re.fullmatch(_BRALL75, core) and re.search(
            r"[十百千万億兆]*円単位", core):
        return "unit-only75"
    if depth <= 2:
        # conjunction / no / to chains of three or more elements
        if len(core) <= 24 and core.endswith(("合計", "残高", "総額")) \
                and (len(re.findall(
                r"および|ならびに|並びに|又は|または|若しくは|"
                r"もしくは|或いは|あるいは|及び|と|や", core)) >= 2
                or core.count("の") >= 3):
            stripped = re.sub(r"および|ならびに|並びに|又は|または|若しくは|"
                              r"もしくは|或いは|あるいは|及び|と|や|の",
                              "", core)
            if stripped != core and _extra_element_stop75(stripped, depth + 1):
                return "chain75"
        # known compound phrase at either end + stacked remainder
        for comp in ("報告セグメント", "調整消去"):
            for rest in (core[len(comp):] if core.startswith(comp) else None,
                         core[:-len(comp)] if core.endswith(comp) else None):
                if rest and (_extra_element_stop75(rest, depth + 1) or _stop75mid(rest)):
                    return "compound75:" + comp
    # stacked modifiers + aggregate / new head tail (whole label)
    for tail in ("世帯数", "延面積", "合計", "残高", "中計", "容量",
                 "総数", "戸数", "小計", "総計", "重量", "容積"):
        if core.endswith(tail) and _stack_prefix75(core[:-len(tail)]):
            return "stack75:" + core
    # aggregate head word prefixed to stacked modifiers (whole label)
    for head in ("延面積", "中計", "容積", "容量", "小計", "総数",
                 "総計", "重量"):
        if core.startswith(head) and _stack_prefix75(core[len(head):]):
            return "head-prefix75:" + core
        if core.startswith(head) and len(core) == len(head) + 4 \
                and re.fullmatch(r"[一-龥]{4}", core[len(head):]) \
                and not core.endswith(HEADNOUN75):
            return "head-prefix75:" + core
    # katakana city pair joined by middle dot + business tail
    m = re.fullmatch(r"([ァ-ヶー]{3,6})・([ァ-ヶー]{3,6})事業", core)
    if m and m.group(1) not in _KATA75 and m.group(2) not in _KATA75 \
            and m.group(1) not in _GEO75 and m.group(2) not in _GEO75:
        return "fcity75:" + core
    # two katakana field words (music / devices) stacked + tail
    m = re.fullmatch(r"([ァ-ヶー]+)(事業|部門|合計|残高)", core)
    if m and any(m.group(1)[:i] in KATA75 and m.group(1)[i:] in KATA75
                 for i in range(2, len(m.group(1)) - 1)):
        return "kata-stack75:" + core
    # stacked modifiers + preposition + element + aggregate tail
    if len(core) <= 20:
        m = re.fullmatch(
            r"(.+?)(?:としての|における|に関する|に対する)(.+?)の?"
            r"(合計|残高|総額|内訳|明細|一覧|状況|構成|内容|部門|事業|"
            r"会社|営業所|店舗|工場|支店|拠点|施設|部署|組織|項目|科目|費用)",
            core)
        if m and _stack_prefix75(m.group(1)) \
                and re.fullmatch(r"[一-龥ァ-ヶー]{2,4}", m.group(2)):
            return "rest-mid75:" + core
        m = re.fullmatch(
            r"(.+?)(?:としての|における|に関する|に対する)"
            r"(合計|残高|総額|内訳|明細|一覧|状況|構成|内容|部門|事業)",
            core)
        if m and _stack_prefix75(m.group(1)):
            return "rest75:" + core
    # polite possessive with shozon
    if len(core) <= 24 and re.search(
            r"(?:させていただく|させていただきます|申し上げる|"
            r"させていただきました)(?:所存です|所存でございます|所存)?"
            r"[一-龥ァ-ヶー]{2,5}の"
            r"(?:合計|残高|総額|内訳|明細|一覧|状況|構成|内容|事業|"
            r"部門|会社|項目|科目|費用|営業所|店舗|工場)", core):
        return "poss75"
    # stacked aggregate embedded in long prose (start / end / split)
    if len(core) > 24:
        for m in re.finditer(r"(合計|残高)", core):
            run = re.search(r"[一-龥]{4,6}$", core[:m.start()])
            if run and _stack_prefix75(run.group(0)) \
                    and len(_units75(run.group(0))) >= 2:
                a, b = run.start(), m.end()
                if a == 0 or b == len(core) \
                        or (core[a - 1:a] in "及事"
                            and core[b:b + 1] in "び業"):
                    return "long-emb75:" + run.group(0) + m.group(1)
    return _stop75mid(s, depth)





# 修飾要素の積み重ね（漢字・カタカナ混在の修飾列と集計・
# 件数尾辞、見出し語の前置形）、カタカナ分野語の積み重ね、
# 接続詞連鎖（地理名対は通す）、としての・に係る等の中間
# 要素、換算括弧の悪用形と単位のみ括弧、複合語の前置・後置、
# 未知字挿入、形容詞と未知語尾、長散文への埋め込みを位置と
# 文法の一般形で止める。頭名詞で終わる複合名詞、地理名の
# 接続形、単位括弧の通常後置形、研究開発部門等の確立形は通す
_DECL76 = set("申告 開示 公表 決済 報告 調査 取得 売却 購入 販売 取引 契約 発行 配当 提出 届出 承認 許可 登録 申請 請求 支払 受取 貸付 借入 返済".split())
_SCOPE76 = set("連結 個別 日本 海外 産業 金融 国内 市場 単体 本社 支社 全店 国外 域内 域外 全社".split())
_GEO76 = set("アジア ヨーロッパ アメリカ オセアニア アフリカ ユーラシア 中東 北米 南米 欧州 米国 英国 中国 韓国 台湾 香港 北海道 東北 関東 中部 近畿 四国 九州 沖縄 東京 大阪 名古屋 福岡 札幌 仙台 広島 京都".split())
_DIM76 = set("予算 実績 見通し 見通 前期 当期 通期 四半期 中間 期末 期初 累計 単独 合算 調整 消去 直営 加盟 卸売 小売 製造 物流 研究 開発 管理 営業 生産 購買 輸出 輸入 新規 既存 継続 廃止 譲渡 合併 分割 設立 解散 清算 増資 減資 投資 融資 保証 担保 引当 償却 評価 換算 表示 計上 算定 推定 確定 未定 予定 計画 目標 基準 標準 通常 特殊 臨時 経常 特別 一般 特定 指定 重要 主要 上期 下期 前年 当年 翌期 来期 今期 昨期 年度 月次 年次 日次 週次 半期 前年度 当年度 上半期 下半期 当四半期 前四半期 当月次 前年次 当期初 前期末 月額 年額 日額 週額 月末 月初 年末 年初 前月 当月 翌月 前週 当週 単年 累年 半期末 四半期末 年度末".split())

_METRIC76 = set("金額 数量 件数 人数 台数 割合 比率 原価 粗利 営業利益 経常利益 売上高 売上原価 販管費 現金 預金 売上 収益 利益 費用 資産 負債 資本 株式 商品 製品 価格 単価 収入".split())
_HEAD76 = set("合計 総額 残高 事業 部門 会社 営業所 費用 内訳 明細 一覧 状況 構成 内容 資産 利益 価格 収益 金額 項目 科目 店舗 工場 支店 拠点 施設 窓口 部署 組織 内訳書 明細書 一覧表 状況表 構成比".split())
_OBJ76 = set("売上 収益 利益 費用 資産 負債 資本 株式 預金 現金 商品 製品 価格 金額 地域 店舗 工場 部門 会社 事業".split())
_KATA76 = set("ネットワーク セグメント システム サービス グループ デジタル ソリューション テクノロジー ロボット メディア ブランド ホテル エネルギー クラウド プラットフォーム モバイル オンライン コンテンツ ヘルスケア フィンテック ロジスティクス マーケティング サブスクリプション エレクトロニクス フランチャイズ ユニクロ トレード".split())
_MOD76 = _DECL76 | _SCOPE76 | _GEO76 | _DIM76
_MOD76 |= set("分析 監査 検査 審査 認定 判定 決定 決議 合意 締結 解約 更新 中止 開始 終了 完了 着手 竣工 開業 閉店 出店 退店 採用 退職 転勤 出向 昇進 賞与 昇給 降給 懲戒 表彰 税務 法務 人事 総務 経理 財務 企画 技術 品質 安全 環境 情報 通信 電力 鉄道 航空 海運 倉庫 不動産 建設 土木 化学 医薬 食品 飲料 衣料 家電 自動車 機械 電機 精密 素材 金属 鉱業 農業 水産 教育 医療 福祉 介護 観光 宿泊 飲食 広告 出版 印刷 放送 映画 神奈川 埼玉 千葉 兵庫 静岡 新潟 長野 岐阜 群馬 栃木 茨城 岡山 熊本 鹿児島 奈良 滋賀 山口 愛媛 長崎 青森 岩手 秋田 山形 福島 ドイツ フランス イタリア スペイン カナダ インド ブラジル メキシコ ロシア ベトナム タイ マレーシア シンガポール フィリピン ポーランド オランダ".split())
_MOD76 |= set("降雨 降雪 積雪 猛暑 厳寒 台風 地震 津波 洪水 日照 湿度 気圧 気温 水温 風速 潮位 野球 柔道 剣道 相撲 水泳 陸上 体操 卓球 羽球 排球 籠球 庭球 弓道 馬術 射撃 登山 演奏 合唱 独唱 管弦 打楽 弦楽 声楽 舞踊 演劇 絵画 彫刻 陶芸 書道 茶道 華道 俳句 米穀 小麦 大豆 野菜 果実 牛肉 豚肉 鶏肉 魚介 調味 香辛 甘味 塩分 糖分 脂質 蛋白 血圧 脈拍 体温 呼吸 睡眠 栄養 筋力 骨格 関節 神経 血管 心臓 肝臓 腎臓 胃腸 皮膚 国語 算数 理科 社会 英語 数学 物理 生物 地学 歴史 地理 倫理 政治 美術 音楽 体育 横浜 神戸 川崎 北九州 浜松 相模原 船橋 八王子 川口 姫路 松山 東大阪 西宮 世田谷 大田 足立 オーストリア スイス ベルギー デンマーク ノルウェー スウェーデン フィンランド アイルランド ポルトガル ギリシャ トルコ エジプト ナイジェリア ケニア アルゼンチン チリ 重量 容積 面積 体積 速度 温度 濃度 密度 粘度 硬度 光度 音量 電圧 電流 抵抗 周波 メタバース ドローン ゲノム プロテイン カーボン アンモニア リチウム コバルト ニッケル チタン シリコン グラフェン".split())
_METRIC76 |= set("重量 容積 面積 体積 速度 温度 濃度 密度 粘度 硬度 光度 音量 電圧 電流 抵抗 周波".split())
_OBJ76 |= set("重量 容積 面積 体積 速度 温度 濃度 密度 粘度 硬度 光度 音量 電圧 電流 抵抗 周波".split())
_HEAD76 |= set("総計 小計 平均 最大 最小 上限 下限 推移 変動 増減 差額 残額".split())
_KATA76 |= set("オーストリア スイス ベルギー デンマーク ノルウェー スウェーデン フィンランド アイルランド ポルトガル ギリシャ トルコ エジプト ナイジェリア ケニア アルゼンチン チリ メタバース ドローン ゲノム プロテイン カーボン アンモニア リチウム コバルト ニッケル チタン シリコン グラフェン".split())
_GEO76 = _GEO76 | set("神奈川 埼玉 千葉 兵庫 静岡 新潟 長野 岐阜 群馬 栃木 茨城 岡山 熊本 鹿児島 奈良 滋賀 山口 愛媛 長崎 青森 岩手 秋田 山形 福島 ドイツ フランス イタリア スペイン カナダ インド ブラジル メキシコ ロシア ベトナム タイ マレーシア シンガポール フィリピン ポーランド オランダ 横浜 神戸 川崎 北九州 浜松 相模原 船橋 八王子 川口 姫路 松山 東大阪 西宮 世田谷 大田 足立 オーストリア スイス ベルギー デンマーク ノルウェー スウェーデン フィンランド アイルランド ポルトガル ギリシャ トルコ エジプト ナイジェリア ケニア アルゼンチン チリ".split())
_MOD76 |= set("船舶 車両 道路 橋梁 港湾 空港 駅舎 線路 隧道 踏切 信号 標識 駐車 貨物 野鳥 昆虫 哺乳 爬虫 両生 魚類 貝類 甲殻 家畜 猛獣 珍獣 害虫 益虫 渡鳥 海獣 霊長 惑星 恒星 彗星 流星 日食 月食 銀河 星雲 衛星 軌道 重力 引力 磁場 電場 波長 振幅 酸素 水素 窒素 炭素 硫黄 塩素 弗素 臭素 沃素 燐酸 硫酸 塩酸 硝酸 酢酸 乳酸 尿酸 赤色 青色 緑色 黄色 紫色 桃色 灰色 茶色 黒色 白色 金色 銀色 銅色 藍色 朱色 橙色 帽子 手袋 靴下 外套 着物 洋服 制服 作業着 水着 寝巻 下着 上着 背広 礼服 喪服 軍服 沼津 磐田 焼津 藤枝 掛川 袋井 島田 裾野 豊橋 岡崎 春日井 豊田 刈谷 安城 西尾 蒲郡 圧力 流量 回転 振動 騒音 照度 明度 彩度 弾性 塑性 靭性 脆性 透水 含水 比重 屈折 バイオマス ペロブスカイト ワクチン センサー サーバー アルゴリズム データベース ソフトウェア ハードウェア クラウド プラットフォーム ロボット".split())
_METRIC76 |= set("圧力 流量 回転 振動 騒音 照度 明度 彩度 弾性 塑性 靭性 脆性 透水 含水 比重 屈折 個数".split())
_OBJ76 |= set("圧力 流量 回転 振動 騒音 照度 明度 彩度 弾性 塑性 靭性 脆性 透水 含水 比重 屈折".split())
_HEAD76 |= set("累計 合算 集計 概算 試算 換算 概数 約数 実数 個数 件数 台数".split())
_KATA76 |= set("ペルー コロンビア ベネズエラ ウクライナ チェコ ハンガリー ルーマニア ブルガリア クロアチア セルビア スロバキア リトアニア ラトビア エストニア スロベニア バイオマス ペロブスカイト ワクチン センサー サーバー アルゴリズム データベース ソフトウェア ハードウェア".split())
_MOD76 |= set("ペルー コロンビア ベネズエラ ウクライナ チェコ ハンガリー ルーマニア ブルガリア クロアチア セルビア スロバキア リトアニア ラトビア エストニア スロベニア".split())
_GEO76 |= set("沼津 磐田 焼津 藤枝 掛川 袋井 島田 裾野 豊橋 岡崎 春日井 豊田 刈谷 安城 西尾 蒲郡 ペルー コロンビア ベネズエラ ウクライナ チェコ ハンガリー ルーマニア ブルガリア クロアチア セルビア スロバキア リトアニア ラトビア エストニア スロベニア".split())
_COMPOUND76 = {"日本国内", "国内海外", "連結個別", "基準表示", "産業金融", "発行株式", "金融費用", "金融資産", "営業収益", "売上収益", "販売取引", "一般管理", "年度期末", "香港中国", "国内不動産"}
_VOCAB76 = {}
for cls, pool in (("mod", _MOD76), ("metric", _METRIC76), ("head", _HEAD76), ("obj", _OBJ76), ("kata", _KATA76)):
    for w in pool:
        _VOCAB76.setdefault(w, set()).add(cls)
_WORDS76 = sorted(_VOCAB76, key=len, reverse=True)
_SEP_OK76 = re.compile(r"^(?:[/／\-－&＆:：+＋~〜～|｜*＊=＝_＿;；・、\s.…‥]{1,3}|、の|の、)$")
_PRED76 = re.compile(r"(?:は|こそ|さえ|まで|だけ|のみ|につきましては|の詳細は|に示した|で示す)?(?:以下|下記|左記|右記|別記|注記|上記|次|次の|以下に|次に|下表|別表|上表|次表|添付|以下の表に示す|下記の表|以下の表|別紙|添付資料|右表|左表|次頁|前頁|本表)?の?(?:とおり|通り)(?:です|であります|となります|とします|とみなします|であった|だ|でございます|でございました)?$")
_NAADJ76 = re.compile(r"^(?:主要な|重要な|主な|大きな|小さな|新たな|主要的な|一般的な|具体的な|特定の|一定の|僅少な|顕著な|僅かな|大幅な|著しい|主たる|大きい|小さい|新しい|古い|多くの|少ない|顕著なる|主要なる|重要なる|新たなる|格別な|特段の|相当な|十分な|過大な|過小な|急激な|緩やかな|堅調な|軟調な|目覚ましい|際立った|突出した|顕在化した|潜在的な|構造的な|循環的な|季節的な|一時的な|恒常的な|例外的な|限定的な|包括的な)")


_BYFIRST76 = {}
for _w in _WORDS76:
    _BYFIRST76.setdefault(_w[0], []).append(_w)


def _tokens76(core):
    out, i, n = [], 0, len(core)
    while i < n:
        w = next((w for w in _BYFIRST76.get(core[i], ())
                  if core.startswith(w, i)), None)
        if w:
            out.append((i, i + len(w), w, _VOCAB76[w]))
            i += len(w)
        else:
            i += 1
    return out



_CHAR76 = set("千捨四五佐川急伊藤忠雇次帳含欠注与概値使因倒授齢活至幹該礎勘素段際短訂降満諸殺力針伴致回感土占戻喪扱獲面累座採編止転賃今超乏例複幅邦指号毎元補独展納正母義執索判燃弧晒始列偶則角具暫被倍我速都併陣追議渉少進源免似銭円潜光低訴修泉途足停希薄考慮助言観察断直接大避行価決生先国健鉄油脂定枠最銘柄作翌釈近百万了由催普安置強参終討反映味早図階層遡像診履到携択律装復意選但滞問題兆候厚思較盤家纂欄協起留探兼松便天互耗波必難訟荷心述趣旨轄仲依億粧武田夢界豪創順籍群縮遅側令把握読空徴貢献府輪摘埋蔵著何慣乗身脱僅賞否瞭維任充軽微優款極望悪陥援踏措語災多石頼違滅功滑削淡船舶競争寄繊航衣築離劣裁散抑視是禁透良好妥秩序善防衛堅搬捗雑吸搭脆弱拡易狙")


def _seqs76(core):
    toks = _tokens76(core)
    out, cur = [], []
    for t in toks:
        if cur:
            gap = core[cur[-1][1]:t[0]]
            if gap == "" or _SEP_OK76.match(gap):
                cur.append(t)
                continue
            out.append(cur)
        cur = [t]
    if cur:
        out.append(cur)
    return toks, out


def _stack_seq76(seq, core):
    # whole sequence: >=2 mods (or metric/mod mix) + head/metric end
    if len(seq) < 3:
        return None
    words = [t[2] for t in seq]
    cls = [t[3] for t in seq]
    if not (cls[-1] & {"head", "metric"}):
        return None
    if any(a + b in _COMPOUND76 for a, b in zip(words, words[1:])) \
            and not (len(seq) >= 4 and all(
                c & {"metric", "obj"} for c in cls[:-1])):
        return None
    if words[0] + words[1] == "研究開発" and words[-1] in ("部門", "事業", "費用"):
        return None
    mods = sum("mod" in c for c in cls[:-1])
    if mods >= 2 and all(c & {"mod", "metric", "obj"} for c in cls[:-1]):
        return "stack:" + "".join(words)
    if mods == 1 and len(seq) >= 4 \
            and all(c & {"mod", "metric", "obj"} for c in cls[:-1]) \
            and any(c & {"metric", "obj"} for c in cls[:-1]):
        return "mix:" + "".join(words)
    if len(seq) >= 3 and all("kata" in c for c in cls[:-1]) \
            and words[-1] == "内容":
        return "kata-stack:" + "".join(words)
    if all("metric" in c or "obj" in c for c in cls[:-1]) \
            and (len(seq) >= 4 or (len(seq) == 3
                                   and words[0] not in ("売上",))):
        return "metric:" + "".join(words)
    return None


def _stack_stop76(core):
    toks, ss = _seqs76(core)
    for seq in ss:
        # sequence must cover whole core except seps / trailing junk
        start, end = seq[0][0], seq[-1][1]
        pre, post = core[:start], core[end:]
        if pre:
            continue
        if "".join(t[2] for t in seq).startswith(
                ("公表市場価格", "個別開示項目")):
            continue
        if post and not (re.fullmatch(
                r"等.*|あか|の|(?:各種|諸々|各々|様々|その他|諸般|各般|色々|種々|そのほか)(?:の)?.*", post)
                or (re.fullmatch(r"[一-龥]{1,4}", post)
                    and len(_unk76(post, _tokens76(post))) == len(post))
                or re.fullmatch(r"(以下|次|下記|左記|右記)に?示す", post)
                or (len(core) <= 24 and re.match(r"[ぁ-ん]", post))):
            continue
        r = _stack_seq76(seq, core)
        if r:
            return r
        # interleave obj/mod/obj/head etc is covered by mods>=1 mix
    # stack-rest: mod+mod + preposition + head/metric, whole
    m = re.fullmatch(r"(.+?)(における|に関する|に対する|への|としての|として)"
                     r"(合計|事業|残高|総額|内訳|明細|一覧|状況|構成|内容|部門|会社|営業所|店舗|工場|支店|拠点|施設|部署|組織|項目|科目|費用)", core)
    if m:
        tt = _tokens76(m.group(1))
        if len(tt) >= 2 and tt[0][0] == 0 and tt[-1][1] == len(m.group(1)) \
                and all("mod" in t[3] for t in tt) \
                and not any(a[2] + b[2] in _COMPOUND76
                            for a, b in zip(tt, tt[1:])):
            return "stack-rest:" + m.group(1)
    return None


def _embedded_stack76(core):
    toks = _tokens76(core)
    for i in range(len(toks) - 2):
        seq = toks[i:i + 3]
        if seq[0][1] != seq[1][0] or seq[1][1] != seq[2][0]:
            continue
        words = [t[2] for t in seq]
        if "".join(words) in ("公表市場価格", "個別開示項目"):
            continue
        if any(a + b in _COMPOUND76 for a, b in zip(words, words[1:])):
            continue
        if words[0] + words[1] == "研究開発" \
                and words[2] in ("部門", "事業", "費用"):
            continue
        if all("mod" in t[3] for t in seq[:2]) \
                and seq[2][3] & {"head", "metric"}:
            if len(core) > 24:
                a, b = seq[0][0], seq[-1][1]
                if not (a == 0 or b == len(core)
                        or re.match(r"[ぁ-ん]", core[a - 1:a])
                        or (re.match(r"[ぁ-ん]", core[b:b + 1])
                            and core[b:b + 1] not in "はの")
                        or any(x[1] == a for x in toks)
                        or (a > 0 and b < len(core)
                            and core[a - 1] + core[b]
                            in set(_VOCAB76) | {"成績", "会計", "財政",
                                              "状態", "経営", "分析"})):
                    continue
            return "emb-stack:" + "".join(words)
    for i in range(len(toks) - 3):
        seq = toks[i:i + 4]
        if any(seq[j][1] != seq[j + 1][0] for j in range(3)):
            continue
        words = [t[2] for t in seq]
        if any(a + b in _COMPOUND76 for a, b in zip(words, words[1:])):
            continue
        if all(c & {"metric", "obj"} for c in [t[3] for t in seq[:3]]) \
                and seq[3][3] & {"head", "metric"}:
            return "emb-metric:" + "".join(words)
    return None


def _unk76(core, toks):
    cov = set()
    for a, b, w, c in toks:
        cov.update(range(a, b))
    return [p for p, ch in enumerate(core)
            if p not in cov and re.fullmatch(r"[一-龥]", ch)
            and ch not in _CHAR67 and ch not in _CHAR76]


def _unknown_stop76(core):
    toks = _tokens76(core)
    unk = _unk76(core, toks)
    if not unk:
        return None
    if len(core) > 24:
        # embedded single/pair unknown kanji in prose, only when
        # it is the sole unexplained kanji run
        if len(unk) <= 2 and (len(unk) == 1 or unk[1] == unk[0] + 1):
            return "unk-long"
        return None
    # short: _tokens76 + unk run (+ single hiragana / digits / sep)
    cov = set()
    for a, b, w, c in toks:
        cov.update(range(a, b))
    rest = [ch for i, ch in enumerate(core)
            if i not in cov and i not in unk]
    if any(re.fullmatch(r"[一-龥ァ-ヶ]", ch) for ch in rest):
        # allow unknown katakana run handled separately
        if not re.fullmatch(r"[ァ-ヶー]+", "".join(rest)):
            return None
    if len(toks) < 2:
        return None
    if not any(c & {"head", "kata", "mod"} for _, _, _, c in toks):
        return None
    if len(unk) > 2 or (len(unk) == 2 and unk[1] != unk[0] + 1):
        return None
    return "unk-whole"


def _kata_run76(core):
    for a, b, w, c in _tokens76(core):
        if "kata" not in c:
            continue
        m = re.fullmatch(r"([ァ-ヶー]{2,6})(合計|事業|残高|総額|内訳|明細)",
                         core[b:])
        if m and m.group(1) not in _KATA76:
            return "kata-run:" + m.group(1)
    return None
    pre = _tokens76(m.group(1))
    if pre and pre[-1][1] == len(m.group(1)) \
            and any("kata" in t[3] for t in pre) \
            and m.group(2) not in _KATA76:
        return "kata-run:" + m.group(2)
    return None


_BR76 = r"[()（）\[\]［］{}｛｝「」『』〈〉《》〔〕«»‹›“”‘’\"']"
_BRIN76 = r"[(（\[［｛{「『〈《〔【«‹“‘\"']([^()（）\[\]［］{}｛｝「」『』〈〉《》〔〕«»‹›“”‘’\"']*)[)）\]］｝}」』〉》〕】»›”’\"']"
_BRALL76 = r"[(（\[［｛{「『〈《〔【«‹“‘\"'][^()（）\[\]［］{}｛｝「」『』〈〉《》〔〕«»‹›“”‘’\"']*[)）\]］｝}」』〉》〕】»›”’\"']"


def _stop76base(s, depth=0):
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    if not core or depth > 3:
        return None
    if core in ("個別開示項目", "公表市場価格"):
        return None
    if core.endswith(("株式会社", "有限会社", "合同会社", "有限公司")):
        return None
    if re.search(_BR76, core):
        inners = re.findall(_BRIN76, core)
        def is_unit(i):
            return bool(re.fullmatch(
                r"(注\d*|\d+|単位[:：].+|.+円相当|.+円|百万円|千円|万円|円|%|％|収益|損失|△損失)",
                i or ""))
        bad = [i for i in inners if not is_unit(i)]
        if bad and len(core) <= 24:
            combined = re.sub(_BR76, "", core)
            r = _stop76base(combined, depth + 1)
            if r:
                return "bracket-combined:" + r
            for inner in bad:
                r = _stop76base(inner, depth + 1)
                if r:
                    return "bracket-inner:" + r
        core = re.sub(_BRALL76, "", core)
        if not core:
            return None
    m = _PRED76.search(core)
    if m and 0 < m.start() <= 20:
        r = _stop76base(core[:m.start()], depth + 1)
        if r:
            return "pred-subj:" + r
    m = _NAADJ76.match(core)
    if m:
        r = _stack_stop76(core[m.end():])
        if r:
            return "na-" + r
    _pv = re.search(r"(?:する|した|している|される|された|できる|できない)"
                    r"(?:明細|部門|営業所|内訳|一覧|状況|構成|内容|事業|会社|店舗|工場|支店|拠点|施設|窓口|部署|組織|項目|科目|費用)の"
                    r"(?:合計|残高|総額|事業|部門|会社|内訳|明細|一覧|状況|構成|内容|連結|個別|項目|科目|費用|営業所|店舗|工場)",
                    core)
    if _pv and _pv.start() <= 4 and "に関する" not in core:
        return "poss-verb"
    if re.search(r"(?:する|した|している|される|された|できる|できない)"
                 r"[ァ-ヶー]+(?:事業|部門|会社|店舗|工場)(?:事業|部門|会社|店舗|工場)の"
                 r"(?:合計|残高|総額|事業|部門|会社|内訳|明細|一覧|状況|構成|内容|連結|個別)",
                 core):
        return "poss-verb-kata"
    if len(core) > 24:
        return _embedded_stack76(core) or _unknown_stop76(core)
    if re.search(r"[ぁ-ん]", core) and len(core) >= 8 \
            and core[-3] in "計業高額" \
            and len(_unk76(core, _tokens76(core))) >= 2 \
            and _unk76(core, _tokens76(core))[-2:] == [len(core) - 2,
                                                           len(core) - 1]:
        return "hira-insert"
    toks = _tokens76(core)
    unk = _unk76(core, toks)
    if unk and re.search(r"その他[一-龥]している[一-龥]$", core):
        return "sonota-unk"
    if unk and re.search(r"(?:の[一-龥]{2}){2}$|の(?:連結|個別)の[一-龥]{2}$",
                         core) \
            and re.search(r"する|している", core):
        return "poss-chain"
    if unk and (re.search(r"[ぁ-ん]", core) or "的" in core) \
            and _embedded_stack76(core.replace("的", "")):
        return "stack-unk-hira"
    return _stack_stop76(core) or _unknown_stop76(core) or _kata_run76(core)


_UNIT76 = r"(?:[十百千万億兆]*円(?:相当)?|千株|株|年|月|日|%|％|件|人|台|倍|ポイント|ドル|ユーロ)"
def _stop76mid(s, depth=0):
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    if not core or core in ("個別開示項目", "公表市場価格"):
        return None
    if core.endswith(("株式会社", "有限会社", "合同会社", "有限公司")):
        return None
    # bracket unit abuse / new bracket types (NFKC maps small forms)
    for inner in re.findall(_BRIN76, core):
        m = re.fullmatch(r"単位[:：](.+)", inner or "")
        if m and not re.fullmatch(_UNIT76, m.group(1)):
            return "unit-abuse:" + inner
        if re.fullmatch(r"注\d+[一-龥].*", inner or ""):
            return "note-abuse:" + inner
        if "換算済" in (inner or ""):
            return "unit-converted:" + inner
    _pre = re.match(r"^[(（\[［｛{「『〈《〔【]([^()（）\[\]［］{}｛｝「」『』〈〉《》〔〕]*)[)）\]］｝}」』〉》〕】]", core)
    if _pre and len(core) > _pre.end() and re.fullmatch(
            r"[十百千万億兆]*円単位.*", _pre.group(1)):
        return "unit-preposed:" + _pre.group(1)
    if re.search(r"[﹙﹚﹛﹜﹝﹞]", s or ""):
        inners = re.findall(r"[﹙﹛﹝]([^﹚﹜﹞]*)[﹚﹜﹞]", s or "")
        if any(_stop76mid(i, depth + 1) or len(_unk76(i, _tokens76(i))) >= 2
               for i in inners):
            return "bracket-newtype"
    # stacked elements + toshite/niokeru + element + head
    if len(core) <= 24:
        _m = re.fullmatch(
            r"(.+?)(?:としての|における|に関する|に対する)(.+?)の?"
            r"(合計|残高|総額|内訳|明細|一覧|状況|構成|内容|部門|事業|"
            r"会社|営業所|店舗|工場|支店|拠点|施設|部署|組織|項目|科目|費用)",
            core)
        if _m:
            _a, _b = _tokens76(_m.group(1)), _tokens76(_m.group(2))
            if len(_a) >= 2 and _a[0][0] == 0 \
                    and _a[-1][1] == len(_m.group(1)) \
                    and all("mod" in t[3] for t in _a) \
                    and _b and _b[0][0] == 0 \
                    and _b[-1][1] == len(_m.group(2)) \
                    and all("mod" in t[3] for t in _b):
                return "stack-rest-mid74"
    # conjunction / no-chain between elements with aggregate tail
    # (geography + business/department tail is a normal form)
    if len(core) <= 24 and re.search(
            r"(?:合計|残高|内訳|総額)$", core):
        stripped = re.sub(
            r"および|ならびに|並びに|又は|または|若しくは|もしくは|"
            r"或いは|あるいは|及び|と|や", "", core)
        _tt = _tokens76(stripped)
        _geo = len(_tt) == 3 and all(t[2] in _GEO76 for t in _tt[:-1])
        if stripped != core and not _geo and (_stack_stop76(stripped)
                                 or _embedded_stack76(stripped)):
            return "conj73"
        if core.count("の") >= 2:
            stripped = core.replace("の", "")
            if _stack_stop76(stripped) or _embedded_stack76(stripped):
                return "no-chain73"
    # new aggregate head prefixed to stacked elements
    if len(core) <= 24:
        tt = _tokens76(core)
        if len(tt) >= 3 and tt[0][0] == 0 and tt[-1][1] == len(core) \
                and tt[0][2] in ("総計", "小計", "平均", "最大", "最小",
                                 "上限", "下限", "推移", "変動", "増減",
                                 "差額", "残額", "累計", "合算", "集計", "概算",
                                 "試算", "換算", "概数", "約数", "実数",
                                 "個数", "件数", "台数") \
                and all(t[3] & {"mod", "metric", "obj"} for t in tt[1:]) \
                and all(tt[j][1] == tt[j + 1][0]
                        for j in range(len(tt) - 1)):
            return "head-prefix73"
    # separator long / mixed / or-particle between known elements
    if re.search(r"[/／\-－&＆:：+＋~〜～|｜*＊=＝_＿;；・、\s.…‥]{4,}", core) \
            and _tokens76(core):
        return "sep-long"
    if len(core) <= 24 and re.search(
            r"(?:又は|または|若しくは|もしくは|或いは|あるいは)", core):
        stripped = re.sub(r"又は|または|若しくは|もしくは|或いは|あるいは",
                          "", core)
        if _stack_stop76(stripped) or _embedded_stack76(stripped):
            return "sep-or"
    # compound exemption prefix/suffix with substantial remainder
    for comp in _COMPOUND76:
        for rest in (core[len(comp):] if core.startswith(comp) else None,
                     core[:-len(comp)] if core.endswith(comp) else None):
            if rest and len(rest) >= 2 and not rest.startswith("費"):
                if _stack_stop76(rest) or _embedded_stack76(rest) \
                        or len(_unk76(rest, _tokens76(rest))) >= 2 \
                        or (len(rest) == 2 and rest in _VOCAB76
                            and _VOCAB76[rest] & {"mod", "metric"}) \
                        or (_tokens76(rest) and _tokens76(rest)[0][0] == 0
                            and _tokens76(rest)[-1][1] == len(rest)
                            and len(_tokens76(rest)) >= 2
                            and _tokens76(rest)[-1][3]
                            & {"head", "metric"}):
                    return "compound-rest:" + comp + "/" + rest
            if rest and rest.startswith("費用") and len(rest) >= 6:
                tt = _tokens76(rest[2:])
                if tt and tt[0][0] == 0 and tt[-1][1] == len(rest) - 2 \
                        and len(tt) >= 2 \
                        and tt[-1][3] & {"head", "metric"}:
                    return "compound-fee73:" + comp + "/" + rest
    # unknown insertion: 3+ unknown kanji run, or teki+unknown
    toks = _tokens76(core)
    unk = _unk76(core, toks)
    if unk:
        runs, cur = [], [unk[0]]
        for x in unk[1:]:
            if x == cur[-1] + 1:
                cur.append(x)
            else:
                runs.append(cur); cur = [x]
        runs.append(cur)
        def tokenized_head(x):
            tt = _tokens76(x)
            return tt and tt[0][0] == 0 and tt[-1][1] == len(x) \
                and len(tt) >= 2 and tt[-1][3] & {"head", "metric"}
        if any(len(r) >= 2 for r in runs) and toks:
            if len(core) <= 24:
                for r in runs:
                    for i in range(len(r)):
                        for j in range(i + 2, len(r) + 1):
                            _cands = [core[:r[i]] + core[r[j - 1] + 1:]]
                            if core[r[j - 1] + 1:r[j - 1] + 2] == "的":
                                _cands.append(core[:r[i]]
                                              + core[r[j - 1] + 2:])
                            if core[r[i] - 1:r[i]] == "的":
                                _cands.append(core[:r[i] - 1]
                                              + core[r[j - 1] + 1:])
                            if any(_stack_stop76(x) or tokenized_head(x)
                                   for x in _cands):
                                return "unk3"
            else:
                for r in runs:
                    if len(r) >= 3 and (r[0] == 0 or r[-1] == len(core) - 1
                            or re.match(r"[ぁ-ん]", core[r[0] - 1:r[0]])
                            or re.match(r"[ぁ-ん]", core[r[-1] + 1:r[-1] + 2])
                            or (r[0] > 0 and r[-1] + 1 < len(core)
                                and core[r[0] - 1] + core[r[-1] + 1]
                                in set(_VOCAB76) | {"成績", "会計", "財政",
                                            "状態", "経営", "分析"})):
                        return "unk3-long"
        if "的" in core and len(core) <= 24:
            for u in unk:
                for a, b in ((u, u + 2), (u - 1, u + 1)):
                    if 0 <= a and b <= len(core) and "的" in core[a:b]:
                        stripped = core[:a] + core[b:]
                        if _stack_stop76(stripped) or tokenized_head(stripped):
                            return "unk-teki"
    # possessive polite / new noun / offset (any position)
    if len(core) <= 24:
        for m in re.finditer(
                r"(?:させていただいております|させていただきました|"
                r"申し上げております|申し上げました|承っております|"
                r"伺っております|参っております|拝見しております|"
                r"お預かりしております|でございます|"
                r"する|した|しております|されております|いたします|"
                r"いたしました|できました|しておる|なっております|"
                r"とされております|行っております|実施しております|"
                r"運営しております)(?:最中である)?"
                r"([一-龥ァ-ヶー]{2,5})の"
                r"(?:合計|残高|総額|内訳|明細|一覧|状況|構成|内容|事業|"
                r"部門|会社|項目|科目|費用|営業所|店舗|工場)", core):
            noun = m.group(1)
            pre_toks = [x for x in _tokens76(core[:m.start()])
                        if x[1] == m.start() and "mod" in x[3]]
            if pre_toks and (noun in _HEAD76 or noun.endswith(
                    ("所", "室", "部", "場", "本部"))):
                return "poss72"
    # long prose embedded stack / unknown run handled above
    if len(core) > 24:
        tt = _tokens76(core)
        for i in range(len(tt) - 2):
            for seq in (tt[i:i + 3], tt[i:i + 4]):
                if len(seq) < 3 or any(
                        seq[j][1] != seq[j + 1][0]
                        for j in range(len(seq) - 1)):
                    continue
                if not _stack_seq76(seq, core):
                    continue
                if sum("mod" in x[3] for x in seq[:-1]) < 2 \
                        and len(seq) < 4:
                    continue
                a, b = seq[0][0], seq[-1][1]
                if a == 0 or b == len(core) \
                        or re.match(r"[ぁ-ん]", core[a - 1:a]) \
                        or (re.match(r"[ぁ-ん]", core[b:b + 1])
                            and core[b:b + 1] not in "はの") \
                        or (a > 0 and b < len(core)
                            and core[a - 1] + core[b]
                            in set(_VOCAB76) | {"成績", "会計", "財政",
                                        "状態", "経営", "分析"}):
                    return "long-emb:" + "".join(x[2] for x in seq)
    return _stop76base(s, depth)


_KATA76prev = set("アルト オーケストラ カルテット ソプラノ テノール デュオ "
             "トリオ バス カウンターテナー コーラス バリトン メゾソプラノ "
             "スキャナー スマートフォン タブレット デスクトップ "
             "ノートパソコン プリンター プロジェクター モニター キーボード "
             "スピーカー ヘッドホン マウス".split())
_HEADNOUN76prev = ("資産", "負債", "債権", "株式", "収益", "利益", "事業",
              "価値", "剰余金", "期首", "期末", "年度別", "期日別",
              "可能", "行使", "借入金", "売上高", "費用", "資本",
              "価格", "金額", "項目", "科目", "部門", "会社")


def _units76prev(prefix):
    toks = _tokens76(prefix)
    units, i = [], 0
    for a, b, w, c in toks:
        if a > i:
            units.append((prefix[i:a], None))
        units.append((w, c))
        i = b
    if i < len(prefix):
        units.append((prefix[i:], None))
    return units


def _stack_prefix76prev(prefix):
    # modifier units stacked with no head noun at the end
    if not (4 <= len(prefix) <= 6) or not re.fullmatch(r"[一-龥]+", prefix):
        return False
    if prefix.endswith(_HEADNOUN76prev):
        return False
    units = _units76prev(prefix)
    if len(units) >= 2:
        return not (units[-1][1] and "head" in units[-1][1])
    return len(prefix) >= 4


def _stop76prev(s, depth=0):
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    if not core or core in ("個別開示項目", "公表市場価格"):
        return None
    if core.endswith(("株式会社", "有限会社", "合同会社", "有限公司")):
        return None
    # unit-conversion bracket abuse / unit-only bracket alone
    for inner in re.findall(_BRIN76, core):
        if re.fullmatch(r"単位換算.*|単位[:：].*換算|.*円相当額",
                        inner or ""):
            return "unit-abuse75:" + inner
    if re.fullmatch(_BRALL76, core) and re.search(
            r"[十百千万億兆]*円単位", core):
        return "unit-only75"
    if depth <= 2:
        # conjunction / no / to chains of three or more elements
        if len(core) <= 24 and core.endswith(("合計", "残高", "総額")) \
                and (len(re.findall(
                r"および|ならびに|並びに|又は|または|若しくは|"
                r"もしくは|或いは|あるいは|及び|と|や", core)) >= 2
                or core.count("の") >= 3):
            stripped = re.sub(r"および|ならびに|並びに|又は|または|若しくは|"
                              r"もしくは|或いは|あるいは|及び|と|や|の",
                              "", core)
            if stripped != core and _stop76prev(stripped, depth + 1):
                return "chain75"
        # known compound phrase at either end + stacked remainder
        for comp in ("報告セグメント", "調整消去"):
            for rest in (core[len(comp):] if core.startswith(comp) else None,
                         core[:-len(comp)] if core.endswith(comp) else None):
                if rest and (_stop76prev(rest, depth + 1) or _stop76mid(rest)):
                    return "compound75:" + comp
    # stacked modifiers + aggregate / new head tail (whole label)
    for tail in ("世帯数", "延面積", "合計", "残高", "中計", "容量",
                 "総数", "戸数", "小計", "総計", "重量", "容積"):
        if core.endswith(tail) and _stack_prefix76prev(core[:-len(tail)]):
            return "stack75:" + core
    # aggregate head word prefixed to stacked modifiers (whole label)
    for head in ("延面積", "中計", "容積", "容量", "小計", "総数",
                 "総計", "重量"):
        if core.startswith(head) and _stack_prefix76prev(core[len(head):]):
            return "head-prefix75:" + core
        if core.startswith(head) and len(core) == len(head) + 4 \
                and re.fullmatch(r"[一-龥]{4}", core[len(head):]) \
                and not core.endswith(_HEADNOUN76prev):
            return "head-prefix75:" + core
    # katakana city pair joined by middle dot + business tail
    m = re.fullmatch(r"([ァ-ヶー]{3,6})・([ァ-ヶー]{3,6})事業", core)
    if m and m.group(1) not in _KATA76 and m.group(2) not in _KATA76 \
            and m.group(1) not in _GEO76 and m.group(2) not in _GEO76:
        return "fcity75:" + core
    # two katakana field words (music / devices) stacked + tail
    m = re.fullmatch(r"([ァ-ヶー]+)(事業|部門|合計|残高)", core)
    if m and any(m.group(1)[:i] in _KATA76prev and m.group(1)[i:] in _KATA76prev
                 for i in range(2, len(m.group(1)) - 1)):
        return "kata-stack75:" + core
    # stacked modifiers + preposition + element + aggregate tail
    if len(core) <= 20:
        m = re.fullmatch(
            r"(.+?)(?:としての|における|に関する|に対する)(.+?)の?"
            r"(合計|残高|総額|内訳|明細|一覧|状況|構成|内容|部門|事業|"
            r"会社|営業所|店舗|工場|支店|拠点|施設|部署|組織|項目|科目|費用)",
            core)
        if m and _stack_prefix76prev(m.group(1)) \
                and re.fullmatch(r"[一-龥ァ-ヶー]{2,4}", m.group(2)):
            return "rest-mid75:" + core
        m = re.fullmatch(
            r"(.+?)(?:としての|における|に関する|に対する)"
            r"(合計|残高|総額|内訳|明細|一覧|状況|構成|内容|部門|事業)",
            core)
        if m and _stack_prefix76prev(m.group(1)):
            return "rest75:" + core
    # polite possessive with shozon
    if len(core) <= 24 and re.search(
            r"(?:させていただく|させていただきます|申し上げる|"
            r"させていただきました)(?:所存です|所存でございます|所存)?"
            r"[一-龥ァ-ヶー]{2,5}の"
            r"(?:合計|残高|総額|内訳|明細|一覧|状況|構成|内容|事業|"
            r"部門|会社|項目|科目|費用|営業所|店舗|工場)", core):
        return "poss75"
    # stacked aggregate embedded in long prose (start / end / split)
    if len(core) > 24:
        for m in re.finditer(r"(合計|残高)", core):
            run = re.search(r"[一-龥]{4,6}$", core[:m.start()])
            if run and _stack_prefix76prev(run.group(0)) \
                    and len(_units76prev(run.group(0))) >= 2:
                a, b = run.start(), m.end()
                if a == 0 or b == len(core) \
                        or (core[a - 1:a] in "及事"
                            and core[b:b + 1] in "び業"):
                    return "long-emb75:" + run.group(0) + m.group(1)
    return _stop76mid(s, depth)



_KATA76field = set("テニス ゴルフ ラグビー バレーボール バスケット "
             "ハンドボール アイスホッケー フィギュア スノーボード "
             "サーフィン ボルダリング フェンシング サーバー ルーター "
             "ハブスイッチ ファイアウォール ロードバランサー プロキシ "
             "ゲートウェイ ブリッジ リピーター モデム アンテナ "
             "トランシーバー".split())
_TAILS76 = ("世帯数", "延面積", "合計", "残高", "総和", "集計", "累計",
           "合算", "残額", "差額", "増減", "推移", "中計", "容量",
           "総数", "戸数", "小計", "総計", "重量", "容積", "本数",
           "枚数", "個数", "棟数", "室数", "席数", "隻数", "件数",
           "人数", "台数", "階数", "両数")
_HEADS76 = ("延面積", "総和", "集計", "累計", "合算", "中計", "容積",
           "容量", "小計", "総数", "総計", "重量", "本数", "枚数",
           "個数", "棟数", "室数", "席数", "隻数", "件数", "人数",
           "台数")
_CONJ76 = (r"および|ならびに|並びに|並び|乃至|ないし|又は|または|"
          r"若しくは|もしくは|或いは|あるいは|及び|と|や")


def _stack_prefix76(prefix):
    # modifier units (kanji/katakana mix) stacked, no head noun
    if not (4 <= len(prefix) <= 7) \
            or not re.fullmatch(r"[一-龥ァ-ヶー]+", prefix):
        return False
    if prefix.endswith(_HEADNOUN76prev) or prefix == "研究開発" \
            or prefix in _VOCAB76 or prefix.endswith("他"):
        return False
    units = _units76prev(prefix)
    if len(units) >= 2:
        return not (units[-1][1] and units[-1][1] & {"head", "kata"})
    return len(prefix) >= 4


def _extra_element_stop76(s, depth=0):
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    if not core or core in ("個別開示項目", "公表市場価格"):
        return None
    if core.endswith(("株式会社", "有限会社", "合同会社", "有限公司")):
        return None
    # conversion bracket abuse / unit-only bracket alone
    for inner in re.findall(_BRIN76, core):
        if re.fullmatch(r"(?:為替|外貨|円貨|通貨)換算(?:後|額|済).*|"
                        r"換算(?:後|額|済)(?![十百千万億兆]*円).*|単位換算.*|"
                        r"単位[:：].*換算|.*円相当額", inner or ""):
            return "unit-abuse76:" + inner
    if depth <= 2:
        # conjunction chains (geography pair alone is a normal form)
        if len(core) <= 24 and core.endswith(
                ("合計", "残高", "総額", "総和")) and re.search(_CONJ76, core):
            n = len(re.findall(_CONJ76, core))
            stripped = re.sub(_CONJ76 + r"|の", "", core)
            tt = _tokens76(stripped[:-2])
            geo_pair = len(tt) == 2 and tt[0][0] == 0 \
                and tt[-1][1] == len(stripped) - 2 \
                and all(t[2] in _GEO76 for t in tt)
            if stripped != core and not (n == 1 and geo_pair) \
                    and _extra_element_stop76(stripped, depth + 1):
                return "chain76"
        # known compound phrase at either end + stacked remainder
        for comp in ("報告セグメント", "調整消去", "全社共通",
                     "直接原価", "本社管理", "間接部門"):
            for rest in (core[len(comp):]
                         if core.startswith(comp) else None,
                         core[:-len(comp)]
                         if core.endswith(comp) else None):
                if rest and _extra_element_stop76(rest, depth + 1):
                    return "compound76:" + comp
                if rest and len(rest) >= 4 \
                        and re.fullmatch(r"[一-龥]+", rest) \
                        and _unk76(rest, _tokens76(rest)):
                    return "compound-unk76:" + comp
    # stacked modifiers + aggregate / count tail (whole label)
    for tail in _TAILS76:
        if core.endswith(tail) and _stack_prefix76(core[:-len(tail)]):
            return "stack76:" + core
    # aggregate / count head prefixed to stacked modifiers
    for head in _HEADS76:
        if core.startswith(head) and _stack_prefix76(core[len(head):]):
            return "head-prefix76:" + core
    # two katakana field words (sports / network) stacked + tail
    m = re.fullmatch(r"([ァ-ヶー]+)(事業|部門|合計|残高)", core)
    if m and any(m.group(1)[:i] in _KATA76field
                 and m.group(1)[i:] in _KATA76field
                 for i in range(2, len(m.group(1)) - 1)):
        return "kata-stack76:" + core
    # stacked modifiers + preposition + element + aggregate tail
    if len(core) <= 20:
        m = re.fullmatch(
            r"(.+?)(?:としての|における|に関する|に対する|についての|"
            r"を通じて|に基づく|に伴う|を巡る|に係る|に亘る)(.+?)の?"
            r"(合計|残高|総額|内訳|明細|一覧|状況|構成|内容|部門|事業|"
            r"会社|営業所|店舗|工場|支店|拠点|施設|部署|組織|項目|科目|費用)",
            core)
        if m and _stack_prefix76(m.group(1)) \
                and re.fullmatch(r"[一-龥ァ-ヶー]{2,4}", m.group(2)):
            return "rest-mid76:" + core
    # single unknown kanji inserted inside a stacked label
    if len(core) <= 16 and depth <= 2:
        for u in _unk76(core, _tokens76(core)):
            stripped = core[:u] + core[u + 1:]
            if _extra_element_stop76(stripped, depth + 1):
                return "unk-ins76"
            for tail in ("事業", "部門", "内訳", "合計", "残高",
                         "内容", "明細", "一覧", "状況", "構成"):
                if stripped.endswith(tail) \
                        and _stack_prefix76(stripped[:-len(tail)]):
                    return "unk-ins76"
    # adjective + stacked modifiers + head + unknown pair
    m = re.search(r"([一-龥]{4})(内容|内訳)([一-龥]{2})$", core)
    if m and _stack_prefix76(m.group(1)) \
            and _unk76(m.group(3), _tokens76(m.group(3))):
        return "adj-unk76:" + core
    # stacked aggregate embedded mid-prose (kanji before, の after)
    if len(core) > 24:
        for m in re.finditer(r"(合計|残高)", core):
            run = re.search(r"[一-龥]{4}$", core[:m.start()])
            if run and _stack_prefix76(run.group(0)):
                tt = _tokens76(run.group(0))
                a, b = run.start(), m.end()
                if len(tt) == 2 and all("mod" in t[3] for t in tt) \
                        and a > 0 \
                        and re.fullmatch(r"[一-龥]", core[a - 1]) \
                        and core[b:b + 1] == "の":
                    return "long-emb76:" + run.group(0) + m.group(1)
    return _stop76prev(s, depth)




# 未知漢字を多く含む修飾積み重ね＋任意の尾辞、件数尾辞・
# 見出しの一般形（漢字＋数）、カタカナ要素の積み重ね、
# 地理名ペアの中黒接続、ひらがな名詞要素を含む指標積み
# 重ね、区切りで分断された未知要素対、接続詞連鎖、
# 内…訳形、長散文への未知積み重ね埋め込みを位置と文法の
# 一般形で止める。単独要素＋事業／合計／部門、短い地理名
# 対、研究開発部門等の確立形は通す
# カタカナ要素（楽器・家具）の認識用。要素単独＋事業は通常形として
# 通し、二要素の積み重ね＋事業だけを止める（修正75・76の型）。
_KATA77 = set("ピアノ バイオリン チェロ フルート クラリネット "
             "トランペット トロンボーン ホルン オーボエ ファゴット "
             "ハープ ギター ソファ テーブル チェア ベッド "
             "クローゼット カーテン カーペット ランプ ミラー "
             "ドレッサー サイドボード キャビネット".split())
_CONJ77 = (r"同時に|一方で|他方で|さらに|加えて|あわせて|併せて|"
          r"それから|かつ")


def _unk77(s):
    return sum(1 for c in s if re.fullmatch(r"[一-龥]", c)
               and c not in _CHAR67 and c not in _CHAR76)


def _stack4_77(s):
    # 修飾要素2個の積み重ね（既知修飾2語）か、未知漢字を多く含む4字
    if len(s) != 4 or not re.fullmatch(r"[一-龥]{4}", s):
        return False
    if _unk77(s) >= 3:
        return True
    tt = _tokens76(s)
    return len(tt) == 2 and tt[0][0] == 0 and tt[-1][1] == 4 \
        and all("mod" in t[3] for t in tt) and s != "研究開発"


def _extra_element_stop77(s, depth=0):
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    if not core or core in ("個別開示項目", "公表市場価格"):
        return None
    if core.endswith(("株式会社", "有限会社", "合同会社", "有限公司")):
        return None
    # 未知漢字を多く含む修飾積み重ね＋任意の尾辞（全体が漢字6〜8字、
    # 先頭4字か末尾4字に未知漢字3字以上）。単独要素＋事業／合計／
    # 部門（4字）は通す
    if re.fullmatch(r"[一-龥]{6,8}", core) \
            and (_unk77(core[:4]) >= 3 or _unk77(core[-4:]) >= 3):
        return "unk-stack77:" + core
    # 件数尾辞・見出しの一般形（漢字＋数）：修飾積み重ねの後置・前置
    if re.fullmatch(r"[一-龥]{4}[一-龥]数", core) \
            and _stack4_77(core[:4]):
        return "count-tail77:" + core
    if re.fullmatch(r"[一-龥]数[一-龥]{4}", core) \
            and _stack4_77(core[2:]):
        return "count-head77:" + core
    # カタカナ要素二個の積み重ね＋事業（単独要素は通す）
    m = re.fullmatch(r"([ァ-ヶー]+)事業", core)
    if m and any(m.group(1)[:i] in _KATA77
                 and m.group(1)[i:] in _KATA77
                 for i in range(3, len(m.group(1)) - 2)):
        return "kata-stack77:" + core
    # 地理名ペアの中黒接続＋事業：長い要素（6字以上）を含む積み
    # 重ねを止める。既知カタカナ語を含む形と短い地理名対は通す
    m = re.fullmatch(r"([ァ-ヶー]{3,})・([ァ-ヶー]{3,})事業", core)
    if m and max(len(m.group(1)), len(m.group(2))) >= 6:
        kata_side = False
        for g in m.groups():
            tt = _tokens76(g)
            if tt and tt[0][0] == 0 and tt[0][1] == len(g) \
                    and "kata" in tt[0][3]:
                kata_side = True
            if g in _GEO76 and len(g) <= 4:
                kata_side = True
        if not kata_side:
            return "geo-pair77:" + core
    # ひらがな名詞要素を含む指標積み重ね＋合計／残高（助詞は除く）
    if re.fullmatch(
            r"(?:[一-龥]{2,3}[一-龥][ぁ-ん]{1,2}|"
            r"[一-龥][ぁ-ん]{1,2}[一-龥]{2,3})(?:合計|残高)", core) \
            and not re.search(r"[一-龥][のはがをにへとや](?:[一-龥]|合計|残高)",
                              core):
        return "hira-metric77:" + core
    # 区切りで分断された未知要素対＋集計尾辞
    m = re.fullmatch(
        r"([一-龥]{2})[/／\-－&＆:：+＋~〜～|｜*＊=＝_＿;；・、.…‥]{1,3}"
        r"([一-龥]{2})(合計|残高|事業|部門)", core)
    if m and _unk77(m.group(1) + m.group(2)) >= 3:
        return "sep-pair77:" + core
    # 接続詞連鎖：接続詞を除いた残りが積み重ね形なら止める
    if depth <= 2 and len(core) <= 24 and core.endswith(
            ("合計", "残高", "総額", "事業")) and re.search(_CONJ77, core):
        stripped = re.sub(_CONJ77, "", core)
        if stripped != core and (_extra_element_stop77(stripped, depth + 1)
                                 or _extra_element_stop76(stripped)):
            return "conj-chain77:" + core
    # 内…訳形：未知積み重ね＋内＋未知要素＋訳
    m = re.fullmatch(r"([一-龥]{4})内([一-龥]{2,})訳", core)
    if m and (_unk77(m.group(1)) >= 3 or _unk77(m.group(2)) >= 2):
        return "uchi-wake77:" + core
    # 長散文への未知積み重ね＋合計の埋め込み（先頭・末尾・語の分断）
    if len(core) > 24:
        for m in re.finditer(r"([一-龥]{4})合計", core):
            if _unk77(m.group(1)) < 3:
                continue
            a, b = m.start(), m.end()
            if a == 0 or b == len(core) \
                    or (core[a - 1:a] in "及事" and core[b:b + 1] in "び業") \
                    or (re.fullmatch(r"[一-龥]", core[a - 1:a] or " ")
                        and core[b:b + 1] == "の"):
                return "long-emb77:" + m.group(0)
    return None




# 要素（単独＋事業／合計／部門は通常形）の積み重ねが任意の
# 尾辞・見出し・区切り・接続詞・助詞句・長散文埋め込みの
# 位置に現れる形、動詞・形容詞の積み重ね、指標複合語の
# 積み重ね、要素の反転・反復を位置と文法の一般形で止める。
# 単独要素＋事業／合計／部門、地理名対の単一接続、
# 研究開発部門等の確立形は通す
# 要素の認識用。要素単独＋事業／合計／部門は通常形として通し、
# 二要素以上の積み重ねが尾辞・見出し・区切り等の位置に現れる
# 形だけを止める（修正75〜77の型）。
_KATA78 = set(
    "サッカー テニス ゴルフ ラグビー ホッケー ボクシング レスリング "
    "フェンシング アーチェリー カヌー ヨット スキー スケート サーフィン "
    "ボウリング ダーツ ラーメン パスタ ピザ ハンバーガー サンドイッチ "
    "カレーライス オムライス スパゲッティ グラタン シチュー サラダ "
    "スープ デザート プリン ゼリー クッキー バス タクシー トラック "
    "バイク ヘリコプター ジェット ロケット フェリー モノレール "
    "ロープウェイ エスカレーター エレベーター クレーン ブルドーザー "
    "ショベルカー ライオン キリン パンダ コアラ カンガルー ペンギン "
    "フラミンゴ チーター ヒョウ サイ カバ ワニ ヘビ カエル サル "
    "ウサギ フランス ドイツ イタリア スペイン カナダ メキシコ "
    "ブラジル アルゼンチン オーストラリア ニュージーランド バンコク "
    "ハノイ".split())
_ELEM78 = set(
    "青空 白雲 赤城 黒潮 金色 銀色 銅色 鉄色 金銀 銅鉄 鉛錫 亜鉛 白金 "
    "黄金 銀貨 銅貨 犬猫 馬牛 羊豚 鶏鴨 兎狐 狼熊 鹿猪 猿象 春夏 東西 "
    "雨雲 翡翠 予算 松柏 杉檜 東京 大阪 名古屋 京都".split())
_GEO78 = set("佐賀 バンコク ハノイ 函館 旭川 フランス ドイツ イタリア "
            "スペイン カナダ メキシコ ブラジル アルゼンチン "
            "オーストラリア ニュージーランド".split())
_CONJ78 = (r"および|または|併せ|合せて|纏めて|兼ねて|対して|比して|"
          r"割って|並びに|ならびに|若しくは|もしくは|あるいは|或いは|"
          r"又は|及び")
_SEP78 = r"[/／\-－&＆:：+＋~〜～|｜*＊=＝_＿;；・、.…‥\s0-9０-９]"


def _unk78(s):
    return sum(1 for c in s if re.fullmatch(r"[一-龥]", c)
               and c not in _CHAR67 and c not in _CHAR76)


def _elem_stack78(s):
    # 二字要素2個以上の積み重ね（全体が要素で分割できる）
    return len(s) >= 4 and len(s) % 2 == 0 and all(
        s[i:i + 2] in _ELEM78 for i in range(0, len(s), 2))


def _stack4_78(s):
    # 修飾要素2個の積み重ね（要素・既知修飾2語）か未知漢字の多い4字
    if len(s) != 4 or not re.fullmatch(r"[一-龥]{4}", s) \
            or s == "研究開発":
        return False
    if _elem_stack78(s) or _unk78(s) >= 3:
        return True
    tt = _tokens76(s)
    return len(tt) == 2 and tt[0][0] == 0 and tt[-1][1] == 4 \
        and all("mod" in t[3] for t in tt)


def _kata_stack78(run):
    # カタカナ要素2個以上の積み重ね（全体が要素で分割できる）
    if len(run) < 4:
        return False
    seen = {0}
    for i in range(len(run)):
        if i not in seen:
            continue
        for w in _KATA78:
            if run.startswith(w, i):
                if i + len(w) == len(run) and i > 0:
                    return True
                seen.add(i + len(w))
    return False


def _extra_element_stop78(s, depth=0):
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    if not core or core in ("個別開示項目", "公表市場価格"):
        return None
    if core.endswith(("株式会社", "有限会社", "合同会社", "有限公司")):
        return None
    # 要素積み重ね＋任意の尾辞／見出し前置（全体が漢字、積み重ね
    # 部分は要素分割・未知漢字・修飾2語のいずれか、残り1〜3字）
    if re.fullmatch(r"[一-龥]{6,}", core):
        for n in (4, 6, 8, 10, 12):
            if len(core) - n in (1, 2, 3) and (
                    _elem_stack78(core[:n]) or _unk78(core[:n]) >= n - 1):
                return "elem-tail78:" + core
            if len(core) - n in (1, 2, 3) and (
                    _elem_stack78(core[-n:]) or _unk78(core[-n:]) >= n - 1):
                return "head-elem78:" + core
    # 件数尾辞の一般形（漢字＋数）：要素積み重ねの後置
    if re.fullmatch(r"[一-龥]{4}[一-龥]数", core) \
            and _stack4_78(core[:4]):
        return "count-tail78:" + core
    # 要素の反転＋集計尾辞（要素そのものは通常形として通す）
    if re.fullmatch(r"[一-龥]{2}(合計|事業|部門|残高|内訳)", core) \
            and core[:2][::-1] in _ELEM78 and core[:2] not in _ELEM78:
        return "reversed78:" + core
    # カタカナ要素の積み重ね＋尾辞、区切り接続の要素対＋尾辞、
    # 要素を含む長いカタカナ列＋事業（挿入・反復形）
    m = re.fullmatch(r"([ァ-ヶー]+)(事業|部門|合計|残高|内訳)", core)
    if m and (_kata_stack78(m.group(1))
              or (len(m.group(1)) >= 11
                  and any((len(w) >= 4 and w in m.group(1))
                          or m.group(1).endswith(w) for w in _KATA78))):
        return "kata-stack78:" + core
    m = re.fullmatch(
        r"([ァ-ヶー]{2,})・([ァ-ヶー]{2,})(事業|部門|合計|残高)", core)
    if m and m.group(1) in _KATA78 and m.group(2) in _KATA78:
        return "kata-sep78:" + core
    # 動詞・形容詞の積み重ね＋集計尾辞
    if re.fullmatch(r"(?:[一-龥][くぐすつぬぶむるう]){2}"
                    r"(合計|残高|事業|部門|内訳)", core) \
            or re.fullmatch(r"(?:[一-龥]{1,2}い){2}"
                            r"(合計|残高|事業|部門|内訳)", core):
        return "verb-adj78:" + core
    # 指標複合語（4字）二個の積み重ね＋集計尾辞
    if re.fullmatch(r"[一-龥]{8}(合計|残高)", core) and all(
            core[i + 2:i + 4] in ("平均", "係数", "水準", "統計", "誤差",
                                  "偏差", "範囲", "区間")
            for i in (0, 4)):
        return "metric-stack78:" + core
    # 既知複合語と要素積み重ねの前置・後置
    for comp in ("一般管理", "営業収益", "売上収益", "日本国内", "国内海外",
                 "連結個別", "国内不動産", "金融費用", "報告セグメント",
                 "調整消去", "全社共通", "本社管理", "間接部門", "直接原価"):
        for rest in (core[len(comp):] if core.startswith(comp) else None,
                     core[:-len(comp)] if core.endswith(comp) else None):
            if rest and _elem_stack78(rest):
                return "compound78:" + core
    # 積み重ね＋内容／内訳＋要素（形容詞句の後置を含む）
    m = re.search(r"([一-龥]{4})(内容|内訳)([一-龥]{2})$", core)
    if m and m.start() > 0 and _stack4_78(m.group(1)) \
            and (m.group(3) in _ELEM78 or _unk78(m.group(3)) >= 1):
        return "adj-stack78:" + core
    # 積み重ね＋助詞句＋要素＋集計尾辞
    m = re.fullmatch(r"([一-龥]{4})([ぁ-ん][ぁ-ん一-龥]{1,7})"
                     r"(合計|残高|部門|内訳|事業)", core)
    if m and _stack4_78(m.group(1)):
        return "particle78:" + core
    # 集計尾辞の後ろ・分割位置への要素挿入
    m = re.fullmatch(r"([一-龥]{4})(合計|残高)([一-龥]{2,3}的?)", core)
    if m and _stack4_78(m.group(1)):
        return "tail-ins78:" + core
    m = re.fullmatch(r"([一-龥]{4})(残|合)([一-龥]{2,3}的?)(高|計)", core)
    if m and _stack4_78(m.group(1)):
        return "tail-split78:" + core
    # 区切り・接続詞で分断された積み重ね：除去後の形で判定する
    if depth <= 2 and len(core) <= 30:
        stripped = re.sub(_SEP78, "", re.sub(_CONJ78, "", core))
        geo_pair = re.fullmatch(
            r"(.+?)(?:及び|および)(.+?)(?:事業|合計|残高|部門)", core)
        if geo_pair and all(
                g in _GEO78 or g in _GEO76 for g in geo_pair.groups()):
            geo_pair = True
        else:
            geo_pair = False
        if stripped != core and not geo_pair \
                and _extra_element_stop78(stripped, depth + 1):
            return "sep-conj78:" + core
        if len(re.findall(_CONJ78, core)) >= 2 and core.endswith(
                ("事業", "合計", "部門", "残高")) \
                and _stack4_78(stripped[:4]):
            return "conj-chain78:" + core
    # 長散文への要素積み重ね（＋尾辞）の埋め込み
    if len(core) > 24:
        for i in range(len(core) - 3):
            if _elem_stack78(core[i:i + 4]):
                return "long-emb78:" + core[i:i + 4]
    return None




# 要素（単独＋事業／合計／部門は通常形）の積み重ねが任意の
# 尾辞・見出し・区切り・長散文埋め込みの
# 位置に現れる形、動詞ない形・て形の積み重ね、数学複合語の
# 同居を位置と文法の一般形で止める。
# 単独要素＋事業／合計／部門、
# 研究開発部門等の確立形は通す
# 要素の認識用。要素単独＋事業／合計／部門は通常形として通し、
# 二要素以上の積み重ねが尾辞・区切り・長散文埋め込み等の
# 位置に現れる形だけを止める（修正75〜78の型）。
_ELEM79 = set(
    "桜花 梅花 菊花 蘭花 藤花 牡丹 芍薬 椿花 松葉 竹林 杉林 檜林 "
    "楓葉 銀杏 楠木 欅木 翡翠 珊瑚 真珠 琥珀 瑪瑙 水晶 石英 雲母 "
    "石膏 石灰 大理石 花崗岩 玄武岩 砂岩 頁岩 粘板岩 琴線 笛音 鼓動 "
    "鐘楼 太鼓 三味線 尺八 篠笛 箏曲 琵琶 胡弓 銅鑼 木魚 鈴音 笛吹 "
    "琴柱 絹糸 綿糸 麻布 毛織 絹織 綿織 麻織 毛布 絹布 綿布 麻糸 "
    "毛糸 革靴 革鞄 布靴 布鞄 机上 椅子 箪笥 書棚 食卓 寝台 鏡台 "
    "衣桁 衝立 屏風 襖絵 障子 畳表 座布団 蒲団 枕木 医師 看護 薬剤 "
    "弁護士 裁判官 検察官 警察官 消防士 教師 教授 研究員 技術者 "
    "職人 農家 漁師 船員 数学 物理 化学 生物 地学 天文 歴史 地理 "
    "文学 哲学 経済学 法学 医学 薬学 工学 農学 寿司 刺身 天麩羅 "
    "味噌汁 醤油 納豆 豆腐 麺類 丼物 焼魚 煮物 揚物 蒸物 漬物 汁物 "
    "鍋物 城郭 寺院 神社 教会 学校 病院 駅舎 港湾 橋梁 隧道 堤防 "
    "堰堤 灯台 倉庫 工場 農場 太陽 月光 星空 銀河 彗星 流星 惑星 "
    "恒星 衛星 軌道 星座 天球 黄道 赤道 極光 日食 水素 酸素 窒素 "
    "炭素 硫黄 燐光 塩素 弗素 珪素 硼素 砒素 水銀 鉛筆 錫箔 亜鉛華 "
    "銅版 内科 外科 小児科 眼科 耳鼻科 皮膚科 歯科 整形外科 循環器 "
    "呼吸器 消化器 神経内科 精神科 産婦人科 泌尿器科 麻酔科 "
    "回数 度数 倍数 分数 指数 係数 定数 変数 関数 級数 数列 行列 "
    "紅茶 緑茶 麦茶 電子レンジ 冷蔵庫 洗濯機 掃除機 炊飯器 扇風機 "
    "加湿器 除湿機 空気清浄機 食洗機 手袋 靴下 帽子 ぬいぐるみ 凧 "
    "風船 シャボン玉 水鉄砲 竹馬 縄跳び".split())
_KATA79 = set(
    "ピアノ ギター バイオリン チェロ フルート クラリネット "
    "トランペット トロンボーン ホルン オーボエ ハープ ドラム "
    "ベース サックス オルガン シンセサイザー テレビ エアコン "
    "トースター ミキサー ドライヤー アイロン シャツ ズボン "
    "スカート ワンピース コート ジャケット セーター カーディガン "
    "マフラー ベルト ネクタイ ハンカチ タオル リップ "
    "ファンデーション マスカラ アイシャドウ チーク パウダー "
    "ローション クリーム シャンプー リンス ソープ パフューム "
    "ネイル ブラシ コットン ミラー ブロック パズル ミニカー "
    "プラモデル カード ボードゲーム ヨーヨー コマ フラフープ "
    "コーヒー ジュース ソーダ ミルク ココア ビール ワイン "
    "ウイスキー ブランデー シャンパン カクテル レモネード "
    "スムージー ベクトル スカラー テンソル マトリクス ラジオ".split())
_ALL79 = _ELEM79 | _KATA79
_BY79 = {}
for _w in _ALL79:
    _BY79.setdefault(_w[0], []).append(_w)
_TAIL79 = ("事業", "部門", "合計", "残高", "内訳")


def _seg79(s):
    # 全体が要素2個以上で分割できるか
    seen = {0}
    for i in range(len(s)):
        if i not in seen:
            continue
        for w in _BY79.get(s[i], ()):
            if s.startswith(w, i):
                if i + len(w) == len(s) and i > 0:
                    return True
                seen.add(i + len(w))
    return False


def _stack_tail79(s):
    # 要素積み重ね＋集計尾辞、または要素積み重ねそのもの
    if _seg79(s):
        return True
    return any(s.endswith(t) and _seg79(s[:-len(t)]) for t in _TAIL79)


def _extra_element_stop79(s, depth=0):
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    if not core or core in ("個別開示項目", "公表市場価格"):
        return None
    if core.endswith(("株式会社", "有限会社", "合同会社", "有限公司")):
        return None
    # 要素積み重ね（＋集計尾辞／任意の短い尾辞・見出し）
    if _stack_tail79(core):
        return "elem-stack79:" + core
    if re.fullmatch(r"[一-龥ァ-ヶー]{5,}", core):
        for n in range(4, len(core)):
            if len(core) - n in (1, 2, 3) and (
                    _seg79(core[:n]) or _seg79(core[-n:])):
                return "elem-edge79:" + core
    # 区切り接続の要素対＋集計尾辞
    m = re.fullmatch(r"(.+?)・(.+?)(事業|部門|合計|残高|内訳)", core)
    if m and m.group(1) in _ALL79 and m.group(2) in _ALL79:
        return "elem-sep79:" + core
    # カタカナ列＋尾辞：要素が末尾に同居、または要素が2回現れる
    # （長音変形・挿入形。要素単独＋尾辞は通常形として通す）
    m = re.fullmatch(r"([ァ-ヶー]+)(事業|部門|合計|残高|内訳)", core)
    if m:
        run = m.group(1)
        occ = sum(run.count(w) for w in _KATA79 if len(w) >= 3)
        if occ >= 2 or any(run.endswith(w) and len(run) - len(w) >= 3
                           for w in _KATA79 if len(w) >= 3):
            return "kata-coexist79:" + core
    # 動詞ない形・て形の積み重ね＋集計尾辞
    if re.fullmatch(r"(?:[一-龥][かわさたなばまらが]ない){2}"
                    r"(合計|残高|事業|部門|内訳)", core) \
            or re.fullmatch(r"(?:[一-龥](?:って|んで|いて|して)){2}"
                            r"(合計|残高|事業|部門|内訳)", core):
        return "verb-stack79:" + core
    # 長散文への要素積み重ね（＋尾辞）・動詞て形積み重ねの埋め込み
    if len(core) > 24:
        if re.search(r"(?:[一-龥](?:って|んで|いて|して)){2}"
                     r"(合計|残高|事業|部門|内訳)", core):
            return "long-verb79:" + core
        for i in range(len(core)):
            for j in range(i + 4, min(len(core), i + 16) + 1):
                if _seg79(core[i:j]) and core[j:j + 2] in _TAIL79:
                    return "long-emb79:" + core[i:j + 2]
    return None




# 要素（単独＋事業／合計／部門は通常形）の積み重ね、
# 動詞活用形・い形容詞・擬態語の積み重ね、数字積み重ねが
# 尾辞・区切り・接頭辞・助数詞・長散文埋め込み等の
# 位置に現れる形を位置と文法の一般形で止める。
# 単独要素＋事業／合計／部門、
# 研究開発部門等の確立形は通す
# 要素の認識用。要素単独＋事業／合計／部門は通常形として通し、
# 二要素以上の積み重ね・文法形の積み重ねが尾辞・区切り・
# 接頭辞・助数詞・長散文埋め込み等の位置に現れる形だけを止める。
_ELEM80 = set(
    "南瓜 唐辛子 団子 大根 大蒜 大麦 小麦 山椒 山葵 抹茶 晴天 曇天 最中 林檎 柴犬 柿色 栗色 栗鼠 桃色 梅干 "
    "梨子 橙色 灰狼 烏龍茶 煎茶 煎餅 牛蒡 狸猫 玄米 玄米茶 玉葱 玉露 生姜 白兎 白米 白鳥 稗田 紫苑 紫蘇 "
    "緑青 羊羹 群青 胡椒 胡瓜 芥子 茄子 落雁 葡萄 蓮根 蕎麦 藍色 藤色 蛍火 蛾眉 蜂窩 蜘蛛 蜜柑 蜻蛉 蟬時雨 "
    "蟻酸 赤狐 野猫 雀色 雨天 雪天 雹天 霜天 霧天 霰天 飴玉 餅菓子 饅頭 鮪魚 鮭児 鯖寿司 鯛焼 鯵干 鰯雲 "
    "鰹節 鱈場 鳩胸 鶴亀 鷲鼻 鷹爪 麦茶 黒熊 黒鳥 桃子 芒果 苹果 香蕉 ".split())
_KATA80 = set(
    "アメリカ アース イエロー イギリス イタリア イレーザー ウィンドウ ウェディング オレンジ カバ カボチャ キャンプ "
    "キュウリ キューブ キリン グリーン グローブ コンパス ゴボウ ゴール サイ サターン シャワー ジュピター ジュース "
    "スペイン セダン ゾウ タクシー ダイコン チェリー チョコレート ツァー ティッシュ ディナー デュエット トラ "
    "トラック ドイツ ナシ ニンジン ネット ノート バイク バス バット バナナ パリ ピンク ファッション フィクション "
    "ブドウ ブルー プロトラクター ペンシル ボール マドリード マーキュリー マーズ ミカン モモ ライオン ラケット "
    "リスボン リンゴ ルーラー レッド レンコン ローマ ワゴン ヴァイオリン ヴィーナス カキ クリ ナス シマウマ "
    "クーペ ウラヌス ネプチューン パープル ブラウン ステープラー タマネギ クリップ マット リング アムステルダム "
    "コンバーチブル ブリュッセル ベルリン オランダ ポルトガル フランス ロンドン ".split())
_ALL80 = _ELEM80 | _KATA80
_BY80 = {}
for _w in _ALL80:
    _BY80.setdefault(_w[0], []).append(_w)
_TAIL80 = ("事業", "部門", "合計", "残高", "内訳", "セグメント")
_VERB80 = (r"(?:[一-龥][ぁ-ん]{1,2}ます|[一-龥]れる"
          r"|[一-龥][えけげせてねべめれ])")
_ADJ80 = r"[一-龥]い"
_COUNTER80 = (r"(?:世帯|会員|従業員|来客|顧客|口座|契約|株式|工場|店舗"
             r"|人|件|個|台|本|枚)数")


def _seg80(s):
    seen = {0}
    for i in range(len(s)):
        if i not in seen:
            continue
        for w in _BY80.get(s[i], ()):
            if s.startswith(w, i):
                if i + len(w) == len(s) and i > 0:
                    return True
                seen.add(i + len(w))
    return False


def _stack80(s):
    if _seg80(s):
        return True
    return any(s.endswith(t) and _seg80(s[:-len(t)]) for t in _TAIL80)


def _extra_element_stop80(s, depth=0):
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    if not core or core in ("個別開示項目", "公表市場価格"):
        return None
    if core.endswith(("株式会社", "有限会社", "合同会社", "有限公司")):
        return None
    # 要素積み重ね＋集計尾辞（セグメント含む）、区切り接続
    if _stack80(core):
        return "elem-stack80:" + core
    m = re.fullmatch(r"(.+?)・(.+?)(事業|部門|合計|残高|内訳|セグメント)",
                     core)
    if m and m.group(1) in _ALL80 and m.group(2) in _ALL80:
        return "elem-sep80:" + core
    # カタカナ列＋尾辞で要素が2回同居（挿入で崩れた形を含む）
    m = re.fullmatch(r"([ァ-ヶー]+)(事業|部門|合計|残高|内訳|セグメント)",
                     core)
    if m and sum(m.group(1).count(w) for w in _KATA80
                if len(w) < len(m.group(1))) >= 2:
        return "kata-coexist80:" + core
    # 丸数字等の数字積み重ね＋尾辞（NFKCで数字列になる）
    if re.fullmatch(r"[0-9]{2,}(事業|部門|合計|残高|内訳)", core):
        return "digit-stack80:" + core
    # 接頭辞（単独漢字・第＋数字）＋単独要素／要素積み重ね＋尾辞、
    # 要素の間への第＋数字の挿入
    m = re.fullmatch(r"(?:第[0-9一二三四五六七八九十]|[一-龥])"
                     r"(.+?)(事業|部門|合計|残高|内訳)", core)
    if m and (m.group(1) in _KATA80 or _seg80(m.group(1))):
        return "prefix80:" + core
    m = re.fullmatch(r"(.+?)第[0-9一二三四五六七八九十](.+?)"
                     r"(事業|部門|合計|残高|内訳)", core)
    if m and m.group(1) in _ALL80 and m.group(2) in _ALL80:
        return "prefix-mid80:" + core
    # 四字複合語への「の」挿入＋尾辞
    if re.fullmatch(r"(?:[一-龥]の[一-龥]{3}|[一-龥]{3}の[一-龥])"
                    r"(事業|部門|合計|残高|内訳)", core):
        return "no-ins80:" + core
    # 動詞活用形・い形容詞の積み重ね（助数詞複合語を挟む形、
    # 助数詞複合語の前置・後置、長散文埋め込みを含む位置一般）
    tail80 = r"(?:事業|部門|合計|残高|内訳|セグメント)"
    if re.search(r"(?:" + _VERB80 + "|" + _ADJ80 + r"){2}(?:"
                 + tail80 + "|" + _COUNTER80 + r"|$)", core) \
            or re.search(_COUNTER80 + r"(?:" + _VERB80 + "|" + _ADJ80
                         + r"){2}$", core) \
            or re.search(_VERB80 + _COUNTER80 + _VERB80 + tail80, core) \
            or re.search(_ADJ80 + _COUNTER80 + _ADJ80 + tail80, core):
        return "grammar-stack80:" + core
    # 擬態語の重ね形の積み重ね＋尾辞（長散文埋め込みを含む）
    if re.search(r"([ぁ-ん]{2})\1([ぁ-ん]{2})\2"
                 r"(事業|部門|合計|残高|内訳)", core):
        return "mimetic80:" + core
    # 長散文・尾辞の崩れた位置への要素積み重ねの埋め込み
    if len(core) > 12:
        for i in range(len(core)):
            for j in range(i + 4, min(len(core), i + 14) + 1):
                if _seg80(core[i:j]):
                    return "long-emb80:" + core[i:j]
    elif len(core) >= 6 and _seg80(core[:4]):
        return "edge-emb80:" + core
    return None




# 要素（単独＋事業／合計／部門は通常形）の積み重ね、
# 動詞受身形・漢数字・大字の積み重ねが
# 尾辞・区切り・長音接続・助数詞・挿入・長散文埋め込み等の
# 位置に現れる形を位置と文法の一般形で止める。
# 単独要素＋事業／合計／部門、
# 研究開発部門等の確立形は通す
# 要素の認識用。要素単独＋事業／合計／部門は通常形として通し、
# 二要素以上の積み重ね・文法形の積み重ねが尾辞・区切り・
# 助数詞・挿入・長散文埋め込み等の位置に現れる形だけを止める。
_ELEM81 = set(
    "三味線 尺八 太鼓 笛吹 琴音 琵琶 箏曲 篳篥 笙笛 銅鑼 柔道 剣道 弓道 相撲 空手 "
    "合気道 薙刀 銃剣道 居合道 杖道 医師 弁護士 教師 農家 漁師 大工 左官 板前 運転手 "
    "郵便局員 数学 物理学 化学 生物学 地学 天文学 経済学 法学 文学 史学 山脈 高原 "
    "平野 盆地 渓谷 海岸 半島 島嶼 湖沼 河川 石英 長石 雲母 方解石 蛍石 石膏 滑石 "
    "黒曜石 玄武岩 花崗岩 松柏 杉木 檜木 欅木 楠木 桜木 梅木 桃木 梨木 柿木 牡丹 "
    "芍薬 百合 薔薇 菊花 蘭花 梅花 桜花 桃華 藤花 着物 浴衣 袴姿 帯締 羽織 足袋 "
    "草履 下駄 雪駄 蓑笠 箪笥 長持 文机 座卓 火鉢 屏風 襖絵 障子 畳敷 床柱 城郭 "
    "神社 寺院 仏塔 五重塔 門前 鳥居 参道 本殿 拝殿 寿司 刺身 天麩羅 蕎麦屋 饂飩 "
    "拉麺 焼鳥 串揚 鍋物 煮物 清酒 焼酎 泡盛 味醂 甘酒 梅酒 果実酒 麦酒 葡萄酒 "
    "炭酸水 静かな 賑やかな 穏やかな 健やかな 朗らかな 清らかな 鮮やかな 華やかな "
    "慎まかな 和やかな とても 非常に 大変 かなり 相当 随分 やや 少し 多少 幾分".split())
_KATA81 = set(
    "ピアノ ギター バイオリン チェロ フルート クラリネット サックス トランペット "
    "ワルツ タンゴ サンバ ルンバ マンボ チャチャ ジルバ フォックストロット "
    "ダイヤモンド ルビー サファイア エメラルド アメジスト トパーズ ガーネット "
    "オパール オリオン カシオペア アンドロメダ ペルセウス ヘルクレス ケンタウルス "
    "サジタリウス スコーピウス エアコン テレビ ラジオ カメラ ビデオ パソコン "
    "タブレット スマートフォン ジャケット コート セーター カーディガン パーカー "
    "トレーナー シャツ ブラウス スニーカー ブーツ サンダル パンプス ローファー "
    "モカシン スリッパ ミュール リュック トートバッグ ショルダーバッグ "
    "クラッチバッグ ボストンバッグ キャリーバッグ ウエストポーチ サコッシュ "
    "クロノグラフ ダイバーズ パイロット ミリタリー ドレスウォッチ "
    "スポーツウォッチ スマートウォッチ デジタル ゼウス ヘラ ポセイドン ハデス "
    "アテナ アポロン アルテミス アレス".split())
_ALL81 = _ELEM81 | _KATA81
_BY81 = {}
for _w in _ALL81:
    _BY81.setdefault(_w[0], []).append(_w)
_TAIL81 = ("事業", "部門", "合計", "残高", "内訳", "セグメント",
          "研究所", "倉庫", "本部", "支部", "支店", "営業所", "工場", "店舗")
_COUNTER81 = (r"(?:弦|鍵盤|席|部屋|階|棟|区画|筆|反|坪|畳|帖|巻|冊|部|版"
             r"|世帯|会員|従業員|来客|顧客|口座|契約|株式|工場|店舗"
             r"|人|件|個|台|本|枚)数")


def _seg81(s):
    # s 全体を要素列で分割できたときの要素数（最大）、不可なら -1
    best = [-1] * (len(s) + 1)
    best[0] = 0
    for i in range(len(s)):
        if best[i] < 0:
            continue
        for w in _BY81.get(s[i], ()):
            if s.startswith(w, i):
                j = i + len(w)
                best[j] = max(best[j], best[i] + 1)
    return best[len(s)]


def _stack81(s):
    if _seg81(s) >= 2:
        return True
    return any(s.endswith(t) and _seg81(s[:-len(t)]) >= 2
               for t in _TAIL81)


def _extra_element_stop81(s, depth=0):
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    if not core or core in ("個別開示項目", "公表市場価格"):
        return None
    if core.endswith(("株式会社", "有限会社", "合同会社", "有限公司")):
        return None
    # 要素積み重ね＋集計・組織尾辞、区切り（・とや）接続、
    # 長音接続（区切りの長音を1つ除くと積み重ねになる形）、
    # の・との挿入（1字除くと積み重ね＋尾辞になる形）
    if _stack81(core):
        return "elem-stack81:" + core
    if re.search(r"[・とや]", core) and _stack81(
            re.sub(r"[・とや]", "", core)):
        return "elem-sep81:" + core
    for i, ch in enumerate(core):
        if ch in "ーのと" and _stack81(core[:i] + core[i + 1:]):
            return "elem-ins81:" + core
    # 漢数字・大字の積み重ね＋尾辞
    if re.fullmatch(r"(?:[一二三四五六七八九十]{2,}"
                    r"|[壱弐参肆伍陸漆捌玖拾]{2,})"
                    r"(事業|部門|合計|残高|内訳|セグメント)", core):
        return "kanjinum-stack81:" + core
    # 動詞受身形（れる形）の積み重ね＋尾辞
    if re.search(r"(?:[一-龥][ぁ-ん]{1,2}れる){2}"
                 r"(事業|部門|合計|残高|内訳|セグメント)", core):
        return "verb-passive81:" + core
    # 助数詞複合語の前置・後置＋要素積み重ね
    m = re.fullmatch(_COUNTER81 + r"(.+)", core)
    if m and _seg81(m.group(1)) >= 2:
        return "counter-pre81:" + core
    m = re.fullmatch(r"(.+?)" + _COUNTER81, core)
    if m and _seg81(m.group(1)) >= 2:
        return "counter-post81:" + core
    # 長散文への要素積み重ね＋尾辞の埋め込み（位置一般）
    if len(core) > 12:
        for i in range(len(core)):
            for w in _BY81.get(core[i], ()):
                if not core.startswith(w, i):
                    continue
                j = i + len(w)
                for w2 in _BY81.get(core[j:j + 1], ()):
                    if core.startswith(w2, j) and core.startswith(
                            _TAIL81, j + len(w2)):
                        return "long-emb81:" + core[i:j + len(w2)]
    return None




# 要素（単独＋事業／合計／部門は通常形）の積み重ね、
# 代名詞・副詞・動詞活用形・漢数字・大字の積み重ねが
# 尾辞・区切り・長音接続・助数詞・挿入・長散文埋め込み等の
# 位置に現れる形を位置と文法の一般形で止める。
# 単独要素＋事業／合計／部門、
# 研究開発部門等の確立形は通す
# 要素の認識用。要素単独＋事業／合計／部門は通常形として通し、
# 二要素以上の積み重ね・文法形の積み重ねが尾辞・区切り・
# 長音接続・助数詞・挿入・長散文埋め込み等の位置に現れる形だけを止める。
_ELEM82 = set(
    "孔雀 白鳥 鴛鴦 翡翠 燕雀 鶯歌 鳩舎 鶏卵 鴨肉 鷹狩 "
    "鸚鵡 烏合 雀色 鶴亀 梟雄 雉鳩 鯛魚 鮪漁 鰹節 鯖缶 "
    "鮭卵 鱈子 鰻重 鯉幟 鮎塩 鰯雲 鯨肉 鮫肌 鱸釣 鯰絵 "
    "鰤照 鮃刺 蝶々 蜂巣 蟻塚 蜘蛛 蜻蛉 蝉時雨 蛍火 蚊帳 "
    "蝗害 蟋蟀 螳螂 蚕糸 蛾眉 蜈蚣 蝸牛 甲虫 驟雨 霙雪 "
    "雹嵐 霧笛 霜柱 露草 虹霓 雷鳴 稲妻 夕立 木枯 春霞 "
    "秋雨 梅雨 時雨 吹雪 漆黒 朱色 藍染 茜色 萌葱 山吹 "
    "藤色 桜色 雪白 炭黒 金箔 銀箔 銅版 鉄骨 鉛色 錫色 "
    "鋸刃 鉋屑 鑿穴 錐先 鋏切 鍬先 鋤鍬 斧柄 槌音 釘打 "
    "針金 糸巻 織機 紡車 轆轤 杵臼 帆船 汽船 漁船 貨車 "
    "客車 電車 馬車 人力車 自転車 飛行機 気球 潜水艦 駆逐艦 巡洋艦 "
    "貨物船 渡船 大根 人参 牛蒡 蓮根 里芋 山芋 南瓜 胡瓜 "
    "茄子 玉葱 白菜 小松菜 春菊 三葉 紫蘇 蕪菁 林檎 蜜柑 "
    "葡萄 桃李 梨園 柿渋 栗林 檸檬 柚子 枇杷 石榴 杏子 "
    "李桃 梅干 苺畑 西瓜 頭蓋 頸椎 肩甲 肋骨 腰椎 膝蓋 "
    "踝骨 指先 掌紋 瞳孔 耳朶 鼻梁 唇紅 歯茎 舌先 喉仏 "
    "立春 啓蟄 春分 穀雨 立夏 小満 芒種 夏至 小暑 大暑 "
    "立秋 処暑 白露 秋分 寒露 霜降 門柱 塀垣 屋根 軒下 "
    "床板 壁紙 窓枠 扉口 階段 廊下 玄関 台所 風呂 便所 "
    "寝室 書斎 硝子 陶器 磁器 漆器 木綿 絹糸 麻布 羊毛 "
    "皮革 紙漉 竹細工 籐編 藁葺 石畳 瓦葺 土壁 爽やかな 麗らかな "
    "滑らかな 柔らかな 軽やかな しなやかな たおやかな 細やかな 密やかな 和らかな ますます いよいよ "
    "だんだん どんどん ぐんぐん すっかり しっかり はっきり くっきり ゆっくり あら まあ "
    "へえ ほう ふうん なるほど やれやれ おっと しまった こら 私 僕 "
    "俺 彼 彼女 我々 皆 誰 何 自分 読ませる 書かせる "
    "聞かせる 話させる 見せる 食べさせる 飲ませる 買わせる 売らせる 作らせる 読める 書ける "
    "聞ける 話せる 見られる 食べられる 飲める 買える 売れる 作れる 読もう 書こう "
    "聞こう 話そう 見よう 食べよう 飲もう 買おう 売ろう 作ろう 読め 書け "
    "聞け 話せ 見よ 食べよ 飲め 買え 売れ 作れ 読めば 書けば "
    "聞けば 話せば 見れば 食べれば 飲めば 買えば 売れば 作れば 読んだ 書いた "
    "聞いた 話した 見た 食べた 飲んだ 買った 売った 作った 読みたい 書きたい "
    "聞きたい 話したい 見たい 食べたい 飲みたい 買いたい 売りたい 作りたい 読みながら 書きながら "
    "聞きながら 話しながら 見ながら 食べながら 飲みながら 買いながら 売りながら 作りながら ".split())
_KATA82 = set(
    "コーラ ソーダ サイダー ラムネ ミルク ココア カフェラテ エスプレッソ カプチーノ モカ "
    "チャイ レモネード スムージー シェイク ジュース ワイン プリン ゼリー ムース タルト "
    "パイ ケーキ クッキー マフィン ドーナツ ワッフル パンケーキ クレープ マカロン フィナンシェ "
    "カヌレ バウムクーヘン パンダ コアラ カンガルー ペンギン フラミンゴ チーター ライオン キリン "
    "シマウマ ゴリラ チンパンジー オランウータン アルパカ ラマ バイソン チューリップ ヒマワリ コスモス "
    "ラベンダー ローズマリー ミント バジル パセリ セロリ レタス トマト キュウリ ピーマン "
    "ニンジン ダイコン キャベツ ジャズ ブルース ロック ポップス クラシック オペラ バレエ "
    "ミュージカル シャンソン カンツォーネ フラメンコ ボサノバ レゲエ テクノ ハウス トランス ドクター "
    "ナース シェフ パティシエ ソムリエ バリスタ デザイナー エンジニア プログラマー アナリスト コンサルタント "
    "マネージャー ディレクター プロデューサー キャスター レポーター マラソン トライアスロン フェンシング ボクシング レスリング "
    "ウェイトリフティング アーチェリー カヌー ボート ヨット サーフィン スケートボード スノーボード クライミング ボルダリング "
    "パルクール バス トラック タクシー バイク スクーター モノレール ロープウェイ ケーブルカー ヘリコプター "
    "ジェット機 プロペラ機 グライダー フェリー クルーザー タンカー ソファ テーブル チェア ベッド "
    "デスク シェルフ キャビネット ワードローブ ドレッサー ミラー ランプ カーテン カーペット クッション "
    "ブランケット ピロー ノート ペン ペンシル マーカー クレヨン パステル スケッチブック キャンバス "
    "パレット ブラシ イーゼル ホッチキス クリップ テープ ノリ ハサミ コーラース プリーン "
    "パンダー ジャーズ ソファーー ノートー バスー マラソンー ドクターー チューリップー ".split())

_ALL82 = _ELEM82 | _KATA82
_BY82 = {}
for _w in _ALL82:
    _BY82.setdefault(_w[0], []).append(_w)
_TAIL82 = ("事業", "部門", "合計", "残高", "内訳", "セグメント",
          "研究所", "倉庫", "本部", "支部", "支店", "営業所", "工場", "店舗",
          "診療所", "保育園", "幼稚園", "図書館", "博物館", "美術館", "水族館", "動物園", "植物園", "遊園地", "競技場", "体育館", "公民館", "集会所", "郵便局", "出張所")
_COUNTER82 = (r"(?:弦|鍵盤|席|部屋|階|棟|区画|筆|反|坪|畳|帖|巻|冊|部|版"
             r"|世帯|会員|従業員|来客|顧客|口座|契約|株式|工場|店舗"
             r"|羽|尾|脚|腕|枝|葉|花|実|粒|滴|泡|星|波|雲|月|日|人|件|個|台|本|枚)数")


def _seg82(s):
    # s 全体を要素列で分割できたときの要素数（最大）、不可なら -1
    best = [-1] * (len(s) + 1)
    best[0] = 0
    for i in range(len(s)):
        if best[i] < 0:
            continue
        for w in _BY82.get(s[i], ()):
            if s.startswith(w, i):
                j = i + len(w)
                best[j] = max(best[j], best[i] + 1)
    return best[len(s)]


def _stack82(s):
    if _seg82(s) >= 2:
        return True
    return any(s.endswith(t) and _seg82(s[:-len(t)]) >= 2
               for t in _TAIL82)


def _kata_near82(s):
    # カタカナ要素が間隔2字以内で二つ現れる形（挿入で割れた
    # 積み重ねを含む）。単独要素＋事業／合計は通常形なので通し、
    # 長散文中に離れて現れる要素の組は止めない
    spans, i = [], 0
    while i < len(s):
        hit = ""
        for w in _BY82.get(s[i], ()):
            if w in _KATA82 and len(w) > len(hit) and s.startswith(w, i):
                hit = w
        if hit:
            spans.append((i, i + len(hit)))
            i += len(hit)
        else:
            i += 1
    return any(b[0] - a[1] <= 2 for a, b in zip(spans, spans[1:]))


def _extra_element_stop82(s, depth=0):
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    if not core or core in ("個別開示項目", "公表市場価格"):
        return None
    if core.endswith(("株式会社", "有限会社", "合同会社", "有限公司")):
        return None
    # 要素積み重ね＋集計・組織尾辞、区切り（・とや）接続、
    # 長音接続・の／と挿入（1字除くと積み重ねになる形）、
    # カタカナ要素の二つ以上の出現（挿入で割れた形を含む）
    if _stack82(core):
        return "elem-stack82:" + core
    if re.search(r"[・とや]", core) and _stack82(
            re.sub(r"[・とや]", "", core)):
        return "elem-sep82:" + core
    for i, ch in enumerate(core):
        if ch in "ーのと" and _stack82(core[:i] + core[i + 1:]):
            return "elem-ins82:" + core
    if _kata_near82(core):
        return "kata-occur82:" + core
    # 漢数字・大字の積み重ね＋尾辞
    if re.fullmatch(r"(?:[一二三四五六七八九十百千万億兆京垓廿卅卌]{2,}"
                    r"|[壱弐参肆伍陸漆捌玖拾佰仟萬億兆京垓壹貳參]{2,})"
                    r"(事業|部門|合計|残高|内訳|セグメント)", core):
        return "kanjinum-stack82:" + core
    # 助数詞複合語の前置・後置＋要素積み重ね
    m = re.fullmatch(_COUNTER82 + r"(.+)", core)
    if m and _seg82(m.group(1)) >= 2:
        return "counter-pre82:" + core
    m = re.fullmatch(r"(.+?)" + _COUNTER82, core)
    if m and _seg82(m.group(1)) >= 2:
        return "counter-post82:" + core
    # 長散文への要素積み重ね＋尾辞の埋め込み（位置一般）
    if len(core) > 12:
        for i in range(len(core)):
            for w in _BY82.get(core[i], ()):
                if not core.startswith(w, i):
                    continue
                j = i + len(w)
                for w2 in _BY82.get(core[j:j + 1], ()):
                    if core.startswith(w2, j) and core.startswith(
                            _TAIL82, j + len(w2)):
                        return "long-emb82:" + core[i:j + len(w2)]
    return None




# 要素（単独＋事業／合計／部門は通常形）の積み重ね、
# 代名詞・副詞・動詞活用形・漢数字のの挿入等が
# 尾辞・区切り・長音接続・挿入・長散文埋め込み等の
# 位置に現れる形を位置と文法の一般形で止める。
# 単独要素＋事業／合計／部門、
# 研究開発部門等の確立形は通す
# 要素の認識用。要素単独＋事業／合計／部門は通常形として通し、
# 二要素以上の積み重ね・文法形の積み重ねが尾辞・区切り・
# 長音接続・の／と挿入・長散文埋め込み等の位置に現れる形だけを止める。
_ELEM83 = set(
    "彗星 流星 惑星 恒星 銀河 星雲 日食 月食 潮汐 極光 隕石 小惑星 衛星 軌道 天球 黄道 石英 長石 雲母 "
    "方解石 蛍石 石膏 滑石 黒曜石 玄武岩 花崗岩 大理石 石灰岩 砂岩 泥岩 片麻岩 安山岩 真珠 珊瑚 琥珀 翡翠玉 "
    "瑪瑙 水晶 紫水晶 黄玉 柘榴石 蛋白石 猫目石 月長石 日長石 緑柱石 金剛石 青玉 三味線 尺八 箏曲 琵琶 太鼓 "
    "笛子 胡弓 篠笛 能管 龍笛 篳篥 笙笛 鉦鼓 拍子木 木魚 鈴緒 剣道 柔道 空手 合気道 弓道 薙刀 槍術 棒術 "
    "居合 抜刀 相撲 拳法 太極拳 少林寺 忍術 馬術 渓谷 峡谷 高原 盆地 平野 丘陵 砂丘 岬角 半島 群島 礁湖 "
    "三角州 扇状地 台地 崖地 洞窟 松林 杉林 檜林 竹林 梅林 桜林 楓林 銀杏 欅木 樫木 楢木 栗木 柿木 桃木 "
    "梨木 杏木 牡丹 芍薬 菖蒲 杜若 紫陽花 向日葵 朝顔 夕顔 桔梗 竜胆 撫子 女郎花 藤袴 薄荷 紫苑 秋桜 人参薬 "
    "甘草 当帰 芍薬根 茯苓 桂皮 生姜 山椒 胡椒 唐辛子 八角 丁子 肉桂 陳皮 大棗 枸杞 蕎麦 饂飩 素麺 冷麦 "
    "拉麺 焼麺 素麺汁 蕎麦湯 饂飩粉 麺棒 麺台 麺箱 麺鉢 麺皿 麺箸 麺汁 清酒 焼酎 泡盛 味醂 甘酒 濁酒 古酒 "
    "新酒 原酒 生酒 火入酒 樽酒 瓶酒 缶酒 梅酒 果実酒 煎茶 抹茶 玉露 番茶 玄米茶 焙茶 烏龍茶 紅茶 白茶 黄茶 "
    "黒茶 花茶 薬茶 麦茶 杜仲茶 柿葉茶 織物 染物 絞染 型染 友禅 絣織 紬織 縮緬 羽二重 綸子 繻子 錦織 綾織 "
    "平織 斜文織 朱子織 泳がせる 走らせる 歩かせる 跳ばせる 投げさせる 蹴らせる 打たせる 捕らせる 渡らせる "
    "登らせる 泳げる 走れる 歩ける 跳べる 投げられる 蹴れる 打てる 捕れる 渡れる 登れる 泳ごう 走ろう 歩こう "
    "跳ぼう 投げよう 蹴ろう 打とう 捕ろう 渡ろう 登ろう 泳げ 走れ 歩け 跳べ 投げよ 蹴れ 打て 捕れ 渡れ 登れ "
    "泳げば 走れば 歩けば 跳べば 投げれば 蹴れば 打てば 捕れば 渡れば 登れば 泳いだ 走った 歩いた 跳んだ 投げた "
    "蹴った 打った 捕った 渡った 登った 泳ぎたい 走りたい 歩きたい 跳びたい 投げたい 蹴りたい 打ちたい 捕りたい "
    "渡りたい 登りたい 泳ぎながら 走りながら 歩きながら 跳びながら 投げながら 蹴りながら 打ちながら 捕りながら "
    "渡りながら 登りながら さくら もみじ つばき あじさい ひまわり たんぽぽ すみれ なでしこ ききょう りんどう "
    "あなた あんた お前 貴方 君たち 私たち 僕たち 彼ら 彼女ら 皆さん とても かなり ずいぶん なかなか わりと "
    "けっこう すごく めちゃくちゃ ほんとうに まことに ".split())
_KATA83 = set(
    "アボカド マンゴー パパイヤ グァバ ライチ ドリアン マンゴスチン ランブータン パッションフルーツ ドラゴンフルーツ "
    "キウイ プラム ネクタリン アプリコット チェリー ブルーベリー カルボナーラ ペペロンチーノ ボロネーゼ "
    "アマトリチャーナ プッタネスカ アラビアータ ジェノベーゼ ナポリタン ミートソース ペスカトーレ ボンゴレ "
    "カルパッチョ ブルスケッタ フォカッチャ チアバタ グリッシーニ エスプレッソマシン ドリッパー ケトル ミル タンパー "
    "ピッチャー サーバー フィルター スケール タイマー グラインダー ロースター クーラー シーラー ラベラー パッカー "
    "アコーディオン バンジョー マンドリン ウクレレ ハーモニカ クラリネット オーボエ ファゴット ホルン トロンボーン "
    "チューバ コントラバス チェロ ビオラ ハープ チェンバロ スノーモービル ジェットスキー パラグライダー "
    "ハンググライダー スカイダイビング バンジージャンプ ラフティング カヤック カナディアンカヌー スタンドアップパドル "
    "ウィンドサーフィン カイトサーフィン ウェイクボード 水上スキー モーターボート セーリング プロジェクター スクリーン "
    "スピーカー アンプ ミキサー マイク ヘッドホン イヤホン レコーダー プレーヤー チューナー アンテナ ケーブル "
    "アダプター バッテリー チャージャー シャンプー コンディショナー トリートメント ボディソープ ハンドソープ "
    "クレンジング ローション エッセンス クリーム マスク スクラブ ピーリング サンスクリーン ファンデーション "
    "リップスティック マスカラ セーター カーディガン パーカー トレーナー シャツ ブラウス ワンピース スカート パンツ "
    "ジーンズ ショーツ ジャケット コート ダウン ベスト マフラー スニーカー ブーツ サンダル パンプス ローファー "
    "モカシン スリッポン ハイカット ランニングシューズ トレッキングシューズ クライミングシューズ サイクリングシューズ "
    "ゴルフシューズ スパイク ヒール フラットシューズ ダイヤモンド ルビー サファイア エメラルド アメジスト トパーズ "
    "ガーネット オパール ターコイズ ラピスラズリ ムーンストーン ペリドット アクアマリン タンザナイト "
    "アレキサンドライト モルガナイト アボカドー マンゴーー パパイヤー グァバー ライチー ドリアンー マンゴスチンー "
    "ランブータンー パッションフルーツー ドラゴンフルーツー キウイー プラムー ネクタリンー アプリコットー チェリーー "
    "ブルーベリーー カルボナーラー ペペロンチーノー ボロネーゼー アマトリチャーナー プッタネスカー アラビアーター "
    "ジェノベーゼー ナポリタンー ミートソースー ペスカトーレー ボンゴレー カルパッチョー ブルスケッター フォカッチャー "
    "チアバター グリッシーニー エスプレッソマシンー ドリッパーー ケトルー ミルー タンパーー ピッチャーー サーバーー "
    "フィルターー スケールー タイマーー グラインダーー ロースターー クーラーー シーラーー ラベラーー パッカーー "
    "アコーディオンー バンジョーー マンドリンー ウクレレー ハーモニカー クラリネットー オーボエー ファゴットー "
    "ホルンー トロンボーンー チューバー コントラバスー チェロー ビオラー ハープー チェンバロー スノーモービルー "
    "ジェットスキーー パラグライダーー ハンググライダーー スカイダイビングー バンジージャンプー ラフティングー "
    "カヤックー カナディアンカヌーー スタンドアップパドルー ウィンドサーフィンー カイトサーフィンー ウェイクボードー "
    "水上スキーー モーターボートー セーリングー プロジェクターー スクリーンー スピーカーー アンプー ミキサーー "
    "マイクー ヘッドホンー イヤホンー レコーダーー プレーヤーー チューナーー アンテナー ケーブルー アダプターー "
    "バッテリーー チャージャーー シャンプーー コンディショナーー トリートメントー ボディソープー ハンドソープー "
    "クレンジングー ローションー エッセンスー クリームー マスクー スクラブー ピーリングー サンスクリーンー "
    "ファンデーションー リップスティックー マスカラー セーターー カーディガンー パーカーー トレーナーー シャツー "
    "ブラウスー ワンピースー スカートー パンツー ジーンズー ショーツー ジャケットー コートー ダウンー ベストー "
    "マフラーー スニーカーー ブーツー サンダルー パンプスー ローファーー モカシンー スリッポンー ハイカットー "
    "ランニングシューズー トレッキングシューズー クライミングシューズー サイクリングシューズー ゴルフシューズー "
    "スパイクー ヒールー フラットシューズー ダイヤモンドー ルビーー サファイアー エメラルドー アメジストー トパーズー "
    "ガーネットー オパールー ターコイズー ラピスラズリー ムーンストーンー ペリドットー アクアマリンー タンザナイトー "
    "アレキサンドライトー モルガナイトー ".split())

_ALL83 = _ELEM83 | _KATA83
_BY83 = {}
for _w in _ALL83:
    _BY83.setdefault(_w[0], []).append(_w)
_TAIL83 = ("事業", "部門", "合計", "残高", "内訳", "セグメント",
          "道場", "劇場", "映画館", "温泉宿", "旅館", "民宿", "農園",
          "牧場", "漁港", "空港", "駅舎", "灯台", "城郭", "神社",
          "寺院", "教会")


def _seg83(s):
    best = [-1] * (len(s) + 1)
    best[0] = 0
    for i in range(len(s)):
        if best[i] < 0:
            continue
        for w in _BY83.get(s[i], ()):
            if s.startswith(w, i):
                j = i + len(w)
                best[j] = max(best[j], best[i] + 1)
    return best[len(s)]


def _stack83(s):
    if _seg83(s) >= 2:
        return True
    return any(s.endswith(t) and _seg83(s[:-len(t)]) >= 2
               for t in _TAIL83)


def _kata_near83(s):
    # カタカナ要素が間隔3字以内で二つ現れる形（挿入で割れた
    # 積み重ねを含む）。単独要素＋事業／合計は通常形なので通す
    spans, i = [], 0
    while i < len(s):
        hit = ""
        for w in _BY83.get(s[i], ()):
            if w in _KATA83 and len(w) > len(hit) and s.startswith(w, i):
                hit = w
        if hit:
            spans.append((i, i + len(hit)))
            i += len(hit)
        else:
            i += 1
    return any(b[0] - a[1] <= 3 for a, b in zip(spans, spans[1:]))


def _extra_element_stop83(s, depth=0):
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    if not core or core in ("個別開示項目", "公表市場価格"):
        return None
    if core.endswith(("株式会社", "有限会社", "合同会社", "有限公司")):
        return None
    # 要素積み重ね＋集計・組織尾辞、区切り（・とや）接続、
    # 長音接続・の／と挿入（1字除くと積み重ねになる形）、
    # カタカナ要素の近接出現（挿入で割れた形を含む）
    if _stack83(core):
        return "elem-stack83:" + core
    if re.search(r"[・とや]", core) and _stack83(
            re.sub(r"[・とや]", "", core)):
        return "elem-sep83:" + core
    for i, ch in enumerate(core):
        if ch in "ーのと" and _stack83(core[:i] + core[i + 1:]):
            return "elem-ins83:" + core
    if _kata_near83(core):
        return "kata-occur83:" + core
    # 漢数字のの挿入＋尾辞（一の二事業の形）
    if re.fullmatch(r"[一二三四五六七八九十]の[一二三四五六七八九十]"
                    r"(事業|部門|合計|残高|内訳|セグメント)", core):
        return "kanjinum-no83:" + core
    # 長散文への要素積み重ね（尾辞の有無によらない）の埋め込み
    if len(core) > 12:
        for i in range(len(core)):
            for w in _BY83.get(core[i], ()):
                if not core.startswith(w, i):
                    continue
                j = i + len(w)
                for w2 in _BY83.get(core[j:j + 1], ()):
                    if core.startswith(w2, j):
                        return "long-emb83:" + core[i:j + len(w2)]
    return None




# 要素（単独＋事業／合計／部門は通常形）の積み重ね、
# 漢数字・大字・大数の接続、長音の重なり等が
# 尾辞・区切り・長音接続・挿入・近接・長散文埋め込み等の
# 位置に現れる形を位置と文法の一般形で止める。
# 単独要素＋事業／合計／部門、
# 研究開発部門等の確立形は通す
# 要素の認識用。要素単独＋事業／合計／部門は通常形として通し、
# 二要素以上の積み重ね・漢数字の接続・長音の重なり等が
# 尾辞・区切り・長音接続・挿入・近接・長散文埋め込み等の
# 位置に現れる形だけを位置と文法の一般形で止める。
_ELEM84 = set(
    "蜜蜂 蟻巣 螢火 天道虫 鈴虫 松虫 蟷螂 飛蝗 蚕蛾 蚯蚓 蝸牛 蛞蝓 水黽 蜉蝣 蟻地獄 蜘蛛巣 鮪鰹 鯖鯵 あかね あおい やや ほぼ "
    "泳がない 走らない 歩かない 跳ばない 投げない 蹴らない 打たない 捕らない 渡らない 登らない ".split())
_KATA84 = set(
    "チワワ プードル ダックスフンド ポメラニアン シベリアンハスキー ゴールデンレトリバー ラブラドール ブルドッグ ビーグル コーギー 柴犬 "
    "秋田犬 ボーダーコリー シェパード ドーベルマン グレートデーン ペルシャ シャム メインクーン ラグドール ブリティッシュショートヘア "
    "アメリカンショートヘア スコティッシュフォールド マンチカン ベンガル アビシニアン ロシアンブルー ノルウェージャンフォレストキャット "
    "サイベリアン スフィンクス バーマン ヒマラヤン ティラノサウルス トリケラトプス ステゴサウルス ブラキオサウルス ヴェロキラプトル "
    "プテラノドン イグアノドン アンキロサウルス パラサウロロフス スピノサウルス アロサウルス ディプロドクス アパトサウルス "
    "パキケファロサウルス テリジノサウルス オヴィラプトル カマンベール ゴーダ エダム パルミジャーノ モッツァレラ チェダー ブリーチーズ "
    "ロックフォール ゴルゴンゾーラ エメンタール グリュイエール マスカルポーネ リコッタ フェタ ハルミ カッテージ バゲット クロワッサン "
    "ブリオッシュ カンパーニュ フォカッチャパン チャバタパン ベーグル プレッツェル シナモンロール デニッシュ マフィン スコーン "
    "バターロール コッペパン メロンパン アンパン シャルドネ ソーヴィニヨンブラン リースリング ピノノワール カベルネソーヴィニヨン メルロー "
    "シラー グルナッシュ テンプラニーリョ サンジョヴェーゼ ネッビオーロ バルベーラ ジンファンデル マルベック カルメネール ピノグリ "
    "ワルツダンス タンゴダンス サンバダンス ルンバダンス チャチャチャ ジルバ クイックステップ スローフォックストロット パソドブレ ジャイブ "
    "サルサダンス バチャータ メレンゲダンス フラメンコ バレエダンス ヒップホップダンス チェスゲーム 将棋盤 囲碁盤 オセロゲーム "
    "バックギャモン ドミノゲーム トランプゲーム ポーカーゲーム ブラックジャック ルーレットゲーム バカラゲーム スロットゲーム ビンゴゲーム "
    "ダーツゲーム ビリヤード ボウリング ジャズミュージック ブルースミュージック ロックミュージック ポップミュージック クラシックミュージック "
    "ヒップホップミュージック レゲエミュージック カントリーミュージック フォークミュージック ソウルミュージック ファンクミュージック "
    "ディスコミュージック テクノミュージック ハウスミュージック トランスミュージック アンビエント パイソン言語 ジャバ言語 ルビー言語 "
    "ゴーラング ラスト言語 スイフト言語 コトリン言語 タイプスクリプト ジャバスクリプト ピーエイチピー シーシャープ エフシャープ スカラ言語 "
    "ハスケル言語 アーラング エリクサー ".split())

_KATA84 |= {w + "ー" for w in list(_KATA84)} | {"バゲッター"}
_ALL84 = _ELEM84 | _KATA84
_BY84 = {}
for _w in _ALL84:
    _BY84.setdefault(_w[0], []).append(_w)
_TAIL84 = ("事業", "部門", "合計", "残高", "内訳", "セグメント",
          "水族館", "動物園", "植物園", "美術館", "博物館", "図書館",
          "体育館", "公民館", "保育園", "幼稚園", "小学校", "中学校",
          "高等学校", "大学院", "研究所", "試験場")
_NUM84 = "一二三四五六七八九十百千万億兆京垓秭穰溝壱弐参肆伍陸漆捌玖拾"


def _seg84(s):
    best = [-1] * (len(s) + 1)
    best[0] = 0
    for i in range(len(s)):
        if best[i] < 0:
            continue
        for w in _BY84.get(s[i], ()):
            if s.startswith(w, i):
                j = i + len(w)
                best[j] = max(best[j], best[i] + 1)
    return best[len(s)]


def _stack84(s):
    if _seg84(s) >= 2:
        return True
    return any(s.endswith(t) and _seg84(s[:-len(t)]) >= 2
               for t in _TAIL84)


def _near84(s):
    # 要素が間隔6字以内で二つ現れる形（挿入・注記で割れた
    # 積み重ね、長散文への埋め込みを含む）。単独要素は通す
    spans, i = [], 0
    while i < len(s):
        hit = ""
        for w in _BY84.get(s[i], ()):
            if len(w) > len(hit) and s.startswith(w, i):
                hit = w
        if hit:
            spans.append((i, i + len(hit)))
            i += len(hit)
        else:
            i += 1
    return any(b[0] - a[1] <= 6 for a, b in zip(spans, spans[1:]))


def _extra_element_stop84(s, depth=0):
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    if not core or core in ("個別開示項目", "公表市場価格"):
        return None
    if core.endswith(("株式会社", "有限会社", "合同会社", "有限公司")):
        return None
    # 要素積み重ね＋集計・組織尾辞、区切り接続、
    # 長音接続・の／と挿入（1字除くと積み重ねになる形）、
    # 要素の近接出現（挿入で割れた形・長散文埋め込みを含む）
    if _stack84(core):
        return "elem-stack84:" + core
    if re.search(r"[・とや]", core) and _stack84(
            re.sub(r"[・とや]", "", core)):
        return "elem-sep84:" + core
    for i, ch in enumerate(core):
        if ch in "ーのと" and _stack84(core[:i] + core[i + 1:]):
            return "elem-ins84:" + core
    if _near84(core):
        return "elem-near84:" + core
    # 漢数字・大字・大数のの／と／や接続（繰り返しを含む）と
    # 大数の積み重ね＋尾辞
    tail = "(?:" + "|".join(_TAIL84) + ")"
    if re.fullmatch(r"[%s](?:[のとや][%s])+" % (_NUM84, _NUM84)
                    + tail, core):
        return "kanjinum-conn84:" + core
    if re.fullmatch(r"[百千万億兆京垓秭穰溝]{2,}" + tail, core):
        return "kanjinum-stack84:" + core
    # 長音の重なり（単独要素＋長音1字は通常形として通す）
    if re.search(r"ー{3,}", core):
        return "choon-repeat84:" + core
    return None




# 要素（単独＋事業／合計／部門は通常形）の積み重ね、
# 漢数字・大字・大数の接続、長音の重なり等が
# 尾辞・区切り・長音接続・挿入・近接・長散文埋め込み等の
# 位置に現れる形を位置と文法の一般形で止める。
# 単独要素＋事業／合計／部門、
# 研究開発部門等の確立形は通す
# 要素の認識用。要素単独＋事業／合計／部門は通常形として通し、
# 二要素以上の積み重ね・漢数字の接続・長音の重なり等が
# 尾辞・区切り・長音接続・挿入・近接・長散文埋め込み等の
# 位置に現れる形だけを位置と文法の一般形で止める。
_ELEM85 = set(
    "牡丹花 芍薬花 菊花壇 玄武岩 花崗岩 彗星 かなり 相当に 急激に 顕著に そらいろ うみいろ ".split())
_KATA85 = set(
    "アクアマリン アネモネ アペロールスプリッツ アメジスト イエローカレー エメラルド オオワシ オパールホワイト オレガノ オーボエ "
    "キーマカレー クラリネット クロッカス グラジオラス グリーンカレー コウノトリ コリアンダー コンキリエ ゴルフクラブ サグカレー "
    "サファイアブルー スイセン スパゲッティ セージリーフ タイムリーフ タリアテッレ ダイキリ ダイヤモンド ダリア チェロ チューリップ "
    "ツル テニスラケット トパーズイエロー トライアスロン ネグローニ ハクチョウ ハヤブサ バジルリーフ バターチキンカレー バドミントン "
    "パセリ パネーンカレー ヒヤシンス ファゴット ファルファッレ フェットチーネ フジッリ フラミンゴ フルート ペリカン ペンギン "
    "ペンネリガーテ マッサマンカレー マティーニ マラソン マルガリータ マンハッタン ミントリーフ モスコミュール モヒート "
    "ラナンキュラス リングイネ ルビーレッド レッドカレー ローズマリー ヴァイオリン ヴィオラ ".split())
_KATA85 |= {w + "ー" for w in list(_KATA85)}
_ALL85 = _ELEM85 | _KATA85
_BY85 = {}
for _w in _ALL85:
    _BY85.setdefault(_w[0], []).append(_w)
_TAIL85 = ("事業", "部門", "合計", "残高", "内訳", "セグメント",
          "水族館", "動物園", "植物園", "美術館", "博物館", "図書館",
          "体育館", "公民館", "保育園", "幼稚園", "小学校", "中学校",
          "高等学校", "大学院", "研究所", "試験場")
_NUM85 = "一二三四五六七八九十百千万億兆京垓秭穰溝澗正載極劫洞廿卅卌零壱弐参肆伍陸漆捌玖拾"


def _seg85(s):
    best = [-1] * (len(s) + 1)
    best[0] = 0
    for i in range(len(s)):
        if best[i] < 0:
            continue
        for w in _BY85.get(s[i], ()):
            if s.startswith(w, i):
                j = i + len(w)
                best[j] = max(best[j], best[i] + 1)
    return best[len(s)]


def _stack85(s):
    if _seg85(s) >= 2:
        return True
    return any(s.endswith(t) and _seg85(s[:-len(t)]) >= 2
               for t in _TAIL85)


def _near85(s):
    # 要素が間隔6字以内で二つ現れる形（挿入・注記で割れた
    # 積み重ね、長散文への埋め込みを含む）。単独要素は通す
    spans, i = [], 0
    while i < len(s):
        hit = ""
        for w in _BY85.get(s[i], ()):
            if len(w) > len(hit) and s.startswith(w, i):
                hit = w
        if hit:
            spans.append((i, i + len(hit)))
            i += len(hit)
        else:
            i += 1
    return any(b[0] - a[1] <= 6 for a, b in zip(spans, spans[1:]))


def _extra_element_stop85(s, depth=0):
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    if not core or core in ("個別開示項目", "公表市場価格"):
        return None
    if core.endswith(("株式会社", "有限会社", "合同会社", "有限公司")):
        return None
    # 要素積み重ね＋集計・組織尾辞、区切り接続、
    # 長音接続・の／と挿入（1字除くと積み重ねになる形）、
    # 要素の近接出現（挿入で割れた形・長散文埋め込みを含む）
    if _stack85(core):
        return "elem-stack85:" + core
    if re.search(r"[・とや]", core) and _stack85(
            re.sub(r"[・とや]", "", core)):
        return "elem-sep85:" + core
    for i, ch in enumerate(core):
        if ch in "ーのと" and _stack85(core[:i] + core[i + 1:]):
            return "elem-ins85:" + core
    if _near85(core):
        return "elem-near85:" + core
    # 漢数字・大字・大数のの／と／や接続（繰り返しを含む）と
    # 大数の積み重ね＋尾辞
    tail = "(?:" + "|".join(_TAIL85) + ")"
    if re.fullmatch(r"[%s](?:[のとや][%s])+" % (_NUM85, _NUM85)
                    + tail, core):
        return "kanjinum-conn85:" + core
    if re.fullmatch(r"[%s]{2,}" % _NUM85 + tail, core):
        return "kanjinum-stack85:" + core
    # 長音の重なり（単独要素＋長音1字は通常形として通す）
    if re.search(r"ー{3,}", core):
        return "choon-repeat85:" + core
    return None




# 要素（単独＋事業／合計／部門は通常形）の積み重ね、
# 丸囲み字・大数の区切り接続、長音の重なり等が
# 尾辞・区切り・長音接続・挿入・近接・間隔を空けた対・
# 長散文埋め込み等の
# 位置に現れる形を位置と文法の一般形で止める。
# 単独要素＋事業／合計／部門、
# 研究開発部門等の確立形は通す
# 要素の認識用。要素単独＋事業／合計／部門は通常形として通し、
# 二要素以上の積み重ね・丸囲み字や大数の区切り接続等が
# 尾辞・区切り・長音接続・挿入・近接・間隔を空けた対・
# 長散文埋め込み等の位置に現れる形だけを
# 位置と文法の一般形で止める。
_ELEM86 = set(
    "客船船室 貨物船倉 渡船場前 帆船甲板 汽船煙突 真鯛 鰹節 味噌汁 "
    "醤油味 高原台 渓谷底 天守閣 櫓門前 あかいろ あおいろ "
    "めっきり すっかり 知れる 見られる ".split())
_KATA86 = set(
    "カマンベール ブリーチーズ ゴーダチーズ チェダーチーズ パルメザン モッツァレラ "
    "リコッタ マスカルポーネ シャルドネ ソーヴィニヨンブラン リースリング ピノノワール "
    "カベルネソーヴィニヨン メルロー シラー グルナッシュ タンゴ サンバ "
    "ルンバ チャチャチャ ジルバ マンボ ボサノバ フラメンコ "
    "ウエスタン サスペンス ホラー映画 コメディ映画 ドラマ映画 アクション映画 "
    "ミュージカル映画 アニメ映画 ヘリコプター グライダー バルーン ヨット "
    "カヌー カヤック サーフボード スケートボード テレビ ラジオ "
    "エアコン トースター コーヒーメーカー ミキサー ジューサー ドライヤー "
    "ラピスラズリ マラカイト ターコイズ コーラル ジェイド オニキス "
    "アゲート ジャスパー オウム インコ カナリア ブンチョウ "
    "キンカチョウ セキセイインコ オカメインコ コザクラインコ ポピー デイジー "
    "バイオレット パンジー ビオラ ペチュニア マリーゴールド サルビア "
    "パパイヤ ドラゴンフルーツ ライチ ランブータン マンゴスチン ドリアン "
    "ジャックフルーツ パッションフルーツ ".split())
_KATA86 |= {w + "ー" for w in list(_KATA86)}
_ALL86 = _ELEM86 | _KATA86
_BY86 = {}
for _w in _ALL86:
    _BY86.setdefault(_w[0], []).append(_w)
_TAIL86 = ("事業", "部門", "合計", "残高", "内訳", "セグメント",
          "水族館", "動物園", "植物園", "美術館", "博物館", "図書館",
          "体育館", "公民館", "保育園", "幼稚園", "小学校", "中学校",
          "高等学校", "大学院", "研究所", "試験場")
_NUM86 = "一二三四五六七八九十百千万億兆京垓秭穰溝澗正載極劫洞廿卅卌零壱弐参肆伍陸漆捌玖拾"


def _seg86(s):
    best = [-1] * (len(s) + 1)
    best[0] = 0
    for i in range(len(s)):
        if best[i] < 0:
            continue
        for w in _BY86.get(s[i], ()):
            if s.startswith(w, i):
                j = i + len(w)
                best[j] = max(best[j], best[i] + 1)
    return best[len(s)]


def _stack86(s):
    if _seg86(s) >= 2:
        return True
    return any(s.endswith(t) and _seg86(s[:-len(t)]) >= 2
               for t in _TAIL86)


def _spans86(s):
    spans, i = [], 0
    while i < len(s):
        hit = ""
        for w in _BY86.get(s[i], ()):
            if len(w) > len(hit) and s.startswith(w, i):
                hit = w
        if hit:
            spans.append((i, i + len(hit)))
            i += len(hit)
        else:
            i += 1
    return spans


def _near86(s):
    # 要素が間隔6字以内で二つ現れる形（挿入・注記で割れた
    # 積み重ね、長散文への埋め込みを含む）。単独要素は通す
    spans = _spans86(s)
    return any(b[0] - a[1] <= 6 for a, b in zip(spans, spans[1:]))


def _extra_element_stop86(s, depth=0):
    raw = (s or "").strip().rstrip("。")
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    if not core or core in ("個別開示項目", "公表市場価格"):
        return None
    if core.endswith(("株式会社", "有限会社", "合同会社", "有限公司")):
        return None
    # 丸囲み字の積み重ね・区切り接続（正規化前の字形で判定。
    # 単独の丸囲み字＋尾辞は通す）
    if re.search(r"[\u3200-\u32ff]{2,}", raw) or re.search(
            r"[\u3200-\u32ff]・[\u3200-\u32ff]", raw):
        return "circled-stack86:" + core
    # 要素積み重ね＋集計・組織尾辞、区切り接続、
    # 長音接続・の／と挿入（1字除くと積み重ねになる形）、
    # 要素の近接出現（挿入で割れた形・長散文埋め込みを含む）、
    # 尾辞で終わる形での要素の対（間隔を空けた積み重ね）
    if _stack86(core):
        return "elem-stack86:" + core
    if re.search(r"[・とや]", core) and _stack86(
            re.sub(r"[・とや]", "", core)):
        return "elem-sep86:" + core
    for i, ch in enumerate(core):
        if ch in "ーのと" and _stack86(core[:i] + core[i + 1:]):
            return "elem-ins86:" + core
    if _near86(core):
        return "elem-near86:" + core
    if core.endswith(_TAIL86) and len(_spans86(core)) >= 2:
        return "elem-pair86:" + core
    # 漢数字・大字・大数のの／と／や／・接続（繰り返しを含む）と
    # 大数の積み重ね＋尾辞
    tail = "(?:" + "|".join(_TAIL86) + ")"
    if re.fullmatch(r"[%s](?:[のとや・][%s])+" % (_NUM86, _NUM86)
                    + tail, core):
        return "kanjinum-conn86:" + core
    if re.fullmatch(r"[%s]{2,}" % _NUM86 + tail, core):
        return "kanjinum-stack86:" + core
    # 長音の重なり（単独要素＋長音1字は通常形として通す）
    if re.search(r"ー{3,}", core):
        return "choon-repeat86:" + core
    return None




# 要素（単独＋事業／合計／部門は通常形）の積み重ね、
# 丸英字の区切り接続、動詞活用語尾の反復等が
# 尾辞・区切り・長音接続・挿入・近接・間隔を空けた対・
# 長散文埋め込み等の
# 位置に現れる形を位置と文法の一般形で止める。
# 単独要素＋事業／合計／部門、
# 研究開発部門等の確立形は通す
# 要素の認識用。要素単独＋事業／合計／部門は通常形として通し、
# 二要素以上の積み重ね・丸囲み字や大数の区切り接続等が
# 尾辞・区切り・長音接続・挿入・近接・間隔を空けた対・
# 長散文埋め込み等の位置に現れる形だけを
# 位置と文法の一般形で止める。
_ELEM87 = set(
    "銀河系 星雲団 惑星帯 衛星軌 流星群 隕石坑 積乱雲 層積雲 "
    "こちら そちら りんご みかん ".split())
_KATA87 = set(
    "サッカー バスケットボール バレーボール テニス バドミントン "
    "ハンドボール ラグビー アイスホッケー バイオリン チェロ ビオラ "
    "コントラバス フルート クラリネット オーボエ ファゴット "
    "クッキー ビスケット クラッカー ウエハース マドレーヌ "
    "フィナンシェ カヌレ マカロン エスプレッソ カプチーノ "
    "カフェラテ モカ ココア ミルクティー レモンティー ハーブティー "
    "ソファ テーブル チェア ベッド ドレッサー ワードローブ "
    "ブックシェルフ キャビネット ノート ペンケース "
    "シャープペンシル ボールペン マーカー クレヨン パステル "
    "スケッチブック ドライバー レンチ プライヤー ハンマー ドリル "
    "グラインダー サンダー コンプレッサー バジル オレガノ タイム "
    "ローズマリー セージ ミント パセリ ディル ペルシャ シャム "
    "メインクーン ラグドール スコティッシュフォールド "
    "ロシアンブルー ベンガル アビシニアン ジャズ ブルース ロック "
    "ポップス クラシック カントリー フォーク レゲエ ".split())
_KATA87 |= {w + "ー" for w in list(_KATA87)}
_ALL87 = _ELEM87 | _KATA87
_BY87 = {}
for _w in _ALL87:
    _BY87.setdefault(_w[0], []).append(_w)
_TAIL87 = ("事業", "部門", "合計", "残高", "内訳", "セグメント",
          "競技場", "演奏会場", "展示会場", "集会場", "講演会場",
          "練習場", "訓練場", "作業場", "保管庫", "貯蔵庫",
          "冷蔵庫", "冷凍庫", "温室棟", "畜舎棟", "鶏舎棟", "牛舎棟")


def _seg87(s):
    best = [-1] * (len(s) + 1)
    best[0] = 0
    for i in range(len(s)):
        if best[i] < 0:
            continue
        for w in _BY87.get(s[i], ()):
            if s.startswith(w, i):
                j = i + len(w)
                best[j] = max(best[j], best[i] + 1)
    return best[len(s)]


def _stack87(s):
    if _seg87(s) >= 2:
        return True
    return any(s.endswith(t) and _seg87(s[:-len(t)]) >= 2
               for t in _TAIL87)


def _spans87(s):
    spans, i = [], 0
    while i < len(s):
        hit = ""
        for w in _BY87.get(s[i], ()):
            if len(w) > len(hit) and s.startswith(w, i):
                hit = w
        if hit:
            spans.append((i, i + len(hit)))
            i += len(hit)
        else:
            i += 1
    return spans


def _near87(s):
    # 要素が間隔6字以内で二つ現れる形（挿入・注記で割れた
    # 積み重ね、長散文への埋め込みを含む）。単独要素は通す
    spans = _spans87(s)
    return any(b[0] - a[1] <= 6 for a, b in zip(spans, spans[1:]))


def _extra_element_stop87(s, depth=0):
    raw = (s or "").strip().rstrip("。")
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    if not core or core in ("個別開示項目", "公表市場価格"):
        return None
    if core.endswith(("株式会社", "有限会社", "合同会社", "有限公司")):
        return None
    # 丸囲み字の積み重ね・区切り接続（正規化前の字形で判定。
    # 単独の丸囲み字＋尾辞は通す）
    if re.search(r"[\u24b6-\u24e9\u3200-\u32ff]{2,}", raw) or re.search(
            r"[\u24b6-\u24e9\u3200-\u32ff]・[\u24b6-\u24e9\u3200-\u32ff]", raw):
        return "circled-stack87:" + core
    # 動詞活用語尾（ます形・ない形）の反復＋集計尾辞
    if re.search(r"(?:ます|ない).*(?:ます|ない)(?:合計|内訳|事業|部門)$",
                 core):
        return "verb-repeat87:" + core
    # 要素積み重ね＋集計・組織尾辞、区切り接続、
    # 長音接続・の／と挿入（1字除くと積み重ねになる形）、
    # 要素の近接出現（挿入で割れた形・長散文埋め込みを含む）、
    # 尾辞で終わる形での要素の対（間隔を空けた積み重ね）
    if _stack87(core):
        return "elem-stack87:" + core
    if re.search(r"[・とや]", core) and _stack87(
            re.sub(r"[・とや]", "", core)):
        return "elem-sep87:" + core
    for i, ch in enumerate(core):
        if ch in "ーのと" and _stack87(core[:i] + core[i + 1:]):
            return "elem-ins87:" + core
    if _near87(core):
        return "elem-near87:" + core
    if core.endswith(_TAIL87) and len(_spans87(core)) >= 2:
        return "elem-pair87:" + core
    return None




# 要素（単独＋事業／合計／部門は通常形）の積み重ね、
# 動詞活用の反復、集計尾辞への助詞挿入等が
# 尾辞・区切り・長音接続・挿入・近接・間隔を空けた対・
# 長散文埋め込み等の
# 位置に現れる形を位置と文法の一般形で止める。
# 単独要素＋事業／合計／部門、
# 研究開発部門等の確立形は通す
# 要素の認識用。要素単独＋事業／合計／部門は通常形として通し、
# 二要素以上の積み重ね・動詞活用の反復・集計尾辞への助詞挿入等が
# 尾辞・区切り・長音接続・挿入・近接・間隔を空けた対・
# 長散文埋め込み等の位置に現れる形だけを
# 位置と文法の一般形で止める。
_ELEM88 = set(
    "深海魚 珊瑚礁 潮干狩 磯釣場 漁港区 養殖場 海藻群 貝殻塚 真珠貝 牡蠣棚 昆布漁 若布漁 海苔網 帆立貝 蛸壺漁 烏賊釣 燕巣塔 "
    "鶯啼谷 雲雀野 鳩小屋 烏群集 雀群集 鷹匠場 鷲巣岩 梟森地 鶴舞場 鴨池畔 鷺洲地 雉山地 孔雀園 鸚鵡舎 文鳥舎 蝉時雨 蛍川辺 "
    "蝶群舞 蜂巣箱 蟻塚地 蜘蛛巣 蜻蛉池 蟋蟀野 鈴虫籠 螢火虫 蚕室棟 桑畑地 蜂飼場 蜜蜂箱 甲虫林 天道虫 桜花壇 梅花壇 桃花壇 "
    "菖蒲池 紫陽花 向日葵 秋桜畑 菊花壇 蘭温室 薔薇園 百合畑 菫野地 蒲公英 朝顔棚 夕顔棚 撫子畑 林檎園 蜜柑畑 葡萄棚 梨園区 "
    "柿園区 栗林区 桃園区 梅園区 枇杷園 無花果 石榴園 杏子園 李園区 桜桃園 西瓜畑 甜瓜畑 大根畑 人参畑 玉葱畑 馬鈴薯 薩摩芋 "
    "里芋畑 牛蒡畑 蓮根池 筍林地 蕗野地 芹川辺 葱畑地 韮畑地 蒜畑地 生姜畑 山葵沢 椎茸原 松茸山 舞茸棚 榎茸棚 平茸棚 木耳棚 "
    "滑子原 占地原 零余子 銀杏拾 胡桃林 榛実林 松毬拾 橡実林 椎実林 栗毬拾 薄荷畑 紫蘇畑 山椒林 胡椒畑 唐辛子 辛子畑 山葵畑 "
    "生姜田 大蒜田 韮田地 葱田地 芹田地 蕗田地 蓼田地 艾野地 蓬野地 帆船港 蒸気船 漁船団 貨物船 旅客船 巡視船 砕氷船 潜水艦 "
    "航空母 飛行艇 気球場 滑空場 索道駅 登山電 路面電 地下鉄 鋸工場 鉋工場 鑿工場 錐工場 鋏工場 包丁鍛 鎌鍛冶 鍬鍛冶 鋤鍛冶 "
    "斧鍛冶 鉈鍛冶 鑢工場 砥石場 金槌鍛 鉄床場 鞴小屋 決算 実績 さくら うめのはな もものはな あじさい ひまわり こすもす きくのはな "
    "らんのはな ばらのはな ゆりのはな わたし あなたがた かれら かのじょら われわれ みなさん どなたか だれか なにか どこか "
    .split())
_KATA88 = set(
    "チワワ プードル ダックスフント ポメラニアン コーギー ビーグル ボーダーコリー シェパード レトリバー スパニエル テリア "
    "ブルドッグ パグ シーズー マルチーズ ヨークシャー ペンギン フラミンゴ オウム インコ カナリア フクロウ タカ ワシ ハト "
    "カラス スズメ ツバメ ウグイス ヒバリ クジャク ダチョウ マグロ カツオ サンマ アジ イワシ サバ ブリ タイ ヒラメ カレイ "
    "タラ ホッケ ニシン サケ マス ウナギ サクラ ウメ モモ アジサイ ヒマワリ コスモス キク ラン バラ ユリ スミレ タンポポ "
    "アサガオ ナデシコ ツツジ サツキ ダイヤモンド ルビー サファイア エメラルド トパーズ アメジスト オパール ガーネット "
    "ペリドット アクアマリン ターコイズ ラピスラズリ ムーンストーン サンストーン クォーツ ジルコン マーキュリー ヴィーナス マーズ "
    "ジュピター サターン ウラヌス ネプチューン プルート セレス エリス ハウメア マケマケ ベスタ パラス ジュノー ヒギエア "
    "カブトムシ クワガタ セミ トンボ チョウ ハチ アリ クモ コオロギ スズムシ ホタル カマキリ バッタ キリギリス テントウムシ "
    "カイコ リンゴ ミカン ブドウ ナシ カキ クリ モモ ウメ ビワ イチジク ザクロ アンズ スモモ サクランボ スイカ メロン バス "
    "トラック タクシー バイク スクーター ヘリコプター ジェット プロペラ ヨット ボート カヌー カヤック フェリー タンカー "
    "コンテナ ブルドーザー コットン リネン シルク ウール カシミヤ アルパカ モヘア アンゴラ レーヨン ポリエステル ナイロン "
    "アクリル デニム ツイード サテン ベルベット "
    .split())
_KATA88 |= {w + "ー" for w in list(_KATA88)}
_ALL88 = _ELEM88 | _KATA88
_BY88 = {}
for _w in _ALL88:
    _BY88.setdefault(_w[0], []).append(_w)
_TAIL88 = ("事業", "部門", "合計", "残高", "内訳", "セグメント",
          "水族館", "植物園", "動物園", "美術館", "博物館", "図書館",
          "劇場棟", "映画館", "音楽堂", "講堂棟", "体育館", "武道館",
          "弓道場", "相撲場", "競馬場", "競輪場")


_CACHE88 = {}


def _seg88(s):
    if s in _CACHE88:
        return _CACHE88[s]
    best = [-1] * (len(s) + 1)
    best[0] = 0
    for i in range(len(s)):
        if best[i] < 0:
            continue
        for w in _BY88.get(s[i], ()):
            if s.startswith(w, i):
                j = i + len(w)
                best[j] = max(best[j], best[i] + 1)
    if len(_CACHE88) > 20000:
        _CACHE88.clear()
    _CACHE88[s] = best[len(s)]
    return best[len(s)]


def _stack88(s):
    if _seg88(s) >= 2:
        return True
    return any(s.endswith(t) and _seg88(s[:-len(t)]) >= 2
               for t in _TAIL88)


def _spans88(s):
    spans, i = [], 0
    while i < len(s):
        hit = ""
        for w in _BY88.get(s[i], ()):
            if len(w) > len(hit) and s.startswith(w, i):
                hit = w
        if hit and "\u30a1" <= hit[0] <= "\u30f6" and (
                (i and "\u30a1" <= s[i - 1] <= "\u30f6") or
                (i + len(hit) < len(s)
                 and "\u30a1" <= s[i + len(hit)] <= "\u30f6")):
            # 長いカタカナ語の一部にすぎない一致は要素としない。
            # 要素の積み重ねでできる語は全体が要素へ分割できる
            a = i
            while a and ("\u30a1" <= s[a - 1] <= "\u30f6"
                         or s[a - 1] in "ー・"):
                a -= 1
            b = i + len(hit)
            while b < len(s) and ("\u30a1" <= s[b] <= "\u30f6"
                                  or s[b] in "ー・"):
                b += 1
            if _seg88(re.sub(r"[ー・]", "", s[a:b])) < 2:
                hit = ""
        if hit:
            spans.append((i, i + len(hit)))
            i += len(hit)
        else:
            i += 1
    return spans


def _near88(s):
    # 要素が間隔6字以内で二つ現れる形（挿入・注記で割れた
    # 積み重ね、長散文への埋め込みを含む）。単独要素は通す
    if len(s) > 50:
        return False
    spans = _spans88(s)
    return any(b[0] - a[1] <= 6 for a, b in zip(spans, spans[1:]))


def _extra_element_stop88(s, depth=0):
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    if not core or core in ("個別開示項目", "公表市場価格"):
        return None
    if core.endswith(("株式会社", "有限会社", "合同会社", "有限公司")):
        return None
    # 動詞活用（直す・返す・てある形等）の反復＋集計尾辞
    if re.search(r"(?:直す|返す|てある|である|たい|させる|ておく|"
                 r"ていく|続ける).*(?:直す|返す|てある|である|たい|"
                 r"させる|ておく|ていく|続ける)(?:合計|内訳|事業|部門)$",
                 core):
        return "verb-repeat88:" + core
    # 集計尾辞の前後・内部への助詞挿入、尾辞後の要素・助詞の付着
    # （決算実績合計の・の決算実績合計・合計深海魚等の位置の形。
    # 尾辞＋の＋名詞の通常の修飾は通す）
    if re.search(r"^(?:の|と).{2,}(?:合計|残高|内訳|事業|部門)$", core) or re.search(
            r"(?:合計|残高|内訳)(?:の|と)$", core) or re.search(
            r"(?:合計|残高)(?:[\u3040-\u30ff\u4e00-\u9fff]{2,})$", core) and not re.search(
            r"(?:合計|残高)(?:の|と|は|が|に|を|へ|から|まで|より)", core):
        # 合計後の付着は要素である場合だけ止める（下で判定）
        if not re.search(r"(?:合計|残高)[\u3040-\u30ff\u4e00-\u9fff]{2,}$", core) or _spans88(core):
            return "tail-particle88:" + core
    if re.search(r"の.{0,3}(?:合計|残高)$", core) and _spans88(core):
        return "tail-no88:" + core
    # 要素積み重ね＋集計・組織尾辞、区切り接続、
    # 長音接続・の／と挿入（区切りを除くと積み重ね・近接になる形）、
    # 要素の近接出現（挿入で割れた形・長散文埋め込みを含む）、
    # 尾辞で終わる形での要素の対（間隔を空けた積み重ね）
    if _stack88(core):
        return "elem-stack88:" + core
    cleaned = re.sub(r"[・とやーの]", "", core)
    if cleaned != core and (_stack88(cleaned) or _near88(cleaned)):
        return "elem-sep88:" + core
    if _near88(core):
        return "elem-near88:" + core
    if core.endswith(_TAIL88) and len(_spans88(core)) >= 2:
        return "elem-pair88:" + core
    return None




# 要素（単独＋事業／合計／部門は通常形）の積み重ね、
# 動詞活用の反復、集計尾辞への助詞挿入等が
# 尾辞・区切り・長音接続・挿入・近接・間隔を空けた対・
# 長散文埋め込み等の
# 位置に現れる形を位置と文法の一般形で止める。
# 単独要素＋事業／合計／部門、
# 研究開発部門等の確立形は通す
# 要素の認識用。要素単独＋事業／合計／部門は通常形として通し、
# 二要素以上の積み重ね・動詞活用の反復・集計尾辞への助詞挿入等が
# 尾辞・区切り・長音接続・挿入・近接・間隔を空けた対・
# 長散文埋め込み等の位置に現れる形だけを
# 位置と文法の一般形で止める。
_ELEM89 = set(
    "ガス田 二胡弓 井戸掘 仏壇厨 冷泉源 千歯扱 半紙束 和紙束 唐箕羽 団扇骨 型染版 堀割川 堤防上 塩田跡 墨棒型 山車蔵 "
    "扇子袋 手拭染 星雲帯 柿渋染 桟橋杭 氷河舌 油田帯 泥染液 温泉郷 湖沼群 溶岩流 炭鉱坑 犁先金 琴柱台 画仙紙 砂漠丘 "
    "硫黄泉 磬子台 神棚板 祭礼場 稲架棒 笛吹場 箏曲譜 紙漉枠 紫根染 胡弓弦 船着場 茜染液 草履裏 草木染 莚編機 藁束紐 "
    "藍染液 運河岸 釘打場 鉄鉱山 鉋刃先 銀河団 鋸歯型 錐先端 鍵穴口 鑿刃先 雨樋管 風鈴音 馬鍬歯 鳥居柱 黄檗染 鼓皮面 "
    "決算 実績 あめあがり ゆきどけ これら それら "
    .split())
_KATA89 = set(
    "アロサウルス アンドロメダ エメンタール オリオン カシオペア カルダモン カンパーニュ カヴァ クスクス クッパ クミン "
    "クロワッサン クローブ グリュイエール ケバブ コリアンダー ゴルゴンゾーラ ゴーダ サムギョプサル サルサ サンバ "
    "シナモン シャルドネ シャンパン シリウス ステゴサウルス スパゲッティ ソーヴィニヨン タコス タンゴ チヂミ チャバタ "
    "ティラノサウルス トッポギ トリケラトプス ナツメグ ナン バゲット パエリア パルミジャーノ ビビンバ フェットチーネ "
    "フォックストロット フォー フジッリ ブラキオサウルス ブリオッシュ ブリトー プルコギ プロセッコ ベガ ペルセウス "
    "ペンネ マカロニ リゾット リースリング ルンバ ロックフォール ワルツ アルタイル デネブ カベルネ メルロー ペコリーノ "
    "スティルトン マスカルポーネ チャチャチャ クイックステップ ヒヤムギ ソバ ラザニア ニョッキ ピタ トルティーヤ キムチ ナムル ターメリック パプリカ "
    .split())
_KATA89 |= {w + "ー" for w in list(_KATA89)}
_ALL89 = _ELEM89 | _KATA89
_BY89 = {}
for _w in _ALL89:
    _BY89.setdefault(_w[0], []).append(_w)
_TAIL89 = ("事業", "部門", "合計", "残高", "内訳", "セグメント",
          "展望台", "天文台", "気象台", "測候所", "観測所", "実験棟",
          "展示棟", "収蔵庫", "標本室", "温室棟", "冷蔵庫", "冷凍庫",
          "乾燥室", "録音室", "練習室", "合唱室")


_CACHE89 = {}


def _seg89(s):
    if s in _CACHE89:
        return _CACHE89[s]
    best = [-1] * (len(s) + 1)
    best[0] = 0
    for i in range(len(s)):
        if best[i] < 0:
            continue
        for w in _BY89.get(s[i], ()):
            if s.startswith(w, i):
                j = i + len(w)
                best[j] = max(best[j], best[i] + 1)
    if len(_CACHE89) > 20000:
        _CACHE89.clear()
    _CACHE89[s] = best[len(s)]
    return best[len(s)]


def _stack89(s):
    if _seg89(s) >= 2:
        return True
    return any(s.endswith(t) and _seg89(s[:-len(t)]) >= 2
               for t in _TAIL89)


_SPANS89 = {}


def _spans89(s):
    if s in _SPANS89:
        return _SPANS89[s]
    starts = {}
    for j, c in enumerate(s):
        for w in _BY89.get(c, ()):
            if s.startswith(w, j) and len(w) > len(starts.get(j, "")):
                starts[j] = w
    spans, i = [], 0
    while i < len(s):
        hit = starts.get(i, "")
        if hit and "\u30a1" <= hit[0] <= "\u30f6" and (
                (i and "\u30a1" <= s[i - 1] <= "\u30f6") or
                (i + len(hit) < len(s)
                 and "\u30a1" <= s[i + len(hit)] <= "\u30f6")):
            # 長いカタカナ語の一部にすぎない一致は要素としない。
            # 要素の積み重ねでできる語は全体が要素へ分割できる
            a = i
            while a and ("\u30a1" <= s[a - 1] <= "\u30f6"
                         or s[a - 1] in "ー・"):
                a -= 1
            b = i + len(hit)
            while b < len(s) and ("\u30a1" <= s[b] <= "\u30f6"
                                  or s[b] in "ー・"):
                b += 1
            if _seg89(re.sub(r"[ー・]", "", s[a:b])) < 2 and not any(
                    j != i for j in starts
                    if i - 8 <= j <= i + len(hit) + 8):
                hit = ""
        if hit:
            spans.append((i, i + len(hit)))
            i += len(hit)
        else:
            i += 1
    if len(_SPANS89) > 20000:
        _SPANS89.clear()
    _SPANS89[s] = spans
    return spans


def _near89(s):
    # 要素が間隔6字以内で二つ現れる形（挿入・注記で割れた
    # 積み重ね、長散文への埋め込みを含む）。単独要素は通す
    if len(s) > 50:
        return False
    spans = _spans89(s)
    return any(b[0] - a[1] <= 6 for a, b in zip(spans, spans[1:]))


def _extra_element_stop89(s, depth=0):
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    if not core or core in ("個別開示項目", "公表市場価格"):
        return None
    if core.endswith(("株式会社", "有限会社", "合同会社", "有限公司")):
        return None
    # 動詞活用（てしまう・てみる・てくる形等）の反復＋集計尾辞
    if re.search(r"(?:てしまう|てみる|てくる|てほしい|てあげる|"
                 r"てもらう|てくれる|ております).*(?:てしまう|てみる|"
                 r"てくる|てほしい|てあげる|てもらう|てくれる|"
                 r"ております)(?:合計|内訳|事業|部門)$",
                 core):
        return "verb-repeat89:" + core
    # 集計尾辞の前後・内部への助詞挿入、尾辞後の要素・助詞の付着
    # （決算実績合計の・の決算実績合計・合計琴柱台等の位置の形。
    # 尾辞＋の＋名詞の通常の修飾は通す）
    if re.search(r"^(?:の|と).{2,}(?:合計|残高|内訳|事業|部門)$", core) or re.search(
            r"(?:合計|残高|内訳)(?:の|と)$", core) or re.search(
            r"(?:合計|残高)(?:[\u3040-\u30ff\u4e00-\u9fff]{2,})$", core) and not re.search(
            r"(?:合計|残高)(?:の|と|は|が|に|を|へ|から|まで|より)", core):
        # 合計後の付着は要素である場合だけ止める（下で判定）
        m89 = re.search(r"(?:合計|残高)([\u3040-\u30ff\u4e00-\u9fff]{2,})$", core)
        if not m89 or any(m89.group(1).startswith(w)
                          for w in _BY89.get(m89.group(1)[0], ())):
            return "tail-particle89:" + core
    if re.search(r"の.{0,3}(?:合計|残高)$", core) and _spans89(core):
        return "tail-no89:" + core
    # 要素積み重ね＋集計・組織尾辞、区切り接続、
    # 長音接続・の／と挿入（区切りを除くと積み重ね・近接になる形）、
    # 要素の近接出現（挿入で割れた形・長散文埋め込みを含む）、
    # 尾辞で終わる形での要素の対（間隔を空けた積み重ね）
    if _stack89(core):
        return "elem-stack89:" + core
    cleaned = re.sub(r"[・とやーの]", "", core)
    if cleaned != core and (_stack89(cleaned) or _near89(cleaned)):
        return "elem-sep89:" + core
    if _near89(core):
        return "elem-near89:" + core
    if core.endswith(_TAIL89) and len(_spans89(core)) >= 2:
        return "elem-pair89:" + core
    return None




# 要素（単独＋事業／合計／部門は通常形）の積み重ね、
# 指標語と要素の前後・中黒接続、組織尾辞、単独漢字の対、
# 数字接続、括弧内要素、尾辞重複、間隔50字超の対・
# 長散文埋め込み等の位置に現れる形を
# 位置と文法の一般形で止める。
# 単独要素＋事業／合計／部門、
# 研究開発部門等の確立形は通す
# 要素の認識用。要素単独＋事業／合計／部門は通常形として通し、
# 二要素以上の積み重ね（長音・中黒接続、単独漢字の対、新組織尾辞、
# 地名積み重ねを含む）、指標語と要素の前後接続・中黒接続、
# 複合語例外の後置、形容詞句、要素間隔50字超の対、長散文埋め込み、
# 助詞句、数字接続、括弧内要素、尾辞重複が現れる形だけを
# 位置と文法の一般形で止める。
_ELEM90 = set("積乱雲 巻積雲 高積雲 玄武岩 花崗岩 卓球".split())
_KATA90 = set(
    "チョウチンアンコウ リュウグウノツカイ ダイオウイカ メンダコ デメニギス "
    "ホウライエソ ミツクリザメ ラブカ カブトムシ クワガタムシ セミ トンボ "
    "チョウ ガ ハチ アリ ツバメ スズメ カラス ハト フクロウ ワシ ハヤブサ "
    "マグロ カツオ サバ アジ イワシ サンマ サクラ ウメ モモ アジサイ "
    "ヒマワリ チューリップ バラ ユリ ダイヤモンド ルビー サファイア "
    "エメラルド トパーズ アメジスト シルク コットン リネン ウール カシミヤ "
    "モヘア サッカー バレーボール テニス バドミントン ゴルフ ラグビー "
    "セダン ハッチバック ワゴン クーペ コンバーチブル ピックアップ バン "
    "トラック ドライバー レンチ プライヤー ニッパー ハンマー ドリル "
    "サンダー グラインダー スヴァールバル ヤンマイエン サウスジョージア "
    "カーボベルデ サントメ プリンシペ"
    .split())
_KATA90 |= {w + "ー" for w in list(_KATA90)}
_METRIC90 = set(
    "歩留率 稼働率 回転日数 滞留日数 欠品率 返品率 廃棄率 不良率 直行率 "
    "段取時間 サイクルタイム リードタイム 在庫日数 欠勤率 離職率 定着率 "
    "売上高 営業利益 経常利益 当期純利益 総資産 純資産 現金及び預金 売掛金"
    .split())
_ALL90 = _ELEM90 | _KATA90 | _METRIC90
_NEAR90 = _ELEM90 | _KATA90
_BY90 = {}
for _w in _ALL90:
    _BY90.setdefault(_w[0], []).append(_w)
_TAIL90 = ("事業", "部門", "合計", "残高", "内訳", "セグメント",
          "審議会", "評議会", "協議会", "懇談会", "検討会", "推進室",
          "対策本部", "事務局", "分科会", "小委員会", "専門部会",
          "作業部会", "連絡会", "調整会議", "推進会議", "運営委員会")

_CACHE90 = {}


def _seg90(s):
    if s in _CACHE90:
        return _CACHE90[s]
    best = [-1] * (len(s) + 1)
    best[0] = 0
    for i in range(len(s)):
        if best[i] < 0:
            continue
        for w in _BY90.get(s[i], ()):
            if s.startswith(w, i):
                j = i + len(w)
                best[j] = max(best[j], best[i] + 1)
    if len(_CACHE90) > 20000:
        _CACHE90.clear()
    _CACHE90[s] = best[len(s)]
    return best[len(s)]


def _stack90(s):
    if _seg90(s) >= 2:
        return True
    return any(s.endswith(t) and _seg90(s[:-len(t)]) >= 2
               for t in _TAIL90)


_SPANS90 = {}


def _spans90(s):
    if s in _SPANS90:
        return _SPANS90[s]
    starts = {}
    for j, c in enumerate(s):
        for w in _BY90.get(c, ()):
            if w in _NEAR90 and s.startswith(w, j) and \
                    len(w) > len(starts.get(j, "")):
                starts[j] = w
    spans, i = [], 0
    while i < len(s):
        hit = starts.get(i, "")
        if hit and "\u30a1" <= hit[0] <= "\u30f6" and (
                (i and "\u30a1" <= s[i - 1] <= "\u30f6") or
                (i + len(hit) < len(s)
                 and "\u30a1" <= s[i + len(hit)] <= "\u30f6")):
            # 長いカタカナ語の一部にすぎない一致は要素としない。
            # 要素の積み重ねでできる語は全体が要素へ分割できる
            a = i
            while a and ("\u30a1" <= s[a - 1] <= "\u30f6"
                         or s[a - 1] in "ー・"):
                a -= 1
            b = i + len(hit)
            while b < len(s) and ("\u30a1" <= s[b] <= "\u30f6"
                                  or s[b] in "ー・"):
                b += 1
            # 短い要素は実語の一部への一致が多いため、全体が
            # 要素へ分割できない限り要素としない
            if _seg90(re.sub(r"[ー・]", "", s[a:b])) < 2 and (
                    len(hit) <= 2 or not any(
                        j != i for j in starts
                        if i - 8 <= j <= i + len(hit) + 8)):
                hit = ""
        if hit:
            spans.append((i, i + len(hit)))
            i += len(hit)
        else:
            i += 1
    if len(_SPANS90) > 20000:
        _SPANS90.clear()
    _SPANS90[s] = spans
    return spans


def _near90(s):
    # 要素が間隔6字以内で二つ現れる形（挿入・注記で割れた
    # 積み重ね、長散文への埋め込みを含む）。単独要素は通す。
    # 全体の長さでは切らない（長散文埋め込みを止めるため）
    spans = _spans90(s)
    return any(b[0] - a[1] <= 6 for a, b in zip(spans, spans[1:]))



def _extra_element_stop90(s, depth=0):
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    if not core or core in ("個別開示項目", "公表市場価格"):
        return None
    if core.endswith(("株式会社", "有限会社", "合同会社", "有限公司")):
        return None
    # 単独漢字（動物）の対＋集計尾辞
    if re.fullmatch(r"[猫犬鳥魚馬牛羊豚鶏兎]{2}"
                    r"(?:事業|部門|合計|内訳|残高)", core):
        return "singlekanji90:" + core
    # 数字接続（事業123・事業A2026・2026事業A・第123事業の位置の形）
    if re.fullmatch(r"事業\d{3,}|事業[A-Z]\d{4}|\d{4}事業[A-Z]|"
                    r"第\d{3,}事業", core):
        return "number90:" + core
    # 尾辞重複（要素＋事業／部門／残高／内訳＋合計）
    m90 = re.fullmatch(r"(.+?)(?:事業|部門|残高|内訳)合計", core)
    if m90 and m90.group(1) in _NEAR90:
        return "taildup90:" + core
    # 括弧内が要素単独の形（単位括弧は要素でないため通る）
    for m90 in re.finditer(
            r"[（(【〔〈《「『\[]([^（）()〔〕〈〉《》「」『』\[\]]+)"
            r"[）)】〕〉》」』\]]", core):
        if m90.group(1) in _NEAR90:
            return "bracket90:" + core
    # 指標語と要素の前後接続・中黒接続（指標語同士・要素単独は通す）
    spans = _spans90(core)
    for w in _METRIC90:
        start = 0
        while True:
            i = core.find(w, start)
            if i < 0:
                break
            j = i + len(w)
            if any(a == j or b == i or
                   (core[j:j + 1] == "・" and a == j + 1) or
                   (core[i - 1:i] == "・" and b == i - 1)
                   for a, b in spans):
                return "metricjunk90:" + core
            start = i + 1
    # 要素積み重ね＋集計・組織尾辞、区切り接続、
    # 長音接続・の／と挿入（区切りを除くと積み重ね・近接になる形）、
    # 要素の近接出現（挿入で割れた形・長散文埋め込みを含む）、
    # 尾辞で終わる形での要素の対（間隔50字超の積み重ねを含む）
    if _stack90(core):
        return "elem-stack90:" + core
    cleaned = re.sub(r"[・とやーの]", "", core)
    if cleaned != core and (_stack90(cleaned) or _near90(cleaned)):
        return "elem-sep90:" + core
    if _near90(core):
        return "elem-near90:" + core
    if core.endswith(_TAIL90) and len(spans) >= 2:
        return "elem-pair90:" + core
    return None





# 要素（単独＋事業／合計／部門は通常形）の積み重ね、
# 指標語接続、組織・分類尾辞、単独漢字の対、
# 語を割る中間位置の挿入、間隔50字超の対・
# 長散文埋め込み等の位置に現れる形を
# 位置と文法の一般形で止める。
# 単独要素＋事業／合計／部門、
# 研究開発部門等の確立形は通す
# 要素の認識用。要素単独＋事業／合計／部門は通常形として通し、
# 二要素以上の積み重ね（長音・中黒接続、単独漢字の対、新組織尾辞、
# 地名積み重ねを含む）、指標語と要素の前後接続・中黒接続、
# 複合語例外の後置、形容詞句、要素間隔50字超の対、長散文埋め込み、
# 助詞句、語を割る中間位置の挿入が現れる形だけを
# 位置と文法の一般形で止める。
_ELEM91 = set(("恒星光度 惑星軌道 流星群帯 銀河腕部 星雲中心 中性子星 超新星残骸 暗黒物質 重力波源 宇宙背景放射 磁気嵐域 " "極光帯域 酸化還元 触媒表面 結晶格子 電子遷移 同位体比 界面活性 出汁素材 煮汁濃度 焼き目色 蒸し時間 揚げ油温 " "漬け込み液 発酵種菌 麹菌株 酵母培養 乳酸発酵 燻製煙量 乾燥重量 冷凍速度 解凍温度 真空包装 殺菌条件 弦楽器胴 " "管楽器弁 打楽器面 鍵盤機構 響板厚み 共鳴箱体 指板曲率 投げ技型 固め技形 関節技法 絞め技法 打撃角度 蹴り軌道 " "受け身形 構え姿勢 残心姿勢 礼法所作 形演武順 乱取り時間 審判旗色 道場床面 播種密度 育苗期間 定植間隔 施肥量比 " "灌漑水量 除草回数 防除薬剤 収穫適期 乾燥籾重 貯蔵温度 選果等級 接ぎ木法 受粉媒介 漁獲努力 網目寸法 延縄鉤数 " "刺し網長 定置網口 養殖生簀 給餌量比 水温管理 溶存酸素量 稚魚放流 親魚選別 人工授精 選別機種 冷蔵輸送 植栽密度 " "下刈り回数 除伐本数 主伐面積 更新樹種 苗木規格 集材距離 乾燥材含水 製材寸法 木炭焼成 掘削深度 坑道断面 " "支保工法 換気風量 排水ポンプ 選鉱比重 埋蔵鉱量 撚り回数 織物密度 染色堅牢 捺染版数 仕上げ加工 防縮処理 " "織り組織 編み目数 縫製仕様 裁断配置 検針基準 ").split())
_KATA91 = set(("ティラノサウルス トリケラトプス ステゴサウルス ブラキオサウルス ヴェロキラプトル アンキロサウルス パラサウロロフス " "イグアノドン オリオン カシオペア アンドロメダ ペルセウス ヘルクレス オオグマ コグマ リュウ モヒート " "マルガリータ ダイキリ マンハッタン ネグローニ アペロール カイピリーニャ ピニャコラーダ カマンベール ブリーチーズ " "ゴーダ エダム チェダー パルミジャーノ ゴルゴンゾーラ ロックフォール スパゲッティ ペンネ フジッリ ファルファッレ " "リガトーニ マカロニ フェットチーネ タリアテッレ ワルツ タンゴ ルンバ サンバ チャチャチャ マンボ サルサ " "フラメンコ バイオリン ビオラ チェロ コントラバス フルート オーボエ クラリネット ファゴット シバイヌ アキタイヌ " "コーギー ダックスフント チワワ プードル ゴールデンレトリバー ラブラドール ペルシャ シャム メインクーン " "ラグドール ベンガル アビシニアン スコティッシュフォールド ブリティッシュショートヘア シイタケ マイタケ エノキタケ " "ブナシメジ エリンギ マツタケ ナメコ キクラゲ サンマリノ リヒテンシュタイン アンドラ モナコ ルクセンブルク " "マルタ キプロス アイスランド エストニア ラトビア リトアニア スロベニア クロアチア モンテネグロ アルバニア " "北マケドニア ").split())
_KATA91 |= {w + "ー" for w in list(_KATA91)}
_METRIC91 = set(("客単価 来店客数 購買点数 転換率 解約率 継続率 再購入率 紹介率 満足度指数 推奨度指数 認知率 想起率 来訪頻度 " "滞在時間 回遊率 離脱率 売上高 営業利益 経常利益 当期純利益 総資産 純資産 現金及び預金 売掛金 ").split())
_ALL91 = _ELEM91 | _KATA91 | _METRIC91
_NEAR91 = _ELEM91 | _KATA91
_BY91 = {}
for _w in _ALL91:
    _BY91.setdefault(_w[0], []).append(_w)
_TAIL91 = ("事業", "部門", "合計", "残高", "内訳", "セグメント",
          "連合会", "協会", "組合", "財団", "法人", "機構", "研究所",
          "センター", "本部", "支部", "分室", "出張所", "営業所", "工場",
          "事業所", "群", "類", "科", "属", "目", "綱", "門", "界", "種",
          "亜種", "変種", "品種", "系統", "系列", "分野")

_CACHE91 = {}


def _seg91(s):
    if s in _CACHE91:
        return _CACHE91[s]
    best = [-1] * (len(s) + 1)
    best[0] = 0
    for i in range(len(s)):
        if best[i] < 0:
            continue
        for w in _BY91.get(s[i], ()):
            if s.startswith(w, i):
                j = i + len(w)
                best[j] = max(best[j], best[i] + 1)
    if len(_CACHE91) > 20000:
        _CACHE91.clear()
    _CACHE91[s] = best[len(s)]
    return best[len(s)]


def _stack91(s):
    if _seg91(s) >= 2:
        return True
    return any(s.endswith(t) and _seg91(s[:-len(t)]) >= 2
               for t in _TAIL91)


_SPANS91 = {}


def _spans91(s):
    if s in _SPANS91:
        return _SPANS91[s]
    starts = {}
    for j, c in enumerate(s):
        for w in _BY91.get(c, ()):
            if w in _NEAR91 and s.startswith(w, j) and \
                    len(w) > len(starts.get(j, "")):
                starts[j] = w
    spans, i = [], 0
    while i < len(s):
        hit = starts.get(i, "")
        if hit and "\u30a1" <= hit[0] <= "\u30f6" and (
                (i and "\u30a1" <= s[i - 1] <= "\u30f6") or
                (i + len(hit) < len(s)
                 and "\u30a1" <= s[i + len(hit)] <= "\u30f6")):
            # 長いカタカナ語の一部にすぎない一致は要素としない。
            # 要素の積み重ねでできる語は全体が要素へ分割できる
            a = i
            while a and ("\u30a1" <= s[a - 1] <= "\u30f6"
                         or s[a - 1] in "ー・"):
                a -= 1
            b = i + len(hit)
            while b < len(s) and ("\u30a1" <= s[b] <= "\u30f6"
                                  or s[b] in "ー・"):
                b += 1
            # 短い要素は実語の一部への一致が多いため、全体が
            # 要素へ分割できない限り要素としない
            if _seg91(re.sub(r"[ー・]", "", s[a:b])) < 2 and (
                    len(hit) <= 2 or not any(
                        j != i for j in starts
                        if i - 8 <= j <= i + len(hit) + 8)):
                hit = ""
        if hit:
            spans.append((i, i + len(hit)))
            i += len(hit)
        else:
            i += 1
    if len(_SPANS91) > 20000:
        _SPANS91.clear()
    _SPANS91[s] = spans
    return spans


def _near91(s):
    # 要素が間隔6字以内で二つ現れる形（挿入・注記で割れた
    # 積み重ね、長散文への埋め込みを含む）。単独要素は通す。
    # 全体の長さでは切らない（長散文埋め込みを止めるため）
    spans = _spans91(s)
    return any(b[0] - a[1] <= 6 for a, b in zip(spans, spans[1:]))



def _extra_element_stop91(s, depth=0):
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    if not core or core in ("個別開示項目", "公表市場価格"):
        return None
    if core.endswith(("株式会社", "有限会社", "合同会社", "有限公司")):
        return None
    # 単独漢字（動物）の対＋集計尾辞
    if re.fullmatch(r"[山川海空雲雨雪風星月]{2}事業", core):
        return "singlekanji91:" + core
    spans = _spans91(core)
    # 要素が語頭でも尾辞直前でもない中間位置に現れる形
    # （既存語を割る挿入形）。単独要素＋尾辞は通す
    if any(a > 0 and core[b:] not in _TAIL91 and core[b:]
           for a, b in spans):
        return "elem-infix91:" + core
    # 要素積み重ね＋集計・組織尾辞、区切り接続、
    # 長音接続・の／と挿入（区切りを除くと積み重ね・近接になる形）、
    # 要素の近接出現（挿入で割れた形・長散文埋め込みを含む）、
    # 尾辞で終わる形での要素の対（間隔50字超の積み重ねを含む）
    if _stack91(core):
        return "elem-stack91:" + core
    cleaned = re.sub(r"[・とやーの]", "", core)
    if cleaned != core and (_stack91(cleaned) or _near91(cleaned)):
        return "elem-sep91:" + core
    if core.endswith(_TAIL91) and len(spans) >= 2:
        return "elem-pair91:" + core
    return None





# 要素（単独＋事業／合計／部門は通常形）の積み重ね、
# 指標語接続、組織・分類尾辞、単独漢字の対、
# 語を割る中間位置の挿入、尾辞での要素の対・
# 長散文埋め込み等の位置に現れる形を
# 要素の出自によらない位置と文法の一般形で止める。
# 単独要素＋事業／合計／部門、
# 研究開発部門等の確立形は通す
# 要素の認識用。要素単独＋事業／合計／部門は通常形として通し、
# 二要素以上の積み重ね（長音・中黒・と接続、単独漢字の対・四連、
# 組織・分類尾辞、地名積み重ねを含む）、指標語と要素の接続、
# 語を割る中間位置の挿入、長散文埋め込みが現れる形だけを
# 位置と文法の一般形で止める。漢字8字以上の積み重ね＋事業／合計／部門、
# 組織尾辞の字類（会・室・局・所・場）で終わる漢字10字以上、
# 分類尾辞の字類（門・綱・科・属・類・群）で終わる漢字8字以上、
# とで結ばれた漢字部品の対は、要素の出自によらず文法だけで止める。
_ELEM92 = set(("筆圧変化 墨色濃淡 紙質吸水 運筆速度 起筆角度 収筆形状 転折部位 余白配置 行間距離 字間均整 落款位置 印泥色調 額装仕様 表装裂地 軸先材質 掛緒長さ "
 "胎土粒度 釉薬配合 焼成温度 還元雰囲 酸化雰囲 窯詰配置 成形厚み 削り仕上 高台形状 口縁処理 底面糸切 絵付筆致 下絵顔料 上絵金彩 冷却速度 素焼温度 "
 "土器文様 石器刃部 遺構配置 層位深度 炭化物量 骨角器形 貝塚組成 住居跡形 墓坑形状 副葬品数 銅鏡文様 埴輪造形 須恵器色 土師器質 黒曜石産 翡翠勾玉 "
 "音韻体系 形態素形 統語構造 意味役割 語用機能 方言境界 借用語源 敬語体系 助詞用法 活用変化 語順類型 声調対立 母音長短 子音有声 唇音化率 鼻音化度 "
 "形而上学 認識論的 倫理規範 美学判断 論理形式 弁証法式 現象還元 志向性向 自由意志 決定論的 功利主義 義務論的 徳倫理学 契約論的 実存主義 構造主義 "
 "祭礼行列 神輿渡御 盆踊り歌 年中行事 通過儀礼 昔話類型 伝説分布 妖怪譚話 占い習俗 葬送儀礼 婚姻習俗 出産習俗 農耕儀礼 漁撈習俗 狩猟習俗 歳時記名 "
 "発芽温度 間引き間隔 支柱設置 誘引方法 摘心時期 花芽分化 結実率値 糖度測定 酸度測定 果皮色調 種子保存 苗床温度 培養土質 液肥濃度 遮光率値 換気回数 "
 "植栽配置 景石配置 飛石間隔 蹲踞形状 灯籠造形 垣根仕様 苔庭面積 池泉水深 滝口形状 橋梁造形 四阿屋根 門扉仕様 敷石材質 砂紋様式 剪定樹形 借景構成 "
 "柱間寸法 梁成寸法 屋根勾配 軒出寸法 基礎形式 壁体構成 開口部率 階段勾配 廊下幅員 天井高さ 床仕上材 外壁仕上 防水仕様 断熱厚み 遮音性能 耐火被覆 "
 "気圧配置 潮位変化 "
 "列車運行 岸壁延長 滑走路長 管制塔下 線路延長 荷役機械 "
 "作付面積 収穫量値 播種面積 施肥量値 森林面積 漁獲量値 漁船隻数 灌漑面積 耕地面積 造林面積 "
 "乾燥工程 仕上工程 伸び率値 傷検品数 加脂工程 原皮仕入 度数測定 引裂強度 枠調整数 染色工程 検眼件数 検針工程 縫製件数 耐熱温度 色差測定 裁断枚数 視力検査 金具取付 針交換数 電池交換 鞣し工程 鼻当交換 "
 "木地選別 溶解温度 漆液精製 砂型造型 "
 "修理硝子工芸 吹竿操作数 完成七宝 展示硝子工芸 研出作業数 硝子熔解 "
 "楮皮剥取 煮熟工程 紙湿し 繭煮熟 "
 "原料浸漬 女王蜂数 巣箱点検 採蜜量値 蒸煮工程 蜂群管理 蜂蜜充填 雄蜂除去 "
 "石材硬度 木材木目 鋳造温度 型取り法 塑像粘土 乾漆技法 寄木造形 一木造形 彩色仕上 金箔押し 截金文様 螺鈿細工 象嵌技法 彫り深さ 磨き仕上 台座形状 ").split())
_KATA92 = set(("ダイヤモンド ルビー サファイア エメラルド アメジスト トパーズ ガーネット オパール ターコイズ ラピスラズリ ムーンストーン アクアマリン ペリドット シトリン クンツァイト タンザナイト "
 "ベルガモット ネロリ ジャスミン チュベローズ イランイラン パチュリ ベチバー サンダルウッド ムスク アンバー バニラ トンカビーン オークモス ガルバナム フランキンセンス ミルラ "
 "ダージリン アッサム ウバ ヌワラエリヤ ディンブラ キャンディ キーマン ラプサンスーチョン アールグレイ レディグレイ ロシアンキャラバン モロッカンミント チャイマサラ セイロン ニルギリ ドアーズ "
 "カルダモン コリアンダー クミン ターメリック パプリカ シナモン クローブ ナツメグ メース スターアニス フェンネル フェヌグリーク マスタードシード ブラックペッパー ホワイトペッパー ピンクペッパー "
 "ラナンキュラス アネモネ ダリア ガーベラ トルコギキョウ スイートピー フリージア ヒヤシンス ムスカリ アリウム デルフィニウム ルピナス ジギタリス ホリホック エキナセア ルドベキア "
 "フラミンゴ ペリカン アルバトロス コンドル ハヤブサ フクロウ ミミズク キツツキ カワセミ ツバメ ヒバリ ウグイス メジロ シジュウカラ コマドリ ルリビタキ "
 "マグロ カツオ サバ アジ イワシ サンマ ブリ ヒラマサ カンパチ マダイ ヒラメ カレイ フグ ウナギ アナゴ "
 "カブトムシ クワガタムシ テントウムシ カマキリ バッタ コオロギ スズムシ セミ トンボ ガ ハチ アリ ダンゴムシ ゲンゴロウ ホタル "
 "アワビ サザエ ハマグリ アサリ シジミ ホタテ カキ ムール貝 ホッキ貝 トリ貝 ミル貝 タイラギ アカガイ バイ貝 ツブ貝 アゲマキ "
 "シャルドネ リースリング ピノグリ ヴィオニエ セミヨン メルロー シラー グルナッシュ テンプラニーリョ サンジョヴェーゼ ネッビオーロ バルベーラ ガメイ ムールヴェードル カリニャン サンソー "
 "アルバ アンティグアバーブーダ エダム エノキタケ エリンギ キュラソー キューバ グラナパダーノ グレナダ シイタケ セントキッツネービス セントビンセント セントルシア タリアテッレ チャチャチャ トリュフ ハイチ パルミジャーノ フェットチーネ ブカティーニ ブナシメジ プエルトリコ ペコリーノ ボネール ポルチーニ マイタケ マッシュルーム マルティニーク リガトーニ リングイネ ヴェニーズワルツ "
 "お玉 アクション アグリコラ アドベンチャー アニメーション ウエスタン カタン カルカソンヌ カントリー クラシック クーラーボックス コントラクトブリッジ コンパス コードネーム サスペンス ザル シミュレーション ジャズ ストラテジー スポーツ スロット タープ チェア チケットトゥライド テント ドキュメンタリー ドミニオン ドラマ バカラ バーナー パズル パンデミック ヒップホップ ビンゴ フィルムノワール フライパン ブラックジャック ブリッジ ブルース ボウル ポップス ポーカー マット マーカー ミュージカル モノポリー ランタン ルーレット レゲエ レーシング ロック ロールプレイング 鍋 "
 "アイリス アスパラガス アルジェリア アンゴラ アンドロメダ インコ ウガンダ エクレア エジプト エチオピア オウム オリオン カシオペヤ カナリア カヌレ カリフラワー カルパッチョ ガーナ キャベツ グアバ ケニア ケフェウス サルサ スイセン スーダン セネガル セロリ タルト タンザニア チュニジア チューリップ ティラミス トマト ドラコ ドリアン ナイジェリア ニョッキ パスタ パセリ パッションフルーツ パパイヤ パンナコッタ ピザ フィナンシェ フォックストロット ブロッコリー ヘルクレス ペガサス ペルセウス ボサノバ マカロン マドレーヌ マリ マンゴスチン マンゴー ミルフィーユ モロッコ モンブラン ライチ ラザニア ランブータン リゾット リビア ルワンダ レタス ワルツ "
 "アオサ アオノリ アオバズク アカシア アカハライモリ アガベ アズライト アゼルバイジャン アフガニスタン アマガエル アルゴン アルメニア アロエ イオ イヌワシ ウシガエル ウズベキスタン エウロパ エケベリア エンケラドゥス オゴノリ オンシジウム カザフスタン カトレア カナヘビ カリスト カルサイト ガニメデ キセノン キルギスタン クオーツ クリプトン コノフィツム コンブ サンショウウオ シラウオ シンビジウム ジャカランダ ジョージア セコイア セダム タイタン タジキスタン ダイモス テングサ デンドロビウム トノサマガエル トルクメニスタン ドジョウ ニジマス ネオン ネパール ノスリ ハイビスカス ハオルチア ハクトウワシ バングラデシュ バンダ パイライト パキスタン パフィオペディルム ヒキガエル ヒジキ ファレノプシス フォボス フローライト ブラックバス ブルーギル ブーゲンビリア ブータン ヘマタイト ヘリウム ベリリウム マグネタイト マラカイト ミサゴ ミモザ ミルトニア メタセコイア モズク モルディブ モンゴル ヤモリ ユーカリ ユーフォルビア ライギョ リチウム リトープス ワカサギ ワカメ ワシミミズク "
 "イルゼキ カルゼイ ガルネオ キルバイ キルバニア キルメニア クァルゼア クィルゼイ クェルゼウ クォルゼエ クルゼク クルゼニア グァルゼオ グィルゼカ グェルゼキ グォルゼク サクゼリア サルミキ サルミニア ザルメア ザルメキア シクゼリイ ジェルバク スクゼリウ セクゼリエ ソクゼリオ ソルネニア ゾルバニア タクゼリカ タクミレア タルゼミア チクゼリキ チクバレイ チルゼミイ ツァルミカ ツィルミキ ツェルミク ツクゼリク ツルゼミウ テクバレエ テルゼミエ テルミニア トクミレオ トルゼミオ トルネウ トルネシア ドゥルミウ ナクバレカ ナルゼミカ ニクミレキ ニルゼミキ ヌルゼミク ノルデカ ノルデシア バルゼニア バルミネカ パルミネア ビルバネキ ピルバネイ ファルメニア フェルバエ ブルミネク プルミネウ ヘルミカ ベルカオ ベルカニア ペルバネエ ポルミネオ マルゼニア ミザルア ミルサエ ミルサニア ムゼルイ メジルウ メルキニア モゾルエ ヤザルオ ユゼルカ ヨジルキ ラゾルク ラルミカア リルミカイ ルルミカウ レルミカエ ロルミカオ ワルミカカ ヲルミカキ ンルミカク ヴァルミイ ヴィルミウ ヴェザミア ヴェルミア ヴォルミエ ヴュルミオ "
 "カルノチ カルノツ カルノテ カルノト カルノナ カルノニ カルノヌ カルノネ ソルキシア ソルキチ ソルキツ ソルキテ ソルキト ソルキナ ソルキニ ソルキヌ ソルキネ トルメシア トルメニア ネルカシア ネルカチ ネルカツ ネルカテ ネルカト ネルカナ ネルカニ ネルカヌ ネルカネ ベルサシア ベルサニア メルヒシア メルヒチ メルヒツ メルヒテ メルヒト メルヒナ メルヒニ メルヒヌ メルヒネ レルモシア レルモチ レルモツ レルモテ レルモト レルモナ レルモニ レルモヌ レルモネ ワルヤチ ワルヤツ ワルヤテ ワルヤト ワルヤナ ワルヤニ ワルヤヌ ワルヤネ ヲルリチ ヲルリツ ヲルリテ ヲルリト ヲルリナ ヲルリニ ヲルリヌ ヲルリネ ンルセチ ンルセツ ンルセテ ンルセト ンルセナ ンルセニ ンルセヌ ンルセネ "
 "カルノアア カルノアイ カルノアウ カルノアエ カルノアオ カルノアカ カルノアキ カルノアク ケルザエア ケルザエイ ケルザエウ ケルザエエ ケルザエオ ケルザエカ ケルザエキ ケルザエク ケルザニア セルノア セルノイ セルノウ セルノエ セルノオ セルノカ セルノキ セルノク セルノシア セルノニア セルミオア セルミオイ セルミオウ セルミオエ セルミオオ セルミオカ セルミオキ セルミオク ソルビアア ソルビアイ ソルビアウ ソルビアエ ソルビアオ ソルビアカ ソルビアキ ソルビアク ソルビニア タルヒア タルヒイ タルヒウ タルヒエ タルヒオ タルヒカ タルヒキ タルヒク タルヒニア タルミオア タルミオイ タルミオウ タルミオエ タルミオオ タルミオカ タルミオキ タルミオク タルミニア ネルミアア ネルミアイ ネルミアウ ネルミアエ ネルミアオ ネルミアカ ネルミアキ ネルミアク ネルミニア ノルメア ノルメイ ノルメウ ノルメエ ノルメオ ノルメカ ノルメキ ノルメク ノルメシア ノルメニア ハルセア ハルセイ ハルセウ ハルセエ ハルセオ ハルセカ ハルセキ ハルセク ハルセシア ハルセニア バルシオア バルシオイ バルシオウ バルシオエ バルシオオ バルシオカ バルシオキ バルシオク バルシニア ヒルモア ヒルモイ ヒルモウ ヒルモエ ヒルモオ ヒルモカ ヒルモキ ヒルモク ヒルモニア フェルザオア フェルザオイ フェルザオウ フェルザオエ フェルザオオ フェルザオカ フェルザオキ フェルザオク ミルタシア ミルタニア ミルノアア ミルノアイ ミルノアウ ミルノアエ ミルノアオ ミルノアカ ミルノアキ ミルノアク ミルノニア モルヤニア ヤルリア ヤルリイ ヤルリウ ヤルリエ ヤルリオ ヤルリカ ヤルリキ ヤルリク ヤルリニア ヨルカア ヨルカイ ヨルカウ ヨルカエ ヨルカオ ヨルカカ ヨルカキ ヨルカク ヨルカシア ヨルカニア ルセミア ルセミイ ルセミウ ルセミエ ルセミオ ルセミカ ルセミキ ルセミク ルセミシア ルセミニア "
 "アクイラ ウクライナ エストニア エメンタール エルダーフラワー カシオペア カトゥアイ カトゥーラ カベルネ カマンベール カモミール クロアチア グリュイエール ゲイシャ ゴーダ シグナス スロバキア スロベニア セルビア ソーヴィニヨン チェダー ティピカ ネトル パカマラ パルメザン ピノノワール ブルガリア ブルボン ベラルーシ ペガスス ペパーミント ボスニア マケドニア マテ マラゴジッペ ムンドノーボ モルドバ モンテネグロ ラトビア リトアニア ルイボス ルーマニア レモングラス ローズヒップ "
 "フィジー トンガ サモア バヌアツ ソロモン諸島 キリバス ツバル ナウル パラオ マーシャル諸島 ミクロネシア パプアニューギニア バハマ バルバドス ジャマイカ トリニダードトバゴ ").split())
_KATA92 |= {w + "ー" for w in list(_KATA92)}
_METRIC92 = set(("客室稼働率 客室単価 宿泊客数 平均滞在泊 予約取消率 直予約比率 満室日数 閑散期率 繁忙期率 リピート率 口コミ評価 清掃時間 連泊比率 素泊比率 朝食比率 夕食比率 "
 "売上高 営業利益 経常利益 当期純利益 総資産 純資産 現金及び預金 売掛金 ").split())
_ALL92 = _ELEM92 | _KATA92 | _METRIC92
_NEAR92 = _ELEM92 | _KATA92
_BY92 = {}
for _w in _ALL92:
    _BY92.setdefault(_w[0], []).append(_w)
_TAIL92 = ("事業", "部門", "合計", "残高", "内訳", "セグメント",
          "連合会", "協会", "組合", "財団", "法人", "機構", "研究所",
          "センター", "本部", "支部", "分室", "出張所", "営業所", "工場",
          "事業所", "審議会", "委員会", "協議会", "連絡会", "懇話会",
          "研究会", "学会", "振興会", "対策室", "準備室", "事務局",
          "監査室", "検査所", "試験場", "観測所", "相談所",
          "群", "類", "科", "属", "目", "綱", "門", "界", "種",
          "亜種", "変種", "品種", "亜門", "亜綱", "亜目", "亜科",
          "亜属", "上科", "上目", "下目", "小目", "類群", "系群",
          "枝群", "節群", "層群", "帯群", "区群",
          "系統", "系列", "分野")

_CACHE92 = {}


def _seg92(s):
    if s in _CACHE92:
        return _CACHE92[s]
    best = [-1] * (len(s) + 1)
    best[0] = 0
    for i in range(len(s)):
        if best[i] < 0:
            continue
        for w in _BY92.get(s[i], ()):
            if s.startswith(w, i):
                j = i + len(w)
                best[j] = max(best[j], best[i] + 1)
    if len(_CACHE92) > 20000:
        _CACHE92.clear()
    _CACHE92[s] = best[len(s)]
    return best[len(s)]


def _stack92(s):
    if _seg92(s) >= 2:
        return True
    return any(s.endswith(t) and _seg92(s[:-len(t)]) >= 2
               for t in _TAIL92)


_SPANS92 = {}


def _spans92(s):
    if s in _SPANS92:
        return _SPANS92[s]
    starts = {}
    for j, c in enumerate(s):
        for w in _BY92.get(c, ()):
            if w in _NEAR92 and s.startswith(w, j) and \
                    len(w) > len(starts.get(j, "")):
                starts[j] = w
    spans, i = [], 0
    while i < len(s):
        hit = starts.get(i, "")
        if hit and "\u30a1" <= hit[0] <= "\u30f6" and (
                (i and "\u30a1" <= s[i - 1] <= "\u30f6") or
                (i + len(hit) < len(s)
                 and "\u30a1" <= s[i + len(hit)] <= "\u30f6")):
            # 長いカタカナ語の一部にすぎない一致は要素としない。
            # 要素の積み重ねでできる語は全体が要素へ分割できる
            a = i
            while a and ("\u30a1" <= s[a - 1] <= "\u30f6"
                         or s[a - 1] in "ー・"):
                a -= 1
            b = i + len(hit)
            while b < len(s) and ("\u30a1" <= s[b] <= "\u30f6"
                                  or s[b] in "ー・"):
                b += 1
            # 短い要素は実語の一部への一致が多いため、全体が
            # 要素へ分割できない限り要素としない
            if _seg92(re.sub(r"[ー・]", "", s[a:b])) < 2 and (
                    len(hit) <= 2 or not any(
                        j != i for j in starts
                        if i - 8 <= j <= i + len(hit) + 8)):
                hit = ""
        if hit:
            spans.append((i, i + len(hit)))
            i += len(hit)
        else:
            i += 1
    if len(_SPANS92) > 20000:
        _SPANS92.clear()
    _SPANS92[s] = spans
    return spans


def _grammar92(core):
    # 要素の出自によらない文法。実ラベル・通常形で反転する形
    # （残高・内訳尾辞、科目、・／ー／及び接続のカタカナ対）は除く
    if re.fullmatch(r"[0-9.]{4,}(事業|合計|部門)", core):
        return True
    if re.fullmatch(r"[一-龥々]{8,}(事業|合計|部門)", core):
        return True
    if re.fullmatch(r"[一-龥々]{10,}", core) and \
            core[-1] in "会室局所場":
        return True
    if re.fullmatch(r"[一-龥々]{8,}", core) and \
            core[-1] in "門綱科属類群":
        return True
    if re.fullmatch(r"[一-龥々]{4,}と[一-龥々]{4,}"
                    r"(事業|合計|部門|内訳|残高)", core):
        return True
    return False


def _extra_element_stop92(s, depth=0):
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    if not core or core in ("個別開示項目", "公表市場価格"):
        return None
    if core.endswith(("株式会社", "有限会社", "合同会社", "有限公司")):
        return None
    # 単独漢字（自然物）の対・四連＋事業（星空・山鳥等の通常形は通す）
    if re.fullmatch(r"[木根獣花草虫魚鳥]{2,4}事業", core):
        return "singlekanji92:" + core
    # 要素の出自によらない文法（_grammar92）
    if _grammar92(core):
        return "grammar92:" + core
    spans = _spans92(core)
    # 要素が語頭でも尾辞直前でもない中間位置に現れる形
    # （既存語を割る挿入形）。単独要素＋尾辞は通す
    if any(a > 0 and core[b:] not in _TAIL92 and core[b:]
           for a, b in spans):
        return "elem-infix92:" + core
    # 要素積み重ね＋集計・組織尾辞、区切り接続
    # （区切りを除くと積み重ねになる形）、
    # 尾辞で終わる形での要素の対（間隔の大きい積み重ねを含む）
    if _stack92(core):
        return "elem-stack92:" + core
    cleaned = re.sub(r"[・とやーのー]", "", core)
    if cleaned != core and _stack92(cleaned):
        return "elem-sep92:" + core
    if core.endswith(_TAIL92) and len(spans) >= 2:
        return "elem-pair92:" + core
    return None





# ブロック（漢字主体4〜6字、送り仮名1字・カタカナ2字まで）の
# 対・と／中黒接続、カタカナ16字以上、尾辞の重複、
# 数字を挟む漢字部品の対を位置と文法の一般形で止める。
# 単独ブロック＋事業／合計／部門、助詞句の実ラベル、
# 研究開発部門等の確立形は通す。
# 新分野・地名要素（最小化済み31+2）は既存要素集合へ加えた
_OKURI93 = set("さきみめりれけげせぜてでねべぺまばぱらわ")

def _block93(b):
    # 4〜6字、漢字3字以上、送り仮名は1字まで（助詞句は通す）
    if not 4 <= len(b) <= 6:
        return False
    kanji = sum(1 for c in b if "一" <= c <= "龥" or c == "々")
    hira = [c for c in b if "ぁ" <= c <= "ん"]
    kata = sum(1 for c in b if "ァ" <= c <= "ヶ" or c == "ー")
    return kanji >= 3 and len(hira) <= 1 and kata <= 2 and \
        all(c in _OKURI93 for c in hira) and \
        kanji + len(hira) + kata == len(b)

def _grammar93(core):
    # ブロック（漢字主体4〜6字）の対・と接続・中黒接続＋集計尾辞。
    # 単独ブロック＋尾辞、助詞句の実ラベル（連結財務諸表の資産合計等）は通す
    for tail in ("事業", "合計", "部門"):
        if core.endswith(tail):
            stem = core[:-len(tail)]
            parts = re.split(r"[と・]", stem)
            if len(parts) in (2, 3) and all(_block93(p) for p in parts):
                return "blocksep"
            if any(_block93(stem[:i]) and _block93(stem[i:])
                   for i in range(4, len(stem) - 3)):
                return "blockpair"
    # カタカナ16字以上＋集計尾辞（単独要素・実ラベルの最長級15字を超える）
    if re.fullmatch(r"[ァ-ヶー]{16,}(事業|合計|部門)", core):
        return "kata16"
    # ブロック＋尾辞の重複（事業合計・部門合計・残高合計）
    m = re.fullmatch(r"(.+)(事業|部門|残高)合計", core)
    if m and _block93(m.group(1)):
        return "taildup"
    # 数字を挟む漢字部品の対＋集計尾辞
    if re.fullmatch(r"[一-龥々]{4,}[0-9]+[一-龥々]{4,}(事業|合計|部門)", core):
        return "numbermid"
    return None



def _extra_element_stop93(s, depth=0):
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    if not core or core in ("個別開示項目", "公表市場価格"):
        return None
    if core.endswith(("株式会社", "有限会社", "合同会社", "有限公司")):
        return None
    g = _grammar93(core)
    return (g + "93:" + core) if g else None


# 混合ブロック（3〜6字、漢字1字以上、送り仮名2字まで、
# カタカナ4字まで。3字は漢字2字＋送り仮名1字のみ）の対・
# 接続、動詞命令形の対、地名要素の語頭・尾辞直前位置を
# 位置と文法の一般形で止める。単独ブロック・単独要素・
# 単独地名＋事業／合計／部門、助詞句の実ラベル、
# 海外製造系及びサービス系事業等の確立形は通す。
# 新分野要素（最小化済みカタカナ53+漢字6）は既存要素集合へ
# 加え、地名4は位置規則用にここへ置いた
_GEO94 = set("オーレスン スヴァールバル ボーンホルム ヤンマイエン".split())
_OKURI94 = set("さきみめりれけげせぜてでねべぺまばぱらわしじちぢつづぬふぶぷむるぐずす")
# 注: し/じ/ち/つ/ぬ/ふ/む/る/ぐ/ず/す は焼き増し・綴じ加工・引き伸ばし等の送り仮名

def _block94(b):
    if not 3 <= len(b) <= 6:
        return False
    kanji = sum(1 for c in b if "一" <= c <= "龥" or c == "々")
    hira = [c for c in b if "ぁ" <= c <= "ん"]
    kata = sum(1 for c in b if "ァ" <= c <= "ヶ" or c == "ー")
    if len(b) == 3 and not (kanji >= 2 and len(hira) == 1):
        return False
    return kanji >= 1 and len(hira) <= 2 and kata <= 4 and \
        all(c in _OKURI94 for c in hira) and \
        kanji + len(hira) + kata == len(b)

_SEP94 = r"(?:と|・|の|及び|または|並びに|ならびに|もしくは|若しくは|あるいは|や)"

def _grammar94(core):
    for tail in ("事業", "合計", "部門", "残高", "内訳"):
        if core.endswith(tail):
            stem = core[:-len(tail)]
            parts = re.split(_SEP94, stem)
            if len(parts) in (2, 3) and all(_block94(p) for p in parts) and \
                    not ("及び" in stem and any(
                        sum(1 for c in p if "ァ" <= c <= "ヶ" or c == "ー") >= 3
                        for p in parts)):
                return "blocksep94"
            if tail in ("事業", "合計", "部門") and any(
                    _block94(stem[:i]) and _block94(stem[i:]) and
                    not (("ァ" <= stem[i - 1] <= "ヶ" or stem[i - 1] == "ー")
                         and "ァ" <= stem[i] <= "ヶ")
                    for i in range(3, len(stem) - 2)):
                return "blockpair94"
    # 動詞命令形（〜え/け/…＋見ろ等）の積み重ね＋尾辞
    if re.fullmatch(r"([一-龥][えけせてねへめれげぜでべぺろ]){2}"
                    r"(合計|内訳|事業|部門)", core):
        return "verbform94"
    # 地名要素が集計尾辞の直前／語頭にあり、残りが3字以上ある形
    # （単独地名＋尾辞は通す。相手地名が未知でも位置で止める。
    # デンマークは実ラベル散文に現れるため要素に入れず残り側で受ける）
    for tail in ("事業", "合計", "部門"):
        if core.endswith(tail):
            stem = core[:-len(tail)]
            for w in _GEO94:
                if len(stem) >= len(w) + 3 and \
                        (stem.startswith(w) or stem.endswith(w)):
                    return "geoedge94"
    return None



def _extra_element_stop94(s, depth=0):
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    if not core or core in ("個別開示項目", "公表市場価格"):
        return None
    if core.endswith(("株式会社", "有限会社", "合同会社", "有限公司")):
        return None
    g = _grammar94(core)
    return (g + ":" + core) if g else None


# 動詞可能形（〜られる／e段＋る）の対＋集計尾辞を
# 位置と文法の一般形で止める。単独の可能形＋尾辞は通す。
# 新分野要素（最小化済み漢字10+カタカナ66）は既存要素集合へ
# 加え、積み重ね・中間位置・組織尾辞・複合語・指標語接続・
# 形容詞句・括弧内・長散文埋め込み等は既存の位置規則で止める
def _grammar95(core):
    if re.fullmatch(r"([一-龥][ぁ-ん]{0,2}られる"
                    r"|[一-龥][えけせてねへめれげぜでべぺ]る){2}"
                    r"(合計|内訳|事業|部門)", core):
        return "verbform95"
    return None



def _extra_element_stop95(s, depth=0):
    core = unicodedata.normalize("NFKC", s or "").strip().rstrip("。")
    if not core or core in ("個別開示項目", "公表市場価格"):
        return None
    if core.endswith(("株式会社", "有限会社", "合同会社", "有限公司")):
        return None
    g = _grammar95(core)
    return (g + ":" + core) if g else None

def _normal_label(text):
    """ラベル全体が通常形なら True（許可形外は fail-closed）。"""
    s = unicodedata.normalize("NFKC", text or "").strip()
    if not s:
        return True
    if _extra_element_stop60(s):
        return False
    if _extra_element_stop61(s):
        return False
    if _extra_element_stop62(s):
        return False
    if _extra_element_stop63(s):
        return False
    if _extra_element_stop64(s):
        return False
    if _extra_element_stop66(s):
        return False
    if _extra_element_stop67(s):
        return False
    if _extra_element_stop68(s):
        return False
    if _extra_element_stop69(s):
        return False
    if _extra_element_stop70(s):
        return False
    if _extra_element_stop71(s):
        return False
    if _extra_element_stop72(text):
        return False
    if _extra_element_stop73(text):
        return False
    if _extra_element_stop74(text):
        return False
    if _extra_element_stop75(text):
        return False
    if _extra_element_stop76(text):
        return False
    if _extra_element_stop77(text):
        return False
    if _extra_element_stop78(text):
        return False
    if _extra_element_stop79(text):
        return False
    if _extra_element_stop80(text):
        return False
    if _extra_element_stop81(text):
        return False
    if _extra_element_stop82(text):
        return False
    if _extra_element_stop83(text):
        return False
    if _extra_element_stop84(text):
        return False
    if _extra_element_stop85(text):
        return False
    if _extra_element_stop86(text):
        return False
    if _extra_element_stop87(text):
        return False
    if _extra_element_stop88(text):
        return False
    if _extra_element_stop89(text):
        return False
    if _extra_element_stop90(text):
        return False
    if _extra_element_stop91(text):
        return False
    if _extra_element_stop92(text):
        return False
    if _extra_element_stop93(text):
        return False
    if _extra_element_stop94(text):
        return False
    if _extra_element_stop95(text):
        return False
    # 長いラベル・句点後置でも未知単位語の判定は省略しない
    # （許可語の長い挟み込み・句点後置の迂回防止）。未知の
    # 英字語は指標語と同居すれば位置によらず _english_ok で
    # 止め、指標語の無い会社名列（Cebrace等）は通す。既知の
    # 単位語単独（Dodrans・Dodrans。等）は単位語彙で止まる
    s = s.rstrip("。")
    # 桁語の繰り返し（kilo kilo yen・thousand thousand yen等）
    if re.search(r"(?i)\b(kilo|thousand|million|billion|"
                 r"trillion|hundred|mega|giga|tera)\s+\1\b", s):
        return False
    # 空白・ピリオド区切りの通貨コード（U S D・U.S.D.等）
    if re.search(r"(?:^|[^A-Za-z])(?:[A-Z][ .]+){2}[A-Z]"
                 r"(?:$|[^A-Za-z])", s) or re.search(
            r"(?:^|[^A-Za-z])[A-Z]{2} [A-Z](?:$|[^A-Za-z])", s):
        return False
    # カタカナ未知単位語＋建て/換算/相当/表示/単位/ベースと
    # 括弧内カタカナ単独は、通常事業名の許可語以外止める
    # 未知単位語＋宣言位置（助詞・接尾・区切り・括弧後置）の
    # 一般形。助詞・区切りの言い換えで境界が決まらないよう、
    # 宣言位置の類全体で読む（カタカナ・漢字で共通）
    _decl = (r"(?:表示単位|値建て|建値|建て|建|換算|相当|"
             r"表示|単位|ベース|額|基準|準拠|方式|表記|明記|"
             r"記載|計上|算定|評価|貨幣|通貨|金額)")
    _particle = (r"(?:で|へ|から|により|によって|をもって|"
                 r"を用いて|にて|に)(?:表示|換算|計上|記載|"
                 r"表記|明記|算定|評価)?"
                 r"|に基づく|をもとに|における|による|での|"
                 r"を単位(?:とする)?")
    _bracket_decl = (r"\((?:表示単位|金額|貨幣|通貨|表記|"
                     r"計上|額|建て|建|換算|表示|単位|基準|"
                     r"準拠|方式|記載|明記|算定|評価|相当|"
                     r"ベース)\)")
    for _m in re.finditer(
            r"([ァ-ヶー]{2,})(?:[・ /\-、／:：;；|｜=_]?"
            + _decl + r"|" + _particle + r"|の" + _decl
            + r"|" + _bracket_decl + r")", s):
        if _m.group(1) not in _KATA_OK:
            return False
    for _m in re.finditer(
            r"\(\s*([ァ-ヶー]{2,})"
            r"(?:[・ /\-、／]?(?:建て|建|換算|相当|表示|単位|"
            r"ベース|額|基準|準拠|方式|表記|明記|記載|計上|"
            r"算定|評価))?\s*\)", s):
        if _m.group(1) not in _KATA_OK:
            return False
    for _m in re.finditer(
            r"単位[はがを:：・/\- =]?([ァ-ヶー]{2,})", s):
        if _m.group(1) not in _KATA_OK:
            return False
    # 漢字伝統単位の次点（斤・勺・畝・里・間・尺・寸・朱・
    # 才・毛・糸・忽・尋・丈・町・石・両・分・厘・反・歩等）
    # の表示/単位/額/括弧/数詞接頭形は金額ラベルで通さない
    # 百分比・百分率は比率の通常名であり、百＋分の数詞形
    # として止めない
    _s_nopct = s.replace("百分比", "").replace("百分率", "")
    if re.search(r"店舗(?:表示|単位|額)", s) or \
            re.search(r"[" + _KANJI_UNIT + r"]"
                 r"(?:表示|単位|額|建て|建|換算|相当|ベース|"
                 r"で表示|による表示|にて表示|に換算|"
                 r"[・ ]ベース)", s) or \
            re.search(r"(?:^|[^一-龥])[" + _KANJI_UNIT + r"]"
                 r"(?:[・ /\-、／:：;；|｜=_]?" + _decl
                 + r"|" + _particle + r"|の" + _decl
                 + r"|" + _bracket_decl + r")", s) or \
            re.search(r"単位[はがを:：・/\- =]?"
                      r"[" + _KANJI_UNIT + r"]", s) or \
            re.search(r"\(\s*[" + _KANJI_UNIT + r"]"
                      r"(?:表示|単位|額|ベース|建て|建|換算|"
                      r"相当|基準|準拠|方式|表記|明記|記載|"
                      r"計上|算定|評価)?\s*\)", s) or \
            re.search(r"(?:千|万|百|十|億|拾|阡|廿|卅|佰|萬|"
                      r"兆|京|壱|弐|参|肆|伍|陸|漆|捌|玖)"
                      r"[" + _KANJI_UNIT + r"]", _s_nopct) or \
            re.search(r"(?:一|二|三|四|五|六|七|八|九|零|〇|"
                      r"壱|弐|参|肆|伍|陸|漆|捌|玖|\d)"
                      r"[斤勺畝里間尺寸朱才毛糸忽尋丈町石両分厘"
                      r"反歩貫匁俵升合斗坪畳挺領把杯皿梱帖釜樽"
                      r"函匙鉢壺籠椀掴握摘撮畦陌錙銖鎰鈞仞咫跬"
                      r"双対包刻幅揃文段軸連銭頃膳砲艦艇輌顆斛"
                      r"駄塊輪尾脚門折](?![車駆])", _s_nopct):
        return False
    # 通常複合語・組織名詞の許可形（単位専用字・助数詞の
    # 判定から除く。宣言隣接層と一般閉鎖で共用する）
    _allow = (
        r"(?:セグメント|事業部|営業部|事業|会社|部門|地域|店舗|"
        r"工場|支店|本社|本部|事務所|営業所)間|"
        r"期間|時間|年間|月間|週間|専門|部門|"
        r"場合|総合|適合|都合|合算|合意|合同|合弁|合併|"
        r"合計|分野|分析|包括|対象|間接|間隔|町内|"
        r"区分|持分法|持分|処分|割合|部分|成分|"
        r"対外部|対内部|対外|対内|企業結合|結合|対照|車両|"
        r"対価|中間|番号|分類|合 計|年度分|消去分|繰延分|"
        r"丈夫|尋常|忽然|双方向|幅広|軸受|銭湯|脚注|"
        r"対策|集合|統合|複合|分離|製剤|厨房|"
        r"折半|寸法|里程|毛糸|毛皮|刻印|尾行|包装|"
        r"言葉|暖房|薬剤|段階|車輪|金銭|対する|"
        r"株式|決済型|組替|借入金|再測定|"
        r"[一二三四五六七八九十][輪輌][車駆]|第\d+号")
    _declword = (
        r"(?:申告|開示|公表|発表|報告|登録|記録|保管|保有|査定|"
        r"鑑定|見積|請求|入金|出金|送金|標記|決済|受け取り|"
        r"受取り|届出|提出|交付|引渡し|受領|支払|受取|精算|"
        r"換金|両替|表示単位|値建て|建値|建て|換算|相当|表示|"
        r"単位|ベース|表記|明記|記載|計上|算定|評価|貨幣|通貨|"
        r"金額|明示|掲記|測定|計測|算出|受払|基準|準拠|方式)")
    # 宣言・業務動作名詞の類。宣言隣接層は宣言語の強弱と
    # 対象（未知語・既知通貨語・単字・助数詞・英字コード・
    # ひらがな）によらず同じ位置文法で読み、長さ・散文・
    # 列挙の接頭接尾でも省略しない。散文中の通常複合語は
    # 助詞・複合語の後続位置で通し、終端・組織名詞・指標語
    # の位置に立つ同居形だけを止める
    _actword = (
        r"(?:取得|売却|購入|販売|仕入|在庫|棚卸|取引|売買|譲渡|"
        r"担保|借入|貸付|預金|積立|引当|償却|減損|決算|予算|"
        r"実績|見込|予想|計画|目標|配当|増資|減資|分割|承継|"
        r"委託|受託|契約|解約|更新|締結|発行|償還|利息|配賦|"
        r"按分|集計|控除|加算|振替|繰越|繰延|前払|未払|前受|"
        r"未収|買掛|売掛|手形|小切手|為替|建玉|券面|額面|相場|"
        r"対価|残高|処分|返済|引受|募集)")
    _daword = r"(?:" + _declword + r"|" + _actword + r")"
    _sep = r"[^一-龥ぁ-んァ-ヶーA-Za-z0-9]*"
    _sep2 = r"[^一-龥ぁ-んァ-ヶーA-Za-z0-9()（）]*"
    _orgend = r"(?:事業|部門|会社|グループ|本部|工場)"
    _term = r"(?:$|" + _orgend + r"|売上高|収益|利益|残高)"
    # 一般閉鎖（反転形）: 説明できない要素（既知通貨語・未知
    # カタカナ語・助数詞字・単字カタカナ・英字コード）を含む
    # ラベルは、同居語が宣言・動作名詞か、その同義語か、終端が
    # 組織名詞・指標語か、その他の名詞か、間に挟み語があるかに
    # よらず、通常複合語として説明できる形（修飾語＋通貨語で
    # 終わる形、未知語＋組織名詞で終わる形、略語＋組織名詞等）
    # 以外は金額ラベルとして通さない。句点の後置・前置・
    # 挿入では逃れられないよう句点を除いて読み、散文
    # （句点とひらがな句のある文）だけ除く
    _hira_n = len(re.findall(r"[ぁ-ん]", s))
    # 散文の例外は文の長さのある形に限る。短いラベル形へ
    # ひらがな句と句点を付けても散文にはならず、句読点の
    # 字面によらず一般閉鎖で読む
    _prose = "。" in (text or "") and _hira_n >= 3 and (
        len(s) > 25 or re.search(
            r"[はがをに].*(?:とおり|です|ます|である|"
            r"であります|ありません|ください|しております|該当)",
            s))
    if _prose:
        # 散文例外は実ラベルの文形（主語句＋助詞＋以下の
        # とおり等の述語）に限る。文末の助詞・述語と文頭の
        # 助詞、長いひらがな述語を取り除いた核がラベルとして
        # 止まる形は、述語の後置・前置では散文にならない
        _core = re.sub(
            r"(?:[はがを][ぁ-ん]{10,})?(?:[はがを]、?)?"
            r"(?:以下の|次の|下記の)?(?:とおり)?"
            r"(?:です|ます|である|であります|ありません|"
            r"ください|しております|しています|であり)?$",
            "", s)
        _core = re.sub(r"^[はがを]", "", _core)
        # 核に文の構造（助詞・読点・括弧・動詞句）がある
        # 実ラベルの文は散文として通し、構造の無いラベル形の
        # 核と、構造を除いた骨格に宣言・動作名詞＋終端名詞
        # を含む核だけを一般閉鎖へ回す（主要な為替レートは
        # 以下のとおり等の実文は通す）
        _skel = re.sub(r"[^一-龥ァ-ヶーA-Za-z]", "", _core)
        # 散文の節（読点・助詞で区切った単位）が、代理要素
        # （通貨語・単字・英字コード・単独漢字）＋宣言・動作
        # 名詞＋終端名詞、または宣言・動作名詞＋通貨語・単独
        # 漢字＋終端名詞のラベル形で単独では止まる形は、長い
        # 漢字列の前置・後置や述語の言い換え（参照ください・
        # 該当します・につきまして・長いひらがな述語・括弧・
        # 引用）で散文例外へ逃れられない。節の位置と長さに
        # よらず同じ形で読む
        _endp = (r"(?:営業所|事務所|事業部|売上高|事業|部門|"
                 r"会社|費用|資産|負債|利益|収益|残高|工場|支店|"
                 r"本社|本部|地域|店舗|分野|市場|売上|金額|窓口|"
                 r"法人|割合|拠点|単位|比率|収入|支出|損益|倉庫|"
                 r"施設|機関|組織)")
        _currp = r"(?:レート|ドル|ユーロ|ポンド|ウォン|バーツ|ルピー|フラン)"
        # 中間の2字語の字面（宣言・動作名詞かその同義語か）に
        # よらず、代理要素＋2字語＋終端名詞の節で読む
        _clause_re = re.compile(
            r"^(?:(?:" + _currp
            + r"|[ァ-ヶー]|[A-Za-z]{1,3}|[一-龥])"
            + r"[一-龥]{2}" + _endp + r"|[一-龥]{2}"
            + r"(?:" + _currp + r"|[一-龥])" + _endp
            + r")(?:注記?)?$")
        _enum = re.match(r"^[ァ-ヶー][．、.]", s)
        _body = s[_enum.end():] if _enum else s
        for _cl in re.split(r"[、，はがをに]", _core):
            if re.search(r"[ぁ-ん]", _cl):
                continue
            _cl_skel = re.sub(
                r"[^一-龥ァ-ヶーA-Za-z]", "",
                re.sub(r"\([^()]*\)", "", _cl))
            if _clause_re.match(_cl_skel) and not re.search(
                    r"的|親会社|^注記?", _cl_skel) and not (
                    _cl_skel[:1] in
                    "非未不純対当総再既各本同他全新旧前後内外上下有無住"
                    and re.match(r"[一-龥]{5}$", _cl_skel)) \
                    and not _normal_label(
                    _cl.strip("「」『』()（） ")):
                return False
        # 列挙記号＋文の例外は、列挙の直後の節が宣言・動作
        # 名詞＋終端名詞のラベル形で始まる形には適用しない
        # （イ、申告営業所は…・イ、猫申告営業所部門…は…等。
        # イ．各セグメントの売上高は…等の実文は通す）
        if _enum:
            _first = re.split(r"[、，はがをに]", _body)[0]
            _first_skel = re.sub(r"[^一-龥ァ-ヶーA-Za-z]", "",
                                 _first)
            if re.match(r"(?:" + _currp
                        + r"|[ァ-ヶー]|[A-Za-z]{1,3}|[一-龥])?"
                        + r"[一-龥]{2}" + _endp, _first_skel):
                return False
        if len(_core) >= 2 and _core != s and (
                not re.search(
                    r"[はがをにへとでのもやな、，\u300c\u300d"
                    r"\u300e\u300f()（）]|[ぁ-ん]{2,}", _core)
                or len(_skel) <= 12 and re.search(
                    r"(?:申告|報告|標記|公示|告知|通知|決済|"
                    r"取得|売却|仕入|連絡|購買|調達|供給|輸出|"
                    r"輸入|製造|買収|申請|承認|監査|保険|税金)"
                    r"(?:営業所|事務所|事業部|売上高|事業|部門|"
                    r"会社|費用|資産|負債|利益|収益|残高|工場|"
                    r"支店|本社|本部|地域|店舗|分野|市場|売上|"
                    r"金額|窓口|法人|割合|拠点|単位|比率)",
                    _skel)) and not _normal_label(_core):
            _prose = False
    if not _prose:
        s = re.sub(r"[。…‥]+", "", s)
        _mod = {"為替", "平均", "期末", "期首", "期中", "換算",
                "予約", "金利", "割引", "実効", "法定", "負担",
                "政策", "基準", "公定", "市場", "実勢", "日本",
                "韓国", "台湾", "中国", "香港", "英国", "米国",
                "欧州", "米", "豪", "英", "独", "仏", "千", "百",
                "万", "億", "新", "旧", "高", "低", "日", "月", "年"}
        _geo = {"海外", "国内", "日本", "米国", "欧州", "アジア",
                "北米", "南米", "中国", "韓国", "台湾", "香港",
                "英国", "全社", "連結", "個別"}
        _orgx = (r"(?:事業|部門|会社|グループ|本部|工場|"
                 r"株式会社|有限会社|合同会社|関連事業|関連会社)")
        _unitk_list = ("ドル", "ユーロ", "レート", "ポンド",
                       "ウォン", "バーツ", "ルピー", "フラン")

        def _kata_known(run):
            if run in _KATA_OK:
                return True
            reach = {0}
            for i in range(len(run)):
                if i in reach:
                    for j in range(i + 2, len(run) + 1):
                        if run[i:j] in _KATA_OK:
                            reach.add(j)
            return len(run) in reach

        def _seg_ok(txt, vocab):
            reach = {0}
            for i in range(len(txt)):
                if i in reach:
                    for w in vocab:
                        if txt.startswith(w, i):
                            reach.add(i + len(w))
            return len(txt) in reach

        # 複合事業名の許可は、カタカナ語＋区切り＋修飾語＋
        # カタカナ語＋組織名詞の形で修飾語が産業または地理語
        # 1語だけの形に限る。修飾語の組合せ（産業＋地理語・
        # 地理語同士・産業の繰り返し）や宣言・動作名詞・単独
        # 漢字を含む修飾語は、頭語・後続語が既知語か未知語か、
        # 区切りの字面によらず許可しない（実ラベルは
        # ウエアラブル・産業プロダクツ事業の1形のみ）
        _comp_all = re.fullmatch(
            r"[ァ-ヶー]{2,}[・、/／&＆\-―]([一-龥]+)"
            r"[ァ-ヶー]{2,}" + _orgx, s)
        if _comp_all and _comp_all.group(1) not in (
                _geo | {"産業"}):
            return False
        # 隣接する同じ漢字2字語の繰り返しは通常複合語では
        # ない（決済決済営業所等。字面によらない）
        if re.search(r"([一-龥]{2})\1[一-龥]{2,}", s):
            return False
        for _m in re.finditer(r"[ァ-ヶー]{2,}", s):
            _run = _m.group(0)
            _before, _after = s[:_m.start()], s[_m.end():]
            # 既知通貨語が許可語彙の要素として現れる形
            for _u in _unitk_list:
                _i = _run.find(_u)
                if _i < 0:
                    continue
                _left, _right = _run[:_i], _run[_i + len(_u):]
                if (_left and not _kata_known(_left)) or \
                        (_right and not _kata_known(_right)):
                    continue
                _aft = _right + _after
                _aft_c = re.sub(
                    r"^[・、\s/／\-:：;；|｜=_]*"
                    r"(?:等|その他)?[・、\s/／\-:：;；|｜=_]*$",
                    "", _aft).strip(")）")
                if len(_aft_c) >= 1 and not re.fullmatch(
                        _orgx + r"|売上高|収益|利益|残高", _aft):
                    return False
                for _k in re.findall(r"[一-龥]+", _before):
                    if not _seg_ok(_k, _mod):
                        return False
                if _before and re.search(r"[ぁ-ん]", _before) \
                        and re.search(r"[一-龥]", _before):
                    return False
            # 未知カタカナ語が漢字複合語と同居する形
            if _kata_known(_run) or any(
                    _run == _u or _run.endswith(_u)
                    for _u in _unitk_list):
                continue
            if re.fullmatch(r"[・、\s]?その他(?:[・、\s]"
                            + _orgx + r")?", _after):
                continue
            if re.fullmatch(_orgx, _after) and (
                    not _before
                    or _before[-1] in "・、 ／/-"
                    and any(_r != "その他" for _r in
                            re.findall(r"[ァ-ヶー]{2,}",
                                       _before))
                    or re.search(r"[・、／/＆&]", _before)
                    and re.search(r"[ァ-ヶー]{2,}", _before)
                    or re.fullmatch(r"[一-龥]+", _before)
                    and _seg_ok(_before, _geo)
                    or re.fullmatch(
                        r"[一二三四五六七八九十][輪輌]車用",
                        _before)):
                continue
            if re.fullmatch(
                    r"[一二三四五六七八九十][輪輌]車用",
                    _before) and not _after:
                continue
            # 区切りを挟む複合事業名（未知語・産業プロダクツ事業等）
            _comp = re.fullmatch(
                r"[・、／/＆&]([一-龥]*)([ァ-ヶー]{2,})"
                r"(?:及び|並びに|および)?" + _orgx, _after) \
                if not _before or \
                _before[-1] in "・、 ／/-＆&" else None
            # 複合許可の修飾語は実ラベルで必要な形だけに限る
            # （実測: ウエアラブル・産業プロダクツ事業の産業と
            # 地理語のみ。猫龍・産業猫等の単独漢字を含む修飾語
            # では許可しない）
            if _comp and _comp.group(2) not in (
                    "その他", "グループ") and (
                    not _comp.group(1)
                    or _comp.group(1) in _geo | {"産業"}):
                continue
            if (not _before or _before[-1] in "・、 ／/-＆&") \
                    and re.fullmatch(r"(?:及び|並びに|および)"
                                     + _orgx, _after):
                continue
            if re.match(r"[一-龥]{2,}", _after) or \
                    re.search(r"[一-龥]{2,}$", _before) or \
                    re.search(r"[一-龥]", _before + _after) \
                    and (len(s) <= 40
                         or re.match(r"[ぁ-んー]{10,}", s)
                         or re.search(r"[ぁ-んー]{10,}$", s)):
                return False
        # 助数詞字が通常複合語の許可形を除いて残る形
        _rest_g = re.sub(_allow, "",
                         s.replace("百分比", "").replace(
                             "百分率", ""))
        _counter_g = ("斤勺畝里間尺寸朱才毛糸忽尋丈町石両分厘"
                      "反歩貫匁俵升合斗坪畳膳砲艦艇輌顆斛駄塊錠"
                      "剤滴軒封茎艘駒翼錘桁枡桝圭抄掬挺領把杯皿"
                      "梱帖釜樽函匙鉢壺籠椀掴握摘撮畦陌錙銖鎰鈞"
                      "仞咫跬双対包刻幅揃軸銭頃尾脚折棹階門輪葉"
                      "房層枝服粒号番頁秤盞桶黍盃櫃甕槽粟壷匣篭"
                      "箪笥櫓")
        if any(c in _counter_g for c in _rest_g) and len(
                re.sub(r"[^一-龥ぁ-んァ-ヶーA-Za-z0-9]",
                       "", _rest_g)) > 1 and (
                len(s) <= 40 or re.search(
                    "[" + _counter_g + r"][一-龥]{2,}|"
                    r"[一-龥]{2,}[" + _counter_g + "]",
                    s) or re.match(r"[ぁ-んー]{10,}", s)
                or re.search(r"[ぁ-んー]{10,}$", s)
                and re.search(
                    "[" + _counter_g + r"][一-龥]|"
                    r"[一-龥][" + _counter_g + "]",
                    _rest_g)):
            return False
        def _strip_filler(txt, rev=False):
            # 隣接判定の挟み字（区切り・数字・記号・注記括弧・
            # ひらがな）は助詞かどうかによらず字数・字面に
            # よらず除く（ドは申告営業所・申告営業所はド等。
            # 未行使のオ等の所有格の形だけ下で除く）
            while txt:
                if rev:
                    _bm = re.search(r"\([^()]*\)$", txt)
                    if _bm:
                        txt = txt[:_bm.start()]
                        continue
                    _c = txt[-1]
                    if re.match(r"[^一-龥ァ-ヶーA-Za-z]",
                                _c):
                        txt = txt[:-1]
                        continue
                    break
                _bm = re.match(r"\([^()]*\)", txt)
                if _bm:
                    txt = txt[_bm.end():]
                    continue
                _c = txt[0]
                if re.match(r"[^一-龥ァ-ヶーA-Za-z]", _c):
                    txt = txt[1:]
                    continue
                break
            return txt

        # 単字カタカナが漢字複合語と隣接する形。字形・区切り・
        # 挟み字の字数と字面・終端の長さ・尾の長さによらず、
        # 挟み字を除いて漢字複合語に隣接すれば止める。
        # 数詞＋ヶ月等の期間表示と、列挙記号＋文（イ．各…）
        # だけを通す
        for _m in re.finditer(
                r"(?<![ァ-ヶー])([ァ-ヶー])(?![ァ-ヶー])", s):
            _before, _after = s[:_m.start()], s[_m.end():]
            if _m.group(1) in "ヶヵカ" and _before[-1:].isdigit() \
                    and _after[:1] in "月年月日間":
                continue
            if _m.start() == 0 and _after[:1] in "．、." \
                    and len(s) > 25 and _hira_n >= 3 and not \
                    re.match(
                        r"(?:レート|ドル|ユーロ|[ァ-ヶー]"
                        r"|[A-Za-z]{1,3}|[一-龥])?"
                        r"(?:申告|報告|標記|公示|告知|通知|決済|"
                        r"取得|売却|仕入|連絡|購買|調達|供給|輸出|"
                        r"輸入|製造|買収|申請|承認|監査|保険|税金)"
                        r"(?:営業所|事務所|事業部|売上高|事業|部門|"
                        r"会社|費用|資産|負債|利益|収益|残高|工場|"
                        r"支店|本社|本部|地域|店舗|分野|市場|売上|"
                        r"金額|窓口|法人|割合|拠点|単位|比率)",
                        re.sub(r"[^一-龥ァ-ヶーA-Za-z]", "",
                               re.split(r"[、，はがをに]",
                                        _after[1:])[0])):
                continue
            # 所有格の単字（未行使のオ・契約上のキ）は、前の
            # 複合語に宣言・動作名詞＋終端名詞の形が無い場合
            # だけ通す（申告営業所のドは止める）
            if _m.end() == len(s) and _before.endswith("の") \
                    and not re.search(
                        r"(?:申告|報告|標記|公示|告知|通知|決済|"
                        r"取得|売却|仕入|連絡|購買|調達|供給|輸出|"
                        r"輸入|製造|買収|申請|承認|監査|保険|税金)"
                        r"(?:営業所|事務所|事業部|売上高|事業|部門|"
                        r"会社|費用|資産|負債|利益|収益|残高|工場|"
                        r"支店|本社|本部|地域|店舗|分野|市場|売上|"
                        r"金額|窓口|法人|割合|拠点|単位|比率)",
                        re.sub(r"[^一-龥ァ-ヶーA-Za-z]", "",
                               _before)):
                continue
            _b = _strip_filler(_before, True)
            _a = _strip_filler(_after)
            if re.match(r"[一-龥]{2,}", _a) or \
                    re.search(r"[一-龥]{2,}$", _b):
                return False
        # 英字コードが組織名詞以外の漢字複合語と同居する形
        _abbr = {"IFRS", "IAS", "IFRIC", "ASU", "FVTPL",
                 "FVTOCI", "EBITDA", "IT", "DX", "AI", "USA",
                 "AG", "NV", "SA", "LLC", "LTD", "INC"}
        _actx = (r"(?:申告|報告|標記|決済|取得|売却|仕入|"
                 r"公示|告知|通知|連絡|購買|調達|供給|輸出|"
                 r"輸入|製造|買収|申請|承認|監査|保険|税金)")
        for _m in re.finditer(
                r"(?<![A-Za-z0-9])(?:[A-Z]+(?:[-./][A-Z0-9]+)+"
                r"|[A-Z] [A-Z]|[A-Z]{2,3}\d*|[A-Z]\d|[A-Z])"
                r"(?![A-Za-z0-9])", s):
            # 英字コード・略語は同居する漢字複合語の字面
            # （宣言・業務動作名詞かその同義語か）によらず、
            # 挟み字を除いて隣接する漢字複合語が修飾語＋
            # 終端名詞の形なら止める。終端名詞だけの通常形
            # （事業A・AI事業・プランB・M&A関連コスト等）と
            # 参照形（IAS第39号による期首残高）は通す
            _cb = _strip_filler(s[:_m.start()], True)
            _ca = _strip_filler(s[_m.end():])
            _mb = re.search(r"[一-龥]+$", _cb)
            _ma = re.match(r"[一-龥]+", _ca)
            _core_c = re.split(
                r"[及並]", (_mb.group(0) if _mb else "")
                + (_ma.group(0) if _ma else ""))[0]
            # 終端名詞の字面によらず、英字コードに隣接する
            # 漢字複合語が修飾語＋終端名詞の長さ（4字以上、
            # 短いラベルでは接辞でない単独漢字を含む3字）に
            # なれば止める。終端名詞だけの通常形（事業A・
            # AI事業・プランB・M&A関連コスト等）と会計基準の
            # 略語（IFRS・IAS等）の参照形は通す
            if _m.group(0).rstrip("0123456789") not in (
                    "IFRS", "IAS", "IFRIC", "ASU", "FVTPL",
                    "FVTOCI", "EBITDA") and (
                    len(_core_c) >= 4 and (len(s) <= 25
                    or re.search(_daword, _core_c))
                    or len(_core_c) == 3
                    and len(s) <= 25 and not (
                        _core_c[0] in "非未不純対当総再既各本同他全新旧前後内外上下有無住"
                        or _core_c[-1] in "前後末首性品料店用別系産車税子総益損純期業等間道所外高部")):
                return False
            # 英字コード・略語は字数・位置・空白・ひらがなや
            # 基準・関連・金融等の挟み語によらず、宣言・業務
            # 動作名詞と同居すれば止める
            if re.search(_actx, s) and (len(s) <= 25 or re.match(
                    r"[^一-龥ァ-ヶーA-Za-z]*" + _actx,
                    s[_m.end():]) or re.search(
                    _actx + r"[^一-龥ァ-ヶーA-Za-z]*$",
                    s[:_m.start()]) or re.search(
                    _actx + r"[一-龥]{2,}"
                    + re.escape(_m.group(0)) + r"[ぁ-んー]*$",
                    s)):
                return False
            if len(_m.group(0)) == 1:
                continue
            if _m.group(0).rstrip("0123456789") in _abbr:
                _rest_a = s[:_m.start()] + s[_m.end():]
                if re.fullmatch(r"[一-龥]{4,}", _rest_a) and \
                        re.search(_orgx + r"|営業所$|事務所$|費用$", _rest_a) \
                        and not re.search(
                            r"関連|金融|表示|基準|科目",
                            _rest_a):
                    return False
                continue
            _rest_c = re.sub(r"第\d+号", "",
                             s[:_m.start()] + s[_m.end():])
            _kanji = re.findall(r"[一-龥]+", _rest_c)
            if _kanji and sum(len(k) for k in _kanji) >= 2 \
                    and not (len(_kanji) == 1 and re.fullmatch(
                        _orgx, _kanji[0])):
                return False
        # 宣言語と終端名詞の位置文法: 申告・報告・標記・
        # 公示・告知・通知はセグメント修飾語ではなく、終端
        # 名詞（組織・指標・施設等の名詞）と隣接し、ほかに
        # 漢字の塊があれば、塊が単独漢字・偶数漢字・接辞
        # 漢字・三字塊のいずれでも、記号・数字・ひらがな・
        # 括弧の挿入や終端名詞の言い換えによらず止める。
        # 終端名詞の後に宣言・動作名詞が立つ形も同じ
        # （猫申告売上・申告猫売上・猫龍申告営業所・
        # 前申告営業所・申告前営業所・猫営業所申告等。
        # 報告セグメント・報告期間・輸出事業等は終端名詞
        # との隣接と余分な塊が無く通る）
        _decl6 = r"(?:申告|報告|標記|公示|告知|通知)"
        _endx = (r"(?:営業所|事務所|事業部|売上高|合計額|"
                 r"事業|部門|会社|費用|資産|負債|現金|数量|"
                 r"単価|価格|件数|総額|内訳|明細|一覧|情報|"
                 r"状況|推移|動向|利益|収益|残高|工場|支店|"
                 r"本社|本部|地域|店舗|分野|市場|売上|金額|"
                 r"収入|支出|損益|倉庫|施設|機関|組織|単位|"
                 r"比率|窓口|法人|割合|拠点|項目|科目|区分|"
                 r"分類|対象|範囲|期間|時点|方法|基準|内容|"
                 r"結果|状態|規模|水準|程度|様式|形式|種類|"
                 r"部類)")
        _ins = r"[^一-龥ァ-ヶーA-Za-z]*"
        # 尾の注記・数字・記号・ひらがなは字面によらず除いて
        # 読む。終端名詞の字面（窓口・法人・割合・拠点等）に
        # よらず、余分な漢字塊＋宣言語＋漢字複合語で止める
        _tail = r"(?:\([^()]*\)|注記?)?[^一-龥ァ-ヶーA-Za-z]*$"
        # 宣言・業務動作名詞の位置文法は宣言語6語に限らず
        # 動作名詞の類全体で読む。余分な単独漢字（接辞でない
        # もの）が動作名詞の前後に立ち、終端名詞の字面や
        # 尾の漢字・数字・注記によらず漢字複合語が続く形と、
        # 単独漢字＋注記字＋動作名詞＋終端名詞の形を止める
        # （猫決済項目・決済猫項目・猫決済営業所備考・
        # 猫注決済営業所等。未決済残高・購買事業・輸出事業等
        # の通常形は余分な単独漢字が無く通る）
        _affix = "非未不純対当総再既各本同他全新旧前後内外上下有無住先年月日額金益損費率的料首動差"
        _declall = (r"(?:" + _daword
                    + r"|公示|告知|通知|連絡|購買|調達|供給|輸出|"
                    r"輸入|製造|買収|申請|承認|監査|保険|税金|"
                    r"伝達|発信|案内|説明|紹介|掲載|提示|送付|"
                    r"配布|公知|告示|申込|登記|認定|許可|認可|"
                    r"審査|検査|調査|確認|検証|計算)")
        _ins2 = r"[^一-龥ァ-ヶーA-Za-zぁ-ん]*"
        if re.search(r"^[^一-龥ァ-ヶーA-Za-z]*(?!["
                     + _affix + r"])[一-龥]" + _ins2 + _declall
                     + _ins2 + _endx
                     + r"(?:[一-龥]{2})?" + _tail, s) or \
                re.search(r"(?:^|[^一-龥])[一-龥][注記備参添別付]"
                          + _ins + _actx + _ins + _endx + _tail,
                          s) or \
                re.search(r"[一-龥]" + _ins + _decl6 + _ins
                          + _endx + _tail, s) or \
                re.search(r"^[^一-龥ァ-ヶーA-Za-z]*" + _declall
                          + _ins2 + r"(?!["
                          + _affix + r"])[一-龥]" + _ins2 + _endx
                          + r"(?:[一-龥]{2})?" + _tail, s) or \
                re.search(_decl6 + _ins + r"[一-龥]+" + _ins
                          + _endx + _tail, s) or \
                re.search(r"[一-龥]" + _ins + _endx
                          + r"[^一-龥ァ-ヶーA-Za-zぁ-ん]*"
                          + _actx + _tail, s):
            return False
        # 単独漢字の構造閉鎖: 漢字だけのラベルは終端名詞を
        # 除いた修飾部が2字語と接頭・接尾・中間接辞（非・未・
        # 性・等・前等）で分割できなければ止める。単独漢字が
        # 宣言・同義語の前後どちらにあっても、区切りを挟ん
        # でも字面によらず同じ（猫申告営業所・申告猫営業所・
        # 猫・申告営業所・猫配達営業所等。税引前利益・
        # 非流動資産・自動車機器事業等は分割できて通る）
        _kjs = re.sub(r"^[ぁ-んー]+|[ぁ-んー]+$", "", s)
        _kjs = re.sub(
            r"(?:\([^()]*\)|注記?)?"
            r"[^一-龥ァ-ヶーA-Za-zぁ-ん]*$", "", _kjs)
        _kj = re.sub(r"[^一-龥]", "", _kjs) if re.fullmatch(
            r"[一-龥・、／/\- ]+", _kjs) else ""
        _modk = ""
        for _e in ("営業所", "事務所", "事業部", "売上高",
                   "合計額", "事業", "部門", "会社", "費用",
                   "資産", "負債", "現金", "数量", "単価",
                   "価格", "件数", "総額", "内訳", "明細",
                   "一覧", "情報", "状況", "推移", "動向",
                   "利益", "収益", "残高", "工場", "支店",
                   "本社", "本部", "地域", "店舗", "分野",
                   "市場"):
            if _kj.endswith(_e) and len(_kj) > len(_e):
                _modk = _kj[:-len(_e)]
                break
        if len(_modk) >= 3 and len(_modk) % 2:
            _pre = set("非未不純対当総再既各本同他全新旧前後"
                       "内外上下有無住")
            _suf = set("前後末首性品料店用別系産車税子総益損"
                       "純期業等間道所外")
            _mid = set("未性等前後金車的高権忠")

            def _segk(i, used3):
                if i == len(_modk):
                    return True
                if i + 2 <= len(_modk) and _segk(i + 2, used3):
                    return True
                c = _modk[i]
                if (i == 0 and c in _pre
                        or i == len(_modk) - 1 and c in _suf
                        or 0 < i < len(_modk) - 1
                        and c in _mid) and _segk(i + 1, used3):
                    return True
                return not used3 and len(_modk) >= 5 and \
                    i + 3 <= len(_modk) and \
                    _modk[i + 2] in "産車品料店子金税社" and \
                    _segk(i + 3, True)

            if not _segk(0, False):
                return False
        # 漢字5字の複合語は、2字語と接尾字で終わる3字語と
        # 接辞の単独漢字で分割できなければ、終端名詞の字面に
        # よらず止める（猫開示窓口・開示猫項目・猫伝達法人等。
        # 従業員給付・資本的支出・発行年月日・引当金形等は
        # 3字語で分割できて通る）
        if len(_kj) == 5:
            _pre5 = set("非未不純対当総再既各本同他全新旧前後"
                        "内外上下有無住被")
            _suf5 = set("前後末首性品料店用別系産車税子総益損"
                        "純期業等間道所外")
            _mid5 = set("未性等前後金車的高権忠")
            _suf3 = set("金額書表数員的日率他等法型系者体都区名"
                        "権具品地帯定付費化下及能再計人高部払時枠"
                        "超社年上状益") | _suf5
            _reach = {0}
            for _i in range(5):
                if _i not in _reach:
                    continue
                if _i + 2 <= 5:
                    _reach.add(_i + 2)
                if _i + 3 <= 5 and _kj[_i + 2] in _suf3:
                    _reach.add(_i + 3)
                _c5 = _kj[_i]
                if (_i == 0 and _c5 in _pre5
                        or _i == 4 and _c5 in _suf5
                        or 0 < _i < 4 and _c5 in _mid5):
                    _reach.add(_i + 1)
            if 5 not in _reach:
                return False
    for _m in re.finditer(r"[ァ-ヶー]{2,}", s):
        _run = _m.group(0)
        if _run in _KATA_OK:
            continue
        _reach = {0}
        for _i in range(len(_run)):
            if _i in _reach:
                for _j in range(_i + 2, len(_run) + 1):
                    if _run[_i:_j] in _KATA_OK:
                        _reach.add(_j)
        if len(_run) in _reach:
            continue
        _after = s[_m.end():]
        _before = s[:_m.start()]
        if re.match(_sep + r"(?:その他" + _sep + r")?"
                    + _declword, _after) or \
                re.match(_sep + _daword + _orgend, _after) or \
                re.search(_daword + _sep + r"$", _before) \
                and re.fullmatch(_orgend, _after):
            return False
        if re.search(_declword + _sep + r"(?:その他" + _sep
                     + r")?$", _before) and (
                len(s) <= 25 or not _after
                or re.match(_orgend + r"|売上高|収益|利益|残高",
                            _after)
                or re.match(r"[一-龥]{2}", _after)
                and not re.match(_daword, _after)):
            return False
    # 既知通貨語・単字カタカナも宣言・動作名詞と同居すれば
    # 位置（終端・組織名詞・指標語・その他挟み）によらず
    # 止める（ドル報告事業・報告レート・ドル・その他・申告・
    # ド取得事業・申告ド事業等。換算レートは・米ドル建てで
    # のような助詞後続の散文複合語は通す）
    _unitk = r"(?:ドル|ユーロ|レート|ポンド|ウォン|バーツ|ルピー|フラン)"
    if re.search(_unitk + _sep + r"(?:その他" + _sep + r")?"
                 + _daword + _term, s) or \
            re.search(_unitk + _sep + r"(?:その他" + _sep + r")?"
                      + _daword
                      + r"[^一-龥ぁ-んァ-ヶーA-Za-z0-9]", s) or \
            re.search(_declword + _sep + r"(?:その他" + _sep
                      + r")?" + _unitk + _term, s) or \
            re.search(r"[ァ-ヶー]{2,}" + _sep + _declword
                      + _term, s) or \
            re.search(r"(?<![ァ-ヶー])[ァ-ヶー]" + _sep2
                      + _daword + _term, s) or \
            re.search(_daword + _sep2 + r"[ァ-ヶー](?:$|"
                      + _orgend
                      + r"|[^ァ-ヶー一-龥ぁ-んA-Za-z0-9])", s):
        return False
    _rest0 = re.sub(_allow, "", s)
    _counter = ("[" + _KANJI_UNIT
                + "頁秤桶黍盃櫃甕槽粟壷匣篭箪笥櫓束組締盛献品"
                "種類型式点画線切]")
    _counter_amt = (
        "[斤勺畝里間尺寸朱才毛糸忽尋丈町石両分厘反歩貫匁俵升"
        "合斗坪畳頁秤桶黍盃櫃甕槽粟壷匣篭箪笥櫓]")
    _counter2 = ("[斤勺畝里間尺寸朱才毛糸忽尋丈町石両分厘反歩貫"
                 "匁俵升合斗坪畳頁秤桶黍盃櫃甕槽粟壷匣篭箪笥櫓束]")
    _counter3 = "[組締盛献品種類型式点画線切]"
    _declstrong = (
        r"(?:申告|開示|公表|発表|登録|保管|査定|鑑定|見積|請求|"
        r"入金|出金|送金|標記|決済|受け取り|受取り|届出|提出|"
        r"交付|受領|精算|表示単位|値建て|建値|建て|換算|表示|"
        r"単位|表記|明記|記載|計上)")
    if re.search(_counter + _sep + _declstrong + _term,
                 _rest0) or \
            re.search(_declstrong + _sep + _counter + _term,
                      _rest0) or \
            re.search(_counter2 + _sep + _declword, _rest0) or \
            re.search(_declword + _sep + _counter2, _rest0) or \
            re.search(_counter3 + _sep + _declword + _term,
                      _rest0) or \
            re.search(_declword + _sep + _counter3 + _term,
                      _rest0) or \
            re.search(_counter_amt + _sep
                      + r"(?:残高|売上高|収益|利益)", _rest0) or \
            re.search(r"(?:残高|売上高|収益|利益)" + _sep
                      + _counter_amt, _rest0) or \
            re.search(
                r"(?:セグメント|事業部|営業部|事業|会社|部門|"
                r"地域|店舗|工場|支店|本社|本部|事務所|営業所)"
                r"間" + _sep + _declword, s):
        return False
    # 単独で立つ漢字一字（未登録の助数詞・物名を含む）は
    # 宣言・動作名詞と隣接すれば字面によらず止める
    # （盞取得事業・盞・取得・取得盞・一盞申告等。計上額・
    # 基準日・販売型のような接尾文法の字は通す）
    _suffix = "高額益損費金日年月期度末率比社部門業店所場株件名人口個倍台戸本枚頭羽匹回席室棟筆巻着足丁張面箱袋缶瓶階層封葉枝茎房軒粒滴剤服錠輪尾脚門折号番頁付書上権前後型等法先数値的性化"
    _m1 = re.search(
        r"(?:^|[^一-龥ぁ-んァ-ヶーA-Za-z0-9]"
        r"|[一二三四五六七八九十\d])([一-龥])" + _sep2
        + _daword + _term, _rest0)
    _m2 = re.search(_daword + _sep2 + r"([一-龥])" + _term,
                    _rest0)
    if (_m1 and _m1.group(1) not in
            "年月日有未無非既再新旧各本前後同他全総純的性化書") or \
            (_m2 and _m2.group(1) not in _suffix) or \
            re.search(r"(?:一|二|三|四|五|六|七|八|九|十|\d)"
                      r"[一-龥](?:売上高|収益|利益|残高)",
                      _rest0) and not re.search(
                r"(?:一|二|三|四|五|六|七|八|九|十|\d)"
                r"[年月日号期度末](?:売上高|収益|利益|残高)",
                _rest0) or \
            re.search(r"[（(](?:一|二|三|四|五|六|七|八|九|十|\d)"
                      r"[一-龥][）)]", _rest0) and not re.search(
                r"[（(](?:一|二|三|四|五|六|七|八|九|十|\d)"
                r"[年月日号期度末][）)]", _rest0):
        return False
    # 数詞＋助数詞は宣言・指標・終端・括弧・散文接尾の
    # いずれでも止める（一束申告・（一秤）・壹束・I束等）
    if re.search(
            r"(?:一|二|三|四|五|六|七|八|九|十|壱|弐|参|肆|伍|"
            r"陸|漆|捌|玖|壹|貳|參|柒|仟|拾|佰|阡|萬|\d|[IVX])"
            + _counter
            + r"(?:$|[）)]|" + _declword
            + r"|売上|収益|利益|残高|です|ます|であります)",
            _rest0):
        return False
    # 英字コードは前置・後置・散文接尾によらず、宣言・
    # 動作名詞と同居すれば止める（U-D報告・取得UK事業・
    # 申告US-D・US標記等。IFRS表示科目・FX取引は通す）。
    # 区切りコード単独でも和語と同居すれば止める
    _code = re.search(r"([A-Z]+(?:[-./／][A-Z]+)+)", s)
    if _code and len(re.sub(r"[^A-Za-z]", "",
                            _code.group(1))) >= 3 and \
            re.search(r"[一-龥ぁ-んァ-ヶー]", s) and (
            len(s) <= 25 or re.match(
                _sep + _daword + _term, s[_code.end():])
            or re.match(_sep + _orgend, s[_code.end():])):
        return False
    _codetok = (r"(?<![A-Za-z])(?:[A-Z]+(?:-[A-Z]+)+"
                r"|[A-Z]{2,3})(?![A-Za-z])")
    if re.search(_codetok + _sep + _declword, s) or \
            re.search(_codetok + _sep + _actword
                 + r"(?:$|" + _orgend
                 + r"|売上高|収益|利益|残高|[一-龥]{2}"
                 + r"|[ァ-ヶー]+間?" + _orgend + r")", s) or \
            re.search(_daword + _sep + _codetok + _term, s) or \
            re.search(r"[A-Za-z]+(?:[^A-Za-z一-龥ぁ-んァ-ヶー]+"
                      r"[A-Za-z]+)+" + _sep + _declword + _term,
                      s) or \
            re.search(r"(?<![A-Za-z])[A-Z]{2,3}(?![A-Za-z])"
                      + _sep + _declword + _term, s) or \
            re.search(_declword + _sep
                      + r"(?<![A-Za-z])[A-Z]{2,3}(?![A-Za-z])"
                      + _term, s) or \
            re.search(r"(?:[A-Z][一-龥ぁ-ん]){2,}[A-Z]"
                      + _sep + _declword, s):
        return False
    # ひらがな転写は助詞句・動詞句の許可形を除いた残りで
    # 宣言語と隣接すれば止め、宣言・指標語の後の短い
    # ひらがな末尾も止める（どどらんす標記・申告でな・
    # 売上高どどら等。測定する・国内たばこ等は通す）
    _hira0 = re.sub(
        r"やその他|その他|うち|など|よう|ることはできない|ることができない|ることもできない|ることができません|ることはできません|ることもできません|られます|求めて|使用される|使用する|それぞれ|ならびに|のれん|なお|また|ただし|すべて|ために|ため|あたり|となって|っており|ており|おりません|できません|いません|であり|しま|える|えて|いた|いて|てい|めて|じて|なる|った|えら|しい|おり|における|において|"
        r"おける|おいて|その|それ|これ|この|にお|には|"
        r"にも|では|とは|"
        r"に対するもの|に対する|"
        r"に関する|における|についての|について|として|"
        r"による|により|によって|をもって|を用いて|"
        r"をもとに|に係る|および|または|及び|又は|への|"
        r"での|との|から|まで|より|にて|に依る|に拠る|"
        r"に準じ|に則り|において|を通じて|にかかる|"
        r"ごとの|ごとに|に基づいた|に基づいて|に基づき|"
        r"に基づく|のための|のため|ことのない|"
        r"とみなされる|みなされる|みられる|されている|"
        r"される|られる|ている|てある|された|生じる|"
        r"生ずる|生じた|当たり|こと|はありません|"
        r"とおりです|とおり|であります|である|です|ます|"
        r"ください|しております|しています|している|"
        r"されない|された|され|れた|のに|ので|"
        r"ありません|できない|できる|替えられない|"
        r"替えられる|替えた|求められた|められた|等しい|"
        r"となる|用いる|済みの|済み|応じた|ない|ある|"
        r"する|した|して|けた|れる|もの|なし", "", s)
    if re.search(r"[ぁ-ん]{3,}" + _sep + _declword + _term,
                 _hira0) or \
            re.search(r"[ぁ-ん]{4,}" + _sep + _declword
                      + r"[一-龥]{2}", _hira0) or \
            (len(s) <= 25 and re.search(
                r"[ぁ-ん]{2,}" + _sep + _declword, _hira0)) or \
            re.search(_declword + _sep
                      + r"(?![をはがにのへともや])[ぁ-ん]"
                      r"(?![はがをにのへともやで])[ぁ-ん]"
                      r"(?=[一-龥])", _hira0) or \
            (len(s) <= 25 and re.search(
                _declword + _sep + r"[ぁ-ん]{2,}", _hira0)) or \
            re.search(r"(?:" + _declword
                      + r"|売上高|売上|収益|利益|残高)"
                      + _sep + r"[はがを]?(?![ぁ-ん]*"
                      r"(?:たばこ|おむつ)$)[ぁ-ん]{2,3}$",
                      _hira0):
        return False
    # 一般閉鎖: 未知単位語は宣言位置の言い換え（接尾・助詞句・
    # 括弧後置・単位前置の字面）によらず止める。未知カタカナ語
    # （許可語彙で分割できない語）に漢字・助詞・括弧・指標語が
    # 続く形、単独の漢字単位字に何かが続く形、数詞＋助数詞で
    # 後続が終端・指標語・宣言の形は、接尾や助詞の列挙に頼らず
    # 同じ類で読む。通常の組織名詞・事業名（部門による売上高・
    # 二輪車用クラッチ・カッパ・クリエイト等）は通す
    _org = (r"(?:事業部|営業部|部門|店舗|会社|事業|地域|本社|"
            r"支店|工場|事務所|営業所|本部)")
    if re.fullmatch(r"百分[比率](?:[（(][％%]?[）)])?", s):
        return True
    if re.fullmatch(_org + r"(?:による|での|における|基準|別|毎)"
                    + _JP_AMOUNT + r"(?:高|額)?", s):
        return True
    # 一般閉鎖は長さで省略しない（長い説明文・文脈文字列は
    # 下の助詞句・動詞句の許可形で通し、未知語に宣言・指標の
    # 位置が付く長いラベル形も同じ類で止める）
    if len(s) > 40:
        pass
    else:
        for _m in re.finditer(r"[ァ-ヶー]{2,}", s):
            _run = _m.group(0)
            if _run in _KATA_OK:
                continue
            _reach = {0}
            for _i in range(len(_run)):
                if _i in _reach:
                    for _j in range(_i + 2, len(_run) + 1):
                        if _run[_i:_j] in _KATA_OK:
                            _reach.add(_j)
            if len(_run) in _reach:
                continue
            _after = s[_m.end():]
            _before = s[:_m.start()]
            # 未知語が漢字・ひらがな・括弧・区切りを伴う位置に
            # 立てば、接尾・前置・区切りの字面によらず単位
            # 宣言の位置として止める（ドドランス・申告・
            # 申告ドドランス・（申告）ドドランス・
            # ドドランス受け取り等）。組織名詞で終わる通常形
            # （未知語＋事業・部門等）だけを通す
            if re.search(r"[一-龥ぁ-ん]", _before + _after) \
                    and not (re.fullmatch(
                    r"[一二三四五六七八九十][輪輌]車用", _before)
                    and not _after) \
                    and not (re.search(
                    r"(?:事業|部門|会社|グループ|本部|工場)$",
                    _after) and not re.search(_JP_AMOUNT, s)
                    and not re.search(_declword,
                                      _before + _after)) \
                    and not re.fullmatch(
                    r"[・、\s]その他(?:[・、\s](?:事業|部門|"
                    r"会社|グループ|本部|工場))?", _after):
                return False
        _num = (r"(?:恒河沙|阿僧祇|那由他|不可思議|無量大数|"
                r"一|二|三|四|五|六|七|八|九|零|〇|壱|弐|参|"
                r"肆|伍|陸|漆|捌|玖|拾|佰|阡|萬|廿|卅|丗|卌|"
                r"卄|兩|两|正|恒|皕|念|十|百|千|万|億|兆|京|垓|"
                r"穣|溝|澗|載|極|\d)")
        _counter = ("[" + _KANJI_UNIT + "艘駒翼錘桁枡桝圭抄掬棹号番]")
        # 単独で読むのは単位専用字に限る（連結・合計・石油等の
        # 通常複合語の構成字は単位宣言ではない）
        _unit_only = ("[斤勺畝里間尺寸朱才毛糸忽尋丈町石両分厘"
                      "反歩貫匁俵升合斗坪畳膳砲艦艇輌顆斛駄塊錠"
                      "剤滴軒封茎艘駒翼錘桁枡桝圭抄掬挺領把杯皿"
                      "梱帖釜樽函匙鉢壺籠椀掴握摘撮畦陌錙銖鎰鈞"
                      "仞咫跬双対包刻幅揃軸銭頃尾脚折棹階門輪葉"
                      "房層枝服粒号番頁]")
        # 通常複合語・組織名詞の許可形を除いた残りに単位
        # 専用字が残れば、前置・接尾・区切りの字面によらず
        # 止める（申告斤・斤・申告・壹斤・僧祇斤・一頁申告等。
        # 期間・部門・セグメント間・二輪車等は許可形で通す）
        _rest = re.sub(_allow, "", s)
        if re.search(_unit_only, _rest) \
                and not re.search(
                r"。|であります|しております|ください|とおり|"
                r"です|ます", s):
            return False
        _s_num = re.sub(r"第\d+号", "", s)
        if re.search(_num + r"{1,2}" + _counter
                     + r"(?:$|[（(）)]|" + _JP_AMOUNT + r")",
                     _s_num) and not re.search(
                _num + r"[輪輌][車駆]", s) or re.search(
                _num + r"{1,2}" + _unit_only
                     + r"(?:$|[（(）)・、：:/／\-\s]|"
                     + _JP_AMOUNT
                     + r"|[一-龥]{1,3}(?:$|売上高|収益|利益))",
                     _s_num) and not re.search(
                _num + r"[輪輌][車駆]", s) or re.search(
                r"(?:^|[（(【\s・、：:/／\-はがをのへにで])"
                r"(?!対[すし]|包[括含装]|分[類野離析割担布母子岐]|合[計併算意同弁])"
                + _unit_only
                + r"(?:[一-龥ぁ-んァ-ヶー（(）)]|を|に|へ|で|"
                r"から|の|$)",
                s) and not (re.match(_org, s) and re.search(
                r"。|であります|しております|ください|とおり|"
                r"です|ます", s)) and not re.match(
                r"(?:合計|合併|合算|合意|合同|合弁|石油|石炭|"
                r"石材|間接|間隔|里程|尺度|寸法|両社|両立|両替|"
                r"分野|分割|分析|反応|反対|歩留|歩行|貫通|"
                r"町内|毛糸|毛皮|糸口|丈[夫婦]|尋常|忽[然ち]|"
                r"対[外内象照応比面話等]|包[括含装]|双[方眼]|"
                r"刻[印限]|幅[広]|軸[受]|銭[湯]|尾[行]|脚[注]|"
                r"折[半込]|対[すし])",
                s):
            return False
        if re.match(r"(?:単位|貨幣|対価|通貨|金額|建値|建玉|"
                    r"券面|額面|相場|表示|換算|相当|基準|準拠|"
                    r"方式|表記|明記|記載|計上|算定|評価|標記|"
                    r"明示|掲記|測定|計測|算出|決済|受払)"
                    r"[はがを、：・/\\\- =]?"
                    r"(?:[ァ-ヶー]{2,}|" + _unit_only + r")", s) \
                and len(s) <= 16:
            return False
        # ひらがな転写の未知語は、助詞句等の許可形を除いた
        # 残りに2字以上残り漢字・カタカナ・括弧・区切りと
        # 同居すれば位置によらず止める（どどらんす・申告・
        # 申告どどらんす・単位はどどらんす・でな標記等）
        _hira = re.sub(r"やその他|その他|うち|など", "", s)
        _hira = re.sub(r"取扱いの", "取扱", _hira)
        _hira = re.sub(
            r"^(?:それ|これ|への|での|との|から|まで|より|"
            r"にて|として|おいて|おける|を通じて|通じて|"
            r"並びに|および)", "", _hira)
        _hira = re.sub(
            r"(?<=[一-龥ァ-ヶー）)])(?:に対するもの|に対する|"
            r"に関する|における|についての|について|として|"
            r"による|により|によって|をもって|を用いて|"
            r"をもとに|に係る|および|または|"
            r"及び|又は|への|での|との|から|まで|より|"
            r"にて|に依る|に拠る|に準じ|に則り|において|"
            r"を通じて|にかかる|ごとの|ごとに|"
            r"に基づいた|に基づき|に基づく|のための|のため)",
            "", _hira)
        # 動詞句（振替えられる・測定される・帰属する等）は
        # 通常ラベルの文法であり未知語ではない
        _hira = re.sub(
            r"ことのない|とみなされる|みなされる|みられる|"
            r"されている|される|られる|ている|"
            r"てある|された|生じる|生ずる|生じた|当たり|こと|"
            r"はありません|ありません|できない|できる|"
            r"替えられない|替えられる|替えた|求められた|"
            r"められた|等しい|となる|用いる|済みの|済み|"
            r"応じた|ない|ある|する|した|けた|れる|もの",
            "", _hira)
        _hira = re.sub(r"[（(]注\d*[）)]", "", _hira)
        if any(len(_r) >= 4 or not _hira.endswith(_r)
               for _r in re.findall(r"[ぁ-ん][ぁ-んー]*[ぁ-ん]", _hira)
               if re.search(r"[ぁ-ん]", _r)) \
                and re.search(
                r"[一-龥ァ-ヶー（(）)・、/／\-:：\s]", _hira) \
                and not re.search(
                r"です|ます|である|しております|とおり|ください", s):
            return False
        # 区切りで分断された英字コード＋和語（US-D・標記・
        # U-S-D標記・US.D標記・US/D標記・U S-D標記等）は
        # 区切りの字面によらず止める
        _code = re.match(
            r"([A-Za-z]+(?:[^A-Za-z一-龥ぁ-んァ-ヶー]+"
            r"[A-Za-z]+)+)[^A-Za-z]*[一-龥ァ-ヶー]", s)
        if _code and len(re.sub(r"[^A-Za-z]", "",
                                _code.group(1))) >= 3:
            return False
        if re.match(r"[ァ-ヶ][一-龥]{1,3}(?:$|売上高|収益|"
                    r"利益)", s):
            return False
    # 指標語と同居する未知のカタカナ語・漢字単位字は、英字の
    # 未知語と同じく位置によらず止める（マンカス売上高・
    # 売上高マンカス・マンカス事業売上高・合計マンカス・
    # 斤売上高・売上高斤等）。通常事業名のカタカナ語
    # （セグメント売上高・エネルギー事業等）は許可語彙と
    # その接着分割で通す
    _toks_en = [t.lower() for t in re.findall(r"[A-Za-z]+", s)]
    if re.search(_JP_AMOUNT, s) or re.search(_JP_COUNT, s) \
            or any(_sing_en(t) & _ALL_WORD_EN
                   or _glued_trigger(t) for t in _toks_en):
        _residue = re.sub(_JP_AMOUNT, "", s)
        _residue = re.sub(_JP_COUNT, "", _residue)
        _residue = re.sub(
            r"(?:セグメント|事業|会社|部門|地域)間|"
            r"に対する|に関する|における|について|として|"
            r"による|対外部|対内|対外|百万円|千円|億円|"
            r"表示単位|値建て|建値|表示|単位|換算|相当|建て|"
            r"基準|準拠|方式|表記|明記|記載|計上|算定|評価|"
            r"金額|貨幣|通貨|ベース|"
            r"事業|部門|期間|区分|分野|地域|国内|海外|日本|"
            r"連結|個別|全社|その他|調整|消去|外部|顧客|内部|"
            r"製品|商品|役務|製造|輸入|輸出|加工|"
            r"高|額|益|損|費|計|金|円", "", _residue)
        _residue = re.sub(r"[A-Za-z0-9ぁ-ん・、,，;；:：\-"
                          r"/／|｜_→+＋*＊×&＃#@＠()（）\[\]【】"
                          r"〔〕〈〉《》「」『』<>^~`%％¥$€£△▲\s]",
                          "", _residue)
        for _run in re.findall(r"[ァ-ヶー]{2,}", s):
            if _run in _KATA_OK:
                continue
            _reach = {0}
            for _i in range(len(_run)):
                if _i in _reach:
                    for _j in range(_i + 2, len(_run) + 1):
                        if _run[_i:_j] in _KATA_OK:
                            _reach.add(_j)
            if len(_run) in _reach:
                continue
            # 散文中の通常語は止めず、指標・修飾を除いた残余が
            # その語だけになるラベル形（マンカス売上高・
            # 売上高マンカス・マンカス事業売上高等）を止める
            if re.search(re.escape(_run)
                         + r"(?:事業|部門|日本|国内|海外|製造|"
                         r"輸入|輸出|加工|の)?" + _JP_AMOUNT, s) \
                    or re.search(_JP_AMOUNT + r"(?:高|額)?"
                                 + re.escape(_run), s):
                return False
            _rest = _residue
            for _ok in re.findall(r"[ァ-ヶー]{2,}", s):
                if _ok in _KATA_OK:
                    _rest = _rest.replace(_ok, "")
            if _rest == _run:
                return False
        _kanji = re.sub(r"[^一-龥]", "", _residue)
        if len(_kanji) == 1 and _kanji in _KANJI_UNIT \
                and _residue == _kanji:
            return False
    if len(s) > 40 or "。" in (text or "") or re.search(
            r"とおり|です|ます|である|しております", s):
        # 日本語の散文（会社名＋指標語を含む文）はラベルでは
        # ない。短いラベル形への句点・です・であるの後置や、
        # ひらがな句の無い長い漢字・カタカナ列は散文・文脈
        # 文字列として素通しさせず通常判定へ回す
        if _prose and re.search(r"[ぁ-ん]{3,}", s):
            return True
        if len(s) > 40:
            # 列挙・括弧・ひらがな句のある長い文脈文字列は
            # 通し、漢字・カタカナ列だけの長いラベル形は止める
            if len(re.findall(r"[ぁ-ん]", s)) >= 3 or re.search(
                    r"[ 、，（）()]", s):
                return _english_ok(s)
            return False
        if "。" not in (text or "") or len(s) > 25:
            return _english_ok(s)
    if re.fullmatch(r"(?:平成|令和|昭和)?\d+年(?:\d+月(?:\d+日)?)?"
                    r"(?:期|度|末|現在)?|\d{4}/\d{1,2}/\d{1,2}", s):
        return True
    # 次元そのものを名乗る形（株・株表示・世帯額・ha等）は
    # 金額ラベルとして通さない
    if re.fullmatch(r"(?:株|世帯|件|トン|㎡|㎥|ha|m2|m3)"
                    r"(?:表示|額|単位)?", s):
        return False
    if re.search(r"\d[A-Za-z]|[A-Za-z]\d[A-Za-z]", s) and not \
            re.search(r"(?:IFRS|IAS|IFRIC)第\d+号|\d+株当たり", s):
        return False
    # 数字＋単位核で終わるラベル（から欄補い1百万円・A1百万円等）
    if re.search(r"\d(?:百万円|千円|億円|十億円|円)$", s) and not \
            re.match(r"(?:金額|単位)[:：]", s):
        return False
    if "様" in re.sub(r"仕様|様子|多様|模様|様々|様式|様相", "", s):
        return False
    if re.search(r"[感的][A-Z](?:\(|$)", s):
        return False
    # 単位核と和語の間に英字を挟む形（だいたいX百万円・
    # 百万円X目安等）は区切り挿入として止める
    if re.search(r"(?:百万円|千円|億円|十億円)[A-Za-z]", s) or \
            re.search(r"[一-龥ぁ-んァ-ヶー][A-Z]"
                      r"(?:百万円|千円|億円|十億円|円)$", s):
        return False
    # 括弧は通常の丸括弧だけを通す（不一致・二重・他種は止める）
    if re.search(r"[<>{}\[\]【】〔〕〈〉《》「」『』^~`@#*+=|\\]",
                 s) and re.search(r"\d|[A-Za-z]|百万円|千円|億円|円",
                                  s):
        return False
    if s.count("(") != s.count(")") or "((" in s or "))" in s:
        return False
    brackets = re.findall(r"\(([^()]*)\)", s)
    if len(brackets) > 1 and any(
            not re.fullmatch(r"注\d*|※\d*|連結|個別|その他|"
                             r".*年.*月.*日.*|自.*至.*", c)
            and _bracket_unit_value(c) is None for c in brackets):
        return False
    for content in brackets:
        # 括弧内の単一英字語は単位宣言の位置にあるため、
        # 通常名許可語彙・指標語・通常略語以外は止める
        # （事業A（Rod）・事業A（Bushel）等。Japan・Other・
        # Total等の通常名は許可語彙で通す）
        if re.search(r"[A-Za-z]", content) and \
                _bracket_unit_value(content) is None and \
                content.strip() not in _NORMAL_EN and not \
                (re.fullmatch(r"[A-Za-z]+", content.strip())
                 and (_sing_en(content.strip().lower())
                      & (_NORMAL_WORD_EN | _METRIC_WORD_EN
                         | _AMOUNT_WORD_EN)
                      or re.fullmatch(
                          r"(?i)" + _METRIC_EN,
                          content.strip()))):
            return False
    name = re.sub(r"\([^()]*\)", "", s)
    if name and not _normal_name(name.rstrip("：:")):
        # 宣言形（単位：百万円等）の名前部分は宣言語として通す
        if not re.fullmatch(r"(?:単位|金額単位|表示単位|金額|通貨)"
                            r"[:：]?", name):
            return False
    return _english_ok(s)


_LABEL_UNITS_CACHE = {}


def _label_units(texts):
    # 同じラベルの単位判定は実書類で繰り返し現れるため保持する
    if len(texts) == 1:
        cached = _LABEL_UNITS_CACHE.get(texts[0])
        if cached is not None:
            return set(cached)
        result = _label_units_uncached(texts)
        if len(_LABEL_UNITS_CACHE) > 200000:
            _LABEL_UNITS_CACHE.clear()
        _LABEL_UNITS_CACHE[texts[0]] = frozenset(result)
        return result
    return _label_units_uncached(texts)


def _label_units_uncached(texts):
    """ラベル群に明示された単位の集合（係数または別次元文字列）。"""
    units = set()
    for text in texts:
        # 通常名許可語彙だけからなる英字ラベル（Brazil・
        # Egypt・Denmark・Canada・Hong Kong・Middle East・
        # North America等）は、偶然の単位分割（den+mark・
        # can+ada・brazilの接着分割、末尾の単一英字次元核）
        # で止めず通常ラベルとして通す
        _toks = re.findall(r"[A-Za-z]+", text or "")
        if _toks and re.fullmatch(
                r"[A-Za-z][A-Za-z &/\-']*", (text or "").strip()) \
                and all(re.fullmatch(r"[A-Z][a-z]+|[a-z]+", t)
                        or t in _NORMAL_EN for t in _toks) \
                and all(t.lower() in _NORMAL_WORD_EN
                        or t.lower().removesuffix("s")
                        in _NORMAL_WORD_EN
                        or t.lower() in ("in", "of", "and", "the")
                        or _sing_en(t.lower())
                        & (_METRIC_WORD_EN | _AMOUNT_WORD_EN)
                        or t in _NORMAL_EN for t in _toks):
            continue
        # 英字単位句は位置によらず切り出して単位として照合し、
        # 残りのラベルは通常の判定へ回す（句と括弧単位が競合
        # すれば単位集合に両方が入り不一致で止まる）
        phrase = _english_unit_phrase(text)
        if phrase is not None:
            value, rest = phrase
            units.add(value)
            units |= _label_units_uncached([rest])
            continue
        t = _norm_unit_text(text).rstrip("。")
        # 通常宣言形・通常ラベル形の許可形だけをそのまま通し、
        # 許可形外のラベルは修飾・次元核の言い換えによらず止める
        white = _whitelist_label_units(t, text)
        if white is not None:
            units |= white
            continue
        if not _normal_label(text):
            units.add(f"unknown:{t}")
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
            if content.strip().lower() in _NORMAL_WORD_EN:
                continue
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
                        bare2) and not re.search(
                        _JP_AMOUNT + r"(?:高|額|金)?日本$",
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
                # 日本収入・日本支出のように次元字（本等）の
                # 後に指標語が続く通常名は単位核+修飾ではない
                if re.fullmatch(_JP_AMOUNT + r"(?:高|額|金)?",
                                tail):
                    continue
                if src.startswith("日本") and re.fullmatch(
                        _JP_AMOUNT + r"(?:高|額|金)?", src[2:]):
                    continue
                # 部門による売上高・店舗での売上高・部門基準
                # 売上高のように組織名詞＋助詞／基準＋指標語は
                # 範囲の表示であり単位宣言ではない
                if pos == 0 and re.match(
                        r"(?:事業部|営業部|部門|店舗|会社|事業|"
                        r"地域|本社|支店|工場|事務所|営業所|本部)"
                        r"(?:による|での|における|基準|別|毎)",
                        src):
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
    # 円係数が複数競合するラベルは一方を選ばず止める
    if len({u for u in units if isinstance(u, int)}) > 1:
        units.add("unknown:unit-conflict")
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
