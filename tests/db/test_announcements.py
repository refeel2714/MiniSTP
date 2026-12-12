"""공지 캘린더 (R-157): 공통·계좌 자동 공지, 특정일·조건 등록 공지, 판 쌓기."""
import datetime as dt

import pytest

from db.test_ops import CAL, URL, books, broker, conn  # noqa: F401
from ministp import announcements as an
from ministp.ops import OpsError

psycopg = pytest.importorskip("psycopg")
pytestmark = [pytest.mark.db, pytest.mark.skipif(not URL, reason="MINISTP_TEST_DATABASE_URL not set")]
D = dt.date.fromisoformat


def _ctx(conn, account="A0001"):
    return an.Context(conn, CAL, account, None)


def _date(**kw):
    v = dict(title="수능 개장 지연", body="10:00 개장", scope="COMMON", account_id=None, method="DATE",
             on_date=D("2026-11-19"), until_date=None, repeat="NONE", source=None, filters={}, shift_days=0,
             level="IMPORTANT")
    v.update(kw)
    return v


def _rule(**kw):
    v = dict(title="분기 만기 이틀 전", body="", scope="COMMON", account_id=None, method="RULE", on_date=None,
             until_date=None, repeat="NONE", source="DERIV_EXPIRY", filters={"quarter": "Y"}, shift_days=-2,
             level="WARN")
    v.update(kw)
    return v


def test_common_dates():
    assert an.expiry_day(CAL, 2026, 12) == D("2026-12-10")      # 둘째 목요일
    assert an.last_business(CAL, 2026, 12) == D("2026-12-30")   # 12-31 휴장
    got = {(i.day, i.title) for i in an._common(_ctx(None), D("2026-12-01"), D("2027-01-31"))}
    assert (D("2026-12-10"), "선물·옵션 동시만기일") in got
    assert (D("2026-12-29"), "연말 배당락일 (12월 결산 법인)") in got
    assert (D("2026-12-30"), "연말 폐장일") in got
    first = an.first_business(CAL, 2027, 1)
    assert (first, "새해 첫 거래일 개장 1시간 지연") in got


def test_date_rule_versions_and_repeat(conn):  # noqa: F811
    rid = an.add(conn, "me", **_date())
    assert rid == "N0001"
    occ = an.occurrences(_ctx(conn), an.rules(conn)[0], D("2026-11-01"), D("2026-11-30"))
    assert [d for d, *_ in occ] == [D("2026-11-19")]
    assert an.edit(conn, "me", rid, **_date(repeat="YEARLY", until_date=D("2026-11-20"))) == 2
    r = an.rules(conn)[0]
    occ = an.occurrences(_ctx(conn), r, D("2027-11-01"), D("2027-11-30"))
    assert [d for d, *_ in occ] == [D("2027-11-19"), D("2027-11-20")]
    assert an.remove(conn, "me", rid) == 3
    assert an.rules(conn, in_use_only=True) == []
    assert sorted(h.version for h in an.history(conn, rid)) == [1, 2, 3]
    with pytest.raises(OpsError):
        an.remove(conn, "me", rid)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("update announcement_rules set title = 'x'")


def test_condition_rule_filters_and_shift(conn):  # noqa: F811
    an.add(conn, "me", **_rule())
    items = an._registered(_ctx(conn), D("2026-11-01"), D("2026-12-31"))
    # 11월 만기(11-12)는 분기가 아니라 빠지고, 12-10 동시만기의 두 영업일 전 12-08만
    assert [(i.day, i.kind) for i in items] == [(D("2026-12-08"), "USER")]
    assert "2026-12-10" in items[0].body


def test_validation(conn):  # noqa: F811
    bad = [
        _date(title=""),
        _date(scope="ACCOUNT"),                              # 계좌 없음
        _date(until_date=D("2026-12-31")),                   # 31일 넘음
        _date(source="HOLIDAY"),                             # 특정일에 원천
        _rule(source=None),
        _rule(source="SETTLEMENT"),                          # 계좌 원천인데 공통
        _rule(filters={"side": "BUY"}),                      # 만기에 매매구분 없음
        _rule(shift_days=21),
        _rule(repeat="YEARLY"),
    ]
    for v in bad:
        with pytest.raises(OpsError):
            an.add(conn, "me", **v)


def test_items_order_and_scope(conn):  # noqa: F811
    an.add(conn, "me", **_date(on_date=D("2026-12-10"), title="계좌 메모", scope="ACCOUNT", account_id="A0001",
                               level="INFO"))
    mine = an.items(_ctx(conn), D("2026-12-10"), D("2026-12-10"))
    other = an.items(_ctx(conn, "A0002"), D("2026-12-10"), D("2026-12-10"))
    assert [i.title for i in mine] == ["선물·옵션 동시만기일", "계좌 메모"]   # 주의가 안내보다 먼저
    assert [i.title for i in other] == ["선물·옵션 동시만기일"]
