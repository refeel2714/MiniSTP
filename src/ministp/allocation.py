"""배분 장부와 주문 줄 배분 (스펙 R-120, ERD v2.24, 12/1 사용자 결정).

- 장부(book) = 법인 × 보유 목적(FVPL·FVOCI) × 자금 출처·사업부. 주문·체결·증권사 대사는 계좌 단위로 그대로 하고,
  보유·평단·분개·전표를 장부 단위로 나누려고 둬요(체결 배분과 장부별 원장은 다음 단계).
- 장부는 한 법인 소속이고 그 법인 명의 계좌 하나로 거래해요. 다른 법인 몫은 그 법인 계좌로 주문 전에 나눠요(그룹 바스켓, 뒤 단계).
- 계좌마다 기본 장부(FVPL)가 하나 있어서, 장부 배분 없이 낸 요청은 지금처럼 기본 장부 몫이에요.
- 장부 배분은 요청 줄마다 장부별 수량이고 합계가 줄 수량과 같아야 결재를 올릴 수 있어요. 결재 요청 뒤에는 바꾸지 못해요
  (체결 뒤 몰아주기 금지, DB 트리거).
- 보유 목적은 장부를 만들 때 정하고 바꾸지 않아요(FVOCI 최초 지정은 취소 불가). 장부는 지우거나 고치지 않아요.
- 배분 비율표(장부별 %, 합계 100)를 계좌 기본으로 두면, 장부를 정하지 않은 매수 줄이 결재 요청 때 그 비율로 나뉘어
  수량이 고정돼요. 줄마다 장부를 고르면 그 줄은 비율표 대신 고른 대로예요. 비율표도 고치지 않고 새로 만들어요.
"""
import datetime as dt
import re
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction

import psycopg

from . import audit
from .ops import OpsError

PURPOSES = {"FVPL": "당기손익-공정가치", "FVOCI": "기타포괄손익-공정가치"}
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
    known = {code: in_use for code, _, _, in_use in conn.execute(
        "select code, name, description, in_use from common_codes where group_id = 'FUND_SOURCE'").fetchall()}
    if not known.get(fund_source):
        why = "사용 안 함으로 꺼져 있어요" if fund_source in known else "공통코드에 없어요"
        raise AllocationError(f"자금 출처·사업부 {fund_source}가 {why}. 코드 관리(STP-4600)의 FUND_SOURCE 그룹에서"
                              f" 먼저 더하거나 켜 주세요 (명령: code add FUND_SOURCE {fund_source} 이름).")
    if book_id is not None and not BOOK_ID_RE.match(book_id):
        raise AllocationError(f"장부 ID는 B와 숫자 4자리예요 (예: B0002). 받은 값: {book_id}")
    acct = conn.execute("select company_id from trading_accounts where account_id = %s", (account_id,)).fetchone()
    if acct is None:
        raise AllocationError(f"등록되지 않은 계좌예요: {account_id}")
    if not uses_allocation(conn, account_id):
        raise AllocationError(f"계좌 {account_id}의 배분 여부가 N이에요. 계좌 관리(STP-4400)에서 Y로 바꾼 뒤 장부를 더해요"
                              f" (명령: account allocation {account_id} Y --reason 사유).")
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


def pending_sells(conn: psycopg.Connection, account_id: str) -> dict[tuple[str, str], int]:
    """(장부, 종목)마다 결재 중이거나 승인된(아직 나가지 않은) 매도 요청 수량."""
    pending: dict[tuple[str, str], int] = {}
    for book, sym, q in conn.execute(
            "select v.book_id, l.symbol, v.qty from order_line_books_v v"
            " join order_request_lines l using (trade_date, request_no, line_no)"
            " join order_requests_v q using (trade_date, request_no)"
            " where q.account_id = %s and l.side = 'SELL' and q.status in ('PENDING', 'APPROVED')", (account_id,)):
        pending[(book, sym)] = pending.get((book, sym), 0) + q
    return pending


def book_sellable(conn: psycopg.Connection, ledger, account_id: str) -> dict[tuple[str, str], int]:
    """(장부, 종목)마다 팔 수 있는 수량 = 장부 보유 − 결재 중인 매도 (장부 간 공매도 막기, 바스켓 매도에 써요)."""
    bl = book_ledger(conn, ledger, account_id)
    pending = pending_sells(conn, account_id)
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


def resolve_sells(conn: psycopg.Connection, ledger, account_id: str, lines, allocations) -> list:
    """매도 줄의 장부를 정해요. 장부 배분이 없으면 그 종목을 가진 장부가 하나일 때 그 장부로, 둘 이상이면 장부 배분을 받아요.
    장부 배분이 있으면 장부마다 (보유 - 아직 나가지 않은 매도 요청) 안에서만 (장부 간 공매도 막기)."""
    from .ledger import Side
    allocs = list(allocations) if allocations is not None else [None] * len(lines)
    if not any(ln.side is Side.SELL for ln in lines):
        return allocs
    bl = book_ledger(conn, ledger, account_id)
    pending = pending_sells(conn, account_id)
    used: dict[tuple[str, str], int] = {}
    for i, (ln, al) in enumerate(zip(lines, allocs), 1):
        if ln.side is not Side.SELL:
            continue
        holders = {b: p.qty for b in bl.books if (p := bl.positions.get(b, {}).get(ln.symbol)) and p.qty > 0}
        if al is None:
            if len(holders) > 1:
                raise AllocationError(f"{i}번 줄 {ln.symbol} 매도: 이 종목을 가진 장부가 {len(holders)}개예요 "
                                      f"({', '.join(sorted(holders))}). 어느 장부에서 팔지 배분을 적어 주세요.")
            if len(holders) == 1:
                allocs[i - 1] = {next(iter(holders)): ln.qty}
            continue              # 한 장부 몫이 모자라면 주문 검증이 매도가능수량에서 걸러요
        for b, q in al.items():
            free = holders.get(b, 0) - pending.get((b, ln.symbol), 0) - used.get((b, ln.symbol), 0)
            if q > free:
                raise AllocationError(f"{i}번 줄 {ln.symbol} 매도: 장부 {b}에서 팔 수 있는 수량은 {max(free, 0):,}주예요 "
                                      f"(보유 {holders.get(b, 0):,}주, 결재 중인 매도 {pending.get((b, ln.symbol), 0):,}주).")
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


def rule_split(conn: psycopg.Connection, ledger, account_id: str, u: "Unallocated", bl=None) -> tuple[dict[str, int], str]:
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
    held = {b: ps[u.symbol].qty for b, ps in bl.positions.items()
            if b in mine and u.symbol in ps and ps[u.symbol].qty > 0}
    fvpl = {b: q for b, q in held.items() if mine[b].purpose != "FVOCI"}
    fvoci = {b: q for b, q in held.items() if mine[b].purpose == "FVOCI"}
    if u.qty > sum(held.values()):
        raise AllocationError(f"장부들이 가진 {u.symbol}이 {sum(held.values()):,}주라 매도 {u.qty:,}주를 나눌 수 없어요.")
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
        if conn.execute("select 1 from day_closes where account_id = %s and date >= %s",
                        (account_id, u.trade_date)).fetchone():
            raise AllocationError(f"{u.trade_date}은(는) 이미 마감했어요. 미배분 체결은 마감 전에 확정해요.")
        alloc, basis = rule_split(conn, ledger, account_id, u)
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


# ---------- 장부별 원장 (R-120): 계좌 원장 이벤트 + 체결 배분에서 다시 계산해요 ----------

ACCOUNTS = {   # 장부 분개에 쓰는 계정. FVOCI 넷(1120·1130·3110·3120)은 계정과목표 v2에 더할 후보(장부 보기에서만 써요)
    "1010": "증권예치금", "1020": "매도미수금", "1100": "FVPL 금융자산", "1110": "FVPL 금융자산 평가조정",
    "1120": "FVOCI 금융자산", "1130": "FVOCI 금융자산 평가조정", "2010": "매수미지급금", "3010": "본사 자금 대체",
    "3110": "FVOCI 평가손익(기타포괄)", "3120": "이익잉여금(FVOCI 처분 대체)", "4010": "매매이익",
    "4020": "평가이익", "5010": "매매손실", "5020": "평가손실", "5030": "지급수수료", "5040": "세금과공과",
}


@dataclass
class BookPosition:
    qty: int = 0
    cost: int = 0
    exact: Fraction | None = None    # 원 미만까지의 취득원가 (R-32 v2), None이면 cost

    @property
    def exact_cost(self) -> Fraction:
        return Fraction(self.cost) if self.exact is None else self.exact

    def sell(self, q: int, trade_date: dt.date, v2_from: dt.date) -> int:
        """계좌 원장과 같은 매도원가 규칙(R-32): 다 팔면 장부금액 전부(R-33), v2 날부터는 평균단가를 그대로 두고
        잔여 매입금액을 절사, 그 전은 매도원가 절사(v1). 매도원가를 돌려주고 보유를 줄여요."""
        from .money import truncate_won
        left = self.qty - q
        if left == 0:
            cos, exact = self.cost, Fraction(0)
        elif trade_date >= v2_from:
            exact = self.exact_cost * left / self.qty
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


def book_ledger(conn: psycopg.Connection, ledger, account_id: str, *, upto: dt.date | None = None) -> BookLedger:
    """계좌 원장(`ledger`)의 이벤트를 차례로 읽어 장부별 보유·평단·실현손익·분개를 만들어요.
    기초 보유와 배분 기록이 없는 체결은 기본 장부 몫이에요. FVPL은 수수료를 비용으로, FVOCI는 원가에 넣고
    처분손익을 기타포괄손익에서 이익잉여금으로 옮겨요(재순환 없음). upto를 주면 그날까지의 이벤트만(기준일 보기)."""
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
    specified = {(f"{td:%Y%m%d}-{rno}:{lno}") for td, rno, lno in conn.execute(
        "select distinct trade_date, request_no, line_no from order_request_allocations a join order_requests q"
        " using (trade_date, request_no) where q.account_id = %s", (account_id,))}
    bl = BookLedger(bks, {}, {}, [], [], {})
    pay: dict[str, list[tuple[str, int, bool]]] = {}  # exec_id -> [(book, net, 매수인지)]

    def pos(book, sym):
        return bl.positions.setdefault(book, {}).setdefault(sym, BookPosition())

    for n, ev in enumerate(ledger.events):
        if upto and (getattr(ev, "trade_date", None) or ev.date) > upto:
            continue
        e0, m0 = len(bl.entries), len(bl.moves)
        _book_event(bl, ledger, ev, n, default, bks, stored, specified, pay, pos)
        bl.entries[e0:] = [dataclasses.replace(e, event=n) for e in bl.entries[e0:]]
        bl.moves[m0:] = [dataclasses.replace(m, event=n) for m in bl.moves[m0:]]
    return bl


def _book_event(bl, ledger, ev, n, default, bks, stored, specified, pay, pos) -> None:
    """계좌 원장 이벤트 하나를 장부에 반영해요 (book_ledger의 한 걸음)."""
    from .ledger import (
        CostCorrectionEvent,
        ExecutionEvent,
        OpeningPositionEvent,
        RevaluationEvent,
        SettlementEvent,
        Side,
    )
    kind = type(ev).__name__
    if isinstance(ev, OpeningPositionEvent) and default:
        p = pos(default, ev.symbol)
        p.exact = p.exact_cost + ev.book_cost
        p.qty += ev.qty
        p.cost += ev.book_cost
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
            if not sell:
                cost = gross + (comm if fvoci else 0)
                p.exact = p.exact_cost + cost
                p.qty += q
                p.cost += cost
                bl.moves.append(BookMove(book, ev.symbol, ev.trade_date, kind, q, cost, None))
                net = gross + comm
                lines = _lines(_dr(asset, cost), _dr("5030", 0 if fvoci else comm), _cr("2010", net))
            else:
                if book == UNALLOCATED:     # 어느 장부의 주식인지 아직 몰라요: 계좌 매도원가로 자리만 맞춰요
                    cos = r.cost_of_sale or 0
                    p.qty, p.cost, p.exact = p.qty - q, p.cost - cos, p.exact_cost - cos
                else:
                    cos = p.sell(q, ev.trade_date, ledger.sell_cost_v2_from)
                net = gross - comm - tax
                if fvoci:   # 처분 대가(순액)와 장부금액의 차이는 기타포괄손익, 곧바로 이익잉여금으로
                    real = net - cos
                    lines = _lines(_dr("1020", net), _cr(asset, cos), _cr("3110", max(real, 0)),
                                   _dr("3110", max(-real, 0)), _dr("3110", max(real, 0)),
                                   _cr("3110", max(-real, 0)), _cr("3120", max(real, 0)), _dr("3120", max(-real, 0)))
                else:
                    real = gross - cos
                    lines = _lines(_dr("1020", net), _dr("5030", comm), _dr("5040", tax), _cr(asset, cos),
                                   _cr("4010", max(real, 0)), _dr("5010", max(-real, 0)))
                bl.realized[book] = bl.realized.get(book, 0) + real
                bl.moves.append(BookMove(book, ev.symbol, ev.trade_date, kind, -q, -cos, real))
            pay.setdefault(ev.exec_id, []).append((book, net, not sell))
            bl.entries.append(BookEntry(book, ev.trade_date, "EXECUTION", ev.exec_id, ev.symbol, lines))
            bl.fills.append(BookFill(book, ev.exec_id, ev.trade_date, ev.symbol, ev.side.value, q, ev.price, comm,
                                     tax, cos, real, req, req in specified if req else False))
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
        p.exact = None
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


def valuation_lines(purpose: str, diff: int) -> tuple[BookLine, ...]:
    """장부 하나의 종가 평가 분개 (R-120). FVPL은 평가조정(1110)과 당기손익(4020·5020),
    FVOCI는 평가조정(1130)과 기타포괄손익(3110). 합계 평가손익 한 줄씩(계좌 JT-09·10과 같은 모양)."""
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
