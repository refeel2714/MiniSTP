"""AI 지원 (R-129, R-130): 사람이 맡긴 일(AI 작업), 호출 기록, 법인 통제·킬 스위치, 작업 종류별 모델·한도.

LLM은 매매 루프 밖이에요(D11). 이 모듈은 DB 쪽만 다뤄요: 일을 맡기고(작업 번호 J + 순번, 날마다), 작업자가
집어 가고, 호출마다 무엇이 밖으로 나갔는지 남기고, 사람이 결과를 검토해요. 모델을 부르는 일은 `ai_worker`가 해요.
모든 표는 쌓기만 하고(수정·삭제 금지) 마지막 행이 지금 값이에요.
"""
import datetime as dt
import os
import re
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal

from psycopg.types.json import Jsonb

from . import approval, audit
from .ops import OpsError

# 12/10 사용자: 사람이 바라는 것은 둘(시킨 일을 해 주길 = 실행 요청 / 판단을 돕길 = 질문). 사실을 묻든 의견을 묻든 질문 하나예요
# 12/12 사용자: 개발 요청(R-158)의 1차 해석은 IT가 맡기는 일이라 따로(개발 해석, 계좌 없음, STP-9510에서만)
KINDS = {"TRANSLATE": "전략 번역", "ASK": "질문", "CHECK": "회귀 시험", "ACTION": "실행 요청", "DEV": "개발 해석",
         "QUICK": "간편 질문"}
EVENTS = {"RUNNING": "처리 중", "DONE": "완료", "QUESTION": "질문 있음", "FAILED": "실패", "CANCELED": "취소"}
STATUSES = {"QUEUED": "대기", **EVENTS}
EFFORTS = {"low": "낮음", "medium": "보통", "high": "높음", "xhigh": "매우 높음", "max": "최대"}
OUTCOMES = {"OK": "정상", "ERROR": "오류", "REFUSED": "거절", "BLOCKED": "막음"}
REVIEWS = {"ADOPT": "채택", "HOLD": "보류", "DISMISS": "기각"}
LIMIT_SCOPES = {"ALL": "전체", "COMPANY": "법인", "USER": "사용자", "KIND": "작업 종류"}
WORKER_EVENTS = {"START": "시작", "BEAT": "살아 있음", "STOP": "멈춤"}
PROMPT_MAX = 4000
SCREEN_RE = re.compile(r"^(|STP-[0-9]{4})$")


@dataclass(frozen=True)
class Model:
    name: str
    input_usd: Decimal          # 100만 토큰당 달러
    output_usd: Decimal
    cache_read_usd: Decimal
    fallback: bool = True       # 서버 쪽 대체 모델(fallbacks: "default")을 받는지


# 고를 수 있는 모델 (정확한 ID로 고정). 가격은 2026-12 공개 가격표, 원화는 추정 환율로 환산해요.
MODELS = {
    "claude-opus-5-5": Model("Claude Opus 5.5", Decimal(4), Decimal(20), Decimal("0.20")),
    "claude-sonnet-5-5": Model("Claude Sonnet 5.5", Decimal(2), Decimal(10), Decimal("0.10")),
    "claude-haiku-5-5": Model("Claude Haiku 5.5", Decimal("0.10"), Decimal("0.50"), Decimal("0.01"), fallback=False),
    "claude-fable-5-2": Model("Claude Fable 5.2", Decimal(8), Decimal(40), Decimal("0.20")),
}
USD_KRW = Decimal(1400)         # 비용 원화 환산 (추정 환율). 청구서는 달러예요.
DEFAULT_MODEL = "claude-opus-5-5"
DEFAULTS = {"TRANSLATE": (DEFAULT_MODEL, "high", 16000), "ASK": (DEFAULT_MODEL, "medium", 16000),
            "CHECK": (DEFAULT_MODEL, "high", 16000),
            "ACTION": (DEFAULT_MODEL, "high", 16000), "DEV": (DEFAULT_MODEL, "high", 32000),
            "QUICK": (DEFAULT_MODEL, "low", 4096)}   # R-165 간편 질문: 짧게, 빨리
REVIEWABLE = ("ASK", "ACTION")   # 끝나면 사람이 채택·보류·기각을 남기는 일 (실행 요청은 주문 줄로 넘긴 뒤 채택)
CHECK_DAYS = 30                 # 번역 모델을 바꾸려면 이 안에 그 모델로 회귀 시험을 끝내야 해요
BEAT_SECONDS = 60               # 작업자가 살아 있다고 남기는 간격
STALE_SECONDS = 180             # 이만큼 소식이 없으면 작업자가 멈춘 것으로 봐요


class AiError(OpsError):
    """AI 작업·통제에서 거절된 일."""


def job_label(no: int) -> str:
    return f"J{no:04d}"


def cost(model: str, input_tokens: int, output_tokens: int, cache_read: int = 0) -> tuple[Decimal, int]:
    """(달러, 원). 모르는 모델이면 가장 비싼 값으로 셈해요(한도가 느슨해지지 않게)."""
    m = MODELS.get(model) or max(MODELS.values(), key=lambda x: x.output_usd)
    usd = (Decimal(input_tokens) * m.input_usd + Decimal(output_tokens) * m.output_usd
           + Decimal(cache_read) * m.cache_read_usd) / Decimal(1_000_000)
    usd = usd.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    return usd, int((usd * USD_KRW).to_integral_value(rounding=ROUND_HALF_UP))


# ---------- 법인 설정·킬 스위치 (R-130, 업무 통제: 권한 관리) ----------

@dataclass(frozen=True)
class CompanySetting:
    company_id: str
    ai_enabled: bool
    external_llm: bool
    mask_accounts: bool
    mask_names: bool
    attach_files: bool
    mandates_allowed: bool
    reason: str
    set_by: str
    set_at: dt.datetime | None

    @property
    def stored(self) -> bool:
        return self.set_at is not None


def _off(company_id: str) -> CompanySetting:
    return CompanySetting(company_id, False, False, True, True, False, False, "설정 없음 (꺼짐)", "", None)


_SETTING = ("select company_id, ai_enabled, external_llm, mask_accounts, mask_names, attach_files, mandates_allowed,"
            " reason, set_by, set_at from ai_company_settings")


def company_setting(conn, company_id: str) -> CompanySetting:
    row = conn.execute(_SETTING + " where company_id = %s order by id desc limit 1", (company_id,)).fetchone()
    return CompanySetting(*row) if row else _off(company_id)


def company_settings(conn) -> list[CompanySetting]:
    """법인마다 지금 설정(행이 없으면 꺼짐)."""
    return [company_setting(conn, cid) for (cid,) in conn.execute("select company_id from companies order by 1")]


def setting_history(conn, company_id: str | None = None) -> list[tuple]:
    where, args = ("where company_id = %s", (company_id,)) if company_id else ("", ())
    return conn.execute(_SETTING + f" {where} order by id desc", args).fetchall()


def company_of(conn, account_id: str) -> str:
    row = conn.execute("select company_id from trading_accounts where account_id = %s", (account_id,)).fetchone()
    if row is None:
        raise AiError(f"없는 계좌예요: {account_id}")
    return row[0]


def _reason(reason: str | None, what: str) -> str:
    reason = (reason or "").strip()
    if not reason:
        raise AiError(f"{what} 사유를 넣어 주세요")
    return reason


def set_company(conn, company_id: str, today: dt.date, *, reason: str, ai_enabled: bool | None = None,
                external_llm: bool | None = None, mask_accounts: bool | None = None, mask_names: bool | None = None,
                attach_files: bool | None = None, mandates_allowed: bool | None = None) -> CompanySetting:
    """법인의 AI 사용·외부 반출·마스킹·첨부·위임 허용을 바꿔요. 안 준 값은 지금 값 그대로예요. 권한 관리만 해요."""
    reason = _reason(reason, "AI 설정 변경")
    user = approval.actor()
    with conn.transaction():
        if not conn.execute("select 1 from companies where company_id = %s", (company_id,)).fetchone():
            raise AiError(f"없는 법인이에요: {company_id}")
        approval.require(conn, user, "RIGHTS_ADMIN", None, today)
        now = company_setting(conn, company_id)
        given = {"ai_enabled": ai_enabled, "external_llm": external_llm, "mask_accounts": mask_accounts,
                 "mask_names": mask_names, "attach_files": attach_files, "mandates_allowed": mandates_allowed}
        new = {k: getattr(now, k) if v is None else bool(v) for k, v in given.items()}
        if new["external_llm"] and not new["ai_enabled"]:
            raise AiError("AI를 끈 법인은 외부 반출도 끈 채로 둬요 (AI 사용을 먼저 켜 주세요)")
        conn.execute("insert into ai_company_settings (company_id, ai_enabled, external_llm, mask_accounts, mask_names,"
                     " attach_files, mandates_allowed, reason, set_by) values (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                     (company_id, *new.values(), reason, user))
        audit.record(conn, "AI_SETTING", target=company_id, detail={**new, "reason": reason})
    return company_setting(conn, company_id)


@dataclass(frozen=True)
class KillSwitch:
    active: bool
    reason: str
    set_by: str
    set_at: dt.datetime | None


def kill_switch(conn) -> KillSwitch:
    row = conn.execute("select active, reason, set_by, set_at from ai_kill_switch order by id desc limit 1").fetchone()
    return KillSwitch(*row) if row else KillSwitch(False, "", "", None)


def kill_history(conn) -> list[tuple]:
    return conn.execute("select active, reason, set_by, set_at from ai_kill_switch order by id desc").fetchall()


def set_kill(conn, active: bool, reason: str, today: dt.date) -> KillSwitch:
    """킬 스위치: 켜면 모든 AI 호출과 위임 자동 실행이 멈춰요(사람 업무는 그대로). 권한 관리만 해요."""
    reason = _reason(reason, "킬 스위치")
    user = approval.actor()
    with conn.transaction():
        approval.require(conn, user, "RIGHTS_ADMIN", None, today)
        if kill_switch(conn).active == active:
            raise AiError(f"킬 스위치가 이미 {'켜져' if active else '꺼져'} 있어요")
        conn.execute("insert into ai_kill_switch (active, reason, set_by) values (%s, %s, %s)", (active, reason, user))
        audit.record(conn, "AI_KILL", target="ON" if active else "OFF", detail={"reason": reason})
    return kill_switch(conn)


# ---------- 모델·한도 (R-130, 운영: AI 운영 권한) ----------

@dataclass(frozen=True)
class ModelSetting:
    kind: str
    model: str
    effort: str
    max_tokens: int
    reason: str
    set_by: str
    set_at: dt.datetime | None


def model_for(conn, kind: str) -> ModelSetting:
    row = conn.execute("select job_kind, model, effort, max_tokens, reason, set_by, set_at from ai_model_settings"
                       " where job_kind = %s order by id desc limit 1", (kind,)).fetchone()
    if row:
        return ModelSetting(*row)
    model, effort, tokens = DEFAULTS[kind]
    return ModelSetting(kind, model, effort, tokens, "기본값", "", None)


def model_settings(conn) -> list[ModelSetting]:
    return [model_for(conn, k) for k in KINDS]


def model_history(conn) -> list[tuple]:
    return conn.execute("select job_kind, model, effort, max_tokens, reason, set_by, set_at from ai_model_settings"
                        " order by id desc").fetchall()


def last_check(conn, model: str, since: dt.date) -> "Job | None":
    """그 모델로 끝낸 가장 최근 회귀 시험."""
    found = [j for j in jobs(conn, day_from=since, kind="CHECK") if j.status == "DONE" and j.result.get("model") == model]
    return found[0] if found else None


def set_model(conn, kind: str, model: str, effort: str, max_tokens: int, reason: str, today: dt.date) -> ModelSetting:
    """작업 종류의 모델·노력 수준·출력 한도를 바꿔요. 번역 모델은 최근 30일 안에 그 모델로 회귀 시험을 끝냈어야 해요
    (승인된 전략이 하나도 없으면 시험할 원문이 없어 그냥 바꿔요). 다르게 번역된 전략은 운용역이 확인하고,
    승인된 명세는 그대로예요."""
    kind = (kind or "").strip().upper()
    if kind not in KINDS:
        raise AiError(f"작업 종류는 {', '.join(KINDS)} 가운데 하나예요: {kind}")
    model = (model or "").strip()
    if model not in MODELS:
        raise AiError(f"고를 수 있는 모델은 {', '.join(MODELS)}이에요: {model}")
    effort = (effort or "").strip().lower()
    if effort not in EFFORTS:
        raise AiError(f"노력 수준은 {', '.join(EFFORTS)} 가운데 하나예요: {effort}")
    if not 1024 <= int(max_tokens) <= 64000:
        raise AiError("출력 한도는 1,024~64,000 토큰이에요")
    reason = _reason(reason, "모델 변경")
    user = approval.actor()
    with conn.transaction():
        approval.require(conn, user, "AI_ADMIN", None, today)
        now = model_for(conn, kind)
        if (now.model, now.effort, now.max_tokens) == (model, effort, int(max_tokens)):
            raise AiError("지금 설정과 같아요")
        if (kind == "TRANSLATE" and model != now.model and approved_sources(conn)
                and last_check(conn, model, today - dt.timedelta(days=CHECK_DAYS)) is None):
            raise AiError(f"번역 모델을 {model}로 바꾸기 전에 회귀 시험을 먼저 해 주세요 (STP-9400 회귀 시험, "
                              f"{CHECK_DAYS}일 안)")
        conn.execute("insert into ai_model_settings (job_kind, model, effort, max_tokens, reason, set_by)"
                     " values (%s, %s, %s, %s, %s, %s)", (kind, model, effort, int(max_tokens), reason, user))
        audit.record(conn, "AI_MODEL", target=kind, detail={"model": model, "effort": effort,
                                                            "max_tokens": int(max_tokens), "reason": reason})
    return model_for(conn, kind)


@dataclass(frozen=True)
class Limit:
    scope: str
    scope_key: str
    daily_calls: int | None
    daily_cost_won: int | None
    reason: str
    set_by: str
    set_at: dt.datetime


def limits(conn, *, with_cleared: bool = False) -> list[Limit]:
    """범위마다 마지막 한도. 둘 다 비운 행은 한도를 푼 것이라 기본으로 빼요."""
    rows = [Limit(*r) for r in conn.execute(
        "select distinct on (scope, scope_key) scope, scope_key, daily_calls, daily_cost_won, reason, set_by, set_at"
        " from ai_limits order by scope, scope_key, id desc")]
    order = list(LIMIT_SCOPES)
    rows.sort(key=lambda x: (order.index(x.scope), x.scope_key))
    return rows if with_cleared else [x for x in rows if x.daily_calls or x.daily_cost_won]


def set_limit(conn, scope: str, scope_key: str, daily_calls: int | None, daily_cost_won: int | None, reason: str,
              today: dt.date) -> None:
    """하루 호출 수·비용(원) 한도. 둘 다 비우면 그 범위의 한도를 풀어요. AI 운영 권한만 해요."""
    scope = (scope or "").strip().upper()
    if scope not in LIMIT_SCOPES:
        raise AiError(f"한도 범위는 {', '.join(LIMIT_SCOPES)} 가운데 하나예요: {scope}")
    key = "" if scope == "ALL" else (scope_key or "").strip()
    if scope != "ALL" and not key:
        raise AiError(f"{LIMIT_SCOPES[scope]} 한도에는 대상(법인 ID·사용자 ID·작업 종류)을 넣어 주세요")
    if scope == "KIND":
        key = key.upper()
        if key not in KINDS:
            raise AiError(f"작업 종류는 {', '.join(KINDS)} 가운데 하나예요: {key}")
    for v, what in ((daily_calls, "호출 수"), (daily_cost_won, "비용")):
        if v is not None and int(v) <= 0:
            raise AiError(f"하루 {what} 한도는 1 이상이에요 (풀려면 비워 두세요)")
    reason = _reason(reason, "한도 변경")
    user = approval.actor()
    with conn.transaction():
        approval.require(conn, user, "AI_ADMIN", None, today)
        if scope == "COMPANY" and not conn.execute("select 1 from companies where company_id = %s", (key,)).fetchone():
            raise AiError(f"없는 법인이에요: {key}")
        if scope == "USER" and not conn.execute("select 1 from app_users where user_id = %s", (key,)).fetchone():
            raise AiError(f"없는 사용자예요: {key}")
        conn.execute("insert into ai_limits (scope, scope_key, daily_calls, daily_cost_won, reason, set_by)"
                     " values (%s, %s, %s, %s, %s, %s)", (scope, key, daily_calls, daily_cost_won, reason, user))
        audit.record(conn, "AI_LIMIT", target=f"{scope}:{key}" if key else scope,
                     detail={"daily_calls": daily_calls, "daily_cost_won": daily_cost_won, "reason": reason})


def used(conn, day: dt.date, scope: str, key: str) -> tuple[int, int]:
    """그날(요청일) 그 범위가 쓴 (호출 수, 원). 우리가 막은 호출은 세지 않아요."""
    cond = {"ALL": "true", "COMPANY": "t.company_id = %(k)s", "USER": "j.requested_by = %(k)s",
            "KIND": "j.kind = %(k)s"}[scope]
    row = conn.execute(
        "select count(c.id), coalesce(sum(c.cost_won), 0) from ai_calls c"
        " join ai_jobs j using (job_date, job_no) left join trading_accounts t on t.account_id = j.account_id"
        f" where c.job_date = %(d)s and c.outcome <> 'BLOCKED' and {cond}", {"d": day, "k": key}).fetchone()
    return int(row[0]), int(row[1])


def over_limit(conn, job: "Job") -> str | None:
    company = company_of(conn, job.account_id) if job.account_id else None
    want = {("ALL", ""), ("USER", job.requested_by), ("KIND", job.kind)} | ({("COMPANY", company)} if company else set())
    for lim in limits(conn):
        if (lim.scope, lim.scope_key) not in want:
            continue
        calls, won = used(conn, job.job_date, lim.scope, lim.scope_key)
        name = LIMIT_SCOPES[lim.scope] + (f" {lim.scope_key}" if lim.scope_key else "")
        if lim.daily_calls and calls >= lim.daily_calls:
            return f"{name} 하루 호출 한도 {lim.daily_calls:,}회를 다 썼어요 (STP-9400)"
        if lim.daily_cost_won and won >= lim.daily_cost_won:
            return f"{name} 하루 비용 한도 {lim.daily_cost_won:,}원을 다 썼어요 (STP-9400)"
    return None


def gate(conn, job: "Job", *, external: bool) -> str | None:
    """보내기 전에 막을 까닭(없으면 None): 킬 스위치, 법인 AI 사용·외부 반출, 소스 반출(개발 해석), 하루 한도."""
    kill = kill_switch(conn)
    if kill.active:
        return f"킬 스위치가 켜져 있어요 ({kill.reason})"
    if job.kind == "DEV" and external and not source_export(conn).allowed:
        return "소스 반출이 꺼져 있어 시스템 소스를 외부 LLM에 보내지 않아요 (STP-9300 소스 반출)"
    if job.account_id:
        s = company_setting(conn, company_of(conn, job.account_id))
        if not s.ai_enabled:
            return f"법인 {s.company_id}은 AI를 쓰지 않아요 (STP-9300 AI 통제)"
        if external and not s.external_llm:
            return f"법인 {s.company_id}은 외부 LLM 반출을 막았어요 (STP-9300 AI 통제)"
    return over_limit(conn, job)


# ---------- 소스 반출 (R-158) ----------

@dataclass(frozen=True)
class SourceExport:
    allowed: bool
    reason: str
    set_by: str | None
    set_at: dt.datetime | None


def source_export(conn) -> SourceExport:
    """개발 해석이 시스템 소스·스펙을 외부 LLM에 보내도 되는지 (12/12 사용자 결정: 법인 AI 설정과 따로). 행이 없으면 꺼짐."""
    row = conn.execute("select allowed, reason, set_by, set_at from ai_source_settings order by id desc limit 1").fetchone()
    return SourceExport(*row) if row else SourceExport(False, "아직 정하지 않음 (꺼짐)", None, None)


def source_history(conn) -> list[tuple]:
    return conn.execute("select allowed, reason, set_by, set_at from ai_source_settings order by id desc").fetchall()


def set_source_export(conn, allowed: bool, reason: str, today: dt.date) -> SourceExport:
    """소스 반출을 켜거나 꺼요 (권한 관리). 켜도 .env·키·운영 DB 거래 원장은 보내지 않아요(읽기 도구가 읽지 않음)."""
    reason = _reason(reason, "소스 반출")
    user = approval.actor()
    with conn.transaction():
        if approval.has_users(conn):
            approval.require(conn, user, "RIGHTS_ADMIN", None, today)
        conn.execute("insert into ai_source_settings (allowed, reason, set_by) values (%s, %s, %s)",
                     (bool(allowed), reason, user))
        audit.record(conn, "AI_SOURCE", target="ON" if allowed else "OFF", detail={"reason": reason})
    return source_export(conn)


# ---------- 마스킹 ----------

@dataclass
class Masker:
    """밖으로 보내는 글에서 법인명·사람 이름·계좌 별칭·계좌번호·사업자번호를 ID나 '(가림)'으로 바꿔요.
    `count`는 바꾼 횟수예요(호출 기록의 마스킹 수)."""
    pairs: list[tuple[str, str]] = field(default_factory=list)
    count: int = 0

    def __post_init__(self):
        seen, out = set(), []
        for src, dst in sorted(self.pairs, key=lambda p: -len(p[0])):
            if src and len(src) >= 2 and src != dst and src not in seen:
                seen.add(src)
                out.append((src, dst))
        self.pairs = out

    @classmethod
    def for_setting(cls, conn, setting: CompanySetting | None, environ=os.environ) -> "Masker":
        if setting is None:     # 회귀 시험처럼 법인이 여럿이면 모두 가려요
            setting = _off("")
        pairs: list[tuple[str, str]] = []
        if setting.mask_names:
            pairs += [(alias, cid) for cid, alias in conn.execute("select company_id, alias from companies")]
            pairs += [(name, cid) for cid, name in conn.execute(
                "select distinct on (company_id) company_id, legal_name from company_profiles"
                " order by company_id, effective_from desc, id desc")]
            pairs += [(name, uid) for uid, name in conn.execute("select user_id, name from app_users")]
        if setting.mask_accounts:
            from .accounts import env_prefix
            for aid, alias, ref in conn.execute("select account_id, alias, credential_ref from trading_accounts"):
                pairs.append((alias, aid))
                raw = (environ.get(f"{env_prefix(ref)}_ACCOUNT") or "").strip()
                digits = raw.replace("-", "")
                for form in {raw, digits, f"{digits[:8]}-{digits[8:]}" if len(digits) == 10 else ""}:
                    if len(form) >= 8:
                        pairs.append((form, "계좌번호(가림)"))
            pairs += [(no, "사업자번호(가림)") for (no,) in conn.execute(
                "select distinct biz_reg_no from company_profiles where biz_reg_no is not null")]
            pairs += [(f"{no[:3]}-{no[3:5]}-{no[5:]}", "사업자번호(가림)") for (no,) in conn.execute(
                "select distinct biz_reg_no from company_profiles where biz_reg_no is not null")]
        return cls(pairs)

    def text(self, s: str) -> str:
        for src, dst in self.pairs:
            n = s.count(src)
            if n:
                self.count += n
                s = s.replace(src, dst)
        return s

    def data(self, v):
        if isinstance(v, str):
            return self.text(v)
        if isinstance(v, list):
            return [self.data(x) for x in v]
        if isinstance(v, dict):
            return {k: self.data(x) for k, x in v.items()}
        return v


# ---------- 작업 (R-129) ----------

@dataclass(frozen=True)
class Job:
    job_date: dt.date
    job_no: int
    kind: str
    screen_id: str
    account_id: str | None
    strategy_id: str | None
    prompt: str
    parent_date: dt.date | None
    parent_no: int | None
    requested_by: str
    requested_at: dt.datetime
    status: str
    message: str
    result: dict
    acted_at: dt.datetime | None
    calls: int
    cost_won: int
    tokens: int
    model: str | None
    verdict: str | None
    reviewed_by: str | None

    @property
    def label(self) -> str:
        return job_label(self.job_no)

    @property
    def parent_label(self) -> str:
        return job_label(self.parent_no) if self.parent_no else ""

    @property
    def done(self) -> bool:
        return self.status in ("DONE", "QUESTION", "FAILED", "CANCELED")


_JOBS = (
    "select j.job_date, j.job_no, j.kind, j.screen_id, j.account_id, j.strategy_id, j.prompt, j.parent_date,"
    " j.parent_no, j.requested_by, j.requested_at, coalesce(e.status, 'QUEUED'), coalesce(e.message, ''),"
    " coalesce(e.result, '{}'::jsonb), e.acted_at, coalesce(c.n, 0), coalesce(c.won, 0), coalesce(c.tokens, 0),"
    " c.model, r.verdict, r.reviewed_by"
    " from ai_jobs j"
    " left join lateral (select status, message, result, acted_at from ai_job_events x"
    "   where x.job_date = j.job_date and x.job_no = j.job_no order by id desc limit 1) e on true"
    " left join lateral (select count(*) n, sum(cost_won) won, sum(input_tokens + output_tokens) tokens,"
    "   max(model) model from ai_calls x where x.job_date = j.job_date and x.job_no = j.job_no) c on true"
    " left join lateral (select verdict, reviewed_by from ai_job_reviews x"
    "   where x.job_date = j.job_date and x.job_no = j.job_no order by id desc limit 1) r on true")


def jobs(conn, *, day_from: dt.date | None = None, day_to: dt.date | None = None, account_id: str | None = None,
         kind: str | None = None, user: str | None = None, strategy_id: str | None = None,
         status: str | None = None) -> list[Job]:
    """작업 목록, 새 것부터."""
    where, args = [], []
    for cond, v in (("j.job_date >= %s", day_from), ("j.job_date <= %s", day_to), ("j.account_id = %s", account_id),
                    ("j.kind = %s", kind), ("j.requested_by = %s", user), ("j.strategy_id = %s", strategy_id),
                    ("coalesce(e.status, 'QUEUED') = %s", status)):
        if v:
            where.append(cond)
            args.append(v)
    sql = _JOBS + (" where " + " and ".join(where) if where else "") + " order by j.job_date desc, j.job_no desc"
    return [Job(*r) for r in conn.execute(sql, args)]


def get_job(conn, job_date: dt.date, job_no: int) -> Job:
    row = conn.execute(_JOBS + " where j.job_date = %s and j.job_no = %s", (job_date, job_no)).fetchone()
    if row is None:
        raise AiError(f"없는 작업이에요: {job_date} {job_label(int(job_no))}")
    return Job(*row)


def chain(conn, job: Job) -> list[Job]:
    """앞 작업들부터 이 작업까지 (질문에 답을 달아 이어진 대화)."""
    out = [job]
    while out[0].parent_no:
        out.insert(0, get_job(conn, out[0].parent_date, out[0].parent_no))
    return out


def _can_use(conn, user: str, account_id: str, today: dt.date, need: str | None = None) -> None:
    rights = approval.rights_of(conn, user, account_id, today)
    if need:
        approval.require(conn, user, need, account_id, today)
    elif not ({"ORDER_WRITE", "ORDER_APPROVE"} & set(rights)):
        raise AiError(f"{user}에게 계좌 {account_id}의 주문 작성·주문 승인 권한이 없어요")


def submit(conn, kind: str, prompt: str, today: dt.date, *, account_id: str | None = None,
           strategy_id: str | None = None, screen_id: str = "", parent: tuple[dt.date, int] | None = None,
           dev: bool = False) -> Job:
    """AI에게 일을 맡겨요. 처리는 작업자가 따로 해요(화면은 기다리지 않아요).
    전략 번역은 전략 ID가 있어야 하고(그 계좌의 주문 작성 권한), 회귀 시험은 시험할 모델 ID를 적어요(AI 운영 권한).
    실행 요청(12/10 사용자: 일회성 주문·편입비 조정)도 주문안이 나오는 일이라 그 계좌의 주문 작성 권한이 있어야 해요.
    개발 해석은 개발 요청(`dev.request_ai`, STP-9510)이 맡기고(`dev=True`) 권한도 거기서 봐요. 계좌가 없어요."""
    kind = (kind or "").strip().upper()
    if kind not in KINDS:
        raise AiError(f"작업 종류는 {', '.join(KINDS)} 가운데 하나예요: {kind}")
    prompt = (prompt or "").strip()
    if not prompt:
        raise AiError("맡길 내용(원문·질문)을 넣어 주세요")
    if len(prompt) > PROMPT_MAX:
        raise AiError(f"맡길 내용은 {PROMPT_MAX:,}자까지예요")
    screen_id = (screen_id or "").strip()
    if not SCREEN_RE.match(screen_id):
        raise AiError(f"출발 화면은 STP-0000 모양이에요: {screen_id}")
    user = approval.actor()
    with conn.transaction():
        if parent:
            p = get_job(conn, *parent)
            if p.status != "QUESTION":
                raise AiError(f"{p.label}은 질문이 있는 작업이 아니에요")
            if p.requested_by != user:
                raise AiError(f"{p.label}을 맡긴 사람({p.requested_by})만 답해요")
            if p.kind == "DEV":
                raise AiError(f"{p.label}은 개발 해석이라 개발 관리(STP-9510)에서 답을 넣어 다시 맡겨요")
            if conn.execute("select 1 from ai_jobs where parent_date = %s and parent_no = %s", parent).fetchone():
                raise AiError(f"{p.label}에는 이미 답을 달았어요")
            kind, account_id, strategy_id = p.kind, p.account_id, p.strategy_id
        if kind == "DEV":
            if not dev:
                raise AiError("개발 해석은 개발 관리(STP-9510)에서 요청을 접수한 뒤 맡겨요")
            account_id = strategy_id = None
        elif kind == "CHECK" and not parent:
            if prompt not in MODELS:
                raise AiError(f"회귀 시험에는 시험할 모델 ID를 적어요 ({', '.join(MODELS)})")
            approval.require(conn, user, "AI_ADMIN", None, today)
            account_id = strategy_id = None
        elif kind == "TRANSLATE":
            if not strategy_id:
                raise AiError("전략 번역은 전략을 먼저 고르거나 만들어 주세요 (STP-8100)")
            row = conn.execute("select account_id from strategies where strategy_id = %s",
                               (strategy_id.strip().upper(),)).fetchone()
            if row is None:
                raise AiError(f"없는 전략이에요: {strategy_id}")
            strategy_id, account_id = strategy_id.strip().upper(), row[0]
            _can_use(conn, user, account_id, today, "ORDER_WRITE")
        elif kind == "ACTION":
            if not account_id:
                raise AiError("계좌를 골라 주세요")
            company_of(conn, account_id)
            _can_use(conn, user, account_id, today, "ORDER_WRITE")
            strategy_id = None
        else:
            if not account_id:
                raise AiError("계좌를 골라 주세요")
            company_of(conn, account_id)
            _can_use(conn, user, account_id, today)
        conn.execute("select pg_advisory_xact_lock(hashtext('ministp.ai_job:' || %s))", (str(today),))
        no = conn.execute("select coalesce(max(job_no), 0) + 1 from ai_jobs where job_date = %s", (today,)).fetchone()[0]
        if no > 9999:
            raise AiError("오늘 LLM 요청번호를 다 썼어요 (J9999까지)")
        conn.execute("insert into ai_jobs (job_date, job_no, kind, screen_id, account_id, strategy_id, prompt,"
                     " parent_date, parent_no, requested_by) values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                     (today, no, kind, screen_id, account_id, strategy_id, prompt,
                      parent[0] if parent else None, parent[1] if parent else None, user))
        audit.record(conn, "AI_REQUEST", account_id=account_id, target=f"{today:%Y%m%d}-{job_label(no)}",
                     detail={"kind": kind, "strategy": strategy_id, "screen": screen_id or None,
                             "parent": f"{parent[0]:%Y%m%d}-{job_label(parent[1])}" if parent else None})
    return get_job(conn, today, no)


def answer(conn, job_date: dt.date, job_no: int, text: str, today: dt.date) -> Job:
    """AI가 되물은 작업에 답을 달아 이어서 맡겨요(새 작업 번호, 앞 작업과 이어짐)."""
    return submit(conn, "ASK", text, today, parent=(job_date, int(job_no)))


def cancel(conn, job_date: dt.date, job_no: int, today: dt.date) -> Job:
    """작업자가 집기 전(대기)에만 거둬요. 맡긴 사람이나 권한 관리자가 해요."""
    user = approval.actor()
    with conn.transaction():
        conn.execute("select pg_advisory_xact_lock(hashtext('ministp.ai_run:' || %s || ':' || %s))",
                     (str(job_date), int(job_no)))
        j = get_job(conn, job_date, job_no)
        if j.status != "QUEUED":
            raise AiError(f"{j.label}은 {STATUSES[j.status]}이라 취소하지 않아요 (대기 중에만)")
        if j.requested_by != user:
            approval.require(conn, user, "RIGHTS_ADMIN", None, today)
        why = "맡긴 사람이 거둠" if j.requested_by == user else "관리자가 거둠"
        conn.execute("insert into ai_job_events (job_date, job_no, status, message, acted_by) values (%s, %s, 'CANCELED',"
                     " %s, %s)", (job_date, job_no, why, user))
        if j.kind == "DEV":     # 그 개발 요청은 'AI 해석 실패'로 넘어가 다시 맡기거나 건너뛸 수 있어요
            from . import dev
            dev.ai_finished(conn, j, "FAILED", f"AI 작업을 거둠 ({why})", {}, user)
        audit.record(conn, "AI_CANCEL", account_id=j.account_id, target=f"{job_date:%Y%m%d}-{j.label}")
    return get_job(conn, job_date, job_no)


def review(conn, job_date: dt.date, job_no: int, verdict: str, note: str, today: dt.date) -> Job:
    """끝난 답(질문·실행 요청)을 채택·보류·기각해요. 그 계좌에 권한이 있는 사람이 하고, 주문은 사람이 따로 써요."""
    verdict = (verdict or "").strip().upper()
    if verdict not in REVIEWS:
        raise AiError(f"검토 결과는 {', '.join(REVIEWS)} 가운데 하나예요: {verdict}")
    note = (note or "").strip()
    if verdict == "DISMISS" and not note:
        raise AiError("기각 사유를 넣어 주세요")
    user = approval.actor()
    with conn.transaction():
        j = get_job(conn, job_date, job_no)
        if j.kind not in REVIEWABLE or j.status != "DONE":
            raise AiError(f"{j.label}은 검토할 답이 아니에요 (끝난 질문·실행 요청만)")
        _can_use(conn, user, j.account_id, today)
        conn.execute("insert into ai_job_reviews (job_date, job_no, verdict, note, reviewed_by) values (%s, %s, %s, %s,"
                     " %s)", (job_date, job_no, verdict, note, user))
        audit.record(conn, "AI_REVIEW", account_id=j.account_id, target=f"{job_date:%Y%m%d}-{j.label}",
                     detail={"verdict": verdict, "note": note or None})
    return get_job(conn, job_date, job_no)


def reviews(conn, job_date: dt.date, job_no: int) -> list[tuple]:
    return conn.execute("select verdict, note, reviewed_by, reviewed_at from ai_job_reviews"
                        " where job_date = %s and job_no = %s order by id desc", (job_date, job_no)).fetchall()


# ---------- 작업자 쪽 ----------

def claim(conn, worker_id: str) -> Job | None:
    """가장 오래 기다린 작업 하나를 '처리 중'으로 집어요. 둘이 같은 작업을 집지 않아요."""
    with conn.transaction():
        for j in reversed(jobs(conn, status="QUEUED")):
            got = conn.execute("select pg_try_advisory_xact_lock(hashtext('ministp.ai_run:' || %s || ':' || %s))",
                               (str(j.job_date), j.job_no)).fetchone()[0]
            if not got or get_job(conn, j.job_date, j.job_no).status != "QUEUED":
                continue
            conn.execute("insert into ai_job_events (job_date, job_no, status, acted_by) values (%s, %s, 'RUNNING', %s)",
                         (j.job_date, j.job_no, worker_id))
            return get_job(conn, j.job_date, j.job_no)
    return None


def finish(conn, job: Job, status: str, message: str, result: dict, worker_id: str) -> Job:
    if status not in ("DONE", "QUESTION", "FAILED"):
        raise ValueError(status)
    conn.execute("insert into ai_job_events (job_date, job_no, status, message, result, acted_by)"
                 " values (%s, %s, %s, %s, %s, %s)",
                 (job.job_date, job.job_no, status, (message or "")[:2000], Jsonb(result or {}), worker_id))
    return get_job(conn, job.job_date, job.job_no)


@dataclass
class CallRecord:
    model: str
    prompt_name: str
    effort: str
    sent: dict
    rounds: int = 0
    tools: list[str] = field(default_factory=list)
    masked: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    elapsed_ms: int = 0
    outcome: str = "OK"
    error: str = ""


def record_call(conn, job: Job, call: CallRecord, worker_id: str) -> None:
    usd, won = cost(call.model, call.input_tokens, call.output_tokens, call.cache_read_tokens)
    conn.execute(
        "insert into ai_calls (job_date, job_no, model, prompt_name, effort, rounds, tools, sent, masked, input_tokens,"
        " output_tokens, cache_read_tokens, cost_usd, cost_won, elapsed_ms, outcome, error, worker_id)"
        " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (job.job_date, job.job_no, call.model, call.prompt_name, call.effort, call.rounds, sorted(set(call.tools)),
         Jsonb(call.sent), call.masked, call.input_tokens, call.output_tokens, call.cache_read_tokens, usd, won,
         call.elapsed_ms, call.outcome, (call.error or "")[:1000], worker_id))


def calls(conn, *, day_from: dt.date | None = None, day_to: dt.date | None = None, job: tuple | None = None,
          outcome: str | None = None, account_id: str | None = None) -> list[tuple]:
    """호출 기록: (id, 요청일, 작업 번호, 작업 종류, 계좌, 요청자, 모델, 프롬프트, 노력, 왕복, 도구, 마스킹, 입력 토큰,
    출력 토큰, 캐시 토큰, 달러, 원, 걸린 ms, 결과, 오류, 작업자, 호출 시각, 보낸 내용), 새 것부터."""
    where, args = [], []
    for cond, v in (("c.job_date >= %s", day_from), ("c.job_date <= %s", day_to), ("c.outcome = %s", outcome),
                    ("j.account_id = %s", account_id)):
        if v:
            where.append(cond)
            args.append(v)
    if job:
        where.append("c.job_date = %s and c.job_no = %s")
        args += list(job)
    return conn.execute(
        "select c.id, c.job_date, c.job_no, j.kind, j.account_id, j.requested_by, c.model, c.prompt_name, c.effort,"
        " c.rounds, c.tools, c.masked, c.input_tokens, c.output_tokens, c.cache_read_tokens, c.cost_usd, c.cost_won,"
        " c.elapsed_ms, c.outcome, c.error, c.worker_id, c.called_at, c.sent"
        " from ai_calls c join ai_jobs j using (job_date, job_no)"
        + (" where " + " and ".join(where) if where else "") + " order by c.id desc", args).fetchall()


def usage(conn, day_from: dt.date, day_to: dt.date) -> list[tuple]:
    """작업 종류별 (종류, 호출, 막음, 입력 토큰, 출력 토큰, 달러, 원)."""
    return conn.execute(
        "select j.kind, count(*) filter (where c.outcome <> 'BLOCKED'), count(*) filter (where c.outcome = 'BLOCKED'),"
        " coalesce(sum(c.input_tokens), 0), coalesce(sum(c.output_tokens), 0), coalesce(sum(c.cost_usd), 0),"
        " coalesce(sum(c.cost_won), 0) from ai_calls c join ai_jobs j using (job_date, job_no)"
        " where c.job_date between %s and %s group by j.kind order by j.kind", (day_from, day_to)).fetchall()


def worker_event(conn, worker_id: str, event: str, note: str = "", host: str = "") -> None:
    conn.execute("insert into ai_worker_events (worker_id, host, event, note) values (%s, %s, %s, %s)",
                 (worker_id, host, event, note[:500]))


def workers(conn, now: dt.datetime | None = None) -> list[tuple]:
    """작업자마다 (ID, 호스트, 시작, 마지막 소식, 마지막 기록, 살아 있음 Y/N, 처리한 작업 수)."""
    rows = conn.execute(
        "select w.worker_id, max(w.host), min(w.at) filter (where w.event = 'START'), max(w.at),"
        " (array_agg(w.event order by w.id desc))[1],"
        " (select count(*) from ai_job_events e where e.acted_by = w.worker_id and e.status <> 'RUNNING')"
        " from ai_worker_events w group by w.worker_id order by max(w.at) desc").fetchall()
    now = now or dt.datetime.now(dt.UTC)
    return [(wid, host, start, last, ev,
             ev != "STOP" and (now - last).total_seconds() <= STALE_SECONDS, done)
            for wid, host, start, last, ev, done in rows]


def approved_sources(conn) -> list[tuple]:
    """운용 중인 전략 버전의 (전략 ID, 버전, 계좌, 법인, 원문, 명세 해시): 회귀 시험이 다시 번역할 원문."""
    from . import strategy_ops as so
    out = []
    for s in so.load(conn):
        v = s.active
        if v is not None:
            out.append((s.strategy_id, v.version, s.account_id, company_of(conn, s.account_id), v.source_text,
                        v.spec_hash))
    return out


def key_status(environ=os.environ) -> list[tuple[str, str, str]]:
    """(항목, 상태, 설명): 키 값은 읽지도 보여 주지도 않고 있는지만 봐요."""
    from pathlib import Path
    has_key = bool(environ.get("ANTHROPIC_API_KEY"))
    profile = Path(environ.get("ANT_CONFIG_DIR") or Path.home() / ".config" / "ant")
    signed_in = profile.exists()
    try:
        import anthropic  # noqa: F401
        sdk = "설치됨"
    except ImportError:
        sdk = "없음"
    return [("ANTHROPIC_API_KEY", "있음" if has_key else "없음", "이 PC 환경 변수 (값은 저장하지 않아요)"),
            ("ant auth login", "있음" if signed_in else "없음", "브라우저 로그인 (Claude Console 계정)"),
            ("anthropic SDK", sdk, "pip install -e .[ai]")]
