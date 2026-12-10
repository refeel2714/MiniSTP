"""AI 작업자 (R-129, D11 S2): 맡긴 일을 하나씩 집어 Claude에게 보내고, 결과와 호출 기록을 남겨요.

화면과 주문 경로는 이 프로세스를 기다리지 않아요(별도 프로세스 `ministp ai worker`). 보내기 전에 킬 스위치·법인
설정·하루 한도를 보고, 보내는 글은 법인 설정대로 가려요. 모델은 읽기 도구만 부르고, 쓰는 일은 전략 번역의
`submit_translation` 하나예요: 명세를 검증해 맡긴 사람 이름의 '작성 중' 버전으로 저장하고, 승인은 다른 사람이 해요.
실행 요청의 `submit_order_plan`은 주문안을 검증해 작업 결과에만 남겨요(주문·결재 요청을 만들지 않아요). 사람이
주문 화면(STP-1210)으로 넘겨 결재 요청해요.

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
종목 이름은 find_instrument로 코드를 찾고, '지침 한도'는 guide_limits로 확인해(cap: "GUIDE").
끝낼 때는 submit_translation을 한 번 불러:
- status "draft": 명세가 문장을 빠짐없이 담을 때. mapping에 문장 조각마다 어느 명세 항목이 되었는지 적어.
- status "questions": 문장이 모호해 정할 수 없을 때(예: '적당히', 기준 없는 '비싸면'). questions에 운용역에게 물을 것을 적어. 추측해서 채우지 마.
- status "blocked": 블록이 없어 옮길 수 없을 때(예: 재무지표, 페어 괴리, 장중 실시간). missing_blocks에 필요한 블록을 적어.
도구가 오류를 돌려주면 그 내용을 읽고 고쳐서 다시 불러."""

ASK = """지금 할 일: 질문에 답하기. 필요한 도구만 불러 근거를 찾고, 답 끝에 확인할 화면 번호를 적어."""

OPINION = """지금 할 일: 추천 의견 쓰기. 보유·지침·전략·시세를 읽고 운용역이 검토할 의견을 써.
- 주문을 만들지 마. 의견마다 '근거(도구 결과와 화면 번호) / 확신(높음·보통·낮음) / 사람이 할 일'을 적어.
- 지침 한도와 어긋나는 의견은 내지 마. 의견이 없으면 '의견 없음'과 까닭을 적어."""

ACTION = """지금 할 일: 사람이 시킨 일회성 실행(주문, 편입비 조정)을 주문안으로 옮기기. 너는 주문을 내지 않아. 주문안은
사람이 주문 화면(STP-1210)으로 넘겨 결재 요청하고, 승인은 다른 사람이 해. 수량·비중·지침 검사는 시스템이 지금 가격·보유·
주문가능금액으로 다시 계산해.
먼저 holdings로 보유를, 종목 이름은 find_instrument로 코드를, '지침 한도'는 guide_limits로 확인해. 끝낼 때는 submit_order_plan을
한 번 불러:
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

PROMPTS = {"TRANSLATE": "translate_v1", "ASK": "ask_v1", "OPINION": "opinion_v1", "CHECK": "translate_v1",
           "ACTION": "action_v1"}

READ_FOR = {   # 작업 종류마다 모델에게 주는 읽기 도구 (agent_tools.ReadTools의 메서드)
    "TRANSLATE": ("find_instrument", "guide_limits", "holdings", "strategies"),
    "CHECK": ("find_instrument", "guide_limits"),
    "ASK": ("holdings", "account_overview", "ledger_events", "explain_event", "trial_balance", "order_blotter",
            "recon_status", "close_check", "nav_change", "price_alerts", "find_instrument", "guide_limits",
            "strategies"),
    "OPINION": ("holdings", "account_overview", "nav_change", "price_alerts", "find_instrument", "guide_limits",
                "strategies"),
    "ACTION": ("holdings", "account_overview", "find_instrument", "guide_limits", "order_blotter"),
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
        from pathlib import Path
        return cls(json.loads(Path(path).read_text(encoding="utf-8")))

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

    def names(self) -> tuple[str, ...]:
        return READ_FOR[self.job.kind] if self.read_tools is not None else ()

    def tools(self) -> list[dict]:
        defs = [tool_def(getattr(type(self.read_tools), n), n) for n in self.names()]
        if self.job.kind in ("TRANSLATE", "CHECK"):
            defs.append(SUBMIT_TOOL)
        if self.job.kind == "ACTION":
            defs.append(PLAN_TOOL)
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
        if name not in self.names():
            return {"error": f"이 작업에서 쓸 수 없는 도구예요: {name}"}, True
        try:
            return getattr(self.read_tools, name)(**(args or {})), False
        except (ToolFailure, TypeError) as e:
            return {"error": str(e)}, True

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


def _clip(text: str, n: int) -> str:
    return text if len(text) <= n else text[:n - 1] + "…"


def _messages(conn, job: Job, masker: Masker) -> tuple[list, str]:
    """(보낼 대화, 원문). 질문에 답을 달아 이어진 작업은 앞 작업의 요청·질문·답을 차례로 넣어요."""
    msgs, source = [], ""
    for j in ai_ops.chain(conn, job):
        if msgs:
            msgs.append({"role": "user", "content": f"[운용역 답] {masker.text(j.prompt)}"})
            source += f"\n(답) {j.prompt}"
        else:
            head = {"TRANSLATE": "전략 문장", "ASK": "질문", "OPINION": "요청", "ACTION": "실행 요청"}.get(j.kind, "요청")
            msgs.append({"role": "user", "content": f"[{head}] {masker.text(j.prompt)}"})
            source = j.prompt
        if j is not job and j.status == "QUESTION":
            qs = j.result.get("questions") or [j.message]
            msgs.append({"role": "assistant", "content": "확인할 것이 있어요:\n" + "\n".join(f"- {q}" for q in qs)})
    return msgs, source


def _system(kind: str) -> str:
    task = {"TRANSLATE": TRANSLATE.format(catalog=blocks.describe()), "CHECK": TRANSLATE.format(
        catalog=blocks.describe()), "ASK": ASK, "OPINION": OPINION, "ACTION": ACTION}[kind]
    return SYSTEM_BASE + "\n\n" + task


def converse(provider, session: Session, call: CallRecord, system: str, messages: list, max_tokens: int) -> str:
    """도구 루프. 마지막 글을 돌려줘요. 실패는 ProviderError나 RuntimeError(거절·한도·왕복 초과)로."""
    tools = session.tools()
    sent = call.sent.setdefault("turns", [])
    for m in messages:
        sent.append({"role": m["role"], "text": m["content"] if isinstance(m["content"], str) else ""})
    text = ""
    started = time.monotonic()
    try:
        for _ in range(MAX_ROUNDS):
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
        raise RuntimeError(f"도구 왕복 {MAX_ROUNDS}번 안에 끝내지 못했어요")
    finally:
        call.elapsed_ms += int((time.monotonic() - started) * 1000)
        call.masked = session.masker.count
        while len(json.dumps(call.sent, ensure_ascii=False, default=str)) > SENT_CHARS and len(sent) > 1:
            sent.pop(len(sent) // 2)
            call.sent["trimmed"] = True


def _new_call(job: Job, model: str, setting: ai_ops.ModelSetting, provider) -> CallRecord:
    return CallRecord(model, PROMPTS[job.kind], setting.effort,
                      sent={"provider": provider.name, "system": PROMPTS[job.kind], "max_tokens": setting.max_tokens})


def run_job(conn, job: Job, provider, *, read_tools=None, worker_id: str = "worker", today: dt.date | None = None,
            environ=None) -> Job:
    """작업 하나를 처리하고 끝난 작업을 돌려줘요. 예외를 밖으로 내지 않고 '실패'로 남겨요."""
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
            return ai_ops.finish(conn, job, "FAILED", blocked, {"blocked": True}, worker_id)
    if job.kind == "CHECK":
        return _run_check(conn, job, provider, ms, read_tools, worker_id, today, environ)
    setting = ai_ops.company_setting(conn, ai_ops.company_of(conn, job.account_id))
    masker = Masker.for_setting(conn, setting, environ)
    if read_tools is not None:
        read_tools = _scoped(read_tools, job.account_id)
    messages, source = _messages(conn, job, masker)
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
            return ai_ops.finish(conn, job, "FAILED", str(e), {}, worker_id)
    call.tools = session.used
    if job.kind == "TRANSLATE" and session.outcome is None:
        status, message, result = "FAILED", "번역 결과(submit_translation)를 내지 않았어요", {"text": text}
    elif job.kind == "ACTION" and session.outcome is None:
        status, message, result = "FAILED", "주문안(submit_order_plan)을 내지 않았어요", {"text": text}
    elif session.outcome:
        status, message, result = session.outcome
        if text:
            result = result | {"text": text}
    else:
        status, message, result = "DONE", _clip(" ".join(text.split()), 200), {"text": text}
    with conn.transaction():
        ai_ops.record_call(conn, job, call, worker_id)
        return ai_ops.finish(conn, job, status, message, result, worker_id)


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
