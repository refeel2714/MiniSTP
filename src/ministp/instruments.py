from dataclasses import dataclass
from enum import StrEnum


class Market(StrEnum):
    KOSPI = "KOSPI"
    KOSDAQ = "KOSDAQ"
    KRX_BOND = "KRX_BOND"      # KRX 일반채권시장 (R-133)


class AssetType(StrEnum):
    STOCK = "STOCK"
    ETF = "ETF"
    BOND = "BOND"              # 장내 채권: 수량은 액면 금액(원), 가격은 액면 10,000원당 원 (R-133)


@dataclass(frozen=True)
class Instrument:
    symbol: str
    name: str
    market: Market
    asset_type: AssetType
