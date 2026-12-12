"""권리처리 (스펙 R-57~59, ERD v2.4): a cash dividend from its announcement to the cash.

A dividend is registered once, for the instrument (`corporate_actions`). Each
account's `daily` then reads the register: on the business day after the record
date it recognises what the account is entitled to (the holding that had settled
by the record date), and on the pay date it books the cash less the withholding
tax. A row is never changed: a wrong or withdrawn action gets a cancel row, and
an account that had already recognised it takes the accrual back.

The ledger events carry their own numbers, so the books replay without this
table. The table says where those numbers came from, and `verify` holds the two
against each other.

R-126 (ERD v2.28): the register also holds the actions that change a holding's share count and move no
money. A SPLIT (액면분할·병합) restates every share held when its effective date begins; a BONUS (무상증자·
주식배당) adds shares, on the day they are listed, in proportion to what had settled by the record date. Each
account books them once, before that day's first fill and again at `daily` (`apply_share_changes`).
"""
import datetime as dt
from dataclasses import dataclass
from decimal import Decimal

import psycopg

from . import audit
from .calendar import BusinessCalendar
from .ledger import Dividend, Ledger, ShareChangeError, dividend_ref
from .money import truncate_won
from .ops import Books, OpsError

ACTION_TYPES = ("CASH_DIVIDEND", "SPLIT", "BONUS", "CANCEL")
SHARE_ACTION_TYPES = ("SPLIT", "BONUS")     # R-126: the share count changes, no money moves
SHARE_ACTION_NAMES = {"SPLIT": "분할·병합", "BONUS": "무상증자·주식배당"}


@dataclass(frozen=True)
class CorporateAction:
    action_id: int
    symbol: str
    record_date: dt.date
    pay_date: dt.date
    amount_per_share: Decimal
    note: str | None
    registered_at: dt.datetime
    canceled_at: dt.datetime | None
    cancel_reason: str | None
    action_type: str = "CASH_DIVIDEND"
    shares_from: Decimal | None = None     # R-126: SPLIT, BONUS (see `changed_qty`)
    shares_to: Decimal | None = None

    @property
    def canceled(self) -> bool:
        return self.canceled_at is not None

    @property
    def ref(self) -> str:
        return dividend_ref(self.action_id)

    def accrual_date(self, calendar: BusinessCalendar) -> dt.date:
        """R-57: the business day after the record date."""
        return calendar.add_business_days(self.record_date, 1)

    def entitlement(self, ledger: Ledger) -> tuple[int, int]:
        """R-58: (shares, gross won) this account is entitled to. Won below one is cut."""
        qty = ledger.settled_qty(self.symbol, self.record_date)
        return qty, truncate_won(qty * self.amount_per_share)

    @property
    def ratio_text(self) -> str:
        """R-126: the ratio as it is announced."""
        a, b = _num(self.shares_from), _num(self.shares_to)
        return f"{a}주 → {b}주" if self.action_type == "SPLIT" else f"{a}주당 {b}주"

    def share_change(self, ledger: Ledger) -> tuple[int, int]:
        """R-126: (the holding the ratio applies to, the shares it adds or takes away) for this account.
        SPLIT: everything held when the effective date began becomes × to ÷ from. BONUS: what had settled by
        the record date earns × to ÷ from more. Less than one share is cut."""
        if self.action_type == "SPLIT":
            base = ledger.qty_before(self.symbol, self.pay_date)
            return base, int(base * self.shares_to // self.shares_from) - base
        base = ledger.settled_qty(self.symbol, self.record_date)
        return base, int(base * self.shares_to // self.shares_from)


_SELECT = ("select action_id, symbol, record_date, pay_date, amount_per_share, note, registered_at, canceled_at,"
           " cancel_reason, action_type, shares_from, shares_to from corporate_actions_v")


def list_actions(conn: psycopg.Connection, symbol: str | None = None,
                 types: tuple[str, ...] = ("CASH_DIVIDEND",)) -> list[CorporateAction]:
    """Every dividend ever registered, cancelled ones included, in the order they were registered.
    `types`: other kinds of action instead (`list_share_actions`)."""
    return [CorporateAction(*r) for r in conn.execute(
        _SELECT + " where (%(s)s::text is null or symbol = %(s)s) and action_type = any(%(t)s) order by action_id",
        {"s": symbol, "t": list(types)})]


def list_share_actions(conn: psycopg.Connection, symbol: str | None = None) -> list[CorporateAction]:
    """R-126: every split and bonus issue ever registered, cancelled ones included."""
    return list_actions(conn, symbol, SHARE_ACTION_TYPES)


def get_action(conn: psycopg.Connection, action_id: int) -> CorporateAction:
    row = conn.execute(_SELECT + " where action_id = %s", (action_id,)).fetchone()
    if row is None:
        raise OpsError(f"등록되지 않은 권리예요: {dividend_ref(action_id)}. dividend list로 확인해 주세요.")
    return CorporateAction(*row)


def add_dividend(conn: psycopg.Connection, symbol: str, record_date: dt.date, pay_date: dt.date,
                 amount_per_share, note: str = "") -> CorporateAction:
    """Register a cash dividend (주식 배당금, ETF 분배금): the record date, the pay date, won per share before tax."""
    per_share = Decimal(str(amount_per_share))
    if conn.execute("select 1 from instruments where symbol = %s", (symbol,)).fetchone() is None:
        raise OpsError(f"종목 등록이 필요해요: {symbol}")
    if per_share <= 0 or per_share != per_share.quantize(Decimal("0.01")):
        raise OpsError("주당 배당금은 0보다 크고 소수 둘째 자리까지예요.")
    if pay_date < record_date:
        raise OpsError(f"지급일({pay_date})이 배당기준일({record_date})보다 빨라요.")
    same = [a for a in list_actions(conn, symbol) if a.record_date == record_date and not a.canceled]
    if same:
        raise OpsError(f"{symbol}의 배당기준일 {record_date} 권리가 이미 있어요 ({same[0].ref}). "
                       "금액을 고치려면 먼저 dividend cancel로 취소한 뒤 다시 등록해 주세요.")
    with conn.transaction():
        action_id = conn.execute(
            "insert into corporate_actions (symbol, action_type, record_date, pay_date, amount_per_share, note)"
            " values (%s, 'CASH_DIVIDEND', %s, %s, %s, %s) returning action_id",
            (symbol, record_date, pay_date, per_share, note.strip() or None)).fetchone()[0]
        audit.record(conn, "CORPORATE_ACTION_ADD", target=dividend_ref(action_id),
                     detail={"symbol": symbol, "record_date": record_date, "pay_date": pay_date,
                             "amount_per_share": per_share, "note": note.strip() or None})
    return get_action(conn, action_id)


def _ratio(value, what: str) -> Decimal:
    try:
        x = Decimal(str(value))
    except ArithmeticError:
        raise OpsError(f"{what}은(는) 숫자예요. 받은 값: {value}") from None
    if not x.is_finite() or x <= 0 or x != x.quantize(Decimal("0.00000001")) or x >= Decimal("1e10"):
        raise OpsError(f"{what}은(는) 0보다 크고 소수 여덟째 자리까지예요. 받은 값: {value}")
    return x


def _add_share_action(conn, symbol: str, kind: str, record_date: dt.date | None, effective: dt.date,
                      shares_from, shares_to, note: str) -> CorporateAction:
    frm, to = _ratio(shares_from, "기존 주식 수"), _ratio(shares_to, "새 주식 수")
    if conn.execute("select 1 from instruments where symbol = %s", (symbol,)).fetchone() is None:
        raise OpsError(f"종목 등록이 필요해요: {symbol}")
    if kind == "SPLIT" and frm == to:
        raise OpsError("분할·병합은 기존 주식 수와 새 주식 수가 달라야 해요.")
    if record_date is not None and effective < record_date:
        raise OpsError(f"신주 상장일({effective})이 기준일({record_date})보다 빨라요.")
    same = [a for a in list_share_actions(conn, symbol) if not a.canceled and a.action_type == kind
            and (a.record_date, a.pay_date) == (record_date, effective)]
    if same:
        raise OpsError(f"{symbol}의 같은 날짜 {SHARE_ACTION_NAMES[kind]} 권리가 이미 있어요 ({same[0].ref}). "
                       "비율을 고치려면 먼저 share-change cancel로 취소한 뒤 다시 등록해 주세요.")
    with conn.transaction():
        action_id = conn.execute(
            "insert into corporate_actions (symbol, action_type, record_date, pay_date, shares_from, shares_to, note)"
            " values (%s, %s, %s, %s, %s, %s, %s) returning action_id",
            (symbol, kind, record_date, effective, frm, to, note.strip() or None)).fetchone()[0]
        audit.record(conn, "CORPORATE_ACTION_ADD", target=dividend_ref(action_id),
                     detail={"symbol": symbol, "action_type": kind, "record_date": record_date, "pay_date": effective,
                             "shares_from": frm, "shares_to": to, "note": note.strip() or None})
    return get_action(conn, action_id)


def add_split(conn: psycopg.Connection, symbol: str, effective: dt.date, shares_from, shares_to,
              note: str = "") -> CorporateAction:
    """R-126: register a split or a reverse split (액면분할·병합): from `effective` (변경상장일), `shares_from`
    old shares are `shares_to` new ones. 1 → 5 is a split, 10 → 1 a reverse split."""
    return _add_share_action(conn, symbol, "SPLIT", None, effective, shares_from, shares_to, note)


def add_bonus(conn: psycopg.Connection, symbol: str, record_date: dt.date, listing_date: dt.date, per_share,
              note: str = "", per: int | str = 1) -> CorporateAction:
    """R-126: register bonus shares (무상증자, 주식배당): every `per` shares settled by `record_date` earn
    `per_share` new ones, held from `listing_date` (신주 상장일)."""
    return _add_share_action(conn, symbol, "BONUS", record_date, listing_date, per, per_share, note)


def cancel_action(conn: psycopg.Connection, action_id: int, reason: str) -> CorporateAction:
    """Make a registered dividend void with a cancel row. Accounts that recognised it take the accrual
    back at their next `daily`. Refused once any account has been paid: that cash is real.
    A split or bonus issue (R-126) is cancelled only while no account has booked it: the shares are real too."""
    action = get_action(conn, action_id)
    if not reason.strip():
        raise OpsError("취소하는 사유를 적어 주세요.")
    if action.canceled:
        raise OpsError(f"이미 취소된 권리예요: {action.ref}")
    booked = [r[0] for r in conn.execute("select account_id from share_changes_v where action_id = %s"
                                         " order by account_id", (action_id,))]
    if booked:
        raise OpsError(f"{action.ref}는 계좌 {', '.join(booked)}의 보유 수량에 이미 반영돼서 취소할 수 없어요.")
    paid = [r[0] for r in conn.execute("select account_id from dividends_v where action_id = %s and status = 'PAID'"
                                       " order by account_id", (action_id,))]
    if paid:
        raise OpsError(f"{action.ref}는 계좌 {', '.join(paid)}에 이미 입금으로 기록돼서 취소할 수 없어요.")
    with conn.transaction():
        conn.execute("insert into corporate_actions (symbol, action_type, cancels_id, note)"
                     " values (%s, 'CANCEL', %s, %s)", (action.symbol, action_id, reason.strip()))
        audit.record(conn, "CORPORATE_ACTION_CANCEL", target=action.ref,
                     detail={"symbol": action.symbol, "record_date": action.record_date, "reason": reason.strip()})
    return get_action(conn, action_id)


def account_dividends(conn: psycopg.Connection, action_id: int | None = None) -> list[tuple]:
    """(account_id, action_id, symbol, qty, accrued_gross, accrued_on, paid_gross, tax, paid_on, canceled_on, status)."""
    return conn.execute(
        "select account_id, action_id, symbol, qty, accrued_gross, accrued_on, paid_gross, tax, paid_on,"
        " canceled_on, status from dividends_v where (%(a)s::bigint is null or action_id = %(a)s)"
        " order by action_id, account_id", {"a": action_id}).fetchall()


def apply_due(books: Books, day: dt.date) -> list[str]:
    """What `daily` does about the register, in its order (R-59). Returns a line per thing booked.

    Share changes first (R-126, `apply_share_changes`), then the dividends:

    * a cancelled action this account had recognised: the accrual is taken back;
    * an action whose recognition day has come: recognised, if the account held any on the record date;
    * a recognised action whose pay date has come: paid, less the R-23 withholding.

    Everything is dated `day`: an action registered late is recognised on the day it is first seen,
    never on a date that may already be closed."""
    ledger = books.ledger
    earlier = [ev for ev in ledger.share_changes().values() if ev.date == day]   # booked before today's first fill
    said = [_share_line(get_action(books.conn, ev.action_id), ev.base_qty, ev.qty_delta) for ev in earlier]
    said += apply_share_changes(books, day)
    for a in list_actions(books.conn):
        have = ledger.dividends().get(a.action_id)
        if a.canceled:
            if have is not None and have.status == "ACCRUED":
                ledger.cancel_dividend(day, a.action_id)
                said.append(f"배당 인식 취소 {a.ref} {a.symbol}: 권리가 취소돼 {have.accrued:,}원을 되돌렸어요.")
            continue
        if have is None and a.accrual_date(ledger.calendar) <= day:
            qty, gross = a.entitlement(ledger)
            if qty > 0 and gross > 0:
                ledger.accrue_dividend(day, a.action_id, a.symbol, qty, gross)
                have = ledger.dividends()[a.action_id]
                said.append(f"배당 인식 {a.ref} {a.symbol}: 기준일 {a.record_date} 보유 {qty:,}주 × "
                            f"{_won(a.amount_per_share)}원 = {gross:,}원 (지급일 {a.pay_date})")
        if have is not None and have.status == "ACCRUED" and a.pay_date <= day:
            paid = ledger.pay_dividend(day, a.action_id)
            taxed = f"세금 {paid.tax:,}원을 떼고" if paid.tax else "원천징수 없이(법인이 받는 주식 배당)"
            said.append(f"배당 입금 {a.ref} {a.symbol}: {paid.paid_gross:,}원에서 {taxed} "
                        f"{paid.paid_gross - paid.tax:,}원")
    return said


def account_share_changes(conn: psycopg.Connection, action_id: int | None = None) -> list[tuple]:
    """R-126: (account_id, action_id, symbol, kind, effective, booked_on, base_qty, qty_delta) per account."""
    return conn.execute(
        "select account_id, action_id, symbol, kind, effective, booked_on, base_qty, qty_delta from share_changes_v"
        " where (%(a)s::bigint is null or action_id = %(a)s) order by action_id, account_id", {"a": action_id}).fetchall()


def apply_share_changes(books: Books, day: dt.date) -> list[str]:
    """R-126: book the splits and bonus issues that are in effect by `day` and not in this account's books
    yet. Returns a line per thing booked or left for a person. Never raises for a rule: what cannot be booked
    is said and left, so the day's fills are still taken.

    It runs before the day's first fill is booked (a sell in the new shares needs the new count for its
    cost) and again at `daily`. Everything is dated `day`, never a date that may already be closed."""
    ledger, said = books.ledger, []
    if ledger.is_closed(day):
        return said
    done = ledger.share_changes()
    for a in list_share_actions(books.conn):
        if a.canceled or a.action_id in done or a.pay_date > day:
            continue
        base, delta = a.share_change(ledger)
        name = SHARE_ACTION_NAMES[a.action_type]
        if base <= 0 or delta == 0:
            continue                   # nothing held that the action counts
        if ledger.position(a.symbol).qty + delta <= 0:
            said.append(f"{name} {a.ref} {a.symbol}: 반영하지 않았어요. {a.ratio_text} 비율로는 보유 "
                        f"{ledger.position(a.symbol).qty:,}주가 한 주도 남지 않아요(전부 단주). 증권사가 준 단주대금과 "
                        "잔고를 확인해 주세요.")
            continue
        try:
            with books.conn.transaction():
                ledger.change_shares(day, a.action_id, a.symbol, a.action_type, a.pay_date, base, delta)
        except ShareChangeError:
            said.append(f"{name} {a.ref} {a.symbol}: 반영하지 않았어요. 효력일 {a.pay_date} 뒤의 매도 체결이 옛 수량 "
                        "기준으로 이미 장부에 있어요. 분할·병합은 효력일의 첫 체결 전에 등록해야 해요.")
            continue
        said.append(_share_line(a, base, delta))
    return said


def _share_line(a: CorporateAction, base: int, delta: int) -> str:
    return (f"{SHARE_ACTION_NAMES[a.action_type]} {a.ref} {a.symbol}: {a.ratio_text}, 대상 {base:,}주에 {delta:+,}주 "
            "(장부금액은 그대로, 평균단가만 바뀌어요)")


def record_payment(books: Books, action_id: int, day: dt.date, gross: int | None = None,
                   tax: int | None = None, *, today: dt.date | None = None) -> Dividend:
    """`dividend pay`: book the payment with the numbers the broker actually paid, when they differ from
    the expected ones or when the account never recognised the dividend (a holding from before the ledger).
    `today`: 주면 아직 오지 않은 날짜를 거부해요 (v1.98, 입출금 R-56과 같은 규칙)."""
    action = get_action(books.conn, action_id)
    ledger = books.ledger
    if today is not None and day > today:
        raise OpsError(f"{day}은 아직 오지 않은 날짜예요. 실제로 배당금이 들어온 날짜로 기록해 주세요 (--date).")
    if action.action_type != "CASH_DIVIDEND":
        raise OpsError(f"{action.ref}는 현금배당이 아니라 {SHARE_ACTION_NAMES.get(action.action_type, action.action_type)} "
                       "권리예요. 입금으로 기록할 수 없어요.")
    if action.canceled:
        raise OpsError(f"취소된 권리예요: {action.ref}")
    if ledger.is_closed(day):
        raise OpsError(f"{day}은 이미 마감한 날이에요. 열려 있는 날짜({ledger.open_day()})로 기록해 주세요 (--date).")
    last = ledger.last_entry_date()
    if last is not None and day < last:   # v1.93: 입출금(R-56)과 같은 날짜 규칙
        raise OpsError(f"계좌 {books.account_id}에는 {last} 날짜의 기록이 이미 있어요. 그보다 앞선 {day}로는 넣지 않아요. "
                       f"{last} 이후 날짜로 기록해 주세요 (--date).")
    have = ledger.dividends().get(action_id)
    if have is not None and have.status != "ACCRUED":
        raise OpsError(f"{action.ref}는 이 계좌에 이미 {'입금으로' if have.status == 'PAID' else '취소로'} 기록돼 있어요.")
    if have is None and gross is None:
        raise OpsError(f"{action.ref}는 이 계좌에 인식된 적이 없어요. 실제로 들어온 세전 금액을 --gross로 알려 주세요.")
    paid_gross = have.accrued if gross is None else gross
    if paid_gross <= 0 or (tax is not None and not 0 <= tax < paid_gross):
        raise OpsError("세전 금액은 0보다 크고, 세금은 0 이상이면서 세전 금액보다 작아야 해요.")
    with books.conn.transaction():   # the payment and its audit row together
        paid = ledger.pay_dividend(day, action_id, action.symbol, gross, tax)
        problems = books.store.verify(ledger)
        if problems:
            raise OpsError(f"DB 원장 검증 실패: {problems}")
        audit.record(books.conn, "DIVIDEND_PAY", account_id=books.account_id, target=action.ref,
                     detail={"symbol": action.symbol, "date": day, "gross": paid.paid_gross, "tax": paid.tax,
                             "accrued": paid.accrued})
    return paid


def _won(x: Decimal) -> str:
    return f"{x:,.2f}".rstrip("0").rstrip(".")


def _num(x: Decimal) -> str:
    """A ratio without its trailing zeros (1.00000000 -> 1, 0.20000000 -> 0.2)."""
    return f"{x:,.8f}".rstrip("0").rstrip(".")
