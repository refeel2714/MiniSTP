"""장내채권 주문과 그 뒤처리 (R-140~R-142): 주문 전 확인, 주문 의도와 접수 결과, 체결 반영, 일일 처리, 대사.

주식 주문(`session`·`oms`)과 따로 둬요. 수량이 액면이고 가격이 소수(액면 10,000원당)이며 당일 결제라 주문가능
금액과 체결 반영의 계산이 달라요. 원장에 남는 숫자는 `bonds.book_*`가 현금흐름표에서 만들어요.

증권사 연결이 채권을 받을 때만(`broker.base.trades_bonds`) 써요. 지금은 모의 증권사(`SimBroker`)만 받아요.
사람이 내는 주문은 결재(`bond_approval`, R-147~R-148)를 거쳐 여기 `place`로 나가요. 요청 없이 `place`를 바로 부르는
길은 `ops.place_order`처럼 샘플 DB와 시험에서만 써요.
"""
import datetime as dt
from dataclasses import dataclass
from decimal import Decimal

from . import audit, bond_amortization, bond_issues, bonds
from .bonds import BondError
from .calendar import CalendarNotLoadedError
from .broker.base import BrokerBondOrder, OrderAck, OrderOutcomeUnknown, OrderRejected, trades_bonds
from .ledger import BondExecutionEvent, Side
from .recon import ReconItem


class BondOrderError(RuntimeError):
    """주문 전 확인에서 걸린 채권 주문. 주문 표에 남지 않고 감사 로그에만 남아요."""

    def __init__(self, message: str, reason: str = ""):
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class BondOrder:
    """채권 주문 하나와 지금 상태. 체결 액면은 원장의 채권 체결에서 세요."""
    client_id: str
    trade_date: dt.date
    symbol: str
    side: Side
    face: int
    price: Decimal
    book_id: str | None      # 받을 장부 (None: 기본 장부)
    outcome: str | None      # ACCEPTED / REJECTED / None(접수 결과 미확인)
    order_no: str | None
    filled_face: int
    canceled: bool

    @property
    def remaining(self) -> int:
        return 0 if self.outcome == "REJECTED" or self.canceled else self.face - self.filled_face

    @property
    def status(self) -> str:
        if self.outcome == "REJECTED":
            return "REJECTED"
        if self.outcome is None:
            return "UNKNOWN"
        if self.filled_face >= self.face:
            return "FILLED"
        if self.canceled:
            return "CANCELED"
        return "PARTIAL" if self.filled_face else "ACCEPTED"


@dataclass(frozen=True)
class BondQuote:
    """주문 전에 보여 주는 계산 (R-140): 화면과 주문 확인이 같은 숫자를 써요."""
    symbol: str
    side: Side
    face: int
    price: Decimal
    tick: Decimal
    amount: int              # 체결금액 (경과이자 포함)
    accrued: int             # 그 안의 경과이자
    commission: int
    tax: int                 # 매도: 보유기간 이자의 원천징수 추정
    cash: int                # 결제금액 (매수는 나가는 돈, 매도는 들어오는 돈)
    available_cash: int      # 오늘 쓸 수 있는 예치금 (미체결 매수 주문 몫 제외)
    sellable_face: int       # 팔 수 있는 액면 (미체결 매도 주문 몫 제외)


def filled_faces(ledger) -> dict[str, int]:
    """주문별 체결 액면: 체결 ID가 `주문번호-순번`이에요."""
    out: dict[str, int] = {}
    for e in ledger.events:
        if isinstance(e, BondExecutionEvent):
            cid = e.exec_id.rsplit("-", 1)[0]
            out[cid] = out.get(cid, 0) + e.face
    return out


def orders(books, day: dt.date | None = None) -> list[BondOrder]:
    """이 계좌의 채권 주문 (하루, 비우면 전부). 주문번호 순."""
    filled = filled_faces(books.ledger)
    rows = books.conn.execute(
        "select o.client_id, o.trade_date, o.symbol, o.side, o.face, o.limit_price, o.book_id, a.outcome, a.order_no,"
        "       exists (select 1 from bond_order_cancels c where c.client_id = o.client_id)"
        "  from bond_orders o left join bond_order_acks a using (client_id)"
        " where o.account_id = %s and (%s::date is null or o.trade_date = %s) order by o.client_id",
        (books.account_id, day, day)).fetchall()
    return [BondOrder(cid, d, sym, Side(side), face, price, book, outcome, order_no, filled.get(cid, 0), canceled)
            for cid, d, sym, side, face, price, book, outcome, order_no, canceled in rows]


def _reserved(books, day: dt.date, quote_of, request=None, sending: bool = False) -> tuple[int, dict[tuple[str, str | None], int]]:
    """아직 체결되지 않은 오늘 주문과 아직 나가지 않은 오늘 결재 요청(결재 대기·승인, R-147)이 잡아 둔 몫:
    (매수 결제금액 합, (종목, 장부)별 매도 액면). 결과를 모르는 주문도 잡아요. `request`: 지금 보는 요청 자신은 빼요.
    `sending`: 보내는 순간에는 나간 주문만 봐요. 아직 나가지 않은 다른 요청은 자기 차례에 다시 확인받아요."""
    cash, selling = 0, {}
    held = [(o.symbol, o.side, o.remaining, o.price, o.book_id) for o in orders(books, day) if o.remaining]
    held += [] if sending else [(sym, Side(side), face, price, book) for d, no, sym, side, face, price, book in books.conn.execute(
        "select trade_date, request_no, symbol, side, face, limit_price, book_id from bond_order_requests_v"
        " where account_id = %s and trade_date = %s and status in ('PENDING', 'APPROVED')", (books.account_id, day))
        if request is None or (d, no) != (request.trade_date, request.request_no)]
    for symbol, side, face, price, book in held:
        if side is Side.BUY:
            cash += quote_of(symbol, face, price)
        else:
            selling[(symbol, book)] = selling.get((symbol, book), 0) + face
    return cash, selling


def _book_faces(books, symbol: str) -> tuple[dict[str | None, int], str | None, dict[str | None, str]]:
    """장부별 보유 액면, 기본 장부, 장부별 보유 목적. 장부 배분 계좌가 아니면 ({None: 계좌 액면}, None, {})."""
    from . import allocation
    mine = allocation.books(books.conn, account_id=books.account_id)
    if not mine:
        return {None: books.ledger.bond_position(symbol).face}, None, {}
    default = next((b.book_id for b in mine if b.is_default), None)
    faces = allocation.book_ledger(books.conn, books.ledger, books.account_id).bonds.faces()
    return ({b.book_id: faces.get(b.book_id, {}).get(symbol, 0) for b in mine}, default,
            {b.book_id: b.purpose for b in mine})


def quote(books, day: dt.date, symbol: str, side: Side, face: int, price, book: str | None = None,
          request=None, sending: bool = False) -> BondQuote:
    """주문 한 건의 결제금액과 주문가능 금액·액면. 조건에 맞지 않는 액면·가격·종목·장부는 `BondError`.
    `book`: 받을(팔) 장부. 비우면 기본 장부예요. 팔 수 있는 액면은 그 장부가 가진 만큼이에요 (R-144)."""
    issue, flows = bond_issues.load(books.conn, symbol)
    if day >= issue.maturity:
        raise BondError(f"{symbol}: 만기일 {issue.maturity}부터는 매매하지 못해요")
    bonds.check_face(face)
    price = bonds.check_price(issue, day, price)
    inst = books.instruments[symbol]
    fees = books.ledger.fees

    def buy_cost(sym, f, p):
        amount = bonds.trade_amount(f, p)
        return amount + fees.costs(books.instruments[sym], False, amount, day).commission

    amount = bonds.trade_amount(face, price)
    commission = fees.costs(inst, side is Side.SELL, amount, day).commission
    accrued = bonds.accrued_interest(flows, face, bonds.settle_date_of(day, books.ledger.calendar))
    reserved_cash, selling = _reserved(books, day, buy_cost, request, sending)
    faces, default, purposes = _book_faces(books, symbol)
    if book is not None and book not in faces:
        raise BondError(f"{book}은 이 계좌의 장부가 아니에요")
    mine = book if book is not None else default          # 이 주문이 움직이는 장부 (장부 배분 계좌가 아니면 None)
    if side is Side.BUY and purposes.get(mine) in ("AC", "FVOCI"):
        try:                                               # R-145: 유효이자율이 서지 않는 값으로는 상각할 수 없어요
            bond_amortization.effective_rate(flows, face, day, amount + commission)
        except BondError as exc:
            raise BondError(f"이 가격과 수수료로는 유효이자율을 구하지 못해 {mine} 장부(상각후원가·FVOCI)로 살 수 없어요: "
                            f"{exc}") from exc
    held = faces.get(mine, 0)
    waiting = sum(f for (sym, b), f in selling.items() if sym == symbol and (b if b is not None else default) == mine)
    pos = books.ledger.bond_position(symbol)
    tax = 0
    if side is Side.SELL and pos.face:
        period = bonds.period_on(flows, day)
        rolled = pos.rolled(period.period_end, symbol)
        tax = bonds.interest_withholding(accrued - rolled.bought * min(face, pos.face) // pos.face)
    # 당일 결제라 오늘 쓸 수 있는 돈만: 결제된 예치금과 결제 후 예상 예치금 가운데 작은 쪽
    available = min(books.ledger.cash_balance(), books.ledger.projected_cash()) - reserved_cash
    cash = amount + commission if side is Side.BUY else amount - commission - tax
    return BondQuote(symbol, side, face, price, bonds.tick_size(issue, day), amount, accrued, commission, tax, cash,
                     available, max(held - waiting, 0))


def check(books, day: dt.date, symbol: str, side: Side, face: int, price, book: str | None = None,
          request=None, sending: bool = False) -> BondQuote:
    """주문 전 확인 (R-140). 걸리면 사유 코드를 단 `BondOrderError`. `request`: 이 주문의 결재 요청 (주문일, 번호)."""
    ledger = books.ledger
    if books.status != "OPEN":
        raise BondOrderError("이 계좌는 주문을 받지 않는 상태예요", "ACCOUNT_NOT_OPEN")
    if not ledger.calendar.is_business_day(day):
        raise BondOrderError(f"{day}은 영업일이 아니에요", "NOT_BUSINESS_DAY")
    if ledger.is_closed(day):
        raise BondOrderError(f"{day}은 이미 마감한 날이에요", "DAY_CLOSED")
    try:
        q = quote(books, day, symbol, side, face, price, book, request, sending)
    except (BondError, KeyError) as exc:
        raise BondOrderError(str(exc.args[0]) if exc.args else str(exc), "BAD_ORDER") from exc
    if side is Side.BUY and q.cash > q.available_cash:
        raise BondOrderError(f"예치금이 모자라요: 결제금액 {q.cash:,}원 > 주문가능 {q.available_cash:,}원 (당일 결제)",
                             "INSUFFICIENT_CASH")
    if side is Side.SELL and face > q.sellable_face:
        raise BondOrderError(f"팔 수 있는 액면이 모자라요: {face:,}원 > {q.sellable_face:,}원", "INSUFFICIENT_FACE")
    return q


def _next_id(conn, day: dt.date) -> str:
    n = conn.execute("select coalesce(max(substring(client_id from '-([0-9]+)$')::int), 0) from bond_orders"
                     " where trade_date = %s", (day,)).fetchone()[0]
    return f"B{day:%Y%m%d}-{n + 1:04d}"


def _detail(symbol, side, face, price, book=None) -> dict:
    return {"asset": "BOND", "symbol": symbol, "side": side.value, "face": face, "price": str(price)} | (
        {"book": book} if book else {})


def place(books, broker, day: dt.date, symbol: str, side: Side, face: int, price, book: str | None = None,
          request=None) -> str:
    """채권 지정가 주문 한 건을 보내고 주문번호를 돌려줘요. 의도를 먼저 남기고 보내요(R-103과 같은 순서).

    확인에서 걸리면 `BondOrderError`(주문 표에 남지 않음), 증권사가 거부하면 거부로 남기고 `OrderRejected`,
    답을 못 받으면 접수 결과 없이 남기고 `OrderOutcomeUnknown`을 그대로 올려요(다시 보내지 않아요)."""
    if not trades_bonds(broker):
        raise BondOrderError("이 증권사 연결은 아직 채권 주문을 받지 않아요", "NO_BOND_GATEWAY")
    unknown = [o.client_id for o in orders(books, day) if o.outcome is None]
    try:
        if unknown:   # R-103: 결과를 모르는 주문이 있으면 찾을 때까지 다음 주문을 멈춰요
            raise BondOrderError(f"접수 결과를 모르는 채권 주문이 있어요({', '.join(unknown)}). 먼저 확인해 주세요",
                                 "UNACKED_ORDER")
        q = check(books, day, symbol, side, face, price, book, request, sending=request is not None)
    except BondOrderError as exc:
        audit.record(books.conn, "ORDER", "REFUSED", account_id=books.account_id, message=str(exc),
                     detail=_detail(symbol, side, face, price, book) | {"date": day, "reason": exc.reason})
        raise
    cid = _next_id(books.conn, day)
    books.conn.execute("insert into bond_orders (client_id, trade_date, symbol, side, face, limit_price, account_id,"
                       " book_id, request_date, request_no) values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                       (cid, day, symbol, side.value, face, q.price, books.account_id, book,
                        *((request.trade_date, request.request_no) if request else (None, None))))
    asked = _detail(symbol, side, face, q.price, book)
    try:
        ack = broker.place_bond_order(symbol, side.value, face, str(q.price))
    except OrderRejected as exc:
        with books.conn.transaction():
            books.conn.execute("insert into bond_order_acks (client_id, outcome, detail) values (%s, 'REJECTED', %s)",
                               (cid, f"broker: {exc}"))
            audit.record(books.conn, "ORDER", "FAILED", account_id=books.account_id, target=cid, detail=asked,
                         message=f"broker: {exc}")
        raise
    except Exception as exc:
        audit.record(books.conn, "ORDER", "FAILED", account_id=books.account_id, target=cid,
                     detail=asked | {"unknown": True}, message=f"접수 결과 미확인: {exc}")
        if isinstance(exc, OrderOutcomeUnknown):
            raise
        raise OrderOutcomeUnknown(str(exc)) from exc
    _accepted(books, cid, ack, asked)
    return cid


def _accepted(books, cid: str, ack: OrderAck, asked: dict, confirming: bool = False) -> None:
    with books.conn.transaction():
        books.conn.execute("insert into bond_order_acks (client_id, outcome, order_no, org_no)"
                           " values (%s, 'ACCEPTED', %s, %s)", (cid, ack.order_no, ack.org_no))
        audit.record(books.conn, "ORDER_CONFIRM" if confirming else "ORDER", account_id=books.account_id, target=cid,
                     detail=asked | {"order_no": ack.order_no})


def confirm(books, broker, day: dt.date, client_id: str, order_no: str | None) -> None:
    """접수 결과를 모르는 주문을 증권사 주문내역에서 찾은 뒤 맺어요 (R-103). `order_no`를 비우면 닿지 않은 주문."""
    o = next((x for x in orders(books, day) if x.client_id == client_id), None)
    if o is None or o.outcome is not None:
        raise BondOrderError(f"접수 결과를 기다리는 채권 주문이 아니에요: {client_id}", "NOT_UNKNOWN")
    asked = _detail(o.symbol, o.side, o.face, o.price)
    if order_no is None:
        with books.conn.transaction():
            books.conn.execute("insert into bond_order_acks (client_id, outcome, detail) values (%s, 'REJECTED', %s)",
                               (client_id, "증권사 주문내역에 없음 (사람이 확인)"))
            audit.record(books.conn, "ORDER_CONFIRM", account_id=books.account_id, target=client_id,
                         detail=asked | {"order_no": None})
        return
    theirs = next((b for b in broker.bond_orders(day) if b.order_no == order_no), None)
    if theirs is None or (theirs.symbol, theirs.side, theirs.face) != (o.symbol, o.side.value, o.face) \
            or Decimal(theirs.price) != o.price:
        raise BondOrderError(f"증권사 주문 {order_no}가 {client_id}와 같은 주문이 아니에요", "MISMATCH")
    taken = {x.order_no for x in orders(books, day) if x.order_no}
    if order_no in taken:
        raise BondOrderError(f"증권사 주문 {order_no}는 이미 다른 주문에 이어져 있어요", "MISMATCH")
    _accepted(books, client_id, OrderAck(order_no, ""), asked, confirming=True)


def cancel(books, broker, day: dt.date, client_id: str) -> int:
    """미체결 잔량을 취소하고 취소한 액면을 돌려줘요. 먼저 체결을 반영해 이미 체결된 몫은 건드리지 않아요."""
    sync(books, broker, day)
    o = next((x for x in orders(books, day) if x.client_id == client_id), None)
    if o is None or o.outcome != "ACCEPTED" or not o.remaining:
        raise BondOrderError(f"취소할 미체결 잔량이 없어요: {client_id}", "NOTHING_TO_CANCEL")
    org_no = books.conn.execute("select org_no from bond_order_acks where client_id = %s", (client_id,)).fetchone()[0]
    broker.cancel_bond_order(OrderAck(o.order_no, org_no or ""))
    with books.conn.transaction():
        books.conn.execute("insert into bond_order_cancels (client_id, canceled_face) values (%s, %s)",
                           (client_id, o.remaining))
        audit.record(books.conn, "ORDER_CANCEL", account_id=books.account_id, target=client_id,
                     detail=_detail(o.symbol, o.side, o.face, o.price) | {"order_no": o.order_no,
                                                                           "canceled_face": o.remaining})
    return o.remaining


def sync(books, broker, day: dt.date) -> list:
    """증권사의 그날 채권 체결 가운데 아직 원장에 없는 것을 기록해요 (R-141). 체결 ID는 `주문번호-순번`.
    우리 주문에 이어지지 않는 체결은 기록하지 않고 대사(체결 액면)가 드러내요."""
    if not trades_bonds(broker):
        return []
    mine = {o.order_no: o for o in orders(books, day) if o.order_no}
    seen = {e.exec_id for e in books.ledger.events if isinstance(e, BondExecutionEvent)}
    issues: dict = {}
    booked = []
    for f in sorted(broker.bond_fills(day), key=lambda f: (f.order_no, f.seq)):
        o = mine.get(f.order_no)
        if o is None:
            continue
        exec_id = f"{o.client_id}-{f.seq}"
        if exec_id in seen:
            continue
        issue, flows = issues.get(o.symbol) or issues.setdefault(o.symbol, bond_issues.load(books.conn, o.symbol))
        amount = bonds.trade_amount(f.face, f.price)
        commission = books.ledger.fees.costs(books.instruments[o.symbol], o.side is Side.SELL, amount, day).commission
        booked.append(bonds.book_fill(books.ledger, issue, flows, exec_id, day, o.side, f.face, f.price, commission,
                                      tax=f.tax if o.side is Side.SELL else 0))
    if booked:     # 당일 결제: 체결한 날 돈이 움직여요
        books.ledger.settle_due(bonds.settle_date_of(day, books.ledger.calendar))
    return booked


def daily(books, day: dt.date) -> list[str]:
    """보유 채권의 그날 처리 (R-142): 지급일이 된 이표를 받고, 만기면 원금을 받고, 그날까지의 이자를 잡아요.
    체결을 반영한 뒤, 평가 전에 불러요. 한 일을 문장으로 돌려줘요."""
    ledger, notes = books.ledger, []
    held = {s: p for s, p in ledger.bond_positions().items() if p.face or p.accrued or p.coupon_due}
    for symbol in sorted(held):
        issue, flows = bond_issues.load(books.conn, symbol)
        bonds.book_accrual(ledger, issue, flows, day)
        pos = ledger.bond_position(symbol)
        end = None                       # 받을 이표의 이자 기간 종료일
        if pos.coupon_due:               # 이미 다음 기간으로 넘어간 이표
            end = max(f.period_end for f in flows if f.period_end < pos.period_end)
        elif pos.period_end is not None and pos.period_end <= day and pos.accrued:   # 만기: 넘어갈 다음 기간이 없어요
            end = pos.period_end
        try:
            if end is not None and bonds.pay_date(next(f for f in flows if f.period_end == end), ledger.calendar) <= day:
                paid = bonds.book_coupon(ledger, issue, flows, day)
                if paid:
                    notes.append(f"채권 이자 {symbol}: 세전 {paid[0]:,}원, 원천징수 {paid[1]:,}원(추정)을 받았어요.")
            if day >= issue.maturity and bonds.pay_date(flows[-1], ledger.calendar) <= day \
                    and ledger.bond_position(symbol).face:
                pnl = bonds.book_redemption(ledger, issue, flows, day)
                notes.append(f"채권 만기 상환 {symbol}: 원금을 받았어요(처분손익 {pnl:,}원).")
        except CalendarNotLoadedError:
            notes.append(f"{symbol}: 이자 지급일을 정하지 못했어요(그 해 휴장일이 아직 등록되지 않았어요).")
    return notes


def prices(books, broker) -> dict[str, Decimal]:
    """평가에 쓸 보유 채권의 가격 (액면 10,000원당). 채권을 받는 증권사 연결에서만 받아요."""
    return {s: Decimal(str(broker.get_bond_price(s))) for s, p in sorted(books.ledger.bond_positions().items()) if p.face}


def recon_items(books, broker, day: dt.date) -> list[ReconItem]:
    """채권 대사 항목 (R-142): 종목별 보유 액면과 그날 체결 액면. 돈은 예수금 항목이 같이 맞춰요."""
    theirs = broker.bond_faces()
    mine = {s: p.face for s, p in books.ledger.bond_positions().items() if p.face}
    items = [ReconItem("BOND_FACE", s, mine.get(s, 0), theirs.get(s, 0)) for s in sorted(set(mine) | set(theirs))]
    booked = sum(e.face for e in books.ledger.events if isinstance(e, BondExecutionEvent) and e.trade_date == day)
    filled = sum(o.filled_face for o in broker.bond_orders(day))
    if booked or filled:
        items.append(ReconItem("BOND_EXEC_FACE", day.isoformat(), booked, filled))
    return items


__all__ = ["BondOrder", "BondOrderError", "BondQuote", "BrokerBondOrder", "cancel", "check", "confirm", "daily",
           "orders", "place", "prices", "quote", "recon_items", "sync"]
