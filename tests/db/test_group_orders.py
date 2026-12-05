"""그룹 공동 매수 (R-127, ERD v2.32, 12/5 사용자 결정 '전원 승인 뒤 함께 전송'): 한 바스켓을 그룹 법인 계좌로 주문 전에
나눠 계좌마다 바스켓 요청을 남기고, 묶인 요청이 모두 승인돼야 어느 계좌든 보내요."""
from decimal import Decimal

import psycopg
import pytest

from db.test_approval import DAY, NOW, as_, team  # noqa: F401
from db.test_ops import CAL, FEES, SAMSUNG, SimBroker, books, broker, conn  # noqa: F401
from ministp import accounts, approval, group_orders
from ministp.basket import PriceBasis, Target
from ministp.group_orders import GroupOrderError
from ministp.ledger import Side
from ministp.ops import add_instrument, load_books, open_books, session_for

TARGETS = [Target("069500", Decimal(60), 80_540), Target("005930", Decimal(40), 80_000)]


def _second_company(conn):
    """한빛소재(C0002)의 계좌 A0002: 5천만 원으로 원장을 열어요. 바스켓에 삼성전자도 넣어요."""
    add_instrument(conn, SAMSUNG)
    with as_("kim"):
        accounts.add_company(conn, "C0002", "한빛소재")
        accounts.add_account(conn, "A0002", "C0002", "소재 계좌", credential_ref="KIS_2", opened_on=DAY)
    b2 = SimBroker(cash=50_000_000)
    b2.set_day(DAY)
    open_books(load_books(conn, CAL, FEES, "A0002"), b2, DAY)
    return b2


def _submit(conn, amounts=None):
    with as_("lee"):
        return group_orders.submit(conn, CAL, FEES, DAY, DAY, amounts or {"A0001": 20_000_000, "A0002": 10_000_000},
                                   TARGETS, Side.BUY, PriceBasis.CURRENT, now=NOW)


def test_a_group_basket_leaves_one_basket_request_per_account(team, broker):
    _second_company(team)
    g = _submit(team)
    assert (g.label, g.side, g.total_amount, g.created_by, g.status) == ("G0001", "BUY", 30_000_000, "lee", "WAITING")
    assert [(m.account_id, m.amount, m.status) for m in g.members] == [("A0001", 20_000_000, "PENDING"),
                                                                        ("A0002", 10_000_000, "PENDING")]
    reqs = {r.account_id: r for r in approval.requests(team, trade_date=DAY)}
    assert {a: r.order_type for a, r in reqs.items()} == {"A0001": "BASKET", "A0002": "BASKET"}
    qty = {a: {ln.symbol: (ln.qty, ln.limit_price) for ln in r.lines} for a, r in reqs.items()}
    assert qty == {"A0001": {"069500": (148, 80_540), "005930": (100, 80_000)},     # 1200만 ÷ 80,540, 800만 ÷ 80,000
                   "A0002": {"069500": (74, 80_540), "005930": (50, 80_000)}}       # 같은 주문가, 계좌마다 1주 내림
    assert group_orders.group_of(team, DAY, reqs["A0002"].request_no).label == "G0001"
    row = team.execute("select target, detail from audit_log where action = 'GROUP_ORDER'").fetchone()
    assert row[0] == f"{DAY:%Y%m%d}-G0001" and row[1]["amounts"] == {"A0001": 20_000_000, "A0002": 10_000_000}

    with pytest.raises(GroupOrderError, match="둘 이상"):
        _submit(team, {"A0001": 1_000_000})
    with pytest.raises(GroupOrderError, match="검사에 걸린 계좌가 있어 아무 요청도 만들지 않았어요. A0002"):
        _submit(team, {"A0001": 1_000_000, "A0002": 90_000_000})                 # A0002 주문가능금액 넘음
    assert len(group_orders.groups(team)) == 1 and len(approval.requests(team, trade_date=DAY)) == 2
    assert group_orders.parse_amounts("a0001=20_000_000/A0002=, A0003=5") == {"A0001": 20_000_000, "A0003": 5}
    with pytest.raises(GroupOrderError, match="두 번"):
        group_orders.parse_amounts("A0001=1/A0001=2")


def test_no_account_sends_until_every_company_approves(team, broker):
    b2 = _second_company(team)
    g = _submit(team)
    key = {m.account_id: approval.Key(m.trade_date, m.request_no) for m in g.members}
    with as_("park"):                                                            # kim은 1건 한도 1천만 원
        approval.approve(books(team), DAY, [key["A0001"]], now=NOW)
    assert group_orders.groups(team)[0].status == "WAITING"
    held = group_orders.held_back(team, [key["A0001"]])
    assert held[key["A0001"]] == "그룹 주문 G0001: A0002 승인을 기다려요 (전원 승인 뒤 함께 보내요)"
    assert approval.send_approved(books(team), session_for(books(team), broker, DAY), DAY, now=NOW) == []
    assert not broker.calls                                                       # 아무것도 나가지 않았어요

    a2 = load_books(team, CAL, FEES, "A0002")
    with as_("kim"):
        approval.approve(a2, DAY, [key["A0002"]], now=NOW)
    assert group_orders.groups(team)[0].status == "READY" and group_orders.held_back(team, key.values()) == {}
    sent1 = approval.send_approved(books(team), session_for(books(team), broker, DAY), DAY, now=NOW)
    sent2 = approval.send_approved(a2, session_for(a2, b2, DAY), DAY, now=NOW)
    assert (len(sent1), len(sent2)) == (2, 2)
    assert group_orders.groups(team)[0].status == "SENT"


def test_a_rejection_blocks_the_whole_group(team, broker):
    _second_company(team)
    g = _submit(team)
    key = {m.account_id: approval.Key(m.trade_date, m.request_no) for m in g.members}
    with as_("park"):
        approval.approve(books(team), DAY, [key["A0001"]], now=NOW)
    with as_("kim"):
        approval.reject(team, "A0002", DAY, [key["A0002"]], "이번 달 예산 없음")
    assert group_orders.groups(team)[0].status == "BLOCKED"
    assert "A0002 요청이 반려·취소·만료돼 함께 보내지 않아요" in group_orders.held_back(team, [key["A0001"]])[key["A0001"]]
    assert approval.send_approved(books(team), session_for(books(team), broker, DAY), DAY, now=NOW) == []


def test_the_database_keeps_group_orders(team, broker):
    _second_company(team)
    g = _submit(team)
    single = None
    with as_("kim"):
        (single,), _ = approval.submit(books(team), DAY, DAY, [approval.Line("069500", Side.BUY, 1, 80_540)], now=NOW)
    with pytest.raises(psycopg.errors.CheckViolation, match="must be a basket request"):   # 단건 요청은 묶지 못해요
        with team.transaction():
            team.execute("insert into group_order_requests (trade_date, request_no, group_date, group_no, account_id,"
                         " amount) values (%s, %s, %s, 1, 'A0001', 1)", (single.trade_date, single.request_no, DAY))
    with pytest.raises(psycopg.errors.InsufficientPrivilege):                              # 수정·삭제 금지
        with team.transaction():
            team.execute("update group_orders set total_amount = 1")
    assert g.label == "G0001"


def test_the_group_screen_requests_and_shows_group_orders(team, broker):
    """STP-1320 (R-127): 참여 계좌 창, 계좌별 주문안, 결재 요청, 그룹 주문 목록·계좌별 요청, 그리고 STP-5100의 그룹 열."""
    from ministp.ui.actions import ActionContext, run_action
    from ministp.ui.transactions import TxContext, run_tx
    from ministp.ops import _snapshot
    from ministp.quotes import KIND
    _second_company(team)
    _snapshot(team, DAY, KIND, {"at": NOW.isoformat(), "prices": {"069500": 80_540, "005930": 80_000}, "failed": {}})

    def tx(tx_id, p, account="A0001"):
        r = run_tx(tx_id, TxContext(team, CAL, FEES, DAY, account_id=account), p)
        return r.datasets["main"].records(), r.meta

    accts, _ = tx("STP1320R03", {})
    assert [(a["account_id"], a["company_alias"]) for a in accts][-1] == ("A0002", "한빛소재")
    assert accts[-1]["available_cash"] == 50_000_000
    cond = {"side": "BUY", "basis": "현재가 지정가", "basket": "069500:60,005930:40",
            "accounts": "A0001=20000000/A0002=10000000"}
    plan, meta = tx("STP1320R02", cond)
    assert [(r["account_id"], r["symbol"], r["qty"]) for r in plan] == [
        ("A0001", "069500", 148), ("A0001", "005930", 100), ("A0002", "069500", 74), ("A0002", "005930", 50)]
    assert (meta["ok"], meta["request_lock"], meta["accounts"]) == (True, "", "2개 계좌 · 합계 30,000,000원")
    _, one = tx("STP1320R02", {**cond, "accounts": "A0001=1000000"})
    assert one["request_lock"] == "조건의 참여 계좌에서 계좌를 둘 이상 정해 주세요"
    _, over = tx("STP1320R02", {**cond, "accounts": "A0001=1000000/A0002=90000000"})
    assert over["request_lock"].startswith("검사에 걸린 계좌가 있어요: A0002")

    with as_("lee"):
        msg = run_action("STP1320U01", ActionContext(team, CAL, FEES, DAY), cond)
    assert msg.startswith("그룹 주문 G0001을 만들었어요") and "A0002 요청 2" in msg
    groups, _ = tx("STP1320R04", {"date_from": DAY.isoformat(), "date_to": DAY.isoformat()})
    assert [(g["group_label"], g["status"], g["accounts"], g["approved"], g["total_amount"]) for g in groups] == [
        ("G0001", "WAITING", 2, 0, 30_000_000)]
    members, _ = tx("STP1320R05", {"group_key": groups[0]["group_key"]})
    assert [(m["account_id"], m["company_alias"], m["request_label"], m["status"]) for m in members] == [
        ("A0001", "기본 법인", "R0001", "PENDING"), ("A0002", "한빛소재", "R0002", "PENDING")]
    reqs, _ = tx("STP5100R01", {"status": "PENDING"}, account="A0002")
    assert [(r["group_label"], r["group_progress"]) for r in reqs] == [("G0001", "승인 0/2")]
