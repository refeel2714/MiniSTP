"""페어 전환 명세와 녹화 답 장면 (R-166): DB 없이 도는 순수 계산."""
import datetime as dt
from decimal import Decimal

import pytest

from ministp import ai_worker, blocks, strategy_lab
from ministp import strategy_ops as so
from ministp.basket import Portfolio

PAIR = {"kind": "PAIR_SWITCH", "symbol_a": "005930", "symbol_b": "069500", "lookback_days": 5,
        "threshold_pct": "1", "weight_pct": "20"}


def _history(ratios_b: list[int], a: int = 60000) -> dict:
    """A는 그대로, B 종가만 바뀌는 날짜별 종가."""
    start = dt.date(2026, 12, 1)
    return {start + dt.timedelta(days=i): {"005930": a, "069500": b} for i, b in enumerate(ratios_b)}


def _pf(held=None, cash=10_000_000, prices=None) -> Portfolio:
    held = held or {}
    return Portfolio(instruments={}, prices=prices or {"005930": 60000, "069500": 30000}, held_qty=dict(held),
                     sellable_qty=dict(held), available_cash=cash, projected_cash=cash, price_basis="종가")


def test_a_pair_spec_needs_two_symbols_and_its_share_and_has_no_made_up_default():
    spec = so.normalize(PAIR)
    assert spec == {"kind": "PAIR_SWITCH", "symbol_a": "005930", "symbol_b": "069500", "lookback_days": 5,
                    "threshold_pct": "1", "weight_pct": "20", "band_pp": "0.5", "side": "BOTH", "basis": "CLOSE",
                    "execute": "NEXT_OPEN"}
    with pytest.raises(so.StrategyError, match="페어에 둘 몫"):
        so.normalize({k: v for k, v in PAIR.items() if k != "weight_pct"})
    with pytest.raises(so.StrategyError, match="두 종목이 같아요"):
        so.normalize(PAIR | {"symbol_b": "005930"})
    with pytest.raises(so.StrategyError, match="평균 기간"):
        so.normalize(PAIR | {"lookback_days": 3})
    with pytest.raises(so.StrategyError, match="모르는 항목"):
        so.normalize(PAIR | {"short": True})
    assert so.symbols(spec) == ["005930", "069500"]
    assert so.from_fields("PAIR_SWITCH", "005930/069500", "20", band_pp="0.5", lookback_days="5",
                          threshold_pct="1") == spec
    assert any(block == "조건" and "괴리 >" in value for block, _, value in so.rules(spec))
    assert set(blocks.uses(spec)) >= {"pair_ratio_gap", "gap_over_threshold", "switch_to_cheaper", "close_history"}
    with pytest.raises(so.StrategyError, match="전략으로 맡겨요"):     # 일회성 주문안에는 쓰지 않아요
        so.normalize_plan({"spec": PAIR})


def test_without_enough_closes_the_pair_is_not_computed():
    lines, inputs, problem = so.compute(so.normalize(PAIR), _pf(), history=_history([30000, 30000, 30000]))
    assert lines == [] and "종가 이력이 모자라요" in problem and inputs["pair"]["days"] == 3
    assert "종가 이력이 모자라요" in so.compute(so.normalize(PAIR), _pf())[2]       # 이력을 안 주면 지어내지 않아요


def test_inside_the_threshold_nothing_trades():
    lines, inputs, problem = so.compute(so.normalize(PAIR), _pf({"005930": 30}),
                                        history=_history([30000, 30000, 30000, 30000, 30100]))
    assert problem == "" and not [ln for ln in lines if ln.side]
    assert inputs["pair"]["gap_pct"] == "-0.27" and "그대로" in inputs["pair"]["decision"]


def test_when_a_gets_rich_it_sells_what_it_holds_and_buys_b_with_cash_only():
    # B가 30000 → 29000으로 싸져 A÷B 비율이 평균보다 2.7% 높아요: A가 비싸요
    hist = _history([30000, 30000, 30000, 30000, 29000])
    pf = _pf({"005930": 50}, cash=1_000_000, prices={"005930": 60000, "069500": 29000})
    lines, inputs, problem = so.compute(so.normalize(PAIR), pf, history=hist)
    assert problem == "" and Decimal(inputs["pair"]["gap_pct"]) > 1
    orders = {ln.symbol: (ln.side, ln.qty) for ln in lines if ln.side}
    assert orders["005930"] == ("SELL", 50)                       # 비싼 쪽 보유분 전부 (목표 0)
    side, qty = orders["069500"]
    assert side == "BUY" and qty * 29000 <= 1_000_000              # 매도 대금은 결제 전이라 예수금까지만
    # 아무것도 없이 비싼 쪽을 팔 수는 없어요 (공매도 없음)
    lines, _, _ = so.compute(so.normalize(PAIR), _pf(prices={"005930": 60000, "069500": 29000}), history=hist)
    assert all(ln.side != "SELL" for ln in lines)


def test_replay_scenes_pick_by_sentence_and_by_whether_it_was_answered():
    pick = ai_worker.scenes([
        {"match": "괴리", "steps": [{"content": [{"type": "text", "text": "질문"}]}]},
        {"match": "괴리", "answered": True, "steps": [{"content": [{"type": "text", "text": "하나"}]},
                                                       {"content": [{"type": "text", "text": "둘"}]}]}])
    first = [{"role": "user", "content": "[전략 문장] 괴리가 1%"}]
    assert pick("", first, [])["content"][0]["text"] == "질문"
    chain = first + [{"role": "assistant", "content": "확인할 것이 있어요:\n- 기간?"},
                     {"role": "user", "content": "[운용역 답] 20일"}]
    assert pick("", chain, [])["content"][0]["text"] == "하나"
    chain += [{"role": "assistant", "content": [{"type": "tool_use"}]}, {"role": "user", "content": [{}]}]
    assert pick("", chain, [])["content"][0]["text"] == "둘"
    assert "녹화한 답이 없어요" in pick("", [{"role": "user", "content": "[전략 문장] 다른 말"}], [])["content"][0]["text"]


def test_the_lab_switches_to_the_cheaper_side_only_with_closes_up_to_that_day():
    from ministp.limits import NO_GUIDE
    b = [30000] * 5 + [29000, 29000, 31000, 31000]      # B가 싸졌다가(A 비쌈) 비싸져요(B 비쌈)
    prices = _history(b)
    result = strategy_lab.simulate(so.normalize(PAIR), prices, 10_000_000, NO_GUIDE, Decimal(0))
    fills = [(f["date"], f["symbol"], f["side"]) for f in result["fills"]]
    days = sorted(prices)
    assert fills[0] == (str(days[6]), "069500", "BUY")                 # 6일째 신호 → 다음 날 B 매수
    assert (str(days[8]), "069500", "SELL") in fills and (str(days[8]), "005930", "BUY") in fills
    assert sum("종가 이력이 모자라요" in s["why"] for s in result["skipped"]) == 4   # 처음 4일은 평균 기간이 모자라요
