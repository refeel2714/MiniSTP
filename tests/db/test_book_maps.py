"""법인·계좌·장부 매핑 (R-125, ERD v2.33, 12/5 사용자 '매핑 테이블로 바꾸기'): 계좌의 법인은 거래 전까지만 바꾸고,
장부는 법인 아래 만들어 같은 법인 계좌에 매핑해요. 장부는 한 번에 계좌 하나, 기록이 생기면 빼지 못해요."""
import pytest

from db.test_approval import DAY, NOW, as_, team  # noqa: F401
from db.test_ops import URL, books, broker, conn  # noqa: F401
from ministp import accounts, allocation, approval
from ministp.allocation import AllocationError
from ministp.approval import Line
from ministp.ledger import Side
from ministp.ops import OpsError

psycopg = pytest.importorskip("psycopg")
BUY = Side.BUY


def _two_companies(conn):
    accounts.add_company(conn, "C0002", "계열사", effective_from=DAY)
    accounts.add_account(conn, "A0002", None, "새 계좌", credential_ref="KIS_2", opened_on=DAY)


def test_an_account_without_a_company_has_no_book_and_takes_no_order(conn):
    _two_companies(conn)
    a = accounts.get_account(conn, "A0002")
    assert a.company_id is None and allocation.default_book(conn, "A0002") is None
    with pytest.raises(psycopg.errors.CheckViolation, match="belongs to no company"):
        conn.execute("insert into oms_orders (client_id, trade_date, symbol, side, qty, account_id)"
                     " values ('x1', %s, '069500', 'BUY', 1, 'A0002')", (DAY,))
    with pytest.raises(AllocationError, match="법인이 없어요"):
        allocation.add_book(conn, "A0002", "FVPL", "x", opened_on=DAY)


def test_the_company_of_an_account_changes_until_its_first_trade(conn):
    _two_companies(conn)
    accounts.set_company(conn, "A0002", "C0001", reason="본사 계좌", today=DAY)
    first = allocation.default_book(conn, "A0002")
    assert (first.company_id, first.account_id, first.is_default) == ("C0001", "A0002", True)
    accounts.set_company(conn, "A0002", "c0002", today=DAY)                   # 거래 전이라 옮길 수 있어요
    second = allocation.default_book(conn, "A0002")
    assert second.company_id == "C0002" and second.book_id != first.book_id
    assert allocation.get_book(conn, first.book_id).account_id is None        # 전 법인 기본 장부는 빠짐
    accounts.set_company(conn, "A0002", "C0001", today=DAY)                   # 다시 돌아오면 그 장부를 다시
    assert allocation.default_book(conn, "A0002").book_id == first.book_id
    assert [r for r in conn.execute("select company_id from account_company_history where account_id = 'A0002'"
                                    " order by id")] == [(None,), ("C0001",), ("C0002",), ("C0001",)]
    with pytest.raises(OpsError, match="이미 법인 C0001"):
        accounts.set_company(conn, "A0002", "C0001", today=DAY)
    acts = [r[0] for r in conn.execute("select action from audit_log where action = 'ACCOUNT_COMPANY'")]
    assert acts == ["ACCOUNT_COMPANY"] * 3


def test_a_traded_account_keeps_its_company_and_its_other_fields(conn):
    accounts.add_company(conn, "C0002", "계열사", effective_from=DAY)
    conn.execute("insert into oms_orders (client_id, trade_date, symbol, side, qty, account_id)"
                 " values ('x1', %s, '069500', 'BUY', 1, 'A0001')", (DAY,))
    with pytest.raises(OpsError, match="거래"):
        accounts.set_company(conn, "A0001", "C0002", today=DAY)
    with pytest.raises(psycopg.errors.CheckViolation, match="cannot change after the first trade"):
        conn.execute("update trading_accounts set company_id = 'C0002' where account_id = 'A0001'")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):                 # 다른 칸은 늘 그대로
        conn.execute("update trading_accounts set alias = 'x' where account_id = 'A0001'")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("delete from trading_accounts where account_id = 'A0001'")


def test_a_book_made_under_a_company_maps_to_one_account_of_that_company(conn):
    _two_companies(conn)
    accounts.set_company(conn, "A0002", "C0002", today=DAY)
    b = allocation.create_book(conn, "C0001", "FVOCI", "전략 지분", opened_on=DAY)
    assert b.account_id is None and b.company_id == "C0001"
    with pytest.raises(AllocationError, match="같은 법인 계좌에만"):
        allocation.map_book(conn, "A0002", b.book_id)
    with pytest.raises(AllocationError, match="배분 여부가 N"):
        allocation.map_book(conn, "A0001", b.book_id)
    allocation.set_uses_books(conn, "A0001", True, "장부 배분 시작")
    assert allocation.map_book(conn, "A0001", b.book_id, reason="전략 투자 시작").account_id == "A0001"
    assert b.book_id in {x.book_id for x in allocation.books(conn, account_id="A0001")}
    with pytest.raises(AllocationError, match="이미 이 계좌"):
        allocation.map_book(conn, "A0001", b.book_id)
    with pytest.raises(psycopg.errors.CheckViolation, match="already mapped"):
        conn.execute("insert into account_book_maps (account_id, book_id, mapped, actor) values ('A0002', %s, true, 't')",
                     (b.book_id,))
    with pytest.raises(AllocationError, match="기본 장부라 빼지 않아요"):
        allocation.unmap_book(conn, "A0001", "B0001")
    with pytest.raises(psycopg.errors.CheckViolation, match="stays with account"):
        conn.execute("insert into account_book_maps (account_id, book_id, mapped, actor) values ('A0001', 'B0001', false, 't')")
    assert allocation.unmap_book(conn, "A0001", b.book_id).account_id is None
    assert [r[0] for r in conn.execute("select mapped from account_book_maps where book_id = %s order by id",
                                       (b.book_id,))] == [True, False]
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("delete from account_book_maps")


def test_a_book_with_records_in_its_account_stays_mapped(team):
    b = books(team)
    allocation.set_uses_books(team, "A0001", True, "장부 배분 시작")
    nb = allocation.add_book(team, "A0001", "FVPL", "신사업부", opened_on=DAY)
    ratio = allocation.add_ratio(team, "A0001", "6:4", {"B0001": 60, nb.book_id: 40})
    with pytest.raises(AllocationError, match=f"사용 중인 비율표 {ratio.ratio_id}"):
        allocation.unmap_book(team, "A0001", nb.book_id)
    allocation.stop_ratio(team, "A0001", ratio.ratio_id)
    with as_("lee"):
        approval.submit(b, DAY, DAY, [Line("069500", BUY, 3, 80_000)], now=NOW, allocations=[{nb.book_id: 3}])
    with pytest.raises(AllocationError, match="주문 요청 배분 1건"):
        allocation.unmap_book(team, "A0001", nb.book_id)
    with pytest.raises(psycopg.errors.CheckViolation, match="has allocations"):
        team.execute("insert into account_book_maps (account_id, book_id, mapped, actor) values ('A0001', %s, false, 't')",
                     (nb.book_id,))
    with pytest.raises(OpsError, match="거래"):                                # 주문 요청이 있으면 법인도 그대로
        accounts.set_company(team, "A0001", None, today=DAY)


def test_mapping_commands(conn, capsys):
    from ministp import __main__ as cli
    env = {"MINISTP_DATABASE_URL": URL}
    _two_companies(conn)
    assert cli.run(["account", "company", "A0002", "C0002", "--reason", "계열사 계좌"], environ=env) == 0
    assert "계좌 A0002 법인: C0002 (기본 장부 B0002)" in capsys.readouterr().out
    assert cli.run(["book", "create", "c0002", "FVOCI", "전략 지분"], environ=env) == 0
    assert "장부 등록: B0003 전략 지분 (법인 C0002" in capsys.readouterr().out
    assert cli.run(["book", "map", "B0003", "--account", "A0002"], environ=env) == 1          # 배분 여부 N
    assert "배분 여부가 N" in "".join(capsys.readouterr())
    assert cli.run(["account", "allocation", "A0002", "Y", "--reason", "전략 투자"], environ=env) == 0
    assert cli.run(["book", "map", "B0003", "--account", "A0002"], environ=env) == 0
    assert cli.run(["book", "list", "--account", "A0002"], environ=env) == 0
    out = capsys.readouterr().out
    assert "장부 매핑: B0003 전략 지분 → 계좌 A0002" in out and "B0003 전략 지분: 계좌 A0002, 법인 C0002" in out
    assert cli.run(["book", "unmap", "B0003", "--account", "A0002", "--reason", "잘못 붙임"], environ=env) == 0
    assert cli.run(["account", "company", "A0002", "none"], environ=env) == 0
    assert "계좌 A0002 법인: 없음" in capsys.readouterr().out
    assert cli.run(["account", "list"], environ=env) == 0
    assert "A0002 새 계좌: 법인 없음" in capsys.readouterr().out
    assert [(a, o) for a, o in conn.execute("select action, outcome from audit_log where action in"
                                            " ('ACCOUNT_COMPANY', 'BOOK_MAP') order by id")] == [
        ("ACCOUNT_COMPANY", "DONE"), ("BOOK_MAP", "REFUSED"), ("BOOK_MAP", "DONE"), ("BOOK_MAP", "DONE"),
        ("ACCOUNT_COMPANY", "DONE")]
