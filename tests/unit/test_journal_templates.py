"""분개 모형 표는 원장 코드가 만드는 전표 유형을 모두 덮고, 모형마다 차변과 대변이 있어요."""
import datetime as dt
import re
from importlib.resources import files

from ministp.accounting import Account, Cr, Dr, entry
from ministp.journal_templates import CO_FIT, REVERSALS, TEMPLATES, fitting, line_keys, shared_lines, template_of

DAY = dt.date(2026, 11, 20)


def test_every_journal_kind_the_ledger_makes_has_a_template():
    source = files("ministp").joinpath("ledger.py").read_text(encoding="utf-8")
    # entry(날짜, "EXECUTION" 또는 "LATE_EXECUTION" if late else …), 그리고 입출금은 _apply_cash_in(ev, "DEPOSIT", …)
    kind_args = re.findall(r'(?:entry\([^,]+|_apply_cash_(?:in|out)\(ev), ([^,]+),', source)
    made = {k for arg in kind_args for k in re.findall(r'"([A-Z_]+)"', arg)}
    assert made and made == {t.kind for t in TEMPLATES}


def test_templates_are_numbered_once_and_have_both_sides():
    codes = [t.code for t in TEMPLATES]
    assert len(codes) == len(set(codes))
    for t in TEMPLATES:
        assert {ln.side for ln in t.lines} == {"D", "C"}, t.code
        assert all(ln.account is None or isinstance(ln.account, Account) for ln in t.lines)


def test_a_sell_finds_the_template_of_its_gain_or_loss():
    gain = entry(DAY, "EXECUTION", "E1", Dr(Account.SELL_RECEIVABLE, 990), Dr(Account.COMMISSION, 10),
                 Cr(Account.FVPL_STOCK, 900), Cr(Account.TRADING_GAIN, 100))
    loss = entry(DAY, "EXECUTION", "E2", Dr(Account.SELL_RECEIVABLE, 990), Dr(Account.COMMISSION, 10),
                 Dr(Account.TRADING_LOSS, 100), Cr(Account.FVPL_STOCK, 1100))
    buy = entry(DAY, "EXECUTION", "E3", Dr(Account.FVPL_STOCK, 1000), Dr(Account.COMMISSION, 10),
                Cr(Account.BUY_PAYABLE, 1010))
    assert [template_of(e).code for e in (gain, loss, buy)] == ["JT-04", "JT-05", "JT-03"]
    odd = entry(DAY, "EXECUTION", "E4", Dr(Account.CASH, 10), Cr(Account.FVPL_STOCK, 10))
    assert template_of(odd) is None


def test_a_reversal_fits_only_the_entry_it_turns_around():
    val = entry(DAY, "VALUATION", "d", Dr(Account.FVPL_VALUATION, 50), Cr(Account.VALUATION_GAIN, 50))
    back = entry(DAY, "VALUATION_REVERSAL", "d", Dr(Account.VALUATION_GAIN, 50), Cr(Account.FVPL_VALUATION, 50),
                 reverses=val)
    wrong = entry(DAY, "VALUATION_REVERSAL", "d", Dr(Account.FVPL_VALUATION, 50), Cr(Account.VALUATION_GAIN, 50),
                  reverses=val)
    assert template_of(val).code == "JT-09" and template_of(back).code == "JT-08" and template_of(wrong) is None


def test_dividend_entries_find_their_templates():
    accrual = entry(DAY, "DIVIDEND_ACCRUAL", "CA-1", Dr(Account.DIVIDEND_RECEIVABLE, 1000),
                    Cr(Account.DIVIDEND_INCOME, 1000))
    paid_less = entry(DAY, "DIVIDEND", "CA-1", Dr(Account.CASH, 770), Dr(Account.PREPAID_TAX, 140),
                      Dr(Account.DIVIDEND_INCOME, 90), Cr(Account.DIVIDEND_RECEIVABLE, 1000))
    cancel = entry(DAY, "DIVIDEND_CANCEL", "CA-2", Dr(Account.DIVIDEND_INCOME, 1000),
                   Cr(Account.DIVIDEND_RECEIVABLE, 1000))
    assert [template_of(e).code for e in (accrual, paid_less, cancel)] == ["JT-16", "JT-17", "JT-18"]


def test_adjustment_entries_find_the_template_of_their_reason():
    from ministp.ledger import ADJUSTMENT_ACCOUNTS
    codes = {t.case: t.code for t in TEMPLATES if t.kind == "ADJUSTMENT"}
    assert len(codes) == len(ADJUSTMENT_ACCOUNTS)
    interest = entry(DAY, "ADJUSTMENT", "ADJ-1", Dr(Account.CASH, 846), Dr(Account.PREPAID_TAX, 154),
                     Cr(Account.INTEREST_INCOME, 1000))
    fee = entry(DAY, "ADJUSTMENT", "ADJ-2", Dr(Account.COMMISSION, 30), Cr(Account.CASH, 30))
    assert template_of(interest).case == "사유 예탁금 이용료" and template_of(fee).case == "사유 수수료 차이"
    back = entry(DAY, "ADJUSTMENT_CANCEL", "ADJ-2", Dr(Account.CASH, 30), Cr(Account.COMMISSION, 30), reverses=fee)
    assert template_of(back).code == "JT-28"


def test_a_line_is_found_by_its_template_side_and_account():
    # 법인 계정 매핑(R-109)의 키: 한 모형 안에서 (차대, MiniSTP 계정)이 같은 줄은 같은 줄로 봐요. 그런 모형은 원천징수 차이
    # 조정(JT-26) 하나예요: 원천징수 줄과 조정 줄이 둘 다 차변 선납세금이라 전표에서도 한 줄로 모여요.
    twice = [t.code for t in TEMPLATES if len([(ln.side, ln.account) for ln in t.lines if ln.account])
             != len(line_keys(t))]
    assert twice == ["JT-26"]
    assert REVERSALS == {"JT-08", "JT-28"}


def test_a_sell_with_no_gain_fits_both_sell_templates_and_they_share_their_lines():
    even = [("1020", True), ("5030", True), ("1100", False)]
    assert [t.code for t in fitting("EXECUTION", even)] == ["JT-04", "JT-05"]
    assert ("JT-04", "JT-05") in CO_FIT
    assert shared_lines("JT-04", "JT-05") == [("D", "1020"), ("D", "5030"), ("D", "5040"), ("C", "1100")]
    assert [t.code for t in fitting("EXECUTION", [("1100", True), ("2010", False)])] == ["JT-03"]
