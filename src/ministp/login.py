"""로그인 (R-154, ERD v2.45, 12/12 사용자 "각기 다른 권한을 가진 사용자별로 테스트해 볼 수 있게 로그인 기능").

화면 서버(STP-UI)의 사용자를 PC 로그인 이름 대신 아이디·비밀번호로 정해요.
- 비밀번호는 원문을 저장하지 않고 scrypt 해시만 이력으로 남겨요(`app_user_credentials`, 마지막 행이 지금 비밀번호).
- 관리자가 정해 준 비밀번호는 첫 로그인 때 본인이 바꿔야 해요(변경 필요). 본인이 정한 비밀번호는 그대로 써요.
- 로그인·실패·로그아웃·잠금 해제는 `login_events`에 남아요. 마지막 성공(또는 잠금 해제·새 비밀번호) 뒤로 5번 틀리면
  잠기고, 권한 관리자가 풀거나 새 비밀번호를 정해 줘야 해요.
- 정지·퇴사 사용자(R-153)는 로그인하지 못해요.

켜지는 때: 비밀번호가 한 사람이라도 생기면 화면 서버가 로그인을 요구해요(그 전에는 지금처럼 PC 로그인 이름). 첫 비밀번호는
본인 것이어야 해요: 남의 비밀번호부터 정하면 정한 사람이 로그인하지 못해 잠기니까요. 명령(CLI)은 이 PC의 운영자라 로그인을
보지 않아요(`user password`로 비밀번호를 정하고 `user unlock`으로 잠금을 풀어요).
"""
import base64
import datetime as dt
import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass

import psycopg

from . import approval, audit
from . import screen_rights as sr
from .ops import OpsError

MAX_FAILURES = 5                   # 마지막 성공·잠금 해제·새 비밀번호 뒤로 이만큼 틀리면 잠겨요
MIN_LENGTH = 8
EVENTS = {"LOGIN_OK": "로그인", "LOGIN_FAIL": "로그인 실패", "LOGOUT": "로그아웃", "UNLOCK": "잠금 해제"}
_N, _R, _P = 2 ** 14, 8, 1         # scrypt 비용 (메모리 16MB, 한 번 0.05초 안팎)
_DUMMY = None                      # 없는 사용자에도 같은 시간만큼 해시를 계산해요(있는 아이디를 시간으로 알 수 없게)
USER_ID_MAX = 64


class LoginError(OpsError):
    pass


# ---------- 비밀번호 해시 ----------

def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode("ascii")


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    return f"scrypt${_N}${_R}${_P}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        kind, n, r, p, salt, digest = stored.split("$")
        if kind != "scrypt":
            return False
        got = hashlib.scrypt(password.encode("utf-8"), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
                             dklen=len(base64.b64decode(digest)))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got, base64.b64decode(digest))


def _waste_time(password: str) -> None:
    global _DUMMY
    if _DUMMY is None:
        _DUMMY = hash_password(secrets.token_urlsafe(12))
    verify_password(password, _DUMMY)


def policy_problem(user_id: str, password: str) -> str | None:
    """비밀번호 규칙: 8자 이상, 영문과 숫자를 함께, 아이디(3자 이상)를 담지 않음, 공백 없음."""
    if len(password) < MIN_LENGTH:
        return f"비밀번호는 {MIN_LENGTH}자 이상이어야 해요"
    if len(password) > 128:
        return "비밀번호는 128자까지예요"
    if any(ch.isspace() for ch in password):
        return "비밀번호에 공백을 넣을 수 없어요"
    if not (re.search(r"[A-Za-z]", password) and re.search(r"\d", password)):
        return "비밀번호에는 영문과 숫자를 함께 넣어 주세요"
    if user_id and len(user_id) >= 3 and user_id.lower() in password.lower():
        return "비밀번호에 아이디를 넣을 수 없어요"
    return None


# ---------- 상태 ----------

def enabled(conn: psycopg.Connection) -> bool:
    """비밀번호가 한 사람이라도 있으면 화면 서버가 로그인을 요구해요."""
    if conn.execute("select to_regclass('app_user_credentials')").fetchone()[0] is None:
        return False                    # 마이그레이션 전 DB
    return conn.execute("select exists (select 1 from app_user_credentials)").fetchone()[0]


@dataclass(frozen=True)
class LoginStatus:
    user_id: str
    has_password: bool
    must_change: bool
    password_set_at: dt.datetime | None
    last_login: dt.datetime | None
    failures: int

    @property
    def locked(self) -> bool:
        return self.failures >= MAX_FAILURES

    @property
    def label(self) -> str:
        """사용자 목록의 로그인 칸."""
        if not self.has_password:
            return "비밀번호 없음"
        if self.locked:
            return "잠김"
        return "첫 변경 필요" if self.must_change else "사용"


STATUS_SQL = "select user_id, has_password, must_change, password_set_at, last_login, failures from login_status_v"


def status(conn: psycopg.Connection, user_id: str) -> LoginStatus | None:
    row = conn.execute(STATUS_SQL + " where user_id = %s", (user_id,)).fetchone()
    return LoginStatus(*row) if row else None


def statuses(conn: psycopg.Connection) -> dict[str, LoginStatus]:
    return {r[0]: LoginStatus(*r) for r in conn.execute(STATUS_SQL)}


def _stored(conn, user_id: str) -> tuple[str, bool] | None:
    return conn.execute("select pw_hash, must_change from app_user_credentials where user_id = %s"
                        " order by row_id desc limit 1", (user_id,)).fetchone()


def _event(conn, user_id: str, kind: str, detail: str | None = None) -> None:
    conn.execute("insert into login_events (user_id, kind, detail) values (%s, %s, %s)",
                 (user_id[:USER_ID_MAX], kind, detail))


# ---------- 로그인 ----------

@dataclass(frozen=True)
class Signed:
    user_id: str
    must_change: bool


WRONG = "아이디나 비밀번호가 맞지 않아요"


def sign_in(conn: psycopg.Connection, user_id: str, password: str, day: dt.date) -> Signed:
    """맞으면 로그인 기록을 남기고 돌려줘요. 틀리면 실패 기록을 남기고 LoginError. 어느 쪽인지(아이디가 없는지, 비밀번호가
    틀렸는지)는 말하지 않아요. `conn`은 쓰기 연결(autocommit)이어야 해요: 실패도 남아야 하니까요."""
    user_id = (user_id or "").strip()
    if not user_id or len(user_id) > USER_ID_MAX or any(ch.isspace() for ch in user_id):
        _waste_time(password or "")
        raise LoginError(WRONG)
    stored = _stored(conn, user_id)
    if stored is None:
        _waste_time(password or "")
        _event(conn, user_id, "LOGIN_FAIL", "비밀번호 없음")
        raise LoginError(WRONG)
    now = status(conn, user_id)
    if now is not None and now.locked:
        _event(conn, user_id, "LOGIN_FAIL", "잠김")
        raise LoginError(f"{MAX_FAILURES}번 틀려서 잠겼어요. 권한 관리자에게 잠금 해제를 요청해 주세요")
    if not verify_password(password or "", stored[0]):
        _event(conn, user_id, "LOGIN_FAIL", "비밀번호 틀림")
        left = MAX_FAILURES - (now.failures + 1 if now else 1)
        raise LoginError(WRONG + (f" ({left}번 더 틀리면 잠겨요)" if 0 < left <= 2 else
                                  ". 이제 잠겼어요. 권한 관리자에게 잠금 해제를 요청해 주세요" if left <= 0 else ""))
    p = sr.profile(conn, user_id, day)
    if p is None or not p.active:
        _event(conn, user_id, "LOGIN_FAIL", "사용 중이 아님")
        raise LoginError(f"{user_id}는 {sr.USER_STATUSES.get(p.status, p.status) if p else '등록되지 않은'} 사용자라 "
                         "로그인할 수 없어요")
    _event(conn, user_id, "LOGIN_OK")
    return Signed(user_id, stored[1])


def sign_out(conn: psycopg.Connection, user_id: str) -> None:
    _event(conn, user_id, "LOGOUT")


# ---------- 비밀번호 정하기 ----------

def set_password(conn: psycopg.Connection, user_id: str, password: str, today: dt.date, *,
                 reason: str | None = None, must_change: bool | None = None) -> bool:
    """비밀번호를 정해요. 본인 것은 누구나(처음 쓰는 사람 포함), 남의 것은 권한 관리자만. 남이 정한 비밀번호는 기본으로 첫
    로그인 때 바꿔야 해요. 첫 비밀번호는 본인 것이어야 해요(남의 것부터 정하면 정한 사람이 로그인하지 못해요).
    돌려주는 값: 이번에 로그인이 켜졌는지."""
    by = approval.actor()
    problem = policy_problem(user_id, password)
    if problem:
        raise LoginError(problem)
    with conn.transaction():
        sr._lock(conn)
        first = not enabled(conn)
        if conn.execute("select 1 from app_users where user_id = %s", (user_id,)).fetchone() is None:
            raise LoginError(f"등록되지 않은 사용자예요: {user_id}")
        if user_id != by:
            if first:
                raise LoginError(f"첫 비밀번호는 본인({by}) 것부터 정해 주세요. 비밀번호가 생기면 화면이 로그인을 요구하는데, "
                                 "남의 것부터 정하면 정한 사람이 로그인하지 못해요")
            sr._admin(conn, today)
        p = sr.profile(conn, user_id, today)
        if p is None or not p.active:
            raise LoginError(f"사용 중인 사용자만 비밀번호를 정해요: {user_id}")
        change = (user_id != by) if must_change is None else must_change
        conn.execute("insert into app_user_credentials (user_id, pw_hash, must_change, changed_by, reason)"
                     " values (%s, %s, %s, %s, %s)", (user_id, hash_password(password), change, by,
                                                      (reason or "").strip() or None))
        audit.record(conn, "USER_PASSWORD", target=user_id,
                     detail={"must_change": change, "first": first, "reason": (reason or "").strip() or None})
    return first


def change_own(conn: psycopg.Connection, user_id: str, current: str, new: str, today: dt.date) -> None:
    """로그인한 사람이 자기 비밀번호를 바꿔요(첫 로그인 때 변경 필요면 꼭). 지금 비밀번호를 한 번 더 확인해요.
    부르는 쪽이 그 사람으로 행동해야 해요(audit.acting_as)."""
    if approval.actor() != user_id:
        raise LoginError("자기 비밀번호만 바꿀 수 있어요")
    stored = _stored(conn, user_id)
    if stored is None or not verify_password(current or "", stored[0]):
        raise LoginError("지금 비밀번호가 맞지 않아요")
    if verify_password(new or "", stored[0]):
        raise LoginError("새 비밀번호가 지금 것과 같아요")
    set_password(conn, user_id, new, today, reason="본인 변경", must_change=False)


def unlock(conn: psycopg.Connection, user_id: str, today: dt.date, *, reason: str | None = None) -> None:
    """잠긴 사용자를 풀어요(권한 관리자). 틀린 횟수가 처음부터 다시 세져요."""
    with conn.transaction():
        sr._lock(conn)
        sr._admin(conn, today)
        now = status(conn, user_id)
        if now is None:
            raise LoginError(f"등록되지 않은 사용자예요: {user_id}")
        if not now.locked:
            raise LoginError(f"{user_id}는 잠겨 있지 않아요 (틀린 횟수 {now.failures}번)")
        _event(conn, user_id, "UNLOCK", (reason or "").strip() or None)
        audit.record(conn, "USER_UNLOCK", target=user_id,
                     detail={"failures": now.failures, "reason": (reason or "").strip() or None})
