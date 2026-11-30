"""계좌별 위탁수수료율 (R-111, ERD v2.21): 계좌마다 적용시작일이 있는 수수료율·절사 단위 이력이에요.

- 원장은 체결일에 적용 중인 행으로 수수료를 계산해요(결제주기 규칙과 같은 방식). 다시 읽어도 같은 이력을 쓰니
  지난 체결의 수수료는 바뀌지 않아요.
- 행이 없는 계좌, 또는 첫 행의 적용시작일 전에는 시스템 기본값(`FeeSchedule`의 수수료율·절사 단위)이에요.
- 이미 체결이 있는 날에는 행을 더할 수 없어요(적용시작일 > 그 계좌의 마지막 체결일). 지난 거래가 틀렸다면 수동 조정으로.
- 같은 계좌·같은 적용시작일을 다시 올리면 나중 행이 이겨요(이력은 남아요). 수정·삭제는 없어요.
- 증권거래세·농특세는 법정 세율이라 시스템 공통 그대로예요.
"""
import datetime as dt
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from . import audit
from .fees import FeeSchedule
from .ops import OpsError

UNITS = (1, 10, 100)
MAX_PERCENT = Decimal(1)        # 1% 미만 (DB CHECK commission_rate < 0.01)


class FeeRateError(OpsError):
    pass


@dataclass(frozen=True)
class FeeRate:
    account_id: str
    effective_from: dt.date
    rate: Decimal                # 소수 (0.00015 = 0.015%)
    unit: int
    reason: str
    created_by: str
    created_at: dt.datetime

    @property
    def percent(self) -> Decimal:
        return (self.rate * 100).normalize()


def parse_percent(text: str) -> Decimal:
    """'0.015' 또는 '0.015%' -> Decimal('0.00015'). 퍼센트로 소수 넷째 자리까지, 0 이상 1 미만."""
    raw = (text or "").strip().rstrip("%").strip().replace(",", "")
    try:
        pct = Decimal(raw)
    except InvalidOperation:
        raise FeeRateError(f"수수료율은 퍼센트 숫자예요(예: 0.015): {text}") from None
    if not pct.is_finite() or pct < 0 or pct >= MAX_PERCENT:
        raise FeeRateError(f"수수료율은 0 이상 {MAX_PERCENT}% 미만이에요: {text}")
    if pct.as_tuple().exponent < -4:
        raise FeeRateError(f"수수료율은 퍼센트로 소수 넷째 자리까지예요: {text}")
    return pct / 100


def parse_unit(text: str | int | None) -> int:
    if text in (None, ""):
        return 1
    try:
        unit = int(str(text).replace(",", "").replace("원", "").strip())
    except ValueError:
        raise FeeRateError(f"절사 단위는 {', '.join(map(str, UNITS))}원 중 하나예요: {text}") from None
    if unit not in UNITS:
        raise FeeRateError(f"절사 단위는 {', '.join(map(str, UNITS))}원 중 하나예요: {text}")
    return unit


def history(conn, account_id: str, all_rows: bool = False) -> list[FeeRate]:
    """계좌의 수수료율 행, 적용시작일 순. 기본은 날짜마다 이기는 행(나중 행)만, `all_rows`면 대신한 행까지."""
    rows = conn.execute(
        "select account_id, effective_from, commission_rate, commission_unit, reason, created_by, created_at"
        " from account_fee_rates where account_id = %s order by effective_from, id", (account_id,)).fetchall()
    out = [FeeRate(*r) for r in rows]
    if all_rows:
        return out
    last: dict[dt.date, FeeRate] = {}
    for r in out:
        last[r.effective_from] = r
    return list(last.values())


def rules(conn, account_id: str) -> tuple[tuple[dt.date, Decimal, int], ...]:
    return tuple((r.effective_from, r.rate, r.unit) for r in history(conn, account_id))


def for_account(conn, fees: FeeSchedule, account_id: str) -> FeeSchedule:
    """The schedule the account's ledger computes with: the system one plus the account's rules."""
    if not has_table(conn):
        return fees
    return fees.with_rules(rules(conn, account_id))


def has_table(conn) -> bool:
    return conn.execute("select to_regclass('account_fee_rates') is not null").fetchone()[0]


def last_trade_date(conn, account_id: str) -> dt.date | None:
    """계좌의 마지막 체결일 (늦은 체결 포함). 체결이 없으면 None."""
    row = conn.execute(
        "select max((payload->>'trade_date')::date) from ledger_events where account_id = %s"
        " and event_type in ('ExecutionEvent', 'LateExecutionEvent')", (account_id,)).fetchone()
    return row[0]


def _admin(conn, account_id: str, today: dt.date) -> str:
    """결재 사용자가 있으면 그 계좌의 권한 관리 권한이 있어야 해요."""
    from . import approval
    by = approval.actor()
    if approval.has_users(conn):
        approval.require(conn, by, "RIGHTS_ADMIN", account_id, today)
    return by


def check(conn, account_id: str, effective_from: dt.date) -> None:
    """이 계좌에 이 날부터 수수료율을 둘 수 있나. 안 되면 FeeRateError."""
    if conn.execute("select 1 from trading_accounts where account_id = %s", (account_id,)).fetchone() is None:
        raise FeeRateError(f"등록되지 않은 계좌예요: {account_id}. account list로 확인해 주세요.")
    last = last_trade_date(conn, account_id)
    if last is not None and effective_from <= last:
        raise FeeRateError(f"계좌 {account_id}는 {last}까지 체결이 있어요. 적용시작일은 그 뒤여야 해요"
                           "(이미 체결된 거래의 수수료는 바꾸지 않아요. 틀렸다면 수동 조정으로).")


def set_rate(conn, account_id: str, effective_from: dt.date, rate: Decimal, unit: int, reason: str | None,
             today: dt.date) -> None:
    """계좌의 수수료율 행을 더해요. 같은 날 행이 있으면 새 행이 그 행을 대신해요."""
    reason = (reason or "").strip()
    if not reason:
        raise FeeRateError("수수료율을 바꾸는 사유를 적어 주세요.")
    if unit not in UNITS:
        raise FeeRateError(f"절사 단위는 {', '.join(map(str, UNITS))}원 중 하나예요: {unit}")
    if rate < 0 or rate >= MAX_PERCENT / 100:
        raise FeeRateError(f"수수료율은 0 이상 {MAX_PERCENT}% 미만이에요: {rate * 100}%")
    with conn.transaction():
        conn.execute("select pg_advisory_xact_lock(hashtext('ministp.fee_rates.' || %s))", (account_id,))
        by = _admin(conn, account_id, today)
        check(conn, account_id, effective_from)
        before = next((r for r in history(conn, account_id) if r.effective_from == effective_from), None)
        conn.execute("insert into account_fee_rates (account_id, effective_from, commission_rate, commission_unit,"
                     " reason, created_by) values (%s, %s, %s, %s, %s, %s)",
                     (account_id, effective_from, rate, unit, reason, by))
        audit.record(conn, "FEE_RATE", account_id=account_id, target=effective_from.isoformat(),
                     detail={"before": None if before is None else [str(before.percent), before.unit],
                             "after": [str((rate * 100).normalize()), unit], "reason": reason})
