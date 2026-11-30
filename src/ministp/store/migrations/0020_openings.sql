-- title: 기초 잔고: 법인 장부가로 계좌의 원장 첫날을 올린 기록
-- erd: 2.20
-- changes-data: common_codes
--
-- ERD v2.19 -> v2.20 (스펙 R-110, 11/30 법인 도입 마이그레이션 PR 3). 법인이 쓰던 장부의 예수금과 종목별 보유(수량·장부금액)를
-- 일괄 업로드(기초잔고 시트)로 원장 첫날에 올린다. 예수금은 입금 이벤트, 보유는 기초 보유 이벤트로 들어가고(기존 이벤트 유형,
-- 증권사 매입금액이 다르면 이벤트에 함께 남김), 이 테이블은 계좌마다 한 행으로 기준일·예수금·종목 수와 그 이벤트 범위를 적는다.
-- ERP 내보내기는 이 범위의 전표를 빼고(이미 ERP 장부에 있음), 3자 대사는 넣는다. 수정·삭제 금지.
-- 업로드 종류 CHECK에 OPENING을 더하고 공통코드 하나를 더한다. 기존 행은 바뀌지 않는다.

create table account_openings (
    account_id   text primary key references trading_accounts (account_id),
    opening_date date not null,
    cash         bigint not null check (cash >= 0),
    positions    integer not null check (positions >= 0),
    first_seq    bigint not null,
    last_seq     bigint not null,
    created_by   text not null check (created_by <> ''),
    created_at   timestamptz not null default now(),
    check (first_seq <= last_seq),
    check (cash > 0 or positions > 0)
);
create trigger account_openings_append_only before update or delete on account_openings
    for each row execute function ministp_forbid_change();
create trigger account_openings_no_truncate before truncate on account_openings
    for each statement execute function ministp_forbid_change();

alter table upload_rows drop constraint upload_rows_kind_check;
alter table upload_rows add constraint upload_rows_kind_check check (
    kind in ('COMPANY', 'ACCOUNT', 'USER', 'RIGHT', 'LIMIT_KIND', 'GUIDE', 'GUIDE_LIMIT', 'ACCOUNT_GUIDE',
             'COMPANY_ACCOUNT', 'ACCOUNT_MAP', 'TEMPLATE_MAP', 'ERP_SETTING', 'OPENING'));

insert into common_codes (group_id, code, name, description, sort_order) values
    ('UPLOAD_KIND', 'OPENING', '기초잔고', '법인 장부가로 계좌의 원장 첫날 (예수금·종목별 보유)', 13);

comment on table account_openings is '기초 잔고 기록 (법인 장부가로 올린 계좌의 원장 첫날, 계좌마다 한 행)';
comment on column account_openings.account_id is '계좌 ID';
comment on column account_openings.opening_date is '기준일 (원장 첫날)';
comment on column account_openings.cash is '기초 예수금';
comment on column account_openings.positions is '기초 보유 종목 수';
comment on column account_openings.first_seq is '기초 잔고 첫 이벤트 번호';
comment on column account_openings.last_seq is '기초 잔고 마지막 이벤트 번호 (이 범위의 전표는 ERP로 내보내지 않음)';
comment on column account_openings.created_by is '올린 사람';
comment on column account_openings.created_at is '기록 시각';
