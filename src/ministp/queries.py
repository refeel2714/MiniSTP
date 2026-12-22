"""조회 서비스 계층: the read transactions the STP-UI screens will call.

Each service reads the database only (never the broker, never a write) and
returns a `Dataset`: column names exactly as in the DB, so the screen platform
can take each column's Korean name from the schema COMMENTs. Services are
registered under a transaction id (`TRANSACTIONS`), one id per read the screens
need (화면 기획서: 조회 트랜잭션 하나 = 조회 서비스 하나).
"""
import datetime as dt
import json
import re
from dataclasses import dataclass
from decimal import Decimal

import psycopg

from .journal_templates import KIND_NAMES as JOURNAL_KIND_NAMES  # 전표 유형 이름: 분개 모형과 같은 표
from .ledger import Ledger, NavEvent
from .money import round2
from .risk import REASON_TEXT
from .store import DEFAULT_ACCOUNT


@dataclass(frozen=True)
class Dataset:
    columns: tuple[str, ...]
    rows: tuple[tuple, ...]

    def records(self) -> list[dict]:
        return [dict(zip(self.columns, r)) for r in self.rows]

    def __len__(self) -> int:
        return len(self.rows)


def _dataset(cur: psycopg.Cursor) -> Dataset:
    return Dataset(tuple(c.name for c in cur.description), tuple(cur.fetchall()))


def _q(conn: psycopg.Connection, sql: str, params=()) -> Dataset:
    return _dataset(conn.execute(sql, params))


# Business date of an event: the date fields the ledger writes into the payload.
_EVENT_DATE = "coalesce(e.payload->>'trade_date', e.payload->>'date')::date"


# ---------- STP-3100 원장 조회 · STP-3200 분개 조회 · STP-3300 시산표 ----------

def ledger_events(conn: psycopg.Connection, date_from: dt.date | None = None, date_to: dt.date | None = None,
                  event_type: str | None = None, symbol: str | None = None, seq: int | None = None,
                  account_id: str = DEFAULT_ACCOUNT) -> Dataset:
    """One account's 이벤트 원장 목록, newest first. Dates are business dates, not recording times.
    `seq` narrows the list to one event: how another screen opens this one on the event it had picked."""
    return _q(conn, f"""
        select e.seq, e.event_type, {_EVENT_DATE} as date, e.payload->>'symbol' as symbol,
               e.recorded_at, e.payload
          from ledger_events e
         where e.account_id = %(a)s
           and (%(f)s::date is null or {_EVENT_DATE} >= %(f)s)
           and (%(t)s::date is null or {_EVENT_DATE} <= %(t)s)
           and (%(ty)s::text is null or e.event_type = %(ty)s)
           and (%(sym)s::text is null or e.payload->>'symbol' = %(sym)s)
           and (%(seq)s::bigint is null or e.seq = %(seq)s)
         order by e.seq desc""",
              {"f": date_from, "t": date_to, "ty": event_type, "sym": symbol, "seq": seq, "a": account_id})


def journal_events(conn: psycopg.Connection, date_from: dt.date | None = None, date_to: dt.date | None = None,
                   event_type: str | None = None, symbol: str | None = None, seq: int | None = None,
                   account_id: str = DEFAULT_ACCOUNT) -> Dataset:
    """One account's events that wrote a journal, newest first, each with how much it wrote: 전표 수, 분개 줄 수,
    차변 합계. An event that books nothing (a NAV strike) is not listed: this is the list a journal is picked from."""
    return _q(conn, f"""
        select e.seq, e.event_type, {_EVENT_DATE} as date, e.payload->>'symbol' as symbol,
               count(distinct j.entry_id)::int as entries, count(l.line_id)::int as lines,
               sum(l.debit)::bigint as amount
          from ledger_events e
          join journal_entries j on j.event_seq = e.seq
          join journal_lines l using (entry_id)
         where e.account_id = %(a)s
           and (%(f)s::date is null or {_EVENT_DATE} >= %(f)s)
           and (%(t)s::date is null or {_EVENT_DATE} <= %(t)s)
           and (%(ty)s::text is null or e.event_type = %(ty)s)
           and (%(sym)s::text is null or e.payload->>'symbol' = %(sym)s)
           and (%(seq)s::bigint is null or e.seq = %(seq)s)
         group by e.seq
         order by e.seq desc""",
              {"f": date_from, "t": date_to, "ty": event_type, "sym": symbol, "seq": seq, "a": account_id})


@dataclass(frozen=True)
class EventTrace:
    event: Dataset       # the event itself (one row)
    journal: Dataset     # its entries and lines, with account names
    positions: Dataset   # position_ledger rows it wrote
    cash: Dataset        # cash_ledger rows it wrote

    @property
    def balanced(self) -> bool:
        return _balanced(self.journal)


def _balanced(journal: Dataset) -> bool:
    """Every entry's debits equal its credits (the DB also enforces this)."""
    sums: dict[int, int] = {}
    for r in journal.records():
        sums[r["entry_id"]] = sums.get(r["entry_id"], 0) + r["debit"] - r["credit"]
    return all(v == 0 for v in sums.values())


def _journal_of(conn: psycopg.Connection, seq: int) -> Dataset:
    """The entries of one event, each line with its company account when the company keeps mapping tables (R-109):
    the account the ERP export would use. Blank for a company without tables or a line still unmapped."""
    from .erp import company_lines
    d = _q(conn, """
        select j.entry_id, j.date, j.kind, coalesce(%s::jsonb ->> j.kind, j.kind) as kind_name,
               j.source_id, j.reverses_entry_id,
               l.line_id, l.account_code, a.name as account_name, l.debit, l.credit
          from journal_entries j join journal_lines l using (entry_id)
          join accounts_chart_v a on a.code = l.account_code
         where j.event_seq = %s order by j.entry_id, l.line_id""", (json.dumps(JOURNAL_KIND_NAMES), seq))
    from .journal_master import journal_accounts
    ids = {r[0] for r in d.rows}
    found = company_lines(conn, ids)
    subs = journal_accounts(conn, ids)      # 분개 모형 관리(R-153)로 세목에 보여 주는 줄
    rows = []
    for r in d.rows:
        res = found.get((r[0], r[7], r[9] > 0))
        sub = subs.get((r[0], r[7], r[9] > 0))
        rows.append(r + ((res.code, res.name) if res else (None, None)) + (sub or (None, None)))
    return Dataset(d.columns + ("company_account", "company_account_name", "sub_account", "sub_account_name"),
                   tuple(rows))


def event_journal(conn: psycopg.Connection, seq: int, account_id: str = DEFAULT_ACCOUNT) -> tuple[Dataset, bool]:
    """이벤트 하나가 만든 분개 전부 (전표와 줄), and whether every 전표 balances.
    An event of another account is not found."""
    if not conn.execute("select 1 from ledger_events where seq = %s and account_id = %s",
                        (seq, account_id)).fetchone():
        raise KeyError(f"no ledger event {seq}")
    journal = _journal_of(conn, seq)
    return journal, _balanced(journal)


def event_trace(conn: psycopg.Connection, seq: int, account_id: str = DEFAULT_ACCOUNT) -> EventTrace:
    """이벤트 하나 → 분개 → 보유·예수금 변동 (원장 추적). An event of another account is not found."""
    event = _q(conn, f"select e.seq, e.event_type, {_EVENT_DATE} as date, e.recorded_at, e.payload"
                     " from ledger_events e where e.seq = %s and e.account_id = %s", (seq, account_id))
    if not event.rows:
        raise KeyError(f"no ledger event {seq}")
    journal = _journal_of(conn, seq)
    positions = _q(conn, "select id, trade_date, symbol, exec_id, qty_delta, cost_delta, realized_pnl"
                         " from position_ledger where event_seq = %s order by id", (seq,))
    cash = _q(conn, "select id, date, reason, amount, ref_id from cash_ledger where event_seq = %s order by id",
              (seq,))
    return EventTrace(event, journal, positions, cash)


ACCOUNT_CLASSES = {"1": "자산", "2": "부채", "3": "자본", "4": "수익", "5": "비용"}


def trial_balance(conn: psycopg.Connection, day: dt.date,
                  account_id: str = DEFAULT_ACCOUNT) -> tuple[Dataset, dict]:
    """합계잔액시산표 모양: 차변(당일잔액·당일증감·전일잔액) | 계정 | 대변(전일잔액·당일증감·당일잔액).

    잔액은 계정의 정상 쪽(자산·비용은 차변, 부채·자본·수익은 대변)에 적고, 반대로 쌓인 잔액(평가조정 같은 차감 계정)은
    그 쪽에 음수로 적어요. 당일증감은 그날의 차변 합계와 대변 합계를 양쪽에 그대로 적어요. 계정 분류(코드 첫 자리)마다
    합계 줄이 먼저 오고, 맨 아래 총합계 줄의 차변과 대변이 같아야 해요. 계좌 하나(기본 계좌)의 장부만 더해요."""
    rows = conn.execute("""
        select a.code, a.name, a.normal_side,
               coalesce(sum(l.debit - l.credit) filter (where e.date < %(d)s), 0) as prev,
               coalesce(sum(l.debit) filter (where e.date = %(d)s), 0) as dr,
               coalesce(sum(l.credit) filter (where e.date = %(d)s), 0) as cr
          from accounts_chart_v a
          left join journal_lines l on l.account_code = a.code
          left join journal_entries e on e.entry_id = l.entry_id and e.date <= %(d)s and e.account_id = %(a)s
         group by a.code, a.name, a.normal_side order by a.code""", {"d": day, "a": account_id}).fetchall()

    def line(code, name, side, prev, dr, cr, level):
        now = prev + dr - cr
        d_now, d_prev = (now, prev) if side == "D" else (None, None)
        c_prev, c_now = (-prev, -now) if side == "C" else (None, None)
        opens = "STP-3301" if code in ("1100", "1110") else None   # 종목별 보조원장으로 나눠 보는 계정
        return (d_now, dr or None, d_prev, code, name, c_prev, cr or None, c_now, level, opens, day if opens else None)

    out, totals = [], {"D": [0, 0, 0, 0], "C": [0, 0, 0, 0]}
    for cls, cls_name in ACCOUNT_CLASSES.items():
        mine = [r for r in rows if r[0].startswith(cls) and (r[3] or r[4] or r[5])]
        if not mine:
            continue
        side = mine[0][2]
        prev, dr, cr = (sum(r[i] for r in mine) for i in (3, 4, 5))
        out.append(line(cls + "000", f"{cls_name} 합계", side, prev, dr, cr, "class"))
        out.extend(line(c, n, sd, pv, d, cr_, "account") for c, n, sd, pv, d, cr_ in mine)
        t = totals[side]
        for i, v in enumerate((prev + dr - cr, dr, prev, cr)):
            t[i] += v
    d, c = totals["D"], totals["C"]
    out.append((d[0], (d[1] + c[1]) or None, d[2], "", "총합계", -c[2], (d[3] + c[3]) or None, -c[0], "total", None, None))
    debit_total, credit_total = d[0], -c[0]
    return (Dataset(("d_now", "d_change", "d_prev", "code", "name", "c_prev", "c_change", "c_now", "level", "opens",
                     "day"),
                    tuple(out)),
            {"day": day.isoformat(), "balanced": "예" if debit_total == credit_total else "아니요"})


# ---------- STP-2110 원장 내부 대사 ----------

RESULT_TEXT = {True: "일치", False: "불일치"}


def integrity_checks(conn: psycopg.Connection, calendar, fees, instruments,
                     account_id: str = DEFAULT_ACCOUNT) -> Dataset:
    """The `verify` report as rows: one check a row, in the order a person reads them. The checks of the
    whole database (event stream, guards, balance) and those of one account's books (replay against what
    is stored); the other accounts' checks are not listed, `verify` prints them all.
    It replays the events itself and does not go through `load_books`, which refuses books that
    fail these very checks: this is the list to look at when every other screen will not open."""
    from .store.integrity import integrity_report
    checks = [c for c in integrity_report(conn, calendar, fees, instruments) if c.account in ("", account_id)]
    return Dataset(("key", "title", "result", "detail"),
                   tuple((c.key, c.title, RESULT_TEXT[c.ok], c.detail) for c in checks))


def integrity_compared(conn: psycopg.Connection, title: str, calendar, fees,
                       instruments, account_id: str = DEFAULT_ACCOUNT) -> tuple[Dataset, Dataset]:
    """The check named `title` as (its verdict in a sentence, the numbers behind it side by side): what
    is stored, what it has to equal and the difference, as the broker reconciliation shows 내부 값 and
    증권사 값. Both are read in one snapshot. KeyError when there is no such check."""
    from .store.integrity_view import compared
    top = conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
    with conn.transaction():
        if top:
            conn.execute("set transaction isolation level repeatable read read only")
        checks = integrity_checks(conn, calendar, fees, instruments, account_id)
        check = next((r for r in checks.rows if r[1] == title), None)
        if check is None:
            raise KeyError(f"없는 점검 항목: {title}")
        rows = compared(conn, check[0], calendar, fees, instruments, account_id)
    return (Dataset(checks.columns, (check,)),
            Dataset(("item", "stored", "expected", "basis", "diff", "result"),
                    tuple((r.item, r.stored, r.expected, r.basis, r.diff, RESULT_TEXT[r.ok]) for r in rows)))


# ---------- STP-2100 대사 결과 ----------

def recon_history(conn: psycopg.Connection, date_from: dt.date | None = None, date_to: dt.date | None = None,
                  kind: str = "DAILY_RECON", only_breaks: bool = False,
                  account_id: str = DEFAULT_ACCOUNT) -> Dataset:
    """One account's 대사 결과 with each break's latest owner judgement next to it (RESOLVED rows are not listed alone).

    Within a run the rows that need someone come first: a break nobody has judged, then judged breaks, then the
    matches, so a break of one holding out of a hundred is not lost in the middle. `key_name` names the
    instrument when the key is a symbol."""
    return _q(conn, """
        select r.id, r.date, s.kind, s.taken_at, r.item,
               coalesce(%(items)s::jsonb ->> r.item, r.item) as item_name,
               case when i.symbol is not null then '종목' when r.key ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$' then '일자'
                    when coalesce(r.key, '') = '' then '계좌 전체' else '기타' end as key_kind,
               r.key, i.name as key_name,
               r.internal_value, r.broker_value, r.diff,
               r.status, case when r.status = 'MATCH' then '일치' when j.id is null then '불일치'
                              else '불일치(판단함)' end as status_name,
               r.cause_code, %(causes)s::jsonb ->> r.cause_code as cause_name,
               j.id as resolved_by, j.cause_code as resolved_cause, %(causes)s::jsonb ->> j.cause_code as resolved_cause_name,
               j.note as resolved_note,
               j.created_at as resolved_at
          from recon_results r
          join broker_snapshots s on s.snapshot_id = r.run_id
          left join instruments i on i.symbol = r.key
          left join (select distinct on (x.supersedes_id) x.supersedes_id, x.id, x.cause_code, x.note, x.created_at
                       from recon_results x where x.supersedes_id is not null
                      order by x.supersedes_id, x.id desc) j on j.supersedes_id = r.id
         where r.status <> 'RESOLVED'
           and r.account_id = %(a)s
           and s.kind = %(kind)s
           and (%(f)s::date is null or r.date >= %(f)s)
           and (%(t)s::date is null or r.date <= %(t)s)
           and (not %(ob)s or r.status = 'BREAK')
         order by r.date desc, r.run_id desc, (r.status = 'BREAK' and j.id is null) desc, r.status = 'BREAK' desc, r.id""",
              {"kind": kind, "f": date_from, "t": date_to, "ob": only_breaks, "a": account_id,
               "items": json.dumps(RECON_ITEM_NAMES), "causes": json.dumps(RECON_CAUSE_NAMES)})


# 대사 항목과 원인의 한글 이름 (화면에 영어 코드 대신)
RECON_ITEM_NAMES = {"CASH_D0": "예수금 D+0", "CASH_PROJECTED": "예수금 D+2", "EXEC_QTY": "체결 수량",
                    "EXEC_COUNT": "체결 건수", "POSITION_QTY": "보유 수량", "BOOK_COST": "장부금액",
                    "BOND_FACE": "채권 보유 액면", "BOND_EXEC_FACE": "채권 체결 액면"}
RECON_CAUSE_NAMES = {"MISSING_EXEC": "체결 누락", "FEE_DIFF": "수수료 차이", "TAX_DIFF": "세금 차이",
                     "ROUNDING": "끝수 차이", "CORP_ACTION": "권리 처리", "TIMING": "시점 차이", "UNKNOWN": "원인 모름"}


def _open_day(calendar, day: dt.date) -> bool | None:
    """Whether the exchange is open that day; None when the holiday calendar does not cover it yet."""
    try:
        return calendar.is_business_day(day)
    except LookupError:
        return None


def recon_calendar(conn: psycopg.Connection, calendar, today: dt.date, date_from: dt.date | None = None,
                   date_to: dt.date | None = None, kind: str = "DAILY_RECON",
                   account_id: str = DEFAULT_ACCOUNT) -> Dataset:
    """한 계좌의 날짜별 대사 요약, newest first: one row a day, judged by that day's latest run (ops.recon_days,
    the same reading the gate count uses).

    일치 = no break · 불일치(판단함) = breaks, every one judged (the gate still counts the day) ·
    불일치 = a break nobody has judged. A weekday without a run is 휴장 on an exchange holiday,
    대사 전 if it is today, 대사 없음 if it has passed (일 마감 대사 only: a missed day ends the
    clean streak; an intraday recon is not owed every day). Days before the first run and after
    today have no row.
    """
    from .ops import recon_days
    date_to = min(date_to or today, today)
    if date_from is None:   # this month and the one before: enough to see the 20-day gate
        date_from = (date_to.replace(day=1) - dt.timedelta(days=1)).replace(day=1)
    days = recon_days(conn, kind, date_from, date_to, account_id)
    first = conn.execute("select min(r.date) from recon_results r join broker_snapshots b"
                         " on b.snapshot_id = r.run_id where b.kind = %s and r.account_id = %s",
                         (kind, account_id)).fetchone()[0]
    daily = kind == "DAILY_RECON"
    rows, d = [], date_to
    while d >= date_from:
        day = days.get(d)
        if day is not None:
            state = "일치" if not day.breaks else "불일치(판단함)" if day.clean else "불일치"
            rows.append((d, state, kind, day.items, day.breaks, day.open_breaks))
        elif d.weekday() < 5:
            if _open_day(calendar, d) is False:
                rows.append((d, "휴장", kind, None, None, None))
            elif daily and first is not None and d >= first:
                rows.append((d, "대사 전" if d == today else "대사 없음", kind, None, None, None))
        d -= dt.timedelta(days=1)
    return Dataset(("date", "state", "kind", "items", "breaks", "open_breaks"), tuple(rows))


# ---------- STP-1200 주문·체결 블로터 ----------

def order_blotter(conn: psycopg.Connection, day: dt.date, account_id: str = DEFAULT_ACCOUNT) -> Dataset:
    """One account's orders of the day: 전송(주문 의도 기록) → 접수 → 반영된 체결, 체결통보 반영 지연, and the request
    it was sent for (R-101; orders from before ERD v2.9 or from `place_order` have none).

    Brokers number orders per account, so fills and notices are matched inside the order's account."""
    return _q(conn, """
        select o.client_id, o.trade_date, o.created_at, o.symbol, i.name as instrument_name, i.asset_type,
               o.side, o.qty, o.limit_price, a.outcome, a.order_no, a.detail,
               coalesce(f.filled_qty, 0) as filled_qty, f.filled_amount,
               n.notices, n.max_booking_ms, s.request_no, s.line_no, r.order_type,
               exists (select 1 from broker_snapshots c
                        where c.kind = 'CANCEL_REQUEST' and c.date = o.trade_date and c.account_id = o.account_id
                          and c.payload->>'client_id' = o.client_id) as cancel_requested
          from oms_orders o
          join instruments i on i.symbol = o.symbol
          left join oms_order_acks a using (client_id)
          left join order_sends s on s.client_id = o.client_id
          left join order_requests r on r.trade_date = s.trade_date and r.request_no = s.request_no
          left join lateral (select sum((e.payload->>'qty')::bigint) as filled_qty,
                                    sum((e.payload->>'qty')::bigint * (e.payload->>'price')::bigint) as filled_amount
                               from ledger_events e
                              where e.event_type = 'ExecutionEvent' and a.order_no is not null
                                and e.account_id = o.account_id
                                and e.payload->>'exec_id' like to_char(o.trade_date, 'YYYYMMDD') || '-' || a.order_no || '-%%') f on true
          left join lateral (select count(*) as notices, max((s.payload->>'booking_ms')::int) as max_booking_ms
                               from broker_snapshots s
                              where s.kind = 'FILL_NOTICE' and s.date = o.trade_date
                                and s.account_id = o.account_id
                                and s.payload->'notice'->>'order_no' = a.order_no) n on true
         where o.trade_date = %s and o.account_id = %s
         order by o.created_at desc""", (day, account_id))


# ---------- 바로 가기 창(Ctrl+K)의 주문·체결 찾기 ----------
# 화면에 보이는 번호(주문 ID S0003, 체결번호 E0003-01, 주문지 번호 R0001-02), 증권사 주문번호, 종목코드·종목명으로
# 한 계좌의 주문(주식·ETF·ETN, oms_orders)을 찾아요. 번호는 날마다 1부터라 여러 날이 나오면 최근 날부터예요.
_FIND_ORDER = re.compile(r"^S0*(\d{1,4})$")
_FIND_EXEC = re.compile(r"^E0*(\d{1,4})(?:-0*(\d{1,2}))?$")
_FIND_REQUEST = re.compile(r"^R0*(\d{1,4})(?:-0*(\d{1,2}))?$")
FIND_COLUMNS = ("kind", "trade_date", "client_id", "symbol", "instrument_name", "asset_type", "side", "qty", "order_no",
                "request_no", "line_no", "exec_id", "exec_qty", "exec_price")


def find_orders(conn: psycopg.Connection, text: str, account_id: str = DEFAULT_ACCOUNT, limit: int = 20) -> Dataset:
    """바로 가기 창의 주문·체결: kind 주문 또는 체결. 체결은 체결번호(E…)로 찾을 때만 줄마다 나와요.
    찾는 말: S0003 · E0003(-01) · R0001(-02) · 증권사 주문번호 · 종목코드 · 종목명 일부. 맞지 않으면 빈 표."""
    q = "".join((text or "").split()).upper()
    if not q:
        return Dataset(FIND_COLUMNS, ())
    seq = r"(regexp_match(o.client_id, 'S\d{8}-(\d+)$'))[1]::int"
    fill_no = None
    if m := _FIND_ORDER.match(q):
        cond, args = f"{seq} = %s", [int(m[1])]
    elif m := _FIND_EXEC.match(q):
        cond, args = f"{seq} = %s", [int(m[1])]
        fill_no = int(m[2]) if m[2] else 0
    elif m := _FIND_REQUEST.match(q):
        cond, args = "s.request_no = %s", [int(m[1])]
        if m[2]:
            cond, args = cond + " and s.line_no = %s", args + [int(m[2])]
    elif q.isdigit():
        cond, args = "(a.order_no = %s or ltrim(a.order_no, '0') = ltrim(%s, '0') or o.symbol = %s)", [q, q, q]
    elif len(q) >= 2 or not q.isascii():
        like = "%" + q.replace("\\", "").replace("%", "").replace("_", "") + "%"
        cond, args = "(upper(i.name) like %s or o.symbol like %s)", [like, q + "%"]
    else:
        return Dataset(FIND_COLUMNS, ())
    orders = conn.execute(f"""
        select o.trade_date, o.client_id, o.symbol, i.name, i.asset_type, o.side, o.qty, a.order_no, s.request_no,
               s.line_no
          from oms_orders o
          join instruments i on i.symbol = o.symbol
          left join oms_order_acks a using (client_id)
          left join order_sends s on s.client_id = o.client_id
         where o.account_id = %s and {cond}
         order by o.trade_date desc, o.created_at desc
         limit %s""", [account_id, *args, limit]).fetchall()
    if fill_no is None:
        return Dataset(FIND_COLUMNS, tuple(("주문", *r, None, None, None) for r in orders))
    rows = []
    for r in orders:   # 체결번호: 그 주문의 체결마다 (E0003-02 = 주문 S0003의 둘째 체결)
        if not r[7]:
            continue
        prefix = f"{r[0]:%Y%m%d}-{r[7]}-"
        for exec_id, qty, price in conn.execute(
                "select e.payload->>'exec_id', (e.payload->>'qty')::bigint, (e.payload->>'price')::numeric"
                "  from ledger_events e where e.event_type = 'ExecutionEvent' and e.account_id = %s"
                "   and e.payload->>'exec_id' like %s order by e.seq", (account_id, prefix + "%")).fetchall():
            if fill_no and int(exec_id.rsplit("-", 1)[1]) != fill_no:
                continue
            rows.append(("체결", *r, exec_id, qty, price))
    return Dataset(FIND_COLUMNS, tuple(rows[:limit]))


# 주문 진행 단계: where an order stands on its way to cash. Each step is done · now · stop · wait.
ORDER_STEPS = ("전송", "접수", "체결", "결제")   # 전송: 보내기 직전에 주문을 기록하고 보냄 (oms_orders, 주문 의도)


def order_progress(outcome: str | None, qty: int, filled: int, settled: int, day_over: bool,
                   overdue: bool, canceled: bool = False) -> tuple[tuple[str, ...], str]:
    """The state of each of ORDER_STEPS and one phrase for the whole order.

    `day_over`: the order's trade date has passed, so whatever was not filled never will be
    (orders are day orders). `overdue`: a fill is past its settlement date and still unsettled.
    `canceled`: the broker took a cancel of the rest (R-45, also the basket stop of R-103), so the rest will not fill
    either: nothing filled reads 취소 요청, a part filled goes on to settlement like a day that is over.
    """
    if canceled and outcome == "ACCEPTED" and filled == 0:
        return ("done", "done", "stop", "wait"), "취소 요청"
    day_over = day_over or canceled
    if outcome is None:        # intent stored, no answer recorded: the broker's order list has to be checked
        return ("done", "now", "wait", "wait"), "접수 기록 없음"
    if outcome != "ACCEPTED":
        return ("done", "stop", "wait", "wait"), "접수 거부"
    if filled == 0:
        return (("done", "done", "stop", "wait"), "미체결 종료") if day_over else (("done", "done", "now", "wait"), "체결 대기")
    if filled < qty and not day_over:
        return ("done", "done", "now", "wait"), "부분 체결"
    if settled >= filled:
        return ("done", "done", "done", "done"), "결제 완료"
    return ("done", "done", "done", "stop" if overdue else "now"), "결제 지연" if overdue else "결제 대기"


def _order_key(trade_date: dt.date, order_no: str) -> str:
    """What every execution id of one broker order starts with (`YYYYMMDD-주문번호-순번`)."""
    return f"{trade_date:%Y%m%d}-{order_no}"


def _settlement_facts(ledger: Ledger):
    """Executions by order, the day each one settled, and the ones still waiting, all from the replayed ledger."""
    from .ledger import ExecutionEvent, SettlementEvent
    fills: dict[str, list] = {}
    settled_on: dict[str, dt.date] = {}
    for e in ledger.events:
        if isinstance(e, ExecutionEvent):
            fills.setdefault(e.exec_id.rsplit("-", 1)[0], []).append(e)
        elif isinstance(e, SettlementEvent):
            settled_on[e.exec_id] = e.date
    pending = {x.exec_id: x.settle_date for x in ledger.pending_settlements()}
    return fills, settled_on, pending


def blotter_view(base: Dataset, ledger: Ledger, today: dt.date) -> Dataset:
    """The blotter with each order's progress: settled quantity, the four steps and one phrase (진행 상태).

    Settlement is read from the replayed ledger, the same one the cash screens use.
    """
    fills, settled_on, pending = _settlement_facts(ledger)
    rows = []
    for r in base.records():
        mine = fills.get(_order_key(r["trade_date"], r["order_no"]), []) if r["order_no"] else []
        settled = sum(e.qty for e in mine if e.exec_id in settled_on)
        overdue = any(pending.get(e.exec_id, today) < today for e in mine)
        steps, stage = order_progress(r["outcome"], r["qty"], r["filled_qty"], settled, r["trade_date"] < today, overdue,
                                      bool(r.get("cancel_requested")))
        rows.append((*r.values(), settled, list(steps), stage, request_label(r)))
    return Dataset((*base.columns, "settled_qty", "progress", "stage", "request"), tuple(rows))


def request_label(r: dict) -> str | None:
    """요청 번호를 화면에 쓰는 모양: 단건은 3, 바스켓의 줄은 3-2 (R-99 요청 번호는 주문일마다 1부터)."""
    if r.get("request_no") is None:
        return None
    return f"{r['request_no']}-{r['line_no']}" if r.get("order_type") == "BASKET" else str(r["request_no"])


@dataclass(frozen=True)
class OrderRequest:
    request: Dataset   # the request the order was sent for (one row, none if it came from no request)
    lines: Dataset     # every line of that request: what went, what the broker said, how much filled


def order_request(conn: psycopg.Connection, ledger: Ledger, client_id: str, today: dt.date,
                  account_id: str = DEFAULT_ACCOUNT) -> OrderRequest:
    """STP-1200 오른쪽 아래: 고른 주문이 나간 요청과 그 요청의 모든 줄 (C-21).

    바스켓은 줄마다 주문이 따로 나가요. 체결률은 요청 금액(수량 × 지정가) 가운데 체결된 금액이에요.
    나가지 않은 줄(바스켓 중단, 보내기 직전 검증)과 결과를 모르는 줄도 함께 보여요."""
    head = ("trade_date", "request_no", "order_type", "status", "line_count", "amount", "filled_amount", "fill_rate",
            "accepted_lines", "rejected_lines", "unknown_lines", "created_by", "approved_by", "last_reason")
    cols = ("line_no", "symbol", "instrument_name", "asset_type", "side", "qty", "limit_price", "amount", "send_outcome",
            "broker_answer", "order_no", "filled_qty", "filled_amount", "stage", "client_id", "reason")
    key = conn.execute("select s.trade_date, s.request_no from order_sends s join order_requests r"
                       " using (trade_date, request_no) where s.client_id = %s and r.account_id = %s",
                       (client_id, account_id)).fetchone()
    if key is None:
        return OrderRequest(Dataset(head, ()), Dataset(cols, ()))
    day, no = key
    blotter = {r["client_id"]: r for r in blotter_view(order_blotter(conn, day, account_id), ledger, today).records()}
    lines = []
    for ln in _q(conn, """
            select l.line_no, l.symbol, i.name as instrument_name, i.asset_type, l.side, l.qty, l.limit_price, l.amount,
                   l.send_outcome, l.ack_outcome, l.awaiting_ack, l.order_no, l.client_id,
                   coalesce(l.send_reason, case when l.ack_outcome = 'REJECTED' then l.ack_detail end) as reason
              from order_request_lines_v l join instruments i on i.symbol = l.symbol
             where l.trade_date = %s and l.request_no = %s order by l.line_no""", (day, no)).records():
        b = blotter.get(ln["client_id"]) or {}
        answer = "결과 미확인" if ln["awaiting_ack"] else {"ACCEPTED": "접수", "REJECTED": "거부"}.get(ln["ack_outcome"] or "", "")
        stage = b.get("stage") or ("전송 실패" if ln["send_outcome"] == "FAILED" else "보내기 전")
        lines.append((ln["line_no"], ln["symbol"], ln["instrument_name"], ln["asset_type"], ln["side"], ln["qty"], ln["limit_price"],
                      ln["amount"], ln["send_outcome"], answer, ln["order_no"], b.get("filled_qty", 0),
                      b.get("filled_amount") or 0, stage, ln["client_id"], ln["reason"]))
    q = _q(conn, """select trade_date, request_no, order_type, status, line_count, amount, accepted_lines,
                           rejected_lines, unknown_lines, created_by, approved_by, last_reason
                      from order_requests_v where trade_date = %s and request_no = %s""", (day, no)).records()[0]
    filled = sum(x[12] for x in lines)
    rate = round(Decimal(filled) * 100 / Decimal(q["amount"]), 2) if q["amount"] else None
    row = (q["trade_date"], q["request_no"], q["order_type"], q["status"], q["line_count"], q["amount"], filled, rate,
           q["accepted_lines"], q["rejected_lines"], q["unknown_lines"], q["created_by"], q["approved_by"],
           q["last_reason"])
    return OrderRequest(Dataset(head, (row,)), Dataset(cols, tuple(lines)))


@dataclass(frozen=True)
class OrderDetail:
    order: Dataset   # what was sent and what came back (one row)
    fills: Dataset   # each execution of the order with its settlement


def order_detail(conn: psycopg.Connection, ledger: Ledger, client_id: str, today: dt.date,
                 account_id: str = DEFAULT_ACCOUNT) -> OrderDetail:
    """주문 하나의 접수 내용과 체결별 결제: 체결일 → 결제 예정일 → 결제일.

    `ledger` is that account's ledger; an order of another account is not found here."""
    order = _q(conn, """
        select o.client_id, o.trade_date, o.limit_price, a.outcome, a.order_no, a.created_at as acked_at, a.detail,
               n.notices, n.max_booking_ms
          from oms_orders o
          left join oms_order_acks a using (client_id)
          left join lateral (select count(*) as notices, max((s.payload->>'booking_ms')::int) as max_booking_ms
                               from broker_snapshots s
                              where s.kind = 'FILL_NOTICE' and s.date = o.trade_date
                                and s.account_id = o.account_id
                                and s.payload->'notice'->>'order_no' = a.order_no) n on true
         where o.client_id = %s and o.account_id = %s""", (client_id, account_id))
    if not order.rows:
        raise KeyError(f"없는 주문이에요: {client_id}")
    o = order.records()[0]
    fills, settled_on, pending = _settlement_facts(ledger)
    rows = []
    for e in fills.get(_order_key(o["trade_date"], o["order_no"]), []) if o["order_no"] else []:
        res = ledger.execution_result(e.exec_id)
        done = settled_on.get(e.exec_id)
        state = "결제 완료" if done else "결제 지연" if pending.get(e.exec_id, today) < today else "결제 대기"
        rows.append((e.exec_id, e.trade_date, e.qty, e.price, res.gross, res.commission + res.tx_tax + res.rural_tax,
                     res.net, res.settle_date, done, state))
    return OrderDetail(order, Dataset(("exec_id", "trade_date", "qty", "price", "gross", "fees", "net", "settle_date",
                                       "settled_on", "settle_state"), tuple(rows)))


# ---------- STP-2200 순자산 ----------

def nav_series(ledger: Ledger, date_from: dt.date | None = None, date_to: dt.date | None = None) -> Dataset:
    """순자산 추이. NAV is derived, so it comes from the replayed ledger, not a table.
    `since_start` is the return since the books started (%), the NAV against 1,000.00: 좌수 and 기준가 are
    how that return is measured, so they ride along for the calculation but the screen does not show them."""
    from .ledger import INITIAL_NAV
    rows = tuple((r.date, r.cash, r.receivables, r.payables, r.market_value, r.net_assets,
                  _rate_pct(r.nav_per_1000 / INITIAL_NAV - 1), r.units, r.nav_per_1000)
                 for r in ledger.nav_history()
                 if (date_from is None or r.date >= date_from) and (date_to is None or r.date <= date_to))
    return Dataset(("date", "cash", "receivables", "payables", "market_value", "net_assets", "since_start",
                    "units", "nav_per_1000"), rows)


# ---------- STP-2210 순자산 이력 (날짜별 순자산과 변동 상세) ----------

# What an account's movement does to net assets: equity put in or taken out, income, expense.
# Assets and liabilities are what net assets is made of, so they explain nothing here.
MOVE_KIND = {"3": "입출금", "4": "수익", "5": "비용"}
# 계정과목표 v2: tax withheld is 선납세금 (1040), an asset of the company but not of the brokerage account, so
# it leaves net assets (R-60) the way an expense did in v1, and explains that part of the change.
PREPAID_MOVE = "선납세금"


def _move_kind(account) -> str | None:
    from .accounting import Account
    return PREPAID_MOVE if account is Account.PREPAID_TAX else MOVE_KIND.get(account.code[0])


@dataclass(frozen=True)
class NavChange:
    date: dt.date
    prev_net_assets: int
    net_assets: int
    moves: tuple[tuple[str, str, str, int], ...]   # (구분, 계정코드, 계정명, 순자산에 준 영향)
    units: int = 0
    nav_per_1000: object = None                    # Decimal, as the NAV screen shows it
    prev_nav_per_1000: object = None               # None on the first day
    struck: int = 1                                # how many times the day's NAV was recorded

    @property
    def nav_change(self):
        return None if self.prev_nav_per_1000 is None else self.nav_per_1000 - self.prev_nav_per_1000

    @property
    def change(self) -> int:
        return self.net_assets - self.prev_net_assets

    @property
    def explained(self) -> int:
        return sum(m[3] for m in self.moves)

    @property
    def unexplained(self) -> int:
        return self.change - self.explained


def nav_changes(ledger: Ledger) -> list[NavChange]:
    """Each NAV day's change in net assets against what the journal booked since the day before.

    Net assets is counted from what is held (예수금 + 미수 - 미지급 + 보유수량 × 종가, R-60); the journal
    says why it moved (본사 자금 대체, 수익, 비용 accounts, and 선납세금 that left the account). The two are worked out separately, so their
    difference is a check: it is 0 when every won of the change has an entry behind it.
    A day struck more than once counts once, at its last NAV."""
    days: dict[dt.date, tuple] = {}
    for row, entries in ledger.nav_steps():
        _, before, struck = days.get(row.date, (None, [], 0))
        days[row.date] = (row, before + list(entries), struck + 1)
    out, prev, prev_nav = [], 0, None
    for date, (row, entries, struck) in days.items():
        net = row.net_assets
        effect: dict = {}
        for e in entries:
            for ln in e.lines:
                if _move_kind(ln.account):
                    effect[ln.account] = effect.get(ln.account, 0) + ln.credit - ln.debit
        moves = tuple((_move_kind(a), a.code, a.value[1], v)
                      for a, v in sorted(effect.items(), key=lambda kv: kv[0].code) if v)
        out.append(NavChange(date, prev, net, moves, row.units, row.nav_per_1000, prev_nav, struck))
        prev, prev_nav = net, row.nav_per_1000
    return out


def nav_change_days(ledger: Ledger, date_from: dt.date | None = None, date_to: dt.date | None = None) -> Dataset:
    """기준가 이력, newest first: the day's NAV record (기준가, 전일 대비, 순자산, 좌수, 산출 횟수) and whether
    the journal explains the change in net assets (분개로 설명된 변동, 설명되지 않은 차이)."""
    rows = tuple((c.date, c.nav_per_1000, c.nav_change, c.net_assets, c.units, c.struck, c.change, c.explained,
                  c.unexplained, RESULT_TEXT[c.unexplained == 0])
                 for c in reversed(nav_changes(ledger))
                 if (date_from is None or c.date >= date_from) and (date_to is None or c.date <= date_to))
    return Dataset(("date", "nav_per_1000", "nav_change", "net_assets", "units", "struck", "change", "explained",
                    "unexplained", "result"), rows)


def nav_change_bridge(ledger: Ledger, date: dt.date) -> Dataset:
    """One day's change as a bridge read top to bottom: 전일 순자산, each account that moved it,
    what no entry explains, 당일 순자산. `running` is net assets so far. It reaches the day's net assets by
    construction, so the check is the 설명되지 않은 차이 row being 0.
    KeyError when no NAV was struck that day."""
    c = next((c for c in nav_changes(ledger) if c.date == date), None)
    if c is None:
        raise KeyError(f"{date} 순자산이 없어요")
    rows, running = [("전일 순자산", None, None, None, c.prev_net_assets)], c.prev_net_assets
    for kind, code, name, amount in c.moves:
        running += amount
        rows.append((kind, code, name, amount, running))
    running += c.unexplained
    rows.append(("설명되지 않은 차이", None, None, c.unexplained, running))
    rows.append(("당일 순자산", None, None, None, c.net_assets))
    return Dataset(("kind", "code", "name", "amount", "running"), tuple(rows))


# ---------- STP-2300 시세 추이 ----------

def _rate_pct(rate) -> float | None:
    """0.0123 -> 1.23 (a percentage with two places, for a column that is coloured by its sign)."""
    return None if rate is None else float(round(rate * 100, 2)) + 0.0   # + 0.0: -0.001% shows as 0.00, not -0.00


def price_trend_symbols(ledger: Ledger, date_from: dt.date | None = None, date_to: dt.date | None = None) -> Dataset:
    """종목별 기간 시세: one row for every symbol the books took a close for in the period.

    기간 등락 is the last close against the close before the period (the first close of the period when
    there is none before it), so a one-day period reads as that day against the day before. `trend` is the
    period's closes, oldest first. `level` is the worst result of the period's checks on the closes themselves
    (pricecheck: tick grid, valuation and NAV at the same close, the price limit): whether a close can be a
    close, not why the price moved. The period is carried on each row for the detail to use. The worst level
    comes first (확인 필요, then 주의, then 정상), by symbol within a level, so a warning is not lost among a hundred."""
    from decimal import Decimal

    from .pricecheck import _RANK, price_checks, worst
    by_symbol: dict[str, list] = {}
    for c in price_checks(ledger, date_from=date_from, date_to=date_to):
        by_symbol.setdefault(c.symbol, []).append(c)
    rows = []
    for symbol, mine in sorted(by_symbol.items()):
        inst = ledger.instruments.get(symbol)
        base = mine[0].prev_close or mine[0].close
        closes = [c.close for c in mine]
        rows.append((symbol, inst.name if inst else None, inst.asset_type.value if inst else None, len(mine), base,
                     closes[-1], mine[-1].date, _rate_pct(Decimal(closes[-1]) / base - 1) if base > 0 else None,
                     max(closes), min(closes), closes, worst(c.level for c in mine), date_from, date_to))
    rows.sort(key=lambda r: -_RANK[r[11]])   # stable: by symbol within a level
    return Dataset(("symbol", "instrument_name", "asset_type", "days", "base_close", "last_close", "last_date",
                    "change", "high", "low", "trend", "level", "date_from", "date_to"), tuple(rows))


def price_trend_rows(ledger: Ledger, symbol: str, date_from: dt.date | None = None,
                     date_to: dt.date | None = None) -> Dataset:
    """One symbol's closes over the period, newest first: each against the close before it and the day's
    executions, with what the checks on the close said."""
    from .pricecheck import price_checks
    mine = [c for c in price_checks(ledger, date_from=date_from, date_to=date_to) if c.symbol == symbol]
    return Dataset(("date", "close", "prev_close", "diff", "change", "exec_gap", "level", "reasons"),
                   tuple((c.date, c.close, c.prev_close, c.close - c.prev_close if c.prev_close else None,
                          _rate_pct(c.change), _rate_pct(c.exec_gap), c.level, " · ".join(c.reasons))
                         for c in reversed(mine)))


# ---------- STP-2400 마감 점검 ----------

def _close_board(conn: psycopg.Connection, calendar, fees, today: dt.date,
                 account_id: str = DEFAULT_ACCOUNT, date_from: dt.date | None = None,
                 date_to: dt.date | None = None) -> dict:
    """Every business day's steps for one account (closeboard.board), or the days of a period. The books are
    replayed here and not taken from `load_books`, which refuses books that fail verification: the board is
    where that failure has to show. 원장 내부 대사 counts the checks of the whole database and of this account."""
    from . import closeboard as cb
    from .ops import load_instruments, recon_days
    from .store.integrity import integrity_report
    from .store.integrity_view import replay
    instruments = load_instruments(conn)
    replayed: dict = {}      # the report replays every account once; this account's replay is the board's ledger
    checks = [c for c in integrity_report(conn, calendar, fees, instruments, ledgers=replayed)
              if c.account in ("", account_id)]
    orders: dict[dt.date, list] = {}
    for day, qty, outcome, order_no in conn.execute(
            "select o.trade_date, o.qty, a.outcome, a.order_no from oms_orders o"
            " left join oms_order_acks a using (client_id) where o.account_id = %s order by o.created_at",
            (account_id,)):
        orders.setdefault(day, []).append((qty, outcome, order_no))
    steps = cb.load_steps(conn)
    outside = cb.Outside(orders, recon_days(conn, account_id=account_id), len(checks),
                         sum(not c.ok for c in checks), _dividend_days(conn, account_id), _erp_days(conn, account_id))
    try:
        ledger = replayed.get(account_id) or replay(conn, calendar, fees, instruments, account_id)
    except Exception:       # events the rules reject: no day can be read, the one thing to show is that
        return {today: [cb.integrity_step(outside, steps)]}
    kinds = {instruments[s].asset_type.value for s in _symbols_had(ledger) if s in instruments}
    from dataclasses import replace
    return cb.board(ledger, calendar, today, replace(outside, asset_types=frozenset(kinds),
                                                      books=_book_facts(conn, ledger, account_id)), steps,
                    date_from, date_to)


def _book_facts(conn: psycopg.Connection, ledger, account_id: str):
    """배분 계좌의 장부 배분 단계 사실 (R-120), 배분 계좌가 아니면 None."""
    from . import closeboard as cb
    if not conn.execute("select to_regclass('unallocated_executions') is not null").fetchone()[0]:
        return None
    from .allocation import book_ledger, book_tie, fixes, uses_allocation
    if not uses_allocation(conn, account_id):
        return None
    pending: dict = {}
    assigned: dict = {}
    for day, done, n in conn.execute(
            "select u.trade_date, exists (select 1 from execution_allocations a where a.account_id = u.account_id"
            " and a.exec_id = u.exec_id), count(*) from unallocated_executions u where u.account_id = %s"
            " group by 1, 2", (account_id,)):
        (assigned if done else pending)[day] = n
    waiting: dict = {}
    for f in fixes(conn, account_id, status="PENDING"):
        waiting[f.trade_date] = waiting.get(f.trade_date, 0) + 1
    ties = book_tie(ledger, book_ledger(conn, ledger, account_id))
    return cb.BookFacts(pending, assigned, tuple(t.symbol for t in ties if not t.ok), len(ties), waiting)


def _dividend_days(conn: psycopg.Connection, account_id: str) -> list:
    """(accrued_on, pay_date, paid_on, status) of the account's dividends, for the 배당 step."""
    if not conn.execute("select to_regclass('dividends_v') is not null").fetchone()[0]:
        return []
    return conn.execute("select d.accrued_on, a.pay_date, d.paid_on, d.status from dividends_v d"
                        " join corporate_actions_v a using (action_id) where d.account_id = %s",
                        (account_id,)).fetchall()


def _erp_days(conn: psycopg.Connection, account_id: str) -> frozenset:
    """Days of the account that an ERP export not voided holds (R-104), for the ERP 전송 step."""
    if not conn.execute("select to_regclass('erp_export_docs') is not null").fetchone()[0]:
        return frozenset()
    return frozenset(d for (d,) in conn.execute(
        "select distinct d.doc_date from erp_export_docs d where d.account_id = %s"
        " and not exists (select 1 from erp_export_voids v where v.export_id = d.export_id)", (account_id,)))


def _symbols_had(ledger: Ledger) -> set[str]:
    """Every stock the account has traded or held."""
    from .ledger import ExecutionEvent, OpeningPositionEvent
    return {e.symbol for e in ledger.events if isinstance(e, (ExecutionEvent, OpeningPositionEvent))}


def close_days(conn: psycopg.Connection, calendar, fees, today: dt.date, date_from: dt.date | None = None,
               date_to: dt.date | None = None, account_id: str = DEFAULT_ACCOUNT) -> Dataset:
    """영업일 목록, newest first: how many of the day's steps are finished and whether anything needs a decision."""
    from . import closeboard as cb
    rows = [(day, cb.finished(steps), cb.required(steps), cb.needing(steps), cb.day_state(steps), cb.optional_left(steps))
            for day, steps in _close_board(conn, calendar, fees, today, account_id, date_from, date_to).items()
            if (date_from is None or day >= date_from) and (date_to is None or day <= date_to)]
    return Dataset(("date", "done", "steps", "attention", "state", "optional"), tuple(rows))


def close_day_steps(conn: psycopg.Connection, calendar, fees, today: dt.date, date: dt.date,
                    account_id: str = DEFAULT_ACCOUNT) -> list:
    """One day's closeboard.Step list (what `close-check` keeps). KeyError for a day not on the board."""
    days = _close_board(conn, calendar, fees, today, account_id, date, date)
    if date not in days:
        raise KeyError(f"{date}은 영업일이 아니거나 원장을 시작하기 전이에요")
    return days[date]


def close_steps(conn: psycopg.Connection, calendar, fees, today: dt.date, date: dt.date,
                account_id: str = DEFAULT_ACCOUNT) -> Dataset:
    """One day's steps in the order `daily` does them, each with its state, what it found and the screen
    that shows the detail."""
    days = _close_board(conn, calendar, fees, today, account_id, date, date)
    if date not in days:
        raise KeyError(f"{date}은 영업일이 아니거나 원장을 시작하기 전이에요")
    return Dataset(("no", "step", "kind", "state", "detail", "screen", "date"),
                   tuple((s.no, s.name, "필수" if s.required else "선택", s.state, s.detail, s.screen, date)
                         for s in days[date]))


# ---------- STP-6100 수익률 ----------
# The book's return is the return of its NAV per 1000 units (R-67). Money put in or taken out buys or
# redeems units at the NAV before it (R-61), so it moves net assets but not the NAV: the NAV's change is
# the return on what was invested, the time-weighted return, with no cash-flow arithmetic of its own.
# 손익 is the same day in won: the change in net assets less what was put in or taken out.

@dataclass(frozen=True)
class ReturnDay:
    date: dt.date
    base_nav: object      # Decimal: the NAV before this day (1,000.00 before the first)
    nav: object           # Decimal: the day's NAV
    net_assets: int
    flows: int            # 입출금 booked since the NAV before
    profit: int           # change in net assets less flows

    @property
    def day_return(self):
        return self.nav / self.base_nav - 1


def return_days(ledger: Ledger) -> list[ReturnDay]:
    """Every NAV day (a day struck twice counts once, at its last NAV) with what it returned."""
    from .ledger import INITIAL_NAV
    out = []
    for c in nav_changes(ledger):
        flows = sum(m[3] for m in c.moves if m[0] == "입출금")
        base = INITIAL_NAV if c.prev_nav_per_1000 is None else c.prev_nav_per_1000
        out.append(ReturnDay(c.date, base, c.nav_per_1000, c.net_assets, flows, c.change - flows))
    return out


def _period_days(days: list[ReturnDay], date_from: dt.date | None, date_to: dt.date | None) -> list[ReturnDay]:
    return [d for d in days if (date_from is None or d.date >= date_from) and (date_to is None or d.date <= date_to)]


def _return(base, end) -> float | None:
    return _rate_pct(end / base - 1) if base else None


def _month_back(day: dt.date) -> dt.date:
    """The same day a month earlier (the month's last day when it is shorter): 03-31 -> 02-28."""
    import calendar as cal
    y, m = (day.year, day.month - 1) if day.month > 1 else (day.year - 1, 12)
    return dt.date(y, m, min(day.day, cal.monthrange(y, m)[1]))


def return_periods(ledger: Ledger) -> dict:
    """기간 수익률 to the last NAV: 설정 이후, 연초 이후, 최근 1개월. Each is the last NAV against the NAV
    just before the period starts (1,000.00 when the books start inside it). Percentages with two places;
    {} before the first NAV. The return of a period asked for is the newest month's 누적 (return_months)."""
    days = return_days(ledger)
    if not days:
        return {}
    last = days[-1]

    def after(start: dt.date) -> float | None:      # from the NAV on or before `start` to the last NAV
        inside = [d for d in days if d.date > start]
        return _return(inside[0].base_nav, last.nav) if inside else 0.0

    return {"last_date": last.date, "since_start": _return(days[0].base_nav, last.nav),
            "year_to_date": after(dt.date(last.date.year - 1, 12, 31)), "one_month": after(_month_back(last.date))}


def return_months(ledger: Ledger, date_from: dt.date | None = None, date_to: dt.date | None = None) -> Dataset:
    """월별 수익률, newest first. A month's return is its last NAV against the NAV before the month (the
    month-end before it); 누적 runs from the start of the period (from the first NAV when none is asked).
    손익 and 입출금 are the month's won. `trend` is the month's NAVs, oldest first."""
    days = _period_days(return_days(ledger), date_from, date_to)
    months: dict[str, list[ReturnDay]] = {}
    for d in days:
        months.setdefault(f"{d.date:%Y-%m}", []).append(d)
    start = days[0].base_nav if days else None
    rows = tuple((month, ds[0].date, ds[-1].date, len(ds), ds[0].base_nav, ds[-1].nav,
                  _return(ds[0].base_nav, ds[-1].nav), _return(start, ds[-1].nav), sum(d.flows for d in ds),
                  sum(d.profit for d in ds), ds[-1].net_assets, [float(d.nav) for d in ds], date_from, date_to)
                 for month, ds in reversed(months.items()))
    return Dataset(("month", "first_date", "last_date", "days", "base_nav", "end_nav", "month_return",
                    "cum_return", "flows", "profit", "net_assets", "trend", "date_from", "date_to"), rows)


def return_month_days(ledger: Ledger, month: str, date_from: dt.date | None = None,
                      date_to: dt.date | None = None) -> Dataset:
    """One month's NAV days, newest first: the day's return, the month's return so far, and the won.
    ValueError when `month` is not YYYY-MM."""
    try:
        first = dt.datetime.strptime(month, "%Y-%m").date()
    except (TypeError, ValueError):
        raise ValueError(f"월은 YYYY-MM으로 적어 주세요: {month}") from None
    days = [d for d in _period_days(return_days(ledger), date_from, date_to)
            if (d.date.year, d.date.month) == (first.year, first.month)]
    base = days[0].base_nav if days else None
    return Dataset(("date", "nav_per_1000", "day_return", "month_to_date", "net_assets", "flows", "profit"),
                   tuple((d.date, d.nav, _rate_pct(d.day_return), _return(base, d.nav), d.net_assets, d.flows,
                          d.profit) for d in reversed(days)))


# ---------- STP-1100 잔고 (IBOR) ----------

def holdings(conn: psycopg.Connection, day: dt.date | None = None, account_id: str = DEFAULT_ACCOUNT) -> Dataset:
    """One account's 종목별 보유: 수량, 장부금액, 오늘 체결 수량, 마지막 변동 시각."""
    return _q(conn, """
        select p.symbol, i.name as instrument_name, i.asset_type, p.qty, p.book_cost,
               coalesce(t.today_qty, 0) as today_qty, t.last_change
          from positions_v p
          join instruments i on i.symbol = p.symbol
          left join (select x.symbol, sum(x.qty_delta) filter (where x.trade_date = %(d)s) as today_qty,
                            max(e.recorded_at) as last_change
                       from position_ledger x join ledger_events e on e.seq = x.event_seq
                      where x.account_id = %(a)s
                      group by x.symbol) t on t.symbol = p.symbol   -- 계좌의 보유 원장을 한 번만 읽어요 (종목마다 읽지 않고)
         where p.account_id = %(a)s and p.qty <> 0
         order by p.book_cost desc""", {"d": day or dt.date.today(), "a": account_id})


def close_trends(ledger: Ledger, days: int = 20) -> dict[str, list[int]]:
    """종목별 최근 종가, 오래된 날부터 최대 days개. 기준가·재평가 이벤트가 남긴 값만 써요 (하루에 마지막 값)."""
    from .ledger import NavEvent, RevaluationEvent
    by_date: dict[dt.date, dict[str, int]] = {}
    for ev in ledger.events:
        if isinstance(ev, (NavEvent, RevaluationEvent)):
            by_date.setdefault(ev.date, {}).update(dict(ev.closes))
    out: dict[str, list[int]] = {}
    for day in sorted(by_date)[-days:]:
        for symbol, price in by_date[day].items():
            out.setdefault(symbol, []).append(price)
    return out


def holdings_view(base: Dataset, ledger: Ledger, quotes=None, now: dt.datetime | None = None,
                  listing=None) -> Dataset:
    """보유에 평가 가격, 평가금액, 평가손익, 비중을 붙여요 (IBOR, R-68).

    평가 가격은 원장이 아는 가장 최근 종가와 오늘 `run`이 받은 현재가(`quotes`) 가운데 더 늦은 것이에요.
    오늘 처음 산 종목처럼 둘 다 없으면 종목 마스터의 기준가(전일 종가)로 평가하고 `마스터 기준가`로 적어요(`listing`).
    마스터에도 없으면 추측하지 않고 비워 둬요. 비중은 평가금액 ÷ 평가금액 합계예요."""
    from .quotes import change_pct, marks, prev_close, with_master
    cost = base.columns.index("book_cost")
    symbol = base.columns.index("symbol")
    qty = base.columns.index("qty")
    now = now or dt.datetime.now()
    close_day, closes = last_closes(ledger)
    prices = with_master(marks(close_day, closes, quotes or {}, now), [r[symbol] for r in base.rows], listing)

    def moved(sym, m):
        """전일 대비 (R-121): 현재가로 평가할 때만. 종가·마스터 기준가로 평가하면 오늘 움직임을 몰라요."""
        if m is None or m.source != "현재가":
            return None
        ref, _ = prev_close(closes, close_day, listing, now.date(), sym)
        return change_pct(m.price, ref) if ref else None

    def valued(r) -> tuple:
        m = prices.get(r[symbol])
        if m is None:
            return None, None, None, None, None
        value = r[qty] * m.price
        pnl = value - r[cost]
        return m.price, _mark_time(m), value, pnl, f"{float(pnl) / float(r[cost]) * 100 + 0.0:+.2f}%" if r[cost] else None

    extra = [valued(r) for r in base.rows]
    total = sum(x[2] for x in extra if x[2] is not None)
    rows = tuple((*r, *x, round(x[2] / total, 4) if total and x[2] is not None else None,
                  moved(r[symbol], prices.get(r[symbol])))
                 for r, x in zip(base.rows, extra))
    return Dataset((*base.columns, "price", "price_at", "market_value", "unrealized_pnl", "pnl_rate", "weight",
                    "day_change"), rows)


ASSET_TYPE_NAMES = {"STOCK": "주식", "ETF": "ETF", "ETN": "ETN"}


def holdings_mix(view: Dataset) -> Dataset:
    """자산 유형별 보유: 종목 수, 평가금액, 비중, 평가손익. 평가 가격이 없는 종목은 장부금액으로 셈에 넣지 않고 수만 세요."""
    rows = view.records()
    total = sum(r["market_value"] or 0 for r in rows)
    out = []
    for t in sorted({r["asset_type"] for r in rows}, key=lambda t: (t != "STOCK", t)):
        mine = [r for r in rows if r["asset_type"] == t]
        value = sum(r["market_value"] or 0 for r in mine)
        out.append((ASSET_TYPE_NAMES.get(t, t), len(mine), value, round(value / total, 4) if total else None,
                    sum(r["unrealized_pnl"] or 0 for r in mine)))
    return Dataset(("asset_type_name", "count", "market_value", "weight", "unrealized_pnl"), tuple(out))


def _mark_time(m) -> str:
    """가격 칸 아래에 적는 말: 현재가는 받은 시각, 종가는 그 날짜."""
    if m.source == "현재가":
        return f"{m.as_of:%H:%M}" + (" 갱신 멈춤" if m.stale else "")
    if m.source != "종가":
        return f"{m.source} {m.as_of:%m-%d}"
    return f"종가 {m.as_of:%m-%d}"


def valuation_basis(ledger: Ledger, symbols, quotes=None, now: dt.datetime | None = None, listing=None) -> str:
    """그리드 머리의 "평가 기준": 보유 종목에 쓴 가격 가운데 가장 오래된 쪽 (섞이면 칸 아래 시각으로 구분).
    마스터 기준가로 평가한 종목이 있으면 그 수를 덧붙여요."""
    from .quotes import MASTER, marks, with_master
    prices = with_master(marks(*last_closes(ledger), quotes or {}, now or dt.datetime.now()), symbols, listing)
    master = sum(1 for s in symbols if s in prices and prices[s].source == MASTER)
    tail = f" · {master}종목은 마스터 기준가" if master else ""
    used = [prices[s] for s in symbols if s in prices and prices[s].source != MASTER]
    if not used:
        return f"마스터 기준가 {next(prices[s] for s in symbols if s in prices).as_of:%m-%d}" if master else "가격 없음"
    closes = [m for m in used if m.source == "종가"]
    if closes:
        return f"종가 {min(m.as_of for m in closes):%m-%d}" + tail
    oldest = min(m.as_of for m in used)
    return f"현재가 {oldest:%H:%M}" + (" · 갱신 멈춤" if any(m.stale for m in used) else "") + tail


def cash_summary(ledger: Ledger, open_orders) -> Dataset:
    """예수금 D+0, 결제 후 예수금, 미체결 매수 예약, 주문가능금액 (R-37과 같은 계산)."""
    from .capacity import pending_buy_value
    reserved, unpriced = pending_buy_value(open_orders, {})
    projected = ledger.projected_cash()
    return Dataset(("cash_d0", "projected_cash", "pending_buy_value", "unpriced_buy_orders", "available_cash"),
                   ((ledger.cash_balance(), projected, reserved, unpriced, projected - reserved),))




# ---------- STP-1300 주문가능 조회 ----------



def last_closes(ledger: Ledger) -> tuple[dt.date | None, dict[str, int]]:
    """The most recent closing prices the ledger knows (NavEvent/RevaluationEvent). Live quotes: quotes.marks."""
    from .ledger import NavEvent, RevaluationEvent
    for ev in reversed(ledger.events):
        if isinstance(ev, (NavEvent, RevaluationEvent)):
            return ev.date, dict(ev.closes)
    return None, {}


MASTER_PRICE = "마스터 기준가"


def ref_price(books, symbol: str, closes: dict[str, int], close_day: dt.date | None):
    """R-115: 기준 단가 = 원장의 최근 종가, 원장에 종가가 없으면(보유하지 않은 종목) 종목 마스터의 기준가.
    Returns (price, source, date) or (None, None, None)."""
    if symbol in closes:
        return closes[symbol], "최근 종가", close_day
    base = books.listing.base_price(symbol)
    if base is not None:
        return base, MASTER_PRICE, books.listing.day
    return None, None, None


def listed_symbols(books) -> Dataset:
    """종목 찾기 (시장 전체, R-115): 원장에 있는 종목과, 원장에 없지만 종목 마스터에 있는 주권·ETF.
    주문가능 판단과 바스켓처럼 보유하지 않은 종목도 고를 수 있어야 하는 칸에서 써요."""
    from .master import GROUP_ASSET
    lst = books.listing
    rows = [(s, i.name, i.market.value, i.asset_type.value, lst.base_price(s), "원장",
             "거래정지" if lst.halted(s) else "") for s, i in books.instruments.items()]
    rows += [(s, r.name, r.market.value, GROUP_ASSET[r.group].value, lst.base_price(s), f"종목 마스터 {lst.day}",
              "거래정지" if r.halted else "")
             for s, r in lst.rows.items() if s not in books.instruments and r.group in GROUP_ASSET]
    return Dataset(("symbol", "instrument_name", "market", "asset_type", "base_price", "found_in", "note"),
                   tuple(sorted(rows)))


def capacity_by_symbol(books, day: dt.date) -> Dataset:
    """종목별 주문가능: 최근 종가(없으면 마스터 기준가, R-115) 기준 최대 매수수량과 매도가능수량 (R-37과 같은 계산)."""
    from .capacity import capacities
    from .ops import stored_open_orders
    close_day, closes = last_closes(books.ledger)
    # 오늘의 미체결 주문과 계좌 공통 값(예수금, 결제 예정, 미체결 매수 예약)은 한 번만 읽고 계산해요.
    # 종목마다 다시 하면 종목 수 × (주문 수 + 결제 건수)가 돼요.
    priced = []
    for sym, inst in sorted(books.instruments.items()):
        price, source, price_day = ref_price(books, sym, closes, close_day)
        if price is not None:
            priced.append((sym, inst, price, source, price_day))
    caps = capacities(books.ledger, stored_open_orders(books, day), [(p[0], p[2]) for p in priced], ref_prices=closes)
    rows = []
    for (sym, inst, price, source, price_day), cap in zip(priced, caps):
        rows.append((sym, inst.name, price, source, price_day, cap.available_cash, cap.max_buy_qty, cap.held_qty,
                     cap.pending_sell_qty, cap.sellable_qty, inst.asset_type.value))
    return Dataset(("symbol", "instrument_name", "ref_price", "ref_source", "price_date", "available_cash",
                    "max_buy_qty", "held_qty", "pending_sell_qty", "sellable_qty", "asset_type"), tuple(rows))


def order_check(books, day: dt.date, symbol: str, side: str, qty: int, limit_price: int | None,
                halted: bool = False) -> Dataset:
    """주문 입력 하나에 대한 주문가능 판단: 화면은 입력할 때마다 이걸 부르고, 주문 검증(session.submit)과 같은 check를 써요."""
    from .capacity import check
    from .ledger import Side
    from .ops import order_capacity
    from .risk import RiskLimits
    from .master import NotTradable
    inst = books.instruments.get(symbol)
    if inst is None:   # R-115: 원장에 아직 없는 종목은 종목 마스터에서 (주문할 때 원장에 들어가요)
        try:
            inst = books.listing.instrument(symbol)
        except NotTradable as e:
            raise KeyError(str(e)) from e
    close_day, closes = last_closes(books.ledger)
    price, source, _ = ref_price(books, symbol, closes, close_day)
    ref = limit_price or price
    s = Side(side)
    columns = ("symbol", "instrument_name", "side", "qty", "ref_price", "ref_source", "order_value",
               "required_cash", "cash_d0", "projected_cash", "pending_buy_value", "available_cash",
               "max_buy_qty", "held_qty", "pending_sell_qty", "sellable_qty", "ok", "reason", "reason_text")
    if ref is None:
        return Dataset(columns, ((symbol, inst.name, side, qty, None, None, None, None, None, None, None, None,
                                  None, None, None, None, False, "NO_PRICE", REASON_TEXT["NO_PRICE"]),))
    cap = order_capacity(books, day, symbol, ref, closes)
    reason = check(cap, s, qty, halted=halted, limit_price=limit_price, asset_type=inst.asset_type,
                   business_day=books.ledger.calendar.is_business_day(day),
                   account_open=books.status == "OPEN").reason
    if not reason and books.listing.halted(symbol):
        reason = "SYMBOL_HALTED"
    value = qty * ref
    required = int(value * (1 + RiskLimits().cash_buffer_rate)) if s is Side.BUY else 0
    return Dataset(columns, ((symbol, inst.name, side, qty, ref, "지정가" if limit_price else source, value,
                              required, cap.cash_d0, cap.projected_cash, cap.pending_buy_value, cap.available_cash,
                              cap.max_buy_qty, cap.held_qty, cap.pending_sell_qty, cap.sellable_qty,
                              reason == "", reason, REASON_TEXT.get(reason, reason)),))

# ---------- STP-4400 계좌 목록 · STP-1400 법인별 보유 (조회 전용) ----------

def account_list(conn: psycopg.Connection) -> Dataset:
    """Every account as it is registered: its company, current status, broker, environment and opening day.

    Reference data only: what an account holds is on the account's own screens (STP-3400, STP-1100, STP-1400).
    The account number and the keys are not in the database; `credential_ref` is only
    the name of the environment variables the owner's PC keeps them in."""
    return _q(conn, """
        select t.account_id, t.alias, t.company_id, c.alias as company_alias, t.broker, t.env,
               t.account_type, s.status, s.effective_from as status_from, t.opened_on, t.credential_ref
          from trading_accounts t
          left join companies c on c.company_id = t.company_id
          join account_status_v s using (account_id)
         order by t.company_id, t.account_id""")


def account_status_history(conn: psycopg.Connection, account_id: str) -> Dataset:
    """One account's status rows, newest first (a change is a new row, never an update)."""
    return _q(conn, "select id, status, effective_from, reason, created_at from account_status_history"
                    " where account_id = %s order by effective_from desc, id desc", (account_id,))


def company_positions(conn: psycopg.Connection, company_id: str | None = None) -> Dataset:
    """법인별 보유 합산: one company's accounts added up per symbol (`company_positions_v`).

    With `company_id` only that company's rows (the detail under a company row)."""
    return _q(conn, """
        select v.company_id, c.alias as company_alias, v.symbol, i.name as instrument_name, v.qty, v.book_cost,
               coalesce(n.accounts, 0) as accounts,
               i.asset_type
          from company_positions_v v
          join companies c using (company_id)
          join instruments i using (symbol)
          left join (select t.company_id, p.symbol, count(distinct p.account_id) as accounts
                       from positions_v p join trading_accounts t using (account_id)
                      group by t.company_id, p.symbol) n    -- 보유 뷰를 한 번만 읽어요 (줄마다 다시 읽지 않고)
                 on n.company_id = v.company_id and n.symbol = v.symbol
         where (%(c)s::text is null or v.company_id = %(c)s)
         order by v.company_id, v.book_cost desc, v.symbol""", {"c": company_id})


def company_list(conn: psycopg.Connection) -> Dataset:
    """법인 목록: every company with its legal name and ERP company code today, the number of accounts and what they
    add up to. A company without 법인 정보 yet has no legal name; the screens then show its alias."""
    return _q(conn, """
        select c.company_id, c.alias, pr.legal_name, pr.fiscal_end_month,
               (select e.erp_company_code from company_erp_codes e
                 where e.company_id = c.company_id and e.effective_from <= current_date
                 order by e.effective_from desc, e.id desc limit 1) as erp_company_code,
               count(t.account_id) as accounts,
               coalesce(sum((select balance from cash_balance_v b where b.account_id = t.account_id)), 0) as cash_d0,
               coalesce(sum((select sum(p.book_cost) from positions_v p where p.account_id = t.account_id)), 0) as book_cost
          from companies c left join trading_accounts t using (company_id)
          left join lateral (select p.legal_name, p.fiscal_end_month from company_profiles p
                              where p.company_id = c.company_id and p.effective_from <= current_date
                              order by p.effective_from desc, p.id desc limit 1) pr on true
         group by c.company_id, c.alias, pr.legal_name, pr.fiscal_end_month
         order by c.company_id""")


def company_profiles(conn: psycopg.Connection, company_id: str) -> Dataset:
    """One company's 법인 정보, newest first (a change is a new row holding the whole profile)."""
    return _q(conn, "select id, legal_name, regexp_replace(biz_reg_no, '^(...)(..)(.....)$', '\\1-\\2-\\3') as biz_reg_no,"
                    " fiscal_end_month, effective_from, reason, created_at"
                    " from company_profiles where company_id = %s order by effective_from desc, id desc",
              (company_id,))


# ---------- STP-4420 매핑 관리 (R-125, 12/5 사용자): 법인 | 전체 계좌 | 매핑 계좌, 계좌 | 전체 장부 | 매핑 장부 ----------

def mapping_accounts(conn: psycopg.Connection, company_id: str) -> Dataset:
    """전체 계좌: 모든 계좌와 지금 매핑된 법인, 거래 여부(거래가 있으면 법인을 바꾸지 못해요). 고른 법인에 이미 매핑된 계좌는
    매핑 여부 Y예요. can_pick: 화살표(→)로 고른 법인에 넣을 수 있는 계좌 (거래 없음, 해지 아님, 아직 이 법인 아님)."""
    return _q(conn, """
        select t.account_id, t.alias, s.status, t.company_id as now_company_id,
               coalesce(c.alias, '없음') as now_company_alias,
               case when t.company_id = %s then 'Y' else 'N' end as here,
               case when ministp_account_traded(t.account_id) then 'Y' else 'N' end as traded,
               not ministp_account_traded(t.account_id) and s.status <> 'CLOSED'
                   and t.company_id is distinct from %s as can_pick
          from trading_accounts t join account_status_v s using (account_id)
          left join companies c on c.company_id = t.company_id
         order by t.account_id""", (company_id, company_id))


def mapped_accounts(conn: psycopg.Connection, company_id: str) -> Dataset:
    """매핑 계좌: 법인 하나에 매핑된 계좌와 배분 여부, 매핑된 장부 수, 거래 여부. can_pick: 화살표(←)로 뺄 수 있는 계좌."""
    return _q(conn, """
        select t.account_id, t.alias, s.status,
               case when ministp_account_uses_books(t.account_id) then 'Y' else 'N' end as uses_books,
               (select count(*) from ledger_books_v b where b.account_id = t.account_id) as books,
               case when ministp_account_traded(t.account_id) then 'Y' else 'N' end as traded,
               not ministp_account_traded(t.account_id) and s.status <> 'CLOSED' as can_pick
          from trading_accounts t join account_status_v s using (account_id)
         where t.company_id = %s
         order by t.account_id""", (company_id,))


def mapping_account_list(conn: psycopg.Connection) -> Dataset:
    """계좌·장부 탭의 계좌: 모든 계좌와 법인, 배분 여부, 매핑된 장부 수 (법인 없는 계좌는 장부를 매핑하지 못해요)."""
    return _q(conn, """
        select t.account_id, t.alias, s.status, t.company_id, coalesce(c.alias, '없음') as company_alias,
               case when ministp_account_uses_books(t.account_id) then 'Y' else 'N' end as uses_books,
               (select count(*) from ledger_books_v b where b.account_id = t.account_id) as books
          from trading_accounts t join account_status_v s using (account_id)
          left join companies c on c.company_id = t.company_id
         order by t.company_id nulls last, t.account_id""")


def company_books(conn: psycopg.Connection, account_id: str) -> Dataset:
    """전체 장부: 계좌의 법인에 속한 모든 장부와 지금 매핑된 계좌 (매핑 안 됐으면 비움), 그리고 이 계좌에 매핑할 수 있는지.
    기본 장부는 처음 붙은 계좌의 것이라 다른 계좌에 매핑하지 못해요. 법인 없는 계좌는 비어요."""
    return _q(conn, """
        select b.book_id, b.name, b.purpose, b.fund_source, b.is_default, b.opened_on,
               b.account_id as now_account_id, coalesce(a.alias, '없음') as now_account_alias,
               case when b.account_id = %(a)s then '이 계좌'
                    when b.account_id is not null then '다른 계좌'
                    when b.is_default then '다른 계좌 기본 장부'
                    else '매핑 가능' end as state,
               b.account_id is null and not b.is_default as can_pick
          from ledger_books_v b
          left join trading_accounts a on a.account_id = b.account_id
         where b.company_id = (select company_id from trading_accounts where account_id = %(a)s)
         order by b.is_default desc, b.book_id""", {"a": account_id})


def account_books(conn: psycopg.Connection, account_id: str) -> Dataset:
    """매핑 장부: 계좌에 지금 매핑된 장부, 매핑한 때, 빼지 못하게 하는 기록이 있는지 (주문 요청 배분·체결 배분·배분 정정·
    사용 중인 비율표). can_pick: 화살표(←)로 뺄 수 있는 장부 (기록 N)."""
    return _q(conn, """
        select x.*, x.fixed = 'N' as can_pick from (
        select b.book_id, b.account_id, b.name, b.purpose, b.fund_source, b.is_default, b.map_at, b.map_by,
               case when b.is_default
                      or exists (select 1 from order_request_allocations x join order_requests q
                                  using (trade_date, request_no) where x.book_id = b.book_id and q.account_id = b.account_id)
                      or exists (select 1 from execution_allocations x where x.book_id = b.book_id
                                    and x.account_id = b.account_id)
                      or exists (select 1 from allocation_fixes f where f.account_id = b.account_id
                                    and b.book_id in (f.from_book, f.to_book))
                      or exists (select 1 from allocation_ratio_books x join allocation_ratios r using (ratio_id)
                                  where x.book_id = b.book_id and r.account_id = b.account_id
                                    and not exists (select 1 from allocation_ratio_events e
                                                     where e.ratio_id = r.ratio_id and e.event = 'STOP'))
                    then 'Y' else 'N' end as fixed
          from ledger_books_v b
         where b.account_id = %s) x
         order by x.is_default desc, x.book_id""", (account_id,))


# ---------- STP-4700 기관 정보, STP-4701 기관 외부 적재 (R-113, R-114) ----------

def institution_list(conn: psycopg.Connection) -> Dataset:
    """기관 목록: 구분·상세 분류, today's name and the roles switched on today, 업종 and 상장 여부·시장·거래코드 today, the company of
    ours it is, where its last number came from and how many registered instruments are its (by issuer link, or the
    share whose code is its 거래코드)."""
    return _q(conn, """
        with listed as (
            select distinct on (inst_id) inst_id, market, stock_code, event <> 'DELISTED' as active, event
              from institution_listings
             where effective_from <= current_date order by inst_id, effective_from desc, id desc),
        industry as (
            select distinct on (inst_id) inst_id, ksic_code, industry_name from institution_industries
             where effective_from <= current_date order by inst_id, effective_from desc, id desc),
        issued as (
            select distinct on (symbol) symbol, inst_id from instrument_issuers
             where effective_from <= current_date order by symbol, effective_from desc, id desc)
        select i.inst_id, i.inst_type, i.inst_class, pr.name,
               ind.ksic_code, coalesce(ind.industry_name, 'KSIC ' || ind.ksic_code) as industry_name,
               case when l.inst_id is null then '비상장' when l.active then '상장' else '상장 폐지' end as listing_state,
               case when l.active then l.market end as market, case when l.active then l.stock_code end as stock_code,
               (select string_agg(c.name, ', ' order by c.sort_order)
                  from (select distinct on (r.role) r.role, r.active from institution_roles r
                         where r.inst_id = i.inst_id and r.effective_from <= current_date
                         order by r.role, r.effective_from desc, r.id desc) x
                  join common_codes c on c.group_id = 'INST_ROLE' and c.code = x.role
                 where x.active) as roles,
               (select ci.company_id from company_institutions ci where ci.inst_id = i.inst_id
                 order by ci.effective_from desc, ci.id desc limit 1) as company_id,
               (select d.source from institution_ids d where d.inst_id = i.inst_id
                 order by d.effective_from desc, d.id desc limit 1) as last_source,
               (select count(*) from instruments s
                 where s.symbol in (select symbol from issued where issued.inst_id = i.inst_id)
                    or (l.active and s.symbol = l.stock_code)) as symbols
          from institutions i
          left join listed l on l.inst_id = i.inst_id
          left join industry ind on ind.inst_id = i.inst_id
          left join lateral (select p.name from institution_profiles p
                              where p.inst_id = i.inst_id and p.effective_from <= current_date
                              order by p.effective_from desc, p.id desc limit 1) pr on true
         order by i.inst_id""")


def institution_ids(conn: psycopg.Connection, inst_id: str) -> Dataset:
    """One institution's identifiers, newest first (a change is a new row; the last of a scheme is the value)."""
    return _q(conn, "select id, scheme, value, source, load_id, effective_from, reason from institution_ids"
                    " where inst_id = %s order by effective_from desc, id desc", (inst_id,))


def institution_history(conn: psycopg.Connection, inst_id: str) -> Dataset:
    """One institution's names, roles, listings and industries in one list, newest first."""
    return _q(conn, """
        select * from (
            select 'NAME' as kind, '기관명' as item, p.name as value, null::boolean as active, p.effective_from,
                   p.reason, p.created_at
              from institution_profiles p where p.inst_id = %(i)s
            union all
            select 'ROLE', coalesce(c.name, r.role), case when r.active then '켬' else '끔' end, r.active,
                   r.effective_from, r.reason, r.created_at
              from institution_roles r
              left join common_codes c on c.group_id = 'INST_ROLE' and c.code = r.role
             where r.inst_id = %(i)s
            union all
            select 'LISTING', coalesce(e.name, l.event), coalesce(c.name, l.market) || ' ' || l.stock_code,
                   l.event <> 'DELISTED', l.effective_from, l.reason, l.created_at
              from institution_listings l
              left join common_codes c on c.group_id = 'INST_MARKET' and c.code = l.market
              left join common_codes e on e.group_id = 'INST_LISTING_EVENT' and e.code = l.event
             where l.inst_id = %(i)s
            union all
            select 'INDUSTRY', '업종', d.ksic_code || coalesce(' ' || d.industry_name, '')
                                         || coalesce(' (업태 ' || d.business_type || ')', ''), null,
                   d.effective_from, d.reason, d.created_at
              from institution_industries d where d.inst_id = %(i)s) t
         order by effective_from desc, created_at desc""", {"i": inst_id})


def institution_links(conn: psycopg.Connection, inst_id: str) -> Dataset:
    """What points at one institution: instruments (발행사·운용사), companies of ours, accounts (증권사)."""
    return _q(conn, """
        select x.*, case when x.link like '종목%%' then 'STP-7100' end as opens from (
            select '종목' as link, ii.symbol as target, s.name as target_name, s.asset_type, ii.effective_from,
                   ii.reason
              from instrument_issuers ii join instruments s using (symbol)
             where ii.inst_id = %(i)s
            union all
            select '종목 (거래코드)', s.symbol, s.name, s.asset_type, l.effective_from, l.reason
              from (select distinct on (inst_id) inst_id, stock_code, event, effective_from, reason
                      from institution_listings where inst_id = %(i)s
                     order by inst_id, effective_from desc, id desc) l
              join instruments s on s.symbol = l.stock_code
             where l.event <> 'DELISTED' and not exists (select 1 from instrument_issuers ii
                                             where ii.inst_id = %(i)s and ii.symbol = s.symbol)
            union all
            select '법인', ci.company_id, c.alias, null, ci.effective_from, ci.reason
              from company_institutions ci join companies c using (company_id)
             where ci.inst_id = %(i)s
            union all
            select '계좌 (증권사)', t.account_id, t.alias, null, t.opened_on, null
              from trading_accounts t
             where t.broker in (select d.value from institution_ids d
                                 where d.inst_id = %(i)s and d.scheme = 'BROKER_CODE')) x
         order by link, target""", {"i": inst_id})


def institution_loads(conn: psycopg.Connection, load_id: int | None = None) -> Dataset:
    return _q(conn, "select load_id, source, as_of, status, new_count, change_count, unmatched_count, file_rows,"
                    " left(sha256, 4) || '…' || right(sha256, 4) as sha256, fetched_at, ended_at, ended_by, reason"
                    " from institution_loads_v where (%(l)s::bigint is null or load_id = %(l)s)"
                    " order by load_id desc", {"l": load_id})


def institution_load_items(conn: psycopg.Connection, load_id: int) -> Dataset:
    return _q(conn, "select item_no, kind, inst_id, subject, field, before, after, note"
                    " from institution_load_items where load_id = %s order by item_no", (load_id,))


# ---------- STP-4600 코드 조회 (조회 전용) ----------
# Every coded value in one place: 계정과목 from its own table (the ledger references it),
# everything else from the common code tables.

CHART_GROUP = "accounts_chart"


def code_group_list(conn: psycopg.Connection) -> Dataset:
    """코드 그룹: 계정과목(전용 테이블)과 공통코드 그룹, 그리고 그룹마다 목적과 활용(12/4, 12/5 두 열로)."""
    from .codes import usage
    chart = conn.execute("select count(*) from accounts_chart").fetchone()[0]
    rows = [(CHART_GROUP, "계정과목", "전용 테이블", chart, "journal_lines.account_code", "개발 필요",
             "원장 분개가 참조해요. 기본 계정은 개발로 늘리고, 세목은 분개 모형(STP-4500) 계정과목 탭에서 만들어요.")]
    for gid, name, used_by, fixed, n in conn.execute(
            "select g.group_id, g.name, g.used_by, g.fixed, count(c.code) from code_groups g"
            " left join common_codes c using (group_id) group by g.group_id order by g.group_id").fetchall():
        kind, effect = usage(gid, used_by, fixed)
        rows.append((gid, name, "공통코드" if fixed else "공통코드 (운영자 관리)", n, used_by, kind, effect))
    return Dataset(("group_id", "name", "store", "codes", "used_by", "usage", "effect"), tuple(rows))


def code_list(conn: psycopg.Connection, group_id: str) -> Dataset:
    """One group's codes and names. 계정과목 comes from `accounts_chart` with its normal side named."""
    if group_id == CHART_GROUP:
        return _q(conn, """
            select a.code, a.name, '정상잔액 ' || coalesce(n.name, a.normal_side) as description,
                   case when a.in_use then '사용' else '사용 중지' end as in_use
              from accounts_chart_v a
              left join common_codes n on n.group_id = 'NORMAL_SIDE' and n.code = a.normal_side
             order by a.code""")
    if conn.execute("select 1 from code_groups where group_id = %s", (group_id,)).fetchone() is None:
        raise KeyError(group_id)
    return _q(conn, """
        select code, name, description, case when in_use then '사용' else '사용 안 함' end as in_use
          from common_codes where group_id = %s
         order by sort_order, code""", (group_id,))


# ---------- STP-7100 종목정보(시장 데이터) · STP-4300 거래 기준(기준정보), 조회 전용 ----------
# Reference data as the system really uses it: instruments from the DB, fee rates,
# settlement rules, tick sizes and the holiday calendar from the objects the
# ledger is built with. Nothing here is a second copy that could drift.
# Reference data is what holds whichever account is looked at: no holdings, no balances and
# no closes the books happened to take. Those are the account's (STP-1100, STP-2300, STP-3400).

WEEKDAYS = "월화수목금토일"


def _pct(rate) -> str:
    """0.00015 -> '0.015%' (rates are shown exactly, not rounded to two places)."""
    from decimal import Decimal
    return f"{(Decimal(rate) * 100).normalize():f}%"


def instrument_master(books) -> Dataset:
    """종목정보: 등록 종목과 그 종목을 팔 때의 세율. 계좌와 무관한 값만 있어요."""
    fees = books.ledger.fees
    rows = []
    for sym, inst in sorted(books.instruments.items()):
        tx, rural = fees.sell_tax_on(None)[(inst.market, inst.asset_type)]      # 지금 세율 (R-21 이력의 가장 최근)
        rows.append((sym, inst.name, inst.market.value, inst.asset_type.value, _pct(tx + rural)))
    return Dataset(("symbol", "instrument_name", "market", "asset_type", "sell_tax"), tuple(rows))


def instrument_rules(books, symbol: str, today: dt.date, inst=None) -> Dataset:
    """한 종목에 적용되는 거래 기준: 수수료, 매도 세금, 결제주기, 호가단위. The same objects the ledger and the
    order check calculate with (STP-4300 shows them for every market and asset type).
    `inst` is an unregistered code taken from the market master; else the registered one.
    KeyError when the symbol is not registered."""
    from .ticks import tick_table
    inst = inst or books.instruments.get(symbol)
    if inst is None:
        raise KeyError(f"등록되지 않은 종목이에요: {symbol}")
    fees, rules = books.ledger.fees.on(today), books.ledger.settlement_cycle.rules   # R-111: 계좌의 오늘 수수료율
    tx, rural = fees.sell_tax_rates[(inst.market, inst.asset_type)]
    cycle = max((r for r in rules if r[0] <= today), key=lambda r: r[0], default=None)
    rows = [("수수료", "위탁수수료율", _pct(fees.commission_rate), "매수·매도 모두, 체결금액 기준"),
            ("수수료", "수수료 절사 단위", f"{fees.commission_unit:,}원", "이 단위 미만은 버려요"),
            ("세금", "증권거래세율", _pct(tx), "매도할 때만"),
            ("세금", "농어촌특별세율", _pct(rural), "매도할 때만"),
            ("결제", "결제주기", f"T+{cycle[1]}" if cycle else None, "오늘 체결하면 적용되는 규칙")]
    family = "ETF" if inst.asset_type.value == "ETN" else inst.asset_type.value   # R-163: ETN 호가단위는 ETF 표
    for asset, lo, hi, tick in tick_table():
        if asset == family:
            band = "모든 가격" if not lo and hi is None else f"{lo:,}원 이상" if hi is None else f"{hi:,}원 미만"
            rows.append(("호가단위", band, f"{tick:,}원", ""))
    return Dataset(("kind", "item", "value", "note"), tuple(rows))


# ---------- STP-3400 예수금·결제 현황 ----------
# The account's own state (balances, what is still to settle, the last recon): it is the books' view of one
# account, so it sits with the ledger screens and not with reference data.

def account_summary(books, calendar, today: dt.date) -> Dataset:
    """계좌 요약 (원장 기준). 계좌번호와 키는 DB에 없고 화면에도 나오지 않아요."""
    from .ops import JUDGED_JOIN, clean_streak
    led = books.ledger
    pending = led.pending_settlements()
    close_day, closes = last_closes(led)
    held = led.positions()
    market_value = sum(p.qty * closes[s] for s, p in held.items() if s in closes) if closes else None
    first = led.events[0] if led.events else None
    opened = getattr(first, "date", None) or getattr(first, "trade_date", None)
    recon = books.conn.execute(
        "select b.date, b.taken_at, count(*) filter (where r.status = 'BREAK' and j.supersedes_id is null)"
        " from broker_snapshots b join recon_results r on r.run_id = b.snapshot_id"
        f" {JUDGED_JOIN} where b.kind = 'DAILY_RECON' and b.account_id = %s"
        " group by b.snapshot_id order by b.snapshot_id desc limit 1", (books.account_id,)).fetchone()
    last_nav = max((ev.date for ev in led.events if isinstance(ev, NavEvent)), default=None)
    alias = books.conn.execute("select alias from trading_accounts where account_id = %s",
                               (books.account_id,)).fetchone()[0]
    return Dataset(
        ("account_id", "alias", "status", "opened", "cash_d0", "receivables", "payables", "projected_cash", "unsettled", "holdings",
         "market_value", "valued_on", "last_recon_date", "last_recon_at", "open_breaks", "clean_streak"),
        ((books.account_id, alias, books.status, opened, led.cash_balance(),
          sum(s.signed for s in pending if s.signed > 0),
          -sum(s.signed for s in pending if s.signed < 0), led.projected_cash(), len(pending), len(held),
          market_value, close_day, recon[0] if recon else None, recon[1] if recon else None,
          recon[2] if recon else None, clean_streak(books.conn, calendar, last_nav, books.account_id) if last_nav else 0),))


def cash_ladder(books, calendar, today: dt.date) -> Dataset:
    """예수금 D+n: 오늘 예수금에서 영업일마다 들어오고 나가는 결제대금을 차례로 더한 금액.

    증권사 HTS의 D+1·D+2 예수금과 같은 개념이라 D+2까지는 결제가 없어도 행을 보여줘요.
    결제일이 이미 지났는데 아직 결제되지 않은 건은 D+0에 넣어요.
    """
    buckets: dict[int, list[int]] = {}
    for s in books.ledger.pending_settlements():
        n = calendar.business_days_between(today, s.settle_date) if s.settle_date > today else 0
        io = buckets.setdefault(n, [0, 0])
        io[0 if s.signed > 0 else 1] += abs(s.signed)
    cash, rows = books.ledger.cash_balance(), []
    for n in range(max([2, *buckets]) + 1):
        cash_in, cash_out = buckets.get(n, (0, 0))
        cash += cash_in - cash_out
        rows.append((f"D+{n}", calendar.add_business_days(today, n), cash_in, cash_out, cash))
    return Dataset(("day_label", "date", "cash_in", "cash_out", "cash_after"), tuple(rows))


def pending_settlements(books) -> Dataset:
    """결제 예정 체결: 체결일, 결제일, 종목, 매매구분, 수량, 결제금액 (+받을 돈 / −낼 돈)."""
    from .ledger import ExecutionEvent
    execs = {e.exec_id: e for e in books.ledger.events if isinstance(e, ExecutionEvent)}
    rows = []
    for s in books.ledger.pending_settlements():
        e = execs.get(s.exec_id)
        sym = e.symbol if e else None
        inst = books.instruments.get(sym)
        rows.append((s.exec_id, s.trade_date, s.settle_date, sym, inst.name if inst else None, s.side.value,
                     e.qty if e else None, s.signed, inst.asset_type.value if inst else None))
    return Dataset(("exec_id", "trade_date", "settle_date", "symbol", "instrument_name", "side", "qty", "amount",
                    "asset_type"), tuple(rows))


def fee_rules(fees) -> Dataset:
    """수수료·세금: 시장·자산유형별 매도 세율과 위탁수수료율, 절사 단위 (R-20~22)."""
    rows = []
    for (market, asset), (tx, rural) in sorted(fees.sell_tax_rates.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        rows.append((market.value, asset.value, _pct(fees.commission_rate), fees.commission_unit, _pct(tx),
                     _pct(rural), _pct(tx + rural)))
    return Dataset(("market", "asset_type", "commission_rate", "commission_unit", "tx_tax_rate", "rural_tax_rate",
                    "sell_tax"), tuple(rows))


def account_fee_rates(conn, fees, account_id: str, today: dt.date) -> Dataset:
    """계좌 수수료율 이력 (R-111): 적용시작일별 수수료율·절사 단위. 체결일에 적용 중인 행이 수수료를 정해요.
    첫 줄은 시스템 기본값(행이 없거나 첫 행 전). 같은 날을 다시 올려 대신된 행은 '대신됨'."""
    from .fee_rates import history
    rows = history(conn, account_id, all_rows=True)
    winners = {r.effective_from: r for r in rows}
    in_force = max((d for d in winners if d <= today), default=None)
    out = [(None, _pct(fees.commission_rate), fees.commission_unit, "시스템 기본값", None, None,
            "적용 중" if in_force is None else "지난 규칙")]
    for r in rows:
        status = ("대신됨" if winners[r.effective_from] is not r else "적용 중" if r.effective_from == in_force
                  else "예정" if r.effective_from > today else "지난 규칙")
        out.append((r.effective_from, _pct(r.rate), r.unit, r.reason, r.created_by, r.created_at, status))
    return Dataset(("effective_from", "commission_rate", "commission_unit", "reason", "created_by", "created_at",
                    "status"), tuple(out))


def settlement_rules(ledger: Ledger, today: dt.date) -> Dataset:
    """결제주기 규칙: 적용시작일별 T+n. 체결일에 적용 중인 규칙이 결제일을 정해요 (R-11)."""
    rules = ledger.settlement_cycle.rules
    in_force = max((d for d, _ in rules if d <= today), default=None)
    return Dataset(("effective_from", "cycle", "status"),
                   tuple((None if d == dt.date.min else d, f"T+{n}",
                          "적용 중" if d == in_force else ("예정" if d > today else "지난 규칙"))
                         for d, n in rules))


def tick_rules() -> Dataset:
    """호가가격단위 (KOSPI·KOSDAQ 공통, 2023-01-25부터)."""
    from .ticks import tick_table
    return Dataset(("asset_type", "price_from", "price_below", "tick"), tuple(tick_table()))


def holiday_calendar(calendar, today: dt.date) -> Dataset:
    """휴장일: 등록된 평일 휴장일 (주말은 따로 등록하지 않아요). 등록된 연도 밖의 날짜는 계산을 멈춰요 (R-10)."""
    return Dataset(("date", "weekday", "status"),
                   tuple((d, WEEKDAYS[d.weekday()], "지남" if d < today else "예정") for d in calendar.holidays))


def risk_rules() -> Dataset:
    """주문 검증 기준 (R-36·37): 주문가능 판단과 주문 검증이 같이 쓰는 값."""
    from .risk import RiskLimits
    r = RiskLimits()
    return Dataset(("max_order_value", "cash_buffer_rate", "short_sell"),
                   ((r.max_order_value, _pct(r.cash_buffer_rate), "금지 (매도가능수량까지만)"),))


# ---------- STP-4500 분개 모형 ----------

ASSET_NAMES = {"STOCK": "주식", "ETF": "ETF", "ETN": "ETN", "BOND": "채권", "": "전체"}
MARKET_NAMES = {"KOSPI": "코스피", "KOSDAQ": "코스닥"}


def journal_templates(conn: psycopg.Connection | None = None, day: dt.date | None = None) -> Dataset:
    """분개 모형 목록: 원장이 이벤트 유형마다 만드는 전표의 모양. 기본 모형(JT-)은 코드의 규칙이고, 관리 표(R-153)가 있으면
    그날의 이름·참고·줄의 계정(세목)으로 보여 주고 사용자 모형(순번 51~)을 더해요. 코드 순서(이벤트 성격 → 보유 목적 → 순번).
    조건은 열로 나눠요: 자산 유형(계정이 갈릴 때만, 예 ETF 분배금), 시장, 보유 목적(FVPL·FVOCI 장부), 그 밖의 조건."""
    from .journal_master import Book, accounts
    from .journal_templates import KIND_NAMES, SIDE_NAMES, category_of
    day = day or dt.date.today()
    book = Book(conn) if conn is not None else None
    names = {c: v[0] for c, v in accounts(conn).items()} if conn is not None else {}
    if book is None:
        from .journal_master import Template, code_lines
        from .journal_templates import TEMPLATES
        ts = [Template(t.code, t.code, t.name, t.event_type, t.kind, t.case, t.asset or None, None, t.purpose, t.note,
                       True, code_lines(t.code), None, None) for t in TEMPLATES]
    else:
        ts = book.templates(day)

    def shape(t):
        return " / ".join(f"{SIDE_NAMES[ln.side]} {names.get(ln.account, ln.account) if ln.account else '직전 평가 전표'}"
                          for ln in t.lines)

    def state(t):
        if t.effective_from is not None and t.effective_from > day:
            return "예정"
        return "사용" if t.in_use else "사용 안 함"
    return Dataset(("code", "category", "event_name", "event_type", "kind", "kind_name", "asset", "asset_name", "market",
                    "market_name", "purpose", "case", "shape", "line_count", "note", "origin", "base_code", "state",
                    "effective_from", "changed"),
                   tuple((t.code, category_of(t.code), t.name, t.event_type, t.kind, KIND_NAMES.get(t.kind, t.kind), t.asset,
                          ASSET_NAMES[t.asset or ""], t.market, MARKET_NAMES.get(t.market, "전체"), t.purpose or "-",
                          t.case if not t.user else f"{t.case} ({t.base_code} + 조건)", shape(t), len(t.lines), t.note,
                          "사용자" if t.user else "기본", t.base_code, state(t), t.effective_from,
                          t.changed_lines or None)
                         for t in ts))


def sell_tax_text(fees) -> str:
    """세금 줄 금액이 시장·자산 유형마다 어떻게 갈리는지 (fees.FeeSchedule.sell_tax_rates). 0이면 줄이 빠져요."""
    def pct(x):
        return f"{float(x) * 100:.2f}".rstrip("0").rstrip(".") + "%"
    parts = []
    for (market, asset), (tx, rural) in fees.sell_tax_on(None).items():
        what = f"{MARKET_NAMES.get(market.value, market.value)} {ASSET_NAMES.get(asset.value, asset.value)}"
        parts.append(f"{what} 없음(줄 빠짐)" if not tx and not rural
                     else f"{what} 거래세 {pct(tx)}" + (f" + 농특세 {pct(rural)}" if rural else ""))
    return " · ".join(parts)


def journal_template_lines(code: str, conn: psycopg.Connection | None = None, company_id: str | None = None,
                           day: dt.date | None = None, fees=None, version: int | None = None) -> tuple[Dataset, dict]:
    """모형 하나의 줄을 전표처럼 차변·대변 좌우 짝으로(순번마다 n번째 차변 줄과 n번째 대변 줄, 12/4 사용자): 계정,
    금액 산식, 업무 규칙 번호. 관리 표(R-153)로 줄을 세목에 보여 주면 계정은 세목이고 원장이 쓰는 기본 계정을 함께 적어요.
    법인을 주면 줄마다 그날의 법인 계정과 매핑 출처(모형 줄 / 계정 매핑)도 (R-109).
    세율표를 주면 세금 줄이 있는 모형에 시장·자산 유형별 세율을 meta로. 버전 번호를 주면 그날 버전 대신 그 버전
    (12/12 사용자: 모형 이력을 두 번 누르면 그 버전의 분개 모형). KeyError when there is no such template."""
    from itertools import zip_longest

    from .accounting import Account
    from .company_chart import SOURCES, Resolver
    from .journal_master import Book, Template, accounts, code_lines
    from .journal_templates import REVERSALS, TEMPLATES_BY_CODE
    day = day or dt.date.today()
    code = (code or "").strip().upper()
    if conn is None:
        b = TEMPLATES_BY_CODE.get(code)
        t = None if b is None else Template(b.code, b.code, b.name, b.event_type, b.kind, b.case, b.asset or None,
                                            None, b.purpose, b.note, True, code_lines(b.code), None, None)
        names = {a.code: a.value[1] for a in Account}
    else:
        book = Book(conn)
        now = book.template(code, day)
        if version:
            t = book.template_version(code, version)
            if t is None:
                raise KeyError(f"{code}의 버전이 아니에요: {version}")
        else:
            t = now
            if t is None and book.first_day(code):
                t = book.template(code, book.first_day(code))
        names = {c: v[0] for c, v in accounts(conn).items()}
    if t is None:
        raise KeyError(f"없는 분개 모형: {code}")
    r = Resolver(conn, company_id) if conn is not None and company_id else None
    company = r is not None and r.has_maps

    def mapped(ln):
        if not company:
            return None
        if t.base_code in REVERSALS:
            return "원 전표를 따름"
        res = r.resolve(t.base_code, ln.side, ln.base, t.asset, day, ln.account)
        return f"법인 {res.code} {res.name} · {SOURCES[res.source]}" if res else "법인 계정 매핑 없음"

    def side(ln):
        if ln is None:
            return (None,) * 7
        if ln.account is None:
            return (None, "직전 평가 전표의 계정", mapped(ln), ln.amount, ln.rule or None, None, ln.seq)
        base = f"원장 {ln.base} {names.get(ln.base, '')}" if ln.account != ln.base else None
        return (ln.account, names.get(ln.account, ln.account), mapped(ln), ln.amount, ln.rule or None, base, ln.seq)
    debits = [ln for ln in t.lines if ln.side == "D"]
    credits = [ln for ln in t.lines if ln.side == "C"]
    rows = tuple((n,) + side(d) + side(c) for n, (d, c) in enumerate(zip_longest(debits, credits), 1))
    meta = {"name": t.name, "case": t.case, "note": t.note or "없음", "asset": ASSET_NAMES[t.asset or ""],
            "market": MARKET_NAMES.get(t.market, "전체"),
            "kind": "사용자 모형 (바탕 " + t.base_code + ")" if t.user else "기본 모형 (원장 코드)",
            "since": t.effective_from.isoformat() if t.effective_from else "처음부터 (코드)",
            "version": _version_word(t, now if conn is not None else t, day),
            "company": (f"{company_id} 매핑 표 기준" if company else f"{company_id or '법인'}은 매핑 표가 없어 MiniSTP 계정 그대로")}
    taxed = any(ln.base == Account.TAXES.code for ln in t.lines)
    meta["tax"] = sell_tax_text(fees) if taxed and fees is not None else ("세율표 기준" if taxed else "세금 줄 없음")
    return (Dataset(("seq", "d_code", "d_name", "d_company", "d_amount", "d_rule", "d_base", "d_seq",
                     "c_code", "c_name", "c_company", "c_amount", "c_rule", "c_base", "c_seq"), rows), meta)


def _version_word(t, now, day: dt.date) -> str:
    """보는 버전: 그날 쓰는 버전이면 '적용 중', 아니면 지난 버전·예정과 그 적용시작일."""
    if now is not None and t.version_id == now.version_id:
        return "적용 중"
    if t.effective_from is not None and t.effective_from > day:
        return f"예정 · {t.effective_from.isoformat()}부터"
    return f"지난 버전 · {t.effective_from.isoformat()}부터" if t.effective_from else "지난 버전"


def journal_template_history(conn: psycopg.Connection, code: str, day: dt.date) -> Dataset:
    """모형 하나의 버전 이력 (늦게 시작하는 것부터): 기본 모형은 고친 버전만, 사용자 모형은 처음 버전부터."""
    from .journal_master import ASSETS, MARKETS, Book
    book = Book(conn)
    code = (code or "").strip().upper()
    vs = book.versions.get(code, [])
    in_force = book.version(code, day)
    rows = []
    for v in sorted(vs, key=lambda v: (v.effective_from, v.id), reverse=True):
        cond = " ".join(x for x in (ASSETS.get(v.asset, ""), MARKETS.get(v.market, "")) if x) or "전체"
        moved = ", ".join(f"{'차' if ln.side == 'D' else '대'} {ln.base}→{ln.account}" for ln in v.lines
                          if ln.account != ln.base) or "없음"
        rows.append((v.effective_from, v.name, cond, "사용" if v.in_use else "사용 안 함", moved,
                     "적용 중" if in_force is not None and v.id == in_force.id else (
                         "예정" if v.effective_from > day else "지난 버전"),
                     v.reason, v.set_by, v.created_at, v.id))
    return Dataset(("effective_from", "name", "conditions", "in_use", "moved", "state", "reason", "set_by",
                    "created_at", "id"), tuple(rows))


def chart_accounts(conn: psycopg.Connection, day: dt.date) -> Dataset:
    """계정과목 (R-153): 기본 계정과 그 세목, 현재 이름·사용 여부, 그날 그 계정을 쓰는 모형 줄 수."""
    from .journal_master import Book
    book = Book(conn)
    uses: dict[str, int] = {}
    for t in book.templates(day, all_user=False):
        if not t.in_use:
            continue
        for ln in t.lines:
            if ln.account:
                uses[ln.account] = uses.get(ln.account, 0) + 1
    sides = dict(conn.execute("select code, name from common_codes where group_id = 'NORMAL_SIDE'").fetchall())
    rows = []
    for code, name, side, in_use, parent, changed in conn.execute(
            "select code, name, normal_side, in_use, parent_code, changed_at from accounts_chart_v"
            " order by left(code, 3), code"):
        rows.append((code, name, ACCOUNT_CLASSES.get(code[0], ""), sides.get(side, side), side,
                     "세목" if parent else "기본", parent, "사용" if in_use else "사용 안 함", uses.get(code), changed))
    return Dataset(("code", "name", "class_name", "side_name", "normal_side", "origin", "parent_code", "in_use",
                    "used_lines", "changed_at"), tuple(rows))


def chart_account_history(conn: psycopg.Connection, code: str) -> Dataset:
    from .journal_master import account_history
    return Dataset(("created_at", "name", "in_use", "reason", "set_by", "id"),
                   tuple((at, n, "사용" if u else "사용 안 함", r, by, i)
                         for i, n, u, r, by, at in account_history(conn, code)))


def chart_account_uses(conn: psycopg.Connection, code: str, day: dt.date) -> Dataset:
    """그날 그 계정(또는 그 세목)을 쓰는 모형 줄."""
    from .journal_master import Book
    rows = []
    for t in Book(conn).templates(day, all_user=False):
        for ln in t.lines:
            if ln.account and code in (ln.account, ln.base):
                rows.append((t.code, t.name, "차변" if ln.side == "D" else "대변", ln.seq, ln.account, ln.base,
                             ln.amount, "사용" if t.in_use else "사용 안 함"))
    return Dataset(("template", "event_name", "side", "seq", "account", "base", "amount", "in_use"), tuple(rows))


# Transaction id -> service. Ids follow the screen numbers (화면번호 + R + 일련번호).
TRANSACTIONS = {
    "STP1100R01": holdings,
    "STP1100R02": cash_summary,
    "STP1300R01": capacity_by_symbol,
    "STP1300R02": order_check,
    "STP3100R01": ledger_events,
    "STP3100R02": event_trace,
    "STP3200R01": journal_events,
    "STP3200R02": event_journal,
    "STP3300R01": trial_balance,
    "STP3400R01": account_summary,
    "STP4500R01": journal_templates,
    "STP4500R02": journal_template_lines,
    "STP3400R02": cash_ladder,
    "STP3400R03": pending_settlements,
    "STP2100R01": recon_history,
    "STP2110R01": integrity_checks,
    "STP2110R02": integrity_compared,
    "STP1200R01": order_blotter,
    "STP2200R01": nav_series,
    "STP2210R01": nav_change_days,
    "STP2210R02": nav_change_bridge,
    "STP2300R01": price_trend_symbols,
    "STP2300R02": price_trend_rows,
    "STP2400R01": close_days,
    "STP2400R02": close_steps,
    "STP6100R01": return_months,
    "STP6100R02": return_month_days,
    "STP7100R02": instrument_rules,
    "STP7100R01": instrument_master,
    "STP4300R01": fee_rules,
    "STP4300R02": settlement_rules,
    "STP4300R03": tick_rules,
    "STP4300R04": holiday_calendar,
    "STP4300R05": risk_rules,
}


# ---------- STP-7100 종목정보(시장 전 종목) · STP-7101 마스터 적재 이력 (ERD v2.7, 조회 전용) ----------
# One list for every code: the market master as of a day, and the registered codes the books trade.
# The tables stay apart (instruments is the books' fixed reference, the master moves with every load);
# the screen shows them side by side and says where they differ (R-95).

MASTER_LIMIT = 500   # rows a market list sends at once; the conditions narrow the rest
WARNINGS = {"01": "투자주의", "02": "투자경고", "03": "투자위험"}
MASTER_STATES = ("거래정지", "정리매매", "관리종목", "시장경고", "상장폐지")
# How a history row reads, item by item: (item, its column(s), how the value is written)
_MASTER_ITEMS = (
    ("상장 여부", "listed", lambda v: "상장" if v else "상장폐지 (파일에서 빠짐)"),
    ("종목명", "name", str),
    ("표준코드", "isin", str),
    ("시장", "market", lambda v: {"KOSPI": "유가증권시장", "KOSDAQ": "코스닥"}.get(v, v)),
    ("증권그룹 구분", "sec_group", None),   # named from 공통코드 SECURITY_GROUP
    ("매매수량단위", "lot", lambda v: f"{v:,}주"),
    ("액면가", "par_value", lambda v: f"{v:,}원"),
    ("상장일", "listed_on", lambda v: v.isoformat() if v else "-"),
    ("상장주수", "listed_shares_k", lambda v: f"{v:,}천 주"),
    ("우선주 구분", "preferred", lambda v: "보통주" if v == "0" else f"우선주 ({v})"),
    ("스팩", "spac", lambda v: "예" if v else "아니오"),
    ("거래정지", "halted", lambda v: "예" if v else "아니오"),
    ("정리매매", "liquidation", lambda v: "예" if v else "아니오"),
    ("관리종목", "managed", lambda v: "예" if v else "아니오"),
    ("시장경고", "warning", lambda v: f"{WARNINGS[v]} ({v})" if v in WARNINGS else f"없음 ({v})"),
)

_MASTER_STATE_SQL = """case when not m.listed then '상장폐지' when m.halted then '거래정지'
            when m.liquidation then '정리매매' when m.managed then '관리종목'
            when m.warning = '03' then '투자위험' when m.warning = '02' then '투자경고'
            when m.warning = '01' then '투자주의' end"""


def _as_of(conn: psycopg.Connection, day: dt.date | None) -> dt.date | None:
    """The base date the market screens show: the day asked for, else the latest load."""
    if day is not None:
        return day
    return conn.execute("select max(base_date) from master_loads").fetchone()[0]


_MATCH_SQL = """case when n.symbol is null then 'MISSING'
            when not n.listed then 'DELISTED'
            when n.market <> i.market
                 or n.sec_group <> all (coalesce((select t.master_groups from asset_types t where t.asset_type = i.asset_type), '{}'))
                 then 'DIFFERENT'
            when replace(n.name, ' ', '') <> replace(i.name, ' ', '') then 'RENAMED'
            else 'MATCH' end"""


# 종목정보 자산별 탭 (12/4 사용자: 자산분류가 늘 때를 대비해 자산별로): 탭 하나 = 증권그룹 구분 묶음.
# 채권·펀드처럼 새 자산이 들어오면 여기와 STP-7100 탭에 한 줄씩 더해요.
ASSET_CLASSES = {"STOCK": ("ST", "FS", "DR"), "ETF": ("EF", "FE"), "ETN": ("EN",),
                 "OTHER": ("RT", "MF", "SC", "IF", "BC", "PF", "SW", "SR", "EW")}


def market_instruments(conn: psycopg.Connection, day: dt.date | None = None, market: str | None = None,
                       sec_group: str | None = None, state: str | None = None, keyword: str | None = None,
                       registered_only: bool = False, asset_class: str | None = None) -> tuple[Dataset, dict]:
    """STP-7100: every code of the market as the history says it was on `day` (default: the latest load), and
    every registered code, with its 대조 결과 against that day (R-95). A registered code the master does not
    hold is listed from instruments (MISSING). Codes that had left the file are shown when registered, or when
    `state` asks for 상장폐지."""
    day = _as_of(conn, day)
    params = {"day": day}
    filters = []
    if market:
        filters.append("market = %(market)s"); params["market"] = market
    if sec_group:
        filters.append("sec_group = %(group)s"); params["group"] = sec_group
    if asset_class:
        if asset_class not in ASSET_CLASSES:
            raise ValueError(f"없는 자산 구분: {asset_class}")
        filters.append("sec_group = any(%(groups)s)"); params["groups"] = list(ASSET_CLASSES[asset_class])
    if state == "시장경고":
        filters.append("state in ('투자주의', '투자경고', '투자위험')")
    elif state:
        filters.append("state = %(state)s"); params["state"] = state
    else:
        filters.append("(listed or registered is not null)")
    if keyword:
        filters.append("(symbol ilike %(kw)s or replace(name, ' ', '') ilike %(kw_name)s)")
        params["kw"], params["kw_name"] = keyword.strip() + "%", "%" + keyword.replace(" ", "") + "%"
    if registered_only:
        filters.append("registered is not null")
    sql = f"""
        with now as (select distinct on (m.symbol) m.*, {_MASTER_STATE_SQL} as state
                       from instrument_master m where m.valid_from <= %(day)s
                      order by m.symbol, m.valid_from desc),
             shown as (select coalesce(n.symbol, i.symbol) as symbol, coalesce(n.name, i.name) as name,
                              coalesce(n.market, i.market) as market,
                              coalesce(n.sec_group, (select t.master_groups[1] from asset_types t
                                                                  where t.asset_type = i.asset_type))
                                  as sec_group,
                              n.state, coalesce(n.listed, true) as listed, n.valid_from,
                              case when i.symbol is not null then '등록' end as registered,
                              case when i.symbol is not null then {_MATCH_SQL} end as master_match,
                              case when i.symbol is not null then 'STP-1300' end as opens
                         from now n full join instruments i using (symbol))
        select symbol, name, market, sec_group, state, registered, master_match, opens, valid_from,
               %(day)s::date as as_of
          from shown
         where {' and '.join(filters)}
         order by registered is null, market, symbol"""
    total = conn.execute(f"select count(*) from ({sql}) x", params).fetchone()[0]
    ds = _q(conn, sql + f" limit {MASTER_LIMIT}", params)
    shown = f"{total:,}건 중 {len(ds):,}건" if total > len(ds) else f"{total:,}건"
    return ds, {"base_date": day.isoformat() if day else "적재 전", "shown": shown}


def master_instrument(conn: psycopg.Connection, symbol: str, day: dt.date | None = None):
    """The code as the market master has it on `day`, as an Instrument the fee and tick rules take; None when the
    master does not hold it or it is not a 주권 or an ETF (the only kinds the books trade)."""
    from .instruments import Instrument, Market
    row = conn.execute("select name, market, sec_group from instrument_master where symbol = %s and valid_from <= %s"
                       " order by valid_from desc limit 1", (symbol, _as_of(conn, day))).fetchone()
    from .asset_catalog import asset_of_group
    asset = asset_of_group(row[2]) if row else None
    return Instrument(symbol, row[0], Market(row[1]), asset) if asset else None


def _master_rows(conn: psycopg.Connection, symbol: str, day: dt.date | None) -> list[dict]:
    cols = ", ".join(c for _, c, _ in _MASTER_ITEMS)
    cur = conn.execute(f"select valid_from, load_id, {cols} from instrument_master"
                       " where symbol = %s and (%s::date is null or valid_from <= %s) order by valid_from",
                       (symbol, day, day))
    names = [c.name for c in cur.description]
    return [dict(zip(names, r)) for r in cur.fetchall()]


def _item_text(group_names: dict, col: str, show, v) -> str:
    if show is None:   # a code: written with its 공통코드 name
        return f"{group_names.get(v, v)} ({v})"
    return show(v)


def market_instrument(conn: psycopg.Connection, symbol: str, day: dt.date | None = None) -> Dataset:
    """STP-7100: one code's attributes on `day`, each with the day it took that value. KeyError if unknown."""
    from .codes import names
    rows = _master_rows(conn, symbol, _as_of(conn, day))
    if not rows:
        if conn.execute("select 1 from instruments where symbol = %s", (symbol,)).fetchone():
            return Dataset(("item", "value", "since"), ())   # registered, not (yet) in the master: MISSING
        raise KeyError(f"그날 마스터에 없는 종목이에요: {symbol}")
    groups = names(conn, "SECURITY_GROUP")
    out = []
    for item, col, show in _MASTER_ITEMS:
        since = rows[0]["valid_from"]
        for prev, row in zip(rows, rows[1:]):
            if row[col] != prev[col]:
                since = row["valid_from"]
        out.append((item, _item_text(groups, col, show, rows[-1][col]), since))
    return Dataset(("item", "value", "since"), tuple(out))


# 종목정보 양식(STP-7100): 주요 항목을 먼저, 상태 표시 다섯 개(상장 여부·거래정지·정리매매·관리종목·시장경고)는 한 줄로
FORM_FIRST = ("종목명", "시장", "증권그룹 구분", "거래 상태", "상장일", "표준코드", "매매수량단위", "액면가", "상장주수",
              "우선주 구분", "스팩")
_STATE_ITEMS = ("상장 여부", "거래정지", "정리매매", "관리종목", "시장경고")


# 상세 항목(v2.34, KIS 마스터 파일의 나머지 항목)의 코드 이름. 모르는 코드는 코드 그대로 보여요.
DETAIL_CODES = {
    "cap_size": {"0": "제외", "1": "대형주", "2": "중형주", "3": "소형주"},
    "short_overheat": {"0": "해당 없음", "1": "지정 예고", "2": "지정", "3": "지정 연장"},
    "par_change": {"00": "해당 없음", "01": "액면분할", "02": "액면병합", "99": "기타"},
    "capital_change": {"00": "해당 없음", "01": "유상증자", "02": "무상증자", "03": "유무상증자", "99": "기타"},
}
LOCKS = {"00": "없음", "01": "권리락", "02": "배당락", "03": "분배락", "04": "권배락", "05": "중간배당락",
         "06": "권리중간배당락", "99": "기타"}
_DETAIL_UNITS = {"capital": "원", "ipo_price": "원", "odd_lot": "주", "credit_days": "일"}


def _detail_text(col: str, kind: str, v) -> str:
    if v is None:
        return "-"
    if kind == "flag":
        return "예" if v else "아니오"
    if kind == "code":
        name = DETAIL_CODES.get(col, {}).get(v)
        return f"{name} ({v})" if name else v
    if kind == "month":
        return f"{v[:4]}-{v[4:6]}" if len(v) >= 6 and v[:6].isdigit() else v
    if kind == "num":
        return f"{v:,}"
    return f"{v:,}{_DETAIL_UNITS.get(col, '')}"


# 예/아니오 항목은 하나씩 줄을 세우지 않고 구분마다 한 줄로, 해당하는 것만 이름을 늘어놓아요 (12/4 사용자:
# 삼성전자의 지수 편입은 'KOSPI, KOSPI100, KRX300'). 하나도 없으면 '없음'이에요.
FLAG_ROWS = {"업종·규모": "업종 특성", "지수 편입": "편입 지수", "KRX 섹터지수": "편입 섹터지수",
             "시장 조치": "지정된 조치", "거래 조건": "해당 조건"}


def _flag_name(section: str, label: str) -> str:
    if section == "지수 편입":
        return label.removesuffix(" 편입").removesuffix(" 종목")
    if section == "KRX 섹터지수":
        return label.removeprefix("KRX ")
    return label


def market_instrument_details(conn: psycopg.Connection, symbol: str, market: str,
                              day: dt.date | None) -> list[tuple[str, list[tuple]]]:
    """STP-7100 (v2.34): the rest of the master file's items of one code on `day`, by section:
    (section, [(item, value text, since, load_id)]). Items the code's market does not have are left out.
    Empty before the first load of v2.34 or on a database without the table."""
    from .master import DETAILS
    if not conn.execute("select to_regclass('instrument_master_details') is not null").fetchone()[0]:
        return []
    cols = ", ".join(d[0] for d in DETAILS)
    cur = conn.execute(f"select valid_from, load_id, {cols} from instrument_master_details"
                       " where symbol = %s and (%s::date is null or valid_from <= %s) order by valid_from",
                       (symbol, day, day))
    names_ = [c.name for c in cur.description]
    rows = [dict(zip(names_, r)) for r in cur.fetchall()]
    out: dict[str, list] = {}
    flags: dict[str, list] = {}
    if rows:
        for col, label, kind, kospi, kosdaq, section in DETAILS:
            if (kospi if market == "KOSPI" else kosdaq) is None:
                continue
            since, load = rows[0]["valid_from"], rows[0]["load_id"]
            for prev, row in zip(rows, rows[1:]):
                if row[col] != prev[col]:
                    since, load = row["valid_from"], row["load_id"]
            if kind == "flag" and section in FLAG_ROWS:
                flags.setdefault(section, []).append((_flag_name(section, label), rows[-1][col], since, load))
                continue
            out.setdefault(section, []).append((label, _detail_text(col, kind, rows[-1][col]), since, load))
        for section, items in flags.items():
            on = [name for name, v, _, _ in items if v]
            since, load = max((s_, l_) for _, _, s_, l_ in items)
            out.setdefault(section, []).insert(0, (FLAG_ROWS[section], ", ".join(on) or "없음", since, load))
    daily = conn.execute(
        "select l.base_date, v.load_id, v.prev_volume, v.base_price, v.market_cap_e8, v.lock_code, v.margin_rate"
        "  from master_volumes v join master_loads l using (load_id)"
        " where v.symbol = %s and (%s::date is null or l.base_date <= %s) and v.base_price is not null"
        " order by l.base_date desc limit 1", (symbol, day, day)).fetchone()
    if daily:
        on, load, volume, price, cap, lock, margin = daily
        out["적재일 값"] = [(label, text, on, load) for label, text in (
            ("기준가", f"{price:,}원"), ("시가총액", f"{cap:,}억 원"), ("전일 거래량", f"{volume:,}주"),
            ("락구분", f"{LOCKS[lock]} ({lock})" if lock in LOCKS else lock or "-"),
            ("증거금률", f"{margin}%" if margin is not None else "-"))]
    order = ("적재일 값", "업종·규모", "지수 편입", "KRX 섹터지수", "시장 조치", "거래 조건", "자본·재무")
    return [(sec, out[sec]) for sec in order if sec in out]


def market_instrument_form(conn: psycopg.Connection, symbol: str, day: dt.date | None = None) -> Dataset:
    """STP-7100: the attributes of `market_instrument`, one item a row (구분 · 항목 · 값 · 이 값이 된 날), the main ones
    first, then the rest of the master file's items by section (v2.34). Yes/no items are one row per section that
    names the ones that apply (12/4). `load_id` is the load that last changed the row (it opens that load in
    STP-7101). KeyError if unknown."""
    cols = ("section", "item", "value", "since", "load_id")
    attrs = {r[0]: (r[1], r[2]) for r in market_instrument(conn, symbol, day).rows}
    rows = _master_rows(conn, symbol, _as_of(conn, day))
    if not attrs:
        return Dataset(cols, ())
    flags = [i for i in _STATE_ITEMS[1:] if attrs[i][0] not in ("아니오",) and not attrs[i][0].startswith("없음")]
    listed = attrs["상장 여부"][0] == "상장"
    state = ", ".join(([] if listed else ["상장폐지"]) + [attrs[i][0].split(" (")[0] if i == "시장경고" else i
                                                          for i in flags]) or "정상"
    attrs["거래 상태"] = (state, max(attrs[i][1] for i in _STATE_ITEMS))
    last_load = rows[-1]["load_id"]
    out = [("기본", i, *attrs[i], last_load) for i in FORM_FIRST]
    for section, items in market_instrument_details(conn, symbol, rows[-1]["market"], _as_of(conn, day)):
        out += [(section, *item) for item in items]
    return Dataset(cols, tuple(out))


def market_instrument_history(conn: psycopg.Connection, symbol: str, day: dt.date | None = None) -> Dataset:
    """STP-7100: what changed in one code and when, newest first. The first row of a code is its first load."""
    from .codes import names
    rows = _master_rows(conn, symbol, _as_of(conn, day))
    groups = names(conn, "SECURITY_GROUP")
    out = [(rows[0]["valid_from"], "(첫 적재)", None, "전 항목", rows[0]["load_id"])] if rows else []
    for prev, row in zip(rows, rows[1:]):
        for item, col, show in _MASTER_ITEMS:
            if row[col] != prev[col]:
                out.append((row["valid_from"], item, _item_text(groups, col, show, prev[col]),
                            _item_text(groups, col, show, row[col]), row["load_id"]))
    out.sort(key=lambda r: r[0], reverse=True)
    return Dataset(("valid_from", "item", "before", "after", "load_id"), tuple(out))


def master_loads(conn: psycopg.Connection, date_from: dt.date | None = None, date_to: dt.date | None = None,
                 load_id: int | None = None) -> Dataset:
    """STP-7101: one row per `master load`, newest first."""
    return _q(conn, """
        select load_id, base_date, rows_total, rows_new, rows_changed, rows_delisted,
               left(kospi_sha256, 6) || '…/' || left(kosdaq_sha256, 6) || '…' as files, fetched_at
          from master_loads
         where (%(f)s::date is null or base_date >= %(f)s) and (%(t)s::date is null or base_date <= %(t)s)
           and (%(id)s::bigint is null or load_id = %(id)s)
         order by base_date desc""", {"f": date_from, "t": date_to, "id": load_id})


def master_load_changes(conn: psycopg.Connection, load_id: int, kind: str | None = None) -> Dataset:
    """STP-7101: the codes one load wrote, item by item: 신규 (first row), 변경, 빠짐 (listed false)."""
    from .codes import names
    if conn.execute("select 1 from master_loads where load_id = %s", (load_id,)).fetchone() is None:
        raise KeyError(f"없는 적재 번호예요: ML-{load_id}")
    groups = names(conn, "SECURITY_GROUP")
    cols = ", ".join(c for _, c, _ in _MASTER_ITEMS)
    cur = conn.execute(f"""
        select m.symbol, m.valid_from, {', '.join('m.' + c for _, c, _ in _MASTER_ITEMS)},
               p.master_id is not null as had_before, {', '.join('p.' + c + ' as p_' + c for _, c, _ in _MASTER_ITEMS)}
          from instrument_master m
          left join lateral (select master_id, {cols} from instrument_master x
                              where x.symbol = m.symbol and x.valid_from < m.valid_from
                              order by x.valid_from desc limit 1) p on true
         where m.load_id = %s order by m.symbol""", (load_id,))
    names_ = [c.name for c in cur.description]
    out = []
    for r in (dict(zip(names_, t)) for t in cur.fetchall()):
        if not r["had_before"]:
            change = "신규"
            items = [("(상장)", None, f"{r['valid_from']} 처음 보임")]
        elif not r["listed"]:
            change = "빠짐"
            items = [("상장 여부", "상장", "상장폐지 (파일에서 빠짐)")]
        else:
            change = "변경"
            items = [(item, _item_text(groups, col, show, r["p_" + col]), _item_text(groups, col, show, r[col]))
                     for item, col, show in _MASTER_ITEMS if r[col] != r["p_" + col]]
        if kind and kind != change:
            continue
        out += [(change, r["symbol"], r["name"], r["sec_group"], item, before, after) for item, before, after in items]
    return Dataset(("change", "symbol", "name", "sec_group", "item", "before", "after"), tuple(out))


# ---------- STP-3301 종목별 보조원장 ----------

def _event_day(ev) -> dt.date:
    return getattr(ev, "trade_date", None) or ev.date


def fvpl_subledger(ledger: Ledger, conn: psycopg.Connection, day: dt.date,
                   account_id: str = DEFAULT_ACCOUNT) -> tuple[Dataset, dict]:
    """1100 FVPL 주식과 1110 평가조정의 기준일 잔액을 종목으로 나눠요. 종목 합계는 시산표(STP-3300) 잔액과 같아야 해요.

    1100의 종목 몫은 기준일까지의 이벤트로 다시 만든 보유의 장부금액이에요. 1110은 마지막 평가 전표 한 장의 금액이라
    (앞 평가는 역분개로 지워요), 그 평가 때의 보유 수량 × 그날 종가 - 장부금액을 종목마다 다시 계산해요. 평가 뒤에
    사거나 판 종목은 두 값의 기준 시점이 달라서 "평가 뒤 매매"로 표시해요."""
    from .ledger import RevaluationEvent
    events = [ev for ev in ledger.events if _event_day(ev) <= day]

    def replay(evs):
        return Ledger.replay(evs, ledger.calendar, ledger.fees, ledger.instruments, ledger.settlement_cycle,
                             ledger.sell_cost_v2_from).positions()

    last = max((n for n, ev in enumerate(events) if isinstance(ev, RevaluationEvent)), default=None)
    at_val: dict[str, tuple[int, int, int]] = {}
    val_date = None
    if last is not None:
        val_date, closes = events[last].date, dict(events[last].closes)
        at_val = {s: (p.qty, closes[s], p.qty * closes[s] - p.book_cost)
                  for s, p in replay(events[:last + 1]).items()}
    now = replay(events)
    names = {s: (n, a) for s, n, a in conn.execute("select symbol, name, asset_type from instruments")}
    rows = []
    for s in set(now) | set(at_val):
        p = now.get(s)
        qty, cost = (p.qty, p.book_cost) if p else (0, 0)
        val_qty, close, adj = at_val.get(s, (0, None, 0))
        name, asset = names.get(s, (s, None))
        rows.append((s, name, asset, qty, cost, val_qty, close, adj, cost + adj,
                     f"{adj / cost * 100:+.2f}%" if cost else None, "평가 뒤 매매" if qty != val_qty else ""))
    rows.sort(key=lambda r: (-r[8], r[0]))
    gl = dict(conn.execute("""
        select l.account_code, sum(l.debit - l.credit) from journal_lines l
          join journal_entries e on e.entry_id = l.entry_id
         where e.date <= %s and e.account_id = %s and l.account_code in ('1100', '1110')
         group by l.account_code""", (day, account_id)).fetchall())
    sub = {"1100": sum(r[4] for r in rows), "1110": sum(r[7] for r in rows)}

    def tie(code):
        g = gl.get(code, 0)
        return f"일치 {g:,}" if g == sub[code] else f"차이 {g - sub[code]:,} (시산표 {g:,})"
    return (Dataset(("symbol", "instrument_name", "asset_type", "qty", "book_cost", "val_qty", "close", "valuation",
                     "carrying", "val_rate", "note"), tuple(rows)),
            {"day": day.isoformat(), "tie_1100": tie("1100"), "tie_1110": tie("1110"),
             "val_date": val_date.isoformat() if val_date else "평가 전",
             "ok": "예" if all(gl.get(c, 0) == sub[c] for c in sub) else "아니요"})


def symbol_cost_moves(conn: psycopg.Connection, symbol: str, day: dt.date,
                      account_id: str = DEFAULT_ACCOUNT) -> Dataset:
    """한 종목의 1100 변동: 매매일마다 수량과 장부금액이 얼마나 늘고 줄었는지와 쌓인 잔고, 최근 것부터."""
    return _q(conn, """
        select x.trade_date, x.event_seq as seq, e.event_type, x.qty_delta, x.cost_delta,
               sum(x.qty_delta) over w as qty_after, sum(x.cost_delta) over w as cost_after, x.realized_pnl
          from position_ledger x join ledger_events e on e.seq = x.event_seq
         where x.symbol = %(s)s and x.trade_date <= %(d)s and x.account_id = %(a)s
        window w as (order by x.event_seq, x.id)
         order by x.event_seq desc, x.id desc""", {"s": symbol, "d": day, "a": account_id})


# ---------- 채권: STP-7100 채권 탭 · STP-7102 채권 현금흐름 · STP-1420 채권 보유 (R-134~R-139) ----------

def _next_coupon(flows, day: dt.date) -> dt.date | None:
    """`day`가 든 이자 기간의 약정 지급일 (만기일부터는 없음)."""
    return next((f.period_end for f in flows if f.period_start <= day < f.period_end), None)


def _years_left(issue, day: dt.date) -> str:
    from . import bonds
    if day >= issue.maturity:
        return "만기 지남"
    return f"{float(bonds.remaining_years(issue, day)):.2f}년"


def bond_issue_list(conn: psycopg.Connection, day: dt.date, keyword: str | None = None) -> Dataset:
    """STP-7100 채권 탭: 등록한 채권 종목(가장 나중 버전)과 그날의 잔존만기·호가단위·다음 이자지급일."""
    from . import bond_issues, bonds
    versions = dict(conn.execute("select isin, max(version) from bond_issues group by isin").fetchall())
    key = (keyword or "").strip().lower()
    rows = []
    for isin, (issue, flows) in bond_issues.load_all(conn).items():
        if key and key not in isin.lower() and key not in issue.name.lower():
            continue
        live = day < issue.maturity
        rows.append((isin, issue.name, issue.bond_class, issue.coupon_rate, issue.interest_months, issue.issue_date,
                     issue.maturity, _years_left(issue, day), bonds.tick_size(issue, day) if live else None,
                     _next_coupon(flows, day), versions[isin], day))
    return Dataset(("symbol", "name", "bond_class", "coupon_rate", "interest_months", "issue_date", "maturity_date",
                    "remaining", "tick", "next_coupon", "version", "as_of"), tuple(rows))


def bond_terms(conn: psycopg.Connection, isin: str, day: dt.date) -> Dataset:
    """STP-7100 채권 탭·STP-7102: 종목의 발행 조건과 거래 규칙을 한 줄에 항목 하나씩 (구분 · 항목 · 값)."""
    from . import asset_rules, bond_issues, bonds
    from .codes import names
    from .instruments import AssetType
    issue, flows = bond_issues.load(conn, isin)       # 없는 종목이면 BondError
    rule = asset_rules.rule_for(AssetType.BOND, day)
    hist = bond_issues.history(conn, isin)
    latest = max(hist, key=lambda h: h[0])
    live = day < issue.maturity
    per_10k = "없음"
    if live and day >= flows[0].period_start:
        f = bonds.period_on(flows, day)
        per_10k = f"{float(f.interest * (day - f.period_start).days / f.days):.4f}원 (그날 결제 기준)"
    rows = [
        ("발행 조건", "종목번호", isin), ("발행 조건", "종목명", issue.name),
        ("발행 조건", "채권 분류", names(conn, "BOND_CLASS").get(issue.bond_class, issue.bond_class)),
        ("발행 조건", "발행일", issue.issue_date.isoformat()), ("발행 조건", "만기일", issue.maturity.isoformat()),
        ("발행 조건", "표면이율", f"연 {issue.coupon_rate.normalize():f}%"),
        ("발행 조건", "이자 지급 주기", f"{issue.interest_months}개월"),
        ("발행 조건", "이자 유형", names(conn, "BOND_INTEREST_TYPE").get(issue.interest_type, issue.interest_type)),
        ("발행 조건", "일수 계산", names(conn, "BOND_DAY_COUNT").get(issue.day_count, issue.day_count)),
        ("기준일 값", "잔존만기", _years_left(issue, day)),
        ("기준일 값", "호가단위", f"{bonds.tick_size(issue, day).normalize():f}원" if live else "만기 지남"),
        ("기준일 값", "다음 이자지급일", (_next_coupon(flows, day) or issue.maturity).isoformat() if live else "없음"),
        ("기준일 값", "액면 1만원당 경과이자", per_10k),
        ("거래 규칙", "수량 단위", f"액면 {rule.qty_unit:,}원"),
        ("거래 규칙", "가격 기준", f"액면 {rule.price_base:,}원당 원 (경과이자 포함)"),
        ("거래 규칙", "결제", "당일 결제" if rule.settle_days == 0 else f"T+{rule.settle_days}"),
        ("등록", "버전", f"{latest[0]} (이력 {len(hist)}건)"), ("등록", "출처", latest[4]),
    ]
    if latest[5]:
        rows.append(("등록", "정정 사유", latest[5]))
    return Dataset(("section", "item", "value"), tuple(rows))


def bond_cashflow_rows(conn: psycopg.Connection, isin: str, calendar, day: dt.date, face: int = 10_000) -> Dataset:
    """STP-7102: 회차별 이자 기간·지급일과 액면 `face`가 받는 이자·원금. 실제 지급일은 영업일 달력으로 정하고,
    그 해 휴장일을 아직 모르면 비워 둬요. 상태는 기준일로 가려요(지급일 지남 · 이번 기간 · 예정)."""
    from . import bond_issues, bonds
    from .calendar import CalendarNotLoadedError
    issue, flows = bond_issues.load(conn, isin)
    bonds.check_face(face)
    rows = []
    for f in flows:
        try:
            pay = bonds.pay_date(f, calendar)
        except CalendarNotLoadedError:
            pay = None
        state = "지급일 지남" if f.period_end <= day else "이번 기간" if f.period_start <= day else "예정"
        rows.append((isin, day, f.seq, f.period_start, f.period_end, f.days, pay, bonds.coupon_amount(f, face),
                     bonds.principal_amount(f, face), state))
    return Dataset(("symbol", "as_of", "seq", "period_start", "period_end", "days", "pay_date", "interest", "principal", "state"),
                   tuple(rows))


def bond_holdings(books, day: dt.date) -> Dataset:
    """STP-1420: 이 계좌의 채권 보유. 장부금액은 경과이자를 뺀 취득원가이고, 미수수익은 이번 이자 기간에 잡은 금액,
    받을 이표는 이자 기간이 끝났는데 아직 들어오지 않은 이자예요. 평균단가는 액면 1만원당 장부금액."""
    from . import bond_issues
    issues = bond_issues.load_all(books.conn)
    rows = []
    for sym, p in sorted(books.ledger.bond_positions().items()):
        issue, flows = issues[sym]
        avg = round2(Decimal(p.book_cost) * 10_000 / p.face) if p.face else None
        rows.append((sym, issue.name, p.face, p.book_cost, avg, p.accrued, p.coupon_due, issue.coupon_rate,
                     _next_coupon(flows, day), issue.maturity, _years_left(issue, day)))
    return Dataset(("symbol", "name", "face", "book_cost", "avg_price", "accrued", "coupon_due", "coupon_rate",
                    "next_coupon", "maturity_date", "remaining"), tuple(rows))


def bond_position_moves(conn: psycopg.Connection, account_id: str, symbol: str) -> Dataset:
    """STP-1420: 한 종목의 채권 보유 원장 (채권 이벤트마다 한 줄, 최근 것이 위)과 그때까지의 누계."""
    return _q(conn, """
        select date, kind, ref_id, face_delta, cost_delta, accrued_delta, realized_pnl, interest, tax,
               sum(face_delta) over w as face, sum(cost_delta) over w as book_cost, sum(accrued_delta) over w as accrued,
               event_seq
          from bond_position_ledger where account_id = %s and symbol = %s
        window w as (order by id) order by id desc""", (account_id, symbol))


def valuation_price_rows(conn: psycopg.Connection, date_from: dt.date, date_to: dt.date, symbol: str | None = None,
                         status: str | None = None) -> Dataset:
    """STP-2310: 기간에 받은 평가가격마다 한 줄. `used`는 그 종목·기준일에 평가가 쓰는 가격(채택된 것 가운데 출처가 가장
    앞서고 가장 나중에 받은 것)이고, 전일 대비는 그 기준일 전의 채택 가격과의 차이예요."""
    from . import valuation_prices as vp
    found = vp.prices(conn, symbol=(symbol or "").strip().upper() or None, date_from=date_from, date_to=date_to)
    names = dict(conn.execute("select symbol, name from instruments where asset_type = 'BOND'"))
    picked, before = {}, {}
    for p in found:
        key = (p.symbol, p.base_date)
        if key not in picked:
            picked[key] = vp.chosen(conn, [p.symbol], p.base_date).get(p.symbol)
            before[key] = vp.last_before(conn, p.symbol, p.base_date)
    rows = []
    for p in found:
        if status and p.status != status:
            continue
        key = (p.symbol, p.base_date)
        prev = before[key]
        change = round2((p.price - prev.price) * 100 / prev.price) if prev else None
        rows.append((p.price_id, p.base_date, p.symbol, names.get(p.symbol), p.price, p.price_type, p.source, p.fv_level,
                     p.status, "Y" if picked[key] and picked[key].price_id == p.price_id else "N",
                     prev.price if prev else None, change, p.note, p.received_by, p.received_at,
                     "자동" if p.auto_accepted else p.decided_by, p.reason))
    return Dataset(("price_id", "base_date", "symbol", "name", "price", "price_type", "source", "fv_level", "status", "used",
                    "prev_price", "change_pct", "note", "received_by", "received_at", "decided_by", "reason"), tuple(rows))


def bond_book_holdings(books) -> Dataset:
    """STP-1420 장부별 탭 (R-144~R-146): 장부 × 종목마다 한 줄. 장부금액은 FVPL 장부는 취득원가, 상각후원가·FVOCI
    장부는 상각후원가(매수 수수료와 지금까지의 상각 포함)예요. 유효이자율은 상각후원가·FVOCI 장부에만 있어요."""
    from . import allocation, bond_issues
    mine = allocation.books(books.conn, account_id=books.account_id)
    cols = ("row_key", "book_id", "book_name", "purpose", "symbol", "name", "face", "book_cost", "avg_price", "accrued",
            "coupon_due", "eir_rate", "amortized")
    if not mine:
        return Dataset(cols, ())
    bonds_of = allocation.book_ledger(books.conn, books.ledger, books.account_id).bonds
    issues = bond_issues.load_all(books.conn)
    rows = []
    for b in mine:
        sub = bonds_of.subs.get(b.book_id)
        for sym, p in sorted(sub.bond_positions().items()) if sub is not None else ():
            if not (p.face or p.receivable):
                continue
            cost = bonds_of.cost(b.book_id, sym)
            basis = bonds_of.basis.get((b.book_id, sym))
            rows.append((f"{b.book_id}:{sym}", b.book_id, b.name, b.purpose, sym, issues[sym][0].name, p.face, cost,
                         round2(Decimal(cost) * 10_000 / p.face) if p.face else None, p.accrued, p.coupon_due,
                         basis.rate if basis else None, cost - p.book_cost if b.purpose != "FVPL" else None))
    return Dataset(cols, tuple(rows))


def bond_book_entries(books, book_id: str, symbol: str) -> Dataset:
    """STP-1420 장부별 탭: 한 장부가 한 채권 종목으로 낸 장부 전표의 줄 (최근 것이 위). 평가 전표는 장부의 채권 전체를
    한 번에 평가하니 종목이 비어 있고, 여기에는 나오지 않아요."""
    from . import allocation
    from .journal_templates import KIND_NAMES
    names = dict(books.conn.execute("select code, name from accounts_chart_v"))
    bl = allocation.book_ledger(books.conn, books.ledger, books.account_id)
    rows = [(e.date, e.kind, KIND_NAMES.get(e.kind, e.kind), e.source_id, ln.code, names.get(ln.code), ln.debit, ln.credit)
            for e in bl.entries if e.book_id == book_id and e.symbol == symbol
            for ln in e.lines]
    return Dataset(("date", "kind", "kind_name", "ref_id", "account_code", "account_name", "debit", "credit"),
                   tuple(reversed(rows)))


BOND_ORDER_STATUS_NAMES = {"ACCEPTED": "접수", "PARTIAL": "일부 체결", "FILLED": "체결", "CANCELED": "취소",
                           "REJECTED": "거부", "UNKNOWN": "결과 미확인"}


def bond_order_rows(books, date_from: dt.date, date_to: dt.date) -> Dataset:
    """STP-1240: 기간의 채권 결재 요청과 그 요청으로 나간 주문, 요청 없이 나간 주문(샘플·시험)의 지금 상태.
    주문금액은 액면 × 지정가 ÷ 10,000 (경과이자 포함). 진행은 나간 주문이 있으면 주문 상태, 없으면 요청 상태예요."""
    from . import approval, bond_approval, bond_orders, bonds
    names = dict(books.conn.execute("select symbol, name from instruments where asset_type = 'BOND'"))
    book_names = dict(books.conn.execute("select book_id, name from ledger_books where account_id = %s", (books.account_id,)))
    placed = {o.client_id: o for o in bond_orders.orders(books)}
    rows, seen = [], set()

    def row(key, no, day, symbol, side, face, price, book, status, state, by, approver, reason, o):
        return (key, no, day, symbol, names.get(symbol), side.value, face, price, bonds.trade_amount(face, price), book,
                book_names.get(book), o.filled_face if o else 0, o.remaining if o else 0, status, state, by, approver,
                reason, o.client_id if o else None, o.order_no if o else None)

    for r in bond_approval.requests(books.conn, account_id=books.account_id, date_from=date_from, date_to=date_to):
        o = placed.get(r.client_id)
        seen.add(r.client_id)
        state = BOND_ORDER_STATUS_NAMES[o.status] if o and o.outcome == "ACCEPTED" else approval.STATUSES[r.status]
        rows.append(row(str(r.key), r.request_no, r.trade_date, r.symbol, r.side, r.face, r.price, r.book_id, r.status,
                        state, r.created_by, r.approved_by, r.last_reason, o))
    for o in placed.values():
        if o.client_id not in seen and date_from <= o.trade_date <= date_to:
            rows.append(row(o.client_id, None, o.trade_date, o.symbol, o.side, o.face, o.price, o.book_id, None,
                            BOND_ORDER_STATUS_NAMES[o.status], None, None, None, o))
    rows.sort(key=lambda x: (x[2], x[1] is None, x[1] or 0, x[0]), reverse=True)
    return Dataset(("request_key", "request_no", "trade_date", "symbol", "name", "side", "face", "limit_price", "amount",
                    "book_id", "book_name", "filled_face", "remaining", "status", "state", "created_by", "approved_by",
                    "last_reason", "client_id", "order_no"), tuple(rows))


def bond_order_fills(conn: psycopg.Connection, account_id: str, client_id: str) -> Dataset:
    """STP-1240: 한 채권 주문의 체결마다 한 줄. 결제금액은 그 체결로 예치금이 움직인 금액(매수는 −)."""
    return _q(conn, """
        select b.ref_id as exec_id, b.date, b.kind as side, abs(b.face_delta) as face, (e.payload ->> 'price')::numeric as price,
               floor(abs(b.face_delta) * (e.payload ->> 'price')::numeric / 10000)::bigint as amount,
               (e.payload ->> 'accrued')::bigint as accrued, (e.payload ->> 'commission')::bigint as commission,
               b.tax, b.realized_pnl,
               (select sum(c.amount) from cash_ledger c where c.account_id = b.account_id and c.ref_id = b.ref_id)::bigint as cash
          from bond_position_ledger b join ledger_events e on e.seq = b.event_seq
         where b.account_id = %s and b.kind in ('BUY', 'SELL') and b.ref_id like %s order by b.id""",
              (account_id, client_id.replace("%", "") + "-%"))
