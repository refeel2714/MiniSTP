"""기초 잔고 (R-110, ERD v2.20): 법인 장부가로 계좌의 원장 첫날을 업로드로 올려요."""
import csv

import pytest

from db.test_ops import CAL, FEES, D, broker, conn  # noqa: F401
from ministp import accounts, erp, ops
from ministp import upload as up
from ministp.broker.base import recon_items

DAY = D("2026-11-20")
TODAY = D("2026-11-30")
HEAD = ["계좌ID", "기준일", "종목코드", "수량", "장부금액", "증권사매입금액"]


@pytest.fixture(autouse=True)
def a2(conn):  # noqa: F811
    accounts.add_account(conn, "A0002", "C0001", "이관 계좌", credential_ref="KIS_2", opened_on=D("2026-11-02"))


def books(conn):  # noqa: F811
    return ops.load_books(conn, CAL, FEES, "A0002")


def _file(path, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        csv.writer(fh).writerows([HEAD] + rows)
    return path


def _apply(conn, path):
    return up.apply(conn, path, TODAY, calendar=CAL, fees=FEES)


def test_the_company_book_value_opens_the_ledger_once(conn, tmp_path):
    f = _file(tmp_path / "기초.csv", [["A0002", "2026-11-20", "", "", "10,000,000", ""],
                                      ["A0002", "2026-11-20", "069500", "10", "800000", "790000"]])
    preview = up.check(conn, f, TODAY, calendar=CAL, fees=FEES)
    assert [r.action for r in preview.results] == ["NEW", "NEW"] and not preview.errors
    assert [r.key for r in preview.results if r.warning] == ["A0002:069500"]
    assert not conn.execute("select 1 from ledger_events").fetchone()          # 미리보기는 남기지 않아요
    done = _apply(conn, f)
    assert done.applied
    row = conn.execute("select opening_date, cash, positions, last_seq - first_seq from account_openings").fetchone()
    assert row == (DAY, 10_000_000, 1, 1)
    b = books(conn)
    assert b.ledger.position("069500").book_cost == 800_000 and b.ledger.cash_balance() == 10_000_000
    assert b.ledger.broker_book_cost("069500") == 790_000                     # 일 대사는 증권사 기준으로 비교
    assert ops.is_opened(b)
    again = up.check(conn, f, TODAY, calendar=CAL, fees=FEES)
    assert {r.action for r in again.results} == {"SAME"}                       # 같은 파일은 그대로
    changed = _file(tmp_path / "다시.csv", [["A0002", "2026-11-20", "069500", "10", "810000", ""]])
    out = up.check(conn, changed, TODAY, calendar=CAL, fees=FEES)
    assert "이미 올렸어요" in out.errors[0].message
    assert erp.export(conn, None, DAY, DAY, account_id="A0002").lines == []                       # 기초 전표는 ERP로 내지 않아요
    assert {r[0] for r in conn.execute("select kind from journal_entries")} == {"DEPOSIT", "OPENING"}
    assert conn.execute("select count(*) from audit_log where action = 'OPEN'").fetchone()[0] == 1


def test_a_ledger_that_already_started_is_refused(conn, broker, tmp_path):  # noqa: F811
    broker.set_day(DAY)
    ops.open_books(books(conn), broker, DAY)
    f = _file(tmp_path / "기초.csv", [["A0002", "2026-11-20", "", "", "1000", ""]])
    out = up.check(conn, f, TODAY, calendar=CAL, fees=FEES)
    assert "이미 시작됐어요" in out.errors[0].message


@pytest.mark.parametrize("row, what", [
    (["A0002", "2026-11-21", "", "", "1000", ""], "영업일이 아니에요"),             # 토요일
    (["A0002", "2026-12-01", "", "", "1000", ""], "오늘까지"),
    (["A0002", "2026-11-20", "", "3", "1000", ""], "수량·증권사매입금액을 넣지 않아요"),
    (["A0002", "2026-11-20", "999999", "3", "1000", ""], "등록되지 않은 종목"),
    (["A0002", "2026-11-20", "069500", "", "1000", ""], "수량은 1 이상"),
    (["A9999", "2026-11-20", "", "", "1000", ""], "A9999"),
])
def test_rows_that_cannot_open_a_ledger(conn, tmp_path, row, what):
    out = up.check(conn, _file(tmp_path / "x.csv", [row]), TODAY, calendar=CAL, fees=FEES)
    assert len(out.errors) == 1 and what in out.errors[0].message


def test_one_date_per_account(conn, tmp_path):
    f = _file(tmp_path / "x.csv", [["A0002", "2026-11-19", "", "", "1000", ""],
                                   ["A0002", "2026-11-20", "069500", "1", "80000", ""]])
    out = up.check(conn, f, TODAY, calendar=CAL, fees=FEES)
    assert len(out.errors) == 1 and "모든 행이 같아야" in out.errors[0].message


def test_the_recon_compares_the_broker_with_the_gap_taken_off_and_a_sell_takes_its_share(conn, tmp_path):
    from ministp.broker.base import BrokerBalance, BrokerPosition
    from ministp.ledger import Side
    _apply(conn, _file(tmp_path / "기초.csv", [["A0002", "2026-11-20", "", "", "5000000", ""],
                                              ["A0002", "2026-11-20", "069500", "10", "800000", "790000"]]))
    b = books(conn)
    bal = BrokerBalance({"069500": BrokerPosition("069500", 10, 790_000)}, 5_000_000, 5_000_000)
    items = {(i.item, i.key): (i.internal, i.broker) for i in recon_items(b.ledger, bal)}
    assert items[("BOOK_COST", "069500")] == (790_000, 790_000)
    b.ledger.execute("E1", D("2026-11-23"), "069500", Side.SELL, 4, 85_000)
    assert b.ledger.position("069500").book_cost == 480_000                    # 800,000 × 6/10
    assert b.ledger.broker_book_cost("069500") == 474_000                     # 790,000 × 6/10
    b.ledger.execute("E2", D("2026-11-23"), "069500", Side.SELL, 6, 85_000)
    assert b.ledger.broker_book_cost("069500") == 0 and b.ledger.positions() == {}
