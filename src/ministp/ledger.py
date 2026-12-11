"""Append-only event ledger: positions, cash, settlements, journal and NAV.

Every public command appends exactly one event and then applies it. State is
never edited directly, so `replay(events)` rebuilds the same ledger (spec R-04,
spec 03 불변 조건 5).
"""
import datetime as dt
import math
from dataclasses import dataclass, field, replace
from decimal import Decimal
from enum import StrEnum
from fractions import Fraction

from .accounting import Account, Cr, Dr, JournalEntry, entry
from .calendar import BusinessCalendar, SettlementCycle
from .fees import FeeSchedule, dividend_withholding
from .instruments import Instrument
from .money import round2, truncate_won

INITIAL_NAV = Decimal("1000.00")
# R-32 v2 (spec v1.63): sells from this trade date keep the average unit cost exact and truncate the
# remaining book cost (증권사 잔고의 매입금액 = 매입평균가 × 잔고수량, 원 미만 절사). Sells before it keep
# the v1 rule (매도원가 절사, 잔여가 끝전을 흡수) so the journals already stored replay unchanged.
SELL_COST_V2_FROM = dt.date(2026, 12, 2)


class Side(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class ShortSellError(ValueError):
    """R-36: selling more than the trade-date position."""


class ClosedDayError(ValueError):
    """R-78: the date is inside a closed day. Nothing more is booked there; what turns up
    late is booked on the first open day as a correction."""


class CannotCloseError(ValueError):
    """R-77: the day is not ready to be closed. `reason` is one of CLOSE_BLOCKERS."""

    def __init__(self, date: dt.date, reason: str):
        super().__init__(f"{date} cannot be closed: {reason}")
        self.date, self.reason = date, reason


# Why a day cannot be closed yet (R-77), in the order they are checked.
CLOSE_BLOCKERS = ("ALREADY_CLOSED",   # this date or a later one is closed already
                  "LATER_ENTRIES",    # a later day already has entries: the next close covers this one
                  "NAV_NOT_LAST",     # the day has no NAV, or something was booked after it
                  "UNSETTLED")        # a settlement due by this date has not been booked


class DividendError(ValueError):
    """R-57: a dividend step that does not follow from the ones before it (accrued twice, paid twice, ...)."""


class ShareChangeError(ValueError):
    """R-126: a change of share count the books cannot take (applied twice, a holding that would not stay
    positive, a split behind a sell that was already booked in the new shares)."""


class CashError(ValueError):
    """R-56, R-64: a cash movement the books cannot take: more than can leave the account,
    or a date behind entries that are already booked."""


class BookCashMoveError(ValueError):
    """R-120 (v1.85): a move of cash between two books the books cannot take (the same book, no memo, twice)."""


class AdjustmentError(ValueError):
    """R-66: an adjustment the rules do not allow (an unknown reason, no memo, cancelled twice, ...)."""


class ProductError(ValueError):
    """R-133: a step of a cash product (단기금융상품·수익증권) the books cannot take: a contract number used
    twice, more principal or units than are held, an amount that does not follow from the units and the NAV."""


class BehindBooksError(ValueError):
    """R-55, R-57 (v1.93): a valuation, a NAV or a dividend dated before the last entry of the books. The books
    have moved on: what is held now is not what was held that day, and the NAVs struck since did not know it."""


class LedgerHaltedError(RuntimeError):
    """A listener (e.g. the DB store) failed; this in-memory ledger may no longer
    match the durable record and must be rebuilt from it."""


# ---------- events (immutable, append-only) ----------

@dataclass(frozen=True)
class DepositEvent:
    date: dt.date
    amount: int


@dataclass(frozen=True)
class WithdrawalEvent:
    """R-56: cash taken out of the account. Units are redeemed at the NAV of the day before (R-61)."""
    date: dt.date
    amount: int


@dataclass(frozen=True)
class TransferOutEvent:
    """R-65: cash sent to another account of this database. The other half is the TransferInEvent
    with the same `transfer_id` in the books of `to_account`; each side books it as its own
    withdrawal or deposit."""
    date: dt.date
    transfer_id: int
    to_account: str
    amount: int


@dataclass(frozen=True)
class TransferInEvent:
    """R-65: cash received from another account of this database (see TransferOutEvent)."""
    date: dt.date
    transfer_id: int
    from_account: str
    amount: int


@dataclass(frozen=True)
class OpeningPositionEvent:
    """A holding that existed before the ledger started (spec R-05).

    Booked at the broker's purchase amount, funded by contributed capital, so
    NAV starts at 1,000 on cash + book cost.

    `broker_cost` (v2.20, R-110): the broker's 매입금액 when the company's book value (`book_cost`) differs from
    it, as when a company moves its books here. The daily recon then compares the broker with the book cost less
    that gap, in proportion to what is still held. None: the two are the same (`open` from the broker)."""
    date: dt.date
    symbol: str
    qty: int
    book_cost: int
    broker_cost: int | None = None


@dataclass(frozen=True)
class ExecutionEvent:
    exec_id: str
    trade_date: dt.date
    symbol: str
    side: Side
    qty: int
    price: int


@dataclass(frozen=True)
class SettlementEvent:
    date: dt.date
    exec_id: str


@dataclass(frozen=True)
class CostCorrectionEvent:
    """R-32 v2 정정: a held symbol's book cost restated to what the v2 rule gives over its whole history
    (a sell booked under v1 left the remaining cost 1원 off the broker's). `amount` is signed: + raises
    the book cost. The difference goes to realized P&L, since it is cost of sale booked wrong."""
    date: dt.date
    symbol: str
    amount: int
    note: str


@dataclass(frozen=True)
class RevaluationEvent:
    """`navs` (R-133): 수익증권 상품마다 그날 기준가 (상품 ID, "1012.34"). 수익증권이 없으면 비어 있고 저장하지 않아요."""
    date: dt.date
    closes: tuple[tuple[str, int], ...]
    navs: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class NavEvent:
    date: dt.date
    closes: tuple[tuple[str, int], ...]
    navs: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class LateExecutionEvent(ExecutionEvent):
    """A fill of a day whose books were already closed: the correction event of spec D6 (R-78).

    `trade_date` stays the true trade date, so the position row, the settlement date and the
    day's filled quantity are what the broker says. The journal entry is dated `booked_on`,
    the first day still open, because a closed day takes no more entries."""
    booked_on: dt.date


@dataclass(frozen=True)
class DayClosedEvent:
    """R-77: the books are closed through `date`. What the ledger held at this event is the
    ABOR of that day, and no later event may be booked on or before it."""
    date: dt.date


@dataclass(frozen=True)
class DividendAccrualEvent:
    """R-57: a cash dividend the account is entitled to, recognised before the cash arrives.

    `action_id` is the row of `corporate_actions` it comes from. The event carries its own
    numbers, so a replay needs nothing but the events: `qty` is the holding that had settled
    by the record date, `gross` is that quantity times the amount per share."""
    date: dt.date
    action_id: int
    symbol: str
    qty: int
    gross: int


@dataclass(frozen=True)
class DividendPaymentEvent:
    """R-57, R-23: the dividend arrives. `gross` is what was paid before tax and `tax` what was
    withheld, so the cash is gross - tax. A gross that differs from the accrual (or a payment
    that was never accrued) moves 배당수익 by the difference."""
    date: dt.date
    action_id: int
    symbol: str
    gross: int
    tax: int


@dataclass(frozen=True)
class DividendCancelEvent:
    """An accrual taken back because its corporate action was cancelled before payment."""
    date: dt.date
    action_id: int
    symbol: str


SHARE_CHANGE_KINDS = ("SPLIT", "BONUS")


@dataclass(frozen=True)
class ShareChangeEvent:
    """R-126: the share count of a holding changes with no money moving (액면분할·병합, 무상증자, 주식배당).

    The quantity changes and the book cost stays, so the average price follows by itself and there is no
    journal entry. `action_id` is the row of `corporate_actions` it comes from, and the event carries its own
    numbers so a replay needs nothing else. `effective` is the day the new count trades from (변경상장일,
    신주 상장일), `date` the day it was booked (the same day unless it was registered late). `base_qty` is the
    holding the ratio was applied to: for a SPLIT everything held when `effective` began, for a BONUS what had
    settled by the record date. `qty_delta` is signed (a reverse split takes shares away)."""
    date: dt.date
    action_id: int
    symbol: str
    kind: str
    effective: dt.date
    base_qty: int
    qty_delta: int


@dataclass(frozen=True)
class BookCashMoveEvent:
    """R-120 (v1.85): cash moved from one book of this account to another (장부 간 자금 대체).

    Nothing moves at the broker and the account's own journal does not change: 예수금, 투자원금 and the NAV stay.
    Only the books do: the sending book's 증권예치금 and 투자원금 go down, the receiving book's go up. The account
    ledger keeps the event so the move has a number, a date inside an open day and a place in the replay."""
    date: dt.date
    move_id: int
    from_book: str
    to_book: str
    amount: int
    memo: str


@dataclass(frozen=True)
class AdjustmentEvent:
    """R-66: cash that moved at the broker for a reason the ledger cannot work out by itself
    (예탁금 이용료), or a difference left between what the broker booked and what the ledger
    computed (a fee, a tax, a dividend). The reason fixes the account on the other side.

    `amount` is the change of 예수금 before tax: + in, - out. `tax` is what was withheld from
    an amount coming in. `recon_result_id` names the reconciliation break it settles, if any."""
    date: dt.date
    adjustment_id: int
    reason: str
    amount: int
    tax: int
    memo: str
    recon_result_id: int | None = None


@dataclass(frozen=True)
class AdjustmentCancelEvent:
    """R-66: an adjustment taken back by the opposite entry (R-04). The adjustment itself stays."""
    date: dt.date
    adjustment_id: int
    memo: str


# ---------- 법인 자금 운용 (R-133): 단기금융상품(원리금형)과 수익증권(좌수형) ----------
# 약정서·확인서를 보고 넣는 사후처리라서 이벤트가 자기 숫자를 모두 싣고 있어요(D10 입력이 곧 전표다).
# 계약(holding_id) 하나는 장부 하나에 속해요(`book`, 비우면 계좌의 기본 장부). 이율과 기준가는 문자열(Decimal)로 실어요.

@dataclass(frozen=True)
class TermPlacementEvent:
    """예금·CMA·RP·발행어음 가입 (차 단기금융상품 / 대 증권예치금). 이미 있는 계약번호면 추가 입금이고, 만기가 없는
    계약(CMA)만 받아요. `rate`는 연 이율 %, `maturity`는 만기일(그날은 이자가 붙지 않아요), 수시 상품은 None."""
    date: dt.date
    holding_id: str
    product_id: str
    amount: int
    rate: str
    maturity: dt.date | None = None
    book: str | None = None


@dataclass(frozen=True)
class TermRateEvent:
    """계약의 약정 이율이 `date`부터 바뀜 (CMA·수시 RP). 전표는 없고 그날부터의 이자 발생만 달라져요."""
    date: dt.date
    holding_id: str
    rate: str


@dataclass(frozen=True)
class TermAccrualEvent:
    """`date`까지의 이자 발생 (계약마다 차 미수수익 / 대 이자수익). `accruals`는 (계약번호, 금액)이고 금액은 기록할 때
    계산해 실어요: 그날까지의 누적 이자(원 미만 절사) − 이미 잡은 금액."""
    date: dt.date
    accruals: tuple[tuple[str, int], ...]


@dataclass(frozen=True)
class TermRedemptionEvent:
    """만기 상환·중도 해지·일부 출금·이자 수령. `principal`은 돌려받은 원금(0이면 이자만), `interest`는 세전 이자,
    `tax`는 원천징수(선납세금). 원금이 다 빠지면 계약이 끝나고 남은 미수수익을 모두 지워요. 받은 이자와 잡아 둔
    미수수익의 차이는 이자수익으로 가요."""
    date: dt.date
    holding_id: str
    principal: int
    interest: int
    tax: int


@dataclass(frozen=True)
class FundTradeEvent:
    """수익증권 설정(BUY)·환매(SELL) 확정. `date`는 기준가 적용일(확정일), `settle_date`는 대금이 오가는 날이고
    결제는 주식과 같은 SettlementEvent(exec_id = trade_id)로 기록해요. `amount`는 세전 금액(좌수 × 기준가 ÷ 1,000과
    기준가 한 단위 안에서 맞아야 해요), `tax`는 환매 때 원천징수."""
    trade_id: str
    date: dt.date
    holding_id: str
    product_id: str
    side: Side
    units: int
    nav: str
    amount: int
    tax: int
    settle_date: dt.date
    book: str | None = None


@dataclass(frozen=True)
class FundReinvestEvent:
    """결산 재투자: 분배금이 현금으로 나오지 않고 좌수로 늘어요 (차 수익증권·선납세금 / 대 분배금수익)."""
    date: dt.date
    holding_id: str
    gross: int
    tax: int
    units: int


Event = (DepositEvent | OpeningPositionEvent | ExecutionEvent | SettlementEvent | CostCorrectionEvent | RevaluationEvent | NavEvent
         | LateExecutionEvent | DayClosedEvent | DividendAccrualEvent | DividendPaymentEvent | DividendCancelEvent
         | WithdrawalEvent | TransferOutEvent | TransferInEvent | AdjustmentEvent | AdjustmentCancelEvent
         | ShareChangeEvent | BookCashMoveEvent | TermPlacementEvent | TermRateEvent | TermAccrualEvent
         | TermRedemptionEvent | FundTradeEvent | FundReinvestEvent)


def adjustment_ref(adjustment_id: int) -> str:
    """The `source_id` of an adjustment's journal entries."""
    return f"ADJ-{adjustment_id}"


def transfer_ref(transfer_id: int) -> str:
    """The `source_id` of both entries of a transfer between accounts."""
    return f"TR-{transfer_id}"


def dividend_ref(action_id: int) -> str:
    """The `source_id` of a dividend's journal entries: the corporate action they come from."""
    return f"CA-{action_id}"


def book_date(ev) -> dt.date:
    """The accounting date an event is booked on: the date a day close locks."""
    if isinstance(ev, LateExecutionEvent):
        return ev.booked_on
    if isinstance(ev, ExecutionEvent):
        return ev.trade_date
    return ev.date


# ---------- read models ----------

@dataclass(frozen=True)
class Position:
    qty: int = 0
    book_cost: int = 0
    exact: Fraction | None = field(default=None, compare=False)   # 원 미만까지의 취득원가 (R-32 v2)

    @property
    def exact_cost(self) -> Fraction:
        return Fraction(self.book_cost) if self.exact is None else self.exact

    @property
    def avg_price(self) -> Decimal | None:
        """Display only (R-30)."""
        return round2(Decimal(self.book_cost) / self.qty) if self.qty else None


@dataclass(frozen=True)
class ExecutionResult:
    exec_id: str
    gross: int
    commission: int
    tx_tax: int
    rural_tax: int
    net: int
    settle_date: dt.date
    cost_of_sale: int | None
    realized_pnl: int | None


@dataclass
class Settlement:
    exec_id: str
    trade_date: dt.date
    settle_date: dt.date
    side: Side
    net: int
    settled: bool = False

    @property
    def signed(self) -> int:
        """+ = cash to receive, - = cash to pay."""
        return self.net if self.side is Side.SELL else -self.net


@dataclass(frozen=True)
class NavRow:
    date: dt.date
    cash: int
    receivables: int
    payables: int
    market_value: int
    net_assets: int
    units: int
    nav_per_1000: Decimal
    products: int = 0                  # R-133: 단기금융 원금 + 미수수익 + 수익증권 평가금액 (순자산에 들어가요)


@dataclass(frozen=True)
class CashMovement:
    """Cash the owner put in or took out, and the units it issued or redeemed (R-56, R-61)."""
    date: dt.date
    kind: str                          # DEPOSIT, WITHDRAWAL, TRANSFER_IN or TRANSFER_OUT (the journal kind)
    amount: int                        # + in, - out
    units: int                         # + issued, - redeemed
    nav_per_1000: Decimal              # the NAV the units were priced at
    transfer_id: int | None = None
    counter_account: str | None = None


# R-66: why cash is adjusted, and the account on the other side: (when cash comes in, when it goes out).
# None: that direction does not exist for the reason. Only INTEREST may carry a withheld tax, booked as 선납세금
# (1040, chart v2): a company deducts it from its corporate tax, so it is an asset, not an expense.
ADJUSTMENT_ACCOUNTS: dict[str, tuple[Account | None, Account | None]] = {
    "INTEREST": (Account.INTEREST_INCOME, None),                    # 예탁금 이용료
    "FEE": (Account.COMMISSION, Account.COMMISSION),                # the broker charged another commission
    "TAX": (Account.TAXES, Account.TAXES),                          # another transaction tax
    "DIVIDEND": (Account.DIVIDEND_INCOME, Account.DIVIDEND_INCOME),  # a dividend paid differs from what was booked
    "WITHHOLDING": (Account.PREPAID_TAX, Account.PREPAID_TAX),      # another tax withheld from it (선납세금, v2)
    "OTHER": (Account.MISC_INCOME, Account.MISC_LOSS),
}


@dataclass(frozen=True)
class Adjustment:
    """One adjustment as this account's books know it."""
    adjustment_id: int
    date: dt.date
    reason: str
    amount: int
    tax: int
    memo: str
    recon_result_id: int | None = None
    canceled_on: dt.date | None = None
    cancel_memo: str | None = None

    @property
    def cash(self) -> int:
        """What it did to 예수금."""
        return self.amount - self.tax

    @property
    def ref(self) -> str:
        return adjustment_ref(self.adjustment_id)


DAYS_IN_YEAR = 365                     # R-133: 이자 일수 기준 (원화 예금·RP·발행어음)
INTEREST_TAX_RATES = (Decimal("0.14"), Decimal("0.014"))   # 법인 이자·투자신탁 이익 원천징수: 법인세, 지방소득세


def interest_withholding(gross: int) -> int:
    """R-133: 이자·환매 이익 원천징수의 기본값. 법인세 14%와 지방소득세 1.4%를 각각 10원 미만 절사.
    실제로 뗀 금액이 다르면 입력할 때 적어요."""
    return sum(truncate_won(gross * r) // 10 * 10 for r in INTEREST_TAX_RATES) if gross > 0 else 0


def fund_value(units: int, nav: Decimal) -> int:
    """좌수 × 기준가 ÷ 1,000, 원 미만 절사 (기준가는 1,000좌당 값)."""
    return truncate_won(Decimal(units) * nav / 1000)


@dataclass(frozen=True)
class TermHolding:
    """단기금융상품 계약 하나 (원리금형, 상각후원가)."""
    holding_id: str
    product_id: str
    book: str | None
    opened_on: dt.date
    maturity: dt.date | None
    rate: Decimal                       # 지금 약정 이율 (연 %)
    principal: int = 0                  # 남은 원금 (1200)
    accrued: int = 0                    # 아직 받지 않은 발생 이자 (1050)
    accrued_total: int = 0              # 지금까지 발생시킨 이자 합 (누적 목표와 비교하는 값)
    received: int = 0                   # 받은 세전 이자 합
    tax: int = 0                        # 원천징수 합
    segments: tuple[tuple[dt.date, int, Decimal], ...] = ()   # (그날부터, 원금, 이율): 이자 계산 구간
    closed_on: dt.date | None = None

    def interest_through(self, date: dt.date) -> int:
        """가입일부터 `date`까지(그날 포함) 약정대로 붙는 이자의 누적, 원 미만 절사. 만기일부터는 붙지 않아요."""
        end = date + dt.timedelta(days=1)
        if self.maturity is not None:
            end = min(end, self.maturity)
        total = Fraction(0)
        for i, (start, principal, rate) in enumerate(self.segments):
            stop = min(end, self.segments[i + 1][0]) if i + 1 < len(self.segments) else end
            if stop > start:
                total += Fraction(principal) * Fraction(rate) * (stop - start).days / (100 * DAYS_IN_YEAR)
        return math.floor(total)


@dataclass(frozen=True)
class FundHolding:
    """수익증권 계약 하나 (좌수형, FVPL). 장부금액은 이동평균."""
    holding_id: str
    product_id: str
    book: str | None
    opened_on: dt.date
    units: int = 0
    book_cost: int = 0
    exact: Fraction | None = field(default=None, compare=False)
    realized: int = 0

    @property
    def exact_cost(self) -> Fraction:
        return Fraction(self.book_cost) if self.exact is None else self.exact


DIVIDEND_STATUSES = ("ACCRUED", "PAID", "CANCELED")


@dataclass(frozen=True)
class Dividend:
    """One corporate action as this account's books know it."""
    action_id: int
    symbol: str
    qty: int = 0                       # shares entitled (0: paid without an accrual)
    accrued: int = 0                   # gross recognised as 미수배당금
    accrued_on: dt.date | None = None
    paid_gross: int | None = None
    tax: int | None = None
    paid_on: dt.date | None = None
    canceled_on: dt.date | None = None

    @property
    def status(self) -> str:
        return "CANCELED" if self.canceled_on else "PAID" if self.paid_on else "ACCRUED"

    @property
    def receivable(self) -> int:
        """What is still in 미수배당금 for this action."""
        return 0 if self.paid_on or self.canceled_on else self.accrued


@dataclass
class _State:
    positions: dict[str, Position] = field(default_factory=dict)
    settlements: dict[str, Settlement] = field(default_factory=dict)
    journal: list[JournalEntry] = field(default_factory=list)
    results: dict[str, ExecutionResult] = field(default_factory=dict)
    units: int = 0
    last_valuation: JournalEntry | None = None
    last_nav_row: NavRow | None = None
    closed_through: dt.date | None = None                           # R-77: the last closed date
    closed_days: dict[dt.date, NavRow] = field(default_factory=dict)  # closed date -> the NAV it was closed at
    closed_at: int = 0                                              # events up to and including the last close
    dividends: dict[int, Dividend] = field(default_factory=dict)    # corporate action id -> its state here (R-57)
    navs: list[tuple[dt.date, Decimal]] = field(default_factory=list)  # every NAV struck, in order (R-61)
    movements: list[CashMovement] = field(default_factory=list)     # deposits, withdrawals, transfers (R-56)
    adjustments: dict[int, Adjustment] = field(default_factory=dict)   # adjustment id -> its state here (R-66)
    adjustment_entries: dict[int, JournalEntry] = field(default_factory=dict)   # the entry a cancel reverses
    share_changes: dict[int, ShareChangeEvent] = field(default_factory=dict)    # corporate action id -> R-126
    book_cash_moves: dict[int, BookCashMoveEvent] = field(default_factory=dict) # move id -> R-120 v1.85
    # Running debit/credit per account over journal[:summed] (the journal only grows), so a balance
    # costs the entries since the last ask instead of the whole journal: NAV history asks per NAV.
    sums: dict = field(default_factory=dict)
    summed: int = 0
    # R-110: symbol -> book cost − broker 매입금액 still held (an opening at a company book value)
    opening_gaps: dict[str, int] = field(default_factory=dict)
    last_entry: dt.date | None = None    # the latest book date of any event, kept as events are recorded
    terms: dict[str, TermHolding] = field(default_factory=dict)       # R-133: 계약번호 -> 단기금융상품 계약
    funds: dict[str, FundHolding] = field(default_factory=dict)       # R-133: 계약번호 -> 수익증권 계약
    fund_trades: dict[str, FundTradeEvent] = field(default_factory=dict)
    fund_valuations: dict[str, JournalEntry] = field(default_factory=dict)   # 계약번호 -> 다음 평가 때 되돌릴 전표
    fund_navs: dict[str, Decimal] = field(default_factory=dict)       # 상품 ID -> 마지막 평가 기준가
    entry_events: list[int] = field(default_factory=list)             # journal 차례 -> 그 전표를 만든 이벤트 차례


class Ledger:
    def __init__(self, calendar: BusinessCalendar, fees: FeeSchedule, instruments: dict[str, Instrument],
                 settlement_cycle: SettlementCycle = SettlementCycle.t_plus(2),
                 sell_cost_v2_from: dt.date = SELL_COST_V2_FROM):
        self.calendar = calendar
        self.settlement_cycle = settlement_cycle
        self.sell_cost_v2_from = sell_cost_v2_from
        self.fees = fees
        self.instruments = instruments
        self._events: list[Event] = []
        self._s = _State()
        self._listeners = []
        self._halted: str | None = None

    def subscribe(self, listener) -> None:
        """listener(ledger, seq, event, new_journal_entries) runs after each event is applied.
        If it raises, the ledger halts (fail closed)."""
        self._listeners.append(listener)

    # ----- commands -----

    def deposit(self, date: dt.date, amount: int) -> None:
        """R-56: cash put into the account (차 예수금 / 대 투자원금). Units are issued for it (R-61)."""
        self.check_cash(date, amount)
        self._record(DepositEvent(date, amount))

    def withdraw(self, date: dt.date, amount: int) -> None:
        """R-56: cash taken out (차 투자원금 / 대 예수금), no more than can leave the account (R-64)."""
        self.check_cash(date, amount, out=True)
        self._record(WithdrawalEvent(date, amount))

    def transfer_out(self, date: dt.date, transfer_id: int, to_account: str, amount: int) -> None:
        """R-65: this account's half of a transfer to `to_account`. A withdrawal by every rule."""
        self.check_cash(date, amount, out=True)
        self._record(TransferOutEvent(date, transfer_id, to_account, amount))

    def transfer_in(self, date: dt.date, transfer_id: int, from_account: str, amount: int) -> None:
        """R-65: this account's half of a transfer from `from_account`. A deposit by every rule."""
        self.check_cash(date, amount)
        self._record(TransferInEvent(date, transfer_id, from_account, amount))

    def check_cash(self, date: dt.date, amount: int, out: bool = False) -> None:
        """Raise unless cash of `amount` can be booked on `date` (R-56), and can leave when `out` (R-64)."""
        if amount <= 0:
            raise ValueError("the amount must be positive")
        if self.is_closed(date):
            raise ClosedDayError(f"cash dated {date}: the books are closed through {self._s.closed_through}")
        last = self.last_entry_date() or date
        if date < last:   # the NAVs struck since then did not know about it
            raise CashError(f"{date} is behind the books: the last entry is dated {last}")
        if out and amount > self.withdrawable():
            raise CashError(f"{amount:,} is more than can leave the account ({self.withdrawable():,})")

    def adjust(self, date: dt.date, adjustment_id: int, reason: str, amount: int, tax: int = 0, memo: str = "",
               recon_result_id: int | None = None) -> Adjustment:
        """R-66: book cash the ledger could not have computed. The reason decides the other account."""
        if adjustment_id in self._s.adjustments:
            raise AdjustmentError(f"adjustment {adjustment_id} is already booked")
        if reason not in ADJUSTMENT_ACCOUNTS:
            raise AdjustmentError(f"unknown adjustment reason {reason}")
        if not memo.strip():
            raise AdjustmentError("an adjustment needs a memo that says why")
        if amount == 0 or ADJUSTMENT_ACCOUNTS[reason][amount < 0] is None:
            raise AdjustmentError(f"{reason} cannot be adjusted by {amount:,}")
        if tax and (reason != "INTEREST" or not 0 < tax < amount):
            raise AdjustmentError("a tax is withheld only from interest, and is smaller than it")
        self.check_cash(date, abs(amount - tax), out=amount < 0)
        self._record(AdjustmentEvent(date, adjustment_id, reason, amount, tax, memo.strip(), recon_result_id))
        return self._s.adjustments[adjustment_id]

    def cancel_adjustment(self, date: dt.date, adjustment_id: int, memo: str) -> Adjustment:
        """R-66: take an adjustment back by the opposite entry. Once, and with a reason."""
        a = self._s.adjustments.get(adjustment_id)
        if a is None or a.canceled_on:
            raise AdjustmentError(f"adjustment {adjustment_id} is not there to cancel" if a is None
                                  else f"adjustment {adjustment_id} is already cancelled")
        if not memo.strip():
            raise AdjustmentError("a cancellation needs a memo that says why")
        self.check_cash(date, abs(a.cash), out=a.cash > 0)
        self._record(AdjustmentCancelEvent(date, adjustment_id, memo.strip()))
        return self._s.adjustments[adjustment_id]

    def open_position(self, date: dt.date, symbol: str, qty: int, book_cost: int,
                      broker_cost: int | None = None) -> None:
        """Only before any trade: the ledger's starting holdings (R-05). `broker_cost`: see OpeningPositionEvent."""
        if any(isinstance(e, (ExecutionEvent, NavEvent)) for e in self._events):
            raise ValueError("opening positions must come before any execution or NAV")
        if symbol not in self.instruments:
            raise ValueError(f"unknown instrument {symbol}")
        if self.position(symbol).qty:
            raise ValueError(f"{symbol} already has an opening position")
        if qty <= 0 or book_cost <= 0 or (broker_cost is not None and broker_cost <= 0):
            raise ValueError("qty and book_cost must be positive")
        self._record(OpeningPositionEvent(date, symbol, qty, book_cost,
                                          None if broker_cost == book_cost else broker_cost))

    def execute(self, exec_id: str, trade_date: dt.date, symbol: str, side: Side,
                qty: int, price: int) -> ExecutionResult:
        if exec_id in self._s.results:
            raise ValueError(f"duplicate execution {exec_id}")
        if qty <= 0 or price <= 0:
            raise ValueError("qty and price must be positive")
        if side is Side.SELL and qty > self.position(symbol).qty:
            raise ShortSellError(f"{symbol}: sell {qty} > held {self.position(symbol).qty}")
        if self.is_closed(trade_date):   # R-78: the day is closed, so this is a correction on the open day
            self._record(LateExecutionEvent(exec_id, trade_date, symbol, side, qty, price, self.open_day()))
        else:
            self._record(ExecutionEvent(exec_id, trade_date, symbol, side, qty, price))
        return self._s.results[exec_id]

    def next_settlement_date(self, up_to: dt.date) -> dt.date | None:
        """Earliest unsettled settlement date on or before `up_to`."""
        due = [s.settle_date for s in self._s.settlements.values()
               if not s.settled and s.settle_date <= up_to]
        return min(due) if due else None

    def settle_due(self, date: dt.date) -> list[str]:
        due = sorted(
            (s for s in self._s.settlements.values() if not s.settled and s.settle_date <= date),
            key=lambda s: (s.settle_date, s.exec_id),
        )
        when = self.open_day() if self.is_closed(date) else date   # R-78: a late fill can be due inside closed days
        for s in due:
            self._record(SettlementEvent(when, s.exec_id))
        return [s.exec_id for s in due]

    def cost_gaps(self) -> dict[str, int]:
        """R-32 v2 정정 대상: held symbols whose book cost differs from a replay that applies the v2 rule to
        every sell (corrections left out, since they only exist to close this gap). + = book cost too low."""
        v2 = Ledger(self.calendar, self.fees, self.instruments, self.settlement_cycle, dt.date.min)
        for ev in self._events:
            if not isinstance(ev, CostCorrectionEvent):
                v2._apply(ev)
        return {sym: v2.position(sym).book_cost - pos.book_cost for sym, pos in sorted(self.positions().items())
                if v2.position(sym).book_cost != pos.book_cost}

    def _v2_exact(self, symbol: str) -> Fraction:
        """원 미만까지의 취득원가를 모든 매도에 R-32 v2를 적용해 다시 계산한 값 (원가 정정은 빼고: `cost_gaps`와 같은 기준)."""
        v2 = Ledger(self.calendar, self.fees, self.instruments, self.settlement_cycle, dt.date.min)
        for ev in self._events:
            if not isinstance(ev, CostCorrectionEvent):
                v2._apply(ev)
        return v2.position(symbol).exact_cost

    def correct_costs(self, date: dt.date, note: str) -> dict[str, int]:
        """Book one CostCorrectionEvent per symbol `cost_gaps` finds. Returns what it booked."""
        if not note.strip():
            raise ValueError("정정 사유(메모)를 적어 주세요")
        gaps = self.cost_gaps()
        for sym, amount in gaps.items():
            self._record(CostCorrectionEvent(date, sym, amount, note.strip()))
        return gaps

    def check_not_behind(self, date: dt.date, what: str) -> None:
        """Raise unless `date` is on or after the last entry (v1.93). A valuation or a NAV values what is held
        now, so on an earlier date it would count later trades into that day and reverse a later valuation;
        a dividend moves 미수배당금 and cash the later NAVs did not know (the rule cash already had, R-56)."""
        if self.is_closed(date):   # the stronger rule first (R-78)
            raise ClosedDayError(f"{what} dated {date}: the books are closed through {self._s.closed_through}")
        last = self.last_entry_date()
        if last is not None and date < last:
            raise BehindBooksError(f"{what} dated {date} is behind the books: the last entry is dated {last}")

    def revalue(self, date: dt.date, closes: dict[str, int], navs: dict[str, Decimal] | None = None) -> None:
        """R-55: reverse yesterday's valuation entry, book today's. Not behind the last entry.
        `navs` (R-133): 수익증권 상품마다 그날 기준가. 수익증권을 들고 있으면 빠짐없이 있어야 해요."""
        self.check_not_behind(date, "a valuation")
        self._record(RevaluationEvent(date, tuple(sorted(closes.items())), self._navs(navs)))

    def nav(self, date: dt.date, closes: dict[str, int], navs: dict[str, Decimal] | None = None) -> NavRow:
        """R-60~63: strike the day's NAV (recorded, used for later unit issuance). Not behind the last entry."""
        self.check_not_behind(date, "a NAV")
        ev = NavEvent(date, tuple(sorted(closes.items())), self._navs(navs))
        self._record(ev)
        return self._nav_row(date, closes, dict(ev.navs))

    def _navs(self, navs: dict[str, Decimal] | None) -> tuple[tuple[str, str], ...]:
        """이벤트에 싣는 기준가: 들고 있는 수익증권 상품의 것만, 상품 ID 순, 문자열로."""
        held = {h.product_id for h in self._s.funds.values() if h.units}
        out = []
        for pid, nav in sorted((navs or {}).items()):
            if pid in held:
                nav = Decimal(str(nav))
                if nav <= 0:
                    raise ProductError(f"{pid}: 기준가는 0보다 커야 해요 ({nav})")
                out.append((pid, str(nav)))
        return tuple(out)

    # ----- 법인 자금 운용 (R-133) -----

    def _new_holding_id(self, holding_id: str) -> None:
        if not holding_id or holding_id in self._s.terms or holding_id in self._s.funds:
            raise ProductError(f"계약번호 {holding_id!r}는 이미 있거나 비어 있어요")

    def place_term(self, date: dt.date, holding_id: str, product_id: str, amount: int, rate: Decimal | str,
                   maturity: dt.date | None = None, book: str | None = None) -> TermHolding:
        """R-133: 단기금융상품 가입 또는 추가 입금 (차 단기금융상품 / 대 증권예치금). 출금가능금액 안에서만."""
        rate = Decimal(str(rate))
        if amount <= 0 or rate < 0 or not product_id:
            raise ProductError("금액은 0보다 크고 이율은 0 이상이어야 해요")
        h = self._s.terms.get(holding_id)
        if h is None:
            self._new_holding_id(holding_id)
            if maturity is not None and maturity <= date:
                raise ProductError(f"만기일 {maturity}은 가입일 {date} 뒤여야 해요")
        else:
            if h.closed_on:
                raise ProductError(f"{holding_id}는 {h.closed_on}에 끝난 계약이에요")
            if h.maturity is not None or maturity is not None:
                raise ProductError(f"{holding_id}는 만기가 있는 계약이라 추가 입금을 받지 않아요. 새 계약으로 가입해 주세요")
            if product_id != h.product_id or rate != h.rate or book not in (None, h.book):
                raise ProductError(f"{holding_id}의 상품·이율·장부와 달라요 (이율 변경은 따로 기록해요)")
            book = h.book
        self.check_cash(date, amount, out=True)
        self._record(TermPlacementEvent(date, holding_id, product_id, amount, str(rate), maturity, book))
        return self._s.terms[holding_id]

    def _open_term(self, holding_id: str) -> TermHolding:
        h = self._s.terms.get(holding_id)
        if h is None or h.closed_on:
            raise ProductError(f"{holding_id}는 보유 중인 단기금융상품 계약이 아니에요")
        return h

    def set_term_rate(self, date: dt.date, holding_id: str, rate: Decimal | str) -> TermHolding:
        """R-133: 약정 이율 변경. 그날부터의 이자 발생에 쓰여요. 이미 이자를 잡은 날보다 앞이면 거절."""
        h, rate = self._open_term(holding_id), Decimal(str(rate))
        if rate < 0 or rate == h.rate:
            raise ProductError(f"{holding_id}: 이율 {rate}%는 지금 이율과 같거나 0보다 작아요")
        if date < h.segments[-1][0]:
            raise ProductError(f"{holding_id}: {date}는 마지막 원금·이율 변경일 {h.segments[-1][0]}보다 앞이에요")
        self.check_not_behind(date, "a rate change")
        self._record(TermRateEvent(date, holding_id, str(rate)))
        return self._s.terms[holding_id]

    def interest_due(self, date: dt.date) -> dict[str, int]:
        """`date`까지 더 잡아야 할 이자: 계약마다 누적 목표 − 이미 잡은 금액 (0보다 큰 것만)."""
        out = {}
        for hid, h in self._s.terms.items():
            if not h.closed_on:
                more = h.interest_through(date) - h.accrued_total
                if more > 0:
                    out[hid] = more
        return out

    def accrue_interest(self, date: dt.date) -> dict[str, int]:
        """R-133: 그날까지의 이자를 발생시켜요 (차 미수수익 / 대 이자수익). 더 잡을 것이 없으면 아무것도 기록하지 않아요."""
        due = self.interest_due(date)
        if due:
            self.check_not_behind(date, "an interest accrual")
            self._record(TermAccrualEvent(date, tuple(sorted(due.items()))))
        return due

    def redeem_term(self, date: dt.date, holding_id: str, principal: int, interest: int = 0,
                    tax: int | None = None) -> TermHolding:
        """R-133: 만기 상환·해지·일부 출금·이자 수령 (차 증권예치금·선납세금 / 대 단기금융상품·미수수익·이자수익).
        세금을 비우면 기본 원천징수(`interest_withholding`)예요."""
        h = self._open_term(holding_id)
        tax = interest_withholding(interest) if tax is None else tax
        if principal < 0 or interest < 0 or principal + interest <= 0:
            raise ProductError("돌려받은 원금이나 이자 가운데 하나는 0보다 커야 해요")
        if principal > h.principal:
            raise ProductError(f"{holding_id}: 원금 {principal:,}은 남은 원금 {h.principal:,}보다 커요")
        if not 0 <= tax <= interest or (tax and tax == interest):
            raise ProductError(f"{holding_id}: 원천징수 {tax:,}은 이자 {interest:,}보다 작아야 해요")
        if date < h.segments[-1][0]:
            raise ProductError(f"{holding_id}: {date}는 마지막 원금·이율 변경일 {h.segments[-1][0]}보다 앞이에요")
        self.check_not_behind(date, "a redemption")
        self._record(TermRedemptionEvent(date, holding_id, principal, interest, tax))
        return self._s.terms[holding_id]

    def trade_fund(self, trade_id: str, date: dt.date, holding_id: str, product_id: str, side: Side, units: int,
                   nav: Decimal | str, amount: int | None = None, tax: int = 0, settle_date: dt.date | None = None,
                   book: str | None = None) -> FundHolding:
        """R-133: 수익증권 설정·환매 확정. 금액을 비우면 좌수 × 기준가 ÷ 1,000(원 미만 절사). 대금은 `settle_date`에
        `settle_due`가 결제해요(비우면 확정일)."""
        nav = Decimal(str(nav))
        if not trade_id or trade_id in self._s.settlements or trade_id in self._s.results:
            raise ProductError(f"거래번호 {trade_id!r}는 이미 있거나 비어 있어요")
        if units <= 0 or nav <= 0:
            raise ProductError("좌수와 기준가는 0보다 커야 해요")
        amount = fund_value(units, nav) if amount is None else amount
        if amount <= 0 or abs(Decimal(units) * nav / 1000 - amount) > nav / 1000 + 1:
            raise ProductError(f"금액 {amount:,}이 좌수 × 기준가 ÷ 1,000 ({fund_value(units, nav):,})과 맞지 않아요")
        settle_date = settle_date or date
        if settle_date < date:
            raise ProductError(f"결제일 {settle_date}이 확정일 {date}보다 앞이에요")
        h = self._s.funds.get(holding_id)
        if h is None:
            if side is Side.SELL:
                raise ProductError(f"{holding_id}는 보유 중인 수익증권 계약이 아니에요")
            self._new_holding_id(holding_id)
        else:
            if product_id != h.product_id or book not in (None, h.book):
                raise ProductError(f"{holding_id}의 상품·장부와 달라요")
            book = h.book
            if side is Side.SELL and units > h.units:
                raise ProductError(f"{holding_id}: 환매 {units:,}좌가 보유 {h.units:,}좌보다 많아요")
        if side is Side.BUY and tax:
            raise ProductError("설정에는 원천징수가 없어요")
        if not 0 <= tax < amount:
            raise ProductError(f"원천징수 {tax:,}은 금액 {amount:,}보다 작아야 해요")
        self.check_not_behind(date, "a fund trade")
        self._record(FundTradeEvent(trade_id, date, holding_id, product_id, side, units, str(nav), amount, tax,
                                    settle_date, book))
        return self._s.funds[holding_id]

    def reinvest_fund(self, date: dt.date, holding_id: str, gross: int, units: int, tax: int | None = None) -> FundHolding:
        """R-133: 결산 재투자. 세후 분배금만큼 장부금액이, `units`만큼 좌수가 늘어요."""
        h = self._s.funds.get(holding_id)
        if h is None or not h.units:
            raise ProductError(f"{holding_id}는 보유 중인 수익증권 계약이 아니에요")
        tax = interest_withholding(gross) if tax is None else tax
        if gross <= 0 or units <= 0 or not 0 <= tax < gross:
            raise ProductError("분배금과 늘어난 좌수는 0보다 크고 원천징수는 분배금보다 작아야 해요")
        self.check_not_behind(date, "a reinvestment")
        self._record(FundReinvestEvent(date, holding_id, gross, tax, units))
        return self._s.funds[holding_id]

    def term_holdings(self, open_only: bool = False) -> dict[str, TermHolding]:
        """단기금융상품 계약, 가입한 차례대로 (R-133)."""
        return {k: v for k, v in self._s.terms.items() if not (open_only and v.closed_on)}

    def fund_holdings(self, open_only: bool = False) -> dict[str, FundHolding]:
        """수익증권 계약, 처음 설정한 차례대로 (R-133)."""
        return {k: v for k, v in self._s.funds.items() if not (open_only and not v.units)}

    def fund_trades(self) -> dict[str, FundTradeEvent]:
        return dict(self._s.fund_trades)

    def holding_book(self, ref: str) -> str | None:
        """전표의 source_id(계약번호 또는 수익증권 거래번호)가 속한 장부. 정하지 않았으면 None(기본 장부)."""
        t = self._s.fund_trades.get(ref)
        hid = t.holding_id if t else ref
        h = self._s.terms.get(hid) or self._s.funds.get(hid)
        return h.book if h else None

    def is_product_ref(self, ref: str) -> bool:
        return ref in self._s.terms or ref in self._s.funds or ref in self._s.fund_trades

    def product_value(self, navs: dict[str, Decimal] | None = None) -> int:
        """단기금융 원금 + 미수수익 + 수익증권 평가금액 (기준가가 없는 상품은 장부금액)."""
        navs = self._s.fund_navs if navs is None else navs
        total = sum(h.principal + h.accrued for h in self._s.terms.values())
        for h in self._s.funds.values():
            if h.units:
                nav = navs.get(h.product_id)
                total += fund_value(h.units, Decimal(str(nav))) if nav is not None else h.book_cost
        return total

    def journal_events(self) -> tuple[int, ...]:
        """journal의 전표마다 그 전표를 만든 이벤트의 차례(events 안 위치)."""
        return tuple(self._s.entry_events)

    def accrue_dividend(self, date: dt.date, action_id: int, symbol: str, qty: int, gross: int) -> None:
        """R-57: recognise a dividend this account is entitled to (차 미수배당금 / 대 배당수익)."""
        if action_id in self._s.dividends:
            raise DividendError(f"corporate action {action_id} is already booked ({self._s.dividends[action_id].status})")
        if symbol not in self.instruments:
            raise ValueError(f"unknown instrument {symbol}")
        if qty <= 0 or gross <= 0:
            raise ValueError("qty and gross must be positive")
        self.check_not_behind(date, "a dividend")
        self._record(DividendAccrualEvent(date, action_id, symbol, qty, gross))

    def pay_dividend(self, date: dt.date, action_id: int, symbol: str | None = None, gross: int | None = None,
                     tax: int | None = None) -> Dividend:
        """R-57: the dividend is paid (차 예수금, 선납세금 / 대 미수배당금). Without numbers it is the
        accrued gross and the R-23 withholding (법인 기준: 주식 배당 0, ETF 분배금 14% + 1.4%); the actual
        numbers can be given when they differ.
        A payment that was never accrued (a holding from before the ledger) needs its symbol and gross."""
        d = self._s.dividends.get(action_id)
        if d is not None and d.status != "ACCRUED":
            raise DividendError(f"corporate action {action_id} is already {d.status}")
        if d is None and (symbol is None or gross is None):
            raise DividendError(f"corporate action {action_id} was not accrued: give the symbol and the gross paid")
        if d is not None and symbol not in (None, d.symbol):
            raise DividendError(f"corporate action {action_id} is of {d.symbol}, not {symbol}")
        symbol = d.symbol if d else symbol
        if symbol not in self.instruments:
            raise ValueError(f"unknown instrument {symbol}")
        gross = d.accrued if gross is None else gross
        tax = dividend_withholding(gross, self.instruments[symbol].asset_type) if tax is None else tax
        if gross <= 0 or not 0 <= tax < gross:
            raise ValueError("gross must be positive and the tax smaller than it")
        self.check_not_behind(date, "a dividend")
        self._record(DividendPaymentEvent(date, action_id, symbol, gross, tax))
        return self._s.dividends[action_id]

    def cancel_dividend(self, date: dt.date, action_id: int) -> None:
        """Take an accrual back (차 배당수익 / 대 미수배당금): its corporate action was cancelled."""
        d = self._s.dividends.get(action_id)
        if d is None or d.status != "ACCRUED":
            raise DividendError(f"corporate action {action_id} has no open accrual to cancel")
        self.check_not_behind(date, "a dividend")
        self._record(DividendCancelEvent(date, action_id, d.symbol))

    def change_shares(self, date: dt.date, action_id: int, symbol: str, kind: str, effective: dt.date,
                      base_qty: int, qty_delta: int) -> ShareChangeEvent:
        """R-126: book a split, a reverse split or bonus shares. Quantity only: the book cost stays.

        Once per corporate action. A split restates every share held when `effective` began, so it must be
        booked before a sell of that day or later: such a sell took its cost from the old share count."""
        if action_id in self._s.share_changes:
            raise ShareChangeError(f"corporate action {action_id} is already booked")
        if symbol not in self.instruments:
            raise ValueError(f"unknown instrument {symbol}")
        if kind not in SHARE_CHANGE_KINDS:
            raise ShareChangeError(f"unknown share change {kind}")
        if base_qty <= 0 or qty_delta == 0 or (kind == "BONUS" and qty_delta < 0):
            raise ShareChangeError(f"{symbol}: {base_qty:,} shares cannot change by {qty_delta:+,}")
        if date < effective:
            raise ShareChangeError(f"{symbol}: {date} is before the change takes effect ({effective})")
        if self.position(symbol).qty + qty_delta <= 0:
            raise ShareChangeError(f"{symbol}: {self.position(symbol).qty:,} held cannot change by {qty_delta:+,}")
        if kind == "SPLIT" and base_qty != self.qty_before(symbol, effective):
            raise ShareChangeError(f"{symbol}: {base_qty:,} is not the holding when {effective} began "
                                   f"({self.qty_before(symbol, effective):,})")
        if kind == "SPLIT" and any(isinstance(e, ExecutionEvent) and e.symbol == symbol and e.side is Side.SELL
                                   and e.trade_date >= effective for e in self._events):
            raise ShareChangeError(f"{symbol}: a sell on or after {effective} is already booked")
        ev = ShareChangeEvent(date, action_id, symbol, kind, effective, base_qty, qty_delta)
        self._record(ev)
        return ev

    def move_book_cash(self, date: dt.date, move_id: int, from_book: str, to_book: str, amount: int,
                       memo: str) -> BookCashMoveEvent:
        """R-120 (v1.85): move cash between two books of this account. The account's journal, cash and NAV
        stay as they are; the book ledger books it. Not behind the last entry, like any cash (R-56)."""
        if move_id in self._s.book_cash_moves:
            raise BookCashMoveError(f"book cash move {move_id} is already booked")
        if amount <= 0:
            raise BookCashMoveError("the amount must be positive")
        if not from_book or not to_book or from_book == to_book:
            raise BookCashMoveError(f"a move needs two different books, not {from_book!r} and {to_book!r}")
        if not memo.strip():
            raise BookCashMoveError("a move between books needs a memo that says why")
        last = self.last_entry_date()
        if last is not None and date < last:
            raise BookCashMoveError(f"{date} is behind the books: the last entry is dated {last}")
        ev = BookCashMoveEvent(date, move_id, from_book, to_book, amount, memo.strip())
        self._record(ev)
        return ev

    def book_cash_moves(self) -> dict[int, BookCashMoveEvent]:
        """Every move of cash between books of this account, by move id, in booking order (R-120 v1.85)."""
        return dict(self._s.book_cash_moves)

    def close_blocker(self, date: dt.date) -> str | None:
        """Why `date` cannot be closed now (one of CLOSE_BLOCKERS), or None when it can."""
        if self.is_closed(date):
            return "ALREADY_CLOSED"
        if any(book_date(e) > date for e in self._events[self._s.closed_at:]):
            return "LATER_ENTRIES"
        last = self._events[-1] if self._events else None
        if not (isinstance(last, NavEvent) and last.date == date):
            return "NAV_NOT_LAST"
        if self.next_settlement_date(date) is not None:
            return "UNSETTLED"
        return None

    def close_day(self, date: dt.date) -> NavRow:
        """R-77: close the books through `date`, right after that day's NAV. Returns the NAV it closed at.

        A day is closed only as the last word on it: its NAV is the latest event, nothing of a
        later day has been booked and nothing due is unsettled. So the events up to the close
        are exactly the books of that day (ABOR), and `abor()` can rebuild them at any time."""
        reason = self.close_blocker(date)
        if reason:
            raise CannotCloseError(date, reason)
        self._record(DayClosedEvent(date))
        return self._s.closed_days[date]

    # ----- queries -----

    @property
    def events(self) -> tuple[Event, ...]:
        return tuple(self._events)

    @property
    def closed_through(self) -> dt.date | None:
        """The last closed date (R-77), or None while nothing is closed."""
        return self._s.closed_through

    def is_closed(self, date: dt.date) -> bool:
        return self._s.closed_through is not None and date <= self._s.closed_through

    def closed_days(self) -> dict[dt.date, NavRow]:
        """Every closed date with the NAV it was closed at, oldest first."""
        return dict(self._s.closed_days)

    def unclosed_events(self) -> tuple[Event, ...]:
        """The events after the last close: all that IBOR holds and ABOR does not (D6)."""
        return tuple(self._events[self._s.closed_at:])

    def last_entry_date(self) -> dt.date | None:
        """The latest date anything is booked on. Cash is not booked behind it (R-56)."""
        return self._s.last_entry

    def open_day(self) -> dt.date | None:
        """The date a correction is booked on (R-78): the business day after the last close,
        or the latest day that already has entries when the books have moved on since."""
        if self._s.closed_through is None:
            return None
        first = self.calendar.add_business_days(self._s.closed_through, 1)
        return max([first, *(book_date(e) for e in self._events[self._s.closed_at:])])

    def abor(self, date: dt.date | None = None) -> "Ledger | None":
        """The books as the close of `date` left them (default: the last close), or None when
        that day was never closed. A replay of the events up to that close, nothing else."""
        date = date or self._s.closed_through
        for n, ev in enumerate(self._events, 1):
            if isinstance(ev, DayClosedEvent) and ev.date == date:
                return Ledger.replay(self._events[:n], self.calendar, self.fees, self.instruments,
                                     self.settlement_cycle, self.sell_cost_v2_from)   # the same R-32 rule date
        return None

    @property
    def journal(self) -> tuple[JournalEntry, ...]:
        return tuple(self._s.journal)

    def position(self, symbol: str) -> Position:
        return self._s.positions.get(symbol, Position())

    def positions(self) -> dict[str, Position]:
        return {k: v for k, v in self._s.positions.items() if v.qty}

    def broker_book_cost(self, symbol: str) -> int:
        """The book cost as the broker counts it (R-110): the same as `position().book_cost`, unless the holding
        was opened at a company book value that differs from the broker's 매입금액. Then the gap is taken off in
        gap carried along: a buy adds the same to both sides, a sell takes the same share off both (moving average)."""
        pos = self.position(symbol)
        return pos.book_cost - (self._s.opening_gaps.get(symbol, 0) if pos.qty else 0)

    def settled_qty(self, symbol: str, as_of: dt.date) -> int:
        """Shares of `symbol` that had settled by `as_of`: the holding a record date counts (R-58).
        A buy counts from its settlement date, a sell stops counting on its own. A split in effect by then
        restates what was traded before its day (R-126), bonus shares count from the day they are listed."""
        parts: list[tuple[dt.date, int]] = []      # (the day it was traded or took effect, shares ±)
        for ev in self._events:
            if getattr(ev, "symbol", None) != symbol:
                continue
            if isinstance(ev, OpeningPositionEvent) and ev.date <= as_of:
                parts.append((ev.date, ev.qty))
            elif isinstance(ev, ExecutionEvent) and self._s.results[ev.exec_id].settle_date <= as_of:
                parts.append((ev.trade_date, ev.qty if ev.side is Side.BUY else -ev.qty))
            elif isinstance(ev, ShareChangeEvent) and ev.effective <= as_of:
                if ev.kind == "SPLIT":             # what was traded on its day or later is in new shares already
                    old = sum(q for day, q in parts if day < ev.effective)
                    parts = [(day, q) for day, q in parts if day >= ev.effective]
                    parts.append((dt.date.min, old * (ev.base_qty + ev.qty_delta) // ev.base_qty))
                else:
                    parts.append((ev.effective, ev.qty_delta))
        return sum(q for _, q in parts)

    def qty_before(self, symbol: str, day: dt.date) -> int:
        """Shares of `symbol` held when `day` began, by trade date: what a split effective that day restates."""
        qty = 0
        for ev in self._events:
            if getattr(ev, "symbol", None) != symbol:
                continue
            if isinstance(ev, OpeningPositionEvent) and ev.date < day:
                qty += ev.qty
            elif isinstance(ev, ExecutionEvent) and ev.trade_date < day:
                qty += ev.qty if ev.side is Side.BUY else -ev.qty
            elif isinstance(ev, ShareChangeEvent) and ev.effective < day:
                qty += ev.qty_delta
        return qty

    def share_changes(self) -> dict[int, ShareChangeEvent]:
        """Every share change booked in this account, by corporate action id, in booking order (R-126)."""
        return dict(self._s.share_changes)

    def dividends(self) -> dict[int, Dividend]:
        """Every corporate action booked in this account, by id, in booking order."""
        return dict(self._s.dividends)

    def adjustments(self) -> dict[int, Adjustment]:
        """Every adjustment booked in this account, by id, in booking order (R-66)."""
        return dict(self._s.adjustments)

    def account_balance(self, account: Account) -> int:
        s = self._s
        for e in s.journal[s.summed:]:
            for ln in e.lines:
                dr, cr = s.sums.get(ln.account, (0, 0))
                s.sums[ln.account] = (dr + ln.debit, cr + ln.credit)
        s.summed = len(s.journal)
        dr, cr = s.sums.get(account, (0, 0))
        return dr - cr if account.normal_side == "D" else cr - dr

    def cash_balance(self) -> int:
        return self.account_balance(Account.CASH)

    def pending_settlement_net(self) -> int:
        return sum(s.signed for s in self._s.settlements.values() if not s.settled)

    def pending_settlements(self) -> list[Settlement]:
        """Booked trades not settled yet, by settlement date (copies: changing them changes nothing)."""
        return sorted((replace(s) for s in self._s.settlements.values() if not s.settled),
                      key=lambda s: (s.settle_date, s.exec_id))

    def withdrawable(self) -> int:
        """R-64 출금가능금액: the cash that can leave now without any booked trade falling short
        on its settlement date. The lowest point of 예수금 from today to the last settlement."""
        cash = low = self.cash_balance()
        by_date: dict[dt.date, int] = {}
        for s in self.pending_settlements():
            by_date[s.settle_date] = by_date.get(s.settle_date, 0) + s.signed
        for date in sorted(by_date):
            cash += by_date[date]
            low = min(low, cash)
        return max(low, 0)

    def cash_movements(self) -> list[CashMovement]:
        """Every deposit, withdrawal and transfer, with the units each issued or redeemed."""
        return list(self._s.movements)

    def projected_cash(self) -> int:
        """Cash after every booked trade settles (증권사 D+2 예수금, D+1 after a T+1 cutover)."""
        return self.cash_balance() + self.pending_settlement_net()

    def nav_steps(self) -> list[tuple[NavRow, tuple[JournalEntry, ...]]]:
        """Every recorded NAV with the journal entries booked after the NAV before it, in recording
        order: what the books say moved net assets from one NAV to the next (STP-2210)."""
        led = Ledger(self.calendar, self.fees, self.instruments, self.settlement_cycle, self.sell_cost_v2_from)
        steps, since = [], 0
        for ev in self._events:
            led._record(ev)
            if isinstance(ev, NavEvent):
                journal = led.journal
                steps.append((led._nav_row(ev.date, dict(ev.closes), dict(ev.navs)), journal[since:]))
                since = len(journal)
        return steps

    @property
    def units(self) -> int:
        return self._s.units

    def nav_history(self) -> list[NavRow]:
        """Every recorded NAV as it stood on its own day (replays the events in order)."""
        led = Ledger(self.calendar, self.fees, self.instruments, self.settlement_cycle, self.sell_cost_v2_from)
        rows: dict[dt.date, NavRow] = {}
        for ev in self._events:
            led._record(ev)
            if isinstance(ev, NavEvent):   # struck again before the close (R-75): the last one is the day's NAV
                rows[ev.date] = led._nav_row(ev.date, dict(ev.closes), dict(ev.navs))
        return list(rows.values())

    @classmethod
    def replay(cls, events, calendar, fees, instruments,
               settlement_cycle: SettlementCycle = SettlementCycle.t_plus(2),
               sell_cost_v2_from: dt.date = SELL_COST_V2_FROM) -> "Ledger":
        led = cls(calendar, fees, instruments, settlement_cycle, sell_cost_v2_from)
        for ev in events:
            led._record(ev)
        return led

    # ----- event application -----

    def _record(self, ev: Event) -> None:
        if self._halted:
            raise LedgerHaltedError(self._halted)
        if self.is_closed(book_date(ev)):   # R-78, also on replay: a stream that books into a closed day is refused
            raise ClosedDayError(f"{type(ev).__name__} dated {book_date(ev)}: the books are closed "
                                 f"through {self._s.closed_through}")
        n = len(self._s.journal)
        try:
            self._apply(ev)
        except Exception as exc:
            # An event is applied whole or not at all (R-04). Every rule is checked before the first change,
            # so a refusal leaves no trace; if one ever leaves an entry behind, the books in memory are no
            # longer what the stored events say, and nothing more may be written on top of them.
            if len(self._s.journal) != n:
                self._halted = f"{type(ev).__name__} was applied in part: {exc!r}"
                raise LedgerHaltedError(self._halted) from exc
            raise
        self._events.append(ev)
        if self._s.last_entry is None or book_date(ev) > self._s.last_entry:
            self._s.last_entry = book_date(ev)
        new_entries = tuple(self._s.journal[n:])
        self._s.entry_events.extend([len(self._events) - 1] * len(new_entries))
        for listener in self._listeners:
            try:
                listener(self, len(self._events), ev, new_entries)
            except Exception as exc:
                self._halted = f"listener failed at seq {len(self._events)}: {exc!r}"
                raise LedgerHaltedError(self._halted) from exc

    def execution_result(self, exec_id: str) -> ExecutionResult:
        return self._s.results[exec_id]

    def _apply(self, ev: Event) -> None:
        match ev:
            case DepositEvent():
                self._apply_cash_in(ev, "DEPOSIT", "")
            case TransferInEvent():
                self._apply_cash_in(ev, "TRANSFER_IN", transfer_ref(ev.transfer_id), ev.transfer_id, ev.from_account)
            case WithdrawalEvent():
                self._apply_cash_out(ev, "WITHDRAWAL", "")
            case TransferOutEvent():
                self._apply_cash_out(ev, "TRANSFER_OUT", transfer_ref(ev.transfer_id), ev.transfer_id, ev.to_account)
            case OpeningPositionEvent():
                self._apply_opening(ev)
            case ExecutionEvent():
                self._apply_execution(ev)
            case SettlementEvent():
                self._apply_settlement(ev)
            case CostCorrectionEvent():
                self._apply_cost_correction(ev)
            case RevaluationEvent():
                self._apply_revaluation(ev)
            case NavEvent():
                self._s.last_nav_row = self._nav_row(ev.date, dict(ev.closes), dict(ev.navs))
                self._s.navs.append((ev.date, self._s.last_nav_row.nav_per_1000))
            case DividendAccrualEvent():
                self._s.dividends[ev.action_id] = Dividend(ev.action_id, ev.symbol, ev.qty, ev.gross, ev.date)
                self._s.journal.append(entry(ev.date, "DIVIDEND_ACCRUAL", dividend_ref(ev.action_id),
                                             Dr(Account.DIVIDEND_RECEIVABLE, ev.gross),
                                             Cr(self.income_account(ev.symbol), ev.gross)))   # R-57
            case DividendPaymentEvent():
                self._apply_dividend_payment(ev)
            case DividendCancelEvent():
                d = self._s.dividends[ev.action_id]
                self._s.dividends[ev.action_id] = replace(d, canceled_on=ev.date)
                self._s.journal.append(entry(ev.date, "DIVIDEND_CANCEL", dividend_ref(ev.action_id),
                                             Dr(self.income_account(d.symbol), d.accrued),
                                             Cr(Account.DIVIDEND_RECEIVABLE, d.accrued)))
            case AdjustmentEvent():
                self._apply_adjustment(ev)
            case AdjustmentCancelEvent():
                a, booked = self._s.adjustments[ev.adjustment_id], self._s.adjustment_entries[ev.adjustment_id]
                self._s.adjustments[ev.adjustment_id] = replace(a, canceled_on=ev.date, cancel_memo=ev.memo)
                swapped = tuple(Dr(ln.account, ln.credit) if ln.credit else Cr(ln.account, ln.debit)
                                for ln in booked.lines)
                self._s.journal.append(entry(ev.date, "ADJUSTMENT_CANCEL", booked.source_id, *swapped,
                                             reverses=booked))
            case ShareChangeEvent():   # R-126: the quantity changes, the book cost (and what is below a won) stays
                pos = self.position(ev.symbol)
                self._s.positions[ev.symbol] = Position(pos.qty + ev.qty_delta, pos.book_cost, pos.exact)
                self._s.share_changes[ev.action_id] = ev
            case BookCashMoveEvent():   # R-120 v1.85: the books move, the account does not
                self._s.book_cash_moves[ev.move_id] = ev
            case TermPlacementEvent():
                h = self._s.terms.get(ev.holding_id)
                rate = Decimal(ev.rate)
                if h is None:
                    h = TermHolding(ev.holding_id, ev.product_id, ev.book, ev.date, ev.maturity, rate)
                elif h.closed_on or ev.date < h.segments[-1][0]:
                    raise ProductError(f"{ev.holding_id}: {ev.date}에는 추가 입금을 받을 수 없어요")
                principal = h.principal + ev.amount
                self._s.terms[ev.holding_id] = replace(h, principal=principal,
                                                       segments=h.segments + ((ev.date, principal, h.rate),))
                self._s.journal.append(entry(ev.date, "TERM_PLACEMENT", ev.holding_id,
                                             Dr(Account.TERM_DEPOSIT, ev.amount), Cr(Account.CASH, ev.amount)))
            case TermRateEvent():
                h = self._s.terms[ev.holding_id]
                self._s.terms[ev.holding_id] = replace(
                    h, rate=Decimal(ev.rate), segments=h.segments + ((ev.date, h.principal, Decimal(ev.rate)),))
            case TermAccrualEvent():
                for hid, amount in ev.accruals:
                    h = self._s.terms[hid]
                    self._s.terms[hid] = replace(h, accrued=h.accrued + amount, accrued_total=h.accrued_total + amount)
                    self._s.journal.append(entry(ev.date, "TERM_ACCRUAL", hid,
                                                 Dr(Account.ACCRUED_INTEREST, amount),
                                                 Cr(Account.INTEREST_INCOME, amount)))
            case TermRedemptionEvent():
                self._apply_term_redemption(ev)
            case FundTradeEvent():
                self._apply_fund_trade(ev)
            case FundReinvestEvent():
                h = self._s.funds[ev.holding_id]
                net = ev.gross - ev.tax
                self._s.funds[ev.holding_id] = replace(h, units=h.units + ev.units, book_cost=h.book_cost + net,
                                                       exact=h.exact_cost + net)
                self._s.journal.append(entry(ev.date, "FUND_REINVEST", ev.holding_id,
                                             Dr(Account.FUND, net), Dr(Account.PREPAID_TAX, ev.tax),
                                             Cr(Account.DISTRIBUTION_INCOME, ev.gross)))
            case DayClosedEvent():
                self._s.closed_through = ev.date
                self._s.closed_days[ev.date] = self._s.last_nav_row
                self._s.closed_at = len(self._events) + 1   # this event is appended right after it is applied

    def income_account(self, symbol: str) -> Account:
        """Chart v2: an ETF pays a distribution (분배금수익 4050), a share a dividend (배당금수익 4030)."""
        inst = self.instruments.get(symbol)
        return Account.DISTRIBUTION_INCOME if inst is not None and inst.asset_type.value == "ETF" else Account.DIVIDEND_INCOME

    def _apply_dividend_payment(self, ev: DividendPaymentEvent) -> None:
        d = self._s.dividends.get(ev.action_id) or Dividend(ev.action_id, ev.symbol)
        if d.status != "ACCRUED" and ev.action_id in self._s.dividends:
            raise DividendError(f"corporate action {ev.action_id} is already {d.status}")
        more = ev.gross - d.accrued   # paid more (or less) than recognised: the income follows the payment
        self._s.dividends[ev.action_id] = replace(d, paid_gross=ev.gross, tax=ev.tax, paid_on=ev.date)
        income = self.income_account(ev.symbol)
        self._s.journal.append(entry(ev.date, "DIVIDEND", dividend_ref(ev.action_id),
                                     Dr(Account.CASH, ev.gross - ev.tax), Dr(Account.PREPAID_TAX, ev.tax),
                                     Cr(Account.DIVIDEND_RECEIVABLE, d.accrued),
                                     Cr(income, max(more, 0)),
                                     Dr(income, max(-more, 0))))   # R-57, R-23

    def _apply_term_redemption(self, ev: TermRedemptionEvent) -> None:
        h = self._s.terms[ev.holding_id]
        if h.closed_on or ev.principal > h.principal:
            raise ProductError(f"{ev.holding_id}: 원금 {ev.principal:,}을 돌려받을 수 없어요 (남은 원금 {h.principal:,})")
        left = h.principal - ev.principal
        closing = left == 0
        cleared = h.accrued if closing else min(h.accrued, ev.interest)   # 끝나는 계약은 남은 미수수익을 모두 지워요
        more = ev.interest - cleared
        segments = h.segments if closing or not ev.principal else h.segments + ((ev.date, left, h.rate),)
        self._s.terms[ev.holding_id] = replace(
            h, principal=left, accrued=h.accrued - cleared, received=h.received + ev.interest, tax=h.tax + ev.tax,
            segments=segments, closed_on=ev.date if closing else None)
        self._s.journal.append(entry(ev.date, "TERM_REDEMPTION", ev.holding_id,
                                     Dr(Account.CASH, ev.principal + ev.interest - ev.tax),
                                     Dr(Account.PREPAID_TAX, ev.tax),
                                     Cr(Account.TERM_DEPOSIT, ev.principal),
                                     Cr(Account.ACCRUED_INTEREST, cleared),
                                     Cr(Account.INTEREST_INCOME, max(more, 0)),
                                     Dr(Account.INTEREST_INCOME, max(-more, 0))))

    def _apply_fund_trade(self, ev: FundTradeEvent) -> None:
        h = self._s.funds.get(ev.holding_id) or FundHolding(ev.holding_id, ev.product_id, ev.book, ev.date)
        if ev.side is Side.BUY:
            net = ev.amount
            self._s.funds[ev.holding_id] = replace(h, units=h.units + ev.units, book_cost=h.book_cost + ev.amount,
                                                   exact=h.exact_cost + ev.amount)
            kind = "FUND_SUBSCRIPTION"
            lines = (Dr(Account.FUND, ev.amount), Cr(Account.BUY_PAYABLE, ev.amount))
        else:
            if ev.units > h.units:
                raise ProductError(f"{ev.holding_id}: 환매 {ev.units:,}좌가 보유 {h.units:,}좌보다 많아요")
            left = h.units - ev.units
            exact = h.exact_cost * left / h.units          # 평균단가는 그대로, 남은 장부금액 절사 (R-32 v2와 같은 규칙)
            cost_of_sale = h.book_cost - int(exact)
            pnl = ev.amount - cost_of_sale
            net = ev.amount - ev.tax
            self._s.funds[ev.holding_id] = replace(h, units=left, book_cost=h.book_cost - cost_of_sale, exact=exact,
                                                   realized=h.realized + pnl)
            kind = "FUND_REDEMPTION"
            lines = (Dr(Account.SELL_RECEIVABLE, net), Dr(Account.PREPAID_TAX, ev.tax),
                     Cr(Account.FUND, cost_of_sale), Cr(Account.TRADING_GAIN, max(pnl, 0)),
                     Dr(Account.TRADING_LOSS, max(-pnl, 0)))
        self._s.journal.append(entry(ev.date, "FUND_SUBSCRIPTION" if kind == "FUND_SUBSCRIPTION" else "FUND_REDEMPTION",
                                     ev.trade_id, *lines))
        self._s.fund_trades[ev.trade_id] = ev
        self._s.settlements[ev.trade_id] = Settlement(ev.trade_id, ev.date, ev.settle_date, ev.side, net)

    def _revalue_funds(self, date: dt.date, navs: dict[str, Decimal]) -> None:
        """수익증권 기준가 평가 (R-133): 계약마다 직전 평가 전표를 되돌리고 좌수 × 기준가 ÷ 1,000 − 장부금액을 새로 잡아요."""
        for hid, prev in list(self._s.fund_valuations.items()):
            swapped = tuple(Dr(ln.account, ln.credit) if ln.credit else Cr(ln.account, ln.debit) for ln in prev.lines)
            self._s.journal.append(entry(date, "FUND_VALUATION_REVERSAL", hid, *swapped, reverses=prev))
            del self._s.fund_valuations[hid]
        for hid, h in self._s.funds.items():
            if not h.units:
                continue
            diff = fund_value(h.units, navs[h.product_id]) - h.book_cost
            if diff:
                if diff > 0:
                    lines = (Dr(Account.FUND_VALUATION, diff), Cr(Account.VALUATION_GAIN, diff))
                else:
                    lines = (Dr(Account.VALUATION_LOSS, -diff), Cr(Account.FUND_VALUATION, -diff))
                e = entry(date, "FUND_VALUATION", hid, *lines)
                self._s.journal.append(e)
                self._s.fund_valuations[hid] = e
        self._s.fund_navs = dict(navs)

    def _apply_adjustment(self, ev: AdjustmentEvent) -> None:
        income, expense = ADJUSTMENT_ACCOUNTS[ev.reason]
        if ev.amount > 0:   # cash in: what is withheld never arrives
            lines = (Dr(Account.CASH, ev.amount - ev.tax), Dr(Account.PREPAID_TAX, ev.tax), Cr(income, ev.amount))
        else:
            lines = (Dr(expense, -ev.amount), Cr(Account.CASH, -ev.amount))
        e = entry(ev.date, "ADJUSTMENT", adjustment_ref(ev.adjustment_id), *lines)
        self._s.journal.append(e)
        self._s.adjustment_entries[ev.adjustment_id] = e
        self._s.adjustments[ev.adjustment_id] = Adjustment(ev.adjustment_id, ev.date, ev.reason, ev.amount, ev.tax,
                                                           ev.memo, ev.recon_result_id)

    def _unit_price(self, date: dt.date) -> Decimal:
        """R-61: money that comes or goes on `date` is priced at the last NAV struck for an earlier
        day. 1,000.00 before the first NAV, and again when no unit is left."""
        if self._s.units:
            for day, nav in reversed(self._s.navs):
                if day < date and nav > 0:
                    return nav
        return INITIAL_NAV

    def _apply_cash_in(self, ev, kind: str, ref: str, transfer_id: int | None = None,
                       counter: str | None = None) -> None:
        nav = self._unit_price(ev.date)
        units = truncate_won(Decimal(ev.amount) / nav * 1000)  # R-61
        self._s.units += units
        self._s.journal.append(entry(ev.date, kind, ref,
                                     Dr(Account.CASH, ev.amount),
                                     Cr(Account.CONTRIBUTED_CAPITAL, ev.amount)))   # R-56
        self._s.movements.append(CashMovement(ev.date, kind, ev.amount, units, nav, transfer_id, counter))

    def _apply_cash_out(self, ev, kind: str, ref: str, transfer_id: int | None = None,
                        counter: str | None = None) -> None:
        nav = self._unit_price(ev.date)
        units = min(self._s.units, truncate_won(Decimal(ev.amount) / nav * 1000))  # R-61
        self._s.journal.append(entry(ev.date, kind, ref,
                                     Dr(Account.CONTRIBUTED_CAPITAL, ev.amount),
                                     Cr(Account.CASH, ev.amount)))   # R-56
        if self._is_empty():   # everything has left: no unit stays behind on a rounding difference
            units = self._s.units
        self._s.units -= units
        self._s.movements.append(CashMovement(ev.date, kind, -ev.amount, -units, nav, transfer_id, counter))

    def _is_empty(self) -> bool:
        """No cash, no holding, nothing to receive or to pay."""
        return not self.positions() and not any(
            self.account_balance(a) for a in (Account.CASH, Account.SELL_RECEIVABLE, Account.BUY_PAYABLE,
                                              Account.DIVIDEND_RECEIVABLE, Account.TERM_DEPOSIT,
                                              Account.ACCRUED_INTEREST, Account.FUND))

    def _apply_opening(self, ev: OpeningPositionEvent) -> None:
        self._s.positions[ev.symbol] = Position(ev.qty, ev.book_cost)
        if ev.broker_cost is not None:
            self._s.opening_gaps[ev.symbol] = ev.book_cost - ev.broker_cost
        self._s.units += truncate_won(Decimal(ev.book_cost) / INITIAL_NAV * 1000)   # before any NAV (R-05)
        self._s.journal.append(entry(ev.date, "OPENING", ev.symbol,
                                     Dr(Account.FVPL_STOCK, ev.book_cost),
                                     Cr(Account.CONTRIBUTED_CAPITAL, ev.book_cost)))

    def _apply_execution(self, ev: ExecutionEvent) -> None:
        inst = self.instruments[ev.symbol]
        gross = ev.qty * ev.price
        is_sell = ev.side is Side.SELL
        c = self.fees.costs(inst, is_sell, gross, ev.trade_date)   # R-111: the account rate on the trade date
        settle_date = self.calendar.settlement_date(ev.trade_date, self.settlement_cycle)
        pos = self.position(ev.symbol)

        if not is_sell:
            net = gross + c.commission  # R-14
            self._s.positions[ev.symbol] = Position(pos.qty + ev.qty, pos.book_cost + gross,
                                                    pos.exact_cost + gross)  # R-31
            cost_of_sale = pnl = None
            lines = [Dr(Account.FVPL_STOCK, gross), Dr(Account.COMMISSION, c.commission),
                     Cr(Account.BUY_PAYABLE, net)]  # R-51
        else:
            net = gross - c.commission - c.taxes  # R-14
            left = pos.qty - ev.qty
            if left == 0:
                cost_of_sale, exact = pos.book_cost, Fraction(0)  # R-33
            elif ev.trade_date >= self.sell_cost_v2_from:
                exact = pos.exact_cost * left / pos.qty   # R-32 v2: 평균단가는 그대로, 잔여 매입금액 절사
                cost_of_sale = pos.book_cost - int(exact)
            else:
                cost_of_sale = truncate_won(Decimal(pos.book_cost) * ev.qty / pos.qty)  # R-32 v1
                exact = Fraction(pos.book_cost - cost_of_sale)
            pnl = gross - cost_of_sale  # R-34
            self._s.positions[ev.symbol] = Position(left, pos.book_cost - cost_of_sale, exact)
            if ev.symbol in self._s.opening_gaps:      # R-110: the sold share of the gap is realized
                gap = self._s.opening_gaps.pop(ev.symbol)
                if pos.qty > ev.qty:
                    self._s.opening_gaps[ev.symbol] = gap - truncate_won(Decimal(gap) * ev.qty / pos.qty)
            lines = [Dr(Account.SELL_RECEIVABLE, net), Dr(Account.COMMISSION, c.commission),
                     Dr(Account.TAXES, c.taxes), Cr(Account.FVPL_STOCK, cost_of_sale),
                     Cr(Account.TRADING_GAIN, max(pnl, 0)), Dr(Account.TRADING_LOSS, max(-pnl, 0))]  # R-53

        late = isinstance(ev, LateExecutionEvent)   # R-78: the entry goes on the open day, marked as a correction
        self._s.journal.append(entry(book_date(ev), "LATE_EXECUTION" if late else "EXECUTION", ev.exec_id, *lines))
        self._s.settlements[ev.exec_id] = Settlement(ev.exec_id, ev.trade_date, settle_date, ev.side, net)
        self._s.results[ev.exec_id] = ExecutionResult(
            ev.exec_id, gross, c.commission, c.tx_tax, c.rural_tax, net, settle_date, cost_of_sale, pnl)

    def _apply_settlement(self, ev: SettlementEvent) -> None:
        s = self._s.settlements[ev.exec_id]
        if s.settled:
            raise ValueError(f"{ev.exec_id} already settled")
        s.settled = True
        if s.side is Side.BUY:
            lines = (Dr(Account.BUY_PAYABLE, s.net), Cr(Account.CASH, s.net))  # R-52
        else:
            lines = (Dr(Account.CASH, s.net), Cr(Account.SELL_RECEIVABLE, s.net))  # R-54
        self._s.journal.append(entry(ev.date, "SETTLEMENT", ev.exec_id, *lines))

    def _apply_cost_correction(self, ev: CostCorrectionEvent) -> None:
        pos = self.position(ev.symbol)
        if not pos.qty:
            raise ValueError(f"{ev.symbol}: 보유하지 않은 종목은 원가를 정정할 수 없어요")
        if ev.amount == 0 or pos.book_cost + ev.amount <= 0:
            raise ValueError(f"{ev.symbol}: 정정 금액이 맞지 않아요 ({ev.amount:+,})")
        book = pos.book_cost + ev.amount
        exact = self._v2_exact(ev.symbol)
        # R-32 v2 정정은 장부금액만이 아니라 원 미만 취득원가도 증권사(평균단가 그대로)와 맞춰요. 버리면 정정 뒤
        # 더 사고 일부 팔 때 다시 1원 차이가 나요. 금액이 v2 결과와 다른 정정이면 정정한 장부금액 그대로.
        self._s.positions[ev.symbol] = Position(pos.qty, book, exact if math.floor(exact) == book else Fraction(book))
        if ev.amount > 0:   # 매도원가를 더 잡았던 만큼 장부금액을 올리고 그만큼 이익
            lines = (Dr(Account.FVPL_STOCK, ev.amount), Cr(Account.TRADING_GAIN, ev.amount))
        else:               # 매도원가를 덜 잡았던 만큼 장부금액을 내리고 그만큼 손실
            lines = (Dr(Account.TRADING_LOSS, -ev.amount), Cr(Account.FVPL_STOCK, -ev.amount))
        self._s.journal.append(entry(ev.date, "COST_CORRECTION", ev.symbol, *lines))

    def _apply_revaluation(self, ev: RevaluationEvent) -> None:
        closes = dict(ev.closes)
        held = self.positions()
        missing = sorted(set(held) - set(closes))
        if missing:   # before the reversal below: a refused revaluation must leave the last one standing
            raise ValueError(f"no close for {', '.join(missing)}: every holding is valued or none is (R-55)")
        navs = {pid: Decimal(nav) for pid, nav in ev.navs}
        no_nav = sorted({h.product_id for h in self._s.funds.values() if h.units} - set(navs))
        if no_nav:
            raise ProductError(f"수익증권 {', '.join(no_nav)}의 기준가가 없어요: 들고 있는 것은 모두 평가해요 (R-55, R-133)")
        prev = self._s.last_valuation
        if prev is not None:
            swapped = tuple(Dr(ln.account, ln.credit) if ln.credit else Cr(ln.account, ln.debit)
                            for ln in prev.lines)
            self._s.journal.append(entry(ev.date, "VALUATION_REVERSAL", prev.source_id, *swapped,
                                         reverses=prev))
            self._s.last_valuation = None
        diff = sum(p.qty * closes[sym] - p.book_cost for sym, p in held.items())
        if diff:
            if diff > 0:
                lines = (Dr(Account.FVPL_VALUATION, diff), Cr(Account.VALUATION_GAIN, diff))
            else:
                lines = (Dr(Account.VALUATION_LOSS, -diff), Cr(Account.FVPL_VALUATION, -diff))
            e = entry(ev.date, "VALUATION", ev.date.isoformat(), *lines)
            self._s.journal.append(e)
            self._s.last_valuation = e
        self._revalue_funds(ev.date, navs)

    def _nav_row(self, date: dt.date, closes: dict[str, int], navs: dict | None = None) -> NavRow:
        cash = self.cash_balance()
        recv = self.account_balance(Account.SELL_RECEIVABLE) + self.account_balance(Account.DIVIDEND_RECEIVABLE)
        pay = self.account_balance(Account.BUY_PAYABLE)
        mv = sum(p.qty * closes[sym] for sym, p in self.positions().items())
        products = self.product_value(None if navs is None else {**self._s.fund_navs, **navs})   # R-133
        net = cash + recv - pay + mv + products  # R-60
        units = self._s.units
        per1000 = round2(Decimal(net) / units * 1000) if units else INITIAL_NAV  # R-62
        return NavRow(date, cash, recv, pay, mv, net, units, per1000, products)
