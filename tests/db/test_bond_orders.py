"""채권 주문에서 마감까지, 모의 증권사와 (R-140~R-142, ERD v2.41): 주문 전 확인, 체결 반영, 이표, 대사."""
from decimal import Decimal

import pytest

from db.test_ops import CAL, FEES, URL, D, conn  # noqa: F401
from ministp import bond_issues, bond_orders
from ministp.bond_orders import BondOrderError
from ministp.bonds import BondIssue
from ministp.broker.base import OrderOutcomeUnknown, OrderRejected
from ministp.broker.sim import SimBroker
from ministp.ledger import Side
from ministp.ops import daily_close, load_books, load_instruments, open_books
from ministp.recon import Status
from ministp.store.integrity import integrity_report

KTB = BondIssue("KR103501GE64", "국고03250-2906(26-4)", D("2026-06-10"), D("2029-06-10"), Decimal("3.25"))
MON, TUE, WED, THU, FRI = (D(f"2026-12-{d:02d}") for d in (7, 8, 9, 10, 11))


def opened(conn, cash=300_000_000):  # noqa: F811
    bond_issues.register(conn, KTB, "손 입력", "tester")
    broker = SimBroker(CAL, FEES, load_instruments(conn), cash, {}, MON)
    broker.bonds = bond_issues.load_all(conn)
    broker.bond_prices[KTB.isin] = "10150"
    open_books(load_books(conn, CAL, FEES), broker, MON)
    return broker


def books(conn):  # noqa: F811
    return load_books(conn, CAL, FEES)


def close(conn, broker, day):  # noqa: F811
    report = daily_close(books(conn), broker, day)
    assert [r for r in report.results if r.status is not Status.MATCH] == [], report.results
    assert report.closed, report.notes
    return report


def test_bond_order_runs_from_the_check_to_a_clean_close(conn):  # noqa: F811
    broker = opened(conn)
    b = books(conn)
    q = bond_orders.quote(b, MON, KTB.isin, Side.BUY, 100_000_000, "10150")
    assert (q.amount, q.commission, q.cash, q.available_cash, q.sellable_face) == (
        101_500_000, 15_220, 101_515_220, 300_000_000, 0)
    assert q.accrued == 1_598_360 and q.tick == Decimal("0.5")   # 180일 ÷ 183일 × 1,625,000 (6/10~12/7)
    cid = bond_orders.place(b, broker, MON, KTB.isin, Side.BUY, 100_000_000, "10150")
    assert cid == "B20261207-0001"
    (o,) = bond_orders.orders(b, MON)
    assert (o.status, o.remaining, o.order_no) == ("ACCEPTED", 100_000_000, "B000000001")
    assert bond_orders.quote(b, MON, KTB.isin, Side.BUY, 1_000, "10150").available_cash == 300_000_000 - 101_515_220
    broker.fill_bond(o.order_no, 60_000_000)
    broker.fill_bond(o.order_no)
    report = close(conn, broker, MON)
    assert len(report.booked) == 2 and report.nav is not None
    keys = {(r.item, r.key): (r.internal, r.broker) for r in report.results}
    assert keys[("BOND_FACE", KTB.isin)] == (100_000_000, 100_000_000)
    assert keys[("BOND_EXEC_FACE", MON.isoformat())] == (100_000_000, 100_000_000)
    b = books(conn)
    (o,) = bond_orders.orders(b, MON)
    assert (o.status, o.filled_face) == ("FILLED", 100_000_000)
    pos = b.ledger.bond_position(KTB.isin)
    assert pos.face == 100_000_000 and b.ledger.cash_balance() == 300_000_000 - 101_515_220
    assert daily_close(books(conn), broker, MON).booked == []                 # 다시 돌려도 같은 체결을 또 적지 않아요
    assert all(c.ok for c in integrity_report(conn, CAL, FEES, load_instruments(conn)))


def test_coupon_day_and_a_sale_keep_the_cash_matched(conn):  # noqa: F811
    broker = opened(conn)
    bond_orders.place(books(conn), broker, MON, KTB.isin, Side.BUY, 100_000_000, "10150")
    broker.fill_bond("B000000001")
    close(conn, broker, MON)
    for day in (TUE, WED):
        broker.set_day(day)
        close(conn, broker, day)
    assert books(conn).ledger.bond_position(KTB.isin).accrued == 1_625_000     # 12/9까지: 이표 금액 전부
    broker.set_day(THU)                                                         # 이자지급일: 증권사가 세후 이자를 넣어요
    report = close(conn, broker, THU)
    assert any("채권 이자" in n and "1,625,000" in n for n in report.notes)
    pos = books(conn).ledger.bond_position(KTB.isin)
    assert pos.coupon_due == 0 and pos.paid_through == THU and pos.accrued == 8_928   # 새 기간 첫날 하루치
    broker.set_day(FRI)
    cid = bond_orders.place(books(conn), broker, FRI, KTB.isin, Side.SELL, 40_000_000, "10010")
    with pytest.raises(BondOrderError) as e:                                   # 미체결 매도 몫은 또 팔지 못해요
        bond_orders.place(books(conn), broker, FRI, KTB.isin, Side.SELL, 70_000_000, "10010")
    assert e.value.reason == "INSUFFICIENT_FACE"
    broker.fill_bond("B000000001", 30_000_000, "10012")
    assert bond_orders.cancel(books(conn), broker, FRI, cid) == 10_000_000
    report = close(conn, broker, FRI)
    b = books(conn)
    (o,) = bond_orders.orders(b, FRI)
    assert (o.status, o.filled_face, o.remaining) == ("CANCELED", 30_000_000, 0)
    assert b.ledger.bond_position(KTB.isin).face == 70_000_000
    assert b.ledger.cash_balance() == broker.cash
    assert all(c.ok for c in integrity_report(conn, CAL, FEES, load_instruments(conn)))


def test_orders_the_check_refuses_leave_only_an_audit_row(conn):  # noqa: F811
    broker = opened(conn, cash=50_000_000)
    b = books(conn)
    for args, reason in (((Side.BUY, 100_000_000, "10150"), "INSUFFICIENT_CASH"),
                         ((Side.SELL, 1_000_000, "10150"), "INSUFFICIENT_FACE"),
                         ((Side.BUY, 1_500, "10150"), "BAD_ORDER"),              # 액면 1,000원 단위
                         ((Side.BUY, 1_000_000, "10150.3"), "BAD_ORDER")):        # 호가단위 0.5원 (잔존 2년 이상 10년 미만)
        with pytest.raises(BondOrderError) as e:
            bond_orders.place(b, broker, MON, KTB.isin, *args)
        assert e.value.reason == reason, (args, str(e.value))
    with pytest.raises(BondOrderError) as e:
        bond_orders.place(b, broker, D("2026-12-12"), KTB.isin, Side.BUY, 1_000_000, "10150")
    assert e.value.reason == "NOT_BUSINESS_DAY"
    assert conn.execute("select count(*) from bond_orders").fetchone()[0] == 0
    assert conn.execute("select count(*) from audit_log where action = 'ORDER' and outcome = 'REFUSED'").fetchone()[0] == 5


def test_a_rejected_and_an_unanswered_bond_order(conn):  # noqa: F811
    broker = opened(conn)
    b = books(conn)
    broker.next_outcomes = ["reject", "lost"]
    with pytest.raises(OrderRejected):
        bond_orders.place(b, broker, MON, KTB.isin, Side.BUY, 10_000_000, "10150")
    with pytest.raises(OrderOutcomeUnknown):
        bond_orders.place(b, broker, MON, KTB.isin, Side.BUY, 10_000_000, "10150")
    first, second = bond_orders.orders(b, MON)
    assert (first.status, first.remaining, second.status, second.remaining) == ("REJECTED", 0, "UNKNOWN", 10_000_000)
    with pytest.raises(BondOrderError) as e:                                   # 결과를 모르는 주문이 있으면 다음 주문을 멈춰요
        bond_orders.place(b, broker, MON, KTB.isin, Side.BUY, 10_000_000, "10150")
    assert e.value.reason == "UNACKED_ORDER"
    with pytest.raises(BondOrderError):
        bond_orders.confirm(b, broker, MON, second.client_id, "B000000009")
    bond_orders.confirm(b, broker, MON, second.client_id, "B000000001")
    broker.fill_bond("B000000001")
    close(conn, broker, MON)
    assert [o.status for o in bond_orders.orders(books(conn), MON)] == ["REJECTED", "FILLED"]


def test_bond_order_screen_shows_each_order_and_what_its_fills_moved(conn):  # noqa: F811
    """STP-1240: 주문의 상태와 체결마다 체결금액·경과이자·수수료·결제금액."""
    from ministp.ui.definitions import load_screens
    from ministp.ui.transactions import TxContext, output_problems, run_tx
    broker = opened(conn)
    cid = bond_orders.place(books(conn), broker, MON, KTB.isin, Side.BUY, 100_000_000, "10150")
    broker.fill_bond("B000000001", 60_000_000)
    broker.fill_bond("B000000001", 30_000_000, "10149.5")
    close(conn, broker, MON)
    ctx = TxContext(conn, CAL, FEES, MON)
    res = run_tx("STP1240R01", ctx, {})
    (o,) = res.datasets["main"].records()
    assert (o["client_id"], o["side"], o["face"], o["amount"], o["filled_face"], o["remaining"], o["state"]) == (
        cid, "BUY", 100_000_000, 101_500_000, 90_000_000, 10_000_000, "일부 체결")
    assert (o["request_key"], o["request_no"], o["status"]) == (cid, None, None)     # 요청 없이 나간 주문
    assert {k: res.meta[k] for k in ("orders", "filled", "open", "waiting")} == {
        "orders": "1건", "filled": "90,000,000원", "open": "10,000,000원", "waiting": "0건"}
    first, second = run_tx("STP1240R02", ctx, {"client_id": cid}).datasets["main"].records()
    assert (first["exec_id"], first["face"], first["amount"], first["accrued"], first["commission"], first["cash"]) == (
        f"{cid}-1", 60_000_000, 60_900_000, 959_016, 9_130, -60_909_130)
    assert (second["face"], str(second["price"]), second["amount"], second["cash"]) == (
        30_000_000, "10149.5", 30_448_500, -(30_448_500 + 4_560))
    assert run_tx("STP1240R01", TxContext(conn, CAL, FEES, TUE), {}).datasets["main"].rows == ()   # 기본은 당일
    assert output_problems({"STP-1240": load_screens()["STP-1240"]}, ctx) == []
