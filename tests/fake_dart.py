"""A stand-in for DART OpenAPI (corpCode.xml, list.json, company.json, fnlttSinglAcnt.json, stockTotqySttus.json) used by the R-117·R-118
tests: no network, no key."""
import io
import json
import urllib.parse
import zipfile

CORPS = {"005930": ("00126380", "삼성전자"), "000660": ("00164779", "SK하이닉스"), "035420": ("00266961", "NAVER")}

FILINGS = {
    "00126380": [
        {"rcept_dt": "20261020", "report_nm": "현금ㆍ현물배당결정", "rcept_no": "20261020800001", "flr_nm": "삼성전자", "rm": "유"},
        {"rcept_dt": "20261015", "report_nm": "[기재정정]분기보고서 (2026.09)", "rcept_no": "20261015000002",
         "flr_nm": "삼성전자", "rm": ""},
        {"rcept_dt": "20261012", "report_nm": "주식등의대량보유상황보고서(일반)", "rcept_no": "20261012000003",
         "flr_nm": "국민연금공단", "rm": ""},
    ],
    "00164779": [
        {"rcept_dt": "20261021", "report_nm": "주식분할결정", "rcept_no": "20261021800004", "flr_nm": "SK하이닉스", "rm": "유"},
    ],
}


COMPANIES = {
    "00126380": {"status": "000", "message": "정상", "corp_code": "00126380", "corp_name": "삼성전자(주)",
                 "corp_name_eng": "SAMSUNG ELECTRONICS CO,.LTD", "stock_code": "005930", "ceo_nm": "대표이사",
                 "corp_cls": "Y", "jurir_no": "1301110006246", "bizr_no": "1248100998", "adres": "경기도 수원시 영통구",
                 "hm_url": "www.samsung.com/sec", "induty_code": "264", "est_dt": "19690113", "acc_mt": "12"},
}


def _acnt(fs, name, this, last, before):
    return {"fs_div": fs, "account_nm": name, "thstrm_amount": this, "frmtrm_amount": last, "bfefrmtrm_amount": before}


# 2025 사업보고서 only: a today in 2026 reads it at once, a today in 2027 falls back to it
FINANCIALS = {
    ("00126380", "2025"): [
        _acnt("CFS", "매출액", "300,000,000,000,000", "250,000,000,000,000", "260,000,000,000,000"),
        _acnt("CFS", "영업이익", "30,000,000,000,000", "6,000,000,000,000", "40,000,000,000,000"),
        _acnt("CFS", "당기순이익(손실)", "34,000,000,000,000", "15,000,000,000,000", "55,000,000,000,000"),
        _acnt("CFS", "부채총계", "100,000,000,000,000", "90,000,000,000,000", "95,000,000,000,000"),
        _acnt("CFS", "자본총계", "400,000,000,000,000", "360,000,000,000,000", "350,000,000,000,000"),
        _acnt("OFS", "매출액", "1", "1", "1"),
    ],
}


# 주식의 총수 현황 (2025 사업보고서): 보통주·우선주·합계 행, 숫자는 쉼표 붙은 글자
SHARES = {
    ("00126380", "2025"): [
        {"se": "보통주", "istc_totqy": "5,919,637,922", "tesstk_co": "119,637,922", "distb_stock_co": "5,800,000,000"},
        {"se": "우선주", "istc_totqy": "815,974,664", "tesstk_co": "15,974,664", "distb_stock_co": "800,000,000"},
        {"se": "합계", "istc_totqy": "6,735,612,586", "tesstk_co": "135,612,586", "distb_stock_co": "6,600,000,000"},
    ],
}


def corp_zip(corps=CORPS) -> bytes:
    rows = "".join(f"<list><corp_code>{c}</corp_code><corp_name>{n}</corp_name><stock_code>{s}</stock_code>"
                   f"<modify_date>20260101</modify_date></list>" for s, (c, n) in corps.items())
    xml = f"<?xml version='1.0' encoding='UTF-8'?><result>{rows}<list><corp_code>99999999</corp_code>" \
          f"<corp_name>비상장</corp_name><stock_code> </stock_code></list></result>"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("CORPCODE.xml", xml.encode("utf-8"))
    return buf.getvalue()


class FakeDart:
    def __init__(self, filings=FILINGS, page_count=None, companies=COMPANIES, financials=FINANCIALS, shares=SHARES):
        self.filings, self.calls, self.page_count = filings, [], page_count
        self.companies, self.financials, self.shares = companies, financials, shares

    def __call__(self, url: str) -> bytes:
        self.calls.append(url)
        path, _, query = url.partition("?")
        q = dict(urllib.parse.parse_qsl(query))
        if path.endswith("corpCode.xml"):
            return corp_zip()
        none = json.dumps({"status": "013", "message": "조회된 데이타가 없습니다."}).encode()
        if path.endswith("company.json"):
            got = self.companies.get(q["corp_code"])
            return json.dumps(got, ensure_ascii=False).encode() if got else none
        if path.endswith("fnlttSinglAcnt.json"):
            got = self.financials.get((q["corp_code"], q["bsns_year"]))
            return json.dumps({"status": "000", "message": "정상", "list": got}, ensure_ascii=False).encode() \
                if got and q["reprt_code"] == "11011" else none
        if path.endswith("stockTotqySttus.json"):
            got = self.shares.get((q["corp_code"], q["bsns_year"]))
            return json.dumps({"status": "000", "message": "정상", "list": got}, ensure_ascii=False).encode() \
                if got and q["reprt_code"] == "11011" else none
        rows = [r for r in self.filings.get(q["corp_code"], []) if q["bgn_de"] <= r["rcept_dt"] <= q["end_de"]]
        if not rows:
            return json.dumps({"status": "013", "message": "조회된 데이타가 없습니다."}).encode()
        per = self.page_count or int(q["page_count"])
        page = int(q["page_no"])
        total = (len(rows) + per - 1) // per
        return json.dumps({"status": "000", "message": "정상", "page_no": page, "total_page": total,
                           "list": rows[(page - 1) * per: page * per]}, ensure_ascii=False).encode()


def filings_near(day, filings=FILINGS):
    """FILINGS moved so that 2026-10-26 falls on `day` (a sample DB lives on other dates)."""
    import datetime as dt
    shift = day - dt.date(2026, 10, 26)
    return {c: [r | {"rcept_dt": f"{dt.datetime.strptime(r['rcept_dt'], '%Y%m%d').date() + shift:%Y%m%d}"} for r in rows]
            for c, rows in filings.items()}
