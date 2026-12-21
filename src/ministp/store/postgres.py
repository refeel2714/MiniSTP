"""PostgreSQL event store for the ledger (spec 03).

The in-memory `Ledger` stays the single source of business rules. This store
appends each event and its derived rows in one transaction, and can rebuild a
ledger from the stored events and check it against the stored projections.

ERD v2.0 (다계좌): there is one event table with one sequence for the whole
database, and every event belongs to one account. A store is bound to one
account and replays only that account's events, so a `Ledger` is still the
books of a single account.
"""
import dataclasses
import datetime as dt
from importlib.resources import files

import psycopg

from ..accounting import Account
from ..ledger import (BOND_EVENTS, TERM_EVENTS, TermAccrualEvent, TermPlacementEvent, TermPriceEvent, TermRateEvent, TermRedemptionEvent, AdjustmentCancelEvent, AdjustmentEvent, BondAccrualEvent, BondCouponEvent, BondExecutionEvent,
                      BondRedemptionEvent, BookCashMoveEvent, CostCorrectionEvent, DayClosedEvent, DepositEvent, DividendAccrualEvent,
                      DividendCancelEvent, DividendPaymentEvent, ExecutionEvent, LateExecutionEvent, Ledger, NavEvent,
                      OpeningPositionEvent, RevaluationEvent, SettlementEvent, ShareChangeEvent, Side, TransferInEvent,
                      TransferOutEvent, WithdrawalEvent)

EVENT_TYPES = {cls.__name__: cls for cls in
               (DepositEvent, OpeningPositionEvent, ExecutionEvent, SettlementEvent, RevaluationEvent,
                NavEvent, LateExecutionEvent, DayClosedEvent, DividendAccrualEvent, DividendPaymentEvent,
                DividendCancelEvent, WithdrawalEvent, TransferOutEvent, TransferInEvent, AdjustmentEvent,
                AdjustmentCancelEvent, CostCorrectionEvent, ShareChangeEvent, BookCashMoveEvent,
                BondExecutionEvent, BondAccrualEvent, BondCouponEvent, BondRedemptionEvent,
                TermPlacementEvent, TermRateEvent, TermAccrualEvent, TermRedemptionEvent, TermPriceEvent)}
DATE_FIELDS = {"date", "trade_date", "booked_on", "effective", "period_end", "maturity"}
DEFAULT_ACCOUNT = "A0001"    # the account every pre-v2.0 row belongs to
DEFAULT_COMPANY = "C0001"
# The 0033 migration's seed (R-125): each account's company and each book's account as their first mapping rows.
SEED_MAPS_SQL = """
insert into account_company_history (account_id, company_id, reason, actor, at)
select account_id, company_id, '계좌 등록 (ERD v2.33 전)', 'migration', created_at from trading_accounts order by account_id;
insert into account_book_maps (account_id, book_id, mapped, reason, actor, at)
select account_id, book_id, true, '장부 등록 (ERD v2.33 전)', created_by, created_at from ledger_books order by book_id;
"""


class SchemaError(RuntimeError):
    pass


OMIT_IF_NONE = {"broker_cost", "booked_on", "maturity_amount", "units"}   # units: v2.59 MMF only   # booked_on: a bond fill of an open day; v2.20: an opening from the broker keeps the payload it always had
OMIT_IF_EMPTY = {"bond_prices"}  # v2.40: a valuation without bonds keeps the payload it always had


def to_payload(ev) -> dict:
    out = {}
    for f in dataclasses.fields(ev):
        v = getattr(ev, f.name)
        if isinstance(v, dt.date):
            v = v.isoformat()
        elif isinstance(v, Side):
            v = v.value
        elif f.name in ("closes", "bond_prices", "accruals"):
            v = [list(x) for x in v]
        if v is None and f.name in OMIT_IF_NONE:
            continue
        if not v and f.name in OMIT_IF_EMPTY:
            continue
        out[f.name] = v
    return out


def from_payload(event_type: str, payload: dict):
    cls = EVENT_TYPES.get(event_type)
    if cls is None:      # v1.95: on 12/10 this was a bare `KeyError: 'DayClosedEvent'`
        raise SchemaError(f"이 버전의 코드가 모르는 이벤트({event_type})가 DB에 있어요. DB가 코드보다 새 버전이에요: "
                          "다른 DB에 연결했거나 이 폴더의 코드가 오래됐어요. 아무것도 쓰지 않았어요.")
    kw = {}
    for k, v in payload.items():
        if k in DATE_FIELDS:
            v = None if v is None else dt.date.fromisoformat(v)
        elif k == "side":
            v = Side(v)
        elif k == "closes":
            v = tuple((s, int(p)) for s, p in v)
        elif k == "bond_prices":
            v = tuple((s, str(p)) for s, p in v)
        elif k == "accruals":
            v = tuple((h, int(a)) for h, a in v)
        kw[k] = v
    try:
        return cls(**kw)
    except TypeError as e:   # a field this code does not know (or lacks): the event is of another version
        raise SchemaError(f"DB의 {event_type} 이벤트가 이 버전의 코드와 모양이 달라요 ({e}). DB가 코드보다 새 버전이거나 "
                          "다른 DB에 연결했어요. 아무것도 쓰지 않았어요.") from e


def position_row(ledger: Ledger, ev) -> tuple | None:
    """What an event adds to position_ledger: (trade_date, symbol, exec_id, qty_delta, cost_delta, realized_pnl)."""
    if isinstance(ev, OpeningPositionEvent):
        return (ev.date, ev.symbol, f"OPEN-{ev.symbol}", ev.qty, ev.book_cost, None)
    if isinstance(ev, CostCorrectionEvent):   # R-32 v2 정정: 수량은 그대로, 장부금액과 실현손익만
        return (ev.date, ev.symbol, f"COSTFIX-{ev.date:%Y%m%d}-{ev.symbol}", 0, ev.amount, ev.amount)
    if isinstance(ev, ShareChangeEvent):      # R-126 분할·병합·무상증자: 수량만, 장부금액과 손익은 그대로
        return (ev.date, ev.symbol, f"CA-{ev.action_id}", ev.qty_delta, 0, None)
    if isinstance(ev, ExecutionEvent):
        r = ledger.execution_result(ev.exec_id)
        buy = ev.side is Side.BUY
        return (ev.trade_date, ev.symbol, ev.exec_id, ev.qty if buy else -ev.qty,
                r.gross if buy else -r.cost_of_sale, r.realized_pnl)
    return None


def bond_row(move) -> tuple:
    """What a bond event adds to bond_position_ledger, from the ledger's `BondMove` of that event."""
    return (move.date, move.symbol, move.kind, move.ref_id, move.face_delta, move.cost_delta, move.accrued_delta,
            move.realized_pnl, move.interest, move.tax)


def term_rows(ledger: Ledger, ev) -> list[tuple]:
    """What a short-term product event adds to term_position_ledger (R-164): one row per contract it touched."""
    moves = ledger.term_moves()
    n = len(ev.accruals) if isinstance(ev, TermAccrualEvent) else 1
    return [(m.date, m.holding_id, m.kind, m.principal_delta, m.accrued_delta, m.interest, m.tax, m.units_delta,
             m.valuation_delta) for m in moves[-n:]]


def close_row(ledger: Ledger, ev) -> tuple:
    """What a day close adds to day_closes: (date, net_assets, units, nav_per_1000), the NAV it closed at."""
    nav = ledger.closed_days()[ev.date]
    return (ev.date, nav.net_assets, nav.units, nav.nav_per_1000)


def cash_rows(entry) -> list[tuple]:
    """What a journal entry adds to cash_ledger: (date, reason, amount, ref_id) per cash line."""
    return [(entry.date, entry.kind, ln.debit - ln.credit, entry.source_id)
            for ln in entry.lines if ln.account is Account.CASH]


CASH_EVENTS = ("DepositEvent", "WithdrawalEvent", "TransferInEvent", "TransferOutEvent", "AdjustmentEvent",
               "AdjustmentCancelEvent")   # allocation.CASH_EVENTS와 같음 (store는 allocation을 늦게 불러와요)


class PostgresLedgerStore:
    def __init__(self, conn: psycopg.Connection, account_id: str = DEFAULT_ACCOUNT):
        self.conn = conn
        self.account_id = account_id
        self._entry_ids: list[int] = []  # index in ledger.journal -> entry_id
        self.cash_book: str | None = None   # 다음 입출금·대체·조정 이벤트에 고른 장부 (R-120 v1.84, cash.booked_to가 정함)

    # ----- schema -----

    def init_schema(self, opened_on=None) -> None:
        """Build a new database at the current ERD version (`db-init`).

        `opened_on` is the opening date of the default account (today unless given;
        the sample database starts in the past).

        A database that already holds the ledger is never rebuilt from `schema.sql`:
        it moves forward only through migrations (`db-migrate`), which prove the
        existing rows unchanged. On such a database this does nothing, or refuses
        when migrations are still pending."""
        from . import migrate as mg
        migrations = mg.discover()
        if mg._has_table(self.conn, "ledger_events"):
            todo = mg.pending(self.conn, migrations)
            if todo:
                raise SchemaError(
                    "이미 운영 중인 DB라서 db-init으로는 스키마를 바꾸지 않아요. "
                    f"남은 마이그레이션 {len(todo)}개를 db-migrate로 적용해 주세요 "
                    "(먼저 --dry-run으로 리허설).")
            return
        sql = files("ministp.store").joinpath("schema.sql").read_text(encoding="utf-8")
        with self.conn.transaction():
            self.conn.execute(sql)
            with self.conn.cursor() as cur:
                cur.executemany(
                    "insert into accounts_chart (code, name, normal_side, in_use) values (%s, %s, %s, %s)"
                    " on conflict (code) do nothing",
                    [(a.code, a.value[1], a.normal_side, a.in_use) for a in Account])
                cur.executemany(
                    f"insert into {mg.TABLE} (version, name, erd_version, checksum) values (%s, %s, %s, %s)",
                    [(m.version, m.name, m.erd_version, m.checksum) for m in migrations])
            from ..codes import seed as seed_codes   # 공통코드, as migration 0002 leaves them
            seed_codes(self.conn)
            # The default company and account, as the 0001 migration leaves them on an existing database.
            self.conn.execute("insert into companies (company_id, alias) values (%s, '기본 법인')",
                              (DEFAULT_COMPANY,))
            self.conn.execute(
                "insert into trading_accounts (account_id, company_id, alias, broker, env, account_type,"
                " credential_ref, opened_on) values (%s, %s, '기본 계좌', 'KIS', 'PAPER', 'GENERAL', 'KIS',"
                " coalesce(%s, current_date))", (DEFAULT_ACCOUNT, DEFAULT_COMPANY, opened_on))
            self.conn.execute(
                "insert into account_status_history (account_id, status, effective_from, reason)"
                " values (%s, 'OPEN', coalesce(%s, current_date), '기본 계좌')", (DEFAULT_ACCOUNT, opened_on))
            # The default guide and its mapping, as the 0016 migration leaves them (R-107). Without an opening date
            # they start in 2000, so a day the books are opened on later still reads the guide (as before 0016).
            self.conn.execute("insert into investment_guides (guide_id, name, description, created_by) values"
                              " ('G00', '지침 없음', '한도를 걸지 않는 계좌 (예: 단일종목 투자 계좌). 한도를 넣을 수 없어요',"
                              " 'migration'), ('G01', '기본 지침', '지침 전의 예시값 그대로 (종목당 30%, 나머지 한도 없음)', 'migration')")
            self.conn.execute(
                "insert into guide_limits (guide_id, limit_kind, limit_value, effective_from, reason, set_by)"
                " values ('G01', 'SYMBOL_WEIGHT', 30, coalesce(%s, date '2000-01-01'), '지침 전의 예시값', 'migration')",
                (opened_on,))
            self.conn.execute(
                "insert into account_guides (account_id, guide_id, effective_from, reason, set_by)"
                " values (%s, 'G01', coalesce(%s, date '2000-01-01'), '지침 전의 동작 그대로', 'migration')",
                (DEFAULT_ACCOUNT, opened_on))
            # The default account's default book, as the 0024 migration leaves it (R-120).
            self.conn.execute(
                "insert into ledger_books (book_id, company_id, account_id, purpose, fund_source, name, is_default,"
                " opened_on, created_by) values ('B0001', %s, %s, 'FVPL', 'GENERAL', '기본 장부', true,"
                " coalesce(%s, current_date), 'migration')", (DEFAULT_COMPANY, DEFAULT_ACCOUNT, opened_on))
            # Its company and book mappings, as the 0033 migration leaves them (R-125).
            self.conn.execute(SEED_MAPS_SQL)
            # The default company and the broker as institutions, as the 0023 migration leaves them (R-113).
            from ..institutions import SEED_EXISTING_SQL
            self.conn.execute(SEED_EXISTING_SQL)

    # ----- write path -----

    def attach(self, ledger: Ledger) -> None:
        """Start persisting `ledger`. Its event stream must equal what is stored."""
        stored = self.conn.execute("select count(*) from ledger_events where account_id = %s",
                                   (self.account_id,)).fetchone()[0]
        if stored != len(ledger.events):
            raise SchemaError(f"ledger has {len(ledger.events)} events but DB has {stored} for account "
                              f"{self.account_id}; load the ledger from the store instead")
        self._entry_ids = [r[0] for r in self.conn.execute(
            "select entry_id from journal_entries where account_id = %s order by entry_id", (self.account_id,))]
        ledger.subscribe(self._on_event)

    def _on_event(self, ledger: Ledger, _nth: int, ev, entries) -> None:
        """`_nth` counts this account's events; the stored sequence number is database-wide."""
        acct = self.account_id
        with self.conn.transaction():
            # Fail closed: if this account's stored events are not exactly the ones this ledger has
            # applied, something else wrote to the account and nothing more may be added on top.
            stored = self.conn.execute("select count(*) from ledger_events where account_id = %s",
                                       (acct,)).fetchone()[0]
            if stored != _nth - 1:
                raise SchemaError(f"account {acct} has {stored} stored events but this ledger is at {_nth - 1}")
            # One sequence for all accounts. The single-writer lock keeps two sessions from
            # taking the same number; if one ever did, the primary key refuses it and the ledger halts.
            seq = self.conn.execute(
                "insert into ledger_events (seq, event_type, payload, account_id)"
                " select coalesce(max(seq), 0) + 1, %s, %s, %s from ledger_events returning seq",
                (type(ev).__name__, psycopg.types.json.Jsonb(to_payload(ev)), acct)).fetchone()[0]
            journal = ledger.journal if any(e.reverses is not None for e in entries) else ()
            for e in entries:
                rev_id = None
                if e.reverses is not None:   # searched from the end: what is reversed is almost always recent
                    idx = next(i for i in range(len(journal) - 1, -1, -1) if journal[i] is e.reverses)
                    rev_id = self._entry_ids[idx]
                eid = self.conn.execute(
                    "insert into journal_entries (event_seq, date, kind, source_id, reverses_entry_id, account_id)"
                    " values (%s, %s, %s, %s, %s, %s) returning entry_id",
                    (seq, e.date, e.kind, e.source_id, rev_id, acct)).fetchone()[0]
                self._entry_ids.append(eid)
                with self.conn.cursor() as cur:
                    cur.executemany(
                        "insert into journal_lines (entry_id, account_code, debit, credit)"
                        " values (%s, %s, %s, %s)",
                        [(eid, ln.account.code, ln.debit, ln.credit) for ln in e.lines])
                with self.conn.cursor() as cur:
                    cur.executemany(
                        "insert into cash_ledger (event_seq, date, reason, amount, ref_id, account_id)"
                        " values (%s, %s, %s, %s, %s, %s)", [(seq, *row, acct) for row in cash_rows(e)])
            row = position_row(ledger, ev)
            if row is not None:
                self.conn.execute(
                    "insert into position_ledger (event_seq, trade_date, symbol, exec_id,"
                    " qty_delta, cost_delta, realized_pnl, account_id) values (%s, %s, %s, %s, %s, %s, %s, %s)",
                    (seq, *row, acct))
            if isinstance(ev, BOND_EVENTS):      # ERD v2.40 (R-135): 채권 보유 원장, 이벤트마다 한 줄
                self.conn.execute(
                    "insert into bond_position_ledger (event_seq, date, symbol, kind, ref_id, face_delta, cost_delta,"
                    " accrued_delta, realized_pnl, interest, tax, account_id)"
                    " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (seq, *bond_row(ledger.last_bond_move()), acct))
            if isinstance(ev, TERM_EVENTS):      # ERD v2.56 (R-164): 단기금융 보유 원장, 계약마다 한 줄
                with self.conn.cursor() as cur:
                    cur.executemany(
                        "insert into term_position_ledger (event_seq, date, holding_id, kind, principal_delta,"
                        " accrued_delta, interest, tax, units_delta, valuation_delta, account_id)"
                        " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                        [(seq, *row, acct) for row in term_rows(ledger, ev)])
            if isinstance(ev, ExecutionEvent):   # R-120: 체결을 장부에 나눈 몫도 같은 트랜잭션에서
                from ..allocation import allocate_execution
                r = ledger.execution_result(ev.exec_id)
                allocate_execution(self.conn, acct, seq, ev.exec_id, ev.qty, r.commission, r.tx_tax + r.rural_tax,
                                   symbol=ev.symbol, side=ev.side.value, trade_date=ev.trade_date)
            if type(ev).__name__ in CASH_EVENTS:   # ERD v2.29 (R-120): 입출금·대체·조정이 어느 장부의 돈인지도 같은 트랜잭션에서
                from ..allocation import allocate_cash
                moved = sum(ln.debit - ln.credit for e in entries for ln in e.lines if ln.account.code == "1010")
                allocate_cash(self.conn, acct, seq, ev, moved, self.cash_book)
            if isinstance(ev, DayClosedEvent):   # ERD v2.2: from here the database itself refuses entries on that day
                self.conn.execute(
                    "insert into day_closes (account_id, date, event_seq, net_assets, units, nav_per_1000)"
                    " values (%s, %s, %s, %s, %s, %s)", (acct, ev.date, seq, *close_row(ledger, ev)[1:]))
                # ERD v2.27 (R-120): 마감과 같은 트랜잭션에서 그날까지의 장부 전표를 확정 저장 (장부 배분 계좌만)
                from ..allocation import store_book_journal
                store_book_journal(self.conn, ledger, acct, ev.date)

    # ----- read path -----

    def load_events(self) -> list:
        """This account's events in order. The sequence itself is database-wide and must have no gap."""
        n, last = self.conn.execute("select count(*), coalesce(max(seq), 0) from ledger_events").fetchone()
        if n != last:
            raise SchemaError(f"event stream gap: {n} events but the last seq is {last}")
        return [from_payload(t, p) for t, p in self.conn.execute(
            "select event_type, payload from ledger_events where account_id = %s order by seq",
            (self.account_id,))]

    def load(self, calendar, fees, instruments, settlement_cycle=None) -> Ledger:
        """Rebuild the ledger by replaying stored events, then keep persisting it."""
        kw = {} if settlement_cycle is None else {"settlement_cycle": settlement_cycle}
        ledger = Ledger.replay(self.load_events(), calendar, fees, instruments, **kw)
        self.attach(ledger)
        return ledger

    def verify(self, ledger: Ledger) -> list[str]:
        """Compare stored projections with the ledger. Empty list = consistent."""
        from .integrity import projection_checks
        return [f"{c.title}: {c.detail}" for c in projection_checks(self.conn, ledger, self.account_id)
                if not c.ok]
