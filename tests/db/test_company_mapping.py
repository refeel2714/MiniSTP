"""법인 계정과목표·매핑 (R-109, ERD v2.19): 원장은 MiniSTP 계정, ERP 전표는 법인이 올린 표의 계정."""
import csv
import datetime as dt
import pathlib

import psycopg
import pytest
import yaml

from db.test_ops import CAL, FEES, URL, D, conn  # noqa: F401
from ministp import __main__ as cli
from ministp import company_chart as cc
from ministp import audit, erp
from ministp import upload as up
from ministp.accounting import Account
from ministp.sample import build_sample

EXAMPLE = pathlib.Path(__file__).resolve().parents[2] / "docs" / "erp" / "mapping.example.yaml"
SIDE = {a.code: a.normal_side for a in Account}
START = D("2026-09-01")


def _chart_from_example(conn, cid="C0001", eff=START):
    """The example YAML as tables: its ERP accounts as the company chart, its lines as account maps."""
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    seen = set()
    for m, v in raw["accounts"].items():
        if v["code"] not in seen:
            seen.add(v["code"])
            cc.add_account(conn, cid, v["code"], v["name"], SIDE[str(m)], True, eff, "시험")
    for m, v in raw["accounts"].items():
        cc.set_account_map(conn, cid, str(m), v["code"], eff, "시험")
    cc.set_erp_setting(conn, cid, raw["document_type"], raw["currency"], eff, "시험")


def _span(conn):
    return conn.execute("select min(date), max(date) from journal_entries").fetchone()


def test_tables_that_say_what_the_mapping_file_says_give_the_same_documents(conn):
    build_sample(conn, CAL, FEES, days=6, seed=3)
    first, last = _span(conn)
    by_file = erp.export(conn, erp.load_mapping(EXAMPLE), first, last)
    _chart_from_example(conn)
    by_tables = erp.export(conn, None, first, last)
    strip = [(ln.doc_no, ln.line_no, ln.erp_code, ln.erp_name, ln.debit, ln.credit, ln.memo) for ln in by_file.lines]
    assert strip == [(ln.doc_no, ln.line_no, ln.erp_code, ln.erp_name, ln.debit, ln.credit, ln.memo)
                     for ln in by_tables.lines]
    assert by_tables.document_type == "SA" and {ln.currency for ln in by_tables.lines} == {"KRW"}
    assert by_tables.mapping.sha256 and len(by_tables.mapping.sha256) == 64
    with pytest.raises(erp.ErpError, match="매핑 파일을 쓰지 않아요"):     # 질문 6: 표가 있으면 YAML은 거부
        erp.export(conn, erp.load_mapping(EXAMPLE), first, last)


def test_a_template_line_map_wins_over_the_account_map_and_reversals_follow_the_original(conn):
    build_sample(conn, CAL, FEES, days=25, seed=3)
    first, last = _span(conn)
    _chart_from_example(conn)
    cc.add_account(conn, "C0001", "8110120", "ETF처분이익", "C", True, START, "시험")
    cc.add_account(conn, "C0001", "1130111", "평가조정-당일", "D", True, START, "시험")
    # ETF를 판 이익만 다른 계정으로 (질문 3), 평가이익 전표의 평가조정 줄은 다른 계정과 적요로 (질문 4)
    cc.set_template_map(conn, "C0001", "JT-2102", "C", "4010", "ETF", "8110120", None, START, "시험")
    cc.set_template_map(conn, "C0001", "JT-2103", "C", "1100", None, "1130100", None, START, "시험")
    cc.set_template_map(conn, "C0001", "JT-4101", "D", "1110", None, "1130111", "평가조정(당일)", START, "시험")
    r = erp.export(conn, None, first, last)
    etf = {s for (s,) in conn.execute("select symbol from instruments where asset_type = 'ETF'")}
    gains = [ln for ln in r.lines if ln.ministp_accounts == "4010"]
    assert gains, "the sample sells at a gain"
    assert all(ln.erp_code == ("8110120" if ln.symbol in etf else "8110100") for ln in gains)
    val = [ln for ln in r.lines if ln.ministp_accounts == "1110" and ln.debit and not ln.reverses]
    assert val and all(ln.erp_code == "1130111" and ln.memo == "평가조정(당일)" for ln in val)
    back = [ln for ln in r.lines if ln.ministp_accounts == "1110" and ln.reverses]
    originals = {(ln.doc_no, ln.ministp_accounts): ln.erp_code for ln in r.lines}
    for ln in back:     # 평가 환입은 원 전표의 법인 계정 그대로, 차대만 반대 (원 전표가 범위 밖이어도)
        assert ln.erp_code == originals.get((ln.reverses, "1110"), ln.erp_code)
    assert any(ln.erp_code == "1130111" and ln.credit for ln in back)


def test_a_line_with_no_company_account_stops_the_export_and_the_check_shows_it(conn, capsys):
    build_sample(conn, CAL, FEES, days=3, seed=3)
    first, last = _span(conn)
    cc.add_account(conn, "C0001", "1110300", "증권사예치금", "D", True, START, "시험")
    cc.set_account_map(conn, "C0001", "1010", "1110300", START, "시험")
    with pytest.raises(erp.ErpError, match="법인 계정 매핑이 없는 줄") as e:
        erp.export(conn, None, first, last)
    assert "ERP설정" in str(e.value)
    report = cc.report(conn, "C0001", last)
    assert not report.ok and report.setting is None
    assert any(ln.template == "JT-3001" and ln.ministp == "1010" and ln.resolution.code == "1110300" for ln in report.lines)
    assert cli.run(["erp", "mapping", "check", "--company", "C0001", "--as-of", last.isoformat()],
                   environ={"MINISTP_DATABASE_URL": URL}) == 3
    out = capsys.readouterr().out
    assert "(빈 줄)" in out and "1010 증권예치금" in out and "ERP 설정: 없음" in out


def test_writes_keep_history_and_refuse_what_does_not_fit(conn):
    build_sample(conn, CAL, FEES, days=1, seed=3)
    with pytest.raises(cc.MappingError, match="계정과목표에 9999가 없어요"):
        cc.set_account_map(conn, "C0001", "1010", "9999", START, "시험")
    cc.add_account(conn, "C0001", "A-1", "예치금", "D", True, START, "시험")
    assert cc.set_account_map(conn, "C0001", "1010", "A-1", START, "시험") is None
    cc.add_account(conn, "C0001", "B-1", "보통예금", "D", True, START, "시험")
    warn = cc.set_account_map(conn, "C0001", "3010", "B-1", START, "시험")
    assert warn and "정상잔액 방향이 달라요" in warn                     # 질문 5: 경고만, 들어감
    with pytest.raises(cc.MappingError, match="원 전표의 법인 계정"):
        cc.set_template_map(conn, "C0001", "JT-4001", "D", "1110", None, "A-1", None, START, "시험")
    with pytest.raises(cc.MappingError, match="줄이 없어요"):
        cc.set_template_map(conn, "C0001", "JT-2101", "C", "1100", None, "A-1", None, START, "시험")
    with pytest.raises(cc.MappingError, match="빨라요"):
        cc.add_account(conn, "C0001", "A-1", "예치금(증권)", "D", True, START - dt.timedelta(days=1), "시험")
    later = START + dt.timedelta(days=30)
    cc.add_account(conn, "C0001", "A-1", "예치금(증권)", "D", False, later, "이름 바꾸고 사용 중지")
    r = cc.Resolver(conn, "C0001")
    assert r.account("A-1", START).name == "예치금" and r.account("A-1", later).name == "예치금(증권)"
    assert r.resolve("JT-3001", "C", "1010", None, later).code == "A-1"     # 지난 매핑은 그대로 가리켜요
    with pytest.raises(cc.MappingError, match="사용하지 않아요"):
        cc.set_account_map(conn, "C0001", "1020", "A-1", later, "시험")
    with pytest.raises(psycopg.Error, match="append-only"):
        conn.execute("update company_account_maps set company_account = 'B-1'")
    conn.rollback()


def _book(path, sheets):
    import openpyxl
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for name, rows in sheets.items():
        ws = wb.create_sheet(name)
        for r in rows:
            ws.append(r)
    wb.save(path)
    return path


CHART = [["법인ID", "계정코드", "계정명", "정상잔액", "사용", "적용시작일"],
         ["C0001", "1110300", "증권사예치금", "차변", "", "2026-09-01"],
         ["C0001", "1110100", "보통예금", "차변", "", "2026-09-01"],
         ["C0001", "8110100", "처분이익", "대변", "", "2026-09-01"],
         ["C0001", "8110120", "ETF처분이익", "대변", "", "2026-09-01"],
         ["C0001", "1130100", "FVPL금융자산", "차변", "", "2026-09-01"]]
MAPS = [["법인ID", "MiniSTP계정", "법인계정", "적용시작일"],
        ["C0001", "1010", "1110300", "2026-09-01"],
        ["C0001", "3010", "1110100", "2026-09-01"],
        ["C0001", "4010", "8110100", "2026-09-01"],
        ["C0001", "1100", "1130100", "2026-09-01"]]


def test_the_four_sheets_go_in_with_a_warning_and_a_pair_must_agree(conn, tmp_path):
    build_sample(conn, CAL, FEES, days=1, seed=3)
    today = D("2026-11-30")
    lines = [["법인ID", "모형코드", "차대", "MiniSTP계정", "자산유형", "법인계정", "적요", "적용시작일"],
             ["C0001", "JT-2102", "대변", "4010", "ETF", "8110120", "", "2026-09-01"],
             ["C0001", "JT-2102", "대변", "1100", "", "1110300", "", "2026-09-01"]]   # JT-2103와 공통 줄인데 다름
    erp_rows = [["법인ID", "전표유형", "통화"], ["C0001", "SA", ""]]
    f = _book(tmp_path / "매핑.xlsx", {"법인계정": CHART, "계정매핑": MAPS, "모형매핑": lines, "ERP설정": erp_rows})
    with audit.acting_as("CLI", "choi.cfo"):        # 샘플의 권한 관리자
        _four_sheets(conn, tmp_path, today, f, lines, erp_rows)


def _four_sheets(conn, tmp_path, today, f, lines, erp_rows):
    out = up.check(conn, f, today)
    assert [r.kind for r in out.errors] == ["TEMPLATE_MAP"] and "JT-2102·JT-2103의 공통 줄 대변 1100" in out.errors[0].message
    warned = [r for r in out.results if r.warning]
    assert [r.key for r in warned] == ["C0001:3010"]                       # 본사 자금 대체 → 보통예금
    lines[2] = ["C0001", "JT-2103", "대변", "4010", "", "없음", "", "2026-09-01"]  # 없는 줄
    f = _book(tmp_path / "매핑2.xlsx", {"법인계정": CHART, "계정매핑": MAPS, "모형매핑": lines, "ERP설정": erp_rows})
    out = up.check(conn, f, today)
    assert len(out.errors) == 1 and "JT-2103" in out.errors[0].message and "줄이 없어요" in out.errors[0].message
    del lines[2]
    f = _book(tmp_path / "매핑3.xlsx", {"법인계정": CHART, "계정매핑": MAPS, "모형매핑": lines, "ERP설정": erp_rows})
    done = up.apply(conn, f, today)
    assert done.applied and done.count("NEW") == 5 + 4 + 1 + 1
    assert conn.execute("select warning from upload_rows where batch_id = %s and row_key = 'C0001:3010'",
                        (done.batch_id,)).fetchone()[0]
    again = up.check(conn, f, today)
    assert again.count("SAME") == len(again.results)                      # 같은 파일을 다시 올려도 그대로
    r = cc.Resolver(conn, "C0001")
    assert r.resolve("JT-2102", "C", "4010", "ETF", today).code == "8110120"
    assert r.resolve("JT-2102", "C", "4010", "STOCK", today).code == "8110100"
    assert r.setting(today) == ("SA", "KRW")
    tmpl = up.write_template(tmp_path / "지금.xlsx", [up.KINDS["TEMPLATE_MAP"]], conn, today)
    import openpyxl
    rows = list(openpyxl.load_workbook(tmpl)["모형매핑"].iter_rows(values_only=True))
    assert rows[1][:6] == ("C0001", "JT-2102", "대변", "4010", "ETF", "8110120")


def test_a_csv_of_template_lines_is_recognised_by_its_header(conn, tmp_path):
    build_sample(conn, CAL, FEES, days=1, seed=3)
    p = tmp_path / "lines.csv"
    with p.open("w", encoding="cp949", newline="") as fh:
        csv.writer(fh).writerows([["법인ID", "모형코드", "차대", "MiniSTP계정", "법인계정"],
                                  ["C0001", "JT-1001", "차변", "1010", "1110300"]])
    sheets, _ = up.read_file(p)
    assert sheets[0].kind.code == "TEMPLATE_MAP"
    with audit.acting_as("CLI", "choi.cfo"):
        out = up.check(conn, p, D("2026-11-30"))
    assert "계정과목표에 1110300가 없어요" in out.errors[0].message
