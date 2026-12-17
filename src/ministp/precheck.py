"""묶음 검증 (spec R-98): 여러 주문 줄을 한 번에, 보낼 순서대로 쌓아 가며 검사해요.

한 줄씩 보면 통과인데 같이 보내면 걸리는 경우(앞 줄 매수가 주문가능금액을 다 쓰거나, 같은 종목을 두 줄에서
사서 비중 한도를 넘거나, 두 줄의 매도 수량을 합치면 매도가능수량을 넘는 경우)를 잡는 게 목적이에요.

- 범위는 계좌 하나예요: 증권사 미체결 주문 + 먼저 잡힌 요청(`committed`: 결재 대기·승인 후 미전송) + 선택한 줄.
- 줄마다 주문 검증 함수(`risk.check_order`, R-36~38)를 두 번 불러요.
  `alone`은 이 줄만 보낼 때, `together`는 앞 줄들을 모두 보냈다고 칠 때예요. 화면은 둘 다 보여 줘서
  "혼자는 통과, 같이 보내면 실패"인 줄을 짚어요.
- 선택한 줄은 막힌 줄도 보낸다고 치고 쌓아요(사용자가 고른 그대로 보내면 어떻게 되는지를 보여 줘요).
- 매도 대금은 매수 자금으로 쓰지 않아요(체결·결제 전이니까요).
- 비중 한도는 매수에만 걸어요: (보유 평가금액 + 미체결 매수 + 앞서 잡힌 매수 + 이 줄) ÷ 총자산.
  한도를 넘은 종목을 줄이는 매도는 막지 않아요.
- 한도는 계좌에 그날 매핑된 투자 지침(`limits`, R-107)에서 읽어요(`AccountState.guide`). 지침 없음이면 걸지 않아요.
  - 내부 한도: 종목당 비중, 총 투자한도(주식 보유 평가금액 + 미체결·앞 줄 매수 + 이 줄), 일일 매수 한도(그날 체결된
    매수 + 미체결·앞 줄 매수 + 이 줄), 1회 주문 금액. 앞의 셋은 매수에만 걸어요.
  - 외부 한도(시장에 주는 영향): 지분율은 (같은 법인 다른 계좌 보유 + 이 계좌 보유 + 미체결·앞 줄 매수 수량 + 이 줄)
    ÷ 상장주식수로 주식 매수에만 걸고, 상장주식수를 모르면 막아요. 가격 괴리는 지정가와 현재가의 차이로 매수·매도
    모두 보고(현재가가 없으면 건너뜀), 주의 종목은 거래정지·정리매매·관리종목·투자경고·투자위험 종목의 매수를 막아요.
    상장주식수와 종목 상태는 종목 마스터(R-95)의 그날 행이에요(`AccountState.market`).
- 목표 자산배분(R-122): 계좌 지침의 목표에서 자산군 상한을 넘는 매수를 `WARN`이면 경고(`warnings`의 `CLASS_UPPER_WARN`, 막지 않음),
  `BLOCK`이면 막아요(`CLASS_UPPER`). 자산군 비중 = (그 자산군 종목의 보유 평가 + 미체결·앞 줄 매수 + 이 줄) ÷ 총자산.
  현금성은 예수금이 섞여 있어 보지 않고, 미분류 종목 매수는 경고만(`CLASS_UNKNOWN`) 해요.
- 묶음(`group`, 예: 바스켓 번호)은 전부 아니면 전무예요: 한 줄이 막히면 나머지 줄도 `GROUP_BLOCKED`.
- 같은 계산을 네 번 써요: 체크박스를 바꿀 때, 결재 요청 때, 승인 때(고른 줄만 다시), `run`이 보내기 직전.

계산만 하고 DB에 쓰지 않아요.
"""
from dataclasses import dataclass, field, replace
from decimal import Decimal

from .instruments import AssetType, Instrument
from .ledger import Side
from .limits import DEFAULT_WEIGHT_LIMIT, Guide, MarketFacts
from .risk import REASON_TEXT, RiskLimits, check_order
from .ticks import tick_size

HUNDRED = Decimal(100)
CENT = Decimal("0.01")

ISSUE_TEXT = {
    "ACCOUNT_NOT_OPEN": "정상 상태의 계좌가 아니에요 (정지·해지 계좌는 주문을 받지 않아요)",
    **{k: v for k, v in REASON_TEXT.items() if k},     # 주문 검증의 거부 사유 그대로 (R-36~38)
    "NOT_REGISTERED": "종목 마스터에 없거나 아직 다루지 않는 종목이에요 (주식·ETF·ETN만, R-115)",
    "NO_PRICE": "현재가가 없어요: 가격을 넣어 주세요",
    "WEIGHT_LIMIT": "주문 후 비중이 종목당 한도를 넘어요",
    "TOTAL_STOCK_LIMIT": "주문 후 주식 투자금액이 총 투자한도를 넘어요 (투자 지침)",
    "DAILY_BUY_LIMIT": "오늘 매수 금액이 일일 매수 한도를 넘어요 (투자 지침)",
    "OWNERSHIP_LIMIT": "주문 후 지분율(법인 전체 ÷ 상장주식수)이 한도를 넘어요 (투자 지침)",
    "NO_LISTED_SHARES": "종목 마스터에 상장주식수가 없어 지분율을 볼 수 없어요 (투자 지침)",
    "PRICE_DEVIATION": "지정가가 현재가에서 한도보다 많이 떨어져 있어요 (투자 지침)",
    "FLAGGED_ISSUE": "거래정지·정리매매·관리종목·투자경고·투자위험 종목은 살 수 없어요 (투자 지침)",
    "VOLUME_LIMIT": "오늘 같은 방향 수량(체결 + 미체결 + 앞 줄 + 이 줄)이 전일 거래량 대비 한도를 넘어요 (투자 지침)",
    "NO_VOLUME": "종목 마스터에 전일 거래량이 없어 거래량 비율을 볼 수 없어요 (투자 지침)",
    "INSUFFICIENT_CASH": "필요 금액이 주문가능금액보다 커요 (R-37)",
    "CLASS_UPPER": "주문 후 자산군 비중이 목표 자산배분의 상한을 넘어요 (R-122)",
    "CLASS_UPPER_WARN": "주문 후 자산군 비중이 목표 자산배분의 상한을 넘어요 (경고만, R-122)",
    "CLASS_UNKNOWN": "자산군이 정해지지 않은 종목이라 자산군 상한을 볼 수 없어요 (STP-4310에서 정해 주세요)",
    "GROUP_BLOCKED": "같은 묶음의 다른 줄이 막혀서 함께 보낼 수 없어요",
}


@dataclass(frozen=True)
class Proposed:
    """검사할 주문 한 줄 (화면의 입력 줄, 결재 요청, 바스켓 줄)."""
    symbol: str
    side: Side
    qty: int
    ref_price: int | None              # 계산 단가: 지정가, 시장가는 현재가
    limit_price: int | None = None     # 지정가 (시장가는 None)
    key: str = ""                      # 화면 줄 번호나 결재 요청 번호
    group: str = ""                    # 묶음 번호 (바스켓 BK 번호): 전부 아니면 전무

    @property
    def amount(self) -> int:
        return self.qty * (self.ref_price or 0)


@dataclass(frozen=True)
class ClassCaps:
    """목표 자산배분(R-122)의 상한 검사 재료: 종목 → 자산군, 자산군 → (상한 %, 'WARN'·'BLOCK', 자산군 이름).
    상한 검사를 켠(NONE이 아닌) 자산군만 `caps`에 있어요."""
    class_of: dict[str, str]
    caps: dict[str, tuple[Decimal, str, str]]


@dataclass(frozen=True)
class AccountState:
    """검사 기준이 되는 계좌의 지금 모습."""
    instruments: dict[str, Instrument]
    prices: dict[str, int]              # 종목별 현재가 (비중 계산용)
    held_qty: dict[str, int]            # 보유수량
    projected_cash: int                 # 결제 후 예수금
    reserved_buy: int = 0               # 증권사 미체결 매수 예약 금액 (전체)
    open_buy_value: dict[str, int] = field(default_factory=dict)   # 그중 종목별 (비중 한도용)
    open_sell_qty: dict[str, int] = field(default_factory=dict)    # 증권사 미체결 매도 수량
    business_day: bool = True
    halted: bool = False                # 킬 스위치
    active: bool = True                 # 계좌 상태 (해지·정지 계좌는 False)
    guide: Guide = Guide()              # 그날 적용되는 투자 지침 한도 (R-107)
    bought_today: int = 0               # 오늘 체결된 매수 금액 (일일 매수 한도용)
    market: dict[str, MarketFacts] = field(default_factory=dict)   # 종목 마스터의 상장주식수·종목 상태 (외부 한도용)
    open_buy_qty: dict[str, int] = field(default_factory=dict)     # 증권사 미체결 매수 수량 (지분율용)
    company_held: dict[str, int] = field(default_factory=dict)     # 같은 법인 다른 계좌의 보유수량 (지분율용)
    bought_qty_today: dict[str, int] = field(default_factory=dict)   # 오늘 체결된 매수 수량 (거래량 비율용)
    sold_qty_today: dict[str, int] = field(default_factory=dict)     # 오늘 체결된 매도 수량 (거래량 비율용)
    watch: object | None = None         # 그날 공시 기준선 (disclosures.Watch, R-123): 막지 않고 '보고 대상'만 표시
    halted_symbols: frozenset[str] = frozenset()   # 종목 마스터의 거래정지 종목 (R-115)
    classes: ClassCaps | None = None    # 목표 자산배분의 자산군 상한 (R-122), 목표가 없거나 검사를 안 켜면 None

    @property
    def available_cash(self) -> int:
        """주문가능금액 (R-37) = 결제 후 예수금 − 미체결 매수 예약."""
        return self.projected_cash - self.reserved_buy

    def held_value(self, symbol: str) -> int:
        price = self.prices.get(symbol)
        return self.held_qty.get(symbol, 0) * price if price else 0

    @property
    def market_value(self) -> int:
        """주식 보유 평가금액."""
        return sum(self.held_value(s) for s in self.held_qty)

    @property
    def total_assets(self) -> int:
        """비중의 분모: 보유 평가금액 + 결제 후 예수금 (매수는 현금이 주식으로 바뀔 뿐이라 분모가 그대로예요)."""
        return self.market_value + self.projected_cash


@dataclass(frozen=True)
class LineCheck:
    item: Proposed
    alone: tuple[str, ...]              # 이 줄만 보낼 때 (먼저 잡힌 요청은 포함)
    together: tuple[str, ...]           # 앞 줄들을 모두 보냈다고 칠 때
    post_weight: Decimal | None         # 앞 줄까지 반영한 주문 후 비중(%)
    post_ownership: Decimal | None = None   # 주문 후 지분율(%): 주식 매수이고 상장주식수를 알 때만
    post_volume: Decimal | None = None      # 오늘 같은 방향 수량 ÷ 전일 거래량(%): 전일 거래량을 알 때만
    warnings: tuple[str, ...] = ()          # 막지 않는 경고 (앞 줄들을 모두 보냈다고 칠 때): 자산군 상한 WARN 등
    post_class: Decimal | None = None       # 주문 후 그 자산군 비중(%): 상한 검사를 켠 자산군 매수일 때만
    marks: tuple[str, ...] = ()             # 공시 '보고 대상' (R-123): 체결되면 생기는 보고 사유. 막지 않아요

    @property
    def blocked(self) -> bool:
        return bool(self.together)

    @property
    def breaks_set(self) -> bool:
        """혼자는 통과인데 같이 보내면 걸리는 줄."""
        return not self.alone and bool(self.together)


@dataclass(frozen=True)
class SetCheck:
    lines: tuple[LineCheck, ...]
    issues: tuple[str, ...]             # 계좌 전체: 킬 스위치, 계좌 상태, 합계 주문가능금액
    available_cash: int                 # 먼저 잡힌 요청을 뺀 주문가능금액
    required_cash: int                  # 선택한 매수 Σ 주문금액 × (1 + 여유분율)
    weight_limit: Decimal | None = DEFAULT_WEIGHT_LIMIT   # 실제로 건 종목당 한도 (None = 없음)
    max_order_value: int | None = None  # 실제로 건 1회 주문 금액 한도
    guide: Guide = Guide()
    stock_after: int = 0                # 선택한 줄을 모두 보낸 뒤 주식 투자금액 (총 투자한도의 대상)
    buy_today_after: int = 0            # 선택한 줄을 모두 보낸 뒤 오늘 매수 금액 (일일 매수 한도의 대상)

    @property
    def ok(self) -> bool:
        return not self.issues and not any(ln.blocked for ln in self.lines)

    @property
    def first_blocked(self) -> int | None:
        """보내는 순서로 처음 막히는 줄의 위치 (0부터)."""
        return next((i for i, ln in enumerate(self.lines) if ln.blocked), None)


def _pct(part: int, whole: int) -> Decimal | None:
    return (Decimal(max(part, 0)) * HUNDRED / whole).quantize(CENT) if whole > 0 else None


@dataclass
class _Running:
    """앞서 잡힌 주문들의 누적: 매수 예약(원), 종목별 매수 금액·수량, 종목별 매도 수량·금액."""
    reserved: int = 0
    buys: dict[str, int] = field(default_factory=dict)
    buy_qty: dict[str, int] = field(default_factory=dict)
    sell_qty: dict[str, int] = field(default_factory=dict)
    sell_value: dict[str, int] = field(default_factory=dict)

    def add(self, p: Proposed) -> None:
        if p.qty <= 0 or p.ref_price is None:
            return
        if p.side is Side.BUY:
            self.reserved += p.amount
            self.buys[p.symbol] = self.buys.get(p.symbol, 0) + p.amount
            self.buy_qty[p.symbol] = self.buy_qty.get(p.symbol, 0) + p.qty
        else:
            self.sell_qty[p.symbol] = self.sell_qty.get(p.symbol, 0) + p.qty
            self.sell_value[p.symbol] = self.sell_value.get(p.symbol, 0) + p.amount

    def copy(self) -> "_Running":
        return _Running(self.reserved, dict(self.buys), dict(self.buy_qty), dict(self.sell_qty), dict(self.sell_value))


def _stock(state: AccountState, run: _Running) -> int:
    """주식 투자금액: 보유 평가금액 + 미체결 매수 + 앞서 잡힌 매수."""
    return state.market_value + state.reserved_buy + run.reserved


def _bought(state: AccountState, run: _Running) -> int:
    """오늘 매수 금액: 체결된 매수 + 미체결 매수 + 앞서 잡힌 매수."""
    return state.bought_today + state.reserved_buy + run.reserved


def _ownership(state: AccountState, p: Proposed, run: _Running) -> Decimal | None:
    """주문 후 지분율(%): 같은 법인의 모든 계좌 보유 + 미체결·앞 줄 매수 + 이 줄 ÷ 상장주식수. 모르면 None."""
    facts = state.market.get(p.symbol)
    if facts is None or facts.listed_shares <= 0:
        return None
    s = p.symbol
    qty = (state.company_held.get(s, 0) + state.held_qty.get(s, 0) + state.open_buy_qty.get(s, 0)
           + run.buy_qty.get(s, 0) + p.qty)
    return (Decimal(qty) * HUNDRED / facts.listed_shares).quantize(Decimal("0.0001"))


def _disclose(state: AccountState, p: Proposed, run: _Running) -> tuple[str, ...]:
    """공시 기준선에 대한 '보고 대상' 표시 (R-123): 같은 법인 모든 계좌 + 특별관계자 + 미체결·앞 줄을 반영한
    이 줄 전후 수량으로. 주식만, 막지 않아요."""
    inst = state.instruments.get(p.symbol)
    facts = state.market.get(p.symbol)
    if state.watch is None or inst is None or inst.asset_type is not AssetType.STOCK or facts is None or p.qty <= 0:
        return ()
    from .disclosures import marks
    s = p.symbol
    before = (state.company_held.get(s, 0) + state.held_qty.get(s, 0) + state.watch.related.get(s, 0)
              + state.open_buy_qty.get(s, 0) - state.open_sell_qty.get(s, 0)
              + run.buy_qty.get(s, 0) - run.sell_qty.get(s, 0))
    after = before + (p.qty if p.side is Side.BUY else -p.qty)
    return marks(state.watch, s, facts.listed_shares, before, after)


def _volume_share(state: AccountState, p: Proposed, run: _Running) -> Decimal | None:
    """오늘 같은 방향 수량 ÷ 전일 거래량(%): 체결 + 미체결 + 앞 줄 + 이 줄. 전일 거래량을 모르거나 0이면 None."""
    facts = state.market.get(p.symbol)
    if facts is None or not facts.prev_volume:
        return None
    s = p.symbol
    if p.side is Side.BUY:
        qty = state.bought_qty_today.get(s, 0) + state.open_buy_qty.get(s, 0) + run.buy_qty.get(s, 0) + p.qty
    else:
        qty = state.sold_qty_today.get(s, 0) + state.open_sell_qty.get(s, 0) + run.sell_qty.get(s, 0) + p.qty
    return (Decimal(qty) * HUNDRED / facts.prev_volume).quantize(Decimal("0.0001"))


def _deviation(state: AccountState, p: Proposed) -> Decimal | None:
    """지정가와 현재가의 차이(%). 시장가이거나 현재가가 없으면 None."""
    price = state.prices.get(p.symbol)
    if not p.limit_price or not price:
        return None
    return (Decimal(abs(p.limit_price - price)) * HUNDRED / price).quantize(CENT)


def _class_check(state: AccountState, p: Proposed, run: _Running) -> tuple[str | None, str | None, Decimal | None]:
    """매수 한 줄의 자산군 상한 (R-122): (막는 사유, 경고, 주문 후 자산군 비중%)."""
    cc = state.classes
    if cc is None or not cc.caps:
        return None, None, None
    cls = cc.class_of.get(p.symbol)
    if cls is None:
        return None, "CLASS_UNKNOWN", None
    cap = cc.caps.get(cls)
    if cap is None:
        return None, None, None
    members = {s for s in (*state.held_qty, *state.open_buy_value, *run.buys) if cc.class_of.get(s) == cls}
    value = sum(state.held_value(s) + state.open_buy_value.get(s, 0) + run.buys.get(s, 0) for s in members)
    post = _pct(value + p.amount, state.total_assets)
    if post is None or post <= cap[0]:
        return None, None, post
    return ("CLASS_UPPER", None, post) if cap[1] == "BLOCK" else (None, "CLASS_UPPER_WARN", post)


def effective(state: AccountState, limits: RiskLimits = RiskLimits(),
              weight_limit: Decimal | None = None) -> tuple[RiskLimits, Decimal | None]:
    """실제로 거는 한도: 1회 주문 금액은 지침과 `limits` 중 작은 쪽, 종목당 비중은 `weight_limit`(시험값)이
    있으면 그것, 없으면 지침."""
    caps = [v for v in (limits.max_order_value, state.guide.order_value) if v is not None]
    limits = replace(limits, max_order_value=min(caps) if caps else None)
    return limits, weight_limit if weight_limit is not None else state.guide.weight_pct


def _check(state: AccountState, p: Proposed, run: _Running, limits: RiskLimits,
           weight_limit: Decimal | None) -> tuple[tuple[str, ...], Decimal | None, Decimal | None, Decimal | None,
                                                  tuple[str, ...], Decimal | None]:
    """(막는 사유, 주문 후 비중, 지분율, 거래량 비율, 경고, 주문 후 자산군 비중)."""
    inst = state.instruments.get(p.symbol)
    if inst is None:
        return ("NOT_REGISTERED",), None, None, None, (), None
    if p.ref_price is None:
        return ("NO_PRICE",), None, None, None, (), None
    if p.symbol in state.halted_symbols:
        return ("SYMBOL_HALTED",), None, None, None, (), None
    s = p.symbol
    held = state.held_qty.get(s, 0)
    tick = tick_size(p.limit_price, inst.asset_type) if p.limit_price else None
    d = check_order(limits, side=p.side, qty=p.qty, ref_price=p.ref_price, held_qty=held,
                    pending_sell_qty=state.open_sell_qty.get(s, 0) + run.sell_qty.get(s, 0),
                    buying_power=state.projected_cash,
                    pending_buy_value=state.reserved_buy + run.reserved, halted=state.halted,
                    limit_price=p.limit_price, tick=tick, business_day=state.business_day,
                    account_open=state.active)
    issues = [] if d.ok else [d.reason]
    exposure = state.held_value(s) + state.open_buy_value.get(s, 0) + run.buys.get(s, 0)
    g = state.guide
    owned = None
    warnings: list[str] = []
    post_class = None
    dev = _deviation(state, p)
    if g.price_dev_pct is not None and dev is not None and dev > g.price_dev_pct:
        issues.append("PRICE_DEVIATION")
    volume = _volume_share(state, p, run)
    if g.volume_pct is not None:     # 시장 영향: 매수·매도 모두
        if volume is None:
            issues.append("NO_VOLUME")
        elif volume > g.volume_pct:
            issues.append("VOLUME_LIMIT")
    if p.side is Side.BUY:
        post = _pct(exposure + p.amount, state.total_assets)
        if weight_limit is not None and post is not None and post > weight_limit:
            issues.append("WEIGHT_LIMIT")
        if g.total_stock is not None and _stock(state, run) + p.amount > g.total_stock:
            issues.append("TOTAL_STOCK_LIMIT")
        if g.daily_buy is not None and _bought(state, run) + p.amount > g.daily_buy:
            issues.append("DAILY_BUY_LIMIT")
        if inst.asset_type is AssetType.STOCK:
            owned = _ownership(state, p, run)
            if g.ownership_pct is not None:
                if owned is None:
                    issues.append("NO_LISTED_SHARES")
                elif owned > g.ownership_pct:
                    issues.append("OWNERSHIP_LIMIT")
        facts = state.market.get(s)
        if g.block_flagged and facts is not None and facts.flags:
            issues.append("FLAGGED_ISSUE")
        block, warn, post_class = _class_check(state, p, run)
        issues += [block] if block else []
        warnings += [warn] if warn else []
    else:   # 보여 주기만 해요: 줄이는 매도는 한도로 막지 않아요
        post = _pct(exposure - run.sell_value.get(s, 0) - p.amount, state.total_assets)
    return tuple(issues), post, owned, volume, tuple(warnings), post_class


def check_set(state: AccountState, selected: list[Proposed], committed: list[Proposed] = (),
              limits: RiskLimits = RiskLimits(), weight_limit: Decimal | None = None) -> SetCheck:
    """`selected`를 순서대로 쌓아 가며 검사해요. `committed`는 이미 결재 대기·승인 후 미전송인 요청이에요.
    한도는 계좌의 투자 지침(`state.guide`)에서 읽어요. `weight_limit`을 주면 종목당 비중만 그 값으로 봐요(시험용)."""
    limits, weight_limit = effective(state, limits, weight_limit)
    base = _Running()
    for p in committed:
        base.add(p)
    run = base.copy()
    lines = []
    for p in selected:
        alone, *_ = _check(state, p, base, limits, weight_limit)
        together, post, owned, volume, warnings, post_class = _check(state, p, run, limits, weight_limit)
        lines.append(LineCheck(p, alone, together, post, owned, volume, marks=_disclose(state, p, run),
                               warnings=warnings, post_class=post_class))
        run.add(p)
    blocked_groups = {ln.item.group for ln in lines if ln.item.group and ln.blocked}
    lines = [replace(ln, together=("GROUP_BLOCKED",))
             if ln.item.group in blocked_groups and not ln.blocked else ln for ln in lines]
    available = state.available_cash - base.reserved
    required = sum(int(p.amount * (1 + limits.cash_buffer_rate))
                   for p in selected if p.side is Side.BUY and p.qty > 0 and p.ref_price)
    issues = []
    if state.halted:
        issues.append("KILL_SWITCH")
    if not state.active:
        issues.append("ACCOUNT_NOT_OPEN")
    if required > available:
        issues.append("INSUFFICIENT_CASH")
    return SetCheck(tuple(lines), tuple(issues), available, required, weight_limit, limits.max_order_value,
                    state.guide, _stock(state, run), _bought(state, run))


WARNINGS = frozenset({"CLASS_UPPER_WARN", "CLASS_UNKNOWN"})   # 막지 않고 보여 주기만 하는 사유


def issue_text(issues) -> str:
    return ", ".join(ISSUE_TEXT.get(i, i) for i in issues) or "통과"
