"""R-161 빠뜨린 영업일 따라잡기와 R-160 날짜별 거래시간 (12/12 코어 재점검 F1·F4)."""
import datetime as dt

import pytest

from db.test_ops import URL, books, broker, conn  # noqa: F401
from ministp import __main__ as cli
from ministp import announcements as an
from ministp import market_hours as mh
from ministp.cli import krx_calendar
from ministp.ops import OpsError, missed_days, recon_days

psycopg = pytest.importorskip("psycopg")
pytestmark = [pytest.mark.db, pytest.mark.skipif(not URL, reason="MINISTP_TEST_DATABASE_URL not set")]
D = dt.date.fromisoformat
ENV = {"MINISTP_DATABASE_URL": URL, "MINISTP_KIS_APP_KEY": "k", "MINISTP_KIS_APP_SECRET": "s",
       "MINISTP_KIS_ACCOUNT": "12345678-01"}


def at(d, h, m):
    return lambda: dt.datetime(2026, 11, d, h, m)


def opened_on_friday_then_away(conn, broker, capsys):  # noqa: F811
    """금요일(11/20) 아침에 원장을 시작하고, 금·월 일 마감을 빠뜨린 채 화요일(11/24) 장 마감 뒤에 왔어요."""
    kw = dict(environ=ENV, client_factory=lambda cfg: broker, sleep=lambda s: None)
    broker.set_day(D("2026-11-20"))
    assert cli.run(["open"], now=at(20, 8, 0), **kw) == 0
    broker.set_day(D("2026-11-24"))
    for d in ("2026-11-20", "2026-11-23", "2026-11-24"):
        broker.orders[D(d)] = {}
    capsys.readouterr()
    return kw


def test_status_tells_and_daily_waits_for_a_choice(conn, broker, capsys):  # noqa: F811
    kw = opened_on_friday_then_away(conn, broker, capsys)
    assert missed_days(books(conn), D("2026-11-24")) == [D("2026-11-20"), D("2026-11-23")]

    assert cli.run(["status"], now=at(24, 16, 0), **kw) == 0
    assert "일 마감을 하지 않은 지난 영업일 2일: 11-20, 11-23" in capsys.readouterr().out

    # 오늘을 마감하면 그 두 날은 다시 채울 수 없어서, 아무것도 기록하지 않고 고르게 해요
    n = len(books(conn).ledger.events)
    assert cli.run(["daily"], now=at(24, 16, 0), **kw) == 2
    out = capsys.readouterr().out
    assert "2026-11-24 앞에 일 마감을 하지 않은 영업일이 2일 있어요: 11-20, 11-23" in out
    assert "daily --catch-up" in out and "daily --skip-missed" in out
    assert len(books(conn).ledger.events) == n and not recon_days(conn)
    row = conn.execute("select outcome from audit_log where action = 'DAILY' order by id desc limit 1").fetchone()
    assert row[0] == "REFUSED"

    # 미리 보기는 아무것도 바꾸지 않아요
    assert cli.run(["daily", "--catch-up"], now=at(24, 16, 0), **kw) == 0
    out = capsys.readouterr().out
    assert "일 마감을 하지 않은 지난 영업일 2일: 11-20, 11-23" in out and "미리 보기예요" in out
    assert not recon_days(conn) and books(conn).ledger.closed_through is None

    # 건너뛰기를 고르면 전처럼 오늘을 마감하고, 그 앞은 더 채울 수 없어 빠진 날로 세지 않아요
    assert cli.run(["daily", "--skip-missed"], now=at(24, 16, 0), **kw) == 0
    assert "장부 마감: 2026-11-24까지" in capsys.readouterr().out
    assert missed_days(books(conn), D("2026-11-25")) == []


def test_catch_up_fills_in_date_order_and_stops_where_a_close_is_missing(conn, broker, capsys):  # noqa: F811
    kw = opened_on_friday_then_away(conn, broker, capsys)
    bars = {("069500", D("2026-11-20")): 80_900}
    broker.get_close = lambda sym, day: bars.get((sym, day))
    broker.prices["069500"] = 85_000                    # 지금(11/24) 가격: 지난 날 평가에 쓰면 안 돼요

    assert cli.run(["daily", "--catch-up", "--apply"], now=at(24, 16, 0), **kw) == 3
    out = capsys.readouterr().out
    assert "2026-11-20 종가를 증권사 일자별 시세에서 받아 평가했어요: 069500 80,900" in out
    assert "장부 마감: 2026-11-20까지" in out
    assert "멈춤: 2026-11-23 종가를 받지 못한 종목이 있어 멈췄어요: 069500" in out
    assert "daily --date 2026-11-23 --close 069500=종가" in out
    led = books(conn).ledger
    assert led.closed_through == D("2026-11-20") and [r.date for r in led.nav_history()] == [D("2026-11-20")]
    assert missed_days(books(conn), D("2026-11-24")) == []       # 11/23은 대사를 돌렸어요(기준가·마감만 남음)

    bars[("069500", D("2026-11-23"))] = 81_000
    assert cli.run(["daily", "--date", "2026-11-23"], now=at(24, 16, 5), **kw) == 0
    assert "장부 마감: 2026-11-23까지" in capsys.readouterr().out
    assert cli.run(["daily", "--catch-up"], now=at(24, 16, 6), **kw) == 0
    assert "채울 날이 없어요" in capsys.readouterr().out

    # 오늘은 평소처럼: 앞에 빠진 날이 없으니 그대로 마감해요
    assert cli.run(["daily"], now=at(24, 16, 10), **kw) == 0
    assert "장부 마감: 2026-11-24까지" in capsys.readouterr().out
    navs = books(conn).ledger.nav_history()
    assert [r.date for r in navs] == [D("2026-11-20"), D("2026-11-23"), D("2026-11-24")]
    days = conn.execute("select target from audit_log where action = 'DAILY' and outcome = 'DONE' order by id").fetchall()
    assert [d for (d,) in days] == ["2026-11-20", "2026-11-23", "2026-11-23", "2026-11-24"]


def test_catch_up_runs_every_missed_day_when_the_closes_are_there(conn, broker, capsys):  # noqa: F811
    kw = opened_on_friday_then_away(conn, broker, capsys)
    broker.get_close = lambda sym, day: {D("2026-11-20"): 80_900, D("2026-11-23"): 81_000}.get(day)
    assert cli.run(["daily", "--catch-up", "--date", "2026-11-20"], now=at(24, 16, 0), **kw) == 1
    assert "함께 쓰지 않아요" in capsys.readouterr().out
    assert cli.run(["daily", "--catch-up", "--apply"], now=at(24, 16, 0), **kw) == 0
    out = capsys.readouterr().out
    assert "빠진 2일을 모두 채웠어요" in out and "장부 마감: 2026-11-23까지" in out
    assert books(conn).ledger.closed_through == D("2026-11-23")


def test_registered_hours_are_versioned_shown_and_followed(conn, capsys):  # noqa: F811
    cal = krx_calendar()
    today = D("2026-11-10")
    with pytest.raises(OpsError, match="지난 날"):
        mh.set_hours(conn, cal, D("2026-11-09"), "10:00", "16:30", "x", "me", today)
    with pytest.raises(OpsError, match="영업일이 아니에요"):
        mh.set_hours(conn, cal, D("2026-11-21"), "10:00", "16:30", "x", "me", today)
    with pytest.raises(OpsError, match="1시간 이상"):
        mh.set_hours(conn, cal, D("2026-11-19"), "11:50", "12:30", "x", "me", today)
    with pytest.raises(OpsError, match="사유"):
        mh.set_hours(conn, cal, D("2026-11-19"), "10:00", "16:30", " ", "me", today)

    r = mh.set_hours(conn, cal, D("2026-11-19"), "10:00", "1630", "2027학년도 수능", "me", today)
    assert r.version == 1 and cal.hours(D("2026-11-19")).daily_from == dt.time(16, 40)
    other = krx_calendar()
    mh.attach(conn, other)                                      # 다른 창(명령·화면)도 DB에서 읽어요
    assert other.hours(D("2026-11-19")).close == dt.time(16, 30)

    # 공지 캘린더: 공통 공지 '거래시간 변경'
    items = an._common(an.Context(conn, other, "A0001", None), D("2026-11-01"), D("2026-11-30"))
    hit = [i for i in items if i.source == "MARKET_HOURS"]
    assert [(i.day, i.title, i.level, i.time) for i in hit] == [
        (D("2026-11-19"), "거래시간 변경 (2027학년도 수능)", "IMPORTANT", "10:00~16:30")]
    assert an.source_name("MARKET_HOURS") == "날짜별 거래시간"

    with pytest.raises(OpsError, match="이미"):
        mh.set_hours(conn, cal, D("2026-11-19"), "10:00", "16:30", "2027학년도 수능", "me", today)
    assert mh.clear(conn, cal, D("2026-11-19"), "me", today).version == 2
    assert not cal.special_hours() and cal.hours(D("2026-11-19")).close == dt.time(15, 30)
    with pytest.raises(OpsError, match="등록한 거래시간이 없어요"):
        mh.clear(conn, cal, D("2026-11-19"), "me", today)
    assert [(h.version, h.in_use) for h in mh.history(conn, D("2026-11-19"))] == [(1, True), (2, False)]
    with pytest.raises(psycopg.errors.InsufficientPrivilege):       # 판은 고치지 않아요
        conn.execute("update market_hours set note = 'x'")
    logged = conn.execute("select target, detail->>'change' from audit_log where action = 'MARKET_HOURS'"
                          " order by id").fetchall()
    assert logged == [("2026-11-19", "등록"), ("2026-11-19", "삭제")]


def test_the_hours_command_and_screen(conn, capsys):  # noqa: F811
    env = {"MINISTP_DATABASE_URL": URL}
    now = lambda: dt.datetime(2026, 11, 10, 9, 0)  # noqa: E731
    assert cli.run(["hours", "set", "2026-11-19", "--open", "10:00", "--close", "16:30", "--note", "수능"],
                   environ=env, now=now) == 0
    assert "2026-11-19 거래시간 10:00~16:30 (주문 16:20까지, 일 마감 16:40부터): 수능 (판 1)" in capsys.readouterr().out
    assert cli.run(["hours", "list", "--days", "60"], environ=env, now=now) == 0
    out = capsys.readouterr().out
    assert "2026-11-19 10:00~16:30 (주문 16:20까지, 일 마감 16:40부터) 수능 [등록]" in out
    assert "2027-01-04 10:00~15:30" in out and "[거래소 관례]" in out
    assert cli.run(["hours", "set", "2026-11-02", "--open", "10:00", "--close", "16:30", "--note", "x"],
                   environ=env, now=now) == 1
    assert "지난 날" in capsys.readouterr().out
    assert conn.execute("select outcome, target from audit_log where action = 'MARKET_HOURS' order by id desc"
                        " limit 1").fetchone() == ("REFUSED", "2026-11-02")

    from ministp.fees import FeeSchedule
    from ministp.ui.transactions import TxContext, run_tx
    ctx = TxContext(conn, krx_calendar(), FeeSchedule.kis_paper(), D("2026-11-10"))
    mh.attach(conn, ctx.calendar)
    rows = run_tx("STP0200R06", ctx, {}).datasets["main"].rows
    assert [(r[0], r[2], r[3], r[4], r[5], r[7]) for r in rows] == [
        (D("2026-11-19"), dt.time(10), dt.time(16, 30), dt.time(16, 20), dt.time(16, 40), "등록"),
        (D("2027-01-04"), dt.time(10), dt.time(15, 30), dt.time(15, 20), dt.time(15, 40), "거래소 관례")]
    hist = run_tx("STP0200R07", ctx, {"trade_date": D("2026-11-19")}).datasets["main"].rows
    assert [(r[0], r[4]) for r in hist] == [(1, "사용")]
