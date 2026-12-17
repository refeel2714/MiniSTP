"""시장 전체 종목정보: KIS 종목정보 마스터 파일을 받아 두고 점검한다 (R-90~92).

KIS publishes one master file per market every morning, without a key:
``kospi_code.mst.zip`` and ``kosdaq_code.mst.zip``. Each line is one listed
security (stocks, ETF, ETN, REIT, ...). The head of a line is the short code
(9 columns), the ISIN (12) and the Korean name (the rest, cp949); the tail is a
fixed-width ASCII block of 227 (KOSPI) or 221 (KOSDAQ) characters. The field
widths follow KIS's own reader (koreainvestment/open-trading-api,
``stocks_info/kis_kospi_code_mst.py`` and ``kis_kosdaq_code_mst.py``).

Nothing here writes to the database. ``fetch`` keeps the zip files exactly as
received in a folder per day, with their SHA-256 in ``manifest.json``, so a
later check can always be re-run on the same bytes. ``check`` reads those
files and compares them with the day before, with the instruments the books
use, and with the closes the books were valued at. ``latest_listing`` is where
the books look up a symbol they do not know yet (R-115): nobody registers
instruments by hand.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import io
import json
import urllib.request
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Callable

from . import asset_catalog
from .instruments import AssetType, Instrument, Market

BASE_URL = "https://new.real.download.dws.co.kr/common/master/"
FILES = {Market.KOSPI: "kospi_code", Market.KOSDAQ: "kosdaq_code"}
TAIL = {Market.KOSPI: 227, Market.KOSDAQ: 221}   # fixed-width ASCII block at the end of each line
MAX_BYTES = 30 * 1024 * 1024
BAD_ROW_LIMIT = 0.01      # more bad rows than this and the layout has probably changed

# (start, width) inside the tail block, per market.
_FIELDS = {
    Market.KOSPI: {
        "group": (0, 2), "spac": (29, 1), "base_price": (41, 9), "lot": (50, 5), "halted": (60, 1),
        "liquidation": (61, 1), "managed": (62, 1), "warning": (63, 2), "lock": (68, 2), "margin": (74, 3),
        "prev_volume": (81, 12), "par_value": (93, 12), "listed_on": (105, 8), "listed_shares": (113, 15),
        "preferred": (158, 1), "market_cap": (212, 9),
    },
    Market.KOSDAQ: {
        "group": (0, 2), "spac": (24, 1), "base_price": (36, 9), "lot": (45, 5), "halted": (55, 1),
        "liquidation": (56, 1), "managed": (57, 1), "warning": (58, 2), "lock": (63, 2), "margin": (69, 3),
        "prev_volume": (76, 12), "par_value": (88, 12), "listed_on": (100, 8), "listed_shares": (108, 15),
        "preferred": (153, 1), "market_cap": (206, 9),
    },
}
_NUMBERS = ("base_price", "lot", "margin", "prev_volume", "par_value", "listed_shares", "market_cap")

# 나머지 항목 (12/4 사용자: 받을 수 있는 항목 전부). (열, 이름, 종류, 코스피 (시작, 폭), 코스닥 (시작, 폭), 묶음).
# 폭과 이름은 KIS 읽기 프로그램(kis_kospi_code_mst.py, kis_kosdaq_code_mst.py)의 part2를 따랐고, 위 _FIELDS와 같은
# 자리에서 시작해 227·221자를 빈틈없이 채운다(코스피의 'Non1' 한 칸은 KIS도 쓰지 않는 칸이라 뺐다). 이 항목은
# 형식이 조금 달라도 줄을 버리지 않는다: 읽지 못한 값은 None으로 두고 적재는 계속한다(파일 거부는 위 기본 항목만).
# 종류: flag (Y/N), code (글자 그대로), int (정수, 부호 허용), num (소수 허용), month (연월).
DETAILS: tuple[tuple[str, str, str, tuple[int, int] | None, tuple[int, int] | None, str], ...] = (
    ("cap_size", "시가총액 규모", "code", (2, 1), (2, 1), "업종·규모"),
    ("sector_l", "지수업종 대분류", "code", (3, 4), (3, 4), "업종·규모"),
    ("sector_m", "지수업종 중분류", "code", (7, 4), (7, 4), "업종·규모"),
    ("sector_s", "지수업종 소분류", "code", (11, 4), (11, 4), "업종·규모"),
    ("manufacturing", "제조업", "flag", (15, 1), None, "업종·규모"),
    ("venture", "벤처기업", "flag", None, (15, 1), "업종·규모"),
    ("k200_sector", "KOSPI200 섹터업종", "code", (18, 1), None, "업종·규모"),
    ("etp", "ETP 상품 구분", "code", (22, 1), (18, 1), "업종·규모"),
    ("group_company", "그룹사 코드", "code", (221, 3), (215, 3), "업종·규모"),
    ("kospi_member", "KOSPI 편입", "flag", (162, 1), None, "지수 편입"),
    ("kospi100", "KOSPI100 편입", "flag", (19, 1), None, "지수 편입"),
    ("kospi50", "KOSPI50 편입", "flag", (20, 1), None, "지수 편입"),
    ("kosdaq150", "KOSDAQ150 편입", "flag", None, (35, 1), "지수 편입"),
    ("krx", "KRX 종목", "flag", (21, 1), (17, 1), "지수 편입"),
    ("krx100", "KRX100 편입", "flag", (24, 1), (19, 1), "지수 편입"),
    ("krx300", "KRX300 편입", "flag", (161, 1), (156, 1), "지수 편입"),
    ("governance", "지배구조지수 편입", "flag", (17, 1), None, "지수 편입"),
    ("sri", "SRI 지수 편입", "flag", (40, 1), None, "지수 편입"),
    ("krx_auto", "KRX 자동차", "flag", (25, 1), (20, 1), "KRX 섹터지수"),
    ("krx_semi", "KRX 반도체", "flag", (26, 1), (21, 1), "KRX 섹터지수"),
    ("krx_bio", "KRX 바이오", "flag", (27, 1), (22, 1), "KRX 섹터지수"),
    ("krx_bank", "KRX 은행", "flag", (28, 1), (23, 1), "KRX 섹터지수"),
    ("krx_energy", "KRX 에너지화학", "flag", (30, 1), (25, 1), "KRX 섹터지수"),
    ("krx_steel", "KRX 철강", "flag", (31, 1), (26, 1), "KRX 섹터지수"),
    ("krx_media", "KRX 미디어통신", "flag", (33, 1), (28, 1), "KRX 섹터지수"),
    ("krx_construction", "KRX 건설", "flag", (34, 1), (29, 1), "KRX 섹터지수"),
    ("krx_securities", "KRX 증권", "flag", (36, 1), (31, 1), "KRX 섹터지수"),
    ("krx_ship", "KRX 선박", "flag", (37, 1), (32, 1), "KRX 섹터지수"),
    ("krx_insurance", "KRX 보험", "flag", (38, 1), (33, 1), "KRX 섹터지수"),
    ("krx_transport", "KRX 운송", "flag", (39, 1), (34, 1), "KRX 섹터지수"),
    ("low_liquidity", "저유동성", "flag", (16, 1), (16, 1), "시장 조치"),
    ("short_overheat", "단기과열 구분", "code", (32, 1), (27, 1), "시장 조치"),
    ("warning_notice", "시장경고 예고", "flag", (65, 1), (60, 1), "시장 조치"),
    ("unfaithful", "불성실공시", "flag", (66, 1), (61, 1), "시장 조치"),
    ("caution_alert", "투자주의환기", "flag", None, (30, 1), "시장 조치"),
    ("short_sell_overheat", "공매도과열", "flag", (159, 1), (154, 1), "시장 조치"),
    ("abnormal_surge", "이상급등", "flag", (160, 1), (155, 1), "시장 조치"),
    ("backdoor", "우회상장", "flag", (67, 1), (62, 1), "시장 조치"),
    ("elw_issuer", "ELW 발행", "flag", (23, 1), None, "거래 조건"),
    ("odd_lot", "시간외 매매수량단위", "int", (55, 5), (50, 5), "거래 조건"),
    ("credit_ok", "신용주문 가능", "flag", (77, 1), (72, 1), "거래 조건"),
    ("credit_days", "신용기간", "int", (78, 3), (73, 3), "거래 조건"),
    ("credit_limit_over", "회사신용한도 초과", "flag", (224, 1), (218, 1), "거래 조건"),
    ("collateral_loan", "담보대출 가능", "flag", (225, 1), (219, 1), "거래 조건"),
    ("stock_lending", "대주 가능", "flag", (226, 1), (220, 1), "거래 조건"),
    ("par_change", "액면변경 구분", "code", (70, 2), (65, 2), "자본·재무"),
    ("capital_change", "증자 구분", "code", (72, 2), (67, 2), "자본·재무"),
    ("capital", "자본금", "int", (128, 21), (123, 21), "자본·재무"),
    ("ipo_price", "공모가", "int", (151, 7), (146, 7), "자본·재무"),
    ("fiscal_month", "결산월", "code", (149, 2), (144, 2), "자본·재무"),
    ("fin_base", "재무 기준년월", "month", (204, 8), (198, 8), "자본·재무"),
    ("sales", "매출액", "int", (163, 9), (157, 9), "자본·재무"),
    ("op_profit", "영업이익", "int", (172, 9), (166, 9), "자본·재무"),
    ("ord_profit", "경상이익", "int", (181, 9), (175, 9), "자본·재무"),
    ("net_income", "당기순이익", "int", (190, 5), (184, 5), "자본·재무"),
    ("roe", "ROE", "num", (195, 9), (189, 9), "자본·재무"),
)
DETAIL_COLUMNS = tuple(d[0] for d in DETAILS)


def _detail(kind: str, v: str):
    """One 나머지 항목 from its text; None when it cannot be read (the line is still kept)."""
    v = v.strip()
    if kind == "flag":
        return {"Y": True, "1": True, "N": False, "0": False, "": False}.get(v)
    if kind in ("code", "month"):
        return v or None
    if v in ("", "-"):
        return None
    try:
        if kind == "int":
            return _num(v, "")
        from decimal import Decimal, InvalidOperation
        try:
            return Decimal(v.lstrip("+"))
        except InvalidOperation:
            return None
    except ValueError:
        return None


def details_of(tail: str, market: Market) -> dict:
    out = {}
    for col, _, kind, kospi, kosdaq, _ in DETAILS:
        at = kospi if market is Market.KOSPI else kosdaq
        out[col] = None if at is None else _detail(kind, tail[at[0]:at[0] + at[1]])
    return out

_FLAGS = ("spac", "halted", "liquidation", "managed")

# 증권그룹구분코드. Codes outside this list are kept and counted, not rejected.
GROUPS = {
    "ST": "주권", "EF": "ETF", "EN": "ETN", "RT": "리츠", "MF": "증권투자회사", "SC": "선박투자회사",
    "IF": "인프라투융자회사", "DR": "주식예탁증서", "BC": "수익증권", "FS": "외국주권", "FE": "해외ETF",
    "SW": "신주인수권증권", "SR": "신주인수권증서", "EW": "ELW", "PF": "상장 공모펀드",
}


@dataclass(frozen=True)
class MasterRow:
    symbol: str
    isin: str
    name: str
    market: Market
    group: str
    base_price: int        # 기준가: normally the previous close, adjusted after 권리락·액면변경
    lot: int               # 매매수량단위
    halted: bool           # 거래정지
    liquidation: bool      # 정리매매
    managed: bool          # 관리종목
    warning: str           # 시장경고 구분 ("00" none, "01" 투자주의, "02" 투자경고, "03" 투자위험)
    lock: str              # 락구분 (권리락·배당락 등, "00" none)
    spac: bool
    preferred: str         # 우선주 구분 ("0" 보통주)
    margin: int            # 증거금 비율 (%)
    listed_on: dt.date | None
    par_value: int
    prev_volume: int
    listed_shares: int     # 천 주 (thousands of shares, as KIS gives it)
    market_cap: int        # 억 원 (100 million won, as KIS gives it)
    details: dict = field(default_factory=dict, compare=True)   # 나머지 항목 (DETAILS), market-specific ones None

    @property
    def group_name(self) -> str:
        return GROUPS.get(self.group, f"기타({self.group})")


@dataclass
class Parsed:
    market: Market
    rows: list[MasterRow] = field(default_factory=list)
    bad: list[tuple[int, str]] = field(default_factory=list)   # (line number, reason)

    @property
    def layout_ok(self) -> bool:
        total = len(self.rows) + len(self.bad)
        return total > 0 and len(self.bad) <= total * BAD_ROW_LIMIT


class MasterError(Exception):
    pass


INT32 = 2 ** 31


def _flag(v: str, what: str) -> bool:
    if v not in ("Y", "N", " ", ""):
        raise ValueError(f"{what}={v!r}")
    return v == "Y"


def _num(v: str, what: str) -> int:
    v = v.strip()
    if v == "":
        return 0
    sign = -1 if v.startswith("-") else 1
    digits = v.lstrip("+-")
    if not digits.isdigit():
        raise ValueError(f"{what}={v!r}")
    return sign * int(digits)


def parse_line(line: str, market: Market) -> MasterRow:
    tail_len = TAIL[market]
    if len(line) < tail_len + 22:
        raise ValueError(f"줄 길이 {len(line)}")
    head, tail = line[:-tail_len], line[-tail_len:]
    if not tail.isascii():
        raise ValueError("고정폭 부분에 한글이 섞임 (길이가 맞지 않음)")
    symbol, isin, name = head[0:9].strip(), head[9:21].strip(), head[21:].strip()
    if not (symbol.isalnum() and symbol.isascii() and 6 <= len(symbol) <= 9):
        raise ValueError(f"단축코드={symbol!r}")
    if not (len(isin) == 12 and isin.isalnum() and isin.isascii()):
        raise ValueError(f"표준코드={isin!r}")
    if not name:
        raise ValueError("종목명 없음")
    f = {k: tail[s:s + w] for k, (s, w) in _FIELDS[market].items()}
    group = f["group"].strip()
    if not (len(group) == 2 and group.isalpha()):
        raise ValueError(f"그룹코드={group!r}")
    nums = {k: _num(f[k], k) for k in _NUMBERS}
    # 12/4 실파일: KIS가 전일 거래량을 32비트 정수로 적어서 21억 4,748만 주를 넘으면 음수로 넘어와요
    # (252670 KODEX 200선물인버스2X = -448,169,472 → 3,846,797,824주). 숫자 칸은 모두 음수가 될 수 없는 값이라
    # 음수면 한 번 넘어간 값으로 되돌려요. 그보다 작은 음수는 읽지 못한 줄로 남겨요.
    for k, v in nums.items():
        if v < 0:
            if v < -INT32:
                raise ValueError(f"{k}={v}")
            nums[k] = v + 2 * INT32
    flags = {k: _flag(f[k], k) for k in _FLAGS}
    listed = f["listed_on"].strip()
    listed_on = dt.datetime.strptime(listed, "%Y%m%d").date() if listed and listed != "00000000" else None
    return MasterRow(symbol, isin, name, market, group, nums["base_price"], nums["lot"], flags["halted"],
                     flags["liquidation"], flags["managed"], f["warning"].strip() or "00",
                     f["lock"].strip() or "00", flags["spac"], f["preferred"].strip() or "0", nums["margin"],
                     listed_on, nums["par_value"], nums["prev_volume"], nums["listed_shares"], nums["market_cap"],
                     details_of(tail, market))


def parse(data: bytes, market: Market) -> Parsed:
    """Parse a .mst file (bytes, cp949). Bad lines are kept with their reason, not skipped silently."""
    out = Parsed(market)
    text = data.decode("cp949", errors="replace")
    for no, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            out.rows.append(parse_line(line, market))
        except ValueError as e:
            out.bad.append((no, str(e)))
    return out


def read_zip(data: bytes, market: Market) -> bytes:
    name = FILES[market] + ".mst"
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        if name not in z.namelist():
            raise MasterError(f"{FILES[market]}.mst.zip 안에 {name}이 없어요: {z.namelist()}")
        return z.read(name)


# ---------- fetch: keep the files exactly as received ----------

def urllib_download(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=60) as resp:   # normal TLS verification
        data = resp.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise MasterError(f"{url}: {MAX_BYTES:,}바이트보다 커요")
    return data


def default_dir(environ) -> Path:
    return Path(environ.get("MINISTP_MASTER_DIR") or Path("data") / "master")


@dataclass(frozen=True)
class FetchResult:
    folder: Path
    rows: dict[str, int]
    changed: bool          # False: same bytes as already kept for that day


def fetch(root: Path, day: dt.date, now: dt.datetime,
          download: Callable[[str], bytes] = urllib_download) -> FetchResult:
    """R-90: download both files, refuse ones that do not parse, keep them under root/<day>/."""
    got: dict[Market, bytes] = {}
    rows: dict[str, int] = {}
    for market, stem in FILES.items():
        data = download(BASE_URL + stem + ".mst.zip")
        parsed = parse(read_zip(data, market), market)
        if not parsed.layout_ok:
            sample = "; ".join(f"{n}행 {r}" for n, r in parsed.bad[:3])
            raise MasterError(f"{market.value} 파일 형식이 예상과 달라요 ({len(parsed.bad)}행 오류: {sample}). "
                              "저장하지 않았어요.")
        got[market], rows[market.value] = data, len(parsed.rows)

    folder = root / day.isoformat()
    folder.mkdir(parents=True, exist_ok=True)
    manifest_path = folder / "manifest.json"
    old = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else None
    files = {FILES[m] + ".mst.zip": {"sha256": hashlib.sha256(d).hexdigest(), "bytes": len(d), "rows": rows[m.value]}
             for m, d in got.items()}
    if old and {k: v["sha256"] for k, v in old["files"].items()} == {k: v["sha256"] for k, v in files.items()}:
        return FetchResult(folder, rows, changed=False)
    if old:   # same day, new content: keep the earlier bytes next to the new ones
        stamp = dt.datetime.fromisoformat(old["fetched_at"]).strftime("%H%M%S")
        for name in old["files"]:
            if (folder / name).exists():
                (folder / name).replace(folder / f"{name}.{stamp}")
    for m, d in got.items():
        (folder / (FILES[m] + ".mst.zip")).write_bytes(d)
    history = (old.get("history", []) + [{"fetched_at": old["fetched_at"], "files": old["files"]}]) if old else []
    manifest = {"date": day.isoformat(), "fetched_at": now.isoformat(timespec="seconds"), "source": BASE_URL,
                "files": files, "history": history}
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return FetchResult(folder, rows, changed=True)


def kept_days(root: Path) -> list[dt.date]:
    days = []
    for p in root.iterdir() if root.exists() else ():
        try:
            d = dt.date.fromisoformat(p.name)
        except ValueError:
            continue
        if (p / "manifest.json").exists():
            days.append(d)
    return sorted(days)


@dataclass(frozen=True)
class KeptDay:
    day: dt.date
    fetched_at: dt.datetime
    sha256: dict[Market, str]


def kept_day(root: Path, day: dt.date) -> KeptDay:
    """When the files of `day` were fetched and their hashes, as the manifest records them."""
    manifest = json.loads((root / day.isoformat() / "manifest.json").read_text(encoding="utf-8"))
    return KeptDay(day, dt.datetime.fromisoformat(manifest["fetched_at"]),
                   {m: manifest["files"][stem + ".mst.zip"]["sha256"] for m, stem in FILES.items()})


def load_day(root: Path, day: dt.date) -> dict[str, MasterRow]:
    folder = root / day.isoformat()
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    out: dict[str, MasterRow] = {}
    for market, stem in FILES.items():
        name = stem + ".mst.zip"
        data = (folder / name).read_bytes()
        if hashlib.sha256(data).hexdigest() != manifest["files"][name]["sha256"]:
            raise MasterError(f"{folder / name}: 받은 뒤 파일이 바뀌었어요 (SHA-256 불일치)")
        for row in parse(read_zip(data, market), market).rows:
            out[row.symbol] = row
    return out


# ---------- R-115: the master as the source of instruments ----------

# 다루는 구분 -> 상품 유형 (R-162: 사용 중인 상품 유형의 증권그룹, asset_catalog)
GROUP_ASSET = {g: t.asset_type for t in asset_catalog.TYPES if t.in_use for g in t.master_groups}


class NotTradable(Exception):
    """The symbol cannot come from the master: no file kept, not listed, or a kind the books do not handle."""


@dataclass(frozen=True)
class Listing:
    """최근 받은 종목 마스터 (R-115). 원장에 아직 없는 종목은 여기서 이름·시장·구분과 기준가를 읽어요."""
    day: dt.date | None = None
    rows: Mapping[str, MasterRow] = field(default_factory=dict)

    def instrument(self, symbol: str) -> Instrument:
        if self.day is None:
            raise NotTradable("받아 둔 종목 마스터가 없어요. 먼저 python -m ministp master fetch")
        r = self.rows.get(symbol)
        if r is None:
            raise NotTradable(f"{self.day} 종목 마스터에 없는 종목코드예요: {symbol}")
        asset = GROUP_ASSET.get(r.group)
        if asset is None:
            raise NotTradable(f"{symbol} {r.name}: {r.group_name}은(는) 아직 다루지 않아요")
        return Instrument(symbol, r.name, r.market, asset)

    def base_price(self, symbol: str) -> int | None:
        r = self.rows.get(symbol)
        return r.base_price if r is not None and r.base_price > 0 else None

    def halted(self, symbol: str) -> bool:
        r = self.rows.get(symbol)
        return r is not None and r.halted


@lru_cache(maxsize=4)
def _load_cached(root: str, day: dt.date, stamp: int) -> Mapping[str, MasterRow]:
    return load_day(Path(root), day)


def listing_for(conn, root: Path | None, today: dt.date) -> Listing:
    """R-115: 받아 둔 마스터 파일이 먼저, 없으면(샘플 DB처럼 폴더가 없거나 비었을 때) DB에 적재해 둔 이력 (12/4)."""
    found = latest_listing(root, today) if root else Listing()
    if found.day is None:
        from .master_db import listing
        found = listing(conn, today)
    return found


def latest_listing(root: Path, today: dt.date) -> Listing:
    """The newest master kept on or before `today` (screens call this on every input, so parsed files are cached
    until the manifest changes). No file kept: an empty Listing, which refuses every unknown symbol."""
    days = [d for d in kept_days(root) if d <= today]
    if not days:
        return Listing()
    day = days[-1]
    stamp = (root / day.isoformat() / "manifest.json").stat().st_mtime_ns
    return Listing(day, _load_cached(str(root.resolve()), day, stamp))


def write_csv(rows: dict[str, MasterRow], path: Path) -> None:
    """For opening in Excel: UTF-8 with BOM, Korean headers."""
    import csv
    heads = ["단축코드", "표준코드", "종목명", "시장", "그룹", "그룹명", "기준가", "매매수량단위", "거래정지",
             "정리매매", "관리종목", "시장경고", "락구분", "SPAC", "우선주", "증거금비율", "상장일", "액면가",
             "전일거래량", "상장주수(천 주)", "시가총액(억 원)"] + [d[1] for d in DETAILS]
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(heads)
        for r in sorted(rows.values(), key=lambda r: (r.market.value, r.symbol)):
            w.writerow([r.symbol, r.isin, r.name, r.market.value, r.group, r.group_name, r.base_price, r.lot,
                        "Y" if r.halted else "", "Y" if r.liquidation else "", "Y" if r.managed else "",
                        r.warning, r.lock, "Y" if r.spac else "", r.preferred, r.margin,
                        r.listed_on.isoformat() if r.listed_on else "", r.par_value, r.prev_volume,
                        r.listed_shares, r.market_cap] + [_csv_value(r.details.get(c)) for c in DETAIL_COLUMNS])


def _csv_value(v):
    return "" if v is None else ("Y" if v is True else "N" if v is False else v)


def ljust_wide(text: str, width: int) -> str:
    """Pad for a console where Korean (East Asian wide) characters take two columns."""
    import unicodedata
    cols = sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)
    return text + " " * max(0, width - cols)


# ---------- check ----------

OK, WARN, BAD = "정상", "주의", "확인 필요"


@dataclass(frozen=True)
class Finding:
    level: str
    topic: str
    text: str


@dataclass
class Report:
    day: dt.date
    prev_day: dt.date | None
    counts: dict[tuple[str, str], int]        # (market, group name) -> rows
    flags: dict[str, int]
    new: list[MasterRow]
    gone: list[MasterRow]
    renamed: list[tuple[MasterRow, MasterRow]]   # (before, after)
    findings: list[Finding]

    @property
    def level(self) -> str:
        levels = {f.level for f in self.findings}
        return BAD if BAD in levels else WARN if WARN in levels else OK


def check(day: dt.date, rows: dict[str, MasterRow], prev_day: dt.date | None, prev: dict[str, MasterRow] | None,
          instruments: dict[str, Instrument], held: set[str],
          closes: dict[dt.date, dict[str, int]]) -> Report:
    """R-91, R-92. `closes` are the closes the books were valued at, by day (pricecheck.closes_by_day)."""
    counts: dict[tuple[str, str], int] = {}
    for r in rows.values():
        counts[(r.market.value, r.group_name)] = counts.get((r.market.value, r.group_name), 0) + 1
    flags = {"거래정지": sum(r.halted for r in rows.values()),
             "정리매매": sum(r.liquidation for r in rows.values()),
             "관리종목": sum(r.managed for r in rows.values()),
             "시장경고": sum(r.warning != "00" for r in rows.values()),
             "권리락 등(락구분)": sum(r.lock != "00" for r in rows.values())}
    findings: list[Finding] = []

    new, gone, renamed = [], [], []
    if prev is not None:
        new = [rows[s] for s in sorted(rows.keys() - prev.keys())]
        gone = [prev[s] for s in sorted(prev.keys() - rows.keys())]
        renamed = [(prev[s], rows[s]) for s in sorted(rows.keys() & prev.keys()) if prev[s].name != rows[s].name]
        if prev and len(gone) > len(prev) * 0.05:
            findings.append(Finding(BAD, "전일 대비", f"전일 파일보다 {len(gone)}종목이 빠졌어요. 파일이 잘렸을 수 있어요."))

    # R-91: every instrument the books use must be in the market master as the same thing.
    for sym, inst in sorted(instruments.items()):
        r = rows.get(sym)
        if r is None:
            findings.append(Finding(BAD, "등록 종목", f"{sym} {inst.name}: 마스터에 없어요 (상장폐지 또는 잘못된 코드)"))
            continue
        diffs = []
        if r.market != inst.market:
            diffs.append(f"시장 {inst.market.value} → 마스터 {r.market.value}")
        if r.group not in asset_catalog.master_groups(inst.asset_type):
            diffs.append(f"구분 {inst.asset_type.value} → 마스터 {r.group_name}")
        if diffs:
            findings.append(Finding(BAD, "등록 종목", f"{sym} {inst.name}: " + ", ".join(diffs)))
        if r.name.replace(" ", "") != inst.name.replace(" ", ""):
            findings.append(Finding(WARN, "등록 종목", f"{sym}: 등록 이름 '{inst.name}', 마스터 '{r.name}'"))
        state = [w for w, on in (("거래정지", r.halted), ("정리매매", r.liquidation), ("관리종목", r.managed)) if on]
        if r.warning != "00":
            state.append(f"시장경고 {r.warning}")
        if state:
            findings.append(Finding(BAD if sym in held else WARN, "등록 종목", f"{sym} {r.name}: " + ", ".join(state)))

    # R-92: the master's 기준가 is a second source for the close the books took.
    valued = sorted(d for d in closes if d < day)
    for sym in sorted(held):
        r = rows.get(sym)
        if r is None:
            continue
        last = next((d for d in reversed(valued) if sym in closes[d]), None)
        if last is None:
            findings.append(Finding(WARN, "기준가 대조", f"{sym}: 원장에 아직 종가 평가가 없어요"))
            continue
        close = closes[last][sym]
        if r.base_price == close:
            findings.append(Finding(OK, "기준가 대조", f"{sym} 기준가 {r.base_price:,} = 원장 {last} 종가"))
        elif r.lock != "00":
            findings.append(Finding(WARN, "기준가 대조", f"{sym} 기준가 {r.base_price:,}, 원장 {last} 종가 {close:,}: "
                                    f"락구분 {r.lock}라 권리 조정일 수 있어요"))
        else:
            earlier = [d for d in valued if d < last and closes[d].get(sym) == r.base_price]
            hint = f" (원장 {earlier[-1]} 종가와 같아요: 파일이 하루 전 것일 수 있어요)" if earlier else ""
            findings.append(Finding(BAD, "기준가 대조",
                                    f"{sym} 기준가 {r.base_price:,} ≠ 원장 {last} 종가 {close:,}{hint}"))
    return Report(day, prev_day, counts, flags, new, gone, renamed, findings)
