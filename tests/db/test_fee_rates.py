"""계좌별 수수료율 (R-111, ERD v2.21): 계좌마다 적용시작일이 있는 위탁수수료율, 체결일 기준으로 적용해요."""
import csv
from decimal import Decimal

import psycopg
import pytest

from db.test_ops import CAL, FEES, D, conn  # noqa: F401
from ministp import accounts, fee_rates, ops, queries
from ministp import upload as up
from ministp.ledger import Side

TODAY = D("2026-11-30")
HEAD = ["계좌ID", "적용시작일", "수수료율(%)", "절사단위", "사유"]


@pytest.fixture(autouse=True)
def a2(conn):  # noqa: F811
    accounts.add_account(conn, "A0002", "C0001", "협의 수수료 계좌", credential_ref="KIS_2", opened_on=D("2026-11-02"))


def books(conn):  # noqa: F811
    return ops.load_books(conn, CAL, FEES, "A0002")


def _file(path, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        csv.writer(fh).writerows([HEAD] + rows)
    return path


def _check(conn, f):
    return up.check(conn, f, TODAY, calendar=CAL, fees=FEES)


def _apply(conn, f):
    return up.apply(conn, f, TODAY, calendar=CAL, fees=FEES)


def test_the_rate_in_force_on_the_trade_date_sets_the_commission(conn, tmp_path):
    f = _file(tmp_path / "수수료.csv", [["A0002", "2026-11-24", "0.0035", "1", "2027 협의 수수료"]])
    preview = _check(conn, f)
    assert [r.action for r in preview.results] == ["NEW"] and not preview.errors
    assert preview.results[0].warning                                          # 오늘보다 앞선 날
    assert _apply(conn, f).applied
    b = books(conn)
    b.ledger.deposit(D("2026-11-20"), 10_000_000)
    b.ledger.execute("E1", D("2026-11-23"), "069500", Side.BUY, 10, 80_005)   # 기본값 0.015%, 10원 절사
    b.ledger.execute("E2", D("2026-11-24"), "069500", Side.BUY, 10, 80_005)   # 계좌 0.0035%, 1원 절사
    assert b.ledger.execution_result("E1").commission == 120                              # 800,050 × 0.015% = 120.0075
    assert b.ledger.execution_result("E2").commission == 28                               # 800,050 × 0.0035% = 28.00175
    again = books(conn)                                                         # 다시 읽어도 같은 수수료
    assert again.ledger.execution_result("E1").commission == 120 and again.ledger.execution_result("E2").commission == 28
    assert _check(conn, f).results[0].action == "SAME"
    assert conn.execute("select count(*) from audit_log where action = 'FEE_RATE'").fetchone()[0] == 1
    later = _file(tmp_path / "늦게.csv", [["A0002", "2026-11-24", "0.004", "", ""]])
    out = _check(conn, later)
    assert "2026-11-24까지 체결이 있어요" in out.errors[0].message               # 이미 체결된 날은 못 바꿔요


def test_a_future_date_uploaded_again_replaces_the_earlier_row(conn, tmp_path):
    _apply(conn, _file(tmp_path / "a.csv", [["A0002", "2026-12-14", "0.01", "10", "예정"]]))
    out = _apply(conn, _file(tmp_path / "b.csv", [["A0002", "2026-12-14", "0.012", "10", "정정"]]))
    assert [r.action for r in out.results] == ["CHANGE"]
    assert out.results[0].changes["rate"] == ["0.01", "0.012"]
    assert [(r.effective_from, r.percent) for r in fee_rates.history(conn, "A0002")] == [
        (D("2026-12-14"), Decimal("0.012"))]
    assert len(fee_rates.history(conn, "A0002", all_rows=True)) == 2            # 이력은 남아요
    sched = fee_rates.for_account(conn, FEES, "A0002")
    assert sched.commission_on(D("2026-12-11")) == (FEES.commission_rate, 10)
    assert sched.commission_on(D("2026-12-14")) == (Decimal("0.00012"), 10)
    ds = queries.account_fee_rates(conn, FEES, "A0002", TODAY)
    assert [r[-1] for r in ds.rows] == ["적용 중", "대신됨", "예정"]
    assert ds.rows[0][1] == "0.015%"
    with pytest.raises(psycopg.Error, match="append-only"):
        conn.execute("update account_fee_rates set commission_rate = 0")


@pytest.mark.parametrize("row, what", [
    (["A0002", "2026-12-01", "1", "", ""], "1% 미만"),
    (["A0002", "2026-12-01", "0.00015", "", ""], "넷째 자리"),
    (["A0002", "2026-12-01", "abc", "", ""], "퍼센트 숫자"),
    (["A0002", "2026-12-01", "0.015", "5", ""], "1, 10, 100원"),
    (["A9999", "2026-12-01", "0.015", "", ""], "A9999"),
    (["A0002", "", "0.015", "", ""], "필수 칸"),
])
def test_rows_that_cannot_set_a_rate(conn, tmp_path, row, what):
    out = _check(conn, _file(tmp_path / "x.csv", [row]))
    assert len(out.errors) == 1 and what in out.errors[0].message


def test_accounts_without_rows_keep_the_system_rate(conn):
    assert fee_rates.for_account(conn, FEES, "A0002") == FEES
    assert fee_rates.parse_percent("0.015%") == Decimal("0.00015")
