"""상품 유형과 묶음 (R-162, ERD v2.54): 증권 계좌가 담을 수 있는 자산 전부를 아홉 묶음으로 나눠요.

12/17 사용자 결정 "9묶음 그대로 확정": 계좌 총평가액에 들어가는 것은 모두 원장에 담는다. 묶음 번호는 화면 번호
STP-ABCD의 자산 자리(C)와 같아요(0은 전 자산 대표 화면).

- 묶음(asset group): 1 주식, 2 ETF·ETN, 3 채권, 4 펀드, 5 파생상품, 6 파생결합증권, 7 해외주식, 8 단기금융, 9 금현물.
- 상품 유형(asset type): 처리 규칙(수량 단위, 결제, 세금, 분개)이 갈리는 단위. 종목(instruments.asset_type)이 하나를 가져요.
- 주문 경로: API는 증권사 Open API로 주문·체결을 받고, BOOKED는 증권사 화면·지점에서 거래한 것을 원장에 등록해요
  (펀드·ELS·RP·발행어음·금현물 등은 한국투자증권 Open API에 주문이 없어요).
- 계좌 종류: 선물·옵션은 선물옵션 계좌, 금현물은 금현물 계좌를 따로 열어요. 나머지는 위탁종합 계좌예요.
- 단기금융(R-164): RP·발행어음·CP는 종목이 아니라 계약이에요. 상품(term_products)에 가입하고 이자가 쌓이다 상환돼요.
- 사용 여부(R-163에서 ETN 추가): 처리 규칙을 만든 유형만 종목으로 등록할 수 있어요(DB 트리거 `ministp_asset_type_in_use`). 유형을 하나씩
  구현할 때 마이그레이션이 사용으로 바꿔요.
- 예수금은 상품 유형이 아니라 계좌의 현금이에요. CMA는 계좌 속성이고 안의 RP·발행어음·MMF로 잡아요.
- 자산군(ASSET_CLASS, 목표 자산배분 R-122)은 법인이 정하는 다른 분류예요. 채권형 ETF는 상품 유형 ETF, 자산군 채권이에요.

아래 `GROUPS`·`TYPES`가 원본이고 DB 표 `asset_groups`·`asset_types`는 같은 값을 실어요. 시험이 둘이 같은지 확인해요.
"""
from dataclasses import dataclass

from .instruments import AssetType


@dataclass(frozen=True)
class AssetGroup:
    group_no: int
    name: str
    description: str


@dataclass(frozen=True)
class AssetTypeInfo:
    asset_type: AssetType
    group_no: int
    name: str
    order_route: str      # API(증권사 주문) | BOOKED(거래 등록)
    account_type: str     # GENERAL(위탁종합) | FUTOPT(선물옵션) | GOLD(금현물)
    in_use: bool
    description: str
    master_groups: tuple[str, ...] = ()   # 종목 마스터(KIS)의 증권그룹 구분 코드 가운데 이 유형인 것


ORDER_ROUTES = {"API": "증권사 주문", "BOOKED": "거래 등록"}
ACCOUNT_TYPES = {"GENERAL": "위탁종합", "FUTOPT": "선물옵션", "GOLD": "금현물"}
OPEN_ACCOUNT_TYPES = frozenset({"GENERAL"})     # 지금 계좌를 열 수 있는 종류 (나머지는 그 자산을 구현할 때)

GROUPS: tuple[AssetGroup, ...] = (
    AssetGroup(1, "주식", "국내 상장 주식(보통주·우선주)과 리츠·인프라 같은 상장 투자회사"),
    AssetGroup(2, "ETF·ETN", "국내 상장 ETF와 ETN"),
    AssetGroup(3, "채권", "장내·장외·해외 채권 (거래 방식과 통화는 종목 속성)"),
    AssetGroup(4, "펀드", "공모펀드 수익증권"),
    AssetGroup(5, "파생상품", "선물·옵션 (선물옵션 계좌)"),
    AssetGroup(6, "파생결합증권", "ELS·DLS·ELB·DLB와 ELW"),
    AssetGroup(7, "해외주식", "해외 상장 주식과 해외 ETF (외화)"),
    AssetGroup(8, "단기금융", "RP·발행어음·MMF·CP·전단채·CD (예금처럼 쓰는 상품)"),
    AssetGroup(9, "금현물", "KRX 금현물 (금현물 계좌)"),
)

T = AssetType
TYPES: tuple[AssetTypeInfo, ...] = (
    AssetTypeInfo(T.STOCK, 1, "주식", "API", "GENERAL", True, "보통주·우선주·리츠. 매도할 때 증권거래세가 붙어요",
                  ("ST", "RT", "MF", "SC", "IF")),   # R-163: 리츠·증권투자회사·선박투자회사·인프라도 주식
    AssetTypeInfo(T.ETF, 2, "ETF", "API", "GENERAL", True, "상장지수펀드. 매도할 때 거래세가 없어요", ("EF",)),
    AssetTypeInfo(T.ETN, 2, "ETN", "API", "GENERAL", True, "상장지수증권. 증권사가 발행한 채무증권이라 FVPL만", ("EN",)),
    AssetTypeInfo(T.BOND, 3, "채권", "API", "GENERAL", True, "장내 채권은 증권사 주문, 장외·해외 채권은 등록"),
    AssetTypeInfo(T.FUND, 4, "펀드", "BOOKED", "GENERAL", False, "수량은 좌, 가격은 1,000좌당 기준가. 환매 대금은 펀드마다 T+2~T+8"),
    AssetTypeInfo(T.FUTURE, 5, "선물", "API", "FUTOPT", False, "계약 수 × 승수. 증거금과 매일 정산"),
    AssetTypeInfo(T.OPTION, 5, "옵션", "API", "FUTOPT", False, "계약 수 × 승수. 프리미엄을 주고받아요"),
    AssetTypeInfo(T.ELS, 6, "ELS·DLS", "BOOKED", "GENERAL", False, "청약하고 발행일에 확정. 평가가격은 증권사 제공가"),
    AssetTypeInfo(T.ELW, 6, "ELW", "API", "GENERAL", False, "주식워런트증권. 거래소에서 주식처럼 사고팔아요", ("EW",)),
    AssetTypeInfo(T.GSTOCK, 7, "해외주식", "API", "GENERAL", False, "외화 예수금·환전·환율 평가가 함께 필요해요"),
    AssetTypeInfo(T.RP, 8, "RP", "BOOKED", "GENERAL", True, "환매조건부채권. 약정 이율로 이자가 쌓여요"),
    AssetTypeInfo(T.NOTE, 8, "발행어음", "BOOKED", "GENERAL", True, "증권사가 발행한 어음. 약정 이율로 이자가 쌓여요"),
    AssetTypeInfo(T.MMF, 8, "MMF", "BOOKED", "GENERAL", True, "머니마켓펀드. 좌수와 1,000좌당 기준가로 평가해요(R-167)"),
    AssetTypeInfo(T.BILL, 8, "CP·전단채·CD", "BOOKED", "GENERAL", True, "할인해서 사고 만기에 액면을 받아요"),
    AssetTypeInfo(T.GOLD, 9, "금현물", "BOOKED", "GOLD", False, "1g 단위, 당일 결제. 금융상품이 아니라 원가 기준"),
)
del T

_BY_TYPE = {t.asset_type: t for t in TYPES}
_BY_GROUP = {g.group_no: g for g in GROUPS}


def info(asset_type: AssetType | str) -> AssetTypeInfo:
    return _BY_TYPE[AssetType(asset_type)]


def group(group_no: int) -> AssetGroup:
    return _BY_GROUP[group_no]


def group_of(asset_type: AssetType | str) -> AssetGroup:
    return _BY_GROUP[info(asset_type).group_no]


def master_groups(asset_type: AssetType | str) -> tuple[str, ...]:
    """종목 마스터의 증권그룹 구분 가운데 이 상품 유형인 것 (대조 R-91·마스터에서 등록 R-115)."""
    return info(asset_type).master_groups


def asset_of_group(sec_group: str) -> AssetType | None:
    """증권그룹 구분 -> 사용 중인 상품 유형 (원장이 다루지 않는 구분이면 None)."""
    return next((t.asset_type for t in TYPES if t.in_use and sec_group in t.master_groups), None)


def in_use() -> tuple[AssetType, ...]:
    return tuple(t.asset_type for t in TYPES if t.in_use)


CONTRACT_GROUPS = frozenset({8})   # R-164: 단기금융은 종목이 아니라 계약(가입·이자·상환)으로 다뤄요


def instrument_types() -> tuple[AssetType, ...]:
    """종목(instruments)으로 등록하는 사용 중 유형: 거래 규칙(asset_rules)이 있어요. 단기금융은 계약이라 빠져요."""
    return tuple(t.asset_type for t in TYPES if t.in_use and t.group_no not in CONTRACT_GROUPS)


def term_types() -> tuple[AssetType, ...]:
    """단기금융 계약으로 다루는 사용 중 유형 (R-164: RP·발행어음·CP·전단채·CD, R-167: MMF)."""
    return tuple(t.asset_type for t in TYPES if t.in_use and t.group_no in CONTRACT_GROUPS)


def group_rows() -> list[tuple]:
    """DB 표 asset_groups와 같은 모양의 행 (group_no, name, description)."""
    return [(g.group_no, g.name, g.description) for g in GROUPS]


def type_rows() -> list[tuple]:
    """DB 표 asset_types와 같은 모양의 행 (asset_type, group_no, name, order_route, account_type, in_use, description,
    master_groups)."""
    return [(t.asset_type.value, t.group_no, t.name, t.order_route, t.account_type, t.in_use, t.description,
             list(t.master_groups)) for t in TYPES]
