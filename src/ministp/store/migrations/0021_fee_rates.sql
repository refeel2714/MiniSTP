-- title: 계좌별 수수료율: 계좌마다 적용시작일이 있는 위탁수수료율 이력
-- erd: 2.21
-- changes-data: common_codes
--
-- ERD v2.20 -> v2.21 (스펙 R-111, 11/30 법인 도입 마이그레이션 PR 4). 위탁수수료율은 시스템 하나(0.015%, 10원 절사)였다.
-- 법인은 증권사·계좌마다 협의 수수료가 다르고 도중에 바뀌므로, 계좌마다 적용시작일이 있는 수수료율·절사 단위 이력을 둔다.
-- 원장은 체결일에 적용 중인 행으로 수수료를 계산하고(다시 읽어도 같은 결과), 행이 없는 계좌는 시스템 기본값을 쓴다.
-- 이미 체결이 있는 날에는 행을 더할 수 없고, 같은 계좌·같은 적용시작일을 다시 올리면 나중 행이 이긴다. 수정·삭제 금지.
-- 증권거래세·농특세는 법정 세율이라 그대로 시스템 공통. 업로드 종류 CHECK에 FEE_RATE를 더하고 공통코드 둘을 더한다.
-- 기존 행은 바뀌지 않고, 기존 계좌는 행이 없으니 지금과 같게 계산된다.

create table account_fee_rates (
    id              bigint generated always as identity primary key,
    account_id      text not null references trading_accounts (account_id),
    effective_from  date not null,
    commission_rate numeric(10, 8) not null check (commission_rate >= 0 and commission_rate < 0.01),
    commission_unit integer not null check (commission_unit in (1, 10, 100)),
    reason          text not null check (reason <> ''),
    created_by      text not null check (created_by <> ''),
    created_at      timestamptz not null default now()
);
create index account_fee_rates_key_idx on account_fee_rates (account_id, effective_from);
create trigger account_fee_rates_append_only before update or delete on account_fee_rates
    for each row execute function ministp_forbid_change();
create trigger account_fee_rates_no_truncate before truncate on account_fee_rates
    for each statement execute function ministp_forbid_change();

alter table upload_rows drop constraint upload_rows_kind_check;
alter table upload_rows add constraint upload_rows_kind_check check (
    kind in ('COMPANY', 'ACCOUNT', 'USER', 'RIGHT', 'LIMIT_KIND', 'GUIDE', 'GUIDE_LIMIT', 'ACCOUNT_GUIDE',
             'COMPANY_ACCOUNT', 'ACCOUNT_MAP', 'TEMPLATE_MAP', 'ERP_SETTING', 'OPENING', 'FEE_RATE'));

insert into common_codes (group_id, code, name, description, sort_order) values
    ('UPLOAD_KIND', 'FEE_RATE', '계좌수수료', '계좌별 위탁수수료율·절사 단위 (적용시작일 이력)', 14),
    ('AUDIT_ACTION', 'FEE_RATE', '계좌 수수료율 변경', '계좌의 위탁수수료율·절사 단위에 새 행을 더함', 46);

comment on table account_fee_rates is '계좌별 수수료율 이력 (체결일에 적용 중인 행으로 위탁수수료 계산, 같은 날은 나중 행이 이김)';
comment on column account_fee_rates.id is '행 번호';
comment on column account_fee_rates.account_id is '계좌 ID';
comment on column account_fee_rates.effective_from is '적용시작일 (체결일 기준, 이미 체결이 있는 날 이후만)';
comment on column account_fee_rates.commission_rate is '위탁수수료율 (소수, 0.00015 = 0.015%)';
comment on column account_fee_rates.commission_unit is '수수료 절사 단위 (원, 1·10·100)';
comment on column account_fee_rates.reason is '사유';
comment on column account_fee_rates.created_by is '올린 사람';
comment on column account_fee_rates.created_at is '기록 시각';
