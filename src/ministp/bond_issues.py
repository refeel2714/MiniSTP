"""채권 종목 등록과 조회 (R-134, ERD v2.39). 계산은 `bonds`, 여기는 DB에 넣고 읽는 일만 해요.

- 등록은 한 트랜잭션: 종목 테이블(자산 유형 BOND, 시장 KRX_BOND) + 발행 조건 한 행 + 현금흐름표 + 감사 로그.
  현금흐름표가 발행 조건과 맞지 않으면 아무것도 넣지 않아요.
- 행은 고치지 않아요. 조건을 잘못 넣었으면 사유와 함께 같은 종목번호로 다시 등록하고(다음 버전), 가장 나중 버전을 써요.
- 읽을 때마다 저장된 현금흐름표를 발행 조건에서 다시 만든 값과 견줘요. 다르면 그 종목은 쓰지 않고 오류를 내요
  (저장된 표가 손상됐거나 계산 규칙이 바뀐 것이라, 틀린 경과이자로 전표를 만드는 것보다 멈추는 쪽이 안전해요).
"""
import datetime as dt
from decimal import Decimal
from fractions import Fraction

import psycopg

from . import audit
from .bonds import BondError, BondIssue, Cashflow, build_cashflows, cashflow_problems
from .instruments import AssetType, Market

STORED_PLACES = Decimal("0.0000000001")     # bond_cashflows.interest numeric(18, 10)


def _stored(x: Fraction) -> Decimal:
    """표에 넣는 값: 소수 10자리에서 버림. 정상 기간의 이자는 정확히 들어가고 짧은 첫 기간만 잘려요."""
    return (Decimal(x.numerator) / Decimal(x.denominator)).quantize(STORED_PLACES, rounding="ROUND_DOWN")


def latest_version(conn: psycopg.Connection, isin: str) -> int:
    return conn.execute("select coalesce(max(version), 0) from bond_issues where isin = %s", (isin,)).fetchone()[0]


def register(conn: psycopg.Connection, issue: BondIssue, source: str, by: str, reason: str = "") -> int:
    """채권 종목을 등록하고 버전을 돌려줘요. 이미 있는 종목번호면 사유가 있어야 하고 다음 버전이 돼요."""
    flows = build_cashflows(issue)                       # 조건 확인 포함
    problems = cashflow_problems(issue, flows)
    if problems:
        raise BondError(f"{issue.isin} 현금흐름표가 발행 조건과 맞지 않아요: " + "; ".join(problems))
    if not source.strip() or not by.strip():
        raise BondError("출처와 등록한 사람을 적어 주세요")
    with conn.transaction():
        found = conn.execute("select name, market, asset_type from instruments where symbol = %s", (issue.isin,)).fetchone()
        if found is None:
            conn.execute("insert into instruments (symbol, name, market, asset_type) values (%s, %s, %s, %s)",
                         (issue.isin, issue.name, Market.KRX_BOND.value, AssetType.BOND.value))
        elif found[2] != AssetType.BOND.value:
            raise BondError(f"{issue.isin}은 이미 채권이 아닌 종목({found[2]})으로 등록돼 있어요")
        version = latest_version(conn, issue.isin) + 1
        if version > 1:
            if not reason.strip():
                raise BondError(f"{issue.isin}은 이미 등록된 종목이에요. 조건을 바로잡으려면 사유를 적어 주세요")
            if load(conn, issue.isin)[0] == issue:
                raise BondError(f"{issue.isin}의 지금 조건과 같아서 다시 등록하지 않았어요")
            if issue.name != found[0]:
                raise BondError(f"종목명은 바꾸지 못해요(종목 테이블은 고치지 않아요): {found[0]}")
        conn.execute(
            "insert into bond_issues (isin, version, name, bond_class, issue_date, maturity_date, coupon_rate,"
            " interest_months, interest_type, day_count, inflation_linked, source, reason, created_by)"
            " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (issue.isin, version, issue.name, issue.bond_class, issue.issue_date, issue.maturity, issue.coupon_rate,
             issue.interest_months, issue.interest_type, issue.day_count, issue.inflation_linked, source.strip(),
             reason.strip(), by.strip()))
        with conn.cursor() as cur:
            cur.executemany(
                "insert into bond_cashflows (isin, version, seq, period_start, period_end, interest, principal)"
                " values (%s, %s, %s, %s, %s, %s, %s)",
                [(issue.isin, version, f.seq, f.period_start, f.period_end, _stored(f.interest), _stored(f.principal))
                 for f in flows])
        audit.record(conn, "BOND_ISSUE", target=issue.isin,
                     detail={"version": version, "name": issue.name, "issue_date": issue.issue_date.isoformat(),
                             "maturity": issue.maturity.isoformat(), "coupon_rate": str(issue.coupon_rate),
                             "interest_months": issue.interest_months, "source": source.strip(),
                             "reason": reason.strip() or None, "cashflows": len(flows)})
    return version


def load(conn: psycopg.Connection, isin: str) -> tuple[BondIssue, tuple[Cashflow, ...]]:
    """종목의 가장 나중 버전과 현금흐름표. 저장된 표가 조건에서 다시 만든 표와 다르면 오류예요."""
    row = conn.execute(
        "select isin, name, issue_date, maturity_date, coupon_rate, interest_months, interest_type, day_count,"
        " bond_class, inflation_linked, version from bond_issues where isin = %s order by version desc limit 1",
        (isin,)).fetchone()
    if row is None:
        raise BondError(f"등록되지 않은 채권 종목이에요: {isin}")
    issue, version = BondIssue(*row[:10]), row[10]
    flows = build_cashflows(issue)
    stored = conn.execute(
        "select seq, period_start, period_end, interest, principal from bond_cashflows"
        " where isin = %s and version = %s order by seq", (isin, version)).fetchall()
    built = [(f.seq, f.period_start, f.period_end, _stored(f.interest), _stored(f.principal)) for f in flows]
    if [tuple(r) for r in stored] != built:
        raise BondError(f"{isin} v{version}: 저장된 현금흐름표가 발행 조건에서 다시 만든 표와 달라요. 이 종목은 쓰지 않아요")
    return issue, flows


def load_all(conn: psycopg.Connection) -> dict[str, tuple[BondIssue, tuple[Cashflow, ...]]]:
    """등록된 모든 채권 종목 (종목번호 순)."""
    return {isin: load(conn, isin) for (isin,) in
            conn.execute("select distinct isin from bond_issues order by isin").fetchall()}


def history(conn: psycopg.Connection, isin: str) -> list[tuple]:
    """버전 이력: (버전, 표면이율, 발행일, 만기일, 출처, 사유, 등록한 사람, 기록 시각)."""
    return conn.execute(
        "select version, coupon_rate, issue_date, maturity_date, source, reason, created_by, created_at"
        " from bond_issues where isin = %s order by version", (isin,)).fetchall()


def parse_date(text: str) -> dt.date:
    """8자리(20290610)나 ISO(2029-06-10) 날짜."""
    t = text.strip()
    try:
        return dt.datetime.strptime(t, "%Y%m%d").date() if len(t) == 8 and t.isdigit() else dt.date.fromisoformat(t)
    except ValueError:
        raise BondError(f"날짜는 8자리(YYYYMMDD)로 적어 주세요: {text}") from None
