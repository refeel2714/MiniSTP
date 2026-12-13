"""0 시작하기의 정보 화면 (STP-0300~0700, 12/12 사용자 '0번대 화면 시안').

* 0300 업무 흐름: flows.yaml(흐름 → 단계 → 맡는 화면). 화면 이름·요약은 화면 정의에서 읽어요.
* 0400 변경 소식: 화면 정의의 added(새 화면), 스펙 README의 버전 줄, ERD 이력, 저장소의 머지 기록을 날짜순으로.
* 0500 업무 규칙 색인: 스펙 02의 R-번호 줄. 그 규칙을 근거로 쓰는 화면·설명 단계는 화면 정의에서 거꾸로 찾아요.
* 0600 업무 용어집: glossary.yaml(용어·영문·분류·뜻·근거 규칙·화면). 쓰이는 화면은 화면 글에서 찾아 더해요.
* 0700 시스템 상태: 지금 붙어 있는 DB·스키마·화면 서버·달력 같은 것. DB에서 읽기만 해요.

0300·0600의 글만 이 저장소에 새로 적은 것이고 나머지는 이미 있는 문서와 정의를 읽어요. 문서(docs/)가 없는 설치에서는
그 원천만 빠지고 화면은 열려요.
"""
from __future__ import annotations

import datetime as dt
import re
import subprocess
from functools import lru_cache
from importlib.resources import files
from pathlib import Path

import yaml

from ..queries import Dataset
from . import definitions as d

ROOT = Path(__file__).resolve().parents[3]
DOCS = ROOT / "docs"


def _defs():
    from .screen_index import _defs as defs
    return defs()


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def _words(keyword: str | None) -> list[str]:
    return (keyword or "").lower().split()


def _hit(words: list[str], *texts) -> bool:
    blob = " ".join(str(t) for t in texts if t).lower()
    return all(w in blob for w in words)


def rule_code(rid: str | None) -> str | None:
    """화면에 보이는 규칙 번호는 세 자리(12/12 사용자: R-37 → R-037). 스펙 문서의 R-37과 같은 규칙이에요."""
    m = re.fullmatch(r"R-0*(\d+)", (rid or "").strip().upper())
    return f"R-{int(m.group(1)):03d}" if m else rid


def rule_codes(text: str | None) -> str | None:
    """글 속의 규칙 번호를 모두 세 자리로 (R-99~101 → R-099~101)."""
    if not text:
        return text
    text = re.sub(r"R-0*(\d+)", lambda m: f"R-{int(m.group(1)):03d}", text)
    return re.sub(r"~0*(\d+)", lambda m: f"~{int(m.group(1)):03d}", text)


def _spec_id(rid: str | None) -> str | None:
    """화면 번호(R-037)를 스펙 번호(R-37)로."""
    m = re.fullmatch(r"R-0*(\d+)", (rid or "").strip().upper())
    return f"R-{int(m.group(1))}" if m else rid


def _screen_name(sid: str) -> str:
    _, screens = _defs()
    return screens[sid].title if sid in screens else sid


def _screen_blob(s: d.Screen) -> str:
    return " ".join([s.title, s.summary, s.purpose] + [x for g in s.guide for x in (g.title, g.text)])


# ---------- 0300 업무 흐름 ----------

@lru_cache(maxsize=1)
def flows() -> list[dict]:
    raw = yaml.safe_load(files("ministp.ui").joinpath("flows.yaml").read_text(encoding="utf-8"))
    return raw["flows"]


def flow_problems() -> list[str]:
    """흐름이 가리키는 화면이 모두 있는지 (시험이 불러요)."""
    _, screens = _defs()
    out = []
    for f in flows():
        for i, st in enumerate(f["steps"], 1):
            for sid in st.get("screens", []):
                if sid not in screens:
                    out.append(f"흐름 {f['id']} {i}단계 {st['name']}: 없는 화면 {sid}")
    return out


FLOW_COLUMNS = ("node", "level", "flow", "step_no", "name", "chain", "who", "screens", "rule", "text")


def flow_list(keyword: str | None = None) -> Dataset:
    """흐름 줄(굵게) 아래 단계 줄. 흐름 줄에는 단계를 → 로 이은 한 줄."""
    words = _words(keyword)
    rows = []
    for f in flows():
        steps = f["steps"]
        keep = [(i, st) for i, st in enumerate(steps, 1)
                if not words or _hit(words, f["name"], f.get("note"), st["name"], st.get("text"), st.get("who"),
                                     st.get("rule"), rule_code(st.get("rule")),
                                     *st.get("screens", []), *map(_screen_name, st.get("screens", [])))]
        if not keep:
            continue
        rows.append((f"F:{f['id']}", "class", f["name"], None, f["name"], " → ".join(st["name"] for st in steps),
                     None, None, None, " → ".join(st["name"] for st in steps)))
        for i, st in keep:
            rows.append((f"S:{f['id']}:{i}", "", f["name"], i, st["name"], None, st.get("who"),
                         " · ".join(st.get("screens", [])), rule_code(st.get("rule")), st.get("text")))
    return Dataset(FLOW_COLUMNS, tuple(rows))


def _flow_node(node: str | None):
    kind, _, rest = (node or "").partition(":")
    fid, _, no = rest.partition(":")
    f = next((f for f in flows() if f["id"] == fid), None)
    if f is None:
        return None, []
    steps = list(enumerate(f["steps"], 1))
    return f, steps if kind == "F" else [s for s in steps if str(s[0]) == no]


FLOW_SCREEN_COLUMNS = ("step_no", "step", "screen_id", "title", "summary", "tour")


def flow_screens(node: str | None) -> Dataset:
    """고른 흐름(또는 단계)을 맡는 화면: 화면코드·이름·요약·설명 보기."""
    _, screens = _defs()
    f, steps = _flow_node(node)
    rows = []
    for i, st in steps:
        for sid in st.get("screens", []):
            s = screens.get(sid)
            if s:
                rows.append((i, st["name"], sid, s.title, s.summary, sid if s.guide else None))
    return Dataset(FLOW_SCREEN_COLUMNS, tuple(rows))


# ---------- 0400 변경 소식 ----------

_ROW = re.compile(r"^\| (v[0-9][^|]*?) \| (\d{4}-\d{2}-\d{2}) \| (.*) \|\s*$")


def _version_rows(path: Path, kind: str) -> list[tuple]:
    out = []
    for line in _read(path).splitlines():
        m = _ROW.match(line)
        if m:
            ver, day, text = m.groups()
            out.append((dt.date.fromisoformat(day), kind, ver.strip(), _first_sentence(text), text, None))
    return out


def _first_sentence(text: str) -> str:
    text = re.sub(r"`", "", text)
    head = re.split(r"(?<=[.)다])\s", text, maxsplit=1)[0]
    return head if len(head) <= 90 else head[:88] + "…"


@lru_cache(maxsize=4)
def _merges(head: str) -> tuple:
    """저장소의 머지 기록 (git log). 저장소가 아니거나 git이 없으면 빈 목록."""
    try:
        out = subprocess.run(["git", "-C", str(ROOT), "log", "--merges", "--first-parent", "-n", "400",
                              "--date=short", "--pretty=%ad%x09%s%x09%b"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return ()
    rows = []
    for line in out.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        m = re.match(r"Merge pull request #(\d+)", parts[1])
        if not m:
            continue
        title = parts[2].strip() if len(parts) > 2 and parts[2].strip() else parts[1]
        rows.append((dt.date.fromisoformat(parts[0]), "머지", f"#{m.group(1)}", _first_sentence(title), title, None))
    return tuple(rows)


def _git_head() -> str:
    head = _read(ROOT / ".git" / "HEAD").strip()
    if head.startswith("ref: "):
        return _read(ROOT / ".git" / head[5:]).strip() or head
    return head


CHANGE_COLUMNS = ("key", "day", "kind", "ref", "title", "detail", "screen_id")
CHANGE_KINDS = ("새 화면", "스펙", "스키마", "머지")


def _all_changes() -> list[tuple]:
    _, screens = _defs()
    rows = []
    for s in screens.values():
        try:
            day = dt.date.fromisoformat(s.added)
        except ValueError:
            continue
        rows.append((day, "새 화면", s.id, s.title, s.summary or s.purpose, s.id))
    rows += _version_rows(DOCS / "spec" / "README.md", "스펙")
    rows += _version_rows(DOCS / "erd" / "HISTORY.md", "스키마")
    rows += list(_merges(_git_head()))
    return rows


def last_change_day(upto: dt.date) -> dt.date:
    """`upto` 이전(그날 포함) 가운데 바뀐 것이 있는 마지막 날. 하나도 없으면 `upto`."""
    return max((r[0] for r in _all_changes() if r[0] <= upto), default=upto)


def changes(date_from: dt.date, date_to: dt.date, kind: str | None = None, keyword: str | None = None) -> Dataset:
    """기간 안의 바뀐 것, 새 것부터. 같은 날은 새 화면 → 스펙 → 스키마 → 머지."""
    rows = _all_changes()
    words = _words(keyword)
    keep = [r for r in rows if date_from <= r[0] <= date_to and (not kind or r[1] == kind)
            and (not words or _hit(words, r[2], r[3], r[4]))]
    order = {k: i for i, k in enumerate(CHANGE_KINDS)}

    def vkey(r):
        nums = [int(x) for x in re.findall(r"\d+", r[2])]
        return [-x for x in nums]
    keep.sort(key=lambda r: (-r[0].toordinal(), order[r[1]], vkey(r)))
    return Dataset(CHANGE_COLUMNS, tuple((f"{r[1]}:{r[2]}",) + tuple(r) for r in keep))


def change_detail(key: str | None) -> Dataset:
    kind, _, ref = (key or "").partition(":")
    ds = changes(dt.date.min, dt.date.max, kind or None)
    return Dataset(CHANGE_COLUMNS, tuple(r for r in ds.rows if r[0] == key))


def change_counts(ds: Dataset) -> dict:
    by = {k: sum(r[2] == k for r in ds.rows) for k in CHANGE_KINDS}
    return {"split": " · ".join(f"{k} {v}" for k, v in by.items())}


# ---------- 0500 업무 규칙 색인 ----------

_RULE = re.compile(r"^\s*- \*\*(R-\d+)\s+(.*?)\*\*:?\s*(.*)$")


@lru_cache(maxsize=1)
def rules() -> tuple:
    """(R-번호, 제목, 꼬리표, 절, 본문) — 스펙 02-domain-rules.md에서 R-번호로 시작하는 줄."""
    out, section = [], ""
    for line in _read(DOCS / "spec" / "02-domain-rules.md").splitlines():
        if line.startswith("## ") or line.startswith("### "):
            section = line.lstrip("#").strip()
            continue
        m = _RULE.match(line)
        if m:
            rid, head, text = m.groups()
            title, _, tag = head.partition(" (")
            out.append((rid, title.strip(), tag.rstrip(")") if tag else "", section.split(" (")[0], text.strip()))
    return tuple(out)


def _rule_no(rid: str) -> int:
    return int(rid.split("-")[1])


def _rule_refs(rid: str) -> list[tuple[str, str]]:
    """이 규칙을 근거로 쓰는 곳: (화면코드, 어디). 설명 단계의 rule, 설명 글 속의 R-번호."""
    _, screens = _defs()
    pat = re.compile(rf"\b{re.escape(rid)}\b")
    out = []
    for s in sorted(screens.values(), key=lambda x: x.id):
        if s.id == "STP-0500":      # 이 화면 설명의 예시 번호는 빼요
            continue
        for i, g in enumerate(s.guide, 1):
            if g.rule and pat.search(g.rule):
                out.append((s.id, f"설명 {i}단계 '{g.title}'"))
        if pat.search(s.purpose or "") or pat.search(s.summary or ""):
            out.append((s.id, "화면 설명"))
    return out


RULE_COLUMNS = ("rule_id", "title", "tag", "section", "screens", "text")


def rule_list(keyword: str | None = None, used_only: bool = False) -> Dataset:
    words = _words(keyword)
    rows = []
    for rid, title, tag, section, text in sorted(rules(), key=lambda r: _rule_no(r[0])):
        n = len({sid for sid, _ in _rule_refs(rid)})
        if used_only and not n:
            continue
        if words and not _hit(words, rid, rule_code(rid), title, tag, section, text):
            continue
        rows.append((rule_code(rid), title, tag, section, n or None, text))
    return Dataset(RULE_COLUMNS, tuple(rows))


def rule_counts(ds: Dataset) -> dict:
    return {"rules": len(ds.rows), "used": sum(1 for r in ds.rows if r[4])}


def sentences(text: str) -> str:
    """문장마다 줄을 바꿔요(12/12 사용자: 전문 가독성). 한글이나 닫는 괄호 뒤 마침표에서 끊어요(v1.93 같은 판 번호는 그대로).
    스펙의 **굵게** 표시는 화면에서 글자 그대로 보이니 뺍니다."""
    text = text.replace("**", "")
    return re.sub(r"(?<=[가-힣)`]\.)\s+", "\n", text).strip()


def rule_about(rid: str | None) -> Dataset:
    rid = _spec_id(rid)
    row = next((r for r in rules() if r[0] == rid), None)
    if row:
        row = (rule_code(row[0]),) + row[1:4] + (sentences(row[4]),)
    cols = ("rule_id", "title", "tag", "section", "text")
    return Dataset(cols, (row,) if row else ())


REF_COLUMNS = ("screen_id", "title", "place")


def rule_screens(rid: str | None) -> Dataset:
    if not rid:
        return Dataset(REF_COLUMNS, ())
    return Dataset(REF_COLUMNS, tuple((sid, _screen_name(sid), where) for sid, where in _rule_refs(_spec_id(rid))))


# ---------- 0600 업무 용어집 ----------

@lru_cache(maxsize=1)
def glossary() -> list[dict]:
    raw = yaml.safe_load(files("ministp.ui").joinpath("glossary.yaml").read_text(encoding="utf-8"))
    return raw["terms"]


def glossary_problems() -> list[str]:
    _, screens = _defs()
    known = {r[0] for r in rules()}
    out, seen = [], set()
    for t in glossary():
        if t["term"] in seen:
            out.append(f"용어 {t['term']}: 두 번 적힘")
        seen.add(t["term"])
        for sid in t.get("screens", []):
            if sid not in screens:
                out.append(f"용어 {t['term']}: 없는 화면 {sid}")
        if known and t.get("rule") and t["rule"] not in known:
            out.append(f"용어 {t['term']}: 스펙에 없는 규칙 {t['rule']}")
    return out


TERM_COLUMNS = ("term", "en", "group", "meaning", "rule", "screens", "uses")


def _uses(term: str) -> list[str]:
    """화면 글(요약·설명·설명 단계)에 이 용어가 나오는 화면."""
    _, screens = _defs()
    return [s.id for s in sorted(screens.values(), key=lambda x: x.id)
            if s.id != "STP-0600" and term in _screen_blob(s)]     # 용어집 설명의 예시 용어는 빼요


def term_list(keyword: str | None = None, group: str | None = None) -> Dataset:
    words = _words(keyword)
    rows = []
    for t in sorted(glossary(), key=lambda t: (t["group"], t["term"])):
        if group and t["group"] != group:
            continue
        if words and not _hit(words, t["term"], t.get("en"), t["meaning"], t["group"], rule_code(t.get("rule"))):
            continue
        rows.append((t["term"], t.get("en"), t["group"], t["meaning"], rule_code(t.get("rule")),
                     " · ".join(t.get("screens", [])) or None, len(set(_uses(t["term"])) | set(t.get("screens", [])))))
    return Dataset(TERM_COLUMNS, tuple(rows))


def term_groups() -> list[str]:
    return sorted({t["group"] for t in glossary()})


def term_about(term: str | None) -> Dataset:
    cols = ("term", "en", "group", "rule", "screens", "meaning")
    t = next((t for t in glossary() if t["term"] == term), None)
    if t is None:
        return Dataset(cols, ())
    return Dataset(cols, ((t["term"], t.get("en"), t["group"], rule_code(t.get("rule")), " · ".join(t.get("screens", [])) or None,
                           sentences(t["meaning"])),))


TERM_SCREEN_COLUMNS = ("screen_id", "title", "why", "summary")


def term_screens(term: str | None) -> Dataset:
    _, screens = _defs()
    t = next((t for t in glossary() if t["term"] == term), None)
    if t is None:
        return Dataset(TERM_SCREEN_COLUMNS, ())
    main = t.get("screens", [])
    rows = [(sid, screens[sid].title, "대표 화면", screens[sid].summary) for sid in main if sid in screens]
    rows += [(sid, screens[sid].title, "설명에 나옴", screens[sid].summary) for sid in _uses(term) if sid not in main]
    return Dataset(TERM_SCREEN_COLUMNS, tuple(rows))


# ---------- 0700 시스템 상태 ----------

STATUS_COLUMNS = ("area", "item", "value", "state", "note", "screen_id")


def _spec_version() -> str | None:
    m = re.search(r"^- 버전: (v[0-9.]+)", _read(DOCS / "spec" / "README.md"), re.M)
    return m.group(1) if m else None


def status(conn, calendar, today: dt.date, account_id: str, server: dict) -> Dataset:
    """지금 이 화면 서버가 어디에 붙어 무엇을 보고 있나. '주의'는 손볼 것이 있다는 뜻이에요."""
    from ..store import migrate as mg
    rows = []

    def add(area, item, value, state="정상", note="", screen=None):
        rows.append((area, item, value, state, note, screen))

    env = server.get("env") or "paper"
    add("화면 서버", "환경", {"sample": "샘플 DB", "paper": "모의투자", "live": "실전"}.get(env, env),
        "주의" if env == "live" else "정상", "실전이면 모든 화면에 빨간 테두리가 둘러져요")
    add("화면 서버", "처리 버튼", "켜짐" if server.get("write") else "꺼짐 (조회 전용)", "정상",
        "켜려면 ui --write로 띄워요. 처리 버튼은 한 번에 한 창만 써요")
    add("화면 서버", "일 마감 실행", "증권사 연결됨" if server.get("broker") else "연결 안 됨", "정상",
        "ui --write --broker로 띄우면 STP-2400에서 일 마감을 돌려요", "STP-2400")
    add("화면 서버", "PC 사용자", server.get("user") or "", "정상", "처리 버튼의 감사 기록과 결재 권한은 이 이름으로 봐요",
        "STP-5200")
    add("DB", "접속 DB", conn.info.dbname, "정상", f"{conn.info.host or 'localhost'}:{conn.info.port}")
    done = mg.applied(conn)
    shipped = mg.discover()
    last = max(done) if done else 0
    newest = shipped[-1].version if shipped else 0
    pending = [m for m in shipped if m.version not in done]
    add("DB", "마이그레이션", f"{last:04d}까지 적용 (코드 {newest:04d})", "주의" if pending else "정상",
        f"적용 안 한 것 {len(pending)}개: db-migrate --apply" if pending else "코드와 DB 스키마가 같아요")
    erd_line = re.search(r"ERD version: ([0-9.]+)", files("ministp.store").joinpath("schema.sql").read_text(encoding="utf-8"))
    add("문서", "ERD 판", f"v{erd_line.group(1)}" if erd_line else "", "정상", "스키마를 바꿀 때마다 올려요")
    spec = _spec_version()
    if spec:
        add("문서", "스펙 판", spec, "정상", "업무 규칙은 0500 업무 규칙 색인에서", "STP-0500")
    head = _git_head()
    if head:
        add("문서", "코드 판", head[:8], "정상", "운영 폴더의 git 커밋")
    add("영업일", "기준일", today.isoformat(), "정상", "화면이 '오늘'로 보는 날 (샘플 DB는 마지막 영업일)")
    until = getattr(calendar, "verified_until", None)
    if until:
        left = (until - today).days
        add("영업일", "휴장일 확인 기한", f"{until} ({left}일 남음)", "주의" if left < 45 else "정상",
            "기한 뒤의 날은 결제일을 계산하지 않아요. 거래소 공고가 나오면 늘려요", "STP-4300")
    n_acc = conn.execute("select count(*) from account_status_v where status = 'OPEN'").fetchone()[0]
    add("계좌", "정상 계좌", f"{n_acc}개", "정상", "", "STP-4400")
    row = conn.execute("select max(date) from day_closes where account_id = %s", (account_id,)).fetchone() \
        if _has(conn, "day_closes") else None
    if row is not None:
        add("계좌", f"{account_id} 마지막 마감", str(row[0]) if row[0] else "아직 없음", "정상", "", "STP-2400")
    try:
        from ..ops import clean_streak
        streak = clean_streak(conn, calendar, today, account_id)
        add("계좌", f"{account_id} 대사 무오류 연속", f"{streak}영업일", "정상" if streak else "주의",
            "R-074: 끊긴 날은 일일 대사 결과에서", "STP-2100")
    except Exception:   # noqa: BLE001  기한 밖 날짜 등: 상태 화면은 계속 열려요
        pass
    return Dataset(STATUS_COLUMNS, tuple(rows))


def _has(conn, table: str) -> bool:
    return conn.execute("select to_regclass(%s)", (table,)).fetchone()[0] is not None


# ---------- 0400 DB 변경 (IT 담당자용, 12/12 사용자 '스펙 변경을 DB 스펙 기준으로도') ----------

DB_COLUMNS = ("seq", "change", "object", "name_ko", "dtype", "rule")
_CONSTRAINT_HEADS = ("primary key", "check", "unique", "foreign key", "constraint", "exclude")


def _strip_sql_comments(sql: str) -> str:
    return re.sub(r"--[^\n]*", "", sql)


def _block(sql: str, start: int) -> str:
    """start의 '(' 에서 짝이 맞는 ')'까지 (따옴표 안의 괄호는 세지 않음)."""
    depth, i, quote = 0, start, False
    while i < len(sql):
        ch = sql[i]
        if ch == "'":
            quote = not quote
        elif not quote and ch == "(":
            depth += 1
        elif not quote and ch == ")":
            depth -= 1
            if depth == 0:
                return sql[start + 1:i]
        i += 1
    return sql[start + 1:]


def _split_top(body: str) -> list[str]:
    """괄호·따옴표 밖의 쉼표로 나눠요."""
    out, depth, quote, cur = [], 0, False, []
    for ch in body:
        if ch == "'":
            quote = not quote
        elif not quote and ch == "(":
            depth += 1
        elif not quote and ch == ")":
            depth -= 1
        if ch == "," and depth == 0 and not quote:
            out.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    if "".join(cur).strip():
        out.append("".join(cur).strip())
    return out


def _col_rule(rest: str) -> tuple[str, str]:
    """'text not null check (...) references t (c)' → (타입, 제약 요약)."""
    m = re.match(r"([a-z_]+(?:\s*\([^)]*\))?(?:\s+with time zone)?(?:\[\])?)\s*(.*)", rest, re.S | re.I)
    dtype, tail = (m.group(1), m.group(2)) if m else (rest, "")
    tail = " ".join(tail.split())
    bits = []
    if re.search(r"\bnot null\b", tail, re.I):
        bits.append("필수")
    d = re.search(r"\bdefault\s+('[^']*'|[^\s,]+(?:\(\))?)", tail, re.I)
    if d:
        bits.append(f"기본값 {d.group(1)}")
    r = re.search(r"\breferences\s+([a-z_]+)\s*\(([^)]*)\)", tail, re.I)
    if r:
        bits.append(f"참조 {r.group(1)}.{r.group(2).strip()}")
    c = re.search(r"\bcheck\s*\((.*)\)", tail, re.I | re.S)
    if c:
        bits.append(f"검사 {c.group(1).strip()}")
    if re.search(r"\bprimary key\b", tail, re.I):
        bits.append("기본키")
    if re.search(r"\bunique\b", tail, re.I):
        bits.append("유일")
    return dtype.strip(), " · ".join(bits)


def db_changes(sql: str) -> list[tuple]:
    """마이그레이션 SQL 하나가 바꾸는 DB 객체: (구분, 객체, 한글명, 타입, 제약·설명)."""
    raw = sql
    sql = _strip_sql_comments(sql)
    names = {(t, None): v for t, v in re.findall(r"comment on (?:table|view) ([a-z_]+) is '((?:[^']|'')*)'", raw, re.I)}
    names.update({(t, c): v for t, c, v in re.findall(r"comment on column ([a-z_]+)\.([a-z_]+) is '((?:[^']|'')*)'",
                                                     raw, re.I)})
    out = []
    for m in re.finditer(r"create table (?:if not exists )?([a-z_]+)\s*\(", sql, re.I):
        table = m.group(1)
        out.append(("테이블 신설", table, names.get((table, None), ""), "", ""))
        for part in _split_top(_block(sql, m.end() - 1)):
            low = part.lower()
            if low.startswith(_CONSTRAINT_HEADS):
                out.append(("테이블 제약", table, "", "", " ".join(part.split())))
                continue
            col, _, rest = part.partition(" ")
            dtype, rule = _col_rule(rest.strip())
            out.append(("컬럼", f"{table}.{col}", names.get((table, col), ""), dtype, rule))
    for m in re.finditer(r"alter table ([a-z_]+) add column (?:if not exists )?([a-z_]+)\s+([^;]*);", sql, re.I):
        dtype, rule = _col_rule(m.group(3))
        out.append(("컬럼 추가", f"{m.group(1)}.{m.group(2)}", names.get((m.group(1), m.group(2)), ""), dtype, rule))
    for m in re.finditer(r"alter table ([a-z_]+) add constraint ([a-z_]+)\s+([^;]*);", sql, re.I):
        out.append(("제약 추가", f"{m.group(1)}.{m.group(2)}", "", "", " ".join(m.group(3).split())))
    for m in re.finditer(r"alter table ([a-z_]+) drop constraint (?:if exists )?([a-z_]+)", sql, re.I):
        out.append(("제약 삭제", f"{m.group(1)}.{m.group(2)}", "", "", ""))
    for m in re.finditer(r"create (?:or replace )?view ([a-z_]+)", sql, re.I):
        out.append(("뷰", m.group(1), names.get((m.group(1), None), ""), "", ""))
    for m in re.finditer(r"create (?:or replace )?function ([a-z_]+)", sql, re.I):
        out.append(("함수·트리거", m.group(1), "", "", "DB가 직접 지키는 규칙"))
    for m in re.finditer(r"create (?:unique )?index (?:if not exists )?([a-z_]+) on ([a-z_]+)\s*(?:using \w+\s*)?\(([^;]*)\)",
                         sql, re.I):
        out.append(("인덱스", f"{m.group(2)}.{m.group(1)}", "", "", " ".join(m.group(3).split())))
    if re.search(r"ministp_forbid_change", sql):
        for t in sorted(set(re.findall(r"before update or delete on ([a-z_]+)", sql, re.I))):
            out.append(("수정·삭제 금지", t, names.get((t, None), ""), "", "UPDATE·DELETE·TRUNCATE를 DB가 거부"))
    for m in re.finditer(r"insert into code_groups \([^)]*\) values(.*?);", sql, re.I | re.S):
        for g in re.findall(r"\(\s*'([A-Z_]+)',\s*'((?:[^']|'')*)'", m.group(1)):
            out.append(("공통코드 그룹", g[0], g[1], "", ""))
    for m in re.finditer(r"insert into common_codes \([^)]*\) values(.*?);", sql, re.I | re.S):
        for g in re.findall(r"\(\s*'([A-Z_]+)',\s*'([A-Z0-9_]+)',\s*'((?:[^']|'')*)'", m.group(1)):
            out.append(("공통코드", f"{g[0]}.{g[1]}", g[2], "", ""))
    return out


@lru_cache(maxsize=1)
def _migrations() -> dict[str, object]:
    """ERD 판(2.47) → 마이그레이션."""
    from ..store import migrate as mg
    return {m.erd_version: m for m in mg.discover() if m.erd_version}


def change_db(key: str | None) -> tuple[Dataset, dict]:
    """고른 변경 줄의 DB 변경. 스키마 줄은 그 판, 스펙 줄은 글에 적힌 ERD 판, 머지 줄은 글에 적힌 마이그레이션 번호."""
    rows = change_detail(key).rows
    if not rows:
        return Dataset(DB_COLUMNS, ()), {}
    _, _, kind, ref, _, detail, _ = rows[0]
    by_erd = _migrations()
    found = []
    if kind == "스키마":
        found = [by_erd.get(ref.lstrip("v"))]
    elif kind in ("스펙", "머지"):
        found = [by_erd.get(v) for v in dict.fromkeys(re.findall(r"ERD v(\d+\.\d+)", detail))]
        nums = set(int(n) for n in re.findall(r"`?(\d{4})_[a-z_]+`?", detail))
        found += [m for m in by_erd.values() if m.version in nums]
    found = list({m.version: m for m in found if m}.values())
    out = []
    for m in sorted(found, key=lambda m: m.version):
        out += [(f"{m.version:04d}",) + r for r in db_changes(m.sql)]
    meta = {"migration": " · ".join(f"{m.version:04d}_{m.name} (ERD v{m.erd_version})" for m in found)
            or "DB 변경 없음"}
    return Dataset(DB_COLUMNS, tuple(out)), meta
