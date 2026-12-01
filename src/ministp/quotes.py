"""장중 현재가 (R-68): IBOR 평가에만 쓰는 가격.

`run`이 보유 종목과 미체결 주문 종목의 현재가를 주기적으로 받아 증권사 기록
(`broker_snapshots`, kind `INTRADAY_PRICE`)에 남겨요. 현재가는 원장 이벤트가 아니어서
기준가, 분개, 대사, 주문 검증에는 들어가지 않아요. ABOR는 지금처럼 일일 마감의 종가만 써요.

평가 가격은 원장이 아는 가장 최근 종가와 오늘 받은 현재가 가운데 더 늦은 것이에요.
그날 종가가 원장에 들어오면(일일 마감) 그날 현재가보다 종가가 이겨요.
"""
import datetime as dt
from dataclasses import dataclass

import psycopg

KIND = "INTRADAY_PRICE"
MOVE_KIND = "PRICE_MOVE"                # 전일 대비 기준선을 새로 넘은 때 (R-121): 알림만, 평가·주문과 무관
DEFAULT_MOVE_ALERT = 5.0                # 전일 대비 몇 %마다 알릴지 (`run --move-alert`, 0이면 끔)
STALE_AFTER = dt.timedelta(minutes=5)   # 마지막 현재가가 이보다 오래되면 "갱신 멈춤"


@dataclass(frozen=True)
class Quote:
    symbol: str
    price: int
    at: dt.datetime        # 받은 시각 (`run`이 도는 PC의 현지 시각)


@dataclass(frozen=True)
class Mark:
    """평가에 쓴 가격 하나와 그 가격이 언제 것인지."""
    price: int
    source: str                         # "현재가" | "종가" | "마스터 기준가"
    as_of: dt.date | dt.datetime        # 현재가는 받은 시각, 종가는 그 종가의 날짜
    stale: bool = False                 # 현재가가 STALE_AFTER 넘게 갱신되지 않음

    @property
    def label(self) -> str:
        if self.source == "현재가":
            return f"현재가 {self.as_of:%H:%M}" + (" (갱신 멈춤)" if self.stale else "")
        if self.source == MASTER:
            return f"마스터 기준가 {self.as_of:%m-%d}"
        return f"종가 {self.as_of:%m-%d}"


MASTER = "마스터 기준가"


def with_master(prices: dict[str, Mark], symbols, listing) -> dict[str, Mark]:
    """원장에 종가도 오늘 현재가도 없는 종목(오늘 처음 산 종목)은 종목 마스터의 기준가로 (R-68 ④, R-115).
    평가 화면에만 쓰고, 기준가·분개·대사·주문 검증에는 쓰지 않아요."""
    out = dict(prices)
    if listing is None or not listing.day:
        return out
    for s in symbols:
        if s not in out and (base := listing.base_price(s)) is not None:
            out[s] = Mark(base, MASTER, listing.day)
    return out


def marks(close_day: dt.date | None, closes: dict[str, int], quotes: dict[str, Quote], now: dt.datetime,
          stale_after: dt.timedelta = STALE_AFTER) -> dict[str, Mark]:
    """종목마다 평가 가격: 가장 최근 종가와 오늘 받은 현재가 가운데 더 늦은 것 (R-68)."""
    out = {s: Mark(p, "종가", close_day) for s, p in closes.items()}
    for s, q in quotes.items():
        if close_day is not None and q.at.date() <= close_day:
            continue                    # 그날(또는 더 늦은 날) 종가가 이미 원장에 있어요
        out[s] = Mark(q.price, "현재가", q.at, now - q.at > stale_after)
    return out


def valid_price(price) -> bool:
    return isinstance(price, int) and not isinstance(price, bool) and price > 0


def latest_quotes(conn: psycopg.Connection, day: dt.date) -> dict[str, Quote]:
    """그날 `run`이 남긴 현재가 가운데 종목마다 마지막 값."""
    rows = conn.execute(
        "select distinct on (p.key) p.key, p.value, s.payload ->> 'at'"
        "  from broker_snapshots s, jsonb_each(s.payload -> 'prices') p"
        " where s.kind = %s and s.date = %s"
        " order by p.key, s.snapshot_id desc", (KIND, day)).fetchall()
    return {sym: Quote(sym, int(price), dt.datetime.fromisoformat(at)) for sym, price, at in rows}


# ---------- 전일 대비와 급등락 알림 (R-121) ----------

def prev_close(closes: dict[str, int], close_day: dt.date | None, listing, day: dt.date,
               symbol: str) -> tuple[int | None, str]:
    """전일 대비의 기준: 원장이 아는 `day` 전 종가, 없으면(오늘 처음 산 종목) 종목 마스터의 기준가."""
    if close_day is not None and close_day < day and symbol in closes:
        return closes[symbol], "전일 종가"
    base = listing.base_price(symbol) if listing is not None and listing.day else None
    return (base, MASTER) if base is not None else (None, "")


def change_pct(price: int, ref: int) -> float:
    return round((price - ref) / ref * 100, 2)


class MoveWatch:
    """종목마다 그날 넘은 가장 높은 구간과 가장 낮은 구간을 기억해요. 구간 = 전일 대비 % ÷ 기준선(0쪽으로 내림).
    새 고점 구간이나 새 저점 구간에 들어설 때만 알려요: 기준선 근처에서 오르내려도 한 번만이에요."""

    def __init__(self, threshold: float, seen=()):
        self.threshold = float(threshold or 0)
        self.up: dict[str, int] = {}
        self.down: dict[str, int] = {}
        for symbol, pct in seen:
            self.check(symbol, pct)

    def band(self, pct: float) -> int:
        return int(pct / self.threshold) if self.threshold > 0 else 0

    def check(self, symbol: str, pct: float) -> int:
        """새로 들어선 구간(+2, -1 …), 아니면 0."""
        b = self.band(pct)
        if b > self.up.get(symbol, 0):
            self.up[symbol] = b
            return b
        if b < self.down.get(symbol, 0):
            self.down[symbol] = b
            return b
        return 0


def moves_today(conn: psycopg.Connection, day: dt.date) -> list[tuple[str, float]]:
    """오늘 남긴 급등락 기록: `run`을 다시 띄워도 이미 알린 구간은 다시 알리지 않아요."""
    return [(s, float(p)) for s, p in conn.execute(
        "select payload->>'symbol', payload->>'change_pct' from broker_snapshots"
        " where kind = %s and date = %s order by snapshot_id", (MOVE_KIND, day))]


# ---------- 업종지수 (R-119, STP-7300) ----------
# `run`이 몇 분마다 받아 증권사 기록(`broker_snapshots`, kind `INDEX_QUOTE`)에 남겨요. 평가·분개·대사·주문
# 검증 어디에도 쓰지 않는 시장 데이터예요. 화면은 이 기록만 읽어서 화면 서버는 증권사 키를 갖지 않아요.
INDEX_KIND = "INDEX_QUOTE"
INDICES = {"0001": "코스피", "1001": "코스닥", "2001": "코스피200"}


def index_day(conn: psycopg.Connection, day: dt.date) -> dt.date | None:
    """그날 또는 그 전에 지수를 받은 가장 최근 날 (장 전·휴일에는 직전 거래일 것을 보여 줘요)."""
    row = conn.execute("select max(date) from broker_snapshots where kind = %s and date <= %s",
                       (INDEX_KIND, day)).fetchone()
    return row[0] if row else None


def index_snapshots(conn: psycopg.Connection, day: dt.date) -> list[tuple[dt.datetime, dict, dict]]:
    """그날 받은 지수 기록들, 오래된 것부터: (받은 시각, {코드: {value, change, rate}}, {코드: 실패 이유})."""
    rows = conn.execute("select payload from broker_snapshots where kind = %s and date = %s order by snapshot_id",
                        (INDEX_KIND, day)).fetchall()
    return [(dt.datetime.fromisoformat(p["at"]), p.get("indices") or {}, p.get("failed") or {}) for (p,) in rows]


def quote_snapshots(conn: psycopg.Connection, day: dt.date) -> list[tuple[dt.datetime, dict]]:
    """그날 `run`이 받은 현재가 기록들, 오래된 것부터: (받은 시각, {종목: 가격})."""
    rows = conn.execute("select payload from broker_snapshots where kind = %s and date = %s order by snapshot_id",
                        (KIND, day)).fetchall()
    return [(dt.datetime.fromisoformat(p["at"]), p.get("prices") or {}) for (p,) in rows]
