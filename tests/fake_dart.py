"""A stand-in for DART OpenAPI (corpCode.xml, list.json) used by the R-117 tests: no network, no key."""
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
    def __init__(self, filings=FILINGS, page_count=None):
        self.filings, self.calls, self.page_count = filings, [], page_count

    def __call__(self, url: str) -> bytes:
        self.calls.append(url)
        path, _, query = url.partition("?")
        q = dict(urllib.parse.parse_qsl(query))
        if path.endswith("corpCode.xml"):
            return corp_zip()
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
