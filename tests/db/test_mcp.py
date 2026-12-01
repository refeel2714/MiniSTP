"""R-116 읽기 전용 MCP 도구: every tool answers on a sample DB, names its screen, and nothing can write."""
import asyncio
import json
import os

import pytest

from ministp import __main__ as cli
from ministp import agent_tools
from ministp.agent_tools import TOOL_NAMES, ReadTools, ToolFailure
from ministp.sample import build_sample

psycopg = pytest.importorskip("psycopg")

from db.test_ops import CAL, FEES

URL = os.environ.get("MINISTP_TEST_DATABASE_URL")
pytestmark = [pytest.mark.db, pytest.mark.skipif(not URL, reason="MINISTP_TEST_DATABASE_URL not set")]


@pytest.fixture(scope="module")
def sample():
    with psycopg.connect(URL, autocommit=True) as c:
        return build_sample(c, CAL, FEES, days=8, seed=5)


@pytest.fixture
def tools(sample):
    return ReadTools(URL, CAL, FEES, today=lambda: sample.last_day)


def _first_seq(tools, event_type):
    rows = tools.ledger_events(event_type=event_type, limit=500)["results"][0]["data"]["main"]["rows"]
    return rows[0]["seq"]


def test_every_tool_answers_read_only_and_names_its_screen(tools, sample):
    day = sample.last_day.isoformat()
    seq = _first_seq(tools, "ExecutionEvent")
    calls = {"holdings": {}, "account_overview": {}, "ledger_events": {}, "explain_event": {"seq": seq},
             "trial_balance": {"day": day}, "order_blotter": {"day": day}, "recon_status": {},
             "close_check": {"date": day}, "integrity_check": {}, "nav_change": {"date": day},
             "price_alerts": {}, "erp_preview": {"date_from": day}}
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


def test_mcp_server_lists_only_read_only_tools_and_answers(tools, sample):
    pytest.importorskip("mcp")
    from ministp.mcp_server import build_server
    server = build_server(tools)

    async def go():
        listed = await server.list_tools()
        prompts = await server.list_prompts()
        result = await server.call_tool("trial_balance", {"day": sample.last_day.isoformat()})
        return listed, prompts, result
    listed, prompts, result = asyncio.run(go())
    assert [t.name for t in listed] == list(TOOL_NAMES)
    assert all(t.annotations.read_only_hint and not t.annotations.destructive_hint for t in listed)
    banned = ("order_send", "place", "cancel", "approve", "resolve", "close_day", "write", "delete")
    assert not [t.name for t in listed if any(b in t.name for b in banned)]
    assert {p.name for p in prompts} == set(agent_tools.PROMPTS)
    assert not result.is_error
    assert "STP-3300" in result.content[0].text


def test_mcp_command_needs_a_url_from_the_environment(capsys):
    class A:
        list, sample, mapping = False, False, None
    assert cli._mcp({}, CAL, FEES, A()) == 1
    err = capsys.readouterr()
    assert err.out == "" and "MINISTP_MCP_DATABASE_URL" in err.err   # stdout stays clean for the protocol


def test_mcp_command_serves_the_read_tools_on_the_given_url(monkeypatch):
    class A:
        list, sample, mapping = False, False, None
    got = []
    assert cli._mcp({"MINISTP_MCP_DATABASE_URL": URL}, CAL, FEES, A(), serve=got.append) == 0
    assert isinstance(got[0], ReadTools) and got[0].dsn == URL
