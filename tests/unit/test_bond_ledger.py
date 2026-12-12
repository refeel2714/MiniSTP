"""채권 원장, FVPL (R-135~R-139): 체결(경과이자 분리, 당일 결제), 이자 발생(누적 목표), 이자 지급, 만기 상환, 평가.

앞쪽은 숫자를 손으로 따라갈 수 있는 예시이고, 뒤쪽은 무작위 흐름(상태 기계)이에요. 무작위 시험은 매 단계 뒤에
원장을 시험이 따로 세는 장부(모형)와 맞춰요. 모형은 원장 코드를 부르지 않고 스펙의 식을 다시 계산해요.

매 단계 확인하는 것:
- 1300 채무증권 = 종목별 장부금액 합, 1050 미수수익 = 종목별 미수수익 합, 종목별 액면·장부금액 = 모형(이동평균)
- 이자수익(4040) = 받은 이자(이표 + 매도 때 받은 경과이자) − 살 때 치른 경과이자 + 들고 있는 미수수익 (경로와 무관)
- 증권예치금(1010) = 입금 − 매수 정산 + 매도 정산 + 이표(세후) + 상환 원금
- 이자 발생 뒤 그 기간의 미수수익 = 현금흐름표의 누적 목표 (끝수가 쌓이지 않음)
- 평가 뒤 1300 + 1310 + 미수수익(이번 기간) = 액면 × 가격 ÷ 10,000, 순자산(NAV) = 장부의 순자산
- 채권 보유 원장(이벤트마다 한 줄)의 합 = 보유, 재생하면 같은 원장, 저장 형식(payload)을 거쳐도 같은 이벤트
- 모든 전표가 분개 모형 하나(또는 허용된 쌍)에 맞음
- 거절되는 명령(초과 매도, 중복 체결, 이미 받은 이표, 미수수익이 남은 상환)은 흔적을 남기지 않음
"""
import datetime as dt
import json
import math
import os
from decimal import Decimal
from fractions import Fraction

import pytest

from ministp import bonds
from ministp.accounting import Account as A
from ministp.calendar import BusinessCalendar
from ministp.fees import FeeSchedule
from ministp.instruments import AssetType, Instrument, Market
from ministp.journal_templates import CO_FIT, REVERSALS, fitting, template_of
from ministp.ledger import (BehindBooksError, BondLedgerError, ClosedDayError, Ledger, ShortSellError, Side)
from ministp.store.postgres import from_payload, to_payload

D = dt.date
CAL = BusinessCalendar(loaded_years={2026, 2027, 2028, 2029}, holidays=set())
KTB = bonds.BondIssue("KR103501GE67", "국고03250-2906", D(2026, 6, 10), D(2029, 6, 10), Decimal("3.25"))
SHORT = bonds.BondIssue("KR103502G763", "국고02500-2706", D(2025, 6, 10), D(2027, 6, 10), Decimal("2.5"))
QTR = bonds.BondIssue("KR103503G9C1", "국고04125-2712", D(2025, 12, 10), D(2027, 12, 10), Decimal("4.125"),
                      interest_months=3)
ISSUES = {i.isin: i for i in (KTB, SHORT, QTR)}
FLOWS = {i.isin: bonds.build_cashflows(i) for i in ISSUES.values()}
INSTRUMENTS = {i.isin: Instrument(i.isin, i.name, Market.KRX_BOND, AssetType.BOND) for i in ISSUES.values()}
INSTRUMENTS["KP"] = Instrument("KP", "코스피 주식", Market.KOSPI, AssetType.STOCK)
S = KTB.isin


def new_ledger() -> Ledger:
    return Ledger(CAL, FeeSchedule.spec_v1(), INSTRUMENTS)


def lines(e) -> list[tuple[str, int, int]]:
    return [(ln.account.code, ln.debit, ln.credit) for ln in e.lines]


def bought(day=D(2026, 12, 14), face=100_000_000, price="10150.0", commission=20_300) -> Ledger:
    led = new_ledger()
    led.deposit(day, 300_000_000)
    bonds.book_fill(led, KTB, FLOWS[S], "B1", day, Side.BUY, face, price, commission)
    led.settle_due(day)
    return led


# ---------- 예시 (설계안의 숫자) ----------

def test_buy_splits_the_amount_into_cost_and_accrued_interest_and_settles_the_same_day():
    led = bought()
    r = led.execution_result("B1")
    assert (r.gross, r.commission, r.net, r.settle_date) == (101_500_000, 20_300, 101_520_300, D(2026, 12, 14))
    buy, settle = led.journal[1], led.journal[2]
    assert lines(buy) == [("1300", 101_464_286, 0), ("1050", 35_714, 0), ("5030", 20_300, 0), ("2010", 0, 101_520_300)]
    assert template_of(buy).code == "JT-2121"
    assert lines(settle) == [("2010", 101_520_300, 0), ("1010", 0, 101_520_300)] and settle.date == D(2026, 12, 14)
    pos = led.bond_position(S)
    assert (pos.face, pos.book_cost, pos.accrued, pos.period_end) == (100_000_000, 101_464_286, 35_714, D(2027, 6, 10))
    assert led.cash_balance() == 300_000_000 - 101_520_300 and not led.pending_settlements()
    assert led.positions() == {}                      # 주식 보유와 섞이지 않아요


def test_daily_accrual_books_the_cumulative_target_less_what_is_carried():
    led = bought()
    assert bonds.book_accrual(led, KTB, FLOWS[S], D(2026, 12, 14)) == 8_928       # 5일치 44,642 − 치른 4일치 35,714
    assert bonds.book_accrual(led, KTB, FLOWS[S], D(2026, 12, 14)) == 0           # 같은 날 다시: 더 잡을 것이 없어요
    assert bonds.book_accrual(led, KTB, FLOWS[S], D(2026, 12, 15)) == 8_929
    assert bonds.book_accrual(led, KTB, FLOWS[S], D(2026, 12, 18)) == 26_786      # 사흘 건너뛰어도 누적 목표까지
    assert led.bond_position(S).accrued == bonds.accrued_through(FLOWS[S], 100_000_000, D(2026, 12, 18)) == 80_357
    assert led.account_balance(A.INTEREST_INCOME) == 80_357 - 35_714
    assert {template_of(e).code for e in led.journal if e.kind == "INTEREST_ACCRUAL"} == {"JT-5021"}


def test_sell_takes_cost_by_moving_average_and_separates_interest_from_the_gain():
    led = bought()
    bonds.book_accrual(led, KTB, FLOWS[S], D(2026, 12, 14))
    r = bonds.book_fill(led, KTB, FLOWS[S], "S1", D(2026, 12, 15), Side.SELL, 40_000_000, "10160", 8_000, tax=0)
    # 체결금액 40,640,000 중 경과이자 17,857(5일), 매도원가 = 101,464,286 − ⌊101,464,286 × 0.6⌋
    assert (r.gross, r.net, r.cost_of_sale, r.realized_pnl) == (40_640_000, 40_632_000, 40_585_715, 36_428)
    e = led.journal[-1]
    assert lines(e) == [("1020", 40_632_000, 0), ("5030", 8_000, 0), ("1300", 0, 40_585_715), ("1050", 0, 17_857),
                        ("4060", 0, 36_428)]
    assert template_of(e).code == "JT-2122"
    pos = led.bond_position(S)
    assert (pos.face, pos.book_cost, pos.accrued) == (60_000_000, 60_878_571, 44_642 - 17_857)
    led.settle_due(D(2026, 12, 15))
    assert led.account_balance(A.SELL_RECEIVABLE) == 0


def test_a_sell_withholds_tax_on_the_interest_of_the_holding_period_only():
    led = bought()
    r = bonds.book_fill(led, KTB, FLOWS[S], "S1", D(2026, 12, 24), Side.SELL, 100_000_000, "10150", 0)
    # 경과이자 14일 125,000 − 살 때 치른 35,714 = 보유기간 이자 89,286 → 14% 12,500 + 1.4% 1,250
    assert led.events[-1].tax == 13_750 and r.net == 101_500_000 - 13_750
    assert led.account_balance(A.PREPAID_TAX) == 13_750
    assert led.account_balance(A.INTEREST_INCOME) == 89_286          # 발생을 한 번도 안 잡았어도 매도 때 따라잡아요
    assert led.bond_position(S).face == 0 and led.account_balance(A.ACCRUED_INTEREST) == 0


def test_coupon_clears_the_receivable_and_the_next_period_starts_from_zero():
    led = bought()
    eve, pay = D(2027, 6, 9), D(2027, 6, 10)
    bonds.book_accrual(led, KTB, FLOWS[S], eve)
    assert led.bond_position(S).accrued == 1_625_000                 # 기간 마지막 날의 누적 = 이표 금액
    assert bonds.book_coupon(led, KTB, FLOWS[S], pay) == (1_625_000, 244_750)   # (1,625,000 − 35,714) × 15.4%
    e = led.journal[-1]
    assert lines(e) == [("1010", 1_380_250, 0), ("1040", 244_750, 0), ("1050", 0, 1_625_000)]
    assert template_of(e).code == "JT-5023" and e.source_id == f"{S}-20270610"
    assert bonds.book_coupon(led, KTB, FLOWS[S], pay) is None
    with pytest.raises(BondLedgerError):
        led.pay_bond_coupon(pay, S, pay, 1_625_000)
    pos = led.bond_position(S)                                       # 이표를 확인하면서 새 기간 첫날 하루치도 잡았어요
    assert (pos.accrued, pos.period_end, pos.coupon_due) == (8_879, D(2027, 12, 10), 0)   # 1,625,000 ÷ 183
    assert bonds.book_accrual(led, KTB, FLOWS[S], pay) == 0


def test_a_coupon_paid_after_the_next_period_began_waits_as_its_own_receivable():
    led = bought()
    bonds.book_accrual(led, KTB, FLOWS[S], D(2027, 6, 8))            # 마지막 날 발생을 놓쳤어요
    bonds.book_accrual(led, KTB, FLOWS[S], D(2027, 6, 11))           # 지난 기간을 이표 금액까지 채우고 새 기간 이틀치
    pos = led.bond_position(S)
    assert (pos.coupon_due, pos.accrued) == (1_625_000, 17_759)
    led.revalue(D(2027, 6, 11), {}, {S: "10100"})
    nav = led.nav(D(2027, 6, 11), {}, {S: "10100"})
    assert nav.market_value == 101_000_000 and nav.receivables == 1_625_000
    assert bonds.book_coupon(led, KTB, FLOWS[S], D(2027, 6, 11), tax=0) == (1_625_000, 0)
    assert led.bond_position(S).coupon_due == 0 and led.account_balance(A.ACCRUED_INTEREST) == 17_759


def test_redemption_returns_the_principal_after_the_last_coupon():
    led = new_ledger()
    sym, flows, day = SHORT.isin, FLOWS[SHORT.isin], D(2027, 5, 10)
    led.deposit(day, 100_000_000)
    bonds.book_fill(led, SHORT, flows, "B1", day, Side.BUY, 50_000_000, "10010", 0)
    led.settle_due(day)
    mat = SHORT.maturity
    with pytest.raises(bonds.BondError):
        bonds.book_redemption(led, SHORT, flows, D(2027, 6, 9))
    bonds.book_accrual(led, SHORT, flows, mat)                       # 만기일: 마지막 기간을 이표 금액까지만
    with pytest.raises(BondLedgerError):                             # 마지막 이자를 먼저
        bonds.book_redemption(led, SHORT, flows, mat)
    assert bonds.book_coupon(led, SHORT, flows, mat, tax=0)[0] == 625_000
    cost = led.bond_position(sym).book_cost
    assert bonds.book_redemption(led, SHORT, flows, mat) == 50_000_000 - cost
    e = led.journal[-1]
    assert e.kind == "REDEMPTION" and template_of(e).code in ("JT-5121", "JT-5122")
    assert led.bond_positions() == {} and led.account_balance(A.FVPL_BOND) == 0
    assert bonds.book_accrual(led, SHORT, flows, mat) == 0 and bonds.book_redemption(led, SHORT, flows, mat) is None
    # 든 돈과 나온 돈: 예치금 = 입금 − 매수 + 이자 + 원금
    assert led.cash_balance() == 100_000_000 - led.execution_result("B1").net + 625_000 + 50_000_000


def test_valuation_sets_the_price_less_accrued_interest_against_the_book_cost():
    led = bought()
    day = D(2026, 12, 14)
    bonds.book_accrual(led, KTB, FLOWS[S], day)
    led.revalue(day, {}, {S: Decimal("10152.5")})
    assert lines(led.journal[-1]) == [("1310", 16_072, 0), ("4020", 0, 16_072)]   # 101,525,000 − 44,642 − 101,464,286
    nav = led.nav(day, {}, {S: Decimal("10152.5")})
    assert nav.market_value == 101_525_000
    assert nav.net_assets == nav.cash + 101_525_000 == sum(
        led.account_balance(a) for a in (A.CASH, A.FVPL_BOND, A.FVPL_BOND_VALUATION, A.ACCRUED_INTEREST))
    led.revalue(D(2026, 12, 15), {}, {S: "10140"})
    rev, val = led.journal[-2:]
    assert (rev.kind, template_of(rev).code, rev.reverses.kind) == ("BOND_VALUATION_REVERSAL", "JT-4021", "BOND_VALUATION")
    assert (val.kind, template_of(val).code) == ("BOND_VALUATION", "JT-4122")
    with pytest.raises(ValueError, match="no close"):                # 보유 채권의 가격이 빠지면 평가하지 않아요
        led.revalue(D(2026, 12, 16), {})
    with pytest.raises(ValueError, match="no bond price"):
        led.nav(D(2026, 12, 16), {})
    assert led.journal[-1] is val


def test_a_fill_of_a_closed_day_is_booked_on_the_open_day():
    led = bought()
    day = D(2026, 12, 14)
    led.revalue(day, {}, {S: "10150"})
    led.nav(day, {}, {S: "10150"})
    led.close_day(day)
    bonds.book_fill(led, KTB, FLOWS[S], "B2", day, Side.BUY, 10_000_000, "10150", 0)
    ev, e = led.events[-1], led.journal[-1]
    assert ev.booked_on == D(2026, 12, 15) and (e.kind, e.date, template_of(e).code) == ("LATE_EXECUTION", ev.booked_on, "JT-2124")
    with pytest.raises(ClosedDayError):
        led.accrue_bond(day, S, D(2027, 6, 10), 99_999)


def test_refused_commands_leave_no_trace():
    led = bought()
    before = (led.events, led.journal, led.bond_positions(), led.bond_moves())
    f = FLOWS[S]
    with pytest.raises(ShortSellError):
        bonds.book_fill(led, KTB, f, "S1", D(2026, 12, 14), Side.SELL, 100_001_000, "10150")
    with pytest.raises(ValueError, match="duplicate"):
        bonds.book_fill(led, KTB, f, "B1", D(2026, 12, 14), Side.BUY, 1_000_000, "10150")
    with pytest.raises(ValueError):                                   # 액면 1,000원 단위
        bonds.book_fill(led, KTB, f, "B2", D(2026, 12, 14), Side.BUY, 1_500, "10150")
    with pytest.raises(bonds.BondError):                              # 호가단위 0.5원 (잔존 2~10년)
        bonds.book_fill(led, KTB, f, "B2", D(2026, 12, 14), Side.BUY, 1_000_000, "10150.3")
    with pytest.raises(BondLedgerError):                              # 주식 명령으로는 채권을 기록하지 않아요
        led.execute("X1", D(2026, 12, 14), S, Side.BUY, 10, 10_000)
    with pytest.raises(BondLedgerError):
        led.execute_bond("X2", D(2026, 12, 14), "KP", Side.BUY, 1_000_000, 10_000, 0, D(2027, 6, 10))
    with pytest.raises(BondLedgerError):                              # 아직 지급일이 아니에요
        led.pay_bond_coupon(D(2026, 12, 14), S, D(2027, 6, 10), 1_625_000)
    with pytest.raises(BondLedgerError):
        led.redeem_bond(D(2026, 12, 14), S, 100_000_000)              # 미수수익이 남아 있어요
    led.deposit(D(2026, 12, 16), 1)
    with pytest.raises(BehindBooksError):
        led.accrue_bond(D(2026, 12, 15), S, D(2027, 6, 10), 50_000)
    assert (led.events[:-1], led.journal[:-1], led.bond_positions(), led.bond_moves()) == before


def test_events_survive_the_stored_form_and_a_valuation_without_bonds_keeps_its_old_payload():
    led = bought()
    bonds.book_accrual(led, KTB, FLOWS[S], D(2026, 12, 14))
    led.revalue(D(2026, 12, 14), {}, {S: Decimal("10152.5")})
    led.nav(D(2026, 12, 14), {}, {S: Decimal("10152.5")})
    stored = [(type(e).__name__, json.loads(json.dumps(to_payload(e)))) for e in led.events]
    assert tuple(from_payload(t, p) for t, p in stored) == led.events
    assert stored[1][1] == {"exec_id": "B1", "trade_date": "2026-12-14", "symbol": S, "side": "BUY", "face": 100_000_000,
                            "price": "10150.0", "accrued": 35_714, "period_end": "2027-06-10", "commission": 20_300,
                            "tax": 0}
    plain = new_ledger()
    plain.deposit(D(2026, 12, 14), 1_000)
    plain.revalue(D(2026, 12, 14), {})
    assert to_payload(plain.events[-1]) == {"date": "2026-12-14", "closes": []}


def test_withholding_default():
    assert bonds.interest_withholding(89_286) == 12_500 + 1_250
    assert bonds.interest_withholding(0) == bonds.interest_withholding(-5) == 0


# ---------- 무작위 흐름 ----------

hypothesis = pytest.importorskip("hypothesis")
from hypothesis import HealthCheck, settings, strategies as st  # noqa: E402
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, precondition, rule  # noqa: E402

SYMS = sorted(ISSUES)
START = D(2026, 12, 1)
LAST = D(2027, 12, 20)          # 세 종목의 이표 여러 번과 두 종목의 만기를 지나요


def model_accrued(sym: str, face: int, settle: dt.date) -> int:
    """경과이자를 스펙의 식으로 다시: 액면 × 표면이율 ÷ 연 지급 횟수 × 경과일수 ÷ 기간일수, 원 미만 절사."""
    issue = ISSUES[sym]
    f = next(f for f in FLOWS[sym] if f.period_start <= settle < f.period_end)
    per_year = 12 // issue.interest_months
    coupon = Fraction(face) * Fraction(issue.coupon_rate) / 100 / per_year
    return math.floor(coupon * (settle - f.period_start).days / (f.period_end - f.period_start).days)


class BondLedgerMachine(RuleBasedStateMachine):
    @initialize(cash=st.integers(min_value=10**9, max_value=10**10))
    def start(self, cash):
        self.led = new_ledger()
        self.day = START
        self.led.deposit(self.day, cash)
        self.n = 0
        self.face = {s: 0 for s in SYMS}
        self.cost = {s: Fraction(0) for s in SYMS}       # 원 미만까지의 장부금액 (이동평균)
        self.cash = cash
        self.paid_accrued = 0                             # 살 때 치른 경과이자
        self.got_interest = 0                             # 받은 이자: 이표 + 매도 때 받은 경과이자
        self.taxes = 0
        self.fees = 0
        self.realized = 0
        self.accrued_today: set[str] = set()

    def open(self, sym) -> bool:
        return self.day < ISSUES[sym].maturity

    def catch_up(self):
        """그날 할 일을 순서대로: 지급일이 된 이표, 만기 상환, 그리고 보유 종목의 이자 발생."""
        for sym in SYMS:
            issue, flows = ISSUES[sym], FLOWS[sym]
            pos = self.led.bond_position(sym)
            if not (pos.face or pos.receivable):
                continue
            got = bonds.book_coupon(self.led, issue, flows, self.day)
            while got:
                gross, tax = got
                assert 0 <= tax <= bonds.interest_withholding(gross)
                self.got_interest += gross
                self.taxes += tax
                self.cash += gross - tax
                got = bonds.book_coupon(self.led, issue, flows, self.day)
            if self.day >= issue.maturity and self.face[sym]:
                pnl = bonds.book_redemption(self.led, issue, flows, self.day)
                assert pnl == self.face[sym] - math.floor(self.cost[sym])
                self.cash += self.face[sym]
                self.realized += pnl
                self.face[sym], self.cost[sym] = 0, Fraction(0)
            bonds.book_accrual(self.led, issue, flows, self.day)
            self.accrued_today.add(sym)

    @rule(days=st.integers(min_value=1, max_value=45))
    @precondition(lambda self: self.day < LAST)
    def next_day(self, days):
        day = self.day + dt.timedelta(days=days)
        while not CAL.is_business_day(day):
            day += dt.timedelta(days=1)
        self.day = day
        self.accrued_today = set()
        self.catch_up()

    @rule(sym=st.sampled_from(SYMS), units=st.integers(min_value=1, max_value=500_000),
          price=st.integers(min_value=9_000, max_value=11_000), commission=st.integers(min_value=0, max_value=50_000))
    def buy(self, sym, units, price, commission):
        if not self.open(sym):
            return
        face = units * 1_000
        self.n += 1
        r = bonds.book_fill(self.led, ISSUES[sym], FLOWS[sym], f"B{self.n}", self.day, Side.BUY, face, price, commission)
        amount = face * price // 10_000
        accrued = model_accrued(sym, face, self.day)
        assert (r.gross, r.net, r.settle_date) == (amount, amount + commission, self.day)
        assert self.led.events[-1].accrued == accrued
        self.led.settle_due(self.day)
        self.face[sym] += face
        self.cost[sym] += amount - accrued
        self.cash -= amount + commission
        self.paid_accrued += accrued
        self.fees += commission

    @rule(sym=st.sampled_from(SYMS), part=st.integers(min_value=1, max_value=100),
          price=st.integers(min_value=9_000, max_value=11_000), commission=st.integers(min_value=0, max_value=50_000))
    def sell(self, sym, part, price, commission):
        held = self.face[sym]
        if not held or not self.open(sym):
            return
        face = max(1_000, held * part // 100 // 1_000 * 1_000)
        amount = face * price // 10_000
        if commission * 2 >= amount:
            return
        self.n += 1
        r = bonds.book_fill(self.led, ISSUES[sym], FLOWS[sym], f"S{self.n}", self.day, Side.SELL, face, price, commission)
        tax = self.led.events[-1].tax
        accrued = model_accrued(sym, face, self.day)
        left = held - face
        remaining = self.cost[sym] * left / held if left else Fraction(0)
        cos = math.floor(self.cost[sym]) - math.floor(remaining)
        assert (r.gross, r.cost_of_sale, r.realized_pnl) == (amount, cos, amount - accrued - cos)
        assert 0 <= tax <= bonds.interest_withholding(accrued) and r.net == amount - commission - tax
        self.led.settle_due(self.day)
        self.face[sym], self.cost[sym] = left, remaining
        self.cash += r.net
        self.got_interest += accrued
        self.taxes += tax
        self.fees += commission
        self.realized += r.realized_pnl

    @rule()
    def accrue(self):
        self.catch_up()

    @rule(prices=st.lists(st.integers(min_value=9_000, max_value=11_000), min_size=len(SYMS), max_size=len(SYMS)))
    def value(self, prices):
        self.catch_up()
        px = {s: p for s, p in zip(SYMS, prices) if self.face[s]}
        self.led.revalue(self.day, {}, px)
        nav = self.led.nav(self.day, {}, px)
        bal = self.led.account_balance
        dirty = sum(self.face[s] * p // 10_000 for s, p in px.items())
        current = sum(self.led.bond_position(s).accrued for s in px)
        due = sum(p.coupon_due for p in self.led.bond_positions().values())
        assert bal(A.FVPL_BOND) + bal(A.FVPL_BOND_VALUATION) + current == dirty                      # R-139
        assert nav.market_value == dirty and nav.receivables == due
        assert nav.net_assets == sum(bal(a) for a in (A.CASH, A.SELL_RECEIVABLE, A.FVPL_BOND, A.FVPL_BOND_VALUATION,
                                                      A.ACCRUED_INTEREST)) - bal(A.BUY_PAYABLE)

    @rule(sym=st.sampled_from(SYMS))
    def refused(self, sym):
        before = (len(self.led.events), len(self.led.journal), self.led.bond_positions())
        with pytest.raises((ShortSellError, bonds.BondError)):
            bonds.book_fill(self.led, ISSUES[sym], FLOWS[sym], "X", self.day, Side.SELL, self.face[sym] + 1_000, 10_000)
        if self.n:
            with pytest.raises((ValueError, bonds.BondError)):
                first = next(e.exec_id for e in self.led.events if hasattr(e, "exec_id") and hasattr(e, "face"))
                bonds.book_fill(self.led, ISSUES[sym], FLOWS[sym], first, self.day, Side.BUY, 1_000, 10_000)
        paid = self.led.bond_position(sym).paid_through
        if paid:
            with pytest.raises(BondLedgerError):
                self.led.pay_bond_coupon(self.day, sym, paid, 1_000)
        assert (len(self.led.events), len(self.led.journal), self.led.bond_positions()) == before

    # ----- 매 단계 뒤 -----

    @invariant()
    def books_match_the_model(self):
        bal = self.led.account_balance
        pos = {s: self.led.bond_position(s) for s in SYMS}
        assert {s: p.face for s, p in pos.items()} == self.face
        assert {s: p.book_cost for s, p in pos.items()} == {s: math.floor(c) for s, c in self.cost.items()}
        assert {s: p.exact_cost for s, p in pos.items() if p.face} == {s: c for s, c in self.cost.items() if self.face[s]}
        assert bal(A.FVPL_BOND) == sum(p.book_cost for p in pos.values())
        receivable = sum(p.receivable for p in pos.values())
        assert bal(A.ACCRUED_INTEREST) == receivable and all(p.accrued >= 0 and p.coupon_due >= 0 for p in pos.values())
        assert bal(A.INTEREST_INCOME) == self.got_interest - self.paid_accrued + receivable
        assert bal(A.CASH) == self.cash and bal(A.BUY_PAYABLE) == bal(A.SELL_RECEIVABLE) == 0
        assert bal(A.PREPAID_TAX) == self.taxes and bal(A.COMMISSION) == self.fees
        assert bal(A.BOND_GAIN) - bal(A.BOND_LOSS) == self.realized
        assert self.led.positions() == {}

    @invariant()
    def accrual_never_drifts_from_the_cashflow_table(self):
        for sym in self.accrued_today:
            pos = self.led.bond_position(sym)
            if pos.face and self.open(sym):
                # 발생을 잡은 뒤 같은 날 더 사면 그 몫의 하루치는 다음 발생 때 잡혀요: 모자랄 수는 있어도 넘지는 않아요
                assert pos.accrued <= bonds.accrued_through(FLOWS[sym], pos.face, self.day)
        for sym in SYMS:
            pos = self.led.bond_position(sym)
            if pos.face and pos.period_end and pos.period_end > self.day:
                f = next(f for f in FLOWS[sym] if f.period_end == pos.period_end)
                assert pos.accrued <= bonds.coupon_amount(f, pos.face)

    @invariant()
    def the_bond_position_ledger_adds_up(self):
        moves = self.led.bond_moves()
        for sym in SYMS:
            mine = [m for m in moves if m.symbol == sym]
            pos = self.led.bond_position(sym)
            assert sum(m.face_delta for m in mine) == pos.face
            assert sum(m.cost_delta for m in mine) == pos.book_cost
            assert sum(m.accrued_delta for m in mine) == pos.receivable
        assert sum(m.interest for m in moves) == self.led.account_balance(A.INTEREST_INCOME)
        assert sum(m.realized_pnl or 0 for m in moves) == self.realized
        assert sum(m.tax for m in moves) == self.taxes

    @invariant()
    def every_entry_fits_a_template(self):
        seen = getattr(self, "_seen", 0)
        for e in self.led.journal[seen:]:
            t = template_of(e)
            assert t is not None, (e.kind, lines(e))
            if t.code not in REVERSALS:
                fits = tuple(x.code for x in fitting(e.kind, [(ln.account.code, bool(ln.debit)) for ln in e.lines]))
                assert len(fits) == 1 or fits in CO_FIT, fits
        self._seen = len(self.led.journal)

    @invariant()
    def replay_and_the_stored_form_rebuild_the_same_ledger(self):
        if len(self.led.events) % 5:
            return
        events = [from_payload(type(e).__name__, json.loads(json.dumps(to_payload(e)))) for e in self.led.events]
        again = Ledger.replay(events, CAL, FeeSchedule.spec_v1(), INSTRUMENTS)
        assert again.events == self.led.events and again.journal == self.led.journal
        assert again.bond_positions() == self.led.bond_positions() and again.bond_moves() == self.led.bond_moves()
        assert [again.bond_position(s).exact_cost for s in SYMS] == [self.led.bond_position(s).exact_cost for s in SYMS]


EXAMPLES = int(os.environ.get("MINISTP_PROPERTY_EXAMPLES", "100"))
BondLedgerMachine.TestCase.settings = settings(
    max_examples=EXAMPLES, stateful_step_count=40, deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much])
TestBondLedgerInvariants = BondLedgerMachine.TestCase
