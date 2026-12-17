"""채권 종목·현금흐름표·경과이자 (R-134)와 자산별 거래 규칙 (R-133)."""
import datetime as dt
import os
from decimal import Decimal
from fractions import Fraction

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from ministp import asset_rules, bonds
from ministp.bonds import BondError, BondIssue
from ministp.calendar import BusinessCalendar, CalendarNotLoadedError
from ministp.instruments import AssetType

D = dt.date.fromisoformat
KTB = BondIssue("KR103501GE64", "국고03250-2906(26-4)", D("2026-06-10"), D("2029-06-10"), Decimal("3.25"))
FLOWS = bonds.build_cashflows(KTB)
FACE = 100_000_000


def test_cashflows_run_from_issue_to_maturity_every_six_months():
    assert [(f.seq, f.period_start, f.period_end) for f in FLOWS] == [
        (1, D("2026-06-10"), D("2026-12-10")), (2, D("2026-12-10"), D("2027-06-10")),
        (3, D("2027-06-10"), D("2027-12-10")), (4, D("2027-12-10"), D("2028-06-10")),
        (5, D("2028-06-10"), D("2028-12-10")), (6, D("2028-12-10"), D("2029-06-10"))]
    assert all(f.interest == Fraction("162.5") for f in FLOWS)                 # 10,000 × 3.25% ÷ 2
    assert [f.principal for f in FLOWS] == [0, 0, 0, 0, 0, 10_000]
    assert bonds.cashflow_problems(KTB, FLOWS) == []


def test_design_example_buy_on_1214():
    """설계안의 숫자 예시: 12/14 결제, 액면 1억, 가격 10,150.0."""
    assert bonds.trade_amount(FACE, "10150.0") == 101_500_000
    assert bonds.accrued_interest(FLOWS, FACE, D("2026-12-14")) == 35_714      # 4일 ÷ 182일
    assert bonds.accrued_through(FLOWS, FACE, D("2026-12-14")) == 44_642       # 결제일 포함 5일
    assert bonds.coupon_amount(FLOWS[1], FACE) == 1_625_000
    assert bonds.principal_amount(FLOWS[-1], FACE) == FACE


def test_accrued_interest_is_zero_on_a_coupon_date_and_full_the_day_before():
    assert bonds.accrued_interest(FLOWS, FACE, D("2026-12-10")) == 0
    assert bonds.accrued_interest(FLOWS, FACE, D("2027-06-09")) == 1_625_000 * 181 // 182
    assert bonds.accrued_through(FLOWS, FACE, D("2027-06-09")) == 1_625_000    # 기간 마지막 날의 누적 = 회차 이자


@pytest.mark.parametrize("day", ["2026-06-09", "2029-06-10", "2030-01-01"])
def test_no_interest_period_before_issue_or_from_maturity(day):
    with pytest.raises(BondError, match="이자 기간 밖"):
        bonds.accrued_interest(FLOWS, FACE, D(day))


@pytest.mark.parametrize("face", [0, -1000, 1500, 999])
def test_face_must_be_a_positive_multiple_of_1000(face):
    with pytest.raises(BondError, match="1,000원 단위"):
        bonds.accrued_interest(FLOWS, face, D("2026-12-14"))


def test_short_first_period_gets_interest_by_days():
    """발행일이 이자 주기에 맞지 않으면 첫 기간이 짧고, 이자는 정상 기간 일수에 대한 비율이에요."""
    issue = BondIssue("KR1035017G99", "국고 짧은 첫 기간", D("2026-09-10"), D("2028-06-10"), Decimal("3.00"))
    flows = bonds.build_cashflows(issue)
    assert (flows[0].period_start, flows[0].period_end) == (D("2026-09-10"), D("2026-12-10"))
    assert flows[0].interest == Fraction(150) * 91 / 183                       # 6/10~12/10이 183일, 실제 91일
    assert all(f.interest == 150 for f in flows[1:])
    assert bonds.cashflow_problems(issue, flows) == []


def test_month_end_maturity_keeps_month_end_dates():
    issue = BondIssue("KR1035017H00", "월말 지급", D("2026-08-31"), D("2028-08-31"), Decimal("2.00"))
    assert [f.period_end for f in bonds.build_cashflows(issue)] == [
        D("2027-02-28"), D("2027-08-31"), D("2028-02-29"), D("2028-08-31")]


@pytest.mark.parametrize("change, message", [
    (dict(isin="KR10350"), "ISIN 12자리"), (dict(isin="kr103501ge64"), "ISIN 12자리"),
    (dict(maturity=D("2026-06-10")), "발행일"), (dict(coupon_rate=Decimal("0")), "표면이율"),
    (dict(coupon_rate=Decimal("3.25001")), "넷째 자리"), (dict(interest_months=5), "이자 지급 주기"),
    (dict(interest_type="DISCOUNT"), "이표채"), (dict(day_count="30_360"), "일수 계산"),
    (dict(bond_class="CORP"), "국고채"), (dict(inflation_linked=True), "물가연동"), (dict(name=" "), "종목명")])
def test_terms_not_supported_are_refused(change, message):
    from dataclasses import replace
    with pytest.raises(BondError, match=message):
        bonds.build_cashflows(replace(KTB, **change))


def test_cashflow_problems_name_what_is_wrong():
    from dataclasses import replace
    broken = FLOWS[:2] + (replace(FLOWS[2], interest=Fraction(100)),) + FLOWS[4:]
    problems = " / ".join(bonds.cashflow_problems(KTB, broken))
    assert "표면이율과 달라요" in problems and "이어지지 않아요" in problems and "차례대로가 아니에요" in problems
    assert bonds.cashflow_problems(KTB, ()) == ["현금흐름이 한 줄도 없어요"]


def test_tick_size_follows_remaining_maturity():
    assert bonds.tick_size(KTB, D("2026-12-14")) == Decimal("0.5")             # 2.49년
    assert bonds.tick_size(KTB, D("2027-06-10")) == Decimal("0.5")             # 꼭 2년 남은 날은 2년 이상
    assert bonds.tick_size(KTB, D("2027-06-11")) == Decimal("0.1")             # 2년 미만
    long = BondIssue("KR1035017J00", "국고 30년", D("2026-09-10"), D("2056-09-10"), Decimal("2.75"))
    assert bonds.tick_size(long, D("2026-12-14")) == Decimal("1")
    assert bonds.check_price(KTB, D("2026-12-14"), "10150.5") == Decimal("10150.5")
    for bad in ("10150.3", "0", "-1", "NaN"):
        with pytest.raises(BondError, match="호가단위"):
            bonds.check_price(KTB, D("2026-12-14"), bad)


def test_pay_date_moves_to_the_next_business_day():
    cal = BusinessCalendar(loaded_years={2027, 2028}, holidays=set())
    assert bonds.pay_date(FLOWS[1], cal) == D("2027-06-10")                    # 목요일
    assert bonds.pay_date(FLOWS[3], cal) == D("2028-06-12")                    # 6/10 토요일 → 월요일
    with pytest.raises(CalendarNotLoadedError):                                # 2029년 휴장일은 아직 몰라요
        bonds.pay_date(FLOWS[5], cal)


# ---------- 속성 ----------
# 평소(PR마다)에는 200가지, 깊게 돌릴 때는 MINISTP_PROPERTY_EXAMPLES=3000처럼 늘려요 (.github/workflows/properties.yml).
EXAMPLES = int(os.environ.get("MINISTP_PROPERTY_EXAMPLES", "200"))

@st.composite
def issues(draw):
    issue_date = draw(st.dates(D("2015-01-01"), D("2030-12-31")))
    months = draw(st.sampled_from([3, 6, 12]))
    maturity = issue_date + dt.timedelta(days=draw(st.integers(40, 365 * 30)))
    rate = Decimal(draw(st.integers(1, 99_999))) / 10_000                       # 0.0001% ~ 9.9999%
    return BondIssue("KR1035010000", "속성 시험 국고채", issue_date, maturity, rate, months)


@settings(max_examples=EXAMPLES, deadline=None)
@given(issues())
def test_built_cashflows_always_pass_their_own_check(issue):
    flows = bonds.build_cashflows(issue)
    assert bonds.cashflow_problems(issue, flows) == []
    assert flows[0].period_start == issue.issue_date and flows[-1].period_end == issue.maturity
    assert sum(f.principal for f in flows) == bonds.PRICE_BASE
    assert all(a.period_end == b.period_start for a, b in zip(flows, flows[1:]))


@settings(max_examples=EXAMPLES, deadline=None)
@given(issues(), st.integers(1, 5_000_000), st.data())
def test_accrual_never_drifts_from_the_coupon(issue, thousands, data):
    """경과이자는 0 이상 회차 이자 이하이고 날이 갈수록 줄지 않으며, 누적 목표는 기간 마지막 날에 회차 이자와 1원도
    다르지 않아요. 하루치 증가분의 합이 회차 이자와 같다는 뜻이에요(끝수가 쌓이지 않음)."""
    face = thousands * 1_000
    flows = bonds.build_cashflows(issue)
    f = data.draw(st.sampled_from(flows))
    coupon = bonds.coupon_amount(f, face)
    day = f.period_start + dt.timedelta(days=data.draw(st.integers(0, f.days - 1)))
    accrued = bonds.accrued_interest(flows, face, day)
    assert 0 <= accrued <= coupon
    assert bonds.accrued_interest(flows, face, f.period_start) == 0
    assert bonds.accrued_through(flows, face, f.period_end - dt.timedelta(days=1)) == coupon
    if day > f.period_start:
        before = day - dt.timedelta(days=1)
        assert bonds.accrued_interest(flows, face, before) <= accrued
        assert bonds.accrued_through(flows, face, before) == accrued          # 전날까지의 누적 = 오늘 결제의 경과이자


@settings(max_examples=EXAMPLES, deadline=None)
@given(issues(), st.integers(1, 1_000_000), st.integers(1, 1_000_000), st.data())
def test_splitting_a_face_loses_less_than_one_won_per_part(issue, a, b, data):
    """액면을 두 장부로 나누면 각자 절사한 경과이자의 합은 통째로 계산한 값보다 크지 않고 1원 넘게 작지도 않아요
    (장부 배분에서 끝수를 큰 나머지 순으로 메우는 근거)."""
    flows = bonds.build_cashflows(issue)
    f = data.draw(st.sampled_from(flows))
    day = f.period_start + dt.timedelta(days=data.draw(st.integers(0, f.days - 1)))
    whole = bonds.accrued_interest(flows, (a + b) * 1_000, day)
    parts = bonds.accrued_interest(flows, a * 1_000, day) + bonds.accrued_interest(flows, b * 1_000, day)
    assert whole - 1 <= parts <= whole


# ---------- 자산별 거래 규칙 ----------

def test_stock_rules_are_what_the_ledger_already_does():
    for kind in (AssetType.STOCK, AssetType.ETF):
        rule = asset_rules.rule_for(kind, D("2026-12-14"))
        assert (rule.qty_unit, rule.price_base, rule.settle_days) == (1, 1, 2)
        assert rule.amount(12, 80_540) == 12 * 80_540


def test_bond_rule_is_face_per_10000_and_same_day():
    rule = asset_rules.rule_for(AssetType.BOND, D("2026-12-14"))
    assert (rule.qty_unit, rule.price_base, rule.settle_days) == (1_000, 10_000, 0)
    assert rule.amount(FACE, Decimal("10150.0")) == bonds.trade_amount(FACE, "10150.0") == 101_500_000
    assert rule.amount(1_000, Decimal("9962.5")) == 996                        # 996.25 → 원 미만 절사
    rule.check_qty(1_000)
    for bad in (0, 500, 1_500, -1_000):
        with pytest.raises(asset_rules.AssetRuleError):
            rule.check_qty(bad)


def test_rule_is_chosen_by_trade_date():
    later = asset_rules.AssetRule(AssetType.STOCK, D("2027-07-01"), 1, 1, 1, "주식 수")
    rules = asset_rules.RULES + (later,)
    assert asset_rules.rule_for(AssetType.STOCK, D("2027-06-30"), rules).settle_days == 2
    assert asset_rules.rule_for(AssetType.STOCK, D("2027-07-01"), rules).settle_days == 1
    assert asset_rules.rule_for(AssetType.STOCK, None, rules).settle_days == 1
    with pytest.raises(LookupError):
        asset_rules.rule_for(AssetType.BOND, D("1899-12-31"))


def test_every_asset_type_in_use_has_a_rule():
    from ministp import asset_catalog          # R-162: 사용 전 유형은 처리 규칙을 만들 때 행을 더해요
    # R-164: 단기금융은 종목이 아니라 계약이라 거래 규칙이 없어요
    assert {r.asset_type for r in asset_rules.RULES} == set(asset_catalog.instrument_types())
