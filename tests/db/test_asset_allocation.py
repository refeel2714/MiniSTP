"""목표 자산배분 (R-122, D10): 자산군·상세분류, 종목별 자산군 이력, 지침별 목표, 현황과 리밸런싱 주문안."""
import datetime as dt
from decimal import Decimal

import pytest

from db.test_approval import as_, team  # noqa: F401

from db.test_erp import DAY, _a_day
from db.test_ops import URL, books, broker, conn  # noqa: F401
from ministp import __main__ as cli
from ministp import approval, codes
from ministp import asset_allocation as aa
from ministp.asset_allocation import AssetAllocationError
from ministp.basket import load_portfolio
from ministp.ops import open_books

psycopg = pytest.importorskip("psycopg")
NOW = dt.datetime(2026, 11, 20, 16)
ENV = {"MINISTP_DATABASE_URL": URL}


def _open(conn, broker):  # noqa: F811
    broker.set_day(DAY)
    open_books(books(conn), broker, DAY)


def test_codes_are_seeded_and_the_company_can_add_its_own(conn, broker):  # noqa: F811
    _open(conn, broker)
    assert [c for c, _ in aa.class_codes(conn)] == ["KR_EQ", "GL_EQ", "BOND", "ALT", "CASH", "KR_DRV"]
    subs = dict(aa.class_codes(conn, "ASSET_SUBCLASS"))
    assert {"CASH_RP", "CASH_CD", "CASH_CP", "BOND_KTB", "KR_DRV_IRS", "KR_DRV_TRS", "KR_DRV_CRS"} <= set(subs)
    assert all(any(s.startswith(c + "_") for c, _ in aa.class_codes(conn)) for s in subs)
    with as_("kim"):
        codes.add_code(conn, "ASSET_SUBCLASS", "CASH_DEPO_BANK", "은행 정기예금")   # 법인이 더하는 그룹
    assert codes.check(conn) == []


def test_stocks_are_domestic_equity_until_set_and_etfs_are_unclassified(conn, broker):  # noqa: F811
    _open(conn, broker)
    got = aa.classify(conn, [("005930", "STOCK"), ("069500", "ETF")], DAY)
    assert (got["005930"].class_code, got["005930"].subclass_code, got["005930"].method) == ("KR_EQ", "KR_EQ_COMMON", aa.AUTO)
    assert (got["069500"].class_code, got["069500"].method) == (None, aa.UNSET)
    later = DAY + dt.timedelta(days=3)
    with as_("kim"):
        aa.set_class(conn, "069500", "kr_eq", "KR_EQ_INDEX", DAY, "시장대표 ETF", DAY)
        aa.set_class(conn, "069500", "KR_DRV", None, later, "다시 봄", DAY)
        for args, msg in ((("069500", "NOPE", None), "사용 중인 자산군"),
                          (("069500", "BOND", "CASH_CD"), "BOND_로 시작"),
                          (("069500", "BOND", "BOND_NOPE"), "사용 중인 상세분류"),
                          (("999999", "BOND", None), "없는 종목"),
                          (("069500", "KR_DRV", None), "이미")):
            with pytest.raises(AssetAllocationError, match=msg):
                aa.set_class(conn, *args, later, "잘못", DAY)
        with pytest.raises(AssetAllocationError, match="시작일"):
            aa.set_class(conn, "069500", "BOND", None, DAY, "거꾸로", DAY)
        with pytest.raises(AssetAllocationError, match="사유"):
            aa.set_class(conn, "069500", "BOND", None, later, " ", DAY)
    assert aa.classify(conn, [("069500", "ETF")], DAY)["069500"].subclass_code == "KR_EQ_INDEX"
    assert aa.classify(conn, [("069500", "ETF")], later)["069500"].class_code == "KR_DRV"
    assert [r[:3] for r in aa.class_history(conn, "069500")] == [("KR_DRV", None, later), ("KR_EQ", "KR_EQ_INDEX", DAY)]
    with pytest.raises(psycopg.errors.CheckViolation):              # DB도 상세분류가 자산군 것인지 봐요
        conn.execute("insert into instrument_asset_classes (symbol, class_code, subclass_code, effective_from, reason,"
                     " set_by) values ('069500', 'BOND', 'CASH_CD', %s, '직접', 'x')", (DAY,))
    with pytest.raises(psycopg.errors.InsufficientPrivilege):        # 고치지 않아요
        conn.execute("update instrument_asset_classes set class_code = 'BOND'")
    assert conn.execute("select action from audit_log order by id desc limit 1").fetchone()[0] == "ASSET_CLASS_SET"


def test_name_hints_only_suggest(conn):  # noqa: F811
    assert aa.suggest("KODEX 국고채3년", "ETF") == ("BOND", "BOND_KTB")
    assert aa.suggest("TIGER CD금리투자KIS(합성)", "ETF") == ("CASH", "CASH_CD")
    assert aa.suggest("KODEX 200선물인버스2X", "ETF") == ("KR_DRV", "KR_DRV_ETF")
    assert aa.suggest("TIGER 미국S&P500", "ETF") == ("GL_EQ", "GL_EQ_US")
    assert aa.suggest("KODEX 골드선물(H)", "ETF") == ("ALT", "ALT_GOLD")
    assert aa.suggest("KODEX 200", "ETF") == ("KR_EQ", "KR_EQ_INDEX")
    assert aa.suggest("삼성전자", "STOCK") == ("KR_EQ", "KR_EQ_COMMON")


def test_targets_are_one_set_per_guide_that_adds_up_to_100(conn, broker):  # noqa: F811
    _open(conn, broker)
    later = DAY + dt.timedelta(days=3)
    spec = "KR_EQ=40:35:45:WARN:069500,BOND=25:20:30,CASH=35:30:40"
    with as_("kim"):
        with pytest.raises(AssetAllocationError, match="미분류"):      # 대표 종목은 그 자산군 종목이어야 해요
            aa.set_targets(conn, "G01", aa.parse_targets(spec), DAY, "제정", DAY)
        aa.set_class(conn, "069500", "KR_EQ", "KR_EQ_INDEX", DAY, "시장대표", DAY)
        t = aa.set_targets(conn, "G01", aa.parse_targets(spec), DAY, "자금운용 규정", DAY)
        assert [(x.class_code, x.target, x.lower, x.upper, x.over_buy, x.rep_symbol) for x in t.targets] == [
            ("KR_EQ", 40, 35, 45, "WARN", "069500"), ("BOND", 25, 20, 30, "NONE", None), ("CASH", 35, 30, 40, "NONE", None)]
        for text, msg in (("KR_EQ=40,BOND=50", "합계가 90"), ("KR_EQ=50:55:60,BOND=50", "하한"),
                          ("KR_EQ=50,KR_EQ=50", "두 번"), ("KR_EQ=50:::MAYBE,BOND=50", "넘는 매수"),
                          ("NOPE=50,BOND=50", "사용 중인 자산군"), ("KR_EQ=50:::NONE:005930,BOND=50", "없어요"),
                          ("KR_EQ=100.001", "0.01 단위"), ("KR_EQ", "형식")):
            with pytest.raises(AssetAllocationError, match=msg):
                aa.set_targets(conn, "G01", aa.parse_targets(text), later, "잘못", DAY)
        with pytest.raises(AssetAllocationError, match="지침 없음"):
            aa.set_targets(conn, "G00", aa.parse_targets("CASH=100"), later, "없음", DAY)
        with pytest.raises(AssetAllocationError, match="없는 지침"):
            aa.set_targets(conn, "G09", aa.parse_targets("CASH=100"), later, "없음", DAY)
        aa.set_targets(conn, "G01", aa.parse_targets("CASH=100"), later, "전부 현금", DAY)
        with pytest.raises(AssetAllocationError, match="시작일"):
            aa.set_targets(conn, "G01", aa.parse_targets("CASH=100"), DAY, "거꾸로", DAY)
    assert aa.targets_on(conn, "G01", DAY).of("KR_EQ").target == 40
    assert [x.class_code for x in aa.targets_on(conn, "G01", later).targets] == ["CASH"]
    assert aa.targets_on(conn, "G01", DAY - dt.timedelta(days=1)) is None
    assert len(aa.target_history(conn, "G01")) == 2
    sid = aa.targets_on(conn, "G01", DAY).set_id
    with pytest.raises(psycopg.errors.CheckViolation):              # DB도 합계 100을 봐요 (트랜잭션 끝에)
        with conn.transaction():
            conn.execute("insert into allocation_target_sets (guide_id, effective_from, reason, set_by)"
                         " values ('G01', %s, '직접', 'x')", (later,))
            conn.execute("insert into allocation_targets (set_id, class_code, target_pct, lower_pct, upper_pct)"
                         " values (currval('allocation_target_sets_set_id_seq'), 'CASH', 90, 90, 90)")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("delete from allocation_targets where set_id = %s", (sid,))


def test_status_and_rebalance_plan_from_the_account(conn, broker):  # noqa: F811
    _a_day(conn, broker)
    b = books(conn)
    pf = load_portfolio(b, conn, DAY, NOW)
    st = aa.account_status(conn, b, pf, DAY)
    held = pf.held_qty["069500"] * pf.prices["069500"]
    assert st.total == held + pf.projected_cash and st.target_set is None
    assert [(c.class_code, c.value) for c in st.classes] == [("CASH", pf.projected_cash), (None, held)]
    assert [c.state for c in st.classes] == [aa.NO_TARGET, aa.UNSET]
    with pytest.raises(AssetAllocationError, match="목표 자산배분이 없어요"):
        aa.plan_for(conn, b, pf, DAY)
    with as_("kim"):
        aa.set_class(conn, "069500", "KR_EQ", "KR_EQ_INDEX", DAY, "시장대표", DAY)
        aa.set_targets(conn, "G01", aa.parse_targets("KR_EQ=20:15:25::069500,BOND=10:5:15,CASH=70:65:75"), DAY,
                       "제정", DAY)
    st, lines = aa.plan_for(conn, b, pf, DAY)
    eq = next(c for c in st.classes if c.class_code == "KR_EQ")
    assert eq.state == aa.UNDER and eq.weight == Decimal(held * 100 / st.total).quantize(Decimal("0.01"))
    assert st.to_target(eq) == round(st.total * Decimal("0.2")) - held
    assert [c.class_code for c in st.classes] == ["KR_EQ", "BOND", "CASH"]   # 목표가 있으면 0원 자산군도 보여요
    price = pf.prices["069500"]
    assert [(ln.class_code, ln.symbol, ln.side, ln.qty) for ln in lines] == [
        ("KR_EQ", "069500", "BUY", st.to_target(eq) // price), ("BOND", None, None, 0)]
    assert lines[1].note == "대표 종목을 정하지 않았어요"
    after = aa.after_weights(st, lines)
    assert abs(after["KR_EQ"] - 20) < 1 and after["CASH"] + after["KR_EQ"] == Decimal(100)


def test_alloc_commands_and_rebalance_request(conn, broker, capsys):  # noqa: F811
    import getpass
    _a_day(conn, broker)
    kw = dict(environ=ENV, now=lambda: NOW)
    assert cli.run(["alloc", "set", "069500", "KR_EQ", "KR_EQ_INDEX", "--reason", "시장대표", "--from", str(DAY)], **kw) == 0
    assert "국내주식 · 시장대표" in capsys.readouterr().out
    assert cli.run(["alloc", "target", "G01", "KR_EQ=20:15:25:WARN:069500,CASH=80:75:85", "--reason", "제정",
                    "--from", str(DAY)], **kw) == 0
    assert "대표 종목 069500" in capsys.readouterr().out
    assert cli.run(["alloc", "status"], **kw) == 0
    out = capsys.readouterr().out
    assert "하한 미달" in out and "총자산" in out
    assert cli.run(["alloc", "rebalance"], **kw) == 0
    out = capsys.readouterr().out
    assert "매수 069500" in out and "--request" in out
    me = getpass.getuser()
    assert cli.run(["user", "add", me, "운영자"], **kw) == 0
    for right in ("RIGHTS_ADMIN", "ORDER_WRITE"):
        assert cli.run(["right", "grant", me, right], **kw) == 0
    capsys.readouterr()
    assert cli.run(["alloc", "rebalance", "--request"], **kw) == 0
    assert "바스켓 요청" in capsys.readouterr().out
    reqs = approval.requests(conn, account_id="A0001")
    assert len(reqs) == 1 and reqs[0].order_type == "BASKET" and reqs[0].lines[0].symbol == "069500"
    assert cli.run(["alloc", "classes"], **kw) == 0 and "CASH 현금성" in capsys.readouterr().out
    assert cli.run(["alloc", "targets", "G01"], **kw) == 0 and "오늘 적용" in capsys.readouterr().out


def test_buys_over_a_class_upper_bound_warn_or_block(conn, broker):  # noqa: F811
    from dataclasses import replace

    from ministp.ledger import Side
    from ministp.precheck import ClassCaps, Proposed, check_set
    _a_day(conn, broker)
    b = books(conn)
    pf = load_portfolio(b, conn, DAY, NOW)
    assert pf.classes is None                                       # 목표가 없으면 보지 않아요
    with as_("kim"):
        aa.set_targets(conn, "G01", aa.parse_targets("KR_EQ=20:15:25:WARN,CASH=80:75:85:BLOCK"), DAY, "제정", DAY)
    pf = load_portfolio(b, conn, DAY, NOW)
    assert pf.classes.caps == {"KR_EQ": (Decimal(25), "WARN", "국내주식")}   # 현금성은 예수금이 섞여 보지 않아요
    state, price = pf.state(), pf.prices["069500"]
    over = Proposed("069500", Side.BUY, pf.total_assets * 27 // 100 // price, price)
    small = Proposed("069500", Side.BUY, 1, price)
    unknown = check_set(state, [small])                            # ETF는 아직 미분류: 경고만
    assert unknown.ok and unknown.lines[0].warnings == ("CLASS_UNKNOWN",)
    with as_("kim"):
        aa.set_class(conn, "069500", "KR_EQ", "KR_EQ_INDEX", DAY, "시장대표", DAY)
    state = load_portfolio(b, conn, DAY, NOW).state()
    warned = check_set(state, [small, over])                       # 앞 줄까지 쌓아서 봐요
    assert warned.lines[0].warnings == () and warned.lines[1].warnings == ("CLASS_UPPER_WARN",)
    assert warned.lines[1].post_class > 25 and not any(ln.together for ln in warned.lines)
    blocking = replace(state, classes=ClassCaps(state.classes.class_of, {"KR_EQ": (Decimal(25), "BLOCK", "국내주식")}))
    blocked = check_set(blocking, [over])
    assert blocked.lines[0].together == ("CLASS_UPPER",) and not blocked.ok
    assert check_set(blocking, [Proposed("069500", Side.SELL, 1, price)]).ok    # 줄이는 매도는 막지 않아요
