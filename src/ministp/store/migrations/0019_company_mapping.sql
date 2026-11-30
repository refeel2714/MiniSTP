-- title: 법인 계정과목표와 분개 모형 줄 매핑: ERP 전표와 화면에 법인 계정을 씀
-- erd: 2.19
-- changes-data: code_groups, common_codes
--
-- ERD v2.18 -> v2.19 (스펙 R-109, 11/30 사용자: 분개 모형도 사용할 법인이 마스터, '줄마다 법인 계정 매핑'으로 확정).
-- 원장은 지금처럼 MiniSTP 계정으로 분개하고, 법인이 올린 계정과목표와 매핑으로 ERP 전표·화면의 계정을 정한다.
-- 계정 결정: 모형 줄 매핑(모형 + 차대 + MiniSTP 계정 [+ 자산유형]) > 계정 매핑(MiniSTP 계정) > 없으면 내보내기 거부.
-- 네 테이블(법인 계정과목표, 계정 매핑, 모형 줄 매핑, ERP 설정) 모두 적용시작일로 이력을 쌓고 수정·삭제 금지다.
-- 업로드 행 결과에 경고 열을 더하고(정상잔액 방향이 다른 매핑), 업로드 종류 넷과 감사 행위 하나를 더한다.
-- 원장, 전표, 기존 행은 바뀌지 않는다. 매핑 표가 없는 법인은 지금처럼 매핑 파일(YAML)이나 MiniSTP 계정으로 낸다.

create table company_accounts (
    id             bigserial primary key,
    company_id     text not null references companies (company_id),
    code           text not null check (code ~ '^[A-Za-z0-9.-]{1,20}$'),
    name           text not null check (length(btrim(name)) between 1 and 60),
    normal_side    char(1) not null check (normal_side in ('D', 'C')),
    in_use         boolean not null default true,
    effective_from date not null,
    reason         text,
    created_by     text not null check (created_by <> ''),
    created_at     timestamptz not null default now()
);
create index company_accounts_key_idx on company_accounts (company_id, code, effective_from);

create table company_account_maps (
    id              bigserial primary key,
    company_id      text not null references companies (company_id),
    ministp_account text not null references accounts_chart (code),
    company_account text not null check (company_account ~ '^[A-Za-z0-9.-]{1,20}$'),
    effective_from  date not null,
    reason          text,
    created_by      text not null check (created_by <> ''),
    created_at      timestamptz not null default now()
);
create index company_account_maps_key_idx on company_account_maps (company_id, ministp_account, effective_from);

create table company_template_maps (
    id              bigserial primary key,
    company_id      text not null references companies (company_id),
    template_code   text not null check (template_code ~ '^JT-[0-9]{2}$'),
    side            char(1) not null check (side in ('D', 'C')),
    ministp_account text not null references accounts_chart (code),
    asset_type      text check (asset_type in ('STOCK', 'ETF')),
    company_account text check (company_account ~ '^[A-Za-z0-9.-]{1,20}$'),
    memo            text check (length(memo) between 1 and 100),
    effective_from  date not null,
    reason          text,
    created_by      text not null check (created_by <> ''),
    created_at      timestamptz not null default now(),
    check (company_account is not null or memo is null)
);
create index company_template_maps_key_idx on company_template_maps (company_id, template_code, side, ministp_account,
                                                                     effective_from);

create table company_erp_settings (
    id             bigserial primary key,
    company_id     text not null references companies (company_id),
    document_type  text not null check (document_type ~ '^[A-Za-z0-9_-]{1,10}$'),
    currency       text not null default 'KRW' check (currency ~ '^[A-Z]{3}$'),
    effective_from date not null,
    reason         text,
    created_by     text not null check (created_by <> ''),
    created_at     timestamptz not null default now()
);
create index company_erp_settings_key_idx on company_erp_settings (company_id, effective_from);

create trigger company_accounts_append_only before update or delete on company_accounts
    for each row execute function ministp_forbid_change();
create trigger company_accounts_no_truncate before truncate on company_accounts
    for each statement execute function ministp_forbid_change();
create trigger company_account_maps_append_only before update or delete on company_account_maps
    for each row execute function ministp_forbid_change();
create trigger company_account_maps_no_truncate before truncate on company_account_maps
    for each statement execute function ministp_forbid_change();
create trigger company_template_maps_append_only before update or delete on company_template_maps
    for each row execute function ministp_forbid_change();
create trigger company_template_maps_no_truncate before truncate on company_template_maps
    for each statement execute function ministp_forbid_change();
create trigger company_erp_settings_append_only before update or delete on company_erp_settings
    for each row execute function ministp_forbid_change();
create trigger company_erp_settings_no_truncate before truncate on company_erp_settings
    for each statement execute function ministp_forbid_change();

alter table upload_rows add column warning text;
alter table upload_rows drop constraint upload_rows_kind_check;
alter table upload_rows add constraint upload_rows_kind_check check (
    kind in ('COMPANY', 'ACCOUNT', 'USER', 'RIGHT', 'LIMIT_KIND', 'GUIDE', 'GUIDE_LIMIT', 'ACCOUNT_GUIDE',
             'COMPANY_ACCOUNT', 'ACCOUNT_MAP', 'TEMPLATE_MAP', 'ERP_SETTING'));

insert into common_codes (group_id, code, name, description, sort_order) values
    ('AUDIT_ACTION', 'COMPANY_MAPPING', '법인 계정 매핑 변경', '법인 계정과목표·계정 매핑·모형 줄 매핑·ERP 설정에 새 행을 더함', 45),
    ('UPLOAD_KIND', 'COMPANY_ACCOUNT', '법인계정', '법인 ERP의 계정과목표', 9),
    ('UPLOAD_KIND', 'ACCOUNT_MAP', '계정매핑', 'MiniSTP 계정 → 법인 계정 (기본 매핑)', 10),
    ('UPLOAD_KIND', 'TEMPLATE_MAP', '모형매핑', '분개 모형 줄 → 법인 계정 (계정 매핑을 줄 단위로 덮어씀)', 11),
    ('UPLOAD_KIND', 'ERP_SETTING', 'ERP설정', 'ERP 전표유형·통화', 12);

comment on table company_accounts is '법인 계정과목표 이력 (법인 ERP의 계정, 바뀌면 새 행)';
comment on column company_accounts.id is '행 번호';
comment on column company_accounts.company_id is '법인 ID';
comment on column company_accounts.code is '법인 계정코드';
comment on column company_accounts.name is '법인 계정명';
comment on column company_accounts.normal_side is '정상잔액 방향 (D 차변 / C 대변)';
comment on column company_accounts.in_use is '사용 여부 (사용 안 함이면 그날부터 새 매핑이 가리킬 수 없음)';
comment on column company_accounts.effective_from is '적용 시작일';
comment on column company_accounts.reason is '사유';
comment on column company_accounts.created_by is '기록한 사람';
comment on column company_accounts.created_at is '기록 시각';
comment on table company_account_maps is '계정 매핑 이력 (MiniSTP 계정 → 법인 계정, 기본 매핑)';
comment on column company_account_maps.id is '행 번호';
comment on column company_account_maps.company_id is '법인 ID';
comment on column company_account_maps.ministp_account is 'MiniSTP 계정코드';
comment on column company_account_maps.company_account is '법인 계정코드';
comment on column company_account_maps.effective_from is '적용 시작일';
comment on column company_account_maps.reason is '사유';
comment on column company_account_maps.created_by is '기록한 사람';
comment on column company_account_maps.created_at is '기록 시각';
comment on table company_template_maps is '분개 모형 줄 매핑 이력 (모형 + 차대 + MiniSTP 계정 [+ 자산유형] → 법인 계정, 계정 매핑보다 먼저)';
comment on column company_template_maps.id is '행 번호';
comment on column company_template_maps.company_id is '법인 ID';
comment on column company_template_maps.template_code is '분개 모형 코드 (JT-01~)';
comment on column company_template_maps.side is '차대 (D 차변 / C 대변)';
comment on column company_template_maps.ministp_account is 'MiniSTP 계정코드';
comment on column company_template_maps.asset_type is '자산 유형 조건 (STOCK / ETF, 비어 있으면 모두)';
comment on column company_template_maps.company_account is '법인 계정코드 (비어 있으면 이 예외를 끔)';
comment on column company_template_maps.memo is '적요 (비어 있으면 MiniSTP 적요)';
comment on column company_template_maps.effective_from is '적용 시작일';
comment on column company_template_maps.reason is '사유';
comment on column company_template_maps.created_by is '기록한 사람';
comment on column company_template_maps.created_at is '기록 시각';
comment on table company_erp_settings is '법인 ERP 설정 이력 (전표유형·통화)';
comment on column company_erp_settings.id is '행 번호';
comment on column company_erp_settings.company_id is '법인 ID';
comment on column company_erp_settings.document_type is 'ERP 전표유형 (예: SA 일반전표)';
comment on column company_erp_settings.currency is '통화';
comment on column company_erp_settings.effective_from is '적용 시작일';
comment on column company_erp_settings.reason is '사유';
comment on column company_erp_settings.created_by is '기록한 사람';
comment on column company_erp_settings.created_at is '기록 시각';
comment on column upload_rows.warning is '경고 (적용은 됨, 예: 정상잔액 방향이 다른 매핑)';
