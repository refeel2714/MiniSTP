"""간편 AI (R-165, 12/11 사용자 결정): 화면 옆에서 짧게 묻고, 답을 바탕으로 관련 화면으로 바로 가서 처리하게 해요.

- 읽기만 해요. 처리(주문·승인·마감·정정)는 답이 열어 준 화면에서 사람이 버튼으로 해요.
- 엔진은 하나, 창은 둘: 간편 AI도 AI 작업함(STP-9100)과 같은 작업 대기열·작업자·통제(킬 스위치, 법인 설정, 하루 한도,
  가리기)를 지나요. 짧은 질문은 간편 질문(QUICK)으로 맡겨 답을 패널에 보여 주고, 무거운 질문(산출물, 여러 화면·긴 기간
  정리)은 돌려보내지 않고 질문(ASK)으로 AI 작업함에 그대로 맡겨 LLM 요청번호를 알려 줘요. 무거움은 아래 규칙으로 가르고,
  사람이 '여기서 짧게만'을 고르면 간편 질문으로 맡겨요.
- 패널의 대화는 화면에 남기지 않아요. 맡긴 일과 호출은 다른 AI 작업처럼 기록에 남아요(STP-9100·9310).
"""
import datetime as dt
import re
from dataclasses import dataclass

from . import ai_ops

QUESTION_MAX = 1000         # 간편 AI 질문 글자 수
CONTEXT_MAX = 1500          # 화면 맥락 글자 수 (조회조건·고른 행)

# 무거운 질문: 산출물을 달라거나, 여러 화면·긴 기간을 정리해 달라는 것. 숫자 기준은 써 보며 고쳐요.
HEAVY = (
    (re.compile(r"엑셀|xlsx|csv|파일로|내려받|다운로드"), "엑셀·파일을 만드는 일"),
    (re.compile(r"보고서|리포트|문서로|문서를|자료를 만들|정리해 ?줘|정리해 ?주세요|요약 ?보고"), "문서로 정리하는 일"),
    (re.compile(r"표로|표를 만들|목록을 만들"), "표를 만드는 일"),
    (re.compile(r"분석해|비교 ?분석|검토 ?의견|시나리오"), "분석·검토 의견"),
    (re.compile(r"(지난|최근) ?\d+ ?(개월|달|년|주)|올해|작년|연간|분기별|월별|반기"), "긴 기간을 훑는 일"),
    (re.compile(r"(모든|전체|전) ?(종목|계좌|법인|장부|화면)"), "여러 곳을 훑는 일"),
)


def heavy_reason(question: str) -> str:
    """간편 질문으로 짧게 끝나지 않을 질문이면 그 까닭, 아니면 빈 글자."""
    return next((why for pat, why in HEAVY if pat.search(question or "")), "")


def prompt_of(question: str, screen_id: str, context: str) -> str:
    """작업에 남길 글: 질문 + 지금 화면 맥락 (화면 번호·제목, 자산 탭, 조회조건, 고른 행)."""
    q = " ".join((question or "").split())
    ctx = (context or "").strip()
    if len(ctx) > CONTEXT_MAX:
        ctx = ctx[:CONTEXT_MAX] + "…"
    where = f"[지금 화면] {screen_id or '오늘(첫 화면)'}"
    return f"{q}\n\n{where}" + (f"\n{ctx}" if ctx else "")


@dataclass(frozen=True)
class Asked:
    job: ai_ops.Job
    heavy: str              # 작업함에 맡긴 까닭 (간편 질문이면 빈 글자)


def ask(conn, question: str, today: dt.date, *, account_id: str, screen_id: str = "", context: str = "",
        short: bool = False) -> Asked:
    """간편 AI에 물어요. 짧은 질문은 간편 질문(QUICK), 무거운 질문은 질문(ASK)으로 AI 작업함에 맡겨요.
    `short`면 무거워 보여도 간편 질문으로 맡겨요(사람이 '여기서 짧게만'을 골랐을 때). 권한·통제는 ai_ops.submit이 봐요."""
    q = " ".join((question or "").split())
    if not q:
        raise ai_ops.AiError("물어볼 것을 적어 주세요")
    if len(q) > QUESTION_MAX:
        raise ai_ops.AiError(f"간편 AI 질문은 {QUESTION_MAX:,}자까지예요. 긴 일은 AI 작업함(STP-9100)에 맡겨요")
    heavy = "" if short else heavy_reason(q)
    job = ai_ops.submit(conn, "ASK" if heavy else "QUICK", prompt_of(q, screen_id, context), today,
                        account_id=account_id, screen_id=screen_id)
    return Asked(job, heavy)
