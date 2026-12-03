-- title: 법인 정보 이력: 법인명·사업자등록번호·결산월
-- erd: 2.15
-- changes-data: common_codes
--
-- ERD v2.14 -> v2.15 (스펙 D7 v2, 11/29 사용자 결정 "법인은 별도 테이블"). 법인 테이블은 추가 전용이라 등록 때의 별칭을
-- 고칠 수 없다. 그래서 법인 정보를 적용시작일과 함께 쌓는 이력 테이블을 더한다. 화면과 명령은 그날 적용되는 법인명을 쓰고,
-- 정보가 없는 법인은 지금처럼 별칭을 쓴다. 기존 행은 바뀌지 않는다.
-- common_codes는 감사 행위 하나(법인 정보 변경)가 는다.

create table company_profiles (
    id               bigserial primary key,
    company_id       text not null references companies (company_id),
    legal_name       text not null check (length(btrim(legal_name)) between 1 and 100),
    biz_reg_no       text check (biz_reg_no ~ '^[0-9]{10}$'),
    fiscal_end_month smallint not null default 12 check (fiscal_end_month between 1 and 12),
    effective_from   date not null,
    reason           text,
    created_at       timestamptz not null default now()
);
create index company_profiles_company_idx on company_profiles (company_id, effective_from);

create trigger company_profiles_append_only before update or delete on company_profiles
    for each row execute function ministp_forbid_change();
create trigger company_profiles_no_truncate before truncate on company_profiles
    for each statement execute function ministp_forbid_change();

insert into common_codes (group_id, code, name, description, sort_order) values
    ('AUDIT_ACTION', 'COMPANY_PROFILE', '법인 정보 변경', '법인명·사업자등록번호·결산월을 적용시작일과 함께 기록', 38);

comment on table company_profiles is '법인 정보 이력 (변경은 새 행으로 추가)';
comment on column company_profiles.id is '행 번호';
comment on column company_profiles.company_id is '법인 ID';
comment on column company_profiles.legal_name is '법인명';
comment on column company_profiles.biz_reg_no is '사업자등록번호 (숫자 10자리, 없으면 비움)';
comment on column company_profiles.fiscal_end_month is '결산월';
comment on column company_profiles.effective_from is '적용 시작일';
comment on column company_profiles.reason is '사유';
comment on column company_profiles.created_at is '기록 시각';
