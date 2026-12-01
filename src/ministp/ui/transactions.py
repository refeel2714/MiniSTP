"""Read transactions by id. Every one only reads; the DB session is read-only too."""
import datetime as dt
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

    @cached_property
    def books(self) -> Books:
        from ..master import Listing, MasterError, latest_listing
        try:
            listing = latest_listing(self.master_dir, self.today) if self.master_dir else Listing()
        except (MasterError, OSError, ValueError):   # 화면은 계속 열리고, 원장에 없는 종목만 찾지 못해요
            listing = Listing()
        return load_books(self.conn, self.calendar, self.fees, self.account_id, listing=listing)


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


COERCE = {"date": _date, "text": str, "int": int, "bool": lambda v: v in (True, "true", "1", "on", 1)}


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


def _recon(c: TxContext, p) -> TxResult:
    return TxResult({"main": q.recon_history(c.conn, p.get("date_from"), p.get("date_to"),
                                             p.get("kind") or "DAILY_RECON", bool(p.get("only_breaks")),
                                             c.account_id)})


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
        return TxResult({"main": q.close_steps(c.conn, c.calendar, c.fees, c.today, p["date"], c.account_id)})
    except KeyError as e:
        raise TxError(e.args[0]) from e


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


def _journal_events(c: TxContext, p) -> TxResult:
    return TxResult({"main": q.journal_events(c.conn, p.get("date_from"), p.get("date_to"),
                                              p.get("event_type"), p.get("symbol"), p.get("seq"), c.account_id)})


def _journal(c: TxContext, p) -> TxResult:
    if p.get("seq") is None:
        raise TxError("seq가 필요해요")
    try:
        journal, balanced = q.event_journal(c.conn, p["seq"], c.account_id)
    except KeyError as e:
        raise TxError(str(e)) from e
    return TxResult({"journal": journal}, {"balanced": balanced})


def _trial(c: TxContext, p) -> TxResult:
    ds, meta = q.trial_balance(c.conn, p.get("day") or c.today, c.account_id)
    return TxResult({"main": ds}, meta)


def _subledger(c: TxContext, p) -> TxResult:
    ds, meta = q.fvpl_subledger(c.books.ledger, c.conn, p.get("day") or c.today, c.account_id)
    return TxResult({"main": ds}, meta)


def _subledger_moves(c: TxContext, p) -> TxResult:
    return TxResult({"main": q.symbol_cost_moves(c.conn, p["symbol"], p.get("day") or c.today, c.account_id)})


def _journal_templates(c: TxContext, p) -> TxResult:
    return TxResult({"main": q.journal_templates()})


def _journal_template_lines(c: TxContext, p) -> TxResult:
    if not p.get("code"):
        raise TxError("분개 모형 코드가 필요해요")
    try:
        company = c.conn.execute("select company_id from trading_accounts where account_id = %s",
                                 (c.account_id,)).fetchone()
        lines, meta = q.journal_template_lines(p["code"], c.conn, company[0] if company else None, c.today)
    except KeyError as e:
        raise TxError(e.args[0]) from e
    return TxResult({"main": lines}, meta)


def _instruments(c: TxContext, p) -> TxResult:
    return TxResult({"main": q.instrument_master(c.books)})


def _market(c: TxContext, p) -> TxResult:
    ds, meta = q.market_instruments(c.conn, p.get("date"), p.get("market"), p.get("sec_group"), p.get("state"),
                                    p.get("keyword"), p.get("registered_only", False))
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
    """바스켓의 처음 구성 (R-97): 보유 전체, 비중 상위 20종목, 빈 바스켓 가운데 조회조건으로 골라요."""
    from ..basket import current_weights
    pf = _basket_portfolio(c)
    now = current_weights(pf)
    rows = tuple((t.symbol, pf.instruments[t.symbol].name if t.symbol in pf.instruments else "",
                  pf.instruments[t.symbol].asset_type.value if t.symbol in pf.instruments else "",
                  now.get(t.symbol), t.weight, pf.prices.get(t.symbol), t.weight)
                 for t in _starting(pf, p))
    return TxResult({"main": Dataset(("symbol", "instrument_name", "asset_type", "current_weight", "target_weight",
                                      "price", "start_weight"), rows)}, {"basis": pf.price_basis or "가격 없음"})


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
                "qty", "amount", "actual_weight", "weight_gap", "costs", "post_weight", "ok", "check_text", "line")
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
            {"basis": pf.price_basis or "가격 없음", "ok": False, "limit": _weight_text(
                Decimal(str(p["limit"])) if p.get("limit") not in (None, "") else pf.guide.weight_pct,
                p.get("limit") not in (None, "")), "zero": "없음"})
    side = (p.get("side") or "BUY").upper()
    if side not in BASKET_SIDES:
        raise TxError(f"매매구분은 BUY 또는 SELL이에요: {side}")
    basis = BASKET_BASES.get(p.get("basis") or "현재가 지정가")
    if basis is None:
        raise TxError(f"주문가 기준은 {', '.join(BASKET_BASES)} 가운데 하나예요")
    try:
        from ..fee_rates import for_account
        r = simulate(pf, targets, p.get("amount") or 0, Side(side), PriceBasis(basis),
                     for_account(c.conn, c.fees, c.account_id).on(c.today),
                     Decimal(str(p["limit"])) if p.get("limit") not in (None, "") else None)
    except BasketError as e:
        raise TxError(str(e)) from e
    lines = tuple((ln.symbol, ln.name, ln.asset_type, ln.order_price, f"호가 {ln.tick:,}원" if ln.tick else "",
                   "지정가" if ln.limit_price else ("시장가" if ln.order_price else ""), ln.target_amount, ln.qty,
                   ln.amount, ln.actual_weight, ln.weight_gap, ln.commission + ln.taxes, ln.post_weight,
                   not ln.blocked, issue_text(ln.issues),
                   f"{ln.symbol}:{side}:{ln.qty}:{ln.limit_price or ''}:BK" if ln.qty > 0 else None)
             for ln in r.lines)
    zero = [ln for ln in r.lines if ln.qty == 0 and ln.weight > 0]   # 배분 금액이 1주 값에 못 미친 줄
    summary = ((r.total_amount, r.allocated, r.leftover, r.commission + r.taxes, r.required_cash, r.available_cash,
                r.ok, issue_text(r.issues) if r.issues else ("결재로 넘길 수 있어요" if r.ok else "검사에 걸린 종목이 있어요")),)
    return TxResult({"main": Dataset(PLAN_COLUMNS, lines), "summary": Dataset(SUMMARY_COLUMNS, summary)},
                    {"basis": pf.price_basis or "가격 없음", "ok": r.ok,
                     "limit": _weight_text(r.weight_limit, p.get("limit") not in (None, "")),
                     "zero": f"{len(zero)}종목, 배분 금액 {sum(ln.target_amount for ln in zero):,}원" if zero else "없음"})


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


def _company_accounts(c: TxContext, p) -> TxResult:
    if not p.get("company_id"):
        raise TxError("법인 ID가 필요해요")
    return TxResult({"main": q.company_accounts(c.conn, p["company_id"])})


def _company_erp_codes(c: TxContext, p) -> TxResult:
    if not p.get("company_id"):
        raise TxError("법인 ID가 필요해요")
    return TxResult({"main": q.company_erp_codes(c.conn, p["company_id"])})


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
        try:
            qty, price = int(bits[3]), int(bits[4]) if bits[4] else None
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
        out.append(DraftLine(bits[0], Line(bits[1], Side(bits[2].upper()), qty, price), group, alloc))
    if len({d.key for d in out}) != len(out):
        raise TxError("주문 줄 번호가 겹쳐요")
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
    drafts = parse_lines(p.get("lines"))
    picked = set(picked_keys(p.get("picked")))
    state = approval.account_state(c.books, c.today)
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
                      "request_key", "group", "alloc", "alloc_spec", "alloc_basis")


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
    """STP-1210 주문 작성: 화면에서 쓴 줄(저장 전)과 이 계좌의 오늘 이후 요청의 줄. 체크한 줄의 묶음 결과도 함께."""
    from .. import approval
    state, drafts, chosen, alone, together, _ = _drafts_checked(c, p)
    from ..allocation import books as list_books, ratio_split, ratios as list_ratios, uses_allocation
    from ..ledger import Side
    book_names = {b.book_id: b.name for b in list_books(c.conn, account_id=c.account_id)}
    ratio = _order_ratio(c, p)
    by_key = {ln.item.key: ln for ln in together.lines}
    rows = []
    for d in drafts:
        a, inst = alone[d.key], state.instruments.get(d.line.symbol)
        t = by_key.get(d.key)
        by_ratio = ratio is not None and not d.alloc and d.line.side is Side.BUY
        cells = _alloc_cells(ratio_split(ratio, d.line.qty), book_names, ratio) if by_ratio \
            else _alloc_cells(d.alloc, book_names)
        rows.append((d.key, True, d.line.symbol, inst.name if inst else "", inst.asset_type.value if inst else "",
                     d.line.side.value, "지정가" if d.line.limit_price else "시장가", d.line.qty, d.line.limit_price,
                     a.item.amount if a.item.ref_price else None, check_short(a.alone),
                     check_line(t) if t else NOT_PICKED, DRAFT, None,
                     "BASKET" if d.group else "SINGLE", None, None, d.group or None, *cells))
    from ..allocation import line_books
    all_ratios = {r.ratio_id: r for r in list_ratios(c.conn, c.account_id)}
    basis = {(td, rno, lno): rid for td, rno, lno, rid in c.conn.execute(
        "select distinct a.trade_date, a.request_no, a.line_no, a.ratio_id from order_request_allocations a"
        " join order_requests q using (trade_date, request_no) where q.account_id = %s and a.trade_date >= %s"
        " and a.ratio_id is not null", (c.account_id, c.today))}
    for r in sorted(approval.requests(c.conn, account_id=c.account_id, from_date=c.today),
                    key=lambda r: r.key, reverse=True):
        split = line_books(c.conn, r.trade_date, r.request_no)
        for ln in r.lines:
            inst = state.instruments.get(ln.symbol)
            price = ln.limit_price or state.prices.get(ln.symbol)
            rows.append((f"{r.key}:{ln.line_no}", False, ln.symbol, inst.name if inst else "",
                         inst.asset_type.value if inst else "", ln.side.value, "지정가" if ln.limit_price else "시장가",
                         ln.qty, ln.limit_price, ln.qty * price if price else None, "", "보낸 요청",
                         _line_status(r, ln), r.request_no, r.order_type, ln.line_no, str(r.key), None,
                         *_alloc_cells(split.get(ln.line_no), book_names,
                                       all_ratios.get(basis.get((r.trade_date, r.request_no, ln.line_no))))))
    user, rights = _who(c)
    lock = _write_lock(c, user, rights)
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
    day = approval.order_day(c.calendar, dt.datetime.combine(c.today, dt.datetime.now().time()))
    acct = c.conn.execute("select a.account_id || ' ' || a.alias || coalesce(' · ' || co.alias, '') from trading_accounts a"
                          " left join companies co using (company_id) where a.account_id = %s", (c.account_id,)).fetchone()
    meta = {"account": acct[0] if acct else c.account_id, "order_date": day.isoformat(), "user": user,
            "request_lock": lock, "send_lock": send, "ratio": None}     # 배분을 쓰지 않는 계좌는 비율표 표시도 없어요
    if uses_allocation(c.conn, c.account_id):
        meta["ratio"] = (f"{ratio.name} ({ratio.text(book_names)})" if ratio else "안 씀 (장부를 정하지 않은 매수 줄은 기본 장부)")
    return TxResult({"main": Dataset(ORDER_LINE_COLUMNS, tuple(rows))}, meta)


def _order_lines_simple(c: TxContext, p) -> TxResult:
    """STP-1210 주식 주문: 장부를 고르지 않아요. 배분을 쓰는 계좌는 매수 줄이 계좌 기본 비율표로 나뉘고 머리에 그 이름만."""
    res = _order_lines(c, {k: v for k, v in p.items() if k != "ratio"})
    from ..allocation import default_ratio, uses_allocation
    if uses_allocation(c.conn, c.account_id):
        r = default_ratio(c.conn, c.account_id)
        res.meta["ratio"] = r.name if r else "없음 (기본 장부)"
    return res


def _order_set(c: TxContext, p) -> TxResult:
    """STP-1210 선택 묶음 검증: 체크한 줄 + 이미 잡힌 요청(결재 대기·승인 후 미전송)."""
    from .. import approval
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
    return _set_result(together, rows, len(chosen))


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


def _approval_requests(c: TxContext, p) -> TxResult:
    """STP-5100 결재할 요청: 요청 한 건이 한 행(바스켓도 한 행). 체크한 요청을 승인하면 어떻게 되는지도."""
    from .. import approval
    state, reqs, chosen_reqs, alone, together = _approvals_checked(c, p)
    picked_pending = {str(r.key) for r in chosen_reqs if r.status == "PENDING"}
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
                     (NOT_PICKED if r.status == "PENDING" else ""), r.status, r.approved_by, r.last_reason))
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
                                      "alone", "together", "status", "approved_by", "last_reason"), tuple(rows))},
                    {"user": user, "approve_lock": lock, "reject_lock": reject, "cancel_lock": cancel})


def _answer(ln) -> str:
    """증권사 답 (R-103): 접수, 거부, 결과 미확인(보냈는데 답이 없음), 아직 안 보냈으면 빈칸."""
    if ln.awaiting_ack:
        return "결과 미확인"
    return {"ACCEPTED": "접수", "REJECTED": "거부"}.get(ln.ack_outcome or "", "")


def _request_lines(c: TxContext, p) -> TxResult:
    """STP-5100 요청의 줄: 고른 요청의 종목 줄과 줄마다 전송 결과."""
    from .. import approval
    cols = ("line_no", "symbol", "instrument_name", "asset_type", "side", "kind", "qty", "limit_price", "amount",
            "send_outcome", "client_id", "send_reason", "broker_answer", "order_no")
    if not p.get("request_key"):
        return TxResult({"main": Dataset(cols, ())})
    k = approval.parse_key(p["request_key"], c.today)
    found = approval.requests(c.conn, account_id=c.account_id, keys=[k])
    state = approval.account_state(c.books, c.today) if found else None
    rows = []
    for r in found:
        for ln in r.lines:
            inst = state.instruments.get(ln.symbol)
            price = ln.limit_price or state.prices.get(ln.symbol)
            rows.append((ln.line_no, ln.symbol, inst.name if inst else "", inst.asset_type.value if inst else "",
                         ln.side.value, "지정가" if ln.limit_price else "시장가", ln.qty, ln.limit_price,
                         ln.qty * price if price else None, ln.send_outcome, ln.client_id,
                         ln.send_reason or (ln.ack_detail if ln.ack_outcome == "REJECTED" else None),
                         _answer(ln), ln.order_no))
    return TxResult({"main": Dataset(cols, tuple(rows))})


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
    """STP-5200 사용자: 등록한 사용자와 오늘 적용되는 권한 요약 (모든 계좌 기준, 계좌별 권한은 오른쪽 이력에)."""
    from .. import approval
    user, _ = _who(c)
    rows = []
    for uid, name, by, at in c.conn.execute(
            "select user_id, name, created_by, created_at from app_users order by user_id").fetchall():
        rights = c.conn.execute(
            "select right_code, account_id, max_order_value, self_approve from user_rights_v"
            " where user_id = %s order by right_code, account_id nulls first", (uid,)).fetchall()
        said = []
        for code, acct, limit, self_ok in rights:
            extra = ""
            if code == "ORDER_APPROVE":
                extra = f" {'한도 없음' if limit is None else f'{limit:,}원'}{', 셀프' if self_ok else ''}"
            said.append(f"{approval.RIGHTS[code]}{extra}{f' ({acct})' if acct else ''}")
        rows.append((uid, name, " · ".join(said) or "권한 없음", by, at, uid == user))
    return TxResult({"main": Dataset(("user_id", "name", "rights", "created_by", "created_at", "me"), tuple(rows))},
                    {"user": user, "admin_lock": _admin_lock(c, user), "selected": user})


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
        c = TxContext(c.conn, c.calendar, c.fees, c.today, acct, c.master_dir)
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
    매도면 그 종목을 가진 장부(하나일 때)예요 (R-120)."""
    from ..allocation import AllocationError, book_ledger, books as list_books, parse_allocation
    qty = p.get("qty") or 0
    bks = {b.book_id: b for b in list_books(c.conn, account_id=c.account_id)}
    try:
        alloc = parse_allocation(p.get("alloc") or "")
    except AllocationError as e:
        raise TxError(str(e)) from None
    note = p.get("basis") or "장부 배분"
    if not alloc:
        if (p.get("side") or "").upper() == "SELL":
            bl = book_ledger(c.conn, c.books.ledger, c.account_id)
            holders = [b for b in bks if (x := bl.positions.get(b, {}).get(p.get("symbol"))) and x.qty > 0]
            if len(holders) > 1:
                return TxResult({"main": Dataset(LINE_BOOK_COLUMNS, tuple(
                    (b, bks[b].name, bks[b].purpose, bks[b].fund_source, None, None, "어느 장부에서 팔지 골라야 해요")
                    for b in holders))}, {"total": "장부를 고르세요"})
            alloc, note = ({holders[0]: qty}, "가진 장부가 하나라 그 장부") if holders else ({}, "")
        else:
            d = next((b for b in bks.values() if b.is_default), None)
            alloc, note = ({d.book_id: qty}, "비워 둠: 계좌 기본 장부") if d else ({}, "")
    total = sum(alloc.values())
    rows = tuple((b, bks[b].name if b in bks else "", bks[b].purpose if b in bks else None,
                  bks[b].fund_source if b in bks else None, q, Decimal(q) * 100 / total if total else None,
                  note if b in bks else "이 계좌의 장부가 아니에요") for b, q in alloc.items())
    return TxResult({"main": Dataset(LINE_BOOK_COLUMNS, rows)},
                    {"total": f"{total:,}주 / 주문 {qty:,}주" + ("" if total == qty else " (합계가 달라요)")})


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
    """STP-1410 배분 비율표: 계좌의 비율표, 계좌 기본 여부, 사용 여부, 이 비율표로 나눈 요청 줄 수."""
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
                      "realized", "request", "basis", "order_no")


def _fill_allocations(c: TxContext, p) -> TxResult:
    """STP-1220 체결 배분: 그날 체결마다 장부별 몫 (수량·체결가·수수료·세금, 매도면 장부 원가와 실현손익)."""
    from ..numbering import exec_numbers, exec_parts, request_line_label
    bl = _book_ledger(c)
    day = p.get("date") or c.today
    numbers = exec_numbers((f.trade_date, f.exec_id) for f in bl.fills)
    rows = []
    for f in bl.fills:
        if f.trade_date != day:
            continue
        b = bl.books[f.book_id]
        rows.append((f.trade_date, numbers[f.exec_id], f.exec_id, f.symbol, *_inst(c, f.symbol), f.side, f.book_id,
                     b.name, b.purpose, b.fund_source, f.qty, f.price, f.qty * f.price, f.commission, f.taxes,
                     f.cost_of_sale, f.realized, request_line_label(f.request)[1],
                     "장부 배분" if f.specified else ("요청 없음" if not f.request else "기본 장부"),
                     exec_parts(f.exec_id)[0]))
    return TxResult({"main": Dataset(FILL_ALLOC_COLUMNS, tuple(rows))},
                    {"fills": f"체결 {len({r[1] for r in rows})}건", "books": f"장부 몫 {len(rows)}줄"})


LINE_PROGRESS_COLUMNS = ("order_date", "request", "symbol", "instrument_name", "asset_type", "side", "book_id",
                         "book_name", "fund_source", "spec_qty", "filled_qty", "progress", "basis")


def _line_progress(c: TxContext, p) -> TxResult:
    """STP-1220 요청 줄의 배분 진행: 배분 수량 대비 지금까지 그 장부에 나뉜 체결 수량."""
    from ..allocation import books as list_books
    day = p.get("date") or c.today
    from ..numbering import request_number
    names = {b.book_id: b for b in list_books(c.conn, account_id=c.account_id)}
    filled = {(td, rno, lno, b): int(q) for td, rno, lno, b, q in c.conn.execute(
        "select trade_date, request_no, line_no, book_id, sum(qty) from execution_allocations where account_id = %s"
        " and trade_date = %s group by 1, 2, 3, 4", (c.account_id, day))}
    rows = []
    for td, rno, lno, book, qty, spec, sym, side in c.conn.execute(
            "select v.trade_date, v.request_no, v.line_no, v.book_id, v.qty, v.specified, l.symbol, l.side"
            " from order_line_books_v v join order_request_lines l using (trade_date, request_no, line_no)"
            " join order_requests q using (trade_date, request_no) where q.account_id = %s and v.trade_date = %s"
            " order by v.request_no, v.line_no, v.book_id", (c.account_id, day)):
        got = filled.get((td, rno, lno, book), 0)
        bk = names.get(book)
        rows.append((td, request_number(rno, lno), sym, *_inst(c, sym), side, book, bk.name if bk else "",
                     bk.fund_source if bk else None, qty, got,
                     Decimal(got) / qty if qty else None, "장부 배분" if spec else "기본 장부"))
    return TxResult({"main": Dataset(LINE_PROGRESS_COLUMNS, tuple(rows))})


BOOK_COLUMNS = ("company_id", "company_alias", "account_id", "account_alias", "book_id", "name", "purpose", "fund_source",
                "is_default", "opened_on", "symbols", "cost", "value", "unrealized", "realized")


def _book_list(c: TxContext, p) -> TxResult:
    """STP-1410 장부: 계좌의 장부마다 보유 종목 수, 장부금액, 마지막 종가 평가, 평가손익, 실현손익."""
    bl = _book_ledger(c)
    who = c.conn.execute("select a.company_id, c.alias, a.account_id, a.alias from trading_accounts a"
                         " join companies c using (company_id) where a.account_id = %s", (c.account_id,)).fetchone()
    rows = []
    for b in bl.books.values():
        held = bl.holdings(b.book_id)
        cost = sum(x.cost for x in held.values())
        priced = all(s in bl.closes for s in held)
        value = sum(x.qty * bl.closes[s] for s, x in held.items()) if priced else None
        rows.append((*who, b.book_id, b.name, b.purpose, b.fund_source, b.is_default, b.opened_on, len(held), cost,
                     value, value - cost if value is not None else None, bl.realized.get(b.book_id, 0)))
    from ..allocation import uses_allocation
    lock = "" if uses_allocation(c.conn, c.account_id) else \
        "이 계좌는 배분 여부가 N이에요. 계좌 관리(STP-4400)에서 Y로 바꾸면 장부를 더할 수 있어요"
    return TxResult({"main": Dataset(BOOK_COLUMNS, tuple(rows))},
                    {"account": f"{who[2]} {who[3]}", "company": f"{who[0]} {who[1]}", "book_lock": lock})


BOOK_POSITION_COLUMNS = ("symbol", "instrument_name", "asset_type", "qty", "cost", "avg_price", "close", "value",
                         "unrealized", "where")


def _book_positions(c: TxContext, p) -> TxResult:
    """STP-1410 장부 하나의 보유. 평가손익은 FVPL이면 당기손익, FVOCI면 기타포괄손익이에요."""
    if not p.get("book_id"):
        raise TxError("장부를 골라 주세요")
    bl = _book_ledger(c)
    book = bl.books.get(p["book_id"])
    if book is None:
        raise TxError(f"이 계좌의 장부가 아니에요: {p['book_id']}")
    rows = []
    for s, x in sorted(bl.holdings(book.book_id).items()):
        close = bl.closes.get(s)
        value = x.qty * close if close else None
        rows.append((s, *_inst(c, s), x.qty, x.cost, Decimal(x.cost) / x.qty, close, value,
                     value - x.cost if value is not None else None,
                     "기타포괄손익" if book.purpose == "FVOCI" else "당기손익"))
    return TxResult({"main": Dataset(BOOK_POSITION_COLUMNS, tuple(rows))})


BOOK_RECON_COLUMNS = ("symbol", "instrument_name", "asset_type", "account_qty", "books_qty", "qty_diff", "account_cost",
                      "books_cost", "cost_diff", "result", "ok")


def _book_recon(c: TxContext, p) -> TxResult:
    """STP-1410 계좌와 장부 합 대사: 수량은 반드시 같아야 하고, 장부금액 차이는 FVOCI 수수료(원가 포함)와
    매도 원가의 원 단위 끝수만 허용해요."""
    bl = _book_ledger(c)
    led = c.books.ledger
    acct = {s: (x.qty, x.book_cost) for s, x in led.positions().items()}
    sums: dict[str, list[int]] = {}
    for book, held in bl.positions.items():
        for s, x in held.items():
            t = sums.setdefault(s, [0, 0])
            t[0] += x.qty
            t[1] += x.cost
    fvoci_fee = {}
    for f in bl.fills:
        if bl.books[f.book_id].purpose == "FVOCI" and f.side == "BUY":
            fvoci_fee[f.symbol] = fvoci_fee.get(f.symbol, 0) + f.commission
    rows = []
    for s in sorted(set(acct) | {k for k, v in sums.items() if v[0]}):
        aq, ac = acct.get(s, (0, 0))
        bq, bc = sums.get(s, (0, 0))
        if aq != bq:
            result = "수량 불일치"
        elif bc - ac == 0:
            result = "일치"
        elif fvoci_fee.get(s) and abs(bc - ac) <= fvoci_fee[s] + 10:
            result = "일치 (FVOCI 수수료 원가 포함)"
        elif abs(bc - ac) <= 10:
            result = "일치 (원 단위 끝수)"
        else:
            result = "장부금액 차이"
        rows.append((s, *_inst(c, s), aq, bq, bq - aq, ac, bc, bc - ac, result, result.startswith("일치")))
    bad = sum(1 for r in rows if not r[-1])
    return TxResult({"main": Dataset(BOOK_RECON_COLUMNS, tuple(rows))},
                    {"verdict": "계좌 = 장부 합" if not bad else f"차이 {bad}종목"})


BOOK_ENTRY_KINDS = {"OPENING": "기초 보유", "EXECUTION": "체결", "SETTLEMENT": "결제", "COST_CORRECTION": "장부금액 정정",
                    "VALUATION": "평가",
                    "VALUATION_REVERSAL": "평가 환입"}
BOOK_JOURNAL_COLUMNS = ("date", "book_id", "kind", "trade_date", "source_id", "symbol", "account_code", "account_name",
                        "debit", "credit")


def _book_journal(c: TxContext, p) -> TxResult:
    """STP-3210 장부별 분개: 장부마다 기초·체결·결제·평가 분개 (계좌 원장 이벤트와 체결 배분에서 다시 계산, 저장하지 않음)."""
    from ..allocation import ACCOUNTS
    bl = _book_ledger(c)
    lo, hi = p.get("from") or dt.date(2000, 1, 1), p.get("to") or c.today
    want = p.get("book_id") or None
    from ..numbering import exec_numbers
    kinds = BOOK_ENTRY_KINDS
    numbers = exec_numbers((f.trade_date, f.exec_id) for f in bl.fills)
    traded = {f.exec_id: f.trade_date for f in bl.fills}
    rows = []
    for e in bl.entries:
        if not (lo <= e.date <= hi) or (want and e.book_id != want):
            continue
        for ln in e.lines:
            rows.append((e.date, e.book_id, kinds.get(e.kind, e.kind), traded.get(e.source_id),
                         numbers.get(e.source_id, e.source_id), e.symbol or None, ln.code,
                         ACCOUNTS.get(ln.code, ln.code), ln.debit, ln.credit))
    return TxResult({"main": Dataset(BOOK_JOURNAL_COLUMNS, tuple(rows))},
                    {"lines": f"{len(rows)}줄", "balanced": sum(r[-2] for r in rows) == sum(r[-1] for r in rows)})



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
    now = dt.datetime.now()
    pf = load_portfolio(c.books, c.conn, c.today, now)
    return aa.account_status(c.conn, c.books, pf, c.today), pf


ALLOC_COLUMNS = ("class_code", "class_name", "value", "weight", "target_rate", "lower_rate", "upper_rate",
                 "range_text", "diff_text", "to_target", "state", "over_buy", "rep_symbol", "rep_name", "symbols")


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
                     len([s for s in x.symbols if s["symbol"]])))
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
    pf = load_portfolio(c.books, c.conn, c.today, dt.datetime.now())
    try:
        st, lines = aa.plan_for(c.conn, c.books, pf, c.today, all_classes=p.get("scope") == "전부")
    except aa.AssetAllocationError as e:
        return TxResult({"main": Dataset(ALLOC_PLAN_COLUMNS, ())}, {"verdict": str(e), "after": ""})
    after = aa.after_weights(st, lines)
    rows = tuple((ln.class_code, ln.class_name, ln.side or "", ln.symbol or "", ln.instrument_name, ln.amount, ln.price,
                  ln.qty, ln.order_value, float(after[ln.class_code]) if after.get(ln.class_code) is not None else None,
                  ln.note) for ln in lines)
    n = sum(1 for ln in lines if ln.side and ln.qty)
    return TxResult({"main": Dataset(ALLOC_PLAN_COLUMNS, rows)},
                    {"verdict": f"주문 {n}줄" if n else "낼 줄 없음",
                     "after": ", ".join(f"{x.name} {after.get(x.class_code)}%" for x in st.classes)})


ALLOC_PLAN_COLUMNS = ("class_code", "class_name", "side", "symbol", "instrument_name", "amount", "price", "qty", "order_value",
                "after_weight", "note")


def _asset_classes(c: TxContext, p) -> TxResult:
    """STP-4310 왼쪽: 자산군과 그 아래 상세분류, 오늘 그 자산군인 종목 수."""
    from .. import asset_allocation as aa
    subs = aa.class_codes(c.conn, "ASSET_SUBCLASS")
    counts = {code: n for code, n in c.conn.execute(
        "select class_code, count(*) from (select distinct on (symbol) symbol, class_code from instrument_asset_classes"
        " where effective_from <= %s order by symbol, effective_from desc, id desc) m group by class_code", (c.today,))}
    rows = tuple((code, name, ", ".join(n for sc, n in subs if sc.startswith(code + "_")), counts.get(code, 0))
                 for code, name in aa.class_codes(c.conn))
    return TxResult({"main": Dataset(("class_code", "class_name", "subclasses", "symbols"), rows)},
                    {"guide_lock": _guide_lock(c)})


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
                     ", ".join(f"{nm.get(x.class_code, x.class_code)} {_pct_text(x.target)}%" for x in t.targets) if t else "없음",
                     t.effective_from if t else None))
    return TxResult({"main": Dataset(("guide_id", "name", "accounts", "summary", "effective_from"), tuple(rows))},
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
                  ", ".join(f"{nm.get(x.class_code, x.class_code)} {_pct_text(x.target)}% ({_pct_text(x.lower)}~{_pct_text(x.upper)})"
                            for x in t.targets),
                  t.reason, t.set_by, t.created_at)
                 for t in (aa.target_history(c.conn, gid) if gid else []))
    return TxResult({"main": Dataset(("set_id", "effective_from", "state", "summary", "reason", "set_by", "created_at"),
                                     rows)})

BOOK_BALANCE_COLUMNS = ("book_id", "book_name", "purpose", "account_code", "account_name", "where", "debit", "credit")
BOOK_BALANCE_WHERE = {"1110": "당기손익 평가조정", "1130": "기타포괄 평가조정", "3110": "기타포괄손익 누계",
                      "3120": "이익잉여금", "4020": "당기손익", "5020": "당기손익", "4010": "당기손익",
                      "5010": "당기손익"}


def _book_balances(c: TxContext, p) -> TxResult:
    """STP-3210 장부별 계정 잔액: 종료일까지의 장부 분개를 계정별로 더한 잔액. 차변이 크면 차변, 대변이 크면 대변 칸.
    FVOCI 장부의 1130·3110은 그날 보유의 평가손익(기타포괄), FVPL 장부의 1110은 당기손익 평가조정이에요."""
    from ..allocation import ACCOUNTS
    bl = _book_ledger(c)
    hi = p.get("to") or c.today
    want = p.get("book_id") or None
    last = max((e.date for e in bl.entries if e.kind == "VALUATION" and e.date <= hi
                and (not want or e.book_id == want)), default=None)
    rows = []
    for (book, code), bal in sorted(bl.balances(hi, want).items()):
        if not bal:
            continue
        b = bl.books[book]
        rows.append((book, b.name, b.purpose, code, ACCOUNTS.get(code, code), BOOK_BALANCE_WHERE.get(code),
                     max(bal, 0), max(-bal, 0)))
    oci = -sum(bal for (_, code), bal in bl.balances(hi, want).items() if code == "3110")
    return TxResult({"main": Dataset(BOOK_BALANCE_COLUMNS, tuple(rows))},
                    {"day": hi, "valued": last, "oci": f"{oci:+,}원" if any(r[3] == "3110" for r in rows) else None,
                     "balanced": sum(r[-2] for r in rows) == sum(r[-1] for r in rows)})


TRANSACTIONS: dict[str, Tx] = {t.tx_id: t for t in [
    Tx("STP1100R01", "종목별 보유", {"day": "date"}, _holdings),
    Tx("STP1100R02", "예수금·주문가능금액", {}, _cash),
    Tx("STP1300R01", "종목별 주문가능", {}, _capacities),
    Tx("STP1300R02", "주문가능 판단", {"symbol": "text", "side": "text", "qty": "int", "limit_price": "int"},
       _order_check),
    Tx("STP1300R03", "종목 찾기 (원장 + 종목 마스터)", {}, _listed_symbols),
    Tx("STP1310R01", "바스켓 (처음 구성)", {"start": "text"}, _basket_current),
    Tx("STP1310R02", "종목별 주문안", {"amount": "int", "side": "text", "basis": "text", "limit": "int",
                                   "basket": "text", "start": "text"}, _basket_plan),
    Tx("STP1200R01", "주문·체결 블로터", {"day": "date"}, _blotter),
    Tx("STP1200R02", "주문의 접수와 체결별 결제, 나간 요청과 그 줄", {"client_id": "text"}, _order),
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
                                            "symbol": "text", "seq": "int"}, _journal_events),
    Tx("STP3200R02", "이벤트의 분개", {"seq": "int"}, _journal),
    Tx("STP3300R01", "시산표", {"day": "date"}, _trial),
    Tx("STP3301R01", "종목별 보조원장 (1100·1110)", {"day": "date"}, _subledger),
    Tx("STP3301R02", "종목의 장부금액 변동", {"symbol": "text", "day": "date"}, _subledger_moves),
    Tx("STP4500R01", "분개 모형", {}, _journal_templates),
    Tx("STP4500R02", "분개 모형의 줄", {"code": "text"}, _journal_template_lines),
    Tx("STP3400R01", "계좌 요약", {}, _account),
    Tx("STP3400R02", "예수금 D+n", {}, _ladder),
    Tx("STP3400R03", "결제 예정", {}, _settlements),
    Tx("STP7100R03", "종목 목록 (시장 전 종목과 등록 종목)", {"date": "date", "market": "text", "sec_group": "text",
                                                   "state": "text", "keyword": "text", "registered_only": "bool"},
       _market),
    Tx("STP7100R04", "기준일의 종목 속성", {"symbol": "text", "date": "date"}, _market_one),
    Tx("STP7100R05", "종목 속성 변경 이력", {"symbol": "text", "date": "date"}, _market_history),
    Tx("STP7100R02", "종목에 적용되는 거래 기준", {"symbol": "text", "date": "date"}, _instrument_rules),
    Tx("STP7100R01", "등록 종목 (종목 찾기)", {}, _instruments),
    Tx("STP7100R06", "기준일의 종목 속성 (두 줄 양식)", {"symbol": "text", "date": "date"}, _market_form),
    Tx("STP7101R01", "마스터 적재 기록", {"date_from": "date", "date_to": "date", "load_id": "int"}, _master_loads),
    Tx("STP7101R02", "적재에서 바뀐 종목", {"load_id": "int", "change": "text"}, _master_changes),
    Tx("STP7200R01", "공시를 내는 등록 종목", {}, _issuers),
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
    Tx("STP1220R01", "체결의 장부별 몫", {"date": "date"}, _fill_allocations),
    Tx("STP1220R02", "요청 줄의 배분 진행", {"date": "date"}, _line_progress),
    Tx("STP1410R01", "장부 목록", {}, _book_list),
    Tx("STP1410R02", "장부의 보유", {"book_id": "text"}, _book_positions),
    Tx("STP1410R03", "계좌와 장부 합 대사", {}, _book_recon),
    Tx("STP1410R04", "배분 비율표", {}, _ratio_list),
    Tx("STP3210R01", "장부별 분개", {"from": "date", "to": "date", "book_id": "text"}, _book_journal),
    Tx("STP3210R02", "장부별 계정 잔액", {"to": "date", "book_id": "text"}, _book_balances),
    Tx("STP1400R03", "법인의 계좌", {"company_id": "text"}, _company_accounts),
    Tx("STP1400R04", "법인 ERP 회사코드 이력", {"company_id": "text"}, _company_erp_codes),
    Tx("STP1401R01", "법인 정보 이력", {"company_id": "text"}, _company_profiles),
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
    Tx("STP5300R08", "지침별 목표 자산배분", {}, _target_guides),
    Tx("STP5300R09", "지침의 오늘 목표", {"guide_id": "text"}, _target_rows),
    Tx("STP5300R10", "지침의 목표 변경 이력", {"guide_id": "text"}, _target_history),
    Tx("STP1120R01", "자산군 비중 대 목표", {}, _alloc_classes),
    Tx("STP1120R02", "자산군에 담긴 종목", {"class_code": "text"}, _alloc_members),
    Tx("STP1120R03", "리밸런싱 주문안", {"scope": "text"}, _alloc_plan),
    Tx("STP4310R01", "자산군과 상세분류", {}, _asset_classes),
    Tx("STP4310R02", "종목별 자산군", {}, _asset_symbols),
    Tx("STP4310R03", "종목의 자산군 이력", {"symbol": "text"}, _asset_history),
    Tx("STP4600R01", "코드 그룹 목록", {}, _code_groups),
    Tx("STP4600R02", "그룹의 코드", {"group_id": "text"}, _codes),
    Tx("STP1210R01", "주문 작성과 보낸 요청", {"lines": "text", "picked": "text"}, _order_lines_simple),
    Tx("STP1210R02", "선택 묶음 검증", {"lines": "text", "picked": "text"}, _order_set),
    Tx("STP1210R03", "결재·전송 이력", {"request_key": "text"}, _approval_history),
    # STP-1230 장부 배분 주문: 주식 주문과 같은 줄·검증·이력에 장부와 비율표를 더해요 (R-120, 12/1 사용자 결정)
    Tx("STP1230R01", "장부 배분 주문 작성과 보낸 요청", {"lines": "text", "picked": "text", "ratio": "text"}, _order_lines),
    Tx("STP1230R02", "선택 묶음 검증", {"lines": "text", "picked": "text"}, _order_set),
    Tx("STP1230R03", "결재·전송 이력", {"request_key": "text"}, _approval_history),
    Tx("STP1230R04", "고른 줄의 장부 배분", {"alloc": "text", "qty": "int", "symbol": "text", "side": "text",
                                       "basis": "text"}, _line_books),
    Tx("STP1230R05", "장부 고르기", {"symbol": "text"}, _pick_books),
    Tx("STP1230R06", "배분 비율표 고르기", {}, _pick_ratios),
    Tx("STP5100R01", "결재할 요청", {"status": "text", "trade_date": "date", "picked": "text"}, _approval_requests),
    Tx("STP5100R02", "선택 묶음 검증 (승인 기준)", {"status": "text", "trade_date": "date", "picked": "text"},
       _approval_set),
    Tx("STP5100R03", "결재·전송 이력", {"request_key": "text"}, _approval_history),
    Tx("STP5100R04", "요청의 줄", {"request_key": "text"}, _request_lines),
    Tx("STP5101R01", "요청의 줄 (넓게)", {"request_key": "text"}, _request_wide),
    Tx("STP5101R02", "결재·전송 이력", {"request_key": "text"}, _approval_history),
    Tx("STP5200R01", "사용자", {}, _app_users),
    Tx("STP5200R02", "권한 이력", {"user_id": "text"}, _user_rights),
]}


def run_tx(tx_id: str, ctx: TxContext, raw: dict) -> TxResult:
    tx = TRANSACTIONS.get(tx_id)
    if tx is None:
        raise TxError(f"없는 트랜잭션: {tx_id}")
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
    return tx.run(ctx, params)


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
