"""화면 안내 (STP-0100): 메뉴 정의와 화면 정의만 원천으로, 메뉴트리 순서 그대로 화면을 늘어놓아요."""
import datetime as dt
import re
from types import SimpleNamespace

import pytest

from ministp.ui import screen_index as si
from ministp.ui.definitions import load_menu, load_screens, menu_tree

TODAY = dt.date(2026, 12, 12)


@pytest.fixture
def conn(monkeypatch):
    monkeypatch.setitem(si._labels, "fake", {})   # DB 주석 없이: 라벨이 없는 열은 열 이름으로
    return SimpleNamespace(info=SimpleNamespace(dbname="fake"))


def rows(ds):
    return [dict(zip(ds.columns, r)) for r in ds.rows]


def test_the_list_is_the_menu_tree_in_order_and_names_every_screen_once():
    out = rows(si.tree(TODAY))
    menu, screens = load_menu(), load_screens()
    tree = menu_tree(menu, screens)
    assert [r["menu"] for r in out if r["level"] == "class"] == [f"{a['id']} {a['name']}" for a in tree]
    assert out[0]["menu"] == "0 시작하기" and out[1]["menu"] == "01 화면 안내" and out[2]["screen_id"] == "STP-0100"
    listed = [r["screen_id"] for r in out if r["screen_id"]]
    assert sorted(listed) == sorted(screens) and len(listed) == len(set(listed))
    # 딸린 화면은 대표 화면 바로 아래, └ 표시
    i = listed.index("STP-7101")
    assert listed[i - 1] == "STP-7100" and next(r for r in out if r["screen_id"] == "STP-7101")["title"].startswith("└ ")
    # 요약은 화면 정의 그대로 (따로 적지 않아요)
    assert next(r for r in out if r["screen_id"] == "STP-3300")["summary"] == screens["STP-3300"].summary


def test_search_keeps_matching_screens_with_their_branches():
    out = rows(si.tree(TODAY, "시산표"))
    ids = [r["screen_id"] for r in out if r["screen_id"]]
    assert "STP-3300" in ids and "STP-1210" not in ids
    assert [r["menu"] for r in out if r["level"]][:2] == ["3 원장·회계", "33 시산표"]
    assert rows(si.tree(TODAY, "없는낱말xyz")) == []
    both = [r["screen_id"] for r in rows(si.tree(TODAY, "장부 배분")) if r["screen_id"]]
    assert "STP-1230" in both


def test_new_screens_are_those_first_opened_in_the_last_two_weeks():
    out = rows(si.tree(TODAY, only_new=True))
    ids = {r["screen_id"] for r in out if r["screen_id"]}
    assert "STP-0100" in ids and "STP-1100" not in ids
    assert all(r["fresh"] == "새 화면" or r["subs"] for r in out if r["screen_id"])   # 새 딸린 화면이면 대표 화면도 함께
    assert si.counts(TODAY)["fresh"] == sum(r["fresh"] == "새 화면" for r in out)


def test_every_screen_says_the_day_it_was_first_opened():
    """새 화면 표시는 화면 정의의 added로 해요. 새 화면을 더할 때 그날을 적어요."""
    for s in load_screens().values():
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", s.added), f"{s.id}: added(처음 연 날)가 없어요"


def test_about_steps_and_parts_of_a_screen(conn):
    a = rows(si.about("S:STP-3300"))[0]
    assert a["path"] == "원장·회계 › 시산표" and a["parent"] == "대표 화면" and a["tour"] == "STP-3300"
    assert rows(si.about("S:STP-3301"))[0]["parent"] == "STP-3300 시산표"
    assert rows(si.about("A:1"))[0]["title"] == "주문·잔고" and rows(si.about("bad")) == []
    st = rows(si.steps(conn, "S:STP-3300"))
    assert [x["step_no"] for x in st] == list(range(1, len(st) + 1))
    assert st[0]["place"] == "합계잔액시산표 › 차대 일치" and st[2]["place"] == "조회조건 › 장부"
    assert rows(si.steps(conn, "A:3")) == []
    p = rows(si.parts(conn, "S:STP-3300"))
    kinds = {(x["kind"], x["screen_id"]) for x in p}
    assert ("딸린 화면", "STP-3301") in kinds and ("가는 화면", "STP-3301") in kinds
    assert ("들어오는 화면", "STP-3300") in {(x["kind"], x["screen_id"]) for x in rows(si.parts(conn, "S:STP-3301"))}
    assert any(x["kind"] == "목록" and x["detail"] == "STP3300R01" for x in p)
