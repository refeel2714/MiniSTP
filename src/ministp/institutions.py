"""기관 마스터 (R-113, ERD v2.23): every party we deal with, and what each one is to us.

Our own companies, the broker, banks, the companies that issued what we hold, the asset managers behind the ETFs,
valuation firms and rating agencies all live in one table, `institutions`. What an institution *is* to us is not a
column of it: one company can be a broker and a listed issuer at once, so roles are a history of their own
(`institution_roles`, on and off by date). Its numbers differ by kind (a bank has a 금융공동망 code, a listed company a
DART number, every Korean company a 법인등록번호), so identifiers are rows of (scheme, value) by date too. Names change,
so the name is a history (`institution_profiles`) and the institution row keeps only its id and its 기관 구분.

The id is two letters and a number (11/30 사용자): the letter of the 기관 구분 (F 금융회사, B 일반기업, P 공공기관,
X 외국 기관), the letter of its 상세 분류 within that 구분, then a count within those two letters. A 금융회사 is classed
by its business (FS 증권사, FB 은행, ...) as its 역할 column reads; a 일반기업 by its 업종: B + the KSIC 대분류 letter
(BC 제조업, BJ 정보통신업, BK 금융 및 보험업, ...), BZ when the 업종 is not known at registration (our own companies
first). FS00001, BC00001, BZ00001, ... The 상세 분류 code *is* the two letters, so the database checks that the id,
the 분류 and the 구분 agree. Both are set when the institution is registered and never change, as the id does not.
상세 분류 says what the institution is; 역할 says what it is to us, and that can change (a listed company becomes our
broker's parent, a bank stops being our bank), so roles stay a history apart from the id.

What a company does now is its 업종 (한국표준산업분류 KSIC 코드와 업종명, with an optional 업태 as written on its
사업자등록증), a history of its own (`institution_industries`): the id keeps the 대분류 of registration, the history the
current one. 평가사·신용평가사 are told apart by their 역할 and 업종, not by the id.

Listing is not a 구분 either: a 금융회사 can be listed as well as a 일반기업. Every listing event (상장, 시장 이전·코드
변경, 상장 폐지) is a row of `institution_listings` with its 시장 (KOSPI, KOSDAQ, KONEX) and 거래코드 (the share code,
005930 for 삼성전자): the code is the same as `instruments.symbol`, so the instrument screens find their issuer by it.

A stock points at its issuer and an ETF at its asset manager (`instrument_issuers`); a company of ours points at its
own institution (`company_institutions`). Nothing in the ledger reads these yet: they are reference data.

Everything is added, never changed: every table here refuses UPDATE and DELETE in the database.
Loading from outside (R-114) is in the second half of this module.
"""
import datetime as dt
import hashlib
import io
import json
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import psycopg
from psycopg.types.json import Jsonb

from . import audit
from .ops import OpsError

TYPES = {"FIN": "F", "BIZ": "B", "PUB": "P", "FOREIGN": "X"}          # 기관 구분 -> the id's first letter
TYPE_NAMES = {"FIN": "금융회사", "BIZ": "일반기업", "PUB": "공공기관", "FOREIGN": "외국 기관"}
ROLES = {"OWN": "우리 법인", "ISSUER": "발행사", "ASSET_MANAGER": "운용사", "BROKER": "증권사", "BANK": "은행",
         "VALUATION": "평가사", "RATING": "신용평가사", "COUNTERPARTY": "거래상대방"}
SCHEMES = {"CRNO": ("법인등록번호", re.compile(r"^[0-9]{13}$")),
           "BZNO": ("사업자등록번호", re.compile(r"^[0-9]{10}$")),
           "DART": ("DART 고유번호", re.compile(r"^[0-9]{8}$")),
           "FSS": ("금감원 고유번호", re.compile(r"^[0-9]{1,20}$")),
           "BANK_CODE": ("금융공동망 기관코드", re.compile(r"^[0-9]{3}$")),
           "LEI": ("LEI", re.compile(r"^[A-Z0-9]{20}$")),
           "BROKER_CODE": ("증권사 코드", re.compile(r"^[A-Z][A-Z0-9_]{0,19}$"))}
SOURCES = ("DART", "FSC", "MANUAL", "MIGRATION")
# 상세 분류: the two letters of the id. The first letter is the 구분's.
# 한국표준산업분류(KSIC) 대분류: 일반기업의 둘째 글자 (T 가구 내 고용, U 국제·외국기관은 기업이 아니라 빼요).
KSIC_SECTIONS = {"A": "농업, 임업 및 어업", "B": "광업", "C": "제조업", "D": "전기, 가스, 증기 및 공기 조절 공급업",
                 "E": "수도, 하수 및 폐기물 처리, 원료 재생업", "F": "건설업", "G": "도매 및 소매업", "H": "운수 및 창고업",
                 "I": "숙박 및 음식점업", "J": "정보통신업", "K": "금융 및 보험업", "L": "부동산업",
                 "M": "전문, 과학 및 기술 서비스업", "N": "사업시설 관리, 사업 지원 및 임대 서비스업",
                 "O": "공공 행정, 국방 및 사회보장 행정", "P": "교육 서비스업", "Q": "보건업 및 사회복지 서비스업",
                 "R": "예술, 스포츠 및 여가관련 서비스업", "S": "협회 및 단체, 수리 및 기타 개인 서비스업"}
# KSIC 중분류(앞 두 자리) -> 대분류
_DIVISIONS = [((1, 3), "A"), ((5, 8), "B"), ((10, 34), "C"), ((35, 35), "D"), ((36, 39), "E"), ((41, 42), "F"),
              ((45, 47), "G"), ((49, 52), "H"), ((55, 56), "I"), ((58, 63), "J"), ((64, 66), "K"), ((68, 68), "L"),
              ((70, 73), "M"), ((74, 76), "N"), ((84, 84), "O"), ((85, 85), "P"), ((86, 87), "Q"), ((90, 91), "R"),
              ((94, 96), "S")]
CLASSES = {"FS": "증권사", "FB": "은행", "FA": "자산운용사", "FI": "보험사", "FC": "여신금융회사", "FE": "기타 금융회사",
           **{f"B{k}": v for k, v in KSIC_SECTIONS.items()}, "BZ": "업종 미분류",
           "PX": "거래소", "PD": "예탁·결제기관", "PB": "중앙은행", "PG": "정부·공공기관",
           "XF": "외국 금융회사", "XB": "외국 일반기업"}
MARKETS = {"KOSPI": "유가증권시장", "KOSDAQ": "코스닥시장", "KONEX": "코넥스시장"}
LISTING_EVENTS = {"LISTED": "상장", "TRANSFER": "시장 이전·코드 변경", "DELISTED": "상장 폐지"}
DART_CORP_CLS = {"Y": "KOSPI", "K": "KOSDAQ", "N": "KONEX"}     # 기업개황 corp_cls (E 기타 = 비상장)
STOCK_CODE_RE = re.compile(r"^[0-9A-Z]{6}$")
KSIC_RE = re.compile(r"^[A-Z]?[0-9]{2,5}$")     # 한국표준산업분류: 대분류 글자(선택) + 2~5자리 (DART induty_code는 숫자만)
INST_ID_RE = re.compile(r"^[FBPX][A-Z][0-9]{5}$")
NAME_MAX = 100

# The rows 0023 adds for what already existed, and a new database gets the same (store.postgres.init_schema):
# one 증권사 (FS) per broker code on the accounts, one 업종 미분류 일반기업 (BZ) per company of ours (its 업종 and
# 상장 are added as history afterwards; the id of what exists is not guessed). Keep it equal to the migration.
SEED_EXISTING_SQL = """
insert into institutions (inst_id, inst_type, inst_class)
    select 'FS' || lpad(row_number() over (order by broker)::text, 5, '0'), 'FIN', 'FS'
      from (select distinct broker from trading_accounts) b;
insert into institution_profiles (inst_id, name, effective_from, reason)
    select 'FS' || lpad(row_number() over (order by b.broker)::text, 5, '0'), coalesce(c.name, b.broker), b.since,
           '0023 적용: 계좌의 증권사 코드'
      from (select broker, min(opened_on) as since from trading_accounts group by broker) b
      left join common_codes c on c.group_id = 'BROKER' and c.code = b.broker;
insert into institution_roles (inst_id, role, active, effective_from, reason)
    select 'FS' || lpad(row_number() over (order by broker)::text, 5, '0'), 'BROKER', true, since, '0023 적용: 계좌의 증권사 코드'
      from (select broker, min(opened_on) as since from trading_accounts group by broker) b;
insert into institution_ids (inst_id, scheme, value, source, effective_from, reason)
    select 'FS' || lpad(row_number() over (order by broker)::text, 5, '0'), 'BROKER_CODE', broker, 'MIGRATION', since,
           '0023 적용: 계좌의 증권사 코드'
      from (select broker, min(opened_on) as since from trading_accounts group by broker) b;

insert into institutions (inst_id, inst_type, inst_class)
    select 'BZ' || lpad(row_number() over (order by company_id)::text, 5, '0'), 'BIZ', 'BZ' from companies;
insert into institution_profiles (inst_id, name, effective_from, reason)
    select 'BZ' || lpad(row_number() over (order by c.company_id)::text, 5, '0'),
           coalesce((select p.legal_name from company_profiles p where p.company_id = c.company_id
                      order by p.effective_from desc, p.id desc limit 1), c.alias),
           c.created_at::date, '0023 적용: 법인'
      from companies c;
insert into institution_roles (inst_id, role, active, effective_from, reason)
    select 'BZ' || lpad(row_number() over (order by company_id)::text, 5, '0'), 'OWN', true, created_at::date,
           '0023 적용: 법인'
      from companies;
insert into company_institutions (company_id, inst_id, effective_from, reason)
    select company_id, 'BZ' || lpad(row_number() over (order by company_id)::text, 5, '0'), created_at::date,
           '0023 적용: 법인'
      from companies;
"""


# ---------- reading ----------

def exists(conn: psycopg.Connection, inst_id: str) -> bool:
    return conn.execute("select 1 from institutions where inst_id = %s", (inst_id,)).fetchone() is not None


def _known(conn: psycopg.Connection, inst_id: str) -> str:
    inst_id = inst_id.strip().upper()
    if not exists(conn, inst_id):
        raise OpsError(f"등록되지 않은 기관이에요: {inst_id}. inst list로 확인해 주세요.")
    return inst_id


def name_on(conn: psycopg.Connection, inst_id: str, day: dt.date) -> str | None:
    row = conn.execute("select name from institution_profiles where inst_id = %s and effective_from <= %s"
                       " order by effective_from desc, id desc limit 1", (inst_id, day)).fetchone()
    return row[0] if row else None


def roles_on(conn: psycopg.Connection, inst_id: str, day: dt.date) -> set[str]:
    """The roles switched on for the institution on `day` (each role's last row up to that day)."""
    return {r for r, on in conn.execute(
        "select distinct on (role) role, active from institution_roles where inst_id = %s and effective_from <= %s"
        " order by role, effective_from desc, id desc", (inst_id, day)) if on}


def ids_on(conn: psycopg.Connection, inst_id: str, day: dt.date) -> dict[str, str]:
    """The institution's identifiers on `day`: each scheme's last row up to that day."""
    return dict(conn.execute(
        "select distinct on (scheme) scheme, value from institution_ids where inst_id = %s and effective_from <= %s"
        " order by scheme, effective_from desc, id desc", (inst_id, day)).fetchall())


def find_by_id(conn: psycopg.Connection, scheme: str, value: str, day: dt.date | None = None) -> str | None:
    """The institution whose current `scheme` identifier is `value` (one at most: add_id keeps it so)."""
    day = day or dt.date.max
    row = conn.execute(
        "select inst_id from (select distinct on (inst_id) inst_id, value from institution_ids"
        "  where scheme = %s and effective_from <= %s order by inst_id, effective_from desc, id desc) t"
        " where value = %s order by inst_id limit 1", (scheme, day, value)).fetchone()
    return row[0] if row else None


def issuer_on(conn: psycopg.Connection, symbol: str, day: dt.date) -> str | None:
    row = conn.execute("select inst_id from instrument_issuers where symbol = %s and effective_from <= %s"
                       " order by effective_from desc, id desc limit 1", (symbol, day)).fetchone()
    return row[0] if row else None


def company_institution(conn: psycopg.Connection, company_id: str, day: dt.date | None = None) -> str | None:
    row = conn.execute("select inst_id from company_institutions where company_id = %s and effective_from <= %s"
                       " order by effective_from desc, id desc limit 1", (company_id, day or dt.date.max)).fetchone()
    return row[0] if row else None


def listing_on(conn: psycopg.Connection, inst_id: str, day: dt.date) -> tuple[str, str] | None:
    """(상장 구분, 거래코드) on `day`, or None when it is not listed then."""
    row = conn.execute("select market, stock_code, event from institution_listings where inst_id = %s"
                       " and effective_from <= %s order by effective_from desc, id desc limit 1", (inst_id, day)).fetchone()
    return (row[0], row[1]) if row and row[2] != "DELISTED" else None


def find_by_stock_code(conn: psycopg.Connection, stock_code: str, day: dt.date | None = None) -> str | None:
    """The institution listed under `stock_code` (one at most: set_listing keeps it so)."""
    row = conn.execute(
        "select inst_id from (select distinct on (inst_id) inst_id, stock_code, event from institution_listings"
        "  where effective_from <= %s order by inst_id, effective_from desc, id desc) t"
        " where stock_code = %s and event <> 'DELISTED' order by inst_id limit 1", (day or dt.date.max, stock_code)).fetchone()
    return row[0] if row else None


def section_of(ksic_code: str | None) -> str | None:
    """The KSIC 대분류 letter of a code: its own letter (C26410), else by the first two digits (26410 -> C)."""
    code = (ksic_code or "").strip().upper()
    if not KSIC_RE.match(code):
        return None
    if code[0].isalpha():
        return code[0] if code[0] in KSIC_SECTIONS else None
    div = int(code[:2])
    return next((sec for (lo, hi), sec in _DIVISIONS if lo <= div <= hi), None)


def class_for_industry(ksic_code: str | None) -> str:
    """The 상세 분류 of a 일반기업 from its 업종: B + 대분류, BZ when unknown."""
    sec = section_of(ksic_code)
    return f"B{sec}" if sec else "BZ"


def industry_on(conn: psycopg.Connection, inst_id: str, day: dt.date) -> tuple[str, str | None, str | None] | None:
    """(KSIC 코드, 업종명, 업태) on `day`, or None. 업종명 is empty for a code DART gave without a name."""
    row = conn.execute("select ksic_code, industry_name, business_type from institution_industries where inst_id = %s"
                       " and effective_from <= %s order by effective_from desc, id desc limit 1", (inst_id, day)).fetchone()
    return tuple(row) if row else None


@dataclass(frozen=True)
class InstitutionRow:
    inst_id: str
    inst_type: str
    inst_class: str
    name: str | None
    roles: tuple[str, ...]


def list_all(conn: psycopg.Connection, day: dt.date, role: str | None = None) -> list[InstitutionRow]:
    out = []
    for inst_id, inst_type, inst_class in conn.execute(
            "select inst_id, inst_type, inst_class from institutions order by inst_id"):
        roles = roles_on(conn, inst_id, day)
        if role and role not in roles:
            continue
        out.append(InstitutionRow(inst_id, inst_type, inst_class, name_on(conn, inst_id, day),
                                  tuple(r for r in ROLES if r in roles)))
    return out


# ---------- checking what is given ----------

def _clean_name(name: str) -> str:
    name = " ".join((name or "").split())
    if not name or len(name) > NAME_MAX:
        raise OpsError(f"기관명은 1~{NAME_MAX}자예요.")
    return name


def _reason(reason: str, what: str) -> str:
    if not (reason or "").strip():
        raise OpsError(f"{what} 사유를 적어 주세요.")
    return reason.strip()


def clean_id(scheme: str, value: str) -> str:
    """The identifier as stored: hyphens and spaces dropped, upper case, checked against its scheme's shape."""
    scheme = scheme.strip().upper()
    if scheme not in SCHEMES:
        raise OpsError(f"없는 식별자 종류예요: {scheme}. 고를 수 있는 것: {', '.join(SCHEMES)}")
    value = re.sub(r"[-\s]", "", value or "").upper()
    name, shape = SCHEMES[scheme]
    if not shape.match(value):
        raise OpsError(f"{name} 모양이 아니에요: {value or '(빈 값)'}")
    return value


def _check_type(inst_type: str) -> str:
    inst_type = inst_type.strip().upper()
    by_letter = {v: k for k, v in TYPES.items()}
    inst_type = by_letter.get(inst_type, inst_type)      # F/B/P/X also mean their 구분
    if inst_type not in TYPES:
        raise OpsError(f"없는 기관 구분이에요: {inst_type}. FIN(F) 금융회사, BIZ(B) 일반기업, PUB(P) 공공기관, "
                       "FOREIGN(X) 외국 기관 가운데 하나예요.")
    return inst_type


def check_class(inst_type: str, inst_class: str) -> tuple[str, str]:
    """구분 and 상세 분류 together: both must be given and the 분류 must belong to the 구분 (its first letter)."""
    inst_type = _check_type(inst_type)
    inst_class = (inst_class or "").strip().upper()
    if inst_class not in CLASSES:
        raise OpsError(f"없는 상세 분류예요: {inst_class or '(빈 값)'}. {TYPE_NAMES[inst_type]}의 상세 분류는 "
                       + ", ".join(f"{c} {n}" for c, n in CLASSES.items() if c[0] == TYPES[inst_type]) + "예요.")
    if inst_class[0] != TYPES[inst_type]:
        raise OpsError(f"상세 분류 {inst_class}({CLASSES[inst_class]})는 {TYPE_NAMES[{v: k for k, v in TYPES.items()}[inst_class[0]]]} 분류예요. "
                       f"{TYPE_NAMES[inst_type]}의 상세 분류는 "
                       + ", ".join(f"{c} {n}" for c, n in CLASSES.items() if c[0] == TYPES[inst_type]) + "예요.")
    return inst_type, inst_class


def _check_role(role: str) -> str:
    role = role.strip().upper()
    if role not in ROLES:
        raise OpsError(f"없는 역할이에요: {role}. 고를 수 있는 것: {', '.join(ROLES)}")
    return role


def next_id(conn: psycopg.Connection, inst_class: str) -> str:
    """The next id of the 상세 분류: its two letters and one more than the last number used with them.
    Callers hold the lock."""
    last = conn.execute("select max(inst_id) from institutions where left(inst_id, 2) = %s", (inst_class,)).fetchone()[0]
    n = int(last[2:]) + 1 if last else 1
    if n > 99999:
        raise OpsError(f"{CLASSES[inst_class]} 기관 ID({inst_class}00001~{inst_class}99999)를 다 썼어요.")
    return f"{inst_class}{n:05d}"


def _lock(conn: psycopg.Connection) -> None:
    """One writer of institutions at a time, so two registrations never take the same number."""
    conn.execute("select pg_advisory_xact_lock(hashtext('ministp.institutions'))")


# ---------- writing (no audit row: the public functions below write one for the whole request) ----------

def _insert_name(conn, inst_id, name, day, reason):
    conn.execute("insert into institution_profiles (inst_id, name, effective_from, reason) values (%s, %s, %s, %s)",
                 (inst_id, name, day, reason))


def _insert_role(conn, inst_id, role, active, day, reason):
    conn.execute("insert into institution_roles (inst_id, role, active, effective_from, reason)"
                 " values (%s, %s, %s, %s, %s)", (inst_id, role, active, day, reason))


def _insert_id(conn, inst_id, scheme, value, day, reason, source, load_id):
    owner = find_by_id(conn, scheme, value)
    if owner and owner != inst_id:
        raise OpsError(f"{SCHEMES[scheme][0]} {value}는 기관 {owner}의 것이에요. 한 번호는 기관 하나에만 붙어요.")
    conn.execute("insert into institution_ids (inst_id, scheme, value, source, load_id, effective_from, reason)"
                 " values (%s, %s, %s, %s, %s, %s, %s)", (inst_id, scheme, value, source, load_id, day, reason))


def _listing_event(conn, inst_id, market, stock_code) -> str:
    """The event of a new listing row: 상장 when not listed now, else 시장 이전·코드 변경 (the same is refused)."""
    now = listing_on(conn, inst_id, dt.date.max)
    if now == (market, stock_code):
        raise OpsError(f"기관 {inst_id}는 이미 {MARKETS[market]} {stock_code}예요.")
    return "TRANSFER" if now else "LISTED"


def _insert_listing(conn, inst_id, market, stock_code, event, day, reason, source, load_id):
    if event != "DELISTED":
        owner = find_by_stock_code(conn, stock_code)
        if owner and owner != inst_id:
            raise OpsError(f"거래코드 {stock_code}는 기관 {owner}의 것이에요. 한 코드는 기관 하나에만 붙어요.")
    conn.execute("insert into institution_listings (inst_id, market, stock_code, event, source, load_id,"
                 " effective_from, reason) values (%s, %s, %s, %s, %s, %s, %s, %s)",
                 (inst_id, market, stock_code, event, source, load_id, day, reason))


def _insert_industry(conn, inst_id, ksic_code, industry_name, business_type, day, reason, source, load_id):
    conn.execute("insert into institution_industries (inst_id, ksic_code, industry_name, business_type, source,"
                 " load_id, effective_from, reason) values (%s, %s, %s, %s, %s, %s, %s, %s)",
                 (inst_id, ksic_code, industry_name, business_type, source, load_id, day, reason))


def _insert_issuer(conn, symbol, inst_id, day, reason):
    conn.execute("insert into instrument_issuers (symbol, inst_id, effective_from, reason) values (%s, %s, %s, %s)",
                 (symbol, inst_id, day, reason))


def _register(conn, inst_type, inst_class, name, roles, day, reason, ids, source, load_id) -> str:
    _lock(conn)
    inst_id = next_id(conn, inst_class)
    conn.execute("insert into institutions (inst_id, inst_type, inst_class) values (%s, %s, %s)",
                 (inst_id, inst_type, inst_class))
    _insert_name(conn, inst_id, name, day, reason)
    for role in roles:
        _insert_role(conn, inst_id, role, True, day, reason)
    for scheme, value in ids.items():
        _insert_id(conn, inst_id, scheme, value, day, reason, source, load_id)
    return inst_id


# ---------- the commands (`inst ...`, STP-4700) ----------

def add(conn: psycopg.Connection, inst_type: str, inst_class: str, name: str, role: str, effective_from: dt.date,
        reason: str = "기관 등록", *, ids: dict[str, str] | None = None) -> str:
    """Register an institution with its 구분 and 상세 분류 (both, and they must agree: the id is made of them), name and
    first role (and any identifiers). Returns its new id."""
    (inst_type, inst_class), name, role = check_class(inst_type, inst_class), _clean_name(name), _check_role(role)
    if role == "OWN":
        raise OpsError("우리 법인은 법인 등록(company add)이 기관을 함께 만들어요.")
    ids = {s.strip().upper(): clean_id(s, v) for s, v in (ids or {}).items()}
    with conn.transaction():
        inst_id = _register(conn, inst_type, inst_class, name, [role], effective_from, _reason(reason, "기관 등록"),
                            ids, "MANUAL", None)
        audit.record(conn, "INST_ADD", target=inst_id,
                     detail={"inst_type": inst_type, "inst_class": inst_class, "name": name, "role": role, "ids": ids,
                             "effective_from": effective_from})
    return inst_id


def add_for_company(conn: psycopg.Connection, company_id: str, name: str, effective_from: dt.date) -> str:
    """The institution of a company of ours (일반기업 업종 미분류 BZ, role 우리 법인), linked to it. Called inside
    company add. Its 업종 and 상장 come afterwards as history (`set_industry`, `set_listing`); the id stays BZ."""
    name = _clean_name(name)
    inst_id = _register(conn, "BIZ", "BZ", name, ["OWN"], effective_from, "법인 등록", {}, "MANUAL", None)
    conn.execute("insert into company_institutions (company_id, inst_id, effective_from, reason)"
                 " values (%s, %s, %s, '법인 등록')", (company_id, inst_id, effective_from))
    return inst_id      # no audit row of its own: the COMPANY_ADD row of the same request covers it


def set_name(conn: psycopg.Connection, inst_id: str, name: str, effective_from: dt.date, reason: str) -> None:
    inst_id, name, reason = _known(conn, inst_id), _clean_name(name), _reason(reason, "기관 정보를 바꾸는")
    last = conn.execute("select name, effective_from from institution_profiles where inst_id = %s"
                        " order by effective_from desc, id desc limit 1", (inst_id,)).fetchone()
    if last and last[0] == name:
        raise OpsError(f"기관 {inst_id}의 이름은 이미 {name}이에요.")
    if last and effective_from < last[1]:
        raise OpsError(f"적용 시작일이 지금 이름의 시작일({last[1]})보다 빨라요.")
    with conn.transaction():
        _insert_name(conn, inst_id, name, effective_from, reason)
        audit.record(conn, "INST_PROFILE", target=inst_id,
                     detail={"name": name, "from": last[0] if last else None, "effective_from": effective_from,
                             "reason": reason})


def set_role(conn: psycopg.Connection, inst_id: str, role: str, active: bool, effective_from: dt.date,
             reason: str) -> None:
    """Switch one role on or off from `effective_from`."""
    inst_id, role, reason = _known(conn, inst_id), _check_role(role), _reason(reason, "역할을 바꾸는")
    if role == "OWN":
        raise OpsError("우리 법인 역할은 법인과 함께 정해져요. 바꿀 수 없어요.")
    last = conn.execute("select active, effective_from from institution_roles where inst_id = %s and role = %s"
                        " order by effective_from desc, id desc limit 1", (inst_id, role)).fetchone()
    if (last[0] if last else False) == active:
        raise OpsError(f"기관 {inst_id}의 {ROLES[role]} 역할은 이미 {'켜져' if active else '꺼져'} 있어요.")
    if last and effective_from < last[1]:
        raise OpsError(f"적용 시작일이 지금 역할의 시작일({last[1]})보다 빨라요.")
    with conn.transaction():
        _insert_role(conn, inst_id, role, active, effective_from, reason)
        audit.record(conn, "INST_ROLE", target=inst_id,
                     detail={"role": role, "active": active, "effective_from": effective_from, "reason": reason})


def add_id(conn: psycopg.Connection, inst_id: str, scheme: str, value: str, effective_from: dt.date, reason: str,
           *, source: str = "MANUAL", load_id: int | None = None) -> None:
    """Add (or replace from `effective_from`) one identifier. A value belongs to one institution at a time."""
    inst_id, reason = _known(conn, inst_id), _reason(reason, "식별자를 넣는")
    scheme = scheme.strip().upper()
    value = clean_id(scheme, value)
    last = conn.execute("select value, effective_from from institution_ids where inst_id = %s and scheme = %s"
                        " order by effective_from desc, id desc limit 1", (inst_id, scheme)).fetchone()
    if last and last[0] == value:
        raise OpsError(f"기관 {inst_id}의 {SCHEMES[scheme][0]}은 이미 {value}예요.")
    if last and effective_from < last[1]:
        raise OpsError(f"적용 시작일이 지금 값의 시작일({last[1]})보다 빨라요.")
    with conn.transaction():
        _insert_id(conn, inst_id, scheme, value, effective_from, reason, source, load_id)
        audit.record(conn, "INST_ID", target=inst_id,
                     detail={"scheme": scheme, "value": value, "from": last[0] if last else None,
                             "source": source, "effective_from": effective_from, "reason": reason})


def set_listing(conn: psycopg.Connection, inst_id: str, market: str | None, stock_code: str | None,
                effective_from: dt.date, reason: str, *, source: str = "MANUAL", load_id: int | None = None) -> str:
    """상장 시장과 거래코드 from `effective_from`, or delisted (market and code None). The event is decided here:
    상장 (not listed now), 시장 이전·코드 변경 (listed, something differs), 상장 폐지. The code is the share's
    `instruments.symbol` (005930), so a registered instrument with that code is this institution's. Returns the event."""
    inst_id, reason = _known(conn, inst_id), _reason(reason, "상장 정보를 바꾸는")
    last = conn.execute("select market, stock_code, event, effective_from from institution_listings"
                        " where inst_id = %s order by effective_from desc, id desc limit 1", (inst_id,)).fetchone()
    if market is None and stock_code is None:
        if not (last and last[2] != "DELISTED"):
            raise OpsError(f"기관 {inst_id}는 상장돼 있지 않아요.")
        market, stock_code, event = last[0], last[1], "DELISTED"
    else:
        market = (market or "").strip().upper()
        if market not in MARKETS:
            raise OpsError(f"없는 상장 시장이에요: {market or '(빈 값)'}. {', '.join(f'{k} {v}' for k, v in MARKETS.items())}")
        stock_code = (stock_code or "").strip().upper()
        if not STOCK_CODE_RE.match(stock_code):
            raise OpsError(f"거래코드는 영문·숫자 6자리예요 (예 005930): {stock_code or '(빈 값)'}")
        event = _listing_event(conn, inst_id, market, stock_code)
    if last and effective_from < last[3]:
        raise OpsError(f"적용 시작일이 지금 상장 정보의 시작일({last[3]})보다 빨라요.")
    with conn.transaction():
        _insert_listing(conn, inst_id, market, stock_code, event, effective_from, reason, source, load_id)
        audit.record(conn, "INST_LISTING", target=inst_id,
                     detail={"market": market, "stock_code": stock_code, "event": event, "source": source,
                             "effective_from": effective_from, "reason": reason})
    return event


def set_industry(conn: psycopg.Connection, inst_id: str, ksic_code: str, industry_name: str,
                 effective_from: dt.date, reason: str, *, business_type: str | None = None,
                 source: str = "MANUAL", load_id: int | None = None) -> None:
    """업종 (KSIC 코드와 업종명) and an optional 업태 from `effective_from`, a new row of the history."""
    inst_id, reason = _known(conn, inst_id), _reason(reason, "업종을 넣는")
    ksic_code = (ksic_code or "").strip().upper()
    if not KSIC_RE.match(ksic_code):
        raise OpsError(f"업종 코드는 한국표준산업분류(KSIC) 2~5자리예요 (예 26410, 대분류 글자를 붙여 C26410도 돼요): "
                       f"{ksic_code or '(빈 값)'}")
    industry_name = " ".join((industry_name or "").split())
    if not industry_name or len(industry_name) > NAME_MAX:
        raise OpsError(f"업종명은 1~{NAME_MAX}자예요.")
    if section_of(ksic_code) is None:
        raise OpsError(f"업종 코드 {ksic_code}의 대분류를 찾지 못했어요. KSIC 코드를 확인해 주세요.")
    business_type = " ".join((business_type or "").split()) or None
    if business_type and len(business_type) > NAME_MAX:
        raise OpsError(f"업태는 {NAME_MAX}자 이하예요.")
    last = conn.execute("select ksic_code, industry_name, business_type, effective_from from institution_industries"
                        " where inst_id = %s order by effective_from desc, id desc limit 1", (inst_id,)).fetchone()
    if last and tuple(last[:3]) == (ksic_code, industry_name, business_type):
        raise OpsError(f"기관 {inst_id}의 업종은 이미 {ksic_code} {industry_name}이에요.")
    if last and effective_from < last[3]:
        raise OpsError(f"적용 시작일이 지금 업종의 시작일({last[3]})보다 빨라요.")
    with conn.transaction():
        _insert_industry(conn, inst_id, ksic_code, industry_name, business_type, effective_from, reason, source,
                         load_id)
        audit.record(conn, "INST_INDUSTRY", target=inst_id,
                     detail={"ksic_code": ksic_code, "industry_name": industry_name, "business_type": business_type,
                             "from": last[0] if last else None, "source": source,
                             "effective_from": effective_from, "reason": reason})


def link_issuer(conn: psycopg.Connection, symbol: str, inst_id: str, effective_from: dt.date, reason: str) -> None:
    """Point a registered instrument at the institution behind it: a stock at its issuer (발행사 역할), an ETF at
    its asset manager (운용사 역할)."""
    inst_id, reason = _known(conn, inst_id), _reason(reason, "종목을 연결하는")
    symbol = symbol.strip()
    row = conn.execute("select asset_type from instruments where symbol = %s", (symbol,)).fetchone()
    if row is None:
        raise OpsError(f"등록되지 않은 종목이에요: {symbol}")
    need = "ASSET_MANAGER" if row[0] == "ETF" else "ISSUER"
    if need not in roles_on(conn, inst_id, effective_from):
        raise OpsError(f"{symbol}은 {'ETF라 운용사' if need == 'ASSET_MANAGER' else '주식이라 발행사'} 역할이 켜진 "
                       f"기관에 연결해요. 기관 {inst_id}에 먼저 그 역할을 지정해 주세요.")
    last = conn.execute("select inst_id, effective_from from instrument_issuers where symbol = %s"
                        " order by effective_from desc, id desc limit 1", (symbol,)).fetchone()
    if last and last[0] == inst_id:
        raise OpsError(f"{symbol}은 이미 기관 {inst_id}에 연결돼 있어요.")
    if last and effective_from < last[1]:
        raise OpsError(f"적용 시작일이 지금 연결의 시작일({last[1]})보다 빨라요.")
    with conn.transaction():
        _insert_issuer(conn, symbol, inst_id, effective_from, reason)
        audit.record(conn, "INST_LINK", target=inst_id,
                     detail={"symbol": symbol, "from": last[0] if last else None, "effective_from": effective_from,
                             "reason": reason})


def follow_company_name(conn: psycopg.Connection, company_id: str, name: str, effective_from: dt.date) -> None:
    """A company of ours renamed in its 법인 정보: its institution takes the same name from the same day."""
    inst_id = company_institution(conn, company_id)
    if inst_id is None:
        return
    last = conn.execute("select name, effective_from from institution_profiles where inst_id = %s"
                        " order by effective_from desc, id desc limit 1", (inst_id,)).fetchone()
    if last and (last[0] == name or effective_from < last[1]):
        return
    _insert_name(conn, inst_id, name, effective_from, "법인 정보 변경")


# ======================================================================================================
# 외부 적재 (R-114): DART 고유번호 파일과 금융위원회 금융회사기본정보
#
# Same shape as the market master (R-90): `fetch` keeps the files exactly as received in a folder per day with
# their SHA-256; `stage` reads them back (refusing a file whose hash changed), compares them with the database and
# stores the differences as a load with its items — nothing else is written; `apply` writes the stored items in one
# transaction; `discard` ends a load without writing. A load ends once (`institution_load_ends`).
# The keys stay in the PC's environment (MINISTP_DART_KEY, MINISTP_DATA_GO_KEY), never in the database or a file.
# ======================================================================================================

DART_URL = "https://opendart.fss.or.kr/api/corpCode.xml"
DART_COMPANY_URL = "https://opendart.fss.or.kr/api/company.json"     # 기업개황: 업종 코드와 상장 시장
FSC_URL = "https://apis.data.go.kr/1160100/service/GetFnCoBasiInfoService/getFnCoOutl"
KEY_ENV = {"DART": "MINISTP_DART_KEY", "FSC": "MINISTP_DATA_GO_KEY"}
SOURCE_NAMES = {"DART": "DART 고유번호", "FSC": "금융위 금융회사기본정보"}
MAX_BYTES = 50_000_000
FSC_PAGE_ROWS = 1000
FSC_MAX_PAGES = 50


class LoadError(OpsError):
    pass


@dataclass(frozen=True)
class DartCorp:
    corp_code: str
    name: str
    stock_code: str      # empty for unlisted companies


@dataclass(frozen=True)
class DartCompany:
    corp_code: str
    market: str | None       # KOSPI, KOSDAQ, KONEX from corp_cls; None for 기타 (unlisted)
    ksic_code: str | None    # induty_code, digits only


@dataclass(frozen=True)
class FscCompany:
    name: str
    crno: str | None
    bzno: str | None
    fss_no: str | None
    bank_code: str | None


def parse_dart(data: bytes) -> list[DartCorp]:
    """DART's corpCode.xml zip: one <list> per company (corp_code, corp_name, stock_code, modify_date)."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            names = [n for n in z.namelist() if n.lower().endswith(".xml")]
            if not names:
                raise LoadError(f"DART 파일 안에 XML이 없어요: {z.namelist()}")
            xml = z.read(names[0])
    except zipfile.BadZipFile:
        raise LoadError(f"DART 파일이 zip이 아니에요 (앞부분: {data[:120]!r}). 키가 맞는지 확인해 주세요.") from None
    if len(xml) > MAX_BYTES:
        raise LoadError("DART XML이 너무 커요.")
    root = ET.fromstring(xml)
    out = []
    for el in root.iter("list"):
        code = (el.findtext("corp_code") or "").strip()
        name = " ".join((el.findtext("corp_name") or "").split())
        stock = (el.findtext("stock_code") or "").strip()
        if not re.fullmatch(r"[0-9]{8}", code) or not name:
            raise LoadError(f"DART 파일의 줄 모양이 예상과 달라요: corp_code={code!r}, corp_name={name!r}")
        out.append(DartCorp(code, name, stock))
    if not out:
        raise LoadError("DART 파일에 회사가 하나도 없어요.")
    return out


def parse_dart_company(data: bytes) -> DartCompany | None:
    """One 기업개황 answer (company.json). None when DART has no such company (status 013)."""
    try:
        doc = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise LoadError(f"DART 기업개황 응답이 JSON이 아니에요 (앞부분: {data[:120]!r}).") from None
    status = str(doc.get("status", ""))
    if status == "013":
        return None
    if status != "000":
        raise LoadError(f"DART 기업개황 응답 오류: {status} {doc.get('message', '')}")
    code = str(doc.get("corp_code") or "").strip()
    if not re.fullmatch(r"[0-9]{8}", code):
        raise LoadError(f"DART 기업개황의 고유번호 모양이 예상과 달라요: {code!r}")
    ksic = str(doc.get("induty_code") or "").strip().upper()
    return DartCompany(code, DART_CORP_CLS.get(str(doc.get("corp_cls") or "").strip().upper()),
                       ksic if KSIC_RE.match(ksic) else None)


def _digits(v, n: int | None = None) -> str | None:
    v = re.sub(r"\D", "", str(v or ""))
    if not v or (n and len(v) != n) or set(v) == {"0"}:
        return None
    return v


def parse_fsc_page(data: bytes) -> tuple[list[FscCompany], int]:
    """One page of getFnCoOutl as JSON: (companies, totalCount). Field names from the data.go.kr page (R-114);
    the first real fetch on the PC confirms them."""
    try:
        doc = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise LoadError(f"금융위 응답이 JSON이 아니에요 (앞부분: {data[:160]!r}). 키가 맞는지 확인해 주세요.") from None
    resp = doc.get("response", doc)
    header = resp.get("header", {})
    if header.get("resultCode") not in (None, "00", "0", 0):
        raise LoadError(f"금융위 응답 오류: {header.get('resultCode')} {header.get('resultMsg')}")
    body = resp.get("body", {})
    items = (body.get("items") or {})
    items = items.get("item", []) if isinstance(items, dict) else items
    if isinstance(items, dict):
        items = [items]
    out = []
    for it in items:
        name = " ".join(str(it.get("fncoNm") or "").split())
        if not name:
            raise LoadError(f"금융위 응답에 금융회사명(fncoNm)이 없는 줄이 있어요: {sorted(it)[:8]}")
        out.append(FscCompany(name, _digits(it.get("crno"), 13), _digits(it.get("bzno"), 10),
                              _digits(it.get("fssCorpUnqNo")), _digits(it.get("mntrFcnFncoCd"), 3)))
    return out, int(body.get("totalCount") or len(out))


def urllib_download(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=120) as resp:     # normal TLS verification
        data = resp.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise LoadError(f"받은 파일이 {MAX_BYTES:,}바이트보다 커요.")
    return data


def default_dir(environ) -> Path:
    return Path(environ.get("MINISTP_INSTITUTION_DIR") or Path("data") / "institutions")


def _hidden(text: str, key: str) -> str:
    return text.replace(key, "***").replace(urllib.parse.quote(key, safe=""), "***")


@dataclass(frozen=True)
class FetchResult:
    folder: Path
    rows: int
    sha256: str
    changed: bool


def _sha_of(parts: list[bytes]) -> str:
    h = hashlib.sha256()
    for p in parts:
        h.update(hashlib.sha256(p).digest())
    return h.hexdigest() if len(parts) > 1 else hashlib.sha256(parts[0]).hexdigest()


def fetch(source: str, root: Path, day: dt.date, now: dt.datetime, key: str,
          download: Callable[[str], bytes] = urllib_download, stock_codes: tuple[str, ...] = ()) -> FetchResult:
    """Download one source and keep it under root/<source>/<day>/ as received (pages for FSC), with a manifest.
    For DART, the 기업개황 (업종 코드, 상장 시장) of the companies behind `stock_codes` (our registered stocks) comes
    too, one small file each: the whole list would be thousands of calls."""
    source = source.upper()
    if source not in SOURCE_NAMES:
        raise LoadError(f"출처는 DART 또는 FSC예요: {source}")
    if not key:
        raise LoadError(f"{SOURCE_NAMES[source]} 키가 없어요. 이 PC의 환경변수 {KEY_ENV[source]}에 넣어 주세요.")
    try:
        if source == "DART":
            q = urllib.parse.quote(key, safe="")
            parts, names = [download(f"{DART_URL}?crtfc_key={q}")], ["corpCode.zip"]
            corps = parse_dart(parts[0])
            rows = len(corps)
            by_stock = {c.stock_code: c.corp_code for c in corps if c.stock_code}
            for corp in sorted({by_stock[c] for c in stock_codes if c in by_stock}):
                data = download(f"{DART_COMPANY_URL}?crtfc_key={q}&corp_code={corp}")
                parse_dart_company(data)
                parts.append(data)
                names.append(f"company-{corp}.json")
        else:
            parts, rows, total = [], 0, None
            for page in range(1, FSC_MAX_PAGES + 1):
                q = urllib.parse.urlencode({"serviceKey": key, "pageNo": page, "numOfRows": FSC_PAGE_ROWS,
                                            "resultType": "json"})
                data = download(f"{FSC_URL}?{q}")
                got, total = parse_fsc_page(data)
                parts.append(data)
                rows += len(got)
                if not got or rows >= total:
                    break
            names = [f"page-{i:03d}.json" for i in range(1, len(parts) + 1)]
            if total is not None and rows < total:
                raise LoadError(f"금융위 목록을 {FSC_MAX_PAGES}쪽까지 받았는데 {rows}/{total}건이에요. 저장하지 않았어요.")
    except LoadError as e:
        raise LoadError(_hidden(str(e), key)) from None
    except Exception as e:      # network errors carry the URL, and the URL carries the key
        raise LoadError(f"{SOURCE_NAMES[source]}를 받지 못했어요: {_hidden(str(e), key)}") from None

    folder = root / source.lower() / day.isoformat()
    folder.mkdir(parents=True, exist_ok=True)
    sha = _sha_of(parts)
    manifest_path = folder / "manifest.json"
    old = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else None
    if old and old["sha256"] == sha:
        return FetchResult(folder, rows, sha, changed=False)
    if old:   # same day, new content: keep the earlier files next to the new ones
        stamp = dt.datetime.fromisoformat(old["fetched_at"]).strftime("%H%M%S")
        for name in old["files"]:
            if (folder / name).exists():
                (folder / name).replace(folder / f"{name}.{stamp}")
    for name, data in zip(names, parts):
        (folder / name).write_bytes(data)
    manifest = {"source": source, "date": day.isoformat(), "fetched_at": now.isoformat(timespec="seconds"),
                "url": DART_URL if source == "DART" else FSC_URL, "rows": rows, "sha256": sha,
                "files": {n: hashlib.sha256(d).hexdigest() for n, d in zip(names, parts)},
                "history": (old.get("history", []) + [{k: old[k] for k in ("fetched_at", "sha256", "rows")}])
                if old else []}
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return FetchResult(folder, rows, sha, changed=True)


@dataclass(frozen=True)
class Kept:
    source: str
    day: dt.date
    fetched_at: dt.datetime
    sha256: str
    parts: list[bytes]


def kept_days(root: Path, source: str) -> list[dt.date]:
    base = root / source.lower()
    if not base.is_dir():
        return []
    return sorted(dt.date.fromisoformat(p.name) for p in base.iterdir()
                  if re.fullmatch(r"\d{4}-\d{2}-\d{2}", p.name) and (p / "manifest.json").exists())


def read_kept(root: Path, source: str, day: dt.date | None = None) -> Kept:
    """The files of `day` (the last kept day when not given), refusing any whose bytes changed since fetch."""
    source = source.upper()
    days = kept_days(root, source)
    if not days:
        raise LoadError(f"받아 둔 {SOURCE_NAMES.get(source, source)} 파일이 없어요. 먼저 inst fetch {source.lower()}로 받아 주세요.")
    day = day or days[-1]
    folder = root / source.lower() / day.isoformat()
    if not (folder / "manifest.json").exists():
        raise LoadError(f"{day}에 받아 둔 {SOURCE_NAMES[source]} 파일이 없어요. 받아 둔 날: {', '.join(map(str, days))}")
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    parts = []
    for name, sha in manifest["files"].items():
        data = (folder / name).read_bytes()
        if hashlib.sha256(data).hexdigest() != sha:
            raise LoadError(f"{folder / name}의 내용이 받은 뒤 바뀌었어요 (SHA-256 불일치). 다시 받아 주세요.")
        parts.append(data)
    return Kept(source, day, dt.datetime.fromisoformat(manifest["fetched_at"]), manifest["sha256"], parts)


# ---------- comparing ----------

def norm_name(name: str | None) -> str:
    """Names compared without the company-form marks and spaces: 삼성전자㈜ = 삼성전자 주식회사 = (주)삼성전자."""
    s = re.sub(r"주식회사|\(주\)|㈜|\(유\)|유한회사|\s", "", name or "")
    return s.upper()


@dataclass
class Item:
    kind: str                 # NEW | CHANGE | UNMATCHED
    inst_id: str | None
    subject: str
    field: str
    before: str | None
    after: str | None
    note: str
    payload: dict


def diff_dart(conn: psycopg.Connection, corps: list[DartCorp], day: dt.date,
              companies: dict[str, DartCompany] | None = None) -> list[Item]:
    """For every registered instrument: is its issuer here, with DART's number, name, 상장 시장 and 업종?
    (ETFs are not in DART.) A new issuer's id takes the 대분류 of its 업종 (BZ without one). A 금융 및 보험업 company
    is left to a person: whether it is a 금융회사 (F) or a 일반기업 (BK) decides an id that never changes."""
    companies = companies or {}
    by_stock = {c.stock_code: c for c in corps if c.stock_code}
    items: list[Item] = []
    planned: dict[str, str] = {}        # corp_code -> the symbol of the NEW item that will create it
    for symbol, sname, asset, market in conn.execute(
            "select symbol, name, asset_type, market from instruments order by symbol").fetchall():
        linked = issuer_on(conn, symbol, dt.date.max)
        if asset == "ETF":
            if linked is None:
                items.append(Item("UNMATCHED", None, f"{sname} ({symbol})", "발행사", None, None,
                                  "ETF는 DART 목록에 없어요. 운용사를 기관 정보 화면에서 연결해요", {}))
            continue
        corp = by_stock.get(symbol)
        co = companies.get(corp.corp_code) if corp else None
        if co and co.market:
            market = co.market
        if corp is None:
            if linked is None:
                items.append(Item("UNMATCHED", None, f"{sname} ({symbol})", "발행사", None, None,
                                  "DART 상장사 목록에 이 종목코드가 없어요", {}))
            continue
        if linked is None:
            known = find_by_id(conn, "DART", corp.corp_code)
            if known:
                items.append(Item("CHANGE", known, name_on(conn, known, dt.date.max) or known, "발행 종목 연결",
                                  None, symbol, "DART 번호가 같은 기관에 종목을 연결", {"op": "link", "symbol": symbol}))
            elif corp.corp_code in planned:
                items.append(Item("CHANGE", None, corp.name, "발행 종목 연결", None, symbol,
                                  f"위 신규 기관({planned[corp.corp_code]}과 같은 회사)에 연결",
                                  {"op": "link_new", "dart": corp.corp_code, "symbol": symbol}))
            elif co and section_of(co.ksic_code) == "K":
                items.append(Item("UNMATCHED", None, f"{corp.name} ({symbol})", "발행사", None, corp.corp_code,
                                  f"금융 및 보험업(KSIC {co.ksic_code})이에요. 금융회사(F)인지 일반기업(BK)인지 정해 "
                                  "직접 등록하고 종목을 연결해 주세요. 다음 적재가 번호·상장·업종을 채워요", {}))
            else:
                planned[corp.corp_code] = symbol
                inst_class = class_for_industry(co.ksic_code if co else None)
                payload = {"op": "new", "inst_type": "BIZ", "inst_class": inst_class, "name": corp.name,
                           "role": "ISSUER", "ids": {"DART": corp.corp_code}, "symbol": symbol,
                           "listing": {"market": market, "stock_code": symbol}}
                if co and co.ksic_code:
                    payload["industry"] = {"ksic_code": co.ksic_code}
                items.append(Item("NEW", None, corp.name, f"기관({inst_class} {CLASSES[inst_class]}) + 발행사 역할"
                                  " + DART 고유번호 + 상장 정보" + (" + 업종" if co and co.ksic_code else "")
                                  + " + 종목 연결", None, corp.corp_code,
                                  f"등록 종목 {symbol}의 발행사, {MARKETS.get(market, market)} {symbol}"
                                  + (f", 업종 {co.ksic_code}" if co and co.ksic_code else ", 업종 모름(기업개황 없음)"),
                                  payload))
            continue
        ids, name = ids_on(conn, linked, dt.date.max), name_on(conn, linked, dt.date.max)
        have = ids.get("DART")
        if have is None:
            owner = find_by_id(conn, "DART", corp.corp_code)
            if owner and owner != linked:
                items.append(Item("UNMATCHED", linked, name or linked, "DART 고유번호", None, corp.corp_code,
                                  f"이 번호는 기관 {owner}의 것이에요. 종목 연결을 확인해 주세요", {}))
            else:
                items.append(Item("CHANGE", linked, name or linked, "DART 고유번호", None, corp.corp_code,
                                  "식별자 추가", {"op": "id", "scheme": "DART", "value": corp.corp_code}))
        elif have != corp.corp_code:
            items.append(Item("UNMATCHED", linked, name or linked, "DART 고유번호", have, corp.corp_code,
                              "연결된 발행사의 DART 번호가 달라요. 종목 연결을 확인해 주세요", {}))
            continue
        if norm_name(name) != norm_name(corp.name):
            items.append(Item("CHANGE", linked, name or linked, "기관명", name, corp.name, "이름 이력 추가",
                              {"op": "name", "name": corp.name}))
        if "ISSUER" not in roles_on(conn, linked, dt.date.max):
            items.append(Item("CHANGE", linked, name or linked, "역할", None, ROLES["ISSUER"], "발행사 역할 켬",
                              {"op": "role", "role": "ISSUER"}))
        listed = listing_on(conn, linked, dt.date.max)
        if listed != (market, symbol):
            owner = find_by_stock_code(conn, symbol)
            if owner and owner != linked:
                items.append(Item("UNMATCHED", linked, name or linked, "상장 정보", None, f"{MARKETS[market]} {symbol}",
                                  f"이 거래코드는 기관 {owner}의 것이에요. 종목 연결을 확인해 주세요", {}))
            else:
                items.append(Item("CHANGE", linked, name or linked, "상장 정보",
                                  f"{MARKETS.get(listed[0], listed[0])} {listed[1]}" if listed else None,
                                  f"{MARKETS[market]} {symbol}",
                                  "시장 이전·코드 변경" if listed else "상장 이력 추가",
                                  {"op": "listing", "market": market, "stock_code": symbol}))
        if co and co.ksic_code:
            have = industry_on(conn, linked, dt.date.max)
            digits = have[0].lstrip("ABCDEFGHIJKLMNOPQRSTUVWXYZ") if have else ""
            if not (digits.startswith(co.ksic_code) or co.ksic_code.startswith(digits or "-")):   # 26410 ~ 264
                items.append(Item("CHANGE", linked, name or linked, "업종", have[0] if have else None, co.ksic_code,
                                  "업종 이력 추가 (DART 기업개황)", {"op": "industry", "ksic_code": co.ksic_code}))
    return items


def diff_fsc(conn: psycopg.Connection, cos: list[FscCompany], day: dt.date) -> list[Item]:
    """For every 금융회사 we registered: find it in the FSC list (by 법인등록번호, else by name) and add the numbers
    we do not have yet. Companies we did not register are not added: register the ones you deal with first."""
    by_crno = {c.crno: c for c in cos if c.crno}
    by_name: dict[str, list[FscCompany]] = {}
    for c in cos:
        by_name.setdefault(norm_name(c.name), []).append(c)
    items: list[Item] = []
    for inst_id, in conn.execute("select inst_id from institutions where inst_type = 'FIN' order by inst_id").fetchall():
        ids, name = ids_on(conn, inst_id, dt.date.max), name_on(conn, inst_id, dt.date.max) or inst_id
        co = by_crno.get(ids.get("CRNO"))
        if co is None:
            same = by_name.get(norm_name(name), [])
            if len(same) != 1:
                items.append(Item("UNMATCHED", inst_id, name, "금융위 목록", None, None,
                                  "같은 이름이 여러 곳이에요. 법인등록번호를 직접 넣어 주세요" if same
                                  else "금융위 목록에서 찾지 못했어요", {}))
                continue
            co = same[0]
        for scheme, value in (("CRNO", co.crno), ("BZNO", co.bzno), ("FSS", co.fss_no), ("BANK_CODE", co.bank_code)):
            if not value or ids.get(scheme) == value:
                continue
            owner = find_by_id(conn, scheme, value)
            if owner and owner != inst_id:
                items.append(Item("UNMATCHED", inst_id, name, SCHEMES[scheme][0], ids.get(scheme), value,
                                  f"이 번호는 기관 {owner}의 것이에요", {}))
                continue
            items.append(Item("CHANGE", inst_id, name, SCHEMES[scheme][0], ids.get(scheme), value,
                              "식별자 추가" if scheme not in ids else "값이 바뀌었어요",
                              {"op": "id", "scheme": scheme, "value": value}))
        if norm_name(co.name) != norm_name(name):
            items.append(Item("CHANGE", inst_id, name, "기관명", name, co.name, "이름 이력 추가",
                              {"op": "name", "name": co.name}))
    return items


# ---------- the load: stage, apply, discard ----------

def open_load(conn: psycopg.Connection, source: str) -> int | None:
    row = conn.execute("select load_id from institution_loads_v where source = %s and status = 'PREVIEW'"
                       " order by load_id desc limit 1", (source,)).fetchone()
    return row[0] if row else None


def stage(conn: psycopg.Connection, kept: Kept, today: dt.date) -> tuple[int | None, list[Item]]:
    """Store the differences between the kept files and the database as a load. Nothing else is written.
    Returns (load id, items); no load is stored when nothing differs."""
    if (pending := open_load(conn, kept.source)) is not None:
        raise LoadError(f"차이 확인 중인 {SOURCE_NAMES[kept.source]} 적재 {pending}번이 있어요. "
                        f"inst apply {pending} 또는 inst discard {pending} \"사유\"로 끝낸 뒤 다시 해 주세요.")
    if kept.source == "DART":
        rows = parse_dart(kept.parts[0])
        companies = {c.corp_code: c for c in map(parse_dart_company, kept.parts[1:]) if c}
        items = diff_dart(conn, rows, today, companies)
    else:
        rows = [c for p in kept.parts for c in parse_fsc_page(p)[0]]
        items = diff_fsc(conn, rows, today)
    if not items:
        return None, []
    with conn.transaction():
        load_id = conn.execute(
            "insert into institution_loads (source, as_of, fetched_at, sha256, file_rows) values (%s, %s, %s, %s, %s)"
            " returning load_id", (kept.source, kept.day, kept.fetched_at, kept.sha256, len(rows))).fetchone()[0]
        with conn.cursor() as cur:
            cur.executemany(
                "insert into institution_load_items (load_id, item_no, kind, inst_id, subject, field, before, after,"
                " note, payload) values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                [(load_id, n, i.kind, i.inst_id, i.subject, i.field, i.before, i.after, i.note, Jsonb(i.payload))
                 for n, i in enumerate(items, 1)])
        audit.record(conn, "INST_LOAD", target=str(load_id),
                     detail={"source": kept.source, "as_of": kept.day, "sha256": kept.sha256, "rows": len(rows),
                             **{k.lower(): sum(i.kind == k for i in items) for k in ("NEW", "CHANGE", "UNMATCHED")}})
    return load_id, items


def _load_status(conn: psycopg.Connection, load_id: int) -> tuple[str, str]:
    row = conn.execute("select source, status from institution_loads_v where load_id = %s", (load_id,)).fetchone()
    if row is None:
        raise LoadError(f"없는 적재 번호예요: {load_id}")
    if row[1] != "PREVIEW":
        raise LoadError(f"적재 {load_id}번은 이미 끝났어요 ({'적용' if row[1] == 'APPLIED' else '버림'}).")
    return row


def apply(conn: psycopg.Connection, load_id: int, today: dt.date) -> dict[str, int]:
    """Write the stored items of a load in one transaction, dated today. Unmatched items are left for a person.
    Any item that no longer fits the database (someone changed it since) stops the whole load."""
    source, _ = _load_status(conn, load_id)
    items = conn.execute("select item_no, kind, inst_id, payload from institution_load_items where load_id = %s"
                         " and kind <> 'UNMATCHED' order by item_no", (load_id,)).fetchall()
    reason = f"{SOURCE_NAMES[source]} 적재 {load_id}"
    done = {"new": 0, "change": 0}
    created: dict[str, str] = {}      # DART number -> new institution id
    with conn.transaction():
        for item_no, kind, inst_id, p in items:
            try:
                op = p["op"]
                if op == "new":
                    new_id = _register(conn, p["inst_type"], p["inst_class"], p["name"], [p["role"]], today, reason,
                                       p.get("ids", {}), source, load_id)
                    if p.get("listing"):
                        _insert_listing(conn, new_id, p["listing"]["market"], p["listing"]["stock_code"], "LISTED",
                                        today, reason, source, load_id)
                    if p.get("industry"):
                        _insert_industry(conn, new_id, p["industry"]["ksic_code"], None, None, today, reason, source,
                                         load_id)
                    if p.get("ids", {}).get("DART"):
                        created[p["ids"]["DART"]] = new_id
                    if p.get("symbol"):
                        _insert_issuer(conn, p["symbol"], new_id, today, reason)
                    done["new"] += 1
                    continue
                if op == "link_new":
                    inst_id = created[p["dart"]]
                if op in ("link", "link_new"):
                    if issuer_on(conn, p["symbol"], dt.date.max) is not None:
                        raise LoadError(f"{p['symbol']}은 그 사이 다른 기관에 연결됐어요")
                    _insert_issuer(conn, p["symbol"], inst_id, today, reason)
                elif op == "id":
                    _insert_id(conn, inst_id, p["scheme"], p["value"], today, reason, source, load_id)
                elif op == "name":
                    _insert_name(conn, inst_id, _clean_name(p["name"]), today, reason)
                elif op == "role":
                    _insert_role(conn, inst_id, p["role"], True, today, reason)
                elif op == "listing":
                    _insert_listing(conn, inst_id, p["market"], p["stock_code"],
                                    _listing_event(conn, inst_id, p["market"], p["stock_code"]),
                                    today, reason, source, load_id)
                elif op == "industry":
                    have = industry_on(conn, inst_id, dt.date.max)
                    _insert_industry(conn, inst_id, p["ksic_code"], None, have[2] if have else None, today, reason,
                                     source, load_id)
                else:
                    raise LoadError(f"모르는 적용 내용: {op}")
                done["change"] += 1
            except (OpsError, KeyError, psycopg.Error) as e:
                raise LoadError(f"적재 {load_id}번 {item_no}줄을 넣지 못해서 아무것도 넣지 않았어요: {e}. "
                                "다시 받아 차이를 새로 만들어 주세요(inst discard 뒤 inst stage).") from None
        conn.execute("insert into institution_load_ends (load_id, outcome, reason, ended_by) values (%s, 'APPLIED', %s, %s)",
                     (load_id, None, audit.origin()[1]))
        audit.record(conn, "INST_LOAD_APPLY", target=str(load_id), detail={"source": source, **done})
    return done


def discard(conn: psycopg.Connection, load_id: int, reason: str) -> None:
    source, _ = _load_status(conn, load_id)
    reason = _reason(reason, "적재를 버리는")
    with conn.transaction():
        conn.execute("insert into institution_load_ends (load_id, outcome, reason, ended_by)"
                     " values (%s, 'DISCARDED', %s, %s)", (load_id, reason, audit.origin()[1]))
        audit.record(conn, "INST_LOAD_DISCARD", target=str(load_id), detail={"source": source, "reason": reason})


# ======================================================================================================
# 로고 (11/30 사용자: 기관과 종목 이름 왼쪽에 법인 로고)
#
# A logo is a picture file the person puts on the PC, never a database column and never in the repository (its
# owner's trademark; the public repository and its screenshots keep the letter badges). `inst logo` copies a file
# into the logo folder as <기관 ID>.<ext>; the screens show it left of the institution's name, and left of an
# instrument's name through the instrument's issuer (or the institution listed under that code). Without a file the
# screens keep the coloured letter badge, so nothing depends on a logo being there.
# ======================================================================================================

LOGO_TYPES = {".png": "image/png", ".svg": "image/svg+xml", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
              ".webp": "image/webp"}
LOGO_MAX_BYTES = 512_000


def logo_dir(environ) -> Path:
    return Path(environ.get("MINISTP_LOGO_DIR") or Path("data") / "logos")


def logo_file(root: Path, inst_id: str) -> Path | None:
    """The logo file of an institution in the folder, or None. Only well-formed ids are looked up."""
    inst_id = (inst_id or "").strip().upper()
    if not INST_ID_RE.match(inst_id):
        return None
    for ext in LOGO_TYPES:
        f = root / f"{inst_id}{ext}"
        if f.is_file():
            return f
    return None


SYMBOL_LOGO_RE = re.compile(r"^[0-9A-Z]{6}$")


def symbol_logo_file(root: Path, symbol: str) -> Path | None:
    """A logo kept under an instrument code in `symbols/` (`logos.fetch`, when no institution shows the
    instrument), or None. Only well-formed codes are looked up."""
    symbol = (symbol or "").strip().upper()
    if not SYMBOL_LOGO_RE.match(symbol):
        return None
    for ext in LOGO_TYPES:
        f = root / "symbols" / f"{symbol}{ext}"
        if f.is_file():
            return f
    return None


BRAND_LOGO_RE = re.compile(r"^E-[0-9A-Z]{1,15}$")     # ETF 브랜드 (KODEX, TIGER ...): brands/<브랜드>.png


def brand_logo_file(root: Path, key: str) -> Path | None:
    """The logo of an ETF brand (its 운용사's), kept as brands/<브랜드> under the key 'E-<브랜드>', or None."""
    key = (key or "").strip().upper()
    if not BRAND_LOGO_RE.match(key):
        return None
    for ext in LOGO_TYPES:
        f = root / "brands" / f"{key[2:]}{ext}"
        if f.is_file():
            return f
    return None


def etf_brand(name: str) -> str:
    """'KODEX 200' → 'KODEX', 'KoAct 배당성장액티브' → 'KOACT': the first word of an ETF's name."""
    word = (name or "").strip().split(" ", 1)[0].upper()
    return word if re.fullmatch(r"[0-9A-Z]{1,15}", word) else ""


def common_code(symbol: str, preferred) -> str:
    """우선주는 보통주 코드의 그림을 같이 써요 (005935 → 005930). `preferred`: 마스터의 우선주 구분 ('0' 보통주)."""
    pref = str(preferred or "0").strip() not in ("0", "", "False")
    return symbol[:5] + "0" if pref and len(symbol) == 6 else symbol


def any_logo_file(root: Path, key: str) -> Path | None:
    """`/logo/<key>`: an institution's logo, an instrument code's own, or an ETF brand's."""
    return logo_file(root, key) or symbol_logo_file(root, key) or brand_logo_file(root, key)


def _stems(folder: Path) -> set[str]:
    """File names (without extension) of the pictures in a folder: one listing instead of a look-up per code."""
    try:
        return {f.stem.upper() for f in folder.iterdir() if f.suffix.lower() in LOGO_TYPES and f.is_file()}
    except OSError:
        return set()


def set_logo(conn: psycopg.Connection, root: Path, inst_id: str, source: Path) -> Path:
    """Copy `source` into the logo folder as the institution's logo, replacing any earlier one."""
    inst_id = _known(conn, inst_id)
    source = Path(source)
    ext = source.suffix.lower()
    if ext not in LOGO_TYPES:
        raise OpsError(f"로고는 {', '.join(LOGO_TYPES)} 파일이에요: {source.name}")
    if not source.is_file():
        raise OpsError(f"파일이 없어요: {source}")
    data = source.read_bytes()
    if not data or len(data) > LOGO_MAX_BYTES:
        raise OpsError(f"로고 파일은 {LOGO_MAX_BYTES // 1000}KB 이하예요: {source.name} ({len(data):,}바이트)")
    root.mkdir(parents=True, exist_ok=True)
    for old in LOGO_TYPES:
        (root / f"{inst_id}{old}").unlink(missing_ok=True)
    target = root / f"{inst_id}{ext}"
    target.write_bytes(data)
    return target


def logo_map(conn: psycopg.Connection, root: Path | None, day: dt.date) -> dict:
    """For the screens: the institutions that have a logo file, and the instrument codes that show one
    (through the instrument's issuer on `day`, else the institution listed under that code)."""
    if root is None or not root.is_dir():
        return {"inst": [], "symbol": {}}
    have = sorted(i for (i,) in conn.execute("select inst_id from institutions") if logo_file(root, i))
    pics, brands = _stems(root / "symbols"), _stems(root / "brands")
    own: dict[str, str] = {}
    if pics or brands:     # 종목정보(마스터)의 종목도: 종목코드 그림(우선주는 보통주 것), ETF는 브랜드 그림
        for sym, name, group, preferred in conn.execute(
                "select symbol, name, sec_group, preferred from instrument_master_current_v where listed"):
            code = common_code(sym, preferred)
            if code in pics:
                own[sym] = code
            elif group == "EF" and etf_brand(name) in brands:
                own[sym] = "E-" + etf_brand(name)
    own |= {s: s for (s,) in conn.execute("select symbol from instruments") if s in pics}
    if not have and not own:
        return {"inst": [], "symbol": {}}
    symbol = dict(conn.execute("""
        select s.symbol, coalesce(
                 (select ii.inst_id from instrument_issuers ii where ii.symbol = s.symbol and ii.effective_from <= %(d)s
                   order by ii.effective_from desc, ii.id desc limit 1),
                 (select l.inst_id from (select distinct on (inst_id) inst_id, stock_code, event
                                           from institution_listings where effective_from <= %(d)s
                                          order by inst_id, effective_from desc, id desc) l
                   where l.stock_code = s.symbol and l.event <> 'DELISTED' limit 1)) as inst_id
          from instruments s""", {"d": day}).fetchall())
    linked = {k: v for k, v in symbol.items() if v in set(have)}
    return {"inst": have, "symbol": own | linked}     # 기관 로고가 있으면 그것, 없으면 종목코드로 받아 둔 그림
