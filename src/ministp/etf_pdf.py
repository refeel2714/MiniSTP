"""ETF 구성종목(PDF) 받기 (R-133, 초안).

주 출처는 KIS Open API "ETF 구성종목시세"(FHKST121600C0)다. 날짜를 고를 수 없어 부른 시점의 값만 오므로, 장 마감 뒤
하루 한 번 받아 날짜별 폴더에 응답을 그대로 둔다(`data/etf-pdf/YYYY-MM-DD/종목코드.json`, git 제외). DB에는 쓰지 않는다.
DB 원장과 화면은 사용자 PC에서 받은 실제 응답으로 항목 이름과 단위를 확인한 뒤에 붙인다.

필드 이름은 KIS 공식 샘플(open-trading-api examples_user/etfetn)의 응답 키를 따른다. 샘플의 한글 이름 표는 서로 어긋나
있어 믿지 않는다.
"""
import datetime as dt
import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

KEY_FIELDS_ETF = ("nav", "etf_cu_unit_scrt_cnt", "etf_cnfg_issu_cnt", "etf_ntas_ttam")
KEY_FIELDS_COMPONENT = ("stck_shrn_iscd", "hts_kor_isnm", "stck_prpr", "etf_vltn_amt", "etf_cnfg_issu_rlim")


def default_dir(environ) -> Path:
    return Path(environ.get("MINISTP_ETF_PDF_DIR") or Path("data") / "etf-pdf")


def _num(v) -> float | None:
    try:
        return float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class Component:
    code: str
    name: str
    price: float | None
    value: float | None        # ETF 구성종목 내 평가금액
    weight: float | None       # 비중(%)


@dataclass(frozen=True)
class Composition:
    symbol: str
    nav: float | None
    cu_units: float | None      # CU 단위 증권 수
    count: int | None           # 구성종목 수 (ETF 기본에 적힌 값)
    net_assets: float | None
    components: tuple[Component, ...]
    missing: tuple[str, ...]    # 응답에 없던 예상 필드: 첫 실응답으로 이름 확인

    @property
    def weight_sum(self) -> float:
        return sum(c.weight or 0 for c in self.components)


def parse(symbol: str, body: dict) -> Composition:
    head = body.get("output1") or {}
    if isinstance(head, list):
        head = head[0] if head else {}
    rows = body.get("output2") or []
    missing = [f"output1.{k}" for k in KEY_FIELDS_ETF if k not in head]
    if rows:
        missing += [f"output2.{k}" for k in KEY_FIELDS_COMPONENT if k not in rows[0]]
    comps = tuple(Component(str(r.get("stck_shrn_iscd", "")).strip(), str(r.get("hts_kor_isnm", "")).strip(),
                            _num(r.get("stck_prpr")), _num(r.get("etf_vltn_amt")), _num(r.get("etf_cnfg_issu_rlim")))
                  for r in rows)
    count = _num(head.get("etf_cnfg_issu_cnt"))
    return Composition(symbol, _num(head.get("nav")), _num(head.get("etf_cu_unit_scrt_cnt")),
                       int(count) if count is not None else None, _num(head.get("etf_ntas_ttam")), comps, tuple(missing))


@dataclass(frozen=True)
class Saved:
    path: Path
    changed: bool


def save(root: Path, day: dt.date, symbol: str, body: dict, fetched_at: dt.datetime) -> Saved:
    """응답을 바꾸지 않고 남긴다. 같은 날 다시 받아 내용이 다르면 앞의 파일은 받은 시각을 붙여 옆에 둔다(R-90과 같은 방식)."""
    folder = root / day.isoformat()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{symbol}.json"
    payload = json.dumps(body, ensure_ascii=False, sort_keys=True, indent=1)
    record = {"source": "KIS FHKST121600C0", "symbol": symbol, "fetched_at": fetched_at.isoformat(timespec="seconds"),
              "sha256": hashlib.sha256(payload.encode()).hexdigest(), "body": body}
    if path.exists():
        old = json.loads(path.read_text(encoding="utf-8"))
        if old.get("sha256") == record["sha256"]:
            return Saved(path, False)
        stamp = str(old.get("fetched_at", "")).replace(":", "").replace("-", "")
        path.rename(folder / f"{symbol}.{stamp or 'old'}.json")
    path.write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")
    return Saved(path, True)


# ----- DB 적재 (ERD v2.39) -----

FILE_NAME = re.compile(r"^[0-9A-Z]{6}\.json$")   # 같은 날 앞서 받은 파일(종목.시각.json)은 넣지 않는다


class EtfPdfError(ValueError):
    pass


@dataclass(frozen=True)
class Item:
    code: str | None
    name: str
    shares: float | None
    value: float | None
    weight: float | None
    is_other: bool = False


@dataclass(frozen=True)
class Loaded:
    load_id: int
    etf: str
    base_date: dt.date
    source: str
    items: int
    new: bool               # 거짓이면 같은 파일을 이미 넣어 둠


def kis_items(c: Composition) -> list[Item]:
    """KIS 응답의 줄을 비중 큰 순으로. ETF 기본의 구성종목 수보다 적게 왔으면 남은 비중을 '기타' 한 줄로 (12/12 결정)."""
    items = [Item(x.code or None, x.name, None, x.value, x.weight)
             for x in sorted(c.components, key=lambda x: -(x.weight or 0))]
    if c.count is not None and c.count > len(items):
        rest = round(max(0.0, 100 - c.weight_sum), 4)
        items.append(Item(None, f"기타 ({c.count - len(items)}종목)", None, None, rest, True))
    return items


def _insert(conn, etf: str, day: dt.date, source: str, sha: str, items: list[Item], *, fetched_at=None,
            reported=None, nav=None, cu=None) -> Loaded:
    from . import audit
    old = conn.execute("select load_id from etf_pdf_loads where etf_symbol = %s and base_date = %s and source = %s"
                       " and file_sha256 = %s", (etf, day, source, sha)).fetchone()
    if old:
        return Loaded(old[0], etf, day, source, len(items), False)
    with conn.transaction():
        load_id = conn.execute(
            "insert into etf_pdf_loads (etf_symbol, base_date, source, file_sha256, fetched_at, reported_count, nav,"
            " cu_units, loaded_by) values (%s, %s, %s, %s, %s, %s, %s, %s, %s) returning load_id",
            (etf, day, source, sha, fetched_at, reported, nav, cu, audit.os_user())).fetchone()[0]
        with conn.cursor() as cur:
            cur.executemany("insert into etf_pdf_items (load_id, line_no, comp_code, comp_name, shares, value, weight,"
                            " is_other) values (%s, %s, %s, %s, %s, %s, %s, %s)",
                            [(load_id, i, it.code, it.name, it.shares, it.value, it.weight, it.is_other)
                             for i, it in enumerate(items, 1)])
        audit.record(conn, "ETF_PDF_LOAD", target=f"{etf} {day.isoformat()} {source}",
                     detail={"load_id": load_id, "items": len(items), "sha256": sha[:12]})
    return Loaded(load_id, etf, day, source, len(items), True)


def load_saved(conn, root: Path, day: dt.date, symbols=()) -> list[Loaded]:
    """`etf-pdf load`: 그날 `etf-pdf fetch`가 남긴 파일을 넣는다. 파일 해시가 기록과 다르면 넣지 않는다."""
    folder = root / day.isoformat()
    if not folder.is_dir():
        raise EtfPdfError(f"{folder}가 없어요. 먼저 etf-pdf fetch를 실행해 주세요.")
    out = []
    for path in sorted(p for p in folder.iterdir() if FILE_NAME.match(p.name)):
        sym = path.stem
        if symbols and sym not in symbols:
            continue
        rec = json.loads(path.read_text(encoding="utf-8"))
        body = rec.get("body") or {}
        payload = json.dumps(body, ensure_ascii=False, sort_keys=True, indent=1)
        if hashlib.sha256(payload.encode()).hexdigest() != rec.get("sha256"):
            raise EtfPdfError(f"{path}의 내용이 받은 때와 달라요 (해시 불일치). 다시 받아 주세요.")
        c = parse(sym, body)
        if not c.components:
            raise EtfPdfError(f"{sym}: 구성종목이 없는 응답이에요.")
        out.append(_insert(conn, sym, day, "KIS", rec["sha256"], kis_items(c),
                           fetched_at=dt.datetime.fromisoformat(rec["fetched_at"]) if rec.get("fetched_at") else None,
                           reported=c.count, nav=c.nav, cu=c.cu_units))
    if not out:
        raise EtfPdfError(f"{folder}에 넣을 파일이 없어요.")
    return out


# KRX 정보데이터시스템 [13108] PDF 내려받기의 머리글 (pykrx PDF: COMPST_ISU_CD·NM·CU1_SHRS, VALU_AMT, COMPST_RTO)
KRX_HEADERS = {"code": ("종목코드", "단축코드", "코드"), "name": ("구성종목명", "종목명"),
               "shares": ("주식수", "계약수", "수량"), "value": ("평가금액",), "weight": ("비중", "비율")}


def _find(header: list[str], keys) -> int | None:
    norm = [str(h or "").replace(" ", "") for h in header]
    for k in keys:
        for i, h in enumerate(norm):
            if k in h:
                return i
    return None


def _table(data: bytes, name: str) -> list[list]:
    if name.lower().endswith((".xlsx", ".xlsm")):
        import io

        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        return [list(r) for r in wb.worksheets[0].iter_rows(values_only=True)]
    import csv
    for enc in ("utf-8-sig", "cp949"):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise EtfPdfError("CSV 글자를 읽지 못했어요 (UTF-8, CP949 아님).")
    return list(csv.reader(text.splitlines()))


def parse_krx(data: bytes, name: str) -> list[Item]:
    """KRX [13108] PDF 엑셀·CSV의 줄. 머리글 줄은 앞 10줄 안에서 '종목명'이 있는 줄. 비중 열이 없으면 평가금액으로 계산."""
    rows = _table(data, name)
    head = next((i for i, r in enumerate(rows[:10]) if _find([str(x) for x in r], KRX_HEADERS["name"]) is not None), None)
    if head is None:
        raise EtfPdfError("머리글(구성종목명)을 찾지 못했어요. KRX [13108] PDF 화면에서 내려받은 파일인지 확인해 주세요.")
    header = [str(x or "") for x in rows[head]]
    col = {k: _find(header, v) for k, v in KRX_HEADERS.items()}
    if col["code"] == col["name"]:
        col["code"] = None
    if col["value"] is None and col["weight"] is None:
        raise EtfPdfError("평가금액이나 비중 열이 없어요.")
    items = []
    for r in rows[head + 1:]:
        def cell(k, r=r):
            return r[col[k]] if col[k] is not None and col[k] < len(r) else None
        nm = str(cell("name") or "").strip()
        if not nm:
            continue
        code = str(cell("code") or "").strip() or None
        items.append(Item(code, nm, _num(cell("shares")), _num(cell("value")), _num(cell("weight"))))
    if not items:
        raise EtfPdfError("구성종목 줄이 없어요.")
    if col["weight"] is None:
        total = sum(i.value or 0 for i in items)
        if total <= 0:
            raise EtfPdfError("평가금액 합이 0이라 비중을 셀 수 없어요.")
        items = [Item(i.code, i.name, i.shares, i.value, round((i.value or 0) / total * 100, 4)) for i in items]
    return sorted(items, key=lambda i: -(i.weight or 0))


def import_krx(conn, path: Path, etf: str, day: dt.date) -> Loaded:
    """`etf-pdf import`: 사용자가 KRX에서 내려받은 그날의 PDF 파일을 그 ETF·기준일의 전체 구성으로 넣는다."""
    if not re.fullmatch(r"[0-9A-Z]{6}", etf):
        raise EtfPdfError("ETF 종목코드는 6자리예요 (예: 069500).")
    data = path.read_bytes()
    items = parse_krx(data, path.name)
    return _insert(conn, etf, day, "KRX", hashlib.sha256(data).hexdigest(), items, reported=len(items))


def current(conn, etf: str, day: dt.date):
    """그날 또는 그 전 가장 가까운 기준일의 쓰는 적재와 줄: (load 행, [(code, name, shares, value, weight, is_other)])."""
    head = conn.execute("select load_id, base_date, source, reported_count, nav from etf_pdf_current_v"
                        " where etf_symbol = %s and base_date <= %s order by base_date desc limit 1", (etf, day)).fetchone()
    if not head:
        return None, []
    rows = conn.execute("select comp_code, comp_name, shares, value, weight, is_other from etf_pdf_items"
                        " where load_id = %s order by line_no", (head[0],)).fetchall()
    return head, rows
