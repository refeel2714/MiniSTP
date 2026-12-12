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


def dart_company(corp, ksic, cls="Y", status="000") -> bytes:
    return json.dumps({"status": status, "message": "정상", "corp_code": corp, "corp_cls": cls,
                       "induty_code": ksic}).encode("utf-8")


def fsc_page(*rows, total=None) -> bytes:
    items = [{"fncoNm": n, "crno": c, "bzno": b, "fssCorpUnqNo": f, "mntrFcnFncoCd": k} for n, c, b, f, k in rows]
    return json.dumps({"response": {"header": {"resultCode": "00", "resultMsg": "NORMAL SERVICE."},
                                    "body": {"items": {"item": items}, "totalCount": total or len(items)}}},
                      ensure_ascii=False).encode("utf-8")


# ---------- what 0023 / a new database starts with ----------

def test_a_new_database_has_our_company_and_the_broker_as_institutions(conn):
    # our company comes in on the day its row was made (a new test database: today), not on DAY
    rows = {r.inst_id: r for r in inst.list_all(conn, max(DAY, dt.date.today()))}
    assert rows["BZ00001"].name == "기본 법인" and rows["BZ00001"].roles == ("OWN",)
    assert rows["FS00001"].name == "한국투자증권" and rows["FS00001"].roles == ("BROKER",)
    assert (rows["FS00001"].inst_type, rows["FS00001"].inst_class) == ("FIN", "FS")
    assert inst.ids_on(conn, "FS00001", DAY) == {"BROKER_CODE": "KIS"}
    assert inst.company_institution(conn, "C0001") == "BZ00001"


# ---------- ids by 기관 구분 + 상세 분류 (11/30 사용자) ----------

def test_the_id_is_the_two_letters_of_its_class_and_a_number_counted_within_them(conn):
    assert inst.add(conn, "FIN", "FB", "신한은행", "BANK", DAY) == "FB00001"
    assert inst.add(conn, "FIN", "FS", "다른 증권사", "BROKER", DAY) == "FS00002"     # FS00001 is the seed broker
    assert inst.add(conn, "B", "BK", "KIS자산평가", "VALUATION", DAY) == "BK00001"     # 금융 및 보험업
    assert inst.add(conn, "BIZ", "BZ", "업종 모름", "COUNTERPARTY", DAY) == "BZ00002"  # BZ00001 is our company
    assert inst.add(conn, "PUB", "PD", "한국예탁결제원", "COUNTERPARTY", DAY) == "PD00001"
    assert inst.add(conn, "X", "XF", "Foreign Broker", "BROKER", DAY) == "XF00001"
    assert inst.add(conn, "FIN", "fa", "삼성자산운용", "ASSET_MANAGER", DAY) == "FA00001"
    assert inst.add(conn, "FIN", "FB", "국민은행", "BANK", DAY) == "FB00002"


def test_a_registration_needs_both_and_they_must_agree(conn):
    with pytest.raises(OpsError, match="상세 분류 BC\\(제조업\\)는 일반기업 분류예요"):
        inst.add(conn, "FIN", "BC", "x", "VALUATION", DAY)
    with pytest.raises(OpsError, match="없는 상세 분류예요: BV"):          # 평가사 is a role and an industry, not a class
        inst.add(conn, "BIZ", "BV", "x", "VALUATION", DAY)
    with pytest.raises(OpsError, match="없는 상세 분류예요: \\(빈 값\\).*FS 증권사"):
        inst.add(conn, "FIN", "", "x", "BROKER", DAY)
    with pytest.raises(OpsError, match="없는 기관 구분"):
        inst.add(conn, "", "FS", "x", "BROKER", DAY)


def test_the_database_holds_the_id_to_the_class_and_the_class_to_the_kind(conn):
    for row in (("FB00009", "FIN", "FS"), ("BC00009", "FIN", "BC"), ("F00009", "FIN", "FS")):
        with pytest.raises(psycopg.errors.CheckViolation):
            with conn.transaction():
                conn.execute("insert into institutions (inst_id, inst_type, inst_class) values (%s, %s, %s)", row)


def test_nothing_is_changed_or_deleted(conn):
    for sql in ("update institution_profiles set name = 'x'", "delete from institution_roles",
                "update institutions set inst_type = 'PUB'", "delete from company_institutions"):
        with pytest.raises(psycopg.Error):
            conn.execute(sql)


def test_a_company_of_ours_is_registered_with_its_institution_and_its_name_follows(conn):
    add_company(conn, "C0002", "계열사 B", legal_name="계열사 비 주식회사", effective_from=DAY)
    new = inst.company_institution(conn, "C0002")
    assert new == "BZ00002" and inst.name_on(conn, new, DAY) == "계열사 비 주식회사"
    assert inst.roles_on(conn, new, DAY) == {"OWN"}
    set_profile(conn, "C0002", DAY + dt.timedelta(days=1), "상호 변경", legal_name="계열사 씨 주식회사")
    assert inst.name_on(conn, new, DAY) == "계열사 비 주식회사"
    assert inst.name_on(conn, new, DAY + dt.timedelta(days=1)) == "계열사 씨 주식회사"
    with pytest.raises(OpsError, match="법인 등록"):
        inst.add(conn, "BIZ", "BZ", "x", "OWN", DAY)


# ---------- roles, identifiers, issuers ----------

def test_roles_switch_on_and_off_by_date(conn):
    f = inst.add(conn, "FIN", "FA", "한국투자증권 계열 운용사", "ASSET_MANAGER", DAY)
    inst.set_role(conn, f, "ISSUER", True, DAY, "채권 발행")
    assert inst.roles_on(conn, f, DAY) == {"ASSET_MANAGER", "ISSUER"}
    inst.set_role(conn, f, "ISSUER", False, DAY + dt.timedelta(days=3), "상환")
    assert inst.roles_on(conn, f, DAY + dt.timedelta(days=3)) == {"ASSET_MANAGER"}
    with pytest.raises(OpsError, match="이미 꺼져"):
        inst.set_role(conn, f, "ISSUER", False, DAY + dt.timedelta(days=4), "x")


def test_an_identifier_belongs_to_one_institution_and_has_its_shape(conn):
    a = inst.add(conn, "FIN", "FB", "신한은행", "BANK", DAY, ids={"BANK_CODE": "088"})
    b = inst.add(conn, "FIN", "FB", "다른 은행", "BANK", DAY)
    with pytest.raises(OpsError, match=f"기관 {a}의 것"):
        inst.add_id(conn, b, "BANK_CODE", "088", DAY, "잘못")
    with pytest.raises(OpsError, match="법인등록번호 모양"):
        inst.add_id(conn, b, "CRNO", "12345", DAY, "x")
    inst.add_id(conn, b, "CRNO", "110111-0012809", DAY, "등기부")
    assert inst.ids_on(conn, b, DAY)["CRNO"] == "1101110012809"
    assert inst.find_by_id(conn, "BANK_CODE", "088") == a


def test_a_stock_points_at_an_issuer_and_an_etf_at_an_asset_manager(conn):
    mgr = inst.add(conn, "FIN", "FA", "삼성자산운용", "ASSET_MANAGER", DAY)
    with pytest.raises(OpsError, match="주식이라 발행사"):
        inst.link_issuer(conn, "005930", mgr, DAY, "x")
    inst.link_issuer(conn, "069500", mgr, DAY, "운용사")
    assert inst.issuer_on(conn, "069500", DAY) == mgr
    with pytest.raises(OpsError, match="이미 기관"):
        inst.link_issuer(conn, "069500", mgr, DAY, "x")


# ---------- 상장 이력: 시장·거래코드·이벤트 ----------

def test_a_listing_is_a_history_of_events_and_a_code_belongs_to_one_institution(conn):
    a = inst.add(conn, "BIZ", "BC", "삼성전자㈜", "ISSUER", DAY)
    b = inst.add(conn, "BIZ", "BC", "다른 회사", "ISSUER", DAY)
    assert inst.set_listing(conn, a, "kospi", "005930", DAY, "상장") == "LISTED"
    with pytest.raises(OpsError, match="이미 유가증권시장 005930"):
        inst.set_listing(conn, a, "KOSPI", "005930", DAY, "x")
    with pytest.raises(OpsError, match=f"기관 {a}의 것"):
        inst.set_listing(conn, b, "KOSPI", "005930", DAY, "잘못")
    with pytest.raises(OpsError, match="6자리"):
        inst.set_listing(conn, b, "KOSDAQ", "12345", DAY, "x")
    with pytest.raises(OpsError, match="없는 상장 시장"):
        inst.set_listing(conn, b, "NYSE", "123456", DAY, "x")
    inst.set_listing(conn, a, None, None, DAY + dt.timedelta(days=5), "상장 폐지")
    assert inst.listing_on(conn, a, DAY) == ("KOSPI", "005930")
    assert inst.listing_on(conn, a, DAY + dt.timedelta(days=5)) is None
    inst.set_listing(conn, b, "KOSPI", "005930", DAY + dt.timedelta(days=6), "코드 재사용")   # a delisted code is free
    events = conn.execute("select event from institution_listings where inst_id = %s order by id", (a,)).fetchall()
    assert [e for (e,) in events] == ["LISTED", "DELISTED"]
    with pytest.raises(psycopg.Error):
        conn.execute("update institution_listings set stock_code = '000000'")


def test_a_financial_company_lists_too_and_moves_from_konex(conn):
    from ministp import queries
    f = inst.add(conn, "FIN", "FS", "코넥스 증권", "COUNTERPARTY", DAY)
    assert inst.set_listing(conn, f, "KONEX", "123450", DAY, "코넥스 상장") == "LISTED"
    assert inst.set_listing(conn, f, "KOSDAQ", "123450", DAY + dt.timedelta(days=30), "이전 상장") == "TRANSFER"
    assert inst.listing_on(conn, f, DAY) == ("KONEX", "123450")
    assert inst.listing_on(conn, f, DAY + dt.timedelta(days=30)) == ("KOSDAQ", "123450")
    hist = [(r["item"], r["value"]) for r in queries.institution_history(conn, f).records() if r["kind"] == "LISTING"]
    assert hist == [("시장 이전·코드 변경", "코스닥시장 123450"), ("상장", "코넥스시장 123450")]


def test_the_list_joins_the_instrument_by_its_code(conn):
    from ministp import queries
    a = inst.add(conn, "BIZ", "BC", "삼성전자㈜", "ISSUER", DAY)
    unlisted = inst.add(conn, "BIZ", "BK", "KIS자산평가", "VALUATION", DAY)
    inst.set_listing(conn, a, "KOSPI", "005930", DAY, "상장")
    rows = {r["inst_id"]: r for r in queries.institution_list(conn).records()}
    row = rows[a]
    assert (row["inst_class"], row["listing_state"], row["market"], row["stock_code"], row["symbols"]) == (
        "BC", "상장", "KOSPI", "005930", 1)
    assert (rows[unlisted]["listing_state"], rows[unlisted]["market"]) == ("비상장", None)
    links = queries.institution_links(conn, a).records()
    assert [(r["link"], r["target"], r["opens"]) for r in links] == [("종목 (거래코드)", "005930", "STP-7100")]


# ---------- 업종 ----------

def test_the_ksic_section_of_a_code(conn):
    assert [inst.section_of(c) for c in ("26410", "264", "C26410", "64", "66199", "01", "99", "x", None)] == [
        "C", "C", "C", "K", "K", "A", None, None, None]
    assert (inst.class_for_industry("264"), inst.class_for_industry(None), inst.class_for_industry("99")) == (
        "BC", "BZ", "BZ")
    assert inst.CLASSES["BJ"] == "정보통신업" and "BT" not in inst.CLASSES and "BU" not in inst.CLASSES


def test_an_industry_is_a_history_of_ksic_code_and_name(conn):
    from ministp import queries
    a = inst.add(conn, "BIZ", "BK", "KIS자산평가", "VALUATION", DAY)
    inst.set_industry(conn, a, "66199", "그 외 기타 금융 지원 서비스업", DAY, "등기", business_type="서비스")
    assert inst.industry_on(conn, a, DAY) == ("66199", "그 외 기타 금융 지원 서비스업", "서비스")
    with pytest.raises(OpsError, match="이미"):
        inst.set_industry(conn, a, "66199", "그 외 기타 금융 지원 서비스업", DAY, "x", business_type="서비스")
    with pytest.raises(OpsError, match="KSIC"):
        inst.set_industry(conn, a, "6", "x", DAY, "x")
    with pytest.raises(OpsError, match="대분류를 찾지"):
        inst.set_industry(conn, a, "99000", "x", DAY, "x")
    inst.set_industry(conn, a, "K66199", "그 외 기타 금융 지원 서비스업", DAY + dt.timedelta(days=1), "대분류 붙임")
    assert inst.industry_on(conn, a, DAY + dt.timedelta(days=1))[0] == "K66199"
    row = next(r for r in queries.institution_list(conn).records() if r["inst_id"] == a)
    assert row["industry_name"] == "그 외 기타 금융 지원 서비스업"
    with pytest.raises(psycopg.Error):
        conn.execute("delete from institution_industries")


# ---------- 로고 ----------

def test_a_logo_is_a_file_on_the_pc_and_an_instrument_shows_its_issuers(conn, tmp_path):
    a = inst.add(conn, "BIZ", "BC", "삼성전자㈜", "ISSUER", DAY)
    inst.set_listing(conn, a, "KOSPI", "005930", DAY, "상장")
    src = tmp_path / "s.svg"
    src.write_text("<svg xmlns='http://www.w3.org/2000/svg'/>", encoding="utf-8")
    root = tmp_path / "logos"
    assert inst.logo_map(conn, root, DAY) == {"inst": [], "symbol": {}}
    assert inst.set_logo(conn, root, a, src) == root / f"{a}.svg"
    assert inst.logo_map(conn, root, DAY) == {"inst": [a], "symbol": {"005930": a}}
    (tmp_path / "x.gif").write_bytes(b"GIF")
    with pytest.raises(OpsError, match="로고는"):
        inst.set_logo(conn, root, a, tmp_path / "x.gif")
    assert inst.logo_file(root, "../etc") is None


# ---------- DART ----------

def kept(source, parts, day=DAY):
    return inst.Kept(source, day, dt.datetime(2026, 11, 30, 9), inst._sha_of(parts), parts)


def test_dart_creates_the_issuers_of_registered_stocks_and_leaves_etfs_to_a_person(conn):
    data = dart_zip(("00126380", "삼성전자", "005930"), ("00164779", "SK하이닉스", "000660"),
                    ("00999999", "비상장 회사", " "))
    load_id, items = inst.stage(conn, kept("DART", [data, dart_company("00126380", "264")]), DAY)
    kinds = [(i.kind, i.subject) for i in items]
    assert ("NEW", "SK하이닉스") in kinds and ("NEW", "삼성전자") in kinds
    assert ("UNMATCHED", "KODEX 200 (069500)") in kinds and ("UNMATCHED", "목록에 없는 종목 (999990)") in kinds
    assert inst.issuer_on(conn, "005930", DAY) is None          # staging writes nothing but the load
    assert inst.open_load(conn, "DART") == load_id
    with pytest.raises(OpsError, match="차이 확인 중"):
        inst.stage(conn, kept("DART", [data]), DAY)

    assert inst.apply(conn, load_id, DAY) == {"new": 2, "change": 0}
    samsung = inst.issuer_on(conn, "005930", DAY)
    assert samsung == "BC00001" and inst.ids_on(conn, samsung, DAY) == {"DART": "00126380"}   # 제조업 (KSIC 264)
    assert inst.issuer_on(conn, "000660", DAY) == "BZ00002"      # no 기업개황 kept for it: 업종 미분류
    assert inst.listing_on(conn, samsung, DAY) == ("KOSPI", "005930")
    assert inst.industry_on(conn, samsung, DAY) == ("264", None, None)
    assert inst.find_by_stock_code(conn, "005930") == samsung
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
    b = inst.add(conn, "BIZ", "BC", "삼성전자㈜", "ISSUER", DAY)
    inst.link_issuer(conn, "005930", b, DAY, "수기")
    inst.set_industry(conn, b, "C26410", "반도체 제조업", DAY, "수기")
    load_id, items = inst.stage(conn, kept("DART", [dart_zip(("00126380", "삼성전자", "005930")),
                                                    dart_company("00126380", "264")]), DAY)
    mine = [i for i in items if i.inst_id == b]
    assert [(i.kind, i.field, i.after) for i in mine] == [("CHANGE", "DART 고유번호", "00126380"),
                                                          ("CHANGE", "상장 정보", "유가증권시장 005930")]  # 264 ~ C26410
    inst.apply(conn, load_id, DAY)
    assert inst.ids_on(conn, b, DAY)["DART"] == "00126380"
    assert inst.listing_on(conn, b, DAY) == ("KOSPI", "005930")

    # 기업개황 says it moved to 코스닥 and changed 업종: a transfer and an industry row, the name kept.
    _, items = inst.stage(conn, kept("DART", [dart_zip(("00126380", "삼성전자", "005930")),
                                              dart_company("00126380", "582", cls="K")], DAY + dt.timedelta(days=1)),
                          DAY)
    mine = [(i.field, i.before, i.after, i.note) for i in items if i.inst_id == b]
    assert mine == [("상장 정보", "유가증권시장 005930", "코스닥시장 005930", "시장 이전·코드 변경"),
                    ("업종", "C26410", "582", "업종 이력 추가 (DART 기업개황)")]


def test_dart_leaves_a_financial_company_to_a_person(conn):
    _, items = inst.stage(conn, kept("DART", [dart_zip(("00126380", "삼성전자", "005930")),
                                              dart_company("00126380", "64992", cls="Y")]), DAY)
    mine = [i for i in items if i.subject.endswith("(005930)")]
    assert [(i.kind, i.after) for i in mine] == [("UNMATCHED", "00126380")] and "금융회사(F)" in mine[0].note
    assert inst.parse_dart_company(dart_company("00000000", "", status="013")) is None
    with pytest.raises(inst.LoadError, match="020"):
        inst.parse_dart_company(dart_company("00126380", "264", status="020"))


def test_a_discarded_load_writes_nothing(conn):
    load_id, _ = inst.stage(conn, kept("DART", [dart_zip(("00126380", "삼성전자", "005930"))]), DAY)
    inst.discard(conn, load_id, "다시 받을래요")
    assert inst.issuer_on(conn, "005930", DAY) is None
    assert conn.execute("select status, reason from institution_loads_v where load_id = %s",
                        (load_id,)).fetchone() == ("DISCARDED", "다시 받을래요")


# ---------- FSC ----------

def test_fsc_fills_the_numbers_of_the_financial_companies_we_registered(conn):
    bank = inst.add(conn, "FIN", "FB", "신한은행", "BANK", DAY)
    page = fsc_page(("한국투자증권 주식회사", "1101111234567", "1168112345", "00123456", "243"),
                    ("주식회사 신한은행", "1101110012809", "2028100150", "00000001", "088"),
                    ("어떤 저축은행", "1101119999999", None, None, None))
    load_id, items = inst.stage(conn, kept("FSC", [page]), DAY)
    got = {(i.inst_id, i.field, i.after) for i in items}
    assert ("FS00001", "법인등록번호", "1101111234567") in got and ("FS00001", "금융공동망 기관코드", "243") in got
    assert (bank, "금융공동망 기관코드", "088") in got
    assert not any(i.kind == "NEW" for i in items)           # FSC never registers anyone by itself
    inst.apply(conn, load_id, DAY)
    assert inst.ids_on(conn, "FS00001", DAY) == {"BROKER_CODE": "KIS", "CRNO": "1101111234567", "BZNO": "1168112345",
                                                "FSS": "00123456", "BANK_CODE": "243"}
    assert inst.name_on(conn, "FS00001", DAY) == "한국투자증권"   # 주식회사 is not a new name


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


def test_dart_fetch_keeps_the_company_files_of_our_stocks_only(tmp_path):
    asked = []

    def download(url):
        asked.append(url)
        return (dart_zip(("00126380", "삼성전자", "005930"), ("00164779", "SK하이닉스", "000660"))
                if "corpCode" in url else dart_company(url[-8:], "264"))
    r = inst.fetch("DART", tmp_path, DAY, dt.datetime(2026, 11, 30, 9), "K", download, stock_codes=("005930", "999990"))
    assert len(asked) == 2 and asked[1].endswith("corp_code=00126380")
    assert sorted(p.name for p in r.folder.iterdir()) == ["company-00126380.json", "corpCode.zip", "manifest.json"]
    assert len(inst.read_kept(tmp_path, "DART").parts) == 2


def test_a_failed_download_does_not_show_the_key(tmp_path):
    def download(url):
        raise OSError(f"HTTP Error 500 for {url}")
    with pytest.raises(inst.LoadError) as e:
        inst.fetch("DART", tmp_path, DAY, dt.datetime(2026, 11, 30, 9), "SECRET", download)
    assert "SECRET" not in str(e.value) and "***" in str(e.value)


def test_the_commands_end_to_end(conn, tmp_path, capsys):
    env = {"MINISTP_DATABASE_URL": URL, "MINISTP_INSTITUTION_DIR": str(tmp_path), "MINISTP_DART_KEY": "k"}
    data, company = dart_zip(("00126380", "삼성전자", "005930")), dart_company("00126380", "264")
    now = lambda: dt.datetime(2026, 11, 30, 9)      # noqa: E731
    assert cli._run(["inst", "fetch", "dart"], environ=env, now=now,
                    inst_download=lambda url: data if "corpCode" in url else company) == 0
    assert cli._run(["inst", "stage", "dart"], environ=env, now=now) == 0
    out = capsys.readouterr().out
    assert "적재 1번" in out and "신규 1" in out
    assert cli._run(["inst", "apply", "1"], environ=env, now=now) == 0
    assert inst.issuer_on(conn, "005930", DAY) == "BC00001"
    assert cli._run(["inst", "add", "B", "BK", "한국기업평가", "--role", "RATING"], environ=env, now=now) == 0
    assert "BK00001" in capsys.readouterr().out
    assert cli._run(["inst", "industry", "BK00001", "66199", "그 외 기타 금융 지원 서비스업", "--type", "서비스",
                     "--reason", "등기"], environ=env, now=now) == 0
    assert cli._run(["inst", "add", "B", "FS", "틀린 분류", "--role", "BROKER"], environ=env, now=now) == 1
    assert cli._run(["inst", "listing", "BK00001", "KOSDAQ", "034950", "--reason", "상장"], environ=env, now=now) == 0
    assert cli._run(["inst", "show", "BK00001"], environ=env, now=now) == 0
    out = capsys.readouterr().out
    assert "상장  2026-11-30 상장 코스닥시장 034950" in out
    assert "업종  2026-11-30 66199 그 외 기타 금융 지원 서비스업 [K 금융 및 보험업] (업태 서비스)" in out
    assert cli._run(["inst", "list", "--role", "RATING"], environ=env, now=now) == 0
    assert "한국기업평가" in capsys.readouterr().out
    assert cli._run(["inst", "role", "BK00001", "NOPE", "on", "x"], environ=env, now=now) == 1
    refused = conn.execute("select action, outcome from audit_log order by id desc limit 1").fetchone()
    assert refused == ("INST_ROLE", "REFUSED")


# ---------- 로고 한 번에 받기 (Logo.dev) ----------

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"0" * 40


class FakeLogoDev:
    """Logo.dev's brand logo API and its signed download URLs: `known` maps a query value to an etag."""

    def __init__(self, known):
        self.known, self.asked, self.downloads = dict(known), [], 0

    def __call__(self, url, headers):
        from urllib.parse import parse_qsl, urlsplit
        parts = urlsplit(url)
        q = dict(parse_qsl(parts.query))
        if parts.netloc == "api.logo.dev":
            assert headers["Authorization"] == "Bearer sk_test"
            value = q.get("domain") or q.get("ticker") or q.get("name")
            self.asked.append(value)
            if value not in self.known:
                return 404, {}, b'{"data": {"status": "not_found"}}'
            return 200, {}, json.dumps({"data": {"url": f"https://files.example/{value}.svg?sig=1",
                                                 "etag": self.known[value]}}).encode()
        assert (q["sig"], q["format"], q["size"]) == ("1", "png", "128")
        self.downloads += 1
        return 200, {}, PNG_BYTES


def test_logos_come_by_ticker_then_name_into_the_institution_or_the_code(conn, tmp_path):
    from ministp import logos
    samsung = inst.add(conn, "BIZ", "BC", "삼성전자㈜", "ISSUER", DAY)
    inst.set_listing(conn, samsung, "KOSPI", "005930", DAY, "상장")
    am = inst.add(conn, "FIN", "FA", "삼성자산운용", "ASSET_MANAGER", DAY)
    inst.link_issuer(conn, "069500", am, DAY, "운용사")
    root = tmp_path / "logos"
    api = FakeLogoDev({"005930.KS": "e1", "삼성자산운용": "e2", "000660.KS": "e3"})
    out = logos.fetch(conn, root, DAY, "sk_test", http=api, wait=lambda s: None)
    state = {o.target.key: (o.state, o.query) for o in out}
    assert state == {samsung: ("GOT", "ticker=005930.KS"), am: ("GOT", "name=삼성자산운용"),
                     "000660": ("GOT", "ticker=000660.KS"), "999990": ("MISS", "")}
    assert (root / f"{samsung}.png").read_bytes() == PNG_BYTES
    assert (root / "symbols" / "000660.png").is_file()
    # 화면: 기관 로고는 발행사·상장으로, 기관 없는 종목은 종목코드 그림으로
    assert inst.logo_map(conn, root, DAY) == {"inst": [samsung, am],
                                              "symbol": {"000660": "000660", "005930": samsung, "069500": am}}
    assert inst.any_logo_file(root, "000660") == root / "symbols" / "000660.png"
    # 다시 돌리면 받아 둔 곳은 묻지 않아요 (크레딧), 못 찾은 곳만 다시
    api.asked.clear()
    again = {o.target.key: o.state for o in logos.fetch(conn, root, DAY, "sk_test", http=api, wait=lambda s: None)}
    assert again[samsung] == "KEPT" and api.asked == ["999990.KQ"]
    # --refresh: 그림이 같으면(etag) 받지 않고, 사람이 넣은 그림은 바꾸지 않아요
    src = tmp_path / "hand.svg"
    src.write_text("<svg xmlns='http://www.w3.org/2000/svg'/>", encoding="utf-8")
    (root / "symbols" / "000660.png").unlink()
    hand = inst.add(conn, "BIZ", "BC", "SK하이닉스㈜", "ISSUER", DAY)
    inst.set_listing(conn, hand, "KOSPI", "000660", DAY, "상장")
    inst.set_logo(conn, root, hand, src)
    n = api.downloads
    again = {o.target.key: o.state for o in logos.fetch(conn, root, DAY, "sk_test", refresh=True, http=api,
                                                         wait=lambda s: None)}
    assert again[samsung] == "KEPT" and again[hand] == "SKIP" and api.downloads == n
    assert (root / f"{hand}.svg").is_file()


def test_logos_need_the_secret_key_and_say_when_it_is_wrong(conn, tmp_path):
    from ministp import logos
    with pytest.raises(OpsError, match="MINISTP_LOGO_DEV_KEY"):
        logos.fetch(conn, tmp_path, DAY, "")
    with pytest.raises(OpsError, match="비밀 키"):
        logos.fetch(conn, tmp_path, DAY, "pk_x", http=lambda u, h: (401, {}, b""), symbols=["005930"])
    with pytest.raises(OpsError, match="등록 종목이 아니에요"):
        logos.fetch(conn, tmp_path, DAY, "sk_test", http=lambda u, h: (404, {}, b""), symbols=["123456"])
    # 202 = 아직 색인 중: 기다렸다 다시 물어요
    answers = iter([(202, {"Retry-After": "30"}, b""), (404, {}, b"")])
    waited = []
    out = logos.fetch(conn, tmp_path, DAY, "sk_test", http=lambda u, h: next(answers), wait=waited.append,
                      symbols=["005930"])
    assert waited == [30.0] and out[0].state == "MISS"


def test_a_homepage_domain_is_asked_first_and_a_written_one_is_remembered(conn, tmp_path):
    from ministp import logos
    am = inst.add(conn, "FIN", "FA", "미래에셋자산운용", "ASSET_MANAGER", DAY)
    inst.link_issuer(conn, "069500", am, DAY, "운용사")
    root = tmp_path / "logos"
    api = FakeLogoDev({"samsung.com": "s1", "miraeasset.com": "m1", "005930.KS": "t1", "미래에셋자산운용": "wrong"})
    homes = {"005930": "https://www.samsung.com/sec/"}
    seen = []

    def homepage(t):
        seen.append(t.key)
        return logos.domain_of(homes.get(t.key, ""))
    out = {o.target.key: o.query for o in logos.fetch(conn, root, DAY, "sk_test", symbols=["005930", "069500"],
                                                       domains={am: "https://miraeasset.com"}, homepage=homepage,
                                                       http=api, wait=lambda s: None)}
    assert out == {"005930": "domain=samsung.com", am: "domain=miraeasset.com"}
    assert seen == ["005930"]                       # 적어 준 도메인이 있으면 DART를 묻지 않아요
    assert logos.read_meta(root)[logos.DOMAINS] == {am: "miraeasset.com"}
    # 다음에 돌릴 때도 기억한 도메인으로 (dry-run이 보여 주는 값도 같아요)
    t = next(t for t in logos.targets(conn, DAY, ["069500"]))
    assert t.queries()[-1] == ("name", "미래에셋자산운용")
    with pytest.raises(OpsError, match="도메인은"):
        logos.parse_domains(["FA00001=not a domain"])
    assert logos.parse_domains(["005930=www.Samsung.com/sec"]) == {"005930": "samsung.com"}


def _master(conn, *rows):
    """A 종목 마스터 load with (code, name, market, group, preferred, 전일 거래량) rows."""
    load = conn.execute("insert into master_loads (base_date, fetched_at, kospi_sha256, kosdaq_sha256, rows_total,"
                        " rows_new, rows_changed, rows_delisted) values (%s, now(), %s, %s, %s, 0, 0, 0)"
                        " returning load_id", (DAY, "a" * 64, "b" * 64, len(rows))).fetchone()[0]
    for code, name, market, group, pref, volume in rows:
        conn.execute("insert into instrument_master (symbol, valid_from, load_id, listed, isin, name, market, sec_group,"
                     " lot, par_value, listed_shares_k, preferred, spac, halted, liquidation, managed, warning)"
                     " values (%s, %s, %s, true, %s, %s, %s, %s, 1, 100, 1, %s, false, false, false, false, '')",
                     (code, DAY, load, f"KR7{code}00".ljust(12, "0")[:12], name, market, group, pref))
        conn.execute("insert into master_volumes (load_id, symbol, prev_volume) values (%s, %s, %s)", (load, code, volume))


def test_the_whole_master_comes_most_traded_first_by_company_and_etf_brand(conn, tmp_path):
    from ministp import logos
    _master(conn, ("005930", "삼성전자", "KOSPI", "ST", "0", 9), ("005935", "삼성전자우", "KOSPI", "ST", "1", 8),
            ("035720", "카카오", "KOSPI", "ST", "0", 5), ("012345", "작은회사", "KOSPI", "ST", "0", 50),
            ("247540", "에코프로비엠", "KOSDAQ", "ST", "0", 900),
            ("069500", "KODEX 200", "KOSPI", "EF", "0", 7), ("102110", "TIGER 200", "KOSPI", "EF", "0", 6),
            ("379800", "KODEX 미국S&P500", "KOSPI", "EF", "0", 3), ("999001", "ZETA 어느ETF", "KOSPI", "EF", "0", 1),
            ("580001", "어느 ETN", "KOSPI", "EN", "0", 1))
    ts = logos.targets(conn, DAY, master=True)
    keys = [t.key for t in ts]
    # 등록 종목 먼저(KODEX 200은 기관이 없어 브랜드로), 그다음 ETF 브랜드, 코스피 거래 많은 순, 코스닥
    assert keys == ["000660", "005930", "999990", "E-KODEX", "E-TIGER", "012345", "035720", "247540"]
    kodex = next(t for t in ts if t.key == "E-KODEX")
    assert [s for s, *_ in kodex.symbols] == ["069500", "379800"] and kodex.queries() == [("name", "삼성자산운용")]
    root = tmp_path / "logos"
    api = FakeLogoDev({"삼성자산운용": "k", "005930.KS": "s", "012345.KS": "x", "000660.KS": "h"})
    out = logos.fetch(conn, root, DAY, "sk_test", master=True, limit=4, http=api, wait=lambda s: None)
    assert [(o.target.key, o.state) for o in out] == [
        ("000660", "GOT"), ("005930", "GOT"), ("999990", "MISS"), ("E-KODEX", "GOT"),
        ("E-TIGER", "LATER"), ("012345", "LATER"), ("035720", "LATER"), ("247540", "LATER")]
    assert (root / "brands" / "KODEX.png").is_file()
    # 화면: 우선주는 보통주 그림, ETF는 브랜드 그림, 브랜드 표에 없는 ETF·ETN은 글자 배지
    m = inst.logo_map(conn, root, DAY)["symbol"]
    assert {k: m.get(k) for k in ("005935", "069500", "379800", "102110", "999001", "580001")} == {
        "005935": "005930", "069500": "E-KODEX", "379800": "E-KODEX", "102110": None, "999001": None, "580001": None}
    assert inst.any_logo_file(root, "E-KODEX") == root / "brands" / "KODEX.png"
    assert inst.any_logo_file(root, "E-../x") is None
    # 이어서: 받아 둔 곳은 건너뛰고 다음 곳부터
    out = logos.fetch(conn, root, DAY, "sk_test", master=True, limit=2, http=api, wait=lambda s: None)
    assert [o.target.key for o in out if o.state not in ("KEPT", "LATER")] == ["999990", "E-TIGER"]
