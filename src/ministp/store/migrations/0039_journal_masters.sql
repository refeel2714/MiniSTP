-- title: 분개 모형·계정과목 관리: 세목 계정, 계정 변경 이력, 모형 변경 이력과 사용자 모형
-- erd: 2.39
-- changes-data: common_codes
--
-- ERD v2.38 -> v2.39 (스펙 R-152 v1.99, 12/12 사용자 '분개모형 CRUD, 계정코드 마스터 관리', 결정 '출력에 반영').
-- 원장 엔진은 지금처럼 기본 계정(코드의 계정과목 24개)과 코드의 분개 모형(JT-01~)으로 분개하고 저장한다. 바뀌는 것은
-- 그 전표를 밖으로 보여 줄 때(분개 조회, ERP 전표)의 계정이다.
-- * 세목 계정: 기본 계정 아래 세목(코드 넷째 자리 1~9, 스펙 D4)을 사용자가 만든다(accounts_chart.parent_code).
--   정상잔액 방향은 상위 계정과 같다. 원장 전표 줄은 세목을 쓰지 않는다.
-- * 계정 변경 이력(accounts_chart_history): 계정명·사용 여부를 고치면 행을 더한다. 현재 값은 뷰 accounts_chart_v.
--   계정명은 지난 전표에도 같이 보이는 표시값이라 적용시작일 없이 바로 바뀐다(코드의 뜻은 바뀌지 않음, R-04).
-- * 분개 모형 관리(journal_templates, journal_template_versions, journal_template_lines): 기본 모형(JT-)을 고치면
--   적용시작일로 새 버전을 쌓고(이름·참고·줄마다 기본 계정 또는 그 세목), 사용자 모형(JU-)은 기본 모형 하나를 바탕으로
--   조건(자산 유형·시장)을 더해 만든다. 같은 전표에 맞는 모형이 여럿이면 조건이 가장 구체적인 모형의 계정을 쓴다.
--   줄의 차대·금액 산식은 기본 모형을 따르고 바꾸지 않는다(금액은 원장 코드가 계산).
-- 넷 다 수정·삭제·비우기 금지. 적용 직후에는 행이 없어서 화면·ERP 전표는 전과 같다. 기존 행은 바뀌지 않고
-- accounts_chart에 빈 칸 하나가 늘고, 공통코드는 감사 행위 넷이 는다.

alter table accounts_chart add column if not exists parent_code text references accounts_chart (code);
alter table accounts_chart add constraint accounts_chart_parent_check check (
    parent_code is null or (left(code, 3) = left(parent_code, 3) and right(code, 1) <> '0' and right(parent_code, 1) = '0'));

create table if not exists accounts_chart_history (
    id         bigserial primary key,
    code       text not null references accounts_chart (code),
    name       text not null check (length(btrim(name)) between 1 and 40),
    in_use     boolean not null,
    reason     text not null check (length(btrim(reason)) > 0),
    set_by     text not null check (set_by <> ''),
    created_at timestamptz not null default now()
);
create index if not exists accounts_chart_history_code_idx on accounts_chart_history (code, id);

create or replace view accounts_chart_v as
select a.code, coalesce(h.name, a.name) as name, a.normal_side, coalesce(h.in_use, a.in_use) as in_use, a.parent_code,
       h.created_at as changed_at
  from accounts_chart a
  left join lateral (select x.name, x.in_use, x.created_at from accounts_chart_history x where x.code = a.code
                      order by x.id desc limit 1) h on true;

-- 세목은 기본 계정(상위가 없는 계정) 바로 아래 하나 층이고, 정상잔액 방향은 상위 계정과 같다.
create or replace function ministp_account_parent() returns trigger language plpgsql as $$
declare p record;
begin
    if new.parent_code is null then
        return new;
    end if;
    select parent_code, normal_side into p from accounts_chart where code = new.parent_code;
    if p.parent_code is not null or p.normal_side <> new.normal_side then
        raise exception 'accounts_chart %: a sub-account sits right under a base account and keeps its normal side',
            new.code using errcode = 'check_violation';
    end if;
    return new;
end $$;

create table if not exists journal_templates (
    code       text primary key check (code ~ '^(JT|JU)-[0-9]{2,3}$'),
    base_code  text references journal_templates (code),
    created_by text not null check (created_by <> ''),
    created_at timestamptz not null default now(),
    check ((code like 'JU-%') = (base_code is not null)),
    check (base_code is null or base_code like 'JT-%')
);

create table if not exists journal_template_versions (
    id             bigserial primary key,
    code           text not null references journal_templates (code),
    effective_from date not null,
    name           text not null check (length(btrim(name)) between 1 and 40),
    asset_type     text check (asset_type in ('STOCK', 'ETF')),
    market         text check (market in ('KOSPI', 'KOSDAQ')),
    note           text not null default '',
    in_use         boolean not null,
    reason         text not null check (length(btrim(reason)) > 0),
    set_by         text not null check (set_by <> ''),
    created_at     timestamptz not null default now()
);
create index if not exists journal_template_versions_key_idx on journal_template_versions (code, effective_from, id);

create table if not exists journal_template_lines (
    version_id   bigint not null references journal_template_versions (id),
    seq          integer not null check (seq > 0),
    side         char(1) not null check (side in ('D', 'C')),
    base_account text references accounts_chart (code),
    account_code text references accounts_chart (code),
    amount       text not null,
    rule         text not null default '',
    primary key (version_id, seq),
    check ((base_account is null) = (account_code is null))
);

-- 모형 줄의 계정은 그 줄의 기본 계정이나 그 세목이다.
create or replace function ministp_template_line_account() returns trigger language plpgsql as $$
begin
    if new.account_code is distinct from new.base_account
       and not exists (select 1 from accounts_chart a where a.code = new.account_code and a.parent_code = new.base_account) then
        raise exception 'journal_template_lines %/%: account % is neither % nor one of its sub-accounts',
            new.version_id, new.seq, new.account_code, new.base_account using errcode = 'check_violation';
    end if;
    return new;
end $$;

do $$
declare t text;
begin
    if not exists (select 1 from pg_trigger where tgname = 'accounts_chart_parent') then
        create trigger accounts_chart_parent before insert on accounts_chart
            for each row execute function ministp_account_parent();
        create trigger journal_template_lines_account before insert on journal_template_lines
            for each row execute function ministp_template_line_account();
    end if;
    foreach t in array array['accounts_chart_history', 'journal_templates', 'journal_template_versions',
                             'journal_template_lines'] loop
        if not exists (select 1 from pg_trigger where tgname = t || '_append_only') then
            execute format('create trigger %I before update or delete on %I
                            for each row execute function ministp_forbid_change()', t || '_append_only', t);
            execute format('create trigger %I before truncate on %I
                            for each statement execute function ministp_forbid_change()', t || '_no_truncate', t);
        end if;
    end loop;
end $$;

comment on column accounts_chart.parent_code is '상위 계정 (세목만, 기본 계정은 빈칸)';
comment on table accounts_chart_history is '계정과목 변경 이력 (계정명·사용 여부를 고칠 때마다 한 행, 마지막 행이 현재 값, 수정·삭제 불가)';
comment on column accounts_chart_history.id is '행 번호';
comment on column accounts_chart_history.code is '계정코드';
comment on column accounts_chart_history.name is '계정명';
comment on column accounts_chart_history.in_use is '사용 여부';
comment on column accounts_chart_history.reason is '사유';
comment on column accounts_chart_history.set_by is '바꾼 사람';
comment on column accounts_chart_history.created_at is '기록 시각';
comment on view accounts_chart_v is '계정과목 (현재 값: 변경 이력의 마지막 행)';
comment on column accounts_chart_v.code is '계정코드';
comment on column accounts_chart_v.name is '계정명';
comment on column accounts_chart_v.normal_side is '정상잔액 방향 (D 차변 / C 대변)';
comment on column accounts_chart_v.in_use is '사용 여부';
comment on column accounts_chart_v.parent_code is '상위 계정';
comment on column accounts_chart_v.changed_at is '마지막 변경 시각';
comment on table journal_templates is '관리하는 분개 모형 (기본 모형 JT-는 처음 고칠 때, 사용자 모형 JU-는 만들 때 한 행, 수정·삭제 불가)';
comment on column journal_templates.code is '모형 코드';
comment on column journal_templates.base_code is '바탕 기본 모형 (사용자 모형만)';
comment on column journal_templates.created_by is '만든 사람';
comment on column journal_templates.created_at is '기록 시각';
comment on table journal_template_versions is '분개 모형 이력 (적용시작일마다 이름·조건·참고·사용, 수정·삭제 불가)';
comment on column journal_template_versions.id is '버전 번호';
comment on column journal_template_versions.code is '모형 코드';
comment on column journal_template_versions.effective_from is '적용시작일';
comment on column journal_template_versions.name is '이벤트명';
comment on column journal_template_versions.asset_type is '자산 유형 조건 (빈칸은 전체)';
comment on column journal_template_versions.market is '시장 조건 (빈칸은 전체)';
comment on column journal_template_versions.note is '참고';
comment on column journal_template_versions.in_use is '사용 여부';
comment on column journal_template_versions.reason is '사유';
comment on column journal_template_versions.set_by is '바꾼 사람';
comment on column journal_template_versions.created_at is '기록 시각';
comment on table journal_template_lines is '분개 모형 버전의 줄 (차대·금액 산식은 기본 모형 그대로, 계정은 기본 계정이나 그 세목, 수정·삭제 불가)';
comment on column journal_template_lines.version_id is '버전 번호';
comment on column journal_template_lines.seq is '순번';
comment on column journal_template_lines.side is '차대 (D 차변 / C 대변)';
comment on column journal_template_lines.base_account is '기본 계정 (원장이 쓰는 계정, 빈칸은 원 전표를 따름)';
comment on column journal_template_lines.account_code is '보여 줄 계정 (기본 계정이나 그 세목)';
comment on column journal_template_lines.amount is '금액 산식';
comment on column journal_template_lines.rule is '업무 규칙';

insert into common_codes (group_id, code, name, description, sort_order) values
    ('AUDIT_ACTION', 'CHART_ACCOUNT_ADD', '세목 계정 추가', '기본 계정 아래 세목 계정을 만듦 (코드는 상위 계정의 다음 세목)', 106),
    ('AUDIT_ACTION', 'CHART_ACCOUNT_SET', '계정과목 변경', '계정명이나 사용 여부를 바꿈 (이력 한 행)', 107),
    ('AUDIT_ACTION', 'TEMPLATE_ADD', '사용자 분개 모형 추가', '기본 모형 하나에 조건(자산 유형·시장)을 더한 모형을 만듦', 108),
    ('AUDIT_ACTION', 'TEMPLATE_SET', '분개 모형 변경', '모형의 이름·조건·참고·사용이나 줄의 계정을 새 버전으로 쌓음', 109);
