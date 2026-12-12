"""A simulated paper account for demos and the sample database (never a real broker).

Behaves like the KIS paper account as measured in Phase 2: positions move on the
trade date, cash on the settlement date, commission truncated to 10 won.
"""
import datetime as dt
from fractions import Fraction

from ..calendar import BusinessCalendar, SettlementCycle
from ..fees import FeeSchedule
from ..instruments import Instrument
from .base import BrokerBalance, BrokerOrder, BrokerPosition, OrderAck, OrderOutcomeUnknown, OrderRejected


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
        self.closes: dict[tuple[str, dt.date], int] = {}   # 지난 영업일 종가 (일자별 시세, v1.99)

    def set_day(self, day: dt.date) -> None:
        self.today = day
        for sd, amt in [p for p in self.pending if p[0] <= day]:
            self.cash += amt
            self.pending.remove((sd, amt))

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
