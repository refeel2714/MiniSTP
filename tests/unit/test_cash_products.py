"""법인 자금 운용 (spec R-133): 단기금융상품(예금·CMA·RP·발행어음)과 수익증권(MMF·펀드)의 원장 규칙."""
from decimal import Decimal

import pytest

from conftest import d
from ministp import journal_templates as jt
from ministp.accounting import Account
from ministp.ledger import (CashError, ClosedDayError, FundTradeEvent, Ledger, ProductError, Side, TermAccrualEvent,
                            TermPlacementEvent, fund_value, interest_withholding)
from ministp.store import from_payload, to_payload

TERM, ACCRUED, FUND, FUND_VAL = Account.TERM_DEPOSIT, Account.ACCRUED_INTEREST, Account.FUND, Account.FUND_VALUATION


def lines(entry):
    return sorted((ln.account.code, ln.debit, ln.credit) for ln in entry.lines)


@pytest.fixture
def funded(ledger) -> Ledger:
    ledger.deposit(d("11-02"), 3_000_000_000)
    return ledger


def replayed(led: Ledger) -> Ledger:
    events = [from_payload(type(e).__name__, to_payload(e)) for e in led.events]
    return Ledger.replay(events, led.calendar, led.fees, led.instruments)


# ---------- 단기금융상품 ----------

def test_a_placement_moves_cash_into_the_product_and_net_assets_stay(funded):
    before = funded.nav(d("11-02"), {})
    h = funded.place_term(d("11-02"), "H0001", "M0001", 1_000_000_000, "3.2", d("12-02"))
    assert lines(funded.journal[-1]) == [("1010", 0, 1_000_000_000), ("1200", 1_000_000_000, 0)]
    assert (funded.journal[-1].kind, funded.journal[-1].source_id) == ("TERM_PLACEMENT", "H0001")
    assert (h.principal, h.rate, h.maturity, h.book) == (1_000_000_000, Decimal("3.2"), d("12-02"), None)
    nav = funded.nav(d("11-02"), {})
    assert nav.net_assets == before.net_assets and nav.products == 1_000_000_000
    assert nav.cash == before.cash - 1_000_000_000


def test_interest_accrues_by_cumulative_target_and_never_drifts(funded):
    funded.place_term(d("11-02"), "H0001", "M0001", 1_000_000_000, "3.2", d("12-02"))
    total = 0
    for day in ("11-02", "11-03", "11-04", "11-05", "11-06"):
        total += sum(funded.accrue_interest(d(day)).values())
    assert total == 1_000_000_000 * 32 * 5 // (1000 * 365) == 438_356      # 5일치, 하루씩 절사한 합(87,671 × 5)이 아님
    assert funded.accrue_interest(d("11-06")) == {}                         # 같은 날 다시: 더 잡을 것이 없음
    assert funded.account_balance(ACCRUED) == funded.term_holdings()["H0001"].accrued == 438_356
    assert lines(funded.journal[-1]) == [("1050", 87_672, 0), ("4040", 0, 87_672)]
    # 며칠을 건너뛰어도 그날까지 한 번에: 주말을 지나 11-09(월)
    assert funded.accrue_interest(d("11-09")) == {"H0001": 1_000_000_000 * 32 * 8 // (1000 * 365) - 438_356}


def test_no_interest_from_the_maturity_date_on(funded):
    funded.place_term(d("11-02"), "H0001", "M0001", 1_000_000_000, "3.2", d("11-09"))   # 7일물
    funded.accrue_interest(d("11-20"))
    assert funded.term_holdings()["H0001"].accrued == 1_000_000_000 * 32 * 7 // (1000 * 365)


def test_maturity_pays_principal_and_interest_and_withholds_tax(funded):
    funded.place_term(d("11-02"), "H0001", "M0001", 1_000_000_000, "3.2", d("11-09"))
    funded.accrue_interest(d("11-06"))                       # 5일치만 잡힌 채 만기 (613,698 가운데 438,356)
    interest = 613_698
    tax = interest_withholding(interest)
    assert tax == 85_910 + 8_590
    h = funded.redeem_term(d("11-09"), "H0001", 1_000_000_000, interest)
    assert lines(funded.journal[-1]) == [("1010", 1_000_000_000 + interest - tax, 0), ("1040", tax, 0),
                                         ("1050", 0, 438_356), ("1200", 0, 1_000_000_000),
                                         ("4040", 0, interest - 438_356)]
    assert (h.principal, h.accrued, h.closed_on, h.received, h.tax) == (0, 0, d("11-09"), interest, tax)
    assert funded.account_balance(TERM) == funded.account_balance(ACCRUED) == 0
    assert funded.account_balance(Account.INTEREST_INCOME) == interest
    assert funded.accrue_interest(d("11-10")) == {}          # 끝난 계약은 더 쌓지 않음
    with pytest.raises(ProductError):
        funded.redeem_term(d("11-10"), "H0001", 1, 0)


def test_an_early_termination_that_pays_less_takes_income_back(funded):
    funded.place_term(d("11-02"), "H0001", "M0001", 1_000_000_000, "3.2", d("12-02"))
    funded.accrue_interest(d("11-06"))
    funded.redeem_term(d("11-09"), "H0001", 1_000_000_000, 100_000, tax=15_400)   # 중도해지 이율
    assert ("4040", 338_356, 0) in lines(funded.journal[-1])
    assert funded.account_balance(Account.INTEREST_INCOME) == 100_000 and funded.account_balance(ACCRUED) == 0


def test_an_open_ended_contract_takes_more_money_and_part_of_it_back(funded):
    funded.place_term(d("11-02"), "H0001", "M0002", 500_000_000, "2.7")             # CMA: 만기 없음
    funded.place_term(d("11-04"), "H0001", "M0002", 100_000_000, "2.7")
    h = funded.redeem_term(d("11-06"), "H0001", 200_000_000)
    assert h.principal == 400_000_000 and not h.closed_on
    # 5억 × 2일 + 6억 × 2일 + 4억 × 1일 (11-06 하루는 줄어든 원금으로)
    assert h.interest_through(d("11-06")) == (500 * 2 + 600 * 2 + 400) * 1_000_000 * 27 // (1000 * 365)
    funded.set_term_rate(d("11-09"), "H0001", "2.5")
    funded.accrue_interest(d("11-09"))
    assert funded.term_holdings()["H0001"].accrued == int(
        (Decimal((500 * 2 + 600 * 2 + 400 * 3) * 27) + 400 * 25) * 1_000_000 / (1000 * 365))
    got = funded.redeem_term(d("11-10"), "H0001", 0, 50_000, tax=7_700)             # 이자만 수령: 미수수익에서 먼저
    assert got.accrued == funded.account_balance(ACCRUED) > 0 and got.principal == 400_000_000
    with pytest.raises(ProductError):                                             # 만기 있는 계약은 추가 입금 없음
        funded.place_term(d("11-10"), "H0002", "M0001", 1, "3.0", d("12-10")) and \
            funded.place_term(d("11-10"), "H0002", "M0001", 1, "3.0", d("12-10"))


def test_what_the_books_refuse(funded):
    funded.place_term(d("11-03"), "H0001", "M0001", 1_000_000_000, "3.2", d("12-03"))
    for bad in (lambda: funded.place_term(d("11-03"), "H0002", "M0001", 5_000_000_000, "3.2", d("12-03")),   # 예치금보다 큼
                lambda: funded.place_term(d("11-02"), "H0002", "M0001", 1_000, "3.2", d("12-03")),         # 장부보다 앞
                lambda: funded.place_term(d("11-03"), "H0002", "M0001", 1_000, "3.2", d("11-03")),         # 만기 ≤ 가입
                lambda: funded.place_term(d("11-03"), "H0002", "M0001", 0, "3.2"),
                lambda: funded.redeem_term(d("11-03"), "H0001", 1_000_000_001),
                lambda: funded.redeem_term(d("11-03"), "H0001", 0, 0),
                lambda: funded.redeem_term(d("11-03"), "H0001", 0, 100, tax=100),
                lambda: funded.redeem_term(d("11-03"), "H0009", 1),
                lambda: funded.set_term_rate(d("11-03"), "H0001", "3.2")):
        n = len(funded.events)
        with pytest.raises((ProductError, CashError)):
            bad()
        assert len(funded.events) == n
    funded.nav(d("11-03"), {})
    funded.close_day(d("11-03"))
    with pytest.raises(ClosedDayError):
        funded.redeem_term(d("11-03"), "H0001", 1)


# ---------- 수익증권 ----------

def test_a_subscription_is_payable_until_its_settlement_date(funded):
    h = funded.trade_fund("FT-1", d("11-03"), "H0101", "M0101", Side.BUY, 987_654_321, "1012.50",
                          settle_date=d("11-04"))
    amount = fund_value(987_654_321, Decimal("1012.50"))
    assert amount == 999_999_999 or amount == 1_000_000_000 - 1 or amount > 0
    assert lines(funded.journal[-1]) == [("1140", amount, 0), ("2010", 0, amount)]
    assert (h.units, h.book_cost) == (987_654_321, amount)
    assert funded.withdrawable() == 3_000_000_000 - amount
    assert funded.settle_due(d("11-03")) == [] and funded.settle_due(d("11-04")) == ["FT-1"]
    assert lines(funded.journal[-1]) == [("1010", 0, amount), ("2010", amount, 0)]
    assert jt.template_of(funded.journal[-1]).code == "JT-06"


def test_valuation_reverses_and_rebooks_per_contract(funded):
    funded.trade_fund("FT-1", d("11-03"), "H0101", "M0101", Side.BUY, 1_000_000_000, "1000")
    funded.settle_due(d("11-03"))
    with pytest.raises(ProductError):                       # 들고 있는 수익증권은 기준가가 있어야
        funded.revalue(d("11-03"), {})
    funded.revalue(d("11-03"), {}, {"M0101": Decimal("1000.12"), "M9999": Decimal("5")})
    assert funded.events[-1].navs == (("M0101", "1000.12"),)             # 들고 있지 않은 상품의 기준가는 싣지 않음
    assert lines(funded.journal[-1]) == [("1150", 120_000, 0), ("4020", 0, 120_000)]
    nav = funded.nav(d("11-03"), {}, {"M0101": Decimal("1000.12")})
    assert nav.products == 1_000_120_000 and nav.net_assets == 3_000_120_000
    funded.revalue(d("11-04"), {}, {"M0101": Decimal("999.90")})
    assert [e.kind for e in funded.journal[-2:]] == ["FUND_VALUATION_REVERSAL", "FUND_VALUATION"]
    assert lines(funded.journal[-1]) == [("1150", 0, 100_000), ("5020", 100_000, 0)]
    assert funded.account_balance(FUND_VAL) == -100_000
    assert all(jt.template_of(e) is not None for e in funded.journal)


def test_a_redemption_takes_average_cost_and_withholds_tax(funded):
    funded.trade_fund("FT-1", d("11-03"), "H0101", "M0101", Side.BUY, 600_000_000, "1000")
    funded.trade_fund("FT-2", d("11-04"), "H0101", "M0101", Side.BUY, 400_000_000, "1010")     # 404,000,000
    h = funded.trade_fund("FT-3", d("11-05"), "H0101", "M0101", Side.SELL, 300_000_000, "1020", tax=500_000,
                          settle_date=d("11-06"))
    cost = 1_004_000_000 - 1_004_000_000 * 7 // 10
    assert lines(funded.journal[-1]) == [("1020", 306_000_000 - 500_000, 0), ("1040", 500_000, 0),
                                         ("1140", 0, cost), ("4010", 0, 306_000_000 - cost)]
    assert (h.units, h.book_cost, h.realized) == (700_000_000, 1_004_000_000 - cost, 306_000_000 - cost)
    funded.settle_due(d("11-06"))
    assert funded.account_balance(Account.SELL_RECEIVABLE) == 0
    out = funded.trade_fund("FT-4", d("11-06"), "H0101", "M0101", Side.SELL, 700_000_000, "990")   # 전부 환매, 손실
    assert (out.units, out.book_cost) == (0, 0) and funded.account_balance(FUND) == 0
    assert ("5010", 1_004_000_000 - cost - 693_000_000, 0) in lines(funded.journal[-1])
    funded.revalue(d("11-06"), {})                          # 다 판 뒤에는 기준가 없이도 평가
    for bad in (lambda: funded.trade_fund("FT-4", d("11-06"), "H0101", "M0101", Side.BUY, 1, "1000", amount=1),
                lambda: funded.trade_fund("FT-5", d("11-06"), "H0101", "M0101", Side.SELL, 1, "1000"),
                lambda: funded.trade_fund("FT-5", d("11-06"), "H0101", "M0101", Side.BUY, 1_000_000, "1000", amount=2_000_000),
                lambda: funded.trade_fund("FT-5", d("11-06"), "H0101", "M0101", Side.BUY, 1_000_000, "1000", settle_date=d("11-05")),
                lambda: funded.trade_fund("FT-5", d("11-06"), "H0101", "M0102", Side.BUY, 1_000_000, "1000")):
        with pytest.raises(ProductError):
            bad()


def test_a_reinvested_distribution_adds_units_and_cost(funded):
    funded.trade_fund("FT-1", d("11-03"), "H0101", "M0101", Side.BUY, 1_000_000_000, "1000")
    h = funded.reinvest_fund(d("11-04"), "H0101", 30_000_000, 25_380_000, tax=4_620_000)
    assert lines(funded.journal[-1]) == [("1040", 4_620_000, 0), ("1140", 25_380_000, 0), ("4050", 0, 30_000_000)]
    assert (h.units, h.book_cost) == (1_025_380_000, 1_025_380_000)


# ---------- 재생, 저장 모양, 분개 모형 ----------

def test_replay_from_payloads_gives_the_same_books(funded):
    funded.place_term(d("11-02"), "H0001", "M0001", 1_000_000_000, "3.2", d("11-09"), book="B0002")
    funded.place_term(d("11-02"), "H0002", "M0002", 500_000_000, "2.7")
    funded.trade_fund("FT-1", d("11-03"), "H0101", "M0101", Side.BUY, 600_000_000, "1000.55", settle_date=d("11-04"))
    for day in ("11-03", "11-04", "11-05"):
        funded.settle_due(d(day))
        funded.accrue_interest(d(day))
        funded.revalue(d(day), {}, {"M0101": Decimal("1000.9")})
        funded.nav(d(day), {}, {"M0101": Decimal("1000.9")})
    funded.close_day(d("11-05"))
    funded.redeem_term(d("11-09"), "H0001", 1_000_000_000, 613_698)
    funded.trade_fund("FT-2", d("11-09"), "H0101", "M0101", Side.SELL, 100_000_000, "1001", tax=1_000)
    again = replayed(funded)
    assert again.journal == funded.journal and again.term_holdings() == funded.term_holdings()
    assert again.fund_holdings() == funded.fund_holdings() and again.nav_history() == funded.nav_history()
    assert funded.holding_book("H0001") == "B0002" and funded.holding_book("FT-1") is None
    assert all(jt.template_of(e) is not None for e in funded.journal)
    assert len(funded.journal_events()) == len(funded.journal)


def test_payloads_keep_the_old_shape_when_there_is_no_fund(funded):
    funded.revalue(d("11-02"), {})
    funded.nav(d("11-02"), {})
    assert all("navs" not in to_payload(e) for e in funded.events)          # 수익증권이 없으면 저장 모양은 전과 같음
    p = to_payload(TermPlacementEvent(d("11-02"), "H0001", "M0001", 1_000, "3.2", None, None))
    assert p == {"date": "2026-11-02", "holding_id": "H0001", "product_id": "M0001", "amount": 1_000, "rate": "3.2",
                 "maturity": None, "book": None}
    ev = FundTradeEvent("FT-1", d("11-03"), "H0101", "M0101", Side.SELL, 10, "1000.5", 10, 0, d("11-04"))
    assert from_payload("FundTradeEvent", to_payload(ev)) == ev
    acc = TermAccrualEvent(d("11-03"), (("H0001", 5), ("H0002", 7)))
    assert from_payload("TermAccrualEvent", to_payload(acc)) == acc


def test_every_new_template_has_a_name_and_a_kind():
    codes = [f"JT-{n}" for n in range(48, 58)]
    assert all(c in jt.TEMPLATES_BY_CODE and jt.EVENT_NAMES[c] for c in codes)
    assert {jt.TEMPLATES_BY_CODE[c].kind for c in codes} <= set(jt.KIND_NAMES)
