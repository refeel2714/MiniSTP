"""장부별 채권 원장 (R-144~R-146): 계좌 원장의 채권 이벤트를 장부(보유 목적)마다의 보유와 전표로 나눠요.

`allocation.book_ledger`가 계좌 이벤트를 차례로 읽으며 여기 함수를 불러요. 장부마다 작은 원장(`Ledger`) 하나가 그
장부의 채권만 들고 계좌 원장과 같은 규칙(R-135~R-139)으로 계산해요. 그래서 FVPL 장부의 전표는 계좌 전표와 같은
모양이고, 장부가 하나뿐이면 금액도 같아요.

- 체결은 주문이 정한 장부 하나의 몫이에요(`bond_orders.book_id`, 없으면 기본 장부).
- 이자 발생은 장부마다 자기 액면의 누적 목표로 잡아요. 이표와 세금은 계좌가 받은 금액을 장부의 받을 이표 비율로
  나눠요(큰 나머지 순, 합이 계좌와 같아요). 그래서 예치금은 언제나 계좌 합 = 장부 합이에요.
- 상각후원가(AC)·FVOCI 장부는 그 위에 덧붙여요: 매수 수수료를 원가에 넣고, 유효이자율 이자수익(R-143)과 표면이자의
  차이를 채무증권 장부금액에 더하거나 빼요(상각). AC는 평가하지 않고, FVOCI는 상각후원가와 공정가치의 차이를
  기타포괄손익(3130)에 잡았다가 다음 평가 때 되돌려요. 처분손익은 체결금액 − 상각후원가이고 당기손익이에요.
"""
import datetime as dt
from dataclasses import dataclass, field
from decimal import Decimal

from . import asset_rules, bond_amortization, bonds
from .instruments import AssetType

ASSET_CODE = {"FVPL": "1300", "FVOCI": "1320", "AC": "1340"}     # 채무증권 장부금액 계정
EIR_PURPOSES = frozenset({"AC", "FVOCI"})                         # 유효이자율로 이자수익을 잡는 보유 목적
FVOCI_ADJ, FVOCI_OCI, INTEREST_INCOME, GAIN, LOSS, COMMISSION = "1330", "3130", "4040", "4060", "5060", "5030"


@dataclass
class BondBooks:
    """`BookLedger`에 딸린 채권 쪽 상태."""
    subs: dict = field(default_factory=dict)            # 장부 -> 그 장부의 채권만 든 작은 원장
    order_books: dict = field(default_factory=dict)     # 채권 주문번호 -> 장부 (주문이 정한 것)
    exec_books: dict = field(default_factory=dict)      # 체결 ID -> 장부
    issues: dict = field(default_factory=dict)          # 종목 -> (BondIssue, 현금흐름표)
    overlay: dict = field(default_factory=dict)         # (장부, 종목) -> 원가에 넣은 수수료 + 누적 상각 (AC·FVOCI)
    basis: dict = field(default_factory=dict)           # (장부, 종목) -> EirBasis
    mirror: object = None                               # 계좌의 채권 이벤트만 다시 밟는 작은 원장 (그 시점의 계좌 보유)
    last_valuation: dict = field(default_factory=dict)  # FVOCI 장부 -> 다음 평가 때 되돌릴 줄
    realized: dict = field(default_factory=dict)        # 장부 -> 채권 처분손익 누계

    def position(self, book: str, symbol: str):
        sub = self.subs.get(book)
        return sub.bond_position(symbol) if sub is not None else None

    def faces(self) -> dict[str, dict[str, int]]:
        """장부 -> 종목 -> 보유 액면."""
        return {b: {s: p.face for s, p in sub.bond_positions().items() if p.face} for b, sub in self.subs.items()}

    def cost(self, book: str, symbol: str) -> int:
        """장부금액 (경과이자 제외). AC·FVOCI는 상각후원가."""
        p = self.position(book, symbol)
        return (p.book_cost if p else 0) + self.overlay.get((book, symbol), 0)


def split(total: int, weights: dict[str, int]) -> dict[str, int]:
    """`total`을 가중치 비율로 나눠요. 원 미만은 큰 나머지 순(같으면 장부 번호 순)으로 1원씩. 합은 언제나 `total`."""
    whole = sum(weights.values())
    if whole <= 0:
        return dict.fromkeys(weights, 0)
    out = {k: total * w // whole for k, w in weights.items()}
    rest = total - sum(out.values())
    for k in sorted(weights, key=lambda k: (-(total * weights[k] % whole), k))[:rest]:
        out[k] += 1
    return out


def _sub(bb: BondBooks, ledger, book: str):
    from .ledger import Ledger
    if book not in bb.subs:
        bb.subs[book] = Ledger(ledger.calendar, ledger.fees, ledger.instruments, ledger.settlement_cycle,
                               ledger.sell_cost_v2_from)
    return bb.subs[book]


def _flows(bb: BondBooks, conn, symbol: str):
    if symbol not in bb.issues:
        from . import bond_issues
        bb.issues[symbol] = bond_issues.load(conn, symbol)
    return bb.issues[symbol]


def _mapped(entry, purpose: str) -> list[list]:
    """작은 원장의 전표 줄을 [계정코드, 차변, 대변]으로. AC·FVOCI 장부는 채무증권 계정을 바꿔요."""
    asset = ASSET_CODE[purpose]
    return [[asset if ln.account.code == "1300" else ln.account.code, ln.debit, ln.credit] for ln in entry.lines]


def _net(lines: list[list]) -> tuple[tuple[str, int, int], ...]:
    """같은 계정의 줄을 합쳐 한쪽으로만 남겨요 (금액이 0이면 뺌). 처음 나온 순서."""
    total: dict[str, int] = {}
    for code, dr, cr in lines:
        total[code] = total.get(code, 0) + dr - cr
    return tuple((c, max(v, 0), max(-v, 0)) for c, v in total.items() if v)


def book_of(bb: BondBooks, exec_id: str, default: str | None) -> str | None:
    return bb.order_books.get(exec_id.rsplit("-", 1)[0]) or default


def apply(bb: BondBooks, conn, ledger, ev, books: dict, default: str | None) -> list[tuple]:
    """계좌의 채권 이벤트(또는 평가·결제 이벤트) 하나를 장부에 반영하고 장부 전표
    [(장부, 날짜, 전표 유형, 참조, 종목, 줄)]을 돌려줘요. 줄은 (계정코드, 차변, 대변)."""
    from .ledger import (BondAccrualEvent, BondCouponEvent, BondExecutionEvent, BondRedemptionEvent, RevaluationEvent,
                         SettlementEvent, Side)
    out: list[tuple] = []

    def emit(book, sub, start, symbol, change=None):
        purpose = books[book].purpose
        for e in sub.journal[start:]:
            if e.kind == "SETTLEMENT":       # 결제 전표는 장부 원장이 체결의 순액으로 따로 만들어요
                continue
            lines = _mapped(e, purpose)
            if change:
                change(e, lines)
            out.append((book, e.date, e.kind, e.source_id, symbol, _net(lines)))

    if isinstance(ev, (BondExecutionEvent, BondAccrualEvent, BondCouponEvent, BondRedemptionEvent)):
        if bb.mirror is None:
            from .ledger import Ledger
            bb.mirror = Ledger(ledger.calendar, ledger.fees, ledger.instruments, ledger.settlement_cycle,
                               ledger.sell_cost_v2_from)
        bb.mirror._record(ev)
    if isinstance(ev, BondExecutionEvent):
        book = book_of(bb, ev.exec_id, default)
        if book is None:
            return out
        bb.exec_books[ev.exec_id] = book
        sub, purpose, key = _sub(bb, ledger, book), books[book].purpose, (book, ev.symbol)
        before = sub.bond_position(ev.symbol).face
        start = len(sub.journal)
        sub._record(ev)
        eir = purpose in EIR_PURPOSES
        asset = ASSET_CODE[purpose]
        moved = 0                           # 이 체결로 덧붙인 원가(수수료·상각)가 움직인 금액
        if eir:
            _, flows = _flows(bb, conn, ev.symbol)
            amount = asset_rules.rule_for(AssetType.BOND, ev.trade_date).amount(ev.face, Decimal(ev.price))
            if ev.side is Side.BUY:         # 매수 수수료는 원가에 (유효이자율에 들어가요)
                moved = ev.commission
                bb.basis[key] = bond_amortization.add_to(bb.basis.get(key), flows, ev.face, ev.trade_date,
                                                         amount + ev.commission, clamp=True)
            else:                           # 판 몫의 수수료·상각 누계를 덜어 내요: 처분손익 = 체결금액 − 상각후원가
                held = bb.overlay.get(key, 0)
                share = held if ev.face == before else (abs(held) * ev.face // before) * (1 if held >= 0 else -1)
                moved = -share
                bb.basis[key], _ = bond_amortization.reduce(bb.basis[key], flows, ev.face, ev.trade_date)
                if bb.basis[key] is None:
                    del bb.basis[key]
            bb.overlay[key] = bb.overlay.get(key, 0) + moved

        def change(e, lines):
            if not eir or not moved:
                return
            if ev.side is Side.BUY:
                lines.append([asset, moved, 0])
                lines.append([COMMISSION, 0, moved])
            else:                           # moved < 0: 장부금액에서 빼고 처분손익에서 그만큼 줄여요
                lines.append([asset, 0, -moved] if moved < 0 else [asset, moved, 0])
                lines.append(["PNL", -moved, 0] if moved < 0 else ["PNL", 0, moved])
                _fold_pnl(lines)

        emit(book, sub, start, ev.symbol, change)
        if ev.side is Side.SELL:
            pnl = (sub.execution_result(ev.exec_id).realized_pnl or 0) + (moved if eir else 0)
            bb.realized[book] = bb.realized.get(book, 0) + pnl
        _tie_accrued(bb, ev.symbol, ev.trade_date, emit)
    elif isinstance(ev, SettlementEvent):
        book = bb.exec_books.get(ev.exec_id)
        if book is not None:
            bb.subs[book].settle_due(ev.date)
    elif isinstance(ev, BondAccrualEvent):
        issue, flows = _flows(bb, conn, ev.symbol)
        shares = _accrual_shares(bb, issue, flows, ev)
        for book, share in shares.items():
            sub = bb.subs[book]
            start = len(sub.journal)
            if share:
                sub._record(BondAccrualEvent(ev.date, ev.symbol, ev.period_end, share))
            emit(book, sub, start, ev.symbol)
        _tie_accrued(bb, ev.symbol, ev.date, emit)
        for book in shares:                # 상각은 그날의 미수수익이 정해진 뒤에
            out += _amortize(bb, book, bb.subs[book], books[book].purpose, issue, flows, ev.symbol, ev.date)
    elif isinstance(ev, BondCouponEvent):
        issue, flows = _flows(bb, conn, ev.symbol)
        due, paid_for = {}, {}
        for book, sub in sorted(bb.subs.items()):
            p = sub.bond_position(ev.symbol)
            if p.period_end is None or (p.paid_through is not None and ev.period_end <= p.paid_through):
                continue
            mine, bought = (p.accrued, p.bought) if ev.period_end == p.period_end else (p.coupon_due, p.due_bought)
            if mine > 0:
                due[book], paid_for[book] = mine, bought
        gross = split(ev.gross, due)
        tax = split(ev.tax, {b: max(gross[b] - paid_for[b], 0) for b in due}) if ev.tax else dict.fromkeys(due, 0)
        if ev.tax and not sum(tax.values()):      # 과세할 몫이 없는데 세금이 있으면 받을 이표 비율로
            tax = split(ev.tax, due)
        for book in sorted(due):
            sub = bb.subs[book]
            start = len(sub.journal)
            sub._record(BondCouponEvent(ev.date, ev.symbol, ev.period_end, gross[book], tax[book]))
            emit(book, sub, start, ev.symbol)
    elif isinstance(ev, BondRedemptionEvent):
        issue, flows = _flows(bb, conn, ev.symbol)
        holders = {b: sub.bond_position(ev.symbol).face for b, sub in sorted(bb.subs.items())
                   if sub.bond_position(ev.symbol).face}
        principal = split(ev.principal, holders)
        for book, face in holders.items():
            sub, purpose, key = bb.subs[book], books[book].purpose, (book, ev.symbol)
            out += _amortize(bb, book, sub, purpose, issue, flows, ev.symbol, ev.date)   # 만기까지의 상각을 마저
            held = bb.overlay.pop(key, 0) if purpose in EIR_PURPOSES else 0
            bb.basis.pop(key, None)
            start = len(sub.journal)
            sub._record(BondRedemptionEvent(ev.date, ev.symbol, face, principal[book]))

            def change(e, lines, held=held, asset=ASSET_CODE[purpose]):
                if held:
                    lines.append([asset, 0, held] if held > 0 else [asset, -held, 0])
                    lines.append(["PNL", held, 0] if held > 0 else ["PNL", 0, -held])
                    _fold_pnl(lines)

            emit(book, sub, start, ev.symbol, change)
            bb.realized[book] = bb.realized.get(book, 0) + (sub.last_bond_move().realized_pnl or 0) - held
    elif isinstance(ev, RevaluationEvent):
        prices = {s: Decimal(p) for s, p in ev.bond_prices}
        rule = asset_rules.rule_for(AssetType.BOND, ev.date)
        for book, sub in sorted(bb.subs.items()):
            purpose = books[book].purpose
            held = {s: p for s, p in sub.bond_positions().items() if p.face}
            if purpose == "FVPL":            # 계좌와 같은 방식 (R-139): 되돌리고 다시
                start = len(sub.journal)
                sub.revalue(ev.date, {}, {s: prices[s] for s in held if s in prices} if held else None)
                emit(book, sub, start, "")
            elif purpose == "FVOCI":
                prev = bb.last_valuation.pop(book, None)
                if prev:
                    out.append((book, ev.date, "BOND_VALUATION_REVERSAL", prev[0],
                                "", tuple((c, cr, dr) for c, dr, cr in prev[1])))
                if not held or any(s not in prices for s in held):
                    continue
                diff = sum(rule.amount(p.face, prices[s]) - p.accrued - bb.cost(book, s) for s, p in held.items())
                if diff:
                    lines = ((FVOCI_ADJ, max(diff, 0), max(-diff, 0)), (FVOCI_OCI, max(-diff, 0), max(diff, 0)))
                    out.append((book, ev.date, "BOND_VALUATION", ev.date.isoformat(), "", lines))
                    bb.last_valuation[book] = (ev.date.isoformat(), lines)
    return out


def _tie_accrued(bb: BondBooks, symbol: str, day: dt.date, emit) -> None:
    """장부 미수수익의 합을 계좌 미수수익에 맞춰요 (R-145). 계좌는 보유 전체를 한 덩어리로, 장부는 자기 몫만 원 미만을
    버리며 세어서 매도·이자 발생 때 몇 원이 어긋날 수 있어요. 그 차이를 그 종목을 가장 많이 든 장부의 이자 발생
    (미수수익 ↔ 이자수익)으로 그 자리에서 잡아, 장부 합이 언제나 계좌와 같아요."""
    from .ledger import BondAccrualEvent
    acct = bb.mirror.bond_position(symbol)
    held = {b: sub.bond_position(symbol) for b, sub in sorted(bb.subs.items())}
    drift = acct.receivable - sum(p.receivable for p in held.values())
    if not drift or acct.period_end is None:
        return
    for book in sorted((b for b, p in held.items() if p.face), key=lambda b: (-held[b].face, b)):
        if held[book].rolled(acct.period_end, symbol).accrued + drift < 0:      # 미수수익이 음수가 되게 하지는 않아요
            continue
        sub = bb.subs[book]
        start = len(sub.journal)
        sub._record(BondAccrualEvent(day, symbol, acct.period_end, drift))
        emit(book, sub, start, symbol)
        return


def _accrual_shares(bb: BondBooks, issue, flows, ev) -> dict[str, int]:
    """계좌의 이자 발생을 그 종목을 든 장부에 나눠요 (R-145). 장부마다 자기 액면의 누적 목표에서 이미 잡은 금액을 뺀
    만큼이 몫이에요. 원 미만을 버려 생기는 계좌와의 차이는 `_tie_accrued`가 맞춰요."""
    cur = bonds.period_on(flows, ev.date) if ev.date < issue.maturity else None
    ended = cur is None or ev.period_end < cur.period_end       # 지난 기간의 남은 이자를 채우는 이벤트
    flow = next(f for f in flows if f.period_end == ev.period_end)
    shares = {}
    for book, sub in sorted(bb.subs.items()):
        pos = sub.bond_position(ev.symbol)
        if not pos.face:
            continue
        pos = pos.rolled(ev.period_end, ev.symbol)
        target = bonds.coupon_amount(flow, pos.face) if ended else bonds.accrued_through(flows, pos.face, ev.date)
        shares[book] = target - pos.accrued
    return shares


def _fold_pnl(lines: list[list]) -> None:
    """'PNL' 자리 줄을 처분이익(4060)·처분손실(5060)과 합쳐 한 줄로 바꿔요."""
    pnl = 0
    keep = []
    for code, dr, cr in lines:
        if code in ("PNL", GAIN, LOSS):
            pnl += cr - dr
        else:
            keep.append([code, dr, cr])
    if pnl:
        keep.append([GAIN, 0, pnl] if pnl > 0 else [LOSS, -pnl, 0])
    lines[:] = keep


def _amortize(bb: BondBooks, book: str, sub, purpose: str, issue, flows, symbol: str, day: dt.date) -> list[tuple]:
    """AC·FVOCI 장부의 상각 (R-145): 유효이자율 이자수익의 누적 목표와 지금까지 잡은 금액의 차이를 장부금액에 반영해요.
    목표 장부금액(경과이자 포함) = 기준 장부금액 + 유효이자 수익 − 그동안 약정 지급일이 온 돈."""
    key = (book, symbol)
    basis = bb.basis.get(key)
    if purpose not in EIR_PURPOSES or basis is None:
        return []
    p = sub.bond_position(symbol)
    if not p.face or p.face != basis.face:
        return []
    if day >= issue.maturity:           # 만기: 장부금액이 액면이 되게 마저 상각해요
        target = p.face - p.book_cost
    else:
        gone = sum(bonds.coupon_amount(f, basis.face) + bonds.principal_amount(f, basis.face)
                   for f in flows if basis.start < f.period_end <= day)
        target = basis.cost + basis.income_through(flows, day) - gone - p.book_cost - p.accrued
    delta = target - bb.overlay.get(key, 0)
    if not delta:
        return []
    bb.overlay[key] = target
    asset = ASSET_CODE[purpose]
    lines = ((asset, max(delta, 0), max(-delta, 0)), (INTEREST_INCOME, max(-delta, 0), max(delta, 0)))
    return [(book, day, "BOND_AMORTIZATION", symbol, symbol, lines)]
