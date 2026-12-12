"""Spec 04 S6b: R-32 v2 (spec v1.63) — 증권사처럼 평균단가를 그대로 두고 잔여 매입금액을 절사."""

import pytest

from conftest import d
from ministp.fees import FeeSchedule
from ministp.journal_templates import template_of
from ministp.ledger import SELL_COST_V2_FROM, Ledger, Side

pytestmark = pytest.mark.gate


def test_s6b_remaining_cost_truncated_like_the_broker(ledger):
    ledger = Ledger(ledger.calendar, ledger.fees, ledger.instruments, sell_cost_v2_from=d("11-01"))
    ledger.deposit(d("11-02"), 1_000_000)
    ledger.execute("B1", d("11-02"), "B", Side.BUY, 3, 10_001)
    ledger.execute("B2", d("11-02"), "B", Side.BUY, 3, 10_000)

    res = ledger.execute("B3", d("11-03"), "B", Side.SELL, 5, 10_100)
    assert res.cost_of_sale == 50_003          # 60,003 − ⌊10,000.5 × 1⌋
    assert res.realized_pnl == 497
    p = ledger.position("B")
    assert (p.qty, p.book_cost) == (1, 10_000)
    assert p.exact_cost * 2 == 20_001          # 평균단가 10,000.5 그대로


def test_s6b_2026_12_01_069500_case(calendar, instruments):
    """12/1 실제 사례: 2주 154,305 중 1주 매도 뒤 증권사 매입금액 77,152, 옛 규칙 77,153."""
    ledger = Ledger(calendar, FeeSchedule.kis_paper(), instruments)
    ledger.deposit(d("11-02"), 1_000_000)
    ledger.execute("B1", d("11-02"), "E", Side.BUY, 1, 77_000)
    ledger.execute("B2", d("11-03"), "E", Side.BUY, 1, 77_305)
    ledger.execute("S1", d("12-01"), "E", Side.SELL, 1, 83_370)   # v1 날짜
    assert ledger.position("E").book_cost == 77_153
    assert ledger.cost_gaps() == {"E": -1}

    with pytest.raises(ValueError):
        ledger.correct_costs(d("12-02"), " ")
    assert ledger.correct_costs(d("12-02"), "R-32 v2 정정") == {"E": -1}
    assert ledger.position("E").book_cost == 77_152
    assert ledger.cost_gaps() == {}
    fix = ledger.journal[-1]
    assert fix.kind == "COST_CORRECTION" and template_of(fix).code == "JT-7102"
    assert ledger.correct_costs(d("12-02"), "다시") == {}       # 두 번 기록하지 않아요

    # 같은 사례가 v2 날짜였다면 정정 없이 처음부터 77,152
    v2 = Ledger(calendar, ledger.fees, instruments)
    v2.deposit(d("11-02"), 1_000_000)
    v2.execute("B1", d("11-02"), "E", Side.BUY, 1, 77_000)
    v2.execute("B2", d("11-03"), "E", Side.BUY, 1, 77_305)
    r = v2.execute("S1", SELL_COST_V2_FROM, "E", Side.SELL, 1, 83_370)
    assert (r.cost_of_sale, v2.position("E").book_cost) == (77_153, 77_152)


def test_cost_correction_replays(calendar, instruments, ledger):
    ledger.deposit(d("11-02"), 1_000_000)
    ledger.execute("B1", d("11-02"), "B", Side.BUY, 3, 10_001)
    ledger.execute("B2", d("11-02"), "B", Side.BUY, 3, 10_000)
    ledger.execute("B3", d("11-03"), "B", Side.SELL, 5, 10_100)
    assert ledger.correct_costs(d("11-04"), "정정") == {"B": -1}
    again = Ledger.replay(ledger.events, calendar, ledger.fees, instruments)
    assert again.position("B") == ledger.position("B")
    assert [(e.kind, e.lines) for e in again.journal] == [(e.kind, e.lines) for e in ledger.journal]
