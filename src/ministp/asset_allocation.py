"""목표 자산배분 (스펙 R-122, D10): 자산군 비중을 목표에 맞추는 포트폴리오 층이에요.

장부 배분(R-120, 체결을 장부에 나누는 회계 층)과는 다른 층이에요.

- 자산군과 상세분류는 법인이 정하는 공통코드예요(ASSET_CLASS, ASSET_SUBCLASS). 상세분류 코드는 자산군 코드와
  밑줄로 시작해요(예 BOND_KTB).
- 종목마다 자산군을 적용 시작일과 함께 쌓아요(`instrument_asset_classes`). 정하지 않은 주권은 국내주식·보통주로
  세고(자동), 정하지 않은 ETF는 미분류예요. 미분류 종목이 있으면 리밸런싱 주문안을 만들지 않아요. ETF는 이름으로
  추정한 추천을 보여 주지만, 정하는 것은 사람이에요(거래소 기초자산 분류를 받아 오면 그것으로 바꿔요).
- 예수금은 늘 현금성(CASH)·예수금(CASH_DEPOSIT)이에요.
- 목표는 계좌 단위로, 계좌에 매핑된 투자 지침(R-107)에 둬요. 지침마다 자산군별 목표·하한·상한(%)과 대표 종목을
  한 벌로 쌓아요(`allocation_target_sets`, `allocation_targets`, 목표 합계 100). 지침 없음(G00)에는 넣지 않아요.
- 비중 = 자산군 평가금액 ÷ 총자산(보유 평가 + 결제 후 예수금). 목표까지 금액 = 목표 % × 총자산 − 평가금액.
  현금성은 다른 자산군을 사고판 결과로 맞춰져서 주문안에 넣지 않아요.
- 리밸런싱 주문안: 범위 밖 자산군(또는 전부)의 목표까지 금액을 대표 종목 수량으로 바꿔요(1주 단위로 내림, 매도는
  가진 수량까지). 주문은 결재 요청(바스켓)으로만 나가요. 자동 전송은 없어요.
- 종목 목표 (R-152): 목표 한 벌 안에서 자산군마다 종목별 비중(자산군 안 %, 합계 100)을 둘 수 있어요
  (`allocation_symbol_targets`). 종목 목표가 있는 자산군은 대표 종목 대신 종목마다 주문안을 내요. 종목의 목표 금액 =
  (자산군 목표 금액 − 목표 밖 종목 평가금액) × 종목 비중이에요. 목표에 없는 보유 종목은 팔지 않고 그대로 둬요.
  현금성에는 두지 않아요.

모두 고치지 않고 바꿀 때마다 새 행을 더해요. 정하는 일은 모든 계좌의 권한 관리자가 해요(결재 사용자가 없으면 누구나).
"""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from . import audit
from .ops import OpsError

OVER_BUY = {"NONE": "그대로", "WARN": "경고", "BLOCK": "막음"}
CASH = "CASH"
DEPOSIT = "CASH_DEPOSIT"
STOCK_DEFAULT = ("KR_EQ", "KR_EQ_COMMON")
REIT_DEFAULT = ("ALT", "ALT_REIT")      # R-163: 리츠·인프라 투자회사
SYMBOL_RE = re.compile(r"^[0-9A-Z]{6,12}$")
HUNDRED = Decimal(100)

AUTO = "자동(주권)"
SET = "지정"
UNSET = "미분류"

IN_RANGE, OVER, UNDER, NO_TARGET = "범위 안", "상한 초과", "하한 미달", "목표 없음"


class AssetAllocationError(OpsError):
    pass


# ---------- 자산군 ----------

def class_codes(conn, group: str = "ASSET_CLASS", in_use_only: bool = True) -> list[tuple[str, str]]:
    """(코드, 이름), 공통코드 순서대로."""
    return conn.execute("select code, name from common_codes where group_id = %s"
                        + (" and in_use" if in_use_only else "") + " order by sort_order, code", (group,)).fetchall()


def names(conn) -> dict[str, str]:
    """자산군과 상세분류 코드 → 이름 (사용 중지한 코드 포함)."""
    return {c: n for c, n in conn.execute(
        "select code, name from common_codes where group_id in ('ASSET_CLASS', 'ASSET_SUBCLASS')")}


@dataclass(frozen=True)
class ClassOf:
    symbol: str
    class_code: str | None
    subclass_code: str | None
    method: str                       # 지정 · 자동(주권) · 미분류
    effective_from: dt.date | None = None
    reason: str | None = None
    set_by: str | None = None


def assigned(conn, symbols, day: dt.date) -> dict[str, tuple]:
    """`day`에 적용되는 지정 행: 종목 → (자산군, 상세분류, 적용 시작일, 사유, 정한 사람)."""
    symbols = list(symbols)
    if not symbols:
        return {}
    return {s: rest for s, *rest in conn.execute(
        "select distinct on (symbol) symbol, class_code, subclass_code, effective_from, reason, set_by"
        " from instrument_asset_classes where symbol = any(%s) and effective_from <= %s"
        " order by symbol, effective_from desc, id desc", (symbols, day))}


def classify(conn, items, day: dt.date) -> dict[str, ClassOf]:
    """items: (종목, 자산 유형 'STOCK'·'ETF'·…). 지정 행이 있으면 그것, 없으면 주권은 자동, 나머지는 미분류."""
    items = list(items)
    found = assigned(conn, [s for s, _ in items], day)
    stocks = [s for s, t in items if t == "STOCK" and s not in found]
    reits = {s for (s,) in conn.execute(      # R-163: 리츠·인프라(증권그룹 RT·IF)는 주식이지만 자산군은 대체·리츠
        "select symbol from instrument_master_current_v where symbol = any(%s) and sec_group in ('RT', 'IF')",
        (stocks,))} if stocks else set()
    out = {}
    for symbol, asset_type in items:
        if symbol in found:
            out[symbol] = ClassOf(symbol, *found[symbol][:2], SET, *found[symbol][2:])
        elif symbol in reits:
            out[symbol] = ClassOf(symbol, *REIT_DEFAULT, AUTO)
        elif asset_type == "STOCK":
            out[symbol] = ClassOf(symbol, *STOCK_DEFAULT, AUTO)
        else:
            out[symbol] = ClassOf(symbol, None, None, UNSET)
    return out


# 이름으로 추정하는 추천 (ETF). 거래소 기초자산 분류를 받아 오기 전까지의 도움말이고, 정하는 것은 사람이에요.
_HINTS = (
    (("인버스", "레버리지", "2X", "선물인버스"), ("KR_DRV", "KR_DRV_ETF")),
    (("CD금리", "KOFR", "머니마켓", "단기자금", "단기통안", "MMF", "초단기"), ("CASH", "CASH_CD")),
    (("국고채", "국채"), ("BOND", "BOND_KTB")),
    (("통안",), ("BOND", "BOND_MSB")),
    (("회사채", "크레딧"), ("BOND", "BOND_CORP")),
    (("미국채", "미국채권", "글로벌채권", "해외채권"), ("BOND", "BOND_GLOBAL")),
    (("채권",), ("BOND", "BOND_KTB")),
    (("골드", "금현물", "금선물"), ("ALT", "ALT_GOLD")),
    (("원유", "WTI", "구리", "은선물", "원자재", "농산물"), ("ALT", "ALT_COMMODITY")),
    (("리츠", "REIT", "인프라"), ("ALT", "ALT_REIT")),
    (("미국", "S&P", "나스닥", "NASDAQ", "다우"), ("GL_EQ", "GL_EQ_US")),
    (("중국", "일본", "유럽", "인도", "베트남", "글로벌", "선진국", "신흥국", "차이나", "니케이"), ("GL_EQ", "GL_EQ_OTHER")),
    (("200", "코스피", "KOSPI", "코스닥", "KRX300", "TOP"), ("KR_EQ", "KR_EQ_INDEX")),
)


def suggest(name: str, asset_type: str) -> tuple[str, str] | None:
    """종목명으로 추정한 (자산군, 상세분류). 주권은 국내주식·보통주, 모르면 None."""
    if asset_type == "STOCK":
        return STOCK_DEFAULT
    n = (name or "").upper().replace(" ", "")
    for words, hit in _HINTS:
        if any(w.upper().replace(" ", "") in n for w in words):
            return hit
    return ("KR_EQ", "KR_EQ_SECTOR") if asset_type == "ETF" else None


def _admin(conn, today: dt.date) -> str:
    from . import limits
    return limits._admin(conn, None, today)


def _reason(reason: str | None, what: str) -> str:
    reason = (reason or "").strip()
    if not reason:
        raise AssetAllocationError(f"{what} 사유를 적어 주세요.")
    return reason


def _lock(conn) -> None:
    conn.execute("select pg_advisory_xact_lock(hashtext('ministp.asset_allocation'))")


def known_symbol(conn, symbol: str) -> tuple[str, str] | None:
    """원장 종목이나 종목 마스터(R-95)에 있는 종목이면 (종목명, 자산 유형)."""
    row = conn.execute("select name, asset_type from instruments where symbol = %s", (symbol,)).fetchone()
    if row:
        return row[0], row[1]
    row = conn.execute("select name, sec_group from instrument_master_current_v where symbol = %s and listed",
                       (symbol,)).fetchone()
    if row:
        from .master import GROUP_ASSET
        return row[0], GROUP_ASSET[row[1]].value if row[1] in GROUP_ASSET else row[1]
    return None


def _check_codes(conn, class_code: str, subclass_code: str | None) -> None:
    in_use = dict(class_codes(conn))
    if class_code not in in_use:
        raise AssetAllocationError(f"사용 중인 자산군이 아니에요: {class_code}. 코드 관리(STP-4600)의 ASSET_CLASS에서"
                                   " 더하거나 켜 주세요.")
    if subclass_code:
        if not subclass_code.startswith(class_code + "_"):
            raise AssetAllocationError(f"상세분류 {subclass_code}는 자산군 {class_code}의 것이 아니에요"
                                       f" (코드가 {class_code}_로 시작해야 해요).")
        if subclass_code not in dict(class_codes(conn, "ASSET_SUBCLASS")):
            raise AssetAllocationError(f"사용 중인 상세분류가 아니에요: {subclass_code}. 코드 관리(STP-4600)의"
                                       " ASSET_SUBCLASS에서 더하거나 켜 주세요.")


def set_class(conn, symbol: str, class_code: str, subclass_code: str | None, effective_from: dt.date,
              reason: str, today: dt.date) -> ClassOf:
    """종목의 자산군을 정해요(새 행). 지금과 같은 값이나 지금 행보다 이른 적용 시작일은 받지 않아요."""
    symbol = (symbol or "").strip().upper()
    class_code = (class_code or "").strip().upper()
    subclass_code = (subclass_code or "").strip().upper() or None
    if not SYMBOL_RE.match(symbol):
        raise AssetAllocationError(f"종목코드 형식이 아니에요: {symbol}")
    reason = _reason(reason, "자산군을 정하는")
    with conn.transaction():
        _lock(conn)
        by = _admin(conn, today)
        if known_symbol(conn, symbol) is None:
            raise AssetAllocationError(f"원장에도 종목 마스터에도 없는 종목이에요: {symbol}")
        _check_codes(conn, class_code, subclass_code)
        last = conn.execute("select class_code, subclass_code, effective_from from instrument_asset_classes"
                            " where symbol = %s order by effective_from desc, id desc limit 1", (symbol,)).fetchone()
        if last and (last[0], last[1]) == (class_code, subclass_code):
            raise AssetAllocationError(f"{symbol}는 이미 {class_code}{' · ' + subclass_code if subclass_code else ''}예요.")
        if last and effective_from < last[2]:
            raise AssetAllocationError(f"적용 시작일이 지금 행의 시작일({last[2]})보다 빨라요.")
        conn.execute("insert into instrument_asset_classes (symbol, class_code, subclass_code, effective_from, reason,"
                     " set_by) values (%s, %s, %s, %s, %s, %s)",
                     (symbol, class_code, subclass_code, effective_from, reason, by))
        audit.record(conn, "ASSET_CLASS_SET", target=symbol,
                     detail={"before": list(last[:2]) if last else None, "after": [class_code, subclass_code],
                             "effective_from": effective_from, "reason": reason})
    return ClassOf(symbol, class_code, subclass_code, SET, effective_from, reason, by)


def class_history(conn, symbol: str) -> list[tuple]:
    """종목의 자산군 이력, 늦은 것부터: (자산군, 상세분류, 적용 시작일, 사유, 정한 사람, 기록 시각)."""
    return conn.execute("select class_code, subclass_code, effective_from, reason, set_by, created_at"
                        " from instrument_asset_classes where symbol = %s order by effective_from desc, id desc",
                        (symbol,)).fetchall()


# ---------- 목표 ----------

@dataclass(frozen=True)
class Target:
    class_code: str
    target: Decimal
    lower: Decimal
    upper: Decimal
    over_buy: str = "NONE"
    rep_symbol: str | None = None


@dataclass(frozen=True)
class TargetSet:
    set_id: int
    guide_id: str
    effective_from: dt.date
    reason: str
    set_by: str
    created_at: dt.datetime | None
    targets: tuple[Target, ...] = ()
    symbols: dict = field(default_factory=dict)   # 자산군 → ((종목, 자산군 안 %), …) (R-152)

    def of(self, class_code: str) -> Target | None:
        return next((t for t in self.targets if t.class_code == class_code), None)

    def symbols_of(self, class_code: str | None) -> tuple[tuple[str, Decimal], ...]:
        return self.symbols.get(class_code, ()) if class_code else ()


def _pct(text, what: str) -> Decimal:
    try:
        v = Decimal(str(text).strip().rstrip("%"))
    except (InvalidOperation, ValueError):
        raise AssetAllocationError(f"{what}는 숫자(%)예요: {text}") from None
    if not v.is_finite() or v < 0 or v > HUNDRED or v != v.quantize(Decimal("0.01")):
        raise AssetAllocationError(f"{what}는 0~100%, 0.01 단위예요: {text}")
    return v.quantize(Decimal("0.01"))


def parse_targets(text: str) -> list[Target]:
    """`KR_EQ=40:35:45:WARN:069500,BOND=25:20:30::114260`. 하한·상한을 비우면 목표와 같게, 넘는 매수를 비우면 NONE."""
    out = []
    for part in (text or "").split(","):
        part = part.strip()
        if not part:
            continue
        code, eq, rest = part.partition("=")
        if not eq:
            raise AssetAllocationError(f"자산군=목표:하한:상한:넘는매수:대표종목 형식이에요: {part}")
        bits = (rest.split(":") + ["", "", "", "", ""])[:5]
        code = code.strip().upper()
        target = _pct(bits[0], f"{code} 목표")
        lower = _pct(bits[1], f"{code} 하한") if bits[1].strip() else target
        upper = _pct(bits[2], f"{code} 상한") if bits[2].strip() else target
        over = (bits[3].strip().upper() or "NONE")
        out.append(Target(code, target, lower, upper, over, bits[4].strip().upper() or None))
    return out


def _set_rows(conn, set_id: int) -> tuple[Target, ...]:
    return tuple(Target(c, t, lo, up, ob, rep) for c, t, lo, up, ob, rep in conn.execute(
        "select a.class_code, a.target_pct, a.lower_pct, a.upper_pct, a.over_buy, a.rep_symbol"
        " from allocation_targets a left join common_codes c on c.group_id = 'ASSET_CLASS' and c.code = a.class_code"
        " where a.set_id = %s order by c.sort_order nulls last, a.class_code", (set_id,)))


def _symbol_rows(conn, set_id: int) -> dict:
    out: dict[str, list] = {}
    for c, s, w in conn.execute("select class_code, symbol, weight_pct from allocation_symbol_targets where set_id = %s"
                                " order by class_code, weight_pct desc, symbol", (set_id,)):
        out.setdefault(c, []).append((s, w))
    return {c: tuple(v) for c, v in out.items()}


def _target_set(conn, row) -> TargetSet:
    return TargetSet(*row, _set_rows(conn, row[0]), _symbol_rows(conn, row[0]))


def targets_on(conn, guide_id: str, day: dt.date) -> TargetSet | None:
    """지침에 `day`에 적용되는 목표 한 벌. 없으면 None."""
    row = conn.execute("select set_id, guide_id, effective_from, reason, set_by, created_at from allocation_target_sets"
                       " where guide_id = %s and effective_from <= %s order by effective_from desc, set_id desc"
                       " limit 1", (guide_id, day)).fetchone()
    return _target_set(conn, row) if row else None


def class_caps(conn, guide, instruments: dict, day: dt.date):
    """주문 검증(R-98)이 보는 자산군 상한 (R-122). 지침에 목표가 없거나, 상한 검사를 켠 자산군이 없으면 None.
    현금성은 예수금이 섞여 있어 보지 않아요."""
    from .precheck import ClassCaps
    if not guide.active:
        return None
    ts = targets_on(conn, guide.guide_id, day)
    if ts is None:
        return None
    caps = {t.class_code: (t.upper, t.over_buy) for t in ts.targets if t.over_buy != "NONE" and t.class_code != CASH}
    if not caps:
        return None
    label = names(conn)
    kinds = classify(conn, ((s, i.asset_type.value) for s, i in instruments.items()), day)
    return ClassCaps({s: k.class_code for s, k in kinds.items() if k.class_code},
                     {c: (up, ob, label.get(c, c)) for c, (up, ob) in caps.items()})


def target_history(conn, guide_id: str) -> list[TargetSet]:
    """지침의 목표 변경, 늦은 것부터."""
    return [_target_set(conn, r) for r in conn.execute(
        "select set_id, guide_id, effective_from, reason, set_by, created_at from allocation_target_sets"
        " where guide_id = %s order by effective_from desc, set_id desc", (guide_id,))]


def parse_weights(text: str) -> list[tuple[str, Decimal]]:
    """종목 목표 `005930=50,000660=30,035420=20` (자산군 안 %, 합계 100). 비우면 종목 목표를 없애요."""
    out = []
    for part in (text or "").replace("\n", ",").split(","):
        part = part.strip()
        if not part:
            continue
        sym, eq, pct = part.partition("=")
        sym = sym.strip().upper()
        if not eq or not SYMBOL_RE.match(sym):
            raise AssetAllocationError(f"종목코드=비중(%) 형식이에요: {part}")
        w = _pct(pct, f"{sym} 비중")
        if w <= 0:
            raise AssetAllocationError(f"{sym} 비중은 0보다 커야 해요. 빼려면 줄을 지워요.")
        out.append((sym, w))
    return out


def _check_symbols(conn, class_code: str, weights, day: dt.date) -> None:
    if class_code == CASH:
        raise AssetAllocationError("현금성은 예수금이 섞여 종목 목표를 두지 않아요.")
    seen = [s for s, _ in weights]
    if len(set(seen)) != len(seen):
        raise AssetAllocationError(f"{class_code}에 같은 종목이 두 번 있어요.")
    total = sum((w for _, w in weights), Decimal(0))
    if total != HUNDRED:
        raise AssetAllocationError(f"{class_code} 종목 비중 합계가 {total}%예요. 자산군 안에서 100%가 되게 넣어 주세요.")
    for sym, _ in weights:
        info = known_symbol(conn, sym)
        if info is None:
            raise AssetAllocationError(f"{class_code} 목표 종목 {sym}는 원장에도 종목 마스터에도 없어요.")
        got = classify(conn, [(sym, info[1])], day)[sym]
        if got.class_code != class_code:
            raise AssetAllocationError(f"{class_code} 목표 종목 {sym} {info[0]}의 자산군이 {got.class_code or '미분류'}예요."
                                       " 먼저 자산군 분류(STP-4310)에서 정해 주세요.")


def set_symbol_targets(conn, guide_id: str, class_code: str, weights: list[tuple[str, Decimal]],
                       effective_from: dt.date, reason: str, today: dt.date) -> TargetSet:
    """자산군 하나의 종목 목표를 바꿔요 (R-152). 그날의 자산군 목표를 그대로 옮긴 새 한 벌을 쌓아요.
    `weights`가 비면 그 자산군의 종목 목표를 없애요(대표 종목으로 돌아가요)."""
    guide_id = (guide_id or "").strip().upper()
    class_code = (class_code or "").strip().upper()
    base = targets_on(conn, guide_id, max(effective_from, today))
    if base is None:
        raise AssetAllocationError(f"{guide_id}에 {effective_from}에 걸리는 목표 자산배분이 없어요. 투자 지침(STP-5300)의"
                                   " '목표 자산배분' 탭에서 자산군 목표부터 정해 주세요.")
    if base.of(class_code) is None:
        raise AssetAllocationError(f"{guide_id} 목표에 {class_code} 자산군이 없어요.")
    symbols = {c: list(v) for c, v in base.symbols.items()}
    if weights:
        symbols[class_code] = list(weights)
    elif class_code in symbols:
        del symbols[class_code]
    else:
        raise AssetAllocationError(f"{class_code}에는 지금 종목 목표가 없어요.")
    return set_targets(conn, guide_id, list(base.targets), effective_from, reason, today, symbols=symbols)


def set_targets(conn, guide_id: str, targets: list[Target], effective_from: dt.date, reason: str,
                today: dt.date, *, symbols: dict | None = None) -> TargetSet:
    """지침의 목표를 한 벌로 정해요(새 행). 목표 합계 100, 하한 ≤ 목표 ≤ 상한, 대표 종목은 그날 그 자산군 종목이어야
    해요. 이 지침이 매핑된 모든 계좌에 걸려서, 모든 계좌의 권한 관리자만 정해요.
    `symbols`(자산군 → [(종목, 자산군 안 %)])가 None이면 지금 한 벌의 종목 목표를 남은 자산군에 그대로 옮겨요."""
    from . import limits
    guide_id = (guide_id or "").strip().upper()
    if guide_id == limits.NONE_GUIDE:
        raise AssetAllocationError(f"{limits.NONE_GUIDE}는 지침 없음이라 목표를 넣지 않아요. 지침을 만들어 매핑해 주세요.")
    if not targets:
        raise AssetAllocationError("자산군별 목표가 없어요.")
    seen = [t.class_code for t in targets]
    if len(set(seen)) != len(seen):
        raise AssetAllocationError(f"같은 자산군이 두 번 있어요: {', '.join(sorted({c for c in seen if seen.count(c) > 1}))}")
    total = sum((t.target for t in targets), Decimal(0))
    if total != HUNDRED:
        raise AssetAllocationError(f"목표 합계가 {total}%예요. 100%가 되게 넣어 주세요.")
    for t in targets:
        if not (t.lower <= t.target <= t.upper):
            raise AssetAllocationError(f"{t.class_code}: 하한 {t.lower} ≤ 목표 {t.target} ≤ 상한 {t.upper}이어야 해요.")
        if t.over_buy not in OVER_BUY:
            raise AssetAllocationError(f"{t.class_code}: 상한 초과 매수는 {', '.join(OVER_BUY)} 가운데 하나예요.")
    reason = _reason(reason, "목표를 정하는")
    with conn.transaction():
        _lock(conn)
        by = _admin(conn, today)
        if conn.execute("select 1 from investment_guides where guide_id = %s", (guide_id,)).fetchone() is None:
            raise AssetAllocationError(f"없는 지침이에요: {guide_id}. guide list로 확인해 주세요.")
        for t in targets:
            _check_codes(conn, t.class_code, None)
            if t.rep_symbol:
                info = known_symbol(conn, t.rep_symbol)
                if info is None:
                    raise AssetAllocationError(f"{t.class_code} 대표 종목 {t.rep_symbol}는 원장에도 종목 마스터에도 없어요.")
                got = classify(conn, [(t.rep_symbol, info[1])], effective_from)[t.rep_symbol]
                if got.class_code != t.class_code:
                    raise AssetAllocationError(
                        f"{t.class_code} 대표 종목 {t.rep_symbol} {info[0]}의 자산군이 {got.class_code or '미분류'}예요."
                        " 먼저 자산군 분류(STP-4310)에서 정해 주세요.")
        last = conn.execute("select effective_from, set_id from allocation_target_sets where guide_id = %s"
                            " order by effective_from desc, set_id desc limit 1", (guide_id,)).fetchone()
        if last and effective_from < last[0]:
            raise AssetAllocationError(f"적용 시작일이 지금 목표의 시작일({last[0]})보다 빨라요.")
        if symbols is None:
            kept = {t.class_code for t in targets}
            symbols = {c: v for c, v in (_symbol_rows(conn, last[1]) if last else {}).items() if c in kept}
            symbols = {c: v for c, v in symbols.items()
                       if all(classify(conn, [(s, (known_symbol(conn, s) or ("", ""))[1])], effective_from)[s].class_code
                              == c for s, _ in v)}      # 자산군이 바뀐 종목이 있으면 그 자산군 종목 목표는 옮기지 않아요
        for c, weights in symbols.items():
            if c not in {t.class_code for t in targets}:
                raise AssetAllocationError(f"종목 목표의 자산군 {c}가 자산군 목표에 없어요.")
            _check_symbols(conn, c, weights, effective_from)
        set_id = conn.execute("insert into allocation_target_sets (guide_id, effective_from, reason, set_by)"
                              " values (%s, %s, %s, %s) returning set_id",
                              (guide_id, effective_from, reason, by)).fetchone()[0]
        for t in targets:
            conn.execute("insert into allocation_targets (set_id, class_code, target_pct, lower_pct, upper_pct, over_buy,"
                         " rep_symbol) values (%s, %s, %s, %s, %s, %s, %s)",
                         (set_id, t.class_code, t.target, t.lower, t.upper, t.over_buy, t.rep_symbol))
        for c, weights in symbols.items():
            for sym, w in weights:
                conn.execute("insert into allocation_symbol_targets (set_id, class_code, symbol, weight_pct)"
                             " values (%s, %s, %s, %s)", (set_id, c, sym, w))
        audit.record(conn, "TARGET_SET", target=guide_id,
                     detail={"set_id": set_id, "effective_from": effective_from, "reason": reason,
                             "symbols": {c: {s: str(w) for s, w in v} for c, v in symbols.items()},
                             "targets": [{"class": t.class_code, "target": str(t.target), "lower": str(t.lower),
                                          "upper": str(t.upper), "over_buy": t.over_buy, "rep": t.rep_symbol}
                                         for t in targets]})
    return targets_on(conn, guide_id, effective_from)   # type: ignore[return-value]


# ---------- 현황 ----------

@dataclass
class ClassStatus:
    class_code: str | None            # None = 미분류
    name: str
    value: int = 0
    weight: Decimal | None = None     # %
    target: Target | None = None
    symbols: list[dict] = field(default_factory=list)

    @property
    def diff(self) -> Decimal | None:
        return None if self.target is None or self.weight is None else self.weight - self.target.target

    @property
    def state(self) -> str:
        if self.class_code is None:
            return UNSET
        if self.target is None or self.weight is None:
            return NO_TARGET
        if self.weight > self.target.upper:
            return OVER
        if self.weight < self.target.lower:
            return UNDER
        return IN_RANGE


@dataclass
class Status:
    account_id: str
    day: dt.date
    guide_id: str
    target_set: TargetSet | None
    total: int
    holdings_value: int
    cash: int
    classes: list[ClassStatus]
    unpriced: list[str]               # 평가 가격이 없어 셈에 넣지 못한 종목

    def to_target(self, c: ClassStatus) -> int | None:
        """목표 % × 총자산 − 평가금액 (원 미만 반올림)."""
        if c.target is None:
            return None
        want = (c.target.target * self.total / HUNDRED).quantize(Decimal(1), ROUND_HALF_UP)
        return int(want) - c.value

    @property
    def unclassified(self) -> list[dict]:
        return [s for c in self.classes if c.class_code is None for s in c.symbols]

    @property
    def drift(self) -> Decimal | None:
        """목표와 차이 합의 절반 (%p): 목표로 맞추려면 총자산의 몇 %를 옮겨야 하는지."""
        diffs = [abs(c.diff) for c in self.classes if c.diff is not None]
        if self.target_set is None or not diffs:
            return None
        missing = [t.target for t in self.target_set.targets if t.class_code not in {c.class_code for c in self.classes}]
        return ((sum(diffs, Decimal(0)) + sum(missing, Decimal(0))) / 2).quantize(Decimal("0.01"))


def _weight(value: int, total: int) -> Decimal | None:
    return (Decimal(value) * HUNDRED / total).quantize(Decimal("0.01"), ROUND_HALF_UP) if total else None


def status(conn, account_id: str, holdings: list[dict], cash: int, day: dt.date) -> Status:
    """holdings: 보유 평가(STP-1100과 같은 계산) 행마다 symbol, instrument_name, asset_type, qty, price,
    market_value. cash: 결제 후 예수금(D+2). 평가 가격이 없는 종목은 셈에 넣지 않고 따로 알려요."""
    from . import limits
    gid, _ = limits.assigned_on(conn, account_id, day)
    tset = targets_on(conn, gid, day) if gid != limits.NONE_GUIDE else None
    nm = names(conn)
    classes = class_codes(conn)
    by_class: dict[str | None, ClassStatus] = {c: ClassStatus(c, n) for c, n in classes}
    found = classify(conn, [(h["symbol"], h["asset_type"]) for h in holdings], day)
    unpriced = []
    for h in holdings:
        if h.get("market_value") is None:
            unpriced.append(h["symbol"])
            continue
        co = found[h["symbol"]]
        key = co.class_code
        if key not in by_class:
            by_class[key] = ClassStatus(key, nm.get(key, key) if key else UNSET)
        by_class[key].value += h["market_value"]
        by_class[key].symbols.append({**h, "subclass_code": co.subclass_code, "method": co.method,
                                      "subclass_name": nm.get(co.subclass_code or "", "")})
    by_class.setdefault(CASH, ClassStatus(CASH, nm.get(CASH, "현금성")))
    by_class[CASH].value += cash
    by_class[CASH].symbols.append({"symbol": "", "instrument_name": "예수금(D+2)", "asset_type": "CASH", "qty": None,
                                   "price": None, "market_value": cash, "subclass_code": DEPOSIT, "method": AUTO,
                                   "subclass_name": nm.get(DEPOSIT, "예수금")})
    holdings_value = sum(h["market_value"] for h in holdings if h.get("market_value") is not None)
    total = holdings_value + cash
    out = []
    for c in by_class.values():
        c.weight = _weight(c.value, total)
        c.target = tset.of(c.class_code) if tset and c.class_code else None
        if c.value or c.target is not None or c.class_code is None and c.symbols:
            out.append(c)
    return Status(account_id, day, gid, tset, total, holdings_value, cash, out, unpriced)


# ---------- 리밸런싱 주문안 ----------

@dataclass(frozen=True)
class PlanLine:
    class_code: str
    class_name: str
    symbol: str | None
    instrument_name: str
    side: str | None              # BUY · SELL, 줄을 낼 수 없으면 None
    amount: int                   # 목표까지 금액 (부호 없이)
    price: int | None
    qty: int
    note: str = ""

    @property
    def order_value(self) -> int:
        return (self.price or 0) * self.qty


def plan(st: Status, prices: dict[str, int], held: dict[str, int], *, all_classes: bool = False,
         instrument_names: dict[str, str] | None = None) -> list[PlanLine]:
    """범위 밖 자산군(또는 `all_classes`면 목표가 있는 모든 자산군)의 목표까지 금액을 대표 종목 수량으로 바꿔요.
    현금성은 빼요. 매도는 대표 종목을 가진 수량까지만. 매도 줄을 먼저 둬요."""
    if st.target_set is None:
        raise AssetAllocationError(f"{st.account_id}의 지침 {st.guide_id}에 목표 자산배분이 없어요."
                                   " 투자 지침(STP-5300)의 '목표 자산배분' 탭에서 정해 주세요.")
    if st.unclassified:
        raise AssetAllocationError("미분류 종목이 있어 주문안을 만들지 않아요: "
                                   + ", ".join(f"{s['symbol']} {s['instrument_name']}" for s in st.unclassified)
                                   + ". 자산군 분류(STP-4310)에서 정해 주세요.")
    if st.unpriced:
        raise AssetAllocationError(f"평가 가격이 없는 종목이 있어 비중이 정확하지 않아요: {', '.join(st.unpriced)}")
    instrument_names = instrument_names or {}
    lines = []
    for c in st.classes:
        if c.class_code in (None, CASH) or c.target is None:
            continue
        if not all_classes and c.state == IN_RANGE:
            continue
        if st.target_set.symbols_of(c.class_code):
            lines += _symbol_lines(st, c, prices, held, instrument_names)
            continue
        gap = st.to_target(c) or 0
        if gap == 0:
            continue
        side = "BUY" if gap > 0 else "SELL"
        amount = abs(gap)
        rep = c.target.rep_symbol
        name = instrument_names.get(rep or "", "")
        if not rep:
            lines.append(PlanLine(c.class_code, c.name, None, "", None, amount, None, 0, "대표 종목을 정하지 않았어요"))
            continue
        price = prices.get(rep)
        if not price:
            lines.append(PlanLine(c.class_code, c.name, rep, name, None, amount, None, 0, "가격이 없어요"))
            continue
        qty = amount // price
        note = ""
        if side == "SELL" and qty > held.get(rep, 0):
            note = f"대표 종목 보유 {held.get(rep, 0):,}주까지만 (나머지 {amount - held.get(rep, 0) * price:,}원은 다른 종목에서)"
            qty = held.get(rep, 0)
        if qty == 0:
            note = note or "1주 값보다 작아요"
        lines.append(PlanLine(c.class_code, c.name, rep, name, side, amount, price, qty, note))
    return sorted(lines, key=lambda ln: (ln.side != "SELL", ln.side is None))


def symbol_targets(st: Status, c: ClassStatus) -> dict[str, tuple[Decimal, int]]:
    """종목 목표가 있는 자산군의 종목마다 (총자산 대비 목표 %, 목표 금액). 목표 금액 = (자산군 목표 금액 − 목표 밖
    종목 평가금액) × 자산군 안 비중. 목표 밖 종목이 자산군 목표 금액보다 크면 목표 종목의 목표 금액은 0이에요."""
    weights = st.target_set.symbols_of(c.class_code) if st.target_set else ()
    if not weights or c.target is None:
        return {}
    listed = {s for s, _ in weights}
    outside = sum(x["market_value"] or 0 for x in c.symbols if x["symbol"] and x["symbol"] not in listed)
    want = (c.target.target * st.total / HUNDRED).quantize(Decimal(1), ROUND_HALF_UP)
    room = max(want - outside, Decimal(0))
    out = {}
    for sym, w in weights:
        amount = int((room * w / HUNDRED).quantize(Decimal(1), ROUND_HALF_UP))
        out[sym] = (_weight(amount, st.total) or Decimal(0), amount)
    return out


def _symbol_lines(st: Status, c: ClassStatus, prices: dict[str, int], held: dict[str, int],
                  instrument_names: dict[str, str]) -> list[PlanLine]:
    """종목 목표가 있는 자산군: 종목마다 목표 금액 − 평가금액을 수량으로 (R-152)."""
    value = {x["symbol"]: x["market_value"] or 0 for x in c.symbols if x["symbol"]}
    listed = {s for s, _ in st.target_set.symbols_of(c.class_code)}
    kept = [s for s in value if s not in listed]
    out = []
    for sym, (_, amount) in symbol_targets(st, c).items():
        gap = amount - value.get(sym, 0)
        name = instrument_names.get(sym, "")
        price = prices.get(sym)
        if gap == 0:
            continue
        side = "BUY" if gap > 0 else "SELL"
        if not price:
            out.append(PlanLine(c.class_code, c.name, sym, name, None, abs(gap), None, 0, "가격이 없어요"))
            continue
        qty = abs(gap) // price
        note = ""
        if side == "SELL" and qty > held.get(sym, 0):
            qty, note = held.get(sym, 0), f"보유 {held.get(sym, 0):,}주까지만"
        if qty == 0:
            note = note or "1주 값보다 작아요"
        out.append(PlanLine(c.class_code, c.name, sym, name, side, abs(gap), price, qty, note))
    if kept and out:
        first = out[0]
        out[0] = PlanLine(*[getattr(first, f) for f in ("class_code", "class_name", "symbol", "instrument_name", "side",
                                                       "amount", "price", "qty")],
                          "; ".join(x for x in (first.note, f"목표 밖 종목 {len(kept)}개는 그대로") if x))
    return out


def symbol_view(st: Status) -> list[dict]:
    """종목별 보기 (R-152): 보유 종목과 목표 종목마다 자산군, 평가금액, 총자산 비중, 목표(총자산 대비 %·금액), 조정 금액,
    역할(종목 목표 · 대표 종목 · 목표 밖 · 빈 값). 예수금은 현금성 줄 하나예요. 평가 가격이 없는 종목은 빠져요."""
    out = []
    for c in st.classes:
        tg = symbol_targets(st, c)
        rep = c.target.rep_symbol if c.target else None
        rows = {x["symbol"] or "": dict(x) for x in c.symbols}
        for sym in tg:
            rows.setdefault(sym, {"symbol": sym, "instrument_name": "", "asset_type": "", "qty": 0, "price": None,
                                  "market_value": 0, "subclass_name": "", "method": ""})
        for sym, x in rows.items():
            value = x["market_value"] or 0
            pct, amount = tg.get(sym, (None, None))
            role = ("종목 목표" if sym in tg else "목표 밖" if tg and sym else
                    "대표 종목" if sym and sym == rep else "")
            out.append({**x, "class_code": c.class_code, "class_name": c.name, "value": value,
                        "weight": _weight(value, st.total), "target_pct": pct, "target_amount": amount,
                        "gap": None if amount is None else amount - value, "role": role,
                        "class_weight": (Decimal(value) * HUNDRED / c.value).quantize(Decimal("0.01"))
                        if c.value else None,
                        "symbol_target": next((w for s_, w in st.target_set.symbols_of(c.class_code) if s_ == sym), None)
                        if st.target_set else None})
    return out


def after_weights(st: Status, lines: list[PlanLine]) -> dict[str | None, Decimal | None]:
    """주문안대로 체결됐다고 칠 때 자산군 비중 (%, 수수료·세금은 빼고 예수금으로 셈)."""
    move: dict[str | None, int] = {}
    for ln in lines:
        if ln.side is None or not ln.qty:
            continue
        v = ln.order_value * (1 if ln.side == "BUY" else -1)
        move[ln.class_code] = move.get(ln.class_code, 0) + v
        move[CASH] = move.get(CASH, 0) - v
    return {c.class_code: _weight(c.value + move.get(c.class_code, 0), st.total) for c in st.classes}


# ---------- 계좌의 지금 모습에서 ----------

def account_status(conn, books, pf, day: dt.date) -> Status:
    """바스켓 시뮬레이션과 같은 계좌의 지금 모습(`basket.load_portfolio`: 현재가, 보유, 결제 후 예수금)으로 현황."""
    holdings = []
    for symbol, qty in sorted(pf.held_qty.items()):
        inst = pf.instruments.get(symbol)
        price = pf.prices.get(symbol)
        holdings.append({"symbol": symbol, "instrument_name": inst.name if inst else symbol,
                         "asset_type": inst.asset_type.value if inst else "", "qty": qty, "price": price,
                         "market_value": qty * price if price is not None else None})
    return status(conn, books.account_id, holdings, pf.projected_cash, day)


def plan_for(conn, books, pf, day: dt.date, *, all_classes: bool = False) -> tuple[Status, list[PlanLine]]:
    st = account_status(conn, books, pf, day)
    names_ = {s: i.name for s, i in pf.instruments.items()}
    wanted = [t.rep_symbol for t in (st.target_set.targets if st.target_set else ()) if t.rep_symbol]
    wanted += [s for v in (st.target_set.symbols.values() if st.target_set else ()) for s, _ in v]
    for sym in wanted:
        if sym not in names_:
            info = known_symbol(conn, sym)
            names_[sym] = info[0] if info else sym
    return st, plan(st, pf.prices, pf.held_qty, all_classes=all_classes, instrument_names=names_)
