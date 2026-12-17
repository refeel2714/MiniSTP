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
    # R-162 (12/17 사용자 확정): 증권 계좌가 담을 수 있는 상품 유형 전부. 묶음(화면 번호의 자산 자리)과 사용 여부는
    # asset_catalog.TYPES에 있어요. 아래는 아직 사용 전이라 종목으로 등록할 수 없어요(DB 트리거가 막아요).
    ETN = "ETN"                # 상장지수증권 (묶음 2)
    FUND = "FUND"              # 공모펀드 수익증권 (묶음 4)
    FUTURE = "FUTURE"          # 선물 (묶음 5, 선물옵션 계좌)
    OPTION = "OPTION"          # 옵션 (묶음 5, 선물옵션 계좌)
    ELS = "ELS"                # ELS·DLS·ELB·DLB (묶음 6)
    ELW = "ELW"                # 주식워런트증권 (묶음 6)
    GSTOCK = "GSTOCK"          # 해외주식·해외 ETF (묶음 7)
    RP = "RP"                  # 환매조건부채권 (묶음 8)
    NOTE = "NOTE"              # 발행어음 (묶음 8)
    MMF = "MMF"                # 머니마켓펀드 (묶음 8)
    BILL = "BILL"              # CP·전단채·CD (묶음 8)
    GOLD = "GOLD"              # KRX 금현물 (묶음 9, 금현물 계좌)


@dataclass(frozen=True)
class Instrument:
    symbol: str
    name: str
    market: Market
    asset_type: AssetType
