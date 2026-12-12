"""평가가격 원장 (R-149~R-151): 평가와 기준가에 쓰는 가격을 출처와 함께 남기고, 검증을 거쳐 채택해요.

지금은 채권 가격(액면 10,000원당 원, 경과이자 포함)만 받아요. 주식 종가는 지금처럼 시세 기록(`quotes`)에서 와요.

- 받은 가격은 고치지 않고 한 줄씩 남겨요(`valuation_prices`). 같은 종목·기준일에 여러 출처의 가격이 있을 수 있어요.
- 가격마다 판정은 한 번이에요(`valuation_price_decisions`). 검증을 통과하면 받을 때 자동으로 채택하고, 직전 채택
  가격에서 너무 많이 움직인 가격은 사람이 사유와 함께 채택하거나 버릴 때까지 승인 대기예요.
- 평가에 쓰는 가격은 그 기준일의 채택 가격 가운데 출처 우선순위(손 입력 > 금융위 채권시세 > 파일 > 증권사)가 가장
  앞선 것, 같은 출처면 가장 나중에 받은 것이에요. 기준일의 가격이 없으면 평가하지 않아요: 전일 가격을 그대로 쓰려면
  사람이 이월(`carry`)로 남겨요.
"""
import csv
import datetime as dt
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from . import audit

SOURCES = {"MANUAL": "손 입력", "FSC_KRX": "금융위 채권시세", "FILE": "파일", "BROKER": "증권사"}   # 앞이 우선
PRICE_TYPES = {"CLOSE": "종가", "QUOTE": "현재가", "MODEL": "평가사·이론가", "CARRIED": "전일 가격 이월"}
DECISIONS = {"ACCEPT": "채택", "REJECT": "버림"}
STATUSES = {"ACCEPTED": "채택", "REJECTED": "버림", "HOLD": "승인 대기"}
LEVEL_OF = {"CLOSE": 1, "QUOTE": 1, "MODEL": 2, "CARRIED": 2}      # 공정가치 서열의 기본값
HOLD_MOVE_PCT = Decimal("3")       # 직전 채택 가격에서 이보다 많이 움직이면 승인 대기 (R-150)
CARRY_MAX_DAYS = 10                # 이월은 직전 채택 가격이 이 달력일수 안에 있을 때만 (R-151)
_PLACES = Decimal("0.0001")


class PriceError(ValueError):
    """받을 수 없는 평가가격이나 할 수 없는 판정."""


@dataclass(frozen=True)
class Price:
    price_id: int
    base_date: dt.date
    symbol: str
    price: Decimal
    price_type: str
    source: str
    fv_level: int
    note: str | None
    received_by: str
    received_at: dt.datetime
    status: str                 # ACCEPTED / REJECTED / HOLD
    auto_accepted: bool
    decided_by: str | None
    reason: str | None


_COLUMNS = ("price_id, base_date, symbol, price, price_type, source, fv_level, note, received_by, received_at,"
            " status, auto_accepted, decided_by, reason")


def prices(conn, *, symbol: str | None = None, date_from: dt.date | None = None, date_to: dt.date | None = None,
           status: str | None = None) -> list[Price]:
    """받은 가격 (최근 기준일, 최근에 받은 것이 위)."""
    where, args = [], []
    for cond, val in (("symbol = %s", symbol), ("base_date >= %s", date_from), ("base_date <= %s", date_to),
                      ("status = %s", status)):
        if val is not None:
            where.append(cond)
            args.append(val)
    rows = conn.execute(f"select {_COLUMNS} from valuation_prices_v" + (" where " + " and ".join(where) if where else "")
                        + " order by base_date desc, symbol, price_id desc", args).fetchall()
    return [Price(*r) for r in rows]


def _rank(p: Price) -> tuple:
    return (list(SOURCES).index(p.source), -p.price_id)


def chosen(conn, symbols, day: dt.date) -> dict[str, Price]:
    """그 기준일에 평가에 쓰는 가격 (R-149): 채택된 가격 가운데 출처가 가장 앞서고 가장 나중에 받은 것. 없는 종목은 빠져요."""
    symbols = sorted(set(symbols))
    if not symbols:
        return {}
    rows = conn.execute(f"select {_COLUMNS} from valuation_prices_v where base_date = %s and symbol = any(%s)"
                        " and status = 'ACCEPTED'", (day, symbols)).fetchall()
    out: dict[str, Price] = {}
    for p in sorted((Price(*r) for r in rows), key=_rank):
        out.setdefault(p.symbol, p)
    return out


def last_before(conn, symbol: str, day: dt.date) -> Price | None:
    """`day` 전의 가장 가까운 기준일에 채택된 가격."""
    row = conn.execute("select max(base_date) from valuation_prices_v where symbol = %s and base_date < %s"
                       " and status = 'ACCEPTED'", (symbol, day)).fetchone()
    return chosen(conn, [symbol], row[0]).get(symbol) if row and row[0] else None


def waiting(conn, symbols=None, day: dt.date | None = None) -> list[Price]:
    """승인 대기인 가격."""
    held = prices(conn, date_from=day, date_to=day, status="HOLD")
    return [p for p in held if symbols is None or p.symbol in set(symbols)]


def _clean(value) -> Decimal:
    try:
        price = Decimal(str(value).replace(",", "").strip())
    except (InvalidOperation, ValueError):
        raise PriceError(f"가격은 숫자예요: {value}") from None
    if not price.is_finite() or price <= 0:
        raise PriceError(f"가격은 0보다 커야 해요: {value}")
    if price != price.quantize(_PLACES) or price >= Decimal(10) ** 8:
        raise PriceError(f"가격은 소수 넷째 자리까지, 1억 미만이에요: {value}")
    return price.quantize(_PLACES)


def _bond(conn, symbol: str) -> str:
    symbol = (symbol or "").strip().upper()
    if not conn.execute("select 1 from bond_issues where isin = %s limit 1", (symbol,)).fetchone():
        raise PriceError(f"등록된 채권 종목이 아니에요: {symbol} (평가가격 원장은 지금 채권만 받아요)")
    return symbol


def record(conn, symbol: str, day: dt.date, price, *, source: str = "MANUAL", price_type: str = "CLOSE",
           fv_level: int | None = None, note: str | None = None, by: str | None = None, log: bool = True) -> Price:
    """가격 하나를 받아요 (R-149·R-150). 같은 종목·기준일·출처로 같은 값이 이미 있으면(버린 값은 빼고) 그 줄을 돌려줘요.
    직전 채택 가격에서 `HOLD_MOVE_PCT`%보다 많이 움직였으면 승인 대기로 남고, 아니면 자동으로 채택해요."""
    if source not in SOURCES:
        raise PriceError(f"출처는 {', '.join(SOURCES)} 중 하나예요: {source}")
    if price_type not in PRICE_TYPES:
        raise PriceError(f"가격 유형은 {', '.join(PRICE_TYPES)} 중 하나예요: {price_type}")
    level = LEVEL_OF[price_type] if fv_level is None else fv_level
    if level not in (1, 2, 3):
        raise PriceError(f"공정가치 서열은 1, 2, 3 중 하나예요: {fv_level}")
    symbol, value = _bond(conn, symbol), _clean(price)
    who = by or audit.origin()[1]
    with conn.transaction():
        conn.execute("select pg_advisory_xact_lock(hashtext('ministp.valuation_price:' || %s))", (symbol,))
        same = conn.execute(f"select {_COLUMNS} from valuation_prices_v where symbol = %s and base_date = %s and source = %s"
                            " and price = %s and price_type = %s and status <> 'REJECTED' order by price_id desc limit 1",
                            (symbol, day, source, value, price_type)).fetchone()
        if same:
            return Price(*same)
        prev = last_before(conn, symbol, day)
        moved = abs(value - prev.price) * 100 / prev.price if prev else None
        pid = conn.execute("insert into valuation_prices (base_date, symbol, price, price_type, source, fv_level, note,"
                           " received_by) values (%s, %s, %s, %s, %s, %s, %s, %s) returning price_id",
                           (day, symbol, value, price_type, source, level, note, who)).fetchone()[0]
        hold = moved is not None and moved > HOLD_MOVE_PCT
        if not hold:
            conn.execute("insert into valuation_price_decisions (price_id, decision, auto, decided_by)"
                         " values (%s, 'ACCEPT', true, %s)", (pid, who))
        if log:
            audit.record(conn, "PRICE_ADD", target=f"{symbol}@{day:%Y%m%d}",
                         detail={"price_id": pid, "price": str(value), "source": source, "type": price_type,
                                 "status": "HOLD" if hold else "ACCEPTED",
                                 **({"moved_pct": str(moved.quantize(Decimal('0.01')))} if moved is not None else {})})
    return _one(conn, pid)


def _one(conn, price_id: int) -> Price:
    row = conn.execute(f"select {_COLUMNS} from valuation_prices_v where price_id = %s", (price_id,)).fetchone()
    if row is None:
        raise PriceError(f"없는 가격 번호예요: {price_id}")
    return Price(*row)


def decide(conn, price_id: int, accept: bool, reason: str) -> Price:
    """승인 대기인 가격을 사유와 함께 채택하거나 버려요 (R-150). 판정은 가격마다 한 번이에요."""
    if not (reason or "").strip():
        raise PriceError("판정 사유를 적어 주세요")
    with conn.transaction():
        p = _one(conn, price_id)
        conn.execute("select pg_advisory_xact_lock(hashtext('ministp.valuation_price:' || %s))", (p.symbol,))
        p = _one(conn, price_id)
        if p.status != "HOLD":
            raise PriceError(f"가격 {price_id}은 이미 {STATUSES[p.status]}이에요. 바로잡으려면 손 입력으로 새 가격을 넣어요")
        conn.execute("insert into valuation_price_decisions (price_id, decision, decided_by, reason) values (%s, %s, %s, %s)",
                     (price_id, "ACCEPT" if accept else "REJECT", audit.origin()[1], reason.strip()))
        audit.record(conn, "PRICE_DECIDE", target=f"{p.symbol}@{p.base_date:%Y%m%d}",
                     detail={"price_id": price_id, "decision": "ACCEPT" if accept else "REJECT", "reason": reason.strip()})
    return _one(conn, price_id)


def carry(conn, symbol: str, day: dt.date, reason: str) -> Price:
    """그날 가격이 없을 때 직전 채택 가격을 그대로 쓰기로 남겨요 (R-151, 전일 가격 이월). 사유가 필요하고,
    직전 채택 가격이 `CARRY_MAX_DAYS`일 안에 있어야 해요."""
    if not (reason or "").strip():
        raise PriceError("이월 사유를 적어 주세요 (예: 당일 거래 없음)")
    symbol = _bond(conn, symbol)
    if chosen(conn, [symbol], day):
        raise PriceError(f"{symbol}: {day} 채택 가격이 이미 있어요")
    prev = last_before(conn, symbol, day)
    if prev is None:
        raise PriceError(f"{symbol}: {day} 전에 채택된 가격이 없어 이월할 수 없어요")
    if (day - prev.base_date).days > CARRY_MAX_DAYS:
        raise PriceError(f"{symbol}: 직전 채택 가격이 {prev.base_date}이라 너무 오래됐어요({CARRY_MAX_DAYS}일 넘음). 가격을 직접 넣어요")
    return record(conn, symbol, day, prev.price, source="MANUAL", price_type="CARRIED",
                  note=f"{prev.base_date} 가격 이월: {reason.strip()}")


def load_file(conn, path) -> list[Price]:
    """CSV 파일의 가격을 받아요 (출처 FILE). 첫 줄은 제목이고 열은 base_date, symbol, price, 그리고 있으면 price_type, note.
    한 줄이라도 틀리면 아무것도 받지 않아요."""
    with open(path, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        raise PriceError("파일에 가격 줄이 없어요")
    missing = {"base_date", "symbol", "price"} - set(rows[0])
    if missing:
        raise PriceError(f"파일에 열이 없어요: {', '.join(sorted(missing))}")
    out = []
    with conn.transaction():
        for n, r in enumerate(rows, 2):
            try:
                day = dt.datetime.strptime(r["base_date"].strip().replace("-", ""), "%Y%m%d").date()
                out.append(record(conn, r["symbol"], day, r["price"], source="FILE",
                                  price_type=(r.get("price_type") or "CLOSE").strip().upper(),
                                  note=(r.get("note") or "").strip() or None, log=False))
            except (PriceError, ValueError) as exc:
                raise PriceError(f"{n}번째 줄: {exc}") from exc
        audit.record(conn, "PRICE_ADD", target=str(path)[-80:], detail={"file": True, "rows": len(out),
                                                                        "hold": sum(p.status == "HOLD" for p in out)})
    return out
