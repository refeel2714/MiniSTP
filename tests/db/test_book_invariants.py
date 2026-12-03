"""장부 불변식 (R-120): 장부별 원장을 모두 더하면 계좌 원장과 맞물려야 해요.

- 기본 장부 하나뿐인 계좌는 장부 원장이 계좌 원장을 그대로 따라가야 해요: 종목별 수량·장부금액, 계정별 잔액.
  (FVPL 기본 장부는 계좌와 같은 계정을 쓰고, 예수금 입금·기초 자금만 장부 분개가 없어요.)
- 매도원가 규칙이 바뀌는 날(R-32 v2, 2026-12-02)과 원가 정정(`cost-fix`)도 같아야 해요. 계좌가 v2를 쓰는데
  장부가 옛 규칙으로 팔면, 매도 한 번에 1원까지 장부 합계와 계좌가 벌어져요.

여기 흐름은 결재·배분 없이 원장에 직접 체결을 넣어요: 배분 기록이 없는 체결은 기본 장부 몫이에요.
"""
import datetime as dt

import pytest

from db.test_ops import CAL, FEES, URL, conn  # noqa: F401
from ministp import allocation
from ministp.accounting import Account
from ministp.instruments import AssetType, Instrument, Market
from ministp.ledger import Ledger, Side

psycopg = pytest.importorskip("psycopg")
pytestmark = [pytest.mark.db, pytest.mark.skipif(not URL, reason="MINISTP_TEST_DATABASE_URL not set")]

ETF = {"069500": Instrument("069500", "KODEX 200", Market.KOSPI, AssetType.ETF)}
D = dt.date.fromisoformat
SHARED = ("1020", "1100", "2010", "4010", "5010", "5030", "5040")   # 장부와 계좌가 같은 뜻으로 쓰는 계정


def account_codes(led: Ledger) -> dict[str, int]:
    """계좌 계정 잔액을 차변 − 대변으로 (장부 `balances()`와 같은 부호)."""
    return {a.code: led.account_balance(a) * (1 if a.normal_side == "D" else -1) for a in Account}


def book_codes(bl) -> dict[str, int]:
    out: dict[str, int] = {}
    for (_, code), v in bl.balances().items():
        out[code] = out.get(code, 0) + v
    return out


def assert_books_mirror_the_account(conn, led):
    bl = allocation.book_ledger(conn, led, "A0001")
    (book,) = [b for b in bl.books.values() if b.is_default]
    for sym, p in led.positions().items():
        got = bl.positions.get(book.book_id, {}).get(sym)
        assert (got.qty, got.cost) == (p.qty, p.book_cost), sym
    acct, books = account_codes(led), book_codes(bl)
    assert {c: books.get(c, 0) for c in SHARED} == {c: acct[c] for c in SHARED}
    for e in bl.entries:
        assert sum(ln.debit for ln in e.lines) == sum(ln.credit for ln in e.lines)


def the_069500_flow(led: Ledger):
    """12/1과 같은 모양: 다른 값으로 두 번 산 뒤 옛 규칙 일부 매도, 새 규칙 뒤 더 사고 일부 매도."""
    led.deposit(D("2026-11-20"), 10_000_000)
    led.execute("B1", D("2026-11-23"), "069500", Side.BUY, 2, 77_150)
    led.execute("B2", D("2026-11-24"), "069500", Side.BUY, 1, 77_001)
    led.execute("S1", D("2026-12-01"), "069500", Side.SELL, 1, 83_370)          # R-32 v1
    led.settle_due(D("2026-12-02"))
    if hasattr(led, "correct_costs") and led.cost_gaps():                       # main #139 뒤: cost-fix
        led.correct_costs(D("2026-12-02"), "R-32 v2 정정")
    led.execute("B3", D("2026-12-02"), "069500", Side.BUY, 2, 77_777)
    led.execute("S2", D("2026-12-03"), "069500", Side.SELL, 1, 80_000)          # main #139 뒤면 R-32 v2
    led.settle_due(D("2026-12-07"))


def test_a_default_book_alone_mirrors_the_account_through_buys_and_sells(conn):
    led = Ledger(CAL, FEES, ETF)
    led.deposit(D("2026-11-20"), 1_000_000)
    led.execute("B1", D("2026-11-20"), "069500", Side.BUY, 3, 80_001)
    led.execute("B2", D("2026-11-23"), "069500", Side.BUY, 4, 79_998)
    led.execute("S1", D("2026-11-24"), "069500", Side.SELL, 2, 81_000)
    led.settle_due(D("2026-11-26"))
    assert_books_mirror_the_account(conn, led)


def test_a_default_book_alone_mirrors_the_account_across_the_sell_cost_rule_change(conn):
    """main의 R-32 v2(#139)를 스택에 맞추면 이 시험이 장부 원장도 v2·원가 정정을 따르는지 지켜요."""
    led = Ledger(CAL, FEES, ETF)
    the_069500_flow(led)
    assert_books_mirror_the_account(conn, led)
