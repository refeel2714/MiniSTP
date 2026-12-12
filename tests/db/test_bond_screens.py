"""채권 조회 화면이 보여 주는 값 (STP-7100 채권 탭 · STP-7102 채권 현금흐름 · STP-1420 채권 보유, R-134~R-139)."""
import pytest

from db.test_bond_ledger import DAY, KTB, booked
from db.test_ops import CAL, FEES, D, conn  # noqa: F401
from ministp.ui.definitions import load_screens
from ministp.ui.transactions import TxContext, TxError, output_problems, run_tx

BOND_SCREENS = ("STP-7102", "STP-1420")
NEXT = D("2026-12-15")


def ctx(conn, day=NEXT):  # noqa: F811
    return TxContext(conn, CAL, FEES, day)


def rows(conn, tx, day=NEXT, **params):  # noqa: F811
    return run_tx(tx, ctx(conn, day), params).datasets["main"].records()


def test_bond_screens_show_only_what_their_transactions_return(conn):  # noqa: F811
    booked(conn)
    screens = {k: v for k, v in load_screens().items() if k in BOND_SCREENS}
    assert set(screens) == set(BOND_SCREENS)
    assert output_problems(screens, ctx(conn)) == []


def test_bond_tab_lists_issues_with_the_values_of_the_day(conn):  # noqa: F811
    booked(conn)
    (r,) = rows(conn, "STP7100R07")
    assert (r["symbol"], r["name"], r["bond_class"], r["issue_date"], r["maturity_date"]) == (
        KTB.isin, KTB.name, "KTB", D("2026-06-10"), D("2029-06-10"))
    assert r["next_coupon"] == D("2027-06-10") and r["version"] == 1 and r["as_of"] == NEXT
    assert rows(conn, "STP7100R07", keyword="없는이름") == []
    assert [x["symbol"] for x in rows(conn, "STP7100R07", keyword="03250")] == [KTB.isin]
    terms = rows(conn, "STP7100R08", symbol=KTB.isin)
    assert {x["item"] for x in terms} >= {"표면이율", "만기일"}


def test_cashflow_screen_scales_interest_to_the_face_asked_for(conn):  # noqa: F811
    booked(conn)
    base = rows(conn, "STP7102R01", symbol=KTB.isin)
    assert [x["seq"] for x in base] == list(range(1, 7))                      # 3년, 6개월마다
    assert [x["interest"] for x in base] == [162] * 6                         # 10,000 × 3.25% ÷ 2 = 162.5, 원 미만 절사
    assert [x["principal"] for x in base] == [0] * 5 + [10_000]
    big = run_tx("STP7102R01", ctx(conn), {"symbol": KTB.isin, "face": 100_000_000})
    assert [x["interest"] for x in big.datasets["main"].records()] == [1_625_000] * 6
    assert big.meta == {"face": "100,000,000원", "interest_total": "9,750,000원", "principal_total": "100,000,000원"}
    states = [x["state"] for x in base]
    assert len(set(states[:1] + states[2:])) == 2 and states[1] != states[0] != states[2]   # 지난·이번·예정
    assert rows(conn, "STP7102R01") == base                                   # 종목 없이 열면 첫 채권
    with pytest.raises(TxError):
        rows(conn, "STP7102R01", symbol="KR0000000000")


def test_holdings_screen_matches_the_bond_position_and_its_ledger(conn):  # noqa: F811
    led = booked(conn)
    pos = led.bond_position(KTB.isin)
    (h,) = rows(conn, "STP1420R01")
    assert (h["symbol"], h["face"], h["book_cost"], h["accrued"], h["coupon_due"]) == (
        KTB.isin, 60_000_000, 60_878_571, 32_142, 0) == (KTB.isin, pos.face, pos.book_cost, pos.accrued, pos.coupon_due)
    assert str(h["avg_price"]) == "10146.43"                                  # 60,878,571 ÷ 6,000 구좌(1만원)
    moves = rows(conn, "STP1420R02", symbol=KTB.isin)
    assert [m["kind"] for m in moves] == ["SELL", "ACCRUAL", "ACCRUAL", "BUY"]  # 최근 것이 위
    assert (moves[0]["face"], moves[0]["book_cost"], moves[0]["accrued"]) == (h["face"], h["book_cost"], h["accrued"])
    assert rows(conn, "STP1420R01", day=DAY)[0]["face"] == 60_000_000          # 보유는 원장의 지금 값
