"""Day-to-day operation on a persistent ledger (Phase 2 paper trading).

Three jobs, each a separate process run by the owner:

* ``open_books``  – once: broker cash and holdings become the ledger's opening state.
* ``place_order`` – any time during market hours: risk -> OMS -> broker, intent and
  answer stored in ``oms_orders`` / ``oms_order_acks``, fills booked if they arrive.
* ``daily_close`` – once per business day after the close: settlements due, fills,
  valuation and NAV, then reconciliation stored in ``broker_snapshots`` /
  ``recon_results`` (spec R-70~74).

Everything a job needs is rebuilt from the database, so jobs can run on
different days and any of them can be re-run safely.
"""
import datetime as dt
import json
from dataclasses import dataclass, field

import psycopg
from psycopg.types.json import Jsonb

from .broker.base import BrokerError, BrokerGateway, OrderAck
from .calendar import BusinessCalendar
from .capacity import Capacity, OpenOrder, capacity, pending_buy_value
from .fees import FeeSchedule
from .instruments import AssetType, Instrument, Market
from .ledger import ExecutionEvent, LateExecutionEvent, Ledger, NavEvent, NavRow, SettlementEvent, Side, book_date
from .master import Listing, NotTradable
from .oms import InvalidTransition, OrderStatus
from .quotes import (DEFAULT_MOVE_ALERT, INDEX_KIND, INDICES, KIND as QUOTE_KIND, MOVE_KIND, MoveWatch, Quote,
                     change_pct, latest_quotes, marks, moves_today, prev_close, valid_price)
from .recon import Cause, ReconResult, Status
from . import audit
from .session import Anomaly, TradingSession, failure_text
from .store import DEFAULT_ACCOUNT, PostgresLedgerStore, migrate


class OpsError(RuntimeError):
    pass


# ---------- instruments ----------

def add_instrument(conn: psycopg.Connection, inst: Instrument) -> None:
    if conn.execute("select 1 from instruments where symbol = %s", (inst.symbol,)).fetchone():
        raise OpsError(f"이미 등록된 종목이에요: {inst.symbol}")
    with conn.transaction():
        conn.execute("insert into instruments (symbol, name, market, asset_type) values (%s, %s, %s, %s)",
                     (inst.symbol, inst.name, inst.market.value, inst.asset_type.value))
        audit.record(conn, "INSTRUMENT_ADD", target=inst.symbol,
                     detail={"name": inst.name, "market": inst.market.value, "asset_type": inst.asset_type.value})


def load_instruments(conn: psycopg.Connection) -> dict[str, Instrument]:
    return {s: Instrument(s, n, Market(m), AssetType(a)) for s, n, m, a in
            conn.execute("select symbol, name, market, asset_type from instruments")}


def register_from_master(books: "Books", symbols) -> list[Instrument]:
    """R-115: a symbol the books do not know yet is taken from the latest market master and added to
    `instruments` (append-only, so the row stays as it was first seen). Nobody registers instruments by hand."""
    added = []
    for sym in sorted(set(symbols) - set(books.instruments)):
        try:
            inst = books.listing.instrument(sym)
        except NotTradable as e:
            raise OpsError(str(e)) from e
        add_instrument(books.conn, inst)
        books.instruments[sym] = inst      # the ledger shares this dict
        added.append(inst)
    return added


def refuse_halted(books: "Books", symbol: str) -> None:
    """R-115: the master's 거래정지 flag stops the order before it reaches the broker."""
    if books.listing.halted(symbol):
        raise OpsError(f"{symbol}: {books.listing.day} 종목 마스터에 거래정지로 나와 있어요")


# ---------- single writer ----------

WRITER_LOCK = 0x4D53_5450  # "MSTP"


def acquire_writer(conn: psycopg.Connection) -> None:
    """One process appends to the ledger at a time (seq numbers come from the in-memory ledger).
    Held until the connection closes."""
    if not conn.execute("select pg_try_advisory_lock(%s)", (WRITER_LOCK,)).fetchone()[0]:
        raise OpsError("다른 MiniSTP 명령(run 등)이 원장을 쓰고 있어요. 그 창을 먼저 종료해 주세요.")


# ---------- context ----------

@dataclass
class Books:
    conn: psycopg.Connection
    store: PostgresLedgerStore
    ledger: Ledger
    instruments: dict[str, Instrument]
    account_id: str = DEFAULT_ACCOUNT   # the one account these books are (ERD v2.0)
    status: str = "OPEN"                # its current status (account_status_v) when the books were loaded
    listing: Listing = field(default_factory=Listing)   # 최근 받은 종목 마스터 (R-115)


WRONG_DB_HINT = ("다른 DB에 연결한 게 아닌지 먼저 확인해 주세요: 이 창에 MINISTP_DATABASE_URL이 남아 있으면 그 주소의 DB로 가요 "
                 "(PowerShell에서 지우기: Remove-Item Env:MINISTP_DATABASE_URL).")


def require_current_schema(conn: psycopg.Connection) -> None:
    """The code and the database must be the same shape, or nothing is read or written (v1.95 says which
    database it is and which side is behind: on 12/10 an old `daily` read a newer database through a leftover
    `MINISTP_DATABASE_URL` and stopped at an event it did not know).

    * the database is behind the code -> `OpsError`: apply the pending migrations (`db-migrate`);
    * the database is ahead of the code, or its history is not the files' -> `MigrationError`: most likely
      the wrong database or an old folder; never a reason to change the database."""
    name = conn.info.dbname
    migrations = migrate.discover()
    code = f"코드 {migrations[-1].version:04d}·ERD v{migrations[-1].erd_version}" if migrations else "코드 0000"
    done = migrate.applied(conn)
    at = max(done, default=0)
    if not migrate._has_table(conn, "ledger_events"):
        raise OpsError(f"연결된 DB '{name}'에 MiniSTP 원장 테이블이 없어요. 새 DB라면 db-init을 먼저 실행해 주세요. {WRONG_DB_HINT}")
    if at > len(migrations):
        erd = conn.execute(f"select erd_version from {migrate.TABLE} where version = %s", (at,)).fetchone()[0]
        raise migrate.MigrationError(
            f"연결된 DB '{name}'가 이 코드보다 새 버전이에요 (DB {at:04d}·ERD v{erd}, {code}). 이 코드로는 읽지도 쓰지도 "
            f"않았어요. {WRONG_DB_HINT} 이 DB가 맞다면 이 폴더의 코드를 최신으로 받아 주세요(git pull).")
    try:
        todo = migrate.pending(conn, migrations)
    except migrate.MigrationError as e:
        raise migrate.MigrationError(f"연결된 DB '{name}'의 적용 기록이 이 코드와 맞지 않아요: {e} {WRONG_DB_HINT}") from e
    if todo:
        raise OpsError(f"연결된 DB '{name}'의 스키마가 이 버전의 코드보다 오래됐어요 (DB {at:04d}, {code}). "
                       f"남은 마이그레이션 {len(todo)}개를 db-migrate로 적용해 주세요 (먼저 --dry-run으로 리허설). "
                       "아무것도 읽거나 쓰지 않았어요.")


def refuse_sample_database(conn: psycopg.Connection, cmd: str) -> None:
    """v1.95: a command that talks to the real broker never runs on a sample database (its name holds 'sample',
    which `sample-db` insists on). It would book the broker's real fills and balances into made-up books and
    leave the operating database without its day, which is how 12/8 and 12/9 went missing."""
    name = conn.info.dbname
    if "sample" in name.lower():
        raise OpsError(f"연결된 DB '{name}'는 샘플 DB예요. {cmd}는 증권사와 통신하는 운영 명령이라 운영 DB에서만 실행해요. "
                       f"아무것도 기록하지 않았어요. {WRONG_DB_HINT}")


def load_books(conn: psycopg.Connection, calendar: BusinessCalendar, fees: FeeSchedule,
               account_id: str = DEFAULT_ACCOUNT, listing: Listing | None = None) -> Books:
    """The books of one account, replayed from its events and checked against the stored rows."""
    require_current_schema(conn)
    row = conn.execute("select status from account_status_v where account_id = %s", (account_id,)).fetchone()
    if row is None:
        raise OpsError(f"등록되지 않은 계좌예요: {account_id}. account list로 확인해 주세요.")
    store = PostgresLedgerStore(conn, account_id)
    instruments = load_instruments(conn)
    from .fee_rates import for_account
    ledger = store.load(calendar, for_account(conn, fees, account_id), instruments)   # R-111
    problems = store.verify(ledger)
    if problems:
        raise OpsError(f"DB 원장 검증 실패: {problems}")
    return Books(conn, store, ledger, instruments, account_id, row[0], listing or Listing())


class _ReadOnlyBooks(RuntimeError):
    pass


def _refuse_event(_ledger, _nth, ev, _entries) -> None:
    raise _ReadOnlyBooks(f"조회용 원장에는 기록하지 않아요 ({type(ev).__name__})")


class BooksCache:
    """화면 서버가 쓰는 조회용 원장 보관함: 계좌의 이벤트가 그대로인 동안에는 원장을 다시 계산하지 않아요.

    `load_books`는 부를 때마다 계좌의 이벤트 전체를 다시 계산하고 저장된 행과 견줘요. 화면은 조회 한 번마다 그렇게
    해서, 이벤트가 쌓일수록 모든 화면이 그만큼 느려져요. 원장은 이벤트(와 종목, 계좌 수수료율)만으로 정해지므로
    그 셋의 표시(mark)가 지난번과 같으면 지난번에 계산하고 견준 원장을 그대로 써요. 표시가 하나라도 움직이면
    처음부터 다시 계산하고 다시 견줘요. 원장 테이블은 고치거나 지울 수 없어서(R-04) 건수·마지막 순번·마지막 기록
    시각이 같으면 같은 이벤트예요(샘플 DB를 새로 만들면 기록 시각이 달라져요).

    조회 전용이에요: 이 원장에는 저장소가 붙어 있지 않고, 이벤트를 기록하려 하면 거부하고 보관한 것을 버려요.
    쓰는 명령(CLI, 처리 버튼)은 지금처럼 `load_books`로 매번 다시 읽어요."""

    def __init__(self) -> None:
        import threading
        self._kept: dict[str, tuple] = {}     # account_id -> (mark, ledger, instruments)
        self._lock = threading.Lock()
        self.hits = self.loads = 0

    @staticmethod
    def mark(conn: psycopg.Connection, account_id: str) -> tuple:
        return conn.execute(
            "select (select count(*) from ledger_events where account_id = %(a)s),"
            " (select seq || ' ' || recorded_at from ledger_events where account_id = %(a)s order by seq desc limit 1),"
            " (select count(*) from instruments),"
            " (select count(*) || ' ' || coalesce(max(id), 0) from account_fee_rates where account_id = %(a)s)",
            {"a": account_id}).fetchone()

    def load(self, conn: psycopg.Connection, calendar: BusinessCalendar, fees: FeeSchedule,
             account_id: str = DEFAULT_ACCOUNT, listing: Listing | None = None) -> Books:
        """`load_books`와 같은 원장(같은 이벤트의 재생, 같은 견주기)을 조회용으로 돌려줘요."""
        require_current_schema(conn)
        row = conn.execute("select status from account_status_v where account_id = %s", (account_id,)).fetchone()
        if row is None:
            raise OpsError(f"등록되지 않은 계좌예요: {account_id}. account list로 확인해 주세요.")
        store = PostgresLedgerStore(conn, account_id)
        with self._lock:
            mark = self.mark(conn, account_id)
            kept = self._kept.get(account_id)
            if kept is not None and kept[0] == mark and len(kept[1].events) == mark[0]:
                self.hits += 1
                _, ledger, instruments = kept
            else:
                self._kept.pop(account_id, None)
                instruments = load_instruments(conn)
                from .fee_rates import for_account
                ledger = Ledger.replay(store.load_events(), calendar, for_account(conn, fees, account_id), instruments)
                problems = store.verify(ledger)
                if problems:
                    raise OpsError(f"DB 원장 검증 실패: {problems}")
                ledger.subscribe(_refuse_event)
                # 읽는 사이에 기록이 더해졌으면(표시가 달라졌으면) 이번에는 쓰기만 하고 보관하지 않아요
                if self.mark(conn, account_id) == mark and len(ledger.events) == mark[0]:
                    self._kept[account_id] = (mark, ledger, instruments)
                self.loads += 1
        return Books(conn, store, ledger, instruments, account_id, row[0], listing or Listing())


def _snapshot(conn, day: dt.date, kind: str, payload, account_id: str = DEFAULT_ACCOUNT) -> int:
    payload = json.loads(json.dumps(payload, default=str))
    return conn.execute("insert into broker_snapshots (date, kind, payload, account_id) values (%s, %s, %s, %s)"
                        " returning snapshot_id", (day, kind, Jsonb(payload), account_id)).fetchone()[0]


# ---------- open ----------

def is_opened(books: Books) -> bool:
    """`open` has run for this account. An account that was empty at the broker has no event to show for it,
    only the stored answer of the broker."""
    return bool(books.ledger.events) or books.conn.execute(
        "select 1 from broker_snapshots where kind = 'OPENING_BALANCE' and account_id = %s limit 1",
        (books.account_id,)).fetchone() is not None


def open_books(books: Books, broker: BrokerGateway, day: dt.date) -> None:
    """R-05: start the ledger from the broker's settled cash and holdings."""
    if is_opened(books):
        raise OpsError("원장이 이미 시작됐어요. 시작값은 한 번만 기록해요.")
    if books.status != "OPEN":
        raise OpsError(f"계좌 {books.account_id}가 정상 상태가 아니에요 ({books.status}).")
    bal = broker.get_balance()
    if bal.cash_d0 != bal.cash_projected:
        raise OpsError(f"미결제 거래가 있어요 (D+0 {bal.cash_d0:,} / D+2 {bal.cash_projected:,}). "
                       "결제가 끝난 뒤(다음 영업일 이후) 다시 실행해 주세요.")
    # One transaction (v1.93): the opening is recorded once, so half of it (the cash without the holdings, when
    # the process stops in between) could never be completed by running `open` again.
    with books.conn.transaction():
        register_from_master(books, bal.positions)
        _snapshot(books.conn, day, "OPENING_BALANCE", list(bal.raw), books.account_id)
        if bal.cash_d0:   # an account that is still empty starts with no event: its first deposit opens the books
            books.ledger.deposit(day, bal.cash_d0)
        for sym in sorted(bal.positions):
            p = bal.positions[sym]
            books.ledger.open_position(day, sym, p.qty, p.purchase_amount)
        audit.record(books.conn, "OPEN", account_id=books.account_id, target=day.isoformat(),
                     detail={"cash": bal.cash_d0, "positions": len(bal.positions)})


# ---------- orders ----------

def _stored_orders(conn, day: dt.date, account_id: str = DEFAULT_ACCOUNT):
    return conn.execute(
        "select o.client_id, o.symbol, o.side, o.qty, o.limit_price, a.outcome, a.order_no, a.org_no"
        " from oms_orders o left join oms_order_acks a using (client_id)"
        " where o.trade_date = %s and o.account_id = %s order by o.client_id", (day, account_id)).fetchall()


def last_order_seq(conn, day: dt.date) -> int:
    """그날 이미 쓴 가장 큰 주문 순번 (모든 계좌). 주문 ID 키는 `S20261120-0001`, 예전 다른 계좌 키 `A0002-S…`도 읽어요.
    쓰기는 `run` 하나만 하므로(쓰기 잠금) 보낼 때 읽은 최댓값 + 1이 겹치지 않아요."""
    return conn.execute("select coalesce(max(substring(client_id from '-([0-9]+)$')::int), 0) from oms_orders"
                        " where trade_date = %s", (day,)).fetchone()[0]


CANCEL_KIND = "CANCEL_REQUEST"   # R-45: a cancel the broker took, so a restarted process knows it


def session_for(books: Books, broker: BrokerGateway, day: dt.date) -> TradingSession:
    """A session that knows every order MiniSTP placed today and persists new ones."""
    session = TradingSession(books.ledger, broker, account_open=books.status == "OPEN", id_prefix="S",
                             seq_source=lambda d: last_order_seq(books.conn, d))

    def before_day(d: dt.date) -> None:   # R-126: 분할·병합, 무상증자는 그날 첫 주문·체결 전에 보유 수량에 반영
        from .rights import apply_share_changes   # rights builds on this module
        apply_share_changes(books, d)
    session.before_day = before_day
    rows = _stored_orders(books.conn, day, books.account_id)
    cancel_requested = {r[0] for r in books.conn.execute(
        "select payload ->> 'client_id' from broker_snapshots where kind = %s and date = %s and account_id = %s",
        (CANCEL_KIND, day, books.account_id))}
    from .session import day_executions
    booked = day_executions(books.ledger, day) if rows else []   # read once, not once per order
    for cid, sym, side, qty, limit, outcome, order_no, org_no in rows:
        if outcome == "ACCEPTED":
            session.restore(day, cid, sym, Side(side), qty, limit, OrderAck(order_no, org_no),
                            cancel_requested=cid in cancel_requested, booked=booked)
        elif outcome is None:
            # R-103: intent stored but no answer recorded (the answer was lost, or the process died around
            # the broker call). Tracked again so its cash stays reserved and a sync can find it.
            session.restore_unacked(day, cid, sym, Side(side), qty, limit)
    # fill notices an earlier process of today already took (R-76): a resent one is not booked again
    for (n,) in books.conn.execute("select payload -> 'notice' from broker_snapshots"
                                   " where kind = 'FILL_NOTICE' and date = %s and account_id = %s",
                                   (day, books.account_id)):
        if n and n.get("is_fill"):
            session._seen_notices.add((n["order_no"], n["time"], n["qty"], n["price"]))
    # 다음 번호는 보낼 때마다 DB에서 그날 모든 계좌의 최댓값 + 1 (seq_source). 주문 검증에 걸려 DB에 남지 않은
    # 시도의 번호는 다음 주문이 다시 써요. 행 수를 세면 이미 쓴 번호를 또 줄 수 있어서 최댓값을 봐요.

    def on_submit(cid, d, symbol, side, qty, limit_price):
        books.conn.execute(
            "insert into oms_orders (client_id, trade_date, symbol, side, qty, limit_price, account_id)"
            " values (%s, %s, %s, %s, %s, %s, %s)", (cid, d, symbol, side.value, qty, limit_price, books.account_id))

    def on_ack(cid, ack, detail):
        o = session.oms.orders[cid]
        asked = _order_detail(o.symbol, o.side, o.qty, o.limit_price)
        with books.conn.transaction():   # the answer and its audit row together
            if ack is None:
                books.conn.execute("insert into oms_order_acks (client_id, outcome, detail)"
                                   " values (%s, 'REJECTED', %s)", (cid, detail))
                audit.record(books.conn, "ORDER_CONFIRM" if session.confirming else "ORDER", "FAILED",
                             account_id=books.account_id, target=cid, detail=asked, message=detail)
            else:
                books.conn.execute("insert into oms_order_acks (client_id, outcome, order_no, org_no, detail)"
                                   " values (%s, 'ACCEPTED', %s, %s, %s)",
                                   (cid, ack.order_no, ack.org_no, detail or None))
                audit.record(books.conn, "ORDER_CONFIRM" if session.confirming else "ORDER",
                             account_id=books.account_id, target=cid,
                             detail=asked | {"order_no": ack.order_no}, message=detail or None)

    def on_unknown(cid, detail):
        # R-103: no ack row on purpose. The order stays "sent, answer unknown" until it is found.
        o = session.oms.orders[cid]
        audit.record(books.conn, "ORDER", "FAILED", account_id=books.account_id, target=cid,
                     detail=_order_detail(o.symbol, o.side, o.qty, o.limit_price) | {"unknown": True},
                     message=f"접수 결과 미확인: {detail}")

    def on_refused(d, symbol, side, qty, limit_price, detail):
        # R-85: an order the pre-check refused is in no order table. This row is all that is left of it.
        kind, _, code = detail.partition(": ")
        reason = code if kind == "risk" else "KILL_SWITCH" if kind == "kill switch engaged" else None
        audit.record(books.conn, "ORDER", "REFUSED" if reason else "FAILED",   # a rule said no / the price call broke
                     account_id=books.account_id, message=failure_text(detail),
                     detail=_order_detail(symbol, side, qty, limit_price) | {"date": d, "reason": reason})

    def on_cancel(cid, ack):
        o = session.oms.orders[cid]
        with books.conn.transaction():   # the request and its audit row together (R-45)
            _snapshot(books.conn, day, CANCEL_KIND, {"client_id": cid, "order_no": ack.order_no,
                                                     "requested_at": dt.datetime.now().isoformat(timespec="seconds")},
                      books.account_id)
            audit.record(books.conn, "ORDER_CANCEL", account_id=books.account_id, target=cid,
                         detail=_order_detail(o.symbol, o.side, o.qty, o.limit_price) | {"order_no": ack.order_no})

    session.on_submit, session.on_ack, session.on_refused, session.on_cancel = on_submit, on_ack, on_refused, on_cancel
    session.on_unknown = on_unknown
    return session


def _order_detail(symbol: str, side, qty: int, limit_price: int | None) -> dict:
    return {"symbol": symbol, "side": getattr(side, "value", side), "qty": qty, "limit_price": limit_price or None}


def cancel_order(books: Books, broker: BrokerGateway, day: dt.date, ref: str,
                 wait=None) -> tuple[TradingSession, str]:
    """R-45: cancel the unfilled rest of one of today's MiniSTP orders (`ref` as `TradingSession.find`).
    If `wait` is given (callable returning False to stop), poll until the broker confirms."""
    session = session_for(books, broker, day)
    session.sync(day)                     # fills that came in first are booked first (R-42)
    try:
        cid = session.find(ref)
    except KeyError:
        raise OpsError(f"오늘 MiniSTP가 낸 주문 가운데 {ref}을(를) 찾지 못했어요.") from None
    try:
        session.cancel(cid)
    except InvalidTransition as exc:
        raise OpsError(str(exc).split(": ", 1)[-1]) from None
    if wait is not None:
        while True:
            session.sync(day)
            if session.oms.orders[cid].status is not OrderStatus.CANCEL_PENDING or not wait():
                break
    return session, cid


def confirm_order(books: Books, broker: BrokerGateway, day: dt.date, ref: str,
                  order_no: str | None) -> tuple[TradingSession, str, str]:
    """R-103: settle an order of today that was sent with no answer. `order_no`: the broker's number for it
    (from the HTS or the broker's order list); None: the broker has no such order, so it is closed as
    refused and its request line counts as failed. A sync runs first, so one found there needs nothing.
    Returns (session, client id, how): "found" (the sync found it), "confirmed" or "not_placed"."""
    session = session_for(books, broker, day)
    waiting = set(session.unacked)
    session.sync(day)
    try:
        cid = session.find(ref)
    except KeyError:
        raise OpsError(f"오늘 MiniSTP가 낸 주문 가운데 {ref}을(를) 찾지 못했어요.") from None
    if cid not in session.unacked:
        if cid in waiting:                # the sync just found it in the broker's list
            return session, cid, "found"
        o = session.oms.orders[cid]
        raise OpsError(f"주문 {cid}는 결과를 기다리는 주문이 아니에요 (지금 {o.status.value}).")
    try:
        session.confirm_unacked(day, cid, order_no)
    except InvalidTransition as exc:
        raise OpsError(str(exc).split(": ", 1)[-1]) from None
    session.sync(day)                     # a found order may already have fills
    return session, cid, "not_placed" if order_no is None else "confirmed"


def stored_open_orders(books: Books, day: dt.date) -> list[OpenOrder]:
    """Today's live orders as the DB and ledger know them (주문 의도 + 접수 - 반영된 체결).

    Cancels made outside MiniSTP show up only after a broker sync, so this errs on
    the safe side: it may still reserve cash for an order the broker already dropped.
    """
    return session_for(books, None, day).open_orders()


def order_capacity(books: Books, day: dt.date, symbol: str, ref_price: int,
                   ref_prices: dict[str, int] | None = None) -> Capacity:
    """주문가능 for one symbol from the DB, for screens (조회 전용, no broker call)."""
    return capacity(books.ledger, stored_open_orders(books, day), symbol, ref_price,
                    ref_prices=ref_prices)


def place_order(books: Books, broker: BrokerGateway, day: dt.date, symbol: str, side: Side,
                qty: int, limit_price: int | None = None, wait=None) -> tuple[TradingSession, str | None]:
    """Submit one order; if `wait` is given (callable returning False to stop), poll for fills.

    결재를 거치지 않는 낮은 단계 경로라 샘플 DB(모의 증권사)만 써요. 실제 주문(`order`, `run` 창,
    결재 요청)은 `approval`을 거쳐 승인된 요청만 나가요 (R-100~101)."""
    refuse_halted(books, symbol)          # before registering: a refused symbol leaves no row behind
    register_from_master(books, [symbol])
    session = session_for(books, broker, day)
    cid = session.submit(day, symbol, side, qty, limit_price)
    if cid is not None and wait is not None:
        while True:
            session.sync(day)
            if session.oms.orders[cid].status is OrderStatus.FILLED or not wait():
                break
    return session, cid


# ---------- daily close ----------

@dataclass
class DailyReport:
    day: dt.date
    settled: list[str]
    booked: list[str]
    nav: object | None
    results: list[ReconResult]
    anomalies: list[Anomaly]
    run_id: int
    notes: list[str] = field(default_factory=list)
    closed: bool = False        # R-77: this run closed the day
    needs_closes: tuple[str, ...] = ()   # R-55 (v1.78): 지난 날짜라 종가를 받지 못해 기준가를 내지 않은 종목들

    @property
    def clean(self) -> bool:
        """R-74: no UNKNOWN cause and no unresolved break."""
        return all(r.status is Status.MATCH for r in self.results)


# Why a day is not closed yet (ledger.CLOSE_BLOCKERS), for a person.
CLOSE_BLOCKER_TEXT = {
    "ALREADY_CLOSED": "이미 마감한 날이에요",
    "LATER_ENTRIES": "다음 날 장부가 이미 시작돼서 이 날만 따로 마감할 수 없어요. 다음 마감이 이 날까지 함께 닫아요",
    "NAV_NOT_LAST": "그날 기준가를 산출한 바로 뒤에만 마감해요. daily를 먼저 실행해 주세요",
    "UNSETTLED": "결제일이 지났는데 결제하지 않은 거래가 있어요. daily를 먼저 실행해 주세요",
    "UNALLOCATED": "장부를 정하지 않은 미배분 체결이 있어요. 체결 배분(STP-1220)이나 `book assign`으로 장부를 지정해 주세요",
    "FIX_PENDING": "승인하거나 반려하지 않은 배분 정정이 있어요. 체결 배분(STP-1220)에서 결정해 주세요",
    "MOVE_PENDING": "승인하거나 반려하지 않은 장부 간 자금 대체가 있어요. 예수금·결제 현황(STP-3400)의 장부 간 대체 탭에서 결정해 주세요",
    "BOOK_TIE": "계좌 보유와 장부 보유 합이 맞지 않아요. 장부 대사(STP-2120)에서 차이 난 종목을 확인해 주세요",
    "BOOK_JOURNAL": "앞서 마감하며 확정 저장한 장부 전표가 지금 다시 계산한 값과 달라요. verify로 어느 전표인지 확인해 주세요",
}


def _allocation_blocker(books: Books, day: dt.date) -> str | None:
    """R-120 (12/2 사용자 결정): 배분 계좌는 미배분 체결을 그날 마감 전에 확정하고, 계좌 보유 = 장부 보유 합이어야 마감해요."""
    from .allocation import close_blocker
    return close_blocker(books.conn, books.ledger, books.account_id, day)


def _nav_outdated(ledger: Ledger, day: dt.date) -> bool:
    """R-75: the day has a NAV, and something was booked after it on that day or on an earlier open day.

    v1.98: 앞 날짜(아직 마감하지 않은 날)의 체결을 뒤늦게 기록해도 그날 보유와 예수금이 바뀌어요. 전에는 그날 날짜의
    기록만 봐서, `daily --date 앞날`로 빠진 체결을 넣은 뒤에는 기준가를 다시 뽑지 않았고(틀린 값이 이력에 남고)
    마감도 '기준가 바로 뒤에만'에 걸려 다음 영업일까지 못 했어요. 뒤 날짜의 기록이 섞여 있으면 여기가 아니라
    `daily_close`의 '뒤 날짜 장부가 이미 시작됨' 쪽이 맡아요."""
    events = ledger.events
    last = max(i for i, e in enumerate(events) if isinstance(e, NavEvent) and e.date == day)
    after = events[last + 1:]
    return bool(after) and all(book_date(e) <= day for e in after)


def close_books(books: Books, day: dt.date) -> NavRow:
    """R-77: close the day by hand, once every break of its last daily recon has been judged.

    `daily` closes a day itself when its recon is clean. This is for the day that had a break:
    the owner judges it (`resolve`), then closes. The rule is the one the gate and the 대사 달력
    read (`recon_days`), so a day that counts as clean is a day that can be closed."""
    days = recon_days(books.conn, date_from=day, date_to=day, account_id=books.account_id)
    if day not in days:
        raise OpsError(f"{day} 일 마감 대사 기록이 없어요. daily를 먼저 실행해 주세요.")
    if not days[day].clean:
        raise OpsError(f"{day} 대사에 판단하지 않은 불일치가 {days[day].open_breaks}건 있어요. "
                       "resolve로 원인을 판단한 뒤 마감해 주세요.")
    reason = books.ledger.close_blocker(day) or _allocation_blocker(books, day)
    if reason:
        raise OpsError(f"{day} 장부를 마감할 수 없어요: {CLOSE_BLOCKER_TEXT[reason]}.")
    with books.conn.transaction():   # the close and its audit row together
        nav = books.ledger.close_day(day)
        problems = books.store.verify(books.ledger)
        if problems:
            raise OpsError(f"DB 원장 검증 실패: {problems}")
        audit.record(books.conn, "CLOSE", account_id=books.account_id, target=day.isoformat(),
                     detail={"net_assets": nav.net_assets, "nav_per_1000": nav.nav_per_1000})
    return nav


def daily_refusal(calendar, day: dt.date, now: dt.datetime) -> str | None:
    """일 마감을 돌리지 않을 때(명령 창의 `daily`와 화면의 '일 마감 실행'이 함께 써요), 그 까닭. 돌려도 되면 None.

    영업일이 아니면, 오지 않은 날이면(v1.98), 오늘인데 장 마감 10분 뒤(평소 15:40, 거래시간이 바뀐 날은 그날 시각, R-160)
    전이면(--date로 오늘을 적어도 같아요) 거부해요.
    지난 영업일은 시각과 상관없이 다시 돌릴 수 있어요(빠뜨린 날 채우기, 대사만 다시)."""
    today = now.date()
    if not calendar.is_business_day(day):
        return f"{day}는 영업일이 아니에요."
    if day > today:
        return (f"{day}은 아직 오지 않은 날짜예요. 일 마감은 오늘이나 지난 영업일만 해요. "
                "아무것도 기록하지 않았어요. 날짜를 확인해 주세요 (--date).")
    hours = calendar.hours(day)
    if day == today and now.time() < hours.daily_from:
        why = f" (오늘은 거래시간이 {hours.text()}예요{': ' + hours.note if hours.note else ''})" if hours.special else ""
        return f"장 마감 후({hours.daily_from:%H:%M} 이후)에 실행해 주세요.{why}"
    return None


def parse_closes(parts) -> dict[str, int]:
    """`종목=종가` 여러 개 (명령의 --close, 화면의 종가 칸): 쉼표·빈칸으로 나눠 써도 돼요. 지난 날짜를 평가할 때만 써요."""
    given = {}
    for part in parts:
        sym, _, price = part.partition("=")
        if not sym.strip() or not price.strip().replace(",", "").isdigit():
            raise OpsError(f"종가는 종목=종가 형식이에요 (예: 069500=80540): {part}")
        given[sym.strip()] = int(price.strip().replace(",", ""))
    return given


def price_is_past_close(calendar, day: dt.date, now: dt.datetime) -> bool:
    """`day` 뒤로 장이 다시 열렸는지 (R-55, v1.78). 열렸으면 증권사 현재가는 `day`의 종가가 아니라 그 뒤 장의 가격이라
    `day`를 그 값으로 평가하면 안 돼요. 다음 영업일 09:00 전까지는 현재가가 곧 `day`의 종가예요."""
    d = day + dt.timedelta(days=1)
    while d <= now.date():
        if calendar.is_business_day(d):
            return now >= dt.datetime.combine(d, calendar.hours(d).open)
        d += dt.timedelta(days=1)
    return False


def _past_closes(broker, ledger: Ledger, day: dt.date, given: dict, notes: list) -> dict[str, int]:
    """v1.110: 그 뒤로 장이 다시 열린 지난 날의 종가를 증권사 일자별 시세(`get_close`)에서 받아요. 사람이 넣은 종목은
    묻지 않고, 받지 못한 종목은 빠진 채 두어 전처럼 종가를 넣으라고 안내해요."""
    ask = getattr(broker, "get_close", None)
    fetched: dict[str, int] = {}
    if ask is None:
        return fetched
    failed = []
    for sym in sorted(ledger.positions()):
        if sym in given:
            continue
        try:
            price = ask(sym, day)
        except Exception as e:              # noqa: BLE001 - 받지 못하면 사람이 넣는 길로 돌아가요
            failed.append(f"{sym} ({e})")
            continue
        if valid_price(price):
            fetched[sym] = price
        else:
            failed.append(f"{sym} (그날 시세 없음)")
    if failed:
        notes.append(f"증권사 일자별 시세에서 {day} 종가를 받지 못한 종목: " + ", ".join(failed))
    return fetched


def _bond_prices_for(books: "Books", broker, day: dt.date, held, ask_broker: bool) -> tuple[dict, list[str]]:
    """보유 채권의 그날 평가가격 (R-151): (종목 -> 가격, 가격이 없는 종목의 설명). 증권사 연결이 채권 시세를 주면 그 값을
    먼저 평가가격 원장에 받아 두고(`ask_broker`), 평가에는 원장의 그날 채택 가격만 써요."""
    from . import bond_orders, valuation_prices
    if ask_broker:
        for symbol, price in bond_orders.prices(books, broker).items():
            valuation_prices.record(books.conn, symbol, day, price, source="BROKER", price_type="CLOSE",
                                    by="daily", log=False)
    picked = valuation_prices.chosen(books.conn, held, day)
    holding = {p.symbol: p for p in valuation_prices.waiting(books.conn, held, day)}
    lack = [f"{s} 승인 대기(가격 {holding[s].price_id}번 {holding[s].price.normalize():f})" if s in holding else f"{s} 가격 없음"
            for s in held if s not in picked]
    return {s: p.price.normalize() for s, p in picked.items()}, lack


def daily_close(books: Books, broker: BrokerGateway, day: dt.date, *, now: dt.datetime | None = None,
                closes: dict[str, int] | None = None) -> DailyReport:
    """`now`: 실행 시각. 주면 지난 날짜(`daily --date`)를 그 뒤 장의 현재가로 평가하지 않아요(R-55, v1.78): `day` 뒤로
    장이 다시 열렸으면 사람이 준 종가(`closes`: 종목 -> 그날 종가)로만 평가하고, 없으면 기준가를 내지 않고 알려요."""
    ledger = books.ledger
    if not is_opened(books):
        raise OpsError("원장 시작값이 없어요. 먼저 open 명령을 실행해 주세요.")
    if now is not None and day > now.date():
        # v1.98: 오지 않은 날을 지금 현재가로 평가하고 마감하면 되돌릴 수 없어요(그 사이 체결은 모두 마감 후 체결이 돼요)
        raise OpsError(f"{day}은 아직 오지 않은 날짜예요. 일 마감은 오늘이나 지난 영업일만 해요. "
                       "아무것도 기록하지 않았어요. 날짜를 확인해 주세요 (--date).")
    notes = []
    given = dict(closes or {})
    stale = now is not None and price_is_past_close(ledger.calendar, day, now)
    if given and not stale:
        raise OpsError("종가를 직접 넣는 건 그 뒤로 장이 다시 열린 지난 날짜에만 돼요. 그 전에는 증권사 현재가가 그날 종가예요.")
    if any(not isinstance(v, int) or v <= 0 for v in given.values()):
        raise OpsError("종가는 0보다 큰 정수(원)예요.")

    # 1. settlements due, each on its own settlement date (R-12)
    settled = []
    while (sd := ledger.next_settlement_date(day)) is not None:
        settled += ledger.settle_due(sd)

    # 2. fills of orders MiniSTP placed today
    session = session_for(books, broker, day)
    booked = session.sync(day)
    for e in ledger.events[-len(booked):] if booked else ():
        if isinstance(e, LateExecutionEvent):   # R-78: the day was closed, so the fill is a correction
            notes.append(f"마감 후 체결 {e.exec_id}: {e.trade_date}은 마감한 날이라 {e.booked_on} 장부에 정정으로 기록했어요.")

    # 2a. 장내채권 (R-141~142): 그날 체결을 반영하고, 지급일이 된 이표·만기 원금을 받고, 그날까지의 이자를 잡아요
    from . import bond_orders   # bond_orders builds on this module's Books
    from .broker.base import trades_bonds
    bond_broker = trades_bonds(broker)
    if not ledger.is_closed(day) and not (ledger.last_entry_date() is not None and ledger.last_entry_date() > day):
        if bond_broker:
            booked = booked + bond_orders.sync(books, broker, day)
        notes += bond_orders.daily(books, day)
        from . import term_products   # 2a'. 단기금융 (R-164): 만기 상환과 그날까지의 이자
        notes += term_products.daily(books, day)
    bond_held = [s for s, p in sorted(ledger.bond_positions().items()) if p.face]

    # 2b. dividends from the register: recognised, paid, taken back (R-57~59). A closed day takes none, and
    #     neither does a day the books have already moved past (v1.93): the next daily of the open day books them.
    last = ledger.last_entry_date()
    behind = last is not None and last > day
    if not ledger.is_closed(day) and not behind:
        from .rights import apply_due   # rights builds on this module
        dividends = apply_due(books, day)
        notes += dividends
    else:
        dividends = []

    # 3. valuation and NAV at the close (R-55, R-60). Until the day is closed it can be struck again (R-75).
    nav, needs = None, ()
    has_nav = any(isinstance(e, NavEvent) and e.date == day for e in ledger.events)
    # v1.110: 지난 날을 평가할 차례면 사람이 넣지 않은 종목의 그날 종가를 증권사 일자별 시세에서 받아요
    fetched = (_past_closes(broker, ledger, day, given, notes)
               if stale and not ledger.is_closed(day) and not (has_nav and not _nav_outdated(ledger, day))
               and not behind else {})
    if ledger.is_closed(day):
        notes.append(f"{day}은 이미 마감한 날이라 대사만 다시 실행했어요.")
    elif has_nav and not _nav_outdated(ledger, day):
        notes.append("오늘 NAV는 이미 기록돼 있어 대사만 다시 실행했어요.")
    elif behind:
        # 뒤 날짜 장부가 이미 있어요: 지금 보유는 그날 보유가 아니라서 그날 기준가를 내면 뒤의 체결까지 들어가요 (v1.93)
        notes.append(f"{last} 장부가 이미 시작돼 {day} 기준가는 산출하지 않았어요(지금 보유는 {day}의 보유가 아니에요). "
                     f"대사만 실행했고, {day}은 다음 마감이 함께 닫아요.")
    elif stale and (missing := [s for s in sorted(ledger.positions())
                                if s not in given and s not in fetched]):
        # 지난 날짜인데 그 뒤로 장이 열렸어요: 지금 현재가로 평가하면 그날 기준가가 조용히 틀려요
        notes.append(f"{day} 종가를 지금은 증권사에서 받을 수 없어요({day} 뒤로 장이 다시 열려, 현재가는 그날 종가가 아니에요). "
                     "기준가를 산출하지 않았고 장부도 마감하지 않아요. 그날 종가를 넣어 다시 실행해 주세요: "
                     f"daily --date {day} " + " ".join(f"--close {s}=종가" for s in missing))
        needs = tuple(missing)
    elif bond_held and (bond_lack := _bond_prices_for(books, broker, day, bond_held, bond_broker and not stale)[1]):
        # R-151: 채권은 평가가격 원장의 그날 채택 가격으로만 평가해요. 없거나 승인 대기면 평가하지 않아요
        notes.append("채권 평가가격이 없어 기준가를 산출하지 않았고 장부도 마감하지 않아요: " + "; ".join(bond_lack)
                     + ". 가격을 넣거나(price add 종목 가격 --date), 승인 대기 가격을 판정하거나(price accept 번호 사유), "
                       "전일 가격을 이월한 뒤(price carry 종목 --date 사유) 다시 실행해 주세요.")
        needs = tuple(s for s in bond_held if any(x.startswith(s) for x in bond_lack))
    else:
        if has_nav:
            notes.append("기준가를 산출한 뒤에 반영된 거래가 있어, 마감 전이라 기준가를 다시 산출했어요.")
        held = sorted(ledger.positions())
        prices = {sym: (given.get(sym) or fetched[sym]) if stale else broker.get_price(sym) for sym in held}
        bad = {sym: p for sym, p in prices.items() if not valid_price(p)}
        if bad:
            # v1.95: 증권사가 가격을 주지 못하면 0이 와요. 그 값으로 평가하면 보유가 0원이 되고, 대사는 가격을 보지 않아
            # 그날이 그 기준가로 마감돼요. 평가 전에 멈춰요: 앞의 결제·체결 반영은 그대로 남고 다시 실행하면 이어져요.
            raise OpsError("증권사가 준 종가가 올바르지 않아 평가하지 않았어요: "
                           + ", ".join(f"{s} {p!r}" for s, p in sorted(bad.items()))
                           + ". 기준가·대사·마감은 하지 않았고, 결제와 체결 반영은 그대로예요. 잠시 뒤 daily를 다시 실행해 주세요.")
        if stale and (typed := [s for s in held if s in given]):
            notes.append("직접 넣은 종가로 평가했어요: " + ", ".join(f"{s} {prices[s]:,}" for s in typed))
        if stale and (got := [s for s in held if s not in given]):
            notes.append(f"{day} 종가를 증권사 일자별 시세에서 받아 평가했어요: "
                         + ", ".join(f"{s} {prices[s]:,}" for s in got))
        bond_prices = _bond_prices_for(books, broker, day, bond_held, False)[0] if bond_held else {}
        if bond_prices:
            notes.append("채권 평가가격: " + ", ".join(f"{s} {p:f}" for s, p in sorted(bond_prices.items())))
        # v1.95: 평가와 기준가는 한 트랜잭션이에요. 둘 사이에서 끊기면 다시 실행할 때 평가를 한 번 더 해서 환입·평가 전표
        # 한 쌍이 덤으로 남았어요(잔액은 같지만 전표가 끊긴 날과 끊기지 않은 날이 달라져요).
        with books.conn.transaction():
            ledger.revalue(day, prices, bond_prices)
            nav = ledger.nav(day, prices, bond_prices)

    # 4. reconciliation, broker answers stored first (R-70)
    results = session.reconcile(day, bond_orders.recon_items(books, broker, day) if bond_broker else ())
    orders = broker.daily_orders(day)
    with books.conn.transaction():   # the run and its rows together: a run with no rows would not count as a recon
        run_id = _snapshot(books.conn, day, "DAILY_RECON", {
            "balance": list(session.last_balance.raw),
            "orders": [o.__dict__ for o in orders],
            "anomalies": [a.__dict__ | {"day": a.day.isoformat()} for a in session.anomalies],
        }, books.account_id)
        _insert_results(books.conn, run_id, results, books.account_id)

    notes += order_fee_hints(ledger, day, results)
    # 5. close the day when the recon is clean (R-77). A day with a break waits for the owner's judgement.
    closed = False
    if not ledger.is_closed(day):
        reason = ledger.close_blocker(day) or _allocation_blocker(books, day)
        if any(r.status is not Status.MATCH for r in results):
            notes.append("불일치가 있어 장부를 마감하지 않았어요. resolve로 원인을 판단한 뒤 close로 마감해 주세요.")
        elif reason:
            notes.append(f"장부를 마감하지 않았어요: {CLOSE_BLOCKER_TEXT[reason]}.")
        else:
            ledger.close_day(day)
            closed = True
    problems = books.store.verify(ledger)
    if problems:
        raise OpsError(f"DB 원장 검증 실패: {problems}")
    # 6. disclosure events: the corporation's ownership crossing a disclosure line on the trade date (R-123).
    #    Never blocks; a late fill of an earlier day is looked at on its own trade date too.
    from . import disclosures   # disclosures builds on this module
    company = disclosures.company_of(books.conn, books.account_id)
    disclosed = []
    for d in sorted({day} | {e.trade_date for e in ledger.events[-len(booked):] if booked
                              and isinstance(e, LateExecutionEvent)}):
        found = disclosures.scan(books.conn, ledger.calendar, d, company, by="daily")
        disclosed += found.found
        notes += disclosures.summary(found.found) + found.notes
    breaks = sum(r.status is not Status.MATCH for r in results)
    audit.record(books.conn, "DAILY", account_id=books.account_id, target=day.isoformat(),
                 detail={"run_id": run_id, "settled": len(settled), "booked": len(booked), "breaks": breaks,
                         "dividends": len(dividends) or None,
                         "disclosures": [e.no for e in disclosed] or None,
                         "closed": closed, "nav_per_1000": nav.nav_per_1000 if nav else None,
                         "manual_closes": ({s: p for s, p in given.items() if s in prices} or None) if stale and nav else None,
                         "broker_closes": ({s: p for s, p in fetched.items() if s in prices} or None)
                         if stale and nav else None})
    return DailyReport(day, settled, booked, nav, results, session.anomalies, run_id, notes, closed, needs)


# ---------- 빠뜨린 영업일 따라잡기 (R-161, 12/12 코어 재점검 F1) ----------

def opened_on(books: Books) -> dt.date | None:
    """원장을 시작한 날(`open`): 증권사 시작 잔고를 받아 둔 날, 없으면 첫 이벤트의 날."""
    row = books.conn.execute("select min(date) from broker_snapshots where kind = 'OPENING_BALANCE' and account_id = %s",
                             (books.account_id,)).fetchone()
    if row and row[0]:
        return row[0]
    first = next(iter(books.ledger.events), None)
    return book_date(first) if first is not None else None


def missed_days(books: Books, before: dt.date) -> list[dt.date]:
    """`before` 앞의 영업일 가운데 일 마감(daily)을 한 번도 돌리지 않았고 아직 채울 수 있는 날, 날짜 순.

    채울 수 있는 날은 마지막 마감일 뒤(마감한 적이 없으면 원장을 시작한 날부터)예요. 마감한 날까지는 장부가 닫혀 더 기록하지
    않으니, 그 앞에서 빠진 날은 셀 수 없어요(무오류 연속에서만 빠져요). 대사를 한 번이라도 돌린 날은 빠진 날이 아니에요
    (불일치는 resolve·close로 닫아요)."""
    start = books.ledger.closed_through
    if start is None:
        opened = opened_on(books)
        if opened is None:
            return []
        start = opened - dt.timedelta(days=1)
    if start + dt.timedelta(days=1) >= before:
        return []
    done = recon_days(books.conn, date_from=start + dt.timedelta(days=1), date_to=before - dt.timedelta(days=1),
                      account_id=books.account_id)
    out, d = [], start + dt.timedelta(days=1)
    while d < before:
        if books.ledger.calendar.is_business_day(d) and d not in done:
            out.append(d)
        d += dt.timedelta(days=1)
    return out


def days_text(days) -> str:
    shown = ", ".join(d.strftime("%m-%d") for d in days[:10])
    return shown + (f" 외 {len(days) - 10}일" if len(days) > 10 else "")


def missed_refusal(books: Books, day: dt.date, *, command: str = "daily") -> str | None:
    """`day`를 일 마감하기 전에: 그 앞에 일 마감을 하지 않은 영업일이 있으면 그 까닭. `day`를 마감하면 장부가 `day`까지
    닫혀 그 날들은 다시 채울 수 없어서, 먼저 채울지(--catch-up) 건너뛸지(--skip-missed) 사람이 정하게 해요."""
    days = missed_days(books, day)
    if not days:
        return None
    return (f"{day} 앞에 일 마감을 하지 않은 영업일이 {len(days)}일 있어요: {days_text(days)}. "
            f"이대로 {day}을 마감하면 장부가 {day}까지 닫혀 그 날들은 다시 채울 수 없어요. "
            "먼저 채우려면 `daily --catch-up`으로 미리 본 뒤 `daily --catch-up --apply`, "
            f"채우지 않고 넘어가려면 `{command} --skip-missed`로 다시 실행해 주세요. 아무것도 기록하지 않았어요.")


@dataclass
class CatchUp:
    reports: list               # 돌린 날의 DailyReport, 날짜 순
    left: list                  # 돌리지 못하고 남은 날
    stopped: str = ""           # 멈춘 까닭 (끝까지 돌았으면 빈칸)


def catch_up(books: Books, broker: BrokerGateway, now: dt.datetime, *, on_day=None) -> CatchUp:
    """R-161: 빠진 지난 영업일을 날짜 순서대로 `daily --date D`와 똑같이 돌려요(종가는 증권사 일자별 시세에서). 한 날이라도
    불일치가 나거나 종가를 받지 못하면 거기서 멈춰요: 뒤 날짜를 먼저 돌리면 그날을 채울 수 없게 되니까요. `on_day(report)`는
    한 날을 마칠 때마다 불러요(명령 창이 그날 결과를 바로 찍어요)."""
    days = missed_days(books, now.date())
    done = []
    for i, d in enumerate(days):
        refusal = daily_refusal(books.ledger.calendar, d, now)
        if refusal:
            return CatchUp(done, days[i:], refusal)
        report = daily_close(books, broker, d, now=now)
        done.append(report)
        if on_day:
            on_day(report)
        if report.needs_closes:
            return CatchUp(done, days[i + 1:], f"{d} 종가를 받지 못한 종목이 있어 멈췄어요: {', '.join(report.needs_closes)}. "
                           f"`daily --date {d} " + " ".join(f"--close {s}=종가" for s in report.needs_closes)
                           + "`로 그날을 마친 뒤 `daily --catch-up --apply`를 다시 실행해 주세요.")
        if not report.clean:
            return CatchUp(done, days[i + 1:], f"{d} 대사에 불일치가 있어 멈췄어요. 지난 날의 잔고는 지금 증권사 잔고와 비교해서, "
                           "그날 뒤에 체결·결제가 있었으면 어긋날 수 있어요. `resolve`로 원인을 판단하고 `close --date "
                           f"{d}`로 마감한 뒤 다시 실행하거나, 남은 날은 건너뛰어(`daily --skip-missed`) 오늘을 마감해 주세요.")
    return CatchUp(done, [])


def order_fee_gap(ledger, trades) -> tuple[int, int]:
    """R-20 v1.119 (12/12 코어 재점검 D): 수수료를 체결 건별로 절사한 합(원장)과, 같은 주문의 체결을 합쳐 한 번 절사했을
    때의 차이 (원장 − 주문 단위, 0 이하), 그리고 나뉘어 체결된 주문 수. 증권사가 주문 단위로 계산하는지는 실측 전이라
    원장은 건별 그대로 두고, 대사 차이가 이 값과 같은지 알려 주는 데만 써요."""
    by_order: dict[str, list] = {}
    for e in trades:
        if isinstance(e, ExecutionEvent):
            by_order.setdefault(f"{e.trade_date}:{e.exec_id.rsplit('-', 1)[0]}:{e.side.value}", []).append(e)
    gap = split = 0
    for fills in by_order.values():
        if len(fills) < 2:
            continue
        split += 1
        e0 = fills[0]
        inst = ledger.instruments[e0.symbol]
        whole = ledger.fees.costs(inst, e0.side is Side.SELL, sum(f.qty * f.price for f in fills), e0.trade_date)
        gap += sum(ledger.execution_result(f.exec_id).commission for f in fills) - whole.commission
    return gap, split


def order_fee_hints(ledger, day: dt.date, results) -> list[str]:
    """예수금 대사 차이가 '증권사가 주문 단위로 수수료를 절사했다면' 생길 차이와 꼭 같으면 한 줄로 알려요 (R-20 v1.119).
    결제 예정 예수금은 그날 체결로, D+0 예수금은 그날 결제된 체결로 봐요. 판단(resolve)은 사람이 해요."""
    out = []
    execs = [e for e in ledger.events if isinstance(e, ExecutionEvent)]
    looks = {"CASH_PROJECTED": [e for e in execs if e.trade_date == day],
             "CASH_D0": [e for e in execs if ledger.execution_result(e.exec_id).settle_date == day]}
    for r in results:
        if r.item not in looks or r.status is Status.MATCH:
            continue
        gap, split = order_fee_gap(ledger, looks[r.item])
        # 원장 수수료가 gap만큼 적게(또는 많게) 잡혔으니, 원장 예수금은 증권사보다 −gap만큼 많아요
        if gap and r.internal - r.broker == -gap:
            name = "결제 예정 예수금" if r.item == "CASH_PROJECTED" else "예수금(D+0)"
            out.append(f"{name} 차이 {r.internal - r.broker:+,}원은 나뉘어 체결된 주문 {split}건의 수수료를 증권사가 주문 단위로 "
                       f"합쳐 10원 미만을 버렸을 때의 차이와 같아요. 증권사 체결 내역의 수수료로 확인한 뒤 resolve … FEE_DIFF로 "
                       "판단해 주세요(실측 결과는 R-20 확인에 써요).")
    return out


GATE_DAYS = 10   # R-74 (v1.40): this many clean business days in a row, with a sell traded and settled in them


@dataclass(frozen=True)
class ReconDay:
    """One date's recon as its latest run left it."""
    run_id: int
    items: int          # rows the run compared
    breaks: int         # of those, not a match
    open_breaks: int    # breaks nobody has judged yet (no later row supersedes them)

    @property
    def clean(self) -> bool:
        """R-74: no break, or every break resolved by a later row."""
        return self.open_breaks == 0


# Breaks somebody has judged: a later row supersedes them (R-73). As a join and not a correlated
# NOT EXISTS, whose cost estimate (rows x rows) made PostgreSQL JIT-compile the query: 0.25 s of
# compiling for 0.05 s of work once a year of recon rows had piled up.
JUDGED_JOIN = ("left join (select distinct supersedes_id from recon_results where supersedes_id is not null) j"
               " on j.supersedes_id = r.id")


def recon_days(conn: psycopg.Connection, kind: str = "DAILY_RECON", date_from: dt.date | None = None,
               date_to: dt.date | None = None, account_id: str = DEFAULT_ACCOUNT) -> dict[dt.date, ReconDay]:
    """Each date's latest run of `kind` for one account, summed up. The gate count and the 대사 달력
    both read this, so a day the calendar draws as clean is a day the gate counts."""
    rows = conn.execute(
        "select r.date, r.run_id, count(*), count(*) filter (where r.status <> 'MATCH'),"
        " count(*) filter (where r.status <> 'MATCH' and j.supersedes_id is null)"
        " from recon_results r join broker_snapshots b on b.snapshot_id = r.run_id"
        f" {JUDGED_JOIN} where b.kind = %(kind)s and r.account_id = %(acct)s and r.supersedes_id is null"
        " and (%(f)s::date is null or r.date >= %(f)s) and (%(t)s::date is null or r.date <= %(t)s)"
        " group by r.date, r.run_id order by r.date, r.run_id",
        {"kind": kind, "acct": account_id, "f": date_from, "t": date_to}).fetchall()
    return {date: ReconDay(run_id, items, breaks, open_breaks)   # a later run of the same date replaces the earlier
            for date, run_id, items, breaks, open_breaks in rows}


def clean_streak(conn: psycopg.Connection, calendar: BusinessCalendar, up_to: dt.date,
                 account_id: str = DEFAULT_ACCOUNT) -> int:
    """R-74 gate, per account: consecutive business days, ending at `up_to`, whose latest run
    had no break (or whose breaks were all resolved by a later row)."""
    days = recon_days(conn, date_to=up_to, account_id=account_id)
    streak, d = 0, up_to
    while d in days and days[d].clean:
        streak += 1
        d = _prev(calendar, d)
    return streak


@dataclass(frozen=True)
class GateStatus:
    """R-74 gate as of one day: the clean streak, and the sell that must trade and settle inside it."""
    streak: int
    since: dt.date | None        # first day of the streak (None when the streak is 0)
    sell_traded: str | None      # a sell executed on a streak day
    sell_settled: str | None     # a sell executed and settled on streak days
    sell_uncounted: str | None = None   # a sell on `up_to` itself that the streak did not count (that day broke)

    @property
    def passed(self) -> bool:
        return self.streak >= GATE_DAYS and self.sell_settled is not None

    def sell_text(self) -> str:
        """화면 상태 표시용: 매도 체결 O · 결제 X."""
        mark = lambda v: "O" if v else "X"
        return f"체결 {mark(self.sell_traded)} · 결제 {mark(self.sell_settled)}"

    def line(self) -> str:
        """The `daily`/`status` line, e.g. 무오류 연속 영업일 7 / 10 · 매도 체결 X · 매도 결제 X."""
        mark = lambda v: "O" if v else "X"
        tail = " · 게이트 통과" if self.passed else ""
        why = (" (오늘 매도는 불일치가 남은 날이라 세지 않았어요. 불일치를 판단(resolve)하면 다시 세요)"
               if self.sell_uncounted and not self.sell_traded else "")
        return (f"무오류 연속 영업일 {self.streak} / {GATE_DAYS} · 매도 체결 {mark(self.sell_traded)}"
                f" · 매도 결제 {mark(self.sell_settled)}{tail}{why}")


def gate_status(conn: psycopg.Connection, calendar: BusinessCalendar, ledger: Ledger, up_to: dt.date,
                account_id: str = DEFAULT_ACCOUNT) -> GateStatus:
    """R-74 gate (v1.40), per account: `GATE_DAYS` clean business days in a row, and inside that streak at least
    one sell executed and its settlement (T+2, T+1 after the cutover) booked. `ledger` is that account's books."""
    streak = clean_streak(conn, calendar, up_to, account_id)
    if streak == 0:
        todays = sorted(ev.exec_id for ev in ledger.events
                        if isinstance(ev, ExecutionEvent) and ev.side is Side.SELL and ev.trade_date == up_to)
        return GateStatus(0, None, None, None, todays[0] if todays else None)
    since = up_to
    for _ in range(streak - 1):
        since = _prev(calendar, since)
    sells = {ev.exec_id for ev in ledger.events
             if isinstance(ev, ExecutionEvent) and ev.side is Side.SELL and since <= ev.trade_date <= up_to}
    settled = sorted(ev.exec_id for ev in ledger.events
                     if isinstance(ev, SettlementEvent) and ev.exec_id in sells and since <= ev.date <= up_to)
    return GateStatus(streak, since, min(sells) if sells else None, settled[0] if settled else None)


def _prev(calendar: BusinessCalendar, d: dt.date) -> dt.date:
    d -= dt.timedelta(days=1)
    while not calendar.is_business_day(d):
        d -= dt.timedelta(days=1)
    return d


def resolve_break(conn: psycopg.Connection, result_id: int, cause: Cause, note: str) -> int:
    """R-73: the owner's judgement on a break, added as a new row (never an update)."""
    row = conn.execute("select run_id, date, item, key, internal_value, broker_value, diff, account_id, status"
                       " from recon_results where id = %s", (result_id,)).fetchone()
    if row is None or row[8] != "BREAK":
        raise OpsError(f"불일치 행이 아니에요: {result_id}")
    with conn.transaction():
        new_id = conn.execute(   # the judgement belongs to the account of the row it judges
            "insert into recon_results (run_id, date, item, key, internal_value, broker_value, diff, account_id,"
            " status, cause_code, note, supersedes_id) values (%s, %s, %s, %s, %s, %s, %s, %s, 'RESOLVED',"
            " %s, %s, %s) returning id", (*row[:8], cause.value, note, result_id)).fetchone()[0]
        audit.record(conn, "RESOLVE", account_id=row[7], target=str(result_id),
                     detail={"cause": cause.value, "note": note, "date": row[1], "item": row[2], "key": row[3],
                             "row": new_id})
    return new_id


def _insert_results(conn: psycopg.Connection, run_id: int, results, account_id: str) -> None:
    with conn.cursor() as cur:
        cur.executemany(
            "insert into recon_results (run_id, date, item, key, internal_value, broker_value, diff,"
            " status, cause_code, account_id) values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            [(run_id, r.date, r.item, r.key, r.internal, r.broker, r.diff, r.status.value,
              r.cause.value if r.cause else None, account_id) for r in results])


def store_recon(conn: psycopg.Connection, day: dt.date, kind: str, payload, results,
                account_id: str = DEFAULT_ACCOUNT) -> int:
    with conn.transaction():
        run_id = _snapshot(conn, day, kind, payload, account_id)
        _insert_results(conn, run_id, results, account_id)
    return run_id


# ---------- real-time IBOR (spec D6) ----------

@dataclass
class IntradayStats:
    notices: int = 0
    fills_booked: int = 0
    polls_booked: int = 0
    recons: int = 0
    recon_breaks: int = 0
    latencies_ms: list[int] = field(default_factory=list)
    feed_drops: int = 0
    quotes: int = 0            # 현재가를 받은 횟수 (R-68)
    quote_failures: int = 0
    indices: int = 0           # 업종지수를 받은 횟수 (R-119)
    index_failures: int = 0
    broker_failures: int = 0   # 증권사 조회가 실패해 건너뛴 횟수 (v1.95). 원장은 그대로이고 다음 주기에 다시 해요


UNACKED_POLL = 10.0   # 답이 없는 주문이 있으면 이 간격으로 증권사 주문내역을 봐요 (R-103)


class IntradayRunner:
    """Main loop of `python -m ministp run`: the only ledger writer during market hours.

    Events arrive on one queue from the fill-notice thread and the console thread;
    everything that touches the ledger or the DB happens here, in order.
    """

    def __init__(self, books: Books, broker: BrokerGateway, day: dt.date, events, *,
                 now=dt.datetime.now, monotonic=None, out=print,
                 poll_every: float = 60.0, recon_every: float = 300.0, quote_every: float = 60.0,
                 index_every: float = 300.0, send_every: float = 5.0, settle_wait=None,
                 move_alert: float = DEFAULT_MOVE_ALERT):
        import time as _time
        self.books, self.broker, self.day, self.events = books, broker, day, events
        self.now, self.out = now, out
        self.monotonic = monotonic or _time.monotonic
        self.poll_every, self.recon_every, self.quote_every = poll_every, recon_every, quote_every
        self.index_every = index_every      # 지수는 화면용 시장 데이터라 5분마다면 충분해요 (호출 한도 아끼기)
        self.send_every = send_every     # 승인된 주문 요청을 집어 보내는 간격 (R-101)
        self.settle_wait = settle_wait or (lambda: _time.sleep(3))
        self.session = session_for(books, broker, day)
        self.stats = IntradayStats()
        self.feed_up = False
        self.quotes: dict[str, Quote] = latest_quotes(books.conn, day)   # 다시 띄워도 오늘 받은 가격부터
        self._quote_failing: set[str] = set()
        self.moves = MoveWatch(move_alert, moves_today(books.conn, day))   # R-121: 오늘 이미 알린 구간은 다시 알리지 않아요
        self._last_poll = self._last_recon = self._last_quote = self._last_index = self._last_send = self.monotonic()
        self._index_failing = False
        self._paused_for: tuple[str, ...] = ()   # 답이 없는 주문 때문에 전송을 멈춘 주문들 (R-103)
        self._broker_down = False                # 증권사 조회가 실패하는 중 (v1.95): 같은 안내는 한 번만

    # --- the broker not answering (v1.95) ---

    def _attempt(self, what: str, job, *args, **kw):
        """Run one job of the loop. A query the broker did not answer (`BrokerError`: no connection, a timeout,
        an error answer) is said once and skipped; the job runs again at its next turn. Nothing was booked
        from an answer that never came, and booking is repeatable (R-76), so skipping loses nothing.

        Only the broker's failures are taken here. An error of the ledger or the database still stops the
        run: after one of those nothing more may be written."""
        try:
            result = job(*args, **kw)
        except BrokerError as exc:
            self._broker_failed(what, exc)
            return None
        self._broker_answered()
        return result

    def _broker_failed(self, what: str, exc: Exception) -> None:
        self.stats.broker_failures += 1
        self._last_poll = self._last_recon = self.monotonic()    # wait a full turn, not the next second
        if not self._broker_down:
            self._broker_down = True
            self.out(f"[{self.now():%H:%M:%S}] 증권사 조회 실패 ({what}): {exc}")
            self.out("  원장은 그대로예요. 창을 닫지 않아도 돼요: 다음 주기에 다시 조회하고, 그때 빠진 체결을 반영해요.")

    def _broker_answered(self) -> None:
        if self._broker_down:
            self._broker_down = False
            self.out(f"[{self.now():%H:%M:%S}] 증권사 조회가 다시 돼요.")

    # --- handlers ---

    def on_notice(self, n, received_at: dt.datetime) -> None:
        self.stats.notices += 1
        if not (n.is_fill or n.rejected):
            self.out(f"[{received_at:%H:%M:%S}] 접수 {n.side} {n.symbol} x{n.qty} (주문 {n.order_no})")
            return
        t0 = self.monotonic()
        # R-76 (v1.76): the notice's own quantity and price, once the broker's query shows it
        try:
            booked = self.session.sync(self.day, notices=[n] if n.is_fill else (), gap="hold")
            self._broker_answered()
        except BrokerError as exc:      # v1.95: the session keeps the notice; the next poll books it
            self._broker_failed("체결통보 반영", exc)
            booked = []
        ms = int((self.monotonic() - t0) * 1000)
        self.stats.fills_booked += len(booked)
        if booked:
            self.stats.latencies_ms.append(ms)
        _snapshot(self.books.conn, self.day, "FILL_NOTICE", {
            "notice": n.__dict__, "received_at": received_at.isoformat(),
            "booked": booked, "booking_ms": ms}, self.books.account_id)
        what = "거부" if n.rejected else f"체결 {n.qty}주 @ {n.price:,}"
        self.out(f"[{received_at:%H:%M:%S}] {what} {n.side} {n.symbol} → 원장 반영 {len(booked)}건 ({ms}ms)")
        self._report_anomalies()

    def on_feed(self, state: str, detail: str, at: dt.datetime) -> None:
        if state == "up":
            self.out(f"[{at:%H:%M:%S}] 실시간 체결통보 연결됨")
            if not self.feed_up:
                self.poll("재연결 후 누락분 확인")
            self.feed_up = True
        else:
            self.feed_up = False
            self.stats.feed_drops += 1
            self.out(f"[{at:%H:%M:%S}] 체결통보 연결 끊김: {detail}. 1분마다 조회로 보완해요.")

    def settle(self) -> list[str]:
        """R-12 in IBOR: book the settlements due today as soon as the runner sees the day, the way the
        broker's 예수금 D+0 already includes them, instead of waiting for `daily`. Without this the
        intraday cash recon breaks on every settlement day until the close."""
        settled = []
        while (sd := self.books.ledger.next_settlement_date(self.day)) is not None:
            settled += self.books.ledger.settle_due(sd)
        if settled:
            self.out(f"결제 {len(settled)}건 반영, 예수금 D+0 {self.books.ledger.cash_balance():,}")
        return settled

    def poll(self, why: str = "", gap: str | None = None) -> list[str]:
        """While the feed is up a fill nobody announced is booked only if it is still unannounced at the
        next poll (its notice may be on the way); without the feed it is booked at once."""
        self.settle()
        booked = self.session.sync(self.day, gap=gap or ("grace" if self.feed_up else "now"))
        from . import bond_orders
        booked = booked + [getattr(e, 'exec_id', str(e)) for e in bond_orders.sync(self.books, self.broker, self.day)]   # R-141
        self._last_poll = self.monotonic()
        if booked:
            self.stats.polls_booked += len(booked)
            self.out(f"조회로 반영한 체결 {len(booked)}건{' (' + why + ')' if why else ''}")
        self._report_anomalies()
        return booked

    def recon(self, verbose: bool = False) -> list:
        """Intraday reconciliation (D6). A break is re-checked once to rule out timing."""
        self.poll()
        results = self.session.reconcile(self.day)
        if any(r.status is Status.BREAK for r in results):
            self.settle_wait()
            self.poll()
            results = self.session.reconcile(self.day)
        self._last_recon = self.monotonic()
        store_recon(self.books.conn, self.day, "INTRADAY_RECON",
                    {"balance": list(self.session.last_balance.raw)}, results, self.books.account_id)
        self.stats.recons += 1
        breaks = [r for r in results if r.status is Status.BREAK]
        self.stats.recon_breaks += len(breaks)
        if breaks or verbose:
            for r in results:
                mark = "OK   " if r.status is Status.MATCH else "BREAK"
                self.out(f"  {mark} {r.item:15} {r.key:10} 내부 {r.internal:>15,}  증권사 {r.broker:>15,}")
        if not breaks and verbose:
            self.out("장중 대사 일치")
        return results

    def quote(self) -> dict[str, Quote]:
        """현재가 (R-68): 보유 종목과 미체결 주문 종목의 현재가를 받아 증권사 기록에 남겨요.

        IBOR 평가에만 쓰고 원장에는 넣지 않아요. 한 종목이 실패해도 원장 기록자는 멈추지 않고,
        그 종목은 마지막으로 받은 가격(없으면 종가)으로 평가해요."""
        self._last_quote = self.monotonic()
        symbols = sorted(set(self.books.ledger.positions()) | {o.symbol for o in self.session._open_orders()})
        if not symbols:
            return {}
        at = self.now().replace(microsecond=0)
        prices, failed = {}, {}
        for sym in symbols:
            try:
                price = self.broker.get_price(sym)
            except Exception as exc:    # a quote must never stop the only ledger writer
                failed[sym] = str(exc) or type(exc).__name__
                continue
            if valid_price(price):
                prices[sym] = price
            else:
                failed[sym] = f"잘못된 가격 {price!r}"
        _snapshot(self.books.conn, self.day, QUOTE_KIND,
                  {"at": at.isoformat(), "prices": prices, "failed": failed})
        self.quotes.update({sym: Quote(sym, p, at) for sym, p in prices.items()})
        self.stats.quotes += 1
        self.stats.quote_failures += len(failed)
        for sym in sorted(set(failed) - self._quote_failing):
            self.out(f"[{at:%H:%M:%S}] 현재가를 받지 못했어요: {sym} ({failed[sym]}). 마지막 가격으로 평가해요.")
        for sym in sorted(self._quote_failing & set(prices)):
            self.out(f"[{at:%H:%M:%S}] 현재가 다시 받는 중: {sym}")
        self._quote_failing = set(failed)
        self.watch_moves(prices, at)
        return prices

    def watch_moves(self, prices: dict[str, int], at: dt.datetime) -> None:
        """급등락 (R-121): 전일 대비가 기준선(기본 5%)의 새 구간에 들어서면 기록을 남기고 창에 알려요.
        화면은 그 기록을 알림으로 보여 줘요. 주문을 막거나 평가를 바꾸지 않아요."""
        if self.moves.threshold <= 0 or not prices:
            return
        from .queries import last_closes
        close_day, closes = last_closes(self.books.ledger)
        for sym, price in sorted(prices.items()):
            ref, source = prev_close(closes, close_day, self.books.listing, self.day, sym)
            if not ref:
                continue
            pct = change_pct(price, ref)
            band = self.moves.check(sym, pct)
            if not band:
                continue
            _snapshot(self.books.conn, self.day, MOVE_KIND,
                      {"at": at.isoformat(), "symbol": sym, "price": price, "ref": ref, "ref_source": source,
                       "change_pct": pct, "threshold": self.moves.threshold, "band": band})
            word = "급등" if band > 0 else "급락"
            self.out(f"[{at:%H:%M:%S}] {word} {sym} {pct:+.2f}% (현재가 {price:,}원, {source} {ref:,}원)")

    def index(self) -> dict[str, dict]:
        """업종지수 (R-119): 코스피·코스닥·코스피200을 받아 증권사 기록에 남겨요. 화면(STP-7300)만 읽어요.

        원장·평가·대사와 무관해서 무엇이 잘못돼도 원장 기록자를 멈추지 않고, 지수를 못 주는 증권사
        연결(get_index 없음)이면 아무것도 하지 않아요."""
        self._last_index = self.monotonic()
        get = getattr(self.broker, "get_index", None)
        if get is None:
            return {}
        at = self.now().replace(microsecond=0)
        got, failed = {}, {}
        for code in INDICES:
            try:
                q = get(code)
                if not q.value:
                    raise ValueError("빈 값")
                got[code] = {"value": q.value, "change": q.change, "rate": q.rate}
            except Exception as exc:    # market data must never stop the only ledger writer
                failed[code] = str(exc) or type(exc).__name__
        _snapshot(self.books.conn, self.day, INDEX_KIND, {"at": at.isoformat(), "indices": got, "failed": failed})
        self.stats.indices += 1
        self.stats.index_failures += len(failed)
        if failed and not self._index_failing:
            self.out(f"[{at:%H:%M:%S}] 지수를 받지 못했어요 ({', '.join(INDICES.get(c, c) for c in failed)}). "
                     "원장과 무관해서 계속 진행해요.")
        self._index_failing = bool(failed)
        return got

    def on_command(self, line: str) -> bool:
        """Returns False to stop."""
        parts = line.strip().split()
        if not parts:
            return True
        cmd = parts[0].lower()
        try:
            if cmd in ("quit", "exit", "q"):
                return False
            if cmd in ("buy", "sell") and len(parts) in (3, 4):
                symbol, qty = parts[1], int(parts[2])
                limit = int(parts[3]) if len(parts) == 4 else None
                try:
                    refuse_halted(self.books, symbol)
                    register_from_master(self.books, [symbol])
                except OpsError as exc:   # R-85: a refused order leaves an audit row
                    self.out(f"오류: {exc}")
                    audit.record_refusal(self.books.conn, "ORDER", exc, account_id=self.books.account_id,
                                         detail=_order_detail(symbol, cmd.upper(), qty, limit) | {"date": self.day})
                    return True
                self.order(symbol, Side(cmd.upper()), qty, limit)
                return True
            if cmd == "cancel" and len(parts) == 2:
                self.cancel(parts[1])
                return True
            if cmd == "confirm" and len(parts) == 3:
                self.confirm(parts[1], None if parts[2].lower() in ("none", "없음", "--not-placed") else parts[2])
                return True
            if cmd == "status":
                self.print_status()
                return True
            if cmd == "recon":
                self.recon(verbose=True)
                return True
        except (ValueError, OpsError) as exc:
            self.out(f"오류: {exc}")
            return True
        self.out("명령: buy 종목 수량 [지정가] | sell 종목 수량 [지정가] | cancel 주문 | confirm 주문 증권사번호|none"
                 " | status | recon | quit")
        return True

    def order(self, symbol: str, side: Side, qty: int, limit: int | None) -> None:
        """창에서 친 주문도 결재를 거쳐요(11/24): 요청을 올리고, 셀프 승인 허용이 있으면 승인해 바로 보내요."""
        from . import approval
        try:
            right = approval.rights_of(self.books.conn, approval.actor(), self.books.account_id,
                                       self.day).get("ORDER_APPROVE")
            self_ok = bool(right and right.self_approve)
            prices = {} if limit or symbol not in self.books.instruments else {symbol: self.broker.get_price(symbol)}
            (key,), _ = approval.submit(self.books, self.day, self.day, [approval.Line(symbol, side, qty, limit)],
                                        self_approve=self_ok, now=self.now(), prices=prices)
        except OpsError as exc:
            self.out(f"주문 요청 거부: {exc}")
            audit.record_refusal(self.books.conn, "ORDER", exc, account_id=self.books.account_id,
                                 detail=_order_detail(symbol, side.value, qty, limit) | {"date": self.day})
            return
        if not self_ok:
            self.out(f"결재 요청 {key.request_no}을 올렸어요. 승인되면 바로 보내요.")
            return
        self.send_requests()

    def _send_bond_requests(self) -> None:
        """승인된 오늘 채권 요청을 보내요 (R-148). 증권사 연결이 채권을 받을 때만 해요."""
        from . import bond_approval
        for s in bond_approval.send_approved(self.books, self.broker, self.day):
            at, no = f"[{self.now():%H:%M:%S}]", f"채권 요청 {s.key.request_no}"
            if s.unknown:
                self.out(f"{at} {no} → 주문 {s.client_id} 증권사 답 없음. 다시 보내지 않아요. 증권사 주문내역에서 찾아 "
                         "맺을 때까지 다른 채권 요청도 멈춰요.")
            elif s.reason:
                self.out(f"{at} {no} 전송 실패: {s.reason}")
            else:
                self.out(f"{at} {no} → 주문 {s.client_id} 접수.")

    def send_requests(self) -> None:
        """승인된 오늘 요청을 보내요 (R-101). 보내기 직전에 묶음 검증을 다시 해요."""
        from . import approval
        self._last_send = self.monotonic()
        self._send_bond_requests()
        waiting = self.session.unacked
        if waiting and self.monotonic() - self._last_poll >= UNACKED_POLL:
            self.poll("답 없는 주문 찾기")    # 주기 조회(1분)를 기다리지 않고 증권사 주문내역에서 먼저 찾아봐요
            waiting = self.session.unacked
        if waiting:                       # R-103: 찾을 때까지 보내지 않아요. 같은 안내는 한 번만
            if tuple(waiting) != self._paused_for:
                self._paused_for = tuple(waiting)
                self.out(f"[{self.now():%H:%M:%S}] 접수 결과를 모르는 주문 {', '.join(waiting)} 때문에 전송을 멈췄어요. "
                         "조회로 증권사 주문내역에서 찾으면 이어서 보내요. 없으면 `confirm 주문ID --not-placed`")
            return
        if self._paused_for:
            self._paused_for = ()
            self.out(f"[{self.now():%H:%M:%S}] 답이 없던 주문을 모두 확인했어요. 승인된 요청을 이어서 보내요.")
        for s in approval.send_approved(self.books, self.session, self.day, now=self.now()):
            if s.unknown:
                self.out(f"[{self.now():%H:%M:%S}] {s} → 주문 {s.client_id} 증권사 답 없음. 다시 보내지 않고 "
                         f"{UNACKED_POLL:.0f}초 안에 증권사 주문내역에서 찾아봐요. 그때까지 다른 요청도 멈춰요.")
            elif s.client_id:
                self.out(f"[{self.now():%H:%M:%S}] {s} → 주문 {s.client_id} 접수. 체결되면 바로 원장에 반영해요.")
            else:
                self.out(f"[{self.now():%H:%M:%S}] {s} 전송 실패: {s.detail}")

    def confirm(self, ref: str, order_no: str | None) -> None:
        """R-103: `confirm 3 0000012345` (답이 없던 주문의 증권사 주문번호) or `confirm 3 none` (증권사에 없음)."""
        self.poll("확인 전 조회")          # often the order list already settles it
        try:
            cid = self.session.find(ref)
        except KeyError:
            self.out(f"오늘 MiniSTP가 낸 주문 가운데 {ref}을(를) 찾지 못했어요.")
            return
        if cid not in self.session.unacked:
            self.out(f"주문 {cid}는 결과를 기다리는 주문이 아니에요 (지금 {self.session.oms.orders[cid].status.value}).")
            return
        try:
            self.session.confirm_unacked(self.day, cid, order_no)
        except InvalidTransition as exc:
            self.out(f"확인하지 않았어요: {str(exc).split(': ', 1)[-1]}")
            return
        self.out(f"주문 {cid}: " + (f"증권사 주문 {order_no}로 확인했어요." if order_no else
                                     "증권사에 없는 주문으로 닫았어요. 그 줄은 전송 실패로 남아요. 필요하면 새로 요청해 주세요."))
        self.poll("확인 후 조회")

    def cancel(self, ref: str) -> None:
        """R-45: `cancel 3` (오늘 세 번째 주문), `cancel S20261124-0003` or the broker's order number."""
        self.poll("취소 전 확인")          # a fill that arrived first is booked first (R-42)
        try:
            cid = self.session.find(ref)
        except KeyError:
            self.out(f"오늘 MiniSTP가 낸 주문 가운데 {ref}을(를) 찾지 못했어요. status로 미체결 주문을 확인해 주세요.")
            return
        try:
            self.session.cancel(cid)
        except InvalidTransition as exc:
            self.out(f"취소하지 않았어요: {str(exc).split(': ', 1)[-1]}")
            return
        except Exception as exc:          # the broker refused or the network failed: nothing changed
            self.out(f"취소 요청 실패: {exc}. 주문은 그대로예요.")
            return
        self.out(f"주문 {cid} 취소 요청을 증권사가 받았어요. 취소 확인은 다음 조회 때 반영해요.")
        self.poll("취소 확인")

    def print_status(self) -> None:
        led = self.books.ledger
        reserved, unpriced = pending_buy_value(self.session.open_orders(), {})
        self.out(f"IBOR  예수금 D+0 {led.cash_balance():,}  결제 후 {led.projected_cash():,}  "
                 f"미체결 매수 예약 {reserved:,}  주문가능 {led.projected_cash() - reserved:,}"
                 + (f"  (시장가 매수 {unpriced}건은 가격 미정이라 예약에서 빠짐)" if unpriced else ""))
        from .queries import last_closes
        prices = marks(*last_closes(led), self.quotes, self.now())
        value = pnl = 0
        for sym, pos in led.positions().items():
            m = prices.get(sym)
            if m is None:
                self.out(f"  {sym}: {pos.qty}주, 매입금액 {pos.book_cost:,}, 평가 가격 없음")
                continue
            v = pos.qty * m.price
            value, pnl = value + v, pnl + v - pos.book_cost
            self.out(f"  {sym}: {pos.qty}주, 매입금액 {pos.book_cost:,}, {m.label} {m.price:,}, "
                     f"평가금액 {v:,}, 평가손익 {v - pos.book_cost:+,}")
        if led.positions():
            self.out(f"  평가금액 합계 {value:,}, 평가손익 합계 {pnl:+,} (IBOR, 장부 순자산에는 쓰지 않아요)")
        open_orders = self.session._open_orders()
        for o in open_orders:
            self.out(f"  미체결 {o.order_id} {o.side} {o.symbol} {o.filled_qty}/{o.qty}"
                     + (" (취소 요청 중)" if o.status is OrderStatus.CANCEL_PENDING else ""))
        s = self.stats
        lat = f", 반영 지연 중앙값 {sorted(s.latencies_ms)[len(s.latencies_ms) // 2]}ms" if s.latencies_ms else ""
        self.out(f"통보 {s.notices}건, 통보로 반영 {s.fills_booked}건, 조회로 반영 {s.polls_booked}건, "
                 f"장중 대사 {s.recons}회(불일치 {s.recon_breaks}){lat}, 연결 끊김 {s.feed_drops}회, "
                 f"현재가 {s.quotes}회(실패 {s.quote_failures}종목), 지수 {s.indices}회(실패 {s.index_failures}건)")

    def _report_anomalies(self) -> None:
        seen = getattr(self, "_seen_anomalies", 0)
        for a in self.session.anomalies[seen:]:
            self.out(f"  이상: {a.kind} {a.ref} {a.detail}")
        self._seen_anomalies = len(self.session.anomalies)

    # --- loop ---

    def step(self, timeout: float = 1.0) -> bool:
        import queue as _queue
        try:
            ev = self.events.get(timeout=timeout)
        except _queue.Empty:
            ev = None
        keep = True
        if ev is not None:
            kind = ev[0]
            if kind == "notice":
                self.on_notice(ev[1], ev[2])
            elif kind == "feed":
                self._attempt("재연결 뒤 조회", self.on_feed, ev[1], ev[2], ev[3])
            elif kind == "command":
                keep = self._attempt("명령 " + ev[1].strip(), self.on_command, ev[1]) is not False
            elif kind == "stop":
                keep = False
        t = self.monotonic()
        if t - self._last_poll >= self.poll_every:
            self._attempt("주기 조회", self.poll, "주기 조회")
        if t - self._last_recon >= self.recon_every:
            self._attempt("장중 대사", self.recon)
        if t - self._last_quote >= self.quote_every:
            self.quote()
        if t - self._last_index >= self.index_every:
            self.index()
        if t - self._last_send >= self.send_every:
            self._attempt("주문 전송", self.send_requests)
        return keep

    def run(self, until: dt.time) -> IntradayStats:
        self.out(f"[{self.now():%H:%M:%S}] 장중 실행 시작. 명령: buy/sell 종목 수량 [지정가], cancel 주문, status, recon, quit")
        self._attempt("시작 시 확인", self.poll, "시작 시 확인")
        self.quote()
        self._attempt("주문 전송", self.send_requests)        # 장 전에 승인된 요청부터
        self.index()
        while self.now().time() < until and self.step():
            pass
        from . import approval
        closed = self.now().time() >= until     # quit으로 일찍 끝내면 승인된 요청은 그대로 둬요
        expired = approval.expire(self.books.conn, self.books.account_id, self.day, through_today=True) if closed else []
        if closed:
            from . import bond_approval
            expired = expired + [f"채권 {k}" for k in bond_approval.expire(self.books.conn, self.books.account_id, self.day,
                                                                         through_today=True)]
        if expired:
            self.out(f"오늘 나가지 않은 주문 요청 {len(expired)}건을 만료했어요: {', '.join(expired)}")
        # 통보를 더 기다리지 않아요: 남은 체결은 조회 값으로. 여기서 증권사가 답하지 않으면 daily가 조회로 반영해요
        self._attempt("종료 전 확인", self.poll, "종료 전 확인", gap="now")
        self._attempt("종료 전 대사", self.recon, verbose=True)
        self.print_status()
        self.out("장중 실행 종료. 15:40 이후 daily를 실행해 주세요.")
        return self.stats
