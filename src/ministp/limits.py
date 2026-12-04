"""투자 지침 (spec D9 더할 것 2, R-107): 한도 종류와 지침을 따로 만들고 지침을 계좌에 매핑해요. 검증은 계좌의 그날
지침을 읽어요.

- 한도 종류(`limit_kinds`)는 사용자가 만들고 고쳐요. 종류마다 프로그램이 아는 계산 방식(`MEASURES`) 하나를 고르고,
  위반 기준(법규·거래소·내규의 선)을 적어 두면 한도와의 차이(GAP)가 보여요. 한도를 얼마나 아래에 둘지는 사용자가
  정해요. 종류는 고치되 지우지 않고(지침의 한도 행이 가리켜요), 코드와 계산 방식은 바꾸지 않아요. 끈 종류는 지침에
  넣은 값도 검증에서 빠져요.
- 지침(`investment_guides`)은 이름 붙은 한도 묶음이에요(예: G01 기본 지침). 한도는 지침마다 종류별로 적용시작일과
  함께 쌓여요(`guide_limits`). 행이 없거나 값을 비운 종류는 한도 없음이에요. 같은 계산 방식의 종류가 여럿이면 가장
  엄한 값을 걸어요.
- 계좌는 늘 지침 하나에 매핑돼요(`account_guides`, 적용시작일이 있는 이력). "지침 없음"도 지침 G00이라 매핑의 지침
  ID가 비지 않아요. G00에 매핑된 계좌는 지침 한도를 걸지 않아요(예: 단일종목 투자 계좌). 새 계좌는 G00으로 시작해요.
  G00에는 한도를 넣지 않아요.
- 지침·한도·매핑은 고치지 않고 바꿀 때마다 한 행씩 더해요(수정·삭제 금지).

계산 방식은 둘로 나뉘어요.
- 내부(우리 돈을 얼마나 쓰나): 종목 비중(%), 투자 합계(원), 하루 매수(원), 주문 한 줄 금액(원).
- 외부(이 주문이 시장에서 얼마나 큰가): 지분율(%, 법인 전체 보유 + 미체결·앞 줄 매수 + 이 줄 ÷ 상장주식수,
  주식만), 가격 괴리(%, 지정가와 현재가의 차이), 주의 종목(거래정지·정리매매·관리종목·투자경고·투자위험 매수 막기),
  거래량 비율(%, 오늘 같은 방향 체결 + 미체결·앞 줄 + 이 줄 수량 ÷ 전일 거래량, 매수·매도 모두, v2.17).
  상장주식수, 종목 상태, 전일 거래량은 종목 마스터(R-95)에서 읽어요.

한도 종류·지침을 만들고 바꾸는 일은 모든 계좌의 권한 관리자가, 계좌에 매핑하는 일은 그 계좌의 권한 관리자가 해요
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
# 프로그램이 계산하는 방식 (공통코드 LIMIT_MEASURE). 이름은 공통코드에서 고칠 수 있고, 여기 이름은 기본값이에요.
MEASURES = {"SYMBOL_WEIGHT": "종목 비중", "TOTAL_STOCK": "투자 합계", "DAILY_BUY": "하루 매수",
            "ORDER_VALUE": "주문 한 줄 금액", "OWNERSHIP": "지분율", "PRICE_DEVIATION": "가격 괴리",
            "FLAGGED_BUY": "주의 종목", "VOLUME_SHARE": "거래량 비율"}
EXTERNAL = ("OWNERSHIP", "PRICE_DEVIATION", "FLAGGED_BUY", "VOLUME_SHARE")
FIELD = {"SYMBOL_WEIGHT": "weight_pct", "TOTAL_STOCK": "total_stock", "DAILY_BUY": "daily_buy",
         "ORDER_VALUE": "order_value", "OWNERSHIP": "ownership_pct", "PRICE_DEVIATION": "price_dev_pct",
         "FLAGGED_BUY": "block_flagged", "VOLUME_SHARE": "volume_pct"}
UNIT = {"SYMBOL_WEIGHT": "%", "TOTAL_STOCK": "원", "DAILY_BUY": "원", "ORDER_VALUE": "원", "OWNERSHIP": "%",
        "PRICE_DEVIATION": "%", "FLAGGED_BUY": "", "VOLUME_SHARE": "%"}
GUIDE_ID_RE = re.compile(r"^G[0-9]{2}$")
KIND_CODE_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,29}$")
VALUE_MAX = Decimal("1e16")
NONE_WORDS = ("", "none", "없음", "off", "끔")
_UNSET = object()


class LimitError(OpsError):
    pass


@dataclass(frozen=True)
class Guide:
    """계좌에 그날 적용되는 한도 (계산 방식마다 가장 엄한 값). None(또는 False)은 한도 없음. 기본값은 기본
    지침(G01)과 같아요."""
    weight_pct: Decimal | None = DEFAULT_WEIGHT_LIMIT
    total_stock: int | None = None
    daily_buy: int | None = None
    order_value: int | None = None
    ownership_pct: Decimal | None = None
    price_dev_pct: Decimal | None = None
    block_flagged: bool = False
    volume_pct: Decimal | None = None
    guide_id: str | None = None
    name: str = ""

    def value(self, measure: str):
        return getattr(self, FIELD[measure])

    @property
    def active(self) -> bool:
        """한도를 거는 지침인지 (지침 없음 G00이 아닌지)."""
        return self.guide_id not in (None, NONE_GUIDE)


NO_GUIDE = Guide(weight_pct=None, guide_id=NONE_GUIDE, name="지침 없음")


def scope(measure: str) -> str:
    return "외부" if measure in EXTERNAL else "내부"


@dataclass(frozen=True)
class Kind:
    """한도 종류 한 행."""
    code: str
    name: str
    measure: str
    breach: Decimal | int | None       # 위반 기준 (한도와 같은 단위), None이면 없음
    breach_basis: str | None
    in_use: bool
    sort_order: int
    description: str

    @property
    def scope(self) -> str:
        return scope(self.measure)


@dataclass(frozen=True)
class LimitRow:
    """지침의 한 종류에 그날 적용되는 행. 행이 없으면 `effective_from`이 None(한도 없음)."""
    kind: str
    name: str
    measure: str
    value: Decimal | int | bool | None
    effective_from: dt.date | None
    reason: str | None
    set_by: str | None
    breach: Decimal | int | None = None

    @property
    def gap(self) -> Decimal | int | None:
        """위반 기준 − 한도: 한도와 위반 기준을 모두 정했을 때만."""
        if self.measure == "FLAGGED_BUY" or self.value is None or self.breach is None:
            return None
        return _clean(self.measure, self.breach - self.value)


def fmt(measure: str, value) -> str:
    if value is None or value is False:
        return "끔" if measure == "FLAGGED_BUY" else "한도 없음"
    if measure == "FLAGGED_BUY":
        return "켬"
    return f"{value}%" if UNIT[measure] == "%" else f"{int(value):,}원"


def fmt_gap(measure: str, gap) -> str:
    """GAP: 비율은 %p, 금액은 원."""
    if gap is None:
        return ""
    return f"{gap}%p" if UNIT[measure] == "%" else f"{int(gap):,}원"


def _pct(v: Decimal) -> Decimal:
    """30.00 → 30, 25.50 → 25.5 (지수 표기 없이)."""
    v = v.normalize()
    return v.quantize(Decimal(1)) if v == v.to_integral_value() else v


def _clean(measure: str, v):
    return _pct(Decimal(v)) if UNIT[measure] == "%" else int(v)


def _typed(measure: str, value):
    if value is None:
        return None
    if measure == "FLAGGED_BUY":
        return True
    return _clean(measure, value)


def parse_value(measure: str, text, label: str | None = None) -> Decimal | int | bool | None:
    """화면·명령에서 받은 한도(또는 위반 기준). 빈 값·'none'·'없음'은 없음. 금액의 쉼표는 빼요. 주의 종목은 on/off."""
    if measure not in MEASURES:
        raise LimitError(f"계산 방식은 {', '.join(MEASURES)} 가운데 하나예요: {measure}")
    label = label or MEASURES[measure]
    if text is None or str(text).strip().lower() in NONE_WORDS:
        return None
    raw = str(text).replace(",", "").replace("%", "").replace("원", "").strip()
    if measure == "FLAGGED_BUY":
        if raw.lower() in ("on", "켬", "1", "true", "y"):
            return True
        raise LimitError(f"{label}은 on 또는 off예요: {text}")
    try:
        v = Decimal(raw)
    except InvalidOperation:
        raise LimitError(f"{label} 값은 숫자예요: {text}") from None
    if not v.is_finite() or v <= 0 or v >= VALUE_MAX:
        raise LimitError(f"{label} 값은 0보다 커야 해요: {text}")
    if UNIT[measure] == "%":
        if v > 100 or v != v.quantize(Decimal("0.01")):
            raise LimitError(f"{label}는 0.01% 단위로 100% 이하예요: {text}")
        return _pct(v)
    if v != v.to_integral_value():
        raise LimitError(f"{label} 값은 원 단위예요: {text}")
    return int(v)


def _stored(measure: str, value) -> Decimal | int | None:
    """DB에 넣는 값: 켬은 1."""
    if value is None:
        return None
    return 1 if measure == "FLAGGED_BUY" else value


# ---------- 읽기 ----------

_KIND_COLS = "kind_code, name, measure, breach_value, breach_basis, in_use, sort_order, description"


def _kind_row(r) -> Kind:
    code, name, measure, breach, basis, in_use, order, desc = r
    return Kind(code, name, measure, _typed(measure, breach), basis, in_use, order, desc)


def kinds(conn, in_use_only: bool = False) -> list[Kind]:
    """한도 종류, 순서대로."""
    return [_kind_row(r) for r in conn.execute(
        f"select {_KIND_COLS} from limit_kinds" + (" where in_use" if in_use_only else "")
        + " order by sort_order, kind_code")]


def kind(conn, code: str) -> Kind:
    row = conn.execute(f"select {_KIND_COLS} from limit_kinds where kind_code = %s", (code,)).fetchone()
    if row is None:
        raise LimitError(f"없는 한도 종류예요: {code}. guide kinds로 확인해 주세요.")
    return _kind_row(row)


def guides(conn) -> list[tuple]:
    """지침마다 (ID, 이름, 설명, 만든 사람, 만든 시각)."""
    return conn.execute("select guide_id, name, description, created_by, created_at from investment_guides"
                        " order by guide_id").fetchall()


def rows_on(conn, guide_id: str, day: dt.date) -> list[LimitRow]:
    """지침의 사용 중인 종류마다 `day`에 적용되는 한도 (종류 순서). 행이 없는 종류는 한도 없음."""
    found = {k: (v, since, why, by) for k, v, since, why, by in conn.execute(
        "select distinct on (limit_kind) limit_kind, limit_value, effective_from, reason, set_by"
        " from guide_limits where guide_id = %s and effective_from <= %s"
        " order by limit_kind, effective_from desc, id desc", (guide_id, day))}
    out = []
    for k in kinds(conn, in_use_only=True):
        v, since, why, by = found.get(k.code, (None, None, None, None))
        out.append(LimitRow(k.code, k.name, k.measure, _typed(k.measure, v), since, why, by, k.breach))
    return out


def history(conn, guide_id: str) -> list[tuple]:
    """지침의 한도 변경, 늦은 것부터: (종류, 종류 이름, 계산 방식, 한도, 적용 시작일, 사유, 정한 사람, 기록 시각)."""
    return [(k, name, m, _typed(m, v), *rest) for k, name, m, v, *rest in conn.execute(
        "select g.limit_kind, k.name, k.measure, g.limit_value, g.effective_from, g.reason, g.set_by, g.created_at"
        " from guide_limits g join limit_kinds k on k.kind_code = g.limit_kind"
        " where g.guide_id = %s order by g.effective_from desc, g.id desc", (guide_id,))]


def assigned_on(conn, account_id: str, day: dt.date) -> tuple[str, dt.date | None]:
    """계좌에 `day`에 매핑된 지침 ID와 그 매핑의 적용 시작일. 그날 매핑이 없으면(개설 전) (G00, None)."""
    row = conn.execute("select guide_id, effective_from from account_guides where account_id = %s"
                       " and effective_from <= %s order by effective_from desc, id desc limit 1",
                       (account_id, day)).fetchone()
    return (row[0], row[1]) if row else (NONE_GUIDE, None)


def strictest(rows: list[LimitRow]) -> dict[str, LimitRow]:
    """계산 방식마다 실제로 거는 행: 가장 작은 값 (주의 종목은 켠 행). 값을 정한 행만."""
    out: dict[str, LimitRow] = {}
    for r in rows:
        if r.value is None:
            continue
        cur = out.get(r.measure)
        if cur is None or (r.measure != "FLAGGED_BUY" and r.value < cur.value):
            out[r.measure] = r
    return out


def guide_on(conn, account_id: str, day: dt.date) -> Guide:
    """계좌에 `day`에 적용되는 지침의 한도. 지침 없음(G00)이면 NO_GUIDE."""
    gid, _ = assigned_on(conn, account_id, day)
    return guide_of(conn, gid, day)


def guide_of(conn, gid: str, day: dt.date) -> Guide:
    """지침 하나가 `day`에 거는 한도 (계좌 지침, 장부 지침 R-120 '7번' 모두). G00이면 NO_GUIDE."""
    if gid == NONE_GUIDE:
        return NO_GUIDE
    name = conn.execute("select name from investment_guides where guide_id = %s", (gid,)).fetchone()[0]
    vals = {FIELD[m]: None for m in MEASURES}
    vals["block_flagged"] = False
    for m, r in strictest(rows_on(conn, gid, day)).items():
        vals[FIELD[m]] = r.value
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


def guides_using(conn, code: str, day: dt.date) -> list[str]:
    """`day`에 이 종류에 값을 넣어 둔 지침."""
    return [g for g, v in conn.execute(
        "select guide_id, limit_value from (select distinct on (guide_id) guide_id, limit_value from guide_limits"
        " where limit_kind = %s and effective_from <= %s order by guide_id, effective_from desc, id desc) m"
        " order by guide_id", (code, day)) if v is not None]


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


def _lock(conn) -> None:
    conn.execute("select pg_advisory_xact_lock(hashtext('ministp.guides'))")


def _breach(measure: str, text, name: str):
    if measure == "FLAGGED_BUY" and text is not None and str(text).strip().lower() not in NONE_WORDS:
        raise LimitError("주의 종목은 켬·끔이라 위반 기준을 두지 않아요.")
    return parse_value(measure, text, f"{name} 위반 기준")


def _above_breach(conn, code: str, breach) -> list[str]:
    """위반 기준보다 큰 값을 지금(또는 앞으로) 넣어 둔 지침: 지침마다 마지막 행으로 봐요."""
    if breach is None:
        return []
    return [f"{g} {v}" for g, v in conn.execute(
        "select guide_id, limit_value from (select distinct on (guide_id) guide_id, limit_value from guide_limits"
        " where limit_kind = %s order by guide_id, effective_from desc, id desc) m"
        " where limit_value > %s order by guide_id", (code, breach))]


def add_kind(conn, code: str, name: str, measure: str, today: dt.date, breach=None, breach_basis: str | None = None,
             description: str | None = None, sort_order: int | None = None) -> Kind:
    """한도 종류를 만들어요. 계산 방식은 프로그램이 아는 것 가운데 하나이고 나중에 바꾸지 않아요."""
    code = (code or "").strip().upper()
    if not KIND_CODE_RE.match(code):
        raise LimitError(f"한도 종류 코드는 영문 대문자로 시작하는 2~30자(대문자·숫자·_)예요: {code}")
    if measure not in MEASURES:
        raise LimitError(f"계산 방식은 {', '.join(MEASURES)} 가운데 하나예요: {measure}")
    name = " ".join((name or "").split())
    if not name or len(name) > 30:
        raise LimitError("한도 종류 이름은 1~30자예요.")
    breach = _breach(measure, breach, name)
    if sort_order is not None and sort_order <= 0:
        raise LimitError("순서는 1 이상이에요.")
    with conn.transaction():
        _lock(conn)
        by = _admin(conn, None, today)
        if conn.execute("select 1 from limit_kinds where kind_code = %s", (code,)).fetchone():
            raise LimitError(f"이미 있는 한도 종류예요: {code}")
        if sort_order is None:
            sort_order = conn.execute("select coalesce(max(sort_order), 0) + 1 from limit_kinds").fetchone()[0]
        basis = (breach_basis or "").strip() or None
        conn.execute("insert into limit_kinds (kind_code, name, measure, breach_value, breach_basis, sort_order,"
                     " description, created_by) values (%s, %s, %s, %s, %s, %s, %s, %s)",
                     (code, name, measure, breach, basis, sort_order, (description or "").strip(), by))
        audit.record(conn, "LIMIT_KIND_ADD", target=code,
                     detail={"name": name, "measure": measure, "breach": None if breach is None else str(breach),
                             "breach_basis": basis})
    return kind(conn, code)


def set_kind(conn, code: str, today: dt.date, *, name: str | None = None, breach=_UNSET,
             breach_basis: str | None = None, in_use: bool | None = None, sort_order: int | None = None,
             description: str | None = None) -> Kind:
    """한도 종류의 이름·위반 기준·근거·사용·순서·설명을 바꿔요. `breach`에 None·'none'을 주면 위반 기준을 지워요.
    지침에 넣어 둔 한도보다 낮은 위반 기준은 받지 않아요 (그 지침의 한도를 먼저 내려 주세요)."""
    with conn.transaction():
        _lock(conn)
        _admin(conn, None, today)
        before = kind(conn, code)
        after = {}
        if name is not None:
            name = " ".join(name.split())
            if not name or len(name) > 30:
                raise LimitError("한도 종류 이름은 1~30자예요.")
            after["name"] = name
        if breach is not _UNSET:
            after["breach"] = _breach(before.measure, breach, name or before.name)
        if breach_basis is not None:
            after["breach_basis"] = breach_basis.strip() or None
        if in_use is not None:
            after["in_use"] = in_use
        if sort_order is not None:
            if sort_order <= 0:
                raise LimitError("순서는 1 이상이에요.")
            after["sort_order"] = sort_order
        if description is not None:
            after["description"] = description.strip()
        changed = {k: [getattr(before, k), v] for k, v in after.items() if getattr(before, k) != v}
        if not changed:
            raise LimitError("바뀐 값이 없어요.")
        if "breach" in changed:
            over = _above_breach(conn, code, changed["breach"][1])
            if over:
                raise LimitError(f"위반 기준이 지침에 넣어 둔 한도보다 낮아요 ({', '.join(over)}). 그 한도를 먼저 내려 주세요.")
        new = {**before.__dict__, **after}
        conn.execute("update limit_kinds set name = %s, breach_value = %s, breach_basis = %s, in_use = %s,"
                     " sort_order = %s, description = %s where kind_code = %s",
                     (new["name"], new["breach"], new["breach_basis"], new["in_use"], new["sort_order"],
                      new["description"], code))
        audit.record(conn, "LIMIT_KIND_SET", target=code,
                     detail={k: [None if b is None else str(b) if isinstance(b, Decimal) else b,
                                 None if a is None else str(a) if isinstance(a, Decimal) else a]
                             for k, (b, a) in changed.items()})
    return kind(conn, code)


def add_guide(conn, guide_id: str | None, name: str, today: dt.date, description: str | None = None) -> str:
    """지침을 만들어요. 한도는 `set_limit`으로 종류마다 넣어요. `guide_id` None이면 다음 순번(G01부터, 12/4)."""
    if guide_id is None:
        with conn.transaction():
            from .terms import next_id
            _lock(conn)
            return add_guide(conn, next_id(conn, "guide"), name, today, description)
    if not GUIDE_ID_RE.match(guide_id or ""):
        raise LimitError(f"지침 ID는 G와 숫자 2자리예요 (예: G02). 받은 값: {guide_id}")
    if guide_id == NONE_GUIDE:
        raise LimitError(f"{NONE_GUIDE}는 '지침 없음' 자리예요. 다른 번호를 써 주세요.")
    name = " ".join((name or "").split())
    if not name or len(name) > 50:
        raise LimitError("지침 이름은 1~50자예요.")
    with conn.transaction():
        _lock(conn)
        by = _admin(conn, None, today)
        if conn.execute("select 1 from investment_guides where guide_id = %s", (guide_id,)).fetchone():
            raise LimitError(f"이미 있는 지침이에요: {guide_id}")
        conn.execute("insert into investment_guides (guide_id, name, description, created_by) values (%s, %s, %s, %s)",
                     (guide_id, name, (description or "").strip() or None, by))
        audit.record(conn, "GUIDE_ADD", target=guide_id, detail={"name": name, "description": description})
    return guide_id


def set_limit(conn, guide_id: str, kind_code: str, value, effective_from: dt.date, reason: str,
              today: dt.date) -> LimitRow:
    """지침의 한도 한 종류를 바꿔요(새 행). `value`가 None이면 그날부터 한도 없음. 지금과 같은 값, 지금 행보다
    이른 적용 시작일, 종류의 위반 기준보다 큰 값은 받지 않아요. 이 지침이 매핑된 모든 계좌에 걸려서, 모든 계좌의
    권한 관리자만 바꿔요."""
    if guide_id == NONE_GUIDE:
        raise LimitError(f"{NONE_GUIDE}는 지침 없음이라 한도를 넣지 않아요. 한도가 필요하면 지침을 만들어 매핑해 주세요.")
    k = kind(conn, kind_code)
    if not k.in_use:
        raise LimitError(f"사용하지 않는 한도 종류예요: {k.code} {k.name}. 종류를 켜고 넣어 주세요.")
    value = parse_value(k.measure, None if value is None else str(value) if not isinstance(value, bool)
                        else ("on" if value else None), k.name)
    if value is not None and k.breach is not None and value > k.breach:
        raise LimitError(f"{k.name} 한도 {fmt(k.measure, value)}가 위반 기준 {fmt(k.measure, k.breach)}보다 커요."
                         " 위반 기준 아래로 여유(GAP)를 두고 넣어 주세요.")
    reason = _reason(reason, "한도를 바꾸는")
    with conn.transaction():
        _lock(conn)
        by = _admin(conn, None, today)
        if conn.execute("select 1 from investment_guides where guide_id = %s", (guide_id,)).fetchone() is None:
            raise LimitError(f"없는 지침이에요: {guide_id}. guide list로 확인해 주세요.")
        last = conn.execute("select limit_value, effective_from from guide_limits"
                            " where guide_id = %s and limit_kind = %s order by effective_from desc, id desc limit 1",
                            (guide_id, k.code)).fetchone()
        current = _typed(k.measure, last[0]) if last else None
        if value == current:
            raise LimitError(f"{guide_id}의 {k.name}는 이미 {fmt(k.measure, value)}예요.")
        if last and effective_from < last[1]:
            raise LimitError(f"적용 시작일이 지금 한도의 시작일({last[1]})보다 빨라요.")
        conn.execute("insert into guide_limits (guide_id, limit_kind, limit_value, effective_from, reason, set_by)"
                     " values (%s, %s, %s, %s, %s, %s)",
                     (guide_id, k.code, _stored(k.measure, value), effective_from, reason, by))
        audit.record(conn, "LIMIT_SET", target=f"{guide_id}:{k.code}",
                     detail={"kind": k.code, "measure": k.measure,
                             "before": None if current is None else str(current),
                             "after": None if value is None else str(value),
                             "effective_from": effective_from, "reason": reason})
    return LimitRow(k.code, k.name, k.measure, value, effective_from, reason, by, k.breach)


def assign(conn, account_id: str, guide_id: str | None, effective_from: dt.date, reason: str,
           today: dt.date) -> None:
    """계좌를 지침에 매핑해요(새 행). `guide_id`가 None·'none'·'없음'이면 G00(그날부터 지침 없음)."""
    if guide_id is None or guide_id.strip().lower() in NONE_WORDS:
        guide_id = NONE_GUIDE
    reason = _reason(reason, "지침을 바꾸는")
    if conn.execute("select 1 from trading_accounts where account_id = %s", (account_id,)).fetchone() is None:
        raise LimitError(f"등록되지 않은 계좌예요: {account_id}. account list로 확인해 주세요.")
    with conn.transaction():
        _lock(conn)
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
    prev_volume: int | None = None      # 전일 거래량 (그날까지 마지막 마스터 적재의 값, v2.17)
    volume_of: dt.date | None = None    # 그 마스터 적재의 기준일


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
    load = conn.execute("select load_id, base_date from master_loads where base_date <= %s"
                        " order by base_date desc limit 1", (day,)).fetchone()
    if load:
        for sym, vol in conn.execute("select symbol, prev_volume from master_volumes where load_id = %s"
                                     " and symbol = any(%s)", (load[0], symbols)):
            if sym in out:
                out[sym] = MarketFacts(out[sym].listed_shares, out[sym].flags, vol, load[1])
    return out


def company_held(conn, account_id: str) -> dict[str, int]:
    """같은 법인의 다른 계좌가 가진 종목별 수량 (지분율은 법인 단위로 봐요)."""
    return dict(conn.execute(
        "select p.symbol, sum(p.qty_delta) from position_ledger p join trading_accounts t using (account_id)"
        " where t.company_id = (select company_id from trading_accounts where account_id = %s)"
        " and p.account_id <> %s group by p.symbol having sum(p.qty_delta) <> 0", (account_id, account_id)))
