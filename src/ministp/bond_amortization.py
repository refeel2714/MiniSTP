"""채권의 유효이자율과 상각후원가 (R-143): 상각후원가(AC)·FVOCI 장부의 이자수익을 정하는 계산.

돈이 아니라 계산만 있어요(원장·DB를 모름). 장부가 종목을 들고 있는 한 덩어리를 `EirBasis`로 나타내요:
기준일(`start`)에 경과이자를 포함한 장부금액(`cost`)으로 액면(`face`)을 들고 있고, 그때 남은 현금흐름을 그 금액으로
할인하는 이율이 유효이자율(`rate`, 연 %)이에요. 더 사면 그날의 장부금액에 새 매수 금액을 더해 유효이자율을 다시
구하고(이동평균과 같은 생각), 팔면 비율대로 줄이고 이율은 그대로 둬요.

이자수익은 날마다 더하지 않고 누적 목표로 정해요(R-136과 같은 방식): 기준일부터 그날까지의 이자수익 =
(그날 끝의 남은 현금흐름 현재가치 + 그동안 받은 돈) − 기준일의 장부금액. 그래서 며칠을 건너뛰어도 끝수가 쌓이지 않고,
만기까지 들면 이자수익의 합이 정확히 (받은 돈 − 치른 돈)이 돼요.

할인은 연 복리, 날수 ÷ 365예요: 현재가치 = 금액 ÷ (1 + 이율)^(날수 ÷ 365).
"""
import datetime as dt
from dataclasses import dataclass
from decimal import ROUND_FLOOR, ROUND_HALF_EVEN, Context, Decimal

from .bonds import BondError, Cashflow, coupon_amount, principal_amount

_CTX = Context(prec=40)
RATE_PLACES = Decimal("0.000001")      # 유효이자율은 연 %의 소수 여섯째 자리까지
_LOW, _HIGH = Decimal("-90"), Decimal("1000")


def _cash(flow: Cashflow, face: int) -> int:
    return coupon_amount(flow, face) + principal_amount(flow, face)


def present_value(flows: tuple[Cashflow, ...], face: int, at: dt.date, rate: Decimal) -> Decimal:
    """`at` 뒤에 받을 현금흐름(약정 지급일이 `at`보다 뒤)의 `at` 현재가치. `rate`는 연 %."""
    base = _CTX.add(Decimal(1), _CTX.divide(Decimal(rate), Decimal(100)))
    total = Decimal(0)
    for f in flows:
        if f.period_end > at:
            years = _CTX.divide(Decimal((f.period_end - at).days), Decimal(365))
            total = _CTX.add(total, _CTX.divide(Decimal(_cash(f, face)), _CTX.power(base, years)))
    return total


def effective_rate(flows: tuple[Cashflow, ...], face: int, at: dt.date, cost: int, clamp: bool = False) -> Decimal:
    """`at`에 경과이자를 포함해 `cost`를 치르고 액면 `face`를 만기까지 들 때의 유효이자율 (연 %, 소수 여섯 자리).
    이분법이라 같은 입력이면 언제나 같은 값이에요. 범위 밖이면 `BondError`인데, `clamp`면 범위의 끝 값을 돌려줘요:
    이미 원장에 있는 체결을 장부에 나눌 때는 멈추지 않아야 하니까요(그런 주문은 주문 전 확인이 먼저 막아요, R-145)."""
    if clamp and face > 0 and cost <= 0:
        return _HIGH
    if cost <= 0 or face <= 0:
        raise BondError("유효이자율을 구하려면 장부금액과 액면이 0보다 커야 해요")
    if not any(f.period_end > at for f in flows):
        raise BondError(f"{at}에는 남은 현금흐름이 없어 유효이자율을 구하지 못해요")
    low, high = _LOW, _HIGH
    if clamp and cost <= present_value(flows, face, at, high):
        return _HIGH
    if clamp and cost >= present_value(flows, face, at, low):
        return _LOW
    if not present_value(flows, face, at, high) < cost < present_value(flows, face, at, low):
        raise BondError(f"유효이자율이 범위({_LOW}% ~ {_HIGH}%) 밖이에요: 장부금액 {cost:,}원, 액면 {face:,}원")
    for _ in range(80):                 # 값이 클수록 현재가치가 작아져요
        mid = _CTX.divide(_CTX.add(low, high), Decimal(2))
        if present_value(flows, face, at, mid) > cost:
            low = mid
        else:
            high = mid
    return _CTX.divide(_CTX.add(low, high), Decimal(2)).quantize(RATE_PLACES, rounding=ROUND_HALF_EVEN)


@dataclass(frozen=True)
class EirBasis:
    """한 장부가 한 종목을 든 덩어리의 상각 기준: `start`에 장부금액 `cost`(경과이자 포함)로 액면 `face`."""
    face: int
    cost: int
    start: dt.date
    rate: Decimal            # 유효이자율, 연 %

    def received(self, flows: tuple[Cashflow, ...], day: dt.date) -> int:
        """기준일 뒤 `day`(포함) 다음 날까지 약정 지급일이 온 이자·원금의 합."""
        return sum(_cash(f, self.face) for f in flows if self.start < f.period_end <= day + dt.timedelta(days=1))

    def income_through(self, flows: tuple[Cashflow, ...], day: dt.date) -> int:
        """기준일부터 `day`(포함)까지의 유효이자 수익의 누적 목표. 기준일 전날이면 0, 만기 뒤에는 (받은 돈 − 장부금액)."""
        if day < self.start:
            return 0
        after = day + dt.timedelta(days=1)
        left = present_value(flows, self.face, after, self.rate).to_integral_value(rounding=ROUND_FLOOR)
        if not any(f.period_end > after for f in flows):
            left = Decimal(0)
        return int(left) + self.received(flows, day) - self.cost

    def carrying(self, flows: tuple[Cashflow, ...], day: dt.date) -> int:
        """`day` 끝의 장부금액 (경과이자 포함): 기준 장부금액 + 그동안의 이자수익 − 그동안 약정 지급일이 온 돈."""
        return self.cost + self.income_through(flows, day) - self.received(flows, day)


def start_basis(flows: tuple[Cashflow, ...], face: int, at: dt.date, cost: int, clamp: bool = False) -> EirBasis:
    return EirBasis(face, cost, at, effective_rate(flows, face, at, cost, clamp))


def add_to(basis: EirBasis | None, flows: tuple[Cashflow, ...], face: int, at: dt.date, cost: int,
           clamp: bool = False) -> EirBasis:
    """`at`에 액면 `face`를 `cost`(경과이자 포함)에 더 사요. 그 전날 끝의 장부금액에 더해 유효이자율을 다시 구해요."""
    if basis is None or not basis.face:
        return start_basis(flows, face, at, cost, clamp)
    held = basis.carrying(flows, at - dt.timedelta(days=1))
    return start_basis(flows, basis.face + face, at, held + cost, clamp)


def reduce(basis: EirBasis, flows: tuple[Cashflow, ...], face: int, at: dt.date) -> tuple[EirBasis | None, int]:
    """`at`에 액면 `face`를 덜어요(매도). (남은 덩어리, 덜어 낸 몫의 장부금액)을 돌려줘요. 남은 몫의 장부금액은
    원 미만을 버리고 유효이자율은 그대로예요. 다 덜면 남은 덩어리는 None."""
    if face <= 0 or face > basis.face:
        raise BondError(f"덜어 낼 액면이 보유 액면을 넘어요: {face:,} > {basis.face:,}")
    held = basis.carrying(flows, at - dt.timedelta(days=1))
    left_face = basis.face - face
    left_cost = held * left_face // basis.face
    left = EirBasis(left_face, left_cost, at, basis.rate) if left_face else None
    return left, held - left_cost
