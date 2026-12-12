"""개발 해석의 읽기 도구 (R-154): AI가 개발 요청을 해석할 때 지금 시스템 소스·스펙·화면 정의·기준정보를 읽어요.

읽기만 해요. 쓰는 도구는 해석서를 내는 `submit_interpretation` 하나뿐이고 그건 작업자(`ai_worker`)에 있어요.
- 소스는 git이 관리하는 파일(src·docs·tests·scripts와 README·pyproject)만 읽어요. .env·키·인증서·바이너리는 읽지 않아요.
- DB에서는 기준정보(계정과목·분개 모형)와 다른 개발 요청의 제목·상태만 읽어요. 거래 원장·보유·계좌는 읽지 않아요.
- 결과에는 근거로 쓸 수 있게 파일:줄과 규칙 번호(R-000)가 붙어요. 해석서의 근거는 이 형식이어야 받아요.
"""
import datetime as dt
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .agent_tools import ToolFailure

TOP = ("src", "docs", "tests", "scripts", "README.md", "pyproject.toml")
SUFFIXES = {".py", ".sql", ".md", ".yaml", ".yml", ".toml", ".js", ".css", ".html", ".txt", ".cfg", ".ini"}
SECRET = re.compile(r"(^|/)(\.env[^/]*|[^/]*secret[^/]*|[^/]*credential[^/]*|[^/]*\.(key|pem|p12|pfx)|id_rsa[^/]*)$",
                    re.I)
MAX_FILE = 1_000_000            # 이보다 큰 파일은 읽지 않아요
MAX_HITS = 40                   # 찾기 결과 줄 수
READ_LINES = 120                # 한 번에 읽는 기본 줄 수
READ_MAX = 300                  # 한 번에 읽는 최대 줄 수
RULE_CHARS = 5000
RULE_RE = re.compile(r"^R-(\d{1,3})$", re.I)
REF_RE = re.compile(r"^(?P<file>[\w./-]+\.\w+)(?::(?P<a>\d+)(?:-(?P<b>\d+))?)?$")


def source_root(environ=os.environ) -> Path:
    """읽을 소스의 맨 위 폴더: `MINISTP_SOURCE_DIR`, 없으면 이 패키지가 들어 있는 저장소(src/ministp의 두 단계 위)."""
    given = (environ.get("MINISTP_SOURCE_DIR") or "").strip()
    return Path(given) if given else Path(__file__).resolve().parents[2]


def _git(root: Path, *args: str) -> str:
    try:
        out = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=10, check=True)
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout


def allowed(rel: str) -> bool:
    rel = rel.replace("\\", "/")
    if not rel or rel.startswith("/") or ".." in rel.split("/"):
        return False
    if not any(rel == t or rel.startswith(t + "/") for t in TOP):
        return False
    if SECRET.search(rel) or "/__pycache__/" in rel or "/." in "/" + rel:
        return False
    return Path(rel).suffix.lower() in SUFFIXES


@dataclass
class SourceTools:
    """해석 작업 하나가 쓰는 읽기 도구. 메서드 이름이 곧 모델에게 주는 도구 이름이에요 (ai_worker.READ_FOR['DEV'])."""
    conn: object
    root: Path
    commit: str = ""
    files: list[str] = field(default_factory=list)
    read: set = field(default_factory=set)         # 읽은 파일 (해석서 머리의 '읽은 파일' 수)

    @classmethod
    def open(cls, conn, environ=os.environ) -> "SourceTools":
        root = source_root(environ)
        listed = _git(root, "ls-files").splitlines()
        if listed:
            files = [f for f in listed if allowed(f)]
        else:   # git이 없으면 폴더를 걸어요 (같은 규칙)
            files = sorted(str(p.relative_to(root)).replace("\\", "/") for t in TOP for p in
                           ([root / t] if (root / t).is_file() else (root / t).rglob("*")) if p.is_file())
            files = [f for f in files if allowed(f)]
        commit = (environ.get("MINISTP_SOURCE_COMMIT") or _git(root, "rev-parse", "--short=8", "HEAD")).strip()
        return cls(conn, root, commit, files)

    # ---------- 출처 ----------

    def versions(self) -> dict:
        """해석서 머리에 남기는 출처: 커밋, 스펙 판, ERD 판, 읽은 파일 수."""
        return {"commit": self.commit, "spec": spec_version(self.root), "erd": erd_version(self.root),
                "files": len(self.read)}

    def _text(self, rel: str) -> list[str]:
        rel = rel.strip().lstrip("./").replace("\\", "/")
        if rel not in self.files:
            raise ToolFailure(f"읽을 수 없는 파일이에요: {rel} (list_files로 경로를 찾아요. .env·키 같은 파일은 읽지 않아요)")
        path = self.root / rel
        if path.stat().st_size > MAX_FILE:
            raise ToolFailure(f"{rel}은 너무 커서 읽지 않아요 ({path.stat().st_size:,}바이트). source_search로 찾아요")
        try:
            return path.read_text(encoding="utf-8").splitlines()
        except UnicodeDecodeError:
            raise ToolFailure(f"{rel}은 글 파일이 아니에요") from None

    # ---------- 도구 ----------

    def list_files(self, path: str = "") -> dict:
        """저장소의 폴더 하나를 봐요 (한 단계). path를 비우면 맨 위. 파일은 줄 수와 함께, 폴더는 안의 파일 수와 함께."""
        path = (path or "").strip().strip("/").replace("\\", "/")
        prefix = f"{path}/" if path else ""
        dirs: dict[str, int] = {}
        files = []
        for f in self.files:
            if not f.startswith(prefix):
                continue
            rest = f[len(prefix):]
            if "/" in rest:
                d = rest.split("/", 1)[0]
                dirs[d] = dirs.get(d, 0) + 1
            else:
                files.append(rest)
        if not dirs and not files:
            raise ToolFailure(f"없는 폴더예요: {path or '(맨 위)'}")
        out = []
        for f in files[:200]:
            try:
                n = sum(1 for _ in (self.root / (prefix + f)).open(encoding="utf-8", errors="ignore"))
            except OSError:
                n = None
            out.append({"file": prefix + f, "lines": n})
        return {"path": path or "", "dirs": [{"dir": prefix + d, "files": n} for d, n in sorted(dirs.items())],
                "files": out}

    def source_search(self, pattern: str, path: str = "", regex: bool = False) -> dict:
        """소스·스펙·시험에서 글을 찾아요 (대소문자 무시). 결과는 파일:줄과 그 줄 (40줄까지). path로 폴더나 파일을 좁혀요
        (예: src/ministp, docs/spec). regex가 참이면 정규식이에요. 함수·표·규칙 번호(R-153)·화면 번호(STP-4500)를 찾을 때 써요."""
        pattern = (pattern or "").strip()
        if not pattern:
            raise ToolFailure("찾을 글을 넣어 주세요")
        try:
            rx = re.compile(pattern if regex else re.escape(pattern), re.I)
        except re.error as e:
            raise ToolFailure(f"정규식이 올바르지 않아요: {e}") from None
        path = (path or "").strip().strip("/").replace("\\", "/")
        hits, more = [], 0
        for f in self.files:
            if path and not (f == path or f.startswith(path + "/")):
                continue
            p = self.root / f
            try:
                if p.stat().st_size > MAX_FILE:
                    continue
                lines = p.read_text(encoding="utf-8").splitlines()
            except (OSError, UnicodeDecodeError):
                continue
            for i, line in enumerate(lines, 1):
                if rx.search(line):
                    if len(hits) < MAX_HITS:
                        hits.append({"ref": f"{f}:{i}", "text": " ".join(line.split())[:200]})
                    else:
                        more += 1
        return {"pattern": pattern, "hits": hits, "more": more,
                **({"hint": "더 좁혀요 (path, 더 긴 글)"} if more else {})}

    def source_read(self, file: str, start: int = 1, lines: int = READ_LINES) -> dict:
        """파일의 줄을 읽어요 (줄 번호와 함께, 한 번에 300줄까지). 근거는 'file:줄' 모양으로 적어요."""
        text = self._text(file)
        start = max(1, int(start or 1))
        n = max(1, min(int(lines or READ_LINES), READ_MAX))
        if start > len(text):
            raise ToolFailure(f"{file}은 {len(text)}줄이에요")
        end = min(len(text), start + n - 1)
        self.read.add(file.strip().lstrip("./"))
        return {"file": file, "start": start, "end": end, "total": len(text),
                "text": "\n".join(f"{i:>5}| {text[i - 1]}" for i in range(start, end + 1))}

    def spec_rule(self, rule: str) -> dict:
        """스펙 규칙 하나(R-153 같은 번호)의 글을 읽어요 (docs/spec). 규칙이 무엇을 정했고 무엇을 '다음 단계'로 남겼는지 봐요."""
        m = RULE_RE.match((rule or "").strip())
        if not m:
            raise ToolFailure(f"규칙 번호는 R-153 모양이에요: {rule}")
        found = find_rule(self.root, int(m.group(1)))
        if not found:
            raise ToolFailure(f"스펙에 없는 규칙이에요: {rule}")
        f, i, text = found
        self.read.add(f)
        return {"rule": f"R-{int(m.group(1)):02d}", "ref": f"{f}:{i}", "text": text[:RULE_CHARS],
                **({"cut": True} if len(text) > RULE_CHARS else {})}

    def screen_def(self, screen_id: str) -> dict:
        """화면 정의(YAML) 하나를 읽어요: 목적·조회조건·그리드·버튼·처리 트랜잭션. 화면 번호는 STP-4500 모양이에요."""
        sid = (screen_id or "").strip().upper()
        if not re.fullmatch(r"STP-\d{4}", sid):
            raise ToolFailure(f"화면 번호는 STP-4500 모양이에요: {screen_id}")
        rel = f"src/ministp/ui/screens/{sid}.yaml"
        if rel not in self.files:
            raise ToolFailure(f"없는 화면이에요: {sid} (새 화면이면 빈 번호예요)")
        text = self._text(rel)
        self.read.add(rel)
        return {"screen": sid, "ref": rel, "text": "\n".join(f"{i:>4}| {t}" for i, t in enumerate(text, 1))}

    def chart_accounts(self, prefix: str = "") -> dict:
        """계정과목(기준정보): 계정코드·계정명·정상잔액 방향·상위 계정·사용 여부. prefix로 코드 앞자리를 좁혀요 (예: 40)."""
        prefix = (prefix or "").strip()
        rows = self.conn.execute("select code, name, normal_side, parent_code, in_use from accounts_chart_v"
                                 " where code like %s order by code", (prefix + "%",)).fetchall()
        return {"source": "STP-4500 계정과목", "rows": [
            {"code": c, "name": n, "side": s, "parent": p or "", "in_use": u} for c, n, s, p, u in rows]}

    def journal_templates(self, code: str = "") -> dict:
        """분개 모형(기준정보, 오늘 버전): 모형 코드·이벤트명·조건·줄(차대·기본 계정·보여 줄 계정·금액 산식·규칙).
        code를 넣으면 그 모형(JT-2101), 비우면 목록만."""
        from .journal_master import Book
        book = Book(self.conn)
        found = book.templates(dt.date.today())
        code = (code or "").strip().upper()
        if not code:
            return {"source": "STP-4500 분개 모형", "rows": [
                {"code": t.code, "name": t.name, "base": t.base_code if t.user else "", "asset": t.asset or "",
                 "market": t.market or "", "in_use": t.in_use} for t in found]}
        t = next((x for x in found if x.code == code), None)
        if t is None:
            raise ToolFailure(f"없는 모형이에요: {code}")
        return {"source": "STP-4500 분개 모형", "code": t.code, "name": t.name, "event_type": t.event_type,
                "kind": t.kind, "case": t.case, "asset": t.asset or "", "market": t.market or "", "note": t.note,
                "lines": [{"side": ln.side, "base": ln.base or "(원 전표)", "account": ln.account or "",
                           "amount": ln.amount, "rule": ln.rule} for ln in t.lines]}

    def dev_requests(self, query: str = "") -> dict:
        """다른 개발 요청(제목·구분·상태). 비슷한 요청이 이미 있거나 진행 중인지 볼 때 써요. query로 제목을 좁혀요."""
        from . import dev
        q = (query or "").strip()
        rows = [r for r in dev.requests(self.conn) if not q or q.lower() in r.title.lower()][:30]
        return {"source": "STP-9510 개발 관리", "rows": [
            {"request": r.label, "title": r.title, "category": dev.CATEGORIES[r.category],
             "status": dev.STATUSES[r.status], "requested_on": str(r.requested_on)} for r in rows]}

    # ---------- 근거 확인 ----------

    def check_ref(self, ref: str) -> str | None:
        """해석서 근거 하나가 실제로 있는지: 'file:줄', 'file:줄-줄', 'file', 'R-153', 'STP-4500'. 문제면 까닭."""
        ref = (ref or "").strip().strip("`")
        if RULE_RE.match(ref):
            return None if find_rule(self.root, int(RULE_RE.match(ref).group(1))) else f"스펙에 없는 규칙 {ref}"
        if re.fullmatch(r"STP-\d{4}", ref, re.I):
            return None if f"src/ministp/ui/screens/{ref.upper()}.yaml" in self.files else f"없는 화면 {ref}"
        m = REF_RE.match(ref)
        if not m:
            return f"근거는 file:줄, R-000, STP-0000 모양이에요: {ref}"
        f = m.group("file").lstrip("./")
        if f not in self.files:
            return f"읽을 수 있는 파일이 아니에요: {f}"
        if m.group("a"):
            total = len(self._text(f))
            a, b = int(m.group("a")), int(m.group("b") or m.group("a"))
            if not 1 <= a <= b <= total:
                return f"{f}은 {total}줄이에요: {ref}"
        return None


def find_rule(root: Path, number: int) -> tuple[str, int, str] | None:
    """(파일, 줄, 글): docs/spec의 '- **R-153 …' 줄."""
    want = re.compile(rf"^\s*-\s+\*\*R-0*{number}\b")
    spec = root / "docs" / "spec"
    for p in sorted(spec.glob("*.md")) if spec.is_dir() else []:
        for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            if want.match(line):
                return f"docs/spec/{p.name}", i, line.strip()
    return None


def spec_version(root: Path) -> str:
    """docs/spec/README.md 판 표의 가장 높은 판 (예 1.112)."""
    p = root / "docs" / "spec" / "README.md"
    try:
        found = re.findall(r"^\|\s*v(\d+\.\d+)\s*\|", p.read_text(encoding="utf-8"), re.M)
    except OSError:
        return ""
    return max(found, key=lambda v: tuple(int(x) for x in v.split(".")), default="")


def erd_version(root: Path) -> str:
    p = root / "src" / "ministp" / "store" / "schema.sql"
    try:
        m = re.search(r"ERD version:\s*(\d+\.\d+)", p.read_text(encoding="utf-8")[:500])
    except OSError:
        return ""
    return m.group(1) if m else ""
