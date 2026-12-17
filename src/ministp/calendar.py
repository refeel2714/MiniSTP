"""Korean exchange business-day calendar and settlement cycle (spec R-10, R-11)."""
import bisect
import datetime as dt
from collections.abc import Iterable
from dataclasses import dataclass


class CalendarNotLoadedError(LookupError):
    pass


class BusinessCalendar:
    def __init__(self, loaded_years: Iterable[int], holidays: Iterable[dt.date],
                 verified_until: dt.date | None = None):
        """`verified_until`: the last date whose holidays are known to be complete.

        A year can be loaded before the exchange has published all of its closures
        (KRX announces next year's in December). Dates after `verified_until` raise
        instead of being counted as business days by default (R-10)."""
        self._years = frozenset(loaded_years)
        self._holidays = frozenset(holidays)
        self.verified_until = verified_until
        self._hours: dict[dt.date, "TradingHours"] = {}

    # ---------- 날짜별 거래시간 (R-160, v1.120) ----------

    def set_hours(self, special: dict[dt.date, "TradingHours"]) -> None:
        """등록한 날짜별 거래시간(`market_hours`)을 달아요. DB를 읽는 쪽(`market_hours.attach`)이 명령·화면 요청마다 불러요."""
        self._hours = dict(special)

    def hours(self, day: dt.date) -> "TradingHours":
        """그날의 정규장 시간. 등록한 날이 먼저이고, 없으면 새해 첫 거래일은 10:00 개장(거래소 관례), 나머지는 09:00~15:30.
        휴장일을 모르는 해(R-10)는 평소 시간으로 봐요(그날은 어차피 주문·마감을 하지 않아요)."""
        if day in self._hours:
            return self._hours[day]
        try:
            if day.month == 1 and self.is_business_day(day) and not any(
                    self.is_business_day(dt.date(day.year, 1, d)) for d in range(1, day.day)):
                return NEW_YEAR_HOURS
        except CalendarNotLoadedError:
            pass
        return REGULAR_HOURS

    def special_hours(self) -> dict[dt.date, "TradingHours"]:
        return dict(self._hours)

    @property
    def loaded_years(self) -> tuple[int, ...]:
        return tuple(sorted(self._years))

    @property
    def holidays(self) -> tuple[dt.date, ...]:
        """Registered weekday closures (weekends are closed without being listed)."""
        return tuple(sorted(self._holidays))

    def business_days_between(self, start: dt.date, end: dt.date) -> int:
        """Business days after `start` up to and including `end` (D+n of `end` seen from `start`)."""
        n, cur = 0, start
        while cur < end:
            cur += dt.timedelta(days=1)
            n += self.is_business_day(cur)
        return n

    def _check(self, day: dt.date) -> None:
        if day.year not in self._years:
            raise CalendarNotLoadedError(f"holiday calendar for {day.year} is not loaded")
        if self.verified_until is not None and day > self.verified_until:
            raise CalendarNotLoadedError(
                f"{day}의 휴장일은 아직 확인되지 않았어요 (확인된 기한: {self.verified_until}). "
                "거래소 휴장일 공고를 반영한 뒤 기한을 늘려 주세요.")

    def is_business_day(self, day: dt.date) -> bool:
        self._check(day)
        return day.weekday() < 5 and day not in self._holidays

    def add_business_days(self, day: dt.date, n: int) -> dt.date:
        cur = day
        while n > 0:
            cur += dt.timedelta(days=1)
            if self.is_business_day(cur):
                n -= 1
        return cur

    def settlement_date(self, trade_date: dt.date, cycle: "SettlementCycle") -> dt.date:
        """T+n where n is the cycle in force on the trade date (R-11)."""
        return self.add_business_days(trade_date, cycle.days_for(trade_date))

    def last_settleable_trade_day(self, cycle: "SettlementCycle") -> dt.date | None:
        """The last business day whose trades still settle by `verified_until` (R-10, v1.119). An order traded after
        it could be filled at the broker and then not be booked, because its settlement date is not known yet.
        None when no `verified_until` is set."""
        if self.verified_until is None:
            return None
        day = self.verified_until
        while True:
            try:
                if self.is_business_day(day) and self.settlement_date(day, cycle) <= self.verified_until:
                    return day
            except CalendarNotLoadedError:
                pass
            day -= dt.timedelta(days=1)
            if day.year not in self._years:
                return None


@dataclass(frozen=True)
class TradingHours:
    """하루의 정규장 시간 (R-160). 장 마감 앞 10분은 마감 동시호가라 주문을 받는 끝(`order_cutoff`)은 마감 10분 전이고,
    일 마감(daily)은 증권사 체결·잔고가 굳는 마감 10분 뒤(`daily_from`)부터예요. 평소 09:00~15:30이면 15:20·15:40이에요."""
    open: dt.time = dt.time(9, 0)
    close: dt.time = dt.time(15, 30)
    note: str = ""
    source: str = "REGULAR"        # REGULAR 평소 · NEW_YEAR 새해 첫 거래일 · SET 등록한 날

    def _shift(self, minutes: int) -> dt.time:
        return (dt.datetime.combine(dt.date(2000, 1, 1), self.close) + dt.timedelta(minutes=minutes)).time()

    @property
    def order_cutoff(self) -> dt.time:
        return self._shift(-10)

    @property
    def daily_from(self) -> dt.time:
        return self._shift(10)

    @property
    def special(self) -> bool:
        return self.source != "REGULAR"

    def text(self) -> str:
        return f"{self.open:%H:%M}~{self.close:%H:%M}"


REGULAR_HOURS = TradingHours()
NEW_YEAR_HOURS = TradingHours(dt.time(10, 0), dt.time(15, 30), "새해 첫 거래일 개장 1시간 지연", "NEW_YEAR")


@dataclass(frozen=True)
class SettlementCycle:
    """Settlement lag as data with effective dates (R-11).

    The lag is chosen by the *trade date*, so trades booked before a cutover keep
    their original T+2 even if they settle after it. Changing to T+1 is a new rule
    row, not a code change.
    """

    rules: tuple[tuple[dt.date, int], ...]  # (effective_from, business days), sorted

    def __post_init__(self):
        if not self.rules or list(self.rules) != sorted(self.rules):
            raise ValueError("rules must be non-empty and sorted by effective_from")
        if any(n < 0 for _, n in self.rules):
            raise ValueError("settlement lag cannot be negative")

    @classmethod
    def t_plus(cls, days: int, effective_from: dt.date = dt.date.min) -> "SettlementCycle":
        return cls(((effective_from, days),))

    def then(self, effective_from: dt.date, days: int) -> "SettlementCycle":
        """Add a cutover, e.g. `SettlementCycle.t_plus(2).then(date(2027, x, y), 1)`."""
        return SettlementCycle(tuple(sorted(self.rules + ((effective_from, days),))))

    def days_for(self, trade_date: dt.date) -> int:
        i = bisect.bisect_right([d for d, _ in self.rules], trade_date) - 1
        if i < 0:
            raise LookupError(f"no settlement rule in force on {trade_date}")
        return self.rules[i][1]
