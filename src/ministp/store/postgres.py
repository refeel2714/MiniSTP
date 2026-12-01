"""PostgreSQL event store for the ledger (spec 03).

The in-memory `Ledger` stays the single source of business rules. This store
appends each event and its derived rows in one transaction, and can rebuild a
ledger from the stored events and check it against the stored projections.
"""
import dataclasses
import datetime as dt
from importlib.resources import files

import psycopg

from ..accounting import Account
from ..ledger import (CostCorrectionEvent, DepositEvent, ExecutionEvent, Ledger, NavEvent, OpeningPositionEvent,
                      RevaluationEvent, SettlementEvent, Side)

EVENT_TYPES = {cls.__name__: cls for cls in
               (DepositEvent, OpeningPositionEvent, ExecutionEvent, SettlementEvent, RevaluationEvent,
                NavEvent, CostCorrectionEvent)}
DATE_FIELDS = {"date", "trade_date"}


class SchemaError(RuntimeError):
    pass


def to_payload(ev) -> dict:
    out = {}
    for f in dataclasses.fields(ev):
        v = getattr(ev, f.name)
        if isinstance(v, dt.date):
            v = v.isoformat()
        elif isinstance(v, Side):
            v = v.value
        elif f.name == "closes":
            v = [list(x) for x in v]
        out[f.name] = v
    return out


def from_payload(event_type: str, payload: dict):
    cls = EVENT_TYPES[event_type]
    kw = {}
    for k, v in payload.items():
        if k in DATE_FIELDS:
            v = dt.date.fromisoformat(v)
        elif k == "side":
            v = Side(v)
        elif k == "closes":
            v = tuple((s, int(p)) for s, p in v)
        kw[k] = v
    return cls(**kw)


def position_row(ledger: Ledger, ev) -> tuple | None:
    """What an event adds to position_ledger: (trade_date, symbol, exec_id, qty_delta, cost_delta, realized_pnl)."""
    if isinstance(ev, OpeningPositionEvent):
        return (ev.date, ev.symbol, f"OPEN-{ev.symbol}", ev.qty, ev.book_cost, None)
    if isinstance(ev, CostCorrectionEvent):   # R-32 v2 정정: 수량은 그대로, 장부금액과 실현손익만
        return (ev.date, ev.symbol, f"COSTFIX-{ev.date:%Y%m%d}-{ev.symbol}", 0, ev.amount, ev.amount)
    if isinstance(ev, ExecutionEvent):
        r = ledger.execution_result(ev.exec_id)
        buy = ev.side is Side.BUY
        return (ev.trade_date, ev.symbol, ev.exec_id, ev.qty if buy else -ev.qty,
                r.gross if buy else -r.cost_of_sale, r.realized_pnl)
    return None


def cash_rows(entry) -> list[tuple]:
    """What a journal entry adds to cash_ledger: (date, reason, amount, ref_id) per cash line."""
    return [(entry.date, entry.kind, ln.debit - ln.credit, entry.source_id)
            for ln in entry.lines if ln.account is Account.CASH]


class PostgresLedgerStore:
    def __init__(self, conn: psycopg.Connection):
        self.conn = conn
        self._entry_ids: list[int] = []  # index in ledger.journal -> entry_id

    # ----- schema -----

    def init_schema(self) -> None:
        sql = files("ministp.store").joinpath("schema.sql").read_text(encoding="utf-8")
        with self.conn.transaction():
            self.conn.execute(sql)
            with self.conn.cursor() as cur:
                cur.executemany(
                    "insert into accounts_chart (code, name, normal_side) values (%s, %s, %s)"
                    " on conflict (code) do nothing",
                    [(a.code, a.value[1], a.normal_side) for a in Account])

    # ----- write path -----

    def attach(self, ledger: Ledger) -> None:
        """Start persisting `ledger`. Its event stream must equal what is stored."""
        stored = self.conn.execute("select count(*) from ledger_events").fetchone()[0]
        if stored != len(ledger.events):
            raise SchemaError(f"ledger has {len(ledger.events)} events but DB has {stored}; "
                              "load the ledger from the store instead")
        self._entry_ids = [r[0] for r in self.conn.execute(
            "select entry_id from journal_entries order by entry_id")]
        ledger.subscribe(self._on_event)

    def _on_event(self, ledger: Ledger, seq: int, ev, entries) -> None:
        with self.conn.transaction():
            self.conn.execute(
                "insert into ledger_events (seq, event_type, payload) values (%s, %s, %s)",
                (seq, type(ev).__name__, psycopg.types.json.Jsonb(to_payload(ev))))
            journal = ledger.journal
            for e in entries:
                rev_id = None
                if e.reverses is not None:
                    idx = next(i for i, x in enumerate(journal) if x is e.reverses)
                    rev_id = self._entry_ids[idx]
                eid = self.conn.execute(
                    "insert into journal_entries (event_seq, date, kind, source_id, reverses_entry_id)"
                    " values (%s, %s, %s, %s, %s) returning entry_id",
                    (seq, e.date, e.kind, e.source_id, rev_id)).fetchone()[0]
                self._entry_ids.append(eid)
                with self.conn.cursor() as cur:
                    cur.executemany(
                        "insert into journal_lines (entry_id, account_code, debit, credit)"
                        " values (%s, %s, %s, %s)",
                        [(eid, ln.account.code, ln.debit, ln.credit) for ln in e.lines])
                with self.conn.cursor() as cur:
                    cur.executemany(
                        "insert into cash_ledger (event_seq, date, reason, amount, ref_id)"
                        " values (%s, %s, %s, %s, %s)", [(seq, *row) for row in cash_rows(e)])
            row = position_row(ledger, ev)
            if row is not None:
                self.conn.execute(
                    "insert into position_ledger (event_seq, trade_date, symbol, exec_id,"
                    " qty_delta, cost_delta, realized_pnl) values (%s, %s, %s, %s, %s, %s, %s)", (seq, *row))

    # ----- read path -----

    def load_events(self) -> list:
        rows = self.conn.execute(
            "select seq, event_type, payload from ledger_events order by seq").fetchall()
        for expected, (seq, _, _) in enumerate(rows, start=1):
            if seq != expected:
                raise SchemaError(f"event stream gap: expected seq {expected}, found {seq}")
        return [from_payload(t, p) for _, t, p in rows]

    def load(self, calendar, fees, instruments, settlement_cycle=None) -> Ledger:
        """Rebuild the ledger by replaying stored events, then keep persisting it."""
        kw = {} if settlement_cycle is None else {"settlement_cycle": settlement_cycle}
        ledger = Ledger.replay(self.load_events(), calendar, fees, instruments, **kw)
        self.attach(ledger)
        return ledger

    def verify(self, ledger: Ledger) -> list[str]:
        """Compare stored projections with the ledger. Empty list = consistent."""
        from .integrity import projection_checks
        return [f"{c.title}: {c.detail}" for c in projection_checks(self.conn, ledger) if not c.ok]
