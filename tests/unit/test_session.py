"""TradingSession against a fake broker: fills, cancels, anomalies, recon."""
import pytest

from conftest import d
from ministp.broker import BrokerBalance, BrokerOrder, BrokerPosition, OrderAck, OrderRejected
from ministp.ledger import Side
from ministp.oms import InvalidTransition, OrderStatus, OverfillError
from ministp.recon import Status
from ministp.session import TradingSession, failure_text

DAY = d("11-02")


class FakeBroker:
    def __init__(self, price=50_000, reject=False):
        self.price, self.reject = price, reject
        self.reject_cancel = False
        self.orders: dict[str, BrokerOrder] = {}
        self.placed, self.canceled = [], []
        self.cash_d0 = 10_000_000
        self.cash_projected = 10_000_000
        self.positions = {}

    def get_price(self, symbol):
        return self.price

    def place_order(self, symbol, side, qty, limit_price):
        if self.reject:
            raise OrderRejected("APBK0919 주문가능금액 초과", "APBK0919")
        no = f"{len(self.placed) + 1:010d}"
        self.placed.append((symbol, side, qty, limit_price))
        self.orders[no] = BrokerOrder(no, symbol, side, qty, 0, 0, 0, 0)
        return OrderAck(no, "00950")

    def cancel_order(self, ack):
        if self.reject_cancel:
            raise RuntimeError("APBK0917 정정취소가능수량 없음")
        self.canceled.append(ack.order_no)

    def daily_orders(self, day):
        return list(self.orders.values())

    def get_balance(self):
        return BrokerBalance(self.positions, self.cash_d0, self.cash_projected)

    # test helpers
    def fill(self, no, qty, price, canceled=0):
        o = self.orders[no]
        self.orders[no] = BrokerOrder(no, o.symbol, o.side, o.qty, o.filled_qty + qty,
                                      o.filled_amount + qty * price, canceled, 0)


@pytest.fixture
def session(ledger):
    ledger.deposit(DAY, 10_000_000)
    return TradingSession(ledger, FakeBroker())


def test_market_order_fill_is_booked_once(session):
    cid = session.submit(DAY, "A", Side.BUY, 10)
    assert session.broker.placed == [("A", "BUY", 10, None)]
    assert session.oms.orders[cid].status is OrderStatus.SUBMITTED
    session.broker.fill("0000000001", 10, 50_100)
    assert session.sync(DAY) == ["20261102-0000000001-1"]
    assert session.sync(DAY) == []  # idempotent
    p = session.ledger.position("A")
    assert (p.qty, p.book_cost) == (10, 501_000)
    assert session.oms.orders[cid].status is OrderStatus.FILLED


def test_partial_fills_at_different_prices_are_booked_separately(session):
    session.submit(DAY, "A", Side.BUY, 10, limit_price=50_000)
    session.broker.fill("0000000001", 4, 50_000)
    session.sync(DAY)
    session.broker.fill("0000000001", 6, 49_950)
    assert session.sync(DAY) == ["20261102-0000000001-2"]
    assert session.ledger.position("A").book_cost == 4 * 50_000 + 6 * 49_950


def test_a_mixed_price_increase_without_notices_is_booked_to_the_broker_total(session):
    """12/5 리뷰 결함 4: 조회 사이에 여러 가격으로 체결되면 평균가가 정수가 아니라 영영 반영되지 않았어요
    (ODD_FILL_PRICE). 체결별 가격을 몰라도 증권사 합계(수량·체결금액)는 알므로, 평균 위아래 두 정수 가격의
    체결 둘로 나눠 합계가 정확히 같게 반영하고 AVERAGED_FILL로 표시해요."""
    session.submit(DAY, "A", Side.BUY, 3)
    b = session.broker
    b.fill("0000000001", 2, 50_000)
    b.fill("0000000001", 1, 50_050)                 # +3 for 150,050: 50,016.67 a share
    booked = session.sync(DAY)
    assert booked == ["20261102-0000000001-1", "20261102-0000000001-2"]
    fills = [session.ledger.execution_result(e) for e in booked]
    assert [f.gross for f in fills] == [1 * 50_016, 2 * 50_017] and sum(f.gross for f in fills) == 150_050
    pos = session.ledger.position("A")
    assert (pos.qty, pos.book_cost) == (3, 150_050)                  # 증권사 매입금액과 같아요
    assert [(a.kind, a.detail) for a in session.anomalies] == [
        ("AVERAGED_FILL", "+3 shares for 150050 won booked as 1@50016 + 2@50017")]
    assert session.sync(DAY) == [] and len(session.anomalies) == 1   # 다시 돌려도 그대로
    assert session.oms.orders[session.find("0000000001")].status is OrderStatus.FILLED


def test_a_mixed_price_sell_is_booked_to_the_broker_total_too(session):
    session.ledger.execute("OPEN", DAY, "A", Side.BUY, 5, 40_000)
    session.submit(DAY, "A", Side.SELL, 5, limit_price=50_000)
    b = session.broker
    b.fill("0000000001", 3, 50_000)
    b.fill("0000000001", 2, 50_100)                 # +5 for 250,200: 50,040 a share, a whole price
    assert session.sync(DAY) == ["20261102-0000000001-1"] and session.anomalies == []
    session.submit(DAY, "A", Side.BUY, 4)
    b.fill("0000000002", 1, 50_000)
    b.fill("0000000002", 3, 50_003)                 # +4 for 200,009
    booked = session.sync(DAY)
    assert [session.ledger.execution_result(e).gross for e in booked] == [3 * 50_002, 1 * 50_003]
    assert session.ledger.position("A").book_cost == 200_009


def test_cancel_after_partial_fill(session):
    cid = session.submit(DAY, "A", Side.BUY, 10, limit_price=50_000)
    session.broker.fill("0000000001", 3, 50_000)
    session.sync(DAY)
    session.cancel(cid)
    assert session.broker.canceled == ["0000000001"]
    assert session.oms.orders[cid].status is OrderStatus.CANCEL_PENDING
    session.broker.fill("0000000001", 0, 0, canceled=7)
    session.sync(DAY)
    assert session.oms.orders[cid].status is OrderStatus.CANCELED
    assert session.oms.orders[cid].filled_qty == 3


def test_a_refused_cancel_leaves_the_order_as_it_was(session):
    cid = session.submit(DAY, "A", Side.BUY, 10, limit_price=50_000)
    session.broker.reject_cancel = True
    with pytest.raises(RuntimeError, match="APBK0917"):
        session.cancel(cid)
    assert session.oms.orders[cid].status is OrderStatus.SUBMITTED      # R-45: still live, still reserved
    assert [o.client_id for o in session.open_orders()] == [cid]


def test_a_finished_order_cannot_be_canceled_and_the_broker_is_not_asked(session):
    cid = session.submit(DAY, "A", Side.BUY, 2)
    session.broker.fill("0000000001", 2, 50_000)
    session.sync(DAY)
    with pytest.raises(InvalidTransition, match="FILLED"):
        session.cancel(cid)
    assert session.broker.canceled == []


def test_find_an_order_by_number_client_id_or_broker_number(session):
    a = session.submit(DAY, "A", Side.BUY, 1)
    b = session.submit(DAY, "A", Side.BUY, 1)
    assert session.find("2") == session.find("0002") == session.find(b) == b
    assert session.find("0000000001") == a
    with pytest.raises(KeyError):
        session.find("9")


def test_risk_rejects_before_reaching_broker(session):
    assert session.submit(DAY, "A", Side.SELL, 1) is None
    assert session.broker.placed == []
    assert session.anomalies[-1].detail == "risk: SHORT_SELL"
    assert session.submit(DAY, "A", Side.BUY, 1_000) is None  # 50,000,000 > cash
    assert session.anomalies[-1].detail == "risk: INSUFFICIENT_CASH"


def test_a_refused_order_is_handed_to_whoever_keeps_it(session):
    kept, stored = [], []
    session.on_refused = lambda *a: kept.append(a)
    session.on_submit = lambda *a: stored.append(a)
    assert session.submit(DAY, "A", Side.SELL, 1) is None
    assert kept == [(DAY, "A", Side.SELL, 1, None, "risk: SHORT_SELL")] and stored == []   # R-85
    session.oms.halted = True
    assert session.submit(DAY, "A", Side.BUY, 1, 50_000) is None
    assert kept[-1] == (DAY, "A", Side.BUY, 1, 50_000, "kill switch engaged")
    session.oms.halted = False
    assert session.submit(DAY, "A", Side.BUY, 1) and len(kept) == 2 and len(stored) == 1     # an accepted order is not a refusal


def test_off_tick_limit_price_never_reaches_the_broker(session):
    assert session.submit(DAY, "A", Side.BUY, 1, limit_price=50_050) is None   # 50,000원부터 100원 단위
    assert session.broker.placed == []
    assert session.anomalies[-1].detail == "risk: BAD_TICK"
    assert session.submit(DAY, "E", Side.BUY, 1, limit_price=50_005)          # ETF는 2,000원부터 5원 단위
    assert session.broker.placed == [("E", "BUY", 1, 50_005)]


def test_no_order_goes_out_on_a_closed_day(session):
    saturday = d("11-07")
    assert session.submit(saturday, "A", Side.BUY, 1, limit_price=50_000) is None
    assert session.broker.placed == []
    assert session.anomalies[-1].detail == "risk: NOT_BUSINESS_DAY"
    assert "영업일이 아니에요" in failure_text(session.anomalies[-1].detail)


def test_failure_text_explains_checks_and_leaves_broker_messages_alone():
    assert failure_text("risk: BAD_TICK") == "주문 검증: 호가단위에 맞지 않는 가격이에요 (R-38) [BAD_TICK]"
    assert failure_text("broker: APBK0919 주문가능금액 초과") == "broker: APBK0919 주문가능금액 초과"
    assert failure_text("kill switch engaged") == "kill switch engaged"


def test_open_buy_orders_count_against_buying_power(session):
    assert session.submit(DAY, "A", Side.BUY, 150, limit_price=50_000)   # 7.5M
    assert session.submit(DAY, "A", Side.BUY, 60, limit_price=50_000) is None  # +3M > 10M
    assert session.anomalies[-1].detail == "risk: INSUFFICIENT_CASH"


def test_broker_refusal_marks_order_rejected(ledger):
    ledger.deposit(DAY, 10_000_000)
    s = TradingSession(ledger, FakeBroker(reject=True))
    assert s.submit(DAY, "A", Side.BUY, 1) is None
    assert list(s.oms.orders.values())[0].status is OrderStatus.REJECTED
    assert "APBK0919" in s.anomalies[-1].detail


def test_order_placed_outside_the_system_is_flagged_once(session):
    session.broker.orders["9999999999"] = BrokerOrder("9999999999", "A", "BUY", 1, 1, 50_000, 0, 0)
    session.sync(DAY)
    session.sync(DAY)
    assert [(a.kind, a.ref) for a in session.anomalies] == [("UNKNOWN_ORDER", "9999999999")]
    assert session.ledger.position("A").qty == 0


def test_broker_overfill_engages_kill_switch(session):
    session.submit(DAY, "A", Side.BUY, 5)
    session.broker.fill("0000000001", 6, 50_000)
    with pytest.raises(OverfillError):
        session.sync(DAY)
    assert session.oms.halted
    assert session.submit(DAY, "A", Side.BUY, 1) is None


def test_reconcile_includes_today_exec_qty(session):
    session.submit(DAY, "A", Side.BUY, 10)
    session.broker.fill("0000000001", 10, 50_000)
    session.sync(DAY)
    r = session.ledger.execution_result("20261102-0000000001-1")
    b = session.broker
    b.positions = {"A": BrokerPosition("A", 10, 500_000)}
    b.cash_projected = 10_000_000 - r.net
    results = session.reconcile(DAY)
    assert all(x.status is Status.MATCH for x in results), [x for x in results if x.status is Status.BREAK]
    assert ("EXEC_QTY", 10, 10) in [(x.item, x.internal, x.broker) for x in results]


def test_price_lookup_failure_does_not_crash_or_order(session):
    def boom(symbol):
        raise RuntimeError("EGW00201")
    session.broker.get_price = boom
    assert session.submit(DAY, "A", Side.BUY, 1) is None
    assert session.broker.placed == []
    assert "price:" in session.anomalies[-1].detail


def test_an_order_with_no_answer_keeps_its_cash_is_never_resent_and_is_found_by_a_sync(session):
    """R-103: anything but a clear refusal may have reached the broker."""
    real = session.broker.place_order

    def lost(symbol, side, qty, limit_price):
        real(symbol, side, qty, limit_price)          # placed, but the answer never comes back
        raise TimeoutError("read timed out")
    session.broker.place_order = lost
    cid = session.submit(DAY, "A", Side.BUY, 10, limit_price=50_000)
    assert cid is not None and session.unacked == [cid]
    assert session.oms.orders[cid].status is OrderStatus.NEW
    assert [(o.client_id, o.remaining_qty) for o in session.open_orders()] == [(cid, 10)]   # 현금을 잡아 둬요
    assert session.anomalies[-1].kind == "UNACKED_ORDER" and "read timed out" in session.anomalies[-1].detail
    assert session.executions_of(cid) == []
    with pytest.raises(InvalidTransition, match="접수 결과를 아직 몰라서"):
        session.cancel(cid)
    session.broker.fill("0000000001", 4, 50_000)      # it was live: fills come in before we know its number
    assert session.sync(DAY) == ["20261102-0000000001-1"]
    assert session.unacked == [] and session.oms.orders[cid].status is OrderStatus.PARTIALLY_FILLED
    assert [a.kind for a in session.anomalies][-1] == "UNACKED_FOUND"
    assert session.broker.placed == [("A", "BUY", 10, 50_000)]


def test_a_person_confirms_an_unanswered_order_only_against_the_brokers_list(session):
    def unreachable(*a):
        raise ConnectionResetError("reset by peer")
    session.broker.place_order = unreachable
    cid = session.submit(DAY, "A", Side.BUY, 3)
    session.sync(DAY)
    assert session.unacked == [cid]
    with pytest.raises(InvalidTransition, match="없어요"):
        session.confirm_unacked(DAY, cid, "0000000009")
    session.confirm_unacked(DAY, cid, None)
    assert session.unacked == [] and session.oms.orders[cid].status is OrderStatus.REJECTED
    with pytest.raises(InvalidTransition, match="결과를 기다리는 주문이 아니에요"):
        session.confirm_unacked(DAY, cid, None)


# ----- R-76 (v1.76): fills booked from the notice's own quantity and price -----

def notice(no, qty, price, time="100000", side="BUY", symbol="A"):
    from ministp.broker.kis_ws import FillNotice
    return FillNotice(no, symbol, side, qty, price, time, True, False)


def test_two_fills_between_queries_are_booked_as_two_with_their_own_prices(session):
    session.submit(DAY, "A", Side.BUY, 3)
    b = session.broker
    b.fill("0000000001", 1, 50_000)
    b.fill("0000000001", 2, 50_100)                 # the query now shows +3 for 150,200 (no single price)
    booked = session.sync(DAY, notices=[notice("0000000001", 1, 50_000, "100001"),
                                        notice("0000000001", 2, 50_100, "100002")], gap="hold")
    assert booked == ["20261102-0000000001-1", "20261102-0000000001-2"]
    assert [session.ledger.execution_result(e).gross for e in booked] == [50_000, 100_200]
    assert session.anomalies == []


def test_commission_is_per_fill_like_the_broker(ledger):
    from ministp.accounting import Account
    from ministp.fees import FeeSchedule
    from ministp.ledger import Ledger
    led = Ledger(ledger.calendar, FeeSchedule.kis_paper(), ledger.instruments)
    led.deposit(DAY, 10_000_000)
    s = TradingSession(led, FakeBroker())
    s.submit(DAY, "A", Side.BUY, 2)
    s.broker.fill("0000000001", 1, 39_000)
    s.broker.fill("0000000001", 1, 39_000)
    s.sync(DAY, notices=[notice("0000000001", 1, 39_000, "100001"), notice("0000000001", 1, 39_000, "100002")])
    assert led.account_balance(Account.COMMISSION) == 0     # (merged into one 78,000 won execution: 10 won)


def test_a_notice_ahead_of_the_query_waits_for_it(session):
    session.submit(DAY, "A", Side.BUY, 2)
    assert session.sync(DAY, notices=[notice("0000000001", 2, 50_000)], gap="hold") == []
    session.broker.fill("0000000001", 2, 50_000)
    assert session.sync(DAY, gap="hold") == ["20261102-0000000001-1"]


def test_fills_of_different_orders_are_booked_in_notice_order(session):
    """Moving-average cost depends on order: a sell booked before a later buy uses the old average."""
    session.ledger.execute("OPEN", DAY, "A", Side.BUY, 10, 40_000)
    buy = session.submit(DAY, "A", Side.BUY, 10, limit_price=60_000)
    sell = session.submit(DAY, "A", Side.SELL, 5, limit_price=50_000)
    assert buy and sell
    b = session.broker
    b.fill("0000000002", 5, 50_000)                 # the sell fills first ...
    b.fill("0000000001", 10, 60_000)                # ... then the buy
    session.sync(DAY, notices=[notice("0000000002", 5, 50_000, "100001", side="SELL"),
                               notice("0000000001", 10, 60_000, "100002")], gap="hold")
    sold = session.ledger.execution_result("20261102-0000000002-1")
    assert sold.cost_of_sale == 200_000             # 5 × 40,000: the average before the buy


def test_a_fill_without_a_notice_waits_one_poll_while_the_feed_is_up(session):
    session.submit(DAY, "A", Side.BUY, 1)
    session.broker.fill("0000000001", 1, 50_000)    # its notice got lost
    assert session.sync(DAY, gap="hold") == []
    assert session.sync(DAY, gap="grace") == []     # first sight: a notice may be on its way
    assert session.sync(DAY, gap="grace") == ["20261102-0000000001-1"]


def test_without_the_feed_a_fill_is_booked_at_once(session):
    session.submit(DAY, "A", Side.BUY, 1)
    session.broker.fill("0000000001", 1, 50_000)
    assert session.sync(DAY) == ["20261102-0000000001-1"]       # default gap="now" (daily, order)


def test_a_resent_notice_is_not_booked_twice(session):
    session.submit(DAY, "A", Side.BUY, 2)
    session.broker.fill("0000000001", 1, 50_000)
    n = notice("0000000001", 1, 50_000, "100001")
    assert session.sync(DAY, notices=[n], gap="hold") == ["20261102-0000000001-1"]
    session.broker.fill("0000000001", 1, 50_100)    # a second fill whose notice is still on its way
    assert session.sync(DAY, notices=[n], gap="hold") == []          # the old notice again: ignored
    assert session.sync(DAY, notices=[notice("0000000001", 1, 50_100, "100002")], gap="hold") == [
        "20261102-0000000001-2"]
    assert session.ledger.position("A").book_cost == 100_100


def test_a_notice_that_does_not_fit_the_query_is_flagged_and_the_query_wins(session):
    session.submit(DAY, "A", Side.BUY, 1)
    session.broker.fill("0000000001", 1, 50_000)
    assert session.sync(DAY, notices=[notice("0000000001", 1, 49_000)], gap="now") == ["20261102-0000000001-1"]
    assert [a.kind for a in session.anomalies] == ["NOTICE_MISMATCH"]
    assert session.ledger.position("A").book_cost == 50_000


def test_a_lost_notice_between_two_that_came_is_filled_in_from_the_query(session):
    """통보 셋 가운데 가운데 하나가 유실: 온 둘은 각자 가격으로, 남은 몫은 조회 값으로 (합계는 증권사와 같아요)."""
    session.submit(DAY, "A", Side.BUY, 6)
    b = session.broker
    b.fill("0000000001", 1, 50_000)
    b.fill("0000000001", 3, 50_050)                 # this one's notice never comes
    b.fill("0000000001", 2, 50_100)
    got = session.sync(DAY, notices=[notice("0000000001", 1, 50_000, "100001"),
                                     notice("0000000001", 2, 50_100, "100003")], gap="hold")
    assert [session.ledger.execution_result(e).gross for e in got] == [50_000, 100_200]
    assert session.sync(DAY, gap="grace") == []
    (rest,) = session.sync(DAY, gap="grace")
    assert session.ledger.execution_result(rest).gross == 150_150
    assert session.ledger.position("A").book_cost == 50_000 + 150_150 + 100_200 and session.anomalies == []


def test_a_fill_the_ledger_refuses_is_not_taken_as_an_overfill(session):
    """v1.93: 원장이 체결을 거부하면(여기서는 결제일이 휴장일 확인 기한 밖) 주문 이력에도 남기지 않아요. 예전에는 이력에
    먼저 적어서, 다음 조회가 같은 체결을 초과체결로 보고 킬 스위치를 걸었어요. 달력을 고치면 그 체결이 그대로 반영돼요."""
    from ministp.calendar import BusinessCalendar
    led = session.ledger
    cid = session.submit(DAY, "A", Side.BUY, 3)
    # 주문을 보낸 뒤 달력이 좁아진 경우 (v1.119부터 결제일을 셀 수 없는 날의 주문은 처음부터 보내지 않아요)
    ok, led.calendar = led.calendar, BusinessCalendar({2026}, set(), verified_until=DAY)   # T+2는 기한 밖
    session.broker.fill("0000000001", 3, 50_000)
    events = led.events
    for _ in range(3):                                   # 몇 번을 조회해도
        assert session.sync(DAY) == []
    o = session.oms.orders[cid]
    assert (o.filled_qty, o.status, session.oms.halted) == (0, OrderStatus.SUBMITTED, False)
    assert led.events == events and session.executions_of(cid) == []
    assert [a.kind for a in session.anomalies] == ["BOOK_FAILED"]            # 같은 실패는 한 번만 알려요
    assert "휴장일" in session.anomalies[0].detail
    assert [(r.item, r.internal, r.broker) for r in session.reconcile(DAY) if r.item == "EXEC_QTY"] == [
        ("EXEC_QTY", 0, 3)]                                                  # 대사가 빠진 체결을 드러내요

    led.calendar = ok                                    # 휴장일을 반영한 뒤
    assert session.sync(DAY) == ["20261102-0000000001-1"]
    assert (o.filled_qty, o.status) == (3, OrderStatus.FILLED)
    assert session.sync(DAY) == []


def test_a_refused_fill_keeps_its_notice_and_its_own_price(session):
    """원장이 거부한 체결의 통보는 버리지 않고 기다려요: 반영할 수 있게 되면 통보에 담긴 체결별 가격으로 들어가요."""
    from ministp.calendar import BusinessCalendar
    led = session.ledger
    session.submit(DAY, "A", Side.BUY, 3)
    ok, led.calendar = led.calendar, BusinessCalendar({2026}, set(), verified_until=DAY)
    b = session.broker
    b.fill("0000000001", 1, 50_000)
    b.fill("0000000001", 2, 50_100)
    notes = [notice("0000000001", 1, 50_000, "100001"), notice("0000000001", 2, 50_100, "100002")]
    assert session.sync(DAY, notices=notes, gap="hold") == []
    assert session.sync(DAY, gap="now") == []            # 통보가 기다리는 동안은 조회 평균으로도 넣지 않아요
    led.calendar = ok
    booked = session.sync(DAY, gap="hold")
    assert [led.execution_result(e).gross for e in booked] == [50_000, 100_200]
    assert [a.kind for a in session.anomalies] == ["BOOK_FAILED"]


def test_an_order_whose_settlement_date_is_unknown_is_not_sent(session):
    """12/12 코어 재점검 E (v1.119): 결제일이 휴장일 확인 기한 밖이면 주문을 증권사에 보내지 않아요. 예전에는 보낸 뒤
    체결을 원장에 기록하지 못했어요(체결은 증권사에 있는데 장부에는 없음)."""
    from ministp.calendar import BusinessCalendar
    from ministp.session import failure_text
    led = session.ledger
    led.calendar = BusinessCalendar({2026}, set(), verified_until=DAY)
    assert session.submit(DAY, "A", Side.BUY, 3) is None
    assert session.broker.placed == []                    # 증권사에 아무것도 가지 않았어요
    (a,) = session.anomalies
    assert a.kind == "SUBMIT_FAILED" and a.detail.startswith("calendar: ")
    assert failure_text(a.detail).startswith("휴장일 미확인")


def test_a_real_overfill_still_engages_the_kill_switch_and_books_nothing(session):
    cid = session.submit(DAY, "A", Side.BUY, 2)
    session.broker.fill("0000000001", 3, 50_000)
    with pytest.raises(OverfillError):
        session.sync(DAY)
    assert session.oms.halted and session.ledger.position("A").qty == 0 and session.executions_of(cid) == []
