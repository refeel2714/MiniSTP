"""전략 운용 (스펙 R-128, D11): 운용역의 전략을 버전으로 쌓고, 승인된 버전만 매일 신호를 계산해 결재로 넘겨요.

LLM 전략 설계안(S1)의 첫 층이에요. LLM은 이 층 밖에 있어요. 원문(운용역 문장)을 명세로 옮기는 일은 다음 단계에서
작업자가 하고, 여기서는 사람이 명세를 직접 넣어요. 매일의 매매는 승인된 명세만 이 모듈의 결정론 계산으로 돌아요.

- 전략은 계좌 하나에 딸려요(전략 ID T + 순번 3자리). 버전마다 원문, 명세(JSON), 명세 해시(SHA-256)를 쌓아요.
  버전은 고치지 않아요. 바꾸려면 새 버전을 저장해요.
- 승인 이력: 승인 요청 → 승인·반려, 승인 → 중지, 중지 → 다시 승인 요청. 승인·반려는 그 버전을 쓴 사람이 아닌
  승인권자(그 계좌의 주문 승인 권한)만 해요(직무 분리, DB 트리거도 막아요). 승인 요청은 가장 새 버전만 해요.
- 상태: 이력의 마지막 행에서 정해요. 승인된 버전보다 새 버전이 승인되면 앞 버전은 끝남이에요. 운용 중인 버전은
  전략마다 하나예요.
- 명세 종류 셋: 최대 편입(MAX_WEIGHT: 한 종목을 한도 − 여유까지 채우고, 한도를 넘으면 팜), 목표 비중
  (TARGET_WEIGHTS: 여러 종목을 목표 %에 맞추고 허용 폭을 벗어난 종목만), 페어 전환(PAIR_SWITCH, R-166: 두 종목
  종가 비율이 최근 N영업일 평균에서 기준 % 넘게 벌어지면 비싸진 쪽 보유분을 팔고 싸진 쪽을 정한 몫까지 삼. 공매도
  없음). 가격은 종가(장 마감 뒤 계산), 실행은 다음 영업일 시가(시장가 바스켓 결재 요청)뿐이에요. 명세에 모르는
  항목이 있으면 저장하지 않아요.
- 신호: 바스켓 시뮬레이션과 같은 계좌의 지금 모습(`basket.load_portfolio`)으로 계산해요. 비중 = 보유 평가 ÷
  총자산(보유 평가 + 결제 후 예수금). 같은 날 같은 데이터면 같은 주문안이 나와요.
- 신호는 결재 요청(바스켓 한 건)으로만 나가요. 묶음 검증(R-98)을 거치고, 승인과 전송은 다른 주문과 같아요.
  요청마다 전략 주문(`strategy_orders`)에 버전·명세 해시·신호일·근거(가격·보유·총자산·한도·계산)를 남겨요.
  같은 전략의 같은 신호일에 살아 있는 요청이 있으면 다시 올리지 않아요.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from dataclasses import dataclass, field, replace
from decimal import ROUND_DOWN, Decimal, InvalidOperation

import yaml

from . import approval, audit, terms
from .ops import OpsError

KINDS = {"MAX_WEIGHT": "최대 편입", "TARGET_WEIGHTS": "목표 비중", "PAIR_SWITCH": "페어 전환"}
EVENTS = {"REQUEST": "승인 요청", "APPROVE": "승인", "REJECT": "반려", "STOP": "중지"}
STATUSES = {"DRAFT": "작성 중", "REQUESTED": "승인 요청", "ACTIVE": "운용 중", "REJECTED": "반려",
            "STOPPED": "중지", "SUPERSEDED": "끝남", "WAITING": "블록 대기"}
# 블록 대기(R-166): 버전이 아직 없고, 번역이 블록이 없어 멈춰 블록 요청서(R-131)를 기다리는 전략. 요청서가 완료·범위 밖이
# 되면 대기가 풀려요(완료면 같은 문장으로 다시 번역해요).
WAITING_DONE = ("DONE", "OUT_OF_SCOPE")
LOOKBACK = (5, 250)                  # 페어 전환의 평균 기간 (영업일)
SIDES = {"BOTH": "사고팖", "BUY": "사기만", "SELL": "팔기만"}
BASES = {"CLOSE": "종가 (장 마감 뒤 계산)"}
EXECUTES = {"NEXT_OPEN": "다음 영업일 시가 (시장가)"}
GUIDE = "GUIDE"                      # 최대 편입의 한도: 계좌 투자 지침의 종목 비중 한도
SYMBOL_RE = re.compile(r"^[0-9A-Z]{6,12}$")
MAX_SYMBOLS = 20
HUNDRED = Decimal(100)
# 다시 결재 요청하지 않는 요청 상태: 반려·취소·만료된 요청이면 같은 신호일에 다시 올릴 수 있어요
DEAD = ("REJECTED", "CANCELED", "EXPIRED")


class StrategyError(OpsError):
    pass


# ---------- 명세 ----------

def _pct(value, what: str, *, low: Decimal = Decimal(0), high: Decimal = HUNDRED, low_open: bool = False) -> str:
    """비율(%) 한 칸: 소수 둘째 자리까지, 글자로 저장해요(명세 해시가 숫자 표기에 흔들리지 않게)."""
    try:
        d = Decimal(str(value).strip().rstrip("%"))
    except (InvalidOperation, ValueError):
        raise StrategyError(f"{what}은 숫자(%)예요: {value}") from None
    if d != d.quantize(Decimal("0.01")):
        raise StrategyError(f"{what}은 소수 둘째 자리까지예요: {value}")
    if d < low or d > high or (low_open and d == low):
        raise StrategyError(f"{what}은 {'0 초과' if low_open else low} ~ {high} 사이예요: {value}")
    return format(d.normalize(), "f")


def _symbol(value) -> str:
    s = str(value).strip().upper()
    if not SYMBOL_RE.match(s):
        raise StrategyError(f"종목코드는 숫자·영문 대문자 6~12자예요: {value}")
    return s


def _choice(spec: dict, key: str, allowed: dict, default: str, what: str) -> str:
    v = str(spec.get(key, default)).strip().upper()
    if v not in allowed:
        raise StrategyError(f"{what}은 {', '.join(allowed)} 가운데 하나예요: {spec.get(key)}")
    return v


MAX_KEYS = {"kind", "symbol", "cap", "buffer_pp", "band_pp", "side", "basis", "execute"}
TARGET_KEYS = {"kind", "weights", "band_pp", "side", "basis", "execute"}
PAIR_KEYS = {"kind", "symbol_a", "symbol_b", "lookback_days", "threshold_pct", "weight_pct", "band_pp", "side", "basis",
             "execute"}


def normalize(spec) -> dict:
    """명세를 검증하고 한 가지 모양으로 바꿔요. 글자(YAML·JSON)나 dict를 받아요. 모르는 항목이 있으면 거부해요."""
    if isinstance(spec, str):
        try:
            spec = yaml.safe_load(spec)
        except yaml.YAMLError as e:
            raise StrategyError(f"명세를 읽지 못했어요 (YAML·JSON): {e}") from None
    if not isinstance(spec, dict):
        raise StrategyError("명세는 항목: 값 모양이에요 (예 kind: MAX_WEIGHT)")
    kind = str(spec.get("kind", "")).strip().upper()
    if kind not in KINDS:
        raise StrategyError(f"전략 종류(kind)는 {', '.join(KINDS)} 가운데 하나예요: {spec.get('kind')}")
    allowed = {"MAX_WEIGHT": MAX_KEYS, "TARGET_WEIGHTS": TARGET_KEYS, "PAIR_SWITCH": PAIR_KEYS}[kind]
    unknown = sorted(set(map(str, spec)) - allowed)
    if unknown:
        raise StrategyError(f"명세에 모르는 항목이 있어요: {', '.join(unknown)} (지어내지 않고 돌려보내요. 쓸 수 있는 항목: "
                            f"{', '.join(sorted(allowed))})")
    out = {"kind": kind,
           "side": _choice(spec, "side", SIDES, "BOTH", "매매 방향(side)"),
           "basis": _choice(spec, "basis", BASES, "CLOSE", "가격 기준(basis)"),
           "execute": _choice(spec, "execute", EXECUTES, "NEXT_OPEN", "실행 시점(execute)"),
           "band_pp": _pct(spec.get("band_pp", "1" if kind == "TARGET_WEIGHTS" else "0.5"), "허용 폭(band_pp)",
                           high=Decimal(50))}
    if kind == "MAX_WEIGHT":
        if "symbol" not in spec:
            raise StrategyError("최대 편입에는 종목(symbol)이 있어야 해요")
        out["symbol"] = _symbol(spec["symbol"])
        cap = spec.get("cap", GUIDE)
        out["cap"] = GUIDE if str(cap).strip().upper() == GUIDE else _pct(cap, "한도(cap)", low_open=True)
        out["buffer_pp"] = _pct(spec.get("buffer_pp", "0.5"), "여유(buffer_pp)", high=Decimal(50))
        if out["cap"] != GUIDE and Decimal(out["buffer_pp"]) >= Decimal(out["cap"]):
            raise StrategyError(f"여유 {out['buffer_pp']}%p가 한도 {out['cap']}%보다 작아야 해요")
        return out
    if kind == "PAIR_SWITCH":
        return _pair(spec, out)
    weights = spec.get("weights")
    if isinstance(weights, str):
        weights = parse_weights(weights)
    if not isinstance(weights, dict) or not weights:
        raise StrategyError("목표 비중에는 종목별 목표(weights: {종목코드: %})가 있어야 해요")
    if len(weights) > MAX_SYMBOLS:
        raise StrategyError(f"목표 비중은 종목 {MAX_SYMBOLS}개까지예요")
    norm = {}
    for sym, w in weights.items():
        s = _symbol(sym)
        if s in norm:
            raise StrategyError(f"같은 종목이 두 번 있어요: {s}")
        norm[s] = _pct(w, f"{s} 목표", low_open=True)
    total = sum(Decimal(v) for v in norm.values())
    if total > HUNDRED:
        raise StrategyError(f"목표 합계 {total}%가 100%를 넘어요 (남는 몫은 예수금이에요)")
    out["weights"] = dict(sorted(norm.items()))
    return out


def _pair(spec: dict, out: dict) -> dict:
    """페어 전환: 두 종목, 평균 기간(영업일), 괴리 기준(%), 페어에 둘 몫(총자산 %). 몫은 문장에 없으면 AI가 물어요(기본값 없음)."""
    for key in ("symbol_a", "symbol_b"):
        if key not in spec:
            raise StrategyError(f"페어 전환에는 두 종목(symbol_a, symbol_b)이 있어야 해요")
        out[key] = _symbol(spec[key])
    if out["symbol_a"] == out["symbol_b"]:
        raise StrategyError("페어의 두 종목이 같아요")
    days = str(spec.get("lookback_days", 20)).strip()
    if not re.fullmatch(r"[0-9]{1,3}", days) or not LOOKBACK[0] <= int(days) <= LOOKBACK[1]:
        raise StrategyError(f"평균 기간(lookback_days)은 {LOOKBACK[0]}~{LOOKBACK[1]}영업일이에요: {spec.get('lookback_days')}")
    out["lookback_days"] = int(days)
    out["threshold_pct"] = _pct(spec.get("threshold_pct", "1"), "괴리 기준(threshold_pct)", high=Decimal(50),
                                low_open=True)
    if spec.get("weight_pct") in (None, ""):
        raise StrategyError("페어에 둘 몫(weight_pct: 총자산의 %)이 있어야 해요")
    out["weight_pct"] = _pct(spec["weight_pct"], "페어 몫(weight_pct)", low_open=True)
    return out


def symbols(spec: dict) -> list[str]:
    """명세가 보는 종목."""
    if spec["kind"] == "MAX_WEIGHT":
        return [spec["symbol"]]
    if spec["kind"] == "PAIR_SWITCH":
        return [spec["symbol_a"], spec["symbol_b"]]
    return list(spec["weights"])


def parse_weights(text: str) -> dict[str, str]:
    """`005930=20/069500=30` (쉼표도 돼요) → {종목코드: %}."""
    out: dict[str, str] = {}
    for part in re.split(r"[/,]", text or ""):
        if not part.strip():
            continue
        sym, sep, w = part.partition("=")
        if not sep:
            raise StrategyError(f"종목별 목표는 종목코드=% 모양이에요 (예 005930=20/069500=30): {part.strip()}")
        out[sym.strip()] = w.strip()
    return out


def from_fields(kind: str, symbols: str, cap: str | None = None, buffer_pp: str | None = None,
                band_pp: str | None = None, side: str | None = None, lookback_days: str | None = None,
                threshold_pct: str | None = None) -> dict:
    """화면 입력 칸으로 명세를 만들어요. 최대 편입은 종목 하나, 목표 비중은 `005930=20/069500=30`,
    페어 전환은 `005930/069500`과 한도 칸에 페어 몫(%)."""
    kind = (kind or "").strip().upper()
    spec: dict = {"kind": kind}
    if kind == "PAIR_SWITCH":
        pair = [x.strip() for x in re.split(r"[/,]", symbols or "") if x.strip()]
        if len(pair) != 2:
            raise StrategyError("페어 전환은 두 종목을 005930/069500처럼 넣어요")
        spec.update(symbol_a=pair[0], symbol_b=pair[1], weight_pct=(cap or "").strip())
        for key, v in (("lookback_days", lookback_days), ("threshold_pct", threshold_pct)):
            if v not in (None, ""):
                spec[key] = v
    elif kind == "MAX_WEIGHT":
        spec["symbol"] = (symbols or "").strip()
        spec["cap"] = (cap or "").strip() or GUIDE
        if buffer_pp not in (None, ""):
            spec["buffer_pp"] = buffer_pp
    else:
        spec["weights"] = parse_weights(symbols)
    if band_pp not in (None, ""):
        spec["band_pp"] = band_pp
    if side:
        spec["side"] = side
    return normalize(spec)


def canonical(spec: dict) -> str:
    return json.dumps(spec, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def spec_hash(spec: dict) -> str:
    """명세 해시: 한 가지 모양으로 바꾼 명세(키 정렬, 공백 없음)의 SHA-256."""
    return hashlib.sha256(canonical(spec).encode("utf-8")).hexdigest()


def cap_text(spec: dict) -> str:
    return "투자 지침 종목 비중 한도" if spec.get("cap") == GUIDE else f"{spec.get('cap')}%"


def rules(spec: dict) -> list[tuple[str, str, str]]:
    """명세를 사람이 읽는 규칙 표로: (블록, 항목, 값). 블록은 출처·지표·조건·동작·실행 시점·승인 방식이에요."""
    side = spec["side"]
    rows = [("출처", "가격", BASES[spec["basis"]]),
            ("출처", "비중 분모", "총자산 (보유 평가 + 결제 후 예수금)")]
    if spec["kind"] == "MAX_WEIGHT":
        target = (f"한도 − {spec['buffer_pp']}%p" if spec["cap"] == GUIDE
                  else f"{Decimal(spec['cap']) - Decimal(spec['buffer_pp'])}%")
        rows += [("지표", "종목", spec["symbol"]),
                 ("지표", "한도", cap_text(spec)),
                 ("지표", "목표 비중", target)]
        if side in ("BOTH", "SELL"):
            rows += [("조건", "매도", "비중 > 한도"), ("동작", "매도", "목표 비중까지 (매도가능수량까지)")]
        if side in ("BOTH", "BUY"):
            rows += [("조건", "매수", f"비중 < 목표 − {spec['band_pp']}%p"),
                     ("동작", "매수", "목표 비중까지 (주문가능금액까지)")]
    elif spec["kind"] == "PAIR_SWITCH":
        a, b, thr = spec["symbol_a"], spec["symbol_b"], spec["threshold_pct"]
        rows += [("출처", "종가 이력", f"최근 {spec['lookback_days']}영업일 (두 종목 모두 원장 종가가 있는 날)"),
                 ("지표", "페어", f"{a} / {b}"),
                 ("지표", "괴리", f"오늘 종가 비율({a}÷{b}) ÷ 기간 평균 비율 − 1"),
                 ("지표", "페어 몫", f"총자산의 {spec['weight_pct']}%"),
                 ("조건", f"{a}가 비쌈", f"괴리 > +{thr}%"),
                 ("조건", f"{b}가 비쌈", f"괴리 < −{thr}%"),
                 ("조건", "그대로", f"괴리가 ±{thr}% 안 (사고팔지 않음)"),
                 ("동작", SIDES[side], f"비싼 쪽 보유분을 팔고, 싼 쪽을 페어 몫까지 삼 (허용 폭 {spec['band_pp']}%p, "
                                       "공매도 없음, 매도 대금은 결제 뒤에 써요)")]
    else:
        for sym, w in spec["weights"].items():
            rows.append(("지표", f"목표 {sym}", f"{w}%"))
        rows.append(("조건", "조정", f"|비중 − 목표| > {spec['band_pp']}%p"))
        rows.append(("동작", SIDES[side], "벗어난 종목만 목표 비중까지 (매도 먼저, 매수는 주문가능금액까지)"))
    rows += [("실행 시점", "주문", EXECUTES[spec["execute"]]),
             ("승인 방식", "주문마다", "바스켓 결재 요청 → 다른 승인자 승인 → run 전송")]
    return rows


# ---------- 전략과 버전 ----------

@dataclass(frozen=True)
class Version:
    strategy_id: str
    version: int
    kind: str
    source_text: str
    spec: dict
    spec_hash: str
    note: str
    written_by: str
    written_at: dt.datetime
    last_action: str | None = None
    last_by: str | None = None
    last_at: dt.datetime | None = None
    last_reason: str = ""
    approved_by: str | None = None       # 마지막 승인자
    approved_at: dt.datetime | None = None
    status: str = "DRAFT"

    @property
    def short_hash(self) -> str:
        return f"{self.spec_hash[:4]}…{self.spec_hash[-2:]}"


@dataclass(frozen=True)
class Strategy:
    strategy_id: str
    account_id: str
    name: str
    created_by: str
    created_at: dt.datetime
    versions: tuple[Version, ...] = ()
    waiting: tuple[str, ...] = ()     # 기다리는 블록 요청서 (완료·범위 밖이 아닌 것, R-166)

    @property
    def latest(self) -> Version | None:
        return self.versions[-1] if self.versions else None

    @property
    def active(self) -> Version | None:
        return next((v for v in self.versions if v.status == "ACTIVE"), None)

    @property
    def status(self) -> str:
        if self.active:
            return "ACTIVE"
        if self.latest:
            return self.latest.status
        return "WAITING" if self.waiting else "DRAFT"

    def version(self, no: int | None) -> Version:
        if no is None:
            if not self.versions:
                raise StrategyError(f"{self.strategy_id}에 아직 버전이 없어요")
            return self.versions[-1]
        for v in self.versions:
            if v.version == no:
                return v
        raise StrategyError(f"{self.strategy_id}에 버전 {no}이 없어요")


def _statuses(rows: list[Version], ever_approved: set[int]) -> list[Version]:
    out = []
    for v in rows:
        st = {None: "DRAFT", "REQUEST": "REQUESTED", "REJECT": "REJECTED", "STOP": "STOPPED"}.get(v.last_action, "ACTIVE")
        if st == "ACTIVE" and any(n > v.version for n in ever_approved):
            st = "SUPERSEDED"
        out.append(replace(v, status=st))
    return out


def load(conn, *, account_id: str | None = None, strategy_id: str | None = None) -> list[Strategy]:
    where, args = [], []
    if account_id:
        where.append("s.account_id = %s")
        args.append(account_id)
    if strategy_id:
        where.append("s.strategy_id = %s")
        args.append(strategy_id.strip().upper())
    cond = (" where " + " and ".join(where)) if where else ""
    heads = conn.execute("select s.strategy_id, s.account_id, s.name, s.created_by, s.created_at from strategies s"
                         + cond + " order by s.strategy_id", args).fetchall()
    vers: dict[str, list[Version]] = {}
    for row in conn.execute(
            "select v.strategy_id, v.version, v.kind, v.source_text, v.spec, v.spec_hash, v.note, v.written_by, v.written_at,"
            " e.action, e.acted_by, e.acted_at, coalesce(e.reason, ''), a.acted_by, a.acted_at"
            " from strategy_versions v join strategies s using (strategy_id)"
            " left join lateral (select action, acted_by, acted_at, reason from strategy_events x"
            "   where x.strategy_id = v.strategy_id and x.version = v.version order by id desc limit 1) e on true"
            " left join lateral (select acted_by, acted_at from strategy_events x where x.strategy_id = v.strategy_id"
            "   and x.version = v.version and x.action = 'APPROVE' order by id desc limit 1) a on true"
            + cond + " order by v.strategy_id, v.version", args):
        vers.setdefault(row[0], []).append(Version(*row))
    waiting: dict[str, list[str]] = {}
    for sid, rid in conn.execute(
            "select distinct l.strategy_id, l.request_id from block_request_links l join strategies s using (strategy_id)"
            " left join lateral (select status from block_request_events x where x.request_id = l.request_id"
            "   order by id desc limit 1) e on true"
            " where coalesce(e.status, 'OPEN') <> all(%s)" + cond.replace(" where ", " and ")
            + " order by l.strategy_id, l.request_id", [list(WAITING_DONE), *args]):
        waiting.setdefault(sid, []).append(rid)
    out = []
    for sid, acct, name, by, at in heads:
        rows = vers.get(sid, [])
        approved = {v.version for v in rows if v.approved_by}
        out.append(Strategy(sid, acct, name, by, at, tuple(_statuses(rows, approved)), tuple(waiting.get(sid, ()))))
    return out


def get(conn, strategy_id: str) -> Strategy:
    found = load(conn, strategy_id=strategy_id or "")
    if not found:
        raise StrategyError(f"없는 전략이에요: {strategy_id}")
    return found[0]


def events(conn, strategy_id: str) -> list[tuple]:
    """승인 이력: (이력 번호, 버전, 처리, 사유, 처리자, 처리 시각), 오래된 것부터."""
    return conn.execute("select id, version, action, reason, acted_by, acted_at from strategy_events"
                        " where strategy_id = %s order by id", ((strategy_id or "").strip().upper(),)).fetchall()


def _lock(conn, strategy_id: str) -> None:
    conn.execute("select pg_advisory_xact_lock(hashtext('ministp.strategy:' || %s))", (strategy_id,))


def add(conn, account_id: str, name: str, today: dt.date) -> str:
    """전략을 만들어요(버전은 아직 없음). 그 계좌의 주문 작성 권한이 있어야 해요."""
    name = (name or "").strip()
    if not name:
        raise StrategyError("전략명을 넣어 주세요")
    if len(name) > 60:
        raise StrategyError("전략명은 60자까지예요")
    user = approval.actor()
    with conn.transaction():
        if not conn.execute("select 1 from trading_accounts where account_id = %s", (account_id,)).fetchone():
            raise StrategyError(f"없는 계좌예요: {account_id}")
        approval.require(conn, user, "ORDER_WRITE", account_id, today)
        sid = terms.next_id(conn, "strategy")
        conn.execute("insert into strategies (strategy_id, account_id, name, created_by) values (%s, %s, %s, %s)",
                     (sid, account_id, name, user))
        audit.record(conn, "STRATEGY_ADD", account_id=account_id, target=sid, detail={"name": name})
    return sid


def save_version(conn, strategy_id: str, source_text: str, spec, today: dt.date, note: str = "") -> Version:
    """원문과 명세를 새 버전으로 쌓아요. 명세는 검증하고 한 가지 모양으로 바꿔 해시와 함께 남겨요."""
    source_text = (source_text or "").strip()
    if not source_text:
        raise StrategyError("원문(운용역 문장)을 넣어 주세요")
    if len(source_text) > 2000:
        raise StrategyError("원문은 2,000자까지예요")
    norm = normalize(spec)
    digest = spec_hash(norm)
    user = approval.actor()
    s = get(conn, strategy_id)
    with conn.transaction():
        _lock(conn, s.strategy_id)
        approval.require(conn, user, "ORDER_WRITE", s.account_id, today)
        s = get(conn, s.strategy_id)
        last = s.latest
        if last and last.spec_hash == digest and last.source_text == source_text:
            raise StrategyError(f"v{last.version}과 원문·명세가 같아요. 바뀐 것이 없으면 새 버전을 만들지 않아요")
        no = (last.version if last else 0) + 1
        conn.execute("insert into strategy_versions (strategy_id, version, kind, source_text, spec, spec_hash, note,"
                     " written_by) values (%s, %s, %s, %s, %s::jsonb, %s, %s, %s)",
                     (s.strategy_id, no, norm["kind"], source_text, canonical(norm), digest, (note or "").strip(), user))
        audit.record(conn, "STRATEGY_VERSION", account_id=s.account_id, target=f"{s.strategy_id}@v{no}",
                     detail={"kind": norm["kind"], "spec_hash": digest})
    return get(conn, s.strategy_id).version(no)


def _event(conn, strategy_id: str, version: int | None, today: dt.date, action: str, reason: str = "") -> Version:
    reason = (reason or "").strip()
    if action in ("REJECT", "STOP") and not reason:
        raise StrategyError(f"{EVENTS[action]} 사유를 넣어 주세요")
    user = approval.actor()
    s = get(conn, strategy_id)
    with conn.transaction():
        _lock(conn, s.strategy_id)
        s = get(conn, s.strategy_id)
        if action == "REQUEST":
            v = s.version(version)
            if v is not s.latest:
                raise StrategyError(f"승인 요청은 가장 새 버전(v{s.latest.version})만 해요")
            if v.status not in ("DRAFT", "STOPPED"):
                raise StrategyError(f"v{v.version}은 {STATUSES[v.status]}이라 승인 요청하지 않아요")
            approval.require(conn, user, "ORDER_WRITE", s.account_id, today)
        elif action in ("APPROVE", "REJECT"):
            v = s.version(version) if version else next((x for x in s.versions if x.status == "REQUESTED"), None)
            if v is None or v.status != "REQUESTED":
                raise StrategyError(f"{s.strategy_id}에 승인 요청한 버전이 없어요")
            if v.written_by == user:
                raise StrategyError(f"v{v.version}을 쓴 사람({user})은 {EVENTS[action]}하지 못해요. 다른 승인권자가 해요")
            approval.require(conn, user, "ORDER_APPROVE", s.account_id, today)
        else:   # STOP
            v = s.active
            if v is None or (version and v.version != version):
                raise StrategyError(f"{s.strategy_id}에 운용 중인 버전이 없어요")
            rights = approval.rights_of(conn, user, s.account_id, today)
            if not ({"ORDER_WRITE", "ORDER_APPROVE"} & set(rights)):
                raise StrategyError(f"{user}에게 이 계좌의 주문 작성·주문 승인 권한이 없어요")
        conn.execute("insert into strategy_events (strategy_id, version, action, reason, acted_by)"
                     " values (%s, %s, %s, %s, %s)", (s.strategy_id, v.version, action, reason, user))
        audit.record(conn, f"STRATEGY_{action}", account_id=s.account_id, target=f"{s.strategy_id}@v{v.version}",
                     detail={"reason": reason} if reason else None)
    return get(conn, s.strategy_id).version(v.version)


def request(conn, strategy_id: str, today: dt.date, version: int | None = None, reason: str = "") -> Version:
    return _event(conn, strategy_id, version, today, "REQUEST", reason)


def approve(conn, strategy_id: str, today: dt.date, version: int | None = None, reason: str = "") -> Version:
    return _event(conn, strategy_id, version, today, "APPROVE", reason)


def reject(conn, strategy_id: str, today: dt.date, reason: str, version: int | None = None) -> Version:
    return _event(conn, strategy_id, version, today, "REJECT", reason)


def stop(conn, strategy_id: str, today: dt.date, reason: str, version: int | None = None) -> Version:
    return _event(conn, strategy_id, version, today, "STOP", reason)


# ---------- 신호 ----------

@dataclass(frozen=True)
class SignalLine:
    symbol: str
    name: str
    side: str | None           # BUY · SELL, 낼 수 없으면 None
    qty: int
    price: int | None
    held: int
    weight: Decimal | None     # 지금 비중 (%)
    target: Decimal | None     # 목표 비중 (%)
    after: Decimal | None      # 주문 뒤 비중 (%)
    note: str = ""

    @property
    def order_value(self) -> int:
        return (self.price or 0) * self.qty


@dataclass(frozen=True)
class Signal:
    strategy: Strategy
    version: Version
    signal_date: dt.date
    lines: tuple[SignalLine, ...] = ()
    inputs: dict = field(default_factory=dict)
    problem: str = ""          # 계산하지 못한 까닭 (가격 없음, 한도 없음 …)
    check: str = ""            # 묶음 검증 미리 보기: 통과 또는 걸린 사유
    requested: str = ""        # 이 신호일에 이미 올린 요청 (R0003-01)
    intraday: bool = False     # 장중 가격이라 아직 올리지 않아요

    @property
    def orders(self) -> list[SignalLine]:
        return [ln for ln in self.lines if ln.side and ln.qty]

    @property
    def can_request(self) -> bool:
        return bool(self.orders) and not self.problem and not self.requested and not self.intraday \
            and self.check == "통과"

    @property
    def summary(self) -> str:
        if self.problem:
            return self.problem
        if not self.orders:
            return "신호 없음"
        sides = {"SELL": "매도", "BUY": "매수"}
        return ", ".join(f"{ln.name or ln.symbol} {sides[ln.side]} {ln.qty:,}주" for ln in self.orders)


def _weight(value: int, total: int) -> Decimal | None:
    return (Decimal(value) * HUNDRED / total).quantize(Decimal("0.01")) if total > 0 else None


def _floor_qty(amount: Decimal, price: int) -> int:
    return int((amount / price).to_integral_value(rounding=ROUND_DOWN)) if price > 0 and amount > 0 else 0


def compute(spec: dict, pf, names: dict[str, str] | None = None, cash_buffer: Decimal = Decimal("0.001"),
            history: dict[dt.date, dict[str, int]] | None = None) -> tuple[list[SignalLine], dict, str]:
    """명세 하나를 계좌의 지금 모습(`basket.Portfolio`)에 대 봐요: (주문안 줄, 근거, 계산하지 못한 까닭).
    DB를 읽지 않는 순수 계산이에요. 수량은 1주 단위로 내려요. 매도는 매도가능수량까지, 매수는 주문가능금액
    (가격 변동·수수료 여유분을 빼고)까지예요. 매도 대금은 결제 전이라 매수에 쓰지 않아요.
    페어 전환은 `history`(날짜별 종가, 신호일까지)가 있어야 해요. 없거나 모자라면 지어내지 않고 까닭을 돌려줘요."""
    names = names or {}
    total = pf.total_assets
    guide = pf.guide
    inputs = {"price_basis": pf.price_basis or "", "total_assets": total, "projected_cash": pf.projected_cash,
              "available_cash": pf.available_cash, "guide": guide.guide_id or "", "symbols": {}}
    if total <= 0:
        return [], inputs, "총자산이 0이에요"
    cap = None
    if spec["kind"] == "MAX_WEIGHT":
        if spec["cap"] == GUIDE:
            if guide.weight_pct is None:
                return [], inputs, f"계좌 지침 {guide.guide_id or '없음'}에 종목 비중 한도가 없어요 (한도를 직접 정한 명세로)"
            cap = Decimal(guide.weight_pct)
        else:
            cap = Decimal(spec["cap"])
        target = cap - Decimal(spec["buffer_pp"])
        inputs.update(cap_pct=str(cap), cap_source="지침 종목 비중" if spec["cap"] == GUIDE else "명세",
                      target_pct=str(target))
        targets = {spec["symbol"]: target}
    elif spec["kind"] == "PAIR_SWITCH":
        targets, why = pair_targets(spec, history or {}, inputs)
        if why:
            return [], inputs, why
    else:
        targets = {s: Decimal(w) for s, w in spec["weights"].items()}
    return _trade(targets, cap, spec, pf, names, inputs, cash_buffer)


def pair_gap(spec: dict, history: dict[dt.date, dict[str, int]]) -> dict:
    """페어 괴리: 두 종목 모두 종가가 있는 최근 `lookback_days`일의 종가 비율(A÷B)과 그 평균, 오늘(마지막 날) 괴리(%).
    날이 모자라면 `short`에 모자란 날 수. 계산은 소수 여섯째 자리, 괴리는 둘째 자리까지."""
    a, b, n = spec["symbol_a"], spec["symbol_b"], spec["lookback_days"]
    days = [d for d in sorted(history) if history[d].get(a) and history[d].get(b)][-n:]
    out = {"symbol_a": a, "symbol_b": b, "lookback_days": n, "days": len(days),
           "from": str(days[0]) if days else None, "to": str(days[-1]) if days else None}
    if len(days) < n:
        return out | {"short": n - len(days)}
    ratios = [Decimal(history[d][a]) / Decimal(history[d][b]) for d in days]
    mean = sum(ratios) / len(ratios)
    gap = ((ratios[-1] / mean - 1) * HUNDRED).quantize(Decimal("0.01"))
    q = Decimal("0.000001")
    return out | {"ratio": str(ratios[-1].quantize(q)), "mean": str(mean.quantize(q)), "gap_pct": str(gap),
                  "close_a": history[days[-1]][a], "close_b": history[days[-1]][b]}


def pair_targets(spec: dict, history: dict, inputs: dict) -> tuple[dict[str, Decimal], str]:
    """괴리로 두 종목의 목표 비중을 정해요: 비싼 쪽 0, 싼 쪽 페어 몫. 기준 안이면 목표 없음(그대로)."""
    gap = pair_gap(spec, history)
    inputs["pair"] = gap
    if gap.get("short"):
        return {}, (f"종가 이력이 모자라요: 두 종목 모두 원장 종가가 있는 날이 {gap['days']}일 "
                    f"(평균 기간 {spec['lookback_days']}영업일). 종가가 쌓이면 계산해요")
    a, b, thr, w = spec["symbol_a"], spec["symbol_b"], Decimal(spec["threshold_pct"]), Decimal(spec["weight_pct"])
    g = Decimal(gap["gap_pct"])
    if g > thr:
        inputs["pair"]["decision"] = f"{a}가 평균보다 {g}% 비싸요 → {a} 팔고 {b} 삼"
        return {a: Decimal(0), b: w}, ""
    if g < -thr:
        inputs["pair"]["decision"] = f"{b}가 평균보다 {-g}% 비싸요 → {b} 팔고 {a} 삼"
        return {a: w, b: Decimal(0)}, ""
    inputs["pair"]["decision"] = f"괴리 {g}%가 기준 ±{thr}% 안이라 그대로 둬요"
    return {}, ""


def _trade(targets: dict[str, Decimal], cap: Decimal | None, spec: dict, pf, names: dict, inputs: dict,
           cash_buffer: Decimal) -> tuple[list[SignalLine], dict, str]:
    """목표 비중으로 주문안 줄을 계산해요 (세 명세 공통)."""
    total = pf.total_assets
    band = Decimal(spec["band_pp"])
    side = spec["side"]
    if spec["kind"] == "PAIR_SWITCH" and not targets:      # 괴리가 기준 안: 두 종목을 보여만 줘요
        lines = []
        for s in symbols(spec):
            price, held = pf.prices.get(s), pf.held_qty.get(s, 0)
            w = _weight(held * price, total) if price else None
            inputs["symbols"][s] = {"price": price, "held": held, "sellable": pf.sellable_qty.get(s, 0),
                                    "weight": str(w) if w is not None else None, "target": None}
            lines.append(SignalLine(s, names.get(s, s), None, 0, price, held, w, None, w, "괴리가 기준 안"))
        inputs["result"] = []
        return lines, inputs, ""
    missing = [s for s in targets if not pf.prices.get(s)]
    for s in targets:
        price = pf.prices.get(s)
        held = pf.held_qty.get(s, 0)
        inputs["symbols"][s] = {"price": price, "held": held, "sellable": pf.sellable_qty.get(s, 0),
                                "weight": str(_weight(held * price, total)) if price else None,
                                "target": str(targets[s])}
    if missing:
        return [], inputs, f"가격이 없는 종목이 있어요: {', '.join(missing)}"
    sells, buys, idle = [], [], []
    for s, tgt in targets.items():
        price, held = pf.prices[s], pf.held_qty.get(s, 0)
        w = _weight(held * price, total)
        want = _floor_qty(tgt * total / HUNDRED, price)
        name = names.get(s, s)
        if cap is not None:          # 최대 편입: 한도를 넘으면 팔고, 목표 − 허용 폭보다 낮으면 삼
            over, under = w > cap, w < tgt - band
        else:
            over, under = w > tgt + band, w < tgt - band
        if over and side in ("BOTH", "SELL") and want < held:
            qty, note = held - want, ""
            sellable = pf.sellable_qty.get(s, 0)
            if qty > sellable:
                qty, note = sellable, f"매도가능 {sellable:,}주까지 (미체결 매도가 있어요)"
            sells.append(SignalLine(s, name, "SELL", qty, price, held, w, tgt, None, note))
        elif under and side in ("BOTH", "BUY") and want > held:
            buys.append(SignalLine(s, name, "BUY", want - held, price, held, w, tgt, None))
        else:
            idle.append(SignalLine(s, name, None, 0, price, held, w, tgt, w,
                                   "범위 안" if not (over or under) else "명세가 이 방향은 하지 않아요"))
    cash = Decimal(pf.available_cash)
    capped = []
    for ln in buys:
        afford = _floor_qty(cash / (1 + cash_buffer), ln.price)
        qty, note = ln.qty, ""
        if qty > afford:
            qty, note = afford, f"주문가능금액으로 {afford:,}주까지 (목표까지 {ln.qty:,}주)"
        cash -= Decimal(qty * ln.price) * (1 + cash_buffer)
        capped.append(replace(ln, qty=qty, note=note))
    lines = []
    for ln in sells + capped:
        moved = ln.held + (ln.qty if ln.side == "BUY" else -ln.qty)
        lines.append(replace(ln, after=_weight(moved * ln.price, total)))
    lines += idle
    inputs["result"] = [{"symbol": ln.symbol, "side": ln.side, "qty": ln.qty, "after": str(ln.after)}
                        for ln in lines if ln.side and ln.qty]
    return lines, inputs, ""


# ---------- 일회성 주문안 (AI 실행 요청, 12/10 사용자) ----------
# 전략과 달리 버전·승인 이력이 없는 한 번짜리 주문안이에요. AI는 주문안의 모양만 내고(비중 명세 또는 종목·방향·수량),
# 수량·비중·묶음 검증은 이 모듈이 계좌의 지금 모습으로 계산해요. 주문은 사람이 주문 화면(STP-1210)으로 넘겨 결재
# 요청해요. 이 모듈은 주문안을 저장하지 않아요(작업 결과에만 남아요).
PLAN_SIDES = {"BUY": "매수", "SELL": "매도"}


def normalize_plan(plan) -> dict:
    """주문안을 검증해 한 가지 모양으로: {"spec": 명세} 또는 {"orders": [{symbol, side, qty}]} 가운데 하나.
    비중 명세의 허용 폭(band_pp)은 말이 없으면 0이에요(일회성이라 목표에 바로 맞춰요)."""
    if not isinstance(plan, dict):
        raise StrategyError("주문안은 spec이나 orders가 있는 항목: 값 모양이에요")
    spec, orders = plan.get("spec"), plan.get("orders")
    if bool(spec) == bool(orders):
        raise StrategyError("주문안은 비중 명세(spec)나 주문 목록(orders) 가운데 하나만 적어요")
    if spec:
        if isinstance(spec, str):
            spec = yaml.safe_load(spec)
        if not isinstance(spec, dict):
            raise StrategyError("비중 명세(spec)는 항목: 값 모양이에요")
        norm = normalize({"band_pp": "0", **spec})
        if norm["kind"] == "PAIR_SWITCH":
            raise StrategyError("페어 전환은 전략으로 맡겨요(전략 번역). 실행 요청의 주문안은 비중 맞추기나 주문 지정이에요")
        return {"spec": norm}
    if not isinstance(orders, list):
        raise StrategyError("주문 목록(orders)은 [{symbol, side, qty}] 모양이에요")
    if len(orders) > MAX_SYMBOLS:
        raise StrategyError(f"주문안은 종목 {MAX_SYMBOLS}개까지예요")
    out, seen = [], set()
    for o in orders:
        if not isinstance(o, dict):
            raise StrategyError("주문 한 줄은 {symbol, side, qty} 모양이에요")
        unknown = sorted(set(map(str, o)) - {"symbol", "side", "qty"})
        if unknown:
            raise StrategyError(f"주문 줄에 모르는 항목이 있어요: {', '.join(unknown)} (지정가·조건은 주문 화면에서 사람이 정해요)")
        sym = _symbol(o.get("symbol"))
        side = str(o.get("side", "")).strip().upper()
        if side not in PLAN_SIDES:
            raise StrategyError(f"방향(side)은 BUY 또는 SELL이에요: {o.get('side')}")
        qty = o.get("qty")
        if isinstance(qty, bool) or not re.fullmatch(r"[1-9][0-9]{0,8}", str(qty).replace(",", "").strip()):
            raise StrategyError(f"{sym} 수량(qty)은 1주 이상의 정수예요: {qty}")
        if sym in seen:
            raise StrategyError(f"같은 종목이 두 번 있어요: {sym} (한 줄로 합쳐요)")
        seen.add(sym)
        out.append({"symbol": sym, "side": side, "qty": int(str(qty).replace(",", "").strip())})
    return {"orders": out}


def plan_symbols(plan: dict) -> list[str]:
    if "orders" in plan:
        return [o["symbol"] for o in plan["orders"]]
    return symbols(plan["spec"])


def plan_text(plan: dict, names: dict[str, str] | None = None) -> str:
    """주문안을 한 줄로: `비중 맞추기 · KODEX 200 20%, 삼성전자 10%` 또는 `주문 지정 · KODEX 200 매수 100주`."""
    names = names or {}
    if "orders" in plan:
        return "주문 지정 · " + ", ".join(f"{names.get(o['symbol'], o['symbol'])} {PLAN_SIDES[o['side']]} {o['qty']:,}주"
                                      for o in plan["orders"])
    spec = plan["spec"]
    side = "" if spec["side"] == "BOTH" else f" ({SIDES[spec['side']]})"
    if spec["kind"] == "MAX_WEIGHT":
        return (f"한도까지 채우기 · {names.get(spec['symbol'], spec['symbol'])} {cap_text(spec)} − "
                f"{spec['buffer_pp']}%p{side}")
    return "비중 맞추기 · " + ", ".join(f"{names.get(s, s)} {w}%" for s, w in spec["weights"].items()) + side


def plan_lines(plan: dict, pf, names: dict[str, str] | None = None) -> tuple[list[SignalLine], dict, str]:
    """주문안을 계좌의 지금 모습에 대 봐요: `compute`와 같은 (주문안 줄, 근거, 계산하지 못한 까닭). 순수 계산이에요.
    비중 명세는 전략 신호와 같은 계산이고, 주문 지정은 수량을 그대로 두고(바꾸지 않아요) 비중만 계산해요.
    매도가능수량·주문가능금액을 넘는 줄은 비고로 알리고, 묶음 검증이 막아요."""
    if "spec" in plan:
        return compute(plan["spec"], pf, names)
    names = names or {}
    total = pf.total_assets
    inputs = {"price_basis": pf.price_basis or "", "total_assets": total, "projected_cash": pf.projected_cash,
              "available_cash": pf.available_cash, "guide": pf.guide.guide_id or "", "symbols": {}}
    if total <= 0:
        return [], inputs, "총자산이 0이에요"
    missing = [o["symbol"] for o in plan["orders"] if not pf.prices.get(o["symbol"])]
    if missing:
        return [], inputs, f"가격이 없는 종목이 있어요: {', '.join(missing)}"
    lines = []
    for o in sorted(plan["orders"], key=lambda o: o["side"] != "SELL"):   # 매도 먼저
        s, qty, price = o["symbol"], o["qty"], pf.prices[o["symbol"]]
        held, sellable = pf.held_qty.get(s, 0), pf.sellable_qty.get(s, 0)
        moved = held + (qty if o["side"] == "BUY" else -qty)
        note = f"매도가능 {sellable:,}주보다 많아요" if o["side"] == "SELL" and qty > sellable else ""
        inputs["symbols"][s] = {"price": price, "held": held, "sellable": sellable,
                                "weight": str(_weight(held * price, total))}
        lines.append(SignalLine(s, names.get(s, s), o["side"], qty, price, held, _weight(held * price, total), None,
                                _weight(max(moved, 0) * price, total), note))
    buy = sum(ln.order_value for ln in lines if ln.side == "BUY")
    if buy > pf.available_cash:
        lines = [replace(ln, note=ln.note or f"매수 합계 {buy:,}원이 주문가능금액 {pf.available_cash:,}원보다 많아요")
                 if ln.side == "BUY" else ln for ln in lines]
    inputs["result"] = [{"symbol": ln.symbol, "side": ln.side, "qty": ln.qty, "after": str(ln.after)} for ln in lines]
    return lines, inputs, ""


def is_intraday(calendar, now: dt.datetime) -> bool:
    """영업일 장 마감(평소 15:30, 거래시간이 바뀐 날은 그날 마감, R-160) 전이면 장중이에요. 종가 기준 전략은 그 뒤에 계산해요."""
    return calendar.is_business_day(now.date()) and now.time() < calendar.hours(now.date()).close


def _requested(conn, strategy_id: str, day: dt.date) -> str:
    """이 신호일에 이미 올린, 아직 살아 있는(반려·취소·만료가 아닌) 요청: `12-11 R0003` (주문일과 주문지 번호)."""
    from .numbering import request_number
    row = conn.execute(
        "select o.trade_date, o.request_no from strategy_orders o join order_requests_v q using (trade_date, request_no)"
        " where o.strategy_id = %s and o.signal_date = %s and q.status <> all(%s)"
        " order by o.trade_date desc, o.request_no desc limit 1", (strategy_id, day, list(DEAD))).fetchone()
    return f"{row[0]:%m-%d} {request_number(row[1])}" if row else ""


def preview_check(books, pf, lines: list[SignalLine], today: dt.date) -> str:
    """묶음 검증(R-98) 미리 보기: 결재 요청 때와 같은 검사를 쓰지 않고 돌려 봐요. 통과 또는 걸린 사유."""
    from .precheck import check_set
    orders = [ln for ln in lines if ln.side and ln.qty]
    if not orders:
        return ""
    from .ledger import Side
    state = replace(pf.state(), active=books.status == "OPEN")
    live = approval.requests(books.conn, account_id=books.account_id, from_date=today, statuses=approval.LIVE)
    selected = [approval._proposed(state, ln.symbol, Side(ln.side), ln.qty, None, f"#{i}", "new")
                for i, ln in enumerate(orders, 1)]
    return approval.describe(check_set(state, selected, approval._held(state, live)))


def signals(books, pf, today: dt.date, calendar, now: dt.datetime, *, strategy_id: str | None = None) -> list[Signal]:
    """계좌의 운용 중인 전략마다 오늘 신호. 계산만 하고 쓰지 않아요."""
    conn = books.conn
    names = {s: i.name for s, i in pf.instruments.items()}
    intraday = is_intraday(calendar, now)
    out = []
    for s in load(conn, account_id=books.account_id, strategy_id=strategy_id):
        v = s.active
        if v is None:
            continue
        for sym in symbols(v.spec):
            if sym not in names:
                row = conn.execute("select name from instrument_master where symbol = %s"
                                   " order by valid_from desc, master_id desc limit 1",
                                   (sym,)).fetchone()
                names[sym] = row[0] if row else sym
        if spec_hash(v.spec) != v.spec_hash:     # 승인한 명세와 다른 명세로는 계산하지 않아요
            lines, inputs, problem = [], {}, "명세 해시가 승인한 명세와 맞지 않아요 (strategy show로 확인)"
        else:
            lines, inputs, problem = compute(v.spec, pf, names, history=_history(conn, v.spec, today))
        inputs.update(strategy_id=s.strategy_id, version=v.version, spec_hash=v.spec_hash, signal_date=str(today))
        check = "" if problem else preview_check(books, pf, lines, today)
        out.append(Signal(s, v, today, tuple(lines), inputs, problem, check, _requested(conn, s.strategy_id, today),
                          intraday))
    return out


def _history(conn, spec: dict, today: dt.date) -> dict | None:
    """페어 전환이 쓰는 종가 이력: 신호일까지 원장 종가(실험실과 같은 출처). 다른 명세는 이력을 쓰지 않아요."""
    if spec["kind"] != "PAIR_SWITCH":
        return None
    from .strategy_lab import closes
    span = dt.timedelta(days=spec["lookback_days"] * 7 // 5 + 30)
    return closes(conn, symbols(spec), today - span, today)


def request_signal(books, pf, strategy_id: str, today: dt.date, calendar, now: dt.datetime) -> tuple[list, Signal]:
    """운용 중인 버전의 오늘 신호를 바스켓 한 건(시장가)으로 결재 요청하고 전략 주문에 근거를 남겨요.
    주문일은 신호일 다음 영업일(다음 영업일 시가)이에요. 묶음 검증을 통과해야 올라가요."""
    from .ledger import Side
    found = signals(books, pf, today, calendar, now, strategy_id=strategy_id)
    if not found:
        s = get(books.conn, strategy_id)
        if s.account_id != books.account_id:
            raise StrategyError(f"{s.strategy_id}은 계좌 {s.account_id}의 전략이에요")
        raise StrategyError(f"{s.strategy_id}에 운용 중인 버전이 없어요 (승인된 버전만 신호를 계산해요)")
    sig = found[0]
    if sig.problem:
        raise StrategyError(f"신호를 계산하지 못했어요: {sig.problem}")
    if sig.requested:
        raise StrategyError(f"{sig.strategy.strategy_id}의 {today} 신호는 이미 결재 요청했어요 ({sig.requested})")
    if sig.intraday:
        raise StrategyError("장중이에요. 종가 기준 전략은 장 마감(15:30) 뒤에 결재 요청해요")
    if not sig.orders:
        raise StrategyError("낼 주문 줄이 없어요 (신호 없음)")
    trade_date = calendar.add_business_days(today, 1)
    conn = books.conn
    with conn.transaction():
        _lock(conn, sig.strategy.strategy_id)
        if _requested(conn, sig.strategy.strategy_id, today):
            raise StrategyError("같은 신호일의 요청이 방금 올라갔어요")
        keys, _ = approval.submit(books, today, trade_date,
                                  [approval.Line(ln.symbol, Side(ln.side), ln.qty, None) for ln in sig.orders],
                                  basket=True, now=now, prices=pf.prices)
        key = keys[0]
        conn.execute("insert into strategy_orders (trade_date, request_no, strategy_id, version, spec_hash, signal_date,"
                     " inputs) values (%s, %s, %s, %s, %s, %s, %s::jsonb)",
                     (key.trade_date, key.request_no, sig.strategy.strategy_id, sig.version.version,
                      sig.version.spec_hash, today, json.dumps(sig.inputs, ensure_ascii=False, default=str)))
        audit.record(conn, "STRATEGY_ORDER", account_id=books.account_id,
                     target=f"{sig.strategy.strategy_id}@v{sig.version.version}",
                     detail={"request": str(key), "signal_date": today, "spec_hash": sig.version.spec_hash,
                             "lines": len(sig.orders)})
    return keys, sig


def orders(conn, *, account_id: str | None = None, strategy_id: str | None = None) -> list[tuple]:
    """전략 주문: (주문일, 요청 번호, 전략 ID, 버전, 명세 해시, 신호일, 요청 상태, 줄 수, 근거, 기록 시각), 새 것부터."""
    where, args = [], []
    if account_id:
        where.append("q.account_id = %s")
        args.append(account_id)
    if strategy_id:
        where.append("o.strategy_id = %s")
        args.append(strategy_id.strip().upper())
    cond = (" where " + " and ".join(where)) if where else ""
    return conn.execute(
        "select o.trade_date, o.request_no, o.strategy_id, o.version, o.spec_hash, o.signal_date, q.status,"
        " (select count(*) from order_request_lines l where l.trade_date = o.trade_date and l.request_no = o.request_no),"
        " o.inputs, o.created_at from strategy_orders o join order_requests_v q using (trade_date, request_no)"
        + cond + " order by o.trade_date desc, o.request_no desc", args).fetchall()


def check(conn) -> list[str]:
    """저장된 명세 해시가 명세에서 다시 계산한 값과 같은지 (같지 않으면 누가 명세를 바꿨거나 저장이 틀렸어요)."""
    problems = []
    for sid, no, spec, digest in conn.execute(
            "select strategy_id, version, spec, spec_hash from strategy_versions order by strategy_id, version"):
        if spec_hash(spec) != digest:
            problems.append(f"{sid} v{no}: 명세 해시가 명세와 맞지 않아요")
    return problems
