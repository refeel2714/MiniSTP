"""배분 장부와 주문 줄 배분 (스펙 R-120, ERD v2.24, 12/1 사용자 결정).

- 장부(book) = 법인 × 보유 목적(FVPL·FVOCI) × 자금 출처·사업부. 주문·체결·증권사 대사는 계좌 단위로 그대로 하고,
  보유·평단·분개·전표를 장부 단위로 나누려고 둬요(체결 배분과 장부별 원장은 다음 단계).
- 장부는 한 법인 소속이고 그 법인 명의 계좌 하나로 거래해요. 다른 법인 몫은 그 법인 계좌로 주문 전에 나눠요(그룹 바스켓, 뒤 단계).
  v2.33(R-125, 12/5 사용자): 장부는 법인 아래 만들어 같은 법인 계좌에 매핑해요(`account_book_maps`, 한 번에 계좌 하나).
  그 계좌에서 주문 요청 배분·체결 배분·배분 정정이 생기면 빼지 못해요. 지금 매핑은 `ledger_books_v`로 읽어요.
- 계좌마다 기본 장부(FVPL)가 하나 있어서, 장부 배분 없이 낸 요청은 지금처럼 기본 장부 몫이에요.
- 장부 배분은 요청 줄마다 장부별 수량이고 합계가 줄 수량과 같아야 결재를 올릴 수 있어요. 결재 요청 뒤에는 바꾸지 못해요
  (체결 뒤 몰아주기 금지, DB 트리거).
- 보유 목적은 장부를 만들 때 정하고 바꾸지 않아요(FVOCI 최초 지정은 취소 불가). 장부는 지우거나 고치지 않아요.
- FVOCI 장부에는 주식(지분상품)만 사요. ETF 같은 수익증권은 FVOCI로 지정할 수 없어 결재 요청에서 막아요(`check_fvoci_eligible`).
- 배분 비율표(장부별 %, 합계 100)를 계좌 기본으로 두면, 장부를 정하지 않은 매수 줄이 결재 요청 때 그 비율로 나뉘어
  수량이 고정돼요. 줄마다 장부를 고르면 그 줄은 비율표 대신 고른 대로예요. 비율표도 고치지 않고 새로 만들어요.
"""
import dataclasses
import math
import datetime as dt
import re
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction

import psycopg

from . import audit, bond_books
from .bond_books import BondBooks
from .ops import OpsError

PURPOSES = {"FVPL": "당기손익-공정가치", "FVOCI": "기타포괄손익-공정가치", "AC": "상각후원가"}
BOND_ONLY_PURPOSES = frozenset({"AC"})   # 채권만 담는 보유 목적: 상각후원가는 원리금만 받는 채무상품의 분류 (R-144)
BOOK_ID_RE = re.compile(r"^B[0-9]{4}$")
SOURCE_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,19}$")
DEFAULT_SOURCE = "GENERAL"
DEFAULT_NAME = "기본 장부"
RATIO_ID_RE = re.compile(r"^P[0-9]{4}$")
RATIO_EVENTS = {"DEFAULT": "기본으로", "NO_DEFAULT": "기본 없앰", "STOP": "사용 중지"}
NO_RATIO = "NONE"        # 이번 요청은 비율표를 쓰지 않음 (장부를 정하지 않은 매수 줄은 기본 장부)


class AllocationError(OpsError):
    pass


@dataclass(frozen=True)
class Book:
    book_id: str
    company_id: str
    account_id: str | None     # 지금 매핑된 계좌 (매핑 안 됐으면 None)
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
    return [Book(*r) for r in conn.execute(f"select {_COLS} from ledger_books_v{cond} order by book_id", args)]


def get_book(conn: psycopg.Connection, book_id: str) -> Book:
    row = conn.execute(f"select {_COLS} from ledger_books_v where book_id = %s", (book_id,)).fetchone()
    if row is None:
        raise AllocationError(f"없는 장부예요: {book_id}")
    return Book(*row)


def default_book(conn: psycopg.Connection, account_id: str) -> Book | None:
    row = conn.execute(f"select {_COLS} from ledger_books_v where account_id = %s and is_default", (account_id,)).fetchone()
    return Book(*row) if row else None


def _next_id(conn) -> str:
    conn.execute("select pg_advisory_xact_lock(hashtext('ministp.book_id'))")
    n = conn.execute("select coalesce(max(substr(book_id, 2)::int), 0) + 1 from ledger_books").fetchone()[0]
    if n > 9999:
        raise AllocationError("장부 ID를 더 만들 수 없어요 (B9999까지)")
    return f"B{n:04d}"


def _map_row(conn, account_id: str, book_id: str, mapped: bool, reason: str | None, actor: str) -> None:
    conn.execute("insert into account_book_maps (account_id, book_id, mapped, reason, actor) values (%s, %s, %s, %s, %s)",
                 (account_id, book_id, mapped, (reason or "").strip() or None, actor))


def add_default_book(conn: psycopg.Connection, account_id: str, opened_on: dt.date, created_by: str) -> str | None:
    """계좌의 기본 장부를 매핑해요(계좌 등록·법인 매핑과 같은 트랜잭션에서). 그 법인으로 전에 만든 이 계좌의 기본 장부가
    있으면 다시 매핑하고, 없으면 새로 만들어요. 법인이 없는 계좌는 기본 장부도 없어요(None)."""
    company = conn.execute("select company_id from trading_accounts where account_id = %s", (account_id,)).fetchone()[0]
    if company is None:
        return None
    old = conn.execute("select book_id from ledger_books where account_id = %s and company_id = %s and is_default",
                       (account_id, company)).fetchone()
    if old:
        _map_row(conn, account_id, old[0], True, "법인 매핑", created_by)
        return old[0]
    book_id = _next_id(conn)
    conn.execute("insert into ledger_books (book_id, company_id, account_id, purpose, fund_source, name, is_default,"
                 " opened_on, created_by) values (%s, %s, %s, 'FVPL', %s, %s, true, %s, %s)",
                 (book_id, company, account_id, DEFAULT_SOURCE, DEFAULT_NAME, opened_on, created_by))
    _map_row(conn, account_id, book_id, True, "기본 장부", created_by)
    return book_id


def create_book(conn: psycopg.Connection, company_id: str, purpose: str, name: str, *, opened_on: dt.date,
                fund_source: str = DEFAULT_SOURCE, book_id: str | None = None, account_id: str | None = None) -> Book:
    """법인 아래 장부를 만들어요(R-125). 계좌를 주면 같은 트랜잭션에서 그 계좌에 매핑해요(같은 법인, 배분 여부 Y)."""
    purpose = (purpose or "").upper()
    if purpose not in PURPOSES:
        raise AllocationError(f"보유 목적은 {', '.join(PURPOSES)} 가운데 하나예요: {purpose}")
    if not (name or "").strip():
        raise AllocationError("장부명을 넣어 주세요.")
    fund_source = (fund_source or DEFAULT_SOURCE).upper()
    if not SOURCE_RE.match(fund_source):
        raise AllocationError("자금 출처·사업부 코드는 영문 대문자로 시작하는 대문자·숫자·밑줄 20자 이내예요 (예: DIV_NEW).")
    known = {code: in_use for code, _, _, in_use in conn.execute(
        "select code, name, description, in_use from common_codes where group_id = 'FUND_SOURCE'").fetchall()}
    if not known.get(fund_source):
        why = "사용 안 함으로 꺼져 있어요" if fund_source in known else "공통코드에 없어요"
        raise AllocationError(f"자금 출처·사업부 {fund_source}가 {why}. 코드 관리(STP-4600)의 FUND_SOURCE 그룹에서"
                              f" 먼저 더하거나 켜 주세요 (명령: code add FUND_SOURCE {fund_source} 이름).")
    if book_id is not None and not BOOK_ID_RE.match(book_id):
        raise AllocationError(f"장부 ID는 B와 숫자 4자리예요 (예: B0002). 받은 값: {book_id}")
    if conn.execute("select 1 from companies where company_id = %s", (company_id,)).fetchone() is None:
        raise AllocationError(f"등록되지 않은 법인이에요: {company_id}")
    if account_id is not None:
        _check_map(conn, account_id, company_id, None)
    actor = audit.origin()[1]
    with conn.transaction():
        if book_id is None:
            book_id = _next_id(conn)
        elif conn.execute("select 1 from ledger_books where book_id = %s", (book_id,)).fetchone():
            raise AllocationError(f"이미 있는 장부예요: {book_id}")
        conn.execute("insert into ledger_books (book_id, company_id, account_id, purpose, fund_source, name,"
                     " opened_on, created_by) values (%s, %s, %s, %s, %s, %s, %s, %s)",
                     (book_id, company_id, account_id, purpose, fund_source, name.strip(), opened_on, actor))
        if account_id is not None:
            _map_row(conn, account_id, book_id, True, "장부 등록", actor)
        audit.record(conn, "BOOK_ADD", account_id=account_id, target=book_id,
                     detail={"company_id": company_id, "purpose": purpose, "fund_source": fund_source,
                             "name": name.strip(), "opened_on": opened_on})
    return get_book(conn, book_id)


def add_book(conn: psycopg.Connection, account_id: str, purpose: str, name: str, *, opened_on: dt.date,
             fund_source: str = DEFAULT_SOURCE, book_id: str | None = None) -> Book:
    """계좌에 장부를 하나 더 만들어요. 법인은 계좌의 법인이고, 만들면서 그 계좌에 매핑해요."""
    acct = conn.execute("select company_id from trading_accounts where account_id = %s", (account_id,)).fetchone()
    if acct is None:
        raise AllocationError(f"등록되지 않은 계좌예요: {account_id}")
    if acct[0] is None:
        raise AllocationError(f"계좌 {account_id}는 법인이 없어요. 매핑 관리(STP-4420)에서 법인에 먼저 매핑해요.")
    return create_book(conn, acct[0], purpose, name, opened_on=opened_on, fund_source=fund_source, book_id=book_id,
                       account_id=account_id)


def _check_map(conn: psycopg.Connection, account_id: str, company_id: str, book: "Book | None") -> None:
    """장부를 계좌에 매핑해도 되는지 사람이 읽을 말로 (DB 트리거 ministp_book_map이 한 번 더 지켜요)."""
    acct = conn.execute("select company_id from trading_accounts where account_id = %s", (account_id,)).fetchone()
    if acct is None:
        raise AllocationError(f"등록되지 않은 계좌예요: {account_id}")
    if acct[0] is None:
        raise AllocationError(f"계좌 {account_id}는 법인이 없어요. 먼저 법인에 매핑해요.")
    if acct[0] != company_id:
        raise AllocationError(f"장부는 같은 법인 계좌에만 매핑해요: 계좌 {account_id}는 {acct[0]}, 장부는 {company_id} 소속이에요.")
    if book is not None and book.account_id is not None:
        where = "이미 이 계좌" if book.account_id == account_id else f"계좌 {book.account_id}"
        raise AllocationError(f"장부 {book.book_id}는 {where}에 매핑돼 있어요."
                              + ("" if book.account_id == account_id else " 그 계좌에서 먼저 빼요."))
    if book is not None and book.is_default:
        raise AllocationError(f"{book.book_id}는 계좌 기본 장부라 다른 계좌에 매핑하지 않아요.")
    if not uses_allocation(conn, account_id):
        raise AllocationError(f"계좌 {account_id}의 배분 여부가 N이에요. 계좌 관리(STP-4400)에서 Y로 바꾼 뒤 장부를 매핑해요"
                              f" (명령: account allocation {account_id} Y --reason 사유).")


def book_usage(conn: psycopg.Connection, book_id: str, account_id: str) -> list[str]:
    """장부를 계좌에서 빼지 못하게 하는 기록 (주문 요청 배분, 체결 배분, 배분 정정, 사용 중인 비율표)."""
    out = []
    for label, sql in (
            ("주문 요청 배분", "select count(*) from order_request_allocations a join order_requests q"
                          " using (trade_date, request_no) where a.book_id = %(b)s and q.account_id = %(a)s"),
            ("체결 배분", "select count(*) from execution_allocations where book_id = %(b)s and account_id = %(a)s"),
            ("배분 정정", "select count(*) from allocation_fixes where account_id = %(a)s and %(b)s in (from_book, to_book)")):
        n = conn.execute(sql, {"a": account_id, "b": book_id}).fetchone()[0]
        if n:
            out.append(f"{label} {n}건")
    ratios = [r for (r,) in conn.execute(
        "select r.ratio_id from allocation_ratio_books x join allocation_ratios r using (ratio_id)"
        " where x.book_id = %s and r.account_id = %s and not exists (select 1 from allocation_ratio_events e"
        " where e.ratio_id = r.ratio_id and e.event = 'STOP') order by r.ratio_id", (book_id, account_id))]
    if ratios:
        out.append(f"사용 중인 비율표 {', '.join(ratios)}")
    return out


def map_book(conn: psycopg.Connection, account_id: str, book_id: str, reason: str | None = None) -> Book:
    """법인 장부를 같은 법인 계좌에 매핑해요(R-125). 장부는 한 번에 계좌 하나예요."""
    b = get_book(conn, book_id)
    _check_map(conn, account_id, b.company_id, b)
    with conn.transaction():
        _map_row(conn, account_id, book_id, True, reason, audit.origin()[1])
        audit.record(conn, "BOOK_MAP", account_id=account_id, target=book_id,
                     detail={"mapped": True, "company_id": b.company_id, "reason": (reason or "").strip() or None})
    return get_book(conn, book_id)


def unmap_book(conn: psycopg.Connection, account_id: str, book_id: str, reason: str | None = None) -> Book:
    """계좌에서 장부를 빼요. 그 계좌에서 배분·정정 기록이 없고 사용 중인 비율표에 없을 때만, 기본 장부는 빼지 않아요."""
    b = get_book(conn, book_id)
    if b.account_id != account_id:
        raise AllocationError(f"장부 {book_id}는 계좌 {account_id}에 매핑돼 있지 않아요"
                              + (f" (지금 {b.account_id})." if b.account_id else "."))
    if b.is_default:
        raise AllocationError(f"{book_id}는 계좌 {account_id}의 기본 장부라 빼지 않아요. 장부 배분이 없는 주문 줄이 여기에 담겨요.")
    used = book_usage(conn, book_id, account_id)
    if used:
        raise AllocationError(f"장부 {book_id}는 계좌 {account_id}에 기록이 있어 뺄 수 없어요: {', '.join(used)}."
                              + (" 비율표는 사용 중지하면 빠져요." if any("비율표" in u for u in used) else ""))
    with conn.transaction():
        _map_row(conn, account_id, book_id, False, reason, audit.origin()[1])
        audit.record(conn, "BOOK_MAP", account_id=account_id, target=book_id,
                     detail={"mapped": False, "company_id": b.company_id, "reason": (reason or "").strip() or None})
    return get_book(conn, book_id)


def parse_allocation(text: str) -> dict[str, int] | None:
    """'B0001=60,B0003=40' -> {'B0001': 60, 'B0003': 40}. 쉼표 대신 '/'나 빈칸도 돼요(화면 칸).
    '-'나 빈 값은 장부 배분 없음(기본 장부)."""
    text = (text or "").strip()
    if text in ("", "-"):
        return None
    out: dict[str, int] = {}
    for part in filter(None, re.split(r"[,/\s]+", text)):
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
        raise AllocationError(f"장부 배분은 주문 줄마다 하나예요 (줄 {len(lines)}개, 배분 {len(allocations)}개). "
                              "기본 장부로 둘 줄은 '-'로 적어요.")
    mine = {b.book_id: b for b in books(conn, account_id=account_id)}
    if not uses_allocation(conn, account_id) and any(b in mine and not mine[b].is_default
                                                     for alloc in allocations if alloc for b in alloc):
        raise AllocationError(f"계좌 {account_id}의 배분 여부가 N이라 기본 장부 말고 장부를 고를 수 없어요.")
    for i, (ln, alloc) in enumerate(zip(lines, allocations), 1):
        if not alloc:
            continue
        other = [b for b in alloc if b not in mine]
        if other:
            raise AllocationError(f"{i}번 줄: 계좌 {account_id}의 장부가 아니에요: {', '.join(other)}")
        total = sum(alloc.values())
        if total != ln.qty:
            raise AllocationError(f"{i}번 줄 {ln.symbol}: 배분 합계 {total:,}주가 주문 수량 {ln.qty:,}주와 달라요.")


FVOCI_ASSET_TYPES = frozenset({"STOCK"})   # FVOCI로 지정할 수 있는 자산 유형: 지분상품(주권)뿐


def check_fvoci_eligible(conn: psycopg.Connection, account_id: str, lines, allocations, instruments,
                         by_ratio=None) -> None:
    """FVOCI 장부에는 지분상품(주식)만 살 수 있어요 (R-120, K-IFRS 1109 4.1.4·5.7.5).

    ETF 같은 수익증권은 환매(풋) 가능 상품이라 지분상품의 정의를 충족하지 않고, 그래서 보유자가 FVOCI로 지정할 수
    없어요(당기손익-공정가치). 장부를 직접 적은 줄, 비율표로 나눈 줄, 바스켓 줄 모두 배분이 고정되기 직전에 한 번에
    걸러요. 매도 줄은 보지 않아요(이미 가진 것을 파는 건 막지 않아요). 자산 유형을 모르는 종목도 받지 않아요."""
    from .ledger import Side
    if not allocations:
        return
    mine = {b.book_id: b for b in books(conn, account_id=account_id)}
    ratios_used = list(by_ratio) if by_ratio is not None else [None] * len(lines)
    for i, (ln, alloc, rid) in enumerate(zip(lines, allocations, ratios_used), 1):
        if ln.side is not Side.BUY or not alloc:
            continue
        ac = sorted(b for b in alloc if b in mine and mine[b].purpose in BOND_ONLY_PURPOSES)
        if ac:      # R-144: 상각후원가 장부는 채권만. 주식·ETF 주문 줄은 받지 않아요
            raise AllocationError(f"{i}번 줄 {ln.symbol}: 상각후원가 장부({', '.join(ac)})에는 채권만 살 수 있어요. "
                                  "FVPL 장부를 골라 주세요.")
        fvoci = sorted(b for b in alloc if b in mine and mine[b].purpose == "FVOCI")
        if not fvoci:
            continue
        inst = instruments.get(ln.symbol)
        kind = getattr(getattr(inst, "asset_type", None), "value", None)
        if kind in FVOCI_ASSET_TYPES:
            continue
        what = f"{ln.symbol}({inst.name})" if inst is not None else ln.symbol
        why = f"{kind}는" if kind else "자산 유형을 알 수 없는 종목은"
        how = (f"비율표 {rid}에 FVOCI 장부가 있어요. 이 줄은 장부를 직접 적거나 비율표를 {NO_RATIO}으로 해 주세요."
               if rid else "FVPL 장부를 골라 주세요.")
        raise AllocationError(f"{i}번 줄 {what}: {why} FVOCI 장부({', '.join(fvoci)})에 살 수 없어요. FVOCI 지정은 "
                              f"주식(지분상품)만 돼요(ETF 같은 수익증권은 당기손익-공정가치). {how}")


def pending_sells(conn: psycopg.Connection, account_id: str, day: dt.date | None = None) -> dict[tuple[str, str], int]:
    """(장부, 종목)마다 이미 팔기로 잡혀 있는 수량: 결재 중이거나 승인된(아직 나가지 않은) 매도 요청 수량, 그리고 `day`를
    주면 그날 증권사에 나가 있는 매도 주문의 미체결 잔량(요청 줄의 장부 배분 수량 − 그 장부가 이미 받은 체결).

    나가 있는 주문을 빼지 않으면(v1.96 전) 같은 장부의 주식을 두 번 팔 수 있었어요: 계좌 합계로는 다른 장부의 보유가
    있어 주문 검증(매도가능수량)을 통과하고, 둘 다 체결되면 그 장부 보유가 음수가 돼요. 주문은 당일만 살아 있어서 `day`의
    요청 줄만 보고, 취소를 요청해 증권사가 받은 주문(R-45)은 잔량이 없어요. 증권사 화면에서 직접 취소한 주문은 DB가
    모르므로 그날은 잡힌 채로 남아요(주문가능 조회 `stored_open_orders`와 같이 안전한 쪽)."""
    pending: dict[tuple[str, str], int] = {}
    for book, sym, q in conn.execute(
            "select v.book_id, l.symbol, v.qty from order_line_books_v v"
            " join order_request_lines l using (trade_date, request_no, line_no)"
            " join order_requests_v q using (trade_date, request_no)"
            " where q.account_id = %s and l.side = 'SELL' and q.status in ('PENDING', 'APPROVED')", (account_id,)):
        pending[(book, sym)] = pending.get((book, sym), 0) + q
    if day is None:
        return pending
    for book, sym, q in conn.execute(
            "select v.book_id, l.symbol, v.qty - coalesce((select sum(a.qty) from execution_allocations a"
            "         where a.account_id = q.account_id and a.trade_date = v.trade_date"
            "           and a.request_no = v.request_no and a.line_no = v.line_no and a.book_id = v.book_id), 0)"
            "  from order_line_books_v v"
            "  join order_request_lines l using (trade_date, request_no, line_no)"
            "  join order_requests q using (trade_date, request_no)"
            "  join order_sends s using (trade_date, request_no, line_no)"
            "  left join oms_order_acks k on k.client_id = s.client_id"
            " where q.account_id = %s and l.side = 'SELL' and v.trade_date = %s and s.outcome = 'SENT'"
            "   and (k.client_id is null or k.outcome = 'ACCEPTED')"
            "   and not exists (select 1 from broker_snapshots b where b.kind = 'CANCEL_REQUEST'"
            "                   and b.account_id = q.account_id and b.date = v.trade_date"
            "                   and b.payload ->> 'client_id' = s.client_id)", (account_id, day)):
        if q > 0:
            pending[(book, sym)] = pending.get((book, sym), 0) + int(q)
    return pending


def book_sellable(conn: psycopg.Connection, ledger, account_id: str,
                  day: dt.date | None = None) -> dict[tuple[str, str], int]:
    """(장부, 종목)마다 팔 수 있는 수량 = 장부 보유 − 결재 중인 매도 − `day`에 나가 있는 매도 주문의 미체결 잔량
    (장부 간 공매도 막기, 바스켓 매도에 써요)."""
    bl = book_ledger(conn, ledger, account_id)
    pending = pending_sells(conn, account_id, day)
    return {(b, sym): max(p.qty - pending.get((b, sym), 0), 0)
            for b, pos in bl.positions.items() for sym, p in pos.items() if p.qty > 0}


def basket_book_amounts(conn: psycopg.Connection, account_id: str, text: str | None, total: int,
                        buy: bool) -> tuple[dict[str, int] | None, str]:
    """바스켓의 장부 금액 (R-120). 적은 값이 있으면 그 장부들(계좌의 장부여야), 비우면 매수는 총 주문금액을 기본 비율표로
    나눈 값, 매도나 기본 비율표가 없으면 None(장부를 정하지 않은 줄). (장부별 금액, 근거 설명)."""
    if not uses_allocation(conn, account_id):
        return None, ""
    given = parse_allocation(text or "")
    if given:
        mine = {b.book_id for b in books(conn, account_id=account_id)}
        other = [b for b in given if b not in mine]
        if other:
            raise AllocationError(f"계좌 {account_id}의 장부가 아니에요: {', '.join(other)}")
        return given, f"직접 입력 {len(given)}개"
    r = default_ratio(conn, account_id) if buy else None
    if r is None or total <= 0:
        return None, "정하지 않음"
    got = {b: a for b, a in split_by(total, {b: int(p * 100) for b, p in r.books.items()}).items() if a}
    return got, f"기본 비율표 {r.ratio_id}"


def sell_rule(mine: dict[str, "Book"], free: dict[str, int], symbol: str, qty: int) -> tuple[dict[str, int], str]:
    """장부를 정하지 않은 매도 줄의 기본 규칙 (12/2 '9번'): 그 종목을 가진 FVOCI 아닌 장부들의 팔 수 있는 수량
    (보유 − 결재 중인 매도) 비율대로 나눠요(큰 나머지 순). FVOCI 장부 처분은 지분 전략의 결정이라 줄에 장부를 직접
    적었을 때만 해요. (장부별 수량, 근거 설명). 가진 장부가 없으면 ({}, "")로 두고 주문 검증이 매도가능수량에서 걸러요."""
    held = {b: q for b, q in free.items() if q > 0 and b in mine}
    fvpl = {b: q for b, q in held.items() if mine[b].purpose != "FVOCI"}
    fvoci = sorted(b for b in held if b not in fvpl)
    if not fvpl:
        if fvoci:
            raise AllocationError(f"{symbol}은 FVOCI 장부({', '.join(fvoci)})만 가지고 있어요. "
                                  "FVOCI 장부에서 팔려면 장부를 직접 적어 주세요.")
        return {}, ""
    have = sum(fvpl.values())
    if qty > have and not fvoci and len(fvpl) == 1:   # 한 장부뿐: 모자란 건 주문 검증이 매도가능수량에서 걸러요
        return {next(iter(fvpl)): qty}, "가진 장부(FVOCI 아님)가 하나라 그 장부"
    if qty > have:
        raise AllocationError(f"FVOCI 아닌 장부가 팔 수 있는 {symbol}은 {have:,}주예요"
                              + (f". FVOCI 장부({', '.join(fvoci)})에서도 팔려면 장부를 직접 적어 주세요." if fvoci else "."))
    if len(fvpl) == 1:
        return {next(iter(fvpl)): qty}, "가진 장부(FVOCI 아님)가 하나라 그 장부"
    return {b: q for b, q in split_by(qty, fvpl).items() if q}, "FVOCI 아닌 장부의 보유 비율"


def resolve_sells(conn: psycopg.Connection, ledger, account_id: str, lines, allocations,
                  day: dt.date | None = None) -> list:
    """매도 줄의 장부를 정해요. 장부 배분이 없으면 기본 매도 규칙(`sell_rule`: FVOCI 아닌 장부의 보유 비율, 12/2 '9번'),
    있으면 장부마다 (보유 − 아직 나가지 않은 매도 요청 − `day`에 나가 있는 매도 주문의 미체결 잔량) 안에서만
    (장부 간 공매도 막기)."""
    from .ledger import Side
    allocs = list(allocations) if allocations is not None else [None] * len(lines)
    if not any(ln.side is Side.SELL for ln in lines):
        return allocs
    bl = book_ledger(conn, ledger, account_id)
    mine = {b.book_id: b for b in books(conn, account_id=account_id)}
    pending = pending_sells(conn, account_id, day)
    used: dict[tuple[str, str], int] = {}
    for i, (ln, al) in enumerate(zip(lines, allocs), 1):
        if ln.side is not Side.SELL:
            continue
        holders = {b: p.qty for b in bl.books if (p := bl.positions.get(b, {}).get(ln.symbol)) and p.qty > 0}
        if al is None:
            free = {b: q - pending.get((b, ln.symbol), 0) - used.get((b, ln.symbol), 0) for b, q in holders.items()}
            try:
                al, _ = sell_rule(mine, free, ln.symbol, ln.qty)
            except AllocationError as e:
                raise AllocationError(f"{i}번 줄 {ln.symbol} 매도: {e}") from None
            if al:
                allocs[i - 1] = al
                for b, q in al.items():
                    used[(b, ln.symbol)] = used.get((b, ln.symbol), 0) + q
            continue              # 규칙은 팔 수 있는 수량 안에서 나눠요. 모자라면 주문 검증이 매도가능수량에서 걸러요
        for b, q in al.items():
            free = holders.get(b, 0) - pending.get((b, ln.symbol), 0) - used.get((b, ln.symbol), 0)
            if q > free:
                raise AllocationError(f"{i}번 줄 {ln.symbol} 매도: 장부 {b}에서 팔 수 있는 수량은 {max(free, 0):,}주예요 "
                                      f"(보유 {holders.get(b, 0):,}주, 결재 중이거나 나가 있는 매도 {pending.get((b, ln.symbol), 0):,}주).")
            used[(b, ln.symbol)] = used.get((b, ln.symbol), 0) + q
    return allocs


def insert_allocations(conn: psycopg.Connection, trade_date: dt.date, request_no: int, line_no: int,
                       alloc: dict[str, int] | None, ratio_id: str | None = None) -> None:
    for book_id, qty in (alloc or {}).items():
        conn.execute("insert into order_request_allocations (trade_date, request_no, line_no, book_id, qty, ratio_id)"
                     " values (%s, %s, %s, %s, %s, %s)", (trade_date, request_no, line_no, book_id, qty, ratio_id))


def line_books(conn: psycopg.Connection, trade_date: dt.date, request_no: int) -> dict[int, dict[str, int]]:
    """요청 줄마다 실제로 나눌 장부별 수량 (장부 배분이 없으면 기본 장부에 전부)."""
    out: dict[int, dict[str, int]] = {}
    for line_no, book_id, qty in conn.execute(
            "select line_no, book_id, qty from order_line_books_v where trade_date = %s and request_no = %s"
            " order by line_no, book_id", (trade_date, request_no)):
        out.setdefault(line_no, {})[book_id] = qty
    return out


# ---------- 배분 비율표 (R-120, 12/1 사용자 결정: 기본 비율표 자동 적용) ----------

@dataclass(frozen=True)
class Ratio:
    ratio_id: str
    account_id: str
    name: str
    books: dict[str, Decimal]      # book_id -> %, 큰 비율부터
    in_use: bool
    is_default: bool

    def text(self, names: dict[str, str] | None = None) -> str:
        return " · ".join(f"{(names or {}).get(b, b)} {_pct(p)}%" for b, p in self.books.items())


def _pct(p: Decimal) -> str:
    return f"{p.normalize():f}"


def ratios(conn: psycopg.Connection, account_id: str, *, in_use_only: bool = False) -> list[Ratio]:
    rows = conn.execute("select ratio_id, account_id, name, in_use, is_default from allocation_ratios_v"
                        " where account_id = %s order by ratio_id", (account_id,)).fetchall()
    shares: dict[str, dict[str, Decimal]] = {}
    for rid, book, pct in conn.execute(
            "select x.ratio_id, x.book_id, x.pct from allocation_ratio_books x join allocation_ratios r using (ratio_id)"
            " where r.account_id = %s order by x.ratio_id, x.pct desc, x.book_id", (account_id,)):
        shares.setdefault(rid, {})[book] = pct
    out = [Ratio(rid, acct, name, shares.get(rid, {}), in_use, is_default)
           for rid, acct, name, in_use, is_default in rows]
    return [r for r in out if r.in_use] if in_use_only else out


def get_ratio(conn: psycopg.Connection, account_id: str, ratio_id: str) -> Ratio:
    found = next((r for r in ratios(conn, account_id) if r.ratio_id == ratio_id.upper()), None)
    if found is None:
        raise AllocationError(f"계좌 {account_id}의 배분 비율표가 아니에요: {ratio_id}")
    return found


def default_ratio(conn: psycopg.Connection, account_id: str) -> Ratio | None:
    return next((r for r in ratios(conn, account_id) if r.is_default), None)


def parse_ratio(text: str) -> dict[str, Decimal]:
    """'B0001=60/B0003=40' -> {'B0001': 60, 'B0003': 40}. 비율은 %이고 소수 둘째 자리까지."""
    out: dict[str, Decimal] = {}
    bad = f"비율표는 장부ID=비율(%)을 '/'나 쉼표로 이어요 (예: B0001=60/B0003=40): {text}"
    for part in filter(None, re.split(r"[,/\s]+", (text or "").strip())):
        book, _, pct = part.partition("=")
        book = book.strip().upper()
        try:
            n = Decimal(pct.strip().rstrip("%"))
        except ArithmeticError:
            raise AllocationError(bad) from None
        if not BOOK_ID_RE.match(book) or not n.is_finite() or n <= 0 or n > 100 or n != n.quantize(Decimal("0.01")):
            raise AllocationError(bad)
        if book in out:
            raise AllocationError(f"같은 장부가 두 번 있어요: {book}")
        out[book] = n
    if not out:
        raise AllocationError(bad)
    return out


def _next_ratio_id(conn) -> str:
    conn.execute("select pg_advisory_xact_lock(hashtext('ministp.ratio_id'))")
    n = conn.execute("select coalesce(max(substr(ratio_id, 2)::int), 0) + 1 from allocation_ratios").fetchone()[0]
    if n > 9999:
        raise AllocationError("비율표 ID를 더 만들 수 없어요 (P9999까지)")
    return f"P{n:04d}"


def add_ratio(conn: psycopg.Connection, account_id: str, name: str, shares: dict[str, Decimal], *,
              make_default: bool = False) -> Ratio:
    """계좌에 배분 비율표를 만들어요. 장부는 그 계좌 것이고 비율 합계는 100%예요."""
    if not name.strip():
        raise AllocationError("비율표명을 넣어 주세요.")
    mine = {b.book_id for b in books(conn, account_id=account_id)}
    if not mine:
        raise AllocationError(f"등록되지 않은 계좌이거나 장부가 없어요: {account_id}")
    if not uses_allocation(conn, account_id):
        raise AllocationError(f"계좌 {account_id}의 배분 여부가 N이에요. 계좌 관리(STP-4400)에서 Y로 바꾼 뒤 비율표를 만들어요.")
    other = [b for b in shares if b not in mine]
    if other:
        raise AllocationError(f"계좌 {account_id}의 장부가 아니에요: {', '.join(other)}")
    total = sum(shares.values())
    if total != 100:
        raise AllocationError(f"비율 합계가 {_pct(total)}%예요. 100%가 되게 적어 주세요.")
    user = audit.origin()[1]
    with conn.transaction():
        rid = _next_ratio_id(conn)
        conn.execute("insert into allocation_ratios (ratio_id, account_id, name, created_by) values (%s, %s, %s, %s)",
                     (rid, account_id, name.strip(), user))
        with conn.cursor() as cur:
            cur.executemany("insert into allocation_ratio_books (ratio_id, book_id, pct) values (%s, %s, %s)",
                            [(rid, b, p) for b, p in shares.items()])
        audit.record(conn, "RATIO_ADD", account_id=account_id, target=rid,
                     detail={"name": name.strip(), "books": {b: str(p) for b, p in shares.items()}})
        if make_default:
            set_default(conn, account_id, rid)
    return get_ratio(conn, account_id, rid)


def set_default(conn: psycopg.Connection, account_id: str, ratio_id: str | None) -> Ratio | None:
    """계좌의 기본 비율표를 정해요. None이면 기본을 없애요(장부를 정하지 않은 매수 줄은 기본 장부)."""
    with conn.transaction():
        if ratio_id is None:
            if default_ratio(conn, account_id) is None:
                raise AllocationError(f"계좌 {account_id}에는 기본 비율표가 없어요.")
            conn.execute("insert into allocation_ratio_events (account_id, ratio_id, event, actor)"
                         " values (%s, null, 'NO_DEFAULT', %s)", (account_id, audit.origin()[1]))
            audit.record(conn, "RATIO_DEFAULT", account_id=account_id, target=None, detail={"event": "NO_DEFAULT"})
            return None
        r = get_ratio(conn, account_id, ratio_id)
        if not r.in_use:
            raise AllocationError(f"사용 중지한 비율표예요: {r.ratio_id} {r.name}")
        if r.is_default:
            raise AllocationError(f"이미 계좌 기본 비율표예요: {r.ratio_id} {r.name}")
        conn.execute("insert into allocation_ratio_events (account_id, ratio_id, event, actor)"
                     " values (%s, %s, 'DEFAULT', %s)", (account_id, r.ratio_id, audit.origin()[1]))
        audit.record(conn, "RATIO_DEFAULT", account_id=account_id, target=r.ratio_id, detail={"event": "DEFAULT"})
    return get_ratio(conn, account_id, r.ratio_id)


def stop_ratio(conn: psycopg.Connection, account_id: str, ratio_id: str) -> Ratio:
    """비율표를 더는 쓰지 않아요. 계좌 기본이었으면 기본도 없어져요. 이미 나눈 요청 줄의 근거로는 남아요."""
    with conn.transaction():
        r = get_ratio(conn, account_id, ratio_id)
        if not r.in_use:
            raise AllocationError(f"이미 사용 중지한 비율표예요: {r.ratio_id} {r.name}")
        conn.execute("insert into allocation_ratio_events (account_id, ratio_id, event, actor)"
                     " values (%s, %s, 'STOP', %s)", (account_id, r.ratio_id, audit.origin()[1]))
        audit.record(conn, "RATIO_STOP", account_id=account_id, target=r.ratio_id,
                     detail={"was_default": r.is_default})
    return get_ratio(conn, account_id, r.ratio_id)


def uses_allocation(conn: psycopg.Connection, account_id: str) -> bool:
    """계좌 배분 여부 (계좌 마스터 STP-4400에서 정함, 행이 없으면 N). Y인 계좌만 장부를 더하고 비율표를 둬요."""
    return conn.execute("select ministp_account_uses_books(%s)", (account_id,)).fetchone()[0]


def set_uses_books(conn: psycopg.Connection, account_id: str, on: bool, reason: str, *, ledger=None) -> None:
    """계좌 배분 여부를 바꿔요. N으로는 기본 장부 말고 다른 장부에 보유가 없고, 결재 중인 요청 줄이 다른 장부 몫이
    없을 때만 돼요(남은 장부와 비율표는 기록으로 남고, 다시 Y로 하면 이어서 써요)."""
    if not reason.strip():
        raise AllocationError("배분 여부를 바꾸는 사유를 적어 주세요.")
    if conn.execute("select 1 from trading_accounts where account_id = %s", (account_id,)).fetchone() is None:
        raise AllocationError(f"등록되지 않은 계좌예요: {account_id}")
    if uses_allocation(conn, account_id) == on:
        raise AllocationError(f"계좌 {account_id}의 배분 여부는 이미 {'Y' if on else 'N'}예요.")
    if not on:
        if ledger is None:
            raise ValueError("turning books off needs the account's ledger")
        default = default_book(conn, account_id)
        bl = book_ledger(conn, ledger, account_id)
        held = sorted(b for b, ps in bl.positions.items() if b != (default and default.book_id)
                      and any(p.qty for p in ps.values()))
        if held:
            raise AllocationError(f"기본 장부가 아닌 장부에 보유가 있어 N으로 바꿀 수 없어요: {', '.join(held)}. "
                                  "그 보유를 다 판 뒤에 바꿔요.")
        pending = conn.execute(
            "select count(*) from order_request_allocations a join order_requests_v q using (trade_date, request_no)"
            " join ledger_books b using (book_id) where q.account_id = %s and not b.is_default"
            " and q.status in ('PENDING', 'APPROVED')", (account_id,)).fetchone()[0]
        if pending:
            raise AllocationError(f"결재 중이거나 승인 후 아직 나가지 않은 요청에 기본 장부가 아닌 장부 몫이 {pending}줄 있어요. "
                                  "그 요청을 끝내거나 취소한 뒤에 바꿔요.")
    with conn.transaction():
        conn.execute("insert into account_allocation_history (account_id, uses_books, reason, actor)"
                     " values (%s, %s, %s, %s)", (account_id, on, reason.strip(), audit.origin()[1]))
        audit.record(conn, "ACCOUNT_ALLOCATION", account_id=account_id, target=account_id,
                     detail={"uses_books": on, "reason": reason.strip()})


def chosen_ratio(conn: psycopg.Connection, account_id: str, ratio: str | None) -> Ratio | None:
    """이번 요청의 비율표: 비우면 계좌 기본, NONE이면 안 씀, 아니면 그 비율표(사용 중이어야)."""
    ratio = (ratio or "").strip().upper()
    if not uses_allocation(conn, account_id):     # 배분 여부 N: 비율표를 쓰지 않아요
        if ratio not in ("", "-", NO_RATIO):
            raise AllocationError(f"계좌 {account_id}의 배분 여부가 N이라 비율표를 쓰지 않아요.")
        return None
    if ratio in ("", "-"):
        return default_ratio(conn, account_id)
    if ratio == NO_RATIO:
        return None
    r = get_ratio(conn, account_id, ratio)
    if not r.in_use:
        raise AllocationError(f"사용 중지한 비율표예요: {r.ratio_id} {r.name}")
    return r


def ratio_split(r: Ratio, qty: int) -> dict[str, int]:
    """줄 수량을 비율표대로 나눠요(큰 나머지 순). 0주가 된 장부는 빠져요."""
    got = split_by(qty, {b: int(p * 100) for b, p in r.books.items()})
    return {b: q for b, q in got.items() if q}


def apply_ratio(conn: psycopg.Connection, account_id: str, lines, allocations, ratio: str | None):
    """장부를 정하지 않은 매수 줄을 비율표로 나눠요. (줄마다 장부별 수량, 줄마다 근거 비율표 ID 또는 None)."""
    from .ledger import Side
    allocs = list(allocations) if allocations is not None else [None] * len(lines)
    r = chosen_ratio(conn, account_id, ratio)
    used: list[str | None] = [None] * len(lines)
    if r is None:
        return allocs, used
    for i, ln in enumerate(lines):
        if ln.side is Side.BUY and not allocs[i]:
            allocs[i], used[i] = ratio_split(r, ln.qty), r.ratio_id
    return allocs, used


# ---------- 체결 배분 (R-120) ----------

def split_by(total: int, weights: dict[str, int]) -> dict[str, int]:
    """`total`을 `weights` 비율로 나눠요. 내림한 뒤 남는 끝수는 나머지가 큰 몫부터, 같으면 무게가 큰 몫, 장부 ID 순."""
    w = sum(weights.values())
    if w <= 0:
        raise ValueError("weights must add up to more than zero")
    base = {k: total * v // w for k, v in weights.items()}
    left = total - sum(base.values())
    order = sorted(weights, key=lambda k: (-(total * weights[k] % w), -weights[k], k))
    for k in order[:left]:
        base[k] += 1
    return base


def cumulative_split(spec: dict[str, int], done: dict[str, int], fill: int) -> dict[str, int]:
    """누적 목표 방식: 이번 체결 뒤 누적 체결 × 배분 비율이 목표, 이번 몫 = 목표 - 이미 받은 몫.
    어느 장부도 배분 수량을 넘지 않고, 다 체결되면 배분 수량과 정확히 같아요."""
    filled = sum(done.values()) + fill
    if filled > sum(spec.values()):
        raise ValueError("fill exceeds the allocated quantity")
    target = split_by(filled, spec)
    out = {b: max(0, target[b] - done.get(b, 0)) for b in spec}
    diff = fill - sum(out.values())
    for b in sorted(spec, key=lambda b: (-spec[b], b)):          # 목표가 거꾸로 간 몫이 있으면 남은 자리로 맞춰요
        room = spec[b] - done.get(b, 0) - out[b]
        if diff > 0 and room > 0:
            take = min(room, diff)
            out[b] += take
            diff -= take
        elif diff < 0 and out[b] > 0:
            give = min(out[b], -diff)
            out[b] -= give
            diff += give
    return {b: q for b, q in out.items() if q}


def line_of_execution(conn: psycopg.Connection, account_id: str, exec_id: str) -> tuple[dt.date, int, int] | None:
    """체결 ID(`YYYYMMDD-주문번호-순번`)의 요청 줄 (주문일, 요청 번호, 줄 번호). 요청 없이 낸 주문이면 None."""
    day, _, rest = exec_id.partition("-")
    order_no = rest.rpartition("-")[0]
    try:
        trade_date = dt.datetime.strptime(day, "%Y%m%d").date()
    except ValueError:
        return None
    row = conn.execute(
        "select s.trade_date, s.request_no, s.line_no from oms_order_acks k"
        " join oms_orders o using (client_id) join order_sends s on s.client_id = k.client_id"
        " where k.order_no = %s and o.trade_date = %s and o.account_id = %s", (order_no, trade_date, account_id)).fetchall()
    return tuple(row[0]) if len(row) == 1 else None


def allocate_execution(conn: psycopg.Connection, account_id: str, seq: int, exec_id: str, qty: int,
                       commission: int, taxes: int, *, symbol: str | None = None, side: str | None = None,
                       trade_date: dt.date | None = None) -> dict[str, int]:
    """체결 하나를 장부에 나눠 `execution_allocations`에 남겨요(원장이 체결을 기록하는 트랜잭션 안에서).
    요청 줄의 장부 배분이 있으면 누적 목표 방식, 없으면 기본 장부에 전부. 수수료·세금은 수량 비율로.
    배분 여부 Y 계좌에서 결재 요청 줄을 찾지 못한 체결(결재 요청 없이 시스템에서 보낸 주문)은 장부에 넣지 않고
    미배분 체결로 남겨요(12/2 사용자 결정). 승인 권한자가 `assign_execution`으로 장부를 정할 때까지 그날 마감이 막혀요."""
    line = line_of_execution(conn, account_id, exec_id)
    if line is None and symbol and _has_books(conn, account_id):
        conn.execute("insert into unallocated_executions (event_seq, account_id, exec_id, trade_date, symbol, side, qty)"
                     " values (%s, %s, %s, %s, %s, %s, %s)",
                     (seq, account_id, exec_id, trade_date, symbol, side, qty))
        return {}
    shares: dict[str, int] | None = None
    if line is not None:
        spec = {b: q for b, q in conn.execute(
            "select book_id, qty from order_line_books_v where trade_date = %s and request_no = %s and line_no = %s",
            line)}
        if spec:
            done = {b: int(q) for b, q in conn.execute(
                "select book_id, sum(qty) from execution_allocations where account_id = %s and trade_date = %s"
                " and request_no = %s and line_no = %s group by book_id", (account_id, *line))}
            shares = cumulative_split(spec, done, qty)
    if shares is None:
        book = default_book(conn, account_id)
        if book is None:
            return {}
        shares = {book.book_id: qty}
    fees, tax = split_by(commission, shares), split_by(taxes, shares)
    with conn.cursor() as cur:
        cur.executemany(
            "insert into execution_allocations (event_seq, account_id, exec_id, book_id, qty, commission, taxes,"
            " trade_date, request_no, line_no) values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            [(seq, account_id, exec_id, b, q, fees[b], tax[b], *(line or (None, None, None)))
             for b, q in shares.items()])
    return shares


CASH_EVENTS = ("DepositEvent", "WithdrawalEvent", "TransferInEvent", "TransferOutEvent", "AdjustmentEvent",
               "AdjustmentCancelEvent")
CASH_KINDS = frozenset({"DEPOSIT", "WITHDRAWAL", "TRANSFER_IN", "TRANSFER_OUT", "ADJUSTMENT", "ADJUSTMENT_CANCEL"})
# 입출금·대체·조정과 그 취소: 계좌 원장이 이벤트 하나에 전표 하나를 만들어요. 12/2에는 장부로 나누지 않았고(계좌 공통),
# v1.84(12/5 사용자 결정 '입출금에 장부 지정')부터 기록할 때 장부 하나를 `cash_allocations`에 남겨요.


def check_cash_book(conn: psycopg.Connection, account_id: str, book_id: str | None) -> str | None:
    """입출금·대체·조정에 고른 장부가 그 계좌의 장부인지 (기록 전에, 사용자 말로 거절)."""
    if book_id is None:
        return None
    mine = {b.book_id for b in books(conn, account_id=account_id)}
    if book_id not in mine:
        raise AllocationError(f"{book_id}는 계좌 {account_id}의 장부가 아니에요. 이 계좌의 장부: "
                              f"{', '.join(sorted(mine)) or '없음'} (book list로 확인).")
    return book_id


def allocate_cash(conn: psycopg.Connection, account_id: str, seq: int, ev, amount: int,
                  book_id: str | None = None) -> str | None:
    """입금·출금·대체·조정 이벤트 하나가 어느 장부의 돈인지 `cash_allocations`에 남겨요(원장이 그 이벤트를 기록하는
    트랜잭션 안에서). 고른 장부, 고르지 않으면 계좌의 기본 장부예요. 조정 취소는 고를 수 없고 그 조정의 장부를 따라가요
    (조정에 장부가 없으면 취소도 계좌 공통). 장부가 없는 계좌는 남기지 않아요. `amount`는 예수금 증감(+ 들어옴)."""
    chosen = book_id is not None
    if type(ev).__name__ == "AdjustmentCancelEvent":
        row = conn.execute(
            "select c.book_id from cash_allocations c join ledger_events e on e.seq = c.event_seq"
            " where c.account_id = %s and e.event_type = 'AdjustmentEvent' and e.payload ->> 'adjustment_id' = %s",
            (account_id, str(ev.adjustment_id))).fetchone()
        if row is None:
            return None
        book_id, chosen = row[0], False
    elif book_id is None:
        book = default_book(conn, account_id)
        if book is None:
            return None
        book_id = book.book_id
    conn.execute("insert into cash_allocations (event_seq, account_id, book_id, amount, chosen)"
                 " values (%s, %s, %s, %s, %s)", (seq, account_id, book_id, amount, chosen))
    return book_id


def _has_books(conn: psycopg.Connection, account_id: str) -> bool:
    """배분 여부 Y이고 기본 장부 말고 장부가 있는 계좌: 요청 없는 체결을 어느 장부에 둘지 사람이 정해야 해요."""
    return uses_allocation(conn, account_id) and any(not b.is_default for b in books(conn, account_id=account_id))


UNALLOCATED = "UNALLOC"      # 장부별 원장에서 아직 장부를 정하지 않은 체결이 모이는 자리 (장부 아님)


@dataclass(frozen=True)
class Unallocated:
    exec_id: str
    trade_date: dt.date
    symbol: str
    side: str
    qty: int
    event_seq: int


def unallocated(conn: psycopg.Connection, account_id: str, *, upto: dt.date | None = None) -> list[Unallocated]:
    """장부를 아직 정하지 않은 미배분 체결 (지정되면 빠져요)."""
    return [Unallocated(*r) for r in conn.execute(
        "select u.exec_id, u.trade_date, u.symbol, u.side, u.qty, u.event_seq from unallocated_executions u"
        " where u.account_id = %s and (%s::date is null or u.trade_date <= %s)"
        " and not exists (select 1 from execution_allocations a where a.account_id = u.account_id"
        "                 and a.exec_id = u.exec_id) order by u.event_seq", (account_id, upto, upto))]


def _sellable_since(ledger, bl: "BookLedger", u: "Unallocated") -> dict[str, int]:
    """미배분 매도 `u`를 장부마다 몇 주까지 받을 수 있는지: 그 체결 때의 장부 보유와 그 뒤 모든 시점의 보유 중 가장 작은 값.
    지금 보유로 나누면 체결 뒤에 산 장부가 그 전에 판 것이 되어 그 장부의 보유가 체결일에 음수가 돼요(12/14 야간 무작위 시험)."""
    at = next((n for n, ev in enumerate(ledger.events) if getattr(ev, "exec_id", None) == u.exec_id), None)
    running: dict[str, int] = {}
    least: dict[str, int] = {}
    for m in bl.moves:
        if m.symbol != u.symbol or m.book_id == UNALLOCATED:
            continue
        if at is not None and m.event >= at and m.book_id not in least:
            least[m.book_id] = running.get(m.book_id, 0)            # 체결 때 보유
        running[m.book_id] = running.get(m.book_id, 0) + m.qty_delta
        if m.book_id in least:
            least[m.book_id] = min(least[m.book_id], running[m.book_id])
    return {b: least.get(b, q) for b, q in running.items()}


def rule_split(conn: psycopg.Connection, ledger, account_id: str, u: "Unallocated", bl=None,
               day: dt.date | None = None) -> tuple[dict[str, int], str]:
    """미배분 체결을 나눌 규칙 (12/2 사용자 질문 뒤: 사전배분이 원칙이라 체결 뒤에는 사람이 장부를 고르지 않아요).
    매수: 계좌 기본 비율표에 FVOCI 장부가 없으면 그 비율표대로, 아니면(또는 비율표가 없으면) 기본 장부에 전부.
          FVOCI는 취득 전에 지정해야 해서 체결 뒤에는 FVOCI로 보내지 않아요.
    매도: 그 종목을 가진 FVOCI 아닌 장부들의 보유 비율대로(큰 나머지 순). 모자라면 남는 수량만 FVOCI 장부 보유 비율대로.
    돌려주는 값: (장부별 수량, 근거 설명). 매도 수량을 다 채우지 못하면 빈 몫을 남기지 않고 AllocationError."""
    mine = {b.book_id: b for b in books(conn, account_id=account_id)}
    if u.side == "BUY":
        r = default_ratio(conn, account_id)
        if r and not any(mine[b].purpose == "FVOCI" for b in r.books if b in mine):
            return ratio_split(r, u.qty), f"기본 비율표 {r.name}"
        default = next(b for b in mine.values() if b.is_default)
        return {default.book_id: u.qty}, ("기본 장부 (기본 비율표에 FVOCI 장부가 있어 쓰지 않음)" if r else "기본 장부")
    if bl is None:
        bl = book_ledger(conn, ledger, account_id)
    pending = pending_sells(conn, account_id, day)       # 장부가 이미 팔기로 잡은 수량(결재 중·승인·나가 있는 주문)은 빼요
    held = {b: q - pending.get((b, u.symbol), 0) for b, q in _sellable_since(ledger, bl, u).items()}
    held = {b: q for b, q in held.items() if b in mine and q > 0}
    fvpl = {b: q for b, q in held.items() if mine[b].purpose != "FVOCI"}
    fvoci = {b: q for b, q in held.items() if mine[b].purpose == "FVOCI"}
    if u.qty > sum(held.values()):
        raise AllocationError(f"체결일({u.trade_date})부터 장부들이 계속 가졌고 다른 매도에 잡히지 않은 {u.symbol}이 {sum(held.values()):,}주라 "
                              f"매도 {u.qty:,}주를 나눌 수 없어요.")
    take = min(u.qty, sum(fvpl.values()))
    out = {b: q for b, q in (split_by(take, fvpl) if take else {}).items() if q}
    if u.qty > take:
        out.update({b: q for b, q in split_by(u.qty - take, fvoci).items() if q})
        return out, "보유 비율 (FVOCI 아닌 장부 먼저, 모자란 만큼 FVOCI 장부)"
    return out, "FVOCI 아닌 장부의 보유 비율"


def assign_execution(conn: psycopg.Connection, ledger, account_id: str, exec_id: str, reason: str,
                     today: dt.date) -> dict[str, int]:
    """미배분 체결 하나를 규칙(`rule_split`)대로 장부에 나눠 확정해요. 승인 권한자가 사유와 함께 그날 마감 전에 하고
    (12/2 사용자 결정), 장부를 고르는 재량은 없어요(체결 뒤 가격을 보고 장부를 고르면 사전배분 통제를 비켜 가요).
    수수료·세금은 수량 비율로 나누고 확정한 사람과 사유를 체결 배분 행에 남겨요. 한 번 확정하면 바꾸지 못해요."""
    from . import approval, audit
    user = approval.actor()
    if not (reason or "").strip():
        raise AllocationError("확정 사유를 적어 주세요.")
    with conn.transaction():
        approval.require(conn, user, "ORDER_APPROVE", account_id, today)
        u = next((x for x in unallocated(conn, account_id) if x.exec_id == exec_id), None)
        if u is None:
            if conn.execute("select 1 from execution_allocations where account_id = %s and exec_id = %s",
                            (account_id, exec_id)).fetchone():
                raise AllocationError(f"{exec_id}는 이미 장부를 확정했어요. 확정은 바꾸지 못해요.")
            raise AllocationError(f"미배분 체결이 아니에요: {exec_id}")
        from .ledger import book_date
        booked = book_date(_execution(ledger, exec_id))   # 마감 후 체결(R-78)은 전표가 잡힌 열린 날 기준
        if conn.execute("select 1 from day_closes where account_id = %s and date >= %s",
                        (account_id, booked)).fetchone():
            raise AllocationError(f"{booked}은(는) 이미 마감했어요. 미배분 체결은 마감 전에 확정해요.")
        alloc, basis = rule_split(conn, ledger, account_id, u, day=today)
        r = ledger.execution_result(exec_id)
        fees, tax = split_by(r.commission, alloc), split_by(r.tx_tax + r.rural_tax, alloc)
        with conn.cursor() as cur:
            cur.executemany(
                "insert into execution_allocations (event_seq, account_id, exec_id, book_id, qty, commission, taxes,"
                " assigned_by, assign_reason) values (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                [(u.event_seq, account_id, exec_id, b, q, fees[b], tax[b], user, reason.strip())
                 for b, q in alloc.items()])
        audit.record(conn, "FILL_ASSIGN", account_id=account_id, target=exec_id,
                     detail={"books": alloc, "rule": basis, "reason": reason.strip()})
    return dict(alloc)


# ---------- 장부 예산 (R-120, 12/2 '7번'): 투자 지침을 장부에도 매핑 ----------

BOOK_MEASURES = ("TOTAL_STOCK", "DAILY_BUY")   # 장부에 거는 계산 방식. 종목 비중·외부 한도는 계좌·법인 단위 그대로


def book_guide_on(conn: psycopg.Connection, book_id: str, day: dt.date) -> tuple[str, dt.date | None]:
    """장부에 `day`에 매핑된 지침 ID와 적용 시작일. 매핑이 없으면 (G00, None): 장부에 따로 거는 한도 없음."""
    from .limits import NONE_GUIDE
    row = conn.execute("select guide_id, effective_from from book_guides where book_id = %s and effective_from <= %s"
                       " order by effective_from desc, id desc limit 1", (book_id, day)).fetchone()
    return (row[0], row[1]) if row else (NONE_GUIDE, None)


def book_guide_history(conn: psycopg.Connection, book_id: str) -> list[tuple]:
    """(지침 ID, 지침 이름, 적용 시작일, 사유, 정한 사람, 기록 시각), 늦은 것부터."""
    return conn.execute("select g.guide_id, i.name, g.effective_from, g.reason, g.set_by, g.created_at"
                        " from book_guides g join investment_guides i using (guide_id) where g.book_id = %s"
                        " order by g.effective_from desc, g.id desc", (book_id,)).fetchall()


def assign_book_guide(conn: psycopg.Connection, book_id: str, guide_id: str | None, effective_from: dt.date,
                      reason: str, today: dt.date) -> None:
    """장부를 투자 지침에 매핑해요(새 행, 장부 예산). 비우거나 '없음'이면 G00(그날부터 장부 한도 없음).
    계좌 지침 매핑과 같은 권한(그 계좌의 권한 관리)이 있어야 해요."""
    from . import audit
    from .limits import NONE_GUIDE, NONE_WORDS, _admin, _lock
    if guide_id is None or guide_id.strip().lower() in NONE_WORDS:
        guide_id = NONE_GUIDE
    guide_id = guide_id.strip().upper()
    reason = (reason or "").strip()
    if not reason:
        raise AllocationError("장부 지침을 바꾸는 사유를 적어 주세요.")
    b = get_book(conn, book_id)
    if b.book_id == UNALLOCATED:
        raise AllocationError("미배분 자리는 장부가 아니에요.")
    if b.account_id is None:
        raise AllocationError(f"장부 {book_id}는 계좌에 매핑돼 있지 않아요. 매핑 관리(STP-4420)에서 계좌에 매핑한 뒤 지침을 정해요.")
    with conn.transaction():
        _lock(conn)
        by = _admin(conn, b.account_id, today)
        if conn.execute("select 1 from investment_guides where guide_id = %s", (guide_id,)).fetchone() is None:
            raise AllocationError(f"없는 지침이에요: {guide_id}. guide list로 확인해 주세요.")
        last = conn.execute("select guide_id, effective_from from book_guides where book_id = %s"
                            " order by effective_from desc, id desc limit 1", (book_id,)).fetchone()
        if (last and last[0] == guide_id) or (not last and guide_id == NONE_GUIDE):
            raise AllocationError(f"{book_id}는 이미 {guide_id}{' (장부 한도 없음)' if guide_id == NONE_GUIDE else ''}이에요.")
        if last and effective_from < last[1]:
            raise AllocationError(f"적용 시작일이 지금 매핑의 시작일({last[1]})보다 빨라요.")
        conn.execute("insert into book_guides (book_id, guide_id, effective_from, reason, set_by)"
                     " values (%s, %s, %s, %s, %s)", (book_id, guide_id, effective_from, reason, by))
        audit.record(conn, "BOOK_GUIDE", account_id=b.account_id, target=book_id,
                     detail={"before": last[0] if last else None, "after": guide_id,
                             "effective_from": effective_from, "reason": reason})


@dataclass(frozen=True)
class BookBudget:
    """장부 하나의 그날 예산 사용 (STP-5300 장부별 지침, 결재 요청 검사). 금액은 원."""
    book_id: str
    guide_id: str
    guide_name: str
    total_limit: int | None      # 투자 합계 한도 (장부 보유 평가 + 결재 중·미체결 매수)
    daily_limit: int | None      # 하루 매수 한도 (오늘 체결된 매수 + 결재 중·미체결 매수)
    held_value: int              # 장부 보유 평가금액 (현재가, 없으면 마지막 종가, 없으면 장부금액)
    pending_buy: int             # 결재 대기·승인 뒤 미전송 매수와 오늘 나간 매수의 덜 찬 몫 (주문가 기준)
    bought_today: int            # 오늘 이 장부에 체결 배분된 매수 금액

    @property
    def used(self) -> int:
        return self.held_value + self.pending_buy

    @property
    def left(self) -> int | None:
        return None if self.total_limit is None else self.total_limit - self.used

    @property
    def daily_left(self) -> int | None:
        return None if self.daily_limit is None else self.daily_limit - self.bought_today - self.pending_buy


def book_budgets(conn: psycopg.Connection, ledger, account_id: str, day: dt.date,
                 prices: dict[str, int] | None = None, bl: "BookLedger | None" = None,
                 exclude: frozenset = frozenset(), statuses: tuple = ("PENDING", "APPROVED")) -> dict[str, BookBudget]:
    """계좌의 장부마다 그날 지침과 예산 사용. 지침이 없는 장부(G00)도 사용 금액은 보여요.
    `exclude`: 결재 중 매수에서 뺄 요청 (주문일, 요청 번호). 승인·전송 때 그 요청을 다시 검사하려고 빼고 더해요(v1.86).
    `statuses`: 결재 중 매수로 셀 요청 상태. 요청 때는 대기·승인 둘 다, 승인·전송 때는 승인된 것만(아직 대기인 남의 요청은
    그 요청을 승인할 때 검사해요)."""
    from .limits import guide_of
    bl = bl or book_ledger(conn, ledger, account_id)
    prices = prices or {}
    pending: dict[str, int] = {}
    for book, sym, q, price in conn.execute(
            "select v.book_id, l.symbol, v.qty, l.limit_price from order_line_books_v v"
            " join order_request_lines l using (trade_date, request_no, line_no)"
            " join order_requests_v q using (trade_date, request_no)"
            " where q.account_id = %s and l.side = 'BUY' and q.status = any(%s)"
            " and (v.trade_date, v.request_no) not in (select * from unnest(%s::date[], %s::int[]))",
            (account_id, list(statuses), [k.trade_date for k in exclude], [k.request_no for k in exclude])):
        pending[book] = pending.get(book, 0) + q * (price or prices.get(sym) or bl.closes.get(sym) or 0)
    got = {(td, rno, lno, b): int(q) for td, rno, lno, b, q in conn.execute(
        "select trade_date, request_no, line_no, book_id, sum(qty) from execution_allocations where account_id = %s"
        " and trade_date = %s group by 1, 2, 3, 4", (account_id, day))}
    for td, rno, lno, book, q, sym, price in conn.execute(       # 오늘 나간 매수 중 아직 덜 찬 몫 (미체결)
            "select v.trade_date, v.request_no, v.line_no, v.book_id, v.qty, l.symbol, l.limit_price"
            " from order_line_books_v v join order_request_lines l using (trade_date, request_no, line_no)"
            " join order_requests q using (trade_date, request_no) join order_sends s using (trade_date, request_no, line_no)"
            " left join oms_order_acks k on k.client_id = s.client_id"
            " where q.account_id = %s and v.trade_date = %s and l.side = 'BUY' and s.outcome = 'SENT'"
            " and coalesce(k.outcome, 'ACCEPTED') = 'ACCEPTED'", (account_id, day)):
        left = q - got.get((td, rno, lno, book), 0)
        if left > 0:
            pending[book] = pending.get(book, 0) + left * (price or prices.get(sym) or bl.closes.get(sym) or 0)
    bought: dict[str, int] = {}
    for f in bl.fills:
        if f.trade_date == day and f.side == "BUY":
            bought[f.book_id] = bought.get(f.book_id, 0) + f.qty * f.price
    out = {}
    for b in bl.books.values():
        if b.book_id == UNALLOCATED:
            continue
        gid, _ = book_guide_on(conn, b.book_id, day)
        g = guide_of(conn, gid, day)
        held = sum(x.qty * (prices.get(s) or bl.closes.get(s) or 0) or x.cost for s, x in bl.holdings(b.book_id).items())
        out[b.book_id] = BookBudget(b.book_id, gid, g.name, g.total_stock, g.daily_buy, held,
                                    pending.get(b.book_id, 0), bought.get(b.book_id, 0))
    return out


def budget_overs(conn: psycopg.Connection, ledger, account_id: str, day: dt.date, lines, allocs,
                 prices: dict[str, int] | None = None, *, exclude: frozenset = frozenset(),
                 labels: list[str] | None = None, statuses: tuple = ("PENDING", "APPROVED")) -> list[tuple[int, str]]:
    """장부 예산 검사 (12/2 '7번', v1.86): 매수 줄의 장부 몫마다 (장부 보유 평가 + 결재 중·미체결 매수 + 앞 줄 + 이 몫)이
    장부 지침의 투자 합계 한도를, (오늘 체결된 매수 + 결재 중·미체결 매수 + 앞 줄 + 이 몫)이 하루 매수 한도를 넘으면 걸러요.
    장부를 정하지 않은 매수 줄(`allocs`의 None)은 기본 장부 몫이에요. 결재 요청·승인·전송 때 같은 검사를 해요: 승인·전송은
    고른 요청을 결재 중 매수에서 빼고(`exclude`) 줄로 다시 더하며, 결재 중 매수는 승인된 요청만 세요(`statuses`).
    걸린 몫마다 (줄 차례, 설명)을 돌려줘요."""
    from .ledger import Side
    if not any(ln.side is Side.BUY for ln in lines):
        return []
    budgets = book_budgets(conn, ledger, account_id, day, prices, exclude=frozenset(exclude), statuses=statuses)
    if not any(x.total_limit is not None or x.daily_limit is not None for x in budgets.values()):
        return []
    default = next((b for b in books(conn, account_id=account_id) if b.is_default), None)
    prices = prices or {}
    added: dict[str, int] = {}
    out = []
    for i, (ln, al) in enumerate(zip(lines, allocs), 1):
        if ln.side is not Side.BUY:
            continue
        al = al or ({default.book_id: ln.qty} if default else {})
        name = labels[i - 1] if labels else f"{i}번 줄"
        unit = ln.limit_price or prices.get(ln.symbol) or 0
        for b, q in al.items():
            x = budgets.get(b)
            if x is None:
                continue
            added[b] = added.get(b, 0) + q * unit
            if x.total_limit is not None and x.used + added[b] > x.total_limit:
                out.append((i, f"{name} {ln.symbol} 장부 {b}: 투자 합계가 장부 예산을 넘어요 (주문 후 {x.used + added[b]:,}원,"
                               f" 한도 {x.total_limit:,}원, 지침 {x.guide_id})"))
            if x.daily_limit is not None and x.bought_today + x.pending_buy + added[b] > x.daily_limit:
                out.append((i, f"{name} {ln.symbol} 장부 {b}: 오늘 매수가 장부 하루 매수 한도를 넘어요 "
                               f"(주문 후 {x.bought_today + x.pending_buy + added[b]:,}원, 한도 {x.daily_limit:,}원, 지침 {x.guide_id})"))
    return out


def check_book_budgets(conn: psycopg.Connection, ledger, account_id: str, day: dt.date, lines, allocs,
                       prices: dict[str, int] | None = None, **kw) -> list[str]:
    """결재 요청·승인 때의 장부 예산 검사 (`budget_overs`): 걸린 몫의 설명만 (없으면 빈 목록)."""
    return [why for _, why in budget_overs(conn, ledger, account_id, day, lines, allocs, prices, **kw)]


# ---------- 장부별 원장 (R-120): 계좌 원장 이벤트 + 체결 배분에서 다시 계산해요 ----------

ACCOUNTS = {   # 장부 분개에 쓰는 계정. FVOCI 넷(1120·1130·3110·3120)은 계정과목표 v2에 더할 후보(장부 보기에서만 써요)
    "1010": "증권예치금", "1020": "매도미수금", "1030": "미수배당금", "1040": "선납세금", "1100": "FVPL 금융자산", "1110": "FVPL 금융자산 평가조정",
    "1120": "FVOCI 금융자산", "1130": "FVOCI 금융자산 평가조정", "2010": "매수미지급금", "3010": "본사 자금 대체",
    "3110": "FVOCI 평가손익(기타포괄)", "3120": "이익잉여금(FVOCI 처분 대체)", "4010": "매매이익",
    "4020": "평가이익", "4030": "배당금수익", "4050": "분배금수익", "5010": "매매손실", "5020": "평가손실", "5030": "지급수수료", "5040": "세금과공과",
}


@dataclass
class BookPosition:
    qty: int = 0
    cost: int = 0
    exact: Fraction | None = None    # 원 미만까지의 취득원가 (R-32 v2), None이면 cost
    v2: Fraction = Fraction(0)       # 모든 매도에 R-32 v2를 쓴 취득원가 (원가 정정 뒤 원 미만을 계좌 원장처럼 잇는 데 씀)

    @property
    def exact_cost(self) -> Fraction:
        return Fraction(self.cost) if self.exact is None else self.exact

    def sell(self, q: int, trade_date: dt.date, v2_from: dt.date) -> int:
        """계좌 원장과 같은 매도원가 규칙(R-32): 다 팔면 장부금액 전부(R-33), v2 날부터는 평균단가를 그대로 두고
        잔여 매입금액을 절사, 그 전은 매도원가 절사(v1). 매도원가를 돌려주고 보유를 줄여요."""
        from .money import truncate_won
        left = self.qty - q
        self.v2 = self.v2 * left / self.qty if self.qty and left else Fraction(0)
        if left == 0:
            cos, exact = self.cost, Fraction(0)
        elif trade_date >= v2_from:
            # 보유가 0인 장부의 매도는 배분 정정을 미리 얹어 볼 때만 생겨요(`_check_fix`): 0으로 나누지 않고 음수 보유로
            # 남겨서, 그 검사가 '판 수량보다 적게 갖게 되는 정정'이라고 사용자 말로 거절하게 해요.
            exact = self.exact_cost * left / self.qty if self.qty else Fraction(0)
            cos = self.cost - int(exact)
        else:
            cos = truncate_won(Decimal(self.cost) * q / self.qty) if self.qty else 0
            exact = Fraction(self.cost - cos)
        self.qty, self.cost, self.exact = left, self.cost - cos, exact
        return cos


@dataclass(frozen=True)
class BookLine:
    code: str
    debit: int = 0
    credit: int = 0


@dataclass(frozen=True)
class BookEntry:
    book_id: str
    date: dt.date
    kind: str            # OPENING / EXECUTION / SETTLEMENT / COST_CORRECTION / VALUATION_REVERSAL / VALUATION
                         # / DIVIDEND_ACCRUAL / DIVIDEND / DIVIDEND_CANCEL / 입출금·조정(CASH_KINDS) / BOOK_CASH_MOVE / BOOK_COST_MOVE
    source_id: str
    symbol: str
    lines: tuple[BookLine, ...]
    event: int = -1      # 이 전표를 만든 계좌 원장 이벤트의 차례 (ledger.events 안 위치)


@dataclass(frozen=True)
class BookMove:
    """장부 하나의 종목 수량·장부금액 변동 (계좌의 position_ledger와 같은 뜻, STP-3301 장부 보기)."""
    book_id: str
    symbol: str
    date: dt.date
    kind: str            # 이벤트 유형 이름 (ExecutionEvent 등)
    qty_delta: int
    cost_delta: int
    realized: int | None
    event: int = -1


@dataclass(frozen=True)
class BookFill:
    book_id: str
    exec_id: str
    trade_date: dt.date
    symbol: str
    side: str
    qty: int
    price: int
    commission: int
    taxes: int
    cost_of_sale: int | None
    realized: int | None
    request: str | None     # 요청 키:줄, 요청 없이 낸 주문이면 None
    specified: bool
    fixed: str | None = None   # 이 체결 배분을 바꾼 승인된 배분 정정 (F0001, …)


@dataclass
class BookLedger:
    books: dict[str, Book]
    positions: dict[str, dict[str, BookPosition]]   # book_id -> symbol -> 보유
    realized: dict[str, int]
    fills: list[BookFill]
    entries: list[BookEntry]
    closes: dict[str, int]                          # 마지막 평가 종가
    last_valuation: dict[str, BookEntry] = field(default_factory=dict)   # 다음 평가 때 되돌릴 전표
    moves: list[BookMove] = field(default_factory=list)
    valued: dict[str, tuple[dt.date, dict[str, tuple[int, int, int]]]] = field(default_factory=dict)
    # 장부 -> (마지막 평가일, 종목 -> (그때 수량, 종가, 장부금액))
    fixed: dict[str, str] = field(default_factory=dict)    # 체결 ID -> 반영한 배분 정정 번호들
    dividends: dict[str, int] = field(default_factory=dict)  # 장부 -> 배당·분배금 수익 (FVOCI도 당기손익)
    lots: dict[tuple[str, str], list[tuple[dt.date, int]]] = field(default_factory=dict)
    # (장부, 종목) -> [(결제된 날, 수량 ±)]: 배당기준일의 '결제된 보유'(R-58)를 장부마다 세는 데 써요
    record_dates: dict[int, dt.date] = field(default_factory=dict)       # 권리 ID -> 배당기준일
    div_shares: dict[int, dict[str, int]] = field(default_factory=dict)  # 권리 ID -> 장부 -> 기준일 결제 보유
    div_accrued: dict[int, dict[str, int]] = field(default_factory=dict) # 권리 ID -> 장부 -> 잡은 미수배당금
    bonds: "BondBooks" = field(default_factory=lambda: BondBooks())   # 장부별 채권 원장 (R-144~R-146)
    cash_common: int = 0     # 장부를 정하지 않은 입출금·대체·조정(v1.84 전 기록)의 예수금 증감 합: 장부 미지정 예치금

    def settled(self, book_id: str, symbol: str, as_of: dt.date) -> int:
        """장부의 종목 보유 중 `as_of`까지 결제된 수량 (계좌 원장 settled_qty와 같은 셈: 매수는 결제일부터 들어오고, 매도는 결제일부터 빠져요)."""
        return sum(q for d, q in self.lots.get((book_id, symbol), ()) if d <= as_of)

    def dividend_shares(self, symbol: str, as_of: dt.date) -> dict[str, int]:
        """배당기준일에 장부마다 결제된 보유 (0인 장부는 빼요)."""
        out = {b: self.settled(b, s, as_of) for b, s in self.lots if s == symbol}
        return {b: q for b, q in out.items() if q > 0}

    def balances(self, upto: dt.date | None = None, book_id: str | None = None) -> dict[tuple[str, str], int]:
        """(장부, 계정) -> 차변 − 대변 잔액, upto까지."""
        out: dict[tuple[str, str], int] = {}
        for e in self.entries:
            if (upto and e.date > upto) or (book_id and e.book_id != book_id):
                continue
            for ln in e.lines:
                k = (e.book_id, ln.code)
                out[k] = out.get(k, 0) + ln.debit - ln.credit
        return out

    def holdings(self, book_id: str) -> dict[str, BookPosition]:
        return {s: p for s, p in self.positions.get(book_id, {}).items() if p.qty}


def _dr(code, amt):
    return BookLine(code, debit=amt)


def _cr(code, amt):
    return BookLine(code, credit=amt)


def _lines(*ls):
    return tuple(ln for ln in ls if ln.debit or ln.credit)


def book_ledger(conn: psycopg.Connection, ledger, account_id: str, *, upto: dt.date | None = None,
                extra_fixes: tuple = ()) -> BookLedger:
    """계좌 원장(`ledger`)의 이벤트를 차례로 읽어 장부별 보유·평단·실현손익·분개를 만들어요.
    기초 보유와 배분 기록이 없는 체결은 기본 장부 몫이에요. FVPL은 수수료를 비용으로, FVOCI는 매수 수수료를 원가에 넣고
    처분손익(체결금액 − 장부금액)을 기타포괄손익에서 이익잉여금으로 옮겨요(재순환 없음). 매도 수수료·거래세는 어느 장부나
    당기손익이에요. upto를 주면 그날까지의 이벤트만(기준일 보기)."""
    import dataclasses
    bks = {b.book_id: b for b in books(conn, account_id=account_id)}
    default = next((b.book_id for b in bks.values() if b.is_default), None)
    stored: dict[str, list[tuple]] = {}
    for exec_id, book_id, qty, comm, tax, td, rno, lno in conn.execute(
            "select exec_id, book_id, qty, commission, taxes, trade_date, request_no, line_no"
            " from execution_allocations where account_id = %s order by exec_id, book_id", (account_id,)):
        stored.setdefault(exec_id, []).append((book_id, qty, comm, tax, f"{td:%Y%m%d}-{rno}:{lno}" if td else None))
    waiting = {x for (x,) in conn.execute("select exec_id from unallocated_executions where account_id = %s",
                                          (account_id,))} - set(stored)
    if waiting:
        co = next(iter(bks.values())).company_id if bks else ""
        bks[UNALLOCATED] = Book(UNALLOCATED, co, account_id, "FVPL", "", "미배분 (확정 전)", False, dt.date.min)
        for x in waiting:
            stored[x] = [(UNALLOCATED, None, None, None, None)]
    fixed = _apply_fixes(stored, [*approved_fixes(conn, account_id), *extra_fixes])
    specified = {(f"{td:%Y%m%d}-{rno}:{lno}") for td, rno, lno in conn.execute(
        "select distinct trade_date, request_no, line_no from order_request_allocations a join order_requests q"
        " using (trade_date, request_no) where q.account_id = %s", (account_id,))}
    bl = BookLedger(bks, {}, {}, [], [], {}, fixed=fixed,
                    record_dates=dict(conn.execute("select action_id, record_date from corporate_actions")))
    bl.bonds.order_books = {cid: b for cid, b in conn.execute(
        "select client_id, book_id from bond_orders where account_id = %s and book_id is not null", (account_id,))
        if b in bks}
    pay: dict[str, list[tuple[str, int, bool]]] = {}  # exec_id -> [(book, net, 매수인지)]
    cash_books = dict(conn.execute("select event_seq, book_id from cash_allocations where account_id = %s",
                                   (account_id,)))
    seqs = [q for (q,) in conn.execute("select seq from ledger_events where account_id = %s order by seq",
                                       (account_id,))] if cash_books else []
    common = iter([e for e in ledger.journal if e.kind in CASH_KINDS])   # 입출금·대체·조정 이벤트 하나 = 전표 하나

    def pos(book, sym):
        return bl.positions.setdefault(book, {}).setdefault(sym, BookPosition())

    for n, ev in enumerate(ledger.events):
        je = next(common) if type(ev).__name__ in CASH_EVENTS else None
        if upto and (getattr(ev, "trade_date", None) or ev.date) > upto:
            continue
        e0, m0 = len(bl.entries), len(bl.moves)
        if je is not None:
            _book_cash(bl, je, cash_books.get(seqs[n]) if n < len(seqs) else None)
        _book_event(bl, ledger, ev, n, default, bks, stored, specified, pay, pos)
        for book, day, kind, ref, sym, lines in bond_books.apply(bl.bonds, conn, ledger, ev, bks, default):
            bl.entries.append(BookEntry(book, day, kind, ref, sym, tuple(BookLine(c, dr, cr) for c, dr, cr in lines)))
        if default:   # 단기금융 (R-164): 계좌 전표를 기본 장부에 그대로 (계약은 아직 장부를 고르지 않아요)
            for te in ledger.term_entries(n):
                bl.entries.append(BookEntry(default, te.date, te.kind, te.source_id, "",
                                            tuple(BookLine(ln.account.code, ln.debit, ln.credit) for ln in te.lines)))
        bl.entries[e0:] = [dataclasses.replace(e, event=n) for e in bl.entries[e0:]]
        bl.moves[m0:] = [dataclasses.replace(m, event=n) for m in bl.moves[m0:]]
    return bl


def _book_cash(bl: "BookLedger", je, book: str | None) -> None:
    """입출금·대체·조정(과 그 취소)의 계좌 전표 `je`를 지정된 장부의 전표로 그대로 옮겨요 (v1.84). 장부를 남기지 않은
    이벤트는 전표를 만들지 않고(계좌 공통) 그 예수금 증감만 '장부 미지정'으로 모아요: 계좌 예치금 = 장부 예치금 합 + 장부 미지정."""
    if book is None:
        bl.cash_common += sum(ln.debit - ln.credit for ln in je.lines if ln.account.code == "1010")
        return
    bl.entries.append(BookEntry(book, je.date, je.kind, je.source_id, "",
                                tuple(BookLine(ln.account.code, ln.debit, ln.credit) for ln in je.lines)))


@dataclass(frozen=True)
class BookCash:
    """계좌 예치금(1010)을 장부별로: 장부마다의 예치금, 장부를 정하지 않은 입출금·대체·조정의 몫, 계좌 원장의 예치금."""
    books: dict[str, int]
    unassigned: int
    account: int

    @property
    def ok(self) -> bool:
        return sum(self.books.values()) + self.unassigned == self.account


def book_cash(ledger, bl: "BookLedger") -> BookCash:
    """장부별 예치금 (STP-3300 장부 보기의 1010과 같은 값). 장부가 산 만큼 빠지고 판 만큼·배당만큼 늘며, v1.84부터는
    그 장부로 기록한 입출금·대체·조정이 더해져요. 합계에 '장부 미지정'을 더하면 계좌 예치금이에요."""
    per = {b: 0 for b in bl.books}
    for (b, code), amt in bl.balances().items():
        if code == "1010":
            per[b] = per.get(b, 0) + amt
    return BookCash(per, bl.cash_common, ledger.cash_balance())


def _book_event(bl, ledger, ev, n, default, bks, stored, specified, pay, pos) -> None:
    """계좌 원장 이벤트 하나를 장부에 반영해요 (book_ledger의 한 걸음)."""
    from .ledger import (
        BondExecutionEvent,
        BookCashMoveEvent,
        CostCorrectionEvent,
        DividendAccrualEvent,
        DividendCancelEvent,
        DividendPaymentEvent,
        ExecutionEvent,
        LateExecutionEvent,
        OpeningPositionEvent,
        RevaluationEvent,
        SettlementEvent,
        ShareChangeEvent,
        Side,
        book_date,
    )
    kind = type(ev).__name__
    # 채권 (R-144~R-146): 체결은 주문이 정한 장부(없으면 기본 장부) 몫이고, 이자·이표·상환·평가는 장부마다 따로 계산해요.
    if isinstance(ev, BondExecutionEvent):
        book = bond_books.book_of(bl.bonds, ev.exec_id, default)
        if book is not None:
            pay.setdefault(ev.exec_id, []).append((book, ledger.execution_result(ev.exec_id).net, ev.side is Side.BUY))
    if isinstance(ev, OpeningPositionEvent) and default:
        p = pos(default, ev.symbol)
        p.exact = p.exact_cost + ev.book_cost
        p.v2 += ev.book_cost
        p.qty += ev.qty
        p.cost += ev.book_cost
        bl.lots.setdefault((default, ev.symbol), []).append((ev.date, ev.qty))
        bl.moves.append(BookMove(default, ev.symbol, ev.date, kind, ev.qty, ev.book_cost, None))
        asset = "1120" if bks[default].purpose == "FVOCI" else "1100"
        bl.entries.append(BookEntry(default, ev.date, "OPENING", ev.symbol, ev.symbol,
                                    _lines(_dr(asset, ev.book_cost), _cr("3010", ev.book_cost))))
    elif isinstance(ev, ExecutionEvent):
        r = ledger.execution_result(ev.exec_id)
        parts = stored.get(ev.exec_id) or ([(default, ev.qty, r.commission, r.tx_tax + r.rural_tax, None)]
                                           if default else [])
        if parts and parts[0][0] == UNALLOCATED:      # 미배분 체결: 체결 전부를 한 자리에, 계좌와 같은 금액으로
            parts = [(UNALLOCATED, ev.qty, r.commission, r.tx_tax + r.rural_tax, None)]
        sell = ev.side is Side.SELL
        for book, q, comm, tax, req in parts:
            fvoci = bks[book].purpose == "FVOCI"
            asset = "1120" if fvoci else "1100"
            gross = q * ev.price
            p = pos(book, ev.symbol)
            cos = real = None
            # R-58: 매수도 매도도 결제일부터 셈해요(계좌 settled_qty와 같음). 매도를 매매일에 빼면 기준일·그 전날 판
            # 장부의 배당·무상주 몫이 다른 장부로 가요 (12/12 코어 재점검 결함 C, v1.119).
            bl.lots.setdefault((book, ev.symbol), []).append((r.settle_date or ev.trade_date, -q if sell else q))
            if not sell:
                cost = gross + (comm if fvoci else 0)
                p.exact = p.exact_cost + cost
                p.v2 += cost
                p.qty += q
                p.cost += cost
                bl.moves.append(BookMove(book, ev.symbol, ev.trade_date, kind, q, cost, None))
                net = gross + comm
                lines = _lines(_dr(asset, cost), _dr("5030", 0 if fvoci else comm), _cr("2010", net))
            else:
                if book == UNALLOCATED:     # 어느 장부의 주식인지 아직 몰라요: 계좌 매도원가로 자리만 맞춰요
                    cos = r.cost_of_sale or 0
                    p.qty, p.cost, p.exact, p.v2 = p.qty - q, p.cost - cos, p.exact_cost - cos, p.v2 - cos
                else:
                    cos = p.sell(q, ev.trade_date, ledger.sell_cost_v2_from)
                net = gross - comm - tax
                real = gross - cos
                if fvoci:
                    # 체결금액(공정가치)과 장부금액의 차이만 기타포괄손익에 잡고 곧바로 이익잉여금으로 옮겨요. 처분 수수료·
                    # 거래세는 공정가치 변동이 아니라 FVPL 장부와 같이 당기손익(5030·5040)이에요 (K-IFRS 1109 5.7.5,
                    # 1113 25: 공정가치는 거래원가를 빼지 않아요). 2026-12-05 전에는 순액으로 3110→3120에 넣었어요.
                    lines = _lines(_dr("1020", net), _dr("5030", comm), _dr("5040", tax), _cr(asset, cos),
                                   _cr("3110", max(real, 0)), _dr("3110", max(-real, 0)), _dr("3110", max(real, 0)),
                                   _cr("3110", max(-real, 0)), _cr("3120", max(real, 0)), _dr("3120", max(-real, 0)))
                else:
                    lines = _lines(_dr("1020", net), _dr("5030", comm), _dr("5040", tax), _cr(asset, cos),
                                   _cr("4010", max(real, 0)), _dr("5010", max(-real, 0)))
                bl.realized[book] = bl.realized.get(book, 0) + real
                bl.moves.append(BookMove(book, ev.symbol, ev.trade_date, kind, -q, -cos, real))
            pay.setdefault(ev.exec_id, []).append((book, net, not sell))
            # 마감 뒤에 들어온 체결(R-78)은 계좌 전표처럼 아직 열린 날(booked_on)의 '마감 후 체결' 전표예요. 마감한
            # 매매일로 장부 전표를 더 만들지 않아요(v1.79, 그 전에는 계좌 전표와 장부 전표의 날짜가 달랐어요).
            late = isinstance(ev, LateExecutionEvent)
            bl.entries.append(BookEntry(book, book_date(ev), "LATE_EXECUTION" if late else "EXECUTION",
                                        ev.exec_id, ev.symbol, lines))
            bl.fills.append(BookFill(book, ev.exec_id, ev.trade_date, ev.symbol, ev.side.value, q, ev.price, comm,
                                     tax, cos, real, req, req in specified if req else False,
                                     bl.fixed.get(ev.exec_id)))
    elif isinstance(ev, SettlementEvent):
        for book, net, side_buy in pay.get(ev.exec_id, ()):
            lines = (_lines(_dr("2010", net), _cr("1010", net)) if side_buy
                     else _lines(_dr("1010", net), _cr("1020", net)))
            bl.entries.append(BookEntry(book, ev.date, "SETTLEMENT", ev.exec_id, "", lines))
    elif isinstance(ev, CostCorrectionEvent):
        # R-32 v2 정정(cost-fix)은 계좌의 종목 하나에 대한 금액이라, 그 종목을 가진 기본 장부에, 기본 장부가
        # 없으면 가장 많이 가진 장부에 반영해요. 장부금액을 고치고 차이는 처분손익(FVOCI는 이익잉여금)으로.
        holders = [(b, x) for b, held in bl.positions.items() for sym, x in held.items()
                   if sym == ev.symbol and x.qty]
        if not holders:
            return
        book, p = max(holders, key=lambda h: (h[0] == default, h[1].qty, h[0]))
        p.cost += ev.amount
        # 계좌 원장과 같이: 정정한 장부금액이 v2 결과와 같으면 원 미만 취득원가도 v2 값으로 이어 가요(버리면 정정 뒤
        # 더 사고 일부 팔 때 다시 1원 차이가 나요). 금액이 다른 정정이면 정정한 장부금액 그대로.
        p.exact = p.v2 if math.floor(p.v2) == p.cost else None
        fvoci = bks[book].purpose == "FVOCI"
        asset, gain, loss = ("1120", "3120", "3120") if fvoci else ("1100", "4010", "5010")
        amt = ev.amount
        bl.entries.append(BookEntry(book, ev.date, "COST_CORRECTION", ev.symbol, ev.symbol,
                                    _lines(_dr(asset, max(amt, 0)), _cr(gain, max(amt, 0)),
                                           _dr(loss, max(-amt, 0)), _cr(asset, max(-amt, 0)))))
        bl.realized[book] = bl.realized.get(book, 0) + amt
        bl.moves.append(BookMove(book, ev.symbol, ev.date, kind, 0, amt, amt))
    elif isinstance(ev, RevaluationEvent):
        bl.closes = dict(ev.closes)
        _revalue_books(bl, ev.date, bl.closes)
    elif isinstance(ev, (DividendAccrualEvent, DividendPaymentEvent, DividendCancelEvent)):
        _book_dividend(bl, ledger, ev, default)
    elif isinstance(ev, ShareChangeEvent):
        _book_share_change(bl, ev, default)
    elif isinstance(ev, BookCashMoveEvent):
        # 장부 간 자금 대체 (v1.85): 보내는 장부의 예치금·투자원금이 줄고 받는 장부의 것이 늘어요. 계좌 전표는 없어요.
        ref, amt = f"BM-{ev.move_id}", ev.amount
        bl.entries.append(BookEntry(ev.from_book, ev.date, "BOOK_CASH_MOVE", ref, "",
                                    _lines(_dr("3010", amt), _cr("1010", amt))))
        bl.entries.append(BookEntry(ev.to_book, ev.date, "BOOK_CASH_MOVE", ref, "",
                                    _lines(_dr("1010", amt), _cr("3010", amt))))


def _book_share_change(bl: "BookLedger", ev, default: str | None) -> None:
    """수량만 바뀌는 권리(R-126)를 장부에 나눠요. 계좌 원장처럼 수량만 바뀌고 장부금액·전표는 그대로예요.
    분할·병합: 효력일이 시작될 때 장부마다 가진 수량의 비율로 새 수량을 나눠요(정수 배 분할이면 장부마다 꼭 그 배수).
    무상증자·주식배당: 배당처럼 기준일에 장부마다 결제된 보유의 비율로 신주를 나눠요. 끝수는 `split_by` 규칙."""
    held = {b: x.qty for b, syms in bl.positions.items() for sym, x in syms.items() if sym == ev.symbol and x.qty}
    if ev.kind == "SPLIT":
        # 효력일 뒤의 체결이 먼저 장부에 들어와 있으면(늦게 등록한 분할) 그 수량은 이미 새 주식이라 빼고 셈해요
        for m in bl.moves:
            if m.symbol == ev.symbol and m.kind in ("ExecutionEvent", "LateExecutionEvent") and m.date >= ev.effective:
                held[m.book_id] = held.get(m.book_id, 0) - m.qty_delta
        weights = {b: q for b, q in held.items() if q > 0}
        if not weights:
            return
        after = split_by(sum(weights.values()) + ev.qty_delta, weights)
        deltas = {b: after[b] - q for b, q in weights.items()}
    else:
        rec = bl.record_dates.get(ev.action_id)
        weights = (bl.dividend_shares(ev.symbol, rec) if rec else {}) or ({default: 1} if default else held)
        if not weights:
            return
        deltas = split_by(ev.qty_delta, weights)
    for book, d in sorted(deltas.items()):
        if not d:
            continue
        bl.positions.setdefault(book, {}).setdefault(ev.symbol, BookPosition()).qty += d
        bl.lots.setdefault((book, ev.symbol), []).append((ev.effective, d))
        bl.moves.append(BookMove(book, ev.symbol, ev.date, type(ev).__name__, d, 0, None))
    if ev.kind == "SPLIT" and ev.qty_delta < 0:
        _move_cost_of_emptied_books(bl, ev)


def _move_cost_of_emptied_books(bl: "BookLedger", ev) -> None:
    """병합으로 한 장부의 주식이 0주가 되면 그 장부의 장부금액을 주식이 남은 장부로 옮겨요 (R-126 v1.97, 12/11 사용자 결정).
    계좌 원장은 병합 때 수량만 바뀌고 장부금액이 그대로라, 장부에서도 금액이 사라지지 않고 주식을 따라가요. 받는 장부는
    보유 목적이 같은 장부 먼저, 그다음 그 종목을 가장 많이 가진 장부, 같으면 장부 번호가 앞선 장부예요. 계좌 전표는 없고
    장부별 원장에만 전표 한 쌍: 보내는 장부 차 투자원금(3010) / 대 금융자산, 받는 장부 차 금융자산 / 대 3010."""
    held = {b: syms[ev.symbol] for b, syms in bl.positions.items() if ev.symbol in syms and b in bl.books}
    left = {b: p for b, p in held.items() if p.qty > 0}
    if not left:
        return
    ref = f"CA-{ev.action_id}"
    for giver in sorted(b for b, p in held.items() if p.qty == 0 and p.cost > 0):
        p, purpose = held[giver], bl.books[giver].purpose
        taker = min(left, key=lambda b: (bl.books[b].purpose != purpose, -left[b].qty, b))
        q, amt = left[taker], p.cost
        if p.exact is not None or q.exact is not None:
            q.exact = q.exact_cost + p.exact_cost
        q.cost, q.v2 = q.cost + amt, q.v2 + p.v2
        p.cost, p.exact, p.v2 = 0, None, Fraction(0)
        for b, d, lines in ((giver, -amt, (_dr("3010", amt), _cr(_asset_of(bl, giver), amt))),
                            (taker, amt, (_dr(_asset_of(bl, taker), amt), _cr("3010", amt)))):
            bl.entries.append(BookEntry(b, ev.date, "BOOK_COST_MOVE", ref, ev.symbol, _lines(*lines)))
            bl.moves.append(BookMove(b, ev.symbol, ev.date, type(ev).__name__, 0, d, None))


def _asset_of(bl: "BookLedger", book_id: str) -> str:
    return "1120" if bl.books[book_id].purpose == "FVOCI" else "1100"


def _dividend_weights(bl: "BookLedger", action_id: int, symbol: str, default: str | None) -> dict[str, int]:
    """배당을 나눌 무게: 기준일에 장부마다 결제된 보유(R-58). 기준일을 모르거나 장부 보유가 없으면 기본 장부에 전부."""
    rec = bl.record_dates.get(action_id)
    w = bl.dividend_shares(symbol, rec) if rec else {}
    return w or ({default: 1} if default else {})


def _book_dividend(bl: "BookLedger", ledger, ev, default: str | None) -> None:
    """현금배당(R-57, JT-6001~6003)을 장부에 나눠요 (12/2 '6번'): 기준일에 장부마다 결제된 보유 비율로 세전 배당금을 나누고
    (끝수는 split_by), 지급 때 세전 금액·원천징수도 기준일에 잡은 비율로 나눠요. 배당·분배금은 FVOCI 장부도 당기손익
    (배당금수익 4030·분배금수익 4050)이에요. 계좌 전표와 같은 모양이라 장부 전표의 합이 계좌 전표와 같아요."""
    from .ledger import DividendAccrualEvent, DividendCancelEvent, dividend_ref
    income = ledger.income_account(ev.symbol).code
    ref = dividend_ref(ev.action_id)

    def book(b, kind, lines, amount):
        if lines:
            bl.entries.append(BookEntry(b, ev.date, kind, ref, ev.symbol, lines))
        bl.dividends[b] = bl.dividends.get(b, 0) + amount

    if isinstance(ev, DividendAccrualEvent):
        w = _dividend_weights(bl, ev.action_id, ev.symbol, default)
        if not w:
            return
        bl.div_shares[ev.action_id] = w
        bl.div_accrued[ev.action_id] = got = split_by(ev.gross, w) if ev.gross else {b: 0 for b in w}
        for b, g in got.items():
            book(b, "DIVIDEND_ACCRUAL", _lines(_dr("1030", g), _cr(income, g)), g)
    elif isinstance(ev, DividendCancelEvent):
        for b, g in bl.div_accrued.pop(ev.action_id, {}).items():
            book(b, "DIVIDEND_CANCEL", _lines(_dr(income, g), _cr("1030", g)), -g)
    else:
        w = bl.div_shares.get(ev.action_id) or _dividend_weights(bl, ev.action_id, ev.symbol, default)
        if not w:
            return
        accrued = bl.div_accrued.pop(ev.action_id, {})
        gross = split_by(ev.gross, w) if ev.gross else dict.fromkeys(w, 0)
        tax = split_by(ev.tax, w) if ev.tax else dict.fromkeys(w, 0)
        for b in w:
            g, t, a = gross[b], tax[b], accrued.get(b, 0)
            more = g - a
            book(b, "DIVIDEND", _lines(_dr("1010", g - t), _dr("1040", t), _cr("1030", a),
                                       _cr(income, max(more, 0)), _dr(income, max(-more, 0))), more)


def valuation_lines(purpose: str, diff: int) -> tuple[BookLine, ...]:
    """장부 하나의 종가 평가 분개 (R-120). FVPL은 평가조정(1110)과 당기손익(4020·5020),
    FVOCI는 평가조정(1130)과 기타포괄손익(3110). 합계 평가손익 한 줄씩(계좌 JT-4101·4102과 같은 모양)."""
    if purpose == "FVOCI":
        return _lines(_dr("1130", max(diff, 0)), _cr("3110", max(diff, 0)),
                      _dr("3110", max(-diff, 0)), _cr("1130", max(-diff, 0)))
    return _lines(_dr("1110", max(diff, 0)), _cr("4020", max(diff, 0)),
                  _dr("5020", max(-diff, 0)), _cr("1110", max(-diff, 0)))


def _revalue_books(bl: "BookLedger", day: dt.date, closes: dict[str, int]) -> None:
    """계좌 원장의 종가 평가(R-55)와 같은 방식으로 장부마다: 직전 평가 전표를 차대만 바꿔 되돌리고(평가 환입),
    오늘 종가로 (수량 × 종가 − 장부금액)의 합계를 새로 잡아요. FVOCI 장부의 처분손익은 체결 전표가
    이익잉여금으로 옮기고, 판 주식의 평가분은 이 환입으로 빠져요. 평가손익이 0이면 전표가 없어요."""
    for book_id, book in bl.books.items():
        prev = bl.last_valuation.pop(book_id, None)
        if prev is not None:
            back = tuple(BookLine(ln.code, debit=ln.credit, credit=ln.debit) for ln in prev.lines)
            bl.entries.append(BookEntry(book_id, day, "VALUATION_REVERSAL", prev.source_id, "", back))
        held = bl.holdings(book_id)
        if not held or any(s not in closes for s in held):
            continue
        diff = sum(x.qty * closes[s] - x.cost for s, x in held.items())
        bl.valued[book_id] = (day, {s: (x.qty, closes[s], x.cost) for s, x in held.items()})
        if diff:
            e = BookEntry(book_id, day, "VALUATION", day.isoformat(), "", valuation_lines(book.purpose, diff))
            bl.entries.append(e)
            bl.last_valuation[book_id] = e


# ---------- 계좌와 장부 합 대사 (R-120, 마감 점검 12/2) ----------

@dataclass(frozen=True)
class BookTie:
    """종목 하나의 계좌 보유와 장부 보유 합. 수량은 반드시 같아야 해요. 장부금액은 장부마다 평단이 달라 매도원가가 달라지면
    그만큼 차이 나요(그 차이는 장부 실현손익으로 가요). 그래서 금액은 '취득원가 보존'으로 맞춰요: 남은 장부금액 + 판 주식의
    매도원가 합이 계좌와 장부 합에서 같아야 하고, 다른 건 FVOCI 장부가 원가에 넣은 매수 수수료뿐이어야 해요."""
    symbol: str
    account_qty: int
    books_qty: int
    account_cost: int
    books_cost: int
    account_sold: int       # 계좌 매도원가 합
    books_sold: int         # 장부 매도원가 합
    fvoci_fee: int          # FVOCI 장부가 원가에 넣은 매수 수수료
    result: str

    @property
    def ok(self) -> bool:
        return self.result.startswith("일치")

    @property
    def unexplained(self) -> int:
        """취득원가 보존에서 설명되지 않는 차이 (0이어야 해요)."""
        return (self.books_cost + self.books_sold - self.fvoci_fee) - (self.account_cost + self.account_sold)


def book_tie(ledger, bl: "BookLedger") -> list[BookTie]:
    """계좌 원장(`ledger`)의 지금 보유와 장부별 원장(`bl`) 보유 합을 종목마다 맞춰 봐요 (STP-2120 장부 대사, 일 마감 점검).
    미배분 체결 자리(UNALLOC)도 합에 들어가요: 미배분은 따로 마감을 막아요."""
    from .ledger import ExecutionEvent, Side
    acct = {s: (x.qty, x.book_cost) for s, x in ledger.positions().items()}
    acct_sold: dict[str, int] = {}
    for ev in ledger.events:
        if isinstance(ev, ExecutionEvent) and ev.side is Side.SELL:
            acct_sold[ev.symbol] = acct_sold.get(ev.symbol, 0) + (ledger.execution_result(ev.exec_id).cost_of_sale or 0)
    sums: dict[str, list[int]] = {}
    for held in bl.positions.values():
        for s, x in held.items():
            t = sums.setdefault(s, [0, 0])
            t[0] += x.qty
            t[1] += x.cost
    sold: dict[str, int] = {}
    fvoci_fee: dict[str, int] = {}
    for f in bl.fills:
        if f.side == "SELL":
            sold[f.symbol] = sold.get(f.symbol, 0) + (f.cost_of_sale or 0)
        elif bl.books[f.book_id].purpose == "FVOCI":
            fvoci_fee[f.symbol] = fvoci_fee.get(f.symbol, 0) + f.commission
    out = []
    for s in sorted(set(acct) | {k for k, v in sums.items() if v[0]} | set(acct_sold) | set(sold)):   # 다 판 종목도 원가 보존을 봐요
        aq, ac = acct.get(s, (0, 0))
        bq, bc = sums.get(s, (0, 0))
        t = BookTie(s, aq, bq, ac, bc, acct_sold.get(s, 0), sold.get(s, 0), fvoci_fee.get(s, 0), "")
        if aq != bq:
            result = "수량 불일치"
        elif t.unexplained:
            result = "장부금액 차이"
        elif bc == ac:
            result = "일치"
        elif bc - ac == t.fvoci_fee:
            result = "일치 (FVOCI 수수료 원가 포함)"
        else:
            result = "일치 (장부별 평단 차이는 실현손익으로)"
        out.append(dataclasses.replace(t, result=result))
    return out


# ---------- 장부 전표 확정 저장 (R-120 v1.79, 12/5 사용자 결정 '일 마감 때 확정 저장') ----------
# 장부 전표는 계좌 원장 이벤트와 체결 배분에서 다시 계산하는 값이에요. 마감 전에는 배분 정정·미배분 확정이 그대로
# 반영되고, 일 마감 이벤트를 기록하는 트랜잭션에서 그날까지의 장부 전표를 `book_journal_entries`에 확정해요.
# 저장한 전표는 그 뒤로 다시 계산한 값과 같아야 해요: verify, 다음 마감, ERP 내보내기가 대조해요.

@dataclass(frozen=True)
class BookVoucher:
    """번호가 붙은 장부 전표: 계좌 원장 이벤트 번호 + 그 이벤트가 만든 장부 전표의 차례 (ERP 증빙번호 MSTP-<seq>-<k>)."""
    seq: int
    k: int
    entry: BookEntry
    reverses: tuple[int, int] | None = None     # 평가 환입이 되돌리는 같은 장부의 직전 평가 전표 (seq, k)

    @property
    def key(self) -> tuple[int, int]:
        return self.seq, self.k

    @property
    def content(self) -> tuple:
        """저장한 것과 다시 계산한 것을 견주는 값 (기록 시각·확정한 마감일은 빼요)."""
        e = self.entry
        return (e.book_id, e.date, e.kind, e.source_id, e.symbol, self.reverses,
                tuple((ln.code, ln.debit, ln.credit) for ln in e.lines))


def book_vouchers(conn: psycopg.Connection, ledger, account_id: str, bl: "BookLedger | None" = None) -> list[BookVoucher]:
    """장부별 원장의 분개에 번호를 붙여요. 저장(`store_book_journal`)과 ERP 내보내기(`erp._book_rows`)가 같은 번호를 써요."""
    bl = bl or book_ledger(conn, ledger, account_id)
    seqs = [q for (q,) in conn.execute("select seq from ledger_events where account_id = %s order by seq", (account_id,))]
    if len(seqs) != len(ledger.events):
        raise AllocationError(f"계좌 {account_id}의 원장 이벤트 수가 DB와 달라요. verify로 확인해 주세요.")
    k_of: dict[int, int] = {}
    last_val: dict[str, tuple[int, int]] = {}
    adjusted: dict[str, tuple[int, int]] = {}
    out = []
    for e in bl.entries:
        seq = seqs[e.event]
        k = k_of[seq] = k_of.get(seq, 0) + 1
        rev = last_val.get(e.book_id) if e.kind == "VALUATION_REVERSAL" else None
        if e.kind == "VALUATION":
            last_val[e.book_id] = (seq, k)
        elif e.kind == "ADJUSTMENT":            # 조정 취소는 같은 장부의 그 조정 전표를 되돌려요 (v1.84)
            adjusted[e.source_id] = (seq, k)
        elif e.kind == "ADJUSTMENT_CANCEL":
            rev = adjusted.get(e.source_id)
        out.append(BookVoucher(seq, k, e, rev))
    return out


def stored_book_journal(conn: psycopg.Connection, account_id: str) -> dict[tuple[int, int], tuple]:
    """확정 저장한 장부 전표: (이벤트 번호, 차례) -> BookVoucher.content와 같은 모양."""
    lines: dict[tuple[int, int], list[tuple]] = {}
    for seq, k, code, dr, cr in conn.execute(
            "select event_seq, entry_no, account_code, debit, credit from book_journal_lines where account_id = %s"
            " order by event_seq, entry_no, line_no", (account_id,)):
        lines.setdefault((seq, k), []).append((code, dr, cr))
    return {(seq, k): (book, date, kind, src, sym, (rs, rn) if rs is not None else None, tuple(lines.get((seq, k), ())))
            for seq, k, book, date, kind, src, sym, rs, rn in conn.execute(
                "select event_seq, entry_no, book_id, entry_date, kind, source_id, symbol, reverses_seq, reverses_no"
                " from book_journal_entries where account_id = %s", (account_id,))}


def book_journal_drift(conn: psycopg.Connection, ledger, account_id: str,
                       vouchers: list[BookVoucher] | None = None, stored: dict | None = None) -> list[str]:
    """저장한 장부 전표 가운데 지금 다시 계산한 값과 다른 것의 증빙번호 (없어야 해요). 저장했는데 다시 계산하면
    나오지 않는 전표도 여기에 들어가요. 저장한 전표가 없는 계좌는 원장을 다시 계산하지 않아요."""
    stored = stored_book_journal(conn, account_id) if stored is None else stored
    if not stored:
        return []
    now = {v.key: v.content for v in (book_vouchers(conn, ledger, account_id) if vouchers is None else vouchers)}
    return [f"MSTP-{seq}-{k}" for (seq, k), was in sorted(stored.items()) if now.get((seq, k)) != was]


def store_book_journal(conn: psycopg.Connection, ledger, account_id: str, day: dt.date) -> int:
    """일 마감(`day`) 때 그날까지의 장부 전표 가운데 아직 저장하지 않은 것을 확정해요(원장이 마감 이벤트를 기록하는
    트랜잭션 안에서). 장부 배분 계좌(기본 장부 말고 장부가 있는 계좌)만이에요. 이 기능 전에 마감한 날의 전표도 이때 함께
    저장돼요(확정한 마감일은 `day`). 저장한 전표가 다시 계산한 값과 다르면 아무것도 저장하지 않고 AllocationError.
    돌려주는 값: 새로 저장한 전표 수."""
    stored = stored_book_journal(conn, account_id)
    if not stored and not _has_books(conn, account_id):
        return 0
    vouchers = book_vouchers(conn, ledger, account_id)
    drift = book_journal_drift(conn, ledger, account_id, vouchers, stored)
    if drift:
        raise AllocationError(f"확정 저장한 장부 전표가 다시 계산한 값과 달라요: {', '.join(drift[:5])}")
    new = [v for v in vouchers if v.key not in stored and v.entry.date <= day]
    if any(v.entry.book_id == UNALLOCATED for v in new):
        raise AllocationError("미배분 체결이 있어 장부 전표를 확정할 수 없어요.")
    with conn.cursor() as cur:
        cur.executemany(
            "insert into book_journal_entries (account_id, event_seq, entry_no, book_id, entry_date, kind, source_id,"
            " symbol, reverses_seq, reverses_no, closed_on) values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            [(account_id, v.seq, v.k, v.entry.book_id, v.entry.date, v.entry.kind, v.entry.source_id, v.entry.symbol,
              *(v.reverses or (None, None)), day) for v in new])
        cur.executemany(
            "insert into book_journal_lines (account_id, event_seq, entry_no, line_no, account_code, debit, credit)"
            " values (%s, %s, %s, %s, %s, %s, %s)",
            [(account_id, v.seq, v.k, i, ln.code, ln.debit, ln.credit)
             for v in new for i, ln in enumerate(v.entry.lines, 1)])
    return len(new)


def book_journal_stored_through(conn: psycopg.Connection, account_id: str) -> dt.date | None:
    """장부 전표를 확정 저장한 마지막 마감일 (없으면 None)."""
    return conn.execute("select max(closed_on) from book_journal_entries where account_id = %s",
                        (account_id,)).fetchone()[0]


def close_blocker(conn: psycopg.Connection, ledger, account_id: str, day: dt.date) -> str | None:
    """배분 계좌의 일 마감 조건 (R-120, 12/2): 그날까지 미배분 체결 0건(UNALLOCATED), 결정하지 않은 배분 정정 0건
    (FIX_PENDING), 결정하지 않은 장부 간 자금 대체 0건(MOVE_PENDING, v1.87), 계좌 보유 = 장부 보유 합(BOOK_TIE), 앞서 확정 저장한 장부 전표 = 다시 계산한 값(BOOK_JOURNAL, v1.79).
    마감은 그날 기준가 바로 뒤에만 하므로(NAV_NOT_LAST) 지금 원장이 곧 그날의 원장이에요."""
    if unallocated(conn, account_id, upto=day):
        return "UNALLOCATED"
    if fixes(conn, account_id, status="PENDING", upto=day):
        return "FIX_PENDING"
    from .cash import book_move_requests
    if book_move_requests(conn, account_id, status="PENDING", upto=day):
        return "MOVE_PENDING"
    stored = stored_book_journal(conn, account_id)
    if not stored and not uses_allocation(conn, account_id):
        return None
    bl = book_ledger(conn, ledger, account_id)
    if uses_allocation(conn, account_id) and (any(not t.ok for t in book_tie(ledger, bl))
                                              or not book_cash(ledger, bl).ok):
        return "BOOK_TIE"
    if stored and book_journal_drift(conn, ledger, account_id, book_vouchers(conn, ledger, account_id, bl), stored):
        return "BOOK_JOURNAL"
    return None


# ---------- 배분 정정 (R-120, 12/2 사용자 '4번') ----------
# 체결 하나의 장부 몫을 다른 장부로 옮겨요(되돌리고 다시 배분). 마감 전에만, 사유와 함께 요청하고 요청한 사람이 아닌
# 승인 권한자가 승인해야 장부별 원장에 반영돼요. FVOCI 장부로는 옮기지 못해요(취득 때 지정, 체결 뒤 고르면 사전배분 통제를
# 비켜 가요). 체결 배분 행은 그대로이고 승인된 정정이 그 위에 얹혀요. 수수료·세금은 바뀐 수량 비율로 다시 나눠요.

FIX_STATUSES = {"PENDING": "요청", "APPROVED": "승인", "REJECTED": "반려"}


@dataclass(frozen=True)
class Fix:
    fix_date: dt.date
    fix_no: int
    account_id: str
    exec_id: str
    trade_date: dt.date
    from_book: str
    to_book: str
    qty: int
    reason: str
    requested_by: str
    status: str
    decided_by: str | None = None
    decision_reason: str | None = None

    @property
    def label(self) -> str:
        """화면 번호: 요청일과 따로 보이는 F + 4자리 (요청일마다 1부터)."""
        return f"F{self.fix_no:04d}"


_FIX_COLS = ("fix_date, fix_no, account_id, exec_id, trade_date, from_book, to_book, qty, reason, requested_by, status,"
             " decided_by, decision_reason")


def fixes(conn: psycopg.Connection, account_id: str, *, status: str | None = None,
          upto: dt.date | None = None) -> list[Fix]:
    """계좌의 배분 정정, 요청 순서대로. upto는 체결일 기준."""
    if not conn.execute("select to_regclass('allocation_fixes_v') is not null").fetchone()[0]:
        return []
    return [Fix(*r) for r in conn.execute(
        f"select {_FIX_COLS} from allocation_fixes_v where account_id = %s and (%s::text is null or status = %s)"
        " and (%s::date is null or trade_date <= %s) order by requested_at, fix_date, fix_no",
        (account_id, status, status, upto, upto))]


def approved_fixes(conn: psycopg.Connection, account_id: str) -> list[tuple]:
    """장부별 원장에 얹을 승인된 정정: (체결 ID, 빼는 장부, 받는 장부, 수량, 번호), 승인 순서대로."""
    if not conn.execute("select to_regclass('allocation_fixes_v') is not null").fetchone()[0]:
        return []
    return [(x, f, t, q, f"F{n:04d}") for x, f, t, q, n in conn.execute(
        "select exec_id, from_book, to_book, qty, fix_no from allocation_fixes_v where account_id = %s"
        " and status = 'APPROVED' order by decided_at, fix_date, fix_no", (account_id,))]


def _apply_fixes(stored: dict[str, list[tuple]], moves: list[tuple]) -> dict[str, str]:
    """체결 배분(`stored`: 체결 ID -> [(장부, 수량, 수수료, 세금, 요청 줄)])에 정정을 얹어요. 고친 체결 -> 정정 번호들."""
    by_exec: dict[str, list[tuple]] = {}
    for x, f, t, q, label in moves:
        by_exec.setdefault(x, []).append((f, t, q, label))
    out = {}
    for x, ms in by_exec.items():
        parts = stored.get(x)
        if not parts or parts[0][0] == UNALLOCATED:
            continue
        qty = {b: q for b, q, *_ in parts}
        req = {b: r for b, _, _, _, r in parts}
        comm, tax = sum(p[2] for p in parts), sum(p[3] for p in parts)
        for f, t, q, _ in ms:
            qty[f] = qty.get(f, 0) - q
            qty[t] = qty.get(t, 0) + q
        if any(v < 0 for v in qty.values()):
            raise AllocationError(f"{x}의 장부 몫보다 많이 옮기는 정정이에요.")
        left = {b: q for b, q in qty.items() if q}
        fees, taxes = split_by(comm, left), split_by(tax, left)
        stored[x] = [(b, q, fees[b], taxes[b], req.get(b)) for b, q in sorted(left.items())]
        out[x] = ", ".join(label for *_, label in ms)
    return out


def _execution(ledger, exec_id: str):
    from .ledger import ExecutionEvent
    ev = next((e for e in ledger.events if isinstance(e, ExecutionEvent) and e.exec_id == exec_id), None)
    if ev is None:
        raise AllocationError(f"원장에 없는 체결이에요: {exec_id}")
    return ev


def _check_fix(conn: psycopg.Connection, ledger, account_id: str, exec_id: str, from_book: str, to_book: str,
               qty: int, *, skip: tuple | None = None):
    """정정 하나를 지금 원장에 얹을 수 있는지 (요청할 때와 승인할 때 둘 다). 체결 이벤트를 돌려줘요."""
    if not uses_allocation(conn, account_id):
        raise AllocationError("배분 여부 N 계좌는 모든 체결이 기본 장부 몫이라 정정할 장부가 없어요.")
    ev = _execution(ledger, exec_id)
    if any(u.exec_id == exec_id for u in unallocated(conn, account_id)):
        raise AllocationError(f"{exec_id}는 아직 미배분 체결이에요. 규칙대로 확정한 뒤에 정정해요.")
    from .ledger import book_date
    booked = book_date(ev)      # 마감 후 체결(R-78)은 전표가 잡힌 열린 날 기준: 그날 마감 전에는 정정할 수 있어요
    if ledger.is_closed(booked) or conn.execute(
            "select 1 from day_closes where account_id = %s and date >= %s", (account_id, booked)).fetchone():
        raise AllocationError(f"{booked}은(는) 이미 마감했어요. 배분 정정은 그날 마감 전에만 해요.")
    if qty <= 0:
        raise AllocationError("옮길 수량은 1주 이상이에요.")
    mine = {b.book_id: b for b in books(conn, account_id=account_id)}
    for b in (from_book, to_book):
        if b not in mine:
            raise AllocationError(f"{account_id} 계좌의 장부가 아니에요: {b}")
    if from_book == to_book:
        raise AllocationError("빼는 장부와 받는 장부가 같아요.")
    if mine[to_book].purpose == "FVOCI":
        raise AllocationError(f"{to_book}({mine[to_book].name})은 FVOCI 장부예요. FVOCI는 취득 때 지정해야 해서 "
                              "체결 뒤 정정으로는 옮기지 못해요.")
    bl = book_ledger(conn, ledger, account_id)
    have = sum(f.qty for f in bl.fills if f.exec_id == exec_id and f.book_id == from_book)
    waiting = sum(f.qty for f in fixes(conn, account_id, status="PENDING")
                  if f.exec_id == exec_id and f.from_book == from_book and (f.fix_date, f.fix_no) != skip)
    if qty > have - waiting:
        more = f" (승인을 기다리는 정정 {waiting:,}주 제외)" if waiting else ""
        raise AllocationError(f"{from_book}이 이 체결에서 받은 몫은 {have:,}주예요{more}. {qty:,}주를 옮길 수 없어요.")
    after = book_ledger(conn, ledger, account_id, extra_fixes=((exec_id, from_book, to_book, qty, "정정"),))
    running: dict[tuple[str, str], int] = {}
    for m in after.moves:
        k = (m.book_id, m.symbol)
        running[k] = running.get(k, 0) + m.qty_delta
        if running[k] < 0:
            raise AllocationError(f"정정하면 {m.book_id}의 {m.symbol} 보유가 {m.date}에 {running[k]:,}주가 돼요. "
                                  "그 장부가 판 수량보다 적게 갖게 되는 정정은 할 수 없어요.")
    return ev


def request_fix(conn: psycopg.Connection, ledger, account_id: str, exec_id: str, from_book: str, to_book: str,
                qty: int, reason: str, today: dt.date) -> Fix:
    """배분 정정 요청. 주문 작성이나 승인 권한이 있는 사람이 사유와 함께. 승인 전에는 장부가 바뀌지 않고 그날 마감이 막혀요."""
    from . import approval
    user = approval.actor()
    if not (reason or "").strip():
        raise AllocationError("정정 사유를 적어 주세요.")
    with conn.transaction():
        try:
            approval.require(conn, user, "ORDER_WRITE", account_id, today)
        except approval.ApprovalError:
            approval.require(conn, user, "ORDER_APPROVE", account_id, today)
        conn.execute("select pg_advisory_xact_lock(hashtext('ministp.fix_no'))")
        ev = _check_fix(conn, ledger, account_id, exec_id, from_book, to_book, qty)
        no = conn.execute("select coalesce(max(fix_no), 0) + 1 from allocation_fixes where fix_date = %s",
                          (today,)).fetchone()[0]
        conn.execute("insert into allocation_fixes (fix_date, fix_no, account_id, exec_id, trade_date, from_book, to_book,"
                     " qty, reason, requested_by) values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                     (today, no, account_id, exec_id, ev.trade_date, from_book, to_book, qty, reason.strip(), user))
        audit.record(conn, "FIX_REQUEST", account_id=account_id, target=f"{today:%Y%m%d}-F{no:04d}",
                     detail={"exec_id": exec_id, "from": from_book, "to": to_book, "qty": qty, "reason": reason.strip()})
    return Fix(today, no, account_id, exec_id, ev.trade_date, from_book, to_book, qty, reason.strip(), user, "PENDING")


def decide_fix(conn: psycopg.Connection, ledger, account_id: str, fix_date: dt.date, fix_no: int, approve: bool,
               reason: str | None, today: dt.date) -> Fix:
    """배분 정정 승인·반려. 승인 권한자만, 승인은 요청한 사람이 아닌 사람만(DB 트리거도 막아요). 승인하면 그 순간부터
    장부별 원장(보유·평단·분개·ERP 장부 전표)이 정정대로 다시 계산돼요. 반려는 사유가 필요해요."""
    from . import approval
    user = approval.actor()
    reason = (reason or "").strip() or None
    if not approve and not reason:
        raise AllocationError("반려 사유를 적어 주세요.")
    with conn.transaction():
        approval.require(conn, user, "ORDER_APPROVE", account_id, today)
        f = next((x for x in fixes(conn, account_id) if (x.fix_date, x.fix_no) == (fix_date, fix_no)), None)
        if f is None:
            raise AllocationError(f"{account_id} 계좌에 {fix_date} F{fix_no:04d} 배분 정정이 없어요.")
        if f.status != "PENDING":
            raise AllocationError(f"{f.label}는 이미 {FIX_STATUSES[f.status]}됐어요.")
        if approve:
            if user == f.requested_by:
                raise AllocationError("배분 정정은 요청한 사람이 아닌 승인 권한자가 승인해요.")
            _check_fix(conn, ledger, account_id, f.exec_id, f.from_book, f.to_book, f.qty, skip=(fix_date, fix_no))
        decision = "APPROVED" if approve else "REJECTED"
        conn.execute("insert into allocation_fix_decisions (fix_date, fix_no, decision, decided_by, reason)"
                     " values (%s, %s, %s, %s, %s)", (fix_date, fix_no, decision, user, reason))
        audit.record(conn, "FIX_APPROVE" if approve else "FIX_REJECT", account_id=account_id,
                     target=f"{fix_date:%Y%m%d}-{f.label}",
                     detail={"exec_id": f.exec_id, "from": f.from_book, "to": f.to_book, "qty": f.qty, "reason": reason})
    import dataclasses
    return dataclasses.replace(f, status=decision, decided_by=user, decision_reason=reason)
