"""배분 장부와 사전 배분명세 (스펙 R-118, ERD v2.24, 12/1 사용자 결정).

- 장부(book) = 법인 × 보유 목적(FVPL·FVOCI) × 자금 출처·사업부. 주문·체결·증권사 대사는 계좌 단위로 그대로 하고,
  보유·평단·분개·전표를 장부 단위로 나누려고 둬요(체결 배분과 장부별 원장은 다음 단계).
- 장부는 한 법인 소속이고 그 법인 명의 계좌 하나로 거래해요. 다른 법인 몫은 그 법인 계좌로 주문 전에 나눠요(그룹 바스켓, 뒤 단계).
- 계좌마다 기본 장부(FVPL)가 하나 있어서, 배분명세 없이 낸 요청은 지금처럼 기본 장부 몫이에요.
- 배분명세는 요청 줄마다 장부별 수량이고 합계가 줄 수량과 같아야 결재를 올릴 수 있어요. 결재 요청 뒤에는 바꾸지 못해요
  (사후 배분 금지, DB 트리거).
- 보유 목적은 장부를 만들 때 정하고 바꾸지 않아요(FVOCI 최초 지정은 취소 불가). 장부는 지우거나 고치지 않아요.
"""
import datetime as dt
import re
from dataclasses import dataclass

import psycopg

from . import audit
from .ops import OpsError

PURPOSES = {"FVPL": "당기손익-공정가치", "FVOCI": "기타포괄손익-공정가치"}
BOOK_ID_RE = re.compile(r"^B[0-9]{4}$")
SOURCE_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,19}$")
DEFAULT_SOURCE = "GENERAL"
DEFAULT_NAME = "기본 장부"


class AllocationError(OpsError):
    pass


@dataclass(frozen=True)
class Book:
    book_id: str
    company_id: str
    account_id: str
    purpose: str
    fund_source: str
    name: str
    is_default: bool
    opened_on: dt.date


_COLS = "book_id, company_id, account_id, purpose, fund_source, name, is_default, opened_on"


def books(conn: psycopg.Connection, *, account_id: str | None = None, company_id: str | None = None) -> list[Book]:
    where, args = [], []
    for cond, val in (("account_id = %s", account_id), ("company_id = %s", company_id)):
        if val is not None:
            where.append(cond)
            args.append(val)
    cond = (" where " + " and ".join(where)) if where else ""
    return [Book(*r) for r in conn.execute(f"select {_COLS} from ledger_books{cond} order by book_id", args)]


def get_book(conn: psycopg.Connection, book_id: str) -> Book:
    row = conn.execute(f"select {_COLS} from ledger_books where book_id = %s", (book_id,)).fetchone()
    if row is None:
        raise AllocationError(f"없는 장부예요: {book_id}")
    return Book(*row)


def default_book(conn: psycopg.Connection, account_id: str) -> Book | None:
    row = conn.execute(f"select {_COLS} from ledger_books where account_id = %s and is_default", (account_id,)).fetchone()
    return Book(*row) if row else None


def _next_id(conn) -> str:
    conn.execute("select pg_advisory_xact_lock(hashtext('ministp.book_id'))")
    n = conn.execute("select coalesce(max(substr(book_id, 2)::int), 0) + 1 from ledger_books").fetchone()[0]
    if n > 9999:
        raise AllocationError("장부 ID를 더 만들 수 없어요 (B9999까지)")
    return f"B{n:04d}"


def add_default_book(conn: psycopg.Connection, account_id: str, opened_on: dt.date, created_by: str) -> str:
    """새 계좌의 기본 장부 (계좌 등록과 같은 트랜잭션에서)."""
    company = conn.execute("select company_id from trading_accounts where account_id = %s", (account_id,)).fetchone()[0]
    book_id = _next_id(conn)
    conn.execute("insert into ledger_books (book_id, company_id, account_id, purpose, fund_source, name, is_default,"
                 " opened_on, created_by) values (%s, %s, %s, 'FVPL', %s, %s, true, %s, %s)",
                 (book_id, company, account_id, DEFAULT_SOURCE, DEFAULT_NAME, opened_on, created_by))
    return book_id


def add_book(conn: psycopg.Connection, account_id: str, purpose: str, name: str, *, opened_on: dt.date,
             fund_source: str = DEFAULT_SOURCE, book_id: str | None = None) -> Book:
    """계좌에 장부를 하나 더 만들어요. 법인은 계좌의 법인이에요."""
    purpose = purpose.upper()
    if purpose not in PURPOSES:
        raise AllocationError(f"보유 목적은 {', '.join(PURPOSES)} 가운데 하나예요: {purpose}")
    if not name.strip():
        raise AllocationError("장부명을 넣어 주세요.")
    fund_source = fund_source.upper()
    if not SOURCE_RE.match(fund_source):
        raise AllocationError("자금 출처·사업부 코드는 영문 대문자로 시작하는 대문자·숫자·밑줄 20자 이내예요 (예: DIV_NEW).")
    if book_id is not None and not BOOK_ID_RE.match(book_id):
        raise AllocationError(f"장부 ID는 B와 숫자 4자리예요 (예: B0002). 받은 값: {book_id}")
    acct = conn.execute("select company_id from trading_accounts where account_id = %s", (account_id,)).fetchone()
    if acct is None:
        raise AllocationError(f"등록되지 않은 계좌예요: {account_id}")
    with conn.transaction():
        if book_id is None:
            book_id = _next_id(conn)
        elif conn.execute("select 1 from ledger_books where book_id = %s", (book_id,)).fetchone():
            raise AllocationError(f"이미 있는 장부예요: {book_id}")
        conn.execute("insert into ledger_books (book_id, company_id, account_id, purpose, fund_source, name,"
                     " opened_on, created_by) values (%s, %s, %s, %s, %s, %s, %s, %s)",
                     (book_id, acct[0], account_id, purpose, fund_source, name.strip(), opened_on, audit.origin()[1]))
        audit.record(conn, "BOOK_ADD", account_id=account_id, target=book_id,
                     detail={"company_id": acct[0], "purpose": purpose, "fund_source": fund_source,
                             "name": name.strip(), "opened_on": opened_on})
    return get_book(conn, book_id)


def parse_allocation(text: str) -> dict[str, int] | None:
    """'B0001=60,B0003=40' -> {'B0001': 60, 'B0003': 40}. '-'나 빈 값은 배분명세 없음(기본 장부)."""
    text = (text or "").strip()
    if text in ("", "-"):
        return None
    out: dict[str, int] = {}
    for part in text.split(","):
        book, _, qty = part.partition("=")
        book = book.strip().upper()
        try:
            n = int(qty)
        except ValueError:
            raise AllocationError(f"배분은 장부ID=수량을 쉼표로 이어요 (예: B0001=60,B0003=40): {text}") from None
        if not BOOK_ID_RE.match(book) or n <= 0:
            raise AllocationError(f"배분은 장부ID=수량을 쉼표로 이어요 (예: B0001=60,B0003=40): {text}")
        if book in out:
            raise AllocationError(f"같은 장부가 두 번 있어요: {book}")
        out[book] = n
    return out


def check_allocations(conn: psycopg.Connection, account_id: str, lines, allocations) -> None:
    """요청 전에 사람이 읽을 말로 걸러요. DB 트리거가 같은 규칙을 한 번 더 지켜요."""
    if allocations is None:
        return
    if len(allocations) != len(lines):
        raise AllocationError(f"배분명세는 주문 줄마다 하나예요 (줄 {len(lines)}개, 배분 {len(allocations)}개). "
                              "기본 장부로 둘 줄은 '-'로 적어요.")
    mine = {b.book_id: b for b in books(conn, account_id=account_id)}
    for i, (ln, alloc) in enumerate(zip(lines, allocations), 1):
        if not alloc:
            continue
        other = [b for b in alloc if b not in mine]
        if other:
            raise AllocationError(f"{i}번 줄: 계좌 {account_id}의 장부가 아니에요: {', '.join(other)}")
        total = sum(alloc.values())
        if total != ln.qty:
            raise AllocationError(f"{i}번 줄 {ln.symbol}: 배분 합계 {total:,}주가 주문 수량 {ln.qty:,}주와 달라요.")


def insert_allocations(conn: psycopg.Connection, trade_date: dt.date, request_no: int, line_no: int,
                       alloc: dict[str, int] | None) -> None:
    for book_id, qty in (alloc or {}).items():
        conn.execute("insert into order_request_allocations (trade_date, request_no, line_no, book_id, qty)"
                     " values (%s, %s, %s, %s, %s)", (trade_date, request_no, line_no, book_id, qty))


def line_books(conn: psycopg.Connection, trade_date: dt.date, request_no: int) -> dict[int, dict[str, int]]:
    """요청 줄마다 실제로 나눌 장부별 수량 (배분명세가 없으면 기본 장부에 전부)."""
    out: dict[int, dict[str, int]] = {}
    for line_no, book_id, qty in conn.execute(
            "select line_no, book_id, qty from order_line_books_v where trade_date = %s and request_no = %s"
            " order by line_no, book_id", (trade_date, request_no)):
        out.setdefault(line_no, {})[book_id] = qty
    return out
