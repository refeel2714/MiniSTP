"""STP-UI on the three-account sample: one account per view, picked in the top bar (다계좌)."""
import json
import os
import re

import pytest

from ministp.sample import build_sample
from ministp.store import erd
from ministp.ui import app as ui_app
from ministp.ui.definitions import load_screens, validate

psycopg = pytest.importorskip("psycopg")
pytest.importorskip("fastapi")
pytest.importorskip("httpx")
from fastapi.testclient import TestClient  # noqa: E402

from db.test_ops import CAL, FEES  # noqa: E402

URL = os.environ.get("MINISTP_TEST_DATABASE_URL")
pytestmark = [pytest.mark.db, pytest.mark.skipif(not URL, reason="MINISTP_TEST_DATABASE_URL not set")]


@pytest.fixture(scope="module")
def sample():
    with psycopg.connect(URL, autocommit=True) as c:
        return build_sample(c, CAL, FEES, days=12, seed=3, accounts=3)


@pytest.fixture
def conn(sample):
    with psycopg.connect(URL, autocommit=True) as c:
        yield c


@pytest.fixture
def client(sample):
    return TestClient(ui_app.create_app(URL, calendar=CAL, fees=FEES, today=sample.last_day,
                                        allowed_hosts=["testserver"]))


def rows(client, tx, account=None, params=None):
    body = {"params": params or {}} | ({"account": account} if account else {})
    r = client.post(f"/api/tx/{tx}", json=body)
    assert r.status_code == 200, r.text
    out = r.json()
    ds = out["datasets"]["main"]
    return [dict(zip(ds["columns"], row)) for row in ds["rows"]], out


def test_the_page_carries_the_accounts_to_pick_from_and_nothing_secret(client):
    page = client.get("/screen/STP-1100").text
    data = json.loads(re.search(r'<script id="stpui-data" type="application/json">(.*?)</script>', page, re.S).group(1))
    assert data["default_account"] == "A0001"
    assert [(a["account_id"], a["company_id"], a["status"]) for a in data["accounts"]] == [
        ("A0001", "C0001", "OPEN"), ("A0002", "C0001", "OPEN"), ("A0003", "C0002", "OPEN")]
    assert set(data["accounts"][0]) == {"account_id", "alias", "company_id", "status", "env", "company", "features",
                                       "rights"}   # company: 법인 별칭 (늘 보이는 계좌 표시), rights: 내 결재 권한(12/6)
    assert data["accounts"][0]["features"] == {"allocation": False}    # 기본 장부 하나뿐: 장부 칸·배분 표를 숨겨요
    # 실전 테두리: the page is told each account's environment, so picking a LIVE one frames the screens
    # even when the shell that started the server points at 모의. The sample's accounts are all 모의.
    assert {a["env"] for a in data["accounts"]} == {"PAPER"}
    script = client.get("/static/stpui.js").text
    assert '.env === "LIVE"' in script and 'document.body.dataset.env = "live"' in script
    assert "account_no" not in page and "APP_KEY" not in page and "KIS_2" not in page


def test_every_transaction_answers_for_the_account_it_is_asked_about(client, conn):
    for acct in ("A0001", "A0002", "A0003"):
        held, body = rows(client, "STP1100R01", acct)
        assert body["account"] == acct
        want = conn.execute("select symbol, qty, book_cost from positions_v where account_id = %s", (acct,)).fetchall()
        assert sorted((h["symbol"], h["qty"], h["book_cost"]) for h in held) == sorted(want)
        summary, _ = rows(client, "STP3400R01", acct)
        assert summary[0]["account_id"] == acct
        assert summary[0]["cash_d0"] == conn.execute(
            "select balance from cash_balance_v where account_id = %s", (acct,)).fetchone()[0]
        events, _ = rows(client, "STP3100R01", acct)
        mine = {r[0] for r in conn.execute("select seq from ledger_events where account_id = %s", (acct,))}
        assert {e["seq"] for e in events} == mine
        journals, _ = rows(client, "STP3200R01", acct)   # 분개 조회의 목록과 분개도 그 계좌 것만
        assert journals and {e["seq"] for e in journals} <= mine
        assert client.post("/api/tx/STP3200R02", json={"params": {"seq": journals[0]["seq"]},
                                                        "account": acct}).json()["meta"]["balanced"]
        trial, tb = rows(client, "STP3300R01", acct)
        assert tb["meta"]["balanced"] and trial
        days, cal = rows(client, "STP2100R02", acct)     # 대사 달력도 그 계좌의 대사만
        ran = dict(conn.execute(
            "select r.date::text, count(*) from recon_results r join broker_snapshots b on b.snapshot_id = r.run_id"
            " where r.account_id = %s and b.kind = 'DAILY_RECON' and r.supersedes_id is null group by 1", (acct,)).fetchall())
        assert {d["date"]: d["items"] for d in days if d["items"] is not None} == ran
        assert cal["meta"]["clean_streak"] == summary[0]["clean_streak"]
    # 주문과 그 결제도 계좌별: 남의 계좌 주문은 이 계좌에서 없는 주문
    day, cid = conn.execute("select trade_date, client_id from oms_orders where account_id = 'A0002' order by created_at limit 1").fetchone()
    mine, _ = rows(client, "STP1200R01", "A0002", {"day": day.isoformat()})
    assert cid in {o["client_id"] for o in mine} and all(len(o["progress"]) == 4 for o in mine)
    assert client.post("/api/tx/STP1200R02", json={"params": {"client_id": cid}, "account": "A0002"}).status_code == 200
    other = client.post("/api/tx/STP1200R02", json={"params": {"client_id": cid}, "account": "A0003"})
    assert other.status_code == 400 and "없는 주문" in other.json()["error"]
    _, body = rows(client, "STP1100R01")                          # no account given: the default one
    assert body["account"] == "A0001"


def test_an_event_of_another_account_cannot_be_traced_from_this_one(client, conn):
    seq = conn.execute("select min(seq) from ledger_events where account_id = 'A0002'").fetchone()[0]
    for tx in ("STP3100R02", "STP3200R02"):                       # 보유·예수금 변동도, 분개도
        assert client.post(f"/api/tx/{tx}", json={"params": {"seq": seq}}).status_code == 400
        assert client.post(f"/api/tx/{tx}", json={"params": {"seq": seq}, "account": "A0002"}).status_code == 200
    ok = client.post("/api/tx/STP3200R02", json={"params": {"seq": seq}, "account": "A0002"})
    assert ok.json()["datasets"]["journal"]["rows"] and ok.json()["meta"]["balanced"]


@pytest.mark.parametrize("account, message", [("A0009", "등록되지 않은 계좌"), ("A0001'; --", "형식"),
                                              (["A0001"], "형식"), ("a0001", "형식")])
def test_a_bad_account_is_refused(client, account, message):
    r = client.post("/api/tx/STP1100R01", json={"params": {}, "account": account})
    assert r.status_code == 400 and message in r.json()["error"]


def test_account_list_and_status_history(client, conn, sample):
    accounts, body = rows(client, "STP4400R01", "A0003")          # the list is the same from any account
    assert body["meta"]["selected"] == "A0003"
    assert [(a["account_id"], a["company_id"], a["status"]) for a in accounts] == [
        ("A0001", "C0001", "OPEN"), ("A0002", "C0001", "OPEN"), ("A0003", "C0002", "OPEN")]
    second = accounts[1]
    assert second["opened_on"] == sample.others[0].opened_on.isoformat() and second["credential_ref"] == "KIS_2"
    assert (second["broker"], second["env"], second["account_type"]) == ("KIS", "PAPER", "GENERAL")
    # reference data: nothing of what the account holds (that is STP-3400, STP-1100, STP-1400)
    assert not {"cash_d0", "book_cost", "holdings", "events", "clean_streak"} & set(second)
    text = json.dumps(body)
    assert "account_no" not in text and "app_key" not in text.lower()
    assert {a["masked_no"] for a in accounts} == {"이 PC에 없음"}   # the sample PC has no account numbers


def test_the_account_number_is_masked_from_this_pc_and_never_answered_whole(client, monkeypatch):
    """계좌번호 is not in the database: the list reads this PC's MINISTP_<ref>_ACCOUNT and shows only its ends."""
    from ministp.accounts import masked_account_no
    assert masked_account_no("KIS_2", {"MINISTP_KIS_2_ACCOUNT": "12345678-01"}) == "12****78-01"
    assert masked_account_no("KIS_2", {"MINISTP_KIS_2_ACCOUNT": "12345678"}) == "12****78-01"
    assert masked_account_no("KIS_2", {"MINISTP_KIS_2_ACCOUNT": "1234"}) is None
    assert masked_account_no("KIS_2", {}) is None
    monkeypatch.setenv("MINISTP_KIS_2_ACCOUNT", "98765432-01")
    accounts, body = rows(client, "STP4400R01", "A0001")
    assert {a["account_id"]: a["masked_no"] for a in accounts}["A0002"] == "98****32-01"
    assert "98765432" not in json.dumps(body) and "765432" not in json.dumps(body)

    history, _ = rows(client, "STP4400R02", params={"account_id": "A0003"})
    assert [h["status"] for h in history] == ["OPEN", "SUSPENDED", "OPEN"]       # newest first
    assert history[1]["reason"].startswith("샘플:")
    assert client.post("/api/tx/STP4400R02", json={"params": {}}).status_code == 400


def test_the_account_list_shows_little_and_its_detail_is_on_the_right(client, conn):
    """왼쪽 목록, 오른쪽 상세: the list keeps to what identifies an account; the rest is one row away."""
    screen = load_screens()["STP-4400"]
    master, *details = screen.grids
    assert screen.layout == "split" and master.id == "accounts" and master.load == "open"
    assert [c.name for c in master.columns] == ["account_id", "alias", "company_alias", "masked_no", "status", "broker",
                                                "env", "account_type", "opened_on", "uses_books"]   # 배분 여부 (R-120)
    assert not master.totals                                      # 기준정보: no balances to add up
    assert [(g.id, g.load, g.master, g.link) for g in details] == [
        ("status_history", "master", "accounts", {"account_id": "account_id"}),
        ("allocation_history", "master", "accounts", {"account_id": "account_id"})]

    accounts, body = rows(client, "STP4400R01", "A0002")
    assert body["meta"]["selected"] == "A0002"                    # the row the screen opens on
    for a in accounts:                                            # asked from A0002, answered for the row
        history, _ = rows(client, "STP4400R02", params={"account_id": a["account_id"]})
        assert history and history[0]["status"] == a["status"]
    from ministp.ui.transactions import TRANSACTIONS
    assert TRANSACTIONS["STP4400R03"].title == "계좌 배분 여부 이력"   # 계좌 보유는 이 화면에 없어요 (기준정보만)


def test_company_holdings_add_up_the_accounts_of_one_company(client, conn):
    """STP-1400 보유 명세 (12/4 사용자: 1400 법인별 보유와 1410 장부별 보유를 합쳐 법인 > 계좌 > 장부).
    명세 탭은 집계 단위(법인·계좌·장부) 조건과 위 단위 소계(무리 아래), 구조 탭은 법인 | 계좌 | 장부 가로 세 칸(12/4 사용자)."""
    screen = load_screens()["STP-1400"]
    assert screen.layout == "split" and [(t["id"], t.get("layout")) for t in screen.tabs] == [
        ("detail", None), ("structure", "row")]
    assert [(g.id, g.tab, g.load, g.master) for g in screen.grids] == [
        ("units", "detail", "open", None), ("positions", "detail", "master", "units"),
        ("companies", "structure", "open", None), ("accounts", "structure", "master", "companies"),
        ("books", "structure", "master", "accounts")]
    assert [(c.name, c.tab) for c in screen.conditions] == [
        ("level", "detail"), ("company_id", "detail"), ("account_id", "detail"), ("book_id", "detail")]
    # 집계 단위마다: 법인 = 법인의 계좌를 더한 보유, 계좌 = 계좌 보유, 장부 = 장부별 원장
    by_company, meta = rows(client, "STP1400R06", params={"level": "법인"})
    assert meta["meta"]["level"] == "법인별" and [r["company_id"] for r in by_company] == ["C0001", "C0002"]
    assert {r["row_kind"] for r in by_company} == {""}               # 법인 단위면 소계 줄이 없어요
    tree, meta = rows(client, "STP1400R06", params={"level": "계좌"})
    assert meta["meta"]["level"] == "계좌별 (소계 포함)"
    # 소계는 그 무리 아래(12/7 사용자, 12/4엔 위): 법인의 계좌들 다음에 법인 소계 줄
    firm = next(i for i, r in enumerate(tree) if r["row_kind"])
    assert firm > 0 and all(r["company_id"] == "C0001" and r["row_kind"] == "" and r["level"] == "계좌" for r in tree[:firm])
    assert (tree[firm]["row_kind"], tree[firm]["level"], tree[firm]["company_id"], tree[firm]["account_id"],
            tree[firm]["account_alias"]) == ("class", "법인", "C0001", None, "소계")
    by_account = [r for r in tree if not r["row_kind"]]
    for sub in (r for r in tree if r["row_kind"]):
        assert sub["cost"] == sum(a["cost"] for a in by_account if a["company_id"] == sub["company_id"])
        assert sub == next(c for c in by_company if c["company_id"] == sub["company_id"]) | {
            "row_kind": "class", "account_alias": "소계"}                # 법인 소계 = 법인 단위의 그 법인 줄
    want = dict(conn.execute("select account_id, coalesce(sum(book_cost), 0) from trading_accounts"
                             " left join positions_v using (account_id) group by account_id").fetchall())
    assert {r["account_id"]: r["cost"] for r in by_account} == want
    for c in by_company:
        assert c["cost"] == sum(a["cost"] for a in by_account if a["company_id"] == c["company_id"])
        held, _ = rows(client, "STP1400R07", params={"company_id": c["company_id"], "level": "법인"})
        assert sum(h["cost"] for h in held) == c["cost"] and len(held) == c["symbols"]
    books, _ = rows(client, "STP1400R06")                           # 기본은 장부별: 장부 > 계좌 소계 > 법인 소계
    by_book = [r for r in books if not r["row_kind"]]
    assert {r["account_id"] for r in by_book} == set(want) and all(r["book_id"] for r in by_book)
    for sub in (r for r in books if r["row_kind"] == "sub"):
        assert (sub["level"], sub["book_name"]) == ("계좌", "소계")
        assert sub["cost"] == want[sub["account_id"]]
        above = books[:books.index(sub)]      # 계좌 소계 바로 위는 그 계좌의 장부 (12/7: 소계는 아래)
        assert above and above[-1]["account_id"] == sub["account_id"] and not above[-1]["row_kind"]
        held, _ = rows(client, "STP1400R07", params={"company_id": sub["company_id"], "account_id": sub["k_account"],
                                                       "level": sub["level"]})      # 소계 줄을 고르면 그 계좌를 더한 보유
        assert sum(h["cost"] for h in held) == sub["cost"]
    assert books[0]["row_kind"] == "" and books[-1]["row_kind"] == "class"
    only, _ = rows(client, "STP1400R06", params={"company_id": "C0002", "level": "계좌"})
    assert {r["company_id"] for r in only} == {"C0002"}
    assert "집계 단위는" in client.post("/api/tx/STP1400R06", json={"params": {"level": "종목"}}).text
    assert "하나 골라" in client.post("/api/tx/STP1400R07", json={"params": {"level": "법인"}}).text
    mapped, meta = rows(client, "STP1400R05", params={"company_id": "C0001"})
    assert {r["company_id"] for r in mapped} == {"C0001"} and meta["meta"]["count"].startswith("계좌 2개")
    one, _ = rows(client, "STP1400R05", params={"account_id": "A0002"})            # 구조 탭 장부 칸: 고른 계좌의 장부
    assert {r["account_id"] for r in one} == {"A0002"} and all(r["book_id"] for r in one)

    companies, _ = rows(client, "STP1400R01", "A0003")            # the same from any account
    assert [(c["company_id"], c["accounts"], c["erp_company_code"]) for c in companies] == [
        ("C0001", 2, None), ("C0002", 1, "2000")]                 # 샘플: 계열사 B만 ERP 회사코드가 있음
    from ministp.ui.transactions import TRANSACTIONS
    assert "STP1400R04" not in TRANSACTIONS                         # ERP 회사코드 이력 표는 뺐어요(12/4, 법인 칸에 지금 코드)
    for c in companies:
        mine, _ = rows(client, "STP1400R03", params={"company_id": c["company_id"]})
        want = [r[0] for r in conn.execute("select account_id from trading_accounts where company_id = %s"
                                           " order by account_id", (c["company_id"],))]
        assert [a["account_id"] for a in mine] == want
        assert all(a["uses_books"] in ("Y", "N") and a["books"] >= 1 for a in mine)   # 구조 탭 계좌 칸
        assert sum(a["cash_d0"] for a in mine) == c["cash_d0"] and sum(a["book_cost"] for a in mine) == c["book_cost"]
        totals, _ = rows(client, "STP1400R02", params={"company_id": c["company_id"]})
        assert totals and {t["company_id"] for t in totals} == {c["company_id"]}
        kinds = dict(conn.execute("select symbol, asset_type from instruments").fetchall())
        assert all(t["asset_type"] == kinds[t["symbol"]] for t in totals)      # 배지 모양이 되는 자산 유형
        assert sum(t["book_cost"] for t in totals) == c["book_cost"]
    assert client.post("/api/tx/STP1400R03", json={"params": {}}).status_code == 400

    totals, _ = rows(client, "STP1400R02")                        # no company named: everyone
    want = conn.execute("select company_id, symbol, qty, book_cost from company_positions_v").fetchall()
    assert sorted((t["company_id"], t["symbol"], t["qty"], t["book_cost"]) for t in totals) == sorted(want)
    both = [t for t in totals if t["company_id"] == "C0001" and t["accounts"] == 2]
    for t in both:                                                # held in both accounts of one company: added up
        parts = conn.execute("select sum(qty) from positions_v where account_id in ('A0001', 'A0002') and symbol = %s",
                             (t["symbol"],)).fetchone()[0]
        assert t["qty"] == parts


def test_a_drill_that_names_an_account_column_must_have_it(conn):
    screens = load_screens()
    catalog = erd.read_catalog(conn, "public")
    assert validate(screens, catalog) == []
    grid = screens["STP-4400"].grids[0]
    assert grid.drill == {"screen": "STP-3400", "account": "account_id"}
    grid.drill = {"screen": "STP-3400", "account": "no_such_column"}
    assert any("이동할 계좌 열 no_such_column" in e for e in validate(screens, catalog))


def test_the_group_screen_reads_the_samples_group_order(client, conn, sample):
    """STP-1320 (R-127): 샘플의 그룹 주문 G0001(기본 계좌 + 두 번째 계좌)과 계좌별 요청. 계좌가 하나인 샘플
    (test_ui)에는 그룹 주문이 없어 그 화면의 계좌별 요청 그리드는 여기서 열을 확인해요."""
    from ministp.ui.transactions import TxContext, output_problems
    day = sample.last_day.isoformat()
    groups, _ = rows(client, "STP1320R04", params={"date_from": day, "date_to": day})
    assert [(g["group_label"], g["status"], g["accounts"], g["approved"], g["total_amount"]) for g in groups] == [
        ("G0001", "WAITING", 2, 0, 3_000_000)]
    members, _ = rows(client, "STP1320R05", params={"group_key": groups[0]["group_key"]})
    assert [(m["account_id"], m["amount"], m["status"]) for m in members] == [
        ("A0001", 2_000_000, "PENDING"), ("A0002", 1_000_000, "PENDING")]
    waiting, _ = rows(client, "STP5100R01", account="A0002", params={"status": "PENDING"})
    assert ("G0001", "승인 0/2") in {(r["group_label"], r["group_progress"]) for r in waiting}
    screen = {k: v for k, v in load_screens().items() if k == "STP-1320"}
    assert output_problems(screen, TxContext(conn, CAL, FEES, sample.last_day)) == []
