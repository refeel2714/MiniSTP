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
