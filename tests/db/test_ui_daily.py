"""v1.110 화면에서 일 마감: STP-2400 '일 마감 실행'(daily)과 '장부 마감'(close).

마감대사는 저절로 돌지 않아요(장중 run은 15:30에 끝나며 daily를 안내만 해요). 화면 버튼은 명령 창과 같은 규칙
(`ops.daily_refusal`: 영업일만, 오지 않은 날 거부, 오늘은 15:40부터)과 같은 함수(`daily_close`, `close_books`)를 써요."""
import datetime as dt
import json
import os
import re

import psycopg
import pytest

from ministp import __main__ as cli
from ministp import valuation_prices
from ministp.ops import load_books
from ministp.sample import build_sample, practice_broker
from ministp.ui import app as ui_app

pytest.importorskip("fastapi")
pytest.importorskip("httpx")
from fastapi.testclient import TestClient  # noqa: E402

from db.test_ops import CAL, FEES  # noqa: E402
from db.test_screen_rights import login_as  # noqa: E402

URL = os.environ.get("MINISTP_TEST_DATABASE_URL")
pytestmark = [pytest.mark.db, pytest.mark.skipif(not URL, reason="MINISTP_TEST_DATABASE_URL not set")]
DAILY, CLOSE = "/api/action/STP2400U01", "/api/action/STP2400U02"


@pytest.fixture
def sample():
    with psycopg.connect(URL, autocommit=True) as c:
        return build_sample(c, CAL, FEES, days=6, seed=11)


@pytest.fixture
def conn(sample):
    with psycopg.connect(URL, autocommit=True) as c:
        yield c


def client(app) -> TestClient:
    c = TestClient(app)
    c.headers["X-STPUI-Token"] = json.loads(re.search(
        r'<script id="stpui-data" type="application/json">(.*?)</script>',
        c.get("/screen/STP-2400").text, re.S).group(1))["token"]
    return c


def screen(today, *, broker="practice", now=None) -> TestClient:
    if broker == "practice":
        broker = lambda books, day: practice_broker(books, FEES, day)  # noqa: E731
    return client(ui_app.create_app(URL, calendar=CAL, fees=FEES, today=today, allowed_hosts=["testserver"],
                                    write_dsn=URL, broker=broker, now=now))


def counts(conn) -> tuple:
    return (conn.execute("select count(*) from ledger_events").fetchone()[0],
            conn.execute("select count(*) from recon_results").fetchone()[0],
            conn.execute("select count(*) from day_closes").fetchone()[0])


def press(c: TestClient, url: str, day, **params):
    return c.post(url, json={"params": {"day": day.isoformat(), **params}})


def test_the_screen_runs_the_days_close_and_recon_like_the_daily_command(sample, conn):
    """샘플의 다음 영업일을 화면에서 돌려요: 결제·평가·기준가·대사·마감이 명령 창의 daily와 같은 함수로 돌고,
    감사 로그와 마감 점검 이력도 똑같이 남아요(누가: 화면)."""
    day = CAL.add_business_days(sample.last_day, 1)
    c = screen(day, now=lambda: dt.datetime.combine(day, dt.time(15, 45)))
    before = counts(conn)
    r = press(c, DAILY, day)
    assert r.status_code == 200, r.text
    said = r.json()["message"]
    assert f"{day} 일 마감" in said and "모두 일치" in said and f"장부를 {day}까지 마감했어요" in said
    led = load_books(conn, CAL, FEES).ledger
    assert led.closed_through == day and led.nav_history()[-1].date == day
    after = counts(conn)
    assert after[0] > before[0] and after[1] > before[1] and after[2] == before[2] + 1
    assert conn.execute("select channel, action, target from audit_log where action = 'DAILY' order by id desc limit 1"
                        ).fetchone() == ("UI", "DAILY", day.isoformat())
    assert conn.execute("select command from close_checks where check_date = %s order by check_id desc limit 1",
                        (day,)).fetchone() == ("daily",)

    again = press(c, DAILY, day)          # 다시 눌러도 돼요: 마감한 날은 대사만 다시 해요
    assert again.status_code == 200 and "이미 마감한 날이라 대사만 다시 실행했어요" in again.json()["message"]
    assert counts(conn)[0] == after[0] and counts(conn)[2] == after[2]
    refused = press(c, CLOSE, day)
    assert refused.status_code == 400 and "이미 마감한 날" in refused.json()["error"]


def test_the_screen_keeps_the_daily_rules_and_writes_nothing_when_it_refuses(sample, conn):
    """#188(v1.98) 규칙 그대로: 오지 않은 날, 오늘 15:40 전, 영업일 아닌 날, 증권사 없이 연 화면은 거부하고 아무것도
    쓰지 않아요. 거부도 감사 로그에 남아요."""
    today = CAL.add_business_days(sample.last_day, 1)
    before = counts(conn)
    early = screen(today, now=lambda: dt.datetime.combine(today, dt.time(15, 30)))
    for day, problem in [(CAL.add_business_days(today, 1), "아직 오지 않은 날짜"),
                         (today, "장 마감 후(15:40 이후)"),
                         (next(d for d in (today + dt.timedelta(n) for n in range(-7, 0))
                               if not CAL.is_business_day(d)), "영업일이 아니에요")]:
        r = press(early, DAILY, day)
        assert r.status_code == 400 and problem in r.json()["error"], (day, r.text)
    r = press(early, CLOSE, CAL.add_business_days(today, 1))
    assert r.status_code == 400 and "아직 오지 않은 날짜" in r.json()["error"]
    no_broker = screen(today, broker=None, now=lambda: dt.datetime.combine(today, dt.time(16, 0)))
    r = press(no_broker, DAILY, today)
    assert r.status_code == 400 and "ui --write --broker" in r.json()["error"]
    r = press(no_broker, DAILY, today, closes="069500=abc")
    assert r.status_code == 400
    assert counts(conn) == before
    assert conn.execute("select count(*) from audit_log where action = 'DAILY' and outcome = 'REFUSED'"
                        " and channel = 'UI'").fetchone()[0] >= 4


def test_a_day_with_a_break_closes_on_the_screen_once_it_is_judged(sample, conn):
    """불일치가 난 날은 마감하지 않아요. 증권사 대사에서 원인을 판단한 뒤 '장부 마감'으로 닫아요 (명령 창의 resolve·close)."""
    day = CAL.add_business_days(sample.last_day, 1)

    def skewed(books, d):
        b = practice_broker(books, FEES, d)
        b.cash_skew = -7            # 증권사 예수금이 7원 적다고 답해요
        return b
    c = screen(day, broker=skewed, now=lambda: dt.datetime.combine(day, dt.time(16, 0)))
    r = press(c, DAILY, day)
    assert r.status_code == 200 and "불일치 " in r.json()["message"] and "마감했어요" not in r.json()["message"]
    assert load_books(conn, CAL, FEES).ledger.closed_through < day
    r = press(c, CLOSE, day)
    assert r.status_code == 400 and "판단하지 않은 불일치" in r.json()["error"]
    for (rid,) in conn.execute("select id from recon_results r where date = %s and status = 'BREAK'", (day,)).fetchall():
        assert c.post("/api/action/STP2100U01", json={"params": {"result_id": rid, "cause": "FEE_DIFF",
                                                                 "note": "시험: 7원 차이 판단"}}).status_code == 200
    r = press(c, CLOSE, day)
    assert r.status_code == 200 and f"{day} 장부 마감" in r.json()["message"], r.text
    assert load_books(conn, CAL, FEES).ledger.closed_through == day


def test_ui_broker_takes_the_keys_of_the_accounts_it_is_opened_with(sample, conn, capsys):
    """`ui --write --broker [계좌]`: 명령과 같은 환경변수로 증권사를 한 번 만들어 두고, 다른 계좌의 일 마감은 까닭을 말하고 거부해요.
    `--write` 없이는 켜지 않아요. 샘플 화면은 키 없이 연습용 증권사를 써요."""
    env = {"MINISTP_UI_DATABASE_URL": URL, "MINISTP_SAMPLE_DATABASE_URL": URL, "MINISTP_KIS_APP_KEY": "k",
           "MINISTP_KIS_APP_SECRET": "s", "MINISTP_KIS_ACCOUNT": "12345678-01"}
    made, apps = [], []
    factory = lambda cfg: made.append(cfg) or "KIS"  # noqa: E731
    assert cli._ui(URL, env, CAL, FEES, False, 9999, serve=apps.append, broker_accounts=[],
                   client_factory=factory) == 1
    assert "--write와 함께" in capsys.readouterr().out and not apps and not made
    assert cli._ui(URL, env, CAL, FEES, False, 9999, serve=apps.append, write=True, broker_accounts=["A0009"],
                   client_factory=factory) == 1
    assert "없는 계좌" in capsys.readouterr().out
    assert cli._ui(URL, env, CAL, FEES, False, 9999, serve=apps.append, write=True, broker_accounts=[],
                   client_factory=factory) == 0
    assert "일 마감 실행 증권사 연결: A0001" in capsys.readouterr().out and len(made) == 1

    broker, linked = cli._ui_brokers(URL, env, psycopg.connect, factory, ["A0001"])
    assert linked == ["A0001"] and broker(load_books(conn, CAL, FEES), sample.last_day) == "KIS"
    other = load_books(conn, CAL, FEES)
    other.account_id = "A0002"
    with pytest.raises(cli.OpsError, match="ui --write --broker A0001 A0002"):
        broker(other, sample.last_day)

    assert cli._ui(URL, env, CAL, FEES, True, 9999, serve=apps.append) == 0     # 샘플: 연습용 증권사
    assert "연습용 증권사" in capsys.readouterr().out
    c = TestClient(apps[-1], base_url="http://127.0.0.1")
    assert c.get("/screen/STP-2400", follow_redirects=False).status_code == 303   # 샘플 사용자는 비밀번호가 있어 로그인부터 (R-155)
    assert login_as(c, "choi.cfo").status_code == 303
    c.headers["X-STPUI-Token"] = json.loads(re.search(
        r'<script id="stpui-data" type="application/json">(.*?)</script>',
        c.get("/screen/STP-2400").text, re.S).group(1))["token"]
    r = press(c, DAILY, sample.last_day)       # 샘플의 '오늘'은 마지막 영업일 저녁이에요
    assert r.status_code == 200 and "대사만 다시" in r.json()["message"], r.text


def test_a_missed_day_takes_its_closes_from_the_broker_and_asks_only_for_what_it_cannot_get(sample, conn):
    """12/12 사용자: 종가를 종목마다 손으로 넣지 않아요. 그 뒤로 장이 다시 열린 지난 날은 증권사 일자별 시세에서 받고,
    받지 못한 종목이 있을 때만 화면이 묻는 칸(ask)을 돌려줘서 창이 떠요. 넣으면 그 값으로 평가하고 마감해요."""
    day = CAL.add_business_days(sample.last_day, 1)
    later = CAL.add_business_days(day, 2)
    held = sorted(s for s, p in load_books(conn, CAL, FEES).ledger.positions().items() if p.qty)
    bars = {}

    def with_bars(books, d):
        b = practice_broker(books, FEES, d)
        b.closes.update(bars)
        return b
    c = screen(later, broker=with_bars, now=lambda: dt.datetime.combine(later, dt.time(10, 0)))
    r = press(c, DAILY, day)
    assert r.status_code == 200 and r.json()["ask"] == ["closes"], r.text
    assert "종가를 증권사에서 받지 못해" in r.json()["message"] and held[0] in r.json()["message"]
    assert not load_books(conn, CAL, FEES).ledger.is_closed(day)

    bars.update({(s, day): 10_000 + i for i, s in enumerate(held[1:])})     # 첫 종목만 증권사에 없어요
    bonds = sorted(s for s, p in load_books(conn, CAL, FEES).ledger.bond_positions().items() if p.face)
    if bonds:   # R-151: 채권은 종가 칸으로 묻지 않고 평가가격(STP-2310)으로 보내요
        r = press(c, DAILY, day, closes=f"{held[0]}=12,345")
        assert r.status_code == 200 and r.json()["ask"] == [] and "STP-2310" in r.json()["message"], r.text
        assert not load_books(conn, CAL, FEES).ledger.is_closed(day)
        for s in bonds:
            valuation_prices.carry(conn, s, day, "시험: 거래 없는 날")
    r = press(c, DAILY, day, closes=f"{held[0]}=12,345")
    assert r.status_code == 200 and r.json()["ask"] == [], r.text
    said = r.json()["message"]
    assert f"직접 넣은 종가로 평가했어요: {held[0]} 12,345" in said and f"장부를 {day}까지 마감했어요" in said
    if held[1:]:
        assert "증권사 일자별 시세에서 받아 평가했어요" in said
