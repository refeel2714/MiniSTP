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
from .fees import FeeSchedule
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


class LedgerHaltedError(RuntimeError):
    """A listener (e.g. the DB store) failed; this in-memory ledger may no longer
    match the durable record and must be rebuilt from it."""


# ---------- events (immutable, append-only) ----------

@dataclass(frozen=True)
class DepositEvent:
    date: dt.date
    amount: int


@dataclass(frozen=True)
class OpeningPositionEvent:
    """A holding that existed before the ledger started (spec R-05).

    Booked at the broker's purchase amount, funded by contributed capital, so
    NAV starts at 1,000 on cash + book cost."""
    date: dt.date
    symbol: str
    qty: int
    book_cost: int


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
    date: dt.date
    closes: tuple[tuple[str, int], ...]


@dataclass(frozen=True)
class NavEvent:
    date: dt.date
    closes: tuple[tuple[str, int], ...]


Event = (DepositEvent | OpeningPositionEvent | ExecutionEvent | SettlementEvent | CostCorrectionEvent | RevaluationEvent
         | NavEvent)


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


@dataclass
class _State:
    positions: dict[str, Position] = field(default_factory=dict)
    settlements: dict[str, Settlement] = field(default_factory=dict)
    journal: list[JournalEntry] = field(default_factory=list)
    results: dict[str, ExecutionResult] = field(default_factory=dict)
    units: int = 0
    last_nav: Decimal | None = None
    last_valuation: JournalEntry | None = None
    # Running debit/credit per account over journal[:summed] (the journal only grows), so a balance
    # costs the entries since the last ask instead of the whole journal: NAV history asks per NAV.
    sums: dict = field(default_factory=dict)
    summed: int = 0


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
        if amount <= 0:
            raise ValueError("deposit must be positive")
        self._record(DepositEvent(date, amount))

    def open_position(self, date: dt.date, symbol: str, qty: int, book_cost: int) -> None:
        """Only before any trade: the ledger's starting holdings (R-05)."""
        if any(isinstance(e, (ExecutionEvent, NavEvent)) for e in self._events):
            raise ValueError("opening positions must come before any execution or NAV")
        if symbol not in self.instruments:
            raise ValueError(f"unknown instrument {symbol}")
        if self.position(symbol).qty:
            raise ValueError(f"{symbol} already has an opening position")
        if qty <= 0 or book_cost <= 0:
            raise ValueError("qty and book_cost must be positive")
        self._record(OpeningPositionEvent(date, symbol, qty, book_cost))

    def execute(self, exec_id: str, trade_date: dt.date, symbol: str, side: Side,
                qty: int, price: int) -> ExecutionResult:
        if exec_id in self._s.results:
            raise ValueError(f"duplicate execution {exec_id}")
        if qty <= 0 or price <= 0:
            raise ValueError("qty and price must be positive")
        if side is Side.SELL and qty > self.position(symbol).qty:
            raise ShortSellError(f"{symbol}: sell {qty} > held {self.position(symbol).qty}")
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
        for s in due:
            self._record(SettlementEvent(date, s.exec_id))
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

    def revalue(self, date: dt.date, closes: dict[str, int]) -> None:
        """R-55: reverse yesterday's valuation entry, book today's."""
        self._record(RevaluationEvent(date, tuple(sorted(closes.items()))))

    def nav(self, date: dt.date, closes: dict[str, int]) -> NavRow:
        """R-60~63: strike the day's NAV (recorded, used for later unit issuance)."""
        self._record(NavEvent(date, tuple(sorted(closes.items()))))
        return self._nav_row(date, closes)

    # ----- queries -----

    @property
    def events(self) -> tuple[Event, ...]:
        return tuple(self._events)

    @property
    def journal(self) -> tuple[JournalEntry, ...]:
        return tuple(self._s.journal)

    def position(self, symbol: str) -> Position:
        return self._s.positions.get(symbol, Position())

    def positions(self) -> dict[str, Position]:
        return {k: v for k, v in self._s.positions.items() if v.qty}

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
                steps.append((led._nav_row(ev.date, dict(ev.closes)), journal[since:]))
                since = len(journal)
        return steps

    @property
    def units(self) -> int:
        return self._s.units

    def nav_history(self) -> list[NavRow]:
        """Every recorded NAV as it stood on its own day (replays the events in order)."""
        led = Ledger(self.calendar, self.fees, self.instruments, self.settlement_cycle, self.sell_cost_v2_from)
        rows = []
        for ev in self._events:
            led._record(ev)
            if isinstance(ev, NavEvent):
                rows.append(led._nav_row(ev.date, dict(ev.closes)))
        return rows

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
        n = len(self._s.journal)
        self._apply(ev)
        self._events.append(ev)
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
                self._apply_deposit(ev)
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
                self._s.last_nav = self._nav_row(ev.date, dict(ev.closes)).nav_per_1000

    def _apply_deposit(self, ev: DepositEvent) -> None:
        nav = self._s.last_nav or INITIAL_NAV
        self._s.units += truncate_won(Decimal(ev.amount) / nav * 1000)  # R-61
        self._s.journal.append(entry(ev.date, "DEPOSIT", "",
                                     Dr(Account.CASH, ev.amount),
                                     Cr(Account.CONTRIBUTED_CAPITAL, ev.amount)))

    def _apply_opening(self, ev: OpeningPositionEvent) -> None:
        self._s.positions[ev.symbol] = Position(ev.qty, ev.book_cost)
        nav = self._s.last_nav or INITIAL_NAV
        self._s.units += truncate_won(Decimal(ev.book_cost) / nav * 1000)
        self._s.journal.append(entry(ev.date, "OPENING", ev.symbol,
                                     Dr(Account.FVPL_STOCK, ev.book_cost),
                                     Cr(Account.CONTRIBUTED_CAPITAL, ev.book_cost)))

    def _apply_execution(self, ev: ExecutionEvent) -> None:
        inst = self.instruments[ev.symbol]
        gross = ev.qty * ev.price
        is_sell = ev.side is Side.SELL
        c = self.fees.costs(inst, is_sell, gross)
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
            lines = [Dr(Account.SELL_RECEIVABLE, net), Dr(Account.COMMISSION, c.commission),
                     Dr(Account.TAXES, c.taxes), Cr(Account.FVPL_STOCK, cost_of_sale),
                     Cr(Account.TRADING_GAIN, max(pnl, 0)), Dr(Account.TRADING_LOSS, max(-pnl, 0))]  # R-53

        self._s.journal.append(entry(ev.trade_date, "EXECUTION", ev.exec_id, *lines))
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
        prev = self._s.last_valuation
        if prev is not None:
            swapped = tuple(Dr(ln.account, ln.credit) if ln.credit else Cr(ln.account, ln.debit)
                            for ln in prev.lines)
            self._s.journal.append(entry(ev.date, "VALUATION_REVERSAL", prev.source_id, *swapped,
                                         reverses=prev))
            self._s.last_valuation = None
        held = self.positions()
        diff = sum(p.qty * closes[sym] - p.book_cost for sym, p in held.items())
        if diff:
            if diff > 0:
                lines = (Dr(Account.FVPL_VALUATION, diff), Cr(Account.VALUATION_GAIN, diff))
            else:
                lines = (Dr(Account.VALUATION_LOSS, -diff), Cr(Account.FVPL_VALUATION, -diff))
            e = entry(ev.date, "VALUATION", ev.date.isoformat(), *lines)
            self._s.journal.append(e)
            self._s.last_valuation = e

    def _nav_row(self, date: dt.date, closes: dict[str, int]) -> NavRow:
        cash = self.cash_balance()
        recv = self.account_balance(Account.SELL_RECEIVABLE) + self.account_balance(Account.DIVIDEND_RECEIVABLE)
        pay = self.account_balance(Account.BUY_PAYABLE)
        mv = sum(p.qty * closes[sym] for sym, p in self.positions().items())
        net = cash + recv - pay + mv  # R-60
        units = self._s.units
        per1000 = round2(Decimal(net) / units * 1000) if units else INITIAL_NAV  # R-62
        return NavRow(date, cash, recv, pay, mv, net, units, per1000)
