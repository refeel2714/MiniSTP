"""키 채번과 용어 사전 (12/4 사용자): 화면의 추가는 키를 받지 않고, 순번 키는 다음 번호, 영어 코드는 한글 이름에서."""
import datetime as dt
import os

import pytest

from ministp import accounts, codes, limits, terms
from ministp.ops import OpsError
from ministp.store import PostgresLedgerStore

psycopg = pytest.importorskip("psycopg")

from db.test_ops import CAL, FEES  # noqa: E402

URL = os.environ.get("MINISTP_TEST_DATABASE_URL")
pytestmark = [pytest.mark.db, pytest.mark.skipif(not URL, reason="MINISTP_TEST_DATABASE_URL not set")]
TODAY = dt.date(2026, 12, 4)


@pytest.fixture
def conn():
    with psycopg.connect(URL, autocommit=True) as c:
        c.execute("drop schema if exists public cascade; create schema public")
        PostgresLedgerStore(c).init_schema()
        yield c


def test_sequence_keys_take_the_next_number(conn):
    assert terms.next_id(conn, "company", lock=False) == "C0002"
    assert accounts.add_company(conn, None, "둘째 법인") == "C0002"
    accounts.add_company(conn, "C0007", "옮겨 온 법인")                     # CLI·업로드는 키를 그대로 받아요
    assert accounts.add_company(conn, None, "다음 법인") == "C0008"
    a = accounts.add_account(conn, None, "C0002", "연금 계좌", credential_ref="KIS_2", opened_on=TODAY)
    assert a.account_id == "A0002"
    first = terms.next_id(conn, "guide", lock=False)
    assert first != "G00" and limits.add_guide(conn, None, "새 지침", TODAY) == first   # G00은 지침 없음 자리
    with pytest.raises(OpsError, match="법인 별칭"):
        accounts.add_company(conn, None, " ")
    assert terms.preview(conn, "account")["code"] == "A0003"


def test_codes_come_from_the_korean_name_through_the_dictionary(conn):
    assert terms.make_code(conn, "자금 출처", "group").problem.startswith("이미 있는 코드 그룹 ID예요: FUND_SOURCE")
    made = terms.make_code(conn, "국내주식 단기 운용", "group")
    assert (made.code, made.text, made.problem) == (
        "KR_EQ_SHORT_MGMT", "국내(KR) + 주식(EQ) + 단기(SHORT) + 운용(MGMT)", None)
    assert terms.make_code(conn, "종목당 비중", "limit_kind").problem.startswith("이미 있는 한도 종류 코드예요: SYMBOL_WEIGHT")
    assert terms.make_code(conn, "5% 대량보유 보고", "rule").problem.startswith("공시 기준선 코드는 영문자로 시작")
    assert terms.make_code(conn, "대량보유 5% 보고", "rule").code == "LARGE_HOLDING_5_PCT_REPORT"
    assert "사전에 없는 단어: 당좌, 수표" in terms.make_code(conn, "당좌 수표", "group").problem
    assert terms.make_code(conn, "국내 채권", "code").problem == "코드 그룹을 먼저 골라 주세요."
    assert terms.make_code(conn, "국내 채권", "code", "ASSET_CLASS").code == "KR_BOND"
    assert terms.make_code(conn, "현금성", "code", "ASSET_CLASS").problem.startswith("이미 있는 코드예요: CASH 현금성")
    long = " ".join(["자산"] * 9)
    assert "너무 길어요" in terms.make_code(conn, long, "limit_kind").problem


def test_the_dictionary_grows_and_its_changes_do_not_touch_made_codes(conn):
    assert "당좌" not in terms.words(conn)
    assert codes.effect(conn, "FUND_SOURCE").startswith("더하면 장부 관리(STP-4410)")
    assert "단어를 더했어요: 당좌 → CHECKING" in terms.set_word(conn, "당좌", "checking", "checking account")
    assert terms.make_code(conn, "당좌 자금", "group").code == "CHECKING_FUND"
    assert conn.execute("select fixed, used_by from code_groups where group_id = 'TERM'").fetchone() == (False, None)
    assert "기본 단어 '운용'를 MGMT → OPS로" in terms.set_word(conn, "운용", "OPS")
    assert terms.make_code(conn, "단기 운용", "group").code == "SHORT_OPS"
    assert {w.word: w.source for w in terms.word_list(conn)}["운용"] == "기본 고침"
    with pytest.raises(OpsError, match="바뀐 것이 없어요"):
        terms.set_word(conn, "운용", "OPS")
    with pytest.raises(OpsError, match="한글 단어는"):
        terms.set_word(conn, "단기 운용", "X")
    with pytest.raises(OpsError, match="영문 약어는"):
        terms.set_word(conn, "단타", "1X")
    terms.set_word_in_use(conn, "주식", False)                      # 기본 단어를 빼면 끈 행이 생겨요
    assert "사전에 없는 단어: 주식" in terms.make_code(conn, "국내 주식", "group").problem
    terms.set_word_in_use(conn, "주식", True)
    assert terms.make_code(conn, "국내 주식", "group").code == "KR_EQ"
    assert codes.check(conn) == []                                    # 사전 그룹은 코드 점검에 걸리지 않아요


def test_the_screen_previews_the_key_it_will_give(conn):
    from fastapi.testclient import TestClient

    from ministp.ui import app as ui_app
    client = TestClient(ui_app.create_app(URL, calendar=CAL, fees=FEES, allowed_hosts=["testserver"]))

    def tx(tx_id, **params):
        r = client.post(f"/api/tx/{tx_id}", json={"params": params})
        assert r.status_code == 200, r.text
        return r.json()

    assert tx("STP4610R03", kind="company")["meta"]["code"] == "C0002"
    meta = tx("STP4610R03", kind="code", name="국내 채권", group_id="ASSET_CLASS")["meta"]
    assert meta == {"code": "KR_BOND", "parts": "국내(KR) + 채권(BOND)", "problem": ""}
    assert "사전에 없는 단어" in tx("STP4610R03", kind="group", name="당좌")["meta"]["problem"]
    tried = tx("STP4610R02", name="일일 매수 상한")["datasets"]["main"]
    assert [r[1] for r in tried["rows"]] == ["DAILY_BUY_CAP"] * 3
    words = tx("STP4610R01")["datasets"]["main"]
    assert words["columns"] == ["word", "abbr", "english", "source", "in_use"] and len(words["rows"]) == len(
        {w for w, _, _ in terms.BASE})


def test_the_add_buttons_take_no_key(conn):
    from ministp.ui.actions import ActionContext, ActionError, run_action
    ctx = ActionContext(conn, CAL, FEES, TODAY)
    said = run_action("STP5400U04", ctx, {"method": "CROSS_UP", "name": "임원 소유 보고", "threshold_pct": "1",
                                          "basis": "시험", "due_kind": "BUSINESS_DAYS", "due_n": 5})
    assert "OFFICER_OWN_REPORT" in said
    said = run_action("STP5300U04", ctx, {"name": "일일 매도 한도", "measure": "DAILY_BUY"})
    assert "DAILY_SELL_LIMIT" in said
    for tx, params in [("STP5400U04", {"rule_code": "X"}), ("STP5300U04", {"kind_code": "X"}),
                       ("STP5300U01", {"guide_id": "G09"}), ("STP4600U01", {"group_id": "X"})]:
        with pytest.raises(ActionError, match="없는 입력 항목"):
            run_action(tx, ctx, {**params, "name": "이름"})
