"""바로 가기 창(Ctrl+K)의 주문·체결 찾기 (STP1200R05).

화면에 보이는 번호(주문 ID S0003, 체결번호 E0003-01, 주문지 번호 R0001-02), 증권사 주문번호, 종목으로 지금 계좌의
주문을 찾고, 고르면 블로터(STP-1200)의 그날 그 주문이 열려요. 블로터를 볼 수 없는 사람에게는 찾아 주지 않아요.
"""
import os

import pytest

from ministp import audit
from ministp.numbering import order_number
from ministp.sample import build_sample
from ministp.ui.definitions import load_lookups, load_screens, tx_screens
from ministp.ui.transactions import TxContext, run_tx

psycopg = pytest.importorskip("psycopg")

from db.test_ops import CAL, FEES  # noqa: E402

URL = os.environ.get("MINISTP_TEST_DATABASE_URL")
pytestmark = [pytest.mark.db, pytest.mark.skipif(not URL, reason="MINISTP_TEST_DATABASE_URL not set")]


@pytest.fixture(scope="module")
def sample():
    with psycopg.connect(URL, autocommit=True) as c:
        return build_sample(c, CAL, FEES, days=8, seed=5)


@pytest.fixture
def ctx(sample):
    with psycopg.connect(URL, autocommit=True) as c, audit.acting_as("UI"):
        yield TxContext(c, CAL, FEES, sample.last_day)


def find(ctx, q: str) -> list[dict]:
    return run_tx("STP1200R05", ctx, {"q": q}).datasets["main"].records()


def a_filled_order(ctx) -> dict:
    row = ctx.conn.execute(
        "select o.client_id, o.trade_date, o.symbol, a.order_no, s.request_no, s.line_no"
        "  from oms_orders o join oms_order_acks a using (client_id) left join order_sends s using (client_id)"
        " where o.account_id = %s and exists (select 1 from ledger_events e where e.event_type = 'ExecutionEvent'"
        "   and e.payload->>'exec_id' like to_char(o.trade_date, 'YYYYMMDD') || '-' || a.order_no || '-%%')"
        " order by o.trade_date desc, o.created_at desc limit 1", (ctx.account_id,)).fetchone()
    assert row, "샘플에 체결된 주문이 있어야 해요"
    return dict(zip(("client_id", "trade_date", "symbol", "order_no", "request_no", "line_no"), row))


def test_an_order_is_found_by_its_number_and_its_broker_number(ctx):
    o = a_filled_order(ctx)
    shown = order_number(o["client_id"])                       # S0003
    hits = find(ctx, shown.lower())                            # 소문자로 쳐도
    mine = [h for h in hits if h["client_id"] == o["client_id"]]
    assert mine and mine[0]["kind"] == "주문" and mine[0]["order_seq"] == shown
    assert all(h["order_seq"] == shown for h in hits)          # 같은 번호의 다른 날 주문만 함께, 최근 날부터
    assert [h["trade_date"] for h in hits] == sorted((h["trade_date"] for h in hits), reverse=True)
    assert shown[1:].lstrip("0") and find(ctx, "S" + shown[1:].lstrip("0"))   # 앞의 0은 빼도 돼요

    by_broker = find(ctx, o["order_no"])                       # 증권사 주문번호는 날마다 새로 매겨져 여러 날이 나와요
    assert o["client_id"] in {h["client_id"] for h in by_broker}


def test_a_fill_is_found_by_its_execution_number(ctx):
    o = a_filled_order(ctx)
    e = "E" + order_number(o["client_id"])[1:]
    hits = [h for h in find(ctx, e) if h["client_id"] == o["client_id"]]
    assert hits and {h["kind"] for h in hits} == {"체결"}
    assert all(h["exec_no"].startswith(e + "-") and h["exec_qty"] > 0 for h in hits)
    one = find(ctx, hits[0]["exec_no"])
    assert hits[0]["exec_id"] in {h["exec_id"] for h in one}
    assert all(h["exec_no"] == hits[0]["exec_no"] for h in one)


def test_orders_are_found_by_symbol_name_and_request_number(ctx):
    o = a_filled_order(ctx)
    name = ctx.conn.execute("select name from instruments where symbol = %s", (o["symbol"],)).fetchone()[0]
    assert o["client_id"] in {h["client_id"] for h in find(ctx, name[:2])}
    assert o["client_id"] in {h["client_id"] for h in find(ctx, o["symbol"])}
    if o["request_no"] is not None:
        hits = find(ctx, f"R{o['request_no']:04d}-{o['line_no']:02d}")
        assert o["client_id"] in {h["client_id"] for h in hits}
        assert {(h["request_no"], h["line_no"]) for h in hits} == {(o["request_no"], o["line_no"])}


def test_nothing_is_found_for_an_empty_word_or_one_letter(ctx):
    assert find(ctx, "") == [] and find(ctx, "a") == [] and find(ctx, "없는종목이름") == []
    assert find(ctx, "S9999") == []


def test_only_who_can_read_the_blotter_may_search():
    owners = tx_screens(load_screens(), load_lookups())
    assert owners.reads["STP1200R05"] == frozenset({"STP-1200"})
    assert "STP1200R05" not in owners.shared
