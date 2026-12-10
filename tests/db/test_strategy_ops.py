"""전략 운용 (R-125, D11): 전략·버전·승인 이력, 신호 → 바스켓 결재 요청, 전략 주문 근거."""
import datetime as dt

import pytest

from db.test_approval import as_, team  # noqa: F401
from db.test_erp import DAY
from db.test_ops import CAL, URL, books, broker, conn  # noqa: F401
from ministp import approval, codes
from ministp import strategy_ops as so
from ministp.basket import load_portfolio
from ministp.ops import daily_close
from ministp.strategy_ops import StrategyError

psycopg = pytest.importorskip("psycopg")
NOW = dt.datetime(2026, 11, 20, 16)          # 금요일 장 마감 뒤
NEXT = dt.date(2026, 11, 23)                 # 다음 영업일(월)
SPEC = {"kind": "MAX_WEIGHT", "symbol": "069500", "cap": 20, "buffer_pp": 0.5}
TEXT = "컴플라이언스 가이드 선 내에서 KODEX 200 편입비를 최대로 높이고, 종가가 한도를 넘으면 다음 날 시가에 팔아줘."


def _approved(conn):  # noqa: F811
    """lee가 쓰고 park이 승인한 T001 v1."""
    with as_("lee"):
        sid = so.add(conn, "A0001", "KODEX 최대 편입", DAY)
        so.save_version(conn, sid, TEXT, SPEC, DAY, "처음")
        so.request(conn, sid, DAY)
    with as_("park"):
        so.approve(conn, sid, DAY)
    return sid


def test_versions_need_another_person_to_approve_and_the_last_approved_one_runs(team):  # noqa: F811
    conn = team  # noqa: F811
    with as_("lee"):
        sid = so.add(conn, "A0001", "KODEX 최대 편입", DAY)
        assert sid == "T001" and so.add(conn, "A0001", "둘째", DAY) == "T002"
        with pytest.raises(StrategyError, match="아직 버전이 없어요"):
            so.request(conn, sid, DAY)
        v1 = so.save_version(conn, sid, TEXT, SPEC, DAY, "처음")
        assert (v1.version, v1.status, v1.kind, v1.spec["cap"]) == (1, "DRAFT", "MAX_WEIGHT", "20")
        assert v1.spec_hash == so.spec_hash(v1.spec)
        with pytest.raises(StrategyError, match="바뀐 것이 없으면"):
            so.save_version(conn, sid, TEXT, {**SPEC, "cap": "20.0"}, DAY)
        with pytest.raises(StrategyError, match="모르는 항목"):
            so.save_version(conn, sid, TEXT, {**SPEC, "pair": "005935"}, DAY)
        assert so.request(conn, sid, DAY).status == "REQUESTED"
        with pytest.raises(StrategyError, match="쓴 사람\\(lee\\)은 승인하지 못해요"):
            so.approve(conn, sid, DAY)
    with as_("kim"):                         # 셀프 승인 권한이 있어도 전략은 쓴 사람이 아니어야 해요
        so.reject(conn, sid, DAY, "여유를 1%p로")
    assert so.get(conn, sid).status == "REJECTED"
    with as_("lee"):
        with pytest.raises(StrategyError, match="반려이라 승인 요청하지 않아요"):
            so.request(conn, sid, DAY)
        so.save_version(conn, sid, TEXT, {**SPEC, "buffer_pp": 1}, DAY, "여유 1%p")
        so.request(conn, sid, DAY)
    with as_("park"):
        v2 = so.approve(conn, sid, DAY)
    s = so.get(conn, sid)
    assert (v2.status, v2.approved_by, s.status, s.active.version) == ("ACTIVE", "park", "ACTIVE", 2)
    assert [v.status for v in s.versions] == ["REJECTED", "ACTIVE"]
    with as_("lee"):                         # v3을 승인하면 v2는 끝남
        so.save_version(conn, sid, TEXT, {**SPEC, "buffer_pp": 1, "band_pp": 1}, DAY, "허용 폭 1%p")
        so.request(conn, sid, DAY)
    assert so.get(conn, sid).active.version == 2          # 승인 전에는 v2가 돌아요
    with as_("kim"):
        so.approve(conn, sid, DAY)
    assert [v.status for v in so.get(conn, sid).versions] == ["REJECTED", "SUPERSEDED", "ACTIVE"]
    with as_("lee"):
        with pytest.raises(StrategyError, match="사유"):
            so.stop(conn, sid, DAY, " ")
        assert so.stop(conn, sid, DAY, "시장 급변").status == "STOPPED"
        assert so.get(conn, sid).active is None and so.get(conn, sid).status == "STOPPED"
        assert so.request(conn, sid, DAY).status == "REQUESTED"         # 중지 뒤 다시 올림
    assert [(e[1], e[2], e[4]) for e in so.events(conn, sid)] == [
        (1, "REQUEST", "lee"), (1, "REJECT", "kim"), (2, "REQUEST", "lee"), (2, "APPROVE", "park"),
        (3, "REQUEST", "lee"), (3, "APPROVE", "kim"), (3, "STOP", "lee"), (3, "REQUEST", "lee")]
    assert [r[0] for r in conn.execute("select action from audit_log where action like 'STRATEGY%%' order by id")][:4] == [
        "STRATEGY_ADD", "STRATEGY_ADD", "STRATEGY_VERSION", "STRATEGY_REQUEST"]
    assert codes.check(conn) == [] and so.check(conn) == []


def test_the_database_keeps_the_order_and_the_separation_of_duties_too(team):  # noqa: F811
    conn = team  # noqa: F811
    with as_("lee"):
        sid = so.add(conn, "A0001", "KODEX", DAY)
        so.save_version(conn, sid, TEXT, SPEC, DAY)
    for sql, args in (("insert into strategy_events (strategy_id, version, action, acted_by) values (%s, 1, 'APPROVE', 'park')",
                       (sid,)),                                                     # 요청 없이 승인
                      ("insert into strategy_versions (strategy_id, version, kind, source_text, spec, spec_hash, written_by)"
                       " values (%s, 3, 'MAX_WEIGHT', 'x', '{\"kind\": \"MAX_WEIGHT\"}', repeat('a', 64), 'lee')", (sid,))):
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(sql, args)
    conn.execute("insert into strategy_events (strategy_id, version, action, acted_by) values (%s, 1, 'REQUEST', 'lee')",
                 (sid,))
    with pytest.raises(psycopg.errors.CheckViolation, match="author"):
        conn.execute("insert into strategy_events (strategy_id, version, action, acted_by) values (%s, 1, 'APPROVE', 'lee')",
                     (sid,))
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("update strategy_versions set spec_hash = repeat('b', 64)")
    with pytest.raises(approval.ApprovalError, match="권한이 없어요"):
        with as_("nobody"):
            so.add(conn, "A0001", "권한 없음", DAY)


def test_an_approved_version_turns_its_signal_into_one_basket_request_with_its_evidence(team, broker):  # noqa: F811
    conn = team  # noqa: F811
    daily_close(books(conn), broker, DAY)    # 종가 80,540
    sid = _approved(conn)
    b = books(conn)
    pf = load_portfolio(b, conn, DAY, NOW)
    [sig] = so.signals(b, pf, DAY, CAL, NOW)
    price = pf.prices["069500"]
    want = int(pf.total_assets * 0.195) // price
    assert [(ln.symbol, ln.side, ln.qty) for ln in sig.orders] == [("069500", "BUY", want - 1)]
    assert sig.check == "통과" and sig.can_request and not sig.intraday
    assert sig.inputs["spec_hash"] == sig.version.spec_hash and sig.inputs["cap_source"] == "명세"
    assert not so.signals(b, pf, DAY, CAL, dt.datetime(2026, 11, 20, 10))[0].can_request    # 장중에는 올리지 않아요
    with as_("lee"):
        with pytest.raises(StrategyError, match="장중"):
            so.request_signal(b, pf, sid, DAY, CAL, dt.datetime(2026, 11, 20, 10))
        keys, _ = so.request_signal(b, pf, sid, DAY, CAL, NOW)
        assert [str(k) for k in keys] == ["20261123-1"]
        with pytest.raises(StrategyError, match="이미 결재 요청했어요 \\(11-23 R0001\\)"):
            so.request_signal(b, pf, sid, DAY, CAL, NOW)
    [req] = approval.requests(conn, account_id="A0001")
    assert (req.trade_date, req.order_type, req.created_by, req.lines[0].qty, req.lines[0].limit_price) == (
        NEXT, "BASKET", "lee", want - 1, None)
    [row] = so.orders(conn, strategy_id=sid)
    assert row[:7] == (NEXT, 1, sid, 1, sig.version.spec_hash, DAY, "PENDING")
    assert row[8]["symbols"]["069500"]["price"] == price and row[8]["result"][0]["qty"] == want - 1
    assert so.signals(b, pf, DAY, CAL, NOW)[0].requested == "11-23 R0001"
    with as_("park"):                         # 반려되면 같은 신호일에 다시 올릴 수 있어요
        approval.reject(conn, "A0001", DAY, keys, "다시")
    assert so.signals(b, pf, DAY, CAL, NOW)[0].requested == ""
    with pytest.raises(psycopg.errors.CheckViolation):   # 다른 해시로는 전략 주문을 남기지 못해요
        conn.execute("insert into strategy_orders (trade_date, request_no, strategy_id, version, spec_hash, signal_date,"
                     " inputs) values (%s, 1, %s, 1, repeat('c', 64), %s, '{}')", (NEXT, sid, DAY))
    assert conn.execute("select action from audit_log where action like 'STRATEGY%%' order by id desc limit 1"
                        ).fetchone()[0] == "STRATEGY_ORDER"


def test_a_strategy_without_an_approved_version_has_no_signal(team, broker):  # noqa: F811
    conn = team  # noqa: F811
    with as_("lee"):
        sid = so.add(conn, "A0001", "KODEX", DAY)
        so.save_version(conn, sid, TEXT, SPEC, DAY)
    b = books(conn)
    pf = load_portfolio(b, conn, DAY, NOW)
    assert so.signals(b, pf, DAY, CAL, NOW) == []
    with as_("lee"), pytest.raises(StrategyError, match="운용 중인 버전이 없어요"):
        so.request_signal(b, pf, sid, DAY, CAL, NOW)



def test_a_spec_changed_behind_the_approval_is_not_traded(team, broker):  # noqa: F811
    """트리거를 끄고 명세를 바꿔도 실행기는 해시가 맞지 않는 버전으로 계산하지 않고, 점검이 알려요."""
    conn = team  # noqa: F811
    daily_close(books(conn), broker, DAY)
    sid = _approved(conn)
    with conn.transaction():
        conn.execute("set local session_replication_role = replica")
        conn.execute("""update strategy_versions set spec = jsonb_set(spec, '{cap}', '"90"')""")
    b = books(conn)
    [sig] = so.signals(b, load_portfolio(b, conn, DAY, NOW), DAY, CAL, NOW)
    assert "명세 해시" in sig.problem and not sig.orders and not sig.can_request
    assert so.check(conn) == [f"{sid} v1: 명세 해시가 명세와 맞지 않아요"]

def test_strategy_commands(team, broker, capsys):  # noqa: F811
    import getpass

    from ministp import __main__ as cli
    conn = team  # noqa: F811
    daily_close(books(conn), broker, DAY)
    me = getpass.getuser()
    with as_("kim"):
        approval.add_user(conn, me, "운영자", DAY)
        for right in ("ORDER_WRITE", "ORDER_APPROVE"):
            approval.grant(conn, me, right, DAY)
    kw = dict(environ={"MINISTP_DATABASE_URL": URL}, now=lambda: NOW)
    assert cli.run(["strategy", "add", "KODEX 최대 편입"], **kw) == 0
    assert "전략 T001" in capsys.readouterr().out
    assert cli.run(["strategy", "save", "T001", "--source", TEXT, "--spec", "{kind: MAX_WEIGHT, symbol: '069500', cap: 20}"],
                   **kw) == 0
    assert "T001 v1 저장 (최대 편입" in capsys.readouterr().out
    assert cli.run(["strategy", "save", "T001", "--source", TEXT, "--spec", "{kind: MAX_WEIGHT, symbol: '069500', x: 1}"],
                   **kw) == 1
    assert "모르는 항목이 있어요: x" in capsys.readouterr().out
    assert conn.execute("select action, outcome from audit_log order by id desc limit 1").fetchone() == (
        "STRATEGY_VERSION", "REFUSED")
    assert cli.run(["strategy", "request", "T001"], **kw) == 0
    assert cli.run(["strategy", "approve", "T001"], **kw) == 1           # 쓴 사람은 승인하지 못해요
    assert "승인하지 못해요" in capsys.readouterr().out
    with as_("park"):
        so.approve(conn, "T001", DAY)
    assert cli.run(["strategy", "list"], **kw) == 0
    assert "T001 KODEX 최대 편입 · 운용 중 · 운용 v1 (최대 편입" in capsys.readouterr().out
    assert cli.run(["strategy", "show", "T001"], **kw) == 0
    out = capsys.readouterr().out
    assert "v1 원문: 컴플라이언스" in out and "조건     매도" in out and "v1 승인 · park" in out
    assert cli.run(["strategy", "signal"], **kw) == 0
    out = capsys.readouterr().out
    assert "T001 KODEX 최대 편입 v1: KODEX 200 매수" in out and "묶음 검증 통과" in out and "--request" in out
    assert cli.run(["strategy", "signal", "--request", "T001"], **kw) == 0
    assert "2026-11-23 주문 바스켓 요청 1" in capsys.readouterr().out
    assert cli.run(["strategy", "show", "T001"], **kw) == 0
    assert "전략 주문 2026-11-23 요청 1 · v1 · 신호일 2026-11-20 · PENDING · 1줄" in capsys.readouterr().out
    assert cli.run(["strategy", "stop", "T001", "--reason", "점검"], **kw) == 0
    assert "T001 v1: 중지." in capsys.readouterr().out
