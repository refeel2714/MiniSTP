"""저장 바스켓 (R-159, ERD v2.52): 이름 붙인 종목·배분 비율 묶음을 판으로 쌓고, 바스켓 화면이 처음 구성으로 불러와요."""
from decimal import Decimal

import psycopg
import pytest

from db.test_erp import DAY, _a_day
from db.test_ops import CAL, FEES, books, broker, conn  # noqa: F401
from ministp import approval, audit
from ministp import saved_baskets as sb
from ministp.approval import ApprovalError
from ministp.basket import Target


def T(*pairs):
    return [Target(s, Decimal(w)) for s, w in pairs]


def test_add_edit_remove_keep_every_version(conn, broker):  # noqa: F811
    _a_day(conn, broker)
    with audit.acting_as("CLI", "kim"):
        bid = sb.add(conn, "A0001", DAY, " 코어 ETF ", T(("069500", "100"), ("005930", "0")), "매달 쓰는 것")
        assert bid == "S0001"
        assert sb.lines(conn, bid) == [("069500", Decimal("100.00"))]       # 0인 줄은 담지 않아요
        with pytest.raises(sb.SavedBasketError, match="같은 이름"):
            sb.add(conn, "A0001", DAY, "코어 ETF", T(("069500", "100")))
        with pytest.raises(sb.SavedBasketError, match="합계가 100%"):
            sb.add(conn, "A0001", DAY, "반쪽", T(("069500", "50")))
        with pytest.raises(sb.SavedBasketError, match="0.01% 단위"):
            sb.add(conn, "A0001", DAY, "잘게", T(("069500", "99.995"), ("005930", "0.005")))
        with pytest.raises(sb.SavedBasketError, match="종목 마스터에 없는"):
            sb.add(conn, "A0001", DAY, "없는 종목", T(("999999", "100")))
        assert sb.edit(conn, "A0001", DAY, "s0001", T(("069500", "100")), name="코어") == 2
        b = sb.get(conn, bid)
        assert (b.version, b.name, b.note, b.set_by, b.line_count) == (2, "코어", "매달 쓰는 것", "kim", 1)
        assert sb.remove(conn, "A0001", DAY, bid, "안 씀") == 3
        assert sb.baskets(conn) == [] and [x.in_use for x in sb.baskets(conn, include_retired=True)] == [False]
        with pytest.raises(sb.SavedBasketError, match="삭제된 바스켓"):
            sb.lines(conn, bid)
        assert sb.lines(conn, bid, 1) == [("069500", Decimal("100.00"))]       # 지난 판은 그대로
        assert sb.add(conn, "A0001", DAY, "코어", T(("069500", "100"))) == "S0002"   # 지운 이름은 다시 써요
    acts = conn.execute("select detail ->> 'change' from audit_log where action = 'BASKET_SAVE' order by id").fetchall()
    assert [a for (a,) in acts] == ["추가", "수정", "삭제", "추가"]


def test_the_database_keeps_totals_and_history(conn, broker):  # noqa: F811
    _a_day(conn, broker)
    with pytest.raises(psycopg.errors.CheckViolation):
        with conn.transaction():
            conn.execute("insert into saved_baskets (basket_id, version, name, set_by) values ('S0009', 1, 'x', 'kim')")
            conn.execute("insert into saved_basket_lines values ('S0009', 1, '069500', 60)")
    with conn.transaction():
        conn.execute("insert into saved_baskets (basket_id, version, name, set_by) values ('S0009', 1, 'x', 'kim')")
        conn.execute("insert into saved_basket_lines values ('S0009', 1, '069500', 100)")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("update saved_basket_lines set weight_pct = 50")


def test_only_order_writers_save_once_there_are_users(conn, broker):  # noqa: F811
    _a_day(conn, broker)
    with audit.acting_as("CLI", "kim"):
        approval.add_user(conn, "kim", "김", DAY)
        approval.grant(conn, "kim", "RIGHTS_ADMIN", DAY)
        approval.add_user(conn, "lee", "이", DAY)
        approval.grant(conn, "kim", "ORDER_WRITE", DAY)
        sb.add(conn, "A0001", DAY, "코어", T(("069500", "100")))
    with audit.acting_as("CLI", "lee"), pytest.raises(ApprovalError, match="주문 작성"):
        sb.add(conn, "A0001", DAY, "이씨 것", T(("069500", "100")))
    assert [b.name for b in sb.baskets(conn)] == ["코어"]


def test_the_basket_screen_saves_and_loads_a_basket(conn, broker):  # noqa: F811
    from ministp.ui.actions import ActionContext, ActionError, run_action
    from ministp.ui.definitions import load_screens
    from ministp.ui.transactions import TxContext, TxError, output_problems, run_tx
    _a_day(conn, broker)
    act, ctx = ActionContext(conn, CAL, FEES, DAY), TxContext(conn, CAL, FEES, DAY)
    with audit.acting_as("UI", "kim"):
        assert "S0001 코어 ETF을 저장했어요(1종목)" in run_action(
            "STP1310U01", act, {"name": "코어 ETF", "basket": "069500:100"})
        with pytest.raises(ActionError, match="먼저 골라"):
            run_action("STP1310U02", act, {"basket": "069500:100"})
        assert [r["basket_id"] for r in run_tx("STP1310R04", ctx, {}).datasets["main"].records()] == ["S0001"]
        res = run_tx("STP1310R01", ctx, {"saved": "S0001", "start": "빈 바스켓"})
        (row,) = res.datasets["main"].records()
        assert (row["symbol"], row["target_weight"], row["start_weight"]) == ("069500", Decimal("100.00"), Decimal("100.00"))
        assert res.meta["saved"] == "S0001 코어 ETF (1판)"
        assert run_tx("STP1320R01", ctx, {"saved": "S0001"}).datasets["main"].rows[0][0] == "069500"
        assert "2판" in run_action("STP1310U02", act, {"saved": "S0001", "basket": "069500:100", "note": "고침"})
        assert "지웠어요" in run_action("STP1310U03", act, {"saved": "S0001"})
        with pytest.raises(TxError, match="삭제된 바스켓"):
            run_tx("STP1310R01", ctx, {"saved": "S0001"})
        assert run_tx("STP1310R01", ctx, {"start": "보유 전체"}).meta["saved"] == ""
    screens = load_screens()
    assert output_problems({"STP-1310": screens["STP-1310"]}, ctx) == []
