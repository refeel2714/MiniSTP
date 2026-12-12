"""장부별 채권 원장 (R-144~R-146, ERD v2.42): 같은 국고채를 FVPL·상각후원가·FVOCI 장부가 나눠 들 때."""
from decimal import Decimal

import pytest

from db.test_bond_orders import FRI, KTB, MON, THU, TUE, WED, books, close, opened
from db.test_ops import CAL, FEES, D, conn  # noqa: F401
from ministp import allocation, bond_orders
from ministp.allocation import AllocationError
from ministp.bond_orders import BondOrderError
from ministp.bonds import BondError
from ministp.ledger import Side
from ministp.ops import load_instruments
from ministp.store.integrity import integrity_report

FACE = 100_000_000


def three_books(conn):  # noqa: F811
    """B0001 기본(FVPL), B0002 상각후원가, B0003 FVOCI. 월요일에 장부마다 액면 1억을 9,700원(할인)에 사요."""
    broker = opened(conn, cash=500_000_000)
    allocation.set_uses_books(conn, "A0001", True, "장부 배분 시작")
    ac = allocation.add_book(conn, "A0001", "AC", "만기 보유 채권", opened_on=MON).book_id
    oci = allocation.add_book(conn, "A0001", "FVOCI", "매도 가능 채권", opened_on=MON).book_id
    for n, book in enumerate((None, ac, oci), 1):
        bond_orders.place(books(conn), broker, MON, KTB.isin, Side.BUY, FACE, "9700", book=book)
        broker.fill_bond(f"B{n:09d}")
    broker.bond_prices[KTB.isin] = "9705"
    close(conn, broker, MON)
    return broker, ac, oci


def ledger_of(conn):  # noqa: F811
    b = books(conn)
    return b, allocation.book_ledger(conn, b.ledger, "A0001")


def balance(bl, book, code):
    return bl.balances(book_id=book).get((book, code), 0)


def test_each_book_carries_the_same_bond_under_its_own_measurement(conn):  # noqa: F811
    broker, ac, oci = three_books(conn)
    b, bl = ledger_of(conn)
    assert bl.bonds.faces() == {"B0001": {KTB.isin: FACE}, ac: {KTB.isin: FACE}, oci: {KTB.isin: FACE}}
    accrued = 1_598_360                                   # 6/10~12/6 경과이자, 장부마다 같아요
    clean = 97_000_000 - accrued
    fee = 14_550                                           # 97,000,000 × 0.015%, 10원 미만 절사
    # 매수: FVPL은 수수료를 비용으로, AC·FVOCI는 원가에
    buys = {e.book_id: {ln.code: ln.debit - ln.credit for ln in e.lines} for e in bl.entries if e.kind == "EXECUTION"}
    assert buys["B0001"] == {"1300": clean, "1050": accrued, "5030": fee, "2010": -(97_000_000 + fee)}
    assert buys[ac] == {"1340": clean + fee, "1050": accrued, "2010": -(97_000_000 + fee)}
    assert buys[oci] == {"1320": clean + fee, "1050": accrued, "2010": -(97_000_000 + fee)}
    # 그날의 이자: 표면이자는 세 장부가 같고, AC·FVOCI는 할인 상각만큼 더 잡아요
    day_coupon = 8_880                                     # 1,625,000 × 181/183 − 1,598,360
    # 계좌는 3억을 한 덩어리로 세어 장부 셋의 합보다 1원 많아요. 그 1원은 번호가 앞선 장부가 받아요 (v1.106)
    assert [balance(bl, k, "1050") for k in ("B0001", ac, oci)] == [accrued + day_coupon + 1, accrued + day_coupon,
                                                                    accrued + day_coupon]
    assert sum(balance(bl, k, "1050") for k in ("B0001", ac, oci)) == b.ledger.bond_position(KTB.isin).receivable
    amort = balance(bl, ac, "1340") - (clean + fee)
    assert amort > 0 and balance(bl, oci, "1320") - (clean + fee) == amort
    assert balance(bl, ac, "4040") == balance(bl, oci, "4040") == -(day_coupon + amort)
    assert balance(bl, "B0001", "4040") == -(day_coupon + 1)
    # 평가: FVPL은 당기손익, FVOCI는 기타포괄손익, AC는 없음
    fair = 97_050_000 - (accrued + day_coupon)
    assert balance(bl, "B0001", "1310") == fair - 1 - clean == -balance(bl, "B0001", "4020") - balance(bl, "B0001", "5020")
    assert balance(bl, oci, "1330") == fair - (clean + fee + amort) == -balance(bl, oci, "3130")
    assert not any(code in ("1310", "1330", "3130", "4020", "5020") for (bk, code) in bl.balances(book_id=ac))
    # 돈과 액면은 계좌 합 = 장부 합
    assert allocation.book_cash(b.ledger, bl).ok
    assert sum(balance(bl, k, "1010") for k in ("B0001", ac, oci)) == b.ledger.cash_balance()
    assert all(c.ok for c in integrity_report(conn, CAL, FEES, load_instruments(conn)))


def test_coupon_and_sale_split_the_cash_exactly_and_the_sale_is_against_amortised_cost(conn):  # noqa: F811
    broker, ac, oci = three_books(conn)
    for day in (TUE, WED, THU):
        broker.set_day(day)
        broker.bond_prices[KTB.isin] = "9706" if day < THU else "9545"
        report = close(conn, broker, day)
    assert any("채권 이자" in n and "4,875,000" in n for n in report.notes)      # 세 장부의 이표를 계좌가 한 번에 받아요
    b, bl = ledger_of(conn)
    coupons = {e.book_id: {ln.code: ln.debit - ln.credit for ln in e.lines} for e in bl.entries if e.kind == "COUPON"}
    assert {k: v["1050"] for k, v in coupons.items()} == {"B0001": -1_625_000, ac: -1_625_000, oci: -1_625_000}
    account_tax = next(e for e in b.ledger.events if type(e).__name__ == "BondCouponEvent").tax
    assert sum(v["1040"] for v in coupons.values()) == account_tax
    assert sum(v["1010"] for v in coupons.values()) == 4_875_000 - account_tax
    assert allocation.book_cash(b.ledger, bl).ok
    # 금요일: 상각후원가 장부가 절반을 팔아요. 다른 장부의 몫은 팔 수 없어요
    broker.set_day(FRI)
    with pytest.raises(BondOrderError) as e:
        bond_orders.place(books(conn), broker, FRI, KTB.isin, Side.SELL, 2 * FACE, "9550", book=ac)
    assert e.value.reason == "INSUFFICIENT_FACE"
    with pytest.raises(BondOrderError) as e:
        bond_orders.place(books(conn), broker, FRI, KTB.isin, Side.SELL, FACE, "9550", book="B0099")
    assert e.value.reason == "BAD_ORDER"
    before = allocation.book_ledger(conn, books(conn).ledger, "A0001").bonds.cost(ac, KTB.isin)
    bond_orders.place(books(conn), broker, FRI, KTB.isin, Side.SELL, FACE // 2, "9550", book=ac)
    broker.fill_bond("B000000001")
    broker.bond_prices[KTB.isin] = "9550"
    close(conn, broker, FRI)
    b, bl = ledger_of(conn)
    assert bl.bonds.faces()[ac] == {KTB.isin: FACE // 2} and bl.bonds.faces()["B0001"] == {KTB.isin: FACE}
    sale = next(e for e in bl.entries if e.kind == "EXECUTION" and e.book_id == ac and any(ln.code == "1020" for ln in e.lines))
    lines = {ln.code: ln.debit - ln.credit for ln in sale.lines}
    sold_accrued = lines["1050"] + lines.get("4040", 0)            # 판 미수수익 + 그날 아직 잡지 않은 이자
    proceeds_clean = 47_750_000 + sold_accrued                      # 체결금액 − 경과이자 (sold_accrued는 음수)
    pnl = -(lines.get("4060", 0) + lines.get("5060", 0))
    assert abs(-lines["1340"] - before // 2) <= 1                   # 장부금액의 절반이 나가요
    assert pnl == proceeds_clean + lines["1340"]                    # 처분손익 = 받은 값 − 상각후원가
    after = bl.bonds.cost(ac, KTB.isin)
    assert abs(after - before // 2) < 20_000                        # 남은 절반 + 그날의 상각
    assert allocation.book_cash(b.ledger, bl).ok
    assert all(c.ok for c in integrity_report(conn, CAL, FEES, load_instruments(conn)))


def test_amortised_cost_books_take_only_bonds(conn):  # noqa: F811
    from ministp.approval import Line
    broker, ac, oci = three_books(conn)
    insts = load_instruments(conn)
    with pytest.raises(AllocationError, match="채권만"):
        allocation.check_fvoci_eligible(conn, "A0001", [Line("069500", Side.BUY, 1, None)], [{ac: 1}], insts)
    with pytest.raises(BondError, match="유효이자율을 구하지 못해"):      # 유효이자율이 서지 않는 값은 주문 전에 막아요
        bond_orders.quote(books(conn), MON, KTB.isin, Side.BUY, 1_000_000, "20", book=ac)
    assert bond_orders.quote(books(conn), MON, KTB.isin, Side.BUY, 1_000_000, "20").amount == 2_000     # FVPL 장부는 상관없어요
    assert bond_orders.quote(books(conn), MON, KTB.isin, Side.SELL, 1_000, "9700", book=oci).sellable_face == FACE
    assert bond_orders.quote(books(conn), MON, KTB.isin, Side.SELL, 1_000, "9700").sellable_face == FACE   # 기본 장부
    assert Decimal("5.2") < allocation.book_ledger(conn, books(conn).ledger, "A0001").bonds.basis[(ac, KTB.isin)].rate < Decimal("5.4")


def test_the_bond_holdings_screen_shows_each_book_and_its_entries(conn):  # noqa: F811
    """STP-1420 장부별 탭: 장부 × 종목의 장부금액·유효이자율과 그 장부의 채권 전표."""
    from ministp.ui.definitions import load_screens
    from ministp.ui.transactions import TxContext, output_problems, run_tx
    broker, ac, oci = three_books(conn)
    ctx = TxContext(conn, CAL, FEES, MON)
    res = run_tx("STP1420R03", ctx, {})
    rows = {r["book_id"]: r for r in res.datasets["main"].records()}
    assert set(rows) == {"B0001", ac, oci} and res.meta["books"] == "3개" and res.meta["face"] == f"{3 * FACE:,}원"
    acct = books(conn).ledger.bond_position(KTB.isin)
    assert sum(r["face"] for r in rows.values()) == acct.face
    assert sum(r["accrued"] + r["coupon_due"] for r in rows.values()) == acct.receivable
    assert (rows["B0001"]["purpose"], rows["B0001"]["eir_rate"], rows["B0001"]["amortized"]) == ("FVPL", None, None)
    assert rows[ac]["purpose"] == "AC" and Decimal("5.2") < rows[ac]["eir_rate"] < Decimal("5.4")
    assert rows[ac]["book_cost"] == rows[oci]["book_cost"] > rows["B0001"]["book_cost"]      # 수수료와 상각이 원가에
    assert rows[ac]["amortized"] == rows[ac]["book_cost"] - rows["B0001"]["book_cost"]
    lines = run_tx("STP1420R04", ctx, {"row_key": rows[ac]["row_key"]}).datasets["main"].records()
    assert {ln["kind"] for ln in lines} >= {"EXECUTION", "INTEREST_ACCRUAL", "BOND_AMORTIZATION"}
    assert sum(ln["debit"] for ln in lines) == sum(ln["credit"] for ln in lines)
    assert {ln["account_code"] for ln in lines if ln["kind"] == "BOND_AMORTIZATION"} == {"1340", "4040"}
    assert all(ln["account_name"] for ln in lines)
    assert output_problems({"STP-1420": load_screens()["STP-1420"]}, ctx) == []
    # 분개 조회(STP-3200) 장부 보기: 채권 계정과 전표 유형이 코드가 아니라 이름으로 나와요
    seen = set()
    for ev in run_tx("STP3200R01", ctx, {"book": oci}).datasets["main"].records():
        for ln in run_tx("STP3200R02", ctx, {"seq": ev["seq"], "book": oci}).datasets["journal"].records():
            assert ln["account_name"] != ln["account_code"] and not ln["kind_name"].isascii(), ln
            seen.add(ln["account_code"])
    assert {"1320", "1330", "3130", "4040"} <= seen
