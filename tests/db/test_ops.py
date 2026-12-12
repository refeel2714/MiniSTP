"""Daily operation on a persistent ledger, against a simulated paper account.

The scenario follows the real paper account: one KODEX 200 share bought on
2026-11-18 (80,540 won, fee 10 won) and settled on 11-20 before MiniSTP opens
its books.
"""
import datetime as dt
import os

import pytest

from ministp import __main__ as cli
from ministp.broker import BrokerBalance, BrokerOrder, BrokerPosition, OrderAck
from ministp.cli import krx_calendar
from ministp.fees import FeeSchedule
from ministp.instruments import AssetType, Instrument, Market
from ministp.ledger import Side
from ministp.ops import (OpsError, add_instrument, clean_streak, daily_close, load_books,
                         open_books, place_order, recon_days, resolve_break)
from ministp.recon import Cause, Status

psycopg = pytest.importorskip("psycopg")
URL = os.environ.get("MINISTP_TEST_DATABASE_URL")
pytestmark = [pytest.mark.db,
              pytest.mark.skipif(not URL, reason="MINISTP_TEST_DATABASE_URL not set")]

KODEX = Instrument("069500", "KODEX 200", Market.KOSPI, AssetType.ETF)
SAMSUNG = Instrument("005930", "삼성전자", Market.KOSPI, AssetType.STOCK)   # FVOCI 장부에는 주식만 (R-120)
CAL = krx_calendar()
FEES = FeeSchedule.kis_paper()
D = dt.date.fromisoformat


class SimBroker:
    """Paper account: positions on trade date, cash on T+2, fee 0.015% truncated to 10 won."""

    def __init__(self, cash=100_000_000):
        self.cash = cash
        self.pending: list[tuple[dt.date, int]] = []  # (settle date, signed cash)
        self.positions: dict[str, list[int]] = {}
        self.orders: dict[dt.date, dict[str, BrokerOrder]] = {}
        self.prices = {"069500": 80_540, "005930": 80_000}
        self.instruments = {"069500": KODEX, "005930": SAMSUNG}
        self.today = D("2026-11-18")
        self.cash_skew = 0
        self.calls = []

    # --- scenario helpers ---
    def set_day(self, day):
        self.today = day
        for sd, amt in [p for p in self.pending if p[0] <= day]:
            self.cash += amt
            self.pending.remove((sd, amt))

    def fill(self, order_no, price):
        o = self.orders[self.today][order_no]
        gross = o.qty * price
        fee = FEES.costs(self.instruments.get(o.symbol, KODEX), o.side == "SELL", gross)
        pos = self.positions.setdefault(o.symbol, [0, 0])
        if o.side == "BUY":
            pos[0] += o.qty
            pos[1] += gross
            signed = -(gross + fee.commission)
        else:
            pos[1] = pos[1] * (pos[0] - o.qty) // pos[0]   # KIS: 매입평균가 그대로, 잔여 매입금액 절사
            pos[0] -= o.qty
            signed = gross - fee.commission - fee.taxes
        self.pending.append((CAL.settlement_date(self.today, _cycle()), signed))
        self.orders[self.today][order_no] = BrokerOrder(o.order_no, o.symbol, o.side, o.qty,
                                                        o.qty, gross, 0, 0)

    # --- gateway ---
    def get_balance(self):
        proj = self.cash + sum(a for _, a in self.pending)
        pos = {s: BrokerPosition(s, q, c) for s, (q, c) in self.positions.items() if q}
        return BrokerBalance(pos, self.cash + self.cash_skew, proj + self.cash_skew,
                             ({"output2": [{"dnca_tot_amt": str(self.cash)}]},))

    def get_price(self, symbol):
        return self.prices[symbol]

    def place_order(self, symbol, side, qty, limit_price):
        day = self.orders.setdefault(self.today, {})
        no = f"{len(day) + 1:010d}"
        day[no] = BrokerOrder(no, symbol, side, qty, 0, 0, 0, 0)
        self.calls.append(("order", symbol, side, qty))
        return OrderAck(no, "00950")

    def cancel_order(self, ack):
        o = self.orders[self.today][ack.order_no]
        if o.filled_qty + o.canceled_qty >= o.qty:
            raise RuntimeError("APBK0917 정정취소가능수량 없음")
        self.orders[self.today][ack.order_no] = BrokerOrder(o.order_no, o.symbol, o.side, o.qty, o.filled_qty,
                                                            o.filled_amount, o.qty - o.filled_qty, 0)
        self.calls.append(("cancel", ack.order_no))

    def daily_orders(self, day):
        return list(self.orders.get(day, {}).values())


def _cycle():
    from ministp.calendar import SettlementCycle
    return SettlementCycle.t_plus(2)


@pytest.fixture
def conn():
    with psycopg.connect(URL, autocommit=True) as c:
        c.execute("drop schema if exists public cascade; create schema public")
        from ministp.store import PostgresLedgerStore
        PostgresLedgerStore(c).init_schema()
        add_instrument(c, KODEX)
        yield c


@pytest.fixture
def broker():
    """The real account's state: 1 share bought 11-18 outside MiniSTP, settles 11-20."""
    b = SimBroker()
    no = b.place_order("069500", "BUY", 1, None).order_no
    b.fill(no, 80_540)
    b.calls.clear()
    return b


def books(conn):
    return load_books(conn, CAL, FEES)


def let_me_order(conn, *users):
    """모든 주문은 결재를 거쳐요(R-99~101). 이 PC 사용자(와 `users`)를 등록하고 작성·셀프 승인을 줘요."""
    from ministp import approval, audit
    since = D("2026-01-01")
    me = audit.os_user()
    with audit.acting_as("CLI", me):
        approval.add_user(conn, me, "운영자", since)
        approval.grant(conn, me, "RIGHTS_ADMIN", since)
        for u in (me, *users):
            if u != me:
                approval.add_user(conn, u, u, since)
            approval.grant(conn, u, "ORDER_WRITE", since)
            approval.grant(conn, u, "ORDER_APPROVE", since, self_approve=True)
    return me


def test_open_waits_for_settlement_then_starts_from_broker(conn, broker):
    broker.set_day(D("2026-11-19"))
    with pytest.raises(OpsError, match="미결제"):
        open_books(books(conn), broker, D("2026-11-19"))

    broker.set_day(D("2026-11-20"))
    assert broker.cash == 99_919_450
    open_books(books(conn), broker, D("2026-11-20"))
    led = books(conn).ledger  # reloaded from the DB
    assert led.cash_balance() == 99_919_450
    assert led.position("069500").qty == 1 and led.position("069500").book_cost == 80_540
    assert led.units == 99_919_450 + 80_540
    with pytest.raises(OpsError, match="이미"):
        open_books(books(conn), broker, D("2026-11-20"))


def test_order_daily_settle_and_streak(conn, broker):
    broker.set_day(D("2026-11-20"))
    open_books(books(conn), broker, D("2026-11-20"))

    # 11-20: buy 2 more, filled while the command waits
    day = D("2026-11-20")
    waits = iter([True, False])

    def wait():
        if broker.orders[day]["0000000001"].filled_qty == 0:
            broker.fill("0000000001", 80_000)
        return next(waits)

    broker.orders[day] = {}
    session, cid = place_order(books(conn), broker, day, "069500", Side.BUY, 2, wait=wait)
    assert cid == "S20261120-0001"
    assert session.executions_of(cid) == ["20261120-0000000001-1"]
    assert conn.execute("select outcome, order_no from oms_order_acks").fetchall() == [
        ("ACCEPTED", "0000000001")]

    rep = daily_close(books(conn), broker, day)
    assert rep.booked == []          # already booked by the order command
    assert rep.clean, rep.results
    # cash 99,919,450 - payable (160,000 + fee 20) + 3 shares at the 80,540 close
    assert rep.nav.net_assets == 99_919_450 - 160_020 + 3 * 80_540
    assert clean_streak(conn, CAL, day) == 1

    # re-running the same day only re-reconciles
    rep2 = daily_close(books(conn), broker, day)
    assert rep2.nav is None and rep2.notes and rep2.clean

    # 11-23 (Mon): nothing settles yet; 11-24: the 11-20 buy settles
    broker.set_day(D("2026-11-23"))
    assert daily_close(books(conn), broker, D("2026-11-23")).settled == []
    broker.set_day(D("2026-11-24"))
    rep = daily_close(books(conn), broker, D("2026-11-24"))
    assert rep.settled == ["20261120-0000000001-1"] and rep.clean
    assert clean_streak(conn, CAL, D("2026-11-24")) == 3
    assert books(conn).store.verify(books(conn).ledger) == []


def test_fill_after_order_command_is_booked_by_daily(conn, broker):
    day = D("2026-11-20")
    broker.set_day(day)
    open_books(books(conn), broker, day)
    broker.orders[day] = {}
    _, cid = place_order(books(conn), broker, day, "069500", Side.BUY, 1, limit_price=80_000)
    broker.fill("0000000001", 80_000)  # fills later in the day
    rep = daily_close(books(conn), broker, day)
    assert rep.booked == ["20261120-0000000001-1"] and rep.clean


def test_an_order_after_a_refused_one_and_a_restart_gets_a_new_number(conn, broker):
    """Found by the random operations test: the order check refuses #2 (never stored), #3 is placed,
    and the next process used to count 2 stored rows and hand out #3 again (duplicate order)."""
    day = D("2026-11-20")
    broker.set_day(day)
    open_books(books(conn), broker, day)
    broker.orders[day] = {}
    session, first = place_order(books(conn), broker, day, "069500", Side.BUY, 1, limit_price=80_000)
    assert session.submit(day, "069500", Side.SELL, 99) is None            # refused: short sell
    third = session.submit(day, "069500", Side.BUY, 1, limit_price=80_000)
    assert (first, third) == ("S20261120-0001", "S20261120-0003")
    _, fourth = place_order(books(conn), broker, day, "069500", Side.BUY, 1, limit_price=80_000)
    assert fourth == "S20261120-0004"
    assert [r[0] for r in conn.execute("select client_id from oms_orders order by 1")] == [
        "S20261120-0001", "S20261120-0003", "S20261120-0004"]


def test_break_then_owner_resolves(conn, broker):
    day = D("2026-11-20")
    broker.set_day(day)
    open_books(books(conn), broker, day)
    broker.cash_skew = -5
    rep = daily_close(books(conn), broker, day)
    breaks = [r for r in rep.results if r.status is Status.BREAK]
    assert {(r.item, r.cause) for r in breaks} == {("CASH_D0", Cause.FEE_DIFF),
                                                   ("CASH_PROJECTED", Cause.FEE_DIFF)}
    assert clean_streak(conn, CAL, day) == 0
    assert (recon_days(conn)[day].breaks, recon_days(conn)[day].open_breaks) == (2, 2)
    ids = [i for (i,) in conn.execute("select id from recon_results where status = 'BREAK'")]
    for i in ids:
        resolve_break(conn, i, Cause.FEE_DIFF, "모의계좌 수수료 확인")
    assert clean_streak(conn, CAL, day) == 1
    assert (recon_days(conn)[day].breaks, recon_days(conn)[day].open_breaks) == (2, 0)   # 판단은 행을 지우지 않아요
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("update recon_results set status = 'MATCH'")


def test_order_from_the_app_shows_up_as_anomaly_and_break(conn, broker):
    day = D("2026-11-20")
    broker.set_day(day)
    open_books(books(conn), broker, day)
    broker.orders[day] = {}
    no = broker.place_order("069500", "BUY", 1, None).order_no  # placed in the KIS app
    broker.fill(no, 80_100)
    rep = daily_close(books(conn), broker, day)
    assert [a.kind for a in rep.anomalies] == ["UNKNOWN_ORDER"]
    assert not rep.clean


def test_cli_end_to_end(conn, broker, capsys):
    env = {"MINISTP_DATABASE_URL": URL, "MINISTP_KIS_APP_KEY": "k", "MINISTP_KIS_APP_SECRET": "s",
           "MINISTP_KIS_ACCOUNT": "12345678-01"}
    broker.set_day(D("2026-11-20"))
    kw = dict(environ=env, client_factory=lambda cfg: broker, sleep=lambda s: None)
    at = lambda h, m: (lambda: dt.datetime(2026, 11, 20, h, m))  # noqa: E731

    assert cli.run(["db-init"], now=at(8, 0), **kw) == 0  # idempotent on an existing DB
    assert cli.run(["open"], now=at(8, 0), **kw) == 0
    let_me_order(conn)
    assert cli.run(["order", "069500", "buy", "1"], now=at(8, 30), **kw) == 2  # before open
    broker.orders[D("2026-11-20")] = {}
    assert cli.run(["order", "069500", "buy", "1"], now=at(10, 0), **kw) == 0
    broker.fill("0000000001", 80_000)
    assert cli.run(["daily"], now=at(15, 0), **kw) == 2  # too early
    assert cli.run(["daily"], now=at(16, 0), **kw) == 0
    assert cli.run(["status"], now=at(16, 5), **kw) == 0
    out = capsys.readouterr().out
    assert "원장 시작: 예수금 99,919,450" in out
    assert "무오류. 무오류 연속 영업일 1 / 10 · 매도 체결 X · 매도 결제 X" in out
    assert "069500 KODEX 200: 2주" in out


def test_a_past_day_is_never_valued_at_a_later_sessions_price(conn, broker, capsys):
    """R-55 (v1.78, 12/5 리뷰 결함 7): `daily --date`로 지난 날짜를 돌릴 때 그 뒤로 장이 다시 열렸으면 증권사 현재가는
    그날 종가가 아니에요. 전에는 그 값으로 조용히 기준가를 냈어요. 이제 기준가를 내지 않고 알리고, 사람이 준 종가로만 내요.
    다음 영업일 장 시작 전에는 현재가가 곧 그날 종가라 전처럼 돼요."""
    env = {"MINISTP_DATABASE_URL": URL, "MINISTP_KIS_APP_KEY": "k", "MINISTP_KIS_APP_SECRET": "s",
           "MINISTP_KIS_ACCOUNT": "12345678-01"}
    kw = dict(environ=env, client_factory=lambda cfg: broker, sleep=lambda s: None)
    at = lambda d, h, m: (lambda: dt.datetime(2026, 11, d, h, m))  # noqa: E731
    broker.set_day(D("2026-11-20"))
    assert cli.run(["open"], now=at(20, 8, 0), **kw) == 0
    # 금요일(11/20) daily를 빠뜨리고 월요일 장 시작 전에: 현재가 = 금요일 종가
    broker.set_day(D("2026-11-23"))
    broker.orders[D("2026-11-20")] = {}
    assert cli.run(["daily", "--date", "2026-11-20"], now=at(23, 8, 30), **kw) == 0
    assert "장부 마감: 2026-11-20까지" in capsys.readouterr().out
    # 월요일(11/23) daily를 빠뜨리고 화요일 장중에: 현재가는 화요일 가격이라 월요일을 평가하지 않아요
    broker.set_day(D("2026-11-24"))
    broker.orders[D("2026-11-23")] = {}
    broker.prices["069500"] = 85_000                         # 화요일 장중 가격
    assert cli.run(["daily", "--date", "2026-11-23"], now=at(24, 10, 0), **kw) == 3
    out = capsys.readouterr().out
    assert "2026-11-23 종가를 지금은 증권사에서 받을 수 없어요" in out and "--close 069500=종가" in out
    assert "설정 이후 수익률" not in out and "장부 마감:" not in out and "순자산: 누락" in out    # 마감 점검도 알려요
    led = books(conn).ledger
    assert not led.is_closed(D("2026-11-23")) and led.nav_history()[-1].date == D("2026-11-20")
    # 그날 종가를 넣어 다시: 그 종가로 평가하고 마감해요. 감사 로그에 직접 넣은 값이 남아요
    assert cli.run(["daily", "--date", "2026-11-23", "--close", "069500=81,000"], now=at(24, 10, 5), **kw) == 0
    out = capsys.readouterr().out
    assert "직접 넣은 종가로 평가했어요: 069500 81,000" in out and "장부 마감: 2026-11-23까지" in out
    led = books(conn).ledger
    assert led.nav_history()[-1].date == D("2026-11-23")
    assert led.nav_history()[-1].net_assets == led.cash_balance() + 81_000
    detail = conn.execute("select detail from audit_log where action = 'DAILY' order by id desc limit 1").fetchone()[0]
    assert detail["manual_closes"] == {"069500": 81_000}
    # 오늘이나 장이 다시 열리기 전의 날짜에는 종가를 직접 넣지 못해요
    assert cli.run(["daily", "--close", "069500=1"], now=at(24, 16, 0), **kw) == 1
    assert "지난 날짜에만" in "".join(capsys.readouterr())
    assert cli.run(["daily", "--date", "2026-11-23", "--close", "069500"], now=at(24, 16, 0), **kw) == 1
    assert "종목=종가 형식" in "".join(capsys.readouterr())


def test_capacity_from_the_db_matches_the_session(conn, broker):
    from ministp.ops import order_capacity, session_for, stored_open_orders
    day = D("2026-11-20")
    broker.set_day(day)
    open_books(books(conn), broker, day)
    broker.orders[day] = {}
    place_order(books(conn), broker, day, "069500", Side.BUY, 3, limit_price=80_000)
    broker.fill("0000000001", 80_000)              # 1 of 3 ... partially
    o = broker.orders[day]["0000000001"]
    broker.orders[day]["0000000001"] = BrokerOrder(o.order_no, o.symbol, o.side, o.qty,
                                                   1, 80_000, 0, 0)
    session = session_for(books(conn), broker, day)
    session.sync(day)

    b = books(conn)                                  # a fresh read, as a screen would do
    assert [(x.client_id, x.remaining_qty) for x in stored_open_orders(b, day)] == [("S20261120-0001", 2)]
    cap = order_capacity(b, day, "069500", 80_540)
    assert cap.pending_buy_value == 2 * 80_000
    assert cap.held_qty == 2 and cap.sellable_qty == 2
    assert cap == session.capacity("069500", 80_540)


def test_broker_reuses_order_numbers_on_the_next_day(conn, broker):
    """KIS order numbers restart each business day: day 2's 0000000001 is a new order."""
    d1, d2 = D("2026-11-20"), D("2026-11-23")
    broker.set_day(d1)
    open_books(books(conn), broker, d1)
    broker.orders[d1] = {}
    place_order(books(conn), broker, d1, "069500", Side.BUY, 1, limit_price=80_000)
    broker.fill("0000000001", 80_000)
    assert daily_close(books(conn), broker, d1).booked == ["20261120-0000000001-1"]

    broker.set_day(d2)
    broker.orders[d2] = {}
    session, cid = place_order(books(conn), broker, d2, "069500", Side.BUY, 2, limit_price=80_000)
    assert session.oms.orders[cid].filled_qty == 0       # day 1's fill is not this order's
    broker.fill("0000000001", 80_000)
    rep = daily_close(books(conn), broker, d2)
    assert rep.booked == ["20261123-0000000001-1"] and rep.clean, rep.results
    assert books(conn).ledger.position("069500").qty == 1 + 1 + 2
    assert conn.execute("select count(*) from oms_order_acks where order_no = '0000000001'").fetchone()[0] == 2


def test_db_init_on_a_current_database_changes_nothing(conn):
    """`db-init` builds new databases only; one that already holds the ledger moves through migrations."""
    from ministp.store import PostgresLedgerStore, migrate as mg
    before = mg.fingerprint(conn)
    PostgresLedgerStore(conn).init_schema()          # what `db-init` runs
    assert mg.fingerprint(conn) == before


def test_gate_needs_a_sell_traded_and_settled_inside_the_streak(conn, broker):
    """R-74 (v1.54): 10 clean days are not enough without a sell and its T+2 settlement in them."""
    from ministp.ops import GATE_DAYS, gate_status
    assert GATE_DAYS == 10
    day = D("2026-11-20")
    broker.set_day(day)
    open_books(books(conn), broker, day)
    daily_close(books(conn), broker, day)
    g = gate_status(conn, CAL, books(conn).ledger, day)
    assert (g.streak, g.since, g.sell_traded, g.sell_settled, g.passed) == (1, day, None, None, False)
    assert g.line() == "무오류 연속 영업일 1 / 10 · 매도 체결 X · 매도 결제 X"

    sell_day = D("2026-11-23")
    broker.set_day(sell_day)
    broker.orders[sell_day] = {}
    _, cid = place_order(books(conn), broker, sell_day, "069500", Side.SELL, 1, limit_price=80_000)
    (order_no,) = broker.orders[sell_day]
    broker.fill(order_no, 80_000)
    assert daily_close(books(conn), broker, sell_day).clean
    g = gate_status(conn, CAL, books(conn).ledger, sell_day)
    assert g.sell_traded and not g.sell_settled and g.sell_text() == "체결 O · 결제 X"

    for d in (D("2026-11-24"), D("2026-11-25")):      # T+2 = 11-25
        broker.set_day(d)
        assert daily_close(books(conn), broker, d).clean
    g = gate_status(conn, CAL, books(conn).ledger, D("2026-11-25"))
    assert g.streak == 4 and g.sell_settled == g.sell_traded and not g.passed   # still 4 / 10
    assert g.line() == "무오류 연속 영업일 4 / 10 · 매도 체결 O · 매도 결제 O"


def test_v1_sell_cost_leaves_one_won_then_cost_fix_closes_it(conn, broker, capsys):
    """2026-12-01 실제 사례: 2주 중 1주 매도 뒤 장부금액 1원 차이(옛 R-32), cost-fix로 정정 (R-32 v2, v1.62)."""
    from ministp.ops import gate_status
    env = {"MINISTP_DATABASE_URL": URL, "MINISTP_KIS_APP_KEY": "k", "MINISTP_KIS_APP_SECRET": "s",
           "MINISTP_KIS_ACCOUNT": "12345678-01"}
    kw = dict(environ=env, client_factory=lambda cfg: broker, sleep=lambda s: None)
    day = D("2026-11-20")
    broker.set_day(day)
    open_books(books(conn), broker, day)
    buy_day = D("2026-11-23")
    broker.set_day(buy_day)
    broker.orders[buy_day] = {}
    place_order(books(conn), broker, buy_day, "069500", Side.BUY, 1, limit_price=80_545)
    broker.fill("0000000001", 80_545)                   # 2주 161,085 → 평균 80,542.5
    assert daily_close(books(conn), broker, buy_day).clean

    sell_day = D("2026-12-01")
    broker.set_day(sell_day)
    broker.orders[sell_day] = {}
    place_order(books(conn), broker, sell_day, "069500", Side.SELL, 1, limit_price=83_370)
    broker.fill("0000000001", 83_370)
    rep = daily_close(books(conn), broker, sell_day)
    (brk,) = [r for r in rep.results if r.status is Status.BREAK]
    assert (brk.item, brk.internal, brk.broker, brk.cause) == ("BOOK_COST", 80_543, 80_542, Cause.ROUNDING)
    g = gate_status(conn, CAL, books(conn).ledger, sell_day)
    assert g.streak == 0 and g.sell_uncounted and "세지 않았어요" in g.line()

    at = lambda: dt.datetime(2026, 12, 2, 8, 0)  # noqa: E731
    assert cli.run(["cost-fix"], now=at, **kw) == 0
    assert "069500: 장부금액 80,543 → 80,542 (-1원)" in capsys.readouterr().out
    assert books(conn).ledger.position("069500").book_cost == 80_543      # 보기만 했어요
    assert cli.run(["cost-fix", "--apply"], now=at, **kw) == 2              # 사유 없으면 안 해요
    assert cli.run(["cost-fix", "--apply", "--note", "R-32 v2 정정"], now=at, **kw) == 0
    led = books(conn).ledger                                                # 다시 읽어도 검증 통과
    assert led.position("069500").book_cost == 80_542 and led.cost_gaps() == {}
    assert led.journal[-1].kind == "COST_CORRECTION"

    nxt = D("2026-12-02")
    broker.set_day(nxt)
    assert daily_close(books(conn), broker, nxt).clean                     # 다음 날부터 일치


def test_open_is_all_or_nothing(conn, broker):
    """v1.93: 시작값(예수금 입금 + 보유 종목)은 한 트랜잭션이에요. 중간에 끊기면 아무것도 남지 않아 다시 실행할 수 있어요.
    예전에는 입금만 남아 '이미 시작됐어요'로 막혔어요."""
    from ministp.ledger import Ledger
    broker.set_day(D("2026-11-20"))
    b, real = books(conn), Ledger.open_position

    def fail(self, *a, **k):
        raise RuntimeError("전원이 나갔어요")
    Ledger.open_position = fail
    try:
        with pytest.raises(RuntimeError):
            open_books(b, broker, D("2026-11-20"))
    finally:
        Ledger.open_position = real
    assert conn.execute("select (select count(*) from ledger_events), (select count(*) from broker_snapshots),"
                        " (select count(*) from audit_log where action = 'OPEN')").fetchone() == (0, 0, 0)
    open_books(books(conn), broker, D("2026-11-20"))                  # 새 프로세스가 처음부터 다시
    led = books(conn).ledger
    assert (led.cash_balance(), led.position("069500").qty) == (99_919_450, 1)


def test_daily_of_a_day_the_books_have_passed_strikes_no_nav(conn, broker):
    """v1.93: 뒤 날짜 장부가 이미 있으면 지난 날짜의 평가·기준가·배당을 기록하지 않아요(지금 보유는 그날 보유가 아니에요).
    대사만 남기고, 그날은 다음 마감이 함께 닫아요."""
    from ministp.ledger import NavEvent, RevaluationEvent
    broker.set_day(D("2026-11-20"))
    open_books(books(conn), broker, D("2026-11-20"))
    let_me_order(conn)
    broker.set_day(D("2026-11-23"))                                    # 11-20 daily를 빠뜨린 채 다음 영업일에 매수
    no = broker.place_order("069500", "BUY", 1, None).order_no
    b = books(conn)
    b.ledger.execute("20261123-X-1", D("2026-11-23"), "069500", Side.BUY, 1, 80_000)
    broker.orders[D("2026-11-23")].pop(no)
    n = len(b.ledger.events)
    rep = daily_close(books(conn), broker, D("2026-11-20"))
    led = books(conn).ledger
    assert rep.nav is None and not rep.closed
    assert any("기준가는 산출하지 않았어요" in x for x in rep.notes)
    assert not any(isinstance(e, (NavEvent, RevaluationEvent)) for e in led.events[n:])
    assert rep.run_id and conn.execute("select count(*) from recon_results where run_id = %s",
                                       (rep.run_id,)).fetchone()[0] == len(rep.results)


def test_the_screen_books_are_kept_while_the_events_stand_and_reread_when_they_move(conn, broker):
    """BooksCache (화면 서버): the same ledger as load_books, replayed once per state of the account's events."""
    from ministp import cash
    from ministp.ledger import LedgerHaltedError
    from ministp.ops import BooksCache
    from ministp.queries import capacity_by_symbol
    day = D("2026-11-20")
    broker.set_day(day)
    open_books(books(conn), broker, day)
    cache = BooksCache()
    first = cache.load(conn, CAL, FEES)
    again = cache.load(conn, CAL, FEES)
    assert (cache.loads, cache.hits) == (1, 1) and again.ledger is first.ledger
    fresh = books(conn)
    assert first.ledger.events == fresh.ledger.events and first.ledger.journal == fresh.ledger.journal
    assert capacity_by_symbol(first, day) == capacity_by_symbol(fresh, day)

    cash.deposit(books(conn), day, 1_000_000, "추가 입금", today=day)       # the writer records an event
    moved = cache.load(conn, CAL, FEES)
    assert cache.loads == 2 and moved.ledger is not first.ledger
    assert moved.ledger.cash_balance() == books(conn).ledger.cash_balance() == first.ledger.cash_balance() + 1_000_000

    add_instrument(conn, Instrument("005930", "삼성전자", Market.KOSPI, AssetType.STOCK))   # a new symbol, no event
    assert "005930" in cache.load(conn, CAL, FEES).instruments and cache.loads == 3

    kept = cache.load(conn, CAL, FEES)
    with pytest.raises(LedgerHaltedError, match="조회용 원장"):     # read only: nothing is recorded through it
        kept.ledger.deposit(day, 1)
    assert conn.execute("select count(*) from ledger_events").fetchone()[0] == len(books(conn).ledger.events)
    clean = cache.load(conn, CAL, FEES)                               # and the touched copy is not handed out again
    assert clean.ledger is not kept.ledger and clean.ledger.events == books(conn).ledger.events


def test_a_past_days_close_comes_from_the_brokers_daily_bars(conn, broker, capsys):
    """v1.109 (12/12 사용자 '종목마다 종가를 수기로 입력하라는 거야?'): 그 뒤로 장이 다시 열린 지난 날은 증권사 일자별 시세
    (`get_close`)에서 그날 종가를 받아 평가해요. 받지 못한 종목만 전처럼 넣으라고 하고, 넣은 값이 먼저예요."""
    env = {"MINISTP_DATABASE_URL": URL, "MINISTP_KIS_APP_KEY": "k", "MINISTP_KIS_APP_SECRET": "s",
           "MINISTP_KIS_ACCOUNT": "12345678-01"}
    kw = dict(environ=env, client_factory=lambda cfg: broker, sleep=lambda s: None)
    at = lambda d, h, m: (lambda: dt.datetime(2026, 11, d, h, m))  # noqa: E731
    bars = {}
    broker.get_close = lambda sym, day: bars.get((sym, day))
    broker.set_day(D("2026-11-20"))
    assert cli.run(["open"], now=at(20, 8, 0), **kw) == 0
    broker.set_day(D("2026-11-24"))
    broker.orders[D("2026-11-20")] = {}
    broker.prices["069500"] = 85_000                         # 화요일 장중 가격: 금요일 평가에 쓰면 안 돼요
    capsys.readouterr()
    assert cli.run(["daily", "--date", "2026-11-20"], now=at(24, 10, 0), **kw) == 3     # 일봉이 없으면 전처럼
    out = capsys.readouterr().out
    assert "일자별 시세에서 2026-11-20 종가를 받지 못한 종목: 069500 (그날 시세 없음)" in out
    assert "--close 069500=종가" in out and "장부 마감:" not in out
    bars[("069500", D("2026-11-20"))] = 80_900
    assert cli.run(["daily", "--date", "2026-11-20"], now=at(24, 10, 5), **kw) == 0
    out = capsys.readouterr().out
    assert "2026-11-20 종가를 증권사 일자별 시세에서 받아 평가했어요: 069500 80,900" in out
    assert "장부 마감: 2026-11-20까지" in out
    led = books(conn).ledger
    assert led.nav_history()[-1].net_assets == led.cash_balance() + 80_900
    detail = conn.execute("select detail from audit_log where action = 'DAILY' order by id desc limit 1").fetchone()[0]
    assert detail["broker_closes"] == {"069500": 80_900} and "manual_closes" not in detail


def test_daily_takes_no_day_still_to_come(conn, broker, capsys):
    """v1.98 (12/12 재점검 결함 A): `daily --date`에 아직 오지 않은 영업일을 넣으면 전에는 지금 현재가로 그날을 평가하고
    기준가를 내고 마감까지 했어요(추가 전용 원장이라 되돌릴 수 없고, 그 사이의 실제 체결은 모두 마감 후 체결이 돼요).
    이제 아무것도 기록하지 않고 거부해요. `--date`로 오늘을 적어도 15:40 전에는 돌리지 않아요."""
    env = {"MINISTP_DATABASE_URL": URL, "MINISTP_KIS_APP_KEY": "k", "MINISTP_KIS_APP_SECRET": "s",
           "MINISTP_KIS_ACCOUNT": "12345678-01"}
    kw = dict(environ=env, client_factory=lambda cfg: broker, sleep=lambda s: None)
    at = lambda h, m: (lambda: dt.datetime(2026, 11, 20, h, m))  # noqa: E731
    broker.set_day(D("2026-11-20"))
    assert cli.run(["open"], now=at(8, 0), **kw) == 0
    n = len(books(conn).ledger.events)
    capsys.readouterr()

    assert cli.run(["daily", "--date", "2026-11-25"], now=at(16, 0), **kw) == 2
    assert "2026-11-25은 아직 오지 않은 날짜예요" in capsys.readouterr().out
    with pytest.raises(OpsError, match="아직 오지 않은 날짜"):       # 명령 말고 다른 길로 불러도 같아요
        daily_close(books(conn), broker, D("2026-11-25"), now=dt.datetime(2026, 11, 20, 16, 0))
    led = books(conn).ledger
    assert len(led.events) == n and led.closed_through is None and not led.nav_history()
    assert not recon_days(conn, date_from=D("2026-11-21"))

    assert cli.run(["daily", "--date", "2026-11-20"], now=at(10, 0), **kw) == 2     # 오늘을 적어도 장중에는 아니에요
    assert "장 마감 후(15:40 이후)" in capsys.readouterr().out
    assert len(books(conn).ledger.events) == n
    assert cli.run(["daily", "--date", "2026-11-20"], now=at(16, 0), **kw) == 0
    assert "장부 마감: 2026-11-20까지" in capsys.readouterr().out


def test_a_late_fill_of_an_earlier_open_day_strikes_the_later_nav_again(conn, broker):
    """v1.98 (12/12 재점검 결함 B): 11-20 주문이 명령이 끝난 뒤 체결됐고 11-20 daily를 빠뜨렸어요. 11-23 daily는 수량이
    어긋나 마감하지 못하고 기준가만 남겨요. `daily --date 11-20`으로 빠진 체결을 넣은 뒤 11-23 daily를 다시 돌리면, 전에는
    '오늘 NAV는 이미 기록돼 있어'로 기준가를 다시 뽑지 않았고(체결이 빠진 값이 이력에 남고) 마감은 '기준가 바로 뒤에만'에
    걸려 몇 번을 돌려도 못 했어요. 이제 기준가를 다시 뽑고 그날을 마감해요(11-20도 함께 닫혀요)."""
    broker.set_day(D("2026-11-20"))
    open_books(books(conn), broker, D("2026-11-20"))
    let_me_order(conn)
    broker.orders[D("2026-11-20")] = {}
    place_order(books(conn), broker, D("2026-11-20"), "069500", Side.BUY, 2)
    broker.fill("0000000001", 80_000)                                  # 명령이 끝난 뒤 체결
    broker.set_day(D("2026-11-23"))
    now = dt.datetime(2026, 11, 23, 16, 0)

    first = daily_close(books(conn), broker, D("2026-11-23"), now=now)
    assert not first.clean and not first.closed and first.nav is not None      # 증권사 3주, 원장 1주

    late = daily_close(books(conn), broker, D("2026-11-20"), now=now)
    assert late.booked == ["20261120-0000000001-1"] and late.clean and late.nav is None and not late.closed

    again = daily_close(books(conn), broker, D("2026-11-23"), now=now)
    assert any("기준가를 다시 산출했어요" in x for x in again.notes)
    assert again.clean and again.closed
    # 다시 뽑은 기준가에는 빠졌던 매수 2주(평가이익 540원씩, 수수료 20원)가 들어 있어요
    assert again.nav.net_assets == first.nav.net_assets + 2 * (80_540 - 80_000) - 20
    led = books(conn).ledger
    assert led.closed_through == D("2026-11-23")
    assert [(r.date, r.net_assets) for r in led.nav_history()] == [(D("2026-11-23"), again.nav.net_assets)]

    once_more = daily_close(books(conn), broker, D("2026-11-23"), now=now)      # 마감한 날은 대사만
    assert once_more.nav is None and any("이미 마감한 날" in x for x in once_more.notes)
