"""사용자 마스터와 화면 권한 (R-155, ERD v2.48, 12/12 사용자): 권한 그룹 × 대표 화면(권한 없음·조회·조회·처리),
사용자 그룹 배정, 사용자 상태(사용·정지·퇴사). 결재 권한(R-99)은 따로 두고, 처리 버튼은 두 층을 다 봐요.

샘플 DB에는 권한 그룹 넷(관리자·운용역·재무·회계·조회 전용)이 있어 화면 권한 검사가 켜져 있어요. 샘플 사용자는 모두
비밀번호가 있어(R-156) 로그인해서 사용자별로 권한을 시험해 봐요."""
import json
import os
import re

import pytest

from ministp import approval, audit
from ministp import screen_rights as sr
from ministp.sample import SAMPLE_PASSWORD, build_sample
from ministp.ui import app as ui_app
from ministp.ui.definitions import (SHARED_WRITE_TX, load_lookups, load_menu, load_screens, representative_screens,
                                    tx_screens)
from ministp.ui.actions import ACTIONS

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
        return build_sample(c, CAL, FEES, days=8, seed=7)


@pytest.fixture
def conn(sample):
    with psycopg.connect(URL, autocommit=True) as c:
        yield c


def page(client, path="/") -> dict:
    return json.loads(re.search(r'<script id="stpui-data" type="application/json">(.*?)</script>',
                                client.get(path).text, re.S).group(1))


def login_as(client, uid, password=SAMPLE_PASSWORD):
    """로그인 화면의 폼으로 들어가요 (R-156). 돌려주는 값: 로그인 POST의 응답(따라가지 않음)."""
    form = client.get("/login").text
    tok = re.search(r'name="token" value="([^"]+)"', form).group(1)
    return client.post("/login", data={"token": tok, "next": "/", "user_id": uid, "password": password},
                       follow_redirects=False)


def sample_client(sample, uid=ME) -> TestClient:
    """샘플 DB 화면 서버에 그 사용자로 로그인한 브라우저."""
    client = TestClient(ui_app.create_app(URL, calendar=CAL, fees=FEES, today=sample.last_day, env="sample",
                                          allowed_hosts=["testserver"], write_dsn=URL, login=True))
    r = login_as(client, uid)
    assert r.status_code == 303 and r.headers["location"] == "/", r.text[:300]
    client.headers["X-STPUI-Token"] = page(client)["token"]
    return client


def screens_in(data) -> set[str]:
    return {s["id"] for a in data["tree"] for g in a["groups"] for s in g["screens"]}


def test_every_button_and_list_belongs_to_a_screen():
    """화면 권한은 트랜잭션을 쓰는 화면으로 검사해요. 어느 화면에도 없는 처리 버튼은 없어야 해요."""
    owners = tx_screens(load_screens(), load_lookups())
    assert set(ACTIONS) - SHARED_WRITE_TX <= set(owners.writes)
    assert not SHARED_WRITE_TX & set(owners.writes)          # 간편 AI(R-165)는 화면이 아니라 모든 화면 옆 창의 버튼
    listed = representative_screens(load_menu(), load_screens())
    assert all(sr.SCREEN_RE.match(s["id"]) for s in listed) and sr.MANAGE_SCREEN in {s["id"] for s in listed}


def test_the_sample_turns_screen_rights_on_with_four_groups(conn, sample):
    assert sr.enforced(conn)
    assert [(r.role_id, r.name) for r in sr.roles(conn)] == [("P01", "관리자"), ("P02", "운용역"), ("P03", "재무·회계"),
                                                            ("P04", "조회 전용")]
    kim = sr.access_of(conn, "kim.trader", sample.last_day)
    assert kim.roles == (("P02", "운용역"),) and not kim.admin
    assert (kim.level("STP-1210"), kim.level("STP-3200"), kim.level("STP-5200"), kim.level("STP-9100")) == \
        ("WRITE", "READ", "NONE", "WRITE")
    assert kim.level("STP-5101") == kim.level("STP-5100") == "READ"            # 딸린 화면은 대표 화면을 따라요
    audit_ = sr.access_of(conn, "park.audit", sample.last_day)
    assert audit_.level("STP-1210") == "READ" and audit_.level("STP-5200") == "NONE"
    assert approval.rights_of(conn, "park.audit", None, sample.last_day) == {}  # 결재 권한은 따로: 없음
    me = sr.access_of(conn, ME, sample.last_day)
    assert me.admin and me.level("STP-5200") == "WRITE"


def test_a_user_sees_only_their_screens_and_buttons_lock_on_read_only(sample):
    client = sample_client(sample, "kim.trader")
    data = page(client, "/screen/STP-1210")
    assert data["user"]["id"] == "kim.trader" and data["user"]["roles"] == ["P02 운용역"]
    seen = screens_in(data)
    assert "STP-1210" in seen and "STP-5200" not in seen and "STP-9400" not in seen
    assert "STP-5200" not in {m["id"] for m in data["menu"]}
    assert data["writable"] is True and data["ro_why"] == ""
    ro = page(client, "/screen/STP-3200")                                   # 원장은 조회만
    assert ro["writable"] is False and "처리 권한이 없어요" in ro["ro_why"]
    denied = client.get("/screen/STP-5200")
    assert "화면을 열 수 없어요" in denied.text and "stpui-data" not in denied.text
    r = client.post("/api/tx/STP5200R01", json={"params": {}})
    assert r.status_code == 403 and "STP-5200의 조회 권한이 없어요" in r.json()["error"]
    assert client.post("/api/tx/STP4400R01", json={"params": {}}).status_code == 200   # 찾기 팝업은 함께 써요


def test_the_server_refuses_a_button_without_write_and_audits_it(sample, conn):
    client = sample_client(sample, "kim.trader")
    r = client.post("/api/action/STP5200U06", json={"params": {"name": "몰래 만든 그룹"}})
    assert r.status_code == 400 and "처리 권한이 없어요" in r.json()["error"]
    row = conn.execute("select action, outcome, actor, message from audit_log order by id desc limit 1").fetchone()
    assert row[:3] == ("ROLE_ADD", "REFUSED", "kim.trader") and "처리 권한이 없어요" in row[3]
    assert "몰래 만든 그룹" not in [r.name for r in sr.roles(conn)]
    r = client.post("/api/action/STP9100U05", json={"params": {"question": "예수금 얼마야?", "screen": "STP-3200"}})
    assert r.status_code == 200 and r.json()["data"]["kind"] == "QUICK", r.json()   # 간편 AI는 조회만 되는 화면 옆에서도
    from ministp import ai_ops
    with audit.acting_as("UI", "kim.trader"):
        ai_ops.cancel(conn, sample.last_day, r.json()["data"]["job_no"], sample.last_day)


def test_groups_screens_and_members_change_from_the_screen(sample, conn):
    client = sample_client(sample, ME)
    r = client.post("/api/action/STP5200U06", json={"params": {"name": "결재 담당", "description": "결재만"}})
    assert r.status_code == 200, r.json()
    rid = [x.role_id for x in sr.roles(conn) if x.name == "결재 담당"][0]
    r = client.post("/api/action/STP5200U09", json={"params": {"role_id": rid, "screens": "STP-5100,STP-1200",
                                                                "access": "WRITE"}})
    assert r.status_code == 200 and "화면 2개" in r.json()["message"]
    r = client.post("/api/action/STP5200U09", json={"params": {"role_id": rid, "screens": "STP-5100,STP-1200",
                                                                "access": "WRITE"}})
    assert r.status_code == 400 and "이미 모두" in r.json()["error"]
    r = client.post("/api/action/STP5200U09", json={"params": {"role_id": rid, "screens": "STP-5101", "access": "READ"}})
    assert r.status_code == 400 and "대표 화면" in r.json()["error"]
    r = client.post("/api/action/STP5200U10", json={"params": {"role_id": rid, "add_users": "park.audit"}})
    assert r.status_code == 200, r.json()
    assert sr.access_of(conn, "park.audit", sample.last_day).level("STP-5100") == "WRITE"   # 조회 전용 + 결재 담당
    d = client.post("/api/tx/STP5200R03", json={"params": {"user_id": "park.audit"}}).json()["datasets"]["main"]
    shown = {x["screen_id"]: x for x in (dict(zip(d["columns"], row)) for row in d["rows"])}
    assert shown["STP-5100"]["access"] == "WRITE" and shown["STP-5100"]["why"] == f"{rid} 결재 담당"
    assert shown["STP-3200"]["why"] == "P04 조회 전용"
    r = client.post("/api/action/STP5200U11", json={"params": {"role_id": rid, "remove_users": "park.audit"}})
    assert r.status_code == 200, r.json()
    assert sr.access_of(conn, "park.audit", sample.last_day).level("STP-5100") == "READ"
    r = client.post("/api/action/STP5200U08", json={"params": {"role_id": rid, "reason": "시험 끝"}})
    assert r.status_code == 200 and not sr.get_role(conn, rid).in_use


def test_a_locked_user_loses_screens_and_approval_rights(sample, conn):
    day = sample.last_day
    with audit.acting_as("CLI", ME):
        with pytest.raises(sr.ScreenRightsError, match="자기 자신은"):
            sr.set_profile(conn, ME, day, status="LOCKED")
        with pytest.raises(sr.ScreenRightsError, match="사유"):
            sr.set_profile(conn, "lee.fin", day, status="RETIRED")
        sr.set_profile(conn, "lee.fin", day, status="LOCKED", reason="시험: 휴직")
    try:
        assert approval.rights_of(conn, "lee.fin", None, day) == {}
        acc = sr.access_of(conn, "lee.fin", day)
        assert acc.level("STP-3200") == "NONE" and "정지" in acc.blocked
        client = TestClient(ui_app.create_app(URL, calendar=CAL, fees=FEES, today=sample.last_day, env="sample",
                                              allowed_hosts=["testserver"], write_dsn=URL, login=True))
        r = login_as(client, "lee.fin")                     # 비밀번호가 맞아도 정지 사용자는 못 들어와요 (R-156)
        assert r.status_code == 401 and "정지 사용자라 로그인할 수 없어요" in r.text
        with audit.acting_as("CLI", "kim.trader"):          # 권한 관리자가 아니면 못 바꿔요
            with pytest.raises(sr.ScreenRightsError, match="권한 관리 권한이 없어요"):
                sr.set_profile(conn, "lee.fin", day, status="ACTIVE")
    finally:
        with audit.acting_as("CLI", ME):
            sr.set_profile(conn, "lee.fin", day, status="ACTIVE", reason="시험: 복귀")
    assert "ORDER_APPROVE" in approval.rights_of(conn, "lee.fin", None, day)


def test_an_admin_always_keeps_the_rights_screen(sample, conn):
    """잠김 방지: 모든 계좌의 권한 관리자는 그룹에서 빠져도 STP-5200을 써요 (다른 화면은 그룹대로)."""
    day = sample.last_day
    with audit.acting_as("CLI", ME):
        sr.assign(conn, "P01", ["choi.cfo"], day, revoke=True, reason="시험")
    try:
        choi = sr.access_of(conn, "choi.cfo", day)
        assert choi.roles == () and choi.level("STP-5200") == "WRITE" and choi.level("STP-1210") == "NONE"
        client = sample_client(sample, "choi.cfo")
        own = sr.ADMIN_ONLY & set(load_screens())                    # 시스템 관리자 고유 화면이 있으면 그것도
        assert screens_in(page(client)) == {"STP-0100", "STP-5200"} | own   # 화면 안내는 누구나 조회
    finally:
        with audit.acting_as("CLI", ME):
            sr.assign(conn, "P01", ["choi.cfo"], day, reason="시험: 되돌림")


def test_the_system_status_screen_is_the_system_admins_own(sample, conn):
    """시스템 관리자 고유 화면(ADMIN_ONLY, STP-0700 시스템 상태): 시스템 관리 권한(SYS_ADMIN)이 있는 사람만 열고 권한 그룹에는 주지
    않아요. 예전에 그룹에 준 행이 있어도 보지 않아요 (12/12 사용자 "시스템 관리자 고유권한으로")."""
    assert "STP-0700" in sr.ADMIN_ONLY
    day = sample.last_day
    with audit.acting_as("CLI", ME):
        with pytest.raises(sr.ScreenRightsError, match="시스템 관리자 고유 화면"):
            sr.set_screens(conn, "P04", ["STP-0700"], "READ", day)
    choi, park = sr.access_of(conn, "choi.cfo", day), sr.access_of(conn, "park.audit", day)
    assert choi.admin and choi.sysadmin and choi.level("STP-0700") == "WRITE" and choi.level("STP-0701") == "WRITE"
    assert sr.Access("x", True, choi.profile, True, {}).level("STP-0700") == "NONE"   # 권한 관리만으로는 못 열어요
    assert not park.admin and park.level("STP-0700") == "NONE" and park.level("STP-0100") == "READ"
    granted = sr.Access("old", True, park.profile, False, {"STP-0700": "WRITE"})   # 예전에 그룹에 준 행
    assert granted.level("STP-0700") == "NONE"
    assert sr.Access("old", False, None, False).level("STP-0700") == "WRITE"      # 그룹 배정 전에는 모든 화면이 열려요
    why = {sid: w for sid, _, w in sr.effective_screens(conn, "park.audit", ["STP-0700"])}
    assert why["STP-0700"] == sr.ADMIN_ONLY_WHY
    if "STP-0700" in load_screens():      # 시스템 상태 화면이 있으면 메뉴에도 관리자에게만
        assert "STP-0700" in screens_in(page(sample_client(sample, "choi.cfo")))
        assert "STP-0700" not in screens_in(page(sample_client(sample, "park.audit")))


def test_without_login_the_user_is_whoever_started_the_server(sample):
    """로그인을 요구하지 않는 서버(login=False)는 띄운 사람이 사용자예요. 세션 쿠키를 억지로 넣어도 바뀌지 않아요."""
    client = TestClient(ui_app.create_app(URL, calendar=CAL, fees=FEES, today=sample.last_day, env="paper",
                                          allowed_hosts=["testserver"], write_dsn=URL))
    data = page(client)
    assert data["user"]["id"] == ME and data["user"]["login"] is False
    client.cookies.set(ui_app.SESSION_COOKIE, "made-up")
    assert page(client)["user"]["id"] == ME
    assert client.get("/login", follow_redirects=False).headers["location"] == "/"


def test_the_tables_keep_their_history(conn, sample):
    for table, sql in (("user_roles", "update user_roles set granted = false"),
                       ("role_screens", "delete from role_screens"),
                       ("app_user_profiles", "update app_user_profiles set dept = 'x'")):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            with conn.transaction():
                conn.execute(sql)
