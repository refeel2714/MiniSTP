"""자산별 거래 규칙 (R-133, ERD v2.39): 수량 단위, 가격이 뜻하는 수량, 결제 주기를 자산 유형마다 적용시작일과 함께 둬요.

주식만 있을 때는 "수량 = 주, 금액 = 수량 × 가격, 결제 = T+2"가 코드 곳곳에 암묵적으로 있었어요. 채권은 수량이
액면 금액(1,000원 단위)이고 가격이 액면 10,000원당 원이며 당일 결제라서, 그 셋을 자산 유형의 규칙으로 꺼내요.
수익증권(좌수, 1,000좌당 기준가)·파생(계약, 승수)도 같은 자리에 행을 더해요.

- 규칙은 **매매일** 기준으로 골라요(결제 주기 R-11과 같은 방식). 규칙이 바뀌어도 지난 체결의 금액은 변하지 않아요.
- 아래 `RULES`가 원본이고 DB 표 `asset_rules`는 같은 값을 화면·조회용으로 실어요. 시험이 둘이 같은지 확인해요.
- 주식·ETF 행은 지금 동작 그대로예요(수량 1주 단위, 가격 1주당, T+2).
"""
import bisect
import datetime as dt
from dataclasses import dataclass
from decimal import Decimal

from .instruments import AssetType
from .money import truncate_won


class AssetRuleError(ValueError):
    """주문·체결의 수량이나 가격이 그 자산의 거래 규칙에 맞지 않아요."""


@dataclass(frozen=True)
class AssetRule:
    asset_type: AssetType
    effective_from: dt.date
    qty_unit: int          # 수량의 최소 단위: 주식 1(주), 채권 1,000(액면 원)
    price_base: int        # 가격 하나가 값을 매기는 수량: 주식 1(주), 채권 10,000(액면 원)
    settle_days: int       # 결제 주기: 매매일 + n영업일
    qty_name: str          # 화면에 적는 수량 이름
    note: str = ""

    def check_qty(self, qty: int) -> None:
        if qty <= 0 or qty % self.qty_unit:
            raise AssetRuleError(f"{self.qty_name}은 {self.qty_unit:,} 단위의 양수여야 해요: {qty:,}")

    def amount(self, qty: int, price: Decimal | int) -> int:
        """체결금액 = 수량 × 가격 ÷ 가격 기준 수량, 원 미만 절사."""
        return truncate_won(Decimal(qty) * Decimal(price) / self.price_base)


_MIN = dt.date(1900, 1, 1)      # '처음부터'. DB 표의 적용시작일과 같은 값
RULES: tuple[AssetRule, ...] = (
    AssetRule(AssetType.STOCK, _MIN, 1, 1, 2, "주식 수", "국내 주식 현물: 1주 단위, T+2 결제 (R-11)"),
    AssetRule(AssetType.ETF, _MIN, 1, 1, 2, "주식 수", "ETF: 1주 단위, T+2 결제 (R-11)"),
    AssetRule(AssetType.ETN, _MIN, 1, 1, 2, "주식 수", "ETN: 1주 단위, T+2 결제 (R-163)"),
    AssetRule(AssetType.BOND, _MIN, 1_000, 10_000, 0, "액면",
              "KRX 일반채권시장: 액면 1,000원 단위, 가격은 액면 10,000원당 원, 당일 결제 (R-133)"),
)


def rule_for(asset_type: AssetType, trade_date: dt.date | None = None, rules: tuple[AssetRule, ...] = RULES) -> AssetRule:
    """매매일에 적용 중인 그 자산 유형의 규칙. 날짜를 비우면 가장 나중 규칙."""
    mine = sorted((r for r in rules if r.asset_type is asset_type), key=lambda r: r.effective_from)
    if not mine:
        raise LookupError(f"{asset_type} 자산의 거래 규칙이 없어요")
    if trade_date is None:
        return mine[-1]
    i = bisect.bisect_right([r.effective_from for r in mine], trade_date) - 1
    if i < 0:
        raise LookupError(f"{trade_date}에 적용 중인 {asset_type} 거래 규칙이 없어요")
    return mine[i]


def table(rules: tuple[AssetRule, ...] = RULES) -> list[tuple]:
    """DB 표 asset_rules와 같은 모양의 행 (asset_type, effective_from, qty_unit, price_base, settle_days, qty_name, note)."""
    return [(r.asset_type.value, r.effective_from, r.qty_unit, r.price_base,
             r.settle_days, r.qty_name, r.note) for r in rules]
