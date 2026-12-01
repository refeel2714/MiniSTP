"""배분 장부와 주문 줄 배분 (스펙 R-120, ERD v2.24, 12/1 사용자 결정).

- 장부(book) = 법인 × 보유 목적(FVPL·FVOCI) × 자금 출처·사업부. 주문·체결·증권사 대사는 계좌 단위로 그대로 하고,
  보유·평단·분개·전표를 장부 단위로 나누려고 둬요(체결 배분과 장부별 원장은 다음 단계).
- 장부는 한 법인 소속이고 그 법인 명의 계좌 하나로 거래해요. 다른 법인 몫은 그 법인 계좌로 주문 전에 나눠요(그룹 바스켓, 뒤 단계).
- 계좌마다 기본 장부(FVPL)가 하나 있어서, 장부 배분 없이 낸 요청은 지금처럼 기본 장부 몫이에요.
- 장부 배분은 요청 줄마다 장부별 수량이고 합계가 줄 수량과 같아야 결재를 올릴 수 있어요. 결재 요청 뒤에는 바꾸지 못해요
  (체결 뒤 몰아주기 금지, DB 트리거).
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
    for i, (ln, alloc) in enumerate(zip(lines, allocations), 1):
        if not alloc:
            continue
        other = [b for b in alloc if b not in mine]
        if other:
            raise AllocationError(f"{i}번 줄: 계좌 {account_id}의 장부가 아니에요: {', '.join(other)}")
        total = sum(alloc.values())
        if total != ln.qty:
            raise AllocationError(f"{i}번 줄 {ln.symbol}: 배분 합계 {total:,}주가 주문 수량 {ln.qty:,}주와 달라요.")


def resolve_sells(conn: psycopg.Connection, ledger, account_id: str, lines, allocations) -> list:
    """매도 줄의 장부를 정해요. 장부 배분이 없으면 그 종목을 가진 장부가 하나일 때 그 장부로, 둘 이상이면 장부 배분을 받아요.
    장부 배분이 있으면 장부마다 (보유 - 아직 나가지 않은 매도 요청) 안에서만 (장부 간 공매도 막기)."""
    from .ledger import Side
    allocs = list(allocations) if allocations is not None else [None] * len(lines)
    if not any(ln.side is Side.SELL for ln in lines):
        return allocs
    bl = book_ledger(conn, ledger, account_id)
    pending: dict[tuple[str, str], int] = {}
    for book, sym, q in conn.execute(
            "select v.book_id, l.symbol, v.qty from order_line_books_v v"
            " join order_request_lines l using (trade_date, request_no, line_no)"
            " join order_requests_v q using (trade_date, request_no)"
            " where q.account_id = %s and l.side = 'SELL' and q.status in ('PENDING', 'APPROVED')", (account_id,)):
        pending[(book, sym)] = pending.get((book, sym), 0) + q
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
                       alloc: dict[str, int] | None) -> None:
    for book_id, qty in (alloc or {}).items():
        conn.execute("insert into order_request_allocations (trade_date, request_no, line_no, book_id, qty)"
                     " values (%s, %s, %s, %s, %s)", (trade_date, request_no, line_no, book_id, qty))


def line_books(conn: psycopg.Connection, trade_date: dt.date, request_no: int) -> dict[int, dict[str, int]]:
    """요청 줄마다 실제로 나눌 장부별 수량 (장부 배분이 없으면 기본 장부에 전부)."""
    out: dict[int, dict[str, int]] = {}
    for line_no, book_id, qty in conn.execute(
            "select line_no, book_id, qty from order_line_books_v where trade_date = %s and request_no = %s"
            " order by line_no, book_id", (trade_date, request_no)):
        out.setdefault(line_no, {})[book_id] = qty
    return out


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
                       commission: int, taxes: int) -> dict[str, int]:
    """체결 하나를 장부에 나눠 `execution_allocations`에 남겨요(원장이 체결을 기록하는 트랜잭션 안에서).
    요청 줄의 장부 배분이 있으면 누적 목표 방식, 없으면 기본 장부에 전부. 수수료·세금은 수량 비율로."""
    line = line_of_execution(conn, account_id, exec_id)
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


# ---------- 장부별 원장 (R-120): 계좌 원장 이벤트 + 체결 배분에서 다시 계산해요 ----------

ACCOUNTS = {   # 장부 분개에 쓰는 계정. FVOCI 넷은 계정과목표 v2에 더할 후보(장부 보기에서만 써요)
    "1010": "증권예치금", "1020": "매도미수금", "1100": "FVPL 금융자산", "1110": "FVPL 금융자산 평가조정",
    "1120": "FVOCI 금융자산", "1130": "FVOCI 금융자산 평가조정", "2010": "매수미지급금", "3010": "본사 자금 대체",
    "3110": "FVOCI 평가손익(기타포괄)", "3120": "이익잉여금(FVOCI 처분 대체)", "4010": "매매이익",
    "4020": "평가이익", "5010": "매매손실", "5020": "평가손실", "5030": "지급수수료", "5040": "세금과공과",
}


@dataclass
class BookPosition:
    qty: int = 0
    cost: int = 0


@dataclass(frozen=True)
class BookLine:
    code: str
    debit: int = 0
    credit: int = 0


@dataclass(frozen=True)
class BookEntry:
    book_id: str
    date: dt.date
    kind: str            # OPENING / EXECUTION / SETTLEMENT
    source_id: str
    symbol: str
    lines: tuple[BookLine, ...]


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

    def holdings(self, book_id: str) -> dict[str, BookPosition]:
        return {s: p for s, p in self.positions.get(book_id, {}).items() if p.qty}


def _dr(code, amt):
    return BookLine(code, debit=amt)


def _cr(code, amt):
    return BookLine(code, credit=amt)


def _lines(*ls):
    return tuple(ln for ln in ls if ln.debit or ln.credit)


def book_ledger(conn: psycopg.Connection, ledger, account_id: str) -> BookLedger:
    """계좌 원장(`ledger`)의 이벤트를 차례로 읽어 장부별 보유·평단·실현손익·분개를 만들어요.
    기초 보유와 배분 기록이 없는 체결은 기본 장부 몫이에요. FVPL은 수수료를 비용으로, FVOCI는 원가에 넣고
    처분손익을 기타포괄손익에서 이익잉여금으로 옮겨요(재순환 없음)."""
    from .ledger import ExecutionEvent, OpeningPositionEvent, RevaluationEvent, SettlementEvent, Side
    from decimal import Decimal
    from .money import truncate_won
    bks = {b.book_id: b for b in books(conn, account_id=account_id)}
    default = next((b.book_id for b in bks.values() if b.is_default), None)
    stored: dict[str, list[tuple]] = {}
    for exec_id, book_id, qty, comm, tax, td, rno, lno in conn.execute(
            "select exec_id, book_id, qty, commission, taxes, trade_date, request_no, line_no"
            " from execution_allocations where account_id = %s order by exec_id, book_id", (account_id,)):
        stored.setdefault(exec_id, []).append((book_id, qty, comm, tax, f"{td:%Y%m%d}-{rno}:{lno}" if td else None))
    specified = {(f"{td:%Y%m%d}-{rno}:{lno}") for td, rno, lno in conn.execute(
        "select distinct trade_date, request_no, line_no from order_request_allocations a join order_requests q"
        " using (trade_date, request_no) where q.account_id = %s", (account_id,))}
    bl = BookLedger(bks, {}, {}, [], [], {})
    pay: dict[str, list[tuple[str, int, bool]]] = {}  # exec_id -> [(book, net, 매수인지)]

    def pos(book, sym):
        return bl.positions.setdefault(book, {}).setdefault(sym, BookPosition())

    for ev in ledger.events:
        if isinstance(ev, OpeningPositionEvent) and default:
            p = pos(default, ev.symbol)
            p.qty += ev.qty
            p.cost += ev.book_cost
            asset = "1120" if bks[default].purpose == "FVOCI" else "1100"
            bl.entries.append(BookEntry(default, ev.date, "OPENING", ev.symbol, ev.symbol,
                                        _lines(_dr(asset, ev.book_cost), _cr("3010", ev.book_cost))))
        elif isinstance(ev, ExecutionEvent):
            r = ledger.execution_result(ev.exec_id)
            parts = stored.get(ev.exec_id) or ([(default, ev.qty, r.commission, r.tx_tax + r.rural_tax, None)]
                                               if default else [])
            sell = ev.side is Side.SELL
            for book, q, comm, tax, req in parts:
                fvoci = bks[book].purpose == "FVOCI"
                asset = "1120" if fvoci else "1100"
                gross = q * ev.price
                p = pos(book, ev.symbol)
                cos = real = None
                if not sell:
                    cost = gross + (comm if fvoci else 0)
                    p.qty += q
                    p.cost += cost
                    net = gross + comm
                    lines = _lines(_dr(asset, cost), _dr("5030", 0 if fvoci else comm), _cr("2010", net))
                else:
                    cos = p.cost if q == p.qty else truncate_won(Decimal(p.cost) * q / p.qty) if p.qty else 0
                    p.qty -= q
                    p.cost -= cos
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
                pay.setdefault(ev.exec_id, []).append((book, net, not sell))
                bl.entries.append(BookEntry(book, ev.trade_date, "EXECUTION", ev.exec_id, ev.symbol, lines))
                bl.fills.append(BookFill(book, ev.exec_id, ev.trade_date, ev.symbol, ev.side.value, q, ev.price, comm,
                                         tax, cos, real, req, req in specified if req else False))
        elif isinstance(ev, SettlementEvent):
            for book, net, side_buy in pay.get(ev.exec_id, ()):
                lines = (_lines(_dr("2010", net), _cr("1010", net)) if side_buy
                         else _lines(_dr("1010", net), _cr("1020", net)))
                bl.entries.append(BookEntry(book, ev.date, "SETTLEMENT", ev.exec_id, "", lines))
        elif isinstance(ev, RevaluationEvent):
            bl.closes = dict(ev.closes)
    return bl
