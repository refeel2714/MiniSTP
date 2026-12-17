"""R-115: instruments come from the market master, not from typing them in. A symbol the books do not hold
can be checked and bought; the master's 기준가 stands in for a close the books never took."""
import datetime as dt
from decimal import Decimal

import pytest

from db.test_intraday import DAY, Clock, opened, runner  # noqa: F401
from db.test_ops import CAL, FEES, URL, books, broker, conn  # noqa: F401
from ministp import __main__ as cli
from ministp import basket, master, queries
from ministp.ledger import Side
from ministp.ops import OpsError, daily_close, load_books, open_books, place_order
from ministp.instruments import Market
from unit.test_master import KOSDAQ, KOSPI, downloads, line

pytestmark = [pytest.mark.db, pytest.mark.skipif(not URL, reason="MINISTP_TEST_DATABASE_URL not set")]

HYNIX = line(Market.KOSPI, "000660", "SK하이닉스", base_price=180_000)
HALTED = line(Market.KOSPI, "123450", "정지된회사", base_price=5_000, halted="Y")
ETN = line(Market.KOSPI, "580001", "어느 ELW", group="EW", base_price=10_000)   # R-163 뒤 ETN은 다뤄서 ELW로


@pytest.fixture
def listing(tmp_path):
    master.fetch(tmp_path, DAY, dt.datetime(2026, 11, 23, 8, 30),
                 downloads(kospi=[*KOSPI, HYNIX, HALTED, ETN], kosdaq=KOSDAQ))
    return master.latest_listing(tmp_path, DAY)


def with_master(conn, listing):  # noqa: F811
    return load_books(conn, CAL, FEES, listing=listing)


def registered(conn):  # noqa: F811
    return {s for s, in conn.execute("select symbol from instruments")}


def test_a_symbol_not_held_is_bought_and_registered_from_the_master(opened, listing):  # noqa: F811
    conn, broker = opened
    broker.prices["000660"] = 181_000
    assert "000660" not in registered(conn)
    session, cid = place_order(with_master(conn, listing), broker, DAY, "000660", Side.BUY, 1)
    assert cid is not None and broker.calls[-1] == ("order", "000660", "BUY", 1)
    name, market, asset = conn.execute("select name, market, asset_type from instruments where symbol = '000660'"
                                       ).fetchone()
    assert (name, market, asset) == ("SK하이닉스", "KOSPI", "STOCK")


def test_a_symbol_the_master_cannot_give_is_refused_before_the_broker(opened, listing):  # noqa: F811
    conn, broker = opened
    for sym, why in (("123450", "거래정지"), ("580001", "ELW"), ("999999", "종목 마스터에 없는")):
        with pytest.raises(OpsError, match=why):
            place_order(with_master(conn, listing), broker, DAY, sym, Side.BUY, 1)
    assert broker.calls == [] and registered(conn).isdisjoint({"123450", "580001", "999999"})


def test_the_console_buys_from_the_master_too(opened, listing):  # noqa: F811
    conn, broker = opened
    broker.prices["000660"] = 181_000
    out = []
    r = runner(conn, broker, Clock(), out)
    r.books.listing = listing
    assert r.on_command("buy 000660 1") is True and "접수" in out[-1]
    assert r.on_command("buy 123450 1") is True and "거래정지" in out[-1]


def test_opening_balances_register_their_symbols_from_the_master(conn, broker, listing):  # noqa: F811
    broker.positions["000660"] = [2, 360_000]
    broker.set_day(dt.date(2026, 11, 20))
    with pytest.raises(OpsError, match="master fetch"):
        open_books(books(conn), broker, dt.date(2026, 11, 20))
    open_books(with_master(conn, listing), broker, dt.date(2026, 11, 20))
    assert books(conn).ledger.position("000660").qty == 2


def test_the_order_check_prices_a_symbol_not_held_at_the_master_base_price(opened, listing):  # noqa: F811
    conn, broker = opened
    daily_close(books(conn), broker, DAY)
    b = with_master(conn, listing)
    r = queries.order_check(b, DAY, "000660", "BUY", 10, None).records()[0]
    assert (r["ref_price"], r["ref_source"], r["ok"]) == (180_000, "마스터 기준가", True)
    held = queries.order_check(b, DAY, "069500", "BUY", 1, None).records()[0]
    assert held["ref_source"] == "최근 종가"                  # the books' own close comes first
    stop = queries.order_check(b, DAY, "123450", "BUY", 1, None).records()[0]
    assert stop["ok"] is False and stop["reason"] == "SYMBOL_HALTED"
    with pytest.raises(KeyError, match="아직 다루지 않아요"):
        queries.order_check(b, DAY, "580001", "BUY", 1, None)
    assert "000660" not in registered(conn)                  # a check never writes


def test_symbols_registered_but_not_held_show_their_master_price(opened, listing):  # noqa: F811
    conn, broker = opened
    broker.prices["000660"] = 181_000
    place_order(with_master(conn, listing), broker, DAY, "000660", Side.BUY, 1)
    rows = {r["symbol"]: r for r in queries.capacity_by_symbol(with_master(conn, listing), DAY).records()}
    assert rows["000660"]["ref_source"] == "마스터 기준가" and rows["000660"]["price_date"] == DAY
    assert "000660" not in {r["symbol"] for r in queries.capacity_by_symbol(books(conn), DAY).records()}


def test_a_basket_can_hold_symbols_the_account_does_not(opened, listing):  # noqa: F811
    conn, broker = opened
    pf = basket.load_portfolio(with_master(conn, listing), conn, DAY, dt.datetime(2026, 11, 23, 16))
    res = basket.simulate(pf, [basket.Target("000660", Decimal(50)), basket.Target("123450", Decimal(50))],
                          1_000_000, fees=FEES)
    hynix, halted = res.lines
    assert hynix.qty == 2 and hynix.current_price == 180_000 and hynix.name == "SK하이닉스"
    assert halted.issues == ("SYMBOL_HALTED",)
    assert "마스터 기준가" in pf.price_basis


def test_the_hand_typed_instrument_command_is_gone(capsys):
    with pytest.raises(SystemExit):
        cli.run(["instrument", "069500", "KODEX 200", "--etf"], environ={"MINISTP_DATABASE_URL": URL})


def test_a_holding_bought_today_is_valued_at_the_master_price_until_a_price_comes(opened, listing):  # noqa: F811
    """R-68 ④: 오늘 처음 산 종목은 현재가나 종가가 들어오기 전까지 마스터 기준가로 평가하고 그렇게 적어요."""
    conn, broker = opened
    broker.prices["000660"] = 181_000
    session, _ = place_order(with_master(conn, listing), broker, DAY, "000660", Side.BUY, 2)
    broker.fill(max(broker.orders[DAY]), 181_000)
    session.sync(DAY)                                          # booked, but no close or quote for it yet
    b = with_master(conn, listing)
    base = queries.holdings(conn, DAY)
    rows = {r["symbol"]: r for r in queries.holdings_view(base, b.ledger, {}, dt.datetime(2026, 11, 23, 10), b.listing)
            .records()}
    hynix = rows["000660"]
    assert (hynix["price"], hynix["price_at"], hynix["market_value"]) == (180_000, "마스터 기준가 11-23", 360_000)
    from ministp.quotes import Quote
    quote = {"000660": Quote("000660", 182_500, dt.datetime(2026, 11, 23, 9, 58))}
    live = {r["symbol"]: r for r in queries.holdings_view(base, b.ledger, quote, dt.datetime(2026, 11, 23, 10),
                                                         b.listing).records()}
    assert (live["000660"]["price"], live["000660"]["price_at"]) == (182_500, "09:58")   # a quote comes first
    assert live["000660"]["day_change"] == 1.39           # 전일 대비 (R-121): 182,500 ÷ 마스터 기준가 180,000
    assert hynix["day_change"] is None                         # 현재가가 아니면 오늘 움직임을 몰라요
    basis = queries.valuation_basis(b.ledger, ["000660", "069500"], quote, dt.datetime(2026, 11, 23, 10), b.listing)
    assert basis == "현재가 09:58 · 1종목은 마스터 기준가"
    bare = {r["symbol"]: r for r in queries.holdings_view(base, b.ledger, {}).records()}
    assert bare["000660"]["price"] is None                     # without a master nothing is guessed
