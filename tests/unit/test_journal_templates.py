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
    # 장부별 원장만 만드는 전표 유형 (계좌 원장에는 없음): BookEntry(장부, 날짜, "유형", …)
    books = files("ministp").joinpath("allocation.py").read_text(encoding="utf-8")
    made |= set(re.findall(r'BookEntry\([^,]+, [^,]+, "([A-Z_]+)"', books)) - {"OPENING", "EXECUTION", "SETTLEMENT"}
    # 장부별 채권 원장만 만드는 전표 유형 (AC·FVOCI 장부의 상각, R-145): bond_books.py의 (장부, 날짜, "유형", …)
    bond_books = files("ministp").joinpath("bond_books.py").read_text(encoding="utf-8")
    made |= set(re.findall(r'\(book, (?:day|ev\.date), "([A-Z_]+)"', bond_books)) & {"BOND_AMORTIZATION"}
    assert "BOOK_CASH_MOVE" in made and "BOND_AMORTIZATION" in made and made == {t.kind for t in TEMPLATES}


def test_templates_are_numbered_once_and_have_both_sides():
    codes = [t.code for t in TEMPLATES]
    assert len(codes) == len(set(codes))
    for t in TEMPLATES:
        assert {ln.side for ln in t.lines} == {"D", "C"}, t.code
        assert all(ln.account is None or isinstance(ln.account, Account) for ln in t.lines)


def test_every_template_has_its_own_event_name():
    """12/4 사용자: 분개 모형 코드와 이벤트명이 1:1이에요. 같은 이벤트 유형도 이름으로 갈려요."""
    from ministp.journal_templates import EVENT_NAMES
    assert set(EVENT_NAMES) == {t.code for t in TEMPLATES}
    names = [t.name for t in TEMPLATES]
    assert len(names) == len(set(names))
    sells = {t.code: t.name for t in TEMPLATES if t.kind == "EXECUTION"}
    assert sells["JT-2101"] == "매수 체결" and sells["JT-2102"] == "매도 체결 이익" and sells["JT-2103"] == "매도 체결 손실"


def test_a_sell_finds_the_template_of_its_gain_or_loss():
    gain = entry(DAY, "EXECUTION", "E1", Dr(Account.SELL_RECEIVABLE, 990), Dr(Account.COMMISSION, 10),
                 Cr(Account.FVPL_STOCK, 900), Cr(Account.TRADING_GAIN, 100))
    loss = entry(DAY, "EXECUTION", "E2", Dr(Account.SELL_RECEIVABLE, 990), Dr(Account.COMMISSION, 10),
                 Dr(Account.TRADING_LOSS, 100), Cr(Account.FVPL_STOCK, 1100))
    buy = entry(DAY, "EXECUTION", "E3", Dr(Account.FVPL_STOCK, 1000), Dr(Account.COMMISSION, 10),
                Cr(Account.BUY_PAYABLE, 1010))
    assert [template_of(e).code for e in (gain, loss, buy)] == ["JT-2102", "JT-2103", "JT-2101"]
    odd = entry(DAY, "EXECUTION", "E4", Dr(Account.CASH, 10), Cr(Account.FVPL_STOCK, 10))
    assert template_of(odd) is None


def test_a_reversal_fits_only_the_entry_it_turns_around():
    val = entry(DAY, "VALUATION", "d", Dr(Account.FVPL_VALUATION, 50), Cr(Account.VALUATION_GAIN, 50))
    back = entry(DAY, "VALUATION_REVERSAL", "d", Dr(Account.VALUATION_GAIN, 50), Cr(Account.FVPL_VALUATION, 50),
                 reverses=val)
    wrong = entry(DAY, "VALUATION_REVERSAL", "d", Dr(Account.FVPL_VALUATION, 50), Cr(Account.VALUATION_GAIN, 50),
                  reverses=val)
    assert template_of(val).code == "JT-4101" and template_of(back).code == "JT-4001" and template_of(wrong) is None


def test_dividend_entries_find_their_templates():
    accrual = entry(DAY, "DIVIDEND_ACCRUAL", "CA-1", Dr(Account.DIVIDEND_RECEIVABLE, 1000),
                    Cr(Account.DIVIDEND_INCOME, 1000))
    paid_less = entry(DAY, "DIVIDEND", "CA-1", Dr(Account.CASH, 770), Dr(Account.PREPAID_TAX, 140),
                      Dr(Account.DIVIDEND_INCOME, 90), Cr(Account.DIVIDEND_RECEIVABLE, 1000))
    cancel = entry(DAY, "DIVIDEND_CANCEL", "CA-2", Dr(Account.DIVIDEND_INCOME, 1000),
                   Cr(Account.DIVIDEND_RECEIVABLE, 1000))
    assert [template_of(e).code for e in (accrual, paid_less, cancel)] == ["JT-6001", "JT-6002", "JT-6003"]


def test_an_etf_distribution_has_its_own_templates_and_the_asset_type_picks_them():
    """ETF는 배당금수익 4030 대신 분배금수익 4050 (Ledger.income_account). 12/4까지 표에 없어서 ERP 내보내기가 막혔어요."""
    accrual = entry(DAY, "DIVIDEND_ACCRUAL", "CA-3", Dr(Account.DIVIDEND_RECEIVABLE, 500), Cr(Account.DISTRIBUTION_INCOME, 500))
    paid_more = entry(DAY, "DIVIDEND", "CA-3", Dr(Account.CASH, 520), Dr(Account.PREPAID_TAX, 80),
                      Cr(Account.DIVIDEND_RECEIVABLE, 500), Cr(Account.DISTRIBUTION_INCOME, 100))
    cancel = entry(DAY, "DIVIDEND_CANCEL", "CA-4", Dr(Account.DISTRIBUTION_INCOME, 500), Cr(Account.DIVIDEND_RECEIVABLE, 500))
    assert [template_of(e).code for e in (accrual, paid_more, cancel)] == ["JT-6004", "JT-6005", "JT-6006"]
    assert {t.code: t.asset for t in TEMPLATES if t.kind.startswith("DIVIDEND")} == {
        "JT-6001": "STOCK", "JT-6002": "STOCK", "JT-6003": "STOCK", "JT-6004": "ETF", "JT-6005": "ETF", "JT-6006": "ETF"}
    # 차액 없는 입금은 줄만으로는 둘 다 맞아요. 전표의 자산 유형이 하나를 골라요(ERP 매핑, R-109).
    exact = [(c, d) for c, d in ((Account.CASH.code, True), (Account.PREPAID_TAX.code, True),
                                  (Account.DIVIDEND_RECEIVABLE.code, False))]
    assert [t.code for t in fitting("DIVIDEND", exact)] == ["JT-6002", "JT-6005"]
    assert [t.code for t in fitting("DIVIDEND", exact, "ETF")] == ["JT-6005"]
    assert [t.code for t in fitting("DIVIDEND", exact, "STOCK")] == ["JT-6002"]


def test_hold_purpose_comes_from_the_accounts_a_template_uses():
    purposes = {t.code: t.purpose for t in TEMPLATES}
    assert (purposes["JT-2101"], purposes["JT-2201"], purposes["JT-1001"], purposes["JT-6001"]) == ("FVPL", "FVOCI", "", "")


def test_adjustment_entries_find_the_template_of_their_reason():
    from ministp.ledger import ADJUSTMENT_ACCOUNTS
    codes = {t.case: t.code for t in TEMPLATES if t.kind == "ADJUSTMENT"}
    assert len(codes) == len(ADJUSTMENT_ACCOUNTS)
    interest = entry(DAY, "ADJUSTMENT", "ADJ-1", Dr(Account.CASH, 846), Dr(Account.PREPAID_TAX, 154),
                     Cr(Account.INTEREST_INCOME, 1000))
    fee = entry(DAY, "ADJUSTMENT", "ADJ-2", Dr(Account.COMMISSION, 30), Cr(Account.CASH, 30))
    assert template_of(interest).case == "사유 예탁금 이용료" and template_of(fee).case == "사유 수수료 차이"
    back = entry(DAY, "ADJUSTMENT_CANCEL", "ADJ-2", Dr(Account.CASH, 30), Cr(Account.COMMISSION, 30), reverses=fee)
    assert template_of(back).code == "JT-7007"


def test_a_line_is_found_by_its_template_side_and_account():
    # 법인 계정 매핑(R-109)의 키: 한 모형 안에서 (차대, MiniSTP 계정)이 같은 줄은 같은 줄로 봐요. 그런 모형은 원천징수 차이
    # 조정(JT-7005) 하나예요: 원천징수 줄과 조정 줄이 둘 다 차변 선납세금이라 전표에서도 한 줄로 모여요.
    twice = [t.code for t in TEMPLATES if len([(ln.side, ln.account) for ln in t.lines if ln.account])
             != len(line_keys(t))]
    assert twice == ["JT-7005"]
    assert REVERSALS == {"JT-4001", "JT-7007", "JT-4021"}   # JT-4021: 채권 평가 환입


def test_a_sell_with_no_gain_fits_both_sell_templates_and_they_share_their_lines():
    even = [("1020", True), ("5030", True), ("1100", False)]
    assert [t.code for t in fitting("EXECUTION", even)] == ["JT-2102", "JT-2103"]
    assert ("JT-2102", "JT-2103") in CO_FIT
    assert shared_lines("JT-2102", "JT-2103") == [("D", "1020"), ("D", "5030"), ("D", "5040"), ("C", "1100")]
    assert [t.code for t in fitting("EXECUTION", [("1100", True), ("2010", False)])] == ["JT-2101"]


def test_template_codes_follow_the_numbering_rule():
    # 12/12 사용자: 모형 코드는 JT- + 네 자리 = 이벤트 성격 + 보유 목적 + 순번(주식·ETF·자산 무관 01~20, 채권 21~40, 단기금융 41~50)
    from ministp.journal_templates import (CATEGORIES, KIND_CATEGORY, KIND_NAMES, PURPOSE_DIGITS,
                                           category_of, code_prefix, is_user_code, seq_range)
    assert set(KIND_CATEGORY) == set(KIND_NAMES) and set(KIND_CATEGORY.values()) <= set(CATEGORIES)
    for t in TEMPLATES:
        assert re.fullmatch(r"JT-[1-9][0-3]\d\d", t.code), t.code
        assert t.code.startswith(code_prefix(t.kind, t.purpose)), (t.code, t.kind, t.purpose)
        assert int(t.code[5:]) in seq_range(t), t.code
        assert category_of(t.code) == CATEGORIES[KIND_CATEGORY[t.kind]] and not is_user_code(t.code)
    assert [t.code for t in TEMPLATES] == sorted(t.code for t in TEMPLATES)        # 목록은 코드 순서
    # 한 묶음(성격·보유 목적·자산) 안의 순번은 빈 번호 없이 처음부터
    groups: dict[tuple[str, int], list[int]] = {}
    for t in TEMPLATES:
        groups.setdefault((t.code[:5], seq_range(t).start), []).append(int(t.code[5:]))
    for (head, start), seqs in groups.items():
        assert seqs == list(range(start, start + len(seqs))), head
    assert set(PURPOSE_DIGITS) == {t.purpose for t in TEMPLATES} | {""}
    assert is_user_code("JT-2151") and category_of("JT-2151") == "체결"


def test_old_two_digit_codes_map_one_to_one_and_the_migration_says_the_same():
    from ministp.journal_templates import OLD_CODES, TEMPLATES_BY_CODE
    assert sorted(OLD_CODES) == [f"JT-{n:02d}" for n in range(1, 78)]
    # 다시 채번(0046) 뒤에 생긴 모형은 옛 코드가 없어요: 단기금융(R-164), MMF(R-167)
    assert sorted(OLD_CODES.values()) == sorted(set(TEMPLATES_BY_CODE) - {"JT-1041", "JT-5041", "JT-5042", "JT-4141",
                                                                          "JT-5043"})
    assert (OLD_CODES["JT-03"], OLD_CODES["JT-04"], OLD_CODES["JT-48"], OLD_CODES["JT-16"]) == (
        "JT-2101", "JT-2102", "JT-2121", "JT-6001")
    sql = files("ministp.store").joinpath("migrations/0046_journal_masters.sql").read_text(encoding="utf-8")
    assert dict(re.findall(r"\('(JT-\d\d)', '(JT-\d{4})'\)", sql)) == OLD_CODES
