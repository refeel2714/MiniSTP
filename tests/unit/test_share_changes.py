"""수량만 바뀌는 권리 (spec R-126): 액면분할·병합, 무상증자·주식배당. The quantity changes, the book cost stays."""
import pytest

from conftest import d
from ministp.accounting import Account
from ministp.ledger import ClosedDayError, Ledger, ShareChangeError, ShareChangeEvent, Side
from ministp.store import from_payload, to_payload
from ministp.store.postgres import position_row


@pytest.fixture
def held(ledger) -> Ledger:
    """10 shares of A bought at 10,000 on 11-02 (Mon), settled on 11-04."""
    ledger.deposit(d("11-02"), 10_000_000)
    ledger.execute("X1", d("11-02"), "A", Side.BUY, 10, 10_000)
    ledger.settle_due(d("11-04"))
    return ledger


def test_a_split_changes_the_quantity_and_nothing_else(held):
    entries, cash = len(held.journal), held.cash_balance()
    before = held.nav(d("11-04"), {"A": 10_000})
    ev = held.change_shares(d("11-05"), 7, "A", "SPLIT", d("11-05"), 10, 40)          # 1주 → 5주
    pos = held.position("A")
    assert (pos.qty, pos.book_cost, pos.avg_price) == (50, 100_000, 2_000)             # 평균단가만 5분의 1
    assert len(held.journal) == entries and held.cash_balance() == cash                # 분개도 돈도 없다
    assert held.account_balance(Account.FVPL_STOCK) == 100_000
    after = held.nav(d("11-05"), {"A": 2_000})                                         # 가격도 5분의 1: 순자산 그대로
    assert (after.net_assets, after.units, after.nav_per_1000) == (before.net_assets, before.units, before.nav_per_1000)
    assert held.share_changes() == {7: ev} and held.events[-2] == ev
    assert position_row(held, ev) == (d("11-05"), "A", "CA-7", 40, 0, None)
    assert from_payload("ShareChangeEvent", to_payload(ev)) == ev
    assert to_payload(ev) == {"date": "2026-11-05", "action_id": 7, "symbol": "A", "kind": "SPLIT",
                              "effective": "2026-11-05", "base_qty": 10, "qty_delta": 40}
    # a sell in the new shares takes a fiftieth of the cost per share
    r = held.execute("X2", d("11-05"), "A", Side.SELL, 20, 2_100)
    assert (r.cost_of_sale, r.realized_pnl, held.position("A").qty, held.position("A").book_cost) == (
        40_000, 2_000, 30, 60_000)


def test_a_replay_rebuilds_the_same_books(held, calendar, instruments):
    held.change_shares(d("11-05"), 7, "A", "SPLIT", d("11-05"), 10, 40)
    held.execute("X2", d("11-05"), "A", Side.SELL, 20, 2_100)
    again = Ledger.replay(held.events, calendar, held.fees, instruments)
    assert again.positions() == held.positions() and again.journal == held.journal
    assert again.share_changes() == held.share_changes()
    assert held.cost_gaps() == again.cost_gaps()                                       # R-32 v2 재계산도 권리를 지나간다


def test_a_reverse_split_cuts_what_is_less_than_a_share(ledger):
    ledger.deposit(d("11-02"), 10_000_000)
    ledger.execute("X1", d("11-02"), "A", Side.BUY, 15, 1_000)
    ledger.change_shares(d("11-05"), 8, "A", "SPLIT", d("11-05"), 15, -14)             # 10주 → 1주: 1.5주에서 1주
    assert (ledger.position("A").qty, ledger.position("A").book_cost) == (1, 15_000)
    with pytest.raises(ShareChangeError, match="cannot change by"):                    # 한 주도 안 남는 병합은 받지 않는다
        ledger.change_shares(d("11-06"), 9, "A", "SPLIT", d("11-06"), 1, -1)


def test_a_split_restates_what_was_held_when_its_day_began(ledger):
    ledger.deposit(d("11-02"), 10_000_000)
    ledger.execute("X1", d("11-02"), "A", Side.BUY, 10, 10_000)                        # settles 11-04
    ledger.execute("X2", d("11-04"), "A", Side.BUY, 4, 10_000)                         # settles 11-06, after the split
    assert ledger.qty_before("A", d("11-05")) == 14 and ledger.qty_before("A", d("11-04")) == 10
    # registered late: a buy of the split day (already in new shares) is in the books first, and is not restated
    ledger.execute("X3", d("11-05"), "A", Side.BUY, 5, 2_000)
    with pytest.raises(ShareChangeError, match="is not the holding"):
        ledger.change_shares(d("11-05"), 7, "A", "SPLIT", d("11-05"), 19, 76)
    ledger.change_shares(d("11-05"), 7, "A", "SPLIT", d("11-05"), 14, 56)
    assert ledger.position("A").qty == 14 * 5 + 5 and ledger.position("A").book_cost == 150_000
    # R-58 결제된 보유: 분할 전 체결은 결제되는 날부터 새 주식 수로 센다
    assert [ledger.settled_qty("A", d(day)) for day in ("11-04", "11-05", "11-06", "11-09")] == [10, 50, 70, 75]
    assert ledger.qty_before("A", d("11-06")) == 75


def test_bonus_shares_come_on_the_listing_day_for_what_had_settled_on_the_record_date(held):
    held.execute("X2", d("11-05"), "A", Side.BUY, 5, 10_000)                           # 기준일(11-05)에는 아직 결제 전
    assert held.settled_qty("A", d("11-05")) == 10
    ev = held.change_shares(d("11-16"), 3, "A", "BONUS", d("11-16"), 10, 2)            # 1주당 0.2주, 상장일 11-16
    pos = held.position("A")
    assert (pos.qty, pos.book_cost) == (17, 150_000) and ev.kind == "BONUS"
    assert [held.settled_qty("A", d(day)) for day in ("11-09", "11-13", "11-16")] == [15, 15, 17]
    assert held.qty_before("A", d("11-16")) == 15 and held.qty_before("A", d("11-17")) == 17
    with pytest.raises(ShareChangeError, match="cannot change by"):
        held.change_shares(d("11-17"), 4, "A", "BONUS", d("11-17"), 10, -2)            # 무상증자는 늘기만 한다


def test_what_the_books_refuse(held):
    held.change_shares(d("11-05"), 7, "A", "SPLIT", d("11-05"), 10, 40)
    for bad, problem in [
            (lambda: held.change_shares(d("11-05"), 7, "A", "SPLIT", d("11-05"), 10, 40), "already booked"),
            (lambda: held.change_shares(d("11-05"), 8, "Z", "SPLIT", d("11-05"), 10, 40), "unknown instrument"),
            (lambda: held.change_shares(d("11-05"), 8, "A", "MERGER", d("11-05"), 10, 40), "unknown share change"),
            (lambda: held.change_shares(d("11-05"), 8, "A", "SPLIT", d("11-05"), 50, 0), "cannot change by"),
            (lambda: held.change_shares(d("11-05"), 8, "A", "SPLIT", d("11-06"), 50, 50), "before the change takes effect")]:
        with pytest.raises(ValueError, match=problem):
            bad()
    # a sell of the split day booked in the old share count: its cost is already wrong, so the split is refused
    held.execute("X2", d("11-06"), "A", Side.SELL, 5, 2_000)
    with pytest.raises(ShareChangeError, match="a sell on or after 2026-11-06 is already booked"):
        held.change_shares(d("11-06"), 9, "A", "SPLIT", d("11-06"), 50, 50)
    held.revalue(d("11-06"), {"A": 2_000})
    held.nav(d("11-06"), {"A": 2_000})
    held.close_day(d("11-06"))
    with pytest.raises(ClosedDayError):                                                 # R-78: a closed day takes nothing
        held.change_shares(d("11-06"), 10, "A", "BONUS", d("11-06"), 45, 9)
    assert isinstance(held.events[-1], ShareChangeEvent) is False and len(held.share_changes()) == 1
