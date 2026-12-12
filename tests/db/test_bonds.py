"""채권 종목 등록·조회 (R-134)와 자산별 거래 규칙 표 (R-133), ERD v2.39."""
import datetime as dt
from decimal import Decimal

import psycopg
import pytest

from db.test_ops import URL, D, conn  # noqa: F401
from ministp import __main__ as cli
from ministp import asset_rules, audit, bond_issues, bonds, codes, ops
from ministp.bonds import BondError, BondIssue
from ministp.instruments import AssetType, Market

KTB = BondIssue("KR103501GE64", "국고03250-2906(26-4)", D("2026-06-10"), D("2029-06-10"), Decimal("3.25"))


def test_register_writes_instrument_terms_cashflows_and_audit(conn):  # noqa: F811
    assert bond_issues.register(conn, KTB, "손 입력", "tester") == 1
    inst = ops.load_instruments(conn)[KTB.isin]
    assert (inst.market, inst.asset_type) == (Market.KRX_BOND, AssetType.BOND)
    issue, flows = bond_issues.load(conn, KTB.isin)
    assert issue == KTB and flows == bonds.build_cashflows(KTB)
    assert conn.execute("select count(*), sum(interest), sum(principal) from bond_cashflows").fetchone() == (
        6, Decimal("975"), Decimal("10000"))
    action, target, detail = conn.execute(
        "select action, target, detail from audit_log order by id desc limit 1").fetchone()
    assert (action, target, detail["version"], detail["cashflows"]) == ("BOND_ISSUE", KTB.isin, 1, 6)
    assert codes.check(conn) == []


def test_a_refused_issue_leaves_nothing(conn):  # noqa: F811
    from dataclasses import replace
    with pytest.raises(BondError, match="물가연동"):
        bond_issues.register(conn, replace(KTB, inflation_linked=True), "손 입력", "tester")
    with pytest.raises(BondError, match="출처"):
        bond_issues.register(conn, KTB, " ", "tester")
    assert conn.execute("select count(*) from bond_issues").fetchone()[0] == 0
    assert KTB.isin not in ops.load_instruments(conn)


def test_correcting_terms_adds_a_version_and_needs_a_reason(conn):  # noqa: F811
    from dataclasses import replace
    bond_issues.register(conn, KTB, "손 입력", "tester")
    fixed = replace(KTB, coupon_rate=Decimal("3.125"))
    with pytest.raises(BondError, match="사유"):
        bond_issues.register(conn, fixed, "손 입력", "tester")
    with pytest.raises(BondError, match="지금 조건과 같아서"):
        bond_issues.register(conn, KTB, "손 입력", "tester", "다시")
    with pytest.raises(BondError, match="종목명은 바꾸지 못해요"):
        bond_issues.register(conn, replace(fixed, name="다른 이름"), "손 입력", "tester", "이름 변경")
    assert bond_issues.register(conn, fixed, "KIS 기본조회", "tester", "표면이율 오타") == 2
    issue, flows = bond_issues.load(conn, KTB.isin)
    assert issue.coupon_rate == Decimal("3.125") and flows[0].interest == Decimal("156.25")
    assert [(r[0], r[5]) for r in bond_issues.history(conn, KTB.isin)] == [(1, ""), (2, "표면이율 오타")]


def test_a_symbol_that_is_not_a_bond_cannot_become_one(conn):  # noqa: F811
    from dataclasses import replace
    conn.execute("insert into instruments (symbol, name, market, asset_type) values ('KR7005930003', '삼성전자', 'KOSPI', 'STOCK')")
    with pytest.raises(BondError, match="채권이 아닌 종목"):
        bond_issues.register(conn, replace(KTB, isin="KR7005930003"), "손 입력", "tester")


def test_bond_tables_are_append_only_and_checked(conn):  # noqa: F811
    bond_issues.register(conn, KTB, "손 입력", "tester")
    for stmt in ("update bond_issues set coupon_rate = 9", "delete from bond_cashflows", "truncate asset_rules",
                 "update asset_rules set settle_days = 1", "truncate bond_issues cascade"):
        with pytest.raises(psycopg.Error):
            conn.execute(stmt)
    for stmt in ("insert into instruments values ('KR1035017X00', '시장이 틀린 채권', 'KOSPI', 'BOND')",
                 "insert into instruments values ('123456', '자산이 틀린 종목', 'KRX_BOND', 'STOCK')",
                 "insert into bond_issues (isin, version, name, bond_class, issue_date, maturity_date, coupon_rate,"
                 " interest_months, interest_type, day_count, source, created_by) values"
                 " ('KR103501GE64', 2, 'x', 'KTB', '2026-06-10', '2029-06-10', 3, 6, 'COUPON', 'ACT_ACT', 's', 'u')"):
        with pytest.raises(psycopg.Error):          # 마지막 줄: 2번째 버전인데 사유가 없음
            conn.execute(stmt)


def test_a_stored_cashflow_that_differs_from_the_terms_stops_the_load(conn):  # noqa: F811
    """표가 조건과 어긋나면(손으로 넣은 행 등) 그 종목을 쓰지 않아요. 틀린 경과이자로 전표를 만들지 않으려고요."""
    conn.execute("insert into instruments values (%s, %s, 'KRX_BOND', 'BOND')", (KTB.isin, KTB.name))
    conn.execute(
        "insert into bond_issues (isin, version, name, bond_class, issue_date, maturity_date, coupon_rate,"
        " interest_months, interest_type, day_count, source, created_by) values"
        " (%s, 1, %s, 'KTB', '2026-06-10', '2029-06-10', 3.25, 6, 'COUPON', 'ACT_ACT', 's', 'u')", (KTB.isin, KTB.name))
    conn.execute("insert into bond_cashflows values (%s, 1, 1, '2026-06-10', '2029-06-10', 975, 10000)", (KTB.isin,))
    with pytest.raises(BondError, match="다시 만든 표와 달라요"):
        bond_issues.load(conn, KTB.isin)
    with pytest.raises(BondError, match="등록되지 않은"):
        bond_issues.load(conn, "KR0000000000")


def test_asset_rules_table_carries_the_code_rules(conn):  # noqa: F811
    rows = conn.execute("select asset_type, effective_from, qty_unit, price_base, settle_days, qty_name, note"
                        " from asset_rules order by asset_type, effective_from").fetchall()
    assert sorted(map(tuple, rows)) == sorted(asset_rules.table())


def test_bond_command_adds_shows_and_computes(conn, capsys):  # noqa: F811
    kw = dict(environ={"MINISTP_DATABASE_URL": URL})
    run = lambda *a: cli.run(list(a), now=lambda: dt.datetime(2026, 12, 14, 10, 0), **kw)   # noqa: E731
    assert run("bond", "list") == 0 and "등록된 채권 종목이 없어요" in capsys.readouterr().out
    assert run("bond", "add", KTB.isin, KTB.name, "--issue-date", "20260610", "--maturity", "20290610",
               "--coupon", "3.25") == 0
    assert "v1" in capsys.readouterr().out
    assert run("bond", "show", KTB.isin) == 0
    out = capsys.readouterr().out
    assert "호가단위 0.5원" in out and out.count("162.5000") == 6
    assert run("bond", "accrued", KTB.isin, "100000000", "--date", "20261214", "--price", "10150.0") == 0
    out = capsys.readouterr().out
    assert "경과이자 35,714원" in out and "체결금액 101,500,000원 = 채권 101,464,286 + 경과이자 35,714" in out
    assert run("bond", "accrued", KTB.isin, "1500") != 0                       # 1,000원 단위가 아님
    assert run("bond", "add", KTB.isin, KTB.name, "--issue-date", "20260610", "--maturity", "20290610",
               "--coupon", "3.5") != 0                                         # 사유 없이 다시 등록
    last = conn.execute("select action, outcome from audit_log order by id desc limit 1").fetchone()
    assert last == ("BOND_ISSUE", "REFUSED")
