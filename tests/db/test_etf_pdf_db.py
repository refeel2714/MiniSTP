"""ETF 구성종목 원장 (R-153, ERD v2.46): KIS 상위 30 + 기타, KRX PDF 엑셀(전체), 같은 날 KRX 우선, 수정 금지."""
import datetime as dt
import os

import pytest

from ministp import etf_pdf
from ministp.store import PostgresLedgerStore

psycopg = pytest.importorskip("psycopg")

URL = os.environ.get("MINISTP_TEST_DATABASE_URL")
pytestmark = [pytest.mark.db, pytest.mark.skipif(not URL, reason="MINISTP_TEST_DATABASE_URL not set")]

DAY = dt.date(2026, 12, 12)
AT = dt.datetime(2026, 12, 12, 16, 0)  # noqa: DTZ001
BODY = {"rt_cd": "0", "output1": {"nav": "78757.83", "etf_cu_unit_scrt_cnt": "100000", "etf_cnfg_issu_cnt": "201",
                                  "etf_ntas_ttam": "1"},
        "output2": [{"stck_shrn_iscd": "000660", "hts_kor_isnm": "SK하이닉스", "stck_prpr": "1",
                     "etf_vltn_amt": "1044832000", "etf_cnfg_issu_rlim": "24.65"},
                    {"stck_shrn_iscd": "005930", "hts_kor_isnm": "삼성전자", "stck_prpr": "1",
                     "etf_vltn_amt": "1306991700", "etf_cnfg_issu_rlim": "31.45"}]}
KRX_CSV = ("종목코드,구성종목명,주식수(계약수),평가금액,시가총액,시가총액기준구성비율\n"
           "005930,삼성전자,\"18,407\",\"1,306,897,000\",1,31.40\n"
           "000660,SK하이닉스,\"5,804\",\"1,044,720,000\",1,24.60\n"
           ",원화예금,,\"1,000,000\",,0.02\n").encode("cp949")


@pytest.fixture
def conn():
    with psycopg.connect(URL, autocommit=True) as c:
        c.execute("drop schema if exists public cascade; create schema public")
        PostgresLedgerStore(c).init_schema(opened_on=dt.date(2026, 11, 18))
        yield c


def test_kis_load_keeps_top_rows_and_one_other_line(conn, tmp_path):
    etf_pdf.save(tmp_path, DAY, "069500", BODY, AT)
    [r] = etf_pdf.load_saved(conn, tmp_path, DAY)
    assert r.new and r.items == 3
    head, rows = etf_pdf.current(conn, "069500", DAY)
    assert head[2] == "KIS" and head[3] == 201
    assert [(x[1], float(x[4]), x[5]) for x in rows] == [("삼성전자", 31.45, False), ("SK하이닉스", 24.65, False),
                                                         ("기타 (199종목)", 43.9, True)]
    assert rows[2][0] is None
    again = etf_pdf.load_saved(conn, tmp_path, DAY)
    assert not again[0].new and again[0].load_id == r.load_id
    assert conn.execute("select count(*) from audit_log where action = 'ETF_PDF_LOAD'").fetchone()[0] == 1


def test_a_changed_file_is_not_loaded(conn, tmp_path):
    saved = etf_pdf.save(tmp_path, DAY, "069500", BODY, AT)
    saved.path.write_text(saved.path.read_text(encoding="utf-8").replace("31.45", "99.00"), encoding="utf-8")
    with pytest.raises(etf_pdf.EtfPdfError, match="해시"):
        etf_pdf.load_saved(conn, tmp_path, DAY)


def test_krx_file_is_the_whole_composition_and_wins_that_day(conn, tmp_path):
    etf_pdf.save(tmp_path, DAY, "069500", BODY, AT)
    etf_pdf.load_saved(conn, tmp_path, DAY)
    f = tmp_path / "krx.csv"
    f.write_bytes(KRX_CSV)
    r = etf_pdf.import_krx(conn, f, "069500", DAY)
    assert r.items == 3 and r.source == "KRX"
    head, rows = etf_pdf.current(conn, "069500", DAY)
    assert head[2] == "KRX" and not any(x[5] for x in rows)
    assert [(x[0], x[1], float(x[2] or 0), float(x[4])) for x in rows] == [
        ("005930", "삼성전자", 18407, 31.40), ("000660", "SK하이닉스", 5804, 24.60), (None, "원화예금", 0, 0.02)]
    # 다음 날은 KRX가 없으면 그 전 가장 가까운 날을 써요
    assert etf_pdf.current(conn, "069500", DAY + dt.timedelta(days=3))[0][1] == DAY


def test_krx_without_weight_column_counts_it_from_value(conn, tmp_path):
    f = tmp_path / "krx.csv"
    f.write_text("종목코드,구성종목명,평가금액\n005930,삼성전자,300\n000660,SK하이닉스,100\n", encoding="utf-8")
    etf_pdf.import_krx(conn, f, "069500", DAY)
    _, rows = etf_pdf.current(conn, "069500", DAY)
    assert [float(x[4]) for x in rows] == [75.0, 25.0]


def test_krx_xlsx(conn, tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["종목코드", "구성종목명", "주식수(계약수)", "평가금액", "시가총액 기준 구성비율"])
    ws.append(["005930", "삼성전자", 18407, 1306897000, 60])
    ws.append(["000660", "SK하이닉스", 5804, 1044720000, 40])
    f = tmp_path / "pdf.xlsx"
    wb.save(f)
    assert etf_pdf.import_krx(conn, f, "069500", DAY).items == 2


def test_a_file_that_is_not_a_krx_pdf_is_refused(conn, tmp_path):
    f = tmp_path / "x.csv"
    f.write_text("a,b\n1,2\n", encoding="utf-8")
    with pytest.raises(etf_pdf.EtfPdfError, match="머리글"):
        etf_pdf.import_krx(conn, f, "069500", DAY)


def test_rows_cannot_be_changed(conn, tmp_path):
    etf_pdf.save(tmp_path, DAY, "069500", BODY, AT)
    etf_pdf.load_saved(conn, tmp_path, DAY)
    for stmt in ("update etf_pdf_items set weight = 1", "delete from etf_pdf_loads"):
        with pytest.raises(psycopg.Error):
            conn.execute(stmt)


def test_screen_shows_each_etf_on_the_nearest_day_and_its_lines(conn, tmp_path):
    from ministp.cli import krx_calendar
    from ministp.fees import FeeSchedule
    from ministp.ui.transactions import TxContext, run_tx
    etf_pdf.save(tmp_path, DAY, "069500", BODY, AT)
    etf_pdf.load_saved(conn, tmp_path, DAY)
    ctx = TxContext(conn, krx_calendar(), FeeSchedule.kis_paper(), DAY + dt.timedelta(days=2))
    ds = run_tx("STP7110R01", ctx, {}).datasets["main"]
    [row] = [dict(zip(ds.columns, r)) for r in ds.rows]
    assert (row["etf_symbol"], row["base_date"], row["source"], row["rows"], float(row["top_weight"])) == (
        "069500", DAY, "KIS", 3, 56.10)
    assert run_tx("STP7110R01", ctx, {"date": "2026-12-11"}).datasets["main"].rows == ()
    items = run_tx("STP7110R02", ctx, {"load_id": row["load_id"]}).datasets["main"]
    assert [r[2] for r in items.rows] == ["삼성전자", "SK하이닉스", "기타 (199종목)"] and items.rows[2][6] == "기타"
