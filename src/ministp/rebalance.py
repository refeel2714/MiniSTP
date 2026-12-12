"""정기 리밸런싱 (스펙 R-152): 지정한 날마다 계좌를 목표 자산배분(R-122)으로 되돌리는 주문안을 결재로 넘겨요.

- 일정은 계좌마다 적용 시작일이 있는 이력이에요(`rebalance_schedules`). 주기는 월말·분기말·반기말·연말(그 달의
  마지막 영업일)과 매월 N일(휴장이면 앞 영업일, 그 달에 없는 날이면 말일), 끔이에요. 대상은 범위 밖 자산군만(기본)
  또는 목표가 있는 모든 자산군이에요.
- 정기 실행: 기준일 일 마감(`daily`) 뒤에 그날 종가로 주문안을 계산해, 다음 영업일 시가(시장가) 바스켓 한 건으로
  결재 요청해요. 자동 전송은 없어요. 승인과 전송은 다른 주문과 같아요(STP-5100, run).
- 수동 실행: 화면(STP-1120 리밸런싱 주문안 탭의 결재 요청)이나 `rebalance run`으로 아무 때나 돌려요. 주문일은 장 마감 전이면
  오늘, 아니면 다음 영업일이에요.
- 실행마다 결과를 한 행으로 남겨요(`rebalance_runs`): 결재 요청 · 범위 안 · 낼 줄 없음 · 못 함과 그 까닭, 지침·목표
  번호·총자산·괴리, 계산 근거(JSON). 정기 실행은 계좌·기준일마다 한 번이에요(못 함이면 고친 뒤 다시 돌려요).
- 일정을 정하는 일은 그 계좌의 권한 관리자가 해요(결재 사용자가 없으면 누구나). 결재 요청은 실행한 사람(일 마감이면
  daily를 돌린 사람)의 주문 작성 권한으로 올라가요.
"""
from __future__ import annotations

import calendar as _cal
import datetime as dt
import json
from dataclasses import dataclass

from . import audit
from .ops import OpsError

FREQUENCIES = {"OFF": "끔", "MONTH_END": "월말", "QUARTER_END": "분기말", "HALF_END": "반기말", "YEAR_END": "연말",
               "MONTH_DAY": "매월 지정일"}
SCOPES = {"OUT_OF_RANGE": "범위 밖만", "ALL": "전부"}
KINDS = {"SCHEDULED": "정기", "MANUAL": "수동"}
STATUSES = {"REQUESTED": "결재 요청", "IN_RANGE": "범위 안", "NO_LINES": "낼 줄 없음", "FAILED": "못 함"}
MONTHS = {"MONTH_END": range(1, 13), "QUARTER_END": (3, 6, 9, 12), "HALF_END": (6, 12), "YEAR_END": (12,),
          "MONTH_DAY": range(1, 13)}


class RebalanceError(OpsError):
    pass


@dataclass(frozen=True)
class Schedule:
    schedule_id: int
    account_id: str
    frequency: str
    month_day: int | None
    scope: str
    effective_from: dt.date
    reason: str
    set_by: str
    created_at: dt.datetime | None = None

    @property
    def on(self) -> bool:
        return self.frequency != "OFF"

    @property
    def text(self) -> str:
        if self.frequency == "MONTH_DAY":
            return f"매월 {self.month_day}일"
        return FREQUENCIES.get(self.frequency, self.frequency)


COLUMNS = "schedule_id, account_id, frequency, month_day, scope, effective_from, reason, set_by, created_at"


def schedule_on(conn, account_id: str, day: dt.date) -> Schedule | None:
    """계좌에 `day`에 걸리는 일정. 없으면 None."""
    row = conn.execute(f"select {COLUMNS} from rebalance_schedules where account_id = %s and effective_from <= %s"
                       " order by effective_from desc, schedule_id desc limit 1", (account_id, day)).fetchone()
    return Schedule(*row) if row else None


def schedule_history(conn, account_id: str) -> list[Schedule]:
    return [Schedule(*r) for r in conn.execute(
        f"select {COLUMNS} from rebalance_schedules where account_id = %s order by effective_from desc, schedule_id desc",
        (account_id,))]


def parse_frequency(text: str) -> tuple[str, int | None]:
    """`MONTH_END`·`월말`·`분기말`… 또는 `MONTH_DAY:15`·`매월 15일`·`15`."""
    t = (text or "").strip()
    by_name = {v: k for k, v in FREQUENCIES.items()}
    if t.upper() in FREQUENCIES and t.upper() != "MONTH_DAY":
        return t.upper(), None
    if t in by_name and by_name[t] != "MONTH_DAY":
        return by_name[t], None
    digits = "".join(ch for ch in t.upper().replace("MONTH_DAY", "") if ch.isdigit())
    if digits and (t.isdigit() or "MONTH_DAY" in t.upper() or t.startswith("매월")):
        day = int(digits)
        if not 1 <= day <= 31:
            raise RebalanceError(f"매월 날짜는 1~31이에요: {t}")
        return "MONTH_DAY", day
    raise RebalanceError(f"주기는 {', '.join(v for k, v in FREQUENCIES.items() if k != 'MONTH_DAY')} 또는"
                         f" '매월 N일'(MONTH_DAY:N)이에요: {t}")


def parse_scope(text: str | None) -> str:
    t = (text or "OUT_OF_RANGE").strip()
    if t.upper() in SCOPES:
        return t.upper()
    by_name = {v: k for k, v in SCOPES.items()}
    if t in by_name:
        return by_name[t]
    raise RebalanceError(f"대상은 {', '.join(SCOPES.values())}예요: {t}")


def set_schedule(conn, account_id: str, frequency: str, month_day: int | None, scope: str, effective_from: dt.date,
                 reason: str, today: dt.date) -> Schedule:
    """계좌의 정기 리밸런싱 일정을 정해요(새 행). 끌 때는 OFF."""
    from . import limits
    if frequency not in FREQUENCIES:
        raise RebalanceError(f"모르는 주기예요: {frequency}")
    if (frequency == "MONTH_DAY") != (month_day is not None):
        raise RebalanceError("매월 지정일만 날짜(1~31)를 적어요.")
    if scope not in SCOPES:
        raise RebalanceError(f"모르는 대상이에요: {scope}")
    reason = (reason or "").strip()
    if not reason:
        raise RebalanceError("일정을 정하는 사유를 적어 주세요.")
    with conn.transaction():
        conn.execute("select pg_advisory_xact_lock(hashtext('ministp.rebalance.' || %s))", (account_id,))
        by = limits._admin(conn, account_id, today)
        if conn.execute("select 1 from trading_accounts where account_id = %s", (account_id,)).fetchone() is None:
            raise RebalanceError(f"없는 계좌예요: {account_id}")
        last = schedule_on(conn, account_id, dt.date.max)
        if last and effective_from < last.effective_from:
            raise RebalanceError(f"적용 시작일이 지금 일정의 시작일({last.effective_from})보다 빨라요.")
        if last and (last.frequency, last.month_day, last.scope) == (frequency, month_day, scope):
            raise RebalanceError(f"이미 {last.text} · {SCOPES[scope]}이에요.")
        if last is None and frequency == "OFF":
            raise RebalanceError("정기 리밸런싱 일정이 없어요. 끌 것이 없어요.")
        sid = conn.execute("insert into rebalance_schedules (account_id, frequency, month_day, scope, effective_from,"
                           " reason, set_by) values (%s, %s, %s, %s, %s, %s, %s) returning schedule_id",
                           (account_id, frequency, month_day, scope, effective_from, reason, by)).fetchone()[0]
        audit.record(conn, "REBALANCE_SCHEDULE", account_id=account_id, target=str(sid),
                     detail={"before": [last.frequency, last.month_day, last.scope] if last else None,
                             "after": [frequency, month_day, scope], "effective_from": effective_from, "reason": reason})
    return schedule_on(conn, account_id, dt.date.max)   # type: ignore[return-value]


# ---------- 기준일 ----------

def _last_business(calendar, day: dt.date) -> dt.date:
    """`day`이거나 그 앞의 가장 가까운 영업일 (같은 달 안에서 못 찾으면 그 앞 달로 넘어가요)."""
    while not calendar.is_business_day(day):
        day -= dt.timedelta(days=1)
    return day


def base_date(calendar, sched: Schedule, year: int, month: int) -> dt.date | None:
    """그 달의 기준일. 그 달에 기준일이 없으면(분기말 주기의 1월 등) None. 달력이 없는 해면 CalendarNotLoadedError."""
    if not sched.on or month not in MONTHS[sched.frequency]:
        return None
    last = _cal.monthrange(year, month)[1]
    day = dt.date(year, month, min(sched.month_day, last) if sched.frequency == "MONTH_DAY" else last)
    return _last_business(calendar, day)


def next_base_date(calendar, sched: Schedule | None, day: dt.date) -> dt.date | None:
    """`day` 또는 그 뒤의 첫 기준일 (적용 시작일 앞은 건너뛰어요). 일정이 꺼졌거나 달력이 모자라면 None."""
    from .calendar import CalendarNotLoadedError
    if sched is None or not sched.on:
        return None
    y, m = day.year, day.month
    try:
        for _ in range(14):
            b = base_date(calendar, sched, y, m)
            if b is not None and b >= max(day, sched.effective_from):
                return b
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    except CalendarNotLoadedError:
        return None
    return None


def is_base_date(calendar, sched: Schedule | None, day: dt.date) -> bool:
    return sched is not None and sched.on and next_base_date(calendar, sched, day) == day


# ---------- 실행 ----------

@dataclass(frozen=True)
class Run:
    run_id: int
    account_id: str
    base_date: dt.date
    kind: str
    schedule_id: int | None
    scope: str
    status: str
    guide_id: str | None
    target_set_id: int | None
    total_assets: int | None
    drift_pct: object
    trade_date: dt.date | None
    request_no: int | None
    lines: int
    note: str
    inputs: dict
    run_by: str
    created_at: dt.datetime | None = None

    @property
    def request_label(self) -> str:
        from .numbering import request_number
        return request_number(self.request_no) or "" if self.request_no else ""

    @property
    def summary(self) -> str:
        head = f"{KINDS[self.kind]} 리밸런싱 {self.base_date} ({SCOPES[self.scope]}): {STATUSES[self.status]}"
        if self.status == "REQUESTED":
            head += f", {self.trade_date} 주문 {self.request_label} ({self.lines}줄)"
        return head + (f". {self.note}" if self.note else "")


RUN_COLUMNS = ("run_id, account_id, base_date, kind, schedule_id, scope, status, guide_id, target_set_id, total_assets,"
               " drift_pct, trade_date, request_no, lines, note, inputs, run_by, created_at")


def runs(conn, account_id: str, *, limit: int = 200) -> list[Run]:
    """계좌의 리밸런싱 실행, 늦은 것부터."""
    return [Run(*r) for r in conn.execute(f"select {RUN_COLUMNS} from rebalance_runs where account_id = %s"
                                          " order by base_date desc, run_id desc limit %s", (account_id, limit))]


def get(conn, run_id: int) -> Run | None:
    row = conn.execute(f"select {RUN_COLUMNS} from rebalance_runs where run_id = %s", (run_id,)).fetchone()
    return Run(*row) if row else None


def _done(conn, account_id: str, day: dt.date) -> Run | None:
    row = conn.execute(f"select {RUN_COLUMNS} from rebalance_runs where account_id = %s and base_date = %s"
                       " and kind = 'SCHEDULED' and status <> 'FAILED' order by run_id desc limit 1",
                       (account_id, day)).fetchone()
    return Run(*row) if row else None


def _inputs(st, lines, pf) -> dict:
    return {"price_basis": pf.price_basis or "", "total": st.total, "holdings": st.holdings_value, "cash": st.cash,
            "classes": [{"class": c.class_code, "value": c.value, "weight": str(c.weight) if c.weight is not None else None,
                         "target": str(c.target.target) if c.target else None, "state": c.state} for c in st.classes],
            "lines": [{"class": ln.class_code, "symbol": ln.symbol, "side": ln.side, "amount": ln.amount,
                       "price": ln.price, "qty": ln.qty, "note": ln.note} for ln in lines]}


def _record(conn, books, *, day: dt.date, kind: str, sched: Schedule | None, scope: str, status: str, st=None,
            key=None, lines: int = 0, note: str = "", inputs: dict | None = None) -> Run:
    from .approval import actor
    rid = conn.execute(
        "insert into rebalance_runs (account_id, base_date, kind, schedule_id, scope, status, guide_id, target_set_id,"
        " total_assets, drift_pct, trade_date, request_no, lines, note, inputs, run_by) values"
        " (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s) returning run_id",
        (books.account_id, day, kind, sched.schedule_id if sched else None, scope, status,
         st.guide_id if st else None, st.target_set.set_id if st and st.target_set else None,
         st.total if st else None, st.drift if st else None, key.trade_date if key else None,
         key.request_no if key else None, lines, note[:500],
         json.dumps(inputs or {}, ensure_ascii=False, default=str), actor())).fetchone()[0]
    audit.record(conn, "REBALANCE_RUN", "DONE" if status != "FAILED" else "REFUSED", account_id=books.account_id,
                 target=str(rid), detail={"base_date": day, "kind": kind, "scope": scope, "status": status,
                                          "request": str(key) if key else None, "lines": lines, "note": note})
    return get(conn, rid)   # type: ignore[return-value]


def run(books, pf, calendar, now: dt.datetime, day: dt.date, *, kind: str = "MANUAL", scope: str | None = None,
        sched: Schedule | None = None) -> Run:
    """리밸런싱 한 번: 주문안을 계산해 낼 줄이 있으면 바스켓 한 건(시장가)으로 결재 요청하고 실행 행을 남겨요.
    정기 실행은 다음 영업일 주문, 수동 실행은 장 마감 전이면 오늘 주문이에요. 못 하면 까닭을 남기고 Run을 돌려줘요."""
    from . import approval
    from . import asset_allocation as aa
    from .ledger import Side
    conn = books.conn
    scope = scope or (sched.scope if sched else "OUT_OF_RANGE")
    if kind == "SCHEDULED" and sched is None:
        raise RebalanceError("정기 실행에는 일정이 있어야 해요.")
    with conn.transaction():
        conn.execute("select pg_advisory_xact_lock(hashtext('ministp.rebalance.' || %s))", (books.account_id,))
        if kind == "SCHEDULED" and (done := _done(conn, books.account_id, day)):
            return done
        st = None
        try:
            st, lines = aa.plan_for(conn, books, pf, day, all_classes=scope == "ALL")
        except aa.AssetAllocationError as e:
            return _record(conn, books, day=day, kind=kind, sched=sched, scope=scope, status="FAILED", st=st,
                           note=str(e))
        inputs = _inputs(st, lines, pf)
        orders = [approval.Line(ln.symbol, Side(ln.side), ln.qty, None) for ln in lines if ln.side and ln.qty]
        if not orders:
            out = scope == "OUT_OF_RANGE" and not any(c.state in (aa.OVER, aa.UNDER) for c in st.classes)
            return _record(conn, books, day=day, kind=kind, sched=sched, scope=scope,
                           status="IN_RANGE" if out else "NO_LINES", st=st, inputs=inputs,
                           note="" if out else "; ".join(f"{ln.class_name} {ln.symbol or ''} {ln.note}".strip()
                                                         for ln in lines if ln.note) or "조정할 금액이 없어요")
        trade_date = calendar.add_business_days(day, 1) if kind == "SCHEDULED" else approval.order_day(calendar, now)
        try:
            with conn.transaction():
                keys, _ = approval.submit(books, day if kind == "SCHEDULED" else now.date(), trade_date, orders,
                                          basket=True, now=now, prices=pf.prices)
        except OpsError as e:
            return _record(conn, books, day=day, kind=kind, sched=sched, scope=scope, status="FAILED", st=st,
                           inputs=inputs, note=str(e))
        return _record(conn, books, day=day, kind=kind, sched=sched, scope=scope, status="REQUESTED", st=st,
                       key=keys[0], lines=len(orders), inputs=inputs,
                       note="; ".join(f"{ln.class_name} {ln.symbol or ''} {ln.note}".strip() for ln in lines if ln.note))


def run_due(books, calendar, day: dt.date, now: dt.datetime) -> Run | None:
    """일 마감 뒤: `day`가 계좌 일정의 기준일이고 아직 돌리지 않았으면 정기 실행. 아니면 None."""
    from .basket import load_portfolio
    sched = schedule_on(books.conn, books.account_id, day)
    if not is_base_date(calendar, sched, day) or _done(books.conn, books.account_id, day):
        return None
    pf = load_portfolio(books, books.conn, day, now)
    return run(books, pf, calendar, now, day, kind="SCHEDULED", sched=sched)
