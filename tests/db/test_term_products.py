"""단기금융 on the database (ERD v2.56, R-164): 상품 등록, 가입, 일 마감의 이자 발생과 만기 상환, 저장과 무결성 점검."""
import datetime as dt

import pytest

from ministp import __main__ as cli
from ministp import term_products
from ministp.ledger import TermError, interest_withholding
from ministp.ops import daily_close, open_books
from ministp.recon import Status
from ministp.store.integrity import integrity_report

from db.test_ops import CAL, D, FEES, KODEX, URL, books, broker, conn  # noqa: F401, E402

psycopg = pytest.importorskip("psycopg")
pytestmark = [pytest.mark.db, pytest.mark.skipif(not URL, reason="MINISTP_TEST_DATABASE_URL not set")]

FRI, MON, TUE, WED = D("2026-11-20"), D("2026-11-23"), D("2026-11-24"), D("2026-11-25")
ENV = {"MINISTP_DATABASE_URL": URL}


def _daily(conn, broker, day):
    broker.set_day(day)
    broker.orders.setdefault(day, {})
    return daily_close(books(conn), broker, day)


def _check(conn, key):
    return next(c for c in integrity_report(conn, CAL, FEES, {KODEX.symbol: KODEX}) if c.key == key)


def test_a_note_accrues_at_each_close_and_matures_into_cash(conn, broker):  # noqa: F811
    broker.set_day(FRI)
    open_books(books(conn), broker, FRI)
    broker.orders[FRI] = {}
    p = term_products.register(conn, "발행어음", "어느 증권 발행어음 1개월", "tester")
    assert p.product_id == "M0001" and p.asset_type == "NOTE"
    with pytest.raises(TermError, match="RP·발행어음·MMF·CP"):
        term_products.register(conn, "ELS", "주가연계", "tester")
    with pytest.raises(psycopg.errors.RaiseException, match="단기금융"):
        conn.execute("insert into instruments (symbol, name, market, asset_type) values ('Q1', 'RP', 'KOSPI', 'RP')")

    h = term_products.place(books(conn), conn, FRI, "m0001", 36_500_000, "3", maturity=WED)   # 하루 3,000원
    assert h.holding_id == "T0001"
    broker.cash -= 36_500_000                       # 증권사 예수금에서도 나갔어요
    report = _daily(conn, broker, FRI)
    assert report.closed and all(r.status is Status.MATCH for r in report.results)
    assert any("이자 발생 1건, 3,000원" in n for n in report.notes)

    report = _daily(conn, broker, MON)               # 토·일·월 사흘치
    assert any("9,000원" in n for n in report.notes) and report.closed
    row = conn.execute("select principal, accrued, maturity, closed_on from term_holdings_v where holding_id = 'T0001'"
                       ).fetchone()
    assert row == (36_500_000, 12_000, WED, None)
    assert _check(conn, "terms").ok

    tax = interest_withholding(15_000)               # 만기 수요일: 금·토·일·월·화 닷새치
    broker.cash += 36_500_000 + 15_000 - tax
    _daily(conn, broker, TUE)
    report = _daily(conn, broker, WED)
    assert any("만기 T0001" in n for n in report.notes) and report.closed
    led = books(conn).ledger
    assert led.term_holdings()["T0001"].closed_on == WED and led.term_value() == 0
    assert conn.execute("select reason, amount from cash_ledger where reason = 'TERM_REDEMPTION'").fetchone() == (
        "TERM_REDEMPTION", 36_500_000 + 15_000 - tax)
    assert conn.execute("select count(*) from term_position_ledger").fetchone()[0] == 1 + 3 + 1
    check = _check(conn, "terms")
    assert check.ok and "계약 1건(보유 0건)" in check.detail
    assert all(c.ok for c in integrity_report(conn, CAL, FEES, {KODEX.symbol: KODEX})), [
        (c.key, c.detail) for c in integrity_report(conn, CAL, FEES, {KODEX.symbol: KODEX}) if not c.ok]


def test_term_commands(conn, broker, capsys):  # noqa: F811
    broker.set_day(FRI)
    open_books(books(conn), broker, FRI)
    now = lambda: dt.datetime(2026, 11, 20, 10, 0)    # noqa: E731
    assert cli.run(["term", "product-add", "RP", "수시 RP"], environ=ENV, now=now) == 0
    assert cli.run(["term", "product-add", "CP", "어느 회사 CP 91일"], environ=ENV, now=now) == 0
    assert cli.run(["term", "place", "M0001", "1000000", "--rate", "2.5", "--date", "2026-11-20"], environ=ENV, now=now) == 0
    assert cli.run(["term", "place", "M0002", "990000", "--maturity", "2027-02-19", "--maturity-amount", "1000000",
                    "--date", "2026-11-20"], environ=ENV, now=now) == 0
    assert cli.run(["term", "place", "M0002", "990000", "--rate", "3", "--maturity", "2027-02-19",
                    "--date", "2026-11-20"], environ=ENV, now=now) == 1
    assert cli.run(["term", "redeem", "T0001", "--principal", "400000", "--date", "2026-11-20"], environ=ENV, now=now) == 0
    assert cli.run(["term", "products"], environ=ENV, now=now) == 0
    assert cli.run(["term", "list"], environ=ENV, now=now) == 0
    out = capsys.readouterr().out
    assert "M0001 RP" in out.replace("  ", " ") or "M0001  RP" in out
    assert "T0001" in out and "원금 600,000" in out and "T0002" in out and "만기 2027-02-19" in out
    assert "CP·전단채·CD는 만기일과 만기 액면" in out


def test_mmf_is_stored_priced_redeemed_and_checked(conn, broker, capsys):  # noqa: F811
    """R-167: MMF 가입·기준가·환매가 단기금융 보유 원장(좌수·평가조정)에 남고, 무결성 점검이 1210 잔액까지 맞춰 봐요."""
    broker.set_day(FRI)
    open_books(books(conn), broker, FRI)
    now = lambda: dt.datetime(2026, 11, 20, 10, 0)    # noqa: E731
    assert cli.run(["term", "product-add", "MMF", "법인 MMF"], environ=ENV, now=now) == 0
    assert cli.run(["term", "place", "M0001", "10000000", "--units", "9990000", "--date", "2026-11-20"],
                   environ=ENV, now=now) == 0
    assert cli.run(["term", "place", "M0001", "10000000", "--rate", "3", "--date", "2026-11-20"], environ=ENV, now=now) == 1
    assert cli.run(["term", "price", "T0001", "1001.20", "--date", "2026-11-20"], environ=ENV, now=now) == 0
    out = capsys.readouterr().out
    assert "MMF는 산 좌수" in out and "평가금액 10,001,988원, 평가손익 +1,988원" in out
    row = conn.execute("select principal, units, valuation from term_holdings_v where holding_id = 'T0001'").fetchone()
    assert row == (10_000_000, 9_990_000, 1_988)
    assert _check(conn, "terms").ok
    assert cli.run(["term", "redeem", "T0001", "--units", "4995000", "--proceeds", "5001500", "--tax", "0",
                    "--date", "2026-11-20"], environ=ENV, now=now) == 0
    assert cli.run(["term", "list"], environ=ENV, now=now) == 0
    out = capsys.readouterr().out
    assert "MMF 환매: 손익 +1,500원" in out and "4,995,000좌" in out
    led = books(conn).ledger
    h = led.term_holdings()["T0001"]
    assert (h.units, h.principal, h.valuation) == (4_995_000, 5_000_000, 994)
    assert conn.execute("select kind, units_delta, valuation_delta from term_position_ledger order by id").fetchall() == [
        ("PLACE", 9_990_000, 0), ("PRICE", 0, 1_988), ("REDEEM", -4_995_000, -994)]
    assert all(c.ok for c in integrity_report(conn, CAL, FEES, {KODEX.symbol: KODEX})), [
        (c.key, c.detail) for c in integrity_report(conn, CAL, FEES, {KODEX.symbol: KODEX}) if not c.ok]


def test_asset_recon_compares_typed_broker_numbers_with_the_contracts(conn, broker, capsys):  # noqa: F811
    """R-167: 증권사 자산현황(직접 입력)을 묶음별로 남기고 원장 금액과 맞춰 봐요. 원장에 없는 ELS가 증권사에 있으면 차이."""
    from ministp import asset_recon as ar
    broker.set_day(FRI)
    open_books(books(conn), broker, FRI)
    now = lambda: dt.datetime(2026, 11, 20, 10, 0)    # noqa: E731
    term_products.register(conn, "RP", "수시 RP", "tester")
    term_products.register(conn, "MMF", "법인 MMF", "tester")
    term_products.place(books(conn), conn, FRI, "M0001", 3_000_000, "2.5")
    term_products.place(books(conn), conn, FRI, "M0002", 1_000_000, units=1_000_000)
    assert cli.run(["term", "recon"], environ=ENV, now=now) == 0
    assert "맞춰 본 기록이 없어요" in capsys.readouterr().out
    assert cli.run(["term", "recon", "--set", "RP=3000000", "--set", "MMF=1000000", "--set", "ELS=0"],
                   environ=ENV, now=now) == 0
    out = capsys.readouterr().out
    assert "1회차" in out and "증권사와 같아요" in out
    assert cli.run(["term", "recon", "--set", "RP=3000205", "--set", "ELS=50000000"], environ=ENV, now=now) == 0
    out = capsys.readouterr().out
    assert "2회차" in out and "RP·발행어음 +205원" in out and "ELS·DLS +50,000,000원" in out
    r = ar.latest(conn, "A0001", FRI)
    assert [(x.group, x.broker, x.ledger, x.verdict) for x in r.rows] == [
        ("ELS", 50_000_000, 0, "차이"), ("RP_NOTE", 3_000_205, 3_000_000, "차이")]
    assert cli.run(["term", "recon", "--set", "모르는=1"], environ=ENV, now=now) == 1
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("update asset_recons set broker_amount = 0")


def test_asset_recon_reads_the_kis_rows_by_their_order():
    from ministp import asset_recon as ar
    rows = [{"evlu_amt": "0"} for _ in range(20)]
    rows[0]["evlu_amt"], rows[1]["evlu_amt"], rows[7]["evlu_amt"] = "1000", "2000", "3000"
    rows[11]["evlu_amt"], rows[12]["evlu_amt"], rows[17]["evlu_amt"], rows[19]["evlu_amt"] = "40", "50", "600", "6690"
    got = ar.from_kis(rows)
    assert (got["STOCK"], got["FUND"], got["RP_NOTE"], got["BILL"], got["CASH"], got["TOTAL"]) == (
        1000, 2000, 3000, 90, 600, 6690)
    assert ar.from_kis([{"evlu_amt": "7"}] + [{}] * 16)["FUND"] == 7          # 21번 계좌: 첫 줄이 수익증권
    with pytest.raises(ar.AssetReconError, match="19행"):
        ar.from_kis([{}] * 19)


def test_screen_records_terms_and_shows_them_with_the_broker_numbers(conn, broker):  # noqa: F811
    """STP-1280: 버튼이 명령 창과 같은 함수로 가입·기준가·상환·환매·자산현황을 남기고, 그리드는 트랜잭션이 준 열을 보여요.
    샘플 DB에는 단기금융 계약이 없어서 상세 그리드(거래 이력·묶음별 금액)는 여기서 확인해요."""
    from ministp import audit
    from ministp.ui.actions import ActionContext, ActionError, run_action
    from ministp.ui.definitions import load_screens
    from ministp.ui.transactions import TxContext, output_problems, run_tx
    broker.set_day(FRI)
    open_books(books(conn), broker, FRI)
    ctx = ActionContext(conn, CAL, FEES, FRI)
    with audit.acting_as("UI", "tester", tx="STP1280U06"):
        assert "M0001" in run_action("STP1280U06", ctx, {"kind": "RP", "name": "수시 RP"})
        run_action("STP1280U06", ctx, {"kind": "MMF", "name": "법인 MMF"})
        with pytest.raises(ActionError, match="RP·발행어음·MMF·CP"):
            run_action("STP1280U06", ctx, {"kind": "ELS", "name": "주가연계"})
    with audit.acting_as("UI", "tester", tx="STP1280U01"):
        assert "가입 T0001" in run_action("STP1280U01", ctx, {"product_id": "M0001", "amount": "3000000", "rate": "2.5"})
        assert "9,990,000좌" in run_action("STP1280U01", ctx, {"product_id": "M0002", "amount": "10000000",
                                                                  "units": "9990000"})
        with pytest.raises(ActionError, match="기록하지 않았어요: MMF는 산 좌수"):
            run_action("STP1280U01", ctx, {"product_id": "M0002", "amount": "1000", "rate": "3"})
    assert "평가손익 +1,988원" in run_action("STP1280U03", ctx, {"holding_id": "T0002", "price": "1001.20"})
    assert "약정 이율 2.7%" in run_action("STP1280U02", ctx, {"holding_id": "T0001", "rate": "2.7"})
    assert "남은 원금 2,000,000원" in run_action("STP1280U04", ctx, {"holding_id": "T0001", "principal": "1000000"})
    assert "남은 4,995,000좌" in run_action("STP1280U05", ctx, {"holding_id": "T0002", "units": "4995000",
                                                              "proceeds": "5001500", "tax": "0"})
    assert "1회차" in run_action("STP1280U07", ctx, {"rp_note": "2000000", "fund": "5000994", "els": "0"})
    with pytest.raises(ActionError, match="증권사 연결 없이"):
        run_action("STP1280U08", ctx, {})

    class Live:
        asset_summary_supported = True

        def get_asset_summary(self):
            rows = [{"evlu_amt": "0"} for _ in range(20)]
            rows[1]["evlu_amt"], rows[7]["evlu_amt"] = "5000994", "2000100"
            return rows
    ctx.broker = lambda books, day: Live()
    assert "RP·발행어음 +100원" in run_action("STP1280U08", ctx, {})
    ctx.broker = lambda books, day: object()
    with pytest.raises(ActionError, match="실전 계좌만"):
        run_action("STP1280U08", ctx, {})
    assert {a for (a,) in conn.execute("select distinct action from audit_log")} >= {"TERM_PRODUCT", "TERM_RECORD",
                                                                                   "ASSET_RECON"}

    tx = TxContext(conn, CAL, FEES, FRI)
    assert output_problems({"STP-1280": load_screens()["STP-1280"]}, tx) == []
    rows = run_tx("STP1280R01", tx, {"state": "보유 중"}).datasets["main"].records()
    assert [(r["holding_id"], r["fund"], r["rate_ok"], r["value"]) for r in rows] == [
        ("T0001", "N", "Y", 2_000_000), ("T0002", "Y", "N", 5_000_994)]
    moves = run_tx("STP1280R02", tx, {"holding_id": "T0002"}).datasets["main"].records()
    assert [(m["kind"], m["cash"]) for m in moves] == [("PLACE", -10_000_000), ("PRICE", 0), ("REDEEM", 5_001_500)]
    rounds = run_tx("STP1280R04", tx, {}).datasets["main"].records()
    assert [(r["round_no"], r["source"], r["verdict"]) for r in rounds] == [(2, "BROKER", "차이"), (1, "MANUAL", "일치")]
