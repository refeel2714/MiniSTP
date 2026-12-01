"""원장 불변식 무작위 시험 2: 매도원가 규칙이 바뀌는 날(R-32 v1 → v2)과 `cost-fix`를 지나는 흐름.

`test_ledger_properties.py`는 12/16부터 시작해 모든 매도가 v2예요. 여기서는 11/23에 시작해 옛 규칙(v1)으로
일부 매도를 하고, 12/2부터 새 규칙(v2)으로 넘어가며, 그 사이 아무 때나 `cost-fix`(원가 정정)를 끼워요.
증권사가 보는 장부금액은 '모든 매도에 v2를 적용한 값'이라, 시험이 그 값을 분수로 따로 세어(모형) 원장과 맞춰 봐요.

매 단계 확인하는 것:
- 차변 합 = 대변 합, 1100 FVPL 주식 = 종목별 장부금액 합
- 원가 보존: 들어간 원가 + 정정 금액 = 나간 원가 + 남은 원가
- 장부금액 = ⌊원 미만까지의 취득원가⌋ (이동평균 단가를 분수로 다시 계산한 값과 같음)
- `cost_gaps()` = 모형(⌊v2 취득원가⌋) − 장부금액. 옛 규칙 매도 1건이 남기는 차이는 1원 미만이라 |차이| ≤ 그 건수
- `cost-fix` 바로 뒤에는 정정할 것이 없고, 정정 전표가 분개 모형(JT-11·12)에 맞으며, 재생하면 같은 원장
"""
import datetime as dt
import math
import os
from collections import defaultdict
from fractions import Fraction

import pytest

hypothesis = pytest.importorskip("hypothesis")
from hypothesis import HealthCheck, settings, strategies as st  # noqa: E402
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, precondition, rule  # noqa: E402

from ministp.accounting import Account  # noqa: E402
from ministp.calendar import BusinessCalendar  # noqa: E402
from ministp.fees import FeeSchedule  # noqa: E402
from ministp.instruments import AssetType, Instrument, Market  # noqa: E402
from ministp.journal_templates import template_of  # noqa: E402
from ministp.ledger import SELL_COST_V2_FROM, Ledger, Side  # noqa: E402

CAL = BusinessCalendar(loaded_years={2026, 2027}, holidays={dt.date(2026, 12, 25), dt.date(2026, 12, 31)})
INSTRUMENTS = {
    "069500": Instrument("069500", "KODEX 200", Market.KOSPI, AssetType.ETF),
    "005930": Instrument("005930", "삼성전자", Market.KOSPI, AssetType.STOCK),
}
SYMBOLS = sorted(INSTRUMENTS)
START = dt.date(2026, 11, 23)
FEES = FeeSchedule.kis_paper()

symbols = st.sampled_from(SYMBOLS)
prices = st.integers(min_value=1_000, max_value=120_000)


class CostRuleMachine(RuleBasedStateMachine):

    @initialize(cash=st.integers(10_000_000, 500_000_000))
    def start(self, cash):
        self.day = START
        self.led = Ledger(CAL, FEES, INSTRUMENTS)
        self.led.deposit(self.day, cash)
        self.n = 0
        self.qty = defaultdict(int)
        self.v2 = defaultdict(Fraction)        # 모형: 모든 매도에 v2를 적용한 원 미만까지의 취득원가
        self.cost_in = defaultdict(int)
        self.cost_out = defaultdict(int)
        self.corrected = defaultdict(int)
        self.v1_partials = defaultdict(int)    # 옛 규칙으로 한 일부 매도 건수
        self.fixed_then_sold = defaultdict(bool)   # 정정한 뒤 일부 매도가 있었는지 (아래 xfail 참고)
        self.ever_fixed = defaultdict(bool)

    @rule(data=st.data(), sym=symbols, price=prices)
    def buy(self, data, sym, price):
        affordable = self.led.projected_cash() // (price + price // 1000 + 1)
        if affordable < 1:
            return
        qty = data.draw(st.integers(1, min(50, affordable)), label="qty")
        self._exec(sym, Side.BUY, qty, price)
        self.qty[sym] += qty
        self.v2[sym] += qty * price
        self.cost_in[sym] += qty * price

    @precondition(lambda self: any(self.qty.values()))
    @rule(data=st.data(), price=prices)
    def sell(self, data, price):
        sym = data.draw(st.sampled_from([s for s in SYMBOLS if self.qty[s]]))
        held = self.qty[sym]
        qty = data.draw(st.integers(1, held), label="qty")
        r = self._exec(sym, Side.SELL, qty, price)
        left = held - qty
        if left and self.day < SELL_COST_V2_FROM:
            self.v1_partials[sym] += 1
        if left and self.ever_fixed[sym]:
            self.fixed_then_sold[sym] = True
        self.v2[sym] = self.v2[sym] * left / held if left else Fraction(0)
        if not left:      # 전량 매도는 남은 원가 전부(R-33): 차이도 함께 사라져요
            self.v1_partials[sym] = 0
            self.ever_fixed[sym] = self.fixed_then_sold[sym] = False
        self.qty[sym] = left
        self.cost_out[sym] += r.cost_of_sale

    @rule(days=st.integers(1, 3))
    def next_day(self, days):
        for _ in range(days):
            self.day = CAL.add_business_days(self.day, 1)
        self.led.settle_due(self.day)

    @precondition(lambda self: self.day >= SELL_COST_V2_FROM)
    @rule()
    def cost_fix(self):
        gaps = self.led.cost_gaps()
        n = len(self.led.journal)
        booked = self.led.correct_costs(self.day, "R-32 v2 정정") if gaps else {}
        assert booked == gaps
        assert self.led.cost_gaps() == {}
        for e in self.led.journal[n:]:
            assert e.kind == "COST_CORRECTION" and template_of(e) is not None
        for sym, amount in booked.items():
            self.corrected[sym] += amount
            self.v1_partials[sym] = 0
            self.ever_fixed[sym] = True
            self.fixed_then_sold[sym] = False

    # ----- 불변식 -----

    @invariant()
    def trial_balance_and_stock_account(self):
        lines = [ln for e in self.led.journal for ln in e.lines]
        assert sum(ln.debit for ln in lines) == sum(ln.credit for ln in lines)
        assert self.led.account_balance(Account.FVPL_STOCK) == sum(
            self.led.position(s).book_cost for s in SYMBOLS)

    @invariant()
    def cost_is_conserved_and_book_cost_is_the_floor_of_the_exact_cost(self):
        for s in SYMBOLS:
            p = self.led.position(s)
            assert p.qty == self.qty[s]
            assert self.cost_in[s] + self.corrected[s] == self.cost_out[s] + p.book_cost
            assert p.book_cost == math.floor(p.exact_cost)
            assert (p.book_cost > 0) == (p.qty > 0)

    @invariant()
    def cost_gaps_are_the_broker_view_minus_the_books(self):
        want = {s: math.floor(self.v2[s]) - self.led.position(s).book_cost for s in SYMBOLS if self.qty[s]}
        assert self.led.cost_gaps() == {s: g for s, g in want.items() if g}
        for s, g in want.items():
            if not self.fixed_then_sold[s]:
                assert abs(g) <= self.v1_partials[s]          # 옛 규칙 매도 1건에 1원 미만

    @invariant()
    def replay_rebuilds_the_same_ledger(self):
        again = Ledger.replay(self.led.events, CAL, FEES, INSTRUMENTS)
        assert again.journal == self.led.journal
        assert again.positions() == self.led.positions()
        assert again.cost_gaps() == self.led.cost_gaps()

    def _exec(self, sym, side, qty, price):
        self.n += 1
        return self.led.execute(f"E{self.n}", self.day, sym, side, qty, price)


EXAMPLES = int(os.environ.get("MINISTP_PROPERTY_EXAMPLES", "150"))
CostRuleMachine.TestCase.settings = settings(
    max_examples=EXAMPLES, stateful_step_count=40, deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much])
TestCostRuleInvariants = CostRuleMachine.TestCase


# ---------- 찾은 문제 (고치지 않고 기록) ----------

@pytest.mark.xfail(strict=True, reason=(
    "R-32 v2 정정(CostCorrectionEvent)이 원 미만 취득원가를 정수로 버려요. 정정 뒤 더 사고 일부 팔면 "
    "증권사(평균단가 그대로)와 다시 1원 차이가 날 수 있어요. 고치면 이 시험이 통과해 strict xfail이 실패로 알려 줘요."))
def test_after_cost_fix_later_sells_stay_on_the_broker_rule():
    led = Ledger(CAL, FEES, INSTRUMENTS)
    led.deposit(START, 10_000_000)
    led.execute("B1", START, "069500", Side.BUY, 2, 77_150)
    led.execute("B2", START, "069500", Side.BUY, 1, 77_001)          # 3주 231,301
    led.execute("S1", dt.date(2026, 12, 1), "069500", Side.SELL, 1, 83_370)   # v1: 잔여 154,201, v2: 154,200.67
    assert led.cost_gaps() == {"069500": -1}
    led.correct_costs(SELL_COST_V2_FROM, "R-32 v2 정정")              # 154,200, 원 미만 0.67은 사라짐
    assert led.position("069500").exact_cost == 154_200
    led.execute("B3", SELL_COST_V2_FROM, "069500", Side.BUY, 2, 77_777)       # 4주: 장부 309,754 / 증권사 309,754.67
    led.execute("S2", dt.date(2026, 12, 3), "069500", Side.SELL, 1, 80_000)   # 잔여: 232,315 / 증권사 232,316
    assert led.cost_gaps() == {}
