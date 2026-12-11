"""장부별 채권 원장의 무작위 흐름 (R-144~R-146): FVPL·상각후원가·FVOCI 세 장부가 같은 채권을 사고팔고 이자를 받아요.

계좌 원장에 채권 이벤트를 넣을 때마다 `bond_books.apply`로 장부에 나누고, 매 단계 뒤에 확인해요.
- 장부 전표는 모두 차변 합 = 대변 합이고, 금액이 음수인 줄이 없다
- 종목마다 장부 액면의 합 = 계좌 액면, 장부 미수수익의 합 = 계좌 미수수익 (실제 금액을 큰 나머지 순으로 나누니까)
- 장부 전표를 계정별로 더한 잔액 = 장부의 상태: 채무증권(1300·1320·1340) = 장부금액 합, 1050 = 미수수익 합
- 장부는 자기 보유 목적의 채무증권 계정만 쓴다. 상각후원가 장부에는 평가 계정이 없고, FVOCI 장부의 1330은 늘 3130의 반대다
- 비워진 장부(액면 0)는 채무증권 잔액도, 덧붙인 원가(수수료·상각)도 0이다
- 평가한 뒤 FVOCI 장부의 1320 + 1330 + 이번 기간 미수수익 = 액면 × 가격 ÷ 10,000
- 만기 상환은 상각후원가·FVOCI 장부에 처분손익을 남기지 않는다 (상각이 액면까지 끝나 있으니까)
"""
import datetime as dt
import os
from types import SimpleNamespace

import pytest

from ministp import bond_books, bonds
from ministp.ledger import BondRedemptionEvent, Side
from unit.test_bond_ledger import CAL, FLOWS, ISSUES, new_ledger

hypothesis = pytest.importorskip("hypothesis")
from hypothesis import HealthCheck, settings  # noqa: E402
from hypothesis import strategies as st  # noqa: E402
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, precondition, rule  # noqa: E402

D = dt.date
SYMS = sorted(ISSUES)
START, LAST = D(2026, 12, 1), D(2027, 12, 20)
BOOKS = {"B0001": SimpleNamespace(purpose="FVPL"), "B0002": SimpleNamespace(purpose="AC"),
         "B0003": SimpleNamespace(purpose="FVOCI")}
DEFAULT = "B0001"
ASSET = bond_books.ASSET_CODE
VALUATION_CODES = {"1310", "1330", "3130", "4020", "5020"}


@pytest.mark.parametrize("total,weights", [
    (0, {"a": 1, "b": 2}), (1, {"a": 1, "b": 1}), (10, {"a": 0, "b": 0}), (100, {"a": 1, "b": 1, "c": 1}),
    (7_919, {"B0001": 60_000_000, "B0002": 25_000_000, "B0003": 15_000_000})])
def test_split_keeps_the_total_and_gives_ties_to_the_first_book(total, weights):
    out = bond_books.split(total, weights)
    assert set(out) == set(weights) and all(v >= 0 for v in out.values())
    assert sum(out.values()) == (total if sum(weights.values()) > 0 else 0)
    whole = sum(weights.values())
    for k, w in weights.items():                 # 몫은 정확한 비율에서 1원 넘게 벗어나지 않아요
        assert whole == 0 or abs(out[k] * whole - total * w) < whole


class BondBooksMachine(RuleBasedStateMachine):
    @initialize()
    def start(self):
        self.led = new_ledger()
        self.day = START
        self.led.deposit(self.day, 10**11)
        self.bb = bond_books.BondBooks(issues={s: (ISSUES[s], FLOWS[s]) for s in SYMS})
        self.fed = 0
        self.n = 0
        self.bal = {b: {} for b in BOOKS}            # 장부 -> 계정코드 -> 잔액 (차변 +)
        self.valued_on = None                        # 마지막 평가 뒤로 아무 일도 없었으면 그 가격
        self.feed()

    def feed(self):
        """계좌 원장의 새 이벤트를 장부에 나눠요 (`allocation.book_ledger`가 하는 일)."""
        for ev in self.led.events[self.fed:]:
            before = {b: (self.bal[b].get("4060", 0), self.bal[b].get("5060", 0)) for b in BOOKS}
            for book, day, kind, ref, sym, lines in bond_books.apply(self.bb, None, self.led, ev, BOOKS, DEFAULT):
                assert sum(dr for _, dr, _ in lines) == sum(cr for _, _, cr in lines), (book, kind, lines)
                assert all(dr >= 0 and cr >= 0 and (dr == 0 or cr == 0) for _, dr, cr in lines), (book, kind, lines)
                own = ASSET[BOOKS[book].purpose]
                assert not ({c for c, _, _ in lines} & (set(ASSET.values()) - {own})), (book, kind, lines)
                for code, dr, cr in lines:
                    self.bal[book][code] = self.bal[book].get(code, 0) + dr - cr
            if isinstance(ev, BondRedemptionEvent):   # 상각이 액면까지 끝나 있어 상환에는 처분손익이 없어요
                for b in ("B0002", "B0003"):
                    assert (self.bal[b].get("4060", 0), self.bal[b].get("5060", 0)) == before[b], (b, ev)
        self.fed = len(self.led.events)

    def open(self, sym) -> bool:
        return self.day < ISSUES[sym].maturity

    def face(self, book, sym) -> int:
        p = self.bb.position(book, sym)
        return p.face if p else 0

    def catch_up(self):
        for sym in SYMS:
            issue, flows = ISSUES[sym], FLOWS[sym]
            pos = self.led.bond_position(sym)
            if not (pos.face or pos.receivable):
                continue
            while bonds.book_coupon(self.led, issue, flows, self.day):
                pass
            if self.day >= issue.maturity and self.led.bond_position(sym).face:
                bonds.book_redemption(self.led, issue, flows, self.day)
            bonds.book_accrual(self.led, issue, flows, self.day)
        self.feed()
        self.valued_on = None

    @rule(days=st.integers(min_value=1, max_value=60))
    @precondition(lambda self: self.day < LAST)
    def next_day(self, days):
        day = self.day + dt.timedelta(days=days)
        while not CAL.is_business_day(day):
            day += dt.timedelta(days=1)
        self.day = day
        self.catch_up()

    @rule(book=st.sampled_from(sorted(BOOKS)), sym=st.sampled_from(SYMS), units=st.integers(min_value=1, max_value=300_000),
          price=st.integers(min_value=9_000, max_value=11_000), commission=st.integers(min_value=0, max_value=50_000))
    def buy(self, book, sym, units, price, commission):
        if not self.open(sym):
            return
        self.n += 1
        self.bb.order_books[f"O{self.n}"] = book
        bonds.book_fill(self.led, ISSUES[sym], FLOWS[sym], f"O{self.n}-1", self.day, Side.BUY, units * 1_000, price, commission)
        self.led.settle_due(self.day)
        self.feed()
        self.valued_on = None

    @rule(book=st.sampled_from(sorted(BOOKS)), sym=st.sampled_from(SYMS), part=st.integers(min_value=1, max_value=100),
          price=st.integers(min_value=9_000, max_value=11_000), commission=st.integers(min_value=0, max_value=50_000))
    def sell(self, book, sym, part, price, commission):
        held = self.face(book, sym)
        if not held or not self.open(sym):
            return
        face = max(1_000, held * part // 100 // 1_000 * 1_000)
        if commission * 2 >= face * price // 10_000:
            return
        self.n += 1
        self.bb.order_books[f"O{self.n}"] = book
        bonds.book_fill(self.led, ISSUES[sym], FLOWS[sym], f"O{self.n}-1", self.day, Side.SELL, face, price, commission)
        self.led.settle_due(self.day)
        self.feed()
        self.valued_on = None

    @rule(prices=st.lists(st.integers(min_value=9_000, max_value=11_000), min_size=len(SYMS), max_size=len(SYMS)))
    def value(self, prices):
        self.catch_up()
        px = {s: p for s, p in zip(SYMS, prices) if self.led.bond_position(s).face}
        self.led.revalue(self.day, {}, px)
        self.feed()
        self.valued_on = px

    # ----- 매 단계 뒤 -----

    @invariant()
    def books_add_up_to_the_account(self):
        for sym in SYMS:
            pos = self.led.bond_position(sym)
            mine = [self.bb.position(b, sym) for b in BOOKS if self.bb.position(b, sym)]
            assert sum(p.face for p in mine) == pos.face, sym
            assert sum(p.receivable for p in mine) == pos.receivable, sym
            assert all(p.accrued >= 0 and p.coupon_due >= 0 for p in mine)

    @invariant()
    def the_entries_carry_the_state(self):
        for book, info in BOOKS.items():
            bal = self.bal[book]
            held = {s: self.bb.position(book, s) for s in SYMS if self.bb.position(book, s)}
            assert bal.get(ASSET[info.purpose], 0) == sum(self.bb.cost(book, s) for s in held), book
            assert bal.get("1050", 0) == sum(p.receivable for p in held.values()), book
            for s in SYMS:
                if not self.face(book, s):
                    assert self.bb.overlay.get((book, s), 0) == 0 and self.bb.cost(book, s) == 0, (book, s)
            if info.purpose == "AC":
                assert not (VALUATION_CODES & {c for c, v in bal.items() if v}), bal
            if info.purpose == "FVOCI":
                assert bal.get("1330", 0) == -bal.get("3130", 0) and not bal.get("1310", 0), bal
            if info.purpose == "FVPL":
                assert not any(bal.get(c, 0) for c in ("1330", "3130")), bal

    @invariant()
    def fvoci_is_carried_at_fair_value_right_after_a_valuation(self):
        if self.valued_on is None:
            return
        book = "B0003"
        held = {s: self.bb.position(book, s) for s in SYMS if self.face(book, s)}
        fair = sum(p.face * self.valued_on[s] // 10_000 for s, p in held.items())
        current = sum(p.accrued for p in held.values())
        bal = self.bal[book]
        assert bal.get("1320", 0) + bal.get("1330", 0) + current == fair, (bal, fair, current)
        fv = "B0001"                               # FVPL 장부도 같은 값으로 (R-139)
        held = {s: self.bb.position(fv, s) for s in SYMS if self.face(fv, s)}
        assert self.bal[fv].get("1300", 0) + self.bal[fv].get("1310", 0) + sum(p.accrued for p in held.values()) == sum(
            p.face * self.valued_on[s] // 10_000 for s, p in held.items())


BondBooksMachine.TestCase.settings = settings(
    max_examples=int(os.environ.get("MINISTP_PROPERTY_EXAMPLES", "100")) // 2 or 1, stateful_step_count=30, deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much])
TestBondBooks = BondBooksMachine.TestCase
