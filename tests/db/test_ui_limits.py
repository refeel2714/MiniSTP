"""투자 지침 화면 (STP-5300, R-107): 오늘의 한도와 위반 기준·GAP, 지금 사용, 종류별 이력, 사용자가 만드는 한도 종류,
권한 관리자만 바꾸는 버튼."""
import os

import pytest

from ministp import audit, limits
from ministp.sample import build_sample
from ministp.store import DEFAULT_ACCOUNT
from ministp.ui.actions import ActionContext, run_action
from ministp.ui.transactions import TxContext, run_tx

psycopg = pytest.importorskip("psycopg")

from db.test_ops import CAL, FEES  # noqa: E402

URL = os.environ.get("MINISTP_TEST_DATABASE_URL")
pytestmark = [pytest.mark.db, pytest.mark.skipif(not URL, reason="MINISTP_TEST_DATABASE_URL not set")]


@pytest.fixture(scope="module")
def sample():
    with psycopg.connect(URL, autocommit=True) as c:
        return build_sample(c, CAL, FEES, days=8, seed=5, accounts=3)


@pytest.fixture
def conn(sample):
    with psycopg.connect(URL, autocommit=True) as c:
        yield c


def rows(res) -> list[dict]:
    return res.datasets["main"].records()


def test_the_screen_lists_guides_their_limits_and_the_accounts_mapped_to_them(conn, sample):
    ctx = TxContext(conn, CAL, FEES, sample.last_day)
    with audit.acting_as("UI", "choi.cfo"):
        res = run_tx("STP5300R01", ctx, {})
    got = {r["guide_id"]: r for r in rows(res)}
    assert list(got) == ["G00", "G01", "G02"] and res.meta["guide_lock"] == ""            # 모든 계좌의 권한 관리자
    assert got["G01"]["accounts"] == 1 and "종목당 비중 30%" in got["G01"]["internal"] and got["G01"]["external"] == "없음"
    assert "지분율 0.01%" in got["G02"]["external"] and "주의 종목 매수 막기 켬" in got["G02"]["external"]
    with audit.acting_as("UI", "kim.trader"):
        assert "권한 관리 권한이 없어요" in run_tx("STP5300R01", ctx, {}).meta["guide_lock"]
    lim = {r["kind"]: r for r in rows(run_tx("STP5300R02", ctx, {"guide_id": "G02"}))}
    assert list(lim) == [*limits.MEASURES, "MAJOR_HOLDER"] and lim["VOLUME_SHARE"]["limit_text"] == "5%"                        # 샘플이 만든 종류도 나와요
    assert lim["OWNERSHIP"]["scope"] == "외부" and lim["TOTAL_STOCK"]["limit_text"] == "한도 없음"
    assert (lim["OWNERSHIP"]["breach_text"], lim["OWNERSHIP"]["gap_text"], lim["OWNERSHIP"]["applied"]) == (
        "5%", "4.99%p", "걸림")                                                    # 위반 기준까지 남은 차이
    assert (lim["MAJOR_HOLDER"]["gap_text"], lim["MAJOR_HOLDER"]["applied"]) == ("2%p", "더 엄한 지분율")
    assert lim["TOTAL_STOCK"]["gap_text"] == "" and lim["MAJOR_HOLDER"]["measure_name"] == "지분율"
    assert lim["OWNERSHIP"]["basis"].startswith("(법인 전체 보유")                  # 계산 설명은 공통코드 설명
    from ministp import codes
    codes.rename(conn, "LIMIT_MEASURE", "OWNERSHIP", "시총 대비 보유", "법인 보유 ÷ 상장주식수")
    lim = {r["kind"]: r for r in rows(run_tx("STP5300R02", ctx, {"guide_id": "G02"}))}
    assert (lim["MAJOR_HOLDER"]["measure_name"], lim["MAJOR_HOLDER"]["basis"]) == ("시총 대비 보유", "법인 보유 ÷ 상장주식수")
    assert lim["MAJOR_HOLDER"]["kind_name"] == "주요주주 지분율"                    # 종류 이름은 종류 표에서
    kinds = {r["kind_code"]: r for r in rows(run_tx("STP5300R07", ctx, {}))}
    assert kinds["MAJOR_HOLDER"]["guides"] == "G02" and kinds["MAJOR_HOLDER"]["breach_text"] == "10%"
    assert kinds["OWNERSHIP"]["guides"] == "G02" and kinds["SYMBOL_WEIGHT"]["guides"] == "G01, G02"
    assert kinds["FLAGGED_BUY"]["breach_value"] == "" and kinds["DAILY_BUY"]["in_use"] == "사용"
    assert rows(run_tx("STP5300R02", ctx, {"guide_id": "G00"})) == []
    hist = rows(run_tx("STP5300R03", ctx, {"guide_id": "G01"}))
    assert [h["state"] for h in hist if h["kind"] == "TOTAL_STOCK"] == ["적용 중", "지난 행"]
    assert [r["account_id"] for r in rows(run_tx("STP5300R04", ctx, {"guide_id": "G02"}))] == ["A0002"]
    mapping = {r["account_id"]: r for r in rows(run_tx("STP5300R05", ctx, {}))}
    assert [mapping[a]["guide_id"] for a in ("A0001", "A0002", "A0003")] == ["G01", "G02", "G00"]
    assert mapping["A0003"]["state"] == "지침 없음" and got["G00"]["accounts"] == 1
    assert mapping["A0003"]["guide_name"] == "지침 없음"


def test_the_account_usage_shows_what_is_used_today(conn, sample):
    ctx = TxContext(conn, CAL, FEES, sample.last_day)
    res = run_tx("STP5300R06", ctx, {})
    got = {r["kind"]: r for r in rows(res)}
    assert res.meta["guide"].startswith("G01 기본 지침")
    assert got["SYMBOL_WEIGHT"]["limit_text"] == "30%" and got["SYMBOL_WEIGHT"]["used_text"].endswith("%")
    assert got["DAILY_BUY"]["limit_text"] == "50,000,000원" and got["DAILY_BUY"]["state"] in ("여유", "한도 근접")
    assert got["TOTAL_STOCK"]["usage"] is not None and got["ORDER_VALUE"]["state"] == "한도 없음"
    second = TxContext(conn, CAL, FEES, sample.last_day, "A0002")
    got = {r["kind"]: r for r in rows(run_tx("STP5300R06", second, {}))}
    assert got["OWNERSHIP"]["limit_text"] == "0.01%" and got["PRICE_DEVIATION"]["state"] == "주문마다"
    assert got["FLAGGED_BUY"]["limit_text"] == "켬" and got["OWNERSHIP"]["breach_text"] == "5%"
    assert got["MAJOR_HOLDER"]["applied"] == "더 엄한 지분율" and got["OWNERSHIP"]["applied"] == "걸림"
    assert got["OWNERSHIP"]["breach_room"].endswith("%")
    assert got["VOLUME_SHARE"]["limit_text"] == "5%" and "전일 거래량" in got["VOLUME_SHARE"]["basis"]
    picked = run_tx("STP5300R06", ctx, {"account_id": "A0002"})                 # 계좌별 지침 탭에서 고른 계좌
    assert picked.meta["guide"].startswith("G02") and rows(picked) == rows(run_tx("STP5300R06", second, {}))
    assert rows(run_tx("STP5300R06", ctx, {"account_id": "A0999"})) == []
    single = TxContext(conn, CAL, FEES, sample.last_day, "A0003")
    res = run_tx("STP5300R06", single, {})
    assert res.meta["guide"].startswith("G00 지침 없음") and {r["state"] for r in rows(res)} == {"지침 없음"}


def test_the_buttons_add_rows_and_the_basket_reads_them(conn, sample):
    ctx = ActionContext(conn, CAL, FEES, sample.last_day, DEFAULT_ACCOUNT)
    with audit.acting_as("UI", "choi.cfo"):
        said = run_action("STP5300U02", ctx, {"guide_id": "G01", "kind": "SYMBOL_WEIGHT", "limit_value": "12.5",
                                              "reason": "지침 개정"})
        assert "12.5%" in said and "계좌 1개" in said
        assert "지침 G03 단일종목 지침" in run_action("STP5300U01", ctx, {"name": "단일종목 지침"})   # 다음 순번
    tx = TxContext(conn, CAL, FEES, sample.last_day)
    res = run_tx("STP1310R02", tx, {"amount": 10_000_000, "side": "BUY", "basis": "현재가 지정가",
                                    "start": "보유 전체"})
    assert res.meta["limit"] == "12.5% (투자 지침)"
    res = run_tx("STP1310R02", tx, {"amount": 10_000_000, "side": "BUY", "basis": "현재가 지정가",
                                    "start": "보유 전체", "limit": 50})
    assert res.meta["limit"] == "50% (시험값)"
    with audit.acting_as("UI", "choi.cfo"):
        said = run_action("STP5300U03", ctx, {"account_id": DEFAULT_ACCOUNT, "reason": "단일종목으로 바뀜"})
    assert "G00 지침 없음" in said
    res = run_tx("STP1310R02", tx, {"amount": 10_000_000, "side": "BUY", "basis": "현재가 지정가",
                                    "start": "보유 전체"})
    assert res.meta["limit"] == "없음 (투자 지침)"
    with audit.acting_as("UI", "kim.trader"), pytest.raises(Exception, match="권한 관리 권한이 없어요"):
        run_action("STP5300U02", ctx, {"guide_id": "G01", "kind": "ORDER_VALUE", "limit_value": "1000000",
                                       "reason": "작성자"})


def test_users_add_and_change_limit_kinds_on_the_screen(conn, sample):
    ctx = ActionContext(conn, CAL, FEES, sample.last_day, DEFAULT_ACCOUNT)
    with audit.acting_as("UI", "choi.cfo"):
        with pytest.raises(Exception, match="사전에 없는 단어: 위원회"):
            run_action("STP5300U04", ctx, {"name": "위원회 종목 비중", "measure": "SYMBOL_WEIGHT"})
        run_action("STP4610U01", ctx, {"word": "위원회", "abbr": "RC", "english": "risk committee"})
        said = run_action("STP5300U04", ctx, {"name": "위원회 종목 비중",
                                              "measure": "SYMBOL_WEIGHT", "breach_value": "25",
                                              "breach_basis": "리스크위원회 상한"})
        assert "RC_SYMBOL_WEIGHT" in said and "위반 기준 25%" in said
        said = run_action("STP5300U02", ctx, {"guide_id": "G02", "kind": "RC_SYMBOL_WEIGHT", "limit_value": "20",
                                              "reason": "위원회 상한에서 5%p 아래"})
        assert "위반 기준까지 5%p" in said
        with pytest.raises(Exception, match="위반 기준이 지침에 넣어 둔 한도보다 낮아요"):
            run_action("STP5300U05", ctx, {"kind_code": "RC_SYMBOL_WEIGHT", "name": "위원회 종목 비중", "breach_value": "15",
                                           "breach_basis": "리스크위원회 상한", "in_use": "사용", "sort_order": 9,
                                           "description": ""})
        said = run_action("STP5300U05", ctx, {"kind_code": "RC_SYMBOL_WEIGHT", "name": "위원회 종목 비중",
                                              "breach_value": "25", "breach_basis": "리스크위원회 상한",
                                              "in_use": "사용 안 함", "sort_order": 9, "description": ""})
        assert "사용 안 함" in said
    tx = TxContext(conn, CAL, FEES, sample.last_day)
    assert "RC_SYMBOL_WEIGHT" not in {r["kind"] for r in rows(run_tx("STP5300R02", tx, {"guide_id": "G02"}))}
    assert {r["kind_code"]: r["in_use"] for r in rows(run_tx("STP5300R07", tx, {}))}["RC_SYMBOL_WEIGHT"] == "사용 안 함"
    with audit.acting_as("UI", "kim.trader"), pytest.raises(Exception, match="권한 관리 권한이 없어요"):
        run_action("STP5300U04", ctx, {"name": "주문 금액 상한", "measure": "ORDER_VALUE"})
