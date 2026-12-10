"""입출금·대체 (스펙 R-56, R-61, R-64, R-65, ERD v2.5): cash the owner puts in, takes out, or moves
between two of their accounts.

MiniSTP does not move money. The owner moves it at the broker and records here what happened, so
that the books and the broker agree again at the next reconciliation. What is recorded still
follows the rules: no more leaves than can leave (출금가능금액), nothing is booked into a closed
day or behind entries that already exist, and the two halves of a transfer are written in one
transaction or not at all.
"""
import datetime as dt
from contextlib import contextmanager
from dataclasses import dataclass

import psycopg

from . import audit
from .accounts import get_account
from .ledger import CashMovement, transfer_ref
from .ops import Books, OpsError, is_opened


@dataclass(frozen=True)
class Transfer:
    """One transfer as `transfers_v` shows it: both halves in one row."""
    transfer_id: int
    date: dt.date
    from_account: str
    to_account: str
    amount: int

    @property
    def ref(self) -> str:
        return transfer_ref(self.transfer_id)


def list_transfers(conn: psycopg.Connection) -> list[Transfer]:
    return [Transfer(*r) for r in conn.execute(
        "select transfer_id, date, from_account, to_account, amount from transfers_v order by transfer_id")]


def check_bookable(books: Books, day: dt.date, today: dt.date | None) -> None:
    """Refuse, in the owner's words, a cash entry dated `day` that these books cannot take at all:
    not opened, a closed account, a day still to come, a closed day, a day behind the last entry."""
    led, acct = books.ledger, books.account_id
    if not is_opened(books):
        raise OpsError(f"계좌 {acct}의 원장이 아직 시작되지 않았어요. 먼저 open --account {acct}를 실행해 주세요.")
    if books.status == "CLOSED":
        raise OpsError(f"계좌 {acct}는 해지된 계좌예요. 더 기록하지 않아요.")
    if today is not None and day > today:
        raise OpsError(f"{day}은 아직 오지 않은 날짜예요. 실제로 돈이 움직인 날짜로 기록해 주세요.")
    if led.is_closed(day):
        raise OpsError(f"{day}은 이미 마감한 날이에요. 열려 있는 날짜({led.open_day()})로 기록해 주세요 (--date).")
    last = led.last_entry_date()
    if last is not None and day < last:
        raise OpsError(f"계좌 {acct}에는 {last} 날짜의 기록이 이미 있어요. 그보다 앞선 {day}로는 넣지 않아요. "
                       f"{last} 이후 날짜로 기록해 주세요 (--date).")


def check_can_leave(books: Books, amount: int) -> None:
    """R-64: refuse cash going out beyond 출금가능금액."""
    led = books.ledger
    if amount > led.withdrawable():
        raise OpsError(f"계좌 {books.account_id}의 출금가능금액은 {led.withdrawable():,}원이에요 (예수금 "
                       f"{led.cash_balance():,}원, 결제 후 {led.projected_cash():,}원). {amount:,}원은 나갈 수 없어요.")


def _ready(books: Books, day: dt.date, amount: int, today: dt.date | None, out: bool) -> None:
    if amount <= 0:
        raise OpsError("금액은 0보다 커야 해요.")
    check_bookable(books, day, today)
    if out and books.status != "OPEN":
        raise OpsError(f"계좌 {books.account_id}는 정지 상태({books.status})라 출금과 대체 출금을 받지 않아요. "
                       "입금은 기록할 수 있어요.")
    if out:
        check_can_leave(books, amount)


def cash_book(books: Books, book_id: str | None) -> str | None:
    """R-120 (v1.84): the book a cash entry is for, checked before anything is written. None: the default book."""
    from .allocation import AllocationError, check_cash_book
    try:
        return check_cash_book(books.conn, books.account_id, (book_id or "").strip().upper() or None)
    except AllocationError as e:
        raise OpsError(str(e)) from e


@contextmanager
def booked_to(books: Books, book_id: str | None):
    """While inside, the next cash event of these books is recorded for `book_id` (`cash_allocations`); the
    store writes the row in the transaction of the event. Without a book the store takes the default book."""
    books.store.cash_book = book_id
    try:
        yield
    finally:
        books.store.cash_book = None


def _verified(books: Books) -> None:
    problems = books.store.verify(books.ledger)
    if problems:
        raise OpsError(f"DB 원장 검증 실패: {problems}")


def _detail(day: dt.date, m: CashMovement, memo: str, **more) -> dict:
    return {"date": day, "amount": abs(m.amount), **{k: v for k, v in more.items() if v is not None},
            "units": abs(m.units), "nav_per_1000": m.nav_per_1000, "memo": memo.strip() or None}


def deposit(books: Books, day: dt.date, amount: int, memo: str = "", today: dt.date | None = None,
            book: str | None = None) -> CashMovement:
    """`cash deposit`: money that came into the account at the broker (R-56). Units are issued for it (R-61).
    `book`: the book the money is for (R-120 v1.84); without one, the account's default book."""
    _ready(books, day, amount, today, out=False)
    book = cash_book(books, book)
    with books.conn.transaction(), booked_to(books, book):   # the event, its book and its audit row together
        books.ledger.deposit(day, amount)
        _verified(books)
        m = books.ledger.cash_movements()[-1]
        audit.record(books.conn, "CASH_DEPOSIT", account_id=books.account_id, detail=_detail(day, m, memo, book=book))
    return m


def withdraw(books: Books, day: dt.date, amount: int, memo: str = "", today: dt.date | None = None,
             book: str | None = None) -> CashMovement:
    """`cash withdraw`: money taken out at the broker (R-56), within 출금가능금액 (R-64). The limit is the
    account's: a book may go below zero, and 장부별 예치금 shows it."""
    _ready(books, day, amount, today, out=True)
    book = cash_book(books, book)
    with books.conn.transaction(), booked_to(books, book):
        books.ledger.withdraw(day, amount)
        _verified(books)
        m = books.ledger.cash_movements()[-1]
        audit.record(books.conn, "CASH_WITHDRAW", account_id=books.account_id, detail=_detail(day, m, memo, book=book))
    return m


def transfer(src: Books, dst: Books, day: dt.date, amount: int, memo: str = "",
             today: dt.date | None = None, from_book: str | None = None,
             to_book: str | None = None) -> tuple[Transfer, CashMovement, CashMovement]:
    """`cash transfer`: money moved between two accounts of one company (R-65). The sender books a
    withdrawal and the receiver a deposit, both under one transfer number, in one transaction."""
    conn = src.conn
    if src.account_id == dst.account_id:
        raise OpsError("보내는 계좌와 받는 계좌가 같아요.")
    a, b = get_account(conn, src.account_id), get_account(conn, dst.account_id)
    if a.company_id != b.company_id:
        raise OpsError(f"대체는 같은 법인의 계좌 사이에서만 기록해요 ({a.account_id} 법인 {a.company_id}, "
                       f"{b.account_id} 법인 {b.company_id}). 다른 법인에 보낸 돈은 출금과 입금으로 따로 기록해 주세요.")
    _ready(src, day, amount, today, out=True)
    _ready(dst, day, amount, today, out=False)
    from_book, to_book = cash_book(src, from_book), cash_book(dst, to_book)
    with conn.transaction():   # both halves and the audit row, or nothing
        tid = conn.execute("select coalesce(max((payload ->> 'transfer_id')::bigint), 0) + 1 from ledger_events"
                           " where event_type in ('TransferOutEvent', 'TransferInEvent')").fetchone()[0]
        with booked_to(src, from_book):
            src.ledger.transfer_out(day, tid, dst.account_id, amount)
        with booked_to(dst, to_book):
            dst.ledger.transfer_in(day, tid, src.account_id, amount)
        _verified(src)
        _verified(dst)
        sent, got = src.ledger.cash_movements()[-1], dst.ledger.cash_movements()[-1]
        audit.record(conn, "CASH_TRANSFER", account_id=src.account_id, target=transfer_ref(tid),
                     detail=_detail(day, sent, memo, to=dst.account_id, units_issued=got.units,
                                    from_book=from_book, to_book=to_book))
    return Transfer(tid, day, src.account_id, dst.account_id, amount), sent, got


MOVE_STATUSES = {"PENDING": "요청", "APPROVED": "승인", "REJECTED": "반려"}


@dataclass(frozen=True)
class BookMoveRequest:
    """장부 간 자금 대체 요청 하나 (R-120 v1.87, 12/5 사용자 결정 '승인 거치기')."""
    move_date: dt.date
    move_no: int
    account_id: str
    from_book: str
    to_book: str
    amount: int
    memo: str
    requested_by: str
    requested_at: dt.datetime
    status: str
    decided_by: str | None = None
    decision_reason: str | None = None
    decided_at: dt.datetime | None = None
    move_id: int | None = None

    @property
    def label(self) -> str:
        """화면 번호: 대체일과 따로 보이는 M + 4자리 (대체일마다 1부터)."""
        return f"M{self.move_no:04d}"


def book_move_requests(conn: psycopg.Connection, account_id: str, *, status: str | None = None,
                       upto: dt.date | None = None) -> list[BookMoveRequest]:
    """계좌의 장부 간 자금 대체 요청, 요청 순서대로. upto는 대체일 기준."""
    if not conn.execute("select to_regclass('book_cash_move_requests_v') is not null").fetchone()[0]:
        return []
    return [BookMoveRequest(*r) for r in conn.execute(
        "select move_date, move_no, account_id, from_book, to_book, amount, memo, requested_by, requested_at, status,"
        " decided_by, decision_reason, decided_at, move_id from book_cash_move_requests_v where account_id = %s"
        " and (%s::text is null or status = %s) and (%s::date is null or move_date <= %s)"
        " order by move_date, move_no", (account_id, status, status, upto, upto))]


def _check_book_move(books: Books, day: dt.date, src: str, dst: str, amount: int, today: dt.date | None,
                     skip: tuple | None = None) -> None:
    """요청할 때와 승인할 때 둘 다: 열린 날이고, 보내는 장부의 예치금(승인을 기다리는 다른 요청을 뺀)이 넉넉한지."""
    from .allocation import book_cash, book_ledger
    if src == dst:
        raise OpsError("보내는 장부와 받는 장부가 같아요.")
    check_bookable(books, day, today)
    have = book_cash(books.ledger, book_ledger(books.conn, books.ledger, books.account_id)).books.get(src, 0)
    waiting = sum(r.amount for r in book_move_requests(books.conn, books.account_id, status="PENDING")
                  if r.from_book == src and (r.move_date, r.move_no) != skip)
    if amount > have - waiting:
        more = f" (승인을 기다리는 대체 {waiting:,}원 제외)" if waiting else ""
        raise OpsError(f"{src} 장부의 예치금은 {have:,}원이에요{more}. {amount:,}원은 옮길 수 없어요 (book cash로 확인).")


def request_book_move(books: Books, day: dt.date, from_book: str, to_book: str, amount: int, memo: str,
                      today: dt.date | None = None) -> BookMoveRequest:
    """`book cash-move`: 한 장부의 예치금을 같은 계좌의 다른 장부로 옮기자는 요청 (R-120 v1.87). 증권사에서는 아무것도
    움직이지 않아요. 주문 작성이나 승인 권한이 있는 사람이 적요와 함께 요청하고, 요청한 사람이 아닌 승인 권한자가
    승인해야 원장에 기록돼요. 결정 전에는 그날 마감이 막혀요."""
    from . import approval
    conn, acct = books.conn, books.account_id
    user = approval.actor()
    if amount <= 0:
        raise OpsError("금액은 0보다 커야 해요.")
    if not (memo or "").strip():
        raise OpsError("왜 옮기는지 적요가 있어야 해요 (--memo).")
    src, dst = cash_book(books, from_book), cash_book(books, to_book)
    if not src or not dst:
        raise OpsError("보내는 장부(--from)와 받는 장부(--to)를 모두 적어 주세요.")
    with conn.transaction():
        try:
            approval.require(conn, user, "ORDER_WRITE", acct, today or day)
        except approval.ApprovalError:
            approval.require(conn, user, "ORDER_APPROVE", acct, today or day)
        conn.execute("select pg_advisory_xact_lock(hashtext('ministp.book_move_no'))")
        _check_book_move(books, day, src, dst, amount, today)
        no = conn.execute("select coalesce(max(move_no), 0) + 1 from book_cash_move_requests where move_date = %s",
                          (day,)).fetchone()[0]
        conn.execute("insert into book_cash_move_requests (move_date, move_no, account_id, from_book, to_book, amount,"
                     " memo, requested_by) values (%s, %s, %s, %s, %s, %s, %s, %s)",
                     (day, no, acct, src, dst, amount, memo.strip(), user))
        audit.record(conn, "BOOK_CASH_MOVE_REQUEST", account_id=acct, target=f"{day:%Y%m%d}-M{no:04d}",
                     detail={"date": day, "from_book": src, "to_book": dst, "amount": amount, "memo": memo.strip()})
    return next(r for r in book_move_requests(conn, acct) if (r.move_date, r.move_no) == (day, no))


def decide_book_move(books: Books, move_date: dt.date, move_no: int, approve: bool, reason: str | None,
                     today: dt.date | None = None) -> BookMoveRequest:
    """장부 간 자금 대체 승인·반려 (R-120 v1.87). 승인 권한자만, 승인은 요청한 사람이 아닌 사람만(DB 트리거도 막아요).
    승인하면 같은 트랜잭션에서 원장 이벤트(BookCashMoveEvent, 대체일 그대로)가 기록되고 장부별 원장에 전표 한 쌍이
    생겨요. 계좌 전표·예수금·기준가는 그대로예요. 반려는 사유가 필요해요."""
    from . import approval
    conn, acct = books.conn, books.account_id
    user = approval.actor()
    reason = (reason or "").strip() or None
    if not approve and not reason:
        raise OpsError("반려 사유를 적어 주세요.")
    with conn.transaction():
        approval.require(conn, user, "ORDER_APPROVE", acct, today or move_date)
        r = next((x for x in book_move_requests(conn, acct) if (x.move_date, x.move_no) == (move_date, move_no)), None)
        if r is None:
            raise OpsError(f"{acct} 계좌에 {move_date} M{move_no:04d} 장부 간 대체 요청이 없어요.")
        if r.status != "PENDING":
            raise OpsError(f"{r.label}는 이미 {MOVE_STATUSES[r.status]}됐어요.")
        move_id = None
        if approve:
            if user == r.requested_by:
                raise OpsError("장부 간 대체는 요청한 사람이 아닌 승인 권한자가 승인해요.")
            _check_book_move(books, move_date, r.from_book, r.to_book, r.amount, today, skip=(move_date, move_no))
            move_id = conn.execute("select coalesce(max((payload ->> 'move_id')::bigint), 0) + 1 from ledger_events"
                                   " where event_type = 'BookCashMoveEvent'").fetchone()[0]
            books.ledger.move_book_cash(move_date, move_id, r.from_book, r.to_book, r.amount, r.memo)
            _verified(books)
        conn.execute("insert into book_cash_move_decisions (move_date, move_no, decision, decided_by, reason, move_id)"
                     " values (%s, %s, %s, %s, %s, %s)",
                     (move_date, move_no, "APPROVED" if approve else "REJECTED", user, reason, move_id))
        audit.record(conn, "BOOK_CASH_MOVE" if approve else "BOOK_CASH_MOVE_REJECT", account_id=acct,
                     target=f"{move_date:%Y%m%d}-{r.label}",
                     detail={"date": move_date, "from_book": r.from_book, "to_book": r.to_book, "amount": r.amount,
                             "memo": r.memo, "reason": reason, "move_id": move_id})
    return next(x for x in book_move_requests(conn, acct) if (x.move_date, x.move_no) == (move_date, move_no))
