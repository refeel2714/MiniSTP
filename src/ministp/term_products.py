"""단기금융 (R-164): RP·발행어음·CP·전단채·CD 상품과 계약.

증권 계좌에 담기지만 한국투자증권 Open API에 주문이 없는 상품이에요. 증권사 화면·지점에서 가입한 것을 원장에 등록하면
그 순간 전표가 되고(D10), 일 마감이 매일 이자를 잡고 만기가 되면 원금과 이자를 받아요.

- 상품(term_products): 증권사가 파는 상품 하나. 상품 ID는 M + 네 자리. 한 번 등록하면 고치지 않아요.
- 계약: 상품에 가입한 것 하나. 계약번호(T + 네 자리, 계좌마다)로 원장 이벤트에 남아요. 금리형(RP·발행어음)은 원금 × 연 이율
  × 날수 ÷ 365, 할인형(CP·전단채·CD)은 만기 액면 − 매입금액을 날수로 고르게 나눠 이자를 쌓아요.
- 원천징수는 법인세 14% + 지방소득세 1.4%를 기본으로 추정해요. 증권사 거래내역과 다르면 상환할 때 실제 금액을 적어요.
- 장부: 계약은 계좌의 기본 장부에 실려요(장부를 고르는 것은 뒤에).
- MMF (R-167): 좌수로 사고팔아요. 가입할 때 산 좌수를 적고, 기준가(1,000좌당)를 넣으면 평가금액과 장부금액의 차이를
  평가조정(1210)과 평가손익으로 잡아요. 환매는 좌수와 받은 세전 금액을 적어요. 법인은 다음 날 기준가로 환매돼요.
"""
import datetime as dt
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from . import asset_catalog, audit
from .ledger import TermError, TermHolding, fund_cost, interest_withholding

KIND_NAMES = {"RP": "RP", "NOTE": "발행어음", "MMF": "MMF", "BILL": "CP·전단채·CD"}
KIND_WORDS = {"RP": "RP", "NOTE": "NOTE", "발행어음": "NOTE", "MMF": "MMF", "BILL": "BILL", "CP": "BILL", "전단채": "BILL",
              "CD": "BILL"}


@dataclass(frozen=True)
class TermProduct:
    product_id: str
    asset_type: str
    name: str
    inst_id: str | None

    @property
    def kind_name(self) -> str:
        return KIND_NAMES[self.asset_type]


def products(conn) -> dict[str, TermProduct]:
    return {r[0]: TermProduct(*r) for r in conn.execute(
        "select product_id, asset_type, name, inst_id from term_products order by product_id")}


def register(conn, kind: str, name: str, by: str, inst_id: str | None = None) -> TermProduct:
    """상품 등록. `kind`는 RP·발행어음(NOTE)·CP(BILL) 가운데 하나."""
    asset = KIND_WORDS.get(kind.strip().upper()) or KIND_WORDS.get(kind.strip())
    if asset is None or asset not in {t.value for t in asset_catalog.term_types()}:
        raise TermError(f"단기금융 상품 유형은 RP·발행어음·MMF·CP 가운데 하나예요: {kind}")
    if not name.strip():
        raise TermError("상품명이 비어 있어요")
    last = conn.execute("select max(product_id) from term_products").fetchone()[0]
    pid = f"M{int(last[1:]) + 1 if last else 1:04d}"
    conn.execute("insert into term_products (product_id, asset_type, name, inst_id, created_by) values (%s, %s, %s, %s, %s)",
                 (pid, asset, name.strip(), inst_id or None, by))
    audit.record(conn, "TERM_PRODUCT", target=pid, detail={"kind": asset, "name": name.strip(), "inst": inst_id or None})
    return TermProduct(pid, asset, name.strip(), inst_id or None)


def parse_rate(text: str | None) -> Decimal:
    try:
        rate = Decimal((text or "0").strip().rstrip("%"))
    except InvalidOperation:
        raise TermError(f"이율은 숫자예요(예: 3.1): {text}") from None
    if not rate.is_finite() or rate < 0 or rate > 100:
        raise TermError(f"이율은 0~100 사이의 연 %예요: {text}")
    return rate


def next_holding_id(ledger) -> str:
    return f"T{len(ledger.term_holdings()) + 1:04d}"


def place(books, conn, day: dt.date, product_id: str, amount: int, rate: str | None = None,
          maturity: dt.date | None = None, maturity_amount: int | None = None,
          holding_id: str | None = None, units: int | None = None) -> TermHolding:
    """가입(또는 만기 없는 계약에 추가 입금). 할인형(CP 등)은 이율 대신 만기 액면을, MMF는 산 좌수를 받아요."""
    product = products(conn).get(product_id.strip().upper())
    if product is None:
        raise TermError(f"등록되지 않은 상품이에요: {product_id}. 상품을 먼저 등록해 주세요")
    if product.asset_type == "MMF":
        if not units or rate or maturity is not None or maturity_amount is not None:
            raise TermError("MMF는 산 좌수를 넣고 이율·만기는 비워요 (가입 확인서의 좌수)")
    elif units is not None:
        raise TermError(f"{product.kind_name}은 좌수가 아니라 금액으로 넣어요")
    elif product.asset_type == "BILL":
        if maturity is None or maturity_amount is None or rate:
            raise TermError("CP·전단채·CD는 만기일과 만기 액면을 넣고 이율은 비워요 (할인해서 사고 만기에 액면을 받아요)")
    elif maturity_amount is not None:
        raise TermError(f"{product.kind_name}은 만기 액면이 아니라 연 이율로 넣어요")
    ledger = books.ledger
    hid = (holding_id or next_holding_id(ledger)).strip().upper()
    existing = ledger.term_holdings().get(hid)
    if existing is not None and holding_id is None:
        raise TermError(f"계약번호 {hid}가 이미 있어요")
    h = ledger.place_term(day, hid, product.product_id, amount, parse_rate(rate), maturity, maturity_amount,
                          units if product.asset_type == "MMF" else None)
    _log(books, "place", hid, day, amount=amount, units=units, rate=rate, maturity=maturity)
    return h


def _log(books, what: str, holding_id: str, day: dt.date, **detail) -> None:
    """화면·명령 창에서 사람이 한 단기금융 기록을 감사 로그에 남겨요 (일 마감의 자동 상환·이자는 남기지 않아요)."""
    audit.record(books.conn, "TERM_RECORD", account_id=books.account_id, target=holding_id,
                 detail={"what": what, "date": day, **detail})


def set_rate(books, day: dt.date, holding_id: str, text: str) -> TermHolding:
    """수시 계약의 약정 이율 변경 (그날부터의 이자)."""
    hid = holding_id.strip().upper()
    h = books.ledger.set_term_rate(day, hid, parse_rate(text))
    _log(books, "rate", hid, day, rate=text)
    return h


def parse_price(text: str | None) -> Decimal:
    """MMF 기준가 (1,000좌당 원, 소수 둘째 자리까지 쓰는 게 보통이에요)."""
    try:
        price = Decimal((text or "").strip().replace(",", ""))
    except InvalidOperation:
        raise TermError(f"기준가는 1,000좌당 금액이에요(예: 1023.45): {text}") from None
    if not price.is_finite() or price <= 0:
        raise TermError(f"기준가는 0보다 커야 해요: {text}")
    return price


def price(books, day: dt.date, holding_id: str, text: str) -> tuple[TermHolding, int]:
    """MMF 기준가 반영: (계약, 이번에 잡은 평가손익)."""
    hid = holding_id.strip().upper()
    got = books.ledger.price_term(day, hid, parse_price(text))
    _log(books, "price", hid, day, price=text)
    return got


def redeem_fund(books, day: dt.date, holding_id: str, units: int | None, proceeds: int,
                tax: int | None = None) -> tuple[TermHolding, int, int]:
    """MMF 환매: `units` 좌(비우면 전부)를 팔아 세전 `proceeds`원을 받았어요. (계약, 환매 손익, 원천징수)."""
    ledger = books.ledger
    hid = holding_id.strip().upper()
    h = ledger.term_holdings().get(hid)
    if h is None or h.closed_on or not h.is_fund:
        raise TermError(f"{hid}는 보유 중인 MMF 계약이 아니에요")
    units = h.units if units is None else units
    if proceeds <= 0:
        raise TermError("받은 환매 대금(세전)은 0보다 커요")
    if units <= 0 or units > h.units:
        raise TermError(f"환매 좌수는 1좌부터 남은 {h.units:,}좌까지예요")
    cost = fund_cost(h, units)
    gain = proceeds - cost
    tax = interest_withholding(max(gain, 0)) if tax is None else tax
    h = ledger.redeem_term(day, hid, cost, gain, tax, units)
    _log(books, "fund-redeem", hid, day, units=units, proceeds=proceeds, tax=tax)
    return h, gain, tax


def interest_due_on(h: TermHolding, day: dt.date) -> int:
    """`day`에 계약을 끝내면 받을 세전 이자의 기본값: 가입일부터 전날까지(만기면 만기까지) 약정대로 붙은 이자 − 이미 받은 이자."""
    upto = day if h.maturity is not None and day >= h.maturity else day - dt.timedelta(days=1)
    return max(h.interest_through(upto) - h.received, 0)


def redeem(books, day: dt.date, holding_id: str, principal: int | None = None, interest: int | None = None,
           tax: int | None = None, logged: bool = True) -> tuple[TermHolding, int, int]:
    """상환·해지·일부 출금. 원금을 비우면 전부, 이자를 비우면 약정대로 붙은 이자(중도 해지 이율이 다르면 실제 금액을 적어요),
    세금을 비우면 기본 원천징수. (계약, 세전 이자, 원천징수)를 돌려줘요."""
    ledger = books.ledger
    hid = holding_id.strip().upper()
    h = ledger.term_holdings().get(hid)
    if h is None or h.closed_on:
        raise TermError(f"{hid}는 보유 중인 단기금융 계약이 아니에요")
    if h.is_fund:
        raise TermError(f"{hid}는 MMF라 좌수와 받은 금액으로 환매해요")
    principal = h.principal if principal is None else principal
    if interest is None:
        interest = interest_due_on(h, day) if principal == h.principal else 0
    tax = interest_withholding(interest) if tax is None else tax
    h = ledger.redeem_term(day, hid, principal, interest, tax)
    if logged:
        _log(books, "redeem", hid, day, principal=principal, interest=interest, tax=tax)
    return h, interest, tax


def daily(books, day: dt.date) -> list[str]:
    """일 마감의 단기금융 처리 (R-164): 만기가 된 계약은 원금과 약정 이자를 받고(원천징수는 추정), 남은 계약은 그날까지
    이자를 잡아요. 한 일을 문장으로 돌려줘요."""
    ledger, notes = books.ledger, []
    for hid, h in ledger.term_holdings(open_only=True).items():
        if h.maturity is not None and day >= h.maturity:
            _, gross, tax = redeem(books, day, hid, logged=False)
            notes.append(f"단기금융 만기 {hid}: 원금 {h.principal:,}원과 이자 {gross:,}원(원천징수 {tax:,}원 추정)을 받았어요. "
                         "증권사 거래내역과 다르면 수동 조정으로 맞춰 주세요.")
    accrued = ledger.accrue_terms(day)
    if accrued:
        notes.append(f"단기금융 이자 발생 {len(accrued)}건, {sum(accrued.values()):,}원을 잡았어요.")
    stale = [hid for hid, h in ledger.term_holdings(open_only=True).items() if h.is_fund and h.priced_on != day]
    if stale:   # R-167: MMF 기준가는 받아 올 곳이 없어 사람이 넣어요
        notes.append(f"MMF {len(stale)}건({', '.join(stale)})은 오늘 기준가가 없어 마지막 기준가로 평가돼 있어요. "
                     "증권사 기준가를 단기금융 화면에 넣어 주세요.")
    return notes


__all__ = ["KIND_NAMES", "TermProduct", "daily", "interest_due_on", "next_holding_id", "parse_price", "parse_rate",
           "place", "price", "products", "redeem", "redeem_fund", "register", "set_rate"]
