"""평가가격 원장 (R-149~R-151, ERD v2.44): 받은 가격과 판정, 출처 우선순위, 마감의 채권 평가."""
from decimal import Decimal

import psycopg
import pytest

from db.test_bond_orders import FRI, KTB, MON, THU, TUE, WED, books, close, opened
from db.test_ops import CAL, FEES, URL, D, conn  # noqa: F401
from ministp import audit, bond_orders, valuation_prices as vp
from ministp.ledger import NavEvent, Side
from ministp.ops import daily_close
from ministp.valuation_prices import PriceError

S = KTB.isin


def as_(user):
    return audit.acting_as("CLI", user)


def test_prices_are_kept_as_received_and_the_best_source_is_chosen(conn):  # noqa: F811
    opened(conn)
    with as_("kim"):
        first = vp.record(conn, S, MON, "10150", source="BROKER")
        assert (first.status, first.auto_accepted, first.fv_level, first.received_by) == ("ACCEPTED", True, 1, "kim")
        assert vp.record(conn, S, MON, "10150.0", source="BROKER").price_id == first.price_id      # 같은 값은 한 번만
        official = vp.record(conn, S, MON, "10148.5", source="FSC_KRX")
        assert vp.chosen(conn, [S], MON)[S].price_id == official.price_id                          # 출처 우선순위
        model = vp.record(conn, S, MON, "10149.1234", source="FILE", price_type="MODEL")
        assert model.fv_level == 2 and vp.chosen(conn, [S], MON)[S].price_id == official.price_id
        fixed = vp.record(conn, S, MON, "10149", source="MANUAL", note="공시 종가로 바로잡음")
        assert vp.chosen(conn, [S], MON)[S].price_id == fixed.price_id                             # 손 입력이 앞서요
        again = vp.record(conn, S, MON, "10149.5", source="MANUAL")
        assert vp.chosen(conn, [S], MON)[S].price_id == again.price_id                             # 같은 출처면 나중 것
    assert vp.chosen(conn, [S], TUE) == {} and vp.last_before(conn, S, TUE).price_id == again.price_id
    assert len(vp.prices(conn, symbol=S)) == 5
    for bad, why in (("0", "0보다"), ("abc", "숫자"), ("10150.12345", "넷째 자리")):
        with pytest.raises(PriceError, match=why):
            vp.record(conn, S, MON, bad)
    with pytest.raises(PriceError, match="등록된 채권 종목이 아니에요"):
        vp.record(conn, "005930", MON, "70000")
    with pytest.raises(PriceError, match="출처는"):
        vp.record(conn, S, MON, "10150", source="KOSCOM")
    with pytest.raises(psycopg.errors.Error):               # 받은 가격은 고치지 못해요
        with conn.transaction():
            conn.execute("update valuation_prices set price = 1 where price_id = %s", (first.price_id,))


def test_a_price_that_moved_too_far_waits_for_a_person(conn):  # noqa: F811
    opened(conn)
    with as_("kim"):
        vp.record(conn, S, MON, "10000")
        ok = vp.record(conn, S, TUE, "10300")                 # 정확히 3%는 통과
        far = vp.record(conn, S, WED, "9900", source="BROKER")        # 10300 → 9900: 3.88%
    assert (ok.status, far.status, far.decided_by) == ("ACCEPTED", "HOLD", None)
    assert vp.chosen(conn, [S], WED) == {} and [p.price_id for p in vp.waiting(conn, [S], WED)] == [far.price_id]
    with as_("park"):
        with pytest.raises(PriceError, match="사유"):
            vp.decide(conn, far.price_id, True, " ")
        got = vp.decide(conn, far.price_id, True, "금리 급등일, 거래소 종가 확인")
        assert (got.status, got.auto_accepted, got.decided_by, got.reason) == (
            "ACCEPTED", False, "park", "금리 급등일, 거래소 종가 확인")
        with pytest.raises(PriceError, match="이미 채택"):
            vp.decide(conn, far.price_id, False, "다시")
        wrong = vp.record(conn, S, THU, "1015")               # 자릿수를 잘못 넣은 값
        assert wrong.status == "HOLD"
        assert vp.decide(conn, wrong.price_id, False, "자릿수 오류").status == "REJECTED"
        assert vp.record(conn, S, THU, "1015").price_id != wrong.price_id     # 버린 값과 같은 값도 새 줄로 받아요
    acts = conn.execute("select action, detail ->> 'status', detail ->> 'decision' from audit_log"
                        " where action like 'PRICE%%' order by id").fetchall()
    assert [a for a, _, _ in acts].count("PRICE_DECIDE") == 2 and ("PRICE_ADD", "HOLD", None) in acts


def test_carry_forward_needs_a_reason_and_a_recent_price(conn):  # noqa: F811
    opened(conn)
    with as_("kim"):
        with pytest.raises(PriceError, match="채택된 가격이 없어"):
            vp.carry(conn, S, MON, "거래 없음")
        vp.record(conn, S, MON, "10150")
        with pytest.raises(PriceError, match="이월 사유"):
            vp.carry(conn, S, TUE, "")
        p = vp.carry(conn, S, TUE, "당일 거래 없음")
        assert (p.price, p.price_type, p.source, p.fv_level, p.status) == (Decimal("10150"), "CARRIED", "MANUAL", 2, "ACCEPTED")
        assert "2026-12-07 가격 이월: 당일 거래 없음" == p.note
        with pytest.raises(PriceError, match="이미 있어요"):
            vp.carry(conn, S, TUE, "또")
        with pytest.raises(PriceError, match="너무 오래됐어요"):
            vp.carry(conn, S, D("2026-12-21"), "거래 없음")


def test_a_price_file_is_all_or_nothing(conn, tmp_path):  # noqa: F811
    opened(conn)
    good = tmp_path / "prices.csv"
    good.write_text(f"base_date,symbol,price,price_type,note\n20261207,{S},10150,CLOSE,\n2026-12-08,{S},10160.5,MODEL,민평\n",
                    encoding="utf-8")
    with as_("kim"):
        got = vp.load_file(conn, good)
    assert [(p.base_date, p.price, p.source, p.price_type, p.fv_level) for p in got] == [
        (MON, Decimal("10150"), "FILE", "CLOSE", 1), (TUE, Decimal("10160.5"), "FILE", "MODEL", 2)]
    bad = tmp_path / "bad.csv"
    bad.write_text(f"base_date,symbol,price\n20261209,{S},10170\n20261210,{S},-1\n", encoding="utf-8")
    with as_("kim"), pytest.raises(PriceError, match="3번째 줄"):
        vp.load_file(conn, bad)
    assert vp.chosen(conn, [S], WED) == {}


def test_the_close_values_bonds_only_at_a_chosen_price(conn):  # noqa: F811
    """마감은 증권사가 준 채권 가격을 원장에 받아 두고, 원장의 그날 채택 가격으로 평가해요. 승인 대기면 평가하지 않아요."""
    broker = opened(conn)
    bond_orders.place(books(conn), broker, MON, S, Side.BUY, 100_000_000, "10150")
    broker.fill_bond("B000000001")
    close(conn, broker, MON)
    (p,) = vp.prices(conn, symbol=S)
    assert (p.base_date, p.price, p.source, p.status, p.received_by) == (MON, Decimal("10150"), "BROKER", "ACCEPTED", "daily")
    # 화요일: 증권사 가격이 5% 뛰면 승인 대기라 평가하지 않고 마감하지 않아요
    broker.set_day(TUE)
    broker.bond_prices[S] = "10660"
    report = daily_close(books(conn), broker, TUE)
    assert report.nav is None and not report.closed and report.needs_closes == (S,)
    assert any("승인 대기" in n and "price accept" in n for n in report.notes)
    held = vp.waiting(conn, [S], TUE)[0]
    with as_("kim"):                                # 손으로 바로잡은 값이 증권사 값보다 앞서요
        vp.decide(conn, held.price_id, False, "증권사 현재가 오류")
        vp.record(conn, S, TUE, "10155", note="거래소 종가")
    broker.bond_prices[S] = "10155"
    report = close(conn, broker, TUE)
    assert any("채권 평가가격: " + S + " 10155" in n for n in report.notes)
    nav = [e for e in books(conn).ledger.events if isinstance(e, NavEvent) and e.date == TUE][-1]
    assert dict(nav.bond_prices)[S] == "10155"


def test_price_command_adds_decides_carries_and_loads(conn, capsys, tmp_path):  # noqa: F811
    import datetime as dt

    from ministp import __main__ as cli
    opened(conn)
    kw = dict(environ={"MINISTP_DATABASE_URL": URL})
    run = lambda *a: cli.run(list(a), now=lambda: dt.datetime(2026, 12, 8, 16, 0), **kw)   # noqa: E731
    assert run("price", "list") == 0 and "받은 평가가격이 없어요" in capsys.readouterr().out
    assert run("price", "add", S, "10150", "--date", "20261207") == 0
    assert "종가  손 입력  서열 1  채택" in capsys.readouterr().out
    assert run("price", "add", S, "10700") == 0                                  # 기본 기준일은 오늘(12/8), 5% 넘게 움직임
    out = capsys.readouterr().out
    assert "승인 대기" in out and "price accept 2 사유" in out
    assert run("price", "accept", "2", "") != 0                                  # 사유 없이는 못 해요
    assert run("price", "reject", "2", "자릿수 오류") == 0 and "버림" in capsys.readouterr().out
    assert run("price", "carry", S, "당일 거래 없음") == 0 and "전일 가격 이월" in capsys.readouterr().out
    f = tmp_path / "p.csv"
    f.write_text(f"base_date,symbol,price\n20261209,{S},10160\n", encoding="utf-8")
    assert run("price", "load", str(f)) == 0 and "평가가격 1건을 받았어요" in capsys.readouterr().out
    assert run("price", "list", S, "--hold") == 0
    assert run("price", "add", "005930", "70000") != 0
    last = conn.execute("select action, outcome from audit_log order by id desc limit 1").fetchone()
    assert last == ("PRICE_ADD", "REFUSED")
    assert {d: p.price for d, p in ((d, vp.chosen(conn, [S], d).get(S)) for d in (MON, TUE, WED)) if p} == {
        MON: Decimal("10150"), TUE: Decimal("10150"), WED: Decimal("10160")}


def test_the_price_screen_lists_prices_and_takes_the_decisions(conn):  # noqa: F811
    """STP-2310: 종목·기준일의 채택 가격과 받은 가격, 입력·채택·버림·이월 버튼."""
    from ministp.ui.actions import ActionContext, ActionError, run_action
    from ministp.ui.definitions import load_screens
    from ministp.ui.transactions import TxContext, output_problems, run_tx
    opened(conn)
    act, ctx = ActionContext(conn, CAL, FEES, TUE), TxContext(conn, CAL, FEES, TUE)
    with as_("kim"):
        assert "채택" in run_action("STP2310U01", act, {"symbol": S, "base_date": MON, "price": "10150"})
        vp.record(conn, S, MON, "10148", source="BROKER")
        msg = run_action("STP2310U01", act, {"symbol": S, "base_date": TUE, "price": "10700", "price_type": "QUOTE"})
        assert "승인 대기" in msg
        with pytest.raises(ActionError, match="숫자"):
            run_action("STP2310U01", act, {"symbol": S, "base_date": TUE, "price": "만원"})
    res = run_tx("STP2310R01", ctx, {"date_from": MON, "date_to": TUE})
    rows = {(r["base_date"], r["source"]): r for r in res.datasets["main"].records()}
    assert rows[(MON, "MANUAL")]["used"] == "Y" and rows[(MON, "BROKER")]["used"] == "N"
    hold = rows[(TUE, "MANUAL")]
    assert (hold["status"], hold["used"], str(hold["change_pct"])) == ("HOLD", "N", "5.42")
    assert res.meta["hold"] == "1건"
    assert run_tx("STP2310R01", ctx, {"date_from": MON, "date_to": TUE, "status": "HOLD"}).datasets["main"].records() == [hold]
    with as_("park"):
        assert "버렸어요" in run_action("STP2310U03", act, {"price_id": hold["price_id"], "reason": "현재가 오류"})
        assert "이월" in run_action("STP2310U04", act, {"symbol": S, "base_date": TUE, "reason": "당일 거래 없음"})
        with pytest.raises(ActionError, match="이미"):
            run_action("STP2310U02", act, {"price_id": hold["price_id"], "reason": "다시"})
    used = [r for r in run_tx("STP2310R01", ctx, {"date_from": TUE, "date_to": TUE}).datasets["main"].records() if r["used"] == "Y"]
    assert [(r["price_type"], str(r["price"])) for r in used] == [("CARRIED", "10150.0000")]
    assert output_problems({"STP-2310": load_screens()["STP-2310"]}, ctx) == []
