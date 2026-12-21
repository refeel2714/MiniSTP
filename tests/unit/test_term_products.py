"""단기금융 (R-164): RP·발행어음·CP 계약의 가입·이자 발생·이율 변경·상환과 그 전표.

숫자는 손으로 따라갈 수 있는 예시예요. 원금 × 연 이율 × 날수 ÷ 365 (원 미만 절사, 누적 목표 − 이미 잡은 금액),
할인형은 (만기 액면 − 매입금액) × 지난 날수 ÷ 전체 날수.
"""
import datetime as dt
import json
from decimal import Decimal

import pytest

from ministp.accounting import Account as A
from ministp.calendar import BusinessCalendar
from ministp.fees import FeeSchedule
from ministp.journal_templates import template_of
from ministp.ledger import BehindBooksError, CashError, Ledger, TermError, interest_withholding
from ministp.store.postgres import from_payload, to_payload

D = dt.date
CAL = BusinessCalendar(loaded_years={2026, 2027}, holidays=set())


def ledger(cash=100_000_000) -> Ledger:
    led = Ledger(CAL, FeeSchedule.spec_v1(), {})
    led.deposit(D(2026, 12, 1), cash)
    return led


def test_withholding_is_fourteen_and_one_point_four_percent_each_cut_to_ten_won():
    assert interest_withholding(123_456) == 17_280 + 1_720       # 17,283.84 → 17,280, 1,728.38 → 1,720
    assert interest_withholding(0) == 0


def test_note_accrues_daily_and_matures_with_the_interest_it_promised():
    led = ledger()
    h = led.place_term(D(2026, 12, 1), "T0001", "M0001", 10_000_000, "3.65", D(2026, 12, 31))
    assert led.cash_balance() == 90_000_000 and led.account_balance(A.TERM_DEPOSIT) == 10_000_000
    assert h.interest_through(D(2026, 12, 1)) == 1_000                # 1천만 × 3.65% ÷ 365 = 하루 1,000원
    assert led.accrue_terms(D(2026, 12, 10)) == {"T0001": 10_000}
    assert led.accrue_terms(D(2026, 12, 10)) == {}                    # 더 잡을 게 없으면 기록하지 않아요
    assert led.term_value() == 10_010_000
    led.accrue_terms(D(2027, 1, 5))                                   # 만기일부터는 붙지 않아요: 30일치
    assert led.term_holdings()["T0001"].accrued == 30_000
    tax = interest_withholding(30_000)
    h = led.redeem_term(D(2027, 1, 5), "T0001", 10_000_000, 30_000)
    assert h.closed_on == D(2027, 1, 5) and h.principal == 0 and h.accrued == 0
    assert led.cash_balance() == 100_000_000 + 30_000 - tax
    assert led.account_balance(A.PREPAID_TAX) == tax and led.account_balance(A.INTEREST_INCOME) == 30_000
    assert led.account_balance(A.ACCRUED_INTEREST) == 0 and led.account_balance(A.TERM_DEPOSIT) == 0
    assert all(template_of(e) is not None for e in led.journal), [e.kind for e in led.journal if not template_of(e)]


def test_call_rp_takes_top_ups_rate_changes_and_partial_withdrawals():
    led = ledger()
    led.place_term(D(2026, 12, 1), "T0001", "M0002", 7_300_000, "2.5")      # 하루 500원
    led.place_term(D(2026, 12, 11), "T0001", "M0002", 7_300_000, "2.5")     # 11일부터 하루 1,000원
    with pytest.raises(TermError, match="상품·이율"):
        led.place_term(D(2026, 12, 11), "T0001", "M0002", 1_000, "3")
    led.set_term_rate(D(2026, 12, 21), "T0001", "5")                         # 21일부터 하루 2,000원
    assert led.accrue_terms(D(2026, 12, 25)) == {"T0001": 10 * 500 + 10 * 1_000 + 5 * 2_000}
    h = led.redeem_term(D(2026, 12, 26), "T0001", 7_300_000, 0)            # 반만 출금, 이자는 아직
    assert h.principal == 7_300_000 and h.closed_on is None and h.accrued == 25_000
    led.accrue_terms(D(2026, 12, 26))                                        # 26일은 남은 원금 × 5%: 1,000원
    assert led.term_holdings()["T0001"].accrued == 26_000
    h = led.redeem_term(D(2026, 12, 28), "T0001", 7_300_000, 26_500, 0)    # 실제 받은 이자가 더 많으면 이자수익
    assert h.closed_on and led.account_balance(A.INTEREST_INCOME) == 26_500
    assert all(template_of(e) is not None for e in led.journal)


def test_discount_bill_spreads_the_discount_over_its_days():
    led = ledger()
    led.place_term(D(2026, 12, 1), "T0001", "M0003", 9_900_000, "0", D(2027, 3, 1), 10_000_000)   # 90일, 할인 10만
    assert led.accrue_terms(D(2026, 12, 30)) == {"T0001": 100_000 * 30 // 90}
    led.accrue_terms(D(2027, 3, 1))
    assert led.term_holdings()["T0001"].accrued == 100_000
    with pytest.raises(TermError, match="일부"):
        led.redeem_term(D(2027, 3, 1), "T0001", 1_000_000, 0)
    led.redeem_term(D(2027, 3, 1), "T0001", 9_900_000, 100_000, 0)
    assert led.cash_balance() == 100_100_000
    with pytest.raises(TermError, match="할인 상품"):
        led.place_term(D(2027, 3, 2), "T0002", "M0003", 9_900_000, "2", D(2027, 6, 1), 10_000_000)


def test_refusals_leave_no_trace_and_nav_counts_the_contract():
    led = ledger(1_000_000)
    with pytest.raises(CashError):
        led.place_term(D(2026, 12, 1), "T0001", "M0001", 2_000_000, "3", D(2026, 12, 31))
    with pytest.raises(TermError, match="만기일"):
        led.place_term(D(2026, 12, 1), "T0001", "M0001", 1_000, "3", D(2026, 12, 1))
    n = len(led.events)
    led.place_term(D(2026, 12, 1), "T0001", "M0001", 730_000, "5", D(2026, 12, 31))
    with pytest.raises(TermError, match="만기가 있는"):
        led.place_term(D(2026, 12, 2), "T0001", "M0001", 1_000, "5")
    with pytest.raises(TermError, match="남은 원금"):
        led.redeem_term(D(2026, 12, 2), "T0001", 800_000, 0)
    assert len(led.events) == n + 1
    led.accrue_terms(D(2026, 12, 3))
    row = led.nav(D(2026, 12, 3), {})
    assert row.net_assets == 1_000_000 + 300 and row.market_value == 730_000
    assert led.accrue_terms(D(2026, 12, 2)) == {}                     # 이미 잡혀 있어 기록할 것이 없어요
    with pytest.raises(BehindBooksError):
        led.redeem_term(D(2026, 12, 2), "T0001", 730_000, 0)


def test_events_survive_storage_and_replay():
    led = ledger()
    led.place_term(D(2026, 12, 1), "T0001", "M0001", 10_000_000, "3.65", D(2026, 12, 31))
    led.place_term(D(2026, 12, 1), "T0002", "M0003", 9_900_000, "0", D(2027, 3, 1), 10_000_000)
    led.accrue_terms(D(2026, 12, 5))
    led.redeem_term(D(2026, 12, 6), "T0001", 10_000_000, 4_000, 610)
    stored = [from_payload(type(e).__name__, json.loads(json.dumps(to_payload(e)))) for e in led.events]
    assert stored == list(led.events)
    again = Ledger.replay(stored, CAL, FeeSchedule.spec_v1(), {})
    assert again.term_holdings() == led.term_holdings() and again.journal == led.journal
    assert [m.kind for m in again.term_moves()] == ["PLACE", "PLACE", "ACCRUAL", "ACCRUAL", "REDEEM"]
    assert again.term_holdings()["T0001"].interest_through(D(2026, 12, 5)) == 5_000
    assert Decimal(again.term_holdings()["T0001"].rate) == Decimal("3.65")


# ---------- R-167 MMF: 좌수·기준가 ----------

def test_mmf_is_bought_by_units_valued_by_price_and_redeemed_with_its_gain():
    """1,000만원으로 1,000좌당 1,000원에 1,000만좌. 기준가 1,000.50이면 평가금액 10,005,000원(평가이익 5,000원).
    절반을 1,000.80에 환매하면 세전 5,004,000원: 원가 5,000,000, 평가조정 2,500을 지우고 1,500원이 분배금수익."""
    from ministp.ledger import mmf_value
    led = ledger()
    h = led.place_term(D(2026, 12, 1), "T0001", "M0003", 10_000_000, units=10_000_000)
    assert h.is_fund and h.units == 10_000_000 and led.accrue_terms(D(2026, 12, 5)) == {}   # 이자는 붙지 않아요
    h, amount = led.price_term(D(2026, 12, 2), "T0001", "1000.50")
    assert amount == 5_000 and h.valuation == 5_000 and h.value == 10_005_000
    assert led.account_balance(A.TERM_VALUATION) == 5_000 and led.account_balance(A.VALUATION_GAIN) == 5_000
    assert led.price_term(D(2026, 12, 2), "T0001", "1000.50") == (h, 0)           # 같은 기준가는 기록하지 않아요
    h, amount = led.price_term(D(2026, 12, 3), "T0001", "1000.30")              # 내리면 평가손실
    assert amount == -2_000 and led.account_balance(A.TERM_VALUATION) == 3_000
    assert led.account_balance(A.VALUATION_LOSS) == 2_000
    assert mmf_value(5_000_000, "1000.80") == 5_004_000
    h = led.redeem_term(D(2026, 12, 4), "T0001", 5_000_000, 4_000, 0, units=5_000_000)
    assert (h.units, h.principal, h.valuation, h.closed_on) == (5_000_000, 5_000_000, 1_500, None)
    assert led.account_balance(A.DISTRIBUTION_INCOME) == 4_000 - 1_500
    assert led.cash_balance() == 90_000_000 + 5_004_000
    h = led.redeem_term(D(2026, 12, 5), "T0001", 5_000_000, 1_000, 0, units=5_000_000)   # 남은 전부, 평가조정보다 적게 받음
    assert h.closed_on == D(2026, 12, 5) and led.account_balance(A.TERM_VALUATION) == 0
    assert led.account_balance(A.DISTRIBUTION_INCOME) == 2_500 - 500                      # 모자란 500원은 차변
    assert led.account_balance(A.TERM_DEPOSIT) == 0 and led.term_value() == 0
    assert all(template_of(e) is not None for e in led.journal), [e.kind for e in led.journal if not template_of(e)]
    assert {template_of(e).code for e in led.journal if e.kind.startswith("TERM")} >= {"JT-1041", "JT-4141", "JT-5043"}


def test_mmf_refuses_rates_wrong_costs_and_interest_style_redemptions():
    led = ledger()
    with pytest.raises(TermError, match="좌수"):
        led.place_term(D(2026, 12, 1), "T0001", "M0003", 1_000_000, "3", units=1_000_000)
    led.place_term(D(2026, 12, 1), "T0001", "M0003", 1_000_000, units=999_000)
    with pytest.raises(TermError, match="좌수"):
        led.place_term(D(2026, 12, 2), "T0001", "M0003", 1_000_000)               # MMF 추가 입금은 좌수와 함께
    led.place_term(D(2026, 12, 2), "T0001", "M0003", 1_000_000, units=998_000)    # 추가 매수
    assert led.term_holdings()["T0001"].units == 1_997_000
    with pytest.raises(TermError, match="원가"):
        led.redeem_term(D(2026, 12, 3), "T0001", 1, 0, 0, units=1_000)
    with pytest.raises(TermError, match="좌수"):
        led.redeem_term(D(2026, 12, 3), "T0001", 2_000_000, 0, 0, units=2_000_000)
    led.place_term(D(2026, 12, 2), "T0002", "M0001", 1_000_000, "3")
    with pytest.raises(TermError, match="MMF"):
        led.price_term(D(2026, 12, 3), "T0002", "1000")
    with pytest.raises(TermError, match="MMF"):
        led.redeem_term(D(2026, 12, 3), "T0002", 1_000_000, 0, units=1)


def test_mmf_events_survive_a_round_trip_and_old_payloads_are_unchanged():
    led = ledger()
    led.place_term(D(2026, 12, 1), "T0001", "M0001", 1_000_000, "3")
    led.place_term(D(2026, 12, 1), "T0002", "M0003", 1_000_000, units=1_000_000)
    led.price_term(D(2026, 12, 2), "T0002", "1001")
    led.redeem_term(D(2026, 12, 3), "T0002", 1_000_000, 1_000, 150, units=1_000_000)
    events = led.events[1:]
    assert "units" not in to_payload(events[0])                                   # MMF가 아닌 가입은 예전 모양 그대로
    for ev in events:
        assert from_payload(type(ev).__name__, json.loads(json.dumps(to_payload(ev)))) == ev
    again = Ledger.replay(led.events, CAL, FeeSchedule.spec_v1(), {})
    assert again.term_holdings() == led.term_holdings() and again.journal == led.journal
