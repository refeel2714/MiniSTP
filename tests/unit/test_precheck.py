"""묶음 검증 (R-98): 한 줄씩은 통과여도 같이 보내면 걸리는 경우를 잡아요."""
from dataclasses import replace
from decimal import Decimal

from ministp.basket import Portfolio, PriceBasis, Target, simulate
from ministp.instruments import AssetType, Instrument, Market
from ministp.ledger import Side
from ministp.precheck import AccountState, Proposed, check_set, issue_text
from ministp.risk import RiskLimits

D = Decimal
BUY, SELL = Side.BUY, Side.SELL
INST = {
    "069500": Instrument("069500", "KODEX 200", Market.KOSPI, AssetType.ETF),
    "005930": Instrument("005930", "삼성전자", Market.KOSPI, AssetType.STOCK),
    "000660": Instrument("000660", "SK하이닉스", Market.KOSPI, AssetType.STOCK),
}
PRICES = {"069500": 82_950, "005930": 58_100, "000660": 187_300}
# 총자산 20,000,000 = 예수금 20,000,000 (보유 없음)
CASH_ONLY = AccountState(INST, PRICES, {}, projected_cash=20_000_000)


def buy(symbol, qty, **kw):
    return Proposed(symbol, BUY, qty, PRICES[symbol], PRICES[symbol], **kw)


def sell(symbol, qty, **kw):
    return Proposed(symbol, SELL, qty, PRICES[symbol], PRICES[symbol], **kw)


def test_each_line_passes_alone_but_the_set_runs_out_of_cash():
    st = replace(CASH_ONLY, projected_cash=4_000_000)
    r = check_set(st, [buy("069500", 30), buy("005930", 30), buy("000660", 3)], weight_limit=D(100))
    assert [ln.alone for ln in r.lines] == [(), (), ()]
    assert [ln.together for ln in r.lines] == [(), ("INSUFFICIENT_CASH",), ("INSUFFICIENT_CASH",)]
    assert r.first_blocked == 1 and r.lines[1].breaks_set and not r.lines[0].breaks_set
    assert r.required_cash == int(2_488_500 * D("1.001")) + int(1_743_000 * D("1.001")) + int(561_900 * D("1.001"))
    assert r.issues == ("INSUFFICIENT_CASH",) and not r.ok


def test_open_buys_and_earlier_lines_count_toward_the_weight_limit():
    # 미체결 매수 5백만 원이 있으면 116만 원어치만 더 사도 30%를 넘어요 (6,162,000 / 20,000,000)
    st = replace(CASH_ONLY, reserved_buy=5_000_000, open_buy_value={"005930": 5_000_000})
    r = check_set(st, [buy("005930", 20)])
    assert r.lines[0].together == ("WEIGHT_LIMIT",) and r.lines[0].post_weight == D("30.81")
    assert check_set(CASH_ONLY, [buy("005930", 20)]).lines[0].post_weight == D("5.81")
    # 같은 종목을 두 줄에서 사면 둘째 줄에서 넘어요
    r = check_set(CASH_ONLY, [buy("005930", 60), buy("005930", 60)])
    assert [ln.post_weight for ln in r.lines] == [D("17.43"), D("34.86")]
    assert r.lines[1].alone == () and r.lines[1].together == ("WEIGHT_LIMIT",) and r.lines[1].breaks_set


def test_a_sell_that_reduces_an_over_limit_position_is_not_blocked():
    st = AccountState(INST, PRICES, {"069500": 243}, projected_cash=10_000_000)   # 비중 66.84%
    r = check_set(st, [sell("069500", 100)])
    assert r.ok and r.lines[0].post_weight == D("39.33")
    assert check_set(st, [buy("069500", 1)]).lines[0].together == ("WEIGHT_LIMIT",)


def test_sells_add_up_and_sell_proceeds_do_not_fund_buys():
    # 보유 96, 미체결 매도 46 → 매도가능 50
    st = AccountState(INST, PRICES, {"005930": 96}, projected_cash=1_000_000, open_sell_qty={"005930": 46})
    r = check_set(st, [sell("005930", 30), buy("005930", 10), sell("005930", 30)], weight_limit=D(100))
    assert [ln.together for ln in r.lines] == [(), (), ("SHORT_SELL",)]
    assert r.lines[2].alone == () and r.first_blocked == 2
    r = check_set(st, [sell("005930", 50), buy("069500", 20)], weight_limit=D(100))
    assert r.lines[1].together == ("INSUFFICIENT_CASH",)


def test_requests_already_waiting_for_approval_use_up_cash_first():
    st = replace(CASH_ONLY, projected_cash=1_000_000)
    r = check_set(st, [buy("069500", 10)], committed=[buy("069500", 10)], weight_limit=D(1000))
    assert r.available_cash == 1_000_000 - 829_500
    assert r.lines[0].alone == r.lines[0].together == ("INSUFFICIENT_CASH",) and not r.lines[0].breaks_set
    assert check_set(st, [buy("069500", 10)], weight_limit=D(1000)).ok


def test_kill_switch_and_account_status_block_the_whole_set():
    r = check_set(replace(CASH_ONLY, halted=True), [buy("005930", 1)])
    assert r.issues == ("KILL_SWITCH",) and r.lines[0].together == ("KILL_SWITCH",) and not r.ok
    r = check_set(replace(CASH_ONLY, active=False), [buy("005930", 1)])
    assert r.issues == ("ACCOUNT_NOT_OPEN",) and r.lines[0].together == ("ACCOUNT_NOT_OPEN",) and not r.ok  # R-39
    assert "정상 상태의 계좌" in issue_text(r.issues)


def test_one_blocked_line_blocks_its_whole_group():
    r = check_set(CASH_ONLY, [buy("069500", 1, group="BK-1"), buy("005930", 0, group="BK-1"),
                              buy("000660", 1, group="BK-2")])
    assert [ln.together for ln in r.lines] == [("GROUP_BLOCKED",), ("BAD_QTY",), ()]
    assert r.first_blocked == 0


def test_form_errors_come_from_the_same_order_check():
    r = check_set(CASH_ONLY, [Proposed("005930", BUY, 1, 58_150, 58_150), Proposed("999999", BUY, 1, 1_000),
                              Proposed("000660", BUY, 1, None)],
                  limits=RiskLimits(max_order_value=1_000_000))
    assert [ln.together for ln in r.lines] == [("BAD_TICK",), ("NOT_REGISTERED",), ("NO_PRICE",)]
    r = check_set(replace(CASH_ONLY, business_day=False), [buy("005930", 1)])
    assert r.lines[0].together == ("NOT_BUSINESS_DAY",)


# ---------- 바스켓 시뮬레이션(STP-1310)도 같은 검사를 써요 ----------

PF = Portfolio(instruments=INST, prices=PRICES, held_qty={"069500": 243, "005930": 96},
               sellable_qty={"069500": 243, "005930": 96}, available_cash=66_160_000, projected_cash=66_160_000)


def test_basket_counts_open_buys_toward_the_weight_limit():
    # 069500 비중 21.01%, 미체결 매수 5백만 원을 더하면 26.22%, 5백만 원어치를 더 사면 31.4%
    r = simulate(PF, [Target("069500", D(100))], 5_000_000)
    assert "WEIGHT_LIMIT" not in r.lines[0].issues
    pf = replace(PF, available_cash=61_160_000, open_buy_value={"069500": 5_000_000})
    r = simulate(pf, [Target("069500", D(100))], 5_000_000)
    assert r.lines[0].issues == ("WEIGHT_LIMIT",) and r.lines[0].post_weight > 30


def test_basket_sell_that_reduces_an_over_limit_position_passes():
    r = simulate(PF, [Target("069500", D(100))], 1_000_000, side=SELL, weight_limit=D(15))
    assert r.lines[0].issues == () and r.lines[0].post_weight > 15 and r.ok
    # 비중 0%로 둔 보유 종목(주문 없음)도 바스켓을 막지 않아요
    r = simulate(PF, [Target("069500", D(0)), Target("005930", D(100))], 1_000_000, weight_limit=D(15))
    assert r.lines[0].issues == () and r.ok


def test_basket_reads_the_same_numbers_as_the_set_check():
    r = simulate(PF, [Target("069500", D(50)), Target("005930", D(50))], 2_000_000, basis=PriceBasis.TICK1)
    st = PF.state()
    again = check_set(st, [Proposed(ln.symbol, BUY, ln.qty, ln.order_price, ln.limit_price) for ln in r.lines])
    assert [ln.together for ln in again.lines] == [ln.issues for ln in r.lines]
    assert again.required_cash == r.required_cash


# ---------- 투자 지침 한도 (R-107) ----------

def test_the_default_guide_keeps_the_limits_as_they_were():
    from ministp.limits import NO_GUIDE, Guide
    assert CASH_ONLY.guide == Guide() and Guide().weight_pct == D(30)               # 기본 지침 G01과 같아요
    assert check_set(replace(CASH_ONLY, guide=NO_GUIDE), [buy("005930", 300)]).ok   # 지침 없음: 87%도 통과
    r = check_set(CASH_ONLY, [buy("005930", 120)])     # 34.86% > 30%
    assert r.lines[0].together == ("WEIGHT_LIMIT",) and r.weight_limit == D(30) and r.max_order_value is None


def test_the_guide_sets_the_weight_limit_and_a_trial_value_overrides_it():
    from ministp.limits import Guide
    st = replace(CASH_ONLY, guide=Guide(weight_pct=D(40)))
    assert check_set(st, [buy("005930", 120)]).ok                                  # 34.86% <= 40%
    assert check_set(st, [buy("005930", 120)], weight_limit=D(20)).lines[0].together == ("WEIGHT_LIMIT",)
    none = replace(CASH_ONLY, guide=Guide(weight_pct=None))                        # 한도 없음
    r = check_set(none, [buy("005930", 300)])                                      # 87.15%
    assert r.ok and r.weight_limit is None and r.lines[0].post_weight == D("87.15")


def test_total_stock_limit_counts_holdings_open_buys_and_earlier_lines():
    from ministp.limits import Guide
    # 보유 069500 100주 = 8,295,000 + 미체결 매수 1,000,000 → 한도 1,200만이면 270만 원 남짓만 더 살 수 있어요
    st = AccountState(INST, PRICES, {"069500": 100}, projected_cash=20_000_000, reserved_buy=1_000_000,
                      guide=Guide(weight_pct=None, total_stock=12_000_000))
    r = check_set(st, [buy("005930", 30), buy("005930", 30)])                      # 1,743,000씩
    assert [ln.together for ln in r.lines] == [(), ("TOTAL_STOCK_LIMIT",)] and r.lines[1].breaks_set
    assert r.stock_after == 8_295_000 + 1_000_000 + 3_486_000
    assert check_set(st, [sell("069500", 50)]).ok                                  # 매도에는 걸지 않아요
    assert "총 투자한도" in issue_text(("TOTAL_STOCK_LIMIT",))


def test_daily_buy_limit_counts_todays_fills_and_waiting_requests():
    from ministp.limits import Guide
    st = replace(CASH_ONLY, bought_today=4_000_000, guide=Guide(daily_buy=5_050_000))
    waiting = [buy("069500", 10)]                                                  # 결재 대기 829,500
    r = check_set(st, [buy("000660", 1)], waiting)                                # 4,000,000 + 829,500 + 187,300
    assert r.ok and r.buy_today_after == 5_016_800
    r = check_set(st, [buy("000660", 1)], waiting + [buy("005930", 1)])           # + 58,100 → 5,074,900
    assert r.lines[0].together == ("DAILY_BUY_LIMIT",)


def test_order_value_limit_is_the_smaller_of_the_guide_and_the_risk_limits():
    from ministp.limits import Guide
    st = replace(CASH_ONLY, guide=Guide(order_value=2_000_000))
    r = check_set(st, [buy("005930", 30)], weight_limit=D(100))
    assert r.lines[0].together == ()                                               # 1,743,000
    r = check_set(st, [buy("005930", 40)], weight_limit=D(100))                    # 2,324,000
    assert r.lines[0].together == ("MAX_ORDER_VALUE",) and r.max_order_value == 2_000_000
    r = check_set(st, [buy("005930", 30)], limits=RiskLimits(max_order_value=1_000_000), weight_limit=D(100))
    assert r.lines[0].together == ("MAX_ORDER_VALUE",) and r.max_order_value == 1_000_000


def test_basket_simulation_reads_the_guide_and_reports_the_limit_it_used():
    from ministp.limits import Guide
    pf = Portfolio(INST, PRICES, {}, {}, available_cash=20_000_000, projected_cash=20_000_000,
                   guide=Guide(weight_pct=D(10)))
    r = simulate(pf, [Target("005930", D(100))], 3_000_000, Side.BUY, PriceBasis.CURRENT)
    assert r.weight_limit == D(10) and r.lines[0].issues == ("WEIGHT_LIMIT",)     # 51주 2,963,100 / 20,000,000 = 14.82%
    r = simulate(pf, [Target("005930", D(100))], 3_000_000, Side.BUY, PriceBasis.CURRENT, weight_limit=D(20))
    assert r.weight_limit == D(20) and not r.lines[0].issues


# ---------- 외부 한도: 시장에 주는 영향 (R-107) ----------

def _facts(shares, *flags):
    from ministp.limits import MarketFacts
    return MarketFacts(shares, tuple(flags))


def test_ownership_counts_the_whole_company_and_waiting_buys_over_listed_shares():
    from ministp.limits import Guide
    # 상장 10,000주인 소형주: 다른 계좌 200 + 이 계좌 50 + 미체결 매수 30 → 이 줄 19주까지 2.99%, 20주면 3%
    st = AccountState(INST, PRICES, {"005930": 50}, projected_cash=20_000_000, open_buy_qty={"005930": 30},
                      company_held={"005930": 200}, market={"005930": _facts(10_000)},
                      guide=Guide(weight_pct=None, ownership_pct=D("2.99")))
    r = check_set(st, [buy("005930", 19)])
    assert r.ok and r.lines[0].post_ownership == D("2.9900")
    r = check_set(st, [buy("005930", 10), buy("005930", 10)])                      # 앞 줄 수량도 쌓여요
    assert [ln.together for ln in r.lines] == [(), ("OWNERSHIP_LIMIT",)] and r.lines[1].breaks_set
    assert check_set(st, [sell("005930", 50)]).ok                                  # 매도에는 걸지 않아요
    no_master = replace(st, market={})
    assert check_set(no_master, [buy("005930", 1)]).lines[0].together == ("NO_LISTED_SHARES",)   # 모르면 막아요
    etf = no_master                                                                # ETF는 상장좌수가 매일 바뀌어서 안 봐요
    assert check_set(etf, [buy("069500", 1)]).ok
    assert check_set(replace(st, guide=Guide(weight_pct=None)), [buy("005930", 100)]).ok     # 한도 없음 (3.8%)


def test_price_deviation_blocks_a_limit_far_from_the_current_price_on_both_sides():
    from ministp.limits import Guide
    st = replace(CASH_ONLY, held_qty={"005930": 10}, guide=Guide(weight_pct=None, price_dev_pct=D(5)))
    near = Proposed("005930", BUY, 1, 61_000, 61_000)                              # +4.99%
    far = Proposed("005930", BUY, 1, 61_100, 61_100)                               # +5.16%
    low = Proposed("005930", SELL, 1, 55_000, 55_000)                              # -5.34%
    assert check_set(st, [near]).ok
    assert check_set(st, [far]).lines[0].together == ("PRICE_DEVIATION",)
    assert check_set(st, [low]).lines[0].together == ("PRICE_DEVIATION",)
    market = Proposed("005930", BUY, 1, 58_100, None)                              # 시장가는 보지 않아요
    assert check_set(st, [market]).ok
    assert check_set(replace(st, prices={}), [Proposed("005930", BUY, 1, 99_000, 99_000)]).lines[0].together \
        == ()                                                                      # 현재가가 없으면 건너뜀


def test_flagged_instruments_cannot_be_bought_but_can_be_sold():
    from ministp.limits import Guide
    st = replace(CASH_ONLY, held_qty={"000660": 3}, market={"000660": _facts(1_000_000, "투자경고")},
                 guide=Guide(weight_pct=None, block_flagged=True))
    assert check_set(st, [buy("000660", 1)]).lines[0].together == ("FLAGGED_ISSUE",)
    assert check_set(st, [sell("000660", 1)]).ok
    assert check_set(st, [buy("005930", 1)]).ok                                    # 마스터 행이 없으면 상태도 몰라요
    assert check_set(replace(st, guide=Guide(weight_pct=None)), [buy("000660", 1)]).ok


def test_volume_share_counts_todays_same_side_quantity_over_yesterdays_volume_on_both_sides():
    from ministp.limits import Guide, MarketFacts
    # 전일 거래량 10,000주, 한도 5%(500주): 오늘 산 150 + 미체결 매수 100 → 이 줄 250주까지, 매도는 따로 셈
    facts = MarketFacts(1_000_000, (), prev_volume=10_000)
    st = replace(CASH_ONLY, held_qty={"005930": 400}, market={"005930": facts}, open_buy_qty={"005930": 100},
                 bought_qty_today={"005930": 150}, sold_qty_today={"005930": 300},
                 guide=Guide(weight_pct=None, volume_pct=D(5)))
    r = check_set(st, [buy("005930", 250)])
    assert r.ok and r.lines[0].post_volume == D("5.0000")
    r = check_set(st, [buy("005930", 200), buy("005930", 51)])                       # 앞 줄 수량도 쌓여요
    assert [ln.together for ln in r.lines] == [(), ("VOLUME_LIMIT",)]
    assert check_set(st, [sell("005930", 200)]).ok                                 # 매도: 오늘 판 300 + 200 = 5%
    assert check_set(st, [sell("005930", 201)]).lines[0].together == ("VOLUME_LIMIT",)   # 시장 영향이라 매도도 봐요
    for gone in ({}, {"005930": MarketFacts(1_000_000, (), prev_volume=0)}):        # 거래량을 모르면 막아요
        assert check_set(replace(st, market=gone), [buy("005930", 1)]).lines[0].together == ("NO_VOLUME",)
    assert check_set(replace(st, guide=Guide(weight_pct=None)), [sell("005930", 400)]).ok    # 한도 없음 (7%)
