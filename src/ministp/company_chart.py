"""법인 계정과목표와 매핑 (R-109, ERD v2.19): ERP 전표와 화면에 법인 계정을 써요.

원장은 MiniSTP 계정(`accounts_chart`)으로 분개하고 그 규칙(차대 구조와 산식)은 코드예요. 법인마다 다른 것은 데이터로 받아요:
- 법인 계정과목표 (`company_accounts`): 법인 ERP의 계정. 전체를 올려도 되고 쓰는 계정만 올려도 돼요.
- 계정 매핑 (`company_account_maps`): MiniSTP 계정 → 법인 계정. 기본 매핑이에요.
- 모형 줄 매핑 (`company_template_maps`): 분개 모형 줄(모형 + 차대 + MiniSTP 계정 [+ 자산유형]) → 법인 계정. 계정 매핑보다
  먼저 봐요. 법인 계정을 비운 행은 그날부터 그 예외를 꺼요.
- ERP 설정 (`company_erp_settings`): 전표유형·통화. 회사코드는 법인의 ERP 회사코드(`company_erp_codes`)예요.

넷 다 적용시작일로 새 행을 쌓고 지난 행은 고치지 않아요. 날짜마다 그날 적용되는 행을 써요.
계정 결정: 모형 줄 매핑(자산유형이 맞는 행, 없으면 자산유형 빈 행) > 계정 매핑 > 없으면 ERP 내보내기를 거부해요.
평가 환입·조정 취소는 원 전표가 쓴 법인 계정을 차대만 바꿔 써요(`erp`). 손익이 0인 매도처럼 두 모형이 다 맞는 쌍
(`journal_templates.CO_FIT`)은 공통 줄이 같은 법인 계정이어야 해서, 다르면 업로드가 거부돼요.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from collections import defaultdict
from dataclasses import dataclass

import psycopg

from . import audit
from .journal_templates import CO_FIT, OLD_CODES, REVERSALS, TEMPLATES, TEMPLATES_BY_CODE, line_keys, shared_lines
from .ops import OpsError

SIDES = {"D": "차변", "C": "대변"}
SIDE_WORDS = {"D": "D", "C": "C", "차": "D", "대": "C", "차변": "D", "대변": "C", "DR": "D", "CR": "C"}
ASSET_TYPES = ("STOCK", "ETF", "ETN")
CODE_RE = re.compile(r"^[A-Za-z0-9.-]{1,20}$")
DOC_TYPE_RE = re.compile(r"^[A-Za-z0-9_-]{1,10}$")
CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
TABLES = ("company_accounts", "company_account_maps", "company_template_maps", "company_erp_settings")
SOURCES = {"TEMPLATE": "모형 줄", "ACCOUNT": "계정 매핑"}


class MappingError(OpsError):
    pass


def side_of(text: str) -> str:
    s = SIDE_WORDS.get(text.strip().upper()) or SIDE_WORDS.get(text.strip())
    if s is None:
        raise MappingError(f"차대는 차변·대변(D·C)이에요: {text}")
    return s


@dataclass(frozen=True)
class CompanyAccount:
    code: str
    name: str
    normal_side: str
    in_use: bool
    effective_from: dt.date


@dataclass(frozen=True)
class Resolution:
    code: str
    name: str
    memo: str | None
    source: str                # TEMPLATE, ACCOUNT


def _on(history: list[tuple], day: dt.date):
    """The last row of an (effective_from, id)-sorted history that started on or before `day`, else None."""
    found = None
    for row in history:
        if row[0] <= day:
            found = row
        else:
            break
    return found


class Resolver:
    """One company's four tables, read once, answered for any day."""

    def __init__(self, conn: psycopg.Connection, company_id: str):
        self.company_id = company_id
        self.accounts: dict[str, list[tuple]] = defaultdict(list)
        self.account_maps: dict[str, list[tuple]] = defaultdict(list)
        self.template_maps: dict[tuple, list[tuple]] = defaultdict(list)
        self.settings: list[tuple] = []
        self.ids: list[tuple[str, int, dt.date]] = []
        for i, eff, code, name, side, in_use in conn.execute(
                "select id, effective_from, code, name, normal_side, in_use from company_accounts"
                " where company_id = %s order by effective_from, id", (company_id,)):
            self.accounts[code].append((eff, CompanyAccount(code, name, side, in_use, eff)))
            self.ids.append(("company_accounts", i, eff))
        for i, eff, m, c in conn.execute(
                "select id, effective_from, ministp_account, company_account from company_account_maps"
                " where company_id = %s order by effective_from, id", (company_id,)):
            self.account_maps[m].append((eff, c))
            self.ids.append(("company_account_maps", i, eff))
        for i, eff, t, s, m, a, c, memo in conn.execute(
                "select id, effective_from, template_code, side, ministp_account, coalesce(asset_type, ''),"
                " company_account, memo from company_template_maps where company_id = %s order by effective_from, id",
                (company_id,)):
            self.template_maps[(t, s, m, a)].append((eff, c, memo))
            self.ids.append(("company_template_maps", i, eff))
        for i, eff, doc, cur in conn.execute(
                "select id, effective_from, document_type, currency from company_erp_settings"
                " where company_id = %s order by effective_from, id", (company_id,)):
            self.settings.append((eff, doc, cur))
            self.ids.append(("company_erp_settings", i, eff))

    @property
    def has_maps(self) -> bool:
        """Whether this company keeps its mapping in the tables (then a mapping file is refused for it)."""
        return bool(self.account_maps or self.template_maps)

    def account(self, code: str, day: dt.date) -> CompanyAccount | None:
        row = _on(self.accounts.get(code, []), day)
        return row[1] if row else None

    def chart(self, day: dt.date) -> dict[str, CompanyAccount]:
        return {c: a for c in sorted(self.accounts) if (a := self.account(c, day)) is not None}

    def account_map(self, ministp: str, day: dt.date) -> str | None:
        row = _on(self.account_maps.get(ministp, []), day)
        return row[1] if row else None

    def template_map(self, template: str, side: str, ministp: str, asset: str, day: dt.date) -> tuple | None:
        """(법인 계정 or None for 'switched off', 적요) of the line's row that day, or None when there is none."""
        row = _on(self.template_maps.get((template, side, ministp, asset), []), day)
        return (row[1], row[2]) if row else None

    def setting(self, day: dt.date) -> tuple[str, str] | None:
        row = _on(self.settings, day)
        return (row[1], row[2]) if row else None

    def resolve(self, template: str, side: str, ministp: str, asset: str | None, day: dt.date,
                sub: str | None = None) -> Resolution | None:
        """The company account of one template line on `day`: the template line row for the entry's asset type,
        then the one for every asset type, then the account map. None when none of them maps it.
        `sub`: 그 줄을 보여 줄 MiniSTP 세목 계정(R-153). 세목에 계정 매핑이 있으면 기본 계정의 매핑보다 먼저예요."""
        for a in ([asset] if asset else []) + [""]:
            row = self.template_map(template, side, ministp, a, day)
            if row is not None and row[0] is not None:
                return self._named(row[0], row[1], "TEMPLATE", day)
        code = (self.account_map(sub, day) if sub and sub != ministp else None) or self.account_map(ministp, day)
        return self._named(code, None, "ACCOUNT", day) if code else None

    def _named(self, code: str, memo: str | None, source: str, day: dt.date) -> Resolution:
        acc = self.account(code, day)
        return Resolution(code, acc.name if acc else "", memo, source)

    def fingerprint(self, day: dt.date) -> list[tuple[str, int]]:
        return sorted((t, i) for t, i, eff in self.ids if eff <= day)

    def conflicts(self, day: dt.date) -> list[str]:
        """Lines two co-fitting templates share that go to different company accounts that day."""
        out = []
        for a, b in CO_FIT:
            for side, m in shared_lines(a, b):
                for asset in ("",) + ASSET_TYPES:
                    ra, rb = self.resolve(a, side, m, asset or None, day), self.resolve(b, side, m, asset or None, day)
                    ca, cb = ra.code if ra else None, rb.code if rb else None
                    if ca != cb:
                        what = f"{asset} " if asset else ""
                        out.append(f"{what}{a}·{b}의 공통 줄 {SIDES[side]} {m}이 {ca or '매핑 없음'}·{cb or '매핑 없음'}로 "
                                   "달라요. 손익이 0인 매도는 두 모형이 다 맞아서, 공통 줄은 같은 법인 계정이어야 해요.")
                        break
        return out


def fingerprint(resolvers: list[Resolver], day: dt.date) -> str | None:
    """SHA-256 of the mapping rows in force through `day` (the rows never change, so their ids say what they
    were): which mapping an ERP export used. None when no company has any row."""
    rows = [(r.company_id, t, i) for r in resolvers for t, i in r.fingerprint(day)]
    if not rows:
        return None
    return hashlib.sha256(json.dumps(sorted(rows)).encode()).hexdigest()


# ---------- 쓰기 ----------

def _company(conn, cid: str) -> None:
    if conn.execute("select 1 from companies where company_id = %s", (cid,)).fetchone() is None:
        raise MappingError(f"등록되지 않은 법인이에요: {cid}. company list로 확인해 주세요.")


def _not_before(last_eff: dt.date | None, eff: dt.date) -> None:
    if last_eff is not None and eff < last_eff:
        raise MappingError(f"적용 시작일 {eff}이 지금 행의 시작일({last_eff})보다 빨라요. 지난 행은 고치지 않아요.")


def _reason(reason: str) -> str:
    if not (reason or "").strip():
        raise MappingError("사유를 적어 주세요.")
    return reason.strip()


def _usable(conn, cid: str, code: str, eff: dt.date) -> CompanyAccount:
    acc = Resolver(conn, cid).account(code, eff)
    if acc is None:
        raise MappingError(f"법인 {cid}의 계정과목표에 {code}가 없어요({eff} 기준). 법인계정에 먼저 넣어 주세요.")
    if not acc.in_use:
        raise MappingError(f"법인 계정 {code} {acc.name}은 {acc.effective_from}부터 사용하지 않아요. 새 매핑이 가리킬 수 없어요.")
    return acc


def _record(conn, table: str, cid: str, detail: dict) -> None:
    created_by = audit.origin()[1]
    cols = ", ".join(list(detail) + ["company_id", "created_by"])
    conn.execute(f"insert into {table} ({cols}) values ({', '.join(['%s'] * (len(detail) + 2))})",
                 (*detail.values(), cid, created_by))
    audit.record(conn, "COMPANY_MAPPING", target=cid, detail={"table": table, **detail})


def add_account(conn: psycopg.Connection, cid: str, code: str, name: str, normal_side: str, in_use: bool,
                effective_from: dt.date, reason: str) -> None:
    """법인 계정과목표에 새 행: 새 계정이거나 이름·정상잔액·사용이 바뀐 계정."""
    _company(conn, cid)
    code, name = code.strip(), " ".join(name.split())
    if not CODE_RE.match(code):
        raise MappingError(f"법인 계정코드는 영문·숫자·-·. 20자 이내예요: {code}")
    if not 1 <= len(name) <= 60:
        raise MappingError("법인 계정명은 1~60자예요.")
    if normal_side not in SIDES:
        raise MappingError(f"정상잔액은 차변·대변이에요: {normal_side}")
    last = conn.execute("select name, normal_side, in_use, effective_from from company_accounts"
                        " where company_id = %s and code = %s order by effective_from desc, id desc limit 1",
                        (cid, code)).fetchone()
    if last and tuple(last[:3]) == (name, normal_side, in_use):
        raise MappingError(f"법인 계정 {code}는 이미 그 값이에요.")
    if last is None and not in_use:
        raise MappingError(f"새 법인 계정 {code}를 사용 안 함으로 넣을 수 없어요.")
    _not_before(last[3] if last else None, effective_from)
    _record(conn, "company_accounts", cid, {"code": code, "name": name, "normal_side": normal_side, "in_use": in_use,
                                            "effective_from": effective_from, "reason": _reason(reason)})


def ministp_account(conn, code: str) -> tuple[str, str]:
    """(이름, 정상잔액) of a MiniSTP account."""
    row = conn.execute("select name, normal_side from accounts_chart_v where code = %s", (code,)).fetchone()
    if row is None:
        raise MappingError(f"MiniSTP 계정과목에 없는 코드예요: {code}. STP-4500이나 accounts_chart를 확인해 주세요.")
    return row


def side_warning(conn, ministp: str, acc: CompanyAccount) -> str | None:
    """Normal balances that differ are allowed (3010 본사 자금 대체 → 보통예금 is the usual case), but worth a look."""
    name, side = ministp_account(conn, ministp)
    if side != acc.normal_side:
        return (f"정상잔액 방향이 달라요: MiniSTP {ministp} {name}({SIDES[side]}) → 법인 {acc.code} {acc.name}"
                f"({SIDES[acc.normal_side]}). 맞는 매핑이면 그대로 둬도 돼요.")
    return None


def set_account_map(conn: psycopg.Connection, cid: str, ministp: str, company_account: str, effective_from: dt.date,
                    reason: str) -> str | None:
    """계정 매핑에 새 행. 정상잔액 방향이 다르면 경고를 돌려줘요(적용은 돼요)."""
    _company(conn, cid)
    ministp_account(conn, ministp)
    acc = _usable(conn, cid, company_account, effective_from)
    last = conn.execute("select company_account, effective_from from company_account_maps"
                        " where company_id = %s and ministp_account = %s order by effective_from desc, id desc limit 1",
                        (cid, ministp)).fetchone()
    if last and last[0] == company_account:
        raise MappingError(f"MiniSTP {ministp}는 이미 법인 계정 {company_account}로 가요.")
    _not_before(last[1] if last else None, effective_from)
    _record(conn, "company_account_maps", cid, {"ministp_account": ministp, "company_account": company_account,
                                                "effective_from": effective_from, "reason": _reason(reason)})
    return side_warning(conn, ministp, acc)


def template_line(template: str, side: str, ministp: str) -> None:
    t = TEMPLATES_BY_CODE.get(template)
    if t is None:
        if template in OLD_CODES:
            raise MappingError(f"{template}는 옛 모형 코드예요. 12/12부터 {OLD_CODES[template]}예요 (STP-4500).")
        raise MappingError(f"없는 분개 모형이에요: {template}. STP-4500 목록의 코드(JT-1001처럼 네 자리)를 써요.")
    if template in REVERSALS:
        raise MappingError(f"{template} {t.case}은 원 전표의 법인 계정을 차대만 바꿔 써요. 매핑하지 않아요.")
    if (side, ministp) not in line_keys(t):
        lines = ", ".join(f"{SIDES[s]} {m}" for s, m in line_keys(t))
        raise MappingError(f"{template} {t.case}에 {SIDES[side]} {ministp} 줄이 없어요. 이 모형의 줄: {lines}")


def set_template_map(conn: psycopg.Connection, cid: str, template: str, side: str, ministp: str, asset_type: str | None,
                     company_account: str | None, memo: str | None, effective_from: dt.date, reason: str) -> str | None:
    """모형 줄 매핑에 새 행. 법인 계정이 None이면 그날부터 그 예외를 꺼요(계정 매핑으로 돌아가요)."""
    _company(conn, cid)
    template_line(template, side, ministp)
    if asset_type is not None and asset_type not in ASSET_TYPES:
        raise MappingError(f"자산유형은 {', '.join(ASSET_TYPES)}이거나 비워요: {asset_type}")
    if memo is not None and not 1 <= len(memo) <= 100:
        raise MappingError("적요는 100자 이내예요.")
    if company_account is None and memo is not None:
        raise MappingError("예외를 끄는 행에는 적요를 넣지 않아요.")
    acc = _usable(conn, cid, company_account, effective_from) if company_account else None
    last = conn.execute(
        "select company_account, memo, effective_from from company_template_maps where company_id = %s"
        " and template_code = %s and side = %s and ministp_account = %s and coalesce(asset_type, '') = %s"
        " order by effective_from desc, id desc limit 1", (cid, template, side, ministp, asset_type or "")).fetchone()
    if (last is None and company_account is None) or (last and last[0] is None and company_account is None):
        raise MappingError("끌 예외가 없어요.")
    if last and (last[0], last[1]) == (company_account, memo):
        raise MappingError("이미 그 값이에요.")
    _not_before(last[2] if last else None, effective_from)
    _record(conn, "company_template_maps", cid, {
        "template_code": template, "side": side, "ministp_account": ministp, "asset_type": asset_type,
        "company_account": company_account, "memo": memo, "effective_from": effective_from,
        "reason": _reason(reason)})
    return side_warning(conn, ministp, acc) if acc else None


def set_erp_setting(conn: psycopg.Connection, cid: str, document_type: str, currency: str, effective_from: dt.date,
                    reason: str) -> None:
    _company(conn, cid)
    if not DOC_TYPE_RE.match(document_type):
        raise MappingError(f"전표유형은 영문·숫자·밑줄·하이픈 10자 이내예요: {document_type}")
    if not CURRENCY_RE.match(currency):
        raise MappingError(f"통화는 영문 대문자 3자예요(예: KRW): {currency}")
    last = conn.execute("select document_type, currency, effective_from from company_erp_settings"
                        " where company_id = %s order by effective_from desc, id desc limit 1", (cid,)).fetchone()
    if last and (last[0], last[1]) == (document_type, currency):
        raise MappingError(f"법인 {cid}의 ERP 설정은 이미 {document_type}·{currency}예요.")
    _not_before(last[2] if last else None, effective_from)
    _record(conn, "company_erp_settings", cid, {"document_type": document_type, "currency": currency,
                                                "effective_from": effective_from, "reason": _reason(reason)})


# ---------- 점검 (erp mapping check) ----------

@dataclass(frozen=True)
class LineCheck:
    template: str
    case: str
    side: str
    ministp: str
    asset: str                 # '' 모두, STOCK, ETF (자산유형 행이 있는 줄만 따로 보여요)
    resolution: Resolution | None


@dataclass
class Report:
    company_id: str
    as_of: dt.date
    setting: tuple[str, str] | None
    accounts: list[tuple[str, str, str | None, str, str | None]]    # MiniSTP 코드, 이름, 법인 코드, 법인 이름, 경고
    lines: list[LineCheck]
    conflicts: list[str]

    @property
    def gaps(self) -> list[LineCheck]:
        return [ln for ln in self.lines if ln.resolution is None]

    @property
    def ok(self) -> bool:
        return not self.gaps and not self.conflicts and self.setting is not None


def report(conn: psycopg.Connection, cid: str, as_of: dt.date) -> Report:
    """그날 MiniSTP 계정마다, 모형 줄마다 어느 법인 계정으로 가는지. 빈 줄·충돌·ERP 설정 없음이 있으면 ok가 False."""
    _company(conn, cid)
    r = Resolver(conn, cid)
    accounts = []
    for code, name, side, in_use in conn.execute(
            "select code, name, normal_side, in_use from accounts_chart_v where parent_code is null order by code"):
        if not in_use and r.account_map(code, as_of) is None:
            continue
        mapped = r.account_map(code, as_of)
        acc = r.account(mapped, as_of) if mapped else None
        warn = side_warning(conn, code, acc) if acc else None
        accounts.append((code, name, mapped, acc.name if acc else "", warn))
    assets = {a for (_, _, _, a) in r.template_maps if a}
    lines = []
    for t in TEMPLATES:
        if t.code in REVERSALS:
            continue
        for side, m in line_keys(t):
            lines.append(LineCheck(t.code, t.case, side, m, "", r.resolve(t.code, side, m, None, as_of)))
            for a in sorted(assets):
                if r.template_map(t.code, side, m, a, as_of) is not None:
                    lines.append(LineCheck(t.code, t.case, side, m, a, r.resolve(t.code, side, m, a, as_of)))
    return Report(cid, as_of, r.setting(as_of), accounts, lines, r.conflicts(as_of))
