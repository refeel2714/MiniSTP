"""앱 전용 DB 계정 (R-04 보강, 스펙 v1.81, 12/5 리뷰 결함 10).

원장 테이블의 수정·삭제 금지는 DB 트리거가 지켜요. 그런데 테이블 소유자나 슈퍼유저는 그 트리거를 끌 수 있어서,
평소 명령(run, order, daily, 화면)까지 postgres 계정으로 접속하면 '수정 금지'는 프로그램이 스스로 지키는 약속일
뿐이에요. 그래서 평소 작업용 계정을 따로 둬요: 조회와 추가만 되고, 프로그램이 실제로 고치는 표 셋만 고칠 수 있고,
지우기·비우기·트리거 끄기·테이블 바꾸기는 못 해요. 스키마를 바꾸는 명령(db-init, db-migrate, db-rehearse,
sample-db, db-role)만 소유자 계정으로 해요.
"""
import re

import psycopg
from psycopg import sql

APP_ROLE = "ministp_app"
MUTABLE_TABLES = ("close_steps", "common_codes", "limit_kinds")   # 프로그램이 행을 고치는 표 (지우지는 않아요)
OWNER_ONLY_TABLES = ("schema_migrations",)                        # 마이그레이션 기록은 소유자만 써요
ROLE_RE = re.compile(r"^[a-z][a-z0-9_]{2,30}$")
ADMIN_COMMANDS = frozenset({"db-init", "db-migrate", "db-rehearse", "sample-db", "db-role"})


class RoleError(Exception):
    pass


def grant_app_role(conn: psycopg.Connection, role: str = APP_ROLE, password: str | None = None) -> list[str]:
    """앱 전용 계정을 만들고(이미 있으면 그대로) 권한을 맞춰요. 테이블 소유자나 슈퍼유저로 실행해요.
    다시 실행해도 돼요: 마이그레이션으로 테이블이 늘어난 뒤에도 같은 명령으로 맞춰요(기본 권한도 걸어 둬서 보통은
    다시 할 필요가 없어요). 한 일을 한 줄씩 돌려줘요."""
    if not ROLE_RE.match(role):
        raise RoleError("계정 이름은 영어 소문자로 시작하는 소문자·숫자·밑줄 3~31자예요.")
    me, schema, db = conn.execute("select current_user, current_schema(), current_database()").fetchone()
    if role == me:
        raise RoleError(f"지금 접속한 계정({me})과 다른 이름이어야 해요.")
    found = conn.execute("select rolsuper, rolcreaterole, rolcreatedb, rolbypassrls from pg_roles where rolname = %s",
                         (role,)).fetchone()
    owns = conn.execute("select count(*) from pg_tables where schemaname = %s and tableowner = %s",
                        (schema, role)).fetchone()[0]
    if found and (any(found) or owns):
        raise RoleError(f"{role}은(는) 관리 권한이 있거나 테이블 소유자라 앱 전용 계정으로 쓸 수 없어요.")
    r, s, did = sql.Identifier(role), sql.Identifier(schema), []
    with conn.transaction():
        if not found:
            if not password:
                raise RoleError("새 계정에는 비밀번호가 필요해요.")
            conn.execute(sql.SQL("create role {} login nosuperuser nocreatedb nocreaterole password {}").format(
                r, sql.Literal(password)))
            did.append(f"계정 {role}을(를) 만들었어요 (접속만, 관리 권한 없음)")
        elif password:
            conn.execute(sql.SQL("alter role {} password {}").format(r, sql.Literal(password)))
            did.append(f"계정 {role}의 비밀번호를 바꿨어요")
        conn.execute(sql.SQL("grant connect on database {} to {}").format(sql.Identifier(db), r))
        conn.execute(sql.SQL("grant usage on schema {} to {}").format(s, r))
        conn.execute(sql.SQL("revoke all on all tables in schema {} from {}").format(s, r))
        conn.execute(sql.SQL("grant select, insert on all tables in schema {} to {}").format(s, r))
        conn.execute(sql.SQL("grant usage, select on all sequences in schema {} to {}").format(s, r))
        have = {t for (t,) in conn.execute("select tablename from pg_tables where schemaname = %s", (schema,))}
        for t in OWNER_ONLY_TABLES:
            if t in have:
                conn.execute(sql.SQL("revoke insert on {}.{} from {}").format(s, sql.Identifier(t), r))
        mutable = [t for t in MUTABLE_TABLES if t in have]
        for t in mutable:
            conn.execute(sql.SQL("grant update on {}.{} to {}").format(s, sql.Identifier(t), r))
        # 뒤에 마이그레이션(이 계정이 만드는 테이블)으로 생기는 테이블·순번도 같은 권한으로
        conn.execute(sql.SQL("alter default privileges in schema {} grant select, insert on tables to {}").format(s, r))
        conn.execute(sql.SQL("alter default privileges in schema {} grant usage, select on sequences to {}").format(s, r))
    did.append(f"DB {db}: 테이블 {len(have)}개에 조회·추가 권한, 수정은 {', '.join(mutable) or '없음'}만, "
               "삭제·비우기·구조 변경 권한 없음")
    return did


def connection_note(conn: psycopg.Connection) -> str:
    """지금 접속 계정이 수정 금지 트리거를 끌 수 있는 계정인지 한 줄로 (verify가 보여 줘요, 점검 결과는 아니에요)."""
    me, sup, owns = conn.execute(
        "select current_user, (select rolsuper from pg_roles where rolname = current_user),"
        " exists (select 1 from pg_tables where schemaname = current_schema() and tableowner = current_user)").fetchone()
    if sup or owns:
        kind = "슈퍼유저" if sup else "테이블 소유자"
        return (f"참고: 접속 계정 {me}은(는) {kind}라 수정 금지 트리거를 끌 수 있어요. 평소 명령은 db-role로 만든 "
                f"앱 전용 계정으로 접속하길 권해요 (MINISTP_DB_USER).")
    return f"접속 계정 {me}: 앱 전용 계정이에요 (조회·추가만, 수정 금지 트리거를 끌 수 없음)."
