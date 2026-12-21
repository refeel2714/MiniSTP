"""Screen definitions are checked against the schema before any screen is drawn."""
import pytest

from ministp.ui.definitions import Column, Condition, Grid, Screen, load_screens, resolve, usages, validate
from ministp.ui.transactions import TxError, run_tx

CATALOG = {
    "instruments": {"columns": [{"name": "symbol", "comment": "종목코드"}, {"name": "name", "comment": "종목명"}]},
    "positions_v": {"columns": [{"name": "qty", "comment": "보유수량 (주)"}]},
}


def screen(columns, conditions=(), tx="STP1100R01", sid="STP-1100", **grid):
    return {sid: Screen(sid, "잔고", "", list(conditions), [Grid("g", "보유", tx, list(columns), **grid)])}


def test_labels_come_from_db_comments():
    s = screen([Column("qty", "positions_v.qty", format="number")])["STP-1100"]
    col = resolve(s, CATALOG)["grids"][0]["columns"][0]
    assert col["label"] == "보유수량" and col["align"] == "right"


def test_good_definition_has_no_problems():
    cols = [Column("symbol", "instruments.symbol", format="code"), Column("qty", "positions_v.qty", format="number")]
    assert validate(screen(cols, [Condition("day", "date", label="기준일")]), CATALOG) == []


@pytest.mark.parametrize("col, problem", [
    (Column("x", "positions_v.nope"), "DB에 없는 컬럼"),
    (Column("qty", "positions_v.qty", label="수량"), "DB 주석을 써요"),
    (Column("x"), "source(DB 컬럼)나 label"),
    (Column("qty", "positions_v.qty", format="percent"), "없는 형식"),
    (Column("qty", "positions_v.qty", color="green"), "없는 색 규칙"),
])
def test_column_problems(col, problem):
    errs = validate(screen([col]), CATALOG)
    assert any(problem in e for e in errs), errs


def test_transaction_must_exist_and_belong_to_the_screen():
    assert any("없는 트랜잭션" in e for e in validate(screen([], tx="STP1100R99"), CATALOG))
    assert any("다른 화면 것" in e for e in validate(screen([], tx="STP3300R01"), CATALOG))


def test_condition_must_be_taken_by_a_transaction():
    errs = validate(screen([], [Condition("symbol", "text", label="종목")]), CATALOG)
    assert any("어디에도 없는 조건" in e for e in errs)


def test_totals_drill_and_chart_must_name_real_things():
    cols = [Column("qty", "positions_v.qty", format="number")]
    errs = validate(screen(cols, totals=["book_cost"], drill={"screen": "STP-9999"},
                           chart={"x": "date", "y": "qty"}), CATALOG)
    assert any("합계 대상" in e for e in errs)
    assert any("없는 화면으로 이동" in e for e in errs)
    assert any("차트 열" in e for e in errs)


def test_drill_needs_a_condition_on_the_target():
    screens = screen([Column("qty", "positions_v.qty")], drill={"screen": "STP-1100", "params": {"symbol": "qty"}})
    assert any("없는 조회조건 symbol로 이동" in e for e in validate(screens, CATALOG))


def test_shipped_screens_load_and_report_usages():
    screens = load_screens()
    assert {"STP-1100", "STP-1200", "STP-2100", "STP-2200", "STP-3100", "STP-3200", "STP-3300"} <= set(screens)
    assert usages(screens)["journal_lines.debit"] == ["STP-3200 journal"]          # the journal has a screen of its own
    assert "STP-3100 positions" in usages(screens)["position_ledger.qty_delta"]


def test_unknown_transaction_and_parameters_are_refused():
    with pytest.raises(TxError, match="없는 트랜잭션"):
        run_tx("STP0000R01", None, {})
    with pytest.raises(TxError, match="없는 조회조건"):
        run_tx("STP3300R01", None, {"drop": "table"})
    with pytest.raises(TxError, match="올바르지 않아요"):
        run_tx("STP3100R02", None, {"seq": "abc"})


def test_input_screens_and_required_conditions_are_accepted():
    s = load_screens()["STP-1300"]
    assert {c.name for c in s.conditions if c.required} == {"symbol", "side", "qty"}
    assert s.grids[0].load == "input"


def test_live_needs_a_real_key_and_a_top_level_grid():
    cols = [Column("qty", "positions_v.qty")]
    assert any("행 식별 열" in e for e in validate(screen(cols, live=True, key="nope"), CATALOG))
    s = {"STP-1100": Screen("STP-1100", "잔고", "", [], [
        Grid("m", "보유", "STP1100R01", cols),
        Grid("d", "상세", "STP1100R01", cols, load="master", master="m", live=True)])}
    assert any("실시간 갱신 대상이 아니에요" in e for e in validate(s, CATALOG))


def test_live_stream_sends_a_change_only_when_the_head_moves():
    import asyncio

    from ministp.ui.app import live_events
    heads = iter([{"seq": 1}, {"seq": 1}, {"seq": 1}, {"seq": 2}, {"seq": 2}])

    async def no_sleep(_):
        pass

    async def collect():
        return [c async for c in live_events(lambda: next(heads), interval=1, keepalive=2, sleep=no_sleep, limit=2)]
    out = asyncio.run(collect())
    assert out == ['event: change\ndata: {"seq": 1}\n\n', ": keep-alive\n\n", 'event: change\ndata: {"seq": 2}\n\n']


def test_tabs_split_a_long_screen_and_each_tab_is_laid_out_on_its_own():
    """탭: 그리드가 길면 탭으로 나눠요. 그리드마다 탭 하나, 상세는 마스터와 같은 탭, 좌우 구성은 탭마다 따로."""
    from ministp.ui.definitions import split_sides, tab_groups
    cols = [Column("qty", "positions_v.qty")]

    def tabbed(**moves):
        grids = [Grid("m", "목록", "STP1100R01", cols, load="open", tab="a"),
                 Grid("d", "상세", "STP1100R01", cols, load="master", master="m", tab="a"),
                 Grid("n", "목록 둘", "STP1100R01", cols, load="open", tab="b"),
                 Grid("e", "상세 둘", "STP1100R01", cols, load="master", master="n", tab="b")]
        for gid, tab in moves.items():
            next(g for g in grids if g.id == gid).tab = tab
        return {"STP-1100": Screen("STP-1100", "잔고", "", [], grids, layout="split",
                                   tabs=[{"id": "a", "title": "첫째"}, {"id": "b", "title": "둘째"}])}

    assert validate(tabbed(), CATALOG) == []
    s = tabbed()["STP-1100"]
    assert [(t["id"], [g.id for g in gs]) for t, gs in tab_groups(s)] == [("a", ["m", "d"]), ("b", ["n", "e"])]
    assert [[g.id for g in side] for side in split_sides(s, tab_groups(s)[1][1])] == [["n"], ["e"], []]
    assert any("같은 탭" in e for e in validate(tabbed(e="a"), CATALOG))
    assert any("tab은" in e for e in validate(tabbed(e=None), CATALOG))
    assert any("그리드가 없어요" in e for e in validate(tabbed(n="a", e="a"), CATALOG))
    one = tabbed()
    one["STP-1100"].tabs = [{"id": "a", "title": "첫째"}]
    assert any("둘 이상" in e for e in validate(one, CATALOG))
    loose = tabbed()
    loose["STP-1100"].tabs = []
    assert any("탭이 없는 화면" in e for e in validate(loose, CATALOG))
    shipped = load_screens()["STP-5300"]
    assert [(t["id"], [g.id for g in gs]) for t, gs in tab_groups(shipped)] == [
        ("guides", ["guides", "limits", "history", "accounts", "kinds"]), ("accounts", ["mapping", "usage"]),
        ("books", ["budgets", "book_usage", "book_history"]),
            ("targets", ["target_guides", "targets", "target_history"])]


def test_live_stream_says_what_finished_after_a_move_of_the_head_not_at_start():
    """알림: the opening head is not news; every later move asks for notices and sends them when there are some."""
    import asyncio

    from ministp.ui.app import live_events
    heads = iter([{"seq": 1}, {"seq": 2}, {"seq": 3}])
    found = iter([[{"id": "x2", "title": "KODEX 200 매수 체결 2/4주"}], []])
    asked = []

    async def no_sleep(_):
        pass

    def notices():
        asked.append(1)
        return next(found)

    async def collect():
        return [c async for c in live_events(lambda: next(heads), interval=1, sleep=no_sleep, limit=3, notices=notices)]
    out = asyncio.run(collect())
    assert len(asked) == 2                                  # not at start
    assert out[2] == 'event: notice\ndata: [{"id": "x2", "title": "KODEX 200 매수 체결 2/4주"}]\n\n'
    assert [c.split("\n")[0] for c in out] == ["event: change", "event: change", "event: notice", "event: change"]


def test_split_layout_is_one_list_on_the_left_and_a_few_details_on_the_right():
    """좌우 구성: 목록 왼쪽, 상세 오른쪽. A screen does not get to hold everything."""
    from ministp.ui.definitions import MAX_DETAILS, split_sides
    cols = [Column("qty", "positions_v.qty")]

    def split(details, **kw):
        grids = [Grid("m", "목록", "STP1100R01", cols, load="open")]
        grids += [Grid(f"d{i}", "상세", "STP1100R01", cols, load="master", master="m") for i in range(details)]
        return {"STP-1100": Screen("STP-1100", "잔고", "", [], grids, layout="split", **kw)}

    assert validate(split(2), CATALOG) == []
    assert any("상세가 딸린 목록 그리드가 하나" in e for e in validate(split(0), CATALOG))
    assert any(f"{MAX_DETAILS}개까지" in e for e in validate(split(MAX_DETAILS + 1), CATALOG))
    assert any("25~75" in e for e in validate(split(1, left=90), CATALOG))
    tall = split(2)
    tall["STP-1100"].grids[1].weight = 9
    assert any("weight" in e for e in validate(tall, CATALOG))
    odd = split(1)
    odd["STP-1100"].layout = "tabs"
    assert any("layout은" in e for e in validate(odd, CATALOG))

    shipped = load_screens()
    for sid, on_left, on_right, under in [("STP-3100", ["events"], ["positions", "cash"], []),
                                          ("STP-3200", ["events"], ["journal"], []),   # the journal has the right side to itself
                                          ("STP-7100", ["instruments"], ["attrs"], [])]:
        assert shipped[sid].layout == "split"
        on_tab = [g for g in shipped[sid].grids if g.tab in (None, "all")]   # 7100: 전체 탭 (자산별 탭도 같은 모양)
        left, right, below = split_sides(shipped[sid], on_tab)
        assert ([g.id for g in left], [g.id for g in right], [g.id for g in below]) == (on_left, on_right, under)
    assert shipped["STP-1100"].layout == "stack" and shipped["STP-3300"].layout == "stack"
    # 원장 조회와 분개 조회는 같은 이벤트로 서로를 열어요 (두 번 누르기)
    tabs = {g.tab: (g.id, g.fixed) for g in shipped["STP-7100"].grids if g.load == "open"}   # 12/4 자산별 탭
    assert tabs == {"all": ("instruments", {}), "stock": ("stock", {"asset_class": "STOCK"}),
                    "etf": ("etf", {"asset_class": "ETF"}), "etn": ("etn", {"asset_class": "ETN"}),
                    "other": ("other", {"asset_class": "OTHER"}),
                    "bond": ("bond", {})}                                  # 채권 탭: 등록한 채권 종목 (R-134)
    events = {sid: next(g for g in shipped[sid].grids if g.id == "events") for sid in ("STP-3100", "STP-3200")}
    assert events["STP-3100"].drill == {"screen": "STP-3200", "params": {"seq": "seq"}}
    assert events["STP-3200"].drill == {"screen": "STP-3100", "params": {"seq": "seq"}}


def test_a_button_names_a_real_action_and_feeds_every_required_input():
    """처리 버튼: a definition cannot point a button at something the action does not take."""
    from ministp.ui.definitions import Button, Field
    cols = [Column("id", label="행 번호", format="number"), Column("status", label="상태")]

    def problems(sid="STP-2100", tx="STP2100R01", fields=None, **kw):
        fields = fields or [Field("result_id", label="행", column="id", readonly=True),
                            Field("cause", "select", label="원인", options=["TIMING"]), Field("note", label="메모")]
        b = Button(**{"id": "resolve", "label": "원인 판단", "tx": "STP2100U01", "needs_row": True, "fields": fields, **kw})
        return validate(screen(cols, tx=tx, sid=sid, actions=[b]), CATALOG)

    assert problems() == []
    for kw, problem in [
        ({"when": {"gone": ["BREAK"]}}, "고른 행의 열 gone"),
        ({"shows": ["status"], "needs_row": False, "fields": [Field("result_id", "number", label="행"),
                                                              Field("cause", label="원인"), Field("note", label="메모")]},
         "행을 고르는 버튼"),
        ({"fields": [Field("result_id", label="행", column="id")]}, "필수 입력 cause"),
        ({"fields": [Field("result_id", label="행", column="id"), Field("cause", label="원인"), Field("note", label="메모"),
                     Field("extra", label="덤")]}, "없는 입력 항목"),
        ({"fields": [Field("result_id", "date", label="행"), Field("cause", label="원인"), Field("note", label="메모")]},
         "int 값을 받는데"),
        ({"fields": [Field("result_id", label="행", column="nope"), Field("cause", label="원인"),
                     Field("note", label="메모")]}, "채울 값 nope"),
        ({"needs_row": False}, "needs_row가 필요"),
        ({"fields": [Field("result_id", label="행", column="id"), Field("cause", "select", label="원인"),
                     Field("note", label="메모")]}, "options가 필요"),
        ({"fields": [Field("result_id", label="행", column="id"), Field("cause", label="원인", lookup="nope"),
                     Field("note", label="메모")]}, "없는 찾기 팝업 nope"),
        ({"fields": [Field("result_id", column="id"), Field("cause", label="원인"), Field("note", label="메모")]},
         "source나 label"),
    ]:
        errs = problems(**kw)
        assert any(problem in e for e in errs), (problem, errs)
    b = Button("resolve", "원인 판단", "STP2100U99")
    assert any("없는 처리 트랜잭션" in e for e in validate(screen(cols, tx="STP2100R01", sid="STP-2100", actions=[b]), CATALOG))
    b = Button("resolve", "원인 판단", "STP2100U01", [Field("result_id", "number", label="행"),
                                                     Field("cause", label="원인"), Field("note", label="메모")])
    assert any("다른 화면 것" in e for e in validate(screen(cols, actions=[b]), CATALOG))


def test_buttons_share_one_vocabulary_and_one_order():
    """공통 버튼: 추가 → 수정 → 삭제 → 업무 버튼. '처음 구성으로' 같은 제각각 이름은 받지 않아요."""
    from ministp.ui.definitions import Button, Field, button_rank
    assert [button_rank(x) for x in ("추가", "식별자 추가", "수정", "상태 수정", "삭제", "원인 판단")] == [0, 0, 1, 1, 2, 3]
    assert [button_rank(x) for x in ("처음 구성으로", "등록", "변경", " 추가", "추가하기")] == [None] * 5
    cols = [Column("id", label="행 번호", format="number"), Column("status", label="상태")]
    fields = [Field("result_id", label="행", column="id", readonly=True),
              Field("cause", "select", label="원인", options=["TIMING"]), Field("note", label="메모")]

    def problems(*labels):
        bs = [Button(f"b{i}", x, "STP2100U01", fields, needs_row=True) for i, x in enumerate(labels)]
        return validate(screen(cols, tx="STP2100R01", sid="STP-2100", actions=bs), CATALOG)

    assert problems("수정", "원인 판단") == []
    assert any("버튼 이름 '원인 바꾸기'" in e for e in problems("원인 바꾸기"))
    assert any("버튼 순서" in e for e in problems("원인 판단", "수정"))
    # 추가의 새 행: 이름이 다른 칸에 쓰게 하려면 at으로 그리드 열을 가리켜요
    placed = [Field("result_id", label="행", column="id", readonly=True), Field("cause", "select", label="원인", options=["TIMING"], at="status"),
              Field("note", label="메모", at="nope")]
    errs = validate(screen(cols, tx="STP2100R01", sid="STP-2100", actions=[Button("b", "원인 판단", "STP2100U01", placed, needs_row=True)]), CATALOG)
    assert [e for e in errs if "at=" in e] == [e for e in errs if "at=nope" in e] and any("at=nope" in e for e in errs)


def test_a_lookup_popup_is_checked_like_a_grid():
    from ministp.ui.definitions import Lookup, load_lookups, lookup_problems
    good = Lookup("symbol", "종목 찾기", "STP7100R01", "symbol", [Column("symbol", "instruments.symbol", format="code"),
                                                                Column("name", "instruments.name")], shows="name")
    assert lookup_problems({"symbol": good}, CATALOG) == []
    bad = Lookup("x", "찾기", "STP0000R01", "code", [Column("name", "instruments.gone"), Column("free")], shows="label")
    errs = lookup_problems({"x": bad}, CATALOG)
    for problem in ("없는 트랜잭션", "고르는 값 code", "함께 보여 줄 열 label", "DB에 없는 컬럼", "source(DB 컬럼)나 label"):
        assert any(problem in e for e in errs), (problem, errs)
    cond = Condition("day", "date", label="기준일", lookup="symbol", lookup_params={"group": "X"})
    errs = validate(screen([], [cond]), CATALOG, {"symbol": good})
    assert any("STP7100R01에 없는 조건 group" in e for e in errs)
    assert "symbol" in load_lookups() and load_screens()["STP-1300"].conditions[0].lookup == "symbol"


def test_actions_refuse_unknown_ids_and_incomplete_input():
    from ministp.ui.actions import ACTIONS, ActionError, run_action
    with pytest.raises(ActionError, match="없는 처리 트랜잭션"):
        run_action("STP2100U99", None, {})
    with pytest.raises(ActionError, match="없는 입력 항목"):
        run_action("STP2100U01", None, {"drop": "table"})
    with pytest.raises(ActionError, match="note 값을 넣어"):
        run_action("STP2100U01", None, {"result_id": 1, "cause": "TIMING", "note": "  "})
    with pytest.raises(ActionError, match="올바르지 않아요"):
        run_action("STP2100U01", None, {"result_id": "abc", "cause": "TIMING", "note": "x"})
    with pytest.raises(ActionError, match="없는 원인 코드"):
        run_action("STP2100U01", None, {"result_id": 1, "cause": "NOPE", "note": "x"})
    assert all(tx[7] == "U" for tx in ACTIONS)        # R = 조회, U = 처리: an id says which kind it is


# ---------- 셀 표시 유형 ----------

def badge_columns(**badge):
    return [Column("symbol", "instruments.symbol", format="code"),
            Column("name", "instruments.name", **{"display": "badge", "code": "symbol", **badge})]


def test_badge_draws_its_code_inside_and_the_code_keeps_no_column_of_its_own():
    s = screen(badge_columns())
    assert validate(s, CATALOG) == []
    cols = {c["name"]: c for c in resolve(s["STP-1100"], CATALOG)["grids"][0]["columns"]}
    assert cols["symbol"]["inside"] == "name" and cols["name"]["inside"] is None
    assert cols["name"]["display"] == "badge" and cols["name"]["code"] == "symbol"
    # the code is still a column of the definition: 영향도 분석 keeps seeing it
    assert usages(s)["instruments.symbol"] == ["STP-1100 g"]


@pytest.mark.parametrize("cols, problem", [
    ([Column("qty", "positions_v.qty", format="number", display="gauge")], "없는 표시 유형"),
    ([Column("qty", "positions_v.qty", display="bar")], "표시 유형 bar의 형식"),
    ([Column("qty", "positions_v.qty", format="money", display="meter")], "표시 유형 meter의 형식"),
    ([Column("qty", "positions_v.qty", format="number", display="meter")], "of로 전체가 되는 열을 적어요"),
    ([Column("w", label="비중", format="rate", display="meter", of="qty"),
      Column("qty", "positions_v.qty", format="number")], "of로 전체가 되는 열을 적어요"),
    ([Column("qty", "positions_v.qty", format="number", display="meter", of="nope")], "다른 수량(number) 열이 아니에요"),
    ([Column("qty", "positions_v.qty", format="number", of="qty")], "비율 막대(display: meter)에만"),
    ([Column("p", label="진행", format="steps")], "진행 단계(display: steps)로만"),
    ([Column("p", label="진행", format="steps", display="steps", steps=["하나"])], "단계 이름을 2~6개"),
    ([Column("qty", "positions_v.qty", format="number", steps=["가", "나"])], "진행 단계(display: steps)에만"),
    ([Column("qty", "positions_v.qty", format="number", display="bar", hidden=True)], "숨긴 열에는 표시 유형"),
    ([Column("qty", "positions_v.qty", format="number", hidden=True)], "보이는 열이 하나도 없어요"),
    ([Column("trend", label="추세", format="series")], "추세선(display: spark)으로만"),
    ([Column("trend", label="추세", format="number", display="spark")], "표시 유형 spark의 형식"),
    ([Column("st", label="상태", format="code", display="pill")], "색 규칙이 있어야"),
    ([Column("st", label="상태", format="code", working=["처리 중"])], "상태 표시(display: pill) 열에"),   # AI가 일하는 중
    ([Column("st", label="상태", format="code", color="status", display="pill", working=[""])], "상태 표시(display: pill) 열에"),
    ([Column("qty", "positions_v.qty", format="number", code="symbol")], "배지(display: badge)에만"),
    (badge_columns(code="nope"), "이 그리드의 다른 열이 아니에요"),
    (badge_columns(code="name"), "이 그리드의 다른 열이 아니에요"),
    (badge_columns(shape="asset_type"), "이 그리드의 다른 열이 아니에요"),
    ([Column("qty", "positions_v.qty", format="number", sub="nope")], "아래에 적을 열 nope"),
    ([Column("qty", "positions_v.qty", format="number", sub="qty")], "아래에 적을 열 qty"),
    ([Column("qty", "positions_v.qty", format="number", display="bar", sub="w"),
      Column("w", label="비중", format="rate")], "표시 유형이 없는 칸에만"),
    ([Column("qty", "positions_v.qty", format="number", sub="w"),
      Column("w", label="비중", format="rate", display="meter")], "표시 유형 없는 다른 열이 아니에요"),
])
def test_display_problems(cols, problem):
    errs = validate(screen(cols), CATALOG)
    assert any(problem in e for e in errs), errs


def test_a_line_under_a_value_takes_no_column_of_its_own():
    s = screen([Column("qty", "positions_v.qty", format="number", sub="w"), Column("w", label="비중", format="rate")])
    assert validate(s, CATALOG) == []
    cols = {c["name"]: c for c in resolve(s["STP-1100"], CATALOG)["grids"][0]["columns"]}
    assert cols["w"]["inside"] == "qty" and cols["qty"]["inside"] is None and cols["qty"]["sub"] == "w"


def test_pictures_are_for_grid_rows_only():
    errs = validate(screen([Column("qty", "positions_v.qty", format="number", display="bar")], view="cards"), CATALOG)
    assert any("카드 보기에는 표시 유형" in e for e in errs)


def test_a_meter_reads_as_text_next_to_its_bar():
    assert Column("w", label="비중", format="rate", display="meter").align == "left"
    assert Column("w", label="비중", format="rate").align == "right"


# ---------- 달력 보기 ----------

T_COLUMNS = [Column("entry", label="전표", format="number"), Column("account", label="계정", format="code"),
             Column("name", label="계정명"), Column("debit", label="차변", format="money"),
             Column("credit", label="대변", format="money")]
T_ROLES = {"entry": "entry", "account": "account", "name": "name", "debit": "debit", "credit": "credit"}


def t_grid(columns=None, **grid):
    return screen(columns or T_COLUMNS, **{"view": "taccount", "taccount": T_ROLES, **grid})


def test_t_account_view_names_the_account_and_both_sides():
    """T계정 보기: 어느 열이 계정이고 어느 열이 차변·대변인지를 정의가 말해요."""
    s = t_grid()
    assert validate(s, CATALOG) == []
    assert resolve(s["STP-1100"], CATALOG)["grids"][0]["taccount"] == T_ROLES
    assert validate(t_grid(taccount={"account": "account", "debit": "debit", "credit": "credit"}), CATALOG) == []   # name, entry: optional
    shipped = next(g for g in load_screens()["STP-3200"].grids if g.id == "journal")
    assert shipped.view == "taccount" and shipped.taccount == {
        "entry": "entry_id", "account": "account_code", "name": "account_name", "debit": "debit", "credit": "credit"}


@pytest.mark.parametrize("s, problem", [
    (t_grid(taccount=None), "account(계정 열), debit(차변 열), credit(대변 열)을 적어요"),
    (t_grid(taccount={"account": "account", "debit": "debit"}), "account(계정 열), debit(차변 열), credit(대변 열)을 적어요"),
    (t_grid(taccount={**T_ROLES, "side": "name"}), "account(계정 열), debit(차변 열), credit(대변 열)을 적어요"),
    (t_grid(taccount={**T_ROLES, "credit": "nope"}), "credit 열 nope가 이 그리드에 없어요"),
    (t_grid(taccount={**T_ROLES, "debit": "entry"}), "debit 열 entry는 금액(money) 형식이어야 해요"),
    (t_grid(taccount={**T_ROLES, "credit": "debit"}), "T계정의 열은 서로 달라야 해요"),
    (t_grid(drill={"screen": "STP-1100", "params": {}}), "차트·화면 이동을 쓰지 않아요"),
    (t_grid([*T_COLUMNS[:3], Column("debit", label="차변", format="money", display="bar"), T_COLUMNS[4]]),
     "T계정 보기에는 표시 유형을 쓰지 않아요"),
    (screen(T_COLUMNS, taccount=T_ROLES), "taccount는 T계정 보기(view: taccount)에만 써요"),
])
def test_t_account_view_problems(s, problem):
    errs = validate(s, CATALOG)
    assert any(problem in e for e in errs), errs


def test_nothing_hangs_on_a_row_of_a_t_account_view():
    s = t_grid()
    s["STP-1100"].grids.append(Grid("d", "상세", "STP1100R01", [Column("qty", "positions_v.qty", format="number")],
                                    load="master", master="g", link={}))
    assert any("T계정 보기는 행을 고르지 않아요" in e for e in validate(s, CATALOG))


MAP_COLUMNS = [Column("name", label="이름"), Column("cost", label="장부금액", format="money"),
               Column("pnl", label="평가손익", format="money", hidden=True)]
MAP_ROLES = {"label": "name", "size": "cost", "tone": "pnl"}


def test_a_table_can_offer_a_map_of_its_rows():
    """구성 지도: 표 보기의 그리드에 map을 적으면 바꿔 보는 보기가 붙고, view: map이면 지도가 먼저 나와요."""
    for view in ("grid", "map"):
        s = screen(MAP_COLUMNS, view=view, map=MAP_ROLES) if view == "grid" else screen(MAP_COLUMNS[:2], view=view, map={"label": "name", "size": "cost"})
        assert validate(s, CATALOG) == []
        assert resolve(s["STP-1100"], CATALOG)["grids"][0]["map"]["size"] == "cost"
    shipped = next(g for g in load_screens()["STP-1100"].grids if g.id == "holdings")
    assert shipped.view == "grid" and shipped.map is None   # 11/26 실시간 잔고에서 지도를 뺐어요. 보기 자체는 남겨 둬요


@pytest.mark.parametrize("s, problem", [
    (screen(MAP_COLUMNS[:2], view="map"), "label(이름 열)과 size(면적이 되는 열)를 적어요"),
    (screen(MAP_COLUMNS, map={"label": "name"}), "label(이름 열)과 size(면적이 되는 열)를 적어요"),
    (screen(MAP_COLUMNS, map={**MAP_ROLES, "depth": "pnl"}), "label(이름 열)과 size(면적이 되는 열)를 적어요"),
    (screen(MAP_COLUMNS, map={**MAP_ROLES, "tone": "nope"}), "tone 열 nope가 이 그리드에 없어요"),
    (screen(MAP_COLUMNS, map={**MAP_ROLES, "size": "name"}), "수량(number)이나 금액(money) 형식이어야 해요"),
    (screen(MAP_COLUMNS, map={**MAP_ROLES, "tone": "cost"}), "구성 지도의 열은 서로 달라야 해요"),
    (screen(MAP_COLUMNS[:2], view="cards", map={"label": "name", "size": "cost"}), "표 보기나 구성 지도 보기의 그리드에만 써요"),
    (screen(MAP_COLUMNS, map=MAP_ROLES, chart={"x": "name", "y": "cost"}), "구성 지도와 차트를 한 그리드에 같이 두지 않아요"),
])
def test_map_problems(s, problem):
    errs = validate(s, CATALOG)
    assert any(problem in e for e in errs), errs


def calendar_grid(columns=None, **grid):
    cols = columns or [Column("date", label="날짜", format="date"), Column("state", label="결과", color="status"),
                       Column("qty", "positions_v.qty", format="number")]
    return screen(cols, **{"view": "calendar", "calendar": {"date": "date", "state": "state"}, **grid})


def test_calendar_view_names_its_date_and_state_columns():
    s = calendar_grid()
    assert validate(s, CATALOG) == []
    assert resolve(s["STP-1100"], CATALOG)["grids"][0]["calendar"] == {"date": "date", "state": "state"}


@pytest.mark.parametrize("s, problem", [
    (calendar_grid(calendar=None), "date(날짜 열)와 state(상태 열)를 적어요"),
    (calendar_grid(calendar={"date": "date"}), "date(날짜 열)와 state(상태 열)를 적어요"),
    (calendar_grid(calendar={"date": "qty", "state": "state"}), "날짜(date) 형식 열이어야 해요"),
    (calendar_grid(calendar={"date": "date", "state": "qty"}), "색 규칙이 status인"),
    (calendar_grid(calendar={"date": "date", "state": "nope"}), "색 규칙이 status인"),
    (calendar_grid(key="state"), "행 식별 열(key)이 날짜 열이어야 해요"),
    (calendar_grid(totals=["qty"]), "합계·차트·화면 이동을 쓰지 않아요"),
    (calendar_grid([Column("date", label="날짜", format="date"),
                    Column("state", label="결과", color="status", display="pill")]), "달력 보기에는 표시 유형"),
    (calendar_grid(view="grid"), "달력 보기(view: calendar)에만 써요"),
    (calendar_grid(view="timeline"), "view는"),
])
def test_calendar_problems(s, problem):
    errs = validate(s, CATALOG)
    assert any(problem in e for e in errs), errs


# ---------- 진행 단계, 수량 막대, 숨긴 열 ----------

def test_a_quantity_meter_draws_its_whole_inside_and_a_hidden_column_stays_in_the_rows():
    s = screen([Column("symbol", "instruments.symbol", format="code", hidden=True),
                Column("filled", label="체결 / 주문", format="number", display="meter", of="qty"),
                Column("qty", "positions_v.qty", format="number"),
                Column("progress", label="진행 단계", format="steps", display="steps", steps=["전송", "접수", "체결", "결제"])])
    assert validate(s, CATALOG) == []
    cols = {c["name"]: c for c in resolve(s["STP-1100"], CATALOG)["grids"][0]["columns"]}
    assert cols["qty"]["inside"] == "filled" and cols["filled"]["align"] == "left"
    assert cols["symbol"]["hidden"] and cols["progress"]["steps"] == ["전송", "접수", "체결", "결제"]
    assert usages(s)["instruments.symbol"] == ["STP-1100 g"]     # 숨겨도 영향도 분석에는 남아요


def test_pictures_are_not_for_calendar_or_cards_and_hidden_columns_are_for_tables():
    errs = validate(screen([Column("qty", "positions_v.qty", format="number", hidden=True),
                            Column("symbol", "instruments.symbol")], view="cards"), CATALOG)
    assert any("숨긴 열은 표 보기에만" in e for e in errs)


def test_an_instrument_looks_the_same_on_every_screen():
    """종목명을 보여 주는 표는 어디서나 같은 배지: 색은 종목코드, 모양은 자산 유형."""
    shown = [(s.id, g.id, c) for s in load_screens().values() for g in s.grids if g.view == "grid"
             for c in g.columns if c.source == "instruments.name"]
    assert len(shown) >= 6                                        # 법인별 보유(STP-1400)까지
    for sid, gid, c in shown:
        assert (c.display, c.code, c.shape) == ("badge", "symbol", "asset_type"), f"{sid} {gid}"


def test_the_jump_box_offers_a_code_for_every_screen_that_takes_it():
    """바로 가기 창: 조회조건이 찾기 팝업으로 받는 코드는 그 화면을 여는 열쇠가 돼요. 따로 적어 두는 목록이 없어요."""
    from ministp.ui.definitions import Lookup, jump_targets, load_lookups
    lk = Lookup("symbol", "종목 찾기", "STP7100R01", "symbol", [Column("symbol", "instruments.symbol", format="code"),
                                                              Column("name", "instruments.name")], shows="name")
    screens = {
        **screen([], [Condition("symbol", source="instruments.symbol", lookup="symbol")], sid="STP-1300"),
        **screen([], [Condition("day", "date", label="기준일")], sid="STP-2100"),                       # takes no code
        **screen([], [Condition("code", label="코드", lookup="symbol", lookup_params={"group_id": "X"})],
                 sid="STP-4600"),                                                                     # a list that needs a fixed parameter
        **screen([], [Condition("item", source="instruments.symbol", lookup="symbol")], sid="STP-3100"),
    }
    (jump,) = jump_targets(screens, CATALOG, {"symbol": lk})
    assert (jump["name"], jump["tx"], jump["value"], jump["shows"]) == ("symbol", "STP7100R01", "symbol", "name")
    assert [c["label"] for c in jump["columns"]] == ["종목코드", "종목명"]
    assert jump["into"] == [{"id": "STP-1300", "title": "잔고", "param": "symbol"},
                            {"id": "STP-3100", "title": "잔고", "param": "item"}]
    assert jump_targets(screen([], [Condition("day", "date", label="기준일")]), CATALOG, {"symbol": lk}) == []

    real = {j["name"]: [t["id"] for t in j["into"]] for j in jump_targets(load_screens(), CATALOG, load_lookups())}
    # a 종목 opens 주문가능 조회, 원장 조회 and 분개 조회 (a tab condition and a jump: false list are not offered)
    assert real == {"symbol": ["STP-1300", "STP-3100", "STP-3200"]}


# ---------- 화면 분류 (menu.yaml): 화면번호의 첫 자리 대분류, 둘째 자리까지 중분류 ----------

def named(*ids):
    return {i: Screen(i, "화면 " + i[4:], "", [], []) for i in ids}


def test_every_shipped_screen_has_its_place_in_the_classification():
    from ministp.ui.definitions import load_menu, menu_path, menu_problems, menu_tree
    menu, screens = load_menu(), load_screens()
    assert menu_problems(menu, screens) == []
    tree = menu_tree(menu, screens)
    assert [(a["id"], a["name"]) for a in tree] == [("0", "시작하기"), ("1", "주문·잔고"), ("8", "전략 운용"), ("2", "대사·평가"), ("3", "원장·회계"),
                                                    ("4", "기준정보"), ("7", "시장 데이터"), ("5", "운용 통제"), ("6", "성과"),
                                                    ("9", "AI 지원")]
    # 0 시작하기 comes first: the 화면 안내 for someone new, before the work (12/12)
    # the order a trade flows in; 7 sits next to 4: what I set (4) and what the market sets (7) are both inputs
    # 8 전략 운용 sits right after 1: a strategy's signal becomes an order request there (R-128)
    # 9 AI 지원 comes last: the work given to AI and its controls, outside the trade flow (R-129~R-132)
    placed = [s["id"] for a in tree for g in a["groups"] for s in g["screens"]]
    subs = [x["id"] for a in tree for g in a["groups"] for s in g["screens"] for x in s["subs"]]
    assert sorted(placed) == sorted(i for i in screens if i.endswith("0")) and len(placed) == len(set(placed))  # once each
    assert sorted(subs) == sorted(i for i in screens if not i.endswith("0")) == ["STP-3301", "STP-4421", "STP-4701", "STP-5101", "STP-7101", "STP-7102"]   # 딸린 화면 under their parent
    # groups in the order menu.yaml lists them (업무 순서): 주문 준비(13) comes before 주문·체결(12)
    assert placed[:7] == ["STP-0100", "STP-0200", "STP-0300", "STP-0400", "STP-0500", "STP-0600", "STP-0700"]   # 0 시작하기
    placed = placed[7:]
    assert placed[:11] == ["STP-1100", "STP-1120", "STP-1300", "STP-1310", "STP-1320",
                           "STP-1210", "STP-1230", "STP-1220", "STP-1240", "STP-1280", "STP-1200"]   # 주문·체결은 자산별 소제목 순서, 블로터는 맨 끝 (12/21)
    (orders,) = [g for a in tree for g in a["groups"] if g["id"] == "12"]
    assert [(s["section"], s["id"]) for s in orders["screens"]] == [
        ("주식", "STP-1210"), ("주식", "STP-1230"), ("주식", "STP-1220"), ("채권", "STP-1240"), ("단기금융", "STP-1280"), ("전 자산", "STP-1200")]
    for a in tree:
        for g in a["groups"]:                                                    # the number says where a screen is
            assert g["id"].startswith(a["id"]) and all(s["id"][4:6] == g["id"] for s in g["screens"])
    assert menu_path(menu, "STP-3200") == ["원장·회계", "분개"]
    assert menu_path(menu, "STP-7100") == ["시장 데이터", "종목"]          # 종목은 시장에서 받는 값 (12/1)
    assert menu_path(menu, "STP-7200") == ["시장 데이터", "공시·기업"]
    assert menu_path(menu, "STP-7300") == ["시장 데이터", "시세·지수"]
    assert menu_path(menu, "STP-9900") == []


def test_a_screen_number_outside_the_classification_is_a_problem():
    from ministp.ui.definitions import MenuArea, MenuGroup, menu_problems, menu_tree
    menu = [MenuArea("1", "주문·잔고", "", (MenuGroup("11", "잔고"), MenuGroup("12", "주문·체결")))]
    assert menu_problems(menu, named("STP-1100", "STP-1200", "STP-1210")) == []
    tree = menu_tree(menu, named("STP-1210", "STP-1100", "STP-1200"))
    assert [[s["id"] for s in g["screens"]] for g in tree[0]["groups"]] == [["STP-1100"], ["STP-1200", "STP-1210"]]

    def one(problems):
        (p,) = problems
        return p
    assert "대분류 5이 menu.yaml에 없어요" in one(menu_problems(menu, named("STP-1100", "STP-1200", "STP-5100")))
    assert "중분류 13가 menu.yaml에 없어요" in one(menu_problems(menu, named("STP-1100", "STP-1200", "STP-1300")))
    assert "중분류 12 주문·체결에 화면이 없어요" in one(menu_problems(menu, named("STP-1100")))    # no empty branches
    astray = [MenuArea("1", "주문·잔고", "", (MenuGroup("11", "잔고"), MenuGroup("21", "대사")))]
    assert any("대분류 1로 시작하는 두 자리" in p for p in menu_problems(astray, named("STP-1100", "STP-2100")))
    twice = [MenuArea("1", "주문·잔고", "", (MenuGroup("11", "잔고"), MenuGroup("11", "보유")))]
    assert "중분류 번호 중복 11" in one(menu_problems(twice, named("STP-1100")))
    assert "대분류 번호는 0~9 한 자리" in menu_problems([MenuArea("10", "기타", "", ())], {})[0]


def test_a_sub_screen_hangs_from_its_representative_screen_and_is_opened_from_it():
    """화면번호 끝자리 1~9는 대표 화면(끝자리 0)에서 들어가는 딸린 화면이에요. 메뉴트리에는 대표 화면 아래 매달려요."""
    from ministp.ui.definitions import MenuArea, MenuGroup, menu_problems, menu_tree, parent_id
    menu = [MenuArea("1", "주문·잔고", "", (MenuGroup("11", "잔고"),))]
    assert (parent_id("STP-1101"), parent_id("STP-1100"), parent_id("STP-1119")) == ("STP-1100", None, "STP-1110")
    lone = named("STP-1100", "STP-1101")
    assert "대표 화면 STP-1100에서 이 화면으로 가는 이동(drill)이 없어요" in menu_problems(menu, lone)[0]
    assert "대표 화면 STP-1110가 없어요" in menu_problems(menu, named("STP-1100", "STP-1111"))[0]
    lone["STP-1100"].grids.append(Grid("g", "목록", "STP1100R01", [Column("x", label="x")],
                                       drill={"screen": "STP-1101", "params": {}}))
    assert menu_problems(menu, lone) == []
    (screen_,) = menu_tree(menu, lone)[0]["groups"][0]["screens"]
    assert (screen_["id"], screen_["subs"]) == ("STP-1100", [{"id": "STP-1101", "title": "화면 1101"}])


def test_a_column_that_stores_a_common_code_is_shown_by_the_codes_name():
    from ministp.ui.definitions import code_group
    catalog = {**CATALOG, "ledger_events": {"columns": [{"name": "event_type", "comment": "이벤트 유형"}]}}
    cols = [Column("event_type", "ledger_events.event_type", format="code"),       # the group stored in that column
            Column("cause", label="판단 원인", format="code", codes="RECON_CAUSE"),  # a computed value says its group
            Column("symbol", "instruments.symbol", format="code")]                  # not a common code
    assert [code_group(c) for c in cols] == ["EVENT_TYPE", "RECON_CAUSE", None]
    s = screen(cols, [Condition("event_type", "select", source="ledger_events.event_type", options=["NavEvent"])],
               tx="STP3100R01", sid="STP-3100")
    assert validate(s, catalog) == []
    spec = resolve(s["STP-3100"], catalog)
    assert [c["codes"] for c in spec["grids"][0]["columns"]] == ["EVENT_TYPE", "RECON_CAUSE", None]
    assert spec["conditions"][0]["codes"] == "EVENT_TYPE"                          # the select lists names too

    def problems(col):
        return validate(screen([col]), catalog)
    assert any("없는 코드 그룹 NOPE" in e for e in problems(Column("x", label="x", codes="NOPE")))
    assert any("코드나 글자 열에만" in e for e in problems(Column("x", label="x", format="money", codes="RECON_CAUSE")))
    assert any("적지 않아도 돼요" in e
               for e in problems(Column("event_type", "ledger_events.event_type", format="code", codes="EVENT_TYPE")))


def test_every_shipped_code_column_names_a_seeded_group_and_event_types_are_named_everywhere():
    from ministp.codes import SEED
    from ministp.ui.definitions import code_group
    groups = {g.group_id for g in SEED}
    shipped = load_screens()
    named = {(sid, g.id, c.name): code_group(c) for sid, s in shipped.items() for g in s.grids for c in g.columns
             if code_group(c)}
    assert set(named.values()) <= groups
    assert named[("STP-3100", "events", "event_type")] == named[("STP-3200", "events", "event_type")] == "EVENT_TYPE"
    assert named[("STP-2100", "results", "item")] == "RECON_ITEM" and named[("STP-2100", "results", "status")] == "RECON_STATUS"
    assert named[("STP-2100", "results", "resolved_cause")] == named[("STP-2100", "results", "cause_code")] == "RECON_CAUSE"
    assert named[("STP-3100", "cash", "reason")] == "CASH_REASON"
    # 분개 조회는 서버가 붙인 전표 유형 이름(kind_name)을 보여요: 그 이름표가 공통코드와 같아야 해요
    from ministp.journal_templates import KIND_NAMES
    assert KIND_NAMES == {code: name for g in SEED if g.group_id == "JOURNAL_KIND" for code, name, _ in g.codes}
    # no column whose source is a stored code column is left showing the bare code
    stored = {g.used_by for g in SEED if g.used_by}
    assert all(code_group(c) for s in shipped.values() for g in s.grids for c in g.columns if c.source in stored)


def test_an_input_grid_types_one_column_and_feeds_a_grid_that_takes_its_values():
    from ministp.ui.definitions import load_lookups, split_sides
    shipped = load_screens()["STP-1310"]
    left, right, below = split_sides(shipped)
    assert [g.id for g in left] == ["basket"] and [g.id for g in right] == ["plan", "summary"] and below == []
    assert "symbol" in resolve(shipped, {}, load_lookups())["lookups"]   # 행 추가 찾기 팝업이 화면에 실려요
    cols = [Column("symbol", label="종목", format="code"), Column("current_weight", label="현재", format="rate"),
            Column("target_weight", label="목표", format="rate")]
    plan = Grid("plan", "안", "STP1310R02", [Column("symbol", label="종목", format="code")], load="input")

    def errs(edit, conds=(), **kw):
        g = Grid("basket", "바스켓", "STP1310R01", cols, load="open", edit=edit, **kw)
        s = {"STP-1310": Screen("STP-1310", "바스켓", "", list(conds), [g, plan])}
        return validate(s, CATALOG)

    good = {"column": "target_weight", "base": "current_weight", "param": "basket", "add": "symbol"}
    assert errs(good) == []
    assert any("column(고쳐 쓰는 열)" in e for e in errs({"column": "target_weight"}))
    assert any("base 열 nope" in e for e in errs({**good, "base": "nope"}))
    assert any("숫자 형식" in e for e in errs({**good, "column": "symbol"}))
    assert any("받을 그리드가 없어요" in e for e in errs({**good, "param": "nope"}))
    assert any("조회조건이 아니라" in e for e in errs(good, [Condition("basket", label="바스켓")]))
    assert any("실시간 아님" in e for e in errs(good, live=True))
    assert any("없는 찾기 팝업" in e for e in errs({**good, "add": "nope"}))


def test_basket_text_from_the_screen():
    from decimal import Decimal

    from ministp.basket import Target
    from ministp.ui.transactions import parse_basket
    assert parse_basket("069500:50.5, 000660:49.5,") == [Target("069500", Decimal("50.5")), Target("000660", Decimal("49.5"))]
    assert parse_basket("069500:") == [Target("069500", Decimal(0))]
    with pytest.raises(TxError, match="숫자가 아니에요"):
        parse_basket("069500:abc")


def test_a_group_can_put_its_screens_in_working_order():
    """중분류 안에서도 업무 순서로: first에 적은 화면이 먼저, 나머지는 번호 순서. 없는 화면은 오류."""
    from ministp.ui.definitions import MenuArea, MenuGroup, menu_problems, menu_tree
    screens = {sid: Screen(sid, sid, "", [], []) for sid in ("STP-1200", "STP-1210", "STP-1220")}
    menu = [MenuArea("1", "주문", "", (MenuGroup("12", "주문·체결", ("STP-1210",)),))]
    assert [s["id"] for s in menu_tree(menu, screens)[0]["groups"][0]["screens"]] == ["STP-1210", "STP-1200", "STP-1220"]
    assert menu_problems(menu, screens) == []
    bad = [MenuArea("1", "주문", "", (MenuGroup("12", "주문·체결", ("STP-1300",)),))]
    assert any("first에 적은 STP-1300" in e for e in menu_problems(bad, screens))


def test_a_group_can_split_its_screens_under_asset_headings():
    """소제목(sections, 12/21 사용자: 주문·체결을 자산별로): 소제목 순서대로 놓고 화면마다 소제목 이름을 달아요.
    그 중분류의 대표 화면을 빠짐없이 한 번씩 담아야 하고(새 화면이 소제목 없이 끼지 않게), first와는 함께 쓰지 않아요."""
    from ministp.ui.definitions import MenuArea, MenuGroup, menu_problems, menu_tree
    screens = {sid: Screen(sid, sid, "", [], []) for sid in ("STP-1200", "STP-1210", "STP-1240", "STP-1241")}
    screens["STP-1240"] = Screen("STP-1240", "채권 주문", "", [], [Grid("g", "목록", "STP1240R01", [Column("x", label="x")], drill={"screen": "STP-1241", "params": {}})])

    def group(*sections, first=()):
        return [MenuArea("1", "주문", "", (MenuGroup("12", "주문·체결", first, sections),))]
    menu = group(("주식", ("STP-1210",)), ("채권", ("STP-1240",)), ("전 자산", ("STP-1200",)))
    assert menu_problems(menu, screens) == []
    shown = menu_tree(menu, screens)[0]["groups"][0]["screens"]
    assert [(s["section"], s["id"]) for s in shown] == [("주식", "STP-1210"), ("채권", "STP-1240"), ("전 자산", "STP-1200")]
    assert shown[1]["subs"] == [{"id": "STP-1241", "title": "STP-1241"}]     # 딸린 화면은 대표 화면을 따라가요

    def problems(menu):
        return "\n".join(menu_problems(menu, screens))
    assert "STP-1200 STP-1200가 어느 소제목에도 없어요" in problems(group(("주식", ("STP-1210",)), ("채권", ("STP-1240",))))
    assert "STP-1210가 소제목에 두 번 있어요" in problems(group(("주식", ("STP-1210", "STP-1200")), ("채권", ("STP-1240", "STP-1210"))))
    assert "STP-1241는 그 중분류의 대표 화면이 아니에요" in problems(group(("주식", ("STP-1210", "STP-1200", "STP-1240", "STP-1241"))))
    assert "STP-1300는 그 중분류의 대표 화면이 아니에요" in problems(group(("주식", ("STP-1210", "STP-1200", "STP-1240", "STP-1300"))))
    assert "소제목 주식이 두 번 있어요" in problems(group(("주식", ("STP-1210", "STP-1200")), ("주식", ("STP-1240",))))
    assert "first는 함께 적지 않아요" in problems(group(("전부", ("STP-1210", "STP-1200", "STP-1240")), first=("STP-1210",)))
    plain = menu_tree([MenuArea("1", "주문", "", (MenuGroup("12", "주문·체결"),))], screens)[0]["groups"][0]["screens"]
    assert {s["section"] for s in plain} == {None}                           # 소제목이 없는 중분류


BAND_COLUMNS = [Column("dr", label="차변", format="money"), Column("symbol", "instruments.symbol", format="code"),
                Column("cr", label="대변", format="money"), Column("level", label="줄 종류", hidden=True)]


def test_a_table_can_group_its_headers_under_bands():
    """묶음 머리: 시산표처럼 열 머리 위에 차변 | 계정과목 | 대변을 한 줄 더 얹고, 분류·총합계 줄은 굵게."""
    bands = [{"label": "차변", "span": 1}, {"label": "계정", "span": 1}, {"label": "대변", "span": 1}]
    s = screen(BAND_COLUMNS, bands=bands, emphasis="level")
    assert validate(s, CATALOG) == []
    g = resolve(s["STP-1100"], CATALOG)["grids"][0]
    assert g["bands"] == bands and g["emphasis"] == "level"
    shipped = load_screens()["STP-3300"].grids[0]
    assert [b["label"] for b in shipped.bands] == ["차변", "계정과목", "대변"] and shipped.emphasis == "level"


@pytest.mark.parametrize("grid, problem", [
    ({"bands": [{"label": "차변", "span": 2}]}, "보이는 열 수(3)와 달라요"),
    ({"bands": [{"label": "차변"}]}, "span은 1 이상 정수"),
    ({"bands": [{"label": "차변", "span": 3}], "view": "cards"}, "표 보기에만"),
    ({"emphasis": "nope"}, "강조 기준 열 nope가"),
])
def test_band_problems(grid, problem):
    errs = validate(screen(BAND_COLUMNS, **grid), CATALOG)
    assert any(problem in e for e in errs), errs


def test_a_feature_is_one_the_accounts_know():
    """계좌가 쓰는 기능(배분 장부)에만 보이는 열: 기능 이름은 정해진 것, 사라지는 열을 다른 칸이 그리지 않아요."""
    ok = [Column("symbol", "instruments.symbol", format="code"), Column("qty", "positions_v.qty", format="number",
                                                                           feature="allocation")]
    assert validate(screen(ok), CATALOG) == []
    assert any("없는 기능 books" in e for e in validate(screen([Column("qty", "positions_v.qty", feature="books")]), CATALOG))
    inside = [Column("symbol", "instruments.symbol", format="code", feature="allocation"),
              Column("name", "instruments.name", code="symbol", display="badge")]
    assert any("사라지는 열" in e for e in validate(screen(inside), CATALOG))


def test_guide_steps_point_at_what_the_screen_has():
    """설명 보기: 단계가 가리키는 조건·그리드·열·버튼·상태 표시가 화면에 없으면 서버가 서지 않아요(설명과 화면이 어긋나지 않게)."""
    from ministp.ui.definitions import GuideStep
    cols = [Column("symbol", "instruments.symbol", format="code"), Column("name", "instruments.name", code="symbol", display="badge"),
            Column("qty", "positions_v.qty", format="number"), Column("hid", "positions_v.qty", hidden=True)]

    def guided(*targets, summary="한 줄 요약"):
        s = screen(cols, [Condition("day", "date", label="기준일")], meta={"basis": "기준"})
        s["STP-1100"].summary = summary
        s["STP-1100"].guide = [GuideStep(t, "제목", "설명") for t in targets]
        return validate(s, CATALOG)

    assert guided("conditions", "cond.day", "grid.g", "grid.g.col.qty", "grid.g.col.name", "grid.g.meta.basis") == []
    for target, problem in [("cond.nope", "없는 조회조건"), ("grid.x", "없는 그리드"), ("grid.g.col.nope", "없는 열"),
                            ("grid.g.col.hid", "따로 보이지 않아요"), ("grid.g.col.symbol", "따로 보이지 않아요"),
                            ("grid.g.tools", "버튼이 없어요"), ("grid.g.meta.zero", "없는 키"),
                            ("grid.g.sum", "대상 형식"), ("button", "대상 형식")]:
        assert any(problem in e for e in guided(target)), target
    assert any("summary" in e for e in guided("grid.g", summary=""))
    assert any("80자" in e for e in guided(summary="가" * 81))


def test_shipped_guide_is_in_the_spec_and_the_page():
    """한 정의에서 화면(요약·설명 단계)과 화면정의서가 함께 나와요."""
    from ministp.ui.spec import screen_markdown
    s = load_screens()["STP-1310"]
    assert s.summary and len(s.guide) >= 5
    page = resolve(s, {})
    assert page["summary"] == s.summary and page["guide"][0]["target"] == "conditions"
    doc = screen_markdown(s, {})
    assert "## 설명 단계" in doc and "`grid.basket.col.target_weight`" in doc


def test_every_shipped_screen_has_a_summary_and_a_guide():
    """화면 위에는 한 줄만 두고 설명은 설명 보기로: 새 화면도 요약과 설명 단계를 함께 적어요."""
    lacking = [s.id for s in load_screens().values() if not (s.summary and s.guide)]
    assert lacking == []


def test_column_help_reaches_the_page_and_the_spec():
    """열 머리 도움말: 화면 계산 값은 help로, DB 컬럼은 DB 주석으로. 화면정의서에도 같은 설명이 적혀요."""
    from ministp.ui.spec import screen_markdown
    s = load_screens()["STP-1310"]
    page = resolve(s, CATALOG)
    plan = next(g for g in page["grids"] if g["id"] == "plan")
    cols = {c["name"]: c for c in plan["columns"]}
    assert cols["actual_weight"]["help"].startswith("주문금액 ÷ 총 주문금액") and cols["actual_weight"]["comment"] is None
    assert cols["symbol"]["comment"] == "종목코드"
    assert "설명: 주문금액 ÷ 총 주문금액" in screen_markdown(s, CATALOG)


def test_a_fixed_condition_must_be_one_the_transaction_takes():
    """12/4: 그리드의 고정 조회조건(종목정보 자산별 탭)은 그 트랜잭션의 조건이어야 해요."""
    import copy
    shipped = load_screens()
    assert not [e for e in validate({"STP-7100": shipped["STP-7100"]}, CATALOG) if "고정 조건" in e]
    bad = copy.deepcopy(shipped["STP-7100"])
    next(g for g in bad.grids if g.id == "etf").fixed = {"asset": "ETF"}
    assert any("고정 조건 asset은 STP7100R03에 없는 조회조건" in e for e in validate({"STP-7100": bad}, CATALOG))


def test_a_cell_opens_the_screen_of_what_it_holds():
    """셀 두 번 누르기 (12/5 사용자): 열의 성격에 맞는 화면. 종목 → 종목정보, 계좌 → 계좌 관리, 장부 → 장부 관리(그 계좌로),
    이름 열은 같은 그리드의 ID 열 값으로, 자기 화면이면 없음(그리드의 drill로)."""
    from ministp.ui.definitions import cell_link, cell_link_problems
    screens = load_screens()
    assert cell_link_problems(screens) == []

    def link(sid, grid, col):
        g = next(x for x in screens[sid].grids if x.id == grid)
        return cell_link(next(c for c in g.columns if c.name == col), g, sid)
    assert link("STP-1100", "holdings", "instrument_name") == {"kind": "종목", "screen": "STP-7100", "by": "keyword",
                                                                "from": "symbol"}
    assert link("STP-1400", "units", "account_alias") == {"kind": "계좌", "screen": "STP-4400", "by": "account",
                                                         "from": "account_id"}
    assert link("STP-1400", "units", "book_name") == {"kind": "장부", "screen": "STP-4410", "by": "row", "from": "book_id",
                                                     "account": "account_id"}
    assert link("STP-1400", "units", "company_alias")["screen"] == "STP-4421"
    assert link("STP-1400", "units", "cost") is None                       # 금액은 그리드의 drill
    assert link("STP-4400", "accounts", "account_id") is None              # 자기 화면: 그리드의 drill(계좌정보)
    assert link("STP-3100", "events", "seq")["screen"] == "STP-3200" and link("STP-3200", "events", "seq") is None


def test_an_arrow_moves_checked_rows_between_neighbouring_grids_of_a_row_tab():
    """화살표 (12/5 사용자 STP-4420): 가로 칸에서 바로 왼쪽 그리드와 이 그리드 사이 → ←. 두 그리드 다 체크박스가 있고,
    처리는 체크한 행과 그리드가 열린 값만 받아요 (입력 창이 없어요)."""
    from dataclasses import replace

    from ministp.ui.definitions import _transfer_problems, transfer_actions
    s = load_screens()["STP-4420"]
    g = {x.id: x for x in s.grids}
    assert _transfer_problems(g["mapped_accounts"], s, "w") == [] and _transfer_problems(g["mapped_books"], s, "w") == []
    assert transfer_actions(s, g["all_accounts"]) == ["STP4420U04"] and transfer_actions(s, g["mapped_accounts"]) == ["STP4420U05"]

    def problems(grid_id, **change):
        changed = replace(g[grid_id], **change)
        return _transfer_problems(changed, replace(s, grids=[changed if x.id == grid_id else x for x in s.grids]), "w")

    t = g["mapped_accounts"].transfer
    assert "from(바로 왼쪽 그리드)" in problems("mapped_accounts", transfer={"from": "all_accounts", "add": "STP4420U04"})[0]
    assert "바로 왼쪽 그리드여야" in problems("mapped_accounts", transfer={**t, "from": "companies"})[0]
    assert "pick이 있어야" in problems("mapped_accounts", pick=None)[0]
    assert any("다른 화면 것" in e for e in problems("mapped_accounts", transfer={**t, "add": "STP4400U01"}))
    # 매핑 삭제가 받는 건 매핑 계좌에서 체크한 행이에요
    assert any("체크한 행(map_accounts)을 받지 않아요" in e
               for e in problems("mapped_accounts", transfer={**t, "add": "STP4420U05"}))
    # 입력 창이 없으니 법인 장부 추가처럼 칸을 채워야 하는 처리는 화살표가 못 불러요
    assert any("필수 입력 purpose" in e for e in problems("mapped_accounts", transfer={**t, "add": "STP4420U06"}))
    assert "맨 왼쪽" in problems("companies", transfer=t)[0]
    stacked = replace(s, tabs=[{**x, "layout": "stack"} for x in s.tabs])
    assert "가로 칸 탭" in _transfer_problems(g["mapped_accounts"], stacked, "w")[0]


def test_compose_box_needs_a_new_work_button_and_a_textarea():
    """요청 상자(12/10 사용자): 행을 고르지 않는 버튼 하나를 그리드 위 큰 글 상자로, 줄글 항목은 textarea."""
    from dataclasses import replace

    from ministp.ui.definitions import _compose_problems
    g = load_screens()["STP-9100"].grids[0]
    assert _compose_problems(g, "g") == []
    assert "없는 버튼" in _compose_problems(replace(g, compose={"button": "nope", "text": "prompt"}), "g")[0]
    assert any("행을 고르는 버튼" in e for e in _compose_problems(replace(g, compose={"button": "answer", "text": "text"}), "g"))
    ask = next(b for b in g.actions if b.id == "ask")
    plain = replace(ask, fields=[replace(f, type="text") if f.name == "prompt" else f for f in ask.fields])
    assert any("type: textarea" in e for e in _compose_problems(replace(g, actions=[plain]), "g"))
    assert "형식은" in _compose_problems(replace(g, compose={"button": "ask"}), "g")[0]
    assert any("rows" in e for e in _compose_problems(replace(g, compose={**g.compose, "rows": 50}), "g"))
    assert g.compose["ai"] is True                                                    # AI에게 맡기는 상자: ✦와 AI 색
    assert any("ai는 true" in e for e in _compose_problems(replace(g, compose={**g.compose, "ai": "yes"}), "g"))


def test_doc_view_shows_writing_not_a_table_and_picks_no_rows():
    """문서 보기(12/10 사용자: 결과는 LLM이 답하듯 줄글로, 문서화는 내보내기): 누가·글 열이 있어야 하고 행을 고르지 않아요."""
    from dataclasses import replace

    from ministp.ui.definitions import _doc_problems
    screens = load_screens()
    s = screens["STP-9100"]
    g = next(x for x in s.grids if x.id == "result")
    assert g.view == "doc" and _doc_problems(g, s, "g") == []
    assert "who(누가" in _doc_problems(replace(g, doc={"text": "text"}), s, "g")[0]
    assert "열 nope가 이 그리드에 없어요" in _doc_problems(replace(g, doc={**g.doc, "head": "nope"}), s, "g")[0]
    assert any("합계" in e for e in _doc_problems(replace(g, totals=["text"]), s, "g"))
    assert any("행을 고르지 않아요" in e for e in _doc_problems(replace(g, id="jobs"), s, "g"))   # 상세의 목록이 될 수 없어요
    assert "문서 보기(view: doc)에만" in _doc_problems(replace(g, view="grid"), s, "g")[0]


def test_right_tabs_show_one_detail_at_a_time_instead_of_stacking():
    """오른쪽 탭(12/10 사용자: 결과 문서·주문안·호출처럼 성격이 다른 표는 위아래로 쌓지 않고 탭으로)."""
    from dataclasses import replace

    from ministp.ui.definitions import _layout_problems
    screens = load_screens()
    s = screens["STP-9100"]
    assert s.right == "tabs" and _layout_problems(s, "s") == []
    assert "right(오른쪽 상세)는" in _layout_problems(replace(s, right="side"), "s")[0]
    assert "좌우 구성(layout: split)에만" in _layout_problems(replace(s, layout="stack"), "s")[0]
    one = replace(s, grids=[g for g in s.grids if g.id in ("jobs", "result")])
    assert any("둘 이상일 때" in e for e in _layout_problems(one, "s"))
    assert sorted(k for k, x in screens.items() if x.right != "stack") == ["STP-0100", "STP-0400", "STP-5200", "STP-9100", "STP-9500", "STP-9510"]   # 화면 안내도 탭(개요·설명 단계·구성), 5200은 사용자의 화면 권한·그룹·결재 권한 (R-155), 변경 소식, 개발 요청도 탭(요청서·AI 해석·진행·증적)(전문·DB 변경)


# ---------- 자산 탭 (12/17 화면 원칙: 조회·종목·결재·대사는 한 화면에 자산 탭) ----------

def _asset_screen(assets, tabs=(), asset_col=None):
    cols = [Column("symbol", "instruments.symbol", format="code"), Column("qty", "positions_v.qty", format="number")]
    grids = [Grid("g", "보유", "STP1100R01", cols, load="open", asset_col=asset_col, tab=tabs[0]["id"] if tabs else None)]
    if tabs:
        grids.append(Grid("h", "다른 표", "STP1100R02", [Column("qty", "positions_v.qty", format="number")], load="open",
                          tab=tabs[1]["id"]))
    return {"STP-1100": Screen("STP-1100", "잔고", "", [], grids, tabs=list(tabs), assets=list(assets))}


def test_asset_tabs_show_groups_in_use_with_all_first():
    s = _asset_screen([0, 1, 2, 3, 4], asset_col="symbol")["STP-1100"]
    assert resolve(s, CATALOG)["assets"] == [{"no": 0, "name": "전체"}, {"no": 1, "name": "주식"},
                                            {"no": 2, "name": "ETF·ETN"}, {"no": 3, "name": "채권"}]   # 펀드는 아직 사용 전
    assert validate(_asset_screen([0, 1, 2], asset_col="symbol"), CATALOG) == []


@pytest.mark.parametrize("screens, problem", [
    (_asset_screen([], asset_col="symbol"), "자산 탭(assets)이 없는 화면에서 asset_col"),
    (_asset_screen([1, 1]), "겹치지 않는 자산 묶음 번호"),
    (_asset_screen([1, 12]), "겹치지 않는 자산 묶음 번호"),
    (_asset_screen([0, 4]), "사용 중인 묶음이 둘 이상"),
    (_asset_screen([0, 1], asset_col="name"), "asset_col name은 이 그리드의 열"),
    (_asset_screen([0, 1], tabs=[{"id": "a", "title": "가", "assets": [0, 3]}, {"id": "b", "title": "나"}]),
     "화면의 assets"),
    (_asset_screen([1, 2], tabs=[{"id": "a", "title": "가", "assets": [1]}, {"id": "b", "title": "나", "assets": [1]}]),
     "자산 탭 ETF·ETN에서 보이는 탭이 없어요"),
])
def test_asset_tab_problems(screens, problem):
    errs = validate(screens, CATALOG)
    assert any(problem in e for e in errs), errs


class _Conn:
    def __init__(self, kinds):
        self.kinds = kinds

    def execute(self, sql, params):
        codes = params[0]
        return type("R", (), {"fetchall": lambda _: [(c, self.kinds[c]) for c in codes if c in self.kinds]})()


def test_an_asset_tab_keeps_the_rows_of_its_group_and_the_rows_of_no_asset():
    from ministp.queries import Dataset
    from ministp.ui.transactions import by_asset_group
    conn = _Conn({"005930": "STOCK", "069500": "ETF", "KR1035": "BOND"})
    ds = Dataset(("symbol", "qty"), (("005930", 1), ("069500", 2), ("KR1035", 3), (None, 4)))
    other = Dataset(("x",), ((1,),))
    out = by_asset_group(conn, {"main": ds, "other": other}, "2:symbol")
    assert [r[1] for r in out["main"].rows] == [2, 4] and out["other"] is other    # 예수금 같은 줄(None)은 남아요
    assert by_asset_group(conn, {"main": ds}, "0:symbol")["main"] is ds               # 전체는 거르지 않아요
    typed = Dataset(("asset_type", "v"), (("STOCK", 1), ("BOND", 2), ("STOCK,ETF,ETN", 3), (None, 4)))
    assert [r[1] for r in by_asset_group(conn, {"m": typed}, "2:asset_type")["m"].rows] == [3, 4]
    assert [r[1] for r in by_asset_group(conn, {"m": typed}, "3:asset_type")["m"].rows] == [2, 4]
    with pytest.raises(TxError):
        by_asset_group(conn, {"m": typed}, "x:asset_type")
