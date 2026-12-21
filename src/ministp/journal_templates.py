"""분개 모형: 이벤트 유형마다 원장이 어떤 전표를 만드는지, 사람이 읽는 표로.

전표는 `ledger.Ledger`의 `_apply_*`가 만들어요. 이 표는 그 규칙을 옮겨 적은 것이고, 원장이 이 표를 읽어 분개하지는
않아요(분개 모형 테이블과 그 테이블을 읽는 원장은 게이트 뒤). 그래서 표와 원장이 어긋나지 않게
`tests/unit/test_ledger_properties.py`가 무작위로 만든 장부의 전표마다 이 표의 모형 하나에 들어맞는지 확인해요.

줄의 금액이 0이면 그 줄은 전표에 들어가지 않아요(`accounting.entry`). 예를 들어 ETF 매도에는 거래세 줄이 없어요.

모형 코드 (12/12 사용자 '이벤트 성격에 따라 4자리로'): `JT-` + 네 자리 = 이벤트 성격 한 자리 + 보유 목적 한 자리 + 순번
두 자리. 성격은 `CATEGORIES`(1 자금·기초, 2 체결, 3 결제, 4 평가, 5 이자·상각·상환, 6 권리, 7 정정·조정), 보유 목적은
`PURPOSE_DIGITS`(0 보유 목적과 무관, 1 FVPL, 2 FVOCI, 3 상각후원가). 순번은 주식·ETF와 자산 무관 모형이 01~20, 채권이
21~40, 단기금융이 41~50, 사용자 모형(STP-4500에서 더함)이 51~99예요. 사용자 모형은 바탕 모형과 앞 두 자리가 같아서 목록에서 바로 아래
놓여요. 옛 두 자리 코드(JT-01~JT-77)는 `OLD_CODES`로 새 코드를 찾아요(업로드한 모형매핑, 마이그레이션 0046).
"""
from dataclasses import dataclass, replace

from .accounting import Account, JournalEntry


@dataclass(frozen=True)
class TemplateLine:
    side: str               # "D" 차변 / "C" 대변
    account: Account | None  # None: 직전 전표에서 정해져요 (평가 역분개)
    amount: str             # 금액 산식
    rule: str = ""          # 업무 규칙 번호 (스펙)


@dataclass(frozen=True)
class JournalTemplate:
    code: str
    event_type: str         # ledger_events.event_type
    kind: str               # journal_entries.kind
    case: str               # 같은 이벤트에서 모형이 갈리는 조건
    lines: tuple[TemplateLine, ...]
    note: str = ""
    # 자산 유형 조건 (instruments.asset_type: STOCK·ETF). 비면 모든 자산 유형. 계정이 자산 유형으로 갈리는 모형만 정해요
    # (예: 배당은 주식이면 배당금수익 4030, ETF면 분배금수익 4050). 시장(코스피·코스닥)은 줄 구성을 바꾸지 않고
    # 세금 금액만 바꿔요(세율표, 금액이 0인 줄은 전표에 들어가지 않아요).
    asset: str = ""

    @property
    def name(self) -> str:
        """이벤트명 (12/4 사용자): 모형 코드 하나에 이름 하나. 같은 이벤트 유형도 매수 체결·매도 체결 이익처럼 갈라 불러요."""
        return EVENT_NAMES[self.code]

    @property
    def purpose(self) -> str:
        """보유 목적 조건: 줄에 FVOCI 계정이 있으면 FVOCI, FVPL 계정이 있으면 FVPL, 둘 다 없으면 빈 값(보유 목적과 무관)."""
        accounts = {ln.account for ln in self.lines}
        if accounts & {Account.AC_BOND}:
            return "AC"
        if accounts & {Account.FVOCI_STOCK, Account.FVOCI_VALUATION, Account.FVOCI_OCI, Account.FVOCI_RETAINED,
                       Account.FVOCI_BOND, Account.FVOCI_BOND_VALUATION, Account.FVOCI_BOND_OCI}:
            return "FVOCI"
        if accounts & {Account.FVPL_STOCK, Account.FVPL_VALUATION, Account.VALUATION_GAIN, Account.VALUATION_LOSS,
                       Account.FVPL_BOND, Account.FVPL_BOND_VALUATION}:
            return "FVPL"
        return ""

    def fits(self, e: JournalEntry) -> bool:
        """Whether a journal entry is one this template makes: same kind, and every line on a side and account
        the template has (a template line may be missing from the entry when its amount was 0)."""
        if e.kind != self.kind:
            return False
        if any(t.account is None for t in self.lines):   # 역분개: the lines are those of the entry it reverses
            return e.reverses is not None and {(ln.account, bool(ln.debit)) for ln in e.lines} == \
                {(ln.account, bool(ln.credit)) for ln in e.reverses.lines}
        allowed = {(t.account, t.side == "D") for t in self.lines}
        return all((ln.account, bool(ln.debit)) in allowed for ln in e.lines)


# 전표 유형 코드 -> 화면에 적는 이름 (분개 모형 STP-4500과 분개 조회 전표 보기가 함께 써요).
# 공통코드 JOURNAL_KIND(codes.SEED)의 이름과 같아요(시험이 확인). 없는 코드는 코드 그대로 보여요.
KIND_NAMES = {
    "DEPOSIT": "입금", "OPENING": "시작 보유", "EXECUTION": "체결", "SETTLEMENT": "결제", "VALUATION": "평가",
    "VALUATION_REVERSAL": "평가 환입", "LATE_EXECUTION": "마감 후 체결", "DIVIDEND_ACCRUAL": "배당 인식",
    "DIVIDEND": "배당 입금", "DIVIDEND_CANCEL": "배당 인식 취소", "WITHDRAWAL": "출금", "TRANSFER_OUT": "대체 출금",
    "TRANSFER_IN": "대체 입금", "ADJUSTMENT": "수동 조정", "ADJUSTMENT_CANCEL": "수동 조정 취소",
    "COST_CORRECTION": "장부금액 정정", "BOOK_CASH_MOVE": "장부 간 자금 대체",
    "BOOK_COST_MOVE": "병합 장부금액 대체",
    "INTEREST_ACCRUAL": "이자 발생", "COUPON": "이자 지급", "REDEMPTION": "만기 상환",
    "BOND_VALUATION": "채권 평가", "BOND_VALUATION_REVERSAL": "채권 평가 환입", "BOND_AMORTIZATION": "채권 상각",
    "TERM_PLACEMENT": "단기금융 가입", "TERM_ACCRUAL": "단기금융 이자 발생", "TERM_REDEMPTION": "단기금융 상환",
    "TERM_VALUATION": "MMF 평가",
}
SIDE_NAMES = {"D": "차변", "C": "대변"}

# 모형 코드의 첫 자리: 이벤트 성격 (전표 유형마다 하나). 새 전표 유형을 더하면 여기에도 더해요(시험이 확인).
CATEGORIES = {"1": "자금·기초", "2": "체결", "3": "결제", "4": "평가", "5": "이자·상각·상환", "6": "권리",
              "7": "정정·조정"}
KIND_CATEGORY = {
    "DEPOSIT": "1", "WITHDRAWAL": "1", "TRANSFER_IN": "1", "TRANSFER_OUT": "1", "OPENING": "1", "BOOK_CASH_MOVE": "1",
    "TERM_PLACEMENT": "1", "TERM_ACCRUAL": "5", "TERM_REDEMPTION": "5", "TERM_VALUATION": "4",
    "EXECUTION": "2", "LATE_EXECUTION": "2",
    "SETTLEMENT": "3",
    "VALUATION": "4", "VALUATION_REVERSAL": "4", "BOND_VALUATION": "4", "BOND_VALUATION_REVERSAL": "4",
    "INTEREST_ACCRUAL": "5", "COUPON": "5", "BOND_AMORTIZATION": "5", "REDEMPTION": "5",
    "DIVIDEND_ACCRUAL": "6", "DIVIDEND": "6", "DIVIDEND_CANCEL": "6", "BOOK_COST_MOVE": "6",
    "ADJUSTMENT": "7", "ADJUSTMENT_CANCEL": "7", "COST_CORRECTION": "7",
}
# 둘째 자리: 보유 목적 (모형 줄의 계정으로 정해져요, JournalTemplate.purpose).
PURPOSE_DIGITS = {"": "0", "FVPL": "1", "FVOCI": "2", "AC": "3"}
# 순번(끝 두 자리): 기본 모형은 자산마다 범위, 사용자 모형은 51부터.
BASE_SEQ = {"": range(1, 21), "BOND": range(21, 41), "TERM": range(41, 51)}


def seq_range(t: "JournalTemplate") -> range:
    """기본 모형 순번 범위: 채권 21~40, 단기금융(R-164) 41~50, 나머지 01~20."""
    return BASE_SEQ["BOND" if t.asset == "BOND" else "TERM" if t.event_type.startswith("Term") else ""]
USER_SEQ = range(51, 100)


def code_prefix(kind: str, purpose: str) -> str:
    """모형 코드의 앞 두 자리까지 (예: 체결 FVPL → JT-21)."""
    return f"JT-{KIND_CATEGORY[kind]}{PURPOSE_DIGITS[purpose]}"


def category_of(code: str) -> str:
    """모형 코드 → 이벤트 성격 이름 (JT-2101 → 체결)."""
    return CATEGORIES.get(code[3:4], "") if len(code) == 7 else ""


def is_user_code(code: str) -> bool:
    return len(code) == 7 and code[5:].isdigit() and int(code[5:]) in USER_SEQ


# 옛 두 자리 코드 → 새 코드 (12/12 다시 채번). 업로드한 모형매핑에 옛 코드가 있으면 새 코드로 읽고 경고를 남겨요.
OLD_CODES = {
    "JT-01": "JT-1001", "JT-02": "JT-1101", "JT-03": "JT-2101", "JT-04": "JT-2102", "JT-05": "JT-2103", "JT-06": "JT-3001", "JT-07": "JT-3002",
    "JT-08": "JT-4001", "JT-09": "JT-4101", "JT-10": "JT-4102", "JT-11": "JT-7101", "JT-12": "JT-7102", "JT-13": "JT-2104", "JT-14": "JT-2105",
    "JT-15": "JT-2106", "JT-16": "JT-6001", "JT-17": "JT-6002", "JT-18": "JT-6003", "JT-19": "JT-1002", "JT-20": "JT-1003", "JT-21": "JT-1004",
    "JT-22": "JT-7001", "JT-23": "JT-7002", "JT-24": "JT-7003", "JT-25": "JT-7004", "JT-26": "JT-7005", "JT-27": "JT-7006", "JT-28": "JT-7007",
    "JT-29": "JT-2201", "JT-30": "JT-2202", "JT-31": "JT-2203", "JT-32": "JT-4201", "JT-33": "JT-4202", "JT-34": "JT-7201", "JT-35": "JT-7202",
    "JT-36": "JT-6004", "JT-37": "JT-6005", "JT-38": "JT-6006", "JT-39": "JT-2204", "JT-40": "JT-2205", "JT-41": "JT-2206", "JT-42": "JT-1005",
    "JT-43": "JT-1006", "JT-44": "JT-6101", "JT-45": "JT-6102", "JT-46": "JT-6201", "JT-47": "JT-6202", "JT-48": "JT-2121", "JT-49": "JT-2122",
    "JT-50": "JT-2123", "JT-51": "JT-2124", "JT-52": "JT-2125", "JT-53": "JT-2126", "JT-54": "JT-5021", "JT-55": "JT-5022", "JT-56": "JT-5023",
    "JT-57": "JT-5121", "JT-58": "JT-5122", "JT-59": "JT-4021", "JT-60": "JT-4121", "JT-61": "JT-4122", "JT-62": "JT-2321", "JT-63": "JT-2322",
    "JT-64": "JT-2323", "JT-65": "JT-2221", "JT-66": "JT-2222", "JT-67": "JT-2223", "JT-68": "JT-5321", "JT-69": "JT-5322", "JT-70": "JT-5221",
    "JT-71": "JT-5222", "JT-72": "JT-5323", "JT-73": "JT-5324", "JT-74": "JT-5223", "JT-75": "JT-5224", "JT-76": "JT-4221", "JT-77": "JT-4222",
}

# 분개 모형 코드 -> 이벤트명 (12/4 사용자: 모형 코드와 이벤트명을 1:1로). 이벤트 유형(체결 등)보다 한 단계 자세하게,
# 같은 이름이 두 모형에 붙지 않아요(시험이 확인). 새 모형을 더하면 여기에도 이름을 더해요.
EVENT_NAMES = {
    # 1 자금·기초
    "JT-1001": "투자원금 입금", "JT-1002": "투자원금 출금", "JT-1003": "대체 입금", "JT-1004": "대체 출금", "JT-1005": "장부 자금 내보냄",
    "JT-1006": "장부 자금 받음", "JT-1041": "단기금융 가입", "JT-1101": "기초 보유 등록",
    # 2 체결
    "JT-2101": "매수 체결", "JT-2102": "매도 체결 이익", "JT-2103": "매도 체결 손실", "JT-2104": "마감 후 매수 체결",
    "JT-2105": "마감 후 매도 체결 이익", "JT-2106": "마감 후 매도 체결 손실", "JT-2121": "채권 매수 체결", "JT-2122": "채권 매도 체결 이익",
    "JT-2123": "채권 매도 체결 손실", "JT-2124": "마감 후 채권 매수 체결", "JT-2125": "마감 후 채권 매도 체결 이익",
    "JT-2126": "마감 후 채권 매도 체결 손실", "JT-2201": "FVOCI 매수 체결", "JT-2202": "FVOCI 매도 체결 이익", "JT-2203": "FVOCI 매도 체결 손실",
    "JT-2204": "FVOCI 마감 후 매수 체결", "JT-2205": "FVOCI 마감 후 매도 체결 이익", "JT-2206": "FVOCI 마감 후 매도 체결 손실",
    "JT-2221": "FVOCI 채권 매수 체결", "JT-2222": "FVOCI 채권 매도 체결 이익", "JT-2223": "FVOCI 채권 매도 체결 손실",
    "JT-2321": "상각후원가 채권 매수 체결", "JT-2322": "상각후원가 채권 매도 체결 이익", "JT-2323": "상각후원가 채권 매도 체결 손실",
    # 3 결제
    "JT-3001": "매수 결제", "JT-3002": "매도 결제",
    # 4 평가
    "JT-4001": "평가 환입", "JT-4021": "채권 평가 환입", "JT-4101": "평가 이익", "JT-4102": "평가 손실", "JT-4121": "채권 평가 이익",
    "JT-4122": "채권 평가 손실", "JT-4201": "FVOCI 평가 이익", "JT-4202": "FVOCI 평가 손실", "JT-4221": "FVOCI 채권 평가 이익",
    "JT-4222": "FVOCI 채권 평가 손실",
    "JT-4141": "MMF 기준가 평가",
    # 5 이자·상각·상환
    "JT-5021": "채권 이자 발생", "JT-5022": "채권 이자 발생 환입", "JT-5023": "채권 이자 지급", "JT-5121": "채권 만기 상환 이익",
    "JT-5122": "채권 만기 상환 손실", "JT-5221": "FVOCI 채권 할인 상각", "JT-5222": "FVOCI 채권 할증 상각",
    "JT-5223": "FVOCI 채권 만기 상환 이익", "JT-5224": "FVOCI 채권 만기 상환 손실", "JT-5321": "상각후원가 채권 할인 상각",
    "JT-5322": "상각후원가 채권 할증 상각", "JT-5323": "상각후원가 채권 만기 상환 이익", "JT-5324": "상각후원가 채권 만기 상환 손실",
    "JT-5041": "단기금융 이자 발생", "JT-5042": "단기금융 상환", "JT-5043": "MMF 환매",
    # 6 권리
    "JT-6001": "배당 인식", "JT-6002": "배당 입금", "JT-6003": "배당 인식 취소", "JT-6004": "분배금 인식", "JT-6005": "분배금 입금",
    "JT-6006": "분배금 인식 취소", "JT-6101": "병합 장부금액 내보냄", "JT-6102": "병합 장부금액 받음", "JT-6201": "FVOCI 병합 장부금액 내보냄",
    "JT-6202": "FVOCI 병합 장부금액 받음",
    # 7 정정·조정
    "JT-7001": "예탁금 이용료 조정", "JT-7002": "수수료 차이 조정", "JT-7003": "거래세 차이 조정", "JT-7004": "배당금 차이 조정",
    "JT-7005": "원천징수 차이 조정", "JT-7006": "기타 조정", "JT-7007": "수동 조정 취소", "JT-7101": "장부금액 증액 정정",
    "JT-7102": "장부금액 감액 정정", "JT-7201": "FVOCI 장부금액 증액 정정", "JT-7202": "FVOCI 장부금액 감액 정정",
}


def D(account, amount, rule=""):
    return TemplateLine("D", account, amount, rule)


def C(account, amount, rule=""):
    return TemplateLine("C", account, amount, rule)


A = Account
TEMPLATES: tuple[JournalTemplate, ...] = (
    JournalTemplate("JT-1001", "DepositEvent", "DEPOSIT", "투자원금 입금", (
        D(A.CASH, "입금액"),
        C(A.CONTRIBUTED_CAPITAL, "입금액")),
        "좌수는 직전 기준가로 늘어나요 (R-61)"),
    JournalTemplate("JT-1101", "OpeningPositionEvent", "OPENING", "기초 보유 등록", (
        D(A.FVPL_STOCK, "장부금액"),
        C(A.CONTRIBUTED_CAPITAL, "장부금액")),
        "이미 들고 있던 종목을 장부에 올릴 때 한 번"),
    JournalTemplate("JT-2101", "ExecutionEvent", "EXECUTION", "매수 체결", (
        D(A.FVPL_STOCK, "체결금액 (수량 × 체결단가)", "R-31"),
        D(A.COMMISSION, "수수료"),
        C(A.BUY_PAYABLE, "체결금액 + 수수료", "R-51")),
        "결제일(T+2)에 예수금에서 나가요 (JT-3001)"),
    JournalTemplate("JT-2102", "ExecutionEvent", "EXECUTION", "매도 체결, 이익", (
        D(A.SELL_RECEIVABLE, "체결금액 − 수수료 − 세금", "R-14"),
        D(A.COMMISSION, "수수료"),
        D(A.TAXES, "거래세 + 농특세"),
        C(A.FVPL_STOCK, "매도원가 (이동평균)", "R-32·33"),
        C(A.TRADING_GAIN, "체결금액 − 매도원가", "R-34·53")),
        "결제일에 예수금으로 들어와요 (JT-3002)"),
    JournalTemplate("JT-2103", "ExecutionEvent", "EXECUTION", "매도 체결, 손실", (
        D(A.SELL_RECEIVABLE, "체결금액 − 수수료 − 세금", "R-14"),
        D(A.COMMISSION, "수수료"),
        D(A.TAXES, "거래세 + 농특세"),
        D(A.TRADING_LOSS, "매도원가 − 체결금액", "R-34·53"),
        C(A.FVPL_STOCK, "매도원가 (이동평균)", "R-32·33")),
        "결제일에 예수금으로 들어와요 (JT-3002)"),
    JournalTemplate("JT-3001", "SettlementEvent", "SETTLEMENT", "매수 결제", (
        D(A.BUY_PAYABLE, "체결 때 잡은 미지급금", "R-52"),
        C(A.CASH, "체결 때 잡은 미지급금", "R-52"))),
    JournalTemplate("JT-3002", "SettlementEvent", "SETTLEMENT", "매도 결제", (
        D(A.CASH, "체결 때 잡은 미수금", "R-54"),
        C(A.SELL_RECEIVABLE, "체결 때 잡은 미수금", "R-54"))),
    JournalTemplate("JT-4001", "RevaluationEvent", "VALUATION_REVERSAL", "직전 평가가 있을 때 먼저", (
        D(None, "직전 평가 전표의 대변 줄 그대로"),
        C(None, "직전 평가 전표의 차변 줄 그대로")),
        "평가는 매일 새로 해요: 어제 평가를 되돌린 뒤 오늘 평가를 잡아요"),
    JournalTemplate("JT-4101", "RevaluationEvent", "VALUATION", "평가이익 (합계가 0보다 클 때)", (
        D(A.FVPL_VALUATION, "Σ(보유수량 × 종가 − 장부금액)"),
        C(A.VALUATION_GAIN, "Σ(보유수량 × 종가 − 장부금액)")),
        "종목별이 아니라 계좌 합계로 한 전표"),
    JournalTemplate("JT-4102", "RevaluationEvent", "VALUATION", "평가손실 (합계가 0보다 작을 때)", (
        D(A.VALUATION_LOSS, "Σ(장부금액 − 보유수량 × 종가)"),
        C(A.FVPL_VALUATION, "Σ(장부금액 − 보유수량 × 종가)")),
        "종목별이 아니라 계좌 합계로 한 전표"),
    JournalTemplate("JT-7101", "CostCorrectionEvent", "COST_CORRECTION", "장부금액을 올릴 때", (
        D(A.FVPL_STOCK, "정정 금액", "R-32"),
        C(A.TRADING_GAIN, "정정 금액", "R-32")),
        "옛 규칙(v1)으로 잡은 매도원가가 새 규칙(v2)보다 컸던 만큼"),
    JournalTemplate("JT-7102", "CostCorrectionEvent", "COST_CORRECTION", "장부금액을 내릴 때", (
        D(A.TRADING_LOSS, "정정 금액", "R-32"),
        C(A.FVPL_STOCK, "정정 금액", "R-32")),
        "옛 규칙(v1)으로 잡은 매도원가가 새 규칙(v2)보다 작았던 만큼 (예: 12/1 069500 1원)"),
)


# 지연 체결(R-78): 마감한 날의 체결은 그날 장부에 넣을 수 없어 다음 영업일을 회계일로 잡아요. 줄은 체결 모형과 같아요.
TEMPLATES += tuple(
    JournalTemplate(code, "LateExecutionEvent", "LATE_EXECUTION", f"{t.case}, 마감한 날의 체결", t.lines,
                    f"줄은 {t.code}와 같고 회계일만 다음 영업일이에요 (R-78)")
    for code, t in zip(("JT-2104", "JT-2105", "JT-2106"), (t for t in TEMPLATES if t.kind == "EXECUTION")))


# 현금배당(R-57, R-23): 기준일에 미수배당금을 잡고, 들어온 날 지운다. 지급 전에 권리가 취소되면 되돌린다.
TEMPLATES += (
    JournalTemplate("JT-6001", "DividendAccrualEvent", "DIVIDEND_ACCRUAL", "배당 기준일 (권리 확정)", (
        D(A.DIVIDEND_RECEIVABLE, "기준일까지 결제된 보유수량 × 주당 배당금", "R-57"),
        C(A.DIVIDEND_INCOME, "기준일까지 결제된 보유수량 × 주당 배당금", "R-57")),
        "돈이 들어오기 전에 수익으로 잡아요", asset="STOCK"),
    JournalTemplate("JT-6002", "DividendPaymentEvent", "DIVIDEND", "배당 입금", (
        D(A.CASH, "세전 배당금 − 원천징수"),
        D(A.PREPAID_TAX, "원천징수 세액 (선납세금, 계정과목표 v2)", "R-23"),
        C(A.DIVIDEND_RECEIVABLE, "기준일에 잡은 미수배당금", "R-57"),
        C(A.DIVIDEND_INCOME, "더 받은 만큼 (세전 배당금 − 미수배당금)"),
        D(A.DIVIDEND_INCOME, "덜 받은 만큼 (미수배당금 − 세전 배당금)")),
        "기준일에 잡은 금액과 다르면 배당수익이 차이만큼 움직여요", asset="STOCK"),
    JournalTemplate("JT-6003", "DividendCancelEvent", "DIVIDEND_CANCEL", "지급 전 권리 취소", (
        D(A.DIVIDEND_INCOME, "기준일에 잡은 미수배당금"),
        C(A.DIVIDEND_RECEIVABLE, "기준일에 잡은 미수배당금")),
        "JT-6001을 그대로 되돌려요", asset="STOCK"),
)


# 출금과 계좌 간 대체(R-56, R-65): 투자원금이 들고 나요. 대체는 보낸 계좌의 출금과 받은 계좌의 입금이 한 쌍이에요.
TEMPLATES += (
    JournalTemplate("JT-1002", "WithdrawalEvent", "WITHDRAWAL", "투자원금 출금", (
        D(A.CONTRIBUTED_CAPITAL, "출금액", "R-56"),
        C(A.CASH, "출금액", "R-56")),
        "좌수는 직전 기준가로 줄어요 (R-61)"),
    JournalTemplate("JT-1003", "TransferInEvent", "TRANSFER_IN", "다른 계좌에서 받음", (
        D(A.CASH, "대체 금액", "R-65"),
        C(A.CONTRIBUTED_CAPITAL, "대체 금액", "R-65")),
        "보낸 계좌의 JT-1004과 같은 대체 번호로 짝을 이뤄요"),
    JournalTemplate("JT-1004", "TransferOutEvent", "TRANSFER_OUT", "다른 계좌로 보냄", (
        D(A.CONTRIBUTED_CAPITAL, "대체 금액", "R-65"),
        C(A.CASH, "대체 금액", "R-65")),
        "받은 계좌의 JT-1003과 같은 대체 번호로 짝을 이뤄요"),
)


# 수동 조정(R-66): 사유가 상대 계정을 정해요(ledger.ADJUSTMENT_ACCOUNTS). 예수금이 늘면 위 세 줄, 줄면 아래 두 줄이에요.
ADJUSTMENT_REASON_NAMES = {"INTEREST": "예탁금 이용료", "FEE": "수수료 차이", "TAX": "거래세 차이",
                           "DIVIDEND": "배당금 차이", "WITHHOLDING": "원천징수 차이", "OTHER": "기타"}


def _adjustment_templates() -> tuple[JournalTemplate, ...]:
    from .ledger import ADJUSTMENT_ACCOUNTS
    out = []
    for n, (reason, (income, expense)) in enumerate(ADJUSTMENT_ACCOUNTS.items()):
        lines = []
        if income is not None:
            lines += [D(A.CASH, "+ 조정 금액 − 원천징수", "R-66"), D(A.PREPAID_TAX, "+ 원천징수 (선납세금)"),
                      C(income, "+ 조정 금액", "R-66")]
        if expense is not None:
            lines += [D(expense, "− 조정 금액", "R-66"), C(A.CASH, "− 조정 금액", "R-66")]
        out.append(JournalTemplate(f"JT-{7001 + n}", "AdjustmentEvent", "ADJUSTMENT",
                                   f"사유 {ADJUSTMENT_REASON_NAMES.get(reason, reason)}", tuple(lines),
                                   "+는 예수금이 늘 때, −는 줄 때. 메모가 있어야 하고 대사 불일치를 가리킬 수 있어요"))
    return tuple(out)


TEMPLATES += _adjustment_templates()
TEMPLATES += (
    JournalTemplate("JT-7007", "AdjustmentCancelEvent", "ADJUSTMENT_CANCEL", "조정 취소", (
        D(None, "조정 전표의 대변 줄 그대로"),
        C(None, "조정 전표의 차변 줄 그대로")),
        "조정은 고치지 않고 반대 전표로 되돌려요 (R-04)"),
)


# FVOCI 장부(R-120, 12/2): 장부 배분 계좌의 FVOCI 장부 분개. 계좌 원장은 쓰지 않고 장부별 원장과 ERP 전표(장부 단위)만 써요.
# 매수 수수료는 취득원가에 넣고, 체결금액(공정가치)과 장부금액의 차이는 기타포괄손익에 잡았다가 같은 전표에서 이익잉여금으로
# 옮겨요. 매도 수수료·거래세는 공정가치 변동이 아니라서 FVPL 장부와 같이 당기손익(5030·5040)이에요 (2026-12-05).
TEMPLATES += (
    JournalTemplate("JT-2201", "ExecutionEvent", "EXECUTION", "FVOCI 장부 매수 체결", (
        D(A.FVOCI_STOCK, "체결금액 + 수수료 (수수료는 원가)", "R-120"),
        C(A.BUY_PAYABLE, "체결금액 + 수수료", "R-51")),
        "장부 배분 계좌의 FVOCI 장부 몫. 결제는 JT-3001"),
    JournalTemplate("JT-2202", "ExecutionEvent", "EXECUTION", "FVOCI 장부 매도 체결, 처분이익", (
        D(A.SELL_RECEIVABLE, "체결금액 − 수수료 − 세금", "R-14"),
        D(A.COMMISSION, "수수료"),
        D(A.TAXES, "거래세 + 농특세"),
        C(A.FVOCI_STOCK, "매도원가 (이동평균)", "R-32·33"),
        C(A.FVOCI_OCI, "체결금액 − 매도원가", "R-120"),
        D(A.FVOCI_OCI, "체결금액 − 매도원가 (이익잉여금으로)", "R-120"),
        C(A.FVOCI_RETAINED, "체결금액 − 매도원가", "R-120")),
        "재순환 없음: 처분손익은 당기손익이 아니라 이익잉여금으로 가요. 매도 수수료·세금만 당기손익이에요"),
    JournalTemplate("JT-2203", "ExecutionEvent", "EXECUTION", "FVOCI 장부 매도 체결, 처분손실", (
        D(A.SELL_RECEIVABLE, "체결금액 − 수수료 − 세금", "R-14"),
        D(A.COMMISSION, "수수료"),
        D(A.TAXES, "거래세 + 농특세"),
        D(A.FVOCI_OCI, "매도원가 − 체결금액", "R-120"),
        C(A.FVOCI_STOCK, "매도원가 (이동평균)", "R-32·33"),
        C(A.FVOCI_OCI, "매도원가 − 체결금액 (이익잉여금으로)", "R-120"),
        D(A.FVOCI_RETAINED, "매도원가 − 체결금액", "R-120")),
        "재순환 없음: 처분손익은 당기손익이 아니라 이익잉여금으로 가요. 매도 수수료·세금만 당기손익이에요"),
    JournalTemplate("JT-4201", "RevaluationEvent", "VALUATION", "FVOCI 장부 평가이익", (
        D(A.FVOCI_VALUATION, "Σ(보유수량 × 종가 − 장부금액)", "R-120"),
        C(A.FVOCI_OCI, "Σ(보유수량 × 종가 − 장부금액)", "R-120")),
        "장부 합계로 한 전표. 되돌릴 때는 JT-4001"),
    JournalTemplate("JT-4202", "RevaluationEvent", "VALUATION", "FVOCI 장부 평가손실", (
        D(A.FVOCI_OCI, "Σ(장부금액 − 보유수량 × 종가)", "R-120"),
        C(A.FVOCI_VALUATION, "Σ(장부금액 − 보유수량 × 종가)", "R-120")),
        "장부 합계로 한 전표. 손상은 인식하지 않아요(지분상품)"),
    JournalTemplate("JT-7201", "CostCorrectionEvent", "COST_CORRECTION", "FVOCI 장부 장부금액을 올릴 때", (
        D(A.FVOCI_STOCK, "정정 금액", "R-32"),
        C(A.FVOCI_RETAINED, "정정 금액", "R-32")),
        "정정을 받은 장부가 FVOCI일 때"),
    JournalTemplate("JT-7202", "CostCorrectionEvent", "COST_CORRECTION", "FVOCI 장부 장부금액을 내릴 때", (
        D(A.FVOCI_RETAINED, "정정 금액", "R-32"),
        C(A.FVOCI_STOCK, "정정 금액", "R-32")),
        "정정을 받은 장부가 FVOCI일 때"),
)


# ETF 분배금(계정과목표 v2, `Ledger.income_account`): 배당과 같은 흐름이고 수익 계정만 분배금수익 4050이에요.
_DIVIDENDS = [t for t in TEMPLATES if t.code in ("JT-6001", "JT-6002", "JT-6003")]
TEMPLATES += tuple(
    JournalTemplate(code, t.event_type, t.kind, case, tuple(
        TemplateLine(ln.side, A.DISTRIBUTION_INCOME if ln.account is A.DIVIDEND_INCOME else ln.account,
                     ln.amount.replace("주당 배당금", "주당 분배금").replace("세전 배당금", "세전 분배금"), ln.rule)
        for ln in t.lines),
        f"{t.code}와 같고 수익 계정만 분배금수익 4050이에요", asset="ETF")
    for code, case, t in zip(("JT-6004", "JT-6005", "JT-6006"), ("분배금 기준일 (권리 확정)", "분배금 입금", "분배금 지급 전 권리 취소"),
                             _DIVIDENDS))


# FVOCI 장부의 마감 후 체결 (R-78·R-120, v1.79): 장부 전표도 계좌 전표처럼 열린 날의 '마감 후 체결'이에요.
TEMPLATES += tuple(
    JournalTemplate(code, "LateExecutionEvent", "LATE_EXECUTION", f"{t.case}, 마감한 날의 체결", t.lines,
                    f"줄은 {t.code}와 같고 회계일만 다음 영업일이에요 (R-78)")
    for code, t in zip(("JT-2204", "JT-2205", "JT-2206"), (t for t in TEMPLATES if t.code in ("JT-2201", "JT-2202", "JT-2203"))))


# 장부 간 자금 대체 (R-120 v1.85): 계좌 원장은 그대로이고 장부별 원장에만 두 전표, 보내는 장부와 받는 장부.
TEMPLATES += (
    JournalTemplate("JT-1005", "BookCashMoveEvent", "BOOK_CASH_MOVE", "보내는 장부", (
        D(A.CONTRIBUTED_CAPITAL, "옮긴 금액", "R-120"),
        C(A.CASH, "옮긴 금액", "R-120")),
        "같은 대체 번호의 JT-1006과 한 쌍, 계좌 전표는 없어요"),
    JournalTemplate("JT-1006", "BookCashMoveEvent", "BOOK_CASH_MOVE", "받는 장부", (
        D(A.CASH, "옮긴 금액", "R-120"),
        C(A.CONTRIBUTED_CAPITAL, "옮긴 금액", "R-120")),
        "같은 대체 번호의 JT-1005와 한 쌍"),
)

# 병합 장부금액 대체 (R-126 v1.97): 병합으로 0주가 된 장부의 장부금액을 주식이 남은 장부로. 계좌 원장은 그대로이고
# 장부별 원장에만 두 전표. 보내는 장부와 받는 장부의 보유 목적이 다를 수 있어 목적마다 따로 둬요.
TEMPLATES += (
    JournalTemplate("JT-6101", "ShareChangeEvent", "BOOK_COST_MOVE", "0주가 된 장부", (
        D(A.CONTRIBUTED_CAPITAL, "남아 있던 장부금액", "R-126"),
        C(A.FVPL_STOCK, "남아 있던 장부금액", "R-126")),
        "받는 장부의 JT-6102(FVOCI 장부면 JT-6202)와 한 쌍, 계좌 전표는 없어요"),
    JournalTemplate("JT-6102", "ShareChangeEvent", "BOOK_COST_MOVE", "주식이 남은 장부", (
        D(A.FVPL_STOCK, "받은 장부금액", "R-126"),
        C(A.CONTRIBUTED_CAPITAL, "받은 장부금액", "R-126")),
        "보내는 장부의 JT-6101(FVOCI 장부면 JT-6201)와 한 쌍"),
    JournalTemplate("JT-6201", "ShareChangeEvent", "BOOK_COST_MOVE", "0주가 된 FVOCI 장부", (
        D(A.CONTRIBUTED_CAPITAL, "남아 있던 장부금액", "R-126"),
        C(A.FVOCI_STOCK, "남아 있던 장부금액", "R-126")),
        "받는 장부의 JT-6202(FVPL 장부면 JT-6102)과 한 쌍"),
    JournalTemplate("JT-6202", "ShareChangeEvent", "BOOK_COST_MOVE", "주식이 남은 FVOCI 장부", (
        D(A.FVOCI_STOCK, "받은 장부금액", "R-126"),
        C(A.CONTRIBUTED_CAPITAL, "받은 장부금액", "R-126")),
        "보내는 장부의 JT-6201(FVPL 장부면 JT-6101)과 한 쌍"),
)


# 채권 원장, FVPL (R-135~R-139, v1.100). 계좌 원장의 전표예요. 가격에 경과이자가 들어 있어 체결금액을 채무증권(경과이자를
# 뺀 금액)과 미수수익으로 나눠요. AC·FVOCI 장부의 모형은 보유 목적별 장부 원장과 함께 더해요.
_BOND_BUY = (
    D(A.FVPL_BOND, "체결금액 − 경과이자", "R-135"),
    D(A.ACCRUED_INTEREST, "경과이자 (직전 이자지급일부터 결제일 전날까지)", "R-135"),
    D(A.COMMISSION, "수수료"),
    C(A.BUY_PAYABLE, "체결금액 + 수수료", "R-135"))
_BOND_SELL = (
    D(A.SELL_RECEIVABLE, "체결금액 − 수수료 − 원천징수", "R-135"),
    D(A.COMMISSION, "수수료"),
    D(A.PREPAID_TAX, "보유기간 이자의 원천징수세액", "R-137"),
    C(A.FVPL_BOND, "매도원가 (이동평균)", "R-135"),
    C(A.ACCRUED_INTEREST, "판 액면만큼의 미수수익", "R-136"),
    C(A.INTEREST_INCOME, "경과이자 − 판 미수수익 (아직 잡지 않은 이자)", "R-136"),
    D(A.INTEREST_INCOME, "판 미수수익 − 경과이자 (하루 먼저 잡은 이자)", "R-136"))
_BOND_GAIN = (C(A.BOND_GAIN, "(체결금액 − 경과이자) − 매도원가", "R-135"),)
_BOND_LOSS = (D(A.BOND_LOSS, "매도원가 − (체결금액 − 경과이자)", "R-135"),)
TEMPLATES += (
    JournalTemplate("JT-2121", "BondExecutionEvent", "EXECUTION", "채권 매수 체결", _BOND_BUY,
                    "수량은 액면, 가격은 액면 1만원당. 당일 결제라 같은 날 JT-3001으로 예치금에서 나가요", asset="BOND"),
    JournalTemplate("JT-2122", "BondExecutionEvent", "EXECUTION", "채권 매도 체결, 이익", _BOND_SELL + _BOND_GAIN,
                    "채권은 거래세가 없어요. 같은 날 JT-3002로 예치금에 들어와요", asset="BOND"),
    JournalTemplate("JT-2123", "BondExecutionEvent", "EXECUTION", "채권 매도 체결, 손실", _BOND_SELL + _BOND_LOSS,
                    "JT-2122와 같고 처분손익만 손실이에요", asset="BOND"),
    JournalTemplate("JT-2124", "BondExecutionEvent", "LATE_EXECUTION", "채권 매수 체결, 마감한 날의 체결", _BOND_BUY,
                    "줄은 JT-2121과 같고 회계일만 다음 영업일이에요 (R-78)", asset="BOND"),
    JournalTemplate("JT-2125", "BondExecutionEvent", "LATE_EXECUTION", "채권 매도 체결 이익, 마감한 날의 체결",
                    _BOND_SELL + _BOND_GAIN, "줄은 JT-2122와 같고 회계일만 다음 영업일이에요 (R-78)", asset="BOND"),
    JournalTemplate("JT-2126", "BondExecutionEvent", "LATE_EXECUTION", "채권 매도 체결 손실, 마감한 날의 체결",
                    _BOND_SELL + _BOND_LOSS, "줄은 JT-2123과 같고 회계일만 다음 영업일이에요 (R-78)", asset="BOND"),
    JournalTemplate("JT-5021", "BondAccrualEvent", "INTEREST_ACCRUAL", "이자 발생", (
        D(A.ACCRUED_INTEREST, "그날까지의 누적 이자 − 이미 잡은 미수수익", "R-136"),
        C(A.INTEREST_INCOME, "같은 금액", "R-136")),
        "누적 목표에서 이미 잡은 금액을 빼서 끝수가 쌓이지 않아요", asset="BOND"),
    JournalTemplate("JT-5022", "BondAccrualEvent", "INTEREST_ACCRUAL", "이자 발생, 누적 목표가 줄었을 때", (
        D(A.INTEREST_INCOME, "이미 잡은 미수수익 − 그날까지의 누적 이자", "R-136"),
        C(A.ACCRUED_INTEREST, "같은 금액", "R-136")),
        "일부 매도 뒤 절사 끝수를 맞출 때처럼 드문 경우예요", asset="BOND"),
    JournalTemplate("JT-5023", "BondCouponEvent", "COUPON", "이자 지급", (
        D(A.CASH, "이표 이자 − 원천징수세액", "R-137"),
        D(A.PREPAID_TAX, "원천징수세액 (법인세 14% + 지방소득세 1.4%, 보유기간 이자분)", "R-137"),
        C(A.ACCRUED_INTEREST, "그 이자 기간에 잡아 둔 미수수익", "R-137"),
        C(A.INTEREST_INCOME, "받은 이자가 미수수익보다 많은 만큼", "R-137"),
        D(A.INTEREST_INCOME, "받은 이자가 미수수익보다 적은 만큼", "R-137")),
        "이자는 받은 금액을 따라가요", asset="BOND"),
    JournalTemplate("JT-5121", "BondRedemptionEvent", "REDEMPTION", "만기 상환, 이익", (
        D(A.CASH, "상환 원금", "R-138"),
        C(A.FVPL_BOND, "남은 장부금액 전부", "R-138"),
        C(A.BOND_GAIN, "상환 원금 − 장부금액", "R-138")),
        "마지막 이자(JT-5023)를 먼저 기록해요", asset="BOND"),
    JournalTemplate("JT-5122", "BondRedemptionEvent", "REDEMPTION", "만기 상환, 손실", (
        D(A.CASH, "상환 원금", "R-138"),
        D(A.BOND_LOSS, "장부금액 − 상환 원금", "R-138"),
        C(A.FVPL_BOND, "남은 장부금액 전부", "R-138")),
        "액면보다 비싸게 산 채권을 만기까지 들고 있을 때", asset="BOND"),
    JournalTemplate("JT-4021", "RevaluationEvent", "BOND_VALUATION_REVERSAL", "직전 채권 평가 전표 환입", (
        TemplateLine("D", None, "직전 채권 평가 전표의 대변 금액"),
        TemplateLine("C", None, "직전 채권 평가 전표의 차변 금액")),
        "평가는 매일 되돌리고 다시 잡아요 (R-55와 같은 방식)", asset="BOND"),
    JournalTemplate("JT-4121", "RevaluationEvent", "BOND_VALUATION", "채권 평가이익 (합계가 0보다 클 때)", (
        D(A.FVPL_BOND_VALUATION, "Σ(액면 × 가격 ÷ 10,000 − 미수수익 − 장부금액)", "R-139"),
        C(A.VALUATION_GAIN, "같은 금액", "R-139")),
        "가격에 든 경과이자는 미수수익으로 이미 잡혀 있어 빼요", asset="BOND"),
    JournalTemplate("JT-4122", "RevaluationEvent", "BOND_VALUATION", "채권 평가손실 (합계가 0보다 작을 때)", (
        D(A.VALUATION_LOSS, "Σ(장부금액 + 미수수익 − 액면 × 가격 ÷ 10,000)", "R-139"),
        C(A.FVPL_BOND_VALUATION, "같은 금액", "R-139")),
        asset="BOND"),
)


def template_of(e: JournalEntry) -> JournalTemplate | None:
    """The template a journal entry fits, or None (the ledger made an entry this table does not describe)."""
    return next((t for t in TEMPLATES if t.fits(e)), None)


# ---------- 법인 계정 매핑 (R-109) ----------
# 전표 줄 하나는 (모형 코드, 차대, MiniSTP 계정)으로 자리가 정해져요. 한 모형 안에서 이 셋이 겹치는 줄은 없어요(시험이 확인).

# 평가 환입·조정 취소: 되돌리는 원 전표의 줄을 차대만 바꿔 쓰므로 법인 계정도 원 전표를 따라요.

# 채권 원장, 상각후원가(AC)·FVOCI 장부 (R-144~R-146, v1.104). 장부별 원장의 전표예요(계좌 원장은 FVPL로만 기록).
# 매수 수수료는 원가에 넣고, 이자수익은 유효이자율로 잡아요: 표면이자(JT-5021)와의 차이가 상각이에요.
def _eir_buy(asset):
    return (D(asset, "체결금액 − 경과이자 + 수수료 (수수료는 원가)", "R-144"),
            D(A.ACCRUED_INTEREST, "경과이자 (직전 이자지급일부터 결제일 전날까지)", "R-135"),
            C(A.BUY_PAYABLE, "체결금액 + 수수료", "R-135"))


def _eir_sell(asset):
    return tuple(replace(ln, account=asset, amount="판 액면만큼의 상각후원가") if ln.account is A.FVPL_BOND else ln
                 for ln in _BOND_SELL)


def _eir_templates(first: int, asset, name: str) -> tuple:
    gain = (C(A.BOND_GAIN, "(체결금액 − 경과이자) − 상각후원가", "R-144"),)
    loss = (D(A.BOND_LOSS, "상각후원가 − (체결금액 − 경과이자)", "R-144"),)
    return (
        JournalTemplate(f"JT-{first}", "BondExecutionEvent", "EXECUTION", f"{name} 채권 매수 체결", _eir_buy(asset),
                        "매수 수수료를 원가에 넣어 유효이자율에 반영해요", asset="BOND"),
        JournalTemplate(f"JT-{first + 1}", "BondExecutionEvent", "EXECUTION", f"{name} 채권 매도 체결, 이익",
                        _eir_sell(asset) + gain, "처분손익은 체결금액과 상각후원가의 차이고 당기손익이에요", asset="BOND"),
        JournalTemplate(f"JT-{first + 2}", "BondExecutionEvent", "EXECUTION", f"{name} 채권 매도 체결, 손실",
                        _eir_sell(asset) + loss, f"JT-{first + 1}과 같고 처분손익만 손실이에요", asset="BOND"),
    )


def _amortization(code: int, asset, name: str) -> tuple:
    return (
        JournalTemplate(f"JT-{code}", "BondAccrualEvent", "BOND_AMORTIZATION", f"{name} 채권 상각, 할인 취득", (
            D(asset, "유효이자 수익의 누적 목표 − 표면이자 − 이미 상각한 금액", "R-145"),
            C(A.INTEREST_INCOME, "같은 금액", "R-145")),
            "액면보다 싸게 산 채권: 장부금액이 만기까지 액면으로 올라가요", asset="BOND"),
        JournalTemplate(f"JT-{code + 1}", "BondAccrualEvent", "BOND_AMORTIZATION", f"{name} 채권 상각, 할증 취득", (
            D(A.INTEREST_INCOME, "표면이자 − 유효이자 수익의 누적 목표 − 이미 상각한 금액", "R-145"),
            C(asset, "같은 금액", "R-145")),
            "액면보다 비싸게 산 채권: 장부금액이 만기까지 액면으로 내려가요", asset="BOND"),
    )


def _eir_redemption(code: int, asset, name: str) -> tuple:
    return (
        JournalTemplate(f"JT-{code}", "BondRedemptionEvent", "REDEMPTION", f"{name} 채권 만기 상환, 이익", (
            D(A.CASH, "상환 원금", "R-138"),
            C(asset, "남은 장부금액 전부", "R-138"),
            C(A.BOND_GAIN, "상환 원금 − 장부금액", "R-138")),
            "만기까지 상각하면 장부금액이 액면이라 손익은 끝수뿐이에요", asset="BOND"),
        JournalTemplate(f"JT-{code + 1}", "BondRedemptionEvent", "REDEMPTION", f"{name} 채권 만기 상환, 손실", (
            D(A.CASH, "상환 원금", "R-138"),
            D(A.BOND_LOSS, "장부금액 − 상환 원금", "R-138"),
            C(asset, "남은 장부금액 전부", "R-138")),
            asset="BOND"),
    )


TEMPLATES += (
    *_eir_templates(2321, A.AC_BOND, "상각후원가"),
    *_eir_templates(2221, A.FVOCI_BOND, "FVOCI"),
    *_amortization(5321, A.AC_BOND, "상각후원가"),
    *_amortization(5221, A.FVOCI_BOND, "FVOCI"),
    *_eir_redemption(5323, A.AC_BOND, "상각후원가"),
    *_eir_redemption(5223, A.FVOCI_BOND, "FVOCI"),
    JournalTemplate("JT-4221", "RevaluationEvent", "BOND_VALUATION", "FVOCI 채권 평가이익 (합계가 0보다 클 때)", (
        D(A.FVOCI_BOND_VALUATION, "Σ(액면 × 가격 ÷ 10,000 − 미수수익 − 상각후원가)", "R-146"),
        C(A.FVOCI_BOND_OCI, "같은 금액", "R-146")),
        "기타포괄손익이에요. 다음 평가 때 되돌리니 판 채권의 몫은 그때 빠져요(처분손익은 당기손익)", asset="BOND"),
    JournalTemplate("JT-4222", "RevaluationEvent", "BOND_VALUATION", "FVOCI 채권 평가손실 (합계가 0보다 작을 때)", (
        D(A.FVOCI_BOND_OCI, "Σ(상각후원가 + 미수수익 − 액면 × 가격 ÷ 10,000)", "R-146"),
        C(A.FVOCI_BOND_VALUATION, "같은 금액", "R-146")),
        asset="BOND"),
)

# 단기금융 (R-164): RP·발행어음·CP 계약. 상각후원가라 평가는 없고, 보유 목적과 무관(장부는 계좌의 기본 장부)해요.
TEMPLATES += (
    JournalTemplate("JT-1041", "TermPlacementEvent", "TERM_PLACEMENT", "단기금융 가입·추가 입금", (
        D(A.TERM_DEPOSIT, "가입 금액 (할인 상품은 매입금액)", "R-164"),
        C(A.CASH, "같은 금액", "R-164")),
        "증권사 화면·지점에서 가입한 것을 등록하는 순간 전표가 돼요"),
    JournalTemplate("JT-5041", "TermAccrualEvent", "TERM_ACCRUAL", "단기금융 이자 발생", (
        D(A.ACCRUED_INTEREST, "그날까지의 누적 이자 − 이미 잡은 미수수익 (원금 × 이율 × 날수 ÷ 365, 할인 상품은 할인액을 날수로)", "R-164"),
        C(A.INTEREST_INCOME, "같은 금액", "R-164")),
        "계약마다 한 전표. 일 마감이 그날까지 잡아요"),
    JournalTemplate("JT-5042", "TermRedemptionEvent", "TERM_REDEMPTION", "단기금융 상환·해지·이자 수령", (
        D(A.CASH, "돌려받은 원금 + 이자 − 원천징수세액", "R-164"),
        D(A.PREPAID_TAX, "원천징수세액 (기본 법인세 14% + 지방소득세 1.4%)", "R-164"),
        C(A.TERM_DEPOSIT, "돌려받은 원금", "R-164"),
        C(A.ACCRUED_INTEREST, "잡아 둔 미수수익 (계약이 끝나면 전부)", "R-164"),
        C(A.INTEREST_INCOME, "받은 이자가 미수수익보다 많은 만큼", "R-164"),
        D(A.INTEREST_INCOME, "받은 이자가 미수수익보다 적은 만큼 (중도 해지)", "R-164")),
        "이자는 받은 금액을 따라가요"),
    # R-167 MMF: 좌수·기준가로 평가해요(FVPL). 가입은 JT-1041 그대로예요.
    JournalTemplate("JT-4141", "TermPriceEvent", "TERM_VALUATION", "MMF 기준가 평가", (
        D(A.TERM_VALUATION, "평가금액(좌수 × 기준가 ÷ 1,000) − 장부금액, 오를 때", "R-167"),
        C(A.VALUATION_GAIN, "같은 금액", "R-167"),
        D(A.VALUATION_LOSS, "장부금액 − 평가금액, 내릴 때", "R-167"),
        C(A.TERM_VALUATION, "같은 금액", "R-167")),
        "기준가를 넣을 때마다 그 차이만 잡아요(환입 없이 누적)"),
    JournalTemplate("JT-5043", "TermRedemptionEvent", "TERM_REDEMPTION", "MMF 환매", (
        D(A.CASH, "환매 대금 − 원천징수세액", "R-167"),
        D(A.PREPAID_TAX, "원천징수세액 (환매 이익에 법인세 14% + 지방소득세 1.4% 추정)", "R-167"),
        C(A.TERM_DEPOSIT, "환매 좌수의 매입원가 (좌수 비율)", "R-167"),
        C(A.TERM_VALUATION, "환매 좌수의 평가조정 (좌수 비율, 이익일 때)", "R-167"),
        D(A.TERM_VALUATION, "환매 좌수의 평가조정 (손실일 때)", "R-167"),
        C(A.DISTRIBUTION_INCOME, "환매 대금 − 매입원가 − 평가조정, 남을 때", "R-167"),
        D(A.DISTRIBUTION_INCOME, "모자랄 때", "R-167")),
        "이미 평가로 잡은 몫은 평가조정에서 지우고 나머지만 분배금수익이에요"),
)

# 목록은 코드 순서(이벤트 성격 → 보유 목적 → 순번)예요.
TEMPLATES = tuple(sorted(TEMPLATES, key=lambda t: t.code))
TEMPLATES_BY_CODE = {t.code: t for t in TEMPLATES}
REVERSALS = frozenset(t.code for t in TEMPLATES if any(ln.account is None for ln in t.lines))
# 손익이 0인 매도처럼 줄 하나가 빠지면 두 모형이 다 맞아요. 이 쌍의 공통 줄은 법인 계정도 같아야 해요.
# 무작위 장부 시험(tests/unit/test_ledger_properties.py)이 이 쌍 밖에서는 두 모형이 함께 맞는 전표가 없는지 확인해요.
CO_FIT: tuple[tuple[str, str], ...] = (("JT-2102", "JT-2103"), ("JT-2105", "JT-2106"), ("JT-2202", "JT-2203"), ("JT-2205", "JT-2206"),
                                    ("JT-2122", "JT-2123"), ("JT-2125", "JT-2126"), ("JT-5121", "JT-5122"),
                                    ("JT-2322", "JT-2323"), ("JT-2222", "JT-2223"), ("JT-5323", "JT-5324"), ("JT-5223", "JT-5224"),
                                    ("JT-5042", "JT-5043"))


def line_keys(t: JournalTemplate) -> list[tuple[str, str]]:
    """(차대, MiniSTP 계정코드) of each line of a template that is not a reversal."""
    return list(dict.fromkeys((ln.side, ln.account.code) for ln in t.lines if ln.account is not None))


def fitting(kind: str, lines, asset: str | None = None) -> list[JournalTemplate]:
    """Templates (not reversals) an entry of `kind` with these (account code, is_debit) lines fits, in table order.
    With the entry's asset type, a template for another asset type is left out (주식 배당 vs ETF 분배금)."""
    have = {(code, bool(debit)) for code, debit in lines}
    return [t for t in TEMPLATES if t.kind == kind and t.code not in REVERSALS and not (asset and t.asset and t.asset != asset)
            and have <= {(ln.account.code, ln.side == "D") for ln in t.lines}]


def shared_lines(a: str, b: str) -> list[tuple[str, str]]:
    """Lines two co-fitting templates both have: they must go to the same company account."""
    kb = set(line_keys(TEMPLATES_BY_CODE[b]))
    return [k for k in line_keys(TEMPLATES_BY_CODE[a]) if k in kb]
