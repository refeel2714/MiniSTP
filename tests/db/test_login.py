"""화면 로그인 (R-156, 12/12 사용자): 아이디·비밀번호, 5번 틀리면 잠김, 권한 관리자가 정한 비밀번호는 첫 로그인 때
본인이 바꿔요. 비밀번호는 scrypt 해시로만 두고(수정·삭제 금지, 새 행이 지금 값), 감사 로그·로그인 기록에 남기지 않아요.

로그인은 비밀번호가 하나라도 생기면 켜져요. 그 전 화면 서버는 지금처럼 띄운 PC 사용자가 사용자예요.
CLI는 로그인을 보지 않아요(PC 사용자)."""
import datetime as dt
import os
import re

import pytest

from ministp import __main__ as cli
from ministp import approval, audit, login
from ministp import screen_rights as sr
from ministp.sample import SAMPLE_PASSWORD, build_sample
from ministp.ui import app as ui_app

psycopg = pytest.importorskip("psycopg")
pytest.importorskip("fastapi")
pytest.importorskip("httpx")
from fastapi.testclient import TestClient  # noqa: E402

from db.test_ops import CAL, FEES  # noqa: E402
from db.test_screen_rights import login_as, page, sample_client  # noqa: E402

URL = os.environ.get("MINISTP_TEST_DATABASE_URL")
pytestmark = [pytest.mark.db, pytest.mark.skipif(not URL, reason="MINISTP_TEST_DATABASE_URL not set")]
ME = audit.os_user()


def test_passwords_are_kept_as_salted_hashes_and_the_policy_is_short():
    h = login.hash_password("ledger2026")
    assert h.startswith("scrypt$") and "ledger2026" not in h and h != login.hash_password("ledger2026")
    assert login.verify_password("ledger2026", h) and not login.verify_password("ledger2027", h)
    assert not login.verify_password("ledger2026", "plain") and not login.verify_password("ledger2026", "scrypt$1$2")
    assert login.policy_problem("kim.trader", "short1") and "8자" in login.policy_problem("kim.trader", "short1")
    assert "영문" in login.policy_problem("kim.trader", "onlyletters")
    assert "공백" in login.policy_problem("kim.trader", "with space 1")
    assert "아이디" in login.policy_problem("kim.trader", "kim.trader99")
    assert login.policy_problem("kim.trader", "Tradger2026") is None


# ---- 비밀번호가 없는 DB: 첫 비밀번호와 자동 켜짐 -------------------------------------------------------------------
# (샘플 DB 시험보다 먼저 와요: 이 시험은 DB를 새로 만들고, 아래 샘플 픽스처는 처음 쓸 때 만들어요)

@pytest.fixture
def fresh():
    with psycopg.connect(URL, autocommit=True) as c:
        c.execute("drop schema if exists public cascade; create schema public")
        from ministp.store import PostgresLedgerStore
        PostgresLedgerStore(c).init_schema()
        since = dt.date(2026, 1, 1)
        with audit.acting_as("CLI", ME):
            approval.add_user(c, ME, "운영자", since)
            approval.grant(c, ME, "RIGHTS_ADMIN", since)
            approval.add_user(c, "kim.trader", "김운용", since)
        yield c


def test_the_first_password_is_your_own_and_it_turns_login_on(fresh, capsys, monkeypatch):
    today = dt.date(2026, 12, 14)
    assert not login.enabled(fresh)
    with audit.acting_as("CLI", ME):
        with pytest.raises(login.LoginError, match="첫 비밀번호는 본인"):     # 남의 것부터 정하면 나는 못 들어와요
            login.set_password(fresh, "kim.trader", "Tradger2026", today)
    assert not login.enabled(fresh)
    client = TestClient(ui_app.create_app(URL, calendar=CAL, fees=FEES, today=today, env="paper",
                                          allowed_hosts=["testserver"], write_dsn=URL, login=None))
    assert page(client)["user"] == {**page(client)["user"], "id": ME, "login": False}    # 아직 PC 사용자 그대로

    typed = iter(["Tradger2026", "Tradger2026"])
    monkeypatch.setattr("getpass.getpass", lambda prompt="": next(typed))
    env = {"MINISTP_DATABASE_URL": URL}
    assert cli.run(["user", "password", ME, "--reason", "첫 관리자"], environ=env) == 0
    out = capsys.readouterr().out
    assert "이제 화면(ui)이 로그인을 요구해요" in out and "첫 로그인 때 바꿔야" not in out
    assert login.enabled(fresh) and not login.status(fresh, ME).must_change

    client = TestClient(ui_app.create_app(URL, calendar=CAL, fees=FEES, today=today, env="paper",
                                          allowed_hosts=["testserver"], write_dsn=URL, login=None))
    assert client.get("/", follow_redirects=False).headers["location"].startswith("/login")
    r = login_as(client, ME, "Tradger2026")
    assert r.status_code == 303 and page(client)["user"]["id"] == ME and page(client)["user"]["login"] is True

    typed = iter(["Kimtrader1", "Kimtrader2"])
    assert cli.run(["user", "password", "kim.trader"], environ=env) == 1
    assert "서로 달라요" in capsys.readouterr().out
    typed = iter(["Kimtrader1", "Kimtrader1"])
    assert cli.run(["user", "password", "kim.trader"], environ=env) == 0
    assert "첫 로그인 때 바꿔야 해요" in capsys.readouterr().out and login.status(fresh, "kim.trader").must_change
    rows = fresh.execute("select action, outcome, target, detail::text from audit_log "
                         "where action = 'USER_PASSWORD' order by id").fetchall()
    assert [(a, o, t) for a, o, t, _ in rows] == [("USER_PASSWORD", "DONE", ME), ("USER_PASSWORD", "DONE", "kim.trader")]
    assert not any("Tradger2026" in str(r) or "Kimtrader1" in str(r) for r in rows)


# ---- 샘플 DB: 사용자 다섯 모두 sample1234 ------------------------------------------------------------------------------

@pytest.fixture(scope="module")
def sample():
    with psycopg.connect(URL, autocommit=True) as c:
        return build_sample(c, CAL, FEES, days=8, seed=7)


@pytest.fixture
def conn(sample):
    with psycopg.connect(URL, autocommit=True) as c:
        yield c


def server(sample) -> TestClient:
    return TestClient(ui_app.create_app(URL, calendar=CAL, fees=FEES, today=sample.last_day, env="sample",
                                        allowed_hosts=["testserver"], write_dsn=URL, login=True))


def test_without_a_session_pages_go_to_login_and_the_api_says_so(sample):
    client = server(sample)
    r = client.get("/screen/STP-1210", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login?next=/screen/STP-1210"
    r = client.post("/api/tx/STP1210R01", json={"params": {}})
    assert r.status_code == 401 and r.json()["login"] is True
    assert client.get("/static/stpui.css").status_code == 200        # 로그인 화면이 쓰는 파일은 열려 있어요
    form = client.get("/login").text
    assert "Tradger" in form and "체결이 곧 전표다" in form
    assert all(u in form for u in ("choi.cfo", "kim.trader", "lee.fin", "park.audit"))   # 샘플만: 빠른 로그인
    client.cookies.set(ui_app.SESSION_COOKIE, "made-up")
    assert client.get("/", follow_redirects=False).status_code == 303


def test_a_foreign_next_or_a_missing_token_is_refused(sample):
    client = server(sample)
    form = client.get("/login").text
    tok = re.search(r'name="token" value="([^"]+)"', form).group(1)
    r = client.post("/login", data={"token": tok, "next": "https://evil.example/", "user_id": "kim.trader",
                                    "password": SAMPLE_PASSWORD}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    other = server(sample)
    r = other.post("/login", data={"token": "x", "next": "/", "user_id": "kim.trader", "password": SAMPLE_PASSWORD},
                   follow_redirects=False)
    assert r.status_code == 403


def test_five_wrong_passwords_lock_and_an_admin_unlocks(sample, conn):
    client = server(sample)
    for n in range(1, login.MAX_FAILURES + 1):
        r = login_as(client, "park.audit", "wrong-pass1")
        assert r.status_code == 401 and login.WRONG in r.text
    assert "남았" not in r.text and "잠겼어요" in r.text
    st = login.status(conn, "park.audit")
    assert st.locked and st.label == "잠김" and st.failures == login.MAX_FAILURES
    r = login_as(client, "park.audit")                                # 맞는 비밀번호도 잠긴 동안은 안 돼요
    assert r.status_code == 401 and "잠겼어요" in r.text
    r = login_as(client, "nobody", "wrong-pass1")                     # 없는 아이디도 같은 말
    assert r.status_code == 401 and login.WRONG in r.text

    admin = sample_client(sample, "choi.cfo")
    ds = next(d for d in admin.post("/api/tx/STP5200R01", json={"params": {}}).json()["datasets"].values()
              if "login" in d["columns"])
    users = {r["user_id"]: r for r in (dict(zip(ds["columns"], row)) for row in ds["rows"])}
    assert users["park.audit"]["login"] == "잠김" and users["kim.trader"]["login"] == "사용"
    trader = sample_client(sample, "kim.trader")
    r = trader.post("/api/action/STP5200U13", json={"params": {"user_id": "park.audit"}})
    assert r.status_code == 400 and "권한이 없어요" in r.json()["error"]   # 운용역은 5200 권한이 없어요
    r = admin.post("/api/action/STP5200U13", json={"params": {"user_id": "park.audit", "reason": "본인 확인"}})
    assert r.status_code == 200, r.json()
    assert not login.status(conn, "park.audit").locked
    r = admin.post("/api/action/STP5200U13", json={"params": {"user_id": "park.audit"}})
    assert r.status_code == 400 and "잠겨 있지 않아요" in r.json()["error"]
    assert login_as(server(sample), "park.audit").status_code == 303
    kinds = [k for (k,) in conn.execute("select kind from login_events where user_id = 'park.audit' order by row_id")]
    assert kinds[-7:] == ["LOGIN_FAIL"] * 6 + ["UNLOCK"] or kinds[-8:-1] == ["LOGIN_FAIL"] * 6 + ["UNLOCK"]
    assert kinds[-1] == "LOGIN_OK"


def test_an_admin_set_password_is_changed_at_first_login(sample, conn):
    admin = sample_client(sample, "choi.cfo")
    r = admin.post("/api/action/STP5200U12", json={"params": {"user_id": "lee.fin", "password": "short1"}})
    assert r.status_code == 400 and "8자" in r.json()["error"]
    r = admin.post("/api/action/STP5200U12", json={"params": {"user_id": "lee.fin", "password": "Temporary77",
                                                              "reason": "분실"}})
    assert r.status_code == 200 and "첫 로그인 때 본인이 바꿔요" in r.json()["message"]
    assert login.status(conn, "lee.fin").must_change
    logged = conn.execute("select action, outcome, detail::text from audit_log where action = 'USER_PASSWORD' "
                          "order by id desc limit 2").fetchall()
    assert [o for _, o, _ in logged] == ["DONE", "REFUSED"] and "(가림)" in logged[1][2]
    assert not any("short1" in d or "Temporary77" in d for _, _, d in logged)

    client = server(sample)
    assert login_as(client, "lee.fin", SAMPLE_PASSWORD).status_code == 401      # 옛 비밀번호는 끝
    r = login_as(client, "lee.fin", "Temporary77")
    assert r.status_code == 303 and r.headers["location"] == "/password"
    assert client.get("/screen/STP-3200", follow_redirects=False).headers["location"] == "/password"
    assert client.post("/api/tx/STP3200R01", json={"params": {}}).status_code == 403
    form = client.get("/password").text
    tok = re.search(r'name="token" value="([^"]+)"', form).group(1)

    def change(current, new, confirm=None):
        return client.post("/password", data={"token": tok, "current": current, "new": new,
                                              "confirm": confirm or new}, follow_redirects=False)
    assert "맞지 않아요" in change("Wrong12345", "Ledger2026").text
    assert "서로 달라요" in change("Temporary77", "Ledger2026", "Ledger2027").text
    assert "같아요" in change("Temporary77", "Temporary77").text
    r = change("Temporary77", "Ledger2026")
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert not login.status(conn, "lee.fin").must_change
    assert client.get("/screen/STP-3200").status_code == 200
    with audit.acting_as("CLI", ME):                                    # 다른 시험을 위해 샘플 비밀번호로
        login.set_password(conn, "lee.fin", SAMPLE_PASSWORD, sample.last_day, must_change=False, reason="시험 끝")


def test_logging_out_ends_the_session(sample, conn):
    client = sample_client(sample, "kim.trader")
    assert page(client)["user"]["id"] == "kim.trader"
    r = client.post("/logout")
    assert r.status_code == 200 and r.json() == {"ok": True, "to": "/login"}
    assert client.get("/", follow_redirects=False).headers["location"].startswith("/login")
    last = conn.execute("select kind from login_events where user_id = 'kim.trader' order by row_id desc limit 1")
    assert last.fetchone()[0] == "LOGOUT"
    client = sample_client(sample, "kim.trader")                     # 첫 비밀번호 카드의 '다른 아이디로 들어가기'(폼)
    assert client.post("/logout", data={"token": "x"}).status_code == 403      # 다른 사이트의 폼은 거부
    r = client.post("/logout", data={"token": page(client)["token"]}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert client.get("/", follow_redirects=False).headers["location"].startswith("/login")


def test_a_retired_user_cannot_get_a_password(sample, conn):
    day = sample.last_day
    with audit.acting_as("CLI", ME):
        sr.set_profile(conn, "park.audit", day, status="RETIRED", reason="시험: 퇴사")
        try:
            with pytest.raises(login.LoginError, match="사용 중인 사용자만"):
                login.set_password(conn, "park.audit", "Retired2026", day)
        finally:
            sr.set_profile(conn, "park.audit", day, status="ACTIVE", reason="시험: 복귀")


def test_the_login_tables_keep_their_history(conn, sample):
    for sql in ("update app_user_credentials set must_change = true", "delete from login_events"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match="append-only"):
            conn.execute(sql)
