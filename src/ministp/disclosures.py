"""공시 기준선과 보고 일정 (spec R-123, ERD v2.26).

법인이 상장주식을 사고팔면 지분율(법인의 모든 계좌 보유 + 특별관계자 보유 ÷ 상장주식수)이 기준선을 넘거나 내려간
날부터 정해진 기한 안에 보고해야 해요(5% 대량보유, 10% 주요주주, 15% 기업결합 …). 투자 지침 한도(R-107)는 주문을
막는 값이고, 여기 기준선은 막지 않고 보고를 챙기는 값이에요.

- 기준선은 사용자가 만들고 바꿔요. 계산 방식(`METHODS`)은 프로그램이 알고 바꾸지 않아요. 이름·기준선·변동폭·근거·
  사용 여부와 기한(보유 목적마다)은 적용시작일이 있는 이력이라, 제도가 바뀌면 시행일로 새 행을 더해요.
- 사건은 체결일(계약체결일) 기준이에요. 그날 수량이 바뀐 종목만 보고, 상장주식수는 그날 종목 마스터의 값이에요
  (마스터는 천 주 단위라 지분율에 작은 오차가 있어요. 화면과 주문 검증은 기준선 ±0.1%p 안을 '경계'로 보여 줘요).
- 사건은 그날 적용 중인 기준선·기한 행을 가리켜요. 나중에 기준선을 바꿔도 지난 사건의 기한은 그대로예요.
- 같은 날을 다시 찾아(다른 계좌의 체결이 나중에 들어온 경우 등) 값이 달라지면 앞 행을 대체하는 새 행을 더해요.
  사유가 없어졌으면 종류 NONE 행이 앞 행을 대체해요.
- 주식(STOCK)만 봐요. ETF는 지분 공시 대상이 아니에요.
"""
from __future__ import annotations

import calendar as monthcal
import datetime as dt
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from . import audit
from .calendar import CalendarNotLoadedError
from .ops import OpsError

METHODS = ("CROSS_STEP", "CROSS_ANY", "CROSS_UP")
DUE_KINDS = ("BUSINESS_DAYS", "CALENDAR_DAYS", "NEXT_MONTH_DAY")
PURPOSES = ("CONTROL", "GENERAL", "PASSIVE")
KINDS = ("UP", "DOWN", "STEP", "CHANGE", "NONE")
FILING_STATUSES = ("FILED", "NOT_REQUIRED")

METHOD_TEXT = {"CROSS_STEP": "넘음·내려감 + 변동폭", "CROSS_ANY": "넘음·내려감 + 수량 변동", "CROSS_UP": "넘을 때만"}
PURPOSE_TEXT = {"ANY": "목적 무관", "CONTROL": "경영권 영향", "GENERAL": "일반투자", "PASSIVE": "단순투자"}
KIND_TEXT = {"UP": "넘음", "DOWN": "아래로", "STEP": "변동", "CHANGE": "수량 변동", "NONE": "사유 없음"}
FILING_TEXT = {"FILED": "보고함", "NOT_REQUIRED": "보고 불필요"}

RULE_CODE_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,29}$")
DART_NO_RE = re.compile(r"^[0-9]{14}$")
SYMBOL_RE = re.compile(r"^[0-9A-Z]{6}$")
PCT_Q = Decimal("0.0001")
EDGE = Decimal("0.1")          # 기준선 ±0.1%p 안은 '경계' (상장주식수가 천 주 단위라서)
HUNDRED = Decimal(100)
FIRST_DAY = dt.date(2000, 1, 1)
_UNSET = object()


class DisclosureError(OpsError):
    pass


# ---------- 값 ----------

@dataclass(frozen=True)
class Rule:
    """그날 적용 중인 기준선 (기준선 + 그날의 이력 행)."""
    code: str
    method: str
    sort_order: int
    version_id: int
    effective_from: dt.date
    name: str
    threshold: Decimal
    step: Decimal | None
    basis: str
    in_use: bool
    reason: str
    set_by: str

    @property
    def short(self) -> str:
        """대량보유 5% 처럼 짧게."""
        return f"{self.name.split()[0]} {fmt_pct(self.threshold)}%"


@dataclass(frozen=True)
class Due:
    id: int
    rule_code: str
    purpose: str
    effective_from: dt.date
    kind: str
    n: int
    reason: str
    set_by: str

    @property
    def text(self) -> str:
        return due_text(self.kind, self.n)


@dataclass(frozen=True)
class Watch:
    """주문 검증이 보는 그날의 기준선과 법인의 특별관계자 보유, 기준선마다 마지막 보고 지분율."""
    rules: tuple[Rule, ...]
    related: dict[str, int] = field(default_factory=dict)            # 종목별 특별관계자 수량
    bases: dict[tuple[str, str], Decimal] = field(default_factory=dict)   # (기준선, 종목) -> 마지막 보고 지분율


def fmt_pct(v) -> str:
    """5.0000 -> 5, 5.4200 -> 5.42"""
    s = format(Decimal(v).normalize(), "f")
    return s


def due_text(kind: str, n: int) -> str:
    return {"BUSINESS_DAYS": f"{n}영업일", "CALENDAR_DAYS": f"{n}일", "NEXT_MONTH_DAY": f"다음 달 {n}일"}.get(kind, kind)


def pct(qty: int, listed: int) -> Decimal:
    return (Decimal(qty) * HUNDRED / listed).quantize(PCT_Q)


def event_no(event_id: int) -> str:
    return f"E{event_id:05d}"


def parse_event_no(text) -> int:
    t = str(text or "").strip().upper()
    m = re.fullmatch(r"E?0*([0-9]+)", t)
    if not m:
        raise DisclosureError(f"사건 번호는 E00001처럼 적어요: {text}")
    return int(m.group(1))


# ---------- 판단 (순수 함수) ----------

def detect(method: str, threshold: Decimal, step: Decimal | None, before: Decimal, after: Decimal,
           base: Decimal | None, qty_changed: bool = True) -> str | None:
    """하루의 지분율 변화가 이 기준선에 대해 보고 사유인지. `base`는 마지막으로 보고한 지분율(없으면 None)."""
    if before < threshold <= after:
        return "UP"
    if method == "CROSS_UP":
        return None
    if method == "CROSS_ANY":
        if before >= threshold > after:
            return "DOWN"
        if before >= threshold and after >= threshold and qty_changed:
            return "CHANGE"
        return None
    ref = base if base is not None else before          # 보고한 적이 없으면 전날 값을 보고한 값으로 봐요
    if ref >= threshold > after:
        return "DOWN"
    if ref >= threshold and after >= threshold and step is not None and abs(after - ref) >= step:
        return "STEP"
    return None


def marks(watch: Watch | None, symbol: str, listed: int | None, before_qty: int, after_qty: int) -> tuple[str, ...]:
    """주문 검증의 '보고 대상' 표시: 이 줄이 체결되면 생기는 보고 사유와 경계. 막지 않아요."""
    if watch is None or not watch.rules or not listed or listed <= 0 or before_qty == after_qty:
        return ()
    before, after = pct(max(before_qty, 0), listed), pct(max(after_qty, 0), listed)
    out = []
    for r in watch.rules:
        kind = detect(r.method, r.threshold, r.step, before, after, watch.bases.get((r.code, symbol)))
        if kind:
            out.append(f"{r.short} {KIND_TEXT[kind]} ({fmt_pct(before)}% → {fmt_pct(after)}%)")
    if not out:
        near = [r for r in watch.rules if abs(after - r.threshold) <= EDGE]
        if near:
            out.append(f"{near[0].short} 경계 ({fmt_pct(after)}%, 상장주식수가 천 주 단위라 확인 필요)")
    return tuple(out)


def due_date(calendar, day: dt.date, kind: str, n: int) -> dt.date:
    """보고 기한. 휴장일 달력이 그날까지 확인되지 않았으면 CalendarNotLoadedError."""
    def roll(d: dt.date) -> dt.date:
        while not calendar.is_business_day(d):
            d += dt.timedelta(days=1)
        return d
    if kind == "BUSINESS_DAYS":
        return calendar.add_business_days(day, n)
    if kind == "CALENDAR_DAYS":
        return roll(day + dt.timedelta(days=n))
    if kind == "NEXT_MONTH_DAY":
        y, m = (day.year + 1, 1) if day.month == 12 else (day.year, day.month + 1)
        return roll(dt.date(y, m, min(n, monthcal.monthrange(y, m)[1])))
    raise DisclosureError(f"모르는 기한 방식이에요: {kind}")


# ---------- 읽기 ----------

_RULE_COLS = ("r.rule_code, r.method, r.sort_order, v.id, v.effective_from, v.name, v.threshold_pct, v.step_pct,"
              " v.basis, v.in_use, v.reason, v.set_by")


def _rule(row) -> Rule:
    return Rule(*row)


def rules_on(conn, day: dt.date, in_use_only: bool = True) -> list[Rule]:
    """그날 적용 중인 기준선 (기준선마다 그날까지 마지막 이력 행). 순서대로."""
    rows = conn.execute(
        f"select {_RULE_COLS} from disclosure_rules r join lateral ("
        " select * from disclosure_rule_versions v where v.rule_code = r.rule_code and v.effective_from <= %s"
        " order by v.effective_from desc, v.id desc limit 1) v on true order by r.sort_order, r.rule_code",
        (day,)).fetchall()
    out = [_rule(r) for r in rows]
    return [r for r in out if r.in_use] if in_use_only else out


def rule(conn, code: str, day: dt.date) -> Rule:
    found = [r for r in rules_on(conn, day, in_use_only=False) if r.code == code]
    if not found:
        exists = conn.execute("select 1 from disclosure_rules where rule_code = %s", (code,)).fetchone()
        raise DisclosureError(f"{day}에 적용 중인 행이 없는 기준선이에요: {code}" if exists else f"없는 기준선이에요: {code}")
    return found[0]


def rule_history(conn, code: str) -> list[tuple]:
    """(id, 적용시작일, 이름, 기준선, 변동폭, 근거, 사용, 사유, 바꾼 사람, 기록 시각), 시작일이 늦은 행부터."""
    return conn.execute(
        "select id, effective_from, name, threshold_pct, step_pct, basis, in_use, reason, set_by, created_at"
        " from disclosure_rule_versions where rule_code = %s order by effective_from desc, id desc", (code,)).fetchall()


def dues_on(conn, code: str, day: dt.date) -> dict[str, Due]:
    """보유 목적별로 그날 적용 중인 기한 (ANY 포함)."""
    rows = conn.execute(
        "select distinct on (purpose) id, rule_code, purpose, effective_from, due_kind, due_n, reason, set_by"
        " from disclosure_dues where rule_code = %s and effective_from <= %s"
        " order by purpose, effective_from desc, id desc", (code, day)).fetchall()
    return {r[2]: Due(*r) for r in rows}


def due_on(conn, code: str, purpose: str | None, day: dt.date) -> Due | None:
    """그 보유 목적의 기한, 없으면 목적 무관(ANY) 기한."""
    dues = dues_on(conn, code, day)
    return (dues.get(purpose) if purpose else None) or dues.get("ANY")


def due_history(conn, code: str) -> list[tuple]:
    return conn.execute(
        "select id, purpose, effective_from, due_kind, due_n, reason, set_by, created_at from disclosure_dues"
        " where rule_code = %s order by effective_from desc, purpose, id desc", (code,)).fetchall()


def purpose_on(conn, company_id: str, symbol: str | None, day: dt.date) -> str | None:
    """그날 보유 목적: 종목에 정한 행이 먼저, 없으면 법인 전체 행. 아무것도 없으면 None (가장 짧은 기한)."""
    row = conn.execute(
        "select purpose from company_hold_purposes where company_id = %s and effective_from <= %s"
        " and (symbol = %s or symbol is null) order by (symbol is null), effective_from desc, id desc limit 1",
        (company_id, day, symbol)).fetchone()
    return row[0] if row else None


def purposes_on(conn, day: dt.date) -> list[tuple]:
    """법인(·종목)마다 그날 보유 목적 행: (법인, 종목, 목적, 적용시작일, 사유, 바꾼 사람)."""
    return conn.execute(
        "select distinct on (company_id, coalesce(symbol, '')) company_id, symbol, purpose, effective_from, reason, set_by"
        " from company_hold_purposes where effective_from <= %s"
        " order by company_id, coalesce(symbol, ''), effective_from desc, id desc", (day,)).fetchall()


def related_on(conn, company_id: str, day: dt.date) -> dict[str, int]:
    """그날 법인의 특별관계자 보유 (종목별 합계, 관계자마다 그날까지 마지막 행)."""
    rows = conn.execute(
        "select symbol, sum(qty) from (select distinct on (symbol, holder) symbol, qty from related_holdings"
        " where company_id = %s and effective_from <= %s order by symbol, holder, effective_from desc, id desc) m"
        " group by symbol", (company_id, day)).fetchall()
    return {s: int(q) for s, q in rows if q}


def related_rows(conn, day: dt.date) -> list[tuple]:
    """관계자마다 그날 행: (법인, 종목, 관계자, 수량, 적용시작일, 사유, 입력한 사람)."""
    return conn.execute(
        "select distinct on (company_id, symbol, holder) company_id, symbol, holder, qty, effective_from, reason, set_by"
        " from related_holdings where effective_from <= %s"
        " order by company_id, symbol, holder, effective_from desc, id desc", (day,)).fetchall()


CURRENT = "not exists (select 1 from disclosure_events x where x.supersedes_id = e.event_id)"


def bases(conn, company_id: str, day: dt.date, inclusive: bool = True) -> dict[tuple[str, str], Decimal]:
    """(기준선, 종목)마다 마지막으로 보고한 지분율: 대체되지 않은 사유 있는 사건 가운데 마지막 행의 후 지분율."""
    op = "<=" if inclusive else "<"
    rows = conn.execute(
        "select distinct on (e.rule_code, e.symbol) e.rule_code, e.symbol, e.after_pct from disclosure_events e"
        f" where e.company_id = %s and e.event_date {op} %s and e.kind <> 'NONE' and {CURRENT}"
        " order by e.rule_code, e.symbol, e.event_date desc, e.event_id desc", (company_id, day)).fetchall()
    return {(r, s): p for r, s, p in rows}


def company_of(conn, account_id: str) -> str | None:
    row = conn.execute("select company_id from trading_accounts where account_id = %s", (account_id,)).fetchone()
    return row[0] if row else None


def watch_on(conn, company_id: str | None, day: dt.date) -> Watch | None:
    """주문 검증용. 사용 중인 기준선이 없으면 None (표시하지 않아요)."""
    if company_id is None:
        return None
    rules = tuple(rules_on(conn, day))
    if not rules:
        return None
    return Watch(rules, related_on(conn, company_id, day), bases(conn, company_id, day))


def _company_qty(conn, company_id: str, symbol: str, day: dt.date, inclusive: bool) -> int:
    op = "<=" if inclusive else "<"
    return int(conn.execute(
        "select coalesce(sum(p.qty_delta), 0) from position_ledger p join trading_accounts t using (account_id)"
        f" where t.company_id = %s and p.symbol = %s and p.trade_date {op} %s", (company_id, symbol, day)).fetchone()[0])


def _listed(conn, symbol: str, day: dt.date) -> int | None:
    row = conn.execute(
        "select listed_shares_k from instrument_master where symbol = %s and valid_from <= %s and listed"
        " order by valid_from desc, master_id desc limit 1", (symbol, day)).fetchone()
    return int(row[0]) * 1000 if row and row[0] else None


@dataclass(frozen=True)
class Event:
    event_id: int
    company_id: str
    symbol: str
    rule_code: str
    rule_name: str
    threshold: Decimal
    kind: str
    event_date: dt.date
    before_qty: int
    after_qty: int
    related_qty: int
    listed_shares: int
    before_pct: Decimal
    after_pct: Decimal
    base_pct: Decimal | None
    due_date: dt.date | None
    purpose: str | None
    due_kind: str | None
    due_n: int | None
    supersedes_id: int | None
    detected_by: str
    detected_at: dt.datetime
    status: str | None = None          # 마지막 처리 (FILED / NOT_REQUIRED / None 보고 대기)
    filed_on: dt.date | None = None
    dart_no: str | None = None

    @property
    def no(self) -> str:
        return event_no(self.event_id)

    @property
    def title(self) -> str:
        """사건명: 대량보유 5% 넘음."""
        return f"{self.rule_name.split()[0]} {fmt_pct(self.threshold)}% {KIND_TEXT[self.kind]}"

    @property
    def open(self) -> bool:
        return self.kind != "NONE" and self.status is None


_EVENT_SQL = (
    "select e.event_id, e.company_id, e.symbol, e.rule_code, v.name, v.threshold_pct, e.kind, e.event_date,"
    " e.before_qty, e.after_qty, e.related_qty, e.listed_shares, e.before_pct, e.after_pct, e.base_pct, e.due_date,"
    " e.purpose, d.due_kind, d.due_n, e.supersedes_id, e.detected_by, e.detected_at, f.status, f.filed_on, f.dart_no"
    " from disclosure_events e join disclosure_rule_versions v on v.id = e.version_id"
    " left join disclosure_dues d on d.id = e.due_id"
    " left join lateral (select status, filed_on, dart_no from disclosure_filings f where f.event_id = e.event_id"
    "   order by f.id desc limit 1) f on true")


def events(conn, *, current_only: bool = True, company_id: str | None = None) -> list[Event]:
    """사건, 늦은 사건일·번호부터. `current_only`면 대체된 행과 사유 없음 행을 빼요."""
    where, args = [], []
    if current_only:
        where += [CURRENT, "e.kind <> 'NONE'"]
    if company_id:
        where.append("e.company_id = %s")
        args.append(company_id)
    sql = _EVENT_SQL + (" where " + " and ".join(where) if where else "") + " order by e.event_date desc, e.event_id desc"
    return [Event(*r) for r in conn.execute(sql, args)]


def event(conn, event_id: int) -> Event:
    row = conn.execute(_EVENT_SQL + " where e.event_id = %s", (event_id,)).fetchone()
    if row is None:
        raise DisclosureError(f"없는 사건이에요: {event_no(event_id)}")
    return Event(*row)


def filings(conn, event_id: int) -> list[tuple]:
    """(id, 처리, 제출일, DART 접수번호, 메모, 처리 주체, 기록 시각), 오래된 행부터."""
    return conn.execute("select id, status, filed_on, dart_no, note, recorded_by, recorded_at from disclosure_filings"
                        " where event_id = %s order by id", (event_id,)).fetchall()


def basis_rows(conn, ev: Event) -> list[tuple]:
    """사건의 계산 근거: (날짜, 변동 내용, 수량 변화, 법인 보유, 특별관계자, 합계, 지분율). 마지막 보고 기준 줄,
    그날 계좌별 체결 줄들 (체결 순서대로 누적)."""
    own = ev.before_qty - _related_before(conn, ev)
    rel_before = ev.before_qty - own
    rows = [(ev.event_date, "전날까지" + (f" (마지막 보고 {fmt_pct(ev.base_pct)}%)"
                                                              if ev.base_pct is not None else ""),
             None, own, rel_before, ev.before_qty, ev.before_pct)]
    for acct, delta, exec_id in conn.execute(
            "select p.account_id, p.qty_delta, p.exec_id from position_ledger p join trading_accounts t using (account_id)"
            " where t.company_id = %s and p.symbol = %s and p.trade_date = %s order by p.event_seq, p.id",
            (ev.company_id, ev.symbol, ev.event_date)):
        own += int(delta)
        total = own + rel_before
        what = "권리 수량 변경" if exec_id.startswith("CA-") else f"{'매수' if delta > 0 else '매도'} 체결"
        rows.append((ev.event_date, f"{acct} {what}", int(delta), own, rel_before, total,
                     pct(total, ev.listed_shares)))
    if ev.related_qty != rel_before:
        rows.append((ev.event_date, "특별관계자 보유 변경", ev.related_qty - rel_before, own, ev.related_qty,
                     own + ev.related_qty, pct(own + ev.related_qty, ev.listed_shares)))
    return rows


def _related_before(conn, ev: Event) -> int:
    return related_on(conn, ev.company_id, ev.event_date - dt.timedelta(days=1)).get(ev.symbol, 0)


# ---------- 찾기 ----------

@dataclass
class ScanResult:
    found: list[Event] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _lock(conn) -> None:
    conn.execute("select pg_advisory_xact_lock(hashtext('ministp.disclosures'))")


def _current_on(conn, company_id: str, symbol: str, code: str, day: dt.date):
    return conn.execute(
        "select e.event_id, e.kind, e.before_qty, e.after_qty from disclosure_events e"
        f" where e.company_id = %s and e.symbol = %s and e.rule_code = %s and e.event_date = %s and {CURRENT}"
        " order by e.event_id desc limit 1", (company_id, symbol, code, day)).fetchone()


def scan(conn, calendar, day: dt.date, company_id: str | None = None, by: str = "disclose scan") -> ScanResult:
    """`day`(체결일)에 수량이 바뀐 주식마다 기준선을 보고 사건을 남겨요. 여러 번 해도 같은 사건은 한 번만 남아요."""
    out = ScanResult()
    with conn.transaction():
        _lock(conn)
        rules = rules_on(conn, day)
        if not rules:
            return out
        companies = [company_id] if company_id else [
            c for (c,) in conn.execute("select company_id from companies order by company_id")]
        for comp in companies:
            symbols = {s for (s,) in conn.execute(
                "select distinct p.symbol from position_ledger p join trading_accounts t using (account_id)"
                " join instruments i using (symbol) where t.company_id = %s and p.trade_date = %s"
                " and i.asset_type = 'STOCK'", (comp, day))}
            symbols |= {s for (s,) in conn.execute(
                "select distinct symbol from related_holdings where company_id = %s and effective_from = %s",
                (comp, day))}
            symbols |= {s for (s,) in conn.execute(
                "select distinct symbol from disclosure_events where company_id = %s and event_date = %s", (comp, day))}
            if not symbols:
                continue
            rel_before = related_on(conn, comp, day - dt.timedelta(days=1))
            rel_after = related_on(conn, comp, day)
            base = bases(conn, comp, day, inclusive=False)
            purpose_cache: dict[str, str | None] = {}
            for sym in sorted(symbols):
                listed = _listed(conn, sym, day)
                before = _company_qty(conn, comp, sym, day, False) + rel_before.get(sym, 0)
                after = _company_qty(conn, comp, sym, day, True) + rel_after.get(sym, 0)
                if listed is None:
                    if before != after:
                        out.notes.append(f"{comp} {sym}: {day} 종목 마스터에 상장주식수가 없어 지분율을 못 봤어요")
                    continue
                b, a = pct(before, listed), pct(after, listed)
                for r in rules:
                    kind = detect(r.method, r.threshold, r.step, b, a, base.get((r.code, sym)), before != after)
                    prev = _current_on(conn, comp, sym, r.code, day)
                    if prev is not None:
                        if prev[1] == (kind or "NONE") and (prev[2], prev[3]) == (before, after):
                            continue
                    elif kind is None:
                        continue
                    due = dd = None
                    if sym not in purpose_cache:
                        purpose_cache[sym] = purpose_on(conn, comp, sym, day)
                    purpose = purpose_cache[sym]
                    if kind:
                        due = due_on(conn, r.code, purpose, day)
                        if due is None:
                            out.notes.append(f"{comp} {sym} {r.short}: 기한 행이 없어 사건을 남기지 못했어요")
                            continue
                        try:
                            dd = due_date(calendar, day, due.kind, due.n)
                        except CalendarNotLoadedError as e:
                            out.notes.append(f"{comp} {sym} {r.short}: 보고 기한을 계산하지 못했어요 ({e})")
                            continue
                    new_id = conn.execute(
                        "insert into disclosure_events (company_id, symbol, rule_code, version_id, due_id, purpose, kind,"
                        " event_date, before_qty, after_qty, related_qty, listed_shares, before_pct, after_pct, base_pct,"
                        " due_date, supersedes_id, detected_by) values"
                        " (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) returning event_id",
                        (comp, sym, r.code, r.version_id, due.id if due else None, purpose, kind or "NONE", day,
                         before, after, rel_after.get(sym, 0), listed, b, a, base.get((r.code, sym)), dd,
                         prev[0] if prev else None, by)).fetchone()[0]
                    out.found.append(event(conn, new_id))
        if out.found:
            audit.record(conn, "DISCLOSE_SCAN", target=day.isoformat(),
                         detail={"company": company_id, "events": [
                             {"no": e.no, "symbol": e.symbol, "rule": e.rule_code, "kind": e.kind,
                              "after_pct": str(e.after_pct), "due": e.due_date.isoformat() if e.due_date else None,
                              "supersedes": event_no(e.supersedes_id) if e.supersedes_id else None}
                             for e in out.found]})
    return out


def scan_range(conn, calendar, date_from: dt.date, date_to: dt.date, company_id: str | None = None,
               by: str = "disclose scan") -> ScanResult:
    """기간의 체결일마다 `scan` (지난 날을 처음 찾거나 다시 찾을 때)."""
    total = ScanResult()
    days = [d for (d,) in conn.execute(
        "select distinct trade_date from position_ledger where trade_date between %s and %s"
        " union select distinct effective_from from related_holdings where effective_from between %s and %s"
        " order by 1", (date_from, date_to, date_from, date_to))]
    for d in days:
        r = scan(conn, calendar, d, company_id, by)
        total.found += r.found
        total.notes += r.notes
    return total


def summary(found: list[Event]) -> list[str]:
    """찾은 사건을 사람이 읽는 줄로 (daily 출력, 화면 처리 결과)."""
    out = []
    for e in found:
        if e.kind == "NONE":
            out.append(f"공시 {e.no}: {e.company_id} {e.symbol} {event_no(e.supersedes_id)}를 다시 보니 보고 사유가 없어요")
        else:
            out.append(f"공시 {e.no}: {e.company_id} {e.symbol} {e.title} ({fmt_pct(e.before_pct)}% → "
                       f"{fmt_pct(e.after_pct)}%), 보고 기한 {e.due_date}")
    return out


# ---------- 쓰기 ----------

def _actor(conn, today: dt.date, admin: bool) -> str:
    """기준선·기한은 모든 계좌의 권한 관리 권한(결재 사용자가 있을 때), 나머지는 누구나 (이름은 감사 로그에)."""
    from . import approval
    by = approval.actor()
    if admin and approval.has_users(conn):
        approval.require(conn, by, "RIGHTS_ADMIN", None, today)
    return by


def _reason(reason: str | None, what: str) -> str:
    reason = (reason or "").strip()
    if not reason:
        raise DisclosureError(f"{what} 사유를 적어 주세요.")
    return reason


def _pct_value(text, what: str, allow_none: bool = False) -> Decimal | None:
    if text is None or str(text).strip() in ("", "none", "없음"):
        if allow_none:
            return None
        raise DisclosureError(f"{what}을 적어 주세요.")
    try:
        v = Decimal(str(text).strip().rstrip("%p").rstrip("%"))
    except InvalidOperation:
        raise DisclosureError(f"{what}은 숫자(%)로 적어요: {text}") from None
    if not (Decimal(0) < v <= HUNDRED) or v != v.quantize(PCT_Q):
        raise DisclosureError(f"{what}은 0보다 크고 100 이하, 소수 넷째 자리까지예요: {text}")
    return v


def _due(kind: str, n) -> tuple[str, int]:
    kind = (kind or "").strip().upper()
    if kind not in DUE_KINDS:
        raise DisclosureError(f"기한 방식은 {', '.join(DUE_KINDS)} 가운데 하나예요: {kind}")
    try:
        n = int(n)
    except (TypeError, ValueError):
        raise DisclosureError(f"기한 숫자 N은 정수예요: {n}") from None
    if not 1 <= n <= (31 if kind == "NEXT_MONTH_DAY" else 366):
        raise DisclosureError(f"기한 숫자 N이 범위를 벗어났어요: {n}")
    return kind, n


def _name(name: str) -> str:
    name = " ".join((name or "").split())
    if not name or len(name) > 30:
        raise DisclosureError("기준선 이름은 1~30자예요.")
    return name


def add_rule(conn, code: str, method: str, name: str, threshold, today: dt.date, *, step=None, basis: str = "",
             due_kind: str = "BUSINESS_DAYS", due_n=5, effective_from: dt.date | None = None,
             in_use: bool = True, reason: str | None = None) -> Rule:
    """기준선을 만들어요. 계산 방식은 나중에 바꾸지 않고, 목적 무관(ANY) 기한 행도 함께 만들어요."""
    code = (code or "").strip().upper()
    if not RULE_CODE_RE.match(code):
        raise DisclosureError(f"기준선 코드는 영문 대문자로 시작하는 2~30자(대문자·숫자·_)예요: {code}")
    method = (method or "").strip().upper()
    if method not in METHODS:
        raise DisclosureError(f"계산 방식은 {', '.join(METHODS)} 가운데 하나예요: {method}")
    name = _name(name)
    threshold = _pct_value(threshold, "기준선")
    step = _pct_value(step, "변동폭", allow_none=True)
    if (method == "CROSS_STEP") != (step is not None):
        raise DisclosureError("변동폭은 '넘음·내려감 + 변동폭'(CROSS_STEP) 기준선에만, 반드시 적어요.")
    basis = (basis or "").strip()
    if not basis:
        raise DisclosureError("근거(법령·조문)를 적어 주세요.")
    due_kind, due_n = _due(due_kind, due_n)
    reason = _reason(reason or "기준선 등록", "기준선 등록")
    since = effective_from or today
    with conn.transaction():
        _lock(conn)
        by = _actor(conn, today, admin=True)
        if conn.execute("select 1 from disclosure_rules where rule_code = %s", (code,)).fetchone():
            raise DisclosureError(f"이미 있는 기준선이에요: {code}")
        order = conn.execute("select coalesce(max(sort_order), 0) + 1 from disclosure_rules").fetchone()[0]
        conn.execute("insert into disclosure_rules (rule_code, method, sort_order, created_by) values (%s, %s, %s, %s)",
                     (code, method, order, by))
        conn.execute("insert into disclosure_rule_versions (rule_code, effective_from, name, threshold_pct, step_pct,"
                     " basis, in_use, reason, set_by) values (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                     (code, since, name, threshold, step, basis, in_use, reason, by))
        conn.execute("insert into disclosure_dues (rule_code, purpose, effective_from, due_kind, due_n, reason, set_by)"
                     " values (%s, 'ANY', %s, %s, %s, %s, %s)", (code, since, due_kind, due_n, reason, by))
        audit.record(conn, "DISCLOSE_RULE_ADD", target=code,
                     detail={"method": method, "name": name, "threshold": str(threshold),
                             "step": None if step is None else str(step), "basis": basis,
                             "due": due_text(due_kind, due_n), "effective_from": since.isoformat(), "in_use": in_use})
    return rule(conn, code, since)


def set_rule(conn, code: str, today: dt.date, *, reason: str | None, effective_from: dt.date | None = None,
             name: str | None = None, threshold=None, step=_UNSET, basis: str | None = None,
             in_use: bool | None = None) -> Rule:
    """기준선 값을 바꿔요: 그 적용시작일의 행을 바탕으로 바꾼 값을 담은 새 이력 행. 지난 사건은 그대로예요."""
    code = (code or "").strip().upper()
    since = effective_from or today
    reason = _reason(reason, "기준선 변경")
    with conn.transaction():
        _lock(conn)
        by = _actor(conn, today, admin=True)
        try:
            before = rule(conn, code, since)
        except DisclosureError:
            before = rule(conn, code, max(r[1] for r in rule_history(conn, code))) if rule_history(conn, code) else None
            if before is None:
                raise
        after = {"name": before.name, "threshold": before.threshold, "step": before.step, "basis": before.basis,
                 "in_use": before.in_use}
        if name is not None:
            after["name"] = _name(name)
        if threshold is not None and str(threshold).strip():
            after["threshold"] = _pct_value(threshold, "기준선")
        if step is not _UNSET and not (step is None and before.method != "CROSS_STEP"):
            if str(step or "").strip():
                after["step"] = _pct_value(step, "변동폭")
        if basis is not None and basis.strip():
            after["basis"] = basis.strip()
        if in_use is not None:
            after["in_use"] = in_use
        if before.method != "CROSS_STEP" and after["step"] is not None:
            raise DisclosureError("변동폭은 '넘음·내려감 + 변동폭'(CROSS_STEP) 기준선에만 있어요.")
        changed = {k: [str(getattr(before, k)) if isinstance(getattr(before, k), Decimal) else getattr(before, k),
                       str(v) if isinstance(v, Decimal) else v]
                   for k, v in after.items() if getattr(before, k) != v}
        if not changed:
            raise DisclosureError("바뀐 값이 없어요.")
        conn.execute("insert into disclosure_rule_versions (rule_code, effective_from, name, threshold_pct, step_pct,"
                     " basis, in_use, reason, set_by) values (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                     (code, since, after["name"], after["threshold"], after["step"], after["basis"], after["in_use"],
                      reason, by))
        audit.record(conn, "DISCLOSE_RULE_SET", target=code,
                     detail={"effective_from": since.isoformat(), "reason": reason, **changed})
    return rule(conn, code, since)


def set_due(conn, code: str, purpose: str, kind: str, n, today: dt.date, *, reason: str | None,
            effective_from: dt.date | None = None) -> Due:
    code = (code or "").strip().upper()
    purpose = (purpose or "ANY").strip().upper()
    if purpose not in ("ANY",) + PURPOSES:
        raise DisclosureError(f"보유 목적은 ANY, {', '.join(PURPOSES)} 가운데 하나예요: {purpose}")
    kind, n = _due(kind, n)
    reason = _reason(reason, "기한 변경")
    since = effective_from or today
    with conn.transaction():
        _lock(conn)
        by = _actor(conn, today, admin=True)
        if not conn.execute("select 1 from disclosure_rules where rule_code = %s", (code,)).fetchone():
            raise DisclosureError(f"없는 기준선이에요: {code}")
        before = dues_on(conn, code, since).get(purpose)
        if before is not None and (before.kind, before.n) == (kind, n):
            raise DisclosureError("바뀐 값이 없어요.")
        conn.execute("insert into disclosure_dues (rule_code, purpose, effective_from, due_kind, due_n, reason, set_by)"
                     " values (%s, %s, %s, %s, %s, %s, %s)", (code, purpose, since, kind, n, reason, by))
        audit.record(conn, "DISCLOSE_DUE_SET", target=f"{code}.{purpose}",
                     detail={"effective_from": since.isoformat(), "before": before.text if before else None,
                             "after": due_text(kind, n), "reason": reason})
    return dues_on(conn, code, since)[purpose]


def _company(conn, company_id: str) -> str:
    company_id = (company_id or "").strip().upper()
    if not conn.execute("select 1 from companies where company_id = %s", (company_id,)).fetchone():
        raise DisclosureError(f"없는 법인이에요: {company_id}")
    return company_id


def _symbol(symbol: str | None, required: bool) -> str | None:
    symbol = (symbol or "").strip().upper() or None
    if symbol is None:
        if required:
            raise DisclosureError("종목코드를 적어 주세요.")
        return None
    if not SYMBOL_RE.match(symbol):
        raise DisclosureError(f"종목코드는 6자리예요: {symbol}")
    return symbol


def set_purpose(conn, company_id: str, purpose: str, today: dt.date, *, reason: str | None, symbol: str | None = None,
                effective_from: dt.date | None = None) -> None:
    """법인 전체(또는 법인·종목)의 보유 목적. 그날부터 생기는 사건의 기한에 쓰여요."""
    purpose = (purpose or "").strip().upper()
    if purpose not in PURPOSES:
        raise DisclosureError(f"보유 목적은 {', '.join(PURPOSES)} 가운데 하나예요: {purpose}")
    reason = _reason(reason, "보유 목적 변경")
    since = effective_from or today
    with conn.transaction():
        company_id = _company(conn, company_id)
        symbol = _symbol(symbol, required=False)
        by = _actor(conn, today, admin=False)
        conn.execute("insert into company_hold_purposes (company_id, symbol, purpose, effective_from, reason, set_by)"
                     " values (%s, %s, %s, %s, %s, %s)", (company_id, symbol, purpose, since, reason, by))
        audit.record(conn, "HOLD_PURPOSE_SET", target=f"{company_id}.{symbol}" if symbol else company_id,
                     detail={"purpose": purpose, "effective_from": since.isoformat(), "reason": reason})


def set_related(conn, company_id: str, symbol: str, holder: str, qty, today: dt.date, *, reason: str | None,
                effective_from: dt.date | None = None) -> None:
    """특별관계자 한 명(곳)의 보유 수량. 0이면 그날부터 없음."""
    holder = " ".join((holder or "").split())
    if not holder or len(holder) > 50:
        raise DisclosureError("관계자는 1~50자로 적어요 (예 대표이사, 계열사명).")
    try:
        qty = int(str(qty).replace(",", ""))
    except (TypeError, ValueError):
        raise DisclosureError(f"수량은 0 이상의 정수예요: {qty}") from None
    if qty < 0:
        raise DisclosureError(f"수량은 0 이상의 정수예요: {qty}")
    reason = _reason(reason, "특별관계자 보유 입력")
    since = effective_from or today
    with conn.transaction():
        company_id = _company(conn, company_id)
        symbol = _symbol(symbol, required=True)
        by = _actor(conn, today, admin=False)
        conn.execute("insert into related_holdings (company_id, symbol, holder, qty, effective_from, reason, set_by)"
                     " values (%s, %s, %s, %s, %s, %s, %s)", (company_id, symbol, holder, qty, since, reason, by))
        audit.record(conn, "RELATED_HOLDING_SET", target=f"{company_id}.{symbol}",
                     detail={"holder": holder, "qty": qty, "effective_from": since.isoformat(), "reason": reason})


def _closable(conn, event_id: int) -> Event:
    ev = event(conn, event_id)
    if ev.kind == "NONE":
        raise DisclosureError(f"{ev.no}는 보고 사유가 없는 행이에요.")
    if conn.execute("select 1 from disclosure_events where supersedes_id = %s", (event_id,)).fetchone():
        raise DisclosureError(f"{ev.no}는 다시 찾은 새 사건으로 대체됐어요. 새 사건을 처리해 주세요.")
    return ev


def file(conn, event_id: int, filed_on: dt.date, dart_no: str, today: dt.date, note: str = "") -> Event:
    """보고함: DART 접수번호(14자리)와 제출일. 다시 적으면 마지막 행이 이겨요."""
    dart_no = (dart_no or "").strip().replace("-", "")
    if not DART_NO_RE.match(dart_no):
        raise DisclosureError(f"DART 접수번호는 숫자 14자리예요: {dart_no}")
    if filed_on > today:
        raise DisclosureError(f"제출일이 오늘({today})보다 뒤예요: {filed_on}")
    with conn.transaction():
        _lock(conn)
        ev = _closable(conn, event_id)
        if filed_on < ev.event_date:
            raise DisclosureError(f"제출일이 사건일({ev.event_date})보다 앞이에요: {filed_on}")
        by = _actor(conn, today, admin=False)
        conn.execute("insert into disclosure_filings (event_id, status, filed_on, dart_no, note, recorded_by)"
                     " values (%s, 'FILED', %s, %s, %s, %s)", (event_id, filed_on, dart_no, (note or "").strip(), by))
        late = ev.due_date is not None and filed_on > ev.due_date
        audit.record(conn, "DISCLOSE_FILE", target=ev.no,
                     detail={"filed_on": filed_on.isoformat(), "dart_no": dart_no, "due": str(ev.due_date),
                             "late": late or None})
    return event(conn, event_id)


def skip(conn, event_id: int, note: str, today: dt.date) -> Event:
    """보고 불필요: 까닭을 적어요 (예 특별관계자 합산 착오, 신주 발행으로 비율만 바뀜)."""
    note = (note or "").strip()
    if not note:
        raise DisclosureError("보고하지 않아도 되는 까닭을 적어 주세요.")
    with conn.transaction():
        _lock(conn)
        ev = _closable(conn, event_id)
        by = _actor(conn, today, admin=False)
        conn.execute("insert into disclosure_filings (event_id, status, note, recorded_by) values (%s, 'NOT_REQUIRED', %s, %s)",
                     (event_id, note, by))
        audit.record(conn, "DISCLOSE_SKIP", target=ev.no, detail={"note": note})
    return event(conn, event_id)


def business_days_left(calendar, today: dt.date, due: dt.date) -> int | None:
    """오늘부터 기한까지 남은 영업일 (기한이 지났으면 음수, 달력을 모르면 None)."""
    try:
        if due >= today:
            return calendar.business_days_between(today, due)
        return -calendar.business_days_between(due, today)
    except CalendarNotLoadedError:
        return None
