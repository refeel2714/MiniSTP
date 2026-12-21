import datetime as dt
from decimal import Decimal

import pytest

from conftest import d
from ministp.accounting import Account, Cr, Dr, UnbalancedEntryError, entry
from ministp.calendar import BusinessCalendar, CalendarNotLoadedError, SettlementCycle
from ministp.fees import FeeSchedule
from ministp.instruments import AssetType, Instrument, Market
from ministp.ledger import Ledger, ShortSellError, Side


def test_settlement_skips_weekend_and_holiday():
    cal = BusinessCalendar({2026}, {dt.date(2026, 12, 31)})
    t2 = SettlementCycle.t_plus(2)
    assert cal.settlement_date(d("11-05"), t2) == d("11-09")  # Thu -> Mon
    assert cal.settlement_date(d("12-28"), t2) == d("12-30")


def test_unloaded_year_is_an_error():
    cal = BusinessCalendar({2026}, set())
    with pytest.raises(CalendarNotLoadedError):
        cal.settlement_date(d("12-30"), SettlementCycle.t_plus(2))  # T+2 crosses into 2027


def test_kosdaq_tax_single_rate():
    inst = Instrument("K", "K", Market.KOSDAQ, AssetType.STOCK)
    c = FeeSchedule.spec_v1().costs(inst, True, 1_234_567)
    assert (c.commission, c.tx_tax, c.rural_tax) == (185, 2_469, 0)


def test_a_tax_rate_change_applies_from_its_date_and_leaves_earlier_sells_as_they_were(ledger, calendar, instruments):
    """R-21 (v1.77, 12/5 리뷰 결함 6): 세율은 적용시작일이 있는 이력이에요. 새 세율 한 줄을 더해도 그 전 매매일의
    매도는 재생할 때 같은 세금이라 저장된 전표와 어긋나지 않아요(기본 세율을 고치면 과거 전표가 달라져 명령이 멈춰요)."""
    from decimal import Decimal
    from ministp.ledger import Ledger, Side
    inst = Instrument("S", "S", Market.KOSPI, AssetType.STOCK)
    base = FeeSchedule.spec_v1()
    cut = d("11-10")
    new = base.with_tax_rules([(cut, {(Market.KOSPI, AssetType.STOCK): (Decimal("0.0003"), Decimal("0.0015"))})])
    before, after = d("11-09"), cut
    assert base.costs(inst, True, 1_000_000, before).taxes == new.costs(inst, True, 1_000_000, before).taxes == 2_000
    assert (new.costs(inst, True, 1_000_000, after).tx_tax, new.costs(inst, True, 1_000_000, after).rural_tax) == (300, 1_500)
    assert new.costs(inst, True, 1_000_000).taxes == 1_800                   # 날짜 없는 추정은 가장 최근 세율
    kosdaq = Instrument("K", "K", Market.KOSDAQ, AssetType.STOCK)             # 표에 없는 조합은 그 전 세율 그대로
    assert new.costs(kosdaq, True, 1_000_000, after).taxes == base.costs(kosdaq, True, 1_000_000, after).taxes
    flat = new.on(after)                                                      # 화면용 납작한 표도 그날 세율
    assert flat.sell_tax_rules == () and flat.costs(inst, True, 1_000_000, before).taxes == 1_800
    with pytest.raises(ValueError, match="one tax table per effective date"):
        base.with_tax_rules([(cut, {}), (cut, {})])

    def replayed(fees):
        led = Ledger(calendar, fees, {"S": inst})
        led.deposit(d("11-02"), 10_000_000)
        led.execute("B1", d("11-02"), "S", Side.BUY, 20, 50_000)
        led.execute("S1", d("11-04"), "S", Side.SELL, 10, 50_000)             # 세율이 바뀌기 전
        led.execute("S2", d("11-10"), "S", Side.SELL, 10, 50_000)             # 바뀐 날
        return led
    old_books, new_books = replayed(base), replayed(new)
    tax = lambda led, x: led.execution_result(x).tx_tax + led.execution_result(x).rural_tax  # noqa: E731
    assert tax(old_books, "S1") == tax(new_books, "S1") == 1_000              # 과거 매도의 전표는 그대로
    assert (tax(old_books, "S2"), tax(new_books, "S2")) == (1_000, 900)


def test_short_sell_rejected(ledger):
    ledger.deposit(d("11-02"), 1_000_000)
    ledger.execute("X1", d("11-02"), "A", Side.BUY, 1, 10_000)
    with pytest.raises(ShortSellError):
        ledger.execute("X2", d("11-02"), "A", Side.SELL, 2, 10_000)


def test_unbalanced_entry_rejected():
    with pytest.raises(UnbalancedEntryError):
        entry(d("11-02"), "BAD", "", Dr(Account.CASH, 10), Cr(Account.CONTRIBUTED_CAPITAL, 9))


def test_account_codes_follow_the_numbering_rule():
    """스펙 D4 채번 규칙: 대분류(1 자산, 2 부채, 3 자본, 4 수익, 5 비용), 중분류, 순번, 세목. 숫자 4자리."""
    codes = [a.code for a in Account]
    assert len(set(codes)) == len(codes) == 35 and all(len(c) == 4 and c.isdigit() for c in codes)
    side = {"1": "D", "2": "C", "3": "C", "4": "C", "5": "D"}     # no contra account yet: the class gives the side
    assert all(side[a.code[0]] == a.normal_side for a in Account)
    assert all(c[3] == "0" for c in codes)                         # no sub-account (세목) is in use
    assert {c[:2] for c in codes} == {"10", "11", "12", "13", "20", "30", "31", "40", "50"}   # 31: FVOCI 장부(R-120), 13: 채무증권(R-135), 12: 단기금융(R-164)
    assert [a.value[1] for a in Account if a.code[2] == "9"] == ["잡이익", "잡손실"]   # 9 is "the rest"


def test_replay_rebuilds_identical_state(ledger, calendar, instruments):
    ledger.deposit(d("11-02"), 5_000_000)
    ledger.execute("R1", d("11-02"), "A", Side.BUY, 10, 50_000)
    ledger.revalue(d("11-02"), {"A": 51_000})
    ledger.nav(d("11-02"), {"A": 51_000})
    ledger.settle_due(d("11-04"))
    ledger.execute("R2", d("11-04"), "A", Side.SELL, 3, 52_000)
    again = Ledger.replay(ledger.events, calendar, FeeSchedule.spec_v1(), instruments)
    assert again.journal == ledger.journal
    assert again.positions() == ledger.positions()
    assert again.projected_cash() == ledger.projected_cash()


def test_later_deposit_issues_units_at_last_nav(ledger):
    ledger.deposit(d("11-02"), 20_000_000)
    ledger.execute("N1", d("11-02"), "A", Side.BUY, 100, 50_000)
    nav = ledger.nav(d("11-02"), {"A": 50_500})
    assert nav.nav_per_1000 == Decimal("1002.46")
    ledger.deposit(d("11-03"), 1_000_000)
    assert ledger.units == 20_000_000 + 997_546  # 1,000,000 / 1002.46 * 1000 = 997,546.04 -> 절사


def test_t_plus_1_cutover_is_chosen_by_trade_date(calendar, instruments):
    """Trades before the cutover keep T+2; trades from the cutover settle T+1."""
    cycle = SettlementCycle.t_plus(2).then(d("11-09"), 1)
    led = Ledger(calendar, FeeSchedule.spec_v1(), instruments, settlement_cycle=cycle)
    led.deposit(d("11-02"), 10_000_000)
    before = led.execute("C1", d("11-06"), "A", Side.BUY, 1, 50_000)  # Fri, T+2
    after = led.execute("C2", d("11-09"), "A", Side.BUY, 1, 50_000)   # Mon, T+1
    assert before.settle_date == after.settle_date == d("11-10")
    assert led.settle_due(d("11-10")) == ["C1", "C2"]


def test_settlement_cycle_validation():
    with pytest.raises(ValueError):
        SettlementCycle(())
    with pytest.raises(LookupError):
        SettlementCycle.t_plus(1, d("11-09")).days_for(d("11-06"))


def test_kis_paper_commission_truncates_below_10_won():
    """2026-11-18 KIS 모의 실측: 069500 1주 80,540원 매수 수수료 10원 (0.015% = 12.08원)."""
    from ministp.fees import FeeSchedule
    from ministp.instruments import AssetType, Instrument, Market
    etf = Instrument("069500", "KODEX 200", Market.KOSPI, AssetType.ETF)
    assert FeeSchedule.spec_v1().costs(etf, False, 80_540).commission == 12
    assert FeeSchedule.kis_paper().costs(etf, False, 80_540).commission == 10
    assert FeeSchedule.kis_paper().costs(etf, False, 1_000_000).commission == 150


def test_small_cash_break_is_fee_diff_candidate():
    import datetime as dt
    from ministp.recon import Cause, ReconItem, reconcile
    [r] = reconcile(dt.date(2026, 11, 18), [ReconItem("CASH_PROJECTED", "", 99_919_448, 99_919_450)])
    assert r.cause is Cause.FEE_DIFF
    [r] = reconcile(dt.date(2026, 11, 18), [ReconItem("CASH_PROJECTED", "", 99_919_400, 99_919_450)])
    assert r.cause is Cause.UNKNOWN


def test_opening_position_funds_capital_and_units(ledger):
    """R-05: holdings that predate the ledger enter at broker book cost."""
    from ministp.accounting import Account
    from ministp.ledger import Ledger, Side
    ledger.deposit(d("11-02"), 1_000_000)
    ledger.open_position(d("11-02"), "E", 1, 80_540)
    assert ledger.position("E").book_cost == 80_540
    assert ledger.account_balance(Account.FVPL_STOCK) == 80_540
    assert ledger.account_balance(Account.CONTRIBUTED_CAPITAL) == 1_080_540
    assert ledger.units == 1_080_540
    assert ledger.nav(d("11-02"), {"E": 80_540}).nav_per_1000 == 1000
    with pytest.raises(ValueError):
        ledger.open_position(d("11-02"), "A", 1, 50_000)  # NAV already struck
    r = ledger.execute("X1", d("11-03"), "E", Side.SELL, 1, 81_000)
    assert r.cost_of_sale == 80_540
    again = Ledger.replay(ledger.events, ledger.calendar, ledger.fees, ledger.instruments)
    assert again.journal == ledger.journal


def test_business_days_between_counts_d_plus_n():
    from ministp.cli import krx_calendar
    cal = krx_calendar()
    fri = dt.date(2026, 12, 24)
    assert cal.business_days_between(fri, dt.date(2026, 12, 28)) == 1   # 12/25 휴장, 주말
    assert cal.business_days_between(fri, fri) == 0
    assert cal.add_business_days(fri, 2) == dt.date(2026, 12, 29)


def test_tick_table_agrees_with_tick_size():
    from ministp.instruments import AssetType
    from ministp.ticks import tick_size, tick_table
    for asset, lo, hi, tick in tick_table():
        a = AssetType(asset)
        assert tick_size(lo, a) == tick
        if hi is not None:
            assert tick_size(hi - 1, a) == tick


def test_dates_after_the_verified_holidays_raise_instead_of_guessing():
    """2027 holidays are registered from the KRX notice, through 12/31. 2028 is not loaded yet,
    so a trade settling in 2028 raises instead of guessing (R-10)."""
    from ministp.cli import KRX_VERIFIED_UNTIL, krx_calendar
    cal = krx_calendar()
    assert KRX_VERIFIED_UNTIL == dt.date(2027, 12, 31)
    assert cal.settlement_date(dt.date(2026, 12, 30), SettlementCycle.t_plus(2)) == dt.date(2027, 1, 5)
    assert cal.is_business_day(KRX_VERIFIED_UNTIL) is False          # 12/31 연말휴장일
    with pytest.raises(CalendarNotLoadedError):
        cal.is_business_day(dt.date(2028, 1, 3))
    with pytest.raises(CalendarNotLoadedError):
        cal.settlement_date(dt.date(2027, 12, 29), SettlementCycle.t_plus(2))   # 결제일이 2028로 넘어감


def test_2027_krx_holidays_follow_the_exchange_notice():
    """한국거래소 휴장일 2027년 16일(정보데이터시스템 증시일정 > 휴장일, 2026-12-21 확인)."""
    from ministp.cli import KRX_HOLIDAYS, krx_calendar
    got = sorted(d for d in KRX_HOLIDAYS if d.year == 2027)
    assert [d.strftime("%m-%d") for d in got] == [
        "01-01", "02-08", "02-09", "03-01", "05-03", "05-05", "05-13", "07-19",
        "08-16", "09-14", "09-15", "09-16", "10-04", "10-11", "12-27", "12-31"]
    assert all(d.weekday() < 5 for d in got)                          # 모두 평일
    cal = krx_calendar()
    t2 = SettlementCycle.t_plus(2)
    assert cal.settlement_date(dt.date(2027, 2, 5), t2) == dt.date(2027, 2, 11)     # 설 연휴
    assert cal.settlement_date(dt.date(2027, 9, 13), t2) == dt.date(2027, 9, 20)    # 추석 연휴
    assert cal.settlement_date(dt.date(2027, 12, 24), t2) == dt.date(2027, 12, 29)  # 성탄절 대체휴일
    business = [dt.date(2027, 1, 1) + dt.timedelta(days=i) for i in range(365)]
    assert sum(cal.is_business_day(d) for d in business) == 245                     # 2027년 거래일 245일


def test_the_last_day_whose_trades_settle_inside_the_verified_holidays():
    """v1.119: 휴장일 확인 기한 안에 결제되는 마지막 매매일. 2027-12-31(금, 휴장) 기한이면 T+2로 12/28(화)까지예요."""
    from ministp.cli import krx_calendar
    cal = krx_calendar()
    assert cal.last_settleable_trade_day(SettlementCycle.t_plus(2)) == dt.date(2027, 12, 28)
    assert cal.last_settleable_trade_day(SettlementCycle.t_plus(1)) == dt.date(2027, 12, 29)
    assert BusinessCalendar({2027}, set()).last_settleable_trade_day(SettlementCycle.t_plus(2)) is None


def test_calendar_without_a_verified_limit_is_unchanged():
    cal = BusinessCalendar({2027}, set())
    assert cal.verified_until is None and cal.is_business_day(dt.date(2027, 2, 1))


def test_a_refused_valuation_leaves_the_books_as_they_were(ledger, calendar, instruments):
    """v1.93: 종가가 하나라도 빠진 평가는 통째로 거부해요. 예전에는 앞 평가의 환입 전표만 메모리 원장에 남고 이벤트는
    기록되지 않아, 프로세스가 사는 동안 메모리 장부가 저장된 이벤트와 달랐어요."""
    from ministp.fees import FeeSchedule
    from ministp.ledger import Ledger
    ledger.deposit(d("11-02"), 10_000_000)
    ledger.execute("X1", d("11-02"), "A", Side.BUY, 10, 10_000)
    ledger.execute("X2", d("11-02"), "B", Side.BUY, 10, 10_000)
    ledger.revalue(d("11-02"), {"A": 11_000, "B": 11_000})
    ledger.nav(d("11-02"), {"A": 11_000, "B": 11_000})
    events, journal = ledger.events, ledger.journal
    with pytest.raises(ValueError, match="no close for B"):
        ledger.revalue(d("11-03"), {"A": 12_000})
    assert (ledger.events, ledger.journal) == (events, journal)
    assert Ledger.replay(events, calendar, FeeSchedule.spec_v1(), instruments).journal == ledger.journal
    ledger.revalue(d("11-03"), {"A": 12_000, "B": 9_000})          # 앞 평가는 그대로 있다가 이번에 환입돼요
    assert [e.kind for e in ledger.journal[len(journal):]] == ["VALUATION_REVERSAL", "VALUATION"]


def test_an_event_applied_in_part_halts_the_ledger(ledger, monkeypatch):
    """규칙은 모두 첫 변경 전에 확인하지만, 혹시 전표를 남긴 채 실패하는 이벤트가 생기면 그 원장은 더 쓰지 못해요."""
    from ministp.ledger import LedgerHaltedError
    ledger.deposit(d("11-02"), 1_000_000)
    apply = ledger._apply

    def broken(ev):
        apply(ev)
        raise RuntimeError("after the entry")
    monkeypatch.setattr(ledger, "_apply", broken)
    with pytest.raises(LedgerHaltedError, match="applied in part"):
        ledger.deposit(d("11-02"), 1)
    monkeypatch.undo()
    with pytest.raises(LedgerHaltedError):
        ledger.deposit(d("11-02"), 1)


def test_dividends_are_not_booked_behind_the_books(ledger):
    """v1.93: 배당 인식·입금·취소도 입출금처럼(R-56) 장부의 마지막 기록보다 앞선 날짜로는 넣지 않아요."""
    from ministp.ledger import BehindBooksError
    ledger.deposit(d("11-02"), 10_000_000)
    ledger.execute("X1", d("11-02"), "A", Side.BUY, 10, 10_000)
    ledger.accrue_dividend(d("11-03"), 1, "A", 10, 5_000)
    ledger.execute("X2", d("11-05"), "A", Side.BUY, 1, 10_000)
    for step in (lambda: ledger.accrue_dividend(d("11-04"), 2, "A", 10, 1_000),
                 lambda: ledger.pay_dividend(d("11-04"), 1),
                 lambda: ledger.cancel_dividend(d("11-04"), 1)):
        with pytest.raises(BehindBooksError):
            step()
    assert ledger.pay_dividend(d("11-05"), 1).status == "PAID"
