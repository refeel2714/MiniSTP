"""주문 결재 화면 (STP-1210 주식 주문, STP-5100 주문 결재, STP-5200 결재 권한; R-98~101).

화면은 읽기만 하고, 줄마다 단건·묶음 결과와 버튼이 잠기는 이유를 같은 계산에서 보여 줘요. 버튼은 CLI와 같은 결재 함수를
부르고, 잠겨 있던 버튼을 억지로 눌러도 서버가 같은 검사로 거부해요.
"""
import datetime as dt
import json
import os
import re

import pytest

from ministp import approval, audit
from ministp.sample import SAMPLE_USERS, build_sample
from ministp.store import DEFAULT_ACCOUNT
from ministp.ui import app as ui_app
from ministp.ui.definitions import load_screens, split_sides
from ministp.ui.transactions import TxContext, TxError, parse_lines, run_tx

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
    with audit.acting_as("UI"):      # 화면 서버처럼: 읽는 사람도 PC 로그인 이름
        yield TxContext(conn, CAL, FEES, sample.last_day,   # 샘플 화면 서버처럼 그날 장 마감 뒤
                        now=lambda: dt.datetime.combine(sample.last_day, ui_app.EVENING))


def writer(sample) -> TestClient:
    client = TestClient(ui_app.create_app(URL, calendar=CAL, fees=FEES, today=sample.last_day,
                                          allowed_hosts=["testserver"], write_dsn=URL))
    data = json.loads(re.search(r'<script id="stpui-data" type="application/json">(.*?)</script>',
                                client.get("/screen/STP-1210").text, re.S).group(1))
    client.headers["X-STPUI-Token"] = data["token"]
    return client


def rows(res, name="main") -> list[dict]:
    return res.datasets[name].records()


def cash_and_price(ctx) -> tuple[int, str, int]:
    state = approval.account_state(ctx.books, ctx.today)
    sym = sorted(state.prices)[0]
    return state.available_cash, sym, state.prices[sym]


def test_the_sample_has_users_rights_and_requests_to_show(conn, sample):
    users = dict(conn.execute("select user_id, name from app_users").fetchall())
    assert {u for u, _, _ in SAMPLE_USERS} | {ME, "park.audit"} == set(users)   # 박감사: 조회 전용 (R-155)
    statuses = [r.status for r in approval.requests(conn, account_id=DEFAULT_ACCOUNT)]
    assert sorted(statuses) == ["APPROVED", "PENDING", "PENDING", "REJECTED"]
    made = approval.requests(conn, account_id=DEFAULT_ACCOUNT)
    # 요청 번호는 주문일마다 1부터인 순번이고, 바스켓은 종목이 둘이어도 요청 1건이에요
    assert [(str(r.key), r.order_type, len(r.lines)) for r in made] == \
        [(f"{sample.last_day:%Y%m%d}-{n}", t, k) for n, t, k in
         ((1, "SINGLE", 1), (2, "SINGLE", 1), (3, "SINGLE", 1), (4, "BASKET", 2))]


def test_order_lines_are_parsed_and_checked_strictly():
    lines = parse_lines("N1:005930:buy:3:61200,N2:069500:SELL:1::BK")
    assert [(d.key, d.line.symbol, d.line.side.value, d.line.qty, d.line.limit_price, d.group) for d in lines] == \
        [("N1", "005930", "BUY", 3, 61200, ""), ("N2", "069500", "SELL", 1, None, "BK")]
    for bad in ("N1:005930:HOLD:3:1", "N1:005930:BUY:0:1", "N1:005930:BUY:x:1", "N1:005930:BUY:1:1:ZZ",
                "N1:005930:BUY:1:1,N1:069500:BUY:1:1"):
        with pytest.raises(TxError):
            parse_lines(bad)


def test_each_line_alone_passes_but_the_two_together_sell_more_than_is_held(ctx):
    state = approval.account_state(ctx.books, ctx.today)
    sym, held = next((s, q) for s, q in sorted(state.held_qty.items()) if q >= 2)
    price = state.prices[sym]
    each = held // 2 + 1               # 한 줄씩은 보유 안이고, 두 줄을 더하면 보유보다 많아요
    lines = f"N1:{sym}:SELL:{each}:{price},N2:{sym}:SELL:{each}:{price}"
    res = run_tx("STP1210R01", ctx, {"lines": lines, "picked": "N1,N2"})
    drafts = [r for r in rows(res) if r["pickable"]]
    assert [(r["key"], r["status"]) for r in drafts] == [("N1", "작성 중"), ("N2", "작성 중")]
    assert [r["alone"] for r in drafts] == ["통과", "통과"]
    assert drafts[0]["together"] == "통과" and drafts[1]["together"] == "매도가능 초과"
    assert res.meta["request_lock"].startswith("묶음 검증에 걸려요") and res.meta["send_lock"]
    one = run_tx("STP1210R01", ctx, {"lines": lines, "picked": "N1"})
    assert one.meta["request_lock"] == "" and one.meta["send_lock"] == ""
    assert [r["together"] for r in rows(one) if r["pickable"]] == ["통과", "선택 안 함"]
    summary = {r["item"]: r for r in rows(run_tx("STP1210R02", ctx, {"lines": lines, "picked": "N1,N2"}))}
    assert summary["매도가능수량"]["result"] == "초과" and summary["매도가능수량"]["ok"] is False
    assert summary["예수금"]["result"] == "통과"
    verdict = run_tx("STP1210R02", ctx, {"lines": lines, "picked": "N1,N2"}).meta["verdict"]
    assert verdict.startswith("묶음 검증 불합격: 2번째 줄")
    assert rows(run_tx("STP1210R02", ctx, {"lines": lines}))[0]["result"] == "선택 안 함"


def test_the_requests_already_made_are_not_listed_but_still_take_their_share(ctx):
    # 12/6 사용자: 이 화면은 새 주문만 써요. 결재 요청한 주문지는 블로터(STP-1200)에서만 봐요
    res = run_tx("STP1210R01", ctx, {})
    assert rows(res) == [] and res.meta["request_lock"] == "결재 요청할 줄을 체크하세요"
    live = approval.requests(ctx.conn, account_id=DEFAULT_ACCOUNT, statuses=approval.LIVE)
    assert live      # 샘플에는 결재 대기·승인 요청이 있고, 묶음 검증은 그 줄을 여전히 더해요(_committed)


def test_the_order_date_must_be_the_day_the_order_can_go_out(ctx):
    import datetime as dt
    from ministp.ui.transactions import order_date_lock
    day = dt.date(2026, 9, 11)
    assert order_date_lock(None, day) == "" and order_date_lock(day, day) == ""
    assert "지났어요" in order_date_lock(dt.date(2026, 9, 10), day) and "20260911" in order_date_lock(dt.date(2026, 9, 10), day)
    assert "아직 낼 수 없어요" in order_date_lock(dt.date(2026, 9, 14), day)
    _, sym, price = cash_and_price(ctx)
    past = ctx.today - dt.timedelta(days=1)
    res = run_tx("STP1210R01", ctx, {"lines": f"N1:{sym}:BUY:1:{price}", "picked": "N1", "order_date": past})
    assert "조회만 해요" in res.meta["request_lock"] and res.meta["send_lock"] == res.meta["request_lock"]
    assert res.meta["view_only"] and not any(r["key"] == "N1" for r in rows(res))    # 쓴 줄은 보지 않아요


def test_another_order_date_shows_that_days_order_sheets_read_only(sample, conn, ctx, monkeypatch):
    """12/6 사용자: 주문일이 지금 낼 수 있는 날이 아니면 이 화면은 그날 주문 내역 조회, 주문 작성은 잠겨요."""
    import datetime as dt
    client = writer(sample)
    _, sym, price = cash_and_price(ctx)
    r = client.post("/api/action/STP1210U01", json={"params": {"lines": f"N1:{sym}:BUY:1:{price}", "picked": "N1"}})
    assert r.status_code == 200, r.json()
    new = max(approval.requests(conn, account_id=DEFAULT_ACCOUNT), key=lambda x: x.key)
    later = new.trade_date + dt.timedelta(days=1)
    res = run_tx("STP1210R01", ctx, {"lines": f"N9:{sym}:BUY:2:{price}", "picked": "N9", "order_date": new.trade_date})
    assert not res.meta["view_only"] and [r["key"] for r in rows(res)] == ["N9"]    # 낼 수 있는 날: 쓰는 화면
    monkeypatch.setattr(approval, "order_day", lambda cal, at: later)     # 이제 그날은 지나간 주문일
    res = run_tx("STP1210R01", ctx, {"lines": f"N9:{sym}:BUY:2:{price}", "picked": "N9", "order_date": new.trade_date})
    got = rows(res)
    assert got and all(not r["pickable"] for r in got) and not any(r["key"] == "N9" for r in got)
    mine = next(r for r in got if r["request_key"] == str(new.key))
    assert mine["request_label"] == f"R{new.request_no:04d}-01" and mine["symbol"] == sym and mine["status"]
    assert res.meta["order_date"] == new.trade_date.isoformat() and "조회만 해요" in res.meta["request_lock"]
    assert res.meta["view_only"].startswith("주문지 ") and f"{later:%Y%m%d}" in res.meta["request_lock"]
    s = run_tx("STP1210R02", ctx, {"lines": f"N9:{sym}:BUY:2:{price}", "picked": "N9", "order_date": new.trade_date})
    assert s.meta["picked"] == "0건" and "조회만 해요" in s.meta["verdict"]     # 묶음 검증도 체크한 줄 없이


def test_price_conditions_fill_the_limit_price_from_the_market(ctx):
    from ministp.queries import last_closes, ref_price
    from ministp.ticks import round_to_tick
    state = approval.account_state(ctx.books, ctx.today)
    _, sym, price = cash_and_price(ctx)
    lines = f"N1:{sym}:BUY:1:현재가,N2:{sym}:BUY:1:상한가,N3:{sym}:BUY:1:하한가,N4:{sym}:BUY:1:,N5:{sym}:BUY:1:{price}"
    assert [d.basis for d in parse_lines(lines)] == ["현재가", "상한가", "하한가", "", ""]
    got = {r["key"]: r for r in rows(run_tx("STP1210R01", ctx, {"lines": lines}))}
    base = ref_price(ctx.books, sym, *reversed(last_closes(ctx.books.ledger)))[0]
    kind = state.instruments[sym].asset_type
    assert got["N1"]["limit_price"] == round_to_tick(state.prices[sym], kind, up=False)
    assert got["N2"]["limit_price"] == round_to_tick(base * 1.3, kind, up=False) > base
    assert got["N3"]["limit_price"] == round_to_tick(base * 0.7, kind, up=True) < base
    assert [got[k]["kind"] for k in ("N1", "N2", "N3", "N4", "N5")] == \
        ["지정가(현재가)", "지정가(상한가)", "지정가(하한가)", "시장가", "지정가"]
    assert got["N4"]["limit_price"] is None and got["N1"]["price_now"] == state.prices[sym]
    with pytest.raises(TxError):
        parse_lines(f"N1:{sym}:BUY:-1:현재가")


def test_a_request_freezes_the_price_the_condition_named(sample, conn, ctx):
    client = writer(sample)
    _, sym, _ = cash_and_price(ctx)
    r = client.post("/api/action/STP1210U01", json={"params": {"lines": f"N1:{sym}:BUY:1:하한가", "picked": "N1"}})
    assert r.status_code == 200, r.json()
    new = max(approval.requests(conn, account_id=DEFAULT_ACCOUNT), key=lambda x: x.key)
    assert new.lines[0].limit_price and new.lines[0].limit_price > 0      # 요청에는 그때 정한 지정가가 남아요
    import datetime as dt
    r = client.post("/api/action/STP1210U01", json={"params": {"lines": f"N1:{sym}:BUY:1:하한가", "picked": "N1",
                                                               "order_date": str(sample.last_day - dt.timedelta(days=1))}})
    assert r.status_code == 400 and "지났어요" in r.json()["error"]


def test_buttons_lock_with_the_reason_for_someone_without_the_right(ctx):
    _, sym, price = cash_and_price(ctx)
    lines = f"N1:{sym}:BUY:1:{price}"
    with audit.acting_as("UI", "kim.trader"):       # 작성만 있는 사람: 결재 요청은 되고 승인하고 전송은 잠겨요
        res = run_tx("STP1210R01", ctx, {"lines": lines, "picked": "N1"})
    assert res.meta["request_lock"] == "" and "주문 승인 권한이 없어요" in res.meta["send_lock"]
    with audit.acting_as("UI", "nobody"):
        res = run_tx("STP1210R01", ctx, {"lines": lines, "picked": "N1"})
    assert "주문 작성 권한이 없어요" in res.meta["request_lock"] == res.meta["send_lock"]
    with audit.acting_as("UI", "kim.trader"):
        pending = run_tx("STP5100R01", ctx, {"status": "PENDING"})
        some = next(r["request_key"] for r in rows(pending) if r["order_type"] == "SINGLE")
        res = run_tx("STP5100R01", ctx, {"status": "PENDING", "picked": some})
    assert "주문 승인 권한이 없어요" in res.meta["approve_lock"] and res.meta["cancel_lock"] == ""
    with audit.acting_as("UI", "lee.fin"):          # 남의 요청은 취소할 수 없어요
        res = run_tx("STP5100R01", ctx, {"status": "PENDING", "picked": some})
    assert res.meta["approve_lock"] == "" and "작성자만" in res.meta["cancel_lock"]


def test_approving_checks_the_set_and_the_limit_of_the_approver(ctx):
    pending = rows(run_tx("STP5100R01", ctx, {"status": "PENDING"}))
    basket = [r for r in pending if r["order_type"] == "BASKET"]
    assert len(basket) == 1 and all(r["together"] == "선택 안 함" for r in pending)
    bk = basket[0]                     # 바스켓은 한 행: 줄 수와 "외 N종목", 금액은 줄 합계
    assert bk["line_count"] == 2 and bk["instrument_name"].endswith("외 1종목") and bk["request_no"] == 4
    lines = rows(run_tx("STP5100R04", ctx, {"request_key": bk["request_key"]}))
    assert [r["line_no"] for r in lines] == [1, 2] and bk["amount"] == sum(r["amount"] for r in lines)
    assert all(r["send_outcome"] is None for r in lines)
    wide = run_tx("STP5101R01", ctx, {"request_key": bk["request_key"]})   # 딸린 화면: 같은 줄에 요청 안 비중
    assert [r["line_no"] for r in rows(wide)] == [1, 2] and round(sum(r["share"] for r in rows(wide)), 2) == 1
    (head,) = wide.datasets["head"].records()
    assert (head["request_key"], head["order_type"], head["line_count"], head["total"], head["sent"]) == (
        bk["request_key"], "바스켓", 2, bk["amount"], "0 / 2")
    assert head["people"].endswith("→ 승인 전")
    res = run_tx("STP5100R01", ctx, {"status": "PENDING", "picked": bk["request_key"]})
    assert [r["together"] for r in rows(res) if r["order_type"] == "BASKET"] == ["통과"]
    with audit.acting_as("UI", "lee.fin"):
        mine = run_tx("STP5100R02", ctx, {"status": "PENDING", "picked": bk["request_key"]})
    limit_row = rows(mine)[-1]
    assert limit_row["item"] == "내 승인 한도" and "lee.fin" in limit_row["detail"] and limit_row["ok"] is True
    nothing = run_tx("STP5100R01", ctx, {"status": "PENDING"})
    assert nothing.meta["approve_lock"] == "결재 대기 요청을 체크하세요"


def test_the_rights_screen_shows_today_and_the_history(ctx):
    users = {r["user_id"]: r for r in rows(run_tx("STP5200R01", ctx, {}))}
    assert users["lee.fin"]["rights"] == "3개" and users["lee.fin"]["dept"] == "재무팀"
    assert users["lee.fin"]["right_parts"]["rows"] == [["개발 요청", "모든 계좌", "", ""],      # 샘플 개발 요청 (R-158)
                                                      ["주문 승인", "모든 계좌", "5,000,000", "Y"],
                                                      ["주문 작성", "모든 계좌", "", ""]]
    assert users["lee.fin"]["roles"] == "1개" and users["lee.fin"]["role_parts"]["rows"] == [["P03", "재무·회계"]]
    assert users[ME]["me"] is True
    hist = rows(run_tx("STP5200R02", ctx, {"user_id": "choi.cfo"}))
    assert [(r["right_code"], r["granted"], r["state"]) for r in hist] == \
        [("DEV_RELEASE", "부여", "적용 중"), ("ORDER_APPROVE", "부여", "적용 중"), ("SYS_ADMIN", "부여", "적용 중"),
         ("RIGHTS_ADMIN", "부여", "적용 중")]   # 나중에 준 것부터 (배포 승인은 샘플 마지막 날)
    with audit.acting_as("UI", "kim.trader"):
        assert "권한 관리 권한이 없어요" in run_tx("STP5200R01", ctx, {}).meta["admin_lock"]


def test_a_request_from_the_screen_goes_through_the_same_function_and_is_audited(sample, conn, ctx):
    client = writer(sample)
    _, sym, price = cash_and_price(ctx)
    lines = f"N1:{sym}:BUY:1:{price},N2:{sym}:BUY:1:{price}"
    before = len(approval.requests(conn, account_id=DEFAULT_ACCOUNT))
    r = client.post("/api/action/STP1210U01", json={"params": {"lines": lines, "picked": "N2"}})
    assert r.status_code == 200, r.json()
    assert "단건 1건을 결재 요청했어요" in r.json()["message"]
    made = approval.requests(conn, account_id=DEFAULT_ACCOUNT)
    assert len(made) == before + 1
    new = max(made, key=lambda x: x.key)
    assert f"요청 {new.request_no}" in r.json()["message"]
    assert (new.status, new.created_by, new.order_type, new.lines[0].symbol) == ("PENDING", ME, "SINGLE", sym)
    row = audit.rows(conn, limit=1, action="ORDER_REQUEST")[0]
    assert (row.channel, row.actor, row.detail["tx"]) == ("UI", ME, "STP1210U01")
    # 승인과 반려는 체크한 요청으로. 본인 요청이라도 셀프 승인 허용이 있으면 돼요
    r = client.post("/api/action/STP5100U01", json={"params": {"picked": str(new.key)}})
    assert r.status_code == 200, r.json()
    assert approval.requests(conn, keys=[new.key])[0].status == "APPROVED"


def test_a_locked_button_pressed_anyway_is_refused_by_the_same_check(sample, conn, ctx, monkeypatch):
    client = writer(sample)
    basket = next(r for r in approval.requests(conn, account_id=DEFAULT_ACCOUNT, statuses=("PENDING",))
                  if r.created_by == "kim.trader" and r.order_type == "BASKET")
    monkeypatch.setattr(audit, "os_user", lambda: "kim.trader")   # 작성만 있는 사람이 승인을 누르면
    r = client.post("/api/action/STP5100U01", json={"params": {"picked": str(basket.key)}})
    # 두 층 (R-155): 운용역 그룹은 주문 결재 화면이 조회뿐이라 화면 권한이 먼저 막아요 (결재 권한도 없어요)
    assert r.status_code == 400 and "STP-5100의 처리 권한이 없어요" in r.json()["error"]
    assert "ORDER_APPROVE" not in approval.rights_of(conn, "kim.trader", None, sample.last_day)
    refused = audit.rows(conn, limit=1, action="ORDER_APPROVE", outcome="REFUSED")[0]
    assert (refused.channel, refused.actor) == ("UI", "kim.trader")
    assert approval.requests(conn, keys=[basket.key])[0].status == "PENDING"
    monkeypatch.setattr(audit, "os_user", lambda: ME)
    r = client.post("/api/action/STP5100U01", json={"params": {"picked": "x-1"}})
    assert r.status_code == 400 and "요청 번호는" in r.json()["error"]


def test_mixed_basket_and_single_lines_are_refused(sample, ctx):
    client = writer(sample)
    _, sym, price = cash_and_price(ctx)
    r = client.post("/api/action/STP1210U01", json={"params": {
        "lines": f"N1:{sym}:BUY:1:{price}:BK,N2:{sym}:BUY:1:{price}", "picked": "N1,N2"}})
    assert r.status_code == 400 and "바스켓 줄끼리" in r.json()["error"]


def test_approval_buttons_do_not_wait_for_the_writer_lock(sample, conn, ctx):
    from ministp.ops import acquire_writer
    client = writer(sample)
    _, sym, price = cash_and_price(ctx)
    with psycopg.connect(URL, autocommit=True) as held:      # run이 떠 있는 것처럼 작성자 잠금을 잡아 둬요
        acquire_writer(held)
        r = client.post("/api/action/STP1210U01", json={"params": {"lines": f"N1:{sym}:BUY:1:{price}", "picked": "N1"}})
        assert r.status_code == 200, r.json()
        r = client.post("/api/action/STP4600U01", json={"params": {"name": "메모"}})
        assert r.status_code == 400 and "run" in r.json()["error"]       # 원장 쪽 처리는 여전히 기다려요


def test_the_screens_sit_in_the_new_area_and_split_as_drawn():
    screens = load_screens()
    left, right, below = split_sides(screens["STP-1210"])
    assert [g.id for g in left] == ["lines"] and [g.id for g in right] == ["set"] and below == []   # 이력은 블로터·STP-5101(12/6)
    left, right, below = split_sides(screens["STP-1230"])           # 장부 배분 주문: 오른쪽 맨 위에 장부 배분
    assert [g.id for g in left] == ["lines"] and [g.id for g in right] == ["books", "set"] and below == []
    left, right, _ = split_sides(screens["STP-5100"])
    assert [g.id for g in left] == ["requests"] and [g.id for g in right] == ["set", "lines", "books"]   # 결재·전송 이력은 STP-5101로, 장부 배분(R-120)
    assert screens["STP-1310"].grids[1].handoff["screen"] == "STP-1210"


def test_the_basket_hands_its_lines_to_the_order_screen(ctx):
    plan = run_tx("STP1310R02", ctx, {"amount": 3_000_000, "side": "BUY", "basis": "현재가 지정가"})
    lines = [r["line"] for r in rows(plan) if r["line"]]
    assert lines and all(x.endswith(":BK") for x in lines)
    keyed = ",".join(f"N{i}:{x}" for i, x in enumerate(lines, 1))
    assert {d.group for d in parse_lines(keyed)} == {"BK"}


def test_the_order_account_combo_lists_only_accounts_the_user_may_order_on(sample, conn):
    # 12/6 사용자: 주문 계좌 콤보는 본인이 주문 작성 권한이 있는 계좌만. 페이지가 계좌마다 내 권한을 받아요
    screens = load_screens()
    for sid in ("STP-1210", "STP-1230"):
        assert next(c for c in screens[sid].conditions if c.type == "account").right == "ORDER_WRITE"
    def page_accounts():
        client = writer(sample)
        data = json.loads(re.search(r'<script id="stpui-data" type="application/json">(.*?)</script>',
                                    client.get("/screen/STP-1210").text, re.S).group(1))
        return {a["account_id"]: a["rights"] for a in data["accounts"]}
    before = page_accounts()
    assert before and all("ORDER_WRITE" in r for r in before.values())
    other = sorted(before)[-1]
    with audit.acting_as("UI"):      # 화면을 띄운 사람(권한 관리자)이 자기 권한을 이 계좌에서만 거둬요
        approval.grant(conn, ME, "ORDER_WRITE", sample.last_day, account_id=other, revoke=True, reason="시험: 회수")
    try:
        after = page_accounts()
        assert "ORDER_WRITE" not in after[other] and all("ORDER_WRITE" in r for a, r in after.items() if a != other)
    finally:
        with audit.acting_as("UI"):
            approval.grant(conn, ME, "ORDER_WRITE", sample.last_day, account_id=other, reason="시험: 되돌림")


def test_the_top_bar_names_the_acting_user(sample):
    client = writer(sample)
    data = json.loads(re.search(r'<script id="stpui-data" type="application/json">(.*?)</script>',
                                client.get("/screen/STP-5200").text, re.S).group(1))
    assert {k: data["user"][k] for k in ("id", "name", "roles", "admin", "enforced", "login")} == \
        {"id": ME, "name": "이 PC 사용자", "roles": ["P01 관리자"], "admin": True, "enforced": True, "login": False}


def test_a_symbol_picked_from_the_master_is_registered_when_requested(sample, conn, ctx):
    """R-115 (12/4): 샘플 DB처럼 마스터 파일 폴더가 없어도 적재해 둔 마스터 이력에서 종목을 찾고, 결재 요청하면 그때 등록해요."""
    found = {r["symbol"]: r for r in rows(run_tx("STP1300R03", ctx, {}))}
    assert found["005930"]["found_in"] == "원장"
    assert found["900060"]["found_in"].startswith("종목 마스터 ") and found["900060"]["asset_type"] == "STOCK"
    assert found["900050"]["asset_type"] == "ETN" and "900040" not in found   # ETN도 다루고(R-163), 상장폐지는 빠져요
    assert conn.execute("select 1 from instruments where symbol = '900060'").fetchone() is None
    client = writer(sample)
    r = client.post("/api/action/STP1210U01", json={"params": {"lines": "N1:900060:BUY:1:10000", "picked": "N1"}})
    assert r.status_code == 200, r.json()
    assert conn.execute("select name, market, asset_type from instruments where symbol = '900060'").fetchone() == (
        "샘플에너지", "KOSDAQ", "STOCK")
    r = client.post("/api/action/STP1210U01", json={"params": {"lines": "N1:900050:BUY:1:10000", "picked": "N1"}})
    assert r.status_code == 200, r.json()                            # R-163: ETN도 마스터에서 요청하면 등록돼요
    assert conn.execute("select asset_type from instruments where symbol = '900050'").fetchone() == ("ETN",)
