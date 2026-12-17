"""배분 장부와 주문 줄 배분 (R-120, ERD v2.24): 장부는 계좌 법인 소속, 요청 줄마다 장부별 수량, 요청 뒤에는 고정."""
import psycopg
import pytest

from db.test_approval import DAY, NOW, as_, team  # noqa: F401
from db.test_ops import SAMSUNG, URL, books, broker, conn  # noqa: F401
from ministp import accounts, allocation, approval, codes
from ministp.allocation import AllocationError
from ministp.approval import ApprovalError, Line
from ministp.ledger import Side
from ministp.ops import add_instrument
SELL = Side.SELL

psycopg = pytest.importorskip("psycopg")
BUY = Side.BUY


def books_on(conn, account="A0001"):
    """계좌 관리에서 배분 여부를 Y로 (장부를 더하기 전에)."""
    allocation.set_uses_books(conn, account, True, "장부 배분 시작")


def test_every_account_starts_with_one_default_book(conn):
    (b,) = allocation.books(conn)
    assert (b.book_id, b.account_id, b.company_id, b.purpose, b.is_default) == ("B0001", "A0001", "C0001", "FVPL", True)
    accounts.add_account(conn, "A0002", "C0001", "둘째", credential_ref="KIS_2", opened_on=DAY)
    assert allocation.default_book(conn, "A0002").book_id == "B0002"
    with pytest.raises(psycopg.errors.UniqueViolation):          # 계좌마다 기본 장부 하나
        conn.execute("insert into ledger_books (book_id, company_id, account_id, purpose, name, is_default, opened_on,"
                     " created_by) values ('B0099', 'C0001', 'A0001', 'FVPL', 'x', true, %s, 't')", (DAY,))


def test_a_book_belongs_to_the_company_of_its_account_and_keeps_its_purpose(conn):
    with pytest.raises(AllocationError, match="배분 여부가 N"):             # 계좌 마스터에서 Y로 정한 계좌만
        allocation.add_book(conn, "A0001", "FVPL", "x", opened_on=DAY)
    with pytest.raises(psycopg.errors.CheckViolation, match="does not use books"):
        conn.execute("insert into ledger_books (book_id, company_id, account_id, purpose, name, opened_on, created_by)"
                     " values ('B0050', 'C0001', 'A0001', 'FVPL', 'x', %s, 't')", (DAY,))
    books_on(conn)
    with pytest.raises(AllocationError, match="STRATEGIC가 공통코드에 없어요"):   # 자금 출처·사업부는 공통코드
        allocation.add_book(conn, "A0001", "FVOCI", "전략적 지분", opened_on=DAY, fund_source="STRATEGIC")
    codes.add_code(conn, "FUND_SOURCE", "STRATEGIC", "전략 투자")
    b = allocation.add_book(conn, "A0001", "fvoci", "전략적 지분", opened_on=DAY, fund_source="strategic")
    assert (b.book_id, b.company_id, b.purpose, b.fund_source, b.is_default) == ("B0002", "C0001", "FVOCI", "STRATEGIC", False)
    with pytest.raises(AllocationError, match="보유 목적"):
        allocation.add_book(conn, "A0001", "HTM", "채권", opened_on=DAY)   # AC(상각후원가)는 v2.42부터 있어요
    with pytest.raises(AllocationError, match="이미 있는 장부"):
        allocation.add_book(conn, "A0001", "FVPL", "x", opened_on=DAY, book_id="B0002")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):    # 보유 목적은 바꾸지 못해요
        conn.execute("update ledger_books set purpose = 'FVPL' where book_id = 'B0002'")
    accounts.add_company(conn, "C0002", "계열사", effective_from=DAY)
    with pytest.raises(psycopg.errors.CheckViolation, match="does not belong"):   # 다른 법인 장부를 남의 계좌에
        conn.execute("insert into ledger_books (book_id, company_id, account_id, purpose, name, opened_on, created_by)"
                     " values ('B0050', 'C0002', 'A0001', 'FVPL', '계열사 몫', %s, 't')", (DAY,))
    assert [r[0] for r in conn.execute("select action from audit_log where action = 'BOOK_ADD'")] == ["BOOK_ADD"]


def test_a_request_carries_its_allocation_and_it_is_fixed_once_requested(team):
    b = books(team)
    books_on(team)
    codes.add_code(team, "FUND_SOURCE", "DIV_NEW", "신사업부")
    allocation.add_book(team, "A0001", "FVPL", "신사업부", opened_on=DAY, fund_source="DIV_NEW")    # B0002
    with as_("lee"):
        with pytest.raises(AllocationError, match="배분 합계 2주가 주문 수량 3주와 달라요"):
            approval.submit(b, DAY, DAY, [Line("069500", BUY, 3, 80_000)], now=NOW,
                            allocations=[{"B0001": 1, "B0002": 1}])
        with pytest.raises(AllocationError, match="장부가 아니에요: B0009"):
            approval.submit(b, DAY, DAY, [Line("069500", BUY, 3, 80_000)], now=NOW, allocations=[{"B0009": 3}])
        (bk,), _ = approval.submit(b, DAY, DAY, [Line("069500", BUY, 3, 80_000), Line("069500", BUY, 1, 80_000)],
                                   basket=True, now=NOW, allocations=[{"B0001": 2, "B0002": 1}, None])
    assert allocation.line_books(team, bk.trade_date, bk.request_no) == {1: {"B0001": 2, "B0002": 1}, 2: {"B0001": 1}}
    k = (bk.trade_date, bk.request_no)
    with pytest.raises(psycopg.errors.CheckViolation, match="lines are fixed"):     # 체결 뒤 몰아주기 금지
        team.execute("insert into order_request_allocations (trade_date, request_no, line_no, book_id, qty)"
                     " values (%s, %s, 2, 'B0002', 1)", k)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        team.execute("delete from order_request_allocations")
    detail = team.execute("select detail from audit_log where action = 'ORDER_REQUEST' order by id desc").fetchone()[0]
    assert detail["lines"][0]["books"] == {"B0001": 2, "B0002": 1} and "books" not in detail["lines"][1]


def test_the_database_refuses_a_request_whose_allocation_does_not_add_up(team):
    with as_("lee"):
        team.execute("insert into order_requests (trade_date, request_no, account_id, order_type, created_by)"
                     " values (%s, 9, 'A0001', 'SINGLE', 'lee')", (DAY,))
        team.execute("insert into order_request_lines (trade_date, request_no, line_no, symbol, side, qty, limit_price)"
                     " values (%s, 9, 1, '069500', 'BUY', 5, 80000)", (DAY,))
        team.execute("insert into order_request_allocations (trade_date, request_no, line_no, book_id, qty)"
                     " values (%s, 9, 1, 'B0001', 4)", (DAY,))
        with pytest.raises(psycopg.errors.CheckViolation, match="allocated quantity differs"):
            team.execute("insert into order_approvals (trade_date, request_no, action, actor) values (%s, 9, 'REQUEST', 'lee')",
                         (DAY,))


def test_book_and_allocation_commands(conn, broker, capsys):
    add_instrument(conn, SAMSUNG)                 # FVOCI 장부에는 주식만 살 수 있어요
    import datetime as dt
    import getpass

    from ministp import __main__ as cli
    env = {"MINISTP_DATABASE_URL": URL, "MINISTP_KIS_APP_KEY": "k", "MINISTP_KIS_APP_SECRET": "s",
           "MINISTP_KIS_ACCOUNT": "12345678-01"}
    kw = dict(environ=env, client_factory=lambda cfg: broker, sleep=lambda s: None)
    at = lambda h, m: (lambda: dt.datetime(2026, 11, 20, h, m))  # noqa: E731
    me = getpass.getuser()
    broker.set_day(DAY)
    assert cli.run(["open"], now=at(8, 0), **kw) == 0
    assert cli.run(["code", "add", "FUND_SOURCE", "STRATEGIC", "전략 투자"], now=at(8, 1), **kw) == 0
    assert cli.run(["account", "allocation", "A0001", "Y", "--reason", "장부 배분 시작"], now=at(8, 1), **kw) == 0
    assert "배분 여부: Y" in capsys.readouterr().out
    assert cli.run(["book", "add", "FVOCI", "전략적 지분", "--source", "STRATEGIC"], now=at(8, 1), **kw) == 0
    assert "장부 등록: B0002 전략적 지분" in capsys.readouterr().out
    assert cli.run(["book", "list"], **kw) == 0
    out = capsys.readouterr().out
    assert "B0001 기본 장부" in out and "· 기본 장부" in out and "B0002 전략적 지분: 계좌 A0001, 법인 C0001, FVOCI" in out
    assert cli.run(["user", "add", me, "운영자"], now=at(8, 2), **kw) == 0
    for args in (["RIGHTS_ADMIN"], ["ORDER_WRITE"]):
        assert cli.run(["right", "grant", me, *args], now=at(8, 2), **kw) == 0
    assert cli.run(["request", "add", "--line", "005930:buy:3:80000", "--alloc", "B0001=1,B0002=1"],
                   now=at(8, 30), **kw) == 1
    assert "배분 합계 2주가 주문 수량 3주와 달라요" in "".join(capsys.readouterr())
    assert cli.run(["request", "add", "--line", "005930:buy:3:80000", "--alloc", "B0001=1,B0002=2"],
                   now=at(8, 30), **kw) == 0
    (r,) = approval.requests(conn)
    assert allocation.line_books(conn, r.trade_date, r.request_no) == {1: {"B0001": 1, "B0002": 2}}


def test_parse_allocation():
    assert allocation.parse_allocation("b0001=60, B0003=40") == {"B0001": 60, "B0003": 40}
    assert allocation.parse_allocation("-") is None
    for bad in ("B0001", "B1=3", "B0001=0", "B0001=1,B0001=2"):
        with pytest.raises(AllocationError):
            allocation.parse_allocation(bad)


def test_an_order_without_allocation_stays_in_the_default_book(team):
    with as_("lee"):
        (rid,), _ = approval.submit(books(team), DAY, DAY, [Line("069500", BUY, 2, 80_000)], now=NOW)
    assert allocation.line_books(team, rid.trade_date, rid.request_no) == {1: {"B0001": 2}}
    with pytest.raises(ApprovalError):          # 결재 흐름은 그대로
        with as_("lee"):
            approval.approve(books(team), DAY, [rid], now=NOW)


def _three_books(conn):
    books_on(conn)
    codes.add_code(conn, "FUND_SOURCE", "STRATEGIC", "전략 투자")
    allocation.add_book(conn, "A0001", "FVOCI", "전략적 지분", opened_on=DAY, fund_source="STRATEGIC")    # B0002
    allocation.add_book(conn, "A0001", "FVPL", "단기 운용", opened_on=DAY)                              # B0003


def test_a_ratio_table_adds_up_to_100_and_keeps_its_history(conn):
    from decimal import Decimal
    _three_books(conn)
    assert not allocation.ratios(conn, "A0001") and allocation.default_ratio(conn, "A0001") is None
    with pytest.raises(AllocationError, match="합계가 90%"):
        allocation.add_ratio(conn, "A0001", "x", allocation.parse_ratio("B0001=50/B0003=40"))
    with pytest.raises(AllocationError, match="장부가 아니에요: B0009"):
        allocation.add_ratio(conn, "A0001", "x", allocation.parse_ratio("B0001=50/B0009=50"))
    r = allocation.add_ratio(conn, "A0001", "기본 운용", allocation.parse_ratio("B0001=60/b0003=40"), make_default=True)
    assert (r.ratio_id, r.books, r.is_default, r.in_use) == ("P0001", {"B0001": 60, "B0003": 40}, True, True)
    assert r.text({"B0001": "기본 장부", "B0003": "단기 운용"}) == "기본 장부 60% · 단기 운용 40%"
    r2 = allocation.add_ratio(conn, "A0001", "전략 포함", allocation.parse_ratio("B0001=33.34/B0002=33.33/B0003=33.33"))
    assert r2.books["B0002"] == Decimal("33.33") and not r2.is_default
    assert allocation.set_default(conn, "A0001", "P0002").is_default
    assert [x.is_default for x in allocation.ratios(conn, "A0001")] == [False, True]
    allocation.stop_ratio(conn, "A0001", "P0002")                       # 기본을 중지하면 기본도 없어요
    assert allocation.default_ratio(conn, "A0001") is None
    with pytest.raises(AllocationError, match="사용 중지한 비율표"):
        allocation.set_default(conn, "A0001", "P0002")
    allocation.set_default(conn, "A0001", "P0001")
    assert allocation.set_default(conn, "A0001", None) is None and allocation.default_ratio(conn, "A0001") is None
    for bad in ("B0001", "B0001=0", "B0001=101", "B0001=10.555", "B0001=50/B0001=50"):
        with pytest.raises(AllocationError):
            allocation.parse_ratio(bad)
    with pytest.raises(psycopg.errors.CheckViolation, match="add up to 50"):     # DB도 합계 100을 지켜요
        with conn.transaction():
            conn.execute("insert into allocation_ratios (ratio_id, account_id, name, created_by)"
                         " values ('P0009', 'A0001', 'x', 't')")
            conn.execute("insert into allocation_ratio_books values ('P0009', 'B0001', 50)")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("update allocation_ratio_books set pct = 50")
    assert [a for (a,) in conn.execute("select action from audit_log where action like 'RATIO%' order by id")] == [
        "RATIO_ADD", "RATIO_DEFAULT", "RATIO_ADD", "RATIO_DEFAULT", "RATIO_STOP", "RATIO_DEFAULT", "RATIO_DEFAULT"]


def test_a_buy_line_without_books_is_split_by_the_default_ratio_when_requested(team):
    add_instrument(team, SAMSUNG)                 # FVOCI 장부에는 주식만 살 수 있어요
    _three_books(team)
    allocation.add_ratio(team, "A0001", "기본 운용", allocation.parse_ratio("B0001=60/B0003=40"), make_default=True)
    allocation.add_ratio(team, "A0001", "전략", allocation.parse_ratio("B0002=100"))
    with as_("lee"):
        (k1, k2, k3), _ = approval.submit(
            books(team), DAY, DAY, [Line("005930", BUY, 7, 80_000), Line("005930", BUY, 5, 80_000),
                                   Line("005930", BUY, 1, 80_000)],
            now=NOW, allocations=[None, {"B0002": 5}, None])
        (k4,), _ = approval.submit(books(team), DAY, DAY, [Line("005930", BUY, 2, 80_000)], now=NOW, ratio="P0002")
        (k5,), _ = approval.submit(books(team), DAY, DAY, [Line("005930", BUY, 2, 80_000)], now=NOW, ratio="none")
    lb = lambda k: allocation.line_books(team, k.trade_date, k.request_no)[1]  # noqa: E731
    assert lb(k1) == {"B0001": 4, "B0003": 3}            # 7주 × 60/40 = 4.2/2.8 → 큰 나머지 순
    assert lb(k2) == {"B0002": 5}                         # 줄에서 고른 장부가 이겨요
    assert lb(k3) == {"B0001": 1}                         # 1주는 0주가 된 장부가 빠져요
    assert lb(k4) == {"B0002": 2} and lb(k5) == {"B0001": 2}
    basis = dict(team.execute("select request_no, string_agg(distinct coalesce(ratio_id, '-'), ',')"
                              " from order_request_allocations group by request_no").fetchall())
    assert basis == {k1.request_no: "P0001", k2.request_no: "-", k3.request_no: "P0001", k4.request_no: "P0002"}
    detail = team.execute("select detail from audit_log where action = 'ORDER_REQUEST' order by id").fetchone()[0]
    assert detail["lines"][0]["ratio"] == "P0001" and "ratio" not in detail["lines"][1]
    allocation.stop_ratio(team, "A0001", "P0002")
    with as_("lee"), pytest.raises(AllocationError, match="사용 중지한 비율표"):
        approval.submit(books(team), DAY, DAY, [Line("005930", BUY, 2, 80_000)], now=NOW, ratio="P0002")


def test_ratio_commands(conn, capsys):
    from ministp import __main__ as cli
    env = {"MINISTP_DATABASE_URL": URL}
    _three_books(conn)
    assert cli.run(["book", "ratio-add", "기본 운용", "B0001=70/B0003=30", "--default"], environ=env) == 0
    assert "배분 비율표 등록: P0001 기본 운용 (계좌 A0001): B0001 70% · B0003 30% · 계좌 기본" in capsys.readouterr().out
    assert cli.run(["book", "ratio-add", "틀림", "B0001=70"], environ=env) == 1
    assert "합계가 70%" in "".join(capsys.readouterr())
    assert cli.run(["book", "ratio-default", "none"], environ=env) == 0
    assert "기본 비율표: 없음" in capsys.readouterr().out
    assert cli.run(["book", "ratio-stop", "P0001"], environ=env) == 0
    assert cli.run(["book", "ratios"], environ=env) == 0
    assert "P0001 기본 운용: B0001 70% · B0003 30% · 사용 중지" in capsys.readouterr().out
    assert [a for (a,) in conn.execute("select action from audit_log where action like 'RATIO%' and outcome <> 'DONE'")] \
        == ["RATIO_ADD"]


def test_an_fvoci_book_takes_shares_only_never_an_etf(team, broker, monkeypatch):
    """R-120 (2026-12-05 리뷰 결함 1): FVOCI 지정은 지분상품(주식)만. ETF 같은 수익증권은 장부를 직접 적든, 비율표로
    나뉘든, 바스켓이든 결재 요청에서 막아요. 이미 가진 것을 파는 건 막지 않아요."""
    from db.test_ops import CAL, FEES
    from ministp.ui.transactions import TxContext, run_tx
    add_instrument(team, SAMSUNG)
    _three_books(team)                                   # B0002 FVOCI 전략적 지분, B0003 FVPL
    etf, share = Line("069500", BUY, 5, 80_000), Line("005930", BUY, 5, 80_000)
    with as_("lee"):
        with pytest.raises(AllocationError, match=r"1번 줄 069500\(KODEX 200\): ETF는 FVOCI 장부\(B0002\)에 살 수 없어요"):
            approval.submit(books(team), DAY, DAY, [etf], now=NOW, allocations=[{"B0001": 3, "B0002": 2}])
        with pytest.raises(AllocationError, match="2번 줄 069500.*FVPL 장부를 골라 주세요"):       # 바스켓도 줄마다
            approval.submit(books(team), DAY, DAY, [share, etf], basket=True, now=NOW,
                            allocations=[{"B0002": 5}, {"B0002": 5}])
        assert approval.requests(team) == []             # 걸린 요청은 한 줄도 남지 않아요
        (ok,), _ = approval.submit(books(team), DAY, DAY, [share], now=NOW, allocations=[{"B0001": 3, "B0002": 2}])
        assert allocation.line_books(team, ok.trade_date, ok.request_no) == {1: {"B0001": 3, "B0002": 2}}
        # 비율표에 FVOCI 장부가 있으면 ETF 매수 줄은 그 비율표로 나누지 못해요: 장부를 직접 적거나 비율표 NONE
        allocation.add_ratio(team, "A0001", "전략 반반", allocation.parse_ratio("B0001=50/B0002=50"), make_default=True)
        with pytest.raises(AllocationError, match="비율표 P0001에 FVOCI 장부가 있어요.*NONE"):
            approval.submit(books(team), DAY, DAY, [etf], now=NOW)
        (k1,), _ = approval.submit(books(team), DAY, DAY, [etf], now=NOW, ratio="none")
        (k2,), _ = approval.submit(books(team), DAY, DAY, [etf], now=NOW, allocations=[{"B0003": 5}])
        (k3,), _ = approval.submit(books(team), DAY, DAY, [share], now=NOW)          # 주식은 비율표대로 FVOCI에도
    lb = lambda k: allocation.line_books(team, k.trade_date, k.request_no)[1]  # noqa: E731
    assert (lb(k1), lb(k2), lb(k3)) == ({"B0001": 5}, {"B0003": 5}, {"B0001": 3, "B0002": 2})
    # 주문 작성 화면의 장부 배분 표(STP-1210)가 요청 전에 먼저 알려요
    ctx = TxContext(team, CAL, FEES, DAY)
    pre = run_tx("STP1230R04", ctx, {"alloc": "B0001=3/B0002=2", "qty": 5, "symbol": "069500", "side": "BUY"})
    assert [(r["book_id"], r["note"]) for r in pre.datasets["main"].records()] == [
        ("B0001", "장부 배분"), ("B0002", "ETF는 FVOCI 장부에 살 수 없어요 (주식만)")]
    assert pre.meta["total"].endswith("FVOCI 장부에 살 수 없는 종목")
    fine = run_tx("STP1230R04", ctx, {"alloc": "B0001=3/B0002=2", "qty": 5, "symbol": "005930", "side": "BUY"})
    assert {r["note"] for r in fine.datasets["main"].records()} == {"장부 배분"} and "FVOCI" not in fine.meta["total"]
    # 프로그램 검사를 비켜 가도 DB 트리거가 막아요 (ERD v2.27, ministp_allocation_book)
    with monkeypatch.context() as m:
        m.setattr(approval, "check_fvoci_eligible", lambda *a, **k: None)
        with as_("lee"), pytest.raises(psycopg.errors.CheckViolation, match="FVOCI book B0002 takes shares only, not ETF"):
            approval.submit(books(team), DAY, DAY, [etf], now=NOW, allocations=[{"B0002": 5}])
    # 규칙이 생기기 전에 FVOCI 장부에 들어간 ETF는 그대로 팔 수 있어요 (매도는 보지 않아요). 옛 데이터를 만들려고
    # 이 시험에서만 트리거를 잠깐 꺼요.
    with monkeypatch.context() as m:
        m.setattr(approval, "check_fvoci_eligible", lambda *a, **k: None)
        team.execute("alter table order_request_allocations disable trigger order_request_allocations_book")
        try:
            _trade(team, broker, BUY, 2, 80_000, {"B0002": 2})
        finally:
            team.execute("alter table order_request_allocations enable trigger order_request_allocations_book")
    _trade(team, broker, SELL, 1, 81_000, {"B0002": 1})
    bl = allocation.book_ledger(team, books(team).ledger, "A0001")
    assert bl.positions["B0002"]["069500"].qty == 1


def _partial(broker, order_no, filled, price):
    from ministp.broker import BrokerOrder
    o = broker.orders[broker.today][order_no]
    broker.orders[broker.today][order_no] = BrokerOrder(o.order_no, o.symbol, o.side, o.qty, filled, filled * price, 0, 0)


def test_fills_are_split_by_the_cumulative_target_and_each_book_keeps_its_own_cost(team, broker):
    add_instrument(team, SAMSUNG)                 # FVOCI 장부에는 주식만 살 수 있어요
    from ministp.ops import session_for
    books_on(team)
    allocation.add_book(team, "A0001", "FVOCI", "전략적 지분", opened_on=DAY)            # B0002
    with as_("kim"):
        (k,), _ = approval.submit(books(team), DAY, DAY, [Line("005930", BUY, 10, 80_000)], self_approve=True,
                                  now=NOW, allocations=[{"B0001": 6, "B0002": 4}])
    session = session_for(books(team), broker, DAY)
    (sent,) = approval.send_approved(books(team), session, DAY, now=NOW)
    no = team.execute("select order_no from oms_order_acks where client_id = %s", (sent.client_id,)).fetchone()[0]
    _partial(broker, no, 3, 80_000)
    session.sync(DAY)
    _partial(broker, no, 10, 80_000)
    session.sync(DAY)
    rows = team.execute("select exec_id, book_id, qty, commission, request_no, line_no from execution_allocations"
                        " order by exec_id, book_id").fetchall()
    first, second = sorted({r[0] for r in rows})
    assert [(r[1], r[2]) for r in rows if r[0] == first] == [("B0001", 2), ("B0002", 1)]     # 3 x 60% = 1.8 → 2
    assert [(r[1], r[2]) for r in rows if r[0] == second] == [("B0001", 4), ("B0002", 3)]    # 누적 10 → 6 : 4
    assert {(r[4], r[5]) for r in rows} == {(k.request_no, 1)}
    led = books(team).ledger
    for exec_id in (first, second):        # 수수료는 장부 몫을 더하면 체결 수수료와 같아요
        assert sum(r[3] for r in rows if r[0] == exec_id) == led.execution_result(exec_id).commission
    bl = allocation.book_ledger(team, led, "A0001")
    a, b = bl.positions["B0001"]["005930"], bl.positions["B0002"]["005930"]
    assert (a.qty, a.cost) == (6, 480_000)                        # FVPL: 수수료는 비용
    fee_b = sum(r[3] for r in rows if r[1] == "B0002")
    assert (b.qty, b.cost) == (4, 320_000 + fee_b)                # FVOCI: 수수료를 원가에
    acct = led.position("005930")
    assert acct.qty == a.qty + b.qty
    fvoci = [e for e in bl.entries if e.book_id == "B0002" and e.kind == "EXECUTION"]
    assert all(ln.code in ("1120", "2010") for e in fvoci for ln in e.lines)
    for e in bl.entries:                                           # 장부 분개도 대차가 맞아요
        assert sum(ln.debit for ln in e.lines) == sum(ln.credit for ln in e.lines)


def test_a_sell_stays_inside_each_book_holding(team, broker):
    from ministp.ops import session_for
    books_on(team)
    allocation.add_book(team, "A0001", "FVPL", "신사업부", opened_on=DAY)                  # B0002
    with as_("kim"):
        approval.submit(books(team), DAY, DAY, [Line("069500", BUY, 2, 80_000)], self_approve=True, now=NOW,
                        allocations=[{"B0002": 2}])
    session = session_for(books(team), broker, DAY)
    (sent,) = approval.send_approved(books(team), session, DAY, now=NOW)
    no = team.execute("select order_no from oms_order_acks where client_id = %s", (sent.client_id,)).fetchone()[0]
    broker.fill(no, 80_000)
    session.sync(DAY)
    with as_("kim"):
        with pytest.raises(AllocationError, match="장부 B0002에서 팔 수 있는 수량은 2주"):
            approval.submit(books(team), DAY, DAY, [Line("069500", SELL, 3, 80_000)], now=NOW,
                            allocations=[{"B0002": 3}])
        (s,), _ = approval.submit(books(team), DAY, DAY, [Line("069500", SELL, 1, 80_000)], now=NOW,
                                  allocations=[{"B0002": 1}])
    assert allocation.line_books(team, s.trade_date, s.request_no) == {1: {"B0002": 1}}


def test_cumulative_split_never_overshoots_and_ends_on_the_spec():
    import itertools
    spec = {"B0001": 7, "B0002": 2, "B0003": 1}
    for cut in itertools.combinations(range(1, 10), 3):
        done, last = {}, 0
        for c in (*cut, 10):
            got = allocation.cumulative_split(spec, done, c - last)
            assert sum(got.values()) == c - last
            for b, q in got.items():
                done[b] = done.get(b, 0) + q
                assert done[b] <= spec[b]
            last = c
        assert done == spec


def test_screens_show_the_split_the_books_and_their_journal(team, broker):
    add_instrument(team, SAMSUNG)                 # FVOCI 장부에는 주식만 살 수 있어요
    from ministp.ops import session_for
    from ministp.ui.actions import ActionContext, run_action
    from ministp.ui.transactions import TxContext, TxError, parse_lines, run_tx
    from db.test_ops import CAL, FEES
    with as_("kim"):
        assert "Y로 바꿨어요" in run_action("STP4400U03", ActionContext(team, CAL, FEES, DAY),
                                         {"account_id": "A0001", "uses_books": "Y", "reason": "장부 배분 시작"})
        msg = run_action("STP4410U01", ActionContext(team, CAL, FEES, DAY), {"purpose": "FVOCI", "name": "전략적 지분"})
    assert "B0002 전략적 지분" in msg
    (d,) = parse_lines("N1:005930:BUY:10:80000:B0001=6/B0002=4")
    assert d.alloc == {"B0001": 6, "B0002": 4} and parse_lines("N2:005930:BUY:1:80000::BK")[0].group == "BK"
    with as_("kim"):
        approval.submit(books(team), DAY, DAY, [d.line], self_approve=True, now=NOW, allocations=[d.alloc])
    session = session_for(books(team), broker, DAY)
    (sent,) = approval.send_approved(books(team), session, DAY, now=NOW)
    no = team.execute("select order_no from oms_order_acks where client_id = %s", (sent.client_id,)).fetchone()[0]
    _partial(broker, no, 5, 80_000)
    session.sync(DAY)
    ctx = TxContext(team, CAL, FEES, DAY)
    fills = run_tx("STP1220R01", ctx, {"date_from": DAY.isoformat(), "date_to": DAY.isoformat()}).datasets["main"].records()
    assert [(r["book_id"], r["qty"], r["basis"]) for r in fills] == [("B0001", 3, "장부 배분"), ("B0002", 2, "장부 배분")]
    only = run_tx("STP1220R01", ctx, {"date_from": DAY.isoformat(), "date_to": DAY.isoformat(), "book": "b0002"})
    assert [r["book_id"] for r in only.datasets["main"].records()] == ["B0002"]   # 12/3 체결 탭 조건: 기간·종목·장부
    assert run_tx("STP1220R01", ctx, {"date_from": DAY.isoformat(), "date_to": DAY.isoformat(),
                                      "symbol": "069500"}).datasets["main"].rows == ()
    with pytest.raises(TxError, match="시작일"):
        run_tx("STP1220R01", ctx, {"date_from": "2026-11-21", "date_to": "2026-11-20"})
    # 체결일은 따로, 체결번호 E + 그날 주문 순번 4자리 + 체결 순번 2자리, 요청 번호 R0001-01 (12/1 사용자 규칙)
    assert {(r["trade_date"], r["exec_no"], r["request"], r["order_no"], r["fund_source"]) for r in fills} == {
        (DAY, "E0001-01", "R0001-01", no, "GENERAL")}
    # 다른 화면도 같은 번호: 체결번호 E0001-01, 요청 R0001-01, 주문 ID S0001 (키는 숨긴 칸으로 그대로)
    (order,) = run_tx("STP1200R01", ctx, {"day": DAY.isoformat()}).datasets["main"].records()
    assert (order["request_label"], order["order_seq"]) == ("R0001-01", "S0001")
    got = run_tx("STP1200R02", ctx, {"client_id": order["client_id"]}).datasets
    assert {r["exec_no"] for r in got["fills"].records()} == {"E0001-01"}
    assert got["order"].records()[0]["request_label"] == "R0001"
    (req,) = run_tx("STP5100R01", ctx, {"status": "SENT"}).datasets["main"].records()
    head = run_tx("STP5101R01", ctx, {"request_key": req["request_key"]}).datasets["head"].records()[0]
    assert (req["request_label"], head["request_day"], head["request_label"]) == ("R0001", DAY, "R0001")
    prog = run_tx("STP1220R02", ctx, {"date": DAY.isoformat()}).datasets["main"].records()
    assert [(r["book_id"], r["spec_qty"], r["filled_qty"]) for r in prog] == [("B0001", 6, 3), ("B0002", 4, 2)]
    assert {(r["order_date"], r["request"]) for r in prog} == {(DAY, "R0001-01")}
    # 12/2 '10번' 부분 체결 부족 보고: 그날은 체결 중, 다음 날 보면 장 종료로 부족 확정 (장부마다 비율대로 3주·2주)
    assert [(r["short_qty"], r["state"]) for r in prog] == [(3, "체결 중"), (2, "체결 중")]
    import datetime as dt
    later = run_tx("STP1220R02", TxContext(team, CAL, FEES, DAY + dt.timedelta(days=3)), {"date": DAY.isoformat()})
    assert [(r["short_qty"], r["state"]) for r in later.datasets["main"].records()] == [
        (3, "부족 확정 (장 종료)"), (2, "부족 확정 (장 종료)")] and later.meta["short"] == "장부 몫 2줄 · 5주"
    # 주문지(12/2 사용자): 체결에서 주문지 번호 → 주문 ID → 증권사 주문번호로 거슬러 가요
    assert {(r["request"], r["order_seq"], r["order_no"], r["exec_no"]) for r in fills} == {("R0001-01", "S0001", no, "E0001-01")}
    assert {r["order_seq"] for r in prog} == {"S0001"} and order["order_no"] == no
    # 보유 명세(STP-1400, 12/4 1410을 합침): 장부 단위로 고르면 장부마다 한 줄, 고른 장부의 종목별 보유
    tree = run_tx("STP1400R06", ctx, {"account_id": "A0001"}).datasets["main"].records()
    assert [r["row_kind"] for r in tree] == ["", "", "sub", "class"]       # 장부 > 계좌 소계 > 법인 소계 (12/7 사용자: 소계는 아래)
    bks = {r["book_id"]: r for r in tree if not r["row_kind"]}
    assert bks["B0002"]["purpose"] == "FVOCI" and bks["B0002"]["level"] == "장부"
    assert {r["book_id"]: r["is_default"] for r in run_tx("STP1400R05", ctx, {"account_id": "A0001"})
            .datasets["main"].records()}["B0001"]
    pos = run_tx("STP1400R07", ctx, {"account_id": "A0001", "book_id": "B0002"}).datasets["main"].records()
    assert pos[0]["qty"] == 2 and pos[0]["where"] == "기타포괄손익"
    acct = [r for r in run_tx("STP1400R06", ctx, {"account_id": "A0001", "level": "계좌"}).datasets["main"].records()
            if not r["row_kind"]]
    assert len(acct) == 1 and acct[0]["purpose"] == "FVOCI · FVPL" and acct[0]["book_id"] is None
    assert tree[2]["cost"] == acct[0]["cost"] and tree[2]["unit_name"] == acct[0]["unit_name"]     # 계좌 소계 = 계좌 줄
    assert acct[0]["cost"] == sum(b["cost"] for b in bks.values())          # 장부를 더하면 계좌
    recon = run_tx("STP2120R01", ctx, {})
    assert recon.meta["verdict"] == "계좌 = 장부 합"
    assert recon.datasets["main"].records()[0]["result"] == "일치 (FVOCI 수수료 원가 포함)"
    # 분개 조회(STP-3200) 장부 보기: 장부 B0002 전표를 만든 이벤트와 그 전표
    evs = run_tx("STP3200R01", ctx, {"book": "B0002"})
    (ev,) = evs.datasets["main"].records()
    assert ev["event_type"] == "ExecutionEvent" and ev["book"] == "B0002" and evs.meta["view"] == "장부 보기: B0002 전략적 지분"
    j = run_tx("STP3200R02", ctx, {"seq": ev["seq"], "book": "B0002"})
    assert j.meta["balanced"] and {r["account_code"] for r in j.datasets["journal"].records()} == {"1120", "2010"}
    both = run_tx("STP3200R02", ctx, {"seq": ev["seq"], "book": "ALL"}).datasets["journal"].records()
    assert {r["book_name"] for r in both} == {"B0001 기본 장부", "B0002 전략적 지분"}      # 체결 하나, 장부마다 전표 한 장
    official = run_tx("STP3200R02", ctx, {"seq": ev["seq"]})
    assert official.meta["view"] == "계좌 공식 전표" and {r["book_name"] for r in official.datasets["journal"].records()} == {None}
    # 원천은 원장 체결 ID 대신 체결일 + 체결번호 E0001-01 (12/1 사용자 규칙), 계좌 보기와 장부 보기 모두
    for recs in (both, official.datasets["journal"].records()):
        assert {(r["trade_date"], r["source_id"]) for r in recs} == {(DAY, "E0001-01")}
    lines = run_tx("STP1230R01", ctx, {"lines": "N1:005930:BUY:4:80000:B0001=4,N2:005930:BUY:10:80000:B0001=6/B0002=4"}
                   ).datasets["main"].records()
    # 주문 줄에는 장부 이름 하나나 '장부 N개'만, 나눔은 오른쪽 장부 배분 표에서. 보낸 요청은 보이지 않아요(12/6)
    assert [(r["key"], r["alloc"], r["alloc_spec"]) for r in lines] == [
        ("N1", "기본 장부", "B0001=4"), ("N2", "장부 2개", "B0001=6/B0002=4")]
    sent_line = lines[1]
    split = run_tx("STP1230R04", ctx, {"alloc": sent_line["alloc_spec"], "qty": 10, "symbol": "005930", "side": "BUY"})
    assert [(r["book_name"], r["qty"], float(r["ratio"])) for r in split.datasets["main"].records()] == [
        ("기본 장부", 6, 60.0), ("전략적 지분", 4, 40.0)] and split.meta["total"] == "10주 / 주문 10주"
    empty = run_tx("STP1230R04", ctx, {"qty": 3, "symbol": "005930", "side": "BUY"}).datasets["main"].records()
    assert [(r["book_id"], r["qty"], r["note"]) for r in empty] == [("B0001", 3, "비워 둠: 계좌 기본 장부")]
    two = run_tx("STP1230R04", ctx, {"qty": 1, "symbol": "005930", "side": "SELL"}).datasets["main"].records()
    assert [(r["book_id"], r["qty"]) for r in two] == [("B0001", 1)]      # 기본 매도 규칙: FVOCI(B0002)는 직접 적을 때만
    assert two[0]["note"] == "가진 장부(FVOCI 아님)가 하나라 그 장부"
    picks = run_tx("STP1230R05", ctx, {"symbol": "005930"}).datasets["main"].records()
    assert [(r["book_id"], r["held"]) for r in picks] == [("B0001", 3), ("B0002", 2)]      # 기본 장부 먼저
    bk = run_tx("STP1400R06", ctx, {"account_id": "A0001"})
    assert bk.meta["scope"] == "법인 전체 · 계좌 A0001 · 장부 전체" and bk.datasets["main"].records()[0]["k_account"] == "A0001"


def test_ratio_screens_manage_the_table_and_the_order_screen_splits_by_it(team):
    add_instrument(team, SAMSUNG)                 # FVOCI 장부에는 주식만 살 수 있어요
    from ministp.ui.actions import ActionContext, run_action
    from ministp.ui.transactions import TxContext, run_tx
    from db.test_ops import CAL, FEES
    ctx = TxContext(team, CAL, FEES, DAY)
    lines = run_tx("STP1230R01", ctx, {"lines": "N1:005930:BUY:5:80000"})
    assert lines.meta["ratio"] is None                       # 장부가 기본 장부 하나뿐: 배분을 쓰지 않는 계좌
    assert lines.datasets["main"].records()[0]["alloc"] is None
    _three_books(team)
    act = ActionContext(team, CAL, FEES, DAY)
    with as_("kim"):
        msg = run_action("STP4410U02", act, {"name": "기본 운용", "books": "B0001=60/B0003=40", "make_default": True})
        assert "P0001 기본 운용 (기본 장부 60% · 단기 운용 40%). 계좌 기본" in msg
        run_action("STP4410U02", act, {"name": "전략", "books": "B0002=100"})
    rows = run_tx("STP4410R02", ctx, {})
    assert [(r["ratio_id"], r["is_default"], r["in_use"]) for r in rows.datasets["main"].records()] == [
        ("P0001", True, True), ("P0002", False, True)] and rows.meta["default"] == "P0001 기본 운용"
    shares = {r["book_id"]: r["default_share"] for r in run_tx("STP4410R01", ctx, {}).datasets["main"].records()}
    assert (shares["B0001"], shares["B0003"], shares["B0002"]) == (60, 40, None)   # 장부 관리: 기본 비율표의 몫
    picks = run_tx("STP1230R06", ctx, {}).datasets["main"].records()
    assert [r["ratio_id"] for r in picks] == ["P0001", "P0002", "NONE"]
    ln = run_tx("STP1230R01", ctx, {"lines": "N1:005930:BUY:5:80000,N2:005930:BUY:2:80000:B0002=2"})
    assert ln.meta["ratio"] == "기본 운용 (기본 장부 60% · 단기 운용 40%)"
    a, b = ln.datasets["main"].records()[:2]
    assert (a["alloc"], a["alloc_spec"], a["alloc_basis"]) == ("기본 운용 (비율표)", "B0001=3/B0003=2", "비율표 P0001 기본 운용")
    assert (b["alloc"], b["alloc_basis"]) == ("전략적 지분", "장부 배분")
    split = run_tx("STP1230R04", ctx, {"alloc": a["alloc_spec"], "qty": 5, "symbol": "005930", "side": "BUY",
                                       "basis": a["alloc_basis"]}).datasets["main"].records()
    assert [(r["book_id"], r["qty"], r["note"]) for r in split] == [("B0001", 3, "비율표 P0001 기본 운용"),
                                                                   ("B0003", 2, "비율표 P0001 기본 운용")]
    none = run_tx("STP1230R01", ctx, {"lines": "N1:005930:BUY:5:80000", "ratio": "NONE"})
    assert none.datasets["main"].records()[0]["alloc"] is None and none.meta["ratio"].startswith("안 씀")
    with as_("lee"):
        run_action("STP1230U01", act, {"lines": "N1:005930:BUY:5:80000", "picked": "N1", "ratio": "P0002"})
    assert run_tx("STP1230R01", ctx, {}).datasets["main"].records() == []      # 결재 요청한 줄은 블로터에서 봐요(12/6)
    assert team.execute("select book_id, qty, ratio_id from order_request_allocations"
                        " order by trade_date desc, request_no desc limit 1").fetchone() == ("B0002", 5, "P0002")
    with as_("kim"):
        run_action("STP4410U05", act, {"ratio_id": "P0001"})
        assert "없앴어요" not in run_action("STP4410U03", act, {"ratio_id": "P0002"})
        assert "없앴어요" in run_action("STP4410U04", act, {})
    assert run_tx("STP4410R02", ctx, {}).datasets["main"].records()[0]["used_lines"] == 1
    simple = run_tx("STP1210R01", ctx, {"lines": "N1:005930:BUY:5:80000"})       # 주식 주문: 장부 없이 기본 비율표 이름만
    assert simple.meta["ratio"] == "없음 (기본 장부)"                        # 기본을 없앤 뒤
    with as_("kim"):
        run_action("STP4410U03", act, {"ratio_id": "P0002"})
    assert run_tx("STP1210R01", ctx, {"lines": "N1:005930:BUY:5:80000"}).meta["ratio"] == "전략"


def test_turning_books_off_needs_empty_books_and_no_pending_split(team, broker):
    from ministp.ops import session_for
    books_on(team)
    with pytest.raises(AllocationError, match="이미 Y"):
        books_on(team)
    allocation.add_book(team, "A0001", "FVPL", "신사업부", opened_on=DAY)                  # B0002
    allocation.add_ratio(team, "A0001", "반반", allocation.parse_ratio("B0001=50/B0002=50"), make_default=True)
    with as_("lee"):
        (k,), _ = approval.submit(books(team), DAY, DAY, [Line("069500", BUY, 2, 80_000)], now=NOW)
    assert allocation.line_books(team, k.trade_date, k.request_no) == {1: {"B0001": 1, "B0002": 1}}
    off = lambda: allocation.set_uses_books(team, "A0001", False, "그만", ledger=books(team).ledger)  # noqa: E731
    with pytest.raises(AllocationError, match="결재 중이거나"):
        off()
    with as_("lee"):
        approval.cancel(team, "A0001", [k], "다시", today=DAY)
    off()
    assert not allocation.uses_allocation(team, "A0001") and allocation.chosen_ratio(team, "A0001", None) is None
    with as_("lee"):                                   # N 계좌: 비율표·다른 장부 없이 기본 장부
        (k2,), _ = approval.submit(books(team), DAY, DAY, [Line("069500", BUY, 2, 80_000)], now=NOW)
        with pytest.raises(AllocationError, match="배분 여부가 N"):
            approval.submit(books(team), DAY, DAY, [Line("069500", BUY, 2, 80_000)], now=NOW, allocations=[{"B0002": 2}])
    assert allocation.line_books(team, k2.trade_date, k2.request_no) == {1: {"B0001": 2}}
    books_on(team)
    with as_("kim"):
        approval.submit(books(team), DAY, DAY, [Line("069500", BUY, 2, 80_000)], self_approve=True, now=NOW,
                        allocations=[{"B0002": 2}])
    session = session_for(books(team), broker, DAY)
    (sent,) = approval.send_approved(books(team), session, DAY, now=NOW)
    no = team.execute("select order_no from oms_order_acks where client_id = %s", (sent.client_id,)).fetchone()[0]
    broker.fill(no, 80_000)
    session.sync(DAY)
    with pytest.raises(AllocationError, match="보유가 있어 N으로 바꿀 수 없어요: B0002"):
        off()
    assert [u for (u,) in team.execute("select uses_books from account_allocation_history order by id")] == [True, False, True]


def test_each_book_values_its_holdings_fvpl_to_profit_and_fvoci_to_oci(team, broker):
    """장부별 평가 분개 (R-120): 계좌와 같이 매일 직전 평가를 되돌리고 종가로 다시 잡아요.
    FVPL은 1110·4020/5020, FVOCI는 1130·3110. FVOCI 처분손익(체결금액 − 장부금액)은 3120에 남고 매도 수수료·거래세는
    당기손익, 판 주식의 평가분은 환입으로 빠져요."""
    add_instrument(team, SAMSUNG)                 # FVOCI 장부에는 주식만 살 수 있어요
    from ministp.ops import session_for
    from ministp.ui.transactions import TxContext, run_tx
    from db.test_ops import CAL, FEES
    books_on(team)
    allocation.add_book(team, "A0001", "FVOCI", "전략적 지분", opened_on=DAY)            # B0002
    with as_("kim"):
        approval.submit(books(team), DAY, DAY, [Line("005930", BUY, 10, 80_000)], self_approve=True, now=NOW,
                        allocations=[{"B0001": 6, "B0002": 4}])
    session = session_for(books(team), broker, DAY)
    (sent,) = approval.send_approved(books(team), session, DAY, now=NOW)
    no = team.execute("select order_no from oms_order_acks where client_id = %s", (sent.client_id,)).fetchone()[0]
    broker.fill(no, 80_000)
    session.sync(DAY)
    with as_("kim"):
        approval.submit(books(team), DAY, DAY, [Line("005930", SELL, 1, 83_000)], self_approve=True, now=NOW,
                        allocations=[{"B0002": 1}])
    (sold,) = approval.send_approved(books(team), session, DAY, now=NOW)
    no = team.execute("select order_no from oms_order_acks where client_id = %s", (sold.client_id,)).fetchone()[0]
    broker.fill(no, 83_000)
    session.sync(DAY)

    bl = allocation.book_ledger(team, books(team).ledger, "A0001")
    a, b = bl.positions["B0001"]["005930"], bl.positions["B0002"]["005930"]
    assert (a.qty, b.qty) == (6, 3)
    (sale,) = [f for f in bl.fills if f.side == "SELL"]
    assert sale.book_id == "B0002" and sale.realized > 0
    # FVOCI 처분 (2026-12-05): 기타포괄손익·이익잉여금에는 체결금액 − 장부금액만, 매도 수수료·거래세는 당기손익(5030·5040)
    assert sale.commission > 0 and sale.taxes > 0 and sale.realized == 83_000 - sale.cost_of_sale
    (sell,) = [e for e in bl.entries if e.kind == "EXECUTION" and e.source_id == sale.exec_id]
    L = allocation.BookLine
    assert sell.lines == (L("1020", debit=83_000 - sale.commission - sale.taxes), L("5030", debit=sale.commission),
                          L("5040", debit=sale.taxes), L("1120", credit=sale.cost_of_sale),
                          L("3110", credit=sale.realized), L("3110", debit=sale.realized),
                          L("3120", credit=sale.realized))

    day2 = DAY + __import__("datetime").timedelta(days=3)          # 11-23 월
    led = books(team).ledger
    led.revalue(DAY, {"005930": 81_000, "069500": 80_540})      # 기초 069500 1주는 평가손익 0
    led.revalue(day2, {"005930": 79_000, "069500": 80_540})
    bl = allocation.book_ledger(team, books(team).ledger, "A0001")
    val = [(e.book_id, e.date, e.kind, e.lines) for e in bl.entries if e.kind.startswith("VALUATION")]
    d1a, d1b = 6 * 81_000 - a.cost, 3 * 81_000 - b.cost
    d2a, d2b = 6 * 79_000 - a.cost, 3 * 79_000 - b.cost
    assert d1a > 0 and d1b > 0 and d2a < 0 and d2b < 0
    assert val == [
        ("B0001", DAY, "VALUATION", (allocation.BookLine("1110", debit=d1a), allocation.BookLine("4020", credit=d1a))),
        ("B0002", DAY, "VALUATION", (allocation.BookLine("1130", debit=d1b), allocation.BookLine("3110", credit=d1b))),
        ("B0001", day2, "VALUATION_REVERSAL", (allocation.BookLine("1110", credit=d1a),
                                              allocation.BookLine("4020", debit=d1a))),
        ("B0001", day2, "VALUATION", (allocation.BookLine("5020", debit=-d2a), allocation.BookLine("1110", credit=-d2a))),
        ("B0002", day2, "VALUATION_REVERSAL", (allocation.BookLine("1130", credit=d1b),
                                              allocation.BookLine("3110", debit=d1b))),
        ("B0002", day2, "VALUATION", (allocation.BookLine("3110", debit=-d2b), allocation.BookLine("1130", credit=-d2b))),
    ]
    for e in bl.entries:
        assert sum(ln.debit for ln in e.lines) == sum(ln.credit for ln in e.lines)
    bal = bl.balances(day2, "B0002")
    # 평가조정 잔액 = 그날 보유의 평가손익, 3110 = 같은 금액의 기타포괄손익, 처분손익은 3120에
    assert bal[("B0002", "1130")] == d2b and bal[("B0002", "3110")] == -d2b
    assert bal[("B0002", "3120")] == -sale.realized and ("B0002", "4020") not in bal
    # 계좌 평가조정(1110) = 장부 평가조정 합 + FVOCI 수수료를 원가에 넣은 차이
    from ministp.accounting import Account
    acct = books(team).ledger.account_balance(Account.FVPL_VALUATION)
    fee_in_cost = (a.cost + b.cost) - books(team).ledger.position("005930").book_cost
    assert acct == bal_sum(bl, day2) + fee_in_cost

    ctx = TxContext(team, CAL, FEES, day2)
    (ev,) = run_tx("STP3200R01", ctx, {"date_from": day2.isoformat(), "book": "ALL"}).datasets["main"].records()
    j = run_tx("STP3200R02", ctx, {"seq": ev["seq"], "book": "ALL"}).datasets["journal"].records()
    assert ev["event_type"] == "RevaluationEvent" and {r["kind_name"] for r in j} == {"평가", "평가 환입"}
    assert {r["source_id"] for r in j} == {DAY.isoformat(), day2.isoformat()}
    # 시산표(STP-3300) 장부 보기: 차감 계정의 반대 잔액은 정상 쪽에 음수로, 당일증감은 그날 차변·대변 합계
    res = run_tx("STP3300R01", ctx, {"day": day2.isoformat(), "book": "B0002"})
    rows = {r["code"]: r for r in res.datasets["main"].records()}
    assert rows["1130"]["d_now"] == d2b and rows["1130"]["d_prev"] == d1b and rows["3110"]["c_now"] == d2b
    assert rows["3120"]["c_now"] == sale.realized and rows["1000"]["level"] == "class"
    assert rows[""]["name"] == "총합계" and rows[""]["d_now"] == rows[""]["c_now"]
    assert res.meta["balanced"] == "예" and res.meta["oci"] == f"{d2b:+,}원"
    assert res.meta["view"] == "장부 보기: B0002 전략적 지분" and rows["1130"]["opens"] == "STP-3301"
    every = {r["code"]: r for r in run_tx("STP3300R01", ctx, {"day": day2.isoformat(), "book": "ALL"}).datasets["main"].records()}
    assert every["1110"]["d_now"] == d2a and every["1130"]["d_now"] == d2b and every["1110"]["opens"] is None
    # 종목별 보조원장(STP-3301) 장부 보기: FVOCI 장부는 1120·1130을 종목으로 나눠 장부 시산표와 맞춰요
    sub = run_tx("STP3301R01", ctx, {"day": day2.isoformat(), "book": "B0002"})
    (row,) = sub.datasets["main"].records()
    assert (row["qty"], row["book_cost"], row["valuation"]) == (3, b.cost, d2b) and row["book"] == "B0002"
    assert sub.meta["tie_1100"] == f"1120 일치 {b.cost:,}" and sub.meta["tie_1110"] == f"1130 일치 {d2b:,}"
    moves = run_tx("STP3301R02", ctx, {"symbol": "005930", "day": day2.isoformat(), "book": "B0002"})
    assert [(m["qty_delta"], m["qty_after"]) for m in moves.datasets["main"].records()] == [(-1, 3), (4, 4)]
    with pytest.raises(Exception, match="장부를 하나"):
        run_tx("STP3301R01", ctx, {"day": day2.isoformat(), "book": "ALL"})


def bal_sum(bl, day):
    return sum(v for (_, code), v in bl.balances(day).items() if code in ("1110", "1130"))


def test_the_approval_screen_shows_each_request_line_split_and_flags_fvoci(team):
    add_instrument(team, SAMSUNG)                 # FVOCI 장부에는 주식만 살 수 있어요
    from ministp.ui.transactions import TxContext, run_tx
    from db.test_ops import CAL, FEES
    _three_books(team)
    with as_("kim"):
        (k,), _ = approval.submit(books(team), DAY, DAY, [Line("005930", BUY, 10, 80_000)], now=NOW,
                                  allocations=[{"B0001": 6, "B0002": 4}])
        (k2,), _ = approval.submit(books(team), DAY, DAY, [Line("005930", BUY, 3, 80_000)], now=NOW,
                                   allocations=[{"B0003": 3}])
    ctx = TxContext(team, CAL, FEES, DAY)
    reqs = {r["request_no"]: r for r in run_tx("STP5100R01", ctx, {"status": "PENDING"}).datasets["main"].records()}
    assert (reqs[k.request_no]["fvoci"], reqs[k2.request_no]["fvoci"]) == ("Y", "N")
    key = f"{DAY:%Y%m%d}-{k.request_no}"
    (ln,) = run_tx("STP5100R04", ctx, {"request_key": key}).datasets["main"].records()
    assert (ln["books"], ln["fvoci"], ln["alloc_spec"], ln["alloc_basis"]) == ("장부 2개", "Y", "B0001=6/B0002=4", "장부 배분")
    split = run_tx("STP5100R05", ctx, {"request_key": key}).datasets["main"].records()
    assert [(r["book_id"], r["purpose"], r["qty"], r["ratio"], r["basis"]) for r in split] == [
        ("B0001", "FVPL", 6, 60.0, "장부 배분"), ("B0002", "FVOCI", 4, 40.0, "장부 배분")]


def test_a_fill_without_a_request_waits_unallocated_until_an_approver_assigns_it(team, broker):
    from ministp import ops
    from ministp.ops import session_for
    from ministp.ui.actions import ActionContext, run_action
    from ministp.ui.transactions import TxContext, run_tx
    from db.test_ops import CAL, FEES
    _three_books(team)
    session = session_for(books(team), broker, DAY)
    cid = session.submit(DAY, "069500", BUY, 5, limit_price=80_000)    # 결재 요청 없이 나간 주문 (요청 줄을 못 찾음)
    no = team.execute("select order_no from oms_order_acks where client_id = %s", (cid,)).fetchone()[0]
    broker.fill(no, 80_000)
    session.sync(DAY)
    (u,) = allocation.unallocated(team, "A0001")
    assert (u.symbol, u.side, u.qty) == ("069500", "BUY", 5)
    assert team.execute("select count(*) from execution_allocations where exec_id = %s", (u.exec_id,)).fetchone() == (0,)
    led = books(team).ledger
    bl = allocation.book_ledger(team, led, "A0001")
    assert bl.positions[allocation.UNALLOCATED]["069500"].qty == 5        # 장부 합 = 계좌는 그대로 (미배분 자리 포함)
    assert sum(p.get("069500").qty for p in bl.positions.values() if p.get("069500")) == led.position("069500").qty
    assert ops._allocation_blocker(books(team), DAY) == "UNALLOCATED"      # 지정 전엔 마감이 막혀요
    ctx = TxContext(team, CAL, FEES, DAY)
    (row,) = run_tx("STP1220R03", ctx, {}).datasets["main"].records()
    assert (row["exec_no"], row["qty"], row["suggest"], row["suggest_spec"], row["suggest_basis"]) == ("E0001-01", 5, "기본 장부", "B0001=5", "기본 장부")
    with as_("lee"):                                                      # 작성만 있는 사람은 못 해요
        with pytest.raises(ApprovalError, match="승인 권한이 없어요"):
            allocation.assign_execution(team, led, "A0001", u.exec_id, "정정", DAY)
    with as_("kim"):
        with pytest.raises(AllocationError, match="사유"):
            allocation.assign_execution(team, led, "A0001", u.exec_id, " ", DAY)
        msg = run_action("STP1220U01", ActionContext(team, CAL, FEES, DAY),       # 장부는 고르지 않고 규칙대로만
                         {"exec_id": u.exec_id, "reason": "요청 없이 나간 주문"})
        assert "B0001 5주" in msg
        with pytest.raises(AllocationError, match="이미 장부를 확정"):
            allocation.assign_execution(team, led, "A0001", u.exec_id, "다시", DAY)
    rows = team.execute("select book_id, qty, commission, assigned_by, assign_reason, request_no from execution_allocations"
                        " where exec_id = %s order by book_id", (u.exec_id,)).fetchall()
    assert [(r[0], r[1], r[3], r[5]) for r in rows] == [("B0001", 5, "kim", None)]
    assert sum(r[2] for r in rows) == led.execution_result(u.exec_id).commission
    assert allocation.unallocated(team, "A0001") == [] and ops._allocation_blocker(books(team), DAY) is None
    bl = allocation.book_ledger(team, books(team).ledger, "A0001")
    assert allocation.UNALLOCATED not in bl.books
    assert bl.positions["B0001"]["069500"].qty == books(team).ledger.position("069500").qty     # 기본 장부에 전부
    fills = run_tx("STP1220R01", ctx, {"date_from": DAY.isoformat(), "date_to": DAY.isoformat()}).datasets["main"].records()
    assert {r["basis"] for r in fills if r["exec_id"] == u.exec_id} == {"확정 kim · 요청 없이 나간 주문"}

    def unmatched(side, qty):
        cid = session_for(books(team), broker, DAY).submit(DAY, "069500", side, qty, limit_price=80_000)
        no = team.execute("select order_no from oms_order_acks where client_id = %s", (cid,)).fetchone()[0]
        broker.fill(no, 80_000)
        session_for(books(team), broker, DAY).sync(DAY)
        return allocation.unallocated(team, "A0001")[-1]

    def confirm(x):
        with as_("kim"):
            return allocation.assign_execution(team, books(team).ledger, "A0001", x.exec_id, "요청 없음", DAY)
    with as_("kim"):
        allocation.add_ratio(team, "A0001", "기본 운용", allocation.parse_ratio("B0001=60/B0003=40"), make_default=True)
    x = unmatched(BUY, 10)
    assert allocation.rule_split(team, books(team).ledger, "A0001", x)[1] == "기본 비율표 기본 운용"
    (two,) = run_tx("STP1220R03", ctx, {}).datasets["main"].records()     # 칸에는 요약만, 장부별 수량은 작은 창
    assert (two["suggest"], two["suggest_spec"]) == ("장부 2개", "B0001=6/B0003=4")
    assert [r[1] for r in two["suggest_parts"]["rows"]] == ["6", "4"] and two["order_seq"].startswith("S")
    assert confirm(x) == {"B0001": 6, "B0003": 4}
    with as_("kim"):                                                      # 기본 비율표에 FVOCI가 있으면 기본 장부로
        allocation.add_ratio(team, "A0001", "전략 포함", allocation.parse_ratio("B0001=50/B0002=50"), make_default=True)
    x = unmatched(BUY, 4)
    split, why = allocation.rule_split(team, books(team).ledger, "A0001", x)
    assert split == {"B0001": 4} and "FVOCI" in why                        # 체결 뒤에는 FVOCI로 보내지 않아요
    confirm(x)
    x = unmatched(SELL, 6)                                                # 매도: FVOCI 아닌 장부의 보유 비율 (16:4)
    assert confirm(x) == {"B0001": 5, "B0003": 1}
    assert team.execute("select count(*) from audit_log where action = 'FILL_ASSIGN'").fetchone() == (4,)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        team.execute("delete from unallocated_executions")


def test_the_day_close_checks_the_books_against_the_account(team, broker, monkeypatch):
    """R-120 (12/2 사용자 '5번'): 배분 계좌는 미배분 체결 0건, 계좌 보유 = 장부 보유 합이어야 마감해요.
    같은 점검이 마감 점검(STP-2400)의 '장부 배분' 단계와 장부 대사(STP-2120)에 보여요."""
    from ministp import ops
    from ministp.ops import session_for
    from ministp.ui.transactions import TxContext, run_tx
    from db.test_ops import CAL, FEES
    _three_books(team)
    ctx = TxContext(team, CAL, FEES, DAY)

    def step():
        rows = run_tx("STP2400R02", ctx, {"date": DAY.isoformat()}).datasets["main"].records()
        names = [r["step"] for r in rows]
        assert names.index("장부 배분") == names.index("증권사 대사") + 1
        return next(r for r in rows if r["step"] == "장부 배분")

    session = session_for(books(team), broker, DAY)
    cid = session.submit(DAY, "069500", BUY, 5, limit_price=80_000)       # 요청 없이 나간 주문 → 미배분
    no = team.execute("select order_no from oms_order_acks where client_id = %s", (cid,)).fetchone()[0]
    broker.fill(no, 80_000)
    session.sync(DAY)
    (u,) = allocation.unallocated(team, "A0001")
    assert allocation.close_blocker(team, books(team).ledger, "A0001", DAY) == "UNALLOCATED"
    assert step()["state"] == "대기" and "미배분 체결 1건" in step()["detail"]
    with as_("kim"):
        allocation.assign_execution(team, books(team).ledger, "A0001", u.exec_id, "요청 없음", DAY)
    assert allocation.close_blocker(team, books(team).ledger, "A0001", DAY) is None
    s = step()
    assert s["state"] == "완료" and "1종목 모두 계좌 = 장부 합" in s["detail"] and "1건은 규칙대로 확정" in s["detail"]
    (tie,) = allocation.book_tie(books(team).ledger, allocation.book_ledger(team, books(team).ledger, "A0001"))
    assert tie.account_qty == tie.books_qty == books(team).ledger.position("069500").qty and tie.ok

    real = allocation.book_ledger                                          # 장부 쪽이 1주 모자라면 (프로그램 오류를 흉내)
    def short(*a, **k):
        bl = real(*a, **k)
        bl.positions["B0001"]["069500"].qty -= 1
        return bl
    monkeypatch.setattr(allocation, "book_ledger", short)
    assert ops._allocation_blocker(books(team), DAY) == "BOOK_TIE"
    assert "STP-2120" in ops.CLOSE_BLOCKER_TEXT["BOOK_TIE"]
    s = step()
    assert s["state"] == "확인 필요" and "1종목에서 맞지 않아요: 069500" in s["detail"]
    (row,) = run_tx("STP2120R01", ctx, {}).datasets["main"].records()
    assert (row["qty_diff"], row["result"], row["ok"]) == (-1, "수량 불일치", False)


def _trade(team, broker, side, qty, price, alloc, symbol="069500"):
    from ministp.ops import session_for
    with as_("kim"):
        approval.submit(books(team), DAY, DAY, [Line(symbol, side, qty, price)], self_approve=True, now=NOW,
                        allocations=[alloc])
    session = session_for(books(team), broker, DAY)
    (sent,) = approval.send_approved(books(team), session, DAY, now=NOW)
    no = team.execute("select order_no from oms_order_acks where client_id = %s", (sent.client_id,)).fetchone()[0]
    broker.fill(no, price)
    session.sync(DAY)
    return next(e for e in reversed(books(team).ledger.events) if getattr(e, "exec_id", None)).exec_id


def test_an_allocation_fix_moves_a_book_share_only_after_someone_else_approves_it(team, broker, capsys, monkeypatch):
    """R-120 (12/2 사용자 '4번'): 배분 정정은 마감 전에만, 사유와 함께 요청하고 요청한 사람이 아닌 승인 권한자가 승인해야
    장부에 반영돼요. FVOCI 장부로는 옮기지 못하고, 결정 전엔 그날 마감이 막혀요."""
    from ministp import ops
    from ministp.ui.actions import ActionContext, run_action
    from ministp.ui.transactions import TxContext, run_tx
    from db.test_ops import CAL, FEES
    _three_books(team)
    x = _trade(team, broker, BUY, 10, 80_000, {"B0001": 6, "B0003": 4})
    led = lambda: books(team).ledger      # noqa: E731
    bl0 = allocation.book_ledger(team, led(), "A0001")
    held0 = {b: bl0.positions[b]["069500"].qty for b in ("B0001", "B0003")}

    with as_("lee"):                                          # 작성 권한으로 요청
        f = allocation.request_fix(team, led(), "A0001", x, "B0001", "B0003", 2, "자금 출처를 잘못 골랐음", DAY)
    assert (f.label, f.status, f.requested_by) == ("F0001", "PENDING", "lee")
    assert allocation.close_blocker(team, led(), "A0001", DAY) == "FIX_PENDING"
    assert "STP-1220" in ops.CLOSE_BLOCKER_TEXT["FIX_PENDING"]
    bl = allocation.book_ledger(team, led(), "A0001")
    assert bl.positions["B0001"]["069500"].qty == held0["B0001"]        # 승인 전에는 그대로
    with as_("lee"):
        with pytest.raises(ApprovalError, match="승인 권한이 없어요"):
            allocation.decide_fix(team, led(), "A0001", DAY, 1, True, None, DAY)
    with as_("lee"):                                          # 이미 기다리는 2주를 빼면 4주까지만
        with pytest.raises(AllocationError, match="승인을 기다리는 정정 2주 제외"):
            allocation.request_fix(team, led(), "A0001", x, "B0001", "B0003", 5, "더", DAY)
        with pytest.raises(AllocationError, match="FVOCI"):
            allocation.request_fix(team, led(), "A0001", x, "B0001", "B0002", 1, "전략으로", DAY)
        with pytest.raises(AllocationError, match="사유"):
            allocation.request_fix(team, led(), "A0001", x, "B0001", "B0003", 1, " ", DAY)
    with as_("kim"):
        done = allocation.decide_fix(team, led(), "A0001", DAY, 1, True, "확인함", DAY)
    assert (done.status, done.decided_by) == ("APPROVED", "kim")
    bl = allocation.book_ledger(team, led(), "A0001")
    assert {b: bl.positions[b]["069500"].qty for b in ("B0001", "B0003")} == {
        "B0001": held0["B0001"] - 2, "B0003": held0["B0003"] + 2}
    mine = [f for f in bl.fills if f.exec_id == x]
    assert {f.book_id: f.qty for f in mine} == {"B0001": 4, "B0003": 6} and {f.fixed for f in mine} == {"F0001"}
    r = led().execution_result(x)
    assert sum(f.commission for f in mine) == r.commission                      # 수수료는 바뀐 수량 비율로 다시 나눠요
    assert allocation.close_blocker(team, led(), "A0001", DAY) is None
    ctx = TxContext(team, CAL, FEES, DAY)
    fills = run_tx("STP1220R01", ctx, {"date_from": DAY.isoformat(), "date_to": DAY.isoformat()}).datasets["main"].records()
    assert {r["basis"] for r in fills if r["exec_id"] == x} == {"장부 배분 · 정정 F0001"}

    with as_("kim"):                                          # 요청한 사람은 승인하지 못해요 (반려는 할 수 있어요)
        f2 = allocation.request_fix(team, led(), "A0001", x, "B0003", "B0001", 1, "되돌림", DAY)
        with pytest.raises(AllocationError, match="요청한 사람이 아닌"):
            allocation.decide_fix(team, led(), "A0001", DAY, f2.fix_no, True, None, DAY)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):               # DB도 막아요
        with team.transaction():
            team.execute("insert into allocation_fix_decisions (fix_date, fix_no, decision, decided_by)"
                         " values (%s, %s, 'APPROVED', 'kim')", (DAY, f2.fix_no))
    with pytest.raises(psycopg.errors.CheckViolation):
        with team.transaction():
            team.execute("insert into allocation_fixes (fix_date, fix_no, account_id, exec_id, trade_date, from_book,"
                         " to_book, qty, reason, requested_by) values (%s, 99, 'A0001', %s, %s, 'B0001', 'B0002', 1,"
                         " '직접', 'kim')", (DAY, x, DAY))
    with as_("park"):
        with pytest.raises(AllocationError, match="반려 사유"):
            allocation.decide_fix(team, led(), "A0001", DAY, f2.fix_no, False, "", DAY)
        assert allocation.decide_fix(team, led(), "A0001", DAY, f2.fix_no, False, "필요 없음", DAY).status == "REJECTED"
        with pytest.raises(AllocationError, match="이미 반려"):
            allocation.decide_fix(team, led(), "A0001", DAY, f2.fix_no, True, None, DAY)

    _trade(team, broker, SELL, 5, 81_000, {"B0003": 5})      # B0003이 6주 중 5주를 팔면, 산 몫을 3주 빼는 정정은 안 돼요
    with as_("lee"):
        with pytest.raises(AllocationError, match="판 수량보다 적게"):
            allocation.request_fix(team, led(), "A0001", x, "B0003", "B0001", 3, "되돌림", DAY)
        act = ActionContext(team, CAL, FEES, DAY)                # 화면: 요청 → 다른 사람이 승인
        msg = run_action("STP1220U02", act, {"exec_id": x, "from_book": "B0003", "to_book": "B0001", "qty": 1,
                                             "reason": "1주만"})
        assert "F0003" in msg
    rows = run_tx("STP1220R04", ctx, {}).datasets["main"].records()
    assert [(r["fix_label"], r["status"]) for r in rows] == [("F0003", "PENDING"), ("F0002", "REJECTED"), ("F0001", "APPROVED")]
    assert rows[0]["exec_no"].startswith("E") and rows[0]["from_name"] == "단기 운용"
    assert [r["book_id"] for r in run_tx("STP1220R05", ctx, {}).datasets["main"].records()] == ["B0001", "B0003"]
    with as_("park"):
        assert "승인했어요" in run_action("STP1220U03", act, {"fix_date": DAY.isoformat(), "fix_no": 3})
    assert team.execute("select action, count(*) from audit_log where action like 'FIX_%' group by 1 order by 1"
                        ).fetchall() == [("FIX_APPROVE", 2), ("FIX_REJECT", 1), ("FIX_REQUEST", 3)]
    (tie,) = allocation.book_tie(led(), allocation.book_ledger(team, led(), "A0001"))
    assert tie.ok and tie.unexplained == 0
    assert tie.books_cost != tie.account_cost and tie.result == "일치 (장부별 평단 차이는 실현손익으로)"

    import datetime as dt
    from ministp import __main__ as cli
    env, noon = {"MINISTP_DATABASE_URL": URL}, (lambda: dt.datetime(2026, 11, 20, 12, 0))
    from ministp import audit
    capsys.readouterr()
    monkeypatch.setattr(audit, "os_user", lambda: "lee")                    # 명령은 PC 로그인 이름으로
    assert cli.run(["book", "fix", x, "B0001", "B0003", "1", "--reason", "명령으로"], environ=env, now=noon) == 0
    assert "배분 정정 요청: 2026-11-20 F0004 B0001 → B0003 1주" in capsys.readouterr().out
    monkeypatch.setattr(audit, "os_user", lambda: "park")
    with pytest.raises(SystemExit):                                         # 반려는 사유 없이는 안 돼요
        cli.run(["book", "fix-reject", DAY.isoformat(), "F0004"], environ=env, now=noon)
    assert cli.run(["book", "fix-reject", DAY.isoformat(), "F0004", "--reason", "중복"], environ=env, now=noon) == 0
    assert "배분 정정 F0004 반려" in capsys.readouterr().out
    assert cli.run(["book", "fixes"], environ=env) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("2026-11-20 F0001 승인") and "park 중복" in out[-1]
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        team.execute("delete from allocation_fixes")


def test_a_fill_without_a_request_on_an_account_without_books_still_goes_to_the_default_book(team, broker):
    from ministp.ops import session_for
    session = session_for(books(team), broker, DAY)
    cid = session.submit(DAY, "069500", BUY, 2, limit_price=80_000)
    no = team.execute("select order_no from oms_order_acks where client_id = %s", (cid,)).fetchone()[0]
    broker.fill(no, 80_000)
    session.sync(DAY)
    assert allocation.unallocated(team, "A0001") == []
    assert team.execute("select book_id, qty from execution_allocations").fetchall() == [("B0001", 2)]


def test_the_erp_journal_of_a_book_account_is_the_book_journal_with_fvoci_accounts(team, broker):
    """12/2 사용자 결정: 장부 배분 계좌의 ERP 공식 전표는 장부 단위. FVOCI 장부는 1120·1130·3110·3120,
    줄마다 장부·장부명·보유 목적이 ERP 관리항목으로 붙고, 모든 장부 전표가 분개 모형(JT-2201·2202·2203·4201·4202·7201·7202 포함)에 맞아요."""
    add_instrument(team, SAMSUNG)                 # FVOCI 장부에는 주식만 살 수 있어요
    import datetime as dt
    from ministp import erp
    from ministp.journal_templates import REVERSALS, fitting
    from ministp.ops import session_for
    books_on(team)
    allocation.add_book(team, "A0001", "FVOCI", "전략적 지분", opened_on=DAY)            # B0002
    with as_("kim"):
        approval.submit(books(team), DAY, DAY, [Line("005930", BUY, 10, 80_000)], self_approve=True, now=NOW,
                        allocations=[{"B0001": 6, "B0002": 4}])
    session = session_for(books(team), broker, DAY)
    (sent,) = approval.send_approved(books(team), session, DAY, now=NOW)
    no = team.execute("select order_no from oms_order_acks where client_id = %s", (sent.client_id,)).fetchone()[0]
    broker.fill(no, 80_000)
    session.sync(DAY)
    with as_("kim"):
        approval.submit(books(team), DAY, DAY, [Line("005930", SELL, 1, 83_000)], self_approve=True, now=NOW,
                        allocations=[{"B0002": 1}])
    (sold,) = approval.send_approved(books(team), session, DAY, now=NOW)
    no = team.execute("select order_no from oms_order_acks where client_id = %s", (sold.client_id,)).fetchone()[0]
    broker.fill(no, 83_000)
    session.sync(DAY)
    day2 = DAY + dt.timedelta(days=3)
    led = books(team).ledger
    led.revalue(DAY, {"005930": 81_000, "069500": 80_540})      # 기초 069500 1주는 평가손익 0
    led.revalue(day2, {"005930": 79_000, "069500": 80_540})

    bl = allocation.book_ledger(team, books(team).ledger, "A0001")
    for e in bl.entries:                    # 장부 전표는 모두 분개 모형에 맞아요 (평가 환입은 되돌리는 모형)
        assert e.kind == "VALUATION_REVERSAL" or fitting(e.kind, [(ln.code, ln.debit > 0) for ln in e.lines]), e
    assert {t.code for e in bl.entries if e.book_id == "B0002" and e.kind != "VALUATION_REVERSAL"
            for t in fitting(e.kind, [(ln.code, ln.debit > 0) for ln in e.lines])} >= {"JT-2201", "JT-2202", "JT-4201", "JT-4202"}
    # FVOCI 처분 전표(JT-2202)에는 매도 수수료·거래세가 당기손익으로 (2026-12-05), 이익잉여금에는 체결금액 − 장부금액만
    (sale,) = [f for f in bl.fills if f.side == "SELL"]
    (sell,) = [e for e in bl.entries if e.kind == "EXECUTION" and e.source_id == sale.exec_id]
    by_code = {ln.code: ln for ln in sell.lines if ln.code in ("5030", "5040", "3120")}
    assert (by_code["5030"].debit, by_code["5040"].debit, by_code["3120"].credit) == (
        sale.commission, sale.taxes, 83_000 - sale.cost_of_sale) and sale.taxes > 0

    ledger_of = lambda a: books(team).ledger            # noqa: E731
    with pytest.raises(erp.ErpError, match="원장을 불러오지 못했어요"):
        erp.export(team, None, DAY, day2, "entry", "A0001")
    with pytest.raises(erp.ErpError, match="일 마감한 날의 것만 내보내요"):      # 장부 전표는 마감한 날만 (v1.79)
        erp.export(team, None, DAY, day2, "entry", "A0001", ledger_of=ledger_of)
    led = books(team).ledger
    led.settle_due(day2)
    led.nav(day2, {"005930": 79_000, "069500": 80_540})
    led.close_day(day2)
    result = erp.export(team, None, DAY, day2, "entry", "A0001", ledger_of=ledger_of)
    team.rollback()
    codes = {ln.ministp_accounts for ln in result.lines}
    assert {"1120", "1130", "3110", "3120"} <= codes and result.debit == result.credit
    assert {(ln.book_id, ln.purpose) for ln in result.lines if ln.ministp_accounts in ("1120", "1130", "3110", "3120")} \
        == {("B0002", "FVOCI")}
    assert {ln.book_id for ln in result.lines if ln.ministp_accounts == "1100"} == {"B0001"}
    rev = [ln for ln in result.lines if ln.reverses and ln.book_id == "B0002"]
    assert rev and all(r.reverses.startswith("MSTP-") for r in rev)    # 평가 환입은 그 장부의 직전 평가 전표를 가리켜요
    head = erp.render_csv(result).decode("utf-8-sig").splitlines()[0].split(",")
    assert head[-3:] == ["장부", "장부명", "보유목적"]


def test_the_basket_splits_each_book_amount_and_hands_the_books_to_the_book_order_screen(team):
    """바스켓 장부 금액 (R-120, R-97): 장부마다 금액을 나눠 수량을 내리고, 주문 줄에 장부별 수량을 실어 1230으로."""
    from ministp.ui.transactions import TxContext, TxError, run_tx
    from db.test_ops import CAL, FEES
    from ministp.ops import _snapshot
    from ministp.quotes import KIND
    _snapshot(team, DAY, KIND, {"at": NOW.isoformat(), "prices": {"069500": 80_000}})   # 장중 현재가
    ctx = TxContext(team, CAL, FEES, DAY)
    plain = run_tx("STP1310R02", ctx, {"amount": 1_000_000, "basket": "069500:100", "books": "B0001=500000"})
    assert plain.meta["books"] is None and plain.datasets["main"].records()[0]["books"] == ""   # 배분 N: 장부 금액은 안 봐요
    _three_books(team)
    plan = run_tx("STP1310R02", ctx, {"amount": 1, "basket": "069500:100", "books": "B0001=600000/B0003=250000/B0002=150000"})
    ln = plan.datasets["main"].records()[0]
    assert plan.meta["books"] == "직접 입력 3개"
    assert plan.datasets["summary"].records()[0]["total_amount"] == 1_000_000
    parts = ln["book_parts"]
    assert [r[0][1] for r in parts["rows"]] == ["B0001", "B0003", "B0002 · FVOCI"] and ln["books"] == "장부 3개"
    qtys = [int(r[2]) for r in parts["rows"]]
    assert sum(qtys) == ln["qty"] and parts["foot"][2] == f"{ln['qty']:,}"
    assert ln["line"] == f"069500:BUY:{ln['qty']}:{ln['order_price']}:B0001={qtys[0]}/B0003={qtys[1]}/B0002={qtys[2]}:BK"
    got = run_tx("STP1230R01", ctx, {"lines": "N1:" + ln["line"]}).datasets["main"].records()[0]
    assert got["alloc_spec"] == f"B0001={qtys[0]}/B0003={qtys[1]}/B0002={qtys[2]}"   # 1230이 그대로 받아요
    with pytest.raises(TxError, match="장부가 아니에요"):
        run_tx("STP1310R02", ctx, {"amount": 1, "basket": "069500:100", "books": "B0009=100000"})
    books_ = run_tx("STP1310R03", ctx, {"amount": 1_000_000}).datasets["main"].records()
    assert [b["book_id"] for b in books_] == ["B0001", "B0002", "B0003"] and not any(b["default_amount"] for b in books_)
    with as_("kim"):
        allocation.add_ratio(team, "A0001", "기본 운용", {"B0001": 60, "B0003": 40}, make_default=True)
    filled = {b["book_id"]: b["default_amount"] for b in run_tx("STP1310R03", ctx, {"amount": 1_000_000}).datasets["main"].records()}
    assert filled == {"B0001": 600_000, "B0002": None, "B0003": 400_000}         # 기본 비율표로 채우기
    by_ratio = run_tx("STP1310R02", ctx, {"amount": 1_000_000, "basket": "069500:100"})
    assert by_ratio.meta["books"] == "기본 비율표 P0001"                # 비우면 매수는 기본 비율표로 나눠요
    assert [r[0][1] for r in by_ratio.datasets["main"].records()[0]["book_parts"]["rows"]] == ["B0001", "B0003"]
    sell = run_tx("STP1310R02", ctx, {"amount": 1, "side": "SELL", "basket": "069500:100",
                                      "books": "B0003=1000000"}).datasets["main"].records()[0]
    assert "장부가 가진 수량보다" in sell["check_text"] and not sell["ok"]          # B0003은 이 종목이 없어요
    assert sell["book_parts"]["head"][-1] == "팔 수 있는 수량"


def test_a_dividend_is_split_by_each_book_settled_holding_on_the_record_date(team, broker):
    """12/2 '6번': 배당은 배당기준일에 장부마다 결제된 보유(R-58) 비율로 나눠요. 세전 금액·원천징수도 같은 비율, FVOCI 장부도
    배당은 당기손익(주식이라 배당금수익 4030, ETF면 분배금수익 4050). 장부 전표 합이 계좌 전표와 같고, ERP 공식 전표에서 입출금은 기록할 때 남긴 장부(고르지 않으면 기본 장부, v1.84)의 줄."""
    add_instrument(team, SAMSUNG)                 # FVOCI 장부에는 주식만 살 수 있어요
    import datetime as dt
    from ministp import erp, rights
    from ministp.journal_templates import fitting
    books_on(team)
    allocation.add_book(team, "A0001", "FVOCI", "전략적 지분", opened_on=DAY)            # B0002
    _trade(team, broker, BUY, 10, 80_000, {"B0001": 6, "B0002": 4}, "005930")
    _trade(team, broker, SELL, 1, 81_000, {"B0002": 1}, "005930")
    led = books(team).ledger
    buy = next(e for e in led.events if getattr(e, "exec_id", None))
    record = led.execution_result(buy.exec_id).settle_date             # 매수가 결제된 날이 기준일
    a = rights.add_dividend(team, "005930", record, record + dt.timedelta(days=7), 450)
    qty = led.settled_qty("005930", record)
    accrue_on = record + dt.timedelta(days=1)
    led.accrue_dividend(accrue_on, a.action_id, "005930", qty, qty * 450)
    led.deposit(accrue_on, 1_000_000)

    bl = allocation.book_ledger(team, books(team).ledger, "A0001")
    want = {"B0001": qty - 3, "B0002": 3}                               # B0002는 4주 사서 1주 팔았어요
    assert {b: bl.settled(b, "005930", record) for b in want} == want
    acc = {e.book_id: e for e in bl.entries if e.kind == "DIVIDEND_ACCRUAL"}
    assert {b: e.lines for b, e in acc.items()} == {
        b: (allocation.BookLine("1030", debit=q * 450), allocation.BookLine("4030", credit=q * 450)) for b, q in want.items()}
    assert bl.dividends == {b: q * 450 for b, q in want.items()}

    led.pay_dividend(record + dt.timedelta(days=7), a.action_id, "005930", qty * 450 + 1, 69)   # 1원 더, 세금 69원
    bl = allocation.book_ledger(team, books(team).ledger, "A0001")
    paid = [e for e in bl.entries if e.kind == "DIVIDEND"]
    assert sum(ln.debit for e in paid for ln in e.lines if ln.code == "1040") == 69
    assert sum(ln.debit - ln.credit for e in paid for ln in e.lines if ln.code == "1010") == qty * 450 + 1 - 69
    assert sum(bl.dividends.values()) == qty * 450 + 1
    for e in bl.entries:                    # 분배금수익 4050은 계좌 전표처럼 배당 모형(JT-6001~6003)의 4030 자리
        lines = [("4030" if ln.code == "4050" else ln.code, ln.debit > 0) for ln in e.lines]
        assert e.kind == "VALUATION_REVERSAL" or fitting(e.kind, lines), e
    bal = bl.balances()
    assert sum(v for (b, c), v in bal.items() if c == "1030") == 0     # 미수배당금은 지급으로 다 지워져요

    last = record + dt.timedelta(days=7)                               # 장부 전표는 마감한 날만 내보내요 (v1.79)
    led = books(team).ledger
    led.settle_due(last)
    led.nav(last, {"005930": 80_000, "069500": 80_540})
    led.close_day(last)
    result = erp.export(team, None, DAY, last, "entry", "A0001", ledger_of=lambda x: books(team).ledger)
    team.rollback()
    assert result.debit == result.credit
    dep = [ln for ln in result.lines if ln.debit == 1_000_000]
    assert dep and all(ln.book_id == "B0001" for ln in dep)             # 입금은 장부를 고르지 않아 기본 장부 (v1.84)
    assert {ln.book_id for ln in result.lines if ln.ministp_accounts == "4030"} == {"B0001", "B0002"}


def test_a_book_that_sold_on_the_record_date_still_gets_its_dividend_like_the_account(team, broker):
    """12/12 코어 재점검 결함 C (v1.119): 장부별 '결제된 보유'도 계좌(R-58)처럼 매도를 결제일부터 빼요. 기준일에 판 주식은
    아직 결제 전이라 배당을 받으니, 판 장부도 그 몫을 받아요(전에는 판 장부 0, 다른 장부가 전부). 장부 합 = 계좌 권리 수량."""
    import datetime as dt
    from ministp import rights
    from ministp.ops import session_for
    add_instrument(team, SAMSUNG)
    books_on(team)
    allocation.add_book(team, "A0001", "FVPL", "신사업부", opened_on=DAY)               # B0002
    _trade(team, broker, BUY, 10, 80_000, {"B0001": 5, "B0002": 5}, "005930")
    led = books(team).ledger
    buy = next(e for e in led.events if getattr(e, "exec_id", None))
    record = led.execution_result(buy.exec_id).settle_date             # 매수가 결제된 날이 기준일
    led.settle_due(record)
    broker.set_day(record)
    broker.orders.setdefault(record, {})
    now = dt.datetime.combine(record, NOW.time())
    with as_("kim"):                                                    # 기준일에 B0002가 다 팔아요 (결제는 그 뒤)
        approval.submit(books(team), record, record, [Line("005930", SELL, 5, 81_000)], self_approve=True,
                        now=now, allocations=[{"B0002": 5}])
    session = session_for(books(team), broker, record)
    (sent,) = approval.send_approved(books(team), session, record, now=now)
    no = team.execute("select order_no from oms_order_acks where client_id = %s", (sent.client_id,)).fetchone()[0]
    broker.fill(no, 81_000)
    session.sync(record)

    led = books(team).ledger
    sell = next(e for e in reversed(led.events) if getattr(e, "exec_id", None))
    assert led.execution_result(sell.exec_id).settle_date > record
    qty = led.settled_qty("005930", record)                             # 계좌: 기준일에 판 5주도 받아요
    bl = allocation.book_ledger(team, led, "A0001")
    shares = bl.dividend_shares("005930", record)
    assert shares["B0002"] == 5 and sum(shares.values()) == qty
    assert bl.positions["B0002"]["005930"].qty == 0                     # 매매일 기준 보유는 0주
    after = led.execution_result(sell.exec_id).settle_date
    assert bl.settled("B0002", "005930", after) == 0                    # 결제일부터 빠져요

    a = rights.add_dividend(team, "005930", record, record + dt.timedelta(days=7), 1000)
    led.accrue_dividend(record + dt.timedelta(days=1), a.action_id, "005930", qty, qty * 1000)
    bl = allocation.book_ledger(team, books(team).ledger, "A0001")
    assert bl.dividends["B0002"] == 5 * 1000
    assert sum(bl.dividends.values()) == qty * 1000


def test_a_sell_line_without_books_takes_the_non_fvoci_books_by_their_holding(team, broker):
    """12/2 '9번': 장부를 비운 매도 줄은 FVOCI 아닌 장부들의 (보유 − 결재 중인 매도) 비율로 나눠요. FVOCI 장부 처분은
    장부를 직접 적어야 하고, FVOCI 아닌 장부 몫이 모자라면 요청을 받지 않아요. 1230 줄 보기도 같은 규칙을 보여요."""
    add_instrument(team, SAMSUNG)                 # FVOCI 장부에는 주식만 살 수 있어요
    from ministp.ui.transactions import TxContext, run_tx
    from db.test_ops import CAL, FEES
    _three_books(team)
    _trade(team, broker, BUY, 10, 80_000, {"B0001": 3, "B0002": 4, "B0003": 3}, "005930")
    held = allocation.book_ledger(team, books(team).ledger, "A0001")
    b1 = held.positions["B0001"]["005930"].qty                          # 기초 보유 + 3
    with as_("kim"):
        (s,), _ = approval.submit(books(team), DAY, DAY, [Line("005930", SELL, 4, 80_000)], now=NOW)
    assert allocation.line_books(team, s.trade_date, s.request_no) == {
        1: {b: q for b, q in allocation.split_by(4, {"B0001": b1, "B0003": 3}).items() if q}}
    left = b1 + 3 - 4                                                   # FVOCI 아닌 장부에 남은 팔 수 있는 수량
    with as_("kim"):
        with pytest.raises(AllocationError, match=f"FVOCI 아닌 장부가 팔 수 있는 005930은 {left}주예요. FVOCI 장부"):
            approval.submit(books(team), DAY, DAY, [Line("005930", SELL, left + 1, 80_000)], now=NOW)
        (f,), _ = approval.submit(books(team), DAY, DAY, [Line("005930", SELL, 2, 80_000)], now=NOW,
                                  allocations=[{"B0002": 2}])                      # FVOCI는 직접 적으면 돼요
    assert allocation.line_books(team, f.trade_date, f.request_no) == {1: {"B0002": 2}}

    ctx = TxContext(team, CAL, FEES, DAY)
    rows = run_tx("STP1230R04", ctx,
                  {"side": "SELL", "symbol": "005930", "qty": 1}).datasets["main"].records()
    assert sum(r["qty"] for r in rows) == 1 and all(r["purpose"] != "FVOCI" for r in rows)
    assert "FVOCI 아닌" in rows[0]["note"]
    mine = {b.book_id: b for b in allocation.books(team, account_id="A0001")}
    with pytest.raises(AllocationError, match="FVOCI 장부\\(B0002\\)만 가지고 있어요"):
        allocation.sell_rule(mine, {"B0002": 2}, "005930", 1)
    assert allocation.sell_rule(mine, {}, "005930", 1) == ({}, "")


def test_a_book_share_left_short_says_why():
    """12/2 '10번': 덜 찬 장부 몫의 상태와 까닭."""
    import datetime as dt
    from ministp.ui.transactions import _line_state
    d = dt.date(2026, 11, 20)
    assert _line_state(5, 5, "SENT", ("ACCEPTED", False), d, d) == (None, "완료", "")
    assert _line_state(5, 2, "SENT", ("ACCEPTED", False), d, d) == (3, "체결 중", "")
    assert _line_state(5, 2, "SENT", ("ACCEPTED", True), d, d) == (3, "부족 확정", "주문 취소")
    assert _line_state(5, 0, "SENT", ("REJECTED", False), d, d) == (5, "부족 확정", "증권사 거부")
    assert _line_state(5, 0, "PENDING", None, d, d) == (5, "전송 전", "")
    assert _line_state(5, 0, "PENDING", None, d, d + dt.timedelta(1)) == (5, "나가지 않음", "장 종료")
    assert _line_state(5, 0, "REJECTED", None, d, d) == (5, "나가지 않음", "반려")


def test_the_evidence_shows_the_split_was_fixed_before_the_first_fill(team, broker):
    """12/2 '13번' 배분 증빙(STP-1220 주문지별 배분 탭, 12/3 STP-1221에서 옮김): 고정 시각(결재 요청) ≤ 첫 체결 기록 시각이면 '체결 전 고정'. 줄별 장부·근거
    비율표(그때 구성), 승인자, 체결의 장부별 몫과 기록 시각, 승인된 배분 정정."""
    add_instrument(team, SAMSUNG)                 # FVOCI 장부에는 주식만 살 수 있어요
    from ministp.ops import session_for
    from ministp.ui.transactions import TxContext, run_tx
    from db.test_ops import CAL, FEES
    _three_books(team)
    with as_("kim"):
        allocation.add_ratio(team, "A0001", "운용", allocation.parse_ratio("B0001=60/B0003=40"), make_default=True)
        (r1,), _ = approval.submit(books(team), DAY, DAY, [Line("005930", BUY, 5, 80_000)], self_approve=True, now=NOW)
        (r2,), _ = approval.submit(books(team), DAY, DAY, [Line("005930", BUY, 4, 80_000)], self_approve=True, now=NOW,
                                   allocations=[{"B0002": 4}])
    session = session_for(books(team), broker, DAY)
    for sent in approval.send_approved(books(team), session, DAY, now=NOW):
        no = team.execute("select order_no from oms_order_acks where client_id = %s", (sent.client_id,)).fetchone()[0]
        broker.fill(no, 80_000)
    session.sync(DAY)
    ctx = TxContext(team, CAL, FEES, DAY)
    one = run_tx("STP1220R07", ctx, {"request_key": f"{DAY:%Y%m%d}-{r1.request_no}"})
    (head,) = one.datasets["head"].records()
    assert head["verdict"].startswith("체결 전 고정") and head["approved_by"] == "kim" and head["has_fvoci"] is False
    assert head["fixed_at"] <= head["first_fill_at"] and head["request_label"] == "R0001"
    lines = one.datasets["lines"].records()
    assert [(r["book_id"], r["spec_qty"], r["filled_qty"]) for r in lines] == [("B0001", 3, 3), ("B0003", 2, 2)]
    assert {r["basis"] for r in lines} == {"비율표 P0001 운용"} and lines[0]["ratio_text"] == "기본 장부 60% · 단기 운용 40%"
    assert sorted((r["book_id"], r["qty"]) for r in one.datasets["fills"].records()) == [("B0001", 3), ("B0003", 2)]
    assert all(r["recorded_at"] and r["exec_no"].startswith("E") for r in one.datasets["fills"].records())
    two = run_tx("STP1220R07", ctx, {"request_key": f"{DAY:%Y%m%d}-{r2.request_no}"})
    (head,) = two.datasets["head"].records()
    assert head["has_fvoci"] is True and [r["basis"] for r in two.datasets["lines"].records()] == ["장부 지정"]
    hist = run_tx("STP5101R02", ctx, {"request_key": f"{DAY:%Y%m%d}-{r2.request_no}"}).datasets["main"].records()
    assert [r["action"] for r in hist][:2] == ["결재 요청", "승인"]   # 주문지를 두 번 누르면 가는 요청의 줄(5101)
    reqs = run_tx("STP1220R06", ctx, {"date": DAY.isoformat()})   # 주문지별 배분 탭 왼쪽: 키를 치지 않고 고름
    rows = {r["request_label"]: r for r in reqs.datasets["main"].records()}
    assert rows["R0001"]["verdict"].startswith("체결 전 고정") and rows["R0001"]["basis"] == "비율표 P0001 운용"
    assert (rows["R0001"]["spec_qty"], rows["R0001"]["filled_qty"]) == (5, 5) and reqs.meta["late"] == "없음"
    mine = run_tx("STP1220R02", ctx, {"request_key": f"{DAY:%Y%m%d}-{r1.request_no}"}).datasets["main"].records()
    assert {r["book_id"] for r in mine} == {"B0001", "B0003"} and all(r["request"].startswith("R0001") for r in mine)
    prog = run_tx("STP1220R02", ctx, {"date": DAY.isoformat()}).datasets["main"].records()
    assert {r["request_key"] for r in prog} == {f"{DAY:%Y%m%d}-{r1.request_no}", f"{DAY:%Y%m%d}-{r2.request_no}"}
    empty = run_tx("STP1220R07", ctx, {})
    assert empty.datasets["head"].rows == ()


def test_the_book_budget_is_checked_again_when_approving_and_when_sending(team, broker):
    """v1.86: 요청한 뒤 다른 주문·가격·한도가 바뀌어 장부 예산을 넘으면 승인하지 않고, 승인 뒤 넘으면 보내기 직전에 그 요청의
    남은 줄을 보내지 않아요(전송 실패, 감사 REFUSED). 장부를 정하지 않은 매수 줄은 기본 장부 몫으로 검사해요."""
    from ministp import limits
    from ministp.ops import session_for
    _three_books(team)
    with as_("kim"):
        limits.add_guide(team, "G05", "신사업 예산", DAY)
        limits.set_limit(team, "G05", "TOTAL_STOCK", "500000", DAY, "50만 원", DAY)
        allocation.assign_book_guide(team, "B0003", "G05", DAY, "예산 배정", DAY)
        (k1,), _ = approval.submit(books(team), DAY, DAY, [Line("069500", BUY, 3, 80_000)], now=NOW,
                                   allocations=[{"B0003": 3}])                       # 24만 원
        (k2,), _ = approval.submit(books(team), DAY, DAY, [Line("069500", BUY, 2, 80_000)], now=NOW,
                                   allocations=[{"B0003": 2}])                       # 합 40만 원: 통과
        approval.approve(books(team), DAY, [k1], now=NOW)                          # 자기 몫을 빼고 다시 더해 그대로 통과
        limits.set_limit(team, "G05", "TOTAL_STOCK", "300000", DAY, "예산 축소", DAY)
        with pytest.raises(ApprovalError, match="승인하지 않았어요: 요청 2-1 069500 장부 B0003: 투자 합계가 장부 예산을 넘어요"
                                                r" \(주문 후 400,000원, 한도 300,000원"):
            approval.approve(books(team), DAY, [k2], now=NOW)
    assert approval.requests(team, keys=[k2])[0].status == "PENDING"

    session = session_for(books(team), broker, DAY)                          # 승인한 k1(24만)은 한도 30만 안이라 나가요
    (sent,) = approval.send_approved(books(team), session, DAY, now=NOW)
    assert sent.client_id and sent.key == k1

    with as_("kim"):                                                       # 승인 뒤 한도가 더 줄면 보내기 직전에 멈춰요
        approval.reject(team, "A0001", DAY, [k2], "예산 축소")
        (k3,), _ = approval.submit(books(team), DAY, DAY, [Line("069500", BUY, 1, 50_000)], self_approve=True, now=NOW,
                                   allocations=[{"B0003": 1}])
        limits.set_limit(team, "G05", "TOTAL_STOCK", "250000", DAY, "또 축소", DAY)
    (failed,) = approval.send_approved(books(team), session, DAY, now=NOW)
    assert failed.client_id is None and failed.detail.startswith("보내기 직전 장부 예산: 요청 3-1 069500 장부 B0003")
    assert team.execute("select outcome, message from audit_log where action = 'ORDER' order by id desc limit 1"
                        ).fetchone()[0] == "REFUSED"

    with as_("kim"):                                                       # 장부를 정하지 않은 매수 줄은 기본 장부 몫
        allocation.assign_book_guide(team, "B0001", "G05", DAY, "기본 장부도", DAY)
        with pytest.raises(ApprovalError, match="요청하지 않았어요: 1번 줄 069500 장부 B0001"):
            approval.submit(books(team), DAY, DAY, [Line("069500", BUY, 4, 80_000)], now=NOW, ratio="NONE")


def test_a_book_budget_limits_what_a_request_puts_into_that_book(team, broker, capsys, monkeypatch):
    """12/2 '7번' 장부 예산: 투자 지침을 장부에 매핑하면 결재 요청 때 장부 몫마다 투자 합계(보유 평가 + 결재 중·미체결 매수 +
    이 몫)와 하루 매수를 그 지침 한도로 검사해요. 계좌 지침과 따로, 매핑은 이력(새 행)이고 권한 관리자만."""
    from ministp import __main__ as cli
    from ministp import audit, limits
    from ministp.ui.actions import ActionContext, run_action
    from ministp.ui.transactions import TxContext, run_tx
    from db.test_ops import CAL, FEES, URL
    _three_books(team)
    with as_("kim"):
        limits.add_guide(team, "G05", "신사업 예산", DAY)
        limits.set_limit(team, "G05", "TOTAL_STOCK", "500000", DAY, "신사업 예산 50만 원", DAY)
        limits.set_limit(team, "G05", "DAILY_BUY", "450000", DAY, "하루 45만 원", DAY)
    with as_("lee"), pytest.raises(ApprovalError, match="RIGHTS_ADMIN|권한"):
        allocation.assign_book_guide(team, "B0003", "G05", DAY, "예산 배정", DAY)
    with as_("kim"):
        allocation.assign_book_guide(team, "B0003", "G05", DAY, "예산 배정", DAY)
        with pytest.raises(AllocationError, match="이미 G05"):
            allocation.assign_book_guide(team, "B0003", "G05", DAY, "또", DAY)
    assert allocation.book_guide_on(team, "B0003", DAY) == ("G05", DAY)
    assert allocation.book_guide_on(team, "B0001", DAY) == ("G00", None)
    with as_("kim"):
        approval.submit(books(team), DAY, DAY, [Line("069500", BUY, 10, 80_000)], self_approve=True, now=NOW,
                        allocations=[{"B0001": 5, "B0003": 5}])                     # B0003 40만 원: 통과
    x = allocation.book_budgets(team, books(team).ledger, "A0001", DAY)["B0003"]
    assert (x.total_limit, x.pending_buy, x.used, x.left) == (500_000, 400_000, 400_000, 100_000)
    with as_("kim"), pytest.raises(ApprovalError, match="장부 B0003: 투자 합계가 장부 예산을 넘어요 \\(주문 후 560,000원"):
        approval.submit(books(team), DAY, DAY, [Line("069500", BUY, 2, 80_000)], now=NOW, allocations=[{"B0003": 2}])
    with as_("kim"):                                                       # 다른 장부(지침 없음)는 그대로
        approval.submit(books(team), DAY, DAY, [Line("069500", BUY, 2, 80_000)], now=NOW, allocations=[{"B0001": 2}])
    with as_("kim"), pytest.raises(ApprovalError, match="하루 매수 한도를 넘어요"):
        allocation.assign_book_guide(team, "B0001", "G05", DAY, "기본 장부도", DAY)
        approval.submit(books(team), DAY, DAY, [Line("069500", BUY, 1, 80_000)], now=NOW, allocations=[{"B0001": 1}])

    ctx = TxContext(team, CAL, FEES, DAY)
    got = run_tx("STP5300R08", ctx, {})
    rows = {r["book_id"]: r for r in got.datasets["main"].records()}
    assert (rows["B0003"]["guide_id"], rows["B0003"]["budget"], rows["B0003"]["budget_left"]) == ("G05", 500_000, 100_000)
    assert rows["B0001"]["daily_limit"] == 450_000 and got.meta["budgets"] == "예산 건 장부 2개"
    assert rows["B0002"]["guide_id"] == "G00" and rows["B0002"]["budget"] is None
    used = run_tx("STP5300R09", ctx, {"book_id": "B0003"})   # 장부별 지침 탭 오른쪽: 한도와 지금 사용, 매핑 이력
    (total, daily) = used.datasets["usage"].records()
    assert (total["measure"], total["limit"], total["left"]) == ("TOTAL_STOCK", 500_000, 100_000)
    assert daily["measure"] == "DAILY_BUY" and used.meta["guide"].startswith("G05")
    assert [r["guide_id"] for r in used.datasets["history"].records()] == ["G05"]
    master = {r["book_id"]: r for r in run_tx("STP4410R01", ctx, {}).datasets["main"].records()}   # 장부 관리
    assert master["B0003"]["guide_id"] == "G05" and master["B0002"]["guide_id"] == "G00"
    with as_("kim"):
        msg = run_action("STP5300U06", ActionContext(team, CAL, FEES, DAY),
                         {"book_id": "B0003", "guide_id": "", "reason": "예산 해제"})
    assert "G00" in msg and allocation.book_guide_on(team, "B0003", DAY)[0] == "G00"
    assert [r[0] for r in allocation.book_guide_history(team, "B0003")] == ["G00", "G05"]
    assert team.execute("select count(*) from audit_log where action = 'BOOK_GUIDE'").fetchone() == (3,)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        team.execute("delete from book_guides")
    team.rollback()
    monkeypatch.setattr(audit, "os_user", lambda: "kim")
    env = {"MINISTP_DATABASE_URL": URL}
    assert cli.run(["book", "guide", "B0002", "G05", "--reason", "전략 예산"], environ=env) == 0
    assert "장부 지침 매핑: B0002 → G05" in capsys.readouterr().out
    assert cli.run(["book", "budgets"], environ=env) == 0
    assert "B0002 지침 G05 신사업 예산 · 투자 합계" in capsys.readouterr().out


# ---------- 장부 전표 확정 저장 (R-120 v1.79, ERD v2.27) ----------

def _close(team, day, closes):
    """시험용 일 마감: 결제, 종가 평가, 기준가, 마감 (daily가 하는 순서를 원장에 직접)."""
    led = books(team).ledger
    led.settle_due(day)
    led.revalue(day, closes)
    led.nav(day, closes)
    assert allocation.close_blocker(team, led, "A0001", day) is None
    led.close_day(day)


def test_book_vouchers_are_stored_when_the_day_closes_and_must_equal_a_recompute_afterwards(team, broker):
    """12/5 사용자 결정 '일 마감 때 확정 저장': 마감 전에는 장부 전표를 다시 계산하고(배분 정정 반영), 마감하면 그날까지의
    장부 전표를 수정 금지 표에 남겨요. 그 뒤로 저장한 전표가 다시 계산한 값과 다르면 verify·다음 마감·ERP가 멈춰요."""
    import datetime as dt
    from ministp import erp, ops
    from ministp.store.integrity import check_book_journal
    add_instrument(team, SAMSUNG)
    _three_books(team)
    x = _trade(team, broker, BUY, 10, 80_000, {"B0001": 6, "B0003": 4}, "005930")
    led = lambda: books(team).ledger                      # noqa: E731
    ledger_of = lambda a: led()                           # noqa: E731
    stored = lambda: allocation.stored_book_journal(team, "A0001")   # noqa: E731
    closes = {"005930": 81_000, "069500": 80_540}
    assert stored() == {}                                 # 마감 전에는 저장하지 않아요
    assert check_book_journal(team, led(), "A0001").ok
    with pytest.raises(erp.ErpError, match=r"일 마감한 날의 것만 내보내요.*2026-11-20"):
        erp.export(team, None, DAY, DAY, "entry", "A0001", ledger_of=ledger_of)
    with as_("lee"):                                      # 마감 전 배분 정정은 저장 전이라 그대로 반영돼요
        allocation.request_fix(team, led(), "A0001", x, "B0001", "B0003", 2, "자금 출처를 잘못 골랐음", DAY)
    with as_("kim"):
        allocation.decide_fix(team, led(), "A0001", DAY, 1, True, "확인함", DAY)

    _close(team, DAY, closes)
    now = {v.key: v.content for v in allocation.book_vouchers(team, led(), "A0001")}
    assert stored() == now                                # 저장 = 다시 계산
    bought = {c[0]: c[6] for c in now.values() if c[2] == "EXECUTION"}
    assert bought["B0003"][0] == ("1100", 6 * 80_000, 0) and bought["B0001"][0] == ("1100", 4 * 80_000, 0)   # 정정 뒤 몫
    assert {c[2] for c in now.values()} == {"DEPOSIT", "OPENING", "EXECUTION", "VALUATION"}   # 입금도 기본 장부 전표 (v1.84)
    assert team.execute("select distinct closed_on from book_journal_entries").fetchall() == [(DAY,)]
    c = check_book_journal(team, led(), "A0001")
    assert c.ok and f"저장한 장부 전표 {len(now)}건(2026-11-20까지 확정)" in c.detail
    r = erp.export(team, None, DAY, DAY, "entry", "A0001", ledger_of=ledger_of)   # 마감한 날은 내보내요
    team.rollback()
    assert r.documents and r.debit == r.credit

    nxt = DAY + dt.timedelta(days=3)                      # 다음 영업일 마감: 그날 전표만 더 쌓여요 (평가 환입 + 평가)
    _close(team, nxt, {"005930": 79_000, "069500": 80_540})
    later = team.execute("select kind, reverses_seq is not null from book_journal_entries where closed_on = %s"
                         " order by event_seq, entry_no", (nxt,)).fetchall()
    assert later and {k for k, _ in later} == {"VALUATION_REVERSAL", "VALUATION"}
    assert all(rev == (k == "VALUATION_REVERSAL") for k, rev in later)     # 환입은 되돌리는 전표를 가리켜요
    assert stored() == {v.key: v.content for v in allocation.book_vouchers(team, led(), "A0001")}

    # DB도 지켜요: 수정·삭제 금지, 다른 계좌의 장부나 마감하지 않은 날로는 넣지 못해요
    for change in ("update book_journal_entries set kind = 'X'", "delete from book_journal_lines",
                   "truncate book_journal_lines, book_journal_entries"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            team.execute(change)
    seq = max(k[0] for k in now)
    with pytest.raises(psycopg.errors.CheckViolation, match="no day close on"):
        team.execute("insert into book_journal_entries (account_id, event_seq, entry_no, book_id, entry_date, kind,"
                     " source_id, closed_on) values ('A0001', %s, 99, 'B0001', %s, 'EXECUTION', 'x', %s)",
                     (seq, DAY, nxt + dt.timedelta(days=1)))

    # 마감 뒤에 배분이 바뀌면(프로그램은 막아요, 여기서는 DB에 직접) 저장한 전표와 다시 계산한 값이 달라져요
    with as_("lee"), pytest.raises(AllocationError, match="이미 마감했어요"):
        allocation.request_fix(team, led(), "A0001", x, "B0003", "B0001", 1, "마감 뒤", nxt)
    team.execute("insert into allocation_fixes (fix_date, fix_no, account_id, exec_id, trade_date, from_book, to_book,"
                 " qty, reason, requested_by) values (%s, 1, 'A0001', %s, %s, 'B0003', 'B0001', 1, '마감 뒤', 'lee')",
                 (nxt, x, DAY))
    team.execute("insert into allocation_fix_decisions (fix_date, fix_no, decision, decided_by) values (%s, 1, 'APPROVED',"
                 " 'kim')", (nxt,))
    drift = allocation.book_journal_drift(team, led(), "A0001")
    assert drift and all(d.startswith("MSTP-") for d in drift)
    c = check_book_journal(team, led(), "A0001")
    assert not c.ok and "다시 계산한 값과 달라요" in c.detail and drift[0] in c.detail
    day3 = nxt + dt.timedelta(days=1)
    assert allocation.close_blocker(team, led(), "A0001", day3) == "BOOK_JOURNAL"
    assert "verify" in ops.CLOSE_BLOCKER_TEXT["BOOK_JOURNAL"]
    with pytest.raises(erp.ErpError, match="확정 저장한 장부 전표가 다시 계산한 값과 달라"):
        erp.export(team, None, DAY, nxt, "entry", "A0001", ledger_of=ledger_of)


def test_days_closed_before_the_account_had_books_are_stored_at_the_next_close_or_export(team, tmp_path):
    """기본 장부뿐인 계좌는 계좌 전표가 공식 전표라 저장하지 않아요. 장부를 더한 뒤에는 이미 마감한 날의 장부 전표도
    다음 마감이나 ERP 내보내기 때 확정 저장돼요 (이 기능 전에 마감한 날도 같은 길)."""
    import datetime as dt
    from ministp import erp
    from ministp.store.integrity import check_book_journal
    led = lambda: books(team).ledger                      # noqa: E731
    closes = {"069500": 80_540}
    _close(team, DAY, closes)
    assert allocation.stored_book_journal(team, "A0001") == {}
    assert "계좌 전표가 공식 전표" in check_book_journal(team, led(), "A0001").detail
    _three_books(team)
    c = check_book_journal(team, led(), "A0001")
    assert c.ok and "다음 마감 때 저장" in c.detail
    r = erp.export(team, None, DAY, DAY, "entry", "A0001", ledger_of=lambda a: led())
    team.rollback()
    erp.deliver(team, r, tmp_path / "e.csv", DAY, DAY, ledger_of=lambda a: led())
    first = allocation.stored_book_journal(team, "A0001")
    assert first and {c[1] for c in first.values()} == {DAY}             # 내보낸 날의 장부 전표가 저장됐어요
    nxt = DAY + dt.timedelta(days=3)
    _close(team, nxt, {"069500": 80_600})                               # 평가 전표가 하나 생겨요
    assert allocation.stored_book_journal(team, "A0001") == {
        v.key: v.content for v in allocation.book_vouchers(team, led(), "A0001")}
    assert dict(team.execute("select closed_on, count(*) > 0 from book_journal_entries group by 1")) == {
        DAY: True, nxt: True}


def test_a_fill_after_the_close_is_a_book_voucher_of_the_open_day_like_the_account_entry(team, broker):
    """12/5 리뷰 결함 3: 마감 뒤에 들어온 체결의 장부 전표는 계좌 전표처럼 아직 열린 날의 '마감 후 체결'이에요
    (전에는 장부 전표만 마감한 매매일로 잡혔어요). 미배분이면 열린 날 마감 전에 확정할 수 있어요."""
    import datetime as dt
    from ministp.ledger import LateExecutionEvent
    from ministp.ops import daily_close, place_order
    _three_books(team)
    nxt = DAY + dt.timedelta(days=3)
    place_order(books(team), broker, DAY, "069500", BUY, 2, limit_price=80_000)
    assert daily_close(books(team), broker, DAY).closed               # 체결 전: 그날은 마감
    broker.fill("0000000001", 80_000)                                 # 마감 뒤에 체결이 나타나요
    rep = daily_close(books(team), broker, DAY)
    (x,) = rep.booked
    led = lambda: books(team).ledger                      # noqa: E731
    assert isinstance(led().events[-1], LateExecutionEvent)
    assert [u.exec_id for u in allocation.unallocated(team, "A0001")] == [x]   # 요청 없는 주문이라 미배분
    with as_("kim"):
        got = allocation.assign_execution(team, led(), "A0001", x, "마감 후 체결 확정", nxt)
    assert got == {"B0001": 2}
    (e,) = [e for e in allocation.book_ledger(team, led(), "A0001").entries if e.source_id == x]
    assert (e.date, e.kind, e.book_id) == (nxt, "LATE_EXECUTION", "B0001")
    assert team.execute("select date, kind from journal_entries where source_id = %s", (x,)).fetchone() == (
        nxt, "LATE_EXECUTION")                                        # 계좌 전표와 같은 날, 같은 유형
    broker.set_day(nxt)
    assert daily_close(books(team), broker, nxt).closed
    assert team.execute("select entry_date, kind, closed_on from book_journal_entries where source_id = %s",
                        (x,)).fetchone() == (nxt, "LATE_EXECUTION", nxt)
