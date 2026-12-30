"""장부별 원장 무작위 시험 2: 매도원가 규칙이 바뀌는 날(R-32 v1 → v2), 원가 정정, 분할·무상증자, 마감 후 체결.

`test_allocation_properties.py`는 12/21부터 주문 경로 전체를 써서 모든 매도가 v2예요. 여기서는 증권사 없이 원장에
체결을 바로 넣고(결재 요청이 없으니 미배분 체결이 되고, 규칙대로 확정돼요: 매수는 기본 비율표, 매도는 보유 비율),
11/25에 시작해 옛 규칙(v1) 매도, 12/2부터의 v2 매도, `cost-fix`, 액면분할·병합·무상증자(권리 등록 → 반영), 현금배당,
일 마감과 그 뒤에 들어온 마감 후 체결을 섞어요. 장부가 계좌와 다른 평균단가를 갖는 흐름에서도 아래가 늘 맞아야 해요.

매 단계: `test_allocation_properties.py`의 장부 불변식 전부(체결마다 장부 몫 합 = 계좌, 종목 수량 합, 음수 보유 없음,
장부 전표 대차·계정 합 = 계좌, 장부별 금융자산 계정 = 장부금액 합, 취득원가 보존), 한 번 쓴 행은 그대로.
마감할 때: 원장 무결성 점검(verify) 전 항목, 확정 저장한 장부 전표 = 다시 계산한 값.
"""
import datetime as dt
import os

import pytest

hypothesis = pytest.importorskip("hypothesis")
psycopg = pytest.importorskip("psycopg")
from hypothesis import HealthCheck, Phase, settings, strategies as st  # noqa: E402
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, precondition, rule  # noqa: E402

from db.test_allocation_properties import (ACCT, CAL, FEES, INSTRUMENTS, RIGHTS_FROM, SYMBOLS, URL, as_,  # noqa: E402
                                           check_books, check_fills, check_rows_kept, event)
from ministp import allocation, approval, rights  # noqa: E402
from ministp.allocation import AllocationError  # noqa: E402
from ministp.ledger import SELL_COST_V2_FROM, Side  # noqa: E402
from ministp.ops import OpsError, add_instrument, load_books  # noqa: E402
from ministp.store import PostgresLedgerStore  # noqa: E402
from ministp.store.integrity import integrity_report  # noqa: E402

pytestmark = [pytest.mark.db, pytest.mark.skipif(not URL, reason="MINISTP_TEST_DATABASE_URL not set")]

STARTS = [dt.date(2026, 11, 25), dt.date(2026, 12, 1), dt.date(2026, 12, 16)]
prices = st.integers(1, 200_000)


class BookMachine(RuleBasedStateMachine):

    @initialize(start=st.sampled_from(STARTS), cash=st.integers(10_000_000, 500_000_000),
                opening=st.lists(st.tuples(st.sampled_from(SYMBOLS), st.integers(1, 300), prices), max_size=2,
                                 unique_by=lambda t: t[0]),
                ratio=st.sampled_from(["B0001=60/B0003=40", "B0001=1/B0003=99", "B0001=34/B0003=33/B0004=33"]))
    def start(self, start, cash, opening, ratio):
        self.conn = conn = psycopg.connect(URL, autocommit=True)
        conn.execute("drop schema if exists public cascade; create schema public")
        PostgresLedgerStore(conn).init_schema()
        for inst in INSTRUMENTS.values():
            add_instrument(conn, inst)
        self.day = start
        self.books = load_books(conn, CAL, FEES)
        self.led.deposit(self.day, cash)
        for sym, qty, price in opening:                           # 기초 보유는 기본 장부 몫
            self.led.open_position(self.day, sym, qty, qty * price)
        with as_("kim"):
            approval.add_user(conn, "kim", "김", RIGHTS_FROM)
            approval.grant(conn, "kim", "RIGHTS_ADMIN", RIGHTS_FROM)
            approval.grant(conn, "kim", "ORDER_APPROVE", RIGHTS_FROM, self_approve=True)
        allocation.set_uses_books(conn, ACCT, True, "장부 배분 시작")
        allocation.add_book(conn, ACCT, "FVOCI", "전략적 지분", opened_on=self.day)       # B0002: 체결 뒤에는 받지 않아요
        allocation.add_book(conn, ACCT, "FVPL", "신사업부", opened_on=self.day)           # B0003
        allocation.add_book(conn, ACCT, "FVPL", "해외사업부", opened_on=self.day)         # B0004
        allocation.add_ratio(conn, ACCT, "기본 운용", allocation.parse_ratio(ratio), make_default=True)
        self.n = 0
        self.nav_last = False
        self.sold_today: set[str] = set()
        self.bought_today: set[str] = set()
        self.split_today: set[str] = set()
        self.seen = {}

    def teardown(self):
        if getattr(self, "conn", None) is not None:
            self.conn.close()

    @property
    def led(self):
        return self.books.ledger

    def _fill(self, sym, side, qty, price, trade_date=None):
        self.n += 1
        eid = f"X{self.n:04d}"
        self.led.execute(eid, trade_date or self.day, sym, side, qty, price)
        self.nav_last = False
        with as_("kim"):
            got = allocation.assign_execution(self.conn, self.led, ACCT, eid, "요청 없이 나간 주문", self.day)
        assert sum(got.values()) == qty and "B0002" not in got or side is Side.SELL
        if trade_date is None:
            (self.sold_today if side is Side.SELL else self.bought_today).add(sym)

    open_today = precondition(lambda self: not self.led.is_closed(self.day))

    # ----- 규칙 -----

    @open_today
    @rule(data=st.data(), sym=st.sampled_from(SYMBOLS), price=prices)
    def buy(self, data, sym, price):
        affordable = self.led.projected_cash() // (price + price // 1000 + 1)
        if affordable < 1:
            return
        self._fill(sym, Side.BUY, data.draw(st.integers(1, min(300, affordable)), label="qty"), price)

    @open_today
    @precondition(lambda self: self.led.positions())
    @rule(data=st.data(), price=prices, all_of_it=st.booleans())
    def sell(self, data, price, all_of_it):
        sym = data.draw(st.sampled_from(sorted(self.led.positions())), label="symbol")
        held = self.led.position(sym).qty
        self._fill(sym, Side.SELL, held if all_of_it else data.draw(st.integers(1, held), label="qty"), price)

    @open_today
    @precondition(lambda self: self.led.closed_through is not None)
    @rule(data=st.data(), sym=st.sampled_from(SYMBOLS), price=prices, side=st.sampled_from([Side.BUY, Side.SELL]))
    def late_fill(self, data, sym, price, side):
        """R-78: 마감한 날의 체결이 뒤늦게 들어와요. 장부 전표도 계좌 전표처럼 열린 날의 정정이에요."""
        held = self.led.position(sym).qty
        if side is Side.SELL and not held:
            return
        most = held if side is Side.SELL else min(100, self.led.withdrawable() // (price + price // 1000 + 1))
        if most < 1:
            return
        self._fill(sym, side, data.draw(st.integers(1, most), label="qty"), price, self.led.closed_through)
        event("마감 후 체결")

    @rule(days=st.integers(1, 3))
    def next_day(self, days):
        for _ in range(days):
            self.day = CAL.add_business_days(self.day, 1)
        self.sold_today, self.bought_today, self.split_today, self.nav_last = set(), set(), set(), False
        if self.led.settle_due(self.day):
            event("결제")

    @open_today
    @precondition(lambda self: self.day >= SELL_COST_V2_FROM)
    @rule()
    def cost_fix(self):
        """R-32 v2 정정: 계좌의 종목 금액 하나를 그 종목을 가진 장부 하나에 반영해요. 장부 합은 그대로 맞아야 해요."""
        if self.led.cost_gaps():
            self.led.correct_costs(self.day, "R-32 v2 정정")
            self.nav_last = False
            event("원가 정정")
        assert self.led.cost_gaps() == {}

    @open_today
    @precondition(lambda self: self.led.positions())
    @rule(data=st.data(), kind=st.sampled_from(["SPLIT", "REVERSE", "BONUS"]), k=st.integers(2, 7))
    def change_shares(self, data, kind, k):
        """R-126: 권리 등록 → 반영. 수량만 바뀌고 장부마다 보유 비율로 나뉘어요 (끝수는 큰 나머지 순)."""
        sym = data.draw(st.sampled_from(sorted(self.led.positions())), label="symbol")
        if sym in self.split_today or (kind != "BONUS" and sym in self.sold_today):
            return
        if kind == "REVERSE" and sym in self.bought_today:
            return
        try:
            if kind == "BONUS":
                rights.add_bonus(self.conn, sym, self.day - dt.timedelta(days=data.draw(st.integers(0, 5), label="back")),
                                 self.day, k, per=10)
            else:
                rights.add_split(self.conn, sym, self.day, *((1, k) if kind == "SPLIT" else (k, 1)))
        except OpsError:
            return                                                # 같은 날짜 권리가 이미 있어요
        self.split_today.add(sym)
        before = len(self.led.events)
        rights.apply_share_changes(self.books, self.day)
        if len(self.led.events) > before:
            self.nav_last = False
            event(f"수량 변경 {kind}")

    @open_today
    @rule(sym=st.sampled_from(SYMBOLS), per_share=st.integers(1, 3_000), back=st.integers(1, 4))
    def dividend(self, sym, per_share, back):
        """기준일에 장부마다 결제된 보유 비율로 배당을 나눠요 (R-58). 인식하고 바로 입금까지."""
        record = self.day - dt.timedelta(days=back)
        try:
            a = rights.add_dividend(self.conn, sym, record, self.day, per_share)
        except OpsError:
            return
        qty, gross = a.entitlement(self.led)
        if qty > 0 and gross > 0:
            self.led.accrue_dividend(self.day, a.action_id, sym, qty, gross)
            self.led.pay_dividend(self.day, a.action_id)
            self.nav_last = False
            event("배당")

    @open_today
    @rule(data=st.data())
    def value_and_close(self, data):
        """평가 → 기준가 → 마감. 마감하면 그날까지의 장부 전표가 확정 저장돼요."""
        closes = {s: data.draw(prices, label=f"close {s}") for s in sorted(self.led.positions())}
        self.led.settle_due(self.day)
        self.led.revalue(self.day, closes)
        nav = self.led.nav(self.day, closes)
        bl = allocation.book_ledger(self.conn, self.led, ACCT)
        assert sum(v for (_, code), v in bl.balances().items()
                   if code in ("1100", "1110", "1120", "1130")) == nav.market_value
        assert allocation.close_blocker(self.conn, self.led, ACCT, self.day) is None
        self.led.close_day(self.day)
        checks = integrity_report(self.conn, CAL, FEES, INSTRUMENTS)
        # 옛 규칙(v1) 매도가 남긴 끝전을 아직 정정하지 않았으면 verify가 cost-fix를 안내해요: 그건 맞는 지적이에요
        bad = [c for c in checks if not c.ok and not (c.key == "cost_rule" and self.led.cost_gaps())]
        assert not bad, bad
        assert self.led.cost_gaps() or all(c.ok for c in checks)
        assert not allocation.book_journal_drift(
            self.conn, self.led, ACCT, allocation.book_vouchers(self.conn, self.led, ACCT, bl),
            allocation.stored_book_journal(self.conn, ACCT))
        event("일 마감")

    @rule()
    def reload(self):
        """다시 띄움: DB에서 읽은 원장이 메모리 원장과 같아요."""
        again = load_books(self.conn, CAL, FEES)
        assert (again.ledger.events, again.ledger.journal, again.ledger.positions()) == (
            self.led.events, self.led.journal, self.led.positions())
        self.books = again

    # ----- 불변식 -----

    @invariant()
    def books_add_up_to_the_account(self):
        if not hasattr(self, "books"):
            return
        bl = allocation.book_ledger(self.conn, self.led, ACCT)
        check_fills(self.conn, self.led, bl)
        check_books(self.led, bl)
        check_rows_kept(self.conn, self.seen)


EXAMPLES = int(os.environ.get("MINISTP_DB_PROPERTY_EXAMPLES", "12"))
BookMachine.TestCase.settings = settings(
    max_examples=EXAMPLES, stateful_step_count=40, deadline=None,
    phases=(Phase.explicit, Phase.reuse, Phase.generate, Phase.target, Phase.shrink),
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much, HealthCheck.data_too_large])
TestBookInvariants = BookMachine.TestCase


# ---------- 무작위 시험이 찾은 것 (2026-12-11) ----------

@pytest.fixture
def three_books():
    conn = psycopg.connect(URL, autocommit=True)
    conn.execute("drop schema if exists public cascade; create schema public")
    PostgresLedgerStore(conn).init_schema()
    for inst in INSTRUMENTS.values():
        add_instrument(conn, inst)
    with as_("kim"):
        approval.add_user(conn, "kim", "김", RIGHTS_FROM)
        approval.grant(conn, "kim", "RIGHTS_ADMIN", RIGHTS_FROM)
        approval.grant(conn, "kim", "ORDER_APPROVE", RIGHTS_FROM, self_approve=True)
    allocation.set_uses_books(conn, ACCT, True, "장부 배분 시작")
    allocation.add_book(conn, ACCT, "FVOCI", "전략적 지분", opened_on=STARTS[-1])
    allocation.add_book(conn, ACCT, "FVPL", "신사업부", opened_on=STARTS[-1])
    yield conn
    conn.close()


def test_a_fix_that_would_leave_a_book_short_is_refused_in_words(three_books):
    """찾은 결함 1: 받은 주식을 이미 판 장부에서 그 매수 몫을 빼는 정정은 사용자 말로 거절돼야 해요.
    고치기 전에는 정정을 미리 얹어 보는 계산이 보유 0주인 장부의 매도에서 0으로 나누며 죽었어요(ZeroDivisionError)."""
    conn, day = three_books, STARTS[-1]
    books = load_books(conn, CAL, FEES)
    led = books.ledger
    led.deposit(day, 10_000_000)
    with as_("kim"):
        for eid, side in (("X0001", Side.BUY), ("X0002", Side.SELL)):       # 기본 장부가 1주 사고, 그 1주를 팔아요
            led.execute(eid, day, "KP", side, 1, 10_000)
            allocation.assign_execution(conn, led, ACCT, eid, "요청 없이 나간 주문", day)
        with pytest.raises(AllocationError, match="판 수량보다 적게"):
            allocation.request_fix(conn, led, ACCT, "X0001", "B0001", "B0003", 1, "장부를 잘못 골랐음", day)


def test_a_reverse_split_leaves_no_cost_in_a_book_without_shares(three_books):
    """찾은 것 3 (R-126 v1.97, 12/11 사용자 결정 '남은 장부로 옮기기'): 계좌 15주(기본 장부 9주, 신사업부 6주)를
    10주 → 1주로 병합하면 계좌는 1주가 되고, 장부는 보유 비율로 나눠 기본 장부 1주, 신사업부 0주가 돼요. 전에는
    신사업부에 주식 없이 장부금액 60,000원이 남았어요. 이제 그 금액이 주식이 남은 기본 장부로 옮겨 가고, 두 장부에
    전표 한 쌍(BOOK_COST_MOVE)이 남아요. 계좌 전표와 계좌 장부금액은 그대로예요."""
    conn, day = three_books, STARTS[-1]
    allocation.add_ratio(conn, ACCT, "기본 운용", allocation.parse_ratio("B0001=60/B0003=40"), make_default=True)
    books = load_books(conn, CAL, FEES)
    led = books.ledger
    led.deposit(day, 10_000_000)
    led.execute("X0001", day, "KP", Side.BUY, 15, 10_000)
    with as_("kim"):
        assert allocation.assign_execution(conn, led, ACCT, "X0001", "요청 없이 나간 주문", day) == {"B0001": 9, "B0003": 6}
    next_day = CAL.add_business_days(day, 1)
    rights.add_split(conn, "KP", next_day, 10, 1)
    rights.apply_share_changes(books, next_day)
    assert led.position("KP").qty == 1
    bl = allocation.book_ledger(conn, led, ACCT)
    assert all((p.cost > 0) == (p.qty > 0) for held in bl.positions.values() for p in held.values()), bl.positions
    assert {b: (p.qty, p.cost) for b, held in bl.positions.items() for p in held.values()} == {
        "B0001": (1, 150_000), "B0003": (0, 0)}
    moved = [(e.book_id, [(ln.code, ln.debit, ln.credit) for ln in e.lines]) for e in bl.entries if e.kind == "BOOK_COST_MOVE"]
    assert moved == [("B0003", [("3010", 60_000, 0), ("1100", 0, 60_000)]),
                     ("B0001", [("1100", 60_000, 0), ("3010", 0, 60_000)])]
    check_books(led, bl)
    from ministp import journal_templates as jt
    assert [jt.fitting("BOOK_COST_MOVE", [(ln.code, ln.debit) for ln in e.lines])[0].code
            for e in bl.entries if e.kind == "BOOK_COST_MOVE"] == ["JT-6101", "JT-6102"]


def test_an_unallocated_sell_is_split_by_what_the_books_held_on_its_trade_date(three_books):
    """찾은 것 4 (12/14 야간 무작위 시험, 이슈 #201): 미배분 매도를 날이 지난 뒤 확정하면, 그 사이에 산 장부까지 지금 보유
    비율로 나눠 받았어요. 그 장부는 매도일에 주식이 없었으니 보유가 그날 음수가 되고, 그 뒤 매수의 장부금액이 주식 없이
    남아 장부 평가금액 합이 계좌보다 커졌어요. 이제 매도는 체결일부터 지금까지 계속 가진 장부들에만 나눠요."""
    conn, day = three_books, STARTS[-1]
    books = load_books(conn, CAL, FEES)
    led = books.ledger
    led.deposit(day, 10_000_000)
    with as_("kim"):
        led.execute("X0001", day, "KP", Side.BUY, 10, 10_000)                # 기본 장부가 10주
        allocation.assign_execution(conn, led, ACCT, "X0001", "요청 없이 나간 주문", day)
        led.execute("X0002", day, "KP", Side.SELL, 3, 11_000)                # 그날 3주를 팔고 미배분으로 둬요
        allocation.add_ratio(conn, ACCT, "신사업", allocation.parse_ratio("B0003=100"), make_default=True)
        next_day = CAL.add_business_days(day, 1)
        led.execute("X0003", next_day, "KP", Side.BUY, 5, 12_000)            # 다음 날 신사업부가 5주
        assert allocation.assign_execution(conn, led, ACCT, "X0003", "요청 없이 나간 주문", next_day) == {"B0003": 5}
        assert allocation.assign_execution(conn, led, ACCT, "X0002", "요청 없이 나간 주문", next_day) == {"B0001": 3}
    bl = allocation.book_ledger(conn, led, ACCT)
    assert {b: held["KP"].qty for b, held in bl.positions.items() if "KP" in held} == {"B0001": 7, "B0003": 5}
    check_books(led, bl)
