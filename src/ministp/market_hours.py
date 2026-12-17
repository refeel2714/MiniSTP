"""날짜별 거래시간 (R-160, 12/12 코어 재점검 F4).

거래소는 해마다 몇 날 장 시간을 바꿔요. 수능일은 10:00 개장·16:30 마감, 새해 첫 거래일은 10:00 개장이에요. 전에는
주문 마감 15:20, 장중 run 15:30, 일 마감(daily) 15:40이 코드에 고정이라 수능일에는 16:20까지 열린 장을 15:20에 닫고,
아직 거래 중인 15:40에 일 마감을 돌렸어요.

* 그날 시간은 `BusinessCalendar.hours(day)`가 알려 줘요. 주문을 받는 때는 개장 ~ 마감 10분 전(마감 동시호가 앞),
  장중 run은 마감까지, 일 마감은 마감 10분 뒤부터, 지난 날 종가 판단(R-55)은 다음 영업일 개장부터예요.
* 등록한 날(`market_hours`, 이 모듈)이 먼저예요. 없으면 새해 첫 거래일은 10:00 개장(코드에 있는 거래소 관례),
  나머지는 평소 09:00~15:30.
* 날짜마다 판을 쌓아요(고치면 다음 판, 지우면 사용 안 함 판 = 평소 시간으로). 지난 날은 바꾸지 않아요:
  그날 주문·마감이 그 시간으로 이미 돌았어요.
* 공지 캘린더(STP-0200)는 등록한 날을 공통 공지 '거래시간 변경'으로 보여 주고, 거래시간 탭에서 등록·삭제해요.
  명령은 `hours list|set|clear`.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from .calendar import REGULAR_HOURS, CalendarNotLoadedError, TradingHours
from .ops import OpsError

COLUMNS = "trade_date, version, open_time, close_time, note, in_use, set_by, created_at"
MIN_SESSION = dt.timedelta(hours=1)


@dataclass(frozen=True)
class Row:
    trade_date: dt.date
    version: int
    open_time: dt.time
    close_time: dt.time
    note: str
    in_use: bool
    set_by: str
    created_at: dt.datetime

    @property
    def hours(self) -> TradingHours:
        return TradingHours(self.open_time, self.close_time, self.note, "SET")


def _rows(conn, sql: str, args=()) -> list[Row]:
    return [Row(*r) for r in conn.execute(sql, args).fetchall()]


def current(conn, date_from: dt.date | None = None, *, in_use_only: bool = True) -> list[Row]:
    """날짜마다 마지막 판 (`date_from`부터, 날짜 순)."""
    return _rows(conn, f"select {COLUMNS} from market_hours_v where (%(f)s::date is null or trade_date >= %(f)s)"
                       " and (not %(u)s or in_use) order by trade_date", {"f": date_from, "u": in_use_only})


def history(conn, day: dt.date) -> list[Row]:
    return _rows(conn, f"select {COLUMNS} from market_hours where trade_date = %s order by version", (day,))


def load(conn) -> dict[dt.date, TradingHours]:
    return {r.trade_date: r.hours for r in current(conn)}


def attach(conn, calendar) -> None:
    """등록한 날짜별 거래시간을 달력에 달아요. 명령은 시작할 때, 화면은 요청마다 불러요(다른 창에서 바꾼 값도 바로 보여요).
    0053을 아직 적용하지 않은 DB(화면 조회)는 평소 시간 그대로예요."""
    if conn.execute("select to_regclass('market_hours_v')").fetchone()[0] is None:
        return
    calendar.set_hours(load(conn))


def _parse_time(text) -> dt.time:
    if isinstance(text, dt.time):
        return text
    raw = str(text or "").strip().replace(".", ":")
    if raw.isdigit() and len(raw) in (3, 4):
        raw = f"{raw[:-2]}:{raw[-2:]}"
    try:
        t = dt.time.fromisoformat(raw if raw.count(":") >= 1 else "")
    except ValueError:
        raise OpsError(f"시각은 10:00이나 1000처럼 적어요: {text}") from None
    return t.replace(second=0, microsecond=0)


def _check_day(calendar, day: dt.date, today: dt.date) -> None:
    if day < today:
        raise OpsError(f"{day}은 지난 날이라 거래시간을 바꾸지 않아요. 그날 주문·마감은 그때 시간으로 이미 돌았어요.")
    if not calendar.is_business_day(day):
        raise OpsError(f"{day}은 영업일이 아니에요. 휴장일에는 거래시간을 적지 않아요.")


def _lock(conn, day: dt.date) -> Row | None:
    conn.execute("select pg_advisory_xact_lock(hashtext(%s))", (f"ministp.market_hours.{day}",))
    rows = _rows(conn, f"select {COLUMNS} from market_hours_v where trade_date = %s", (day,))
    return rows[0] if rows else None


def set_hours(conn, calendar, day: dt.date, open_time, close_time, note: str, by: str, today: dt.date) -> Row:
    """그날 거래시간을 적어요 (있으면 다음 판). 개장 07:00~12:00, 마감 12:00~18:00, 장은 1시간 이상이에요."""
    from . import audit
    _check_day(calendar, day, today)
    o, c = _parse_time(open_time), _parse_time(close_time)
    if not (dt.time(7, 0) <= o <= dt.time(12, 0)) or not (dt.time(12, 0) <= c <= dt.time(18, 0)):
        raise OpsError("개장은 07:00~12:00, 마감은 12:00~18:00 사이로 적어요.")
    if dt.datetime.combine(day, c) - dt.datetime.combine(day, o) < MIN_SESSION:
        raise OpsError("장은 1시간 이상이어야 해요.")
    note = (note or "").strip()
    if not note:
        raise OpsError("사유를 적어 주세요 (예: 2027학년도 수능).")
    if len(note) > 100:
        raise OpsError("사유는 100자까지예요.")
    with conn.transaction():
        old = _lock(conn, day)
        if old and old.in_use and (old.open_time, old.close_time, old.note) == (o, c, note):
            raise OpsError(f"{day}은 이미 {o:%H:%M}~{c:%H:%M} ({note})로 적혀 있어요.")
        version = old.version + 1 if old else 1
        conn.execute("insert into market_hours (trade_date, version, open_time, close_time, note, in_use, set_by)"
                     " values (%s, %s, %s, %s, %s, true, %s)", (day, version, o, c, note, by))
        audit.record(conn, "MARKET_HOURS", target=day.isoformat(),
                     detail={"version": version, "open": f"{o:%H:%M}", "close": f"{c:%H:%M}", "note": note,
                             "change": "수정" if old and old.in_use else "등록"})
    calendar.set_hours(load(conn))
    return history(conn, day)[-1]


def clear(conn, calendar, day: dt.date, by: str, today: dt.date) -> Row:
    """그날 등록을 지워 평소 시간으로 되돌려요 (사용 안 함 판, 지난 판은 남아요)."""
    from . import audit
    _check_day(calendar, day, today)
    with conn.transaction():
        old = _lock(conn, day)
        if old is None or not old.in_use:
            raise OpsError(f"{day}에 등록한 거래시간이 없어요.")
        conn.execute("insert into market_hours (trade_date, version, open_time, close_time, note, in_use, set_by)"
                     " values (%s, %s, %s, %s, %s, false, %s)",
                     (day, old.version + 1, old.open_time, old.close_time, old.note, by))
        audit.record(conn, "MARKET_HOURS", target=day.isoformat(),
                     detail={"version": old.version + 1, "note": old.note, "change": "삭제"})
    calendar.set_hours(load(conn))
    return history(conn, day)[-1]


def describe(hours: TradingHours) -> str:
    """'10:00~16:30 (주문 16:20까지, 일 마감 16:40부터)'."""
    return (f"{hours.text()} (주문 {hours.order_cutoff:%H:%M}까지, 일 마감 {hours.daily_from:%H:%M}부터)")


def upcoming(calendar, today: dt.date, days: int = 30) -> list[tuple[dt.date, TradingHours]]:
    """오늘부터 `days`일 안에 평소와 다른 날 (등록한 날 + 새해 첫 거래일)."""
    out = []
    for i in range(days + 1):
        d = today + dt.timedelta(days=i)
        try:
            if not calendar.is_business_day(d):
                continue
        except CalendarNotLoadedError:   # 휴장일을 모르는 해는 건너뛰어요
            break
        h = calendar.hours(d)
        if h != REGULAR_HOURS:
            out.append((d, h))
    return out
