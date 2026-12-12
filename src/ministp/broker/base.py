"""Broker-neutral view of an account, and its mapping to reconciliation items (spec R-70~71)."""
import datetime as dt
from dataclasses import dataclass
from typing import Protocol

from ..ledger import Ledger
from ..recon import ReconItem


@dataclass(frozen=True)
class BrokerPosition:
    symbol: str
    qty: int
    purchase_amount: int  # 매입금액 (수수료 제외)


@dataclass(frozen=True)
class BrokerBalance:
    positions: dict[str, BrokerPosition]
    cash_d0: int         # 예수금 (결제 완료분)
    cash_projected: int  # 결제 후 예상 예수금 (현재 D+2)
    raw: tuple[dict, ...] = ()  # 원본 응답 (broker_snapshots 저장용)


@dataclass(frozen=True)
class OrderAck:
    order_no: str   # 주문번호 (ODNO)
    org_no: str     # 주문조직번호 (KRX_FWDG_ORD_ORGNO), needed to cancel


@dataclass(frozen=True)
class BrokerOrder:
    """One order as the broker reports it today (cumulative)."""
    order_no: str
    symbol: str
    side: str            # "BUY" | "SELL"
    qty: int
    filled_qty: int
    filled_amount: int   # 총체결금액
    canceled_qty: int
    rejected_qty: int
    org_no: str = ""     # 주문조직번호, so an order found only in this list (R-103) can still be canceled


@dataclass(frozen=True)
class BrokerBondOrder:
    """채권 주문 하나의 오늘 상태 (누계). 수량은 액면, 가격은 액면 10,000원당 원(소수라 글자 그대로)."""
    order_no: str
    symbol: str
    side: str            # "BUY" | "SELL"
    face: int
    price: str
    filled_face: int
    canceled_face: int = 0


@dataclass(frozen=True)
class BrokerBondFill:
    """채권 체결 한 건. 세금은 증권사가 뗀 금액(매도 때 보유기간 이자의 원천징수)이고, 모르면 None."""
    order_no: str
    seq: int             # 그 주문 안의 체결 순번 (1부터)
    face: int
    price: str
    tax: int | None = None


class BrokerError(RuntimeError):
    """The broker did not give a usable answer to a query (no connection, a timeout, an error answer).
    Nothing was changed at the broker, so asking again later is safe. `run` keeps going on these."""


def unique_orders(orders) -> list:
    """One row per order number, the last one seen (R-70). A paged order list can hand the same order out
    twice when orders arrive between two pages; counted twice it would double the day's filled quantity."""
    return list({o.order_no: o for o in orders}.values())


class OrderRejected(Exception):
    """The broker answered and said no: nothing was placed. Safe to send again as a new order (by a person)."""

    def __init__(self, message: str, code: str = ""):
        super().__init__(message)
        self.code = code      # broker message code, e.g. KIS msg_cd (EGW00201 = 호출 제한)


class OrderOutcomeUnknown(Exception):
    """No usable answer to an order (timeout, connection drop, 5xx, unreadable body): it may or may not be
    at the broker. Never send it again automatically; find it in the broker's order list first (R-103)."""


@dataclass(frozen=True)
class IndexQuote:
    """업종지수 현재값 (R-119). 지수는 소수라 받은 글자 그대로 둬요(부동소수로 바꾸지 않음)."""
    code: str
    value: str           # 현재지수
    change: str          # 전일 대비 (부호 포함)
    rate: str            # 등락률 % (부호 포함)


class BrokerGateway(Protocol):
    def get_balance(self) -> BrokerBalance: ...
    def get_price(self, symbol: str) -> int: ...
    def place_order(self, symbol: str, side: str, qty: int, limit_price: int | None) -> OrderAck:
        """Raises OrderRejected when the broker said no, OrderOutcomeUnknown when there was no usable answer."""
        ...
    def cancel_order(self, ack: OrderAck) -> None: ...
    def daily_orders(self, day: dt.date) -> list[BrokerOrder]: ...


class BondGateway(Protocol):
    """장내채권을 받는 증권사 연결 (R-140). 주식 연결(BrokerGateway)에 더해 이 다섯을 가지면 채권 주문·대사를 해요."""
    def place_bond_order(self, symbol: str, side: str, face: int, price: str) -> OrderAck: ...
    def cancel_bond_order(self, ack: OrderAck) -> None: ...
    def bond_orders(self, day: dt.date) -> list[BrokerBondOrder]: ...
    def bond_fills(self, day: dt.date) -> list[BrokerBondFill]: ...
    def bond_faces(self) -> dict[str, int]:
        """보유 액면 (종목번호 -> 액면)."""
        ...
    def get_bond_price(self, symbol: str) -> str: ...


def trades_bonds(broker) -> bool:
    return all(hasattr(broker, m) for m in ("place_bond_order", "bond_orders", "bond_fills", "bond_faces",
                                            "get_bond_price"))


def recon_items(ledger: Ledger, broker: BrokerBalance) -> list[ReconItem]:
    """Position, book cost and cash items for every symbol on either side."""
    items = []
    internal = ledger.positions()
    for sym in sorted(set(internal) | set(broker.positions)):
        mine = internal.get(sym)
        theirs = broker.positions.get(sym)
        items.append(ReconItem("POSITION_QTY", sym, mine.qty if mine else 0,
                               theirs.qty if theirs else 0))
        items.append(ReconItem("BOOK_COST", sym, ledger.broker_book_cost(sym) if mine else 0,
                               theirs.purchase_amount if theirs else 0))
    items.append(ReconItem("CASH_D0", "", ledger.cash_balance(), broker.cash_d0))
    items.append(ReconItem("CASH_PROJECTED", "", ledger.projected_cash(), broker.cash_projected))
    return items
