"""Commission and transaction taxes (spec R-20~22). Rates live in data, not code paths."""
import bisect
import datetime as dt
from dataclasses import dataclass, replace
from decimal import Decimal

from .instruments import AssetType, Instrument, Market
from .money import truncate_won


@dataclass(frozen=True)
class TradeCosts:
    commission: int
    tx_tax: int
    rural_tax: int

    @property
    def taxes(self) -> int:
        return self.tx_tax + self.rural_tax


DIVIDEND_INCOME_TAX, DIVIDEND_LOCAL_TAX = Decimal("0.14"), Decimal("0.014")


def dividend_withholding(gross: int) -> int:
    """R-23: 배당소득세 14% + 지방소득세 1.4%, each truncated to the won on its own."""
    return truncate_won(gross * DIVIDEND_INCOME_TAX) + truncate_won(gross * DIVIDEND_LOCAL_TAX)


@dataclass(frozen=True)
class FeeSchedule:
    commission_rate: Decimal
    # (market, asset_type) -> (증권거래세율, 농어촌특별세율), sell side only
    sell_tax_rates: dict[tuple[Market, AssetType], tuple[Decimal, Decimal]]
    # 수수료 절사 단위(원). 1 = 원 미만 절사, 10 = 10원 미만 절사 (R-20)
    commission_unit: int = 1
    # 계좌별 수수료율 (R-111): (적용시작일, 수수료율, 절사 단위), 날짜순. 첫 행 전에는 위 기본값.
    commission_rules: tuple[tuple[dt.date, Decimal, int], ...] = ()

    @classmethod
    def spec_v1(cls) -> "FeeSchedule":
        """Rates from spec v1.0 (2026-01-01 세율, 가상 수수료 0.015%)."""
        zero = (Decimal("0"), Decimal("0"))
        return cls(
            commission_rate=Decimal("0.00015"),
            sell_tax_rates={
                (Market.KOSPI, AssetType.STOCK): (Decimal("0.0005"), Decimal("0.0015")),
                (Market.KOSDAQ, AssetType.STOCK): (Decimal("0.0020"), Decimal("0")),
                (Market.KOSPI, AssetType.ETF): zero,
                (Market.KOSDAQ, AssetType.ETF): zero,
            },
        )

    @classmethod
    def kis_paper(cls) -> "FeeSchedule":
        """KIS 모의계좌 실측 (2026-11-18): 수수료 10원 미만 절사. 요율 0.015%는 아직 가정값."""
        return replace(cls.spec_v1(), commission_unit=10)

    def with_rules(self, rules) -> "FeeSchedule":
        """The same schedule with these account rules (sorted by date; the base rate applies before the first)."""
        rules = tuple(sorted((d, Decimal(r), int(u)) for d, r, u in rules))
        if len({d for d, _, _ in rules}) != len(rules):
            raise ValueError("one commission rule per effective date")
        return replace(self, commission_rules=rules)

    def commission_on(self, day: dt.date | None) -> tuple[Decimal, int]:
        """(수수료율, 절사 단위) in force on `day`, the trade date. None = the base rate."""
        if day is None or not self.commission_rules:
            return self.commission_rate, self.commission_unit
        i = bisect.bisect_right([d for d, _, _ in self.commission_rules], day) - 1
        if i < 0:
            return self.commission_rate, self.commission_unit
        return self.commission_rules[i][1], self.commission_rules[i][2]

    def on(self, day: dt.date) -> "FeeSchedule":
        """A flat schedule with the rate in force on `day` (for estimates and screens)."""
        rate, unit = self.commission_on(day)
        return replace(self, commission_rate=rate, commission_unit=unit, commission_rules=())

    def costs(self, instrument: Instrument, is_sell: bool, gross: int, day: dt.date | None = None) -> TradeCosts:
        """`day` is the trade date: an account rule in force then sets the commission (R-111)."""
        rate, unit = self.commission_on(day)
        commission = truncate_won(gross * rate)
        commission -= commission % unit
        if not is_sell:
            return TradeCosts(commission, 0, 0)
        tx_rate, rural_rate = self.sell_tax_rates[(instrument.market, instrument.asset_type)]
        # 각각 따로 계산, 각각 절사 (R-21)
        return TradeCosts(commission, truncate_won(gross * tx_rate), truncate_won(gross * rural_rate))
