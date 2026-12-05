"""수량만 바뀌는 권리 on the database (ERD v2.28, R-126): the register, what each account books from it and when,
the split across books, and what `verify` holds against the register."""
import datetime as dt
from decimal import Decimal

import pytest

from ministp import __main__ as cli
from ministp import allocation, audit, rights
from ministp.ledger import ShareChangeEvent, Side
from ministp.ops import OpsError, add_instrument, daily_close, open_books, place_order, session_for
from ministp.store.integrity import integrity_report

from db.test_allocation import _three_books, _trade  # noqa: F401, E402
from db.test_approval import team  # noqa: F401, E402
from db.test_ops import CAL, D, FEES, KODEX, SAMSUNG, URL, books, broker, conn  # noqa: F401, E402

psycopg = pytest.importorskip("psycopg")
pytestmark = [pytest.mark.db, pytest.mark.skipif(not URL, reason="MINISTP_TEST_DATABASE_URL not set")]

FRI, MON, TUE, WED, THU = (D(f"2026-11-{n}") for n in (20, 23, 24, 25, 26))
ENV = {"MINISTP_DATABASE_URL": URL, "MINISTP_KIS_APP_KEY": "k", "MINISTP_KIS_APP_SECRET": "s",
       "MINISTP_KIS_ACCOUNT": "12345678-01"}


def _opened(conn, broker, day=FRI):
    """The books open on Friday 11-20 with the one KODEX 200 share the broker holds."""
    broker.set_day(day)
    open_books(books(conn), broker, day)
    broker.orders[day] = {}


def _daily(conn, broker, day):
    broker.set_day(day)
    broker.orders.setdefault(day, {})
    return daily_close(books(conn), broker, day)


def _split_at_the_broker(broker, symbol, times):
    """The broker's side of a split: the quantity and the price move, the purchase amount stays."""
    broker.positions[symbol][0] *= times
    broker.prices[symbol] //= times


def _check(conn, key, account=""):
    return next(c for c in integrity_report(conn, CAL, FEES, {KODEX.symbol: KODEX, SAMSUNG.symbol: SAMSUNG})
                if c.key == key and c.account == account)


def _changes(conn):
    return rights.account_share_changes(conn)


# ---------- the register ----------

def test_a_split_and_a_bonus_issue_are_registered_once_and_never_edited(conn):
    s = rights.add_split(conn, "069500", MON, 1, 5, "액면분할")
    assert (s.action_id, s.action_type, s.record_date, s.pay_date, s.shares_from, s.shares_to, s.amount_per_share) == (
        1, "SPLIT", None, MON, Decimal(1), Decimal(5), None)
    assert s.ref == "CA-1" and s.ratio_text == "1주 → 5주" and not s.canceled
    b = rights.add_bonus(conn, "069500", TUE, THU, "0.2")
    assert (b.action_id, b.action_type, b.record_date, b.pay_date, b.ratio_text) == (2, "BONUS", TUE, THU, "1주당 0.2주")
    row = audit.rows(conn, limit=1)[0]
    assert (row.action, row.outcome, row.target) == ("CORPORATE_ACTION_ADD", "DONE", "CA-2")
    assert row.detail == {"symbol": "069500", "action_type": "BONUS", "record_date": "2026-11-24",
                          "pay_date": "2026-11-26", "shares_from": "1", "shares_to": "0.2"}
    for bad, problem in [(lambda: rights.add_split(conn, "999999", MON, 1, 5), "종목 등록"),
                         (lambda: rights.add_split(conn, "069500", MON, 2, 2), "달라야 해요"),
                         (lambda: rights.add_split(conn, "069500", MON, 0, 5), "0보다 크고"),
                         (lambda: rights.add_split(conn, "069500", MON, "x", 5), "숫자예요"),
                         (lambda: rights.add_split(conn, "069500", MON, 1, "0.123456789"), "소수 여덟째"),
                         (lambda: rights.add_split(conn, "069500", MON, 1, 10), "이미 있어요 \\(CA-1\\)"),
                         (lambda: rights.add_bonus(conn, "069500", THU, TUE, "0.2"), "보다 빨라요")]:
        with pytest.raises(OpsError, match=problem):
            bad()
    # the two kinds are listed apart: a dividend list never shows a split, and a split takes no dividend payment
    assert rights.list_actions(conn) == [] and [a.action_id for a in rights.list_share_actions(conn)] == [1, 2]
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("update corporate_actions set shares_to = 10")
    for shapeless in (
            "insert into corporate_actions (symbol, action_type, pay_date) values ('069500', 'SPLIT', '2026-11-23')",
            "insert into corporate_actions (symbol, action_type, pay_date, shares_from, shares_to)"
            " values ('069500', 'SPLIT', '2026-11-23', 3, 3)",
            "insert into corporate_actions (symbol, action_type, pay_date, shares_from, shares_to)"
            " values ('069500', 'BONUS', '2026-11-23', 1, 0.2)",
            "insert into corporate_actions (symbol, action_type, record_date, pay_date, amount_per_share, shares_from)"
            " values ('069500', 'CASH_DIVIDEND', '2026-11-20', '2026-11-25', 450, 1)",
            "insert into corporate_actions (symbol, action_type, pay_date, shares_from, shares_to)"
            " values ('069500', 'MERGER', '2026-11-23', 1, 2)"):
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(shapeless)
    c = rights.cancel_action(conn, 1, "비율 오타")                     # nothing booked yet: a cancel row, as for dividends
    assert c.canceled and c.cancel_reason == "비율 오타"
    again = rights.add_split(conn, "069500", MON, 1, 10)             # the same day, now that the first is void
    assert again.ratio_text == "1주 → 10주" and [a.canceled for a in rights.list_share_actions(conn, "069500")] == [
        True, False, False]


# ---------- what each account books ----------

def test_daily_books_a_split_on_its_effective_day_and_the_books_still_tie(conn, broker):
    _opened(conn, broker)
    rights.add_split(conn, "069500", MON, 1, 5)
    first = _daily(conn, broker, FRI)
    assert first.clean and first.closed and _changes(conn) == []      # before the effective day: nothing
    cost = books(conn).ledger.position("069500").book_cost

    _split_at_the_broker(broker, "069500", 5)
    rep = _daily(conn, broker, MON)
    assert rep.clean and rep.closed, rep.results                       # the broker holds 5 too: quantity and cost agree
    assert "분할·병합 CA-1 069500: 1주 → 5주, 대상 1주에 +4주 (장부금액은 그대로, 평균단가만 바뀌어요)" in rep.notes
    led = books(conn).ledger                                           # a replay of what was stored
    assert (led.position("069500").qty, led.position("069500").book_cost) == (5, cost)
    assert rep.nav.units == first.nav.units and rep.nav.net_assets == first.nav.net_assets - 80_540 + 5 * 16_108
    assert _changes(conn) == [("A0001", 1, "069500", "SPLIT", MON, MON, 1, 4)]
    assert conn.execute("select trade_date, exec_id, qty_delta, cost_delta, realized_pnl from position_ledger"
                        " where exec_id like 'CA-%'").fetchall() == [(MON, "CA-1", 4, 0, None)]
    seq = conn.execute("select seq from ledger_events where event_type = 'ShareChangeEvent'").fetchone()[0]
    assert conn.execute("select count(*) from journal_entries where event_seq = %s", (seq,)).fetchone()[0] == 0
    assert _check(conn, "rights").ok and "수량 변경 1건이 권리 원장과 맞음" in _check(conn, "rights").detail
    assert all(c.ok for c in integrity_report(conn, CAL, FEES, {KODEX.symbol: KODEX}))
    with pytest.raises(OpsError, match="A0001의 보유 수량에 이미 반영돼서"):
        rights.cancel_action(conn, 1, "늦었다")
    assert _daily(conn, broker, MON).notes == ["2026-11-23은 이미 마감한 날이라 대사만 다시 실행했어요."]
    assert _daily(conn, broker, TUE).clean and len(_changes(conn)) == 1          # booked once


def test_a_split_is_in_the_books_before_the_first_order_and_fill_of_its_day(conn, broker):
    _opened(conn, broker)
    assert _daily(conn, broker, FRI).closed
    cost = books(conn).ledger.position("069500").book_cost            # 1 share, bought at 80,540
    rights.add_split(conn, "069500", MON, 1, 5)
    broker.set_day(MON)
    broker.orders[MON] = {}
    _split_at_the_broker(broker, "069500", 5)
    # selling 3 of the 5 new shares: the order check and the cost of sale both need the new count
    session, cid = place_order(books(conn), broker, MON, "069500", Side.SELL, 3, 16_200)
    assert cid is not None and _changes(conn) == [("A0001", 1, "069500", "SPLIT", MON, MON, 1, 4)]
    broker.fill("0000000001", 16_200)
    rep = _daily(conn, broker, MON)
    assert rep.clean and rep.closed, rep.results
    assert [n for n in rep.notes if n.startswith("분할·병합 CA-1")]             # said at daily though booked earlier
    led = books(conn).ledger
    kinds = [type(e).__name__ for e in led.events if getattr(e, "symbol", None) == "069500"]
    assert kinds == ["OpeningPositionEvent", "ShareChangeEvent", "ExecutionEvent"]
    (sell,) = [r for r in led._s.results.values() if r.cost_of_sale is not None]
    assert led.position("069500").qty == 2
    assert sell.cost_of_sale + led.position("069500").book_cost == cost and sell.cost_of_sale == cost - cost * 2 // 5


def test_a_split_registered_too_late_is_said_and_left_for_a_person(conn, broker):
    _opened(conn, broker)
    assert _daily(conn, broker, FRI).closed
    broker.set_day(MON)
    broker.orders[MON] = {}
    place_order(books(conn), broker, MON, "069500", Side.BUY, 4, 80_000)
    broker.fill("0000000001", 80_000)
    place_order(books(conn), broker, MON, "069500", Side.SELL, 1, 80_000)
    broker.fill("0000000002", 80_000)
    assert len(session_for(books(conn), broker, MON).sync(MON)) == 2   # both fills are in the books
    rights.add_split(conn, "069500", MON, 1, 5)                        # learned after a sell of that day was booked
    said = rights.apply_share_changes(books(conn), MON)
    assert len(said) == 1 and "반영하지 않았어요" in said[0] and "첫 체결 전에 등록" in said[0]
    assert _changes(conn) == [] and not books(conn).ledger.share_changes()
    rights.add_split(conn, "069500", TUE, 10, 1)                       # a reverse split that would leave no share
    said = rights.apply_share_changes(books(conn), TUE)
    assert any("한 주도 남지 않아요" in line for line in said) and _changes(conn) == []


def test_bonus_shares_are_added_on_the_listing_day_and_split_across_books_like_a_dividend(team, broker):
    add_instrument(team, SAMSUNG)
    _three_books(team)                                                 # B0001 기본(FVPL), B0002 FVOCI, B0003 FVPL
    _trade(team, broker, Side.BUY, 10, 80_000, {"B0001": 6, "B0003": 4}, "005930")   # 11-20, settles 11-24
    rights.add_bonus(team, "005930", TUE, WED, "0.5")                  # 기준일 11-24: 결제된 10주 → 신주 5주
    assert rights.apply_share_changes(books(team), TUE) == []          # 상장일 전에는 아무것도
    said = rights.apply_share_changes(books(team), WED)
    assert said == ["무상증자·주식배당 CA-1 005930: 1주당 0.5주, 대상 10주에 +5주 (장부금액은 그대로, 평균단가만 바뀌어요)"]
    led = books(team).ledger
    bl = allocation.book_ledger(team, led, "A0001")
    held = lambda: {b: p["005930"].qty for b, p in bl.positions.items() if "005930" in p}   # noqa: E731
    assert held() == {"B0001": 9, "B0003": 6} and led.position("005930").qty == 15         # 6:4로 3주, 2주
    assert {b: p["005930"].cost for b, p in bl.positions.items() if "005930" in p} == {"B0001": 480_000, "B0003": 320_000}
    moves = [(m.book_id, m.kind, m.qty_delta, m.cost_delta) for m in bl.moves if m.kind == "ShareChangeEvent"]
    assert moves == [("B0001", "ShareChangeEvent", 3, 0), ("B0003", "ShareChangeEvent", 2, 0)]
    assert not [e for e in bl.entries if e.symbol == "005930" and e.kind not in ("EXECUTION",)]   # 장부 전표는 없다
    assert all(t.result.startswith("일치") for t in allocation.book_tie(led, bl))

    rights.add_split(team, "005930", THU, 1, 2)                        # 그 뒤 1주 → 2주: 장부마다 꼭 두 배
    rights.apply_share_changes(books(team), THU)
    led = books(team).ledger
    bl = allocation.book_ledger(team, led, "A0001")
    assert held() == {"B0001": 18, "B0003": 12} and led.position("005930").qty == 30
    assert bl.positions["B0001"]["069500"].qty == 1                    # 다른 종목은 그대로
    assert all(t.result.startswith("일치") for t in allocation.book_tie(led, bl))
    assert bl.settled("B0001", "005930", WED) == 9 and bl.settled("B0001", "005930", THU) == 18
    assert _check(team, "rights").ok and "수량 변경 2건" in _check(team, "rights").detail


# ---------- verify ----------

def test_verify_holds_every_share_change_against_the_register(conn, broker):
    _opened(conn, broker)
    rights.add_split(conn, "069500", MON, 1, 5)
    led = books(conn).ledger
    led.change_shares(MON, 1, "069500", "SPLIT", MON, 1, 3)            # booked by hand with the wrong number
    led.change_shares(MON, 9, "069500", "BONUS", MON, 1, 1)            # and one the register does not know
    c = _check(conn, "rights")
    assert not c.ok and "A0001 CA-1 수량 증감이 대상 수량 × 비율과 다름" in c.detail and "A0001 CA-9 권리 원장에 없음" in c.detail
    with pytest.raises(Exception, match="already booked"):             # once per action, in the books
        books(conn).ledger.change_shares(MON, 1, "069500", "SPLIT", MON, 1, 4)
    with pytest.raises(psycopg.errors.UniqueViolation):                # and in the database
        conn.execute("insert into ledger_events (seq, event_type, payload, account_id)"
                     " select max(seq) + 1, 'ShareChangeEvent', '{\"action_id\": 1}', 'A0001' from ledger_events")
    assert isinstance(books(conn).ledger.events[-1], ShareChangeEvent)


# ---------- the console ----------

def test_share_change_commands(conn, broker, capsys):
    broker.set_day(FRI)
    kw = dict(environ=ENV, client_factory=lambda cfg: broker, sleep=lambda s: None)
    at = lambda day, h: (lambda: dt.datetime(day.year, day.month, day.day, h, 0))  # noqa: E731
    assert cli.run(["open"], now=at(FRI, 8), **kw) == 0
    assert cli.run(["share-change", "list"], **kw) == 0 and "등록된 수량 변경 권리가 없어요" in capsys.readouterr().out
    assert cli.run(["share-change", "split", "069500", "--date", "2026-11-23", "--from", "1", "--to", "5",
                    "--note", "액면분할"], **kw) == 0
    out = capsys.readouterr().out
    assert "권리 등록 CA-1: 069500 분할·병합 1주 → 5주, 효력일 2026-11-23" in out and "장부금액은 그대로" in out
    assert cli.run(["share-change", "split", "069500", "--date", "2026-11-23", "--from", "1", "--to", "abc"], **kw) == 1
    assert "숫자예요" in capsys.readouterr().out
    assert cli.run(["share-change", "bonus", "069500", "--record", "2026-11-24", "--listing", "2026-12-10",
                    "--per-share", "0.1"], **kw) == 0
    assert "권리 등록 CA-2: 069500 무상증자·주식배당 1주당 0.1주, 기준일 2026-11-24, 신주 상장일 2026-12-10" in capsys.readouterr().out
    assert cli.run(["share-change", "cancel", "2", "일정 변경"], **kw) == 0
    assert cli.run(["dividend", "pay", "1", "--gross", "100"], now=at(FRI, 9), **kw) == 1
    assert "현금배당이 아니라 분할·병합 권리예요" in capsys.readouterr().out
    broker.orders[FRI] = {}
    assert cli.run(["daily"], now=at(FRI, 16), **kw) == 0
    broker.set_day(MON)
    broker.orders[MON] = {}
    _split_at_the_broker(broker, "069500", 5)
    capsys.readouterr()
    assert cli.run(["daily"], now=at(MON, 16), **kw) == 0
    assert "분할·병합 CA-1 069500: 1주 → 5주, 대상 1주에 +4주" in capsys.readouterr().out
    assert cli.run(["share-change", "cancel", "1", "늦은 취소"], **kw) == 1
    assert "A0001의 보유 수량에 이미 반영돼서 취소할 수 없어요" in capsys.readouterr().out
    assert cli.run(["share-change", "list"], **kw) == 0
    out = capsys.readouterr().out
    assert "CA-1  069500 KODEX 200: 분할·병합 1주 → 5주, 효력일 2026-11-23  (액면분할)" in out
    assert "    A0001: 대상 1주에 +4주 (2026-11-23 반영)" in out
    assert "CA-2  069500 KODEX 200: 무상증자·주식배당 1주당 0.1주, 기준일 2026-11-24, 신주 상장일 2026-12-10  [취소: 일정 변경]" in out
    said = [(r.action, r.outcome, r.target) for r in audit.rows(conn, limit=30) if "CORP" in r.action]
    assert said[::-1] == [("CORPORATE_ACTION_ADD", "DONE", "CA-1"), ("CORPORATE_ACTION_ADD", "REFUSED", None),
                          ("CORPORATE_ACTION_ADD", "DONE", "CA-2"), ("CORPORATE_ACTION_CANCEL", "DONE", "CA-2"),
                          ("CORPORATE_ACTION_CANCEL", "REFUSED", "CA-1")]
    assert cli.run(["verify"], **kw) == 0
    assert "권리: 권리 2건, 계좌별 배당 0건·수량 변경 1건이 권리 원장과 맞음" in capsys.readouterr().out
