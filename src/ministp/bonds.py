"""채권 종목, 현금흐름표, 경과이자 (R-134, ERD v2.39). 장내 국고채 이표채부터.

채권은 종목이 자기 현금흐름표를 가져요. 발행 조건(발행일·만기일·표면이율·이자 주기)에서 회차별 이자 기간과
액면 10,000원당 이자·원금을 만들고, 경과이자·매일의 이자 발생·이자 지급·만기 상환이 모두 이 표에서 계산돼요.

- 금액 단위: 표의 이자·원금은 **액면 10,000원당** 값(가격과 같은 기준)이고 분수로 정확히 들고 있어요. 보유 액면에
  곱한 뒤에만 원 미만을 절사해요.
- 일수: 실제일수 ÷ 그 이자 기간의 실제일수(국고채 관행). 기간은 [시작일, 끝일)이고 끝일이 약정 지급일이에요.
- 경과이자: 직전 이자지급일부터 결제일 **전날**까지. 결제일부터는 산 사람의 이자예요.
- 이자 발생의 누적 목표: 기간 시작일부터 그날(포함)까지. 기간 마지막 날의 누적은 회차 이자와 정확히 같아요
  (하루치를 따로 절사하지 않으니 끝수가 쌓이지 않아요).
- 실제 지급일(휴일이면 다음 영업일)은 표에 넣지 않아요. 몇 년 뒤의 휴장일은 아직 모르니, 지급 예정을 만들 때
  영업일 달력으로 정해요(`pay_date`).
- 지금 받는 종목: 고정금리 이표채, 만기 일시 상환, 물가연동 아님. 그 밖의 조건은 등록에서 거절해요(조용히
  틀린 현금흐름을 만들지 않으려고).
"""
import datetime as dt
import math
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction

from .calendar import BusinessCalendar

PRICE_BASE = 10_000            # 가격과 현금흐름표의 기준 액면 (원)
FACE_UNIT = 1_000              # 수량 단위 (액면 원)
INTEREST_TYPES = ("COUPON",)   # 이표채만. 할인채(DISCOUNT)·복리채(COMPOUND)는 뒤에
DAY_COUNTS = ("ACT_ACT",)      # 실제일수 ÷ 이자 기간의 실제일수
BOND_CLASSES = ("KTB",)        # 국고채권
INTEREST_MONTHS = (1, 3, 6, 12)


class BondError(ValueError):
    """채권 종목의 조건이나 요청이 규칙에 맞지 않아요 (R-134)."""


@dataclass(frozen=True)
class BondIssue:
    isin: str
    name: str
    issue_date: dt.date
    maturity: dt.date
    coupon_rate: Decimal            # 표면이율, 연 % (3.250)
    interest_months: int = 6        # 이자 지급 주기 (개월)
    interest_type: str = "COUPON"
    day_count: str = "ACT_ACT"
    bond_class: str = "KTB"
    inflation_linked: bool = False

    def __post_init__(self):
        object.__setattr__(self, "coupon_rate", Decimal(str(self.coupon_rate)))

    @property
    def per_year(self) -> int:
        return 12 // self.interest_months

    @property
    def period_interest(self) -> Fraction:
        """정상 이자 기간 한 번의 이자, 액면 10,000원당."""
        return Fraction(self.coupon_rate) * PRICE_BASE / 100 / self.per_year


@dataclass(frozen=True)
class Cashflow:
    seq: int                   # 회차 (1부터)
    period_start: dt.date      # 이자 기간 시작일 (포함)
    period_end: dt.date        # 이자 기간 끝일 = 약정 지급일 (불포함)
    interest: Fraction         # 액면 10,000원당 이자
    principal: Fraction        # 액면 10,000원당 원금 (마지막 회차만 10,000)

    @property
    def days(self) -> int:
        return (self.period_end - self.period_start).days


def check_issue(issue: BondIssue) -> None:
    """등록할 수 있는 조건인지. 받지 않는 조건은 여기서 거절해요."""
    if len(issue.isin) != 12 or not issue.isin.isalnum() or not issue.isin.isupper():
        raise BondError(f"종목번호는 ISIN 12자리(영문 대문자·숫자)예요: {issue.isin!r}")
    if not issue.name.strip():
        raise BondError("종목명이 비어 있어요")
    if issue.maturity <= issue.issue_date:
        raise BondError(f"만기일 {issue.maturity}은 발행일 {issue.issue_date} 뒤여야 해요")
    if not issue.coupon_rate.is_finite() or not Decimal(0) < issue.coupon_rate < Decimal(30):
        raise BondError(f"표면이율은 0보다 크고 30% 미만이에요: {issue.coupon_rate}")
    if issue.coupon_rate.as_tuple().exponent < -4:
        raise BondError(f"표면이율은 소수 넷째 자리까지예요: {issue.coupon_rate}")
    if issue.interest_months not in INTEREST_MONTHS:
        raise BondError(f"이자 지급 주기는 {INTEREST_MONTHS}개월 가운데 하나예요: {issue.interest_months}")
    if issue.interest_type not in INTEREST_TYPES:
        raise BondError(f"지금은 이표채({', '.join(INTEREST_TYPES)})만 받아요: {issue.interest_type}")
    if issue.day_count not in DAY_COUNTS:
        raise BondError(f"일수 계산 기준은 {', '.join(DAY_COUNTS)}만 받아요: {issue.day_count}")
    if issue.bond_class not in BOND_CLASSES:
        raise BondError(f"지금은 국고채({', '.join(BOND_CLASSES)})만 받아요: {issue.bond_class}")
    if issue.inflation_linked:
        raise BondError("물가연동국고채는 원금이 물가지수로 바뀌어서 아직 받지 않아요")


def _back(anchor: dt.date, months: int) -> dt.date:
    """`anchor`에서 `months`개월 앞의 같은 날. 그 달에 그 날이 없으면 그 달의 마지막 날(월말 지급 채권)."""
    idx = anchor.year * 12 + anchor.month - 1 - months
    y, m = divmod(idx, 12)
    last = (dt.date(y + (m == 11), (m + 1) % 12 + 1, 1) - dt.timedelta(days=1)).day
    return dt.date(y, m + 1, min(anchor.day, last))


def build_cashflows(issue: BondIssue) -> tuple[Cashflow, ...]:
    """발행 조건에서 현금흐름표를 만들어요. 약정 지급일은 만기일에서 이자 주기만큼씩 거슬러 올라가 정하고(만기일의
    날짜를 기준으로 해서 월말 지급도 어긋나지 않아요), 첫 기간이 정상 기간보다 짧으면 이자를 일수 비율로 줄여요."""
    check_issue(issue)
    ends, k = [], 0
    while True:
        end = _back(issue.maturity, issue.interest_months * k)
        if end <= issue.issue_date:
            break
        ends.append(end)
        k += 1
    ends.reverse()
    flows = []
    for i, end in enumerate(ends):
        start = issue.issue_date if i == 0 else ends[i - 1]
        nominal_start = _back(issue.maturity, issue.interest_months * (len(ends) - i))
        interest = issue.period_interest
        if start != nominal_start:      # 짧은 첫 기간: 정상 기간 일수에 대한 실제 일수 비율
            interest = interest * (end - start).days / (end - nominal_start).days
        flows.append(Cashflow(i + 1, start, end, interest, Fraction(PRICE_BASE if end == issue.maturity else 0)))
    return tuple(flows)


def cashflow_problems(issue: BondIssue, flows: tuple[Cashflow, ...]) -> list[str]:
    """현금흐름표가 발행 조건과 맞는지. 문제가 없으면 빈 목록이에요. 등록 전과 원장이 읽을 때 둘 다 확인해요."""
    out = []
    if not flows:
        return ["현금흐름이 한 줄도 없어요"]
    if flows[0].period_start != issue.issue_date:
        out.append(f"첫 이자 기간이 발행일 {issue.issue_date}에서 시작하지 않아요: {flows[0].period_start}")
    if flows[-1].period_end != issue.maturity:
        out.append(f"마지막 지급일이 만기일 {issue.maturity}이 아니에요: {flows[-1].period_end}")
    for i, f in enumerate(flows):
        if f.seq != i + 1:
            out.append(f"회차가 1부터 차례대로가 아니에요: {i + 1}번째 줄이 {f.seq}회차")
        if f.days <= 0:
            out.append(f"{f.seq}회차의 이자 기간이 비어 있어요: {f.period_start} ~ {f.period_end}")
        if i and f.period_start != flows[i - 1].period_end:
            out.append(f"{f.seq}회차가 앞 회차의 끝 {flows[i - 1].period_end}에서 이어지지 않아요: {f.period_start}")
        if f.interest <= 0:
            out.append(f"{f.seq}회차의 이자가 0 이하예요")
        if f.principal != (PRICE_BASE if i == len(flows) - 1 else 0):
            out.append(f"{f.seq}회차의 원금이 만기 일시 상환과 달라요: {float(f.principal):,.2f}")
        if i and f.interest != issue.period_interest:     # 첫 기간만 짧을 수 있어요
            out.append(f"{f.seq}회차의 이자 {float(f.interest):,.4f}가 표면이율과 달라요 (정상 {float(issue.period_interest):,.4f})")
    if flows[0].interest > issue.period_interest:
        out.append(f"1회차의 이자 {float(flows[0].interest):,.4f}가 정상 기간 이자보다 커요")
    return out


def check_face(face: int) -> None:
    if face <= 0 or face % FACE_UNIT:
        raise BondError(f"액면은 {FACE_UNIT:,}원 단위의 양수예요: {face:,}")


def period_on(flows: tuple[Cashflow, ...], day: dt.date) -> Cashflow:
    """`day`가 들어 있는 이자 기간 [시작일, 끝일). 발행 전이거나 만기일부터는 없어요."""
    for f in flows:
        if f.period_start <= day < f.period_end:
            return f
    raise BondError(f"{day}는 이자 기간 밖이에요 ({flows[0].period_start} ~ {flows[-1].period_end} 전날)")


def coupon_amount(flow: Cashflow, face: int) -> int:
    """그 회차에 액면 `face`가 받는 세전 이자, 원 미만 절사."""
    check_face(face)
    return math.floor(Fraction(face) * flow.interest / PRICE_BASE)


def principal_amount(flow: Cashflow, face: int) -> int:
    check_face(face)
    return math.floor(Fraction(face) * flow.principal / PRICE_BASE)


def accrued_interest(flows: tuple[Cashflow, ...], face: int, settle_date: dt.date) -> int:
    """경과이자: 직전 이자지급일부터 결제일 전날까지의 이자, 원 미만 절사. 이자지급일에 결제하면 0이에요."""
    check_face(face)
    f = period_on(flows, settle_date)
    return math.floor(Fraction(face) * f.interest * (settle_date - f.period_start).days / (PRICE_BASE * f.days))


def accrued_through(flows: tuple[Cashflow, ...], face: int, day: dt.date) -> int:
    """이자 발생의 누적 목표: `day`가 든 이자 기간의 시작일부터 그날(포함)까지의 이자, 원 미만 절사.
    기간 마지막 날에는 그 회차의 이자(`coupon_amount`)와 같아요."""
    check_face(face)
    f = period_on(flows, day)
    return math.floor(Fraction(face) * f.interest * ((day - f.period_start).days + 1) / (PRICE_BASE * f.days))


def trade_amount(face: int, price: Decimal | int | str) -> int:
    """체결금액 = 액면 × 가격 ÷ 10,000, 원 미만 절사. 가격은 액면 10,000원당 원이고 경과이자를 포함해요."""
    check_face(face)
    price = Decimal(str(price))
    if not price.is_finite() or price <= 0:
        raise BondError(f"가격은 0보다 커야 해요: {price}")
    return math.floor(Fraction(face) * Fraction(price) / PRICE_BASE)


def remaining_years(issue: BondIssue, day: dt.date) -> Fraction:
    """잔존만기(년): `day`부터 만기일까지 일수 ÷ 365. 화면에 보이는 값이고, 호가단위 구간은 `tick_size`가 달력으로 세요."""
    return Fraction((issue.maturity - day).days, 365)


# KRX 일반채권시장 호가가격단위: (잔존만기 년 미만, 호가단위 원). 10년 이상은 1원.
TICKS: tuple[tuple[int, Decimal], ...] = ((2, Decimal("0.1")), (10, Decimal("0.5")))
LONG_TICK = Decimal(1)


def tick_size(issue: BondIssue, day: dt.date) -> Decimal:
    """그날 그 종목의 호가단위. 잔존만기 2년 미만 0.1원, 2년 이상 10년 미만 0.5원, 10년 이상 1원.
    '2년 미만'은 달력으로 세요: 만기일의 2년 전 같은 날이 지났으면 2년 미만이에요(윤년에 하루 어긋나지 않게)."""
    return next((tick for below, tick in TICKS if _back(issue.maturity, 12 * below) < day), LONG_TICK)


def check_price(issue: BondIssue, day: dt.date, price: Decimal | int | str) -> Decimal:
    """가격이 그날 호가단위에 맞는지 확인하고 Decimal로 돌려줘요."""
    price = Decimal(str(price))
    tick = tick_size(issue, day)
    if not price.is_finite() or price <= 0 or price % tick:
        raise BondError(f"{issue.name} 가격은 호가단위 {tick}원에 맞는 양수여야 해요: {price}")
    return price


def pay_date(flow: Cashflow, calendar: BusinessCalendar) -> dt.date:
    """실제 지급일: 약정 지급일이 영업일이 아니면 다음 영업일. 그 해 휴장일이 아직 달력에 없으면 달력이 오류를 내요."""
    day = flow.period_end
    return day if calendar.is_business_day(day) else calendar.add_business_days(day, 1)
