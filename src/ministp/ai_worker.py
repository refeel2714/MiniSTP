"""AI 작업자 (R-129, D11 S2): 맡긴 일을 하나씩 집어 Claude에게 보내고, 결과와 호출 기록을 남겨요.

화면과 주문 경로는 이 프로세스를 기다리지 않아요(별도 프로세스 `ministp ai worker`). 보내기 전에 킬 스위치·법인
설정·하루 한도를 보고, 보내는 글은 법인 설정대로 가려요. 모델은 읽기 도구만 부르고, 쓰는 일은 전략 번역의
`submit_translation` 하나예요: 명세를 검증해 맡긴 사람 이름의 '작성 중' 버전으로 저장하고, 승인은 다른 사람이 해요.
실행 요청의 `submit_order_plan`은 주문안을 검증해 작업 결과에만 남겨요(주문·결재 요청을 만들지 않아요). 사람이
주문 화면(STP-1210)으로 넘겨 결재 요청해요. 개발 해석(R-158)은 소스·스펙 읽기 도구(`dev_tools`)로 개발 요청을 해석하고
`submit_interpretation`으로 해석서만 남겨요(코드를 고치거나 단계를 넘기지 않아요).

호출은 Anthropic Python SDK로 직접 해요(Managed Agents가 아님): 도구가 이 PC의 DB를 읽어야 하고, 호출마다 보낸
내용·마스킹·비용을 우리 표에 남기고, 도구마다 읽기 전용 관문을 둬야 해서 직접 도구 루프를 돌려요.
인증은 `ant auth login`(브라우저 로그인) 또는 이 PC의 ANTHROPIC_API_KEY. 키는 저장하지 않아요.
"""
import datetime as dt
import inspect
import json
import socket
import time
import typing
from collections.abc import Callable
from dataclasses import dataclass, field

from . import ai_ops, audit, blocks
from . import strategy_ops as so
from .ai_ops import CallRecord, Job, Masker

MAX_ROUNDS = 8              # 도구 왕복 상한 (넘으면 실패로 끝내요)
ROUNDS = {"DEV": 20}        # 개발 해석은 소스를 여러 번 찾아 읽어요
RESULT_CHARS = 6000         # 도구 결과 하나를 보낼 때 자르는 길이
SENT_CHARS = 60000          # 호출 기록에 남기는 보낸 내용 상한
FALLBACK_BETA = "server-side-fallback-2026-07-01"

SYSTEM_BASE = """너는 MiniSTP(법인 주식투자 원장, "체결이 곧 전표다")의 AI 작업자야. 운용역·회계 담당자가 맡긴 일을 해.
- 도구는 읽기 전용이야. 주문·승인·취소·마감·판단을 하는 도구는 없어. 그런 일은 사람이 할 일(화면 번호)로 안내해.
- 숫자는 도구 결과만 근거로 쓰고 지어내지 마. 답에는 사람이 같은 숫자를 볼 수 있는 화면 번호(STP-0000)를 함께 적어.
- 법인명·사람 이름·계좌번호는 가려져(C0001, A0001, 사용자 ID, '(가림)') 보일 수 있어. 가려진 값을 추측하지 마.
- 한국어로, 짧고 분명하게 써."""

TRANSLATE = """지금 할 일: 운용역이 쓴 전략 문장을 전략 명세(JSON)로 옮기기. 명세는 아래 블록만 조합해. 블록에 없는 것을 지어내지 마.
블록 카탈로그:
{catalog}
명세 모양 (값은 문자열 숫자):
- 최대 편입: {{"kind": "MAX_WEIGHT", "symbol": "005930", "cap": "GUIDE" 또는 "25", "buffer_pp": "0.5", "band_pp": "0.5", "side": "BOTH|BUY|SELL", "basis": "CLOSE", "execute": "NEXT_OPEN"}}
- 목표 비중: {{"kind": "TARGET_WEIGHTS", "weights": {{"005930": "20", "069500": "30"}}, "band_pp": "1", "side": "BOTH|BUY|SELL", "basis": "CLOSE", "execute": "NEXT_OPEN"}}
- 페어 전환: {{"kind": "PAIR_SWITCH", "symbol_a": "005930", "symbol_b": "069500", "lookback_days": 20, "threshold_pct": "1", "weight_pct": "20", "band_pp": "0.5", "side": "BOTH", "basis": "CLOSE", "execute": "NEXT_OPEN"}}
  괴리 = 오늘 종가 비율(A÷B) ÷ 최근 lookback_days영업일 평균 비율 − 1. 괴리가 기준을 넘으면 비싼 쪽 보유분을 팔고 싼 쪽을 페어 몫
  (weight_pct, 총자산 %)까지 사요. 공매도는 없어요: '숏'·'롱숏'은 비싼 쪽 보유분 매도로만 옮길 수 있으니 그렇게 옮겼다고 note에 적어.
종목 이름은 find_instrument로 코드를 찾고, '지침 한도'는 guide_limits로 확인해(cap: "GUIDE"). 원장에 종가가 쌓였는지는
price_history·pair_spread로 볼 수 있어(없어도 명세는 만들 수 있고, 신호는 종가가 쌓인 뒤 계산돼).
끝낼 때는 submit_translation을 한 번 불러:
- status "draft": 명세가 문장을 빠짐없이 담을 때. mapping에 문장 조각마다 어느 명세 항목이 되었는지 적어. 문장에 없어 기본값으로
  둔 항목은 note에 적어.
- status "questions": 문장이 모호해 정할 수 없을 때(예: '적당히', 기준 없는 '비싸면', 기간 없는 '평소', 얼마나 살지 없는 페어).
  questions에 운용역에게 물을 것을 적어. 추측해서 채우지 마. 답이 오면 이어서 옮겨.
- status "blocked": 블록이 없어 옮길 수 없을 때(예: 재무지표 PER·PBR·EPS, 업종 분류·업종 평균, 공시·뉴스, 장중 실시간, 주문 없는
  추천). missing_blocks에 필요한 블록을 적어. 블록이 생기면 같은 문장으로 다시 번역해.
도구가 오류를 돌려주면 그 내용을 읽고 고쳐서 다시 불러."""

ASK = """지금 할 일: 질문에 답하기. 사실을 묻는 질문(무엇·왜·얼마)도, 판단을 묻는 질문(어떻게 할까·괜찮을까)도 와.
필요한 도구만 불러 근거를 찾고, 답 끝에 사람이 같은 숫자를 볼 화면 번호를 적어. 답은 마크다운(소제목·목록·표)으로 써도 돼.
판단을 묻는 질문이면 결론을 먼저 쓰고, 의견마다 근거(도구 결과와 화면 번호) / 확신(높음·보통·낮음) / 사람이 할 일을 적어.
- 주문을 만들지 마. 시킨 대로 주문하길 바라면 '실행 요청'으로 맡기라고 안내해. 답은 사람이 읽고 채택·보류·기각을 남겨.
- 지침 한도와 어긋나는 의견은 내지 마. 의견이 없으면 '의견 없음'과 까닭을 적어.
- 가격 추이는 price_history, 두 종목 괴리(페어)는 pair_spread로 봐. 둘 다 원장이 받은 종가뿐이야. 종가가 없는 종목의 가격은
  지어내지 말고 '원장에 종가 없음'이라고 적어.
- 표나 엑셀로 자료를 달라고 하면, 필요한 도구를 (행이 잘리지 않게 limit을 넉넉히) 부른 뒤 attach_table로 그 결과 표를 붙여.
  숫자를 답에 옮겨 적지 마. 시스템이 도구 결과 행을 그대로 엑셀 시트로 만들어. 답에는 무엇을 붙였는지와 기준(기준일·평가 기준)을 짧게 적어."""

ACTION = """지금 할 일: 사람이 시킨 일회성 실행(주문, 편입비 조정)을 주문안으로 옮기기. 너는 주문을 내지 않아. 주문안은
사람이 주문 화면(STP-1210)으로 넘겨 결재 요청하고, 승인은 다른 사람이 해. 수량·비중·지침 검사는 시스템이 지금 가격·보유·
주문가능금액으로 다시 계산해.
먼저 holdings로 보유를, 종목 이름은 find_instrument로 코드를, '지침 한도'는 guide_limits로, 기준 가격은 price_history로
확인해. 끝낼 때는 submit_order_plan을 한 번 불러:
- status "plan" + spec: 비중을 맞추라는 말(예: 'KODEX 200을 20%로', '삼성전자를 한도까지'). 모양은
  {"kind": "TARGET_WEIGHTS", "weights": {"069500": "20"}, "side": "BOTH|BUY|SELL"} 또는
  {"kind": "MAX_WEIGHT", "symbol": "005930", "cap": "GUIDE" 또는 "25", "buffer_pp": "0.5", "side": "BOTH|BUY|SELL"}.
  비중 분모는 총자산(보유 평가 + 결제 후 예수금). 허용 폭(band_pp)은 말이 없으면 "0"(목표에 바로 맞춤).
  '사기만'·'팔기만'이면 side를 BUY·SELL로.
- status "plan" + orders: 수량을 정한 말(예: 'KODEX 200 100주 사'). 모양은 [{"symbol": "069500", "side": "BUY", "qty": 100}].
  금액을 말하면(예: '500만 원어치') 지금 가격으로 내린 정수 수량을 적고 note에 계산을 적어.
- spec과 orders는 한 번에 하나만. summary에 주문안을 한 줄로 적어.
- status "questions": 종목·방향·크기를 정할 수 없을 때(예: '좀 줄여'). questions에 물을 것을 적어. 추측해서 채우지 마.
- status "blocked": 주문안으로 옮길 수 없는 일(장중 조건·예약 주문, 공매도, 다른 계좌, 지침·권한을 바꾸는 일, 주문 취소 등).
  reason에 까닭과 사람이 할 일(화면 번호)을 적어.
지침 한도를 넘기는 주문안은 내지 마. 도구가 오류를 돌려주면 그 내용을 읽고 고쳐서 다시 불러."""

DEV = """지금 할 일: 현업이 쓴 시스템 개발 요청서를 IT 담당자를 도와 1차로 해석하기. 너는 코드를 고치지 않고 단계를 넘기지 않아.
해석서만 써. 설계 확정·개발·테스트·배포는 사람이 해.
1. 요청서를 읽고 요구를 한두 문장으로 요약해.
2. 지금 시스템이 그 부분을 어떻게 하는지 도구로 찾아 읽어: source_search로 찾고 source_read로 읽어. 규칙은 spec_rule,
   화면은 screen_def, 계정·분개 모형은 chart_accounts·journal_templates, 비슷한 요청은 dev_requests.
   사실마다 근거(ref)를 'src/ministp/파일.py:줄'(줄 범위 '12-30'도 돼), 'R-153', 'STP-4500' 가운데 하나로 달아.
   읽지 않은 것은 근거로 쓰지 마. 근거가 틀리면 submit_interpretation이 오류를 돌려줘.
3. 방향 설계: 대안을 2~3개 내고 하나만 추천해. 대안마다 원장 로직(원장 계산·분개·verify·시산표)을 바꾸는지, 스키마를 바꾸는지,
   규모(S·M·L), 위험을 적어. 원장 로직을 바꾸지 않고 요구를 채우는 대안이 있으면 그것부터 봐.
   이 시스템의 원칙: 원장·기준정보 표는 쌓기만 함(수정·삭제 금지, 이력 행), 스키마를 바꾸면 다음 마이그레이션 번호와
   ERD 판을 올림, 사용자가 정하는 값은 공통코드, 화면은 YAML 정의 + 조회·처리 트랜잭션, 같은 일은 명령으로도.
4. 영향 범위(추천 대안): 표·스키마, 로직(파일), 화면, 스펙 규칙, 시험.
5. 확인 질문: 업무·제도 해석처럼 사람(현업·IT·세무·회계)이 정해야 할 것. 추측해서 정하지 마.
요청이 모호해 대안을 낼 수 없으면 status "questions"로 요약·근거·질문만 내.
끝낼 때 submit_interpretation을 한 번 불러. 글 답은 짧게 써(해석서가 본문이야)."""

QUICK = """지금 할 일: 화면 옆 간편 AI의 짧은 질문에 답하기 (R-165). 사람은 지금 보는 화면에서 물었고, [지금 화면]에 그 화면과
조회조건·고른 행이 있어. 그 화면 기준으로 답해.
- 결론부터 세 문장 안팎으로 짧게. 소제목·표는 쓰지 마. 숫자는 도구 결과에서만.
- 사람이 처리(주문·승인·마감·정정)해야 하면 직접 하지 말고, open_screen으로 그 일을 할 화면을 조건과 함께 열어 줘(1~3개).
  사람이 그 화면에서 버튼을 눌러 처리해. 답만으로 끝나는 질문이면 open_screen을 부르지 않아도 돼.
- 길게 정리하거나 엑셀·문서가 필요한 질문이면 답 대신 'AI 작업함(STP-9100)에 질문으로 맡겨 주세요'라고만 써."""

PROMPTS = {"TRANSLATE": "translate_v2", "ASK": "ask_v3", "CHECK": "translate_v2", "ACTION": "action_v2",
           "DEV": "dev_v1", "QUICK": "quick_v1"}

READ_FOR = {   # 작업 종류마다 모델에게 주는 읽기 도구 (agent_tools.ReadTools의 메서드)
    "TRANSLATE": ("find_instrument", "guide_limits", "holdings", "strategies", "price_history", "pair_spread"),
    "CHECK": ("find_instrument", "guide_limits"),
    "ASK": ("holdings", "account_overview", "ledger_events", "explain_event", "trial_balance", "order_blotter",
            "recon_status", "close_check", "nav_change", "price_alerts", "find_instrument", "guide_limits",
            "strategies", "price_history", "pair_spread"),
    "ACTION": ("holdings", "account_overview", "find_instrument", "guide_limits", "order_blotter", "price_history"),
    "QUICK": ("holdings", "account_overview", "ledger_events", "explain_event", "trial_balance", "order_blotter",
              "recon_status", "close_check", "nav_change", "price_alerts", "find_instrument", "guide_limits"),
    # 개발 해석은 dev_tools.SourceTools의 메서드 (소스·스펙·화면 정의·기준정보, 거래 원장은 읽지 않아요)
    "DEV": ("list_files", "source_search", "source_read", "spec_rule", "screen_def", "chart_accounts",
            "journal_templates", "dev_requests"),
}
IMPACT = ("tables", "logic", "screens", "rules", "tests")

INTERPRET_TOOL = {
    "name": "submit_interpretation",
    "description": "개발 요청 해석서를 낸다. 근거(ref)가 실제 파일:줄·규칙·화면인지 확인해서 틀리면 오류로 돌려준다(고쳐서 다시 "
                   "부른다). 해석서는 요청에 판으로 쌓이고, IT가 읽고 설계를 정한다. 코드는 아무도 바꾸지 않는다.",
    "input_schema": {
        "type": "object",
        "properties": {
            "status": {"type": "string", "enum": ["draft", "questions"]},
            "summary": {"type": "string", "description": "요구 요약 (한두 문장)"},
            "facts": {"type": "array", "description": "지금 시스템이 하는 것과 그 근거", "items": {
                "type": "object", "properties": {
                    "text": {"type": "string"},
                    "ref": {"type": "string", "description": "src/ministp/x.py:120, src/ministp/x.py:120-140, R-153, STP-4500"}},
                "required": ["text", "ref"]}},
            "options": {"type": "array", "description": "대안 2~3개, 추천은 하나", "items": {
                "type": "object", "properties": {
                    "title": {"type": "string"}, "approach": {"type": "string"},
                    "ledger_change": {"type": "boolean"}, "schema_change": {"type": "boolean"},
                    "size": {"type": "string", "enum": ["S", "M", "L"]}, "risks": {"type": "string"},
                    "recommended": {"type": "boolean"}},
                "required": ["title", "approach", "ledger_change", "schema_change", "recommended"]}},
            "impact": {"type": "object", "description": "추천 대안의 영향 범위", "properties": {
                k: {"type": "array", "items": {"type": "string"}} for k in IMPACT}},
            "questions": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["status", "summary"],
    },
}

SUBMIT_TOOL = {
    "name": "submit_translation",
    "description": "번역 결과를 낸다. 명세는 검증해서 맞지 않으면 오류로 돌려준다(고쳐서 다시 부른다). draft는 맡긴 "
                   "사람 이름의 '작성 중' 버전으로 저장되고 승인은 다른 사람이 한다.",
    "input_schema": {
        "type": "object",
        "properties": {
            "status": {"type": "string", "enum": ["draft", "questions", "blocked"]},
            "spec": {"type": "object", "description": "status가 draft일 때 명세"},
            "mapping": {"type": "array", "items": {"type": "object", "properties": {
                "quote": {"type": "string"}, "field": {"type": "string"}, "value": {"type": "string"}},
                "required": ["quote", "field"]}},
            "questions": {"type": "array", "items": {"type": "string"}},
            "missing_blocks": {"type": "array", "items": {"type": "object", "properties": {
                "block_code": {"type": "string", "description": "영문 소문자_숫자, 예 pair_spread"},
                "block_kind": {"type": "string", "enum": list(blocks.KINDS)},
                "summary": {"type": "string"}, "quote": {"type": "string"}},
                "required": ["block_code", "block_kind", "quote"]}},
            "note": {"type": "string"},
        },
        "required": ["status"],
    },
}


PLAN_TOOL = {
    "name": "submit_order_plan",
    "description": "실행 요청의 주문안을 낸다. 주문·결재 요청은 만들지 않고 작업 결과에만 남는다. 수량·비중·지침 검사는 "
                   "시스템이 지금 모습으로 다시 계산하고, 사람이 주문 화면(STP-1210)으로 넘겨 결재 요청한다. "
                   "맞지 않으면 오류로 돌려준다(고쳐서 다시 부른다).",
    "input_schema": {
        "type": "object",
        "properties": {
            "status": {"type": "string", "enum": ["plan", "questions", "blocked"]},
            "spec": {"type": "object", "description": "비중을 맞추는 주문안 (TARGET_WEIGHTS 또는 MAX_WEIGHT)"},
            "orders": {"type": "array", "description": "수량을 정한 주문안", "items": {"type": "object", "properties": {
                "symbol": {"type": "string"}, "side": {"type": "string", "enum": ["BUY", "SELL"]},
                "qty": {"type": "integer"}}, "required": ["symbol", "side", "qty"]}},
            "summary": {"type": "string", "description": "주문안 한 줄 (예: KODEX 200 20%로 맞춤)"},
            "questions": {"type": "array", "items": {"type": "string"}},
            "reason": {"type": "string", "description": "status가 blocked일 때 까닭과 사람이 할 일"},
            "note": {"type": "string"},
        },
        "required": ["status"],
    },
}


MAX_TABLES = 5               # 답 하나에 붙이는 표 (엑셀 시트) 수
TABLE_TOOL = {
    "name": "attach_table",
    "description": "답에 엑셀로 받을 표를 붙인다(사람이 표·엑셀·자료로 달라고 할 때). 숫자를 옮겨 적지 않는다: 이 작업에서 "
                   "이미 부른 읽기 도구의 결과 표에서 열만 고르면, 시스템이 그 결과 행을 그대로 엑셀 시트로 만든다. "
                   f"시트마다 한 번({MAX_TABLES}개까지). 같은 도구를 두 번 불렀으면 마지막 결과를 쓴다.",
    "input_schema": {
        "type": "object",
        "properties": {
            "title": {"type": "string", "description": "시트 이름 (31자까지, \\ / ? * [ ] : 없이. 예: 보유 종목)"},
            "tool": {"type": "string", "description": "이미 부른 읽기 도구 이름 (예: holdings)"},
            "tx": {"type": "string", "description": "결과 results[]의 tx (여러 화면을 읽는 도구일 때. 비우면 첫 번째)"},
            "data": {"type": "string", "description": "그 결과 data의 표 이름 (비우면 main)"},
            "columns": {"type": "array", "description": "고를 필드와 한글 머리, 보일 순서대로", "items": {
                "type": "object", "properties": {
                    "key": {"type": "string"}, "label": {"type": "string"},
                    "as": {"type": "string", "enum": ["number", "percent", "text"],
                           "description": "엑셀 표시만 정함 (값은 그대로): percent는 0.25를 25%로, text는 코드처럼 글자로"}},
                "required": ["key", "label"]}},
            "note": {"type": "string", "description": "이 표의 기준 한 줄 (예: 2026-10-26 종가 평가)"},
        },
        "required": ["title", "tool", "columns"],
    },
}


MAX_LINKS = 3                # 간편 질문의 답에 붙이는 화면 이동 버튼 수
SCREEN_TOOL = {
    "name": "open_screen",
    "description": "간편 질문의 답 아래에 '이 화면 열기' 버튼을 붙인다. 사람이 그 화면에서 처리하게 할 때 쓴다(이 도구는 아무것도 "
                   "쓰거나 처리하지 않는다). 화면 번호와 그 화면의 조회조건만 받고, 틀리면 오류로 돌려준다. "
                   f"{MAX_LINKS}개까지.",
    "input_schema": {
        "type": "object",
        "properties": {
            "screen": {"type": "string", "description": "화면 번호 (예: STP-5100)"},
            "label": {"type": "string", "description": "버튼 글 (20자까지, 예: 결재 대기 3건 보기)"},
            "params": {"type": "object", "description": "그 화면의 조회조건 이름 → 값 (예: {\"trade_date\": \"2026-09-28\"}). "
                                                         "자산 탭이 있는 화면은 asset(0 전체, 1 주식, 2 ETF·ETN, 3 채권)도 받는다"},
        },
        "required": ["screen", "label"],
    },
}


class ProviderError(Exception):
    """모델 호출이 실패했어요(연결·한도·서버). 메시지에 키는 없어요."""


@dataclass
class Reply:
    content: list               # 다음 요청에 그대로 돌려보낼 assistant 내용 (SDK 블록 또는 dict)
    blocks: list[dict]          # 우리가 읽는 모양: text / tool_use
    stop_reason: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    fallback: bool = False


class AnthropicProvider:
    """Claude API (Anthropic Python SDK). 지원 모델에는 서버 쪽 대체 모델(fallbacks: "default")을 켜요."""
    external = True
    name = "Claude API"

    def __init__(self, client=None):
        if client is None:
            import anthropic
            client = anthropic.Anthropic()      # ant auth login 또는 ANTHROPIC_API_KEY
        self.client = client

    def create(self, *, model: str, system: str, messages: list, tools: list, max_tokens: int, effort: str) -> Reply:
        import anthropic
        kwargs = {"model": model, "max_tokens": max_tokens, "system": system, "messages": messages,
                  "output_config": {"effort": effort}, "cache_control": {"type": "ephemeral"}}
        if tools:
            kwargs["tools"] = tools
        info = ai_ops.MODELS.get(model)
        if info is None or info.fallback:
            kwargs.update(betas=[FALLBACK_BETA], fallbacks="default")
        try:
            r = self.client.beta.messages.create(**kwargs)
        except anthropic.RateLimitError as e:
            raise ProviderError(f"요청 한도에 걸렸어요 (429): {_short(e)}") from None
        except anthropic.APIStatusError as e:
            raise ProviderError(f"API 오류 {e.status_code}: {_short(e)}") from None
        except anthropic.APIConnectionError as e:
            raise ProviderError(f"연결하지 못했어요: {_short(e)}") from None
        out = []
        for b in r.content:
            if b.type == "text":
                out.append({"type": "text", "text": b.text})
            elif b.type == "tool_use":
                out.append({"type": "tool_use", "id": b.id, "name": b.name, "input": b.input})
        u = r.usage
        fell = any(getattr(e, "type", "") == "fallback_message" for e in (getattr(u, "iterations", None) or []))
        return Reply(r.content, out, r.stop_reason or "", r.model, u.input_tokens or 0, u.output_tokens or 0,
                     getattr(u, "cache_read_input_tokens", 0) or 0, fell)


def _short(e: Exception) -> str:
    return " ".join(str(getattr(e, "message", e)).split())[:300]


class ReplayProvider:
    """녹화한 답을 돌려줘요(시험·샘플·CI). 밖으로 아무것도 보내지 않아요.
    `script`는 답 목록(차례로 씀)이거나, (system, messages, tools)를 받아 답 하나를 주는 함수예요.
    답 모양: {"content": [{"type": "text", ...} | {"type": "tool_use", "id", "name", "input"}],
              "stop_reason": "tool_use"|"end_turn"|"refusal", "input_tokens": 1200, "output_tokens": 300}"""
    external = False
    name = "녹화 답"

    def __init__(self, script):
        self.script = script if callable(script) else list(script)

    @classmethod
    def from_file(cls, path) -> "ReplayProvider":
        """녹화 답 파일(JSON). 두 모양:
        - 답 목록: 차례로 씀 (작업 하나를 시험할 때)
        - 장면 목록: [{"match": "첫 요청에 든 말", "answered": false, "steps": [답, ...]}, ...] — 작업마다 첫 요청(전략 문장·
          질문)에 `match`가 든 장면을 골라, 그 작업 안에서 모델이 답한 횟수대로 `steps`를 줘요. `answered: true`는 운용역이
          질문에 답을 단 뒤 이어진 작업에만 맞아요. 여러 작업을 한 파일로 돌릴 때 써요(예시 전략 3개, CI)."""
        from pathlib import Path
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(data, list) and data and all(isinstance(x, dict) and "match" in x for x in data):
            return cls(scenes(data))
        return cls(data)

    def create(self, *, model: str, system: str, messages: list, tools: list, max_tokens: int, effort: str) -> Reply:
        if callable(self.script):
            step = self.script(system, messages, tools)
        elif self.script:
            step = self.script.pop(0)
        else:
            raise ProviderError("녹화한 답이 다 떨어졌어요")
        content = step.get("content", [])
        stop = step.get("stop_reason") or ("tool_use" if any(b.get("type") == "tool_use" for b in content)
                                           else "end_turn")
        return Reply(content, content, stop, model, int(step.get("input_tokens", 1200)),
                     int(step.get("output_tokens", 300)), int(step.get("cache_read_tokens", 0)))


def scenes(items: list[dict]) -> Callable:
    """장면 목록 → ReplayProvider가 부르는 함수. 맞는 장면이 없으면 '녹화한 답이 없어요'로 끝나요(지어내지 않아요)."""
    def pick(system, messages, tools):
        first = messages[0]["content"] if messages and isinstance(messages[0]["content"], str) else ""
        answered = any(m["role"] == "user" and isinstance(m["content"], str) and m["content"].startswith("[운용역 답]")
                       for m in messages)
        last_text = max((i for i, m in enumerate(messages) if isinstance(m["content"], str)), default=0)
        rounds = sum(1 for m in messages[last_text + 1:] if m["role"] == "assistant")
        for item in items:
            if item["match"] in first and bool(item.get("answered")) == answered:
                steps = item["steps"]
                return steps[min(rounds, len(steps) - 1)]
        return {"content": [{"type": "text", "text": "이 요청에 맞는 녹화한 답이 없어요."}]}
    return pick


# ---------- 도구 ----------

def _json_type(hint) -> dict:
    args = [a for a in typing.get_args(hint) if a is not type(None)] or [hint]
    t = args[0]
    return {"type": {int: "integer", bool: "boolean", float: "number"}.get(t, "string")}


def tool_def(fn: Callable, name: str) -> dict:
    """ReadTools 메서드 → Claude 도구 정의 (설명 = docstring, 기본값이 없는 인자만 필수)."""
    sig = inspect.signature(fn)
    hints = typing.get_type_hints(fn)
    props, required = {}, []
    for p in sig.parameters.values():
        if p.name == "self":
            continue
        props[p.name] = _json_type(hints.get(p.name, str))
        if p.default is inspect.Parameter.empty:
            required.append(p.name)
    return {"name": name, "description": " ".join((fn.__doc__ or name).split()),
            "input_schema": {"type": "object", "properties": props, "required": required}}


@dataclass
class Session:
    """작업 하나의 도구 실행과 결과."""
    conn: object
    job: Job
    read_tools: object | None
    masker: Masker
    today: dt.date
    source_text: str = ""
    outcome: tuple | None = None            # (상태, 메시지, 결과) — submit_translation·submit_order_plan이 받아들였을 때
    used: list[str] = field(default_factory=list)
    raw: dict = field(default_factory=dict)       # 읽기 도구 이름 → 마지막 결과 (가리기 전, 붙일 표의 출처)
    tables: list = field(default_factory=list)    # attach_table로 붙인 표 (엑셀 시트)
    links: list = field(default_factory=list)     # open_screen으로 붙인 화면 이동 버튼 (간편 질문)

    def names(self) -> tuple[str, ...]:
        return READ_FOR[self.job.kind] if self.read_tools is not None else ()

    def tools(self) -> list[dict]:
        defs = [tool_def(getattr(type(self.read_tools), n), n) for n in self.names()]
        if self.job.kind in ("TRANSLATE", "CHECK"):
            defs.append(SUBMIT_TOOL)
        if self.job.kind == "ACTION":
            defs.append(PLAN_TOOL)
        if self.job.kind == "ASK" and self.read_tools is not None:
            defs.append(TABLE_TOOL)
        if self.job.kind == "DEV":
            defs.append(INTERPRET_TOOL)
        if self.job.kind == "QUICK":
            defs.append(SCREEN_TOOL)
        return defs

    def call(self, name: str, args: dict) -> tuple[object, bool]:
        """(결과, 오류인지). 오류도 모델에게 돌려줘 고치게 해요."""
        from .agent_tools import ToolFailure
        self.used.append(name)
        if name == "submit_translation" and self.job.kind in ("TRANSLATE", "CHECK"):
            try:
                return self.submit(args or {}), False
            except (so.StrategyError, blocks.BlockError, ValueError) as e:
                return {"error": str(e)}, True
        if name == "submit_order_plan" and self.job.kind == "ACTION":
            try:
                return self.submit_plan(args or {}), False
            except (so.StrategyError, ValueError) as e:
                return {"error": str(e)}, True
        if name == "submit_interpretation" and self.job.kind == "DEV":
            try:
                return self.interpret(args or {}), False
            except (ValueError, ToolFailure) as e:
                return {"error": str(e)}, True
        if name == "attach_table" and self.job.kind == "ASK":
            try:
                return self.attach(args or {}), False
            except ValueError as e:
                return {"error": str(e)}, True
        if name == "open_screen" and self.job.kind == "QUICK":
            try:
                return self.open_screen(args or {}), False
            except ValueError as e:
                return {"error": str(e)}, True
        if name not in self.names():
            return {"error": f"이 작업에서 쓸 수 없는 도구예요: {name}"}, True
        try:
            out = getattr(self.read_tools, name)(**(args or {}))
        except (ToolFailure, TypeError) as e:
            return {"error": str(e)}, True
        self.raw[name] = out
        return out, False

    def open_screen(self, args: dict) -> dict:
        """간편 질문의 답에 붙일 화면 이동 (R-165): 있는 화면과 그 화면의 조회조건만. 처리는 사람이 그 화면에서 해요."""
        from .ui.definitions import asset_tabs, load_screens
        if len(self.links) >= MAX_LINKS:
            raise ValueError(f"화면 이동은 {MAX_LINKS}개까지예요")
        screens = _screens(load_screens)
        sid = str(args.get("screen") or "").strip().upper()
        if sid not in screens:
            raise ValueError(f"없는 화면이에요: {sid or '(빈 칸)'}")
        label = " ".join(str(args.get("label") or "").split())
        if not label or len(label) > 20:
            raise ValueError("label(버튼 글)은 1~20자로 적어요")
        s = screens[sid]
        known = {c.name for c in s.conditions}
        params = {}
        for k, v in (args.get("params") or {}).items():
            if k == "asset" and s.assets:
                if str(v) not in {str(a["no"]) for a in asset_tabs(s)}:
                    raise ValueError(f"{sid}의 자산 탭은 {', '.join(str(a['no']) for a in asset_tabs(s))} 가운데 하나예요")
            elif k not in known:
                raise ValueError(f"{sid}에 없는 조회조건이에요: {k} (있는 것: {', '.join(sorted(known)) or '없음'})")
            text = str(v).strip()
            if len(text) > 40:
                raise ValueError(f"조회조건 {k}의 값은 40자까지예요")
            params[k] = text
        if any(x["screen"] == sid and x["params"] == params for x in self.links):
            raise ValueError("같은 화면 이동을 이미 붙였어요")
        self.links.append({"screen": sid, "title": s.title, "label": label, "params": params})
        return {"ok": True, "screen": sid, "title": s.title}

    def attach(self, args: dict) -> dict:
        """답에 붙일 표: 이미 부른 도구의 결과 행을 그대로 (모델이 숫자를 옮겨 적지 않아요). 엑셀 시트 하나가 돼요."""
        from .agent_tools import MAX_ROWS
        title = " ".join(str(args.get("title") or "").split())
        if not title or len(title) > 31 or any(ch in title for ch in "\\/?*[]:"):
            raise ValueError("title(시트 이름)은 31자까지, \\ / ? * [ ] : 없이 적어요")
        if any(t["title"] == title for t in self.tables):
            raise ValueError(f"같은 시트 이름이 벌써 있어요: {title}")
        if len(self.tables) >= MAX_TABLES:
            raise ValueError(f"표는 {MAX_TABLES}개까지 붙여요")
        name = str(args.get("tool") or "")
        out = self.raw.get(name)
        if out is None:
            raise ValueError(f"{name or '(빈 이름)'}은 이 작업에서 아직 부르지 않은 도구예요. 먼저 불러 결과를 본 뒤 붙여요")
        results = out.get("results") or []
        tx = args.get("tx")
        res = next((r for r in results if r.get("tx") == tx), None) if tx else (results[0] if results else None)
        if res is None:
            raise ValueError(f"{name} 결과에 {tx}가 없어요 (있는 것: {', '.join(r.get('tx', '') for r in results)})")
        key = args.get("data") or "main"
        tab = (res.get("data") or {}).get(key)
        if tab is None:
            raise ValueError(f"{res.get('tx')} 결과에 표 {key}가 없어요 (있는 것: {', '.join(res.get('data') or {})})")
        if tab.get("truncated"):
            raise ValueError(f"결과가 {len(tab['rows'])}행에서 잘렸어요(전체 {tab['row_count']}행). "
                             f"limit을 늘려({MAX_ROWS}까지) 다시 부른 뒤 붙여요")
        picked = [c for c in args.get("columns") or [] if isinstance(c, dict)]
        pairs = [(str(c.get("key") or ""), " ".join(str(c.get("label") or "").split())) for c in picked]
        if not 1 <= len(pairs) <= 30:
            raise ValueError("columns에 고를 필드를 1~30개 적어요")
        missing = [k for k, _ in pairs if k not in tab["columns"]]
        if missing:
            raise ValueError(f"결과에 없는 필드예요: {', '.join(missing)} (있는 것: {', '.join(tab['columns'])})")
        if any(not label for _, label in pairs):
            raise ValueError("label(한글 머리)을 모두 적어요")
        numeric = set(tab.get("numeric") or ())
        shown = [c.get("as") or ("number" if k in numeric else "text") for c, (k, _) in zip(picked, pairs)]
        wrong = [k for (k, _), a in zip(pairs, shown) if a not in ("number", "percent", "text")
                 or (a != "text" and k not in numeric)]
        if wrong:
            raise ValueError(f"as는 number·percent·text 중 하나이고, 숫자가 아닌 필드는 text만 돼요: {', '.join(wrong)}")
        self.tables.append({
            "title": title, "tool": name, "tx": res.get("tx"), "screen": res.get("screen"), "data": key,
            "as_of": out.get("as_of"), "note": _clip(" ".join(str(args.get("note") or "").split()), 200),
            "columns": [{"key": k, "label": label, "number": a != "text", "as": a}
                        for (k, label), a in zip(pairs, shown)],
            "rows": [[r.get(k) for k, _ in pairs] for r in tab["rows"]]})
        return {"ok": True, "attached": title, "rows": len(tab["rows"]), "columns": [label for _, label in pairs]}

    def interpret(self, args: dict) -> dict:
        """개발 해석서: 근거가 실제로 있는지 확인하고 작업 결과에 남겨요. 요청의 해석서 판은 작업이 끝날 때 저장돼요."""
        status = args.get("status")
        if status not in ("draft", "questions"):
            raise ValueError("status는 draft, questions 가운데 하나예요")
        summary = " ".join(str(args.get("summary") or "").split())
        if not summary:
            raise ValueError("summary에 요구 요약을 적어 주세요")
        facts = [{"text": " ".join(str(f.get("text") or "").split())[:400], "ref": str(f.get("ref") or "").strip()[:120]}
                 for f in args.get("facts") or [] if isinstance(f, dict) and str(f.get("text") or "").strip()]
        bad = [why for f in facts for why in [self.read_tools.check_ref(f["ref"])] if why]
        if bad:
            raise ValueError("근거를 확인해 주세요: " + "; ".join(bad[:5]))
        options = [{"title": " ".join(str(o.get("title") or "").split())[:120],
                    "approach": str(o.get("approach") or "").strip()[:2000],
                    "ledger_change": bool(o.get("ledger_change")), "schema_change": bool(o.get("schema_change")),
                    "size": str(o.get("size") or "")[:1], "risks": str(o.get("risks") or "").strip()[:600],
                    "recommended": bool(o.get("recommended"))}
                   for o in args.get("options") or [] if isinstance(o, dict) and str(o.get("title") or "").strip()]
        questions = [" ".join(str(q).split())[:400] for q in args.get("questions") or [] if str(q).strip()]
        if status == "draft":
            if not facts:
                raise ValueError("facts에 지금 시스템의 근거를 하나 이상 적어 주세요")
            if not options:
                raise ValueError("options에 대안을 하나 이상 적어 주세요")
            if sum(o["recommended"] for o in options) != 1:
                raise ValueError("추천(recommended) 대안은 하나여야 해요")
        elif not questions:
            raise ValueError("questions에 확인할 것을 적어 주세요")
        impact = {k: [" ".join(str(x).split())[:200] for x in ((args.get("impact") or {}).get(k) or [])][:20]
                  for k in IMPACT}
        it = {"status": status, "summary": summary[:1000], "facts": facts[:30], "options": options[:4],
              "impact": impact, "questions": questions[:10]}
        if status == "draft":
            best = next(o for o in options if o["recommended"])
            message = _clip(f"해석안: 대안 {len(options)}개, 추천 '{best['title']}'"
                            + (f", 확인 질문 {len(questions)}개" if questions else ""), 200)
        else:
            message = _clip(f"확인 질문 {len(questions)}개: {questions[0]}", 200)
        self.outcome = ("DONE" if status == "draft" else "QUESTION", message, {"interpretation": it})
        return {"ok": True, "saved": "해석서를 요청에 남겨요. 설계·개발은 IT가 정해요"}

    def ask_back(self, args: dict) -> dict:
        qs = [str(q).strip() for q in args.get("questions") or [] if str(q).strip()]
        if not qs:
            raise ValueError("questions에 물을 것을 하나 이상 적어 주세요")
        self.outcome = ("QUESTION", " / ".join(qs)[:500], {"status": "questions", "questions": qs})
        return {"ok": True, "saved": "질문으로 돌려줬어요"}

    def submit_plan(self, args: dict) -> dict:
        """실행 요청의 주문안: 검증해서 작업 결과에만 남겨요. 주문·결재 요청은 만들지 않아요."""
        status = args.get("status")
        if status == "questions":
            return self.ask_back(args)
        note = str(args.get("note") or "").strip()[:500]
        if status == "blocked":
            reason = " ".join(str(args.get("reason") or "").split())
            if not reason:
                raise ValueError("reason에 주문안으로 옮길 수 없는 까닭과 사람이 할 일을 적어 주세요")
            self.outcome = ("DONE", _clip(f"주문안으로 옮기지 못했어요: {reason}", 200),
                            {"status": "blocked", "reason": reason[:500], "note": note})
            return {"ok": True}
        if status != "plan":
            raise ValueError("status는 plan, questions, blocked 가운데 하나예요")
        plan = so.normalize_plan({"spec": args.get("spec"), "orders": args.get("orders")})
        syms = so.plan_symbols(plan)
        known = {r[0] for r in self.conn.execute(          # 등록 종목이나 종목 마스터 (find_instrument와 같은 범위)
            "select symbol from instruments where symbol = any(%s) union select symbol from instrument_master"
            " where symbol = any(%s)", (syms, syms))}
        unknown = [s for s in syms if s not in known]
        if unknown:
            raise ValueError(f"등록 종목이나 종목 마스터에 없는 종목이에요: {', '.join(unknown)} (find_instrument로 코드를 찾아요)")
        summary = " ".join(str(args.get("summary") or "").split())[:200] or so.plan_text(plan)
        self.outcome = ("DONE", _clip(f"주문안: {summary}", 200),
                        {"status": "plan", "plan": plan, "summary": summary, "note": note})
        return {"ok": True, "saved": "주문안을 작업 결과에 남겼어요. 수량·비중·묶음 검증은 화면이 지금 모습으로 다시 계산하고, "
                                     "사람이 STP-1210으로 넘겨 결재 요청해요"}

    def submit(self, args: dict) -> dict:
        status = args.get("status")
        if status == "questions":
            return self.ask_back(args)
        if status == "blocked":
            missing = args.get("missing_blocks") or []
            if not missing:
                raise ValueError("missing_blocks에 필요한 블록을 적어 주세요")
            for b in missing:   # 저장 전에 모두 검증
                if not blocks.CODE_RE.match(str(b.get("block_code", "")).lower()):
                    raise ValueError(f"block_code는 영문 소문자_숫자 2~40자예요: {b.get('block_code')}")
                if str(b.get("block_kind", "")).upper() not in blocks.KINDS:
                    raise ValueError(f"block_kind는 {', '.join(blocks.KINDS)} 가운데 하나예요")
            if self.job.kind == "CHECK":
                self.outcome = ("DONE", "블록 없음", {"status": "blocked", "missing": missing})
                return {"ok": True}
            ids = []
            with audit.acting_as("SYSTEM", self.job.requested_by):
                for b in missing:
                    ids.append(blocks.request(self.conn, b["block_code"], b["block_kind"], b.get("summary", ""),
                                              b.get("quote") or self.source_text[:400], self.today,
                                              strategy_id=self.job.strategy_id,
                                              job=(self.job.job_date, self.job.job_no)))
            self.outcome = ("DONE", f"블록이 없어 번역하지 못했어요. 블록 요청 {', '.join(ids)}에 모았어요",
                            {"status": "blocked", "requests": ids, "missing": missing})
            return {"ok": True, "requests": ids}
        if status != "draft":
            raise ValueError("status는 draft, questions, blocked 가운데 하나예요")
        norm = so.normalize(args.get("spec") or {})
        mapping = [m for m in args.get("mapping") or [] if isinstance(m, dict)]
        result = {"status": "draft", "spec": norm, "spec_hash": so.spec_hash(norm), "mapping": mapping,
                  "note": str(args.get("note") or "")[:500]}
        if self.job.kind == "CHECK":
            self.outcome = ("DONE", "번역함", result)
            return {"ok": True}
        with audit.acting_as("SYSTEM", self.job.requested_by):
            try:
                v = so.save_version(self.conn, self.job.strategy_id, self.source_text, norm, self.today,
                                    note=f"AI 초안 ({self.job.job_date:%Y%m%d}-{self.job.label})")
            except so.StrategyError as e:
                if "바뀐 것이 없으면" not in str(e):
                    raise
                latest = so.get(self.conn, self.job.strategy_id).latest
                self.outcome = ("DONE", f"v{latest.version}과 같아 새 버전을 만들지 않았어요",
                                result | {"version": latest.version, "same_as": latest.version})
                return {"ok": True, "version": latest.version}
        self.outcome = ("DONE", f"{v.strategy_id} v{v.version} 초안을 저장했어요 (작성 중, 승인 요청은 운용역이)",
                        result | {"version": v.version})
        return {"ok": True, "version": v.version}


_SCREENS: dict = {}


def _screens(load) -> dict:
    """화면 정의 (간편 질문의 화면 이동 확인용, 한 번만 읽어요)."""
    if not _SCREENS:
        _SCREENS.update(load())
    return _SCREENS


def _clip(text: str, n: int) -> str:
    return text if len(text) <= n else text[:n - 1] + "…"


def _dev_messages(conn, job: Job, masker: Masker) -> tuple[list, str]:
    """개발 해석: 요청서(맡긴 때의 판), 앞 해석서의 요약·질문, 회의록·의견·메일 증적, IT의 요청."""
    from . import dev
    no = dev.job_request(conn, job.job_date, job.job_no)
    if no is None:
        raise RuntimeError("이 작업이 해석할 개발 요청을 찾지 못했어요")
    r = dev.get(conn, no)
    version = next((e[7] for e in reversed(dev.events(conn, no)) if e[5] == job.job_date and e[6] == job.job_no),
                   r.version)
    t = next((x for x in dev.texts(conn, no) if x[0] == version), None)
    if t is not None:
        from dataclasses import replace
        r = replace(r, version=t[0], title=t[1], category=t[2], body=t[3], related=list(t[4] or []), due_date=t[5])
    parts = [dev.request_text(r)]
    found = dev.interpretations(conn, no)
    if found:
        last = found[-1]
        qs = last.result.get("questions") or []
        parts.append(f"[앞 해석서 {last.version}판 요약] {last.summary}"
                     + ("".join(f"\n- 확인 질문: {q}" for q in qs) if qs else ""))
    for _, kind, title, body, url, fname, *_rest, by, at in dev.evidence(conn, no)[-6:]:
        if kind in ("MEETING", "COMMENT", "MAIL"):
            parts.append(f"[증적 · {dev.EVIDENCE[kind]} · {by} · {at:%m-%d}]" + (f" {title}" if title else "")
                         + f"\n{_clip(body, 1500)}")
    note = job.prompt.split("\n\n", 1)[1].strip() if "\n\n" in job.prompt else ""
    parts.append(f"[IT 요청] {note}" if note else "[IT 요청] 요청서를 읽고 해석서를 써 주세요.")
    text = "\n\n".join(parts)
    return [{"role": "user", "content": masker.text(text)}], r.body


def _messages(conn, job: Job, masker: Masker) -> tuple[list, str]:
    """(보낼 대화, 원문). 질문에 답을 달아 이어진 작업은 앞 작업의 요청·질문·답을 차례로 넣어요."""
    if job.kind == "DEV":
        return _dev_messages(conn, job, masker)
    msgs, source = [], ""
    for j in ai_ops.chain(conn, job):
        if msgs:
            msgs.append({"role": "user", "content": f"[운용역 답] {masker.text(j.prompt)}"})
            source += f"\n(답) {j.prompt}"
        else:
            head = {"TRANSLATE": "전략 문장", "ASK": "질문", "ACTION": "실행 요청", "QUICK": "간편 질문"}.get(j.kind, "요청")
            msgs.append({"role": "user", "content": f"[{head}] {masker.text(j.prompt)}"})
            source = j.prompt
        if j is not job and j.status == "QUESTION":
            qs = j.result.get("questions") or [j.message]
            msgs.append({"role": "assistant", "content": "확인할 것이 있어요:\n" + "\n".join(f"- {q}" for q in qs)})
    return msgs, source


def _system(kind: str) -> str:
    task = {"TRANSLATE": TRANSLATE.format(catalog=blocks.describe()), "CHECK": TRANSLATE.format(
        catalog=blocks.describe()), "ASK": ASK, "ACTION": ACTION, "DEV": DEV, "QUICK": QUICK}[kind]
    return SYSTEM_BASE + "\n\n" + task


def converse(provider, session: Session, call: CallRecord, system: str, messages: list, max_tokens: int) -> str:
    """도구 루프. 마지막 글을 돌려줘요. 실패는 ProviderError나 RuntimeError(거절·한도·왕복 초과)로."""
    tools = session.tools()
    sent = call.sent.setdefault("turns", [])
    for m in messages:
        sent.append({"role": m["role"], "text": m["content"] if isinstance(m["content"], str) else ""})
    text = ""
    started = time.monotonic()
    rounds = ROUNDS.get(session.job.kind, MAX_ROUNDS)
    try:
        for _ in range(rounds):
            reply = provider.create(model=call.model, system=system, messages=messages, tools=tools,
                                    max_tokens=call.sent["max_tokens"], effort=call.effort)
            call.rounds += 1
            call.input_tokens += reply.input_tokens
            call.output_tokens += reply.output_tokens
            call.cache_read_tokens += reply.cache_read_tokens
            if reply.fallback:
                call.sent["fallback_model"] = reply.model
            if reply.stop_reason == "refusal":
                call.outcome = "REFUSED"
                raise RuntimeError("모델이 안전 사유로 답하지 않았어요")
            if reply.stop_reason == "max_tokens":
                raise RuntimeError("출력 한도에 닿아 답이 잘렸어요 (STP-9400에서 출력 한도를 늘려요)")
            messages.append({"role": "assistant", "content": reply.content})
            text = "\n".join(b["text"] for b in reply.blocks if b["type"] == "text").strip() or text
            uses = [b for b in reply.blocks if b["type"] == "tool_use"]
            if reply.stop_reason == "pause_turn":
                continue
            if not uses:
                return text
            results = []
            for u in uses:
                out, is_error = session.call(u["name"], u["input"])
                body = _clip(json.dumps(session.masker.data(out), ensure_ascii=False, default=str), RESULT_CHARS)
                results.append({"type": "tool_result", "tool_use_id": u["id"], "content": body,
                                **({"is_error": True} if is_error else {})})
                sent.append({"role": "tool", "name": u["name"], "input": u["input"], "text": body,
                             **({"error": True} if is_error else {})})
            messages.append({"role": "user", "content": results})
            if session.outcome:
                return text
        raise RuntimeError(f"도구 왕복 {rounds}번 안에 끝내지 못했어요")
    finally:
        call.elapsed_ms += int((time.monotonic() - started) * 1000)
        call.masked = session.masker.count
        while len(json.dumps(call.sent, ensure_ascii=False, default=str)) > SENT_CHARS and len(sent) > 1:
            sent.pop(len(sent) // 2)
            call.sent["trimmed"] = True


def _new_call(job: Job, model: str, setting: ai_ops.ModelSetting, provider) -> CallRecord:
    return CallRecord(model, PROMPTS[job.kind], setting.effort,
                      sent={"provider": provider.name, "system": PROMPTS[job.kind], "max_tokens": setting.max_tokens})


def _finish(conn, job: Job, status: str, message: str, result: dict, worker_id: str) -> Job:
    """작업을 끝내요. 개발 해석이면 같은 트랜잭션에서 그 개발 요청에 해석서를 남기고 단계를 넘겨요."""
    done = ai_ops.finish(conn, job, status, message, result, worker_id)
    if job.kind == "DEV":
        from . import dev
        dev.ai_finished(conn, job, status, message, result, worker_id)
    return done


def run_job(conn, job: Job, provider, *, read_tools=None, worker_id: str = "worker", today: dt.date | None = None,
            environ=None, source_tools=None) -> Job:
    """작업 하나를 처리하고 끝난 작업을 돌려줘요. 예외를 밖으로 내지 않고 '실패'로 남겨요.
    개발 해석은 `source_tools`(없으면 이 저장소를 읽는 dev_tools.SourceTools)를 읽기 도구로 써요."""
    import os
    environ = os.environ if environ is None else environ
    today = today or job.job_date
    ms = ai_ops.model_for(conn, job.kind)
    model = job.prompt if job.kind == "CHECK" else ms.model
    blocked = ai_ops.gate(conn, job, external=provider.external)
    if blocked:
        with conn.transaction():
            ai_ops.record_call(conn, job, CallRecord(model, PROMPTS[job.kind], ms.effort, sent={}, outcome="BLOCKED",
                                                     error=blocked), worker_id)
            return _finish(conn, job, "FAILED", blocked, {"blocked": True}, worker_id)
    if job.kind == "CHECK":
        return _run_check(conn, job, provider, ms, read_tools, worker_id, today, environ)
    if job.kind == "DEV":       # 계좌 없는 일: 법인 이름·사람 이름·계좌는 모두 가려요
        from .dev_tools import SourceTools
        masker = Masker.for_setting(conn, None, environ)
        read_tools = source_tools if source_tools is not None else SourceTools.open(conn, environ)
    else:
        setting = ai_ops.company_setting(conn, ai_ops.company_of(conn, job.account_id))
        masker = Masker.for_setting(conn, setting, environ)
        if read_tools is not None:
            read_tools = _scoped(read_tools, job.account_id)
    try:
        messages, source = _messages(conn, job, masker)
    except RuntimeError as e:
        with conn.transaction():
            return _finish(conn, job, "FAILED", str(e), {}, worker_id)
    session = Session(conn, job, read_tools, masker, today, source_text=source[:2000])
    call = _new_call(job, model, ms, provider)
    try:
        text = converse(provider, session, call, _system(job.kind), messages, ms.max_tokens)
    except (ProviderError, RuntimeError, so.StrategyError) as e:
        call.outcome = call.outcome if call.outcome == "REFUSED" else "ERROR"
        call.error = str(e)
        call.tools = session.used
        with conn.transaction():
            ai_ops.record_call(conn, job, call, worker_id)
            return _finish(conn, job, "FAILED", str(e), {}, worker_id)
    call.tools = session.used
    if job.kind == "TRANSLATE" and session.outcome is None:
        status, message, result = "FAILED", "번역 결과(submit_translation)를 내지 않았어요", {"text": text}
    elif job.kind == "ACTION" and session.outcome is None:
        status, message, result = "FAILED", "주문안(submit_order_plan)을 내지 않았어요", {"text": text}
    elif job.kind == "DEV" and session.outcome is None:
        status, message, result = "FAILED", "해석서(submit_interpretation)를 내지 않았어요", {"text": text}
    elif session.outcome:
        status, message, result = session.outcome
        if text:
            result = result | {"text": text}
    else:
        status, message, result = "DONE", _clip(" ".join(text.split()), 200), {"text": text}
    if session.tables:      # 질문에 붙인 표 (엑셀 시트): 도구 결과 행 그대로
        result = result | {"tables": session.tables}
    if session.links:       # 간편 질문의 화면 이동 (R-165)
        result = result | {"links": session.links}
    if job.kind == "DEV" and session.outcome:   # 해석서 머리: 읽은 소스 커밋·스펙·ERD 판·읽은 파일 수
        result = result | {"source": read_tools.versions()}
    with conn.transaction():
        ai_ops.record_call(conn, job, call, worker_id)
        return _finish(conn, job, status, message, result, worker_id)


def _scoped(read_tools, account_id: str | None):
    from dataclasses import replace
    return replace(read_tools, account_id=account_id)


def _run_check(conn, job: Job, provider, ms, read_tools, worker_id, today, environ) -> Job:
    """회귀 시험: 운용 중인 전략 원문을 시험할 모델로 다시 번역해 명세 해시가 같은지 봐요. 승인된 명세는 그대로예요."""
    model = job.prompt
    same, different, skipped = [], [], []
    for sid, ver, account_id, company, source, digest in ai_ops.approved_sources(conn):
        setting = ai_ops.company_setting(conn, company)
        if not setting.ai_enabled or (provider.external and not setting.external_llm):
            skipped.append({"strategy": sid, "version": ver, "why": f"법인 {company}이 AI·외부 반출을 막음"})
            continue
        masker = Masker.for_setting(conn, setting, environ)
        session = Session(conn, job, _scoped(read_tools, account_id) if read_tools is not None else None, masker,
                          today, source_text=source)
        call = _new_call(job, model, ms, provider)
        call.sent["strategy"] = f"{sid}@v{ver}"
        try:
            converse(provider, session, call, _system("CHECK"),
                     [{"role": "user", "content": f"[전략 문장] {masker.text(source)}"}], ms.max_tokens)
        except (ProviderError, RuntimeError) as e:
            call.outcome, call.error = ("REFUSED" if call.outcome == "REFUSED" else "ERROR"), str(e)
        call.tools = session.used
        with conn.transaction():
            ai_ops.record_call(conn, job, call, worker_id)
        got = session.outcome[2] if session.outcome else {"status": "error", "error": call.error or "결과 없음"}
        row = {"strategy": sid, "version": ver, "approved_hash": digest[:12], "got": got.get("status")}
        if got.get("spec_hash") == digest:
            same.append(row)
        else:
            different.append(row | {"spec": got.get("spec"), "got_hash": (got.get("spec_hash") or "")[:12]})
    result = {"model": model, "same": len(same), "different": different, "skipped": skipped, "checked": same}
    message = (f"{model}: 같음 {len(same)}, 다름 {len(different)}" + (f", 건너뜀 {len(skipped)}" if skipped else "")
               + (" — 다른 전략은 운용역이 확인해요 (승인된 명세는 그대로)" if different else ""))
    with conn.transaction():
        return ai_ops.finish(conn, job, "DONE", message, result, worker_id)


# ---------- 작업자 프로세스 ----------

def worker_id() -> str:
    return f"{socket.gethostname()[:30]}-{dt.datetime.now(dt.timezone.utc):%H%M%S}"


def serve(conn, provider, *, read_tools=None, once: bool = False, poll_seconds: float = 5.0,
          wid: str | None = None, today: Callable[[], dt.date] = dt.date.today, log=print,
          sleep: Callable[[float], None] = time.sleep) -> int:
    """대기 작업을 하나씩 처리해요. `once`면 지금 쌓인 것만 처리하고 끝나요. 처리한 작업 수를 돌려줘요."""
    wid = wid or worker_id()
    host = socket.gethostname()[:60]
    ai_ops.worker_event(conn, wid, "START", f"{provider.name}" + (" · 한 번" if once else ""), host)
    done, last_beat = 0, time.monotonic()
    try:
        while True:
            job = ai_ops.claim(conn, wid)
            if job is None:
                if once:
                    break
                if time.monotonic() - last_beat >= ai_ops.BEAT_SECONDS:
                    ai_ops.worker_event(conn, wid, "BEAT", f"처리 {done}건", host)
                    last_beat = time.monotonic()
                sleep(poll_seconds)
                continue
            finished = run_job(conn, job, provider, read_tools=read_tools, worker_id=wid, today=today())
            done += 1
            log(f"{finished.job_date:%Y%m%d}-{finished.label} {ai_ops.KINDS[finished.kind]}: "
                f"{ai_ops.STATUSES[finished.status]} · {finished.message}")
    except KeyboardInterrupt:
        pass
    finally:
        ai_ops.worker_event(conn, wid, "STOP", f"처리 {done}건", host)
    return done
