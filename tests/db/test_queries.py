"""Read services the screens will call: a real day's records, read back through them."""
import datetime as dt
import pytest

from db.test_ops import CAL, D, books, broker, conn  # noqa: F401
from ministp.accounting import Account
from ministp.ledger import Side
from ministp.ops import clean_streak, daily_close, open_books, place_order, recon_days, resolve_break, session_for
from ministp.queries import (TRANSACTIONS, blotter_view, event_journal, event_trace, journal_events, ledger_events,
                             fvpl_subledger, nav_series, order_blotter, symbol_cost_moves,
                             order_detail, order_progress, recon_calendar, recon_history, trial_balance)
from ministp.recon import Cause

DAY = D("2026-11-20")
STOCK = Account.FVPL_STOCK.code


def _a_day(conn, broker):
    """Open, buy 2 (filled at 80,000), close the day with a 5-won cash break, resolve it."""
    broker.set_day(DAY)
    open_books(books(conn), broker, DAY)
    broker.orders[DAY] = {}
    place_order(books(conn), broker, DAY, "069500", Side.BUY, 2, limit_price=80_000)
    broker.fill("0000000001", 80_000)
    broker.cash_skew = -5
    daily_close(books(conn), broker, DAY)
    for (i,) in conn.execute("select id from recon_results where status = 'BREAK' order by id"):
        resolve_break(conn, i, Cause.FEE_DIFF, "모의계좌 수수료")


def test_trace_from_an_execution_to_its_journal(conn, broker):
    _a_day(conn, broker)
    execs = ledger_events(conn, DAY, DAY, event_type="ExecutionEvent").records()
    assert [(e["symbol"], e["date"]) for e in execs] == [("069500", DAY)]
    t = event_trace(conn, execs[0]["seq"])
    assert t.balanced
    lines = {(r["account_code"], r["debit"], r["credit"]) for r in t.journal.records()}
    assert (STOCK, 160_000, 0) in lines and all(r["account_name"] for r in t.journal.records())
    assert [(r["exec_id"], r["qty_delta"], r["cost_delta"]) for r in t.positions.records()] == [
        ("20261120-0000000001-1", 2, 160_000)]
    assert len(t.cash) == 0          # cash moves on settlement day, not trade day
    journal, balanced = event_journal(conn, execs[0]["seq"])     # the same lines, for the journal screen
    assert balanced and journal.rows == t.journal.rows
    with pytest.raises(KeyError):
        event_journal(conn, 999_999)
    listed = {r["seq"]: r for r in journal_events(conn).records()}
    mine = listed[execs[0]["seq"]]
    assert (mine["entries"], mine["lines"], mine["amount"]) == (1, len(journal), sum(r["debit"] for r in journal.records()))
    assert [r["seq"] for r in journal_events(conn, seq=mine["seq"]).records()] == [mine["seq"]]
    assert [r["seq"] for r in ledger_events(conn, seq=mine["seq"]).records()] == [mine["seq"]]
    nav = [r["seq"] for r in ledger_events(conn, event_type="NavEvent").records()]
    assert nav and not set(nav) & set(listed)                     # an event that books nothing is not in the journal list


def test_events_newest_first_and_filtered(conn, broker):
    _a_day(conn, broker)
    all_ = ledger_events(conn)
    seqs = [r["seq"] for r in all_.records()]
    assert seqs == sorted(seqs, reverse=True)
    assert all(r["symbol"] == "069500" for r in ledger_events(conn, symbol="069500").records())
    assert len(ledger_events(conn, D("2026-11-23"))) == 0
    assert "payload" in all_.columns and "seq" in all_.columns


def test_trial_balance_is_balanced(conn, broker):
    _a_day(conn, broker)
    ds, meta = trial_balance(conn, DAY)
    rows = ds.records()
    assert meta == {"day": DAY.isoformat(), "balanced": "예"}
    assert [r["level"] for r in rows][-1] == "total" and rows[-1]["d_now"] == rows[-1]["c_now"]
    assert rows[-1]["d_change"] == rows[-1]["c_change"] and rows[-1]["d_change"]
    classes = [r for r in rows if r["level"] == "class"]
    assert classes[0]["code"] == "1000" and classes[0]["name"] == "자산 합계"
    cash = next(r for r in rows if r["code"] == "1010")
    assert cash["c_now"] is None and cash["d_now"] == cash["d_prev"] + (cash["d_change"] or 0) - (cash["c_change"] or 0)
    # 분류 합계는 그 분류 계정들의 합
    for k in classes:
        mine = [r for r in rows if r["level"] == "account" and r["code"][0] == k["code"][0]]
        side = "d_now" if k["d_now"] is not None else "c_now"
        assert k[side] == sum(r[side] for r in mine)
    before, _ = trial_balance(conn, DAY - dt.timedelta(days=1))
    assert [r["level"] for r in before.records()] == ["total"]


def test_recon_history_shows_judgement_next_to_the_break(conn, broker):
    _a_day(conn, broker)
    rows = recon_history(conn, DAY, DAY).records()
    assert rows and all(r["status"] != "RESOLVED" for r in rows)
    breaks = [r for r in rows if r["status"] == "BREAK"]
    assert {r["item"] for r in breaks} == {"CASH_D0", "CASH_PROJECTED"}
    assert all(r["resolved_cause"] == "FEE_DIFF" and r["resolved_note"] == "모의계좌 수수료" for r in breaks)
    assert [r["item"] for r in recon_history(conn, only_breaks=True).records()] == [r["item"] for r in breaks]
    assert len(recon_history(conn, kind="INTRADAY_RECON")) == 0
    # 판단을 다시 하면 가장 나중 판단이 보여요
    later = resolve_break(conn, breaks[0]["id"], Cause.TIMING, "다시 봄")
    again = {r["id"]: r for r in recon_history(conn, DAY, DAY).records()}[breaks[0]["id"]]
    assert (again["resolved_by"], again["resolved_note"]) == (later, "다시 봄")


def test_recon_history_puts_the_breaks_of_a_day_first_and_names_the_symbol(conn, broker):
    _a_day(conn, broker)
    rows = recon_history(conn, DAY, DAY).records()
    status = [r["status"] for r in rows]
    assert status == sorted(status, key=lambda s: s != "BREAK") and status[-1] == "MATCH"
    named = {r["key"]: r["key_name"] for r in rows if r["item"] == "POSITION_QTY"}
    assert named and all(named.values())                                    # a symbol key carries its name
    assert all(r["key_name"] is None for r in rows if r["item"].startswith("CASH"))


def test_recon_calendar_reads_each_day_the_way_the_gate_does(conn, broker):
    _a_day(conn, broker)                           # 11-20 (금): 불일치 둘, 둘 다 판단함
    late = D("2026-11-24")
    broker.set_day(late)
    daily_close(books(conn), broker, late)         # 11-24 (화): 불일치 둘, 판단 안 함. 11-23 (월)은 건너뜀
    today = D("2026-11-25")
    rows = {r["date"]: r for r in recon_calendar(conn, CAL, today).records()}
    assert list(rows) == sorted(rows, reverse=True)
    assert (rows[DAY]["state"], rows[DAY]["breaks"], rows[DAY]["open_breaks"]) == ("불일치(판단함)", 2, 0)
    assert (rows[late]["state"], rows[late]["breaks"], rows[late]["open_breaks"]) == ("불일치", 2, 2)
    assert rows[DAY]["items"] == len(recon_history(conn, DAY, DAY))
    assert (rows[D("2026-11-23")]["state"], rows[D("2026-11-23")]["items"]) == ("대사 없음", None)   # 빠진 영업일
    assert rows[today]["state"] == "대사 전"
    assert D("2026-11-19") not in rows and D("2026-11-21") not in rows   # 첫 대사 전날, 토요일
    # 달력이 깨끗하다고 그린 날이 곧 게이트가 세는 날
    assert {d: day.clean for d, day in recon_days(conn).items()} == {DAY: True, late: False}
    assert clean_streak(conn, CAL, DAY) == 1 and clean_streak(conn, CAL, late) == 0
    # 휴장일은 대사가 없어도 빠진 날이 아니에요 (12-25 성탄절)
    xmas = recon_calendar(conn, CAL, D("2026-12-28"), D("2026-12-24"), D("2026-12-25")).records()
    assert [(r["date"], r["state"]) for r in xmas] == [(D("2026-12-25"), "휴장"), (D("2026-12-24"), "대사 없음")]
    # 장중 대사는 날마다 해야 하는 것이 아니라서 없는 날을 빠졌다고 하지 않아요
    assert {r["state"] for r in recon_calendar(conn, CAL, today, kind="INTRADAY_RECON").records()} <= {"휴장"}
    # 그 뒤에 같은 날을 다시 대사하면 나중 실행이 그날의 결과
    broker.cash_skew = 0
    daily_close(books(conn), broker, late)
    assert recon_calendar(conn, CAL, today, late, late).records()[0]["state"] == "일치"
    assert clean_streak(conn, CAL, late) == 1


def test_blotter_shows_intent_ack_and_fill(conn, broker):
    _a_day(conn, broker)
    (o,) = order_blotter(conn, DAY).records()
    assert (o["client_id"], o["instrument_name"], o["side"], o["qty"], o["limit_price"]) == (
        "S20261120-0001", "KODEX 200", "BUY", 2, 80_000)
    assert (o["outcome"], o["order_no"], o["filled_qty"], o["filled_amount"]) == (
        "ACCEPTED", "0000000001", 2, 160_000)
    assert o["notices"] == 0 and o["max_booking_ms"] is None
    assert len(order_blotter(conn, D("2026-11-23"))) == 0


def test_order_progress_names_where_an_order_stands():
    done, now, stop, wait = "done", "now", "stop", "wait"
    P = order_progress   # (outcome, qty, filled, settled, day_over, overdue)
    assert P(None, 10, 0, 0, False, False) == ((done, now, wait, wait), "접수 기록 없음")
    assert P("REJECTED", 10, 0, 0, False, False) == ((done, stop, wait, wait), "접수 거부")
    assert P("ACCEPTED", 10, 0, 0, False, False) == ((done, done, now, wait), "체결 대기")
    assert P("ACCEPTED", 10, 0, 0, True, False) == ((done, done, stop, wait), "미체결 종료")
    assert P("ACCEPTED", 10, 4, 0, False, False) == ((done, done, now, wait), "부분 체결")
    assert P("ACCEPTED", 10, 4, 0, True, False) == ((done, done, done, now), "결제 대기")     # 남은 6주는 장이 끝나며 사라짐
    assert P("ACCEPTED", 10, 10, 0, False, True) == ((done, done, done, stop), "결제 지연")
    assert P("ACCEPTED", 10, 10, 10, True, False) == ((done, done, done, done), "결제 완료")


def test_blotter_follows_an_order_to_its_settlement(conn, broker):
    _a_day(conn, broker)                           # 11-20 (금): 2주 매수 체결, T+2라 11-24 (화) 결제
    led = books(conn).ledger
    (o,) = blotter_view(order_blotter(conn, DAY), led, DAY).records()
    assert (o["asset_type"], o["settled_qty"], o["progress"], o["stage"]) == (
        "ETF", 0, ["done", "done", "done", "now"], "결제 대기")
    d = order_detail(conn, led, "S20261120-0001", DAY)
    (sent,) = d.order.records()
    assert (sent["outcome"], sent["order_no"], sent["limit_price"], sent["detail"]) == ("ACCEPTED", "0000000001", 80_000, None)
    (f,) = d.fills.records()
    assert (f["exec_id"], f["qty"], f["price"], f["gross"], f["fees"]) == ("20261120-0000000001-1", 2, 80_000, 160_000, 20)
    assert (abs(f["net"]), f["settle_date"], f["settled_on"], f["settle_state"]) == (160_020, D("2026-11-24"), None, "결제 대기")
    # 결제일이 지났는데 일 마감을 안 돌렸으면 결제 지연
    late = blotter_view(order_blotter(conn, DAY), led, D("2026-11-25")).records()[0]
    assert (late["progress"][-1], late["stage"]) == ("stop", "결제 지연")
    assert order_detail(conn, led, "S20261120-0001", D("2026-11-25")).fills.records()[0]["settle_state"] == "결제 지연"
    # 11-24 일 마감이 결제를 원장에 남기면 끝까지 간 주문
    broker.set_day(D("2026-11-24"))
    daily_close(books(conn), broker, D("2026-11-24"))
    led = books(conn).ledger
    (o,) = blotter_view(order_blotter(conn, DAY), led, D("2026-11-24")).records()
    assert (o["settled_qty"], o["progress"], o["stage"]) == (2, ["done"] * 4, "결제 완료")
    (f,) = order_detail(conn, led, "S20261120-0001", D("2026-11-24")).fills.records()
    assert (f["settled_on"], f["settle_state"]) == (D("2026-11-24"), "결제 완료")
    with pytest.raises(KeyError):
        order_detail(conn, led, "S20261120-9999", DAY)


def test_nav_series_keeps_each_day_as_it_was(conn, broker):
    _a_day(conn, broker)
    broker.set_day(D("2026-11-23"))
    broker.prices["069500"] = 81_000
    daily_close(books(conn), broker, D("2026-11-23"))
    led = books(conn).ledger
    rows = nav_series(led).records()
    assert [r["date"] for r in rows] == [DAY, D("2026-11-23")]
    assert rows[0]["market_value"] == 3 * 80_540 and rows[1]["market_value"] == 3 * 81_000
    assert nav_series(led, date_from=D("2026-11-21")).rows[0][0] == D("2026-11-23")
    # 설정 이후 수익률 is the NAV against 1,000.00, in percent: the screen shows it instead of 기준가·좌수
    for r in rows:
        assert r["since_start"] == round(float(r["nav_per_1000"]) / 10 - 100, 2)


def test_every_transaction_is_registered_once():
    assert len(set(TRANSACTIONS.values())) == len(TRANSACTIONS)
    assert all(k[:7] in {"STP1100", "STP1200", "STP1300", "STP2100", "STP2110", "STP2200", "STP2210", "STP2300", "STP2400", "STP3100", "STP3200", "STP3300", "STP3400", "STP4300", "STP7100", "STP7200", "STP7300", "STP4500", "STP6100"} for k in TRANSACTIONS)


def test_fvpl_subledger_splits_1100_and_1110_by_symbol_and_ties_to_the_trial_balance(conn, broker):
    _a_day(conn, broker)
    broker.set_day(D("2026-11-23"))
    broker.prices["069500"] = 81_000
    daily_close(books(conn), broker, D("2026-11-23"))
    later = D("2026-11-24")
    broker.set_day(later)
    broker.orders[later] = {}
    place_order(books(conn), broker, later, "069500", Side.BUY, 1, limit_price=81_000)   # 평가 뒤 매매
    broker.fill(next(iter(broker.orders[later])), 81_000)
    b = books(conn)
    assert session_for(b, broker, later).sync(later)           # 장중 체결 반영, 평가는 아직
    led = books(conn).ledger
    trial = {r["code"]: r for r in trial_balance(conn, D("2026-11-23"))[0].records()}
    ds, meta = fvpl_subledger(led, conn, D("2026-11-23"))
    (row,) = ds.records()
    assert (row["symbol"], row["qty"], row["val_qty"], row["close"], row["note"]) == ("069500", 3, 3, 81_000, "")
    assert row["book_cost"] == trial["1100"]["d_now"] and row["valuation"] == trial["1110"]["d_now"]
    assert row["carrying"] == 3 * 81_000                       # 평가 직후에는 장부금액 합계 = 수량 × 종가
    assert meta["tie_1100"].startswith("일치") and meta["tie_1110"].startswith("일치") and meta["ok"] == "예"
    assert meta["val_date"] == "2026-11-23"
    assert (trial["1100"]["opens"], trial["1100"]["day"]) == ("STP-3301", D("2026-11-23"))
    assert trial["1010"]["opens"] is None
    ds, meta = fvpl_subledger(led, conn, later)
    (now,) = ds.records()
    assert (now["qty"], now["val_qty"], now["note"]) == (4, 3, "평가 뒤 매매") and meta["ok"] == "예"
    first, _ = fvpl_subledger(led, conn, DAY)                  # 그날의 평가로 돌아가요
    assert first.records()[0]["close"] == 80_540
    moves = symbol_cost_moves(conn, "069500", later).records()
    assert moves[0]["trade_date"] == later and moves[0]["qty_after"] == 4
    assert moves[0]["cost_after"] == now["book_cost"] and moves[-1]["qty_after"] == moves[-1]["qty_delta"]
    assert len(symbol_cost_moves(conn, "069500", D("2026-11-23"))) == len(moves) - 1
