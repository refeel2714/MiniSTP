"""단기금융 on the database (ERD v2.56, R-164): 상품 등록, 가입, 일 마감의 이자 발생과 만기 상환, 저장과 무결성 점검."""
import datetime as dt

import pytest

from ministp import __main__ as cli
from ministp import term_products
from ministp.ledger import TermError, interest_withholding
from ministp.ops import daily_close, open_books
from ministp.recon import Status
from ministp.store.integrity import integrity_report

from db.test_ops import CAL, D, FEES, KODEX, URL, books, broker, conn  # noqa: F401, E402

psycopg = pytest.importorskip("psycopg")
pytestmark = [pytest.mark.db, pytest.mark.skipif(not URL, reason="MINISTP_TEST_DATABASE_URL not set")]

FRI, MON, TUE, WED = D("2026-11-20"), D("2026-11-23"), D("2026-11-24"), D("2026-11-25")
ENV = {"MINISTP_DATABASE_URL": URL}


def _daily(conn, broker, day):
    broker.set_day(day)
    broker.orders.setdefault(day, {})
    return daily_close(books(conn), broker, day)


def _check(conn, key):
    return next(c for c in integrity_report(conn, CAL, FEES, {KODEX.symbol: KODEX}) if c.key == key)


def test_a_note_accrues_at_each_close_and_matures_into_cash(conn, broker):  # noqa: F811
    broker.set_day(FRI)
    open_books(books(conn), broker, FRI)
    broker.orders[FRI] = {}
    p = term_products.register(conn, "발행어음", "어느 증권 발행어음 1개월", "tester")
    assert p.product_id == "M0001" and p.asset_type == "NOTE"
    with pytest.raises(TermError, match="RP·발행어음·CP"):
        term_products.register(conn, "MMF", "머니마켓", "tester")
    with pytest.raises(psycopg.errors.RaiseException, match="단기금융"):
        conn.execute("insert into instruments (symbol, name, market, asset_type) values ('Q1', 'RP', 'KOSPI', 'RP')")

    h = term_products.place(books(conn), conn, FRI, "m0001", 36_500_000, "3", maturity=WED)   # 하루 3,000원
    assert h.holding_id == "T0001"
    broker.cash -= 36_500_000                       # 증권사 예수금에서도 나갔어요
    report = _daily(conn, broker, FRI)
    assert report.closed and all(r.status is Status.MATCH for r in report.results)
    assert any("이자 발생 1건, 3,000원" in n for n in report.notes)

    report = _daily(conn, broker, MON)               # 토·일·월 사흘치
    assert any("9,000원" in n for n in report.notes) and report.closed
    row = conn.execute("select principal, accrued, maturity, closed_on from term_holdings_v where holding_id = 'T0001'"
                       ).fetchone()
    assert row == (36_500_000, 12_000, WED, None)
    assert _check(conn, "terms").ok

    tax = interest_withholding(15_000)               # 만기 수요일: 금·토·일·월·화 닷새치
    broker.cash += 36_500_000 + 15_000 - tax
    _daily(conn, broker, TUE)
    report = _daily(conn, broker, WED)
    assert any("만기 T0001" in n for n in report.notes) and report.closed
    led = books(conn).ledger
    assert led.term_holdings()["T0001"].closed_on == WED and led.term_value() == 0
    assert conn.execute("select reason, amount from cash_ledger where reason = 'TERM_REDEMPTION'").fetchone() == (
        "TERM_REDEMPTION", 36_500_000 + 15_000 - tax)
    assert conn.execute("select count(*) from term_position_ledger").fetchone()[0] == 1 + 3 + 1
    check = _check(conn, "terms")
    assert check.ok and "계약 1건(보유 0건)" in check.detail
    assert all(c.ok for c in integrity_report(conn, CAL, FEES, {KODEX.symbol: KODEX})), [
        (c.key, c.detail) for c in integrity_report(conn, CAL, FEES, {KODEX.symbol: KODEX}) if not c.ok]


def test_term_commands(conn, broker, capsys):  # noqa: F811
    broker.set_day(FRI)
    open_books(books(conn), broker, FRI)
    now = lambda: dt.datetime(2026, 11, 20, 10, 0)    # noqa: E731
    assert cli.run(["term", "product-add", "RP", "수시 RP"], environ=ENV, now=now) == 0
    assert cli.run(["term", "product-add", "CP", "어느 회사 CP 91일"], environ=ENV, now=now) == 0
    assert cli.run(["term", "place", "M0001", "1000000", "--rate", "2.5", "--date", "2026-11-20"], environ=ENV, now=now) == 0
    assert cli.run(["term", "place", "M0002", "990000", "--maturity", "2027-02-19", "--maturity-amount", "1000000",
                    "--date", "2026-11-20"], environ=ENV, now=now) == 0
    assert cli.run(["term", "place", "M0002", "990000", "--rate", "3", "--maturity", "2027-02-19",
                    "--date", "2026-11-20"], environ=ENV, now=now) == 1
    assert cli.run(["term", "redeem", "T0001", "--principal", "400000", "--date", "2026-11-20"], environ=ENV, now=now) == 0
    assert cli.run(["term", "products"], environ=ENV, now=now) == 0
    assert cli.run(["term", "list"], environ=ENV, now=now) == 0
    out = capsys.readouterr().out
    assert "M0001 RP" in out.replace("  ", " ") or "M0001  RP" in out
    assert "T0001" in out and "원금 600,000" in out and "T0002" in out and "만기 2027-02-19" in out
    assert "CP·전단채·CD는 만기일과 만기 액면" in out
