"""Integrity report on a sample database: clean as built, and every kind of damage is named."""
import datetime as dt
import os

import pytest

from ministp import __main__ as cli
from ministp.ops import OpsError, load_books, load_instruments
from ministp.sample import build_sample
from ministp.store import migrate as mg
from ministp.store.integrity import integrity_report

psycopg = pytest.importorskip("psycopg")

from db.test_ops import CAL, FEES  # noqa: E402

URL = os.environ.get("MINISTP_TEST_DATABASE_URL")
pytestmark = [pytest.mark.db, pytest.mark.skipif(not URL, reason="MINISTP_TEST_DATABASE_URL not set")]


@pytest.fixture
def conn():
    with psycopg.connect(URL, autocommit=True) as c:
        build_sample(c, CAL, FEES, days=6, seed=3)
        yield c


def report(conn) -> dict:
    return {c.key: c for c in integrity_report(conn, CAL, FEES, load_instruments(conn))}


class damaged:
    """Run statements that damage the ledger inside a transaction that is always rolled back."""
    def __init__(self, conn, *statements):
        self.conn, self.statements = conn, statements

    def __enter__(self):
        self.tx = self.conn.transaction(force_rollback=True)
        self.tx.__enter__()
        try:
            for s in self.statements:
                self.conn.execute(s)
        except BaseException as e:
            self.tx.__exit__(type(e), e, e.__traceback__)
            raise
        return self.conn

    def __exit__(self, *exc):
        return self.tx.__exit__(*exc)


def test_a_database_built_by_the_real_operations_is_clean(conn):
    r = report(conn)
    assert list(r) == ["events", "guards", "balanced", "audit", "rights", "transfers", "master", "erp", "journal", "accounts", "positions", "cash", "closes", "dividends", "movements", "adjustments", "bonds", "terms", "ties", "cost_rule", "book_journal"]
    assert all(c.ok for c in r.values()), [c for c in r.values() if not c.ok]
    assert "빈 번호 없음" in r["events"].detail and "134개 테이블" in r["guards"].detail and "마감일 잠금" in r["guards"].detail


def test_the_report_only_reads(conn):
    before = mg.fingerprint(conn)
    report(conn)
    assert mg.fingerprint(conn) == before
    assert conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE


def test_a_switched_off_guard_is_named(conn):
    with damaged(conn, "alter table cash_ledger disable trigger cash_ledger_append_only"):
        r = report(conn)
        assert not r["guards"].ok and "cash_ledger_append_only" in r["guards"].detail
        assert r["cash"].ok          # nothing was changed yet: only the guard is off
    assert report(conn)["guards"].ok


def test_a_changed_cash_row_is_found_and_stops_every_command(conn):
    with damaged(conn, "alter table cash_ledger disable trigger cash_ledger_append_only",
                 "update cash_ledger set amount = amount + 1 where id = (select min(id) from cash_ledger)"):
        r = report(conn)
        assert not r["cash"].ok and "저장에만" in r["cash"].detail and "재생에만" in r["cash"].detail
        assert r["journal"].ok       # the journal itself was not touched
        with pytest.raises(OpsError, match="현금"):
            load_books(conn, CAL, FEES)
    assert report(conn)["cash"].ok


def test_a_deleted_position_row_is_found(conn):
    with damaged(conn, "alter table position_ledger disable trigger position_ledger_append_only",
                 "delete from position_ledger where id = (select max(id) from position_ledger)"):
        r = report(conn)
        assert not r["positions"].ok and "재생에만" in r["positions"].detail


def test_a_gap_in_event_numbers_is_found_and_nothing_is_replayed(conn):
    with damaged(conn, "insert into ledger_events (seq, event_type, payload, account_id) select max(seq) + 2, 'DepositEvent',"
                       " '{\"date\": \"2026-11-02\", \"amount\": 1}', 'A0001' from ledger_events"):
        r = report(conn)
        assert not r["events"].ok and "빈 번호" in r["events"].detail
        assert not r["replay"].ok and "journal" not in r


def test_an_event_without_its_derived_rows_is_found(conn):
    with damaged(conn, "insert into ledger_events (seq, event_type, payload, account_id) select max(seq) + 1, 'DepositEvent',"
                       " '{\"date\": \"2026-11-02\", \"amount\": 1000}', 'A0001' from ledger_events"):
        r = report(conn)
        assert r["events"].ok
        assert not r["journal"].ok and "저장된 분개가 모자라요" in r["journal"].detail
        assert not r["cash"].ok


def test_an_unbalanced_entry_is_found_before_commit_would_refuse_it(conn):
    with damaged(conn, "set constraints all deferred",
                 "with e as (insert into journal_entries (event_seq, date, kind, source_id, account_id)"
                 " values (1, '2026-11-02', 'X', 'x', 'A0001') returning entry_id)"
                 " insert into journal_lines (entry_id, account_code, debit)"
                 " select entry_id, (select min(code) from accounts_chart), 7 from e"):
        r = report(conn)
        assert not r["balanced"].ok and "1건" in r["balanced"].detail
        assert not r["journal"].ok and "이벤트에 없는 분개" in r["journal"].detail


def test_an_event_the_rules_reject_is_reported_not_raised(conn):
    with damaged(conn, "insert into ledger_events (seq, event_type, payload, account_id) select max(seq) + 1, 'ExecutionEvent',"
                       " '{\"exec_id\": \"X-1\", \"trade_date\": \"2026-11-02\", \"symbol\": \"NOPE\","
                       " \"side\": \"BUY\", \"qty\": 1, \"price\": 100}', 'A0001' from ledger_events"):
        r = report(conn)
        assert not r["replay"].ok and r["replay"].detail


def test_verify_command_prints_the_report_and_exits_zero(conn, capsys):
    rc = cli.run(["verify"], environ={"MINISTP_DATABASE_URL": URL})
    out = capsys.readouterr().out
    assert rc == 0 and "이상 없음" in out and out.count("OK") == 21 and "문제" not in out


def test_verify_command_exits_one_when_a_guard_is_off(conn, capsys):
    conn.execute("alter table recon_results disable trigger recon_results_no_truncate")
    try:
        rc = cli.run(["verify"], environ={"MINISTP_DATABASE_URL": URL})
    finally:
        conn.execute("alter table recon_results enable trigger recon_results_no_truncate")
    out = capsys.readouterr().out
    assert rc == 1 and "recon_results_no_truncate" in out and "문제 1건" in out


# ---------- the books against themselves ----------

def test_a_journal_line_moved_between_accounts_breaks_the_ties_but_not_the_balance(conn):
    """A line booked to the wrong account keeps every entry balanced; only the ties see it.
    (The replay checks see it too: the stored journal no longer matches the events.)"""
    with damaged(conn, "alter table journal_lines disable trigger journal_lines_append_only",
                 "update journal_lines set account_code = '1010' where line_id = (select min(line_id)"
                 " from journal_lines where account_code = '1100' and debit > 0)"):
        r = report(conn)
        assert r["balanced"].ok
        assert not r["ties"].ok and "1100" in r["ties"].detail and "보유 종목 장부금액 합계" in r["ties"].detail


def test_the_ties_compare_the_payables_with_the_unsettled_executions(conn):
    from ministp.store.integrity import tie_rows
    from ministp.store.integrity_view import replay
    rows = {item[:4]: (bal, want) for item, bal, want, _ in tie_rows(conn, replay(conn, CAL, FEES,
                                                                                    load_instruments(conn)))}
    assert set(rows) == {"1100", "1010", "2010", "1020", "1110"}
    assert all(bal == want for bal, want in rows.values())
    assert rows["1100"][0] > 0      # the sample holds stocks, so the check compares something


def test_cost_rule_is_a_note_on_books_that_end_before_the_new_rule(conn):
    r = report(conn)
    assert r["cost_rule"].ok


# ---------- append-only: every guarded table, with rows in it ----------

def _a_dividend(conn, tmp):
    from ministp import rights
    rights.add_dividend(conn, min(load_instruments(conn)), dt.date(2027, 3, 31), dt.date(2027, 4, 20), "100", "점검용")


def _a_master_load(conn, tmp):
    from unit.test_master import KOSDAQ, KOSPI, downloads
    env, now = {"MINISTP_DATABASE_URL": URL, "MINISTP_MASTER_DIR": str(tmp)}, lambda: dt.datetime(2026, 11, 24, 8, 30)
    assert cli.run(["master", "fetch"], environ=env, now=now, master_download=downloads(KOSPI, KOSDAQ)) == 0
    assert cli.run(["master", "load"], environ=env, now=now) == 0


def _an_approval_flow(conn, tmp):
    """From the approval branch on the sample registers users and requests but never runs `run`. Whatever of
    that is missing is done here: a user with every right, a self-approved request, then a send with a weight
    limit of 0, so the set check right before sending refuses it and the failure is recorded without a broker."""
    from decimal import Decimal
    from types import SimpleNamespace
    from ministp import approval, audit
    from ministp.ledger import Side
    from ministp.ticks import tick_size
    books = load_books(conn, CAL, FEES)
    day = conn.execute("select max(trade_date) from order_requests").fetchone()[0]
    now = lambda d: dt.datetime.combine(d, dt.time(10))   # noqa: E731
    if day is None:
        day = conn.execute("select max(date) from journal_entries").fetchone()[0]
        with audit.acting_as("CLI", "kim"):
            approval.add_user(conn, "kim", "김", day)
            for right in ("RIGHTS_ADMIN", "ORDER_WRITE"):
                approval.grant(conn, "kim", right, day)
            approval.grant(conn, "kim", "ORDER_APPROVE", day, self_approve=True)
            sym, price = min(approval.account_state(books, day).prices.items())
            tick = tick_size(price, books.instruments[sym].asset_type)
            approval.submit(books, day, day, [approval.Line(sym, Side.BUY, 1, price // tick * tick)],
                            self_approve=True, now=now(day))
    sent = approval.send_approved(load_books(conn, CAL, FEES), SimpleNamespace(on_submit=None, broker=None, unacked=()), day,
                                  weight_limit=Decimal(0), now=now(day))
    assert sent and not any(s.client_id for s in sent)


def _an_erp_export_voided(conn, tmp):
    from ministp import erp
    first, last = conn.execute("select min(date), max(date) from journal_entries").fetchone()
    done = erp.deliver(conn, erp.export(conn, None, first, last), tmp / "erp.csv", first, last)
    erp.void(conn, done.export_id, "점검용")


def _a_close_check(conn, tmp):
    day = conn.execute("select max(date) from journal_entries").fetchone()[0]
    cli.run(["close-check", "--date", day.isoformat()], environ={"MINISTP_DATABASE_URL": URL},
            now=lambda: dt.datetime.combine(day, dt.time(18)))   # kept in the history whatever it found


def _an_erp_code(conn, tmp):
    from ministp.accounts import set_erp_code
    company = conn.execute("select min(company_id) from companies").fetchone()[0]
    set_erp_code(conn, company, "CHK1", dt.date(2026, 11, 2), "점검용")


def _a_profile(conn, tmp):
    from ministp.accounts import set_profile
    company = conn.execute("select min(company_id) from companies").fetchone()[0]
    set_profile(conn, company, dt.date(2026, 11, 2), "점검용", legal_name="점검 법인")


def _an_upload(conn, tmp):
    from db.test_upload import workbook
    from ministp import audit, upload
    with audit.acting_as("CLI", "choi.cfo"):    # the sample's rights admin
        upload.apply(conn, workbook(tmp / "도입.xlsx", {"투자지침": [["지침ID*", "이름*", "설명"], ["G09", "점검 지침", None]]}),
                     dt.date(2026, 11, 20))


def _a_company_chart(conn, tmp):
    from db.test_company_mapping import START, _chart_from_example
    from ministp import company_chart as cc
    _chart_from_example(conn)
    cc.set_template_map(conn, "C0001", "JT-2103", "C", "1100", None, "1130100", None, START, "점검용")


def _upload_csv(conn, path, rows):
    """Apply a one-kind CSV upload as the sample's rights admin."""
    import csv
    from ministp import audit, upload
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        csv.writer(fh).writerows(rows)
    with audit.acting_as("CLI", "choi.cfo"):
        assert upload.apply(conn, path, dt.date(2026, 11, 30), calendar=CAL, fees=FEES).applied


def _an_opening(conn, tmp):
    from ministp import accounts
    accounts.add_account(conn, "A0009", "C0001", "이관 계좌", credential_ref="KIS_9", opened_on=dt.date(2026, 11, 2))
    _upload_csv(conn, tmp / "기초.csv", [["계좌ID", "기준일", "종목코드", "수량", "장부금액", "증권사매입금액"],
                                        ["A0009", "2026-11-20", "", "", "1,000,000", ""]])


def _a_fee_rate(conn, tmp):
    _upload_csv(conn, tmp / "수수료.csv", [["계좌ID", "적용시작일", "수수료율(%)", "절사단위", "사유"],
                                         ["A0001", "2027-01-04", "0.0035", "1", "점검용"]])


def _an_etf_pdf(conn, tmp):
    """ETF 구성종목 (v2.47): 받은 KIS 응답 하나를 etf-pdf load가 넣는 길로."""
    import datetime as dt

    from ministp import etf_pdf
    body = {"output1": {"nav": "1", "etf_cu_unit_scrt_cnt": "1", "etf_cnfg_issu_cnt": "2", "etf_ntas_ttam": "1"},
            "output2": [{"stck_shrn_iscd": "005930", "hts_kor_isnm": "삼성전자", "stck_prpr": "1",
                         "etf_vltn_amt": "1", "etf_cnfg_issu_rlim": "60"}]}
    etf_pdf.save(tmp / "etf", dt.date(2026, 12, 12), "069500", body, dt.datetime(2026, 12, 12, 16))  # noqa: DTZ001
    etf_pdf.load_saved(conn, tmp / "etf", dt.date(2026, 12, 12))


def _an_allocation_flow(conn, tmp):
    """The sample keeps every account without books, so the allocation tables are filled on a fresh schema by
    the flow of test_allocation: books on, a ratio table, a book guide, a request with books, a fill without a
    request, and a book fix that someone else approves."""
    from db import test_ops as t
    from db.test_allocation import BUY, DAY, _three_books, _trade, as_
    from ministp import allocation, approval, limits
    from ministp.ops import open_books, session_for
    from ministp.store import PostgresLedgerStore
    conn.execute("drop schema if exists public cascade; create schema public")
    PostgresLedgerStore(conn).init_schema()
    t.add_instrument(conn, t.KODEX)
    broker = t.SimBroker()
    broker.fill(broker.place_order("069500", "BUY", 1, None).order_no, 80_540)
    broker.set_day(DAY)
    open_books(t.books(conn), broker, DAY)
    broker.orders[DAY] = {}
    with as_("kim"):
        approval.add_user(conn, "kim", "김", DAY)
        approval.grant(conn, "kim", "RIGHTS_ADMIN", DAY)
        approval.add_user(conn, "park", "박", DAY)
        for u in ("kim", "park"):
            approval.grant(conn, u, "ORDER_WRITE", DAY)
            approval.grant(conn, u, "ORDER_APPROVE", DAY, max_order_value=10_000_000, self_approve=True)
    _three_books(conn)
    allocation.add_ratio(conn, "A0001", "기본 운용", allocation.parse_ratio("B0001=60/B0003=40"), make_default=True)
    with as_("kim"):
        limits.add_guide(conn, "G05", "신사업 예산", DAY)
        allocation.assign_book_guide(conn, "B0003", "G05", DAY, "예산 배정", DAY)
    x = _trade(conn, broker, BUY, 10, 80_000, {"B0001": 6, "B0003": 4})
    session = session_for(t.books(conn), broker, DAY)                 # an order sent without a request
    cid = session.submit(DAY, "069500", BUY, 1, limit_price=80_000)
    broker.fill(conn.execute("select order_no from oms_order_acks where client_id = %s", (cid,)).fetchone()[0], 80_000)
    session.sync(DAY)
    with as_("park"):
        allocation.request_fix(conn, t.books(conn).ledger, "A0001", x, "B0001", "B0003", 2, "자금 출처 정정", DAY)
    with as_("kim"):
        allocation.decide_fix(conn, t.books(conn).ledger, "A0001", DAY, 1, True, "확인함", DAY)
    from ministp import cash                                          # 장부 간 자금 대체 요청·승인 (v2.31)
    with as_("park"):
        cash.request_book_move(t.books(conn), DAY, "B0001", "B0003", 1_000, "예산 배정", DAY)
    with as_("kim"):
        cash.decide_book_move(t.books(conn), DAY, 1, True, None, DAY)


def _a_group_order(conn, tmp):
    """그룹 공동 매수 (R-127): 배분 흐름 뒤 다른 법인 계좌 하나를 열고 두 계좌로 바스켓을 나눠 요청해요."""
    from decimal import Decimal

    from db import test_ops as t
    from db.test_approval import DAY, NOW, as_
    from ministp import accounts, group_orders
    from ministp.basket import PriceBasis, Target
    from ministp.ledger import Side
    from ministp.ops import load_books, open_books
    _an_allocation_flow(conn, tmp)
    with as_("kim"):
        accounts.add_company(conn, "C0002", "한빛소재")
        accounts.add_account(conn, "A0002", "C0002", "소재 계좌", credential_ref="KIS_2", opened_on=DAY)
    b2 = t.SimBroker(cash=50_000_000)
    b2.set_day(DAY)
    open_books(load_books(conn, t.CAL, t.FEES, "A0002"), b2, DAY)
    with as_("park"):
        group_orders.submit(conn, t.CAL, t.FEES, DAY, DAY, {"A0001": 2_000_000, "A0002": 1_000_000},
                            [Target("069500", Decimal(100), 80_540)], Side.BUY, PriceBasis.CURRENT, now=NOW)


def _a_book_journal(conn, tmp):
    """장부 전표 확정 저장 (R-120 v1.79): 배분 흐름 뒤 미배분 체결을 확정하고 그날을 마감하면 장부 전표가 저장돼요."""
    from db import test_ops as t
    from db.test_approval import DAY, as_
    from ministp import allocation
    _an_allocation_flow(conn, tmp)
    with as_("kim"):
        for u in allocation.unallocated(conn, "A0001"):
            allocation.assign_execution(conn, t.books(conn).ledger, "A0001", u.exec_id, "점검용 확정", DAY)
    led = t.books(conn).ledger
    led.revalue(DAY, {"069500": 80_600})
    led.nav(DAY, {"069500": 80_600})
    led.close_day(DAY)


def _an_asset_allocation(conn, tmp):
    """목표 자산배분 (R-122): 종목 자산군 하나와 지침의 목표 한 벌."""
    from ministp import audit, limits
    from ministp import asset_allocation as aa
    day = dt.date(2026, 11, 2)
    admin = conn.execute("select user_id from user_rights where right_code = 'RIGHTS_ADMIN' limit 1").fetchone()
    with audit.acting_as("CLI", admin[0] if admin else "ops"):
        limits.add_guide(conn, "G07", "자산배분 점검", day)
        symbol = conn.execute("select min(symbol) from instruments").fetchone()[0]
        aa.set_class(conn, symbol, "KR_EQ", None, day, "점검용", day)
        aa.set_targets(conn, "G07", aa.parse_targets("KR_EQ=60:50:70:WARN,CASH=40:30:50"), day, "점검용", day)


def _a_login(conn, tmp):
    """로그인 (R-156): 샘플 관리자가 한 번 틀리고 들어와요(샘플은 비밀번호만 정하고 로그인 기록은 없어요)."""
    from ministp import login
    from ministp.sample import SAMPLE_PASSWORD
    day = conn.execute("select max(date) from journal_entries").fetchone()[0]
    with pytest.raises(login.LoginError):
        login.sign_in(conn, "choi.cfo", "wrong-pass1", day)
    login.sign_in(conn, "choi.cfo", SAMPLE_PASSWORD, day)


def _a_rebalance(conn, tmp):
    """정기 리밸런싱 (R-152): 종목 목표가 있는 목표 한 벌, 계좌의 월말 일정, 그 일정으로 돌린 실행 한 번."""
    from ministp import audit, rebalance
    from ministp import asset_allocation as aa
    from ministp.basket import load_portfolio
    if not conn.execute("select count(*) from allocation_targets").fetchone()[0]:
        _an_asset_allocation(conn, tmp)
    books = load_books(conn, CAL, FEES)
    day = conn.execute("select max(date) from journal_entries").fetchone()[0]
    admin = conn.execute("select user_id from user_rights where right_code = 'RIGHTS_ADMIN' limit 1").fetchone()
    with audit.acting_as("CLI", admin[0] if admin else "ops"):
        gid, cls = conn.execute("select s.guide_id, t.class_code from allocation_targets t join allocation_target_sets s"
                                " using (set_id) where t.class_code <> 'CASH' order by set_id desc limit 1").fetchone()
        symbol = conn.execute("select symbol from instrument_asset_classes where class_code = %s limit 1",
                              (cls,)).fetchone()[0]
        start = conn.execute("select max(effective_from) from allocation_target_sets where guide_id = %s",
                             (gid,)).fetchone()[0]
        aa.set_symbol_targets(conn, gid, cls, [(symbol, 100)], max(start, day), "점검용", max(start, day))
        sched = rebalance.set_schedule(conn, books.account_id, "MONTH_END", None, "ALL", day, "점검용", day)
        now = dt.datetime.combine(day, dt.time(16))
        rebalance.run(books, load_portfolio(books, conn, day, now), CAL, now, day, kind="SCHEDULED", sched=sched)


def _a_strategy_order(conn, tmp):
    """전략 운용 (R-128): lee가 쓰고 park이 승인한 전략 버전과, 그 버전을 근거로 남긴 결재 요청 한 건."""
    from ministp import approval, audit
    from ministp import strategy_ops as so
    from ministp.ledger import Side
    from ministp.ticks import tick_size
    books = load_books(conn, CAL, FEES)
    day = conn.execute("select max(date) from journal_entries").fetchone()[0]
    admin = conn.execute("select user_id from user_rights where right_code = 'RIGHTS_ADMIN' limit 1").fetchone()
    with audit.acting_as("CLI", admin[0] if admin else "kim"):
        if not admin:
            approval.add_user(conn, "kim", "김", day)
            approval.grant(conn, "kim", "RIGHTS_ADMIN", day)
        for user, right in (("lee", "ORDER_WRITE"), ("park", "ORDER_APPROVE")):
            if not conn.execute("select 1 from app_users where user_id = %s", (user,)).fetchone():
                approval.add_user(conn, user, user, day)
            approval.grant(conn, user, right, day)
    sym, price = min(approval.account_state(books, day).prices.items())
    with audit.acting_as("CLI", "lee"):
        sid = so.add(conn, books.account_id, "점검용", day)
        v = so.save_version(conn, sid, "점검용 문장", {"kind": "MAX_WEIGHT", "symbol": sym, "cap": 30}, day)
        so.request(conn, sid, day)
    with audit.acting_as("CLI", "park"):
        so.approve(conn, sid, day)
    with audit.acting_as("CLI", "lee"):
        tick = tick_size(price, books.instruments[sym].asset_type)
        [key], _ = approval.submit(books, day, day, [approval.Line(sym, Side.BUY, 1, price // tick * tick)],
                                   basket=True, now=dt.datetime.combine(day, dt.time(16)))
    conn.execute("insert into strategy_orders (trade_date, request_no, strategy_id, version, spec_hash, signal_date, inputs)"
                 " values (%s, %s, %s, %s, %s, %s, '{}')", (key.trade_date, key.request_no, sid, v.version, v.spec_hash, day))


def _an_ai_flow(conn, tmp):
    """AI 지원 (R-129~R-132): 통제·모델·한도, 녹화 답으로 처리한 작업 셋(번역 → 블록 요청, 의견 → 검토), 위임과 위임 주문·
    사후 확인, 실험 하나. 전략은 _a_strategy_order가 만든 운용 중인 버전을 써요."""
    from ministp import ai_ops, ai_worker, approval, audit, mandates, strategy_lab
    from ministp import strategy_ops as so
    from ministp.ledger import Side
    from ministp.ticks import tick_size
    if not conn.execute("select count(*) from strategy_orders").fetchone()[0]:
        _a_strategy_order(conn, tmp)
    books = load_books(conn, CAL, FEES)
    day = conn.execute("select max(date) from journal_entries").fetchone()[0]
    sid = so.load(conn)[0].strategy_id
    admin = conn.execute("select user_id from user_rights where right_code = 'RIGHTS_ADMIN' limit 1").fetchone()[0]
    with audit.acting_as("CLI", admin):
        approval.grant(conn, admin, "AI_ADMIN", day)
        company = ai_ops.company_of(conn, books.account_id)
        ai_ops.set_company(conn, company, day, reason="점검", ai_enabled=True, mandates_allowed=True)
        ai_ops.set_kill(conn, True, "점검", day)
        ai_ops.set_kill(conn, False, "점검 끝", day)
        ai_ops.set_model(conn, "ASK", "claude-sonnet-5-5", "low", 4000, "점검", day)
        ai_ops.set_limit(conn, "ALL", "", 1000, None, "점검", day)
    with audit.acting_as("CLI", "lee"):
        ai_ops.submit(conn, "TRANSLATE", "괴리가 1% 넘으면 롱숏", day, strategy_id=sid)
        opinion = ai_ops.submit(conn, "ASK", "보유 점검", day, account_id=books.account_id)
    script = [{"content": [{"type": "tool_use", "id": "t1", "name": "submit_translation", "input": {
        "status": "blocked", "missing_blocks": [{"block_code": "pair_spread", "block_kind": "METRIC",
                                                "quote": "괴리가 1% 넘으면"}]}}]},
              {"content": [{"type": "text", "text": "의견 없음"}]}]
    provider = ai_worker.ReplayProvider(script)
    ai_worker.serve(conn, provider, once=True, wid="check", today=lambda: day, log=lambda *_: None)
    from ministp import blocks
    with audit.acting_as("CLI", admin):     # 샘플이 이미 검토 중으로 둔 요청서일 수 있어요
        blocks.set_status(conn, "K001", "BUILDING" if blocks.get(conn, "K001").status != "BUILDING" else "REVIEW",
                          "", day)
    with audit.acting_as("CLI", "park"):
        ai_ops.review(conn, opinion.job_date, opinion.job_no, "HOLD", "", day)
        strategy_lab.run(conn, sid, day, date_from=day - dt.timedelta(days=10), date_to=day, capital=10_000_000)
    found = [x for x in mandates.load(conn, day, strategy_id=sid) if x.status in mandates.OPEN]   # 샘플의 M001
    if found:
        m = found[0]
    else:
        with audit.acting_as("CLI", "lee"):
            m = mandates.request(conn, sid, day, daily_value=10_000_000, daily_orders=5, valid_from=day,
                                 valid_to=day + dt.timedelta(days=30))
    if m.approved_by is None:
        with audit.acting_as("CLI", admin if admin != "lee" else "park"):
            mandates.approve(conn, m.mandate_id, day)
    approver = mandates.get(conn, m.mandate_id, day).approved_by
    sym, price = min(approval.account_state(books, day).prices.items())
    with audit.acting_as("CLI", "lee"):
        tick = tick_size(price, books.instruments[sym].asset_type)
        [key], _ = approval.submit(books, day, day, [approval.Line(sym, Side.BUY, 1, price // tick * tick)],
                                   basket=True, now=dt.datetime.combine(day, dt.time(16)))
    conn.execute("insert into mandate_orders (trade_date, request_no, mandate_id, amount, approved_by)"
                 " values (%s, %s, %s, %s, %s)", (key.trade_date, key.request_no, m.mandate_id, price, approver))
    with audit.acting_as("CLI", approver):
        mandates.confirm(conn, key.trade_date, key.request_no, "점검", day)
        mandates.revoke(conn, m.mandate_id, "점검 끝", day)


def _a_bond_issue(conn, tmp_path):
    """채권 종목 하나 (R-134): 종목 테이블 + 발행 조건 + 현금흐름표."""
    from decimal import Decimal

    from ministp import bond_issues
    from ministp.bonds import BondIssue
    bond_issues.register(conn, BondIssue("KR103501GE64", "국고03250-2906(26-4)", dt.date(2026, 6, 10),
                                         dt.date(2029, 6, 10), Decimal("3.25")), "점검", "tester")


def _a_bond_fill(conn, tmp_path):
    """채권 매수 하나 (R-135): 채권 보유 원장 한 줄. 표본 장부의 마지막 날 뒤 영업일에 기록해요."""
    from ministp import bond_issues, bonds
    from ministp.ledger import Side
    if not conn.execute("select count(*) from bond_issues").fetchone()[0]:
        _a_bond_issue(conn, tmp_path)
    issue, flows = bond_issues.load(conn, "KR103501GE64")
    led = load_books(conn, CAL, FEES).ledger
    day = CAL.add_business_days(led.last_entry_date(), 1)
    bonds.book_fill(led, issue, flows, "BOND-1", day, Side.BUY, 1_000_000, "10150", 0)


def _a_term_contract(conn, tmp_path):
    """단기금융 상품 하나와 가입 하나 (R-164): 상품 한 행, 단기금융 보유 원장 한 줄. 표본 장부의 마지막 날 뒤 영업일에."""
    from ministp import term_products
    if not conn.execute("select count(*) from term_products").fetchone()[0]:
        term_products.register(conn, "RP", "수시 RP", "tester")
    books = load_books(conn, CAL, FEES)
    day = CAL.add_business_days(books.ledger.last_entry_date(), 1)
    term_products.place(books, conn, day, "M0001", 100_000, "2.5")


def _a_bond_order(conn, tmp_path):
    """채권 주문 하나와 그 취소 (R-140): 주문 의도, 접수 결과, 취소가 한 줄씩."""
    from ministp import bond_issues, bond_orders
    from ministp.broker.sim import SimBroker
    from ministp.ledger import Side
    if not conn.execute("select count(*) from bond_issues").fetchone()[0]:
        _a_bond_issue(conn, tmp_path)
    books = load_books(conn, CAL, FEES)
    day = CAL.add_business_days(books.ledger.last_entry_date(), 1)
    broker = SimBroker(CAL, FEES, books.instruments, 0, {}, day)
    broker.bonds = bond_issues.load_all(conn)
    cid = bond_orders.place(books, broker, day, "KR103501GE64", Side.BUY, 1_000_000, "10150")
    bond_orders.cancel(books, broker, day, cid)


def _a_bond_request(conn, tmp_path):
    """채권 결재 요청 하나 (R-147~R-148): 셀프 승인한 뒤 돈을 빼서 보내기 직전 확인에서 걸려 전송 실패로 남아요."""
    from ministp import approval, audit, bond_approval, bond_issues
    from ministp.broker.sim import SimBroker
    from ministp.ledger import Side
    if not conn.execute("select count(*) from bond_issues").fetchone()[0]:
        _a_bond_issue(conn, tmp_path)
    if not conn.execute("select count(*) from app_users").fetchone()[0]:
        _an_approval_flow(conn, tmp_path)
    books = load_books(conn, CAL, FEES)
    day = CAL.add_business_days(books.ledger.last_entry_date(), 1)
    broker = SimBroker(CAL, FEES, books.instruments, 0, {}, day)
    broker.bonds = bond_issues.load_all(conn)
    user = conn.execute("select user_id from user_rights where right_code = 'ORDER_APPROVE' and self_approve"
                        " order by right_row_id limit 1").fetchone()[0]
    with audit.acting_as("CLI", user):
        key = bond_approval.submit(books, day, day, "KR103501GE64", Side.BUY, 1_000_000, "10150", self_approve=True)
    out = books.ledger.withdrawable()
    books.ledger.withdraw(day, out)
    (sent,) = bond_approval.send_approved(load_books(conn, CAL, FEES), broker, day, keys=[key])
    assert sent.client_id is None and sent.reason
    load_books(conn, CAL, FEES).ledger.deposit(day, out)      # 뒤의 준비 함수들이 쓸 돈을 돌려놔요


def _an_asset_recon(conn, tmp_path):
    """증권사 자산현황 한 회차 (R-167): 직접 입력한 RP·발행어음 금액."""
    from ministp import asset_recon
    books = load_books(conn, CAL, FEES)
    asset_recon.record(conn, books.account_id, books.ledger.last_entry_date(), "MANUAL", {"RP_NOTE": 0},
                       books.ledger, "tester")


# guarded tables the six-day sample never writes: rows from the table's own operation
SAMPLE_LEAVES_EMPTY = {"corporate_actions": _a_dividend, "master_loads": _a_master_load,
                       "instrument_master": _a_master_load,
                       **dict.fromkeys(("app_users", "user_rights", "order_requests", "order_request_lines",
                                        "order_approvals", "order_sends"), _an_approval_flow),
                       **dict.fromkeys(("erp_exports", "erp_export_docs", "erp_export_voids"), _an_erp_export_voided),
                       **dict.fromkeys(("close_checks", "close_check_steps"), _a_close_check),
                       "company_erp_codes": _an_erp_code, "company_profiles": _a_profile,
                       **dict.fromkeys(("upload_batches", "upload_rows"), _an_upload),
                       **dict.fromkeys(("company_accounts", "company_account_maps", "company_template_maps",
                                        "company_erp_settings"), _a_company_chart),
                       "account_openings": _an_opening, "account_fee_rates": _a_fee_rate,
                       **dict.fromkeys(("bond_issues", "bond_cashflows"), _a_bond_issue),
                       "bond_position_ledger": _a_bond_fill,
                       **dict.fromkeys(("term_products", "term_position_ledger"), _a_term_contract),
                       "asset_recons": _an_asset_recon,
                       **dict.fromkeys(("bond_orders", "bond_order_acks", "bond_order_cancels"), _a_bond_order),
                       **dict.fromkeys(("bond_order_requests", "bond_order_approvals", "bond_order_send_fails"),
                                       _a_bond_request),
                       **dict.fromkeys(("account_allocation_history", "allocation_ratios", "allocation_ratio_books",
                                        "allocation_ratio_events", "book_guides", "order_request_allocations",
                                        "unallocated_executions", "allocation_fixes", "allocation_fix_decisions",
                                        "book_cash_move_requests", "book_cash_move_decisions"),
                                       _an_allocation_flow),
                       **dict.fromkeys(("group_orders", "group_order_requests"), _a_group_order),
                       **dict.fromkeys(("book_journal_entries", "book_journal_lines"), _a_book_journal),
                       **dict.fromkeys(("instrument_asset_classes", "allocation_target_sets", "allocation_targets"),
                                       _an_asset_allocation),
                       **dict.fromkeys(("allocation_symbol_targets", "rebalance_schedules", "rebalance_runs"),
                                       _a_rebalance),
                       "login_events": _a_login,
                       **dict.fromkeys(("strategies", "strategy_versions", "strategy_events", "strategy_orders"),
                                       _a_strategy_order),
                       **dict.fromkeys(("ai_jobs", "ai_job_events", "ai_calls", "ai_job_reviews", "ai_company_settings",
                                        "ai_kill_switch", "ai_model_settings", "ai_limits", "ai_worker_events",
                                        "block_requests", "block_request_links", "block_request_events",
                                        "strategy_mandates", "strategy_mandate_events", "mandate_orders",
                                        "mandate_confirmations", "strategy_backtests"), _an_ai_flow),
                       **dict.fromkeys(("etf_pdf_loads", "etf_pdf_items"), _an_etf_pdf)}


@pytest.mark.parametrize("table", __import__("ministp.store.integrity", fromlist=["x"]).APPEND_ONLY_TABLES)
@pytest.mark.parametrize("stmt", ["update {t} set {c} = {c}", "delete from {t}", "truncate {t} cascade"])
def test_every_append_only_table_refuses_change_on_a_sample_built_by_the_real_operations(conn, table, stmt, tmp_path):
    """test_postgres_store covers the five ledger tables on hand-made rows; this covers all of
    APPEND_ONLY_TABLES (R-04) on rows the operations wrote, so a row-level guard cannot pass on an empty table."""
    if table in SAMPLE_LEAVES_EMPTY and not conn.execute(f"select count(*) from {table}").fetchone()[0]:
        SAMPLE_LEAVES_EMPTY[table](conn, tmp_path)
    assert conn.execute(f"select count(*) from {table}").fetchone()[0] > 0, table
    col = conn.execute("select column_name from information_schema.columns where table_schema = current_schema()"
                       " and table_name = %s and is_identity = 'NO'"   # an identity column refuses the update itself
                       " order by ordinal_position limit 1", (table,)).fetchone()[0]
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with conn.transaction():
            conn.execute(stmt.format(t=table, c=col))
