"""12/12 코어 재점검 D (v1.119): 수수료를 체결 건별로 절사하는지 주문 단위로 합쳐 절사하는지는 실측 전이에요.
원장은 건별(R-20) 그대로 두고, 예수금 대사 차이가 '주문 단위였다면'의 차이와 꼭 같을 때만 알려요."""
import datetime as dt

from conftest import d
from ministp.fees import FeeSchedule
from ministp.ledger import Ledger, Side
from ministp.ops import order_fee_gap, order_fee_hints
from ministp.recon import Status


class R:
    def __init__(self, item, internal, broker):
        self.item, self.internal, self.broker = item, internal, broker
        self.status = Status.MATCH if internal == broker else Status.BREAK


def _ledger(calendar, instruments):
    led = Ledger(calendar=calendar, fees=FeeSchedule.kis_paper(), instruments=instruments)
    led.deposit(d("11-02"), 10_000_000)
    # 한 주문(0000000001)이 두 번에 나뉘어 체결: 건별 50,000 × 0.015% = 7.5원 → 0원씩, 합치면 15원 → 10원
    led.execute("20261102-0000000001-1", d("11-02"), "A", Side.BUY, 1, 50_000)
    led.execute("20261102-0000000001-2", d("11-02"), "A", Side.BUY, 1, 50_000)
    led.execute("20261102-0000000002-1", d("11-02"), "B", Side.BUY, 1, 50_000)   # 한 번에 체결된 주문은 차이 없음
    return led


def test_the_gap_is_what_an_order_level_cut_would_have_charged_more(calendar, instruments):
    led = _ledger(calendar, instruments)
    trades = [e for e in led.events if getattr(e, "exec_id", None)]
    assert order_fee_gap(led, trades) == (-10, 1)


def test_a_cash_break_equal_to_the_gap_gets_one_line(calendar, instruments):
    led = _ledger(calendar, instruments)
    mine = led.projected_cash()
    (line,) = order_fee_hints(led, d("11-02"), [R("CASH_PROJECTED", mine, mine - 10), R("CASH_D0", 1, 1)])
    assert "+10원" in line and "주문 1건" in line and "FEE_DIFF" in line
    assert order_fee_hints(led, d("11-02"), [R("CASH_PROJECTED", mine, mine - 20)]) == []     # 다른 차이는 말하지 않아요
    assert order_fee_hints(led, d("11-02"), [R("CASH_PROJECTED", mine, mine)]) == []
    assert order_fee_hints(led, d("11-03"), [R("CASH_PROJECTED", mine, mine - 10)]) == []     # 그날 체결이 아니에요
    settle = led.execution_result("20261102-0000000001-1").settle_date
    assert isinstance(settle, dt.date)
    (line,) = order_fee_hints(led, settle, [R("CASH_D0", 5, -5)])
    assert line.startswith("예수금(D+0) 차이 +10원")
