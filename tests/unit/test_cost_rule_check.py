"""원장 내부 대사의 '매도원가 규칙(R-32 v2)' 점검: `cost-fix` 대상이 남았는지 장부만 보고 말해요.

12/1 069500 매도 뒤 장부금액 1원 차이(내부 77,153 / 증권사 77,152)는 증권사 대사가 처음 찾았어요.
이 점검은 증권사에 묻지 않고 같은 차이를 원장 안에서 찾아요.
"""
import datetime as dt

from ministp.instruments import AssetType, Instrument, Market
from ministp.fees import FeeSchedule
from ministp.ledger import SELL_COST_V2_FROM, Ledger, Side
from ministp.store.integrity import check_cost_rule

ETF = {"069500": Instrument("069500", "KODEX 200", Market.KOSPI, AssetType.ETF)}


def the_dec_1_books(calendar):
    """11/23 1주 77,001, 11/24 1주 77,304 (합계 154,305), 12/1 1주 매도: 옛 규칙(v1) 매도원가 77,152, 잔여 77,153."""
    led = Ledger(calendar, FeeSchedule.kis_paper(), ETF)
    led.deposit(dt.date(2026, 11, 20), 1_000_000)
    led.execute("B1", dt.date(2026, 11, 23), "069500", Side.BUY, 1, 77_001)
    led.execute("B2", dt.date(2026, 11, 24), "069500", Side.BUY, 1, 77_304)
    led.execute("S1", dt.date(2026, 12, 1), "069500", Side.SELL, 1, 83_370)
    return led


def test_books_that_end_before_the_new_rule_are_right_under_the_old_one(calendar):
    led = the_dec_1_books(calendar)
    assert led.position("069500").book_cost == 77_153
    c = check_cost_rule(led)
    assert c.ok and "옛 규칙 그대로" in c.detail and "069500 -1원" in c.detail


def test_once_the_books_reach_the_new_rule_the_gap_is_a_finding_until_cost_fix(calendar):
    led = the_dec_1_books(calendar)
    led.deposit(SELL_COST_V2_FROM, 1)          # anything dated on or after 12/2 puts the books under v2
    c = check_cost_rule(led)
    assert not c.ok and "069500 -1원" in c.detail and "cost-fix" in c.detail
    led.correct_costs(SELL_COST_V2_FROM, "R-32 v2 정정")
    assert led.position("069500").book_cost == 77_152
    assert check_cost_rule(led).ok


def test_the_kept_v2_copy_is_a_whole_replay_under_the_new_rule(calendar):
    """`cost_gaps` reads a copy that skips the events that move no holding and is caught up between asks.
    It has to give what replaying every event under v2 from the start gives, corrections left out."""
    import random

    from ministp.ledger import CostCorrectionEvent
    insts = {s: Instrument(s, s, Market.KOSPI, AssetType.STOCK) for s in "ABCD"} | ETF
    rng = random.Random(11)
    led = Ledger(calendar, FeeSchedule.kis_paper(), insts)
    day = dt.date(2026, 11, 2)
    led.deposit(day, 500_000_000)

    def whole_v2():
        v2 = Ledger(calendar, led.fees, insts, led.settlement_cycle, dt.date.min)
        for ev in led.events:
            if not isinstance(ev, CostCorrectionEvent):
                v2._apply(ev)
        return v2

    n = 0
    for step in range(30):
        while (sd := led.next_settlement_date(day)) is not None:
            led.settle_due(sd)
        if day == SELL_COST_V2_FROM:
            gaps = led.cost_gaps()
            assert gaps and led.correct_costs(day, "정정") == gaps and not led.cost_gaps()
        for _ in range(rng.randint(1, 6)):
            sym = rng.choice(sorted(insts))
            held = led.position(sym).qty
            n += 1
            if held > 3 and rng.random() < 0.6:
                led.execute(f"X{n}", day, sym, Side.SELL, rng.randint(1, held - 1), rng.randint(900, 1100) * 7)
            else:
                led.execute(f"X{n}", day, sym, Side.BUY, rng.randint(1, 40), rng.randint(900, 1100) * 7 + rng.randint(0, 6))
        closes = {s: 7_000 for s in led.positions()}
        led.revalue(day, closes)
        led.nav(day, closes)
        led.close_day(day)
        full = whole_v2()
        assert led.cost_gaps() == {s: full.position(s).book_cost - p.book_cost for s, p in sorted(led.positions().items())
                                   if full.position(s).book_cost != p.book_cost}
        assert all(led._v2_exact(s) == full.position(s).exact_cost for s in insts)
        day = calendar.add_business_days(day, 1)
    assert day > SELL_COST_V2_FROM
    again = Ledger.replay(led.events, calendar, led.fees, insts)      # a replay asks once per correction
    assert again.positions() == led.positions() and again.journal == led.journal
    assert [p.exact_cost for p in again.positions().values()] == [p.exact_cost for p in led.positions().values()]
