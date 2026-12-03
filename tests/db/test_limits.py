"""투자 지침 (R-107): 한도 종류와 지침(한도 묶음)을 만들고 계좌에 매핑해요. 주문 전 검증과 바스켓이 계좌의 그날
지침을 읽어요."""
import datetime as dt
from decimal import Decimal

import pytest

from db.test_approval import DAY, NOW, as_, team  # noqa: F401
from db.test_ops import books, broker, conn  # noqa: F401
from ministp import __main__ as cli
from ministp import approval, limits
from ministp.accounts import add_account
from ministp.approval import ApprovalError, Line
from ministp.ledger import Side
from ministp.limits import NO_GUIDE, Guide, LimitError
from ministp.ops import open_books
from ministp.store import DEFAULT_ACCOUNT as A
from ministp.store.postgres import DEFAULT_COMPANY

psycopg = pytest.importorskip("psycopg")
BUY = Side.BUY


def test_a_new_database_maps_the_default_account_to_the_default_guide(conn, broker):  # noqa: F811
    broker.set_day(DAY)
    open_books(books(conn), broker, DAY)
    assert [g[:2] for g in limits.guides(conn)] == [("G00", "지침 없음"), ("G01", "기본 지침")]
    assert limits.guide_on(conn, A, DAY) == Guide(guide_id="G01", name="기본 지침")      # 종목당 30%, 나머지 없음
    assert [(r.kind, r.value) for r in limits.rows_on(conn, "G01", DAY)] == [
        ("SYMBOL_WEIGHT", Decimal(30)), ("TOTAL_STOCK", None), ("DAILY_BUY", None), ("ORDER_VALUE", None),
        ("OWNERSHIP", None), ("PRICE_DEVIATION", None), ("FLAGGED_BUY", None), ("VOLUME_SHARE", None)]
    assert limits.accounts_of(conn, "G01", DAY)[0][:2] == (A, "기본 계좌")
    with as_("kim"):                                                 # 새 계좌는 G00(지침 없음)으로 시작
        add_account(conn, "A0002", DEFAULT_COMPANY, "단일종목 계좌", credential_ref="KIS_2", opened_on=DAY)
    assert limits.guide_on(conn, "A0002", DAY) is NO_GUIDE and limits.assigned_on(conn, "A0002", DAY) == ("G00", DAY)
    assert limits.assigned_on(conn, "A0002", DAY - dt.timedelta(days=1)) == ("G00", None)   # 개설 전
    assert [a for a, *_ in limits.accounts_of(conn, "G00", DAY)] == ["A0002"]
    with as_("kim"):
        with pytest.raises(LimitError, match="'지침 없음' 자리"):
            limits.add_guide(conn, "G00", "다른 지침", DAY)
        with pytest.raises(LimitError, match="한도를 넣지 않아요"):
            limits.set_limit(conn, "G00", "SYMBOL_WEIGHT", "10", DAY, "지침 없음에 한도", DAY)
    with pytest.raises(psycopg.errors.CheckViolation):              # DB도 막아요
        conn.execute("insert into guide_limits (guide_id, limit_kind, limit_value, effective_from, reason, set_by)"
                     " values ('G00', 'SYMBOL_WEIGHT', 10, %s, '직접', 'x')", (DAY,))
    with pytest.raises(psycopg.errors.NotNullViolation):            # 매핑의 지침 ID는 비지 않아요
        conn.execute("insert into account_guides (account_id, effective_from, reason, set_by)"
                     " values ('A0002', %s, '직접', 'x')", (DAY,))


def test_limits_belong_to_the_guide_and_each_change_is_a_new_row(conn, broker):  # noqa: F811
    broker.set_day(DAY)
    open_books(books(conn), broker, DAY)
    later = DAY + dt.timedelta(days=3)
    with as_("kim"):
        limits.add_guide(conn, "G02", "  소형주   주의 ", DAY, "시장 영향")
        with pytest.raises(LimitError, match="이미 있는 지침"):
            limits.add_guide(conn, "G02", "또", DAY)
        for bad in ("G1", "X02", "G100", ""):
            with pytest.raises(LimitError, match="G와 숫자"):
                limits.add_guide(conn, bad, "이름", DAY)
        limits.set_limit(conn, "G02", "DAILY_BUY", "50,000,000", DAY, "지침 제정", DAY)
        limits.set_limit(conn, "G02", "OWNERSHIP", "3", DAY, "시총 3% 아래", DAY)
        limits.set_limit(conn, "G02", "FLAGGED_BUY", "on", DAY, "주의 종목", DAY)
        limits.set_limit(conn, "G02", "OWNERSHIP", "2.5", later, "지침 개정", DAY)
        with pytest.raises(LimitError, match="이미 2.5%"):
            limits.set_limit(conn, "G02", "OWNERSHIP", "2.50", later, "같은 값", DAY)
        with pytest.raises(LimitError, match="시작일"):
            limits.set_limit(conn, "G02", "OWNERSHIP", "2", DAY, "거꾸로", DAY)
        with pytest.raises(LimitError, match="없는 지침"):
            limits.set_limit(conn, "G09", "OWNERSHIP", "2", DAY, "없음", DAY)
        for kind, bad in (("SYMBOL_WEIGHT", "101"), ("OWNERSHIP", "0.001"), ("DAILY_BUY", "0"),
                          ("DAILY_BUY", "12.5"), ("ORDER_VALUE", "abc"), ("FLAGGED_BUY", "maybe"), ("NOPE", "1")):
            with pytest.raises(LimitError):
                limits.set_limit(conn, "G02", kind, bad, later, "잘못", DAY)
        with pytest.raises(LimitError, match="사유"):
            limits.set_limit(conn, "G02", "ORDER_VALUE", "1000000", DAY, " ", DAY)
        limits.set_limit(conn, "G02", "DAILY_BUY", "none", later, "한도 없앰", DAY)
        limits.assign(conn, A, "G02", later, "소형주 편입", DAY)
    assert [g[:3] for g in limits.guides(conn)][2] == ("G02", "소형주 주의", "시장 영향")
    assert limits.guide_on(conn, A, DAY).guide_id == "G01"                        # 매핑도 적용 시작일부터
    assert limits.guide_on(conn, A, later) == Guide(weight_pct=None, ownership_pct=Decimal("2.5"), block_flagged=True,
                                                    guide_id="G02", name="소형주 주의")
    assert [(h[0], h[3], h[4]) for h in limits.history(conn, "G02")] == [
        ("DAILY_BUY", None, later), ("OWNERSHIP", Decimal("2.5"), later), ("FLAGGED_BUY", True, DAY),
        ("OWNERSHIP", Decimal(3), DAY), ("DAILY_BUY", 50_000_000, DAY)]
    row = conn.execute("select action, target, detail from audit_log where action = 'LIMIT_SET'"
                       " order by id desc limit 1").fetchone()
    assert row[1] == "G02:DAILY_BUY" and row[2]["before"] == "50000000" and row[2].get("after") is None
    for table in ("investment_guides", "guide_limits", "account_guides"):           # 고치지 않아요
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(f"delete from {table}")


def test_users_make_limit_kinds_and_set_the_gap_below_the_breach_line(conn, broker):  # noqa: F811
    broker.set_day(DAY)
    open_books(books(conn), broker, DAY)
    seeded = {k.code: k for k in limits.kinds(conn)}
    assert list(seeded) == list(limits.MEASURES) and all(k.code == k.measure for k in seeded.values())
    assert seeded["OWNERSHIP"].breach == 5 and seeded["PRICE_DEVIATION"].breach == 30
    assert seeded["SYMBOL_WEIGHT"].breach is None and seeded["OWNERSHIP"].scope == "외부"
    with as_("kim"):
        k = limits.add_kind(conn, "major_holder", " 주요주주   지분율 ", "OWNERSHIP", DAY, "10", "주요주주 10%")
        assert (k.code, k.name, k.breach, k.sort_order, k.in_use) == ("MAJOR_HOLDER", "주요주주 지분율", 10, 9, True)
        for code, measure, breach, why in (("MAJOR_HOLDER", "OWNERSHIP", None, "이미 있는"),
                                           ("1BAD", "OWNERSHIP", None, "코드"), ("NEW_KIND", "VOLUME", None, "계산 방식"),
                                           ("NEW_KIND", "FLAGGED_BUY", "1", "위반 기준을 두지"),
                                           ("NEW_KIND", "OWNERSHIP", "120", "100% 이하"),
                                           ("NEW_KIND", "DAILY_BUY", "1.5", "원 단위")):
            with pytest.raises(LimitError, match=why):
                limits.add_kind(conn, code, "이름", measure, DAY, breach)
        with pytest.raises(LimitError, match="위반 기준 5%보다 커요"):
            limits.set_limit(conn, "G01", "OWNERSHIP", "6", DAY, "선 넘게", DAY)
        row = limits.set_limit(conn, "G01", "OWNERSHIP", "3", DAY, "5% 보고선에서 2%p 아래", DAY)
        assert row.gap == 2 and limits.fmt_gap(row.measure, row.gap) == "2%p"
        limits.set_limit(conn, "G01", "MAJOR_HOLDER", "8", DAY, "주요주주 선에서 2%p 아래", DAY)
        limits.set_limit(conn, "G01", "TOTAL_STOCK", "90,000,000", DAY, "총액", DAY)
    rows = {r.kind: r for r in limits.rows_on(conn, "G01", DAY)}
    assert list(rows) == [*limits.MEASURES, "MAJOR_HOLDER"] and rows["MAJOR_HOLDER"].gap == 2
    assert rows["TOTAL_STOCK"].gap is None                                        # 위반 기준이 없으면 GAP도 없음
    top = limits.strictest(list(rows.values()))
    assert top["OWNERSHIP"].kind == "OWNERSHIP"                                     # 같은 계산 방식이면 더 엄한 쪽
    assert limits.guide_on(conn, A, DAY).ownership_pct == 3
    assert limits.guides_using(conn, "MAJOR_HOLDER", DAY) == ["G01"]
    with as_("kim"):
        with pytest.raises(LimitError, match=r"G01 3"):                             # 넣어 둔 한도보다 낮은 기준
            limits.set_kind(conn, "OWNERSHIP", DAY, breach="2")
        with pytest.raises(LimitError, match="바뀐 값이 없어요"):
            limits.set_kind(conn, "OWNERSHIP", DAY, breach="5.00", name="지분율")
        k = limits.set_kind(conn, "OWNERSHIP", DAY, name="지분율 (보고선)", breach="4", breach_basis="내규 4%")
        assert (k.name, k.breach, k.breach_basis) == ("지분율 (보고선)", 4, "내규 4%")
        limits.set_kind(conn, "OWNERSHIP", DAY, in_use=False)                      # 끄면 검증에서 빠져요
        assert limits.guide_on(conn, A, DAY).ownership_pct == 8
        with pytest.raises(LimitError, match="사용하지 않는 한도 종류"):
            limits.set_limit(conn, "G01", "OWNERSHIP", "2", DAY, "끈 종류", DAY)
        limits.set_kind(conn, "OWNERSHIP", DAY, in_use=True, breach=None)          # 위반 기준을 지워요
        with pytest.raises(LimitError, match="없는 한도 종류"):
            limits.set_limit(conn, "G01", "NOPE", "2", DAY, "없음", DAY)
    assert limits.kind(conn, "OWNERSHIP").breach is None
    detail = conn.execute("select detail from audit_log where action = 'LIMIT_KIND_SET' and outcome = 'DONE'"
                          " order by id limit 1").fetchone()[0]
    assert detail == {"name": ["지분율", "지분율 (보고선)"], "breach": ["5", "4"], "breach_basis":
                      [seeded["OWNERSHIP"].breach_basis, "내규 4%"]}
    conn.execute("update limit_kinds set name = '직접 고친 이름' where kind_code = 'DAILY_BUY'")   # 고치는 건 돼요
    for sql in ("update limit_kinds set measure = 'ORDER_VALUE' where kind_code = 'DAILY_BUY'",
                "update limit_kinds set kind_code = 'DAILY' where kind_code = 'DAILY_BUY'",
                "delete from limit_kinds where kind_code = 'MAJOR_HOLDER'"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):                  # 코드·계산 방식은 그대로, 지우지 않아요
            conn.execute(sql)
    with pytest.raises(psycopg.errors.CheckViolation):                             # 단위는 DB도 봐요
        conn.execute("insert into guide_limits (guide_id, limit_kind, limit_value, effective_from, reason, set_by)"
                     " values ('G01', 'MAJOR_HOLDER', 120, %s, '직접', 'x')", (DAY,))


def test_an_account_maps_to_one_guide_or_to_none(conn, broker):  # noqa: F811
    broker.set_day(DAY)
    open_books(books(conn), broker, DAY)
    later = DAY + dt.timedelta(days=1)
    with as_("kim"):
        with pytest.raises(LimitError, match="이미 G01"):
            limits.assign(conn, A, "G01", DAY, "같은 지침", DAY)
        with pytest.raises(LimitError, match="없는 지침"):
            limits.assign(conn, A, "G05", DAY, "없는 지침", DAY)
        with pytest.raises(LimitError, match="등록되지 않은 계좌"):
            limits.assign(conn, "A0999", "G01", DAY, "없는 계좌", DAY)
        limits.assign(conn, A, "none", later, "단일종목 투자로 바뀜", DAY)          # 'none'·'없음'은 지침 없음
        with pytest.raises(LimitError, match=r"이미 G00 \(지침 없음\)"):
            limits.assign(conn, A, "G00", later, "또", DAY)
        with pytest.raises(LimitError, match="시작일"):
            limits.assign(conn, A, "G01", DAY, "거꾸로", DAY)
    assert limits.guide_on(conn, A, DAY).guide_id == "G01" and limits.guide_on(conn, A, later) is NO_GUIDE
    assert limits.assigned_on(conn, A, later) == ("G00", later)
    assert [(g, n) for g, n, *_ in limits.assignments(conn, A)] == [("G00", "지침 없음"), ("G01", "기본 지침")]
    assert limits.accounts_of(conn, "G01", later) == []
    row = conn.execute("select account_id, target, detail from audit_log where action = 'GUIDE_ASSIGN'"
                       " and outcome = 'DONE' order by id desc limit 1").fetchone()
    assert row[0] == A and row[2]["before"] == "G01" and row[2]["after"] == "G00"


def test_guides_need_an_all_account_admin_and_mapping_an_account_admin(team):  # noqa: F811
    with as_("lee"):
        with pytest.raises(ApprovalError, match="권한 관리 권한이 없어요"):
            limits.set_limit(team, "G01", "ORDER_VALUE", "1000000", DAY, "작성자는 못 바꿔요", DAY)
        with pytest.raises(ApprovalError, match="권한 관리 권한이 없어요"):
            limits.add_guide(team, "G02", "작성자", DAY)
        with pytest.raises(ApprovalError, match="권한 관리 권한이 없어요"):
            limits.add_kind(team, "MY_KIND", "작성자 종류", "ORDER_VALUE", DAY)
        with pytest.raises(ApprovalError, match="권한 관리 권한이 없어요"):
            limits.set_kind(team, "OWNERSHIP", DAY, breach="4")
        with pytest.raises(ApprovalError, match="권한 관리 권한이 없어요"):
            limits.assign(team, A, None, DAY, "작성자", DAY)
    with as_("kim"):
        limits.set_limit(team, "G01", "ORDER_VALUE", "1000000", DAY, "관리자", DAY)
    with as_("kim"):                                              # 한 계좌의 권한 관리자는 매핑만 해요
        approval.add_user(team, "han", "한", DAY)
        approval.grant(team, "han", "RIGHTS_ADMIN", DAY, account_id=A)
    with as_("han"):
        with pytest.raises(ApprovalError, match="권한 관리 권한이 없어요"):
            limits.set_limit(team, "G01", "ORDER_VALUE", "2000000", DAY, "계좌 관리자", DAY)
        limits.assign(team, A, None, DAY, "계좌 관리자", DAY)


def test_requests_and_their_approval_read_the_guide_of_the_day(team):  # noqa: F811
    b = books(team)
    with as_("kim"):
        limits.set_limit(team, "G01", "DAILY_BUY", "1000000", DAY, "하루 백만 원", DAY)
    with as_("lee"):
        approval.submit(b, DAY, DAY, [Line("069500", BUY, 10, 80_000)], now=NOW)            # 80만 원
        with pytest.raises(ApprovalError, match="일일 매수 한도"):
            approval.submit(b, DAY, DAY, [Line("069500", BUY, 3, 80_000)], now=NOW)         # 앞 요청과 합쳐 104만
        approval.submit(b, DAY, DAY, [Line("069500", BUY, 2, 80_000)], now=NOW)             # 96만은 돼요
    with as_("kim"):
        limits.set_limit(team, "G01", "TOTAL_STOCK", "1000", DAY, "총 투자한도를 아주 낮게", DAY)
        limits.set_limit(team, "G01", "DAILY_BUY", "none", DAY, "일일 한도 없앰", DAY)
    with as_("lee"), pytest.raises(ApprovalError, match="총 투자한도"):
        approval.submit(b, DAY, DAY, [Line("069500", BUY, 1, 80_000)], now=NOW)
    with as_("lee"):
        approval.submit(b, DAY, DAY, [Line("069500", Side.SELL, 1, 80_000)], now=NOW)       # 매도는 걸리지 않아요
    with as_("kim"):
        limits.assign(team, A, None, DAY, "지침 없음", DAY)
    with as_("lee"):
        approval.submit(b, DAY, DAY, [Line("069500", BUY, 1, 80_000)], now=NOW)             # 지침 없음이면 안 걸려요


def test_guide_commands(conn, broker, capsys):  # noqa: F811
    from db.test_ops import URL
    broker.set_day(DAY)
    open_books(books(conn), broker, DAY)
    env = {"MINISTP_DATABASE_URL": URL}
    capsys.readouterr()

    def run(*argv):
        return cli.run(list(argv), environ=env, now=lambda: NOW)

    assert run("guide", "list") == 0
    out = capsys.readouterr().out
    assert "G00 지침 없음" in out and "G01 기본 지침" in out and "30%" in out and f"{A}: G01" in out
    assert run("guide", "add", "G02", "소형주 주의", "--desc", "시장 영향") == 0
    assert run("guide", "limit", "G02", "OWNERSHIP", "3", "시총 3% 아래") == 0
    assert "지분율 한도: 3%" in capsys.readouterr().out
    assert run("guide", "limit", "G02", "OWNERSHIP", "3", "같은 값") == 1
    assert "이미" in capsys.readouterr().out
    assert run("guide", "limit", "G02", "OWNERSHIP", "6", "보고선 위") == 1
    assert "위반 기준 5%보다 커요" in capsys.readouterr().out
    assert run("guide", "kind-add", "MAJOR_HOLDER", "주요주주 지분율", "OWNERSHIP", "--breach", "10",
               "--basis", "주요주주 10%") == 0
    assert "위반 기준 10%" in capsys.readouterr().out
    assert run("guide", "limit", "G02", "MAJOR_HOLDER", "8", "2%p 아래") == 0
    assert "위반 기준까지 2%p" in capsys.readouterr().out
    assert run("guide", "kind-set", "MAJOR_HOLDER", "--use", "off") == 0
    assert "사용 안 함" in capsys.readouterr().out
    assert run("guide", "kinds") == 0
    out = capsys.readouterr().out
    assert "OWNERSHIP" in out and "위반 기준 5%" in out and "MAJOR_HOLDER" in out and "사용 안 함" in out
    assert run("guide", "assign", "G02", "소형주 편입") == 0
    assert run("guide", "list") == 0 and f"{A}: G02" in capsys.readouterr().out
    assert run("guide", "assign", "none", "단일종목") == 0
    assert run("guide", "list") == 0 and f"{A}: G00 지침 없음" in capsys.readouterr().out
    got = conn.execute("select action, outcome from audit_log where action in ('GUIDE_ADD', 'LIMIT_SET',"
                       " 'GUIDE_ASSIGN', 'LIMIT_KIND_ADD', 'LIMIT_KIND_SET') order by id").fetchall()
    assert got == [("GUIDE_ADD", "DONE"), ("LIMIT_SET", "DONE"), ("LIMIT_SET", "REFUSED"), ("LIMIT_SET", "REFUSED"),
                   ("LIMIT_KIND_ADD", "DONE"), ("LIMIT_SET", "DONE"), ("LIMIT_KIND_SET", "DONE"),
                   ("GUIDE_ASSIGN", "DONE"), ("GUIDE_ASSIGN", "DONE")]
