"""분개 모형·계정과목 관리 (R-153, ERD v2.46, 12/12 사용자 '분개모형 CRUD, 계정코드 마스터 관리').

원장 엔진은 지금처럼 기본 계정(`accounting.Account`)과 코드의 분개 모형(`journal_templates.TEMPLATES`, JT-)으로
분개하고 저장해요. 사용자가 관리하는 것은 그 전표를 밖으로 보여 줄 때(분개 조회 STP-3200, ERP 전표)의 계정이에요
(12/12 사용자 결정 '출력에 반영, 원장 계산은 기본 계정'). 그래서 지난 장부 재생·무결성 검사·대사는 그대로예요.

* 세목 계정: 기본 계정(상위가 없는 계정) 아래 세목(코드 넷째 자리 1~9, 스펙 D4). 코드는 상위 계정의 다음 세목으로
  정해져요(1100 아래 첫 세목은 1101). 정상잔액 방향은 상위 계정과 같아요. 계정명·사용 여부는 바꿀 때마다 이력 한 행
  (`accounts_chart_history`), 현재 값은 `accounts_chart_v`. 지우지 않고 '사용 안 함'으로 끄고, 모형 줄이 쓰는 세목은
  끄지 못해요. 기본 계정은 원장이 쓰므로 이름만 바꿔요.
* 모형 코드: `JT-` + 이벤트 성격·보유 목적·순번 네 자리(`journal_templates` 모듈 설명, 12/12 사용자).
* 기본 모형(순번 01~49): 처음 고칠 때 `journal_templates`에 한 행, 고칠 때마다 적용시작일로 새 버전(이름·참고·줄의 계정).
  줄의 차대·금액 산식은 코드 그대로이고, 줄의 계정은 그 줄의 기본 계정이나 그 세목만 돼요. 지우지 못해요.
* 사용자 모형(순번 51~99): 기본 모형 하나를 바탕으로 조건(자산 유형·시장)을 더해요. 코드는 바탕 모형과 앞 두 자리가
  같고 그 두 자리 안에서 51부터 차례로 매겨요(JT-2101 바탕 → JT-2151). 줄은 바탕 모형의 줄을 그대로
  가져오고 계정만 세목으로 바꿀 수 있어요. 지우면 그날부터 '사용 안 함' 버전이 쌓여요.
* 고르기: 전표 하나가 맞는 기본 모형(`journal_templates.fitting`)을 찾고, 그 모형과 그 모형을 바탕으로 한 사용자 모형
  가운데 그날 쓰는 버전이 있고 조건이 전표의 종목(자산 유형·시장)에 맞는 것 중 조건이 가장 많은 것의 계정을 써요.
  평가 환입·조정 취소는 원 전표가 쓴 계정을 차대만 바꿔 따라가요.
"""
from __future__ import annotations

import datetime as dt
from collections import defaultdict
from dataclasses import dataclass, field

import psycopg

from . import audit
from .journal_templates import CO_FIT, REVERSALS, TEMPLATES, TEMPLATES_BY_CODE, USER_SEQ, fitting, is_user_code
from .ops import OpsError

ASSETS = {"STOCK": "주식", "ETF": "ETF", "ETN": "ETN", "BOND": "채권"}
MARKETS = {"KOSPI": "코스피", "KOSDAQ": "코스닥"}
ASSET_WORDS = {"주식": "STOCK", "ETF": "ETF", "STOCK": "STOCK", "ETN": "ETN", "채권": "BOND", "BOND": "BOND"}
MARKET_WORDS = {"코스피": "KOSPI", "코스닥": "KOSDAQ", "KOSPI": "KOSPI", "KOSDAQ": "KOSDAQ"}
ANY_WORDS = {"", "전체", "-"}
# 종목이 있는 이벤트의 전표만 자산 유형·시장으로 갈라요. 입출금·대체·조정·평가(계좌 합계)는 종목이 없어요.
SYMBOL_KINDS = frozenset({"OPENING", "EXECUTION", "SETTLEMENT", "LATE_EXECUTION", "DIVIDEND_ACCRUAL", "DIVIDEND",
                          "DIVIDEND_CANCEL", "COST_CORRECTION", "BOOK_COST_MOVE", "INTEREST_ACCRUAL", "COUPON",
                          "REDEMPTION", "BOND_AMORTIZATION"})
SINCE_ALWAYS = dt.date(2000, 1, 1)
NAME_MAX = 40


class MasterError(OpsError):
    pass


# ---------- 읽기 ----------

@dataclass(frozen=True)
class Line:
    seq: int
    side: str                 # D / C
    base: str | None          # 기본 계정 (원장이 쓰는 계정), None은 원 전표를 따름 (평가 환입·조정 취소)
    account: str | None       # 보여 줄 계정 (기본 계정이나 그 세목)
    amount: str
    rule: str


@dataclass(frozen=True)
class Template:
    """그날 쓰는 모형 하나 (기본 모형은 코드 + 고친 버전, 사용자 모형은 버전)."""
    code: str
    base_code: str            # 기본 모형이면 자기 코드
    name: str
    event_type: str
    kind: str
    case: str
    asset: str | None         # 자산 유형 조건
    market: str | None        # 시장 조건
    purpose: str
    note: str
    in_use: bool
    lines: tuple[Line, ...]
    effective_from: dt.date | None    # 그 버전의 적용시작일 (기본 모형을 고친 적 없으면 None)
    version_id: int | None
    set_by: str = ""
    reason: str = ""

    @property
    def user(self) -> bool:
        return is_user_code(self.code)

    @property
    def conditions(self) -> int:
        return (self.asset is not None) + (self.market is not None)

    def matches(self, asset: str | None, market: str | None) -> bool:
        return (self.asset is None or self.asset == asset) and (self.market is None or self.market == market)

    def account_of(self, side: str, base: str) -> str:
        """그 줄의 보여 줄 계정 (같은 차대·기본 계정의 줄). 없으면 기본 계정 그대로."""
        return next((ln.account for ln in self.lines if ln.side == side and ln.base == base and ln.account), base)

    @property
    def changed_lines(self) -> int:
        return sum(1 for ln in self.lines if ln.account != ln.base)


def code_lines(code: str) -> tuple[Line, ...]:
    """기본 모형의 줄 (코드 그대로, 계정은 기본 계정)."""
    t = TEMPLATES_BY_CODE[code]
    return tuple(Line(i, ln.side, ln.account.code if ln.account else None, ln.account.code if ln.account else None,
                      ln.amount, ln.rule) for i, ln in enumerate(t.lines, 1))


@dataclass
class _Version:
    id: int
    effective_from: dt.date
    name: str
    asset: str | None
    market: str | None
    note: str
    in_use: bool
    reason: str
    set_by: str
    created_at: dt.datetime
    lines: list[Line] = field(default_factory=list)


class Book:
    """관리 표 넷을 한 번 읽고, 어느 날이든 답해요."""

    def __init__(self, conn: psycopg.Connection):
        self.base_of: dict[str, str | None] = {}
        self.versions: dict[str, list[_Version]] = defaultdict(list)
        for code, base in conn.execute("select code, base_code from journal_templates order by code"):
            self.base_of[code] = base
        by_id: dict[int, _Version] = {}
        for vid, code, eff, name, asset, market, note, in_use, reason, by, at in conn.execute(
                "select id, code, effective_from, name, asset_type, market, note, in_use, reason, set_by, created_at"
                " from journal_template_versions order by code, effective_from, id"):
            v = _Version(vid, eff, name, asset, market, note, in_use, reason, by, at)
            self.versions[code].append(v)
            by_id[vid] = v
        for vid, seq, side, base, acct, amount, rule in conn.execute(
                "select version_id, seq, side, base_account, account_code, amount, rule from journal_template_lines"
                " order by version_id, seq"):
            by_id[vid].lines.append(Line(seq, side, base, acct, amount, rule))

    @property
    def empty(self) -> bool:
        return not self.versions

    def version(self, code: str, day: dt.date) -> _Version | None:
        found = None
        for v in self.versions.get(code, []):
            if v.effective_from <= day:
                found = v
            else:
                break
        return found

    def user_codes(self, base: str | None = None) -> list[str]:
        return sorted(c for c, b in self.base_of.items() if b is not None and (base is None or b == base))

    def template(self, code: str, day: dt.date) -> Template | None:
        """그날의 모형. 사용자 모형이 그날 아직 없으면 None."""
        if code in TEMPLATES_BY_CODE:
            t = TEMPLATES_BY_CODE[code]
            v = self.version(code, day)
            return Template(code, code, v.name if v else t.name, t.event_type, t.kind, t.case, t.asset or None, None,
                            t.purpose, v.note if v else t.note, True, tuple(v.lines) if v else code_lines(code),
                            v.effective_from if v else None, v.id if v else None, v.set_by if v else "",
                            v.reason if v else "")
        base = self.base_of.get(code)
        v = self.version(code, day)
        if base is None or v is None:
            return None
        return self._user(code, base, v)

    def _user(self, code: str, base: str, v: _Version) -> Template:
        t = TEMPLATES_BY_CODE[base]
        return Template(code, base, v.name, t.event_type, t.kind, t.case, v.asset, v.market, t.purpose, v.note,
                        v.in_use, tuple(v.lines), v.effective_from, v.id, v.set_by, v.reason)

    def template_version(self, code: str, version_id: int) -> Template | None:
        """모형의 버전 하나 그대로 (화면: 모형 이력을 두 번 누르면 그 버전의 분개 모형). 그 모형의 버전이 아니면 None."""
        v = next((x for x in self.versions.get(code, []) if x.id == version_id), None)
        if v is None:
            return None
        if code in TEMPLATES_BY_CODE:
            t = TEMPLATES_BY_CODE[code]
            return Template(code, code, v.name, t.event_type, t.kind, t.case, t.asset or None, None, t.purpose, v.note,
                            True, tuple(v.lines), v.effective_from, v.id, v.set_by, v.reason)
        return self._user(code, self.base_of[code], v)

    def first_day(self, code: str) -> dt.date | None:
        vs = self.versions.get(code)
        return vs[0].effective_from if vs else None

    def templates(self, day: dt.date, *, all_user: bool = True) -> list[Template]:
        """모형 코드 순서대로(이벤트 성격 → 보유 목적 → 순번, 사용자 모형은 같은 앞 두 자리의 51번부터). `all_user`면
        그날 아직 시작 전인 사용자 모형도 처음 버전으로 보여 줘요(화면: 예정)."""
        out = [self.template(t.code, day) for t in TEMPLATES]
        for code in self.user_codes():
            u = self.template(code, day)
            if u is None and all_user:
                u = self.template(code, self.first_day(code))
            if u is not None:
                out.append(u)
        return sorted(out, key=lambda t: t.code)

    def pick(self, base: str, day: dt.date, asset: str | None, market: str | None) -> Template:
        """그날 이 기본 모형의 전표에 쓸 모형: 쓰는 중이고 조건이 맞는 것 중 조건이 가장 많은 것(같으면 기본 모형)."""
        best = self.template(base, day)
        for code in self.user_codes(base):
            u = self.template(code, day)
            if u is not None and u.in_use and u.matches(asset, market) and u.conditions > best.conditions:
                best = u
        return best

    def conflicts(self, day: dt.date) -> list[str]:
        """손익이 0인 매도처럼 두 모형이 다 맞는 쌍(CO_FIT)의 공통 줄이 조건마다 같은 계정으로 가는지."""
        out = []
        for a, b in CO_FIT:
            ta, tb = TEMPLATES_BY_CODE[a], TEMPLATES_BY_CODE[b]
            shared = {(ln.side, ln.account.code) for ln in ta.lines if ln.account} & {
                (ln.side, ln.account.code) for ln in tb.lines if ln.account}
            for asset in (None, *ASSETS):
                for market in (None, *MARKETS):
                    pa, pb = self.pick(a, day, asset, market), self.pick(b, day, asset, market)
                    for side, base in sorted(shared):
                        ca, cb = pa.account_of(side, base), pb.account_of(side, base)
                        if ca != cb:
                            out.append(f"{_cond_text(asset, market)} {pa.code}·{pb.code}의 공통 줄 "
                                       f"{'차변' if side == 'D' else '대변'} {base}이 {ca}·{cb}로 달라요")
        return list(dict.fromkeys(out))


def _cond_text(asset: str | None, market: str | None) -> str:
    parts = [ASSETS[asset] if asset else "", MARKETS[market] if market else ""]
    return " ".join(p for p in parts if p) or "전체"


def accounts(conn: psycopg.Connection) -> dict[str, tuple]:
    """계정코드 → (계정명, 정상잔액 방향, 사용 여부, 상위 계정), 현재 값."""
    return {r[0]: r[1:] for r in conn.execute(
        "select code, name, normal_side, in_use, parent_code from accounts_chart_v order by code")}


# ---------- 전표 줄의 보여 줄 계정 ----------

@dataclass(frozen=True)
class EntryShape:
    """전표 하나 (erp._Entry와 같은 모양): 종류, 회계일, 이벤트, 되돌리는 전표, 줄(기본 계정, 차변인가)."""
    kind: str
    date: dt.date
    seq: int
    reverses: int | None
    lines: list[tuple[str, bool]]


def line_accounts(conn: psycopg.Connection, entries: dict[int, EntryShape], book: Book | None = None
                  ) -> dict[int, dict[tuple[str, bool], str]]:
    """전표 ID → {(기본 계정, 차변인가): 보여 줄 계정}. 관리하는 모형이 없으면 빈 dict (모두 기본 계정 그대로).
    맞는 모형이 없는 전표는 기본 계정 그대로예요(그 일은 ERP 내보내기의 법인 매핑이 막아요)."""
    book = book or Book(conn)
    if book.empty or not entries:
        return {}
    from .erp import _symbols
    symbols = _symbols(conn, {e.seq for e in entries.values()})
    inst = {s: (a, m) for s, a, m in conn.execute("select symbol, asset_type, market from instruments")}
    out: dict[int, dict[tuple[str, bool], str]] = {}

    def resolve(eid: int) -> dict[tuple[str, bool], str]:
        if eid in out:
            return out[eid]
        e = entries[eid]
        got: dict[tuple[str, bool], str] = {}
        out[eid] = got
        if e.reverses is not None and e.reverses in entries:
            original = resolve(e.reverses)
            for code, debit in e.lines:
                got[(code, debit)] = original.get((code, not debit), code)
            return got
        asset, market = inst.get(symbols.get(e.seq, ""), (None, None))
        fits = fitting(e.kind, e.lines, asset)
        if not fits:
            return got
        t = book.pick(fits[0].code, e.date, asset, market)
        for code, debit in e.lines:
            got[(code, debit)] = t.account_of("D" if debit else "C", code)
        return got

    for eid in sorted(entries):
        resolve(eid)
    return out


def journal_accounts(conn: psycopg.Connection, entry_ids: set[int]) -> dict[tuple[int, str, bool], tuple[str, str]]:
    """화면(STP-3200): 계좌 전표 줄마다 (보여 줄 계정, 계정명), 기본 계정과 다른 줄만."""
    book = Book(conn)
    if book.empty or not entry_ids:
        return {}
    from .erp import _entries
    raw = _entries(conn, entry_ids)
    shapes = {i: EntryShape(e.kind, e.date, e.seq, e.reverses, e.lines) for i, e in raw.items()}
    names = {c: v[0] for c, v in accounts(conn).items()}
    return {(eid, code, debit): (acct, names.get(acct, ""))
            for eid, lines in line_accounts(conn, shapes, book).items() if eid in entry_ids
            for (code, debit), acct in lines.items() if acct != code}


# ---------- 쓰기 공통 ----------

def _actor(conn, today: dt.date) -> str:
    """모형·계정을 바꾸는 일은 모든 계좌의 권한 관리 권한(결재 사용자가 있을 때), 이름은 감사 로그에."""
    from . import approval
    by = approval.actor()
    if approval.has_users(conn):
        try:
            approval.require(conn, by, "RIGHTS_ADMIN", None, today)
        except approval.ApprovalError as e:
            raise MasterError(str(e)) from None
    return by


def _lock(conn) -> None:
    conn.execute("select pg_advisory_xact_lock(hashtext('ministp.journal_master'))")


def _reason(reason: str | None, what: str) -> str:
    reason = (reason or "").strip()
    if not reason:
        raise MasterError(f"{what} 사유를 적어 주세요.")
    return reason


def _name(name: str | None, what: str) -> str:
    name = " ".join((name or "").split())
    if not name:
        raise MasterError(f"{what}을 적어 주세요.")
    if len(name) > NAME_MAX:
        raise MasterError(f"{what}은 {NAME_MAX}자까지예요.")
    return name


def asset_of(text) -> str | None:
    text = (text or "").strip()
    if text in ANY_WORDS:
        return None
    if text.upper() in ASSET_WORDS or text in ASSET_WORDS:
        return ASSET_WORDS.get(text) or ASSET_WORDS[text.upper()]
    raise MasterError(f"자산 유형은 주식·ETF 가운데 하나예요(비우면 전체): {text}")


def market_of(text) -> str | None:
    text = (text or "").strip()
    if text in ANY_WORDS:
        return None
    m = MARKET_WORDS.get(text) or MARKET_WORDS.get(text.upper())
    if m is None:
        raise MasterError(f"시장은 코스피·코스닥 가운데 하나예요(비우면 전체): {text}")
    return m


# ---------- 계정과목 ----------

@dataclass(frozen=True)
class ChartAccount:
    code: str
    name: str
    normal_side: str
    in_use: bool
    parent: str | None


def chart_account(conn, code: str) -> ChartAccount:
    row = conn.execute("select code, name, normal_side, in_use, parent_code from accounts_chart_v where code = %s",
                       ((code or "").strip(),)).fetchone()
    if row is None:
        raise MasterError(f"없는 계정코드예요: {code}")
    return ChartAccount(*row)


def _name_taken(conn, name: str, code: str | None) -> None:
    row = conn.execute("select code from accounts_chart_v where name = %s and code is distinct from %s",
                       (name, code)).fetchone()
    if row:
        raise MasterError(f"같은 계정명이 이미 있어요: {row[0]} {name}")


def add_account(conn: psycopg.Connection, parent: str, name: str, today: dt.date, reason: str | None = None
                ) -> ChartAccount:
    """기본 계정 아래 세목 계정을 만들어요. 코드는 상위 계정의 다음 세목(1100 → 1101), 정상잔액 방향은 상위와 같아요."""
    name = _name(name, "계정명")
    reason = _reason(reason or "세목 계정 추가", "세목 계정 추가")
    with conn.transaction():
        _lock(conn)
        by = _actor(conn, today)
        p = chart_account(conn, parent)
        if p.parent is not None:
            raise MasterError(f"{p.code} {p.name}은 세목이에요. 세목은 기본 계정 바로 아래에만 만들어요.")
        if not p.in_use:
            raise MasterError(f"{p.code} {p.name}은 사용 중지한 계정이라 세목을 만들지 않아요.")
        _name_taken(conn, name, None)
        used = {r[0] for r in conn.execute("select code from accounts_chart where left(code, 3) = %s",
                                           (p.code[:3],))}
        code = next((f"{p.code[:3]}{d}" for d in range(1, 10) if f"{p.code[:3]}{d}" not in used), None)
        if code is None:
            raise MasterError(f"{p.code} 아래 세목 1~9를 다 썼어요. 새 중분류를 여는 일은 계정과목표를 고쳐야 해요(스펙 D4).")
        conn.execute("insert into accounts_chart (code, name, normal_side, in_use, parent_code) values (%s, %s, %s, true, %s)",
                     (code, name, p.normal_side, p.code))
        conn.execute("insert into accounts_chart_history (code, name, in_use, reason, set_by) values (%s, %s, true, %s, %s)",
                     (code, name, reason, by))
        audit.record(conn, "CHART_ACCOUNT_ADD", target=code,
                     detail={"parent": p.code, "name": name, "normal_side": p.normal_side, "reason": reason})
    return chart_account(conn, code)


def _used_by_templates(conn, code: str, today: dt.date) -> list[str]:
    """그 계정을 오늘이나 그 뒤에 쓰는 모형 (오늘 쓰는 버전 + 앞으로 시작하는 버전)."""
    book = Book(conn)
    out = []
    for c in list(book.versions):
        vs = [v for v in book.versions[c] if v.effective_from > today]
        now = book.version(c, today)
        if now is not None:
            vs.append(now)
        if any(ln.account == code for v in vs if v.in_use for ln in v.lines):
            out.append(c)
    return out


def set_account(conn: psycopg.Connection, code: str, today: dt.date, *, reason: str | None, name: str | None = None,
                in_use: bool | None = None) -> ChartAccount:
    """계정명·사용 여부를 바꿔요(이력 한 행). 기본 계정은 이름만, 모형 줄이 쓰는 세목은 끄지 못해요."""
    reason = _reason(reason, "계정 변경")
    with conn.transaction():
        _lock(conn)
        by = _actor(conn, today)
        a = chart_account(conn, code)
        after_name = _name(name, "계정명") if name is not None and name.strip() else a.name
        after_use = a.in_use if in_use is None else in_use
        if a.parent is None and after_use != a.in_use:
            raise MasterError(f"{a.code} {a.name}은 원장이 분개하는 기본 계정이라 사용 여부를 바꾸지 않아요. 이름만 바꿔요.")
        if after_name == a.name and after_use == a.in_use:
            raise MasterError("바뀐 값이 없어요.")
        if after_name != a.name:
            _name_taken(conn, after_name, a.code)
        if not after_use:
            used = _used_by_templates(conn, a.code, today)
            if used:
                raise MasterError(f"{a.code} {a.name}은 분개 모형 {', '.join(used)}의 줄이 써요. 그 줄의 계정을 먼저 "
                                  "바꾸거나 그 모형을 지운 뒤에 꺼 주세요.")
        conn.execute("insert into accounts_chart_history (code, name, in_use, reason, set_by) values (%s, %s, %s, %s, %s)",
                     (a.code, after_name, after_use, reason, by))
        changed = {k: [b, n] for k, b, n in (("name", a.name, after_name), ("in_use", a.in_use, after_use)) if b != n}
        audit.record(conn, "CHART_ACCOUNT_SET", target=a.code, detail={"reason": reason, **changed})
    return chart_account(conn, a.code)


# ---------- 분개 모형 ----------

def _template_code(conn, code: str) -> str:
    code = (code or "").strip().upper()
    if code in TEMPLATES_BY_CODE:
        return code
    if conn.execute("select 1 from journal_templates where code = %s and base_code is not null", (code,)).fetchone():
        return code
    raise MasterError(f"없는 분개 모형이에요: {code}")


def _next_user_code(conn, base: str) -> str:
    """바탕 모형과 앞 두 자리(이벤트 성격·보유 목적)가 같은 사용자 모형 가운데 다음 순번 (51부터)."""
    head = base[:5]
    used = {int(c[5:]) for (c,) in conn.execute("select code from journal_templates where left(code, 5) = %s"
                                                 " and base_code is not null", (head,))}
    n = max(used, default=USER_SEQ.start - 1) + 1
    if n not in USER_SEQ:
        raise MasterError(f"{head}__ 사용자 모형은 {head}{USER_SEQ.stop - 1}까지예요.")
    return f"{head}{n:02d}"


def next_user_code(conn, base: str) -> str:
    """화면의 자동 채번 미리보기."""
    return _next_user_code(conn, (base or "").strip().upper())


def _check_name(book: Book, name: str, code: str | None, day: dt.date) -> None:
    """이벤트명은 모형 하나에 하나(12/4 사용자): 그날 쓰는 다른 모형과 같은 이름이면 안 돼요."""
    for t in book.templates(day, all_user=False):
        if t.code != code and t.in_use and t.name == name:
            raise MasterError(f"같은 이벤트명이 {t.code}에 있어요: {name}")


def _check_conditions(book: Book, base: str, code: str | None, asset: str | None, market: str | None,
                      day: dt.date) -> None:
    t = TEMPLATES_BY_CODE[base]
    if t.asset == "BOND" and market is not None:
        raise MasterError(f"{base}는 채권 모형이라 시장 조건을 쓰지 않아요. 계정을 바꾸려면 {base}를 직접 수정해 주세요.")
    if t.asset and asset and asset != t.asset:
        raise MasterError(f"{base}는 {ASSETS[t.asset]} 모형이라 자산 유형 조건도 {ASSETS[t.asset]}이어야 해요.")
    extra = (asset is not None and not t.asset) + (market is not None)
    if not extra:
        raise MasterError(f"조건이 {base}와 같아요. 자산 유형이나 시장 조건을 더하거나, 조건 없이 계정을 바꾸려면 "
                          f"{base}를 직접 수정해 주세요.")
    for other in book.user_codes(base):
        o = book.template(other, day)
        if other != code and o is not None and o.in_use and (o.asset or t.asset or None) == (asset or t.asset or None) \
                and o.market == market:
            raise MasterError(f"같은 조건({_cond_text(asset or t.asset or None, market)})의 모형 {other}가 그날 쓰이고 있어요.")


def _insert_version(conn, code: str, since: dt.date, name: str, asset, market, note: str, in_use: bool,
                    lines, reason: str, by: str) -> int:
    vid = conn.execute(
        "insert into journal_template_versions (code, effective_from, name, asset_type, market, note, in_use, reason,"
        " set_by) values (%s, %s, %s, %s, %s, %s, %s, %s, %s) returning id",
        (code, since, name, asset, market, note, in_use, reason, by)).fetchone()[0]
    with conn.cursor() as cur:
        cur.executemany("insert into journal_template_lines (version_id, seq, side, base_account, account_code, amount,"
                        " rule) values (%s, %s, %s, %s, %s, %s, %s)",
                        [(vid, ln.seq, ln.side, ln.base, ln.account, ln.amount, ln.rule) for ln in lines])
    return vid


def add_template(conn: psycopg.Connection, base: str, name: str, today: dt.date, *, asset=None, market=None,
                 note: str = "", effective_from: dt.date | None = None, reason: str | None = None) -> Template:
    """기본 모형 하나에 조건(자산 유형·시장)을 더한 사용자 모형을 만들어요. 줄은 바탕 모형의 그날 줄 그대로예요."""
    base = (base or "").strip().upper()
    if base not in TEMPLATES_BY_CODE:
        raise MasterError(f"바탕 모형은 기본 모형(순번 01~49) 가운데 하나예요: {base}")
    t = TEMPLATES_BY_CODE[base]
    if base in REVERSALS:
        raise MasterError(f"{base}는 원 전표의 계정을 따라가는 모형이라 조건을 더하지 않아요.")
    if t.kind not in SYMBOL_KINDS:
        raise MasterError(f"{base}({t.name})는 종목이 없는 전표라 자산 유형·시장으로 나눌 수 없어요. 계정을 바꾸려면 "
                          f"{base}를 직접 수정해 주세요.")
    name = _name(name, "이벤트명")
    asset, market = asset_of(asset), market_of(market)
    reason = _reason(reason or "사용자 모형 추가", "모형 추가")
    since = effective_from or today
    with conn.transaction():
        _lock(conn)
        by = _actor(conn, today)
        book = Book(conn)
        _check_conditions(book, base, None, asset, market, since)
        _check_name(book, name, None, since)
        lines = book.template(base, since).lines
        code = _next_user_code(conn, base)
        if base not in book.base_of:
            conn.execute("insert into journal_templates (code, base_code, created_by) values (%s, null, %s)", (base, by))
        conn.execute("insert into journal_templates (code, base_code, created_by) values (%s, %s, %s)", (code, base, by))
        _insert_version(conn, code, since, name, asset or t.asset or None, market, (note or "").strip(), True, lines,
                        reason, by)
        audit.record(conn, "TEMPLATE_ADD", target=code,
                     detail={"base": base, "name": name, "asset": asset or t.asset or None, "market": market,
                             "effective_from": since.isoformat(), "reason": reason})
    return Book(conn).template(code, since)


def _base_version(book: Book, code: str, since: dt.date) -> Template:
    t = book.template(code, since)
    if t is None:      # 사용자 모형을 처음 버전보다 앞 날짜로 고칠 때: 처음 버전을 바탕으로
        first = book.first_day(code)
        t = book.template(code, first) if first else None
    if t is None:
        raise MasterError(f"없는 분개 모형이에요: {code}")
    return t


def set_template(conn: psycopg.Connection, code: str, today: dt.date, *, reason: str | None,
                 effective_from: dt.date | None = None, name: str | None = None, asset=..., market=...,
                 note: str | None = None, in_use: bool | None = None) -> Template:
    """모형의 이름·조건·참고·사용을 바꿔요: 그 적용시작일의 버전을 바탕으로 새 버전. 기본 모형은 이름·참고만."""
    reason = _reason(reason, "모형 변경")
    since = effective_from or today
    with conn.transaction():
        _lock(conn)
        by = _actor(conn, today)
        code = _template_code(conn, code)
        book = Book(conn)
        before = _base_version(book, code, since)
        after = {"name": before.name, "asset": before.asset, "market": before.market, "note": before.note,
                 "in_use": before.in_use}
        if name is not None and name.strip():
            after["name"] = _name(name, "이벤트명")
        if note is not None:
            after["note"] = note.strip()
        if not before.user:
            if (asset is not ... and asset_of(asset) != before.asset) or (market is not ... and market_of(market)):
                raise MasterError(f"{code}는 기본 모형이라 조건을 바꾸지 않아요. 조건이 다른 전표는 사용자 모형을 더해 주세요.")
            if in_use is False:
                raise MasterError(f"{code}는 원장이 분개하는 기본 모형이라 지우거나 끄지 않아요. 계정은 줄의 '수정'으로 바꿔요.")
        else:
            if asset is not ...:
                after["asset"] = asset_of(asset) or TEMPLATES_BY_CODE[before.base_code].asset or None
            if market is not ...:
                after["market"] = market_of(market)
            if in_use is not None:
                after["in_use"] = in_use
        changed = {k: [getattr(before, k), v] for k, v in after.items() if getattr(before, k) != v}
        if not changed:
            raise MasterError("바뀐 값이 없어요.")
        if after["in_use"]:
            if before.user and ({"asset", "market", "in_use"} & set(changed)):
                _check_conditions(book, before.base_code, code, after["asset"], after["market"], since)
            if "name" in changed or "in_use" in changed:
                _check_name(book, after["name"], code, since)
        if code not in book.base_of:
            conn.execute("insert into journal_templates (code, base_code, created_by) values (%s, null, %s)", (code, by))
        _insert_version(conn, code, since, after["name"], after["asset"], after["market"], after["note"],
                        after["in_use"], before.lines, reason, by)
        audit.record(conn, "TEMPLATE_SET", target=code,
                     detail={"effective_from": since.isoformat(), "reason": reason, **changed})
    return Book(conn).template(code, since) or before


def set_line(conn: psycopg.Connection, code: str, seq: int, account: str, today: dt.date, *, reason: str | None,
             effective_from: dt.date | None = None) -> Template:
    """모형 줄 하나의 보여 줄 계정을 바꿔요(그 줄의 기본 계정이나 그 세목). 나머지 줄은 그 버전 그대로 새 버전."""
    reason = _reason(reason, "모형 줄 변경")
    since = effective_from or today
    with conn.transaction():
        _lock(conn)
        by = _actor(conn, today)
        code = _template_code(conn, code)
        book = Book(conn)
        before = _base_version(book, code, since)
        line = next((ln for ln in before.lines if ln.seq == seq), None)
        if line is None:
            raise MasterError(f"{code}에 {seq}번 줄이 없어요.")
        if line.base is None:
            raise MasterError(f"{code}의 {seq}번 줄은 원 전표의 계정을 따라가요(평가 환입·조정 취소). 원 전표의 모형을 고쳐 주세요.")
        a = chart_account(conn, account)
        if a.code != line.base and a.parent != line.base:
            raise MasterError(f"{seq}번 줄에는 기본 계정({line.base})이나 그 세목만 써요(원장이 그 계정으로 분개해요): "
                              f"{a.code} {a.name}")
        if not a.in_use:
            raise MasterError(f"{a.code} {a.name}은 사용 중지한 계정이에요.")
        if a.code == line.account:
            raise MasterError("바뀐 값이 없어요.")
        lines = tuple(Line(ln.seq, ln.side, ln.base, a.code if ln.seq == seq else ln.account, ln.amount, ln.rule)
                      for ln in before.lines)
        if code not in book.base_of:
            conn.execute("insert into journal_templates (code, base_code, created_by) values (%s, null, %s)", (code, by))
        _insert_version(conn, code, since, before.name, before.asset, before.market, before.note, before.in_use, lines,
                        reason, by)
        audit.record(conn, "TEMPLATE_SET", target=code,
                     detail={"effective_from": since.isoformat(), "reason": reason,
                             f"line_{seq}": [line.account, a.code]})
    return Book(conn).template(code, since) or before


def history(conn: psycopg.Connection, code: str) -> list[_Version]:
    """모형 하나의 버전 이력, 늦게 시작하는 것부터."""
    code = (code or "").strip().upper()
    return sorted(Book(conn).versions.get(code, []), key=lambda v: (v.effective_from, v.id), reverse=True)


def account_history(conn: psycopg.Connection, code: str) -> list[tuple]:
    return conn.execute("select id, name, in_use, reason, set_by, created_at from accounts_chart_history"
                        " where code = %s order by id desc", (code,)).fetchall()
