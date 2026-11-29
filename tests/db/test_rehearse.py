"""운영 적용 리허설: 원본은 읽기만, 쓰기는 'rehearsal' 복사본에만, 증권사에 닿는 명령은 막기."""
import os
import shutil
import subprocess

import pytest

from db.test_ops import CAL, FEES, conn  # noqa: F401
from ministp import __main__ as cli
from ministp import rehearse as rh
from ministp.sample import build_sample

psycopg = pytest.importorskip("psycopg")
URL = os.environ.get("MINISTP_TEST_DATABASE_URL")
pytestmark = [pytest.mark.db, pytest.mark.skipif(not URL, reason="MINISTP_TEST_DATABASE_URL not set")]
needs_pg_dump = pytest.mark.skipif(shutil.which("pg_dump") is None, reason="pg_dump가 PATH에 없어요")
TARGET = "ministp_test_rehearsal"


def _drop_target():
    with psycopg.connect(psycopg.conninfo.make_conninfo(URL, dbname="postgres"), autocommit=True) as c:
        c.execute(f'drop database if exists "{TARGET}" with (force)')


def test_the_copy_must_be_named_rehearsal_and_differ_from_the_source():
    with pytest.raises(rh.RehearsalError, match="rehearsal"):
        rh.check_names("ministp", "ministp_copy")
    with pytest.raises(rh.RehearsalError, match="같은"):
        rh.check_names("ministp_rehearsal", "ministp_rehearsal")
    rh.check_names("ministp", "ministp_rehearsal")


def test_commands_that_reach_the_broker_are_refused():
    for cmd in ("buy 069500 1", "sell 069500 1", "run", "daily", "cancel 3"):
        with pytest.raises(rh.RehearsalError, match="증권사"):
            rh.check_extra([cmd])
    assert rh.check_extra(['company list', 'user add kim "운영자"']) == [["company", "list"],
                                                                        ["user", "add", "kim", "운영자"]]


def test_the_password_stays_out_of_the_report_and_the_command_line():
    url = "postgresql://postgres:s3cret@localhost:5432/ministp"
    assert "s3cret" not in rh.masked(url) and "dbname=ministp" in rh.masked(url)
    env = rh.pg_env(url, {})
    assert env["PGPASSWORD"] == "s3cret" and env["PGDATABASE"] == "ministp"


@needs_pg_dump
def test_rehearsal_copies_the_database_and_runs_the_steps_only_on_the_copy(conn, tmp_path, capsys):  # noqa: F811
    build_sample(conn, CAL, FEES, days=5, seed=3)
    before = rh.table_counts(conn)
    _drop_target()
    try:
        code = cli.run(["db-rehearse", "--target", TARGET, "--out", str(tmp_path), "--then", "status"],
                       environ={"MINISTP_DATABASE_URL": URL})
        out = capsys.readouterr().out
        assert code == 0, out
        assert "리허설 통과" in out and "password" not in out
        (report,) = tmp_path.glob("리허설_*.md")
        text = report.read_text(encoding="utf-8")
        for title in ("원본 덤프", "복원 확인", "db-migrate --dry-run", "db-migrate --apply", "verify", "status"):
            assert f"| {title}" in text or title in text
        assert "| 실패 |" not in text and "결과: 통과" in text
        assert rh.table_counts(conn) == before                      # 원본은 그대로
        with psycopg.connect(psycopg.conninfo.make_conninfo(URL, dbname=TARGET)) as copy:
            assert rh.table_counts(copy) == before                  # 복사본은 원본과 같은 행 수

        again = cli.run(["db-rehearse", "--target", TARGET, "--out", str(tmp_path)],
                        environ={"MINISTP_DATABASE_URL": URL})
        assert again == 1 and "--replace" in capsys.readouterr().out
        assert cli.run(["db-rehearse", "--target", TARGET, "--out", str(tmp_path), "--replace"],
                       environ={"MINISTP_DATABASE_URL": URL}) == 0
    finally:
        _drop_target()


def test_a_failed_step_stops_the_rehearsal_and_is_reported(conn, tmp_path):  # noqa: F811
    def broken_dump(argv, **kw):
        return subprocess.CompletedProcess(argv, 1, "", "pg_dump: error: server version mismatch")

    report = rh.rehearse(URL, TARGET, tmp_path, run_cli=lambda argv, environ: 0, runner=broken_dump,
                         pg_bin=None if shutil.which("pg_dump") else str(tmp_path))
    assert not report.ok
    assert [s.ok for s in report.steps] == [True, False]       # 덤프에서 멈추고 복사본은 만들지 않아요
    assert "mismatch" in report.steps[-1].output or "pg_dump" in report.steps[-1].output
    text = rh.render(report, "test", URL)
    assert "결과: 실패" in text and "| 2 | 원본 덤프 (pg_dump, 읽기만) | 실패 |" in text


def test_tools_of_the_servers_version_come_first(tmp_path, monkeypatch):
    v16 = tmp_path / "16"
    v16.mkdir()
    (v16 / "pg_dump").write_text("")
    monkeypatch.setattr(rh, "tool_dirs", lambda major: [str(tmp_path / str(major))])
    assert rh.find_tool("pg_dump", major=16) == str(v16 / "pg_dump")
    assert rh.find_tool("pg_dump", pg_bin=str(v16)) == str(v16 / "pg_dump")
    with pytest.raises(rh.RehearsalError, match="pg_restore"):
        rh.find_tool("pg_restore", pg_bin=str(v16))
