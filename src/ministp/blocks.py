"""블록 카탈로그와 블록 요청서 (R-131, D11).

전략 명세는 블록(데이터 출처·지표·조건·동작·실행 시점)을 조합한 것이에요. 카탈로그는 지금 명세가 쓸 수 있는 블록이고
(코드에 있음), 번역하다 없는 블록을 만나면 AI는 지어내지 않고 요청서로 모아요. 같은 블록을 기다리는 전략 수가
개발 우선순위예요. 블록을 만드는 일은 사람이 코드로 하고 리뷰·배포 경로를 거쳐요(LLM이 만든 코드를 바로 쓰지 않아요).
"""
import datetime as dt
import re
from dataclasses import dataclass

from . import approval, audit, terms
from .ops import OpsError

KINDS = {"SOURCE": "데이터 출처", "METRIC": "지표", "CONDITION": "조건", "ACTION": "동작", "TIMING": "실행 시점"}
STATUSES = {"OPEN": "접수", "REVIEW": "검토 중", "NEED_DATA": "데이터 필요", "OUT_OF_SCOPE": "범위 밖",
            "BUILDING": "개발 중", "DONE": "완료"}
EVENTS = {k: v for k, v in STATUSES.items() if k != "OPEN"}
CODE_RE = re.compile(r"^[a-z][a-z0-9_]{1,39}$")


class BlockError(OpsError):
    pass


@dataclass(frozen=True)
class Block:
    code: str
    kind: str
    name: str
    spec: str           # 명세에서 쓰는 자리
    kinds: tuple        # 이 블록을 쓰는 전략 종류
    note: str


ALL = ("MAX_WEIGHT", "TARGET_WEIGHTS", "PAIR_SWITCH")
CATALOG = (
    Block("price_close", "SOURCE", "종가", "basis: CLOSE", ALL,
          "원장 평가 이벤트의 종가. 장 마감(15:30) 뒤에만 계산해요"),
    Block("total_assets", "SOURCE", "총자산", "(항상)", ALL,
          "비중의 분모 = 보유 평가 + 결제 후 예수금"),
    Block("guide_symbol_cap", "SOURCE", "지침 종목 비중 한도", "cap: GUIDE", ("MAX_WEIGHT",),
          "계좌에 매핑된 투자 지침의 종목 비중 한도"),
    Block("close_history", "SOURCE", "종가 이력", "lookback_days", ("PAIR_SWITCH",),
          "신호일까지 원장이 받은 날짜별 종가(보유해 평가한 날만). 모자라면 계산하지 않아요 (R-166)"),
    Block("symbol_weight", "METRIC", "종목 비중", "symbol / weights", ALL,
          "종목 평가금액 ÷ 총자산"),
    Block("pair_ratio_gap", "METRIC", "페어 괴리", "symbol_a, symbol_b, lookback_days", ("PAIR_SWITCH",),
          "오늘 종가 비율(A÷B) ÷ 최근 N영업일 평균 비율 − 1 (%)"),
    Block("weight_above_cap", "CONDITION", "한도 초과", "cap", ("MAX_WEIGHT",), "비중 > 한도면 판다"),
    Block("weight_below_target", "CONDITION", "목표 미달", "buffer_pp, band_pp", ("MAX_WEIGHT",),
          "비중 < 한도 − 여유 − 허용 폭이면 산다"),
    Block("weight_out_of_band", "CONDITION", "허용 폭 이탈", "band_pp", ("TARGET_WEIGHTS",),
          "|비중 − 목표| > 허용 폭인 종목만 고친다"),
    Block("gap_over_threshold", "CONDITION", "괴리 기준 초과", "threshold_pct", ("PAIR_SWITCH",),
          "|괴리| > 기준이면 비싼 쪽·싼 쪽이 정해지고, 기준 안이면 그대로 둔다"),
    Block("trade_to_target", "ACTION", "목표까지 사고팔기", "side: BOTH/BUY/SELL", ("MAX_WEIGHT", "TARGET_WEIGHTS"),
          "매도 먼저, 매수는 주문가능금액까지. 공매도 없음"),
    Block("switch_to_cheaper", "ACTION", "싼 쪽으로 갈아타기", "weight_pct, band_pp", ("PAIR_SWITCH",),
          "비싼 쪽 보유분을 팔고 싼 쪽을 페어 몫(총자산 %)까지 산다. 공매도 없음, 매도 대금은 결제 뒤에 써요"),
    Block("close_then_next_open", "TIMING", "마감 뒤 계산 → 다음 영업일 시가", "execute: NEXT_OPEN", ALL,
          "다음 영업일 시장가 바스켓 결재 요청 한 건"),
)
BY_CODE = {b.code: b for b in CATALOG}


def usage(conn) -> dict[str, tuple[int, int]]:
    """블록마다 (그 블록을 쓰는 전략 버전 수, 운용 중인 전략 수)."""
    from . import strategy_ops as so
    versions: dict[str, int] = {}
    active: dict[str, int] = {}
    for s in so.load(conn):
        for v in s.versions:
            for b in uses(v.spec):
                versions[b] = versions.get(b, 0) + 1
        if s.active:
            for b in uses(s.active.spec):
                active[b] = active.get(b, 0) + 1
    return {b.code: (versions.get(b.code, 0), active.get(b.code, 0)) for b in CATALOG}


def uses(spec: dict) -> list[str]:
    out = [b.code for b in CATALOG if spec.get("kind") in b.kinds]
    if spec.get("kind") == "MAX_WEIGHT" and spec.get("cap") != "GUIDE":
        out.remove("guide_symbol_cap")
    return out


def describe() -> str:
    """AI 작업자에게 주는 카탈로그 (한 줄에 블록 하나)."""
    return "\n".join(f"- {b.code} ({KINDS[b.kind]} · {b.name}): {b.note}. 명세: {b.spec}" for b in CATALOG)


# ---------- 요청서 ----------

@dataclass(frozen=True)
class Request:
    request_id: str
    block_code: str
    block_kind: str
    summary: str
    created_by: str
    created_at: dt.datetime
    status: str
    note: str
    acted_at: dt.datetime | None
    links: int
    strategies: int


_REQ = ("select r.request_id, r.block_code, r.block_kind, r.summary, r.created_by, r.created_at,"
        " coalesce(e.status, 'OPEN'), coalesce(e.note, ''), e.acted_at,"
        " (select count(*) from block_request_links l where l.request_id = r.request_id),"
        " (select count(distinct l.strategy_id) from block_request_links l where l.request_id = r.request_id)"
        " from block_requests r left join lateral (select status, note, acted_at from block_request_events x"
        "   where x.request_id = r.request_id order by id desc limit 1) e on true")


def requests(conn, *, status: str | None = None) -> list[Request]:
    """요청서, 기다리는 전략이 많은 것부터 (끝난 것은 뒤로)."""
    rows = [Request(*r) for r in conn.execute(_REQ + " order by r.request_id")]
    if status:
        rows = [r for r in rows if r.status == status]
    closed = ("DONE", "OUT_OF_SCOPE")
    return sorted(rows, key=lambda r: (r.status in closed, -r.strategies, -r.links, r.request_id))


def get(conn, request_id: str) -> Request:
    row = conn.execute(_REQ + " where r.request_id = %s", ((request_id or "").strip().upper(),)).fetchone()
    if row is None:
        raise BlockError(f"없는 블록 요청이에요: {request_id}")
    return Request(*row)


def links(conn, request_id: str) -> list[tuple]:
    """(전략 ID, 전략명, 작업 요청일, 작업 번호, 문장, 잇댄 사람, 잇댄 시각)."""
    return conn.execute(
        "select l.strategy_id, s.name, l.job_date, l.job_no, l.quote, l.linked_by, l.linked_at"
        " from block_request_links l left join strategies s using (strategy_id)"
        " where l.request_id = %s order by l.id desc", ((request_id or "").strip().upper(),)).fetchall()


def history(conn, request_id: str) -> list[tuple]:
    return conn.execute("select status, note, acted_by, acted_at from block_request_events where request_id = %s"
                        " order by id desc", ((request_id or "").strip().upper(),)).fetchall()


def request(conn, block_code: str, block_kind: str, summary: str, quote: str, today: dt.date, *,
            strategy_id: str | None = None, job: tuple[dt.date, int] | None = None) -> str:
    """없는 블록을 요청서로 모아요. 같은 블록 코드가 이미 있으면 문장만 잇대요(기다리는 전략 수가 늘어요).
    전략이 있으면 그 계좌의 주문 작성 권한이 있어야 해요."""
    code = (block_code or "").strip().lower()
    if not CODE_RE.match(code):
        raise BlockError(f"블록 코드는 영문 소문자로 시작하는 2~40자(소문자·숫자·_)예요: {block_code}")
    if code in BY_CODE:
        raise BlockError(f"{code}는 이미 카탈로그에 있는 블록이에요")
    kind = (block_kind or "").strip().upper()
    if kind not in KINDS:
        raise BlockError(f"블록 종류는 {', '.join(KINDS)} 가운데 하나예요: {block_kind}")
    quote = (quote or "").strip()[:400]
    if not quote:
        raise BlockError("이 블록이 필요한 문장을 넣어 주세요")
    summary = (summary or "").strip()[:200] or quote[:200]
    user = approval.actor()
    with conn.transaction():
        if strategy_id:
            row = conn.execute("select account_id from strategies where strategy_id = %s", (strategy_id,)).fetchone()
            if row is None:
                raise BlockError(f"없는 전략이에요: {strategy_id}")
            approval.require(conn, user, "ORDER_WRITE", row[0], today)
        conn.execute("select pg_advisory_xact_lock(hashtext('ministp.block:' || %s))", (code,))
        found = conn.execute("select request_id from block_requests where block_code = %s", (code,)).fetchone()
        if found:
            rid = found[0]
        else:
            rid = terms.next_id(conn, "block")
            conn.execute("insert into block_requests (request_id, block_code, block_kind, summary, created_by)"
                         " values (%s, %s, %s, %s, %s)", (rid, code, kind, summary, user))
        conn.execute("insert into block_request_links (request_id, strategy_id, job_date, job_no, quote, linked_by)"
                     " values (%s, %s, %s, %s, %s, %s)",
                     (rid, strategy_id, job[0] if job else None, job[1] if job else None, quote, user))
        audit.record(conn, "BLOCK_REQUEST", target=rid,
                     detail={"block": code, "kind": kind, "strategy": strategy_id, "new": not found})
    return rid


def set_status(conn, request_id: str, status: str, note: str, today: dt.date) -> Request:
    """요청서 처리 상태를 남겨요(AI 운영 권한). 범위 밖·데이터 필요는 사유가 있어야 해요."""
    status = (status or "").strip().upper()
    if status not in EVENTS:
        raise BlockError(f"처리 상태는 {', '.join(EVENTS)} 가운데 하나예요: {status}")
    note = (note or "").strip()
    if status in ("OUT_OF_SCOPE", "NEED_DATA") and not note:
        raise BlockError(f"{STATUSES[status]} 사유를 넣어 주세요")
    user = approval.actor()
    with conn.transaction():
        r = get(conn, request_id)
        approval.require(conn, user, "AI_ADMIN", None, today)
        if r.status == status:
            raise BlockError(f"{r.request_id}은 이미 {STATUSES[status]}이에요")
        conn.execute("insert into block_request_events (request_id, status, note, acted_by) values (%s, %s, %s, %s)",
                     (r.request_id, status, note, user))
        audit.record(conn, "BLOCK_STATUS", target=r.request_id, detail={"status": status, "note": note or None})
    return get(conn, request_id)
