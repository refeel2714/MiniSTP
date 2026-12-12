"""채권 주문 결재 (R-147~R-148): 결재 요청, 승인·반려·취소·만료, 승인된 요청의 전송.

주식 결재(`approval`)와 같은 사람·같은 권한(주문 작성, 주문 승인과 그 1건 한도·셀프 승인)을 쓰고 순서도 같아요.
요청 한 건이 채권 주문 한 건이에요. 표는 따로 둬요(`bond_order_requests`·`bond_order_approvals`): 수량이 액면이고
가격이 소수이며, 검증이 주식의 묶음 검증이 아니라 채권 주문 전 확인(`bond_orders.check`, R-140)이에요.
아직 나가지 않은 요청(결재 대기·승인)은 그날의 주문가능 예치금과 팔 수 있는 액면을 잡아 둬요.
"""
import datetime as dt
from dataclasses import dataclass
from decimal import Decimal

from . import audit, bond_orders, bonds
from .approval import LIVE, STATUSES, ApprovalError, Key, actor, parse_keys, require
from .bond_orders import BondOrderError
from .broker.base import OrderOutcomeUnknown, OrderRejected, trades_bonds
from .ledger import Side


@dataclass(frozen=True)
class BondRequest:
    trade_date: dt.date
    request_no: int
    account_id: str
    symbol: str
    side: Side
    face: int
    price: Decimal
    book_id: str | None
    created_by: str
    status: str
    approved_by: str | None = None
    self_approved: bool = False
    last_reason: str | None = None
    client_id: str | None = None      # 이 요청으로 나간 채권 주문

    @property
    def key(self) -> Key:
        return Key(self.trade_date, self.request_no)

    @property
    def amount(self) -> int:
        """주문금액: 액면 × 지정가 ÷ 10,000 (경과이자 포함). 1건 승인 한도는 이 금액으로 봐요."""
        return bonds.trade_amount(self.face, self.price)


def requests(conn, *, account_id: str | None = None, trade_date: dt.date | None = None,
             date_from: dt.date | None = None, date_to: dt.date | None = None, statuses=None,
             keys=None) -> list[BondRequest]:
    where, args = [], []
    for cond, val in (("account_id = %s", account_id), ("trade_date = %s", trade_date), ("trade_date >= %s", date_from),
                      ("trade_date <= %s", date_to), ("status = any(%s)", list(statuses) if statuses else None)):
        if val is not None:
            where.append(cond)
            args.append(val)
    if keys is not None:
        keys = list(keys)
        where.append("(trade_date, request_no) in (select * from unnest(%s::date[], %s::int[]))")
        args += [[k.trade_date for k in keys], [k.request_no for k in keys]]
    rows = conn.execute(
        "select trade_date, request_no, account_id, symbol, side, face, limit_price, book_id, created_by, status,"
        " approved_by, coalesce(self_approved, false), last_reason, client_id from bond_order_requests_v"
        + (" where " + " and ".join(where) if where else "") + " order by trade_date, request_no", args).fetchall()
    return [BondRequest(r[0], r[1], r[2], r[3], Side(r[4]), *r[5:]) for r in rows]


def _lock(conn, account_id: str) -> None:
    """요청·승인·전송은 계좌마다 한 번에 하나. 주식 결재와 같은 잠금이라 둘이 같은 예치금을 동시에 보지 않아요."""
    conn.execute("select pg_advisory_xact_lock(hashtext('ministp.orders:' || %s))", (account_id,))


def _row(conn, r, action: str, user: str | None, reason: str | None = None) -> None:
    conn.execute("insert into bond_order_approvals (trade_date, request_no, action, actor, reason)"
                 " values (%s, %s, %s, %s, %s)", (r.trade_date, r.request_no, action, user, reason))


def _load(conn, account_id: str, keys, statuses, what: str) -> list[BondRequest]:
    keys = list(dict.fromkeys(keys))
    reqs = requests(conn, keys=keys)
    missing = set(keys) - {r.key for r in reqs}
    if missing:
        raise ApprovalError(f"없는 채권 요청 번호예요: {', '.join(map(str, sorted(missing)))}")
    other = [str(r.key) for r in reqs if r.account_id != account_id]
    if other:
        raise ApprovalError(f"계좌 {account_id}의 요청이 아니에요: {', '.join(other)}")
    wrong = [f"{r.request_no}({STATUSES[r.status]})" for r in reqs if r.status not in statuses]
    if wrong:
        raise ApprovalError(f"{what}할 수 없는 상태예요: {', '.join(wrong)}")
    return reqs


def _detail(r) -> dict:
    return {"asset": "BOND", "symbol": r.symbol, "side": r.side.value, "face": r.face, "price": str(r.price)} | (
        {"book": r.book_id} if r.book_id else {})


def expire(conn, account_id: str, today: dt.date, *, through_today: bool = False) -> list[str]:
    """지난 주문일(장 마감 뒤에는 오늘까지)의 결재 대기·승인 요청을 만료해요."""
    stale = [r for r in requests(conn, account_id=account_id, statuses=LIVE)
             if r.trade_date < today or (through_today and r.trade_date == today)]
    with conn.transaction():
        for r in stale:
            _row(conn, r, "EXPIRE", None, f"주문일 {r.trade_date} 장 마감까지 전송되지 않음")
    return [str(r.key) for r in stale]


def submit(books, today: dt.date, trade_date: dt.date, symbol: str, side: Side, face: int, price,
           book: str | None = None, *, self_approve: bool = False) -> Key:
    """채권 주문 한 건을 결재 요청해요. 주문 전 확인(R-140)을 통과해야 요청으로 남아요. 걸리면 `BondOrderError`,
    권한이 없으면 `ApprovalError`. `self_approve`면 같은 자리에서 셀프 승인까지 해요(권한이 있을 때만)."""
    conn, user = books.conn, actor()
    if conn.execute("select company_id from trading_accounts where account_id = %s",
                    (books.account_id,)).fetchone()[0] is None:      # R-125: 법인 미지정 계좌는 주문을 받지 않아요
        raise ApprovalError(f"계좌 {books.account_id}는 법인이 없어요. 매핑 관리(STP-4420)에서 법인에 매핑한 뒤 주문해요.")
    with conn.transaction():
        _lock(conn, books.account_id)
        require(conn, user, "ORDER_WRITE", books.account_id, today)
        expire(conn, books.account_id, today)
        q = bond_orders.check(books, trade_date, symbol, side, face, price, book)
        conn.execute("select pg_advisory_xact_lock(hashtext('ministp.bond_request_no:' || %s))", (str(trade_date),))
        no = conn.execute("select coalesce(max(request_no), 0) + 1 from bond_order_requests where trade_date = %s",
                          (trade_date,)).fetchone()[0]
        key = Key(trade_date, no)
        conn.execute("insert into bond_order_requests (trade_date, request_no, account_id, symbol, side, face,"
                     " limit_price, book_id, created_by) values (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                     (trade_date, no, books.account_id, symbol, side.value, face, q.price, book, user))
        _row(conn, key, "REQUEST", user)
        audit.record(conn, "ORDER_REQUEST", account_id=books.account_id, target=str(key),
                     detail={"asset": "BOND", "trade_date": trade_date, "symbol": symbol, "side": side.value,
                             "face": face, "price": str(q.price)} | ({"book": book} if book else {}))
        if self_approve:
            approve(books, today, [key])
    return key


def approve(books, today: dt.date, keys) -> None:
    """고른 요청을 승인해요. 권한(1건 한도, 셀프 승인)과 주문 전 확인을 다시 통과해야 해요."""
    conn, user = books.conn, actor()
    keys = parse_keys(keys, today)
    with conn.transaction():
        _lock(conn, books.account_id)
        expire(conn, books.account_id, today)
        reqs = _load(conn, books.account_id, keys, ("PENDING",), "승인")
        right = require(conn, user, "ORDER_APPROVE", books.account_id, today)
        for r in reqs:
            if r.created_by == user and not right.self_approve:
                raise ApprovalError(f"채권 요청 {r.request_no}: 본인이 쓴 요청이에요. 셀프 승인 허용이 없어 다른 승인자가 승인해야 해요")
            if right.max_order_value is not None and r.amount > right.max_order_value:
                raise ApprovalError(f"채권 요청 {r.request_no}: 주문금액 {r.amount:,}원이 1건 승인 한도 "
                                    f"{right.max_order_value:,}원을 넘어요")
            try:
                bond_orders.check(books, r.trade_date, r.symbol, r.side, r.face, r.price, r.book_id, request=r.key)
            except BondOrderError as exc:
                raise ApprovalError(f"채권 요청 {r.request_no}: 주문 전 확인에 걸려 승인하지 않았어요: {exc}") from exc
            _row(conn, r, "APPROVE", user)
        audit.record(conn, "ORDER_APPROVE", account_id=books.account_id, target=",".join(str(r.key) for r in reqs),
                     detail={"asset": "BOND", "self": [str(r.key) for r in reqs if r.created_by == user] or None})


def reject(conn, account_id: str, today: dt.date, keys, reason: str) -> None:
    if not (reason or "").strip():
        raise ApprovalError("반려 사유를 적어 주세요")
    user = actor()
    keys = parse_keys(keys, today)
    with conn.transaction():
        _lock(conn, account_id)
        reqs = _load(conn, account_id, keys, ("PENDING",), "반려")
        require(conn, user, "ORDER_APPROVE", account_id, today)
        for r in reqs:
            _row(conn, r, "REJECT", user, reason)
        audit.record(conn, "ORDER_REJECT", account_id=account_id, target=",".join(str(r.key) for r in reqs),
                     detail={"asset": "BOND", "reason": reason})


def cancel(conn, account_id: str, keys, reason: str | None = None, today: dt.date | None = None) -> None:
    """작성자가 전송 전에 거둬요. 이미 나간 주문은 채권 주문 취소(`bond_orders.cancel`)로 해요."""
    user = actor()
    keys = parse_keys(keys, today or dt.date.today())
    with conn.transaction():
        _lock(conn, account_id)
        reqs = _load(conn, account_id, keys, LIVE, "취소")
        others = [str(r.request_no) for r in reqs if r.created_by != user]
        if others:
            raise ApprovalError(f"작성자만 요청을 취소할 수 있어요: {', '.join(others)}")
        for r in reqs:
            _row(conn, r, "CANCEL", user, reason)
        audit.record(conn, "ORDER_REQUEST_CANCEL", account_id=account_id, target=",".join(str(r.key) for r in reqs),
                     detail={"asset": "BOND", "reason": reason})


@dataclass(frozen=True)
class Sent:
    key: Key
    client_id: str | None = None      # 나간 채권 주문. 보내기 직전 확인에서 걸렸으면 None
    reason: str | None = None         # 전송 실패·증권사 거부 사유
    unknown: bool = False             # 보냈는데 증권사 답이 없음 (R-103)


def send_approved(books, broker, day: dt.date, *, keys=None) -> list[Sent]:
    """승인된 그날의 요청을 요청 번호 순으로 보내요 (R-148). 보내기 직전에 주문 전 확인을 한 번 더 하고, 걸리면 주문
    없이 전송 실패로 남겨요(다시 보내지 않아요). 접수 결과를 모르는 채권 주문이 있으면 찾을 때까지 아무것도 보내지 않고,
    보낸 주문의 답을 못 받으면 거기서 멈춰요."""
    conn = books.conn
    if not trades_bonds(broker):
        return []
    todo = requests(conn, account_id=books.account_id, trade_date=day, statuses=("APPROVED",),
                    keys=parse_keys(keys, day) if keys is not None else None)
    out: list[Sent] = []
    for r in todo:
        if any(o.outcome is None for o in bond_orders.orders(books, day)):
            break
        try:
            cid = bond_orders.place(books, broker, day, r.symbol, r.side, r.face, r.price, r.book_id, request=r.key)
        except BondOrderError as exc:
            with conn.transaction():
                conn.execute("insert into bond_order_send_fails (trade_date, request_no, reason) values (%s, %s, %s)",
                             (r.trade_date, r.request_no, str(exc)))
            out.append(Sent(r.key, reason=str(exc)))
        except OrderRejected as exc:
            out.append(Sent(r.key, _order_of(conn, r.key), f"broker: {exc}"))
        except OrderOutcomeUnknown:
            out.append(Sent(r.key, _order_of(conn, r.key), unknown=True))
            break
        else:
            out.append(Sent(r.key, cid))
    return out


def _order_of(conn, key: Key) -> str | None:
    row = conn.execute("select client_id from bond_orders where request_date = %s and request_no = %s",
                       (key.trade_date, key.request_no)).fetchone()
    return row[0] if row else None
