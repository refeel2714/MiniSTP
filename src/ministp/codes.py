"""공통코드 (ERD v2.1): code values and their Korean names in one place.

The schema and the program are full of short codes (`SUSPENDED`, `BREAK`,
`FEE_DIFF`, `VALUATION_REVERSAL` ...). Their names used to live in people's heads
and in scattered comments. `code_groups` and `common_codes` hold them, and
`check()` proves that the table has not drifted from what the database and the
program really use:

* a column with a CHECK list allows exactly the codes of its group;
* a code the program defines (an enum, the event classes) has a row;
* every value actually stored in a group's column has a name.

Codes that the ledger itself references stay in their own tables: 계정과목 is
`accounts_chart`, tied to every journal line by a foreign key. A common code is
a label, and nothing breaks when its name changes. That is the line between the two.

A code is never deleted (old rows still carry it): it is renamed or switched off.
Groups marked `fixed` belong to the program, so only their names can be changed.
"""
import re
from dataclasses import dataclass

import psycopg
from psycopg import sql

from . import audit
from .master import GROUPS as MASTER_GROUPS
from .ops import OpsError

GROUP_ID_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,39}$")


@dataclass(frozen=True)
class CodeGroup:
    group_id: str
    name: str
    description: str
    used_by: str | None                      # table.column that stores these codes, if one does
    codes: tuple[tuple[str, str, str], ...]  # (code, name, description)
    fixed: bool = True                       # the program defines the codes; only names change


# The codes a new database gets (`init_schema`). An existing one gets the same rows from the migrations:
# 0002 inserted the codes of ERD v2.1, 0003 the three of the day close (v2.2), 0004 the three audit groups (v2.3),
# 0005 the dividend codes and two groups (v2.4), 0006 the cash movement codes (v2.5),
# 0007 the adjustment codes and their reasons (v2.6), 0008 the market master groups and match results (v2.7),
# 0009 the approval groups (v2.9), 0010 two status codes (v2.10), 0011 the ERP export groups and actions (v2.11),
# 0012 the close check states (v2.12), 0014 the company audit actions (v2.14), 0015 one more (v2.15),
# 0016 the investment limit measures and the guide actions (v2.16), 0017 one more measure (v2.17),
# 0023 the institution groups and actions (v2.23).
# 0026 the disclosure groups and actions (v2.26).
# 0033 two mapping actions (v2.33), 0035·0036 the strategy and AI groups and actions (v2.35, v2.36).
# 0039 the bond market, asset type and three bond groups (v2.39).
# 0045 the rebalance groups and actions (v2.45), 0046 the journal master actions (v2.46).
# 0047 the ETF composition source group and its load action (v2.47).
# 0049 the five announcement groups and the rule action (v2.49).
# 0054 the order route group, twelve asset types and two account types (v2.54).
SEED: tuple[CodeGroup, ...] = (
    CodeGroup("ACCOUNT_STATUS", "계좌 상태", "위탁계좌의 상태. 정상 계좌만 주문을 받아요 (R-39).",
              "account_status_history.status", (
                  ("OPEN", "정상", "주문, 결제, 마감, 대사를 모두 해요"),
                  ("SUSPENDED", "거래정지", "새 주문만 막고 결제, 마감, 대사는 계속해요"),
                  ("CLOSED", "해지", "잔고가 0일 때만 가능하고 다시 열지 않아요"))),
    CodeGroup("ACCOUNT_ENV", "계좌 환경", "증권사 모의투자 계좌인지 실전 계좌인지.", "trading_accounts.env", (
        ("PAPER", "모의투자", "Phase 4 전까지는 모의투자만 등록해요"),
        ("LIVE", "실전", "실계좌. 이중 잠금을 풀어야 주문이 나가요"))),
    CodeGroup("ACCOUNT_TYPE", "계좌 유형", "위탁계좌의 종류.", "trading_accounts.account_type", (
        ("GENERAL", "위탁종합", "국내 주식·ETF 현물을 거래하는 일반 위탁계좌"),
        ("FUTOPT", "선물옵션", "선물·옵션을 거래하는 계좌. 위탁종합과 따로 열어요 (R-162)"),
        ("GOLD", "금현물", "KRX 금현물을 거래하는 계좌. 위탁종합과 따로 열어요 (R-162)"))),
    CodeGroup("BROKER", "증권사", "주문을 내고 잔고를 받아 오는 증권사.", "trading_accounts.broker", (
        ("KIS", "한국투자증권", "KIS Developers Open API"),)),
    CodeGroup("MARKET", "시장", "종목이 상장된 시장.", "instruments.market", (
        ("KOSPI", "유가증권시장", ""),
        ("KOSDAQ", "코스닥시장", ""),
        ("KRX_BOND", "일반채권시장", "KRX 장내 채권시장. 당일 결제예요 (R-133)"))),
    CodeGroup("ASSET_TYPE", "자산 유형", "종목의 종류. 매도 세율이 여기서 갈려요.", "instruments.asset_type", (
        ("STOCK", "주식", "매도할 때 증권거래세와 농어촌특별세가 붙어요"),
        ("ETF", "상장지수펀드", "매도할 때 거래세가 없어요"),
        ("BOND", "채권", "수량은 액면 금액, 가격은 액면 10,000원당 원이에요. 거래세가 없어요 (R-133)"),
        # 0054 (v2.54, R-162): 증권 계좌가 담을 수 있는 나머지 상품 유형. 사용 여부는 asset_types.in_use
        ("ETN", "ETN", "상장지수증권. 묶음 2 ETF·ETN (R-162)"),
        ("FUND", "펀드", "공모펀드 수익증권. 묶음 4 (R-162)"),
        ("FUTURE", "선물", "선물옵션 계좌. 묶음 5 파생상품 (R-162)"),
        ("OPTION", "옵션", "선물옵션 계좌. 묶음 5 파생상품 (R-162)"),
        ("ELS", "ELS·DLS", "ELS·DLS·ELB·DLB. 묶음 6 파생결합증권 (R-162)"),
        ("ELW", "ELW", "주식워런트증권. 묶음 6 파생결합증권 (R-162)"),
        ("GSTOCK", "해외주식", "해외주식·해외 ETF. 묶음 7 (R-162)"),
        ("RP", "RP", "환매조건부채권. 묶음 8 단기금융 (R-162)"),
        ("NOTE", "발행어음", "묶음 8 단기금융 (R-162)"),
        ("MMF", "MMF", "머니마켓펀드. 묶음 8 단기금융 (R-162)"),
        ("BILL", "CP·전단채·CD", "묶음 8 단기금융 (R-162)"),
        ("GOLD", "금현물", "KRX 금현물, 금현물 계좌. 묶음 9 (R-162)"))),
    CodeGroup("ORDER_ROUTE", "주문 경로", "상품 유형마다 거래가 원장에 들어오는 길 (R-162).", "asset_types.order_route", (
        ("API", "증권사 주문", "증권사 Open API로 주문하고 체결을 받아요"),
        ("BOOKED", "거래 등록", "증권사 화면·지점에서 거래한 것을 원장에 등록해요 (Open API에 주문이 없는 상품)"))),
    CodeGroup("ORDER_SIDE", "매매 구분", "주문과 체결의 방향.", "oms_orders.side", (
        ("BUY", "매수", ""),
        ("SELL", "매도", ""))),
    CodeGroup("ORDER_ACK", "주문 접수 결과", "증권사가 주문을 받았는지.", "oms_order_acks.outcome", (
        ("ACCEPTED", "접수", "증권사 주문번호가 있어요"),
        ("REJECTED", "거부", "증권사가 받지 않았어요. 사유는 응답 내용에 남아요"))),
    CodeGroup("ORDER_STATUS", "주문 상태", "주문 하나가 거치는 상태 (주문·체결 화면).", None, (
        ("NEW", "신규", "주문 의도를 저장했고 아직 증권사에 내지 않았어요"),
        ("SUBMITTED", "접수", "증권사가 받았어요"),
        ("PARTIALLY_FILLED", "부분체결", ""),
        ("FILLED", "체결완료", ""),
        ("CANCEL_PENDING", "취소 중", "취소를 냈고 결과를 기다려요"),
        ("CANCELED", "취소", ""),
        ("REJECTED", "거부", ""),
        ("REPLACED", "정정", ""))),
    CodeGroup("ORDER_REJECT", "주문 전 검증 거부 사유", "주문을 내기 전에 시스템이 막는 이유 (R-36~39).", None, (
        ("KILL_SWITCH", "킬 스위치", "킬 스위치가 켜져 있어 모든 주문을 막아요"),
        ("ACCOUNT_NOT_OPEN", "정상 계좌 아님", "정지·해지 계좌는 주문을 받지 않아요 (R-39)"),
        ("NOT_BUSINESS_DAY", "영업일 아님", "휴장일에는 주문을 내지 않아요 (R-38)"),
        ("BAD_QTY", "수량 오류", "수량은 1주 이상"),
        ("BAD_TICK", "호가단위 오류", "가격이 호가단위에 맞지 않아요 (R-38)"),
        ("MAX_ORDER_VALUE", "1회 주문 한도 초과", ""),
        ("SHORT_SELL", "매도가능수량 초과", "공매도 금지 (R-36)"),
        ("INSUFFICIENT_CASH", "주문가능금액 부족", ""),
        ("NO_PRICE", "기준 단가 없음", "지정가·최근 종가·마스터 기준가가 모두 없어요"),
        ("SYMBOL_HALTED", "거래정지 종목", "종목 마스터에 거래정지로 나와 있어요 (R-115)"))),
    CodeGroup("RECON_STATUS", "대사 결과", "원장 값과 증권사 값을 맞춰 본 결과.", "recon_results.status", (
        ("MATCH", "일치", ""),
        ("BREAK", "불일치", "원인을 판단해 해결 행을 남겨야 무오류일이 돼요 (R-74)"),
        ("RESOLVED", "해결", "불일치 행을 고치지 않고 판단 행을 덧붙여요"))),
    CodeGroup("RECON_ITEM", "대사 항목", "무엇을 맞춰 보는지.", "recon_results.item", (
        ("CASH_D0", "예수금", "오늘 쓸 수 있는 예수금"),
        ("CASH_PROJECTED", "결제 후 예수금", "미결제 체결이 모두 결제된 뒤의 예수금"),
        ("POSITION_QTY", "보유수량", "종목별"),
        ("BOOK_COST", "장부금액", "종목별 매입금액"),
        ("EXEC_QTY", "체결수량", "장중 대사: 그날 체결된 수량"),
        ("BOND_FACE", "채권 보유 액면", "종목별 (R-142)"),
        ("BOND_EXEC_FACE", "채권 체결 액면", "그날 체결된 액면 (R-142)"))),
    CodeGroup("RECON_CAUSE", "대사 불일치 원인", "불일치의 원인 분류 (R-73). 최종 판단은 사람이 해요.",
              "recon_results.cause_code", (
                  ("MISSING_EXEC", "체결 누락", "원장에 없는 체결이 증권사에 있어요"),
                  ("FEE_DIFF", "수수료 차이", ""),
                  ("TAX_DIFF", "세금 차이", ""),
                  ("ROUNDING", "단수 차이", "건별 계산과 합산 계산의 1원 단위 차이 (R-22)"),
                  ("CORP_ACTION", "권리 발생", "배당, 증자, 분할 같은 권리 반영 시점 차이"),
                  ("TIMING", "시점 차이", "조회 시점이 달라 생긴 차이"),
                  ("UNKNOWN", "원인 미상", "이 원인이 남아 있으면 무오류일이 아니에요"))),
    CodeGroup("SNAPSHOT_KIND", "증권사 응답 종류", "증권사 응답 원본을 받은 계기.", "broker_snapshots.kind", (
        ("OPENING_BALANCE", "시작 잔고", "원장을 열 때 받은 잔고"),
        ("DAILY_RECON", "일일 대사", "장 마감 뒤 대사에 쓴 잔고"),
        ("INTRADAY_RECON", "장중 대사", "장중에 체결을 맞춰 본 응답"),
        ("FILL_NOTICE", "체결통보", "실시간 체결통보 원본"),
        ("INTRADAY_PRICE", "장중 현재가", "보유·미체결 종목의 장중 현재가 (R-68)"),
        ("CANCEL_REQUEST", "취소 요청", "증권사가 받아들인 주문 취소 요청 (R-45)"),
        ("INDEX_QUOTE", "업종지수", "코스피·코스닥·코스피200 현재지수 (R-119, 화면용)"),
        ("PRICE_MOVE", "급등락", "전일 대비 기준선을 새로 넘은 현재가 (R-121, 알림용)"))),
    CodeGroup("EVENT_TYPE", "원장 이벤트 유형", "원장에 쌓이는 이벤트의 종류. 모든 기록의 원천이에요.",
              "ledger_events.event_type", (
                  ("DepositEvent", "입금", "본사 자금 입금"),
                  ("OpeningPositionEvent", "시작 보유", "원장을 열 때 이미 가지고 있던 종목"),
                  ("ExecutionEvent", "체결", "매수·매도 체결"),
                  ("SettlementEvent", "결제", "체결 대금이 예수금에 반영되는 날"),
                  ("RevaluationEvent", "평가", "종가로 다시 평가"),
                  ("NavEvent", "순자산", "하루의 순자산 산출"),
                  ("CostCorrectionEvent", "장부금액 정정", "옛 매도원가 규칙이 남긴 끝전 정정 (R-32 v2)"),
                  ("LateExecutionEvent", "마감 후 체결", "마감한 날의 체결을 열린 날에 정정으로 기록"),
                  ("DayClosedEvent", "일 마감", "이 날짜까지 장부를 마감"),
                  ("DividendAccrualEvent", "배당 인식", "받을 배당을 미수배당금으로 인식"),
                  ("DividendPaymentEvent", "배당 입금", "배당금이 세금을 떼고 예수금으로 들어옴"),
                  ("DividendCancelEvent", "배당 인식 취소", "취소된 권리의 인식을 되돌림"),
                  ("WithdrawalEvent", "출금", "본사 자금 출금"),
                  ("TransferOutEvent", "대체 출금", "같은 고객의 다른 계좌로 보냄"),
                  ("TransferInEvent", "대체 입금", "같은 고객의 다른 계좌에서 받음"),
                  ("AdjustmentEvent", "수동 조정", "원장이 계산할 수 없는 예수금 변동을 사유와 함께 기록"),
                  ("AdjustmentCancelEvent", "수동 조정 취소", "조정을 반대 전표로 되돌림"),
                  ("ShareChangeEvent", "수량 변경 권리", "분할·병합, 무상증자·주식배당으로 보유 수량만 바뀜 (R-126)"),
                  ("BookCashMoveEvent", "장부 간 자금 대체", "같은 계좌의 장부 사이에 예치금을 옮김, 계좌 전표 없음 (R-120)"),
                  ("BondExecutionEvent", "채권 체결", "채권 매수·매도 체결. 수량은 액면, 체결금액에 경과이자 포함 (R-135)"),
                  ("BondAccrualEvent", "채권 이자 발생", "그날까지의 이자를 미수수익으로 인식 (R-136)"),
                  ("BondCouponEvent", "채권 이자 지급", "이표 이자가 세금을 떼고 예치금으로 들어옴 (R-137)"),
                  ("BondRedemptionEvent", "채권 만기 상환", "만기에 원금을 받고 보유가 끝남 (R-138)"),
                  ("TermPlacementEvent", "단기금융 가입", "RP·발행어음·CP 가입·추가 입금 (R-164)"),
                  ("TermRateEvent", "약정 이율 변경", "수시 RP의 이율이 바뀐 날, 전표 없음 (R-164)"),
                  ("TermAccrualEvent", "단기금융 이자 발생", "그날까지의 이자를 미수수익으로 인식 (R-164)"),
                  ("TermRedemptionEvent", "단기금융 상환", "만기 상환·해지·일부 출금·이자 수령, MMF 환매 (R-164·R-167)"),
                  ("TermPriceEvent", "MMF 기준가 반영", "MMF 평가금액과 장부금액의 차이를 평가조정으로 (R-167)"))),
    CodeGroup("JOURNAL_KIND", "전표 유형", "분개 전표가 만들어진 이유.", "journal_entries.kind", (
        ("DEPOSIT", "입금", ""),
        ("OPENING", "시작 보유", ""),
        ("EXECUTION", "체결", "체결일에 미수금·미지급금으로 인식"),
        ("SETTLEMENT", "결제", "결제일에 예수금으로 정리"),
        ("VALUATION", "평가", "종가 평가손익"),
        ("VALUATION_REVERSAL", "평가 환입", "전일 평가분을 되돌림"),
        ("COST_CORRECTION", "장부금액 정정", "매도원가 규칙 v2로 남은 끝전 정정 (R-32)"),
        ("LATE_EXECUTION", "마감 후 체결", "마감한 날의 체결을 열린 날 전표로 인식 (정정)"),
        ("DIVIDEND_ACCRUAL", "배당 인식", "미수배당금과 배당금수익(ETF는 분배금수익)으로 인식"),
        ("DIVIDEND", "배당 입금", "지급일에 증권예치금과 선납세금(원천징수)으로 정리"),
        ("DIVIDEND_CANCEL", "배당 인식 취소", "취소된 권리의 인식을 되돌림"),
        ("WITHDRAWAL", "출금", ""),
        ("TRANSFER_OUT", "대체 출금", "다른 계좌로 보낸 돈"),
        ("TRANSFER_IN", "대체 입금", "다른 계좌에서 받은 돈"),
        ("ADJUSTMENT", "수동 조정", "사유 코드가 정한 계정으로 기록"),
        ("ADJUSTMENT_CANCEL", "수동 조정 취소", "조정 전표의 반대 전표"),
        ("BOOK_CASH_MOVE", "장부 간 자금 대체", "장부별 원장에만, 보내는 장부와 받는 장부의 전표 한 쌍"),
        ("BOOK_COST_MOVE", "병합 장부금액 대체", "병합으로 0주가 된 장부의 장부금액을 주식이 남은 장부로, 장부별 원장에만 (R-126)"),
        ("INTEREST_ACCRUAL", "이자 발생", "채권 이자를 미수수익과 이자수익으로 인식 (R-136)"),
        ("COUPON", "이자 지급", "이표 이자를 증권예치금과 선납세금(원천징수)으로 정리 (R-137)"),
        ("REDEMPTION", "만기 상환", "원금을 받고 채무증권 장부금액을 없앰 (R-138)"),
        ("BOND_VALUATION", "채권 평가", "채권 평가손익. 가격에서 미수수익을 뺀 금액과 장부금액의 차이 (R-139)"),
        ("BOND_VALUATION_REVERSAL", "채권 평가 환입", "전일 채권 평가분을 되돌림"),
        ("BOND_AMORTIZATION", "채권 상각", "상각후원가·FVOCI 장부: 유효이자와 표면이자의 차이를 장부금액에 반영 (R-145)"),
        ("TERM_PLACEMENT", "단기금융 가입", "RP·발행어음·CP 원금을 단기금융상품으로 (R-164)"),
        ("TERM_ACCRUAL", "단기금융 이자 발생", "그날까지의 이자를 미수수익과 이자수익으로 (R-164)"),
        ("TERM_REDEMPTION", "단기금융 상환", "원금·미수수익을 증권예치금과 선납세금으로 정리 (R-164)"),
        ("TERM_VALUATION", "MMF 평가", "MMF 기준가로 평가조정과 평가손익 (R-167)"))),
    CodeGroup("CASH_REASON", "예수금 변동 사유", "예수금이 움직인 이유. 예수금은 결제일에만 변해요 (R-13).",
              "cash_ledger.reason", (
                  ("DEPOSIT", "입금", ""),
                  ("SETTLEMENT", "결제", "매수 대금 지급 또는 매도 대금 수령"),
                  ("DIVIDEND", "배당 입금", "세금을 뗀 배당금 수령"),
                  ("WITHDRAWAL", "출금", ""),
                  ("TRANSFER_OUT", "대체 출금", "다른 계좌로 보낸 돈"),
                  ("TRANSFER_IN", "대체 입금", "다른 계좌에서 받은 돈"),
                  ("ADJUSTMENT", "수동 조정", "예탁금 이용료, 수수료·세금·배당 차이"),
                  ("ADJUSTMENT_CANCEL", "수동 조정 취소", "조정을 되돌림"),
                  ("COUPON", "이자 지급", "세금을 뗀 채권 이표 이자 수령 (R-137)"),
                  ("REDEMPTION", "만기 상환", "채권 만기 원금 수령 (R-138)"),
                  ("TERM_PLACEMENT", "단기금융 가입", "RP·발행어음·CP로 나간 돈 (R-164)"),
                  ("TERM_REDEMPTION", "단기금융 상환", "원금과 세후 이자가 들어온 돈 (R-164)"))),
    CodeGroup("NORMAL_SIDE", "정상잔액 방향", "계정과목의 잔액이 늘어나는 쪽.", "accounts_chart.normal_side", (
        ("D", "차변", "자산, 비용"),
        ("C", "대변", "부채, 자본, 수익"))),
    CodeGroup("CORPORATE_ACTION_TYPE", "권리 유형", "종목에 생긴 권리의 종류.", "corporate_actions.action_type", (
        ("CASH_DIVIDEND", "현금배당", "주식 배당금과 ETF 분배금"),
        ("CANCEL", "취소", "앞서 등록한 권리를 무효로 하는 행"),
        ("SPLIT", "분할·병합", "액면분할과 병합. 효력일에 가진 주식 수가 비율대로 바뀜"),
        ("BONUS", "무상증자·주식배당", "기준일 보유에 비례해 신주를 더 받음"))),
    CodeGroup("DIVIDEND_STATUS", "배당 상태", "계좌에서 배당이 어디까지 진행됐는지.", "dividends_v.status", (
        ("ACCRUED", "인식", "미수배당금으로 잡혀 있고 아직 입금 전"),
        ("PAID", "입금", "배당금이 예수금으로 들어옴"),
        ("CANCELED", "취소", "권리가 취소돼 인식을 되돌림"))),
    CodeGroup("ADJUSTMENT_REASON", "수동 조정 사유", "조정하는 이유. 사유가 상대 계정을 정해요 (R-66).",
              "adjustments_v.reason", (
                  ("INTEREST", "예탁금 이용료", "증권사가 예수금에 준 이자. 상대 계정은 이자수익, 세금은 선납세금"),
                  ("FEE", "수수료 차이", "증권사가 실제로 뗀 수수료와 원장 계산의 차이. 상대 계정은 지급수수료"),
                  ("TAX", "거래세 차이", "증권사가 실제로 뗀 거래세와 원장 계산의 차이. 상대 계정은 세금과공과"),
                  ("DIVIDEND", "배당금 차이", "입금으로 기록한 배당금과 실제 금액의 차이. 상대 계정은 배당금수익"),
                  ("WITHHOLDING", "원천징수 차이", "배당에서 실제로 뗀 세금과 기록한 세금의 차이. 상대 계정은 선납세금"),
                  ("OTHER", "기타", "위에 없는 사유. 상대 계정은 잡이익 또는 잡손실"))),
    CodeGroup("SECURITY_GROUP", "증권그룹 구분", "KIS 마스터 파일이 종목마다 붙이는 증권 종류.",
              "instrument_master.sec_group", tuple((code, name, "") for code, name in MASTER_GROUPS.items())),
    CodeGroup("MASTER_MATCH", "종목 마스터 대조 결과", "등록 종목이 시장 마스터와 같은지 (R-95).",
              "instrument_master_match_v.status", (
                  ("MATCH", "일치", "시장, 구분, 이름이 같음"),
                  ("RENAMED", "이름만 다름", "띄어쓰기 말고 이름이 다름. 종목명 변경일 수 있음"),
                  ("DIFFERENT", "시장·구분 다름", "등록할 때 시장이나 자산 유형을 잘못 넣었을 수 있음"),
                  ("DELISTED", "상장폐지", "마스터 파일에서 빠진 종목"),
                  ("MISSING", "마스터에 없음", "적재한 마스터에 한 번도 나온 적 없는 코드"))),
    CodeGroup("USER_RIGHT", "결재 권한", "사용자가 주문에 대해 할 수 있는 일 (R-99).", "user_rights.right_code", (
        ("ORDER_WRITE", "주문 작성", "주문 요청을 쓰고 결재를 요청함"),
        ("ORDER_APPROVE", "주문 승인", "요청을 승인·반려함. 1건 한도와 셀프 승인 허용을 함께 둠"),
        ("RIGHTS_ADMIN", "권한 관리", "사용자를 등록하고 권한을 주거나 거둠"),
        ("AI_ADMIN", "AI 운영", "AI 모델·노력 수준·호출·비용 한도를 정함 (R-130). 업무 통제(위임·반출·킬 스위치)는 권한 관리가 해요"),
        ("SYS_ADMIN", "시스템 관리", "시스템 상태(STP-0700)를 봄: 접속 DB·마이그레이션·화면 서버 설정. 모든 계좌 권한으로만 줘요"),
        ("DEV_REQUEST", "개발 요청", "현업이 시스템 개발 요청을 쓰고 고침 (R-158, 계좌 없이)"),
        ("DEV_IT", "개발 담당", "IT가 개발 요청을 접수·보완 요청·반려하고 AI 해석을 맡기고 설계·개발·테스트 요청을 남김 (R-158)"),
        ("DEV_RELEASE", "배포 승인", "운영 배포를 승인함. 개발한 사람은 못 해요 (R-158)"))),
    CodeGroup("USER_STATUS", "사용자 상태", "사용자 마스터의 상태 (R-155). 정지·퇴사한 사용자는 화면도 결재 권한도 쓰지 못해요.",
              "app_user_profiles.status", (
        ("ACTIVE", "사용", "화면과 결재 권한을 써요"),
        ("LOCKED", "정지", "잠시 막아 둠. 다시 사용으로 바꿀 수 있어요"),
        ("RETIRED", "퇴사", "더는 쓰지 않음(삭제). 지난 기록의 이름으로는 남아요"))),
    CodeGroup("SCREEN_ACCESS", "화면 권한", "권한 그룹이 화면마다 갖는 권한 (R-155). 처리는 조회를 포함해요.",
              "role_screens.access", (
        ("NONE", "권한 없음", "메뉴에 보이지 않고 열지 못해요"),
        ("READ", "조회", "보기만 하고 처리 버튼은 잠겨요"),
        ("WRITE", "조회·처리", "보고 처리 버튼도 눌러요 (결재 권한이 필요한 버튼은 결재 권한도 봐요)"))),
    CodeGroup("LOGIN_EVENT", "로그인 기록 종류", "로그인 기록의 종류 (R-156).", "login_events.kind", (
        ("LOGIN_OK", "로그인", "아이디·비밀번호가 맞아 들어옴"),
        ("LOGIN_FAIL", "로그인 실패", "아이디·비밀번호가 틀렸거나 잠겼거나 쓸 수 없는 사용자"),
        ("LOGOUT", "로그아웃", "스스로 나감"),
        ("UNLOCK", "잠금 해제", "권한 관리자가 잠금을 풂 (틀린 횟수를 처음부터 다시 셈)"))),
    CodeGroup("APPROVAL_ACTION", "결재 행위", "주문 요청에 일어난 일. 순서는 DB가 지켜요 (R-100).",
              "order_approvals.action", (
                  ("REQUEST", "결재 요청", "작성자가 요청을 올림"),
                  ("APPROVE", "승인", "승인자가 승인함. 작성자 본인이면 셀프 승인"),
                  ("REJECT", "반려", "승인자가 사유와 함께 돌려보냄"),
                  ("CANCEL", "요청 취소", "작성자가 전송 전에 거둠"),
                  ("EXPIRE", "만료", "주문일 장 마감까지 나가지 않음"))),
    CodeGroup("REQUEST_STATUS", "주문 요청 상태", "결재 이력의 마지막 행과 줄별 전송 결과로 정해지는 요청의 상태.",
              "order_requests_v.status", (
                  ("PENDING", "결재 대기", ""),
                  ("APPROVED", "승인", "전송 대기"),
                  ("REJECTED", "반려", ""),
                  ("CANCELED", "취소", ""),
                  ("SENT", "전송", "모든 줄을 처리했고 한 줄 이상 나감"),
                  ("SEND_FAILED", "전송 실패", "모든 줄이 전송 실패"),
                  ("EXPIRED", "만료", ""),
                  ("SEND_UNKNOWN", "결과 미확인", "보낸 줄 가운데 증권사 답이 없는 줄이 있음. 찾을 때까지 다음 전송을 멈춰요"))),
    CodeGroup("ORDER_TYPE", "주문 유형", "요청 한 건에 담긴 주문의 모양. 결재는 요청 단위로 해요 (R-99).",
              "order_requests.order_type", (
                  ("SINGLE", "단건", "종목 한 줄"),
                  ("BASKET", "바스켓", "종목 여러 줄을 한 번에 결재해요. 승인·반려·취소는 요청 전체로"))),
    CodeGroup("SEND_OUTCOME", "전송 결과", "승인된 요청의 줄마다 한 번 남는 전송 결과 (R-101).",
              "order_sends.outcome", (
                  ("SENT", "전송", "주문 경로로 보냄. 주문 ID가 붙어요"),
                  ("FAILED", "전송 실패", "보내기 직전 검증에 걸리거나 주문 경로가 거부함"))),
    CodeGroup("ERP_EXPORT_UNIT", "ERP 전표 단위", "ERP로 내보낸 전표의 모양 (R-96).", "erp_exports.unit", (
        ("ENTRY", "건별", "분개 1건이 전표 1건"),
        ("DAY", "일별 합계", "계좌·날마다 전표 1건, 계정별 순액"))),
    CodeGroup("ERP_EXPORT_STATUS", "ERP 전송 상태", "내보낸 파일을 ERP가 받았는지 (R-104).", "erp_exports_v.status", (
        ("EXPORTED", "내보냄", "파일과 통제 파일을 만듦. 그 전표는 다시 내지 않아요"),
        ("VOIDED", "무효", "ERP가 받지 않음. 그 전표를 다시 낼 수 있어요"))),
    CodeGroup("CLOSE_STEP_STATE", "마감 점검 단계 상태", "마감 점검 단계마다 본 결과 (R-105).", "close_check_steps.state", (
        ("DONE", "완료", ""),
        ("NONE", "대상 없음", "그날 할 일이 없음"),
        ("WAIT", "대기", "오늘 아직 하지 않음"),
        ("WARN", "주의", "끝났지만 한번 볼 것"),
        ("BAD", "확인 필요", "누가 판단해야 함"),
        ("MISSING", "누락", "날이 지났는데 하지 않음"))),
    CodeGroup("CLOSE_DAY_STATE", "마감 점검 일 상태", "필수 단계를 모아 본 그날의 상태 (R-105).", "close_checks.day_state", (
        ("DONE", "필수 완료", "필수 단계가 모두 끝남 (선택 단계는 남아 있을 수 있음)"),
        ("OPEN", "진행 중", "오늘 아직 남은 필수 단계가 있음"),
        ("ATTENTION", "확인 필요", "필수 단계에 확인 필요나 누락이 있음"))),
    CodeGroup("AUDIT_CHANNEL", "감사 로그 경로", "어디로 들어온 요청인지.", "audit_log.channel", (
        ("CLI", "명령", "PC의 명령 창에서 실행"),
        ("UI", "화면", "업무화면의 처리 버튼"),
        ("SYSTEM", "시스템", "사람이 아닌 프로그램 (샘플 생성 등)"))),
    CodeGroup("AUDIT_OUTCOME", "감사 로그 결과", "요청이 어떻게 끝났는지.", "audit_log.outcome", (
        ("DONE", "처리", "요청대로 처리함"),
        ("REFUSED", "거부", "규칙에 맞지 않아 시스템이 거부함. 바뀐 것은 없어요"),
        ("FAILED", "실패", "증권사 응답 등 바깥 문제로 끝내지 못함"))),
    CodeGroup("LIMIT_MEASURE", "투자 지침 계산 방식", "한도 종류가 고르는 계산 (R-107). 계산이 프로그램에 있어 코드는 더하지 않고 이름·설명만 고쳐요. 한도 종류는 STP-5300에서 만들어요.",
              "limit_kinds.measure", (
        ("SYMBOL_WEIGHT", "종목 비중", "(보유 평가 + 미체결·앞 줄 매수 + 이 줄) ÷ 총자산 (%), 매수에만"),
        ("TOTAL_STOCK", "투자 합계", "보유 평가 + 미체결·앞 줄 매수 + 이 줄 (원), 매수에만"),
        ("DAILY_BUY", "하루 매수", "오늘 체결 매수 + 미체결·앞 줄 매수 + 이 줄 (원), 매수에만"),
        ("ORDER_VALUE", "주문 한 줄 금액", "주문 한 줄 금액 (원), 매수·매도 모두"),
        ("OWNERSHIP", "지분율", "(법인 전체 보유 + 미체결·앞 줄 매수 + 이 줄) ÷ 상장주식수 (%), 주식 매수에만"),
        ("PRICE_DEVIATION", "가격 괴리", "지정가와 현재가의 차이 ÷ 현재가 (%), 매수·매도 모두 (시장가는 안 봄)"),
        ("FLAGGED_BUY", "주의 종목", "거래정지·정리매매·관리종목·투자경고·투자위험 종목 매수를 막음 (켬/끔)"),
        ("VOLUME_SHARE", "거래량 비율", "(오늘 같은 방향 체결 + 미체결·앞 줄 + 이 줄 수량) ÷ 전일 거래량 (%), 매수·매도 모두"))),
    CodeGroup("INST_TYPE", "기관 구분", "기관 ID의 앞 글자를 정하는 구분 (R-113). 등록 때 정하고 바꾸지 않아요.",
              "institutions.inst_type", (
        ("FIN", "금융회사", "은행·증권·자산운용·보험 등 금융위원회 인가 회사. ID 앞 글자 F"),
        ("BIZ", "일반기업", "상장사 등 일반 법인과 우리 법인, 평가사·신용평가사. ID 앞 글자 B, 둘째 글자는 업종 대분류"),
        ("PUB", "공공기관", "거래소·예탁결제원·금융결제원·한국은행 등. ID 앞 글자 P"),
        ("FOREIGN", "외국 기관", "국내 법인등록번호가 없는 외국 법인. ID 앞 글자 X"))),
    CodeGroup("INST_CLASS", "기관 상세 분류", "기관 구분 안의 분류. 코드가 기관 ID의 앞 두 글자예요 (R-113). 등록 때 정하고 바꾸지 않아요.",
              "institutions.inst_class", (
        ("FS", "증권사", "금융회사: 주문을 내는 증권사"),
        ("FB", "은행", "금융회사: 은행"),
        ("FA", "자산운용사", "금융회사: ETF·펀드 운용사"),
        ("FI", "보험사", "금융회사: 생명·손해보험"),
        ("FC", "여신금융회사", "금융회사: 카드·캐피탈"),
        ("FE", "기타 금융회사", "금융회사: 저축은행·신탁·금융지주 등"),
        ("BA", "농업, 임업 및 어업", "일반기업: KSIC 대분류 A"),
        ("BB", "광업", "일반기업: KSIC 대분류 B"),
        ("BC", "제조업", "일반기업: KSIC 대분류 C"),
        ("BD", "전기, 가스, 증기 및 공기 조절 공급업", "일반기업: KSIC 대분류 D"),
        ("BE", "수도, 하수 및 폐기물 처리, 원료 재생업", "일반기업: KSIC 대분류 E"),
        ("BF", "건설업", "일반기업: KSIC 대분류 F"),
        ("BG", "도매 및 소매업", "일반기업: KSIC 대분류 G"),
        ("BH", "운수 및 창고업", "일반기업: KSIC 대분류 H"),
        ("BI", "숙박 및 음식점업", "일반기업: KSIC 대분류 I"),
        ("BJ", "정보통신업", "일반기업: KSIC 대분류 J"),
        ("BK", "금융 및 보험업", "일반기업: KSIC 대분류 K"),
        ("BL", "부동산업", "일반기업: KSIC 대분류 L"),
        ("BM", "전문, 과학 및 기술 서비스업", "일반기업: KSIC 대분류 M"),
        ("BN", "사업시설 관리, 사업 지원 및 임대 서비스업", "일반기업: KSIC 대분류 N"),
        ("BO", "공공 행정, 국방 및 사회보장 행정", "일반기업: KSIC 대분류 O"),
        ("BP", "교육 서비스업", "일반기업: KSIC 대분류 P"),
        ("BQ", "보건업 및 사회복지 서비스업", "일반기업: KSIC 대분류 Q"),
        ("BR", "예술, 스포츠 및 여가관련 서비스업", "일반기업: KSIC 대분류 R"),
        ("BS", "협회 및 단체, 수리 및 기타 개인 서비스업", "일반기업: KSIC 대분류 S"),
        ("BZ", "업종 미분류", "일반기업: 등록할 때 업종을 모름 (우리 법인은 처음에 여기). 업종은 뒤에 이력으로"),
        ("PX", "거래소", "공공기관: 한국거래소"),
        ("PD", "예탁·결제기관", "공공기관: 예탁결제원·금융결제원"),
        ("PB", "중앙은행", "공공기관: 한국은행"),
        ("PG", "정부·공공기관", "공공기관: 정부 부처·공공기관"),
        ("XF", "외국 금융회사", "외국 기관: 금융회사"),
        ("XB", "외국 일반기업", "외국 기관: 일반 법인"))),
    CodeGroup("INST_ROLE", "기관 역할", "기관이 우리와 맺는 관계. 한 기관이 여러 역할을 가질 수 있고 적용시작일 이력으로 쌓여요 (R-113).",
              "institution_roles.role", (
        ("OWN", "우리 법인", "장부를 가진 법인 (법인 테이블과 연결)"),
        ("ISSUER", "발행사", "우리가 가진 종목을 발행한 회사"),
        ("ASSET_MANAGER", "운용사", "ETF·펀드를 운용하는 회사 (ETF의 발행사 칸에 연결)"),
        ("BROKER", "증권사", "주문을 내고 잔고를 받아 오는 증권사"),
        ("BANK", "은행", "본사 자금 계좌가 있는 은행"),
        ("VALUATION", "평가사", "채권·비상장 가격을 주는 채권평가사"),
        ("RATING", "신용평가사", "신용등급을 주는 회사"),
        ("COUNTERPARTY", "거래상대방", "장외 거래의 상대방"))),
    CodeGroup("INST_ID_SCHEME", "기관 식별자 종류", "기관마다 가진 번호가 달라서 종류와 값으로 쌓아요 (R-113).",
              "institution_ids.scheme", (
        ("CRNO", "법인등록번호", "숫자 13자리"),
        ("BZNO", "사업자등록번호", "숫자 10자리"),
        ("DART", "DART 고유번호", "전자공시 고유번호, 숫자 8자리"),
        ("FSS", "금감원 고유번호", "금융감독원 법인 고유번호"),
        ("BANK_CODE", "금융공동망 기관코드", "이체할 때 쓰는 숫자 3자리"),
        ("LEI", "LEI", "국제 법인 식별자, 영문·숫자 20자리"),
        ("BROKER_CODE", "증권사 코드 (MiniSTP)", "계좌의 증권사 칸에 적는 코드 (예: KIS)"))),
    CodeGroup("INST_SOURCE", "기관 정보 출처", "기관 식별자를 어디서 받았는지 (R-113).", "institution_ids.source", (
        ("DART", "DART", "전자공시 고유번호 파일"),
        ("FSC", "금융위", "공공데이터포털 금융위원회_금융회사기본정보"),
        ("MANUAL", "수기", "사람이 명령이나 화면으로 넣음"),
        ("MIGRATION", "이전 값", "0023 적용 때 기존 법인·증권사 코드에서 옮김"))),
    CodeGroup("INST_MARKET", "상장 시장", "기관이 상장된 시장 (R-113). 상장 이력의 시장 칸.", "institution_listings.market", (
        ("KOSPI", "유가증권시장", "한국거래소 유가증권시장"),
        ("KOSDAQ", "코스닥시장", "한국거래소 코스닥시장"),
        ("KONEX", "코넥스시장", "한국거래소 코넥스시장"))),
    CodeGroup("INST_LISTING_EVENT", "상장 이벤트", "상장 이력 한 줄이 무슨 일인지 (R-113). 입력하지 않고 지금 상장 상태로 정해져요.",
              "institution_listings.event", (
        ("LISTED", "상장", "상장돼 있지 않던 기관이 상장 (신규·재상장)"),
        ("TRANSFER", "시장 이전·코드 변경", "상장된 채로 시장이나 거래코드가 바뀜"),
        ("DELISTED", "상장 폐지", "상장 폐지"))),
    CodeGroup("INST_LOAD_ITEM", "기관 적재 차이", "받은 파일과 DB의 차이 한 줄의 종류 (R-114).", "institution_load_items.kind", (
        ("NEW", "신규", "없는 기관을 만들어요"),
        ("CHANGE", "변경", "있는 기관에 이름·식별자·종목 연결을 더해요"),
        ("UNMATCHED", "못 맞춤", "넣지 않아요. 사람이 기관 정보 화면에서 연결해요"))),
    CodeGroup("INST_LOAD_STATUS", "기관 적재 상태", "외부 적재가 어디까지 갔는지 (R-114).", "institution_loads_v.status", (
        ("PREVIEW", "차이 확인 중", "차이를 저장했고 아직 넣지 않음"),
        ("APPLIED", "적용", "차이를 DB에 넣음"),
        ("DISCARDED", "버림", "넣지 않고 끝냄"))),
    CodeGroup("INST_LOAD_SOURCE", "기관 적재 출처", "외부 적재가 받은 곳 (R-114). 기관 정보 출처 가운데 바깥 둘이에요.",
              "institution_loads.source", (
        ("DART", "DART 고유번호", "전자공시 고유번호 파일 (corpCode.xml)과 등록 종목 회사의 기업개황 (company.json)"),
        ("FSC", "금융위 금융회사기본정보", "공공데이터포털 금융위원회_금융회사기본정보"))),
    CodeGroup("INST_LOAD_OUTCOME", "기관 적재 결과", "끝난 외부 적재가 어떻게 끝났는지 (R-114).",
              "institution_load_ends.outcome", (
        ("APPLIED", "적용", "차이를 DB에 넣음"),
        ("DISCARDED", "버림", "넣지 않고 끝냄"))),
    CodeGroup("FUND_SOURCE", "자금 출처·사업부", "배분 장부의 자금 출처나 사업부 (R-120). 법인이 정하는 값이라 코드 관리"
              "(STP-4600)에서 더하고 이름을 바꿔요. 장부를 만들 때 이 코드 가운데 하나를 골라요.",
              "ledger_books.fund_source", (
        ("GENERAL", "일반 자금", "따로 정하지 않은 자금 (계좌 기본 장부)"),), fixed=False),
    CodeGroup("BOOK_PURPOSE", "장부 보유 목적", "배분 장부의 금융자산 분류 (R-120). 장부를 만들 때 정하고 바꾸지 않아요.",
              "ledger_books.purpose", (
        ("FVPL", "당기손익-공정가치", "평가손익과 처분손익을 당기손익으로 (기본 장부)"),
        ("FVOCI", "기타포괄손익-공정가치", "평가손익은 기타포괄손익, 처분 때 이익잉여금으로 옮김 (최초 지정, 취소 불가)"),
        ("AC", "상각후원가", "채권만. 유효이자율로 이자수익을 잡고 평가하지 않음 (R-144)"))),
    CodeGroup("RATIO_EVENT", "배분 비율표 이벤트", "배분 비율표 이력의 종류 (R-120). 비율표는 고치지 않고 새로 만들어요.",
              "allocation_ratio_events.event", (
        ("DEFAULT", "기본으로", "계좌의 기본 비율표로 정함 (장부를 정하지 않은 매수 줄에 자동 적용)"),
        ("NO_DEFAULT", "기본 없앰", "계좌에 기본 비율표를 두지 않음 (장부를 정하지 않은 매수 줄은 기본 장부)"),
        ("STOP", "사용 중지", "더는 쓰지 않음. 이미 나눈 요청 줄의 근거로는 남아요"))),
    CodeGroup("ALLOC_FIX_STATUS", "배분 정정 상태",
              "배분 정정의 진행 (R-120). 요청한 사람이 아닌 승인 권한자가 마감 전에 승인하거나 반려해요.",
              "allocation_fixes_v.status", (
        ("PENDING", "요청", "승인을 기다림. 그날 마감이 막혀요"),
        ("APPROVED", "승인", "장부별 원장에 반영됨"),
        ("REJECTED", "반려", "반영하지 않음"))),
    CodeGroup("BOOK_MOVE_STATUS", "장부 간 대체 상태",
              "장부 간 자금 대체 요청의 진행 (R-120). 요청한 사람이 아닌 승인 권한자가 마감 전에 승인하거나 반려해요.",
              "book_cash_move_requests_v.status", (
        ("PENDING", "요청", "승인을 기다림. 그날 마감이 막혀요"),
        ("APPROVED", "승인", "원장에 장부 간 대체로 기록됨"),
        ("REJECTED", "반려", "기록하지 않음"))),
    CodeGroup("GROUP_ORDER_STATUS", "그룹 주문 상태", "그룹 공동 매수의 진행 (R-127). 묶인 계좌 요청이 모두 승인돼야 보내요.",
              "group_orders_v.status", (
        ("WAITING", "승인 대기", "결재를 기다리는 계좌가 있어 아무 계좌도 보내지 않아요"),
        ("READY", "전송 가능", "모든 계좌가 승인해 계좌마다 보내요"),
        ("SENT", "전송", "모든 계좌 요청을 보냄"),
        ("BLOCKED", "막힘", "한 계좌라도 반려·취소·만료되어 나머지도 보내지 않아요"))),
    CodeGroup("ASSET_CLASS", "자산군", "목표 자산배분의 자산군 (R-122, D10). 법인이 정하는 값이라 코드 관리(STP-4600)에서"
              " 더하고 이름을 바꿔요. 예수금은 늘 현금성(CASH)이고, 정하지 않은 주권은 국내주식(KR_EQ)으로 세요.",
              "instrument_asset_classes.class_code", (
        ("KR_EQ", "국내주식", "국내 상장 주식과 국내 주식형 ETF"),
        ("GL_EQ", "해외주식", "해외 주식과 해외 주식형 ETF"),
        ("BOND", "채권", "국공채·회사채와 채권형 ETF"),
        ("ALT", "대체", "금·원자재·리츠"),
        ("CASH", "현금성", "예수금·RP·CD·CP·전단채·MMF와 단기자금 ETF"),
        ("KR_DRV", "국내파생", "장내·장외 파생상품과 파생형 ETF (비중은 공정가치, 명목 노출은 따로)")), fixed=False),
    CodeGroup("ASSET_SUBCLASS", "자산 상세분류", "자산군 아래 상세분류 (R-122). 코드는 자산군 코드와 밑줄로 시작해요"
              "(예 BOND_KTB). 법인이 더하고 이름을 바꿔요.", "instrument_asset_classes.subclass_code", (
        ("KR_EQ_COMMON", "보통주", "국내 상장 보통주"),
        ("KR_EQ_PREF", "우선주", "국내 상장 우선주"),
        ("KR_EQ_INDEX", "시장대표", "코스피200 등 시장대표 지수형"),
        ("KR_EQ_SECTOR", "업종·테마", "업종·테마 지수형"),
        ("GL_EQ_US", "미국", "미국 주식·지수형"),
        ("GL_EQ_OTHER", "기타 해외", "미국 밖 해외 주식·지수형"),
        ("BOND_KTB", "국고채", "국고채권"),
        ("BOND_MSB", "통안채", "통화안정증권"),
        ("BOND_AGENCY", "특수채", "공사채·은행채 등 특수채"),
        ("BOND_CORP", "회사채", "회사채"),
        ("BOND_GLOBAL", "해외채권", "해외 국채·회사채"),
        ("ALT_GOLD", "금", "금 현물·선물"),
        ("ALT_COMMODITY", "원자재", "금 밖의 원자재"),
        ("ALT_REIT", "리츠", "부동산투자회사·인프라"),
        ("CASH_DEPOSIT", "예수금", "증권계좌 예수금 (자동)"),
        ("CASH_RP", "RP(REPO)", "환매조건부채권"),
        ("CASH_CD", "CD", "양도성예금증서·CD금리형"),
        ("CASH_CP", "CP", "기업어음"),
        ("CASH_STB", "전단채", "전자단기사채"),
        ("CASH_MMF", "MMF", "머니마켓펀드·단기자금형"),
        ("KR_DRV_INDEX_FUT", "지수선물", "코스피200 선물 등"),
        ("KR_DRV_INDEX_OPT", "지수옵션", "코스피200 옵션 등"),
        ("KR_DRV_KTB_FUT", "국채선물", "3년·10년 국채선물"),
        ("KR_DRV_IRS", "IRS", "이자율스왑"),
        ("KR_DRV_CRS", "통화스왑", "통화스왑(CRS)"),
        ("KR_DRV_TRS", "TRS", "총수익스왑"),
        ("KR_DRV_ETF", "파생형 ETF", "레버리지·인버스 등 파생형 ETF")), fixed=False),
    CodeGroup("TARGET_OVER_BUY", "상한 초과 매수", "목표 자산배분 상한을 넘기는 매수를 어떻게 할지 (R-122).",
              "allocation_targets.over_buy", (
        ("NONE", "그대로", "검사하지 않음"),
        ("WARN", "경고", "주문은 받고 묶음 검증에 경고"),
        ("BLOCK", "막음", "주문 전 검증에서 막음"))),
    CodeGroup("REBALANCE_FREQUENCY", "리밸런싱 주기", "정기 리밸런싱을 하는 날 (R-152). 기준일은 주기의 마지막 영업일이고, 매월 N일은 N일(휴장이면 앞 영업일)이에요. 계산이 프로그램에 있어 이름·설명만 고쳐요.",
              "rebalance_schedules.frequency", (
        ("OFF", "끔", "정기 리밸런싱을 하지 않음 (수동은 됨)"),
        ("MONTH_END", "월말", "매월 마지막 영업일"),
        ("QUARTER_END", "분기말", "3·6·9·12월 마지막 영업일"),
        ("HALF_END", "반기말", "6·12월 마지막 영업일"),
        ("YEAR_END", "연말", "12월 마지막 영업일"),
        ("MONTH_DAY", "매월 지정일", "매월 N일 (휴장이면 앞 영업일, 그 달에 없는 날이면 말일)"))),
    CodeGroup("REBALANCE_SCOPE", "리밸런싱 대상", "주문안에 넣는 자산군 (R-152).", "rebalance_schedules.scope", (
        ("OUT_OF_RANGE", "범위 밖만", "하한·상한을 벗어난 자산군만 목표로 맞춤"),
        ("ALL", "전부", "목표가 있는 모든 자산군을 목표로 맞춤"))),
    CodeGroup("REBALANCE_KIND", "리밸런싱 구분", "리밸런싱을 누가 돌렸나 (R-152).", "rebalance_runs.kind", (
        ("SCHEDULED", "정기", "기준일 일 마감 뒤 종가로 자동 계산"),
        ("MANUAL", "수동", "사람이 화면이나 명령으로 돌림"))),
    CodeGroup("REBALANCE_STATUS", "리밸런싱 결과", "리밸런싱 한 번의 결과 (R-152).", "rebalance_runs.status", (
        ("REQUESTED", "결재 요청", "주문안을 바스켓 한 건으로 결재 요청함"),
        ("IN_RANGE", "범위 안", "범위 밖 자산군이 없어 주문안이 없음"),
        ("NO_LINES", "낼 줄 없음", "조정 금액이 1주 값보다 작거나 대표·목표 종목이 없음"),
        ("FAILED", "못 함", "미분류 종목·가격 없음·묶음 검증 걸림 등. 고친 뒤 다시 돌릴 수 있어요"))),
    CodeGroup("ANNOUNCE_SCOPE", "공지 대상", "등록 공지를 누가 보나 (R-157).", "announcement_rules.scope", (
        ("COMMON", "공통", "모든 계좌에서 보임"),
        ("ACCOUNT", "계좌", "그 계좌를 볼 때만 보임"))),
    CodeGroup("ANNOUNCE_METHOD", "공지 방식", "등록 공지의 날을 정하는 방법 (R-157).", "announcement_rules.method", (
        ("DATE", "특정일", "날짜(기간·매월·매년 반복)를 직접 정함"),
        ("RULE", "조건", "원천이 내는 날에 거르기 조건과 앞당김을 더함"))),
    CodeGroup("ANNOUNCE_REPEAT", "공지 반복", "특정일 공지의 반복 (R-157).", "announcement_rules.repeat", (
        ("NONE", "반복 없음", "그날 한 번"),
        ("MONTHLY", "매월", "매월 같은 날 (그 달에 없으면 말일)"),
        ("YEARLY", "매년", "매년 같은 날"))),
    CodeGroup("ANNOUNCE_SOURCE", "공지 원천", "조건 공지의 날을 내는 기록 (R-157). 계산이 프로그램에 있어 이름·설명만 고쳐요.",
              "announcement_rules.source", (
        ("SETTLEMENT", "결제 예정", "결제되지 않은 체결의 결제일 (계좌)"),
        ("DIVIDEND_RECORD", "배당 기준일", "등록된 현금배당의 기준일 (계좌)"),
        ("DIVIDEND_EX", "배당락일", "배당 기준일의 한 영업일 전 (결제 T+2, 계좌)"),
        ("DIVIDEND_PAY", "배당 지급일", "등록된 현금배당의 지급일 (계좌)"),
        ("BOND_PAYMENT", "채권 이자·원금 지급일", "보유 채권 현금흐름표의 지급일 (계좌)"),
        ("REBALANCE", "정기 리밸런싱 기준일", "계좌의 리밸런싱 일정이 정한 기준일 (계좌)"),
        ("DISCLOSURE", "공시 보고 기한", "보고하지 않은 지분 공시 사건의 기한 (계좌의 법인)"),
        ("DERIV_EXPIRY", "파생상품 만기일", "매월 둘째 목요일 (휴장이면 앞 영업일)"),
        ("HOLIDAY", "휴장일", "거래소 휴장일 (거래 기준 STP-4300)"),
        ("MONTH_END", "월말 영업일", "매월 마지막 영업일"))),
    CodeGroup("ANNOUNCE_LEVEL", "공지 중요도", "달력 칸의 색 (R-157).", "announcement_rules.level", (
        ("INFO", "안내", "알아 두면 되는 일"),
        ("WARN", "주의", "그날 할 일이나 확인할 일"),
        ("IMPORTANT", "중요", "놓치면 안 되는 일 (장 운영 변경, 기한)"))),
    CodeGroup("AUDIT_ACTION", "감사 로그 행위", "밖에서 시스템에 한 일의 종류.", "audit_log.action", (
        ("OPEN", "원장 시작", "증권사 잔고를 원장 시작값으로 기록"),
        ("ORDER", "주문", "주문 한 건. 검증에서 거부된 주문도 남아요"),
        ("ORDER_CANCEL", "주문 취소", "미체결 잔량 취소 요청 (R-45)"),
        ("DAILY", "일일 마감·대사", "결제, 체결 반영, 기준가, 대사"),
        ("CLOSE", "장부 마감", "불일치를 판단한 날을 직접 마감"),
        ("RESOLVE", "불일치 원인 판단", ""),
        ("INSTRUMENT_ADD", "종목 등록", ""),
        ("CUSTOMER_ADD", "법인 등록 (v2.14 전 코드)", "ERD v2.14 전에 남은 기록에만 있어요. 지금은 COMPANY_ADD"),
        ("ACCOUNT_ADD", "계좌 등록", ""),
        ("ACCOUNT_STATUS", "계좌 상태 변경", ""),
        ("CODE_GROUP_ADD", "코드 그룹 추가", ""),
        ("CODE_ADD", "코드 추가", ""),
        ("CODE_RENAME", "코드명 변경", ""),
        ("CODE_USE", "코드 사용 여부 변경", ""),
        ("DB_MIGRATE", "스키마 마이그레이션", "ERD 버전을 올림"),
        ("CORPORATE_ACTION_ADD", "권리 등록", "현금배당 일정과 주당 배당금 등록"),
        ("CORPORATE_ACTION_CANCEL", "권리 취소", "잘못 등록했거나 취소된 권리를 무효로"),
        ("DIVIDEND_PAY", "배당 입금 기록", "증권사가 실제로 준 금액으로 직접 기록"),
        ("CASH_DEPOSIT", "입금 기록", "증권사 계좌에 들어온 돈"),
        ("CASH_WITHDRAW", "출금 기록", "증권사 계좌에서 나간 돈"),
        ("CASH_TRANSFER", "계좌 간 대체", "같은 고객의 두 계좌 사이로 옮긴 돈"),
        ("ADJUSTMENT_ADD", "수동 조정", "예탁금 이용료나 증권사와의 차이를 사유와 함께 기록"),
        ("ADJUSTMENT_CANCEL", "수동 조정 취소", "조정을 반대 전표로 되돌림"),
        ("MASTER_LOAD", "종목 마스터 적재", "받은 마스터 파일에서 바뀐 종목만 이력으로 넣음"),
        ("USER_ADD", "사용자 등록", ""),
        ("RIGHT_GRANT", "권한 부여", "결재 권한을 주거나 한도를 바꿈"),
        ("RIGHT_REVOKE", "권한 회수", ""),
        ("ORDER_REQUEST", "주문 결재 요청", "묶음 검증(R-98)을 통과한 요청만 남아요"),
        ("ORDER_APPROVE", "주문 승인", "셀프 승인 포함"),
        ("ORDER_REJECT", "주문 반려", ""),
        ("ORDER_REQUEST_CANCEL", "주문 요청 취소", "작성자가 전송 전에 거둠"),
        ("ORDER_CONFIRM", "주문 결과 확인", "답이 없던 주문을 사람이 증권사 주문내역과 맞춰 확인함"),
        ("ERP_EXPORT", "ERP 전표 내보내기", "일반전표 업로드 파일과 통제 파일을 만들고 전송 이력을 남김"),
        ("ERP_EXPORT_VOID", "ERP 전송 무효", "ERP가 받지 않은 파일을 무효로 해서 그 전표를 다시 낼 수 있게 함"),
        ("CLOSE_STEP_SET", "마감 점검 단계 변경", "단계 이름·순서·사용·필수·화면·자산 유형을 바꿈"),
        ("COMPANY_ADD", "법인 등록", "장부를 가진 법인(회사)을 별칭으로 등록"),
        ("COMPANY_ERP_CODE", "ERP 회사코드 지정", "법인의 ERP 회사코드를 적용시작일과 함께 기록"),
        ("COMPANY_PROFILE", "법인 정보 변경", "법인명·사업자등록번호·결산월을 적용시작일과 함께 기록"),
        ("GUIDE_ADD", "투자 지침 등록", "이름 붙은 한도 묶음(지침)을 만듦"),
        ("LIMIT_SET", "투자 지침 한도 변경", "지침의 한도를 적용시작일과 함께 기록 (비우면 한도 없음)"),
        ("GUIDE_ASSIGN", "계좌 지침 매핑", "계좌에 지침(또는 지침 없음)을 적용시작일과 함께 기록"),
        ("LIMIT_KIND_ADD", "한도 종류 등록", "계산 방식 하나를 골라 한도 종류를 만듦"),
        ("LIMIT_KIND_SET", "한도 종류 변경", "한도 종류의 이름·위반 기준·사용·순서·설명을 바꿈"),
        ("UPLOAD", "일괄 업로드", "엑셀·CSV 파일 하나로 기준정보를 넣음 (행마다 원래 명령의 행위도 함께 남음)"),
        ("COMPANY_MAPPING", "법인 계정 매핑 변경", "법인 계정과목표·계정 매핑·모형 줄 매핑·ERP 설정에 새 행을 더함"),
        ("FEE_RATE", "계좌 수수료율 변경", "계좌의 위탁수수료율·절사 단위에 새 행을 더함"),
        ("INST_ADD", "기관 등록", "기관을 구분·이름·첫 역할과 함께 등록 (ID는 구분 앞 글자 + 순번)"),
        ("INST_PROFILE", "기관 정보 변경", "기관명을 적용시작일과 함께 기록"),
        ("INST_ROLE", "기관 역할 지정", "기관의 역할을 켜거나 끔"),
        ("INST_ID", "기관 식별자 추가", "법인등록번호·DART 고유번호 등 식별자를 적용시작일과 함께 기록"),
        ("INST_LINK", "기관 연결", "종목의 발행사 또는 법인과 기관을 연결"),
        ("INST_LISTING", "기관 상장 정보", "상장·시장 이전·상장 폐지를 시장·거래코드와 함께 적용시작일로 기록"),
        ("INST_INDUSTRY", "기관 업종", "업종(KSIC 코드·업종명)과 업태를 적용시작일과 함께 기록"),
        ("INST_LOAD", "기관 외부 적재", "받은 파일과 DB의 차이를 저장 (아직 넣지 않음)"),
        ("INST_LOAD_APPLY", "기관 적재 적용", "저장한 차이를 한 트랜잭션으로 넣음"),
        ("INST_LOAD_DISCARD", "기관 적재 버림", "저장한 차이를 넣지 않고 끝냄"),
        ("BOOK_ADD", "장부 등록", "계좌에 배분 장부(보유 목적·자금 출처)를 만듦"),
        ("RATIO_ADD", "배분 비율표 등록", "계좌에 장부별 비율(합계 100%) 비율표를 만듦"),
        ("RATIO_DEFAULT", "기본 비율표 지정", "계좌의 기본 비율표를 정하거나 없앰"),
        ("RATIO_STOP", "배분 비율표 사용 중지", "비율표를 더는 쓰지 않음"),
        ("ACCOUNT_ALLOCATION", "계좌 배분 여부 변경", "계좌가 장부 배분을 쓰는지(Y/N)를 바꿈"),
        ("FILL_ASSIGN", "미배분 체결 규칙 확정", "결재 요청 없이 나간 주문의 체결을 규칙대로 장부에 나눠 확정"),
        ("FIX_REQUEST", "배분 정정 요청", "체결의 장부 몫을 다른 장부로 옮기자고 사유와 함께 요청"),
        ("FIX_APPROVE", "배분 정정 승인", "요청한 사람이 아닌 승인 권한자가 배분 정정을 승인해 장부에 반영"),
        ("FIX_REJECT", "배분 정정 반려", "배분 정정을 반영하지 않고 사유와 함께 끝냄"),
        ("BOOK_GUIDE", "장부 지침 매핑", "장부에 투자 지침을 매핑(장부 예산: 투자 합계·하루 매수 한도)"),
        ("ASSET_CLASS_SET", "종목 자산군 지정", "종목의 자산군·상세분류를 적용 시작일과 함께 정함"),
        ("TARGET_SET", "목표 자산배분 지정", "투자 지침의 자산군별 목표·하한·상한·대표 종목을 한 벌로 정함"),
        ("DISCLOSE_RULE_ADD", "공시 기준선 등록", "계산 방식 하나를 골라 공시 기준선을 만듦"),
        ("DISCLOSE_RULE_SET", "공시 기준선 변경", "공시 기준선의 이름·기준선·변동폭·근거·사용에 새 행을 더함"),
        ("DISCLOSE_DUE_SET", "보고 기한 변경", "기준선·보유 목적의 보고 기한에 새 행을 더함"),
        ("HOLD_PURPOSE_SET", "보유 목적 변경", "법인(또는 법인·종목)의 보유 목적에 새 행을 더함"),
        ("RELATED_HOLDING_SET", "특별관계자 보유 입력", "법인의 특별관계자 보유 수량에 새 행을 더함"),
        ("DISCLOSE_SCAN", "공시 사건 찾기", "체결에서 기준선을 넘은 날을 찾아 보고 사건을 남김"),
        ("DISCLOSE_FILE", "공시 보고 기록", "찾은 사건에 보고함(DART 접수번호)을 적음"),
        ("DISCLOSE_SKIP", "공시 보고 불필요 기록", "찾은 사건을 보고 불필요로 닫음 (까닭)"),
        ("BOOK_CASH_MOVE", "장부 간 자금 대체", "같은 계좌의 한 장부에서 다른 장부로 예치금을 옮김"),
        ("BOOK_CASH_MOVE_REQUEST", "장부 간 자금 대체 요청", "장부 사이에 예치금을 옮기자고 요청함 (승인 전에는 장부 그대로)"),
        ("BOOK_CASH_MOVE_REJECT", "장부 간 자금 대체 반려", "장부 간 자금 대체 요청을 사유와 함께 반려함"),
        ("GROUP_ORDER", "그룹 공동 매수 요청", "한 바스켓을 그룹 법인 계좌로 나눠 계좌마다 바스켓 결재 요청을 남김"),
        ("ACCOUNT_COMPANY", "계좌 법인 매핑", "거래 전 계좌를 법인에 매핑하거나 뺌 (장부 매핑도 함께 바뀜)"),
        ("BOOK_MAP", "장부 계좌 매핑", "법인 장부를 같은 법인 계좌에 매핑하거나 뺌"),
        ("STRATEGY_ADD", "전략 등록", "계좌에 전략을 만듦 (전략 ID는 T + 순번)"),
        ("STRATEGY_VERSION", "전략 버전 저장", "원문과 명세를 새 버전으로 쌓음 (명세 해시와 함께)"),
        ("STRATEGY_REQUEST", "전략 승인 요청", "전략 버전을 승인권자에게 올림"),
        ("STRATEGY_APPROVE", "전략 승인", "작성자가 아닌 승인권자가 전략 버전을 승인"),
        ("STRATEGY_REJECT", "전략 반려", "전략 버전을 승인하지 않음 (사유)"),
        ("STRATEGY_STOP", "전략 중지", "운용 중인 전략 버전을 멈춤 (사유)"),
        ("STRATEGY_ORDER", "전략 신호 결재 요청", "승인된 전략 버전의 신호를 바스켓 결재 요청으로 올리고 근거를 남김"),
        ("AI_REQUEST", "AI 작업 요청", "사람이 AI에게 일을 맡김 (LLM 요청번호는 날마다 J + 순번)"),
        ("AI_CANCEL", "AI 작업 취소", "작업자가 시작하기 전에 맡긴 일을 거둠"),
        ("AI_REVIEW", "AI 결과 검토", "AI의 답·주문안을 채택·보류·기각함"),
        ("AI_SETTING", "AI 법인 설정", "법인의 AI 사용·외부 반출·마스킹·위임 허용을 바꿈 (사유)"),
        ("AI_KILL", "AI 킬 스위치", "모든 AI 호출과 자동 실행을 멈추거나 다시 켬 (사유)"),
        ("AI_MODEL", "AI 모델 지정", "작업 종류별 모델·노력 수준·출력 한도를 바꿈 (사유)"),
        ("AI_LIMIT", "AI 한도 지정", "하루 호출 수·비용 한도를 바꿈 (사유)"),
        ("BLOCK_REQUEST", "블록 요청", "명세에 없는 블록을 요청서로 모으거나 문장을 잇댐"),
        ("BLOCK_STATUS", "블록 요청 처리", "블록 요청서의 검토 결과를 남김"),
        ("MANDATE_REQUEST", "자동 실행 위임 요청", "승인된 전략 버전에 한도·기간을 붙여 위임을 올림"),
        ("MANDATE_APPROVE", "자동 실행 위임 승인", "요청자·버전 작성자가 아닌 승인권자가 위임함"),
        ("MANDATE_REJECT", "자동 실행 위임 반려", "위임하지 않음 (사유)"),
        ("MANDATE_REVOKE", "자동 실행 위임 해제", "위임을 거둠 (사유)"),
        ("MANDATE_ORDER", "위임 결재", "위임된 전략 신호를 위임 승인자 이름으로 결재까지 올림"),
        ("MANDATE_CONFIRM", "위임 주문 사후 확인", "위임으로 나간 주문을 다음 영업일에 사람이 확인함"),
        ("STRATEGY_BACKTEST", "전략 실험", "전략 버전을 원장 종가로 돌려 보고 결과를 남김"),
        ("BOND_ISSUE", "채권 종목 등록", "채권 종목의 발행 조건과 현금흐름표를 넣음 (조건을 바로잡으면 다음 버전)"),
        ("PRICE_ADD", "평가가격 입력", "평가가격을 넣거나 파일로 올리거나 전일 가격을 이월함"),
        ("PRICE_DECIDE", "평가가격 판정", "승인 대기인 평가가격을 채택하거나 버림"),
        ("REBALANCE_SCHEDULE", "리밸런싱 일정 지정", "계좌의 정기 리밸런싱 주기·대상을 적용 시작일과 함께 정함"),
        ("REBALANCE_RUN", "리밸런싱 실행", "정기·수동 리밸런싱을 계산하고 주문안을 결재 요청함"),
        ("CHART_ACCOUNT_ADD", "세목 계정 추가", "기본 계정 아래 세목 계정을 만듦 (코드는 상위 계정의 다음 세목)"),
        ("CHART_ACCOUNT_SET", "계정과목 변경", "계정명이나 사용 여부를 바꿈 (이력 한 행)"),
        ("TEMPLATE_ADD", "사용자 분개 모형 추가", "기본 모형 하나에 조건(자산 유형·시장)을 더한 모형을 만듦"),
        ("TEMPLATE_SET", "분개 모형 변경", "모형의 이름·조건·참고·사용이나 줄의 계정을 새 버전으로 쌓음"),
        ("ETF_PDF_LOAD", "ETF 구성종목 적재", "받은 KIS 응답이나 KRX PDF 엑셀을 기준일의 구성종목으로 넣음 (R-154)"),
        ("USER_SET", "사용자 정보 변경", "사용자의 이름·부서·상태(사용·정지·퇴사)를 바꿈"),
        ("ROLE_ADD", "권한 그룹 추가", "화면 권한을 묶는 권한 그룹을 만듦"),
        ("ROLE_SET", "권한 그룹 변경", "권한 그룹의 이름·설명·사용 여부를 바꿈"),
        ("ROLE_SCREEN", "화면 권한 변경", "권한 그룹이 화면마다 갖는 권한(권한 없음·조회·조회·처리)을 바꿈"),
        ("ROLE_ASSIGN", "권한 그룹 배정", "사용자를 권한 그룹에 넣음"),
        ("ROLE_UNASSIGN", "권한 그룹 배정 해제", "사용자를 권한 그룹에서 뺌"),
        ("USER_PASSWORD", "비밀번호 설정", "사용자의 비밀번호를 정함 (관리자가 정하면 첫 로그인 때 변경 필요)"),
        ("USER_UNLOCK", "로그인 잠금 해제", "5번 틀려 잠긴 사용자를 풂"),
        ("ANNOUNCE_RULE", "공지 규칙 저장", "공지를 추가·수정·삭제함 (판을 쌓음)"),
        ("DEV_REQUEST", "개발 요청", "현업이 개발 요청서 1판을 올림 (요청번호 DR- + 네 자리)"),
        ("DEV_EDIT", "개발 요청 수정", "요청자가 요청서를 고쳐 새 판을 쌓음 (IT 접수 전이나 보완 요청 때)"),
        ("DEV_STEP", "개발 요청 단계", "접수·보완 요청·AI 해석·설계 확정·테스트·배포 승인 같은 단계 이력 한 행"),
        ("DEV_EVIDENCE", "개발 증적", "회의록·의견·메일 원문·링크·첨부 파일이나 PR을 요청에 남김"),
        ("DEV_DEPLOY", "운영 배포 기록", "운영 폴더의 dev deploy가 커밋·적용 마이그레이션·verify 결과를 남김"),
        ("AI_SOURCE", "AI 소스 반출 설정", "개발 해석이 소스·스펙을 외부 LLM에 보내도 되는지 켜거나 끔 (권한 관리)"),
        ("BASKET_SAVE", "바스켓 저장", "이름 붙인 바스켓을 추가·수정·삭제함 (판을 쌓음)"),
        ("MARKET_HOURS", "거래시간 저장", "날짜별 거래시간을 등록하거나 지움 (판을 쌓음)"),
        ("TERM_PRODUCT", "단기금융 상품 등록", "RP·발행어음·MMF·CP 상품 하나를 등록함 (R-164)"),
        ("TERM_RECORD", "단기금융 기록", "단기금융 가입·이율 변경·MMF 기준가·상환·환매를 원장에 기록함 (R-164, R-167)"),
        ("ASSET_RECON", "자산현황 맞춰 보기", "증권사 자산현황 숫자를 받아 원장과 맞춰 본 회차를 남김 (R-167)"))),
    CodeGroup("UPLOAD_KIND", "업로드 종류", "일괄 업로드(R-108)로 넣는 기준정보. 엑셀 시트 이름이에요.", "upload_rows.kind", (
        ("COMPANY", "법인", "법인·법인 정보·ERP 회사코드"),
        ("ACCOUNT", "위탁계좌", "위탁계좌와 상태"),
        ("USER", "사용자", "결재 사용자"),
        ("RIGHT", "결재권한", "주문 작성·주문 승인(1건 한도, 셀프 승인)·권한 관리"),
        ("LIMIT_KIND", "한도종류", "투자 지침 한도 종류"),
        ("GUIDE", "투자지침", "투자 지침(한도 묶음)"),
        ("GUIDE_LIMIT", "지침한도", "지침별 한도"),
        ("ACCOUNT_GUIDE", "계좌지침", "계좌별 투자 지침 매핑"),
        ("COMPANY_ACCOUNT", "법인계정", "법인 ERP의 계정과목표"),
        ("ACCOUNT_MAP", "계정매핑", "MiniSTP 계정 → 법인 계정 (기본 매핑)"),
        ("TEMPLATE_MAP", "모형매핑", "분개 모형 줄 → 법인 계정 (계정 매핑을 줄 단위로 덮어씀)"),
        ("ERP_SETTING", "ERP설정", "ERP 전표유형·통화"),
        ("OPENING", "기초잔고", "법인 장부가로 계좌의 원장 첫날 (예수금·종목별 보유)"),
        ("FEE_RATE", "계좌수수료", "계좌별 위탁수수료율·절사 단위 (적용시작일 이력)"),
        ("COMMON_CODE", "공통코드", "공통코드명·설명 (운영자 그룹은 코드 추가·사용 여부도)"))),
    CodeGroup("UPLOAD_ACTION", "업로드 행 처리", "업로드 파일의 행을 지금 DB와 비교한 결과.", "upload_rows.action", (
        ("NEW", "새로", "DB에 없던 것을 넣음"),
        ("CHANGE", "바뀜", "있던 것의 값을 바꿈 (이력형은 새 행)"),
        ("SAME", "같음", "지금 값과 같아서 건너뜀"),
        ("ERROR", "오류", "넣을 수 없는 행 (하나라도 있으면 파일 전체를 거부)"))),
    CodeGroup("UPLOAD_OUTCOME", "업로드 결과", "일괄 업로드 파일 하나의 결과.", "upload_batches.outcome", (
        ("APPLIED", "적용", "오류 행이 없어 파일 전체를 넣음"),
        ("REFUSED", "거부", "오류 행이 있어 아무것도 넣지 않음"))),
    CodeGroup("DISCLOSE_METHOD", "공시 기준선 계산 방식", "기준선이 고르는 계산 (R-123). 계산이 프로그램에 있어 코드는 더하지 않고 이름·설명만 고쳐요. 기준선은 STP-5400에서 만들어요.",
              "disclosure_rules.method", (
        ("CROSS_STEP", "넘음·내려감 + 변동폭", "기준선을 넘거나 내려갈 때, 기준선 이상에서 마지막 보고보다 변동폭 이상 바뀔 때 (예 대량보유 5%, 1%p)"),
        ("CROSS_ANY", "넘음·내려감 + 수량 변동", "기준선을 넘거나 내려갈 때, 기준선 이상에서 수량이 바뀔 때마다 (예 주요주주 10%)"),
        ("CROSS_UP", "넘을 때만", "기준선을 넘을 때만 (예 기업결합 15%)"))),
    CodeGroup("DUE_KIND", "보고 기한 방식", "보고 기한을 세는 방식 (R-123). 숫자 N은 기준선마다 정해요.", "disclosure_dues.due_kind", (
        ("BUSINESS_DAYS", "N영업일", "사건일 다음 영업일부터 N번째 영업일 (휴장일 달력)"),
        ("CALENDAR_DAYS", "N일", "사건일부터 N일 뒤, 휴장일이면 다음 영업일"),
        ("NEXT_MONTH_DAY", "다음 달 N일", "사건일이 속한 달의 다음 달 N일, 휴장일이면 다음 영업일"))),
    CodeGroup("HOLD_PURPOSE", "보유 목적", "대량보유 보고의 보유 목적 (자본시장법 147조). 목적마다 기한이 달라요.", "disclosure_dues.purpose", (
        ("ANY", "목적 무관", "보유 목적에 맞는 기한 행이 없을 때 쓰는 기본 기한 (기한 행에만)"),
        ("CONTROL", "경영권 영향", "발행회사 경영권에 영향을 주려는 목적"),
        ("GENERAL", "일반투자", "경영권 영향은 아니지만 단순투자도 아님 (배당·지배구조 요구 등)"),
        ("PASSIVE", "단순투자", "법률상 보장된 주주 권리만 행사"))),
    CodeGroup("DISCLOSE_KIND", "공시 사건 종류", "기준선에 대해 일어난 일 (R-123).", "disclosure_events.kind", (
        ("UP", "기준선 넘음", "기준선 아래에서 기준선 이상으로"),
        ("DOWN", "기준선 아래로", "마지막 보고가 기준선 이상이었는데 기준선 아래로"),
        ("STEP", "변동폭 넘음", "기준선 이상에서 마지막 보고보다 변동폭 이상 바뀜"),
        ("CHANGE", "수량 변동", "기준선 이상에서 수량이 바뀜"),
        ("NONE", "사유 없음 (다시 찾음)", "같은 날을 다시 찾아 보니 보고 사유가 없어짐 (앞 행을 대체)"))),
    CodeGroup("FILING_STATUS", "공시 처리", "찾은 사건을 어떻게 닫았나 (R-123).", "disclosure_filings.status", (
        ("FILED", "보고함", "DART 접수번호와 제출일을 적음"),
        ("NOT_REQUIRED", "보고 불필요", "보고하지 않아도 되는 까닭을 적음"))),
    CodeGroup("STRATEGY_KIND", "전략 종류", "전략 명세가 고르는 계산 (R-128). 계산이 프로그램에 있어 코드는 더하지 않고 이름·설명만 고쳐요.",
              "strategy_versions.kind", (
        ("MAX_WEIGHT", "최대 편입", "한 종목을 한도(지침 종목 비중 또는 직접 정한 %)에서 여유만큼 아래까지 채우고, 넘으면 다음 영업일 시가에 팔아요"),
        ("TARGET_WEIGHTS", "목표 비중", "여러 종목을 목표 비중(%)에 맞추고, 허용 폭을 벗어난 종목만 다음 영업일 시가에 사고팔아요"),
        ("PAIR_SWITCH", "페어 전환", "두 종목 종가 비율이 최근 N영업일 평균에서 기준 % 넘게 벌어지면 비싼 쪽 보유분을 팔고 싼 쪽을 페어 몫(총자산 %)까지 다음 영업일 시가에 사요. 공매도 없음 (R-166)"))),
    CodeGroup("STRATEGY_EVENT", "전략 처리", "전략 버전의 승인 이력 (R-128). 승인·반려는 그 버전을 쓴 사람이 아닌 승인권자만 해요.",
              "strategy_events.action", (
        ("REQUEST", "승인 요청", "버전을 승인권자에게 올림 (처음 또는 중지 뒤)"),
        ("APPROVE", "승인", "그 버전을 쓴 사람이 아닌 승인권자가 승인. 이 버전만 신호를 계산해요"),
        ("REJECT", "반려", "승인하지 않음 (사유). 고쳐서 새 버전으로 올려요"),
        ("STOP", "중지", "운용 중인 버전을 멈춤 (사유). 다시 승인 요청할 수 있어요"))),
    CodeGroup("STRATEGY_STATUS", "전략 상태", "전략 버전의 지금 상태 (R-128). 승인 이력의 마지막 행과 더 새 승인 버전에서 정해져요.",
              None, (
        ("DRAFT", "작성 중", "아직 승인 요청하지 않은 버전"),
        ("REQUESTED", "승인 요청", "승인권자의 승인·반려를 기다림"),
        ("ACTIVE", "운용 중", "승인된 최신 버전. 매일 신호를 계산해요"),
        ("REJECTED", "반려", "승인하지 않은 버전"),
        ("STOPPED", "중지", "운용하다 멈춘 버전"),
        ("SUPERSEDED", "끝남", "더 새 버전이 승인되어 물러난 버전"),
        ("WAITING", "블록 대기", "버전이 아직 없고, 번역이 블록이 없어 멈춰 블록 요청서를 기다리는 전략 (R-166)"))),
    CodeGroup("AI_JOB_KIND", "AI 작업 종류", "사람이 AI에게 맡기는 일 (R-129). 처리는 프로그램에 있어 코드는 더하지 않고 이름·설명만 고쳐요.",
              "ai_jobs.kind", (
        ("TRANSLATE", "전략 번역", "운용역 문장을 전략 명세 초안으로 옮김. 모르는 말은 질문으로 돌려주고, 없는 블록은 요청서로 모아요"),
        ("ASK", "질문", "원장·대사·보유·지침을 읽기 도구로 찾아 답함. 사실도 판단(의견)도 묻고, 주문은 만들지 않아요. 사람이 채택·보류·기각해요"),
        ("CHECK", "회귀 시험", "모델을 바꾸기 전 승인된 원문을 다시 번역해 명세가 같은지 봄"),
        ("ACTION", "실행 요청", "일회성 주문·편입비 조정을 주문안으로 옮김. 수량·지침 검사는 시스템이 하고, 사람이 주문 화면으로 넘겨 결재 요청해요"),
        ("DEV", "개발 해석", "IT가 맡긴 개발 요청을 지금 소스·스펙·화면 정의로 읽고 해석서를 씀 (R-158). 코드는 고치지 않고 계좌가 없어요"),
        ("QUICK", "간편 질문", "화면 옆 간편 AI에 물은 짧은 질문 (R-165). 읽기만 하고 답과 함께 처리할 화면을 열어 줘요. 무거운 질문은 질문(ASK)으로 AI 작업함에 맡겨요"))),
    CodeGroup("AI_JOB_STATUS", "AI 작업 상태", "AI 작업의 지금 상태 (R-129). 작업 이력의 마지막 행이고, 행이 없으면 대기예요.",
              None, (
        ("QUEUED", "대기", "작업자가 아직 집지 않음"),
        ("RUNNING", "처리 중", "작업자가 처리하고 있음"),
        ("DONE", "완료", "결과가 나옴"),
        ("QUESTION", "질문 있음", "문장이 모호해 AI가 되물음. 답을 달면 이어서 새 작업이 돼요"),
        ("FAILED", "실패", "호출 오류, 한도 초과, 킬 스위치 등으로 끝내지 못함"),
        ("CANCELED", "취소", "시작 전에 맡긴 사람이 거둠"))),
    CodeGroup("AI_EFFORT", "AI 노력 수준", "모델이 얼마나 깊이 생각할지 (R-130). 높을수록 느리고 비싸요.", "ai_calls.effort", (
        ("low", "낮음", "짧은 요약·분류"),
        ("medium", "보통", "질문 답 (기본)"),
        ("high", "높음", "전략 번역·실행 요청"),
        ("xhigh", "매우 높음", "어려운 번역"),
        ("max", "최대", "가장 어려운 일. 비용이 가장 커요"))),
    CodeGroup("AI_CALL_OUTCOME", "AI 호출 결과", "모델 호출 한 번의 결과 (R-129).", "ai_calls.outcome", (
        ("OK", "정상", "답을 받음"),
        ("ERROR", "오류", "연결·한도·서버 오류로 답을 못 받음"),
        ("REFUSED", "거절", "모델이 안전 사유로 답하지 않음"),
        ("BLOCKED", "막음", "보내기 전에 우리 통제(킬 스위치·법인 설정·한도)가 막음. 밖으로 나간 것 없음"))),
    CodeGroup("AI_REVIEW", "AI 결과 검토", "AI의 답·주문안에 대한 사람의 판단 (R-129).", "ai_job_reviews.verdict", (
        ("ADOPT", "채택", "의견대로 하기로 함 (주문은 사람이 따로 써요)"),
        ("HOLD", "보류", "더 보기로 함"),
        ("DISMISS", "기각", "받아들이지 않음"))),
    CodeGroup("AI_LIMIT_SCOPE", "AI 한도 범위", "하루 호출 수·비용 한도를 거는 범위 (R-130). 걸린 한도 중 하나라도 넘으면 막아요.",
              "ai_limits.scope", (
        ("ALL", "전체", "모든 호출 합계"),
        ("COMPANY", "법인", "법인 하나의 호출 합계"),
        ("USER", "사용자", "사용자 한 명이 맡긴 일의 호출 합계"),
        ("KIND", "작업 종류", "작업 종류 하나의 호출 합계"))),
    CodeGroup("AI_WORKER_EVENT", "AI 작업자 기록", "작업자 프로세스의 시작·살아 있음·멈춤 (R-130).", "ai_worker_events.event", (
        ("START", "시작", "작업자가 떴음"),
        ("BEAT", "살아 있음", "1분마다 남기는 신호"),
        ("STOP", "멈춤", "작업자가 내려감"))),
    CodeGroup("BLOCK_KIND", "블록 종류", "전략 명세를 이루는 블록의 갈래 (R-131).", "block_requests.block_kind", (
        ("SOURCE", "데이터 출처", "가격·재무·외부 파일 같은 입력"),
        ("METRIC", "지표", "입력으로 계산하는 값 (비중, 괴리율, PER 등)"),
        ("CONDITION", "조건", "지표를 비교하는 규칙"),
        ("ACTION", "동작", "사기·팔기·맞추기"),
        ("TIMING", "실행 시점", "언제 계산하고 언제 주문하나"))),
    CodeGroup("BLOCK_REQUEST_STATUS", "블록 요청 상태", "블록 요청서의 지금 상태 (R-131). 처리 이력의 마지막 행이고, 행이 없으면 접수예요.",
              None, (
        ("OPEN", "접수", "아직 검토 전"),
        ("REVIEW", "검토 중", "만들지 보는 중"),
        ("NEED_DATA", "데이터 필요", "데이터를 먼저 들여야 함"),
        ("OUT_OF_SCOPE", "범위 밖", "규제·구조상 만들지 않음 (사유)"),
        ("BUILDING", "개발 중", "사람이 만들고 리뷰하는 중"),
        ("DONE", "완료", "블록이 생겨 기다리던 전략을 다시 번역할 수 있음"))),
    CodeGroup("MANDATE_EVENT", "위임 처리", "자동 실행 위임의 승인 이력 (R-132). 요청자·버전 작성자가 아닌 승인권자만 승인·반려해요.",
              "strategy_mandate_events.action", (
        ("APPROVE", "승인", "위임함. 이 버전의 신호가 승인자 이름으로 결재까지 가요"),
        ("REJECT", "반려", "위임하지 않음 (사유)"),
        ("REVOKE", "해제", "위임을 거둠 (사유)"))),
    CodeGroup("MANDATE_STATUS", "위임 상태", "자동 실행 위임의 지금 상태 (R-132). 승인 이력·기간·전략 버전·사후 확인에서 정해져요.",
              None, (
        ("REQUESTED", "승인 대기", "승인권자의 승인·반려를 기다림"),
        ("PENDING", "시작 전", "승인됐지만 시작일 전"),
        ("ACTIVE", "위임 중", "신호가 결재까지 자동으로 가요"),
        ("SUSPENDED", "정지", "사후 확인 안 한 위임 주문이 쌓였거나 법인이 위임을 껐거나 킬 스위치가 켜짐"),
        ("RELEASED", "버전 바뀜", "위임한 버전이 운용 중이 아님. 새 버전은 다시 위임받아요"),
        ("EXPIRED", "만료", "끝일이 지남"),
        ("REVOKED", "해제", "승인권자가 거둠"),
        ("REJECTED", "반려", "승인하지 않음"))),
    CodeGroup("DEV_CATEGORY", "개발 요청 구분", "현업 개발 요청의 갈래 (R-158). 제도 도입·원장·회계 로직은 설계 확정 때 회의록이 있어야 해요.",
              "dev_request_texts.category", (
        ("POLICY", "제도 도입", "법령·회계기준·세법 같은 제도가 바뀌어 처리 방식이 달라짐 (회의록 필수)"),
        ("LEDGER", "원장·회계 로직", "원장 계산·분개·평가·마감 로직을 바꿈 (회의록 필수)"),
        ("NEW_SCREEN", "화면 신설", "없던 화면을 만듦"),
        ("SCREEN", "화면 개선", "있는 화면의 칸·버튼·조회를 고침"),
        ("CONTROL", "통제·권한", "결재·권한·지침 같은 통제를 더하거나 바꿈"),
        ("INTERFACE", "외부 연동", "증권사·ERP·공공 데이터와 주고받는 것"),
        ("OTHER", "기타", "위에 없는 요청"))),
    CodeGroup("DEV_STATUS", "개발 요청 상태", "개발 요청의 지금 상태 (R-158). 단계 이력의 마지막 행이고 순서는 DB가 지켜요.",
              "dev_request_events.status", (
        ("SUBMITTED", "요청", "① 현업이 요청서를 올림 (IT 접수 전엔 고칠 수 있어요)"),
        ("RETURNED", "보완 요청", "① IT가 사유와 함께 돌려보냄. 요청자가 고쳐 다시 요청해요"),
        ("REJECTED", "반려", "② IT가 하지 않기로 함 (사유)"),
        ("ACCEPTED", "접수", "② IT가 확인하고 담당을 정함. 요청서는 잠겨요"),
        ("AI_REQUESTED", "AI 해석 중", "③ IT가 AI에게 해석을 맡김 (LLM 요청번호)"),
        ("AI_DONE", "AI 해석 완료", "③ AI가 해석서를 씀 (요약·근거·대안·영향·질문)"),
        ("AI_QUESTION", "AI 질문", "③ AI가 대안을 쓰기 전에 확인할 것을 물음"),
        ("AI_FAILED", "AI 해석 실패", "③ 호출 오류·킬 스위치·소스 반출 꺼짐·취소로 해석서가 없음"),
        ("AI_SKIPPED", "해석 생략", "③ IT가 사유를 남기고 AI 해석을 건너뜀"),
        ("DESIGNED", "설계 확정", "④ IT가 채택한 대안과 설계 요지를 남김"),
        ("DEVELOPING", "개발 중", "④ IT가 개발함 (PR·브랜치)"),
        ("TEST_REQUESTED", "테스트 요청", "⑤ IT가 검수자(기본 요청자)에게 테스트를 맡김"),
        ("TEST_FAILED", "테스트 반려", "⑤ 검수자가 사유와 함께 돌려보냄"),
        ("TESTED", "테스트 완료", "⑤ 검수자가 통과시킴"),
        ("RELEASE_APPROVED", "배포 승인", "⑥ 개발한 사람이 아닌 배포 승인권자가 승인함"),
        ("DEPLOYED", "배포 완료", "⑥ 운영 폴더의 dev deploy가 커밋·마이그레이션·verify를 남김"),
        ("CLOSED", "종료", "요청자가 운영에서 확인하고 끝냄"),
        ("CANCELED", "취소", "요청자(접수 전)나 IT가 거둠 (사유)"))),
    CodeGroup("DEV_INTERPRETATION", "AI 해석서 상태", "AI 해석서 한 판의 모양 (R-158).", "dev_interpretations.status", (
        ("DRAFT", "해석안", "요구 요약·근거·대안과 추천·영향 범위·확인 질문을 모두 씀"),
        ("QUESTIONS", "질문만", "확인할 것이 있어 대안을 쓰기 전에 물음. 답을 넣어 다시 맡겨요"))),
    CodeGroup("DEV_EVIDENCE", "개발 증적 종류", "개발 요청에 쌓는 판단 근거 (R-158). 고치거나 지울 수 없어요.", "dev_evidence.kind", (
        ("MEETING", "회의록", "회의 참석자·결정 사항 (제도 도입·원장 로직은 설계 확정 전에 꼭)"),
        ("COMMENT", "의견", "요청자·IT·검수자의 의견 한 줄"),
        ("MAIL", "메일 원문", "주고받은 메일·협업 툴 글을 그대로 붙임"),
        ("LINK", "외부 링크", "협업 툴·문서의 주소"),
        ("FILE", "첨부 파일", "파일 내용과 sha256 (10MB까지, 명령 dev evidence --file)"))),
    CodeGroup("DEV_RECORD", "개발 기록 종류", "단계마다 남는 개발 기록 (R-158).", "dev_records.kind", (
        ("DESIGN", "설계 확정", "채택한 해석서 판·대안과 설계 요지"),
        ("PR", "개발 PR", "PR 번호·브랜치·커밋"),
        ("TEST", "테스트 결과", "검수자의 통과·반려와 의견"),
        ("DEPLOY", "운영 배포", "운영 커밋·적용 마이그레이션·스펙·ERD 판·verify 결과"))),
    CodeGroup("BOND_CLASS", "채권 분류", "채권 종목의 종류 (R-134). 지금은 국고채만 받아요.", "bond_issues.bond_class", (
        ("KTB", "국고채권", "정부가 발행한 국채. 신용손실을 0으로 봐요"),)),
    CodeGroup("BOND_INTEREST_TYPE", "채권 이자 유형", "이자를 주는 방식 (R-134).", "bond_issues.interest_type", (
        ("COUPON", "이표채", "이자 주기마다 표면이자를 지급하고 만기에 원금을 한 번에 상환해요"),)),
    CodeGroup("BOND_DAY_COUNT", "채권 일수 계산", "경과이자와 이자 발생의 일수 기준 (R-134).", "bond_issues.day_count", (
        ("ACT_ACT", "실제일수/실제일수", "실제 경과 일수 ÷ 그 이자 기간의 실제 일수 (국고채 관행)"),)),
    CodeGroup("BOND_MOVE_KIND", "채권 보유 변동 유형", "채권 보유 원장의 한 줄이 생긴 이유 (R-135~R-138).",
              "bond_position_ledger.kind", (
                  ("BUY", "매수", "액면과 장부금액이 늘고, 치른 경과이자가 미수수익에 더해져요"),
                  ("SELL", "매도", "액면과 장부금액(이동평균)이 줄고 처분손익이 생겨요"),
                  ("ACCRUAL", "이자 발생", "그날까지의 이자를 미수수익으로 잡아요"),
                  ("COUPON", "이자 지급", "이표를 받아 미수수익이 줄어요"),
                  ("REDEMPTION", "만기 상환", "원금을 받고 보유가 끝나요"))),
    CodeGroup("TERM_MOVE_KIND", "단기금융 보유 변동 유형", "단기금융 보유 원장의 한 줄이 생긴 이유 (R-164).",
              "term_position_ledger.kind", (
                  ("PLACE", "가입", "원금이 늘어요 (추가 입금 포함)"),
                  ("RATE", "이율 변경", "금액은 그대로, 그날부터 이자가 새 이율로 쌓여요"),
                  ("ACCRUAL", "이자 발생", "그날까지의 이자를 미수수익으로 잡아요"),
                  ("REDEEM", "상환", "원금·이자를 받아 원금과 미수수익이 줄어요"),
                  ("PRICE", "기준가 반영", "MMF 기준가로 평가조정이 바뀌어요 (R-167)"))),
    CodeGroup("ASSET_RECON_GROUP", "자산현황 묶음", "증권사 투자계좌자산현황을 원장과 맞춰 보는 자산 묶음 (R-167).",
              "asset_recons.group_code", (
                  ("STOCK", "주식", "주식·ETF·ETN. 잔고 대사가 종목별로 맞춰요"),
                  ("BOND", "채권", "채권 잔고 대사가 맞춰요"),
                  ("FUND", "펀드·MMF", "원장의 MMF 평가금액과 맞춰 봐요"),
                  ("ELS", "ELS·DLS", "아직 원장에 없는 자산이라 증권사에 있으면 차이예요"),
                  ("RP_NOTE", "RP·발행어음", "원장의 원금 + 미수이자와 맞춰 봐요"),
                  ("BILL", "CD·CP·전단채", "원장의 매입금액 + 쌓인 할인액과 맞춰 봐요"),
                  ("OTHER", "그 밖", "IMA·랩·신탁·해외·금현물·외화 등 원장에 없는 자산"),
                  ("CASH", "예수금", "예수금 대사가 맞춰요"),
                  ("TOTAL", "합계", "증권사가 준 합계"))),
    CodeGroup("ASSET_RECON_SOURCE", "자산현황 출처", "증권사 자산현황 숫자를 어디서 받았는지 (R-167).", "asset_recons.source", (
        ("BROKER", "증권사 조회", "증권사 투자계좌자산현황 조회로 받음 (실전 계좌만)"),
        ("MANUAL", "직접 입력", "증권사 화면(HTS 0891 계좌 자산비중)의 숫자를 옮겨 적음"))),
    CodeGroup("PRICE_TYPE", "평가가격 유형", "평가가격이 어떤 값인지 (R-149).", "valuation_prices.price_type", (
        ("CLOSE", "종가", "시장의 그날 종가"),
        ("QUOTE", "현재가", "받은 시각의 시장 가격"),
        ("MODEL", "평가사·이론가", "시장에서 직접 관측하지 않은 값 (민평 수익률로 계산한 가격 등)"),
        ("CARRIED", "전일 가격 이월", "그날 가격이 없어 직전 채택 가격을 사람이 그대로 쓰기로 함"))),
    CodeGroup("PRICE_SOURCE", "평가가격 출처",
              "평가가격을 어디서 받았는지 (R-149). 같은 날 여러 출처가 있으면 위에서부터 채택해요.", "valuation_prices.source", (
                  ("MANUAL", "손 입력", "사람이 넣거나 바로잡은 값. 다른 출처보다 앞서요"),
                  ("FSC_KRX", "금융위 채권시세", "공공데이터포털 금융위원회 채권시세정보 (한국거래소 종가, 다음 영업일 제공)"),
                  ("FILE", "파일", "CSV 파일로 올린 값"),
                  ("BROKER", "증권사", "증권사 연결이 준 값"))),
    CodeGroup("PRICE_DECISION", "평가가격 판정", "평가가격을 쓸지에 대한 판정 (R-150).", "valuation_price_decisions.decision", (
        ("ACCEPT", "채택", "평가에 쓸 수 있음"),
        ("REJECT", "버림", "평가에 쓰지 않음"))),
    CodeGroup("PRICE_STATUS", "평가가격 상태", "판정으로 정해지는 평가가격의 상태 (R-150).", "valuation_prices_v.status", (
        ("ACCEPTED", "채택", ""),
        ("REJECTED", "버림", ""),
        ("HOLD", "승인 대기", "검증에 걸려 사람의 판정을 기다림"))),
    CodeGroup("ETF_PDF_SOURCE", "ETF 구성종목 출처", "ETF 구성종목을 어디서 받았는지 (R-154). 같은 날 KRX가 있으면 KRX를 써요.",
              "etf_pdf_loads.source", (
        ("KIS", "KIS 구성종목시세", "매일 받는 비중 상위 30개, 남은 비중은 '기타' 한 줄"),
        ("KRX", "KRX PDF 엑셀", "KRX 정보데이터시스템 [13108]에서 내려받은 전체 구성"))),
)


def seed_rows() -> tuple[list[tuple], list[tuple]]:
    """(group rows, code rows) of the seed, in the column order of the two tables."""
    groups = [(g.group_id, g.name, g.description, g.used_by, g.fixed) for g in SEED]
    codes = [(g.group_id, code, name, desc or None, i)
             for g in SEED for i, (code, name, desc) in enumerate(g.codes, 1)]
    return groups, codes


def seed(conn: psycopg.Connection) -> None:
    """Insert the seed into a new database."""
    groups, codes = seed_rows()
    with conn.cursor() as cur:
        cur.executemany("insert into code_groups (group_id, name, description, used_by, fixed)"
                        " values (%s, %s, %s, %s, %s)", groups)
        cur.executemany("insert into common_codes (group_id, code, name, description, sort_order)"
                        " values (%s, %s, %s, %s, %s)", codes)


def seed_sql() -> str:
    """The same seed as SQL. The migrations' inserts were written from it; a test compares the two results."""
    def lit(v) -> str:
        if v is None:
            return "null"
        if isinstance(v, bool):
            return "true" if v else "false"
        if isinstance(v, int):
            return str(v)
        return "'" + str(v).replace("'", "''") + "'"
    groups, codes = seed_rows()
    out = ["insert into code_groups (group_id, name, description, used_by, fixed) values"]
    out.append(",\n".join("    (" + ", ".join(lit(v) for v in g) + ")" for g in groups) + ";")
    out.append("insert into common_codes (group_id, code, name, description, sort_order) values")
    out.append(",\n".join("    (" + ", ".join(lit(v) for v in c) + ")" for c in codes) + ";")
    return "\n".join(out) + "\n"


def program_codes() -> dict[str, set[str]]:
    """The codes the program itself defines, by group. `check()` holds the table to them."""
    from . import approval
    from .accounts import STATUSES
    from .instruments import AssetType, Market
    from .ledger import ADJUSTMENT_ACCOUNTS, BOND_MOVE_KINDS, DIVIDEND_STATUSES, TERM_MOVE_KINDS, Side
    from . import cash, closeboard, erp, group_orders
    from .master_db import MATCH_STATUSES
    from . import valuation_prices
    from .rights import ACTION_TYPES
    from .oms import OrderStatus
    from .recon import Cause, Status
    from .limits import MEASURES as LIMIT_MEASURES
    from .risk import REASON_TEXT
    from .store.postgres import EVENT_TYPES
    from . import asset_catalog
    from . import ai_ops, allocation, announcements, asset_allocation, blocks, bonds, dev, disclosures, login, mandates, rebalance, screen_rights, strategy_ops, upload
    return {
        "ACCOUNT_STATUS": set(STATUSES),
        "ACCOUNT_TYPE": set(asset_catalog.ACCOUNT_TYPES),
        "ORDER_ROUTE": set(asset_catalog.ORDER_ROUTES),
        "MARKET": {m.value for m in Market},
        "ASSET_TYPE": {a.value for a in AssetType},
        "BOND_CLASS": set(bonds.BOND_CLASSES), "BOND_INTEREST_TYPE": set(bonds.INTEREST_TYPES),
        "BOND_DAY_COUNT": set(bonds.DAY_COUNTS),
        "BOND_MOVE_KIND": set(BOND_MOVE_KINDS),
        "TERM_MOVE_KIND": set(TERM_MOVE_KINDS),
        "EVENT_TYPE": set(EVENT_TYPES),
        "ORDER_SIDE": {s.value for s in Side},
        "ORDER_STATUS": {s.value for s in OrderStatus},
        "ORDER_REJECT": {r for r in REASON_TEXT if r},
        "RECON_STATUS": {s.value for s in Status} | {"RESOLVED"},   # RESOLVED is written by the judgment row
        "RECON_CAUSE": {c.value for c in Cause},
        "AUDIT_CHANNEL": set(audit.CHANNELS),
        "AUDIT_OUTCOME": set(audit.OUTCOMES),
        "AUDIT_ACTION": set(audit.ACTIONS),
        "CORPORATE_ACTION_TYPE": set(ACTION_TYPES),
        "DIVIDEND_STATUS": set(DIVIDEND_STATUSES),
        "ADJUSTMENT_REASON": set(ADJUSTMENT_ACCOUNTS),
        "SECURITY_GROUP": set(MASTER_GROUPS),
        "MASTER_MATCH": set(MATCH_STATUSES),
        "USER_RIGHT": set(approval.RIGHTS),
        "USER_STATUS": set(screen_rights.USER_STATUSES),
        "SCREEN_ACCESS": set(screen_rights.ACCESS),
        "LOGIN_EVENT": set(login.EVENTS),
        "APPROVAL_ACTION": set(approval.ACTIONS),
        "REQUEST_STATUS": set(approval.STATUSES),
        "ORDER_TYPE": set(approval.ORDER_TYPES),
        "SEND_OUTCOME": set(approval.SEND_OUTCOMES),
        "ERP_EXPORT_UNIT": set(erp.UNITS.values()),
        "ERP_EXPORT_STATUS": set(erp.EXPORT_STATUSES),
        "CLOSE_STEP_STATE": set(closeboard.STATE_CODES.values()),
        "LIMIT_MEASURE": set(LIMIT_MEASURES),
        "CLOSE_DAY_STATE": set(closeboard.DAY_STATE_CODES.values()),
        "UPLOAD_KIND": set(upload.KINDS),
        "UPLOAD_ACTION": set(upload.ACTIONS),
        "UPLOAD_OUTCOME": set(upload.OUTCOMES),
        "BOOK_PURPOSE": set(allocation.PURPOSES),
        "PRICE_TYPE": set(valuation_prices.PRICE_TYPES),
        "PRICE_SOURCE": set(valuation_prices.SOURCES),
        "PRICE_DECISION": set(valuation_prices.DECISIONS),
        "PRICE_STATUS": set(valuation_prices.STATUSES),
        "RATIO_EVENT": set(allocation.RATIO_EVENTS),
        "ALLOC_FIX_STATUS": set(allocation.FIX_STATUSES),
        "BOOK_MOVE_STATUS": set(cash.MOVE_STATUSES),
        "GROUP_ORDER_STATUS": set(group_orders.STATUSES),
        "TARGET_OVER_BUY": set(asset_allocation.OVER_BUY),
        "REBALANCE_FREQUENCY": set(rebalance.FREQUENCIES),
        "REBALANCE_SCOPE": set(rebalance.SCOPES),
        "REBALANCE_KIND": set(rebalance.KINDS),
        "REBALANCE_STATUS": set(rebalance.STATUSES),
        "ANNOUNCE_SCOPE": set(announcements.SCOPES),
        "ANNOUNCE_METHOD": set(announcements.METHODS),
        "ANNOUNCE_REPEAT": set(announcements.REPEATS),
        "ANNOUNCE_SOURCE": set(announcements.SOURCES),
        "ANNOUNCE_LEVEL": set(announcements.LEVELS),
        "DISCLOSE_METHOD": set(disclosures.METHODS),
        "DUE_KIND": set(disclosures.DUE_KINDS),
        "HOLD_PURPOSE": set(disclosures.PURPOSES) | {"ANY"},
        "DISCLOSE_KIND": set(disclosures.KINDS),
        "FILING_STATUS": set(disclosures.FILING_STATUSES),
        "STRATEGY_KIND": set(strategy_ops.KINDS),
        "STRATEGY_EVENT": set(strategy_ops.EVENTS),
        "STRATEGY_STATUS": set(strategy_ops.STATUSES),
        "AI_JOB_KIND": set(ai_ops.KINDS),
        "AI_JOB_STATUS": set(ai_ops.STATUSES),
        "AI_EFFORT": set(ai_ops.EFFORTS),
        "AI_CALL_OUTCOME": set(ai_ops.OUTCOMES),
        "AI_REVIEW": set(ai_ops.REVIEWS),
        "AI_LIMIT_SCOPE": set(ai_ops.LIMIT_SCOPES),
        "AI_WORKER_EVENT": set(ai_ops.WORKER_EVENTS),
        "BLOCK_KIND": set(blocks.KINDS),
        "BLOCK_REQUEST_STATUS": set(blocks.STATUSES),
        "MANDATE_EVENT": set(mandates.EVENTS),
        "MANDATE_STATUS": set(mandates.STATUSES),
        "DEV_CATEGORY": set(dev.CATEGORIES),
        "DEV_STATUS": set(dev.STATUSES),
        "DEV_INTERPRETATION": set(dev.INTERPRETATION_STATUSES),
        "DEV_EVIDENCE": set(dev.EVIDENCE),
        "DEV_RECORD": set(dev.RECORDS),
    }


# ---------- reading ----------

def list_groups(conn: psycopg.Connection) -> list[tuple]:
    """(group_id, name, description, used_by, fixed, codes in use, codes switched off)."""
    return conn.execute(
        "select g.group_id, g.name, g.description, g.used_by, g.fixed,"
        " count(c.code) filter (where c.in_use), count(c.code) filter (where not c.in_use)"
        " from code_groups g left join common_codes c using (group_id)"
        " group by g.group_id order by g.group_id").fetchall()


def list_codes(conn: psycopg.Connection, group_id: str) -> list[tuple]:
    """(code, name, description, in_use) of one group, in display order."""
    _group(conn, group_id)
    return conn.execute("select code, name, description, in_use from common_codes where group_id = %s"
                        " order by sort_order, code", (group_id,)).fetchall()


def names(conn: psycopg.Connection, group_id: str) -> dict[str, str]:
    """code -> name of one group, for showing a code with its name."""
    return dict(conn.execute("select code, name from common_codes where group_id = %s", (group_id,)).fetchall())


def _group(conn: psycopg.Connection, group_id: str) -> tuple:
    row = conn.execute("select group_id, name, fixed from code_groups where group_id = %s", (group_id,)).fetchone()
    if row is None:
        raise OpsError(f"없는 코드 그룹이에요: {group_id}. code list로 확인해 주세요.")
    return row


def _code(conn: psycopg.Connection, group_id: str, code: str) -> tuple:
    _group(conn, group_id)
    row = conn.execute("select code, name, in_use from common_codes where group_id = %s and code = %s",
                       (group_id, code)).fetchone()
    if row is None:
        raise OpsError(f"{group_id}에 없는 코드예요: {code}. code list {group_id}로 확인해 주세요.")
    return row


# ---------- changing (the console only; the screens read) ----------

def rename(conn: psycopg.Connection, group_id: str, code: str, name: str, description: str | None = None) -> str:
    """Change a code's name (and its description when one is given). Returns the old name."""
    old = _code(conn, group_id, code)[1]
    if not name.strip():
        raise OpsError("코드명을 넣어 주세요.")
    with conn.transaction():
        conn.execute("update common_codes set name = %s, description = coalesce(%s, description)"
                     " where group_id = %s and code = %s", (name.strip(), description, group_id, code))
        # common_codes is not append-only (a name is a label, not a fact): the old name is kept here
        audit.record(conn, "CODE_RENAME", target=f"{group_id}.{code}",
                     detail={"from": old, "to": name.strip(), "description": description})
    return old


def set_in_use(conn: psycopg.Connection, group_id: str, code: str, in_use: bool) -> None:
    """Switch a code off (or back on). A code that old rows carry is never deleted."""
    _, _, fixed = _group(conn, group_id)
    _code(conn, group_id, code)
    if fixed:
        raise OpsError(f"{group_id}는 프로그램이 정한 코드라서 끌 수 없어요. 코드명만 바꿀 수 있어요 (code rename).")
    with conn.transaction():
        conn.execute("update common_codes set in_use = %s where group_id = %s and code = %s", (in_use, group_id, code))
        audit.record(conn, "CODE_USE", target=f"{group_id}.{code}", detail={"in_use": in_use})


def add_group(conn: psycopg.Connection, group_id: str, name: str, description: str = "") -> None:
    """A group the operator owns: its codes can be added and switched off from the console."""
    if not GROUP_ID_RE.match(group_id):
        raise OpsError(f"코드 그룹 ID는 영문 대문자로 시작하는 대문자·숫자·밑줄이에요 (예: MEMO_KIND). 받은 값: {group_id}")
    if not name.strip():
        raise OpsError("코드 그룹명을 넣어 주세요.")
    if conn.execute("select 1 from code_groups where group_id = %s", (group_id,)).fetchone():
        raise OpsError(f"이미 있는 코드 그룹이에요: {group_id}")
    with conn.transaction():
        conn.execute("insert into code_groups (group_id, name, description, fixed) values (%s, %s, %s, false)",
                     (group_id, name.strip(), description.strip() or None))
        audit.record(conn, "CODE_GROUP_ADD", target=group_id,
                     detail={"name": name.strip(), "description": description.strip() or None})


def require_open(conn: psycopg.Connection, group_id: str) -> None:
    """코드를 더할 수 있는 그룹인지: 프로그램이 정한 그룹은 아니에요."""
    _, _, fixed = _group(conn, group_id)
    if fixed:
        raise OpsError(f"{group_id}는 프로그램이 정한 코드라서 여기서 코드를 늘릴 수 없어요. "
                       "프로그램과 스키마를 함께 바꾸는 변경이에요 (마이그레이션).")


def add_code(conn: psycopg.Connection, group_id: str, code: str, name: str, description: str = "") -> None:
    require_open(conn, group_id)
    if not code.strip() or not name.strip():
        raise OpsError("코드와 코드명을 넣어 주세요.")
    if conn.execute("select 1 from common_codes where group_id = %s and code = %s", (group_id, code)).fetchone():
        raise OpsError(f"이미 있는 코드예요: {group_id} {code}")
    last = conn.execute("select coalesce(max(sort_order), 0) from common_codes where group_id = %s",
                        (group_id,)).fetchone()[0]
    with conn.transaction():
        conn.execute("insert into common_codes (group_id, code, name, description, sort_order) values (%s, %s, %s, %s, %s)",
                     (group_id, code.strip(), name.strip(), description.strip() or None, last + 1))
        audit.record(conn, "CODE_ADD", target=f"{group_id}.{code.strip()}",
                     detail={"name": name.strip(), "description": description.strip() or None})


# ---------- 목적·활용 (STP-4600, 12/4 사용자, 12/5 두 열로): 코드를 더하면 무엇이 달라지나 ----------
# 공통코드는 이름표예요. 코드를 더해도 프로그램이 그 값을 다르게 계산하지는 않아요. 그래서 그룹마다 코드를 더한 뒤
# 무엇이 되고 무엇은 개발이 따로 있어야 하는지를 화면에 적어요.

# 운영자 그룹이 저장되는 컬럼 -> 그 코드를 고르는 화면
USED_ON = {
    "ledger_books.fund_source": "장부 관리(STP-4410)의 자금 출처",
    "instrument_asset_classes.class_code": "자산군 지정(STP-4310)과 목표 자산배분(STP-5300)",
    "instrument_asset_classes.subclass_code": "자산군 지정(STP-4310)의 상세분류",
}
TERM_GROUP = "TERM"   # 용어 사전 (terms.py, STP-4610)


def usage(group_id: str, used_by: str | None, fixed: bool) -> tuple[str, str]:
    """(목적, 활용) 한 그룹의. 12/5 사용자: 목적(개발 필요 · 바로 사용 · 정보성 · 용어 사전)과 활용을 나눠 짧게."""
    if fixed:
        return ("개발 필요", "코드명만 바꿔요. 새 코드는 개발로 더해요.")
    if group_id == TERM_GROUP:
        return ("용어 사전", "영어 코드를 만드는 단어예요. 용어 사전(STP-4610)에서 더해요.")
    if used_by:
        return ("바로 사용", f"{USED_ON.get(used_by, used_by)}에서 골라요.")
    return ("정보성", "목록에만 있어요. 쓰려면 개발 요청이 필요해요.")


def effect(conn: psycopg.Connection, group_id: str) -> str:
    """코드를 더한 뒤 화면에 보이는 한 문장 (활용)."""
    row = conn.execute("select used_by, fixed from code_groups where group_id = %s", (group_id,)).fetchone()
    return usage(group_id, row[0], row[1])[1] if row else ""


# ---------- the check ----------

_LITERAL = re.compile(r"'((?:[^']|'')*)'::")


def _check_list(conn: psycopg.Connection, table: str, column: str) -> set[str] | None:
    """The values a CHECK constraint allows for one column, or None when it has no such list."""
    rows = conn.execute(
        "select pg_get_constraintdef(c.oid) from pg_constraint c"
        " join pg_class t on t.oid = c.conrelid join pg_namespace n on n.oid = t.relnamespace"
        " join pg_attribute a on a.attrelid = t.oid and a.attnum = any (c.conkey)"
        " where c.contype = 'c' and n.nspname = current_schema() and t.relname = %s and a.attname = %s"
        "   and cardinality(c.conkey) = 1", (table, column)).fetchall()
    for (definition,) in rows:      # e.g. CHECK ((status = ANY (ARRAY['OPEN'::text, 'CLOSED'::text])))
        found = {m.replace("''", "'") for m in _LITERAL.findall(definition)}
        if found and "~" not in definition and "<>" not in definition:   # a pattern or "not empty" is no code list
            return found
    return None


# Columns that store the codes of a group whose `used_by` names another column: checked the same way.
SAME_CODES = {"order_request_lines.side": "ORDER_SIDE",
              "unallocated_executions.side": "ORDER_SIDE", "group_orders.side": "ORDER_SIDE",
              "close_steps.asset_type": "ASSET_TYPE", "asset_rules.asset_type": "ASSET_TYPE", "asset_types.asset_type": "ASSET_TYPE", "asset_types.account_type": "ACCOUNT_TYPE", "bond_position_ledger.kind": "BOND_MOVE_KIND", "term_position_ledger.kind": "TERM_MOVE_KIND", "bond_orders.side": "ORDER_SIDE", "bond_order_acks.outcome": "ORDER_ACK", "bond_order_requests.side": "ORDER_SIDE", "bond_order_approvals.action": "APPROVAL_ACTION", "bond_order_requests_v.status": "REQUEST_STATUS", "bond_order_requests_v.side": "ORDER_SIDE", "valuation_prices.price_type": "PRICE_TYPE", "valuation_prices.source": "PRICE_SOURCE", "valuation_price_decisions.decision": "PRICE_DECISION", "valuation_prices_v.status": "PRICE_STATUS", "valuation_prices_v.price_type": "PRICE_TYPE", "valuation_prices_v.source": "PRICE_SOURCE", "company_accounts.normal_side": "NORMAL_SIDE",
              "company_template_maps.side": "NORMAL_SIDE", "company_template_maps.asset_type": "ASSET_TYPE",
              "institution_listings.source": "INST_SOURCE",
              "institution_industries.source": "INST_SOURCE",
              "allocation_targets.class_code": "ASSET_CLASS",
              "ai_model_settings.job_kind": "AI_JOB_KIND", "ai_model_settings.effort": "AI_EFFORT",
              "journal_template_versions.asset_type": "ASSET_TYPE",
              "journal_template_lines.side": "NORMAL_SIDE",
              "rebalance_runs.scope": "REBALANCE_SCOPE"}
# Columns that hold only part of a group (보유 목적: 'ANY'는 기한 행에만): only a value missing from the group is a problem.
# 상태 그룹의 '대기'·'접수'는 이력 행이 없을 때라 이력 컬럼에는 없어요.
SUBSET_CODES = {"instrument_master.market": "MARKET",          # 주식 마스터 파일은 채권시장이 없어요 (v2.39)
                "journal_template_versions.market": "MARKET",  # 사용자 모형의 시장 조건은 주식 시장만 (채권은 v2.46)
                "company_hold_purposes.purpose": "HOLD_PURPOSE", "disclosure_events.purpose": "HOLD_PURPOSE",
                "ai_job_events.status": "AI_JOB_STATUS", "block_request_events.status": "BLOCK_REQUEST_STATUS",
                "mcp_calls.outcome": "AI_CALL_OUTCOME",
                "term_products.asset_type": "ASSET_TYPE"}     # 단기금융 상품은 RP·발행어음·MMF·CP만 (v2.56, v2.59)


def check(conn: psycopg.Connection) -> list[str]:
    """Where the code table has drifted from the schema, the program or the stored data. Empty when it has not."""
    problems = []
    groups = {g[0]: g for g in conn.execute("select group_id, name, used_by, fixed from code_groups").fetchall()}
    codes: dict[str, set[str]] = {g: set() for g in groups}
    for g, code in conn.execute("select group_id, code from common_codes").fetchall():
        codes[g].add(code)

    def diff(gid: str, where: str, expected: set[str], subset: bool = False) -> None:
        missing, extra = sorted(expected - codes[gid]), sorted(codes[gid] - expected)
        if missing:
            problems.append(f"{gid}: {where}에는 있는데 공통코드에 없는 코드 {', '.join(missing)}")
        if extra and groups[gid][3] and not subset:
            problems.append(f"{gid}: 공통코드에는 있는데 {where}에 없는 코드 {', '.join(extra)}")

    for gid, expected in program_codes().items():
        if gid not in groups:
            problems.append(f"{gid}: 프로그램이 쓰는 코드 그룹인데 공통코드에 없어요")
        else:
            diff(gid, "프로그램", expected)
    where = [(gid, used_by) for gid, (_, _, used_by, _) in sorted(groups.items()) if used_by]
    where += [(gid, col) for col, gid in sorted(SAME_CODES.items()) if gid in groups]
    where += [(gid, col) for col, gid in sorted(SUBSET_CODES.items()) if gid in groups]
    for gid, used_by in where:
        table, _, column = used_by.partition(".")
        exists = conn.execute(
            "select 1 from information_schema.columns where table_schema = current_schema()"
            " and table_name = %s and column_name = %s", (table, column)).fetchone()
        if not exists:
            problems.append(f"{gid}: 쓰는 곳 {used_by}이 스키마에 없어요")
            continue
        allowed = _check_list(conn, table, column)
        if allowed is not None:
            diff(gid, f"스키마 제약({used_by})", allowed, used_by in SUBSET_CODES)
        stored = {r[0] for r in conn.execute(
            sql.SQL("select distinct {}::text from {} where {} is not null").format(
                sql.Identifier(column), sql.Identifier(table), sql.Identifier(column)))}
        unnamed = sorted(stored - codes[gid])
        if unnamed:
            problems.append(f"{gid}: {used_by}에 저장돼 있는데 코드명이 없는 값 {', '.join(unnamed)}")
    from .closeboard import master_problems     # 마감 점검 단계 기준과 점검 로직 (R-105)
    return problems + master_problems(conn)
