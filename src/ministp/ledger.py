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

from . import asset_rules
from .accounting import Account, Cr, Dr, JournalEntry, entry
from .calendar import BusinessCalendar, SettlementCycle
from .fees import FeeSchedule, dividend_withholding
from .instruments import AssetType, Instrument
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


class BehindBooksError(ValueError):
    """R-55, R-57 (v1.93): a valuation, a NAV or a dividend dated before the last entry of the books. The books
    have moved on: what is held now is not what was held that day, and the NAVs struck since did not know it."""


class BondLedgerError(ValueError):
    """R-135~R-139: a bond event the books cannot take (not held, a paid period, interest still to settle)."""


class TermError(ValueError):
    """R-164: a step of a short-term product contract (RP·발행어음·CP) the books cannot take: a contract number
    used twice, more principal than is left, a date before the contract's last change."""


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
    """`bond_prices` (R-139): (종목, 액면 1만원당 가격) of every bond held, the price as text so a decimal
    stays what it was. Empty for an account without bonds, and then left out of the stored payload."""
    date: dt.date
    closes: tuple[tuple[str, int], ...]
    bond_prices: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class NavEvent:
    date: dt.date
    closes: tuple[tuple[str, int], ...]
    bond_prices: tuple[tuple[str, str], ...] = ()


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


@dataclass(frozen=True)
class BondExecutionEvent:
    """R-135: a bond fill. The quantity is face value (액면), the price is per 10,000원 of face and includes
    accrued interest, so the event carries how much of the amount is accrued interest (`accrued`) and the
    coupon date that interest belongs to (`period_end`): the ledger holds no cashflow table. The commission
    and, on a sell, the tax withheld on the holding-period interest are the numbers of the fill (D10).

    `booked_on`: set for a fill of a closed day (R-78), the open day its entry is dated."""
    exec_id: str
    trade_date: dt.date
    symbol: str
    side: Side
    face: int
    price: str
    accrued: int
    period_end: dt.date
    commission: int
    tax: int = 0
    booked_on: dt.date | None = None


@dataclass(frozen=True)
class BondAccrualEvent:
    """R-136: interest earned since the last accrual (차 미수수익 / 대 이자수익). `amount` is the day's target
    for the coupon period ending `period_end` less what is already carried, so it can be negative."""
    date: dt.date
    symbol: str
    period_end: dt.date
    amount: int


@dataclass(frozen=True)
class BondCouponEvent:
    """R-137: the coupon of the period ending `period_end` arrives, less the tax withheld."""
    date: dt.date
    symbol: str
    period_end: dt.date
    gross: int
    tax: int = 0


@dataclass(frozen=True)
class BondRedemptionEvent:
    """R-138: the principal comes back at maturity and the holding ends. `face` is the face value redeemed:
    all that is held."""
    date: dt.date
    symbol: str
    face: int
    principal: int


# ---------- 단기금융 (R-164): RP·발행어음·CP·전단채·CD 계약 ----------
# 증권사 화면·지점에서 거래하고 원장에는 등록해요(Open API에 주문이 없어요). 넣는 순간 전표가 돼요(D10). 계약 하나는
# 계약번호(holding_id) 하나이고 계좌의 기본 장부에 실려요. 이율은 문자열(Decimal)로 실어요.

@dataclass(frozen=True)
class TermPlacementEvent:
    """가입 (차 단기금융상품 / 대 증권예치금). 이미 있는 계약번호면 추가 입금이고, 만기가 없는 계약(수시 RP)만 받아요.
    `rate`는 연 이율 %, `maturity`는 만기일(그날은 이자가 붙지 않아요). `maturity_amount`는 할인 상품(CP·전단채·CD)의
    만기 액면: 주면 이자는 (액면 − 매입금액)을 날수로 나눠 매일 쌓여요."""
    date: dt.date
    holding_id: str
    product_id: str
    amount: int
    rate: str
    maturity: dt.date | None = None
    maturity_amount: int | None = None
    units: int | None = None          # R-167 MMF: 산 좌수 (이율은 0, 만기 없음)


@dataclass(frozen=True)
class TermRateEvent:
    """약정 이율이 `date`부터 바뀜 (수시 RP). 전표는 없고 그날부터의 이자 발생만 달라져요."""
    date: dt.date
    holding_id: str
    rate: str


@dataclass(frozen=True)
class TermAccrualEvent:
    """`date`까지의 이자 발생 (계약마다 차 미수수익 / 대 이자수익). `accruals`는 (계약번호, 금액): 그날까지의 누적 이자
    (원 미만 절사) − 이미 잡은 금액."""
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
    units: int | None = None          # R-167 MMF: 환매한 좌수. `principal`은 그 좌수의 매입원가, `interest`는 환매 손익(음수 가능)


@dataclass(frozen=True)
class TermPriceEvent:
    """R-167 MMF 기준가 반영 (1,000좌당 `price`원). 평가금액(좌수 × 기준가 ÷ 1,000, 원 미만 절사)과 장부금액(매입원가 +
    평가조정)의 차이를 평가조정으로 (차 단기금융상품 평가조정 / 대 평가이익, 내리면 반대). `amount`는 그 차이."""
    date: dt.date
    holding_id: str
    price: str
    amount: int


Event = (DepositEvent | OpeningPositionEvent | ExecutionEvent | SettlementEvent | CostCorrectionEvent | RevaluationEvent | NavEvent
         | LateExecutionEvent | DayClosedEvent | DividendAccrualEvent | DividendPaymentEvent | DividendCancelEvent
         | WithdrawalEvent | TransferOutEvent | TransferInEvent | AdjustmentEvent | AdjustmentCancelEvent
         | ShareChangeEvent | BookCashMoveEvent
         | BondExecutionEvent | BondAccrualEvent | BondCouponEvent | BondRedemptionEvent
         | TermPlacementEvent | TermRateEvent | TermAccrualEvent | TermRedemptionEvent | TermPriceEvent)


BOND_EVENTS = (BondExecutionEvent, BondAccrualEvent, BondCouponEvent, BondRedemptionEvent)
BOND_VALUATION_KINDS = ("BOND_VALUATION", "BOND_VALUATION_REVERSAL")
TERM_EVENTS = (TermPlacementEvent, TermRateEvent, TermAccrualEvent, TermRedemptionEvent, TermPriceEvent)


def bond_coupon_ref(symbol: str, period_end: dt.date) -> str:
    """The `source_id` of a coupon's journal entry: one per bond and coupon date."""
    return f"{symbol}-{period_end:%Y%m%d}"


def _bond_prices(prices: dict | None) -> tuple[tuple[str, str], ...]:
    """Bond prices as an event stores them: sorted, each price as plain decimal text."""
    out = []
    for sym, p in sorted((prices or {}).items()):
        p = Decimal(str(p))
        if p <= 0:
            raise ValueError(f"{sym}: bond price must be positive")
        out.append((sym, format(p, "f")))
    return tuple(out)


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
    if isinstance(ev, BondExecutionEvent):
        return ev.booked_on or ev.trade_date
    return ev.date


# Events that change no holding (quantity, book cost): `Ledger._v2_positions` replays without them.
_NO_HOLDING_CHANGE = (CostCorrectionEvent, RevaluationEvent, NavEvent, SettlementEvent, DayClosedEvent)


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
class BondPosition:
    """A bond holding of the account (R-135). `book_cost` is the cost without accrued interest (1300);
    the interest sits in 미수수익 (1050) in two parts: `accrued` for the coupon period ending `period_end`,
    and `coupon_due` for a period that has ended and whose coupon has not arrived yet."""
    face: int = 0
    book_cost: int = 0
    exact: Fraction | None = field(default=None, compare=False)
    accrued: int = 0
    period_end: dt.date | None = None
    coupon_due: int = 0
    paid_through: dt.date | None = None    # the last coupon date paid (R-137): nothing more is booked into it
    # 미수수익 가운데 살 때 치른 경과이자 (보유기간 이자가 아닌 부분, 원천징수 추정에 써요 R-137): 이번 기간분과 받을 이표분
    bought: int = 0
    due_bought: int = 0

    @property
    def exact_cost(self) -> Fraction:
        return Fraction(self.book_cost) if self.exact is None else self.exact

    @property
    def receivable(self) -> int:
        """미수수익 (1050) this holding carries."""
        return self.accrued + self.coupon_due

    def rolled(self, period_end: dt.date, symbol: str = "") -> "BondPosition":
        """The holding as an event of the coupon period ending `period_end` finds it: interest of an earlier
        period stops accruing and waits for its coupon."""
        if self.paid_through is not None and period_end <= self.paid_through:
            raise BondLedgerError(f"{symbol}: {period_end} 지급분 이자는 이미 받았어요")
        if self.period_end is None or period_end == self.period_end:
            return replace(self, period_end=period_end)
        if period_end < self.period_end:
            raise BondLedgerError(f"{symbol}: 이자 기간이 거꾸로예요 ({period_end} < {self.period_end})")
        return replace(self, coupon_due=self.coupon_due + self.accrued, accrued=0, period_end=period_end,
                       due_bought=self.due_bought + self.bought, bought=0)


BOND_MOVE_KINDS = ("BUY", "SELL", "ACCRUAL", "COUPON", "REDEMPTION")   # 공통코드 BOND_MOVE_KIND


@dataclass(frozen=True)
class BondMove:
    """What one bond event did to a holding: a row of the bond position ledger (채권 보유 원장, ERD v2.40)."""
    date: dt.date             # 체결은 매매일, 그 밖에는 이벤트 날짜
    symbol: str
    kind: str                 # BOND_MOVE_KINDS
    ref_id: str               # 체결번호, 이표는 종목-지급일
    face_delta: int
    cost_delta: int           # 1300 장부금액 변동 (경과이자 제외)
    accrued_delta: int        # 1050 미수수익 변동
    realized_pnl: int | None  # 매도·상환의 처분손익
    interest: int = 0         # 이 이벤트가 잡은 이자수익 (4040)
    tax: int = 0              # 원천징수세액 (1040)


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


DAYS_IN_YEAR = 365                     # R-164: 이자 일수 기준 (원화 RP·발행어음·CP)
INTEREST_TAX_RATES = (Decimal("0.14"), Decimal("0.014"))   # 법인 이자 원천징수: 법인세, 지방소득세


def interest_withholding(gross: int) -> int:
    """R-164: 이자 원천징수의 기본값. 법인세 14%와 지방소득세 1.4%를 각각 10원 미만 절사. 실제로 뗀 금액이 다르면
    입력할 때 적어요."""
    return sum(truncate_won(gross * r) // 10 * 10 for r in INTEREST_TAX_RATES) if gross > 0 else 0


TERM_MOVE_KINDS = ("PLACE", "RATE", "ACCRUAL", "REDEEM", "PRICE")   # 공통코드 TERM_MOVE_KIND


@dataclass(frozen=True)
class TermHolding:
    """단기금융 계약 하나 (원리금형, 상각후원가)."""
    holding_id: str
    product_id: str
    opened_on: dt.date
    maturity: dt.date | None
    rate: Decimal                       # 지금 약정 이율 (연 %)
    maturity_amount: int | None = None  # 할인 상품의 만기 액면
    principal: int = 0                  # 남은 원금 (1200)
    accrued: int = 0                    # 아직 받지 않은 발생 이자 (1050)
    accrued_total: int = 0              # 지금까지 발생시킨 이자 합 (누적 목표와 비교하는 값)
    received: int = 0                   # 받은 세전 이자 합
    tax: int = 0                        # 원천징수 합
    segments: tuple[tuple[dt.date, int, Decimal], ...] = ()   # (그날부터, 원금, 이율): 이자 계산 구간
    closed_on: dt.date | None = None
    units: int = 0                      # R-167 MMF: 남은 좌수 (MMF가 아니면 0)
    valuation: int = 0                  # R-167 MMF: 평가조정 (1210), 평가금액 − 매입원가
    price: Decimal | None = None        # R-167 MMF: 마지막으로 반영한 기준가 (1,000좌당)
    priced_on: dt.date | None = None

    @property
    def is_fund(self) -> bool:
        """좌수로 사고파는 계약(MMF). 이자 대신 기준가로 평가해요."""
        return self.units > 0 or self.price is not None

    def interest_through(self, date: dt.date) -> int:
        """가입일부터 `date`까지(그날 포함) 약정대로 붙는 이자의 누적, 원 미만 절사. 만기일부터는 붙지 않아요."""
        end = date + dt.timedelta(days=1)
        if self.maturity is not None:
            end = min(end, self.maturity)
        if self.maturity_amount is not None:     # 할인 상품: 할인액을 날수로 고르게
            days = (self.maturity - self.opened_on).days
            gone = max((end - self.opened_on).days, 0)
            return (self.maturity_amount - self.segments[0][1]) * gone // days
        total = Fraction(0)
        for i, (start, principal, rate) in enumerate(self.segments):
            stop = min(end, self.segments[i + 1][0]) if i + 1 < len(self.segments) else end
            if stop > start:
                total += Fraction(principal) * Fraction(rate) * (stop - start).days / (100 * DAYS_IN_YEAR)
        return math.floor(total)

    @property
    def value(self) -> int:
        """원금 + 미수수익 (MMF는 매입원가 + 평가조정): 순자산에 들어가는 금액."""
        return self.principal + self.accrued + self.valuation


def mmf_value(units: int, price: Decimal) -> int:
    """R-167 MMF 평가금액: 좌수 × 1,000좌당 기준가 ÷ 1,000, 원 미만 절사."""
    return math.floor(Fraction(units) * Fraction(price) / 1000)


def fund_cost(h: "TermHolding", units: int) -> int:
    """R-167 MMF 환매 좌수의 매입원가: 남은 원가 × 좌수 비율(원 미만 절사), 전부면 남은 원가 그대로."""
    return h.principal if units >= h.units else h.principal * units // h.units


@dataclass(frozen=True)
class TermMove:
    """단기금융 이벤트 하나가 계약에 한 일: 단기금융 보유 원장의 한 줄 (ERD v2.56)."""
    date: dt.date
    holding_id: str
    kind: str                 # TERM_MOVE_KINDS
    principal_delta: int      # 1200 단기금융상품 변동
    accrued_delta: int        # 1050 미수수익 변동
    interest: int = 0         # 이 이벤트가 잡은 이자수익 (4040), MMF는 환매 손익 (4050)
    tax: int = 0              # 원천징수세액 (1040)
    units_delta: int = 0      # R-167 MMF 좌수 변동
    valuation_delta: int = 0  # R-167 MMF 평가조정 (1210) 변동


@dataclass
class _State:
    positions: dict[str, Position] = field(default_factory=dict)
    settlements: dict[str, Settlement] = field(default_factory=dict)
    journal: list[JournalEntry] = field(default_factory=list)
    results: dict[str, ExecutionResult] = field(default_factory=dict)
    units: int = 0
    last_valuation: JournalEntry | None = None
    bonds: dict[str, BondPosition] = field(default_factory=dict)    # R-135: 채권 보유 (주식 positions와 따로)
    last_bond_valuation: JournalEntry | None = None
    last_nav_row: NavRow | None = None
    closed_through: dt.date | None = None                           # R-77: the last closed date
    closed_days: dict[dt.date, NavRow] = field(default_factory=dict)  # closed date -> the NAV it was closed at
    closed_at: int = 0                                              # events up to and including the last close
    closed_positions: dict[str, Position] = field(default_factory=dict)   # the holdings as the last close left them
    dividends: dict[int, Dividend] = field(default_factory=dict)    # corporate action id -> its state here (R-57)
    navs: list[tuple[dt.date, Decimal]] = field(default_factory=list)  # every NAV struck, in order (R-61)
    nav_marks: list[tuple[NavRow, int]] = field(default_factory=list)  # each with the journal length it was struck at
    movements: list[CashMovement] = field(default_factory=list)     # deposits, withdrawals, transfers (R-56)
    adjustments: dict[int, Adjustment] = field(default_factory=dict)   # adjustment id -> its state here (R-66)
    adjustment_entries: dict[int, JournalEntry] = field(default_factory=dict)   # the entry a cancel reverses
    bond_execs: dict[str, list[str]] = field(default_factory=dict)             # bond symbol -> its exec ids
    bond_moves: list[BondMove] = field(default_factory=list)                   # one per bond event, in order
    bond_entries: dict[int, tuple[JournalEntry, ...]] = field(default_factory=dict)   # event position -> its bond entries
    share_changes: dict[int, ShareChangeEvent] = field(default_factory=dict)    # corporate action id -> R-126
    book_cash_moves: dict[int, BookCashMoveEvent] = field(default_factory=dict) # move id -> R-120 v1.85
    # Running debit/credit per account over journal[:summed] (the journal only grows), so a balance
    # costs the entries since the last ask instead of the whole journal: NAV history asks per NAV.
    sums: dict = field(default_factory=dict)
    summed: int = 0
    # R-110: symbol -> book cost − broker 매입금액 still held (an opening at a company book value)
    opening_gaps: dict[str, int] = field(default_factory=dict)
    last_entry: dt.date | None = None    # the latest book date of any event, kept as events are recorded
    terms: dict[str, TermHolding] = field(default_factory=dict)      # R-164: 계약번호 -> 단기금융 계약
    term_moves: list[TermMove] = field(default_factory=list)          # 단기금융 이벤트마다 계약별 줄
    term_entries: dict[int, tuple[JournalEntry, ...]] = field(default_factory=dict)   # event position -> its entries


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
        self._v2: Ledger | None = None    # `_v2_positions`: the v2-rule copy and how many events it has read
        self._v2_done = 0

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
        if self._is_bond(symbol):
            raise BondLedgerError(f"{symbol}: 채권 체결은 execute_bond로 기록해요 (액면·경과이자, R-135)")
        if side is Side.SELL and qty > self.position(symbol).qty:
            raise ShortSellError(f"{symbol}: sell {qty} > held {self.position(symbol).qty}")
        if self.is_closed(trade_date):   # R-78: the day is closed, so this is a correction on the open day
            self._record(LateExecutionEvent(exec_id, trade_date, symbol, side, qty, price, self.open_day()))
        else:
            self._record(ExecutionEvent(exec_id, trade_date, symbol, side, qty, price))
        return self._s.results[exec_id]

    # ----- bonds (R-135~R-139) -----

    def _is_bond(self, symbol: str) -> bool:
        inst = self.instruments.get(symbol)
        return inst is not None and inst.asset_type.value == "BOND"

    def _bond(self, symbol: str) -> None:
        if symbol not in self.instruments:
            raise ValueError(f"unknown instrument {symbol}")
        if not self._is_bond(symbol):
            raise BondLedgerError(f"{symbol}: 채권 종목이 아니에요")

    def execute_bond(self, exec_id: str, trade_date: dt.date, symbol: str, side: Side, face: int,
                     price: Decimal | int | str, accrued: int, period_end: dt.date, commission: int = 0,
                     tax: int = 0) -> ExecutionResult:
        """R-135: book a bond fill. `price` is per 10,000원 of face with accrued interest in it; `accrued` is
        the interest part of the amount and `period_end` the coupon date it belongs to."""
        if exec_id in self._s.results:
            raise ValueError(f"duplicate execution {exec_id}")
        self._bond(symbol)
        price = Decimal(str(price))
        rule = asset_rules.rule_for(AssetType.BOND, trade_date)
        rule.check_qty(face)
        if price <= 0:
            raise ValueError("price must be positive")
        amount = rule.amount(face, price)
        if accrued < 0 or commission < 0 or tax < 0:
            raise ValueError("accrued interest, commission and tax cannot be negative")
        if accrued >= amount:
            raise BondLedgerError(f"{symbol}: 경과이자 {accrued:,}가 체결금액 {amount:,}보다 작아야 해요")
        if period_end <= trade_date:
            raise BondLedgerError(f"{symbol}: 이자 기간의 지급일 {period_end}는 매매일 {trade_date} 뒤여야 해요")
        pos = self.bond_position(symbol).rolled(period_end, symbol)
        if side is Side.SELL:
            if face > pos.face:
                raise ShortSellError(f"{symbol}: sell {face:,} > held {pos.face:,}")
            if commission + tax >= amount:
                raise ValueError("commission and tax must be less than the amount")
        elif tax:
            raise ValueError("a buy has no tax withheld")
        booked_on = self.open_day() if self.is_closed(trade_date) else None   # R-78
        self._record(BondExecutionEvent(exec_id, trade_date, symbol, side, face, format(price, "f"), accrued,
                                        period_end, commission, tax, booked_on))
        return self._s.results[exec_id]

    def accrue_bond(self, date: dt.date, symbol: str, period_end: dt.date, target: int) -> int:
        """R-136: bring the 미수수익 of the coupon period ending `period_end` to `target`, the interest earned
        from the period's start through `date`. Books the difference and returns it (0: nothing to book)."""
        self._bond(symbol)
        if target < 0:
            raise ValueError("the accrual target cannot be negative")
        pos = self.bond_position(symbol).rolled(period_end, symbol)
        if not pos.face:
            raise BondLedgerError(f"{symbol}: 보유하지 않은 채권에는 이자가 발생하지 않아요")
        self.check_not_behind(date, "a bond accrual")
        amount = target - pos.accrued
        if amount:
            self._record(BondAccrualEvent(date, symbol, period_end, amount))
        return amount

    def pay_bond_coupon(self, date: dt.date, symbol: str, period_end: dt.date, gross: int, tax: int = 0) -> None:
        """R-137: the coupon of the period ending `period_end` arrives (차 증권예치금·선납세금 / 대 미수수익)."""
        self._bond(symbol)
        if gross <= 0 or not 0 <= tax < gross:
            raise ValueError("gross must be positive and the tax less than it")
        if date < period_end:
            raise BondLedgerError(f"{symbol}: 이자지급일 {period_end} 전에는 이자를 받을 수 없어요")
        pos = self.bond_position(symbol)
        if pos.paid_through is not None and period_end <= pos.paid_through:
            raise BondLedgerError(f"{symbol}: {period_end} 지급분 이자는 이미 받았어요")
        if pos.period_end is None or period_end > pos.period_end:
            raise BondLedgerError(f"{symbol}: {period_end} 지급분으로 잡은 이자가 없어요")
        self.check_not_behind(date, "a bond coupon")
        self._record(BondCouponEvent(date, symbol, period_end, gross, tax))

    def redeem_bond(self, date: dt.date, symbol: str, principal: int) -> int:
        """R-138: the principal comes back at maturity. Returns the gain or loss against the book cost."""
        self._bond(symbol)
        pos = self.bond_position(symbol)
        if not pos.face:
            raise BondLedgerError(f"{symbol}: 보유하지 않은 채권은 상환할 수 없어요")
        if principal <= 0:
            raise ValueError("principal must be positive")
        if pos.receivable:
            raise BondLedgerError(f"{symbol}: 미수수익 {pos.receivable:,}원이 남아 있어요. 마지막 이자 지급을 먼저 기록해 주세요")
        if any(not s.settled for s in self._s.settlements.values() if s.exec_id in self._s.bond_execs.get(symbol, ())):
            raise BondLedgerError(f"{symbol}: 결제하지 않은 체결이 있어요")
        self.check_not_behind(date, "a bond redemption")
        self._record(BondRedemptionEvent(date, symbol, pos.face, principal))
        return principal - pos.book_cost

    def bond_position(self, symbol: str) -> BondPosition:
        return self._s.bonds.get(symbol, BondPosition())

    def bond_moves(self) -> list[BondMove]:
        """Every bond event's effect on its holding, in booking order (the bond position ledger)."""
        return list(self._s.bond_moves)

    def bond_entries(self, n: int) -> tuple[JournalEntry, ...]:
        """The bond journal entries the event at position `n` of `events` made (none for most events)."""
        return self._s.bond_entries.get(n, ())

    def last_bond_move(self) -> BondMove:
        return self._s.bond_moves[-1]

    def bond_positions(self) -> dict[str, BondPosition]:
        """Bonds held, and bonds sold whose last coupon is still to come."""
        return {k: v for k, v in self._s.bonds.items() if v.face or v.receivable}

    # ----- 단기금융 (R-164) -----

    def place_term(self, date: dt.date, holding_id: str, product_id: str, amount: int, rate: Decimal | str = "0",
                   maturity: dt.date | None = None, maturity_amount: int | None = None,
                   units: int | None = None) -> TermHolding:
        """R-164: 가입 또는 추가 입금 (차 단기금융상품 / 대 증권예치금). 출금가능금액 안에서만.
        R-167 MMF는 `units`(산 좌수)를 주고 이율·만기는 비워요."""
        rate = Decimal(str(rate))
        if amount <= 0 or rate < 0 or not product_id:
            raise TermError("금액은 0보다 크고 이율은 0 이상이어야 해요")
        if units is not None and (units <= 0 or rate or maturity is not None or maturity_amount is not None):
            raise TermError("MMF는 산 좌수(0보다 큼)만 넣고 이율·만기는 비워요")
        h = self._s.terms.get(holding_id)
        if h is None:
            if not holding_id:
                raise TermError("계약번호가 비어 있어요")
            if maturity is not None and maturity <= date:
                raise TermError(f"만기일 {maturity}은 가입일 {date} 뒤여야 해요")
            if maturity_amount is not None and (maturity is None or maturity_amount <= amount or rate):
                raise TermError("할인 상품은 만기일과 매입금액보다 큰 만기 액면이 있고 이율은 비워요")
        else:
            if h.closed_on:
                raise TermError(f"{holding_id}는 {h.closed_on}에 끝난 계약이에요")
            if h.maturity is not None or maturity is not None or maturity_amount is not None:
                raise TermError(f"{holding_id}는 만기가 있는 계약이라 추가 입금을 받지 않아요. 새 계약으로 가입해 주세요")
            if product_id != h.product_id or rate != h.rate:
                raise TermError(f"{holding_id}의 상품·이율과 달라요 (이율 변경은 따로 기록해요)")
            if h.is_fund != (units is not None):
                raise TermError(f"{holding_id}: MMF는 좌수와 함께, 다른 상품은 좌수 없이 넣어요")
            if date < h.segments[-1][0]:
                raise TermError(f"{holding_id}: {date}는 마지막 원금·이율 변경일 {h.segments[-1][0]}보다 앞이에요")
        self.check_cash(date, amount, out=True)
        self._record(TermPlacementEvent(date, holding_id, product_id, amount, format(rate, "f"), maturity,
                                        maturity_amount, units))
        return self._s.terms[holding_id]

    def price_term(self, date: dt.date, holding_id: str, price: Decimal | str) -> tuple[TermHolding, int]:
        """R-167: MMF 기준가(1,000좌당)를 반영해요. 평가금액 − 장부금액을 평가조정으로 잡고 (계약, 그 금액)을 돌려줘요.
        같은 기준가라 바뀔 것이 없으면 기록하지 않아요."""
        h = self._open_term(holding_id)
        price = Decimal(str(price))
        if not h.is_fund:
            raise TermError(f"{holding_id}는 기준가로 평가하는 계약(MMF)이 아니에요")
        if not price.is_finite() or price <= 0:
            raise TermError(f"기준가는 0보다 큰 1,000좌당 금액이에요: {price}")
        if date < h.segments[-1][0] or (h.priced_on is not None and date < h.priced_on):
            raise TermError(f"{holding_id}: {date}는 마지막 기록일보다 앞이에요")
        amount = mmf_value(h.units, price) - h.principal - h.valuation
        if amount == 0 and price == h.price:
            return h, 0
        self.check_not_behind(date, "an MMF price")
        self._record(TermPriceEvent(date, holding_id, format(price, "f"), amount))
        return self._s.terms[holding_id], amount

    def _open_term(self, holding_id: str) -> TermHolding:
        h = self._s.terms.get(holding_id)
        if h is None or h.closed_on:
            raise TermError(f"{holding_id}는 보유 중인 단기금융 계약이 아니에요")
        return h

    def set_term_rate(self, date: dt.date, holding_id: str, rate: Decimal | str) -> TermHolding:
        """R-164: 약정 이율 변경 (만기 없는 계약만). 그날부터의 이자 발생에 쓰여요."""
        h, rate = self._open_term(holding_id), Decimal(str(rate))
        if h.maturity is not None:
            raise TermError(f"{holding_id}는 만기가 있는 계약이라 이율이 바뀌지 않아요")
        if rate < 0 or rate == h.rate:
            raise TermError(f"{holding_id}: 이율 {rate}%는 지금 이율과 같거나 0보다 작아요")
        if date < h.segments[-1][0]:
            raise TermError(f"{holding_id}: {date}는 마지막 원금·이율 변경일 {h.segments[-1][0]}보다 앞이에요")
        self.check_not_behind(date, "a rate change")
        self._record(TermRateEvent(date, holding_id, format(rate, "f")))
        return self._s.terms[holding_id]

    def interest_due(self, date: dt.date) -> dict[str, int]:
        """`date`까지 더 잡아야 할 이자: 계약마다 누적 목표 − 이미 잡은 금액 (0보다 큰 것만)."""
        out = {}
        for hid, h in self._s.terms.items():
            if not h.closed_on and date >= h.opened_on:
                more = h.interest_through(date) - h.accrued_total
                if more > 0:
                    out[hid] = more
        return out

    def accrue_terms(self, date: dt.date) -> dict[str, int]:
        """R-164: 그날까지의 이자를 발생시켜요 (차 미수수익 / 대 이자수익). 더 잡을 것이 없으면 기록하지 않아요."""
        due = self.interest_due(date)
        if due:
            self.check_not_behind(date, "an interest accrual")
            self._record(TermAccrualEvent(date, tuple(sorted(due.items()))))
        return due

    def redeem_term(self, date: dt.date, holding_id: str, principal: int, interest: int = 0,
                    tax: int | None = None, units: int | None = None) -> TermHolding:
        """R-164: 만기 상환·해지·일부 출금·이자 수령 (차 증권예치금·선납세금 / 대 단기금융상품·미수수익·이자수익).
        세금을 비우면 기본 원천징수(`interest_withholding`)예요. R-167 MMF는 `units`(환매 좌수)를 주고 `principal`은 그
        좌수의 매입원가, `interest`는 환매 손익(받은 세전 금액 − 매입원가, 음수 가능)이에요."""
        h = self._open_term(holding_id)
        if h.is_fund:
            return self._redeem_fund(date, h, principal, interest, tax, units)
        if units is not None:
            raise TermError(f"{holding_id}는 좌수로 환매하는 계약(MMF)이 아니에요")
        tax = interest_withholding(interest) if tax is None else tax
        if principal < 0 or interest < 0 or principal + interest <= 0:
            raise TermError("돌려받은 원금이나 이자 가운데 하나는 0보다 커야 해요")
        if principal > h.principal:
            raise TermError(f"{holding_id}: 원금 {principal:,}은 남은 원금 {h.principal:,}보다 커요")
        if h.maturity_amount is not None and principal not in (0, h.principal):
            raise TermError(f"{holding_id}: 할인 상품은 일부만 돌려받을 수 없어요")
        if tax < 0 or (interest and tax >= interest) or (not interest and tax):
            raise TermError(f"{holding_id}: 원천징수 {tax:,}은 이자 {interest:,}보다 작아야 해요")
        if date < h.segments[-1][0]:
            raise TermError(f"{holding_id}: {date}는 마지막 원금·이율 변경일 {h.segments[-1][0]}보다 앞이에요")
        self.check_not_behind(date, "a redemption")
        self._record(TermRedemptionEvent(date, holding_id, principal, interest, tax))
        return self._s.terms[holding_id]

    def _redeem_fund(self, date: dt.date, h: TermHolding, principal: int, gain: int, tax: int | None,
                     units: int | None) -> TermHolding:
        if units is None or units <= 0 or units > h.units:
            raise TermError(f"{h.holding_id}: 환매 좌수는 1좌부터 남은 {h.units:,}좌까지예요")
        if principal != fund_cost(h, units):
            raise TermError(f"{h.holding_id}: 환매 원가는 {fund_cost(h, units):,}원이에요 (좌수 비율)")
        tax = interest_withholding(max(gain, 0)) if tax is None else tax
        if tax < 0 or tax > max(gain, 0) or principal + gain - tax < 0:
            raise TermError(f"{h.holding_id}: 원천징수 {tax:,}은 환매 이익 {max(gain, 0):,}보다 클 수 없어요")
        if date < h.segments[-1][0] or (h.priced_on is not None and date < h.priced_on):
            raise TermError(f"{h.holding_id}: {date}는 마지막 기록일보다 앞이에요")
        self.check_not_behind(date, "a redemption")
        self._record(TermRedemptionEvent(date, h.holding_id, principal, gain, tax, units))
        return self._s.terms[h.holding_id]

    def term_holdings(self, open_only: bool = False) -> dict[str, TermHolding]:
        """단기금융 계약, 가입한 차례대로 (R-164)."""
        return {k: v for k, v in self._s.terms.items() if not (open_only and v.closed_on)}

    def term_moves(self) -> list[TermMove]:
        return list(self._s.term_moves)

    def term_entries(self, n: int) -> tuple[JournalEntry, ...]:
        """`n`번째 이벤트(0부터)가 만든 단기금융 전표. 장부 원장이 기본 장부에 그대로 실어요."""
        return self._s.term_entries.get(n, ())

    def term_value(self) -> int:
        """단기금융 원금 + 미수수익 합."""
        return sum(h.value for h in self._s.terms.values())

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
        v2 = self._v2_positions()
        return {sym: v2.position(sym).book_cost - pos.book_cost for sym, pos in sorted(self.positions().items())
                if v2.position(sym).book_cost != pos.book_cost}

    def _v2_positions(self) -> "Ledger":
        """A ledger that has applied the v2 sell-cost rule to every sell, good for its positions only: the events
        that move no holding (valuation, NAV, settlement, close) are left out, since they are most of the stream
        and change neither a quantity nor a book cost. Cost corrections are left out on purpose (`cost_gaps`).
        Kept and caught up with the events recorded since the last ask: a cost correction asks once per symbol,
        and replaying the whole stream for each made a replay cost (corrections x events)."""
        v2 = self._v2 or Ledger(self.calendar, self.fees, self.instruments, self.settlement_cycle, dt.date.min)
        try:
            for ev in self._events[self._v2_done:]:
                if not isinstance(ev, _NO_HOLDING_CHANGE):
                    v2._apply(ev)
        except Exception:
            self._v2, self._v2_done = None, 0    # never keep a half-applied copy
            raise
        self._v2, self._v2_done = v2, len(self._events)
        return v2

    def _v2_exact(self, symbol: str) -> Fraction:
        """원 미만까지의 취득원가를 모든 매도에 R-32 v2를 적용해 다시 계산한 값 (원가 정정은 빼고: `cost_gaps`와 같은 기준)."""
        return self._v2_positions().position(symbol).exact_cost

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

    @staticmethod
    def _check_closes(closes: dict[str, int]) -> None:
        """R-55 (v1.95): a close is a whole number of won above zero. A zero from a broker that had no price to
        give would value the holding at nothing, and the day would close on that NAV. Checked where a new
        valuation or NAV is asked for, not on replay: stored events are taken as they are."""
        bad = {s: p for s, p in closes.items() if not isinstance(p, int) or isinstance(p, bool) or p <= 0}
        if bad:
            raise ValueError("a close must be a positive whole number of won: "
                             + ", ".join(f"{s}={p!r}" for s, p in sorted(bad.items())))

    def revalue(self, date: dt.date, closes: dict[str, int], bond_prices: dict | None = None) -> None:
        """R-55: reverse yesterday's valuation entry, book today's. Not behind the last entry.
        `bond_prices` (R-139): the price per 10,000원 of face of every bond held."""
        self.check_not_behind(date, "a valuation")
        self._check_closes(closes)
        self._record(RevaluationEvent(date, tuple(sorted(closes.items())), _bond_prices(bond_prices)))

    def nav(self, date: dt.date, closes: dict[str, int], bond_prices: dict | None = None) -> NavRow:
        """R-60~63: strike the day's NAV (recorded, used for later unit issuance). Not behind the last entry."""
        self.check_not_behind(date, "a NAV")
        self._check_closes(closes)
        prices = _bond_prices(bond_prices)
        self._record(NavEvent(date, tuple(sorted(closes.items())), prices))
        return self._nav_row(date, closes, prices)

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

    def closed_positions(self) -> dict[str, Position]:
        """The holdings as the last close left them (R-79): what `abor().positions()` gives, kept when the
        close is applied so that asking does not replay the events up to the close a second time."""
        return {k: v for k, v in self._s.closed_positions.items() if v.qty}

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
        journal = self._s.journal      # each NAV row was kept when it was struck, with where the journal stood
        steps, since = [], 0
        for row, upto in self._s.nav_marks:
            steps.append((row, tuple(journal[since:upto])))
            since = upto
        return steps

    @property
    def units(self) -> int:
        return self._s.units

    def nav_history(self) -> list[NavRow]:
        """Every recorded NAV as it stood on its own day (the rows kept as each was struck)."""
        rows: dict[dt.date, NavRow] = {}
        for row, _ in self._s.nav_marks:   # struck again before the close (R-75): the last one is the day's NAV
            rows[row.date] = row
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
        made = tuple(e for e in self._s.journal[n:] if isinstance(ev, BOND_EVENTS) or e.kind in BOND_VALUATION_KINDS)
        if made:   # the book ledger carries these to the default book as they are (R-135)
            self._s.bond_entries[len(self._events)] = made
        if isinstance(ev, TERM_EVENTS) and len(self._s.journal) > n:   # 단기금융도 기본 장부에 그대로 (R-164)
            self._s.term_entries[len(self._events)] = tuple(self._s.journal[n:])
        self._events.append(ev)
        if self._s.last_entry is None or book_date(ev) > self._s.last_entry:
            self._s.last_entry = book_date(ev)
        new_entries = tuple(self._s.journal[n:])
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
                self._s.last_nav_row = self._nav_row(ev.date, dict(ev.closes), ev.bond_prices)
                self._s.navs.append((ev.date, self._s.last_nav_row.nav_per_1000))
                self._s.nav_marks.append((self._s.last_nav_row, len(self._s.journal)))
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
            case BondExecutionEvent():
                self._apply_bond_execution(ev)
            case BondAccrualEvent():
                self._apply_bond_accrual(ev)
            case BondCouponEvent():
                self._apply_bond_coupon(ev)
            case BondRedemptionEvent():
                self._apply_bond_redemption(ev)
            case TermPlacementEvent():
                self._apply_term_placement(ev)
            case TermRateEvent():
                h = self._open_term(ev.holding_id)
                if h.maturity is not None or ev.date < h.segments[-1][0]:
                    raise TermError(f"{ev.holding_id}: {ev.date}에는 이율을 바꿀 수 없어요")
                self._s.terms[ev.holding_id] = replace(
                    h, rate=Decimal(ev.rate), segments=h.segments + ((ev.date, h.principal, Decimal(ev.rate)),))
                self._s.term_moves.append(TermMove(ev.date, ev.holding_id, "RATE", 0, 0))
            case TermAccrualEvent():
                for hid, amount in ev.accruals:
                    h = self._open_term(hid)
                    if amount <= 0:
                        raise TermError(f"{hid}: 이자 발생 {amount:,}원을 기록할 수 없어요")
                for hid, amount in ev.accruals:
                    h = self._s.terms[hid]
                    self._s.terms[hid] = replace(h, accrued=h.accrued + amount, accrued_total=h.accrued_total + amount)
                    self._s.journal.append(entry(ev.date, "TERM_ACCRUAL", hid, Dr(Account.ACCRUED_INTEREST, amount),
                                                 Cr(Account.INTEREST_INCOME, amount)))
                    self._s.term_moves.append(TermMove(ev.date, hid, "ACCRUAL", 0, amount, amount))
            case TermRedemptionEvent():
                self._apply_term_redemption(ev)
            case TermPriceEvent():
                h = self._open_term(ev.holding_id)
                price = Decimal(ev.price)
                if not h.is_fund or ev.amount != mmf_value(h.units, price) - h.principal - h.valuation:
                    raise TermError(f"{ev.holding_id}: {ev.date} 기준가 {ev.price}를 반영할 수 없어요")
                self._s.terms[ev.holding_id] = replace(h, valuation=h.valuation + ev.amount, price=price,
                                                       priced_on=ev.date)
                up, down = max(ev.amount, 0), max(-ev.amount, 0)
                self._s.journal.append(entry(ev.date, "TERM_VALUATION", ev.holding_id,
                                             Dr(Account.TERM_VALUATION, up), Cr(Account.VALUATION_GAIN, up),
                                             Dr(Account.VALUATION_LOSS, down), Cr(Account.TERM_VALUATION, down)))
                self._s.term_moves.append(TermMove(ev.date, ev.holding_id, "PRICE", 0, 0, 0, 0, 0, ev.amount))
            case DayClosedEvent():
                self._s.closed_through = ev.date
                self._s.closed_days[ev.date] = self._s.last_nav_row
                self._s.closed_at = len(self._events) + 1   # this event is appended right after it is applied
                self._s.closed_positions = dict(self._s.positions)   # a Position is never changed in place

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
        return not self.positions() and not self.bond_positions() and not any(
            self.account_balance(a) for a in (Account.CASH, Account.SELL_RECEIVABLE, Account.BUY_PAYABLE,
                                              Account.DIVIDEND_RECEIVABLE, Account.ACCRUED_INTEREST,
                                              Account.TERM_DEPOSIT, Account.TERM_VALUATION))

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
        bonds = {sym: p for sym, p in self._s.bonds.items() if p.face}
        prices = {sym: Decimal(p) for sym, p in ev.bond_prices}
        missing = sorted(set(held) - set(closes)) + sorted(set(bonds) - set(prices))
        if missing:   # before the reversal below: a refused revaluation must leave the last one standing
            raise ValueError(f"no close for {', '.join(missing)}: every holding is valued or none is (R-55)")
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
        # R-139: bonds the same way in their own entry. The price carries accrued interest, which the books
        # hold as 미수수익, so the fair value set against the book cost is the amount at the price less it.
        prev = self._s.last_bond_valuation
        if prev is not None:
            swapped = tuple(Dr(ln.account, ln.credit) if ln.credit else Cr(ln.account, ln.debit)
                            for ln in prev.lines)
            self._s.journal.append(entry(ev.date, "BOND_VALUATION_REVERSAL", prev.source_id, *swapped,
                                         reverses=prev))
            self._s.last_bond_valuation = None
        rule = asset_rules.rule_for(AssetType.BOND, ev.date)
        diff = sum(rule.amount(p.face, prices[sym]) - p.accrued - p.book_cost for sym, p in bonds.items())
        if diff:
            if diff > 0:
                lines = (Dr(Account.FVPL_BOND_VALUATION, diff), Cr(Account.VALUATION_GAIN, diff))
            else:
                lines = (Dr(Account.VALUATION_LOSS, -diff), Cr(Account.FVPL_BOND_VALUATION, -diff))
            e = entry(ev.date, "BOND_VALUATION", ev.date.isoformat(), *lines)
            self._s.journal.append(e)
            self._s.last_bond_valuation = e

    def _apply_bond_execution(self, ev: BondExecutionEvent) -> None:
        rule = asset_rules.rule_for(AssetType.BOND, ev.trade_date)
        amount = rule.amount(ev.face, Decimal(ev.price))
        settle_date = self.calendar.add_business_days(ev.trade_date, rule.settle_days)   # R-133: 당일 결제
        pos = self.bond_position(ev.symbol).rolled(ev.period_end, ev.symbol)
        clean = amount - ev.accrued          # the price without the interest in it
        if ev.side is Side.BUY:
            net = amount + ev.commission
            cost_of_sale = pnl = None
            new = replace(pos, face=pos.face + ev.face, book_cost=pos.book_cost + clean,
                          exact=pos.exact_cost + clean, accrued=pos.accrued + ev.accrued,
                          bought=pos.bought + ev.accrued)
            lines = [Dr(Account.FVPL_BOND, clean), Dr(Account.ACCRUED_INTEREST, ev.accrued),
                     Dr(Account.COMMISSION, ev.commission), Cr(Account.BUY_PAYABLE, net)]
        else:
            if ev.face > pos.face:
                raise ShortSellError(f"{ev.symbol}: sell {ev.face:,} > held {pos.face:,}")
            net = amount - ev.commission - ev.tax
            left = pos.face - ev.face
            if left == 0:
                cost_of_sale, exact, carried = pos.book_cost, Fraction(0), pos.accrued
            else:   # 이동평균 (R-32 v2와 같은 방식): 평균단가는 그대로, 남은 장부금액을 절사
                exact = pos.exact_cost * left / pos.face
                cost_of_sale = pos.book_cost - math.floor(exact)
                carried = pos.accrued - pos.accrued * left // pos.face   # 남는 쪽을 절사: 누적 목표를 넘지 않게
            pnl = clean - cost_of_sale
            more = ev.accrued - carried      # interest earned and not accrued yet (or accrued a day ahead)
            new = replace(pos, face=left, book_cost=pos.book_cost - cost_of_sale, exact=exact,
                          accrued=pos.accrued - carried, bought=pos.bought * left // pos.face)
            lines = [Dr(Account.SELL_RECEIVABLE, net), Dr(Account.COMMISSION, ev.commission),
                     Dr(Account.PREPAID_TAX, ev.tax), Cr(Account.FVPL_BOND, cost_of_sale),
                     Cr(Account.ACCRUED_INTEREST, carried),
                     Cr(Account.INTEREST_INCOME, max(more, 0)), Dr(Account.INTEREST_INCOME, max(-more, 0)),
                     Cr(Account.BOND_GAIN, max(pnl, 0)), Dr(Account.BOND_LOSS, max(-pnl, 0))]
        late = ev.booked_on is not None
        e = entry(book_date(ev), "LATE_EXECUTION" if late else "EXECUTION", ev.exec_id, *lines)
        self._s.journal.append(e)
        self._s.bonds[ev.symbol] = new
        buy = ev.side is Side.BUY
        self._s.bond_moves.append(BondMove(
            ev.trade_date, ev.symbol, ev.side.value, ev.exec_id, ev.face if buy else -ev.face,
            clean if buy else -cost_of_sale, ev.accrued if buy else -carried, pnl, 0 if buy else more, ev.tax))
        self._s.bond_execs.setdefault(ev.symbol, []).append(ev.exec_id)
        self._s.settlements[ev.exec_id] = Settlement(ev.exec_id, ev.trade_date, settle_date, ev.side, net)
        self._s.results[ev.exec_id] = ExecutionResult(ev.exec_id, amount, ev.commission, 0, 0, net, settle_date,
                                                      cost_of_sale, pnl)

    def _apply_bond_accrual(self, ev: BondAccrualEvent) -> None:
        pos = self.bond_position(ev.symbol).rolled(ev.period_end, ev.symbol)
        if not pos.face or not ev.amount or pos.accrued + ev.amount < 0:
            raise BondLedgerError(f"{ev.symbol}: 이자 발생 {ev.amount:+,}원을 기록할 수 없어요")
        if ev.amount > 0:
            lines = (Dr(Account.ACCRUED_INTEREST, ev.amount), Cr(Account.INTEREST_INCOME, ev.amount))
        else:
            lines = (Dr(Account.INTEREST_INCOME, -ev.amount), Cr(Account.ACCRUED_INTEREST, -ev.amount))
        self._s.journal.append(entry(ev.date, "INTEREST_ACCRUAL", ev.symbol, *lines))
        self._s.bonds[ev.symbol] = replace(pos, accrued=pos.accrued + ev.amount)
        self._s.bond_moves.append(BondMove(ev.date, ev.symbol, "ACCRUAL", f"{ev.symbol}-{ev.period_end:%Y%m%d}",
                                           0, 0, ev.amount, None, ev.amount))

    def _apply_bond_coupon(self, ev: BondCouponEvent) -> None:
        pos = self.bond_position(ev.symbol)
        if pos.period_end is None or ev.period_end > pos.period_end or (
                pos.paid_through is not None and ev.period_end <= pos.paid_through):
            raise BondLedgerError(f"{ev.symbol}: {ev.period_end} 지급분 이자를 받을 수 없어요")
        if ev.period_end == pos.period_end:   # paid before anything of the next period was booked
            pos = replace(pos, coupon_due=pos.coupon_due + pos.accrued, accrued=0,
                          due_bought=pos.due_bought + pos.bought, bought=0)
        more = ev.gross - pos.coupon_due      # paid more (or less) than accrued: the income follows the payment
        self._s.journal.append(entry(ev.date, "COUPON", bond_coupon_ref(ev.symbol, ev.period_end),
                                     Dr(Account.CASH, ev.gross - ev.tax), Dr(Account.PREPAID_TAX, ev.tax),
                                     Cr(Account.ACCRUED_INTEREST, pos.coupon_due),
                                     Cr(Account.INTEREST_INCOME, max(more, 0)),
                                     Dr(Account.INTEREST_INCOME, max(-more, 0))))
        self._s.bonds[ev.symbol] = replace(pos, coupon_due=0, due_bought=0, paid_through=ev.period_end)
        self._s.bond_moves.append(BondMove(ev.date, ev.symbol, "COUPON", bond_coupon_ref(ev.symbol, ev.period_end),
                                           0, 0, -pos.coupon_due, None, more, ev.tax))

    def _apply_bond_redemption(self, ev: BondRedemptionEvent) -> None:
        pos = self.bond_position(ev.symbol)
        if not pos.face or pos.receivable or ev.face != pos.face:
            raise BondLedgerError(f"{ev.symbol}: 상환할 수 없어요 (액면 {pos.face:,}, 미수수익 {pos.receivable:,})")
        pnl = ev.principal - pos.book_cost
        self._s.journal.append(entry(ev.date, "REDEMPTION", ev.symbol,
                                     Dr(Account.CASH, ev.principal), Cr(Account.FVPL_BOND, pos.book_cost),
                                     Cr(Account.BOND_GAIN, max(pnl, 0)), Dr(Account.BOND_LOSS, max(-pnl, 0))))
        self._s.bonds[ev.symbol] = replace(pos, face=0, book_cost=0, exact=Fraction(0))
        self._s.bond_moves.append(BondMove(ev.date, ev.symbol, "REDEMPTION", f"REDEEM-{ev.symbol}", -ev.face,
                                           -pos.book_cost, 0, pnl))

    def _apply_term_placement(self, ev: TermPlacementEvent) -> None:
        h = self._s.terms.get(ev.holding_id)
        rate = Decimal(ev.rate)
        if h is None:
            h = TermHolding(ev.holding_id, ev.product_id, ev.date, ev.maturity, rate, ev.maturity_amount)
        elif h.closed_on or h.maturity is not None or ev.date < h.segments[-1][0]:
            raise TermError(f"{ev.holding_id}: {ev.date}에는 추가 입금을 받을 수 없어요")
        elif h.is_fund != (ev.units is not None):
            raise TermError(f"{ev.holding_id}: MMF는 좌수와 함께, 다른 상품은 좌수 없이 넣어요")
        principal = h.principal + ev.amount
        units = ev.units or 0
        self._s.terms[ev.holding_id] = replace(h, principal=principal, units=h.units + units,
                                               segments=h.segments + ((ev.date, principal, h.rate),))
        self._s.journal.append(entry(ev.date, "TERM_PLACEMENT", ev.holding_id,
                                     Dr(Account.TERM_DEPOSIT, ev.amount), Cr(Account.CASH, ev.amount)))
        self._s.term_moves.append(TermMove(ev.date, ev.holding_id, "PLACE", ev.amount, 0, units_delta=units))

    def _apply_term_redemption(self, ev: TermRedemptionEvent) -> None:
        h = self._open_term(ev.holding_id)
        if h.is_fund or ev.units is not None:
            return self._apply_fund_redemption(ev, h)
        if ev.principal > h.principal:
            raise TermError(f"{ev.holding_id}: 원금 {ev.principal:,}을 돌려받을 수 없어요 (남은 원금 {h.principal:,})")
        left = h.principal - ev.principal
        closing = left == 0
        cleared = h.accrued if closing else min(h.accrued, ev.interest)   # 끝나는 계약은 남은 미수수익을 모두 지워요
        more = ev.interest - cleared
        segments = h.segments if closing or not ev.principal else h.segments + ((ev.date, left, h.rate),)
        self._s.terms[ev.holding_id] = replace(
            h, principal=left, accrued=h.accrued - cleared, accrued_total=h.accrued_total + more,
            received=h.received + ev.interest, tax=h.tax + ev.tax, segments=segments,
            closed_on=ev.date if closing else None)
        self._s.journal.append(entry(ev.date, "TERM_REDEMPTION", ev.holding_id,
                                     Dr(Account.CASH, ev.principal + ev.interest - ev.tax),
                                     Dr(Account.PREPAID_TAX, ev.tax),
                                     Cr(Account.TERM_DEPOSIT, ev.principal),
                                     Cr(Account.ACCRUED_INTEREST, cleared),
                                     Cr(Account.INTEREST_INCOME, max(more, 0)),
                                     Dr(Account.INTEREST_INCOME, max(-more, 0))))
        self._s.term_moves.append(TermMove(ev.date, ev.holding_id, "REDEEM", -ev.principal, -cleared, more, ev.tax))

    def _apply_fund_redemption(self, ev: TermRedemptionEvent, h: TermHolding) -> None:
        """R-167 MMF 환매: 좌수 비율만큼 매입원가와 평가조정을 지우고, 받은 금액과의 차이는 분배금수익(손실이면 차변)."""
        if not h.is_fund or not ev.units or ev.units > h.units or ev.principal != fund_cost(h, ev.units) \
                or ev.tax < 0 or ev.tax > max(ev.interest, 0) or ev.principal + ev.interest - ev.tax < 0:
            raise TermError(f"{ev.holding_id}: {ev.date} 환매 {ev.units}좌를 반영할 수 없어요")
        closing = ev.units == h.units
        cleared = h.valuation if closing else h.valuation * ev.units // h.units
        realized = ev.interest - cleared
        self._s.terms[ev.holding_id] = replace(
            h, principal=h.principal - ev.principal, units=h.units - ev.units, valuation=h.valuation - cleared,
            received=h.received + ev.interest, tax=h.tax + ev.tax,
            segments=h.segments if closing else h.segments + ((ev.date, h.principal - ev.principal, h.rate),),
            closed_on=ev.date if closing else None)
        self._s.journal.append(entry(ev.date, "TERM_REDEMPTION", ev.holding_id,
                                     Dr(Account.CASH, ev.principal + ev.interest - ev.tax),
                                     Dr(Account.PREPAID_TAX, ev.tax),
                                     Cr(Account.TERM_DEPOSIT, ev.principal),
                                     Cr(Account.TERM_VALUATION, max(cleared, 0)),
                                     Dr(Account.TERM_VALUATION, max(-cleared, 0)),
                                     Cr(Account.DISTRIBUTION_INCOME, max(realized, 0)),
                                     Dr(Account.DISTRIBUTION_INCOME, max(-realized, 0))))
        self._s.term_moves.append(TermMove(ev.date, ev.holding_id, "REDEEM", -ev.principal, 0, realized, ev.tax,
                                           -ev.units, -cleared))

    def _nav_row(self, date: dt.date, closes: dict[str, int], bond_prices=()) -> NavRow:
        cash = self.cash_balance()
        recv = self.account_balance(Account.SELL_RECEIVABLE) + self.account_balance(Account.DIVIDEND_RECEIVABLE)
        pay = self.account_balance(Account.BUY_PAYABLE)
        mv = sum(p.qty * closes[sym] for sym, p in self.positions().items())
        bonds = {sym: p for sym, p in self._s.bonds.items() if p.face or p.coupon_due}
        if bonds:   # R-139: 채권은 가격에 경과이자가 들어 있어 미수수익을 따로 더하지 않아요. 받을 이표만 더해요.
            prices = {sym: Decimal(p) for sym, p in bond_prices}
            missing = sorted(sym for sym, p in bonds.items() if p.face and sym not in prices)
            if missing:
                raise ValueError(f"no bond price for {', '.join(missing)}: every holding is valued (R-139)")
            rule = asset_rules.rule_for(AssetType.BOND, date)
            mv += sum(rule.amount(p.face, prices[sym]) for sym, p in bonds.items() if p.face)
            recv += sum(p.coupon_due for p in bonds.values())
        mv += sum(h.principal + h.valuation for h in self._s.terms.values())   # R-164 원금 + 미수수익, R-167 MMF 평가조정
        recv += sum(h.accrued for h in self._s.terms.values())
        net = cash + recv - pay + mv  # R-60
        units = self._s.units
        per1000 = round2(Decimal(net) / units * 1000) if units else INITIAL_NAV  # R-62
        return NavRow(date, cash, recv, pay, mv, net, units, per1000)
