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
