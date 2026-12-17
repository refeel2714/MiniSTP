"""R-160 날짜별 거래시간 (12/12 코어 재점검 F4): 주문 마감·일 마감·지난 날 종가 판단·장중 판단이 그날 시간을 따라요."""
import datetime as dt

from ministp import approval, strategy_ops
from ministp.calendar import NEW_YEAR_HOURS, REGULAR_HOURS, TradingHours
from ministp.cli import krx_calendar
from ministp.ops import daily_refusal, price_is_past_close

D = dt.date.fromisoformat
T = dt.time.fromisoformat
SUNEUNG = D("2026-11-19")      # 목요일


def at(day, hhmm):
    return dt.datetime.combine(D(day) if isinstance(day, str) else day, T(hhmm))


def suneung_calendar():
    cal = krx_calendar()
    cal.set_hours({SUNEUNG: TradingHours(T("10:00"), T("16:30"), "2027학년도 수능", "SET")})
    return cal


def test_regular_days_keep_the_old_times():
    cal = krx_calendar()
    h = cal.hours(D("2026-11-18"))
    assert h == REGULAR_HOURS and not h.special
    assert (h.open, h.order_cutoff, h.close, h.daily_from) == (T("09:00"), T("15:20"), T("15:30"), T("15:40"))
    assert approval.order_day(cal, at("2026-11-18", "15:20")) == D("2026-11-18")
    assert approval.order_day(cal, at("2026-11-18", "15:21")) == D("2026-11-19")
    assert daily_refusal(cal, D("2026-11-18"), at("2026-11-18", "15:39")) == "장 마감 후(15:40 이후)에 실행해 주세요."
    assert daily_refusal(cal, D("2026-11-18"), at("2026-11-18", "15:40")) is None


def test_the_first_trading_day_of_the_year_opens_at_ten():
    cal = krx_calendar()
    assert cal.hours(D("2027-01-04")) == NEW_YEAR_HOURS          # 1/1 휴장, 1/2·3 주말
    assert cal.hours(D("2027-01-05")) == REGULAR_HOURS
    # 그날 09:30은 아직 전날 종가: 12/30(폐장일)을 그 현재가로 평가해도 돼요
    assert not price_is_past_close(cal, D("2026-12-30"), at("2027-01-04", "09:30"))
    assert price_is_past_close(cal, D("2026-12-30"), at("2027-01-04", "10:00"))


def test_suneung_day_moves_the_order_cutoff_and_the_daily_close():
    cal = suneung_calendar()
    h = cal.hours(SUNEUNG)
    assert h.special and (h.order_cutoff, h.daily_from) == (T("16:20"), T("16:40"))
    # 15:30에 쓴 요청은 그날 주문이에요 (전에는 다음 날로 넘어갔어요)
    assert approval.order_day(cal, at(SUNEUNG, "15:30")) == SUNEUNG
    assert approval.order_day(cal, at(SUNEUNG, "16:21")) == D("2026-11-20")
    # 15:40은 아직 장중이라 일 마감을 돌리지 않아요
    why = daily_refusal(cal, SUNEUNG, at(SUNEUNG, "15:45"))
    assert why.startswith("장 마감 후(16:40 이후)에 실행해 주세요.") and "2027학년도 수능" in why
    assert daily_refusal(cal, SUNEUNG, at(SUNEUNG, "16:40")) is None
    # 종가 기준 전략: 16:00은 아직 장중
    assert strategy_ops.is_intraday(cal, at(SUNEUNG, "16:00"))
    assert not strategy_ops.is_intraday(cal, at(SUNEUNG, "16:30"))
    # 전날(11/18) 종가: 수능일 09:30은 아직 장이 안 열려 현재가가 곧 전날 종가예요
    assert not price_is_past_close(cal, D("2026-11-18"), at(SUNEUNG, "09:30"))
    assert price_is_past_close(cal, D("2026-11-18"), at(SUNEUNG, "10:00"))
    # 다른 날은 그대로
    assert cal.hours(D("2026-11-20")) == REGULAR_HOURS


def test_the_command_window_session_follows_the_day():
    from ministp import __main__ as cli
    cal = suneung_calendar()
    assert not cli._in_session(cal, at(SUNEUNG, "09:30"))
    assert cli._in_session(cal, at(SUNEUNG, "16:15"))
    assert not cli._in_session(cal, at(SUNEUNG, "16:25"))
    assert cli._session_text(cal, at(SUNEUNG, "09:30")) == "영업일 10:00~16:20, 오늘은 2027학년도 수능"
    assert cli._session_text(cal, at("2026-11-18", "08:00")) == "영업일 09:00~15:20"
    assert cli._session_text(cal, at("2026-11-21", "10:00")) == "영업일 09:00~15:20"     # 토요일
