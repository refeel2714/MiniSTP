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


# R-23 v2 (v1.80, 2026-12-05 리뷰 결함 8): 계좌의 주인은 법인이에요(D9). 내국법인에게 지급할 때 법인세를 원천징수하는
# 소득은 이자소득과 투자신탁의 이익뿐이라(법인세법 73조 1항), 주식 현금배당은 떼지 않고 ETF 분배금(투자신탁의 이익)만
# 법인세 14% + 지방소득세 1.4%(법인세분의 10% 특별징수)를 떼요. 개인 기준 15.4%를 모든 배당에 떼던 v1을 대신해요.
# 세액은 입금 이벤트에 금액으로 남으므로 이 규칙을 바꿔도 이미 기록한 입금은 재생할 때 달라지지 않아요.
WITHHELD_ASSET_TYPES = frozenset({AssetType.ETF})


def dividend_withholding(gross: int, asset_type: AssetType) -> int:
    """R-23 v2: 법인이 받는 현금배당·분배금에서 지급할 때 떼는 세금의 기본값. 주식 배당은 0, ETF 분배금은
    법인세 14% + 지방소득세 1.4%를 각각 원 미만 절사. 실제로 뗀 금액이 다르면 `dividend pay --tax`로 적어요
    (분배금 중 과세 대상이 아닌 부분이 있으면 실제 세액이 더 적어요)."""
    if asset_type not in WITHHELD_ASSET_TYPES:
        return 0
    return truncate_won(gross * DIVIDEND_INCOME_TAX) + truncate_won(gross * DIVIDEND_LOCAL_TAX)


# 세율이 바뀐 날 (R-21, v1.77): (적용시작일, {(시장, 자산 유형): (증권거래세율, 농어촌특별세율)}), 날짜순.
# 법이 바뀌면 여기에 한 줄을 더해요. 아래 `spec_v1`의 기본 세율(2026-01-01 시행)을 고치면 이미 기록한 매도의
# 세금이 재생할 때 달라져 저장된 전표와 어긋나고, 모든 명령이 멈춰요(원장 무결성 점검). 세율표에 없는 조합은
# 그 전 세율 그대로예요. 매매일(체결일)이 적용시작일 이후인 매도부터 새 세율이에요.
SELL_TAX_CHANGES: tuple[tuple[dt.date, dict], ...] = ()


@dataclass(frozen=True)
class FeeSchedule:
    commission_rate: Decimal
    # (market, asset_type) -> (증권거래세율, 농어촌특별세율), sell side only. 첫 세율 변경 전의 세율.
    sell_tax_rates: dict[tuple[Market, AssetType], tuple[Decimal, Decimal]]
    # 수수료 절사 단위(원). 1 = 원 미만 절사, 10 = 10원 미만 절사 (R-20)
    commission_unit: int = 1
    # 계좌별 수수료율 (R-111): (적용시작일, 수수료율, 절사 단위), 날짜순. 첫 행 전에는 위 기본값.
    commission_rules: tuple[tuple[dt.date, Decimal, int], ...] = ()
    # 세율 변경 이력 (R-21): (적용시작일, 바뀐 세율표), 날짜순. 첫 행 전에는 위 sell_tax_rates.
    sell_tax_rules: tuple[tuple[dt.date, dict], ...] = ()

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
                (Market.KOSPI, AssetType.ETN): zero,          # R-163: ETN 매도에는 거래세가 없어요
                (Market.KOSDAQ, AssetType.ETN): zero,
                (Market.KRX_BOND, AssetType.BOND): zero,      # R-133: 채권 매도에는 거래세가 없어요
            },
        ).with_tax_rules(SELL_TAX_CHANGES)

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

    def with_tax_rules(self, rules) -> "FeeSchedule":
        """The same schedule with these dated tax tables (sorted by date; one table per effective date)."""
        rules = tuple(sorted(((d, dict(t)) for d, t in rules), key=lambda r: r[0]))
        if len({d for d, _ in rules}) != len(rules):
            raise ValueError("one tax table per effective date")
        return replace(self, sell_tax_rules=rules)

    def sell_tax_on(self, day: dt.date | None) -> dict[tuple[Market, AssetType], tuple[Decimal, Decimal]]:
        """세율표 in force on `day`, the trade date: the base table with every change up to that day laid over it.
        None = the newest table (estimates with no date)."""
        table = dict(self.sell_tax_rates)
        for since, changed in self.sell_tax_rules:
            if day is not None and since > day:
                break
            table.update(changed)
        return table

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
        return replace(self, commission_rate=rate, commission_unit=unit, commission_rules=(),
                       sell_tax_rates=self.sell_tax_on(day), sell_tax_rules=())

    def costs(self, instrument: Instrument, is_sell: bool, gross: int, day: dt.date | None = None) -> TradeCosts:
        """`day` is the trade date: an account rule in force then sets the commission (R-111), and the
        tax table in force then sets the taxes (R-21)."""
        rate, unit = self.commission_on(day)
        commission = truncate_won(gross * rate)
        commission -= commission % unit
        if not is_sell:
            return TradeCosts(commission, 0, 0)
        tx_rate, rural_rate = self.sell_tax_on(day)[(instrument.market, instrument.asset_type)]
        # 각각 따로 계산, 각각 절사 (R-21)
        return TradeCosts(commission, truncate_won(gross * tx_rate), truncate_won(gross * rural_rate))
