"""분개 모형·계정과목 화면 (STP-4500 두 탭, R-153): 추가·수정·삭제 버튼과 조회."""
import os

import pytest

from ministp import audit
from ministp.sample import build_sample
from ministp.ui.actions import ActionContext, ActionError, run_action
from ministp.ui.transactions import TxContext, run_tx

psycopg = pytest.importorskip("psycopg")

from db.test_ops import CAL, FEES  # noqa: E402

URL = os.environ.get("MINISTP_TEST_DATABASE_URL")
pytestmark = [pytest.mark.db, pytest.mark.skipif(not URL, reason="MINISTP_TEST_DATABASE_URL not set")]


@pytest.fixture(scope="module")
def sample():
    with psycopg.connect(URL, autocommit=True) as c:
        return build_sample(c, CAL, FEES, days=6, seed=5, accounts=1)


@pytest.fixture
def conn(sample):
    with psycopg.connect(URL, autocommit=True) as c:
        yield c


def rows(res, name="main") -> list[dict]:
    return res.datasets[name].records()


def test_buttons_add_a_sub_account_a_user_template_and_move_a_line(conn, sample):
    day = sample.last_day
    ctx, tx = ActionContext(conn, CAL, FEES, day), TxContext(conn, CAL, FEES, day)
    with audit.acting_as("UI", "choi.cfo"), conn.transaction(force_rollback=True):
        said = run_action("STP4500U05", ctx, {"parent_code": "1100", "name": "FVPL 금융자산(ETF)"})
        assert "1101" in said
        chart = rows(run_tx("STP4500R04", tx, {}))
        sub = next(r for r in chart if r["code"] == "1101")
        assert (sub["origin"], sub["parent_code"], sub["side_name"], sub["in_use"]) == ("세목", "1100", "차변", "사용")
        assert next(r for r in chart if r["code"] == "1100")["origin"] == "기본"

        said = run_action("STP4500U01", ctx, {"base_code": "JT-2101", "name": "ETF 매수 체결", "asset_type": "ETF",
                                              "market": "전체", "reason": "ETF 따로"})
        assert "JT-2151" in said                                                 # 바탕과 앞 두 자리가 같고 51부터
        ts = rows(run_tx("STP4500R01", tx, {}))
        codes = [t["code"] for t in ts]
        assert codes == sorted(codes)                                            # 코드 순서: 성격 → 보유 목적 → 순번
        ju = ts[codes.index("JT-2151")]
        assert (ju["origin"], ju["asset_name"], ju["state"], ju["base_code"], ju["category"]) == (
            "사용자", "ETF", "사용", "JT-2101", "체결")

        lines = rows(run_tx("STP4500R02", tx, {"code": "JT-2151"}))
        first = lines[0]
        assert (first["d_code"], first["d_seq"]) == ("1100", 1)
        said = run_action("STP4500U04", ctx, {"code": "JT-2151", "side": "차변", "d_seq": first["d_seq"],
                                              "c_seq": first["c_seq"], "account_code": "1101", "reason": "ETF 세목"})
        assert "1101" in said
        lines = rows(run_tx("STP4500R02", tx, {"code": "JT-2151"}))
        assert (lines[0]["d_code"], lines[0]["d_name"], lines[0]["d_base"]) == ("1101", "FVPL 금융자산(ETF)",
                                                                              "원장 1100 FVPL 금융자산")
        with pytest.raises(ActionError, match=r"기본 계정\(2010\)이나 그 세목만"):
            run_action("STP4500U04", ctx, {"code": "JT-2151", "side": "대변", "d_seq": 1, "c_seq": first["c_seq"],
                                           "account_code": "1101", "reason": "틀린 줄"})
        assert next(r for r in rows(run_tx("STP4500R04", tx, {})) if r["code"] == "1101")["used_lines"] == 1
        uses = rows(run_tx("STP4500R06", tx, {"code": "1101"}))
        assert [(u["template"], u["side"], u["base"]) for u in uses] == [("JT-2151", "차변", "1100")]
        hist = rows(run_tx("STP4500R03", tx, {"code": "JT-2151"}))
        assert [h["state"] for h in hist] == ["적용 중", "지난 버전"] and hist[0]["moved"] == "차 1100→1101"
        # 이력을 두 번 누르면 위 분개 모형을 그 버전으로 (12/12 사용자)
        old = run_tx("STP4500R02", tx, {"code": "JT-2151", "version": hist[1]["id"]})
        assert rows(old)[0]["d_code"] == "1100" and old.meta["version"].startswith("지난 버전")
        now = run_tx("STP4500R02", tx, {"code": "JT-2151", "version": hist[0]["id"]})
        assert rows(now)[0]["d_code"] == "1101" and now.meta["version"] == "적용 중"
        assert run_tx("STP4500R02", tx, {"code": "JT-2151"}).meta["version"] == "적용 중"

        with pytest.raises(ActionError, match="JT-2151의 줄이 써요"):
            run_action("STP4500U07", ctx, {"code": "1101", "reason": "끄기"})
        assert "쓰지 않아요" in run_action("STP4500U03", ctx, {"code": "JT-2151", "reason": "안 씀"})
        assert "사용 안 함" in run_action("STP4500U07", ctx, {"code": "1101", "reason": "끄기"})
        assert "이름" in run_action("STP4500U06", ctx, {"code": "1010", "name": "증권사 예치금", "reason": "법인 용어"})
        assert [h["name"] for h in rows(run_tx("STP4500R05", tx, {"code": "1010"}))] == ["증권사 예치금"]
        assert "JT-2101" in run_action("STP4500U02", ctx, {"code": "JT-2101", "name": "주식 매수 체결", "asset_type": "전체",
                                                         "market": "전체", "reason": "법인 용어"})
        assert next(r for r in rows(run_tx("STP4500R01", tx, {})) if r["code"] == "JT-2101")["event_name"] == "주식 매수 체결"
    with audit.acting_as("UI", "kim.trader"), pytest.raises(ActionError, match="권한"):
        run_action("STP4500U05", ctx, {"parent_code": "1100", "name": "x"})
