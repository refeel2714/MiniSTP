"""채권 원장을 DB에 저장하고 다시 읽기 (R-135~R-139, ERD v2.40): 채권 보유 원장, 전표, 무결성 점검."""
import datetime as dt
from decimal import Decimal

import psycopg
import pytest

from db.test_ops import CAL, FEES, URL, D, conn  # noqa: F401
from ministp import bond_issues, bonds, codes
from ministp.bonds import BondIssue
from ministp.ledger import Side
from ministp.ops import load_books, load_instruments
from ministp.store.integrity import integrity_report

KTB = BondIssue("KR103501GE64", "국고03250-2906(26-4)", D("2026-06-10"), D("2029-06-10"), Decimal("3.25"))
DAY = D("2026-12-14")


def booked(conn):
    """12/14: 액면 1억 매수(당일 결제)·이자 발생·평가·순자산, 12/15: 이자 발생 뒤 4천만 매도."""
    bond_issues.register(conn, KTB, "손 입력", "tester")
    issue, flows = bond_issues.load(conn, KTB.isin)
    led = load_books(conn, CAL, FEES).ledger
    led.deposit(DAY, 300_000_000)
    bonds.book_fill(led, issue, flows, "B1", DAY, Side.BUY, 100_000_000, "10150.0", 20_300)
    led.settle_due(DAY)
    bonds.book_accrual(led, issue, flows, DAY)
    led.revalue(DAY, {}, {KTB.isin: Decimal("10152.5")})
    led.nav(DAY, {}, {KTB.isin: Decimal("10152.5")})
    nxt = D("2026-12-15")
    bonds.book_accrual(led, issue, flows, nxt)
    bonds.book_fill(led, issue, flows, "S1", nxt, Side.SELL, 40_000_000, "10160", 8_000, tax=0)
    led.settle_due(nxt)
    return led


def test_bond_events_write_the_bond_position_ledger_and_reload_the_same(conn):  # noqa: F811
    led = booked(conn)
    rows = conn.execute("select date, kind, ref_id, face_delta, cost_delta, accrued_delta, realized_pnl, interest, tax"
                        " from bond_position_ledger order by id").fetchall()
    assert rows == [
        (DAY, "BUY", "B1", 100_000_000, 101_464_286, 35_714, None, 0, 0),
        (DAY, "ACCRUAL", f"{KTB.isin}-20270610", 0, 0, 8_928, None, 8_928, 0),
        (D("2026-12-15"), "ACCRUAL", f"{KTB.isin}-20270610", 0, 0, 8_929, None, 8_929, 0),
        (D("2026-12-15"), "SELL", "S1", -40_000_000, -40_585_715, -21_429, 36_428, -3_572, 0)]
    assert conn.execute("select face, book_cost, accrued, realized_pnl, interest from bond_positions_v").fetchall() == [
        (60_000_000, 60_878_571, 32_142, 36_428, 14_285)]
    assert conn.execute("select count(*) from position_ledger").fetchone()[0] == 0      # 주식 보유 원장과 따로
    assert conn.execute("select reason, amount from cash_ledger where ref_id in ('B1', 'S1') order by id").fetchall() == [
        ("SETTLEMENT", -101_520_300), ("SETTLEMENT", 40_632_000)]
    assert conn.execute("select payload from ledger_events where event_type = 'RevaluationEvent'").fetchone()[0] == {
        "date": "2026-12-14", "closes": [], "bond_prices": [[KTB.isin, "10152.5"]]}
    again = load_books(conn, CAL, FEES).ledger                # 재생 + 저장된 행과 대조(verify)
    assert again.journal == led.journal and again.bond_positions() == led.bond_positions()
    assert again.bond_moves() == led.bond_moves()
    report = integrity_report(conn, CAL, FEES, load_instruments(conn))
    assert all(c.ok for c in report), [c for c in report if not c.ok]
    assert "채권 보유 원장 4행, 1종목" in next(c for c in report if c.key == "bonds").detail
    assert codes.check(conn) == []


def test_the_integrity_check_sees_a_bond_row_that_is_not_the_replay(conn):  # noqa: F811
    booked(conn)
    with conn.transaction():
        conn.execute("alter table bond_position_ledger disable trigger bond_position_ledger_append_only")
        conn.execute("update bond_position_ledger set accrued_delta = accrued_delta + 1 where kind = 'BUY'")
        conn.execute("alter table bond_position_ledger enable trigger bond_position_ledger_append_only")
    bad = next(c for c in integrity_report(conn, CAL, FEES, load_instruments(conn)) if c.key == "bonds")
    assert not bad.ok and "B1" in bad.detail


def test_the_bond_position_ledger_refuses_changes_and_wrong_rows(conn):  # noqa: F811
    booked(conn)
    for stmt in ("update bond_position_ledger set tax = 1", "delete from bond_position_ledger",
                 "truncate bond_position_ledger"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            with conn.transaction():
                conn.execute(stmt)
    seq = conn.execute("select max(seq) from ledger_events").fetchone()[0]
    with pytest.raises(psycopg.errors.UniqueViolation):       # 이벤트 하나에 한 줄
        with conn.transaction():
            conn.execute("insert into bond_position_ledger (event_seq, account_id, date, symbol, kind, ref_id,"
                         " face_delta, cost_delta, accrued_delta, realized_pnl) select event_seq, account_id, date,"
                         " symbol, kind, ref_id, face_delta, cost_delta, accrued_delta, realized_pnl"
                         " from bond_position_ledger where kind = 'SELL'")
    assert seq == conn.execute("select max(seq) from ledger_events").fetchone()[0]


def test_coupon_and_close_with_a_bond_held(conn):  # noqa: F811
    led = booked(conn)
    day = D("2026-12-15")
    led.revalue(day, {}, {KTB.isin: "10160"})
    nav = led.nav(day, {}, {KTB.isin: "10160"})
    led.close_day(day)
    assert conn.execute("select net_assets from day_closes where date = %s", (day,)).fetchone()[0] == nav.net_assets
    again = load_books(conn, CAL, FEES).ledger
    assert again.closed_through == day and again.bond_position(KTB.isin).face == 60_000_000
