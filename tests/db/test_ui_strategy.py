"""전략 운용 화면 (STP-8100 전략, STP-8300 오늘의 신호; R-128).

버튼은 CLI `strategy`와 같은 함수를 불러요. 버전은 쓴 사람이 아닌 승인권자가 승인하고, 승인된 버전의 신호만
바스켓 결재 요청으로 올라가며 그 근거(버전, 명세 해시, 신호일, 입력값)가 전략 주문에 남아요.
"""
import datetime as dt
import json
import os
import re

import pytest

from ministp import approval, audit
from ministp import strategy_ops as so
from ministp.sample import build_sample
from ministp.store import DEFAULT_ACCOUNT
from ministp.ui import app as ui_app
from ministp.ui.definitions import load_screens
from ministp.ui.transactions import TxContext, run_tx

psycopg = pytest.importorskip("psycopg")
pytest.importorskip("fastapi")
pytest.importorskip("httpx")
from fastapi.testclient import TestClient  # noqa: E402

from db.test_ops import CAL, FEES  # noqa: E402

URL = os.environ.get("MINISTP_TEST_DATABASE_URL")
pytestmark = [pytest.mark.db, pytest.mark.skipif(not URL, reason="MINISTP_TEST_DATABASE_URL not set")]
ME = audit.os_user()


@pytest.fixture(scope="module")
def sample():
    with psycopg.connect(URL, autocommit=True) as c:
        return build_sample(c, CAL, FEES, days=8, seed=5)


@pytest.fixture
def conn(sample):
    with psycopg.connect(URL, autocommit=True) as c:
        yield c


@pytest.fixture
def ctx(conn, sample):
    with audit.acting_as("UI"):   # 샘플 화면 서버처럼 '지금'은 그날 장 마감 뒤
        yield TxContext(conn, CAL, FEES, sample.last_day, now=lambda: dt.datetime.combine(sample.last_day, ui_app.EVENING))


def wall_clock_at(monkeypatch, hour: int):
    """벽시계를 낮 시각으로 묶어요: 샘플 화면은 벽시계가 장중이어도 지난날의 장 마감 뒤를 봐야 해요."""
    class Midday(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return dt.datetime.combine(dt.date.today(), dt.time(hour, 0))
    shim = type(dt)("dt_shim")
    shim.__dict__.update({k: getattr(dt, k) for k in ("date", "time", "timedelta", "timezone")}, datetime=Midday)
    from ministp.ui import actions, transactions
    for mod in (ui_app, actions, transactions):
        monkeypatch.setattr(mod, "dt", shim)


def writer(sample) -> TestClient:
    client = TestClient(ui_app.create_app(URL, calendar=CAL, fees=FEES, today=sample.last_day,
                                          allowed_hosts=["testserver"], write_dsn=URL))
    data = json.loads(re.search(r'<script id="stpui-data" type="application/json">(.*?)</script>',
                                client.get("/screen/STP-8100").text, re.S).group(1))
    client.headers["X-STPUI-Token"] = data["token"]
    return client


def rows(res, name="main") -> list[dict]:
    return res.datasets[name].records()


def press(client, tx: str, **params):
    return client.post(f"/api/action/{tx}", json={"params": {k: str(v) for k, v in params.items()}})


def test_the_screens_are_in_the_menu_and_have_their_buttons():
    screens = load_screens()
    s81, s83 = screens["STP-8100"], screens["STP-8300"]
    assert [b.label for g in s81.grids for b in g.actions] == ["추가", "버전 추가", "AI 번역", "승인 요청", "승인", "반려",
                                                               "중지"]
    assert [b.label for g in s83.grids for b in g.actions] == ["결재 요청"]



def test_the_sample_has_a_running_strategy_and_one_waiting_for_the_pc_user(ctx):
    listed = {x["strategy_id"]: (x["state"], x["created_by"]) for x in rows(run_tx("STP8100R01", ctx, {}))}
    assert listed == {"T001": ("운용 중", "kim.trader"), "T002": ("승인 요청", "kim.trader"),
                      "T003": ("작성 중", "kim.trader"), "T004": ("블록 대기", "kim.trader"),
                      "T005": ("작성 중", "kim.trader")}   # T003·T005는 AI 초안(T005 페어 전환), T004는 블록 대기
    waiting = {x["strategy_id"]: x["waiting"] for x in rows(run_tx("STP8100R01", ctx, {}))}
    assert waiting["T004"] == "K001, K002, K003" and waiting["T003"] == ""
    assert [g["strategy_id"] for g in rows(run_tx("STP8300R01", ctx, {}))] == ["T001"]

def test_a_strategy_goes_from_a_version_to_a_requested_basket(sample, conn, ctx, monkeypatch):
    wall_clock_at(monkeypatch, 10)    # 12/21 시연 영상: 샘플 화면을 낮에 열면 장중으로 보고 결재 요청이 막혔어요
    client = writer(sample)
    state = approval.account_state(ctx.books, ctx.today)
    sym = sorted(state.prices)[0]

    r = press(client, "STP8100U01", name="화면 시험")
    assert r.status_code == 200, r.json()
    sid = re.search(r"T\d{3}", r.json()["message"]).group(0)
    listed = {x["strategy_id"]: x for x in rows(run_tx("STP8100R01", ctx, {}))}
    assert listed[sid]["name"] == "화면 시험"

    r = press(client, "STP8100U02", strategy_id=sid, source_text=f"{sym}을 비중 3%까지 담아 둔다",
              kind="MAX_WEIGHT", symbols=sym, cap="3", buffer_pp="0.5", band_pp="0.5", side="사고팖")
    assert r.status_code == 200, r.json()
    assert f"{sid} v1" in r.json()["message"]
    vers = rows(run_tx("STP8100R02", ctx, {"strategy_id": sid}))
    assert [(v["version"], v["state"]) for v in vers] == [(1, "작성 중")]
    rules = run_tx("STP8100R03", ctx, {"strategy_id": sid})
    assert any(x["value"] == "3%" for x in rows(rules)) and "…" in rules.meta["hash"]

    # 모르는 종류는 쓰지 않고 거부해요
    r = press(client, "STP8100U02", strategy_id=sid, source_text="x", kind="PAIR", symbols=sym)
    assert r.status_code == 400
    assert len(rows(run_tx("STP8100R02", ctx, {"strategy_id": sid}))) == 1

    assert press(client, "STP8100U03", strategy_id=sid).status_code == 200
    r = press(client, "STP8100U04", strategy_id=sid)                # 쓴 사람은 승인하지 못해요
    assert r.status_code == 400
    assert audit.rows(conn, limit=1, action="STRATEGY_APPROVE", outcome="REFUSED")[0].actor == ME
    monkeypatch.setattr(audit, "os_user", lambda: "choi.cfo")       # 다른 승인권자
    r = press(client, "STP8100U04", strategy_id=sid)
    assert r.status_code == 200 and "운용 중" in r.json()["message"], r.json()
    monkeypatch.setattr(audit, "os_user", lambda: ME)
    events = rows(run_tx("STP8100R04", ctx, {"strategy_id": sid}))
    assert {(e["action_name"], e["acted_by"]) for e in events} == {("승인 요청", ME), ("승인", "choi.cfo")}

    signals = {g["strategy_id"]: g for g in rows(run_tx("STP8300R01", ctx, {}))}
    mine = signals[sid]
    lines = rows(run_tx("STP8300R02", ctx, {"strategy_id": sid}))
    assert mine["state"] == "신호 있음" and mine["can_request"] is True, (mine, lines)
    assert lines[0]["symbol"] == sym and lines[0]["asset_type"]
    inputs = {x["item"]: x["value"] for x in rows(run_tx("STP8300R03", ctx, {"strategy_id": sid}))}
    assert inputs["신호일"] == str(ctx.today)

    before = len(approval.requests(conn, account_id=DEFAULT_ACCOUNT))
    r = press(client, "STP8300U01", strategy_id=sid)
    assert r.status_code == 200, r.json()
    made = approval.requests(conn, account_id=DEFAULT_ACCOUNT)
    assert len(made) == before + 1
    new = max(made, key=lambda x: x.key)
    assert (new.status, new.order_type, new.created_by) == ("PENDING", "BASKET", ME)
    assert new.key.trade_date == CAL.add_business_days(ctx.today, 1)   # 다음 영업일 시가
    sent = rows(run_tx("STP8300R04", ctx, {}))
    assert sent[0]["strategy_id"] == sid and sent[0]["request_key"] == f"{new.key.trade_date:%Y%m%d}-{new.key.request_no}"
    assert sent[0]["status"] == "결재 대기" and sent[0]["version_text"] == "v1"
    assert audit.rows(conn, limit=1, action="STRATEGY_ORDER")[0].detail["request"] == str(new.key)

    # 같은 신호일은 한 번만, 왼쪽 표는 요청함으로 바뀌어요
    r = press(client, "STP8300U01", strategy_id=sid)
    assert r.status_code == 400 and "이미 결재 요청했어요" in r.json()["error"]
    assert {g["strategy_id"]: g for g in rows(run_tx("STP8300R01", ctx, {}))}[sid]["state"] == "요청함"

    r = press(client, "STP8100U06", strategy_id=sid)                # 중지는 사유가 있어야
    assert r.status_code == 400
    r = press(client, "STP8100U06", strategy_id=sid, reason="화면 시험 끝")
    assert r.status_code == 200 and "중지" in r.json()["message"]
    assert sid not in {g["strategy_id"] for g in rows(run_tx("STP8300R01", ctx, {}))}


def test_the_sample_screens_live_after_that_day_s_close_whatever_the_wall_clock(sample, monkeypatch):
    """샘플 DB는 지난날에 살아요: 벽시계가 장중(10시)이어도 주문일 기본값은 다음 영업일, 신호는 장중이 아니에요."""
    wall_clock_at(monkeypatch, 10)
    client = writer(sample)
    data = json.loads(re.search(r'<script id="stpui-data" type="application/json">(.*?)</script>',
                                client.get("/screen/STP-8300").text, re.S).group(1))
    assert data["today"] == str(sample.last_day)
    assert data["order_day"] == str(CAL.add_business_days(sample.last_day, 1))
    r = client.post("/api/tx/STP8300R01", json={"params": {}})
    assert r.status_code == 200, r.text
    assert not r.json()["meta"]["verdict"].startswith("장중")
