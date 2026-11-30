"""투자 지침 화면 (STP-5300, R-107): 오늘의 한도와 지금 사용, 종류별 이력, 권한 관리자만 바꾸는 버튼."""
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
    assert list(lim) == list(limits.KINDS) and lim["OWNERSHIP"]["scope"] == "외부" and lim["TOTAL_STOCK"]["limit_text"] == "한도 없음"
    assert lim["OWNERSHIP"]["basis"].startswith("법인 전체 보유")                   # 계산 설명은 공통코드 설명
    from ministp import codes
    codes.rename(conn, "LIMIT_KIND", "OWNERSHIP", "시총 대비 보유", "법인 보유 ÷ 상장주식수")
    lim = {r["kind"]: r for r in rows(run_tx("STP5300R02", ctx, {"guide_id": "G02"}))}
    assert (lim["OWNERSHIP"]["kind_name"], lim["OWNERSHIP"]["basis"]) == ("시총 대비 보유", "법인 보유 ÷ 상장주식수")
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
    assert got["FLAGGED_BUY"]["limit_text"] == "켬"
    single = TxContext(conn, CAL, FEES, sample.last_day, "A0003")
    res = run_tx("STP5300R06", single, {})
    assert res.meta["guide"].startswith("G00 지침 없음") and {r["state"] for r in rows(res)} == {"지침 없음"}


def test_the_buttons_add_rows_and_the_basket_reads_them(conn, sample):
    ctx = ActionContext(conn, CAL, FEES, sample.last_day, DEFAULT_ACCOUNT)
    with audit.acting_as("UI", "choi.cfo"):
        said = run_action("STP5300U02", ctx, {"guide_id": "G01", "kind": "SYMBOL_WEIGHT", "limit_value": "12.5",
                                              "reason": "지침 개정"})
        assert "12.5%" in said and "계좌 1개" in said
        assert "G03" in run_action("STP5300U01", ctx, {"guide_id": "G03", "name": "단일종목 지침"})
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
