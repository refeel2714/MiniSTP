"""장애 주입 도구 (장애 복구 시험용): 프로세스가 죽는 자리, 증권사 통신 오류, 한 운영 시나리오.

프로세스가 죽는 자리는 DB에 무엇이 남았는지로만 갈려요. 그래서 '커밋 하나'마다 그 직전에 죽여 보면 가능한 모든 반쪽 상태를
밟아요: 트랜잭션 밖의 쓰기 한 문장, 가장 바깥 트랜잭션의 커밋 직전, 증권사에 주문·취소를 보내기 직전과 직후(답을 못 받고 죽음).
트랜잭션 안에서 죽는 것은 그 트랜잭션 직전에 죽는 것과 같아요(되돌려지므로).

`Crash`는 BaseException이라 `except Exception`에 잡히지 않아요: 죽은 프로세스는 뒷정리도 하지 못하니까요.
"""
import datetime as dt
import os
import re
import time

import psycopg

from ministp import approval, audit
from ministp.accounting import Account
from ministp.approval import Line
from ministp.broker import KisError
from ministp.broker.kis_ws import FillNotice
from ministp.broker.sim import SimBroker
from ministp.cli import krx_calendar
from ministp.fees import FeeSchedule
from ministp.instruments import AssetType, Instrument, Market
from ministp.ledger import ExecutionEvent, SettlementEvent, Side
from ministp.ops import (IntradayRunner, OpsError, acquire_writer, add_instrument, clean_streak, daily_close,
                         load_books, open_books, recon_days)
from ministp.store import PostgresLedgerStore
from ministp.store.integrity import integrity_report

URL = os.environ.get("MINISTP_TEST_DATABASE_URL")
CAL = krx_calendar()
FEES = FeeSchedule.kis_paper()
D = dt.date.fromisoformat
KODEX = Instrument("069500", "KODEX 200", Market.KOSPI, AssetType.ETF)
D1, D2, D3, D4 = D("2026-11-20"), D("2026-11-23"), D("2026-11-24"), D("2026-11-25")
WRITE = re.compile(r"\b(insert\s+into|update\s|delete\s+from)", re.I)
IDLE = psycopg.pq.TransactionStatus.IDLE


class Crash(BaseException):
    """The process died here."""


class Ticker:
    """Counts the places a process can die, and at the `at`-th one (once) either the process dies (`crash`)
    or the database connection does (`dbdown`: PostgreSQL restarted or the network dropped; the process lives
    on and meets the error wherever it next touches the database), or a query to the broker fails
    (`brokererr`: counted over the broker's queries only)."""

    def __init__(self, at: int | None = None, mode: str = "crash"):
        self.at, self.mode, self.n, self.labels, self.fired = at, mode, 0, [], False
        self.conn = None           # the connection of the process that is running now
        self.seen = None           # the error the injected failure ended the step with (None: the step went on)

    def tick(self, label: str) -> None:
        if label.startswith("read:") != (self.mode == "brokererr"):
            return                 # `brokererr` counts the broker's queries and nothing else; the others skip them
        self.n += 1
        self.labels.append(label)
        if self.n == self.at:
            self.fired = True
            if self.mode == "crash":
                raise Crash(f"#{self.n} {label}")
            if self.mode == "brokererr":
                raise KisError(f"{label}: 증권사 응답 없음 (시험)")
            kill_backend(self.conn)


def kill_backend(conn) -> None:
    """End the server side of `conn`, the way a PostgreSQL restart or a dropped network does."""
    pid = conn.info.backend_pid
    with psycopg.connect(URL, autocommit=True) as side:
        side.execute("select pg_terminate_backend(%s)", (pid,))
        for _ in range(200):       # it is gone when the server no longer lists it
            if side.execute("select 1 from pg_stat_activity where pid = %s", (pid,)).fetchone() is None:
                return
            time.sleep(0.005)


class CrashCursor(psycopg.Cursor):
    def _tick(self, query) -> None:
        conn = self.connection
        text = query if isinstance(query, str) else str(query)
        if conn.info.transaction_status == IDLE and WRITE.search(text):   # autocommit: this statement is a commit
            conn.ticker.tick("db: " + " ".join(text.split())[:60])

    def execute(self, query, params=None, **kw):
        self._tick(query)
        return super().execute(query, params, **kw)

    def executemany(self, query, params_seq, **kw):
        self._tick(query)
        return super().executemany(query, params_seq, **kw)


class CrashConnection(psycopg.Connection):
    ticker: Ticker

    def transaction(self, *a, **kw):
        outer = super().transaction(*a, **kw)
        conn = self

        class Tx:
            def __enter__(self):
                self.top = conn.info.transaction_status == IDLE
                return outer.__enter__()

            def __exit__(self, et, ev, tb):
                if et is None and self.top:
                    try:
                        conn.ticker.tick("db: commit")     # dies before the commit: everything inside is lost
                    except Crash as c:
                        outer.__exit__(Crash, c, None)
                        raise
                return outer.__exit__(et, ev, tb)
        return Tx()


def connect(ticker: Ticker | None = None) -> psycopg.Connection:
    conn = CrashConnection.connect(URL, autocommit=True, cursor_factory=CrashCursor)
    conn.ticker = ticker or Ticker()
    conn.ticker.conn = conn
    return conn


class CrashBroker:
    """The broker as one process sees it: it can die just before an order leaves, or just after (answer lost)."""

    def __init__(self, real, ticker: Ticker):
        self._real, self._ticker = real, ticker

    def __getattr__(self, name):
        return getattr(self._real, name)

    def get_balance(self):
        self._ticker.tick("read: 잔고 조회")
        return self._real.get_balance()

    def get_price(self, symbol):
        self._ticker.tick(f"read: 현재가 {symbol}")
        return self._real.get_price(symbol)

    def daily_orders(self, day):
        self._ticker.tick("read: 주문체결 조회")
        return self._real.daily_orders(day)

    def place_order(self, symbol, side, qty, limit_price):
        self._ticker.tick("broker: 주문 보내기 직전")
        ack = self._real.place_order(symbol, side, qty, limit_price)
        self._ticker.tick("broker: 주문은 나갔고 답을 받기 전")
        return ack

    def cancel_order(self, ack):
        self._ticker.tick("broker: 취소 보내기 직전")
        self._real.cancel_order(ack)
        self._ticker.tick("broker: 취소는 나갔고 답을 받기 전")


# ---------- the scenario: four business days of one account ----------

def fresh_database() -> None:
    with psycopg.connect(URL, autocommit=True) as c:
        c.execute("drop schema if exists public cascade; create schema public")
        PostgresLedgerStore(c).init_schema()
        add_instrument(c, KODEX)
        with audit.acting_as("CLI", "kim"):
            approval.add_user(c, "kim", "김", D("2026-01-01"))
            approval.grant(c, "kim", "RIGHTS_ADMIN", D("2026-01-01"))
            approval.grant(c, "kim", "ORDER_WRITE", D("2026-01-01"))
            approval.grant(c, "kim", "ORDER_APPROVE", D("2026-01-01"), self_approve=True)


def new_broker() -> SimBroker:
    """The paper account before MiniSTP: one share bought on 11-18 outside it, settled by 11-20."""
    b = SimBroker(CAL, FEES, {"069500": KODEX}, 100_000_000, {"069500": 80_540}, D("2026-11-18"))
    no = b.place_order("069500", "BUY", 1, None).order_no
    b.fill(no, 1, 80_540)
    b.set_day(D1)
    return b


def books(conn):
    return load_books(conn, CAL, FEES)


def runner(conn, broker, day, **kw) -> IntradayRunner:
    import queue
    return IntradayRunner(books(conn), broker, day, queue.Queue(), out=lambda *_: None,
                          settle_wait=lambda: None, now=lambda: dt.datetime.combine(day, dt.time(10, 0)), **kw)


def step_open(day):
    def open_(conn, broker, attempt):
        try:
            open_books(books(conn), broker, day)
        except OpsError as e:           # the operator runs `open` again and is told it is already done
            if "이미" not in str(e):
                raise
    return open_


def step_order(day, side, qty, price):
    """`run` starts (polls first), the operator settles an unanswered order, and the approved request goes out.
    After a crash the operator does what the screens tell them: confirm the unanswered order against the HTS,
    and ask again only when no order of theirs is live."""
    def order(conn, broker, attempt):
        with audit.acting_as("CLI", "kim"):
            r = runner(conn, broker, day)
            r.poll("시작 시 확인")
            for cid in list(r.session.unacked):      # the poll did not find it at the broker: it never arrived
                r.confirm(cid, None)
            live = [q for q in approval.requests(conn, account_id="A0001", trade_date=day)
                    if q.status in ("PENDING", "APPROVED", "SENT")]
            if not live:
                approval.submit(r.books, day, day, [Line("069500", side, qty, price)], self_approve=True,
                                now=dt.datetime.combine(day, dt.time(10, 0)))
            r.send_requests()
    return order


def fill_all(day, price):
    def world(broker):
        for o in list(broker.orders.get(day, {}).values()):
            if o.filled_qty + o.canceled_qty < o.qty:
                broker.fill(o.order_no, o.qty - o.filled_qty, price)
    return world


def step_fills(day, price, with_notice=True):
    """The fill arrives as a notice while `run` is up. After a crash, `run` starts again and its first poll
    takes what the notice would have (a notice is not sent twice by the broker)."""
    def fills(conn, broker, attempt):
        r = runner(conn, broker, day)
        if attempt == 0 and with_notice:
            for o in broker.orders[day].values():
                r.on_notice(FillNotice(o.order_no, o.symbol, o.side, o.filled_qty, price, "100500", True, False),
                            dt.datetime.combine(day, dt.time(10, 5)))
        else:
            r.poll("시작 시 확인")
    return fills


def step_daily(day):
    def daily(conn, broker, attempt):
        with audit.acting_as("CLI", "kim"):
            daily_close(books(conn), broker, day)
    return daily


def set_day(day):
    return lambda broker: broker.set_day(day)


# (name, step) runs in a process that can die; a bare callable is the world moving on (the broker, the date)
SCENARIO = [
    ("open", step_open(D1)),
    ("D1 매수 주문", step_order(D1, Side.BUY, 2, 80_000)),
    fill_all(D1, 80_000),
    ("D1 체결 반영", step_fills(D1, 80_000)),
    ("D1 daily", step_daily(D1)),
    set_day(D2),
    ("D2 매도 주문", step_order(D2, Side.SELL, 1, 80_600)),
    fill_all(D2, 80_600),
    ("D2 체결 반영", step_fills(D2, 80_600, with_notice=False)),
    ("D2 daily", step_daily(D2)),
    set_day(D3),
    ("D3 daily (D1 매수 결제)", step_daily(D3)),
    set_day(D4),
    ("D4 daily (D2 매도 결제)", step_daily(D4)),
]


def play(crash_at: int | None = None, scenario=None, mode: str = "crash", setup=None, state=None):
    """Run the scenario with one failure at the `crash_at`-th place, then start that step again as a new
    process, the way the operator runs the command again. Returns (the books and the broker at the end,
    the ticker). A step that fails for any other reason, or fails twice, raises."""
    scenario = SCENARIO if scenario is None else scenario
    (setup or fresh_database)()
    broker = rich_broker() if scenario is RICH else new_broker()
    ticker = Ticker(crash_at, mode)
    for item in scenario:
        if callable(item):
            item(broker)
            continue
        name, step = item
        for attempt in (0, 1):
            hit_before = ticker.fired
            conn = connect(ticker)
            try:
                acquire_writer(conn)                 # one writer; the lock goes with the connection
                step(conn, CrashBroker(broker, ticker), attempt)
                break
            except Crash:
                if attempt:
                    raise
                ticker.seen = "Crash"
            except Exception as e:
                if attempt or hit_before or not ticker.fired:    # not the failure this run injected
                    raise
                ticker.seen = f"{type(e).__name__}: {e}"         # what the operator was shown
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
    return (state or final_state)(broker), ticker


def final_state(broker) -> dict:
    with psycopg.connect(URL, autocommit=True) as conn:
        b = books(conn)                 # replays the events and checks them against the stored rows
        led = b.ledger
        bad = [f"{c.title}: {c.detail}" for c in integrity_report(conn, CAL, FEES, b.instruments) if not c.ok]
        days = recon_days(conn)
        return {
            "integrity": bad,
            "cash": led.cash_balance(), "projected": led.projected_cash(), "units": led.units,
            "positions": {s: (p.qty, p.book_cost) for s, p in led.positions().items()},
            "balances": {a.code: led.account_balance(a) for a in Account if led.account_balance(a)},
            "closed": {str(d): (n.net_assets, n.units, str(n.nav_per_1000)) for d, n in led.closed_days().items()},
            "executions": sorted((str(e.trade_date), e.symbol, e.side.value, e.qty, e.price)
                                 for e in led.events if isinstance(e, ExecutionEvent)),
            "settlements": sum(isinstance(e, SettlementEvent) for e in led.events),
            "journal": [(str(e.date), e.kind, e.source_id, tuple((ln.account.code, ln.debit, ln.credit) for ln in e.lines))
                        for e in led.journal],
            "recon": {str(d): (r.breaks, r.open_breaks) for d, r in days.items()},
            "streak": clean_streak(conn, CAL, max(days)) if days else 0,
            "unanswered": conn.execute("select count(*) from oms_orders o left join oms_order_acks a using (client_id)"
                                       " where a.client_id is null").fetchone()[0],
            "broker": (broker.cash, {s: tuple(p) for s, p in broker.positions.items()},
                       {str(d): [(o.symbol, o.side, o.qty, o.filled_qty, o.canceled_qty) for o in day.values()]
                        for d, day in broker.orders.items()}),
        }


# ---------- a fuller scenario: book allocation, partial fills, a cancel, a deposit, a dividend ----------

SAMSUNG = Instrument("005930", "삼성전자", Market.KOSPI, AssetType.STOCK)
DIVIDEND_NET = None      # what the broker pays on D3; read from the books of the uninterrupted run


def rich_database() -> None:
    from ministp import allocation, rights
    fresh_database()
    with psycopg.connect(URL, autocommit=True) as c, audit.acting_as("CLI", "kim"):
        add_instrument(c, SAMSUNG)
        allocation.set_uses_books(c, "A0001", True, "장부 배분 시작")
        allocation.add_book(c, "A0001", "FVOCI", "전략적 지분", opened_on=D1)       # B0002
        allocation.add_book(c, "A0001", "FVPL", "신사업부", opened_on=D1)           # B0003
        rights.add_dividend(c, "069500", D1, D3, "450", "분기 분배금")


def rich_broker() -> SimBroker:
    b = new_broker()
    b.instruments["005930"] = SAMSUNG
    b.prices["005930"] = 61_000
    return b


def step_order_split(day, side, qty, price, split):
    """As `step_order`, for SAMSUNG with the fill divided over books (R-120)."""
    def order(conn, broker, attempt):
        with audit.acting_as("CLI", "kim"):
            r = runner(conn, broker, day)
            r.poll("시작 시 확인")
            for cid in list(r.session.unacked):
                r.confirm(cid, None)
            live = [q for q in approval.requests(conn, account_id="A0001", trade_date=day)
                    if q.status in ("PENDING", "APPROVED", "SENT")]
            if not live:
                approval.submit(r.books, day, day, [Line("005930", side, qty, price)], self_approve=True,
                                now=dt.datetime.combine(day, dt.time(10, 0)), allocations=[split])
            r.send_requests()
    return order


def partial_fill(day, qty, price):
    def world(broker):
        (o,) = broker.orders[day].values()
        broker.fill(o.order_no, qty, price)
    return world


def step_notice(day, qty, price, at):
    """One fill notice with its own quantity and price; after a crash the restarted `run` polls instead."""
    def notice(conn, broker, attempt):
        r = runner(conn, broker, day)
        if attempt == 0:
            (o,) = broker.orders[day].values()
            r.on_notice(FillNotice(o.order_no, o.symbol, o.side, qty, price, at, True, False),
                        dt.datetime.combine(day, dt.time(10, 5)))
        else:
            r.poll("시작 시 확인")
    return notice


def step_cancel(day):
    """The operator cancels the unfilled rest. Run again, a cancel that already went is not asked for twice."""
    def cancel(conn, broker, attempt):
        with audit.acting_as("CLI", "kim"):
            r = runner(conn, broker, day)
            r.poll("시작 시 확인")
            for o in r.session._open_orders():
                if o.status.value in ("SUBMITTED", "PARTIALLY_FILLED"):
                    r.cancel(o.order_id)
            r.poll("취소 확인")
    return cancel


def step_deposit(day, amount):
    def deposit(conn, broker, attempt):
        from ministp import cash
        with audit.acting_as("CLI", "kim"):
            b = books(conn)
            if not any(m.date == day and m.amount == amount for m in b.ledger.cash_movements()):
                cash.deposit(b, day, amount, "추가 납입", today=day)
    return deposit


def pay_dividend(broker):
    broker.move_cash(DIVIDEND_NET)


RICH = [
    ("open", step_open(D1)),
    ("D1 매수 주문 (장부 셋)", step_order_split(D1, Side.BUY, 10, 61_000, {"B0001": 4, "B0002": 3, "B0003": 3})),
    partial_fill(D1, 6, 60_900),
    ("D1 체결통보 1", step_notice(D1, 6, 60_900, "100500")),
    partial_fill(D1, 3, 61_000),
    ("D1 체결통보 2", step_notice(D1, 3, 61_000, "100700")),
    ("D1 잔량 취소", step_cancel(D1)),
    ("D1 daily", step_daily(D1)),
    set_day(D2),
    lambda broker: broker.move_cash(1_000_000),
    ("D2 입금", step_deposit(D2, 1_000_000)),
    ("D2 매도 주문 (FVPL 두 장부)", step_order_split(D2, Side.SELL, 5, 61_500, {"B0001": 2, "B0003": 3})),
    partial_fill(D2, 5, 61_500),
    ("D2 체결 반영", step_fills(D2, 61_500, with_notice=False)),
    ("D2 daily", step_daily(D2)),
    set_day(D3),
    pay_dividend,
    ("D3 daily (결제·배당 입금)", step_daily(D3)),
    set_day(D4),
    ("D4 daily (매도 결제)", step_daily(D4)),
]


def rich_state(broker) -> dict:
    from ministp import allocation
    st = final_state(broker)
    with psycopg.connect(URL, autocommit=True) as conn:
        b = books(conn)
        bl = allocation.book_ledger(conn, b.ledger, "A0001")
        st["books"] = {bid: {s: (p.qty, p.cost) for s, p in bl.holdings(bid).items() if p.qty}
                       for bid in sorted(bl.books)}
        st["book_balances"] = {f"{k[0]}:{k[1]}": v for k, v in sorted(bl.balances().items()) if v}
        st["dividends"] = {i: (x.status, x.accrued, x.paid_gross, x.tax) for i, x in b.ledger.dividends().items()}
        st["rows"] = {t: conn.execute(f"select count(*) from {t}").fetchone()[0]
                      for t in ("execution_allocations", "unallocated_executions", "cash_allocations",
                                "book_journal_entries", "book_journal_lines", "position_ledger", "cash_ledger")}
        st["orders"] = conn.execute("select outcome, count(*) from oms_order_acks group by 1 order by 1").fetchall()[:1]
    return st


def play_rich(crash_at=None, mode="crash"):
    global DIVIDEND_NET
    if DIVIDEND_NET is None:          # the uninterrupted run tells what the dividend pays after tax
        DIVIDEND_NET = 0
        fresh = play(None, RICH, setup=rich_database, state=lambda broker: dividend_net())
        DIVIDEND_NET = fresh[0]
    return play(crash_at, RICH, mode, setup=rich_database, state=rich_state)


def dividend_net() -> int:
    with psycopg.connect(URL, autocommit=True) as conn:
        (d,) = books(conn).ledger.dividends().values()
        return d.paid_gross - d.tax
