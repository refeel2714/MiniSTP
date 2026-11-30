"""투자 지침 (spec D9 더할 것 2, R-107): 지침을 따로 만들고 계좌에 매핑해요. 검증은 계좌의 그날 지침을 읽어요.

- 지침(`investment_guides`)은 이름 붙은 한도 묶음이에요(예: G01 기본 지침). 한도는 지침마다 종류별로 적용시작일과
  함께 쌓여요(`guide_limits`). 행이 없거나 값을 비운 종류는 한도 없음이에요.
- 계좌는 늘 지침 하나에 매핑돼요(`account_guides`, 적용시작일이 있는 이력). "지침 없음"도 지침 G00이라 매핑의 지침
  ID가 비지 않아요. G00에 매핑된 계좌는 지침 한도를 걸지 않아요(예: 단일종목 투자 계좌). 새 계좌는 G00으로 시작해요.
  G00에는 한도를 넣지 않아요.
- 세 테이블 모두 고치지 않고 바꿀 때마다 한 행씩 더해요(수정·삭제 금지).

한도는 둘로 나뉘어요.
- 내부 한도(우리 돈을 얼마나 쓰나): 종목당 비중(%), 총 투자한도(원), 일일 매수 한도(원), 1회 주문 금액(원).
- 외부 한도(이 주문이 시장에서 얼마나 큰가): 지분율(%, 법인 전체 보유 + 미체결·앞 줄 매수 + 이 줄 ÷ 상장주식수,
  주식만), 가격 괴리(%, 지정가와 현재가의 차이), 주의 종목 매수 막기(거래정지·정리매매·관리종목·투자경고·투자위험).
  상장주식수와 종목 상태는 종목 마스터(R-95)에서 읽어요.

지침을 만들고 한도를 바꾸는 일은 모든 계좌의 권한 관리자가, 계좌에 매핑하는 일은 그 계좌의 권한 관리자가 해요
(결재 사용자가 아직 없으면 누구나).
"""
import datetime as dt
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from . import audit
from .ops import OpsError

DEFAULT_WEIGHT_LIMIT = Decimal(30)   # 기본 지침(G01)의 종목당 비중(%): 지침 전의 예시값 그대로
DEFAULT_GUIDE = ("G01", "기본 지침")
NONE_GUIDE = "G00"                   # 지침 없음: 한도를 걸지 않는 지침
KINDS = {"SYMBOL_WEIGHT": "종목당 비중", "TOTAL_STOCK": "총 투자한도", "DAILY_BUY": "일일 매수 한도",
         "ORDER_VALUE": "1회 주문 금액", "OWNERSHIP": "지분율", "PRICE_DEVIATION": "가격 괴리",
         "FLAGGED_BUY": "주의 종목 매수 막기"}
EXTERNAL = ("OWNERSHIP", "PRICE_DEVIATION", "FLAGGED_BUY")
FIELD = {"SYMBOL_WEIGHT": "weight_pct", "TOTAL_STOCK": "total_stock", "DAILY_BUY": "daily_buy",
         "ORDER_VALUE": "order_value", "OWNERSHIP": "ownership_pct", "PRICE_DEVIATION": "price_dev_pct",
         "FLAGGED_BUY": "block_flagged"}
UNIT = {"SYMBOL_WEIGHT": "%", "TOTAL_STOCK": "원", "DAILY_BUY": "원", "ORDER_VALUE": "원", "OWNERSHIP": "%",
        "PRICE_DEVIATION": "%", "FLAGGED_BUY": ""}
GUIDE_ID_RE = re.compile(r"^G[0-9]{2}$")
VALUE_MAX = Decimal("1e16")
NONE_WORDS = ("", "none", "없음", "off", "끔")


class LimitError(OpsError):
    pass


@dataclass(frozen=True)
class Guide:
    """계좌에 그날 적용되는 한도. None(또는 False)은 한도 없음. 기본값은 기본 지침(G01)과 같아요."""
    weight_pct: Decimal | None = DEFAULT_WEIGHT_LIMIT
    total_stock: int | None = None
    daily_buy: int | None = None
    order_value: int | None = None
    ownership_pct: Decimal | None = None
    price_dev_pct: Decimal | None = None
    block_flagged: bool = False
    guide_id: str | None = None
    name: str = ""

    def value(self, kind: str):
        return getattr(self, FIELD[kind])

    @property
    def active(self) -> bool:
        """한도를 거는 지침인지 (지침 없음 G00이 아닌지)."""
        return self.guide_id not in (None, NONE_GUIDE)


NO_GUIDE = Guide(weight_pct=None, guide_id=NONE_GUIDE, name="지침 없음")


@dataclass(frozen=True)
class LimitRow:
    """지침의 한 종류에 그날 적용되는 행. 행이 없으면 `effective_from`이 None(한도 없음)."""
    kind: str
    value: Decimal | int | bool | None
    effective_from: dt.date | None
    reason: str | None
    set_by: str | None

    @property
    def name(self) -> str:
        return KINDS[self.kind]


def fmt(kind: str, value) -> str:
    if value is None or value is False:
        return "끔" if kind == "FLAGGED_BUY" else "한도 없음"
    if kind == "FLAGGED_BUY":
        return "켬"
    return f"{value}%" if UNIT[kind] == "%" else f"{int(value):,}원"


def _pct(v: Decimal) -> Decimal:
    """30.00 → 30, 25.50 → 25.5 (지수 표기 없이)."""
    v = v.normalize()
    return v.quantize(Decimal(1)) if v == v.to_integral_value() else v


def _typed(kind: str, value):
    if value is None:
        return None
    if kind == "FLAGGED_BUY":
        return True
    return _pct(Decimal(value)) if UNIT[kind] == "%" else int(value)


def parse_value(kind: str, text) -> Decimal | int | bool | None:
    """화면·명령에서 받은 한도. 빈 값·'none'·'없음'은 한도 없음. 금액의 쉼표는 빼요. 주의 종목은 on/off."""
    if kind not in KINDS:
        raise LimitError(f"한도 종류는 {', '.join(KINDS)} 가운데 하나예요: {kind}")
    if text is None or str(text).strip().lower() in NONE_WORDS:
        return None
    raw = str(text).replace(",", "").replace("%", "").replace("원", "").strip()
    if kind == "FLAGGED_BUY":
        if raw.lower() in ("on", "켬", "1", "true", "y"):
            return True
        raise LimitError(f"주의 종목 매수 막기는 on 또는 off예요: {text}")
    try:
        v = Decimal(raw)
    except InvalidOperation:
        raise LimitError(f"{KINDS[kind]} 한도는 숫자예요: {text}") from None
    if not v.is_finite() or v <= 0 or v >= VALUE_MAX:
        raise LimitError(f"{KINDS[kind]} 한도는 0보다 커야 해요: {text}")
    if UNIT[kind] == "%":
        if v > 100 or v != v.quantize(Decimal("0.01")):
            raise LimitError(f"{KINDS[kind]}는 0.01% 단위로 100% 이하예요: {text}")
        return _pct(v)
    if v != v.to_integral_value():
        raise LimitError(f"{KINDS[kind]} 한도는 원 단위예요: {text}")
    return int(v)


def _stored(kind: str, value) -> Decimal | int | None:
    """DB에 넣는 값: 켬은 1."""
    if value is None:
        return None
    return 1 if kind == "FLAGGED_BUY" else value


# ---------- 읽기 ----------

def guides(conn) -> list[tuple]:
    """지침마다 (ID, 이름, 설명, 만든 사람, 만든 시각)."""
    return conn.execute("select guide_id, name, description, created_by, created_at from investment_guides"
                        " order by guide_id").fetchall()


def rows_on(conn, guide_id: str, day: dt.date) -> list[LimitRow]:
    """지침의 종류마다 `day`에 적용되는 한도 (KINDS 순서). 행이 없는 종류는 한도 없음."""
    found = {k: LimitRow(k, _typed(k, v), since, why, by) for k, v, since, why, by in conn.execute(
        "select distinct on (limit_kind) limit_kind, limit_value, effective_from, reason, set_by"
        " from guide_limits where guide_id = %s and effective_from <= %s"
        " order by limit_kind, effective_from desc, id desc", (guide_id, day))}
    return [found.get(k) or LimitRow(k, None, None, None, None) for k in KINDS]


def history(conn, guide_id: str) -> list[tuple]:
    """지침의 한도 변경, 늦은 것부터: (종류, 한도, 적용 시작일, 사유, 정한 사람, 기록 시각)."""
    return [(k, _typed(k, v), *rest) for k, v, *rest in conn.execute(
        "select limit_kind, limit_value, effective_from, reason, set_by, created_at from guide_limits"
        " where guide_id = %s order by effective_from desc, id desc", (guide_id,))]


def assigned_on(conn, account_id: str, day: dt.date) -> tuple[str, dt.date | None]:
    """계좌에 `day`에 매핑된 지침 ID와 그 매핑의 적용 시작일. 그날 매핑이 없으면(개설 전) (G00, None)."""
    row = conn.execute("select guide_id, effective_from from account_guides where account_id = %s"
                       " and effective_from <= %s order by effective_from desc, id desc limit 1",
                       (account_id, day)).fetchone()
    return (row[0], row[1]) if row else (NONE_GUIDE, None)


def guide_on(conn, account_id: str, day: dt.date) -> Guide:
    """계좌에 `day`에 적용되는 지침의 한도. 지침 없음(G00)이면 NO_GUIDE."""
    gid, _ = assigned_on(conn, account_id, day)
    if gid == NONE_GUIDE:
        return NO_GUIDE
    name = conn.execute("select name from investment_guides where guide_id = %s", (gid,)).fetchone()[0]
    vals = {FIELD[r.kind]: (bool(r.value) if r.kind == "FLAGGED_BUY" else r.value)
            for r in rows_on(conn, gid, day)}
    return Guide(**vals, guide_id=gid, name=name)


def accounts_of(conn, guide_id: str, day: dt.date) -> list[tuple]:
    """`day`에 이 지침이 매핑된 계좌: (계좌, 별칭, 적용 시작일, 사유, 정한 사람)."""
    return conn.execute(
        "select account_id, alias, effective_from, reason, set_by from ("
        " select distinct on (g.account_id) g.account_id, t.alias, g.guide_id, g.effective_from, g.reason, g.set_by"
        " from account_guides g join trading_accounts t using (account_id) where g.effective_from <= %s"
        " order by g.account_id, g.effective_from desc, g.id desc) m where guide_id = %s order by account_id",
        (day, guide_id)).fetchall()


def assignments(conn, account_id: str) -> list[tuple]:
    """계좌의 매핑 이력, 늦은 것부터: (지침 ID, 지침 이름, 적용 시작일, 사유, 정한 사람, 기록 시각)."""
    return conn.execute(
        "select g.guide_id, i.name, g.effective_from, g.reason, g.set_by, g.created_at"
        " from account_guides g join investment_guides i using (guide_id) where g.account_id = %s"
        " order by g.effective_from desc, g.id desc", (account_id,)).fetchall()


# ---------- 쓰기 ----------

def _admin(conn, account_id: str | None, today: dt.date) -> str:
    """결재 사용자가 있으면 권한 관리 권한(계좌를 주면 그 계좌, 없으면 모든 계좌)이 있어야 해요."""
    from . import approval
    by = approval.actor()
    if approval.has_users(conn):
        approval.require(conn, by, "RIGHTS_ADMIN", account_id, today)
    return by


def _reason(reason: str | None, what: str) -> str:
    reason = (reason or "").strip()
    if not reason:
        raise LimitError(f"{what} 사유를 적어 주세요.")
    return reason


def add_guide(conn, guide_id: str, name: str, today: dt.date, description: str | None = None) -> None:
    """지침을 만들어요. 한도는 `set_limit`으로 종류마다 넣어요."""
    if not GUIDE_ID_RE.match(guide_id or ""):
        raise LimitError(f"지침 ID는 G와 숫자 2자리예요 (예: G02). 받은 값: {guide_id}")
    if guide_id == NONE_GUIDE:
        raise LimitError(f"{NONE_GUIDE}는 '지침 없음' 자리예요. 다른 번호를 써 주세요.")
    name = " ".join((name or "").split())
    if not name or len(name) > 50:
        raise LimitError("지침 이름은 1~50자예요.")
    with conn.transaction():
        conn.execute("select pg_advisory_xact_lock(hashtext('ministp.guides'))")
        by = _admin(conn, None, today)
        if conn.execute("select 1 from investment_guides where guide_id = %s", (guide_id,)).fetchone():
            raise LimitError(f"이미 있는 지침이에요: {guide_id}")
        conn.execute("insert into investment_guides (guide_id, name, description, created_by) values (%s, %s, %s, %s)",
                     (guide_id, name, (description or "").strip() or None, by))
        audit.record(conn, "GUIDE_ADD", target=guide_id, detail={"name": name, "description": description})


def set_limit(conn, guide_id: str, kind: str, value, effective_from: dt.date, reason: str,
              today: dt.date) -> LimitRow:
    """지침의 한도 한 종류를 바꿔요(새 행). `value`가 None이면 그날부터 한도 없음. 지금과 같은 값이나 지금 행보다
    이른 적용 시작일은 받지 않아요. 이 지침이 매핑된 모든 계좌에 걸려서, 모든 계좌의 권한 관리자만 바꿔요."""
    if guide_id == NONE_GUIDE:
        raise LimitError(f"{NONE_GUIDE}는 지침 없음이라 한도를 넣지 않아요. 한도가 필요하면 지침을 만들어 매핑해 주세요.")
    value = parse_value(kind, None if value is None else str(value) if not isinstance(value, bool)
                        else ("on" if value else None))
    reason = _reason(reason, "한도를 바꾸는")
    with conn.transaction():
        conn.execute("select pg_advisory_xact_lock(hashtext('ministp.guides'))")
        by = _admin(conn, None, today)
        if conn.execute("select 1 from investment_guides where guide_id = %s", (guide_id,)).fetchone() is None:
            raise LimitError(f"없는 지침이에요: {guide_id}. guide list로 확인해 주세요.")
        last = conn.execute("select limit_value, effective_from from guide_limits"
                            " where guide_id = %s and limit_kind = %s order by effective_from desc, id desc limit 1",
                            (guide_id, kind)).fetchone()
        current = _typed(kind, last[0]) if last else None
        if value == current:
            raise LimitError(f"{guide_id}의 {KINDS[kind]}는 이미 {fmt(kind, value)}예요.")
        if last and effective_from < last[1]:
            raise LimitError(f"적용 시작일이 지금 한도의 시작일({last[1]})보다 빨라요.")
        conn.execute("insert into guide_limits (guide_id, limit_kind, limit_value, effective_from, reason, set_by)"
                     " values (%s, %s, %s, %s, %s, %s)",
                     (guide_id, kind, _stored(kind, value), effective_from, reason, by))
        audit.record(conn, "LIMIT_SET", target=f"{guide_id}:{kind}",
                     detail={"kind": kind, "before": None if current is None else str(current),
                             "after": None if value is None else str(value),
                             "effective_from": effective_from, "reason": reason})
    return LimitRow(kind, value, effective_from, reason, by)


def assign(conn, account_id: str, guide_id: str | None, effective_from: dt.date, reason: str,
           today: dt.date) -> None:
    """계좌를 지침에 매핑해요(새 행). `guide_id`가 None·'none'·'없음'이면 G00(그날부터 지침 없음)."""
    if guide_id is None or guide_id.strip().lower() in NONE_WORDS:
        guide_id = NONE_GUIDE
    reason = _reason(reason, "지침을 바꾸는")
    if conn.execute("select 1 from trading_accounts where account_id = %s", (account_id,)).fetchone() is None:
        raise LimitError(f"등록되지 않은 계좌예요: {account_id}. account list로 확인해 주세요.")
    with conn.transaction():
        conn.execute("select pg_advisory_xact_lock(hashtext('ministp.guides'))")
        by = _admin(conn, account_id, today)
        if conn.execute("select 1 from investment_guides where guide_id = %s", (guide_id,)).fetchone() is None:
            raise LimitError(f"없는 지침이에요: {guide_id}. guide list로 확인해 주세요.")
        last = conn.execute("select guide_id, effective_from from account_guides where account_id = %s"
                            " order by effective_from desc, id desc limit 1", (account_id,)).fetchone()
        if last and last[0] == guide_id:
            raise LimitError(f"{account_id}는 이미 {guide_id}{' (지침 없음)' if guide_id == NONE_GUIDE else ''}이에요.")
        if last and effective_from < last[1]:
            raise LimitError(f"적용 시작일이 지금 매핑의 시작일({last[1]})보다 빨라요.")
        conn.execute("insert into account_guides (account_id, guide_id, effective_from, reason, set_by)"
                     " values (%s, %s, %s, %s, %s)", (account_id, guide_id, effective_from, reason, by))
        audit.record(conn, "GUIDE_ASSIGN", account_id=account_id, target=account_id,
                     detail={"before": last[0] if last else None, "after": guide_id,
                             "effective_from": effective_from, "reason": reason})


# ---------- 시장 데이터 (외부 한도) ----------

@dataclass(frozen=True)
class MarketFacts:
    """종목 마스터(R-95)에서 읽은 그날의 종목 사실."""
    listed_shares: int          # 상장주식수 (마스터는 천 주 단위)
    flags: tuple[str, ...]      # 거래정지, 정리매매, 관리종목, 투자경고, 투자위험 (투자주의는 막지 않아요)


WARNING_TEXT = {"02": "투자경고", "03": "투자위험"}


def market_facts(conn, symbols, day: dt.date) -> dict[str, MarketFacts]:
    """종목마다 `day`까지 마지막 마스터 행. 마스터에 없는 종목은 빠져요."""
    symbols = sorted(set(symbols))
    if not symbols:
        return {}
    out = {}
    for sym, shares_k, halted, liquidation, managed, warning in conn.execute(
            "select distinct on (symbol) symbol, listed_shares_k, halted, liquidation, managed, warning"
            " from instrument_master where symbol = any(%s) and valid_from <= %s and listed"
            " order by symbol, valid_from desc, master_id desc", (symbols, day)):
        flags = tuple(t for t, on in (("거래정지", halted), ("정리매매", liquidation), ("관리종목", managed))
                      if on) + ((WARNING_TEXT[warning],) if warning in WARNING_TEXT else ())
        out[sym] = MarketFacts(shares_k * 1000, flags)
    return out


def company_held(conn, account_id: str) -> dict[str, int]:
    """같은 법인의 다른 계좌가 가진 종목별 수량 (지분율은 법인 단위로 봐요)."""
    return dict(conn.execute(
        "select p.symbol, sum(p.qty_delta) from position_ledger p join trading_accounts t using (account_id)"
        " where t.company_id = (select company_id from trading_accounts where account_id = %s)"
        " and p.account_id <> %s group by p.symbol having sum(p.qty_delta) <> 0", (account_id, account_id)))
