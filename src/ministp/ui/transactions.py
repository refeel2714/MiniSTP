"""Read transactions by id. Every one only reads; the DB session is read-only too."""
import datetime as dt
import re
from dataclasses import dataclass, field
from decimal import Decimal
from functools import cached_property
from pathlib import Path

import psycopg

from .. import queries as q
from ..calendar import BusinessCalendar
from ..fees import FeeSchedule
from ..ledger import NavEvent
from ..ops import GATE_DAYS, Books, GateStatus, gate_status, load_books, load_instruments, stored_open_orders
from ..queries import Dataset
from ..store import DEFAULT_ACCOUNT


class TxError(ValueError):
    pass


@dataclass
class TxContext:
    conn: psycopg.Connection
    calendar: BusinessCalendar
    fees: FeeSchedule
    today: dt.date
    account_id: str = DEFAULT_ACCOUNT   # the account the screens are looking at (계좌 선택, 화면 공통)
    master_dir: Path | None = None      # R-115: 종목 마스터 폴더 (샘플 DB는 없음)
    dart_key: str = ""                  # R-118: MINISTP_DART_KEY. Never saved, never shown
    dart_dir: Path | None = None        # where the DART 고유번호 list is kept (data/dart)
    dart_download: object = None        # (url) -> bytes; tests pass a fake
    books_cache: object = None          # ops.BooksCache: the screen server keeps a replayed ledger while its events stand
    server: dict = field(default_factory=dict)   # STP-0700: 이 화면 서버의 환경·처리 버튼·증권사 연결
    now: object = None                  # () -> 화면 서버의 '지금'. 샘플 DB(지난날)는 그날 장 마감 뒤예요

    def moment(self) -> dt.datetime:
        """장중·주문일을 가르는 '지금': 화면 서버의 시계. 시계가 없으면 오늘 + 벽시계 시각."""
        return self.now() if self.now else dt.datetime.combine(self.today, dt.datetime.now().time())

    @cached_property
    def books(self) -> Books:
        from ..master import Listing, MasterError, listing_for
        try:
            listing = listing_for(self.conn, self.master_dir, self.today)
        except (MasterError, OSError, ValueError):   # 화면은 계속 열리고, 원장에 없는 종목만 찾지 못해요
            listing = Listing()
        if self.books_cache is not None:
            return self.books_cache.load(self.conn, self.calendar, self.fees, self.account_id, listing=listing)
        return load_books(self.conn, self.calendar, self.fees, self.account_id, listing=listing)

    def books_of(self, account_id: str) -> Books:
        """Another account's books for a screen that reads several accounts (no market master, as before)."""
        if self.books_cache is not None:
            return self.books_cache.load(self.conn, self.calendar, self.fees, account_id)
        return load_books(self.conn, self.calendar, self.fees, account_id)


@dataclass(frozen=True)
class TxResult:
    datasets: dict[str, Dataset]
    meta: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Tx:
    tx_id: str
    title: str
    params: dict[str, str]  # name -> date | text | int | bool
    run: object             # (TxContext, params) -> TxResult


def _date(v):
    return dt.date.fromisoformat(v) if isinstance(v, str) else v


COERCE = {"date": _date, "text": str, "int": int, "bool": lambda v: v in (True, "true", "1", "on", 1), "secret": str}


def _holdings(c: TxContext, p) -> TxResult:
    """보유는 오늘 `run`이 받은 현재가로 평가해요 (R-68). `run`이 꺼져 있으면 가장 최근 종가로."""
    from ..quotes import latest_quotes
    quotes, now = latest_quotes(c.conn, c.today), dt.datetime.now()
    base = q.holdings(c.conn, p.get("day") or c.today, c.account_id)
    view = q.holdings_view(base, c.books.ledger, quotes, now, c.books.listing)
    symbols = [r[view.columns.index("symbol")] for r in view.rows]
    return TxResult({"main": view, "mix": q.holdings_mix(view)},
                    {"basis": q.valuation_basis(c.books.ledger, symbols, quotes, now, c.books.listing)})


def _cash(c: TxContext, p) -> TxResult:
    return TxResult({"main": q.cash_summary(c.books.ledger, stored_open_orders(c.books, c.today))})


def _capacities(c: TxContext, p) -> TxResult:
    return TxResult({"main": q.capacity_by_symbol(c.books, c.today)})


def _listed_symbols(c: TxContext, p) -> TxResult:
    return TxResult({"main": q.listed_symbols(c.books)})


def _order_check(c: TxContext, p) -> TxResult:
    if not p.get("symbol"):
        raise TxError("종목코드를 넣어 주세요")
    side = (p.get("side") or "BUY").upper()
    if side not in ("BUY", "SELL"):
        raise TxError(f"매매구분은 BUY 또는 SELL이에요: {side}")
    try:
        ds = q.order_check(c.books, c.today, p["symbol"], side, p.get("qty") or 0, p.get("limit_price"))
    except KeyError as e:
        raise TxError(e.args[0]) from e
    r = ds.records()[0]
    return TxResult({"main": ds}, {"ok": r["ok"], "reason_text": r["reason_text"]})


def _blotter(c: TxContext, p) -> TxResult:
    orders = q.order_blotter(c.conn, p.get("day") or c.today, c.account_id)
    return TxResult({"main": q.blotter_view(orders, c.books.ledger, c.today)})


def _find_orders(c: TxContext, p) -> TxResult:
    """바로 가기 창(Ctrl+K)의 주문·체결 찾기: 지금 계좌의 주문을 번호·증권사 주문번호·종목으로. 고르면 STP-1200 그날의 그 주문."""
    ds = q.find_orders(c.conn, p.get("q") or "", c.account_id)
    return TxResult({"main": ds}, {"found": len(ds.rows)})


def _order(c: TxContext, p) -> TxResult:
    if not p.get("client_id"):
        raise TxError("내부 주문번호가 필요해요")
    try:
        d = q.order_detail(c.conn, c.books.ledger, p["client_id"], c.today, c.account_id)
    except KeyError as e:
        raise TxError(e.args[0]) from e
    r = q.order_request(c.conn, c.books.ledger, p["client_id"], c.today, c.account_id)
    head = r.request.records()[0] if r.request.rows else {}
    extra = (head.get("request_no"), head.get("order_type"), head.get("status"), head.get("amount"), head.get("fill_rate"))
    order = Dataset((*d.order.columns, "request_no", "order_type", "request_status", "request_amount", "fill_rate"),
                    tuple((*row, *extra) for row in d.order.rows))
    return TxResult({"order": order, "fills": d.fills, "lines": r.lines})


# 자산 탭이 대사 줄을 가르는 상품 유형: 종목 줄은 그 종목의 유형, 채권 항목은 채권, 체결 수량(일자 줄)은 거래소 주식·ETF·ETN,
# 예수금처럼 계좌 전체인 줄은 비워 둬서 어느 탭에서나 보여요
_RECON_ASSET = {"BOND_FACE": "BOND", "BOND_EXEC_FACE": "BOND", "EXEC_QTY": "STOCK,ETF,ETN"}


def _recon(c: TxContext, p) -> TxResult:
    ds = q.recon_history(c.conn, p.get("date_from"), p.get("date_to"), p.get("kind") or "DAILY_RECON",
                         bool(p.get("only_breaks")), c.account_id)
    item, key = ds.columns.index("item"), ds.columns.index("key")
    keys = sorted({r[key] for r in ds.rows if r[item] not in _RECON_ASSET})
    kinds = dict(c.conn.execute("select symbol, asset_type from instruments where symbol = any(%s)", (keys,)).fetchall()) if keys else {}
    rows = tuple((*r, _RECON_ASSET.get(r[item]) or kinds.get(r[key])) for r in ds.rows)
    return TxResult({"main": Dataset((*ds.columns, "asset_type"), rows)})


MAX_CALENDAR_DAYS = 800   # 달력 보기는 두 해 남짓까지


def _gate(c: TxContext) -> GateStatus:
    """R-74 gate of the account in view, as of the last day that was closed (the numbers every screen shows)."""
    last = max((ev.date for ev in c.books.ledger.events if isinstance(ev, NavEvent)), default=None)
    return gate_status(c.conn, c.calendar, c.books.ledger, last, c.account_id) if last else GateStatus(0, None, None, None)


def _recon_days(c: TxContext, p) -> TxResult:
    f, t = p.get("date_from"), p.get("date_to")
    if f and (t or c.today) < f:
        raise TxError("시작일이 종료일보다 늦어요")
    if f and ((t or c.today) - f).days > MAX_CALENDAR_DAYS:
        raise TxError("달력은 두 해까지만 그려요. 기간을 줄여 주세요")
    ds = q.recon_calendar(c.conn, c.calendar, c.today, f, t, p.get("kind") or "DAILY_RECON", c.account_id)
    ran = [r for r in ds.records() if r["items"] is not None]   # newest first
    # The day to open with: the latest one that still has a break to judge, else the latest run.
    opens = next((r for r in ran if r["open_breaks"]), ran[0] if ran else None)
    gate = _gate(c)
    meta = {"clean_streak": gate.streak, "gate_left": max(0, GATE_DAYS - gate.streak), "gate_sell": gate.sell_text()}
    if opens:
        meta["selected"] = opens["date"].isoformat()
    return TxResult({"main": ds}, meta)


def _integrity(c: TxContext, p) -> TxResult:
    ds = q.integrity_checks(c.conn, c.calendar, c.fees, load_instruments(c.conn), c.account_id)
    breaks = [r["key"] for r in ds.records() if r["result"] != q.RESULT_TEXT[True]]
    meta = {"all_ok": not breaks, "breaks": len(breaks)}
    if breaks:
        meta["selected"] = breaks[0]   # open on what is wrong
    return TxResult({"main": ds}, meta)


def _integrity_rows(c: TxContext, p) -> TxResult:
    if not p.get("title"):
        raise TxError("점검 항목이 필요해요")
    try:
        check, rows = q.integrity_compared(c.conn, p["title"], c.calendar, c.fees, load_instruments(c.conn),
                                           c.account_id)
    except KeyError as e:
        raise TxError(e.args[0]) from e
    return TxResult({"check": check, "rows": rows})


def _nav(c: TxContext, p) -> TxResult:
    ds = q.nav_series(c.books.ledger, p.get("date_from"), p.get("date_to"))
    gate = _gate(c)
    return TxResult({"main": ds}, {"clean_streak": gate.streak, "gate_days": GATE_DAYS, "gate_sell": gate.sell_text()})


def _nav_changes(c: TxContext, p) -> TxResult:
    ds = q.nav_change_days(c.books.ledger, p.get("date_from"), p.get("date_to"))
    off = [r["date"] for r in ds.records() if r["unexplained"]]
    meta = {"all_explained": not off, "unexplained_days": len(off)}
    if off:
        meta["selected"] = off[0].isoformat()   # the latest day with a won no entry explains
    return TxResult({"main": ds}, meta)


def _nav_bridge(c: TxContext, p) -> TxResult:
    if not p.get("date"):
        raise TxError("기준일이 필요해요")
    try:
        return TxResult({"main": q.nav_change_bridge(c.books.ledger, p["date"])})
    except KeyError as e:
        raise TxError(e.args[0]) from e


PERIOD_DAYS = {"30일": 30, "60일": 60, "90일": 90, "1년": 365}


def _span(c: TxContext, p) -> tuple[dt.date | None, dt.date | None]:
    """조회 기간: 시작일을 넣으면 그대로, 비워 두면 '기간'(30일·60일·90일·1년)만큼 종료일(없으면 오늘)에서 거슬러 가요.
    '전체'는 원장을 시작한 날부터예요."""
    days = PERIOD_DAYS.get(p.get("period") or "")
    if p.get("date_from") or not days:
        return p.get("date_from"), p.get("date_to")
    to = p.get("date_to") or c.today
    return to - dt.timedelta(days=days - 1), to


def _price_symbols(c: TxContext, p) -> TxResult:
    from ..pricecheck import BAD, WARN, PriceRules
    ds = q.price_trend_symbols(c.books.ledger, *_span(c, p))
    rules = PriceRules()
    meta = {"warn_change": q._pct(rules.warn_change), "limit_change": q._pct(rules.limit_change),
            "warn_exec_gap": q._pct(rules.warn_exec_gap)}
    rows = ds.records()
    opens = next((r for r in rows if r["level"] == BAD), None) or next((r for r in rows if r["level"] == WARN), None)
    if opens:
        meta["selected"] = opens["symbol"]      # a symbol with a close to look at in the period
    return TxResult({"main": ds}, meta)


def _price_rows(c: TxContext, p) -> TxResult:
    if not p.get("symbol"):
        raise TxError("종목코드가 필요해요")
    ds = q.price_trend_rows(c.books.ledger, p["symbol"], p.get("date_from"), p.get("date_to"))
    closes = [(r["close"], r["date"]) for r in ds.records()]
    meta = {}
    if closes:
        (hi, hi_day), (lo, lo_day) = max(closes), min(closes)
        meta = {"high": f"{hi:,} ({hi_day:%m-%d})", "low": f"{lo:,} ({lo_day:%m-%d})"}
    return TxResult({"main": ds}, meta)


def _returns(c: TxContext, p) -> TxResult:
    ds = q.return_months(c.books.ledger, *_span(c, p))
    periods = q.return_periods(c.books.ledger)
    meta = {k: f"{v:+.2f}%" for k, v in periods.items() if k != "last_date" and v is not None}
    if periods:
        meta["last_date"] = periods["last_date"].isoformat()
    return TxResult({"main": ds}, meta)


def _return_days(c: TxContext, p) -> TxResult:
    if not p.get("month"):
        raise TxError("월이 필요해요")
    try:
        return TxResult({"main": q.return_month_days(c.books.ledger, p["month"], p.get("date_from"),
                                                     p.get("date_to"))})
    except ValueError as e:
        raise TxError(e.args[0]) from e


def _close_days(c: TxContext, p) -> TxResult:
    from ..closeboard import DAY_BAD
    ds = q.close_days(c.conn, c.calendar, c.fees, c.today, p.get("date_from"), p.get("date_to"), c.account_id)
    return TxResult({"main": ds}, {"attention_days": sum(r["state"] == DAY_BAD for r in ds.records())})


def _close_steps(c: TxContext, p) -> TxResult:
    if not p.get("date"):
        raise TxError("영업일이 필요해요")
    try:
        steps = q.close_steps(c.conn, c.calendar, c.fees, c.today, p["date"], c.account_id)
    except KeyError as e:
        raise TxError(e.args[0]) from e
    # R-161: 그날 앞에 일 마감을 하지 않은 영업일 ('오늘' 홈이 지금 할 일로 알려요)
    from ..ops import OpsError, days_text, missed_days
    try:
        missed = missed_days(c.books, min(p["date"], c.today))
    except (OpsError, LookupError, ValueError):   # 원장 검증에 실패한 장부: 단계 표가 그 까닭을 보여 주니 빠진 날 알림만 쉬어요
        missed = []
    return TxResult({"main": steps}, {"missed": days_text(missed) if missed else "", "missed_count": len(missed),
                                      "missed_first": missed[0].isoformat() if missed else "",
                                      "missed_last": missed[-1].isoformat() if missed else ""})


def _events(c: TxContext, p) -> TxResult:
    return TxResult({"main": q.ledger_events(c.conn, p.get("date_from"), p.get("date_to"),
                                             p.get("event_type"), p.get("symbol"), p.get("seq"), c.account_id)})


def _trace(c: TxContext, p) -> TxResult:
    if p.get("seq") is None:
        raise TxError("seq가 필요해요")
    try:
        t = q.event_trace(c.conn, p["seq"], c.account_id)
    except KeyError as e:
        raise TxError(str(e)) from e
    return TxResult({"event": t.event, "positions": t.positions, "cash": t.cash})   # its journal: STP3200R02


def _as(ds: Dataset, columns: tuple[str, ...]) -> Dataset:
    """같은 화면이 계좌 보기와 장부 보기를 함께 쓰도록 열을 맞춰요: 없는 열은 빈 값."""
    return Dataset(columns, tuple(tuple(r.get(k) for k in columns) for r in ds.records()))


def _journal_events(c: TxContext, p) -> TxResult:
    bl, want = _book_view(c, p)
    if bl is not None:
        return _book_events(c, p, bl, want)
    ds = q.journal_events(c.conn, p.get("date_from"), p.get("date_to"), p.get("event_type"), p.get("symbol"),
                          p.get("seq"), c.account_id)
    return TxResult({"main": _as(ds, EVENT_LIST_COLUMNS)}, {"view": _view_label(None, None)})


def _journal(c: TxContext, p) -> TxResult:
    if p.get("seq") is None:
        raise TxError("seq가 필요해요")
    bl, want = _book_view(c, p)
    if bl is not None:
        return _book_event_journal(c, p, bl, want)
    try:
        journal, balanced = q.event_journal(c.conn, p["seq"], c.account_id)
    except KeyError as e:
        raise TxError(str(e)) from e
    return TxResult({"journal": _numbered(_as(journal, JOURNAL_VIEW_COLUMNS), _exec_labels(c))},
                    {"balanced": balanced, "view": _view_label(None, None)})


def _trial(c: TxContext, p) -> TxResult:
    day = p.get("day") or c.today
    bl, want = _book_view(c, p)
    if bl is not None:
        return _book_trial(c, day, bl, want)
    ds, meta = q.trial_balance(c.conn, day, c.account_id)
    return TxResult({"main": _as(ds, TRIAL_COLUMNS)}, {**meta, "view": _view_label(None, None), "oci": None})


def _subledger(c: TxContext, p) -> TxResult:
    day = p.get("day") or c.today
    bl, want = _book_view(c, p, upto=day, one=True)
    if bl is not None:
        return _book_subledger(c, day, bl, want)
    ds, meta = q.fvpl_subledger(c.books.ledger, c.conn, day, c.account_id)
    return TxResult({"main": _as(ds, SUBLEDGER_COLUMNS)}, {**meta, "view": _view_label(None, None)})


def _subledger_moves(c: TxContext, p) -> TxResult:
    if not p.get("symbol"):      # 왼쪽 목록에서 종목을 고르면 오는 조회예요: 종목 없이 부르면 500이 아니라 사유를
        raise TxError("종목을 골라 주세요")
    day = p.get("day") or c.today
    bl, want = _book_view(c, p, upto=day, one=True)
    if bl is not None:
        return _book_cost_moves(c, p["symbol"], bl, want)
    ds = q.symbol_cost_moves(c.conn, p["symbol"], day, c.account_id)
    return TxResult({"main": _as(ds, ds.columns + ("book",))})


def _journal_templates(c: TxContext, p) -> TxResult:
    from ..journal_master import Book
    book = Book(c.conn)
    gaps = book.conflicts(c.today) if not book.empty else []
    return TxResult({"main": q.journal_templates(c.conn, c.today)},
                    {"day": c.today.isoformat(),
                     "check": ("확인 필요: " + " / ".join(gaps[:3]) + (f" 외 {len(gaps) - 3}건" if len(gaps) > 3 else ""))
                     if gaps else "문제 없음"})


def _journal_template_history(c: TxContext, p) -> TxResult:
    if not p.get("code"):
        raise TxError("분개 모형 코드가 필요해요")
    return TxResult({"main": q.journal_template_history(c.conn, p["code"], c.today)})


def _chart_accounts(c: TxContext, p) -> TxResult:
    return TxResult({"main": q.chart_accounts(c.conn, c.today)}, {"day": c.today.isoformat()})


def _chart_account_history(c: TxContext, p) -> TxResult:
    if not p.get("code"):
        raise TxError("계정코드가 필요해요")
    return TxResult({"main": q.chart_account_history(c.conn, p["code"])})


def _chart_account_uses(c: TxContext, p) -> TxResult:
    if not p.get("code"):
        raise TxError("계정코드가 필요해요")
    return TxResult({"main": q.chart_account_uses(c.conn, p["code"], c.today)})


def _journal_template_lines(c: TxContext, p) -> TxResult:
    if not p.get("code"):
        raise TxError("분개 모형 코드가 필요해요")
    try:
        company = c.conn.execute("select company_id from trading_accounts where account_id = %s",
                                 (c.account_id,)).fetchone()
        lines, meta = q.journal_template_lines(p["code"], c.conn, company[0] if company else None, c.today, c.fees,
                                               p.get("version"))
    except KeyError as e:
        raise TxError(e.args[0]) from e
    return TxResult({"main": lines}, meta)


def _instruments(c: TxContext, p) -> TxResult:
    return TxResult({"main": q.instrument_master(c.books)})


def _market(c: TxContext, p) -> TxResult:
    if p.get("asset_class") and p["asset_class"] not in q.ASSET_CLASSES:
        raise TxError(f"없는 자산 구분이에요: {p['asset_class']} ({', '.join(q.ASSET_CLASSES)})")
    ds, meta = q.market_instruments(c.conn, p.get("date"), p.get("market"), p.get("sec_group"), p.get("state"),
                                    p.get("keyword"), p.get("registered_only", False), p.get("asset_class"))
    return TxResult({"main": ds}, meta)


def _market_one(c: TxContext, p) -> TxResult:
    if not p.get("symbol"):
        raise TxError("종목코드가 필요해요")
    try:
        return TxResult({"main": q.market_instrument(c.conn, p["symbol"], p.get("date"))})
    except KeyError as e:
        raise TxError(e.args[0]) from e


def _market_form(c: TxContext, p) -> TxResult:
    if not p.get("symbol"):
        raise TxError("종목코드가 필요해요")
    try:
        return TxResult({"main": q.market_instrument_form(c.conn, p["symbol"], p.get("date"))})
    except KeyError as e:
        raise TxError(e.args[0]) from e


# ----- 채권: STP-7100 채권 탭 · STP-7102 채권 현금흐름 · STP-1420 채권 보유 (R-134~R-139) -----

def _bond(p) -> str:
    if not p.get("symbol"):
        raise TxError("채권 종목번호가 필요해요")
    return p["symbol"].strip().upper()


def _bond_issues(c: TxContext, p) -> TxResult:
    day = p.get("date") or c.today
    data = q.bond_issue_list(c.conn, day, p.get("keyword"))
    return TxResult({"main": data}, {"base_date": day.isoformat(), "shown": f"{len(data):,}종목"})


def _bond_terms(c: TxContext, p) -> TxResult:
    from ..bonds import BondError
    try:
        return TxResult({"main": q.bond_terms(c.conn, _bond(p), p.get("date") or c.today)})
    except BondError as e:
        raise TxError(str(e)) from e


def _bond_cashflows(c: TxContext, p) -> TxResult:
    from ..bonds import BondError
    face = p.get("face") or 10_000
    if not p.get("symbol"):     # 종목 없이 열면 첫 채권을 보여요 (채권이 하나도 없으면 아래에서 안내)
        first = c.conn.execute("select min(isin) from bond_issues").fetchone()[0]
        p = {**p, "symbol": first}
    try:
        data = q.bond_cashflow_rows(c.conn, _bond(p), c.calendar, p.get("date") or c.today, face)
    except BondError as e:
        raise TxError(str(e)) from e
    rows = data.records()
    return TxResult({"main": data}, {"face": f"{face:,}원", "interest_total": f"{sum(r['interest'] for r in rows):,}원",
                                     "principal_total": f"{sum(r['principal'] for r in rows):,}원"})


def _bond_holdings(c: TxContext, p) -> TxResult:
    data = q.bond_holdings(c.books, c.today)
    rows = data.records()
    return TxResult({"main": data}, {"face": f"{sum(r['face'] for r in rows):,}원",
                                     "book_cost": f"{sum(r['book_cost'] for r in rows):,}원",
                                     "receivable": f"{sum(r['accrued'] + r['coupon_due'] for r in rows):,}원"})


def _bond_moves(c: TxContext, p) -> TxResult:
    return TxResult({"main": q.bond_position_moves(c.conn, c.account_id, _bond(p))})


def _valuation_prices(c: TxContext, p) -> TxResult:
    start, end = _period(p, c.today)
    data = q.valuation_price_rows(c.conn, start, end, p.get("symbol"), p.get("status") or None)
    rows = data.records()
    return TxResult({"main": data}, {"prices": f"{len(rows):,}건", "hold": f"{sum(r['status'] == 'HOLD' for r in rows):,}건",
                                     "used": f"{sum(r['used'] == 'Y' for r in rows):,}건"})


def _bond_book_holdings(c: TxContext, p) -> TxResult:
    data = q.bond_book_holdings(c.books)
    rows = data.records()
    note = "" if rows or c.books.ledger.bond_positions() == {} else "장부 배분 계좌가 아니에요"
    return TxResult({"main": data}, {"books": f"{len({r['book_id'] for r in rows}):,}개", "note": note,
                                     "face": f"{sum(r['face'] for r in rows):,}원",
                                     "book_cost": f"{sum(r['book_cost'] for r in rows):,}원"})


def _bond_book_entries(c: TxContext, p) -> TxResult:
    key = (p.get("row_key") or "").strip()
    if ":" not in key:
        raise TxError("장부와 채권 종목이 필요해요")
    book, symbol = key.split(":", 1)
    return TxResult({"main": q.bond_book_entries(c.books, book, symbol)})


def _bond_orders(c: TxContext, p) -> TxResult:
    start, end = _period(p, c.today)
    data = q.bond_order_rows(c.books, start, end)
    rows = data.records()
    user, rights = _who(c)
    write = "" if rights.get("ORDER_WRITE") else f"{user}에게 이 계좌의 주문 작성 권한이 없어요"
    right = rights.get("ORDER_APPROVE")
    approve = "" if right else f"{user}에게 이 계좌의 주문 승인 권한이 없어요"
    send = write or approve or ("" if right.self_approve else f"{user}의 승인 권한에 셀프 승인 허용이 없어요")
    return TxResult({"main": data}, {"orders": f"{len(rows):,}건", "filled": f"{sum(r['filled_face'] for r in rows):,}원",
                                     "open": f"{sum(r['remaining'] for r in rows):,}원",
                                     "waiting": f"{sum(r['status'] == 'PENDING' for r in rows):,}건", "user": user,
                                     "request_lock": write, "send_lock": send, "approve_lock": approve,
                                     "cancel_order_lock": write})


def _blotter_bonds(c: TxContext, p) -> TxResult:
    """블로터의 채권 탭 (자산 탭 틀): 채권 주문(STP-1240)의 목록을 그날 하루로, 읽기만 해요. 주문과 결재는 STP-1240에서."""
    day = p.get("day") or c.today
    res = _bond_orders(c, {"date_from": day, "date_to": day})
    return TxResult(res.datasets, {k: res.meta[k] for k in ("orders", "waiting", "filled", "open")})


def _approval_bonds(c: TxContext, p) -> TxResult:
    """STP-5100 채권 탭: 그 주문일의 채권 결재 요청(STP-1240과 같은 줄)을 상태로 걸러요. 승인자가 주식과 한 화면에서
    결재하도록요. 승인·반려는 STP-1240과 같은 함수·같은 권한이에요 (R-147)."""
    day = p.get("trade_date") or c.today
    data = q.bond_order_rows(c.books, day, day)
    status = p.get("status")
    rows = tuple(r for r in data.rows if not status or r[data.columns.index("status")] == status)
    user, rights = _who(c)
    approve = "" if rights.get("ORDER_APPROVE") else f"{user}에게 이 계좌의 주문 승인 권한이 없어요"
    return TxResult({"main": q.Dataset(data.columns, rows)},
                    {"orders": f"{len(rows):,}건", "amount": f"{sum(r[data.columns.index('amount')] for r in rows):,}원",
                     "user": user, "approve_lock": approve})


def _bond_order_fills(c: TxContext, p) -> TxResult:
    # 아직 나가지 않은 요청(주문번호 없음)은 체결이 없어요
    return TxResult({"main": q.bond_order_fills(c.conn, c.account_id, p.get("client_id") or "")})


def _market_history(c: TxContext, p) -> TxResult:
    if not p.get("symbol"):
        raise TxError("종목코드가 필요해요")
    return TxResult({"main": q.market_instrument_history(c.conn, p["symbol"], p.get("date"))})


def _master_loads(c: TxContext, p) -> TxResult:
    return TxResult({"main": q.master_loads(c.conn, p.get("date_from"), p.get("date_to"), p.get("load_id"))})


def _master_changes(c: TxContext, p) -> TxResult:
    if p.get("load_id") is None:
        raise TxError("적재 번호가 필요해요")
    try:
        return TxResult({"main": q.master_load_changes(c.conn, p["load_id"], p.get("change"))})
    except KeyError as e:
        raise TxError(e.args[0]) from e


def _instrument_rules(c: TxContext, p) -> TxResult:
    if not p.get("symbol"):
        raise TxError("종목코드가 필요해요")
    sym = p["symbol"]
    inst = None if sym in c.books.instruments else q.master_instrument(c.conn, sym, p.get("date"))
    if inst is None and sym not in c.books.instruments:
        if c.conn.execute("select 1 from instrument_master where symbol = %s", (sym,)).fetchone():
            return TxResult({"main": q.Dataset(("kind", "item", "value", "note"), ())})   # not a 주권 or an ETF
        raise TxError(f"등록되지 않은 종목이에요: {sym}")
    return TxResult({"main": q.instrument_rules(c.books, sym, c.today, inst)})
# ---------- STP-7110 ETF 구성종목 (R-154): etf-pdf load·import가 넣은 것을 읽기만 해요 ----------

def _etf_pdf_loads(c: TxContext, p) -> TxResult:
    cols = ("load_id", "etf_symbol", "etf_name", "base_date", "source", "reported_count", "rows", "top_weight", "nav")
    day = p.get("date") or c.today
    etf = (p.get("etf") or "").strip() or None
    rows = c.conn.execute(
        "select distinct on (v.etf_symbol) v.load_id, v.etf_symbol, coalesce(i.name, m.name), v.base_date, v.source,"
        " v.reported_count, (select count(*) from etf_pdf_items x where x.load_id = v.load_id),"
        " (select round(sum(x.weight), 2) from etf_pdf_items x where x.load_id = v.load_id and not x.is_other), v.nav"
        "  from etf_pdf_current_v v left join instruments i on i.symbol = v.etf_symbol"
        "  left join instrument_master_current_v m on m.symbol = v.etf_symbol"
        " where v.base_date <= %s and (%s::text is null or v.etf_symbol = %s)"
        " order by v.etf_symbol, v.base_date desc", (day, etf, etf)).fetchall()
    return TxResult({"main": Dataset(cols, tuple(tuple(r) for r in rows))})


def _etf_pdf_items(c: TxContext, p) -> TxResult:
    if p.get("load_id") is None:
        raise TxError("적재 번호가 필요해요")
    cols = ("line_no", "comp_code", "comp_name", "weight", "value", "shares", "is_other")
    rows = c.conn.execute("select line_no, comp_code, comp_name, weight, value, shares,"
                          " case when is_other then '기타' end from etf_pdf_items where load_id = %s order by line_no",
                          (p["load_id"],)).fetchall()
    return TxResult({"main": Dataset(cols, tuple(tuple(r) for r in rows))})


# ---------- STP-7300 시세·지수 (R-119): `run`이 남긴 증권사 기록만 읽어요. 화면 서버는 증권사 키가 없어요 ----------

INDEX_STALE = dt.timedelta(minutes=15)


def _num(v):
    try:
        return float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return None


def _indices(c: TxContext, p) -> TxResult:
    from ..quotes import INDICES, index_day, index_snapshots
    cols = ("code", "index_name", "value", "change", "rate", "trend", "at", "state", "note")
    day = index_day(c.conn, c.today)
    if day is None:
        return TxResult({"main": Dataset(cols, ())}, {"day": "받은 지수 없음 (`run`이 장중에 5분마다 받아요)"})
    snaps = index_snapshots(c.conn, day)
    now = dt.datetime.now()
    rows = []
    for code, name in INDICES.items():
        seen = [(at, got[code]) for at, got, _ in snaps if code in got]
        if not seen:
            last_fail = next((f[code] for _, _, f in reversed(snaps) if code in f), "받은 값 없음")
            rows.append((code, name, None, None, None, [], None, "못 받음", last_fail))
            continue
        at, last = seen[-1]
        if day != c.today:
            state = "직전 거래일"
        else:
            state = "갱신 멈춤" if now - at > INDEX_STALE else "받는 중"
        rows.append((code, name, _num(last["value"]), _num(last["change"]), _num(last["rate"]),
                     [_num(v["value"]) for _, v in seen], f"{at:%H:%M}", state, None))
    return TxResult({"main": Dataset(cols, tuple(rows))}, {"day": day.isoformat()})


def _symbol_quotes(c: TxContext, p) -> TxResult:
    """`run`이 받은 종목 현재가(보유·미체결 종목)와 원장이 아는 최근 종가의 차이."""
    from ..quotes import quote_snapshots
    cols = ("symbol", "instrument_name", "asset_type", "price", "trend", "at", "close", "close_day", "change", "rate")
    row = c.conn.execute("select max(date) from broker_snapshots where kind = 'INTRADAY_PRICE' and date <= %s",
                         (c.today,)).fetchone()
    day = row[0] if row else None
    if day is None:
        return TxResult({"main": Dataset(cols, ())}, {"day": "받은 현재가 없음 (`run`이 장중에 1분마다 받아요)"})
    snaps = quote_snapshots(c.conn, day)
    close_day, closes = q.last_closes(c.books.ledger)
    rows = []
    for sym in sorted({s for _, prices in snaps for s in prices}):
        seen = [(at, int(prices[sym])) for at, prices in snaps if sym in prices]
        at, price = seen[-1]
        inst = c.books.instruments.get(sym)
        close = closes.get(sym)
        rows.append((sym, inst.name if inst else sym, inst.asset_type.value if inst else None, price,
                     [v for _, v in seen], f"{at:%H:%M}", close, close_day.isoformat() if close and close_day else None,
                     price - close if close else None, round((price - close) / close * 100, 2) if close else None))
    return TxResult({"main": Dataset(cols, tuple(rows))}, {"day": day.isoformat()})


# ---------- STP-7200 공시·기업 (R-118): DART에서 받아 보여만 줘요. DB에 쓰지 않아요 ----------

def _dart_call(c: TxContext, fn):
    from .. import dart
    try:
        return fn(dart, c.dart_download or dart.urllib_download)
    except (dart.DartError, *dart.NETWORK_ERRORS) as e:
        raise TxError(dart.safe_message(e, c.dart_key)) from e


def _dart_corp(c: TxContext, p) -> tuple[str, str]:
    if not p.get("symbol"):
        raise TxError("종목코드가 필요해요")
    from .. import dart
    root = c.dart_dir or dart.default_dir({})
    return _dart_call(c, lambda d, dl: d.corp_code_of(p["symbol"], c.dart_key, root, c.today, dl))


def _issuers(c: TxContext, p) -> TxResult:
    """공시를 내는 발행회사가 있는 등록 종목(ETF 빼고). 보유수량은 오늘 원장 기준."""
    held = {r["symbol"]: r["qty"] for r in q.holdings(c.conn, c.today).records()}
    rows, etfs = [], 0
    for sym, inst in sorted(c.books.instruments.items()):
        if inst.asset_type.value == "ETF":
            etfs += 1
            continue
        rows.append((sym, inst.name, inst.market.value, inst.asset_type.value, held.get(sym, 0)))
    rows.sort(key=lambda r: (r[4] == 0, r[0]))     # 보유 종목 먼저
    return TxResult({"main": Dataset(("symbol", "instrument_name", "market", "asset_type", "qty"), tuple(rows))},
                    {"etfs": f"{etfs}종목 (발행회사 공시 없음)" if etfs else "없음",
                     "key": "있음" if c.dart_key else "없음 (MINISTP_DART_KEY)"})


def _company(c: TxContext, p) -> TxResult:
    corp_code, _ = _dart_corp(c, p)
    got = _dart_call(c, lambda d, dl: d.company(corp_code, c.dart_key, dl))
    cols = ("corp_name", "corp_cls", "ceo_nm", "induty_code", "est_dt", "acc_mt", "jurir_no", "bizr_no",
            "corp_code", "adres", "hm_url")
    return TxResult({"main": Dataset(cols, (tuple(got[k] for k in cols),))})


def _filings(c: TxContext, p) -> TxResult:
    corp_code, _ = _dart_corp(c, p)
    days = p.get("days") or 90
    from .. import dart
    if not 1 <= days <= dart.MAX_DAYS:
        raise TxError(f"기간은 1~{dart.MAX_DAYS}일이에요")
    start = c.today - dt.timedelta(days=days - 1)
    found = _dart_call(c, lambda d, dl: d.search(c.dart_key, corp_code, start, c.today, dl))
    rows, hidden = [], 0
    for r in found:
        nm = r.get("report_nm", "").strip()
        cat = dart.classify(nm)
        if cat is dart.OWNERSHIP and not p.get("all"):
            hidden += 1
            continue
        rows.append((f"{r['rcept_dt'][:4]}-{r['rcept_dt'][4:6]}-{r['rcept_dt'][6:]}", cat.priority, cat.name, nm,
                     dart.correction(nm) or None, "철회" if "철" in (r.get("rm") or "") else None, r.get("flr_nm", ""),
                     cat.action, dart.VIEW_URL + r.get("rcept_no", ""), r.get("rcept_no", "")))
    rows.sort(key=lambda r: r[0], reverse=True)               # 최근 것 먼저,
    rows.sort(key=lambda r: dart.PRIORITY_ORDER[r[1]])        # 그 안에서 우선순위 높은 것 먼저 (stable)
    cols = ("rcept_dt", "priority", "category_name", "report_nm", "correction", "withdrawn", "filer", "action",
            "url", "rcept_no")
    return TxResult({"main": Dataset(cols, tuple(rows))},
                    {"period": f"{start:%Y-%m-%d} ~ {c.today:%Y-%m-%d}",
                     "hidden": f"{hidden}건 (임원·주요주주·대량보유)" if hidden else "없음"})


def _financials(c: TxContext, p) -> TxResult:
    corp_code, _ = _dart_corp(c, p)
    got = _dart_call(c, lambda d, dl: d.financials(corp_code, c.dart_key, c.today, dl))
    cols = ("item", "this", "last", "before", "change_rate")
    if got is None:
        return TxResult({"main": Dataset(cols, ())}, {"basis": "최근 두 해 사업보고서가 없어요"})
    def mil(v):                                    # 재무제표처럼 백만원, 반올림
        return None if v is None else (v + 500_000) // 1_000_000
    rows = tuple((r["item"], mil(r["this"]), mil(r["last"]), mil(r["before"]),
                  None if r["change_rate"] is None else round(r["change_rate"] * 100, 2)) for r in got.rows)
    ratio = got.debt_ratio
    return TxResult({"main": Dataset(cols, rows)},
                    {"basis": f"{got.year}년 사업보고서, {got.fs_name}",
                     "debt_ratio": f"{ratio:.1%}" if ratio is not None else "-"})


def _account(c: TxContext, p) -> TxResult:
    return TxResult({"main": q.account_summary(c.books, c.calendar, c.today)})


def _ladder(c: TxContext, p) -> TxResult:
    return TxResult({"main": q.cash_ladder(c.books, c.calendar, c.today)})


def _settlements(c: TxContext, p) -> TxResult:
    return TxResult({"main": q.pending_settlements(c.books)})


BOOK_CASH_COLUMNS = ("book_id", "book_name", "purpose", "fund_source", "cash", "change", "before", "period_from",
                     "period_to")


def _period(p, today: dt.date) -> tuple[dt.date, dt.date]:
    to = p.get("date_to") or today
    return (p.get("date_from") or to), to


def _book_cash(c: TxContext, p) -> TxResult:
    """STP-3400 장부별 예치금 (R-120 v1.84~): 장부마다 '까지' 날짜의 예치금(장부 전표의 1010), 기간 증감, 기간 전 예치금.
    기간은 행마다 숨은 칸으로 실어서, 고른 장부의 내역(STP3400R05)이 같은 기간으로 열려요.
    장부를 정하지 않은 입출금이 남아 있으면 '장부 미지정' 줄. meta는 지금 계좌 예수금과 장부 합계의 일치."""
    from ..allocation import book_cash, book_ledger, books as list_books
    frm, to = _period(p, c.today)
    bl = book_ledger(c.conn, c.books.ledger, c.account_id)
    cash, change = {}, {}
    for e in bl.entries:
        amt = sum(ln.debit - ln.credit for ln in e.lines if ln.code == "1010")
        if not amt or e.date > to:
            continue
        cash[e.book_id] = cash.get(e.book_id, 0) + amt
        if e.date >= frm:
            change[e.book_id] = change.get(e.book_id, 0) + amt
    rows = [(b.book_id, b.name, b.purpose, b.fund_source, cash.get(b.book_id, 0), change.get(b.book_id, 0),
             cash.get(b.book_id, 0) - change.get(b.book_id, 0), frm, to)
            for b in list_books(c.conn, account_id=c.account_id)]
    now = book_cash(c.books.ledger, bl)
    if now.unassigned:
        rows.append((None, "장부 미지정", None, None, now.unassigned, None, None, frm, to))
    said = (f"지금 계좌 예수금 {now.account:,}원 · " + ("장부 합계와 일치" if now.ok else
            f"장부 합계 {sum(now.books.values()) + now.unassigned:,}원과 달라요 (마감이 막혀요)"))
    return TxResult({"main": Dataset(BOOK_CASH_COLUMNS, tuple(rows))}, {"account": said})


BOOK_CASH_LINE_COLUMNS = ("date", "kind", "ref", "amount", "balance", "memo")


def _book_cash_lines(c: TxContext, p) -> TxResult:
    """STP-3400 고른 장부의 예치금 내역: 기간 안에서 1010이 움직인 장부 전표, 맨 위는 기간 전 잔액(이월)."""
    from ..allocation import book_ledger
    from ..journal_templates import KIND_NAMES
    from ..ledger import ExecutionEvent
    from ..numbering import exec_numbers
    from ..cash import book_move_requests
    book = (p.get("book_id") or "").strip().upper()
    if not book:
        return TxResult({"main": Dataset(BOOK_CASH_LINE_COLUMNS, ())})
    frm, to = _period(p, c.today)
    led = c.books.ledger
    bl = book_ledger(c.conn, led, c.account_id)
    evs = [(e.trade_date, e.exec_id) for e in led.events if isinstance(e, ExecutionEvent)]
    numbers = exec_numbers(evs, _order_seqs(_order_ids(c)))
    moves = led.book_cash_moves()
    labels = {f"BM-{r.move_id}": f"{r.label}" for r in book_move_requests(c.conn, c.account_id) if r.move_id}
    names = {b: x.name for b, x in bl.books.items()}
    before, rows = 0, []
    for e in bl.entries:
        if e.book_id != book:
            continue
        amt = sum(ln.debit - ln.credit for ln in e.lines if ln.code == "1010")
        if not amt or e.date > to:
            continue
        if e.date < frm:
            before += amt
            continue
        memo = _inst(c, e.symbol)[0] if e.symbol else ""
        if e.kind == "BOOK_CASH_MOVE" and e.source_id.startswith("BM-"):
            m = moves.get(int(e.source_id[3:]))
            if m:
                other = m.to_book if m.from_book == book else m.from_book
                memo = f"{'→' if amt < 0 else '←'} {names.get(other, other)} · {m.memo}"
        ref = numbers.get(e.source_id) or labels.get(e.source_id) or e.source_id
        rows.append([e.date, KIND_NAMES.get(e.kind, e.kind), ref, amt, 0, memo])
    bal = before
    for r in rows:
        bal += r[3]
        r[4] = bal
    head = [(frm, "이월", None, None, before, None)]
    return TxResult({"main": Dataset(BOOK_CASH_LINE_COLUMNS, tuple(head + [tuple(r) for r in rows]))})


BOOK_MOVE_COLUMNS = ("move_date", "move_label", "move_no", "status", "from_book", "from_name", "from_cash", "to_book",
                     "to_name", "amount", "memo", "requested_by", "requested_at", "decided_by", "decision_reason",
                     "ledger_no")


def _book_moves(c: TxContext, p) -> TxResult:
    """STP-3400 장부 간 대체 (R-120 v1.87): 기간 안의 요청과 결정, 그리고 기간과 상관없이 결정을 기다리는 요청.
    기다리는 것이 먼저, 그다음 최근 것부터. 보내는 장부 예치금은 결정을 기다리는 요청에만, 지금 값으로."""
    from ..allocation import book_cash, book_ledger, books as list_books
    from ..cash import book_move_requests
    frm, to = p.get("move_from") or c.today, p.get("move_to") or c.today
    mine = [r for r in book_move_requests(c.conn, c.account_id) if r.status == "PENDING" or frm <= r.move_date <= to]
    names = {b.book_id: b.name for b in list_books(c.conn, account_id=c.account_id)}
    have = book_cash(c.books.ledger, book_ledger(c.conn, c.books.ledger, c.account_id)).books if mine else {}
    rows = tuple((r.move_date, r.label, r.move_no, r.status, r.from_book, names.get(r.from_book, r.from_book),
                  have.get(r.from_book) if r.status == "PENDING" else None, r.to_book, names.get(r.to_book, r.to_book), r.amount, r.memo, r.requested_by,
                  r.requested_at, r.decided_by, r.decision_reason, f"BM-{r.move_id}" if r.move_id else None)
                 for r in sorted(mine, key=lambda r: (r.status != "PENDING", -r.move_date.toordinal(), -r.move_no)))
    waiting = sum(r.status == "PENDING" for r in mine)
    return TxResult({"main": Dataset(BOOK_MOVE_COLUMNS, rows)}, {"waiting": f"{waiting}건" + (" · 마감 전에 결정" if waiting else "")})


def _fees(c: TxContext, p) -> TxResult:
    """The selected account's rate in force today (R-111), the system taxes."""
    from ..fee_rates import for_account
    return TxResult({"main": q.fee_rules(for_account(c.conn, c.fees, c.account_id).on(c.today))})


def _fee_rates(c: TxContext, p) -> TxResult:
    return TxResult({"main": q.account_fee_rates(c.conn, c.fees, c.account_id, c.today)})


def _settlement_rules(c: TxContext, p) -> TxResult:
    return TxResult({"main": q.settlement_rules(c.books.ledger, c.today)})


def _ticks(c: TxContext, p) -> TxResult:
    return TxResult({"main": q.tick_rules()})


def _holidays(c: TxContext, p) -> TxResult:
    ds = q.holiday_calendar(c.calendar, c.today)
    years = c.calendar.loaded_years
    until = c.calendar.verified_until or (dt.date(years[-1], 12, 31) if years else None)
    return TxResult({"main": ds}, {"years": ", ".join(str(y) for y in years),
                                   "until": until.isoformat() if until else ""})


def _basket_portfolio(c: TxContext):
    from ..basket import load_portfolio
    return load_portfolio(c.books, c.conn, c.today)


def _basket_current(c: TxContext, p) -> TxResult:
    """바스켓의 처음 구성 (R-97): 보유 전체, 비중 상위 20종목, 빈 바스켓 가운데 조회조건으로 골라요.
    저장한 바스켓(R-159)을 고르면 처음 구성 대신 그 바스켓의 종목·배분 비율로 시작해요."""
    from ..basket import current_weights
    pf = _basket_portfolio(c)
    now = current_weights(pf)
    saved = (p.get("saved") or "").strip().upper()
    meta = {"basis": pf.price_basis or "가격 없음", "saved": ""}
    if saved:
        from .. import saved_baskets as sb
        from ..basket import Target
        try:
            b = sb.get(c.conn, saved)
            targets = [Target(s, w) for s, w in sb.lines(c.conn, saved)]
        except sb.SavedBasketError as e:
            raise TxError(str(e)) from e
        meta["saved"] = f"{b.label} ({b.version}판)"
    else:
        targets = _starting(pf, p)
    names = {}
    if missing := [t.symbol for t in targets if t.symbol not in pf.instruments]:
        names = {s: (n, a) for s, n, a in c.conn.execute(
            "select symbol, name, asset_type from instruments where symbol = any(%s)"
            " union all select symbol, name, null from instrument_master_current_v where symbol = any(%s)"
            " and symbol not in (select symbol from instruments)", (missing, missing))}
    rows = tuple((t.symbol, pf.instruments[t.symbol].name if t.symbol in pf.instruments else names.get(t.symbol, ("", ""))[0],
                  pf.instruments[t.symbol].asset_type.value if t.symbol in pf.instruments
                  else (names.get(t.symbol, ("", ""))[1] or ""),
                  now.get(t.symbol), t.weight, pf.prices.get(t.symbol), t.weight)
                 for t in targets)
    return TxResult({"main": Dataset(("symbol", "instrument_name", "asset_type", "current_weight", "target_weight",
                                      "price", "start_weight"), rows)}, meta)


def _saved_baskets(c: TxContext, p) -> TxResult:
    """저장 바스켓 고르기 (R-159): 쓰는 바스켓마다 마지막 판."""
    from .. import saved_baskets as sb
    rows = tuple((b.basket_id, b.name, b.line_count, b.version, b.note, b.set_by, b.created_at)
                 for b in sb.baskets(c.conn))
    return TxResult({"main": Dataset(("basket_id", "name", "line_count", "version", "note", "set_by", "created_at"), rows)})


def _starting(pf, p):
    from ..basket import START_ALL, BasketError, starting_targets
    try:
        return starting_targets(pf, p.get("start") or START_ALL)
    except BasketError as e:
        raise TxError(str(e)) from e


BASKET_SIDES = {"BUY": "BUY", "SELL": "SELL"}
BASKET_BASES = {"현재가 지정가": "current", "현재가 +1호가": "tick1", "시장가": "market"}


def parse_basket(text: str):
    """화면이 보내는 바스켓 `종목:배분 비율,종목:배분 비율`."""
    from decimal import Decimal, InvalidOperation

    from ..basket import Target
    out = []
    for part in filter(None, (x.strip() for x in text.split(","))):
        sym, _, w = part.partition(":")
        try:
            out.append(Target(sym.strip(), Decimal(w.strip() or "0")))
        except InvalidOperation as e:
            raise TxError(f"배분 비율이 숫자가 아니에요: {sym} {w}") from e
    return out


PLAN_COLUMNS = ("symbol", "instrument_name", "asset_type", "order_price", "tick_text", "order_kind", "target_amount",
                "qty", "books", "book_parts", "amount", "actual_weight", "weight_gap", "costs", "post_weight", "ok",
                "check_text", "line")


def _book_parts(ln, side: str, names: dict) -> dict | None:
    """주문안 '장부' 칸의 작은 창: 이 종목의 장부별 배분 금액·수량·주문금액 (R-120). 장부를 정하지 않은 줄은 없음."""
    if not ln.books:
        return None
    sell = side == "SELL"
    head = ["장부명", "배분 금액", "수량", "주문금액"] + (["팔 수 있는 수량"] if sell else [])
    rows = []
    for x in ln.books:
        b = names.get(x.book_id)
        sub = x.book_id + (" · FVOCI" if b and b.purpose == "FVOCI" else "")
        rows.append([[b.name if b else x.book_id, sub], f"{x.target_amount:,}", f"{x.qty:,}", f"{x.amount:,}"]
                    + ([f"{x.held:,}"] if sell else []))
    foot = ["합계", f"{sum(x.target_amount for x in ln.books):,}", f"{ln.qty:,}", f"{ln.amount:,}"] + ([""] if sell else [])
    return {"title": f"{ln.name or ln.symbol} · {'매도' if sell else '매수'} {ln.qty:,}주의 장부별 몫",
            "head": head, "num": [False] + [True] * (len(head) - 1), "rows": rows, "foot": foot}


def _basket_books(c: TxContext, p) -> TxResult:
    """장부 금액 창 (R-120): 이 계좌의 장부와, 총 주문금액을 기본 비율표로 나눈 금액(기본 비율표로 채우기)."""
    from ..allocation import books as list_books, default_ratio, split_by
    amount = p.get("amount") or 0
    r = default_ratio(c.conn, c.account_id)
    fill = split_by(amount, {b: int(x * 100) for b, x in r.books.items()}) if r and amount > 0 else {}
    rows = tuple((b.book_id, b.name, b.purpose, b.fund_source, fill.get(b.book_id) or None, b.is_default)
                 for b in sorted(list_books(c.conn, account_id=c.account_id), key=lambda b: (not b.is_default, b.book_id)))
    return TxResult({"main": Dataset(("book_id", "name", "purpose", "fund_source", "default_amount", "is_default"), rows)},
                    {"ratio": f"{r.ratio_id} {r.name}" if r else ""})
SUMMARY_COLUMNS = ("total_amount", "allocated", "leftover", "costs", "required_cash", "available_cash", "ok", "verdict")


def _weight_text(limit, trial: bool) -> str:
    """주문안 머리의 종목당 한도: 조회조건의 시험값이면 그렇다고, 아니면 투자 지침의 값."""
    if limit is None:
        return "없음 (투자 지침)"
    return f"{limit}% (시험값)" if trial else f"{limit}% (투자 지침)"


def _basket_plan(c: TxContext, p) -> TxResult:
    """종목별 주문안과 요약 (R-97). 계산만 하고 DB에는 쓰지 않아요."""
    from decimal import Decimal

    from ..basket import BasketError, PriceBasis, issue_text, simulate
    from ..ledger import Side
    pf = _basket_portfolio(c)
    targets = parse_basket(p["basket"]) if p.get("basket") else _starting(pf, p)
    if not targets:   # 빈 바스켓: 종목을 담기 전에는 계산할 게 없어요
        amount = p.get("amount") or 0
        return TxResult({"main": Dataset(PLAN_COLUMNS, ()), "summary": Dataset(SUMMARY_COLUMNS, (
            (amount, 0, amount, 0, 0, pf.available_cash, False, "왼쪽에서 종목을 추가해 주세요"),))},
            {"basis": pf.price_basis or "가격 없음", "ok": False, "books": None, "limit": _weight_text(
                Decimal(str(p["limit"])) if p.get("limit") not in (None, "") else pf.guide.weight_pct,
                p.get("limit") not in (None, "")), "zero": "없음"})
    side = (p.get("side") or "BUY").upper()
    if side not in BASKET_SIDES:
        raise TxError(f"매매구분은 BUY 또는 SELL이에요: {side}")
    basis = BASKET_BASES.get(p.get("basis") or "현재가 지정가")
    if basis is None:
        raise TxError(f"주문가 기준은 {', '.join(BASKET_BASES)} 가운데 하나예요")
    from ..allocation import AllocationError, basket_book_amounts, book_sellable, books as list_books
    try:
        amounts, book_basis = basket_book_amounts(c.conn, c.account_id, p.get("books"), p.get("amount") or 0,
                                                  side == "BUY")
        sellable = book_sellable(c.conn, c.books.ledger, c.account_id, c.today) if amounts and side == "SELL" else None
    except AllocationError as e:
        raise TxError(str(e)) from e
    try:
        from ..fee_rates import for_account
        r = simulate(pf, targets, p.get("amount") or 0, Side(side), PriceBasis(basis),
                     for_account(c.conn, c.fees, c.account_id).on(c.today),
                     Decimal(str(p["limit"])) if p.get("limit") not in (None, "") else None,
                     book_amounts=amounts, book_sellable=sellable)
    except BasketError as e:
        raise TxError(str(e)) from e
    names = {b.book_id: b for b in list_books(c.conn, account_id=c.account_id)} if amounts else {}

    def handoff(ln) -> str | None:   # STP-1230이 받는 줄: 장부별 수량이 있으면 `B0001=49/B0003=20`을 붙여요
        if ln.qty <= 0:
            return None
        alloc = "/".join(f"{x.book_id}={x.qty}" for x in ln.books if x.qty)
        return f"{ln.symbol}:{side}:{ln.qty}:{ln.limit_price or ''}:" + (f"{alloc}:BK" if alloc else "BK")
    lines = tuple((ln.symbol, ln.name, ln.asset_type, ln.order_price, f"호가 {ln.tick:,}원" if ln.tick else "",
                   "지정가" if ln.limit_price else ("시장가" if ln.order_price else ""), ln.target_amount, ln.qty,
                   f"장부 {sum(1 for x in ln.books if x.qty)}개" if ln.books else "", _book_parts(ln, side, names),
                   ln.amount, ln.actual_weight, ln.weight_gap, ln.commission + ln.taxes, ln.post_weight,
                   not ln.blocked, issue_text(ln.issues), handoff(ln))
             for ln in r.lines)
    zero = [ln for ln in r.lines if ln.qty == 0 and ln.weight > 0]   # 배분 금액이 1주 값에 못 미친 줄
    summary = ((r.total_amount, r.allocated, r.leftover, r.commission + r.taxes, r.required_cash, r.available_cash,
                r.ok, issue_text(r.issues) if r.issues else ("결재로 넘길 수 있어요" if r.ok else "검사에 걸린 종목이 있어요")),)
    return TxResult({"main": Dataset(PLAN_COLUMNS, lines), "summary": Dataset(SUMMARY_COLUMNS, summary)},
                    {"basis": pf.price_basis or "가격 없음", "ok": r.ok, "books": book_basis or None,   # 배분 N 계좌는 칸이 없어요
                     "limit": _weight_text(r.weight_limit, p.get("limit") not in (None, "")),
                     "zero": f"{len(zero)}종목, 배분 금액 {sum(ln.target_amount for ln in zero):,}원" if zero else "없음"})


GROUP_PLAN_COLUMNS = ("account_id", "company_alias", "symbol", "instrument_name", "asset_type", "order_price",
                      "target_amount", "qty", "amount", "actual_weight", "costs", "ok", "check_text")


def _group_accounts(c: TxContext, p) -> TxResult:
    """STP-1320 참여 계좌 금액 창 (R-127): 열린 계좌와 주문가능금액. 행마다 이번 금액을 적으면 합계가 총 주문금액."""
    from ..basket import load_portfolio
    from ..ops import load_books
    rows = []
    for a in c.conn.execute("select t.account_id, t.alias, c.alias from trading_accounts t join companies c using"
                            " (company_id) join account_status_v s using (account_id) where s.status = 'OPEN'"
                            " order by t.company_id, t.account_id").fetchall():
        pf = load_portfolio(c.books_of(a[0]), c.conn, c.today)
        rows.append((a[0], a[2], a[1], pf.available_cash))
    return TxResult({"main": Dataset(("account_id", "company_alias", "alias", "available_cash"), tuple(rows))})


def _group_plan(c: TxContext, p) -> TxResult:
    """STP-1320 계좌별 주문안 (R-127): 같은 배분 비율·주문가 기준으로 계좌마다 바스켓 시뮬레이션. 쓰지 않아요."""
    from ..basket import BasketError, PriceBasis, issue_text
    from ..group_orders import GroupOrderError, simulate
    from ..ledger import Side
    side, basis, targets, amounts = _group_inputs(c, p)
    if len(amounts) < 2 or not targets:
        why = "조건의 참여 계좌에서 계좌를 둘 이상 정해 주세요" if len(amounts) < 2 else "왼쪽에서 종목을 추가해 주세요"
        return TxResult({"main": Dataset(GROUP_PLAN_COLUMNS, ())}, {"accounts": why, "ok": False, "verdict": why, "request_lock": why})
    try:
        plans = simulate(c.conn, c.calendar, c.fees, c.today, amounts, targets, Side(side), PriceBasis(basis))
    except (GroupOrderError, BasketError) as e:
        return TxResult({"main": Dataset(GROUP_PLAN_COLUMNS, ())}, {"accounts": str(e), "ok": False, "verdict": str(e), "request_lock": str(e)})
    names = dict(c.conn.execute("select t.account_id, c.alias from trading_accounts t join companies c using (company_id)"))
    rows, bad = [], []
    for acct, r in plans.items():
        for ln in r.lines:
            rows.append((acct, names.get(acct, ""), ln.symbol, ln.name, ln.asset_type, ln.order_price, ln.target_amount,
                         ln.qty, ln.amount, ln.actual_weight, ln.commission + ln.taxes, not ln.blocked, issue_text(ln.issues)))
        if not r.ok:
            bad.append(f"{acct} " + (issue_text(r.issues) if r.issues else "검사에 걸린 종목"))
    ok = not bad
    return TxResult({"main": Dataset(GROUP_PLAN_COLUMNS, tuple(rows))},
                    {"accounts": f"{len(plans)}개 계좌 · 합계 {sum(amounts.values()):,}원", "ok": ok,
                     "verdict": "결재 요청할 수 있어요" if ok else " / ".join(bad),
                     "request_lock": "" if ok else "검사에 걸린 계좌가 있어요: " + " / ".join(bad)})


def _group_inputs(c: TxContext, p):
    """STP-1320 조건: 매매구분, 주문가 기준, 바스켓(없으면 처음 구성), 참여 계좌 금액."""
    from ..group_orders import GroupOrderError, parse_amounts
    side = (p.get("side") or "BUY").upper()
    if side not in BASKET_SIDES:
        raise TxError(f"매매구분은 BUY 또는 SELL이에요: {side}")
    basis = BASKET_BASES.get(p.get("basis") or "현재가 지정가")
    if basis is None:
        raise TxError(f"주문가 기준은 {', '.join(BASKET_BASES)} 가운데 하나예요")
    targets = parse_basket(p["basket"]) if p.get("basket") else _starting(_basket_portfolio(c), p)
    try:
        amounts = parse_amounts(p.get("accounts"))
    except GroupOrderError as e:
        raise TxError(str(e)) from e
    return side, basis, targets, amounts


GROUP_COLUMNS = ("group_key", "group_date", "group_label", "side", "total_amount", "status", "accounts", "approved",
                 "created_by", "created_at")


def _group_list(c: TxContext, p) -> TxResult:
    """STP-1320 그룹 주문 목록 (R-127): 주문일 기간의 그룹 주문, 최근 것부터. 계좌 수와 승인된 계좌 수."""
    from ..group_orders import groups
    frm, to = p.get("date_from") or c.today, p.get("date_to") or c.today
    rows = tuple((f"{g.group_date:%Y%m%d}-{g.group_no}", g.group_date, g.label, g.side, g.total_amount, g.status,
                  len(g.members), sum(m.status in ("APPROVED", "SENT") for m in g.members), g.created_by, g.created_at)
                 for g in groups(c.conn) if frm <= g.group_date <= to)
    return TxResult({"main": Dataset(GROUP_COLUMNS, rows)})


GROUP_MEMBER_COLUMNS = ("account_id", "company_alias", "amount", "trade_date", "request_no", "request_key", "status")


def _group_members(c: TxContext, p) -> TxResult:
    """STP-1320 그룹 주문의 계좌별 요청: 계좌마다 바스켓 요청 한 건과 그 상태."""
    from ..group_orders import groups
    key = p.get("group_key") or ""
    day, _, no = key.partition("-")
    try:
        gd, gn = dt.datetime.strptime(day, "%Y%m%d").date(), int(no)
    except ValueError:
        raise TxError(f"그룹 주문 키가 이상해요: {key}") from None
    g = next((x for x in groups(c.conn, group_date=gd) if x.group_no == gn), None)
    if g is None:
        raise TxError(f"그룹 주문이 없어요: {key}")
    names = dict(c.conn.execute("select t.account_id, c.alias from trading_accounts t join companies c using (company_id)"))
    rows = tuple((m.account_id, names.get(m.account_id, ""), m.amount, m.trade_date, m.request_no,
                  f"{m.trade_date:%Y%m%d}-{m.request_no}", m.status) for m in g.members)
    return TxResult({"main": Dataset(GROUP_MEMBER_COLUMNS, rows)})


def _risk(c: TxContext, p) -> TxResult:
    return TxResult({"main": q.risk_rules()})


def _accounts(c: TxContext, p) -> TxResult:
    """Every account, whichever one the screens are looking at. 계좌번호 is not in the database: it is masked
    from this PC's environment variable as the rows are answered (`accounts.masked_account_no`)."""
    from ..accounts import masked_account_no
    ds = q.account_list(c.conn)
    ref = ds.columns.index("credential_ref")
    uses = dict(c.conn.execute("select account_id, uses_books from account_allocation_v").fetchall())
    acct = ds.columns.index("account_id")
    rows = tuple(r + (masked_account_no(r[ref]) or "이 PC에 없음", uses.get(r[acct], False)) for r in ds.rows)
    return TxResult({"main": Dataset(ds.columns + ("masked_no", "uses_books"), rows)}, {"selected": c.account_id})


ALLOCATION_HISTORY_COLUMNS = ("uses_books", "reason", "actor", "at")


def _account_allocation_history(c: TxContext, p) -> TxResult:
    """STP-4400 계좌 배분 여부 이력 (최근 것 먼저)."""
    if not p.get("account_id"):
        raise TxError("계좌 ID가 필요해요")
    rows = c.conn.execute("select uses_books, reason, actor, at from account_allocation_history where account_id = %s"
                          " order by id desc", (p["account_id"],)).fetchall()
    return TxResult({"main": Dataset(ALLOCATION_HISTORY_COLUMNS, tuple(map(tuple, rows)))})


def _account_status(c: TxContext, p) -> TxResult:
    if not p.get("account_id"):
        raise TxError("계좌 ID가 필요해요")
    return TxResult({"main": q.account_status_history(c.conn, p["account_id"])})


def _companies(c: TxContext, p) -> TxResult:
    return TxResult({"main": q.company_list(c.conn)})


def _company_positions(c: TxContext, p) -> TxResult:
    """One company's accounts added up per symbol (all companies when none is named)."""
    return TxResult({"main": q.company_positions(c.conn, p.get("company_id") or None)})


# ---------- STP-4420 매핑 관리 (R-125, 12/5 사용자: 1400 구조 탭을 44xx 관리 화면으로) ----------

def _need(p, name: str, what: str) -> str:
    if not p.get(name):
        raise TxError(f"{what}을 골라 주세요")
    return p[name]


def _mapping_accounts(c: TxContext, p) -> TxResult:
    return TxResult({"main": q.mapping_accounts(c.conn, _need(p, "company_id", "법인"))})


def _mapped_accounts(c: TxContext, p) -> TxResult:
    return TxResult({"main": q.mapped_accounts(c.conn, _need(p, "company_id", "법인"))})


def _mapping_account_list(c: TxContext, p) -> TxResult:
    return TxResult({"main": q.mapping_account_list(c.conn)})


def _company_books(c: TxContext, p) -> TxResult:
    acct = _need(p, "account_id", "계좌")
    co = c.conn.execute("select company_id from trading_accounts where account_id = %s", (acct,)).fetchone()
    note = "" if co and co[0] else "이 계좌는 법인이 없어요. 법인·계좌 탭에서 법인에 매핑하면 장부를 매핑할 수 있어요"
    return TxResult({"main": q.company_books(c.conn, acct)}, {"note": note})


def _account_books(c: TxContext, p) -> TxResult:
    return TxResult({"main": q.account_books(c.conn, _need(p, "account_id", "계좌"))})


def _institutions(c: TxContext, p) -> TxResult:
    return TxResult({"main": q.institution_list(c.conn)})


def _institution_part(fn):
    def run(c: TxContext, p) -> TxResult:
        if not p.get("inst_id"):
            raise TxError("기관을 골라 주세요")
        return TxResult({"main": fn(c.conn, p["inst_id"])})
    return run


def _institution_loads(c: TxContext, p) -> TxResult:
    return TxResult({"main": q.institution_loads(c.conn, p.get("load_id"))})


def _institution_load_items(c: TxContext, p) -> TxResult:
    if p.get("load_id") is None:
        raise TxError("적재 번호가 필요해요")
    return TxResult({"main": q.institution_load_items(c.conn, p["load_id"])})


def _company_profiles(c: TxContext, p) -> TxResult:
    if not p.get("company_id"):
        raise TxError("법인 ID가 필요해요")
    return TxResult({"main": q.company_profiles(c.conn, p["company_id"])})


def _code_groups(c: TxContext, p) -> TxResult:
    """Every code group, and whether the code table still agrees with the schema and the program."""
    from .. import codes
    return TxResult({"main": q.code_group_list(c.conn)}, {"consistent": not codes.check(c.conn)})


def _codes(c: TxContext, p) -> TxResult:
    if not p.get("group_id"):
        raise TxError("코드 그룹이 필요해요")
    try:
        return TxResult({"main": q.code_list(c.conn, p["group_id"])})
    except KeyError:
        raise TxError(f"없는 코드 그룹이에요: {p['group_id']}") from None


# ---------- 용어 사전·키 채번 (STP-4610, 12/4) ----------

def _terms(c: TxContext, p) -> TxResult:
    from .. import terms
    rows = tuple((w.word, w.abbr, w.english, w.source, "사용" if w.in_use else "사용 안 함")
                 for w in terms.word_list(c.conn))
    return TxResult({"main": Dataset(("word", "abbr", "english", "source", "in_use"), rows)})


TRY_KINDS = (("group", "코드 그룹 ID (STP-4600)"), ("limit_kind", "한도 종류 코드 (STP-5300)"),
             ("rule", "공시 기준선 코드 (STP-5400)"))


def _terms_try(c: TxContext, p) -> TxResult:
    """이름 하나로 쓰는 곳마다 만들 코드. 그룹의 코드는 그룹마다 겹치는지가 달라서 그룹 ID와 같은 규칙으로 보여요."""
    from .. import terms
    rows = []
    for kind, target in TRY_KINDS:
        made = terms.make_code(c.conn, p.get("name") or "", kind)
        rows.append((target, made.code or "", made.text, made.problem or ""))
    return TxResult({"main": Dataset(("target", "code", "parts", "problem"), tuple(rows))})


def _terms_preview(c: TxContext, p) -> TxResult:
    """추가 칸의 자동 채번 미리보기: {code, parts, problem}. 저장할 때 서버가 같은 규칙으로 다시 정해요."""
    from .. import terms
    return TxResult({}, terms.preview(c.conn, p.get("kind") or "", p.get("name"), p.get("group_id")))


# ---------- 주문 결재 (STP-1210 주식 주문, STP-5100 주문 결재, STP-5200 결재 권한; R-98~101) ----------
# 화면은 읽기만 해요. 줄마다 단건(이 줄만)과 묶음(체크한 줄을 보낼 순서대로 쌓아서) 두 결과를 보여 주고,
# 처리 버튼이 잠기는 이유(권한, 묶음 검증)도 같은 계산에서 나와요. 서버는 버튼을 누를 때 같은 검사를 다시 해요.

CHECK_SHORT = {   # 칸에 들어가는 짧은 말. 긴 설명은 묶음 검증 그리드와 요청 거부 문장에 있어요
    "KILL_SWITCH": "킬 스위치", "ACCOUNT_NOT_OPEN": "계좌 상태", "NOT_BUSINESS_DAY": "휴장일",
    "BAD_QTY": "수량", "BAD_TICK": "호가단위", "MAX_ORDER_VALUE": "1회 한도", "SHORT_SELL": "매도가능 초과",
    "INSUFFICIENT_CASH": "예수금 부족", "NO_PRICE": "가격 없음", "NOT_REGISTERED": "미등록 종목",
    "WEIGHT_LIMIT": "비중 한도", "GROUP_BLOCKED": "묶음 막힘",
    "TOTAL_STOCK_LIMIT": "총 투자한도", "DAILY_BUY_LIMIT": "일일 매수 한도",
    "OWNERSHIP_LIMIT": "지분율 한도", "NO_LISTED_SHARES": "상장주식수 없음", "PRICE_DEVIATION": "가격 괴리",
    "FLAGGED_ISSUE": "주의 종목", "VOLUME_LIMIT": "거래량 한도", "NO_VOLUME": "거래량 없음",
    "CLASS_UPPER": "자산군 상한", "CLASS_UPPER_WARN": "자산군 상한 경고", "CLASS_UNKNOWN": "자산군 미분류",
}
NOT_PICKED = "선택 안 함"
DRAFT = "작성 중"


def check_short(issues) -> str:
    return ", ".join(CHECK_SHORT.get(i, i) for i in issues) or "통과"


def check_line(ln) -> str:
    """묶음 검증 한 줄의 짧은 말: 막힌 사유, 통과면 경고(R-122 자산군 상한)를 덧붙여요."""
    if ln.together or not ln.warnings:
        return check_short(ln.together)
    return "통과 (" + check_short(ln.warnings) + ")"


@dataclass(frozen=True)
class DraftLine:
    """화면에서 쓰는 주문 한 줄 (저장하지 않아요). `key`는 화면이 붙인 줄 번호예요."""
    key: str
    line: object            # approval.Line
    group: str = ""         # 바스켓에서 온 줄: BK (묶음으로 요청돼요)
    alloc: object = None    # 장부 배분 {장부: 수량} (R-120), 없으면 None
    basis: str = ""         # 가격 조건 (12/6 사용자): 수기 입력·시장가는 빈 글자, 현재가·상한가·하한가는 그 이름

    @property
    def kind(self) -> str:
        """주문 유형 칸: 시장가, 지정가, 지정가(현재가)처럼 가격을 어디서 가져왔는지까지."""
        if self.basis:
            return f"지정가({self.basis})"
        return "지정가" if self.line.limit_price else "시장가"


# 가격 조건 (12/6 사용자 1210 피드백): 지정가 칸은 콤보로 고르고 '수기 입력'일 때만 직접 써요.
# 시장가는 가격을 비우고, 아래 이름은 서버가 그때의 가격으로 바꿔 지정가로 보내요(요청에는 바꾼 가격이 남아요).
# 시가·고가·저가는 run이 시세를 받을 때 함께 저장하게 바꾼 뒤 더해요.
PRICE_BASES = ("현재가", "상한가", "하한가")
PRICE_LIMIT_BAND = Decimal("0.30")   # 일반 종목의 가격제한폭: 기준가 ±30%를 호가 단위로 (상한가는 내림, 하한가는 올림)


def parse_lines(text: str | None) -> list[DraftLine]:
    """화면이 보내는 주문 줄 `줄번호:종목:BUY|SELL:수량:지정가[:배분][:묶음]`을 쉼표로 이은 것. 지정가가 비면 시장가.
    배분은 `B0001=6/B0002=4` 모양(R-120), 묶음은 바스켓에서 온 줄의 BK."""
    from ..allocation import AllocationError, parse_allocation
    from ..approval import Line
    from ..ledger import Side
    out = []
    for part in filter(None, (x.strip() for x in (text or "").split(","))):
        bits = [b.strip() for b in part.split(":")]
        if len(bits) not in (5, 6, 7) or bits[2].upper() not in ("BUY", "SELL") or not bits[1]:
            raise TxError(f"주문 줄 형식이 올바르지 않아요: {part}")
        basis = bits[4] if bits[4] in PRICE_BASES else ""
        try:
            qty, price = int(bits[3]), int(bits[4]) if bits[4] and not basis else None
        except ValueError:
            raise TxError(f"수량과 가격은 숫자예요: {part}") from None
        if qty <= 0 or (price is not None and price <= 0):
            raise TxError(f"수량과 가격은 0보다 커야 해요: {part}")
        group, alloc = "", None
        for extra in bits[5:]:
            if extra.upper() == "BK":
                group = "BK"
            elif "=" in extra:
                try:
                    alloc = parse_allocation(extra)
                except AllocationError as e:
                    raise TxError(str(e)) from None
            elif extra:
                raise TxError(f"묶음은 바스켓(BK)만 있어요: {part}")
        out.append(DraftLine(bits[0], Line(bits[1], Side(bits[2].upper()), qty, price), group, alloc, basis))
    if len({d.key for d in out}) != len(out):
        raise TxError("주문 줄 번호가 겹쳐요")
    return out


def priced_lines(books, state, drafts: list[DraftLine]) -> list[DraftLine]:
    """가격 조건이 현재가·상한가·하한가인 줄의 지정가를 지금 값으로 채워요. 값을 정할 수 없으면 그 줄에서 멈춰요.
    현재가 = 계좌 상태의 현재가(없으면 최근 종가), 상한가·하한가 = 기준가(R-115: 최근 종가, 없으면 마스터 기준가) ±30%."""
    from dataclasses import replace
    from ..queries import last_closes, ref_price
    from ..ticks import round_to_tick
    need = [d for d in drafts if d.basis]
    if not need:
        return drafts
    close_day, closes = last_closes(books.ledger)
    out = []
    for d in drafts:
        if not d.basis:
            out.append(d)
            continue
        sym = d.line.symbol
        inst = state.instruments.get(sym)
        if inst is None:
            try:
                inst = books.listing.instrument(sym)
            except Exception:   # 마스터에도 없는 종목: 아래에서 '가격이 없어요'로 멈춰요 (검증이 종목 사유를 따로 보여 줘요)
                inst = None
        if d.basis == "현재가":
            price = state.prices.get(sym) or ref_price(books, sym, closes, close_day)[0]
            if price and inst is not None:   # 현재가가 호가 단위에 맞지 않는 일은 없지만, 마스터 기준가일 때를 위해
                price = round_to_tick(price, inst.asset_type, up=False)
        else:
            base = ref_price(books, sym, closes, close_day)[0]
            if base is None or inst is None:
                price = None
            else:
                up = d.basis == "상한가"
                raw = Decimal(base) * (1 + PRICE_LIMIT_BAND if up else 1 - PRICE_LIMIT_BAND)
                price = round_to_tick(raw, inst.asset_type, up=not up)
        if not price or price <= 0:
            raise TxError(f"{sym}의 {d.basis}를 정할 가격이 없어요. 가격 조건을 수기 입력으로 바꿔 주세요")
        out.append(replace(d, line=replace(d.line, limit_price=int(price))))
    return out


def picked_keys(text: str | None) -> list[str]:
    return [k for k in dict.fromkeys(x.strip() for x in (text or "").split(",")) if k]


def _who(c: TxContext) -> tuple[str, dict]:
    from .. import approval
    user = approval.actor()
    return user, approval.rights_of(c.conn, user, c.account_id, c.today)


def _write_lock(c: TxContext, user: str, rights: dict) -> str:
    from .. import approval
    if not approval.has_users(c.conn):
        return "결재 사용자가 아직 없어요. STP-5200 결재 권한에서 먼저 등록해 주세요"
    if "ORDER_WRITE" not in rights:
        return f"{user}에게 이 계좌의 주문 작성 권한이 없어요"
    return ""


def order_date_lock(want: dt.date | None, day: dt.date) -> str:
    """주문일 조건 (12/6 사용자): 고른 주문일이 지금 낼 수 있는 주문일(장 마감 전이면 오늘, 뒤면 다음 영업일)이 아니면 막아요."""
    if want is None or want == day:
        return ""
    if want < day:
        return f"주문일 {want}은 지났어요. 지금 낼 수 있는 주문일은 {day}예요. 주문일을 {day:%Y%m%d}로 바꿔 주세요"
    return f"주문일 {want}의 주문은 아직 낼 수 없어요. 지금 낼 수 있는 주문일은 {day}예요. 주문일을 {day:%Y%m%d}로 바꿔 주세요"


def _limit_text(right) -> str:
    return "한도 없음" if right.max_order_value is None else f"1건 한도 {right.max_order_value:,}원"


def _limits_and_weight():
    """화면이 거는 한도: 코드에 따로 정한 값은 없고, 묶음 검증이 계좌의 투자 지침(R-107)을 읽어요."""
    from ..risk import RiskLimits
    return RiskLimits(), None


def _set_rows(state, result, limits, weight_limit, picked_n: int) -> list[tuple]:
    """선택 묶음 검증: 항목마다 (항목, 내용, 설명, 결과, 통과 여부). 결과는 짧은 말이에요."""
    from ..ledger import Side
    lines = result.lines
    together = [i for ln in lines for i in ln.together]
    rows = []
    cash_bad = "INSUFFICIENT_CASH" in result.issues or "INSUFFICIENT_CASH" in together
    rows.append(("예수금", f"매수 {result.required_cash:,}원 (여유분 포함)",
                 f"주문가능 {result.available_cash:,}원 (잡힌 요청을 뺀 금액)",
                 "부족" if cash_bad else "통과", not cash_bad))
    buys = [ln for ln in lines if ln.item.side is Side.BUY and ln.post_weight is not None]
    top = max(buys, key=lambda ln: ln.post_weight, default=None)
    weight_bad = "WEIGHT_LIMIT" in together
    weight_limit = result.weight_limit
    rows.append(("종목별 비중", f"주문 후 최대 {state.instruments[top.item.symbol].name} {top.post_weight}%"
                 if top and top.item.symbol in state.instruments else "매수 없음",
                 (f"한도 종목당 {weight_limit}% (보유 + 미체결·앞 줄 매수)" if weight_limit is not None
                  else "종목당 한도 없음 (투자 지침)"),
                 "초과" if weight_bad else ("통과" if top else "없음"), False if weight_bad else (True if top else None)))
    any_buy = any(ln.item.side is Side.BUY for ln in lines)
    for code, item, after, cap, how in (
            ("TOTAL_STOCK_LIMIT", "총 투자한도", result.stock_after, result.guide.total_stock,
             "보유 평가 + 미체결·앞 줄 매수"),
            ("DAILY_BUY_LIMIT", "일일 매수 한도", result.buy_today_after, result.guide.daily_buy,
             "오늘 체결 매수 + 미체결·앞 줄 매수")):
        if cap is None:
            continue
        bad = code in together
        rows.append((item, f"주문 후 {after:,}원", f"한도 {cap:,}원 ({how})",
                     "초과" if bad else ("통과" if any_buy else "없음"), False if bad else (True if any_buy else None)))
    g = result.guide
    if g.ownership_pct is not None:
        owned = [ln for ln in lines if ln.post_ownership is not None]
        big = max(owned, key=lambda ln: ln.post_ownership, default=None)
        bad = [i for i in ("OWNERSHIP_LIMIT", "NO_LISTED_SHARES") if i in together]
        rows.append(("지분율", f"주문 후 최대 {state.instruments[big.item.symbol].name} {big.post_ownership}%"
                     if big and big.item.symbol in state.instruments else "주식 매수 없음",
                     f"한도 {g.ownership_pct}% (법인 전체 보유 + 미체결·앞 줄 매수 ÷ 상장주식수)",
                     check_short(bad) if bad else ("통과" if owned else "없음"),
                     False if bad else (True if owned else None)))
    if state.watch is not None:      # 공시 기준선 (R-123): 막지 않고 알려 줘요
        marked = [ln for ln in lines if ln.marks]
        due = [ln for ln in marked if any("경계" not in m for m in ln.marks)]
        rows.append(("공시 기준선", "; ".join(f"{ln.item.symbol} {m}" for ln in marked for m in ln.marks) or "없음",
                     "막지 않아요. 체결되면 보고 기한이 생겨요 (법인 전체 + 특별관계자 + 미체결·앞 줄, STP-5400)",
                     f"보고 대상 {len(due)}줄" if due else ("경계" if marked else "없음"), None))
    if g.price_dev_pct is not None:
        bad = "PRICE_DEVIATION" in together
        priced = any(ln.item.limit_price for ln in lines)
        rows.append(("가격 괴리", "지정가 줄" if priced else "지정가 없음", f"한도 현재가 ±{g.price_dev_pct}%",
                     "초과" if bad else ("통과" if priced else "없음"), False if bad else (True if priced else None)))
    if g.volume_pct is not None:
        sized = [ln for ln in lines if ln.post_volume is not None]
        big = max(sized, key=lambda ln: ln.post_volume, default=None)
        bad = [i for i in ("VOLUME_LIMIT", "NO_VOLUME") if i in together]
        rows.append(("거래량 비율", f"최대 {state.instruments[big.item.symbol].name} {big.post_volume}%"
                     if big and big.item.symbol in state.instruments else "없음",
                     f"한도 {g.volume_pct}% (오늘 같은 방향 체결 + 미체결·앞 줄 + 이 줄 ÷ 전일 거래량)",
                     check_short(bad) if bad else ("통과" if lines else "없음"),
                     False if bad else (True if lines else None)))
    if g.block_flagged:
        bad = "FLAGGED_ISSUE" in together
        rows.append(("주의 종목", "거래정지·정리매매·관리종목·투자경고·투자위험", "매수를 막아요 (종목 마스터)",
                     "걸림" if bad else ("통과" if any_buy else "없음"), False if bad else (True if any_buy else None)))
    if state.classes is not None and state.classes.caps:      # 목표 자산배분의 자산군 상한 (R-122)
        caps = state.classes.caps
        sized = [ln for ln in lines if ln.post_class is not None]
        big = max(sized, key=lambda ln: ln.post_class - caps[state.classes.class_of[ln.item.symbol]][0], default=None)
        bad = "CLASS_UPPER" in together
        warned = [w for ln in lines for w in ln.warnings]
        rule = ", ".join(f"{name} {format(up.normalize(), 'f')}% {'막음' if how == 'BLOCK' else '경고'}" for up, how, name in caps.values())
        rows.append(("자산군 상한", f"주문 후 {caps[state.classes.class_of[big.item.symbol]][2]} {big.post_class}%"
                     if big else "상한 건 자산군 매수 없음", f"상한 {rule} (목표 자산배분)",
                     "초과" if bad else (check_short(dict.fromkeys(warned)) if warned else ("통과" if big else "없음")),
                     False if bad else (True if big else None)))
    sells = [ln for ln in lines if ln.item.side is Side.SELL]
    sell_bad = "SHORT_SELL" in together
    rows.append(("매도가능수량", f"매도 {len(sells)}줄" if sells else "매도 없음", "보유 − 미체결 매도 − 앞 줄 매도",
                 "초과" if sell_bad else ("통과" if sells else "없음"), False if sell_bad else (True if sells else None)))
    biggest = max((ln.item.amount for ln in lines), default=0)
    max_bad = "MAX_ORDER_VALUE" in together
    rows.append(("1회 주문 금액", f"최대 {biggest:,}원",
                 "한도 없음" if result.max_order_value is None else f"건당 {result.max_order_value:,}원",
                 "초과" if max_bad else "통과", not max_bad))
    form = [i for i in dict.fromkeys([*result.issues, *together])
            if i not in ("INSUFFICIENT_CASH", "WEIGHT_LIMIT", "SHORT_SELL", "MAX_ORDER_VALUE", "GROUP_BLOCKED",
                         "TOTAL_STOCK_LIMIT", "DAILY_BUY_LIMIT", "OWNERSHIP_LIMIT", "NO_LISTED_SHARES",
                         "PRICE_DEVIATION", "FLAGGED_ISSUE", "VOLUME_LIMIT", "NO_VOLUME", "CLASS_UPPER")]
    rows.append(("주문 형식·계좌", "호가단위, 수량, 가격, 영업일, 계좌 상태, 킬 스위치",
                 check_short(form) if form else "모두 맞아요", check_short(form), not form))
    if not picked_n:
        rows = [(a, b, c, NOT_PICKED, None) for a, b, c, _, _ in rows]
    return rows


SET_COLUMNS = ("item", "value", "detail", "result", "ok")


def _set_result(result, rows, picked_n: int, extra: str = "") -> TxResult:
    from ..approval import describe
    verdict = ("체크한 줄이 없어요" if not picked_n else
               ("묶음 검증 통과" if result.ok else f"묶음 검증 불합격: {describe(result)}") + extra)
    return TxResult({"main": Dataset(SET_COLUMNS, tuple(rows))},
                    {"verdict": verdict, "picked": f"{picked_n}건", "required": result.required_cash,
                     "available": result.available_cash})


def _committed(state, reqs, skip=()) -> list:
    """이미 잡힌 요청의 아직 안 나간 줄 (나간 줄은 미체결 주문으로 잡혀 있어요). `skip`: 빼고 볼 요청 키."""
    from .. import approval
    return [approval._from_line(state, r, ln) for r in reqs if str(r.key) not in skip for ln in r.unsent]


def _issues_of(result, prefix: str) -> tuple:
    """묶음 검증 결과에서 한 요청(줄 키가 `요청키:`로 시작)에 걸린 사유. 계좌 전체 사유도 함께."""
    out = list(result.issues)
    for ln in result.lines:
        if ln.item.key.startswith(prefix):
            out += [i for i in ln.together if i != "GROUP_BLOCKED" or not any(ln.together[:1])]
    return tuple(dict.fromkeys(out))


def _drafts_checked(c: TxContext, p):
    """화면의 주문 줄과 체크한 줄의 묶음 검증. (상태, 줄, 체크한 줄, 줄마다 단건 결과, 묶음 결과, 잡힌 요청)."""
    from .. import approval
    from ..precheck import check_set
    limits, weight = _limits_and_weight()
    state = approval.account_state(c.books, c.today)
    drafts = priced_lines(c.books, state, parse_lines(p.get("lines")))
    picked = set(picked_keys(p.get("picked")))
    live = approval.requests(c.conn, account_id=c.account_id, from_date=c.today, statuses=approval.LIVE)
    committed = _committed(state, live)
    proposed = {d.key: approval._proposed(state, d.line.symbol, d.line.side, d.line.qty, d.line.limit_price,
                                          d.key, d.group) for d in drafts}
    alone = check_set(state, list(proposed.values()), committed, limits, weight)
    chosen = [proposed[d.key] for d in drafts if d.key in picked]
    together = check_set(state, chosen, committed, limits, weight)
    return state, drafts, chosen, {ln.item.key: ln for ln in alone.lines}, together, live


def _line_status(r, ln) -> str:
    return {"SENT": "SENT", "FAILED": "SEND_FAILED"}.get(ln.send_outcome or "", r.status)


ORDER_LINE_COLUMNS = ("key", "pickable", "symbol", "instrument_name", "asset_type", "side", "kind", "qty",
                      "limit_price", "amount", "alone", "together", "status", "request_no", "order_type", "line_no",
                      "request_key", "group", "alloc", "alloc_spec", "alloc_basis", "disclose", "price_now", "price_at")


def _mark_short(marks) -> str | None:
    """공시 표시를 열에 맞게: 대량보유 5% 넘음 (4.5% → 5.5%) -> 대량보유 5% 넘음."""
    return ", ".join(m.split(" (")[0] for m in marks) or None


def _alloc_text(alloc, names: dict[str, str] | None = None) -> str | None:
    """주문 줄의 장부 칸: 장부 하나면 그 이름, 여럿이면 `장부 2개` (나눔은 오른쪽 장부 배분 표에서)."""
    if not alloc:
        return None
    if len(alloc) == 1:
        b = next(iter(alloc))
        return (names or {}).get(b, b)
    return f"장부 {len(alloc)}개"


def _alloc_cells(alloc, names, ratio=None) -> tuple[str | None, str | None, str | None]:
    """(장부 칸, 오른쪽 표가 받을 `B0001=12/B0003=8`, 근거). 비율표로 나눈 줄은 장부 칸에 비율표 이름이 보여요."""
    spec = "/".join(f"{b}={q}" for b, q in alloc.items()) if alloc else None
    if ratio is not None and alloc:
        return f"{ratio.name} (비율표)", spec, f"비율표 {ratio.ratio_id} {ratio.name}"
    return _alloc_text(alloc, names), spec, "장부 배분" if alloc else None


def _order_ratio(c: TxContext, p):
    """이번 주문의 비율표 (비우면 계좌 기본, NONE이면 안 씀)."""
    from ..allocation import AllocationError, chosen_ratio
    try:
        return chosen_ratio(c.conn, c.account_id, p.get("ratio"))
    except AllocationError as e:
        raise TxError(str(e)) from None


def _order_lines(c: TxContext, p) -> TxResult:
    """STP-1210 주문 작성: 화면에서 쓴 줄(저장 전)과 줄마다 단건·묶음 결과. 이미 잡힌 요청은 묶음 검증에만 더해요."""
    from .. import approval
    day, viewing = _order_view(c, p)
    if viewing:   # 지금 낼 수 있는 주문일이 아니면 그날 주문지의 줄을 보기만 해요. 쓴 줄은 화면에 남고 서버는 보지 않아요
        p = {**p, "lines": "", "picked": ""}
    state, drafts, chosen, alone, together, _ = _drafts_checked(c, p)
    from ..allocation import books as list_books, ratio_split, uses_allocation
    from ..ledger import Side
    book_names = {b.book_id: b.name for b in list_books(c.conn, account_id=c.account_id)}
    ratio = _order_ratio(c, p)
    by_key = {ln.item.key: ln for ln in together.lines}
    from ..quotes import latest_quotes
    quotes = latest_quotes(c.conn, c.today)

    def price_now(sym):   # 현재가 칸 (12/6 '현재가 불러오기'): run이 받아 둔 값과 그 시각, 없으면 평가에 쓰는 최근 종가
        if sym in quotes:
            return quotes[sym].price, f"현재가 {quotes[sym].at:%H:%M}"
        return state.prices.get(sym), "최근 종가" if state.prices.get(sym) else None
    # 12/6 사용자: 이 화면은 새 주문만 써요. 결재 요청한 주문지는 주문·체결 블로터(STP-1200)와 주문지의 줄(STP-5101)에서만 봐요.
    rows, mine = [], []
    for d in drafts:
        a, inst = alone[d.key], state.instruments.get(d.line.symbol)
        t = by_key.get(d.key)
        by_ratio = ratio is not None and not d.alloc and d.line.side is Side.BUY
        cells = _alloc_cells(ratio_split(ratio, d.line.qty), book_names, ratio) if by_ratio \
            else _alloc_cells(d.alloc, book_names)
        mine.append((d.key, True, d.line.symbol, inst.name if inst else "", inst.asset_type.value if inst else "",
                     d.line.side.value, d.kind, d.line.qty, d.line.limit_price,
                     a.item.amount if a.item.ref_price else None, check_short(a.alone),
                     check_line(t) if t else NOT_PICKED, DRAFT, None,
                     "BASKET" if d.group else "SINGLE", None, None, d.group or None, *cells,
                     _mark_short(t.marks if t else a.marks), *price_now(d.line.symbol)))
    rows += mine
    if viewing:
        rows = _request_rows(c, state, viewing, book_names)
    user, rights = _who(c)
    lock = _write_lock(c, user, rights) or order_date_lock(p.get("order_date"), day)
    if not lock and not chosen:
        lock = "결재 요청할 줄을 체크하세요"
    elif not lock and len({x.group for x in chosen}) > 1:
        lock = "바스켓에서 온 줄은 바스켓 줄끼리 요청해요(요청 한 건이 돼요). 낱개 줄은 따로 체크하세요"
    elif not lock and not together.ok:
        lock = f"묶음 검증에 걸려요: {approval.describe(together)}"
    send = lock
    if not send:
        right = rights.get("ORDER_APPROVE")
        if right is None:
            send = f"{user}에게 주문 승인 권한이 없어요. 결재 요청만 할 수 있어요"
        elif not right.self_approve:
            send = f"{user}의 승인 권한에 셀프 승인 허용이 없어요. 결재 요청만 할 수 있어요"
        elif approval.over_limit(right, chosen):
            send = (f"{'바스켓 합계' if any(x.group for x in chosen) else '주문금액'} "
                    f"{approval.over_limit(right, chosen)[1]:,}원이 1건 승인 한도 {right.max_order_value:,}원을 넘어요. "
                    "결재 요청만 할 수 있어요")
    acct = c.conn.execute("select a.account_id || ' ' || a.alias || coalesce(' · ' || co.alias, '') from trading_accounts a"
                          " left join companies co using (company_id) where a.account_id = %s", (c.account_id,)).fetchone()
    meta = {"account": acct[0] if acct else c.account_id, "order_date": day.isoformat(), "user": user,
            "request_lock": lock, "send_lock": send, "ratio": None,     # 배분을 쓰지 않는 계좌는 비율표 표시도 없어요
            "view_only": None}
    if viewing:
        meta.update(order_date=viewing.isoformat(), view_only=f"주문지 {len({r[13] for r in rows})}건",   # 새 주문일은 잠긴 버튼·묶음 판단에
                    request_lock=view_lock(viewing, day), send_lock=view_lock(viewing, day))
    if uses_allocation(c.conn, c.account_id):
        meta["ratio"] = (f"{ratio.name} ({ratio.text(book_names)})" if ratio else "안 씀 (장부를 정하지 않은 매수 줄은 기본 장부)")
    return TxResult({"main": Dataset(ORDER_LINE_COLUMNS, tuple(rows))}, meta)


def _order_view(c: TxContext, p) -> tuple[dt.date, dt.date | None]:
    """(지금 낼 수 있는 주문일, 조회만 할 주문일). 12/6 사용자: 주문일이 낼 수 있는 날이 아니면 이 화면은 그날 주문 내역 조회예요."""
    from .. import approval
    day = approval.order_day(c.calendar, c.moment())
    want = p.get("order_date")
    return day, (want if want is not None and want != day else None)


def view_lock(want: dt.date, day: dt.date) -> str:
    return f"주문일 {want:%Y%m%d}은 조회만 해요. 새 주문은 주문일을 {day:%Y%m%d}로 바꿔 쓰세요"


def _request_rows(c: TxContext, state, trade_date: dt.date, book_names) -> list[tuple]:
    """그 주문일에 이 계좌가 낸 주문지의 줄 (보기만, 체크 안 됨). 줄 번호는 주문지 번호 R0001-01로 보여요."""
    from .. import approval
    from ..allocation import line_books, ratios as list_ratios
    all_ratios = {r.ratio_id: r for r in list_ratios(c.conn, c.account_id)}
    basis = {(rno, lno): rid for rno, lno, rid in c.conn.execute(
        "select distinct a.request_no, a.line_no, a.ratio_id from order_request_allocations a"
        " join order_requests q using (trade_date, request_no) where q.account_id = %s and a.trade_date = %s"
        " and a.ratio_id is not null", (c.account_id, trade_date))}
    rows = []
    for r in sorted(approval.requests(c.conn, account_id=c.account_id, trade_date=trade_date), key=lambda r: r.key):
        split = line_books(c.conn, r.trade_date, r.request_no)
        for ln in r.lines:
            inst = state.instruments.get(ln.symbol)
            price = ln.limit_price or state.prices.get(ln.symbol)
            rows.append((f"{r.key}:{ln.line_no}", False, ln.symbol, inst.name if inst else "",
                         inst.asset_type.value if inst else "", ln.side.value, "지정가" if ln.limit_price else "시장가",
                         ln.qty, ln.limit_price, ln.qty * price if price else None, None, None,
                         _line_status(r, ln), r.request_no, r.order_type, ln.line_no, str(r.key), None,
                         *_alloc_cells(split.get(ln.line_no), book_names,
                                       all_ratios.get(basis.get((r.request_no, ln.line_no)))), None, None, None))
    return rows


def _order_lines_simple(c: TxContext, p) -> TxResult:
    """STP-1210 주식 주문: 장부를 고르지 않아요. 배분을 쓰는 계좌는 매수 줄이 계좌 기본 비율표로 나뉘고 머리에 그 이름만."""
    res = _order_lines(c, {k: v for k, v in p.items() if k != "ratio"})
    from ..allocation import default_ratio, uses_allocation
    if uses_allocation(c.conn, c.account_id):
        r = default_ratio(c.conn, c.account_id)
        res.meta["ratio"] = r.name if r else "없음 (기본 장부)"
    return res


def _order_set(c: TxContext, p) -> TxResult:
    """STP-1210 선택 묶음 검증: 체크한 줄 + 이미 잡힌 요청(결재 대기·승인 후 미전송). 조회만 하는 주문일이면 체크한 줄 없이."""
    from .. import approval
    day, viewing = _order_view(c, p)
    if viewing:
        p = {**p, "lines": "", "picked": ""}
    state, drafts, chosen, alone, together, _ = _drafts_checked(c, p)
    limits, weight = _limits_and_weight()
    rows = _set_rows(state, together, limits, weight, len(chosen))
    user, rights = _who(c)
    right = rights.get("ORDER_APPROVE")
    if right is None:
        who = (f"{user}: 승인 권한 없음", "요청만", None)
    elif not right.self_approve:
        who = (f"{user}: 셀프 승인 허용 없음 ({_limit_text(right)})", "요청만", None)
    else:
        over = approval.over_limit(right, chosen) is not None    # 요청 1건 단위: 바스켓은 합계 (C-13)
        who = (f"{user}: 셀프 승인 허용 ({_limit_text(right)})", "한도 초과, 요청만" if over else "셀프 승인 가능", None)
    basket = any(x.group for x in chosen)
    rows.append(("결재", f"{'바스켓 요청 1건' if basket else f'단건 요청 {len(chosen)}건'}, {sum(x.amount for x in chosen):,}원",
                 who[0], who[1] if chosen else NOT_PICKED, who[2]))
    res = _set_result(together, rows, len(chosen))
    if viewing:
        res.meta["verdict"] = f"조회만 해요 (새 주문은 주문일 {day:%Y%m%d})"   # 표 머리 배지라 짧게 (12/7)
    return res


HISTORY_COLUMNS = ("at", "action", "actor", "self_approved", "line_no", "client_id", "reason")


def _approval_history(c: TxContext, p) -> TxResult:
    """요청 하나의 결재 이력(요청 단위)과 전송 이력(줄 단위), 시각 순. 그때의 묶음 검증 결과는 DB에 남아 있어요."""
    from .. import approval
    if not p.get("request_key"):
        return TxResult({"main": Dataset(HISTORY_COLUMNS, ())})
    k = approval.parse_key(p["request_key"], c.today)
    rows = [(at, approval.ACTIONS.get(a, a), actor, "셀프 승인" if self_ok else None, None, None, reason, 0, i)
            for i, at, a, actor, self_ok, reason in c.conn.execute(
                "select id, at, action, actor, self_approved, reason from order_approvals"
                " where trade_date = %s and request_no = %s", (k.trade_date, k.request_no))]
    rows += [(at, approval.SEND_OUTCOMES.get(o, o), "run", None, line_no, cid, reason, 1, i)
             for i, at, o, line_no, cid, reason in c.conn.execute(
                 "select id, at, outcome, line_no, client_id, reason from order_sends"
                 " where trade_date = %s and request_no = %s", (k.trade_date, k.request_no))]
    rows.sort(key=lambda r: (r[0], r[7], r[8]))
    return TxResult({"main": Dataset(HISTORY_COLUMNS, tuple(r[:7] for r in rows))})


REQUEST_FILTERS = ("PENDING", "APPROVED", "REJECTED", "CANCELED", "SENT", "SEND_FAILED", "EXPIRED")


def _approvals_checked(c: TxContext, p):
    """STP-5100: (상태, 보이는 요청, 체크한 요청, 요청마다 혼자 본 사유, 체크한 결재 대기 요청의 묶음 결과)."""
    from .. import approval
    from ..precheck import check_set
    limits, weight = _limits_and_weight()
    status = p.get("status")
    if status and status not in REQUEST_FILTERS:
        raise TxError(f"상태는 {', '.join(REQUEST_FILTERS)} 가운데 하나예요")
    reqs = approval.requests(c.conn, account_id=c.account_id, trade_date=p.get("trade_date"),
                             from_date=None if p.get("trade_date") else c.today,
                             statuses=(status,) if status else None)
    picked = set(picked_keys(p.get("picked")))
    state = approval.account_state(c.books, c.today)
    approved = approval.requests(c.conn, account_id=c.account_id, from_date=c.today, statuses=("APPROVED",))
    committed = _committed(state, approved, skip=picked)
    alone = {}
    for r in reqs:
        if r.status == "PENDING":
            res = check_set(state, [approval._from_line(state, r, ln) for ln in r.lines], committed, limits, weight)
            alone[str(r.key)] = _issues_of(res, f"{r.key}:")
    keys = approval.parse_keys(sorted(picked), c.today) if picked else []
    chosen_reqs = [r for r in approval.requests(c.conn, account_id=c.account_id, keys=keys)
                   if r.status in approval.LIVE] if keys else []
    chosen = [approval._from_line(state, r, ln) for r in chosen_reqs if r.status == "PENDING" for ln in r.lines]
    together = check_set(state, chosen, committed, limits, weight)
    return state, reqs, chosen_reqs, alone, together


def _request_amount(state, r) -> int | None:
    prices = [(ln.limit_price or state.prices.get(ln.symbol)) for ln in r.lines]
    return None if None in prices else sum(ln.qty * pr for ln, pr in zip(r.lines, prices))


def _request_groups(conn, account_id: str) -> dict:
    """그룹 공동 매수 (R-127): 이 계좌 요청 가운데 그룹 주문에 묶인 것 → (G0001, '승인 1/2')."""
    from ..group_orders import groups
    out = {}
    for g in groups(conn, account_id=account_id):
        done = sum(m.status in ("APPROVED", "SENT") for m in g.members)
        for m in g.members:
            if m.account_id == account_id:
                out[(m.trade_date, m.request_no)] = (g.label, f"승인 {done}/{len(g.members)}")
    return out


def _approval_requests(c: TxContext, p) -> TxResult:
    """STP-5100 결재할 요청: 요청 한 건이 한 행(바스켓도 한 행). 체크한 요청을 승인하면 어떻게 되는지도."""
    from .. import approval
    state, reqs, chosen_reqs, alone, together = _approvals_checked(c, p)
    picked_pending = {str(r.key) for r in chosen_reqs if r.status == "PENDING"}
    fvoci = {(td, rno) for td, rno in c.conn.execute(          # 장부 배분에 FVOCI 장부 몫이 있는 요청 (R-120)
        "select distinct v.trade_date, v.request_no from order_line_books_v v join ledger_books b using (book_id)"
        " join order_requests q using (trade_date, request_no) where q.account_id = %s and b.purpose = 'FVOCI'",
        (c.account_id,))}
    grouped = _request_groups(c.conn, c.account_id)
    rows = []
    for r in reqs:
        k = str(r.key)
        first = r.lines[0]
        inst = state.instruments.get(first.symbol)
        name = (inst.name if inst else first.symbol) + (f" 외 {len(r.lines) - 1}종목" if len(r.lines) > 1 else "")
        sides = {ln.side.value for ln in r.lines}
        rows.append((k, r.status in approval.LIVE, r.trade_date, r.request_no, r.order_type, r.created_by,
                     first.symbol, name, inst.asset_type.value if inst else "", sides.pop() if len(sides) == 1 else None,
                     len(r.lines), _request_amount(state, r),
                     check_short(alone[k]) if k in alone else "",
                     check_short(_issues_of(together, f"{k}:")) if k in picked_pending else
                     (NOT_PICKED if r.status == "PENDING" else ""), r.status, r.approved_by, r.last_reason,
                     "Y" if (r.trade_date, r.request_no) in fvoci else "N", *grouped.get((r.trade_date, r.request_no), (None, None))))
    user, rights = _who(c)
    right = rights.get("ORDER_APPROVE")
    pending = [r for r in chosen_reqs if r.status == "PENDING"]
    lock = "" if right else f"{user}에게 이 계좌의 주문 승인 권한이 없어요"
    reject = lock
    if not lock:
        if not pending:
            lock = reject = "결재 대기 요청을 체크하세요"
        elif len(pending) < len(chosen_reqs):
            lock = reject = "결재 대기가 아닌 요청이 섞여 있어요 (승인·반려는 결재 대기만)"
        elif any(r.created_by == user for r in pending) and not right.self_approve:
            lock = f"본인이 쓴 요청이 있어요. {user}의 권한에 셀프 승인 허용이 없어 다른 승인자가 승인해야 해요"
        elif approval.over_limit(right, [x.item for x in together.lines]):
            key, amount = approval.over_limit(right, [x.item for x in together.lines])
            lock = f"요청 {key.split(':')[0].rsplit('-', 1)[-1]}의 금액 {amount:,}원이 {_limit_text(right)}을 넘어요"
        elif not together.ok:
            lock = f"묶음 검증에 걸려요: {approval.describe(together)}"
    cancel = "" if chosen_reqs else "취소할 요청을 체크하세요"
    if not cancel and any(r.created_by != user for r in chosen_reqs):
        cancel = f"작성자만 요청을 취소할 수 있어요 ({user}가 쓰지 않은 요청이 있어요)"
    elif not cancel and any(len(r.unsent) < len(r.lines) for r in chosen_reqs):
        cancel = "이미 나간 줄이 있는 요청은 거둘 수 없어요 (나간 주문은 주문 취소로)"
    return TxResult({"main": Dataset(("request_key", "pickable", "trade_date", "request_no", "order_type", "created_by",
                                      "symbol", "instrument_name", "asset_type", "side", "line_count", "amount",
                                      "alone", "together", "status", "approved_by", "last_reason", "fvoci",
                                      "group_label", "group_progress"), tuple(rows))},
                    {"user": user, "approve_lock": lock, "reject_lock": reject, "cancel_lock": cancel})


def _answer(ln) -> str:
    """증권사 답 (R-103): 접수, 거부, 결과 미확인(보냈는데 답이 없음), 아직 안 보냈으면 빈칸."""
    if ln.awaiting_ack:
        return "결과 미확인"
    return {"ACCEPTED": "접수", "REJECTED": "거부"}.get(ln.ack_outcome or "", "")


def _request_lines(c: TxContext, p) -> TxResult:
    """STP-5100 요청의 줄: 고른 요청의 종목 줄과 줄마다 전송 결과."""
    from .. import approval
    from ..allocation import books as list_books, line_books
    cols = ("line_no", "symbol", "instrument_name", "asset_type", "side", "kind", "qty", "limit_price", "amount",
            "send_outcome", "client_id", "send_reason", "broker_answer", "order_no",
            "books", "fvoci", "alloc_spec", "alloc_basis")
    if not p.get("request_key"):
        return TxResult({"main": Dataset(cols, ())})
    k = approval.parse_key(p["request_key"], c.today)
    found = approval.requests(c.conn, account_id=c.account_id, keys=[k])
    state = approval.account_state(c.books, c.today) if found else None
    bks = {b.book_id: b for b in list_books(c.conn, account_id=c.account_id)}
    names = {b: x.name for b, x in bks.items()}
    rows = []
    for r in found:
        split = line_books(c.conn, r.trade_date, r.request_no)       # 결재 요청 때 고정된 장부별 수량 (R-120)
        basis = _line_ratios(c, r.trade_date, r.request_no)
        for ln in r.lines:
            inst = state.instruments.get(ln.symbol)
            price = ln.limit_price or state.prices.get(ln.symbol)
            alloc = split.get(ln.line_no)
            text, spec, why = _alloc_cells(alloc, names, basis.get(ln.line_no))
            fvoci = "Y" if any(bks[b].purpose == "FVOCI" for b in (alloc or {}) if b in bks) else "N"
            rows.append((ln.line_no, ln.symbol, inst.name if inst else "", inst.asset_type.value if inst else "",
                         ln.side.value, "지정가" if ln.limit_price else "시장가", ln.qty, ln.limit_price,
                         ln.qty * price if price else None, ln.send_outcome, ln.client_id,
                         ln.send_reason or (ln.ack_detail if ln.ack_outcome == "REJECTED" else None),
                         _answer(ln), ln.order_no, text, fvoci, spec, why))
    return TxResult({"main": Dataset(cols, tuple(rows))})


REQUEST_BOOK_COLUMNS = ("line_no", "symbol", "instrument_name", "asset_type", "side", "book_id", "book_name", "purpose",
                        "fund_source", "qty", "ratio", "basis")


def _request_books(c: TxContext, p) -> TxResult:
    """STP-5100 장부 배분: 고른 요청의 줄마다 결재 요청 때 고정된 장부별 수량 (승인자가 보유 목적을 보고 승인하도록, R-120)."""
    from .. import approval
    from ..allocation import books as list_books
    if not p.get("request_key"):
        return TxResult({"main": Dataset(REQUEST_BOOK_COLUMNS, ())})
    k = approval.parse_key(p["request_key"], c.today)
    bks = {b.book_id: b for b in list_books(c.conn, account_id=c.account_id)}
    basis = _line_ratios(c, k.trade_date, k.request_no)
    lines = {ln.line_no: ln for r in approval.requests(c.conn, account_id=c.account_id, keys=[k]) for ln in r.lines}
    rows = []
    for lno, book, qty, specified in c.conn.execute(
            "select line_no, book_id, qty, specified from order_line_books_v where trade_date = %s and request_no = %s"
            " order by line_no, book_id", (k.trade_date, k.request_no)):
        ln, b = lines.get(lno), bks.get(book)
        if ln is None or b is None:
            continue
        why = (f"비율표 {basis[lno].name}" if lno in basis else "장부 배분" if specified else
               "가진 장부" if ln.side.value == "SELL" else "기본 장부")
        rows.append((lno, ln.symbol, *_inst(c, ln.symbol), ln.side.value, book, b.name, b.purpose, b.fund_source,
                     int(qty), round(int(qty) / ln.qty * 100, 2) if ln.qty else None, why))
    return TxResult({"main": Dataset(REQUEST_BOOK_COLUMNS, tuple(rows))})


def _line_ratios(c: TxContext, trade_date, request_no) -> dict:
    """요청 줄마다 장부 배분의 근거가 된 비율표 (비율표로 나눈 줄만)."""
    from ..allocation import ratios
    every = {x.ratio_id: x for x in ratios(c.conn, c.account_id)}
    return {lno: every[rid] for lno, rid in c.conn.execute(
        "select distinct line_no, ratio_id from order_request_allocations where trade_date = %s and request_no = %s"
        " and ratio_id is not null", (trade_date, request_no)) if rid in every}


def _request_wide(c: TxContext, p) -> TxResult:
    """STP-5101 요청의 줄 (넓게): 5100과 같은 줄에 요청 안 금액 비중, 위에 요청 요약 한 줄."""
    from .. import approval
    base = _request_lines(c, p).datasets["main"]
    amt = base.columns.index("amount")
    total = sum(r[amt] or 0 for r in base.rows)
    lines = Dataset((*base.columns, "share"),
                    tuple((*r, round((r[amt] or 0) / total, 4) if total else None) for r in base.rows))
    head = ()
    if p.get("request_key"):
        k = approval.parse_key(p["request_key"], c.today)
        for r in approval.requests(c.conn, account_id=c.account_id, keys=[k]):
            sent = sum(1 for ln in r.lines if ln.send_outcome == "SENT")
            head = ((f"{r.trade_date:%Y%m%d}-{r.request_no}", approval.ORDER_TYPES.get(r.order_type, r.order_type),
                     r.status, len(r.lines), total, f"{sent} / {len(r.lines)}",
                     f"{r.created_by} → {r.approved_by or '승인 전'}"),)
    return TxResult({"main": lines, "head": Dataset(("request_key", "order_type", "status", "line_count", "total",
                                                     "sent", "people"), head)})


def _approval_set(c: TxContext, p) -> TxResult:
    """STP-5100 선택 묶음 검증: 체크한 결재 대기 요청 + 이미 승인했지만 아직 안 나간 요청. 내 승인 한도도."""
    from .. import approval
    state, reqs, chosen_reqs, alone, together = _approvals_checked(c, p)
    limits, weight = _limits_and_weight()
    n = len([r for r in chosen_reqs if r.status == "PENDING"])
    rows = _set_rows(state, together, limits, weight, n)
    user, rights = _who(c)
    right = rights.get("ORDER_APPROVE")
    biggest = max(approval.request_amounts([ln.item for ln in together.lines]).values(), default=0)
    if right is None:
        rows.append(("내 승인 한도", f"{user}: 승인 권한 없음", "", "권한 없음" if n else NOT_PICKED, False if n else None))
    else:
        over = right.max_order_value is not None and biggest > right.max_order_value
        mine = sum(1 for r in chosen_reqs if r.created_by == user)
        rows.append(("내 승인 한도", f"요청 1건 최대 {biggest:,}원",
                     f"{user}: {_limit_text(right)}, 셀프 승인 {'허용' if right.self_approve else '안 됨'}"
                     + (f" (본인 요청 {mine}건)" if mine else ""),
                     NOT_PICKED if not n else ("초과" if over else ("셀프 승인 안 됨" if mine and not right.self_approve
                                                                     else "한도 안")),
                     None if not n else not over and not (mine and not right.self_approve)))
    return _set_result(together, rows, n)


def _app_users(c: TxContext, p) -> TxResult:
    """STP-5200 사용자: 사용자 마스터(오늘의 이름·부서·상태)와 권한 그룹·결재 권한 수. 목록은 작은 창으로 (R-155)."""
    from .. import approval, login
    from .. import screen_rights as sr
    user, _ = _who(c)
    logins = login.statuses(c.conn)
    roles = {}
    for uid, rid, name in c.conn.execute("select r.user_id, r.role_id, v.name from user_roles_v r"
                                         " join screen_roles_v v using (role_id) order by r.role_id"):
        roles.setdefault(uid, []).append([rid, name])
    rows = []
    for u in sr.users(c.conn, c.today):
        rights = c.conn.execute(
            "select right_code, account_id, max_order_value, self_approve from user_rights_v"
            " where user_id = %s order by right_code, account_id nulls first", (u.user_id,)).fetchall()
        mine = roles.get(u.user_id, [])
        role_pop = {"title": f"{u.user_id} 권한 그룹", "head": ["그룹 ID", "권한 그룹명"], "num": [False, False],
                    "rows": mine} if mine else None
        right_pop = {"title": f"{u.user_id} 결재 권한 (오늘)", "head": ["권한", "계좌", "1건 한도", "셀프 승인"],
                     "num": [False, False, True, False],
                     "rows": [[approval.RIGHTS[code], acct or "모든 계좌",
                               "" if code != "ORDER_APPROVE" else "한도 없음" if limit is None else f"{limit:,}",
                               "Y" if self_ok else ""] for code, acct, limit, self_ok in rights]} if rights else None
        created = c.conn.execute("select created_at from app_users where user_id = %s", (u.user_id,)).fetchone()[0]
        st = logins.get(u.user_id)
        rows.append((u.user_id, u.name, u.dept, u.status, f"{len(mine)}개" if mine else "없음", role_pop,
                     f"{len(rights)}개" if rights else "없음", right_pop, st.label if st else "미설정",
                     st.last_login if st else None, st.failures if st else 0, created, u.user_id == user))
    on = sr.enforced(c.conn)
    return TxResult({"main": Dataset(("user_id", "name", "dept", "status", "roles", "role_parts", "rights", "right_parts",
                                      "login", "last_login", "failures", "created_at", "me"), tuple(rows))},
                    {"user": user, "admin_lock": _admin_lock(c, user), "selected": user,
                     "enforced": "켜짐 (그룹에 배정된 화면만)" if on else "꺼짐 (그룹 배정 전이라 모든 화면이 열려 있어요)",
                     "login": "켜짐 (아이디·비밀번호로 들어와요)" if login.enabled(c.conn)
                     else "꺼짐 (비밀번호가 아직 없어 PC 로그인 이름이 사용자예요)"})


def _screen_list() -> list[dict]:
    """권한 그룹에 권한을 주는 대표 화면 (메뉴 순서). 화면 정의는 서버가 떠 있는 동안 바뀌지 않아요."""
    global _SCREENS
    if _SCREENS is None:
        from .definitions import load_menu, load_screens, representative_screens
        _SCREENS = representative_screens(load_menu(), load_screens())
    return _SCREENS


_SCREENS = None


def _user_screens(c: TxContext, p) -> TxResult:
    """STP-5200 사용자의 화면 권한: 대표 화면마다 지금 권한과 근거 그룹 (R-155)."""
    from .. import screen_rights as sr
    if not p.get("user_id"):
        raise TxError("사용자 ID가 필요해요")
    acc = sr.access_of(c.conn, p["user_id"], c.today)
    listed = _screen_list()
    why = {sid: w for sid, _, w in sr.effective_screens(c.conn, p["user_id"], [s["id"] for s in listed])}
    rows = []
    for s in listed:
        lv = acc.level(s["id"])
        reason = (acc.blocked if acc.blocked else "그룹 배정 전 (모든 화면 열림)" if not acc.enforced
                  else sr.ADMIN_ONLY_WHY if s["id"] in sr.ADMIN_ONLY
                  else "권한 관리자 (늘 열림)" if lv == "WRITE" and not why.get(s["id"]) and s["id"] == sr.MANAGE_SCREEN
                  else why.get(s["id"]) or "")
        rows.append((s["area"], s["id"], s["title"], lv, reason))
    return TxResult({"main": Dataset(("area", "screen_id", "title", "access", "why"), tuple(rows))})


def _user_role_history(c: TxContext, p) -> TxResult:
    """STP-5200 사용자의 권한 그룹 이력: 배정·해제 행과 지금 적용되는지."""
    if not p.get("user_id"):
        raise TxError("사용자 ID가 필요해요")
    rows = c.conn.execute("""
        select r.row_id, r.role_id, v.name, r.granted, (a.row_id is not null), r.changed_by, r.reason, r.created_at
          from user_roles r join screen_roles_v v using (role_id)
          left join user_roles_v a on a.row_id = r.row_id
         where r.user_id = %s order by r.row_id desc""", (p["user_id"],)).fetchall()
    return TxResult({"main": Dataset(("row_id", "role_id", "role_name", "granted", "state", "changed_by", "reason",
                                      "created_at"),
                                     tuple((rid, role, name, "배정" if g else "해제", "적용 중" if now else "지난 행", by,
                                            reason, at) for rid, role, name, g, now, by, reason, at in rows))})


def _screen_roles(c: TxContext, p) -> TxResult:
    """STP-5200 권한 그룹: 그룹마다 사용자 수와 처리·조회 화면 수."""
    user, _ = _who(c)
    rows = c.conn.execute("""
        select v.role_id, v.name, v.description, v.in_use,
               (select count(*) from user_roles_v u where u.role_id = v.role_id),
               (select count(*) from role_screens_v s where s.role_id = v.role_id and s.access = 'WRITE'),
               (select count(*) from role_screens_v s where s.role_id = v.role_id and s.access = 'READ')
          from screen_roles_v v order by v.role_id""").fetchall()
    return TxResult({"main": Dataset(("role_id", "name", "description", "in_use", "users", "writes", "reads"),
                                     tuple(rows))},
                    {"admin_lock": _admin_lock(c, user)})


def _role_screen_rows(c: TxContext, p) -> TxResult:
    """STP-5200 그룹의 화면 권한: 메뉴 순서대로 대표 화면(시스템 관리자 고유 화면 빼고), 행이 없는 화면은 권한 없음."""
    from .. import screen_rights as sr
    if not p.get("role_id"):
        raise TxError("권한 그룹 ID가 필요해요")
    user, _ = _who(c)
    now = {sid: (acc, by, at) for sid, acc, by, at in c.conn.execute(
        "select screen_id, access, changed_by, created_at from role_screens_v where role_id = %s", (p["role_id"],))}
    rows = tuple((s["area"], s["group"], s["id"], s["title"], s["subs"], *now.get(s["id"], ("NONE", None, None)))
                 for s in _screen_list() if s["id"] not in sr.ADMIN_ONLY)   # 시스템 관리자 고유 화면은 그룹에 주지 않아요
    return TxResult({"main": Dataset(("area", "group", "screen_id", "title", "subs", "access", "changed_by", "created_at"),
                                     rows)},
                    {"admin_lock": _admin_lock(c, user)})


def _role_all_users(c: TxContext, p) -> TxResult:
    """STP-5200 그룹 사용자 탭 가운데: 모든 사용자와 고른 그룹에 있는지. 사용 중이고 아직 없는 사용자만 체크해요."""
    from .. import screen_rights as sr
    if not p.get("role_id"):
        raise TxError("권한 그룹 ID가 필요해요")
    here = set(sr.members(c.conn, p["role_id"]))
    rows = tuple((u.user_id, u.name, u.dept, u.status, "Y" if u.user_id in here else "N",
                  u.active and u.user_id not in here) for u in sr.users(c.conn, c.today))
    return TxResult({"main": Dataset(("user_id", "name", "dept", "status", "here", "can_pick"), rows)})


def _role_members(c: TxContext, p) -> TxResult:
    """STP-5200 그룹 사용자: 지금 그 그룹에 배정된 사용자."""
    from .. import screen_rights as sr
    if not p.get("role_id"):
        raise TxError("권한 그룹 ID가 필요해요")
    names = {u.user_id: u for u in sr.users(c.conn, c.today)}
    rows = c.conn.execute("select user_id, changed_by, created_at from user_roles_v where role_id = %s order by user_id",
                          (p["role_id"],)).fetchall()
    return TxResult({"main": Dataset(("user_id", "name", "dept", "changed_by", "created_at"),
                                     tuple((uid, names[uid].name, names[uid].dept, by, at) for uid, by, at in rows))})


def _admin_lock(c: TxContext, user: str) -> str:
    from .. import approval
    if not approval.has_users(c.conn):
        return ""      # 첫 사용자는 누구나 등록하고, 자기에게 권한 관리를 줘요
    admins = c.conn.execute("select count(*) from user_rights_v where right_code = 'RIGHTS_ADMIN'").fetchone()[0]
    if not admins:
        return ""
    if "RIGHTS_ADMIN" not in approval.rights_of(c.conn, user, None, c.today):
        return f"{user}에게 권한 관리 권한이 없어요"
    return ""


def _user_rights(c: TxContext, p) -> TxResult:
    """STP-5200 권한 이력: 고치지 않고 쌓인 부여·회수 행. 지금 적용되는 행과 예정인 행을 표시해요."""
    if not p.get("user_id"):
        raise TxError("사용자 ID가 필요해요")
    user, _ = _who(c)
    rows = c.conn.execute("""
        select r.right_row_id, r.right_code, r.account_id, r.granted, r.max_order_value, r.self_approve,
               r.effective_from, r.granted_by, r.reason, r.created_at,
               case when v.right_row_id is not null then '적용 중'
                    when r.effective_from > %s then '예정' else '지난 행' end
          from user_rights r left join user_rights_v v using (right_row_id)
         where r.user_id = %s order by r.right_row_id desc""", (c.today, p["user_id"])).fetchall()
    rows = tuple((rid, code, acct or "모든 계좌", "부여" if granted else "회수", limit, "허용" if self_ok else "", since, by,
                  reason, at,
                  state) for rid, code, acct, granted, limit, self_ok, since, by, reason, at, state in rows)
    return TxResult({"main": Dataset(("right_row_id", "right_code", "account_id", "granted", "max_order_value",
                                      "self_approve", "effective_from", "granted_by", "reason", "created_at",
                                      "state"), rows)},
                    {"admin_lock": _admin_lock(c, user)})


# ---------- 투자 지침 (STP-5300, R-107) ----------
NEAR_LIMIT = 80   # 사용률(%)이 이 이상이면 '한도 근접'

def _guide_lock(c: TxContext) -> str:
    """지침 추가·한도 변경 버튼: 지침은 매핑된 모든 계좌에 걸려서 모든 계좌의 권한 관리 권한이 있어야 해요."""
    from .. import approval
    if not approval.has_users(c.conn):
        return ""
    user = approval.actor()
    if "RIGHTS_ADMIN" not in approval.rights_of(c.conn, user, None, c.today):
        return f"{user}에게 모든 계좌의 권한 관리 권한이 없어요 (지침은 매핑된 모든 계좌에 걸려요)"
    return ""


def _assign_lock(c: TxContext) -> str:
    """계좌 매핑 버튼: 그 계좌의 권한 관리 권한 (계좌마다 다시 확인해요)."""
    from .. import approval
    if not approval.has_users(c.conn):
        return ""
    user = approval.actor()
    if "RIGHTS_ADMIN" not in approval.rights_of(c.conn, user, c.account_id, c.today):
        return f"{user}에게 이 계좌의 권한 관리 권한이 없어요"
    return ""


def _measures(c: TxContext) -> dict[str, tuple[str, str]]:
    """계산 방식 코드 → (이름, 계산 설명): 공통코드 LIMIT_MEASURE (STP-4600에서 이름·설명을 고칠 수 있어요)."""
    from .. import codes
    return {k: (n, d or "") for k, n, d, _ in codes.list_codes(c.conn, "LIMIT_MEASURE")}


def _guide_summary(rows, scope: str) -> str:
    from .. import limits
    parts = [f"{r.name} {limits.fmt(r.measure, r.value)}" for r in rows
             if r.value is not None and limits.scope(r.measure) == scope]
    return ", ".join(parts) or "없음"


def _guides(c: TxContext, p) -> TxResult:
    """STP-5300 왼쪽: 지침 목록. 한도는 오늘 적용되는 값, 계좌 수는 오늘 매핑된 계좌."""
    from .. import limits
    rows = []
    for gid, name, desc, by, at in limits.guides(c.conn):
        today = limits.rows_on(c.conn, gid, c.today) if gid != limits.NONE_GUIDE else []
        rows.append((gid, name, desc or "", len(limits.accounts_of(c.conn, gid, c.today)),
                     _guide_summary(today, "내부"), _guide_summary(today, "외부"), by, at))
    return TxResult({"main": Dataset(("guide_id", "name", "description", "accounts", "internal", "external",
                                      "created_by", "created_at"), tuple(rows))},
                    {"guide_lock": _guide_lock(c), "day": str(c.today)})


def _applied(r, binding) -> str:
    """같은 계산 방식의 종류가 여럿이면 가장 엄한 값만 걸어요."""
    if r.value is None:
        return ""
    top = binding.get(r.measure)
    return "걸림" if top is None or top.kind == r.kind else f"더 엄한 {top.name}"


def _guide_limits(c: TxContext, p) -> TxResult:
    """STP-5300 오른쪽: 고른 지침의 사용 중인 한도 종류마다 오늘 적용되는 한도와 위반 기준, 그 차이(GAP). 계산 방식의
    이름과 설명은 공통코드(LIMIT_MEASURE)에서 읽고, 계산 자체는 프로그램(묶음 검증)이 해요."""
    from .. import limits
    gid = p.get("guide_id") or ""
    measure = _measures(c)
    rows = limits.rows_on(c.conn, gid, c.today) if gid and gid != limits.NONE_GUIDE else []
    binding = limits.strictest(rows)
    out = tuple((r.kind, r.name, measure.get(r.measure, (r.measure,))[0], limits.scope(r.measure),
                 limits.fmt(r.measure, r.value), "" if r.value is None else ("on" if r.value is True else str(r.value)),
                 "" if r.breach is None else limits.fmt(r.measure, r.breach), limits.fmt_gap(r.measure, r.gap),
                 _applied(r, binding), r.effective_from, r.reason or "정하지 않음 (한도 없음)", r.set_by or "",
                 measure.get(r.measure, ("", ""))[1])
                for r in rows)
    return TxResult({"main": Dataset(("kind", "kind_name", "measure_name", "scope", "limit_text", "limit_value",
                                      "breach_text", "gap_text", "applied", "effective_from", "reason", "set_by",
                                      "basis"), out)},
                    {"guide_lock": _guide_lock(c)})


def _guide_history(c: TxContext, p) -> TxResult:
    """STP-5300 오른쪽: 고른 지침의 한도 변경 이력 (고치지 않고 쌓인 행). 적용 중·지난 행·예정을 표시해요."""
    from .. import limits
    gid = p.get("guide_id") or ""
    rows, seen = [], set()
    for k, name, m, v, since, reason, by, at in (limits.history(c.conn, gid) if gid else ()):   # 시작일이 늦은 행부터
        if since > c.today:
            state = "예정"
        elif k not in seen:
            state = "적용 중"
            seen.add(k)
        else:
            state = "지난 행"
        rows.append((k, name, limits.fmt(m, v), since, state, reason, by, at))
    return TxResult({"main": Dataset(("kind", "kind_name", "limit_text", "effective_from", "state", "reason",
                                      "set_by", "created_at"), tuple(rows))}, {})


def _limit_kinds(c: TxContext, p) -> TxResult:
    """STP-5300 아래: 한도 종류. 사용자가 만들고 이름·위반 기준·근거·사용·순서·설명을 고쳐요. 종류마다 계산 방식은
    하나이고 바꾸지 않아요. '쓰는 지침'은 오늘 이 종류에 값을 넣어 둔 지침이에요."""
    from .. import limits
    measure = _measures(c)
    rows = tuple((k.code, k.name, k.measure, measure.get(k.measure, (k.measure,))[0], k.scope,
                  "" if k.breach is None else limits.fmt(k.measure, k.breach),
                  "" if k.breach is None else str(k.breach), k.breach_basis or "",
                  "사용" if k.in_use else "사용 안 함", k.sort_order, ", ".join(limits.guides_using(c.conn, k.code, c.today)),
                  k.description, measure.get(k.measure, ("", ""))[1])
                 for k in limits.kinds(c.conn))
    return TxResult({"main": Dataset(("kind_code", "name", "measure", "measure_name", "scope", "breach_text",
                                      "breach_value", "breach_basis", "in_use", "sort_order", "guides",
                                      "description", "basis"), rows)},
                    {"guide_lock": _guide_lock(c)})


def _guide_accounts(c: TxContext, p) -> TxResult:
    """STP-5300 오른쪽: 오늘 이 지침이 매핑된 계좌."""
    from .. import limits
    gid = p.get("guide_id") or ""
    rows = tuple(limits.accounts_of(c.conn, gid, c.today)) if gid else ()
    return TxResult({"main": Dataset(("account_id", "alias", "effective_from", "reason", "set_by"), rows)}, {})


def _account_guides(c: TxContext, p) -> TxResult:
    """STP-5300 아래: 모든 계좌와 오늘 매핑된 지침 (지침 없음 포함)."""
    from .. import limits
    names = {g[0]: g[1] for g in limits.guides(c.conn)}
    rows = []
    for acct, alias, company in c.conn.execute(
            "select account_id, alias, company_id from trading_accounts order by account_id"):
        gid, since = limits.assigned_on(c.conn, acct, c.today)
        rows.append((acct, alias, company, gid, names.get(gid, ""), since,
                     "개설 전" if since is None else ("지침 없음" if gid == limits.NONE_GUIDE else "적용 중")))
    return TxResult({"main": Dataset(("account_id", "alias", "company_id", "guide_id", "guide_name",
                                      "effective_from", "state"), tuple(rows))},
                    {"assign_lock": _assign_lock(c)})


def _limit_usage(state) -> dict:
    """한도 종류마다 지금 쓰고 있는 양: (값, 설명). 주문 전 검증과 같은 계산이에요(주문 한 줄을 더하기 전)."""
    from decimal import Decimal

    from ..instruments import AssetType

    def name(s):
        return state.instruments[s].name if s in state.instruments else s

    total = state.total_assets
    top, top_sym = None, None
    for s in set(state.held_qty) | set(state.open_buy_value):
        if total > 0:
            w = (Decimal(state.held_value(s) + state.open_buy_value.get(s, 0)) * 100 / total).quantize(Decimal("0.01"))
            if top is None or w > top:
                top, top_sym = w, s
    own, own_sym = None, None
    for s in set(state.held_qty) | set(state.open_buy_qty) | set(state.company_held):
        facts = state.market.get(s)
        inst = state.instruments.get(s)
        if facts is None or facts.listed_shares <= 0 or inst is None or inst.asset_type is not AssetType.STOCK:
            continue
        qty = state.company_held.get(s, 0) + state.held_qty.get(s, 0) + state.open_buy_qty.get(s, 0)
        w = (Decimal(qty) * 100 / facts.listed_shares).quantize(Decimal("0.0001"))
        if own is None or w > own:
            own, own_sym = w, s
    vol, vol_sym = None, None
    for s, facts in state.market.items():
        if not facts.prev_volume:
            continue
        for qty in (state.bought_qty_today.get(s, 0) + state.open_buy_qty.get(s, 0),
                    state.sold_qty_today.get(s, 0) + state.open_sell_qty.get(s, 0)):
            w = (Decimal(qty) * 100 / facts.prev_volume).quantize(Decimal("0.0001"))
            if qty and (vol is None or w > vol):
                vol, vol_sym = w, s
    day = next((f.volume_of for f in state.market.values() if f.volume_of), None)
    flagged = [f"{name(s)} {'·'.join(state.market[s].flags)}" for s in sorted(state.held_qty)
               if s in state.market and state.market[s].flags]
    return {"SYMBOL_WEIGHT": (top, f"가장 큰 종목 {name(top_sym)}" if top_sym else "보유 없음"),
            "TOTAL_STOCK": (state.market_value + state.reserved_buy, "보유 평가 + 미체결 매수"),
            "DAILY_BUY": (state.bought_today + state.reserved_buy, "오늘 체결 매수 + 미체결 매수"),
            "ORDER_VALUE": (None, "주문 한 줄마다 봐요"),
            "OWNERSHIP": (own, f"가장 큰 종목 {name(own_sym)} (법인 전체)" if own_sym else "보유 주식 없음"),
            "PRICE_DEVIATION": (None, "주문 한 줄마다 봐요"),
            "FLAGGED_BUY": (None, ("보유 중 " + ", ".join(flagged)) if flagged else "보유 중 주의 종목 없음"),
            "VOLUME_SHARE": (vol, (f"가장 큰 종목 {name(vol_sym)}, 오늘 체결 + 미체결" if vol_sym else "오늘 체결·미체결 없음")
                             + (f" (마스터 {day} 전일 거래량)" if day else " (전일 거래량 없음)"))}


USAGE_COLUMNS = ("kind", "kind_name", "scope", "limit_text", "used_text", "room_text", "usage", "state", "applied",
                 "breach_text", "breach_room", "basis")


def _limit_status(c: TxContext, p) -> TxResult:
    """STP-5300 계좌별 지침 탭: 고른 계좌(없으면 보고 있는 계좌)에 오늘 걸리는 지침의 한도 종류마다 한도와 지금
    사용, 위반 기준."""
    from decimal import Decimal

    from .. import approval, limits
    acct = p.get("account_id")
    if acct and acct != c.account_id:
        if c.conn.execute("select 1 from trading_accounts where account_id = %s", (acct,)).fetchone() is None:
            return TxResult({"main": Dataset(USAGE_COLUMNS, ())}, {"account": acct, "guide": "등록되지 않은 계좌"})
        c = TxContext(c.conn, c.calendar, c.fees, c.today, acct, c.master_dir, books_cache=c.books_cache, now=c.now)
    state = approval.account_state(c.books, c.today)
    g = state.guide
    usage = _limit_usage(state)
    if g.active:
        kinds = limits.rows_on(c.conn, g.guide_id, c.today)
    else:
        kinds = [limits.LimitRow(k.code, k.name, k.measure, None, None, None, None, k.breach)
                 for k in limits.kinds(c.conn, in_use_only=True)]
    binding = limits.strictest(kinds)
    rows = []
    for r in kinds:
        value = r.value if g.active else None
        used, basis = usage[r.measure]
        unit = limits.UNIT[r.measure]
        fmt_v = (lambda v: f"{v}%") if unit == "%" else (lambda v: f"{int(v):,}원")
        numeric = value is not None and used is not None and r.measure != "FLAGGED_BUY"
        rate = (Decimal(used) * 100 / Decimal(value)).quantize(Decimal("0.01")) if numeric else None
        if not g.active:
            state_text = "지침 없음"
        elif value is None:
            state_text = "한도 없음"
        elif rate is None:
            state_text = "주문마다"
        else:
            state_text = "여유" if rate < NEAR_LIMIT else "한도 근접" if rate <= 100 else "초과"
        room = value - used if numeric else None
        breach_room = r.breach - used if r.breach is not None and used is not None and unit else None
        rows.append((r.kind, r.name, limits.scope(r.measure), limits.fmt(r.measure, value),
                     "" if used is None or unit == "" else fmt_v(used),
                     "" if room is None else (fmt_v(room) if room >= 0 else f"−{fmt_v(-room)} 넘음"),
                     rate, state_text, _applied(r, binding) if g.active else "",
                     "" if r.breach is None else limits.fmt(r.measure, r.breach),
                     "" if breach_room is None else (fmt_v(breach_room) if breach_room >= 0
                                                     else f"−{fmt_v(-breach_room)} 넘음"),
                     basis))
    since = limits.assigned_on(c.conn, c.account_id, c.today)[1]
    head = f"{g.guide_id} {g.name}" + ("" if g.active else " (한도를 걸지 않아요)")
    return TxResult({"main": Dataset(USAGE_COLUMNS, tuple(rows))},
                    {"account": c.account_id, "guide": head + (f", {since}부터" if since else ""),
                     "day": str(c.today)})


# ---------- 배분 장부 (R-120): 체결 배분, 장부별 보유·대사, 장부별 분개 ----------

def _book_ledger(c: TxContext):
    from ..allocation import book_ledger
    return book_ledger(c.conn, c.books.ledger, c.account_id)


def _inst(c: TxContext, sym: str) -> tuple[str, str]:
    inst = c.books.ledger.instruments.get(sym)
    return (inst.name, inst.asset_type.value) if inst else ("", "")


LINE_BOOK_COLUMNS = ("book_id", "book_name", "purpose", "fund_source", "qty", "ratio", "note")


def _line_books(c: TxContext, p) -> TxResult:
    """STP-1210 장부 배분: 고른 주문 줄이 어느 장부에 몇 주씩 들어가는지. 비워 둔 줄은 매수면 기본 장부,
    매도면 기본 매도 규칙(FVOCI 아닌 장부의 팔 수 있는 수량 비율, 12/2 '9번')이에요 (R-120)."""
    from ..allocation import (FVOCI_ASSET_TYPES, AllocationError, book_ledger, books as list_books, parse_allocation,
                              pending_sells, sell_rule)
    qty = p.get("qty") or 0
    bks = {b.book_id: b for b in list_books(c.conn, account_id=c.account_id)}
    try:
        alloc = parse_allocation(p.get("alloc") or "")
    except AllocationError as e:
        raise TxError(str(e)) from None
    note = p.get("basis") or "장부 배분"
    if not alloc:
        if (p.get("side") or "").upper() == "SELL":
            sym = p.get("symbol")
            bl = book_ledger(c.conn, c.books.ledger, c.account_id)
            pending = pending_sells(c.conn, c.account_id, c.today)
            free = {b: x.qty - pending.get((b, sym), 0) for b in bks
                    if (x := bl.positions.get(b, {}).get(sym)) and x.qty > 0}
            try:
                alloc, note = sell_rule(bks, free, sym, qty)
            except AllocationError as e:
                return TxResult({"main": Dataset(LINE_BOOK_COLUMNS, tuple(
                    (b, bks[b].name, bks[b].purpose, bks[b].fund_source, q, None, str(e)) for b, q in free.items()))},
                    {"total": "장부를 직접 적어 주세요"})
        else:
            d = next((b for b in bks.values() if b.is_default), None)
            alloc, note = ({d.book_id: qty}, "비워 둠: 계좌 기본 장부") if d else ({}, "")
    total = sum(alloc.values())
    # FVOCI 장부에는 주식만 살 수 있어요(R-120). 요청 전에 이 표에서 먼저 보이게 해요(막는 건 결재 요청).
    kind = None                # 원장에 등록된 종목만 알아요(원장을 다 읽지 않게 종목 표에서). 새 종목은 요청 때 걸러요
    if (p.get("side") or "").upper() != "SELL" and any(b in bks and bks[b].purpose == "FVOCI" for b in alloc):
        found = c.conn.execute("select asset_type from instruments where symbol = %s", (p.get("symbol") or "",)).fetchone()
        kind = found[0] if found else None
    bad = [b for b in alloc if kind and kind not in FVOCI_ASSET_TYPES and b in bks and bks[b].purpose == "FVOCI"]
    rows = tuple((b, bks[b].name if b in bks else "", bks[b].purpose if b in bks else None,
                  bks[b].fund_source if b in bks else None, q, Decimal(q) * 100 / total if total else None,
                  "이 계좌의 장부가 아니에요" if b not in bks
                  else f"{kind}는 FVOCI 장부에 살 수 없어요 (주식만)" if b in bad else note)
                 for b, q in alloc.items())
    return TxResult({"main": Dataset(LINE_BOOK_COLUMNS, rows)},
                    {"total": f"{total:,}주 / 주문 {qty:,}주" + ("" if total == qty else " (합계가 달라요)")
                     + (" · FVOCI 장부에 살 수 없는 종목" if bad else "")})


PICK_BOOK_COLUMNS = ("book_id", "name", "purpose", "fund_source", "held", "is_default")


def _pick_books(c: TxContext, p) -> TxResult:
    """장부 고르기 팝업: 이 계좌의 장부와 그 장부가 가진 이 종목 수량 (기본 장부 먼저)."""
    from ..allocation import book_ledger, books as list_books
    bl = book_ledger(c.conn, c.books.ledger, c.account_id)
    sym = p.get("symbol")
    rows = []
    for b in sorted(list_books(c.conn, account_id=c.account_id), key=lambda b: (not b.is_default, b.book_id)):
        x = bl.positions.get(b.book_id, {}).get(sym) if sym else None
        rows.append((b.book_id, b.name, b.purpose, b.fund_source, x.qty if x else 0, b.is_default))
    return TxResult({"main": Dataset(PICK_BOOK_COLUMNS, tuple(rows))})


PICK_RATIO_COLUMNS = ("ratio_id", "name", "books", "is_default")


def _pick_ratios(c: TxContext, p) -> TxResult:
    """비율표 고르기 팝업: 이 계좌의 사용 중인 비율표 (기본 먼저)와 '안 씀'."""
    from ..allocation import NO_RATIO, books as list_books, ratios as list_ratios
    names = {b.book_id: b.name for b in list_books(c.conn, account_id=c.account_id)}
    rows = [(r.ratio_id, r.name, r.text(names), r.is_default) for r in
            sorted(list_ratios(c.conn, c.account_id, in_use_only=True), key=lambda r: (not r.is_default, r.ratio_id))]
    rows.append((NO_RATIO, "비율표 안 씀", "장부를 정하지 않은 매수 줄은 계좌 기본 장부", False))
    return TxResult({"main": Dataset(PICK_RATIO_COLUMNS, tuple(rows))})


RATIO_COLUMNS = ("ratio_id", "name", "books", "is_default", "in_use", "used_lines", "created_by", "created_at")


def _ratio_list(c: TxContext, p) -> TxResult:
    """STP-4410 배분 비율표: 계좌의 비율표, 계좌 기본 여부, 사용 여부, 이 비율표로 나눈 요청 줄 수."""
    from ..allocation import books as list_books, ratios as list_ratios
    names = {b.book_id: b.name for b in list_books(c.conn, account_id=c.account_id)}
    used = dict(c.conn.execute(
        "select ratio_id, count(distinct (trade_date, request_no, line_no)) from order_request_allocations"
        " where ratio_id is not null group by ratio_id").fetchall())
    made = {rid: (by, at) for rid, by, at in c.conn.execute(
        "select ratio_id, created_by, created_at from allocation_ratios where account_id = %s", (c.account_id,))}
    rows = tuple((r.ratio_id, r.name, r.text(names), r.is_default, r.in_use, used.get(r.ratio_id, 0), *made[r.ratio_id])
                 for r in sorted(list_ratios(c.conn, c.account_id), key=lambda r: (not r.in_use, not r.is_default, r.ratio_id)))
    d = next((r for r in rows if r[3]), None)
    return TxResult({"main": Dataset(RATIO_COLUMNS, rows)},
                    {"default": f"{d[0]} {d[1]}" if d else "없음 (장부를 정하지 않은 매수 줄은 기본 장부)"})


FILL_ALLOC_COLUMNS = ("trade_date", "exec_no", "exec_id", "symbol", "instrument_name", "asset_type", "side", "book_id",
                      "book_name", "purpose", "fund_source", "qty", "price", "gross", "commission", "taxes", "cost_of_sale",
                      "realized", "request", "basis", "client_id", "order_no")


def _order_ids(c: TxContext) -> dict[tuple[dt.date, str], str]:
    """(주문일, 증권사 주문번호) → 이 시스템의 주문 ID. 체결에서 주문지 → 주문 → 증권사 주문번호로 거슬러 가요."""
    return {(d, no): cid for d, no, cid in c.conn.execute(
        "select o.trade_date, a.order_no, o.client_id from oms_orders o join oms_order_acks a using (client_id)"
        " where o.account_id = %s and a.order_no is not null", (c.account_id,))}


def _order_seqs(ids: dict[tuple[dt.date, str], str]) -> dict[tuple[dt.date, str], int]:
    """체결번호가 따라갈 주문 순번 (E0003-02 = S0003의 두 번째 체결, 12/2 채번 규칙)."""
    from ..numbering import order_seq
    return {k: n for k, cid in ids.items() if (n := order_seq(cid)) is not None}


def _order_id_of(ids: dict, exec_id: str) -> str | None:
    from ..numbering import exec_parts
    try:
        day = dt.datetime.strptime(exec_id[:8], "%Y%m%d").date()  # noqa: DTZ007
    except ValueError:
        return None
    return ids.get((day, exec_parts(exec_id)[0]))


def _fill_allocations(c: TxContext, p) -> TxResult:
    """STP-1220 체결의 장부별 몫 탭: 체결 기간(비우면 오늘)·종목·장부로 고른 체결마다 장부별 몫
    (수량·체결가·수수료·세금, 매도면 장부 원가와 실현손익). 12/3 사용자: 그날 전체만이 아니라 조회조건으로."""
    from ..numbering import exec_numbers, exec_parts, request_line_label
    bl = _book_ledger(c)
    start, end = p.get("date_from") or c.today, p.get("date_to") or c.today
    if start > end:
        raise TxError("체결 기간의 시작일이 끝일보다 늦어요")
    sym, book = (p.get("symbol") or "").strip().upper(), (p.get("book") or "").strip().upper()
    from ..allocation import UNALLOCATED
    ids = _order_ids(c)
    numbers = exec_numbers(((f.trade_date, f.exec_id) for f in bl.fills), _order_seqs(ids))
    assigned = {x: (by, why) for x, by, why in c.conn.execute(
        "select distinct exec_id, assigned_by, assign_reason from execution_allocations"
        " where account_id = %s and assigned_by is not null", (c.account_id,))}
    rows = []
    for f in bl.fills:
        if not start <= f.trade_date <= end or (sym and f.symbol != sym) or (book and f.book_id != book):
            continue
        b = bl.books[f.book_id]
        basis = ("미배분 · 확정 전" if f.book_id == UNALLOCATED else
                 f"확정 {assigned[f.exec_id][0]} · {assigned[f.exec_id][1]}" if f.exec_id in assigned else
                 "장부 배분" if f.specified else ("요청 없음" if not f.request else "기본 장부"))
        if f.fixed:
            basis += f" · 정정 {f.fixed}"
        rows.append((f.trade_date, numbers[f.exec_id], f.exec_id, f.symbol, *_inst(c, f.symbol), f.side,
                     "" if f.book_id == UNALLOCATED else f.book_id, b.name, b.purpose, b.fund_source, f.qty, f.price,
                     f.qty * f.price, f.commission, f.taxes, f.cost_of_sale, f.realized,
                     request_line_label(f.request)[1], basis, _order_id_of(ids, f.exec_id), exec_parts(f.exec_id)[0]))
    return TxResult({"main": Dataset(FILL_ALLOC_COLUMNS, tuple(rows))},
                    {"fills": f"체결 {len({r[1] for r in rows})}건", "books": f"장부 몫 {len(rows)}줄"})


FIX_COLUMNS = ("fix_date", "fix_label", "fix_no", "status", "trade_date", "exec_no", "exec_id", "symbol", "instrument_name",
               "asset_type", "side", "from_book", "from_name", "to_book", "to_name", "qty", "reason", "requested_by",
               "decided_by", "decision_reason")


def _fixes(c: TxContext, p) -> TxResult:
    """STP-1220 배분 정정: 체결의 장부 몫을 다른 장부로 옮기는 요청과 결정. 요청 중인 것이 먼저, 그다음 최근 것부터."""
    from ..allocation import books as list_books, fixes
    from ..ledger import ExecutionEvent
    from ..numbering import exec_numbers
    mine = fixes(c.conn, c.account_id)
    if not mine:
        return TxResult({"main": Dataset(FIX_COLUMNS, ())}, {"waiting": "0건"})
    evs = {e.exec_id: e for e in c.books.ledger.events if isinstance(e, ExecutionEvent)}
    numbers = exec_numbers(((e.trade_date, x) for x, e in evs.items()), _order_seqs(_order_ids(c)))
    names = {b.book_id: b.name for b in list_books(c.conn, account_id=c.account_id)}
    order = sorted(mine, key=lambda f: (f.status != "PENDING", -f.fix_date.toordinal(), -f.fix_no))
    rows = []
    for f in order:
        e = evs.get(f.exec_id)
        sym = e.symbol if e else ""
        rows.append((f.fix_date, f.label, f.fix_no, f.status, f.trade_date, numbers.get(f.exec_id, f.exec_id), f.exec_id,
                     sym, *_inst(c, sym), e.side.value if e else "", f.from_book, names.get(f.from_book, ""), f.to_book,
                     names.get(f.to_book, ""), f.qty, f.reason, f.requested_by, f.decided_by, f.decision_reason))
    waiting = sum(f.status == "PENDING" for f in mine)
    return TxResult({"main": Dataset(FIX_COLUMNS, tuple(rows))}, {"waiting": f"{waiting}건 · 마감 전에 결정"})


FIX_BOOK_COLUMNS = ("book_id", "name", "purpose", "fund_source")


def _fix_books(c: TxContext, p) -> TxResult:
    """배분 정정의 받는 장부 고르기: 계좌의 장부 가운데 FVOCI가 아닌 것 (FVOCI로는 정정으로 옮기지 못해요)."""
    from ..allocation import books as list_books
    rows = tuple((b.book_id, b.name, b.purpose, b.fund_source)
                 for b in list_books(c.conn, account_id=c.account_id) if b.purpose != "FVOCI")
    return TxResult({"main": Dataset(FIX_BOOK_COLUMNS, rows)}, {})


UNALLOCATED_COLUMNS = ("trade_date", "exec_no", "exec_id", "symbol", "instrument_name", "asset_type", "side", "qty",
                       "price", "suggest", "suggest_parts", "suggest_spec", "suggest_basis", "client_id", "order_no")


def _unallocated_fills(c: TxContext, p) -> TxResult:
    """STP-1220 미배분 체결: 결재 요청 없이 나간 주문의 체결 가운데 아직 장부를 확정하지 않은 것 (날짜와 상관없이 모두).
    규칙 배분은 `allocation.rule_split`이고, 확정은 그 규칙대로만 해요(장부를 고르는 재량 없음)."""
    from ..allocation import AllocationError, UNALLOCATED, books as list_books, rule_split, unallocated
    from ..numbering import exec_numbers, exec_parts
    waiting = unallocated(c.conn, c.account_id)
    names = {b.book_id: b.name for b in list_books(c.conn, account_id=c.account_id)}
    if not waiting:
        return TxResult({"main": Dataset(UNALLOCATED_COLUMNS, ())}, {"count": "0건"})
    bl = _book_ledger(c)
    ids = _order_ids(c)
    numbers = exec_numbers(((f.trade_date, f.exec_id) for f in bl.fills), _order_seqs(ids))
    price = {f.exec_id: f.price for f in bl.fills if f.book_id == UNALLOCATED}
    rows = []
    for u in waiting:
        try:
            split, why = rule_split(c.conn, c.books.ledger, c.account_id, u, bl, day=c.today)
        except AllocationError as e:
            split, why = {}, str(e)
        got = {b: q for b, q in split.items() if q}   # 칸에는 요약만, 장부별 수량은 작은 창 (여러 값을 한 칸에 늘어놓지 않기)
        summary = names.get(next(iter(got)), next(iter(got))) if len(got) == 1 else (f"장부 {len(got)}개" if got else "")
        parts = {"title": f"규칙 배분 · {'매수' if u.side == 'BUY' else '매도'} {u.qty:,}주", "head": ["장부명", "수량"],
                 "num": [False, True], "rows": [[[names.get(b, b), b], f"{q:,}"] for b, q in got.items()],
                 "foot": ["합계", f"{sum(got.values()):,}"]} if len(got) > 1 else None
        rows.append((u.trade_date, numbers.get(u.exec_id, ""), u.exec_id, u.symbol, *_inst(c, u.symbol), u.side,
                     u.qty, price.get(u.exec_id), summary, parts, "/".join(f"{b}={q}" for b, q in got.items()), why,
                     _order_id_of(ids, u.exec_id), exec_parts(u.exec_id)[0]))
    return TxResult({"main": Dataset(UNALLOCATED_COLUMNS, tuple(rows))}, {"count": f"{len(rows)}건 · 마감 전에 확정"})


LINE_PROGRESS_COLUMNS = ("order_date", "request", "symbol", "instrument_name", "asset_type", "side", "book_id",
                         "book_name", "fund_source", "spec_qty", "filled_qty", "progress", "short_qty", "state", "basis",
                         "client_id", "request_key")

LINE_STATES = {"DONE": "완료", "WORKING": "체결 중", "SHORT": "부족 확정", "WAITING": "전송 전", "NOT_SENT": "나가지 않음"}


def _line_state(spec: int, got: int, status: str | None, send: tuple | None, day: dt.date, today: dt.date) -> tuple:
    """요청 줄의 장부 몫 하나가 어디까지 왔는지 (12/2 '10번' 부분 체결 부족 보고). 국내 주식 주문은 그날 장이 끝나면
    없어지니 지난 날의 덜 찬 몫은 부족 확정이에요. 취소를 요청했거나 증권사가 거부한 주문도 더 채워지지 않아요.
    (부족 수량, 상태, 까닭). 부족은 누적 목표 방식으로 나눴으니 장부마다 배분 비율대로 생겨요."""
    if got >= spec:
        return None, LINE_STATES["DONE"], ""
    short = spec - got
    if send is None:
        if status in ("PENDING", "APPROVED") and day >= today:
            return short, LINE_STATES["WAITING"], ""
        return short, LINE_STATES["NOT_SENT"], {"REJECTED": "반려", "CANCELED": "요청 취소", "EXPIRED": "만료",
                                                "SEND_FAILED": "전송 실패"}.get(status or "", "장 종료")
    outcome, cancel = send
    if outcome == "REJECTED":
        return short, LINE_STATES["SHORT"], "증권사 거부"
    if cancel:
        return short, LINE_STATES["SHORT"], "주문 취소"
    if day < today:
        return short, LINE_STATES["SHORT"], "장 종료"
    return short, LINE_STATES["WORKING"], ""


def _line_progress(c: TxContext, p) -> TxResult:
    """STP-1220 주문지 줄의 배분 진행: 배분 수량 대비 지금까지 그 장부에 나뉜 체결 수량, 덜 찼으면 장부별 부족 수량과
    그 까닭(체결 중, 장 종료·주문 취소·증권사 거부로 부족 확정, 나가지 않음). 12/2 '10번'."""
    from ..allocation import books as list_books
    day = p.get("date") or c.today
    if p.get("request_key"):   # 주문지별 배분 탭 오른쪽: 고른 주문지의 줄만
        from .. import approval
        day = approval.parse_key(p["request_key"], c.today).trade_date
    from ..numbering import request_number
    names = {b.book_id: b for b in list_books(c.conn, account_id=c.account_id)}
    filled = {(td, rno, lno, b): int(q) for td, rno, lno, b, q in c.conn.execute(
        "select trade_date, request_no, line_no, book_id, sum(qty) from execution_allocations where account_id = %s"
        " and trade_date = %s group by 1, 2, 3, 4", (c.account_id, day))}
    sent = {(td, rno, lno): (cid, outcome, cancel) for td, rno, lno, cid, outcome, cancel in c.conn.execute(
        "select s.trade_date, s.request_no, s.line_no, s.client_id, k.outcome,"
        " exists (select 1 from broker_snapshots b where b.kind = 'CANCEL_REQUEST' and b.date = s.trade_date"
        "         and b.account_id = q.account_id and b.payload->>'client_id' = s.client_id)"
        " from order_sends s join order_requests q using (trade_date, request_no)"
        " left join oms_order_acks k on k.client_id = s.client_id"
        " where q.account_id = %s and s.trade_date = %s and s.outcome = 'SENT'", (c.account_id, day))}
    status = dict(((td, rno), st) for td, rno, st in c.conn.execute(
        "select trade_date, request_no, status from order_requests_v where account_id = %s and trade_date = %s",
        (c.account_id, day)))
    rows, short_lines, short_qty = [], 0, 0
    for td, rno, lno, book, qty, spec, sym, side in c.conn.execute(
            "select v.trade_date, v.request_no, v.line_no, v.book_id, v.qty, v.specified, l.symbol, l.side"
            " from order_line_books_v v join order_request_lines l using (trade_date, request_no, line_no)"
            " join order_requests q using (trade_date, request_no) where q.account_id = %s and v.trade_date = %s"
            " order by v.request_no, v.line_no, v.book_id", (c.account_id, day)):
        got = filled.get((td, rno, lno, book), 0)
        bk = names.get(book)
        snd = sent.get((td, rno, lno))
        short, state, why = _line_state(qty, got, status.get((td, rno)), snd[1:] if snd else None, td, c.today)
        if state == LINE_STATES["SHORT"]:
            short_lines += 1
            short_qty += short
        rows.append((td, request_number(rno, lno), sym, *_inst(c, sym), side, book, bk.name if bk else "",
                     bk.fund_source if bk else None, qty, got,
                     Decimal(got) / qty if qty else None, short, f"{state} ({why})" if why else state,
                     "장부 배분" if spec else "기본 장부", snd[0] if snd else None, f"{td:%Y%m%d}-{rno}"))
    if p.get("request_key"):
        rows = [r for r in rows if r[-1] == p["request_key"]]
        short_lines = sum(1 for r in rows if r[13].startswith(LINE_STATES["SHORT"]))
        short_qty = sum(r[12] for r in rows if r[13].startswith(LINE_STATES["SHORT"]))
    return TxResult({"main": Dataset(LINE_PROGRESS_COLUMNS, tuple(rows))},
                    {"short": f"장부 몫 {short_lines}줄 · {short_qty:,}주" if short_lines else "없음"})


EVIDENCE_HEAD_COLUMNS = ("request_key", "account", "company", "order_type", "created_by", "fixed_at", "approved_by",
                         "approved_at", "self_approved", "first_fill_at", "verdict", "has_fvoci", "fixes")
EVIDENCE_LINE_COLUMNS = ("line_no", "symbol", "instrument_name", "asset_type", "side", "line_qty", "book_id", "book_name",
                         "purpose", "fund_source", "spec_qty", "basis", "ratio_text", "filled_qty")
EVIDENCE_FILL_COLUMNS = ("exec_id", "recorded_at", "line_no", "symbol", "instrument_name", "asset_type", "side",
                         "book_id", "book_name", "purpose", "qty", "price", "after_fix", "fixed", "assigned_by")


REQUEST_SPLIT_COLUMNS = ("request_key", "order_type", "status", "lines", "basis", "created_by",
                         "approved_by", "spec_qty", "filled_qty", "progress", "verdict", "has_fvoci")


def _request_splits(c: TxContext, p) -> TxResult:
    """STP-1220 주문지별 배분 탭 왼쪽 (12/3, 옛 STP-1221 대신): 고른 날 이 계좌의 주문지마다 배분 근거, 배분·체결 수량,
    그리고 '체결 전 고정' 판정. 주문지를 고르면 오른쪽에 증빙 요약, 줄별 장부 몫 진행, 체결의 장부별 몫이 나와요."""
    from .. import approval
    day = p.get("date") or c.today
    rows = []
    for r in sorted(approval.requests(c.conn, account_id=c.account_id, trade_date=day), key=lambda r: r.request_no):
        key = f"{r.trade_date:%Y%m%d}-{r.request_no}"
        ev = _evidence(c, {"request_key": key})
        head = ev.datasets["head"].records()[0]
        lines = ev.datasets["lines"].records()
        bases = sorted({x["basis"] for x in lines if x["basis"]})
        spec = sum(x["spec_qty"] or 0 for x in lines)
        got = sum(x["filled_qty"] or 0 for x in lines)
        rows.append((key, approval.ORDER_TYPES.get(r.order_type, r.order_type), r.status,
                     len(r.lines), bases[0] if len(bases) == 1 else (f"{bases[0]} 외 {len(bases) - 1}" if bases else ""),
                     r.created_by, r.approved_by, spec, got, Decimal(got) / spec if spec else None, head["verdict"],
                     head["has_fvoci"]))
    late = sum(1 for x in rows if x[10].startswith("확인 필요"))
    return TxResult({"main": Dataset(REQUEST_SPLIT_COLUMNS, tuple(rows))},
                    {"late": f"{late}건" if late else "없음"})


def _evidence(c: TxContext, p) -> TxResult:
    """STP-1220 주문지별 배분 탭 오른쪽 배분 증빙 (12/2 '13번', 12/3 STP-1221에서 옮김): 주문지 하나의 사전배분 증빙. 장부 배분은 결재 요청과 같은 트랜잭션에서
    고정되고(요청 뒤 추가·변경은 DB 트리거가 막음) 그 시각이 요청 시각이에요. 그래서 '고정 시각 ≤ 첫 체결 기록 시각'이면
    체결을 보기 전에 장부(특히 FVOCI 최초 지정)를 정했다는 증빙이 돼요. 줄별 장부·근거 비율표(그때 구성),
    승인자·승인 시각, 체결의 장부별 몫과 기록 시각, 승인된 배분 정정까지."""
    from .. import approval
    from ..allocation import books as list_books, fixes, ratios
    empty = {"head": Dataset(EVIDENCE_HEAD_COLUMNS, ()), "lines": Dataset(EVIDENCE_LINE_COLUMNS, ()),
             "fills": Dataset(EVIDENCE_FILL_COLUMNS, ())}
    if not p.get("request_key"):
        return TxResult(empty)
    k = approval.parse_key(p["request_key"], c.today)
    reqs = approval.requests(c.conn, account_id=c.account_id, keys=[k])
    if not reqs:
        raise TxError(f"이 계좌의 주문지가 아니에요: {p['request_key']}")
    r = reqs[0]
    bks = {b.book_id: b for b in list_books(c.conn, account_id=c.account_id)}
    names = {b: x.name for b, x in bks.items()}
    every = {x.ratio_id: x for x in ratios(c.conn, c.account_id)}
    fixed_at = c.conn.execute("select created_at from order_requests where trade_date = %s and request_no = %s",
                              (k.trade_date, k.request_no)).fetchone()[0]
    appr = c.conn.execute("select actor, at, self_approved from order_approvals where trade_date = %s and request_no = %s"
                          " and action = 'APPROVE' order by id desc limit 1", (k.trade_date, k.request_no)).fetchone()
    lines = {ln.line_no: ln for ln in r.lines}
    filled: dict[tuple[int, str], int] = {}
    fills = []
    fix_of = {}
    for f in fixes(c.conn, c.account_id):
        if f.status == "APPROVED":
            fix_of.setdefault(f.exec_id, []).append(f)
    moved: dict[tuple[str, str], int] = {}
    for f in (f for fs in fix_of.values() for f in fs):
        moved[(f.exec_id, f.from_book)] = moved.get((f.exec_id, f.from_book), 0) - f.qty
        moved[(f.exec_id, f.to_book)] = moved.get((f.exec_id, f.to_book), 0) + f.qty
    first = None
    rows = c.conn.execute(
        "select a.exec_id, e.recorded_at, a.line_no, a.book_id, a.qty, (e.payload->>'price')::bigint, a.assigned_by"
        " from execution_allocations a join ledger_events e on e.seq = a.event_seq"
        " where a.account_id = %s and a.trade_date = %s and a.request_no = %s order by a.event_seq, a.book_id",
        (c.account_id, k.trade_date, k.request_no)).fetchall()
    seen_books: dict[str, set] = {}
    for exec_id, at, lno, book, qty, price, who in rows:
        first = at if first is None or at < first else first
        ln = lines.get(lno)
        sym = ln.symbol if ln else ""
        filled[(lno, book)] = filled.get((lno, book), 0) + qty
        seen_books.setdefault(exec_id, set()).add(book)
        b = bks.get(book)
        labels = ", ".join(f.label for f in fix_of.get(exec_id, ())) or None
        fills.append((exec_id, at, lno, sym, *_inst(c, sym), ln.side.value if ln else None, book,
                      b.name if b else "", b.purpose if b else None, qty, price,
                      qty + moved.get((exec_id, book), 0) if labels else None, labels, who))
    for exec_id, bs in seen_books.items():          # 정정으로 새로 몫을 받은 장부도 한 줄
        for (x, book), d in moved.items():
            if x == exec_id and book not in bs and d > 0:
                b = bks.get(book)
                lno = next(f[2] for f in fills if f[0] == exec_id)
                ln = lines.get(lno)
                sym = ln.symbol if ln else ""
                fills.append((exec_id, None, lno, sym, *_inst(c, sym), ln.side.value if ln else None, book,
                              b.name if b else "", b.purpose if b else None, 0, None, d,
                              ", ".join(f.label for f in fix_of.get(exec_id, ())), None))
    out_lines = []
    fvoci = False
    for lno, book, qty, specified, rid in c.conn.execute(
            "select v.line_no, v.book_id, v.qty, v.specified, a.ratio_id from order_line_books_v v"
            " left join order_request_allocations a using (trade_date, request_no, line_no, book_id)"
            " where v.trade_date = %s and v.request_no = %s order by v.line_no, v.book_id", (k.trade_date, k.request_no)):
        ln, b = lines.get(lno), bks.get(book)
        if ln is None:
            continue
        fvoci = fvoci or (b is not None and b.purpose == "FVOCI")
        ratio = every.get(rid) if rid else None
        basis = (f"비율표 {ratio.ratio_id} {ratio.name}" if ratio else "장부 지정" if specified else "기본 장부")
        out_lines.append((lno, ln.symbol, *_inst(c, ln.symbol), ln.side.value, ln.qty, book, b.name if b else "",
                          b.purpose if b else None, b.fund_source if b else None, int(qty), basis,
                          ratio.text(names) if ratio else None, filled.get((lno, book), 0)))
    if first is None:
        verdict = "체결 없음"
    elif fixed_at <= first:
        sec = int((first - fixed_at).total_seconds())
        verdict = "체결 전 고정 (첫 체결 " + (f"{sec // 3600:,}시간 {sec % 3600 // 60}분 전)" if sec >= 3600 else
                                         f"{sec // 60}분 전)" if sec >= 60 else f"{sec}초 전)" if sec else "1초 안 전)")
    else:
        verdict = "확인 필요: 고정 시각이 첫 체결보다 늦어요"
    who = c.conn.execute("select a.account_id || ' ' || a.alias, c.company_id || ' ' || c.alias from trading_accounts a"
                         " join companies c using (company_id) where a.account_id = %s", (c.account_id,)).fetchone()
    nfix = len({f.label for fs in fix_of.values() for f in fs if f.exec_id in seen_books})
    head = ((f"{k.trade_date:%Y%m%d}-{k.request_no}", who[0], who[1], approval.ORDER_TYPES.get(r.order_type, r.order_type),
             r.created_by, fixed_at, appr[0] if appr else None, appr[1] if appr else None,
             (appr[2] if appr else None), first, verdict, fvoci, nfix),)
    return TxResult({"head": Dataset(EVIDENCE_HEAD_COLUMNS, head), "lines": Dataset(EVIDENCE_LINE_COLUMNS, tuple(out_lines)),
                     "fills": Dataset(EVIDENCE_FILL_COLUMNS, tuple(fills))},
                    {"verdict": verdict})


BUDGET_COLUMNS = ("book_id", "name", "purpose", "fund_source", "guide_id", "guide_name", "budget", "held_value",
                  "pending_buy", "budget_used", "budget_left", "budget_rate", "daily_limit", "daily_used", "daily_left")


def _book_budget_list(c: TxContext, p) -> TxResult:
    """STP-5300 장부별 지침 탭 (12/2 '7번' 장부 예산, 12/3 1410에서 옮김): 보고 있는 계좌의 장부마다 그날 매핑된 지침,
    투자 합계 한도 대비 사용(보유 평가 + 결재 중·미체결 매수), 하루 매수 한도 대비 오늘 매수(체결 + 결재 중·미체결)."""
    from ..allocation import book_budgets
    bl = _book_ledger(c)
    rows = []
    for x in book_budgets(c.conn, c.books.ledger, c.account_id, c.today, bl=bl).values():
        b = bl.books[x.book_id]
        day = x.bought_today + x.pending_buy
        rows.append((x.book_id, b.name, b.purpose, b.fund_source, x.guide_id, x.guide_name, x.total_limit, x.held_value,
                     x.pending_buy, x.used, x.left, Decimal(x.used) / x.total_limit if x.total_limit else None,
                     x.daily_limit, day, x.daily_left))
    n = sum(1 for r in rows if r[6] is not None or r[12] is not None)
    who = c.conn.execute("select account_id || ' ' || alias from trading_accounts where account_id = %s",
                         (c.account_id,)).fetchone()
    return TxResult({"main": Dataset(BUDGET_COLUMNS, tuple(rows))},
                    {"account": who[0] if who else c.account_id, "budgets": f"예산 건 장부 {n}개" if n else "없음"})


BOOK_USAGE_COLUMNS = ("measure", "measure_name", "limit", "used", "left", "rate", "basis")
BOOK_GUIDE_HISTORY_COLUMNS = ("guide_id", "guide_name", "effective_from", "reason", "set_by", "created_at")


def _book_budget_usage(c: TxContext, p) -> TxResult:
    """STP-5300 장부별 지침 탭 오른쪽: 고른 장부의 오늘 장부 한도(투자 합계, 하루 매수)와 지금 사용, 그리고 매핑 이력."""
    from ..allocation import book_budgets, book_guide_history
    if not p.get("book_id"):
        raise TxError("장부를 골라 주세요")
    got = book_budgets(c.conn, c.books.ledger, c.account_id, c.today, bl=_book_ledger(c))
    x = got.get(p["book_id"])
    if x is None:
        raise TxError(f"이 계좌의 장부가 아니에요: {p['book_id']}")
    names = dict(c.conn.execute("select code, name from common_codes where group_id = 'LIMIT_MEASURE'").fetchall())
    day = x.bought_today + x.pending_buy

    def row(m, limit, used, left, basis):
        return (m, names.get(m, m), limit, used, left, Decimal(used) / limit if limit else None, basis)
    rows = (row("TOTAL_STOCK", x.total_limit, x.used, x.left,
                f"보유 평가 {x.held_value:,}원 + 결재 중·미체결 매수 {x.pending_buy:,}원"),
            row("DAILY_BUY", x.daily_limit, day, x.daily_left,
                f"오늘 체결 배분된 매수 {x.bought_today:,}원 + 결재 중·미체결 매수 {x.pending_buy:,}원"))
    hist = tuple(book_guide_history(c.conn, x.book_id))
    return TxResult({"usage": Dataset(BOOK_USAGE_COLUMNS, rows), "history": Dataset(BOOK_GUIDE_HISTORY_COLUMNS, hist)},
                    {"guide": f"{x.guide_id} {x.guide_name}"})


BOOK_MASTER_COLUMNS = ("company_id", "company_alias", "account_id", "account_alias", "book_id", "name", "purpose",
                       "fund_source", "is_default", "opened_on", "guide_id", "default_share")


def _book_master(c: TxContext, p) -> TxResult:
    """STP-4410 장부 관리: 보고 있는 계좌의 장부 등록 정보(목적·자금 출처·기본 장부·만든 날), 오늘 장부 지침,
    계좌 기본 비율표에서의 몫. 보유·평가는 보유 명세(STP-1400)에 있어요."""
    from ..allocation import book_guide_on, books as list_books, ratios as list_ratios, uses_allocation
    who = c.conn.execute("select a.company_id, c.alias, a.account_id, a.alias from trading_accounts a"
                         " left join companies c using (company_id) where a.account_id = %s", (c.account_id,)).fetchone()
    d = next((r for r in list_ratios(c.conn, c.account_id) if r.is_default and r.in_use), None)
    share = dict(d.books) if d else {}
    rows = tuple((*who, b.book_id, b.name, b.purpose, b.fund_source, b.is_default, b.opened_on,
                  book_guide_on(c.conn, b.book_id, c.today)[0], share.get(b.book_id))
                 for b in list_books(c.conn, account_id=c.account_id))
    lock = "" if uses_allocation(c.conn, c.account_id) else \
        "이 계좌는 배분 여부가 N이에요. 계좌 관리(STP-4400)에서 Y로 바꾸면 장부를 더할 수 있어요"
    if who[0] is None:
        lock = "이 계좌는 법인이 없어요. 매핑 관리(STP-4420)에서 법인에 매핑하면 기본 장부가 생겨요"
    return TxResult({"main": Dataset(BOOK_MASTER_COLUMNS, rows)},
                    {"account": f"{who[2]} {who[3]}", "company": f"{who[0]} {who[1]}" if who[0] else "법인 없음",
                     "book_lock": lock})


# ---------- STP-1400 보유 명세 (12/4 사용자: 1400 법인별 보유와 1410 장부별 보유를 하나로) ----------
# 법인 > 계좌 > 장부. 구조 탭은 누가 어디에 속하는지(매핑)만, 명세 탭은 고른 단위(법인·계좌·장부)로 더한 종목별 보유예요.

STRUCTURE_COLUMNS = ("company_id", "company_alias", "account_id", "account_alias", "status", "uses_books", "book_id",
                     "book_name", "purpose", "fund_source", "is_default", "opened_on")
HOLDING_LEVELS = ("법인", "계좌", "장부")
UNIT_COLUMNS = ("unit", "row_kind", "level", "unit_name", "company_id", "company_alias", "account_id", "account_alias",
                "book_id", "book_name", "purpose", "symbols", "cost", "value", "unrealized", "realized", "dividends",
                "k_account", "k_book")
# row_kind: 소계 줄의 강조 (class 법인 소계, sub 계좌 소계, 빈 값은 고른 집계 단위의 줄). 합계에는 소계를 넣지 않아요.
# k_account·k_book: 오른쪽 종목별 보유를 부를 때 보낼 계좌·장부 (그 줄의 값, 없으면 조회조건으로 좁힌 값)
DETAIL_COLUMNS = ("symbol", "instrument_name", "asset_type", "qty", "cost", "avg_price", "close", "value", "unrealized",
                  "where")


def _structure_rows(c: TxContext, p) -> list[tuple]:
    return c.conn.execute("""
        select t.company_id, co.alias, t.account_id, t.alias, s.status,
               case when ministp_account_uses_books(t.account_id) then 'Y' else 'N' end,
               b.book_id, b.name, b.purpose, b.fund_source, b.is_default, b.opened_on
          from trading_accounts t
          join companies co on co.company_id = t.company_id
          join account_status_v s on s.account_id = t.account_id
          left join ledger_books_v b on b.account_id = t.account_id
         where (%(c)s::text is null or t.company_id = %(c)s) and (%(a)s::text is null or t.account_id = %(a)s)
           and (%(b)s::text is null or b.book_id = %(b)s)
         order by t.company_id, t.account_id, b.is_default desc nulls last, b.book_id""",
        {"c": p.get("company_id") or None, "a": p.get("account_id") or None, "b": p.get("book_id") or None}).fetchall()


def _holding_structure(c: TxContext, p) -> TxResult:
    """구조 탭: 법인의 계좌와 계좌의 장부(매핑). 배분 여부 N 계좌는 기본 장부 하나예요. 보유 금액은 명세 탭에서 봐요."""
    rows = _structure_rows(c, p)
    return TxResult({"main": Dataset(STRUCTURE_COLUMNS, tuple(rows))},
                    {"count": f"계좌 {len({r[2] for r in rows})}개 · 장부 {len({r[6] for r in rows if r[6]})}개"})


def _holding_books(c: TxContext, p) -> tuple[str, dict[tuple, dict]]:
    """법인·계좌·장부 조건으로 고른 범위의 장부 보유: (집계 단위, {(법인, 법인 별칭, 계좌, 계좌 별칭, 장부, 장부 이름): 보유}).
    장부 보유는 계좌마다 장부별 원장을 다시 계산한 값이라(D10) 장부를 더하면 계좌 보유와 같아요(장부 대사 STP-2120)."""
    from ..allocation import book_ledger
    level = p.get("level") or "장부"
    if level not in HOLDING_LEVELS:
        raise TxError(f"집계 단위는 {', '.join(HOLDING_LEVELS)} 중 하나예요")
    accounts = {}
    for r in _structure_rows(c, p):
        accounts.setdefault(r[2], r[:4])
    units: dict[tuple, dict] = {}
    for account_id, (company_id, company_alias, _, account_alias) in accounts.items():
        books = c.books if account_id == c.account_id else c.books_of(account_id)
        bl = book_ledger(c.conn, books.ledger, account_id)
        for b in bl.books.values():
            if p.get("book_id") and b.book_id != p["book_id"]:
                continue
            units[(company_id, company_alias, account_id, account_alias, b.book_id, b.name)] = {
                "purposes": {b.purpose}, "realized": bl.realized.get(b.book_id, 0),
                "dividends": bl.dividends.get(b.book_id, 0),
                "syms": {sym: {"qty": x.qty, "cost": x.cost, "purposes": {b.purpose}, "close": bl.closes.get(sym),
                               "inst": books.ledger.instruments.get(sym)}
                         for sym, x in bl.holdings(b.book_id).items()}}
    return level, units


def _roll(books: dict[tuple, dict], depth: int) -> dict[tuple, dict]:
    """장부 보유를 법인(1)·계좌(2)·장부(3) 단위로 더해요. 키는 (ID, 이름) 쌍을 그 단위까지 자른 것이에요."""
    out: dict[tuple, dict] = {}
    for who, u in books.items():
        t = out.setdefault(who[:2 * depth], {"syms": {}, "purposes": set(), "realized": 0, "dividends": 0})
        t["purposes"] |= u["purposes"]
        t["realized"] += u["realized"]
        t["dividends"] += u["dividends"]
        for sym, h in u["syms"].items():
            x = t["syms"].setdefault(sym, {"qty": 0, "cost": 0, "purposes": set(), "close": None, "inst": h["inst"]})
            x["qty"] += h["qty"]
            x["cost"] += h["cost"]
            x["purposes"] |= h["purposes"]
            x["close"] = h["close"] or x["close"]
    return out


def _where(purposes: set) -> str:
    """평가손익 위치: FVPL은 당기손익, FVOCI는 기타포괄손익, 둘이 섞인 합계는 섞임."""
    return "섞임" if len(purposes) > 1 else "기타포괄손익" if purposes == {"FVOCI"} else "당기손익"


def _scope(p) -> str:
    return " · ".join(f"{name} {p.get(k) or '전체'}" for name, k in
                      (("법인", "company_id"), ("계좌", "account_id"), ("장부", "book_id")))


def _holding_unit_list(c: TxContext, p) -> TxResult:
    """명세 탭 왼쪽: 고른 집계 단위마다 종목 수, 장부금액, 마지막 종가 평가, 평가손익, 처분손익, 배당수익.
    단위가 계좌나 장부면 위 단위의 소계 줄이 그 무리 아래에 와요(12/7 사용자, 12/4엔 위였어요): 장부 > 계좌 소계 > 법인 소계."""
    level, books = _holding_books(c, p)
    depth = HOLDING_LEVELS.index(level) + 1

    def row(who: tuple, u: dict, kind: str) -> tuple:
        held = u["syms"]
        cost = sum(h["cost"] for h in held.values())
        priced = all(h["close"] for h in held.values())
        value = sum(h["qty"] * h["close"] for h in held.values()) if priced else None
        full = who + (None,) * (6 - len(who))
        names = [full[1], full[3], full[5]]
        if kind:   # 소계는 바로 아래 단위 칸에 '소계'
            names[len(who) // 2] = "소계"
        return ("/".join(x for x in (full[0], full[2], full[4]) if x), kind, HOLDING_LEVELS[len(who) // 2 - 1],
                " · ".join(x for x in (full[1], full[3], full[5]) if x), full[0], names[0], full[2], names[1], full[4],
                names[2], " · ".join(sorted(u["purposes"])), len(held), cost, value,
                value - cost if value is not None else None, u["realized"], u["dividends"],
                full[2] or p.get("account_id") or None, full[4] or p.get("book_id") or None)

    leaves = _roll(books, depth)
    if depth == 1:
        rows = [row(who, u, "") for who, u in leaves.items()]
    else:
        rows, accounts = [], _roll(books, 2)
        for co, u in _roll(books, 1).items():
            for ac, au in accounts.items():
                if ac[:2] != co:
                    continue
                rows += [row(who, lu, "") for who, lu in leaves.items() if who[:4] == ac]
                if depth == 3:
                    rows.append(row(ac, au, "sub"))
            rows.append(row(co, u, "class"))
    return TxResult({"main": Dataset(UNIT_COLUMNS, tuple(rows))},
                    {"level": f"{level}별" + (" (소계 포함)" if depth > 1 else ""), "scope": _scope(p)})


def _holding_detail(c: TxContext, p) -> TxResult:
    """명세 탭 오른쪽: 왼쪽에서 고른 단위(소계 줄이면 그 법인·계좌)의 종목별 보유. 평단은 그 단위의 장부금액 ÷ 수량이에요."""
    level, books = _holding_books(c, p)
    units = _roll(books, HOLDING_LEVELS.index(level) + 1)
    if len(units) != 1:
        raise TxError("왼쪽에서 법인·계좌·장부를 하나 골라 주세요")
    (u,) = units.values()
    rows = []
    for sym, h in sorted(u["syms"].items(), key=lambda kv: -kv[1]["cost"]):
        inst, close = h["inst"], h["close"]
        value = h["qty"] * close if close else None
        rows.append((sym, inst.name if inst else "", inst.asset_type.value if inst else "", h["qty"], h["cost"],
                     Decimal(h["cost"]) / h["qty"] if h["qty"] else None, close, value,
                     value - h["cost"] if value is not None else None, _where(h["purposes"])))
    return TxResult({"main": Dataset(DETAIL_COLUMNS, tuple(rows))})


BOOK_RECON_COLUMNS = ("symbol", "instrument_name", "asset_type", "account_qty", "books_qty", "qty_diff", "account_cost",
                      "books_cost", "cost_diff", "sold_diff", "fvoci_fee", "unexplained", "result", "ok")


def _book_recon(c: TxContext, p) -> TxResult:
    """STP-2120 장부 대사: 계좌와 장부 합 대사 (allocation.book_tie, 일 마감도 같은 점검으로 막아요): 수량은 반드시 같아야 하고,
    장부금액 차이는 장부별 평단 차이로 매도원가가 달라진 몫(장부 실현손익으로 감)과 FVOCI 수수료(원가 포함)로 모두 설명돼야 해요."""
    from ..allocation import book_tie
    rows = [(t.symbol, *_inst(c, t.symbol), t.account_qty, t.books_qty, t.books_qty - t.account_qty, t.account_cost,
             t.books_cost, t.books_cost - t.account_cost, t.books_sold - t.account_sold, t.fvoci_fee, t.unexplained,
             t.result, t.ok)
            for t in book_tie(c.books.ledger, _book_ledger(c))]
    bad = sum(1 for r in rows if not r[-1])
    return TxResult({"main": Dataset(BOOK_RECON_COLUMNS, tuple(rows))},
                    {"verdict": "계좌 = 장부 합" if not bad else f"차이 {bad}종목"})


# ---------- 장부 보기 (R-120): 분개 조회·시산표·종목별 보조원장의 '장부' 조건 ----------
# 비우면 계좌의 공식 전표(저장되고 ERP로 나가는 분개), 장부를 고르면 장부별 원장에서 다시 계산한 장부 분개예요.

ALL_BOOKS = "ALL"
BOOK_ENTRY_KINDS = {"OPENING": "기초 보유", "EXECUTION": "체결", "LATE_EXECUTION": "마감 후 체결", "SETTLEMENT": "결제",
                    "COST_CORRECTION": "장부금액 정정",
                    "VALUATION": "평가", "VALUATION_REVERSAL": "평가 환입"}
BOOK_ASSETS = {"FVPL": ("1100", "1110"), "FVOCI": ("1120", "1130")}   # 보유 목적별 금융자산·평가조정 계정


def _book_account_names(c: TxContext) -> dict[str, str]:
    """장부 보기의 계정 이름: 장부 분개 전용 이름이 먼저고, 거기 없는 계정(채권 계정 등)은 계정과목표의 이름이에요."""
    from ..allocation import ACCOUNTS
    return dict(c.conn.execute("select code, name from accounts_chart_v")) | ACCOUNTS


def _book_kind_name(kind: str) -> str:
    from ..journal_templates import KIND_NAMES
    return BOOK_ENTRY_KINDS.get(kind) or KIND_NAMES.get(kind, kind)


def _book_view(c: TxContext, p, *, upto: dt.date | None = None, one: bool = False):
    """조건 '장부'를 읽어요: (None, None)이면 계좌 공식 전표, 아니면 (장부별 원장, 장부 ID 또는 None=모든 장부)."""
    want = (p.get("book") or "").strip()
    if not want:
        return None, None
    from ..allocation import book_ledger
    bl = book_ledger(c.conn, c.books.ledger, c.account_id, upto=upto)
    if want == ALL_BOOKS:
        if one:
            raise TxError("장부를 하나 골라 주세요 (종목별 보조원장은 장부 하나씩 봐요)")
        return bl, None
    if want not in bl.books:
        raise TxError(f"이 계좌의 장부가 아니에요: {want}")
    return bl, want


def _view_label(bl, want) -> str:
    if bl is None:
        return "계좌 공식 전표"
    return "장부 보기: 모든 장부" if want is None else f"장부 보기: {want} {bl.books[want].name}"


def _event_seqs(c: TxContext) -> list[int] | None:
    """계좌 원장 이벤트 차례 → 이벤트 번호(seq). 원장은 계좌 이벤트를 seq 순으로 다시 읽으므로 n번째가 n번째예요."""
    seqs = [s for (s,) in c.conn.execute("select seq from ledger_events where account_id = %s order by seq",
                                         (c.account_id,))]
    return seqs if len(seqs) == len(c.books.ledger.events) else None


def _pick_ledger_books(c: TxContext, p) -> TxResult:
    """장부 고르기 (찾기 팝업): 계좌의 장부, all=Y면 맨 위에 '모든 장부'."""
    from ..allocation import books as list_books
    rows = [(ALL_BOOKS, "모든 장부", None, None)] if (p.get("all") or "") == "Y" else []
    rows += [(b.book_id, b.name, b.purpose, b.fund_source) for b in list_books(c.conn, account_id=c.account_id)]
    return TxResult({"main": Dataset(("book_id", "name", "purpose", "fund_source"), tuple(rows))})


def _book_events(c: TxContext, p, bl, want) -> TxResult:
    """STP-3200 장부 보기의 왼쪽: 장부 전표를 만든 계좌 원장 이벤트."""
    seqs = _event_seqs(c) or []
    evs = c.books.ledger.events
    groups: dict[int, list] = {}
    for e in bl.entries:
        if want and e.book_id != want:
            continue
        groups.setdefault(e.event, []).append(e)
    lo, hi = p.get("date_from"), p.get("date_to")
    rows = []
    for n, es in groups.items():
        if n < 0 or n >= len(seqs):
            continue
        ev = evs[n]
        day, sym = es[0].date, next((e.symbol for e in es if e.symbol), None) or getattr(ev, "symbol", None)
        if (lo and day < lo) or (hi and day > hi) or (p.get("event_type") and type(ev).__name__ != p["event_type"]) \
                or (p.get("symbol") and sym != p["symbol"]) or (p.get("seq") is not None and seqs[n] != p["seq"]):
            continue
        rows.append((seqs[n], type(ev).__name__, day, sym, len(es), sum(len(e.lines) for e in es),
                     sum(ln.debit for e in es for ln in e.lines), want or ALL_BOOKS))
    rows.sort(key=lambda r: -r[0])
    return TxResult({"main": Dataset(EVENT_LIST_COLUMNS, tuple(rows))}, {"view": _view_label(bl, want)})


EVENT_LIST_COLUMNS = ("seq", "event_type", "date", "symbol", "entries", "lines", "amount", "book")


def _exec_labels(c: TxContext) -> dict[str, tuple[dt.date, str]]:
    """원장 체결 ID → (체결일, 체결번호 E0001-01). 화면은 체결 ID 대신 이 번호를 보여요(12/1 사용자 규칙)."""
    from ..ledger import ExecutionEvent
    from ..numbering import exec_numbers
    fills = [(ev.trade_date, ev.exec_id) for ev in c.books.ledger.events if isinstance(ev, ExecutionEvent)]
    numbers = exec_numbers(fills, _order_seqs(_order_ids(c)))
    return {x: (d, numbers[x]) for d, x in fills}


def _numbered(ds: Dataset, labels: dict[str, tuple[dt.date, str]]) -> Dataset:
    """분개의 원천이 체결이면 체결일 칸을 채우고 원천을 체결번호로 바꿔요. 평가일·종목코드 같은 원천은 그대로."""
    i, t = ds.columns.index("source_id"), ds.columns.index("trade_date")
    rows = []
    for r in ds.rows:
        hit = labels.get(r[i])
        if hit:
            r = tuple(hit[0] if k == t else hit[1] if k == i else v for k, v in enumerate(r))
        rows.append(r)
    return Dataset(ds.columns, tuple(rows))


JOURNAL_VIEW_COLUMNS = ("entry_id", "date", "kind_name", "book_name", "trade_date", "source_id", "account_code",
                        "account_name", "sub_account", "sub_account_name",
                        "debit", "credit", "reverses_entry_id", "company_account", "company_account_name")


def _book_event_journal(c: TxContext, p, bl, want) -> TxResult:
    """STP-3200 장부 보기의 오른쪽: 이벤트 하나가 만든 장부 전표들 (장부마다 한 장). 전표 번호는 계좌의 장부 전표 순번."""
    names = _book_account_names(c)
    seqs = _event_seqs(c) or []
    if p["seq"] not in seqs:
        raise TxError(f"이 계좌의 원장 이벤트가 아니에요: {p['seq']}")
    n = seqs.index(p["seq"])
    from ..journal_master import Book, EntryShape, accounts, line_accounts
    book = Book(c.conn)
    mine = [(no, e) for no, e in enumerate(bl.entries, 1) if e.event == n and not (want and e.book_id != want)]
    # 분개 모형 관리(R-153)의 세목: 장부 전표도 계좌 전표처럼 모형을 골라요. 평가 환입은 원 전표가 이 화면에 없어 비워요.
    subs = {} if book.empty else line_accounts(c.conn, {
        no: EntryShape(e.kind, e.date, p["seq"], None, [(ln.code, ln.debit > 0) for ln in e.lines]) for no, e in mine},
        book)
    sub_names = {k: v[0] for k, v in accounts(c.conn).items()} if subs else {}
    rows = []
    for no, e in mine:
        for ln in e.lines:
            sub = subs.get(no, {}).get((ln.code, ln.debit > 0))
            sub = sub if sub and sub != ln.code else None
            rows.append((no, e.date, _book_kind_name(e.kind), f"{e.book_id} {bl.books[e.book_id].name}",
                         None, e.source_id, ln.code, names.get(ln.code, ln.code), sub, sub_names.get(sub),
                         ln.debit, ln.credit, None, None, None))
    ok = sum(r[10] for r in rows) == sum(r[11] for r in rows)
    return TxResult({"journal": _numbered(Dataset(JOURNAL_VIEW_COLUMNS, tuple(rows)), _exec_labels(c))},
                    {"balanced": ok, "view": _view_label(bl, want)})


def _book_trial(c: TxContext, day: dt.date, bl, want) -> TxResult:
    """STP-3300 장부 보기: 시산표와 같은 합계잔액시산표 모양으로 장부 분개를 더해요(고른 장부, 또는 모든 장부 합).
    FVOCI 장부의 3110 대변 잔액이 그날 보유의 기타포괄손익 누계예요. 금융자산·평가조정 줄은 장부 보기 보조원장으로 열려요."""
    ACCOUNTS = _book_account_names(c)
    from ..queries import ACCOUNT_CLASSES
    sums: dict[str, list[int]] = {}           # 계정 -> [전일잔액(차−대), 당일 차변, 당일 대변]
    for e in bl.entries:
        if e.date > day or (want and e.book_id != want):
            continue
        for ln in e.lines:
            t = sums.setdefault(ln.code, [0, 0, 0])
            if e.date < day:
                t[0] += ln.debit - ln.credit
            else:
                t[1] += ln.debit
                t[2] += ln.credit
    opens_codes = {"1100", "1110", "1120", "1130"} if want else set()

    def line(code, name, sd, prev, dr, cr, level):
        now = prev + dr - cr
        d_now, d_prev = (now, prev) if sd == "D" else (None, None)
        c_prev, c_now = (-prev, -now) if sd == "C" else (None, None)
        opens = "STP-3301" if code in opens_codes else None
        return (d_now, dr or None, d_prev, code, name, c_prev, cr or None, c_now, level, opens,
                day if opens else None, want if opens else None)

    out, totals = [], {"D": [0, 0, 0, 0], "C": [0, 0, 0, 0]}
    for cls, cls_name in ACCOUNT_CLASSES.items():
        mine = sorted((k, v) for k, v in sums.items() if k.startswith(cls) and any(v))
        if not mine:
            continue
        sd = "D" if cls in "15" else "C"
        prev, dr, cr = (sum(v[i] for _, v in mine) for i in range(3))
        out.append(line(cls + "000", f"{cls_name} 합계", sd, prev, dr, cr, "class"))
        out.extend(line(k, ACCOUNTS.get(k, k), sd, *v, "account") for k, v in mine)
        t = totals[sd]
        for i, v in enumerate((prev + dr - cr, dr, prev, cr)):
            t[i] += v
    d, cc = totals["D"], totals["C"]
    out.append((d[0], (d[1] + cc[1]) or None, d[2], "", "총합계", -cc[2], (d[3] + cc[3]) or None, -cc[0], "total",
                None, None, None))
    oci = sums.get("3110")
    oci_now = -(oci[0] + oci[1] - oci[2]) if oci else 0
    return TxResult({"main": Dataset(TRIAL_COLUMNS, tuple(out))},
                    {"day": day.isoformat(), "balanced": "예" if d[0] == -cc[0] else "아니요",
                     "view": _view_label(bl, want), "oci": f"{oci_now:+,}원" if oci_now else None})


# ---------- 목표 자산배분 (R-122) ----------

def _pct_text(v) -> str:
    """40.00 → 40, 2.50 → 2.5"""
    return format(v.normalize(), "f") if v is not None else ""


def _rate(pct) -> float | None:
    """% (Decimal) → 0~1 비율 (화면 rate 형식)."""
    return None if pct is None else float(pct) / 100


def _alloc_status(c: TxContext):
    """STP-1120: 바스켓 시뮬레이션과 같은 계좌의 지금 모습(현재가, 보유, 결제 후 예수금)."""
    from .. import asset_allocation as aa
    from ..basket import load_portfolio
    now = c.moment()
    pf = load_portfolio(c.books, c.conn, c.today, now)
    return aa.account_status(c.conn, c.books, pf, c.today), pf


ALLOC_COLUMNS = ("class_code", "class_name", "value", "weight", "target_rate", "lower_rate", "upper_rate",
                 "range_text", "diff_text", "to_target", "state", "over_buy", "rep_symbol", "rep_name", "symbols",
                 "target_value", "symbol_targets")


def _alloc_classes(c: TxContext, p) -> TxResult:
    """STP-1120 위: 자산군마다 평가금액, 비중, 목표·범위, 차이, 목표까지 금액, 상태."""
    from .. import asset_allocation as aa
    st, pf = _alloc_status(c)
    nm = {s: i.name for s, i in pf.instruments.items()}
    rows = []
    for x in st.classes:
        t = x.target
        gap = st.to_target(x)
        rep = t.rep_symbol if t else None
        if rep and rep not in nm:
            info = aa.known_symbol(c.conn, rep)
            nm[rep] = info[0] if info else rep
        rows.append((x.class_code or "", x.name, x.value, _rate(x.weight), _rate(t.target) if t else None,
                     _rate(t.lower) if t else None, _rate(t.upper) if t else None,
                     f"{_pct_text(t.lower)}~{_pct_text(t.upper)}%" if t else "",
                     "" if x.diff is None else f"{x.diff:+}%p",
                     gap, x.state, aa.OVER_BUY[t.over_buy] if t else "", rep or "", nm.get(rep or "", ""),
                     len([s for s in x.symbols if s["symbol"]]),
                     None if gap is None else x.value + gap,
                     len(st.target_set.symbols_of(x.class_code)) if st.target_set else 0))
    out = sum(1 for x in st.classes if x.state in (aa.OVER, aa.UNDER))
    meta = {"guide": st.guide_id + ("" if st.target_set else " (목표 없음)"), "total": f"{st.total:,}",
            "cash": f"{st.cash:,}", "basis": pf.price_basis or "가격 없음",
            "verdict": "미분류 종목 있음" if st.unclassified else (f"범위 밖 {out}개" if out else
                                                                 ("범위 안" if st.target_set else "목표 없음")),
            "drift": "" if st.drift is None else f"{st.drift}%p"}
    return TxResult({"main": Dataset(ALLOC_COLUMNS, tuple(rows))}, meta)


def _alloc_members(c: TxContext, p) -> TxResult:
    """STP-1120 오른쪽: 고른 자산군에 담긴 종목 (예수금은 현금성에)."""
    st, _ = _alloc_status(c)
    want = p.get("class_code") or ""
    rows = []
    for x in st.classes:
        if (x.class_code or "") != want:
            continue
        for s in x.symbols:
            rows.append((s["symbol"], s["instrument_name"], s["asset_type"], s["subclass_name"], s["method"], s["qty"],
                         s["price"], s["market_value"],
                         round(s["market_value"] / x.value, 4) if x.value and s["market_value"] is not None else None,
                         round(s["market_value"] * 100 / st.total, 2) if st.total and s["market_value"] is not None else None))
    return TxResult({"main": Dataset(("symbol", "instrument_name", "asset_type", "subclass_name", "method", "qty", "price",
                                      "market_value", "class_weight", "weight"), tuple(rows))})


def _alloc_plan(c: TxContext, p) -> TxResult:
    """STP-1120 아래: 리밸런싱 주문안 (범위 밖 자산군, 또는 전부). 계산만 하고 쓰지 않아요."""
    from .. import asset_allocation as aa
    from ..basket import load_portfolio
    pf = load_portfolio(c.books, c.conn, c.today, c.moment())
    try:
        st, lines = aa.plan_for(c.conn, c.books, pf, c.today, all_classes=p.get("scope") == "전부")
    except aa.AssetAllocationError as e:
        return TxResult({"main": Dataset(ALLOC_PLAN_COLUMNS, ())}, {"verdict": str(e)})
    after = aa.after_weights(st, lines)
    rows = tuple((ln.class_code, ln.class_name, ln.side or "", ln.symbol or "", ln.instrument_name, ln.amount, ln.price,
                  ln.qty, ln.order_value, float(after[ln.class_code]) if after.get(ln.class_code) is not None else None,
                  ln.note) for ln in lines)
    n = sum(1 for ln in lines if ln.side and ln.qty)
    return TxResult({"main": Dataset(ALLOC_PLAN_COLUMNS, rows)},
                    {"verdict": f"주문 {n}줄" if n else "낼 줄 없음"})


ALLOC_PLAN_COLUMNS = ("class_code", "class_name", "side", "symbol", "instrument_name", "amount", "price", "qty", "order_value",
                "after_weight", "note")


SYMBOL_COLUMNS = ("row_key", "class_code", "class_name", "symbol", "instrument_name", "asset_type", "role", "qty", "price",
                  "value", "weight", "class_weight", "target_pct", "diff_text", "gap", "class_spec")


def _class_spec(st, class_code) -> str:
    """자산군 하나의 지금 종목 목표를 입력 칸에 넣을 글자로 (`005930=50,000660=50`)."""
    pairs = st.target_set.symbols_of(class_code) if st.target_set else ()
    return ",".join(f"{s}={_pct_text(w)}" for s, w in pairs)


def _alloc_symbols(c: TxContext, p) -> TxResult:
    """STP-1120 종목별 왼쪽 (R-152): 보유 종목과 목표 종목마다 총자산 비중, 목표, 조정 금액. 예수금은 현금성 한 줄."""
    from .. import asset_allocation as aa
    from .. import limits
    st, pf = _alloc_status(c)
    names = {s: i.name for s, i in pf.instruments.items()}
    rows = []
    for x in aa.symbol_view(st):
        sym = x["symbol"] or ""
        name = x["instrument_name"] or names.get(sym) or ((aa.known_symbol(c.conn, sym) or (sym,))[0] if sym else "")
        diff = None if x["target_pct"] is None or x["weight"] is None else x["weight"] - x["target_pct"]
        rows.append((f"{x['class_code'] or ''}:{sym}", x["class_code"] or "", x["class_name"], sym, name,
                     x.get("asset_type") or "", x["role"], x.get("qty"), x.get("price"), x["value"],
                     float(x["weight"]) if x["weight"] is not None else None,
                     float(x["class_weight"]) if x["class_weight"] is not None else None,
                     float(x["target_pct"]) if x["target_pct"] is not None else None,
                     "" if diff is None else f"{diff:+}%p", x["gap"], _class_spec(st, x["class_code"])))
    n = len(limits.accounts_of(c.conn, st.guide_id, c.today)) if st.guide_id != limits.NONE_GUIDE else 0
    meta = {"guide": st.guide_id + ("" if st.target_set else " (목표 없음)") + (f" · 매핑 계좌 {n}개" if n else ""),
            "total": f"{st.total:,}", "basis": pf.price_basis or "가격 없음", "guide_lock": _guide_lock(c)}
    return TxResult({"main": Dataset(SYMBOL_COLUMNS, tuple(rows))}, meta)


def _alloc_symbol_targets(c: TxContext, p) -> TxResult:
    """STP-1120 종목별 오른쪽 (R-152): 고른 줄 자산군의 종목 목표. 없으면 대표 종목 한 줄."""
    from .. import asset_allocation as aa
    st, pf = _alloc_status(c)
    want = (p.get("class_code") or "").upper()
    cls = next((x for x in st.classes if x.class_code == want), None)
    rows = []
    if cls is not None and cls.target is not None:
        tg = aa.symbol_targets(st, cls)
        value = {x["symbol"]: x["market_value"] or 0 for x in cls.symbols if x["symbol"]}
        pairs = st.target_set.symbols_of(want)
        if not pairs and cls.target.rep_symbol:
            pairs = ((cls.target.rep_symbol, None),)
        for sym, w in pairs:
            info = aa.known_symbol(c.conn, sym)
            pct, amount = tg.get(sym, (None, None))
            cur = value.get(sym, 0)
            rows.append((sym, info[0] if info else sym, "종목 목표" if w is not None else "대표 종목",
                         float(w) if w is not None else None, float(pct) if pct is not None else None,
                         float(aa._weight(cur, st.total) or 0), cur, amount, None if amount is None else amount - cur))
    return TxResult({"main": Dataset(("symbol", "instrument_name", "role", "class_pct", "target_pct", "weight", "value",
                                      "target_amount", "gap"), tuple(rows))})


def _rebalance_schedule(c: TxContext, p) -> TxResult:
    """STP-1120 정기 리밸런싱 왼쪽 (R-152): 계좌의 일정 이력과 오늘 적용 중인 일정의 다음 기준일."""
    from .. import rebalance as rb
    now = rb.schedule_on(c.conn, c.account_id, c.today)
    rows = []
    for x in rb.schedule_history(c.conn, c.account_id):
        state = "적용 중" if now and x.schedule_id == now.schedule_id else ("예정" if x.effective_from > c.today else "지난 일정")
        nxt = rb.next_base_date(c.calendar, x, max(c.today, x.effective_from)) if state != "지난 일정" else None
        rows.append((x.schedule_id, state, x.text, x.frequency, x.month_day, rb.SCOPES[x.scope], nxt, x.effective_from,
                     x.reason, x.set_by, x.created_at))
    nxt = rb.next_base_date(c.calendar, now, c.today)
    meta = {"now": (f"{now.text} · {rb.SCOPES[now.scope]}" if now and now.on else "없음"),
            "next": str(nxt) if nxt else "", "rule": "기준일 일 마감 뒤 종가로 계산 → 다음 영업일 시가 바스켓 결재 요청",
            "admin_lock": _assign_lock(c)}
    return TxResult({"main": Dataset(("schedule_id", "state", "frequency_text", "frequency", "month_day", "scope",
                                      "next_date", "effective_from", "reason", "set_by", "created_at"), tuple(rows))},
                    meta)


def _rebalance_runs(c: TxContext, p) -> TxResult:
    """STP-1120 정기 리밸런싱 오른쪽 (R-152): 계좌의 리밸런싱 실행 (정기·수동), 늦은 것부터."""
    from .. import rebalance as rb
    rows = tuple((r.run_id, r.base_date, rb.KINDS[r.kind], rb.SCOPES[r.scope], rb.STATUSES[r.status],
                  float(r.drift_pct) if r.drift_pct is not None else None, r.total_assets, r.trade_date,
                  r.request_no, r.lines, r.note, r.run_by, r.created_at)
                 for r in rb.runs(c.conn, c.account_id))
    return TxResult({"main": Dataset(("run_id", "base_date", "kind", "scope", "status", "drift", "total_assets",
                                      "trade_date", "request_no", "lines", "note", "run_by", "created_at"), rows)})


def _asset_classes(c: TxContext, p) -> TxResult:
    """STP-4310 왼쪽: 자산군과 그 아래 상세분류, 오늘 그 자산군인 종목 수."""
    from .. import asset_allocation as aa
    subs = aa.class_codes(c.conn, "ASSET_SUBCLASS")
    counts = {code: n for code, n in c.conn.execute(
        "select class_code, count(*) from (select distinct on (symbol) symbol, class_code from instrument_asset_classes"
        " where effective_from <= %s order by symbol, effective_from desc, id desc) m group by class_code", (c.today,))}
    rows = tuple((code, name, sum(1 for sc, _ in subs if sc.startswith(code + "_")), counts.get(code, 0))
                 for code, name in aa.class_codes(c.conn))
    return TxResult({"main": Dataset(("class_code", "class_name", "subclasses", "symbols"), rows)},
                    {"guide_lock": _guide_lock(c)})


def _asset_subclasses(c: TxContext, p) -> TxResult:
    """STP-4310 자산군·상세분류 탭 오른쪽: 고른 자산군의 상세분류와 오늘 그 상세분류인 종목 수."""
    want = (p.get("class_code") or "").upper()
    counts = {code: n for code, n in c.conn.execute(
        "select subclass_code, count(*) from (select distinct on (symbol) symbol, subclass_code"
        " from instrument_asset_classes where effective_from <= %s order by symbol, effective_from desc, id desc) m"
        " where subclass_code is not null group by subclass_code", (c.today,))}
    rows = tuple((code, name, desc, counts.get(code, 0)) for code, name, desc in c.conn.execute(
        "select code, name, description from common_codes where group_id = 'ASSET_SUBCLASS' and in_use"
        " and code like %s order by sort_order, code", (want + "\\_%",))) if want else ()
    return TxResult({"main": Dataset(("subclass_code", "subclass_name", "description", "symbols"), rows)})


def _asset_symbols(c: TxContext, p) -> TxResult:
    """STP-4310 오른쪽: 원장 종목과 자산군을 정한 종목마다 오늘의 자산군, 정한 방법, 이름으로 추정한 추천."""
    from .. import asset_allocation as aa
    nm = aa.names(c.conn)
    known = {s: (n, t) for s, n, t in c.conn.execute("select symbol, name, asset_type from instruments")}
    for (s,) in c.conn.execute("select distinct symbol from instrument_asset_classes"):
        if s not in known:
            known[s] = aa.known_symbol(c.conn, s) or (s, "")
    found = aa.classify(c.conn, [(s, t) for s, (_, t) in known.items()], c.today)
    rows = []
    for s, (name, t) in sorted(known.items(), key=lambda kv: (found[kv[0]].method != aa.UNSET, kv[0])):
        f = found[s]
        hint = aa.suggest(name, t)
        rows.append((s, name, t, f"{nm.get(hint[0], hint[0])} › {nm.get(hint[1], hint[1])}" if hint else "",
                     hint[0] if hint else "", hint[1] if hint else "", f.class_code or "", f.subclass_code or "",
                     f.method, f.effective_from, f.reason or "", f.set_by or ""))
    return TxResult({"main": Dataset(("symbol", "instrument_name", "asset_type", "hint", "hint_class", "hint_subclass",
                                      "class_code", "subclass_code", "method", "effective_from", "reason", "set_by"),
                                     tuple(rows))}, {"guide_lock": _guide_lock(c)})


def _asset_history(c: TxContext, p) -> TxResult:
    """STP-4310 아래: 고른 종목의 자산군 이력 (고치지 않고 쌓인 행)."""
    from .. import asset_allocation as aa
    return TxResult({"main": Dataset(("class_code", "subclass_code", "effective_from", "reason", "set_by", "created_at"),
                                     tuple(aa.class_history(c.conn, p.get("symbol") or "")))})


def _target_pop(nm: dict, t, title: str):
    """목표 한 벌을 칸에는 요약('자산군 6개')만, 누르면 자산군별 목표·범위 작은 표로 (한 칸에 여러 값 늘어놓지 않기)."""
    if t is None or not t.targets:
        return "없음", None
    parts = {"title": title, "head": ["자산군", "목표", "범위"], "num": [False, True, True],
             "rows": [[nm.get(x.class_code, x.class_code), f"{_pct_text(x.target)}%",
                       f"{_pct_text(x.lower)}~{_pct_text(x.upper)}%"] for x in t.targets],
             "foot": ["합계", f"{_pct_text(sum(x.target for x in t.targets))}%", ""]}
    return f"자산군 {len(t.targets)}개", parts


def _target_guides(c: TxContext, p) -> TxResult:
    """STP-5300 목표 자산배분 탭 왼쪽: 지침마다 오늘의 목표 요약."""
    from .. import asset_allocation as aa
    from .. import limits
    nm = aa.names(c.conn)
    rows = []
    for gid, name, *_ in limits.guides(c.conn):
        if gid == limits.NONE_GUIDE:
            continue
        t = aa.targets_on(c.conn, gid, c.today)
        rows.append((gid, name, len(limits.accounts_of(c.conn, gid, c.today)),
                     *_target_pop(nm, t, f"{gid} 오늘 목표"), t.effective_from if t else None))
    return TxResult({"main": Dataset(("guide_id", "name", "accounts", "summary", "summary_parts", "effective_from"),
                                     tuple(rows))},
                    {"guide_lock": _guide_lock(c), "day": str(c.today)})


def _target_rows(c: TxContext, p) -> TxResult:
    """STP-5300 목표 자산배분 탭 오른쪽: 고른 지침의 오늘 목표 (자산군마다 목표·하한·상한, 넘는 매수, 대표 종목)."""
    from .. import asset_allocation as aa
    gid = (p.get("guide_id") or "").upper()
    t = aa.targets_on(c.conn, gid, c.today) if gid else None
    nm = aa.names(c.conn)
    rows = []
    for x in (t.targets if t else ()):
        rep = aa.known_symbol(c.conn, x.rep_symbol) if x.rep_symbol else None
        rows.append((x.class_code, nm.get(x.class_code, x.class_code), _rate(x.target), _rate(x.target), _rate(x.lower),
                     _rate(x.upper), f"{_pct_text(x.lower)}~{_pct_text(x.upper)}%", x.over_buy, x.rep_symbol or "", rep[0] if rep else "", t.effective_from, t.reason, t.set_by))
    spec = ",".join(f"{x.class_code}={x.target}:{x.lower}:{x.upper}:{x.over_buy}:{x.rep_symbol or ''}"
                    for x in (t.targets if t else ()))
    return TxResult({"main": Dataset(("class_code", "class_name", "target_rate", "target_rate2", "lower_rate", "upper_rate",
                                      "range_text", "over_buy",
                                      "rep_symbol", "rep_name", "effective_from", "reason", "set_by"), tuple(rows))},
                    {"guide_lock": _guide_lock(c), "spec": spec})


def _target_history(c: TxContext, p) -> TxResult:
    """STP-5300 목표 자산배분 탭: 고른 지침의 목표 변경 이력 (한 벌씩)."""
    from .. import asset_allocation as aa
    nm = aa.names(c.conn)
    gid = (p.get("guide_id") or "").upper()
    now = aa.targets_on(c.conn, gid, c.today) if gid else None
    rows = tuple((t.set_id, t.effective_from,
                  "적용 중" if now and t.set_id == now.set_id else ("예정" if t.effective_from > c.today else "지난 목표"),
                  *_target_pop(nm, t, f"{t.effective_from} 목표"), t.reason, t.set_by, t.created_at)
                 for t in (aa.target_history(c.conn, gid) if gid else []))
    return TxResult({"main": Dataset(("set_id", "effective_from", "state", "summary", "summary_parts", "reason", "set_by",
                                      "created_at"), rows)})


TRIAL_COLUMNS = ("d_now", "d_change", "d_prev", "code", "name", "c_prev", "c_change", "c_now", "level", "opens", "day",
                 "book")


def _book_subledger(c: TxContext, day: dt.date, bl, want) -> TxResult:
    """STP-3301 장부 보기: 장부 하나의 금융자산(FVPL 1100, FVOCI 1120)과 평가조정(1110·1130) 잔액을 종목으로 나누고
    장부 시산표 잔액과 맞춰 봐요. 평가조정은 계좌와 같이 마지막 평가 때의 수량 × 종가 − 장부금액이에요."""
    asset, adj = BOOK_ASSETS.get(bl.books[want].purpose, BOOK_ASSETS["FVPL"])
    held = bl.holdings(want)
    val_date, at_val = bl.valued.get(want, (None, {}))
    names = {s: (n, a) for s, n, a in c.conn.execute("select symbol, name, asset_type from instruments")}
    rows = []
    for s in set(held) | set(at_val):
        x = held.get(s)
        qty, cost = (x.qty, x.cost) if x else (0, 0)
        vq, close, vcost = at_val.get(s, (0, None, 0))
        v = vq * close - vcost if close is not None else 0
        name, kind = names.get(s, (s, None))
        rows.append((s, name, kind, qty, cost, vq, close, v, cost + v, f"{v / cost * 100:+.2f}%" if cost else None,
                     "평가 뒤 매매" if qty != vq else "", want))
    rows.sort(key=lambda r: (-r[8], r[0]))
    gl = {code: v for (_, code), v in bl.balances(day, want).items()}
    sub = {asset: sum(r[4] for r in rows), adj: sum(r[7] for r in rows)}

    def tie(code):
        g = gl.get(code, 0)
        return f"{code} 일치 {g:,}" if g == sub[code] else f"{code} 차이 {g - sub[code]:,} (시산표 {g:,})"
    return TxResult({"main": Dataset(SUBLEDGER_COLUMNS, tuple(rows))},
                    {"day": day.isoformat(), "tie_1100": tie(asset), "tie_1110": tie(adj),
                     "val_date": val_date.isoformat() if val_date else "평가 전",
                     "ok": "예" if all(gl.get(k, 0) == v for k, v in sub.items()) else "아니요",
                     "view": _view_label(bl, want)})


SUBLEDGER_COLUMNS = ("symbol", "instrument_name", "asset_type", "qty", "book_cost", "val_qty", "close", "valuation",
                     "carrying", "val_rate", "note", "book")


def _book_cost_moves(c: TxContext, symbol: str, bl, want) -> TxResult:
    """STP-3301 장부 보기의 오른쪽: 장부 하나에서 한 종목의 수량·장부금액 변동과 쌓인 잔고, 최근 것부터."""
    seqs = _event_seqs(c) or []
    rows, q, k = [], 0, 0
    for m in bl.moves:
        if m.book_id != want or m.symbol != symbol:
            continue
        q, k = q + m.qty_delta, k + m.cost_delta
        rows.append((m.date, seqs[m.event] if 0 <= m.event < len(seqs) else None, m.kind, m.qty_delta, m.cost_delta,
                     q, k, m.realized, want))
    rows.reverse()
    return TxResult({"main": Dataset(("trade_date", "seq", "event_type", "qty_delta", "cost_delta", "qty_after",
                                      "cost_after", "realized_pnl", "book"), tuple(rows))})

# ---------- 공시 보고 일정 (STP-5400, R-123) ----------
DUE_SOON = 3   # 남은 영업일이 이 이하이면 '기한 임박'
OPEN_STATES = ("보고 대기", "기한 임박", "기한 지남")


def _disclose_state(c: TxContext, e) -> tuple[str, int | None]:
    """(상태, 남은 영업일): 보고함 / 보고 불필요 / 기한 지남 / 기한 임박 / 보고 대기."""
    from .. import disclosures as ds
    if e.status:
        return ds.FILING_TEXT[e.status], None
    left = ds.business_days_left(c.calendar, c.today, e.due_date) if e.due_date else None
    if left is None:
        return "보고 대기", None
    return ("기한 지남" if left < 0 else "기한 임박" if left <= DUE_SOON else "보고 대기"), left


def _disclosure_events(c: TxContext, p) -> TxResult:
    """STP-5400 보고 일정: 대체되지 않은 사유 있는 사건, 늦은 사건일부터. 처리 버튼은 누구나 (이름은 감사 로그에)."""
    from .. import disclosures as ds
    names = dict(c.conn.execute("select symbol, name from instruments").fetchall())
    rows = []
    for e in ds.events(c.conn):
        state, left = _disclose_state(c, e)
        rows.append((e.no, e.symbol, names.get(e.symbol, e.symbol), "STOCK", e.title, e.event_date, e.due_date, left,
                     state, f"{ds.fmt_pct(e.before_pct)}% → {ds.fmt_pct(e.after_pct)}%", e.company_id,
                     e.dart_no or "", e.filed_on, ds.PURPOSE_TEXT[e.purpose] if e.purpose else "정하지 않음",
                     ds.due_text(e.due_kind, e.due_n) if e.due_kind else ""))
    return TxResult({"main": Dataset(("event_no", "symbol", "instrument_name", "asset_type", "title", "event_date",
                                      "due_date", "days_left", "state", "pct_text", "company_id", "dart_no",
                                      "filed_on", "purpose", "due_text"), tuple(rows))},
                    {"day": str(c.today), "open": f"{sum(1 for r in rows if r[8] in OPEN_STATES)}건"})


def _disclosure_event(c: TxContext, p):
    from .. import disclosures as ds
    if not p.get("event_no"):
        raise TxError("사건 번호가 필요해요")
    try:
        return ds.event(c.conn, ds.parse_event_no(p["event_no"]))
    except ds.DisclosureError as e:
        raise TxError(str(e)) from None


def _disclosure_basis(c: TxContext, p) -> TxResult:
    """STP-5400 오른쪽: 사건의 계산 근거 (전날까지 → 그날 계좌별 체결 → 특별관계자 변경)."""
    from .. import disclosures as ds
    e = _disclosure_event(c, p)
    rows = tuple((d, what, delta, own, rel, total, ds.fmt_pct(pct) + "%")
                 for d, what, delta, own, rel, total, pct in ds.basis_rows(c.conn, e))
    note = (f"상장주식수 {e.listed_shares:,}주 (종목 마스터, 천 주 단위) · 기준선 {ds.fmt_pct(e.threshold)}%"
            + (f" · 마지막 보고 {ds.fmt_pct(e.base_pct)}%" if e.base_pct is not None else ""))
    return TxResult({"main": Dataset(("date", "change", "qty_delta", "own_qty", "related_qty", "total_qty", "pct"),
                                     rows)}, {"basis": note})


def _disclosure_history(c: TxContext, p) -> TxResult:
    """STP-5400 오른쪽: 처리 이력 (찾음, 대체한 사건, 보고함·보고 불필요), 오래된 것부터."""
    from .. import disclosures as ds
    e = _disclosure_event(c, p)
    rows = [(e.detected_at, "찾음" if not e.supersedes_id else f"다시 찾음 ({ds.event_no(e.supersedes_id)} 대체)",
             e.detected_by, f"{e.title}, 보고 기한 {e.due_date}")]
    for _, status, filed_on, dart_no, note, by, at in ds.filings(c.conn, e.event_id):
        memo = f"DART {dart_no}, 제출일 {filed_on}" if status == "FILED" else ""
        rows.append((at, ds.FILING_TEXT[status], by, " · ".join(x for x in (memo, note) if x)))
    return TxResult({"main": Dataset(("at", "action", "actor", "memo"), tuple(rows))}, {})


def _disclosure_rules(c: TxContext, p) -> TxResult:
    """STP-5400 기준선: 오늘 적용 중인 행. 계산 방식 이름은 공통코드 DISCLOSE_METHOD에서."""
    from .. import codes, disclosures as ds
    method = {k: n for k, n, _, _ in codes.list_codes(c.conn, "DISCLOSE_METHOD")}
    rows = []
    for r in ds.rules_on(c.conn, c.today, in_use_only=False):
        dues = ds.dues_on(c.conn, r.code, c.today)
        due = ", ".join(f"{ds.PURPOSE_TEXT[k]} {d.text}" for k, d in sorted(dues.items(), key=lambda kv: kv[0] != "ANY"))
        rows.append((r.code, r.name, ds.fmt_pct(r.threshold) + "%", "" if r.step is None else ds.fmt_pct(r.step) + "%p",
                     method.get(r.method, r.method), due, "사용" if r.in_use else "사용 안 함", r.effective_from, r.basis,
                     r.reason, r.set_by, r.method, ds.fmt_pct(r.threshold), "" if r.step is None else ds.fmt_pct(r.step)))
    return TxResult({"main": Dataset(("rule_code", "name", "threshold_text", "step_text", "method_name", "dues",
                                      "in_use", "effective_from", "basis", "reason", "set_by", "method",
                                      "threshold_pct", "step_pct"), tuple(rows))},
                    {"rule_lock": _guide_lock(c), "day": str(c.today)})


def _since_state(c: TxContext, since, current: bool) -> str:
    return "적용 중" if current else ("예정" if since > c.today else "지난 행")


def _disclosure_rule_history(c: TxContext, p) -> TxResult:
    """STP-5400 기준선 오른쪽: 기준선 이력 (적용시작일이 늦은 행부터)."""
    from .. import disclosures as ds
    code = p.get("rule_code") or ""
    hist = ds.rule_history(c.conn, code) if code else []
    now = next((h[0] for h in hist if h[1] <= c.today), None)
    rows = tuple((i, since, name, ds.fmt_pct(t) + "%", "" if st is None else ds.fmt_pct(st) + "%p",
                  "사용" if use else "사용 안 함", _since_state(c, since, i == now), basis, reason, by, at)
                 for i, since, name, t, st, basis, use, reason, by, at in hist)
    return TxResult({"main": Dataset(("id", "effective_from", "name", "threshold_text", "step_text", "in_use", "state",
                                      "basis", "reason", "set_by", "created_at"), rows)}, {"rule_lock": _guide_lock(c)})


def _disclosure_dues(c: TxContext, p) -> TxResult:
    """STP-5400 기준선 오른쪽: 보유 목적별 기한 이력."""
    from .. import disclosures as ds
    code = p.get("rule_code") or ""
    hist = ds.due_history(c.conn, code) if code else []
    now = {d.id for d in ds.dues_on(c.conn, code, c.today).values()} if code else set()
    rows = tuple((code, purpose, ds.PURPOSE_TEXT[purpose], ds.due_text(kind, n), since, _since_state(c, since, i in now),
                  reason, by, at, kind, n)
                 for i, purpose, since, kind, n, reason, by, at in hist)
    return TxResult({"main": Dataset(("rule_code", "purpose", "purpose_name", "due_text", "effective_from", "state",
                                      "reason", "set_by", "created_at", "due_kind", "due_n"), rows)},
                    {"rule_lock": _guide_lock(c)})


def _hold_purposes(c: TxContext, p) -> TxResult:
    """STP-5400 보유 목적: 법인(·종목)마다 오늘 행. 행이 없는 법인은 목적 미지정(가장 짧은 기한)."""
    from .. import disclosures as ds
    rows = [(comp, sym or "", ds.PURPOSE_TEXT[purpose], since, reason, by, purpose)
            for comp, sym, purpose, since, reason, by in ds.purposes_on(c.conn, c.today)]
    named = {r[0] for r in rows}
    rows += [(comp, "", "정하지 않음 (가장 짧은 기한)", None, "", "", "")
             for (comp,) in c.conn.execute("select company_id from companies order by company_id") if comp not in named]
    rows.sort(key=lambda r: (r[0], r[1]))
    return TxResult({"main": Dataset(("company_id", "symbol", "purpose_name", "effective_from", "reason", "set_by",
                                      "purpose"), tuple(rows))}, {})


def _related_holdings(c: TxContext, p) -> TxResult:
    """STP-5400 특별관계자 보유: 관계자마다 오늘 행 (0주 행은 빼요)."""
    from .. import disclosures as ds
    names = dict(c.conn.execute("select symbol, name from instruments").fetchall())
    rows = tuple((comp, sym, names.get(sym, sym), "STOCK", holder, qty, since, reason, by)
                 for comp, sym, holder, qty, since, reason, by in ds.related_rows(c.conn, c.today) if qty)
    return TxResult({"main": Dataset(("company_id", "symbol", "instrument_name", "asset_type", "holder", "qty",
                                      "effective_from", "reason", "set_by"), rows)}, {})


# ---------- 전략 운용 (STP-8100 전략, STP-8300 오늘의 신호, R-128) ----------

def _strategies(c: TxContext, p) -> TxResult:
    """STP-8100 왼쪽: 이 계좌의 전략. 상태는 운용 중인 버전, 없으면 가장 새 버전의 상태예요."""
    from .. import strategy_ops as so
    rows = []
    for s in so.load(c.conn, account_id=c.account_id):
        act, last = s.active, s.latest
        shown = act or last
        rows.append((s.strategy_id, s.name, so.STATUSES[s.status], f"v{act.version}" if act else "",
                     so.KINDS[shown.kind] if shown else "", ", ".join(s.waiting), len(s.versions), s.created_by,
                     s.created_at))
    return TxResult({"main": Dataset(("strategy_id", "name", "state", "active_version", "kind_name", "waiting",
                                      "versions", "created_by", "created_at"), tuple(rows))},
                    {"rights": _strategy_rights(c)})


def _strategy_rights(c: TxContext) -> str:
    """버튼 잠금 사유: 이 계좌의 주문 작성 권한이 없으면 전략을 만들거나 버전을 쌓지 못해요."""
    from .. import approval
    user = approval.actor()
    return "" if "ORDER_WRITE" in approval.rights_of(c.conn, user, c.account_id, c.today) \
        else f"{user}에게 이 계좌의 주문 작성 권한이 없어요"


def _strategy_of(c: TxContext, p):
    from .. import strategy_ops as so
    sid = (p.get("strategy_id") or "").strip().upper()
    found = so.load(c.conn, account_id=c.account_id, strategy_id=sid) if sid else []
    return found[0] if found else None


def _strategy_versions(c: TxContext, p) -> TxResult:
    """STP-8100 오른쪽: 고른 전략의 버전 (새 것부터)."""
    from .. import strategy_ops as so
    s = _strategy_of(c, p)
    rows = tuple((v.strategy_id, v.version, f"v{v.version}", so.STATUSES[v.status], so.KINDS[v.kind], v.source_text,
                  v.short_hash, v.note, v.written_by, v.written_at, v.approved_by or "", v.approved_at)
                 for v in reversed(s.versions if s else ()))
    return TxResult({"main": Dataset(("strategy_id", "version", "version_text", "state", "kind_name", "source_text",
                                      "hash_text", "note", "written_by", "written_at", "approved_by", "approved_at"),
                                     rows)})


def _strategy_rules(c: TxContext, p) -> TxResult:
    """STP-8100 오른쪽: 운용 중인 버전(없으면 가장 새 버전)의 명세를 규칙 표로."""
    from .. import strategy_ops as so
    s = _strategy_of(c, p)
    v = (s.active or s.latest) if s else None
    if v is None:
        return TxResult({"main": Dataset(("block", "item", "value"), ())}, {"version": "", "hash": ""})
    return TxResult({"main": Dataset(("block", "item", "value"), tuple(so.rules(v.spec)))},
                    {"version": f"v{v.version} {so.STATUSES[v.status]}", "hash": v.short_hash})


def _strategy_events(c: TxContext, p) -> TxResult:
    """STP-8100 오른쪽: 고른 전략의 승인 이력 (새 것부터)."""
    from .. import strategy_ops as so
    s = _strategy_of(c, p)
    rows = tuple((f"v{no}", so.EVENTS[action], reason, by, at)
                 for _, no, action, reason, by, at in reversed(so.events(c.conn, s.strategy_id) if s else []))
    return TxResult({"main": Dataset(("version_text", "action_name", "reason", "acted_by", "acted_at"), rows)})


def _signals_now(c: TxContext):
    from .. import strategy_ops as so
    from ..basket import load_portfolio
    now = c.moment()
    pf = load_portfolio(c.books, c.conn, c.today, now)
    return so.signals(c.books, pf, c.today, c.calendar, now), pf


def _signal_state(sig) -> str:
    if sig.problem:
        return "계산 못 함"
    if sig.requested:
        return "요청함"
    return "신호 있음" if sig.orders else "신호 없음"


def _signals(c: TxContext, p) -> TxResult:
    """STP-8300 왼쪽: 운용 중인 전략마다 오늘 신호. 계산만 하고 쓰지 않아요."""
    from .. import strategy_ops as so
    found, pf = _signals_now(c)
    rows = tuple((g.strategy.strategy_id, g.strategy.name, f"v{g.version.version}", so.KINDS[g.version.kind],
                  _signal_state(g), g.summary, len(g.orders), g.check or "", g.requested, g.can_request)
                 for g in found)
    intraday = bool(found) and found[0].intraday
    nxt = c.calendar.add_business_days(c.today, 1)
    return TxResult({"main": Dataset(("strategy_id", "name", "version_text", "kind_name", "state", "summary", "lines",
                                      "check", "requested", "can_request"), rows)},
                    {"day": str(c.today), "next": str(nxt), "basis": pf.price_basis or "가격 없음",
                     "total": f"{pf.total_assets:,}",
                     "verdict": "장중이에요. 결재 요청은 장 마감(15:30) 뒤에" if intraday else
                     (f"신호 {sum(1 for g in found if g.orders)}개" if found else "운용 중인 전략 없음")})


def _signal_of(c: TxContext, p, with_portfolio: bool = False):
    sid = (p.get("strategy_id") or "").strip().upper()
    found, pf = _signals_now(c)
    g = next((g for g in found if g.strategy.strategy_id == sid), None)
    return (g, pf) if with_portfolio else g


def _signal_lines(c: TxContext, p) -> TxResult:
    """STP-8300 오른쪽: 고른 전략의 주문안 (매도 먼저, 낼 수 없는 줄은 비고와 함께)."""
    g, pf = _signal_of(c, p, with_portfolio=True)
    kind = {s: i.asset_type.value for s, i in pf.instruments.items()}
    rows = tuple((ln.symbol, ln.name, kind.get(ln.symbol, ""), ln.side or "", ln.qty, ln.price, ln.order_value, ln.held,
                  None if ln.weight is None else float(ln.weight), None if ln.target is None else float(ln.target),
                  None if ln.after is None else float(ln.after), ln.note) for ln in (g.lines if g else ()))
    return TxResult({"main": Dataset(("symbol", "instrument_name", "asset_type", "side", "qty", "price", "order_value",
                                      "held", "weight", "target", "after", "note"), rows)},
                    {"problem": (g.problem or None) if g else None})


def _signal_inputs(c: TxContext, p) -> TxResult:
    """STP-8300 오른쪽: 고른 전략 신호의 근거 (결재 요청 때 전략 주문에 그대로 남는 값)."""
    from .. import strategy_ops as so
    g = _signal_of(c, p)
    if g is None:
        return TxResult({"main": Dataset(("item", "value"), ())})
    i = g.inputs
    rows = [("명세 해시", f"{g.version.spec_hash[:12]}… (v{g.version.version})"),
            ("신호일", i.get("signal_date", "")),
            ("주문일", str(c.calendar.add_business_days(c.today, 1)) + " 시가 (시장가)"),
            ("계산 기준", i.get("price_basis") or "가격 없음"),
            ("총자산", f"{i.get('total_assets', 0):,}"),
            ("결제 후 예수금", f"{i.get('projected_cash', 0):,}"),
            ("주문가능금액", f"{i.get('available_cash', 0):,}"),
            ("투자 지침", i.get("guide") or "없음")]
    if "cap_pct" in i:
        rows += [("한도", f"{i['cap_pct']}% ({i['cap_source']})"), ("목표 비중", f"{i['target_pct']}%")]
    pair = i.get("pair")
    if pair:            # 페어 전환 (R-166): 종가 이력과 괴리
        rows.append(("종가 이력", f"{pair.get('from') or '-'} ~ {pair.get('to') or '-'} ({pair.get('days', 0)}일, "
                                  f"평균 기간 {pair.get('lookback_days')}영업일)"))
        if pair.get("gap_pct") is not None:
            rows += [("종가 비율", f"{pair['symbol_a']}÷{pair['symbol_b']} = {pair['ratio']} (평균 {pair['mean']})"),
                     ("괴리", f"{pair['gap_pct']}%"), ("판단", pair.get("decision", ""))]
    for sym, x in i.get("symbols", {}).items():
        rows.append((f"{sym} 종가·보유", f"{(x.get('price') or 0):,} × {x.get('held', 0):,}주 = 비중 {x.get('weight')}%"))
    rows += [(f"규칙 {block}", f"{item}: {value}") for block, item, value in so.rules(g.version.spec)
             if block in ("조건", "동작")]
    return TxResult({"main": Dataset(("item", "value"), tuple(rows))})


def _strategy_orders(c: TxContext, p) -> TxResult:
    """STP-8300 전략 주문 탭: 전략 신호로 올린 결재 요청과 그 상태 (새 것부터)."""
    from .. import approval
    from .. import strategy_ops as so
    from ..numbering import request_number
    names = {s.strategy_id: s.name for s in so.load(c.conn, account_id=c.account_id)}
    rows = tuple((f"{td:%Y%m%d}-{no}", td, request_number(no), sid, names.get(sid, sid), f"v{ver}", sd,
                  approval.STATUSES.get(status, status), n, f"{digest[:4]}…{digest[-2:]}", at)
                 for td, no, sid, ver, digest, sd, status, n, _, at in so.orders(c.conn, account_id=c.account_id))
    return TxResult({"main": Dataset(("request_key", "trade_date", "request_text", "strategy_id", "name",
                                      "version_text", "signal_date", "status", "lines", "hash_text", "created_at"),
                                     rows)})


# ---------- AI 지원 (R-129~R-132): 9100 작업함 · 9200 도구·블록 · 9300 AI 통제 · 9310 호출 기록 · 9400 AI 운영 ·
#            8200 실험실. 모두 읽기만 해요. 처리는 actions.py가 같은 모듈 함수를 불러요 ----------
AI_WRAP = 90        # 결과·보낸 내용의 긴 글은 이 길이로 끊어 줄마다 한 행 (칸 안에서 줄바꿈하지 않아요)
SEOUL = dt.timezone(dt.timedelta(hours=9))   # 글 안의 시각도 화면(stpui.js)처럼 서울 시각. 서머타임이 없어 고정 오프셋


def coded(mapping: dict, name: str | None) -> str | None:
    """화면 선택 상자의 한글 이름 → 코드. 비면 None(전체). 코드를 그대로 넣어도 돼요."""
    name = (name or "").strip()
    if not name:
        return None
    return {v: k for k, v in mapping.items()}.get(name, name)


def _ai_period(c: TxContext, p) -> tuple[dt.date, dt.date]:
    start, end = p.get("date_from") or c.today, p.get("date_to") or c.today
    if end < start:
        raise TxError("조회기간 끝이 시작보다 앞이에요")
    return start, end


def _wrapped(text: str) -> list[str]:
    import textwrap
    out = []
    for line in (text or "").splitlines():
        line = " ".join(line.split())
        if line:
            out += textwrap.wrap(line, AI_WRAP) or [line]
    return out


def _lines(item: str, text: str) -> list[tuple[str, str]]:
    """긴 글 하나를 (항목, 한 줄) 행들로: 항목은 첫 줄에만."""
    return [(item if i == 0 else "", line) for i, line in enumerate(_wrapped(text))]


def _ai_viewer(c: TxContext):
    """(사용자, 모든 계좌 권한, 계좌 → 그 계좌에 권한이 있나)."""
    from .. import approval
    user = approval.actor()
    every = set(approval.rights_of(c.conn, user, None, c.today))
    seen: dict[str, bool] = {}

    def can(account_id: str | None) -> bool:
        if not account_id:
            return False
        if account_id not in seen:
            seen[account_id] = bool(approval.rights_of(c.conn, user, account_id, c.today))
        return seen[account_id]
    return user, every, can


def _seen(c: TxContext, rows, requester, account):
    """작업함·호출 기록에 보이는 행: 권한 관리·AI 운영 권한자는 모두, 아니면 내가 맡긴 일과 권한이 있는 계좌의 일."""
    user, every, can = _ai_viewer(c)
    if every & {"RIGHTS_ADMIN", "AI_ADMIN"}:
        return list(rows)
    return [r for r in rows if requester(r) == user or can(account(r))]


JOB_COLS = ("job_date", "job_no", "job_text", "kind_name", "status", "account_id", "strategy_id", "prompt", "message",
            "model", "calls", "cost_won", "verdict", "requested_by", "requested_at", "parent_text", "can_answer",
            "can_cancel", "can_review")


def _job_rows(c: TxContext, found) -> tuple:
    from .. import ai_ops
    user, every, _ = _ai_viewer(c)
    answered = set(c.conn.execute("select parent_date, parent_no from ai_jobs where parent_no is not null").fetchall())
    rows = []
    for j in found:
        rows.append((j.job_date, j.job_no, j.label, ai_ops.KINDS[j.kind], ai_ops.STATUSES[j.status], j.account_id or "",
                     j.strategy_id or "", " ".join(j.prompt.split()), " ".join(j.message.split()), j.model or "",
                     j.calls, j.cost_won, ai_ops.REVIEWS.get(j.verdict or "", ""), j.requested_by, j.requested_at,
                     j.parent_label,
                     j.status == "QUESTION" and j.kind != "DEV" and j.requested_by == user
                     and (j.job_date, j.job_no) not in answered,
                     j.status == "QUEUED" and (j.requested_by == user or "RIGHTS_ADMIN" in every),
                     j.kind in ai_ops.REVIEWABLE and j.status == "DONE"))
    return tuple(rows)


def _ai_jobs(c: TxContext, p) -> TxResult:
    """STP-9100 왼쪽: 맡긴 일, 새 것부터. 조회기간은 요청일이에요."""
    from .. import ai_ops
    start, end = _ai_period(c, p)
    found = ai_ops.jobs(c.conn, day_from=start, day_to=end, kind=coded(ai_ops.KINDS, p.get("kind")),
                        status=coded(ai_ops.STATUSES, p.get("status")))
    found = _seen(c, found, lambda j: j.requested_by, lambda j: j.account_id)
    queued = sum(1 for j in ai_ops.jobs(c.conn, status="QUEUED"))
    return TxResult({"main": Dataset(JOB_COLS, _job_rows(c, found))},
                    {"queue": f"{queued}건" if queued else None, "workers": _alive_text(c)})


def _alive_text(c: TxContext) -> str:
    from .. import ai_ops
    alive = [w for w in ai_ops.workers(c.conn) if w[5]]
    return f"{len(alive)}개 떠 있음" if alive else "떠 있지 않음 (ai worker)"


def _job_of(c: TxContext, p):
    from .. import ai_ops
    if not p.get("job_date") or not p.get("job_no"):
        return None
    j = ai_ops.get_job(c.conn, p["job_date"], int(p["job_no"]))
    return j if _seen(c, [j], lambda x: x.requested_by, lambda x: x.account_id) else None


DOC_COLS = ("who", "head", "text", "sheets", "links")
TABLE_PREVIEW = 10      # 문서에 보이는 붙인 표의 줄 수 (나머지는 엑셀로)


def _doc_rows(rows) -> tuple:
    """문서 보기 행을 DOC_COLS 길이로 (붙인 표·바로가기가 없는 글은 빈칸)."""
    return tuple(tuple(r) + (None,) * (len(DOC_COLS) - len(r)) for r in rows)


def _cell(v) -> str:
    """마크다운 표 칸: 한 줄로, 칸을 가르는 | 는 전각으로."""
    return " ".join(str("" if v is None else v).split()).replace("|", "｜")


def _at(t) -> str:
    return f"{t.astimezone(SEOUL):%m-%d %H:%M}" if t else ""


def _job_facts(c: TxContext, j) -> list[str]:
    """이 작업의 결과를 마크다운 줄로 (시스템 글): 상태, 명세·대응표·블록, 주문안, 회귀 시험."""
    from .. import ai_ops
    from .. import strategy_ops as so
    r = j.result or {}
    told = j.status == "DONE" and j.kind == "ASK" and r.get("text")   # 요약은 AI 답과 같아요
    out = [f"**상태** {ai_ops.STATUSES[j.status]}" + (f" · {' '.join(j.message.split())}" if j.message and not told else "")]
    if r.get("spec"):
        out += ["", f"**명세** {so.KINDS.get(r['spec'].get('kind'), r['spec'].get('kind'))}"
                + (f" · 해시 `{r['spec_hash'][:4]}…{r['spec_hash'][-2:]}`" if r.get("spec_hash") else ""), "",
                "| 블록 | 항목 | 값 |", "|---|---|---|"]
        out += [f"| {_cell(block)} | {_cell(item)} | {_cell(value)} |" for block, item, value in so.rules(r["spec"])]
        out.append("")
    if r.get("version"):
        out.append(f"**저장한 버전** {j.strategy_id} v{r['version']} (작성 중, 승인 요청은 운용역이 STP-8100에서)")
    if r.get("mapping"):
        out += ["", "**대응표** (원문 조각 → 명세 항목)", "", "| 원문 | 항목 | 값 |", "|---|---|---|"]
        out += [f"| “{_cell(m.get('quote'))}” | {_cell(m.get('field'))} | {_cell(m.get('value'))} |"
                for m in r["mapping"]]
        out.append("")
    if r.get("missing"):
        out += ["", "**없는 블록** (지어내지 않고 돌려보냈어요)", ""]
        out += [f"- `{b.get('block_code')}` ({b.get('block_kind')}): “{' '.join(str(b.get('quote', '')).split())}”"
                for b in r["missing"]]
        out.append("")
    if r.get("requests"):
        out.append(f"**블록 요청** {', '.join(r['requests'])} (STP-9200 블록 요청서)")
    if r.get("plan"):
        out.append(f"**주문안** {so.plan_text(r['plan'], _master_names(c, so.plan_symbols(r['plan'])))}")
        if r.get("summary"):
            out.append(f"**요약** {' '.join(r['summary'].split())}")
        out.append(f"수량·주문 뒤 비중·묶음 검증은 주문안 표가 계좌 {j.account_id}의 지금 모습으로 다시 계산해요. "
                   "'주문 줄로 보내기'로 STP-1210에 넘겨 결재 요청해요 (AI는 주문을 내지 않아요).")
    if r.get("reason"):
        out.append(f"**옮기지 못한 까닭** {' '.join(r['reason'].split())}")
    if r.get("interpretation"):
        from .. import dev
        no = dev.job_request(c.conn, j.job_date, j.job_no)
        out.append(f"**해석서** {dev.label(no) if no else ''} — 개발 관리(STP-9510)의 ✦ AI 해석 탭에서 다섯 절"
                   "(요구 요약·근거·대안·영향·확인 질문)로 봐요. AI는 코드를 고치지 않아요.")
    if r.get("note"):
        out.append(f"**AI 메모** {' '.join(r['note'].split())}")
    for t in r.get("tables") or []:
        out += _table_lines(t)
    if j.kind == "CHECK" and "same" in r:
        out += ["", f"**같음** {r['same']}개 전략", ""]
        out += [f"- 다름: {d['strategy']} v{d['version']} 승인 `{d['approved_hash']}` → 다시 번역 "
                f"`{d.get('got_hash') or d.get('got')}`" for d in r.get("different") or []]
        out += [f"- 건너뜀: {x['strategy']} v{x['version']} ({x['why']})" for x in r.get("skipped") or []]
    while out and out[-1] == "":
        out.pop()
    return out


def _num_text(v, as_: str = "number") -> str:
    """붙인 표의 숫자 칸을 문서에 보일 때: 천 단위 쉼표, 비율은 % (엑셀에는 숫자 그대로 들어가요)."""
    from decimal import Decimal, InvalidOperation
    try:
        d = Decimal(str(v))
    except (InvalidOperation, ValueError):
        return str(v)
    if as_ == "percent":
        return f"{d * 100:,.2f}%"
    return f"{d:,.0f}" if d == d.to_integral_value() else f"{d:,.2f}" if abs(d) >= 1 else f"{d:,}"


def _table_lines(t: dict) -> list[str]:
    """AI가 붙인 표 (attach_table): 출처와 앞 몇 줄. 숫자는 원장 조회 결과 그대로이고 엑셀로 전부 받아요."""
    cols, rows = t["columns"], t["rows"]
    out = ["", f"**표** {t['title']} · {len(rows):,}행 · 출처 {t.get('screen') or ''} (`{t['tool']}`)"
           + (f" · 기준일 {t['as_of']}" if t.get("as_of") else "")
           + (f" · {' '.join(t['note'].split())}" if t.get("note") else ""), "",
           "| " + " | ".join(_cell(c["label"]) for c in cols) + " |",
           "|" + "|".join("---:" if c.get("number") else "---" for c in cols) + "|"]
    out += ["| " + " | ".join(_cell("" if v is None else _num_text(v, c.get("as") or "number") if c.get("number") else v)
                              for c, v in zip(cols, row)) + " |" for row in rows[:TABLE_PREVIEW]]
    if len(rows) > TABLE_PREVIEW:
        out += ["", f"앞 {TABLE_PREVIEW}행만 보여요. 나머지 {len(rows) - TABLE_PREVIEW:,}행은 내보내기의 엑셀로 받아요."]
    out.append("")
    return out


def _sheets(j) -> list[dict] | None:
    """엑셀 내보내기용: 붙인 표마다 시트 하나 (머리, 숫자 칸, 행). 숫자는 도구 결과 그대로 (AI가 옮겨 적지 않음)."""
    tables = (j.result or {}).get("tables") or []
    return [{"name": t["title"], "note": " · ".join(x for x in (f"기준일 {t['as_of']}" if t.get("as_of") else "",
                                                                  t.get("note") or "") if x),
             "source": f"{t.get('screen') or ''} {t['tool']}".strip(),
             "head": [c["label"] for c in t["columns"]], "number": [bool(c.get("number")) for c in t["columns"]],
             "percent": [c.get("as") == "percent" for c in t["columns"]], "rows": t["rows"]} for t in tables] or None


def job_doc(c: TxContext, j) -> list[tuple]:
    """작업 하나를 문서로 (12/10 사용자: 결과는 표가 아니라 LLM이 답하듯 줄글로): (누가, 머리, 글).
    앞 작업부터 이어진 요청·AI 질문·운용역 답, 이 작업의 AI 답, 결과(시스템 글), 검토."""
    from .. import ai_ops
    out: list[tuple[str, str, str]] = []
    for i, x in enumerate(ai_ops.chain(c.conn, j)):
        out.append(("person", f"{x.label} {'요청' if i == 0 else '답'} · {x.requested_by} · {_at(x.requested_at)}",
                    x.prompt))
        if x is not j and x.status == "QUESTION":
            qs = x.result.get("questions") or [x.message]
            out.append(("ai", f"{x.label} AI 질문", "확인할 것이 있어요.\n\n" + "\n".join(f"- {q}" for q in qs)))
    r = j.result or {}
    head = "AI" + (f" · {j.model}" if j.model else "")
    if j.status in ("QUEUED", "RUNNING"):   # 12/10 사용자 "AI 관련 트랜지션은 AI 친화적 UI": 답 자리에 생각 중 표시
        out.append(("think" if j.status == "RUNNING" else "wait", *_job_wait(c, j)))
        return out
    if j.status == "QUESTION":
        qs = r.get("questions") or [j.message]
        qs = (r.get("interpretation") or {}).get("questions") or qs
        tail = ("개발 관리(STP-9510)에서 답을 증적이나 요청에 넣어 'AI 해석'으로 다시 맡겨요." if j.kind == "DEV"
                else "'답 달기'로 알려 주시면 이어서 할게요.")
        out.append(("ai", f"{head} · 질문", (r.get("text") or "확인할 것이 있어요.") + "\n\n"
                    + "\n".join(f"- {q}" for q in qs) + f"\n\n{tail}"))
    elif r.get("text"):
        out.append(("ai", head, r["text"]))
    out.append(("system", "결과", "\n".join(_job_facts(c, j)), _sheets(j), _job_links(j)))
    reviews = ai_ops.reviews(c.conn, j.job_date, j.job_no)
    if reviews:
        out.append(("system", "검토", "\n".join(f"- **{ai_ops.REVIEWS[v]}** · {by} · {_at(at)}" + (f" · {note}" if note else "")
                                                for v, note, by, at in reviews)))
    return out


def _job_links(j) -> list[dict] | None:
    """결과 아래 바로가기 (12/21 사용자): AI 작업함은 맡기고 받는 곳이고 효력이 생기는 일은 업무 화면에서 해요.
    번역이 버전을 저장했거나 블록 대기로 멈췄으면 그 전략(STP-8100, 그 행을 고른 채로)으로 가서 확인·승인 요청해요."""
    r = j.result or {}
    if j.kind != "TRANSLATE" or not j.strategy_id or not (r.get("version") or r.get("requests")):
        return None
    what = f"v{r['version']} 확인·승인 요청" if r.get("version") else "블록 대기 보기"
    return [{"screen": "STP-8100", "label": f"전략 {j.strategy_id} {what}",
             "params": {"account": j.account_id, "row": j.strategy_id}}]


WAIT_DOING = {"ASK": "원장·대사·보유·지침을 읽기 도구로 찾아보며 답을 쓰고 있어요.",
              "ACTION": "계좌의 지금 모습을 읽고 주문안의 모양을 잡고 있어요. 주문은 내지 않아요.",
              "TRANSLATE": "전략 문장을 블록으로 나눠 명세 초안으로 옮기고 있어요.",
              "CHECK": "운용 중인 전략 원문을 시험할 모델로 다시 번역해 보고 있어요.",
              "DEV": "개발 요청서를 읽고 지금 소스·스펙·화면 정의를 찾아 읽으며 해석서를 쓰고 있어요. 코드는 고치지 않아요."}


def _job_wait(c: TxContext, j) -> tuple[str, str]:
    """답을 기다리는 동안의 (머리, 글): 차례를 기다리는지(앞에 몇 건, 작업자가 떠 있는지), 생각 중인지(무엇을, 언제부터)."""
    from .. import ai_ops
    tail = "화면은 기다리지 않아요. 답이 오면 이 자리에 저절로 나타나요."
    if j.status == "RUNNING":
        since = f" {_at(j.acted_at)[-5:]}에 시작했어요." if j.acted_at else ""
        return "AI · 생각 중", f"{WAIT_DOING.get(j.kind, '')}{since}\n\n{tail}"
    ahead = sum(1 for q in ai_ops.jobs(c.conn, status="QUEUED") if (q.job_date, q.job_no) < (j.job_date, j.job_no))
    alive = any(w[5] for w in ai_ops.workers(c.conn))
    first = f"앞에 기다리는 일이 {ahead:,}건 있어요." if ahead else "다음 차례예요."
    worker = ("AI 작업자가 집으면 바로 생각을 시작해요." if alive
              else "지금 떠 있는 AI 작업자가 없어요. `ai worker`가 켜지면 맡긴 순서대로 처리해요.")
    return "AI · 차례 기다림", f"{first} {worker}\n\n{tail}"


def _job_doc_result(c: TxContext, j) -> TxResult:
    from .. import ai_ops
    rows = job_doc(c, j) if j else []
    title = f"AI 작업 {j.job_date:%Y%m%d}-{j.label} {ai_ops.KINDS[j.kind]}" if j else None
    return TxResult({"main": Dataset(DOC_COLS, _doc_rows(rows))}, {"title": title})


QUICK_COLS = ("label", "kind", "status", "status_name", "message", "text", "links", "screen_id")


def _quick_answer(c: TxContext, p) -> TxResult:
    """간편 AI 패널 (R-165): 내가 맡긴 작업 하나의 지금 상태와 답, 화면 이동. 다른 사람의 작업은 보이지 않아요."""
    import json
    from .. import ai_ops, approval
    if not p.get("job_date") or not p.get("job_no"):
        raise TxError("LLM 요청번호가 필요해요")
    try:
        j = ai_ops.get_job(c.conn, p["job_date"], int(p["job_no"]))
    except ai_ops.AiError as e:
        raise TxError(str(e)) from None
    if j.requested_by != approval.actor():
        raise TxError("내가 맡긴 작업만 여기서 봐요")
    res = j.result or {}
    links = [x for x in res.get("links") or [] if isinstance(x, dict)]
    row = (f"{j.job_date:%Y%m%d}-{j.label}", j.kind, j.status, ai_ops.STATUSES.get(j.status, j.status), j.message,
           res.get("text") or "", json.dumps(links, ensure_ascii=False), j.screen_id)
    return TxResult({"main": Dataset(QUICK_COLS, (row,))})


def _ai_job_result(c: TxContext, p) -> TxResult:
    """STP-9100 오른쪽: 고른 작업을 문서로 (요청·질문·답, AI 답, 결과, 검토)."""
    return _job_doc_result(c, _job_of(c, p))


def _master_names(c: TxContext, symbols: list[str]) -> dict[str, str]:
    """종목 마스터의 가장 최근 이름 (없는 종목은 빠져요)."""
    return dict(c.conn.execute("select distinct on (symbol) symbol, name from instrument_master where symbol = any(%s)"
                               " order by symbol, valid_from desc, master_id desc", (list(symbols),)).fetchall())


PLAN_COLS = ("symbol", "instrument_name", "asset_type", "side", "qty", "price", "order_value", "held", "weight",
             "target", "after", "note", "line")


def _ai_job_plan(c: TxContext, p) -> TxResult:
    """STP-9100 오른쪽: 실행 요청의 주문안을 위쪽 계좌의 지금 모습으로 계산 (매도 먼저). AI가 낸 것은 주문안의 모양
    (비중 명세나 종목·방향·수량)뿐이고, 수량·비중·묶음 검증은 여기서 결정론으로 계산해요. 쓰지 않아요."""
    from .. import strategy_ops as so
    from ..basket import load_portfolio
    j = _job_of(c, p)
    plan = (j.result or {}).get("plan") if j and j.kind == "ACTION" else None
    empty = TxResult({"main": Dataset(PLAN_COLS, ())}, {"problem": None, "check": None, "basis": None})
    if not plan:
        return empty
    if j.account_id != c.account_id:
        return TxResult({"main": Dataset(PLAN_COLS, ())},
                        {"problem": f"계좌 {j.account_id}의 일이에요. 위쪽 계좌를 바꿔요", "check": None, "basis": None})
    now = c.moment()
    pf = load_portfolio(c.books, c.conn, c.today, now)
    names = _master_names(c, so.plan_symbols(plan)) | {s: i.name for s, i in pf.instruments.items()}
    lines, inputs, problem = so.plan_lines(plan, pf, names)
    check = "" if problem else so.preview_check(c.books, pf, lines, c.today)
    kind = {s: i.asset_type.value for s, i in pf.instruments.items()}
    rows = tuple((ln.symbol, ln.name, kind.get(ln.symbol, ""), ln.side or "", ln.qty, ln.price, ln.order_value, ln.held,
                  None if ln.weight is None else float(ln.weight), None if ln.target is None else float(ln.target),
                  None if ln.after is None else float(ln.after), ln.note,
                  f"{ln.symbol}:{ln.side}:{ln.qty}::BK" if ln.side and ln.qty else None) for ln in lines)
    return TxResult({"main": Dataset(PLAN_COLS, rows)},
                    {"problem": problem or None, "check": check or None,
                     "basis": inputs.get("price_basis") or None})


CALL_COLS = ("call_id", "job_date", "job_text", "kind_name", "account_id", "requested_by", "model", "effort_name",
             "rounds", "tool_count", "masked", "input_tokens", "output_tokens", "cache_read_tokens", "cost_usd",
             "cost_won", "elapsed_ms", "outcome", "error", "worker_id", "called_at")


def _call_rows(found) -> tuple:
    from .. import ai_ops
    return tuple((cid, jd, ai_ops.job_label(no), ai_ops.KINDS[kind], acct or "", by, model,
                  ai_ops.EFFORTS.get(effort, effort), rounds, len(tools or []), masked, i, o, cache, usd, won, ms,
                  ai_ops.OUTCOMES[outcome], " ".join((error or "").split()), worker, at)
                 for cid, jd, no, kind, acct, by, model, _, effort, rounds, tools, masked, i, o, cache, usd, won, ms,
                 outcome, error, worker, at, _ in found)


def _ai_job_calls(c: TxContext, p) -> TxResult:
    """STP-9100 오른쪽: 고른 작업의 모델 호출."""
    from .. import ai_ops
    j = _job_of(c, p)
    found = ai_ops.calls(c.conn, job=(j.job_date, j.job_no)) if j else []
    return TxResult({"main": Dataset(CALL_COLS, _call_rows(found))})


def _ai_calls(c: TxContext, p) -> TxResult:
    """STP-9310 왼쪽: 모델 호출 기록, 새 것부터. 조회기간은 작업 요청일이에요."""
    from .. import ai_ops
    start, end = _ai_period(c, p)
    found = ai_ops.calls(c.conn, day_from=start, day_to=end, outcome=coded(ai_ops.OUTCOMES, p.get("outcome")))
    kind = coded(ai_ops.KINDS, p.get("kind"))
    found = [r for r in found if not kind or r[3] == kind]
    found = _seen(c, found, lambda r: r[5], lambda r: r[4])
    return TxResult({"main": Dataset(CALL_COLS, _call_rows(found))})


def _call_of(c: TxContext, p):
    from .. import ai_ops
    if not p.get("call_id"):
        return None
    row = c.conn.execute("select job_date, job_no from ai_calls where id = %s", (int(p["call_id"]),)).fetchone()
    if row is None:
        return None
    found = _seen(c, ai_ops.calls(c.conn, job=row), lambda r: r[5], lambda r: r[4])
    return next((r for r in found if r[0] == int(p["call_id"])), None)


def _ai_call_sent(c: TxContext, p) -> TxResult:
    """STP-9310 오른쪽: 그 호출에 밖으로 보낸 내용 (마스킹한 뒤의 글). 시스템 프롬프트는 이름만 남겨요."""
    import json
    call = _call_of(c, p)
    rows: list[tuple] = []
    if call:
        sent = call[-1] or {}
        head = [("보낸 곳", sent.get("provider", "")), ("프롬프트", sent.get("system", "")),
                ("출력 한도", f"{sent.get('max_tokens', ''):,} 토큰" if sent.get("max_tokens") else "")]
        if sent.get("strategy"):
            head.append(("회귀 시험 전략", sent["strategy"]))
        if sent.get("fallback_model"):
            head.append(("대체 모델", sent["fallback_model"]))
        if sent.get("trimmed"):
            head.append(("잘림", "길어서 가운데 일부를 빼고 남겼어요"))
        rows += [(k, v) for k, v in head if v]
        who = {"user": "보냄", "assistant": "AI", "tool": "도구 결과"}
        for t in sent.get("turns") or []:
            label = who.get(t.get("role"), t.get("role", ""))
            if t.get("role") == "tool":
                label = f"{label} {t.get('name', '')}" + (" (오류)" if t.get("error") else "")
                rows += _lines(f"{t.get('name', '')} 입력", json.dumps(t.get("input") or {}, ensure_ascii=False))
            rows += _lines(label, t.get("text", ""))
    return TxResult({"main": Dataset(("seq", "part", "text"), tuple((i, a, b) for i, (a, b) in enumerate(rows, 1)))})


def _ai_call_tools(c: TxContext, p) -> TxResult:
    """STP-9310 오른쪽: 그 호출에서 모델이 부른 도구."""
    call = _call_of(c, p)
    rows = tuple((n, *_tool_info(n)[:2]) for n in (call[10] if call else []) or [])
    return TxResult({"main": Dataset(("name", "title", "access"), rows)})


MCP_COLS = ("call_id", "called_at", "called_by", "client", "account_id", "tool", "tool_title", "rows_out", "masked",
            "elapsed_ms", "outcome", "error", "session_id")
MCP_SENT_LINES = 400     # 오른쪽 '내보낸 결과'에 펼치는 줄 수 상한 (넘으면 줄 수만 알려요)


def _mcp_seen(c: TxContext, found):
    """MCP 호출 중 보이는 것: 권한 관리·AI 운영 권한자는 모두, 아니면 내가 부른 호출과 권한이 있는 계좌의 호출."""
    return _seen(c, found, lambda r: r[3], lambda r: r[4])


def _mcp_calls(c: TxContext, p) -> TxResult:
    """STP-9310 MCP 탭 왼쪽: MCP 클라이언트의 도구 호출, 새 것부터. 조회기간은 호출일(서울)이에요."""
    from .. import mcp_guard
    start, end = _ai_period(c, p)
    found = mcp_guard.calls(c.conn, day_from=start, day_to=end, outcome=coded(mcp_guard.OUTCOMES, p.get("outcome")))
    rows = tuple((r[0], r[12], r[3], r[2], r[4] or "", r[5], _tool_info(r[5])[0], r[7], r[8], r[9],
                  mcp_guard.OUTCOMES[r[10]], " ".join((r[11] or "").split()), r[1]) for r in _mcp_seen(c, found))
    return TxResult({"main": Dataset(MCP_COLS, rows)})


def _mcp_sent_lines(text: str) -> list[tuple[str, str]]:
    """내보낸 결과를 읽기 좋게: 화면 조회 결과는 표마다 머리 한 줄과 행마다 한 줄, 목록은 항목마다 한 줄."""
    import json
    try:
        out = json.loads(text)
    except ValueError:
        return _lines("내보낸 결과", text)
    if not isinstance(out, dict):
        return _lines("내보낸 결과", text)

    def cell(v) -> str:
        return "" if v is None else v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str)
    rows: list[tuple[str, str]] = []
    for k, v in out.items():
        if k == "results" and isinstance(v, list):
            for r in v:
                if r.get("meta"):
                    rows.append((f"{r.get('tx') or r.get('screen', '')} 요약", cell(r["meta"])))
                for name, t in (r.get("data") or {}).items():
                    cols, got = t.get("columns") or [], t.get("rows") or []
                    count = f"{t.get('row_count', len(got)):,}행" + (f" 중 {len(got):,}행만" if t.get("truncated") else "")
                    rows.append((f"{r.get('tx') or r.get('screen', '')} {name}", f"{count} · " + " | ".join(cols)))
                    rows += [("", " | ".join(cell(row.get(c)) for c in cols)) for row in got if isinstance(row, dict)]
        elif isinstance(v, list):
            rows += [(k if i == 0 else "", cell(x)) for i, x in enumerate(v)] or [(k, "없음")]
        else:
            rows += _lines(k, cell(v))
    return rows


def _mcp_call_sent(c: TxContext, p) -> TxResult:
    """STP-9310 MCP 탭 오른쪽: 부른 입력과, 마스킹한 뒤 클라이언트에 넘긴 결과."""
    import json
    from .. import mcp_guard
    found = mcp_guard.calls(c.conn, call_id=int(p["call_id"])) if p.get("call_id") else []
    call = next(iter(_mcp_seen(c, found)), None)
    rows: list[tuple[str, str]] = []
    if call:
        rows += [(k, v) for k, v in (("도구", f"{_tool_info(call[5])[0]} ({call[5]})"), ("계좌", call[4] or ""),
                                      ("클라이언트", call[2]), ("세션", call[1])) if v]
        rows += _lines("입력", json.dumps(call[6] or {}, ensure_ascii=False))
        if call[11]:
            rows += _lines("까닭" if call[10] == "BLOCKED" else "오류", call[11])
        if call[13]:
            lines = _mcp_sent_lines(call[13])
            if len(lines) > MCP_SENT_LINES:
                lines = lines[:MCP_SENT_LINES] + [("", f"… {len(lines) - MCP_SENT_LINES:,}줄 더 있어요")]
            rows += lines
        elif call[10] != "OK":
            rows.append(("내보낸 결과", "없음 (밖으로 나간 것이 없어요)"))
    return TxResult({"main": Dataset(("seq", "part", "text"), tuple((i, a, b) for i, (a, b) in enumerate(rows, 1)))})


def _tool_info(name: str) -> tuple[str, str, str]:
    """(이름, 읽기·쓰기, 설명 첫 문장)."""
    from .. import agent_tools
    if name == "submit_translation":
        return "번역 결과 내기", "쓰기 (작성 중 초안만)", "AI 작업자만 써요. 맡긴 사람 이름의 '작성 중' 버전을 저장하고 승인은 다른 사람이 해요"
    if name == "submit_order_plan":
        return ("주문안 내기", "작업 결과만", "AI 작업자만 써요. 실행 요청의 주문안을 작업 결과에 남겨요. 주문·결재 요청은 만들지 않고, "
                "사람이 STP-1210으로 넘겨 결재 요청해요")
    if name == "open_screen":
        return ("화면 열어 주기", "읽기", "간편 AI만 써요. 답에 처리할 화면을 조회조건을 채워 최대 3개 붙이고, 처리는 사람이 그 화면에서 해요 (R-165)")
    if name in agent_tools.PLANNED:
        title, why = agent_tools.PLANNED[name]
        return title, "읽기", why
    if name == MCP_ONLY:
        return "내 계좌", "읽기", "부른 사람이 권한을 가진 계좌와 그 법인의 AI 설정. 다른 도구의 account_id에 넣을 ID예요"
    doc = " ".join((getattr(agent_tools.ReadTools, name, None).__doc__ or "").split())
    return agent_tools.TITLES.get(name, name), "읽기", doc.split(". ")[0][:200]


# ---------- STP-9200 도구·블록 (R-131) ----------

WORKER_TOOLS = {"submit_translation": ("TRANSLATE", "CHECK"), "submit_order_plan": ("ACTION",), "open_screen": ("QUICK",)}   # 작업자만 쓰는 도구와 그 작업
MCP_ONLY = "accounts"      # MCP 서버만 주는 도구: 부른 사람이 볼 수 있는 계좌 (작업자는 맡긴 일의 계좌만 봐요)

def _ai_tools(c: TxContext, p) -> TxResult:
    """MCP 읽기 서버와 AI 작업자가 쓰는 도구, 그리고 블록 요청을 기다리는 예정 도구."""
    from .. import agent_tools, ai_worker
    rows = []
    for name in (MCP_ONLY, *agent_tools.TOOL_NAMES, *WORKER_TOOLS, *agent_tools.PLANNED):
        title, access, note = _tool_info(name)
        planned = name in agent_tools.PLANNED
        kinds = sum(1 for k, names in ai_worker.READ_FOR.items() if name in names)
        if name in WORKER_TOOLS:
            kinds, where = len(WORKER_TOOLS[name]), "AI 작업자 전용"
        elif name == MCP_ONLY:
            where = "MCP 서버 전용"
        else:
            where = ("-" if planned else "MCP 서버 (DART 인터넷)" if name in agent_tools.OPEN_WORLD
                     else "MCP 서버 (첨부 폴더)" if name in agent_tools.LOCAL_FILES
                     else "MCP 서버·AI 작업자" if kinds else "MCP 서버")
        rows.append((name, title, "예정" if planned else "운영", access, where, kinds, note))
    return TxResult({"main": Dataset(("name", "title", "state", "access", "used_where", "kinds", "note"),
                                     tuple(rows))})


def _ai_tool_kinds(c: TxContext, p) -> TxResult:
    """고른 도구를 어느 작업에 주나 (작업 종류마다 Y/N)."""
    from .. import agent_tools, ai_ops, ai_worker
    name = p.get("name") or ""
    rows = [("MCP 읽기 서버 (Claude 데스크톱·Claude Code)", name in agent_tools.TOOL_NAMES or name == MCP_ONLY)]
    for kind, title in ai_ops.KINDS.items():
        given = name in ai_worker.READ_FOR[kind] or kind in WORKER_TOOLS.get(name, ())
        rows.append((f"AI 작업자 · {title}", given))
    return TxResult({"main": Dataset(("user", "given"), tuple(rows))})


def _ai_blocks(c: TxContext, p) -> TxResult:
    """블록 카탈로그: 전략 명세를 이루는 블록과 그 블록을 쓰는 버전·운용 중 전략 수."""
    from .. import blocks
    used = blocks.usage(c.conn)
    rows = tuple((b.code, blocks.KINDS[b.kind], b.name, b.spec, len(b.kinds), *used[b.code], b.note)
                 for b in blocks.CATALOG)
    return TxResult({"main": Dataset(("block_code", "kind_name", "name", "spec", "kinds", "versions", "active",
                                      "note"), rows)})


def _ai_block_users(c: TxContext, p) -> TxResult:
    """고른 블록을 쓰는 전략 (가장 새 버전 기준)."""
    from .. import blocks
    from .. import strategy_ops as so
    code = p.get("block_code") or ""
    rows = []
    for s in so.load(c.conn):
        v = s.active or s.latest
        if v and code in blocks.uses(v.spec):
            rows.append((s.strategy_id, s.name, s.account_id, f"v{v.version}", so.STATUSES[s.status]))
    return TxResult({"main": Dataset(("strategy_id", "name", "account_id", "version_text", "state"), tuple(rows))})


def _ai_admin_lock(c: TxContext) -> str:
    """AI 운영 권한(모든 계좌)이 없으면 모델·한도·블록 요청 처리 버튼이 잠겨요."""
    from .. import approval
    user = approval.actor()
    return "" if "AI_ADMIN" in approval.rights_of(c.conn, user, None, c.today) else f"{user}에게 AI 운영 권한이 없어요"


def _ai_rights_lock(c: TxContext) -> str:
    """법인 AI 설정·킬 스위치: 모든 계좌의 권한 관리 권한."""
    from .. import approval
    user = approval.actor()
    return "" if "RIGHTS_ADMIN" in approval.rights_of(c.conn, user, None, c.today) \
        else f"{user}에게 모든 계좌의 권한 관리 권한이 없어요"


def _block_requests(c: TxContext, p) -> TxResult:
    """블록 요청서: 기다리는 전략이 많은 것부터, 끝난 것은 뒤로."""
    from .. import blocks
    rows = tuple((r.request_id, r.block_code, blocks.KINDS[r.block_kind], r.summary, blocks.STATUSES[r.status],
                  r.strategies, r.links, " ".join(r.note.split()), r.created_by, r.created_at, r.acted_at)
                 for r in blocks.requests(c.conn, status=coded(blocks.STATUSES, p.get("status"))))
    return TxResult({"main": Dataset(("request_id", "block_code", "kind_name", "summary", "status", "strategies",
                                      "links", "note", "created_by", "created_at", "acted_at"), rows)},
                    {"lock": _ai_admin_lock(c)})


def _block_links(c: TxContext, p) -> TxResult:
    """고른 요청서에 모인 문장 (어느 전략·작업에서)."""
    from .. import ai_ops, blocks
    rows = tuple((sid or "", name or "", jd, ai_ops.job_label(no) if jd else "", " ".join(quote.split()),
                  by, at) for sid, name, jd, no, quote, by, at in blocks.links(c.conn, p.get("request_id") or ""))
    return TxResult({"main": Dataset(("strategy_id", "name", "job_date", "job_text", "quote", "linked_by", "linked_at"),
                                     rows)})


def _block_history(c: TxContext, p) -> TxResult:
    from .. import blocks
    rows = tuple((blocks.STATUSES[st], note, by, at) for st, note, by, at in blocks.history(c.conn, p.get("request_id") or ""))
    return TxResult({"main": Dataset(("status", "note", "acted_by", "acted_at"), rows)})


# ---------- STP-9300 AI 통제 (R-130, R-132: 권한 관리) ----------
SETTING_COLS = ("company_id", "alias", "state", "ai_enabled", "external_llm", "mask_accounts", "mask_names",
                "attach_files", "mandates_allowed", "reason", "set_by", "set_at")


def _ai_settings(c: TxContext, p) -> TxResult:
    """법인마다 지금 AI 설정. 행이 없으면 모두 꺼짐(마스킹은 켜짐)이에요."""
    from .. import ai_ops
    alias = dict(c.conn.execute("select company_id, alias from companies").fetchall())
    kill = ai_ops.kill_switch(c.conn)
    rows = tuple((s.company_id, alias.get(s.company_id, ""), "켜짐" if s.ai_enabled else "꺼짐", s.ai_enabled,
                  s.external_llm, s.mask_accounts, s.mask_names, s.attach_files, s.mandates_allowed, s.reason, s.set_by,
                  s.set_at) for s in ai_ops.company_settings(c.conn))
    return TxResult({"main": Dataset(SETTING_COLS, rows)},
                    {"lock": _ai_rights_lock(c), "kill": "멈춤 (모든 AI 호출·자동 실행)" if kill.active else None})


def _ai_setting_history(c: TxContext, p) -> TxResult:
    from .. import ai_ops
    cid = p.get("company_id") or ""
    alias = dict(c.conn.execute("select company_id, alias from companies").fetchall())
    rows = tuple((x, alias.get(x, ""), "켜짐" if on else "꺼짐", on, ext, ma, mn, af, md, reason, by, at)
                 for x, on, ext, ma, mn, af, md, reason, by, at in ai_ops.setting_history(c.conn, cid))
    return TxResult({"main": Dataset(SETTING_COLS, rows)})


def _ai_kill(c: TxContext, p) -> TxResult:
    """킬 스위치 이력. 켜면 모든 AI 호출과 위임 자동 실행이 멈추고 사람 업무는 그대로예요."""
    from .. import ai_ops
    now = ai_ops.kill_switch(c.conn)
    lock = _ai_rights_lock(c)
    rows = tuple(("멈춤" if on else "재개", reason, by, at) for on, reason, by, at in ai_ops.kill_history(c.conn))
    return TxResult({"main": Dataset(("state", "reason", "set_by", "set_at"), rows)},
                    {"now": "멈춤" if now.active else "정상",
                     "on_lock": lock or ("이미 멈춰 있어요" if now.active else ""),
                     "off_lock": lock or ("" if now.active else "멈춰 있지 않아요")})


def _ai_source_tx(c: TxContext, p) -> TxResult:
    """소스 반출 이력 (R-158). 켜면 개발 해석이 소스·스펙을 외부 LLM에 보내요. 행이 없으면 꺼짐."""
    from .. import ai_ops
    now = ai_ops.source_export(c.conn)
    lock = _ai_rights_lock(c)
    rows = tuple(("허용" if on else "차단", reason, by, at) for on, reason, by, at in ai_ops.source_history(c.conn))
    return TxResult({"main": Dataset(("state", "reason", "set_by", "set_at"), rows)},
                    {"now": "허용" if now.allowed else "차단",
                     "on_lock": lock or ("이미 허용돼 있어요" if now.allowed else ""),
                     "off_lock": lock or ("" if now.allowed else "허용돼 있지 않아요")})


MANDATE_COLS = ("mandate_id", "strategy_id", "name", "version_text", "status", "why", "daily_value", "daily_orders",
                "valid_from", "valid_to", "orders", "unconfirmed", "requested_by", "approved_by", "note", "requested_at")


def _mandates(c: TxContext, p) -> TxResult:
    """이 계좌의 자동 실행 위임, 새 것부터. 상태는 승인 이력·기간·운용 버전·사후 확인·법인 설정·킬 스위치로 정해져요."""
    from .. import mandates
    from .. import strategy_ops as so
    names = {s.strategy_id: s.name for s in so.load(c.conn, account_id=c.account_id)}
    rows = tuple((m.mandate_id, m.strategy_id, names.get(m.strategy_id, ""), f"v{m.version}",
                  mandates.STATUSES[m.status], m.why, m.daily_value, m.daily_orders, m.valid_from, m.valid_to, m.orders,
                  m.unconfirmed, m.requested_by, m.approved_by or "", m.note, m.requested_at)
                 for m in mandates.load(c.conn, c.today, account_id=c.account_id))
    return TxResult({"main": Dataset(MANDATE_COLS, rows)})


def _mandate_history(c: TxContext, p) -> TxResult:
    from .. import mandates
    mid = p.get("mandate_id") or ""
    found = mandates.load(c.conn, c.today, account_id=c.account_id, mandate_id=mid) if mid else []
    rows = [(mandates.EVENTS[a], reason, by, at) for a, reason, by, at in mandates.history(c.conn, mid)] if found else []
    if found:
        rows.append(("요청", found[0].note, found[0].requested_by, found[0].requested_at))
    return TxResult({"main": Dataset(("action_name", "reason", "acted_by", "acted_at"), tuple(rows))})


def _mandate_orders(c: TxContext, p) -> TxResult:
    """고른 위임으로 결재까지 간 주문지와 사후 확인."""
    from .. import approval, mandates
    from ..numbering import request_number
    mid = (p.get("mandate_id") or "").strip().upper()
    found = mandates.orders(c.conn, c.today, account_id=c.account_id, mandate_id=mid) if mid else []
    rows = tuple((td, no, request_number(no), approval.STATUSES.get(st, st), n, by, confirmed is not None,
                  confirmed or "", cat, note, at)
                 for td, no, _, _, _, by, st, n, confirmed, cat, note, at in found)
    return TxResult({"main": Dataset(("trade_date", "request_no", "request_text", "status", "lines", "approved_by",
                                      "confirmed", "confirmed_by", "confirmed_at", "note", "created_at"), rows)})


# ---------- STP-9400 AI 운영 (R-130: AI 운영 권한) ----------

def _ai_models(c: TxContext, p) -> TxResult:
    """작업 종류마다 모델·노력 수준·출력 한도와 단가, 마지막 회귀 시험."""
    from .. import ai_ops
    rows = []
    for m in ai_ops.model_settings(c.conn):
        info = ai_ops.MODELS.get(m.model)
        check = ai_ops.last_check(c.conn, m.model, c.today - dt.timedelta(days=ai_ops.CHECK_DAYS)) \
            if m.kind == "TRANSLATE" else None
        rows.append((m.kind, ai_ops.KINDS[m.kind], m.model, ai_ops.EFFORTS[m.effort], m.max_tokens,
                     info.input_usd if info else None, info.output_usd if info else None,
                     f"{check.job_date:%Y%m%d}-{check.label} {check.message.split(':')[-1].strip()}" if check else "",
                     m.reason, m.set_by, m.set_at))
    return TxResult({"main": Dataset(("kind", "kind_name", "model", "effort_name", "max_tokens", "input_usd",
                                      "output_usd", "last_check", "reason", "set_by", "set_at"), tuple(rows))},
                    {"lock": _ai_admin_lock(c)})


def _ai_model_history(c: TxContext, p) -> TxResult:
    from .. import ai_ops
    kind = p.get("kind") or ""
    rows = tuple((model, ai_ops.EFFORTS[effort], tokens, reason, by, at)
                 for k, model, effort, tokens, reason, by, at in ai_ops.model_history(c.conn) if k == kind)
    return TxResult({"main": Dataset(("model", "effort_name", "max_tokens", "reason", "set_by", "set_at"), rows)})


def _ai_checks(c: TxContext, p) -> TxResult:
    """회귀 시험 작업, 새 것부터."""
    from .. import ai_ops
    rows = tuple((j.job_date, j.job_no, j.label, j.prompt, ai_ops.STATUSES[j.status], " ".join(j.message.split()),
                  j.calls, j.cost_won, j.requested_by, j.requested_at) for j in ai_ops.jobs(c.conn, kind="CHECK"))
    return TxResult({"main": Dataset(("job_date", "job_no", "job_text", "model", "status", "message", "calls",
                                      "cost_won", "requested_by", "requested_at"), rows)},
                    {"lock": _ai_admin_lock(c)})


def _ai_check_rows(c: TxContext, p) -> TxResult:
    """고른 회귀 시험의 전략별 결과: 같음·다름·건너뜀. 다른 전략은 운용역이 확인하고 승인된 명세는 그대로예요."""
    from .. import ai_ops
    rows = []
    if p.get("job_date") and p.get("job_no"):
        r = ai_ops.get_job(c.conn, p["job_date"], int(p["job_no"])).result or {}
        rows += [(x["strategy"], f"v{x['version']}", "같음", x["approved_hash"], x["approved_hash"], "")
                 for x in r.get("checked") or []]
        rows += [(x["strategy"], f"v{x['version']}", "다름", x["approved_hash"], x.get("got_hash") or "",
                  "운용역 확인 (승인된 명세는 그대로)") for x in r.get("different") or []]
        rows += [(x["strategy"], f"v{x['version']}", "건너뜀", "", "", x["why"]) for x in r.get("skipped") or []]
    return TxResult({"main": Dataset(("strategy_id", "version_text", "result", "approved_hash", "got_hash", "note"),
                                     tuple(rows))})


def _ai_limits(c: TxContext, p) -> TxResult:
    """하루 한도와 오늘 쓴 양. 걸린 한도 중 하나라도 넘으면 보내기 전에 막아요(막은 호출은 세지 않아요)."""
    from .. import ai_ops
    rows = []
    for lim in ai_ops.limits(c.conn):
        calls, won = ai_ops.used(c.conn, c.today, lim.scope, lim.scope_key)
        rates = [Decimal(calls * 100) / lim.daily_calls if lim.daily_calls else None,
                 Decimal(won * 100) / lim.daily_cost_won if lim.daily_cost_won else None]
        rate = max(x for x in rates if x is not None)
        rows.append((lim.scope, ai_ops.LIMIT_SCOPES[lim.scope], lim.scope_key, lim.daily_calls, lim.daily_cost_won,
                     calls, won, rate.quantize(Decimal("0.01")), lim.reason, lim.set_by, lim.set_at))
    return TxResult({"main": Dataset(("scope", "scope_name", "scope_key", "daily_calls", "daily_cost_won", "used_calls",
                                      "used_won", "use_rate", "reason", "set_by", "set_at"), tuple(rows))},
                    {"lock": _ai_admin_lock(c), "day": f"{c.today:%Y%m%d}"})


def _ai_usage(c: TxContext, p) -> TxResult:
    """작업 종류별 호출·토큰·비용 (조회기간은 작업 요청일)."""
    from .. import ai_ops
    start, end = _ai_period(c, p)
    rows = tuple((ai_ops.KINDS[k], n, blocked, i, o, usd, won) for k, n, blocked, i, o, usd, won
                 in ai_ops.usage(c.conn, start, end))
    return TxResult({"main": Dataset(("kind_name", "calls", "blocked", "input_tokens", "output_tokens", "cost_usd",
                                      "cost_won"), rows)}, {"rate": f"$1 = {ai_ops.USD_KRW:,}원 (추정)"})


def _ai_workers(c: TxContext, p) -> TxResult:
    """작업자 프로세스: 마지막 소식이 3분 넘게 없으면 멈춘 것으로 봐요."""
    from .. import ai_ops
    rows = tuple((wid, host, start, last, ai_ops.WORKER_EVENTS[ev], "정상" if alive else "멈춤", done)
                 for wid, host, start, last, ev, alive, done in ai_ops.workers(c.conn))
    queued = len(ai_ops.jobs(c.conn, status="QUEUED"))
    return TxResult({"main": Dataset(("worker_id", "host", "started_at", "last_at", "last_event", "alive", "done"),
                                     rows)}, {"queue": f"{queued}건"})


def _ai_keys(c: TxContext, p) -> TxResult:
    """키·설치 상태: 키 값은 읽지도 보여 주지도 않고 있는지만 봐요 (화면 서버가 뜬 PC 기준)."""
    from .. import ai_ops
    return TxResult({"main": Dataset(("item", "state", "note"), tuple(ai_ops.key_status()))})


# ---------- STP-8200 실험실 (R-131) ----------

def _lab_runs(c: TxContext, p) -> TxResult:
    """이 계좌 전략의 실험, 새 것부터."""
    from .. import strategy_lab as lab
    rows = []
    for rid, sid, name, ver, d0, d1, capital, r, digest, by, at in lab.runs(c.conn, account_id=c.account_id):
        rows.append((rid, sid, name, f"v{ver}", d0, d1, capital, r.get("end"), Decimal(r.get("return_pct", "0")),
                     Decimal(r.get("max_drawdown_pct", "0")), r.get("trades", 0), r.get("fees", 0),
                     f"{digest[:4]}…{digest[-2:]}", by, at))
    return TxResult({"main": Dataset(("run_id", "strategy_id", "name", "version_text", "date_from", "date_to",
                                      "capital", "end_value", "return_pct", "mdd_pct", "trades", "fees", "hash_text",
                                      "run_by", "run_at"), tuple(rows))})


def _lab_of(c: TxContext, p) -> dict:
    from .. import strategy_lab as lab
    rid = (p.get("run_id") or "").strip().upper()
    found = [r for r in lab.runs(c.conn, account_id=c.account_id) if r[0] == rid] if rid else []
    return found[0][7] if found else {}


def _lab_navs(c: TxContext, p) -> TxResult:
    """고른 실험의 날마다 순자산 (그래프)."""
    r = _lab_of(c, p)
    rows = tuple((dt.date.fromisoformat(x["date"]), x["nav"], x["cash"]) for x in r.get("navs") or [])
    return TxResult({"main": Dataset(("date", "nav", "cash"), rows)},
                    {"fill": r.get("fill") or None, "cost": f"{r['cost_bps']}bp" if r.get("cost_bps") else None,
                     "skipped": f"{len(r['skipped'])}일" if r.get("skipped") else None})


def _lab_fills(c: TxContext, p) -> TxResult:
    """고른 실험의 체결 (신호 다음 영업일 종가)."""
    r = _lab_of(c, p)
    names = dict(c.conn.execute("select symbol, name from instruments").fetchall())
    kinds = dict(c.conn.execute("select symbol, asset_type from instruments").fetchall())
    rows = tuple((dt.date.fromisoformat(x["date"]), x["symbol"], names.get(x["symbol"], x["symbol"]),
                  kinds.get(x["symbol"], "STOCK"), x["side"], x["qty"], x["price"], x["qty"] * x["price"], x["fee"])
                 for x in r.get("fills") or [])
    return TxResult({"main": Dataset(("date", "symbol", "instrument_name", "asset_type", "side", "qty", "price",
                                      "amount", "fee"), rows)})


# 화면 안내 (STP-0100): 메뉴(menu.yaml)와 화면 정의(YAML)만 읽어요. DB는 열 이름(주석)에만 써요
def _screen_tree(c: TxContext, p) -> TxResult:
    from . import screen_index as si
    today = dt.date.today()   # 새 화면은 달력 날짜로 (샘플 DB의 기준일은 지난 날이라)
    return TxResult({"main": si.tree(today, p.get("keyword"), bool(p.get("only_new")))}, si.counts(today))


def _screen_about(c: TxContext, p) -> TxResult:
    from . import screen_index as si
    return TxResult({"main": si.about(p.get("node"))})


def _screen_steps(c: TxContext, p) -> TxResult:
    from . import screen_index as si
    return TxResult({"main": si.steps(c.conn, p.get("node"))})


def _screen_parts(c: TxContext, p) -> TxResult:
    from . import screen_index as si
    return TxResult({"main": si.parts(c.conn, p.get("node"))})


# ---------- 공지 캘린더 (STP-0200, R-157) ----------
# 자동 공지(내 계좌·공통)는 원장과 기록에서 그때그때 계산하고, 등록 공지는 공지 규칙에서 읽어요 (announcements.py).

def _ann_ctx(c: TxContext):
    from .. import announcements as an
    try:
        books = c.books
    except Exception:      # 원장이 없는 계좌도 공통·등록 공지는 보여요
        books = None
    return an.Context(c.conn, c.calendar, c.account_id, books)


def _month_span(p, today: dt.date) -> tuple[dt.date, dt.date]:
    import calendar as cm
    day = p.get("day") or today
    return day.replace(day=1), day.replace(day=cm.monthrange(day.year, day.month)[1])


ANN_DAY_COLUMNS = ("date", "state", "count", "lines", "kinds")
ANN_ITEM_COLUMNS = ("date", "level", "kind", "title", "time", "body", "symbol", "instrument_name", "account_id", "source",
                    "rule_id", "screen")
ANN_RULE_COLUMNS = ("rule_id", "version", "title", "scope", "account_id", "method", "when", "filters_text", "level",
                    "in_use", "set_by", "created_at", "body", "on_date", "until_date", "repeat", "source", "symbol",
                    "side", "min_amount", "held", "quarter", "shift_days")


def _announce_month(c: TxContext, p) -> TxResult:
    """공지 캘린더: 기준일이 든 달의 날마다 한 칸 (가장 높은 중요도, 공지 수, 칸에 적을 제목)."""
    from .. import announcements as an
    start, end = _month_span(p, c.today)
    got = an.items(_ann_ctx(c), start, end)
    by: dict = {}
    for i in got:
        by.setdefault(i.day, []).append(i)
    rows = []
    for day, xs in sorted(by.items()):
        top = max(xs, key=lambda i: an.LEVEL_RANK[i.level])
        rows.append((day, an.LEVELS[top.level], len(xs), [i.title for i in xs],
                     " · ".join(sorted({an.KINDS[i.kind] for i in xs}))))
    counts = {an.KINDS[k]: sum(i.kind == k for i in got) for k in an.KINDS}
    return TxResult({"main": Dataset(ANN_DAY_COLUMNS, tuple(rows))},
                    {"month": f"{start.year}년 {start.month}월", "total": len(got),
                     "split": " · ".join(f"{k} {v}" for k, v in counts.items()),
                     # 달력 음영: 그 달의 휴장일(공휴일·연말 휴장). 주말은 화면이 요일로 칠해요.
                     "holidays": [d.isoformat() for d in sorted(c.calendar.holidays) if start <= d <= end]})


def _announce_day(c: TxContext, p) -> TxResult:
    from .. import announcements as an
    day = p.get("date")
    if day is None:
        return TxResult({"main": Dataset(ANN_ITEM_COLUMNS, ())})
    ctx = _ann_ctx(c)
    rows = tuple((i.day, an.LEVELS[i.level], an.KINDS[i.kind], i.title, i.time, i.body, i.symbol,
                  ctx.name(i.symbol) if i.symbol else None, i.account_id,
                  an.source_name(i.source), i.rule_id, i.screen)
                 for i in an.items(ctx, day, day))
    return TxResult({"main": Dataset(ANN_ITEM_COLUMNS, rows)})


def _rule_row(r):
    from .. import announcements as an
    f = r.filters
    return (r.rule_id, r.version, r.title, an.SCOPES[r.scope], r.account_id, an.METHODS[r.method], r.when_text,
            r.filter_text or None, an.LEVELS[r.level], "사용" if r.in_use else "삭제", r.set_by, r.created_at, r.body,
            r.on_date, r.until_date, an.REPEATS[r.repeat], an.SOURCES[r.source][0] if r.source else None,
            f.get("symbol"), {"BUY": "매수", "SELL": "매도"}.get(f.get("side")), f.get("min_amount"),
            bool(f.get("held")), bool(f.get("quarter")), r.shift_days)


def _announce_rules(c: TxContext, p) -> TxResult:
    """등록한 공지: 공통 공지와 이 계좌의 공지 (삭제한 것은 '삭제만' 조건에서)."""
    from .. import announcements as an
    rows = an.rules(c.conn, account_id=c.account_id)
    if not p.get("deleted"):
        rows = [r for r in rows if r.in_use]
    return TxResult({"main": Dataset(ANN_RULE_COLUMNS, tuple(_rule_row(r) for r in rows))})


def _announce_preview(c: TxContext, p) -> TxResult:
    """고른 공지가 기준일부터 90일 안에 내는 날."""
    from .. import announcements as an
    rid = p.get("rule_id")
    hist = an.history(c.conn, rid) if rid else []
    if not hist:
        return TxResult({"main": Dataset(("date", "weekday", "body", "symbol"), ())})
    start = p.get("day") or c.today
    ctx = _ann_ctx(c)
    occ = an.occurrences(ctx, hist[0], start, start + dt.timedelta(days=90))
    week = "월화수목금토일"
    return TxResult({"main": Dataset(("date", "weekday", "body", "symbol"),
                                     tuple((d, week[d.weekday()], b, s) for d, b, s in occ))},
                    {"next": str(occ[0][0]) if occ else "90일 안에 없음"})


HOURS_COLUMNS = ("trade_date", "weekday", "open_time", "close_time", "order_cutoff", "daily_from", "note", "kind",
                 "in_use", "version", "set_by", "created_at")


def _market_hours(c: TxContext, p) -> TxResult:
    """R-160 날짜별 거래시간: 기준일부터 1년 안에 평소(09:00~15:30)와 다른 날. 등록한 날과 새해 첫 거래일(거래소 관례)이고,
    '지운 것도'면 지운 날(사용 안 함 판)도 보여요."""
    from .. import market_hours as mh
    start = p.get("hours_from") or c.today
    week = "월화수목금토일"
    rows = {r.trade_date: r for r in mh.current(c.conn, start, in_use_only=False)}
    out = []
    for d, h in mh.upcoming(c.calendar, start, 400):
        r = rows.pop(d, None)
        out.append((d, week[d.weekday()], h.open, h.close, h.order_cutoff, h.daily_from, h.note,
                    "등록" if h.source == "SET" else "거래소 관례", "사용", r.version if r else None,
                    r.set_by if r else "", r.created_at if r else None))
    if p.get("hours_deleted"):
        for d, r in rows.items():
            if not r.in_use:
                out.append((d, week[d.weekday()], r.open_time, r.close_time, None, None, r.note, "등록", "사용 안 함",
                            r.version, r.set_by, r.created_at))
    out.sort(key=lambda x: (x[0], x[8]))
    return TxResult({"main": Dataset(HOURS_COLUMNS, tuple(out))},
                    {"regular": "09:00~15:30 (주문 15:20까지, 일 마감 15:40부터)"})


def _market_hours_history(c: TxContext, p) -> TxResult:
    from .. import market_hours as mh
    day = p.get("trade_date")
    rows = mh.history(c.conn, day) if day else []
    return TxResult({"main": Dataset(("version", "open_time", "close_time", "note", "in_use", "set_by", "created_at",
                                      "trade_date"),
                                     tuple((r.version, r.open_time, r.close_time, r.note, "사용" if r.in_use else "사용 안 함",
                                            r.set_by, r.created_at, r.trade_date) for r in rows))})


def _announce_history(c: TxContext, p) -> TxResult:
    from .. import announcements as an
    rid = p.get("rule_id")
    return TxResult({"main": Dataset(ANN_RULE_COLUMNS, tuple(_rule_row(r) for r in (an.history(c.conn, rid) if rid else [])))})


# ---------- 0 시작하기 정보 화면 (STP-0300~0700) ----------

def _flow_list(c: TxContext, p) -> TxResult:
    from . import info_pages as ip
    ds = ip.flow_list(p.get("keyword"))
    return TxResult({"main": ds}, {"flows": sum(r[1] == "class" for r in ds.rows)})


def _flow_screens(c: TxContext, p) -> TxResult:
    from . import info_pages as ip
    return TxResult({"main": ip.flow_screens(p.get("node"))})


def _change_feed(c: TxContext, p) -> TxResult:
    from . import info_pages as ip
    today = dt.date.today()   # 변경 소식은 달력 날짜로 (샘플 DB의 기준일은 지난 날이라)
    if not p.get("date_from") and not p.get("date_to"):
        today = ip.last_change_day(today)   # 기간이 없으면 바뀐 것이 있는 마지막 날 (주말·바뀐 것 없는 날)
    ds = ip.changes(p.get("date_from") or today, p.get("date_to") or today, p.get("kind"), p.get("keyword"))
    return TxResult({"main": ds}, ip.change_counts(ds))


def _change_detail(c: TxContext, p) -> TxResult:
    from . import info_pages as ip
    return TxResult({"main": ip.change_detail(p.get("key"))})


def _change_db(c: TxContext, p) -> TxResult:
    from . import info_pages as ip
    ds, meta = ip.change_db(p.get("key"))
    return TxResult({"main": ds}, meta)


def _rule_index(c: TxContext, p) -> TxResult:
    from . import info_pages as ip
    ds = ip.rule_list(p.get("keyword"), bool(p.get("used_only")))
    return TxResult({"main": ds}, ip.rule_counts(ds))


def _rule_about(c: TxContext, p) -> TxResult:
    from . import info_pages as ip
    return TxResult({"main": ip.rule_about(p.get("rule_id"))})


def _rule_screens(c: TxContext, p) -> TxResult:
    from . import info_pages as ip
    return TxResult({"main": ip.rule_screens(p.get("rule_id"))})


def _glossary(c: TxContext, p) -> TxResult:
    from . import info_pages as ip
    ds = ip.term_list(p.get("keyword"), p.get("group"))
    return TxResult({"main": ds}, {"terms": len(ds.rows)})


def _term_about(c: TxContext, p) -> TxResult:
    from . import info_pages as ip
    return TxResult({"main": ip.term_about(p.get("term"))})


def _term_screens(c: TxContext, p) -> TxResult:
    from . import info_pages as ip
    return TxResult({"main": ip.term_screens(p.get("term"))})


def _system_status(c: TxContext, p) -> TxResult:
    """시스템 관리 권한(SYS_ADMIN, 모든 계좌)이 있는 사람만 봐요 (12/12 사용자)."""
    from .. import approval
    from . import info_pages as ip
    user = approval.actor()
    if "SYS_ADMIN" not in approval.rights_of(c.conn, user, None, c.today):
        raise TxError(f"{user}에게 시스템 관리 권한이 없어요. 권한 관리자가 결재 권한(STP-5200)에서 '시스템 관리'를 줘야 볼 수 있어요")
    ds = ip.status(c.conn, c.calendar, c.today, c.account_id, c.server)
    return TxResult({"main": ds}, {"check": sum(r[3] == "주의" for r in ds.rows) or "없음"})


# ---------- 개발 요청 (R-158): STP-9500 현업 요청 · STP-9510 개발 관리. 읽기만 하고 처리는 actions.py가 dev 함수를 불러요 ----------
DEV_STEPS = ("요청", "IT 확인", "AI 해석", "설계·개발", "테스트", "배포")
DEV_DONE = ("ACCEPTED", "AI_DONE", "AI_SKIPPED", "TESTED", "DEPLOYED", "CLOSED")   # 그 단계를 마친 상태
DEV_STOP = ("RETURNED", "AI_FAILED", "TEST_FAILED")                                 # 그 단계에서 사람을 기다리는 상태


def dev_progress(r) -> list[str]:
    """진행 막대 여섯 칸: done 끝 · now 진행 중 · stop 멈춤(보완 요청·해석 실패·테스트 반려·반려·취소) · wait 전."""
    s = r.stage
    if r.status == "CANCELED":
        return ["done"] * (s - 1) + ["stop"] + ["wait"] * (6 - s)
    if r.status in ("REJECTED", *DEV_STOP):
        now = "stop"
    elif r.status in DEV_DONE:
        now = "done"
    else:
        now = "now"
    if r.status in ("DEPLOYED", "CLOSED"):
        return ["done"] * 6
    return ["done"] * (s - 1) + [now] + ["wait"] * (6 - s)


DEV_REQ_COLS = ("request_no", "request_text", "title", "category_name", "status", "progress", "due_date",
                "requested_by", "requested_on", "assignee", "tester", "job_text", "interpretations", "evidence",
                "acted_at")


def _dev_rows(c: TxContext, p, *, mine: bool) -> list:
    from .. import approval, dev
    start, end = _ai_period(c, p)
    stage = {v: k for k, v in dev.STAGES.items()}.get((p.get("stage") or "").strip())
    user = approval.actor()
    return dev.requests(c.conn, day_from=start, day_to=end, with_open=True, stage=stage,
                        requested_by=user if mine and p.get("mine") else None)


def _dev_row(r) -> tuple:
    from .. import ai_ops, dev
    return (r.no, r.label, r.title, dev.CATEGORIES[r.category], dev.STATUSES[r.status], dev_progress(r), r.due_date,
            r.requested_by, r.requested_on, r.assignee or "", r.tester or "",
            f"{r.job_date:%Y%m%d}-{ai_ops.job_label(r.job_no)}" if r.job_no else "", r.interpretations, r.evidence,
            r.status_at)


# 현업 화면(9500)의 '지금' 칸: 상태 열여덟 가지 대신 누구 차례인지 한 줄 (12/13 사용자 '직관적으로').
# 내 차례인 세 가지(보완해 주세요·테스트해 주세요·확인해 주세요)만 눈에 띄는 색이에요
DEV_NOW = {"SUBMITTED": "IT 확인 대기", "ACCEPTED": "IT 검토 중", "AI_REQUESTED": "AI 해석 중", "AI_DONE": "IT 검토 중",
           "AI_QUESTION": "IT 검토 중", "AI_FAILED": "IT 검토 중", "AI_SKIPPED": "IT 검토 중", "DESIGNED": "개발 중",
           "DEVELOPING": "개발 중", "TEST_FAILED": "개발 중", "TESTED": "배포 대기", "RELEASE_APPROVED": "배포 대기",
           "REJECTED": "반려", "CLOSED": "완료", "CANCELED": "취소됨"}


def dev_now(r, user: str, rights) -> str:
    """현업이 보는 지금: 내 차례면 할 일, 아니면 누가 하고 있는지."""
    if r.status == "RETURNED":
        return "보완해 주세요" if r.requested_by == user else "요청자 보완 중"
    if r.status == "TEST_REQUESTED":
        return "테스트해 주세요" if r.tester == user else "테스트 중"
    if r.status == "DEPLOYED":
        return "확인해 주세요" if r.requested_by == user or "DEV_IT" in rights else "배포됨"
    return DEV_NOW[r.status]


def _dev_mine(c: TxContext, p) -> TxResult:
    """STP-9500 왼쪽: 개발 요청, 새 것부터. 끝나지 않은 요청은 기간과 상관없이 보여요. 버튼은 내 차례인 행에서만 켜져요."""
    from .. import approval, dev
    user = approval.actor()
    rights = dev.rights(c.conn, user, c.today)
    rows = []
    for r in _dev_rows(c, p, mine=True):
        mine = r.requested_by == user
        rows.append(_dev_row(r) + (
            dev_now(r, user, rights), r.body, " ".join(r.related),
            mine and r.status in ("SUBMITTED", "RETURNED"),
            mine and r.status in ("SUBMITTED", "RETURNED"),
            r.status == "TEST_REQUESTED" and r.tester == user,
            r.status == "DEPLOYED" and (mine or "DEV_IT" in rights)))
    return TxResult({"main": Dataset(DEV_REQ_COLS + ("now", "body", "related", "can_edit", "can_delete", "can_test",
                                                     "can_close"), tuple(rows))},
                    {"rights": " · ".join(approval.RIGHTS[x] for x in dev.RIGHTS if x in rights) or "없음 (STP-5200)",
                     "add_lock": "" if "DEV_REQUEST" in rights else f"{user}에게 개발 요청 권한이 없어요 (STP-5200)"})


def _dev_queue(c: TxContext, p) -> TxResult:
    """STP-9510 왼쪽: IT가 처리할 개발 요청. 끝나지 않은 요청은 기간과 상관없이 보여요."""
    from .. import approval, dev
    user = approval.actor()
    it = "DEV_IT" in dev.rights(c.conn, user, c.today)
    rows = []
    for r in _dev_rows(c, p, mine=False):
        nxt = dev.NEXT.get(r.status, ())
        rows.append(_dev_row(r) + (it and "ACCEPTED" in nxt, it and "RETURNED" in nxt, it and "REJECTED" in nxt,
                                    it and "CANCELED" in nxt))
    waiting = sum(1 for x in rows if x[4] == dev.STATUSES["SUBMITTED"])
    return TxResult({"main": Dataset(DEV_REQ_COLS + ("can_accept", "can_return", "can_reject", "can_cancel"),
                                     tuple(rows))}, {"waiting": f"{waiting}건" if waiting else None})


def _dev_of(c: TxContext, p):
    from .. import dev
    no = p.get("request_no")
    return dev.get(c.conn, int(no)) if no else None


def _dev_text_md(t) -> str:
    """요청서 한 판: 사람이 쓴 글이라 문서 보기가 쓴 그대로(마크다운 없이) 보여요. 머리 세 줄 + 빈 줄 + 내용."""
    from .. import dev
    version, title, category, body, related, due, by, at = t
    head = [f"제목  {title}", f"구분  {dev.CATEGORIES[category]}" + (f" · 희망 시행일 {due:%Y-%m-%d}" if due else "")]
    if related:
        head.append("관련  " + " · ".join(related))
    return "\n".join(head) + "\n\n" + body


def _dev_request_doc(c: TxContext, p, *, it: bool = False) -> TxResult:
    """요청서: 지금 판, 그 아래 고치기 전 판들 (판마다 쓴 사람·시각). 현업 화면은 상태 대신 '지금' 한 줄."""
    from .. import approval, dev
    r = _dev_of(c, p)
    rows = []
    if r:
        found = dev.texts(c.conn, r.no)
        for i, t in enumerate(reversed(found)):
            rows.append(("person", f"{r.label} 요청서 {t[0]}판" + (" (지금)" if i == 0 else " (고치기 전)")
                         + f" · {t[6]} · {_at(t[7])}", _dev_text_md(t), None))
        if it:
            state = f"**{dev.STATUSES[r.status]}** ({dev.stage_text(r.status)})"
        else:
            user = approval.actor()
            state = f"**{dev_now(r, user, dev.rights(c.conn, user, c.today))}**"
        rows.insert(1, ("system", "지금", state + (f" · {' '.join(r.message.split())}" if r.message else "")
                        + (f" · IT 담당 {r.assignee}" if r.assignee else ""), None))
    return TxResult({"main": Dataset(DOC_COLS, _doc_rows(rows))},
                    {"title": f"개발 요청 {r.label} {r.title}" if r else None})


def _dev_request_doc_it(c: TxContext, p) -> TxResult:
    return _dev_request_doc(c, p, it=True)


def _dev_locks(c: TxContext, r, *steps: str) -> dict:
    """처리 버튼 잠금: 지금 상태에서 그 단계로 넘길 수 없거나 권한이 없으면 까닭 (비면 누를 수 있어요)."""
    from .. import approval, dev
    user = approval.actor()
    have = dev.rights(c.conn, user, c.today)
    need = {"AI_REQUESTED": "DEV_IT", "AI_SKIPPED": "DEV_IT", "DESIGNED": "DEV_IT", "DEVELOPING": "DEV_IT",
            "TEST_REQUESTED": "DEV_IT", "RELEASE_APPROVED": "DEV_RELEASE"}
    out = {}
    for s in steps:
        key = s.lower() + "_lock"
        if r is None:
            out[key] = "목록에서 요청을 먼저 고르세요"
        elif need[s] not in have:
            out[key] = f"{user}에게 {approval.RIGHTS[need[s]]} 권한이 없어요 (STP-5200)"
        elif s not in dev.NEXT.get(r.status, ()):
            out[key] = f"{r.label}은 지금 {dev.STATUSES[r.status]}이에요"
        else:
            out[key] = ""
    return out


def _dev_interpretation_doc(c: TxContext, p) -> TxResult:
    """✦ AI 해석: 가장 새 해석서(요구 요약, 근거 파일:줄, 대안과 추천, 영향 범위, 확인 질문), AI가 일하는 중이면 그 표시,
    지난 판은 한 줄씩. 해석서는 읽기 전용이고 코드를 고치지 않아요."""
    from .. import ai_ops, dev
    r = _dev_of(c, p)
    rows: list[tuple] = []
    if r:
        found = dev.interpretations(c.conn, r.no)
        if r.status == "AI_REQUESTED" and r.job_no:
            j = ai_ops.get_job(c.conn, r.job_date, r.job_no)
            if j.status in ("QUEUED", "RUNNING"):
                rows.append(("think" if j.status == "RUNNING" else "wait", *_job_wait(c, j), None))
        for i, it in enumerate(reversed(found)):
            head = (f"AI 해석서 {it.version}판 · {it.job_date:%Y%m%d}-{ai_ops.job_label(it.job_no)} · 요청서 "
                    f"{it.text_version}판 · {dev.INTERPRETATION_STATUSES[it.status]} · {_at(it.created_at)}")
            if i == 0:
                rows.append(("ai", head, it.body + "\n\n---\n\n*AI는 해석까지만 해요. 대안을 고르고 설계를 확정하는 건 IT예요"
                             " ('설계 확정'). 확인 질문은 회의·메일로 정한 뒤 증적에 남기고 'AI 해석'으로 다시 맡기면"
                             " 이어 읽어요.*", None))
            else:
                rows.append(("system", f"지난 해석서 {it.version}판", f"{head}\n\n{it.summary}", None))
        if not found and not rows:
            why = {"AI_SKIPPED": "IT가 해석을 건너뛰었어요 (사유는 진행·증적 탭)",
                   "AI_FAILED": "해석이 끝나지 못했어요. 'AI 해석'으로 다시 맡기거나 사유를 남기고 '해석 생략'해요"}
            rows.append(("system", "해석서", why.get(r.status, "아직 해석서가 없어요. IT가 접수한 뒤 'AI 해석'으로 맡겨요."),
                         None))
    meta = {"title": f"개발 요청 {r.label} AI 해석" if r else None}
    meta |= _dev_locks(c, r, "AI_REQUESTED", "AI_SKIPPED", "DESIGNED")
    if r:
        last = dev.interpretations(c.conn, r.no)
        meta["latest"] = f"{last[-1].version}판" if last else None
    return TxResult({"main": Dataset(DOC_COLS, _doc_rows(rows))}, meta)


def _dev_trail(c: TxContext, r, *, it: bool = True) -> list[tuple]:
    """진행·증적: 단계 이력, 증적, 개발 기록을 시간 순서로 (누가 · 언제 · 무엇).
    현업 화면(it=False)은 IT 말(LLM 요청번호·PR·커밋·마이그레이션·해시)을 빼고 쉬운 말로만 보여요."""
    from .. import ai_ops, dev
    items = []
    for _, status, msg, assignee, tester, jd, jn, tv, same, by, at in dev.events(c.conn, r.no):
        extra = [f"IT 담당 {assignee}" if assignee else "", f"검수자 {tester}" if tester else ""]
        if it:
            extra += [f"LLM 요청번호 {jd:%Y%m%d}-{ai_ops.job_label(jn)}" if jn and status == "AI_REQUESTED" else "",
                      f"요청서 {tv}판" if tv else "",
                      "다른 배포 승인권자가 없어 개발자가 승인" if same and "개발자" not in msg else ""]
        text = " · ".join(x for x in [" ".join(msg.split()), *extra] if x) or dev.STATUSES[status]
        who = "ai" if status in ("AI_DONE", "AI_QUESTION") else "person"
        items.append((at, who, f"{_at(at)} · {'AI' if who == 'ai' else by} · {dev.STAGES[dev.STAGE_OF.get(status, 1)]}"
                      f" · {dev.STATUSES[status]}", text))
    for _, kind, title, body, url, fname, size, digest, by, at in dev.evidence(c.conn, r.no):
        # 사람이 남긴 글이라 쓴 그대로 보여요(마크다운 없이). 제목은 머리에, 링크·첨부는 아래 줄에
        parts = [body]
        if url:
            parts.append(f"링크 {url}")
        if fname:
            parts.append(f"첨부 {fname} · {size:,}바이트" + (f" · sha256 {digest[:12]}… (dev show --save로 꺼내요)"
                                                           if it else ""))
        items.append((at, "person", f"{_at(at)} · {by} · 증적 · {dev.EVIDENCE[kind]}" + (f" · {title}" if title else ""),
                      "\n\n".join(x for x in parts if x) or dev.EVIDENCE[kind]))
    for _, kind, iv, opt, body, pr, branch, commit, migs, spec, erd, verify, by, at in dev.records(c.conn, r.no):
        if kind == "TEST" or (kind == "PR" and not it):
            continue        # 테스트 결과는 단계 이력의 의견과 같아요. PR은 IT 기록이라 현업에게는 '개발 중' 이력으로 충분해요
        if kind == "DEPLOY" and not it:
            ok = verify.get("ok")
            text = "운영에 반영했어요" + (" · 반영 뒤 점검 이상 없음" if ok else " · 반영 뒤 점검에 문제가 있어요" if ok is False
                                         else "") + (f"\n\n{body}" if body else "")
        elif kind == "DESIGN":
            text = (f"해석서 {iv}판" + (f" 대안 {opt}" if opt else "") + " 채택\n\n" if iv else "") + body
        elif kind == "PR":
            text = " · ".join(x for x in (f"PR #{pr}" if pr else "", f"브랜치 `{branch}`" if branch else "",
                                          f"커밋 `{commit}`" if commit else "", body) if x)
        else:
            ok = verify.get("ok")
            text = " · ".join(x for x in (f"운영 커밋 `{commit}`", f"스펙 v{spec}" if spec else "",
                                          f"ERD v{erd}" if erd else "",
                                          "verify " + ("이상 없음" if ok else "기록 없음" if ok is None else "문제")
                                          + (f" ({verify['checks']}개 점검)" if verify.get("checks") else "")) if x)
            if migs:
                text += "\n\n적용 마이그레이션: " + ", ".join(f"`{m}`" for m in migs)
            if body:
                text += f"\n\n{body}"
        items.append((at, "system", f"{_at(at)} · {by} · {dev.RECORDS[kind]}", text))
    items.sort(key=lambda x: x[0])
    return [(who, head, text, None) for _, who, head, text in items]


def _dev_trail_doc(c: TxContext, p, *, it: bool = False) -> TxResult:
    """진행·증적 (9500): 이 요청에 쌓인 단계 이력·증적·개발 기록을 쉬운 말로. 내보내기로 문서(증적 묶음)가 돼요."""
    from .. import approval, dev
    r = _dev_of(c, p)
    rows = _dev_trail(c, r, it=it) if r else []
    user = approval.actor()
    lock = ("목록에서 요청을 먼저 고르세요" if r is None else "" if r.requested_by == user
            or dev.rights(c.conn, user, c.today) else f"{user}에게 개발 요청 업무 권한이 없어요 (STP-5200)")
    return TxResult({"main": Dataset(DOC_COLS, _doc_rows(rows))},
                    {"title": f"개발 요청 {r.label} 진행·증적" if r else None, "evidence_lock": lock})


def _dev_trail_it(c: TxContext, p) -> TxResult:
    """진행·증적 (9510): 9500과 같은 글에, IT 단계 버튼(개발 시작·테스트 요청·배포 승인)의 잠금."""
    r = _dev_of(c, p)
    out = _dev_trail_doc(c, p, it=True)
    return TxResult(out.datasets, out.meta | _dev_locks(c, r, "DEVELOPING", "TEST_REQUESTED", "RELEASE_APPROVED"))


# ---------- STP-1280 단기금융 (R-164, R-167): 계약·상품·증권사 자산현황 맞춰 보기. 기록은 처리 트랜잭션(STP1280U..)에서 ----------

def _yn(v: bool) -> str:
    return "Y" if v else "N"


def _term_contracts(c: TxContext, p) -> TxResult:
    """계약마다 한 줄. 기준일은 남은 일수와 '7일 안 만기'를 세는 날이에요(원장은 지금 값)."""
    from .. import institutions
    from .. import term_products as tp
    day = p.get("day") or c.today
    products = tp.products(c.conn)
    cols = ("holding_id", "asset_type", "product_name", "inst_name", "principal", "rate", "units", "price", "accrued",
            "value", "opened_on", "maturity", "days_left", "state", "closed_on", "fund", "open", "rate_ok")
    rows, names = [], {}
    for hid, h in c.books.ledger.term_holdings().items():
        prod = products.get(h.product_id)
        kind = prod.asset_type if prod else None
        if p.get("kind") and kind != p["kind"]:
            continue
        state = "끝남" if h.closed_on else ("만기 지남" if h.maturity and h.maturity <= day else "보유 중")
        if p.get("state") and (state == "끝남") != (p["state"] == "끝남"):
            continue
        inst = prod.inst_id if prod else None
        if inst and inst not in names:
            names[inst] = institutions.name_on(c.conn, inst, c.today)
        fund = h.is_fund
        rows.append((hid, kind, prod.name if prod else h.product_id, names.get(inst) if inst else None, h.principal,
                     None if fund or h.maturity_amount is not None else h.rate, h.units if fund else None,
                     h.price if fund else None, h.accrued, h.value, h.opened_on, h.maturity,
                     (h.maturity - day).days if h.maturity and not h.closed_on else None, state, h.closed_on,
                     _yn(fund), _yn(not h.closed_on),
                     _yn(not h.closed_on and not fund and h.maturity is None)))
    live = [r for r in rows if r[cols.index("open")] == "Y"]
    due = [r for r in live if r[cols.index("days_left")] is not None and r[cols.index("days_left")] <= 7]
    stale = [hid for hid, h in c.books.ledger.term_holdings(open_only=True).items() if h.is_fund and h.priced_on != day]
    user, rights = _who(c)
    return TxResult({"main": q.Dataset(cols, tuple(rows))}, {
        "principal": f"{sum(r[cols.index('principal')] for r in live):,}원",
        "accrued": f"{sum(r[cols.index('accrued')] for r in live):,}원",
        "value": f"{sum(r[cols.index('value')] for r in live):,}원",
        "due": f"{len(due)}건 {sum(r[cols.index('value')] for r in due):,}원" if due else "없음",
        "stale": f"{len(stale)}건" if stale else "없음",
        "user": user, "write_lock": _term_lock(c, user, rights)})


def _term_lock(c: TxContext, user: str, rights: dict) -> str:
    """단기금융 기록은 그 계좌의 주문 작성 권한이 있는 사람이 해요. 결재 사용자가 없는 원장(처음 쓰는 원장)은 막지 않아요."""
    from .. import approval
    if approval.has_users(c.conn) and "ORDER_WRITE" not in rights:
        return f"{user}에게 이 계좌의 주문 작성 권한이 없어요"
    return ""


def _term_moves(c: TxContext, p) -> TxResult:
    """고른 계약의 거래 이력: 단기금융 보유 원장 한 줄이 한 사건이에요. 예치금 증감은 그 사건으로 예치금이 움직인 금액
    (MMF 환매는 매입원가 + 그동안 잡은 평가조정 + 나머지 손익 − 원천징수 = 받은 금액 − 원천징수)."""
    rows = c.conn.execute(
        "select l.date, l.kind, l.principal_delta, l.units_delta, l.accrued_delta, l.valuation_delta, l.interest, l.tax,"
        "       case l.kind when 'PLACE' then -l.principal_delta"
        "                   when 'REDEEM' then -l.principal_delta - l.valuation_delta + l.interest - l.tax else 0 end as cash,"
        "       e.recorded_at"
        "  from term_position_ledger l join ledger_events e on e.seq = l.event_seq and e.account_id = l.account_id"
        " where l.account_id = %s and l.holding_id = %s order by l.id", (c.account_id, p.get("holding_id") or "")).fetchall()
    cols = ("date", "kind", "principal_delta", "units_delta", "accrued_delta", "valuation_delta", "interest", "tax",
            "cash", "recorded_at")
    return TxResult({"main": q.Dataset(cols, tuple(rows))})


def _term_product_list(c: TxContext, p) -> TxResult:
    """등록한 단기금융 상품 (모든 계좌가 같이 써요). 계약 수는 이 계좌의 계약이에요."""
    from .. import institutions
    held = c.books.ledger.term_holdings()
    rows = []
    for r in c.conn.execute("select product_id, asset_type, name, inst_id, created_by, created_at from term_products"
                            " order by product_id").fetchall():
        mine = [h for h in held.values() if h.product_id == r[0]]
        rows.append((r[0], r[1], r[2], institutions.name_on(c.conn, r[3], c.today) if r[3] else None,
                     len(mine), sum(1 for h in mine if not h.closed_on), r[4], r[5]))
    cols = ("product_id", "asset_type", "name", "inst_name", "contracts", "open_contracts", "created_by", "created_at")
    user, rights = _who(c)
    return TxResult({"main": q.Dataset(cols, tuple(rows))}, {"products": f"{len(rows)}개",
                                                             "write_lock": _term_lock(c, user, rights)})


def _asset_recon_rounds(c: TxContext, p) -> TxResult:
    """기간에 증권사 자산현황과 맞춰 본 회차. 차이 합계는 증권사 − 원장(맞춰 보는 묶음만)."""
    from .. import asset_recon as ar
    start, end = _period(p, c.today)
    found = ar.rounds(c.conn, c.account_id, start, end)
    rows = tuple((f"{d:%Y%m%d}:{n}", d, n, src, by, compared, gaps, diff, "차이" if gaps else "일치")
                 for d, n, src, by, compared, gaps, diff in found)
    cols = ("round_key", "base_date", "round_no", "source", "created_by", "compared", "gaps", "diff", "verdict")
    user, rights = _who(c)
    last = ar.latest(c.conn, c.account_id)
    return TxResult({"main": q.Dataset(cols, rows)}, {
        "rounds": f"{len(rows)}회", "last": ar.describe(last) if last else "맞춰 본 적 없음",
        "write_lock": _term_lock(c, user, rights)})


def _asset_recon_rows(c: TxContext, p) -> TxResult:
    """고른 회차의 자산 묶음별 금액. 주식·채권·예수금은 종목별 대사가 맞추니 참고예요."""
    key = p.get("round_key") or ""
    day, _, no = key.partition(":")
    rows = ()
    if day and no.isdigit():
        found = c.conn.execute(
            "select group_code, broker_amount, ledger_amount from asset_recons"
            " where account_id = %s and base_date = %s and round_no = %s",
            (c.account_id, dt.datetime.strptime(day, "%Y%m%d").date(), int(no))).fetchall()
        from .. import asset_recon as ar
        order = {g: i for i, g in enumerate(ar.GROUPS)}
        rows = tuple((g, b, led, None if led is None else b - led,
                      "참고" if led is None else ("일치" if b == led else "차이"))
                     for g, b, led in sorted(found, key=lambda r: order[r[0]]))
    return TxResult({"main": q.Dataset(("group_code", "broker_amount", "ledger_amount", "diff", "verdict"), rows)})


TRANSACTIONS: dict[str, Tx] = {t.tx_id: t for t in [
    Tx("STP0100R01", "화면 목록 (메뉴트리 순서)", {"keyword": "text", "only_new": "bool"}, _screen_tree),
    Tx("STP0100R02", "화면 개요", {"node": "text"}, _screen_about),
    Tx("STP0100R03", "설명 단계", {"node": "text"}, _screen_steps),
    Tx("STP0100R04", "화면 구성·연결", {"node": "text"}, _screen_parts),
    Tx("STP0200R01", "공지 캘린더 (달의 날마다)", {"day": "date"}, _announce_month),
    Tx("STP0200R02", "그날 공지", {"date": "date"}, _announce_day),
    Tx("STP0200R03", "등록한 공지", {"deleted": "bool"}, _announce_rules),
    Tx("STP0200R04", "공지가 뜨는 날 (90일)", {"rule_id": "text", "day": "date"}, _announce_preview),
    Tx("STP0200R05", "공지 판 이력", {"rule_id": "text"}, _announce_history),
    Tx("STP0200R06", "날짜별 거래시간", {"hours_from": "date", "hours_deleted": "bool"}, _market_hours),
    Tx("STP0200R07", "거래시간 판 이력", {"trade_date": "date"}, _market_hours_history),
    Tx("STP0300R01", "업무 흐름 (흐름 → 단계)", {"keyword": "text"}, _flow_list),
    Tx("STP0300R02", "흐름을 맡는 화면", {"node": "text"}, _flow_screens),
    Tx("STP0400R01", "변경 소식", {"date_from": "date", "date_to": "date", "kind": "text", "keyword": "text"},
       _change_feed),
    Tx("STP0400R02", "변경 전문", {"key": "text"}, _change_detail),
    Tx("STP0400R03", "DB 변경 (테이블·컬럼·제약·코드)", {"key": "text"}, _change_db),
    Tx("STP0500R01", "업무 규칙 목록", {"keyword": "text", "used_only": "bool"}, _rule_index),
    Tx("STP0500R02", "규칙 전문", {"rule_id": "text"}, _rule_about),
    Tx("STP0500R03", "규칙을 쓰는 화면", {"rule_id": "text"}, _rule_screens),
    Tx("STP0600R01", "업무 용어", {"keyword": "text", "group": "text"}, _glossary),
    Tx("STP0600R03", "용어 뜻", {"term": "text"}, _term_about),
    Tx("STP0600R02", "용어가 쓰이는 화면", {"term": "text"}, _term_screens),
    Tx("STP0700R01", "시스템 상태", {}, _system_status),
    Tx("STP1100R01", "종목별 보유", {"day": "date"}, _holdings),
    Tx("STP1100R02", "예수금·주문가능금액", {}, _cash),
    Tx("STP1300R01", "종목별 주문가능", {}, _capacities),
    Tx("STP1300R02", "주문가능 판단", {"symbol": "text", "side": "text", "qty": "int", "limit_price": "int"},
       _order_check),
    Tx("STP1300R03", "종목 찾기 (원장 + 종목 마스터)", {}, _listed_symbols),
    Tx("STP1310R01", "바스켓 (처음 구성)", {"start": "text", "saved": "text"}, _basket_current),
    Tx("STP1310R02", "종목별 주문안", {"amount": "int", "side": "text", "basis": "text", "limit": "int",
                                   "basket": "text", "start": "text", "books": "text"}, _basket_plan),
    Tx("STP1310R03", "장부 금액 고르기", {"amount": "int"}, _basket_books),
    Tx("STP1310R04", "저장 바스켓 고르기", {}, _saved_baskets),
    Tx("STP1320R01", "바스켓 (처음 구성)", {"start": "text", "saved": "text"}, _basket_current),
    Tx("STP1320R02", "계좌별 주문안", {"amount": "int", "side": "text", "basis": "text", "basket": "text", "start": "text",
                                   "accounts": "text"}, _group_plan),
    Tx("STP1320R03", "참여 계좌 고르기", {}, _group_accounts),
    Tx("STP1320R04", "그룹 주문", {"date_from": "date", "date_to": "date"}, _group_list),
    Tx("STP1320R05", "그룹 주문의 계좌별 요청", {"group_key": "text"}, _group_members),
    Tx("STP1200R01", "주문·체결 블로터", {"day": "date"}, _blotter),
    Tx("STP1200R02", "주문의 접수와 체결별 결제, 나간 요청과 그 줄", {"client_id": "text"}, _order),
    Tx("STP1200R03", "채권 주문 (그날)", {"day": "date"}, _blotter_bonds),
    Tx("STP1200R04", "채권 주문의 체결", {"client_id": "text"}, _bond_order_fills),
    Tx("STP1200R05", "주문·체결 찾기 (바로 가기 창)", {"q": "text"}, _find_orders),
    Tx("STP2100R01", "대사 결과", {"date_from": "date", "date_to": "date", "kind": "text", "only_breaks": "bool"},
       _recon),
    Tx("STP2100R02", "날짜별 대사 요약", {"date_from": "date", "date_to": "date", "kind": "text"}, _recon_days),
    Tx("STP2110R01", "원장 점검 항목", {}, _integrity),
    Tx("STP2110R02", "점검 항목의 판정과 값 비교", {"title": "text"}, _integrity_rows),
    Tx("STP2200R01", "순자산 추이", {"date_from": "date", "date_to": "date"}, _nav),
    Tx("STP2210R01", "순자산 이력", {"date_from": "date", "date_to": "date"}, _nav_changes),
    Tx("STP2210R02", "기준일의 변동 상세", {"date": "date"}, _nav_bridge),
    Tx("STP2300R01", "종목별 기간 시세", {"date_from": "date", "date_to": "date", "period": "text"}, _price_symbols),
    Tx("STP2300R02", "종목의 기간별 종가", {"symbol": "text", "date_from": "date", "date_to": "date"}, _price_rows),
    Tx("STP2400R01", "영업일별 마감 점검 요약", {"date_from": "date", "date_to": "date"}, _close_days),
    Tx("STP2400R02", "영업일의 작업 단계별 상태", {"date": "date"}, _close_steps),
    Tx("STP6100R01", "월별 수익률", {"date_from": "date", "date_to": "date", "period": "text"}, _returns),
    Tx("STP6100R02", "월의 일별 수익률", {"month": "text", "date_from": "date", "date_to": "date"}, _return_days),
    Tx("STP3100R01", "원장 이벤트 목록", {"date_from": "date", "date_to": "date", "event_type": "text",
                                       "symbol": "text", "seq": "int"}, _events),
    Tx("STP3100R02", "이벤트의 보유·예수금 변동", {"seq": "int"}, _trace),
    Tx("STP3200R01", "분개를 만든 이벤트 목록", {"date_from": "date", "date_to": "date", "event_type": "text",
                                            "symbol": "text", "seq": "int", "book": "text"}, _journal_events),
    Tx("STP3200R02", "이벤트의 분개", {"seq": "int", "book": "text"}, _journal),
    Tx("STP3200R03", "장부 고르기", {"all": "text"}, _pick_ledger_books),
    Tx("STP3300R01", "시산표", {"day": "date", "book": "text"}, _trial),
    Tx("STP3301R01", "종목별 보조원장 (1100·1110)", {"day": "date", "book": "text"}, _subledger),
    Tx("STP3301R02", "종목의 장부금액 변동", {"symbol": "text", "day": "date", "book": "text"}, _subledger_moves),
    Tx("STP4500R01", "분개 모형", {}, _journal_templates),
    Tx("STP4500R02", "분개 모형 (차변·대변 줄)", {"code": "text", "version": "int"}, _journal_template_lines),
    Tx("STP4500R03", "분개 모형 이력", {"code": "text"}, _journal_template_history),
    Tx("STP4500R04", "계정과목", {}, _chart_accounts),
    Tx("STP4500R05", "계정 변경 이력", {"code": "text"}, _chart_account_history),
    Tx("STP4500R06", "계정을 쓰는 분개 모형 줄", {"code": "text"}, _chart_account_uses),
    Tx("STP3400R01", "계좌 요약", {}, _account),
    Tx("STP3400R02", "예수금 D+n", {}, _ladder),
    Tx("STP3400R03", "결제 예정", {}, _settlements),
    Tx("STP3400R04", "장부별 예치금", {"date_from": "date", "date_to": "date"}, _book_cash),
    Tx("STP3400R05", "장부 예치금 내역", {"book_id": "text", "date_from": "date", "date_to": "date"}, _book_cash_lines),
    Tx("STP3400R06", "장부 간 대체", {"move_from": "date", "move_to": "date"}, _book_moves),
    Tx("STP7100R03", "종목 목록 (시장 전 종목과 등록 종목)", {"date": "date", "market": "text", "sec_group": "text",
                                                   "state": "text", "keyword": "text", "registered_only": "bool",
                                                   "asset_class": "text"},
       _market),
    Tx("STP7100R04", "기준일의 종목 속성", {"symbol": "text", "date": "date"}, _market_one),
    Tx("STP7100R05", "종목 속성 변경 이력", {"symbol": "text", "date": "date"}, _market_history),
    Tx("STP7100R02", "종목에 적용되는 거래 기준", {"symbol": "text", "date": "date"}, _instrument_rules),
    Tx("STP7100R01", "등록 종목 (종목 찾기)", {}, _instruments),
    Tx("STP7100R06", "기준일의 종목 속성 (한 줄에 항목 하나)", {"symbol": "text", "date": "date"}, _market_form),
    Tx("STP7100R07", "채권 종목 (등록한 발행 조건)", {"date": "date", "keyword": "text"}, _bond_issues),
    Tx("STP7100R08", "채권 종목의 발행 조건과 거래 규칙 (한 줄에 항목 하나)", {"symbol": "text", "date": "date"}, _bond_terms),
    Tx("STP7102R01", "채권 현금흐름표 (회차별 이자·원금)", {"symbol": "text", "date": "date", "face": "int"}, _bond_cashflows),
    Tx("STP7102R02", "채권 종목의 발행 조건과 거래 규칙", {"symbol": "text", "date": "date"}, _bond_terms),
    Tx("STP1420R01", "채권 보유", {}, _bond_holdings),
    Tx("STP1420R02", "채권 보유 원장 (한 종목)", {"symbol": "text"}, _bond_moves),
    Tx("STP2310R01", "평가가격", {"date_from": "date", "date_to": "date", "symbol": "text", "status": "text"},
       _valuation_prices),
    Tx("STP1420R03", "장부별 채권 보유", {}, _bond_book_holdings),
    Tx("STP1420R04", "장부의 채권 전표 (한 장부·한 종목)", {"row_key": "text"}, _bond_book_entries),
    Tx("STP7101R01", "마스터 적재 기록", {"date_from": "date", "date_to": "date", "load_id": "int"}, _master_loads),
    Tx("STP7101R02", "적재에서 바뀐 종목", {"load_id": "int", "change": "text"}, _master_changes),
    Tx("STP7200R01", "공시를 내는 등록 종목", {}, _issuers),
    Tx("STP7110R01", "ETF와 기준일 (구성종목 적재)", {"date": "date", "etf": "text"}, _etf_pdf_loads),
    Tx("STP7110R02", "ETF 구성종목", {"load_id": "int"}, _etf_pdf_items),
    Tx("STP7300R01", "업종지수 (run이 받은 값)", {}, _indices),
    Tx("STP7300R02", "종목 현재가 대 최근 종가", {}, _symbol_quotes),
    Tx("STP7200R02", "기업개황 (DART)", {"symbol": "text"}, _company),
    Tx("STP7200R03", "최근 공시 (DART)", {"symbol": "text", "days": "int", "all": "bool"}, _filings),
    Tx("STP7200R04", "재무 요약 (DART 사업보고서)", {"symbol": "text"}, _financials),
    Tx("STP4300R01", "수수료·세금", {}, _fees),
    Tx("STP4300R02", "결제주기 규칙", {}, _settlement_rules),
    Tx("STP4300R03", "호가단위", {}, _ticks),
    Tx("STP4300R04", "휴장일", {}, _holidays),
    Tx("STP4300R05", "주문 검증 기준", {}, _risk),
    Tx("STP4300R06", "계좌 수수료율 이력", {}, _fee_rates),
    Tx("STP4400R01", "계좌 목록", {}, _accounts),
    Tx("STP4400R02", "계좌 상태 이력", {"account_id": "text"}, _account_status),
    Tx("STP4400R03", "계좌 배분 여부 이력", {"account_id": "text"}, _account_allocation_history),
    Tx("STP1400R01", "법인 목록", {}, _companies),
    Tx("STP1400R02", "법인 보유 합산", {"company_id": "text"}, _company_positions),
    Tx("STP1240R01", "채권 주문", {"date_from": "date", "date_to": "date"}, _bond_orders),
    Tx("STP1240R02", "채권 주문의 체결", {"client_id": "text"}, _bond_order_fills),
    Tx("STP1280R01", "단기금융 계약", {"day": "date", "kind": "text", "state": "text"}, _term_contracts),
    Tx("STP1280R02", "단기금융 거래 이력", {"holding_id": "text"}, _term_moves),
    Tx("STP1280R03", "단기금융 상품", {}, _term_product_list),
    Tx("STP1280R04", "자산현황 맞춰 본 회차", {"date_from": "date", "date_to": "date"}, _asset_recon_rounds),
    Tx("STP1280R05", "자산현황 묶음별 금액", {"round_key": "text"}, _asset_recon_rows),
    Tx("STP1220R01", "체결의 장부별 몫", {"date_from": "date", "date_to": "date", "symbol": "text", "book": "text"},
       _fill_allocations),
    Tx("STP1220R02", "주문지 줄의 배분 진행", {"date": "date", "request_key": "text"}, _line_progress),
    Tx("STP1220R03", "미배분 체결", {}, _unallocated_fills),
    Tx("STP1220R04", "배분 정정", {}, _fixes),
    Tx("STP1220R05", "받을 장부 고르기", {}, _fix_books),
    Tx("STP1220R06", "주문지별 배분", {"date": "date"}, _request_splits),
    Tx("STP1220R07", "배분 증빙", {"request_key": "text"}, _evidence),
    Tx("STP2120R01", "계좌와 장부 합 대사", {}, _book_recon),
    Tx("STP4410R01", "장부 등록 정보", {}, _book_master),
    Tx("STP4410R02", "배분 비율표", {}, _ratio_list),
    Tx("STP1400R05", "법인·계좌·장부 구조", {"company_id": "text", "account_id": "text", "book_id": "text"},
       _holding_structure),
    Tx("STP1400R06", "보유 명세 단위 (법인·계좌·장부별 합계)", {"company_id": "text", "account_id": "text",
                                                          "book_id": "text", "level": "text"}, _holding_unit_list),
    Tx("STP1400R07", "보유 명세 (고른 단위의 종목별 보유)", {"company_id": "text", "account_id": "text",
                                                       "book_id": "text", "level": "text"}, _holding_detail),
    Tx("STP4421R01", "법인 정보 이력", {"company_id": "text"}, _company_profiles),
    Tx("STP4420R01", "법인 목록", {}, _companies),
    Tx("STP4420R02", "전체 계좌 (지금 법인)", {"company_id": "text"}, _mapping_accounts),
    Tx("STP4420R03", "법인에 매핑된 계좌", {"company_id": "text"}, _mapped_accounts),
    Tx("STP4420R04", "계좌 목록 (법인·장부 수)", {}, _mapping_account_list),
    Tx("STP4420R05", "계좌 법인의 전체 장부", {"account_id": "text"}, _company_books),
    Tx("STP4420R06", "계좌에 매핑된 장부", {"account_id": "text"}, _account_books),
    Tx("STP4700R01", "기관 목록", {}, _institutions),
    Tx("STP4700R02", "기관 식별자 이력", {"inst_id": "text"}, _institution_part(q.institution_ids)),
    Tx("STP4700R03", "기관명·역할 이력", {"inst_id": "text"}, _institution_part(q.institution_history)),
    Tx("STP4700R04", "기관에 연결된 종목·법인·계좌", {"inst_id": "text"}, _institution_part(q.institution_links)),
    Tx("STP4701R01", "기관 외부 적재", {"load_id": "int"}, _institution_loads),
    Tx("STP4701R02", "기관 적재 차이", {"load_id": "int"}, _institution_load_items),
    Tx("STP5300R01", "투자 지침 목록", {}, _guides),
    Tx("STP5300R02", "지침의 오늘 한도", {"guide_id": "text"}, _guide_limits),
    Tx("STP5300R03", "지침의 한도 변경 이력", {"guide_id": "text"}, _guide_history),
    Tx("STP5300R04", "지침이 매핑된 계좌", {"guide_id": "text"}, _guide_accounts),
    Tx("STP5300R05", "계좌별 지침 매핑", {}, _account_guides),
    Tx("STP5300R06", "계좌의 한도 사용", {"account_id": "text"}, _limit_status),
    Tx("STP5300R07", "한도 종류", {}, _limit_kinds),
    Tx("STP5300R08", "장부별 지침", {}, _book_budget_list),
    Tx("STP5300R09", "장부의 한도와 지금 사용", {"book_id": "text"}, _book_budget_usage),
    Tx("STP5300R10", "지침별 목표 자산배분", {}, _target_guides),
    Tx("STP5300R11", "지침의 오늘 목표", {"guide_id": "text"}, _target_rows),
    Tx("STP5300R12", "지침의 목표 변경 이력", {"guide_id": "text"}, _target_history),
    Tx("STP1120R01", "자산군 비중 대 목표", {}, _alloc_classes),
    Tx("STP1120R02", "자산군에 담긴 종목", {"class_code": "text"}, _alloc_members),
    Tx("STP1120R03", "리밸런싱 주문안", {"scope": "text"}, _alloc_plan),
    Tx("STP1120R04", "종목별 비중 대 목표", {}, _alloc_symbols),
    Tx("STP1120R05", "자산군의 종목 목표", {"class_code": "text"}, _alloc_symbol_targets),
    Tx("STP1120R06", "정기 리밸런싱 일정", {}, _rebalance_schedule),
    Tx("STP1120R07", "리밸런싱 실행 이력", {}, _rebalance_runs),
    Tx("STP4310R01", "자산군과 상세분류", {}, _asset_classes),
    Tx("STP8100R01", "전략", {}, _strategies),
    Tx("STP8100R02", "전략 버전", {"strategy_id": "text"}, _strategy_versions),
    Tx("STP8100R03", "규칙", {"strategy_id": "text"}, _strategy_rules),
    Tx("STP8100R04", "승인 이력", {"strategy_id": "text"}, _strategy_events),
    Tx("STP8300R01", "오늘의 신호", {}, _signals),
    Tx("STP8300R02", "주문안", {"strategy_id": "text"}, _signal_lines),
    Tx("STP8300R03", "근거", {"strategy_id": "text"}, _signal_inputs),
    Tx("STP8300R04", "전략 주문", {}, _strategy_orders),
    Tx("STP4310R02", "종목별 자산군", {}, _asset_symbols),
    Tx("STP4310R03", "종목의 자산군 이력", {"symbol": "text"}, _asset_history),
    Tx("STP4310R04", "자산군의 상세분류", {"class_code": "text"}, _asset_subclasses),
    Tx("STP5400R01", "공시 보고 사건", {}, _disclosure_events),
    Tx("STP5400R02", "사건의 계산 근거", {"event_no": "text"}, _disclosure_basis),
    Tx("STP5400R03", "사건의 처리 이력", {"event_no": "text"}, _disclosure_history),
    Tx("STP5400R04", "공시 기준선", {}, _disclosure_rules),
    Tx("STP5400R05", "기준선 이력", {"rule_code": "text"}, _disclosure_rule_history),
    Tx("STP5400R06", "보유 목적별 기한", {"rule_code": "text"}, _disclosure_dues),
    Tx("STP5400R07", "법인 보유 목적", {}, _hold_purposes),
    Tx("STP5400R08", "특별관계자 보유", {}, _related_holdings),
    Tx("STP4600R01", "코드 그룹 목록", {}, _code_groups),
    Tx("STP4610R01", "용어 사전", {}, _terms),
    Tx("STP4610R02", "코드 만들어 보기", {"name": "text"}, _terms_try),
    Tx("STP4610R03", "자동 채번 미리보기", {"kind": "text", "name": "text", "group_id": "text"}, _terms_preview),
    Tx("STP4600R02", "그룹의 코드", {"group_id": "text"}, _codes),
    Tx("STP1210R01", "주문 작성과 보낸 요청", {"order_date": "date", "lines": "text", "picked": "text"}, _order_lines_simple),
    Tx("STP1210R02", "선택 묶음 검증", {"order_date": "date", "lines": "text", "picked": "text"}, _order_set),
    # STP-1230 장부 배분 주문: 주식 주문과 같은 줄·검증·이력에 장부와 비율표를 더해요 (R-120, 12/1 사용자 결정)
    Tx("STP1230R01", "장부 배분 주문 작성과 보낸 요청", {"order_date": "date", "lines": "text", "picked": "text", "ratio": "text"}, _order_lines),
    Tx("STP1230R02", "선택 묶음 검증", {"order_date": "date", "lines": "text", "picked": "text"}, _order_set),
    Tx("STP1230R04", "고른 줄의 장부 배분", {"alloc": "text", "qty": "int", "symbol": "text", "side": "text",
                                       "basis": "text"}, _line_books),
    Tx("STP1230R05", "장부 고르기", {"symbol": "text"}, _pick_books),
    Tx("STP1230R06", "배분 비율표 고르기", {}, _pick_ratios),
    Tx("STP5100R01", "결재할 요청", {"status": "text", "trade_date": "date", "picked": "text"}, _approval_requests),
    Tx("STP5100R02", "선택 묶음 검증 (승인 기준)", {"status": "text", "trade_date": "date", "picked": "text"},
       _approval_set),
    Tx("STP5100R03", "결재·전송 이력", {"request_key": "text"}, _approval_history),
    Tx("STP5100R04", "요청의 줄", {"request_key": "text"}, _request_lines),
    Tx("STP5100R05", "요청의 장부 배분", {"request_key": "text"}, _request_books),
    Tx("STP5100R06", "채권 결재 요청", {"status": "text", "trade_date": "date"}, _approval_bonds),
    Tx("STP5101R01", "요청의 줄 (넓게)", {"request_key": "text"}, _request_wide),
    Tx("STP5101R02", "결재·전송 이력", {"request_key": "text"}, _approval_history),
    Tx("STP5200R01", "사용자", {}, _app_users),
    Tx("STP5200R02", "결재 권한 이력", {"user_id": "text"}, _user_rights),
    Tx("STP5200R03", "사용자의 화면 권한", {"user_id": "text"}, _user_screens),
    Tx("STP5200R04", "사용자의 권한 그룹 이력", {"user_id": "text"}, _user_role_history),
    Tx("STP5200R05", "권한 그룹", {}, _screen_roles),
    Tx("STP5200R06", "그룹의 화면 권한", {"role_id": "text"}, _role_screen_rows),
    Tx("STP5200R07", "전체 사용자 (그룹 배정 여부)", {"role_id": "text"}, _role_all_users),
    Tx("STP5200R08", "그룹 사용자", {"role_id": "text"}, _role_members),
    Tx("STP8200R01", "전략 실험", {}, _lab_runs),
    Tx("STP8200R02", "실험 순자산", {"run_id": "text"}, _lab_navs),
    Tx("STP8200R03", "실험 체결", {"run_id": "text"}, _lab_fills),
    Tx("STP9100R01", "AI 작업", {"date_from": "date", "date_to": "date", "kind": "text", "status": "text"}, _ai_jobs),
    Tx("STP9100R02", "AI 작업 결과", {"job_date": "date", "job_no": "int"}, _ai_job_result),
    Tx("STP9100R05", "간편 AI의 답", {"job_date": "date", "job_no": "int"}, _quick_answer),
    Tx("STP9100R03", "AI 작업의 호출", {"job_date": "date", "job_no": "int"}, _ai_job_calls),
    Tx("STP9100R04", "실행 요청의 주문안", {"job_date": "date", "job_no": "int"}, _ai_job_plan),
    Tx("STP9200R01", "AI 도구", {}, _ai_tools),
    Tx("STP9500R01", "개발 요청", {"date_from": "date", "date_to": "date", "stage": "text", "mine": "bool"}, _dev_mine),
    Tx("STP9500R02", "요청서", {"request_no": "int"}, _dev_request_doc),
    Tx("STP9500R03", "진행·증적", {"request_no": "int"}, _dev_trail_doc),
    Tx("STP9510R01", "개발 관리 요청 목록", {"date_from": "date", "date_to": "date", "stage": "text"}, _dev_queue),
    Tx("STP9510R02", "요청서", {"request_no": "int"}, _dev_request_doc_it),
    Tx("STP9510R03", "AI 해석서", {"request_no": "int"}, _dev_interpretation_doc),
    Tx("STP9510R04", "진행·증적", {"request_no": "int"}, _dev_trail_it),
    Tx("STP9200R02", "도구를 주는 작업", {"name": "text"}, _ai_tool_kinds),
    Tx("STP9200R03", "블록 카탈로그", {}, _ai_blocks),
    Tx("STP9200R04", "블록을 쓰는 전략", {"block_code": "text"}, _ai_block_users),
    Tx("STP9200R05", "블록 요청서", {"status": "text"}, _block_requests),
    Tx("STP9200R06", "요청서에 모인 문장", {"request_id": "text"}, _block_links),
    Tx("STP9200R07", "요청서 처리 이력", {"request_id": "text"}, _block_history),
    Tx("STP9300R01", "법인 AI 설정", {}, _ai_settings),
    Tx("STP9300R02", "법인 AI 설정 이력", {"company_id": "text"}, _ai_setting_history),
    Tx("STP9300R03", "킬 스위치", {}, _ai_kill),
    Tx("STP9300R04", "자동 실행 위임", {}, _mandates),
    Tx("STP9300R05", "위임 이력", {"mandate_id": "text"}, _mandate_history),
    Tx("STP9300R06", "위임 주문", {"mandate_id": "text"}, _mandate_orders),
    Tx("STP9300R07", "소스 반출", {}, _ai_source_tx),
    Tx("STP9310R01", "AI 호출 기록", {"date_from": "date", "date_to": "date", "kind": "text", "outcome": "text"},
       _ai_calls),
    Tx("STP9310R02", "보낸 내용", {"call_id": "int"}, _ai_call_sent),
    Tx("STP9310R03", "부른 도구", {"call_id": "int"}, _ai_call_tools),
    Tx("STP9310R04", "MCP 호출 기록", {"date_from": "date", "date_to": "date", "outcome": "text"}, _mcp_calls),
    Tx("STP9310R05", "MCP 내보낸 결과", {"call_id": "int"}, _mcp_call_sent),
    Tx("STP9400R01", "작업 종류별 모델", {}, _ai_models),
    Tx("STP9400R02", "모델 변경 이력", {"kind": "text"}, _ai_model_history),
    Tx("STP9400R03", "회귀 시험", {}, _ai_checks),
    Tx("STP9400R04", "회귀 시험 결과", {"job_date": "date", "job_no": "int"}, _ai_check_rows),
    Tx("STP9400R05", "AI 한도", {}, _ai_limits),
    Tx("STP9400R06", "AI 사용량", {"date_from": "date", "date_to": "date"}, _ai_usage),
    Tx("STP9400R07", "AI 작업자", {}, _ai_workers),
    Tx("STP9400R08", "키·설치", {}, _ai_keys),
]}


ASSET_PARAM = "_asset"   # 자산 탭(화면의 assets): "묶음번호:열" — 트랜잭션 조건이 아니라 결과를 거르는 값


def run_tx(tx_id: str, ctx: TxContext, raw: dict) -> TxResult:
    tx = TRANSACTIONS.get(tx_id)
    if tx is None:
        raise TxError(f"없는 트랜잭션: {tx_id}")
    raw = dict(raw)
    asset = raw.pop(ASSET_PARAM, None)
    unknown = set(raw) - set(tx.params)
    if unknown:
        raise TxError(f"{tx_id}에 없는 조회조건: {', '.join(sorted(unknown))}")
    params = {}
    for name, kind in tx.params.items():
        v = raw.get(name)
        if v in (None, ""):
            continue
        try:
            params[name] = COERCE[kind](v)
        except (TypeError, ValueError) as e:
            raise TxError(f"{name} 값이 올바르지 않아요: {v}") from e
    res = tx.run(ctx, params)
    datasets = res.datasets
    if asset:
        datasets = by_asset_group(ctx.conn, datasets, asset)
    return TxResult({k: _with_numbers(ctx, ds) for k, ds in datasets.items()}, res.meta)


def by_asset_group(conn, datasets: dict[str, Dataset], asset: str) -> dict[str, Dataset]:
    """자산 탭 (12/17 화면 원칙: 조회·종목·결재·대사는 한 화면에 자산 탭): 그리드가 정한 열(`asset_col`)로 그 묶음의 줄만 남겨요.

    열이 상품 유형(…asset_type)이면 그 값으로, 아니면 종목코드로 보고 종목(instruments)의 상품 유형으로 가려요.
    상품 유형을 모르는 줄(예수금 같은 계좌 공통 줄, 빈 칸)은 어느 탭에서나 남겨요. 묶음 0은 전체라 거르지 않아요.
    """
    from .. import asset_catalog
    group, _, col = str(asset).partition(":")
    try:
        group_no = int(group)
    except ValueError:
        raise TxError(f"자산 탭 값이 올바르지 않아요: {asset}") from None
    if group_no == 0:
        return datasets
    if group_no not in {g.group_no for g in asset_catalog.GROUPS} or not col:
        raise TxError(f"자산 탭 값이 올바르지 않아요: {asset}")
    types = {str(t.asset_type) for t in asset_catalog.TYPES if t.group_no == group_no}
    out = {}
    for name, ds in datasets.items():
        if col not in ds.columns:
            out[name] = ds
            continue
        i = ds.columns.index(col)
        if col.endswith("asset_type"):   # 여러 유형에 걸친 줄은 "STOCK,ETF"처럼 써요: 하나라도 그 묶음이면 남아요
            kind = {r[i]: (r[i] if r[i] is None or not any(t in types for t in str(r[i]).split(","))
                           else next(t for t in str(r[i]).split(",") if t in types)) for r in ds.rows}
        else:
            codes = sorted({r[i] for r in ds.rows if r[i]})
            kind = dict(conn.execute("select symbol, asset_type from instruments where symbol = any(%s)",
                                     (codes,)).fetchall()) if codes else {}
        out[name] = Dataset(ds.columns, tuple(r for r in ds.rows if kind.get(r[i]) is None or str(kind[r[i]]) in types))
    return out


_REQUEST_KEY = re.compile(r"^(?P<day>\d{8})-(?P<rno>\d+)$")


def _with_numbers(ctx: TxContext, ds: Dataset) -> Dataset:
    """화면 표기 규칙(12/1 사용자): 날마다 매기는 번호는 날짜를 따로 두고 글자 + 4자리(+ 하이픈 2자리)로.
    원장·OMS의 키(체결 ID, 주문 ID, 요청 키)는 링크·증권사 대조에 그대로 두고, 보이는 번호 칸을 더해요.
      exec_id → exec_no E0001-01, ref_id(체결이면) → ref_no, client_id S20261120-0001 → order_seq S0001,
      request_no(+ line_no) → request_label R0001(-01), request_key 20261120-1 → request_day + request_label."""
    cols = ds.columns
    add: list[tuple[str, object]] = []
    labels = {}
    if ("exec_id" in cols or "ref_id" in cols) and ds.rows:
        try:
            labels = _exec_labels(ctx)
        except Exception:   # noqa: BLE001 - 원장을 읽지 못하는 화면(원장 내부 대사)도 열려야 해요: 번호 없이 ID 그대로
            labels = {}
    if "exec_id" in cols and "exec_no" not in cols:
        i = cols.index("exec_id")
        add.append(("exec_no", lambda r, i=i: labels.get(r[i], (None, r[i]))[1] if r[i] else None))
    if "ref_id" in cols and "ref_no" not in cols:
        i = cols.index("ref_id")
        add.append(("ref_no", lambda r, i=i: labels.get(r[i], (None, r[i]))[1] if r[i] else None))
    if "client_id" in cols and "order_seq" not in cols:
        i = cols.index("client_id")
        from ..numbering import order_number
        add.append(("order_seq", lambda r, i=i: order_number(r[i])))
    if "request_label" not in cols:
        if "request_no" in cols:
            i, j = cols.index("request_no"), cols.index("line_no") if "line_no" in cols else None
            from ..numbering import request_number
            add.append(("request_label", lambda r, i=i, j=j: request_number(r[i], r[j] if j is not None else None)))
        elif "request_key" in cols:
            i = cols.index("request_key")
            from ..numbering import request_number

            def label(r, i=i):
                m = _REQUEST_KEY.match(r[i] or "")
                return request_number(int(m["rno"])) if m else r[i]

            def day(r, i=i):
                m = _REQUEST_KEY.match(r[i] or "")
                return dt.datetime.strptime(m["day"], "%Y%m%d").date() if m else None  # noqa: DTZ007
            add += [("request_day", day), ("request_label", label)]
    if not add:
        return ds
    return Dataset(cols + tuple(n for n, _ in add), tuple(r + tuple(f(r) for _, f in add) for r in ds.rows))


def _example_params(screen, grid, rows: dict[str, list[dict]]) -> dict:
    """Values for required conditions: the default, else the same-named column of a loaded grid, else 1."""
    out = {}
    tx = TRANSACTIONS[grid.tx]
    for c in screen.conditions:
        if not c.required or c.name not in tx.params:
            continue
        seen = next((r[0][c.name] for r in rows.values() if r and c.name in r[0]), None)
        out[c.name] = c.default or seen or (1 if tx.params[c.name] == "int" else None)
    return out


def output_problems(screens, ctx: TxContext, lookups=None) -> list[str]:
    """Run every grid's transaction and check that the dataset it names has every column the grid shows.

    The static validator checks definitions against the schema; this checks them
    against what the services really return. Master grids are run with the first
    row of their master grid, so a database with some data is needed.
    """
    errs, cache = [], {}
    from .definitions import STEP_STATES
    for s in screens.values():
        rows: dict[str, list[dict]] = {}
        # input grids after the rest (they borrow values), details last (a list of requests can be an input grid)
        for g in sorted(s.grids, key=lambda g: {"input": 1, "master": 2}.get(g.load, 0)):
            params = {}
            if g.load == "input":
                params = _example_params(s, g, rows)
                if g.draft and ctx.books.instruments:   # 쓴 줄 그리드는 줄이 있어야 행이 나와요 (12/6: 보낸 요청은 보이지 않아요)
                    params[g.draft["param"]] = f"N1:{sorted(ctx.books.instruments)[0]}:BUY:1:"
            if g.load == "master":
                first = (rows.get(g.master) or [None])[0]
                if first is None:
                    errs.append(f"{s.id} {g.id}: 마스터 {g.master}에 행이 없어 확인하지 못했어요")
                    continue
                params = {p: first[c] for p, c in g.link.items()}
            key = (g.tx, tuple(sorted(params.items())))
            if key not in cache:
                cache[key] = run_tx(g.tx, ctx, params)
            res = cache[key]
            ds = res.datasets.get(g.dataset)
            if ds is None:
                errs.append(f"{s.id} {g.id}: {g.tx}에 데이터셋 {g.dataset}이 없어요")
                continue
            missing = [c.name for c in g.columns if c.name not in ds.columns]
            if missing:
                errs.append(f"{s.id} {g.id}: {g.tx}.{g.dataset}에 없는 열 {', '.join(missing)}")
            for col in g.columns:   # a 추세선 draws a run of numbers, nothing else
                if col.display == "spark" and col.name in ds.columns:
                    i = ds.columns.index(col.name)
                    if any(not isinstance(r[i], (list, tuple)) for r in ds.rows):
                        errs.append(f"{s.id} {g.id}.{col.name}: 추세선 열의 값이 숫자열이 아니에요")
                if col.display == "steps" and col.name in ds.columns:   # 진행 단계: one known state a step
                    i = ds.columns.index(col.name)
                    if any(not isinstance(r[i], (list, tuple)) or len(r[i]) != len(col.steps)
                           or not set(r[i]) <= STEP_STATES for r in ds.rows):
                        errs.append(f"{s.id} {g.id}.{col.name}: 진행 단계 열의 값이 단계 수만큼의 상태 목록이 아니에요")
            for c in g.link.values():
                if c not in (rows.get(g.master) or [{}])[0]:
                    errs.append(f"{s.id} {g.id}: 마스터 {g.master}에 연결 열 {c}가 없어요")
            for k in g.meta:
                if k not in res.meta:
                    errs.append(f"{s.id} {g.id}: {g.tx}가 주지 않는 상태값 {k}")
            rows[g.id] = ds.records()
    used = [(x.lookup, x.lookup_params) for s in screens.values()
            for x in [*s.conditions, *(f for g in s.grids for b in g.actions for f in b.fields)] if x.lookup]
    if used and lookups is None:
        from .definitions import load_lookups
        lookups = load_lookups()
    for name, params in used:   # 찾기 팝업: the list really has the columns the popup shows
        lk = lookups.get(name)
        if lk is None:
            errs.append(f"찾기 {name}: 정의가 없어 확인하지 못했어요")
            continue
        key = (lk.tx, tuple(sorted(params.items())))
        if key not in cache:
            cache[key] = run_tx(lk.tx, ctx, dict(params))
        ds = cache[key].datasets.get("main")
        missing = [c.name for c in lk.columns if ds is None or c.name not in ds.columns]
        if missing:
            errs.append(f"찾기 {name}: {lk.tx}에 없는 열 {', '.join(missing)}")
    return errs
