"""AI 작업자 (R-129): Claude API 공급자가 보내는 요청 모양과 답 읽기, 도구 정의, 비용 셈, 마스킹, 실험 계산."""
import datetime as dt
from decimal import Decimal

import pytest

from ministp import ai_ops, ai_worker
from ministp.agent_tools import ReadTools
from ministp.limits import Guide
from ministp.strategy_lab import simulate


class FakeMessages:
    def __init__(self, reply):
        self.reply, self.sent = reply, None

    def create(self, **kwargs):
        self.sent = kwargs
        return self.reply


class FakeClient:
    def __init__(self, reply):
        self.beta = type("Beta", (), {})()
        self.beta.messages = FakeMessages(reply)


def _message(**over):
    anthropic = pytest.importorskip("anthropic")
    from anthropic.types.beta import BetaMessage
    body = {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
            "content": [{"type": "text", "text": "찾아볼게요"},
                        {"type": "tool_use", "id": "tu_1", "name": "holdings", "input": {}}],
            "stop_reason": "tool_use", "stop_sequence": None,
            "usage": {"input_tokens": 1200, "output_tokens": 80, "cache_read_input_tokens": 1000}}
    body.update(over)
    assert anthropic
    return BetaMessage.model_validate(body)


def test_the_claude_provider_pins_effort_caching_and_the_default_fallback():
    client = FakeClient(_message())
    p = ai_worker.AnthropicProvider(client)
    r = p.create(model="claude-opus-5-5", system="s", messages=[{"role": "user", "content": "q"}],
                 tools=[{"name": "holdings", "description": "d", "input_schema": {"type": "object", "properties": {}}}],
                 max_tokens=16000, effort="high")
    sent = client.beta.messages.sent
    assert sent["output_config"] == {"effort": "high"} and sent["cache_control"] == {"type": "ephemeral"}
    assert sent["fallbacks"] == "default" and sent["betas"] == ["server-side-fallback-2026-07-01"]
    assert "thinking" not in sent and "temperature" not in sent                 # Opus 5.5: 노력 수준만
    assert r.blocks == [{"type": "text", "text": "찾아볼게요"},
                        {"type": "tool_use", "id": "tu_1", "name": "holdings", "input": {}}]
    assert (r.stop_reason, r.input_tokens, r.output_tokens, r.cache_read_tokens) == ("tool_use", 1200, 80, 1000)
    assert r.content[1].type == "tool_use"                                      # 다음 요청에는 SDK 블록 그대로
    haiku = FakeClient(_message())
    ai_worker.AnthropicProvider(haiku).create(model="claude-haiku-5-5", system="s", messages=[], tools=[],
                                              max_tokens=4000, effort="low")
    assert "fallbacks" not in haiku.beta.messages.sent and "tools" not in haiku.beta.messages.sent


def test_tool_definitions_come_from_the_read_tools_docstrings():
    d = ai_worker.tool_def(ReadTools.ledger_events, "ledger_events")
    assert d["input_schema"]["required"] == [] and d["input_schema"]["properties"]["limit"] == {"type": "integer"}
    assert "STP-3100" in d["description"]
    e = ai_worker.tool_def(ReadTools.explain_event, "explain_event")
    assert e["input_schema"]["required"] == ["seq"]


def test_cost_is_counted_in_dollars_and_won_and_an_unknown_model_counts_as_the_dearest():
    usd, won = ai_ops.cost("claude-opus-5-5", 1_000_000, 100_000, 1_000_000)
    assert usd == Decimal("6.200000") and won == 8680                          # 4 + 2 + 0.2 달러 × 1,400
    assert ai_ops.cost("someone-else", 1_000_000, 0)[0] == Decimal("8.000000")


def test_the_masker_hides_names_and_account_numbers_and_counts_them():
    m = ai_ops.Masker([("한빛전자", "C0001"), ("김철수", "kim"), ("12345678-01", "계좌번호(가림)"), ("김", "x")])
    out = m.data({"a": "한빛전자 김철수 계좌 12345678-01", "b": ["한빛전자"], "n": 3})
    assert out == {"a": "C0001 kim 계좌 계좌번호(가림)", "b": ["C0001"], "n": 3} and m.count == 4
    assert ("김", "x") not in m.pairs                                           # 한 글자는 가리지 않아요


def test_the_lab_buys_the_next_day_at_the_close_and_sells_when_the_cap_is_crossed():
    d = [dt.date(2026, 11, 2) + dt.timedelta(days=i) for i in range(4)]
    prices = {d[0]: {"005930": 10_000}, d[1]: {"005930": 10_000}, d[2]: {"005930": 20_000}, d[3]: {"005930": 20_000}}
    spec = {"kind": "MAX_WEIGHT", "symbol": "005930", "cap": "20", "buffer_pp": "0.5", "band_pp": "0.5",
            "side": "BOTH", "basis": "CLOSE", "execute": "NEXT_OPEN"}
    r = simulate(spec, prices, 10_000_000, Guide(), Decimal(0))
    assert [(f["date"], f["side"], f["qty"]) for f in r["fills"]] == [(str(d[1]), "BUY", 195), (str(d[3]), "SELL", 79)]
    assert r["days"] == 4 and r["end"] == 10_000_000 + 195 * 10_000 and r["return_pct"] == "19.50"
