"""R-68 장중 현재가: 평가 가격은 가장 최근 종가와 오늘 현재가 가운데 더 늦은 것."""
import datetime as dt

from ministp.quotes import Mark, Quote, marks, valid_price

D = dt.date(2026, 11, 23)
T = dt.datetime(2026, 11, 23, 10, 30)


def test_todays_quote_wins_over_yesterdays_close():
    m = marks(dt.date(2026, 11, 21), {"069500": 80_000}, {"069500": Quote("069500", 80_500, T)}, T)
    assert m["069500"] == Mark(80_500, "현재가", T, False)
    assert m["069500"].label == "현재가 10:30"


def test_close_of_the_same_day_wins_over_its_quotes():
    m = marks(D, {"069500": 80_300}, {"069500": Quote("069500", 80_500, T)}, T + dt.timedelta(hours=6))
    assert m["069500"] == Mark(80_300, "종가", D)
    assert m["069500"].label == "종가 11-23"


def test_quote_older_than_five_minutes_is_marked_stale_but_still_used():
    now = T + dt.timedelta(minutes=5, seconds=1)
    m = marks(dt.date(2026, 11, 21), {"069500": 80_000}, {"069500": Quote("069500", 80_500, T)}, now)
    assert m["069500"].price == 80_500 and m["069500"].stale
    assert m["069500"].label == "현재가 10:30 (갱신 멈춤)"
    assert not marks(None, {}, {"069500": Quote("069500", 80_500, T)}, T + dt.timedelta(minutes=5))["069500"].stale


def test_symbols_without_a_quote_keep_the_close_and_new_symbols_get_the_quote():
    m = marks(dt.date(2026, 11, 21), {"069500": 80_000}, {"005930": Quote("005930", 61_000, T)}, T)
    assert m["069500"].source == "종가" and m["005930"].source == "현재가"
    assert marks(None, {}, {}, T) == {}


def test_valid_price():
    assert valid_price(80_500)
    assert not valid_price(0) and not valid_price(-5) and not valid_price(True) and not valid_price("80500")


# ---------- 급등락 알림 (R-121) ----------

def test_a_move_alerts_once_per_new_step_either_way():
    from ministp.quotes import MoveWatch, change_pct
    w = MoveWatch(5)
    assert [w.check("A", p) for p in (4.99, 5.0, 4.0, 5.5, 9.99, 10.2, -0.5, -5.1, -4.0, -5.2, -15.0)] == \
        [0, 1, 0, 0, 0, 2, 0, -1, 0, 0, -3]
    assert w.check("B", 6) == 1                          # 종목마다 따로
    assert change_pct(76_000, 80_540) == -5.64
    assert MoveWatch(5, [("A", 10.2), ("A", -5.1)]).check("A", 12) == 0     # 다시 띄워도 알린 구간은 기억
    assert MoveWatch(0).check("A", 50) == 0                                 # 0이면 꺼요


def test_the_previous_close_is_the_ledger_close_before_today_else_the_master_base_price():
    from ministp.quotes import MASTER, prev_close

    class Listing:
        day = dt.date(2026, 11, 23)

        def base_price(self, symbol):
            return {"000660": 180_000}.get(symbol)
    day = dt.date(2026, 11, 23)
    closes = {"069500": 80_540}
    assert prev_close(closes, dt.date(2026, 11, 20), Listing(), day, "069500") == (80_540, "전일 종가")
    assert prev_close(closes, day, Listing(), day, "069500") == (None, "")          # 오늘 종가는 전일 종가가 아님
    assert prev_close(closes, dt.date(2026, 11, 20), Listing(), day, "000660") == (180_000, MASTER)
    assert prev_close({}, None, None, day, "000660") == (None, "")
