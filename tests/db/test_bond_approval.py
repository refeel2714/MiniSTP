"""채권 주문 결재 (R-147~R-148, ERD v2.43): 결재 요청, 승인·반려·취소·만료, 승인된 요청의 전송."""
import psycopg
import pytest

from db.test_bond_orders import KTB, MON, TUE, books, close, opened
from db.test_ops import CAL, FEES, URL, D, conn  # noqa: F401
from ministp import approval, audit, bond_approval, bond_orders
from ministp.approval import ApprovalError
from ministp.bond_orders import BondOrderError
from ministp.ledger import Side

GRANTED = D("2026-11-20")
FACE = 100_000_000


def as_(user):
    return audit.acting_as("CLI", user)


@pytest.fixture
def team(conn):  # noqa: F811
    """kim: 권한 관리 + 작성 + 승인(1건 2억 원, 셀프 승인 허용), lee: 작성만, park: 작성 + 승인(셀프 승인 없음)."""
    broker = opened(conn)
    with as_("kim"):
        approval.add_user(conn, "kim", "김", GRANTED)
        approval.grant(conn, "kim", "RIGHTS_ADMIN", GRANTED)
        for u, n in (("lee", "이"), ("park", "박")):
            approval.add_user(conn, u, n, GRANTED)
        for u in ("kim", "lee", "park"):
            approval.grant(conn, u, "ORDER_WRITE", GRANTED)
        approval.grant(conn, "kim", "ORDER_APPROVE", GRANTED, max_order_value=200_000_000, self_approve=True)
        approval.grant(conn, "park", "ORDER_APPROVE", GRANTED)
    return broker


def one(conn, key):  # noqa: F811
    (r,) = bond_approval.requests(conn, keys=[key])
    return r


def test_a_bond_request_goes_from_request_to_approval_to_the_order(conn, team):  # noqa: F811
    with as_("lee"):
        key = bond_approval.submit(books(conn), MON, MON, KTB.isin, Side.BUY, FACE, "10150")
    r = one(conn, key)
    assert (str(key), r.status, r.created_by, r.amount, r.client_id) == ("20261207-1", "PENDING", "lee", 101_500_000, None)
    # 아직 나가지 않은 요청이 그날의 주문가능 예치금을 잡아요
    assert bond_orders.quote(books(conn), MON, KTB.isin, Side.BUY, 1_000, "10150").available_cash == 300_000_000 - 101_515_220
    assert bond_approval.send_approved(books(conn), team, MON) == []      # 승인 전에는 나가지 않아요
    with as_("lee"), pytest.raises(ApprovalError, match="주문 승인 권한이 없어요"):
        bond_approval.approve(books(conn), MON, [key])
    with as_("park"):
        bond_approval.approve(books(conn), MON, [key])
    r = one(conn, key)
    assert (r.status, r.approved_by, r.self_approved) == ("APPROVED", "park", False)
    (sent,) = bond_approval.send_approved(books(conn), team, MON)
    assert (sent.key, sent.client_id, sent.reason, sent.unknown) == (key, "B20261207-0001", None, False)
    assert one(conn, key).status == "SENT" and one(conn, key).client_id == "B20261207-0001"
    assert bond_approval.send_approved(books(conn), team, MON) == []      # 한 번만 나가요
    # 나간 뒤에는 주문이 예치금을 잡아요(요청과 겹쳐 두 번 잡지 않아요)
    assert bond_orders.quote(books(conn), MON, KTB.isin, Side.BUY, 1_000, "10150").available_cash == 300_000_000 - 101_515_220
    with as_("lee"), pytest.raises(ApprovalError, match="취소할 수 없는 상태"):
        bond_approval.cancel(conn, "A0001", [key], today=MON)
    (o,) = bond_orders.orders(books(conn), MON)
    team.fill_bond(o.order_no)
    close(conn, team, MON)
    assert books(conn).ledger.bond_position(KTB.isin).face == FACE
    acts = [a for (a,) in conn.execute("select action from audit_log where action like 'ORDER%%' order by id")]
    assert acts == ["ORDER_REQUEST", "ORDER_APPROVE", "ORDER"]


def test_self_approval_limit_reject_cancel_and_expiry(conn, team):  # noqa: F811
    with as_("park"):                    # 승인 권한이 있어도 셀프 승인 허용이 없으면 본인 요청은 못 해요
        mine = bond_approval.submit(books(conn), MON, MON, KTB.isin, Side.BUY, 10_000_000, "10150")
        with pytest.raises(ApprovalError, match="본인이 쓴 요청"):
            bond_approval.approve(books(conn), MON, [mine])
        with pytest.raises(ApprovalError, match="셀프 승인 허용이 없어"):
            bond_approval.submit(books(conn), MON, MON, KTB.isin, Side.BUY, 10_000_000, "10150", self_approve=True)
    assert [r.request_no for r in bond_approval.requests(conn)] == [1]    # 걸린 셀프 승인 요청은 남지 않아요
    with as_("kim"):
        own = bond_approval.submit(books(conn), MON, MON, KTB.isin, Side.BUY, 10_000_000, "10150", self_approve=True)
        assert (one(conn, own).status, one(conn, own).self_approved) == ("APPROVED", True)
        big = bond_approval.submit(books(conn), MON, MON, KTB.isin, Side.BUY, 2 * FACE, "10150")
        with pytest.raises(ApprovalError, match="1건 승인 한도 200,000,000원을 넘어요"):
            bond_approval.approve(books(conn), MON, [big])
        with pytest.raises(ApprovalError, match="반려 사유"):
            bond_approval.reject(conn, "A0001", MON, [big], " ")
        bond_approval.reject(conn, "A0001", MON, [big], "액면이 너무 커요")
    assert (one(conn, big).status, one(conn, big).last_reason) == ("REJECTED", "액면이 너무 커요")
    with as_("lee"), pytest.raises(ApprovalError, match="작성자만"):
        bond_approval.cancel(conn, "A0001", [mine], today=MON)
    with as_("park"):
        bond_approval.cancel(conn, "A0001", [mine], "다시 쓸게요", today=MON)
    assert one(conn, mine).status == "CANCELED"
    with pytest.raises(psycopg.errors.CheckViolation):     # 순서는 DB가 지켜요
        with conn.transaction():
            conn.execute("insert into bond_order_approvals (trade_date, request_no, action, actor) values (%s, %s, 'APPROVE', 'kim')",
                         (mine.trade_date, mine.request_no))
    # 다음 날에는 전날 요청이 만료돼요
    assert bond_approval.expire(conn, "A0001", TUE) == [str(own)]
    assert one(conn, own).status == "EXPIRED"
    assert bond_approval.send_approved(books(conn), team, MON) == []


def test_a_request_that_fails_at_the_check_never_becomes_a_request(conn, team):  # noqa: F811
    with as_("lee"):
        with pytest.raises(BondOrderError, match="예치금이 모자라요"):
            bond_approval.submit(books(conn), MON, MON, KTB.isin, Side.BUY, 400_000_000, "10150")
        with pytest.raises(BondOrderError, match="팔 수 있는 액면"):
            bond_approval.submit(books(conn), MON, MON, KTB.isin, Side.SELL, 1_000_000, "10150")
        bond_approval.submit(books(conn), MON, MON, KTB.isin, Side.BUY, 2 * FACE, "10150")
        with pytest.raises(BondOrderError, match="예치금이 모자라요"):     # 앞 요청이 잡은 돈은 다시 못 써요
            bond_approval.submit(books(conn), MON, MON, KTB.isin, Side.BUY, FACE, "10150")
    with as_("nobody"), pytest.raises(ApprovalError, match="주문 작성 권한이 없어요"):
        bond_approval.submit(books(conn), MON, MON, KTB.isin, Side.BUY, 1_000_000, "10150")
    assert conn.execute("select count(*) from bond_order_requests").fetchone()[0] == 1


def test_sending_checks_again_and_stops_at_an_unanswered_order(conn, team):  # noqa: F811
    with as_("kim"):
        first = bond_approval.submit(books(conn), MON, MON, KTB.isin, Side.BUY, 10_000_000, "10150", self_approve=True)
        second = bond_approval.submit(books(conn), MON, MON, KTB.isin, Side.BUY, 10_000_000, "10150", self_approve=True)
        third = bond_approval.submit(books(conn), MON, MON, KTB.isin, Side.BUY, 10_000_000, "10150", self_approve=True)
    team.next_outcomes.append("unreachable")
    sent = bond_approval.send_approved(books(conn), team, MON)
    assert [(s.key, s.unknown) for s in sent] == [(first, True)]
    assert [one(conn, k).status for k in (first, second, third)] == ["SEND_UNKNOWN", "APPROVED", "APPROVED"]
    assert bond_approval.send_approved(books(conn), team, MON) == []      # 찾을 때까지 멈춰요
    cid = one(conn, first).client_id
    bond_orders.confirm(books(conn), team, MON, cid, None)                # 증권사에 없음
    assert (one(conn, first).status, one(conn, first).last_reason) == ("SEND_FAILED", "증권사 주문내역에 없음 (사람이 확인)")
    # 보내기 직전 확인: 그 사이 돈이 나가면 주문 없이 전송 실패로 남고, 다시 보내지 않아요. 앞 번호부터 나가요
    b = books(conn)
    b.ledger.withdraw(MON, 285_000_000)
    sent = bond_approval.send_approved(books(conn), team, MON)
    assert [(s.key, s.client_id is not None) for s in sent] == [(second, True), (third, False)]
    assert "예치금이 모자라요" in sent[1].reason
    r = one(conn, third)
    assert (r.status, r.client_id) == ("SEND_FAILED", None) and "예치금이 모자라요" in r.last_reason
    assert bond_approval.send_approved(books(conn), team, MON) == []
    with pytest.raises(psycopg.errors.CheckViolation):     # 요청과 다른 주문은 그 요청으로 나가지 못해요
        with conn.transaction():
            conn.execute("insert into bond_orders (client_id, trade_date, symbol, side, face, limit_price, account_id,"
                         " request_date, request_no) values ('B20261207-0099', %s, %s, 'BUY', 1000, 10150, 'A0001', %s, %s)",
                         (MON, KTB.isin, third.trade_date, third.request_no))


def test_the_bond_order_screen_requests_approves_and_shows_the_order(conn, team, monkeypatch):  # noqa: F811
    """STP-1240: 결재 요청 → 승인 → 전송이 한 줄에서 이어지고, 권한이 없으면 버튼이 잠겨요."""
    import datetime as dt

    from ministp.calendar import TradingHours
    monkeypatch.setattr(TradingHours, "order_cutoff", property(lambda h: dt.time.max))   # 시계와 상관없이 장 마감 전처럼 (화면은 실제 시각으로 주문일을 정해요)
    from ministp.ui.actions import ActionContext, ActionError, run_action
    from ministp.ui.definitions import load_screens
    from ministp.ui.transactions import TxContext, output_problems, run_tx
    act, ctx = ActionContext(conn, CAL, FEES, MON), TxContext(conn, CAL, FEES, MON)
    order = {"symbol": KTB.isin, "side": "BUY", "face": FACE, "limit_price": "10150"}
    key = "20261207-1"
    with as_("lee"):
        meta = run_tx("STP1240R01", ctx, {}).meta
        assert meta["request_lock"] == "" and "주문 승인 권한이 없어요" in meta["approve_lock"] and meta["send_lock"]
        with pytest.raises(ActionError, match="예치금이 모자라요"):
            run_action("STP1240U01", act, order | {"face": 4 * FACE})
        with pytest.raises(ActionError, match="호가단위"):
            run_action("STP1240U01", act, order | {"limit_price": "10150.3"})
        assert "채권 요청 1" in run_action("STP1240U01", act, order)
        with pytest.raises(ApprovalError, match="주문 승인 권한이 없어요"):
            run_action("STP1240U03", act, {"request_key": key})
    with as_("park"):
        (row,) = run_tx("STP1240R01", ctx, {}).datasets["main"].records()
        assert (row["request_key"], row["request_no"], row["status"], row["state"], row["amount"], row["created_by"],
                row["client_id"]) == (key, 1, "PENDING", "결재 대기", 101_500_000, "lee", None)
        assert "승인했어요" in run_action("STP1240U03", act, {"request_key": key})
    bond_approval.send_approved(books(conn), team, MON)
    team.fill_bond("B000000001", 40_000_000)
    bond_orders.sync(books(conn), team, MON)
    ctx = TxContext(conn, CAL, FEES, MON)          # 화면은 요청마다 원장을 새로 읽어요
    res = run_tx("STP1240R01", ctx, {})
    (row,) = res.datasets["main"].records()
    assert (row["status"], row["state"], row["approved_by"], row["client_id"], row["filled_face"], row["remaining"]) == (
        "SENT", "일부 체결", "park", "B20261207-0001", 40_000_000, 60_000_000)
    assert len(run_tx("STP1240R02", ctx, {"client_id": row["client_id"]}).datasets["main"].rows) == 1
    with as_("kim"):
        assert "셀프 승인까지" in run_action("STP1240U02", act, order | {"face": 10_000_000})
        assert "거뒀어요" in run_action("STP1240U05", act, {"request_key": "20261207-2", "reason": "잘못 넣음"})
        run_action("STP1240U01", act, order | {"face": 10_000_000})
        assert "반려했어요" in run_action("STP1240U04", act, {"request_key": "20261207-3", "reason": "가격 다시"})
    ctx = TxContext(conn, CAL, FEES, MON)
    states = [r["state"] for r in run_tx("STP1240R01", ctx, {}).datasets["main"].records()]
    assert states == ["반려", "취소", "일부 체결"]
    assert output_problems({"STP-1240": load_screens()["STP-1240"]}, ctx) == []


def test_the_approval_screen_has_a_bond_tab_and_the_order_screen_cancels_a_sent_order(conn, team, monkeypatch):  # noqa: F811
    """STP-5100 채권 탭에서 주식과 같은 권한으로 승인·반려하고, STP-1240 '주문 취소'가 나간 주문의 미체결 잔량을 거둬요."""
    import datetime as dt

    from ministp.calendar import TradingHours
    monkeypatch.setattr(TradingHours, "order_cutoff", property(lambda h: dt.time.max))
    from ministp.ui.actions import ActionContext, ActionError, run_action
    from ministp.ui.definitions import load_screens
    from ministp.ui.transactions import TxContext, output_problems, run_tx
    act, ctx = ActionContext(conn, CAL, FEES, MON), TxContext(conn, CAL, FEES, MON)
    order = {"symbol": KTB.isin, "side": "BUY", "face": FACE, "limit_price": "10150"}
    with as_("lee"):
        run_action("STP1240U01", act, order)
        run_action("STP1240U01", act, order | {"face": 10_000_000})
        meta = run_tx("STP5100R06", ctx, {"status": "PENDING"}).meta
        assert "주문 승인 권한이 없어요" in meta["approve_lock"] and meta["orders"] == "2건"
    with as_("park"):
        res = run_tx("STP5100R06", ctx, {"status": "PENDING", "trade_date": MON})
        assert [r["request_key"] for r in res.datasets["main"].records()] == ["20261207-2", "20261207-1"]
        assert res.meta["approve_lock"] == ""
        assert "승인했어요" in run_action("STP5100U04", act, {"request_key": "20261207-1"})
        assert "반려했어요" in run_action("STP5100U05", act, {"request_key": "20261207-2", "reason": "액면 다시"})
        assert run_tx("STP5100R06", ctx, {"status": "PENDING"}).datasets["main"].rows == ()
        (row,) = run_tx("STP5100R06", ctx, {"status": "APPROVED"}).datasets["main"].records()
        assert (row["request_key"], row["approved_by"]) == ("20261207-1", "park")
    bond_approval.send_approved(books(conn), team, MON)
    team.fill_bond("B000000001", 40_000_000)
    with as_("lee"):
        with pytest.raises(ActionError, match="증권사 연결 없이"):
            run_action("STP1240U06", act, {"request_key": "20261207-1"})
        act = ActionContext(conn, CAL, FEES, MON, broker=lambda b, d: team)
        with pytest.raises(ActionError, match="나가지 않은 요청"):
            run_action("STP1240U06", act, {"request_key": "20261207-2"})
        assert "미체결 액면 60,000,000원을 취소했어요" in run_action("STP1240U06", act, {"request_key": "20261207-1"})
        with pytest.raises(ActionError, match="취소할 미체결 잔량이 없어요"):
            run_action("STP1240U06", act, {"request_key": "20261207-1"})
    ctx = TxContext(conn, CAL, FEES, MON)
    rows = {r["request_key"]: r for r in run_tx("STP1240R01", ctx, {}).datasets["main"].records()}
    assert (rows["20261207-1"]["filled_face"], rows["20261207-1"]["remaining"]) == (40_000_000, 0)
    screens = load_screens()
    assert output_problems({"STP-1240": screens["STP-1240"]}, ctx) == []
