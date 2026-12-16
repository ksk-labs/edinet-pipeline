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
  条件・未来・推量・見かけ・近似の述語、読点前の過去・未来・
  仮定・近似標識、他者を主語とする文、複数事業・区分記載・
  多角化の肯定がある文では立てない。ラベル単位は万進の倍率
  接頭辞全般・SI接頭辞・英語の単位表現・接頭辞つき外貨名・
  換算・相当接尾・括弧類全般・括弧内の区切り修飾の一般形で
  判定し、割合・件数・物量等の非貨幣次元の単位が金額列・
  セグメント列のラベルに付く場合も不一致として止める（列自体
  がその次元を宣言するラベルは除く）。注記一般表の列ラベルは、
  単位が円換算係数として保持される場合だけ落とし、外貨等の
  保持されない単位の見出しはラベルとして残す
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

# 番号付き節見出し: 注23 / 6． / 24 / 23： / ※20 / (19) / （注24） /
# ローマ数字 / 全角英字1文字 / 丸数字。文の途中の列挙
# （「2．〜含まれております。」）を見出しと誤認しないよう、短く、
# 句点で終わらないものだけを受ける。
_HEADING_RE = re.compile(
    r"^(?:[（(]\s*注\s*(\d+)\s*[）)]|注\s*(\d+)|※\s*(\d+)"
    r"|[（(]\s*(\d+)\s*[）)]|(\d+)\s*[．.、:：]?"
    r"|([Ⅰ-Ⅻ]+)|([IVX]{1,5})|([A-Z])|([①-⑳]))\s*(?=\S)")
# 開き・閉じの括弧類全般（単位宣言・ラベル単位で共通に使う）
_BRACKET_OPEN = (r"[（(［\[「『〈《〔｛{\u3010\u3016\u3018\u301a\u301d"
                 r"\ufe59\ufe5b\ufe5d\uff62＜«‹]")
_BRACKET_CLOSE = (r"[）)］\]」』〉》〕｝}\u3011\u3017\u3019\u301b\u301e"
                  r"\u301f\ufe5a\ufe5c\ufe5e\uff63＞»›]")
_SINGLE_RE = re.compile(
    r"単一[のな]?(?:事業|報告)?セグメント|セグメント[はが]単一|"
    r"[1１一]つの(?:事業|報告)?セグメント|単一の事業(?!年度|期間)(?:のみ|だけ|であります|である|として)|"
    r"(?:報告)?セグメントは[1１一]つ(?=[でとにの、。]|だけ|のみ|$)|"
    r"複数の(?:事業)?セグメントを有しておりません|"
    r"複数の(?:事業)?セグメントを有していない|"
    r"(?:報告)?セグメントは[「『][^」』]+[」』]のみ|"
    r"(?:報告)?セグメントは[^、。]{0,20}のみとなるため|"
    r"(?:報告)?セグメントが[1１一]つであるため|"
    r"(?:報告)?セグメントは[^、。]{0,24}単一|"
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
    # 複数への区分・区分しての記載・多角化の肯定も現在の複数
    # であることの肯定である（複数のセグメントに区分しており
    # ます・区分して記載しております・事業が多角化しており
    # ます等。否定形は述語の形で除く）
    r"|複数の(?:事業|報告)?(?:セグメント|事業)(?:に|へ)"
    r"(?:区分|分類|分け)"
    r"|区分して(?:記載|表示|開示)"
    r"(?:しております|しています|している|いたしております)"
    r"|多角(?:化|経営)"
    r"(?:しております|しています|している|を進めて|であります|である)"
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
# 読点で切れた述語: 前の節が助詞等で終わり述語が未完なら次の節
# まで見る（「とは、いえません」）。肯定述語で閉じた節の後続節の
# 否定（「であるため、記載をしておりません」）は見ない
_SINGLE_OPEN_CLAUSE_RE = re.compile(
    r"(?:とは|には|では|だけでは|のみでは|として|から|より|"
    r"に|へ|を|が|は|も|で|と|だけ|のみ)$")
_SINGLE_AFFIRMATIVE_PREDICATE_RE = re.compile(
    r"であります|である|であり|です|となります|となっており|"
    r"に違い|該当します|当たります")
# 言及直後の述語が現在の肯定でない一般形。言い回しの列挙でなく
# 文法形式で見る: (1) 対比の「とは」（とは別・とは程遠い・とは
# 違います等。「とはいえ」の譲歩は単一を前提とするため除く）、
# (2) 状態の過去形（であった・でありました・でした・だった・
# なっていた等。「単一となった／なりました」は現在の状態への
# 変化であり肯定として立てるため除く）、(3) 仮定・条件形。
# 仮定・条件は動詞句の形によらず、最初の節が条件の形式
# （〜場合／〜とき／〜限り、条件の活用形〜ば、仮定・想定・
# 前提の名詞）で閉じる一般形で見る（である場合には・とみなし
# た場合に限り・であるものとして扱う場合には・とみなせば・
# として扱えば等。一般論の記載方針であって当社の現在の状態の
# 肯定ではない）。肯定形（現在形の単一言及）は従来どおり立てる
_SINGLE_NON_AFFIRMATIVE_RE = re.compile(
    r"^とは(?![い言]え)"
    r"|^(?:に|と)(?:比べて|比べ|比較して|比較し|対して|対し)"
    # 近似の述語（単一に近い事業構成等）は単一そのものの肯定
    # ではない
    r"|^に(?:近い|近似|類似)"
    # 他者への連体修飾と比較（単一である企業と比較して等）は
    # 当社の言及ではない
    r"|^である[^、。]{0,16}?(?:と|に)(?:比較|比べ|対し)"
    r"|^である(?:企業|会社|事業者|他社|同業|競合)"
    r"(?:は|が|の|と|に|、)"
    # 前提とした参考・仮定の提示は現在の状態の肯定ではない
    r"|^を前提と(?:した|する|して)(?:場合|とき|参考|仮定|想定)"
    r"|^(?:である|であります|です|だ)?(?:と|ものと)?"
    r"(?:仮定|想定)(?:すれば|すると|した場合|して|のもと)"
    r"|^(?:である|であります|です|だ)?(?:との)?前提"
    r"(?:では|で|のもと|とすれば|とすると)"
    r"|^(?:であった|でありました|でありましたが|でした|だった|"
    r"となっていた|となっておりました|なっていた|"
    r"としておりました|としておりましたが)"
    r"|^(?:である|であります|です|だ|となる|なっている|の)?"
    r"(?:場合|とき|時|際|なら|限り)(?:には|は|も|ば|の|に|、|$)"
    r"|^(?:であれば|ならば|とすれば|とすると|となれば|なれば)"
    # 動詞句を挟む条件形: 言及の直後から最初の読点までの節が
    # 条件の形式で閉じる（とみなした場合に限り・であるものと
    # して扱う場合には・として運営する場合・前提とした場合の
    # 参考情報・とみなせば等）
    r"|^[^、]{0,24}?(?:場合|とき|時|際)"
    r"(?:には|は|も|に限り|限り|の|に|、|$)"
    r"|^[^、]{0,24}?(?:に限り|限り)(?:、|$)"
    r"|^[^、]{0,24}?(?:仮定|想定|前提)"
    r"(?:すれば|すると|した場合|して|のもと|では|で|、|$)"
    r"|^[^、]{0,24}?(?:みなせば|見なせば|扱えば|考えれば|"
    r"すれば|ならば|なれば|となれば)(?:、|$)")
# 言及直後の述語が過去形である一般形。言及と述語の間に動詞句が
# 入る形（で運営しておりました・として事業を営んでおりました・
# として運営してまいりました等）も、最初の節の述語が過去形で
# 閉じていれば現在の肯定ではない。現在の状態への変化
# （となった・となりました等）と現在形の肯定述語が同じ節に
# ある場合は除く（であるため記載を省略しました等）
_SINGLE_PAST_PREDICATE_RE = re.compile(
    r"(?:ました|だった|でした|であった|ていた|てきた|てきました)"
    r"(?:が|けれども|ものの|ため|ので|時期|期間|頃|ころ)?$")
_SINGLE_PAST_TEMPORAL_RE = re.compile(
    r"(?:ました|だった|でした|であった|ていた|てきた|てきました)"
    r"(?:時期|期間|頃|ころ|ことも|事も)")
_SINGLE_PRESENT_PREDICATE_RE = re.compile(
    r"であります|である|です|おります|います|となった|"
    r"となりました|なりました|なった|に違い")
# 言及より前にある仮定の標識・現在でない期間の主語・副詞句。
# 読点で切れた節の前にある標識（前期は、／従来、／仮に、等）も
# 文全体で見る。期間表現は列挙でなく構造で見る: 相対期間の名詞
# （前・昨・来・次・翌等の相対標識＋期・年度・年等の期間名詞。
# 前々期・昨期・来期・次期等）、経過時間（数年前・3年前等）、
# 起点・過去の副詞（創業当初・当初・以前・従来・かつて等）、
# 未来の副詞（将来的に・今後等）。いずれも主題・副詞句の位置
# （は・には・においては・から・以降・読点等が続く形）にある
# 場合だけを現在の肯定でない標識とする。現在の標識（当期・
# 現在等）がその標識より後にある場合は現在の言及として見る
# （前期と比較し当期も単一、等）
_SINGLE_HYPOTHETICAL_PREFIX_RE = re.compile(r"仮に|もし")
_SINGLE_CURRENT_PREFIX_RE = re.compile(
    r"当期|当年度|当連結会計年度|当事業年度|当会計期間|現在|"
    r"本年度|今年度|今期")
# 過去の期間表現は主題の位置（は・においては等）にある場合
# だけを見る（創業当初から単一、のような現在まで続く形は除く）。
# 未来の期間表現は開始点の位置（から・以降・より等）も見る
# （来期から単一となります・次期以降単一になる予定等）
_SINGLE_NONCURRENT_PREFIX_RE = re.compile(
    r"(?:(?:前々|前|昨|一昨)(?:連結)?"
    r"(?:会計年度|事業年度|会計期間|年度|四半期|中間期|期|年|月)"
    r"|(?:数|\d+|[一二三四五六七八九十]+)(?:年|か月|ヶ月|月|期)前"
    r"|(?:創業|設立)(?:当初|時|直後)|当初|初期|以前|従来|"
    r"従前|旧来|過去|かつて|昔)"
    r"(?:は|においては|には|では|も|、|"
    r"において、|の時点では|時点では)"
    r"|(?:(?:来|次|翌)(?:連結)?"
    r"(?:会計年度|事業年度|会計期間|年度|四半期|中間期|期|年|月)"
    r"|将来的|将来|今後|これから)"
    r"(?:は|においては|には|では|も|、|から|以降|より|"
    r"において、|の時点では|時点では|にわたり|に)")
# 言及の主語が当社でない一般形。他者を示す標識（他・別の・他の
# ＋主体名詞）が主題・主語の位置にある形で見る（他社は・同業
# 他社は・競合他社が等）。その後に当社の主語が現れる対比
# （他社と異なり当社は単一、等）は当社の言及として見る
_SINGLE_OTHER_SUBJECT_RE = re.compile(
    r"(?:^|、)(?:他|別の|他の|同業他|競合他)"
    r"[一-龥ァ-ヶー]{0,8}?(?:は|が)")
_SINGLE_SELF_SUBJECT_RE = re.compile(
    r"当[一-龥ァ-ヶー]{0,12}?(?:は|が)")
# 言及直後の最初の節にある未来・推量・見かけの述語の一般形。
# 予定・見込み・見通し・計画・方針の名詞で閉じる述語（になる
# 予定であります・となる見込みであります等）、推量・見かけの
# 形式（であるかのように見えます・であるでしょう・であるかも
# しれません等）は現在の状態の肯定ではない
_SINGLE_FUTURE_HEDGE_RE = re.compile(
    r"(?:予定|見込み|見通し|計画|方針)"
    r"(?:であります|である|です|となって|として|であり|、|$)"
    r"|かのように|ように見え|ように思え|でしょう|"
    r"かもしれない|かも知れない|と見られ|と思われ|"
    r"と推測|と推定|であるはず|のはず")


def _single_segment_mentioned(text):
    """単一セグメントの肯定の言及か。否定文では立てない。"""
    for sentence in re.split(r"。", text or ""):
        if _SINGLE_MULTIPLE_RE.search(sentence):
            continue
        for match in _SINGLE_RE.finditer(sentence):
            if match.start() and sentence[match.start() - 1] == "非":
                continue
            prefix = sentence[:match.start()]
            if _SINGLE_HYPOTHETICAL_PREFIX_RE.search(prefix):
                continue
            # 近似の副詞が言及の直前にある形（ほぼ単一・おおむね
            # 単一等）は単一そのものの肯定ではない
            if re.search(r"(?:ほぼ|おおむね|概ね|大方|ほとんど)$",
                         prefix.rstrip()):
                continue
            # 現在でない期間の主題・副詞句が言及より前にあり、
            # その後に現在の標識が無い場合は現在の肯定ではない
            noncurrent = list(
                _SINGLE_NONCURRENT_PREFIX_RE.finditer(prefix))
            if noncurrent:
                current = list(
                    _SINGLE_CURRENT_PREFIX_RE.finditer(prefix))
                if not current or \
                        noncurrent[-1].start() > current[-1].start():
                    continue
            # 主語が他者であり、その後に当社の主語が無い場合は
            # 当社の単一の言及ではない
            other = _SINGLE_OTHER_SUBJECT_RE.search(prefix)
            if other and not _SINGLE_SELF_SUBJECT_RE.search(
                    prefix[other.end():]):
                continue
            if _SINGLE_NON_AFFIRMATIVE_RE.search(
                    sentence[match.end():]):
                continue
            first_clause = sentence[match.end():].split("、", 1)[0]
            if _SINGLE_FUTURE_HEDGE_RE.search(first_clause):
                continue
            if (_SINGLE_PAST_PREDICATE_RE.search(first_clause)
                    or _SINGLE_PAST_TEMPORAL_RE.search(first_clause)) \
                    and \
                    not _SINGLE_PRESENT_PREDICATE_RE.search(
                        first_clause):
                continue
            clauses = sentence[match.end():].split("、")
            tail = clauses[0]
            i = 0
            while i + 1 < len(clauses) and \
                    _SINGLE_OPEN_CLAUSE_RE.search(clauses[i]) and \
                    not _SINGLE_AFFIRMATIVE_PREDICATE_RE.search(
                        clauses[i]):
                i += 1
                tail += "、" + clauses[i]
            tail = _SINGLE_AFFIRMATIVE_IDIOM_RE.sub("", tail)
            if not _SINGLE_NEGATION_RE.search(tail):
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
    t = tb.norm(raw or "")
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
    # 主値＋括弧注記（40,000 (40,000)・100.00 (100.00)・
    # 40.20％ (間接所有)）は主値だけを数値として読む
    m = re.fullmatch(r"(.+?)\s*[（(\[][^）)\]]*[）)\]]", t)
    if m and not t.startswith(("（", "(")):
        inner = _cell_value(m.group(1))
        if inner[0] in ("amount", "amount_unit", "percent",
                        "decimal", "count"):
            return inner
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
        if prefix and prefix.group(1) and \
                not re.search(r"約|およそ|概ね", prefix.group(1)):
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


def _table_unit(header, rows, inherited):
    """表の金額単位（円換算係数）。特定できなければ None。"""
    for r in header + rows[:2]:
        for c in r:
            u = unit_declaration(c)
            if u:
                return u
            m = re.search(r"(?:金額)?単位\s*[:：]?\s*([^\s）)]+)|"
                          r"金額\s*[:：]\s*([^\s）)]+)", c)
            if m:
                u = m.group(1) or m.group(2)
                if u in tb.UNITS:
                    return tb.UNITS[u]
    units = set()
    for r in header:
        for c in r:
            u = tb._amount_header_unit(c)
            if u in tb.UNITS:
                units.add(tb.UNITS[u])
            m = re.search(r"[（(](百万円|千円|億円|十億円|円)[）)]|"
                          r"金額\s*[:：]\s*(百万円|千円|億円|十億円|円)",
                          c)
            if m:
                units.add(tb.UNITS[m.group(1) or m.group(2)])
            # 見出しラベルの円単位全般（千万円・k円・in yen等）も
            # 表単位の候補にする。複数単位が混ざる場合は特定しない
            units |= {u for u in _label_units([c])
                      if isinstance(u, int)}
    if len(units) == 1:
        return units.pop()
    return _inherited_yen(inherited)


def _table_unit_any(header, rows, inherited):
    for r in header + rows[:2]:
        for c in r:
            u = unit_declaration_any(c)
            if u:
                return u
            m = re.search(r"単位\s*[:：]?\s*([^\s）)]+)", c)
            if m:
                u = unit_declaration_any("（単位：" + m.group(1) + "）")
                if u:
                    return u
    yen = _table_unit(header, rows, inherited)
    if yen:
        return ("yen", yen)
    return inherited if isinstance(inherited, tuple) else None


# 列・行ラベルに明示された貨幣単位。単位表現の構造（倍率接頭辞＋
# 通貨名・通貨コード＋任意の分母）が単位宣言の位置にある形を
# 一般形で見る: 括弧類で囲む形（事業A（円）・事業A「円」・
# 事業A〖円〗・事業A（円貨）・事業A（日本円）・事業A（円／台）・
# 事業A（百万JPY）・事業A（千ドル）・事業A（千USD）等）、
# コロンの後の形（事業A:円・金額：百万円）、区切り文字の後の
# 末尾形（事業A／円・事業A,円・事業A 百万円）、「円建て」
# 「ドル建て」「円で表示」で終わる形。倍率は万進の複合全般
# （千万円・百円・十円・千億円等）・数字倍率（100万円等）・
# SI接頭辞（k円・M円等）・英語表現（in yen・JPY million等）を
# 同じ文法で受ける。円の同義形（円・円貨・日本円・JPY・円記号）
# は倍率によらず同じ係数にし（百万JPY＝M円＝百万円）、
# 外貨（通貨名・3文字通貨
# コード・通貨記号）は円換算を推測せず別単位として返す。外貨名は
# 地域・国名の接頭辞つきの一般形（接頭辞＋通貨名の基部）で見る
# （英ポンド・スイスフラン・香港ドル・ニュージーランドドル・
# 台湾ドル・千英ポンド等。接頭辞の列挙はしない）。分母は
# 任意の名詞・記号（株・台・店舗・m2等）を受け、分母つき単位は
# 1単位当たり等の別次元であり金額総額の表単位とは一致しない。
# 単位名の後に「単位」「建て」「で表示」等の宣言語や、換算・
# 相当の接尾（円換算・ドル換算・円相当額・千円相当・百万円相当
# 等）が付く形も同じ単位として判定する（換算・相当は単位その
# ものを変えないため、百万円相当は百万円と一致し、千円相当は
# 百万円と一致しない）。括弧内の区切り修飾（円・税込等）も
# 単位部分で判定する。割合・ポイント・物量等の非貨幣次元の
# 単位（％・ポイント・千台・トン等）がセグメント表の金額列・
# セグメント列に付く場合も不一致として止める（構成比（％）等、
# 列自体がその次元を宣言するラベルは除く）。括弧は開き・閉じの
# 括弧類全般を受ける。
# 「円安」「円形」のように単位名が語の一部である形は宣言
# ではないため、単位表現の直後は宣言語・括弧・区切り・文末で
# なければならない。セグメント表は単一単位で読むため、ラベル
# 単位が混在するか表単位と違う場合は unit_mismatch で止める
# （円・外貨・分母つきの列を百万円換算する等の取り違えを防ぐ）
_UNIT_DENOMINATOR = (
    r"(?:[／/][^）)］\]」』〉》〕｝}\u3011\u3017\u3019\u301b\u301e\u301f＞»›"
    r"\s、,，;；。:：]+)?")
# 倍率接頭辞の一般形。万進の複合（千万円・百円・十円・千億円等）と
# 数字倍率（100万円・10億円等）を同じ文法で受ける
_SCALE_PREFIX = r"(?:[十百千](?:億|万)|億|万|[十百千]|\d+(?:億|万|千)?)?"
# SI接頭辞（k円＝千円、M円＝百万円等）。小文字mはミリ／百万の
# どちらか決められないため、単位として判定したうえで不一致にする
_SI_PREFIX = r"[kKmMGT]"
_ENGLISH_SCALE = r"(?:thousands?|millions?|billions?|trillions?)"
_ENGLISH_CURRENCY = (
    r"(?:yen|jpy|dollars?|usd|euros?|eur|pounds?|gbp|yuan|cny|"
    r"won|krw|rupees?|inr|francs?|chf|pesos?|mxn|reais|brl|"
    r"rubles?|rub|baht|thb|ringgit|myr|rupiah|idr|dong|vnd)")
# 英語の単位表現の一般形（in yen・in millions of yen・
# million yen・JPY million等。倍率と通貨の順序によらない）
_ENGLISH_UNIT_TOKEN = (
    r"(?:(?:in\s+)?(?:" + _ENGLISH_SCALE + r"\s+(?:of\s+)?)?"
    + _ENGLISH_CURRENCY
    + r"|" + _ENGLISH_CURRENCY + r"\s+" + _ENGLISH_SCALE + r")")
_YEN_UNIT_TOKEN = (
    r"(?:(?:" + _SCALE_PREFIX
    + r"(?:日本円貨|日本円|円貨|円|JPY|¥|￥)"
    + r"|" + _SI_PREFIX + r"(?:円|JPY|yen))"
    + _UNIT_DENOMINATOR + r")")
# 外貨名の基部。地域・国名の接頭辞（漢字・片仮名の連なり）は
# 基部の前に任意に付く一般形とし、接頭辞自体は列挙しない
_FOREIGN_CURRENCY_BASE = (
    r"(?:ドル|ユーロ|ポンド|ウォン|バーツ|ルピー|フラン|ペソ|"
    r"レアル|ルーブル|ディルハム|リヤル|クローネ|クローナ|"
    r"ズロチ|フォリント|コルナ|レウ|リラ|ランド|シリング|"
    r"ディナール|ドン|リンギット|ルピア|タカ|リエル|チャット|"
    r"テンゲ|ソム|マナト|ドラム|レフ|クーナ|デナール|レク|"
    r"元|通貨単位|\$|€|£)")
_FOREIGN_UNIT_TOKEN = (
    r"(?:(?:" + _SCALE_PREFIX
    + r"(?:[一-龥ァ-ヶ][一-龥ァ-ヶー・]{0,11})?"
    + _FOREIGN_CURRENCY_BASE
    + r"|(?:[十百千](?:億|万)|億|万|[十百千]|\d+(?:億|万|千)?"
    r")[A-Z]{3})" + _UNIT_DENOMINATOR + r")")
# SI接頭辞つき通貨コード（kUSD・MUSD等）は強い単位宣言位置
# でのみ見る。末尾形では会社名（GmbH等）と区別できない
_SI_CODE_TOKEN = r"(?:[kKmMGT][A-Z]{3}" + _UNIT_DENOMINATOR + r")"
# 裸の3文字通貨コード（USD等）は括弧・コロン・建て等の強い単位
# 宣言位置でのみ単位として見る。区切り文字の後の末尾形では
# 固有名（ORIX USA等）と区別できないため単位としない
_FOREIGN_CODE_TOKEN = r"(?:[A-Z]{3}" + _UNIT_DENOMINATOR + r")"
_UNIT_TOKEN = (r"(?:" + _YEN_UNIT_TOKEN + r"|" + _FOREIGN_UNIT_TOKEN
               + r"|" + _ENGLISH_UNIT_TOKEN + r")")
_UNIT_TOKEN_STRONG = (
    r"(?:" + _YEN_UNIT_TOKEN + r"|" + _FOREIGN_UNIT_TOKEN
    + r"|" + _FOREIGN_CODE_TOKEN + r"|" + _SI_CODE_TOKEN
    + r"|" + _ENGLISH_UNIT_TOKEN + r")")
# 非貨幣次元の単位（割合・ポイント・件数・物量等）。倍率接頭辞＋
# 次元名の構造で見る（千台・百万ポイント等）。セグメント表の
# 金額列・セグメント列に付く場合は表単位と一致しないため止める。
# 列・行自体がその次元を宣言するラベル（構成比（％）・
# 販売台数（千台）等）は正当な次元列・行であり除く
_DIMENSION_BASE = (
    r"(?:％|%|ポイント|pt|台|トン|kg|g|km|m2|㎡|リットル|"
    r"人|名|件|社|個|株|店舗|世帯|戸|本|枚|頭|羽|匹|回|倍|"
    r"口|席|室|棟|筆)")
_DIMENSION_UNIT_TOKEN = (
    r"(?:" + _SCALE_PREFIX + _DIMENSION_BASE
    + _UNIT_DENOMINATOR + r")")
# 換算・相当の接尾は単位そのものを変えない（円換算＝円、
# 百万円相当＝百万円）。額・後・値が付く形も同じ。税込・税別・
# 税抜も単位を変えない修飾である
_UNIT_SUFFIX = (r"(?:単位|通貨|建て|建|で表示|で表記|表示|表記|"
                r"税込|税別|税抜|"
                r"(?:換算|相当)(?:額|後|値)?)*")
_LABEL_UNIT_RE = re.compile(
    _BRACKET_OPEN + r"\s*"
    r"(?:(?:表示単位|単位|通貨|金額)\s*(?:[:：]|は)?\s*)?("
    + _UNIT_TOKEN_STRONG + r")" + _UNIT_SUFFIX
    # 括弧内の区切り修飾（円・税込、百万円・税込等）は単位
    # そのものを変えないため、単位部分で判定する
    + r"(?:[・、,，;；][^）)］\]」』〉》〕｝}\u3011\u3017\u3019"
    r"\u301b\u301e\u301f＞»›]{0,16})?"
    + r"\s*" + _BRACKET_CLOSE
    + r"|(?:金額|単位|通貨)\s*(?:[:：=＝]|は)\s*("
    + _UNIT_TOKEN_STRONG + r")" + _UNIT_SUFFIX
    + r"|[:：=＝]\s*(" + _UNIT_TOKEN_STRONG + r")" + _UNIT_SUFFIX
    + r"(?=$|[\s、,，;；:：。]|" + _BRACKET_CLOSE + r")"
    r"|(?:\s|[／/・\-－—,，、;；|｜])(" + _UNIT_TOKEN + r")"
    + _UNIT_SUFFIX + r"\s*$"
    r"|(" + _UNIT_TOKEN_STRONG + r")"
    r"(?:(?:換算|相当)(?:額|後|値)?)?(?:建て|で表示|で表記)"
    r"(?:しております|しています|です|であります|である)?\s*(?:。|$)",
    re.IGNORECASE)
_BRACKET_GROUP_RE = re.compile(
    _BRACKET_OPEN + r"([^（）()［\[\]］「」『』〈〉《》〔〕｛｝{}"
    r"\u3010\u3011\u3016\u3017\u3018\u3019\u301a\u301b]{1,48})"
    + _BRACKET_CLOSE)
_UNIT_TOKEN_FULL_RE = re.compile(
    r"(?:" + _UNIT_TOKEN_STRONG + r")" + _UNIT_SUFFIX, re.IGNORECASE)
_DIMENSION_TOKEN_FULL_RE = re.compile(
    r"(" + _SCALE_PREFIX + r")(" + _DIMENSION_BASE + r")"
    + _UNIT_DENOMINATOR + _UNIT_SUFFIX, re.IGNORECASE)
_DIMENSION_COLON_RE = re.compile(
    r"[:：=＝]\s*(" + _DIMENSION_UNIT_TOKEN + r")" + _UNIT_SUFFIX
    + r"(?=$|[\s、,，;；:：。]|" + _BRACKET_CLOSE + r")",
    re.IGNORECASE)


def _scale_value(prefix):
    """倍率接頭辞（万進複合・数字倍率）の係数を返す。"""
    if not prefix:
        return 1
    m = re.fullmatch(r"(\d+)(億|万|千)?", prefix)
    if m:
        return int(m.group(1)) * {"億": 100_000_000, "万": 10_000,
                                   "千": 1_000, None: 1}[m.group(2)]
    return {"千億": 100_000_000_000, "百億": 10_000_000_000,
            "十億": 1_000_000_000, "億": 100_000_000,
            "千万": 10_000_000, "百万": 1_000_000, "十万": 100_000,
            "万": 10_000, "千": 1_000, "百": 100, "十": 10}[prefix]


def _unit_token_value(token):
    # 分母つき（円／台等）と外貨（千ドル・USD等）は別次元・別単位
    # として文字列で返し、金額総額の表単位（整数の円換算係数）と
    # 一致させない
    token = (token or "").strip()
    denom = None
    for sep in ("／", "/"):
        if sep in token:
            token, denom = token.split(sep, 1)
            break
    low = token.lower()
    # 英語の単位表現（in yen・millions of yen・JPY million等）
    m = re.fullmatch(
        r"(?:in\s+)?(?:(thousands?|millions?|billions?|trillions?)"
        r"\s+(?:of\s+)?)?([a-z]+)"
        r"|([a-z]+)\s+(thousands?|millions?|billions?|trillions?)",
        low)
    if m and (m.group(2) or m.group(3)) and \
            re.fullmatch(_ENGLISH_CURRENCY, m.group(2) or m.group(3)):
        scale_word = m.group(1) or m.group(4) or ""
        factor = {"thousand": 1_000, "million": 1_000_000,
                  "billion": 1_000_000_000,
                  "trillion": 1_000_000_000_000}.get(
                      scale_word.rstrip("s"), 1)
        currency = m.group(2) or m.group(3)
        value = factor if currency in ("yen", "jpy") else \
            "foreign:" + currency + ":" + str(factor)
        return f"{value}/{denom}" if denom else value
    # SI接頭辞つき円（k円・M円等）。小文字mは係数を決められない
    m = re.fullmatch(r"([kKmMGT])(?:円|JPY|yen)", token,
                     re.IGNORECASE)
    if m:
        factor = {"k": 1_000, "K": 1_000, "M": 1_000_000,
                  "G": 1_000_000_000, "T": 1_000_000_000_000}.get(
                      m.group(1))
        value = factor if factor is not None else "unit:" + token
        return f"{value}/{denom}" if denom else value
    if token in tb.UNITS:
        value = tb.UNITS[token]
    else:
        m = re.fullmatch(
            r"([十百千](?:億|万)|億|万|[十百千]|\d+(?:億|万|千)?)?"
            r"(?:日本円貨|日本円|円貨|円|JPY|¥|￥)", token,
            re.IGNORECASE)
        if m:
            # 倍率接頭辞＋円の同義形（いずれも1円）。百万JPYは
            # 百万円、千万円はその10倍、百円は100円と等価
            value = _scale_value(m.group(1))
        else:
            value = "foreign:" + token
    return f"{value}/{denom}" if denom else value


def _dimension_declared(base_label, dimension_base):
    """ラベル自体がその次元を宣言しているか（構成比（％）等）。"""
    base = base_label or ""
    if dimension_base in ("％", "%"):
        return bool(re.search(r"割合|比率|構成比|百分比|率|比", base))
    if dimension_base in ("ポイント", "pt"):
        return bool(re.search(r"ポイント|点数", base))
    return dimension_base in base or bool(re.search(
        r"数量|件数|個数|台数|人数|名数|社数|株数|重量|容量|"
        r"面積|距離|長さ|体積|数$", base))


def _label_units(texts, include_dimension=False):
    """ラベルに明示された単位の集合を返す。

    include_dimension の場合は割合・件数・物量等の非貨幣次元の
    単位も含める（セグメント表の金額列・セグメント列に付く
    次元単位を表単位との不一致として止めるため。注記一般表の
    金額列判定では貨幣単位だけを見る）。
    """
    import unicodedata
    units = set()
    for raw in texts:
        # 全角英字・全角％等を正規化して同じ文法で見る
        # （ＪＰＹ・％・ｋ円等）
        t = unicodedata.normalize("NFKC", raw or "")
        for m in _LABEL_UNIT_RE.finditer(t):
            units.add(_unit_token_value(
                next(g for g in m.groups() if g)))
        # 括弧内の区切りで並ぶ修飾・単位（税込・円、国内・千円、
        # 百万円・％等）は、区切られた各部分を単位として見る
        for group in _BRACKET_GROUP_RE.finditer(t):
            for part in re.split(r"[・、,，;；]", group.group(1)):
                part = re.sub(
                    r"^(?:表示単位|単位|通貨|金額)\s*(?:[:：]|は)?\s*",
                    "", part.strip())
                if _UNIT_TOKEN_FULL_RE.fullmatch(part):
                    units.add(_unit_token_value(
                        re.sub(_UNIT_SUFFIX + r"$", "", part)))
                elif include_dimension:
                    dm = _DIMENSION_TOKEN_FULL_RE.fullmatch(part)
                    # 裸の次元単位セル（（％）だけの見出し行等）は
                    # その列の単位宣言であり、セグメント列・金額列
                    # のラベルに次元が付いた形ではない（百分比例の
                    # 単位行は見出しの別行に分かれる形がある）
                    if dm and t[:group.start()].strip() and \
                            not _dimension_declared(
                                t[:group.start()], dm.group(2)):
                        units.add("dimension:" + part)
        if include_dimension:
            for m in _DIMENSION_COLON_RE.finditer(t):
                dm = _DIMENSION_TOKEN_FULL_RE.fullmatch(m.group(1))
                if dm and t[:m.start()].strip() not in (
                        "", "単位", "表示単位") and \
                        not _dimension_declared(
                            t[:m.start()], dm.group(2)):
                    units.add("dimension:" + m.group(1))
    return units


_label_yen_units = _label_units


def _segment_unit(label_texts, header, rows, inherited, context=None):
    """セグメント表の単位とラベル単位の不一致か。

    戻り値: (unit または None, unit_mismatch か)。単位宣言が無く
    ラベル単位が単一ならそれを表単位にする。転置型の各変換関数は
    形が確定した後の不一致を文字列 "unit_mismatch" で返す。
    指標見出し段落（context。売上高（円）等）の単位もラベル単位
    として検査する。短い見出しらしい段落だけでなく、文形の指標
    見出し（「売上高は次のとおりであります（円）。」等）でも、
    単位宣言の位置にある貨幣単位は検査対象にする。文中の単位言及
    と表単位が食い違う場合は、どちらで読むか推測せず止める。
    """
    if context and ((len(context) <= 40 and "。" not in context)
                    or _label_units([context], include_dimension=True)):
        label_texts = [context, *label_texts]
    units = _label_units(label_texts, include_dimension=True)
    # 表単位は単位宣言・継承単位で決める。見出しへ融合した群ラベル
    # 等のラベル単位（事業A（円）：）を表単位と誤認すると、宣言・
    # 継承単位（百万円）との不一致を見落とすため、ラベル単位は
    # 宣言も継承も無い場合にだけ表単位の候補にする
    unit = None
    for r in header + rows[:2]:
        for c in r:
            unit = unit_declaration(c)
            if not unit:
                m = re.search(
                    r"(?:金額)?単位\s*[:：]?\s*([^\s）)]+)|"
                    r"金額\s*[:：]\s*([^\s）)]+)", c)
                if m and (m.group(1) or m.group(2)) in tb.UNITS:
                    unit = tb.UNITS[m.group(1) or m.group(2)]
            if unit:
                break
        if unit:
            break
    if unit is None:
        unit = _inherited_yen(inherited)
    if unit is None:
        unit = _table_unit(header, rows, inherited)
    if unit is None and len(units) == 1:
        only = units.pop()
        if isinstance(only, int):
            return only, False
        # 分母つき単位（円／株等）だけの表は金額総額の表単位を
        # 持たないため、不一致として止める
        return None, True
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
    if re.search(r"比率|割合|構成比|増加率|減少率|税率|利率|利回り",
                 t):
        return ("percent", 1)
    return None


def _parse_grid_table(tbl, inherited_unit):
    return _parse_grid_rows(_grid(tbl), inherited_unit)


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
            vals = [unit_declaration_any(c) or
                    (("yen", tb.UNITS[c]) if c in tb.UNITS else
                     ("ditto", c) if c == "〃" else None)
                    for c in cells]
            if cells and all(vals) and len(set(vals)) == 1:
                drop.append(j)
                declared = vals[0]
        if drop:
            rows = [[c for j, c in enumerate(r) if j not in drop]
                    for r in rows]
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
            vals = [unit_declaration_any(c) or
                    (("yen", tb.UNITS[c]) if c in tb.UNITS else
                     ("ditto", c) if c == "〃" else None)
                    for c in cells]
            if cells and all(vals) and len(cells) * 2 >= len(data):
                prev_u = None
                for ri, r in enumerate(data):
                    u = unit_declaration_any(r[j]) or \
                        (("yen", tb.UNITS[r[j]])
                         if r[j] in tb.UNITS else prev_u
                         if r[j] == "〃" else None)
                    if u:
                        prev_u = u
                        row_units[ri] = (u[0], u[1] if u[0] == "yen"
                                         else 1000 if u[1] == "千株"
                                         else 1)
                data = [[c for jj, c in enumerate(r) if jj != j]
                        for r in data]
                header = [[c for jj, c in enumerate(r) if jj != j]
                          for r in header]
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
        yen_head = bool(any(isinstance(u, int) for u in label_units)
                        or any(c in tb.UNITS for c in header_cells)) \
            and not ratio_leaf
        # 見出しが貨幣単位（円・外貨・分母つき）を宣言する列は
        # 金額次元の列であり、割合・件数過半で再分類しない
        monetary_head = bool(label_units) and not ratio_leaf
        amount_leaf = strong_amount or yen_head
        count_col = bool(re.search(
            r"年度|年次|満期|期限|期日|件数|人数|社数|個数|名数|"
            r"店舗数|従業員数|株数|株式数|千株|オプション数|子会社数|"
            r"発行済.*数|未行使.*数|権利数|ポイント数|子会社の数|"
            r"の数$|株$|耐用年数|償却年数|残存年数", leaf))
        ratio_col = bool(re.search(
            r"割合|比率|構成比|利率|利回り|倍率|百分比|（％）|\(%\)|"
            r"％$|%$|(?:率|比)$", leaf.rstrip("：:")))
        foreign_col = bool(re.search(
            r"ドル|ユーロ|ポンド|人民元|バーツ|ウォン|通貨単位",
            header_text)) or any(
                isinstance(u, str) and u.startswith("foreign:")
                for u in label_units)
        non_yen = foreign_col or bool(re.search(
            r"千株|株数|（株）|\(株\)|社数|（人）|\(人\)|千通貨単位|"
            r"通貨単位|（個）|\(個\)|（名）|\(名\)|（件）|\(件\)|"
            r"（社）|\(社\)|（年）|\(年\)|（倍）|\(倍\)|"
            r"（トン）|株$",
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
                            or (monetary_head and pct_count_present)
                            or unit_only_amount)
        decimal_guard.append(strong_amount)
        if j == 0 or note_col or not kinds or numeric * 2 < len(kinds):
            col_kind.append("label" if j == 0 else "text")
        elif ratio_col and not any(k == "amount_unit" for k in kinds):
            col_kind.append("percent" if any(k == "percent" for k in kinds)
                            or "％" in leaf or "%" in leaf
                            else "decimal")
        elif not amount_guard[j] and \
                kinds.count("percent") * 2 >= numeric and \
                not any(k == "amount_unit" for k in kinds):
            col_kind.append("percent")
        elif non_yen and not (amount_guard[j]
                              and pct_count_present) and \
                not any(k == "amount_unit" for k in kinds):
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
                    if ru and ru[0] != "yen":
                        # 割合・件数の行の素の数値を金額列に入れると
                        # 円換算済み金額と区別できず誤読になる
                        return None, "strict_grammar", None
                    if ru:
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
                    # 金額列の割合・件数・換算できない小数は、列の
                    # 単位表示と食い違い誤読になるため表を不合格にする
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
        out_rows.append({"label_ja": r[0], "cells": cells})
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
    unit, unit_mismatch = _segment_unit(
        [c for r in header for c in r] + [r[0] for r in data],
        header, rows, inherited_unit, context)
    if unit is None and not unit_mismatch:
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
    values = []
    for c in cells:
        kind, v = _cell_value(c)
        pm = re.fullmatch(r"[（(]([\d,]+)[）)]", c or "")
        if kind == "text" and pm:
            kind, v = "amount", -int(pm.group(1).replace(",", ""))
        if kind == "amount":
            values.append(v)
        elif kind == "amount_unit":
            if v[1] != unit:
                return None
            values.append(v[0])
        elif kind == "empty":
            values.append(None)
        else:
            return None
    return values


def _transposed_group_metric(rows, inherited_unit, context):
    """セグメント群×副指標の転置型を変換する。

    空値のセグメント見出し行の下に副指標行（外部顧客に対するもの・
    セグメント間取引・計等）が群ごとに繰り返され、末尾に消去・
    連結合計行が置かれる形。副指標が群間で繰り返されない表
    （製品カテゴリー別等）は対象外。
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
                    _label_units([payload],
                                 include_dimension=True):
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
