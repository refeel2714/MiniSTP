"""증권사 응답이 이상할 때 (v1.95): 가격 0, 주문내역 중복 행, 늦게 보이는 체결, 다시 온 체결통보, 답 없는 조회.

어느 경우에도 원장에 잘못된 값이 들어가거나 같은 체결이 두 번 들어가지 않고, 다음 실행이 그날을 끝내요.
"""
import datetime as dt

import pytest

from db import faults
from db.faults import CAL, D1, FEES, books, new_broker, runner
from ministp import __main__ as cli
from ministp import approval, audit
from ministp.approval import Line
from ministp.broker import BrokerError, KisError, OrderOutcomeUnknown
from ministp.broker.kis_ws import FillNotice
from ministp.ledger import ExecutionEvent, LedgerHaltedError, NavEvent, RevaluationEvent, Side
from ministp.ops import OpsError, clean_streak, daily_close, load_books, open_books, recon_days

psycopg = pytest.importorskip("psycopg")
pytestmark = [pytest.mark.db, pytest.mark.skipif(not faults.URL, reason="MINISTP_TEST_DATABASE_URL not set")]
NOW = dt.datetime.combine(D1, dt.time(10, 0))


@pytest.fixture
def conn():
    faults.fresh_database()
    with psycopg.connect(faults.URL, autocommit=True) as c:
        yield c


@pytest.fixture
def broker(conn):
    b = new_broker()
    open_books(books(conn), b, D1)
    return b


def buy(conn, broker, qty=2, price=80_000, fill=True) -> str:
    """An approved buy of KODEX goes out; returns the broker's order number."""
    with audit.acting_as("CLI", "kim"):
        r = runner(conn, broker, D1)
        approval.submit(r.books, D1, D1, [Line("069500", Side.BUY, qty, price)], self_approve=True, now=NOW)
        r.send_requests()
    no = list(broker.orders[D1])[-1]
    if fill:
        broker.fill(no, qty, price)
    return no


def events(conn, kind):
    return [e for e in books(conn).ledger.events if isinstance(e, kind)]


def test_a_zero_close_is_never_booked_and_the_next_daily_finishes_the_day(conn, broker):
    """증권사가 가격을 주지 못해 0이 오면, 전에는 보유가 0원으로 평가되고 대사가 맞으면 그 기준가로 그날이 마감됐어요."""
    buy(conn, broker)
    broker.prices["069500"] = 0
    with pytest.raises(OpsError, match="종가가 올바르지 않아 평가하지 않았어요: 069500 0"):
        daily_close(books(conn), broker, D1)
    assert len(events(conn, ExecutionEvent)) == 1                      # 체결 반영은 남아요
    assert events(conn, RevaluationEvent) == [] and events(conn, NavEvent) == []
    assert books(conn).ledger.closed_days() == {} and recon_days(conn) == {}

    broker.prices["069500"] = 80_540
    rep = daily_close(books(conn), broker, D1)
    assert rep.booked == [] and rep.clean and rep.closed
    assert rep.nav.net_assets == 99_919_450 - 160_020 + 3 * 80_540


def test_the_ledger_itself_refuses_a_close_that_is_not_a_positive_whole_number(conn, broker):
    led = books(conn).ledger
    for bad in (0, -1, 80_540.0, True):
        with pytest.raises(ValueError, match="positive whole number"):
            led.revalue(D1, {"069500": bad})
        with pytest.raises(ValueError, match="positive whole number"):
            led.nav(D1, {"069500": bad})
    assert books(conn).ledger.events == led.events and len(led.events) == 2    # 시작값 둘 그대로


def test_an_order_the_broker_lists_twice_is_one_order(conn, broker):
    """이어받기(연속 조회) 사이에 주문이 들어오면 같은 주문이 두 쪽에 걸쳐 나와요. 두 번 세면 그날 체결 수량 대사가 깨져요."""
    buy(conn, broker)
    real = broker.daily_orders
    broker.daily_orders = lambda day: real(day) + real(day)
    rep = daily_close(books(conn), broker, D1)
    assert len(rep.booked) == 1 and len(events(conn, ExecutionEvent)) == 1
    assert rep.anomalies == [] and rep.clean and rep.closed
    exec_qty = next(r for r in rep.results if r.item == "EXEC_QTY")
    assert (exec_qty.internal, exec_qty.broker) == (2, 2)


def test_an_unanswered_order_listed_twice_is_still_found(conn, broker):
    """R-103: 답이 없던 주문은 주문내역에서 '같은 모양이 하나'일 때만 찾아요. 중복 행이 둘로 보이면 영영 못 찾았어요."""
    broker.next_outcomes = ["lost"]
    buy(conn, broker, fill=False)
    r = runner(conn, broker, D1)
    assert len(r.session.unacked) == 1
    real = broker.daily_orders
    broker.daily_orders = lambda day: real(day) + real(day)
    r.poll()
    assert r.session.unacked == [] and [a.kind for a in r.session.anomalies] == ["UNACKED_ORDER", "UNACKED_FOUND"]


def test_fills_the_broker_shows_late_leave_the_day_open_and_the_next_daily_closes_it(conn, broker):
    """응답 지연: daily 때 주문체결 조회가 아직 체결을 보여 주지 않아요(잔고에는 이미 반영). 대사가 어긋나 마감하지 않고,
    다시 실행하면 체결을 반영하고 기준가를 다시 내서 마감해요. 체결은 한 번만 들어가요."""
    no = buy(conn, broker)
    real = broker.daily_orders
    stale = [o for o in real(D1)]
    stale[-1] = type(stale[-1])(no, "069500", "BUY", 2, 0, 0, 0, 0)
    broker.daily_orders = lambda day: stale
    rep = daily_close(books(conn), broker, D1)
    assert rep.booked == [] and not rep.clean and not rep.closed
    assert {r.item for r in rep.results if r.status.value != "MATCH"} >= {"POSITION_QTY", "CASH_PROJECTED"}

    broker.daily_orders = real
    rep = daily_close(books(conn), broker, D1)
    assert len(rep.booked) == 1 and rep.clean and rep.closed
    assert rep.nav.net_assets == 99_919_450 - 160_020 + 3 * 80_540
    assert len(events(conn, ExecutionEvent)) == 1 and clean_streak(conn, CAL, D1) == 1


def test_a_fill_notice_that_comes_again_after_a_restart_is_not_booked_twice(conn, broker):
    """중복 응답: 체결통보가 재연결 뒤 다시 와요. 반영한 통보는 DB에 남겨 두어 새 프로세스도 알아봐요."""
    no = buy(conn, broker)
    n = FillNotice(no, "069500", "BUY", 2, 80_000, "100500", True, False)
    r = runner(conn, broker, D1)
    r.on_notice(n, NOW)
    r.on_notice(n, NOW)                              # 같은 프로세스에서 한 번 더
    assert len(events(conn, ExecutionEvent)) == 1
    again = runner(conn, broker, D1)                 # run을 다시 띄움
    again.on_notice(n, NOW)
    again.poll()
    assert len(events(conn, ExecutionEvent)) == 1 and again.session.anomalies == []
    assert daily_close(books(conn), broker, D1).clean


class Flaky:
    """A broker whose queries fail while `down` is set, the way KIS does when it cannot be reached."""

    def __init__(self, real):
        self._real, self.down = real, False

    def __getattr__(self, name):
        attr = getattr(self._real, name)
        if name in ("get_balance", "get_price", "daily_orders") and self.down:
            def fail(*a, **kw):
                raise KisError("VTTC0081R: 증권사 응답 없음 (3번 시도, TimeoutError: timed out)")
            return fail
        return attr


def test_run_stays_up_while_the_broker_does_not_answer_and_books_what_it_missed(conn, broker):
    """전에는 주기 조회 한 번이 실패하면 `run`이 오류로 끝났어요(장중에 원장을 쓰는 유일한 프로세스).
    이제 한 번 알리고 다음 주기에 다시 조회해요. 그 사이 온 체결통보도 잃지 않아요."""
    no = buy(conn, broker)
    flaky, said, clock = Flaky(broker), [], [0.0]
    import queue
    q = queue.Queue()
    r = faults.IntradayRunner(books(conn), flaky, D1, q, out=said.append, settle_wait=lambda: None,
                              now=lambda: NOW, monotonic=lambda: clock[0], poll_every=60, recon_every=300,
                              quote_every=10**9, index_every=10**9, send_every=10**9)
    flaky.down = True
    q.put(("notice", FillNotice(no, "069500", "BUY", 2, 80_000, "100500", True, False), NOW))
    assert r.step(timeout=0) is True                          # 통보를 받았지만 조회가 안 돼 아직 반영하지 못함
    for _ in range(3):                                        # 주기 조회와 장중 대사가 돌아올 때마다 실패
        clock[0] += 300
        assert r.step(timeout=0) is True
    assert events(conn, ExecutionEvent) == [] and r.stats.broker_failures >= 4
    assert sum("증권사 조회 실패" in line for line in said) == 1          # 같은 안내는 한 번만
    q.put(("command", "recon", NOW))                           # 창에서 친 명령도 run을 끝내지 않아요
    assert r.step(timeout=0) is True

    flaky.down = False
    clock[0] += 60
    assert r.step(timeout=0) is True
    (e,) = events(conn, ExecutionEvent)
    assert (e.qty, e.price) == (2, 80_000)                     # 통보의 값 그대로, 한 번
    assert any("증권사 조회가 다시 돼요" in line for line in said)
    assert daily_close(books(conn), broker, D1).clean


def test_run_still_stops_when_the_ledger_cannot_be_written(conn, broker):
    """증권사 오류만 넘겨요. 원장을 저장하지 못한 뒤에는 아무것도 더 쓰면 안 되니 `run`은 멈춰요."""
    no = buy(conn, broker)
    with psycopg.connect(faults.URL, autocommit=True) as own:
        r = runner(own, broker, D1)
        faults.kill_backend(own)
        with pytest.raises((LedgerHaltedError, psycopg.OperationalError)):
            r._attempt("주기 조회", r.poll, "주기 조회")
    assert events(conn, ExecutionEvent) == []
    runner(conn, broker, D1).poll()                            # 다시 띄우면 이어서 반영
    assert [(e.exec_id, e.qty) for e in events(conn, ExecutionEvent)] == [(f"20261120-{no}-1", 2)]


def test_an_order_with_no_answer_is_not_sent_again_by_a_restart(conn, broker):
    """주문은 나갔는데 답을 못 받았어요. 다시 띄운 run은 같은 줄을 또 보내지 않고 주문내역에서 찾아요 (R-103 그대로)."""
    broker.next_outcomes = ["lost"]
    buy(conn, broker, fill=False)
    for _ in range(3):
        r = runner(conn, broker, D1)
        with audit.acting_as("CLI", "kim"):
            r.send_requests()
    assert len(broker.orders[D1]) == 1
    r.poll()
    with audit.acting_as("CLI", "kim"):
        r.send_requests()
    assert len(broker.orders[D1]) == 1 and r.session.unacked == []


# ---------- the command line: which database, and what was left ----------

ENV = {"MINISTP_DATABASE_URL": faults.URL, "MINISTP_KIS_APP_KEY": "k", "MINISTP_KIS_APP_SECRET": "s",
       "MINISTP_KIS_ACCOUNT": "12345678-01"}


def run_cli(broker, *argv, hour=16):
    return cli.run(list(argv), environ=ENV, client_factory=lambda cfg: broker, sleep=lambda s: None,
                   now=lambda: dt.datetime.combine(D1, dt.time(hour, 0)))


def test_a_query_error_ends_daily_with_one_plain_line_and_the_next_run_finishes(conn, broker, capsys):
    buy(conn, broker)
    flaky = Flaky(broker)
    flaky.down = True
    assert run_cli(flaky, "daily") == 1
    out = capsys.readouterr().out
    assert "오류: VTTC0081R: 증권사 응답 없음" in out and "Traceback" not in out
    assert recon_days(conn) == {}
    assert run_cli(broker, "daily") == 0
    assert "장부 마감: 2026-11-20까지" in capsys.readouterr().out


def test_a_database_newer_than_the_code_is_refused_by_name_before_anything_is_read(conn, broker, capsys):
    """12/10: 옛 코드의 daily가 남아 있던 MINISTP_DATABASE_URL로 새 DB를 읽다 `KeyError: 'DayClosedEvent'`로 멈췄어요."""
    from ministp.store import migrate as mg
    last = mg.discover()[-1]
    conn.execute(f"insert into {mg.TABLE} (version, name, erd_version, checksum) values (%s, 'from_the_future', '9.99', 'x')",
                 (last.version + 1,))
    before = conn.execute("select count(*) from ledger_events").fetchone()[0]
    for cmd in (["daily"], ["status"], ["resolve", "1", "TIMING", "메모"], ["open"]):
        assert run_cli(broker, *cmd) == 1
        out = capsys.readouterr().out
        assert f"연결된 DB '{conn.info.dbname}'가 이 코드보다 새 버전이에요" in out, cmd
        assert f"DB {last.version + 1:04d}·ERD v9.99, 코드 {last.version:04d}·ERD v{last.erd_version}" in out
        assert "MINISTP_DATABASE_URL" in out and "git pull" in out and "Traceback" not in out
    assert conn.execute("select count(*) from ledger_events").fetchone()[0] == before


def test_a_database_older_than_the_code_is_refused_by_name(conn, broker, capsys, monkeypatch):
    from ministp.store import migrate as mg
    real = mg.discover()
    extra = mg.Migration(real[-1].version + 1, "next_one", "select 1", erd_version="9.99")
    monkeypatch.setattr(mg, "discover", lambda directory=None: real + [extra])
    assert run_cli(broker, "daily") == 1
    out = capsys.readouterr().out
    assert f"연결된 DB '{conn.info.dbname}'의 스키마가 이 버전의 코드보다 오래됐어요" in out
    assert f"(DB {real[-1].version:04d}, 코드 {extra.version:04d}·ERD v9.99)" in out and "db-migrate" in out
    assert recon_days(conn) == {}


def test_an_event_this_code_does_not_know_is_said_in_words():
    from ministp.store import SchemaError
    from ministp.store.postgres import from_payload
    with pytest.raises(SchemaError, match=r"모르는 이벤트\(SomethingNewEvent\)가 DB에 있어요"):
        from_payload("SomethingNewEvent", {"date": "2026-12-10"})
    with pytest.raises(SchemaError, match="DayClosedEvent 이벤트가 이 버전의 코드와 모양이 달라요"):
        from_payload("DayClosedEvent", {"date": "2026-12-10", "a_new_field": 1})


def test_a_command_that_talks_to_the_broker_never_runs_on_a_sample_database():
    from types import SimpleNamespace
    from ministp.ops import refuse_sample_database
    refuse_sample_database(SimpleNamespace(info=SimpleNamespace(dbname="ministp")), "daily")
    for name in ("ministp_sample", "ministp_sample_v226", "MiniSTP_Sample_Preview"):
        with pytest.raises(OpsError, match=f"연결된 DB '{name}'는 샘플 DB예요. daily는") as e:
            refuse_sample_database(SimpleNamespace(info=SimpleNamespace(dbname=name)), "daily")
        assert "Remove-Item Env:MINISTP_DATABASE_URL" in str(e.value)


def test_losing_the_database_in_the_middle_is_told_apart_from_not_reaching_it():
    lost = cli.db_error_hint("terminating connection due to administrator command")
    assert "실행 도중 끊겼어요" in lost and "반쪽 기록은 없어요" in lost and "다시 실행" in lost
    assert "실행 도중 끊겼어요" in cli.db_error_hint("consuming input failed: server closed the connection unexpectedly")
    assert "실행 중이 아니에요" in cli.db_error_hint("connection refused")
    assert BrokerError in KisError.__mro__ and not issubclass(OrderOutcomeUnknown, BrokerError)
