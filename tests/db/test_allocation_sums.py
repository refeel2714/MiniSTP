"""계좌 합계 체결 = 장부별 몫의 합 (R-120, 12/8 사용자 질문: "주문·체결은 계좌 단위인데 장부 배분하면 SUM이 맞나").

주문은 계좌 하나로 나가고 증권사는 계좌 합계로 체결을 알려 줘요. 장부 배분 계좌에서는 그 체결 하나하나를
요청 줄의 장부 배분대로 나눠요(누적 목표 방식). 여기서는 무작위로 만든 장부 셋(FVPL 둘, FVOCI 하나)과
부분체결(끝주가 나뉘는 자리), 조회마다 다른 가격, 매도 세금 끝수를 섞어서 다음이 늘 맞는지 봐요.

- 체결마다: 장부 몫 수량·수수료·세금의 합 = 계좌 체결의 수량·수수료·세금 (원 단위까지)
- 다 체결되면 장부 몫 = 요청 줄의 장부 배분 수량, 중간에도 어느 장부도 배분 수량을 넘지 않음
- 장부별 평균가 = 그 장부가 받은 체결의 가중 평균 (FVPL은 체결금액만, FVOCI는 매수 수수료까지 원가)
- 종목별 수량 합 = 계좌, 취득원가 보존(장부 대사 BOOK_TIE 통과), 장부 전표 대차 일치
- 장부 전표의 매수미지급금(2010)·매도미수금(1020) 합 = 계좌 전표 (결제 금액이 원 단위까지 같음)
"""
import random

import pytest

from db.test_allocation import _partial, books_on
from db.test_approval import DAY, NOW, WIDE, as_, team  # noqa: F401
from db.test_book_invariants import account_codes, book_codes
from db.test_ops import books, broker, conn  # noqa: F401
from ministp import allocation, approval
from ministp.approval import Line
from ministp.instruments import AssetType, Instrument, Market
from ministp.ledger import ExecutionEvent, Side
from ministp.ops import add_instrument, session_for

BUY, SELL = Side.BUY, Side.SELL
SAMSUNG = Instrument("005930", "삼성전자", Market.KOSPI, AssetType.STOCK)


def _fill_in_steps(rng, team, broker, session, order_no, qty, base):
    """부분체결: 조회 사이마다 늘어난 수량은 한 가격(증권사 합계가 수량으로 나눠떨어짐), 조회마다 가격은 달라요."""
    done, amount = 0, 0
    while done < qty:
        step = rng.randint(1, max(1, qty - done)) if rng.random() < .7 else qty - done
        price = base + 100 * rng.randint(-5, 5)
        done, amount = done + step, amount + step * price
        o = broker.orders[broker.today][order_no]
        from ministp.broker import BrokerOrder
        broker.orders[broker.today][order_no] = BrokerOrder(o.order_no, o.symbol, o.side, o.qty, done, amount, 0, 0)
        session.sync(DAY)


def _send(team, broker, lines, allocations):
    with as_("kim"):
        approval.submit(books(team), DAY, DAY, lines, self_approve=True, now=NOW, weight_limit=WIDE,
                        allocations=allocations)
    session = session_for(books(team), broker, DAY)
    sent = approval.send_approved(books(team), session, DAY, now=NOW)
    nos = [team.execute("select order_no from oms_order_acks where client_id = %s", (x.client_id,)).fetchone()[0]
           for x in sent]
    return session, nos


def _random_split(rng, qty, ids):
    cuts = sorted(rng.sample(range(1, qty), len(ids) - 1)) if qty >= len(ids) else []
    if not cuts:
        return {ids[0]: qty}
    parts = [b - a for a, b in zip([0, *cuts], [*cuts, qty])]
    return {b: q for b, q in zip(ids, parts) if q}


@pytest.mark.parametrize("seed", range(12))
def test_the_account_fill_is_the_sum_of_the_book_shares(team, broker, seed):
    rng = random.Random(seed)
    add_instrument(team, SAMSUNG)
    books_on(team)
    allocation.add_book(team, "A0001", "FVOCI", "전략적 지분", opened_on=DAY)          # B0002
    allocation.add_book(team, "A0001", "FVPL", "신사업부", opened_on=DAY)              # B0003
    ids = ["B0001", "B0002", "B0003"]

    # 1) 매수: 장부 셋에 무작위 수량, 끝주가 나뉘도록 부분체결을 조회마다 다른 가격으로
    qty = rng.randint(7, 61)
    spec = _random_split(rng, qty, ids)
    session, (no,) = _send(team, broker, [Line("005930", BUY, qty, 61_000)], [spec])
    _fill_in_steps(rng, team, broker, session, no, qty, 60_000)

    # 2) 매도: FVPL 두 장부에서 일부 (거래세·농특세 끝수), 역시 부분체결
    led = books(team).ledger
    bl = allocation.book_ledger(team, led, "A0001")
    can = {b: bl.positions.get(b, {}).get("005930").qty for b in ("B0001", "B0003")
           if bl.positions.get(b, {}).get("005930")}
    sell = {b: rng.randint(1, q) for b, q in can.items() if q}
    if sell:
        sq = sum(sell.values())
        session, (no,) = _send(team, broker, [Line("005930", SELL, sq, 59_000)], [sell])
        _fill_in_steps(rng, team, broker, session, no, sq, 60_500)

    led = books(team).ledger
    bl = allocation.book_ledger(team, led, "A0001")
    rows = team.execute("select exec_id, book_id, qty, commission, taxes from execution_allocations"
                        " where account_id = 'A0001'").fetchall()
    execs = [e for e in led.events if isinstance(e, ExecutionEvent) and e.symbol == "005930"]
    assert execs
    for e in execs:                      # 체결마다 원 단위까지
        r = led.execution_result(e.exec_id)
        mine = [x for x in rows if x[0] == e.exec_id]
        assert sum(x[2] for x in mine) == e.qty, e.exec_id
        assert sum(x[3] for x in mine) == r.commission, e.exec_id
        assert sum(x[4] for x in mine) == r.tx_tax + r.rural_tax, e.exec_id

    got: dict[tuple[str, str], int] = {}  # 다 체결된 줄은 장부 몫 = 배분 수량
    sells = {x.exec_id for x in execs if x.side is SELL}
    for x, b, q, _, _ in rows:
        side = "S" if x in sells else "B"
        got[b, side] = got.get((b, side), 0) + q
    assert {b: got.get((b, "B"), 0) for b in spec} == spec
    assert {b: got.get((b, "S"), 0) for b in sell} == sell

    for b in ids:                        # 장부별 평균가 = 그 장부가 받은 매수 체결의 가중 평균
        fills = [f for f in bl.fills if f.book_id == b and f.side == "BUY"]
        if not fills:
            continue
        gross = sum(f.qty * f.price for f in fills)
        fees = sum(f.commission for f in fills)
        p = bl.positions[b]["005930"]
        bought = sum(f.qty for f in fills)
        sold = sum(f.qty for f in bl.fills if f.book_id == b and f.side == "SELL")
        assert p.qty == bought - sold
        if not sold:
            assert p.cost == gross + (fees if b == "B0002" else 0), b

    acct = led.position("005930")
    assert acct.qty == sum(bl.positions[b]["005930"].qty for b in ids if "005930" in bl.positions.get(b, {}))
    assert all(t.ok for t in allocation.book_tie(led, bl)), allocation.book_tie(led, bl)
    assert allocation.close_blocker(team, led, "A0001", DAY) is None
    for e in bl.entries:
        assert sum(ln.debit for ln in e.lines) == sum(ln.credit for ln in e.lines), e
    a, s = account_codes(led), book_codes(bl)
    assert s.get("2010", 0) == a["2010"]          # 매수 결제할 돈: 장부 합 = 계좌
    assert s.get("1020", 0) == a["1020"]          # 매도 받을 돈
    assert s.get("5040", 0) == a["5040"]          # 매도 세금 (FVPL 장부만 팔았어요)
    # 수수료: FVPL은 5030 비용, FVOCI는 원가(1120)에 → 합치면 계좌 5030과 같아요
    fvoci_fee = sum(f.commission for f in bl.fills if f.book_id == "B0002" and f.side == "BUY")
    assert s.get("5030", 0) + fvoci_fee == a["5030"]


def test_cumulative_split_holds_for_every_way_a_line_can_fill():
    """한 줄이 몇 번에 나눠 체결되든(1주씩 포함) 끝주가 배분 수량을 넘지 않고 끝에 정확히 맞아요."""
    rng = random.Random(1)
    for _ in range(2000):
        n = rng.randint(1, 4)
        spec = {f"B{i:04d}": rng.randint(1, 40) for i in range(1, n + 1)}
        total, done, left = sum(spec.values()), {}, sum(spec.values())
        while left:
            step = rng.randint(1, left)
            got = allocation.cumulative_split(spec, done, step)
            assert sum(got.values()) == step
            for b, q in got.items():
                done[b] = done.get(b, 0) + q
                assert done[b] <= spec[b]
            left -= step
        assert done == spec, (spec, total)
