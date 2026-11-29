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
        return build_sample(c, CAL, FEES, days=8, seed=5)


@pytest.fixture
def conn(sample):
    with psycopg.connect(URL, autocommit=True) as c:
        yield c


def rows(res) -> list[dict]:
    return res.datasets["main"].records()


def test_the_screen_shows_each_limit_with_what_is_used_today(conn, sample):
    ctx = TxContext(conn, CAL, FEES, sample.last_day)
    with audit.acting_as("UI", "choi.cfo"):
        res = run_tx("STP5300R01", ctx, {})
    got = {r["kind"]: r for r in rows(res)}
    assert list(got) == list(limits.KINDS)
    assert got["SYMBOL_WEIGHT"]["limit_text"] == "30%" and got["SYMBOL_WEIGHT"]["used_text"].endswith("%")
    assert got["DAILY_BUY"]["limit_text"] == "50,000,000원" and got["DAILY_BUY"]["state"] in ("여유", "한도 근접")
    assert got["TOTAL_STOCK"]["reason"].startswith("샘플: 자금 대체") and got["TOTAL_STOCK"]["usage"] is not None
    assert got["ORDER_VALUE"]["state"] == "한도 없음" and got["ORDER_VALUE"]["reason"] == "기본값 (지침 없음)"
    assert res.meta["limit_lock"] == ""                                     # 권한 관리자
    with audit.acting_as("UI", "kim.trader"):
        assert "권한 관리 권한이 없어요" in run_tx("STP5300R01", ctx, {}).meta["limit_lock"]
    hist = rows(run_tx("STP5300R02", ctx, {"kind": "TOTAL_STOCK"}))
    assert [h["state"] for h in hist] == ["적용 중", "지난 행"] and hist[0]["limit_text"] == got["TOTAL_STOCK"]["limit_text"]


def test_the_button_adds_a_row_and_the_basket_reads_it(conn, sample):
    ctx = ActionContext(conn, CAL, FEES, sample.last_day, DEFAULT_ACCOUNT)
    with audit.acting_as("UI", "choi.cfo"):
        said = run_action("STP5300U01", ctx, {"kind": "SYMBOL_WEIGHT", "limit_value": "12.5", "reason": "지침 개정"})
    assert "12.5%" in said
    tx = TxContext(conn, CAL, FEES, sample.last_day)
    res = run_tx("STP1310R02", tx, {"amount": 10_000_000, "side": "BUY", "basis": "현재가 지정가",
                                    "start": "보유 전체"})
    assert res.meta["limit"] == "12.5% (투자 지침)"
    res = run_tx("STP1310R02", tx, {"amount": 10_000_000, "side": "BUY", "basis": "현재가 지정가",
                                    "start": "보유 전체", "limit": 50})
    assert res.meta["limit"] == "50% (시험값)"
    with audit.acting_as("UI", "kim.trader"), pytest.raises(Exception, match="권한 관리 권한이 없어요"):
        run_action("STP5300U01", ctx, {"kind": "ORDER_VALUE", "limit_value": "1000000", "reason": "작성자"})
