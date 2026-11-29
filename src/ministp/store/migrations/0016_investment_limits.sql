-- title: 투자 지침 한도: 종목당 비중, 총 투자한도, 일일 매수 한도, 1회 주문 금액
-- erd: 2.16
-- changes-data: code_groups, common_codes
--
-- ERD v2.15 -> v2.16 (스펙 D9 더할 것 2, R-107). 주문 전 검증과 바스켓 시뮬레이션의 한도가 코드의 예시값(종목당 30%)
-- 이었다. 계좌마다 한도를 적용시작일과 함께 쌓는 이력 테이블을 더하고, 검증은 그날 적용되는 한도를 읽는다.
-- 지침이 없는 계좌는 지금과 같다(종목당 30%, 나머지 한도 없음). 기존 행은 바뀌지 않는다.
-- code_groups는 한도 종류 그룹 하나, common_codes는 그 코드 넷과 감사 행위 하나(투자 지침 변경)가 는다.

create table investment_limits (
    id             bigserial primary key,
    account_id     text not null references trading_accounts (account_id),
    limit_kind     text not null check (limit_kind in ('SYMBOL_WEIGHT', 'TOTAL_STOCK', 'DAILY_BUY', 'ORDER_VALUE')),
    limit_value    numeric(18, 2) check (limit_value > 0),      -- 비우면 그날부터 한도 없음
    effective_from date not null,
    reason         text not null check (length(btrim(reason)) > 0),
    set_by         text not null check (set_by <> ''),
    created_at     timestamptz not null default now(),
    check (limit_kind <> 'SYMBOL_WEIGHT' or limit_value <= 100),
    check (limit_kind = 'SYMBOL_WEIGHT' or limit_value = trunc(limit_value))
);
create index investment_limits_account_idx on investment_limits (account_id, limit_kind, effective_from);

create trigger investment_limits_append_only before update or delete on investment_limits
    for each row execute function ministp_forbid_change();
create trigger investment_limits_no_truncate before truncate on investment_limits
    for each statement execute function ministp_forbid_change();

insert into code_groups (group_id, name, description, used_by, fixed) values
    ('LIMIT_KIND', '투자 지침 한도 종류', '주문 전 검증이 읽는 계좌별 한도 (R-107).', 'investment_limits.limit_kind', true);
insert into common_codes (group_id, code, name, description, sort_order) values
    ('LIMIT_KIND', 'SYMBOL_WEIGHT', '종목당 비중', '주문 후 한 종목의 비중(%) 상한. 매수에만 (보유 + 미체결·앞 줄 매수)', 1),
    ('LIMIT_KIND', 'TOTAL_STOCK', '총 투자한도', '주식 보유 평가금액 + 미체결·앞 줄 매수의 상한(원)', 2),
    ('LIMIT_KIND', 'DAILY_BUY', '일일 매수 한도', '그날 체결된 매수 + 미체결·앞 줄 매수의 상한(원)', 3),
    ('LIMIT_KIND', 'ORDER_VALUE', '1회 주문 금액', '주문 한 줄 금액의 상한(원)', 4),
    ('AUDIT_ACTION', 'LIMIT_SET', '투자 지침 변경', '계좌의 한도를 적용시작일과 함께 기록 (비우면 한도 없음)', 39);

comment on table investment_limits is '투자 지침 한도 이력 (변경은 새 행으로 추가)';
comment on column investment_limits.id is '행 번호';
comment on column investment_limits.account_id is '계좌 ID';
comment on column investment_limits.limit_kind is '한도 종류';
comment on column investment_limits.limit_value is '한도 (비중은 %, 금액은 원, 비우면 한도 없음)';
comment on column investment_limits.effective_from is '적용 시작일';
comment on column investment_limits.reason is '사유';
comment on column investment_limits.set_by is '정한 사람';
comment on column investment_limits.created_at is '기록 시각';
