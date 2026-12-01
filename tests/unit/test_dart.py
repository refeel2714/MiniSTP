"""R-117 보유 종목 공시 감시: DART answers sorted into corporate actions, without network."""
import datetime as dt
import json

import pytest
from fake_dart import FakeDart

from ministp import dart

D = dt.date


@pytest.mark.parametrize("name,code", [
    ("현금ㆍ현물배당결정", "DIVIDEND"), ("[기재정정]현금ㆍ현물배당결정", "DIVIDEND"), ("주식분할결정", "SPLIT"),
    ("주식병합결정", "SPLIT"), ("회사분할결정", "MERGER"), ("회사합병결정", "MERGER"), ("감자결정", "REDUCTION"),
    ("무상증자결정", "CAPITAL"), ("주요사항보고서(자기주식취득결정)", "TREASURY"), ("주주총회소집결의", "MEETING"),
    ("분기보고서 (2026.09)", "PERIODIC"), ("상장폐지사유발생", "DELISTING"), ("매매거래정지및정지해제(중요내용공시)", "DELISTING"),
    ("주식등의대량보유상황보고서(일반)", "OWNERSHIP"), ("임원ㆍ주요주주특정증권등소유상황보고서", "OWNERSHIP"),
    ("임원·주요주주특정증권등소유상황보고서", "OWNERSHIP"), ("투자설명서", "OTHER"),
])
def test_report_names_become_corporate_actions(name, code):
    assert dart.classify(name).code == code


def test_correction_tag_is_kept():
    assert dart.correction("[기재정정]분기보고서") == "기재정정" and dart.correction("분기보고서") == ""


def test_watch_sorts_by_priority_skips_etfs_and_unknown_codes(tmp_path):
    fake = FakeDart()
    held = [("005930", "삼성전자", "STOCK"), ("000660", "SK하이닉스", "STOCK"), ("069500", "KODEX 200", "ETF"),
            ("123456", "없는회사", "STOCK")]
    w = dart.watch(held, "KEY", tmp_path, D(2026, 10, 10), D(2026, 10, 26), D(2026, 10, 26), fake)
    rec = w.record()
    assert [f["category"] for f in rec["filings"]] == ["SPLIT", "DIVIDEND", "PERIODIC"]
    assert rec["ownership_reports"] == 1 and rec["ownership_shown"] is False
    assert rec["filings"][0]["url"].endswith("20261021800004") and rec["filings"][2]["correction"] == "기재정정"
    assert rec["by_priority"] == {"높음": 1, "보통": 1, "낮음": 1}
    everything = w.record(include_ownership=True)
    assert [f["category"] for f in everything["filings"]][-1] == "OWNERSHIP" and everything["by_priority"]["낮음"] == 2
    assert {s["symbol"]: s["reason"][:3] for s in rec["skipped"]} == {"069500": "ETF", "123456": "DAR"}
    assert (tmp_path / "2026-10-26" / "CORPCODE.xml").exists()
    json.dumps(rec, ensure_ascii=False)


def test_corp_codes_are_reused_for_a_week_then_fetched_again(tmp_path):
    fake = FakeDart()
    dart.load_corp_codes(tmp_path, "KEY", D(2026, 10, 1), fake)
    _, day = dart.load_corp_codes(tmp_path, "KEY", D(2026, 10, 7), fake)
    assert day == D(2026, 10, 1) and sum("corpCode" in c for c in fake.calls) == 1
    _, day = dart.load_corp_codes(tmp_path, "KEY", D(2026, 10, 8), fake)
    assert day == D(2026, 10, 8) and sum("corpCode" in c for c in fake.calls) == 2


def test_every_page_is_read():
    fake = FakeDart(filings={"C": [{"rcept_dt": f"202610{d:02}", "report_nm": "기타", "rcept_no": str(d)}
                                   for d in range(1, 8)]}, page_count=3)
    assert len(dart.search("KEY", "C", D(2026, 10, 1), D(2026, 10, 31), fake)) == 7
    assert len(fake.calls) == 3


def test_dart_errors_are_refused_and_the_key_never_shows():
    def bad(url):
        return json.dumps({"status": "010", "message": "등록되지 않은 키입니다."}).encode()
    with pytest.raises(dart.DartError, match="010"):
        dart.search("SECRET", "C", D(2026, 10, 1), D(2026, 10, 2), bad)
    with pytest.raises(dart.DartError, match="010"):
        dart.load_corp_codes(__import__("pathlib").Path("/nonexistent-dir-x"), "SECRET", D(2026, 10, 1),
                             lambda u: b"<result><status>010</status><message>key</message></result>")
    assert "SECRET" not in dart.safe_message(OSError("GET ...?crtfc_key=SECRET failed"), "SECRET")


def test_no_key_or_bad_period_is_refused_before_any_call(tmp_path):
    fake = FakeDart()
    with pytest.raises(dart.DartError, match="MINISTP_DART_KEY"):
        dart.watch([("005930", "", "STOCK")], "", tmp_path, D(2026, 10, 1), D(2026, 10, 2), D(2026, 10, 2), fake)
    with pytest.raises(dart.DartError, match="90"):
        dart.watch([("005930", "", "STOCK")], "K", tmp_path, D(2026, 1, 1), D(2026, 10, 2), D(2026, 10, 2), fake)
    assert fake.calls == []
