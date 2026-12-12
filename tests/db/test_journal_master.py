"""분개 모형·계정과목 관리 (R-153, ERD v2.46): 원장은 기본 계정, 분개 조회·ERP 전표는 관리하는 모형의 계정."""
import datetime as dt

import psycopg
import pytest

from db.test_ops import CAL, FEES, D, conn  # noqa: F401
from ministp import audit, erp
from ministp import company_chart as cc
from ministp import journal_master as jm
from ministp import queries as q
from ministp.sample import build_sample
from ministp.accounting import Account
from ministp.ops import load_books
from ministp.store.integrity import integrity_report

ADMIN = ("CLI", "choi.cfo")          # 샘플의 권한 관리자
START = D("2026-09-01")


def _span(conn):
    return conn.execute("select min(date), max(date) from journal_entries").fetchone()


def _etf_buy_template(conn, today):
    """ETF 매수 체결만 FVPL 금융자산(ETF) 세목으로."""
    sub = jm.add_account(conn, "1100", "FVPL 금융자산(ETF)", today)
    t = jm.add_template(conn, "JT-2101", "ETF 매수 체결", today, asset="ETF", effective_from=START, reason="ETF 따로 관리")
    seq = next(ln.seq for ln in t.lines if ln.base == "1100")
    return sub, jm.set_line(conn, t.code, seq, sub.code, today, reason="ETF 세목", effective_from=START)


def test_a_new_database_has_nothing_to_manage_and_every_template_is_the_code(conn):
    book = jm.Book(conn)
    assert book.empty
    ts = book.templates(D("2026-11-30"))
    assert [t.code for t in ts] == [t.code for t in jm.TEMPLATES]
    assert all(t.changed_lines == 0 and t.in_use and t.version_id is None for t in ts)
    assert conn.execute("select count(*) from accounts_chart where parent_code is not null").fetchone()[0] == 0


def test_a_sub_account_takes_the_next_digit_and_the_parent_side(conn):
    build_sample(conn, CAL, FEES, days=1, seed=3)
    today = D("2026-11-30")
    with audit.acting_as(*ADMIN):
        a = jm.add_account(conn, "1100", "FVPL 금융자산(코스닥)", today)
        b = jm.add_account(conn, "1100", "FVPL 금융자산(ETF)", today)
        assert (a.code, a.normal_side, a.parent) == ("1101", "D", "1100") and b.code == "1102"
        with pytest.raises(jm.MasterError, match="세목은 기본 계정 바로 아래"):
            jm.add_account(conn, "1101", "더 아래", today)
        with pytest.raises(jm.MasterError, match="같은 계정명"):
            jm.add_account(conn, "4010", "FVPL 금융자산(ETF)", today)
        with pytest.raises(jm.MasterError, match="원장이 분개하는 기본 계정"):
            jm.set_account(conn, "1100", today, reason="끄기", in_use=False)
        jm.set_account(conn, "1010", today, reason="법인 용어", name="증권사 예치금")
        jm.set_account(conn, "1102", today, reason="안 씀", in_use=False)
    assert jm.chart_account(conn, "1010").name == "증권사 예치금"
    assert conn.execute("select name from accounts_chart where code = '1010'").fetchone()[0] == "증권예치금"   # 원래 행 그대로
    assert not jm.chart_account(conn, "1102").in_use
    assert [r[1] for r in jm.account_history(conn, "1010")] == ["증권사 예치금"]
    assert audit.rows(conn, action="CHART_ACCOUNT_SET")
    with pytest.raises(psycopg.Error, match="append-only"):
        conn.execute("update accounts_chart_history set name = 'x'")
    conn.rollback()
    with pytest.raises(psycopg.Error, match="sub-account"):      # DB도 세목 아래 세목은 거부
        conn.execute("insert into accounts_chart (code, name, normal_side, in_use, parent_code)"
                     " values ('1103', 'x', 'C', true, '1100')")
    conn.rollback()


def test_a_user_template_shows_an_etf_buy_on_its_sub_account_and_the_ledger_stays_the_same(conn):
    build_sample(conn, CAL, FEES, days=6, seed=3)
    first, last = _span(conn)
    before = erp.export(conn, None, first, last)
    stored = conn.execute("select count(*), sum(debit) from journal_lines").fetchone()
    with audit.acting_as(*ADMIN):
        sub, t = _etf_buy_template(conn, last)
    assert t.code == "JT-2151" and t.asset == "ETF" and t.changed_lines == 1
    after = erp.export(conn, None, first, last)
    etf = {s for (s,) in conn.execute("select symbol from instruments where asset_type = 'ETF'")}
    assert len(after.lines) == len(before.lines)
    buys = [(a, b) for a, b in zip(before.lines, after.lines) if b.memo.startswith("매수") or "매수" in b.memo]
    moved = [(a, b) for a, b in zip(before.lines, after.lines) if a.erp_code != b.erp_code]
    assert moved, "the sample buys an ETF"
    for a, b in moved:          # ETF 매수의 1100 차변 줄만 1101로, 금액·전표 번호는 그대로
        assert (a.erp_code, b.erp_code, b.ministp_accounts) == ("1100", sub.code, sub.code)
        assert (a.doc_no, a.debit, a.credit) == (b.doc_no, b.debit, b.credit) and b.symbol in etf and b.debit
    assert buys and any(b.symbol not in etf and b.erp_code == "1100" for _, b in buys if b.debit and b.ministp_accounts.startswith("110"))
    # 원장 저장값과 무결성 검사는 그대로
    assert conn.execute("select count(*), sum(debit) from journal_lines").fetchone() == stored
    bad = [c for c in integrity_report(conn, CAL, FEES, load_books(conn, CAL, FEES).instruments) if not c.ok]
    assert not bad, bad
    # 분개 조회는 원장 계정 옆에 세목을 보여 줘요
    seq = conn.execute("select e.event_seq from journal_entries e join journal_lines l using (entry_id)"
                       " join ledger_events v on v.seq = e.event_seq where e.kind = 'EXECUTION' and l.account_code = '1100'"
                       " and l.debit > 0 and v.payload->>'symbol' = any(%s) order by 1 limit 1", (sorted(etf),)).fetchone()[0]
    journal, _ = q.event_journal(conn, seq)
    line = next(r for r in journal.records() if r["account_code"] == "1100")
    assert (line["sub_account"], line["sub_account_name"]) == (sub.code, "FVPL 금융자산(ETF)")


def test_a_company_can_map_the_sub_account_and_falls_back_to_the_base_account(conn):
    build_sample(conn, CAL, FEES, days=6, seed=3)
    first, last = _span(conn)
    with audit.acting_as(*ADMIN):
        sub, _ = _etf_buy_template(conn, last)
    for code, name, side in (("1110300", "예치금", "D"), ("1130100", "FVPL", "D"), ("1130120", "FVPL ETF", "D"),
                             ("2100", "미지급", "C"), ("9000", "기타", "D")):
        cc.add_account(conn, "C0001", code, name, side, True, START, "시험")
    for m in (a.code for a in Account if a.code not in ("1100", "2010")):
        cc.set_account_map(conn, "C0001", m, "9000", START, "시험")
    cc.set_account_map(conn, "C0001", "1100", "1130100", START, "시험")
    cc.set_account_map(conn, "C0001", "2010", "2100", START, "시험")
    cc.set_erp_setting(conn, "C0001", "SA", "KRW", START, "시험")
    r = erp.export(conn, None, first, last)
    assert not any(ln.erp_code == "1130120" for ln in r.lines)
    assert any(ln.ministp_accounts == sub.code and ln.erp_code == "1130100" for ln in r.lines)    # 세목 매핑 없음 → 기본
    cc.set_account_map(conn, "C0001", sub.code, "1130120", START, "시험")
    r = erp.export(conn, None, first, last)
    assert {ln.erp_code for ln in r.lines if ln.ministp_accounts == sub.code} == {"1130120"}
    assert {ln.erp_code for ln in r.lines if ln.ministp_accounts == "1100"} == {"1130100"}


def test_template_writes_keep_history_and_refuse_what_does_not_fit(conn):
    build_sample(conn, CAL, FEES, days=1, seed=3)
    today = D("2026-11-30")
    with audit.acting_as(*ADMIN):
        sub, t = _etf_buy_template(conn, today)
        with pytest.raises(jm.MasterError, match="같은 조건"):
            jm.add_template(conn, "JT-2101", "ETF 매수 체결 둘", today, asset="ETF")
        with pytest.raises(jm.MasterError, match="같은 이벤트명"):
            jm.add_template(conn, "JT-2101", "매수 체결", today, market="코스닥")
        with pytest.raises(jm.MasterError, match="조건이 JT-2101와 같아요"):
            jm.add_template(conn, "JT-2101", "또 매수", today)
        with pytest.raises(jm.MasterError, match="종목이 없는 전표"):
            jm.add_template(conn, "JT-1001", "코스닥 입금", today, market="코스닥")
        with pytest.raises(jm.MasterError, match="원 전표의 계정"):
            jm.add_template(conn, "JT-4001", "코스닥 환입", today, market="코스닥")
        with pytest.raises(jm.MasterError, match=r"기본 계정\(1100\)이나 그 세목만"):
            jm.set_line(conn, "JT-2101", 1, "1010", today, reason="x")
        with pytest.raises(jm.MasterError, match="기본 모형이라 지우거나"):
            jm.set_template(conn, "JT-2101", today, reason="x", in_use=False)
        with pytest.raises(jm.MasterError, match="모형 JT-2151의 줄이 써요"):
            jm.set_account(conn, sub.code, today, reason="끄기", in_use=False)
        renamed = jm.set_template(conn, "JT-2101", today, reason="법인 용어", name="주식 매수 체결")
        assert renamed.name == "주식 매수 체결" and renamed.lines == jm.code_lines("JT-2101")
        later = today + dt.timedelta(days=3)
        gone = jm.set_template(conn, t.code, today, reason="안 씀", in_use=False, effective_from=later)
        assert not gone.in_use
        jm.set_account(conn, sub.code, later, reason="이제 끄기", in_use=False)
    book = jm.Book(conn)
    assert book.pick("JT-2101", today, "ETF", "KOSPI").code == "JT-2151"
    assert book.pick("JT-2101", later, "ETF", "KOSPI").code == "JT-2101"
    assert book.template("JT-2101", START).name == "매수 체결"                # 지난 날은 그때 이름
    assert [v.in_use for v in jm.history(conn, t.code)] == [False, True, True]
    assert [a for a, in conn.execute("select action from audit_log where action like 'TEMPLATE%' order by id")] == [
        "TEMPLATE_ADD", "TEMPLATE_SET", "TEMPLATE_SET", "TEMPLATE_SET"]
    with pytest.raises(psycopg.Error, match="neither"):        # DB도 기본 계정·세목 밖의 계정은 거부
        vid = conn.execute("select max(id) from journal_template_versions").fetchone()[0]
        conn.execute("insert into journal_template_lines (version_id, seq, side, base_account, account_code, amount)"
                     " values (%s, 99, 'D', '1100', '1010', 'x')", (vid,))
    conn.rollback()


def test_a_pair_that_both_fit_a_zero_gain_sale_is_reported_when_only_one_side_moves(conn):
    build_sample(conn, CAL, FEES, days=1, seed=3)
    today = D("2026-11-30")
    with audit.acting_as(*ADMIN):
        sub = jm.add_account(conn, "1100", "FVPL 금융자산(ETF)", today)
        t = jm.add_template(conn, "JT-2102", "ETF 매도 체결 이익", today, asset="ETF")
        seq = next(ln.seq for ln in t.lines if ln.base == "1100")
        jm.set_line(conn, t.code, seq, sub.code, today, reason="ETF")
        assert t.code == "JT-2151" and any("JT-2151" in p for p in jm.Book(conn).conflicts(today))
        u = jm.add_template(conn, "JT-2103", "ETF 매도 체결 손실", today, asset="ETF")
        jm.set_line(conn, u.code, next(ln.seq for ln in u.lines if ln.base == "1100"), sub.code, today, reason="ETF")
    assert jm.Book(conn).conflicts(today) == []


def test_without_the_admin_right_nothing_changes(conn):
    build_sample(conn, CAL, FEES, days=1, seed=3)
    with audit.acting_as("CLI", "nobody"):
        with pytest.raises(jm.MasterError, match="권한"):
            jm.add_account(conn, "1100", "x", D("2026-11-30"))
    assert conn.execute("select count(*) from accounts_chart_history").fetchone()[0] == 0


def test_the_migration_renumbers_old_codes_in_company_template_maps():
    # 12/12 다시 채번: 운영 DB에 이미 올린 모형매핑이 있으면 옛 두 자리 코드를 새 코드로 바꾸고, 그 뒤로는 고칠 수 없어요.
    import os

    from db.test_multi_account import _restore_v1_1
    from ministp.store import migrate as mg
    url = os.environ["MINISTP_TEST_DATABASE_URL"]
    _restore_v1_1()
    with psycopg.connect(url, autocommit=True) as c:
        every = mg.discover()
        mg.migrate(c, [m for m in every if m.version < 46])
        cid = c.execute("select company_id from companies order by company_id limit 1").fetchone()[0]
        c.execute("insert into company_template_maps (company_id, template_code, side, ministp_account, company_account,"
                  " effective_from, created_by) values (%s, 'JT-04', 'C', '4010', '4110', '2026-09-01', 't'),"
                  " (%s, 'JT-49', 'D', '1020', '1120', '2026-09-01', 't')", (cid, cid))
        [report] = mg.migrate(c, [m for m in every if m.version <= 46])   # 0046만 (뒤 번호는 따로 시험)
        assert report.migration.version == 46
        mg.migrate(c, every)   # 뒤 번호(0047~)까지 올려도 바뀐 코드는 그대로예요
        assert sorted(r[0] for r in c.execute("select template_code from company_template_maps")) == ["JT-2102", "JT-2122"]
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match="append-only"):
            c.execute("update company_template_maps set template_code = 'JT-2103'")
        with pytest.raises(psycopg.errors.CheckViolation):
            c.execute("insert into company_template_maps (company_id, template_code, side, ministp_account, company_account,"
                      " effective_from, created_by) values (%s, 'JT-04', 'C', '4010', '4110', '2026-09-01', 't')", (cid,))
