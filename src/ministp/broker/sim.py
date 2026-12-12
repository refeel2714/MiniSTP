"""A simulated paper account for demos and the sample database (never a real broker).

Behaves like the KIS paper account as measured in Phase 2: positions move on the
trade date, cash on the settlement date, commission truncated to 10 won.
"""
import datetime as dt
from fractions import Fraction

from ..calendar import BusinessCalendar, SettlementCycle
from ..fees import FeeSchedule
from ..instruments import Instrument
from .base import (BrokerBalance, BrokerBondFill, BrokerBondOrder, BrokerOrder, BrokerPosition, OrderAck,
                   OrderOutcomeUnknown, OrderRejected)


class SimBroker:
    def __init__(self, calendar: BusinessCalendar, fees: FeeSchedule, instruments: dict[str, Instrument],
                 cash: int, prices: dict[str, int], today: dt.date,
                 cycle: SettlementCycle = SettlementCycle.t_plus(2)):
        self.calendar, self.fees, self.instruments, self.cycle = calendar, fees, instruments, cycle
        self.cash = cash
        self.pending: list[tuple[dt.date, int]] = []  # (settle date, signed cash)
        self.positions: dict[str, list[int]] = {}      # symbol -> [qty, purchase amount]
        self._exact: dict[str, Fraction] = {}           # 원 미만까지의 매입금액 (매입평균가 × 수량)
        self.orders: dict[dt.date, dict[str, BrokerOrder]] = {}
        self.prices = dict(prices)
        self.today = today
        self.cash_skew = 0  # demo: a broker-side cash difference to reconcile
        # Tests of R-103: what the next place_order calls do, one word each, then back to normal.
        # "reject": the broker says no. "lost": the order is placed but its answer never arrives.
        # "unreachable": nothing reaches the broker and no answer arrives either.
        self.next_outcomes: list[str] = []
        self.closes: dict[tuple[str, dt.date], int] = {}   # 지난 영업일 종가 (일자별 시세, v1.110)
        # 장내채권 (R-140): 당일 결제라 체결하면 예수금이 바로 움직여요. 이자와 원금은 지급일에 들어와요.
        self.bonds: dict = {}                            # 종목번호 -> (BondIssue, 현금흐름표): 채권을 팔려면 넣어 줘요
        self.bond_prices: dict[str, str] = {}            # 종목번호 -> 가격 (액면 10,000원당)
        self.bond_book: dict[str, list] = {}             # 종목번호 -> [액면, 이번 이자 기간에 치른 경과이자, 이자 기간 종료일]
        self._bond_orders: dict[dt.date, dict[str, BrokerBondOrder]] = {}
        self._bond_fills: dict[dt.date, list[BrokerBondFill]] = {}
        self._bond_due: list[tuple] = []                 # (종목번호, 끝난 회차, 그때 액면, 치른 경과이자)

    def set_day(self, day: dt.date) -> None:
        self.today = day
        for sd, amt in [p for p in self.pending if p[0] <= day]:
            self.cash += amt
            self.pending.remove((sd, amt))
        self._pay_bonds(day)

    # --- 장내채권 ---
    def _roll_bond(self, symbol: str, day: dt.date) -> list:
        """그날의 이자 기간으로 넘겨요: 끝난 기간의 이표(만기면 원금도)는 지급일을 기다려요."""
        from .. import bonds
        issue, flows = self.bonds[symbol]
        book = self.bond_book.setdefault(symbol, [0, 0, None])
        now = bonds.period_on(flows, day).period_end if day < issue.maturity else None
        if book[2] is not None and book[2] != now:
            ended = next(f for f in flows if f.period_end == book[2])
            if book[0]:
                self._bond_due.append((symbol, ended, book[0], book[1]))
            book[1] = 0
            if now is None:
                book[0] = 0
        book[2] = now
        return book

    def _pay_bonds(self, day: dt.date) -> None:
        """지급일이 된 이표와 만기 원금을 예수금에 넣어요 (세금은 보유기간 이자의 원천징수)."""
        from .. import bonds
        for symbol in list(self.bond_book):
            self._roll_bond(symbol, day)
        for due in list(self._bond_due):
            symbol, flow, face, bought = due
            try:
                if bonds.pay_date(flow, self.calendar) > day:
                    continue
            except Exception:           # 그 해 휴장일을 아직 몰라요
                continue
            gross = bonds.coupon_amount(flow, face)
            self.cash += gross - bonds.interest_withholding(gross - bought) + bonds.principal_amount(flow, face)
            self._bond_due.remove(due)

    def place_bond_order(self, symbol: str, side: str, face: int, price: str) -> OrderAck:
        what = self.next_outcomes.pop(0) if self.next_outcomes else "ok"
        if what == "reject":
            raise OrderRejected("모의 증권사 거부 (시험)", "SIM_REJECT")
        if what == "unreachable":
            raise OrderOutcomeUnknown("모의 증권사 응답 없음 (시험, 주문은 닿지 않음)")
        if symbol not in self.bonds:
            raise OrderRejected(f"모의 증권사가 모르는 채권이에요: {symbol}", "SIM_NO_BOND")
        day = self._bond_orders.setdefault(self.today, {})
        no = f"B{len(day) + 1:09d}"
        day[no] = BrokerBondOrder(no, symbol, side, face, str(price), 0)
        if what == "lost":
            raise OrderOutcomeUnknown("모의 증권사 응답 없음 (시험, 주문은 접수됨)")
        return OrderAck(no, "SIM")

    def cancel_bond_order(self, ack: OrderAck) -> None:
        o = self._bond_orders[self.today][ack.order_no]
        self._bond_orders[self.today][ack.order_no] = BrokerBondOrder(
            o.order_no, o.symbol, o.side, o.face, o.price, o.filled_face, o.face - o.filled_face)

    def fill_bond(self, order_no: str, face: int | None = None, price: str | None = None) -> None:
        """오늘의 채권 주문을 `face`만큼(비우면 남은 전부) `price`(비우면 주문가)에 체결해요. 당일 결제."""
        from .. import bonds
        o = self._bond_orders[self.today][order_no]
        face = o.face - o.filled_face - o.canceled_face if face is None else face
        if face <= 0 or o.filled_face + o.canceled_face + face > o.face:
            raise ValueError("overfill")
        price = str(price if price is not None else o.price)
        issue, flows = self.bonds[o.symbol]
        amount = bonds.trade_amount(face, price)
        costs = self.fees.costs(self.instruments[o.symbol], o.side == "SELL", amount, self.today)
        book = self._roll_bond(o.symbol, self.today)
        accrued = bonds.accrued_interest(flows, face, self.today)
        tax = None
        if o.side == "BUY":
            book[0] += face
            book[1] += accrued
            self.cash -= amount + costs.commission
        else:
            if face > book[0]:
                raise ValueError("oversell")
            paid_for = book[1] * face // book[0]
            tax = bonds.interest_withholding(accrued - paid_for)
            book[0] -= face
            book[1] -= paid_for
            self.cash += amount - costs.commission - tax
        fills = self._bond_fills.setdefault(self.today, [])
        seq = sum(f.order_no == order_no for f in fills) + 1
        fills.append(BrokerBondFill(order_no, seq, face, price, tax))
        self._bond_orders[self.today][order_no] = BrokerBondOrder(o.order_no, o.symbol, o.side, o.face, o.price,
                                                                  o.filled_face + face, o.canceled_face)

    def bond_orders(self, day: dt.date) -> list[BrokerBondOrder]:
        return list(self._bond_orders.get(day, {}).values())

    def bond_fills(self, day: dt.date) -> list[BrokerBondFill]:
        return list(self._bond_fills.get(day, []))

    def bond_faces(self) -> dict[str, int]:
        return {s: b[0] for s, b in self.bond_book.items() if b[0]}

    def get_bond_price(self, symbol: str) -> str:
        return self.bond_prices[symbol]

    def move_cash(self, amount: int) -> None:
        """The owner pays in (+) or takes out (-) at the broker. It shows in 예수금 at once."""
        self.cash += amount

    def fill(self, order_no: str, qty: int, price: int) -> None:
        """Fill `qty` more shares of today's order at `price`."""
        o = self.orders[self.today][order_no]
        if o.filled_qty + qty > o.qty:
            raise ValueError("overfill")
        gross = qty * price
        costs = self.fees.costs(self.instruments[o.symbol], o.side == "SELL", gross)
        pos = self.positions.setdefault(o.symbol, [0, 0])
        exact = self._exact.get(o.symbol, Fraction(pos[1]))
        if o.side == "BUY":
            pos[0] += qty
            pos[1] += gross
            self._exact[o.symbol] = exact + gross
            signed = -(gross + costs.commission)
        else:
            from ..ledger import SELL_COST_V2_FROM
            left = pos[0] - qty
            if self.today >= SELL_COST_V2_FROM:     # R-32 v2: 매입평균가 그대로, 잔여 매입금액 절사 (KIS)
                exact = exact * left / pos[0] if pos[0] else Fraction(0)
                pos[1] = int(exact)
            else:                                   # R-32 v1: 매도원가 절사, 잔여가 끝전을 흡수
                pos[1] -= pos[1] * qty // pos[0]
                exact = Fraction(pos[1])
            pos[0] = left
            self._exact[o.symbol] = exact
            signed = gross - costs.commission - costs.taxes
        self.pending.append((self.calendar.settlement_date(self.today, self.cycle), signed))
        self.orders[self.today][order_no] = BrokerOrder(o.order_no, o.symbol, o.side, o.qty,
                                                        o.filled_qty + qty, o.filled_amount + gross, 0, 0)

    # --- gateway ---
    def get_balance(self) -> BrokerBalance:
        proj = self.cash + sum(a for _, a in self.pending)
        pos = {s: BrokerPosition(s, q, c) for s, (q, c) in self.positions.items() if q}
        return BrokerBalance(pos, self.cash + self.cash_skew, proj + self.cash_skew,
                             ({"simulated": True, "cash": self.cash},))

    def get_price(self, symbol: str) -> int:
        return self.prices[symbol]

    def get_close(self, symbol: str, day: dt.date) -> int | None:
        return self.closes.get((symbol, day))

    def place_order(self, symbol: str, side: str, qty: int, limit_price: int | None) -> OrderAck:
        what = self.next_outcomes.pop(0) if self.next_outcomes else "ok"
        if what == "reject":
            raise OrderRejected("모의 증권사 거부 (시험)", "SIM_REJECT")
        if what == "unreachable":
            raise OrderOutcomeUnknown("모의 증권사 응답 없음 (시험, 주문은 닿지 않음)")
        day = self.orders.setdefault(self.today, {})
        no = f"{len(day) + 1:010d}"
        day[no] = BrokerOrder(no, symbol, side, qty, 0, 0, 0, 0)
        if what == "lost":
            raise OrderOutcomeUnknown("모의 증권사 응답 없음 (시험, 주문은 접수됨)")
        return OrderAck(no, "SIM")

    def cancel_order(self, ack: OrderAck) -> None:
        o = self.orders[self.today][ack.order_no]
        self.orders[self.today][ack.order_no] = BrokerOrder(o.order_no, o.symbol, o.side, o.qty, o.filled_qty,
                                                            o.filled_amount, o.qty - o.filled_qty, 0)

    def daily_orders(self, day: dt.date) -> list[BrokerOrder]:
        return list(self.orders.get(day, {}).values())
