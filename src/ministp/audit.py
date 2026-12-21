"""감사 로그 (ERD v2.3): who did what, when, through which door, and how it ended.

The ledger records what happened to the books. This records what the operator
did to the system: every order attempt, every close, judgement, account or code
change, whether it was done, refused by a rule, or failed. A refused action
changes nothing else, so this row is the only trace it leaves.

Rules it keeps:

* The function that changes something writes the row itself (`record`), in the
  same transaction when the caller holds one. If the row cannot be written, the
  change does not happen.
* A refusal is recorded where the request came in (the console or a screen),
  because the function that refused has already rolled back (`refusals`).
* Rows are append-only and chained: each carries the hash of the one before it
  and its own, both set by the database, so a row edited or removed in the
  middle is found by `verify` (`ministp_audit_chain`, `ministp_audit_hash`).
* Never a key, a password or an account number: there are none in the
  arguments this sees, and callers pass only what they would print.
"""
import contextlib
import contextvars
import datetime as dt
import getpass
from dataclasses import dataclass

import psycopg
from psycopg.types.json import Jsonb

CHANNELS = {"CLI": "명령", "UI": "화면", "SYSTEM": "시스템"}
OUTCOMES = {"DONE": "처리", "REFUSED": "거부", "FAILED": "실패"}
# What can be done to the system from outside, by code. The common codes (AUDIT_ACTION) name them.
ACTIONS = {
    "OPEN": "원장 시작",
    "ORDER": "주문",
    "ORDER_CANCEL": "주문 취소",
    "DAILY": "일일 마감·대사",
    "CLOSE": "장부 마감",
    "RESOLVE": "불일치 원인 판단",
    "INSTRUMENT_ADD": "종목 등록",
    "CUSTOMER_ADD": "법인 등록 (v2.14 전 코드)",
    "ACCOUNT_ADD": "계좌 등록",
    "ACCOUNT_STATUS": "계좌 상태 변경",
    "CODE_GROUP_ADD": "코드 그룹 추가",
    "CODE_ADD": "코드 추가",
    "CODE_RENAME": "코드명 변경",
    "CODE_USE": "코드 사용 여부 변경",
    "DB_MIGRATE": "스키마 마이그레이션",
    "CORPORATE_ACTION_ADD": "권리 등록",
    "CORPORATE_ACTION_CANCEL": "권리 취소",
    "DIVIDEND_PAY": "배당 입금 기록",
    "CASH_DEPOSIT": "입금 기록",
    "CASH_WITHDRAW": "출금 기록",
    "CASH_TRANSFER": "계좌 간 대체",
    "ADJUSTMENT_ADD": "수동 조정",
    "ADJUSTMENT_CANCEL": "수동 조정 취소",
    "MASTER_LOAD": "종목 마스터 적재",
    "USER_ADD": "사용자 등록",
    "RIGHT_GRANT": "권한 부여",
    "RIGHT_REVOKE": "권한 회수",
    "ORDER_REQUEST": "주문 결재 요청",
    "ORDER_APPROVE": "주문 승인",
    "ORDER_REJECT": "주문 반려",
    "ORDER_REQUEST_CANCEL": "주문 요청 취소",
    "ORDER_CONFIRM": "주문 결과 확인",
    "ERP_EXPORT": "ERP 전표 내보내기",
    "ERP_EXPORT_VOID": "ERP 전송 무효",
    "CLOSE_STEP_SET": "마감 점검 단계 변경",
    "COMPANY_ADD": "법인 등록",
    "COMPANY_ERP_CODE": "ERP 회사코드 지정",
    "COMPANY_PROFILE": "법인 정보 변경",
    "GUIDE_ADD": "투자 지침 등록",
    "LIMIT_SET": "투자 지침 한도 변경",
    "GUIDE_ASSIGN": "계좌 지침 매핑",
    "LIMIT_KIND_ADD": "한도 종류 등록",
    "LIMIT_KIND_SET": "한도 종류 변경",
    "UPLOAD": "일괄 업로드",
    "COMPANY_MAPPING": "법인 계정 매핑 변경",
    "FEE_RATE": "계좌 수수료율 변경",
    "INST_ADD": "기관 등록",
    "INST_PROFILE": "기관 정보 변경",
    "INST_ROLE": "기관 역할 지정",
    "INST_ID": "기관 식별자 추가",
    "INST_LINK": "기관 연결",
    "INST_LISTING": "기관 상장 정보",
    "INST_INDUSTRY": "기관 업종",
    "INST_LOAD": "기관 외부 적재",
    "INST_LOAD_APPLY": "기관 적재 적용",
    "INST_LOAD_DISCARD": "기관 적재 버림",
    "BOOK_ADD": "장부 등록",
    "BOOK_CASH_MOVE": "장부 간 자금 대체",
    "BOOK_CASH_MOVE_REQUEST": "장부 간 자금 대체 요청",
    "BOOK_CASH_MOVE_REJECT": "장부 간 자금 대체 반려",
    "GROUP_ORDER": "그룹 공동 매수 요청",
    "RATIO_ADD": "배분 비율표 등록",
    "RATIO_DEFAULT": "기본 비율표 지정",
    "RATIO_STOP": "배분 비율표 사용 중지",
    "ACCOUNT_ALLOCATION": "계좌 배분 여부 변경",
    "FILL_ASSIGN": "미배분 체결 규칙 확정",
    "FIX_REQUEST": "배분 정정 요청",
    "FIX_APPROVE": "배분 정정 승인",
    "FIX_REJECT": "배분 정정 반려",
    "BOOK_GUIDE": "장부 지침 매핑",
    "ASSET_CLASS_SET": "종목 자산군 지정",
    "TARGET_SET": "목표 자산배분 지정",
    "DISCLOSE_RULE_ADD": "공시 기준선 등록",
    "DISCLOSE_RULE_SET": "공시 기준선 변경",
    "DISCLOSE_DUE_SET": "보고 기한 변경",
    "HOLD_PURPOSE_SET": "보유 목적 변경",
    "RELATED_HOLDING_SET": "특별관계자 보유 입력",
    "DISCLOSE_SCAN": "공시 사건 찾기",
    "DISCLOSE_FILE": "공시 보고 기록",
    "DISCLOSE_SKIP": "공시 보고 불필요 기록",
    "ACCOUNT_COMPANY": "계좌 법인 매핑",
    "BOOK_MAP": "장부 계좌 매핑",
    "STRATEGY_ADD": "전략 등록",
    "STRATEGY_VERSION": "전략 버전 저장",
    "STRATEGY_REQUEST": "전략 승인 요청",
    "STRATEGY_APPROVE": "전략 승인",
    "STRATEGY_REJECT": "전략 반려",
    "STRATEGY_STOP": "전략 중지",
    "STRATEGY_ORDER": "전략 신호 결재 요청",
    "AI_REQUEST": "AI 작업 요청",
    "AI_CANCEL": "AI 작업 취소",
    "AI_REVIEW": "AI 결과 검토",
    "AI_SETTING": "AI 법인 설정",
    "AI_KILL": "AI 킬 스위치",
    "AI_MODEL": "AI 모델 지정",
    "AI_LIMIT": "AI 한도 지정",
    "BLOCK_REQUEST": "블록 요청",
    "BLOCK_STATUS": "블록 요청 처리",
    "MANDATE_REQUEST": "자동 실행 위임 요청",
    "MANDATE_APPROVE": "자동 실행 위임 승인",
    "MANDATE_REJECT": "자동 실행 위임 반려",
    "MANDATE_REVOKE": "자동 실행 위임 해제",
    "MANDATE_ORDER": "위임 결재",
    "MANDATE_CONFIRM": "위임 주문 사후 확인",
    "STRATEGY_BACKTEST": "전략 실험",
    "BOND_ISSUE": "채권 종목 등록",
    "PRICE_ADD": "평가가격 입력",
    "PRICE_DECIDE": "평가가격 판정",
    "REBALANCE_SCHEDULE": "리밸런싱 일정 지정",
    "REBALANCE_RUN": "리밸런싱 실행",
    "CHART_ACCOUNT_ADD": "세목 계정 추가",
    "CHART_ACCOUNT_SET": "계정과목 변경",
    "TEMPLATE_ADD": "사용자 분개 모형 추가",
    "TEMPLATE_SET": "분개 모형 변경",
    "ETF_PDF_LOAD": "ETF 구성종목 적재",
    "USER_SET": "사용자 정보 변경",
    "ROLE_ADD": "권한 그룹 추가",
    "ROLE_SET": "권한 그룹 변경",
    "ROLE_SCREEN": "화면 권한 변경",
    "ROLE_ASSIGN": "권한 그룹 배정",
    "ROLE_UNASSIGN": "권한 그룹 배정 해제",
    "USER_PASSWORD": "비밀번호 설정",
    "USER_UNLOCK": "로그인 잠금 해제",
    "ANNOUNCE_RULE": "공지 규칙 저장",
    "DEV_REQUEST": "개발 요청",
    "DEV_EDIT": "개발 요청 수정",
    "DEV_STEP": "개발 요청 단계",
    "DEV_EVIDENCE": "개발 증적",
    "DEV_DEPLOY": "운영 배포 기록",
    "AI_SOURCE": "AI 소스 반출 설정",
    "BASKET_SAVE": "바스켓 저장",
    "MARKET_HOURS": "거래시간 저장",
    "TERM_PRODUCT": "단기금융 상품 등록",
    "TERM_RECORD": "단기금융 기록",
    "ASSET_RECON": "자산현황 맞춰 보기",
}
MESSAGE_MAX = 500

# Who is acting, for every row this process writes: (channel, actor, screen transaction or None).
# A command sets it once at the start; a screen request sets it with the 처리 transaction it runs.
_origin: contextvars.ContextVar[tuple[str, str, str | None]] = contextvars.ContextVar(
    "ministp_audit_origin", default=("SYSTEM", "system", None))


def os_user() -> str:
    """The login of whoever runs this process. A PC account name, never a brokerage id."""
    try:
        return getpass.getuser() or "unknown"
    except Exception:   # no login name in this environment (some services, containers)
        return "unknown"


def set_origin(channel: str, actor: str | None = None, tx: str | None = None):
    if channel not in CHANNELS:
        raise ValueError(f"channel은 {sorted(CHANNELS)} 중 하나")
    return _origin.set((channel, actor or os_user(), tx))


def origin() -> tuple[str, str, str | None]:
    return _origin.get()


@contextlib.contextmanager
def acting_as(channel: str, actor: str | None = None, tx: str | None = None):
    """Rows written inside carry this origin; the one before comes back afterwards."""
    token = set_origin(channel, actor, tx)
    try:
        yield
    finally:
        _origin.reset(token)


def _plain(v):
    """Detail values as JSON: dates as text, everything else as it prints."""
    if isinstance(v, dict):
        return {str(k): _plain(x) for k, x in v.items() if x is not None}
    if isinstance(v, (list, tuple)):
        return [_plain(x) for x in v]
    if isinstance(v, (dt.date, dt.datetime)):
        return v.isoformat()
    if isinstance(v, (str, int, float, bool)) or v is None:
        return v
    return str(v)


def record(conn: psycopg.Connection, action: str, outcome: str = "DONE", *, account_id: str | None = None,
           target: str | None = None, detail: dict | None = None, message: str | None = None) -> int:
    """Add one row. The database numbers it, stamps the time and links it to the row before."""
    if action not in ACTIONS:
        raise ValueError(f"감사 로그에 없는 행위 코드: {action}")
    if outcome not in OUTCOMES:
        raise ValueError(f"감사 로그에 없는 결과 코드: {outcome}")
    channel, actor, tx = origin()
    detail = {**(detail or {}), **({"tx": tx} if tx else {})}
    message = message if message is None or len(message) <= MESSAGE_MAX else message[:MESSAGE_MAX - 1] + "…"
    return conn.execute(
        "insert into audit_log (channel, actor, action, outcome, account_id, target, detail, message)"
        " values (%s, %s, %s, %s, %s, %s, %s, %s) returning id",
        (channel, actor, action, outcome, account_id, target, Jsonb(_plain(detail or {})), message)).fetchone()[0]


def has_log(conn: psycopg.Connection) -> bool:
    return conn.execute("select to_regclass('audit_log') is not null").fetchone()[0]


def _known_account(conn: psycopg.Connection, account_id: str | None) -> str | None:
    """A refusal may be about an account that does not exist; the row then carries it in the detail only."""
    if account_id is None:
        return None
    ok = conn.execute("select 1 from trading_accounts where account_id = %s", (account_id,)).fetchone()
    return account_id if ok else None


def record_refusal(conn: psycopg.Connection, action: str, exc: BaseException, *, failed: bool = False,
                   account_id: str | None = None, target: str | None = None, detail: dict | None = None) -> None:
    """Leave the row of an action that did not happen. Never hides the error it reports: if the
    log itself cannot be written here (schema behind, connection gone), the error still reaches the user."""
    try:
        if not has_log(conn):
            return
        known = _known_account(conn, account_id)
        if account_id and not known:
            detail = {**(detail or {}), "account": account_id}
        record(conn, action, "FAILED" if failed else "REFUSED", account_id=known, target=target, detail=detail,
               message=str(exc) or type(exc).__name__)
    except psycopg.Error:
        pass


@contextlib.contextmanager
def refusals(conn: psycopg.Connection, what, refused: tuple = (), failed: tuple = ()):
    """Around the handling of one request: an error of `refused` (a rule said no) or `failed`
    (something outside broke) leaves a row, then goes on to whoever reports it.

    `what()` names the request: (action, account_id, target, detail), or None when it is not
    something the log records (a read)."""
    try:
        yield
    except refused + failed as exc:
        named = what()
        if named is not None:
            action, account_id, target, detail = named
            record_refusal(conn, action, exc, failed=isinstance(exc, failed) and not isinstance(exc, refused),
                           account_id=account_id, target=target, detail=detail)
        raise


@dataclass(frozen=True)
class Row:
    id: int
    at: dt.datetime
    channel: str
    actor: str
    action: str
    outcome: str
    account_id: str | None
    target: str | None
    detail: dict
    message: str | None


def rows(conn: psycopg.Connection, *, limit: int = 50, account_id: str | None = None, action: str | None = None,
         outcome: str | None = None) -> list[Row]:
    """The latest rows, newest first."""
    found = conn.execute(
        "select id, at, channel, actor, action, outcome, account_id, target, detail, message from audit_log"
        " where (%(acct)s::text is null or account_id = %(acct)s) and (%(action)s::text is null or action = %(action)s)"
        " and (%(outcome)s::text is null or outcome = %(outcome)s) order by id desc limit %(n)s",
        {"acct": account_id, "action": action, "outcome": outcome, "n": limit}).fetchall()
    return [Row(*r) for r in found]


def chain_problems(conn: psycopg.Connection, shown: int = 4) -> tuple[int, str | None, list[int]]:
    """(rows, last hash, ids where the chain does not hold). The numbers must run 1..n, each row's
    hash must be the hash of its own content and of the row before it."""
    n, last = conn.execute("select count(*), (select hash from audit_log order by id desc limit 1)"
                           " from audit_log").fetchone()
    bad = [r[0] for r in conn.execute(
        "with x as (select a.id, a.hash, a.prev_hash, ministp_audit_hash(a.prev_hash, a) as want,"
        "                  lag(a.hash) over (order by a.id) as before, row_number() over (order by a.id) as nth"
        "             from audit_log a)"
        " select id from x where hash <> want or prev_hash <> coalesce(before, repeat('0', 64)) or id <> nth"
        " order by id limit %s", (shown,))]
    return n, last, bad
