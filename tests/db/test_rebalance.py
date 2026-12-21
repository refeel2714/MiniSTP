"""포트폴리오 관리와 정기 리밸런싱 (R-152): 종목 목표, 리밸런싱 일정·기준일, 정기·수동 실행과 그 이력."""
import datetime as dt
from dataclasses import replace
from decimal import Decimal

import pytest

from db.test_approval import as_, team  # noqa: F401
from db.test_erp import DAY, _a_day
from db.test_ops import CAL, SAMSUNG, URL, books, broker, conn  # noqa: F401
from ministp import __main__ as cli
from ministp import approval, rebalance
from ministp import asset_allocation as aa
from ministp.asset_allocation import AssetAllocationError
from ministp.basket import load_portfolio
from ministp.rebalance import RebalanceError
from ministp.ops import add_instrument

psycopg = pytest.importorskip("psycopg")
NOW = dt.datetime(2026, 11, 20, 16)
ENV = {"MINISTP_DATABASE_URL": URL}
D = dt.date.fromisoformat


def _sched(freq, day=None, scope="OUT_OF_RANGE", since=D("2026-11-01")):
    return rebalance.Schedule(1, "A0001", freq, day, scope, since, "r", "x")


def test_base_dates_are_the_last_business_day_of_the_period():
    assert rebalance.base_date(CAL, _sched("MONTH_END"), 2026, 11) == D("2026-11-30")
    assert rebalance.base_date(CAL, _sched("QUARTER_END"), 2026, 11) is None
    assert rebalance.base_date(CAL, _sched("QUARTER_END"), 2026, 12) == D("2026-12-30")     # 12-31 휴장
    assert rebalance.base_date(CAL, _sched("YEAR_END"), 2026, 12) == D("2026-12-30")
    assert rebalance.base_date(CAL, _sched("HALF_END"), 2026, 6) == D("2026-06-30")
    assert rebalance.base_date(CAL, _sched("MONTH_DAY", 15), 2026, 11) == D("2026-11-13")   # 15일은 일요일 → 앞 영업일
    assert rebalance.base_date(CAL, _sched("MONTH_DAY", 31), 2026, 11) == D("2026-11-30")   # 그 달에 없는 날 → 말일
    assert rebalance.base_date(CAL, _sched("OFF"), 2026, 11) is None
    assert rebalance.next_base_date(CAL, _sched("MONTH_END"), D("2026-11-20")) == D("2026-11-30")
    assert rebalance.next_base_date(CAL, _sched("MONTH_END"), D("2026-12-01")) == D("2026-12-30")
    assert rebalance.next_base_date(CAL, _sched("QUARTER_END"), D("2026-12-31")) == D("2027-03-31")
    assert rebalance.next_base_date(CAL, _sched("QUARTER_END"), D("2027-12-31")) is None    # 달력은 2027-12-31까지
    assert rebalance.next_base_date(CAL, _sched("MONTH_END", since=D("2026-12-05")), D("2026-11-20")) == D("2026-12-30")
    assert rebalance.is_base_date(CAL, _sched("MONTH_DAY", 20), D("2026-11-20"))
    assert not rebalance.is_base_date(CAL, _sched("MONTH_END"), D("2026-11-20"))
    assert rebalance.parse_frequency("월말") == ("MONTH_END", None)
    assert rebalance.parse_frequency("quarter_end") == ("QUARTER_END", None)
    assert rebalance.parse_frequency("MONTH_DAY:15") == ("MONTH_DAY", 15)
    assert rebalance.parse_frequency("매월 25일") == ("MONTH_DAY", 25)
    for bad in ("매주", "MONTH_DAY:32", "MONTH_DAY"):
        with pytest.raises(RebalanceError):
            rebalance.parse_frequency(bad)
    assert rebalance.parse_scope("전부") == "ALL" and rebalance.parse_scope(None) == "OUT_OF_RANGE"


def _writer(conn):  # noqa: F811
    """kim: 권한 관리 + 주문 작성. 결재 요청은 실행한 사람의 주문 작성 권한으로 올라가요."""
    with as_("kim"):
        approval.add_user(conn, "kim", "김", DAY)
        for right in ("RIGHTS_ADMIN", "ORDER_WRITE"):
            approval.grant(conn, "kim", right, DAY)


def _targets(conn):  # noqa: F811
    """069500(ETF)을 국내주식으로 정하고 G01 목표: 국내주식 20%(15~25, 대표 069500), 채권 10, 현금성 70."""
    add_instrument(conn, SAMSUNG)
    with as_("kim"):
        aa.set_class(conn, "069500", "KR_EQ", "KR_EQ_INDEX", DAY, "시장대표", DAY)
        aa.set_targets(conn, "G01", aa.parse_targets("KR_EQ=20:15:25::069500,BOND=10:5:15,CASH=70:65:75"), DAY,
                       "제정", DAY)


def test_symbol_targets_are_kept_with_the_target_set(conn, broker):  # noqa: F811
    _a_day(conn, broker)
    _targets(conn)
    later = DAY + dt.timedelta(days=3)
    with as_("kim"):
        t = aa.set_symbol_targets(conn, "G01", "kr_eq", aa.parse_weights("069500=60, 005930=40"), DAY, "종목 목표", DAY)
        assert t.symbols_of("KR_EQ") == (("069500", Decimal(60)), ("005930", Decimal(40)))
        assert [x.class_code for x in t.targets] == ["KR_EQ", "BOND", "CASH"]          # 자산군 목표는 그대로 옮겨요
        for cls, text, msg in (("KR_EQ", "069500=60,005930=30", "합계가 90"), ("KR_EQ", "069500=60,069500=40", "두 번"),
                               ("CASH", "069500=100", "현금성"), ("BOND", "069500=100", "자산군이 KR_EQ"),
                               ("KR_EQ", "999999=100", "없어요"), ("GL_EQ", "069500=100", "GL_EQ 자산군이 없어요"),
                               ("KR_EQ", "069500", "형식"), ("KR_EQ", "069500=0", "0보다")):
            with pytest.raises(AssetAllocationError, match=msg):
                aa.set_symbol_targets(conn, "G01", cls, aa.parse_weights(text), later, "잘못", DAY)
        # 자산군 목표만 바꿔도 종목 목표는 따라와요 (그 자산군이 남아 있으면)
        aa.set_targets(conn, "G01", aa.parse_targets("KR_EQ=30:25:35::069500,CASH=70:65:75"), later, "비중 상향", DAY)
        assert aa.targets_on(conn, "G01", later).symbols_of("KR_EQ") == t.symbols_of("KR_EQ")
        gone = aa.set_symbol_targets(conn, "G01", "KR_EQ", [], later, "대표 종목으로", DAY)
        assert gone.symbols == {} and gone.of("KR_EQ").rep_symbol == "069500"
        with pytest.raises(AssetAllocationError, match="종목 목표가 없어요"):
            aa.set_symbol_targets(conn, "G01", "KR_EQ", [], later, "또", DAY)
    assert aa.targets_on(conn, "G01", DAY).symbols_of("KR_EQ")                       # 지난 한 벌은 그대로
    with pytest.raises(psycopg.errors.CheckViolation):                               # DB도 자산군 안 합계 100을 봐요
        with conn.transaction():
            conn.execute("insert into allocation_target_sets (guide_id, effective_from, reason, set_by)"
                         " values ('G01', %s, '직접', 'x')", (later,))
            conn.execute("insert into allocation_targets (set_id, class_code, target_pct, lower_pct, upper_pct)"
                         " values (currval('allocation_target_sets_set_id_seq'), 'KR_EQ', 100, 100, 100)")
            conn.execute("insert into allocation_symbol_targets (set_id, class_code, symbol, weight_pct)"
                         " values (currval('allocation_target_sets_set_id_seq'), 'KR_EQ', '069500', 50)")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("delete from allocation_symbol_targets")


def test_plan_splits_a_class_over_its_symbol_targets(conn, broker):  # noqa: F811
    _a_day(conn, broker)
    _targets(conn)
    b = books(conn)
    pf = load_portfolio(b, conn, DAY, NOW)
    pf = replace(pf, prices={**pf.prices, "005930": 70_000})
    with as_("kim"):
        aa.set_symbol_targets(conn, "G01", "KR_EQ", aa.parse_weights("069500=60,005930=40"), DAY, "종목 목표", DAY)
    st, lines = aa.plan_for(conn, b, pf, DAY)
    eq = next(c for c in st.classes if c.class_code == "KR_EQ")
    want = round(st.total * Decimal("0.2"))
    held = pf.held_qty["069500"] * pf.prices["069500"]
    by = {ln.symbol: ln for ln in lines}
    assert by["069500"].side == "BUY" and by["069500"].amount == round(want * Decimal("0.6")) - held
    assert by["005930"].side == "BUY" and by["005930"].qty == round(want * Decimal("0.4")) // 70_000
    tg = aa.symbol_targets(st, eq)
    assert tg["005930"][1] == round(want * Decimal("0.4")) and tg["005930"][0] == Decimal("8.00")
    view = {(x["class_code"], x["symbol"]): x for x in aa.symbol_view(st)}
    assert view[("KR_EQ", "005930")]["value"] == 0 and view[("KR_EQ", "005930")]["role"] == "종목 목표"
    assert view[("CASH", "")]["value"] == pf.projected_cash                           # 예수금은 현금성 한 줄
    assert sum(x["value"] for x in view.values()) == st.total
    # 목표에 없는 보유 종목은 팔지 않고, 목표 종목이 그 나머지를 나눠요
    with as_("kim"):
        aa.set_symbol_targets(conn, "G01", "KR_EQ", aa.parse_weights("005930=100"), DAY + dt.timedelta(days=1),
                              "삼성전자만", DAY)
    st, lines = aa.plan_for(conn, b, pf, DAY + dt.timedelta(days=1))
    assert [ln.symbol for ln in lines if ln.class_code == "KR_EQ"] == ["005930"]
    assert lines[0].amount == round(st.total * Decimal("0.2")) - held and "목표 밖 종목 1개는 그대로" in lines[0].note
    roles = {x["symbol"]: x["role"] for x in aa.symbol_view(st) if x["class_code"] == "KR_EQ"}
    assert roles == {"069500": "목표 밖", "005930": "종목 목표"}


def test_schedules_stack_and_need_the_rights_admin(conn, broker, team):  # noqa: F811
    with as_("kim"):
        s = rebalance.set_schedule(conn, "A0001", "MONTH_END", None, "ALL", DAY, "월말 점검", DAY)
        assert (s.frequency, s.scope, s.set_by) == ("MONTH_END", "ALL", "kim") and s.text == "월말"
        with pytest.raises(RebalanceError, match="이미"):
            rebalance.set_schedule(conn, "A0001", "MONTH_END", None, "ALL", DAY, "또", DAY)
        with pytest.raises(RebalanceError, match="시작일"):
            rebalance.set_schedule(conn, "A0001", "QUARTER_END", None, "ALL", DAY - dt.timedelta(days=1), "거꾸로", DAY)
        with pytest.raises(RebalanceError, match="날짜"):
            rebalance.set_schedule(conn, "A0001", "MONTH_DAY", None, "ALL", DAY, "날짜 없음", DAY)
        rebalance.set_schedule(conn, "A0001", "MONTH_DAY", 25, "OUT_OF_RANGE", DAY + dt.timedelta(days=1), "25일로", DAY)
    with as_("lee"), pytest.raises(approval.ApprovalError):                         # 작성자는 일정을 못 정해요
        rebalance.set_schedule(conn, "A0001", "OFF", None, "ALL", DAY, "끄기", DAY)
    assert rebalance.schedule_on(conn, "A0001", DAY).frequency == "MONTH_END"
    assert rebalance.schedule_on(conn, "A0001", DAY + dt.timedelta(days=1)).text == "매월 25일"
    assert len(rebalance.schedule_history(conn, "A0001")) == 2
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("insert into rebalance_schedules (account_id, frequency, month_day, scope, effective_from, reason,"
                     " set_by) values ('A0001', 'MONTH_END', 3, 'ALL', %s, 'x', 'x')", (DAY,))
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("update rebalance_schedules set scope = 'ALL'")


def test_scheduled_run_requests_once_per_base_date_and_failures_can_retry(conn, broker):  # noqa: F811
    _a_day(conn, broker)
    b = books(conn)
    with as_("system"):
        sched = rebalance.set_schedule(conn, "A0001", "MONTH_DAY", 20, "OUT_OF_RANGE", DAY, "20일", DAY)
    assert rebalance.run_due(b, CAL, DAY - dt.timedelta(days=1), NOW) is None        # 기준일이 아니에요
    _writer(conn)
    with as_("kim"):
        aa.set_targets(conn, "G01", aa.parse_targets("KR_EQ=20:15:25,CASH=80:75:85"), DAY, "제정", DAY)
    with as_("kim"):
        failed = rebalance.run_due(b, CAL, DAY, NOW)                                 # 069500이 아직 미분류
    assert failed.status == "FAILED" and "미분류" in failed.note and failed.kind == "SCHEDULED"
    with as_("kim"):
        aa.set_class(conn, "069500", "KR_EQ", "KR_EQ_INDEX", DAY, "시장대표", DAY)
        aa.set_targets(conn, "G01", aa.parse_targets("KR_EQ=20:15:25::069500,CASH=80:75:85"), DAY, "대표 종목", DAY)
    with as_("kim"):
        done = rebalance.run_due(b, CAL, DAY, NOW)                                   # 못 함은 다시 돌려요
    assert done.status == "REQUESTED", done.note
    assert done.trade_date == D("2026-11-23")                                         # 다음 영업일 시가
    assert done.schedule_id == sched.schedule_id and done.lines == 1 and done.request_label.startswith("R")
    assert done.inputs["lines"][0]["symbol"] == "069500" and done.drift_pct is not None
    req = next(r for r in approval.requests(conn, account_id="A0001") if r.request_no == done.request_no)
    assert req.order_type == "BASKET" and req.lines[0].side.value == "BUY"
    assert rebalance.run_due(b, CAL, DAY, NOW) is None                               # 기준일마다 한 번
    assert rebalance.run(b, load_portfolio(b, conn, DAY, NOW), CAL, NOW, DAY, kind="SCHEDULED",
                         sched=sched).run_id == done.run_id
    with as_("lee"):                                                                 # 권한 없는 사람: 못 함으로 남아요
        manual = rebalance.run(b, load_portfolio(b, conn, DAY, NOW), CAL, NOW, DAY, kind="MANUAL", scope="ALL")
    assert manual.kind == "MANUAL" and manual.status == "FAILED" and "주문 작성 권한" in manual.note
    assert [r.run_id for r in rebalance.runs(conn, "A0001")] == [manual.run_id, done.run_id, failed.run_id]
    with pytest.raises(psycopg.errors.UniqueViolation):                              # DB도 기준일마다 한 번
        conn.execute("insert into rebalance_runs (account_id, base_date, kind, schedule_id, scope, status, run_by)"
                     " values ('A0001', %s, 'SCHEDULED', %s, 'ALL', 'IN_RANGE', 'x')", (DAY, sched.schedule_id))
    assert [a for (a,) in conn.execute("select action from audit_log where action like 'REBALANCE%%' order by id")] == [
        "REBALANCE_SCHEDULE", "REBALANCE_RUN", "REBALANCE_RUN", "REBALANCE_RUN"]


def test_in_range_is_recorded_without_a_request(conn, broker):  # noqa: F811
    _a_day(conn, broker)
    b = books(conn)
    with as_("kim"):
        aa.set_class(conn, "069500", "KR_EQ", None, DAY, "시장대표", DAY)
        aa.set_targets(conn, "G01", aa.parse_targets("KR_EQ=1:0:50::069500,CASH=99:50:100"), DAY, "넓게", DAY)
    r = rebalance.run(b, load_portfolio(b, conn, DAY, NOW), CAL, NOW, DAY, kind="MANUAL")
    assert r.status == "IN_RANGE" and r.request_no is None and r.lines == 0
    assert approval.requests(conn, account_id="A0001") == []


def test_rebalance_and_symbol_commands(conn, broker, capsys):  # noqa: F811
    import getpass
    _a_day(conn, broker)
    add_instrument(conn, SAMSUNG)
    kw = dict(environ=ENV, now=lambda: NOW)
    assert cli.run(["alloc", "set", "069500", "KR_EQ", "--reason", "시장대표", "--from", str(DAY)], **kw) == 0
    assert cli.run(["alloc", "target", "G01", "KR_EQ=20:15:25::069500,CASH=80:75:85", "--reason", "제정",
                    "--from", str(DAY)], **kw) == 0
    assert cli.run(["alloc", "symbols", "G01", "KR_EQ", "069500=70,005930=30", "--reason", "종목", "--from",
                    str(DAY)], **kw) == 0
    assert "종목 목표 069500 70" in capsys.readouterr().out
    assert cli.run(["rebalance", "schedule", "월말", "--scope", "전부", "--reason", "월말"], **kw) == 0
    assert "다음 기준일 2026-11-30" in capsys.readouterr().out
    assert cli.run(["rebalance", "show"], **kw) == 0
    assert "월말 · 전부" in capsys.readouterr().out
    me = getpass.getuser()
    assert cli.run(["user", "add", me, "운영자"], **kw) == 0
    for right in ("RIGHTS_ADMIN", "ORDER_WRITE"):
        assert cli.run(["right", "grant", me, right], **kw) == 0
    capsys.readouterr()
    code = cli.run(["rebalance", "run"], **kw)
    out = capsys.readouterr().out
    assert "수동 리밸런싱 2026-11-20 (전부)" in out and code in (0, 1)
    assert cli.run(["rebalance", "show"], **kw) == 0 and "최근 실행:" in capsys.readouterr().out
    assert cli.run(["rebalance", "schedule", "끔", "--reason", "그만"], **kw) == 0
    assert cli.run(["rebalance", "show"], **kw) == 0 and "꺼 둠" in capsys.readouterr().out
