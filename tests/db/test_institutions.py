"""기관 마스터 (R-113) and loading it from outside (R-114): ids by 기관 구분, roles and identifiers as history,
issuers of instruments, the DART and FSC loads (fetch → stage → apply / discard)."""
import datetime as dt
import io
import json
import os
import zipfile

import pytest

from ministp import __main__ as cli
from ministp import institutions as inst
from ministp.accounts import add_company, set_profile
from ministp.instruments import AssetType, Instrument, Market
from ministp.ops import OpsError, add_instrument
from ministp.store import PostgresLedgerStore

psycopg = pytest.importorskip("psycopg")

URL = os.environ.get("MINISTP_TEST_DATABASE_URL")
pytestmark = [pytest.mark.db, pytest.mark.skipif(not URL, reason="MINISTP_TEST_DATABASE_URL not set")]

DAY = dt.date(2026, 11, 30)
SAMSUNG = Instrument("005930", "삼성전자", Market.KOSPI, AssetType.STOCK)
HYNIX = Instrument("000660", "SK하이닉스", Market.KOSPI, AssetType.STOCK)
KODEX = Instrument("069500", "KODEX 200", Market.KOSPI, AssetType.ETF)
ODD = Instrument("999990", "목록에 없는 종목", Market.KOSDAQ, AssetType.STOCK)


@pytest.fixture
def conn():
    with psycopg.connect(URL, autocommit=True) as c:
        c.execute("drop schema if exists public cascade; create schema public")
        PostgresLedgerStore(c).init_schema(opened_on=dt.date(2026, 11, 18))
        for i in (SAMSUNG, HYNIX, KODEX, ODD):
            add_instrument(c, i)
        yield c


def dart_zip(*rows) -> bytes:
    xml = "<result>" + "".join(
        f"<list><corp_code>{c}</corp_code><corp_name>{n}</corp_name><stock_code>{s}</stock_code>"
        f"<modify_date>20261101</modify_date></list>" for c, n, s in rows) + "</result>"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("CORPCODE.xml", xml.encode("utf-8"))
    return buf.getvalue()


def fsc_page(*rows, total=None) -> bytes:
    items = [{"fncoNm": n, "crno": c, "bzno": b, "fssCorpUnqNo": f, "mntrFcnFncoCd": k} for n, c, b, f, k in rows]
    return json.dumps({"response": {"header": {"resultCode": "00", "resultMsg": "NORMAL SERVICE."},
                                    "body": {"items": {"item": items}, "totalCount": total or len(items)}}},
                      ensure_ascii=False).encode("utf-8")


# ---------- what 0023 / a new database starts with ----------

def test_a_new_database_has_our_company_and_the_broker_as_institutions(conn):
    rows = {r.inst_id: r for r in inst.list_all(conn, DAY)}
    assert rows["B00001"].name == "기본 법인" and rows["B00001"].roles == ("OWN",)
    assert rows["F00001"].name == "한국투자증권" and rows["F00001"].roles == ("BROKER",)
    assert inst.ids_on(conn, "F00001", DAY) == {"BROKER_CODE": "KIS"}
    assert inst.company_institution(conn, "C0001") == "B00001"


# ---------- ids by 기관 구분 (11/30 사용자) ----------

def test_the_id_is_the_letter_of_its_kind_and_a_number_counted_within_it(conn):
    assert inst.add(conn, "FIN", "신한은행", "BANK", DAY) == "F00002"
    assert inst.add(conn, "B", "KIS자산평가", "VALUATION", DAY) == "B00002"
    assert inst.add(conn, "PUB", "한국예탁결제원", "COUNTERPARTY", DAY) == "P00001"
    assert inst.add(conn, "X", "Foreign Broker", "BROKER", DAY) == "X00001"
    assert inst.add(conn, "FIN", "삼성자산운용", "ASSET_MANAGER", DAY) == "F00003"


def test_the_database_holds_the_letter_to_the_kind(conn):
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("insert into institutions (inst_id, inst_type) values ('B00009', 'FIN')")


def test_nothing_is_changed_or_deleted(conn):
    for sql in ("update institution_profiles set name = 'x'", "delete from institution_roles",
                "update institutions set inst_type = 'PUB'", "delete from company_institutions"):
        with pytest.raises(psycopg.Error):
            conn.execute(sql)


def test_a_company_of_ours_is_registered_with_its_institution_and_its_name_follows(conn):
    add_company(conn, "C0002", "계열사 B", legal_name="계열사 비 주식회사", effective_from=DAY)
    new = inst.company_institution(conn, "C0002")
    assert new == "B00002" and inst.name_on(conn, new, DAY) == "계열사 비 주식회사"
    assert inst.roles_on(conn, new, DAY) == {"OWN"}
    set_profile(conn, "C0002", DAY + dt.timedelta(days=1), "상호 변경", legal_name="계열사 씨 주식회사")
    assert inst.name_on(conn, new, DAY) == "계열사 비 주식회사"
    assert inst.name_on(conn, new, DAY + dt.timedelta(days=1)) == "계열사 씨 주식회사"
    with pytest.raises(OpsError, match="법인 등록"):
        inst.add(conn, "BIZ", "x", "OWN", DAY)


# ---------- roles, identifiers, issuers ----------

def test_roles_switch_on_and_off_by_date(conn):
    f = inst.add(conn, "FIN", "한국투자증권 계열 운용사", "ASSET_MANAGER", DAY)
    inst.set_role(conn, f, "ISSUER", True, DAY, "채권 발행")
    assert inst.roles_on(conn, f, DAY) == {"ASSET_MANAGER", "ISSUER"}
    inst.set_role(conn, f, "ISSUER", False, DAY + dt.timedelta(days=3), "상환")
    assert inst.roles_on(conn, f, DAY + dt.timedelta(days=3)) == {"ASSET_MANAGER"}
    with pytest.raises(OpsError, match="이미 꺼져"):
        inst.set_role(conn, f, "ISSUER", False, DAY + dt.timedelta(days=4), "x")


def test_an_identifier_belongs_to_one_institution_and_has_its_shape(conn):
    a = inst.add(conn, "FIN", "신한은행", "BANK", DAY, ids={"BANK_CODE": "088"})
    b = inst.add(conn, "FIN", "다른 은행", "BANK", DAY)
    with pytest.raises(OpsError, match=f"기관 {a}의 것"):
        inst.add_id(conn, b, "BANK_CODE", "088", DAY, "잘못")
    with pytest.raises(OpsError, match="법인등록번호 모양"):
        inst.add_id(conn, b, "CRNO", "12345", DAY, "x")
    inst.add_id(conn, b, "CRNO", "110111-0012809", DAY, "등기부")
    assert inst.ids_on(conn, b, DAY)["CRNO"] == "1101110012809"
    assert inst.find_by_id(conn, "BANK_CODE", "088") == a


def test_a_stock_points_at_an_issuer_and_an_etf_at_an_asset_manager(conn):
    mgr = inst.add(conn, "FIN", "삼성자산운용", "ASSET_MANAGER", DAY)
    with pytest.raises(OpsError, match="주식이라 발행사"):
        inst.link_issuer(conn, "005930", mgr, DAY, "x")
    inst.link_issuer(conn, "069500", mgr, DAY, "운용사")
    assert inst.issuer_on(conn, "069500", DAY) == mgr
    with pytest.raises(OpsError, match="이미 기관"):
        inst.link_issuer(conn, "069500", mgr, DAY, "x")


# ---------- DART ----------

def kept(source, parts, day=DAY):
    return inst.Kept(source, day, dt.datetime(2026, 11, 30, 9), inst._sha_of(parts), parts)


def test_dart_creates_the_issuers_of_registered_stocks_and_leaves_etfs_to_a_person(conn):
    data = dart_zip(("00126380", "삼성전자", "005930"), ("00164779", "SK하이닉스", "000660"),
                    ("00999999", "비상장 회사", " "))
    load_id, items = inst.stage(conn, kept("DART", [data]), DAY)
    kinds = [(i.kind, i.subject) for i in items]
    assert ("NEW", "SK하이닉스") in kinds and ("NEW", "삼성전자") in kinds
    assert ("UNMATCHED", "KODEX 200 (069500)") in kinds and ("UNMATCHED", "목록에 없는 종목 (999990)") in kinds
    assert inst.issuer_on(conn, "005930", DAY) is None          # staging writes nothing but the load
    assert inst.open_load(conn, "DART") == load_id
    with pytest.raises(OpsError, match="차이 확인 중"):
        inst.stage(conn, kept("DART", [data]), DAY)

    assert inst.apply(conn, load_id, DAY) == {"new": 2, "change": 0}
    samsung = inst.issuer_on(conn, "005930", DAY)
    assert samsung.startswith("B") and inst.ids_on(conn, samsung, DAY) == {"DART": "00126380"}
    assert inst.roles_on(conn, samsung, DAY) == {"ISSUER"}
    src = conn.execute("select source, load_id from institution_ids where inst_id = %s", (samsung,)).fetchone()
    assert src == ("DART", load_id)
    with pytest.raises(OpsError, match="이미 끝났어요"):
        inst.apply(conn, load_id, DAY)

    # The next file: same numbers, a new name. Only the name is a difference; ETF and the unknown stay unmatched.
    data2 = dart_zip(("00126380", "삼성전자 주식회사", "005930"), ("00164779", "SK하이닉스(주)", "000660"))
    _, items2 = inst.stage(conn, kept("DART", [data2], DAY + dt.timedelta(days=1)), DAY)
    assert [i.kind for i in items2 if i.kind != "UNMATCHED"] == []   # 삼성전자 주식회사 = 삼성전자


def test_dart_adds_its_number_to_an_issuer_linked_by_hand(conn):
    b = inst.add(conn, "BIZ", "삼성전자㈜", "ISSUER", DAY)
    inst.link_issuer(conn, "005930", b, DAY, "수기")
    load_id, items = inst.stage(conn, kept("DART", [dart_zip(("00126380", "삼성전자", "005930"))]), DAY)
    mine = [i for i in items if i.inst_id == b]
    assert [(i.kind, i.field, i.after) for i in mine] == [("CHANGE", "DART 고유번호", "00126380")]
    inst.apply(conn, load_id, DAY)
    assert inst.ids_on(conn, b, DAY)["DART"] == "00126380"


def test_a_discarded_load_writes_nothing(conn):
    load_id, _ = inst.stage(conn, kept("DART", [dart_zip(("00126380", "삼성전자", "005930"))]), DAY)
    inst.discard(conn, load_id, "다시 받을래요")
    assert inst.issuer_on(conn, "005930", DAY) is None
    assert conn.execute("select status, reason from institution_loads_v where load_id = %s",
                        (load_id,)).fetchone() == ("DISCARDED", "다시 받을래요")


# ---------- FSC ----------

def test_fsc_fills_the_numbers_of_the_financial_companies_we_registered(conn):
    bank = inst.add(conn, "FIN", "신한은행", "BANK", DAY)
    page = fsc_page(("한국투자증권 주식회사", "1101111234567", "1168112345", "00123456", "243"),
                    ("주식회사 신한은행", "1101110012809", "2028100150", "00000001", "088"),
                    ("어떤 저축은행", "1101119999999", None, None, None))
    load_id, items = inst.stage(conn, kept("FSC", [page]), DAY)
    got = {(i.inst_id, i.field, i.after) for i in items}
    assert ("F00001", "법인등록번호", "1101111234567") in got and ("F00001", "금융공동망 기관코드", "243") in got
    assert (bank, "금융공동망 기관코드", "088") in got
    assert not any(i.kind == "NEW" for i in items)           # FSC never registers anyone by itself
    inst.apply(conn, load_id, DAY)
    assert inst.ids_on(conn, "F00001", DAY) == {"BROKER_CODE": "KIS", "CRNO": "1101111234567", "BZNO": "1168112345",
                                                "FSS": "00123456", "BANK_CODE": "243"}
    assert inst.name_on(conn, "F00001", DAY) == "한국투자증권"   # 주식회사 is not a new name


# ---------- fetch keeps the files as received; the key never shows ----------

def test_fetch_keeps_the_pages_and_a_changed_file_is_refused(tmp_path):
    pages = [fsc_page(("가 은행", "1101110000001", None, None, "001"), total=2),
             fsc_page(("나 은행", "1101110000002", None, None, "002"), total=2)]
    asked = []

    def download(url):
        asked.append(url)
        return pages[len(asked) - 1]
    r = inst.fetch("FSC", tmp_path, DAY, dt.datetime(2026, 11, 30, 9), "SECRET/KEY", download)
    assert r.rows == 2 and len(asked) == 2 and "pageNo=2" in asked[1]
    assert "SECRET" not in (r.folder / "manifest.json").read_text(encoding="utf-8")
    assert inst.read_kept(tmp_path, "FSC").parts == pages
    (r.folder / "page-001.json").write_bytes(b"{}")
    with pytest.raises(inst.LoadError, match="바뀌었어요"):
        inst.read_kept(tmp_path, "FSC")


def test_a_failed_download_does_not_show_the_key(tmp_path):
    def download(url):
        raise OSError(f"HTTP Error 500 for {url}")
    with pytest.raises(inst.LoadError) as e:
        inst.fetch("DART", tmp_path, DAY, dt.datetime(2026, 11, 30, 9), "SECRET", download)
    assert "SECRET" not in str(e.value) and "***" in str(e.value)


def test_the_commands_end_to_end(conn, tmp_path, capsys):
    env = {"MINISTP_DATABASE_URL": URL, "MINISTP_INSTITUTION_DIR": str(tmp_path), "MINISTP_DART_KEY": "k"}
    data = dart_zip(("00126380", "삼성전자", "005930"))
    now = lambda: dt.datetime(2026, 11, 30, 9)      # noqa: E731
    assert cli._run(["inst", "fetch", "dart"], environ=env, now=now, inst_download=lambda url: data) == 0
    assert cli._run(["inst", "stage", "dart"], environ=env, now=now) == 0
    out = capsys.readouterr().out
    assert "적재 1번" in out and "신규 1" in out
    assert cli._run(["inst", "apply", "1"], environ=env, now=now) == 0
    assert cli._run(["inst", "add", "B", "한국기업평가", "--role", "RATING"], environ=env, now=now) == 0
    assert cli._run(["inst", "list", "--role", "RATING"], environ=env, now=now) == 0
    assert "한국기업평가" in capsys.readouterr().out
    assert cli._run(["inst", "role", "B00003", "NOPE", "on", "x"], environ=env, now=now) == 1
    refused = conn.execute("select action, outcome from audit_log order by id desc limit 1").fetchone()
    assert refused == ("INST_ROLE", "REFUSED")
