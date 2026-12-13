import pytest

from ministp import cli


def test_asks_only_for_missing_values(monkeypatch):
    asked = []
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: asked.append(prompt) or " v ")
    env = cli.ask_missing({"MINISTP_KIS_APP_KEY": "k"})
    assert env["MINISTP_KIS_APP_KEY"] == "k"
    assert env["MINISTP_KIS_APP_SECRET"] == env["MINISTP_KIS_ACCOUNT"] == "v"
    assert len(asked) == 2


def test_asks_for_the_named_account_only(monkeypatch):
    asked = []
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: asked.append(prompt) or "v")
    env = cli.ask_missing({"MINISTP_KIS_APP_KEY": "k", "MINISTP_KIS_2_ACCOUNT": "2"}, "MINISTP_KIS_2", "[A0002 연습] ")
    assert env["MINISTP_KIS_2_APP_KEY"] == env["MINISTP_KIS_2_APP_SECRET"] == "v" and env["MINISTP_KIS_2_ACCOUNT"] == "2"
    assert "MINISTP_KIS_APP_SECRET" not in env
    assert len(asked) == 2 and all(p.startswith("[A0002 연습] ") for p in asked)


def test_database_url_quotes_password(monkeypatch):
    from ministp import __main__ as cli
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: "p@ss/word")
    assert cli.database_url({}) == "postgresql://postgres:p%40ss%2Fword@localhost:5432/ministp"
    assert cli.database_url({"MINISTP_DATABASE_URL": "postgresql://x"}) == "postgresql://x"


def test_everyday_commands_use_the_app_role_and_schema_commands_the_owner(monkeypatch):
    """스펙 v1.81: MINISTP_DB_USER가 있으면 평소 명령은 그 계정으로, 스키마를 바꾸는 명령은 언제나 postgres로."""
    from ministp import __main__ as cli
    asked = []
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: asked.append(prompt) or "pw")
    env = {"MINISTP_DB_USER": "ministp_app"}
    assert cli.database_url(env, "daily") == "postgresql://ministp_app:pw@localhost:5432/ministp"
    assert "ministp_app 계정 비밀번호" in asked[-1]
    for cmd in ("db-init", "db-migrate", "db-rehearse", "sample-db", "db-role"):
        assert cli.database_url(env, cmd) == "postgresql://postgres:pw@localhost:5432/ministp"
        assert "postgres 계정 비밀번호" in asked[-1]
    assert cli.database_url({}, "daily") == "postgresql://postgres:pw@localhost:5432/ministp"


def test_db_error_hint():
    from ministp.__main__ import db_error_hint
    garbled = 'connection to server at "127.0.0.1", port 5432 failed: ?????: "postgres"?? password ????'
    assert "비밀번호가 맞지 않아요" in db_error_hint(garbled)
    assert "실행 중이 아니에요" in db_error_hint("connection refused")
    assert db_error_hint("other").startswith("DB 접속 실패: other")


def test_wrong_db_password_prints_hint(capsys):
    import psycopg
    from ministp import __main__ as cli

    def connect(*a, **k):
        raise psycopg.OperationalError('failed: "postgres" password authentication failed')
    env = {"MINISTP_DATABASE_URL": "postgresql://postgres:x@localhost/ministp"}
    assert cli.run(["db-init"], environ=env, connect=connect) == 1
    assert "비밀번호가 맞지 않아요" in capsys.readouterr().out


def test_the_commands_show_the_return_since_the_start_not_the_nav_per_unit():
    """기준가·좌수 stay inside the return calculation: `status`·`daily` print 순자산 and 설정 이후 수익률."""
    from decimal import Decimal
    from types import SimpleNamespace

    from ministp.__main__ import since_start
    assert f"{since_start(SimpleNamespace(nav_per_1000=Decimal('999.92'))):+.2f}%" == "-0.01%"
    assert f"{since_start(SimpleNamespace(nav_per_1000=Decimal('1014.63'))):+.2f}%" == "+1.46%"
    assert since_start(SimpleNamespace(nav_per_1000=Decimal("1000.00"))) == 0


def test_top_level_help_prints(capsys):
    """명령 도움말의 % 하나가 `python -m ministp --help` 전체를 깨뜨렸던 일."""
    import pytest

    from ministp.__main__ import run
    with pytest.raises(SystemExit) as e:
        run(["--help"])
    assert e.value.code == 0
    out = capsys.readouterr().out
    assert "disclose" in out and "strategy" in out and "ai" in out


def test_right_grant_takes_every_right_code(monkeypatch):
    """12/13: 시스템 관리(SYS_ADMIN)·AI 운영·개발 요청 권한도 명령으로 줄 수 있어요 (화면 STP-5200과 같은 목록)."""
    from ministp import __main__ as cli
    from ministp import approval

    class Parsed(Exception):
        pass

    def connect(*a, **k):
        raise Parsed

    for code in approval.RIGHTS:
        with pytest.raises(Parsed):
            cli.run(["right", "grant", "kim", code], environ={"MINISTP_DATABASE_URL": "postgresql://x"}, connect=connect)
