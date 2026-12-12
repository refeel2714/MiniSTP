"""사용자 마스터와 화면 권한 (R-155, ERD v2.48, 12/12 사용자 "사용자 마스터 및 화면별 권한 관리 화면").

권한은 두 층이에요.
- 화면 권한(이 모듈): 어느 화면을 보고(조회) 어느 화면의 처리 버튼을 누르는지(조회·처리). 권한 그룹(P01 …)에
  대표 화면마다 권한 없음·조회·조회·처리를 주고, 사용자를 그룹에 배정해요. 여러 그룹이면 가장 넓은 권한이에요.
  딸린 화면(번호 끝자리 1~9)은 대표 화면(끝자리 0)을 따라요.
- 결재 권한(approval.py, R-99): 어느 계좌에서 주문을 쓰고 얼마까지 승인하는지(1건 한도, 셀프 승인). 그대로 따로 둬요.
  처리 버튼은 두 층을 다 봐요: 주문 작성 화면에 조회·처리가 있어도 그 계좌의 주문 작성 권한이 없으면 잠겨요.

사용자 정보(이름·부서·상태)는 적용시작일 이력이고, 정지·퇴사한 사용자는 화면도 결재 권한도 쓰지 못해요.
삭제는 퇴사 행이에요(지난 기록에는 이름이 남아요).

켜지는 때: 사용자 그룹 배정이 한 행이라도 생기면 그때부터 화면 권한을 검사해요. 그 전에는 지금처럼 모든 화면이 열려
있어요(마이그레이션 직후 동작이 같게). 배정 이력은 지우지 않으므로 한 번 켜지면 꺼지지 않아요.
잠김 방지: 모든 계좌의 권한 관리(RIGHTS_ADMIN) 권한이 있는 사용 중 사용자는 그룹과 상관없이 이 관리 화면(STP-5200)을
늘 조회·처리해요.
시스템 관리자 고유 화면(ADMIN_ONLY, 시스템 상태 STP-0700): 시스템 관리 권한(SYS_ADMIN, 결재 권한 층)이 있는 사람만 열어요.
그룹에 주지 않고, 예전에 준 행이 있어도 보지 않아요(12/12 사용자 "시스템 관리자 고유권한으로").

화면 권한은 화면 서버가 지켜요(메뉴·바로 가기에서 빼고, 조회·처리 트랜잭션을 거부). 명령(CLI)은 이 PC의 운영자라서
화면 권한을 보지 않고, 결재 권한과 사용자 상태만 봐요.
"""
import datetime as dt
import re
from dataclasses import dataclass, field

import psycopg

from . import approval, audit
from .ops import OpsError

ACCESS = {"NONE": "권한 없음", "READ": "조회", "WRITE": "조회·처리"}
RANK = {"NONE": 0, "READ": 1, "WRITE": 2}
USER_STATUSES = {"ACTIVE": "사용", "LOCKED": "정지", "RETIRED": "퇴사"}
MANAGE_SCREEN = "STP-5200"          # 사용자·권한 화면: 권한 관리자는 늘 열어요
OPEN_TO_ALL = {"STP-0100": "READ"}  # 화면 안내: 처음 쓰는 사람의 길잡이라 사용 중인 사용자는 그룹과 상관없이 조회
# 시스템 관리자 고유 화면: 시스템 관리 권한(SYS_ADMIN)이 있는 사람만 조회·처리하고 권한 그룹에는 주지 않아요.
# 화면이 아직 없는 번호를 적어 두어도 괜찮아요(그 화면이 생기면 그때부터 지켜요).
ADMIN_ONLY = frozenset({"STP-0700"})   # 시스템 상태: 접속 DB·스키마 판·운영 폴더 커밋·서버 모드
ADMIN_ONLY_WHY = "시스템 관리자 고유 (시스템 관리 권한자만)"
SCREEN_RE = re.compile(r"^STP-\d{3}0$")
ROLE_RE = re.compile(r"^P\d{2}$")


class ScreenRightsError(OpsError):
    pass


def base_screen(screen_id: str) -> str:
    """딸린 화면(STP-ABCD, D가 1~9)은 대표 화면(STP-ABC0)의 권한을 따라요."""
    return screen_id[:-1] + "0"


# ---------- 사용자 마스터 ----------

@dataclass(frozen=True)
class UserProfile:
    user_id: str
    name: str
    dept: str | None
    status: str
    status_from: dt.date | None

    @property
    def active(self) -> bool:
        return self.status == "ACTIVE"


PROFILE_SQL = """
    select u.user_id, coalesce(p.name, u.name), p.dept, coalesce(p.status, 'ACTIVE'), p.effective_from
      from app_users u
      left join lateral (select x.name, x.dept, x.status, x.effective_from from app_user_profiles x
                          where x.user_id = u.user_id and x.effective_from <= %(day)s
                          order by x.effective_from desc, x.row_id desc limit 1) p on true"""


def profile(conn: psycopg.Connection, user_id: str, day: dt.date) -> UserProfile | None:
    row = conn.execute(PROFILE_SQL + " where u.user_id = %(uid)s", {"day": day, "uid": user_id}).fetchone()
    return UserProfile(*row) if row else None


def users(conn: psycopg.Connection, day: dt.date) -> list[UserProfile]:
    return [UserProfile(*r) for r in conn.execute(PROFILE_SQL + " order by u.user_id", {"day": day})]


def _lock(conn) -> None:
    conn.execute("select pg_advisory_xact_lock(hashtext('ministp.rights'))")   # 결재 권한과 같은 잠금


def _admin(conn, today: dt.date) -> str:
    """사용자·그룹·화면 권한은 모든 계좌의 권한 관리 권한자만 바꿔요. 권한 관리자가 아직 없으면 먼저 정해야 해요."""
    by = approval.actor()
    admins = conn.execute("select count(*) from user_rights_v where right_code = 'RIGHTS_ADMIN'").fetchone()[0]
    if not admins:
        raise ScreenRightsError("권한 관리자가 아직 없어요. 먼저 결재 권한에서 권한 관리(RIGHTS_ADMIN)를 정해 주세요")
    if "RIGHTS_ADMIN" not in approval.rights_of(conn, by, None, today):
        raise ScreenRightsError(f"{by}에게 모든 계좌의 권한 관리 권한이 없어요")
    return by


def add_user(conn: psycopg.Connection, user_id: str, name: str, today: dt.date, *, dept: str | None = None) -> None:
    """사용자 등록(결재의 user add와 같은 규칙: 첫 사용자는 누구나, 그 뒤로는 권한 관리자). 부서를 주면 정보 이력 첫 행도."""
    with conn.transaction():
        approval.add_user(conn, user_id, name, today)
        if dept and dept.strip():
            conn.execute("insert into app_user_profiles (user_id, name, dept, status, effective_from, changed_by, reason)"
                         " values (%s, %s, %s, 'ACTIVE', %s, %s, '등록')",
                         (user_id, name, dept.strip(), today, approval.actor()))


def set_profile(conn: psycopg.Connection, user_id: str, today: dt.date, *, name: str | None = None,
                dept: str | None = None, status: str | None = None, effective_from: dt.date | None = None,
                reason: str | None = None) -> UserProfile:
    """이름·부서·상태를 바꿔요(새 행). 비운 값은 그대로이고, 부서를 '-'로 주면 비워요. 자기 자신은 정지·퇴사하지 못해요."""
    if status is not None and status not in USER_STATUSES:
        raise ScreenRightsError(f"상태는 {', '.join(USER_STATUSES)} 중 하나예요: {status}")
    since = effective_from or today
    with conn.transaction():
        _lock(conn)
        by = _admin(conn, today)
        now = profile(conn, user_id, since)
        if now is None:
            raise ScreenRightsError(f"등록되지 않은 사용자예요: {user_id}")
        new_name = (name or "").strip() or now.name
        new_dept = now.dept if dept is None else (None if dept.strip() in ("", "-") else dept.strip())
        new_status = status or now.status
        if (new_name, new_dept, new_status) == (now.name, now.dept, now.status):
            raise ScreenRightsError("바뀐 게 없어요")
        if new_status != "ACTIVE" and user_id == by:
            raise ScreenRightsError("자기 자신은 정지·퇴사하지 못해요. 다른 권한 관리자가 해요")
        if new_status == "RETIRED" and not (reason or "").strip():
            raise ScreenRightsError("퇴사(삭제)에는 사유를 적어요")
        conn.execute("insert into app_user_profiles (user_id, name, dept, status, effective_from, changed_by, reason)"
                     " values (%s, %s, %s, %s, %s, %s, %s)",
                     (user_id, new_name, new_dept, new_status, since, by, reason))
        audit.record(conn, "USER_SET", target=user_id,
                     detail={"name": new_name, "dept": new_dept, "status": new_status, "effective_from": since,
                             "reason": reason})
    return UserProfile(user_id, new_name, new_dept, new_status, since)


# ---------- 권한 그룹과 화면 권한 ----------

@dataclass(frozen=True)
class Role:
    role_id: str
    name: str
    description: str | None
    in_use: bool


def roles(conn: psycopg.Connection, *, in_use_only: bool = False) -> list[Role]:
    return [Role(*r) for r in conn.execute(
        "select role_id, name, description, in_use from screen_roles_v"
        + (" where in_use" if in_use_only else "") + " order by role_id")]


def get_role(conn: psycopg.Connection, role_id: str) -> Role:
    row = conn.execute("select role_id, name, description, in_use from screen_roles_v where role_id = %s",
                       (role_id,)).fetchone()
    if row is None:
        raise ScreenRightsError(f"없는 권한 그룹이에요: {role_id}")
    return Role(*row)


def next_role_id(conn: psycopg.Connection) -> str:
    from . import terms
    return terms.next_id(conn, "role")     # P01, P02 … (자동 채번 미리 보기와 같은 규칙)


def _name_free(conn, name: str, role_id: str | None) -> None:
    if conn.execute("select 1 from screen_roles_v where in_use and name = %s and role_id is distinct from %s",
                    (name, role_id)).fetchone():
        raise ScreenRightsError(f"같은 이름의 권한 그룹이 있어요: {name}")


def add_role(conn: psycopg.Connection, name: str, today: dt.date, *, description: str | None = None) -> Role:
    name, description = (name or "").strip(), (description or "").strip() or None
    if not name:
        raise ScreenRightsError("권한 그룹명을 적어요")
    with conn.transaction():
        _lock(conn)
        by = _admin(conn, today)
        _name_free(conn, name, None)
        role_id = next_role_id(conn)
        conn.execute("insert into screen_roles (role_id, created_by) values (%s, %s)", (role_id, by))
        conn.execute("insert into screen_role_versions (role_id, name, description, in_use, changed_by)"
                     " values (%s, %s, %s, true, %s)", (role_id, name, description, by))
        audit.record(conn, "ROLE_ADD", target=role_id, detail={"name": name, "description": description})
    return Role(role_id, name, description, True)


def set_role(conn: psycopg.Connection, role_id: str, today: dt.date, *, name: str | None = None,
             description: str | None = None, in_use: bool | None = None, reason: str | None = None) -> Role:
    """이름·설명·사용 여부를 바꿔요(새 행). 사용 안 함(삭제)이면 배정된 사용자도 그 그룹의 화면 권한을 잃어요."""
    with conn.transaction():
        _lock(conn)
        by = _admin(conn, today)
        now = get_role(conn, role_id)
        new = Role(role_id, (name or "").strip() or now.name,
                   now.description if description is None else (description.strip() or None),
                   now.in_use if in_use is None else in_use)
        if new == now:
            raise ScreenRightsError("바뀐 게 없어요")
        if new.in_use:
            _name_free(conn, new.name, role_id)
        if not new.in_use and not (reason or "").strip():
            raise ScreenRightsError("사용 안 함(삭제)에는 사유를 적어요")
        conn.execute("insert into screen_role_versions (role_id, name, description, in_use, changed_by, reason)"
                     " values (%s, %s, %s, %s, %s, %s)", (role_id, new.name, new.description, new.in_use, by, reason))
        audit.record(conn, "ROLE_SET", target=role_id,
                     detail={"name": new.name, "description": new.description, "in_use": new.in_use, "reason": reason})
    return new


def role_screens(conn: psycopg.Connection, role_id: str) -> dict[str, str]:
    """그룹의 지금 화면 권한 (행이 없는 화면은 권한 없음)."""
    return dict(conn.execute("select screen_id, access from role_screens_v where role_id = %s", (role_id,)).fetchall())


def set_screens(conn: psycopg.Connection, role_id: str, screen_ids: list[str], access: str, today: dt.date, *,
                reason: str | None = None, known: set[str] | None = None) -> list[str]:
    """그룹의 화면 권한을 바꿔요(화면마다 새 행). 이미 그 권한인 화면은 건너뛰고, 바꾼 화면을 돌려줘요.
    `known`: 있는 대표 화면 번호 (화면 서버가 화면 정의에서 줘요). 없으면 번호 모양만 봐요."""
    if access not in ACCESS:
        raise ScreenRightsError(f"화면 권한은 {', '.join(ACCESS)} 중 하나예요: {access}")
    ids = list(dict.fromkeys(s.strip().upper() for s in screen_ids if s and s.strip()))
    if not ids:
        raise ScreenRightsError("바꿀 화면을 골라요")
    for sid in ids:
        if not SCREEN_RE.match(sid):
            raise ScreenRightsError(f"화면 권한은 대표 화면(번호 끝자리 0)에만 줘요: {sid}")
        if known is not None and sid not in known:
            raise ScreenRightsError(f"없는 화면이에요: {sid}")
        if sid in ADMIN_ONLY:
            raise ScreenRightsError(f"{sid}는 시스템 관리자 고유 화면이라 권한 그룹에 주지 않아요."
                                    " 모든 계좌의 권한 관리 권한자만 열어요")
    with conn.transaction():
        _lock(conn)
        by = _admin(conn, today)
        role = get_role(conn, role_id)
        if not role.in_use:
            raise ScreenRightsError(f"사용 안 함인 권한 그룹이에요: {role_id}")
        now = role_screens(conn, role_id)
        changed = [sid for sid in ids if now.get(sid, "NONE") != access]
        if not changed:
            raise ScreenRightsError(f"고른 화면은 이미 모두 '{ACCESS[access]}'예요")
        with conn.cursor() as cur:
            cur.executemany("insert into role_screens (role_id, screen_id, access, changed_by, reason)"
                            " values (%s, %s, %s, %s, %s)", [(role_id, sid, access, by, reason) for sid in changed])
        audit.record(conn, "ROLE_SCREEN", target=role_id, detail={"access": access, "screens": changed, "reason": reason})
    return changed


def members(conn: psycopg.Connection, role_id: str) -> list[str]:
    return [u for (u,) in conn.execute("select user_id from user_roles_v where role_id = %s order by user_id",
                                       (role_id,))]


def user_role_ids(conn: psycopg.Connection, user_id: str) -> list[str]:
    return [r for (r,) in conn.execute("select role_id from user_roles_v where user_id = %s order by role_id",
                                       (user_id,))]


def assign(conn: psycopg.Connection, role_id: str, user_ids: list[str], today: dt.date, *, reason: str | None = None,
           revoke: bool = False) -> list[str]:
    """사용자를 그룹에 넣거나(revoke면 빼요). 하나라도 안 되면 아무것도 바꾸지 않아요. 처음 배정하는 순간 화면 권한 검사가 켜져요."""
    ids = list(dict.fromkeys(u.strip() for u in user_ids if u and u.strip()))
    if not ids:
        raise ScreenRightsError("사용자를 골라요")
    with conn.transaction():
        _lock(conn)
        by = _admin(conn, today)
        role = get_role(conn, role_id)
        if not role.in_use and not revoke:
            raise ScreenRightsError(f"사용 안 함인 권한 그룹이에요: {role_id}")
        now = set(members(conn, role_id))
        for uid in ids:
            p = profile(conn, uid, today)
            if p is None:
                raise ScreenRightsError(f"등록되지 않은 사용자예요: {uid}")
            if revoke and uid not in now:
                raise ScreenRightsError(f"{uid}는 {role_id} {role.name}에 배정돼 있지 않아요")
            if not revoke and uid in now:
                raise ScreenRightsError(f"{uid}는 이미 {role_id} {role.name}에 있어요")
            if not revoke and not p.active:
                raise ScreenRightsError(f"{uid}는 {USER_STATUSES[p.status]} 상태라 배정하지 않아요")
        with conn.cursor() as cur:
            cur.executemany("insert into user_roles (user_id, role_id, granted, changed_by, reason)"
                            " values (%s, %s, %s, %s, %s)", [(u, role_id, not revoke, by, reason) for u in ids])
        for uid in ids:
            audit.record(conn, "ROLE_UNASSIGN" if revoke else "ROLE_ASSIGN", target=uid,
                         detail={"role": role_id, "reason": reason})
    return ids


# ---------- 누가 무엇을 (화면 서버가 요청마다 물어요) ----------

def enforced(conn: psycopg.Connection) -> bool:
    """사용자 그룹 배정이 한 번이라도 있었으면 화면 권한을 검사해요 (이력은 지우지 않아 한 번 켜지면 그대로)."""
    return conn.execute("select exists (select 1 from user_roles)").fetchone()[0]


@dataclass(frozen=True)
class Access:
    """한 사용자의 화면 권한. level()이 화면마다 NONE · READ · WRITE를 돌려줘요."""
    user_id: str
    enforced: bool
    profile: UserProfile | None
    admin: bool                                       # 모든 계좌의 권한 관리 (관리 화면은 늘 열림)
    levels: dict[str, str] = field(default_factory=dict)   # 대표 화면 -> 배정된 그룹들 중 가장 넓은 권한
    roles: tuple[tuple[str, str], ...] = ()           # (그룹 ID, 그룹명)
    sysadmin: bool = False                            # 시스템 관리 (SYS_ADMIN): 시스템 관리자 고유 화면

    @property
    def blocked(self) -> str:
        """화면을 하나도 못 쓰는 까닭 (없으면 빈 글자)."""
        if self.profile is not None and not self.profile.active:
            return f"{self.user_id}는 {USER_STATUSES[self.profile.status]} 상태예요"
        if self.enforced and self.profile is None:
            return f"{self.user_id}는 등록되지 않은 사용자예요. 권한 관리자에게 사용자 등록과 권한 그룹 배정을 요청해 주세요"
        return ""

    def level(self, screen_id: str) -> str:
        if self.blocked:
            return "NONE"
        if not self.enforced:
            return "WRITE"
        base = base_screen(screen_id)
        if base in ADMIN_ONLY:
            return "WRITE" if self.sysadmin else "NONE"
        lv = self.levels.get(base, "NONE")
        if RANK[OPEN_TO_ALL.get(base, "NONE")] > RANK[lv]:
            lv = OPEN_TO_ALL[base]
        if self.admin and base == MANAGE_SCREEN:
            lv = "WRITE"
        return lv

    def can_read(self, screen_id: str) -> bool:
        return RANK[self.level(screen_id)] >= RANK["READ"]

    def can_write(self, screen_id: str) -> bool:
        return self.level(screen_id) == "WRITE"


def access_of(conn: psycopg.Connection, user_id: str, day: dt.date) -> Access:
    p = profile(conn, user_id, day)
    on = enforced(conn)
    rights = approval.rights_of(conn, user_id, None, day) if p and p.active else {}
    admin, sysadmin = "RIGHTS_ADMIN" in rights, "SYS_ADMIN" in rights
    levels: dict[str, str] = {}
    got = conn.execute("""
        select r.role_id, v.name, s.screen_id, s.access
          from user_roles_v r join screen_roles_v v using (role_id)
          left join role_screens_v s on s.role_id = r.role_id
         where r.user_id = %s order by r.role_id""", (user_id,)).fetchall()
    names: dict[str, str] = {}
    for rid, name, sid, acc in got:
        names[rid] = name
        if sid and RANK[acc] > RANK[levels.get(sid, "NONE")]:
            levels[sid] = acc
    return Access(user_id, on, p, admin, levels, tuple(names.items()), sysadmin)


def effective_screens(conn: psycopg.Connection, user_id: str, screen_ids: list[str]) -> list[tuple[str, str, str]]:
    """사용자의 대표 화면별 권한과 근거 그룹: (화면, 권한, 근거). 권한 없음인 화면도 들어 있어요."""
    rows = conn.execute("""
        select s.screen_id, s.access, r.role_id, v.name
          from user_roles_v r join screen_roles_v v using (role_id)
          join role_screens_v s on s.role_id = r.role_id
         where r.user_id = %s and s.access <> 'NONE'""", (user_id,)).fetchall()
    best: dict[str, tuple[str, list[str]]] = {}
    for sid, acc, rid, name in rows:
        lv, why = best.get(sid, ("NONE", []))
        if RANK[acc] > RANK[lv]:
            best[sid] = (acc, [f"{rid} {name}"])
        elif acc == lv:
            why.append(f"{rid} {name}")
    for sid, floor in OPEN_TO_ALL.items():
        if RANK[floor] > RANK[best.get(sid, ("NONE", []))[0]]:
            best[sid] = (floor, ["누구나 (화면 안내)"])
    for sid in ADMIN_ONLY:                       # 그룹 행은 보지 않아요 (권한은 Access.level이 관리자 여부로 정해요)
        best[sid] = ("NONE", [ADMIN_ONLY_WHY])
    return [(sid, best.get(sid, ("NONE", []))[0], ", ".join(best.get(sid, ("NONE", []))[1])) for sid in screen_ids]
