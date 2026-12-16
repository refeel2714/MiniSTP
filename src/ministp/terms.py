"""키 채번과 용어 사전 (STP-4610, 12/4 사용자).

화면에서 무언가를 새로 만들 때 키는 사용자가 넣지 않고 시스템이 정해요. 키는 두 가지예요.

* 순번 키: 법인 C0001, 계좌 A0001, 투자 지침 G01. 지금 가장 큰 번호 + 1이고, 저장하는 트랜잭션 안에서
  잠그고 정해서 둘이 같은 번호를 받지 않아요. 지침 G00은 '지침 없음' 자리라 순번은 G01부터예요.
* 영어 코드: 코드 그룹 ID, 그룹의 코드, 한도 종류 코드, 공시 기준선 코드. 한글 이름을 용어 사전의 단어로
  나누고 단어마다 영문 약어를 밑줄로 이어요 (자금 출처 → FUND_SOURCE, 국내 주식 → KR_EQ). 사전에 없는
  단어가 있으면 만들지 않고 그 단어를 알려 줘요. 같은 코드가 이미 있어도 만들지 않아요(같은 뜻이 둘이 되니까).

용어 사전 = 프로그램에 든 기본 단어(`BASE`) + 운영자가 더한 단어(공통코드 그룹 TERM: 코드 = 한글 단어,
코드명 = 영문 약어, 설명 = 영문 이름). 같은 한글 단어가 둘 다 있으면 운영자가 더한 쪽이 이겨요. 테이블을
새로 만들지 않아서 스키마는 그대로예요. CLI·업로드는 지금처럼 키를 직접 받아요(옮겨 오는 값이 키를 가지고 와요).
"""
import re
from dataclasses import dataclass

import psycopg

from .ops import OpsError

TERM_GROUP = "TERM"
TERM_NAME = "용어 사전"
TERM_DESC = "영어 코드를 한글 이름에서 만들 때 쓰는 단어 (STP-4610). 코드 = 한글 단어, 코드명 = 영문 약어"

WORD_RE = re.compile(r"^[가-힣]{1,20}$")
ABBR_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,19}$")

# 순번 키: kind -> (테이블, 컬럼, 글자, 자릿수, 이름)
SEQ = {
    "company": ("companies", "company_id", "C", 4, "법인 ID"),
    "account": ("trading_accounts", "account_id", "A", 4, "계좌 ID"),
    "guide": ("investment_guides", "guide_id", "G", 2, "지침 ID"),
    "strategy": ("strategies", "strategy_id", "T", 3, "전략 ID"),
    "block": ("block_requests", "request_id", "K", 3, "블록 요청 ID"),
    "mandate": ("strategy_mandates", "mandate_id", "M", 3, "위임 ID"),
    "backtest": ("strategy_backtests", "run_id", "L", 4, "실험 ID"),
    "role": ("screen_roles", "role_id", "P", 2, "권한 그룹 ID"),
    "announcement": ("announcement_rules", "rule_id", "N", 4, "공지 ID"),
    "basket": ("saved_baskets", "basket_id", "S", 4, "바스켓 ID"),
}


@dataclass(frozen=True)
class CodeKind:
    label: str
    pattern: re.Pattern
    max_len: int
    exists: str | None        # 같은 코드가 이미 있나 (%s = 코드[, 그룹])
    name_sql: str | None      # 이미 있는 코드의 이름


# 영어 코드: kind -> 규칙. 코드 정규식은 그 코드를 받는 함수(codes, limits, disclosures)와 같아요.
CODES = {
    "group": CodeKind("코드 그룹 ID", re.compile(r"^[A-Z][A-Z0-9_]{1,39}$"), 40,
                      "select 1 from code_groups where group_id = %s",
                      "select name from code_groups where group_id = %s"),
    "code": CodeKind("코드", re.compile(r"^[A-Z][A-Z0-9_]{0,39}$"), 40,
                     "select 1 from common_codes where code = %s and group_id = %s",
                     "select name from common_codes where code = %s and group_id = %s"),
    "limit_kind": CodeKind("한도 종류 코드", re.compile(r"^[A-Z][A-Z0-9_]{1,29}$"), 30,
                           "select 1 from limit_kinds where kind_code = %s",
                           "select name from limit_kinds where kind_code = %s"),
    "rule": CodeKind("공시 기준선 코드", re.compile(r"^[A-Z][A-Z0-9_]{1,29}$"), 30,
                     "select 1 from disclosure_rules where rule_code = %s",
                     "select coalesce((select name from disclosure_rule_versions v where v.rule_code = r.rule_code"
                     " order by effective_from desc, id desc limit 1), r.rule_code)"
                     " from disclosure_rules r where rule_code = %s"),
}
KINDS = tuple(SEQ) + tuple(CODES)

# 낱말 뒤에 붙는 말: 코드에 넣지 않아요 (종목당 → SYMBOL, 계좌별 → ACCOUNT). 낱말 끝이나 따로일 때만이에요.
PARTICLES = frozenset({"의", "및", "당", "별", "용"})

# 기본 단어: (한글, 영문 약어, 영문 이름). 지금 있는 코드(KR_EQ, FUND_SOURCE, LIMIT_KIND ...)를 그대로 만들 수 있게
# 골랐어요. 긴 단어가 먼저 맞아요 (자산군 → ASSET_CLASS, 자산 → ASSET).
BASE: tuple[tuple[str, str, str], ...] = (
    # 자산·시장
    ("자산", "ASSET", "asset"), ("자산군", "ASSET_CLASS", "asset class"), ("상세분류", "SUBCLASS", "subclass"),
    ("분류", "CLASS", "class"), ("상세", "DETAIL", "detail"), ("국내", "KR", "Korea"), ("해외", "GL", "global"),
    ("미국", "US", "United States"), ("주식", "EQ", "equity"), ("채권", "BOND", "bond"), ("대체", "ALT", "alternative"),
    ("현금", "CASH", "cash"), ("현금성", "CASH", "cash equivalent"), ("파생", "DRV", "derivative"),
    ("보통주", "COMMON", "common stock"), ("우선주", "PREF", "preferred stock"), ("국고채", "KTB", "treasury bond"),
    ("통안채", "MSB", "monetary stabilization bond"), ("특수채", "AGENCY", "agency bond"),
    ("회사채", "CORP", "corporate bond"), ("금", "GOLD", "gold"), ("원자재", "CMDTY", "commodity"),
    ("부동산", "REAL_ESTATE", "real estate"), ("리츠", "REIT", "REIT"), ("펀드", "FUND", "fund"),
    ("상장지수펀드", "ETF", "exchange traded fund"), ("시장", "MKT", "market"), ("대표", "REP", "representative"),
    ("지수", "INDEX", "index"), ("업종", "SECTOR", "sector"), ("테마", "THEME", "theme"), ("종목", "SYMBOL", "symbol"),
    ("상장", "LISTED", "listed"), ("비상장", "UNLISTED", "unlisted"), ("기타", "OTHER", "other"),
    # 법인·계좌·장부
    ("법인", "COMPANY", "company"), ("계좌", "ACCOUNT", "account"), ("장부", "BOOK", "book"),
    ("배분", "ALLOC", "allocation"), ("자금", "FUND", "fund"), ("출처", "SOURCE", "source"),
    ("사업부", "BIZ_UNIT", "business unit"), ("부서", "DEPT", "department"), ("본사", "HQ", "headquarters"),
    ("지점", "BRANCH", "branch"), ("그룹", "GROUP", "group"), ("계열사", "AFFILIATE", "affiliate"),
    ("공동", "JOINT", "joint"), ("일반", "GENERAL", "general"), ("여유", "SURPLUS", "surplus"),
    ("차입", "BORROW", "borrowing"), ("운용", "MGMT", "management"), ("전략", "STRATEGY", "strategy"),
    ("단기", "SHORT", "short term"), ("장기", "LONG", "long term"), ("보유", "HOLDING", "holding"),
    ("목적", "PURPOSE", "purpose"), ("투자", "INVEST", "investment"),
    # 주문·거래·금액
    ("주문", "ORDER", "order"), ("매수", "BUY", "buy"), ("매도", "SELL", "sell"), ("체결", "EXEC", "execution"),
    ("결제", "SETTLE", "settlement"), ("거래", "TRADE", "trade"), ("거래량", "VOLUME", "volume"),
    ("금액", "AMT", "amount"), ("수량", "QTY", "quantity"), ("가격", "PRICE", "price"), ("단가", "PRICE", "unit price"),
    ("비중", "WEIGHT", "weight"), ("비율", "RATIO", "ratio"), ("지분", "STAKE", "stake"),
    ("지분율", "OWNERSHIP", "ownership"), ("괴리", "DEVIATION", "deviation"), ("대비", "VS", "versus"), ("합계", "TOTAL", "total"),
    ("총", "TOTAL", "total"), ("회", "TIME", "time"), ("일일", "DAILY", "daily"), ("하루", "DAILY", "daily"),
    ("월", "MONTHLY", "monthly"), ("연", "YEARLY", "yearly"), ("최대", "MAX", "maximum"), ("최소", "MIN", "minimum"), ("상한", "CAP", "cap"), ("하한", "FLOOR", "floor"),
    ("한도", "LIMIT", "limit"), ("위반", "BREACH", "breach"), ("경고", "WARN", "warning"), ("주의", "FLAGGED", "flagged"),
    ("막기", "BLOCK", "block"), ("기준", "BASIS", "basis"), ("기준선", "RULE", "rule"),
    # 회계·현금
    ("입금", "DEPOSIT", "deposit"), ("출금", "WITHDRAWAL", "withdrawal"), ("이체", "TRANSFER", "transfer"),
    ("배당", "DIVIDEND", "dividend"), ("이자", "INTEREST", "interest"), ("수수료", "FEE", "fee"), ("세금", "TAX", "tax"),
    ("평가", "VAL", "valuation"), ("손익", "PNL", "profit and loss"), ("수익", "INCOME", "income"),
    ("비용", "EXPENSE", "expense"), ("전표", "JOURNAL", "journal"), ("계정", "ACCT", "account (ledger)"),
    ("조정", "ADJ", "adjustment"), ("정정", "FIX", "correction"),
    # 공시·관리
    ("공시", "DISCLOSE", "disclosure"), ("보고", "REPORT", "report"), ("대량", "LARGE", "large"),
    ("주요", "MAJOR", "major"), ("주주", "HOLDER", "shareholder"), ("소유", "OWN", "ownership"),
    ("상황", "STATUS", "status"), ("기업결합", "MERGER", "merger"), ("신고", "FILING", "filing"),
    ("임원", "OFFICER", "officer"), ("특별관계자", "RELATED", "related party"),
    ("코드", "CODE", "code"), ("유형", "TYPE", "type"), ("종류", "KIND", "kind"), ("구분", "KIND", "kind"),
    ("상태", "STATUS", "status"), ("사유", "REASON", "reason"), ("결과", "RESULT", "result"), ("메모", "MEMO", "memo"),
    ("위험", "RISK", "risk"), ("등급", "GRADE", "grade"), ("신용", "CREDIT", "credit"), ("사용", "USE", "use"),
    ("여부", "YN", "yes or no"), ("승인", "APPROVE", "approve"), ("결재", "APPROVAL", "approval"),
    ("권한", "RIGHT", "right"), ("사용자", "USER", "user"), ("지침", "GUIDE", "guide"), ("목표", "TARGET", "target"),
)

SPLIT_RE = re.compile(r"[\s·・,./()\[\]{}<>:;!?'\"~&+=|\\-]+")


# ---------- 순번 키 ----------

def next_id(conn: psycopg.Connection, kind: str, *, lock: bool = True) -> str:
    """다음 순번 키. 저장할 때는 `lock=True`로 그 트랜잭션 안에서 불러요(같은 번호를 둘이 받지 않게)."""
    table, column, letter, width, label = SEQ[kind]
    if lock:
        conn.execute("select pg_advisory_xact_lock(hashtext(%s))", (f"ministp.seq.{kind}",))
    n = conn.execute(
        f"select coalesce(max(substr({column}, 2)::int), 0) + 1 from {table} where {column} ~ %s",
        (f"^{letter}[0-9]{{{width}}}$",)).fetchone()[0]
    if n >= 10 ** width:
        raise OpsError(f"{label}를 더 만들 수 없어요 ({letter}{'9' * width}까지)")
    return f"{letter}{n:0{width}d}"


# ---------- 용어 사전 ----------

@dataclass(frozen=True)
class Word:
    word: str            # 한글 단어
    abbr: str            # 영문 약어
    english: str         # 영문 이름
    source: str          # 기본 | 추가
    in_use: bool = True


def words(conn: psycopg.Connection) -> dict[str, Word]:
    """한글 단어 -> 단어. 운영자가 더한 단어가 기본 단어를 덮고, 사용 안 함으로 끈 단어는 빠져요(기본 단어도)."""
    out = {w: Word(w, a, e, "기본") for w, a, e in BASE}
    for w, a, e, on in conn.execute("select code, name, coalesce(description, ''), in_use from common_codes"
                                    " where group_id = %s", (TERM_GROUP,)).fetchall():
        if on:
            out[w] = Word(w, a, e, "추가")
        else:
            out.pop(w, None)
    return out


def word_list(conn: psycopg.Connection) -> list[Word]:
    """화면에 보이는 사전: 기본 단어와 더한 단어, 끈 단어도 (가나다순)."""
    out = {w: Word(w, a, e, "기본") for w, a, e in BASE}
    for w, a, e, on in conn.execute("select code, name, coalesce(description, ''), in_use from common_codes"
                                    " where group_id = %s", (TERM_GROUP,)).fetchall():
        out[w] = Word(w, a, e, "기본 고침" if w in out else "추가", on)
    return sorted(out.values(), key=lambda x: x.word)


def _ensure_group(conn: psycopg.Connection) -> None:
    if conn.execute("select 1 from code_groups where group_id = %s", (TERM_GROUP,)).fetchone() is None:
        from . import codes
        codes.add_group(conn, TERM_GROUP, TERM_NAME, TERM_DESC)


def _clean_word(word: str, abbr: str, english: str) -> tuple[str, str, str]:
    word, abbr, english = (word or "").strip(), (abbr or "").strip().upper(), " ".join((english or "").split())
    if not WORD_RE.match(word):
        raise OpsError(f"한글 단어는 띄어쓰기 없는 한글 1~20자예요: {word}")
    if not ABBR_RE.match(abbr):
        raise OpsError(f"영문 약어는 영문 대문자로 시작하는 20자 이내(대문자·숫자·_)예요: {abbr}")
    return word, abbr, english


def set_word(conn: psycopg.Connection, word: str, abbr: str, english: str = "") -> str:
    """단어를 더하거나 고쳐요. 기본 단어를 고치면 사전에 고친 단어가 생겨서 기본 단어를 덮어요.
    이미 만든 코드는 그대로예요(코드는 만들 때 한 번 정해져요). 무엇을 했는지 한 문장으로 돌려줘요."""
    from . import codes
    word, abbr, english = _clean_word(word, abbr, english)
    base = {w: (a, e) for w, a, e in BASE}
    with conn.transaction():
        _ensure_group(conn)
        had = conn.execute("select name, coalesce(description, '') from common_codes where group_id = %s and code = %s",
                           (TERM_GROUP, word)).fetchone()
        if had is None:
            codes.add_code(conn, TERM_GROUP, word, abbr, english)
            if word in base:
                return f"기본 단어 '{word}'를 {base[word][0]} → {abbr}로 고쳤어요. 앞으로 만드는 코드에 써요."
            return f"단어를 더했어요: {word} → {abbr}. 앞으로 만드는 코드에 써요."
        if had == (abbr, english):
            raise OpsError(f"'{word}'는 이미 {abbr}예요. 바뀐 것이 없어요.")
        codes.rename(conn, TERM_GROUP, word, abbr, english)
        return f"단어를 고쳤어요: {word} {had[0]} → {abbr}. 이미 만든 코드는 그대로예요."


def set_word_in_use(conn: psycopg.Connection, word: str, in_use: bool) -> str:
    """단어를 사전에서 빼거나(사용 안 함) 되살려요. 기본 단어를 빼면 끈 행이 생겨요."""
    from . import codes
    base = {w: (a, e) for w, a, e in BASE}
    with conn.transaction():
        row = conn.execute("select in_use from common_codes where group_id = %s and code = %s",
                           (TERM_GROUP, word)).fetchone()
        if row is None:
            if word not in base:
                raise OpsError(f"사전에 없는 단어예요: {word}")
            if in_use:
                raise OpsError(f"'{word}'는 이미 쓰는 기본 단어예요.")
            _ensure_group(conn)
            codes.add_code(conn, TERM_GROUP, word, *base[word])
        elif row[0] == in_use:
            raise OpsError(f"'{word}'는 이미 {'쓰는' if in_use else '뺀'} 단어예요.")
        codes.set_in_use(conn, TERM_GROUP, word, in_use)
    return (f"'{word}'를 사전에 되살렸어요." if in_use else
            f"'{word}'를 사전에서 뺐어요. 이 단어가 든 이름은 코드를 만들지 못해요. 복원으로 되살려요.")


# ---------- 영어 코드 ----------

@dataclass(frozen=True)
class Made:
    code: str | None           # 만든 코드 (못 만들면 None)
    parts: tuple[tuple[str, str], ...]   # (한글, 약어) 순서대로
    problem: str | None = None

    @property
    def text(self) -> str:
        return " + ".join(f"{w}({a})" if a else w for w, a in self.parts)


def split(name: str, dictionary: dict[str, Word]) -> tuple[list[tuple[str, str]], list[str]]:
    """이름을 사전 단어로 나눠요: ([(한글, 약어)], [사전에 없는 말]). 긴 단어가 먼저 맞고, 영문·숫자는 대문자 그대로.
    모르는 말 옆에 붙은 한 글자 단어는 그 말의 일부로 봐요 (위원회의 '회'는 '회차'가 아니에요)."""
    parts, missing = [], []
    longest = max((len(w) for w in dictionary), default=1)
    for token in SPLIT_RE.split(name.replace("%", " % ")):
        if not token:
            continue
        if token == "%":
            parts.append(("%", "PCT"))
            continue
        segs = []                      # (kind, 글자, 약어): hit | unk | ascii | particle
        i = 0
        while i < len(token):
            ch = token[i]
            if ch.isascii() and ch.isalnum():
                j = i
                while j < len(token) and token[j].isascii() and token[j].isalnum():
                    j += 1
                segs.append(("ascii", token[i:j], token[i:j].upper()))
                i = j
                continue
            hit = next((token[i:i + n] for n in range(min(longest, len(token) - i), 0, -1)
                        if token[i:i + n] in dictionary), None)
            if hit is None and token[i:] in PARTICLES and segs and segs[-1][0] != "unk":
                segs.append(("particle", token[i:], ""))     # 낱말 끝에 붙는 말 (종목당의 '당')
                break
            if hit is None:
                if segs and segs[-1][0] == "unk":
                    segs[-1] = ("unk", segs[-1][1] + ch, "")
                else:
                    segs.append(("unk", ch, ""))
                i += 1
                continue
            segs.append(("hit", hit, dictionary[hit].abbr))
            i += len(hit)
        # 모르는 말에 붙은 한 글자 단어는 그 말로 합쳐요
        k = 0
        while k < len(segs):
            if segs[k][0] == "unk":
                lo, hi = k, k
                while lo > 0 and segs[lo - 1][0] == "hit" and len(segs[lo - 1][1]) == 1:
                    lo -= 1
                while hi + 1 < len(segs) and (segs[hi + 1][0] == "unk" or (segs[hi + 1][0] == "hit"
                                                                           and len(segs[hi + 1][1]) == 1)):
                    hi += 1
                segs[lo:hi + 1] = [("unk", "".join(x[1] for x in segs[lo:hi + 1]), "")]
                k = lo
            k += 1
        for kind, text, abbr in segs:
            if kind == "unk":
                missing.append(text)
            else:
                parts.append((text, abbr))
    return parts, missing


def make_code(conn: psycopg.Connection, name: str, kind: str, group_id: str | None = None) -> Made:
    """한글 이름으로 영어 코드를 만들어 봐요. 저장하지 않아요. 못 만들면 `problem`에 이유가 있어요."""
    rule = CODES[kind]
    name = " ".join((name or "").split())
    if not name:
        return Made(None, (), "이름을 먼저 넣어 주세요.")
    parts, missing = split(name, words(conn))
    if missing:
        return Made(None, tuple(parts), f"사전에 없는 단어: {', '.join(dict.fromkeys(missing))}. "
                                         "용어 사전(STP-4610)에 먼저 더해 주세요.")
    abbrs = [a for _, a in parts if a]
    code = re.sub(r"_+", "_", "_".join(abbrs)).strip("_")
    if not code:
        return Made(None, tuple(parts), "코드로 쓸 단어가 없어요.")
    if len(code) > rule.max_len:
        return Made(None, tuple(parts), f"{rule.label}가 {len(code)}자라 너무 길어요 ({rule.max_len}자까지). "
                                         "이름을 줄이거나 사전의 약어를 짧게 해 주세요.")
    if not rule.pattern.match(code):
        return Made(None, tuple(parts), f"{rule.label}는 영문자로 시작해야 해요: {code}. 이름 앞에 단어를 하나 더 넣어 주세요.")
    if kind == "code" and not group_id:
        return Made(None, tuple(parts), "코드 그룹을 먼저 골라 주세요.")
    args = (code, group_id) if kind == "code" else (code,)
    if conn.execute(rule.exists, args).fetchone():
        same = conn.execute(rule.name_sql, args).fetchone()
        return Made(code, tuple(parts), f"이미 있는 {rule.label}예요: {code} {same[0] if same else ''}".rstrip()
                    + ". 같은 뜻이면 그것을 쓰고, 다른 뜻이면 이름을 바꿔 주세요.")
    return Made(code, tuple(parts))


def code_for(conn: psycopg.Connection, name: str, kind: str, group_id: str | None = None) -> str:
    """저장할 때: 만든 코드, 못 만들면 OpsError."""
    made = make_code(conn, name, kind, group_id)
    if made.problem:
        raise OpsError(made.problem)
    return made.code


def preview(conn: psycopg.Connection, kind: str, name: str | None = None, group_id: str | None = None) -> dict:
    """화면의 자동 칸: {code, parts, problem}. 순번 키는 지금 저장하면 받을 번호예요(먼저 저장한 사람이 있으면 다음 번호)."""
    if kind in SEQ:
        return {"code": next_id(conn, kind, lock=False), "parts": f"{SEQ[kind][4]}: {SEQ[kind][2]} + 순번", "problem": ""}
    if kind not in CODES:
        raise OpsError(f"없는 채번 종류예요: {kind}")
    made = make_code(conn, name or "", kind, group_id)
    return {"code": made.code or "", "parts": made.text, "problem": made.problem or ""}

