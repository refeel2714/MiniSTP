"""R-117 보유 종목 공시 감시: the issuers' own filings on DART (금융감독원 전자공시 OpenAPI) for what the
corporation holds, sorted into the corporate actions the ledger must follow (배당, 분할·병합, 증자·감자,
합병, 상장폐지 위험...).

Read-only: it reads holdings from the DB and asks DART; it writes nothing to the DB. The only file it keeps
is DART's 고유번호 list (종목코드 -> corp_code). The key (MINISTP_DART_KEY) is asked for, never saved.
Who must report the corporation's own stake (대량보유 5% 등) is R-113, not this.
"""
import datetime as dt
import functools
import io
import json
import re
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

BASE_URL = "https://opendart.fss.or.kr/api/"
VIEW_URL = "https://dart.fss.or.kr/dsaf001/main.do?rcpNo="
KEY_ENV = "MINISTP_DART_KEY"
CORP_FILE = "CORPCODE.xml"
CORP_MAX_AGE_DAYS = 7          # 상장·상호 변경이 드물어 한 주에 한 번 새로 받아요
MAX_DAYS = 90                  # DART 검색 기간 제한에 맞춰 한 번에 석 달까지
PAGE_COUNT = 100

Download = Callable[[str], bytes]


class DartError(Exception):
    pass


def urllib_download(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=30) as resp:   # normal TLS verification
        return resp.read()


def default_dir(environ) -> Path:
    return Path(environ.get("MINISTP_DART_DIR") or Path("data") / "dart")


# ---------- 분류 ----------

@dataclass(frozen=True)
class Category:
    code: str
    name: str
    priority: str     # 높음 | 보통 | 낮음
    action: str       # what a person does about it in MiniSTP
    words: tuple[str, ...]


# Order matters: the first category whose word is in the report name wins
# ("회사분할결정" must not be read as 주식분할, "주식등의대량보유" is someone else's stake).
CATEGORIES = (
    Category("DELISTING", "상장폐지·거래정지 위험", "높음",
             "주문 전에 거래 가능 여부를 확인하세요(종목 마스터 거래정지, R-115). 보유 정리 여부를 판단할 일이에요.",
             ("상장폐지", "관리종목", "매매거래정지", "거래정지", "불성실공시", "감사의견", "투자주의환기")),
    Category("SPLIT", "주식분할·병합", "높음",
             "효력일에 보유 수량과 단가가 바뀌어요. 증권사 잔고와 대사가 어긋나기 전에 원장 조정이 필요해요(게이트 뒤 권리처리).",
             ("주식분할", "주식병합", "액면분할", "액면병합")),
    Category("MERGER", "합병·분할·주식교환", "높음",
             "보유 주식이 다른 회사 주식이나 현금으로 바뀔 수 있어요. 기준일·교환비율을 확인하세요.",
             ("회사합병", "합병결정", "회사분할", "분할합병", "주식교환", "주식이전", "영업양수", "영업양도")),
    Category("REDUCTION", "감자", "높음", "감자 기준일에 보유 수량이 줄어요. 원장 조정이 필요해요(게이트 뒤 권리처리).",
             ("감자",)),
    Category("DIVIDEND", "배당", "보통",
             "배당 기준일·지급일·주당 금액을 확인하세요. 현금배당 권리 원장(#45)이 들어가면 미수배당으로 잡혀요.",
             ("배당",)),
    Category("CAPITAL", "증자", "보통", "무상증자는 신주 입고일에 수량이, 유상증자는 청약 여부 판단이 필요해요.",
             ("무상증자", "유상증자", "신주인수권", "전환사채", "신주발행")),
    Category("TREASURY", "자기주식", "보통", "주가 영향 참고. 자기주식 소각이면 상장주식수가 줄어 지분율(R-113)이 바뀌어요.",
             ("자기주식",)),
    Category("MEETING", "주주총회", "보통", "의결권 행사 여부를 판단하세요(법인 내부 결재).", ("주주총회",)),
    Category("PERIODIC", "정기보고서", "낮음", "결산·분기 실적. 평가와 무관하지만 투자 판단 참고용이에요.",
             ("사업보고서", "반기보고서", "분기보고서")),
)
OTHER = Category("OTHER", "기타", "낮음", "참고용이에요.", ())
OWNERSHIP = Category("OWNERSHIP", "남의 지분 보고", "낮음",
                     "임원·주요주주·대량보유자가 낸 보고라 발행회사의 권리 사건이 아니에요. 기본으로 숨겨요.", ())
PRIORITY_ORDER = {"높음": 0, "보통": 1, "낮음": 2}
_TAG = re.compile(r"^\s*\[[^\]]*\]\s*")


def classify(report_nm: str) -> Category:
    name = _TAG.sub("", report_nm).replace(" ", "")
    if "대량보유" in name or "임원ㆍ주요주주" in name or "임원·주요주주" in name:
        return OWNERSHIP   # 남의 지분 보고: 발행회사의 권리 사건이 아님 (큰 회사는 한 달에 수십 건)
    return next((c for c in CATEGORIES if any(w in name for w in c.words)), OTHER)


def correction(report_nm: str) -> str:
    m = re.match(r"^\s*\[([^\]]*)\]", report_nm)
    return m.group(1) if m else ""


# ---------- 고유번호 ----------

def parse_corp_codes(xml: bytes) -> dict[str, tuple[str, str]]:
    """CORPCODE.xml -> {종목코드: (고유번호, 회사명)}. 상장되지 않은 회사(종목코드 없음)는 뺍니다."""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as e:
        raise DartError(f"고유번호 파일을 읽지 못했어요: {e}") from e
    out = {}
    for el in root.iter("list"):
        stock = (el.findtext("stock_code") or "").strip()
        if stock:
            out[stock] = ((el.findtext("corp_code") or "").strip(), (el.findtext("corp_name") or "").strip())
    if not out:
        raise DartError("고유번호 파일에 상장회사가 없어요. 형식이 바뀌었는지 확인해 주세요.")
    return out


def _check(body: bytes) -> None:
    """DART answers errors as JSON or XML with a status code even on HTTP 200."""
    head = body[:400].decode("utf-8", "ignore")
    m = re.search(r'"status"\s*:\s*"(\d{3})".*?"message"\s*:\s*"([^"]*)"', head, re.DOTALL) \
        or re.search(r"<status>(\d{3})</status>\s*<message>([^<]*)</message>", head)
    if m and m.group(1) != "000":
        raise DartError(f"DART 오류 {m.group(1)}: {m.group(2)}")


@functools.lru_cache(maxsize=2)
def _parse_kept(path: str, mtime_ns: int) -> dict[str, tuple[str, str]]:
    """The list is ~3MB: a screen asks for it on every row, so a kept file is parsed once per change."""
    return parse_corp_codes(Path(path).read_bytes())


def load_corp_codes(root: Path, key: str, today: dt.date, download: Download = urllib_download,
                    refresh: bool = False) -> tuple[dict[str, tuple[str, str]], dt.date]:
    """The newest kept list if it is younger than a week, else a fresh download kept as root/<day>/CORPCODE.xml."""
    kept = sorted((p for p in root.glob(f"*/{CORP_FILE}") if _is_day(p.parent.name)), key=lambda p: p.parent.name)
    if kept and not refresh:
        day = dt.date.fromisoformat(kept[-1].parent.name)
        if (today - day).days < CORP_MAX_AGE_DAYS:
            return dict(_parse_kept(str(kept[-1]), kept[-1].stat().st_mtime_ns)), day
    body = download(BASE_URL + "corpCode.xml?" + urllib.parse.urlencode({"crtfc_key": key}))
    if not body.startswith(b"PK"):
        _check(body)
        raise DartError("고유번호 파일이 zip이 아니에요.")
    with zipfile.ZipFile(io.BytesIO(body)) as z:
        xml = z.read(next(n for n in z.namelist() if n.lower().endswith(".xml")))
    codes = parse_corp_codes(xml)          # refuse before keeping anything
    folder = root / today.isoformat()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / CORP_FILE).write_bytes(xml)
    return codes, today


def _is_day(s: str) -> bool:
    try:
        dt.date.fromisoformat(s)
        return True
    except ValueError:
        return False


# ---------- 공시 검색 ----------

@dataclass(frozen=True)
class Filing:
    symbol: str
    name: str
    rcept_dt: dt.date
    report_nm: str
    rcept_no: str
    filer: str
    category: Category
    correction: str
    withdrawn: bool

    @property
    def url(self) -> str:
        return VIEW_URL + self.rcept_no

    def record(self) -> dict:
        return {"symbol": self.symbol, "name": self.name, "rcept_dt": self.rcept_dt.isoformat(),
                "report_nm": self.report_nm, "category": self.category.code, "category_name": self.category.name,
                "priority": self.category.priority, "action": self.category.action, "correction": self.correction,
                "withdrawn": self.withdrawn, "filer": self.filer, "rcept_no": self.rcept_no, "url": self.url}


@dataclass
class Watch:
    date_from: dt.date
    date_to: dt.date
    corp_codes_day: dt.date | None = None
    filings: list[Filing] = field(default_factory=list)
    skipped: list[tuple[str, str, str]] = field(default_factory=list)   # (symbol, name, reason)

    def sorted(self) -> list[Filing]:
        return sorted(self.filings, key=lambda f: (PRIORITY_ORDER[f.category.priority], -f.rcept_dt.toordinal(),
                                                   f.symbol, f.rcept_no))

    def record(self, include_ownership: bool = False) -> dict:
        """남의 지분 보고 is counted but left out unless asked for: it buries the filings that matter."""
        shown = [f for f in self.sorted() if include_ownership or f.category is not OWNERSHIP]
        return {"date_from": self.date_from.isoformat(), "date_to": self.date_to.isoformat(),
                "corp_codes_day": self.corp_codes_day.isoformat() if self.corp_codes_day else None,
                "filings": [f.record() for f in shown],
                "by_priority": {p: sum(f.category.priority == p for f in shown) for p in PRIORITY_ORDER},
                "ownership_reports": sum(f.category is OWNERSHIP for f in self.filings),
                "ownership_shown": include_ownership,
                "skipped": [{"symbol": s, "name": n, "reason": r} for s, n, r in self.skipped]}


def search(key: str, corp_code: str, date_from: dt.date, date_to: dt.date,
           download: Download = urllib_download) -> list[dict]:
    """공시검색 list.json, every page. 013(조회된 데이터 없음) is an empty list."""
    rows, page = [], 1
    while True:
        q = {"crtfc_key": key, "corp_code": corp_code, "bgn_de": f"{date_from:%Y%m%d}", "end_de": f"{date_to:%Y%m%d}",
             "page_no": page, "page_count": PAGE_COUNT}
        try:
            body = json.loads(download(BASE_URL + "list.json?" + urllib.parse.urlencode(q)))
        except ValueError as e:
            raise DartError("공시검색 응답이 JSON이 아니에요.") from e
        status = body.get("status")
        if status == "013":
            return rows
        if status != "000":
            raise DartError(f"DART 오류 {status}: {body.get('message', '')}")
        rows += body.get("list", [])
        if page >= int(body.get("total_page", 1)):
            return rows
        page += 1


def watch(holdings: list[tuple[str, str, str]], key: str, root: Path, date_from: dt.date, date_to: dt.date,
          today: dt.date, download: Download = urllib_download) -> Watch:
    """holdings: (symbol, name, asset_type). ETF는 발행회사 공시가 없어 건너뛰어요(운용사 공시는 범위 밖)."""
    if not key:
        raise DartError(f"DART 인증키가 없어요. {KEY_ENV} 환경변수에 넣어 주세요(opendart.fss.or.kr에서 무료 발급).")
    if date_from > date_to:
        raise DartError("시작일이 종료일보다 늦어요.")
    if (date_to - date_from).days >= MAX_DAYS:
        raise DartError(f"기간은 {MAX_DAYS}일까지예요.")
    result = Watch(date_from, date_to)
    stocks = [(s, n) for s, n, t in holdings if t not in ("ETF", "ETN")]
    result.skipped += [(s, n, f"{t}: 발행회사 공시 대상 아님") for s, n, t in holdings if t in ("ETF", "ETN")]
    if not stocks:
        return result
    codes, result.corp_codes_day = load_corp_codes(root, key, today, download)
    for symbol, name in stocks:
        if symbol not in codes:
            result.skipped.append((symbol, name, "DART 고유번호 목록에 없음"))
            continue
        corp_code, corp_name = codes[symbol]
        for r in search(key, corp_code, date_from, date_to, download):
            nm = r.get("report_nm", "").strip()
            result.filings.append(Filing(symbol, name or corp_name, dt.datetime.strptime(r["rcept_dt"], "%Y%m%d").date(),
                                         nm, r.get("rcept_no", ""), r.get("flr_nm", ""), classify(nm),
                                         correction(nm), "철" in (r.get("rm") or "")))
    return result


def corp_code_by_name(root: Path, name: str) -> str | None:
    """고유번호 of the one company (listed or not) whose DART name is exactly `name` (㈜·(주)·주식회사 aside), from
    the newest kept list; None when there is no kept list, no such company or more than one. For an 운용사 or
    another unlisted institution, whose code `parse_corp_codes` leaves out."""
    kept = sorted((p for p in root.glob(f"*/{CORP_FILE}") if _is_day(p.parent.name)), key=lambda p: p.parent.name)
    if not kept or not name:
        return None
    want = _bare(name)
    try:
        tree = ET.fromstring(kept[-1].read_bytes())
    except ET.ParseError:
        return None
    found = {(el.findtext("corp_code") or "").strip() for el in tree.iter("list")
             if _bare(el.findtext("corp_name") or "") == want}
    return found.pop() if len(found) == 1 else None


def _bare(name: str) -> str:
    return re.sub(r"\s+|㈜|\(주\)|주식회사", "", name)


def corp_code_of(symbol: str, key: str, root: Path, today: dt.date,
                 download: Download = urllib_download) -> tuple[str, str]:
    """종목코드 -> (고유번호, 회사명)."""
    if not key:
        raise DartError(f"DART 인증키가 없어요. {KEY_ENV} 환경변수에 넣어 주세요(opendart.fss.or.kr에서 무료 발급).")
    codes, _ = load_corp_codes(root, key, today, download)
    if symbol not in codes:
        raise DartError(f"{symbol}: DART 고유번호 목록에 없어요(ETF·비상장은 발행회사 공시가 없어요).")
    return codes[symbol]


def get_json(endpoint: str, params: dict, key: str, download: Download = urllib_download) -> dict | None:
    """One DART JSON call. 013(조회된 데이터 없음) is None; any other non-000 status is an error."""
    try:
        body = json.loads(download(BASE_URL + endpoint + "?" + urllib.parse.urlencode({"crtfc_key": key, **params})))
    except ValueError as e:
        raise DartError(f"{endpoint} 응답이 JSON이 아니에요.") from e
    status = body.get("status")
    if status == "013":
        return None
    if status != "000":
        raise DartError(f"DART 오류 {status}: {body.get('message', '')}")
    return body


# ---------- 기업개황·재무 요약 (R-118, STP-7200) ----------

CORP_CLS = {"Y": "유가증권", "K": "코스닥", "N": "코넥스", "E": "기타"}


def company(corp_code: str, key: str, download: Download = urllib_download) -> dict:
    """기업개황 company.json: the fields a back office checks against its own instrument record."""
    b = get_json("company.json", {"corp_code": corp_code}, key, download) or {}
    url = (b.get("hm_url") or "").strip()
    if url and not url.lower().startswith(("http://", "https://")):
        url = "https://" + url
    return {"corp_code": corp_code, "corp_name": b.get("corp_name", ""), "corp_name_eng": b.get("corp_name_eng", ""),
            "stock_code": (b.get("stock_code") or "").strip(), "corp_cls": CORP_CLS.get(b.get("corp_cls", ""), ""),
            "ceo_nm": b.get("ceo_nm", ""), "jurir_no": b.get("jurir_no", ""), "bizr_no": b.get("bizr_no", ""),
            "induty_code": b.get("induty_code", ""), "est_dt": _day(b.get("est_dt")), "acc_mt": b.get("acc_mt", ""),
            "adres": b.get("adres", ""), "hm_url": url}


# 단일회사 주요계정(fnlttSinglAcnt): what a holder reads first. 부채비율 is computed from the two totals.
ACCOUNTS = (("revenue", "매출액", ("매출액", "수익(매출액)", "영업수익")),
            ("operating_income", "영업이익", ("영업이익", "영업이익(손실)")),
            ("net_income", "당기순이익", ("당기순이익", "당기순이익(손실)")),
            ("liabilities", "부채총계", ("부채총계",)),
            ("equity", "자본총계", ("자본총계",)))
ANNUAL = "11011"   # 사업보고서


@dataclass(frozen=True)
class Financials:
    year: int
    fs_div: str                    # CFS 연결 | OFS 별도
    rows: list[dict]               # code, item, this, last, before (원), change_rate

    @property
    def fs_name(self) -> str:
        return "연결" if self.fs_div == "CFS" else "별도"

    @property
    def debt_ratio(self) -> float | None:
        """부채총계 / 자본총계 of the latest year."""
        by = {r["code"]: r["this"] for r in self.rows}
        eq, li = by.get("equity"), by.get("liabilities")
        return li / eq if eq and li is not None and eq > 0 else None


def _amount(s) -> int | None:
    s = (s or "").replace(",", "").strip()
    try:
        return int(s)
    except ValueError:
        return None


def financials(corp_code: str, key: str, today: dt.date, download: Download = urllib_download) -> Financials | None:
    """The newest 사업보고서 (last year, else the year before), 연결 if there is one, else 별도."""
    for year in (today.year - 1, today.year - 2):
        b = get_json("fnlttSinglAcnt.json", {"corp_code": corp_code, "bsns_year": str(year), "reprt_code": ANNUAL},
                     key, download)
        if not b or not b.get("list"):
            continue
        lines = b["list"]
        fs = "CFS" if any(r.get("fs_div") == "CFS" for r in lines) else "OFS"
        lines = [r for r in lines if r.get("fs_div") == fs]
        rows = []
        for code, item, names in ACCOUNTS:
            r = next((r for r in lines if r.get("account_nm", "").replace(" ", "") in names), None)
            if r is None:
                continue
            this, last = _amount(r.get("thstrm_amount")), _amount(r.get("frmtrm_amount"))
            rows.append({"code": code, "item": item, "this": this, "last": last,
                         "before": _amount(r.get("bfefrmtrm_amount")),
                         "change_rate": (this - last) / abs(last) if this is not None and last else None})
        return Financials(year, fs, rows)
    return None


# 주식의 총수 현황(stockTotqySttus, 사업보고서): 주당 지표의 분모. 보통주 행의 발행주식 총수·자기주식·유통주식 수.
@dataclass(frozen=True)
class Shares:
    year: int
    issued: int | None         # istc_totqy 발행주식의 총수
    treasury: int | None       # tesstk_co 자기주식수
    floating: int | None       # distb_stock_co 유통주식수

    @property
    def count(self) -> int | None:
        """주당 지표에 쓰는 수: 유통주식 수, 없으면 발행주식 총수 - 자기주식."""
        if self.floating:
            return self.floating
        if self.issued:
            return self.issued - (self.treasury or 0)
        return None


def shares(corp_code: str, key: str, year: int, download: Download = urllib_download) -> Shares | None:
    """그해 사업보고서의 보통주 주식 수 (없으면 None)."""
    b = get_json("stockTotqySttus.json", {"corp_code": corp_code, "bsns_year": str(year), "reprt_code": ANNUAL},
                 key, download)
    rows = (b or {}).get("list") or []
    r = next((r for r in rows if (r.get("se") or "").replace(" ", "") == "보통주"), None)
    if r is None:
        return None
    got = Shares(year, _amount(r.get("istc_totqy")), _amount(r.get("tesstk_co")), _amount(r.get("distb_stock_co")))
    return got if got.count else None


def _day(s) -> str | None:
    s = (s or "").strip()
    return f"{s[:4]}-{s[4:6]}-{s[6:8]}" if len(s) == 8 and s.isdigit() else None


def safe_message(e: Exception, key: str) -> str:
    """Never echo the key: urllib errors can carry the URL with crtfc_key in it."""
    text = str(e)
    return text.replace(key, "***") if key else text


NETWORK_ERRORS = (urllib.error.URLError, OSError, TimeoutError)
