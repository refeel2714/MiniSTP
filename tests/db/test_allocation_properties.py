"""장부 배분 무작위 시험: 계좌 합 = 장부 합이 어떤 순서에서도 맞는지 (R-120, 상태 기계).

장부 셋(기본 FVPL, FVOCI, FVPL)을 둔 배분 계좌에서 실제 운영 경로를 그대로 써요: 결재 요청(장부별 수량을 직접
고르거나 비율표·매도 규칙에 맡김) → 전송 → 모의 증권사의 부분체결(조회마다 다른 가격) → 체결 배분, 결재 없이 나간
주문의 미배분 체결과 규칙 확정, 배분 정정 요청·승인·반려, 장부를 고른 입출금, 장부 간 자금 대체, 현금배당 등록·취소,
주문 취소, 프로그램 재시작, 일 마감(평가·기준가·대사·장부 전표 확정 저장)과 결제를 무작위 순서로 섞어요.

매 단계 확인하는 것 (계좌 원장과 장부별 원장을 따로 읽어 맞춰 봐요):
- 체결마다 장부 몫의 수량·수수료·세금 합 = 계좌 체결 (원 단위까지), 배분 정정 뒤에도 같음
- 요청 줄의 장부 배분 수량을 어느 장부도 넘지 않고, 다 체결되면 정확히 같음
- 종목마다 장부 보유 합 = 계좌 보유, 어느 장부도 어느 시점에도 보유가 음수가 아님, FVOCI 장부에는 주식만
- 장부 전표마다 차변 = 대변, 장부 합계의 2010·1020·1030·1040·5040·배당수익 = 계좌 전표
- 장부별 예치금 합 + 장부 미지정 = 계좌 예치금(1010), 수수료는 FVPL 비용 + FVOCI 원가 = 계좌 5030
- 장부마다 금융자산 계정(1100·1120) = 그 장부 종목 장부금액 합, 취득원가 보존(장부 대사 BOOK_TIE)
- FVOCI 장부의 기타포괄손익(3110) = 평가조정(1130): 처분손익은 남지 않고 이익잉여금(3120)으로
- 한 번 쓴 행은 바뀌지 않음(수정 금지 테이블의 앞선 행이 그대로)
일 마감 때: 대사 무오류, 걸린 일이 없으면 마감됨(있으면 그 이유로 안 됨), 원장 무결성 점검(verify) 전 항목,
장부 금융자산 + 평가조정 합 = 계좌 평가금액, DB에서 다시 읽은 원장 = 메모리 원장.
"""
import datetime as dt
import os
import queue
from collections import Counter
from decimal import Decimal

import pytest

hypothesis = pytest.importorskip("hypothesis")
psycopg = pytest.importorskip("psycopg")
from hypothesis import HealthCheck, Phase, event as _event, settings, strategies as st  # noqa: E402
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, precondition, rule  # noqa: E402

from ministp import allocation, approval, audit, cash, rights  # noqa: E402
from ministp.accounting import Account  # noqa: E402
from ministp.allocation import UNALLOCATED, AllocationError  # noqa: E402
from ministp.approval import ApprovalError, Line  # noqa: E402
from ministp.broker.sim import SimBroker  # noqa: E402
from ministp.calendar import BusinessCalendar  # noqa: E402
from ministp.fees import FeeSchedule  # noqa: E402
from ministp.instruments import AssetType, Instrument, Market  # noqa: E402
from ministp.ledger import ExecutionEvent, Side, book_date  # noqa: E402
from ministp.ops import IntradayRunner, OpsError, add_instrument, daily_close, load_books, open_books  # noqa: E402
from ministp.recon import Status  # noqa: E402
from ministp.store import PostgresLedgerStore  # noqa: E402
from ministp.store.integrity import APPEND_ONLY_TABLES, integrity_report  # noqa: E402

URL = os.environ.get("MINISTP_TEST_DATABASE_URL")
pytestmark = [pytest.mark.db, pytest.mark.skipif(not URL, reason="MINISTP_TEST_DATABASE_URL not set")]

CAL = BusinessCalendar(loaded_years={2026, 2027},
                       holidays={dt.date(2026, 12, 25), dt.date(2026, 12, 31), dt.date(2027, 1, 1)})
FEES = FeeSchedule.kis_paper()
INSTRUMENTS = {
    "KP": Instrument("KP", "코스피 주식", Market.KOSPI, AssetType.STOCK),
    "KQ": Instrument("KQ", "코스닥 주식", Market.KOSDAQ, AssetType.STOCK),
    "ET": Instrument("ET", "ETF", Market.KOSPI, AssetType.ETF),
}
SYMBOLS = sorted(INSTRUMENTS)
START = dt.date(2026, 12, 21)
RIGHTS_FROM = dt.date(2026, 11, 20)           # 권한 적용 시작일: 권한 보기(user_rights_v)가 오늘 날짜로 걸러서 지난 날로
ACCT = "A0001"
BOOKS = ["B0001", "B0002", "B0003"]          # 기본(FVPL), 전략적 지분(FVOCI), 신사업부(FVPL)
FVOCI = "B0002"
RATIOS = [None, "B0001=60/B0003=40", "B0001=50/B0002=30/B0003=20"]
WIDE = Decimal(1000)                          # 종목 비중 한도는 이 시험이 보는 것이 아니에요

# 500원 배수는 주식·ETF 어느 가격대에서도 호가단위에 맞아요 (20만 원 미만).
prices = st.integers(1, 399).map(lambda n: n * 500)
# 주문을 내자마자 이어지는 부분체결: (남은 수량의 몇 %, 가격). 100이 섞여 다 체결되는 줄도 나와요.
fills_ = st.lists(st.tuples(st.sampled_from([1, 20, 50, 100, 100]), prices), max_size=3)
REFUSALS = (ApprovalError, AllocationError, OpsError)   # 사용자 말로 거절하는 오류: 거절은 흔적 없이 끝나야 해요


def event(text: str) -> None:
    """흐름에 무슨 일이 있었는지 통계(--hypothesis-show-statistics)에 남겨요. 무작위 시험 밖에서 불러도 돼요."""
    try:
        _event(text)
    except Exception:      # 무작위 시험 밖 (아래 재현 시험이 같은 도우미를 써요)
        pass


def as_(user):
    return audit.acting_as("CLI", user)


def account_codes(led) -> dict[str, int]:
    """계좌 계정 잔액을 차변 − 대변으로 (장부 `balances()`와 같은 부호)."""
    return {a.code: led.account_balance(a) * (1 if a.normal_side == "D" else -1) for a in Account}

# ---------- 불변식 (다른 장부 시험도 같이 써요: test_book_properties.py) ----------

def check_fills(conn, led, bl) -> dict[tuple[dt.date, str], Counter]:
    """체결마다 장부 몫의 수량·수수료·세금 합 = 계좌 체결 (원 단위까지). 저장된 배분 행과, 배분 정정을 얹은 뒤의
    장부 몫 둘 다 봐요. 돌려주는 값: (매매일, 주문번호) -> 장부별로 받은 수량 (저장된 배분 행 기준)."""
    stored: dict[str, list] = {}
    for x, b, q, c, t in conn.execute("select exec_id, book_id, qty, commission, taxes from"
                                      " execution_allocations where account_id = %s", (ACCT,)):
        stored.setdefault(x, []).append((b, q, c, t))
    waiting = {u.exec_id for u in allocation.unallocated(conn, ACCT)}
    got: dict[tuple[dt.date, str], Counter] = {}
    for ev in led.events:
        if not isinstance(ev, ExecutionEvent):
            continue
        r = led.execution_result(ev.exec_id)
        taxes = r.tx_tax + r.rural_tax
        rows = stored.get(ev.exec_id, [])
        if ev.exec_id in waiting:
            assert not rows
        else:
            assert rows, ev.exec_id
            assert all(q > 0 and c >= 0 and t >= 0 for _, q, c, t in rows)
            assert (sum(q for _, q, _, _ in rows), sum(c for _, _, c, _ in rows),
                    sum(t for _, _, _, t in rows)) == (ev.qty, r.commission, taxes), ev.exec_id
            got.setdefault((ev.trade_date, ev.exec_id.split("-")[1] if "-" in ev.exec_id else ev.exec_id),
                           Counter()).update({b: q for b, q, _, _ in rows})
        fills = [f for f in bl.fills if f.exec_id == ev.exec_id]       # 배분 정정을 얹은 뒤의 장부 몫
        assert (sum(f.qty for f in fills), sum(f.commission for f in fills),
                sum(f.taxes for f in fills)) == (ev.qty, r.commission, taxes), ev.exec_id
        assert all(f.qty > 0 for f in fills)
    return got


def check_books(led, bl) -> None:
    """장부별 원장을 모두 더하면 계좌 원장과 맞물려요 (이 파일 머리말의 목록)."""
    # 수량: 종목마다 장부 보유 합 = 계좌 보유 (미배분 자리 포함), 실제 장부는 어느 시점에도 음수가 아님
    for sym in led.instruments:
        assert sum(p[sym].qty for p in bl.positions.values() if sym in p) == led.position(sym).qty, sym
    running: Counter = Counter()
    for m in bl.moves:
        running[m.book_id, m.symbol] += m.qty_delta
        assert m.book_id == UNALLOCATED or running[m.book_id, m.symbol] >= 0, m
    for b, book in bl.books.items():
        if book.purpose == "FVOCI":
            assert all(led.instruments[s].asset_type is AssetType.STOCK for s in bl.holdings(b)), b
    # 전표: 하나하나 대차 일치, 계좌 전표와 같은 뜻의 계정은 장부 합 = 계좌
    for e in bl.entries:
        assert sum(ln.debit for ln in e.lines) == sum(ln.credit for ln in e.lines), e
    acct = account_codes(led)
    per_book = bl.balances()
    total: Counter = Counter()
    for (_, code), v in per_book.items():
        total[code] += v
    for code in ("1020", "1030", "1040", "2010", "5040", "4030", "4050"):
        assert total[code] == acct[code], code
    assert total["1010"] + bl.cash_common == acct["1010"]              # 장부별 예치금 + 장부 미지정
    assert allocation.book_cash(led, bl).ok
    fvoci_fees = sum(f.commission for f in bl.fills if bl.books[f.book_id].purpose == "FVOCI" and f.side == "BUY")
    assert total["5030"] + fvoci_fees == acct["5030"]                  # FVOCI 매수 수수료는 원가로
    # 장부마다: 금융자산 계정 = 그 장부 종목 장부금액 합, 보유가 없으면 장부금액도 0
    for b, book in bl.books.items():
        asset, other = ("1120", "1100") if book.purpose == "FVOCI" else ("1100", "1120")
        held = bl.positions.get(b, {})
        assert per_book.get((b, asset), 0) == sum(p.cost for p in held.values()), b
        assert per_book.get((b, other), 0) == 0
        assert all((p.cost > 0) == (p.qty > 0) for p in held.values()) or b == UNALLOCATED, (b, held)
        if book.purpose == "FVOCI":   # 기타포괄손익에는 평가분만 남아요: 처분손익은 곧바로 이익잉여금으로
            assert -per_book.get((b, "3110"), 0) == per_book.get((b, "1130"), 0)
            assert not any(per_book.get((b, c), 0) for c in ("4010", "5010", "4020", "5020", "1110"))
        else:
            net = -per_book.get((b, "4020"), 0) - per_book.get((b, "5020"), 0)
            assert net == per_book.get((b, "1110"), 0)
            assert not any(per_book.get((b, c), 0) for c in ("3110", "3120", "1130"))
    ties = allocation.book_tie(led, bl)
    assert all(t.ok and t.unexplained == 0 for t in ties), [t for t in ties if not t.ok]


def check_rows_kept(conn, seen: dict[str, Counter]) -> None:
    """한 번 쓴 행은 바뀌지 않아요: 수정 금지 테이블마다 앞서 본 행이 그대로 있어야 해요 (R-04)."""
    for table in APPEND_ONLY_TABLES:
        now = Counter(r[0] for r in conn.execute(f"select md5(t::text) from {table} t"))   # noqa: S608
        before = seen.get(table, Counter())
        assert not before - now, f"{table}: 앞서 쓴 행이 바뀌었거나 사라졌어요"
        seen[table] = now


class AllocationMachine(RuleBasedStateMachine):

    @initialize(cash_=st.integers(20_000_000, 300_000_000),
                start_prices=st.fixed_dictionaries({s: prices for s in SYMBOLS}),
                opening=st.lists(st.tuples(st.sampled_from(SYMBOLS), st.integers(1, 200), prices), max_size=2,
                                 unique_by=lambda t: t[0]),
                ratio=st.sampled_from(RATIOS))
    def start(self, cash_, start_prices, opening, ratio):
        self.conn = conn = psycopg.connect(URL, autocommit=True)
        conn.execute("drop schema if exists public cascade; create schema public")
        PostgresLedgerStore(conn).init_schema()
        for inst in INSTRUMENTS.values():
            add_instrument(conn, inst)
        self.day = START
        self.broker = SimBroker(CAL, FEES, INSTRUMENTS, cash_, start_prices, self.day)
        for sym, qty, price in opening:                       # 원장 시작 전 보유: 기본 장부 몫
            self.broker.positions[sym] = [qty, qty * price]
        open_books(load_books(conn, CAL, FEES), self.broker, self.day)
        with as_("kim"):                                      # kim: 작성 + 셀프 승인, park: 남이 요청한 것을 승인
            approval.add_user(conn, "kim", "김", RIGHTS_FROM)
            approval.grant(conn, "kim", "RIGHTS_ADMIN", RIGHTS_FROM)
            approval.add_user(conn, "park", "박", RIGHTS_FROM)
            for u in ("kim", "park"):
                approval.grant(conn, u, "ORDER_WRITE", RIGHTS_FROM)
                approval.grant(conn, u, "ORDER_APPROVE", RIGHTS_FROM, self_approve=(u == "kim"))
        allocation.set_uses_books(conn, ACCT, True, "장부 배분 시작")
        allocation.add_book(conn, ACCT, "FVOCI", "전략적 지분", opened_on=self.day)
        allocation.add_book(conn, ACCT, "FVPL", "신사업부", opened_on=self.day)
        if ratio:
            allocation.add_ratio(conn, ACCT, "기본 운용", allocation.parse_ratio(ratio), make_default=True)
        self.specs: dict[tuple[dt.date, str], dict[str, int]] = {}   # (주문일, 증권사 주문번호) -> 요청 줄의 장부 배분
        self.direct: set[tuple[dt.date, str]] = set()                 # 결재 요청 없이 나간 주문
        self.seen: dict[str, Counter] = {}
        self.restart()

    def teardown(self):
        if getattr(self, "conn", None) is not None:
            self.conn.close()

    # ----- 도우미 -----

    @property
    def now(self):
        return dt.datetime.combine(self.day, dt.time(10))

    @property
    def led(self):
        return self.books.ledger

    def restart(self):
        """장중 실행(`run`)을 다시 띄운 것처럼: 원장을 DB에서 읽고 오늘 주문을 되살린 뒤 시작 조회를 해요."""
        self.books = load_books(self.conn, CAL, FEES)
        self.runner = IntradayRunner(self.books, self.broker, self.day, queue.Queue(), monotonic=lambda: 0.0,
                                     out=lambda line: None, settle_wait=lambda: None, now=lambda: self.now)
        self.session = self.runner.session
        self.runner.poll("시작 시 확인")

    def book_ledger(self):
        return allocation.book_ledger(self.conn, self.led, ACCT)

    def live_orders(self):
        return [o for o in self.broker.daily_orders(self.day)
                if o.filled_qty + o.canceled_qty + o.rejected_qty < o.qty]

    def order_no(self, client_id):
        return self.conn.execute("select order_no from oms_order_acks where client_id = %s", (client_id,)).fetchone()[0]

    def request(self, line, spec, fills=()):
        """결재 요청(셀프 승인) → 전송 → `fills`(남은 수량의 몇 %, 가격)만큼 부분체결. 거절이면 None."""
        before = len(self.broker.daily_orders(self.day))
        try:
            with as_("kim"):
                (key,), _ = approval.submit(self.books, self.day, self.day, [line], self_approve=True, now=self.now,
                                            weight_limit=WIDE, allocations=[spec])
        except REFUSALS as e:
            event(f"요청 거절: {type(e).__name__}" + (f" {str(e)[:60]}" if os.environ.get("MINISTP_PROPERTY_DEBUG") else ""))
            assert len(self.broker.daily_orders(self.day)) == before
            return None
        fixed = allocation.line_books(self.conn, key.trade_date, key.request_no)[1]
        assert sum(fixed.values()) == line.qty and all(q > 0 for q in fixed.values())
        if spec:
            assert fixed == spec                                  # 고른 배분은 그대로 고정돼요
        sent = approval.send_approved(self.books, self.session, self.day, weight_limit=WIDE, now=self.now)
        for s in sent:
            if s.client_id and not s.unknown:
                no = self.order_no(s.client_id)
                self.specs[self.day, no] = fixed
                event("요청 전송")
                for percent, price in fills:
                    self._fill(no, percent, price)
            else:
                event("전송 실패")
        return fixed

    def _fill(self, order_no, percent, price):
        """오늘 주문의 남은 수량 가운데 percent%(적어도 1주)를 price에 체결하고 바로 조회해요."""
        o = next(o for o in self.broker.daily_orders(self.day) if o.order_no == order_no)
        left = o.qty - o.filled_qty - o.canceled_qty
        qty = min(left, max(1, left * percent // 100))
        if left <= 0 or (o.side == "SELL" and self.broker.positions.get(o.symbol, [0, 0])[0] < qty):
            return
        self.broker.fill(order_no, qty, price)
        booked = self.runner.poll()                           # 체결마다 바로 조회 (체결통보가 살아 있는 평소 운영)
        assert len(booked) == 1
        event("체결")

    # ----- 규칙: 주문 -----

    @rule(data=st.data(), sym=st.sampled_from(SYMBOLS), qty=st.integers(1, 120),
          how=st.sampled_from(["고른 배분", "고른 배분", "맡김"]), fills=fills_)
    def request_buy(self, data, sym, qty, how, fills):
        spec = None
        if how == "고른 배분":
            ids = data.draw(st.lists(st.sampled_from(BOOKS), min_size=1, max_size=3, unique=True), label="books")
            if sym == "ET":
                ids = [b for b in ids if b != FVOCI] or ["B0001"]     # FVOCI 지정은 주식만 (거절은 따로 봐요)
            cuts = sorted(data.draw(st.lists(st.integers(1, qty), max_size=len(ids) - 1), label="cuts"))
            parts = [b - a for a, b in zip([0, *cuts], [*cuts, qty])]
            spec = {b: q for b, q in zip(sorted(ids), parts) if q}
        self.request(Line(sym, Side.BUY, qty, self.broker.prices[sym]), spec, fills)

    @rule(sym=st.sampled_from(SYMBOLS), qty=st.integers(1, 20))
    def an_etf_is_never_designated_fvoci(self, sym, qty):
        """R-120: FVOCI는 지분상품(주식)만. ETF 매수 줄을 FVOCI 장부에 배분한 요청은 거절돼요."""
        if sym != "ET":
            return
        events = len(self.led.events)
        with as_("kim"), pytest.raises(AllocationError):
            approval.submit(self.books, self.day, self.day, [Line("ET", Side.BUY, qty, self.broker.prices["ET"])],
                            self_approve=True, now=self.now, weight_limit=WIDE, allocations=[{FVOCI: qty}])
        assert len(self.led.events) == events

    @rule(data=st.data(), how=st.sampled_from(["고른 배분", "맡김"]), fills=fills_)
    def request_sell(self, data, how, fills):
        can = {k: q for k, q in allocation.book_sellable(self.conn, self.led, ACCT, self.day).items()
               if q > 0 and k[0] != UNALLOCATED}
        if not can:
            return
        sym = data.draw(st.sampled_from(sorted({s for _, s in can})), label="symbol")
        mine = {b: q for (b, s), q in sorted(can.items()) if s == sym}
        if how == "고른 배분":
            spec = {b: data.draw(st.integers(0, q), label=f"sell {b}") for b, q in mine.items()}
            spec = {b: q for b, q in spec.items() if q}
            if not spec:
                return
            qty = sum(spec.values())
        else:
            spec, qty = None, data.draw(st.integers(1, sum(mine.values())), label="qty")
        self.request(Line(sym, Side.SELL, qty, self.broker.prices[sym]), spec, fills)

    @rule(data=st.data(), sym=st.sampled_from(SYMBOLS), side=st.sampled_from([Side.BUY, Side.SELL]),
          qty=st.integers(1, 60), fills=fills_)
    def order_without_a_request(self, data, sym, side, qty, fills):
        """결재 요청 없이 시스템에서 바로 나간 주문: 체결되면 미배분으로 남아요 (12/2 결정)."""
        if side is Side.SELL:
            free = sum(q for (b, s), q in allocation.book_sellable(self.conn, self.led, ACCT, self.day).items()
                       if s == sym and b != UNALLOCATED)
            if not free:
                return
            qty = min(qty, free)
        cid = self.session.submit(self.day, sym, side, qty, self.broker.prices[sym])
        if cid is not None:
            self.direct.add((self.day, self.order_no(cid)))
            event("요청 없는 주문")
            for percent, price in fills:
                self._fill(self.order_no(cid), percent, price)

    @precondition(lambda self: self.live_orders())
    @rule(data=st.data(), percent=st.sampled_from([1, 30, 50, 100, 100]), price=prices)
    def fill(self, data, percent, price):
        o = data.draw(st.sampled_from(sorted(self.live_orders(), key=lambda o: o.order_no)), label="order")
        self._fill(o.order_no, percent, price)

    @precondition(lambda self: self.live_orders())
    @rule(data=st.data())
    def cancel(self, data):
        o = data.draw(st.sampled_from(sorted(self.live_orders(), key=lambda o: o.order_no)), label="order")
        self.runner.cancel(self.session._by_broker_no[o.order_no].client_id)

    @rule(sym=st.sampled_from(SYMBOLS), price=prices)
    def move_price(self, sym, price):
        self.broker.prices[sym] = price

    @rule()
    def restart_process(self):
        self.restart()

    # ----- 규칙: 미배분 확정, 배분 정정 -----

    @precondition(lambda self: allocation.unallocated(self.conn, ACCT))
    @rule()
    def assign_unallocated(self):
        self._assign_all()

    def _assign_all(self):
        for u in allocation.unallocated(self.conn, ACCT):
            try:
                with as_("kim"):
                    got = allocation.assign_execution(self.conn, self.led, ACCT, u.exec_id, "요청 없이 나간 주문",
                                                      self.day)
            except AllocationError:
                # 매도를 나눌 장부 보유가 모자란 경우뿐이에요: 같은 종목의 미배분 매수가 아직 확정 전
                assert u.side == "SELL"
                event("미배분 매도 확정 보류")
                continue
            assert sum(got.values()) == u.qty
            if u.side == "BUY":
                assert FVOCI not in got                           # 체결 뒤에는 FVOCI로 보내지 않아요
            event("미배분 확정")

    @rule(data=st.data())
    def request_fix(self, data):
        bl = self.book_ledger()
        open_fills = [f for f in bl.fills if f.book_id != UNALLOCATED and not self.led.is_closed(
            book_date(next(e for e in self.led.events if isinstance(e, ExecutionEvent) and e.exec_id == f.exec_id)))]
        if not open_fills:
            return
        f = data.draw(st.sampled_from(sorted(open_fills, key=lambda f: (f.exec_id, f.book_id))), label="fill")
        others = [b for b in BOOKS if b != f.book_id]
        to = data.draw(st.sampled_from([b for b in others if b != FVOCI] * 3 + others), label="to")   # FVOCI는 가끔만
        qty = data.draw(st.integers(1, f.qty), label="qty")
        try:
            with as_("kim"):
                allocation.request_fix(self.conn, self.led, ACCT, f.exec_id, f.book_id, to, qty, "장부를 잘못 골랐음",
                                       self.day)
            assert to != FVOCI                                    # FVOCI로 옮기는 정정은 받지 않아요
            event("배분 정정 요청")
        except AllocationError:
            event("배분 정정 요청 거절")

    @precondition(lambda self: allocation.fixes(self.conn, ACCT, status="PENDING"))
    @rule(approve=st.booleans())
    def decide_fixes(self, approve):
        self._decide_fixes(approve)

    def _decide_fixes(self, approve):
        for f in allocation.fixes(self.conn, ACCT, status="PENDING"):
            with as_("kim"), pytest.raises(AllocationError):      # 요청한 사람은 승인하지 못해요
                allocation.decide_fix(self.conn, self.led, ACCT, f.fix_date, f.fix_no, True, None, self.day)
            with as_("park"):
                try:
                    allocation.decide_fix(self.conn, self.led, ACCT, f.fix_date, f.fix_no, approve,
                                          None if approve else "필요 없음", self.day)
                    event("배분 정정 승인" if approve else "배분 정정 반려")
                except AllocationError:                           # 그 사이 팔아서 더는 옮길 수 없는 정정
                    allocation.decide_fix(self.conn, self.led, ACCT, f.fix_date, f.fix_no, False, "더는 못 옮김",
                                          self.day)
                    event("배분 정정 승인 거절")

    # ----- 규칙: 돈 -----

    @rule(amount=st.integers(1, 30_000_000), book=st.sampled_from([None, *BOOKS]))
    def deposit(self, amount, book):
        cash.deposit(self.books, self.day, amount, "입금", today=self.day, book=book)
        self.broker.move_cash(amount)

    @precondition(lambda self: self.led.withdrawable() > 0)
    @rule(data=st.data(), book=st.sampled_from([None, *BOOKS]))
    def withdraw(self, data, book):
        amount = data.draw(st.integers(1, self.led.withdrawable()), label="amount")
        held = sum(-s.signed for s in self.led.pending_settlements() if s.signed < 0)
        open_buys = sum((o.qty - o.filled_qty - o.canceled_qty) * self.broker.prices[o.symbol] * 2
                        for o in self.live_orders() if o.side == "BUY")
        if amount > self.led.withdrawable() - open_buys - held:   # 나가 있는 매수 주문이 체결될 돈은 남겨요
            return
        cash.withdraw(self.books, self.day, amount, "출금", today=self.day, book=book)
        self.broker.move_cash(-amount)

    @rule(data=st.data())
    def move_cash_between_books(self, data):
        have = {b: v for b, v in allocation.book_cash(self.led, self.book_ledger()).books.items()
                if v > 0 and b in BOOKS}
        if not have:
            return
        src = data.draw(st.sampled_from(sorted(have)), label="from")
        dst = data.draw(st.sampled_from([b for b in BOOKS if b != src]), label="to")
        amount = data.draw(st.integers(1, have[src]), label="amount")
        try:
            with as_("kim"):
                cash.request_book_move(self.books, self.day, src, dst, amount, "사업부 자금 재배정", today=self.day)
            event("장부 간 대체 요청")
        except OpsError:
            event("장부 간 대체 요청 거절")                         # 승인을 기다리는 다른 대체가 그 돈을 잡고 있어요

    @precondition(lambda self: cash.book_move_requests(self.conn, ACCT, status="PENDING"))
    @rule(approve=st.booleans())
    def decide_moves(self, approve):
        self._decide_moves(approve)

    def _decide_moves(self, approve):
        for r in cash.book_move_requests(self.conn, ACCT, status="PENDING"):
            journal, units = self.led.journal, self.led.units
            with as_("park"):
                try:
                    cash.decide_book_move(self.books, r.move_date, r.move_no, approve,
                                          None if approve else "필요 없음", today=self.day)
                    event("장부 간 대체 승인" if approve else "장부 간 대체 반려")
                except OpsError:
                    cash.decide_book_move(self.books, r.move_date, r.move_no, False, "더는 못 옮김", today=self.day)
            assert (self.led.journal, self.led.units) == (journal, units)   # 계좌 전표·좌수는 그대로

    # ----- 규칙: 현금배당 -----

    @rule(sym=st.sampled_from(SYMBOLS), per_share=st.integers(1, 5_000), back=st.integers(0, 2), wait=st.integers(1, 4))
    def register_dividend(self, sym, per_share, back, wait):
        record = self.day
        for _ in range(back):
            record = max(START, record - dt.timedelta(days=1))
        pay = CAL.add_business_days(record, 1 + wait)
        try:
            rights.add_dividend(self.conn, sym, record, pay, per_share)
            event("배당 등록")
        except OpsError:
            pass                                                  # 같은 종목·같은 기준일 권리가 이미 있어요

    @rule(data=st.data())
    def cancel_dividend(self, data):
        live = [a for a in rights.list_actions(self.conn) if not a.canceled]
        if not live:
            return
        a = data.draw(st.sampled_from(sorted(live, key=lambda a: a.action_id)), label="action")
        try:
            rights.cancel_action(self.conn, a.action_id, "공시 정정")
            event("배당 취소")
        except OpsError:
            pass                                                  # 이미 입금된 권리는 취소하지 못해요

    def _pay_dividends_at_the_broker(self):
        """오늘 마감이 입금으로 기록할 배당만큼 증권사 예수금을 늘려요 (R-57·R-23: ETF 분배금만 14% + 1.4%)."""
        for a in rights.list_actions(self.conn):
            if a.canceled or a.pay_date > self.day:
                continue
            have = self.led.dividends().get(a.action_id)
            if have is None and a.accrual_date(CAL) <= self.day:
                _, gross = a.entitlement(self.led)
            elif have is not None and have.status == "ACCRUED":
                gross = have.accrued
            else:
                continue
            if gross > 0:
                tax = int(gross * Decimal("0.14")) + int(gross * Decimal("0.014")) if a.symbol == "ET" else 0
                self.broker.move_cash(gross - tax)

    # ----- 규칙: 일 마감과 다음 날 -----

    @rule(days=st.integers(1, 3), tidy=st.booleans(), approve=st.booleans())
    def close_and_next_day(self, days, tidy, approve):
        if tidy:                                                  # 걸린 일을 정리하고 마감하는 날
            self._assign_all()
            self._decide_fixes(approve)
            self._decide_moves(approve)
        self._pay_dividends_at_the_broker()
        waiting = (bool(allocation.unallocated(self.conn, ACCT, upto=self.day))
                   or bool(allocation.fixes(self.conn, ACCT, status="PENDING", upto=self.day))
                   or bool(cash.book_move_requests(self.conn, ACCT, status="PENDING", upto=self.day)))
        report = daily_close(self.books, self.broker, self.day)
        assert report.clean, [r for r in report.results if r.status is not Status.MATCH]
        assert not [a for a in report.anomalies if a.kind != "SUBMIT_FAILED"], report.anomalies
        assert report.closed == (not waiting), report.notes       # 걸린 일이 없으면 마감, 있으면 그 이유로 안 됨
        event("일 마감" if report.closed else "마감 보류 (미배분·정정·대체 대기)")
        checks = integrity_report(self.conn, CAL, FEES, INSTRUMENTS)
        assert all(c.ok for c in checks), [c for c in checks if not c.ok]
        again = PostgresLedgerStore(self.conn).load(CAL, FEES, INSTRUMENTS)
        assert (again.events, again.journal, again.positions()) == (self.led.events, self.led.journal,
                                                                    self.led.positions())
        # 방금 평가했으니: 장부마다의 금융자산 + 평가조정을 다 더하면 계좌의 평가금액이에요. 미배분 체결이 남은 동안은
        # 아니에요(미배분 매도로 계좌가 다 판 종목을 장부는 아직 들고 있어 그 장부의 평가가 미뤄져요): 그때는 마감도 안 돼요.
        bl = self.book_ledger()
        if not allocation.unallocated(self.conn, ACCT):
            mv = sum(v for (_, code), v in bl.balances().items() if code in ("1100", "1110", "1120", "1130"))
            assert mv == report.nav.market_value
        if report.closed:                                         # 확정 저장한 장부 전표 = 지금 다시 계산한 값
            stored_through = allocation.book_journal_stored_through(self.conn, ACCT)
            assert stored_through is None or stored_through <= self.day
            assert not allocation.book_journal_drift(self.conn, self.led, ACCT,
                                                     allocation.book_vouchers(self.conn, self.led, ACCT, bl),
                                                     allocation.stored_book_journal(self.conn, ACCT))
        for _ in range(days):
            self.day = CAL.add_business_days(self.day, 1)
        self.broker.set_day(self.day)
        self.restart()

    # ----- 불변식 (매 단계) -----

    @invariant()
    def books_add_up_to_the_account(self):
        if not hasattr(self, "books"):
            return
        led, bl = self.led, self.book_ledger()
        got = check_fills(self.conn, led, bl)
        waiting = {u.exec_id for u in allocation.unallocated(self.conn, ACCT)}
        assert all((u.split("-")[0], u.split("-")[1]) in {(f"{d:%Y%m%d}", no) for d, no in self.direct}
                   for u in waiting)                                     # 미배분은 요청 없이 나간 주문의 체결뿐
        for order, spec in self.specs.items():                           # 누적 목표 방식
            done = got.get(order, Counter())
            assert all(done[b] <= spec.get(b, 0) for b in done), (order, spec, done)
            b_order = next((o for o in self.broker.daily_orders(order[0]) if o.order_no == order[1]), None)
            if b_order is not None and b_order.filled_qty == b_order.qty:
                assert dict(done) == spec, (order, spec, done)
        check_books(led, bl)

    @invariant()
    def written_rows_never_change(self):
        if hasattr(self, "books"):
            check_rows_kept(self.conn, self.seen)


# 평소(PR마다)에는 12가지, 깊게 돌릴 때는 MINISTP_DB_PROPERTY_EXAMPLES=300처럼 늘려요 (.github/workflows/properties.yml).
EXAMPLES = int(os.environ.get("MINISTP_DB_PROPERTY_EXAMPLES", "12"))
AllocationMachine.TestCase.settings = settings(
    max_examples=EXAMPLES, stateful_step_count=40, deadline=None,
    phases=(Phase.explicit, Phase.reuse, Phase.generate, Phase.target, Phase.shrink),   # explain은 DB 시험에 너무 느려요
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much, HealthCheck.data_too_large])
TestAllocationInvariants = AllocationMachine.TestCase


# ---------- 무작위 시험이 찾은 것 (2026-12-11) ----------

def test_a_working_sell_order_keeps_the_shares_of_its_book():
    """찾은 결함 2 (v1.96): 증권사에 나가 있는 매도 주문의 미체결 잔량은 그 장부가 이미 팔기로 한 주식이에요.
    고치기 전에는 전송된 주문을 세지 않아 같은 장부의 주식을 한 번 더 팔 수 있었어요: 계좌 합계로는 다른 장부의 보유가
    있어 주문 검증을 통과하고, 둘 다 체결되면 그 장부 보유가 음수가 됐어요."""
    m = AllocationMachine()
    try:
        m.start(cash_=50_000_000, start_prices={"KP": 10_000, "KQ": 10_000, "ET": 10_000},
                opening=[("KP", 10, 10_000)], ratio=None)                       # 기본 장부 B0001에 10주
        assert m.request(Line("KP", Side.BUY, 10, 10_000), {"B0003": 10}, fills=[(100, 10_000)])   # B0003에 10주
        assert m.request(Line("KP", Side.SELL, 6, 10_000), {"B0001": 6})        # B0001의 6주 매도가 나가 있어요 (미체결)
        (working,) = m.live_orders()
        assert allocation.book_sellable(m.conn, m.led, ACCT, m.day)["B0001", "KP"] == 4
        with as_("kim"), pytest.raises(AllocationError, match="장부 B0001에서 팔 수 있는 수량은 4주"):
            approval.submit(m.books, m.day, m.day, [Line("KP", Side.SELL, 6, 10_000)], self_approve=True, now=m.now,
                            weight_limit=WIDE, allocations=[{"B0001": 6}])
        assert m.request(Line("KP", Side.SELL, 12, 10_000), None) == {"B0001": 3, "B0003": 9}   # 규칙도 남은 수량 비율로 (4:10)
        m._fill(working.order_no, 50, 10_000)                                   # 3주 체결: 잡힌 수량은 그대로 (보유 7 − 잔량 3 − 3)
        assert allocation.book_sellable(m.conn, m.led, ACCT, m.day)["B0001", "KP"] == 1
        m.runner.cancel(m.session._by_broker_no[working.order_no].client_id)    # 취소하면 잔량 3주가 풀려요
        assert allocation.book_sellable(m.conn, m.led, ACCT, m.day)["B0001", "KP"] == 4
        m.books_add_up_to_the_account()
    finally:
        m.teardown()


def test_a_late_unallocated_sell_leaves_the_shares_a_book_already_sells():
    """찾은 것 (12/30 야간 무작위 시험, 이슈 #201): 미배분 매도를 확정할 때 장부 보유만 보고 나눠, 그 장부가 이미 내 둔
    매도 주문의 주식까지 가져갔어요. 그 주문이 체결되자 장부 보유가 음수가 됐어요. 이제 확정도 주문 검증처럼 결재 중이거나
    나가 있는 매도 수량을 빼고 나눠요."""
    m = AllocationMachine()
    try:
        m.start(cash_=50_000_000, start_prices={"KP": 10_000, "KQ": 10_000, "ET": 10_000},
                opening=[("KP", 10, 10_000)], ratio=None)                       # 기본 장부 B0001에 10주
        assert m.request(Line("KP", Side.BUY, 10, 10_000), {"B0003": 10}, fills=[(100, 10_000)])   # B0003에 10주
        assert m.request(Line("KP", Side.SELL, 8, 10_000), {"B0001": 8})        # B0001의 8주 매도가 나가 있어요 (미체결)
        (working,) = m.live_orders()
        cid = m.session.submit(m.day, "KP", Side.SELL, 6, 10_000)               # 요청 없이 6주 매도, 다 체결
        m._fill(m.order_no(cid), 100, 10_000)
        (u,) = allocation.unallocated(m.conn, ACCT)
        with as_("kim"):                                                        # 남은 몫 B0001 2주 : B0003 10주
            assert allocation.assign_execution(m.conn, m.led, ACCT, u.exec_id, "요청 없이 나간 주문", m.day) == {
                "B0001": 1, "B0003": 5}
        m._fill(working.order_no, 100, 10_000)                                  # 나가 있던 8주가 체결돼도 B0001은 1주
        assert allocation.book_ledger(m.conn, m.led, ACCT).positions["B0001"]["KP"].qty == 1
        m.books_add_up_to_the_account()
    finally:
        m.teardown()
