"""앱 전용 DB 계정 (스펙 v1.81, 12/5 리뷰 결함 10): 평소 작업은 되고, 수정 금지를 풀 길은 없어요."""
import os

import psycopg
import pytest

from ministp import cash
from ministp.ops import load_books, load_instruments
from ministp.sample import build_sample
from ministp.store import roles
from ministp.store.integrity import integrity_report

URL = os.environ.get("MINISTP_TEST_DATABASE_URL")
pytestmark = [pytest.mark.db, pytest.mark.skipif(not URL, reason="MINISTP_TEST_DATABASE_URL not set")]

from db.test_ops import CAL, FEES  # noqa: E402

ROLE, PW = "ministp_app_t", "app-role-test-pw"


def _drop_role(c):
    if c.execute("select 1 from pg_roles where rolname = %s", (ROLE,)).fetchone():
        c.execute(f"drop owned by {ROLE}")
        c.execute(f"drop role {ROLE}")


@pytest.fixture
def owner():
    with psycopg.connect(URL, autocommit=True) as c:
        c.execute("drop schema if exists public cascade; create schema public")
        _drop_role(c)
        build_sample(c, CAL, FEES, days=3, seed=3)
        yield c
        _drop_role(c)


@pytest.fixture
def app(owner):
    said = roles.grant_app_role(owner, ROLE, PW)
    assert "만들었어요" in said[0] and "삭제·비우기·구조 변경 권한 없음" in said[-1]
    with psycopg.connect(psycopg.conninfo.make_conninfo(URL, user=ROLE, password=PW), autocommit=True) as c:
        yield c


def test_the_app_role_does_the_daily_work(owner, app):
    books = load_books(app, CAL, FEES)                       # 재생하고 저장된 행과 맞춰 봐요 (읽기)
    day = books.ledger.open_day()
    n = app.execute("select count(*) from ledger_events").fetchone()[0]
    cash.deposit(books, day, 1_000_000, "앱 계정으로 입금", today=day)   # 이벤트·분개·예수금·감사 로그를 추가
    assert app.execute("select count(*) from ledger_events").fetchone()[0] == n + 1
    app.execute("update common_codes set name = name where group_id = 'ACCOUNT_STATUS'")   # 고치는 표 셋은 고쳐요
    checks = integrity_report(app, CAL, FEES, load_instruments(app))
    assert all(c.ok for c in checks), [c for c in checks if not c.ok]
    assert "앱 전용 계정" in roles.connection_note(app) and "슈퍼유저" in roles.connection_note(owner)
    assert roles.grant_app_role(owner, ROLE)[-1].startswith("DB ")   # 다시 실행해도 돼요 (비밀번호 없이 권한만)


@pytest.mark.parametrize("stmt", [
    "alter table journal_entries disable trigger journal_entries_append_only",   # 수정 금지 트리거 끄기
    "alter table ledger_events disable trigger all",
    "drop table erp_export_voids",
    "drop trigger audit_log_chain on audit_log",
    "create or replace function ministp_forbid_change() returns trigger language plpgsql as $$ begin return new; end $$",
    "delete from common_codes",                 # 고칠 수 있는 표도 지우지는 못해요
    "truncate close_steps",
    "update trading_accounts set alias = 'x'",
    "insert into schema_migrations (version, name, erd_version, checksum) values (999, 'x', '9.9', 'x')",
])
def test_the_app_role_cannot_lift_the_guards(owner, app, stmt):
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        app.execute(stmt)
    # 같은 일을 소유자는 할 수 있어요: 그래서 평소 접속은 앱 계정이어야 해요
    if stmt.startswith("alter table journal_entries"):
        with owner.transaction(force_rollback=True):
            owner.execute(stmt)


def test_tables_added_later_are_readable_and_refused_names_are_refused(owner, app):
    owner.execute("create table added_by_a_later_migration (id bigserial primary key, note text)")
    app.execute("insert into added_by_a_later_migration (note) values ('x')")       # 기본 권한: 조회·추가
    assert app.execute("select count(*) from added_by_a_later_migration").fetchone()[0] == 1
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        app.execute("update added_by_a_later_migration set note = 'y'")
    me = owner.execute("select current_user").fetchone()[0]
    for name, said in ((me, "다른 이름"), ("X", "소문자"), ("ministp_app_new", "비밀번호가 필요")):
        with pytest.raises(roles.RoleError, match=said):
            roles.grant_app_role(owner, name)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):                        # 앱 계정은 계정을 만들지 못해요
        roles.grant_app_role(app, "ministp_app_two", "pw")
