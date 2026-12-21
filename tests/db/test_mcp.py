"""R-116 읽기 전용 MCP 도구: every tool answers on a sample DB, names its screen, and nothing can write."""
import asyncio
import datetime as dt
import json
import os
from dataclasses import replace
from decimal import Decimal

import pytest

from ministp import __main__ as cli
from ministp import agent_tools, ai_ops, audit, mcp_guard
from ministp.agent_tools import TOOL_NAMES, ReadTools, ToolFailure
from ministp.mcp_guard import McpGuard
from ministp.sample import build_sample

psycopg = pytest.importorskip("psycopg")

from fake_dart import FakeDart, filings_near

from db.test_ops import CAL, FEES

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


@pytest.fixture
def tools(sample, tmp_path, tmp_path_factory):
    return ReadTools(URL, CAL, FEES, today=lambda: sample.last_day, dart_key="KEY", dart_dir=tmp_path,
                     dart_download=FakeDart(filings_near(sample.last_day)),
                     attach_dir=tmp_path_factory.mktemp("attach"))


def _first_seq(tools, event_type):
    rows = tools.ledger_events(event_type=event_type, limit=500)["results"][0]["data"]["main"]["rows"]
    return rows[0]["seq"]


def test_every_tool_answers_read_only_and_names_its_screen(tools, sample):
    day = sample.last_day.isoformat()
    seq = _first_seq(tools, "ExecutionEvent")
    calls = {"holdings": {}, "account_overview": {}, "ledger_events": {}, "explain_event": {"seq": seq},
             "trial_balance": {"day": day}, "order_blotter": {"day": day}, "recon_status": {},
             "close_check": {"date": day}, "integrity_check": {}, "nav_change": {"date": day},
             "price_alerts": {}, "erp_preview": {"date_from": day}, "disclosures": {},
             "find_instrument": {"query": "삼성"}, "guide_limits": {}, "strategies": {},
             "price_history": {"symbol": "005930"}, "pair_spread": {"symbol_a": "005930", "symbol_b": "069500"},
             "financials": {"symbol": "005930"}, "excel_sheet": {}}
    assert set(calls) == set(TOOL_NAMES)
    for name, args in calls.items():
        out = getattr(tools, name)(**args)
        assert out["read_only"] is True and out["as_of"] == day, name
        json.dumps(out, ensure_ascii=False)     # every value is JSON as it is
        for r in out.get("results", []):
            assert r["screen"] == f"STP-{r['tx'][3:7]}"


def test_explain_event_follows_an_execution_to_its_journal_and_erp_documents(tools):
    seq = _first_seq(tools, "ExecutionEvent")
    out = tools.explain_event(seq)
    trace, journal = out["results"]
    assert trace["screen"] == "STP-3100" and journal["screen"] == "STP-3200"
    assert trace["data"]["event"]["rows"][0]["seq"] == seq
    assert journal["meta"]["balanced"] is True
    lines = journal["data"]["journal"]["rows"]
    assert sum(r["debit"] for r in lines) == sum(r["credit"] for r in lines) > 0
    assert out["erp_doc_nos"] and all(d.startswith(f"MSTP-{seq}-") for d in out["erp_doc_nos"])


def test_erp_preview_is_the_export_without_a_file(tools, sample, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    day = sample.last_day.isoformat()
    out = tools.erp_preview(date_from=day)
    assert out["ok"] and out["debit"] == out["credit"] > 0
    assert sum(a["debit"] for a in out["by_account"]) == out["debit"]
    assert list(tmp_path.iterdir()) == []
    refused = tools.erp_preview(date_from=day, date_to="2000-01-01")
    assert refused["ok"] is False and "시작일" in refused["reason"]


def test_bad_input_is_told_not_raised_as_a_crash(tools):
    with pytest.raises(ToolFailure, match="YYYY-MM-DD"):
        tools.holdings(day="어제")
    with pytest.raises(ToolFailure):
        tools.explain_event(10**9)


def test_tool_session_cannot_write(tools, monkeypatch):
    """The tools only reach the DB through the screens' read-only session."""
    seen = []

    def connect(dsn, *a, **kw):
        conn = psycopg.connect(dsn, *a, **kw)
        seen.append(conn.execute("show default_transaction_read_only").fetchone()[0])
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            conn.execute("insert into ledger_events (event_type, payload) values ('X', '{}')")
        conn.rollback()
        return conn
    tools.connect = connect
    tools.trial_balance()
    tools.erp_preview(date_from="2026-11-02")
    assert seen == ["on", "on"]


def test_mcp_server_lists_only_read_only_tools_and_answers(tools, sample, conn):
    pytest.importorskip("mcp")
    from ministp.mcp_server import build_server
    guard = McpGuard(tools)
    server = build_server(guard)

    async def go():
        listed = await server.list_tools()
        prompts = await server.list_prompts()
        result = await server.call_tool("trial_balance", {"day": sample.last_day.isoformat()})
        other = await server.call_tool("holdings", {"account_id": "A0001"})
        from mcp.server.mcpserver.exceptions import ToolError
        with pytest.raises(ToolError, match="없는 계좌예요: Z9999"):      # 막은 까닭은 클라이언트에 그대로
            await server.call_tool("holdings", {"account_id": "Z9999"})
        return listed, prompts, result, other
    listed, prompts, result, other = asyncio.run(go())
    assert [t.name for t in listed] == ["accounts", *TOOL_NAMES]
    # 도구마다 계좌를 고르고(account_id), MCP 문맥은 입력에 나오지 않아요
    assert all("account_id" in t.input_schema["properties"] and "ctx" not in t.input_schema["properties"]
               for t in listed if t.name != "accounts")
    assert listed[TOOL_NAMES.index("explain_event") + 1].input_schema["required"] == ["seq"]
    assert all(t.annotations.read_only_hint and not t.annotations.destructive_hint for t in listed)
    assert {t.name for t in listed if t.annotations.open_world_hint} == {"disclosures", "financials"}   # only DART leaves the PC
    banned = ("order_send", "place", "cancel", "approve", "resolve", "close_day", "write", "delete")
    assert not [t.name for t in listed if any(b in t.name for b in banned)]
    assert {p.name for p in prompts} == set(agent_tools.PROMPTS)
    assert not result.is_error and not other.is_error
    # 응답 JSON은 모양(띄어쓰기)이 mcp 판마다 달라요(2.4부터 빈칸 없이). 글자가 아니라 값으로 봐요
    assert "STP-3300" in result.content[0].text and json.loads(other.content[0].text)["account_id"] == "A0001"
    logged = mcp_guard.calls(conn)[1:3]                                    # 호출마다 한 행 (새 것부터, 막음도)
    assert [(r[5], r[4], r[10]) for r in logged] == [("holdings", "A0001", "OK"), ("trial_balance", "A0001", "OK")]
    assert logged[0][1] == guard.session_id and logged[0][3] == audit.os_user()


def test_mcp_command_needs_a_url_from_the_environment(capsys):
    class A:
        list, sample, mapping = False, False, None
    assert cli._mcp({}, CAL, FEES, A()) == 1
    err = capsys.readouterr()
    assert err.out == "" and "MINISTP_MCP_DATABASE_URL" in err.err   # stdout stays clean for the protocol


def test_mcp_command_serves_the_read_tools_on_the_given_url(monkeypatch):
    class A:
        list, sample, mapping, account, calls = False, False, None, "A0002", False
    got = []
    assert cli._mcp({"MINISTP_MCP_DATABASE_URL": URL}, CAL, FEES, A(), serve=got.append) == 0
    assert isinstance(got[0], McpGuard) and got[0].tools.dsn == URL and got[0].default_account == "A0002"


def test_disclosures_reads_the_holdings_and_sorts_their_filings(tools, sample):
    out = tools.disclosures(days=30)
    assert out["ok"] and out["read_only"] and out["holdings"] >= 1
    held = {r["symbol"] for r in tools.holdings()["results"][0]["data"]["main"]["rows"]}
    assert {f["symbol"] for f in out["filings"]} <= held
    if "005930" in held:
        assert any(f["category"] == "DIVIDEND" for f in out["filings"])
    only = tools.disclosures(days=30, symbol="000660")        # not necessarily held: still answered
    assert {f["category"] for f in only["filings"]} == {"SPLIT"}


def test_disclosures_without_a_key_says_why_and_calls_nothing(tools):
    tools.dart_key = ""
    fake = tools.dart_download
    out = tools.disclosures()
    assert out["ok"] is False and "MINISTP_DART_KEY" in out["reason"] and fake.calls == []
    with pytest.raises(ToolFailure):
        tools.disclosures(days=0)


def test_dart_watch_command_prints_actions_and_links(sample, tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("MINISTP_DART_DIR", str(tmp_path))

    class A:
        days, symbol, all = 30, "005930", False
    rc = cli._dart(URL, {"MINISTP_DART_KEY": "KEY", "MINISTP_DART_DIR": str(tmp_path)}, psycopg.connect, CAL, FEES,
                   A(), sample.last_day, download=FakeDart(filings_near(sample.last_day)))
    out = capsys.readouterr().out
    assert rc == 0 and "005930 공시" in out and "배당결정" in out and "할 일:" in out and "dart.fss.or.kr" in out
    assert "KEY" not in out and "대량보유상황보고서" not in out and "지분 보고 1건은 숨겼어요" in out


# ---------- R-130 MCP 서버도 AI 통제 안으로 (12/10 사용자) ----------

def _admin(fn):
    with audit.acting_as("CLI"):          # 이 PC 사용자 = 샘플의 권한 관리자
        return fn()


def _last(conn):
    return mcp_guard.calls(conn)[0]


# ---------- 예정이던 도구 넷 (R-131, 12/11 사용자 "다음 단계 진행") ----------

def test_price_history_is_the_ledger_closes_of_the_trend_screen(tools, sample):
    out = tools.price_history("005930", days=30)
    every, mine = out["results"]
    assert (every["screen"], mine["screen"]) == ("STP-2300", "STP-2300")
    assert "005930" in {r["symbol"] for r in every["data"]["main"]["rows"]}
    closes = mine["data"]["main"]["rows"]
    assert closes and closes[0]["date"] == sample.last_day.isoformat() and all(r["close"] > 0 for r in closes)
    assert tools.price_history("999999")["results"][1]["data"]["main"]["rows"] == []       # 원장에 없는 종목은 빈 표
    with pytest.raises(ToolFailure, match="days"):
        tools.price_history(days=0)


def test_pair_spread_measures_the_ratio_against_its_mean(tools):
    out = tools.pair_spread("005930", "069500", threshold_pct=0.5)
    assert out["ok"] is True
    res = out["results"][0]
    s, rows = res["meta"], res["data"]["pair"]["rows"]
    assert s["days"] == len(rows) >= 2 and rows[0]["date"] == s["last_date"]
    ratios = [Decimal(r["close_a"]) / Decimal(r["close_b"]) for r in rows]
    mean = sum(ratios) / len(ratios)
    assert Decimal(s["mean_ratio"]) == mean.quantize(Decimal("0.000001"))
    assert Decimal(s["last_divergence_pct"]) == ((ratios[0] / mean - 1) * 100).quantize(Decimal("0.01"))
    assert s["over_threshold"] == (abs(Decimal(s["last_divergence_pct"])) > Decimal("0.5"))
    gone = tools.pair_spread("005930", "999999")
    assert gone["ok"] is False and "999999" in gone["reason"]
    with pytest.raises(ToolFailure, match="서로 다른"):
        tools.pair_spread("005930", "005930")


def test_financials_reads_dart_and_works_out_per_and_pbr(tools, sample):
    out = tools.financials("005930")
    assert out["ok"] is True and out["basis"] == "2025년 사업보고서, 연결" and out["corp_name"] == "삼성전자(주)"
    assert {a["item"] for a in out["accounts"]} == {"매출액", "영업이익", "당기순이익", "부채총계", "자본총계"}
    assert out["shares"] == 5_800_000_000 and "유통주식" in out["shares_from"]
    close = tools.price_history("005930", days=1)["results"][1]["data"]["main"]["rows"][0]["close"]
    assert out["price"] == close and out["price_from"].startswith("원장 종가")
    eps, bps = Decimal(34 * 10 ** 12) / 5_800_000_000, Decimal(400 * 10 ** 12) / 5_800_000_000
    assert Decimal(out["eps"]) == eps.quantize(Decimal("0.01"))
    assert Decimal(out["per"]) == (close / eps).quantize(Decimal("0.01"))
    assert Decimal(out["pbr"]) == (close / bps).quantize(Decimal("0.01"))
    assert any("업종 평균" in n for n in out["notes"])
    none = tools.financials("000660")       # 고유번호는 있는데 사업보고서가 없어요
    assert none["ok"] is False and "사업보고서" in none["reason"]
    no_key = replace(tools, dart_key="").financials("005930")
    assert no_key["ok"] is False and "인증키" in no_key["reason"]


def test_excel_sheet_reads_cells_and_formulas_inside_the_attachment_folder(tools):
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "전략"
    ws.append(["종목", "목표 비중", "현재 비중"])
    ws.append(["005930", 0.3, 0.25])
    ws["D2"] = "=B2-C2"
    wb.create_sheet("메모")["A1"] = "지침 한도 내"
    folder = tools.attach_dir
    wb.save(folder / "운용역 장표.xlsx")
    (folder / "메모.txt").write_text("엑셀 아님")
    (folder.parent / "밖.xlsx").write_bytes((folder / "운용역 장표.xlsx").read_bytes())
    assert [f["file"] for f in tools.excel_sheet()["files"]] == ["운용역 장표.xlsx"]
    out = tools.excel_sheet("운용역 장표.xlsx", formulas=True)
    assert [s["sheet"] for s in out["sheets"]] == ["전략", "메모"] and out["sheet"] == "전략"
    assert out["rows"][1] == {"row": 2, "A": "005930", "B": 0.3, "C": 0.25}       # 수식 셀의 값은 엑셀이 저장한 값만
    assert out["formulas"] == [{"cell": "D2", "formula": "=B2-C2"}]
    assert tools.excel_sheet("운용역 장표.xlsx", sheet="메모", cells="A1:B2")["rows"] == [{"row": 1, "A": "지침 한도 내"}]
    for bad, why in (("../밖.xlsx", "폴더 밖"), ("메모.txt", ".xlsx"), ("없음.xlsx", "그런 파일"),
                     ("운용역 장표.xlsx", "그런 시트")):
        with pytest.raises(ToolFailure, match=why):
            tools.excel_sheet(bad, sheet="없는 시트" if why == "그런 시트" else None)


def test_excel_sheet_needs_the_company_to_allow_attachments(tools, conn, sample):
    day = sample.last_day
    guard = McpGuard(tools)
    with pytest.raises(ToolFailure, match="첨부 허용"):
        guard.run("excel_sheet", {})
    assert _last(conn)[10] == "BLOCKED"
    _admin(lambda: ai_ops.set_company(conn, "C0001", day, reason="시험: 첨부 허용", attach_files=True))
    try:
        assert guard.run("excel_sheet", {})["files"] == []
    finally:
        _admin(lambda: ai_ops.set_company(conn, "C0001", day, reason="시험 끝", attach_files=False))


def test_a_call_is_masked_and_recorded_with_what_went_out(tools, conn):
    guard = McpGuard(tools, client="시험")
    out = guard.run("account_overview", {})
    alias = conn.execute("select alias from trading_accounts where account_id = 'A0001'").fetchone()[0]
    text = json.dumps(out, ensure_ascii=False)
    assert out["account_id"] == "A0001" and alias not in text                   # 법인 설정대로 계좌 별칭을 가려요
    row = _last(conn)
    assert (row[5], row[4], row[10], row[2]) == ("account_overview", "A0001", "OK", "시험")
    assert row[7] > 0 and row[8] > 0 and alias not in row[13] and row[13].startswith('{"account_id": "A0001"')


def test_controls_block_before_anything_goes_out(tools, conn, sample):
    day = sample.last_day
    guard = McpGuard(tools)
    with pytest.raises(ToolFailure, match="없는 계좌"):
        guard.run("holdings", {}, account_id="Z9999")
    assert _last(conn)[4] is None and _last(conn)[10] == "BLOCKED"
    with pytest.raises(ToolFailure, match="권한이 없어요"):
        McpGuard(tools, user="nobody").run("holdings", {})
    assert (_last(conn)[3], _last(conn)[10], _last(conn)[13]) == ("nobody", "BLOCKED", "")   # 막으면 나간 것 없음
    _admin(lambda: ai_ops.set_kill(conn, True, "시험", day))
    try:
        with pytest.raises(ToolFailure, match="킬 스위치"):
            guard.run("holdings", {})
        with pytest.raises(ToolFailure, match="킬 스위치"):
            guard.accounts()
    finally:
        _admin(lambda: ai_ops.set_kill(conn, False, "시험 끝", day))
    _admin(lambda: ai_ops.set_company(conn, "C0001", day, reason="시험: 반출 막음", external_llm=False))
    try:
        with pytest.raises(ToolFailure, match="외부 LLM 반출"):
            guard.run("holdings", {})
        assert {a["account_id"]: a["ai"] for a in guard.accounts()["accounts"]}["A0001"] == "외부 반출 막음"
    finally:
        _admin(lambda: ai_ops.set_company(conn, "C0001", day, reason="시험 끝", external_llm=True))
    assert guard.run("holdings", {})["read_only"] is True


def test_a_tool_error_is_recorded_and_told(tools, conn):
    with pytest.raises(ToolFailure, match="YYYY-MM-DD"):
        McpGuard(tools).run("holdings", {"day": "어제"})
    row = _last(conn)
    assert (row[5], row[10], row[6]) == ("holdings", "ERROR", {"day": "어제"}) and "YYYY-MM-DD" in row[11]


def test_without_a_record_nothing_goes_out(tools):
    """기록을 남기지 못하면(조회 전용 역할에 기록 권한이 없을 때) 결과를 내보내지 않아요."""
    def read_only(dsn, **kw):
        return psycopg.connect(dsn, options="-c default_transaction_read_only=on", **kw)
    with pytest.raises(ToolFailure, match="grant insert on mcp_calls"):
        McpGuard(tools, connect=read_only).run("holdings", {})


def test_accounts_lists_the_callers_accounts_and_each_company_decides(tools, conn, sample):
    """계좌마다 그 법인의 AI 설정을 따라요: AI 설정이 없는 법인의 계좌는 권한이 있어도 답하지 않아요."""
    from ministp.accounts import add_account, add_company
    if not conn.execute("select 1 from trading_accounts where account_id = 'A0009'").fetchone():
        with audit.acting_as("CLI"):
            add_company(conn, "C0009", "시험 법인")
            add_account(conn, "A0009", "C0009", "시험 계좌", credential_ref="KIS_9", opened_on=sample.first_day)
    guard = McpGuard(tools, default_account="A0009")
    mine = guard.accounts()["accounts"]
    assert [(a["account_id"], a["ai"]) for a in mine] == [("A0001", "켜짐"), ("A0009", "꺼짐")]
    assert "ORDER_WRITE" in mine[0]["rights"] and mine[0]["alias"] == "A0001" and mine[1]["default"]   # 별칭도 가림
    with pytest.raises(ToolFailure, match="법인 C0009은 AI를 쓰지 않아요"):
        guard.run("holdings", {})                                               # 비우면 --account 계좌
    assert guard.run("holdings", {}, account_id="A0001")["account_id"] == "A0001"
    assert McpGuard(tools, user="nobody").accounts()["accounts"] == []
    assert _last(conn)[5] == "accounts" and _last(conn)[4] is None


def test_mcp_calls_command_prints_todays_calls(tools, sample, capsys):
    McpGuard(tools).run("strategies", {})
    assert cli._mcp_calls(URL, dt.datetime.now(dt.UTC).astimezone(dt.timezone(dt.timedelta(hours=9))).date()) == 0
    out = capsys.readouterr().out
    assert "MCP 호출" in out and "strategies 정상" in out
