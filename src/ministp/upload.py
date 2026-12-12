"""일괄 업로드 (R-108, ERD v2.18): 법인이 가진 기준정보를 엑셀·CSV 한 파일로 넣어요.

법인이 새로 도입할 때 기준정보의 주인은 그 법인이에요. 법인·계좌·사용자·권한·한도 종류·투자 지침을 명령으로 한 건씩
넣지 않고, 양식(`template`)에 채운 파일을 검증·미리보기(`check`)한 뒤 적용(`apply`)해요.

규칙:
- 행마다 지금 DB와 비교해 새로·바뀜·같음·오류를 정해요. 같음은 건너뛰어서, 같은 파일을 다시 올려도 바뀌는 것이 없어요.
- 적용은 파일 전체가 한 트랜잭션이에요. 오류 행이 하나라도 있으면 아무것도 넣지 않아요.
- 행은 기존 명령과 같은 함수로 넣어요(`accounts`, `approval`, `limits`). 권한 검사, 제약, 감사 로그가 그대로 걸려요.
- 빈칸은 "지금 값 그대로"예요. 값을 지우는 칸(위반 기준, 한도)은 `없음`이라고 적어요.
- 파일에 없는 행은 지우지 않아요. 그만 쓸 것은 상태·사용 열로 분명히 바꿔요.
- 이력형 기준정보는 적용일 열로 새 행을 더하고, 지난 행은 고치지 않아요.
- 양식에 없는 열이 있으면 그 시트를 받지 않아요(계좌번호·인증키 같은 열이 섞여 들어오지 않게).
- 적용했거나 거부된 업로드는 이력(`upload_batches`, `upload_rows`)에 남아요. 미리보기는 남기지 않아요.
"""
from __future__ import annotations

import contextvars
import csv
import datetime as dt
import hashlib
import io
import pathlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

import psycopg
from psycopg.types.json import Jsonb

from . import accounts, approval, audit, codes, company_chart, limits
from .ops import OpsError

ACTIONS = {"NEW": "새로", "CHANGE": "바뀜", "SAME": "같음", "ERROR": "오류"}
OUTCOMES = {"APPLIED": "적용", "REFUSED": "거부"}
DEFAULT_REASON = "일괄 업로드"
YES = ("y", "yes", "예", "o", "1", "true", "사용", "부여", "허용", "on", "켬")
NO = ("n", "no", "아니오", "아니요", "x", "0", "false", "사용 안 함", "미사용", "회수", "off", "끔")


class UploadError(OpsError):
    pass


class RowError(Exception):
    """A row that cannot go in, with the column it is about."""

    def __init__(self, message: str, column: str | None = None):
        super().__init__(message)
        self.column = column


@dataclass(frozen=True)
class Column:
    key: str
    label: str
    required: bool = False
    help: str = ""

    @property
    def header(self) -> str:
        return self.label + ("*" if self.required else "")


@dataclass
class Row:
    """One data row of a sheet: its row number in the file and its cells by column key ('' = blank)."""
    sheet_row: int
    cells: dict[str, str]

    def get(self, key: str) -> str:
        return self.cells.get(key, "")


@dataclass
class Plan:
    """What one row will do: its action and, for a change, what changes (shown in the preview, kept in history)."""
    action: str                       # NEW, CHANGE, SAME
    changes: dict = field(default_factory=dict)
    apply: Callable[[], None] | None = None
    warning: str | None = None        # goes in anyway (v2.19), shown in the preview and kept in history


@dataclass(frozen=True)
class Kind:
    code: str                         # DB code (upload_rows.kind)
    key: str                          # command-line name
    sheet: str                        # sheet name in the workbook
    title: str
    columns: tuple[Column, ...]
    plan: Callable[[psycopg.Connection, Row, dt.date], Plan]
    key_of: Callable[[Row], str]
    current: Callable[[psycopg.Connection, dt.date], list[list]]
    order: Callable[[Row], tuple] = lambda r: ()

    def column(self, header: str) -> Column | None:
        h = header.strip().rstrip("*").strip()
        return next((c for c in self.columns if h in (c.label, c.key)), None)


# ---------- 칸 읽기 ----------

def _date(text: str, column: str, default: dt.date | None = None) -> dt.date | None:
    if not text:
        return default
    try:
        return dt.date.fromisoformat(text.replace(".", "-").replace("/", "-"))
    except ValueError:
        raise RowError(f"날짜는 YYYY-MM-DD예요: {text}", column) from None


def _int(text: str, column: str) -> int | None:
    if not text:
        return None
    raw = text.replace(",", "").replace("원", "").strip()
    try:
        return int(raw)
    except ValueError:
        raise RowError(f"정수를 넣어 주세요: {text}", column) from None


def _flag(text: str, column: str) -> bool | None:
    if not text:
        return None
    t = text.strip().lower()
    if t in YES:
        return True
    if t in NO:
        return False
    raise RowError(f"Y 또는 N으로 넣어 주세요: {text}", column)


def _reason(row: Row) -> str:
    return row.get("reason") or DEFAULT_REASON


def _yn(v: bool | None) -> str:
    return "" if v is None else ("Y" if v else "N")


# ---------- 법인 ----------

COMPANY_COLUMNS = (
    Column("company_id", "법인ID", True, "C와 숫자 4자리 (예: C0002)"),
    Column("alias", "별칭", True, "화면에 쓰는 짧은 이름. 등록한 뒤에는 바꾸지 않아요"),
    Column("legal_name", "법인명", False, "처음 등록할 때 넣으면 법인 정보 이력이 시작돼요"),
    Column("biz_reg_no", "사업자등록번호", False, "숫자 10자리, 하이픈은 빼도 돼요"),
    Column("fiscal_end_month", "결산월", False, "1~12 (비우면 12)"),
    Column("erp_code", "ERP회사코드", False, "법인마다 달라야 해요"),
    Column("effective_from", "적용시작일", False, "법인 정보·ERP 회사코드가 바뀌는 날 (비우면 오늘)"),
    Column("reason", "사유", False, f"비우면 '{DEFAULT_REASON}'"),
)


def _plan_company(conn, row: Row, today: dt.date) -> Plan:
    cid, alias = row.get("company_id"), row.get("alias")
    if not accounts.COMPANY_ID_RE.match(cid):
        raise RowError(f"법인 ID는 C와 숫자 4자리예요: {cid}", "법인ID")
    name, biz = row.get("legal_name") or None, row.get("biz_reg_no").replace("-", "") or None
    fiscal = _int(row.get("fiscal_end_month"), "결산월")
    erp_code = row.get("erp_code") or None
    eff = _date(row.get("effective_from"), "적용시작일", today)
    reason = _reason(row)
    found = conn.execute("select alias from companies where company_id = %s", (cid,)).fetchone()
    if found is None:
        if (biz or fiscal) and not name:
            raise RowError("법인 정보(사업자등록번호·결산월)를 넣으려면 법인명도 있어야 해요.", "법인명")
        changes = {k: v for k, v in (("alias", alias), ("legal_name", name), ("biz_reg_no", biz),
                                     ("fiscal_end_month", fiscal), ("erp_code", erp_code)) if v is not None}

        def apply():
            accounts.add_company(conn, cid, alias)
            if name:
                accounts.set_profile(conn, cid, eff, reason, legal_name=name, biz_reg_no=biz, fiscal_end_month=fiscal)
            if erp_code:
                accounts.set_erp_code(conn, cid, erp_code, eff, reason)
        return Plan("NEW", changes, apply)
    if found[0] != alias.strip():
        raise RowError(f"법인 별칭은 등록한 뒤 바꾸지 않아요 (지금 '{found[0]}'). 바뀐 이름은 법인명 열에 넣어 주세요.",
                       "별칭")
    changes = {}
    prof = accounts.profile_on(conn, cid, dt.date.max)
    want = {"legal_name": name, "biz_reg_no": biz, "fiscal_end_month": fiscal}
    have = {"legal_name": prof.legal_name, "biz_reg_no": prof.biz_reg_no,
            "fiscal_end_month": prof.fiscal_end_month} if prof else {}
    prof_changes = {k: [have.get(k), v] for k, v in want.items() if v is not None and have.get(k) != v}
    if prof is None and prof_changes and not name:
        raise RowError("처음 정하는 법인 정보에는 법인명이 있어야 해요.", "법인명")
    changes.update(prof_changes)
    old_code = accounts.erp_code_on(conn, cid, dt.date.max)
    if erp_code and erp_code != old_code:
        changes["erp_code"] = [old_code, erp_code]
    if not changes:
        return Plan("SAME")

    def apply():
        if prof_changes:
            accounts.set_profile(conn, cid, eff, reason, **{k: v for k, (_, v) in prof_changes.items()})
        if "erp_code" in changes:
            accounts.set_erp_code(conn, cid, erp_code, eff, reason)
    return Plan("CHANGE", changes, apply)


def _current_companies(conn, today: dt.date) -> list[list]:
    out = []
    for cid, alias in conn.execute("select company_id, alias from companies order by company_id"):
        p = accounts.profile_on(conn, cid, dt.date.max)
        out.append([cid, alias, p.legal_name if p else "", (p.biz_reg_no or "") if p else "",
                    p.fiscal_end_month if p else "", accounts.erp_code_on(conn, cid, dt.date.max) or "", "", ""])
    return out


# ---------- 위탁계좌 ----------

ACCOUNT_COLUMNS = (
    Column("account_id", "계좌ID", True, "A와 숫자 4자리 (예: A0002)"),
    Column("company_id", "법인ID", True, "법인 시트나 이미 등록된 법인"),
    Column("alias", "별칭", True, "등록한 뒤에는 바꾸지 않아요"),
    Column("credential_ref", "인증정보이름", True, "PC 환경변수 이름의 앞부분 (예: KIS_2). 계좌번호·키를 넣는 자리가 아니에요"),
    Column("opened_on", "개설일", True, "원장을 시작할 날"),
    Column("status", "상태", False, "OPEN·SUSPENDED·CLOSED (비우면 그대로, 새 계좌는 OPEN)"),
    Column("status_from", "상태적용일", False, "비우면 오늘"),
    Column("reason", "사유", False, f"비우면 '{DEFAULT_REASON}'"),
)


def _plan_account(conn, row: Row, today: dt.date) -> Plan:
    aid = row.get("account_id")
    if not accounts.ACCOUNT_ID_RE.match(aid):
        raise RowError(f"계좌 ID는 A와 숫자 4자리예요: {aid}", "계좌ID")
    opened = _date(row.get("opened_on"), "개설일")
    status = row.get("status").upper() or None
    if status and status not in accounts.STATUSES:
        raise RowError(f"상태는 {', '.join(accounts.STATUSES)} 중 하나예요: {status}", "상태")
    status_from = _date(row.get("status_from"), "상태적용일", today)
    reason = _reason(row)
    found = conn.execute("select company_id, alias, credential_ref, opened_on from trading_accounts"
                         " where account_id = %s", (aid,)).fetchone()
    if found is None:
        changes = {"company_id": row.get("company_id"), "alias": row.get("alias"),
                   "credential_ref": row.get("credential_ref"), "opened_on": opened.isoformat()}
        if status and status != "OPEN":
            changes["status"] = status

        def apply():
            accounts.add_account(conn, aid, row.get("company_id"), row.get("alias"),
                                 credential_ref=row.get("credential_ref"), opened_on=opened)
            if status and status != "OPEN":
                accounts.set_status(conn, aid, status, status_from, reason)
        return Plan("NEW", changes, apply)
    for (key, label), have in zip((("company_id", "법인ID"), ("alias", "별칭"), ("credential_ref", "인증정보이름")),
                                  found[:3]):
        if row.get(key) != have:
            raise RowError(f"계좌의 {label}은 등록한 뒤 바꾸지 않아요 (지금 '{have}').", label)
    if opened != found[3]:
        raise RowError(f"계좌의 개설일은 등록한 뒤 바꾸지 않아요 (지금 {found[3]}).", "개설일")
    now = accounts.get_account(conn, aid).status
    if not status or status == now:
        return Plan("SAME")
    return Plan("CHANGE", {"status": [now, status]},
                lambda: accounts.set_status(conn, aid, status, status_from, reason))


def _current_accounts(conn, today: dt.date) -> list[list]:
    return [[a.account_id, a.company_id, a.alias, a.credential_ref, a.opened_on.isoformat(), a.status, "", ""]
            for a in accounts.list_accounts(conn)]


# ---------- 사용자·결재 권한 ----------

USER_COLUMNS = (
    Column("user_id", "사용자ID", True, "PC 로그인 이름 (공백 없이)"),
    Column("name", "이름", True, "등록한 뒤에는 바꾸지 않아요"),
)


def _plan_user(conn, row: Row, today: dt.date) -> Plan:
    uid, name = row.get("user_id"), row.get("name")
    if not uid or any(ch.isspace() for ch in uid):
        raise RowError(f"사용자 ID에는 공백을 넣지 않아요: {uid!r}", "사용자ID")
    found = conn.execute("select name from app_users where user_id = %s", (uid,)).fetchone()
    if found is None:
        return Plan("NEW", {"name": name}, lambda: approval.add_user(conn, uid, name, today))
    if found[0] != name:
        raise RowError(f"사용자 이름은 등록한 뒤 바꾸지 않아요 (지금 '{found[0]}').", "이름")
    return Plan("SAME")


def _current_users(conn, today: dt.date) -> list[list]:
    return [list(r) for r in conn.execute("select user_id, name from app_users order by user_id")]


RIGHT_COLUMNS = (
    Column("user_id", "사용자ID", True, "사용자 시트나 이미 등록된 사용자"),
    Column("right_code", "권한", True, "ORDER_WRITE 주문 작성, ORDER_APPROVE 주문 승인, RIGHTS_ADMIN 권한 관리"),
    Column("account_id", "계좌ID", False, "비우면 모든 계좌"),
    Column("granted", "부여", False, "Y 부여, N 회수 (비우면 Y)"),
    Column("max_order_value", "1건한도", False, "주문 승인만, 원 (비우면 한도 없음)"),
    Column("self_approve", "셀프승인", False, "주문 승인만, Y·N (비우면 N)"),
    Column("effective_from", "적용시작일", False, "비우면 오늘"),
    Column("reason", "사유", False, f"비우면 '{DEFAULT_REASON}'"),
)


def _plan_right(conn, row: Row, today: dt.date) -> Plan:
    uid, code, acct = row.get("user_id"), row.get("right_code").upper(), row.get("account_id") or None
    if code not in approval.RIGHTS:
        raise RowError(f"권한은 {', '.join(approval.RIGHTS)} 중 하나예요: {code}", "권한")
    granted = _flag(row.get("granted"), "부여")
    granted = True if granted is None else granted
    limit = _int(row.get("max_order_value"), "1건한도")
    self_ok = bool(_flag(row.get("self_approve"), "셀프승인"))
    eff = _date(row.get("effective_from"), "적용시작일", today)
    last = conn.execute(
        "select granted, max_order_value, self_approve from user_rights where user_id = %s and right_code = %s"
        " and coalesce(account_id, '') = %s order by effective_from desc, right_row_id desc limit 1",
        (uid, code, acct or "")).fetchone()
    want = (granted, limit if granted else None, self_ok if granted else False)
    if (last is None and not granted) or (last is not None and tuple(last) == want):
        return Plan("SAME")
    changes = {"granted": granted, "max_order_value": want[1], "self_approve": want[2] or None}
    if last is not None:
        changes = {k: [b, a] for k, b, a in zip(("granted", "max_order_value", "self_approve"), last, want) if b != a}
    return Plan("NEW" if last is None else "CHANGE", changes, lambda: approval.grant(
        conn, uid, code, today, account_id=acct, max_order_value=want[1], self_approve=want[2],
        effective_from=eff, reason=_reason(row), revoke=not granted))


def _current_rights(conn, today: dt.date) -> list[list]:
    return [[u, c, a or "", "Y", m or "", _yn(s) if c == "ORDER_APPROVE" else "", f.isoformat(), r or ""]
            for u, a, c, m, s, f, r in conn.execute(
                "select user_id, account_id, right_code, max_order_value, self_approve, effective_from, reason"
                " from user_rights_v order by user_id, right_code, coalesce(account_id, '')")]


# ---------- 한도 종류·투자 지침 ----------

LIMIT_KIND_COLUMNS = (
    Column("kind_code", "종류코드", True, "영문 대문자로 시작하는 2~30자"),
    Column("name", "이름", True, "1~30자"),
    Column("measure", "계산방식", True, ", ".join(limits.MEASURES) + " (등록한 뒤에는 바꾸지 않아요)"),
    Column("breach", "위반기준", False, "한도와 같은 단위, 지우려면 '없음'"),
    Column("breach_basis", "근거", False, "위반 기준의 근거"),
    Column("in_use", "사용", False, "Y·N (새 종류는 비우면 Y)"),
    Column("sort_order", "순서", False, "1 이상 (새 종류는 비우면 맨 뒤)"),
    Column("description", "설명", False, ""),
)


def _plan_limit_kind(conn, row: Row, today: dt.date) -> Plan:
    code, name, measure = row.get("kind_code").upper(), " ".join(row.get("name").split()), row.get("measure").upper()
    if measure not in limits.MEASURES:
        raise RowError(f"계산 방식은 {', '.join(limits.MEASURES)} 가운데 하나예요: {measure}", "계산방식")
    breach_text = row.get("breach")
    try:
        breach = limits._breach(measure, breach_text, name) if breach_text else None
    except limits.LimitError as e:
        raise RowError(str(e), "위반기준") from None
    in_use = _flag(row.get("in_use"), "사용")
    order = _int(row.get("sort_order"), "순서")
    basis, desc = row.get("breach_basis") or None, row.get("description") or None
    found = conn.execute("select 1 from limit_kinds where kind_code = %s", (code,)).fetchone()
    if found is None:
        changes = {k: (str(v) if k == "breach" else v) for k, v in (
            ("name", name), ("measure", measure), ("breach", breach), ("breach_basis", basis), ("in_use", in_use),
            ("sort_order", order), ("description", desc)) if v is not None}

        def apply():
            limits.add_kind(conn, code, name, measure, today, breach, basis, desc, order)
            if in_use is False:
                limits.set_kind(conn, code, today, in_use=False)
        return Plan("NEW", changes, apply)
    k = limits.kind(conn, code)
    if k.measure != measure:
        raise RowError(f"계산 방식은 등록한 뒤 바꾸지 않아요 (지금 {k.measure}).", "계산방식")
    want = {"name": name, "breach_basis": basis, "in_use": in_use, "sort_order": order, "description": desc}
    if breach_text:
        want["breach"] = breach
    changes = {key: [getattr(k, key), v] for key, v in want.items()
               if (v is not None or key == "breach") and getattr(k, key) != v}
    if not changes:
        return Plan("SAME")
    kw = {key: v for key, (_, v) in changes.items()}
    shown = {key: [None if b is None else str(b), None if a is None else str(a)] if key == "breach" else [b, a]
             for key, (b, a) in changes.items()}
    return Plan("CHANGE", shown, lambda: limits.set_kind(conn, code, today, **kw))


def _current_limit_kinds(conn, today: dt.date) -> list[list]:
    return [[k.code, k.name, k.measure, "" if k.breach is None else str(k.breach), k.breach_basis or "",
             _yn(k.in_use), k.sort_order, k.description] for k in limits.kinds(conn)]


GUIDE_COLUMNS = (
    Column("guide_id", "지침ID", True, "G와 숫자 2자리 (G00은 지침 없음 자리라 쓰지 않아요)"),
    Column("name", "이름", True, "등록한 뒤에는 바꾸지 않아요"),
    Column("description", "설명", False, ""),
)


def _plan_guide(conn, row: Row, today: dt.date) -> Plan:
    gid, name = row.get("guide_id").upper(), " ".join(row.get("name").split())
    found = conn.execute("select name from investment_guides where guide_id = %s", (gid,)).fetchone()
    if found is None:
        return Plan("NEW", {"name": name},
                    lambda: limits.add_guide(conn, gid, name, today, row.get("description") or None))
    if found[0] != name:
        raise RowError(f"지침 이름은 등록한 뒤 바꾸지 않아요 (지금 '{found[0]}').", "이름")
    return Plan("SAME")


def _current_guides(conn, today: dt.date) -> list[list]:
    return [[g, n, d or ""] for g, n, d in conn.execute(
        "select guide_id, name, description from investment_guides where guide_id <> %s order by guide_id",
        (limits.NONE_GUIDE,))]


GUIDE_LIMIT_COLUMNS = (
    Column("guide_id", "지침ID", True, "지침 시트나 이미 있는 지침"),
    Column("kind_code", "종류코드", True, "한도 종류 시트나 이미 있는 종류"),
    Column("value", "한도", True, "비율은 %, 금액은 원, 주의 종목은 on. 한도를 없애려면 '없음'"),
    Column("effective_from", "적용시작일", False, "비우면 오늘"),
    Column("reason", "사유", False, f"비우면 '{DEFAULT_REASON}'"),
)


def _plan_guide_limit(conn, row: Row, today: dt.date) -> Plan:
    gid, code = row.get("guide_id").upper(), row.get("kind_code").upper()
    try:
        k = limits.kind(conn, code)
    except limits.LimitError as e:
        raise RowError(str(e), "종류코드") from None
    try:
        value = limits.parse_value(k.measure, row.get("value"), k.name)
    except limits.LimitError as e:
        raise RowError(str(e), "한도") from None
    last = conn.execute("select limit_value from guide_limits where guide_id = %s and limit_kind = %s"
                        " order by effective_from desc, id desc limit 1", (gid, code)).fetchone()
    current = limits._typed(k.measure, last[0]) if last else None
    if value == current:
        return Plan("SAME")
    eff = _date(row.get("effective_from"), "적용시작일", today)
    return Plan("NEW" if last is None else "CHANGE",
                {"value": [None if current is None else str(current), None if value is None else str(value)]},
                lambda: limits.set_limit(conn, gid, code, "on" if value is True else value, eff, _reason(row), today))


def _current_guide_limits(conn, today: dt.date) -> list[list]:
    out = []
    for gid, code, value, eff, reason in conn.execute(
            "select distinct on (g.guide_id, g.limit_kind) g.guide_id, g.limit_kind, g.limit_value, g.effective_from,"
            " g.reason from guide_limits g order by g.guide_id, g.limit_kind, g.effective_from desc, g.id desc"):
        k = limits.kind(conn, code)
        v = limits._typed(k.measure, value)
        out.append([gid, code, "없음" if v is None else ("on" if v is True else str(v)), eff.isoformat(), reason])
    return out


ACCOUNT_GUIDE_COLUMNS = (
    Column("account_id", "계좌ID", True, "위탁계좌 시트나 이미 있는 계좌"),
    Column("guide_id", "지침ID", True, "지침 없음은 G00 또는 '없음'"),
    Column("effective_from", "적용시작일", False, "비우면 오늘"),
    Column("reason", "사유", False, f"비우면 '{DEFAULT_REASON}'"),
)


def _plan_account_guide(conn, row: Row, today: dt.date) -> Plan:
    aid, gid = row.get("account_id"), row.get("guide_id")
    gid = limits.NONE_GUIDE if gid.strip().lower() in limits.NONE_WORDS else gid.upper()
    last = conn.execute("select guide_id from account_guides where account_id = %s"
                        " order by effective_from desc, id desc limit 1", (aid,)).fetchone()
    if last and last[0] == gid:
        return Plan("SAME")
    eff = _date(row.get("effective_from"), "적용시작일", today)
    return Plan("NEW" if last is None else "CHANGE", {"guide_id": [last[0] if last else None, gid]},
                lambda: limits.assign(conn, aid, gid, eff, _reason(row), today))


def _current_account_guides(conn, today: dt.date) -> list[list]:
    return [[a, g, f.isoformat(), r] for a, g, f, r in conn.execute(
        "select distinct on (account_id) account_id, guide_id, effective_from, reason from account_guides"
        " order by account_id, effective_from desc, id desc")]


# ---------- 법인 계정과목표·매핑 (R-109, v2.19) ----------

def _mapping_error(fn):
    try:
        return fn()
    except company_chart.MappingError as e:
        raise RowError(str(e)) from None


COMPANY_ACCOUNT_COLUMNS = (
    Column("company_id", "법인ID", True, "법인 시트나 이미 등록된 법인"),
    Column("code", "계정코드", True, "법인 ERP의 계정코드. 영문·숫자·-·. 20자 이내"),
    Column("name", "계정명", True, "1~60자. 바뀌면 이력에 새 행"),
    Column("normal_side", "정상잔액", True, "차변·대변"),
    Column("in_use", "사용", False, "Y·N (새 계정은 비우면 Y). N이면 그날부터 새 매핑이 가리킬 수 없어요"),
    Column("effective_from", "적용시작일", False, "비우면 오늘"),
    Column("reason", "사유", False, f"비우면 '{DEFAULT_REASON}'"),
)


def _side(text: str, column: str) -> str:
    try:
        return company_chart.side_of(text)
    except company_chart.MappingError as e:
        raise RowError(str(e), column) from None


def _plan_company_account(conn, row: Row, today: dt.date) -> Plan:
    cid, code, name = row.get("company_id"), row.get("code"), " ".join(row.get("name").split())
    side = _side(row.get("normal_side"), "정상잔액")
    in_use = _flag(row.get("in_use"), "사용")
    eff = _date(row.get("effective_from"), "적용시작일", today)
    last = conn.execute("select name, normal_side, in_use from company_accounts where company_id = %s and code = %s"
                        " order by effective_from desc, id desc limit 1", (cid, code)).fetchone()
    want = {"name": name, "normal_side": side, "in_use": True if in_use is None and last is None else in_use}
    if last is None:
        changes = {k: v for k, v in want.items() if v is not None}
    else:
        have = dict(zip(("name", "normal_side", "in_use"), last))
        changes = {k: [have[k], v] for k, v in want.items() if v is not None and have[k] != v}
        if not changes:
            return Plan("SAME")
    final = {k: (want[k] if want[k] is not None else (have[k] if last else True)) for k in want}
    return Plan("NEW" if last is None else "CHANGE", changes, lambda: _mapping_error(lambda: company_chart.add_account(
        conn, cid, code, final["name"], final["normal_side"], final["in_use"], eff, _reason(row))))


def _current_company_accounts(conn, today: dt.date) -> list[list]:
    return [[c, code, n, company_chart.SIDES[s], _yn(u), f.isoformat(), r or ""] for c, code, n, s, u, f, r in conn.execute(
        "select distinct on (company_id, code) company_id, code, name, normal_side, in_use, effective_from, reason"
        " from company_accounts order by company_id, code, effective_from desc, id desc")]


ACCOUNT_MAP_COLUMNS = (
    Column("company_id", "법인ID", True, "법인 시트나 이미 등록된 법인"),
    Column("ministp_account", "MiniSTP계정", True, "MiniSTP 계정과목 코드 (1010·1100 등, STP-4500)"),
    Column("company_account", "법인계정", True, "그 법인의 법인계정에 있고 사용 중인 코드. 여러 MiniSTP 계정을 한 법인 계정으로 모아도 돼요"),
    Column("effective_from", "적용시작일", False, "비우면 오늘"),
    Column("reason", "사유", False, f"비우면 '{DEFAULT_REASON}'"),
)


def _warning(conn, cid: str, ministp: str, code: str | None, eff: dt.date) -> str | None:
    acc = company_chart.Resolver(conn, cid).account(code, eff) if code else None
    try:
        return company_chart.side_warning(conn, ministp, acc) if acc else None
    except company_chart.MappingError:
        return None


def _plan_account_map(conn, row: Row, today: dt.date) -> Plan:
    cid, m, c = row.get("company_id"), row.get("ministp_account"), row.get("company_account")
    eff = _date(row.get("effective_from"), "적용시작일", today)
    last = conn.execute("select company_account from company_account_maps where company_id = %s and ministp_account = %s"
                        " order by effective_from desc, id desc limit 1", (cid, m)).fetchone()
    if last and last[0] == c:
        return Plan("SAME")
    return Plan("NEW" if last is None else "CHANGE", {"company_account": [last[0], c] if last else c},
                lambda: _mapping_error(lambda: company_chart.set_account_map(conn, cid, m, c, eff, _reason(row))),
                _warning(conn, cid, m, c, eff))


def _current_account_maps(conn, today: dt.date) -> list[list]:
    return [[c, m, a, f.isoformat(), r or ""] for c, m, a, f, r in conn.execute(
        "select distinct on (company_id, ministp_account) company_id, ministp_account, company_account, effective_from,"
        " reason from company_account_maps order by company_id, ministp_account, effective_from desc, id desc")]


TEMPLATE_MAP_COLUMNS = (
    Column("company_id", "법인ID", True, "법인 시트나 이미 등록된 법인"),
    Column("template_code", "모형코드", True, "JT-1001처럼 네 자리 (STP-4500에 보이는 코드, 옛 두 자리 코드는 새 코드로 읽어요). 평가 환입·조정 취소는 원 전표를 따라 받지 않아요"),
    Column("side", "차대", True, "차변·대변, 그 모형에 있는 줄"),
    Column("ministp_account", "MiniSTP계정", True, "그 모형에 있는 줄의 계정"),
    Column("asset_type", "자산유형", False, "STOCK·ETF, 비우면 모두"),
    Column("company_account", "법인계정", True, "그 법인의 사용 중인 법인 계정. '없음'이면 이 예외를 꺼요"),
    Column("memo", "적요", False, "비우면 MiniSTP 적요(전표 유형·종목)"),
    Column("effective_from", "적용시작일", False, "비우면 오늘"),
    Column("reason", "사유", False, f"비우면 '{DEFAULT_REASON}'"),
)


def _template_key(r: Row) -> str:
    side = SIDE_KEYS.get(r.get("side").strip().upper(), r.get("side"))
    return (f"{r.get('company_id')}:{_template_code(r.get('template_code'))[0]}:{side}:{r.get('ministp_account')}"
            f":{r.get('asset_type').upper() or '*'}")


SIDE_KEYS = {**{k.upper(): v for k, v in company_chart.SIDE_WORDS.items()}}


def _template_code(raw: str) -> tuple[str, str | None]:
    """모형코드와 옛 코드였으면 그 경고 (12/12 다시 채번: JT-04 → JT-2102)."""
    from .journal_templates import OLD_CODES
    code = (raw or "").strip().upper()
    if code in OLD_CODES:
        return OLD_CODES[code], f"옛 모형코드 {code}를 새 코드 {OLD_CODES[code]}로 읽었어요(12/12 다시 채번). 파일도 바꿔 주세요."
    return code, None


def _plan_template_map(conn, row: Row, today: dt.date) -> Plan:
    (t, renamed), cid, m = _template_code(row.get("template_code")), row.get("company_id"), row.get("ministp_account")
    side = _side(row.get("side"), "차대")
    asset = row.get("asset_type").upper() or None
    raw = row.get("company_account")
    c = None if raw.strip().lower() in limits.NONE_WORDS else raw
    memo = row.get("memo") or None
    eff = _date(row.get("effective_from"), "적용시작일", today)
    try:
        company_chart.template_line(t, side, m)
    except company_chart.MappingError as e:
        raise RowError(str(e), "모형코드") from None
    last = conn.execute(
        "select company_account, memo from company_template_maps where company_id = %s and template_code = %s"
        " and side = %s and ministp_account = %s and coalesce(asset_type, '') = %s"
        " order by effective_from desc, id desc limit 1", (cid, t, side, m, asset or "")).fetchone()
    if (last and (last[0], last[1]) == (c, memo)) or (c is None and (last is None or last[0] is None)):
        return Plan("SAME")
    changes = {"company_account": [last[0], c] if last else c}
    if memo is not None or (last and last[1]):
        changes["memo"] = [last[1], memo] if last else memo
    return Plan("NEW" if last is None else "CHANGE", changes, lambda: _mapping_error(
        lambda: company_chart.set_template_map(conn, cid, t, side, m, asset, c, memo, eff, _reason(row))),
        " ".join(w for w in (renamed, _warning(conn, cid, m, c, eff)) if w) or None)


def _current_template_maps(conn, today: dt.date) -> list[list]:
    return [[c, t, company_chart.SIDES[s], m, a or "", ca or "없음", memo or "", f.isoformat(), r or ""]
            for c, t, s, m, a, ca, memo, f, r in conn.execute(
                "select distinct on (company_id, template_code, side, ministp_account, coalesce(asset_type, ''))"
                " company_id, template_code, side, ministp_account, asset_type, company_account, memo, effective_from,"
                " reason from company_template_maps order by company_id, template_code, side, ministp_account,"
                " coalesce(asset_type, ''), effective_from desc, id desc")]


ERP_SETTING_COLUMNS = (
    Column("company_id", "법인ID", True, "법인 시트나 이미 등록된 법인. 회사코드는 법인 시트의 ERP회사코드예요"),
    Column("document_type", "전표유형", True, "예: SA(일반전표)"),
    Column("currency", "통화", False, "비우면 KRW"),
    Column("effective_from", "적용시작일", False, "비우면 오늘"),
    Column("reason", "사유", False, f"비우면 '{DEFAULT_REASON}'"),
)


def _plan_erp_setting(conn, row: Row, today: dt.date) -> Plan:
    cid, doc, cur = row.get("company_id"), row.get("document_type"), (row.get("currency") or "KRW").upper()
    eff = _date(row.get("effective_from"), "적용시작일", today)
    last = conn.execute("select document_type, currency from company_erp_settings where company_id = %s"
                        " order by effective_from desc, id desc limit 1", (cid,)).fetchone()
    if last and tuple(last) == (doc, cur):
        return Plan("SAME")
    changes = ({"document_type": doc, "currency": cur} if last is None else
               {k: [b, a] for k, b, a in zip(("document_type", "currency"), last, (doc, cur)) if b != a})
    return Plan("NEW" if last is None else "CHANGE", changes, lambda: _mapping_error(
        lambda: company_chart.set_erp_setting(conn, cid, doc, cur, eff, _reason(row))))


def _current_erp_settings(conn, today: dt.date) -> list[list]:
    return [[c, d, cur, f.isoformat(), r or ""] for c, d, cur, f, r in conn.execute(
        "select distinct on (company_id) company_id, document_type, currency, effective_from, reason"
        " from company_erp_settings order by company_id, effective_from desc, id desc")]


MAPPING_KINDS = ("COMPANY_ACCOUNT", "ACCOUNT_MAP", "TEMPLATE_MAP")


def _mapping_conflicts(conn, sheets: list[Sheet], today: dt.date) -> list[tuple[Sheet, str]]:
    """After every row went in: co-fitting templates whose shared lines now go to different company accounts
    (R-109). Checked once at the end, so the two lines of a pair can come in any order in the file."""
    touched: dict[str, set[dt.date]] = {}
    for s in sheets:
        if s.kind.code in MAPPING_KINDS and not s.problems:
            for row in s.rows:
                try:
                    eff = _date(row.get("effective_from"), "적용시작일", today)
                except RowError:
                    continue
                touched.setdefault(row.get("company_id"), {today}).add(eff)
    if not touched:
        return []
    target = next((s for code in ("TEMPLATE_MAP", "ACCOUNT_MAP", "COMPANY_ACCOUNT") for s in sheets
                   if s.kind.code == code), sheets[0])
    out = []
    for cid, days in sorted(touched.items()):
        if conn.execute("select 1 from companies where company_id = %s", (cid,)).fetchone() is None:
            continue
        r = company_chart.Resolver(conn, cid)
        seen = set()
        for day in sorted(days):
            for msg in r.conflicts(day):
                if msg not in seen:
                    seen.add(msg)
                    out.append((target, f"법인 {cid} {day} 기준: {msg}"))
    return out


# ---------- 기초 잔고 (R-110, v2.20) ----------

OPENING_COLUMNS = (
    Column("account_id", "계좌ID", True, "위탁계좌 시트나 이미 있는 계좌 (상태 OPEN, 원장이 아직 비어 있어야 해요)"),
    Column("as_of", "기준일", True, "원장 첫날. 영업일, 개설일 이후, 오늘 이전. 계좌의 모든 행이 같은 날"),
    Column("symbol", "종목코드", False, "비우면 예수금 행 (계좌마다 하나)"),
    Column("qty", "수량", False, "종목 행은 1 이상"),
    Column("amount", "장부금액", True, "예수금 행은 예수금, 종목 행은 법인 장부가(취득원가), 원"),
    Column("broker_cost", "증권사매입금액", False, "종목 행만. 법인 장부가와 다르면 적어 두세요: 일 대사가 그 차이를 빼고 증권사와 맞춰 봐요"),
)
CASH_KEY = "예수금"
# One run (check or apply): the calendar and fees to load books with, and the accounts opened in it so far.
_RUN: contextvars.ContextVar[dict] = contextvars.ContextVar("upload_run")


def _run_state() -> dict:
    return _RUN.get()


def _opening_key(r: Row) -> str:
    return f"{r.get('account_id')}:{r.get('symbol') or CASH_KEY}"


def _stored_opening(conn, aid: str, symbol: str | None):
    """What an earlier upload put in for this row: (금액, 수량, 증권사 매입금액), or None."""
    from .store.postgres import from_payload
    row = conn.execute("select opening_date, first_seq, last_seq from account_openings where account_id = %s",
                       (aid,)).fetchone()
    if row is None:
        return None
    for t, p in conn.execute("select event_type, payload from ledger_events where account_id = %s"
                             " and seq between %s and %s order by seq", (aid, row[1], row[2])):
        ev = from_payload(t, p)
        if symbol is None and t == "DepositEvent":
            return row[0], (ev.amount, None, None)
        if symbol is not None and t == "OpeningPositionEvent" and ev.symbol == symbol:
            return row[0], (ev.book_cost, ev.qty, ev.broker_cost)
    return row[0], None


def _plan_opening(conn, row: Row, today: dt.date) -> Plan:
    from . import ops
    state = _run_state()
    aid, symbol = row.get("account_id"), row.get("symbol").upper() or None
    as_of = _date(row.get("as_of"), "기준일")
    amount = _int(row.get("amount"), "장부금액")
    qty = _int(row.get("qty"), "수량")
    broker = _int(row.get("broker_cost"), "증권사매입금액")
    if amount is None or amount <= 0:
        raise RowError("장부금액은 1원 이상이에요. 예수금이 없으면 예수금 행을 빼 주세요.", "장부금액")
    if symbol is None and (qty is not None or broker is not None):
        raise RowError("예수금 행에는 수량·증권사매입금액을 넣지 않아요.", "수량")
    if symbol is not None and (qty is None or qty <= 0):
        raise RowError("종목 행의 수량은 1 이상이에요.", "수량")
    if broker is not None and broker <= 0:
        raise RowError("증권사 매입금액은 1원 이상이에요.", "증권사매입금액")
    want = (amount, qty, None if broker == amount else broker)
    stored = _stored_opening(conn, aid, symbol)
    if stored is not None:
        day, have = stored
        if have == want and day == as_of:
            return Plan("SAME")
        raise RowError(f"계좌 {aid}는 {day} 기준 기초 잔고를 이미 올렸어요. 기초 잔고는 계좌마다 한 번이에요"
                       "(바꾸려면 원장을 시작하기 전 DB로 되돌리거나 새 계좌로).", "계좌ID")
    try:
        acct = accounts.get_account(conn, aid)
    except OpsError as e:
        raise RowError(str(e), "계좌ID") from None
    if acct.status != "OPEN":
        raise RowError(f"계좌 {aid}가 정상(OPEN) 상태가 아니에요 ({acct.status}).", "계좌ID")
    opened = state["opened"].get(aid)
    if opened is not None and opened["date"] != as_of:
        raise RowError(f"계좌 {aid}의 기준일은 모든 행이 같아야 해요 ({opened['date']}).", "기준일")
    if as_of > today or as_of < acct.opened_on:
        raise RowError(f"기준일은 계좌 개설일({acct.opened_on})부터 오늘까지예요: {as_of}", "기준일")
    if not state["calendar"].is_business_day(as_of):
        raise RowError(f"기준일 {as_of}는 영업일이 아니에요.", "기준일")
    books = ops.load_books(conn, state["calendar"], state["fees"], aid)
    if opened is None and ops.is_opened(books):
        raise RowError(f"계좌 {aid}의 원장은 이미 시작됐어요(open이나 거래). 기초 잔고는 빈 원장에만 올려요.", "계좌ID")
    if symbol is not None and symbol not in books.instruments:
        raise RowError(f"등록되지 않은 종목이에요: {symbol}. 종목을 먼저 등록해 주세요(master load).", "종목코드")
    changes = {"as_of": as_of.isoformat(), "amount": amount}
    if symbol is not None:
        changes["qty"] = qty
        if want[2] is not None:
            changes["broker_cost"] = broker

    def apply():
        try:
            if symbol is None:
                books.ledger.deposit(as_of, amount)
            else:
                books.ledger.open_position(as_of, symbol, qty, amount, broker)
        except ValueError as e:
            raise RowError(f"원장이 받지 않았어요: {e}") from None
        o = state["opened"].setdefault(aid, {"date": as_of, "cash": 0, "positions": 0})
        o["cash" if symbol is None else "positions"] += amount if symbol is None else 1
    warning = None
    if want[2] is not None:
        warning = f"법인 장부가가 증권사 매입금액과 {amount - broker:+,}원 달라요. 일 대사는 이 차이를 빼고 맞춰 봐요."
    return Plan("NEW", changes, apply, warning)


def _current_openings(conn, today: dt.date) -> list[list]:
    from .store.postgres import from_payload
    out = []
    for aid, day, first, last in conn.execute(
            "select account_id, opening_date, first_seq, last_seq from account_openings order by account_id"):
        for t, p in conn.execute("select event_type, payload from ledger_events where account_id = %s"
                                 " and seq between %s and %s order by seq", (aid, first, last)):
            ev = from_payload(t, p)
            if t == "DepositEvent":
                out.append([aid, day.isoformat(), "", "", ev.amount, ""])
            elif t == "OpeningPositionEvent":
                out.append([aid, day.isoformat(), ev.symbol, ev.qty, ev.book_cost, ev.broker_cost or ""])
    return out


def _record_openings(conn) -> None:
    """After every row went in: one `account_openings` row per account opened in this run (its event range)."""
    for aid, o in sorted(_run_state()["opened"].items()):
        first, last = conn.execute("select min(seq), max(seq) from ledger_events where account_id = %s",
                                   (aid,)).fetchone()
        conn.execute("insert into account_openings (account_id, opening_date, cash, positions, first_seq, last_seq,"
                     " created_by) values (%s, %s, %s, %s, %s, %s, %s)",
                     (aid, o["date"], o["cash"], o["positions"], first, last, audit.origin()[1]))
        audit.record(conn, "OPEN", account_id=aid, target=o["date"].isoformat(),
                     detail={"cash": o["cash"], "positions": o["positions"], "source": "UPLOAD"})


# ---------- 계좌별 수수료율 (R-111, v2.21) ----------

FEE_RATE_COLUMNS = (
    Column("account_id", "계좌ID", True, "위탁계좌 시트나 이미 있는 계좌"),
    Column("effective_from", "적용시작일", True, "체결일 기준. 그 계좌의 마지막 체결일보다 뒤. 같은 날을 다시 올리면 새 값이 대신해요"),
    Column("rate", "수수료율(%)", True, "퍼센트, 소수 넷째 자리까지 (예: 0.015). 0 이상 1 미만"),
    Column("unit", "절사단위", False, "1·10·100원 중 하나, 비우면 1원"),
    Column("reason", "사유", False, f"비우면 '{DEFAULT_REASON}'"),
)


def _plan_fee_rate(conn, row: Row, today: dt.date) -> Plan:
    from . import fee_rates
    aid = row.get("account_id")
    eff = _date(row.get("effective_from"), "적용시작일")
    try:
        rate = fee_rates.parse_percent(row.get("rate"))
    except fee_rates.FeeRateError as e:
        raise RowError(str(e), "수수료율(%)") from None
    try:
        unit = fee_rates.parse_unit(row.get("unit"))
    except fee_rates.FeeRateError as e:
        raise RowError(str(e), "절사단위") from None
    if conn.execute("select 1 from trading_accounts where account_id = %s", (aid,)).fetchone() is None:
        raise RowError(f"등록되지 않은 계좌예요: {aid}. 위탁계좌 시트에 넣거나 account list로 확인해 주세요.", "계좌ID")
    have = next((r for r in fee_rates.history(conn, aid) if r.effective_from == eff), None)
    if have is not None and have.rate == rate and have.unit == unit:
        return Plan("SAME")
    try:
        fee_rates.check(conn, aid, eff)
    except fee_rates.FeeRateError as e:
        raise RowError(str(e), "적용시작일") from None
    pct = f"{(rate * 100).normalize():f}"
    changes = {"rate": [None if have is None else f"{have.percent:f}", pct],
               "unit": [None if have is None else have.unit, unit], "effective_from": eff.isoformat()}
    warning = None
    if eff < today:
        warning = f"적용시작일 {eff}가 오늘보다 앞서요. 그날 뒤 체결이 없으니 받지만, 증권사 실제 수수료와 맞는지 봐 주세요."
    return Plan("NEW" if have is None else "CHANGE", changes,
                lambda: fee_rates.set_rate(conn, aid, eff, rate, unit, _reason(row), today), warning)


def _current_fee_rates(conn, today: dt.date) -> list[list]:
    from . import fee_rates
    out = []
    for (aid,) in conn.execute("select distinct account_id from account_fee_rates order by account_id").fetchall():
        for r in fee_rates.history(conn, aid):
            out.append([aid, r.effective_from.isoformat(), f"{r.percent:f}", r.unit, r.reason])
    return out


# ---------- 공통코드명 (R-112, v2.22) ----------

COMMON_CODE_COLUMNS = (
    Column("group_id", "그룹ID", True, "이미 있는 코드 그룹 (code list로 확인)"),
    Column("code", "코드", True, "프로그램이 정한 그룹은 이미 있는 코드만. 운영자 그룹은 없으면 새로 더해요"),
    Column("name", "코드명", True, "화면·명령에 보이는 이름. 같은 그룹 안에서 겹치지 않게"),
    Column("description", "설명", False, "비우면 그대로"),
    Column("in_use", "사용", False, "Y/N, 운영자 그룹만. 비우면 그대로"),
)


def _plan_common_code(conn, row: Row, today: dt.date) -> Plan:
    gid, code, name = row.get("group_id").upper(), row.get("code"), row.get("name").strip()
    desc = row.get("description").strip() or None
    use = _flag(row.get("in_use"), "사용")
    g = conn.execute("select fixed from code_groups where group_id = %s", (gid,)).fetchone()
    if g is None:
        raise RowError(f"없는 코드 그룹이에요: {gid}. 그룹은 code group-add로 먼저 만들어 주세요.", "그룹ID")
    fixed = g[0]
    have = conn.execute("select name, description, in_use from common_codes where group_id = %s and code = %s",
                        (gid, code)).fetchone()
    if have is None:
        if fixed:
            raise RowError(f"{gid}는 프로그램이 정한 그룹이라 코드를 더할 수 없어요: {code}. 이름만 바꿔요.", "코드")
        changes = {"name": [None, name], "description": [None, desc]}
        if use is False:
            changes["in_use"] = [None, "N"]

        def add():
            codes.add_code(conn, gid, code, name, desc or "")
            if use is False:
                codes.set_in_use(conn, gid, code, False)
        return Plan("NEW", changes, add)
    old_name, old_desc, old_use = have
    if use is not None and use != old_use and fixed:
        raise RowError(f"{gid}는 프로그램이 정한 그룹이라 사용 여부를 바꿀 수 없어요.", "사용")
    changes = {}
    if name != old_name:
        changes["name"] = [old_name, name]
    if desc is not None and desc != old_desc:
        changes["description"] = [old_desc, desc]
    if use is not None and use != old_use:
        changes["in_use"] = [_yn(old_use), _yn(use)]
    if not changes:
        return Plan("SAME")

    def apply():
        if "name" in changes or "description" in changes:
            codes.rename(conn, gid, code, name, desc if "description" in changes else None)
        if "in_use" in changes:
            codes.set_in_use(conn, gid, code, use)
    return Plan("CHANGE", changes, apply)


def _current_common_codes(conn, today: dt.date) -> list[list]:
    return [[g, c, n, d or "", _yn(u)] for g, c, n, d, u in conn.execute(
        "select group_id, code, name, description, in_use from common_codes order by group_id, sort_order, code")]


def _code_name_clashes(conn, sheets: list[Sheet]) -> list[tuple[Sheet, str]]:
    """After every row went in: two codes of one group with the same name cannot be told apart on a screen."""
    sheet = next((s for s in sheets if s.kind.code == "COMMON_CODE" and not s.problems), None)
    if sheet is None:
        return []
    groups = sorted({r.get("group_id").upper() for r in sheet.rows if r.get("group_id")})
    return [(sheet, f"{g}에 코드명 '{n}'이 겹쳐요: {', '.join(cs)}. 화면에서 구분되도록 이름을 달리 주세요.")
            for g, n, cs in conn.execute(
                "select group_id, name, array_agg(code order by code) from common_codes where group_id = any(%s)"
                " group by group_id, name having count(*) > 1 order by group_id, name", (groups,))]


# ---------- 종류 목록 (적용 순서) ----------

KINDS: dict[str, Kind] = {k.code: k for k in (
    Kind("COMPANY", "company", "법인", "법인·법인 정보·ERP 회사코드", COMPANY_COLUMNS, _plan_company,
         lambda r: r.get("company_id"), _current_companies),
    Kind("COMPANY_ACCOUNT", "company-account", "법인계정", "법인 ERP의 계정과목표", COMPANY_ACCOUNT_COLUMNS,
         _plan_company_account, lambda r: f"{r.get('company_id')}:{r.get('code')}", _current_company_accounts),
    Kind("ACCOUNT_MAP", "account-map", "계정매핑", "MiniSTP 계정 → 법인 계정 (기본 매핑)", ACCOUNT_MAP_COLUMNS,
         _plan_account_map, lambda r: f"{r.get('company_id')}:{r.get('ministp_account')}", _current_account_maps),
    Kind("TEMPLATE_MAP", "template-map", "모형매핑", "분개 모형 줄 → 법인 계정 (계정 매핑을 줄 단위로 덮어씀)",
         TEMPLATE_MAP_COLUMNS, _plan_template_map, _template_key, _current_template_maps),
    Kind("ERP_SETTING", "erp-setting", "ERP설정", "ERP 전표유형·통화", ERP_SETTING_COLUMNS, _plan_erp_setting,
         lambda r: r.get("company_id"), _current_erp_settings),
    Kind("ACCOUNT", "account", "위탁계좌", "위탁계좌와 상태", ACCOUNT_COLUMNS, _plan_account,
         lambda r: r.get("account_id"), _current_accounts),
    Kind("USER", "user", "사용자", "결재 사용자", USER_COLUMNS, _plan_user, lambda r: r.get("user_id"), _current_users),
    # 권한 관리를 먼저: 권한 관리자가 없는 DB에서는 그 권한부터 있어야 다른 권한을 줄 수 있어요.
    Kind("RIGHT", "right", "결재권한", "결재 권한(주문 작성·승인 한도·권한 관리)", RIGHT_COLUMNS, _plan_right,
         lambda r: f"{r.get('user_id')}:{r.get('right_code').upper()}:{r.get('account_id') or '*'}", _current_rights,
         order=lambda r: (r.get("right_code").upper() != "RIGHTS_ADMIN",)),
    Kind("LIMIT_KIND", "limit-kind", "한도종류", "투자 지침 한도 종류", LIMIT_KIND_COLUMNS, _plan_limit_kind,
         lambda r: r.get("kind_code").upper(), _current_limit_kinds),
    Kind("GUIDE", "guide", "투자지침", "투자 지침", GUIDE_COLUMNS, _plan_guide, lambda r: r.get("guide_id").upper(),
         _current_guides),
    Kind("GUIDE_LIMIT", "guide-limit", "지침한도", "지침별 한도", GUIDE_LIMIT_COLUMNS, _plan_guide_limit,
         lambda r: f"{r.get('guide_id').upper()}:{r.get('kind_code').upper()}", _current_guide_limits),
    Kind("ACCOUNT_GUIDE", "account-guide", "계좌지침", "계좌별 투자 지침 매핑", ACCOUNT_GUIDE_COLUMNS,
         _plan_account_guide, lambda r: r.get("account_id"), _current_account_guides),
    Kind("FEE_RATE", "fee-rate", "계좌수수료", "계좌별 위탁수수료율·절사 단위 (적용시작일 이력)", FEE_RATE_COLUMNS,
         _plan_fee_rate, lambda r: f"{r.get('account_id')}:{r.get('effective_from')}", _current_fee_rates),
    Kind("OPENING", "opening", "기초잔고", "법인 장부가로 계좌의 원장 첫날 (예수금·종목별 보유)", OPENING_COLUMNS,
         _plan_opening, _opening_key, _current_openings),
    Kind("COMMON_CODE", "common-code", "공통코드", "공통코드명·설명 (운영자 그룹은 코드 추가·사용 여부도)",
         COMMON_CODE_COLUMNS, _plan_common_code, lambda r: f"{r.get('group_id').upper()}.{r.get('code')}",
         _current_common_codes),
)}
GUIDE_SHEET = "안내"


def kind_by_name(name: str) -> Kind:
    n = name.strip()
    for k in KINDS.values():
        if n in (k.code, k.key, k.sheet):
            return k
    raise UploadError(f"모르는 업로드 종류예요: {name}. "
                      + ", ".join(f"{k.key}({k.sheet})" for k in KINDS.values()) + " 가운데 하나예요.")


# ---------- 파일 읽기 ----------

@dataclass
class Sheet:
    kind: Kind
    name: str
    rows: list[Row]
    problems: list[str] = field(default_factory=list)    # the sheet as a whole (unknown columns, missing ones)


def _cell(v) -> str:
    if v is None:
        return ""
    if isinstance(v, dt.datetime):
        return v.date().isoformat()
    if isinstance(v, dt.date):
        return v.isoformat()
    if isinstance(v, bool):
        return "Y" if v else "N"
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return " ".join(str(v).split())


def _sheet(kind: Kind, name: str, table: list[list], first_row: int = 1) -> Sheet:
    """A sheet from its rows of cells: the first non-empty row is the header."""
    rows = [[_cell(c) for c in r] for r in table]
    start = next((i for i, r in enumerate(rows) if any(r)), None)
    sheet = Sheet(kind, name, [])
    if start is None:
        return sheet
    header = rows[start]
    cols: list[Column | None] = []
    for h in header:
        col = kind.column(h) if h else None
        if h and col is None:
            sheet.problems.append(f"양식에 없는 열이에요: '{h}' (계좌번호·인증키 같은 값은 올리지 않아요)")
        cols.append(col)
    have = {c.key for c in cols if c}
    for c in kind.columns:
        if c.required and c.key not in have:
            sheet.problems.append(f"필수 열이 없어요: {c.header}")
    for i, r in enumerate(rows[start + 1:], start + 1 + first_row):
        if not any(r):
            continue
        sheet.rows.append(Row(i, {c.key: (r[j] if j < len(r) else "") for j, c in enumerate(cols) if c}))
    return sheet


def _guess_kind(header: list[str]) -> Kind | None:
    names = {h.strip().rstrip("*").strip() for h in header if h.strip()}
    fits = [k for k in KINDS.values()
            if all(k.column(h) for h in names) and all(c.label in names or c.key in names
                                                         for c in k.columns if c.required)]
    return fits[0] if len(fits) == 1 else None


def read_file(path: str | pathlib.Path, kind: str | None = None) -> tuple[list[Sheet], bytes]:
    """The sheets of an .xlsx (one sheet per kind, by sheet name) or a .csv (one kind, given or guessed from the
    header), in the order they are applied. Also the file's bytes, for its hash."""
    p = pathlib.Path(path)
    if not p.exists():
        raise UploadError(f"파일이 없어요: {p}")
    data = p.read_bytes()
    only = kind_by_name(kind) if kind else None
    if p.suffix.lower() in (".xlsx", ".xlsm"):
        try:
            import openpyxl
        except ImportError:
            raise UploadError("엑셀 파일을 읽으려면 openpyxl이 필요해요 (pip install openpyxl). CSV로 저장해 올려도 돼요.") from None
        try:
            wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        except Exception as e:  # noqa: BLE001 - any unreadable workbook is the user's file problem
            raise UploadError(f"엑셀 파일을 읽지 못했어요: {e}") from None
        sheets = []
        for ws in wb.worksheets:
            if ws.title.strip().startswith(GUIDE_SHEET):
                continue
            k = only if only and len(wb.worksheets) == 1 else None
            if k is None:
                try:
                    k = kind_by_name(ws.title)
                except UploadError:
                    raise UploadError(f"시트 이름 '{ws.title}'을 모르겠어요. 시트 이름은 "
                                      + ", ".join(x.sheet for x in KINDS.values()) + f" 가운데 하나이거나 '{GUIDE_SHEET}'예요.") from None
            if only and k is not only:
                continue
            sheets.append(_sheet(k, ws.title, [list(r) for r in ws.iter_rows(values_only=True)]))
        wb.close()
    elif p.suffix.lower() in (".csv", ".txt"):
        for enc in ("utf-8-sig", "cp949"):
            try:
                text = data.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        else:
            raise UploadError("CSV 글자 인코딩을 모르겠어요. UTF-8이나 CP949(엑셀 기본)로 저장해 주세요.")
        table = list(csv.reader(io.StringIO(text)))
        header = next((r for r in table if any(c.strip() for c in r)), [])
        k = only or _guess_kind(header)
        if k is None:
            raise UploadError("CSV 머리글로 종류를 정하지 못했어요. --kind로 알려 주세요 ("
                              + ", ".join(x.key for x in KINDS.values()) + ").")
        sheets = [_sheet(k, p.name, table)]
    else:
        raise UploadError(f"엑셀(.xlsx)이나 CSV(.csv) 파일을 올려 주세요: {p.name}")
    order = list(KINDS)
    sheets.sort(key=lambda s: order.index(s.kind.code))
    if not any(s.rows for s in sheets) and not any(s.problems for s in sheets):
        raise UploadError("올릴 행이 없어요.")
    return sheets, data


# ---------- 검증·미리보기·적용 ----------

@dataclass
class Result:
    kind: str
    sheet: str
    sheet_row: int
    key: str
    action: str
    changes: dict
    message: str = ""
    column: str | None = None
    warning: str | None = None


@dataclass
class Outcome:
    file_name: str
    sha256: str
    results: list[Result]
    applied: bool = False
    batch_id: int | None = None

    def count(self, action: str) -> int:
        return sum(1 for r in self.results if r.action == action)

    @property
    def errors(self) -> list[Result]:
        return [r for r in self.results if r.action == "ERROR"]

    @property
    def kinds(self) -> list[str]:
        return list(dict.fromkeys(r.kind for r in self.results))


class _Preview(Exception):
    pass


def _require_admin(conn, today: dt.date) -> None:
    """결재 사용자가 있는 DB에서는 모든 계좌의 권한 관리자(RIGHTS_ADMIN)만 올려요. 법인·계좌 등록처럼 명령에는
    권한 검사가 없는 것도 파일로는 한꺼번에 들어가기 때문이에요. 사용자가 없는 DB는 첫 업로드가 그 사람을 정해요."""
    if approval.has_users(conn):
        try:
            approval.require(conn, approval.actor(), "RIGHTS_ADMIN", None, today)
        except approval.ApprovalError as e:
            raise UploadError(f"일괄 업로드는 모든 계좌의 권한 관리자만 해요: {e}") from None


def _bootstrap(conn, sheets: list[Sheet]) -> list[tuple[Sheet, Row]]:
    """결재 사용자가 아직 없는 DB: 올리는 사람의 사용자 행과 그 사람의 (모든 계좌) 권한 관리 행을 먼저 넣어요.
    첫 사용자는 누구나 등록하고 그다음 자기에게 권한 관리를 주는 명령의 순서와 같아요. 그래야 같은 파일의 다른 사용자와
    권한을 그 사람이 넣을 수 있어요."""
    if approval.has_users(conn):
        return []
    me = approval.actor()
    first = []
    for s in sheets:
        if s.problems:
            continue
        for row in s.rows:
            if (s.kind.code == "USER" and row.get("user_id") == me) or (
                    s.kind.code == "RIGHT" and row.get("user_id") == me
                    and row.get("right_code").upper() == "RIGHTS_ADMIN" and not row.get("account_id")):
                first.append((s, row))
    return first if any(s.kind.code == "USER" for s, _ in first) else []


def _run(conn: psycopg.Connection, sheets: list[Sheet], today: dt.date, calendar=None, fees=None) -> list[Result]:
    """Plan and apply every row in order, each in its own savepoint, so a later row sees the earlier ones
    (an account on a company added a sheet before). The caller decides whether the whole thing stays.
    Results come back in sheet order whatever order the rows went in."""
    from .cli import krx_calendar
    from .fees import FeeSchedule
    token = _RUN.set({"calendar": calendar or krx_calendar(), "fees": fees or FeeSchedule.kis_paper(), "opened": {}})
    try:
        return _run_rows(conn, sheets, today)
    finally:
        _RUN.reset(token)


def _run_rows(conn: psycopg.Connection, sheets: list[Sheet], today: dt.date) -> list[Result]:
    out: list[tuple[int, int, Result]] = []
    tasks: list[tuple[int, Sheet, Row]] = []
    for si, s in enumerate(sheets):
        for msg in s.problems:
            out.append((si, -1, Result(s.kind.code, s.name, 0, "", "ERROR", {}, msg)))
        if not s.problems:
            tasks += [(si, s, row) for row in sorted(s.rows, key=s.kind.order)]
    first = _bootstrap(conn, sheets)
    if not first and not approval.has_users(conn):
        for si, s in enumerate(sheets):
            if s.kind.code in ("USER", "RIGHT") and s.rows and not s.problems:
                me = approval.actor()
                out.append((si, -1, Result(s.kind.code, s.name, 0, "", "ERROR", {},
                                           f"결재 사용자가 아직 없어요. 올리는 사람({me})의 사용자 행과 그 사람의 "
                                           "RIGHTS_ADMIN(계좌ID 빈칸) 행을 넣어 주세요. 그 둘을 먼저 넣어요.")))
                tasks = [t for t in tasks if t[0] != si]
    first_ids = {id(row) for _, row in first}
    tasks = [t for t in tasks if id(t[2]) in first_ids] + [t for t in tasks if id(t[2]) not in first_ids]
    seen: dict[tuple[str, str], int] = {}
    for seq, (si, s, row) in enumerate(tasks):
        key = s.kind.key_of(row)

        def put(action, changes=None, message="", column=None, warning=None):
            out.append((si, row.sheet_row, Result(s.kind.code, s.name, row.sheet_row, key, action, changes or {},
                                                  message, column, warning)))
        missing = [c.header for c in s.kind.columns if c.required and not row.get(c.key)]
        if missing:
            put("ERROR", message=f"필수 칸이 비었어요: {', '.join(missing)}")
            continue
        if (s.kind.code, key) in seen:
            put("ERROR", message=f"같은 키가 {seen[s.kind.code, key]}행에도 있어요: {key}")
            continue
        seen[s.kind.code, key] = row.sheet_row
        try:
            with conn.transaction():
                plan = s.kind.plan(conn, row, today)
                if plan.apply:
                    plan.apply()
            put(plan.action, plan.changes, warning=plan.warning)
        except RowError as e:
            put("ERROR", message=str(e), column=e.column)
        except (OpsError, psycopg.Error) as e:
            put("ERROR", message=(str(e).splitlines()[0] if str(e) else type(e).__name__))
    for s, msg in _mapping_conflicts(conn, sheets, today) + _code_name_clashes(conn, sheets):
        out.append((sheets.index(s), 10 ** 9, Result(s.kind.code, s.name, 0, "", "ERROR", {}, msg)))
    _record_openings(conn)
    return [r for _, _, r in sorted(out, key=lambda t: (t[0], t[1]))]


def check(conn: psycopg.Connection, path: str | pathlib.Path, today: dt.date, kind: str | None = None,
          calendar=None, fees=None) -> Outcome:
    """미리보기: 적용해 본 뒤 되돌려요. DB에도 이력에도 남지 않아요."""
    sheets, data = read_file(path, kind)
    _require_admin(conn, today)
    results: list[Result] = []
    try:
        with conn.transaction():
            results = _run(conn, sheets, today, calendar, fees)
            raise _Preview
    except _Preview:
        pass
    return Outcome(pathlib.Path(path).name, hashlib.sha256(data).hexdigest(), results)


def apply(conn: psycopg.Connection, path: str | pathlib.Path, today: dt.date, kind: str | None = None,
          calendar=None, fees=None) -> Outcome:
    """적용: 오류 행이 없을 때만 파일 전체를 넣고, 결과(거부도)를 이력에 남겨요. 거부되면 UploadError."""
    sheets, data = read_file(path, kind)
    _require_admin(conn, today)
    out = Outcome(pathlib.Path(path).name, hashlib.sha256(data).hexdigest(), [])
    try:
        with conn.transaction():
            conn.execute("select pg_advisory_xact_lock(hashtext('ministp.upload'))")
            out.results = _run(conn, sheets, today, calendar, fees)
            if out.errors:
                raise _Preview
            out.applied = True
            out.batch_id = _record(conn, out)
    except _Preview:
        out.batch_id = _record(conn, out)
        raise UploadError(f"오류 {len(out.errors)}행이 있어 아무것도 넣지 않았어요 (업로드 {out.batch_id}번, 거부). "
                          "upload check로 오류를 확인해 고친 뒤 다시 올려 주세요.") from None
    return out


def _record(conn, out: Outcome) -> int:
    by = audit.origin()[1]
    bid = conn.execute(
        "insert into upload_batches (file_name, file_sha256, kinds, outcome, rows_total, rows_new, rows_changed,"
        " rows_same, rows_error, uploaded_by) values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) returning batch_id",
        (out.file_name, out.sha256, ",".join(out.kinds) or "-", "APPLIED" if out.applied else "REFUSED",
         len(out.results), out.count("NEW"), out.count("CHANGE"), out.count("SAME"), out.count("ERROR"),
         by)).fetchone()[0]
    with conn.cursor() as cur:
        cur.executemany(
            "insert into upload_rows (batch_id, row_no, kind, sheet_row, row_key, action, changes, message, warning)"
            " values (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            [(bid, i, r.kind, r.sheet_row, r.key, r.action, Jsonb(r.changes),
              ((f"[{r.column}] " if r.column else "") + r.message) or None, r.warning)
             for i, r in enumerate(out.results, 1)])
    if out.applied:
        audit.record(conn, "UPLOAD", target=f"UPLOAD-{bid}",
                     detail={"file": out.file_name, "sha256": out.sha256, "kinds": out.kinds,
                             "new": out.count("NEW"), "changed": out.count("CHANGE"), "same": out.count("SAME")})
    return bid


# ---------- 양식 ----------

def template_rows(conn: psycopg.Connection | None, kind: Kind, today: dt.date) -> list[list]:
    """Header row, then the current rows when a connection is given (to fix and upload again)."""
    return [[c.header for c in kind.columns]] + (kind.current(conn, today) if conn is not None else [])


def write_template(path: str | pathlib.Path, kinds: Iterable[Kind], conn: psycopg.Connection | None = None,
                   today: dt.date | None = None) -> pathlib.Path:
    """빈 양식(또는 지금 값을 채운 양식). .xlsx는 종류마다 시트 하나와 안내 시트, .csv는 종류 하나."""
    p = pathlib.Path(path)
    kinds = list(kinds)
    today = today or dt.date.today()
    if p.exists():
        raise UploadError(f"이미 있는 파일이에요: {p}. 다른 이름을 주세요.")
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.suffix.lower() == ".csv":
        if len(kinds) != 1:
            raise UploadError("CSV 양식은 종류 하나씩이에요. --kind로 골라 주세요.")
        buf = io.StringIO()
        csv.writer(buf, lineterminator="\r\n").writerows(template_rows(conn, kinds[0], today))
        p.write_bytes(buf.getvalue().encode("utf-8-sig"))     # 엑셀이 한글을 바로 읽게 BOM
        return p
    if p.suffix.lower() != ".xlsx":
        raise UploadError("양식 파일은 .xlsx나 .csv로 만들어요.")
    try:
        import openpyxl
        from openpyxl.styles import Font, PatternFill
    except ImportError:
        raise UploadError("엑셀 양식을 만들려면 openpyxl이 필요해요 (pip install openpyxl). .csv로 받아도 돼요.") from None
    wb = openpyxl.Workbook()
    guide = wb.active
    guide.title = GUIDE_SHEET
    guide.append(["MiniSTP 일괄 업로드 양식 (R-108)"])
    for line in ("시트 이름이 업로드 종류예요. 쓰지 않는 시트는 지워도 돼요. 위에서 아래 시트 순서로 넣어요.",
                 "* 표시는 필수 칸이에요. 빈칸은 지금 값 그대로, 값을 지우려면 '없음'이라고 적어요.",
                 "파일에 없는 행은 지우지 않아요. 계좌번호·인증키는 넣지 않아요.",
                 "올리기 전에: python -m ministp upload check 파일.xlsx (미리보기, DB에 쓰지 않음)",
                 "넣기: python -m ministp upload apply 파일.xlsx (오류가 하나라도 있으면 전체 거부)", ""):
        guide.append([line])
    guide.append(["시트", "열", "필수", "설명"])
    for k in kinds:
        for c in k.columns:
            guide.append([k.sheet, c.label, "필수" if c.required else "", c.help])
    guide.column_dimensions["A"].width, guide.column_dimensions["B"].width = 14, 16
    guide.column_dimensions["D"].width = 90
    bold, fill = Font(bold=True), PatternFill("solid", fgColor="DDE7F3")
    for k in kinds:
        ws = wb.create_sheet(k.sheet)
        for r in template_rows(conn, k, today):
            ws.append(r)
        for i, c in enumerate(k.columns, 1):
            cell = ws.cell(row=1, column=i)
            cell.font, cell.fill = bold, fill
            ws.column_dimensions[cell.column_letter].width = max(12, len(c.header) * 2 + 4)
        ws.freeze_panes = "A2"
    wb.save(p)
    return p


# ---------- 이력 ----------

def history(conn: psycopg.Connection, limit: int = 20) -> list[tuple]:
    return conn.execute(
        "select batch_id, uploaded_at, uploaded_by, file_name, kinds, outcome, rows_new, rows_changed, rows_same,"
        " rows_error from upload_batches order by batch_id desc limit %s", (limit,)).fetchall()


def rows_of(conn: psycopg.Connection, batch_id: int) -> list[tuple]:
    rows = conn.execute("select row_no, kind, sheet_row, row_key, action, changes, message, warning from upload_rows"
                        " where batch_id = %s order by row_no", (batch_id,)).fetchall()
    if not rows and not conn.execute("select 1 from upload_batches where batch_id = %s", (batch_id,)).fetchone():
        raise UploadError(f"없는 업로드 번호예요: {batch_id}. upload history로 확인해 주세요.")
    return rows
