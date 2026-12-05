"""운영 적용 리허설: 운영 DB를 복사본으로 떠서, 그 복사본에만 마이그레이션을 적용해 보고 보고서를 남겨요.

운영 DB에는 pg_dump로 읽기만 해요. 쓰는 일(만들기, 복원, 적용, 지우기)은 모두 이름에 'rehearsal'이 들어간
복사본 DB에만 하고, 증권사에 닿는 명령은 막아요. 보고서와 덤프 파일에는 실제 데이터가 들어 있으니
저장소 밖(기본 rehearsal/, .gitignore에 있음)에 두고, 리허설이 끝나면 덤프는 지워 주세요.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import glob
import io
import os
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

import psycopg
from psycopg import sql

TARGET_MARK = "rehearsal"
# 증권사에 주문·조회를 보내는 명령: 복사본 DB로 돌려도 증권사 쪽은 진짜라서 리허설에서는 막아요.
BROKER_COMMANDS = frozenset({"buy", "sell", "run", "cancel", "daily", "order", "intraday"})
STEPS = (["db-migrate"], ["db-migrate", "--dry-run"], ["db-migrate", "--apply", "--no-backup"], ["verify"])
# 복사본은 방금 뜬 덤프에서 만든 것이라 적용 전 백업(v1.83)을 다시 뜨지 않아요.


class RehearsalError(Exception):
    pass


@dataclass
class Step:
    title: str
    ok: bool
    seconds: float
    output: str = ""


@dataclass
class Report:
    source_db: str
    target_db: str
    started: dt.datetime
    steps: list[Step] = field(default_factory=list)
    counts: dict[str, dict[str, int | None]] = field(default_factory=dict)   # 단계 이름 → 테이블 → 행 수

    @property
    def ok(self) -> bool:
        return bool(self.steps) and all(s.ok for s in self.steps)


def masked(url: str) -> str:
    """접속 정보에서 비밀번호를 빼고 보여줘요 (보고서와 화면에 비밀번호를 남기지 않아요)."""
    info = psycopg.conninfo.conninfo_to_dict(url)
    info.pop("password", None)
    return psycopg.conninfo.make_conninfo(**info)


def pg_env(url: str, environ) -> dict[str, str]:
    """pg_dump·pg_restore용 환경 변수. 비밀번호는 명령줄이 아니라 PGPASSWORD로만 넘겨요."""
    info = psycopg.conninfo.conninfo_to_dict(url)
    env = dict(environ)
    for key, var in (("host", "PGHOST"), ("port", "PGPORT"), ("user", "PGUSER"), ("password", "PGPASSWORD"),
                     ("dbname", "PGDATABASE")):
        if info.get(key):
            env[var] = str(info[key])
    return env


def tool_dirs(major: int | None) -> list[str]:
    """서버와 같은 메이저 버전의 PostgreSQL bin 폴더 후보. 더 새 pg_dump의 덤프는 옛 서버에 복원되지 않을 수 있어요
    (예: 17의 transaction_timeout 설정을 16 서버가 모름)."""
    if major is None:
        return []
    return [rf"C:\Program Files\PostgreSQL\{major}\bin", f"/usr/lib/postgresql/{major}/bin", f"/usr/pgsql-{major}/bin",
            f"/opt/homebrew/opt/postgresql@{major}/bin", f"/usr/local/opt/postgresql@{major}/bin"]


def find_tool(name: str, pg_bin: str | None = None, major: int | None = None) -> str:
    """pg_dump·pg_restore 찾기: --pg-bin, 서버와 같은 버전의 설치 폴더, PATH, Windows 기본 설치 폴더(가장 새 버전) 순서."""
    if pg_bin:
        for cand in (Path(pg_bin) / name, Path(pg_bin) / f"{name}.exe"):
            if cand.is_file():
                return str(cand)
        raise RehearsalError(f"{pg_bin} 에 {name}이 없어요.")
    for d in tool_dirs(major):
        for cand in (Path(d) / name, Path(d) / f"{name}.exe"):
            if cand.is_file():
                return str(cand)
    found = shutil.which(name)
    if found:
        return found
    installs = sorted(glob.glob(rf"C:\Program Files\PostgreSQL\*\bin\{name}.exe"),
                      key=lambda p: int(Path(p).parents[1].name) if Path(p).parents[1].name.isdigit() else 0)
    if installs:
        return installs[-1]
    raise RehearsalError(f"{name}을 찾지 못했어요. --pg-bin에 PostgreSQL bin 폴더를 알려 주세요 "
                         r"(예: C:\Program Files\PostgreSQL\18\bin).")


def backup(url: str, out_dir: Path, *, environ=os.environ, connect=psycopg.connect, pg_bin: str | None = None,
           runner=subprocess.run, now: dt.datetime | None = None, label: str = "") -> Path:
    """`db-migrate --apply` 직전의 백업 (스펙 v1.83): DB를 pg_dump(custom 형식)로 `out_dir`에 떠요. 읽기만 해요.
    파일 이름은 DB이름_날짜_시각[_label].dump. 덤프를 만들지 못하면 RehearsalError (적용하지 말라는 뜻)."""
    with connect(url, autocommit=True) as conn:
        db, major = conn.info.dbname, conn.info.server_version // 10000
    tool = find_tool("pg_dump", pg_bin, major)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = (now or dt.datetime.now()).strftime("%Y%m%d_%H%M%S")
    path = out_dir / f"{db}_{stamp}{'_' + label if label else ''}.dump"
    try:
        r = runner([tool, "--format=custom", "--no-owner", "--no-privileges", f"--file={path}"],
                   env=pg_env(url, environ), capture_output=True, text=True)
    except OSError as e:
        raise RehearsalError(f"pg_dump를 실행하지 못했어요: {e}") from None
    if r.returncode != 0 or not path.exists() or path.stat().st_size == 0:
        raise RehearsalError(f"pg_dump가 실패했어요 ({tool_version(tool, runner)}, 서버 {major}): "
                             + ((r.stderr or r.stdout or "").strip().splitlines() or ["출력 없음"])[-1])
    return path


def tool_version(tool: str, runner=subprocess.run) -> str:
    try:
        return runner([tool, "--version"], capture_output=True, text=True).stdout.strip()
    except OSError:
        return ""


def table_counts(conn) -> dict[str, int]:
    names = [r[0] for r in conn.execute(
        "select table_name from information_schema.tables where table_schema = 'public' "
        "and table_type = 'BASE TABLE' order by table_name")]
    return {n: conn.execute(sql.SQL("select count(*) from {}").format(sql.Identifier(n))).fetchone()[0]
            for n in names}


def check_names(source_db: str, target_db: str) -> None:
    if TARGET_MARK not in target_db:
        raise RehearsalError(f"복사본 DB 이름에는 '{TARGET_MARK}'이 들어가야 해요 (지금 '{target_db}'). "
                             "운영 DB를 잘못 지우지 않게 하는 안전장치예요.")
    if target_db == source_db:
        raise RehearsalError("원본과 복사본이 같은 DB예요.")


def check_extra(commands: list[str]) -> list[list[str]]:
    parsed = [shlex.split(c, posix=True) for c in commands]
    for argv in parsed:
        if not argv:
            raise RehearsalError("빈 명령이 있어요.")
        if argv[0] in BROKER_COMMANDS:
            raise RehearsalError(f"'{argv[0]}'는 증권사에 닿는 명령이라 리허설에서는 실행하지 않아요.")
    return parsed


def rehearse(source_url: str, target_db: str, out_dir: Path, *, run_cli, environ=os.environ, connect=psycopg.connect,
             replace: bool = False, pg_bin: str | None = None, then: list[str] = (), now=dt.datetime.now,
             runner=subprocess.run, on_step=None) -> Report:
    """원본을 덤프해 복사본으로 복원하고, 복사본에 마이그레이션 상태 → 리허설 → 적용 → 무결성 점검 → (--then 명령)을
    차례로 돌려요. 단계가 실패하면 거기서 멈추고, 그때까지의 보고서를 돌려줘요."""
    source_db = psycopg.conninfo.conninfo_to_dict(source_url).get("dbname") or ""
    check_names(source_db, target_db)
    extra = check_extra(list(then))
    target_url = psycopg.conninfo.make_conninfo(source_url, dbname=target_db)
    admin_url = psycopg.conninfo.make_conninfo(source_url, dbname="postgres")
    with connect(admin_url, autocommit=True) as conn:
        server_major = conn.info.server_version // 10000
        if conn.execute("select 1 from pg_database where datname = %s", (target_db,)).fetchone() and not replace:
            raise RehearsalError(f"'{target_db}'가 이미 있어요. 지우고 다시 만들려면 --replace를 붙여 주세요.")
    out_dir.mkdir(parents=True, exist_ok=True)
    dump = out_dir / f"{source_db}.dump"
    report = Report(source_db, target_db, now())

    def step(title, fn):
        t0 = time.perf_counter()
        try:
            ok, output = fn()
        except (Exception, SystemExit) as e:   # 한 단계가 무엇으로 실패하든 보고서는 남겨요
            ok, output = False, f"오류: {e}"
        report.steps.append(Step(title, ok, time.perf_counter() - t0, output.strip()))
        if on_step:
            on_step(len(report.steps), report.steps[-1])
        return ok

    def counts(label, url):
        with connect(url, autocommit=True) as conn:
            report.counts[label] = table_counts(conn)
        return True, f"테이블 {len(report.counts[label])}개"

    def dump_source():
        tool = find_tool("pg_dump", pg_bin, server_major)
        r = runner([tool, "--format=custom", "--no-owner", "--no-privileges", f"--file={dump}"],
                   env=pg_env(source_url, environ), capture_output=True, text=True)
        size = dump.stat().st_size if dump.exists() else 0
        return r.returncode == 0, (f"{tool_version(tool, runner)} (서버 {server_major})\n" + (r.stdout + r.stderr
                                   or f"{dump.name} {size:,}바이트"))

    def make_target():
        with connect(admin_url, autocommit=True) as conn:
            exists = conn.execute("select 1 from pg_database where datname = %s", (target_db,)).fetchone()
            if exists:
                conn.execute(sql.SQL("drop database {} with (force)").format(sql.Identifier(target_db)))
            conn.execute(sql.SQL("create database {}").format(sql.Identifier(target_db)))
        return True, ("지우고 다시 만들었어요" if exists else "새로 만들었어요")

    def restore():
        tool = find_tool("pg_restore", pg_bin, server_major)
        r = runner([tool, "--no-owner", "--no-privileges", "--exit-on-error", f"--dbname={target_db}", str(dump)],
                   env=pg_env(target_url, environ), capture_output=True, text=True)
        return r.returncode == 0, r.stdout + r.stderr

    def same_as_source():
        counts("복원", target_url)
        diff = [t for t in report.counts["원본"] if report.counts["원본"][t] != report.counts["복원"].get(t)]
        return not diff, "모든 테이블의 행 수가 원본과 같아요" if not diff else "다른 테이블: " + ", ".join(diff)

    def cli(argv):
        def go():
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = run_cli(argv, environ={**environ, "MINISTP_DATABASE_URL": target_url})
            return code == 0, buf.getvalue()
        return go

    plan = [("원본 행 수 (읽기만)", lambda: counts("원본", source_url)),
            ("원본 덤프 (pg_dump, 읽기만)", dump_source),
            (f"복사본 DB 만들기 ({target_db})", make_target),
            ("복사본에 복원 (pg_restore)", restore),
            ("복원 확인 (행 수 대조)", same_as_source)]
    plan += [(" ".join(argv), cli(argv)) for argv in [*STEPS, *extra]]
    plan += [("적용 뒤 행 수", lambda: counts("적용 뒤", target_url))]
    for title, fn in plan:
        if not step(title, fn):
            break
    return report


def render(report: Report, code_label: str, source_url: str) -> str:
    lines = ["# 운영 적용 리허설 보고서", "",
             f"- 실행: {report.started:%Y-%m-%d %H:%M}",
             f"- 원본: {masked(source_url)} (읽기만)",
             f"- 복사본: {report.target_db}",
             f"- 코드: {code_label}",
             f"- 결과: {'통과' if report.ok else '실패: 아래에서 실패한 단계를 확인해 주세요'}",
             f"- 걸린 시간: 모두 {sum(s.seconds for s in report.steps):.1f}초", "",
             "## 단계", "", "| 순서 | 단계 | 결과 | 초 |", "| --- | --- | --- | --- |"]
    lines += [f"| {i} | {s.title} | {'통과' if s.ok else '실패'} | {s.seconds:.1f} |"
              for i, s in enumerate(report.steps, 1)]
    if report.counts:
        labels = list(report.counts)
        tables = sorted(set().union(*report.counts.values()))
        lines += ["", "## 테이블별 행 수", "", "| 테이블 | " + " | ".join(labels) + " |",
                  "| --- |" + " --- |" * len(labels)]
        for t in tables:
            cells = [report.counts[lb].get(t) for lb in labels]
            lines.append(f"| {t} | " + " | ".join("없음" if c is None else f"{c:,}" for c in cells) + " |")
    lines += ["", "## 단계별 출력"]
    for s in report.steps:
        lines += ["", f"### {s.title}", "", "```", s.output or "(출력 없음)", "```"]
    return "\n".join(lines) + "\n"


def code_label(root: Path) -> str:
    try:
        r = subprocess.run(["git", "-C", str(root), "log", "-1", "--format=%h %s"], capture_output=True, text=True)
        branch = subprocess.run(["git", "-C", str(root), "rev-parse", "--abbrev-ref", "HEAD"],
                                capture_output=True, text=True)
        if r.returncode == 0:
            return f"{branch.stdout.strip()} {r.stdout.strip()}"
    except OSError:
        pass
    return str(root)
