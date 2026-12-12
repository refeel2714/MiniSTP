-- title: 사용자 마스터·화면 권한·로그인: 사용자 정보·상태 이력, 권한 그룹, 그룹별 화면 권한, 사용자 그룹 배정, 비밀번호·로그인 기록
-- erd: 2.47
-- changes-data: code_groups, common_codes
--
-- ERD v2.45 -> v2.47 (스펙 R-154·R-155 v1.112, 12/12 사용자 "사용자 마스터 및 화면별 권한 관리 화면, 결재 권한 화면을 디벨롭").
-- 지금까지 사용자는 결재 권한(user_rights)을 받는 ID와 이름뿐이고, 모든 화면은 누구나 보고 처리 버튼을 눌렀다.
-- 이제 사용자에게 부서와 상태(사용·정지·퇴사)를 이력으로 두고, 화면 권한은 권한 그룹(P01 …)에 화면마다
-- 권한 없음·조회·조회·처리로 주고 사용자를 그룹에 배정한다. 결재 권한(계좌·1건 한도·셀프 승인)은 그대로 따로 둔다.
-- 모두 수정·삭제 금지(이력으로만 쌓음). 사용자 그룹 배정이 한 행이라도 생기면 그때부터 화면 권한을 검사한다
-- (그 전에는 지금처럼 모든 화면이 열려 있어 적용 직후 동작은 같다).
-- 로그인(R-155): 비밀번호 이력과 로그인 기록. 비밀번호가 한 사람이라도 생기면 화면 서버가 로그인을 요구한다
-- (그 전에는 지금처럼 화면 서버를 띄운 PC 로그인 이름이 사용자). 기존 행은 바뀌지 않는다.

-- 사용자 정보 이력: 이름·부서·상태를 적용시작일과 함께 쌓는다. 행이 없으면 app_users의 이름, 상태 사용.
create table app_user_profiles (
    row_id         bigserial primary key,
    user_id        text not null references app_users (user_id),
    name           text not null check (length(btrim(name)) between 1 and 30),
    dept           text check (dept is null or length(btrim(dept)) between 1 and 30),
    status         text not null check (status in ('ACTIVE', 'LOCKED', 'RETIRED')),
    effective_from date not null,
    changed_by     text not null check (changed_by <> ''),
    reason         text,
    created_at     timestamptz not null default now()
);
create index app_user_profiles_user_idx on app_user_profiles (user_id, effective_from);

-- 권한 그룹: ID는 P + 2자리 순번. 이름·설명·사용 여부는 버전 행으로 쌓는다.
create table screen_roles (
    role_id    text primary key check (role_id ~ '^P[0-9]{2}$'),
    created_by text not null check (created_by <> ''),
    created_at timestamptz not null default now()
);

create table screen_role_versions (
    row_id      bigserial primary key,
    role_id     text not null references screen_roles (role_id),
    name        text not null check (length(btrim(name)) between 1 and 30),
    description text check (description is null or length(btrim(description)) between 1 and 200),
    in_use      boolean not null,
    changed_by  text not null check (changed_by <> ''),
    reason      text,
    created_at  timestamptz not null default now()
);
create index screen_role_versions_role_idx on screen_role_versions (role_id, row_id);

-- 그룹별 화면 권한 이력: 그룹 × 대표 화면마다 마지막 행이 지금 권한. 딸린 화면은 대표 화면을 따른다(프로그램).
create table role_screens (
    row_id     bigserial primary key,
    role_id    text not null references screen_roles (role_id),
    screen_id  text not null check (screen_id ~ '^STP-[0-9]{3}0$'),
    access     text not null check (access in ('NONE', 'READ', 'WRITE')),
    changed_by text not null check (changed_by <> ''),
    reason     text,
    created_at timestamptz not null default now()
);
create index role_screens_role_idx on role_screens (role_id, screen_id, row_id);

-- 사용자 그룹 배정 이력: 사용자 × 그룹마다 마지막 행이 배정(granted)이면 지금 그 그룹.
create table user_roles (
    row_id     bigserial primary key,
    user_id    text not null references app_users (user_id),
    role_id    text not null references screen_roles (role_id),
    granted    boolean not null,
    changed_by text not null check (changed_by <> ''),
    reason     text,
    created_at timestamptz not null default now()
);
create index user_roles_user_idx on user_roles (user_id, role_id, row_id);

-- 로그인 (R-155): 비밀번호 이력. 사용자마다 마지막 행이 지금 비밀번호(원문은 저장하지 않고 scrypt 해시만).
-- 한 행이라도 있으면 화면 서버가 로그인을 요구한다.
create table app_user_credentials (
    row_id      bigserial primary key,
    user_id     text not null references app_users (user_id),
    pw_hash     text not null check (pw_hash like 'scrypt$%'),
    must_change boolean not null,
    changed_by  text not null check (changed_by <> ''),
    reason      text,
    created_at  timestamptz not null default now()
);
create index app_user_credentials_user_idx on app_user_credentials (user_id, row_id);

-- 로그인 기록: 성공·실패·로그아웃·잠금 해제. 마지막 성공·잠금 해제·새 비밀번호 뒤의 실패가 5번이면 잠긴다.
create table login_events (
    row_id     bigserial primary key,
    user_id    text not null check (length(user_id) between 1 and 64),
    kind       text not null check (kind in ('LOGIN_OK', 'LOGIN_FAIL', 'LOGOUT', 'UNLOCK')),
    detail     text,
    created_at timestamptz not null default now()
);
create index login_events_user_idx on login_events (user_id, row_id);

do $$
declare t text;
begin
    foreach t in array array['app_user_profiles', 'screen_roles', 'screen_role_versions', 'role_screens', 'user_roles',
                              'app_user_credentials', 'login_events'] loop
        execute format('create trigger %I before update or delete on %I
                        for each row execute function ministp_forbid_change()', t || '_append_only', t);
        execute format('create trigger %I before truncate on %I
                        for each statement execute function ministp_forbid_change()', t || '_no_truncate', t);
    end loop;
end $$;

-- 지금 사용자: 오늘 적용되는 최근 정보 행(없으면 등록 때 이름, 상태 사용).
create view app_users_v as
select u.user_id, coalesce(p.name, u.name) as name, p.dept, coalesce(p.status, 'ACTIVE') as status,
       p.effective_from as status_from, u.created_by, u.created_at
  from app_users u
  left join lateral (select x.name, x.dept, x.status, x.effective_from from app_user_profiles x
                      where x.user_id = u.user_id and x.effective_from <= current_date
                      order by x.effective_from desc, x.row_id desc limit 1) p on true;

-- 지금 권한 그룹: 최근 버전 행.
create view screen_roles_v as
select r.role_id, v.name, v.description, v.in_use, r.created_by, r.created_at
  from screen_roles r
  join lateral (select x.name, x.description, x.in_use from screen_role_versions x
                 where x.role_id = r.role_id order by x.row_id desc limit 1) v on true;

-- 지금 그룹별 화면 권한: 그룹 × 화면마다 최근 행 (권한 없음 행 포함).
create view role_screens_v as
select distinct on (role_id, screen_id) role_id, screen_id, access, changed_by, reason, created_at, row_id
  from role_screens order by role_id, screen_id, row_id desc;

-- 지금 사용자 그룹 배정: 최근 행이 배정이고 그룹이 사용 중인 것.
create view user_roles_v as
select a.user_id, a.role_id, a.changed_by, a.reason, a.created_at, a.row_id
  from (select distinct on (user_id, role_id) * from user_roles order by user_id, role_id, row_id desc) a
  join screen_roles_v r using (role_id)
 where a.granted and r.in_use;

-- 로그인 상태: 비밀번호가 있는지, 첫 변경이 필요한지, 마지막 로그인, 마지막 성공·잠금 해제·새 비밀번호 뒤로 틀린 횟수.
create view login_status_v as
select u.user_id, c.row_id is not null as has_password, coalesce(c.must_change, false) as must_change,
       c.created_at as password_set_at, ok.last_login,
       (select count(*) from login_events f
         where f.user_id = u.user_id and f.kind = 'LOGIN_FAIL'
           and f.created_at > greatest(c.created_at, r.reset_at, '-infinity'::timestamptz))::int as failures
  from app_users u
  left join lateral (select x.row_id, x.must_change, x.created_at from app_user_credentials x
                      where x.user_id = u.user_id order by x.row_id desc limit 1) c on true
  left join lateral (select max(e.created_at) as last_login from login_events e
                      where e.user_id = u.user_id and e.kind = 'LOGIN_OK') ok on true
  left join lateral (select max(e.created_at) as reset_at from login_events e
                      where e.user_id = u.user_id and e.kind in ('LOGIN_OK', 'UNLOCK')) r on true;

insert into code_groups (group_id, name, description, used_by, fixed) values
    ('LOGIN_EVENT', '로그인 기록 종류', '로그인 기록의 종류 (R-155).', 'login_events.kind', true),
    ('USER_STATUS', '사용자 상태', '사용자 마스터의 상태 (R-154). 정지·퇴사한 사용자는 화면도 결재 권한도 쓰지 못해요.', 'app_user_profiles.status', true),
    ('SCREEN_ACCESS', '화면 권한', '권한 그룹이 화면마다 갖는 권한 (R-154). 처리는 조회를 포함해요.', 'role_screens.access', true);
insert into common_codes (group_id, code, name, description, sort_order) values
    ('USER_STATUS', 'ACTIVE', '사용', '화면과 결재 권한을 써요', 1),
    ('USER_STATUS', 'LOCKED', '정지', '잠시 막아 둠. 다시 사용으로 바꿀 수 있어요', 2),
    ('USER_STATUS', 'RETIRED', '퇴사', '더는 쓰지 않음(삭제). 지난 기록의 이름으로는 남아요', 3),
    ('SCREEN_ACCESS', 'NONE', '권한 없음', '메뉴에 보이지 않고 열지 못해요', 1),
    ('SCREEN_ACCESS', 'READ', '조회', '보기만 하고 처리 버튼은 잠겨요', 2),
    ('SCREEN_ACCESS', 'WRITE', '조회·처리', '보고 처리 버튼도 눌러요 (결재 권한이 필요한 버튼은 결재 권한도 봐요)', 3),
    ('AUDIT_ACTION', 'USER_SET', '사용자 정보 변경', '사용자의 이름·부서·상태(사용·정지·퇴사)를 바꿈', 111),
    ('AUDIT_ACTION', 'ROLE_ADD', '권한 그룹 추가', '화면 권한을 묶는 권한 그룹을 만듦', 112),
    ('AUDIT_ACTION', 'ROLE_SET', '권한 그룹 변경', '권한 그룹의 이름·설명·사용 여부를 바꿈', 113),
    ('AUDIT_ACTION', 'ROLE_SCREEN', '화면 권한 변경', '권한 그룹이 화면마다 갖는 권한(권한 없음·조회·조회·처리)을 바꿈', 114),
    ('AUDIT_ACTION', 'ROLE_ASSIGN', '권한 그룹 배정', '사용자를 권한 그룹에 넣음', 115),
    ('AUDIT_ACTION', 'ROLE_UNASSIGN', '권한 그룹 배정 해제', '사용자를 권한 그룹에서 뺌', 116),
    ('AUDIT_ACTION', 'USER_PASSWORD', '비밀번호 설정', '사용자의 비밀번호를 정함 (관리자가 정하면 첫 로그인 때 변경 필요)', 117),
    ('AUDIT_ACTION', 'USER_UNLOCK', '로그인 잠금 해제', '5번 틀려 잠긴 사용자를 풂', 118),
    ('LOGIN_EVENT', 'LOGIN_OK', '로그인', '아이디·비밀번호가 맞아 들어옴', 1),
    ('LOGIN_EVENT', 'LOGIN_FAIL', '로그인 실패', '아이디·비밀번호가 틀렸거나 잠겼거나 쓸 수 없는 사용자', 2),
    ('LOGIN_EVENT', 'LOGOUT', '로그아웃', '스스로 나감', 3),
    ('LOGIN_EVENT', 'UNLOCK', '잠금 해제', '권한 관리자가 잠금을 풂 (틀린 횟수를 처음부터 다시 셈)', 4);

comment on table app_user_profiles is '사용자 정보 이력 (이름·부서·상태, 적용시작일, 수정·삭제 불가)';
comment on column app_user_profiles.row_id is '행 번호';
comment on column app_user_profiles.user_id is '사용자 ID';
comment on column app_user_profiles.name is '이름';
comment on column app_user_profiles.dept is '부서';
comment on column app_user_profiles.status is '상태 (ACTIVE 사용 / LOCKED 정지 / RETIRED 퇴사)';
comment on column app_user_profiles.effective_from is '적용 시작일';
comment on column app_user_profiles.changed_by is '바꾼 사람';
comment on column app_user_profiles.reason is '사유';
comment on column app_user_profiles.created_at is '기록 시각';
comment on table screen_roles is '권한 그룹 (화면 권한을 묶어 사용자에게 주는 단위, ID P + 2자리, 수정·삭제 불가)';
comment on column screen_roles.role_id is '권한 그룹 ID';
comment on column screen_roles.created_by is '만든 사람';
comment on column screen_roles.created_at is '만든 시각';
comment on table screen_role_versions is '권한 그룹 이력 (이름·설명·사용 여부, 바꿀 때마다 한 행, 수정·삭제 불가)';
comment on column screen_role_versions.row_id is '행 번호';
comment on column screen_role_versions.role_id is '권한 그룹 ID';
comment on column screen_role_versions.name is '권한 그룹명';
comment on column screen_role_versions.description is '설명';
comment on column screen_role_versions.in_use is '사용 여부';
comment on column screen_role_versions.changed_by is '바꾼 사람';
comment on column screen_role_versions.reason is '사유';
comment on column screen_role_versions.created_at is '기록 시각';
comment on table role_screens is '그룹별 화면 권한 이력 (그룹 × 대표 화면마다 마지막 행이 지금 권한, 딸린 화면은 대표 화면을 따름, 수정·삭제 불가)';
comment on column role_screens.row_id is '행 번호';
comment on column role_screens.role_id is '권한 그룹 ID';
comment on column role_screens.screen_id is '화면번호';
comment on column role_screens.access is '화면 권한 (NONE 권한 없음 / READ 조회 / WRITE 조회·처리)';
comment on column role_screens.changed_by is '바꾼 사람';
comment on column role_screens.reason is '사유';
comment on column role_screens.created_at is '기록 시각';
comment on table user_roles is '사용자 그룹 배정 이력 (배정·해제마다 한 행, 한 행이라도 있으면 화면 권한을 검사, 수정·삭제 불가)';
comment on column user_roles.row_id is '행 번호';
comment on column user_roles.user_id is '사용자 ID';
comment on column user_roles.role_id is '권한 그룹 ID';
comment on column user_roles.granted is '배정 여부 (거짓이면 해제 행)';
comment on column user_roles.changed_by is '바꾼 사람';
comment on column user_roles.reason is '사유';
comment on column user_roles.created_at is '기록 시각';
comment on view app_users_v is '지금 사용자 (오늘 적용되는 최근 정보 행, 없으면 등록 때 이름·사용)';
comment on column app_users_v.user_id is '사용자 ID';
comment on column app_users_v.name is '이름';
comment on column app_users_v.dept is '부서';
comment on column app_users_v.status is '상태';
comment on column app_users_v.status_from is '상태 적용 시작일';
comment on column app_users_v.created_by is '등록한 사람';
comment on column app_users_v.created_at is '등록 시각';
comment on view screen_roles_v is '지금 권한 그룹 (최근 버전 행)';
comment on column screen_roles_v.role_id is '권한 그룹 ID';
comment on column screen_roles_v.name is '권한 그룹명';
comment on column screen_roles_v.description is '설명';
comment on column screen_roles_v.in_use is '사용 여부';
comment on column screen_roles_v.created_by is '만든 사람';
comment on column screen_roles_v.created_at is '만든 시각';
comment on view role_screens_v is '지금 그룹별 화면 권한 (그룹 × 화면마다 최근 행)';
comment on column role_screens_v.role_id is '권한 그룹 ID';
comment on column role_screens_v.screen_id is '화면번호';
comment on column role_screens_v.access is '화면 권한';
comment on column role_screens_v.changed_by is '바꾼 사람';
comment on column role_screens_v.reason is '사유';
comment on column role_screens_v.created_at is '기록 시각';
comment on column role_screens_v.row_id is '행 번호';
comment on view user_roles_v is '지금 사용자 그룹 배정 (최근 행이 배정이고 그룹이 사용 중)';
comment on column user_roles_v.user_id is '사용자 ID';
comment on column user_roles_v.role_id is '권한 그룹 ID';
comment on column user_roles_v.changed_by is '배정한 사람';
comment on column user_roles_v.reason is '사유';
comment on column user_roles_v.created_at is '배정 시각';
comment on column user_roles_v.row_id is '행 번호';

comment on table app_user_credentials is '비밀번호 이력 (사용자마다 마지막 행이 지금 비밀번호, 원문 없이 해시만, 한 행이라도 있으면 화면이 로그인을 요구, 수정·삭제 불가)';
comment on column app_user_credentials.row_id is '행 번호';
comment on column app_user_credentials.user_id is '사용자 ID';
comment on column app_user_credentials.pw_hash is '비밀번호 해시 (scrypt, 원문은 저장하지 않음)';
comment on column app_user_credentials.must_change is '변경 필요 여부 (관리자가 정한 비밀번호는 첫 로그인 때 바꿈)';
comment on column app_user_credentials.changed_by is '정한 사람';
comment on column app_user_credentials.reason is '사유';
comment on column app_user_credentials.created_at is '기록 시각';
comment on table login_events is '로그인 기록 (성공·실패·로그아웃·잠금 해제, 수정·삭제 불가)';
comment on column login_events.row_id is '행 번호';
comment on column login_events.user_id is '사용자 ID (실패는 입력한 그대로)';
comment on column login_events.kind is '기록 종류 (LOGIN_OK 로그인 / LOGIN_FAIL 실패 / LOGOUT 로그아웃 / UNLOCK 잠금 해제)';
comment on column login_events.detail is '내용';
comment on column login_events.created_at is '기록 시각';
comment on view login_status_v is '로그인 상태 (비밀번호 유무, 변경 필요, 마지막 로그인, 마지막 성공·잠금 해제·새 비밀번호 뒤로 틀린 횟수)';
comment on column login_status_v.user_id is '사용자 ID';
comment on column login_status_v.has_password is '비밀번호 여부';
comment on column login_status_v.must_change is '변경 필요 여부';
comment on column login_status_v.password_set_at is '비밀번호 정한 시각';
comment on column login_status_v.last_login is '마지막 로그인';
comment on column login_status_v.failures is '틀린 횟수';
