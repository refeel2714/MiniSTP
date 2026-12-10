"""전략 명세와 신호 계산 (R-128): DB 없이 명세 검증·해시·주문안만."""
from decimal import Decimal as D

import pytest

from ministp import strategy_ops as st
from ministp.basket import Portfolio
from ministp.instruments import AssetType, Instrument, Market
from ministp.limits import NO_GUIDE, Guide

SAMSUNG = Instrument("005930", "삼성전자", Market.KOSPI, AssetType.STOCK)
KODEX = Instrument("069500", "KODEX 200", Market.KOSPI, AssetType.ETF)


G01 = Guide(weight_pct=D("20"), guide_id="G01", name="기본 지침")


def pf(held=3720, price=54_300, cash=None, sellable=None, guide=G01, total=1_000_912_400, others=None,
       available=None):
    """총자산 `total`이 되게 예수금을 맞춰요. `others`: {종목: (가격, 수량)}."""
    others = others or {}
    cash = total - held * price - sum(p * q for p, q in others.values()) if cash is None else cash
    return Portfolio(instruments={"005930": SAMSUNG, "069500": KODEX},
                     prices={"005930": price, **{s: p for s, (p, _) in others.items()}},
                     held_qty={"005930": held, **{s: q for s, (_, q) in others.items()}},
                     sellable_qty={"005930": held if sellable is None else sellable, **{s: q for s, (_, q) in others.items()}},
                     available_cash=cash if available is None else available, projected_cash=cash, price_basis="종가 12-10", guide=guide)


MAX = {"kind": "max_weight", "symbol": "005930", "cap": "guide", "buffer_pp": 0.5}


def test_the_spec_is_checked_and_has_one_shape_and_one_hash():
    a = st.normalize(MAX)
    assert a == {"kind": "MAX_WEIGHT", "symbol": "005930", "cap": "GUIDE", "buffer_pp": "0.5", "band_pp": "0.5",
                 "side": "BOTH", "basis": "CLOSE", "execute": "NEXT_OPEN"}
    same = st.normalize("kind: MAX_WEIGHT\nsymbol: '005930'\nbuffer_pp: '0.50'\nband_pp: 0.5\nside: both")
    assert same == a and st.spec_hash(same) == st.spec_hash(a) and len(st.spec_hash(a)) == 64
    assert st.spec_hash(st.normalize({**MAX, "buffer_pp": 1})) != st.spec_hash(a)
    assert st.normalize({**MAX, "cap": "20.00"})["cap"] == "20"
    for bad, msg in (({**MAX, "stop_loss": 3}, "모르는 항목이 있어요: stop_loss"),
                     ({**MAX, "kind": "PAIR_SPREAD"}, "전략 종류"),
                     ({**MAX, "cap": 0}, "0 초과"),
                     ({**MAX, "cap": 5, "buffer_pp": 5}, "작아야"),
                     ({**MAX, "buffer_pp": "0.555"}, "둘째 자리"),
                     ({**MAX, "basis": "INTRADAY"}, "가격 기준"),
                     ({**MAX, "symbol": "삼성전자"}, "종목코드"),
                     ({"kind": "TARGET_WEIGHTS", "weights": "005930=60/069500=50"}, "100%를 넘어요"),
                     ({"kind": "TARGET_WEIGHTS", "weights": "005930"}, "종목코드=%"),
                     ("- 그냥 목록", "항목: 값")):
        with pytest.raises(st.StrategyError, match=msg):
            st.normalize(bad)
    t = st.from_fields("TARGET_WEIGHTS", "069500=30, 005930=20", band_pp="2")
    assert t["weights"] == {"005930": "20", "069500": "30"} and t["band_pp"] == "2"
    assert st.from_fields("MAX_WEIGHT", "005930") == a


def test_max_weight_sells_down_to_cap_less_buffer_when_the_close_is_over_the_cap():
    """손 계산: 3,720주 × 54,300 = 201,996,000, 총자산 1,000,912,400 → 20.18% > 한도 20%.
    목표 19.5% = 195,177,918원 → 3,594주 → 126주 매도, 매도 뒤 19.50%."""
    lines, inputs, problem = st.compute(st.normalize(MAX), pf(), {"005930": "삼성전자"})
    assert problem == ""
    [ln] = lines
    assert (ln.side, ln.qty, ln.order_value, ln.weight, ln.target, ln.after) == (
        "SELL", 126, 6_841_800, D("20.18"), D("19.5"), D("19.50"))
    assert inputs["cap_pct"] == "20" and inputs["cap_source"] == "지침 종목 비중" and inputs["total_assets"] == 1_000_912_400
    assert inputs["symbols"]["005930"] == {"price": 54_300, "held": 3720, "sellable": 3720, "weight": "20.18",
                                           "target": "19.5"}
    assert inputs["result"] == [{"symbol": "005930", "side": "SELL", "qty": 126, "after": "19.50"}]
    # 같은 데이터면 같은 주문안
    assert st.compute(st.normalize(MAX), pf(), {"005930": "삼성전자"})[0] == lines


def test_max_weight_buys_up_to_the_target_within_cash_and_waits_inside_the_band():
    lines, _, _ = st.compute(st.normalize(MAX), pf(held=3000))          # 16.27%: 목표 19.5 − 0.5보다 낮음
    assert (lines[0].side, lines[0].qty) == ("BUY", 594)
    lines, _, _ = st.compute(st.normalize(MAX), pf(held=3000, cash=10_000_000, total=172_900_000))
    assert lines[0].side == "SELL"                                       # 총자산이 작으면 같은 보유도 한도를 넘어요
    lines, _, _ = st.compute(st.normalize(MAX), pf(held=0, available=30_000_000))    # 미체결 매수가 예수금을 잡고 있음
    assert lines[0].qty == 30_000_000 * 1000 // 1001 // 54_300 == 551
    assert lines[0].note == "주문가능금액으로 551주까지 (목표까지 3,594주)"
    lines, _, _ = st.compute(st.normalize(MAX), pf(held=3560))           # 19.31%: 목표 − 허용 폭(19.0) 안
    assert [(ln.side, ln.note) for ln in lines] == [(None, "범위 안")]
    lines, _, _ = st.compute(st.normalize({**MAX, "side": "SELL"}), pf(held=3000))
    assert [(ln.side, ln.note) for ln in lines] == [(None, "명세가 이 방향은 하지 않아요")]
    lines, _, _ = st.compute(st.normalize(MAX), pf(sellable=100))
    assert (lines[0].qty, lines[0].note) == (100, "매도가능 100주까지 (미체결 매도가 있어요)")


def test_max_weight_needs_a_cap_and_a_price():
    assert "종목 비중 한도가 없어요" in st.compute(st.normalize(MAX), pf(guide=NO_GUIDE))[2]
    lines, inputs, problem = st.compute(st.normalize({**MAX, "cap": 25}), pf(guide=NO_GUIDE))
    assert problem == "" and inputs["cap_source"] == "명세" and lines[0].side == "BUY"
    assert "가격이 없는" in st.compute(st.normalize({**MAX, "symbol": "000660"}), pf())[2]


def test_target_weights_trades_only_the_symbols_outside_the_band_sells_first():
    p = pf(others={"069500": (40_000, 1000)})   # 삼성 20.18%, KODEX 4.00%
    spec = st.normalize({"kind": "TARGET_WEIGHTS", "weights": {"005930": 15, "069500": 4.5}, "band_pp": 1})
    lines, _, problem = st.compute(spec, p)
    assert problem == "" and [(ln.symbol, ln.side) for ln in lines] == [("005930", "SELL"), ("069500", None)]
    assert lines[0].qty == 3720 - int(D("0.15") * 1_000_912_400 // 54_300) and lines[0].after == D("14.99")
    rules = st.rules(spec)
    assert ("조건", "조정", "|비중 − 목표| > 1%p") in rules and rules[-1][0] == "승인 방식"
    assert ("조건", "매도", "비중 > 한도") in st.rules(st.normalize(MAX))


def test_a_one_off_plan_is_a_weight_spec_or_fixed_orders_and_is_worked_out_like_a_signal():
    """AI 실행 요청의 주문안 (12/10 사용자): 모양은 AI가, 수량·비중은 여기서. 비중 명세는 허용 폭 기본 0."""
    plan = st.normalize_plan({"spec": {"kind": "TARGET_WEIGHTS", "weights": {"005930": "19"}}})
    assert plan["spec"]["band_pp"] == "0" and st.plan_symbols(plan) == ["005930"]
    lines, _, problem = st.compute(plan["spec"], pf())                 # 20.18% → 19%: 허용 폭 없이 바로
    assert problem == "" and lines[0].side == "SELL"
    assert st.plan_lines(plan, pf())[0] == lines                       # 비중 명세는 전략 신호와 같은 계산
    assert st.plan_text(plan, {"005930": "삼성전자"}) == "비중 맞추기 · 삼성전자 19%"
    fixed = st.normalize_plan({"orders": [{"symbol": "069500", "side": "buy", "qty": "1,000"},
                                          {"symbol": "005930", "side": "SELL", "qty": 4000}]})
    assert fixed == {"orders": [{"symbol": "069500", "side": "BUY", "qty": 1000},
                                {"symbol": "005930", "side": "SELL", "qty": 4000}]}
    assert st.plan_text(fixed) == "주문 지정 · 069500 매수 1,000주, 005930 매도 4,000주"
    p = pf(others={"069500": (40_000, 0)}, available=30_000_000)
    lines, inputs, problem = st.plan_lines(fixed, p, {"005930": "삼성전자"})
    assert problem == "" and [(ln.symbol, ln.side, ln.qty) for ln in lines] == [("005930", "SELL", 4000),
                                                                                ("069500", "BUY", 1000)]
    assert lines[0].note == "매도가능 3,720주보다 많아요" and lines[0].after == D("0.00")   # 수량은 바꾸지 않고 알려요
    assert lines[1].note.startswith("매수 합계 40,000,000원이 주문가능금액 30,000,000원보다")
    assert lines[1].target is None and lines[1].after == D("4.00") and len(inputs["result"]) == 2
    assert "가격이 없는" in st.plan_lines(st.normalize_plan({"orders": [{"symbol": "000660", "side": "BUY",
                                                                          "qty": 1}]}), pf())[2]
    for bad, msg in (({}, "하나만"), ({"spec": MAX, "orders": [{"symbol": "005930"}]}, "하나만"),
                     ({"orders": [{"symbol": "005930", "side": "BUY", "qty": 0}]}, "1주 이상"),
                     ({"orders": [{"symbol": "005930", "side": "BUY", "qty": 1.5}]}, "1주 이상"),
                     ({"orders": [{"symbol": "005930", "side": "SHORT", "qty": 1}]}, "BUY 또는 SELL"),
                     ({"orders": [{"symbol": "005930", "side": "BUY", "qty": 1, "price": 50000}]}, "모르는 항목"),
                     ({"orders": [{"symbol": "005930", "side": "BUY", "qty": 1}] * 2}, "두 번"),
                     ({"spec": {"kind": "TARGET_WEIGHTS", "weights": {"005930": 10}, "stop": 1}}, "모르는 항목"),
                     ("주문", "모양")):
        with pytest.raises(st.StrategyError, match=msg):
            st.normalize_plan(bad)
