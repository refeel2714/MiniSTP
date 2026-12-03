-- title: 투자 지침: 한도 종류, 지침(한도 묶음)과 종류별 한도 이력, 계좌 매핑 이력
-- erd: 2.16
-- changes-data: code_groups, common_codes
--
-- ERD v2.15 -> v2.16 (스펙 D9 더할 것 2, R-107). 주문 전 검증과 바스켓 시뮬레이션의 한도가 코드의 예시값(종목당 30%)
-- 이었다. 한도 종류는 사용자가 만들고 고치는 표로 둔다(limit_kinds). 종류마다 프로그램이 아는 계산 방식 하나를 고르고
-- (공통코드 LIMIT_MEASURE), 위반 기준(법규·거래소·내규의 선)을 적어 두면 화면이 한도와의 차이(GAP)를 보인다. 종류는
-- 고치되 지우지 않고, 종류 코드와 계산 방식은 바꾸지 않는다. 같은 계산 방식의 종류가 여럿이면 검증은 가장 엄한 값을 건다.
-- 지침은 이름 붙은 한도 묶음이고(investment_guides), 한도는 지침마다 종류별로 적용시작일과 함께 쌓는다(guide_limits).
-- 계좌는 늘 지침 하나에 매핑한다(account_guides, 이력). "지침 없음"도 지침 G00으로 두어 매핑의 지침 ID가 비는 일이
-- 없다. G00에는 한도를 넣지 않는다.
-- 계산 방식은 내부(종목 비중, 투자 합계, 하루 매수, 주문 한 줄 금액)와 외부(지분율, 가격 괴리, 주의 종목)로 나뉜다.
-- 외부는 종목 마스터(R-95)의 상장주식수와 종목 상태를 읽는다. 처음 종류 일곱은 계산 방식과 같은 코드이고, 지분율은
-- 위반 기준 5%(대량보유 보고), 가격 괴리는 30%(가격제한폭)로 시작한다.
-- 지금과 같게 두려고 기본 지침 G01(종목당 30%, 나머지 없음)을 만들고 있던 계좌를 모두 개설일부터 G01에 매핑한다.
-- 새로 등록하는 계좌는 G00(지침 없음)으로 시작한다.
-- 기존 행은 바뀌지 않는다. code_groups는 계산 방식 그룹 하나, common_codes는 그 코드 일곱과 감사 행위 다섯이 는다.

create table limit_kinds (
    kind_code    text primary key check (kind_code ~ '^[A-Z][A-Z0-9_]{1,29}$'),
    name         text not null check (length(btrim(name)) between 1 and 30),
    measure      text not null check (measure in ('SYMBOL_WEIGHT', 'TOTAL_STOCK', 'DAILY_BUY', 'ORDER_VALUE',
                                                  'OWNERSHIP', 'PRICE_DEVIATION', 'FLAGGED_BUY')),
    breach_value numeric(18, 2) check (breach_value > 0),       -- 위반 기준 (법규·거래소·내규), 비우면 없음
    breach_basis text,
    in_use       boolean not null default true,
    sort_order   integer not null check (sort_order > 0),
    description  text not null default '',
    created_by   text not null check (created_by <> ''),
    created_at   timestamptz not null default now(),
    updated_at   timestamptz not null default now(),
    check (measure not in ('SYMBOL_WEIGHT', 'OWNERSHIP', 'PRICE_DEVIATION') or breach_value <= 100),
    check (measure not in ('TOTAL_STOCK', 'DAILY_BUY', 'ORDER_VALUE') or breach_value = trunc(breach_value)),
    check (measure <> 'FLAGGED_BUY' or breach_value is null)
);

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
    limit_kind     text not null references limit_kinds (kind_code),
    limit_value    numeric(18, 2) check (limit_value > 0),      -- 비우면 그날부터 한도 없음, 단위는 종류의 계산 방식
    effective_from date not null,
    reason         text not null check (length(btrim(reason)) > 0),
    set_by         text not null check (set_by <> ''),
    created_at     timestamptz not null default now(),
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

-- R-107: 한도 종류는 고치되 지우지 않는다(지침의 한도 행이 가리킴). 종류 코드와 계산 방식도 바꾸지 않는다.
create or replace function ministp_guard_limit_kinds() returns trigger language plpgsql as $$
begin
    if tg_op = 'UPDATE' and new.kind_code = old.kind_code and new.measure = old.measure
       and new.created_by = old.created_by and new.created_at = old.created_at then
        new.updated_at := now();
        return new;
    end if;
    raise exception 'limit_kinds: % of a kind is not allowed (rename it, change its breach value or switch it off)',
        lower(tg_op) using errcode = 'insufficient_privilege';
end $$;

-- R-107: 한도 값의 단위는 종류의 계산 방식을 따른다 (비율은 100 이하, 금액은 원 단위, 주의 종목은 1=켬).
create or replace function ministp_guide_limit_unit() returns trigger language plpgsql as $$
declare m text;
begin
    select measure into m from limit_kinds where kind_code = new.limit_kind;
    if m is null or new.limit_value is null
       or (m in ('SYMBOL_WEIGHT', 'OWNERSHIP', 'PRICE_DEVIATION') and new.limit_value <= 100)
       or (m in ('TOTAL_STOCK', 'DAILY_BUY', 'ORDER_VALUE') and new.limit_value = trunc(new.limit_value))
       or (m = 'FLAGGED_BUY' and new.limit_value = 1) then
        return new;
    end if;
    raise exception 'guide_limits: % does not fit the measure % of %', new.limit_value, m, new.limit_kind
        using errcode = 'check_violation';
end $$;

create trigger limit_kinds_guard before update or delete on limit_kinds
    for each row execute function ministp_guard_limit_kinds();
create trigger limit_kinds_no_truncate before truncate on limit_kinds
    for each statement execute function ministp_forbid_change();
create trigger guide_limits_unit before insert on guide_limits
    for each row execute function ministp_guide_limit_unit();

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

-- 한도 종류 (ministp.limits.MEASURES와 같은 코드로 시작, 사용자가 더해요)
insert into limit_kinds (kind_code, name, measure, breach_value, breach_basis, sort_order, description, created_by) values
    ('SYMBOL_WEIGHT', '종목당 비중', 'SYMBOL_WEIGHT', null, null, 1, '한 종목에 총자산의 몇 %까지 쓰나', 'migration'),
    ('TOTAL_STOCK', '총 투자한도', 'TOTAL_STOCK', null, null, 2, '주식·ETF에 쓰는 돈의 합계 상한', 'migration'),
    ('DAILY_BUY', '일일 매수 한도', 'DAILY_BUY', null, null, 3, '하루에 사는 금액의 상한', 'migration'),
    ('ORDER_VALUE', '1회 주문 금액', 'ORDER_VALUE', null, null, 4, '주문 한 줄 금액의 상한', 'migration'),
    ('OWNERSHIP', '지분율', 'OWNERSHIP', 5, '자본시장법 대량보유 보고: 5% 이상 보유하면 5영업일 안에 보고', 5,
     '상장주식수 대비 법인 전체 보유', 'migration'),
    ('PRICE_DEVIATION', '가격 괴리', 'PRICE_DEVIATION', 30, '거래소 가격제한폭 ±30% (전일 종가 기준)', 6,
     '지정가가 현재가에서 벗어난 정도', 'migration'),
    ('FLAGGED_BUY', '주의 종목 매수 막기', 'FLAGGED_BUY', null, null, 7,
     '거래정지·정리매매·관리종목·투자경고·투자위험 종목은 사지 않음', 'migration');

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
    ('LIMIT_MEASURE', '투자 지침 계산 방식', '한도 종류가 고르는 계산 (R-107). 계산이 프로그램에 있어 코드는 더하지 않고 이름·설명만 고쳐요. 한도 종류는 STP-5300에서 만들어요.', 'limit_kinds.measure', true);
insert into common_codes (group_id, code, name, description, sort_order) values
    ('LIMIT_MEASURE', 'SYMBOL_WEIGHT', '종목 비중', '(보유 평가 + 미체결·앞 줄 매수 + 이 줄) ÷ 총자산 (%), 매수에만', 1),
    ('LIMIT_MEASURE', 'TOTAL_STOCK', '투자 합계', '보유 평가 + 미체결·앞 줄 매수 + 이 줄 (원), 매수에만', 2),
    ('LIMIT_MEASURE', 'DAILY_BUY', '하루 매수', '오늘 체결 매수 + 미체결·앞 줄 매수 + 이 줄 (원), 매수에만', 3),
    ('LIMIT_MEASURE', 'ORDER_VALUE', '주문 한 줄 금액', '주문 한 줄 금액 (원), 매수·매도 모두', 4),
    ('LIMIT_MEASURE', 'OWNERSHIP', '지분율', '(법인 전체 보유 + 미체결·앞 줄 매수 + 이 줄) ÷ 상장주식수 (%), 주식 매수에만', 5),
    ('LIMIT_MEASURE', 'PRICE_DEVIATION', '가격 괴리', '지정가와 현재가의 차이 ÷ 현재가 (%), 매수·매도 모두 (시장가는 안 봄)', 6),
    ('LIMIT_MEASURE', 'FLAGGED_BUY', '주의 종목', '거래정지·정리매매·관리종목·투자경고·투자위험 종목 매수를 막음 (켬/끔)', 7),
    ('AUDIT_ACTION', 'GUIDE_ADD', '투자 지침 등록', '이름 붙은 한도 묶음(지침)을 만듦', 39),
    ('AUDIT_ACTION', 'LIMIT_SET', '투자 지침 한도 변경', '지침의 한도를 적용시작일과 함께 기록 (비우면 한도 없음)', 40),
    ('AUDIT_ACTION', 'GUIDE_ASSIGN', '계좌 지침 매핑', '계좌에 지침(또는 지침 없음)을 적용시작일과 함께 기록', 41),
    ('AUDIT_ACTION', 'LIMIT_KIND_ADD', '한도 종류 등록', '계산 방식 하나를 골라 한도 종류를 만듦', 42),
    ('AUDIT_ACTION', 'LIMIT_KIND_SET', '한도 종류 변경', '한도 종류의 이름·위반 기준·사용·순서·설명을 바꿈', 43);

comment on table limit_kinds is '투자 지침 한도 종류 (사용자가 만들고 이름·위반 기준·사용·순서를 고침, 삭제 불가)';
comment on column limit_kinds.kind_code is '한도 종류 코드';
comment on column limit_kinds.name is '한도 종류 이름';
comment on column limit_kinds.measure is '계산 방식 (프로그램의 계산과 짝, 바꾸지 않음)';
comment on column limit_kinds.breach_value is '위반 기준 (법규·거래소·내규의 선, 한도와 같은 단위, 비우면 없음)';
comment on column limit_kinds.breach_basis is '위반 기준 근거';
comment on column limit_kinds.in_use is '사용 여부 (끄면 지침에 넣은 값도 검증에서 빠짐)';
comment on column limit_kinds.sort_order is '순서';
comment on column limit_kinds.description is '설명';
comment on column limit_kinds.created_by is '만든 사람';
comment on column limit_kinds.created_at is '등록 시각';
comment on column limit_kinds.updated_at is '마지막 변경 시각';
comment on table investment_guides is '투자 지침 (한도 묶음, 지우지 않음)';
comment on column investment_guides.guide_id is '지침 ID';
comment on column investment_guides.name is '지침 이름';
comment on column investment_guides.description is '설명';
comment on column investment_guides.created_by is '만든 사람';
comment on column investment_guides.created_at is '등록 시각';
comment on table guide_limits is '투자 지침 한도 이력 (변경은 새 행으로 추가)';
comment on column guide_limits.id is '행 번호';
comment on column guide_limits.guide_id is '지침 ID';
comment on column guide_limits.limit_kind is '한도 종류 코드';
comment on column guide_limits.limit_value is '한도 (종류의 계산 방식 단위: 비율은 %, 금액은 원, 주의 종목은 1=켬, 비우면 한도 없음)';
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
