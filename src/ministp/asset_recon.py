"""증권사 자산현황 맞춰 보기 (R-167).

단기금융·펀드처럼 증권사 Open API에 종목별 잔고가 없는 자산은 증권사 '투자계좌자산현황'(KIS CTRP6548R, HTS [0891] 계좌
자산비중 화면 아래 표와 같은 숫자)의 자산 종류별 합계로 원장과 맞춰 봐요. 증권사 숫자는 두 길로 받아요.

- 증권사 조회: 실전 계좌의 화면 서버가 증권사와 연결돼 있으면 버튼 하나로 받아요. KIS는 이 조회를 모의투자에 주지 않아요.
- 직접 입력: 증권사 화면(HTS 0891, 앱의 자산 화면)의 숫자를 옮겨 적어요. 모의투자 기간에는 이 길만 있어요.

한 번 맞춰 볼 때마다(계좌·기준일·회차) 자산 묶음마다 한 줄을 남겨요(asset_recons, 수정·삭제 금지). 원장 금액은 그때 원장이
가진 값이에요. 주식·채권·예수금은 종목별 잔고 대사(R-20)가 이미 맞추니 참고로만 보여요.
"""
import datetime as dt
from dataclasses import dataclass

from . import audit

GROUPS = ("STOCK", "BOND", "FUND", "ELS", "RP_NOTE", "BILL", "OTHER", "CASH", "TOTAL")
NAMES = {"STOCK": "주식", "BOND": "채권", "FUND": "펀드·MMF", "ELS": "ELS·DLS", "RP_NOTE": "RP·발행어음",
         "BILL": "CD·CP·전단채", "OTHER": "그 밖", "CASH": "예수금", "TOTAL": "합계"}
WORDS = {**{v: k for k, v in NAMES.items()}, "RP": "RP_NOTE", "발행어음": "RP_NOTE", "MMF": "FUND", "펀드": "FUND",
         "CP": "BILL", "CD": "BILL", "전단채": "BILL", "ELS": "ELS", "DLS": "ELS", "기타": "OTHER"}
# 원장과 맞춰 보는 묶음. ELS·그 밖은 원장에 없는 자산이라 원장 금액이 0이고, 증권사에 있으면 차이로 드러나요.
COMPARED = ("FUND", "RP_NOTE", "BILL", "ELS", "OTHER")
# 직접 입력할 때 받는 묶음 (화면의 칸 순서)
TYPED = ("RP_NOTE", "BILL", "FUND", "ELS", "OTHER")
TERM_GROUPS = {"RP": "RP_NOTE", "NOTE": "RP_NOTE", "BILL": "BILL", "MMF": "FUND"}
SOURCES = {"BROKER": "증권사 조회", "MANUAL": "직접 입력"}

# KIS 투자계좌자산현황조회 output1의 행 순서 (KIS Developers API 문서, 2026-12-21 확인). 행에 자산 이름이 없어 순서로만 알아요.
KIS_ROWS = {
    20: ("STOCK", "FUND", "OTHER", "BOND", "ELS", "OTHER", "OTHER", "RP_NOTE", "OTHER", "OTHER", "OTHER", "BILL",
         "BILL", "OTHER", "OTHER", "ELS", "OTHER", "CASH", "CASH", "TOTAL"),
    # 주식, 펀드/MMW, IMA, 채권, ELS/DLS, WRAP, 신탁, RP/발행어음, 해외주식, 해외채권, 금현물, CD/CP, 전자단기사채,
    # 타사상품, 외화전자단기사채, 외화 ELS/DLS, 외화, 예수금, 청약자예수금, 합계
    17: ("FUND", "OTHER", "BOND", "ELS", "OTHER", "OTHER", "RP_NOTE", "OTHER", "OTHER", "BILL", "BILL", "OTHER",
         "ELS", "OTHER", "CASH", "CASH", "TOTAL"),
    # 21번 계좌: 수익증권, IMA, 채권, ELS/DLS, WRAP, 신탁, RP, 외화RP, 해외채권, CD/CP, 전자단기사채, 외화전자단기사채,
    # 외화ELS/DLS, 외화평가금액, 예수금+CMA, 청약자예수금, 합계
}


class AssetReconError(ValueError):
    pass


def _won(v) -> int:
    try:
        return int(float(str(v or "0").replace(",", "").strip() or 0))
    except ValueError:
        raise AssetReconError(f"금액을 읽을 수 없어요: {v!r}") from None


def from_kis(output1: list[dict]) -> dict[str, int]:
    """KIS 응답의 output1(행 순서가 자산 종류) -> 묶음별 평가금액 합계."""
    order = KIS_ROWS.get(len(output1))
    if order is None:
        raise AssetReconError(f"증권사 자산현황이 {len(output1)}행이에요. 알고 있는 모양(20행, 17행)이 아니라 맞춰 보지 않았어요.")
    out = dict.fromkeys(GROUPS, 0)
    for group, row in zip(order, output1):
        out[group] += _won(row.get("evlu_amt"))
    return out


def parse_typed(pairs: dict[str, object]) -> dict[str, int]:
    """직접 입력한 값: {묶음 코드나 이름: 금액}. 빈 칸은 0이에요."""
    out = {}
    for key, value in pairs.items():
        group = key if key in NAMES else WORDS.get(str(key).strip())
        if group is None:
            raise AssetReconError(f"모르는 자산 묶음이에요: {key}. {', '.join(NAMES[g] for g in TYPED)} 가운데 하나예요")
        amount = _won(value)
        if amount < 0:
            raise AssetReconError(f"{NAMES[group]} 금액은 0 이상이에요")
        out[group] = out.get(group, 0) + amount
    return out


def ledger_amounts(conn, ledger) -> dict[str, int]:
    """맞춰 보는 묶음의 원장 금액: 단기금융 계약의 원금 + 미수이자(MMF는 평가금액)를 상품 유형으로 묶어요."""
    kinds = dict(conn.execute("select product_id, asset_type from term_products").fetchall())
    out = dict.fromkeys(COMPARED, 0)
    for h in ledger.term_holdings(open_only=True).values():
        out[TERM_GROUPS.get(kinds.get(h.product_id), "OTHER")] += h.value
    return out


def record(conn, account_id: str, day: dt.date, source: str, amounts: dict[str, int], ledger, by: str) -> int:
    """한 회차를 남기고 회차 번호를 돌려줘요. 원장 금액은 맞춰 보는 묶음에만 적어요."""
    if source not in SOURCES:
        raise AssetReconError(f"출처는 {', '.join(SOURCES)} 가운데 하나예요")
    if not amounts:
        raise AssetReconError("증권사 금액이 하나도 없어요")
    mine = ledger_amounts(conn, ledger)
    last = conn.execute("select coalesce(max(round_no), 0) from asset_recons where account_id = %s and base_date = %s",
                        (account_id, day)).fetchone()[0]
    with conn.cursor() as cur:
        cur.executemany(
            "insert into asset_recons (account_id, base_date, round_no, source, group_code, broker_amount,"
            " ledger_amount, created_by) values (%s, %s, %s, %s, %s, %s, %s, %s)",
            [(account_id, day, last + 1, source, g, amounts[g], mine.get(g), by) for g in GROUPS if g in amounts])
    audit.record(conn, "ASSET_RECON", account_id=account_id, target=f"{day:%Y%m%d}-{last + 1}",
                 detail={"source": source, **{g: amounts[g] for g in GROUPS if g in amounts}})
    return last + 1


@dataclass(frozen=True)
class Row:
    group: str
    broker: int
    ledger: int | None

    @property
    def name(self) -> str:
        return NAMES[self.group]

    @property
    def diff(self) -> int | None:
        return None if self.ledger is None else self.broker - self.ledger

    @property
    def verdict(self) -> str:
        if self.ledger is None:
            return "참고"
        return "일치" if self.diff == 0 else "차이"


@dataclass(frozen=True)
class Round:
    base_date: dt.date
    round_no: int
    source: str
    created_by: str
    rows: tuple[Row, ...]

    @property
    def gaps(self) -> tuple[Row, ...]:
        return tuple(r for r in self.rows if r.verdict == "차이")


def latest(conn, account_id: str, day: dt.date | None = None) -> Round | None:
    """그날(비우면 가장 최근 날)의 마지막 회차."""
    where, args = ("and base_date = %s", (account_id, day)) if day else ("", (account_id,))
    head = conn.execute(f"select base_date, round_no from asset_recons where account_id = %s {where}"
                        " order by base_date desc, round_no desc limit 1", args).fetchone()
    if head is None:
        return None
    rows = conn.execute("select group_code, broker_amount, ledger_amount, source, created_by from asset_recons"
                        " where account_id = %s and base_date = %s and round_no = %s",
                        (account_id, *head)).fetchall()
    order = {g: i for i, g in enumerate(GROUPS)}
    rows = sorted(rows, key=lambda r: order[r[0]])
    return Round(head[0], head[1], rows[0][3], rows[0][4],
                 tuple(Row(g, int(b), None if led is None else int(led)) for g, b, led, _, _ in rows))


def rounds(conn, account_id: str, start: dt.date, end: dt.date) -> list[tuple]:
    """기간의 회차 목록: (기준일, 회차, 출처, 입력자, 맞춰 본 묶음 수, 차이 묶음 수, 차이 합계)."""
    return conn.execute(
        "select base_date, round_no, min(source), min(created_by),"
        " count(*) filter (where ledger_amount is not null),"
        " count(*) filter (where ledger_amount is not null and broker_amount <> ledger_amount),"
        " coalesce(sum(broker_amount - ledger_amount) filter (where ledger_amount is not null), 0)"
        " from asset_recons where account_id = %s and base_date between %s and %s"
        " group by base_date, round_no order by base_date desc, round_no desc", (account_id, start, end)).fetchall()


def describe(r: Round) -> str:
    """한 줄 요약."""
    if not r.gaps:
        return f"{r.base_date} {r.round_no}회차({SOURCES[r.source]}): 단기금융·펀드 자산이 증권사와 같아요."
    return (f"{r.base_date} {r.round_no}회차({SOURCES[r.source]}): 증권사와 다른 묶음 {len(r.gaps)}개 — "
            + ", ".join(f"{g.name} {g.diff:+,}원" for g in r.gaps))


__all__ = ["COMPARED", "GROUPS", "NAMES", "SOURCES", "TYPED", "AssetReconError", "Round", "Row", "describe",
           "from_kis", "latest", "ledger_amounts", "parse_typed", "record", "rounds"]
