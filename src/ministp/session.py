"""Live/paper trading session: risk -> OMS -> broker -> fill sync -> ledger.

Fills are booked from real-time fill notices (each fill's own quantity and price,
in arrival order) once the broker's cumulative per-order state (`daily_orders`)
shows them, and what the notices miss is filled in from that state. Only the
increase since the last sync is ever booked, so a sync can run any number of
times without double booking (R-76).
"""
import datetime as dt
from dataclasses import dataclass, field

from .calendar import CalendarNotLoadedError
from .broker.base import BrokerBalance, BrokerGateway, OrderAck, OrderRejected, recon_items, unique_orders
from .ledger import ExecutionEvent, LateExecutionEvent, Ledger, LedgerHaltedError, Side
from .oms import InvalidTransition, OrderManager, OrderStatus, OverfillError
from .recon import ReconItem, ReconResult, reconcile
from .capacity import OpenOrder, capacity, check
from .risk import RiskLimits, explain


def exec_prefix(day: dt.date, order_no: str) -> str:
    """Execution ids are `YYYYMMDD-주문번호-순번`: brokers reuse order numbers on other days."""
    return f"{day:%Y%m%d}-{order_no}-"


def day_executions(ledger, day: dt.date) -> list:
    """The executions the ledger has booked with trade date `day`, in booking order."""
    return [e for e in ledger.events if isinstance(e, ExecutionEvent) and e.trade_date == day]


def failure_text(detail: str) -> str:
    """An anomaly detail for a person: `risk: BAD_TICK` -> `주문 검증: 호가단위에 맞지 않는 … [BAD_TICK]`."""
    kind, _, rest = detail.partition(": ")
    if kind == "calendar":
        return f"휴장일 미확인: 결제일을 셀 수 없어 보내지 않았어요 ({rest})"
    return f"주문 검증: {explain(rest)}" if kind == "risk" else detail


@dataclass(frozen=True)
class Anomaly:
    day: dt.date
    kind: str      # UNKNOWN_ORDER | AVERAGED_FILL | NOTICE_MISMATCH | BROKER_REJECTED | SUBMIT_FAILED | OVERFILL | LATE_FILL
                   # | UNACKED_ORDER (R-103: sent, no answer) | UNACKED_FOUND (found in the broker's list)
                   # | BOOK_FAILED (R-76 v1.93: the ledger refused the fill; nothing was booked, tried again next sync)
    ref: str
    detail: str


@dataclass
class _Tracked:
    client_id: str
    day: dt.date
    ack: OrderAck | None      # None: sent but no answer yet (R-103); found later in the broker's order list
    booked_qty: int = 0
    booked_amount: int = 0
    fills: int = 0


@dataclass
class TradingSession:
    ledger: Ledger
    broker: BrokerGateway
    oms: OrderManager = field(default_factory=OrderManager)
    limits: RiskLimits = field(default_factory=RiskLimits)
    anomalies: list[Anomaly] = field(default_factory=list)
    _by_broker_no: dict[str, _Tracked] = field(default_factory=dict)
    _by_client: dict[str, _Tracked] = field(default_factory=dict)
    _seq: int = 0
    _seq_day: dt.date | None = None
    _broker_orders: list = field(default_factory=list)
    last_balance: BrokerBalance | None = None
    _pending_notices: list = field(default_factory=list)       # fill notices the query has not shown yet
    _seen_notices: set = field(default_factory=set)            # (order_no, time, qty, price) already taken
    _gaps: dict = field(default_factory=dict)                  # order_no -> cumulative state at the last grace sync
    on_submit: object = None  # callable(cid, day, symbol, side, qty, limit) before the broker call
    on_ack: object = None     # callable(cid, ack | None, detail) after it
    on_refused: object = None  # callable(day, symbol, side, qty, limit, detail): refused before anything was stored
    account_open: bool = True  # R-39: a suspended or closed account takes no new orders
    id_prefix: str = "S"       # 주문 ID 키 S20261120-0001: 계좌 접두어 없이 주문일마다 모든 계좌가 한 줄로 세요 (12/2 채번 규칙)
    seq_source: object = None  # callable(day) -> 그날 이미 쓴 가장 큰 주문 순번 (모든 계좌, DB). 없으면 이 세션 안에서만 세요
    on_cancel: object = None  # callable(cid, ack) after the broker took a cancel request
    on_unknown: object = None  # callable(cid, detail): sent, but no usable answer (R-103)
    confirming: bool = False   # a person is settling an unanswered order (audit names it ORDER_CONFIRM)
    before_day: object = None  # callable(day): what must be in the books before the day's orders and fills (R-126)

    @property
    def unacked(self) -> list[str]:
        """R-103: orders sent today with no answer yet. They may be live at the broker, so they keep their
        cash reserved, nothing more is sent until each is found or confirmed not placed, and none is resent."""
        return [cid for cid, t in self._by_client.items() if t.ack is None
                and self.oms.orders[cid].status is OrderStatus.NEW]

    def _open_orders(self):
        closed = (OrderStatus.FILLED, OrderStatus.CANCELED, OrderStatus.REJECTED)
        return [o for o in (self.oms.orders[t.client_id] for t in self._by_client.values())
                if o.status not in closed]

    def open_orders(self) -> list[OpenOrder]:
        return [OpenOrder(o.order_id, o.symbol, Side(o.side), o.qty - o.filled_qty, o.limit_price or None)
                for o in self._open_orders()]

    def capacity(self, symbol: str, ref_price: int, ref_prices: dict[str, int] | None = None):
        return capacity(self.ledger, self.open_orders(), symbol, ref_price, self.limits, ref_prices)

    def restore(self, day: dt.date, client_id: str, symbol: str, side: Side, qty: int, limit_price: int | None,
                ack: OrderAck, cancel_requested: bool = False, booked=None) -> None:
        """Re-track an order placed earlier today by another process, with fills already in the ledger.
        `cancel_requested`: that process asked the broker to cancel it (R-45).
        `booked`: the ledger's executions of `day` in booking order, when the caller restores many orders and
        has read them once (`day_executions`); without it the whole event stream is read for this one order."""
        self.oms.create(client_id, symbol=symbol, side=side, qty=qty, limit_price=limit_price or 0)
        self.oms.on_accepted(client_id)
        t = _Tracked(client_id, day, ack)
        prefix = exec_prefix(day, ack.order_no)
        for e in day_executions(self.ledger, day) if booked is None else booked:
            if e.exec_id.startswith(prefix):
                t.fills += 1
                t.booked_qty += e.qty
                t.booked_amount += e.qty * e.price
                self.oms.on_fill(client_id, e.qty)
        if cancel_requested and self.oms.orders[client_id].status is not OrderStatus.FILLED:
            self.oms.request_cancel(client_id)
        self._by_client[client_id] = t
        self._by_broker_no[ack.order_no] = t

    def submit(self, day: dt.date, symbol: str, side: Side, qty: int,
               limit_price: int | None = None) -> str | None:
        """Returns the client order id, or None if risk or the broker refused it."""
        if self.before_day:    # R-126: a split in effect today changes what can be sold
            self.before_day(day)
        # 그날 DB 최댓값과 이 세션이 이미 쓴 번호(검증에 걸려 DB에 남지 않은 시도 포함) 가운데 큰 쪽 + 1
        used = self._seq if self._seq_day == day else 0
        self._seq = max(self.seq_source(day) if self.seq_source else 0, used) + 1
        self._seq_day = day
        cid = f"{self.id_prefix}{day:%Y%m%d}-{self._seq:04d}"
        def refuse(detail: str) -> None:
            # Nothing of this attempt is stored (its id is used again by the next order), so the
            # anomaly lives only as long as this process. `on_refused` is where it is kept.
            self.anomalies.append(Anomaly(day, "SUBMIT_FAILED", cid, detail))
            if self.on_refused:
                self.on_refused(day, symbol, side, qty, limit_price, detail)

        if self.oms.halted:
            return refuse("kill switch engaged")
        try:
            ref = limit_price or self.broker.get_price(symbol)
        except Exception as exc:
            return refuse(f"price: {exc}")
        try:   # R-10 v1.119: 결제일을 셀 수 없는 날의 주문은 보내지 않아요 (체결되면 원장에 기록하지 못해요)
            self.ledger.calendar.settlement_date(day, self.ledger.settlement_cycle)
        except CalendarNotLoadedError as exc:
            return refuse(f"calendar: {exc}")
        inst = self.ledger.instruments.get(symbol)
        decision = check(self.capacity(symbol, ref), side, qty, self.limits, self.oms.halted,
                         limit_price=limit_price, asset_type=inst.asset_type if inst else None,
                         business_day=self.ledger.calendar.is_business_day(day),
                         account_open=self.account_open)
        self.oms.create(cid, symbol=symbol, side=side, qty=qty, limit_price=limit_price or 0)
        if not decision.ok:
            self.oms.on_rejected(cid)
            return refuse(f"risk: {decision.reason}")
        if self.on_submit:
            self.on_submit(cid, day, symbol, side, qty, limit_price)  # durable intent first
        try:
            ack = self.broker.place_order(symbol, side.value, qty, limit_price)
        except OrderRejected as exc:  # the broker answered no: nothing was placed
            self.oms.on_rejected(cid)
            self.anomalies.append(Anomaly(day, "SUBMIT_FAILED", cid, f"broker: {exc}"))
            if self.on_ack:
                self.on_ack(cid, None, f"broker: {exc}")
            return None
        except Exception as exc:      # R-103: no usable answer. It may be at the broker: never resend it
            self._by_client[cid] = _Tracked(cid, day, None)
            detail = f"{side.value} {symbol} x{qty}: 접수 결과 미확인 ({exc}). 증권사 주문내역에서 찾을 때까지 다음 주문을 멈춰요"
            self.anomalies.append(Anomaly(day, "UNACKED_ORDER", cid, detail))
            if self.on_unknown:
                self.on_unknown(cid, str(exc))
            return cid
        self._accept(cid, day, ack, "")
        return cid

    def _accept(self, cid: str, day: dt.date, ack: OrderAck, detail: str) -> None:
        if self.on_ack:
            self.on_ack(cid, ack, detail)
        self.oms.on_accepted(cid)
        t = self._by_client.get(cid)
        if t is None:
            t = self._by_client[cid] = _Tracked(cid, day, ack)
        t.ack = ack
        self._by_broker_no[ack.order_no] = t

    def restore_unacked(self, day: dt.date, client_id: str, symbol: str, side: Side, qty: int,
                        limit_price: int | None) -> None:
        """Re-track an order another process sent with no answer recorded (it died around the broker call,
        or the answer was lost). Same as a fresh unknown answer: cash stays reserved until it is found."""
        self.oms.create(client_id, symbol=symbol, side=side, qty=qty, limit_price=limit_price or 0)
        self._by_client[client_id] = _Tracked(client_id, day, None)
        self.anomalies.append(Anomaly(day, "UNACKED_ORDER", client_id,
                                      f"{side.value} {symbol} x{qty}: 접수 결과 미기록, 증권사 주문내역 확인 필요"))

    def _claim(self, day: dt.date, b) -> str | None:
        """R-103: a broker order MiniSTP does not track may be one of its own unanswered orders. It is taken
        only when exactly one unanswered order and exactly one untracked broker order match on symbol,
        side and quantity, so two look-alike orders are never guessed between; a person confirms those."""
        mine = [cid for cid in self.unacked if (o := self.oms.orders[cid]).symbol == b.symbol
                and o.side == b.side and o.qty == b.qty]
        if len(mine) != 1:
            return None
        twins = [x for x in self._broker_orders if x.order_no not in self._by_broker_no
                 and (x.symbol, x.side, x.qty) == (b.symbol, b.side, b.qty)]
        if len(twins) != 1:
            return None
        cid = mine[0]
        self._accept(cid, day, OrderAck(b.order_no, b.org_no), "증권사 주문내역에서 찾음")
        self.anomalies.append(Anomaly(day, "UNACKED_FOUND", cid, f"주문번호 {b.order_no}로 확인"))
        return cid

    def confirm_unacked(self, day: dt.date, client_id: str, order_no: str | None) -> None:
        """A person settles an unanswered order (R-103): `order_no` is the broker's number for it, or None
        when the broker has no such order (then it is closed as refused, and may be sent again as a new one)."""
        self.confirming = True
        try:
            self._confirm(day, client_id, order_no)
        finally:
            self.confirming = False

    def _confirm(self, day: dt.date, client_id: str, order_no: str | None) -> None:
        t = self._by_client.get(client_id)
        if t is None or t.ack is not None or self.oms.orders[client_id].status is not OrderStatus.NEW:
            raise InvalidTransition(f"{client_id}: 결과를 기다리는 주문이 아니에요")
        known = {b.order_no: b for b in self.broker.daily_orders(day)}
        o = self.oms.orders[client_id]
        if order_no is None:
            alike = [b for n, b in known.items() if n not in self._by_broker_no
                     and (b.symbol, b.side, b.qty) == (o.symbol, o.side, o.qty)]
            if alike:
                raise InvalidTransition(f"{client_id}: 증권사 주문내역에 같은 모양의 주문이 있어요 "
                                        f"({', '.join(b.order_no for b in alike)}). 그 번호로 확인해 주세요")
            self.oms.on_rejected(client_id)
            if self.on_ack:
                self.on_ack(client_id, None, "broker: 증권사 주문내역에 없음 (사람이 확인)")
            return
        b = known.get(order_no)
        if b is None:
            raise InvalidTransition(f"{client_id}: 오늘 증권사 주문내역에 {order_no}이(가) 없어요")
        if order_no in self._by_broker_no:
            raise InvalidTransition(f"{client_id}: {order_no}은(는) 이미 다른 주문 {self._by_broker_no[order_no].client_id}이에요")
        if (b.symbol, b.side, b.qty) != (o.symbol, o.side, o.qty):
            raise InvalidTransition(f"{client_id}: {order_no}은(는) {b.side} {b.symbol} x{b.qty}라 "
                                    f"{o.side} {o.symbol} x{o.qty}와 달라요")
        self._accept(client_id, day, OrderAck(order_no, b.org_no), "사람이 증권사 주문내역에서 확인")

    def executions_of(self, client_id: str) -> list[str]:
        t = self._by_client[client_id]
        if t.ack is None:
            return []
        return [f"{exec_prefix(t.day, t.ack.order_no)}{i}" for i in range(1, t.fills + 1)]

    def find(self, ref: str) -> str:
        """An order of this session by client id (`S20261124-0003`), its number (`3`) or the broker's
        order number (`0000012345`)."""
        ref = ref.strip()
        if ref in self._by_client:
            return ref
        if ref in self._by_broker_no:
            return self._by_broker_no[ref].client_id
        if ref.isdigit():
            hits = [cid for cid in self._by_client if cid.rsplit("-", 1)[-1].lstrip("0") == ref.lstrip("0")]
            if len(hits) == 1:
                return hits[0]
        raise KeyError(ref)

    def cancel(self, client_id: str) -> None:
        """R-45: cancel the whole unfilled rest. The broker is asked first; the order becomes
        `CANCEL_PENDING` only once the broker took the request, and `CANCELED` when a sync sees
        the broker's confirmed quantity. A refused request leaves the order as it was."""
        o = self.oms.orders[client_id]
        if self._by_client[client_id].ack is None:
            raise InvalidTransition(f"{client_id}: 접수 결과를 아직 몰라서 취소할 수 없어요. 증권사 주문내역에서 먼저 확인해요")
        if o.status not in (OrderStatus.SUBMITTED, OrderStatus.PARTIALLY_FILLED):
            raise InvalidTransition(f"{client_id}: {o.status} 상태라 취소할 수 없어요")
        self.broker.cancel_order(self._by_client[client_id].ack)
        self.oms.request_cancel(client_id)
        if self.on_cancel:
            self.on_cancel(client_id, self._by_client[client_id].ack)

    def sync(self, day: dt.date, notices=(), gap: str = "now") -> list[str]:
        """Book fills the broker reports. Returns new execution ids.

        R-76 (v1.76): a fill notice carries one fill's own quantity and price, so it is booked as that
        fill, in the order notices arrive, once the broker's cumulative state (`daily_orders`) shows it.
        A notice the cumulative state does not show yet waits for the next sync. What the cumulative
        state shows beyond the notices (a lost notice, or no feed at all) is a gap, booked depending
        on `gap`: `now` books it, `hold` leaves it (a notice is probably on its way), and `grace` books
        it only if the same gap was already there at the previous `grace` sync.

        A gap is one execution at its price. When it holds several prices (the amount is not a whole
        price per share) the broker's total is still what the books must match, so it is booked as two
        executions at the two whole prices around the average whose amounts add up to it exactly, and
        flagged `AVERAGED_FILL`. Before v1.76 such a gap was never booked (`ODD_FILL_PRICE`).
        Running this any number of times never books a fill twice."""
        if self.before_day:    # R-126: a sell in the new shares takes its cost from the new share count
            self.before_day(day)
        for n in notices:
            key = (n.order_no, n.time, n.qty, n.price)
            if key not in self._seen_notices:
                self._seen_notices.add(key)
                self._pending_notices.append(n)
        booked = []
        self._broker_orders = unique_orders(self.broker.daily_orders(day))   # one row per order (v1.95)
        by_no = {b.order_no: b for b in self._broker_orders}
        for b in self._broker_orders:        # R-103 first: a notice may belong to an order found only now
            if b.order_no not in self._by_broker_no and self.unacked:
                self._claim(day, b)
        # 1. notices, in the order they arrived (moving-average cost depends on it), as far as the
        #    cumulative state covers them; a notice the query has not caught up with waits, and so do
        #    later notices of the same order
        waiting: set[str] = set()
        for n in list(self._pending_notices):
            b, t = by_no.get(n.order_no), self._by_broker_no.get(n.order_no)
            if b is not None and t is None:             # not MiniSTP's order: the loop below flags it
                self._pending_notices.remove(n)
                continue
            if b is None or n.order_no in waiting:
                waiting.add(n.order_no)
                continue
            dq, da = b.filled_qty - t.booked_qty, b.filled_amount - t.booked_amount
            if n.qty > dq:
                waiting.add(n.order_no)                 # the query has not caught up yet
                continue
            rest_q, rest_a = dq - n.qty, da - n.qty * n.price
            if n.qty <= 0 or n.price <= 0 or rest_a < 0 or (rest_q == 0) != (rest_a == 0) or rest_a < rest_q:
                self._pending_notices.remove(n)
                self.anomalies.append(Anomaly(day, "NOTICE_MISMATCH", b.order_no,
                                              f"notice {n.qty}@{n.price} vs +{dq} shares for {da} won"))
                continue
            exec_id = self._book(day, t, b, n.qty, n.price)
            if exec_id is None:                         # the ledger refused it: the notice waits with its order
                waiting.add(n.order_no)
                continue
            self._pending_notices.remove(n)
            booked.append(exec_id)
        for b in self._broker_orders:
            t = self._by_broker_no.get(b.order_no)
            if t is None:
                if not any(a.kind == "UNKNOWN_ORDER" and a.ref == b.order_no for a in self.anomalies):
                    self.anomalies.append(Anomaly(day, "UNKNOWN_ORDER", b.order_no,
                                                  f"{b.side} {b.symbol} x{b.qty} placed outside MiniSTP"))
                continue
            o = self.oms.orders[t.client_id]
            # 2. what the notices do not explain
            dq, da = b.filled_qty - t.booked_qty, b.filled_amount - t.booked_amount
            if dq > 0 and not any(n.order_no == b.order_no for n in self._pending_notices):
                seen = self._gaps.get(b.order_no)
                if gap == "grace":
                    self._gaps[b.order_no] = (b.filled_qty, b.filled_amount)
                if gap == "now" or (gap == "grace" and seen == (b.filled_qty, b.filled_amount)):
                    price, odd = divmod(da, dq)
                    if price <= 0 or da <= 0:
                        if not any(a.kind == "NOTICE_MISMATCH" and a.ref == b.order_no for a in self.anomalies):
                            self.anomalies.append(Anomaly(day, "NOTICE_MISMATCH", b.order_no,
                                                          f"+{dq} shares for {da} won cannot be booked"))
                    elif odd:
                        # several prices inside one increase and no notice to tell them apart
                        first = self._book(day, t, b, dq - odd, price)
                        second = self._book(day, t, b, odd, price + 1) if first else None
                        booked += [x for x in (first, second) if x]
                        if first:
                            self.anomalies.append(Anomaly(
                                day, "AVERAGED_FILL", b.order_no,
                                f"+{dq} shares for {da} won booked as {dq - odd}@{price} + {odd}@{price + 1}"))
                    elif (exec_id := self._book(day, t, b, dq, price)):
                        booked.append(exec_id)
            done = b.filled_qty + b.canceled_qty + b.rejected_qty
            if b.canceled_qty and done == o.qty and o.status is not OrderStatus.CANCELED \
                    and t.booked_qty == b.filled_qty:
                if o.status is not OrderStatus.CANCEL_PENDING:
                    self.oms.request_cancel(t.client_id)  # canceled from outside (e.g. HTS)
                self.oms.on_cancel_confirmed(t.client_id, b.canceled_qty + b.rejected_qty)
            elif b.rejected_qty and not b.filled_qty and o.status is OrderStatus.SUBMITTED:
                self.oms.on_rejected(t.client_id)
                self.anomalies.append(Anomaly(day, "BROKER_REJECTED", b.order_no, "rejected by exchange"))
        return booked

    def _book(self, day: dt.date, t: "_Tracked", b, qty: int, price: int) -> str | None:
        """Book one fill in the ledger and then in the order's history. Returns its execution id, or None when
        the ledger refused it (R-76, v1.93).

        The ledger comes first. Before v1.93 the order's history took the fill first, so a fill the ledger
        refused (a settlement date past the verified holiday calendar, an instrument it does not know, a sell
        of shares it does not hold) stayed in the history unbooked, and the next sync saw the same fill again
        as an overfill and engaged the kill switch. Now a refused fill changes nothing: it is flagged
        `BOOK_FAILED` once, the day's recon shows the missing quantity, and every sync tries it again."""
        o = self.oms.orders[t.client_id]
        if o.filled_qty + qty > o.qty or o.status in (OrderStatus.NEW, OrderStatus.REJECTED, OrderStatus.REPLACED):
            try:                                   # a real overfill (R-42) or a fill of an order that is not live:
                self.oms.on_fill(t.client_id, qty)  # the order's history refuses it, and nothing reaches the ledger
            except OverfillError as exc:
                self.anomalies.append(Anomaly(day, "OVERFILL", b.order_no, str(exc)))
                raise
        exec_id = f"{exec_prefix(day, b.order_no)}{t.fills + 1}"
        try:
            self.ledger.execute(exec_id, day, b.symbol, Side(b.side), qty, price)
        except LedgerHaltedError:                  # the event is in memory but not stored: the process must stop
            raise
        except (ValueError, LookupError) as exc:   # a rule of the ledger said no before anything was booked
            detail = f"{exec_id} {b.side} {b.symbol} {qty}@{price} 원장 반영 실패: {exc}"
            if not any(a.kind == "BOOK_FAILED" and a.detail == detail for a in self.anomalies):
                self.anomalies.append(Anomaly(day, "BOOK_FAILED", b.order_no, detail))
            return None
        self.oms.on_fill(t.client_id, qty)
        t.fills += 1
        late = self.ledger.events[-1]
        if isinstance(late, LateExecutionEvent):   # R-78: kept in the recon snapshot with the run
            self.anomalies.append(Anomaly(day, "LATE_FILL", b.order_no,
                                          f"{exec_id} booked on {late.booked_on}: {day} was already closed"))
        t.booked_qty += qty
        t.booked_amount += qty * price
        return exec_id

    def reconcile(self, day: dt.date, extra: list[ReconItem] | tuple = ()) -> list[ReconResult]:
        """R-70~71: positions, book cost, cash and today's filled quantity. `extra`: 다른 자산의 항목 (채권, R-142)."""
        bal = self.last_balance = self.broker.get_balance()
        items = recon_items(self.ledger, bal)
        broker_qty = sum(b.filled_qty for b in unique_orders(self.broker.daily_orders(day)))
        mine = sum(e.qty for e in self.ledger.events
                   if isinstance(e, ExecutionEvent) and e.trade_date == day)
        items.append(ReconItem("EXEC_QTY", day.isoformat(), mine, broker_qty))
        return reconcile(day, items + list(extra))
