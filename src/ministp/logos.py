"""로고 한 번에 받기 (R-113 로고): logos of our registered instruments from Logo.dev into the PC's logo folder.

The screens already show a picture left of an instrument name when the logo folder has one for its issuer
(`inst logo`). This fills that folder without a person saving files by hand:

- 대상: every registered instrument (`instruments`), or the codes given.
- 저장 이름: the institution the instrument shows (its issuer on the day, else the institution listed under its code)
  when there is one, so one picture serves every instrument of that company; otherwise the instrument code, under
  `symbols/` (`institutions.logo_map` reads both, the institution's first).
- 찾는 순서: the company's homepage domain first (a person's `--domain`, else DART 기업개황 `hm_url` when
  `MINISTP_DART_KEY` is set: the institution's DART 고유번호, else the stock code, else the exact DART name, which
  finds an unlisted 운용사), then the stock codes as Logo.dev tickers (`005930.KS` 코스피, `.KQ` 코스닥), then the
  institution's name. A domain names the company itself, so a name that two brands share does not pick the wrong
  one. An ETF alone is looked up by its institution (its own ticker names the fund, not the 운용사).
- Logo.dev 이용 조건: pictures are downloaded only through the API with a secret key (`sk_`, PC environment variable
  `MINISTP_LOGO_DEV_KEY`, never stored), never from the image CDN by a script. A successful lookup costs API credits,
  so a file already in the folder is not asked again unless `refresh`; a file a person put there (`inst logo`) is
  never replaced. Logos stay the property of their trademark owners: the folder is git-excluded and nothing here
  goes into the DB or the repository.
"""
from __future__ import annotations

import datetime as dt
import re
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import psycopg

from . import institutions as inst
from .ops import OpsError

API_URL = "https://api.logo.dev/v2/brands/logo"
KEY_ENV = "MINISTP_LOGO_DEV_KEY"
META_FILE = "logo-dev.json"          # what came from Logo.dev (key → query, etag, 받은 때): only these are refreshed
DOMAINS = "_domains"                 # in the same file: 사람이 적은 홈페이지 도메인 (key → domain), kept for later runs
DOMAIN_RE = re.compile(r"^(?=.{4,253}$)([a-z0-9-]{1,63}\.)+[a-z]{2,63}$")
SUFFIX = {"KOSPI": "KS", "KOSDAQ": "KQ"}
MASTER_LIMIT = 240                   # --master 한 번에 물어볼 곳: 로고 $0.02 × 240 ≈ 무료 크레딧 $5
SIZE = 128                           # 화면 배지는 20px 안팎: 128px png면 선명하고 작아요
PNG = b"\x89PNG\r\n\x1a\n"

# (method, url, headers) → (status, headers, body). Tests give their own.
Http = Callable[[str, dict], tuple[int, dict, bytes]]


class LogoError(OpsError):
    """Shown to the person like any other command error."""


def urllib_http(url: str, headers: dict) -> tuple[int, dict, bytes]:
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:     # normal TLS verification
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers or {}), e.read()
    except (urllib.error.URLError, OSError) as e:
        raise LogoError(f"Logo.dev에 닿지 못했어요: {e}") from None


@dataclass
class Target:
    key: str                  # 기관 ID or 종목코드: the file name in the folder
    inst_name: str | None     # the institution's name when the key is an institution
    symbols: list[tuple[str, str, str, str]] = field(default_factory=list)   # (code, name, market, asset_type)
    domain: str | None = None     # 홈페이지 도메인 (사람이 적은 것, 또는 DART 기업개황)

    def queries(self) -> list[tuple[str, str]]:
        """(kind, value) to ask Logo.dev, best first."""
        return ([("domain", self.domain)] if self.domain else []) + self._codes()

    def _codes(self) -> list[tuple[str, str]]:
        stocks = [("ticker", f"{s}.{SUFFIX[m]}") for s, _, m, t in self.symbols if t == "STOCK" and m in SUFFIX]
        named = [("name", self.inst_name)] if self.inst_name else []
        if not stocks and not named:      # ETF with no institution: its own ticker is all there is
            return [("ticker", f"{s}.{SUFFIX[m]}") for s, _, m, _ in self.symbols if m in SUFFIX]
        return stocks + named


@dataclass
class Outcome:
    target: Target
    state: str                # GOT 받음 | KEPT 이미 있음 | MISS 못 찾음 | SKIP 사람이 넣은 그림 | LATER 다음에
    query: str = ""
    note: str = ""


# ETF 브랜드 → 운용사 (DART 회사명). 브랜드 하나에 그림 하나라 ETF 1,200여 개를 열댓 곳으로 채워요.
# 표에 없는 브랜드는 --domain E-브랜드=도메인 으로 받아요.
ETF_BRANDS = {
    "KODEX": "삼성자산운용", "TIGER": "미래에셋자산운용", "ACE": "한국투자신탁운용", "RISE": "케이비자산운용",
    "SOL": "신한자산운용", "KIWOOM": "키움투자자산운용", "PLUS": "한화자산운용", "HANARO": "엔에이치아문디자산운용",
    "KOACT": "삼성액티브자산운용", "TIMEFOLIO": "타임폴리오자산운용", "1Q": "하나자산운용", "WON": "우리자산운용",
    "BNK": "비엔케이자산운용", "UNICORN": "현대자산운용", "TRUSTON": "트러스톤자산운용", "HK": "흥국자산운용",
    "DAISHIN343": "대신자산운용",
}


def targets(conn: psycopg.Connection, day: dt.date, symbols: list[str] | None = None,
            master: bool = False) -> list[Target]:
    """The registered instruments grouped by the file their logo goes into; with `master`, then every listed
    company of the 종목 마스터 (by its common stock code, most traded first) and every ETF brand."""
    wanted = [s.strip().upper() for s in symbols] if symbols else None
    rows = conn.execute("""
        select s.symbol, s.name, s.market, s.asset_type, coalesce(
                 (select ii.inst_id from instrument_issuers ii where ii.symbol = s.symbol and ii.effective_from <= %(d)s
                   order by ii.effective_from desc, ii.id desc limit 1),
                 (select l.inst_id from (select distinct on (inst_id) inst_id, stock_code, event
                                           from institution_listings where effective_from <= %(d)s
                                          order by inst_id, effective_from desc, id desc) l
                   where l.stock_code = s.symbol and l.event <> 'DELISTED' limit 1)) as inst_id
          from instruments s
         where %(w)s::text[] is null or s.symbol = any(%(w)s::text[])
         order by s.symbol""", {"d": day, "w": wanted}).fetchall()
    if wanted:
        missing = sorted(set(wanted) - {r[0] for r in rows})
        if missing:
            raise LogoError(f"등록 종목이 아니에요: {', '.join(missing)}")
    out: dict[str, Target] = {}
    for symbol, name, market, asset_type, inst_id in rows:
        if asset_type == "ETF" and not inst_id and master and inst.etf_brand(name) in ETF_BRANDS:
            continue                      # 기관이 없는 ETF는 아래 브랜드 그림으로
        key = inst_id or symbol
        t = out.get(key) or out.setdefault(key, Target(key, inst.name_on(conn, inst_id, day) if inst_id else None))
        t.symbols.append((symbol, name, market, asset_type))
    if not master or wanted:
        return list(out.values())
    covered = {s for t in out.values() for s, *_ in t.symbols}
    listed = conn.execute("""
        select m.symbol, m.name, m.market, m.sec_group, m.preferred
          from instrument_master_current_v m
          left join master_volumes v on v.symbol = m.symbol
                                    and v.load_id = (select max(load_id) from master_volumes)
         where m.listed and m.sec_group in ('ST', 'EF')
         order by (m.sec_group = 'EF') desc, (m.market = 'KOSPI') desc, coalesce(v.prev_volume, 0) desc, m.symbol"""
                          ).fetchall()
    codes = {r[0] for r in listed}
    for symbol, name, market, group, preferred in listed:
        if symbol in covered:
            continue
        if group == "EF":
            brand = inst.etf_brand(name)
            if brand in ETF_BRANDS:
                t = out.setdefault("E-" + brand, Target("E-" + brand, ETF_BRANDS[brand]))
                t.symbols.append((symbol, name, market, "ETF"))
            continue
        code = inst.common_code(symbol, preferred)
        if code in covered or code not in codes:
            continue
        t = out.setdefault(code, Target(code, None))
        if not t.symbols:
            t.symbols.append((code, name, market, "STOCK"))
    return list(out.values())


def existing(root: Path, key: str) -> Path | None:
    if inst.INST_ID_RE.match(key):
        return inst.logo_file(root, key)
    return inst.brand_logo_file(root, key) if inst.BRAND_LOGO_RE.match(key) else inst.symbol_logo_file(root, key)


def read_meta(root: Path) -> dict:
    try:
        return json.loads((root / META_FILE).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


def _ask(http: Http, key: str, kind: str, value: str, wait: Callable[[float], None]) -> dict | None:
    """One brand logo lookup: the answer's `data`, or None when Logo.dev has no logo for it."""
    url = f"{API_URL}?{urllib.parse.urlencode({kind: value})}"
    for _ in range(3):                                  # 202 = 아직 색인 중: 30초 뒤 다시 (과금 안 됨)
        status, headers, body = http(url, {"Authorization": f"Bearer {key}", "Accept": "application/json"})
        if status == 202:
            wait(float(headers.get("Retry-After") or 30))
            continue
        if status == 404:
            return None
        if status == 401:
            raise LogoError(f"Logo.dev 키가 맞지 않아요. 비밀 키(sk_로 시작)를 {KEY_ENV}에 넣어 주세요.")
        if status == 402:
            raise LogoError("Logo.dev API 크레딧이 모자라요. 이번 달 크레딧이 채워지면 다시 돌려 주세요.")
        if status == 429:
            wait(float(headers.get("Retry-After") or 60))
            continue
        if status != 200:
            raise LogoError(f"Logo.dev 응답 {status}: {body[:200]!r}")
        try:
            data = json.loads(body)["data"]
            return data if data.get("url") else None
        except (ValueError, KeyError, TypeError):
            raise LogoError(f"Logo.dev 응답이 예상과 달라요 (앞부분: {body[:120]!r})") from None
    return None


def _download(http: Http, signed: str) -> bytes:
    parts = urllib.parse.urlsplit(signed)
    if parts.scheme != "https":
        raise LogoError(f"Logo.dev가 준 주소가 https가 아니에요: {signed[:80]}")
    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    query += [("format", "png"), ("size", str(SIZE))]
    url = urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query)))
    status, _, body = http(url, {})
    if status != 200:
        raise LogoError(f"로고 그림을 받지 못했어요 ({status})")
    if not body.startswith(PNG) or len(body) > inst.LOGO_MAX_BYTES:
        raise LogoError(f"받은 그림이 png가 아니거나 너무 커요 ({len(body):,}바이트)")
    return body


def _save(root: Path, key: str, data: bytes) -> Path:
    if inst.BRAND_LOGO_RE.match(key):
        folder, key = root / "brands", key[2:]
    else:
        folder = root if inst.INST_ID_RE.match(key) else root / "symbols"
    folder.mkdir(parents=True, exist_ok=True)
    for ext in inst.LOGO_TYPES:
        (folder / f"{key}{ext}").unlink(missing_ok=True)
    target = folder / f"{key}.png"
    target.write_bytes(data)
    return target


def domain_of(url: str) -> str | None:
    """'https://www.samsung.com/sec/' → 'samsung.com'; None when it is not a plain host name."""
    url = (url or "").strip().lower()
    if not url:
        return None
    host = urllib.parse.urlsplit(url if "//" in url else "https://" + url).hostname or ""
    host = host.removeprefix("www.")
    return host if DOMAIN_RE.match(host) else None


def parse_domains(items: list[str] | None) -> dict[str, str]:
    """`--domain 기관ID=도메인` or `종목코드=도메인`."""
    out = {}
    for item in items or []:
        k, sep, v = item.partition("=")
        k, d = k.strip().upper(), domain_of(v)
        if not sep or not d or not (inst.INST_ID_RE.match(k) or inst.SYMBOL_LOGO_RE.match(k) or inst.BRAND_LOGO_RE.match(k)):
            raise LogoError("도메인은 기관ID=도메인, 종목코드=도메인, E-ETF브랜드=도메인 모양이에요 "
                            f"(예 FA00002=miraeasset.com, E-TIGER=miraeasset.com): {item}")
        out[k] = d
    return out


Homepage = Callable[[Target], "str | None"]


def dart_homepage(conn: psycopg.Connection, day: dt.date, key: str, root: Path, today: dt.date,
                  download=None) -> Homepage:
    """The DART 기업개황 homepage of a target: by the institution's DART 고유번호, else a stock code, else the
    institution's exact DART name. Any DART trouble is just 'no domain' (the ticker and name are still asked)."""
    from . import dart
    kw = {"download": download} if download else {}

    def find(t: Target) -> str | None:
        try:
            corp = inst.ids_on(conn, t.key, day).get("DART") if inst.INST_ID_RE.match(t.key) else None
            if not corp:
                codes, _ = dart.load_corp_codes(root, key, today, **kw)
                corp = next((codes[s][0] for s, _, _, a in t.symbols if a == "STOCK" and s in codes), None)
            if not corp and t.inst_name:
                corp = dart.corp_code_by_name(root, t.inst_name)
            return domain_of(dart.company(corp, key, **kw)["hm_url"]) if corp else None
        except (dart.DartError, OSError, urllib.error.URLError):
            return None
    return find


def fetch(conn: psycopg.Connection, root: Path, day: dt.date, key: str, *, symbols: list[str] | None = None,
          master: bool = False, limit: int | None = None, refresh: bool = False, domains: dict[str, str] | None = None, homepage: Homepage | None = None,
          http: Http = urllib_http, wait: Callable[[float], None] = time.sleep,
          now: Callable[[], dt.datetime] = dt.datetime.now) -> list[Outcome]:
    """Fill the logo folder for the registered instruments. Reads the DB only."""
    if not key:
        raise LogoError(f"Logo.dev 비밀 키(sk_로 시작)를 PC 환경변수 {KEY_ENV}에 넣어 주세요.")
    meta = read_meta(root)
    known = meta.setdefault(DOMAINS, {})
    domains = {k.strip().upper(): domain_of(v) or v for k, v in (domains or {}).items()}
    known.update(domains)
    out: list[Outcome] = []
    asked = 0
    for t in targets(conn, day, symbols, master):
        t.domain = known.get(t.key) or next((known[s] for s, *_ in t.symbols if s in known), None)
        have = existing(root, t.key)
        if have and t.key not in meta:
            out.append(Outcome(t, "SKIP", note=f"사람이 넣은 그림 {have.name}"))
            continue
        asked_now = t.key in (domains or {}) or any(s in (domains or {}) for s, *_ in t.symbols)
        if have and not refresh and not asked_now:       # 이번에 도메인을 적은 곳은 다시 물어요
            out.append(Outcome(t, "KEPT", meta[t.key].get("query", "")))
            continue
        if limit is not None and asked >= limit:         # 크레딧: 나머지는 다음에 (받아 둔 곳은 건너뛰니 이어서 채워져요)
            out.append(Outcome(t, "LATER"))
            continue
        asked += 1
        if not t.domain and homepage:
            t.domain = homepage(t)
        got = None
        for kind, value in t.queries():
            data = _ask(http, key, kind, value, wait)
            if data:
                got = (f"{kind}={value}", data)
                break
        if got is None:
            tried = ", ".join(v for _, v in t.queries()) or "물어볼 값 없음"
            out.append(Outcome(t, "MISS", note=tried))
            continue
        query, data = got
        if have and meta.get(t.key, {}).get("etag") == data.get("etag"):
            out.append(Outcome(t, "KEPT", query, "그림이 바뀌지 않았어요"))
            continue
        _save(root, t.key, _download(http, data["url"]))
        meta[t.key] = {"query": query, "etag": data.get("etag"), "fetched_at": now().isoformat(timespec="seconds")}
        root.mkdir(parents=True, exist_ok=True)
        (root / META_FILE).write_text(json.dumps(meta, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
        out.append(Outcome(t, "GOT", query))
    if domains:
        root.mkdir(parents=True, exist_ok=True)
        (root / META_FILE).write_text(json.dumps(meta, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    return out
