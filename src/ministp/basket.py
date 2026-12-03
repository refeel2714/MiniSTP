"""바스켓 주문 시뮬레이션 (spec D9 더할 것 6, R-97): 배분 비율과 총 주문금액으로 종목별 수량을 계산해요.

배분 비율은 이번 주문금액을 종목에 나누는 비율이에요(합계 100%). 목표 편입비(계좌 전체 비중)는 한 번의 주문으로
맞추기 어려워서(주문금액과 계좌 평가금액의 차이가 클수록 더) 여기서는 받지 않아요. 목표 편입비에서 배분 비율을 거꾸로
구하는 계산은 따로 해요.

계산만 하고 DB에 쓰지 않아요. 주문은 내지 않아요(결재와 전송은 게이트 뒤).

- 배분 금액 = 총 주문금액 × 배분 비율, 수량 = 목표 금액 ÷ 주문가 (1주 단위 내림).
- 주문가: 현재가를 호가단위에 맞춘 값(매수는 올림, 매도는 내림), +1호가, 또는 시장가(현재가로 어림).
- 검사는 묶음 검증(`precheck.check_set`, R-98)이 해요: 종목마다 주문 검증 함수(`risk.check_order`, R-36~38)로
  영업일, 수량, 호가단위, 1회 주문 금액 한도, 매도가능수량(공매도 금지), 주문가능금액을 보고, 앞 줄을 보냈다고
  친 채로 다음 줄을 검사해요(보낼 때와 같은 순서, 같은 결과). 여기에 계좌에 매핑된 투자 지침의 한도(R-107:
  종목당 비중, 총 투자한도, 일일 매수 한도, 1회 주문 금액, 지분율, 가격 괴리, 주의 종목. 지침 없음이면 걸지 않음)를
  더해요. 종목당 비중은 시험값으로 바꿔 볼 수 있어요(`weight_limit`).
- 화면을 처음 열 때 배분 비율은 현재 편입비(보유 종목의 평가금액 비중, 예수금 제외)예요. 그대로 사면 비중이 유지돼요.
"""
import csv
import datetime as dt
import io
import pathlib
from dataclasses import dataclass, field
from decimal import ROUND_DOWN, Decimal
from enum import StrEnum

from .fees import FeeSchedule
from .instruments import Instrument
from .ledger import Side
from .limits import Guide, MarketFacts
from .master import GROUP_ASSET
from .precheck import AccountState, Proposed, check_set
from .precheck import ISSUE_TEXT as CHECK_TEXT
from .risk import RiskLimits
from .ticks import round_to_tick, tick_size

HUNDRED = Decimal(100)
CENT = Decimal("0.01")


class BasketError(ValueError):
    pass


class PriceBasis(StrEnum):
    CURRENT = "current"   # 현재가 지정가
    TICK1 = "tick1"       # 현재가 +1호가 (매도는 -1호가)
    MARKET = "market"     # 시장가: 현재가로 어림


BASIS_TEXT = {PriceBasis.CURRENT: "현재가 지정가", PriceBasis.TICK1: "현재가 +1호가", PriceBasis.MARKET: "시장가"}

# 행 검사 결과. BLOCK이면 이 바스켓은 결재로 넘길 수 없어요. WARN은 보여 주기만 해요.
ISSUE_TEXT = {**CHECK_TEXT, "ZERO_QTY": "배분 비율이 작아 1주도 살 수 없어요",   # 묶음 검증(R-98)의 사유 그대로
              "BOOK_SHORT": "장부가 가진 수량보다 많이 팔아요"}
WARN = {"ZERO_QTY", "CLASS_UPPER_WARN", "CLASS_UNKNOWN"}   # 자산군 상한 경고(R-122)도 막지 않아요


@dataclass(frozen=True)
class Portfolio:
    """시뮬레이션에 쓰는 계좌의 지금 모습. DB에서 읽거나(`load_portfolio`) 시험에서 직접 만들어요."""
    instruments: dict[str, Instrument]
    prices: dict[str, int]          # 종목별 현재가 (장중 현재가, 없으면 최근 종가)
    held_qty: dict[str, int]        # 보유수량
    sellable_qty: dict[str, int]    # 매도가능수량 (보유 − 미체결 매도)
    available_cash: int             # 주문가능금액 (R-37)
    projected_cash: int             # 결제 후 예수금
    price_basis: str = ""           # 화면 머리에 적는 "계산 기준" (예: 현재가 14:32)
    business_day: bool = True       # 오늘이 영업일인지 (R-38: 휴장일에는 주문하지 않음)
    open_buy_value: dict[str, int] = field(default_factory=dict)   # 종목별 미체결 매수 예약 (비중 한도용)
    guide: Guide = Guide()          # 그날 적용되는 투자 지침 한도 (R-107)
    bought_today: int = 0           # 오늘 체결된 매수 금액 (일일 매수 한도용)
    market: dict[str, MarketFacts] = field(default_factory=dict)   # 상장주식수·종목 상태 (외부 한도용)
    open_buy_qty: dict[str, int] = field(default_factory=dict)     # 종목별 미체결 매수 수량 (지분율용)
    company_held: dict[str, int] = field(default_factory=dict)     # 같은 법인 다른 계좌의 보유 (지분율용)
    bought_qty_today: dict[str, int] = field(default_factory=dict)  # 오늘 체결된 매수 수량 (거래량 비율용)
    sold_qty_today: dict[str, int] = field(default_factory=dict)    # 오늘 체결된 매도 수량 (거래량 비율용)
    watch: object | None = None     # 그날 공시 기준선과 특별관계자 보유 (disclosures.Watch, R-123)
    halted_symbols: frozenset[str] = frozenset()   # 종목 마스터의 거래정지 종목 (R-115)
    classes: object = None          # 목표 자산배분의 자산군 상한 (precheck.ClassCaps, R-122)

    @property
    def pending_buy_value(self) -> int:
        """미체결 매수 예약: 결제 후 예수금 − 주문가능금액."""
        return self.projected_cash - self.available_cash

    def held_value(self, symbol: str) -> int:
        price = self.prices.get(symbol)
        return self.held_qty.get(symbol, 0) * price if price else 0

    @property
    def market_value(self) -> int:
        return sum(self.held_value(s) for s in self.held_qty)

    @property
    def total_assets(self) -> int:
        """주문 후 비중의 분모: 보유 평가금액 + 결제 후 예수금."""
        return self.market_value + self.projected_cash

    def state(self) -> AccountState:
        """묶음 검증(R-98)이 보는 계좌 모습."""
        return AccountState(instruments=self.instruments, prices=self.prices, held_qty=self.held_qty,
                            projected_cash=self.projected_cash, reserved_buy=self.pending_buy_value,
                            open_buy_value=self.open_buy_value,
                            open_sell_qty={s: q - self.sellable_qty.get(s, 0) for s, q in self.held_qty.items()},
                            business_day=self.business_day, guide=self.guide, bought_today=self.bought_today,
                            market=self.market, open_buy_qty=self.open_buy_qty, company_held=self.company_held,
                            bought_qty_today=self.bought_qty_today, sold_qty_today=self.sold_qty_today,
                            watch=self.watch, halted_symbols=self.halted_symbols, classes=self.classes)


@dataclass(frozen=True)
class Target:
    symbol: str
    weight: Decimal                 # 배분 비율(%): 이번 주문금액 중 이 종목 몫
    price: int | None = None        # 현재가 대신 쓸 가격 (보유하지 않은 종목처럼 현재가가 없을 때)


@dataclass(frozen=True)
class Line:
    symbol: str
    name: str
    asset_type: str
    current_weight: Decimal         # 현재 편입비(%)
    weight: Decimal                 # 배분 비율(%)
    current_price: int | None
    order_price: int | None         # 계산에 쓴 단가 (시장가는 현재가)
    limit_price: int | None         # 주문으로 나갈 지정가 (시장가는 없음)
    tick: int | None
    target_amount: int              # 배분 금액 = 총 주문금액 × 배분 비율
    qty: int
    amount: int
    actual_weight: Decimal          # 실제 배분 비율(%) = 주문금액 ÷ 총 주문금액
    commission: int
    taxes: int
    post_weight: Decimal | None     # 주문 후 비중(%) = (보유 평가금액 + 미체결 매수 + 앞 줄 ± 주문금액) ÷ 총자산
    issues: tuple[str, ...] = ()
    books: tuple["BookPart", ...] = ()   # 장부 금액으로 나눴을 때 장부별 몫 (R-120). 없으면 장부를 정하지 않은 줄

    @property
    def weight_gap(self) -> Decimal:
        return self.actual_weight - self.weight

    @property
    def blocked(self) -> bool:
        return any(i not in WARN for i in self.issues)


@dataclass(frozen=True)
class BookPart:
    """한 줄의 장부별 몫: 배분 금액 = 장부 금액 × 배분 비율, 수량 = 배분 금액 ÷ 주문가 (장부마다 1주 단위 내림)."""
    book_id: str
    target_amount: int
    qty: int
    amount: int
    held: int | None = None         # 매도: 이 장부가 팔 수 있는 수량 (보유 − 결재 중인 매도)


@dataclass(frozen=True)
class Result:
    side: Side
    basis: PriceBasis
    total_amount: int
    weight_limit: Decimal | None    # 실제로 건 종목당 한도 (None = 없음)
    lines: tuple[Line, ...]
    available_cash: int
    required_cash: int              # 매수: Σ 주문금액 × (1 + 여유분율), 주문 검증(R-37)과 같은 계산
    issues: tuple[str, ...] = field(default=())   # 바스켓 전체 검사 (주문가능금액)

    @property
    def allocated(self) -> int:
        return sum(ln.amount for ln in self.lines)

    @property
    def leftover(self) -> int:
        return self.total_amount - self.allocated

    @property
    def commission(self) -> int:
        return sum(ln.commission for ln in self.lines)

    @property
    def taxes(self) -> int:
        return sum(ln.taxes for ln in self.lines)

    @property
    def ok(self) -> bool:
        return not self.issues and not any(ln.blocked for ln in self.lines)


def _pct(part: int, whole: int) -> Decimal:
    return (Decimal(part) * HUNDRED / whole).quantize(CENT) if whole else Decimal(0)


def current_weights(pf: Portfolio) -> dict[str, Decimal]:
    """보유 종목의 평가금액 비중(%), 소수 둘째 자리, 합계가 정확히 100.00이 되게(큰 나머지 순으로 0.01씩).

    현재가가 없는 종목은 비중을 잴 수 없어서 빼요."""
    values = {s: pf.held_value(s) for s, q in pf.held_qty.items() if q > 0 and pf.prices.get(s)}
    total = sum(values.values())
    if not total:
        return {}
    exact = {s: Decimal(v) * HUNDRED / total for s, v in values.items()}
    floor = {s: w.quantize(CENT, rounding=ROUND_DOWN) for s, w in exact.items()}
    short = int((HUNDRED - sum(floor.values())) / CENT)
    for s in sorted(exact, key=lambda s: (floor[s] - exact[s], -values[s], s))[:short]:
        floor[s] += CENT
    return dict(sorted(floor.items(), key=lambda kv: (-values[kv[0]], kv[0])))


def default_targets(pf: Portfolio) -> list[Target]:
    """화면을 처음 열 때의 바스켓: 보유 종목을 현재 편입비 그대로."""
    return [Target(s, w) for s, w in current_weights(pf).items()]


START_ALL, START_TOP, START_EMPTY = "보유 전체", "비중 상위 20종목", "빈 바스켓"
START_OPTIONS = (START_ALL, START_TOP, START_EMPTY)
TOP_COUNT = 20


def starting_targets(pf: Portfolio, start: str = START_ALL) -> list[Target]:
    """바스켓의 처음 구성. 보유 전체는 현재 편입비 그대로, 비중 상위 20종목은 그 20종목 안에서 다시 100%로
    나눈 비율(0.01% 단위, 남는 몫은 내림에서 많이 잘린 종목부터), 빈 바스켓은 종목 없이 시작해요."""
    if start not in START_OPTIONS:
        raise BasketError(f"처음 구성은 {', '.join(START_OPTIONS)} 가운데 하나예요: {start}")
    if start == START_EMPTY:
        return []
    weights = current_weights(pf)
    if start == START_ALL or len(weights) <= TOP_COUNT:
        return [Target(s, w) for s, w in weights.items()]
    top = dict(list(weights.items())[:TOP_COUNT])
    whole = sum(top.values())
    exact = {s: w * HUNDRED / whole for s, w in top.items()}
    floor = {s: x.quantize(CENT, rounding=ROUND_DOWN) for s, x in exact.items()}
    short = int((HUNDRED - sum(floor.values())) / CENT)
    for s in sorted(exact, key=lambda s: (floor[s] - exact[s], -top[s], s))[:short]:
        floor[s] += CENT
    return [Target(s, floor[s]) for s in top]


def _order_price(price: int, inst: Instrument, side: Side, basis: PriceBasis) -> tuple[int, int | None, int]:
    """(계산 단가, 지정가 또는 None, 호가단위)."""
    buy = side is Side.BUY
    p = round_to_tick(price, inst.asset_type, up=buy)
    tick = tick_size(p, inst.asset_type)
    if basis is PriceBasis.MARKET:
        return p, None, tick
    if basis is PriceBasis.TICK1:
        p = p + tick if buy else max(p - tick, tick)
        p = round_to_tick(p, inst.asset_type, up=buy)   # 호가단위 경계를 넘으면 새 단위로
        tick = tick_size(p, inst.asset_type)
    return p, p, tick


def validate(targets: list[Target], total_amount: int) -> None:
    if total_amount <= 0:
        raise BasketError("총 주문금액을 1원 이상 넣어 주세요")
    if not targets:
        raise BasketError("바스켓에 종목이 없어요")
    seen = set()
    for t in targets:
        if t.symbol in seen:
            raise BasketError(f"같은 종목이 두 번 있어요: {t.symbol}")
        seen.add(t.symbol)
        if t.weight < 0:
            raise BasketError(f"배분 비율은 0% 이상이에요: {t.symbol} {t.weight}%")
        if t.price is not None and t.price <= 0:
            raise BasketError(f"가격은 1원 이상이에요: {t.symbol}")
    total = sum(t.weight for t in targets)
    if total.quantize(CENT) != HUNDRED:
        raise BasketError(f"배분 비율 합계가 100%가 아니에요: {total.quantize(CENT)}%")


def simulate(pf: Portfolio, targets: list[Target], total_amount: int, side: Side = Side.BUY,
             basis: PriceBasis = PriceBasis.CURRENT, fees: FeeSchedule | None = None,
             weight_limit: Decimal | None = None, limits: RiskLimits = RiskLimits(),
             book_amounts: dict[str, int] | None = None,
             book_sellable: dict[tuple[str, str], int] | None = None) -> Result:
    """`weight_limit`: 종목당 비중 시험값. 없으면 계좌의 투자 지침(`pf.guide`)이에요.

    `book_amounts`(장부별 금액, R-120)가 있으면 총 주문금액은 그 합계이고, 종목마다 장부별로 배분 금액과 수량을
    따로 계산해 더해요(장부마다 1주 단위로 내려서 한 번에 계산한 것보다 조금 적을 수 있어요). 매도면 장부마다
    `book_sellable[(장부, 종목)]` 안에서만 팔 수 있어요(넘으면 BOOK_SHORT)."""
    if book_amounts:
        if any(a <= 0 for a in book_amounts.values()):
            raise BasketError("장부 금액은 1원 이상이에요")
        total_amount = sum(book_amounts.values())
    validate(targets, total_amount)
    fees = fees or FeeSchedule.spec_v1()
    now_w = current_weights(pf)
    state = pf.state()
    rows = []          # (줄 기본값, 먼저 정해진 사유, 묶음 검증에 넣을 줄 또는 None)
    for t in targets:
        inst = pf.instruments.get(t.symbol)
        target_amount = int((Decimal(total_amount) * t.weight / HUNDRED).to_integral_value(rounding=ROUND_DOWN))
        cur = t.price or pf.prices.get(t.symbol)
        base = dict(symbol=t.symbol, current_weight=now_w.get(t.symbol, Decimal(0)), weight=t.weight,
                    current_price=cur, target_amount=target_amount)
        if inst is None or cur is None:
            rows.append((dict(base, name=inst.name if inst else "", asset_type=inst.asset_type.value if inst else "",
                              order_price=None, limit_price=None, tick=None, qty=0, amount=0,
                              actual_weight=Decimal(0), commission=0, taxes=0, post_weight=None),
                         ("NOT_REGISTERED" if inst is None else "NO_PRICE",), None))
            continue
        price, limit, tick = _order_price(cur, inst, side, basis)
        parts: tuple[BookPart, ...] = ()
        short = ()
        if book_amounts:
            parts = tuple(BookPart(b, ta, ta // price, ta // price * price,
                                   (book_sellable or {}).get((b, t.symbol), 0) if side is Side.SELL else None)
                          for b, a in book_amounts.items()
                          for ta in [int((Decimal(a) * t.weight / HUNDRED).to_integral_value(rounding=ROUND_DOWN))])
            base["target_amount"] = target_amount = sum(x.target_amount for x in parts)
            qty = sum(x.qty for x in parts)
            short = ("BOOK_SHORT",) if any(x.held is not None and x.qty > x.held for x in parts) else ()
        else:
            qty = target_amount // price
        amount = qty * price
        costs = fees.costs(inst, side is Side.SELL, amount)
        row = dict(base, name=inst.name, asset_type=inst.asset_type.value, order_price=price, limit_price=limit,
                   tick=tick, qty=qty, amount=amount, actual_weight=_pct(amount, total_amount),
                   commission=costs.commission, taxes=costs.taxes,
                   post_weight=_pct(state.held_value(t.symbol) + state.open_buy_value.get(t.symbol, 0),
                                    state.total_assets) if state.total_assets else None)
        row["books"] = parts
        if qty == 0:
            rows.append((row, ("ZERO_QTY",) if t.weight > 0 else (), None))
        else:   # 보낼 때와 같은 순서로, 앞 줄을 보냈다고 친 채로 (R-98)
            rows.append((row, short, Proposed(t.symbol, side, qty, price, limit, key=str(len(rows) + 1))))
    checked = check_set(state, [p for _, _, p in rows if p], limits=limits, weight_limit=weight_limit)
    found = iter(checked.lines)
    lines = []
    for row, issues, p in rows:
        if p is not None:
            ln = next(found)
            row, issues = dict(row, post_weight=ln.post_weight), issues + ln.together + ln.warnings
        lines.append(Line(**row, issues=issues))
    required = checked.required_cash if side is Side.BUY else 0
    issues = ("INSUFFICIENT_CASH",) if side is Side.BUY and required > pf.available_cash else ()
    return Result(side, basis, total_amount, checked.weight_limit, tuple(lines), pf.available_cash, required, issues)


# ---------- 바스켓 파일 (CSV) ----------

_SYMBOL = ("종목코드", "symbol")
_WEIGHT = ("배분 비율", "편입비", "목표 편입비", "weight")   # 예전 파일의 "편입비" 열도 배분 비율로 읽어요
_PRICE = ("가격", "price")


def _pick(row: dict, names) -> str:
    for n in names:
        if n in row and row[n] not in (None, ""):
            return row[n].strip()
    return ""


def read_targets(text: str) -> list[Target]:
    """바스켓 CSV: 열 `종목코드, 배분 비율[, 가격]` (영문 symbol, weight, price도 받아요). 배분 비율은 % 숫자."""
    rows = list(csv.DictReader(io.StringIO(text.lstrip("﻿"))))
    if not rows or not any(n in rows[0] for n in _SYMBOL) or not any(n in rows[0] for n in _WEIGHT):
        raise BasketError("바스켓 파일에는 종목코드, 배분 비율 열이 있어야 해요")
    out = []
    for i, r in enumerate(rows, start=2):
        sym = _pick(r, _SYMBOL)
        if not sym:
            continue
        w, p = _pick(r, _WEIGHT).rstrip("%"), _pick(r, _PRICE).replace(",", "")
        try:
            out.append(Target(sym.zfill(6), Decimal(w), int(p) if p else None))
        except (ArithmeticError, ValueError) as e:
            raise BasketError(f"{i}번째 줄의 배분 비율이나 가격이 숫자가 아니에요: {w} {p}") from e
    return out


HEADER = ["종목코드", "종목명", "현재 편입비", "배분 비율", "현재가", "주문가", "주문구분", "배분 금액", "수량", "주문금액",
          "실제 배분 비율", "배분 차이", "예상 수수료", "예상 세금", "주문 후 비중", "검사"]


def write_csv(result: Result, path: str | pathlib.Path) -> pathlib.Path:
    """결과표를 그대로 품의 첨부로 쓰는 CSV (엑셀에서 열리게 UTF-8 BOM)."""
    p = pathlib.Path(path)
    if p.exists():
        raise BasketError(f"{p}이 이미 있어요. 다른 이름으로 저장해 주세요")
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(HEADER)
        for ln in result.lines:
            w.writerow([ln.symbol, ln.name, ln.current_weight, ln.weight, ln.current_price or "",
                        ln.order_price or "", "지정가" if ln.limit_price else "시장가", ln.target_amount, ln.qty,
                        ln.amount, ln.actual_weight, ln.weight_gap, ln.commission, ln.taxes,
                        "" if ln.post_weight is None else ln.post_weight, issue_text(ln.issues)])
        w.writerow(["합계", "", "", sum(ln.weight for ln in result.lines), "", "", "", result.total_amount, "",
                    result.allocated, "", "", result.commission, result.taxes, "", issue_text(result.issues)])
    return p


def issue_text(issues) -> str:
    return ", ".join(ISSUE_TEXT.get(i, i) for i in issues) or "통과"


def default_out(today: dt.date) -> pathlib.Path:
    return pathlib.Path("basket") / f"바스켓_{today:%Y%m%d}.csv"


# ---------- DB에서 계좌 모습 읽기 (읽기 전용) ----------

def load_portfolio(books, conn, today: dt.date, now: dt.datetime | None = None) -> Portfolio:
    """보유, 현재가(R-68: 오늘 `run`이 받은 현재가, 없으면 최근 종가), 주문가능금액(R-37)."""
    from .capacity import pending_buy_value
    from .ledger import ExecutionEvent
    from .limits import company_held, guide_on, market_facts
    from .ops import stored_open_orders
    from .queries import last_closes, valuation_basis
    from .quotes import latest_quotes, marks
    now = now or dt.datetime.now()
    quotes = latest_quotes(conn, today)
    prices = {s: m.price for s, m in marks(*last_closes(books.ledger), quotes, now).items()}
    instruments = dict(books.instruments)
    listing = books.listing
    for sym, row in listing.rows.items():   # R-115: 원장에 없는 종목은 종목 마스터의 구분과 기준가로
        if sym not in instruments and row.group in GROUP_ASSET:
            instruments[sym] = listing.instrument(sym)
        if sym not in prices and (base := listing.base_price(sym)) is not None:
            prices[sym] = base
    open_orders = stored_open_orders(books, today)
    reserved, _ = pending_buy_value(open_orders, prices)
    held = {s: p.qty for s, p in books.ledger.positions().items() if p.qty > 0}
    selling: dict[str, int] = {}
    buying: dict[str, int] = {}
    buying_qty: dict[str, int] = {}
    for o in open_orders:
        if o.side is Side.SELL:
            selling[o.symbol] = selling.get(o.symbol, 0) + o.remaining_qty
            continue
        buying_qty[o.symbol] = buying_qty.get(o.symbol, 0) + o.remaining_qty
        if (price := o.limit_price or prices.get(o.symbol)) is not None:
            buying[o.symbol] = buying.get(o.symbol, 0) + o.remaining_qty * price
    projected = books.ledger.projected_cash()
    today_fills = [e for e in books.ledger.events if isinstance(e, ExecutionEvent) and e.trade_date == today]
    bought = sum(e.qty * e.price for e in today_fills if e.side is Side.BUY)
    traded: dict[Side, dict[str, int]] = {Side.BUY: {}, Side.SELL: {}}
    for e in today_fills:
        traded[e.side][e.symbol] = traded[e.side].get(e.symbol, 0) + e.qty
    guide = guide_on(conn, books.account_id, today)
    from .disclosures import company_of, watch_on
    watch = watch_on(conn, company_of(conn, books.account_id), today)
    external = (guide.ownership_pct is not None or guide.block_flagged or guide.volume_pct is not None
                or watch is not None)
    owners = guide.ownership_pct is not None or watch is not None
    from .asset_allocation import class_caps
    return Portfolio(guide=guide, watch=watch, bought_today=bought, classes=class_caps(conn, guide, instruments, today), bought_qty_today=traded[Side.BUY],
                     sold_qty_today=traded[Side.SELL], business_day=books.ledger.calendar.is_business_day(today),
                     open_buy_value=buying, open_buy_qty=buying_qty,
                     market=market_facts(conn, instruments, today) if external else {},
                     company_held=company_held(conn, books.account_id) if owners else {},
                     instruments=instruments, prices=prices, held_qty=held,
                     halted_symbols=frozenset(s for s, r in listing.rows.items() if r.halted),
                     sellable_qty={s: max(q - selling.get(s, 0), 0) for s, q in held.items()},
                     available_cash=projected - reserved, projected_cash=projected,
                     price_basis=valuation_basis(books.ledger, list(held), quotes, now)
                     + (f" · 그 밖의 종목은 {listing.day} 마스터 기준가" if listing.day else ""))
