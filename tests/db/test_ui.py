"""STP-UI on a sample database: definitions, transactions, the API and the read-only guarantee."""
import datetime as dt
import os
from pathlib import Path

import pytest

from ministp import __main__ as cli
from ministp import ai_ops
from ministp.sample import build_sample
from ministp.store import erd
from ministp.ui import app as ui_app
from ministp.ui.definitions import Column, DefinitionError, load_screens, validate
from ministp.ui.spec import all_docs
from ministp.ui.transactions import TxContext, output_problems

psycopg = pytest.importorskip("psycopg")
pytest.importorskip("fastapi")
pytest.importorskip("httpx")
from fastapi.testclient import TestClient  # noqa: E402

from db.test_ops import CAL, FEES  # noqa: E402

URL = os.environ.get("MINISTP_TEST_DATABASE_URL")
pytestmark = [pytest.mark.db, pytest.mark.skipif(not URL, reason="MINISTP_TEST_DATABASE_URL not set")]
DOCS = Path(__file__).resolve().parents[2] / "docs" / "screens"


@pytest.fixture(scope="module")
def sample():
    with psycopg.connect(URL, autocommit=True) as c:
        s = build_sample(c, CAL, FEES, days=8, seed=5)
    return s


@pytest.fixture
def conn(sample):
    with psycopg.connect(URL, autocommit=True) as c:
        yield c


@pytest.fixture
def client(sample):
    app = ui_app.create_app(URL, calendar=CAL, fees=FEES, today=sample.last_day, allowed_hosts=["testserver"])
    return TestClient(app)


def test_shipped_definitions_match_the_schema(conn):
    assert validate(load_screens(), erd.read_catalog(conn, "public")) == []


def test_every_grid_column_comes_from_its_transaction(conn, sample, tmp_path):
    from fake_dart import FakeDart, filings_near
    from ministp import audit
    ctx = TxContext(conn, CAL, FEES, sample.last_day, dart_key="K", dart_dir=tmp_path,
                    dart_download=FakeDart(filings_near(sample.last_day)))
    # 계좌가 하나인 샘플에는 그룹 주문이 없어요 (그 그리드는 test_ui_accounts의 세 계좌 샘플에서 확인)
    with audit.acting_as("UI"):     # 화면 서버처럼 이 PC 사용자로 (AI 작업함은 보는 사람의 권한만큼 보여요)
        # 샘플에는 단기금융 계약·자산현황 회차도 없어요 (그 그리드는 test_term_products의 화면 시험에서 확인)
        assert output_problems(load_screens(), ctx) == ["STP-1280 moves: 마스터 contracts에 행이 없어 확인하지 못했어요",
                                                        "STP-1280 groups: 마스터 rounds에 행이 없어 확인하지 못했어요",
                                                        "STP-1320 members: 마스터 groups에 행이 없어 확인하지 못했어요"]


def test_committed_screen_docs_are_current(conn):
    fresh = all_docs(load_screens(), erd.build_catalog(conn, erd.schema_sql()))
    for name, text in fresh.items():
        path = DOCS / name
        assert path.exists() and path.read_text(encoding="utf-8") == text, \
            f"docs/screens/{name}가 오래됐어요: python scripts/gen_screen_docs.py 로 다시 만들어 주세요"


def test_ui_connection_cannot_write(sample):
    with ui_app.connect_read_only(URL) as c:
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            c.execute("insert into ledger_events (event_type, payload, account_id) values ('X', '{}', 'A0001')")


def test_server_refuses_to_start_when_a_screen_drifts_from_the_schema(sample, monkeypatch):
    screens = load_screens()
    screens["STP-3100"].grids[0].columns.append(Column("gone", "ledger_events.gone"))
    monkeypatch.setattr(ui_app, "load_screens", lambda: screens)
    with pytest.raises(DefinitionError, match="ledger_events.gone"):
        ui_app.create_app(URL, calendar=CAL, fees=FEES)


def test_every_page_carries_what_the_jump_box_can_open(client, conn):
    """바로 가기 창(Ctrl+K): 모든 화면과, 화면을 열 수 있는 코드(종목)의 목록이 어느 페이지에나 실려요."""
    import json
    import re
    for path in ("/", "/screen/STP-2100"):
        data = json.loads(re.search(r'<script id="stpui-data" type="application/json">(.*?)</script>',
                                    client.get(path).text, re.S).group(1))
        assert [m["id"] for m in data["menu"]] == list(load_screens())
        (jump,) = data["jump"]
        assert jump["name"] == "symbol" and {t["id"]: t["param"] for t in jump["into"]} == {
            "STP-1300": "symbol", "STP-3100": "symbol", "STP-3200": "symbol"}
    listed = client.post(f"/api/tx/{jump['tx']}", json={"params": {}}).json()["datasets"]["main"]
    assert {jump["value"], jump["shows"]} <= set(listed["columns"])     # what the box matches on and shows
    at = listed["columns"].index(jump["value"])
    books = {r[0] for r in conn.execute("select symbol from instruments")}
    seen = {r[at] for r in listed["rows"]}
    # 원장 종목과, 원장 밖이지만 적재해 둔 종목 마스터에 있는 사용 중 상품 유형 (마스터 파일 폴더가 없는 샘플 DB, R-115 12/4)
    # R-163: 리츠(900030)는 주식, ETN(900050)도 다뤄요
    assert books <= seen and seen - books == {"900010", "900020", "900030", "900050", "900060"}
    for t in jump["into"]:                                                # each target opens for that code
        screen = load_screens()[t["id"]]
        assert any(c.name == t["param"] and c.lookup == "symbol" for c in screen.conditions)
        assert client.get(f"/screen/{t['id']}?{t['param']}={listed['rows'][0][at]}").status_code == 200
    assert "openJump" in client.get("/static/stpui.js").text


def test_every_page_carries_the_menu_tree_and_a_screen_its_place_in_it(client, conn):
    """왼쪽 메뉴트리: 분류(대분류 > 중분류 > 화면)가 어느 페이지에나 실리고, 화면은 자기 분류를 알아요."""
    import json
    import re

    def data(path):
        return json.loads(re.search(r'<script id="stpui-data" type="application/json">(.*?)</script>',
                                    client.get(path).text, re.S).group(1))
    home, page = data("/"), data("/screen/STP-3200")
    assert home["tree"] == page["tree"] and home["path"] == [] and page["path"] == ["원장·회계", "분개"]
    assert sorted(s["id"] for a in home["tree"] for g in a["groups"] for s in g["screens"]) == sorted(
        i for i in load_screens() if i.endswith("0"))                    # a 딸린 화면 hangs from its parent instead
    sub = data("/screen/STP-7101")
    assert sub["parent"] == {"id": "STP-7100", "title": "종목정보"} and page["parent"] is None
    assert sub["path"] == ["시장 데이터", "종목"] and "crumbLine" in client.get("/static/stpui.js").text
    script, index = client.get("/static/stpui.js").text, all_docs(load_screens(), erd.read_catalog(conn, "public"))
    assert "DATA.tree" in script and 'class: "tree"' in script
    assert "| **3 원장·회계**" in index["README.md"] and "| 32 분개 | [STP-3200](STP-3200.md) 분개 조회 |" in index["README.md"]
    assert "분류: 원장·회계 > 분개" in index["STP-3200.md"]
    assert "[STP-7100](STP-7100.md) 종목정보 (딸린 화면 [STP-7101](STP-7101.md) 마스터 적재 이력, [STP-7102](STP-7102.md) 채권 현금흐름)" in index["README.md"]
    assert "딸린 화면: [STP-7100](STP-7100.md)에서 들어와요" in index["STP-7101.md"]


def test_server_refuses_to_start_when_a_screen_has_no_place_in_the_classification(sample, monkeypatch):
    from ministp.ui.definitions import load_menu
    menu = [a for a in load_menu() if a.id != "3"]
    monkeypatch.setattr(ui_app, "load_menu", lambda: menu)
    with pytest.raises(DefinitionError, match="STP-3100 원장 조회: 대분류 3이 menu.yaml에 없어요"):
        ui_app.create_app(URL, calendar=CAL, fees=FEES)


def test_screen_page_carries_the_resolved_definition(client):
    r = client.get("/screen/STP-3200")
    assert r.status_code == 200 and 'id="stpui-data"' in r.text
    assert "차변 금액" in r.text                       # label taken from the DB comment
    assert "차변 금액" not in client.get("/screen/STP-3100").text   # the journal is not on the ledger screen
    assert r.headers["cache-control"] == "no-store"
    assert client.get("/screen/STP-0000").status_code == 404
    assert client.get("/static/stpui.js").status_code == 200


def test_event_trace_through_the_api_balances(client, conn):
    seq = conn.execute("select min(seq) from ledger_events where event_type = 'ExecutionEvent'").fetchone()[0]
    body = client.post("/api/tx/STP3200R02", json={"params": {"seq": seq}}).json()
    assert body["meta"]["balanced"] is True and set(body["datasets"]) == {"journal"}
    journal = body["datasets"]["journal"]
    rows = [dict(zip(journal["columns"], r)) for r in journal["rows"]]
    assert rows and sum(r["debit"] for r in rows) == sum(r["credit"] for r in rows)
    ledger = client.post("/api/tx/STP3100R02", json={"params": {"seq": seq}}).json()["datasets"]
    assert set(ledger) == {"event", "positions", "cash"} and len(ledger["positions"]["rows"]) == 1


def test_the_journal_list_counts_what_each_event_wrote_and_both_screens_open_on_one_event(client, conn):
    """STP-3200 왼쪽 목록: 분개를 만든 이벤트만, 전표 수와 분개 줄 수와 차변 합계와 함께. seq 조건은 다른 화면이 고른 이벤트로 열 때 써요."""
    listed = client.post("/api/tx/STP3200R01", json={"params": {}}).json()["datasets"]["main"]
    rows = [dict(zip(listed["columns"], r)) for r in listed["rows"]]
    want = conn.execute("select j.event_seq, count(distinct j.entry_id), count(*), sum(l.debit) from journal_entries j"
                        " join journal_lines l using (entry_id) group by 1 order by 1 desc").fetchall()
    assert [(r["seq"], r["entries"], r["lines"], r["amount"]) for r in rows] == [tuple(w) for w in want]
    assert max(r["entries"] for r in rows) == 4 and max(r["lines"] for r in rows) >= 5   # 평가는 주식 전표 둘 + 채권 전표 둘, 매도는 다섯 줄
    silent = conn.execute("select count(*) from ledger_events e where not exists"
                          " (select 1 from journal_entries j where j.event_seq = e.seq)").fetchone()[0]
    assert silent > 0 and len(rows) + silent == conn.execute("select count(*) from ledger_events").fetchone()[0]
    big = max(rows, key=lambda r: r["lines"])
    for tx in ("STP3200R01", "STP3100R01"):
        one = client.post(f"/api/tx/{tx}", json={"params": {"seq": big["seq"]}}).json()["datasets"]["main"]
        assert [r[one["columns"].index("seq")] for r in one["rows"]] == [big["seq"]]
    sells = client.post("/api/tx/STP3200R01", json={"params": {"event_type": "ExecutionEvent", "symbol": "005930"}})
    assert {r[1] for r in sells.json()["datasets"]["main"]["rows"]} == {"ExecutionEvent"}
    for sid in ("STP-3100", "STP-3200"):
        assert client.get(f"/screen/{sid}?seq={big['seq']}").status_code == 200


def test_the_t_accounts_of_every_event_balance_entry_by_entry(client, conn):
    """STP-3200 분개의 T계정 보기: 전표마다 차변 합계와 대변 합계가 같고, T에 놓이는 금액은 분개 줄 그대로예요."""
    grid = next(g for g in client.get("/api/screen/STP-3200").json()["grids"] if g["id"] == "journal")
    t = grid["taccount"]
    assert grid["view"] == "taccount" and set(t.values()) <= {c["name"] for c in grid["columns"]}
    seen = 0
    for (seq,) in conn.execute("select seq from ledger_events order by seq").fetchall():
        ds = client.post("/api/tx/STP3200R02", json={"params": {"seq": seq}}).json()["datasets"]["journal"]
        lines = [dict(zip(ds["columns"], r)) for r in ds["rows"]]
        entries = {}
        for ln in lines:
            assert (ln[t["debit"]] == 0) != (ln[t["credit"]] == 0)          # a line sits on one side of its T
            entries.setdefault(ln[t["entry"]], []).append(ln)
        for entry_id, mine in entries.items():
            assert sum(ln[t["debit"]] for ln in mine) == sum(ln[t["credit"]] for ln in mine), (seq, entry_id)
            want = conn.execute("select account_code, debit, credit from journal_lines where entry_id = %s"
                                " order by line_id", (entry_id,)).fetchall()
            assert sorted((ln[t["account"]], ln[t["debit"]], ln[t["credit"]]) for ln in mine) == sorted(want)
        seen += len(entries)
    assert seen == conn.execute("select count(*) from journal_entries").fetchone()[0] > 0


def test_values_are_json_ready(client, sample):
    nav = client.post("/api/tx/STP2200R01", json={"params": {}}).json()
    assert nav["meta"] == {"clean_streak": sample.streak, "gate_days": 10, "gate_sell": nav["meta"]["gate_sell"]}
    first = dict(zip(nav["datasets"]["main"]["columns"], nav["datasets"]["main"]["rows"][0]))
    assert first["nav_per_1000"] == 1000 and isinstance(first["date"], str)


def test_bad_requests_get_a_plain_message(client):
    r = client.post("/api/tx/STP3300R01", json={"params": {"x": 1}})
    assert r.status_code == 400 and "없는 조회조건" in r.json()["error"]
    for tx in ("STP3100R02", "STP3200R02"):
        r = client.post(f"/api/tx/{tx}", json={"params": {"seq": 999999}})
        assert r.status_code == 400 and "999999" in r.json()["error"]


def test_only_local_hosts_are_answered(sample):
    app = ui_app.create_app(URL, calendar=CAL, fees=FEES, today=sample.last_day)
    assert TestClient(app).get("/").status_code == 400                   # Host: testserver
    assert TestClient(app, base_url="http://127.0.0.1").get("/").status_code == 200


def test_spec_page_is_generated(client):
    r = client.get("/spec/STP-2100")
    assert r.status_code == 200 and r.text.startswith("# STP-2100 일일 대사 결과")


def test_sample_today_is_the_last_booked_day(sample):
    assert ui_app.sample_today(URL)() == sample.last_day


def test_ui_command_serves_on_localhost(sample, capsys):
    served = []
    assert cli._ui(URL, {}, CAL, FEES, sample=False, port=9999, serve=served.append) == 0
    assert served and "http://127.0.0.1:9999" in capsys.readouterr().out
    assert cli.ui_database_url(URL, {"MINISTP_UI_DATABASE_URL": "postgresql:///ro"}, False) == "postgresql:///ro"
    assert "ministp_sample" in cli.ui_database_url(URL, {}, True)
    assert isinstance(sample.last_day, dt.date)


def _check(client, **params):
    body = client.post("/api/tx/STP1300R02", json={"params": params}).json()
    return body["meta"]["ok"], dict(zip(body["datasets"]["main"]["columns"], body["datasets"]["main"]["rows"][0]))


def test_order_capacity_boundary_is_the_order_checks_boundary(client):
    caps = client.post("/api/tx/STP1300R01", json={"params": {}}).json()["datasets"]["main"]
    first = dict(zip(caps["columns"], caps["rows"][0]))
    sym, most, sellable = first["symbol"], first["max_buy_qty"], first["sellable_qty"]
    ok, row = _check(client, symbol=sym, side="BUY", qty=most)
    assert ok and row["required_cash"] <= row["available_cash"]
    ok, row = _check(client, symbol=sym, side="BUY", qty=most + 1)
    assert not ok and row["reason"] == "INSUFFICIENT_CASH"
    assert _check(client, symbol=sym, side="SELL", qty=sellable)[0]
    ok, row = _check(client, symbol=sym, side="SELL", qty=sellable + 1)
    assert not ok and row["reason"] == "SHORT_SELL"


def test_order_capacity_uses_the_limit_price_and_checks_ticks(client):
    ok, row = _check(client, symbol="005930", side="BUY", qty=1, limit_price=60_000)
    assert ok and row["ref_price"] == 60_000 and row["ref_source"] == "지정가"
    ok, row = _check(client, symbol="005930", side="BUY", qty=1, limit_price=60_050)
    assert not ok and row["reason"] == "BAD_TICK"


def test_order_capacity_says_no_on_a_closed_day(sample):
    """The screen and the order path share one check, so the screen also knows the market is closed."""
    day = sample.last_day
    while CAL.is_business_day(day):
        day += dt.timedelta(days=1)
    app = ui_app.create_app(URL, calendar=CAL, fees=FEES, today=day, allowed_hosts=["testserver"])
    ok, row = _check(TestClient(app), symbol="005930", side="BUY", qty=1, limit_price=60_000)
    assert not ok and row["reason"] == "NOT_BUSINESS_DAY" and "영업일" in row["reason_text"]


def test_order_capacity_needs_a_known_symbol(client):
    r = client.post("/api/tx/STP1300R02", json={"params": {"symbol": "999999", "side": "BUY", "qty": 1}})
    assert r.status_code == 400 and "종목 마스터에 없는 종목코드예요: 999999" in r.json()["error"]   # 적재 이력에서 찾아요
    r = client.post("/api/tx/STP1300R02", json={"params": {"qty": 1}})
    assert r.status_code == 400 and "종목코드" in r.json()["error"]


def test_order_capacity_reads_symbols_not_held_from_the_market_master(sample, tmp_path):
    """R-115: 주문가능 판단은 원장에 없는 종목도 종목 마스터의 기준가로 판단해요 (DB에는 쓰지 않아요)."""
    from ministp import master
    from ministp.instruments import Market
    from unit.test_master import KOSDAQ, downloads, line
    master.fetch(tmp_path, sample.last_day, dt.datetime.combine(sample.last_day, dt.time(8)),
                 downloads(kospi=[line(Market.KOSPI, "000660", "SK하이닉스", base_price=180_000)], kosdaq=KOSDAQ))
    app = ui_app.create_app(URL, calendar=CAL, fees=FEES, today=sample.last_day, allowed_hosts=["testserver"],
                            master_dir=tmp_path)
    r = TestClient(app).post("/api/tx/STP1300R02", json={"params": {"symbol": "000660", "side": "BUY", "qty": 1}})
    assert r.status_code == 200, r.text
    ds = r.json()["datasets"]["main"]
    row = dict(zip(ds["columns"], ds["rows"][0]))
    assert row["instrument_name"] == "SK하이닉스" and row["ref_price"] == 180_000 and row["ref_source"] == "마스터 기준가"


def test_the_symbol_finder_lists_the_whole_market_for_orders(sample, tmp_path):
    """R-115: 주문가능 판단과 바스켓의 종목 찾기는 원장 종목과 종목 마스터의 주권·ETF를 함께 보여 줘요."""
    from ministp import master
    from ministp.instruments import Market
    from ministp.ui.definitions import load_lookups, load_screens as screens
    from unit.test_master import KOSDAQ, downloads, line
    master.fetch(tmp_path, sample.last_day, dt.datetime.combine(sample.last_day, dt.time(8)),
                 downloads(kospi=[line(Market.KOSPI, "000660", "SK하이닉스", base_price=180_000),
                                  line(Market.KOSPI, "580001", "어느 ELW", group="EW")], kosdaq=KOSDAQ))
    app = ui_app.create_app(URL, calendar=CAL, fees=FEES, today=sample.last_day, allowed_hosts=["testserver"],
                            master_dir=tmp_path)
    ds = TestClient(app).post("/api/tx/STP1300R03", json={"params": {}}).json()["datasets"]["main"]
    rows = {r[0]: dict(zip(ds["columns"], r)) for r in ds["rows"]}
    assert rows["000660"]["found_in"] == f"종목 마스터 {sample.last_day}" and rows["000660"]["base_price"] == 180_000
    assert rows["069500"]["found_in"] == "원장" and "580001" not in rows       # ELW는 아직 다루지 않아요
    assert "247540" in rows and rows["247540"]["note"] == ""                    # 코스닥도
    s = screens()
    assert s["STP-1300"].conditions[0].lookup == "symbol" and load_lookups()["symbol"].tx == "STP1300R03"
    assert [g.edit["add"] for g in s["STP-1310"].grids if g.edit] == ["symbol"]


def test_db_head_moves_when_the_writer_records(sample, conn):
    with ui_app.connect_read_only(URL) as ro:
        before = ui_app.read_head(ro)
        conn.execute("insert into instruments (symbol, name, market, asset_type) values ('LIVE01', '테스트', 'KOSPI', 'ETF')")
        assert ui_app.read_head(ro) == before            # instruments are not on the head
        conn.execute("insert into oms_orders (client_id, trade_date, symbol, side, qty, account_id)"
                     " values ('LIVE-1', %s, 'LIVE01', 'BUY', 1, 'A0001')", (sample.last_day,))
        assert ui_app.read_head(ro)["orders"] == before["orders"] + 1
        # AI 작업자는 화면과 따로 돌아요: 일이 집히거나 끝나면 head가 움직여 STP-9100이 저절로 답을 보여요
        ai = ui_app.read_head(ro)["ai"]
        conn.execute("insert into ai_jobs (job_date, job_no, kind, screen_id, account_id, prompt, requested_by) values"
                     " (%s, (select coalesce(max(job_no), 0) + 1 from ai_jobs where job_date = %s), 'ASK', 'STP-9100',"
                     " 'A0001', '시험', 'x')", (sample.last_day, sample.last_day))
        job = ai_ops.jobs(conn, status="QUEUED")[0]
        assert ui_app.read_head(ro)["ai"] != ai
        ai = ui_app.read_head(ro)["ai"]
        assert ai_ops.claim(conn, "live-test").job_no == job.job_no
        assert ui_app.read_head(ro)["ai"] != ai
        ai_ops.finish(conn, ai_ops.get_job(conn, job.job_date, job.job_no), "FAILED", "시험", {}, "live-test")


def test_live_endpoint_is_an_event_stream(client):
    route = next(r for r in client.app.routes if getattr(r, "path", "") == "/api/live")
    assert "GET" in route.methods


# ---------- 알림 ----------

def test_notice_history_is_rebuilt_from_the_records_and_each_line_opens_its_row(client, conn, sample):
    """Nothing is stored for a notice: the list comes from the ledger, the broker's answers and the recon runs."""
    from ministp.ui import notices
    got = client.get("/api/notices?limit=200").json()["notices"]
    assert got and [n["at"] for n in got] == sorted((n["at"] for n in got), reverse=True)
    assert len({n["id"] for n in got}) == len(got)
    kinds = {n["kind"] for n in got}
    assert {"체결", "주문", "마감", "대사"} <= kinds
    for screen in {n["screen"] for n in got}:          # a click always lands on a screen that exists
        assert client.get(f"/api/screen/{screen}").status_code == 200
    fill = next(n for n in got if n["kind"] == "체결" and "row" in n["params"])
    client_id = fill["params"]["row"]
    qty = conn.execute("select qty from oms_orders where client_id = %s", (client_id,)).fetchone()[0]
    assert fill["title"].endswith(f"/{qty:,}주") and fill["group"] == client_id
    # the order's latest fill says where the whole order stands: what the ledger holds for it
    last = max((n for n in got if n.get("group") == client_id), key=lambda n: int(n["id"][1:]))
    filled = conn.execute(
        "select sum((e.payload->>'qty')::bigint) from ledger_events e join oms_order_acks a"
        " on e.payload->>'exec_id' like to_char(%s::date, 'YYYYMMDD') || '-' || a.order_no || '-%%'"
        " where e.event_type = 'ExecutionEvent' and a.client_id = %s", (fill["params"]["day"], client_id)).fetchone()[0]
    assert last["title"].endswith(f"체결 {filled:,}/{qty:,}주")
    daily = [n for n in got if n["kind"] == "대사"]
    runs = conn.execute("select count(distinct run_id) from recon_results r join broker_snapshots s"
                        " on s.snapshot_id = r.run_id where s.kind = 'DAILY_RECON'").fetchone()[0]
    assert len(daily) == min(runs, 200)
    with ui_app.connect_read_only(URL) as ro:
        assert notices.recent(ro, 200) == got           # the stream and the list are one builder


def test_notices_after_a_cursor_are_only_what_was_recorded_since(sample, conn):
    from ministp.ui import notices
    far = sample.last_day + dt.timedelta(days=60)       # a day no other test looks at
    with ui_app.connect_read_only(URL) as ro:
        cursor = notices.head_cursor(ro)
        assert notices.since(ro, cursor)[0] == []
        conn.execute("insert into oms_orders (client_id, trade_date, symbol, side, qty, limit_price, account_id)"
                     " values ('NOTE-1', %s, '069500', 'BUY', 4, 10000, 'A0001')", (far,))
        conn.execute("insert into oms_order_acks (client_id, outcome, detail) values ('NOTE-1', 'REJECTED', '주문가능금액 부족')")
        found, cursor = notices.since(ro, cursor)
        assert [(n["kind"], n["level"]) for n in found] == [("주문", "warn")]
        assert "접수 거부" in found[0]["title"] and "주문가능금액 부족" in found[0]["detail"]
        assert found[0]["params"] == {"day": far.isoformat(), "row": "NOTE-1"}
        assert found[0]["account"] == "A0001"           # every record is one account's (ERD v2.0)
        assert notices.since(ro, cursor)[0] == []        # said once

        def intraday(breaks):
            run = conn.execute("insert into broker_snapshots (date, kind, payload, account_id)"
                               " values (%s, 'INTRADAY_RECON', '{}', 'A0001') returning snapshot_id", (far,)).fetchone()[0]
            conn.execute("insert into recon_results (run_id, date, item, key, internal_value, broker_value, diff, status,"
                         " account_id) values (%s, %s, 'CASH_D0', '-', 100, %s, %s, %s, 'A0001')",
                         (run, far, 100 - breaks, breaks, "BREAK" if breaks else "MATCH"))
        # 장중 대사 runs all day: only a turn to a break, and back, is news
        intraday(0)
        found, cursor = notices.since(ro, cursor)
        intraday(1)
        turned, cursor = notices.since(ro, cursor)
        intraday(1)
        again, cursor = notices.since(ro, cursor)
        intraday(0)
        back, cursor = notices.since(ro, cursor)
        assert [n["title"] for n in turned] == ["장중 대사 불일치 1건"] and turned[0]["level"] == "warn"
        assert again == []
        assert [n["title"] for n in back] == ["장중 대사 다시 일치"]
        # 시세 (R-121): `run`이 남긴 급등락 기록이 알림이 되고, 누르면 실시간 잔고의 그 종목 줄로 가요
        conn.execute("insert into broker_snapshots (date, kind, payload, account_id) values (%s, 'PRICE_MOVE', %s, 'A0001')",
                     (far, psycopg.types.json.Jsonb({"at": f"{far}T10:05:00", "symbol": "069500", "price": 76_000,
                                                     "ref": 80_540, "ref_source": "전일 종가", "change_pct": -5.64,
                                                     "threshold": 5.0, "band": -1})))
        moved, cursor = notices.since(ro, cursor)
        assert [(n["kind"], n["level"], n["screen"], n["params"]) for n in moved] == \
            [("시세", "warn", "STP-1100", {"row": "069500"})]
        assert moved[0]["title"].endswith("급락 -5.64%") and "전일 종가 80,540원 대비" in moved[0]["detail"]
        assert notices.since(ro, cursor)[0] == []
        assert moved[0] in notices.recent(ro, 10_000)


# ---------- STP-7100 종목정보·STP-4300 거래 기준, STP-3400 예수금·결제 현황 ----------

def _rows(client, tx, params=None, dataset="main"):
    body = client.post(f"/api/tx/{tx}", json={"params": params or {}}).json()
    ds = body["datasets"][dataset]
    return [dict(zip(ds["columns"], r)) for r in ds["rows"]], body["meta"]


def test_instrument_master_holds_nothing_of_the_account_and_shows_the_rules_the_system_uses(client):
    registered, _ = _rows(client, "STP7100R01")          # 종목 찾기: the codes the books trade
    # reference data is the same whichever account is looked at: no holdings, no closes the books took
    assert set(registered[0]) == {"symbol", "instrument_name", "market", "asset_type", "sell_tax"}
    kospi_stock = next(r for r in registered if r["market"] == "KOSPI" and r["asset_type"] == "STOCK")
    assert kospi_stock["sell_tax"] == "0.2%"          # 0.05% 거래세 + 0.15% 농특세
    rows, _ = _rows(client, "STP7100R03")
    assert {r["master_match"] for r in rows if r["symbol"] in ("005930", "069500", "360750")} == {"MATCH"}
    assert all(r["opens"] == ("STP-1300" if r["registered"] else None) for r in rows)   # only a booked code opens 주문가능
    rules, _ = _rows(client, "STP7100R02", {"symbol": kospi_stock["symbol"]})
    by_item = {r["item"]: r["value"] for r in rules}
    assert (by_item["위탁수수료율"], by_item["증권거래세율"], by_item["농어촌특별세율"]) == ("0.015%", "0.05%", "0.15%")
    assert by_item["결제주기"] == "T+2" and by_item["2,000원 미만"] == "1원" and by_item["500,000원 이상"] == "1,000원"
    etf = next(r for r in registered if r["asset_type"] == "ETF")
    etf_rules, _ = _rows(client, "STP7100R02", {"symbol": etf["symbol"]})
    assert [(r["item"], r["value"]) for r in etf_rules if r["kind"] == "호가단위"] == [("2,000원 미만", "1원"), ("2,000원 이상", "5원")]
    assert {r["item"]: r["value"] for r in etf_rules}["증권거래세율"] == "0%"
    assert client.post("/api/tx/STP7100R02", json={"params": {"symbol": "999999"}}).status_code == 400
    screen = client.get("/api/screen/STP-7100").json()
    assert not any(c["name"] in ("qty", "book_cost", "last_close") for g in screen["grids"] for c in g["columns"])


# ---------- STP-7300 시세·지수 (R-119) ----------

def test_index_screen_reads_only_what_run_recorded(client, conn, sample):
    _, meta = _rows(client, "STP7300R01")
    assert "받은 지수 없음" in meta["day"]                  # 샘플에는 run 기록이 없어요
    # broker_snapshots is append-only: write on a day no other test reads, and open the screen on that day
    day = sample.last_day + dt.timedelta(days=3650)
    for at, kospi, prices in (("09:05", "2640.00", {"005930": 61_000}), ("09:10", "2650.12", {"005930": 61_500})):
        conn.execute("insert into broker_snapshots (date, kind, payload, account_id) values (%s, 'INDEX_QUOTE', %s, 'A0001'),"
                     " (%s, 'INTRADAY_PRICE', %s, 'A0001')",
                     (day, psycopg.types.json.Jsonb({"at": f"{day}T{at}:00", "failed": {"1001": "응답 없음"},
                                                     "indices": {"0001": {"value": kospi, "change": "-3.21",
                                                                          "rate": "-0.12"}}}),
                      day, psycopg.types.json.Jsonb({"at": f"{day}T{at}:00", "prices": prices, "failed": {}})))
    later = TestClient(ui_app.create_app(URL, calendar=CAL, fees=FEES, today=day, allowed_hosts=["testserver"]))
    rows, meta = _rows(later, "STP7300R01")
    assert meta["day"] == day.isoformat()
    by = {r["index_name"]: r for r in rows}
    assert (by["코스피"]["value"], by["코스피"]["change"], by["코스피"]["trend"]) == (2650.12, -3.21, [2640.0, 2650.12])
    assert by["코스피"]["state"] == "받는 중"                # 그날 15분 안에 받은 값
    assert by["코스닥"]["state"] == "못 받음" and by["코스닥"]["note"] == "응답 없음"
    (q,), _ = _rows(later, "STP7300R02")
    assert (q["symbol"], q["price"], q["trend"]) == ("005930", 61_500, [61_000, 61_500])
    assert q["change"] == q["price"] - q["close"] and q["close_day"] is not None
    _, before = _rows(client, "STP7300R01")                 # 그 전 날의 화면에는 여전히 없어요
    assert "받은 지수 없음" in before["day"]


# ---------- STP-7200 공시·기업 (R-118) ----------

def test_disclosure_screen_shows_dart_filings_company_and_financials_without_writing(sample, tmp_path):
    from fake_dart import FakeDart, filings_near
    fake = FakeDart(filings_near(sample.last_day))
    app = ui_app.create_app(URL, calendar=CAL, fees=FEES, today=sample.last_day, allowed_hosts=["testserver"],
                            dart_key="SECRET", dart_dir=tmp_path, dart_download=fake)
    client = TestClient(app)
    issuers, meta = _rows(client, "STP7200R01")
    assert all(r["asset_type"] != "ETF" for r in issuers) and "ETF" not in {r["symbol"] for r in issuers}
    assert issuers[0]["qty"] > 0 and meta["key"] == "있음" and "발행회사 공시 없음" in meta["etfs"]   # 보유 종목 먼저
    filings, meta = _rows(client, "STP7200R03", {"symbol": "005930"})
    assert [f["priority"] for f in filings] == ["보통", "낮음"]          # 배당 before 분기보고서
    assert filings[0]["category_name"] == "배당" and filings[0]["url"].startswith("https://dart.fss.or.kr/")
    assert filings[1]["correction"] == "기재정정"
    assert meta["hidden"].startswith("1건")                            # 대량보유 보고는 세기만
    every, _ = _rows(client, "STP7200R03", {"symbol": "005930", "all": True})
    assert len(every) == 3
    (corp,), _ = _rows(client, "STP7200R02", {"symbol": "005930"})
    assert corp["corp_cls"] == "유가증권" and corp["hm_url"].startswith("https://")
    fin, meta = _rows(client, "STP7200R04", {"symbol": "005930"})
    assert (fin[0]["item"], fin[0]["this"], fin[0]["change_rate"]) == ("매출액", 300_000_000, 20.0)   # 백만원, %
    assert meta["debt_ratio"] == "25.0%" and "연결" in meta["basis"]
    assert all("SECRET" not in u or "crtfc_key=SECRET" in u for u in fake.calls)
    bad = client.post("/api/tx/STP7200R03", json={"params": {"symbol": "069500"}})    # ETF: why, not a crash
    assert bad.status_code == 400 and "고유번호 목록에 없어요" in bad.text and "SECRET" not in bad.text


def test_disclosure_screen_without_a_key_says_why_and_the_rest_works(client):
    _, meta = _rows(client, "STP7200R01")
    assert meta["key"].startswith("없음")
    r = client.post("/api/tx/STP7200R02", json={"params": {"symbol": "005930"}})
    assert r.status_code == 400 and "MINISTP_DART_KEY" in r.text


def test_account_ladder_ends_at_the_cash_after_every_settlement(client):
    (acct,), _ = _rows(client, "STP3400R01")
    ladder, _ = _rows(client, "STP3400R02")
    pending, _ = _rows(client, "STP3400R03")
    assert [r["day_label"] for r in ladder[:3]] == ["D+0", "D+1", "D+2"]   # D+2까지는 결제가 없어도 보여요
    assert ladder[0]["cash_after"] == acct["cash_d0"] + ladder[0]["cash_in"] - ladder[0]["cash_out"]
    assert ladder[-1]["cash_after"] == acct["projected_cash"]
    assert acct["cash_d0"] + sum(p["amount"] for p in pending) == acct["projected_cash"]
    assert acct["receivables"] - acct["payables"] == sum(p["amount"] for p in pending)
    assert acct["unsettled"] == len(pending)
    assert all(p["settle_date"] > p["trade_date"] for p in pending)


def test_account_screen_never_carries_an_account_number(client):
    page = client.get("/screen/STP-3400").text
    body = client.post("/api/tx/STP3400R01", json={"params": {}}).text
    for text in (page, body):
        assert "account_no" not in text and "CANO" not in text


def test_reference_data_is_read_from_what_the_ledger_uses(client):
    fees, _ = _rows(client, "STP4300R01")
    assert {f["commission_rate"] for f in fees} == {"0.015%"} and {f["commission_unit"] for f in fees} == {10}
    rules, _ = _rows(client, "STP4300R02")
    assert [r["status"] for r in rules] == ["적용 중"] and rules[0]["cycle"] == "T+2"
    holidays, meta = _rows(client, "STP4300R04")
    assert [h["date"] for h in holidays] == [d.isoformat() for d in CAL.holidays]
    assert meta["until"] == CAL.verified_until.isoformat() == "2027-12-31"   # 휴장일이 확인된 날까지만
    ticks, _ = _rows(client, "STP4300R03")
    assert ticks[-2:] == [{"asset_type": "ETF", "price_from": 0, "price_below": 2_000, "tick": 1},
                          {"asset_type": "ETF", "price_from": 2_000, "price_below": None, "tick": 5}]



def test_journal_templates_show_each_event_types_entry_and_its_lines(client):
    templates, _ = _rows(client, "STP4500R01")
    codes = [t["code"] for t in templates]
    assert codes[:3] == ["JT-1001", "JT-1002", "JT-1003"] and codes == sorted(codes)   # 코드 순서 (12/12 다시 채번)
    buy = next(t for t in templates if t["case"] == "매수 체결")
    assert buy["event_type"] == "ExecutionEvent" and buy["kind_name"] == "체결" and buy["line_count"] == 3
    assert buy["event_name"] == "매수 체결" and len({t["event_name"] for t in templates}) == len(templates)
    lines, meta = _rows(client, "STP4500R02", {"code": buy["code"]})
    assert meta["case"] == "매수 체결" and meta["name"] == "매수 체결" and "JT-3001" in meta["note"]
    # 순번마다 차변 한 줄 | 대변 한 줄 (12/4 사용자): 대변이 모자란 순번은 오른쪽이 비어요
    assert [(r["seq"], r["d_code"], r["c_code"]) for r in lines] == [(1, "1100", "2010"), (2, "5030", None)]
    assert lines[0]["c_rule"] == "R-51" and lines[1]["c_amount"] is None
    sell = next(t for t in templates if t["case"] == "매도 체결, 이익")
    assert (sell["asset_name"], sell["market_name"], sell["purpose"]) == ("전체", "전체", "FVPL")
    _, meta = _rows(client, "STP4500R02", {"code": sell["code"]})
    assert "코스닥 주식 거래세 0.2%" in meta["tax"] and "ETF" in meta["tax"]
    etf = next(t for t in templates if t["code"] == "JT-6005")
    assert etf["asset_name"] == "ETF"
    lines, _ = _rows(client, "STP4500R02", {"code": "JT-6005"})
    assert "4050" in {r["c_code"] for r in lines}
    body = client.post("/api/tx/STP4500R02", json={"params": {"code": "JT-9999"}})
    assert "없는 분개 모형" in body.text


# ---------- 셀 표시 유형 (실시간 잔고) ----------

def test_holdings_are_valued_at_the_last_close_when_run_has_no_quotes(client, conn, sample):
    """R-68: `run`이 오늘 현재가를 남기지 않았으면 원장의 최근 종가로 평가해요. 예수금·결제 현황의 평가금액과 같은 값이에요."""
    from ministp.ledger import Ledger
    from ministp.ops import load_books
    from ministp.queries import Dataset, holdings_view, last_closes
    rows, meta = _rows(client, "STP1100R01")
    close_day, closes = last_closes(load_books(conn, CAL, FEES).ledger)
    assert rows and all(r["symbol"] in closes for r in rows)
    for r in rows:
        assert r["price"] == closes[r["symbol"]] and r["price_at"] == f"종가 {close_day:%m-%d}"
        assert r["market_value"] == r["qty"] * closes[r["symbol"]]
        assert r["unrealized_pnl"] == r["market_value"] - r["book_cost"]
        assert r["pnl_rate"] == f"{float(r['unrealized_pnl']) / float(r['book_cost']) * 100 + 0.0:+.2f}%"
    assert meta == {"basis": f"종가 {close_day:%m-%d}"}
    # 비중: 평가금액 ÷ 평가금액 합계
    total = sum(r["market_value"] for r in rows)
    assert sum(r["weight"] for r in rows) == pytest.approx(1, abs=0.001)
    assert all(r["weight"] == pytest.approx(r["market_value"] / total, abs=0.0001) for r in rows)
    account = _rows(client, "STP3400R01")[0][0]
    assert total == account["market_value"]

    # a holding the ledger has no price for yet (bought today, before the day's close) is left unvalued, not guessed
    bare = holdings_view(Dataset(("symbol", "qty", "book_cost"), (("999999", 3, 30_000),)), Ledger(CAL, FEES, {}))
    row = dict(zip(bare.columns, bare.rows[0]))
    assert row["price"] is row["market_value"] is row["unrealized_pnl"] is row["weight"] is None


def test_holdings_take_todays_quotes_and_say_which_price(conn, sample):
    """R-68: 오늘 받은 현재가가 종가보다 늦으면 현재가로. 목록 위 평가 기준은 가장 오래된 쪽을 말해요."""
    import datetime as dt
    from ministp.ops import load_books
    from ministp.queries import Dataset, holdings_view, last_closes, valuation_basis
    from ministp.quotes import Quote
    ledger = load_books(conn, CAL, FEES).ledger
    close_day, closes = last_closes(ledger)
    sym, other = sorted(closes)[:2]
    at = dt.datetime.combine(close_day + dt.timedelta(days=3), dt.time(10, 32))
    quotes = {sym: Quote(sym, closes[sym] + 100, at)}
    base = Dataset(("symbol", "qty", "book_cost"), ((sym, 2, 1_000), (other, 1, 1_000)))
    rows = [dict(zip(v.columns, r)) for v in [holdings_view(base, ledger, quotes, at)] for r in v.rows]
    assert rows[0]["price"] == closes[sym] + 100 and rows[0]["price_at"] == "10:32"
    assert rows[0]["market_value"] == 2 * (closes[sym] + 100)
    assert rows[1]["price"] == closes[other] and rows[1]["price_at"] == f"종가 {close_day:%m-%d}"
    assert valuation_basis(ledger, [sym, other], quotes, at) == f"종가 {close_day:%m-%d}"    # 섞이면 오래된 쪽
    assert valuation_basis(ledger, [sym], quotes, at) == "현재가 10:32"
    later = at + dt.timedelta(minutes=6)
    assert valuation_basis(ledger, [sym], quotes, later) == "현재가 10:32 · 갱신 멈춤"
    assert holdings_view(base, ledger, quotes, later).rows[0][4] == "10:32 갱신 멈춤"
    assert valuation_basis(ledger, [], quotes, at) == "가격 없음"


def test_close_trends_keep_the_last_days_only(conn, sample):
    from ministp.ops import load_books
    from ministp.queries import close_trends
    ledger = load_books(conn, CAL, FEES).ledger
    full, short = close_trends(ledger), close_trends(ledger, days=3)
    assert all(len(v) <= 3 for v in short.values())
    assert all(full[sym][-len(v):] == v for sym, v in short.items())


def test_holdings_screen_draws_the_badge_meter_and_the_lines_under_prices(client):
    screen = client.get("/api/screen/STP-1100").json()
    grid = next(g for g in screen["grids"] if g["id"] == "holdings")
    cols = {c["name"]: c for c in grid["columns"]}
    assert cols["instrument_name"]["display"] == "badge"
    assert cols["symbol"]["inside"] == cols["asset_type"]["inside"] == "instrument_name"
    assert cols["weight"]["display"] == "meter"
    # 가격 시각과 손익률은 열을 따로 차지하지 않고 가격·손익 칸 아래에 작게 적혀요
    assert cols["price"]["sub"] == "price_at" and cols["price_at"]["inside"] == "price"
    assert cols["unrealized_pnl"]["sub"] == "pnl_rate" and cols["pnl_rate"]["inside"] == "unrealized_pnl"
    # 평가 열 셋을 보이게 한 대신 최근 종가 추세 열을 뺐어요 (UI-02, UI-12)
    assert "trend" not in cols
    shown = [c["name"] for c in grid["columns"] if not c["inside"] and not c["hidden"]]
    assert shown == ["instrument_name", "qty", "price", "day_change", "market_value", "unrealized_pnl", "book_cost", "weight", "today_qty"]
    assert grid["meta"] == {"basis": "평가 기준"} and grid["totals"] == ["market_value", "unrealized_pnl", "book_cost"]
    assert grid["map"] is None      # 구성 지도는 뺐어요(11/26): 자산 유형별 줄과 비중 막대로 봐요
    mix = next(g for g in screen["grids"] if g["id"] == "mix")
    assert [c["name"] for c in mix["columns"]] == ["asset_type_name", "count", "market_value", "weight", "unrealized_pnl"]
    spec = client.get("/spec/STP-1100").text
    assert "배지 안에 표시" in spec and "칸 아래에 작게 표시" in spec


# ---------- 대사 달력 ----------

def test_recon_calendar_opens_on_the_latest_day_and_counts_the_gate(client, sample):
    days, meta = _rows(client, "STP2100R02")
    last = sample.last_day.isoformat()
    assert days[0]["date"] == last
    assert meta == {"clean_streak": sample.streak, "gate_left": max(0, 10 - sample.streak), "gate_sell": meta["gate_sell"], "selected": last}
    states = {r["state"] for r in days}
    assert "불일치(판단함)" in states and states <= {"일치", "불일치(판단함)", "휴장"}   # 샘플은 불일치를 모두 판단해 둬요
    # 오른쪽 상세는 달력의 한 칸이 가리키는 그날의 대사 결과
    judged = next(r for r in days if r["state"] == "불일치(판단함)")
    detail, _ = _rows(client, "STP2100R01", {"date_from": judged["date"], "date_to": judged["date"], "kind": judged["kind"]})
    assert len(detail) == judged["items"] and sum(r["status"] == "BREAK" for r in detail) == judged["breaks"]
    assert all(r["resolved_cause"] for r in detail if r["status"] == "BREAK") and judged["open_breaks"] == 0
    r = client.post("/api/tx/STP2100R02", json={"params": {"date_from": "2020-01-01"}})
    assert r.status_code == 400 and "두 해" in r.json()["error"]
    r = client.post("/api/tx/STP2100R02", json={"params": {"date_from": last, "date_to": "2026-01-02"}})
    assert r.status_code == 400 and "시작일" in r.json()["error"]


def test_recon_screen_is_a_calendar_with_that_days_results_next_to_it(client):
    screen = client.get("/api/screen/STP-2100").json()
    days, results = screen["grids"]
    assert screen["layout"] == "split" and [c["name"] for c in screen["conditions"]] == ["date_from", "date_to", "kind"]
    assert (days["view"], days["calendar"], days["key"]) == ("calendar", {"date": "date", "state": "state"}, "date")
    assert (results["load"], results["master"]) == ("master", "days")
    assert results["link"] == {"date_from": "date", "date_to": "date", "kind": "kind"}
    assert [a["tx"] for a in results["actions"]] == ["STP2100U01"]     # 원인 판단 버튼은 그날의 결과 쪽에
    spec = client.get("/spec/STP-2100").text
    assert "- 표시: 달력" in spec and "`STP2100R02` | 날짜별 대사 요약" in spec


# ---------- 주문 진행 단계와 결제 ----------

def test_blotter_shows_where_each_order_stands_and_its_settlements(client, conn, sample):
    screen = client.get("/api/screen/STP-1200").json()
    orders, order, fills, lines, bonds, bond_fills = screen["grids"]
    cols = {c["name"]: c for c in orders["columns"]}
    assert screen["layout"] == "split" and (order["view"], order["dataset"], fills["dataset"]) == ("cards", "order", "fills")
    assert cols["progress"]["steps"] == ["전송", "접수", "체결", "결제"] and cols["qty"]["inside"] == "filled_qty"
    assert cols["client_id"]["hidden"] and orders["key"] == "client_id"
    # 그림을 더한 만큼 열을 줄여요: 열네 열이던 주문 목록이 여덟 열로 보여요 (주문지 번호 C-21, 주문 ID 12/2 + 아래 증권사 주문번호)
    assert len([c for c in orders["columns"] if not c["inside"] and not c["hidden"]]) == 8
    assert lines["dataset"] == "lines" and lines["master"] == "orders"
    day = conn.execute("select min(trade_date) from oms_orders").fetchone()[0]     # 샘플의 첫 주문일: 결제까지 끝난 날
    rows, _ = _rows(client, "STP1200R01", {"day": day.isoformat()})
    assert rows and all(len(r["progress"]) == 4 and r["stage"] for r in rows)
    filled = next(r for r in rows if r["filled_qty"])
    assert (filled["progress"], filled["stage"], filled["settled_qty"]) == (["done"] * 4, "결제 완료", filled["filled_qty"])
    body = client.post("/api/tx/STP1200R02", json={"params": {"client_id": filled["client_id"]}}).json()
    sent = dict(zip(body["datasets"]["order"]["columns"], body["datasets"]["order"]["rows"][0]))
    execs = [dict(zip(body["datasets"]["fills"]["columns"], r)) for r in body["datasets"]["fills"]["rows"]]
    assert sent["order_no"] == filled["order_no"] and sum(e["qty"] for e in execs) == filled["filled_qty"]
    assert all(e["settle_state"] == "결제 완료" and e["settled_on"] == e["settle_date"] for e in execs)
    r = client.post("/api/tx/STP1200R02", json={"params": {"client_id": "S-없는주문"}})
    assert r.status_code == 400 and "없는 주문" in r.json()["error"]
    spec = client.get("/spec/STP-1200").text
    assert "진행 단계(전송 → 접수 → 체결 → 결제" in spec and "`filled_qty` 막대 안에 표시" in spec and "숨김" in spec


def test_returns_screen_reads_the_nav_month_by_month(client):
    months, meta = _rows(client, "STP6100R01")
    assert months and {"since_start", "year_to_date", "one_month", "last_date"} <= set(meta)
    assert meta["since_start"] == f"{months[0]['cum_return']:+.2f}%"     # the newest month's 누적 runs from the start
    assert sum(m["flows"] for m in months) > 0                             # the opening deposit, not a return
    days, _ = _rows(client, "STP6100R02", {"month": months[0]["month"]})
    assert days[0]["month_to_date"] == months[0]["month_return"] and days[0]["date"] == months[0]["last_date"]
    assert client.post("/api/tx/STP6100R02", json={"params": {"month": "11월"}}).status_code == 400


def test_market_master_screens_show_the_history_the_sample_loaded(client, sample):
    """STP-7100, STP-7101 (R-94, R-95): the market as of a day, one code's attributes and changes, each load."""
    rows, meta = _rows(client, "STP7100R03")
    assert meta["base_date"] == sample.last_day.isoformat() and meta["shown"] == f"{len(rows)}건"
    assert [r["symbol"] for r in rows[:3]] == ["005930", "069500", "360750"]      # the books' codes first
    by = {r["symbol"]: r for r in rows}
    assert "900040" not in by and by["900010"]["state"] == "관리종목" and by["900020"]["state"] == "거래정지"
    assert by["005930"]["registered"] == "등록" and by["900030"]["registered"] is None
    gone, _ = _rows(client, "STP7100R03", {"state": "상장폐지"})
    assert [r["symbol"] for r in gone] == ["900040"]
    first, _ = _rows(client, "STP7100R03", {"date": sample.first_day.isoformat()})
    assert {r["symbol"] for r in first} >= {"900040"} and "900060" not in {r["symbol"] for r in first}
    found, _ = _rows(client, "STP7100R03", {"keyword": "오피스", "registered_only": "false"})
    assert [r["symbol"] for r in found] == ["900030"]
    assert _rows(client, "STP7100R03", {"registered_only": "true"})[0] == [r for r in rows if r["registered"]]
    # 자산별 탭 (12/4 사용자): 탭마다 같은 조회를 자산 구분만 달리 불러요
    groups = {r["symbol"]: r["sec_group"] for r in rows}
    for cls, kinds in (("STOCK", {"ST"}), ("ETF", {"EF"}), ("ETN", {"EN"}), ("OTHER", {"RT"})):
        got, _ = _rows(client, "STP7100R03", {"asset_class": cls})
        assert got and {r["sec_group"] for r in got} == kinds
        assert {r["symbol"] for r in got} == {s for s, g in groups.items() if g in kinds}
    assert "없는 자산 구분" in client.post("/api/tx/STP7100R03", json={"params": {"asset_class": "BOND"}}).text

    attrs, _ = _rows(client, "STP7100R04", {"symbol": "900010"})
    item = {r["item"]: (r["value"], r["since"]) for r in attrs}
    assert item["관리종목"][0] == "예" and item["시장경고"] == ("투자주의 (01)", sample.last_day.isoformat())
    assert item["증권그룹 구분"][0] == "주권 (ST)" and item["상장주수"][0] == "19,500천 주"
    hist, _ = _rows(client, "STP7100R05", {"symbol": "900010"})
    assert [(r["item"], r["before"], r["after"]) for r in hist] == [
        ("시장경고", "없음 (00)", "투자주의 (01)"), ("상장주수", "18,000천 주", "19,500천 주"),
        ("관리종목", "아니오", "예"), ("(첫 적재)", None, "전 항목")]
    assert client.post("/api/tx/STP7100R04", json={"params": {"symbol": "999999"}}).status_code == 400
    # 화면은 한 줄에 항목 하나 (구분 · 항목 · 값 · 이 값이 된 날): 주요 항목 먼저, 상태 표시 다섯 개는 '거래 상태' 한 줄
    form, _ = _rows(client, "STP7100R06", {"symbol": "900010"})
    assert [r["item"] for r in form[:4]] == ["종목명", "시장", "증권그룹 구분", "거래 상태"]
    assert (form[3]["value"], form[3]["since"]) == ("관리종목, 투자주의", sample.last_day.isoformat())
    basic = [r for r in form if r["section"] == "기본"]
    assert len(basic) == 11 and len({r["load_id"] for r in basic}) == 1
    # v2.34: 그 아래로 마스터 파일의 나머지 항목이 묶음별로 (코스닥 종목: 코스피 항목은 빠짐). 예/아니오 항목은
    # 구분마다 한 줄로 해당하는 것만 (12/4 사용자)
    rest = {r["item"]: r["value"] for r in form if r["section"] != "기본"}
    assert rest["단기과열 구분"] == "지정 (2)" and "공매도과열" in rest["지정된 조치"] and rest["기준가"] == "13,100원"
    assert "KOSPI100" not in rest["편입 지수"] and "공매도과열" not in rest and "KOSDAQ150 편입" not in rest
    assert len({r["item"] for r in form}) == len(form)
    calm, _ = _rows(client, "STP7100R06", {"symbol": "005930"})
    assert calm[3]["value"] == "정상"
    # a code the books do not hold still has the rules it would trade under, if it is a 주권 or an ETF
    unbooked, _ = _rows(client, "STP7100R02", {"symbol": "900010"})
    assert {r["item"]: r["value"] for r in unbooked}["증권거래세율"] == "0.2%"          # 코스닥 주권: 거래세만
    reit = {r["item"]: r["value"] for r in _rows(client, "STP7100R02", {"symbol": "900030"})[0]}   # R-163: 리츠는 주식
    etn = {r["item"]: r["value"] for r in _rows(client, "STP7100R02", {"symbol": "900050"})[0]}
    assert (reit["증권거래세율"], reit["농어촌특별세율"], reit["500,000원 이상"]) == ("0.05%", "0.15%", "1,000원")
    assert (etn["증권거래세율"], etn["결제주기"]) == ("0%", "T+2") and etn["2,000원 미만"] == "1원"     # ETF 호가단위

    loads, _ = _rows(client, "STP7101R01")
    assert [(r["rows_new"], r["rows_changed"], r["rows_delisted"]) for r in loads] == [(0, 2, 1), (1, 2, 0), (8, 0, 0)]
    changes, _ = _rows(client, "STP7101R02", {"load_id": loads[0]["load_id"]})
    assert ("빠짐", "900040", "상장 여부") in {(r["change"], r["symbol"], r["item"]) for r in changes}
    assert ("변경", "900030", "종목명", "샘플리츠", "샘플오피스리츠") in {
        (r["change"], r["symbol"], r["item"], r["before"], r["after"]) for r in changes}


def test_basket_screen_starts_from_current_weights_and_recomputes_what_is_typed(client, conn):
    before = conn.execute("select (select count(*) from ledger_events), (select count(*) from broker_snapshots)").fetchone()
    first = client.post("/api/tx/STP1310R01", json={"params": {}}).json()["datasets"]["main"]
    rows = [dict(zip(first["columns"], r)) for r in first["rows"]]
    assert rows and round(sum(r["current_weight"] for r in rows), 2) == 100
    assert all(r["target_weight"] == r["current_weight"] for r in rows)
    plan = client.post("/api/tx/STP1310R02", json={"params": {"amount": 10_000_000}}).json()
    assert len(plan["datasets"]["main"]["rows"]) == len(rows) and plan["meta"]["limit"] == "30% (투자 지침)"
    typed = ",".join(f"{r['symbol']}:{100 if i == 0 else 0}" for i, r in enumerate(rows))
    one = client.post("/api/tx/STP1310R02", json={"params": {"amount": 1_000_000, "basket": typed, "limit": 100,
                                                             "basis": "현재가 +1호가"}}).json()
    lines = [dict(zip(one["datasets"]["main"]["columns"], r)) for r in one["datasets"]["main"]["rows"]]
    assert lines[0]["amount"] > 0 and all(ln["qty"] == 0 for ln in lines[1:])
    summary = dict(zip(one["datasets"]["summary"]["columns"], one["datasets"]["summary"]["rows"][0]))
    assert summary["allocated"] + summary["leftover"] == 1_000_000 and summary["ok"] is True
    bad = client.post("/api/tx/STP1310R02", json={"params": {"amount": 1_000_000, "basket": f"{rows[0]['symbol']}:50"}})
    assert "100%가 아니에요" in bad.json()["error"]
    empty = client.post("/api/tx/STP1310R01", json={"params": {"start": "빈 바스켓"}}).json()["datasets"]["main"]
    assert empty["rows"] == [] and "start_weight" in empty["columns"]
    nothing = client.post("/api/tx/STP1310R02", json={"params": {"amount": 1_000_000, "start": "빈 바스켓"}}).json()
    assert nothing["datasets"]["main"]["rows"] == [] and nothing["meta"]["ok"] is False
    assert "종목을 추가" in nothing["datasets"]["summary"]["rows"][0][-1]
    small = client.post("/api/tx/STP1310R02", json={"params": {"amount": 1_000}}).json()   # 1주 값에 못 미쳐요
    assert small["meta"]["zero"].startswith(f"{len(rows)}종목")
    assert client.post("/api/tx/STP1310R01", json={"params": {"start": "전부"}}).status_code == 400
    after = conn.execute("select (select count(*) from ledger_events), (select count(*) from broker_snapshots)").fetchone()
    assert before == after   # 계산만, DB에는 아무것도 쓰지 않아요


# ---------- 자산 탭 (12/17 화면 원칙) ----------

def test_an_asset_tab_narrows_reconciliation_rows_to_that_asset(client, sample):
    def items(asset=None):
        params = {"date_from": str(sample.first_day), "date_to": str(sample.last_day), "kind": "DAILY_RECON"}
        if asset is not None:
            params["_asset"] = asset
        res = client.post("/api/tx/STP2100R01", json={"params": params}).json()["datasets"]["main"]
        return [dict(zip(res["columns"], r)) for r in res["rows"]]

    every = items()
    assert {r["item"] for r in every} >= {"CASH_D0", "POSITION_QTY", "EXEC_QTY"}
    assert items("0:asset_type") == every
    bonds = items("3:asset_type")
    assert bonds and {r["item"] for r in bonds} <= {"CASH_D0", "CASH_PROJECTED", "BOND_FACE", "BOND_EXEC_FACE"}
    etf = items("2:asset_type")
    assert all(r["asset_type"] in (None, "ETF", "ETN", "STOCK,ETF,ETN") for r in etf) and len(etf) < len(every)
    res = client.post("/api/tx/STP2100R01", json={"params": {"_asset": "x:asset_type"}})
    assert res.status_code == 400


def test_the_blotter_shows_bond_orders_on_its_bond_tab(client, sample):
    screen = client.get("/api/screen/STP-1200").json()
    assert [a["name"] for a in screen["assets"]] == ["전체", "주식", "ETF·ETN", "채권"]
    assert {t["id"]: t["assets"] for t in screen["tabs"]} == {"stock": [0, 1, 2], "bond": [0, 3]}
    res = client.post("/api/tx/STP1200R03", json={"params": {"day": str(sample.last_day)}})
    assert res.status_code == 200 and "orders" in res.json()["meta"]


# ---------- '오늘' 홈 (R-161 빠진 영업일) ----------

def test_the_day_steps_say_which_business_days_before_it_were_never_closed(sample):
    later = CAL.add_business_days(sample.last_day, 2)
    app = ui_app.create_app(URL, calendar=CAL, fees=FEES, today=later, allowed_hosts=["testserver"])
    c = TestClient(app)
    meta = c.post("/api/tx/STP2400R02", json={"params": {"date": str(later)}}).json()["meta"]
    gap = CAL.add_business_days(sample.last_day, 1)
    assert (meta["missed_count"], meta["missed_first"], meta["missed_last"]) == (1, str(gap), str(gap))
    assert meta["missed"] == gap.strftime("%m-%d")
    meta = c.post("/api/tx/STP2400R02", json={"params": {"date": str(sample.last_day)}}).json()["meta"]
    assert meta["missed_count"] == 0 and meta["missed"] == ""
