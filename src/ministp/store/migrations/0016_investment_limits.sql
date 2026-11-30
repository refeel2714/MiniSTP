-- title: 투자 지침: 지침(한도 묶음)과 종류별 한도 이력, 계좌 매핑 이력
-- erd: 2.16
-- changes-data: code_groups, common_codes
--
-- ERD v2.15 -> v2.16 (스펙 D9 더할 것 2, R-107). 주문 전 검증과 바스켓 시뮬레이션의 한도가 코드의 예시값(종목당 30%)
-- 이었다. 지침을 이름 붙은 한도 묶음으로 만들고(investment_guides), 한도는 지침마다 종류별로 적용시작일과 함께
-- 쌓는다(guide_limits). 계좌는 늘 지침 하나에 매핑한다(account_guides, 이력). "지침 없음"도 지침 G00으로 두어
-- 매핑의 지침 ID가 비는 일이 없다. G00에는 한도를 넣지 않는다.
-- 한도는 내부(종목당 비중, 총 투자한도, 일일 매수 한도, 1회 주문 금액)와 외부(지분율, 가격 괴리, 주의 종목 매수
-- 막기)로 나뉜다. 외부 한도는 종목 마스터(R-95)의 상장주식수와 종목 상태를 읽는다.
-- 지금과 같게 두려고 기본 지침 G01(종목당 30%, 나머지 없음)을 만들고 있던 계좌를 모두 개설일부터 G01에 매핑한다.
-- 새로 등록하는 계좌는 G00(지침 없음)으로 시작한다.
-- 기존 행은 바뀌지 않는다. code_groups는 한도 종류 그룹 하나, common_codes는 그 코드 일곱과 감사 행위 셋이 는다.

create table investment_guides (
    guide_id    text primary key check (guide_id ~ '^G[0-9]{2}$'),
    name        text not null check (length(btrim(name)) between 1 and 50),
    description text,
    created_by  text not null check (created_by <> ''),
    created_at  timestamptz not null default now()
);

create table guide_limits (
    id             bigserial primary key,
    guide_id       text not null references investment_guides (guide_id),
    limit_kind     text not null check (limit_kind in ('SYMBOL_WEIGHT', 'TOTAL_STOCK', 'DAILY_BUY', 'ORDER_VALUE',
                                                       'OWNERSHIP', 'PRICE_DEVIATION', 'FLAGGED_BUY')),
    limit_value    numeric(18, 2) check (limit_value > 0),      -- 비우면 그날부터 한도 없음
    effective_from date not null,
    reason         text not null check (length(btrim(reason)) > 0),
    set_by         text not null check (set_by <> ''),
    created_at     timestamptz not null default now(),
    check (limit_kind not in ('SYMBOL_WEIGHT', 'OWNERSHIP', 'PRICE_DEVIATION') or limit_value <= 100),
    check (limit_kind not in ('TOTAL_STOCK', 'DAILY_BUY', 'ORDER_VALUE') or limit_value = trunc(limit_value)),
    check (limit_kind <> 'FLAGGED_BUY' or limit_value = 1),
    check (guide_id <> 'G00')                                   -- 지침 없음에는 한도를 넣지 않는다
);
create index guide_limits_guide_idx on guide_limits (guide_id, limit_kind, effective_from);

create table account_guides (
    id             bigserial primary key,
    account_id     text not null references trading_accounts (account_id),
    guide_id       text not null references investment_guides (guide_id),   -- G00이면 그날부터 지침 없음
    effective_from date not null,
    reason         text not null check (length(btrim(reason)) > 0),
    set_by         text not null check (set_by <> ''),
    created_at     timestamptz not null default now()
);
create index account_guides_account_idx on account_guides (account_id, effective_from);

create trigger investment_guides_append_only before update or delete on investment_guides
    for each row execute function ministp_forbid_change();
create trigger investment_guides_no_truncate before truncate on investment_guides
    for each statement execute function ministp_forbid_change();
create trigger guide_limits_append_only before update or delete on guide_limits
    for each row execute function ministp_forbid_change();
create trigger guide_limits_no_truncate before truncate on guide_limits
    for each statement execute function ministp_forbid_change();
create trigger account_guides_append_only before update or delete on account_guides
    for each row execute function ministp_forbid_change();
create trigger account_guides_no_truncate before truncate on account_guides
    for each statement execute function ministp_forbid_change();

-- 지금과 같은 동작: 기본 지침 G01(종목당 30%)에 있던 계좌를 모두 개설일부터 매핑한다.
insert into investment_guides (guide_id, name, description, created_by) values
    ('G00', '지침 없음', '한도를 걸지 않는 계좌 (예: 단일종목 투자 계좌). 한도를 넣을 수 없어요', 'migration'),
    ('G01', '기본 지침', '지침 전의 예시값 그대로 (종목당 30%, 나머지 한도 없음)', 'migration');
insert into guide_limits (guide_id, limit_kind, limit_value, effective_from, reason, set_by)
    select 'G01', 'SYMBOL_WEIGHT', 30, coalesce(min(opened_on), current_date), '지침 전의 예시값', 'migration'
    from trading_accounts;
insert into account_guides (account_id, guide_id, effective_from, reason, set_by)
    select account_id, 'G01', opened_on, '지침 전의 동작 그대로', 'migration' from trading_accounts order by account_id;

insert into code_groups (group_id, name, description, used_by, fixed) values
    ('LIMIT_KIND', '투자 지침 한도 종류', '주문 전 검증이 읽는 지침의 한도 (R-107). 계산이 프로그램에 있어 코드는 더하지 않고 이름·설명만 고쳐요.', 'guide_limits.limit_kind', true);
insert into common_codes (group_id, code, name, description, sort_order) values
    ('LIMIT_KIND', 'SYMBOL_WEIGHT', '종목당 비중', '(보유 평가 + 미체결·앞 줄 매수 + 이 줄) ÷ 총자산, 매수에만', 1),
    ('LIMIT_KIND', 'TOTAL_STOCK', '총 투자한도', '보유 평가 + 미체결·앞 줄 매수 + 이 줄, 매수에만', 2),
    ('LIMIT_KIND', 'DAILY_BUY', '일일 매수 한도', '오늘 체결 매수 + 미체결·앞 줄 매수 + 이 줄, 매수에만', 3),
    ('LIMIT_KIND', 'ORDER_VALUE', '1회 주문 금액', '주문 한 줄 금액, 매수·매도 모두', 4),
    ('LIMIT_KIND', 'OWNERSHIP', '지분율', '법인 전체 보유 + 미체결·앞 줄 매수 + 이 줄 ÷ 상장주식수, 주식 매수에만', 5),
    ('LIMIT_KIND', 'PRICE_DEVIATION', '가격 괴리', '지정가와 현재가의 차이, 매수·매도 모두 (시장가는 안 봄)', 6),
    ('LIMIT_KIND', 'FLAGGED_BUY', '주의 종목 매수 막기', '거래정지·정리매매·관리종목·투자경고·투자위험 종목 매수를 막음', 7),
    ('AUDIT_ACTION', 'GUIDE_ADD', '투자 지침 등록', '이름 붙은 한도 묶음(지침)을 만듦', 39),
    ('AUDIT_ACTION', 'LIMIT_SET', '투자 지침 한도 변경', '지침의 한도를 적용시작일과 함께 기록 (비우면 한도 없음)', 40),
    ('AUDIT_ACTION', 'GUIDE_ASSIGN', '계좌 지침 매핑', '계좌에 지침(또는 지침 없음)을 적용시작일과 함께 기록', 41);

comment on table investment_guides is '투자 지침 (한도 묶음, 지우지 않음)';
comment on column investment_guides.guide_id is '지침 ID';
comment on column investment_guides.name is '지침 이름';
comment on column investment_guides.description is '설명';
comment on column investment_guides.created_by is '만든 사람';
comment on column investment_guides.created_at is '등록 시각';
comment on table guide_limits is '투자 지침 한도 이력 (변경은 새 행으로 추가)';
comment on column guide_limits.id is '행 번호';
comment on column guide_limits.guide_id is '지침 ID';
comment on column guide_limits.limit_kind is '한도 종류';
comment on column guide_limits.limit_value is '한도 (비중·지분율·괴리는 %, 금액은 원, 주의 종목은 1=켬, 비우면 한도 없음)';
comment on column guide_limits.effective_from is '적용 시작일';
comment on column guide_limits.reason is '사유';
comment on column guide_limits.set_by is '정한 사람';
comment on column guide_limits.created_at is '기록 시각';
comment on table account_guides is '계좌 지침 매핑 이력 (변경은 새 행으로 추가)';
comment on column account_guides.id is '행 번호';
comment on column account_guides.account_id is '계좌 ID';
comment on column account_guides.guide_id is '지침 ID (G00은 지침 없음)';
comment on column account_guides.effective_from is '적용 시작일';
comment on column account_guides.reason is '사유';
comment on column account_guides.set_by is '정한 사람';
comment on column account_guides.created_at is '기록 시각';
