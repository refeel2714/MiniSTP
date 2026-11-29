"""투자 지침 한도 (spec D9 더할 것 2, R-107): 계좌마다 한도를 적용시작일과 함께 쌓고, 검증은 그날의 한도를 읽어요.

한도는 네 가지예요.
- 종목당 비중(%): 주문 후 (보유 평가금액 + 미체결 매수 + 앞서 잡힌 매수 + 이 줄) ÷ 총자산. 매수에만 걸어요.
- 총 투자한도(원): 주식 보유 평가금액 + 미체결 매수 + 앞서 잡힌 매수 + 이 줄. 매수에만.
- 일일 매수 한도(원): 그날 체결된 매수 + 미체결 매수 + 앞서 잡힌 매수 + 이 줄. 매수에만.
- 1회 주문 금액(원): 주문 한 줄의 금액. 매수·매도 모두 (주문 검증 R-36~38의 1회 한도).

지침 행이 없는 종류는 기본값이에요: 종목당 30%(투자 지침 전의 예시값 그대로), 나머지는 한도 없음.
값을 비운 행은 "그날부터 한도 없음"이에요. 행은 고치지 않고 바꿀 때마다 한 행씩 더해요(수정·삭제 금지 테이블).
결재 사용자가 있으면 권한 관리(RIGHTS_ADMIN)만 바꿔요.
"""
import datetime as dt
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from . import audit
from .ops import OpsError

DEFAULT_WEIGHT_LIMIT = Decimal(30)   # 종목당 비중 기본값(%): 지침이 없는 계좌는 지금처럼
KINDS = {"SYMBOL_WEIGHT": "종목당 비중", "TOTAL_STOCK": "총 투자한도", "DAILY_BUY": "일일 매수 한도",
         "ORDER_VALUE": "1회 주문 금액"}
FIELD = {"SYMBOL_WEIGHT": "weight_pct", "TOTAL_STOCK": "total_stock", "DAILY_BUY": "daily_buy",
         "ORDER_VALUE": "order_value"}
UNIT = {"SYMBOL_WEIGHT": "%", "TOTAL_STOCK": "원", "DAILY_BUY": "원", "ORDER_VALUE": "원"}
DEFAULTS = {"SYMBOL_WEIGHT": DEFAULT_WEIGHT_LIMIT}
VALUE_MAX = Decimal("1e16")


class LimitError(OpsError):
    pass


@dataclass(frozen=True)
class Guide:
    """그날 적용되는 한도. None은 한도 없음."""
    weight_pct: Decimal | None = DEFAULT_WEIGHT_LIMIT
    total_stock: int | None = None
    daily_buy: int | None = None
    order_value: int | None = None

    def value(self, kind: str):
        return getattr(self, FIELD[kind])


@dataclass(frozen=True)
class LimitRow:
    """종류마다 그날 적용되는 행. 지침 행이 없으면 `effective_from`이 None인 기본값이에요."""
    kind: str
    value: Decimal | int | None
    effective_from: dt.date | None
    reason: str | None
    set_by: str | None

    @property
    def name(self) -> str:
        return KINDS[self.kind]


def fmt(kind: str, value) -> str:
    if value is None:
        return "한도 없음"
    return f"{value}%" if kind == "SYMBOL_WEIGHT" else f"{int(value):,}원"


def _pct(v: Decimal) -> Decimal:
    """30.00 → 30, 25.50 → 25.5 (지수 표기 없이)."""
    v = v.normalize()
    return v.quantize(Decimal(1)) if v == v.to_integral_value() else v


def _typed(kind: str, value):
    if value is None:
        return None
    return _pct(Decimal(value)) if kind == "SYMBOL_WEIGHT" else int(value)


def rows_on(conn, account_id: str, day: dt.date) -> list[LimitRow]:
    """종류마다 `day`에 적용되는 한도 (KINDS 순서)."""
    found = {k: LimitRow(k, _typed(k, v), since, why, by) for k, v, since, why, by in conn.execute(
        "select distinct on (limit_kind) limit_kind, limit_value, effective_from, reason, set_by"
        " from investment_limits where account_id = %s and effective_from <= %s"
        " order by limit_kind, effective_from desc, id desc", (account_id, day))}
    return [found.get(k) or LimitRow(k, DEFAULTS.get(k), None, None, None) for k in KINDS]


def guide_on(conn, account_id: str, day: dt.date) -> Guide:
    return Guide(**{FIELD[r.kind]: r.value for r in rows_on(conn, account_id, day)})


def history(conn, account_id: str) -> list[tuple]:
    """바뀐 순서 거꾸로: (종류, 한도, 적용 시작일, 사유, 정한 사람, 기록 시각)."""
    return [(k, _typed(k, v), *rest) for k, v, *rest in conn.execute(
        "select limit_kind, limit_value, effective_from, reason, set_by, created_at from investment_limits"
        " where account_id = %s order by effective_from desc, id desc", (account_id,))]


def parse_value(kind: str, text) -> Decimal | int | None:
    """화면·명령에서 받은 한도. 빈 값·'none'·'없음'은 한도 없음. 금액의 쉼표는 빼요."""
    if kind not in KINDS:
        raise LimitError(f"한도 종류는 {', '.join(KINDS)} 가운데 하나예요: {kind}")
    if text is None or str(text).strip().lower() in ("", "none", "없음"):
        return None
    raw = str(text).replace(",", "").replace("%", "").replace("원", "").strip()
    try:
        v = Decimal(raw)
    except InvalidOperation:
        raise LimitError(f"{KINDS[kind]} 한도는 숫자예요: {text}") from None
    if not v.is_finite() or v <= 0 or v >= VALUE_MAX:
        raise LimitError(f"{KINDS[kind]} 한도는 0보다 커야 해요: {text}")
    if kind == "SYMBOL_WEIGHT":
        if v > 100 or v != v.quantize(Decimal("0.01")):
            raise LimitError(f"종목당 비중은 0.01% 단위로 100% 이하예요: {text}")
        return _pct(v)
    if v != v.to_integral_value():
        raise LimitError(f"{KINDS[kind]} 한도는 원 단위예요: {text}")
    return int(v)


def set_limit(conn, account_id: str, kind: str, value, effective_from: dt.date, reason: str,
              today: dt.date) -> LimitRow:
    """한도 한 종류를 바꿔요(새 행). `value`가 None이면 그날부터 한도 없음. 지금과 같은 값이나 지금 행보다 이른
    적용 시작일은 받지 않아요. 결재 사용자가 있으면 그 계좌의 권한 관리 권한이 있어야 해요."""
    from . import approval
    value = parse_value(kind, value) if not isinstance(value, (int, Decimal)) else parse_value(kind, str(value))
    reason = (reason or "").strip()
    if not reason:
        raise LimitError("한도를 바꾸는 사유를 적어 주세요.")
    if conn.execute("select 1 from trading_accounts where account_id = %s", (account_id,)).fetchone() is None:
        raise LimitError(f"등록되지 않은 계좌예요: {account_id}. account list로 확인해 주세요.")
    by = approval.actor()
    with conn.transaction():
        conn.execute("select pg_advisory_xact_lock(hashtext('ministp.limits:' || %s))", (account_id,))
        if approval.has_users(conn):
            approval.require(conn, by, "RIGHTS_ADMIN", account_id, today)
        last = conn.execute("select limit_value, effective_from from investment_limits"
                            " where account_id = %s and limit_kind = %s order by effective_from desc, id desc limit 1",
                            (account_id, kind)).fetchone()
        current = _typed(kind, last[0]) if last else DEFAULTS.get(kind)
        if last and value == current:      # 첫 행은 기본값과 같아도 돼요 (기본값을 지침으로 적어 두기)
            raise LimitError(f"{account_id}의 {KINDS[kind]} 한도가 이미 {fmt(kind, value)}예요.")
        if last and effective_from < last[1]:
            raise LimitError(f"적용 시작일이 지금 한도의 시작일({last[1]})보다 빨라요.")
        conn.execute("insert into investment_limits (account_id, limit_kind, limit_value, effective_from, reason,"
                     " set_by) values (%s, %s, %s, %s, %s, %s)",
                     (account_id, kind, value, effective_from, reason, by))
        audit.record(conn, "LIMIT_SET", account_id=account_id, target=f"{account_id}:{kind}",
                     detail={"kind": kind, "before": None if current is None else str(current),
                             "after": None if value is None else str(value),
                             "effective_from": effective_from, "reason": reason})
    return LimitRow(kind, value, effective_from, reason, by)
