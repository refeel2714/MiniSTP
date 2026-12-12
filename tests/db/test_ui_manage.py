"""관리 화면의 처리 버튼: 코드 관리(STP-4600), 계좌 관리(STP-4400), 매핑 관리(STP-4420: 법인 등록, 법인·계좌·장부 매핑).

Each button is the CLI command of the same name, so the rules are tested once in
test_codes.py and test_accounts.py. Here: the screen reaches them, says their
refusals in the same words, and writes nothing when refused.
"""
import datetime as dt
import json
import os
import re

import pytest

from ministp import accounts, codes
from ministp.store import PostgresLedgerStore, erd
from ministp.ui import app as ui_app
from ministp.ui.definitions import load_lookups, load_screens, resolve

psycopg = pytest.importorskip("psycopg")
pytest.importorskip("fastapi")
pytest.importorskip("httpx")
from fastapi.testclient import TestClient  # noqa: E402

from db.test_ops import CAL, FEES  # noqa: E402

URL = os.environ.get("MINISTP_TEST_DATABASE_URL")
pytestmark = [pytest.mark.db, pytest.mark.skipif(not URL, reason="MINISTP_TEST_DATABASE_URL not set")]
TODAY = dt.date(2026, 11, 20)


@pytest.fixture
def conn():
    with psycopg.connect(URL, autocommit=True) as c:
        c.execute("drop schema if exists public cascade; create schema public")
        PostgresLedgerStore(c).init_schema()
        yield c


def page_data(client, screen="STP-4400") -> dict:
    return json.loads(re.search(r'<script id="stpui-data" type="application/json">(.*?)</script>',
                                client.get(f"/screen/{screen}").text, re.S).group(1))


@pytest.fixture
def press(conn):
    client = TestClient(ui_app.create_app(URL, calendar=CAL, fees=FEES, today=TODAY, allowed_hosts=["testserver"],
                                          write_dsn=URL))
    client.headers["X-STPUI-Token"] = page_data(client)["token"]

    def press(tx, **params):
        r = client.post(f"/api/action/{tx}", json={"params": params})
        return r.status_code, r.json().get("message") or r.json().get("error")
    press.client = client
    return press


def test_code_buttons_are_the_code_command(press, conn):
    assert press("STP4600U03", group_id="RECON_CAUSE", code="TIMING", name="조회 시점 차이") == (
        200, "코드명을 바꿨어요: RECON_CAUSE TIMING '시점 차이' → '조회 시점 차이'. 코드와 저장된 값은 그대로예요.")
    assert codes.names(conn, "RECON_CAUSE")["TIMING"] == "조회 시점 차이"
    assert codes.check(conn) == []                                   # a name is free to change

    # 키는 넣지 않아요 (12/4): 그룹 ID와 코드는 이름을 용어 사전으로 바꾼 영어 코드예요
    status, said = press("STP4600U01", name="메모 종류")
    assert status == 200 and said.startswith("코드 그룹을 만들었어요: MEMO_KIND 메모 종류.") and "개발로" in said
    status, said = press("STP4600U02", group_id="MEMO_KIND", name="확인 필요")
    assert status == 400 and "사전에 없는 단어: 확인, 필요" in said and "STP-4610" in said
    assert press("STP4610U01", word="확인", abbr="check", english="check")[0] == 200     # 약어는 대문자로
    assert press("STP4610U01", word="완료", abbr="DONE")[0] == 200
    status, said = press("STP4600U02", group_id="MEMO_KIND", name="확인")
    assert status == 200 and said.startswith("코드를 추가했어요: MEMO_KIND CHECK 확인.") and "목록에만" in said
    assert press("STP4600U02", group_id="MEMO_KIND", name="완료", description="더 볼 것 없음")[0] == 200
    status, said = press("STP4600U02", group_id="MEMO_KIND", name="확인")
    assert status == 400 and "이미 있는 코드예요: CHECK 확인" in said
    assert press("STP4600U04", group_id="MEMO_KIND", code="CHECK", in_use="사용 안 함")[0] == 200
    assert codes.list_codes(conn, "MEMO_KIND") == [("CHECK", "확인", None, False),
                                                   ("DONE", "완료", "더 볼 것 없음", True)]
    assert press("STP4600U04", group_id="MEMO_KIND", code="CHECK", in_use="사용")[0] == 200
    assert codes.list_codes(conn, "MEMO_KIND")[0][3] is True


def test_code_buttons_refuse_what_the_command_refuses_and_write_nothing(press, conn):
    before = conn.execute("select count(*), max(updated_at) from common_codes").fetchone()
    groups_before = conn.execute("select count(*) from code_groups").fetchone()[0]   # 새 코드 그룹이 생겨도 숫자를 고치지 않게
    for tx, params, problem in [
        ("STP4600U02", dict(group_id="ACCOUNT_STATUS", name="동결"), "프로그램이 정한 코드"),
        ("STP4600U02", dict(group_id="FUND_SOURCE", code="X", name="일반"), "없는 입력 항목: code"),   # 키는 못 넣어요
        ("STP4600U04", dict(group_id="ACCOUNT_STATUS", code="CLOSED", in_use="사용 안 함"), "끌 수 없어요"),
        ("STP4600U04", dict(group_id="ACCOUNT_STATUS", code="CLOSED", in_use="off"), "사용 여부는"),
        ("STP4600U03", dict(group_id="ACCOUNT_STATUS", code="FROZEN", name="동결"), "없는 코드예요"),
        ("STP4600U03", dict(group_id="NOPE", code="X", name="이름"), "없는 코드 그룹"),
        ("STP4600U03", dict(group_id="ACCOUNT_STATUS", code="OPEN"), "name 값을 넣어"),
        ("STP4600U01", dict(name="당좌 메모"), "사전에 없는 단어: 당좌"),
        ("STP4600U01", dict(name="자금 출처"), "이미 있는 코드 그룹 ID예요: FUND_SOURCE"),
        ("STP4600U02", dict(group_id="TERM", name="자산"), "용어 사전"),
        ("STP4600U03", dict(group_id="accounts_chart", code="1010", name="현금"), "계정과목은"),   # 전용 테이블
        ("STP4600U02", dict(group_id="accounts_chart", name="새 계정"), "계정과목은"),
    ]:
        status, said = press(tx, **params)
        assert status == 400 and problem in said, (tx, params, said)
    assert conn.execute("select count(*), max(updated_at) from common_codes").fetchone() == before
    assert conn.execute("select name from accounts_chart where code = '1010'").fetchone()[0] == "증권예치금"
    assert conn.execute("select count(*) from code_groups").fetchone()[0] == groups_before


def test_account_buttons_are_the_company_and_account_commands(press, conn):
    assert press("STP4420U01", alias="두 번째 법인") == (
        200, "법인을 등록했어요: C0002 두 번째 법인. 법인 ID는 순번으로 정했어요.")        # 키는 순번 (12/4)
    status, said = press("STP4400U01", company_id="C0002", alias="연금 계좌", credential_ref="KIS_2")
    assert status == 200 and said.startswith("계좌를 등록했어요: A0002 연금 계좌") and "환경변수 MINISTP_KIS_2_*" in said and "개설일 2026-11-20" in said   # opened on the screen's day
    a = accounts.get_account(conn, "A0002")
    assert (a.company_id, a.alias, a.env, a.status, a.opened_on) == ("C0002", "연금 계좌", "PAPER", "OPEN", TODAY)
    assert [x["account_id"] for x in page_data(press.client)["accounts"]] == ["A0001", "A0002"]   # the top bar picks it up

    status, said = press("STP4400U02", account_id="A0002", status="SUSPENDED", reason="고객 요청")   # no date: today
    assert status == 200 and "2026-11-20부터" in said
    assert press("STP4400U02", account_id="A0002", status="CLOSED", effective_from="2026-11-21", reason="해지 요청")[0] == 200
    assert conn.execute("select status, effective_from, reason from account_status_history where account_id = 'A0002'"
                        " order by id").fetchall() == [("OPEN", TODAY, "계좌 등록"), ("SUSPENDED", TODAY, "고객 요청"),
                                                       ("CLOSED", dt.date(2026, 11, 21), "해지 요청")]
    assert page_data(press.client)["accounts"][1]["status"] == "CLOSED"


def test_account_buttons_refuse_what_the_commands_refuse_and_write_nothing(press, conn):
    def rows():
        return conn.execute("select (select count(*) from companies), (select count(*) from trading_accounts),"
                            " (select count(*) from account_status_history)").fetchone()
    before = rows()
    kis = conn.execute("select credential_ref from trading_accounts where account_id = 'A0001'").fetchone()[0]
    for tx, params, problem in [
        ("STP4420U01", dict(company_id="C0009", alias="또"), "없는 입력 항목: company_id"),   # 키는 순번 (12/4)
        ("STP4420U01", dict(alias=""), "alias 값을 넣어"),
        ("STP4400U01", dict(account_id="A0002", company_id="C0001", alias="계좌", credential_ref="KIS_2"),
         "없는 입력 항목: account_id"),
        ("STP4400U01", dict(company_id="C0009", alias="계좌", credential_ref="KIS_2"), "등록되지 않은 법인"),
        ("STP4400U01", dict(company_id="C0001", alias="계좌", credential_ref=kis), "쓰고 있어요"),
        ("STP4400U01", dict(company_id="C0001", alias="계좌", credential_ref="12345678-01"),
         "계좌번호나 키를 넣는 자리가 아니에요"),
        ("STP4400U01", dict(company_id="C0001", alias="계좌"), "credential_ref 값을 넣어"),
        ("STP4400U02", dict(account_id="A0001", status="FROZEN", reason="동결"), "상태는"),
        ("STP4400U02", dict(account_id="A0001", status="OPEN", reason="다시"), "이미 OPEN"),
        ("STP4400U02", dict(account_id="A0009", status="SUSPENDED", reason="없는 계좌"), "등록되지 않은 계좌"),
        ("STP4400U02", dict(account_id="A0001", status="SUSPENDED", effective_from="어제", reason="날짜"), "올바르지 않아요"),
    ]:
        status, said = press(tx, **params)
        assert status == 400 and problem in said, (tx, params, said)
    assert rows() == before


def test_management_screens_put_their_buttons_on_the_grid_they_act_on(conn):
    catalog = erd.read_catalog(conn, "public")
    screens, lookups = load_screens(), load_lookups()

    def buttons(sid):
        return {g["id"]: [(b["label"], b["tx"], b["needs_row"]) for b in g["actions"]]
                for g in resolve(screens[sid], catalog, lookups)["grids"] if g["actions"]}

    assert buttons("STP-4600") == {
        "groups": [("추가", "STP4600U01", False)],
        "codes": [("추가", "STP4600U02", False), ("수정", "STP4600U03", True), ("삭제", "STP4600U04", True),
                  ("복원", "STP4600U04", True)]}
    assert buttons("STP-4400") == {"accounts": [("추가", "STP4400U01", False), ("상태 수정", "STP4400U02", True),
                                                ("배분 여부 수정", "STP4400U03", True), ("삭제", "STP4400U02", True)]}
    assert buttons("STP-1400") == {}                                  # 보유 명세는 보기만 (12/5: 매핑은 STP-4420)
    assert buttons("STP-4420") == {
        "companies": [("추가", "STP4420U01", False), ("수정", "STP4420U03", True), ("ERP 코드 수정", "STP4420U02", True)],
        "all_books": [("장부 추가", "STP4420U06", False)]}
    # 매핑은 버튼·입력 창 대신 두 그리드 사이 화살표 (12/5 사용자): → 왼쪽에서 체크한 행을 넣고, ← 이 그리드에서 체크한 행을 빼요
    arrows = {g["id"]: (g["transfer"]["from"], g["transfer"]["add_title"], g["transfer"]["remove_title"], g["pick"]["param"])
              for g in resolve(screens["STP-4420"], catalog, lookups)["grids"] if g["transfer"]}
    assert arrows == {"mapped_accounts": ("all_accounts", "계좌 법인 매핑", "계좌 법인 매핑 삭제", "unmap_accounts"),
                      "mapped_books": ("all_books", "장부 계좌 매핑", "장부 계좌 매핑 삭제", "unmap_books")}

    r = resolve(screens["STP-4400"], catalog, lookups)
    status = next(f for b in r["grids"][0]["actions"] if b["id"] == "status" for f in b["fields"] if f["name"] == "status")
    assert (status["label"], status["lookup"], status["lookup_params"]) == ("상태", "code", {"group_id": "ACCOUNT_STATUS"})
    assert set(r["lookups"]) == {"code", "company"} and r["lookups"]["code"]["shows"] == "name"
    results = next(g for g in resolve(screens["STP-2100"], catalog, lookups)["grids"] if g["id"] == "results")
    cause = results["actions"][0]["fields"][1]
    assert (cause["lookup"], cause["lookup_params"]) == ("code", {"group_id": "RECON_CAUSE"})   # 공통코드 팝업
    for sid in ("STP-4400", "STP-1400", "STP-4600"):                 # nothing secret is ever asked for
        fields = [f["name"] for g in resolve(screens[sid], catalog, lookups)["grids"] for b in g["actions"] for f in b["fields"]]
        assert not {"app_key", "app_secret", "account_no", "password"} & set(fields)


def test_the_page_carries_code_names_and_a_renamed_code_shows_on_the_next_open(press, conn):
    """코드명 표시: screens draw a code by its name. The names come from the table, not from the program."""
    data = page_data(press.client, "STP-3100")
    assert data["codes"]["EVENT_TYPE"]["ExecutionEvent"] == "체결" and data["codes"]["RECON_ITEM"]["CASH_D0"] == "예수금"
    assert data["codes"] == {g: codes.names(conn, g) for g in data["codes"]}
    assert set(data["codes"]) == {g.group_id for g in codes.SEED}
    cols = {c["name"]: c for c in next(g for g in data["screen"]["grids"] if g["id"] == "events")["columns"]}
    assert cols["event_type"]["codes"] == "EVENT_TYPE" and cols["symbol"]["codes"] is None
    assert next(c for c in data["screen"]["conditions"] if c["name"] == "event_type")["codes"] == "EVENT_TYPE"
    assert press("STP4600U03", group_id="EVENT_TYPE", code="ExecutionEvent", name="매매 체결")[0] == 200
    assert page_data(press.client, "STP-3100")["codes"]["EVENT_TYPE"]["ExecutionEvent"] == "매매 체결"
    # a code switched off keeps its name: rows recorded with it are still read
    assert press("STP4600U01", name="메모 종류")[0] == 200
    assert press("STP4610U01", word="통화", abbr="CALL")[0] == 200
    assert press("STP4600U02", group_id="MEMO_KIND", name="통화")[0] == 200
    assert press("STP4600U04", group_id="MEMO_KIND", code="CALL", in_use="사용 안 함")[0] == 200
    assert page_data(press.client, "STP-3100")["codes"]["MEMO_KIND"] == {"CALL": "통화"}


def test_mapping_buttons_move_accounts_and_books_between_companies(press, conn):
    """STP-4420 매핑 관리 (R-125, 12/5 사용자): 법인 | 전체 계좌 | 매핑 계좌, 계좌 | 전체 장부 | 매핑 장부.
    두 그리드 사이 화살표가 체크한 행을 입력 창 없이 넣고(→) 빼요(←). 여러 행은 한 트랜잭션이에요."""
    client = press.client

    def rows(tx, **params):
        r = client.post(f"/api/tx/{tx}", json={"params": params})
        assert r.status_code == 200, r.text
        ds = r.json()["datasets"]["main"]
        return [dict(zip(ds["columns"], x)) for x in ds["rows"]], r.json()["meta"]

    assert press("STP4420U01", alias="계열사")[0] == 200                     # C0002
    assert press("STP4400U01", company_id="C0001", alias="연금", credential_ref="KIS_2")[0] == 200   # A0002
    assert press("STP4400U01", company_id="C0001", alias="신탁", credential_ref="KIS_3")[0] == 200   # A0003
    conn.execute("insert into instruments (symbol, name, market, asset_type) values ('MAP01', '테스트', 'KOSPI', 'ETF')")
    conn.execute("insert into oms_orders (client_id, trade_date, symbol, side, qty, account_id)"
                 " values ('x1', current_date, 'MAP01', 'BUY', 1, 'A0001')")                        # A0001은 거래가 있어요
    every, _ = rows("STP4420R02", company_id="C0002")
    assert [(a["account_id"], a["now_company_alias"], a["here"], a["traded"], a["can_pick"]) for a in every] == [
        ("A0001", "기본 법인", "N", "Y", False), ("A0002", "기본 법인", "N", "N", True), ("A0003", "기본 법인", "N", "N", True)]
    status, said = press("STP4420U04", company_id="C0002", map_accounts="A0001,A0002")
    assert status == 400 and said.startswith("계좌 A0001는 거래") and said.endswith("아무것도 바꾸지 않았어요.")
    assert rows("STP4420R03", company_id="C0002")[0] == []                                     # 둘 다 그대로
    status, said = press("STP4420U04", company_id="C0002", map_accounts="A0002,A0003")
    assert status == 200 and said.startswith("계좌 2개(A0002, A0003)를 법인 C0002에 매핑")
    mine, _ = rows("STP4420R03", company_id="C0002")
    assert [(a["account_id"], a["books"], a["can_pick"]) for a in mine] == [("A0002", 1, True), ("A0003", 1, True)]   # 기본 장부
    assert not next(a for a in rows("STP4420R02", company_id="C0002")[0] if a["account_id"] == "A0002")["can_pick"]
    assert press("STP4420U05", company_id="C0001", unmap_accounts="A0002")[1].startswith(
        "계좌 A0002는 법인 C0001에 매핑돼 있지 않아요")
    assert press("STP4420U05", company_id="C0002", unmap_accounts="A0003")[0] == 200

    books, meta = rows("STP4420R05", account_id="A0002")
    assert [(b["is_default"], b["now_account_id"], b["state"]) for b in books] == [
        (True, "A0002", "이 계좌"), (True, None, "다른 계좌 기본 장부")]                   # A0003이 C0002에 있다 빠지며 남긴 장부
    assert not meta["note"]
    status, said = press("STP4420U06", account_id="A0002", purpose="FVOCI", name="전략 지분")
    assert status == 200 and "법인 C0002 아래 장부를 만들었어요" in said
    new = next(b for b in rows("STP4420R05", account_id="A0002")[0] if not b["is_default"])
    assert (new["now_account_alias"], new["state"]) == ("없음", "매핑 가능")
    assert new["can_pick"] and not any(b["can_pick"] for b in rows("STP4420R05", account_id="A0002")[0] if b["is_default"])
    status, said = press("STP4420U07", account_id="A0002", map_books=new["book_id"])
    assert status == 400 and "배분 여부가 N" in said
    assert press("STP4400U03", account_id="A0002", uses_books="Y", reason="전략 투자")[0] == 200
    assert press("STP4420U07", account_id="A0002", map_books=new["book_id"])[0] == 200
    mapped, _ = rows("STP4420R06", account_id="A0002")
    assert [(b["book_id"], b["fixed"], b["can_pick"]) for b in mapped] == [(mapped[0]["book_id"], "Y", False),
                                                                           (new["book_id"], "N", True)]
    assert press("STP4420U08", account_id="A0002", unmap_books=mapped[0]["book_id"])[1].endswith(
        "장부 배분이 없는 주문 줄이 여기에 담겨요.")                                 # 기본 장부는 빼지 않아요
    assert press("STP4420U08", account_id="A0002", unmap_books=new["book_id"])[0] == 200

    status, said = press("STP4420U05", company_id="C0002", unmap_accounts="A0002")
    assert status == 200 and "법인 C0002에서 뺐어요" in said
    assert rows("STP4420R05", account_id="A0002")[1]["note"].startswith("이 계좌는 법인이 없어요")
    acct, _ = rows("STP4420R04")
    assert [(a["account_id"], a["company_alias"], a["books"]) for a in acct] == [
        ("A0001", "기본 법인", 1), ("A0002", "없음", 0), ("A0003", "없음", 0)]
    assert [a["account_id"] for a in page_data(client)["accounts"]] == ["A0001", "A0002", "A0003"]   # 법인 없는 계좌도 계좌 선택에
    acts = [r for r in conn.execute("select action, target from audit_log where action in ('ACCOUNT_COMPANY', 'BOOK_MAP')"
                                    " and outcome = 'DONE' order by id")]
    assert acts == [("ACCOUNT_COMPANY", "A0002"), ("ACCOUNT_COMPANY", "A0003"), ("ACCOUNT_COMPANY", "A0003"),
                    ("BOOK_MAP", new["book_id"]), ("BOOK_MAP", new["book_id"]), ("ACCOUNT_COMPANY", "A0002")]
