"""원장 불변식 무작위 시험 3: 원장이 받는 사건을 전부 한 흐름에 섞어요 (상태 기계).

`test_ledger_properties.py`(입금·매매·결제·평가)와 `test_ledger_properties_cost_rule.py`(R-32 v1→v2, cost-fix)는
사건 몇 가지씩만 섞어요. 실제 장부에서는 그 사이에 출금·대체, 배당 인식·입금·취소, 수동 조정과 그 취소, 액면분할·
무상증자, 일 마감과 마감 후 체결(정정)이 끼어들어요. 여기서는 그 전부를 무작위 순서로 섞고, 매 단계 뒤에 원장을
시험이 따로 세는 장부(모형)와 맞춰 봐요. 모형은 원장 코드를 부르지 않고 스펙의 식을 그대로 다시 계산해요.

매 단계 확인하는 것:
- 모든 계정의 잔액 = 모형이 스펙 식으로 따로 센 잔액 (차변 합 = 대변 합 포함)
- 1100 FVPL 금융자산 = 종목별 장부금액 합, 종목별 수량·장부금액·원 미만 취득원가 = 모형 (R-31~34, R-32 v1·v2)
- 1010 증권예치금 = 입출금 + 결제 + 배당 입금 + 조정, 2010·1020 = 미결제 정산 합, 출금가능금액(R-64) = 모형
- 좌수(R-61) = 입출금마다 직전 기준가로 다시 계산한 값
- `cost_gaps()` = 증권사 규칙(모든 매도에 v2)으로 다시 계산한 장부금액과의 차이
- 지나간 이벤트·전표는 바뀌지 않음(append-only), 재생하면 같은 원장, 모든 전표가 분개 모형에 맞음
- 마감한 날: 그날 장부(ABOR)는 마감할 때 그대로이고, 마감 뒤에 생긴 전표는 모두 마감일 뒤 날짜
- 거절되는 명령(공매도, 중복 체결, 마감한 날 기록, 출금 한도 초과, 두 번 지급 등)은 흔적을 남기지 않음
"""
import datetime as dt
import math
import os
from collections import defaultdict
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from fractions import Fraction

import pytest

hypothesis = pytest.importorskip("hypothesis")
from hypothesis import HealthCheck, event, settings, strategies as st  # noqa: E402
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, precondition, rule  # noqa: E402

from ministp.accounting import Account as A  # noqa: E402
from ministp.calendar import BusinessCalendar  # noqa: E402
from ministp.fees import FeeSchedule  # noqa: E402
from ministp.instruments import AssetType, Instrument, Market  # noqa: E402
from ministp.journal_templates import template_of  # noqa: E402
from ministp.ledger import (SELL_COST_V2_FROM, AdjustmentError, BehindBooksError, CannotCloseError,  # noqa: E402
                            CashError, ClosedDayError, DividendError, Ledger, ShareChangeError, ShortSellError, Side)

HOLIDAYS = {dt.date(2026, 12, 25), dt.date(2026, 12, 31), dt.date(2027, 1, 1)}
CAL = BusinessCalendar(loaded_years={2026, 2027, 2028}, holidays=HOLIDAYS)
INSTRUMENTS = {
    "KP": Instrument("KP", "코스피 주식", Market.KOSPI, AssetType.STOCK),
    "KQ": Instrument("KQ", "코스닥 주식", Market.KOSDAQ, AssetType.STOCK),
    "ET": Instrument("ET", "ETF", Market.KOSPI, AssetType.ETF),
}
SYMBOLS = sorted(INSTRUMENTS)
# 11/25: 옛 매도원가 규칙(v1)으로 시작해 12/2에 v2로 넘어가요. 12/16: 처음부터 v2.
STARTS = [dt.date(2026, 11, 25), dt.date(2026, 12, 1), dt.date(2026, 12, 16)]

symbols = st.sampled_from(SYMBOLS)
prices = st.integers(min_value=1, max_value=300_000)
amounts = st.integers(min_value=1, max_value=50_000_000)

DEBIT_NORMAL = {a for a in A if a.normal_side == "D"}
INCOME_OF = {"KP": A.DIVIDEND_INCOME, "KQ": A.DIVIDEND_INCOME, "ET": A.DISTRIBUTION_INCOME}   # 계정과목표 v2
# R-66: 조정 사유 -> (돈이 들어올 때 상대 계정, 나갈 때 상대 계정)
ADJ = {"INTEREST": (A.INTEREST_INCOME, None), "FEE": (A.COMMISSION, A.COMMISSION), "TAX": (A.TAXES, A.TAXES),
       "DIVIDEND": (A.DIVIDEND_INCOME, A.DIVIDEND_INCOME), "WITHHOLDING": (A.PREPAID_TAX, A.PREPAID_TAX),
       "OTHER": (A.MISC_INCOME, A.MISC_LOSS)}


def floor_won(x) -> int:
    return int(Decimal(x).to_integral_value(rounding=ROUND_DOWN))


class FullLedgerMachine(RuleBasedStateMachine):
    """원장 하나와, 같은 사건을 스펙 식으로 따로 세는 모형."""

    @initialize(start=st.sampled_from(STARTS),
                fees=st.sampled_from([FeeSchedule.spec_v1(), FeeSchedule.kis_paper()]),
                opening=st.lists(st.tuples(symbols, st.integers(1, 1_000), prices), max_size=3,
                                 unique_by=lambda t: t[0]),
                cash=st.integers(0, 100_000_000))
    def start(self, start, fees, opening, cash):
        self.day = start
        self.fees = fees
        self.led = Ledger(CAL, fees, INSTRUMENTS)
        self.bal = defaultdict(int)                 # 계정 -> 잔액 (정상 잔액 쪽이 +)
        self.qty = defaultdict(int)
        self.book = defaultdict(int)                # 종목 장부금액
        self.exact = defaultdict(Fraction)          # 원 미만까지의 취득원가 (R-32 v2)
        self.v2 = defaultdict(Fraction)             # 모든 매도에 v2를 쓴 취득원가 (증권사가 보는 값)
        self.pending: dict[str, tuple[int, dt.date]] = {}   # 체결 ID -> (받을 돈 +/낼 돈 −, 결제일)
        self.units = 0
        self.navs: list[tuple[dt.date, Decimal]] = []
        self.dividends: dict[int, dict] = {}
        self.adjustments: dict[int, dict] = {}
        self.n = 0                                  # 체결 번호
        self.ids = 0                                # 권리·조정·대체 번호
        self.nav_last = False                       # 마지막 사건이 오늘의 기준가인지 (R-77)
        self.sold_today: set[str] = set()
        self.split_today: set[str] = set()
        self.closes: list[dict] = []                # 마감할 때 남긴 사진
        self.seen_events: tuple = ()
        self.seen_journal: tuple = ()
        for sym, qty, price in opening:
            cost = qty * price
            self.led.open_position(self.day, sym, qty, cost)
            self._post((A.FVPL_STOCK, cost), (A.CONTRIBUTED_CAPITAL, cost))
            self.qty[sym], self.book[sym] = qty, cost
            self.exact[sym] = self.v2[sym] = Fraction(cost)
            self.units += floor_won(Decimal(cost) / 1000 * 1000)   # R-05: 첫 기준가 1,000
        if cash:
            self.led.deposit(self.day, cash)
            self._cash_in(cash)

    # ----- 모형 도우미 -----

    def _post(self, *moves):
        """(계정, 정상 잔액 쪽 증감)들을 모형 잔액에 더해요."""
        for acct, amount in moves:
            self.bal[acct] += amount

    def _unit_price(self) -> Decimal:
        """R-61: 오늘 들어오고 나가는 돈은 앞선 날의 마지막 기준가로. 기준가가 없거나 좌수가 0이면 1,000."""
        if self.units:
            for day, nav in reversed(self.navs):
                if day < self.day and nav > 0:
                    return nav
        return Decimal("1000.00")

    def _cash_in(self, amount):
        self.units += floor_won(Decimal(amount) / self._unit_price() * 1000)
        self._post((A.CASH, amount), (A.CONTRIBUTED_CAPITAL, amount))

    def _cash_out(self, amount):
        units = min(self.units, floor_won(Decimal(amount) / self._unit_price() * 1000))
        self._post((A.CASH, -amount), (A.CONTRIBUTED_CAPITAL, -amount))
        if not any(self.qty.values()) and not any(
                self.bal[a] for a in (A.CASH, A.SELL_RECEIVABLE, A.BUY_PAYABLE, A.DIVIDEND_RECEIVABLE)):
            units = self.units                       # 다 나갔으면 끝수 좌수도 남기지 않아요
        self.units -= units

    def _withdrawable(self) -> int:
        """R-64: 오늘부터 마지막 결제일까지 예치금이 가장 낮아지는 때의 금액."""
        cash = low = self.bal[A.CASH]
        by_date = defaultdict(int)
        for signed, settle in self.pending.values():
            by_date[settle] += signed
        for d in sorted(by_date):
            cash += by_date[d]
            low = min(low, cash)
        return max(low, 0)

    def _projected(self) -> int:
        return self.bal[A.CASH] + sum(s for s, _ in self.pending.values())

    def _touched(self):
        self.nav_last = False

    def _execute(self, sym, side, qty, price, trade_date=None):
        """체결 하나를 원장에 넣고, 스펙 식(R-14, R-21, R-31~34, R-51, R-53)으로 따로 계산해 맞춰 봐요."""
        self.n += 1
        late = trade_date is not None
        trade_date = trade_date or self.day
        eid = f"E{self.n:04d}"
        r = self.led.execute(eid, trade_date, sym, side, qty, price)
        gross = qty * price
        c = self.fees.costs(INSTRUMENTS[sym], side is Side.SELL, gross, trade_date)
        settle = CAL.add_business_days(trade_date, 2)                  # R-11
        assert (r.gross, r.commission, r.tx_tax, r.rural_tax, r.settle_date) == (
            gross, c.commission, c.tx_tax, c.rural_tax, settle)
        if side is Side.BUY:
            net = gross + c.commission
            assert (r.net, r.cost_of_sale, r.realized_pnl) == (net, None, None)
            self.qty[sym] += qty
            self.book[sym] += gross
            self.exact[sym] += gross
            self.v2[sym] += gross
            self._post((A.FVPL_STOCK, gross), (A.COMMISSION, c.commission), (A.BUY_PAYABLE, net))
            self.pending[eid] = (-net, settle)
        else:
            held, left = self.qty[sym], self.qty[sym] - qty
            if left == 0:                                               # R-33: 다 팔면 남은 원가 전부
                cos, exact = self.book[sym], Fraction(0)
            elif trade_date >= SELL_COST_V2_FROM:                       # R-32 v2: 평균단가 그대로, 잔여 절사
                exact = self.exact[sym] * left / held
                cos = self.book[sym] - math.floor(exact)
            else:                                                       # R-32 v1: 매도원가 절사
                cos = self.book[sym] * qty // held
                exact = Fraction(self.book[sym] - cos)
            pnl = gross - cos
            net = gross - c.commission - c.tx_tax - c.rural_tax
            assert (r.net, r.cost_of_sale, r.realized_pnl) == (net, cos, pnl)
            self.qty[sym], self.book[sym], self.exact[sym] = left, self.book[sym] - cos, exact
            self.v2[sym] = self.v2[sym] * left / held
            self._post((A.SELL_RECEIVABLE, net), (A.COMMISSION, c.commission), (A.TAXES, c.tx_tax + c.rural_tax),
                       (A.FVPL_STOCK, -cos), (A.TRADING_GAIN, max(pnl, 0)), (A.TRADING_LOSS, max(-pnl, 0)))
            self.pending[eid] = (net, settle)
            if not late:
                self.sold_today.add(sym)
        self._touched()
        return r

    def _refused(self, error, command):
        """거절되는 명령은 아무 흔적도 남기지 않아요 (R-04: 전부 아니면 전무)."""
        before = (self.led.events, self.led.journal, self.led.positions(), self.led.units)
        with pytest.raises(error):
            command()
        assert (self.led.events, self.led.journal, self.led.positions(), self.led.units) == before

    open_today = precondition(lambda self: not self.led.is_closed(self.day))

    # ----- 규칙: 돈 -----

    @open_today
    @rule(amount=amounts, as_transfer=st.booleans())
    def deposit(self, amount, as_transfer):
        if as_transfer:
            self.ids += 1
            self.led.transfer_in(self.day, self.ids, "A0002", amount)
        else:
            self.led.deposit(self.day, amount)
        self._cash_in(amount)
        self._touched()

    @open_today
    @precondition(lambda self: self._withdrawable() > 0)
    @rule(data=st.data(), as_transfer=st.booleans(), everything=st.booleans())
    def withdraw(self, data, as_transfer, everything):
        limit = self._withdrawable()
        assert self.led.withdrawable() == limit
        amount = limit if everything else data.draw(st.integers(1, limit), label="amount")
        if as_transfer:
            self.ids += 1
            self.led.transfer_out(self.day, self.ids, "A0002", amount)
        else:
            self.led.withdraw(self.day, amount)
        self._cash_out(amount)
        self._touched()

    # ----- 규칙: 매매와 결제 -----

    @open_today
    @rule(data=st.data(), sym=symbols, price=prices)
    def buy(self, data, sym, price):
        affordable = self._projected() // (price + price // 1000 + 1)          # 주문가능 안에서만
        if affordable < 1:
            return
        self._execute(sym, Side.BUY, data.draw(st.integers(1, min(2_000, affordable)), label="qty"), price)

    @open_today
    @precondition(lambda self: any(self.qty.values()))
    @rule(data=st.data(), price=prices, all_of_it=st.booleans())
    def sell(self, data, price, all_of_it):
        sym = data.draw(st.sampled_from([s for s in SYMBOLS if self.qty[s]]), label="symbol")
        qty = self.qty[sym] if all_of_it else data.draw(st.integers(1, self.qty[sym]), label="qty")
        self._execute(sym, Side.SELL, qty, price)

    @open_today
    @precondition(lambda self: self.led.closed_through is not None)
    @rule(data=st.data(), sym=symbols, price=prices, side=st.sampled_from([Side.BUY, Side.SELL]))
    def late_fill(self, data, sym, price, side):
        """R-78: 마감한 날의 체결이 뒤늦게 들어와요. 매매일·결제일은 그대로, 전표는 열린 날에 정정으로."""
        trade_date = self.led.closed_through
        if side is Side.BUY:
            affordable = self._withdrawable() // (price + price // 1000 + 1)   # 결제일이 이미 지났을 수 있어요
            if affordable < 1:
                return
            qty = data.draw(st.integers(1, min(500, affordable)), label="qty")
        else:
            if not self.qty[sym]:
                return
            qty = data.draw(st.integers(1, self.qty[sym]), label="qty")
        n = len(self.led.journal)
        self._execute(sym, side, qty, price, trade_date)
        (entry,) = self.led.journal[n:]
        assert entry.kind == "LATE_EXECUTION" and entry.date == self.led.open_day() > trade_date
        event("마감 후 체결")

    @rule(days=st.integers(1, 3))
    def next_day(self, days):
        for _ in range(days):
            self.day = CAL.add_business_days(self.day, 1)
        self.sold_today, self.split_today = set(), set()
        self.nav_last = False                                         # 어제 기준가는 오늘을 마감하지 못해요
        self._settle()

    @open_today
    @precondition(lambda self: any(d <= self.day for _, d in self.pending.values()))
    @rule()
    def settle(self):
        """마감 후 체결은 결제일이 이미 지난 채로 들어올 수 있어요: 오늘 날짜로 결제해요."""
        self._settle()

    def _settle(self):
        due = sorted((d, x) for x, (_, d) in self.pending.items() if d <= self.day)
        assert self.led.settle_due(self.day) == [x for _, x in due]
        assert self.led.settle_due(self.day) == []                    # 같은 결제를 두 번 하지 않아요
        for _, x in due:
            signed, _ = self.pending.pop(x)
            self._post((A.CASH, signed), (A.SELL_RECEIVABLE if signed > 0 else A.BUY_PAYABLE, -abs(signed)))
        if due:
            self._touched()

    # ----- 규칙: 평가, 기준가, 마감 -----

    @open_today
    @rule(data=st.data())
    def value_and_strike_nav(self, data):
        """R-55 평가(어제 평가 환입 → 오늘 평가)와 R-60~62 기준가."""
        held = {s: self.qty[s] for s in SYMBOLS if self.qty[s]}
        closes = {s: data.draw(prices, label=f"close {s}") for s in held}
        self.led.revalue(self.day, closes)
        row = self.led.nav(self.day, closes)
        mv = sum(q * closes[s] for s, q in held.items())
        diff = mv - sum(self.book[s] for s in held)
        self.bal[A.FVPL_VALUATION] = diff                             # 환입하고 새로 잡으니 늘 지금 차이 하나만
        self.bal[A.VALUATION_GAIN], self.bal[A.VALUATION_LOSS] = max(diff, 0), max(-diff, 0)
        recv = self.bal[A.SELL_RECEIVABLE] + self.bal[A.DIVIDEND_RECEIVABLE]
        net = self.bal[A.CASH] + recv - self.bal[A.BUY_PAYABLE] + mv    # R-60
        per1000 = ((Decimal(net) / self.units * 1000).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                   if self.units else Decimal("1000.00"))               # R-62
        assert (row.cash, row.receivables, row.payables, row.market_value, row.net_assets, row.units,
                row.nav_per_1000) == (self.bal[A.CASH], recv, self.bal[A.BUY_PAYABLE], mv, net, self.units, per1000)
        self.navs.append((self.day, per1000))
        self.nav_last = True
        self.last_nav = row

    @open_today
    @rule()
    def close_the_day(self):
        """R-77: 기준가 바로 뒤, 지난 결제가 남지 않았을 때만 마감돼요. 아니면 이유와 함께 거절."""
        if not self.nav_last:
            self._refused(CannotCloseError, lambda: self.led.close_day(self.day))
            assert self.led.close_blocker(self.day) == "NAV_NOT_LAST"
            return
        if any(d <= self.day for _, d in self.pending.values()):
            self._refused(CannotCloseError, lambda: self.led.close_day(self.day))
            assert self.led.close_blocker(self.day) == "UNSETTLED"
            return
        assert self.led.close_day(self.day) == self.last_nav
        self.nav_last = False
        self.closes.append({"date": self.day, "events": len(self.led.events), "entries": len(self.led.journal),
                            "journal": self.led.journal, "positions": self.led.positions(),
                            "nav": self.last_nav})
        event("일 마감")

    # ----- 규칙: 배당 (R-57, R-23) -----

    @open_today
    @rule(sym=symbols, qty=st.integers(1, 5_000), per_share=st.integers(1, 3_000))
    def accrue_dividend(self, sym, qty, per_share):
        self.ids += 1
        gross = qty * per_share
        self.led.accrue_dividend(self.day, self.ids, sym, qty, gross)
        self.dividends[self.ids] = {"sym": sym, "accrued": gross, "status": "ACCRUED"}
        self._post((A.DIVIDEND_RECEIVABLE, gross), (INCOME_OF[sym], gross))
        self._touched()

    @open_today
    @precondition(lambda self: any(d["status"] == "ACCRUED" for d in self.dividends.values()))
    @rule(data=st.data(), how=st.sampled_from(["as accrued", "other numbers", "cancel"]))
    def settle_dividend(self, data, how):
        aid = data.draw(st.sampled_from(sorted(k for k, d in self.dividends.items() if d["status"] == "ACCRUED")),
                        label="action")
        d = self.dividends[aid]
        income = INCOME_OF[d["sym"]]
        if how == "cancel":
            self.led.cancel_dividend(self.day, aid)
            d["status"] = "CANCELED"
            self._post((income, -d["accrued"]), (A.DIVIDEND_RECEIVABLE, -d["accrued"]))
        else:
            if how == "as accrued":                                    # 기본 원천징수: 주식 0, ETF 14% + 1.4% 각각 절사
                gross = d["accrued"]
                tax = (floor_won(gross * Decimal("0.14")) + floor_won(gross * Decimal("0.014"))
                       if d["sym"] == "ET" else 0)
                paid = self.led.pay_dividend(self.day, aid)
            else:
                gross = data.draw(st.integers(1, 2 * d["accrued"]), label="gross")
                tax = data.draw(st.integers(0, gross - 1), label="tax")
                paid = self.led.pay_dividend(self.day, aid, gross=gross, tax=tax)
            assert (paid.paid_gross, paid.tax, paid.status) == (gross, tax, "PAID")
            d["status"] = "PAID"
            self._post((A.CASH, gross - tax), (A.PREPAID_TAX, tax), (A.DIVIDEND_RECEIVABLE, -d["accrued"]),
                       (income, gross - d["accrued"]))                 # 더(덜) 들어온 만큼 수익이 따라가요
        self._touched()

    @open_today
    @rule(sym=symbols, gross=st.integers(2, 1_000_000), data=st.data())
    def pay_unaccrued_dividend(self, sym, gross, data):
        """원장이 인식한 적 없는 배당이 들어와요 (원장 시작 전 보유)."""
        self.ids += 1
        tax = data.draw(st.integers(0, gross - 1), label="tax")
        self.led.pay_dividend(self.day, self.ids, sym, gross, tax)
        self.dividends[self.ids] = {"sym": sym, "accrued": 0, "status": "PAID"}
        self._post((A.CASH, gross - tax), (A.PREPAID_TAX, tax), (INCOME_OF[sym], gross))
        self._touched()

    # ----- 규칙: 수동 조정 (R-66) -----

    @open_today
    @rule(reason=st.sampled_from(sorted(ADJ)), amount=st.integers(1, 500_000), out=st.booleans(), data=st.data())
    def adjust(self, reason, amount, out, data):
        self.ids += 1
        if out and ADJ[reason][1] is None:
            self._refused(AdjustmentError, lambda: self.led.adjust(self.day, self.ids, reason, -amount, memo="x"))
            return
        if out and amount > self._withdrawable():
            self._refused(CashError, lambda: self.led.adjust(self.day, self.ids, reason, -amount, memo="x"))
            return
        tax = data.draw(st.integers(0, amount - 1), label="tax") if reason == "INTEREST" else 0
        signed = -amount if out else amount
        self.led.adjust(self.day, self.ids, reason, signed, tax, memo="증권사 내역과 맞춤")
        moves = self._adjustment_moves(reason, signed, tax)
        self._post(*moves)
        self.adjustments[self.ids] = {"moves": moves, "cash": signed - tax, "canceled": False}
        self._touched()

    @staticmethod
    def _adjustment_moves(reason, signed, tax):
        income, expense = ADJ[reason]
        if signed > 0:      # 들어온 돈: 차 예치금·선납세금 / 대 수익(또는 비용 환입)
            other = (income, signed if income not in DEBIT_NORMAL else -signed)
            return [(A.CASH, signed - tax), (A.PREPAID_TAX, tax), other]
        return [(A.CASH, signed), (expense, -signed if expense in DEBIT_NORMAL else signed)]

    @open_today
    @precondition(lambda self: any(not a["canceled"] for a in self.adjustments.values()))
    @rule(data=st.data())
    def cancel_adjustment(self, data):
        aid = data.draw(st.sampled_from(sorted(k for k, a in self.adjustments.items() if not a["canceled"])),
                        label="adjustment")
        a = self.adjustments[aid]
        if a["cash"] > 0 and a["cash"] > self._withdrawable():        # 들어왔던 돈을 되돌릴 만큼 남아 있어야 해요
            self._refused(CashError, lambda: self.led.cancel_adjustment(self.day, aid, "잘못 넣음"))
            return
        self.led.cancel_adjustment(self.day, aid, "잘못 넣음")
        a["canceled"] = True
        self._post(*[(acct, -amount) for acct, amount in a["moves"]])
        self._refused(AdjustmentError, lambda: self.led.cancel_adjustment(self.day, aid, "두 번"))
        self._touched()

    # ----- 규칙: 수량만 바뀌는 권리 (R-126) -----

    @open_today
    @precondition(lambda self: any(self.qty.values()))
    @rule(data=st.data(), kind=st.sampled_from(["SPLIT", "REVERSE", "BONUS"]), k=st.integers(2, 10))
    def change_shares(self, data, kind, k):
        sym = data.draw(st.sampled_from([s for s in SYMBOLS if self.qty[s]]), label="symbol")
        self.ids += 1
        held = self.qty[sym]
        if kind == "BONUS":
            delta = data.draw(st.integers(1, held), label="new shares")
            self.led.change_shares(self.day, self.ids, sym, "BONUS", self.day, held, delta)
        else:
            base = self.led.qty_before(sym, self.day)                  # 오늘 시작할 때 보유 (오늘 산 건 이미 새 주식)
            delta = base * (k - 1) if kind == "SPLIT" else base // k - base
            args = (self.day, self.ids, sym, "SPLIT", self.day, base, delta)
            if sym in self.split_today:
                return   # 같은 종목·같은 효력일의 분할 둘은 권리 등록(rights.add_split)이 받지 않아요
            if base <= 0 or delta == 0 or held + delta <= 0 or sym in self.sold_today:
                self._refused(ShareChangeError, lambda: self.led.change_shares(*args))
                return
            self.led.change_shares(*args)
            self.split_today.add(sym)
        self.qty[sym] += delta                                         # 수량만: 장부금액·원 미만 원가·전표는 그대로
        self._touched()

    # ----- 규칙: 원가 정정 (R-32 v2) -----

    @open_today
    @precondition(lambda self: self.day >= SELL_COST_V2_FROM)
    @rule()
    def cost_fix(self):
        want = {s: math.floor(self.v2[s]) - self.book[s] for s in SYMBOLS
                if self.qty[s] and math.floor(self.v2[s]) != self.book[s]}
        assert self.led.cost_gaps() == want
        if not want:
            return
        assert self.led.correct_costs(self.day, "R-32 v2 정정") == want
        for sym, amount in want.items():
            self.book[sym] += amount
            self.exact[sym] = self.v2[sym]                             # 원 미만도 증권사 값으로 이어 가요
            self._post((A.FVPL_STOCK, amount), (A.TRADING_GAIN, max(amount, 0)), (A.TRADING_LOSS, max(-amount, 0)))
        assert self.led.cost_gaps() == {}
        self._touched()
        event("원가 정정")

    # ----- 규칙: 거절돼야 하는 명령 -----

    @rule(what=st.sampled_from(["oversell", "duplicate fill", "too much out", "paid twice", "behind the books",
                                "closed day"]), sym=symbols)
    def refused_commands_leave_no_trace(self, what, sym):
        led, day = self.led, self.day
        if what == "oversell":
            self._refused(ShortSellError, lambda: led.execute("X", day, sym, Side.SELL, self.qty[sym] + 1, 1_000))
        elif what == "duplicate fill" and self.n:
            self._refused(ValueError, lambda: led.execute(f"E{self.n:04d}", day, sym, Side.BUY, 1, 1_000))
        elif what == "too much out" and not led.is_closed(day):
            self._refused(CashError, lambda: led.withdraw(day, self._withdrawable() + 1))
        elif what == "paid twice" and any(d["status"] != "ACCRUED" for d in self.dividends.values()):
            aid = next(k for k, d in self.dividends.items() if d["status"] != "ACCRUED")
            self._refused(DividendError, lambda: led.pay_dividend(day, aid, sym, 100, 0))
            self._refused(DividendError, lambda: led.cancel_dividend(day, aid))
        elif what == "behind the books" and led.last_entry_date() and not led.is_closed(day - dt.timedelta(days=1)):
            past = led.last_entry_date() - dt.timedelta(days=1)
            if not led.is_closed(past):
                self._refused(BehindBooksError, lambda: led.revalue(past, {}))
                self._refused(BehindBooksError, lambda: led.accrue_dividend(past, 10**6, sym, 1, 1))
                self._refused(CashError, lambda: led.deposit(past, 1))
        elif what == "closed day" and led.closed_through is not None:
            closed = led.closed_through
            self._refused(ClosedDayError, lambda: led.deposit(closed, 1))
            self._refused(ClosedDayError, lambda: led.revalue(closed, {}))
            self._refused(ClosedDayError, lambda: led.accrue_dividend(closed, 10**6, sym, 1, 1))
            self._refused(CannotCloseError, lambda: led.close_day(closed))

    # ----- 불변식 (매 단계) -----

    @invariant()
    def every_account_matches_the_model(self):
        lines = [ln for e in self.led.journal for ln in e.lines]
        assert sum(ln.debit for ln in lines) == sum(ln.credit for ln in lines)
        for acct in A:
            dr = sum(ln.debit for ln in lines if ln.account is acct)
            cr = sum(ln.credit for ln in lines if ln.account is acct)
            mine = dr - cr if acct in DEBIT_NORMAL else cr - dr
            assert self.led.account_balance(acct) == mine == self.bal[acct], acct

    @invariant()
    def positions_match_the_model(self):
        for s in SYMBOLS:
            p = self.led.position(s)
            assert (p.qty, p.book_cost, p.exact_cost) == (self.qty[s], self.book[s], self.exact[s]), s
            assert p.qty >= 0 and (p.book_cost > 0) == (p.qty > 0)
            assert p.book_cost == math.floor(p.exact_cost)            # 장부금액 = ⌊원 미만까지의 취득원가⌋
            assert self.led.settled_qty(s, dt.date.max) == p.qty      # 다 결제되고 나면 결제된 보유 = 보유
        assert self.bal[A.FVPL_STOCK] == sum(self.book.values())      # 1100 = 종목별 장부금액 합
        assert set(self.led.positions()) == {s for s in SYMBOLS if self.qty[s]}

    @invariant()
    def cash_and_settlements_match_the_model(self):
        led = self.led
        assert led.cash_balance() == self.bal[A.CASH] >= 0
        assert self.bal[A.BUY_PAYABLE] == sum(-s for s, _ in self.pending.values() if s < 0)
        assert self.bal[A.SELL_RECEIVABLE] == sum(s for s, _ in self.pending.values() if s > 0)
        assert {(x.exec_id, x.signed, x.settle_date) for x in led.pending_settlements()} == {
            (k, s, d) for k, (s, d) in self.pending.items()}
        assert led.projected_cash() == self._projected()
        assert led.withdrawable() == self._withdrawable()
        assert self.bal[A.DIVIDEND_RECEIVABLE] == sum(
            d["accrued"] for d in self.dividends.values() if d["status"] == "ACCRUED")
        assert {k: v.status for k, v in led.dividends().items()} == {k: d["status"] for k, d in self.dividends.items()}

    @invariant()
    def units_match_the_model(self):
        assert self.led.units == self.units >= 0

    @invariant()
    def cost_gaps_are_the_broker_view_minus_the_books(self):
        want = {s: math.floor(self.v2[s]) - self.book[s] for s in SYMBOLS if self.qty[s]}
        assert self.led.cost_gaps() == {s: g for s, g in want.items() if g}
        if self.day < SELL_COST_V2_FROM and not self.closes:
            return
        # v2만 쓴 장부(12/2 뒤에 시작)는 증권사와 늘 같아요
        if all(e.trade_date >= SELL_COST_V2_FROM for e in self.led.events if hasattr(e, "trade_date")):
            assert not any(want.values()), want

    @invariant()
    def what_was_written_never_changes(self):
        events, journal = self.led.events, self.led.journal
        assert events[:len(self.seen_events)] == self.seen_events
        assert journal[:len(self.seen_journal)] == self.seen_journal
        self.seen_events, self.seen_journal = events, journal
        assert all(template_of(e) is not None for e in journal[-3:])   # 분개 모형 표(STP-4500)에 없는 전표는 없어요

    @invariant()
    def closed_days_stay_as_they_were_closed(self):
        if not self.closes:
            return
        last = self.closes[-1]
        assert self.led.closed_through == last["date"]
        assert all(e.date > last["date"] for e in self.led.journal[last["entries"]:])   # R-78
        assert self.led.journal[:last["entries"]] == last["journal"]
        assert {d: n for d, n in self.led.closed_days().items()} == {c["date"]: c["nav"] for c in self.closes}
        if len(self.led.events) - last["events"] in (0, 1):            # 마감 직후와 그다음 사건 뒤에만 (재생 비용)
            abor = self.led.abor()
            assert abor.journal == last["journal"] and abor.positions() == last["positions"]

    @invariant()
    def replay_rebuilds_the_same_ledger(self):
        again = Ledger.replay(self.led.events, CAL, self.fees, INSTRUMENTS)
        assert again.journal == self.led.journal
        assert again.positions() == self.led.positions()
        assert [again.position(s).exact_cost for s in SYMBOLS] == [self.led.position(s).exact_cost for s in SYMBOLS]
        assert again.units == self.led.units
        assert again.pending_settlements() == self.led.pending_settlements()
        assert again.dividends() == self.led.dividends() and again.adjustments() == self.led.adjustments()
        assert again.closed_days() == self.led.closed_days()


# 평소(PR마다)에는 100가지, 깊게 돌릴 때는 MINISTP_PROPERTY_EXAMPLES=3000처럼 늘려요 (.github/workflows/properties.yml).
EXAMPLES = int(os.environ.get("MINISTP_PROPERTY_EXAMPLES", "100"))
FullLedgerMachine.TestCase.settings = settings(
    max_examples=EXAMPLES, stateful_step_count=50, deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much])
TestFullLedgerInvariants = FullLedgerMachine.TestCase
