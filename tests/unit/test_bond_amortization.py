"""유효이자율과 상각후원가 (R-143): 예시와 무작위 성질."""
import datetime as dt
from decimal import Decimal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from ministp import bond_amortization as am
from ministp import bonds
from ministp.bonds import BondError, BondIssue

D = dt.date.fromisoformat
KTB = BondIssue("KR103501GE64", "국고03250-2906(26-4)", D("2026-06-10"), D("2029-06-10"), Decimal("3.25"))
FLOWS = bonds.build_cashflows(KTB)
FACE = 100_000_000
ONE = dt.timedelta(days=1)


def test_buying_at_par_on_issue_gives_about_the_coupon_yield():
    b = am.start_basis(FLOWS, FACE, KTB.issue_date, FACE)
    assert Decimal("3.27") < b.rate < Decimal("3.28")          # 반기 1.625% 복리 ≈ 연 3.276%
    assert b.carrying(FLOWS, KTB.issue_date - ONE) == FACE
    for f in FLOWS[:-1]:                                        # 이자지급일 전날 끝: 이표가 빠져 다시 액면 근처
        assert abs(b.carrying(FLOWS, f.period_end - ONE) - FACE) <= 30_000
    assert b.carrying(FLOWS, KTB.maturity - ONE) == 0 and b.income_through(FLOWS, KTB.maturity) == 6 * 1_625_000


def test_a_discount_is_earned_as_interest_until_maturity():
    cost = bonds.trade_amount(FACE, "9700") + 0                 # 12/14 결제, 경과이자 포함 97,000,000
    b = am.start_basis(FLOWS, FACE, D("2026-12-14"), cost)
    assert b.rate > Decimal("4.5")
    total = 5 * 1_625_000 + FACE - cost                         # 남은 이표 다섯 번 + 원금 − 치른 돈
    assert b.income_through(FLOWS, D("2029-06-09")) == total == b.income_through(FLOWS, D("2030-01-01"))
    days = [D("2026-12-14") + dt.timedelta(days=30 * i) for i in range(30)]
    incomes = [b.income_through(FLOWS, d) for d in days]
    assert incomes == sorted(incomes) and incomes[0] > 0        # 날마다 늘기만 해요
    assert b.income_through(FLOWS, D("2026-12-13")) == 0
    # 표면이자만 잡을 때보다 많이 잡아요: 그 차이가 할인액 상각
    coupon_only = bonds.accrued_through(FLOWS, FACE, D("2027-03-14")) - bonds.accrued_interest(FLOWS, FACE, D("2026-12-14"))
    assert b.income_through(FLOWS, D("2027-03-14")) > coupon_only


def test_buying_more_blends_the_rate_and_selling_keeps_it():
    first = am.start_basis(FLOWS, FACE, D("2026-12-14"), 97_000_000)
    held = first.carrying(FLOWS, D("2027-01-14"))
    both = am.add_to(first, FLOWS, FACE, D("2027-01-15"), 101_000_000)
    assert (both.face, both.cost, both.start) == (2 * FACE, held + 101_000_000, D("2027-01-15"))
    alone = am.start_basis(FLOWS, FACE, D("2027-01-15"), 101_000_000)
    assert alone.rate < both.rate < first.rate
    left, out = am.reduce(both, FLOWS, FACE // 2, D("2027-02-15"))
    before = both.carrying(FLOWS, D("2027-02-14"))
    assert left.rate == both.rate and left.face == 150_000_000 and left.cost + out == before
    assert abs(out * 4 - before) <= 4                            # 4분의 1 몫
    gone, all_out = am.reduce(left, FLOWS, left.face, D("2027-02-15"))
    assert gone is None and all_out == left.cost
    assert am.add_to(None, FLOWS, FACE, D("2027-01-15"), 101_000_000) == alone


def test_what_cannot_be_solved_is_refused():
    with pytest.raises(BondError):
        am.effective_rate(FLOWS, FACE, KTB.maturity, FACE)        # 남은 현금흐름 없음
    with pytest.raises(BondError):
        am.effective_rate(FLOWS, FACE, D("2026-12-14"), 0)
    with pytest.raises(BondError):
        am.effective_rate(FLOWS, FACE, D("2029-06-01"), FACE // 2)  # 만기 9일 전 반값: 이율이 범위 밖
    with pytest.raises(BondError):
        am.reduce(am.start_basis(FLOWS, FACE, D("2026-12-14"), FACE), FLOWS, 2 * FACE, D("2027-01-04"))


@settings(max_examples=60, deadline=None)
@given(st.integers(0, 1_000), st.integers(1, 500), st.integers(9_300, 11_000), st.data())
def test_income_is_monotone_and_sums_to_cash_received_less_cost(offset, thousands, price, data):
    """무작위 매수일·액면·가격: 이자수익 누적 목표는 (합리적인 가격에서) 줄지 않고, 만기까지의 합은 받은 돈 − 치른 돈."""
    at = KTB.issue_date + dt.timedelta(days=offset)
    face = thousands * 1_000
    cost = bonds.trade_amount(face, price)
    b = am.start_basis(FLOWS, face, at, cost)
    left = sum(bonds.coupon_amount(f, face) + bonds.principal_amount(f, face) for f in FLOWS if f.period_end > at)
    assert b.income_through(FLOWS, KTB.maturity - ONE) == left - cost
    assert b.carrying(FLOWS, KTB.maturity - ONE) == 0
    assert abs(b.carrying(FLOWS, at - ONE) - cost) <= 0          # 기준일 전날 끝 = 치른 돈
    d1 = at + dt.timedelta(days=data.draw(st.integers(0, (KTB.maturity - at).days - 1)))
    d2 = d1 + dt.timedelta(days=data.draw(st.integers(0, (KTB.maturity - d1).days - 1)))
    if b.rate >= 0:
        assert b.income_through(FLOWS, d1) <= b.income_through(FLOWS, d2) + 1   # 원 미만 절사 1원
    # 현재가치를 유효이자율로 다시 구하면 치른 돈 (이율을 여섯 자리로 끊어 생기는 차이만)
    assert abs(am.present_value(FLOWS, face, at, b.rate) - cost) <= max(2, face // 1_000_000)


def test_clamp_returns_the_end_of_the_range_instead_of_stopping():
    """이미 원장에 있는 체결을 장부에 나눌 때는 멈추지 않아요: 범위 밖이면 범위의 끝 값 (주문 전 확인이 먼저 막아요)."""
    from ministp import bonds
    from ministp.bond_amortization import effective_rate
    issue = bonds.BondIssue("KR103502G763", "국고02500-2706", dt.date(2025, 6, 10), dt.date(2027, 6, 10), Decimal("2.5"))
    flows = bonds.build_cashflows(issue)
    day = dt.date(2026, 12, 1)
    with pytest.raises(bonds.BondError, match="범위"):
        effective_rate(flows, 1_000, day, 100_000)
    assert effective_rate(flows, 1_000, day, 100_000, clamp=True) == Decimal("-90")
    assert effective_rate(flows, 1_000_000, day, 1, clamp=True) == Decimal("1000")
    assert effective_rate(flows, 1_000_000, day, 0, clamp=True) == Decimal("1000")
    assert effective_rate(flows, 1_000_000, day, 990_000, clamp=True) == effective_rate(flows, 1_000_000, day, 990_000)
