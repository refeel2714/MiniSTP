"""공지 캘린더 (STP-0200, R-157, 12/12 사용자).

날마다 챙길 일을 달력에 모아요. 공지는 세 가지예요.

* 내 계좌 (자동): 위쪽에서 고른 계좌의 결제 예정, 보유 종목의 배당 기준일·배당락일·지급일, 보유 채권의 이자·원금 지급일,
  정기 리밸런싱 기준일, 법인의 공시 보고 기한. 원장과 기록에서 그때그때 계산하고 저장하지 않아요.
* 공통 (자동): 휴장일, 파생상품 만기일(매월 둘째 목요일, 휴장이면 앞 영업일. 3·6·9·12월은 동시만기), 연말 폐장일과
  배당락일(12월 결산 법인), 새해 첫 거래일 개장 1시간 지연(10시), 휴장일 확인 기한.
* 등록 (사람이): `announcement_rules`. 특정일(기간·매월·매년 반복)이나 조건(원천 + 거르기 조건 + 영업일 앞당김)으로
  만들어요. 수능일 개장 지연처럼 해마다 날이 정해지는 공통 일은 특정일로 등록해요. 규칙은 고치지 않고 판을 쌓아요(삭제 = 사용 안 함 판).

조건 공지의 원천(SOURCES)은 자동 공지와 같은 계산을 써요. 거르기 조건은 원천마다 쓸 수 있는 것만 받고(FILTERS),
모두 맞아야(AND) 그날 공지가 떠요. 앞당김은 영업일로 세요(-2 = 그 날의 두 영업일 전).
"""
from __future__ import annotations

import calendar as cal_mod
import datetime as dt
import json
from dataclasses import dataclass, field

from .ops import OpsError

SCOPES = {"COMMON": "공통", "ACCOUNT": "계좌"}
METHODS = {"DATE": "특정일", "RULE": "조건"}
REPEATS = {"NONE": "반복 없음", "MONTHLY": "매월", "YEARLY": "매년"}
LEVELS = {"INFO": "안내", "WARN": "주의", "IMPORTANT": "중요"}
LEVEL_RANK = {"INFO": 0, "WARN": 1, "IMPORTANT": 2}
KINDS = {"ACCOUNT": "내 계좌", "COMMON": "공통", "USER": "등록"}

# 원천: 이름, 계좌 것인지, 쓸 수 있는 거르기 조건, 관련 화면
SOURCES = {
    "SETTLEMENT": ("결제 예정", True, {"symbol", "side", "min_amount"}, "STP-3400"),
    "DIVIDEND_RECORD": ("배당 기준일", True, {"symbol", "held"}, "STP-7100"),
    "DIVIDEND_EX": ("배당락일", True, {"symbol", "held"}, "STP-7100"),
    "DIVIDEND_PAY": ("배당 지급일", True, {"symbol", "held", "min_amount"}, "STP-3400"),
    "BOND_PAYMENT": ("채권 이자·원금 지급일", True, {"symbol"}, "STP-1420"),
    "REBALANCE": ("정기 리밸런싱 기준일", True, set(), "STP-1120"),
    "DISCLOSURE": ("공시 보고 기한", True, {"symbol"}, "STP-5400"),
    "DERIV_EXPIRY": ("파생상품 만기일", False, {"quarter"}, None),
    "HOLIDAY": ("휴장일", False, {"quarter"}, "STP-4300"),
    "MONTH_END": ("월말 영업일", False, {"quarter"}, None),
}
AUTO_SOURCES = {"MARKET_HOURS": "날짜별 거래시간"}    # 조건 공지의 원천은 아니고 자동 공지만 내는 것 (R-160)


def source_name(source: str | None) -> str | None:
    if not source:
        return None
    return SOURCES[source][0] if source in SOURCES else AUTO_SOURCES.get(source, source)


FILTERS = {
    "symbol": "종목",
    "side": "매매구분 (BUY 매수 / SELL 매도)",
    "min_amount": "금액 이상 (원)",
    "held": "보유 종목만 (Y)",
    "quarter": "3·6·9·12월만 (Y)",
}
MAX_SHIFT = 20
MAX_SPAN = 31


@dataclass(frozen=True)
class Rule:
    rule_id: str
    version: int
    title: str
    body: str
    scope: str
    account_id: str | None
    method: str
    on_date: dt.date | None
    until_date: dt.date | None
    repeat: str
    source: str | None
    filters: dict
    shift_days: int
    level: str
    in_use: bool
    set_by: str
    created_at: dt.datetime | None = None

    @property
    def when_text(self) -> str:
        if self.method == "DATE":
            span = f"{self.on_date} ~ {self.until_date}" if self.until_date else str(self.on_date)
            return span + ("" if self.repeat == "NONE" else f" ({REPEATS[self.repeat]})")
        shift = "" if not self.shift_days else (f" {-self.shift_days}영업일 전" if self.shift_days < 0
                                                else f" {self.shift_days}영업일 뒤")
        return SOURCES[self.source][0] + shift

    @property
    def filter_text(self) -> str:
        def show(v):
            return "Y" if v is True else (f"{v:,}" if isinstance(v, int) else v)
        return " · ".join(FILTERS[k].split(' (')[0] if v is True else f"{FILTERS[k].split(' (')[0]} {show(v)}"
                          for k, v in sorted(self.filters.items())) or ""


@dataclass(frozen=True)
class Item:
    """달력의 공지 하나."""
    day: dt.date
    kind: str            # ACCOUNT · COMMON · USER
    level: str
    title: str
    body: str = ""
    symbol: str | None = None
    account_id: str | None = None
    source: str | None = None
    rule_id: str | None = None
    screen: str | None = None
    time: str | None = None


@dataclass(frozen=True)
class Hit:
    """원천이 낸 날짜 하나와 거르기 조건이 보는 값."""
    day: dt.date
    title: str
    symbol: str | None = None
    side: str | None = None
    amount: int | None = None
    held: bool = False
    body: str = ""
    attrs: dict = field(default_factory=dict)


COLUMNS = ("rule_id, version, title, body, scope, account_id, method, on_date, until_date, repeat, source, filters,"
           " shift_days, level, in_use, set_by, created_at")


def _rule(r) -> Rule:
    return Rule(*r[:11], r[11] if isinstance(r[11], dict) else json.loads(r[11] or "{}"), *r[12:])


def rules(conn, *, in_use_only: bool = False, account_id: str | None = None) -> list[Rule]:
    """규칙마다 마지막 판. account_id를 주면 공통 규칙과 그 계좌 규칙만."""
    out = [_rule(r) for r in conn.execute(f"select {COLUMNS} from announcement_rules_v order by rule_id")]
    if in_use_only:
        out = [r for r in out if r.in_use]
    if account_id is not None:
        out = [r for r in out if r.scope == "COMMON" or r.account_id == account_id]
    return out


def history(conn, rule_id: str) -> list[Rule]:
    return [_rule(r) for r in conn.execute(
        f"select {COLUMNS} from announcement_rules where rule_id = %s order by version desc", (rule_id,))]


# ---------- 날짜 계산 ----------

def _prev_business(calendar, day: dt.date) -> dt.date:
    cur = day
    while not calendar.is_business_day(cur):
        cur -= dt.timedelta(days=1)
    return cur


def _shift(calendar, day: dt.date, n: int) -> dt.date:
    """영업일 n개 뒤(음수면 앞). 0이면 그날 그대로."""
    cur = day
    step = 1 if n > 0 else -1
    for _ in range(abs(n)):
        cur += dt.timedelta(days=step)
        while not calendar.is_business_day(cur):
            cur += dt.timedelta(days=step)
    return cur


def _months(start: dt.date, end: dt.date):
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month):
        yield y, m
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)


def expiry_day(calendar, y: int, m: int) -> dt.date:
    """파생상품 최종거래일: 둘째 목요일, 휴장이면 앞 영업일."""
    first = dt.date(y, m, 1)
    thursday = first + dt.timedelta(days=(3 - first.weekday()) % 7 + 7)
    return _prev_business(calendar, thursday)


def last_business(calendar, y: int, m: int) -> dt.date:
    return _prev_business(calendar, dt.date(y, m, cal_mod.monthrange(y, m)[1]))


def first_business(calendar, y: int, m: int) -> dt.date:
    cur = dt.date(y, m, 1)
    while not calendar.is_business_day(cur):
        cur += dt.timedelta(days=1)
    return cur


def _safe(fn, *a):
    """휴장일을 모르는 해(R-10)는 건너뛰어요. 달력이 그 해를 모르면 그 날은 공지를 만들지 않아요."""
    from .calendar import CalendarNotLoadedError
    try:
        return fn(*a)
    except CalendarNotLoadedError:
        return None


# ---------- 원천 ----------

@dataclass
class Context:
    conn: object
    calendar: object
    account_id: str
    books: object = None      # 원장 (결제 예정, 보유)

    def holdings(self) -> dict[str, int]:
        if self.books is None:
            return {}
        return {s: p.qty for s, p in self.books.ledger.positions().items()}

    def name(self, symbol: str | None) -> str:
        if not symbol:
            return ""
        inst = self.books.instruments.get(symbol) if self.books is not None else None
        if inst:
            return inst.name
        row = self.conn.execute("select name from instruments where symbol = %s", (symbol,)).fetchone()
        return row[0] if row else symbol


def _in(day, start, end) -> bool:
    return day is not None and start <= day <= end


def hits(ctx: Context, source: str, start: dt.date, end: dt.date) -> list[Hit]:
    """원천 하나가 [start, end]에 내는 날짜들."""
    fn = _SOURCE_FNS[source]
    return [h for h in fn(ctx, start, end) if _in(h.day, start, end)]


def _settlement(ctx: Context, start, end):
    from .ledger import ExecutionEvent
    if ctx.books is None:
        return []
    execs = {e.exec_id: e for e in ctx.books.ledger.events if isinstance(e, ExecutionEvent)}
    out = []
    for s in ctx.books.ledger.pending_settlements():
        e = execs.get(s.exec_id)
        sym = e.symbol if e else None
        side = s.side.value
        word = "매도 대금 받음" if side == "SELL" else "매수 대금 냄"
        out.append(Hit(s.settle_date, f"결제 {ctx.name(sym)} {word} {abs(s.signed):,}원", sym, side, abs(s.signed),
                       body=f"{s.trade_date} 체결 {e.qty if e else ''}주의 결제일이에요."))
    return out


def _dividends(ctx: Context):
    """보유했거나 보유 중인 종목의 현금배당 (취소된 권리는 빼요)."""
    rows = ctx.conn.execute(
        "select a.action_id, a.symbol, a.record_date, a.pay_date, a.amount_per_share from corporate_actions a"
        " where a.action_type = 'CASH_DIVIDEND'"
        " and not exists (select 1 from corporate_actions c where c.cancels_id = a.action_id)").fetchall()
    return rows


def _dividend(kind: str):
    def fn(ctx: Context, start, end):
        held = ctx.holdings()
        out = []
        for _, sym, record, pay, per in _dividends(ctx):
            qty = held.get(sym, 0)
            if kind == "DIVIDEND_RECORD":
                day, title = record, f"배당 기준일 {ctx.name(sym)}"
            elif kind == "DIVIDEND_EX":
                day = _safe(lambda d: _shift(ctx.calendar, _prev_business(ctx.calendar, d), -1), record) if record else None
                title = f"배당락 {ctx.name(sym)}"
            else:
                day, title = pay, f"배당 지급 {ctx.name(sym)}"
            amount = int(per * qty) if per and qty else None
            body = f"주당 {per:,}원" + (f", 보유 {qty:,}주 기준 {amount:,}원" if amount else "")
            out.append(Hit(day, title, sym, held=qty > 0, amount=amount, body=body))
        return out
    return fn


def _bond_payment(ctx: Context, start, end):
    rows = ctx.conn.execute(
        "select f.isin, i.name, f.period_end, f.principal > 0, p.face from bond_positions_v p"
        " join bond_issues i on i.isin = p.symbol and i.version = (select max(version) from bond_issues where isin = p.symbol)"
        " join bond_cashflows f on f.isin = i.isin and f.version = i.version"
        " where p.account_id = %s and p.face > 0 and f.period_end between %s and %s",
        (ctx.account_id, start, end)).fetchall()
    return [Hit(day, f"{'원금 상환' if principal else '이자 지급'} {name}", isin, held=True,
                body=f"보유 액면 {int(face):,}원") for isin, name, day, principal, face in rows]


def _rebalance(ctx: Context, start, end):
    from . import rebalance
    sched = rebalance.schedule_on(ctx.conn, ctx.account_id, end)
    out, day = [], start
    while sched is not None and day <= end:
        b = rebalance.next_base_date(ctx.calendar, sched, day)
        if b is None or b > end:
            break
        out.append(Hit(b, "정기 리밸런싱 기준일", body="일 마감 뒤 그날 종가로 주문안을 계산해 다음 영업일 시가로 결재 요청해요."))
        day = b + dt.timedelta(days=1)
    return out


def _disclosure(ctx: Context, start, end):
    from . import disclosures
    company = disclosures.company_of(ctx.conn, ctx.account_id)
    if company is None:
        return []
    out = []
    for ev in disclosures.events(ctx.conn, company_id=company):
        if ev.due_date and start <= ev.due_date <= end and not disclosures.filings(ctx.conn, ev.event_id):
            out.append(Hit(ev.due_date, f"공시 보고 기한 {ctx.name(ev.symbol)} {ev.rule_name}", ev.symbol,
                           body=f"{ev.event_date} 지분 변동({ev.before_pct}% → {ev.after_pct}%)의 보고 기한이에요."))
    return out


def _deriv_expiry(ctx: Context, start, end):
    out = []
    for y, m in _months(start, end):
        d = _safe(expiry_day, ctx.calendar, y, m)
        if d:
            quarter = m in (3, 6, 9, 12)
            out.append(Hit(d, "선물·옵션 동시만기일" if quarter else "옵션 만기일", attrs={"quarter": quarter},
                           body="코스피200 선물·옵션 동시만기(쿼드러플 위칭)예요. 장 막판 변동성이 커요." if quarter
                           else "코스피200 옵션·주식 옵션의 최종거래일이에요."))
    return out


def _holiday(ctx: Context, start, end):
    return [Hit(d, "휴장일", attrs={"quarter": d.month in (3, 6, 9, 12)},
                body="거래소가 열리지 않아요. 이 날은 결제일·기준일 계산에서 빠져요.")
            for d in ctx.calendar.holidays if start <= d <= end]


def _month_end(ctx: Context, start, end):
    out = []
    for y, m in _months(start, end):
        d = _safe(last_business, ctx.calendar, y, m)
        if d:
            out.append(Hit(d, "월말 영업일", attrs={"quarter": m in (3, 6, 9, 12)}))
    return out


_SOURCE_FNS = {
    "SETTLEMENT": _settlement,
    "DIVIDEND_RECORD": _dividend("DIVIDEND_RECORD"),
    "DIVIDEND_EX": _dividend("DIVIDEND_EX"),
    "DIVIDEND_PAY": _dividend("DIVIDEND_PAY"),
    "BOND_PAYMENT": _bond_payment,
    "REBALANCE": _rebalance,
    "DISCLOSURE": _disclosure,
    "DERIV_EXPIRY": _deriv_expiry,
    "HOLIDAY": _holiday,
    "MONTH_END": _month_end,
}
assert set(_SOURCE_FNS) == set(SOURCES)


# ---------- 거르기 ----------

def passes(h: Hit, filters: dict) -> bool:
    for k, v in filters.items():
        if k == "symbol" and h.symbol != v:
            return False
        if k == "side" and h.side != v:
            return False
        if k == "min_amount" and (h.amount is None or h.amount < int(v)):
            return False
        if k == "held" and v and not h.held:
            return False
        if k == "quarter" and v and not (h.attrs.get("quarter") or h.day.month in (3, 6, 9, 12)):
            return False
    return True


# ---------- 공지 모으기 ----------

AUTO_ACCOUNT = ("SETTLEMENT", "DIVIDEND_RECORD", "DIVIDEND_EX", "DIVIDEND_PAY", "BOND_PAYMENT", "REBALANCE", "DISCLOSURE")
AUTO_LEVEL = {"SETTLEMENT": "INFO", "DIVIDEND_RECORD": "INFO", "DIVIDEND_EX": "WARN", "DIVIDEND_PAY": "INFO",
              "BOND_PAYMENT": "INFO", "REBALANCE": "WARN", "DISCLOSURE": "IMPORTANT"}


def _common(ctx: Context, start, end) -> list[Item]:
    out = [Item(h.day, "COMMON", "WARN" if h.attrs.get("quarter") else "INFO", h.title, h.body, source="DERIV_EXPIRY")
           for h in hits(ctx, "DERIV_EXPIRY", start, end)]
    out += [Item(h.day, "COMMON", "INFO", h.title, h.body, source="HOLIDAY", screen="STP-4300")
            for h in hits(ctx, "HOLIDAY", start, end)]
    for y in range(start.year - 1, end.year + 1):
        last = _safe(last_business, ctx.calendar, y, 12)
        if last:
            ex = _safe(_shift, ctx.calendar, last, -1)
            if ex and start <= ex <= end:
                out.append(Item(ex, "COMMON", "WARN", "연말 배당락일 (12월 결산 법인)",
                                "연말이 배당 기준일인 법인은 이날부터 배당받을 권리 없이 거래돼요(결제 T+2). "
                                "기준일을 따로 정한 법인은 그 공시를 따라요."))
            if start <= last <= end:
                out.append(Item(last, "COMMON", "INFO", "연말 폐장일", "올해 마지막 거래일이에요. 다음 날부터 새해 첫 거래일까지 휴장해요."))
        first = _safe(first_business, ctx.calendar, y + 1, 1)
        if first and start <= first <= end:
            out.append(Item(first, "COMMON", "IMPORTANT", "새해 첫 거래일 개장 1시간 지연",
                            "정규장이 10:00에 열려요(마감은 그대로 15:30). 장 시작 동시호가도 1시간 늦춰져요.", time="10:00 개장"))
    special = getattr(ctx.calendar, "special_hours", None)     # R-160: 등록한 날짜별 거래시간
    for d, h in sorted((special() if special else {}).items()):
        if start <= d <= end:
            out.append(Item(d, "COMMON", "IMPORTANT", f"거래시간 변경 ({h.note})" if h.note else "거래시간 변경",
                            f"정규장이 {h.text()}이에요. 주문은 {h.order_cutoff:%H:%M}까지 받고, 장중 run은 "
                            f"{h.close:%H:%M}까지, 일 마감은 {h.daily_from:%H:%M}부터예요.",
                            source="MARKET_HOURS", time=h.text()))
    until = getattr(ctx.calendar, "verified_until", None)
    if until and start <= until <= end:
        out.append(Item(until, "COMMON", "IMPORTANT", "휴장일 확인 기한",
                        "이 날 뒤의 휴장일은 아직 확인되지 않아 결제일 계산이 멈춰요. 거래소 공고를 반영하고 기한을 늘려 주세요.",
                        screen="STP-4300"))
    return out


def _account(ctx: Context, start, end) -> list[Item]:
    out = []
    for src in AUTO_ACCOUNT:
        for h in hits(ctx, src, start, end):
            if src.startswith("DIVIDEND") and not h.held:
                continue      # 자동 공지는 지금 보유한 종목만 (조건 공지는 '보유 종목만'을 고를 수 있어요)
            out.append(Item(h.day, "ACCOUNT", AUTO_LEVEL[src], h.title, h.body, h.symbol, ctx.account_id, src,
                            screen=SOURCES[src][3]))
    return out


def _registered(ctx: Context, start, end) -> list[Item]:
    out = []
    for r in rules(ctx.conn, in_use_only=True, account_id=ctx.account_id):
        for day, body, symbol in occurrences(ctx, r, start, end):
            out.append(Item(day, "USER", r.level, r.title, body, symbol, r.account_id, r.source, r.rule_id,
                            SOURCES[r.source][3] if r.source else None))
    return out


def occurrences(ctx: Context, r: Rule, start: dt.date, end: dt.date) -> list[tuple[dt.date, str, str | None]]:
    """규칙 하나가 [start, end]에 내는 날 (날, 내용, 종목)."""
    if r.method == "DATE":
        days = []
        span = ((r.until_date or r.on_date) - r.on_date).days
        anchors = [r.on_date]
        if r.repeat == "MONTHLY":
            anchors = []
            for y, m in _months(min(start, r.on_date), end):
                d = dt.date(y, m, min(r.on_date.day, cal_mod.monthrange(y, m)[1]))
                if d >= r.on_date:
                    anchors.append(d)
        elif r.repeat == "YEARLY":
            anchors = []
            for y in range(r.on_date.year, end.year + 1):
                try:
                    anchors.append(r.on_date.replace(year=y))
                except ValueError:          # 2월 29일
                    anchors.append(dt.date(y, 2, 28))
        for a in anchors:
            for i in range(span + 1):
                d = a + dt.timedelta(days=i)
                if start <= d <= end:
                    days.append((d, r.body, None))
        return days
    # 조건: 앞당김을 생각해 원천을 넓게 읽어요
    pad = dt.timedelta(days=abs(r.shift_days) * 2 + 10)
    out = []
    for h in hits(ctx, r.source, start - pad, end + pad):
        if not passes(h, r.filters):
            continue
        d = _safe(_shift, ctx.calendar, h.day, r.shift_days) if r.shift_days else h.day
        if d and start <= d <= end:
            lead = f"{h.title} ({h.day})" if r.shift_days else h.title
            out.append((d, "\n".join(x for x in (r.body, lead, h.body) if x), h.symbol))
    return out


def items(ctx: Context, start: dt.date, end: dt.date) -> list[Item]:
    got = _account(ctx, start, end) + _common(ctx, start, end) + _registered(ctx, start, end)
    order = {"USER": 0, "ACCOUNT": 1, "COMMON": 2}
    return sorted(got, key=lambda i: (i.day, -LEVEL_RANK[i.level], order[i.kind], i.title))


# ---------- 규칙 저장 ----------

def _clean(conn, *, title, body, scope, account_id, method, on_date, until_date, repeat, source, filters, shift_days,
           level) -> dict:
    title = (title or "").strip()
    if not title:
        raise OpsError("제목이 필요해요")
    if len(title) > 60:
        raise OpsError("제목은 60자까지예요")
    body = (body or "").strip()
    if len(body) > 1000:
        raise OpsError("내용은 1,000자까지예요")
    if scope not in SCOPES:
        raise OpsError(f"대상은 {', '.join(SCOPES.values())} 가운데 하나예요")
    if scope == "COMMON":
        account_id = None
    elif not account_id:
        raise OpsError("계좌 공지에는 계좌가 필요해요")
    if method not in METHODS:
        raise OpsError("방식은 특정일이나 조건이에요")
    if level not in LEVELS:
        raise OpsError(f"중요도는 {', '.join(LEVELS.values())} 가운데 하나예요")
    repeat = repeat or "NONE"
    filters = {k: v for k, v in (filters or {}).items() if v not in (None, "", False)}
    if method == "DATE":
        if on_date is None:
            raise OpsError("특정일 공지에는 날짜가 필요해요")
        if repeat not in REPEATS:
            raise OpsError("반복은 반복 없음·매월·매년 가운데 하나예요")
        if until_date is not None and not (on_date <= until_date <= on_date + dt.timedelta(days=MAX_SPAN - 1)):
            raise OpsError(f"끝 날짜는 시작 날짜부터 {MAX_SPAN}일 안이에요")
        if source or filters or shift_days:
            raise OpsError("특정일 공지에는 원천·거르기 조건·앞당김을 쓰지 않아요")
        source, shift_days = None, 0
    else:
        if source not in SOURCES:
            raise OpsError(f"조건 공지에는 원천이 필요해요 ({', '.join(v[0] for v in SOURCES.values())})")
        if on_date or until_date or repeat != "NONE":
            raise OpsError("조건 공지에는 날짜·반복을 쓰지 않아요 (원천이 날을 정해요)")
        if SOURCES[source][1] and scope != "ACCOUNT":
            raise OpsError(f"{SOURCES[source][0]}은 계좌의 기록이라 대상이 계좌여야 해요")
        wrong = set(filters) - SOURCES[source][2]
        if wrong:
            raise OpsError(f"{SOURCES[source][0]}에는 {', '.join(FILTERS[k].split(' (')[0] for k in sorted(wrong))} 조건을 쓰지 않아요")
        if "side" in filters and filters["side"] not in ("BUY", "SELL"):
            raise OpsError("매매구분은 BUY(매수)나 SELL(매도)예요")
        if "min_amount" in filters:
            try:
                filters["min_amount"] = int(filters["min_amount"])
            except (TypeError, ValueError):
                raise OpsError("금액 이상은 원 단위 숫자예요") from None
            if filters["min_amount"] < 0:
                raise OpsError("금액 이상은 0 이상이에요")
        for k in ("held", "quarter"):
            if k in filters:
                filters[k] = filters[k] in (True, "Y", "y", "true", "1")
                if not filters[k]:
                    filters.pop(k)
        if "symbol" in filters:
            filters["symbol"] = str(filters["symbol"]).strip().upper()
            if conn.execute("select 1 from instruments where symbol = %s", (filters["symbol"],)).fetchone() is None:
                raise OpsError(f"등록되지 않은 종목이에요: {filters['symbol']}")
        if not isinstance(shift_days, int) or abs(shift_days) > MAX_SHIFT:
            raise OpsError(f"앞당김·미룸은 -{MAX_SHIFT}~{MAX_SHIFT} 영업일이에요")
    return dict(title=title, body=body, scope=scope, account_id=account_id, method=method, on_date=on_date,
                until_date=until_date, repeat=repeat if method == "DATE" else "NONE", source=source, filters=filters,
                shift_days=shift_days, level=level)


def _insert(conn, rule_id: str, version: int, v: dict, in_use: bool, by: str) -> None:
    from psycopg.types.json import Jsonb
    conn.execute(
        "insert into announcement_rules (rule_id, version, title, body, scope, account_id, method, on_date, until_date,"
        " repeat, source, filters, shift_days, level, in_use, set_by)"
        " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (rule_id, version, v["title"], v["body"], v["scope"], v["account_id"], v["method"], v["on_date"],
         v["until_date"], v["repeat"], v["source"], Jsonb(v["filters"]), v["shift_days"], v["level"], in_use, by))


def add(conn, by: str, **values) -> str:
    from . import audit, terms
    v = _clean(conn, **values)
    rule_id = terms.next_id(conn, "announcement")
    _insert(conn, rule_id, 1, v, True, by)
    audit.record(conn, "ANNOUNCE_RULE", account_id=v["account_id"],
                 detail={"rule_id": rule_id, "version": 1, "title": v["title"], "change": "추가"})
    return rule_id


def _latest(conn, rule_id: str) -> Rule:
    conn.execute("select pg_advisory_xact_lock(hashtext(%s))", (f"ministp.announce.{rule_id}",))
    row = conn.execute(f"select {COLUMNS} from announcement_rules_v where rule_id = %s", (rule_id,)).fetchone()
    if row is None:
        raise OpsError(f"없는 공지예요: {rule_id}")
    return _rule(row)


def edit(conn, by: str, rule_id: str, **values) -> int:
    from . import audit
    old = _latest(conn, rule_id)
    if not old.in_use:
        raise OpsError(f"{rule_id}는 삭제된 공지예요")
    v = _clean(conn, **values)
    _insert(conn, rule_id, old.version + 1, v, True, by)
    audit.record(conn, "ANNOUNCE_RULE", account_id=v["account_id"],
                 detail={"rule_id": rule_id, "version": old.version + 1, "title": v["title"], "change": "수정"})
    return old.version + 1


def remove(conn, by: str, rule_id: str) -> int:
    """삭제 = 사용 안 함 판을 쌓아요(지난 판은 그대로)."""
    from . import audit
    old = _latest(conn, rule_id)
    if not old.in_use:
        raise OpsError(f"{rule_id}는 이미 삭제된 공지예요")
    v = {k: getattr(old, k) for k in ("title", "body", "scope", "account_id", "method", "on_date", "until_date",
                                     "repeat", "source", "filters", "shift_days", "level")}
    _insert(conn, rule_id, old.version + 1, v, False, by)
    audit.record(conn, "ANNOUNCE_RULE", account_id=old.account_id,
                 detail={"rule_id": rule_id, "version": old.version + 1, "title": old.title, "change": "삭제"})
    return old.version + 1
