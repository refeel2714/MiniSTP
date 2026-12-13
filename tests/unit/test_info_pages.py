"""0 시작하기 정보 화면 (STP-0300~0700): 원천 파일이 화면·규칙과 맞는지."""
import datetime as dt

from ministp.ui import info_pages as ip


def test_flows_and_glossary_point_at_screens_and_rules_that_exist():
    assert ip.flow_problems() == []
    assert ip.glossary_problems() == []
    assert len(ip.flows()) >= 5 and len(ip.glossary()) >= 30


def test_rules_are_read_from_the_spec():
    got = {r[0]: r for r in ip.rules()}
    assert len(got) > 100
    assert ip.rule_code("R-11") == "R-011" and ip.rule_about("R-011").rows[0][0] == "R-011"
    assert got["R-11"][1] == "결제일" and got["R-11"][3].startswith("2.")
    refs = ip.rule_screens("R-157").rows
    assert ip.rule_list("R-037").rows[0][0] == "R-037"
    assert ("STP-0200", "공지 캘린더") == refs[0][:2]


def test_flow_rows_put_steps_under_their_flow():
    rows = ip.flow_list().rows
    assert rows[0][0] == "F:equity" and rows[0][1] == "class" and "→" in rows[0][5]
    assert rows[1][0] == "S:equity:1" and rows[1][3] == 1
    screens = ip.flow_screens("F:equity").rows
    assert [r[0] for r in screens] == sorted(r[0] for r in screens)       # 단계 순서
    assert len(ip.flow_screens("S:equity:2").rows) == 1
    assert ip.flow_list("배당").rows[0][2] == "배당 받기"


def test_changes_newest_first_with_new_screens():
    ds = ip.changes(dt.date(2026, 12, 12), dt.date(2026, 12, 12))
    kinds = [r[2] for r in ds.rows]
    assert "새 화면" in kinds and "스펙" in kinds
    assert all(r[1] == dt.date(2026, 12, 12) for r in ds.rows)
    key = next(r[0] for r in ds.rows if r[3] == "STP-0300")
    assert ip.change_detail(key).rows[0][6] == "STP-0300"


def test_terms_find_their_screens():
    rows = ip.term_screens("주문지").rows
    assert rows[0][2] == "대표 화면" and {r[0] for r in rows} >= {"STP-1210", "STP-5100"}
    assert [r[0] for r in ip.term_list("배당락").rows] == ["배당락일"]


def test_db_changes_read_the_migration():
    from ministp.store import migrate as mg
    sql = next(m for m in mg.discover() if m.name == "announcements").sql
    rows = ip.db_changes(sql)
    assert ("테이블 신설", "announcement_rules") == rows[0][:2]
    col = next(r for r in rows if r[1] == "announcement_rules.shift_days")
    assert col[2].startswith("앞당김") and col[3] == "integer" and "abs(shift_days) <= 20" in col[4]
    assert any(r[0] == "공통코드" and r[1] == "ANNOUNCE_LEVEL.IMPORTANT" for r in rows)
    spec = next(r for r in ip.changes(dt.date(2026, 12, 12), dt.date(2026, 12, 12), "스펙").rows if r[3] == "v1.114")
    ds, meta = ip.change_db(spec[0])
    assert meta["migration"].startswith("0049_announcements") and len(ds.rows) == len(rows)


def test_the_last_change_day_skips_quiet_days():
    """기간 없이 열면 바뀐 것이 있는 마지막 날을 보여 줘요 (12/13 일요일에 변경 소식이 비어 화면 시험이 실패)."""
    from ministp.ui import info_pages as ip
    for upto in (dt.date(2026, 12, 13), dt.date(2026, 12, 20)):
        day = ip.last_change_day(upto)
        assert day <= upto and ip.changes(day, day).rows    # git 기록이 얕아도(CI) 화면·스펙 판으로 날이 잡혀요
    assert ip.last_change_day(dt.date(2026, 12, 12)) == dt.date(2026, 12, 12)
    assert ip.last_change_day(dt.date(2000, 1, 1)) == dt.date(2000, 1, 1)
