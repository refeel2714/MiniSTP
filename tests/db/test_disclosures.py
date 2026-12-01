"""공시 기준선과 보고 일정 (R-113, ERD v2.23): 체결일 기준으로 지분율이 기준선을 넘은 날을 찾아 기한을 남겨요."""
import datetime as dt
from decimal import Decimal

import psycopg
import pytest

from db.test_ops import CAL, FEES, D, conn  # noqa: F401
from ministp import accounts, codes, disclosures as ds, ops
from ministp.instruments import AssetType, Instrument, Market
from ministp.ledger import Side

SAMSUNG = Instrument("005930", "삼성전자", Market.KOSPI, AssetType.STOCK)
TODAY = D("2026-11-30")


@pytest.fixture(autouse=True)
def setup(conn):  # noqa: F811
    ops.add_instrument(conn, SAMSUNG)
    load = conn.execute(
        "insert into master_loads (base_date, fetched_at, kospi_sha256, kosdaq_sha256, rows_total, rows_new,"
        " rows_changed, rows_delisted) values ('2026-11-01', now(), repeat('a', 64), repeat('b', 64), 1, 1, 0, 0)"
        " returning load_id").fetchone()[0]
    conn.execute("insert into instrument_master (symbol, valid_from, load_id, listed, isin, name, market, sec_group, lot,"
                 " par_value, listed_shares_k, preferred, spac, halted, liquidation, managed, warning) values"
                 " ('005930', '2026-11-01', %s, true, 'KR7005930003', '삼성전자', 'KOSPI', 'ST', 1, 100, 1, '', false,"
                 " false, false, false, '')", (load,))                       # 상장주식수 1,000주: 10주 = 1%
    accounts.add_account(conn, "A0002", "C0001", "둘째 계좌", credential_ref="KIS_2", opened_on=D("2026-11-02"))
    for acct in ("A0001", "A0002"):
        ops.load_books(conn, CAL, FEES, acct).ledger.deposit(D("2026-11-20"), 100_000_000)


def trade(conn, acct, day, qty, eid):  # noqa: F811
    b = ops.load_books(conn, CAL, FEES, acct)
    b.ledger.execute(eid, day, "005930", Side.BUY if qty > 0 else Side.SELL, abs(qty), 50_000)


def current(conn):  # noqa: F811
    return [(e.symbol, e.rule_code, e.kind, str(e.after_pct), e.due_date) for e in ds.events(conn)]


def test_seed_rules_and_codes(conn):  # noqa: F811
    rules = ds.rules_on(conn, TODAY, in_use_only=False)
    assert [(r.code, r.method, r.threshold, r.step, r.in_use) for r in rules] == [
        ("LARGE_HOLDING", "CROSS_STEP", 5, 1, True), ("MAJOR_HOLDER", "CROSS_ANY", 10, None, True),
        ("MERGER_FILING", "CROSS_UP", 15, None, False)]
    assert ds.due_on(conn, "LARGE_HOLDING", None, TODAY).text == "5영업일"
    assert ds.due_on(conn, "LARGE_HOLDING", "PASSIVE", TODAY).text == "다음 달 10일"
    assert ds.due_on(conn, "MAJOR_HOLDER", "PASSIVE", TODAY).text == "5영업일"           # 목적 행이 없으면 ANY
    assert codes.check(conn) == []
    for stmt in ("update disclosure_rules set method = 'CROSS_UP'", "delete from disclosure_dues",
                 "truncate disclosure_events cascade"):
        with pytest.raises(psycopg.Error):
            conn.execute(stmt)
    with pytest.raises(psycopg.errors.CheckViolation):                               # 변동폭은 CROSS_STEP에만
        conn.execute("insert into disclosure_rule_versions (rule_code, effective_from, name, threshold_pct, step_pct,"
                     " basis, in_use, reason, set_by) values ('MAJOR_HOLDER', '2026-12-01', 'x', 10, 1, 'b', true, 'r', 't')")


def test_crossing_two_accounts_and_the_due_by_purpose(conn):  # noqa: F811
    trade(conn, "A0001", D("2026-11-23"), 30, "E1")
    assert ds.scan(conn, CAL, D("2026-11-23")).found == []                             # 3%: 아무것도 없음
    trade(conn, "A0002", D("2026-11-24"), 25, "E2")                                    # 법인 전체 5.5%
    r = ds.scan(conn, CAL, D("2026-11-24"), by="daily")
    assert [(e.rule_code, e.kind, e.before_pct, e.after_pct, e.due_date) for e in r.found] == [
        ("LARGE_HOLDING", "UP", Decimal("3.0000"), Decimal("5.5000"), D("2026-12-01"))]   # 5영업일
    assert ds.summary(r.found)[0].startswith("공시 E00001: C0001 005930 대량보유 5% 넘음 (3% → 5.5%)")
    assert ds.scan(conn, CAL, D("2026-11-24")).found == []                             # 다시 해도 한 번만
    trade(conn, "A0001", D("2026-11-25"), 3, "E3")                                     # 5.8%: 변동폭 1%p 안
    assert ds.scan(conn, CAL, D("2026-11-25")).found == []
    ds.set_purpose(conn, "C0001", "PASSIVE", TODAY, reason="단순투자", effective_from=D("2026-11-26"))
    trade(conn, "A0001", D("2026-11-26"), 10, "E4")                                    # 6.8%: 5.5에서 1.3%p
    r = ds.scan(conn, CAL, D("2026-11-26"))
    assert [(e.kind, e.purpose, e.base_pct, e.due_date) for e in r.found] == [
        ("STEP", "PASSIVE", Decimal("5.5000"), D("2026-12-10"))]                     # 다음 달 10일
    assert conn.execute("select count(*) from audit_log where action = 'DISCLOSE_SCAN'").fetchone()[0] == 2


def test_rescanning_a_day_supersedes_and_none_clears(conn):  # noqa: F811
    trade(conn, "A0001", D("2026-11-24"), 55, "E1")
    first = ds.scan(conn, CAL, D("2026-11-24")).found[0]
    trade(conn, "A0001", D("2026-11-24"), -10, "E2")                                   # 같은 날 늦게 들어온 매도 4.5%
    again = ds.scan(conn, CAL, D("2026-11-24")).found
    assert [(e.kind, e.supersedes_id) for e in again] == [("NONE", first.event_id)]
    assert current(conn) == []
    with pytest.raises(ds.DisclosureError, match="대체됐어요"):
        ds.file(conn, first.event_id, D("2026-11-25"), "20261125000123", TODAY)
    with pytest.raises(ds.DisclosureError, match="사유가 없는"):
        ds.skip(conn, again[0].event_id, "x", TODAY)


def test_major_holder_and_down_and_closing(conn):  # noqa: F811
    trade(conn, "A0001", D("2026-11-23"), 110, "E1")                                   # 11%
    found = ds.scan(conn, CAL, D("2026-11-23")).found
    assert sorted((e.rule_code, e.kind) for e in found) == [("LARGE_HOLDING", "UP"), ("MAJOR_HOLDER", "UP")]
    trade(conn, "A0001", D("2026-11-24"), -2, "E2")                                    # 10.8%: 주요주주는 수량 변동마다
    assert [(e.rule_code, e.kind) for e in ds.scan(conn, CAL, D("2026-11-24")).found] == [("MAJOR_HOLDER", "CHANGE")]
    trade(conn, "A0001", D("2026-11-25"), -70, "E3")                                   # 3.8%
    down = ds.scan(conn, CAL, D("2026-11-25")).found
    assert sorted((e.rule_code, e.kind) for e in down) == [("LARGE_HOLDING", "DOWN"), ("MAJOR_HOLDER", "DOWN")]
    e = down[0]
    with pytest.raises(ds.DisclosureError, match="14자리"):
        ds.file(conn, e.event_id, D("2026-11-26"), "123", TODAY)
    closed = ds.file(conn, e.event_id, D("2026-11-26"), "2026-1126-000123", TODAY)
    assert (closed.status, closed.dart_no, closed.open) == ("FILED", "20261126000123", False)
    skipped = ds.skip(conn, down[1].event_id, "특별관계자 합산 착오", TODAY)
    assert skipped.status == "NOT_REQUIRED"
    assert [f[1] for f in ds.filings(conn, e.event_id)] == ["FILED"]
    rows = ds.basis_rows(conn, ds.event(conn, e.event_id))
    assert rows[0][5] == 108 and rows[-1][5] == 38 and rows[-1][1] == "A0001 매도 체결"


def test_related_holdings_count_and_rules_change_by_date(conn):  # noqa: F811
    ds.set_related(conn, "C0001", "005930", "대표이사", 20, TODAY, reason="임원 보유", effective_from=D("2026-11-20"))
    trade(conn, "A0001", D("2026-11-23"), 30, "E1")                                    # 3% + 2% = 5%
    e = ds.scan(conn, CAL, D("2026-11-23")).found[0]
    assert (e.kind, e.after_qty, e.related_qty) == ("UP", 50, 20)
    ds.set_rule(conn, "LARGE_HOLDING", TODAY, reason="제도 개정 가정", threshold="4", effective_from=D("2026-11-25"))
    assert ds.rule(conn, "LARGE_HOLDING", D("2026-11-24")).threshold == 5               # 지난 날은 그대로
    assert ds.rule(conn, "LARGE_HOLDING", D("2026-11-25")).threshold == 4
    assert ds.event(conn, e.event_id).threshold == 5                                    # 사건은 계산한 행을 가리킴
    with pytest.raises(ds.DisclosureError, match="바뀐 값"):
        ds.set_rule(conn, "LARGE_HOLDING", TODAY, reason="같은 값", threshold="4", effective_from=D("2026-11-25"))
    ds.set_due(conn, "LARGE_HOLDING", "GENERAL", "BUSINESS_DAYS", 7, TODAY, reason="가정", effective_from=D("2026-11-25"))
    assert ds.due_on(conn, "LARGE_HOLDING", "GENERAL", D("2026-11-24")).n == 10
    assert ds.due_on(conn, "LARGE_HOLDING", "GENERAL", D("2026-11-25")).n == 7
    new = ds.add_rule(conn, "HALF", "CROSS_UP", "내부 점검선", "2", TODAY, basis="내부 규정", due_kind="CALENDAR_DAYS",
                      due_n=3, effective_from=D("2026-11-01"))
    assert (new.code, new.sort_order) == ("HALF", 4)
    with pytest.raises(ds.DisclosureError, match="변동폭"):
        ds.add_rule(conn, "BAD", "CROSS_STEP", "x", "3", TODAY, basis="b")
    assert codes.check(conn) == []


def test_watch_marks_for_order_lines(conn):  # noqa: F811
    trade(conn, "A0001", D("2026-11-23"), 45, "E1")
    w = ds.watch_on(conn, "C0001", D("2026-11-24"))
    assert ds.marks(w, "005930", 1000, 45, 55) == ("대량보유 5% 넘음 (4.5% → 5.5%)",)
    assert ds.marks(w, "005930", 1000, 45, 49) == ("대량보유 5% 경계 (4.9%, 상장주식수가 천 주 단위라 확인 필요)",)
    assert ds.marks(w, "005930", 1000, 45, 46) == ()
    assert ds.marks(None, "005930", 1000, 45, 55) == ()
