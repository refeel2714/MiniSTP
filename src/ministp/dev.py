"""개발 요청 (R-154, 12/12 사용자): 현업의 시스템 개발 요구를 여섯 단계로 처리하고 판단 근거를 시스템에 남겨요.

① 요청(현업, STP-9500) → ② IT 확인(접수·보완 요청·반려) → ③ AI 해석(IT가 맡기면 AI가 지금 소스를 읽고 해석서를 써요.
사유를 남기고 건너뛸 수 있어요) → ④ 설계·개발(IT. 제도 도입·원장·회계 로직 요청은 회의록 증적이 있어야 설계 확정) →
⑤ 테스트(요청한 현업이나 지정 검수자만 통과·반려) → ⑥ 운영 배포(개발한 사람이 아닌 배포 승인권자가 승인하고,
운영 PC의 `dev deploy`가 커밋·적용 마이그레이션·verify 결과를 남겨요) → 요청자가 확인하고 종료.

AI는 해석까지만 해요. 코드를 고치거나 단계를 넘기지 않아요(12/12 사용자 "직접 개발을 바로 진행하는 것은 리스크").
모든 표는 쌓기만 하고(수정·삭제 금지) 지금 상태는 단계 이력의 마지막 행이에요. 상태 이동 순서·요청자·검수자·
배포 승인자 분리·회의록 필수는 DB 트리거도 지켜요.
"""
import datetime as dt
import hashlib
import re
from dataclasses import dataclass

from psycopg.types.json import Jsonb

from . import approval, audit
from .ops import OpsError

CATEGORIES = {"POLICY": "제도 도입", "LEDGER": "원장·회계 로직", "NEW_SCREEN": "화면 신설", "SCREEN": "화면 개선",
              "CONTROL": "통제·권한", "INTERFACE": "외부 연동", "OTHER": "기타"}
MEETING_REQUIRED = ("POLICY", "LEDGER")     # 12/12 사용자 결정: 설계 확정 때 회의록이 꼭 있어야 하는 구분
STATUSES = {
    "SUBMITTED": "요청", "RETURNED": "보완 요청", "REJECTED": "반려", "ACCEPTED": "접수",
    "AI_REQUESTED": "AI 해석 중", "AI_DONE": "AI 해석 완료", "AI_QUESTION": "AI 질문", "AI_FAILED": "AI 해석 실패",
    "AI_SKIPPED": "해석 생략", "DESIGNED": "설계 확정", "DEVELOPING": "개발 중", "TEST_REQUESTED": "테스트 요청",
    "TEST_FAILED": "테스트 반려", "TESTED": "테스트 완료", "RELEASE_APPROVED": "배포 승인", "DEPLOYED": "배포 완료",
    "CLOSED": "종료", "CANCELED": "취소"}
STAGES = {1: "요청", 2: "IT 확인", 3: "AI 해석", 4: "설계·개발", 5: "테스트", 6: "배포"}
STAGE_OF = {"SUBMITTED": 1, "RETURNED": 1, "REJECTED": 2, "ACCEPTED": 2, "AI_REQUESTED": 3, "AI_DONE": 3,
            "AI_QUESTION": 3, "AI_FAILED": 3, "AI_SKIPPED": 3, "DESIGNED": 4, "DEVELOPING": 4, "TEST_REQUESTED": 5,
            "TEST_FAILED": 5, "TESTED": 5, "RELEASE_APPROVED": 6, "DEPLOYED": 6, "CLOSED": 6}
ENDED = ("REJECTED", "CLOSED", "CANCELED")
# 다음에 올 수 있는 상태 (DB 트리거 ministp_dev_request_event와 같아요)
NEXT = {
    "": ("SUBMITTED",),
    "SUBMITTED": ("ACCEPTED", "RETURNED", "REJECTED", "CANCELED"),
    "RETURNED": ("SUBMITTED", "CANCELED"),
    "ACCEPTED": ("AI_REQUESTED", "AI_SKIPPED", "RETURNED", "CANCELED"),
    "AI_REQUESTED": ("AI_DONE", "AI_QUESTION", "AI_FAILED", "CANCELED"),
    "AI_DONE": ("AI_REQUESTED", "DESIGNED", "RETURNED", "CANCELED"),
    "AI_QUESTION": ("AI_REQUESTED", "DESIGNED", "RETURNED", "CANCELED"),
    "AI_FAILED": ("AI_REQUESTED", "AI_SKIPPED", "RETURNED", "CANCELED"),
    "AI_SKIPPED": ("AI_REQUESTED", "DESIGNED", "RETURNED", "CANCELED"),
    "DESIGNED": ("DEVELOPING", "CANCELED"),
    "DEVELOPING": ("TEST_REQUESTED", "CANCELED"),
    "TEST_REQUESTED": ("TESTED", "TEST_FAILED"),
    "TEST_FAILED": ("DEVELOPING", "TEST_REQUESTED", "CANCELED"),
    "TESTED": ("RELEASE_APPROVED", "DEVELOPING", "CANCELED"),
    "RELEASE_APPROVED": ("DEPLOYED",),
    "DEPLOYED": ("CLOSED",),
}
NEEDS_REASON = ("RETURNED", "REJECTED", "AI_SKIPPED", "TEST_FAILED", "CANCELED")
INTERPRETATION_STATUSES = {"DRAFT": "해석안", "QUESTIONS": "질문만"}
EVIDENCE = {"MEETING": "회의록", "COMMENT": "의견", "MAIL": "메일 원문", "LINK": "외부 링크", "FILE": "첨부 파일"}
RECORDS = {"DESIGN": "설계 확정", "PR": "개발 PR", "TEST": "테스트 결과", "DEPLOY": "운영 배포"}
RIGHTS = ("DEV_REQUEST", "DEV_IT", "DEV_RELEASE")
TITLE_MAX = 100
BODY_MAX = 4000
MESSAGE_MAX = 2000
EVIDENCE_MAX = 20000
FILE_MAX = 10 * 1024 * 1024
LABEL_RE = re.compile(r"^(?:DR-?)?0*([1-9][0-9]{0,3})$", re.I)


class DevError(OpsError):
    """개발 요청에서 거절된 일."""


def label(no: int) -> str:
    return f"DR-{int(no):04d}"


def parse_no(text) -> int:
    """'DR-0007', 'dr7', '7' → 7."""
    m = LABEL_RE.match(str(text or "").strip())
    if not m:
        raise DevError(f"요청번호는 DR-0001 모양이에요: {text}")
    return int(m.group(1))


def stage_text(status: str) -> str:
    if status == "CANCELED":
        return "취소"
    return f"{STAGE_OF[status]} {STAGES[STAGE_OF[status]]}"


# ---------- 읽기 ----------

@dataclass(frozen=True)
class Request:
    no: int
    requested_on: dt.date   # 요청일
    requested_by: str
    requested_at: dt.datetime
    version: int            # 요청서 판 (고칠 때마다 1씩)
    title: str
    category: str
    body: str
    related: list
    due_date: dt.date | None
    status: str
    status_at: dt.datetime
    status_by: str
    message: str            # 마지막 단계의 의견·사유
    assignee: str | None    # 접수한 IT 담당
    tester: str | None      # 마지막 테스트 요청의 검수자
    developer: str | None   # 마지막 '개발 중'을 남긴 사람
    job_date: dt.date | None    # 마지막 AI 해석 요청 (LLM 요청번호)
    job_no: int | None
    interpretations: int
    evidence: int
    before: str             # 취소 전 마지막 상태 (취소된 요청이 어느 단계에서 멈췄는지)

    @property
    def label(self) -> str:
        return label(self.no)

    @property
    def stage(self) -> int:
        """1~6 (취소면 취소 전 단계). 진행 막대의 칸 수예요."""
        return STAGE_OF.get(self.before if self.status == "CANCELED" else self.status, 1)

    @property
    def ended(self) -> bool:
        return self.status in ENDED


_REQUESTS = (
    "select r.request_no, r.requested_on, r.requested_by, r.requested_at, t.version, t.title, t.category, t.body,"
    " t.related, t.due_date, e.status, e.acted_at, e.acted_by, e.message, a.assignee, q.tester, d.acted_by, j.job_date, j.job_no,"
    " (select count(*) from dev_interpretations x where x.request_no = r.request_no),"
    " (select count(*) from dev_evidence x where x.request_no = r.request_no),"
    " coalesce((select status from dev_request_events x where x.request_no = r.request_no and x.status <> 'CANCELED'"
    "   order by id desc limit 1), 'SUBMITTED')"
    " from dev_requests r"
    " join lateral (select * from dev_request_texts x where x.request_no = r.request_no order by version desc limit 1) t"
    "   on true"
    " join lateral (select * from dev_request_events x where x.request_no = r.request_no order by id desc limit 1) e"
    "   on true"
    " left join lateral (select assignee from dev_request_events x where x.request_no = r.request_no"
    "   and x.status = 'ACCEPTED' order by id desc limit 1) a on true"
    " left join lateral (select tester from dev_request_events x where x.request_no = r.request_no"
    "   and x.status = 'TEST_REQUESTED' order by id desc limit 1) q on true"
    " left join lateral (select acted_by from dev_request_events x where x.request_no = r.request_no"
    "   and x.status = 'DEVELOPING' order by id desc limit 1) d on true"
    " left join lateral (select job_date, job_no from dev_request_events x where x.request_no = r.request_no"
    "   and x.status = 'AI_REQUESTED' order by id desc limit 1) j on true")


def requests(conn, *, day_from: dt.date | None = None, day_to: dt.date | None = None, with_open: bool = False,
             requested_by: str | None = None, stage: int | None = None, status: str | None = None) -> list[Request]:
    """요청 목록, 새 것부터. 기간은 요청일이고, `with_open`이면 끝나지 않은 요청은 기간과 상관없이 넣어요."""
    where, args = [], []
    period = []
    if day_from:
        period.append("r.requested_on >= %s")
        args.append(day_from)
    if day_to:
        period.append("r.requested_on <= %s")
        args.append(day_to)
    if period:
        cond = " and ".join(period)
        where.append(f"(({cond}) or e.status not in ('REJECTED', 'CLOSED', 'CANCELED'))" if with_open else cond)
    if requested_by:
        where.append("r.requested_by = %s")
        args.append(requested_by)
    if status:
        where.append("e.status = %s")
        args.append(status)
    if stage:
        where.append("e.status = any(%s)")
        args.append([s for s, n in STAGE_OF.items() if n == stage and s not in ENDED])
    sql = _REQUESTS + (" where " + " and ".join(where) if where else "") + " order by r.request_no desc"
    return [_request(r) for r in conn.execute(sql, args)]


def _request(row) -> Request:
    return Request(*row[:8], list(row[8] or []), *row[9:])


def get(conn, no) -> Request:
    no = parse_no(no) if not isinstance(no, int) else no
    row = conn.execute(_REQUESTS + " where r.request_no = %s", (no,)).fetchone()
    if row is None:
        raise DevError(f"없는 개발 요청이에요: {label(no)}")
    return _request(row)


def texts(conn, no: int) -> list[tuple]:
    """요청서 판들, 처음부터: (판, 제목, 구분, 내용, 관련, 희망 시행일, 쓴 사람, 쓴 시각)."""
    return conn.execute("select version, title, category, body, related, due_date, written_by, written_at"
                        " from dev_request_texts where request_no = %s order by version", (no,)).fetchall()


def events(conn, no: int) -> list[tuple]:
    """단계 이력, 처음부터: (행, 상태, 의견, 담당, 검수자, 작업일, 작업 번호, 요청서 판, 같은 사람, 한 사람, 시각)."""
    return conn.execute("select id, status, message, assignee, tester, job_date, job_no, text_version, same_person,"
                        " acted_by, acted_at from dev_request_events where request_no = %s order by id", (no,)).fetchall()


@dataclass(frozen=True)
class Interpretation:
    request_no: int
    version: int
    job_date: dt.date
    job_no: int
    text_version: int
    status: str             # DRAFT 해석안 / QUESTIONS 질문만
    summary: str
    body: str               # 해석서 (마크다운 다섯 절)
    result: dict
    source_commit: str
    spec_version: str
    erd_version: str
    created_at: dt.datetime


def interpretations(conn, no: int) -> list[Interpretation]:
    return [Interpretation(*r) for r in conn.execute(
        "select request_no, version, job_date, job_no, text_version, status, summary, body, result, source_commit,"
        " spec_version, erd_version, created_at from dev_interpretations where request_no = %s order by version",
        (no,))]


def evidence(conn, no: int) -> list[tuple]:
    """증적, 처음부터: (행, 종류, 제목, 내용, 링크, 파일 이름, 크기, sha256, 쓴 사람, 시각). 파일 내용은 `evidence_file`로."""
    return conn.execute("select id, kind, title, body, url, file_name, file_size, file_sha256, written_by, written_at"
                        " from dev_evidence where request_no = %s order by id", (no,)).fetchall()


def evidence_file(conn, evidence_id: int) -> tuple[str, bytes]:
    row = conn.execute("select file_name, file_data from dev_evidence where id = %s and kind = 'FILE'",
                       (evidence_id,)).fetchone()
    if row is None:
        raise DevError(f"첨부 파일이 없는 증적이에요: {evidence_id}")
    return row[0], bytes(row[1])


def records(conn, no: int) -> list[tuple]:
    """개발 기록, 처음부터: (행, 종류, 해석서 판, 대안, 내용, PR, 브랜치, 커밋, 마이그레이션, 스펙, ERD, verify, 쓴 사람, 시각)."""
    return conn.execute("select id, kind, interpretation_version, option_no, body, pr_no, branch, commit_sha, migrations,"
                        " spec_version, erd_version, verify, written_by, written_at from dev_records"
                        " where request_no = %s order by id", (no,)).fetchall()


# ---------- 권한 ----------

def rights(conn, user: str, today: dt.date) -> set[str]:
    """개발 요청 업무 권한(DEV_REQUEST·DEV_IT·DEV_RELEASE). 사용자가 없으면 누구나, 권한 관리자는 셋 다예요."""
    if not approval.has_users(conn):
        return set(RIGHTS)
    have = set(approval.rights_of(conn, user, None, today))
    return set(RIGHTS) if "RIGHTS_ADMIN" in have else have & set(RIGHTS)


def _need(conn, user: str, right: str, today: dt.date) -> None:
    if right not in rights(conn, user, today):
        raise DevError(f"{user}에게 {approval.RIGHTS[right]} 권한이 없어요 (STP-5200)")


def _holders(conn, right: str) -> set[str]:
    return {u for (u,) in conn.execute("select distinct user_id from user_rights_v where account_id is null"
                                       " and right_code in (%s, 'RIGHTS_ADMIN')", (right,))}


# ---------- 쓰기 ----------

def _lock(conn, no: int) -> None:
    conn.execute("select pg_advisory_xact_lock(hashtext('ministp.dev_request:' || %s))", (no,))


def _status(conn, no: int) -> str:
    row = conn.execute("select status from dev_request_events where request_no = %s order by id desc limit 1",
                       (no,)).fetchone()
    if row is None:
        if not conn.execute("select 1 from dev_requests where request_no = %s", (no,)).fetchone():
            raise DevError(f"없는 개발 요청이에요: {label(no)}")
        return ""
    return row[0]


def _move(conn, no: int, status: str, user: str, message: str = "", **cols) -> None:
    """단계 이력 한 행 (상태 이동을 확인하고, 감사 로그에 한 줄)."""
    now = _status(conn, no)
    if status not in NEXT.get(now, ()):
        if now in ENDED:
            raise DevError(f"{label(no)}은 {STATUSES[now]}된 요청이에요")
        can = ", ".join(STATUSES[s] for s in NEXT.get(now, ()))
        raise DevError(f"{label(no)}은 지금 {STATUSES.get(now, now)}이라 {STATUSES[status]}(으)로 넘길 수 없어요"
                       + (f" (다음은 {can})" if can else ""))
    message = (message or "").strip()
    if status in NEEDS_REASON and not message:
        raise DevError(f"{STATUSES[status]}은 사유를 넣어 주세요")
    if len(message) > MESSAGE_MAX:
        raise DevError(f"의견은 {MESSAGE_MAX:,}자까지예요")
    names = ["request_no", "status", "message", "acted_by", *cols]
    conn.execute(f"insert into dev_request_events ({', '.join(names)}) values ({', '.join(['%s'] * len(names))})",
                 (no, status, message, user, *cols.values()))
    audit.record(conn, "DEV_STEP", target=label(no),
                 detail={"status": status, "message": message[:200] or None,
                         **{k: (str(v) if isinstance(v, dt.date) else v) for k, v in cols.items() if v not in (None, False)}})


def _clean_text(title: str, category: str, body: str, related, due_date) -> tuple:
    title = " ".join((title or "").split())
    if not title or len(title) > TITLE_MAX:
        raise DevError(f"제목은 1~{TITLE_MAX}자예요")
    category = (category or "").strip().upper()
    if category not in CATEGORIES:
        raise DevError(f"구분은 {', '.join(f'{k} {v}' for k, v in CATEGORIES.items())} 가운데 하나예요: {category}")
    body = (body or "").strip()
    if not body:
        raise DevError("요청 내용을 써 주세요 (배경·근거, 요구 내용, 바라는 결과)")
    if len(body) > BODY_MAX:
        raise DevError(f"요청 내용은 {BODY_MAX:,}자까지예요")
    if isinstance(related, str):
        related = re.split(r"[\s,]+", related)
    related = [x.strip() for x in related or [] if x and x.strip()]
    if len(related) > 20 or any(len(x) > 40 for x in related):
        raise DevError("관련 항목은 20개까지, 하나에 40자까지예요 (계정·모형·화면·규칙 번호를 빈칸으로 나눠요)")
    return title, category, body, related, due_date


def add(conn, title: str, category: str, body: str, today: dt.date, *, related=None,
        due_date: dt.date | None = None) -> Request:
    """현업이 개발 요청을 올려요 (요청서 1판 + '요청'). 요청번호는 DR- + 네 자리, 처음부터 차례로."""
    user = approval.actor()
    title, category, body, related, due_date = _clean_text(title, category, body, related, due_date)
    with conn.transaction():
        _need(conn, user, "DEV_REQUEST", today)
        conn.execute("select pg_advisory_xact_lock(hashtext('ministp.dev_request_no'))")
        no = conn.execute("select coalesce(max(request_no), 0) + 1 from dev_requests").fetchone()[0]
        if no > 9999:
            raise DevError("요청번호를 다 썼어요 (DR-9999까지)")
        conn.execute("insert into dev_requests (request_no, requested_on, requested_by) values (%s, %s, %s)",
                     (no, today, user))
        conn.execute("insert into dev_request_texts (request_no, version, title, category, body, related, due_date,"
                     " written_by) values (%s, 1, %s, %s, %s, %s, %s, %s)",
                     (no, title, category, body, related, due_date, user))
        audit.record(conn, "DEV_REQUEST", target=label(no), detail={"title": title, "category": category})
        _move(conn, no, "SUBMITTED", user, text_version=1)
    return get(conn, no)


def edit(conn, no, title: str, category: str, body: str, today: dt.date, *, related=None,
         due_date: dt.date | None = None) -> Request:
    """요청서를 고쳐 새 판으로 쌓아요. IT가 접수하기 전(요청)이나 보완 요청을 받았을 때만, 요청자가 해요.
    보완 요청이면 고친 판으로 다시 요청해요."""
    no = parse_no(no)
    user = approval.actor()
    title, category, body, related, due_date = _clean_text(title, category, body, related, due_date)
    with conn.transaction():
        _lock(conn, no)
        r = get(conn, no)
        if r.requested_by != user:
            raise DevError(f"{r.label}을 쓴 사람({r.requested_by})만 고쳐요")
        if r.status not in ("SUBMITTED", "RETURNED"):
            raise DevError(f"{r.label}은 {STATUSES[r.status]}이라 고치지 않아요. IT가 접수하면 요청서는 잠겨요"
                           " (고칠 땐 IT가 '보완 요청'으로 돌려줘요)")
        same = (title, category, body, related, due_date) == (r.title, r.category, r.body, r.related, r.due_date)
        if same:
            raise DevError("바뀐 것이 없어요")
        _need(conn, user, "DEV_REQUEST", today)
        v = r.version + 1
        conn.execute("insert into dev_request_texts (request_no, version, title, category, body, related, due_date,"
                     " written_by) values (%s, %s, %s, %s, %s, %s, %s, %s)",
                     (no, v, title, category, body, related, due_date, user))
        audit.record(conn, "DEV_EDIT", target=label(no), detail={"version": v, "title": title})
        if r.status == "RETURNED":
            _move(conn, no, "SUBMITTED", user, f"{v}판으로 다시 요청", text_version=v)
    return get(conn, no)


def accept(conn, no, today: dt.date, *, assignee: str | None = None, message: str = "") -> Request:
    """IT가 요청을 확인하고 접수해요. 담당은 비우면 접수한 사람이에요."""
    no = parse_no(no)
    user = approval.actor()
    with conn.transaction():
        _lock(conn, no)
        _need(conn, user, "DEV_IT", today)
        assignee = (assignee or "").strip() or user
        if approval.has_users(conn) and "DEV_IT" not in rights(conn, assignee, today):
            raise DevError(f"담당 {assignee}에게 개발 담당 권한이 없어요")
        _move(conn, no, "ACCEPTED", user, message, assignee=assignee)
    return get(conn, no)


def _it_step(status: str):
    def run(conn, no, reason: str, today: dt.date) -> Request:
        no = parse_no(no)
        user = approval.actor()
        with conn.transaction():
            _lock(conn, no)
            _need(conn, user, "DEV_IT", today)
            _move(conn, no, status, user, reason)
        return get(conn, no)
    run.__doc__ = f"IT가 {STATUSES[status]}(으)로 넘겨요 (사유 필수)."
    return run


ret = _it_step("RETURNED")
reject = _it_step("REJECTED")
skip_ai = _it_step("AI_SKIPPED")


def cancel(conn, no, reason: str, today: dt.date) -> Request:
    """요청을 거둬요. 요청자는 IT가 접수하기 전에, IT는 배포 승인 전까지 해요 (사유 필수)."""
    no = parse_no(no)
    user = approval.actor()
    with conn.transaction():
        _lock(conn, no)
        r = get(conn, no)
        if r.ended:
            raise DevError(f"{r.label}은 {STATUSES[r.status]}된 요청이에요")
        mine = r.requested_by == user and r.status in ("SUBMITTED", "RETURNED")
        if not mine:
            _need(conn, user, "DEV_IT", today)
        _move(conn, no, "CANCELED", user, reason)
    return get(conn, no)


def request_ai(conn, no, today: dt.date, *, note: str = "") -> Request:
    """IT가 AI에게 해석을 맡겨요 (AI 작업 종류 '개발 해석', LLM 요청번호). AI는 지금 소스·스펙·화면 정의를 읽고
    해석서(요구 요약, 지금 근거 파일:줄, 대안과 추천, 영향 범위, 확인 질문)를 써요. 코드는 고치지 않아요.
    다시 맡기면(질문에 답하거나 회의 결과를 반영) 앞 해석서를 이어 읽고 새 판을 써요."""
    from . import ai_ops
    no = parse_no(no)
    user = approval.actor()
    note = (note or "").strip()
    with conn.transaction():
        _lock(conn, no)
        _need(conn, user, "DEV_IT", today)
        r = get(conn, no)
        if "AI_REQUESTED" not in NEXT.get(r.status, ()):
            raise DevError(f"{r.label}은 지금 {STATUSES[r.status]}이라 AI 해석을 맡기지 않아요 (IT가 접수한 뒤에)")
        prompt = f"{r.label} 요청서 {r.version}판 해석" + (f"\n\n{note}" if note else "")
        job = ai_ops.submit(conn, "DEV", prompt, today, screen_id="STP-9510", dev=True)
        _move(conn, no, "AI_REQUESTED", user, note[:MESSAGE_MAX], job_date=job.job_date, job_no=job.job_no,
              text_version=r.version)
    return get(conn, no)


def job_request(conn, job_date: dt.date, job_no: int) -> int | None:
    """AI 작업이 해석하는 요청번호 (없으면 None)."""
    row = conn.execute("select request_no, text_version from dev_request_events where job_date = %s and job_no = %s"
                       " and status = 'AI_REQUESTED'", (job_date, job_no)).fetchone()
    return row[0] if row else None


def ai_finished(conn, job, status: str, message: str, result: dict, by: str) -> int | None:
    """AI 작업이 끝났을 때(작업자, 또는 대기 중 취소) 그 요청에 해석서를 남기고 단계를 넘겨요. 작업자의 트랜잭션 안에서
    불려요. 그새 요청이 취소됐거나 다시 맡겨졌으면 해석서만 남기고 단계는 그대로 둬요. 해석서 판(없으면 None)."""
    row = conn.execute("select request_no, text_version from dev_request_events where job_date = %s and job_no = %s"
                       " and status = 'AI_REQUESTED'", (job.job_date, job.job_no)).fetchone()
    if row is None:
        return None
    no, text_version = row
    _lock(conn, no)
    version = None
    result = result or {}
    if result.get("interpretation"):
        version = _save_interpretation(conn, no, job, text_version, result)
    last = conn.execute("select status, job_date, job_no from dev_request_events where request_no = %s"
                        " order by id desc limit 1", (no,)).fetchone()
    if last != ("AI_REQUESTED", job.job_date, job.job_no):
        return version
    step = {"DONE": "AI_DONE", "QUESTION": "AI_QUESTION"}.get(status, "AI_FAILED")
    text = " ".join((message or "").split())[:500]
    if step != "AI_FAILED" and version:
        text = f"해석서 {version}판 · {text}"
    conn.execute("insert into dev_request_events (request_no, status, message, job_date, job_no, acted_by)"
                 " values (%s, %s, %s, %s, %s, %s)", (no, step, text or STATUSES[step], job.job_date, job.job_no, by))
    return version


def _save_interpretation(conn, no: int, job, text_version: int, result: dict) -> int:
    it = result["interpretation"]
    src = result.get("source") or {}
    v = conn.execute("select coalesce(max(version), 0) + 1 from dev_interpretations where request_no = %s",
                     (no,)).fetchone()[0]
    conn.execute("insert into dev_interpretations (request_no, version, job_date, job_no, text_version, status, summary,"
                 " body, result, source_commit, spec_version, erd_version) values (%s, %s, %s, %s, %s, %s, %s, %s, %s,"
                 " %s, %s, %s)",
                 (no, v, job.job_date, job.job_no, text_version, "QUESTIONS" if it.get("status") == "questions" else
                  "DRAFT", (it.get("summary") or "")[:1000] or "(요약 없음)", render(it, src), Jsonb(it),
                  str(src.get("commit") or "")[:40], str(src.get("spec") or "")[:20], str(src.get("erd") or "")[:20]))
    return v


def design(conn, no, body: str, today: dt.date, *, interpretation: int | None = None,
           option: int | None = None) -> Request:
    """IT가 설계를 확정해요: 채택한 해석서 판·대안 번호와 설계 요지(바뀐 점). 제도 도입·원장·회계 로직 요청은 회의록 증적이
    먼저 있어야 해요(12/12 사용자 결정). 해석을 건너뛴 요청은 해석서 없이 설계 요지만 남겨요."""
    no = parse_no(no)
    user = approval.actor()
    body = (body or "").strip()
    if not body:
        raise DevError("설계 요지(채택한 대안과 바뀐 점, 스키마·화면·시험)를 써 주세요")
    if len(body) > BODY_MAX:
        raise DevError(f"설계 요지는 {BODY_MAX:,}자까지예요")
    with conn.transaction():
        _lock(conn, no)
        _need(conn, user, "DEV_IT", today)
        r = get(conn, no)
        found = {i.version: i for i in interpretations(conn, no)}
        if interpretation is None and r.status in ("AI_DONE", "AI_QUESTION") and found:
            interpretation = max(found)
        if interpretation is not None:
            it = found.get(int(interpretation))
            if it is None:
                raise DevError(f"{r.label}에 해석서 {interpretation}판이 없어요")
            options = it.result.get("options") or []
            if option is None:
                option = next((i for i, o in enumerate(options, 1) if o.get("recommended")), None)
            if option is not None and not 1 <= int(option) <= len(options):
                raise DevError(f"해석서 {interpretation}판의 대안은 1~{len(options)}번이에요")
        elif option is not None:
            raise DevError("대안 번호는 해석서 판과 함께 넣어요")
        if r.category in MEETING_REQUIRED and not conn.execute(
                "select 1 from dev_evidence where request_no = %s and kind = 'MEETING'", (no,)).fetchone():
            raise DevError(f"{r.label}은 {CATEGORIES[r.category]} 요청이라 회의록 증적이 먼저 있어야 설계를 확정해요"
                           " ('증적 추가'에서 회의록)")
        conn.execute("insert into dev_records (request_no, kind, interpretation_version, option_no, body, written_by)"
                     " values (%s, 'DESIGN', %s, %s, %s, %s)", (no, interpretation, option, body, user))
        _move(conn, no, "DESIGNED", user, (f"해석서 {interpretation}판" + (f" 대안 {option}" if option else "") + " 채택"
                                          if interpretation else "해석서 없이 설계"))
    return get(conn, no)


def _pr(conn, no: int, user: str, pr_no: int | None, branch: str, commit: str, note: str) -> None:
    branch, commit = (branch or "").strip(), (commit or "").strip()
    if pr_no is None and not branch:
        raise DevError("PR 번호나 브랜치를 넣어 주세요")
    if pr_no is not None and pr_no <= 0:
        raise DevError("PR 번호는 양수예요")
    if commit and not re.fullmatch(r"[0-9a-f]{7,40}", commit):
        raise DevError(f"커밋은 7~40자리 16진수예요: {commit}")
    conn.execute("insert into dev_records (request_no, kind, body, pr_no, branch, commit_sha, written_by)"
                 " values (%s, 'PR', %s, %s, %s, %s, %s)", (no, (note or "").strip(), pr_no, branch, commit, user))
    audit.record(conn, "DEV_EVIDENCE", target=label(no), detail={"kind": "PR", "pr": pr_no, "branch": branch or None})


def develop(conn, no, today: dt.date, *, pr_no: int | None = None, branch: str = "", message: str = "") -> Request:
    """IT가 개발을 시작해요 (설계 확정 뒤, 또는 테스트 반려·뒤늦게 고칠 것이 생겨 다시). PR·브랜치를 함께 남길 수 있어요."""
    no = parse_no(no)
    user = approval.actor()
    with conn.transaction():
        _lock(conn, no)
        _need(conn, user, "DEV_IT", today)
        _move(conn, no, "DEVELOPING", user, message)
        if pr_no is not None or (branch or "").strip():
            _pr(conn, no, user, pr_no, branch, "", "")
    return get(conn, no)


def add_pr(conn, no, today: dt.date, *, pr_no: int | None = None, branch: str = "", commit: str = "",
           note: str = "") -> Request:
    """개발 PR·브랜치·커밋을 남겨요 (설계 확정부터 배포 승인 전까지)."""
    no = parse_no(no)
    user = approval.actor()
    with conn.transaction():
        _lock(conn, no)
        _need(conn, user, "DEV_IT", today)
        r = get(conn, no)
        if r.status not in ("DESIGNED", "DEVELOPING", "TEST_REQUESTED", "TEST_FAILED", "TESTED"):
            raise DevError(f"{r.label}은 {STATUSES[r.status]}이라 PR을 남기지 않아요 (설계 확정부터 배포 승인 전까지)")
        _pr(conn, no, user, pr_no, branch, commit, note)
    return get(conn, no)


def request_test(conn, no, today: dt.date, *, tester: str | None = None, message: str = "") -> Request:
    """IT가 테스트를 요청해요. 검수자는 비우면 요청한 현업이에요 (12/12 사용자 결정: 테스트 통과는 요청자나 지정 검수자만)."""
    no = parse_no(no)
    user = approval.actor()
    with conn.transaction():
        _lock(conn, no)
        _need(conn, user, "DEV_IT", today)
        r = get(conn, no)
        tester = (tester or "").strip() or r.requested_by
        if approval.has_users(conn) and not conn.execute("select 1 from app_users where user_id = %s",
                                                         (tester,)).fetchone():
            raise DevError(f"등록되지 않은 사용자예요: {tester}")
        if tester == r.developer and tester != r.requested_by:
            raise DevError(f"개발한 사람({tester})은 검수자가 될 수 없어요")
        _move(conn, no, "TEST_REQUESTED", user, message, tester=tester)
    return get(conn, no)


def test_result(conn, no, passed: bool, message: str, today: dt.date) -> Request:
    """검수자가 테스트를 통과·반려해요 (반려는 사유 필수). 결과는 개발 기록에도 한 행 남아요."""
    no = parse_no(no)
    user = approval.actor()
    with conn.transaction():
        _lock(conn, no)
        r = get(conn, no)
        if r.status == "TEST_REQUESTED" and r.tester != user:
            raise DevError(f"{r.label}의 테스트는 검수자 {r.tester}만 통과·반려해요")
        status = "TESTED" if passed else "TEST_FAILED"
        _move(conn, no, status, user, message)
        conn.execute("insert into dev_records (request_no, kind, body, written_by) values (%s, 'TEST', %s, %s)",
                     (no, ("통과" if passed else "반려") + (f": {message.strip()}" if (message or "").strip() else ""),
                      user))
    return get(conn, no)


def approve_release(conn, no, today: dt.date, *, message: str = "") -> Request:
    """배포 승인권자가 운영 배포를 승인해요. 개발한 사람은 못 해요. 다른 배포 승인권자가 없을 때만 같은 사람으로 남아요."""
    no = parse_no(no)
    user = approval.actor()
    with conn.transaction():
        _lock(conn, no)
        _need(conn, user, "DEV_RELEASE", today)
        r = get(conn, no)
        same = False
        if r.developer == user:
            others = sorted(_holders(conn, "DEV_RELEASE") - {user})
            if others:
                raise DevError(f"개발한 사람({user})은 배포 승인을 못 해요. 다른 배포 승인권자({', '.join(others)})가 해요")
            same = True
            message = (message.strip() + " · " if (message or "").strip() else "") + "다른 배포 승인권자가 없어 개발자가 승인"
        _move(conn, no, "RELEASE_APPROVED", user, message, same_person=same)
    return get(conn, no)


def deploy(conn, no, today: dt.date, *, commit: str, migrations: list[str], spec_version: str = "",
           erd_version: str = "", verify: dict | None = None, note: str = "") -> Request:
    """운영에 배포한 것을 남겨요 (`dev deploy`가 운영 폴더에서 커밋·적용 마이그레이션·스펙·ERD 판·verify 결과를 모아요).
    verify에 문제가 있으면 배포 완료로 남기지 않아요."""
    no = parse_no(no)
    user = approval.actor()
    commit = (commit or "").strip()
    if not re.fullmatch(r"[0-9a-f]{7,40}", commit):
        raise DevError(f"운영 커밋은 7~40자리 16진수예요: {commit or '(없음)'}")
    verify = verify or {}
    if verify and not verify.get("ok", False):
        raise DevError(f"verify 문제 {verify.get('bad', '?')}건: 배포 완료로 남기지 않아요. 원인을 먼저 확인해 주세요")
    with conn.transaction():
        _lock(conn, no)
        have = rights(conn, user, today)
        if not have & {"DEV_IT", "DEV_RELEASE"}:
            raise DevError(f"{user}에게 개발 담당·배포 승인 권한이 없어요 (STP-5200)")
        r = get(conn, no)
        if r.status != "RELEASE_APPROVED":
            raise DevError(f"{r.label}은 {STATUSES[r.status]}이라 배포를 남기지 않아요 (배포 승인 뒤에)")
        conn.execute("insert into dev_records (request_no, kind, body, commit_sha, migrations, spec_version, erd_version,"
                     " verify, written_by) values (%s, 'DEPLOY', %s, %s, %s, %s, %s, %s, %s)",
                     (no, (note or "").strip(), commit, list(migrations), spec_version, erd_version, Jsonb(verify), user))
        audit.record(conn, "DEV_DEPLOY", target=label(no),
                     detail={"commit": commit, "migrations": len(migrations), "spec": spec_version or None,
                             "erd": erd_version or None, "verify": verify.get("ok")})
        _move(conn, no, "DEPLOYED", user, note or f"운영 커밋 {commit[:8]}")
    return get(conn, no)


def close(conn, no, today: dt.date, *, message: str = "") -> Request:
    """배포 뒤 요청자(또는 IT)가 확인하고 끝내요."""
    no = parse_no(no)
    user = approval.actor()
    with conn.transaction():
        _lock(conn, no)
        r = get(conn, no)
        if r.requested_by != user:
            _need(conn, user, "DEV_IT", today)
        _move(conn, no, "CLOSED", user, message)
    return get(conn, no)


def add_evidence(conn, no, kind: str, today: dt.date, *, title: str = "", body: str = "", url: str = "",
                 file_name: str = "", data: bytes | None = None) -> int:
    """증적 한 줄(회의록·의견·메일 원문·외부 링크·첨부 파일). 이메일·협업 툴에 흩어지던 판단 근거를 요청에 쌓아요.
    고치거나 지울 수 없고, 파일은 sha256으로 묶여요. 요청자와 개발 요청 업무 권한이 있는 사람이 남겨요."""
    no = parse_no(no)
    user = approval.actor()
    kind = (kind or "").strip().upper()
    if kind not in EVIDENCE:
        raise DevError(f"증적 종류는 {', '.join(f'{k} {v}' for k, v in EVIDENCE.items())} 가운데 하나예요: {kind}")
    title, body, url, file_name = " ".join((title or "").split())[:200], (body or "").strip(), (url or "").strip(), \
        (file_name or "").strip()
    size = digest = None
    if kind in ("MEETING", "COMMENT", "MAIL") and not body:
        raise DevError(f"{EVIDENCE[kind]} 내용을 넣어 주세요")
    if len(body) > EVIDENCE_MAX:
        raise DevError(f"내용은 {EVIDENCE_MAX:,}자까지예요 (더 길면 파일로 붙여요)")
    if kind == "LINK" and not re.match(r"^https?://\S+$", url):
        raise DevError("외부 링크는 http:// 나 https:// 로 시작해요")
    if kind == "FILE":
        if not data or not file_name:
            raise DevError("첨부 파일과 이름을 넣어 주세요")
        if len(data) > FILE_MAX:
            raise DevError(f"첨부 파일은 {FILE_MAX // 1024 // 1024}MB까지예요")
        size, digest = len(data), hashlib.sha256(data).hexdigest()
    elif data:
        raise DevError("파일은 첨부 파일(FILE) 증적에만 붙여요")
    with conn.transaction():
        _lock(conn, no)
        r = get(conn, no)
        if r.requested_by != user and not rights(conn, user, today):
            raise DevError(f"{user}에게 개발 요청 업무 권한이 없어요 (STP-5200)")
        eid = conn.execute(
            "insert into dev_evidence (request_no, kind, title, body, url, file_name, file_size, file_sha256, file_data,"
            " written_by) values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) returning id",
            (no, kind, title, body, url, file_name or None, size, digest, data if kind == "FILE" else None,
             user)).fetchone()[0]
        audit.record(conn, "DEV_EVIDENCE", target=label(no),
                     detail={"kind": kind, "title": title or None, "file": file_name or None,
                             "sha256": digest[:12] if digest else None})
    return eid


# ---------- 해석서 ----------

def render(it: dict, source: dict | None = None) -> str:
    """AI 해석 결과(submit_interpretation) → 해석서 마크다운 다섯 절."""
    source = source or {}
    out = []
    head = " · ".join(x for x in (f"소스 `{source['commit']}`" if source.get("commit") else "",
                                   f"스펙 v{source['spec']}" if source.get("spec") else "",
                                   f"ERD v{source['erd']}" if source.get("erd") else "",
                                   f"열어 본 파일 {source['files']}개" if source.get("files") else "") if x)
    if head:
        out += [head, ""]
    out += ["## 1. 요구 요약", "", (it.get("summary") or "").strip() or "(요약 없음)", ""]
    facts = it.get("facts") or []
    out += ["## 2. 지금 시스템이 하는 것 (근거)", ""]
    if facts:       # 글이 길어 표 대신 목록으로 (좁은 칸에서도 줄이 접혀요), 근거는 그 줄 끝에
        out += [f"{i}. {_cell(f.get('text'))} — 근거 `{_cell(f.get('ref'))}`" for i, f in enumerate(facts, 1)]
    else:
        out.append("(근거 없음)")
    out.append("")
    options = it.get("options") or []
    out += ["## 3. 방향 설계 (대안)", ""]
    for i, o in enumerate(options, 1):
        tags = ["추천" if o.get("recommended") else "",
                "원장 로직 변경" if o.get("ledger_change") else "원장 로직 변경 없음",
                "스키마 변경" if o.get("schema_change") else "",
                f"규모 {o['size']}" if o.get("size") else ""]
        out += [f"### 대안 {i}. {' '.join(str(o.get('title') or '').split())}", "",
                " · ".join(t for t in tags if t), "", str(o.get("approach") or "").strip(), ""]
        if o.get("risks"):
            out += [f"위험: {' '.join(str(o['risks']).split())}", ""]
    if not options:
        out += ["(확인 질문에 답을 받은 뒤 대안을 써요)", ""]
    impact = it.get("impact") or {}
    out += ["## 4. 영향 범위" + (" (추천 대안)" if options else ""), ""]
    names = {"tables": "표·스키마", "logic": "로직", "screens": "화면", "rules": "스펙 규칙", "tests": "시험"}
    rows = [(names[k], ", ".join(str(x) for x in impact.get(k) or [])) for k in names if impact.get(k)]
    if rows:
        out += [f"- **{a}** {_cell(b)}" for a, b in rows]
    else:
        out.append("(아직 정하지 않음)")
    out.append("")
    qs = [str(q).strip() for q in it.get("questions") or [] if str(q).strip()]
    out += ["## 5. 확인 질문", ""]
    out += [f"{i}. {q}" for i, q in enumerate(qs, 1)] if qs else ["(없음)"]
    return "\n".join(out).strip()


def _cell(v) -> str:
    return " ".join(str("" if v is None else v).split()).replace("|", "｜")


def request_text(r: Request) -> str:
    """요청서를 AI·문서에 보일 글로."""
    lines = [f"[개발 요청 {r.label} · 요청서 {r.version}판]", f"제목: {r.title}", f"구분: {CATEGORIES[r.category]}"]
    if r.related:
        lines.append(f"관련: {' '.join(r.related)}")
    if r.due_date:
        lines.append(f"희망 시행일: {r.due_date}")
    lines += ["", r.body]
    return "\n".join(lines)
