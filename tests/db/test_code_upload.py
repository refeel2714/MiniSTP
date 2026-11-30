"""공통코드명 일괄 변경 (R-112, ERD v2.22): 공통코드 시트 한 파일로 코드명을 법인 용어로 바꿔요."""
import csv

import pytest

from db.test_ops import CAL, FEES, D, conn  # noqa: F401
from ministp import codes
from ministp import upload as up

TODAY = D("2026-11-30")
HEAD = ["그룹ID", "코드", "코드명", "설명", "사용"]


def _file(path, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        csv.writer(fh).writerows([HEAD] + rows)
    return path


def _check(conn, f):  # noqa: F811
    return up.check(conn, f, TODAY, calendar=CAL, fees=FEES)


def _name(conn, g, c):  # noqa: F811
    return conn.execute("select name, description, in_use from common_codes where group_id = %s and code = %s",
                        (g, c)).fetchone()


def test_names_change_in_one_file_and_the_old_name_stays_in_the_log(conn, tmp_path):
    before = _name(conn, "ACCOUNT_STATUS", "OPEN")
    f = _file(tmp_path / "코드.csv", [["ACCOUNT_STATUS", "OPEN", "사용 중", "", ""],
                                      ["ACCOUNT_STATUS", "CLOSED", _name(conn, "ACCOUNT_STATUS", "CLOSED")[0], "", ""]])
    out = _check(conn, f)
    assert [r.action for r in out.results] == ["CHANGE", "SAME"] and not out.errors
    assert out.results[0].changes == {"name": [before[0], "사용 중"]}
    assert up.apply(conn, f, TODAY, calendar=CAL, fees=FEES).applied
    assert _name(conn, "ACCOUNT_STATUS", "OPEN") == ("사용 중", before[1], True)     # 빈 설명은 그대로
    log = conn.execute("select detail from audit_log where action = 'CODE_RENAME'").fetchone()[0]
    assert log["from"] == before[0] and log["to"] == "사용 중"
    assert _check(conn, f).results[0].action == "SAME"


def test_an_operator_group_gets_new_codes_and_switches(conn, tmp_path):
    codes.add_group(conn, "MEMO_KIND", "메모 종류")
    codes.add_code(conn, "MEMO_KIND", "A", "일반")
    f = _file(tmp_path / "x.csv", [["memo_kind", "A", "일반", "", "N"], ["MEMO_KIND", "B", "긴급", "급한 메모", ""]])
    assert [r.action for r in up.apply(conn, f, TODAY, calendar=CAL, fees=FEES).results] == ["CHANGE", "NEW"]
    assert _name(conn, "MEMO_KIND", "A")[2] is False and _name(conn, "MEMO_KIND", "B") == ("긴급", "급한 메모", True)


@pytest.mark.parametrize("rows, what", [
    ([["NO_GROUP", "X", "이름", "", ""]], "없는 코드 그룹"),
    ([["ACCOUNT_STATUS", "NEW_ONE", "새 상태", "", ""]], "코드를 더할 수 없어요"),
    ([["ACCOUNT_STATUS", "OPEN", "정상", "", "N"]], "사용 여부를 바꿀 수 없어요"),
    ([["ACCOUNT_STATUS", "OPEN", "거래정지", "", ""]], "겹쳐요"),
])
def test_rows_that_cannot_go_in(conn, tmp_path, rows, what):
    out = _check(conn, _file(tmp_path / "x.csv", rows))
    assert len(out.errors) == 1 and what in out.errors[0].message


def test_the_template_carries_every_code(conn, tmp_path):
    rows = up.template_rows(conn, up.KINDS["COMMON_CODE"], TODAY)
    assert rows[0] == ["그룹ID*", "코드*", "코드명*", "설명", "사용"]
    assert len(rows) - 1 == conn.execute("select count(*) from common_codes").fetchone()[0]
