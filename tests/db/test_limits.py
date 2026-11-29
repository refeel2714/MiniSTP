"""투자 지침 한도 (R-107): 계좌마다 적용시작일이 있는 이력, 주문 전 검증과 바스켓이 그날의 한도를 읽어요."""
import datetime as dt
from decimal import Decimal

import pytest

from db.test_approval import DAY, NOW, as_, team  # noqa: F401
from db.test_ops import books, broker, conn  # noqa: F401
from ministp import __main__ as cli
from ministp import approval, limits
from ministp.approval import ApprovalError, Line
from ministp.ledger import Side
from ministp.limits import Guide, LimitError
from ministp.ops import open_books
from ministp.store import DEFAULT_ACCOUNT as A

psycopg = pytest.importorskip("psycopg")
BUY = Side.BUY


def test_without_rows_the_defaults_apply_and_each_change_is_a_new_row(conn, broker):  # noqa: F811
    broker.set_day(DAY)
    open_books(books(conn), broker, DAY)
    assert limits.guide_on(conn, A, DAY) == Guide()                       # 종목당 30%, 나머지 없음
    assert [(r.kind, r.value, r.effective_from) for r in limits.rows_on(conn, A, DAY)] == [
        ("SYMBOL_WEIGHT", Decimal(30), None), ("TOTAL_STOCK", None, None), ("DAILY_BUY", None, None),
        ("ORDER_VALUE", None, None)]
    later = DAY + dt.timedelta(days=3)
    with as_("kim"):
        limits.set_limit(conn, A, "SYMBOL_WEIGHT", "30", DAY, "지침 제정", DAY)    # 첫 행은 기본값과 같아도 돼요
        limits.set_limit(conn, A, "DAILY_BUY", "50,000,000", DAY, "지침 제정", DAY)
        limits.set_limit(conn, A, "SYMBOL_WEIGHT", "25.5", later, "지침 개정", DAY)
        with pytest.raises(LimitError, match="이미 25.5%"):
            limits.set_limit(conn, A, "SYMBOL_WEIGHT", "25.50", later, "같은 값", DAY)
        with pytest.raises(LimitError, match="시작일"):
            limits.set_limit(conn, A, "SYMBOL_WEIGHT", "20", DAY, "거꾸로", DAY)
        for kind, bad in (("SYMBOL_WEIGHT", "101"), ("SYMBOL_WEIGHT", "0.001"), ("DAILY_BUY", "0"),
                          ("DAILY_BUY", "12.5"), ("ORDER_VALUE", "abc"), ("NOPE", "1")):
            with pytest.raises(LimitError):
                limits.set_limit(conn, A, kind, bad, later, "잘못", DAY)
        with pytest.raises(LimitError, match="사유"):
            limits.set_limit(conn, A, "ORDER_VALUE", "1000000", DAY, " ", DAY)
        limits.set_limit(conn, A, "DAILY_BUY", "none", later, "한도 없앰", DAY)
    assert limits.guide_on(conn, A, DAY) == Guide(weight_pct=Decimal(30), daily_buy=50_000_000)
    assert limits.guide_on(conn, A, later) == Guide(weight_pct=Decimal("25.5"), daily_buy=None)
    assert [h[:3] for h in limits.history(conn, A)] == [
        ("DAILY_BUY", None, later), ("SYMBOL_WEIGHT", Decimal("25.5"), later),
        ("DAILY_BUY", 50_000_000, DAY), ("SYMBOL_WEIGHT", Decimal(30), DAY)]
    row = conn.execute("select action, target, detail from audit_log where action = 'LIMIT_SET'"
                       " order by id desc limit 1").fetchone()
    assert row[0] == "LIMIT_SET" and row[1] == f"{A}:DAILY_BUY" and row[2]["before"] == "50000000" \
        and row[2].get("after") is None
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("update investment_limits set limit_value = 99")      # 고치지 않아요


def test_only_a_rights_admin_changes_the_guide_once_there_are_users(team):  # noqa: F811
    with as_("lee"), pytest.raises(ApprovalError, match="권한 관리 권한이 없어요"):
        limits.set_limit(team, A, "ORDER_VALUE", "1000000", DAY, "작성자는 못 바꿔요", DAY)
    with as_("kim"):
        assert limits.set_limit(team, A, "ORDER_VALUE", "1000000", DAY, "관리자", DAY).set_by == "kim"


def test_requests_and_their_approval_read_the_guide_of_the_day(team):  # noqa: F811
    b = books(team)
    with as_("kim"):
        limits.set_limit(team, A, "DAILY_BUY", "1000000", DAY, "하루 백만 원", DAY)
    with as_("lee"):
        approval.submit(b, DAY, DAY, [Line("069500", BUY, 10, 80_000)], now=NOW)            # 80만 원
        with pytest.raises(ApprovalError, match="일일 매수 한도"):
            approval.submit(b, DAY, DAY, [Line("069500", BUY, 3, 80_000)], now=NOW)         # 앞 요청과 합쳐 104만
        approval.submit(b, DAY, DAY, [Line("069500", BUY, 2, 80_000)], now=NOW)             # 96만은 돼요
    with as_("kim"):
        limits.set_limit(team, A, "TOTAL_STOCK", "1000", DAY, "총 투자한도를 아주 낮게", DAY)
        limits.set_limit(team, A, "DAILY_BUY", "none", DAY, "일일 한도 없앰", DAY)
    with as_("lee"), pytest.raises(ApprovalError, match="총 투자한도"):
        approval.submit(b, DAY, DAY, [Line("069500", BUY, 1, 80_000)], now=NOW)
    with as_("lee"):
        approval.submit(b, DAY, DAY, [Line("069500", Side.SELL, 1, 80_000)], now=NOW)       # 매도는 걸리지 않아요


def test_limit_commands(conn, broker, capsys):  # noqa: F811
    from db.test_ops import URL
    broker.set_day(DAY)
    open_books(books(conn), broker, DAY)
    env = {"MINISTP_DATABASE_URL": URL}
    capsys.readouterr()

    def run(*argv):
        return cli.run(list(argv), environ=env, now=lambda: NOW)

    assert run("limit", "list") == 0
    out = capsys.readouterr().out
    assert "종목당 비중" in out and "30%" in out and "기본값 (지침 없음)" in out
    assert run("limit", "set", "TOTAL_STOCK", "200000000", "지침 제정") == 0
    assert "총 투자한도 한도: 200,000,000원" in capsys.readouterr().out
    assert run("limit", "set", "TOTAL_STOCK", "200000000", "같은 값") == 1
    assert "이미" in capsys.readouterr().out
    assert run("limit", "list") == 0 and "200,000,000원" in capsys.readouterr().out
    refused = conn.execute("select outcome from audit_log where action = 'LIMIT_SET' order by id").fetchall()
    assert [r[0] for r in refused] == ["DONE", "REFUSED"]
