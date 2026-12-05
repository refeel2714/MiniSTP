"""Real-time IBOR runner (spec D6) against the simulated paper account."""
import datetime as dt
import queue

import pytest

from db.test_ops import CAL, D, FEES, URL, SimBroker, books, conn, broker, let_me_order  # noqa: F401
from ministp import __main__ as cli
from ministp.broker.kis_ws import FillNotice
from ministp.ops import IntradayRunner, OpsError, acquire_writer, clean_streak, daily_close, open_books

psycopg = pytest.importorskip("psycopg")
pytestmark = [pytest.mark.db, pytest.mark.skipif(not URL, reason="MINISTP_TEST_DATABASE_URL not set")]
DAY = D("2026-11-23")


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


@pytest.fixture
def opened(conn, broker):  # noqa: F811
    broker.set_day(D("2026-11-20"))
    open_books(books(conn), broker, D("2026-11-20"))
    broker.set_day(DAY)
    broker.orders[DAY] = {}
    let_me_order(conn, "system")      # 시험의 run 창은 감사 로그 기본값(system)으로 움직여요
    return conn, broker


def runner(conn, broker, clock, out):  # noqa: F811
    return IntradayRunner(books(conn), broker, DAY, queue.Queue(), monotonic=clock,
                          out=out.append, settle_wait=lambda: None,
                          now=lambda: dt.datetime(2026, 11, 23, 10, 0))


def notice(no, qty, price, fill=True):
    return FillNotice(no, "069500", "BUY", qty, price, "100001", fill, False)


def test_fill_notice_books_immediately(opened):
    conn, broker = opened
    clock, out = Clock(), []
    r = runner(conn, broker, clock, out)
    assert r.on_command("buy 069500 2") is True
    assert broker.calls[-1] == ("order", "069500", "BUY", 2)
    broker.fill("0000000001", 80_000)
    r.events.put(("notice", notice("0000000001", 2, 80_000), dt.datetime(2026, 11, 23, 10, 0, 1)))
    r.step(timeout=0)
    assert r.books.ledger.position("069500").qty == 3          # IBOR moved at once
    assert r.stats.fills_booked == 1 and len(r.stats.latencies_ms) == 1
    kind, = conn.execute("select kind from broker_snapshots order by snapshot_id desc limit 1").fetchone()
    assert kind == "FILL_NOTICE"
    # duplicate notice: nothing more to book
    r.events.put(("notice", notice("0000000001", 2, 80_000), dt.datetime(2026, 11, 23, 10, 0, 2)))
    r.step(timeout=0)
    assert r.books.ledger.position("069500").qty == 3
    # IBOR == broker intraday
    assert all(x.status.value == "MATCH" for x in r.recon())
    r.print_status()
    assert any("주문가능" in line for line in out)


def test_missed_notice_is_caught_by_poll_and_reconnect(opened):
    conn, broker = opened
    clock, out = Clock(), []
    r = runner(conn, broker, clock, out)
    r.on_command("buy 069500 1")
    broker.fill("0000000001", 80_100)  # notice lost
    r.events.put(("feed", "down", "lost", dt.datetime(2026, 11, 23, 10, 1)))
    r.step(timeout=0)
    assert r.books.ledger.position("069500").qty == 1
    clock.t = 61
    r.step(timeout=0)                  # periodic poll
    assert r.books.ledger.position("069500").qty == 2 and r.stats.polls_booked == 1


def test_intraday_recon_does_not_count_for_the_gate(opened):
    conn, broker = opened
    clock, out = Clock(), []
    broker.cash_skew = -5
    r = runner(conn, broker, clock, out)
    clock.t = 301
    r.step(timeout=0)
    assert r.stats.recon_breaks == 2
    broker.cash_skew = 0
    rep = daily_close(books(conn), broker, DAY)
    assert rep.clean
    assert clean_streak(conn, CAL, DAY) == 1


def test_console_commands(opened):
    conn, broker = opened
    r = runner(conn, broker, Clock(), out := [])
    assert r.on_command("buy 999999 1") is True and "종목 마스터가 없어요" in out[-1]
    kept = conn.execute("select action, outcome, account_id, detail ->> 'symbol', message from audit_log"
                        " order by id desc limit 1").fetchone()
    assert kept[:4] == ("ORDER", "REFUSED", "A0001", "999999") and "종목 마스터가 없어요" in kept[4]   # R-85
    assert r.on_command("hello") is True and "명령:" in out[-1]
    assert r.on_command("buy 069500 x") is True and "오류" in out[-1]
    assert r.on_command("quit") is False


def test_single_writer(opened):
    conn, _ = opened
    with psycopg.connect(URL, autocommit=True) as a, psycopg.connect(URL, autocommit=True) as b:
        acquire_writer(a)
        with pytest.raises(OpsError, match="다른 MiniSTP"):
            acquire_writer(b)


def test_cli_run(opened, capsys):
    conn, broker = opened
    env = {"MINISTP_DATABASE_URL": URL, "MINISTP_KIS_APP_KEY": "k", "MINISTP_KIS_APP_SECRET": "s",
           "MINISTP_KIS_ACCOUNT": "12345678-01", "MINISTP_KIS_HTS_ID": "myhts"}
    times = iter([dt.datetime(2026, 11, 23, 10, 0)] * 3 + [dt.datetime(2026, 11, 23, 15, 31)] * 50)

    class Feed:
        def __init__(self, q):
            self.q = q

        def start(self):
            self.q.put(("feed", "up", "ok", dt.datetime(2026, 11, 23, 10, 0)))

        def stop(self):
            pass

    def console(q):
        q.put(("command", "status", dt.datetime(2026, 11, 23, 10, 0)))

    rc = cli.run(["run"], environ=env, client_factory=lambda cfg: broker, now=lambda: next(times),
                 feed_factory=Feed, console=console)
    assert rc == 0
    out = capsys.readouterr().out
    assert "장중 실행 시작" in out and "장중 실행 종료" in out


def test_quotes_are_recorded_every_minute_for_ibor_only(opened):
    """R-68: 현재가는 증권사 기록에만 남고, 기준가는 일일 마감의 종가로 내요."""
    from ministp.quotes import latest_quotes
    conn, broker = opened
    clock, out = Clock(), []
    r = runner(conn, broker, clock, out)
    events = conn.execute("select count(*) from ledger_events").fetchone()[0]
    broker.prices["069500"] = 81_000
    clock.t = 59
    r.step(timeout=0)
    assert r.stats.quotes == 0
    clock.t = 60
    r.step(timeout=0)
    assert r.stats.quotes == 1 and r.quotes["069500"].price == 81_000
    payload, = conn.execute("select payload from broker_snapshots where kind = 'INTRADAY_PRICE'").fetchone()
    assert payload == {"at": "2026-11-23T10:00:00", "prices": {"069500": 81_000}, "failed": {}}
    assert conn.execute("select count(*) from ledger_events").fetchone()[0] == events   # 원장에는 없음
    r.print_status()
    assert any("현재가 10:00 81,000" in line and "평가손익 +460" in line for line in out)   # 1주 @80,540
    # 다시 띄워도 오늘 받은 가격부터 시작해요
    assert latest_quotes(conn, DAY)["069500"].price == 81_000
    assert runner(conn, broker, Clock(), []).quotes["069500"].price == 81_000
    # 기준가는 종가로: 마감 때 시세가 80,700이면 그 값이 원장에 들어가요
    broker.prices["069500"] = 80_700
    daily_close(books(conn), broker, DAY)
    from ministp.queries import last_closes
    assert last_closes(books(conn).ledger) == (DAY, {"069500": 80_700})


def test_a_failing_quote_does_not_stop_the_runner(opened):
    conn, broker = opened
    clock, out = Clock(), []
    r = runner(conn, broker, clock, out)

    def broken(symbol):
        raise TimeoutError("시세 응답 없음")
    good, broker.get_price = broker.get_price, broken
    clock.t = 60
    assert r.step(timeout=0) is True
    clock.t = 120
    r.step(timeout=0)
    assert r.stats.quotes == 2 and r.stats.quote_failures == 2 and r.quotes == {}
    assert sum("현재가를 받지 못했어요: 069500" in line for line in out) == 1      # 한 번만 알려요
    failed, = conn.execute("select payload -> 'failed' from broker_snapshots where kind = 'INTRADAY_PRICE'"
                           " order by snapshot_id desc limit 1").fetchone()
    assert failed == {"069500": "시세 응답 없음"}
    broker.get_price = good
    clock.t = 180
    r.step(timeout=0)
    assert r.quotes["069500"].price == 80_540 and any("현재가 다시 받는 중" in line for line in out)


@pytest.fixture
def closed_before(conn, broker):  # noqa: F811
    """전일(11/20) 마감까지 한 장부: 원장이 전일 종가를 알아요."""
    broker.set_day(D("2026-11-20"))
    open_books(books(conn), broker, D("2026-11-20"))
    daily_close(books(conn), broker, D("2026-11-20"))
    broker.set_day(DAY)
    broker.orders[DAY] = {}
    return conn, broker


def test_a_price_move_past_a_new_step_is_recorded_once_and_survives_a_restart(closed_before):
    """R-121: 전일 대비가 기준선(5%)의 새 구간에 들어설 때만 남기고 알려요. 원장·평가와 무관해요."""
    conn, broker = closed_before
    clock, out = Clock(), []
    r = runner(conn, broker, clock, out)
    events = conn.execute("select count(*) from ledger_events").fetchone()[0]

    def tick(price):
        broker.prices["069500"] = price
        clock.t += 60
        r.step(timeout=0)

    def moves():
        return [p for p, in conn.execute("select payload from broker_snapshots where kind = 'PRICE_MOVE'"
                                          " order by snapshot_id")]
    tick(80_000)                     # -0.67%: 조용
    tick(76_000)                     # -5.64%: 첫 급락
    tick(77_000)                     # 기준선 안쪽으로 돌아왔다가
    tick(76_100)                     # 다시 넘어도 같은 구간이라 한 번만
    assert [(m["change_pct"], m["band"], m["ref"], m["ref_source"]) for m in moves()] == [(-5.64, -1, 80_540, "전일 종가")]
    assert sum("급락 069500 -5.64%" in line for line in out) == 1
    tick(72_000)                     # -10.60%: 다음 구간
    assert [m["band"] for m in moves()] == [-1, -2]
    # 다시 띄워도 오늘 알린 구간은 다시 알리지 않아요
    out2 = []
    r = runner(conn, broker, clock, out2)
    tick(75_000)
    tick(85_000)                     # +5.54%: 오르는 쪽은 처음
    assert [m["band"] for m in moves()] == [-1, -2, 1]
    assert [line for line in out2 if "급" in line] == ["[10:00:00] 급등 069500 +5.54% (현재가 85,000원, 전일 종가 80,540원)"]
    assert conn.execute("select count(*) from ledger_events").fetchone()[0] == events   # 원장에는 없음


def test_the_move_alert_can_be_turned_off(opened):
    conn, broker = opened
    clock, out = Clock(), []
    r = IntradayRunner(books(conn), broker, DAY, queue.Queue(), monotonic=clock, out=out.append,
                       settle_wait=lambda: None, now=lambda: dt.datetime(2026, 11, 23, 10, 0), move_alert=0)
    broker.prices["069500"] = 60_000
    clock.t = 60
    r.step(timeout=0)
    assert conn.execute("select count(*) from broker_snapshots where kind = 'PRICE_MOVE'").fetchone()[0] == 0


def test_indices_are_recorded_every_five_minutes_and_never_stop_the_runner(opened):
    """R-119: 업종지수는 화면용 시장 데이터. 증권사 기록에만 남고 원장·평가와 무관해요."""
    from ministp.broker.base import IndexQuote
    from ministp.quotes import index_day, index_snapshots
    conn, broker = opened
    clock, out = Clock(), []
    r = runner(conn, broker, clock, out)
    clock.t = 299
    r.step(timeout=0)
    assert r.stats.indices == 0                       # 지수를 못 주는 연결이면 아무것도 안 해요
    clock.t = 300
    r.step(timeout=0)
    assert r.stats.indices == 0 and index_day(conn, DAY) is None
    events = conn.execute("select count(*) from ledger_events").fetchone()[0]

    def index(code):
        if code == "1001":
            raise TimeoutError("지수 응답 없음")
        return IndexQuote(code, "2650.12" if code == "0001" else "350.40", "-3.21", "-0.12")
    broker.get_index = index
    clock.t = 600
    assert r.step(timeout=0) is True
    clock.t = 900
    r.step(timeout=0)
    assert r.stats.indices == 2 and r.stats.index_failures == 2
    assert sum("지수를 받지 못했어요 (코스닥)" in line for line in out) == 1          # 한 번만 알려요
    (at, got, failed), _ = index_snapshots(conn, DAY)
    assert got["0001"] == {"value": "2650.12", "change": "-3.21", "rate": "-0.12"}   # 받은 글자 그대로
    assert failed == {"1001": "지수 응답 없음"} and at == dt.datetime(2026, 11, 23, 10, 0)
    assert conn.execute("select count(*) from ledger_events").fetchone()[0] == events   # 원장에는 없음


def test_cancel_in_the_runner(opened):
    """R-45: cancel asks the broker first, then waits for the broker's confirmed quantity."""
    conn, broker = opened
    r = runner(conn, broker, Clock(), out := [])
    r.on_command("buy 069500 5 79000")
    cid = next(iter(r.session.oms.orders))
    assert r.on_command("cancel 7") is True and "찾지 못했어요" in out[-1]
    assert r.on_command("cancel 1") is True
    assert ("cancel", "0000000001") in broker.calls
    assert r.session.oms.orders[cid].status.value == "CANCELED"          # the poll right after saw it
    assert any("취소 요청을 증권사가 받았어요" in line for line in out)
    assert r.session.open_orders() == []                                 # no cash reserved any more
    assert r.on_command("cancel 1") is True and "CANCELED 상태라 취소할 수 없어요" in out[-1]
    kind, = conn.execute("select count(*) from broker_snapshots where kind = 'CANCEL_REQUEST'").fetchone()
    assert kind == 1
    logged = conn.execute("select outcome, target from audit_log where action = 'ORDER_CANCEL'").fetchall()
    assert logged == [("DONE", cid)]                                     # R-85: the request is in the audit log


def test_a_cancel_refused_by_the_broker_changes_nothing(opened):
    conn, broker = opened
    r = runner(conn, broker, Clock(), out := [])
    r.on_command("buy 069500 2 79000")
    broker.fill("0000000001", 79_000)                 # filled before the cancel got there
    r.on_command("cancel 1")
    assert "취소하지 않았어요" in out[-1] and "FILLED" in out[-1]       # the poll first booked the fill
    assert r.books.ledger.position("069500").qty == 3


def test_a_restarted_process_remembers_a_pending_cancel(opened):
    conn, broker = opened
    r = runner(conn, broker, Clock(), [])
    r.on_command("buy 069500 4 79000")
    broker.cancel_order = lambda ack: broker.calls.append(("cancel", ack.order_no))   # confirmation comes later
    r.on_command("cancel 1")
    assert r.session.oms.orders["S20261123-0001"].status.value == "CANCEL_PENDING"
    again = runner(conn, broker, Clock(), out := [])
    assert again.session.oms.orders["S20261123-0001"].status.value == "CANCEL_PENDING"
    again.print_status()
    assert any("(취소 요청 중)" in line for line in out)


def test_cli_cancel(opened, capsys):
    conn, broker = opened
    env = {"MINISTP_DATABASE_URL": URL, "MINISTP_KIS_APP_KEY": "k", "MINISTP_KIS_APP_SECRET": "s",
           "MINISTP_KIS_ACCOUNT": "12345678-01"}
    at = lambda: dt.datetime(2026, 11, 23, 10, 0)  # noqa: E731
    assert cli.run(["order", "069500", "buy", "3", "--limit", "79000"], environ=env,
                   client_factory=lambda cfg: broker, now=at, sleep=lambda s: None) == 0
    capsys.readouterr()
    assert cli.run(["cancel", "1"], environ=env, client_factory=lambda cfg: broker, now=at,
                   sleep=lambda s: None) == 0
    assert "취소 확인: 체결 0주, 취소 3주" in capsys.readouterr().out
    assert cli.run(["cancel", "1"], environ=env, client_factory=lambda cfg: broker, now=at,
                   sleep=lambda s: None) == 1
    assert "취소할 수 없어요" in capsys.readouterr().out
def test_settlements_due_today_are_booked_when_the_runner_starts(opened):
    """Found by the random operations test: on a settlement day the broker's 예수금 D+0 already
    includes the settlement, but the ledger only settled at `daily`, so every intraday recon broke."""
    conn, broker = opened
    r = runner(conn, broker, Clock(), [])
    r.on_command("buy 069500 2")
    broker.fill("0000000001", 80_000)
    r.poll()
    daily_close(books(conn), broker, DAY)
    settle_day = D("2026-11-25")                      # T+2
    broker.set_day(settle_day)
    broker.orders[settle_day] = {}
    out = []
    r2 = IntradayRunner(books(conn), broker, settle_day, queue.Queue(), monotonic=Clock(), out=out.append,
                        settle_wait=lambda: None, now=lambda: dt.datetime(2026, 11, 25, 9, 1))
    r2.poll("시작 시 확인")
    assert any(line.startswith("결제 1건 반영") for line in out)
    assert all(x.status.value == "MATCH" for x in r2.recon())        # CASH_D0 matches the broker
    rep = daily_close(books(conn), broker, settle_day)
    assert rep.settled == [] and rep.clean                            # nothing left for the close


def test_while_the_feed_is_up_an_unannounced_fill_waits_one_poll(opened):
    """R-76 (v1.76): a fill the query shows but no notice announced may have its notice on the way,
    so the periodic poll books it only if it is still unannounced one poll later."""
    conn, broker = opened
    clock, out = Clock(), []
    r = runner(conn, broker, clock, out)
    r.events.put(("feed", "up", "ok", dt.datetime(2026, 11, 23, 10, 0)))
    r.step(timeout=0)
    r.on_command("buy 069500 1")
    broker.fill("0000000001", 80_100)                # its notice got lost
    clock.t = 61
    r.step(timeout=0)
    assert r.books.ledger.position("069500").qty == 1
    clock.t = 122
    r.step(timeout=0)
    assert r.books.ledger.position("069500").qty == 2 and r.stats.polls_booked == 1


def test_a_restarted_runner_does_not_take_a_resent_notice_again(opened):
    conn, broker = opened
    r = runner(conn, broker, Clock(), [])
    r.on_command("buy 069500 2")
    broker.fill("0000000001", 80_000)
    n = notice("0000000001", 2, 80_000)
    r.events.put(("notice", n, dt.datetime(2026, 11, 23, 10, 0, 1)))
    r.step(timeout=0)
    assert r.books.ledger.position("069500").qty == 3
    again = runner(conn, broker, Clock(), [])
    assert (n.order_no, n.time, n.qty, n.price) in again.session._seen_notices
    again.events.put(("notice", n, dt.datetime(2026, 11, 23, 10, 0, 5)))
    again.step(timeout=0)
    assert again.books.ledger.position("069500").qty == 3


def test_fills_at_several_prices_with_no_notice_reach_the_ledger_at_the_broker_total(opened):
    """12/5 리뷰 결함 4: 통보 없이(`order`·`daily`만) 한 주문이 여러 가격으로 체결돼도 원장에 들어가요.
    전에는 ODD_FILL_PRICE로 영영 반영되지 않아 대사가 매일 어긋났어요. 저장된 원장은 다시 읽어도 그대로 재생돼요."""
    from ministp.broker import BrokerOrder
    conn, broker = opened
    r = runner(conn, broker, Clock(), [])
    r.on_command("buy 069500 3")
    o = broker.orders[DAY]["0000000001"]             # 2주 @80,000 + 1주 @80,050: 평균 80,016.67
    broker.orders[DAY]["0000000001"] = BrokerOrder(o.order_no, o.symbol, o.side, 3, 3, 240_050, 0, 0)
    booked = r.poll()
    assert booked == ["20261123-0000000001-1", "20261123-0000000001-2"]
    assert [a.kind for a in r.session.anomalies] == ["AVERAGED_FILL"]
    led = books(conn).ledger                          # 다시 읽기: 저장된 행과 재생 결과 대조를 지나요
    pos = led.position("069500")
    assert (pos.qty, pos.book_cost) == (4, 80_540 + 240_050)
    assert [led.execution_result(e).gross for e in booked] == [80_016, 2 * 80_017]
    again = runner(conn, broker, Clock(), [])         # 다시 띄워도 더 반영할 게 없어요
    assert again.poll() == [] and again.session.anomalies == []
